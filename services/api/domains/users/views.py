import re
import secrets
from datetime import timedelta

from datetime import datetime, timezone as dt_timezone
from django.conf import settings
from django.contrib.auth import authenticate, get_user_model, login, logout
from django.contrib.auth.hashers import check_password, make_password
from django.db import transaction
from django.middleware.csrf import get_token
from django.utils import timezone
from django.utils.decorators import method_decorator
from django.views.decorators.csrf import csrf_protect, ensure_csrf_cookie

from common.csrf import csrf_protect_unless_app
from rest_framework import serializers
from rest_framework.exceptions import APIException, AuthenticationFailed, PermissionDenied, ValidationError
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response
from rest_framework.throttling import ScopedRateThrottle
from rest_framework.views import APIView

from common.jwt import decode_jwt, issue_token_pair
from .models import BlacklistedRefreshToken, CustomerProfile, OTPChallenge
from .providers.firebase import FirebaseAuthProvider, FirebaseTokenInvalid, FirebaseUnavailable
from .providers.msg91 import MSG91OTPProvider, MSG91Unavailable


class TooManyRequests(APIException):
    status_code = 429
    default_detail = "Too many attempts. Please wait before trying again."
    default_code = "RATE_LIMITED"


class ProviderUnavailable(APIException):
    status_code = 503
    default_detail = "Phone sign-in is temporarily unavailable."
    default_code = "OTP_UNAVAILABLE"


def get_otp_provider():
    return MSG91OTPProvider()


def valid_phone(value):
    if not isinstance(value, str) or not re.fullmatch(r"\+91[6-9]\d{9}", value):
        raise ValidationError({"phone_e164": ["Enter an Indian mobile number in +91 format."]})
    return value


@method_decorator(ensure_csrf_cookie, name="dispatch")
class CsrfView(APIView):
    permission_classes = [AllowAny]
    authentication_classes = []

    def get(self, request):
        return Response({"csrf_token": get_token(request._request)})


def issue_otp(phone):
    """Create an OTP challenge for a phone (rate limited). Returns the response body."""
    if settings.PHONE_AUTH_DISABLED:
        raise ProviderUnavailable("Phone sign-in is not configured yet.")
    now = timezone.now()
    latest = OTPChallenge.objects.filter(phone_e164=phone).order_by("-created_at").first()
    if latest and latest.created_at > now - timedelta(seconds=60):
        raise TooManyRequests("Wait one minute before requesting another code.")
    if OTPChallenge.objects.filter(phone_e164=phone, created_at__gte=now - timedelta(hours=1)).count() >= 5:
        raise TooManyRequests()
    if settings.ENVIRONMENT in {"staging", "production"}:
        try:
            get_otp_provider().send(phone)
        except MSG91Unavailable as exc:
            raise ProviderUnavailable() from exc
        code = None
    else:
        code = f"{secrets.randbelow(10 ** settings.OTP_CODE_LENGTH):0{settings.OTP_CODE_LENGTH}d}"
    challenge = OTPChallenge.objects.create(phone_e164=phone, code_hash=make_password(code),
                                            expires_at=now + timedelta(minutes=5))
    body = {"challenge_id": str(challenge.id), "expires_at": challenge.expires_at}
    if code is not None:
        body["development_code"] = code
    return body


def consume_otp(phone, challenge_id, code):
    """Check and use up an OTP. Returns False for a wrong code; raises for expired/locked challenges.

    Must run inside a transaction (the challenge row is locked).
    """
    if settings.PHONE_AUTH_DISABLED:
        raise ProviderUnavailable("Phone sign-in is not configured yet.")
    challenge_id = serializers.UUIDField().run_validation(challenge_id)
    if not isinstance(code, str) or not re.fullmatch(rf"\d{{{settings.OTP_CODE_LENGTH}}}", code):
        raise ValidationError({"code": ["Enter the configured verification code."]})
    challenge = OTPChallenge.objects.select_for_update().filter(id=challenge_id, phone_e164=phone).first()
    if not challenge or challenge.consumed_at or challenge.expires_at <= timezone.now():
        raise ValidationError({"code": ["This code expired. Request a new one."]})
    if challenge.attempts >= 5:
        raise TooManyRequests("Too many code attempts. Request a new code.")
    challenge.attempts += 1
    if settings.ENVIRONMENT in {"staging", "production"}:
        try:
            valid = get_otp_provider().verify(phone, code)
        except MSG91Unavailable as exc:
            raise ProviderUnavailable() from exc
    else:
        valid = check_password(code, challenge.code_hash)
    if not valid:
        challenge.save(update_fields=["attempts", "updated_at"])
        return False
    challenge.consumed_at = timezone.now()
    challenge.save(update_fields=["attempts", "consumed_at", "updated_at"])
    return True


def partner_app_session(request, user):
    """Long-lived tokens only for a technician signing in from the partner app, never for staff accounts."""
    from domains.technicians.models import TechnicianProfile

    return (request.headers.get("X-NMPRO-Client") == "partner-app"
            and TechnicianProfile.objects.filter(user=user).exists() and not is_staff_account(user))


def require_partner_app_access(phone, allow_rejected=False):
    """Registered partners may sign in to follow their onboarding: under verification → pay the joining fee
    (only once verified) → wait for the admin to activate the account. Jobs stay locked until activation.
    The partner app also lets a rejected applicant in (allow_rejected) to read the reason and send new documents."""
    from rest_framework.exceptions import PermissionDenied

    from domains.technicians.models import TechnicianProfile

    profile = TechnicianProfile.objects.filter(user__phone_e164=phone).first()
    if not profile:
        raise PermissionDenied("This number is not registered as a NammaPros partner. Tap 'Request to join' first.")
    if profile.verification_status == "REJECTED" and not allow_rejected:
        raise PermissionDenied("Your application was not approved. Please contact NammaPros.")
    if profile.verification_status == "SUSPENDED":
        raise PermissionDenied("Your partner account is suspended. Please contact NammaPros.")


@method_decorator(csrf_protect_unless_app, name="dispatch")
class OTPRequestView(APIView):
    permission_classes = [AllowAny]
    authentication_classes = []
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = "otp_request"

    def post(self, request):
        phone = valid_phone(request.data.get("phone_e164"))
        if request.data.get("app") == "partner":
            require_partner_app_access(phone)
        return Response(issue_otp(phone))


@method_decorator(csrf_protect_unless_app, name="dispatch")
class OTPVerifyView(APIView):
    permission_classes = [AllowAny]
    authentication_classes = []
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = "otp_verify"

    @transaction.atomic
    def post(self, request):
        phone = valid_phone(request.data.get("phone_e164"))
        if request.data.get("app") == "partner":
            require_partner_app_access(phone)
        if not consume_otp(phone, request.data.get("challenge_id"), request.data.get("code")):
            return Response({"error": {"code": "INVALID_OTP", "message": "The code is incorrect.",
                                       "fields": {"code": ["The code is incorrect."]}, "request_id": ""}}, status=400)
        User = get_user_model()
        user, _ = User.objects.get_or_create(phone_e164=phone, defaults={"username": phone})
        login(request._request, user, backend="django.contrib.auth.backends.ModelBackend")
        request._request.session["privileged_verified_at"] = timezone.now().timestamp()
        tokens = issue_token_pair(user, partner_app=request.data.get("app") == "partner" and partner_app_session(request, user))
        return Response({"id": user.pk, "phone_e164": phone, **tokens})


def firebase_phone(id_token):
    """The +91 phone number a Firebase phone sign-in ID token proves. Raises a 400 for a bad token."""
    if settings.PHONE_AUTH_DISABLED:
        raise ProviderUnavailable("Phone sign-in is not configured yet.")
    if not id_token or not isinstance(id_token, str):
        raise ValidationError({"id_token": ["Firebase ID token is required."]})
    try:
        claims = FirebaseAuthProvider().verify_token(id_token)
    except FirebaseTokenInvalid as exc:
        raise ValidationError({"id_token": [str(exc) or "The sign-in code could not be verified."]}) from exc
    except FirebaseUnavailable as exc:
        raise ProviderUnavailable("Firebase sign-in is temporarily unavailable.") from exc
    return valid_phone(claims.get("phone_number", ""))


@method_decorator(csrf_protect_unless_app, name="dispatch")
class PartnerFirebaseAuthView(APIView):
    """NMPRO Partner app sign-in: Firebase sends and checks the SMS code, we check the partner and issue tokens."""

    permission_classes = [AllowAny]
    authentication_classes = []
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = "otp_verify"

    def post(self, request):
        phone = firebase_phone(request.data.get("id_token"))
        require_partner_app_access(phone, allow_rejected=True)
        User = get_user_model()
        user = User.objects.get(phone_e164=phone)
        if not user.is_active:
            raise PermissionDenied("Your partner account is inactive. Please contact NammaPros.")
        login(request._request, user, backend="django.contrib.auth.backends.ModelBackend")
        request._request.session["privileged_verified_at"] = timezone.now().timestamp()
        return Response({"id": user.pk, "phone_e164": phone,
                         **issue_token_pair(user, partner_app=partner_app_session(request, user))})


@method_decorator(csrf_protect, name="dispatch")
class FirebaseAuthView(APIView):
    """Customer-only authentication via Firebase Phone Auth OTP."""

    permission_classes = [AllowAny]
    authentication_classes = []
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = "otp_verify"

    def post(self, request):
        if settings.PHONE_AUTH_DISABLED:
            raise ProviderUnavailable("Phone sign-in is not configured yet.")
        from domains.administration.models import StaffRole
        from domains.notifications.models import NotificationPreference
        from domains.operations.models import OperationsGrant
        from domains.payments.models import FinanceGrant
        from domains.technicians.models import TechnicianAdminGrant

        id_token = request.data.get("id_token")
        if not id_token:
            raise ValidationError({"id_token": ["Firebase ID token is required."]})
        provider = FirebaseAuthProvider()
        try:
            claims = provider.verify_token(id_token)
        except FirebaseTokenInvalid as exc:
            return Response({"error": {"code": "INVALID_TOKEN", "message": str(exc), "request_id": ""}}, status=400)
        except FirebaseUnavailable as exc:
            raise ProviderUnavailable("Firebase sign-in is temporarily unavailable.") from exc

        phone = claims.get("phone_number", "")
        phone = valid_phone(phone)
        User = get_user_model()
        user, _ = User.objects.get_or_create(phone_e164=phone, defaults={"username": phone})
        if not user.is_active:
            raise PermissionDenied("This customer account is inactive.")
        if (
            user.is_staff
            or user.is_superuser
            or StaffRole.objects.filter(user=user).exists()
            or OperationsGrant.objects.filter(user=user).exists()
            or FinanceGrant.objects.filter(user=user).exists()
            or TechnicianAdminGrant.objects.filter(user=user).exists()
        ):
            raise PermissionDenied("Firebase OTP login is only for customer accounts. Staff must use the staff portal login.")
        CustomerProfile.objects.get_or_create(user=user)
        NotificationPreference.objects.get_or_create(
            user=user,
            defaults={"sms_opt_in": True, "whatsapp_opt_in": True, "email_opt_in": True},
        )
        login(request._request, user, backend="django.contrib.auth.backends.ModelBackend")
        request._request.session["privileged_verified_at"] = timezone.now().timestamp()
        tokens = issue_token_pair(user)
        return Response({"id": user.pk, "phone_e164": phone, "role": "CUSTOMER", **tokens})


def is_staff_account(user) -> bool:
    """Admin, operations or technician-review staff. Only they may sign in with a password."""
    from domains.administration.models import StaffRole
    from domains.operations.models import OperationsGrant
    from domains.technicians.models import TechnicianAdminGrant

    return bool(user.is_superuser or StaffRole.objects.filter(user=user).exists()
                or OperationsGrant.objects.filter(user=user).exists()
                or TechnicianAdminGrant.objects.filter(user=user).exists())


PASSWORD_MAX_FAILURES = 5
PASSWORD_LOCK_SECONDS = 15 * 60


def _normalise_identifier(raw: str) -> str:
    raw = raw.strip()
    digits = "".join(ch for ch in raw if ch.isdigit() or ch == "+")
    if digits.isdigit() and len(digits) == 10:
        return f"+91{digits}"
    return digits if digits.startswith("+") and len(digits) >= 11 else raw


@method_decorator(csrf_protect_unless_app, name="dispatch")
class PasswordLoginView(APIView):
    """Staff sign-in (admin and operations sites) with phone number or username and password.

    Customers and partners sign in with OTP; accounts without a staff role get the same "invalid
    credentials" answer as a wrong password. Five wrong passwords lock the account for 15 minutes.
    """
    permission_classes = [AllowAny]
    authentication_classes = []
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = "otp_verify"

    def post(self, request):
        from django.core.cache import cache

        identifier = _normalise_identifier(str(request.data.get("username") or request.data.get("phone_e164") or ""))
        password = request.data.get("password") or ""
        if not identifier or not password:
            raise ValidationError({"detail": "Enter your phone number or username and password."})
        lock_key = f"password-login-failures:{identifier.lower()}"
        if (cache.get(lock_key) or 0) >= PASSWORD_MAX_FAILURES:
            raise TooManyRequests("Too many wrong attempts. Try again in 15 minutes.")
        User = get_user_model()
        candidate = User.objects.filter(phone_e164=identifier).first() or User.objects.filter(username=identifier).first()
        user = authenticate(request._request, username=candidate.username, password=password) if candidate else None
        if not user or not user.is_active or not is_staff_account(user):
            failures = (cache.get(lock_key) or 0) + 1
            cache.set(lock_key, failures, PASSWORD_LOCK_SECONDS)
            return Response({"error": {"code": "INVALID_CREDENTIALS", "message": "Invalid phone number or password.",
                                       "fields": {}, "request_id": ""}}, status=401)
        cache.delete(lock_key)
        login(request._request, user, backend="django.contrib.auth.backends.ModelBackend")
        request._request.session["privileged_verified_at"] = timezone.now().timestamp()
        tokens = issue_token_pair(user)
        return Response({"id": user.pk, "phone_e164": user.phone_e164, **tokens})


class DevPhoneLoginView(APIView):
    permission_classes = [AllowAny]
    authentication_classes = []

    def post(self, request):
        if settings.ENVIRONMENT not in {"development", "test"}:
            raise PermissionDenied("Development phone login is disabled in managed environments.")
        phone = valid_phone(request.data.get("phone_e164"))
        User = get_user_model()
        user, _ = User.objects.get_or_create(phone_e164=phone, defaults={"username": phone, "is_active": True})
        if not user.is_active:
            raise PermissionDenied("User account is inactive.")
        login(request._request, user, backend="django.contrib.auth.backends.ModelBackend")
        request._request.session["privileged_verified_at"] = timezone.now().timestamp()
        tokens = issue_token_pair(user)
        return Response({"id": user.pk, "phone_e164": user.phone_e164, **tokens})


class RefreshTokenView(APIView):
    permission_classes = [AllowAny]
    authentication_classes = []

    @transaction.atomic
    def post(self, request):
        refresh = (request.data.get("refresh") or "").strip()
        if not refresh:
            raise ValidationError({"refresh": ["Refresh token is required."]})
        try:
            claims = decode_jwt(refresh, expected_type="refresh")
            jti = claims.get("jti", "")
            if BlacklistedRefreshToken.objects.filter(jti=jti).exists():
                raise AuthenticationFailed("Refresh token has been revoked.")
            User = get_user_model()
            user = User.objects.filter(pk=claims.get("sub"), is_active=True).first()
            if not user:
                raise AuthenticationFailed("User account not found or inactive.")
        except AuthenticationFailed as exc:
            return Response({"error": {"code": "INVALID_REFRESH", "message": str(exc.detail), "fields": {}, "request_id": ""}}, status=401)
        exp_dt = datetime.fromtimestamp(int(claims["exp"]), tz=dt_timezone.utc)
        BlacklistedRefreshToken.objects.get_or_create(jti=jti, defaults={"user": user, "expires_at": exp_dt})
        tokens = issue_token_pair(user, partner_app=partner_app_session(request, user))
        return Response(tokens)


class SessionView(APIView):
    """Always 200: tells the site whether the visitor is signed in (no error noise for guests)."""
    permission_classes = [AllowAny]

    def get(self, request):
        user = request.user
        if not user or not user.is_authenticated:
            return Response({"authenticated": False})
        return Response({"authenticated": True, "id": user.pk, "phone_e164": user.phone_e164})


class MeView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        profile = CustomerProfile.objects.filter(user=request.user).first()
        return Response({
            "id": request.user.pk,
            "customer_code": request.user.customer_code,
            "phone_e164": request.user.phone_e164,
            "username": request.user.username,
            "email": request.user.email,
            "full_name": profile.full_name if profile else request.user.get_full_name(),
            "alternate_phone": profile.alternate_phone if profile else "",
            "preferred_language": profile.preferred_language if profile else "en",
        })

    def patch(self, request):
        profile, _ = CustomerProfile.objects.get_or_create(user=request.user)
        for field in ("full_name", "alternate_phone", "preferred_language"):
            if field in request.data:
                setattr(profile, field, str(request.data[field])[:120])
        if "email" in request.data:
            request.user.email = serializers.EmailField(allow_blank=True).run_validation(request.data["email"])
            request.user.save(update_fields=["email"])
        profile.save()
        return self.get(request)


class LogoutView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request):
        refresh = (request.data.get("refresh") or "").strip()
        if refresh:
            try:
                claims = decode_jwt(refresh, expected_type="refresh")
                exp_dt = datetime.fromtimestamp(int(claims["exp"]), tz=dt_timezone.utc)
                BlacklistedRefreshToken.objects.get_or_create(
                    jti=claims.get("jti", ""),
                    defaults={"user": request.user, "expires_at": exp_dt},
                )
            except AuthenticationFailed:
                pass
        logout(request._request)
        return Response({"status": "signed_out"})
