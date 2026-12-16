"""Android Restore Credentials: the partner app registers a restore key after sign-in and uses it on a new phone.

A small software authenticator stands in for Android's Credential Manager: it builds the same WebAuthn JSON
(CreateRestoreCredentialResponse.responseJson and RestoreCredential.authenticationResponseJson)."""
import base64
import hashlib
import json
import os
import struct

import pytest
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec
from django.contrib.auth import get_user_model
from rest_framework.test import APIClient

from domains.administration.models import StaffRole
from domains.technicians.models import TechnicianProfile
from domains.users.models import PartnerRestoreCredential

User = get_user_model()
APP = {"HTTP_X_NMPRO_CLIENT": "partner-app"}
ORIGIN = "android:apk-key-hash:test-signing-cert-hash"


def b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def cbor(value) -> bytes:
    def head(major, n):
        if n < 24:
            return bytes([major << 5 | n])
        for info, size in ((24, 1), (25, 2), (26, 4), (27, 8)):
            if n < 1 << (8 * size):
                return bytes([major << 5 | info]) + n.to_bytes(size, "big")
    if isinstance(value, int):
        return head(0, value) if value >= 0 else head(1, -1 - value)
    if isinstance(value, bytes):
        return head(2, len(value)) + value
    if isinstance(value, str):
        return head(3, len(value.encode())) + value.encode()
    if isinstance(value, dict):
        return head(5, len(value)) + b"".join(cbor(k) + cbor(v) for k, v in value.items())
    raise TypeError(value)


class FakeAndroidAuthenticator:
    def __init__(self, rp_id="nammapros.com", origin=ORIGIN):
        self.key = ec.generate_private_key(ec.SECP256R1())
        self.cred_id = os.urandom(32)
        self.rp_id, self.origin = rp_id, origin
        self.count = 0
        self.user_handle = None

    def _client_data(self, kind, challenge):
        return json.dumps({"type": kind, "challenge": challenge, "origin": self.origin}).encode()

    def create(self, options):
        self.user_handle = options["user"]["id"]
        numbers = self.key.public_key().public_numbers()
        cose = {1: 2, 3: -7, -1: 1, -2: numbers.x.to_bytes(32, "big"), -3: numbers.y.to_bytes(32, "big")}
        auth_data = (hashlib.sha256(options["rp"]["id"].encode()).digest() + bytes([0x45]) + struct.pack(">I", 0)
                     + bytes(16) + struct.pack(">H", len(self.cred_id)) + self.cred_id + cbor(cose))
        attestation = cbor({"fmt": "none", "attStmt": {}, "authData": auth_data})
        return json.dumps({"id": b64(self.cred_id), "rawId": b64(self.cred_id), "type": "public-key",
                           "response": {"clientDataJSON": b64(self._client_data("webauthn.create", options["challenge"])),
                                        "attestationObject": b64(attestation)}})

    def get(self, options, count=None):
        self.count = self.count if count is None else count
        client = self._client_data("webauthn.get", options["challenge"])
        auth_data = hashlib.sha256(self.rp_id.encode()).digest() + bytes([0x00]) + struct.pack(">I", self.count)
        signature = self.key.sign(auth_data + hashlib.sha256(client).digest(), ec.ECDSA(hashes.SHA256()))
        return {"id": b64(self.cred_id), "rawId": b64(self.cred_id), "type": "public-key",
                "response": {"clientDataJSON": b64(client), "authenticatorData": b64(auth_data),
                             "signature": b64(signature), "userHandle": self.user_handle}}


@pytest.fixture
def partner(db, settings):
    from django.core.cache import cache

    cache.clear()
    settings.RESTORE_CREDENTIAL_RP_ID = "nammapros.com"
    settings.RESTORE_CREDENTIAL_ORIGINS = []
    user = User.objects.create_user(username="+919840077001", phone_e164="+919840077001")
    TechnicianProfile.objects.create(user=user, display_name="Kumar", verification_status="VERIFIED",
                                     is_active=True, app_login_enabled=True)
    return user


def signed_in(user):
    client = APIClient()
    client.force_authenticate(user=user)
    return client


def register(user, authenticator=None):
    authenticator = authenticator or FakeAndroidAuthenticator()
    client = signed_in(user)
    options = client.post("/api/v1/auth/restore/register/options/", format="json", **APP)
    assert options.status_code == 200, options.content
    created = client.post("/api/v1/auth/restore/register/", {"response": authenticator.create(options.json())},
                          format="json", **APP)
    return authenticator, created


def restore(authenticator, **kwargs):
    client = APIClient(enforce_csrf_checks=True)
    options = client.post("/api/v1/auth/restore/options/", format="json", **APP).json()
    return client.post("/api/v1/auth/restore/sign-in/", {"response": authenticator.get(options, **kwargs)},
                       format="json", **APP)


def test_partner_registers_restore_key_and_signs_in_on_new_phone(partner, settings):
    from common.jwt import decode_jwt

    authenticator, created = register(partner)
    assert created.status_code == 201, created.content
    key = PartnerRestoreCredential.objects.get(user=partner)
    assert created.json()["credential_id"] == key.credential_id == b64(authenticator.cred_id)

    options = APIClient().post("/api/v1/auth/restore/options/", format="json").json()
    assert options["rpId"] == "nammapros.com" and options["allowCredentials"] == []

    signin = restore(authenticator)
    assert signin.status_code == 200, signin.content
    body = signin.json()
    assert body["id"] == partner.pk and body["phone_e164"] == "+919840077001"
    claims = decode_jwt(body["access"], expected_type="access")
    assert claims["sub"] == str(partner.pk)
    assert claims["exp"] - claims["iat"] == settings.PARTNER_ACCESS_SECONDS
    refresh = decode_jwt(body["refresh"], expected_type="refresh")
    assert refresh["exp"] - refresh["iat"] == settings.PARTNER_REFRESH_SECONDS
    key.refresh_from_db()
    assert key.last_used_at is not None

    me = APIClient().get("/api/v1/technicians/me/", HTTP_AUTHORIZATION=f"Bearer {body['access']}", **APP)
    assert me.status_code == 200


def test_restore_outside_the_partner_app_gets_short_web_tokens(partner, settings):
    from common.jwt import decode_jwt

    authenticator, _ = register(partner)
    client = APIClient()
    options = client.post("/api/v1/auth/restore/options/", format="json").json()
    signin = client.post("/api/v1/auth/restore/sign-in/", {"response": authenticator.get(options)}, format="json")
    assert signin.status_code == 200, signin.content
    claims = decode_jwt(signin.json()["access"], expected_type="access")
    assert claims["exp"] - claims["iat"] == settings.JWT_ACCESS_SECONDS


def test_restore_refuses_forged_replayed_and_unknown_keys(partner):
    authenticator, _ = register(partner)
    client = APIClient()

    options = client.post("/api/v1/auth/restore/options/", format="json").json()
    assertion = authenticator.get(options)
    assert client.post("/api/v1/auth/restore/sign-in/", {"response": assertion}, format="json").status_code == 200
    # The same assertion (same challenge) cannot be used twice.
    assert client.post("/api/v1/auth/restore/sign-in/", {"response": assertion}, format="json").status_code == 401

    # Signed by another key.
    impostor = FakeAndroidAuthenticator()
    impostor.cred_id, impostor.user_handle = authenticator.cred_id, authenticator.user_handle
    options = client.post("/api/v1/auth/restore/options/", format="json").json()
    assert client.post("/api/v1/auth/restore/sign-in/", {"response": impostor.get(options)},
                       format="json").status_code == 401

    # A key the server never registered.
    options = client.post("/api/v1/auth/restore/options/", format="json").json()
    assert client.post("/api/v1/auth/restore/sign-in/", {"response": FakeAndroidAuthenticator().get(options)},
                       format="json").status_code == 401

    # A made-up challenge.
    options = {"challenge": b64(b"not-a-server-challenge")}
    assert client.post("/api/v1/auth/restore/sign-in/", {"response": authenticator.get(options)},
                       format="json").status_code == 401

    # A key made for another site.
    other_site = FakeAndroidAuthenticator(rp_id="evil.example")
    other_site.key, other_site.cred_id, other_site.user_handle = (authenticator.key, authenticator.cred_id,
                                                                  authenticator.user_handle)
    options = client.post("/api/v1/auth/restore/options/", format="json").json()
    assert client.post("/api/v1/auth/restore/sign-in/", {"response": other_site.get(options)},
                       format="json").status_code == 401

    # A sign-in challenge cannot be used to register.
    sign_in_options = client.post("/api/v1/auth/restore/options/", format="json").json()
    fake_create = {"challenge": sign_in_options["challenge"], "rp": {"id": "nammapros.com"}, "user": {"id": "eA"}}
    bad = signed_in(partner).post("/api/v1/auth/restore/register/",
                                  {"response": FakeAndroidAuthenticator().create(fake_create)}, format="json")
    assert bad.status_code == 401
    assert client.post("/api/v1/auth/restore/sign-in/", {"response": "{}"}, format="json").status_code == 400


def test_restore_refuses_a_copied_key_whose_counter_goes_backwards(partner):
    authenticator, _ = register(partner)
    assert restore(authenticator, count=5).status_code == 200
    assert restore(authenticator, count=3).status_code == 401
    assert restore(authenticator, count=6).status_code == 200


def test_restore_checks_the_app_origin_when_configured(partner, settings):
    settings.RESTORE_CREDENTIAL_ORIGINS = ["android:apk-key-hash:real-play-signing-key"]
    authenticator, created = register(partner)
    assert created.status_code == 401
    authenticator, created = register(partner, FakeAndroidAuthenticator(origin="android:apk-key-hash:real-play-signing-key"))
    assert created.status_code == 201
    assert restore(authenticator).status_code == 200

    settings.RESTORE_CREDENTIAL_ORIGINS = []
    web, created = register(partner, FakeAndroidAuthenticator(origin="https://nammapros.com"))
    assert created.status_code == 401


@pytest.mark.parametrize("status", ["REJECTED", "SUSPENDED"])
def test_rejected_and_suspended_partners_cannot_restore_or_register(partner, status):
    authenticator, _ = register(partner)
    TechnicianProfile.objects.filter(user=partner).update(verification_status=status)
    refused = restore(authenticator)
    assert refused.status_code == 403
    assert "access" not in refused.json()
    assert signed_in(partner).post("/api/v1/auth/restore/register/options/", format="json").status_code == 403


def test_inactive_partner_cannot_restore(partner):
    authenticator, _ = register(partner)
    User.objects.filter(pk=partner.pk).update(is_active=False)
    assert restore(authenticator).status_code == 403


def test_staff_and_customers_cannot_register_or_restore(partner):
    customer = User.objects.create_user(username="+919840077002", phone_e164="+919840077002")
    assert signed_in(customer).post("/api/v1/auth/restore/register/options/", format="json").status_code == 403

    staff = User.objects.create_user(username="+919840077003", phone_e164="+919840077003")
    TechnicianProfile.objects.create(user=staff, display_name="Staff tech", verification_status="VERIFIED")
    StaffRole.objects.create(user=staff, role="SUPER_ADMIN", assigned_by=staff)
    assert signed_in(staff).post("/api/v1/auth/restore/register/options/", format="json").status_code == 403

    # A key registered while the account was a plain partner stops working once it becomes staff.
    authenticator, created = register(partner)
    assert created.status_code == 201
    StaffRole.objects.create(user=partner, role="SUPER_ADMIN", assigned_by=staff)
    assert restore(authenticator).status_code == 403

    assert APIClient().post("/api/v1/auth/restore/register/options/", format="json").status_code in (401, 403)


def test_register_challenge_belongs_to_the_signed_in_partner(partner):
    other = User.objects.create_user(username="+919840077004", phone_e164="+919840077004")
    TechnicianProfile.objects.create(user=other, display_name="Other", verification_status="VERIFIED")
    options = signed_in(partner).post("/api/v1/auth/restore/register/options/", format="json").json()
    response = FakeAndroidAuthenticator().create(options)
    assert signed_in(other).post("/api/v1/auth/restore/register/", {"response": response},
                                 format="json").status_code == 401
    assert not PartnerRestoreCredential.objects.exists()


def test_sign_out_revokes_key_and_partner_keeps_at_most_five(partner):
    authenticator, _ = register(partner)
    revoked = signed_in(partner).post("/api/v1/auth/restore/revoke/",
                                      {"credential_id": b64(authenticator.cred_id)}, format="json")
    assert revoked.status_code == 200 and revoked.json()["revoked"] == 1
    assert restore(authenticator).status_code == 401

    for _ in range(7):
        register(partner)
    assert PartnerRestoreCredential.objects.filter(user=partner).count() == 5
    assert signed_in(partner).post("/api/v1/auth/restore/revoke/", {}, format="json").json()["revoked"] == 5


def test_account_deletion_removes_restore_keys(partner):
    from domains.users.data_rights import anonymize_user

    authenticator, _ = register(partner)
    anonymize_user(partner, partner)
    assert not PartnerRestoreCredential.objects.filter(user=partner).exists()
    assert restore(authenticator).status_code == 401
