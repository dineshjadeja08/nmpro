"""Partner app additions: registration extras (alt number, email, GPS, service agreement), the partner wallet
(recharge by payment link, ₹ per accepted lead, joining fee from the first recharge, staff refunds) and Expo push."""
import json
from unittest import mock

import pytest
from rest_framework.test import APIClient
from test_job_broadcast import area, booking, tech  # noqa: F401  (area is a fixture)
from test_partner_app import join, setup  # noqa: F401  (setup is a fixture)

from domains.administration.models import StaffRole
from domains.notifications.models import DeviceToken
from domains.technicians.models import (
    JobAssignment,
    JobOffer,
    PartnerWallet,
    TechnicianJoiningFee,
    TechnicianProfile,
    WalletRecharge,
    WalletTransaction,
)
from domains.technicians.wallet import complete_recharge


@pytest.fixture
def wallet_on(settings):
    settings.PARTNER_WALLET_ENABLED = True
    settings.WALLET_RECHARGE_PAISE = 600000
    settings.WALLET_LEAD_CHARGE_PAISE = 15000
    settings.WALLET_LOW_BALANCE_PAISE = 50000
    settings.WALLET_JOINING_FEE_PAISE = 150000
    settings.EXPO_PUSH_ENABLED = False
    return settings


def fund(profile, paise):
    wallet, _ = PartnerWallet.objects.get_or_create(technician=profile)
    wallet.balance_paise = paise
    wallet.save()
    return wallet


# ---- registration extras ----

def test_join_stores_alt_number_email_gps_and_terms(setup, wallet_on):  # noqa: F811
    response = join(APIClient(), setup, alt_phone="9840099887", email="ravi@example.com", latitude="13.085000",
                    longitude="80.210000", terms_accepted="true")
    assert response.status_code == 201, response.content
    profile = TechnicianProfile.objects.get(user__phone_e164="+919840011223")
    assert profile.alternate_phone == "+919840099887"
    assert profile.email == "ravi@example.com"
    assert str(profile.join_latitude) == "13.085000" and str(profile.join_longitude) == "80.210000"
    assert profile.terms_accepted_at is not None and profile.terms_version == wallet_on.PARTNER_TERMS_VERSION


def test_join_needs_the_service_agreement_while_the_wallet_is_on(setup, wallet_on):  # noqa: F811
    response = join(APIClient(), setup)
    assert response.status_code == 400
    assert "terms_accepted" in response.content.decode()


def test_join_extras_stay_optional_without_the_wallet(setup, settings):  # noqa: F811
    settings.PARTNER_WALLET_ENABLED = False
    assert join(APIClient(), setup).status_code == 201
    profile = TechnicianProfile.objects.get(user__phone_e164="+919840011223")
    assert profile.alternate_phone == "" and profile.join_latitude is None and profile.terms_accepted_at is None


def test_join_rejects_a_bad_alternative_number(setup, settings):  # noqa: F811
    settings.PARTNER_WALLET_ENABLED = False
    assert join(APIClient(), setup, alt_phone="12345").status_code == 400


# ---- lead charge ----

def test_accepting_a_lead_charges_the_wallet(area, wallet_on, django_capture_on_commit_callbacks):  # noqa: F811
    a = tech(area, "+919840080001")
    fund(a, 100000)
    with django_capture_on_commit_callbacks(execute=True):
        job = booking(area, 10, "NP-W-1")
    offer = JobOffer.objects.get(booking=job, technician=a)
    assert a.client.post(f"/api/v1/technicians/job-offers/{offer.id}/accept/").status_code == 200
    wallet = PartnerWallet.objects.get(technician=a)
    assert wallet.balance_paise == 85000
    tx = WalletTransaction.objects.get(wallet=wallet, kind="LEAD")
    assert tx.amount_paise == -15000 and tx.assignment.booking == job and tx.balance_after_paise == 85000
    shown = a.client.get("/api/v1/technicians/wallet/").json()["transactions"][0]
    assert shown["kind"] == "LEAD" and shown["job"]["booking_reference"] == "NP-W-1" and shown["job"]["service"]


def test_low_balance_cannot_accept_and_nothing_is_assigned(area, wallet_on, django_capture_on_commit_callbacks):  # noqa: F811
    a = tech(area, "+919840080002")
    fund(a, 20000)
    with django_capture_on_commit_callbacks(execute=True):
        job = booking(area, 11, "NP-W-2")
    offer = JobOffer.objects.get(booking=job, technician=a)
    fund(a, 10000)  # spent elsewhere after the offer went out
    response = a.client.post(f"/api/v1/technicians/job-offers/{offer.id}/accept/")
    assert response.status_code == 402
    offer.refresh_from_db()
    assert offer.status == "OFFERED"
    assert not JobAssignment.objects.filter(booking=job).exists()
    assert PartnerWallet.objects.get(technician=a).balance_paise == 10000


def test_partners_who_cannot_pay_for_a_lead_are_not_offered_it(area, wallet_on, django_capture_on_commit_callbacks):  # noqa: F811
    rich, poor = tech(area, "+919840080003"), tech(area, "+919840080004")
    fund(rich, 15000)
    fund(poor, 14999)
    with django_capture_on_commit_callbacks(execute=True):
        job = booking(area, 12, "NP-W-3")
    assert set(JobOffer.objects.filter(booking=job).values_list("technician_id", flat=True)) == {rich.id}


def test_no_charge_while_the_wallet_is_off(area, settings, django_capture_on_commit_callbacks):  # noqa: F811
    settings.PARTNER_WALLET_ENABLED = False
    a = tech(area, "+919840080005")
    with django_capture_on_commit_callbacks(execute=True):
        job = booking(area, 13, "NP-W-4")
    offer = JobOffer.objects.get(booking=job, technician=a)
    assert a.client.post(f"/api/v1/technicians/job-offers/{offer.id}/accept/").status_code == 200
    assert not WalletTransaction.objects.exists()


# ---- recharge ----

class FakeProvider:
    def __init__(self, link_status="created", amount_paid=0):
        self.link_status, self.amount_paid = link_status, amount_paid
        self.created = []

    def create_payment_link(self, amount_paise, reference_id, description, phone, notes):
        self.created.append({"amount": amount_paise, "notes": notes, "phone": phone})
        return {"id": "plink_1", "amount": amount_paise, "short_url": "https://rzp.io/i/abc"}

    def fetch_payment_link(self, link_id):
        return {"id": link_id, "status": self.link_status, "amount_paid": self.amount_paid,
                "payments": [{"payment_id": "pay_1"}] if self.link_status == "paid" else []}

    def verify_webhook(self, raw, signature):
        return signature == "good"


@pytest.fixture
def razorpay_on(settings):
    settings.RAZORPAY_ENABLED = True
    settings.RAZORPAY_KEY_ID = "rzp_test_x"
    return settings


def new_partner(area, phone, fee_paid):  # noqa: F811
    profile = tech(area, phone)
    if not fee_paid:
        TechnicianJoiningFee.objects.filter(technician=profile).update(status="PENDING", paid_at=None, valid_until=None)
    return profile


def test_recharge_returns_a_payment_link(area, wallet_on, razorpay_on):  # noqa: F811
    a = new_partner(area, "+919840080010", fee_paid=True)
    provider = FakeProvider()
    with mock.patch("domains.payments.services.get_provider", return_value=provider):
        response = a.client.post("/api/v1/technicians/wallet/recharge/", {}, format="json")
    assert response.status_code == 201, response.content
    assert response.json()["payment_url"] == "https://rzp.io/i/abc"
    recharge = WalletRecharge.objects.get()
    assert recharge.amount_paise == 600000 and recharge.provider_link_id == "plink_1" and recharge.status == "PENDING"
    assert provider.created[0]["notes"]["wallet_recharge_id"] == str(recharge.id)


def test_first_recharge_pays_the_joining_fee_and_credits_the_rest(area, wallet_on):  # noqa: F811
    a = new_partner(area, "+919840080011", fee_paid=False)
    wallet = fund(a, 0)
    recharge = WalletRecharge.objects.create(wallet=wallet, amount_paise=600000, provider_link_id="plink_2")
    complete_recharge(recharge.id, "pay_2", 600000)
    complete_recharge(recharge.id, "pay_2", 600000)  # webhook and status check both report it
    wallet.refresh_from_db()
    assert wallet.balance_paise == 450000
    kinds = list(WalletTransaction.objects.filter(wallet=wallet).order_by("created_at").values_list("kind", "amount_paise"))
    assert kinds == [("RECHARGE", 600000), ("JOINING_FEE", -150000)]
    fee = TechnicianJoiningFee.objects.get(technician=a)
    assert fee.settled and fee.membership_active and fee.amount_paise == 150000


def test_later_recharges_are_credited_in_full(area, wallet_on):  # noqa: F811
    a = new_partner(area, "+919840080012", fee_paid=True)
    wallet = fund(a, 1000)
    recharge = WalletRecharge.objects.create(wallet=wallet, amount_paise=600000, provider_link_id="plink_3")
    complete_recharge(recharge.id, "pay_3", 600000)
    wallet.refresh_from_db()
    assert wallet.balance_paise == 601000


def test_a_wrong_amount_is_not_credited(area, wallet_on):  # noqa: F811
    a = new_partner(area, "+919840080013", fee_paid=True)
    wallet = fund(a, 0)
    recharge = WalletRecharge.objects.create(wallet=wallet, amount_paise=600000, provider_link_id="plink_4")
    complete_recharge(recharge.id, "pay_4", 100)
    recharge.refresh_from_db()
    assert recharge.status == "PENDING" and PartnerWallet.objects.get(id=wallet.id).balance_paise == 0


def test_wallet_screen_picks_up_a_paid_link_without_the_webhook(area, wallet_on, razorpay_on):  # noqa: F811
    a = new_partner(area, "+919840080014", fee_paid=True)
    wallet = fund(a, 0)
    WalletRecharge.objects.create(wallet=wallet, amount_paise=600000, provider_link_id="plink_5")
    with mock.patch("domains.payments.services.get_provider", return_value=FakeProvider("paid", 600000)):
        body = a.client.get("/api/v1/technicians/wallet/").json()
    assert body["balance_paise"] == 600000
    assert body["lead_charge_paise"] == 15000 and body["low_balance_paise"] == 50000
    assert body["transactions"][0]["kind"] == "RECHARGE"


def test_payment_link_webhook_credits_the_wallet(area, wallet_on, razorpay_on, settings):  # noqa: F811
    settings.RAZORPAY_WEBHOOK_SECRET = "whsec"
    a = new_partner(area, "+919840080015", fee_paid=True)
    wallet = fund(a, 0)
    WalletRecharge.objects.create(wallet=wallet, amount_paise=600000, provider_link_id="plink_6")
    payload = {"event": "payment_link.paid", "payload": {
        "payment_link": {"entity": {"id": "plink_6", "amount_paid": 600000, "status": "paid"}},
        "payment": {"entity": {"id": "pay_6", "amount": 600000, "order_id": "order_6"}}}}
    with mock.patch("domains.payments.views.get_provider", return_value=FakeProvider()):
        response = APIClient().post("/api/v1/payments/razorpay/webhook/", data=json.dumps(payload),
                                    content_type="application/json", HTTP_X_RAZORPAY_SIGNATURE="good")
    assert response.status_code == 200, response.content
    assert PartnerWallet.objects.get(id=wallet.id).balance_paise == 600000


def test_wallet_is_hidden_while_switched_off(area, settings):  # noqa: F811
    settings.PARTNER_WALLET_ENABLED = False
    a = tech(area, "+919840080016")
    assert a.client.get("/api/v1/technicians/wallet/").status_code == 404
    assert a.client.post("/api/v1/technicians/wallet/recharge/", {}, format="json").status_code == 404


def test_staff_can_refund_a_lead(area, wallet_on):  # noqa: F811
    a = tech(area, "+919840080017")
    fund(a, 0)
    from django.contrib.auth import get_user_model

    staff = get_user_model().objects.create_user(username="+919800000901", phone_e164="+919800000901")
    StaffRole.objects.create(user=staff, role="FINANCE_ADMIN", assigned_by=staff)
    client = APIClient()
    client.force_authenticate(user=staff)
    response = client.post(f"/api/v1/admin/technicians/{a.id}/wallet/",
                           {"kind": "REFUND", "amount_paise": 15000, "note": "Customer cancelled NP-1"}, format="json")
    assert response.status_code == 201, response.content
    assert response.json()["balance_paise"] == 15000
    negative = client.post(f"/api/v1/admin/technicians/{a.id}/wallet/",
                           {"kind": "ADJUSTMENT", "amount_paise": -20000, "note": "x"}, format="json")
    assert negative.status_code == 400


def test_partners_cannot_adjust_wallets(area, wallet_on):  # noqa: F811
    a = tech(area, "+919840080018")
    response = a.client.post(f"/api/v1/admin/technicians/{a.id}/wallet/",
                             {"kind": "REFUND", "amount_paise": 15000, "note": "x"}, format="json")
    assert response.status_code == 403


def test_staff_can_record_cash_credit_and_manual_deduction(area):  # noqa: F811
    partner = tech(area, "+919840080020")
    from django.contrib.auth import get_user_model

    staff = get_user_model().objects.create_user(username="+919800000904", phone_e164="+919800000904")
    StaffRole.objects.create(user=staff, role="FINANCE_ADMIN", assigned_by=staff)
    client = APIClient()
    client.force_authenticate(user=staff)
    url = f"/api/v1/admin/technicians/{partner.id}/wallet/"

    credited = client.post(url, {"kind": "ADJUSTMENT", "amount_paise": 50000,
                                 "note": "Cash received · Ref RC-1: Partner paid at office"}, format="json")
    assert credited.status_code == 201, credited.content
    assert credited.json()["balance_paise"] == 50000
    assert credited.json()["transactions"][0]["note"].startswith("Cash received")

    deducted = client.post(url, {"kind": "ADJUSTMENT", "amount_paise": -20000,
                                 "note": "Manual deduction: Correction"}, format="json")
    assert deducted.status_code == 201, deducted.content
    assert deducted.json()["balance_paise"] == 30000
    assert [tx["amount_paise"] for tx in deducted.json()["transactions"][:2]] == [-20000, 50000]


def test_wallet_balance_in_technician_directory_is_finance_only(area):  # noqa: F811
    partner = tech(area, "+919840080019")
    fund(partner, 32500)
    from django.contrib.auth import get_user_model

    finance = get_user_model().objects.create_user(username="+919800000902", phone_e164="+919800000902")
    verifier = get_user_model().objects.create_user(username="+919800000903", phone_e164="+919800000903")
    StaffRole.objects.create(user=finance, role="FINANCE_ADMIN", assigned_by=finance)
    StaffRole.objects.create(user=verifier, role="TECHNICIAN_VERIFIER", assigned_by=finance)

    client = APIClient()
    client.force_authenticate(user=finance)
    result = client.get("/api/v1/admin/technicians/")
    assert result.status_code == 200
    row = next(item for item in result.json()["results"] if item["id"] == str(partner.id))
    assert row["wallet_balance_paise"] == 32500

    client.force_authenticate(user=verifier)
    result = client.get("/api/v1/admin/technicians/")
    assert result.status_code == 200
    row = next(item for item in result.json()["results"] if item["id"] == str(partner.id))
    assert "wallet_balance_paise" not in row


# ---- Expo push ----

class FakeResponse:
    def __init__(self, tickets):
        self.tickets = tickets

    def raise_for_status(self):
        return None

    def json(self):
        return {"data": self.tickets}


def test_new_job_offer_is_pushed_to_the_partner_app(area, settings, django_capture_on_commit_callbacks):  # noqa: F811
    settings.PARTNER_WALLET_ENABLED = False
    settings.EXPO_PUSH_ENABLED = True
    a = tech(area, "+919840080020")
    DeviceToken.objects.create(user=a.user, platform="ANDROID", token="ExponentPushToken[abc]")
    DeviceToken.objects.create(user=a.user, platform="ANDROID", token="ExponentPushToken[old]")
    tickets = [{"status": "ok"}, {"status": "error", "details": {"error": "DeviceNotRegistered"}}]
    with mock.patch("domains.notifications.expo_push.requests.post", return_value=FakeResponse(tickets)) as post:
        with django_capture_on_commit_callbacks(execute=True):
            booking(area, 14, "NP-W-5")
    assert post.call_count == 1
    messages = post.call_args.kwargs["json"]
    assert {m["to"] for m in messages} == {"ExponentPushToken[abc]", "ExponentPushToken[old]"}
    assert messages[0]["channelId"] == "job-alerts" and messages[0]["data"]["type"] == "JOB_OFFER"
    assert DeviceToken.objects.get(token="ExponentPushToken[old]").is_active is False
    assert DeviceToken.objects.get(token="ExponentPushToken[abc]").is_active is True


def test_push_failure_does_not_stop_the_offer(area, settings, django_capture_on_commit_callbacks):  # noqa: F811
    import requests

    settings.PARTNER_WALLET_ENABLED = False
    settings.EXPO_PUSH_ENABLED = True
    a = tech(area, "+919840080021")
    DeviceToken.objects.create(user=a.user, platform="ANDROID", token="ExponentPushToken[x]")
    with mock.patch("domains.notifications.expo_push.requests.post", side_effect=requests.ConnectionError()):
        with django_capture_on_commit_callbacks(execute=True):
            job = booking(area, 15, "NP-W-6")
    assert JobOffer.objects.filter(booking=job, technician=a, status="OFFERED").exists()


def test_device_registration_endpoint(area):  # noqa: F811
    a = tech(area, "+919840080022")
    response = a.client.post("/api/devices/register/", {"token": "ExponentPushToken[new]", "platform": "android"},
                             format="json")
    assert response.status_code == 201
    assert DeviceToken.objects.get(token="ExponentPushToken[new]").user == a.user


# ---- joining fee: online payment only after verification, then admin activation ----

class FeeLinkProvider:
    def __init__(self, status="created", amount_paid=0):
        self.status, self.amount_paid = status, amount_paid

    def create_payment_link(self, amount_paise, reference_id, description, phone, notes):
        return {"id": "plink_fee_1", "amount": amount_paise, "short_url": "https://rzp.io/i/fee"}

    def fetch_payment_link(self, link_id):
        return {"id": link_id, "status": self.status, "amount_paid": self.amount_paid,
                "payments": [{"payment_id": "pay_fee_9"}] if self.status == "paid" else []}

    def verify_webhook(self, raw, signature):
        return signature == "good"


def test_online_fee_only_after_verification_then_admin_activates(setup, settings):  # noqa: F811
    settings.PARTNER_WALLET_ENABLED = False
    settings.RAZORPAY_ENABLED = True
    settings.RAZORPAY_KEY_ID = "rzp_test_x"
    settings.EXPO_PUSH_ENABLED = False
    client = APIClient()
    assert join(client, setup).status_code == 201
    profile = TechnicianProfile.objects.get(user__phone_e164="+919840011223")
    with mock.patch("domains.payments.services.get_provider", return_value=FeeLinkProvider()):
        early = client.post("/api/v1/technicians/joining-fee/link/", {}, format="json")
        assert early.status_code == 400 and "verified your documents" in early.content.decode()

        TechnicianProfile.objects.filter(id=profile.id).update(verification_status="VERIFIED", is_active=True)
        link = client.post("/api/v1/technicians/joining-fee/link/", {}, format="json")
    assert link.status_code == 201, link.content
    assert link.json() == {"payment_url": "https://rzp.io/i/fee", "amount_paise": 1000000}

    url = f"/api/v1/admin/technicians/{profile.id}/"
    assert setup["admin"].patch(url, {"app_login_enabled": True}, format="json").status_code == 400  # not paid yet

    # Back from the payment page: the status check marks it paid even before the webhook.
    with mock.patch("domains.payments.services.get_provider", return_value=FeeLinkProvider("paid", 1000000)):
        fee = client.get("/api/v1/technicians/joining-fee/").json()
    assert fee["status"] == "PAID" and fee["method"] == "ONLINE" and fee["settled"] is True
    assert client.get("/api/v1/technicians/jobs/").status_code == 403  # still waiting for activation

    assert setup["admin"].patch(url, {"app_login_enabled": True}, format="json").status_code == 200
    assert client.get("/api/v1/technicians/jobs/").status_code == 200


def test_fee_link_webhook_marks_the_fee_paid(setup, settings):  # noqa: F811
    settings.RAZORPAY_ENABLED = True
    settings.RAZORPAY_KEY_ID = "rzp_test_x"
    settings.RAZORPAY_WEBHOOK_SECRET = "whsec"
    settings.EXPO_PUSH_ENABLED = False
    join(APIClient(), setup)
    TechnicianJoiningFee.objects.update(provider_link_id="plink_fee_2")
    payload = {"event": "payment_link.paid", "payload": {
        "payment_link": {"entity": {"id": "plink_fee_2", "amount_paid": 1000000}},
        "payment": {"entity": {"id": "pay_fee_2", "amount": 1000000}}}}
    with mock.patch("domains.payments.views.get_provider", return_value=FeeLinkProvider()):
        response = APIClient().post("/api/v1/payments/razorpay/webhook/", data=json.dumps(payload),
                                    content_type="application/json", HTTP_X_RAZORPAY_SIGNATURE="good")
    assert response.status_code == 200, response.content
    fee = TechnicianJoiningFee.objects.get()
    assert fee.status == "PAID" and fee.provider_payment_id == "pay_fee_2"


def test_wallet_recharge_waits_for_verification(setup, wallet_on, razorpay_on):  # noqa: F811
    client = APIClient()
    join(client, setup, terms_accepted="true")
    response = client.post("/api/v1/technicians/wallet/recharge/", {}, format="json")
    assert response.status_code == 400 and "verified your documents" in response.content.decode()


def test_partner_gets_a_push_when_verified_and_when_activated(setup, settings, django_capture_on_commit_callbacks):  # noqa: F811
    settings.EXPO_PUSH_ENABLED = True
    join(APIClient(), setup)
    profile = TechnicianProfile.objects.get(user__phone_e164="+919840011223")
    DeviceToken.objects.create(user=profile.user, platform="ANDROID", token="ExponentPushToken[p]")
    url = f"/api/v1/admin/technicians/{profile.id}/"
    with mock.patch("domains.notifications.expo_push.requests.post", return_value=FakeResponse([{"status": "ok"}])) as post:
        with django_capture_on_commit_callbacks(execute=True):
            setup["admin"].patch(url, {"background_verification_status": "VERIFIED", "is_active": True}, format="json")
        with django_capture_on_commit_callbacks(execute=True):
            setup["admin"].patch(url, {"joining_fee": {"status": "PAID", "method": "CASH", "reference": "R1"}}, format="json")
        with django_capture_on_commit_callbacks(execute=True):
            assert setup["admin"].patch(url, {"app_login_enabled": True}, format="json").status_code == 200
    titles = [call.kwargs["json"][0]["title"] for call in post.call_args_list]
    assert titles == ["Documents verified", "Your account is active"]
    assert post.call_args_list[0].kwargs["json"][0]["channelId"] == "updates"


def test_join_options_tell_the_app_whether_the_wallet_is_on(db, settings):
    from rest_framework.test import APIClient

    settings.PARTNER_WALLET_ENABLED = False
    assert APIClient().get("/api/v1/technicians/join-options/").json()["wallet"]["enabled"] is False
    settings.PARTNER_WALLET_ENABLED = True
    settings.WALLET_LEAD_CHARGE_PAISE = 15000
    wallet = APIClient().get("/api/v1/technicians/join-options/").json()["wallet"]
    assert wallet["enabled"] is True and wallet["lead_charge_paise"] == 15000


# ---- in-app recharge (Razorpay Checkout inside the partner app) ----

class FakeOrderProvider:
    def __init__(self, captured=True, signature_ok=True, amount=600000):
        self.captured, self.signature_ok, self.amount = captured, signature_ok, amount
        self.orders = []

    def create_order(self, amount_paise, receipt):
        self.orders.append(receipt)
        return {"id": f"order_{len(self.orders)}", "amount": amount_paise}

    def verify_checkout(self, order_id, payment_id, signature):
        return self.signature_ok

    def fetch_payment(self, payment_id):
        return {"id": payment_id, "order_id": "order_1", "amount": self.amount,
                "status": "captured" if self.captured else "authorized"}

    def fetch_order_payments(self, order_id):
        return [{"id": "pay_late", "amount": self.amount, "status": "captured"}] if self.captured else []

    def verify_webhook(self, raw, signature):
        return signature == "good"


def test_in_app_recharge_order_then_verify_credits_once(area, wallet_on, razorpay_on):  # noqa: F811
    a = new_partner(area, "+919840080030", fee_paid=True)
    provider = FakeOrderProvider()
    with mock.patch("domains.payments.services.get_provider", return_value=provider):
        order = a.client.post("/api/v1/technicians/wallet/recharge/order/", {}, format="json")
        assert order.status_code == 201, order.content
        body = order.json()
        assert body["order_id"] == "order_1" and body["amount_paise"] == 600000 and body["key_id"] == "rzp_test_x"
        proof = {"razorpay_order_id": "order_1", "razorpay_payment_id": "pay_1", "razorpay_signature": "sig"}
        done = a.client.post("/api/v1/technicians/wallet/recharge/verify/", proof, format="json")
        assert done.status_code == 200, done.content
        assert done.json()["balance_paise"] == 600000
        again = a.client.post("/api/v1/technicians/wallet/recharge/verify/", proof, format="json")
    assert again.json()["balance_paise"] == 600000  # a repeated verify does not credit twice


def test_in_app_recharge_refuses_a_bad_signature_or_unpaid_or_someone_elses_order(area, wallet_on, razorpay_on):  # noqa: F811
    a = new_partner(area, "+919840080031", fee_paid=True)
    b = new_partner(area, "+919840080032", fee_paid=True)
    proof = {"razorpay_order_id": "order_1", "razorpay_payment_id": "pay_1", "razorpay_signature": "sig"}
    with mock.patch("domains.payments.services.get_provider", return_value=FakeOrderProvider(signature_ok=False)):
        a.client.post("/api/v1/technicians/wallet/recharge/order/", {}, format="json")
        assert a.client.post("/api/v1/technicians/wallet/recharge/verify/", proof, format="json").status_code == 400
    with mock.patch("domains.payments.services.get_provider", return_value=FakeOrderProvider(captured=False)):
        assert a.client.post("/api/v1/technicians/wallet/recharge/verify/", proof, format="json").status_code == 400
    with mock.patch("domains.payments.services.get_provider", return_value=FakeOrderProvider()):
        assert b.client.post("/api/v1/technicians/wallet/recharge/verify/", proof, format="json").status_code == 400
    assert PartnerWallet.objects.get(technician=a).balance_paise == 0


def test_in_app_recharge_is_picked_up_if_the_app_never_verified(area, wallet_on, razorpay_on):  # noqa: F811
    a = new_partner(area, "+919840080033", fee_paid=True)
    wallet = fund(a, 0)
    WalletRecharge.objects.create(wallet=wallet, amount_paise=600000, provider_link_id="order_77")
    with mock.patch("domains.payments.services.get_provider", return_value=FakeOrderProvider()):
        assert a.client.get("/api/v1/technicians/wallet/").json()["balance_paise"] == 600000


def test_payment_captured_webhook_credits_an_in_app_recharge(area, wallet_on, razorpay_on, settings):  # noqa: F811
    settings.RAZORPAY_WEBHOOK_SECRET = "whsec"
    a = new_partner(area, "+919840080034", fee_paid=False)
    wallet = fund(a, 0)
    WalletRecharge.objects.create(wallet=wallet, amount_paise=600000, provider_link_id="order_88")
    payload = {"event": "payment.captured", "payload": {"payment": {"entity": {
        "id": "pay_88", "amount": 600000, "order_id": "order_88", "status": "captured"}}}}
    with mock.patch("domains.payments.views.get_provider", return_value=FakeOrderProvider()):
        response = APIClient().post("/api/v1/payments/razorpay/webhook/", data=json.dumps(payload),
                                    content_type="application/json", HTTP_X_RAZORPAY_SIGNATURE="good")
    assert response.status_code == 200, response.content
    wallet.refresh_from_db()
    assert wallet.balance_paise == 450000  # first recharge also pays the ₹1,500 joining fee
    assert TechnicianJoiningFee.objects.get(technician=a).settled
