"""Customer Cancellation & Refund Policy, enforced server-side."""
from datetime import timedelta

import pytest
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.utils import timezone
from rest_framework.test import APIClient
from test_booking_engine import hold, setup_booking  # noqa: F401  (fixture)

from domains.administration.models import StaffRole
from domains.bookings.cancellation_policy import add_business_days
from domains.bookings.models import AppointmentSlot, Booking
from domains.payments.models import Payment, PaymentIntent, Refund


@pytest.fixture(autouse=True)
def _reset_throttles():
    cache.clear()
    yield
    cache.clear()


def _book(s, slot=None, key="policy"):
    held = hold(s["client"], s["package"], s["address"], slot or s["slot"]).json()
    quote = s["client"].post("/api/v1/checkout/quote/", {"hold_id": held["id"]}, format="json").json()
    response = s["client"].post("/api/v1/bookings/", {"hold_id": held["id"], "quote_id": quote["id"],
        "accepted_total_paise": quote["total_paise"], "terms_accepted": True}, format="json",
        HTTP_IDEMPOTENCY_KEY=key)
    assert response.status_code == 201, response.content
    return Booking.objects.get(id=response.json()["id"]), quote


def _mark_advance_paid(booking, amount=20000):
    order = PaymentIntent.objects.create(booking=booking, customer=booking.user, amount_paise=amount, status="PAID",
                                         provider_order_id=f"order_{booking.id}", idempotency_key=str(booking.id))
    Payment.objects.create(booking=booking, payment_order=order, provider_payment_id=f"pay_{booking.id}",
                           amount_paise=amount, status="CAPTURED", verified_at=timezone.now())
    Booking.objects.filter(id=booking.id).update(status="CONFIRMED", payment_status="ADVANCE_PAID")
    booking.refresh_from_db()
    return booking


def _move_slot(booking, hours_from_now):
    start = timezone.now() + timedelta(hours=hours_from_now)
    AppointmentSlot.objects.filter(id=booking.slot_id).update(start_at=start, end_at=start + timedelta(hours=1))
    booking.refresh_from_db()


def _detail(s, booking):
    response = s["client"].get(f"/api/v1/bookings/{booking.id}/")
    assert response.status_code == 200, response.content
    return response.json()


def _cancel(s, booking, **extra):
    booking.refresh_from_db()
    return s["client"].post(f"/api/v1/bookings/{booking.id}/cancel/",
                            {"expected_version": booking.version, **extra}, format="json")


@pytest.mark.django_db
def test_terms_are_disclosed_before_payment_and_snapshotted(setup_booking, settings):
    settings.CANCELLATION_LATE_FEE_PAISE = 15000
    s = setup_booking
    public = APIClient().get("/api/v1/policies/cancellation/")
    assert public.status_code == 200
    assert public.json()["free_cancellation_hours"] == 8
    assert public.json()["late_cancellation_hours"] == 3
    assert public.json()["late_fee_paise"] == 15000
    booking, quote = _book(s)
    assert quote["cancellation_terms"]["late_fee_paise"] == 15000
    assert quote["cancellation_terms"]["free_reschedules"] == 1
    assert booking.price_snapshot.cancellation_terms["late_fee_paise"] == 15000
    settings.CANCELLATION_LATE_FEE_PAISE = 99900
    assert _detail(s, booking)["cancellation_terms"]["late_fee_paise"] == 15000


@pytest.mark.django_db
def test_fees_default_to_zero(settings):
    from django.conf import settings as live

    assert live.CANCELLATION_REVIEW_FEE_PAISE == 0
    assert live.CANCELLATION_LATE_FEE_PAISE == 0
    assert live.CANCELLATION_VISIT_FEE_PAISE == 0
    assert live.RESCHEDULE_LATE_FEE_PAISE == 0


@pytest.mark.django_db
def test_free_cancellation_at_least_8_hours_before_refunds_advance_in_full(setup_booking, settings):
    settings.CANCELLATION_REVIEW_FEE_PAISE = 5000
    settings.CANCELLATION_LATE_FEE_PAISE = 10000
    s = setup_booking
    booking, _ = _book(s)
    booking = _mark_advance_paid(booking)
    preview = _detail(s, booking)["cancellation"]
    assert preview["allowed"] is True and preview["tier"] == "FREE"
    assert preview["fee_paise"] == 0 and preview["refund_paise"] == 20000
    response = _cancel(s, booking)
    assert response.status_code == 200, response.content
    body = response.json()
    assert body["status"] == "CANCELLED" and body["tier"] == "FREE"
    assert body["refund_paise"] == 20000 and body["payment_status"] == "REFUND_PENDING"
    refund = Refund.objects.get(booking=booking)
    assert refund.amount_paise == 20000 and refund.status == "REQUESTED"
    assert refund.reason_code == "CUSTOMER_CANCELLED_FREE"
    detail = _detail(s, booking)
    assert detail["refunds"][0]["amount_paise"] == 20000
    assert detail["refunds"][0]["initiate_by"] is not None


@pytest.mark.django_db
def test_3_to_8_hours_is_reviewed_and_charges_only_the_disclosed_fee(setup_booking, settings):
    s = setup_booking
    booking, _ = _book(s, key="no-fee")
    booking = _mark_advance_paid(booking)
    _move_slot(booking, 5)
    preview = _detail(s, booking)["cancellation"]
    assert preview["tier"] == "REVIEW" and preview["fee_paise"] == 0 and preview["refund_paise"] == 20000
    assert preview["requires_review"] is False

    settings.CANCELLATION_REVIEW_FEE_PAISE = 5000
    second, _ = _book(s, slot=s["second"], key="with-fee")
    second = _mark_advance_paid(second)
    _move_slot(second, 5)
    preview = _detail(s, second)["cancellation"]
    assert preview["tier"] == "REVIEW" and preview["fee_paise"] == 5000 and preview["refund_paise"] == 15000
    assert preview["requires_review"] is True
    assert _cancel(s, second).status_code == 200
    assert Refund.objects.get(booking=second).amount_paise == 15000


@pytest.mark.django_db
def test_fee_added_after_booking_is_not_charged(setup_booking, settings):
    s = setup_booking
    booking, _ = _book(s)
    booking = _mark_advance_paid(booking)
    settings.CANCELLATION_LATE_FEE_PAISE = 10000
    _move_slot(booking, 1)
    preview = _detail(s, booking)["cancellation"]
    assert preview["tier"] == "LATE" and preview["fee_paise"] == 0 and preview["refund_paise"] == 20000


@pytest.mark.django_db
def test_under_3_hours_and_technician_en_route_charge_only_disclosed_fees(setup_booking, settings):
    settings.CANCELLATION_LATE_FEE_PAISE = 10000
    settings.CANCELLATION_VISIT_FEE_PAISE = 25000
    s = setup_booking
    booking, _ = _book(s)
    booking = _mark_advance_paid(booking)
    _move_slot(booking, 2)
    preview = _detail(s, booking)["cancellation"]
    assert preview["tier"] == "LATE" and preview["fee_paise"] == 10000 and preview["refund_paise"] == 10000

    Booking.objects.filter(id=booking.id).update(status="TECHNICIAN_EN_ROUTE")
    preview = _detail(s, booking)["cancellation"]
    assert preview["tier"] == "TECHNICIAN_EN_ROUTE"
    assert preview["fee_paise"] == 25000 and preview["refund_paise"] == 0
    # The customer saw a lower charge: the server refuses instead of applying a bigger one.
    assert _cancel(s, booking, accepted_fee_paise=10000).status_code == 409
    response = _cancel(s, booking, accepted_fee_paise=25000)
    assert response.status_code == 200, response.content
    assert response.json()["refund_paise"] == 0
    assert not Refund.objects.filter(booking=booking).exists()


@pytest.mark.django_db
def test_work_started_cannot_be_cancelled_online(setup_booking):
    s = setup_booking
    booking, _ = _book(s)
    Booking.objects.filter(id=booking.id).update(status="IN_PROGRESS")
    assert _detail(s, booking)["can_cancel"] is False
    assert _cancel(s, booking).status_code == 409


@pytest.mark.django_db
def test_one_free_reschedule_then_disclosed_charge(setup_booking, settings):
    settings.RESCHEDULE_LATE_FEE_PAISE = 5000
    s = setup_booking
    booking, _ = _book(s)
    booking = _mark_advance_paid(booking)  # paid bookings can be rescheduled too
    detail = _detail(s, booking)
    assert detail["can_reschedule"] is True and detail["reschedule"]["free"] is True
    new_hold = hold(s["client"], s["package"], s["address"], s["second"]).json()
    moved = s["client"].post(f"/api/v1/bookings/{booking.id}/reschedule/",
                             {"new_hold_id": new_hold["id"], "expected_version": booking.version}, format="json")
    assert moved.status_code == 200, moved.content
    booking.refresh_from_db()
    assert booking.status == "CONFIRMED" and booking.slot_id == s["second"].id
    detail = _detail(s, booking)
    assert detail["reschedule"]["reschedules_used"] == 1
    assert detail["can_reschedule"] is False and detail["reschedule"]["fee_paise"] == 5000
    again = hold(s["client"], s["package"], s["address"], s["slot"]).json()
    assert s["client"].post(f"/api/v1/bookings/{booking.id}/reschedule/",
                            {"new_hold_id": again["id"], "expected_version": booking.version},
                            format="json").status_code == 409


@pytest.mark.django_db
def test_late_reschedule_without_disclosed_fee_is_free_but_limited(setup_booking, settings):
    settings.CUSTOMER_MAX_ONLINE_RESCHEDULES = 1
    s = setup_booking
    booking, _ = _book(s)
    _move_slot(booking, 5)
    detail = _detail(s, booking)
    assert detail["can_reschedule"] is True and detail["reschedule"]["fee_paise"] == 0
    new_hold = hold(s["client"], s["package"], s["address"], s["second"]).json()
    assert s["client"].post(f"/api/v1/bookings/{booking.id}/reschedule/",
                            {"new_hold_id": new_hold["id"], "expected_version": booking.version},
                            format="json").status_code == 200
    assert _detail(s, booking)["can_reschedule"] is False


@pytest.mark.django_db
def test_namma_pros_cancellation_refunds_in_full(setup_booking, settings):
    settings.CANCELLATION_LATE_FEE_PAISE = 10000
    s = setup_booking
    booking, _ = _book(s)
    booking = _mark_advance_paid(booking)
    _move_slot(booking, 1)
    admin = get_user_model().objects.create_user(username="ops-admin", phone_e164="+919999990101")
    StaffRole.objects.create(user=admin, role="SUPER_ADMIN", assigned_by=admin)
    client = APIClient()
    client.force_authenticate(user=admin)
    response = client.post(f"/api/v1/admin/bookings/{booking.id}/cancel/",
                           {"reason": "No technician available; customer declined other slots"}, format="json")
    assert response.status_code == 200, response.content
    assert response.json()["fee_paise"] == 0 and response.json()["refund_paise"] == 20000
    refund = Refund.objects.get(booking=booking)
    assert refund.amount_paise == 20000 and refund.reason_code == "PROVIDER_CANCELLED"
    booking.refresh_from_db()
    assert booking.status == "CANCELLED" and booking.payment_status == "REFUND_PENDING"


@pytest.mark.django_db
def test_staff_cancelling_for_customer_applies_customer_rules(setup_booking, settings):
    settings.CANCELLATION_LATE_FEE_PAISE = 10000
    s = setup_booking
    booking, _ = _book(s)
    booking = _mark_advance_paid(booking)
    _move_slot(booking, 1)
    admin = get_user_model().objects.create_user(username="ops-admin-2", phone_e164="+919999990102")
    StaffRole.objects.create(user=admin, role="SUPER_ADMIN", assigned_by=admin)
    client = APIClient()
    client.force_authenticate(user=admin)
    response = client.post(f"/api/v1/admin/bookings/{booking.id}/cancel/",
                           {"reason": "Customer called", "cancelled_by": "CUSTOMER"}, format="json")
    assert response.status_code == 200, response.content
    assert response.json()["fee_paise"] == 10000 and response.json()["refund_paise"] == 10000


@pytest.mark.django_db
def test_staff_reschedule_does_not_use_the_customers_free_one(setup_booking):
    s = setup_booking
    booking, _ = _book(s)
    booking = _mark_advance_paid(booking)
    admin = get_user_model().objects.create_user(username="ops-admin-3", phone_e164="+919999990103")
    StaffRole.objects.create(user=admin, role="SUPER_ADMIN", assigned_by=admin)
    client = APIClient()
    client.force_authenticate(user=admin)
    moved = client.post(f"/api/v1/operations/bookings/{booking.id}/reschedule/",
                        {"slot_id": str(s["second"].id), "expected_version": booking.version}, format="json")
    assert moved.status_code == 200, moved.content
    reschedule = _detail(s, booking)["reschedule"]
    assert reschedule["reschedules_used"] == 0 and reschedule["free"] is True


@pytest.mark.django_db
def test_booking_without_a_slot_is_cancelled_free(setup_booking, settings):
    from domains.bookings.services import cancel_booking

    settings.CANCELLATION_LATE_FEE_PAISE = 10000
    s = setup_booking
    booking, _ = _book(s)
    booking = _mark_advance_paid(booking)
    Booking.objects.filter(id=booking.id).update(slot=None)
    cancelled = cancel_booking(s["user"], booking.id, booking.version, "")
    assert cancelled.cancellation_decision["tier"] == "FREE"
    assert Refund.objects.get(booking=booking).amount_paise == 20000


def test_refund_initiation_deadline_counts_business_days():
    from datetime import datetime

    friday = datetime(2026, 12, 4, 10, 0)
    assert add_business_days(friday, 7).date().isoformat() == "2026-12-15"
