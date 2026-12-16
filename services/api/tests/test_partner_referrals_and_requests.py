"""Partner app: invite-a-partner referrals, online payments in earnings, and the deletion-request email."""
from django.contrib.auth import get_user_model
from django.core import mail
from django.utils import timezone
from rest_framework.test import APIClient

from domains.payments.models import Payment
from domains.technicians.models import TechnicianProfile
from tests.test_partner_app import join, setup, working_tech  # noqa: F401  (pytest fixtures)

User = get_user_model()


def test_partner_shares_code_and_counts_who_joined_with_it(working_tech, setup):  # noqa: F811
    tech = working_tech["tech"]
    tech.refresh_from_db()
    code = tech.employee_code
    assert code
    me = working_tech["client"].get("/api/v1/technicians/me/").json()
    assert me["referral_code"] == code

    joined = join(APIClient(), setup, phone="9840055501", referral_code=code.lower())
    assert joined.status_code == 201, joined.content
    newcomer = TechnicianProfile.objects.get(user__phone_e164="+919840055501")
    assert newcomer.referred_by_id == tech.id

    unknown = join(APIClient(), setup, phone="9840055502", referral_code="NOPE123")
    assert unknown.status_code == 201, unknown.content
    assert TechnicianProfile.objects.get(user__phone_e164="+919840055502").referred_by is None

    stats = working_tech["client"].get("/api/v1/technicians/referrals/").json()
    assert stats == {"code": code, "joined": 1, "verified": 0}
    TechnicianProfile.objects.filter(pk=newcomer.pk).update(verification_status="VERIFIED")
    assert working_tech["client"].get("/api/v1/technicians/referrals/").json()["verified"] == 1
    assert APIClient().get("/api/v1/technicians/referrals/").status_code in (401, 403)


def test_earnings_also_show_what_customers_paid_online(working_tech):  # noqa: F811
    job = working_tech["jobs"][0]
    Payment.objects.create(booking=job.booking, provider_payment_id="pay_online_1", amount_paise=45000, currency="INR",
                           status="CAPTURED", payment_type="INITIAL", payment_method="ONLINE", verified_at=timezone.now())
    Payment.objects.create(booking=job.booking, provider_payment_id="pay_online_failed", amount_paise=99900, currency="INR",
                           status="FAILED", payment_type="INITIAL", payment_method="ONLINE", verified_at=timezone.now())
    report = working_tech["client"].get("/api/v1/technicians/earnings/report/", {"period": "day"}).json()
    assert report["totals"]["CASH"] == 30000 and report["totals"]["ALL"] == 30000
    assert report["totals"]["ONLINE"] == 45000
    # Online payments for a job that is not finished yet do not count.
    job.status = "IN_PROGRESS"
    job.save(update_fields=["status"])
    report = working_tech["client"].get("/api/v1/technicians/earnings/report/", {"period": "day"}).json()
    assert report["totals"]["ONLINE"] == 0


def test_deletion_request_emails_support_when_smtp_is_on(working_tech, settings, django_capture_on_commit_callbacks):  # noqa: F811
    settings.EMAIL_BACKEND = "django.core.mail.backends.locmem.EmailBackend"
    settings.EMAIL_PROVIDER = "SMTP"
    settings.EMAIL_FROM_ADDRESS = "no-reply@nammapros.com"
    settings.SUPPORT_EMAIL = "support@nammapros.com"
    with django_capture_on_commit_callbacks(execute=True):
        created = working_tech["client"].post("/api/v1/account/data-requests/", {"reason": "Leaving"}, format="json")
    assert created.status_code == 201
    assert len(mail.outbox) == 1
    message = mail.outbox[0]
    assert message.to == ["support@nammapros.com"]
    assert "+919840033445" in message.subject
    assert "Partner: Arun" in message.body and "Leaving" in message.body

    # Asking again does not send a second email.
    with django_capture_on_commit_callbacks(execute=True):
        again = working_tech["client"].post("/api/v1/account/data-requests/", {}, format="json")
    assert again.status_code == 200 and len(mail.outbox) == 1


def test_deletion_request_without_smtp_sends_nothing(working_tech, settings, django_capture_on_commit_callbacks):  # noqa: F811
    settings.EMAIL_BACKEND = "django.core.mail.backends.locmem.EmailBackend"
    settings.EMAIL_PROVIDER = ""
    with django_capture_on_commit_callbacks(execute=True):
        assert working_tech["client"].post("/api/v1/account/data-requests/", {}, format="json").status_code == 201
    assert mail.outbox == []


def test_join_with_city_only_and_no_areas(setup):  # noqa: F811
    joined = join(APIClient(), setup, phone="9840055503", zone_ids="")
    assert joined.status_code == 201, joined.content
    assert TechnicianProfile.objects.get(user__phone_e164="+919840055503").requested_zone_ids == []
