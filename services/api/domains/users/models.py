from django.conf import settings
from django.contrib.auth.models import AbstractUser
from django.db import models

from common.models import UUIDStampedModel


class User(AbstractUser):
    phone_e164 = models.CharField(max_length=16, unique=True, null=True, blank=True)
    firebase_uid = models.CharField(max_length=128, unique=True, null=True, blank=True)
    customer_code = models.CharField(max_length=16, unique=True, null=True, blank=True)
    # No public registration or privileged role assignment endpoint in Phase 1.

    def save(self, *args, **kwargs):
        if not self.customer_code:
            from common.sequences import next_customer_code
            self.customer_code = next_customer_code()
        return super().save(*args, **kwargs)

    def __str__(self):
        return self.username


class OTPChallenge(UUIDStampedModel):
    phone_e164 = models.CharField(max_length=16, db_index=True)
    code_hash = models.CharField(max_length=128)
    expires_at = models.DateTimeField()
    attempts = models.PositiveSmallIntegerField(default=0)
    consumed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        indexes = [models.Index(fields=["phone_e164", "-created_at"])]


class CustomerProfile(UUIDStampedModel):
    user = models.OneToOneField("users.User", on_delete=models.CASCADE, related_name="customer_profile")
    full_name = models.CharField(max_length=120, blank=True)
    alternate_phone = models.CharField(max_length=16, blank=True)
    preferred_language = models.CharField(max_length=20, default="en")
    support_notes = models.TextField(blank=True)


class BlacklistedRefreshToken(UUIDStampedModel):
    jti = models.CharField(max_length=64, unique=True)
    user = models.ForeignKey("users.User", on_delete=models.CASCADE)
    expires_at = models.DateTimeField()


class DataRequest(UUIDStampedModel):
    """A person's request to download or delete their personal data (DPDP Act)."""
    KINDS = [("EXPORT", "Copy of my data"), ("DELETE", "Delete my account")]
    STATUSES = [("RECEIVED", "Received"), ("COMPLETED", "Completed"), ("REJECTED", "Rejected")]

    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, related_name="data_requests")
    phone_e164 = models.CharField(max_length=16)
    kind = models.CharField(max_length=8, choices=KINDS)
    status = models.CharField(max_length=10, choices=STATUSES, default="RECEIVED")
    reason = models.CharField(max_length=300, blank=True, default="")
    resolution_note = models.CharField(max_length=300, blank=True, default="")
    completed_at = models.DateTimeField(null=True, blank=True)
    handled_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
                                   related_name="+")


class PartnerRestoreCredential(UUIDStampedModel):
    """An Android Restore Credentials key (a WebAuthn ES256 key the partner app creates after sign-in).
    It moves to a partner's new phone during device setup and signs them back in without an SMS code."""
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="restore_credentials")
    credential_id = models.CharField(max_length=512, unique=True)  # base64url, as the app reports it
    public_key = models.BinaryField()  # uncompressed P-256 point (65 bytes)
    sign_count = models.BigIntegerField(default=0)
    last_used_at = models.DateTimeField(null=True, blank=True)
