import hashlib
import json
import secrets
from datetime import datetime, time, timedelta

from django.conf import settings
from django.contrib.auth import get_user_model
from django.db import transaction
from django.db.models import Q
from django.utils import timezone
from rest_framework.exceptions import APIException, ValidationError

from common.sequences import next_booking_reference
from domains.audit.models import AuditLog
from domains.catalog.models import PricingRule, ServicePackage
from domains.locations.models import Address, Zone
from domains.notifications.models import OutboxEvent

from . import cancellation_policy as policy
from .models import (
    AppointmentSlot,
    Booking,
    BookingIdempotencyRecord,
    BookingItem,
    BookingPriceSnapshot,
    BookingStatusEvent,
    CheckoutQuote,
    ScheduleClosure,
    SlotHold,
)
from .states import require_transition


class Conflict(APIException):
    status_code = 409
    default_detail = "The selected option is no longer available."
    default_code = "CONFLICT"


class Gone(APIException):
    status_code = 410
    default_detail = "The reservation has expired. Choose another appointment."
    default_code = "EXPIRED"


def occupied_bookings(slot, now):
    return Booking.objects.filter(slot=slot).filter(
        Q(status__in=["CONFIRMED_UNPAID", "CONFIRMED"]) |
        Q(status="AWAITING_PAYMENT", payment_expires_at__gt=now)
    ).count()


def pilot_remaining(slot, now, exclude_hold_id=None, exclude_booking_id=None):
    if not settings.PILOT_ENABLED:
        return None
    day = timezone.localtime(slot.start_at).date()
    bookings = Booking.objects.filter(slot__zone_id=slot.zone_id, slot__start_at__date=day).filter(
        Q(status__in=["CONFIRMED_UNPAID", "CONFIRMED"]) |
        Q(status="AWAITING_PAYMENT", payment_expires_at__gt=now))
    if exclude_booking_id:
        bookings = bookings.exclude(id=exclude_booking_id)
    holds = SlotHold.objects.filter(slot__zone_id=slot.zone_id, slot__start_at__date=day,
        status="ACTIVE", expires_at__gt=now)
    if exclude_hold_id:
        holds = holds.exclude(id=exclude_hold_id)
    return settings.PILOT_DAILY_BOOKING_LIMIT - bookings.count() - holds.count()


def _has_active_closure(slot: AppointmentSlot) -> bool:
    return ScheduleClosure.objects.filter(
        is_active=True, start_at__lt=slot.end_at, end_at__gt=slot.start_at
    ).filter(Q(zone=slot.zone) | Q(zone__isnull=True)).exists()


def serviceable(package: ServicePackage, address: Address) -> Zone | None:
    if not package.is_active or not package.service.is_active or not package.service.category.is_active:
        return None
    if settings.PILOT_ENABLED and package.service.slug not in settings.PILOT_SERVICE_SLUGS:
        return None
    zones = Zone.objects.filter(
        city__is_active=True, is_active=True, city__name__iexact=address.city,
        postal_code=address.postal_code,
        pricingrule__package=package, pricingrule__is_active=True,
    ).filter(
        Q(services_configured=False) | Q(servicecoverage__service=package.service, servicecoverage__is_active=True)
    ).distinct()
    if settings.PILOT_ENABLED:
        zones = zones.filter(id__in=settings.PILOT_ZONE_IDS)
    return zones.first()


def ensure_booking_slots(package: ServicePackage, zone: Zone) -> None:
    """Keep the standard seven-day booking window available for active pricing."""
    if not settings.BOOKING_AUTO_SLOTS_ENABLED:
        return
    today = timezone.localdate()
    starts = [
        timezone.make_aware(datetime.combine(today + timedelta(days=day), time(hour, 0)))
        for day in range(1, 8)
        for hour in (8, 10, 12, 14, 16)
    ]
    existing = set(AppointmentSlot.objects.filter(
        package=package, zone=zone, start_at__in=starts,
    ).values_list("start_at", flat=True))
    AppointmentSlot.objects.bulk_create([
        AppointmentSlot(
            package=package, zone=zone, start_at=start_at,
            end_at=start_at + timedelta(hours=2), capacity=5, is_active=True,
        )
        for start_at in starts if start_at not in existing
    ], ignore_conflicts=True)


def available_slots(package: ServicePackage, address: Address, start, end, include_full: bool = False):
    zone = serviceable(package, address)
    if not zone:
        return []
    ensure_booking_slots(package, zone)
    now = timezone.now()
    slots = AppointmentSlot.objects.filter(
        package=package, zone=zone, is_active=True, is_blackout=False,
        start_at__gte=max(now, start), start_at__lte=end,
    ).order_by("start_at")[:100]
    closures = list(ScheduleClosure.objects.filter(
        is_active=True, end_at__gt=max(now, start), start_at__lt=end
    ).filter(Q(zone=zone) | Q(zone__isnull=True)))
    result = []
    pilot_remaining_by_day = {}
    for slot in slots:
        local_start = timezone.localtime(slot.start_at)
        if settings.BOOKING_AUTO_SLOTS_ENABLED and (
            local_start.hour not in (8, 10, 12, 14, 16)
            or local_start.minute != 0
            or slot.end_at - slot.start_at != timedelta(hours=2)
        ):
            continue
        if any(c.start_at < slot.end_at and c.end_at > slot.start_at for c in closures):
            continue
        if slot.start_at < now + timedelta(minutes=slot.minimum_lead_minutes):
            continue
        active_holds = SlotHold.objects.filter(slot=slot, status="ACTIVE", expires_at__gt=now).count()
        confirmed = occupied_bookings(slot, now)
        remaining = max(0, slot.capacity - active_holds - confirmed)
        day = timezone.localtime(slot.start_at).date()
        if day not in pilot_remaining_by_day:
            pilot_remaining_by_day[day] = pilot_remaining(slot, now)
        pilot_available = pilot_remaining_by_day[day]
        if pilot_available is not None:
            remaining = max(0, min(remaining, pilot_available))
        if remaining > 0 or include_full:
            result.append({"id": str(slot.id), "start_at": slot.start_at, "end_at": slot.end_at,
                           "remaining": remaining, "version": slot.version})
    return result


def _live_hold(hold: SlotHold, user):
    if hold.user_id != user.id:
        raise ValidationError("Reservation not found.")
    if hold.status != "ACTIVE":
        raise Conflict("This reservation is no longer active.")
    if hold.expires_at <= timezone.now():
        hold.status = "EXPIRED"
        hold.save(update_fields=["status", "updated_at"])
        raise Gone()


@transaction.atomic
def create_hold(user, package: ServicePackage, address: Address, slot_id):
    # PostgreSQL row lock serializes competing holds for the same slot.
    slot = AppointmentSlot.objects.select_for_update().filter(id=slot_id).first()
    if not slot or not slot.is_active or slot.is_blackout or slot.package_id != package.id or _has_active_closure(slot):
        raise Conflict("This appointment is not available.")
    zone = serviceable(package, address)
    now = timezone.now()
    if not zone or slot.zone_id != zone.id:
        raise ValidationError("The selected service is unavailable at this address.")
    if settings.PILOT_ENABLED:
        Zone.objects.select_for_update().get(id=zone.id)
    if slot.start_at <= now + timedelta(minutes=slot.minimum_lead_minutes):
        raise Conflict("This appointment is too soon to book.")
    occupied = occupied_bookings(slot, now)
    active = SlotHold.objects.filter(slot=slot, status="ACTIVE", expires_at__gt=now).count()
    if occupied + active >= slot.capacity:
        raise Conflict("This appointment was just taken. Choose another time.")
    if settings.PILOT_ENABLED and pilot_remaining(slot, now) <= 0:
        raise Conflict("The pilot has reached its daily booking limit.")
    expires = now + timedelta(minutes=settings.BOOKING_HOLD_MINUTES)
    return SlotHold.objects.create(slot=slot, user=user, address=address, expires_at=expires)


@transaction.atomic
def release_hold(user, hold_id):
    hold_ref = SlotHold.objects.filter(id=hold_id, user=user).values("slot_id").first()
    if not hold_ref:
        raise ValidationError("Reservation not found.")
    AppointmentSlot.objects.select_for_update().get(id=hold_ref["slot_id"])
    hold = SlotHold.objects.select_for_update().get(id=hold_id, user=user)
    if hold.status == "ACTIVE":
        hold.status = "RELEASED"
        hold.save(update_fields=["status", "updated_at"])


def calculate_price(rule: PricingRule):
    if not rule.is_active or rule.currency != "INR":
        raise ValidationError("Pricing is not configured for this service and area.")
    if rule.package.pricing_model == "FIXED_PRICE":
        if rule.base_paise <= 0 or rule.inspection_paise:
            raise ValidationError("Fixed pricing is incomplete.")
    elif rule.inspection_paise <= 0 or rule.base_paise:
        raise ValidationError("Inspection pricing is incomplete.")
    lines = [
        {"code": "BASE", "amount_paise": rule.base_paise},
        {"code": "INSPECTION", "amount_paise": rule.inspection_paise},
        {"code": "FEE", "amount_paise": rule.fee_paise},
        {"code": "TAX", "amount_paise": rule.tax_paise},
    ]
    return lines, sum(line["amount_paise"] for line in lines)


def _normalize_cart_items(raw_items, default_package_id):
    if not raw_items:
        return []
    merged = {}
    for entry in raw_items:
        if not isinstance(entry, dict):
            continue
        pid = str(entry.get("package_id") or "").strip()
        if not pid:
            continue
        try:
            qty = int(entry.get("quantity", 1))
        except (TypeError, ValueError):
            qty = 1
        qty = max(1, min(20, qty))
        merged[pid] = min(20, merged.get(pid, 0) + qty)
    if not merged:
        return []
    if str(default_package_id) not in merged:
        merged = {str(default_package_id): 1, **merged}
    return [{"package_id": pid, "quantity": qty} for pid, qty in merged.items()]


def _item_advance_paise(rule: PricingRule, unit_total: int) -> int:
    if rule.payment_policy == "PAY_AT_VISIT":
        return 0
    if rule.payment_policy == "ADVANCE":
        if rule.advance_type == "PERCENTAGE":
            return (unit_total * rule.advance_percentage) // 100
        if rule.advance_type == "FIXED":
            return min(rule.advance_amount_paise, unit_total)
    return unit_total


@transaction.atomic
def create_quote(user, hold_id, cart_items=None, coupon_code=""):
    hold_ref = SlotHold.objects.filter(id=hold_id, user=user).values("slot_id").first()
    if not hold_ref:
        raise ValidationError("Reservation not found.")
    AppointmentSlot.objects.select_for_update().get(id=hold_ref["slot_id"])
    hold = SlotHold.objects.select_for_update().select_related("slot__package", "address").get(id=hold_id, user=user)
    _live_hold(hold, user)
    zone = serviceable(hold.slot.package, hold.address)
    if not zone or zone.id != hold.slot.zone_id:
        raise Conflict("Service coverage has changed. Choose another appointment.")
    rule = PricingRule.objects.select_related("package").filter(
        package=hold.slot.package, zone=hold.slot.zone, is_active=True,
    ).first()
    if not rule:
        raise Conflict("Pricing is no longer available.")

    normalized = _normalize_cart_items(cart_items, hold.slot.package_id)
    is_multi = len(normalized) > 1 or (len(normalized) == 1 and normalized[0]["quantity"] > 1)
    if not is_multi:
        lines, total = calculate_price(rule)
        advance_paise = _item_advance_paise(rule, total)
    else:
        lines = []
        total = 0
        advance_paise = 0
        for item in normalized:
            pkg = ServicePackage.objects.select_related("service").filter(id=item["package_id"], is_active=True).first()
            if not pkg:
                raise Conflict("One of the selected services is no longer available.")
            item_zone = serviceable(pkg, hold.address)
            if not item_zone or item_zone.id != hold.slot.zone_id:
                raise Conflict(f"{pkg.service.name} is unavailable at this address.")
            pkg_rule = PricingRule.objects.select_related("package").filter(
                package=pkg, zone=hold.slot.zone, is_active=True,
            ).first()
            if not pkg_rule:
                raise Conflict(f"Pricing unavailable for {pkg.service.name}.")
            _, unit_total = calculate_price(pkg_rule)
            unit_adv = _item_advance_paise(pkg_rule, unit_total)
            qty = item["quantity"]
            label = f"{pkg.service.name} — {pkg.name}" + (f" × {qty}" if qty > 1 else "")
            lines.append({
                "code": "ITEM",
                "package_id": str(pkg.id),
                "name": label,
                "quantity": qty,
                "unit_paise": unit_total,
                "amount_paise": unit_total * qty,
                "pricing_rule_id": str(pkg_rule.id),
                "pricing_version": pkg_rule.version,
                "payment_policy": pkg_rule.payment_policy,
            })
            total += unit_total * qty
            advance_paise += unit_adv * qty

    if coupon_code:
        from domains.promotions.services import apply_discount, evaluate_code

        offer = evaluate_code(user, coupon_code, total, advance=advance_paise)
        lines, total, advance_paise = apply_discount(lines, total, advance_paise, offer)
    remaining_balance_paise = total - advance_paise
    return CheckoutQuote.objects.create(hold=hold, user=user, pricing_rule=rule,
                                        pricing_version=rule.version, lines=lines, total_paise=total,
                                        advance_paise=advance_paise,
                                        remaining_balance_paise=remaining_balance_paise,
                                        expires_at=min(hold.expires_at, timezone.now() + timedelta(minutes=5)))


def _quote_discount(quote):
    return -sum(int(line.get("amount_paise", 0)) for line in (quote.lines or [])
                if isinstance(line, dict) and line.get("code") == "DISCOUNT")


def serialize_quote(quote):
    return {"id": str(quote.id), "hold_id": str(quote.hold_id), "expires_at": quote.expires_at,
            "lines": quote.lines, "total_paise": quote.total_paise,
            "advance_paise": getattr(quote, "advance_paise", 0),
            "remaining_balance_paise": getattr(quote, "remaining_balance_paise", 0),
            "discount_paise": -sum(int(line.get("amount_paise", 0)) for line in (quote.lines or [])
                                   if isinstance(line, dict) and line.get("code") == "DISCOUNT"),
            "coupon_code": next((line.get("coupon_code") for line in (quote.lines or [])
                                 if isinstance(line, dict) and line.get("code") == "DISCOUNT"), None),
            "currency": "INR",
            "pricing_policy_id": str(quote.pricing_rule_id), "pricing_version": quote.pricing_version,
            "payment_policy": quote.pricing_rule.payment_policy,
            "advance_type": quote.pricing_rule.advance_type,
            "advance_percentage": quote.pricing_rule.advance_percentage,
            "cancellation_terms": policy.current_terms()}


def serialize_booking(booking):
    snapshot = booking.price_snapshot
    invoice = getattr(booking, "invoice", None)
    payment_order = getattr(booking, "payment_order", None)
    assignment = getattr(booking, "technician_assignment", None)
    review = getattr(booking, "review", None)
    now = timezone.now()
    cancellation = policy.evaluate_cancellation(booking, now)
    reschedule = policy.evaluate_reschedule(booking, now)
    can_cancel = cancellation["allowed"]
    can_reschedule = reschedule["allowed"]
    work_started = (
        booking.status in ("IN_PROGRESS", "COMPLETED", "CLOSED", "CANCELLED", "EXPIRED")
        or bool(assignment and assignment.status in ("IN_PROGRESS", "SERVICE_COMPLETED"))
    )
    can_review = bool(
        (booking.status in ("COMPLETED", "CLOSED") or (assignment and assignment.status == "SERVICE_COMPLETED"))
        and review is None
    )
    tech_payload = None
    if assignment and booking.status not in ("CANCELLED", "EXPIRED"):
        from django.db.models import Avg
        from domains.catalog.models import Review
        from domains.technicians.models import JobAssignment

        tech_profile = assignment.technician
        tech_rating = Review.objects.filter(technician=tech_profile, is_visible=True).aggregate(avg=Avg("rating"))["avg"]
        completed_jobs = JobAssignment.objects.filter(technician=tech_profile, status="SERVICE_COMPLETED").count()
        tech_payload = {
            "name": tech_profile.display_name,
            "phone": tech_profile.user.phone_e164,
            "status": assignment.status,
            "rating": round(float(tech_rating), 1) if tech_rating else None,
            "completed_jobs": completed_jobs,
            "photo_url": None,
        }
    return {"id": str(booking.id), "reference": booking.reference, "status": booking.status,
            "payment_status": booking.payment_status, "payment_expires_at": booking.payment_expires_at,
            "invoice_available": bool(invoice and invoice.status == "ISSUED" and invoice.document),
            "receipt_available": booking.payments.filter(status="CAPTURED").exists(),
            "payment_attempt_unresolved": bool(payment_order and payment_order.checkout_started_at
                                               and booking.status == "AWAITING_PAYMENT"
                                               and booking.payment_status != "FAILED"),
            "version": booking.version,
            "problem_description": booking.problem_description,
            "offline_collected_paise": booking.offline_collected_paise,
            "start_otp_code": booking.start_otp_code if not work_started else "",
            "technician": tech_payload,
            "can_review": can_review,
            "review": {"rating": review.rating, "comment": review.comment, "tags": review.tags or [], "photo_url": review.photo_display} if review else None,
            "service": booking.service.name, "package": booking.package.name,
            "package_id": str(booking.package_id), "address_id": str(booking.address_id),
            "items": [
                {
                    "service": bi.package.service.name,
                    "package": bi.package.name,
                    "package_id": str(bi.package_id),
                    "quantity": bi.quantity,
                }
                for bi in booking.items.select_related("package__service").all()
            ] or [{
                "service": booking.service.name,
                "package": booking.package.name,
                "package_id": str(booking.package_id),
                "quantity": 1,
            }],
            "can_cancel": can_cancel, "can_reschedule": can_reschedule,
            "cancellation": cancellation, "reschedule": reschedule,
            "cancellation_terms": policy.booking_terms(booking),
            "refunds": [{"amount_paise": r.amount_paise, "status": r.status,
                         "provider_refund_id": r.provider_refund_id,
                         "initiate_by": policy.refund_initiate_by(r)}
                        for r in booking.refund_set.order_by("created_at")],
            "address": {"label": booking.address.label, "line_1": booking.address.line_1,
                        "locality": booking.address.locality, "city": booking.address.city,
                        "postal_code": booking.address.postal_code},
            "slot": {"start_at": booking.slot.start_at, "end_at": booking.slot.end_at},
            "price": {"lines": snapshot.lines, "total_paise": snapshot.total_paise,
                      "advance_paise": getattr(snapshot, "advance_paise", 0),
                      "remaining_balance_paise": getattr(snapshot, "remaining_balance_paise", 0),
                      "currency": snapshot.currency},
            "events": [{"from_status": e.from_status, "to_status": e.to_status, "created_at": e.created_at}
                       for e in booking.events.all()]}


@transaction.atomic
def confirm_booking(user, hold_id, quote_id, key, accepted_total, problem_description=""):
    if not key or len(key) > 128:
        raise ValidationError("A valid Idempotency-Key header is required.")
    body_hash = hashlib.sha256(json.dumps({"hold_id": str(hold_id), "quote_id": str(quote_id),
                                           "accepted_total_paise": accepted_total}, sort_keys=True).encode()).hexdigest()
    # User lock serializes same-key submissions before the idempotency lookup.
    get_user_model().objects.select_for_update().get(id=user.id)
    previous = BookingIdempotencyRecord.objects.filter(user=user, key=key).select_related("booking").first()
    if previous:
        if previous.request_hash != body_hash:
            raise Conflict("This idempotency key was used for a different booking request.")
        return previous.booking, False
    hold_ref = SlotHold.objects.filter(id=hold_id, user=user).values("slot_id").first()
    if not hold_ref:
        raise ValidationError("Reservation not found.")
    slot = AppointmentSlot.objects.select_for_update().get(id=hold_ref["slot_id"])
    hold = SlotHold.objects.select_for_update().select_related("address", "slot__package__service").get(id=hold_id, user=user)
    _live_hold(hold, user)
    quote = CheckoutQuote.objects.select_for_update().select_related("pricing_rule").filter(
        id=quote_id, user=user, hold=hold, status="ACTIVE",
    ).first()
    if not quote or quote.expires_at <= timezone.now():
        raise Gone("The quote expired. Review a fresh price before confirming.")
    zone = serviceable(slot.package, hold.address)
    if not zone or zone.id != slot.zone_id or not slot.is_active or slot.is_blackout:
        raise Conflict("Service or appointment availability has changed.")
    if settings.PILOT_ENABLED:
        Zone.objects.select_for_update().get(id=zone.id)
    now = timezone.now()
    if slot.start_at <= now + timedelta(minutes=slot.minimum_lead_minutes):
        raise Conflict("This appointment is too soon to book.")
    rule = PricingRule.objects.select_related("package").filter(id=quote.pricing_rule_id, is_active=True).first()
    if not rule or rule.version != quote.pricing_version:
        raise Conflict("The price changed. Request and accept a new quote.")

    from domains.promotions.services import record_redemption, revalidate_for_confirm

    item_lines = [line for line in (quote.lines or []) if isinstance(line, dict) and line.get("code") == "ITEM"]
    if item_lines:
        current_total = 0
        requires_online_payment = False
        for line in item_lines:
            item_rule = PricingRule.objects.select_related("package").filter(
                id=line.get("pricing_rule_id"), package_id=line.get("package_id"), is_active=True,
            ).first()
            if not item_rule or item_rule.version != line.get("pricing_version"):
                raise Conflict("The price changed. Request and accept a new quote.")
            _, unit_total = calculate_price(item_rule)
            if unit_total != line.get("unit_paise"):
                raise Conflict("The price changed. Request and accept a new quote.")
            current_total += unit_total * int(line.get("quantity", 1))
            if item_rule.payment_policy in ("PREPAID", "ADVANCE"):
                requires_online_payment = True
            elif item_rule.payment_policy != "PAY_AT_VISIT":
                raise Conflict("Payment policy is not supported.")
        offer, discount = revalidate_for_confirm(user, quote.lines, current_total,
                                                 quote.advance_paise + _quote_discount(quote))
        current_total -= discount
        if current_total != quote.total_paise or accepted_total != quote.total_paise:
            raise Conflict("The price changed. Request and accept a new quote.")
        if requires_online_payment and not settings.RAZORPAY_ENABLED:
            raise Conflict("Online payment is not yet available for this service.")
        effective_policy = (
            "PAY_AT_VISIT"
            if not requires_online_payment
            else ("PREPAID" if quote.remaining_balance_paise == 0 else "ADVANCE")
        )
    else:
        _, current_total = calculate_price(rule)
        offer, discount = revalidate_for_confirm(user, quote.lines, current_total,
                                                 quote.advance_paise + _quote_discount(quote))
        current_total -= discount
        if current_total != quote.total_paise or accepted_total != quote.total_paise:
            raise Conflict("The price changed. Request and accept a new quote.")
        if rule.payment_policy in ("PREPAID", "ADVANCE") and not settings.RAZORPAY_ENABLED:
            raise Conflict("Online payment is not yet available for this service.")
        if rule.payment_policy not in ("PREPAID", "PAY_AT_VISIT", "ADVANCE"):
            raise Conflict("Payment policy is not supported.")
        requires_online_payment = rule.payment_policy in ("PREPAID", "ADVANCE")
        effective_policy = rule.payment_policy
    occupied = occupied_bookings(slot, timezone.now())
    active_other = SlotHold.objects.filter(slot=slot, status="ACTIVE", expires_at__gt=timezone.now()).exclude(id=hold.id).count()
    if occupied + active_other >= slot.capacity:
        raise Conflict("This appointment was just taken. Choose another time.")
    if settings.PILOT_ENABLED and pilot_remaining(slot, now, exclude_hold_id=hold.id) <= 0:
        raise Conflict("The pilot has reached its daily booking limit.")
    reference = next_booking_reference(now)
    payment_expires_at = (min(now + timedelta(minutes=settings.PAYMENT_CHECKOUT_MINUTES),
                              slot.start_at - timedelta(minutes=slot.minimum_lead_minutes)) if requires_online_payment else None)
    target_status = "AWAITING_PAYMENT" if requires_online_payment else "CONFIRMED_UNPAID"
    require_transition("DRAFT", target_status)
    booking = Booking.objects.create(user=user, service=slot.package.service, package=slot.package,
                                     address=hold.address, slot=slot, hold=hold, reference=reference,
                                     status=target_status,
                                     payment_status="PENDING" if requires_online_payment else "UNPAID",
                                     payment_expires_at=payment_expires_at,
                                     confirmed_at=None if requires_online_payment else timezone.now(),
                                     problem_description=str(problem_description or "")[:2000],
                                     start_otp_code=f"{secrets.randbelow(10000):04d}")
    if item_lines:
        for line in item_lines:
            BookingItem.objects.create(
                booking=booking,
                package_id=line["package_id"],
                quantity=int(line.get("quantity", 1)),
            )
    else:
        BookingItem.objects.create(booking=booking, package=slot.package)
    BookingPriceSnapshot.objects.create(booking=booking, pricing_rule_id=rule.id,
                                         pricing_version=rule.version, lines=quote.lines,
                                         total_paise=quote.total_paise,
                                         advance_type=rule.advance_type,
                                         advance_percentage=rule.advance_percentage,
                                         advance_paise=quote.advance_paise,
                                         remaining_balance_paise=quote.remaining_balance_paise,
                                         payment_policy=effective_policy,
                                         cancellation_cutoff_minutes=rule.cancellation_cutoff_minutes,
                                         reschedule_cutoff_minutes=rule.reschedule_cutoff_minutes,
                                         cancellation_terms=policy.current_terms())
    BookingStatusEvent.objects.create(booking=booking, from_status="DRAFT", to_status=booking.status, actor=user)
    record_redemption(user, booking, offer)
    BookingIdempotencyRecord.objects.create(user=user, key=key, request_hash=body_hash, booking=booking)
    OutboxEvent.objects.create(event_type="BOOKING_PAYMENT_PENDING" if requires_online_payment else "BOOKING_CONFIRMED", aggregate_id=booking.id,
                               payload={"booking_id": str(booking.id)})
    AuditLog.objects.create(actor=user, action="BOOKING_PAYMENT_PENDING" if requires_online_payment else "BOOKING_CONFIRMED", resource_type="Booking",
                            resource_id=str(booking.id), metadata={"reference": reference})
    hold.status = "CONSUMED"
    hold.save(update_fields=["status", "updated_at"])
    quote.status = "ACCEPTED"
    quote.save(update_fields=["status", "updated_at"])
    if getattr(user, "phone_e164", None):
        try:
            from domains.operations.models import Lead, LeadActivity
            open_leads = Lead.objects.filter(
                mobile_number=user.phone_e164, service=slot.package.service,
                converted_booking__isnull=True,
            ).exclude(status__in=["CONVERTED", "LOST", "CANCELLED"])
            lead = (open_leads.exclude(internal_notes__startswith="Customer cart:").order_by("-created_at").first()
                    or open_leads.order_by("-created_at").first())
            if lead:
                lead.converted_booking = booking
                lead.status = "CONVERTED"
                lead.save(update_fields=["converted_booking", "status", "updated_at"])
                LeadActivity.objects.create(lead=lead, actor=user, kind="LINKED_TO_BOOKING",
                    detail={"booking_id": str(booking.id), "booking_reference": booking.reference})
        except Exception:
            pass
    return booking, True


@transaction.atomic
def cancel_booking(user, booking_id, expected_version, reason, actor=None, accepted_fee_paise=None):
    """Customer cancellation under the Customer Cancellation & Refund Policy."""
    from domains.operations.models import DispatchAttempt
    from domains.technicians.models import JobAssignment, JobOffer, JobStatusEvent
    from domains.technicians.services import notify
    booking_ref = Booking.objects.filter(id=booking_id, user=user).values("slot_id").first()
    if not booking_ref:
        raise ValidationError("Booking not found.")
    if booking_ref["slot_id"]:
        AppointmentSlot.objects.select_for_update().get(id=booking_ref["slot_id"])
    booking = Booking.objects.select_for_update(of=("self",)).select_related("price_snapshot", "slot").get(
        id=booking_id, user=user)
    if booking.version != expected_version:
        raise Conflict("Booking state changed. Refresh its details.")
    decision = policy.evaluate_cancellation(booking)
    if not decision["allowed"]:
        raise Conflict(decision["message"])
    if accepted_fee_paise is not None and decision["fee_paise"] > accepted_fee_paise:
        raise Conflict("The cancellation charge changed. Review the updated terms before cancelling.")
    require_transition(booking.status, "CANCELLED")
    old_status = booking.status
    booking.status = "CANCELLED"
    booking.version += 1
    refunds = []
    if decision["refund_paise"]:
        refunds = policy.request_policy_refunds(booking, decision["refund_paise"], user,
                                                "CUSTOMER_CANCELLED_" + decision["tier"])
    booking.save(update_fields=["status", "payment_status", "version", "updated_at"])
    JobOffer.objects.filter(booking=booking, status="OFFERED").update(status="WITHDRAWN")
    DispatchAttempt.objects.filter(booking=booking, status="OFFERED").update(status="WITHDRAWN")
    assignment = JobAssignment.objects.select_for_update().filter(booking=booking).first()
    if assignment and assignment.status != "SERVICE_COMPLETED":
        old_job_status = assignment.status
        assignment.status = "CANCELLED"
        assignment.save(update_fields=["status", "updated_at"])
        JobStatusEvent.objects.create(assignment=assignment, from_status=old_job_status,
                                      to_status="CANCELLED", actor=actor or user)
        notify(assignment.technician.user, "BOOKING_CANCELLED", booking)
    note = f"Customer cancelled ({decision['tier']}, charge {decision['fee_paise']} paise)"
    if reason:
        note = f"{note}: {reason}"
    BookingStatusEvent.objects.create(booking=booking, from_status=old_status,
                                       to_status="CANCELLED", actor=actor or user, reason=note[:240])
    OutboxEvent.objects.create(event_type="BOOKING_CANCELLED", aggregate_id=booking.id,
                               payload={"booking_id": str(booking.id)})
    AuditLog.objects.create(actor=actor or user, action="BOOKING_CANCELLED", resource_type="Booking",
                            resource_id=str(booking.id), metadata={
                                "tier": decision["tier"], "fee_paise": decision["fee_paise"],
                                "refund_paise": decision["refund_paise"],
                                "requires_review": decision["requires_review"],
                                "policy_version": policy.booking_terms(booking)["version"],
                                "refund_ids": [str(r.id) for r in refunds]})
    booking.cancellation_decision = decision
    return booking


@transaction.atomic
def cancel_booking_by_provider(actor, booking, note):
    """Namma Pros or the technician cancelled and no alternative appointment was accepted: the customer is
    charged nothing and every captured online payment is refunded in full."""
    from domains.operations.models import DispatchAttempt
    from domains.technicians.models import JobAssignment, JobOffer, JobStatusEvent
    if booking.status in ("CANCELLED", "EXPIRED", "CLOSED", "COMPLETED"):
        raise Conflict("Booking cannot be cancelled.")
    old = booking.status
    booking.status = "CANCELLED"
    booking.version += 1
    refund_due = policy.amount_paid_online(booking)
    refunds = policy.request_policy_refunds(booking, refund_due, actor, "PROVIDER_CANCELLED") if refund_due else []
    booking.save(update_fields=["status", "payment_status", "version", "updated_at"])
    JobOffer.objects.filter(booking=booking, status="OFFERED").update(status="WITHDRAWN")
    DispatchAttempt.objects.filter(booking=booking, status="OFFERED").update(status="WITHDRAWN")
    assignment = JobAssignment.objects.select_for_update().filter(booking=booking).first()
    if assignment and assignment.status != "SERVICE_COMPLETED":
        prev = assignment.status
        assignment.status = "CANCELLED"
        assignment.save(update_fields=["status", "updated_at"])
        JobStatusEvent.objects.create(assignment=assignment, from_status=prev, to_status="CANCELLED", actor=actor)
    BookingStatusEvent.objects.create(booking=booking, from_status=old, to_status="CANCELLED", actor=actor,
                                      reason=(note or "Cancelled by Namma Pros")[:240])
    OutboxEvent.objects.create(event_type="BOOKING_CANCELLED", aggregate_id=booking.id,
                               payload={"booking_id": str(booking.id)})
    return booking, refunds


@transaction.atomic
def reschedule_booking(user, booking_id, new_hold_id, expected_version, actor=None, staff_override=False):
    booking_ref = Booking.objects.filter(id=booking_id, user=user).values("slot_id").first()
    hold_ref = SlotHold.objects.filter(id=new_hold_id, user=user).values("slot_id").first()
    if not booking_ref or not hold_ref:
        raise ValidationError("Booking or reservation not found.")
    if not booking_ref["slot_id"] and not staff_override:
        raise ValidationError("This booking has no appointment to reschedule.")
    if booking_ref["slot_id"] == hold_ref["slot_id"]:
        raise ValidationError("Choose a different appointment.")
    for slot_id in sorted({slot_id for slot_id in (booking_ref["slot_id"], hold_ref["slot_id"]) if slot_id}):
        AppointmentSlot.objects.select_for_update().get(id=slot_id)
    booking = Booking.objects.select_for_update(of=("self",)).select_related("price_snapshot", "slot").get(id=booking_id, user=user)
    if booking.technician_offers.filter(status="OFFERED").exists() or hasattr(booking, "technician_assignment"):
        raise Conflict("Contact support to reschedule a job already offered to a technician.")
    hold = SlotHold.objects.select_for_update().select_related("slot__package", "address").get(id=new_hold_id, user=user)
    _live_hold(hold, user)
    if booking.version != expected_version or booking.status not in policy.RESCHEDULABLE_STATUSES:
        raise Conflict("Booking state changed. Refresh its details.")
    if not staff_override:
        # Staff may move a booking past the customer's limits and settle any disclosed charge directly.
        decision = policy.evaluate_reschedule(booking)
        if not decision["allowed"]:
            raise Conflict(decision["message"])
        require_transition(booking.status, booking.status)
    zone = serviceable(hold.slot.package, hold.address)
    if (not zone or zone.id != hold.slot.zone_id or hold.slot.package_id != booking.package_id
            or hold.address_id != booking.address_id or (booking.slot and zone.id != booking.slot.zone_id)
            or not hold.slot.is_active or hold.slot.is_blackout):
        raise Conflict("The new appointment is no longer available for this service and address.")
    if settings.PILOT_ENABLED:
        Zone.objects.select_for_update().get(id=zone.id)
    occupied = occupied_bookings(hold.slot, timezone.now())
    other_holds = SlotHold.objects.filter(slot=hold.slot, status="ACTIVE", expires_at__gt=timezone.now()).exclude(
        id=hold.id).count()
    if occupied + other_holds >= hold.slot.capacity:
        raise Conflict("The new appointment was just taken. Choose another time.")
    if settings.PILOT_ENABLED and pilot_remaining(hold.slot, timezone.now(),
            exclude_hold_id=hold.id, exclude_booking_id=booking.id) <= 0:
        raise Conflict("The pilot has reached its daily booking limit.")
    old_slot = booking.slot
    booking.slot = hold.slot
    booking.address = hold.address
    booking.version += 1
    booking.save(update_fields=["slot", "address", "version", "updated_at"])
    hold.status = "CONSUMED"
    hold.save(update_fields=["status", "updated_at"])
    BookingStatusEvent.objects.create(booking=booking, from_status=booking.status,
                                       to_status=booking.status, actor=actor or user,
                                       reason=(f"{policy.RESCHEDULE_REASON_PREFIX}{old_slot.start_at.isoformat()}"
                                               if old_slot else "Appointment scheduled by staff"))
    OutboxEvent.objects.create(event_type="BOOKING_RESCHEDULED", aggregate_id=booking.id,
                               payload={"booking_id": str(booking.id)})
    AuditLog.objects.create(actor=actor or user, action="BOOKING_RESCHEDULED", resource_type="Booking",
                            resource_id=str(booking.id))
    return booking
