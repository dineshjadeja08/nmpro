"""Android Restore Credentials for the NMPRO Partner app.

After a partner signs in, the app creates a restore key (a WebAuthn ES256 credential) with Android's Credential
Manager. When the partner sets up a new phone, Android moves the key across and the app uses it to sign back in
without an SMS code. The server side is a small WebAuthn relying party:

  POST auth/restore/register/options/  (signed in)  -> creation options for CreateRestoreCredentialRequest
  POST auth/restore/register/          (signed in)  -> store the key from CreateRestoreCredentialResponse
  POST auth/restore/options/           (anyone)     -> request options for GetRestoreCredentialOption
  POST auth/restore/sign-in/           (anyone)     -> verify the assertion, issue partner-app tokens
  POST auth/restore/revoke/            (signed in)  -> forget a key (sign-out, account deletion)

Challenges are short-lived signed tokens (common.jwt), so no challenge table is needed; each one can be used once.
Only ES256 keys and attestation "none" are accepted: we trust the key because the partner was signed in when the
app registered it, not because of an attestation.
"""
import base64
import hashlib
import json
import secrets
import struct

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.db import transaction
from django.utils import timezone
from rest_framework.exceptions import APIException, AuthenticationFailed, PermissionDenied, ValidationError
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response
from rest_framework.throttling import ScopedRateThrottle
from rest_framework.views import APIView

from common.jwt import decode_jwt, encode_jwt, issue_token_pair

from .models import PartnerRestoreCredential

CHALLENGE_SECONDS = 5 * 60
MAX_KEYS_PER_PARTNER = 5
ES256 = -7


class RestoreFailed(APIException):
    """401: the key or challenge is not good. The app then forgets its restore key and shows normal sign-in."""
    status_code = 401
    default_code = "RESTORE_FAILED"
    default_detail = "This restore key cannot sign you in. Please sign in with your phone number."


# --- encoding helpers --------------------------------------------------------------------------------------------

def b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def unb64url(value) -> bytes:
    if not isinstance(value, str) or not value:
        raise ValidationError({"response": ["Malformed restore credential."]})
    try:
        return base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))
    except Exception as exc:
        raise ValidationError({"response": ["Malformed restore credential."]}) from exc


def cbor_decode(data: bytes, offset: int = 0):
    """Minimal CBOR decoder for WebAuthn (definite lengths only). Returns (value, next_offset)."""
    initial = data[offset]
    major, info = initial >> 5, initial & 0x1F
    offset += 1
    if info < 24:
        arg = info
    elif info in (24, 25, 26, 27):
        size = 1 << (info - 24)
        arg = int.from_bytes(data[offset:offset + size], "big")
        offset += size
    else:
        raise ValueError("unsupported CBOR length")
    if major == 0:
        return arg, offset
    if major == 1:
        return -1 - arg, offset
    if major in (2, 3):
        chunk = data[offset:offset + arg]
        if len(chunk) != arg:
            raise ValueError("truncated CBOR")
        return (chunk if major == 2 else chunk.decode("utf-8")), offset + arg
    if major == 4:
        items = []
        for _ in range(arg):
            item, offset = cbor_decode(data, offset)
            items.append(item)
        return items, offset
    if major == 5:
        result = {}
        for _ in range(arg):
            key, offset = cbor_decode(data, offset)
            result[key], offset = cbor_decode(data, offset)
        return result, offset
    if major == 7 and info in (20, 21, 22):
        return {20: False, 21: True, 22: None}[info], offset
    raise ValueError("unsupported CBOR item")


# --- challenges ------------------------------------------------------------------------------------------------

def new_challenge(purpose: str, user=None) -> str:
    """A base64url challenge that is itself a signed, expiring token naming its purpose (and user, to register)."""
    claims = {"token_type": "restore_challenge", "purpose": purpose, "nonce": secrets.token_hex(16)}
    if user is not None:
        claims["sub"] = str(user.pk)
    return b64url(encode_jwt(claims, CHALLENGE_SECONDS).encode("ascii"))


def use_challenge(challenge_b64: str, purpose: str) -> dict:
    try:
        claims = decode_jwt(unb64url(challenge_b64).decode("ascii"), expected_type="restore_challenge")
    except (AuthenticationFailed, UnicodeDecodeError, ValidationError) as exc:
        raise RestoreFailed("The restore challenge is invalid or has expired.") from exc
    if claims.get("purpose") != purpose:
        raise RestoreFailed("The restore challenge is for a different step.")
    if not cache.add(f"restore-challenge:{claims['jti']}", 1, CHALLENGE_SECONDS + 60):
        raise RestoreFailed("The restore challenge was already used.")
    return claims


# --- WebAuthn checks -------------------------------------------------------------------------------------------

def _client_data(response: dict, expected_type: str, purpose: str):
    raw = unb64url(response.get("clientDataJSON"))
    try:
        client = json.loads(raw)
    except ValueError as exc:
        raise ValidationError({"response": ["Malformed restore credential."]}) from exc
    if client.get("type") != expected_type:
        raise RestoreFailed("Unexpected restore credential type.")
    origin = client.get("origin", "")
    allowed = settings.RESTORE_CREDENTIAL_ORIGINS
    if (allowed and origin not in allowed) or (not allowed and not origin.startswith("android:apk-key-hash:")):
        raise RestoreFailed("The restore credential came from an unknown app.")
    claims = use_challenge(client.get("challenge", ""), purpose)
    return raw, claims


def _auth_data(auth_data: bytes):
    if len(auth_data) < 37:
        raise ValidationError({"response": ["Malformed restore credential."]})
    if auth_data[:32] != hashlib.sha256(settings.RESTORE_CREDENTIAL_RP_ID.encode("utf-8")).digest():
        raise RestoreFailed("The restore credential is for a different site.")
    flags = auth_data[32]
    sign_count = struct.unpack(">I", auth_data[33:37])[0]
    return flags, sign_count


def _cose_es256_point(cose: dict) -> bytes:
    if cose.get(1) != 2 or cose.get(3) != ES256 or cose.get(-1) != 1:
        raise ValidationError({"response": ["Only ES256 (P-256) restore keys are supported."]})
    x, y = cose.get(-2), cose.get(-3)
    if not (isinstance(x, bytes) and isinstance(y, bytes) and len(x) == 32 and len(y) == 32):
        raise ValidationError({"response": ["Malformed restore key."]})
    return b"\x04" + x + y


def _registration_json(request):
    value = request.data.get("response")
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError as exc:
            raise ValidationError({"response": ["Malformed restore credential."]}) from exc
    if not isinstance(value, dict) or not isinstance(value.get("response"), dict):
        raise ValidationError({"response": ["The restore credential response is required."]})
    return value


def verify_registration(credential: dict, user) -> PartnerRestoreCredential:
    response = credential["response"]
    _, claims = _client_data(response, "webauthn.create", "register")
    if claims.get("sub") != str(user.pk):
        raise RestoreFailed("The restore challenge belongs to another account.")
    try:
        attestation, _ = cbor_decode(unb64url(response.get("attestationObject")))
        auth_data = attestation["authData"]
        flags, sign_count = _auth_data(auth_data)
        if not flags & 0x40:
            raise ValidationError({"response": ["The restore credential has no key."]})
        id_len = struct.unpack(">H", auth_data[53:55])[0]
        cred_id = auth_data[55:55 + id_len]
        cose, _ = cbor_decode(auth_data, 55 + id_len)
    except (ValueError, KeyError, TypeError, IndexError, struct.error) as exc:
        raise ValidationError({"response": ["Malformed restore credential."]}) from exc
    if not cred_id or b64url(cred_id) != (credential.get("rawId") or credential.get("id")):
        raise ValidationError({"response": ["The restore credential id does not match its key."]})
    point = _cose_es256_point(cose)
    with transaction.atomic():
        key, _ = PartnerRestoreCredential.objects.update_or_create(
            credential_id=b64url(cred_id),
            defaults={"user": user, "public_key": point, "sign_count": sign_count})
        stale = list(PartnerRestoreCredential.objects.filter(user=user).order_by("-created_at")
                     .values_list("pk", flat=True)[MAX_KEYS_PER_PARTNER:])
        PartnerRestoreCredential.objects.filter(pk__in=stale).delete()
    return key


def verify_assertion(credential: dict) -> PartnerRestoreCredential:
    from cryptography.exceptions import InvalidSignature
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric import ec

    response = credential["response"]
    key = PartnerRestoreCredential.objects.select_related("user").filter(
        credential_id=credential.get("rawId") or credential.get("id") or "").first()
    if not key:
        raise RestoreFailed("This restore key is not registered. Please sign in with your phone number.")
    client_raw, _ = _client_data(response, "webauthn.get", "sign_in")
    auth_data = unb64url(response.get("authenticatorData"))
    _, sign_count = _auth_data(auth_data)
    signature = unb64url(response.get("signature"))
    try:
        public_key = ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), bytes(key.public_key))
        public_key.verify(signature, auth_data + hashlib.sha256(client_raw).digest(), ec.ECDSA(hashes.SHA256()))
    except (InvalidSignature, ValueError) as exc:
        raise RestoreFailed("The restore credential signature is invalid.") from exc
    handle = response.get("userHandle")
    if handle and unb64url(handle) != str(key.user_id).encode("utf-8"):
        raise RestoreFailed("The restore credential belongs to another account.")
    if sign_count and key.sign_count and sign_count <= key.sign_count:
        raise RestoreFailed("This restore key looks copied. Please sign in with your phone number.")
    key.sign_count = max(sign_count, key.sign_count)
    key.last_used_at = timezone.now()
    key.save(update_fields=["sign_count", "last_used_at", "updated_at"])
    return key


# --- who may use it --------------------------------------------------------------------------------------------

def require_restorable_partner(user):
    """Restore is for partners only: never staff, never inactive, rejected or suspended accounts."""
    from domains.payments.models import FinanceGrant
    from domains.technicians.models import TechnicianProfile

    from .views import is_staff_account

    if not user.is_active:
        raise PermissionDenied("Your partner account is inactive. Please contact NammaPros.")
    if user.is_staff or is_staff_account(user) or FinanceGrant.objects.filter(user=user).exists():
        raise PermissionDenied("Staff accounts cannot use the partner app restore key.")
    profile = TechnicianProfile.objects.filter(user=user).first()
    if not profile:
        raise PermissionDenied("This account is not registered as a NammaPros partner.")
    if profile.verification_status == "REJECTED":
        raise PermissionDenied("Your application was not approved. Please contact NammaPros.")
    if profile.verification_status == "SUSPENDED":
        raise PermissionDenied("Your partner account is suspended. Please contact NammaPros.")


# --- views -----------------------------------------------------------------------------------------------------

class RestoreRegisterOptionsView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request):
        require_restorable_partner(request.user)
        user = request.user
        return Response({
            "challenge": new_challenge("register", user),
            "rp": {"name": "NMPRO Partner", "id": settings.RESTORE_CREDENTIAL_RP_ID},
            "user": {"id": b64url(str(user.pk).encode("utf-8")), "name": user.phone_e164 or user.username,
                     "displayName": user.phone_e164 or user.username},
            "pubKeyCredParams": [{"type": "public-key", "alg": ES256}],
            "timeout": CHALLENGE_SECONDS * 1000,
            "attestation": "none",
            "authenticatorSelection": {"requireResidentKey": True, "residentKey": "required",
                                       "userVerification": "required"},
        })


class RestoreRegisterView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request):
        require_restorable_partner(request.user)
        key = verify_registration(_registration_json(request), request.user)
        return Response({"credential_id": key.credential_id}, status=201)


class RestoreRevokeView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request):
        credential_id = str(request.data.get("credential_id") or "")
        qs = PartnerRestoreCredential.objects.filter(user=request.user)
        deleted, _ = (qs.filter(credential_id=credential_id) if credential_id else qs).delete()
        return Response({"revoked": deleted})


class RestoreSignInOptionsView(APIView):
    permission_classes = [AllowAny]
    authentication_classes = []
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = "otp_verify"

    def post(self, request):
        return Response({"challenge": new_challenge("sign_in"), "rpId": settings.RESTORE_CREDENTIAL_RP_ID,
                         "allowCredentials": [], "timeout": CHALLENGE_SECONDS * 1000,
                         "userVerification": "discouraged"})


class RestoreSignInView(APIView):
    """Signs a partner in on a new phone with the restore key Android carried over. Same tokens as sign-in."""
    permission_classes = [AllowAny]
    authentication_classes = []
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = "otp_verify"

    def post(self, request):
        from .views import partner_app_session

        key = verify_assertion(_registration_json(request))
        user = get_user_model().objects.get(pk=key.user_id)
        require_restorable_partner(user)
        return Response({"id": user.pk, "phone_e164": user.phone_e164, "credential_id": key.credential_id,
                         **issue_token_pair(user, partner_app=partner_app_session(request, user))})
