"""Customer Cancellation & Refund Policy rules.

The policy windows and fees come from settings. Each booking stores the terms that were shown to the
customer when it was placed (``BookingPriceSnapshot.cancellation_terms``); only those terms are used to
charge a fee, so a booking placed before a fee existed is never charged it.
"""
from datetime import timedelta

from django.conf import settings
from django.db.models import Sum
from django.utils import timezone

CANCELLABLE_STATUSES = ("REQUESTED", "CONFIRMED", "CONFIRMED_UNPAID", "TECHNICIAN_ASSIGNED",
                        "TECHNICIAN_EN_ROUTE", "TECHNICIAN_ARRIVED")
RESCHEDULABLE_STATUSES = ("CONFIRMED", "CONFIRMED_UNPAID")
TRAVELLING_BOOKING_STATUSES = ("TECHNICIAN_EN_ROUTE", "TECHNICIAN_ARRIVED")
TRAVELLING_ASSIGNMENT_STATUSES = ("EN_ROUTE", "ARRIVED")
WORK_STARTED_ASSIGNMENT_STATUSES = ("INSPECTING", "AWAITING_QUOTATION_APPROVAL", "IN_PROGRESS", "SERVICE_COMPLETED")
RESCHEDULE_REASON_PREFIX = "Rescheduled from "
LIVE_REFUND_STATUSES = ("REQUESTED", "APPROVED", "PROCESSING", "SUCCEEDED")


def current_terms():
    """The terms disclosed on the checkout screen right now."""
    return {
        "version": settings.CANCELLATION_POLICY_VERSION,
        "policy_url": settings.CANCELLATION_POLICY_URL,
        "free_cancellation_hours": settings.CANCELLATION_FREE_HOURS,
        "late_cancellation_hours": settings.CANCELLATION_LATE_HOURS,
        "review_fee_paise": settings.CANCELLATION_REVIEW_FEE_PAISE,
        "late_fee_paise": settings.CANCELLATION_LATE_FEE_PAISE,
        "visit_fee_paise": settings.CANCELLATION_VISIT_FEE_PAISE,
        "free_reschedules": settings.FREE_RESCHEDULES,
        "reschedule_fee_paise": settings.RESCHEDULE_LATE_FEE_PAISE,
        "refund_initiation_business_days": settings.REFUND_INITIATION_BUSINESS_DAYS,
    }


def booking_terms(booking):
    """Terms disclosed when this booking was placed. Bookings made before the policy existed were shown
    no fee, so they get the policy windows with every fee at zero."""
    snapshot = getattr(booking, "price_snapshot", None)
    stored = dict(getattr(snapshot, "cancellation_terms", None) or {})
    if stored:
        return {**current_terms(), **stored}
    return {**current_terms(), "version": "pre-policy", "review_fee_paise": 0, "late_fee_paise": 0,
            "visit_fee_paise": 0, "reschedule_fee_paise": 0}


def _assignment(booking):
    try:
        return booking.technician_assignment
    except Exception:
        return None


def technician_travelling(booking):
    assignment = _assignment(booking)
    return (booking.status in TRAVELLING_BOOKING_STATUSES
            or bool(assignment and assignment.status in TRAVELLING_ASSIGNMENT_STATUSES))


def work_started(booking):
    assignment = _assignment(booking)
    return bool(assignment and assignment.status in WORK_STARTED_ASSIGNMENT_STATUSES)


def amount_paid_online(booking):
    """Captured online payments that can still be refunded."""
    from domains.payments.models import Refund

    captured = booking.payments.filter(status="CAPTURED", payment_method="ONLINE").aggregate(
        total=Sum("amount_paise"))["total"] or 0
    refunded = Refund.objects.filter(booking=booking, status__in=LIVE_REFUND_STATUSES).aggregate(
        total=Sum("amount_paise"))["total"] or 0
    return max(0, captured - refunded)


def reschedules_used(booking):
    """Moves the customer made. A reschedule by Namma Pros does not use up the customer's free one."""
    return booking.events.filter(reason__startswith=RESCHEDULE_REASON_PREFIX, actor_id=booking.user_id).count()


def _hours_before(booking, now):
    return (booking.slot.start_at - now).total_seconds() / 3600 if booking.slot_id else 0.0


def add_business_days(start, days):
    current = start
    added = 0
    while added < days:
        current += timedelta(days=1)
        if current.weekday() < 5:
            added += 1
    return current


def evaluate_cancellation(booking, now=None):
    """What a customer cancellation costs right now. Returns a JSON-safe dict."""
    now = now or timezone.now()
    terms = booking_terms(booking)
    paid = amount_paid_online(booking) if booking.pk else 0
    hours = _hours_before(booking, now)
    base = {"allowed": False, "tier": "NOT_ALLOWED", "fee_paise": 0, "refund_paise": 0, "paid_paise": paid,
            "requires_review": False, "hours_before": round(hours, 2), "policy_url": terms["policy_url"],
            "free_until": (booking.slot.start_at - timedelta(hours=terms["free_cancellation_hours"])
                           if booking.slot_id else None)}
    if booking.status not in CANCELLABLE_STATUSES or work_started(booking):
        return {**base, "message": "This booking can no longer be cancelled in the app. Contact support."}
    if booking.slot_id and booking.slot.start_at <= now and not technician_travelling(booking):
        return {**base, "message": "The appointment time has passed. Contact support."}
    if technician_travelling(booking):
        tier, fee = "TECHNICIAN_EN_ROUTE", terms["visit_fee_paise"]
        message = "Your technician is already on the way."
    elif not booking.slot_id or hours >= terms["free_cancellation_hours"]:
        tier, fee = "FREE", 0
        message = "Free cancellation."
    elif hours >= terms["late_cancellation_hours"]:
        tier, fee = "REVIEW", terms["review_fee_paise"]
        message = "Cancelling within %d hours of your appointment. Namma Pros will review it." % terms[
            "free_cancellation_hours"]
    else:
        tier, fee = "LATE", terms["late_fee_paise"]
        message = "Cancelling less than %d hours before your appointment." % terms["late_cancellation_hours"]
    refund = max(0, paid - fee)
    if fee:
        message += " A cancellation charge of up to Rs %s, disclosed at booking, applies." % _rupees(fee)
    else:
        message += " No cancellation charge applies."
    if paid:
        message += " Rs %s will be refunded to your original payment method, initiated within %d business days." % (
            _rupees(refund), terms["refund_initiation_business_days"]) if refund else " No refund is due."
    return {**base, "allowed": True, "tier": tier, "fee_paise": fee, "refund_paise": refund,
            "requires_review": tier == "REVIEW" and fee > 0, "message": message}


def evaluate_reschedule(booking, now=None):
    """Whether the customer can move this booking online, and what it costs."""
    now = now or timezone.now()
    terms = booking_terms(booking)
    used = reschedules_used(booking) if booking.pk else 0
    hours = _hours_before(booking, now)
    base = {"allowed": False, "free": False, "fee_paise": 0, "reschedules_used": used,
            "free_reschedules": terms["free_reschedules"], "hours_before": round(hours, 2),
            "policy_url": terms["policy_url"]}
    if booking.status not in RESCHEDULABLE_STATUSES or not booking.slot_id or booking.slot.start_at <= now:
        return {**base, "reason": "NOT_RESCHEDULABLE",
                "message": "This booking can no longer be rescheduled in the app."}
    if _assignment(booking) is not None or booking.technician_offers.filter(status="OFFERED").exists():
        return {**base, "reason": "TECHNICIAN_LINED_UP",
                "message": "A technician is already lined up. Contact support to reschedule."}
    if used >= settings.CUSTOMER_MAX_ONLINE_RESCHEDULES:
        return {**base, "reason": "LIMIT_REACHED",
                "message": "You have already rescheduled this booking. Contact support to change it again."}
    if hours >= terms["free_cancellation_hours"] and used < terms["free_reschedules"]:
        return {**base, "allowed": True, "free": True, "reason": "FREE",
                "message": "Free reschedule, subject to technician availability."}
    fee = terms["reschedule_fee_paise"]
    if fee:
        return {**base, "fee_paise": fee, "reason": "FEE_APPLIES",
                "message": "A rescheduling charge of Rs %s, disclosed at booking, applies. Contact support to "
                           "reschedule." % _rupees(fee)}
    return {**base, "allowed": True, "free": True, "reason": "NO_FEE_DISCLOSED",
            "message": "No rescheduling charge applies, subject to technician availability."}


def request_policy_refunds(booking, amount_paise, actor, reason_code):
    """Create refund requests for ``amount_paise`` across the booking's captured online payments. Finance
    approves them in the existing refund workflow; the provider sends money to the original method."""
    from domains.payments.models import Payment, Refund

    remaining = amount_paise
    created = []
    for payment in Payment.objects.select_for_update().filter(
            booking=booking, status="CAPTURED", payment_method="ONLINE").order_by("created_at"):
        if remaining <= 0:
            break
        allocated = Refund.objects.filter(payment=payment, status__in=LIVE_REFUND_STATUSES).aggregate(
            total=Sum("amount_paise"))["total"] or 0
        amount = min(remaining, payment.amount_paise - allocated)
        if amount <= 0:
            continue
        refund, _ = Refund.objects.get_or_create(
            initiated_by=actor, idempotency_key=f"policy:{booking.id}:{payment.id}",
            defaults={"payment": payment, "booking": booking, "amount_paise": amount, "reason_code": reason_code})
        created.append(refund)
        remaining -= refund.amount_paise
    if created:
        booking.payment_status = "REFUND_PENDING"
    return created


def refund_initiate_by(refund):
    days = settings.REFUND_INITIATION_BUSINESS_DAYS
    return add_business_days(refund.created_at, days) if refund.created_at else None


def _rupees(paise):
    value = paise / 100
    return f"{value:,.0f}" if value == int(value) else f"{value:,.2f}"
