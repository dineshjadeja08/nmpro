"""Cart bookings (several services, no single package) are offered to partners who do all of them, and Expo pushes
reach phones from old and new app builds (Expo refuses a request mixing two projects)."""
from datetime import datetime, time, timedelta
from unittest import mock

from django.utils import timezone

from domains.bookings.models import AppointmentSlot, Booking, BookingItem
from domains.catalog.models import Service, ServicePackage
from domains.notifications import expo_push
from domains.notifications.models import DeviceToken
from domains.operations.services import ranked_candidates
from domains.technicians import broadcast
from domains.technicians.models import TechnicianSkill
from tests.test_job_broadcast import area, offered, tech  # noqa: F401  (pytest fixture and helpers)


def cart_booking(area, ref, slot=True):  # noqa: F811
    fridge_service = Service.objects.create(category=area["service"].category, slug="fridge", name="Fridge", is_active=True)
    fridge = ServicePackage.objects.create(service=fridge_service, name="Gas refill", pricing_model="FIXED_PRICE",
                                           duration_minutes=60, skill_code="FRIDGE", is_active=True)
    start = timezone.make_aware(datetime.combine(timezone.localdate() + timedelta(days=1), time(11)))
    appointment = AppointmentSlot.objects.create(zone=area["zone"], package=area["package"], start_at=start,
                                                 end_at=start + timedelta(hours=1), capacity=5, is_active=True) if slot else None
    b = Booking.objects.create(user=area["customer"], service=area["service"], package=None, address=area["address"],
                               slot=appointment, status="CONFIRMED", reference=ref)
    BookingItem.objects.create(booking=b, package=area["package"])
    BookingItem.objects.create(booking=b, package=fridge)
    return b


def test_cart_booking_goes_to_partners_who_do_every_service(area, django_capture_on_commit_callbacks):  # noqa: F811
    both = tech(area, "+919840071001")
    TechnicianSkill.objects.create(technician=both, code="FRIDGE", is_verified=True)
    only_ac = tech(area, "+919840071002")
    pending_fridge = tech(area, "+919840071003")
    TechnicianSkill.objects.create(technician=pending_fridge, code="FRIDGE", is_verified=False)

    with django_capture_on_commit_callbacks(execute=True):
        job = cart_booking(area, "NP-CART-1")
    broadcast.broadcast(job.id)
    assert offered(job) == {both.user.phone_e164}
    assert only_ac.user.phone_e164 not in offered(job)
    assert [c["id"] if isinstance(c, dict) else str(c.id) for c in ranked_candidates(job)] != []


def test_booking_without_slot_is_skipped_not_crashing(area):  # noqa: F811
    tech(area, "+919840071004")
    job = cart_booking(area, "NP-CART-2", slot=False)
    assert broadcast.candidates(job) == ([], [])
    assert ranked_candidates(job) == []
    assert broadcast.broadcast(job.id) == 0


def test_partner_sees_cart_job_offer_and_details(area, django_capture_on_commit_callbacks):  # noqa: F811
    both = tech(area, "+919840071005")
    TechnicianSkill.objects.create(technician=both, code="FRIDGE", is_verified=True)
    with django_capture_on_commit_callbacks(execute=True):
        job = cart_booking(area, "NP-CART-3")
    broadcast.broadcast(job.id)
    offers = both.client.get("/api/v1/technicians/job-offers/")
    assert offers.status_code == 200, offers.content
    mine = next(o for o in offers.json()["offers"] if o["booking_reference"] == "NP-CART-3")
    assert "Foam jet" in mine["package"] and "Gas refill" in mine["package"]
    accepted = both.client.post(f"/api/v1/technicians/job-offers/{mine['id']}/accept/")
    assert accepted.status_code in (200, 201), accepted.content
    detail = both.client.get(f"/api/v1/technicians/jobs/{accepted.json()['assignment_id']}/")
    assert detail.status_code == 200, detail.content
    assert detail.json()["pricing_model"] == "FIXED_PRICE"


class FakeResponse:
    def __init__(self, status, body):
        self.status_code, self._body = status, body

    def json(self):
        return self._body

    def raise_for_status(self):
        if self.status_code >= 400:
            import requests
            raise requests.HTTPError(str(self.status_code))


def test_push_to_phones_from_two_expo_projects_is_split(db, settings):
    from django.contrib.auth import get_user_model

    settings.EXPO_PUSH_ENABLED = True
    user = get_user_model().objects.create_user(username="+919840071010", phone_e164="+919840071010")
    old, new, gone = "ExponentPushToken[old]", "ExponentPushToken[new]", "ExponentPushToken[gone]"
    for t in (old, new, gone):
        DeviceToken.objects.create(user=user, token=t, platform="ANDROID", is_active=True)

    calls = []

    def fake_post(url, json, headers, timeout):
        tokens = [m["to"] for m in json]
        calls.append(tokens)
        if len(tokens) == 3:
            return FakeResponse(400, {"errors": [{"code": "PUSH_TOO_MANY_EXPERIENCE_IDS", "details": {
                "@xenfirm/nmpro-partner": [old], "@dineshnms-team/nammapros-partner": [new, gone]}}]})
        return FakeResponse(200, {"data": [
            {"status": "error", "details": {"error": "DeviceNotRegistered"}} if t == gone else {"status": "ok"}
            for t in tokens]})

    with mock.patch.object(expo_push.requests, "post", side_effect=fake_post):
        accepted = expo_push.send_to_user(user.id, "New lead", "AC service")
    assert accepted == 2
    assert {frozenset(c) for c in calls[1:]} == {frozenset([old]), frozenset([new, gone])}
    assert DeviceToken.objects.get(token=gone).is_active is False
    assert DeviceToken.objects.get(token=new).is_active is True
