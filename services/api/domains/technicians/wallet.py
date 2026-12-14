"""Partner wallet: recharge with a Razorpay payment link, pay ₹ per accepted lead from the balance.

Turned on with PARTNER_WALLET_ENABLED. The first recharge while the joining fee is unpaid also pays the joining fee
(WALLET_JOINING_FEE_PAISE is taken from it), which starts the membership year that broadcasts need.
"""
import logging
from datetime import timedelta

from django.conf import settings
from django.db import transaction
from django.utils import timezone
from rest_framework.exceptions import APIException

from domains.audit.models import AuditLog

from .models import PartnerWallet, TechnicianJoiningFee, WalletRecharge, WalletTransaction

log = logging.getLogger(__name__)

RECHARGE_CHECK_WINDOW = timedelta(days=2)


class WalletLow(APIException):
    status_code = 402
    default_detail = "Your wallet balance is too low for this lead. Recharge your wallet to accept jobs."
    default_code = "WALLET_LOW"


class WalletDisabled(APIException):
    status_code = 404
    default_detail = "The partner wallet is not available."
    default_code = "WALLET_DISABLED"


def enabled() -> bool:
    return bool(settings.PARTNER_WALLET_ENABLED)


def wallet_for(profile, lock=False):
    wallet, _ = PartnerWallet.objects.get_or_create(technician=profile)
    if lock:
        wallet = PartnerWallet.objects.select_for_update().get(id=wallet.id)
    return wallet


def post(wallet, kind, amount_paise, *, actor=None, assignment=None, recharge=None, note=""):
    """Change a locked wallet's balance and record it. Callers hold select_for_update on the wallet."""
    wallet.balance_paise += amount_paise
    wallet.save(update_fields=["balance_paise", "updated_at"])
    return WalletTransaction.objects.create(wallet=wallet, kind=kind, amount_paise=amount_paise,
                                            balance_after_paise=wallet.balance_paise, actor=actor,
                                            assignment=assignment, recharge=recharge, note=note[:200])


def can_take_lead(profile) -> bool:
    """For broadcasts: partners who could not pay for a lead are not offered it."""
    if not enabled():
        return True
    balance = PartnerWallet.objects.filter(technician=profile).values_list("balance_paise", flat=True).first() or 0
    return balance >= settings.WALLET_LEAD_CHARGE_PAISE


def charge_lead(profile, assignment, actor):
    """Charge an accepted lead. Runs inside accept_offer's transaction, so a low balance undoes the accept."""
    if not enabled() or settings.WALLET_LEAD_CHARGE_PAISE <= 0:
        return None
    wallet = wallet_for(profile, lock=True)
    charge = settings.WALLET_LEAD_CHARGE_PAISE
    if wallet.balance_paise < charge:
        raise WalletLow()
    return post(wallet, "LEAD", -charge, actor=actor, assignment=assignment,
                note=f"Lead {assignment.booking.reference}")


def _check_can_recharge(profile):
    from rest_framework import serializers

    if not (settings.RAZORPAY_ENABLED and settings.RAZORPAY_KEY_ID):
        raise serializers.ValidationError("Online payment is not available right now. Our team will share how to pay.")
    from .partner import ensure_joining_fee, fee_payable

    if not ensure_joining_fee(profile).settled and not fee_payable(profile):
        # The first recharge pays the joining fee, which is taken only after the team verifies the documents.
        raise serializers.ValidationError("You can recharge after our team has verified your documents.")
    return settings.WALLET_RECHARGE_PAISE


def start_recharge_order(profile, user):
    """In-app checkout: create a Razorpay order for one recharge (the app opens Razorpay Checkout, then verifies)."""
    from rest_framework import serializers

    from domains.payments.services import get_provider

    amount = _check_can_recharge(profile)
    with transaction.atomic():
        wallet = wallet_for(profile, lock=True)
        recharge = WalletRecharge.objects.create(wallet=wallet, amount_paise=amount)
        order = get_provider().create_order(amount, f"WR-{str(recharge.id)[:20]}")
        if int(order.get("amount", -1)) != amount or not order.get("id"):
            raise serializers.ValidationError("Payment could not be started. Please try again.")
        recharge.provider_link_id = order["id"]
        recharge.save(update_fields=["provider_link_id", "updated_at"])
        AuditLog.objects.create(actor=user, action="WALLET_RECHARGE_STARTED", resource_type="WalletRecharge",
                                resource_id=str(recharge.id), metadata={"amount_paise": amount, "checkout": "in_app"})
    return {"order_id": order["id"], "key_id": settings.RAZORPAY_KEY_ID, "amount_paise": amount, "currency": "INR",
            "name": profile.display_name, "phone": user.phone_e164 or "", "recharge_id": str(recharge.id)}


def verify_recharge(profile, order_id, payment_id, signature):
    """After Razorpay Checkout: check the signature and the captured payment, then credit the wallet once."""
    from rest_framework import serializers

    from domains.payments.services import get_provider

    recharge = WalletRecharge.objects.filter(wallet__technician=profile, provider_link_id=order_id).first()
    if recharge is None or not order_id.startswith("order_"):
        raise serializers.ValidationError("This payment does not match your wallet recharge.")
    provider = get_provider()
    if not provider.verify_checkout(order_id, payment_id, signature):
        raise serializers.ValidationError("Payment could not be verified.")
    payment = provider.fetch_payment(payment_id)
    if payment.get("order_id") != order_id or int(payment.get("amount", -1)) != recharge.amount_paise \
            or payment.get("status") != "captured":
        raise serializers.ValidationError("Payment is not complete yet. If money was deducted, it will update shortly.")
    return complete_recharge(recharge.id, payment_id, payment["amount"])


def handle_order_captured(entity):
    """Razorpay webhook "payment.captured" for an in-app recharge order. Returns True when it was one."""
    order_id = str(entity.get("order_id", ""))
    recharge = WalletRecharge.objects.filter(provider_link_id=order_id).first() if order_id.startswith("order_") else None
    if recharge is None:
        return False
    complete_recharge(recharge.id, entity.get("id", ""), entity.get("amount", -1))
    return True


def start_recharge(profile, user):
    """Create a payment link for one recharge and return the WalletRecharge (older app versions open it in the browser)."""
    from rest_framework import serializers

    from domains.payments.services import get_provider

    amount = _check_can_recharge(profile)
    with transaction.atomic():
        wallet = wallet_for(profile, lock=True)
        recharge = WalletRecharge.objects.create(wallet=wallet, amount_paise=amount)
        link = get_provider().create_payment_link(
            amount, reference_id=f"WR-{str(recharge.id)[:18]}", description="NammaPros partner wallet recharge",
            phone=user.phone_e164 or "", notes={"wallet_recharge_id": str(recharge.id), "technician_id": str(profile.id)})
        if int(link.get("amount", -1)) != amount or not link.get("short_url"):
            raise serializers.ValidationError("Payment could not be started. Please try again.")
        recharge.provider_link_id = link["id"]
        recharge.payment_url = link["short_url"]
        recharge.save(update_fields=["provider_link_id", "payment_url", "updated_at"])
        AuditLog.objects.create(actor=user, action="WALLET_RECHARGE_STARTED", resource_type="WalletRecharge",
                                resource_id=str(recharge.id), metadata={"amount_paise": amount})
    return recharge


@transaction.atomic
def complete_recharge(recharge_id, payment_id, amount_paise):
    """Credit a paid recharge once (webhook and status check may both report it)."""
    recharge = WalletRecharge.objects.select_for_update().select_related("wallet__technician").get(id=recharge_id)
    if recharge.status == "PAID":
        return recharge
    if int(amount_paise) != recharge.amount_paise:
        log.warning("Wallet recharge %s paid %s, expected %s", recharge.id, amount_paise, recharge.amount_paise)
        return recharge
    recharge.status = "PAID"
    recharge.provider_payment_id = str(payment_id or "")[:64]
    recharge.paid_at = timezone.now()
    recharge.save(update_fields=["status", "provider_payment_id", "paid_at", "updated_at"])
    wallet = PartnerWallet.objects.select_for_update().get(id=recharge.wallet_id)
    profile = recharge.wallet.technician
    post(wallet, "RECHARGE", recharge.amount_paise, actor=profile.user, recharge=recharge, note="Recharge")
    joining = settings.WALLET_JOINING_FEE_PAISE
    if joining > 0:
        from .partner import ensure_joining_fee, mark_fee_paid_online

        fee = TechnicianJoiningFee.objects.select_for_update().get(id=ensure_joining_fee(profile).id)
        if not fee.settled:
            post(wallet, "JOINING_FEE", -min(joining, recharge.amount_paise), actor=profile.user, recharge=recharge,
                 note="Joining fee (from first recharge)")
            fee.amount_paise = joining
            fee.reference = f"WALLET-{recharge.id}"[:80]
            fee.save(update_fields=["amount_paise", "reference", "updated_at"])
            mark_fee_paid_online(fee, recharge.provider_payment_id)
    AuditLog.objects.create(actor=profile.user, action="WALLET_RECHARGED", resource_type="WalletRecharge",
                            resource_id=str(recharge.id),
                            metadata={"amount_paise": recharge.amount_paise, "payment_id": recharge.provider_payment_id})
    return recharge


def refresh_pending(profile):
    """Ask Razorpay about recent unpaid links, so the balance updates even if the webhook is late or missing."""
    if not (settings.RAZORPAY_ENABLED and settings.RAZORPAY_KEY_ID):
        return
    from domains.payments.services import get_provider

    pending = WalletRecharge.objects.filter(wallet__technician=profile, status="PENDING",
                                            created_at__gte=timezone.now() - RECHARGE_CHECK_WINDOW).exclude(provider_link_id="")
    for recharge in pending[:5]:
        if recharge.provider_link_id.startswith("order_"):
            _refresh_order(recharge, get_provider)
            continue
        try:
            link = get_provider().fetch_payment_link(recharge.provider_link_id)
        except Exception:  # noqa: BLE001 — a provider hiccup must not break the wallet screen
            log.warning("Could not check payment link %s", recharge.provider_link_id, exc_info=True)
            continue
        status = link.get("status")
        if status == "paid":
            payments = link.get("payments") or []
            payment_id = payments[-1].get("payment_id", "") if payments and isinstance(payments[-1], dict) else ""
            complete_recharge(recharge.id, payment_id, link.get("amount_paid", -1))
        elif status in ("expired", "cancelled"):
            WalletRecharge.objects.filter(id=recharge.id, status="PENDING").update(status="EXPIRED", updated_at=timezone.now())


def _refresh_order(recharge, get_provider):
    """An in-app recharge whose app never came back to verify it (closed, crashed): credit it if Razorpay captured it."""
    try:
        payments = get_provider().fetch_order_payments(recharge.provider_link_id)
    except Exception:  # noqa: BLE001 — a provider hiccup must not break the wallet screen
        log.warning("Could not check order %s", recharge.provider_link_id, exc_info=True)
        return
    for payment in payments:
        if isinstance(payment, dict) and payment.get("status") == "captured":
            complete_recharge(recharge.id, payment.get("id", ""), payment.get("amount", -1))
            return


def handle_payment_link_paid(payload):
    """Razorpay webhook "payment_link.paid". Returns True when it was a wallet recharge."""
    link = (payload.get("payload", {}).get("payment_link", {}) or {}).get("entity", {}) or {}
    payment = (payload.get("payload", {}).get("payment", {}) or {}).get("entity", {}) or {}
    recharge = WalletRecharge.objects.filter(provider_link_id=str(link.get("id", ""))).first() if link.get("id") else None
    if recharge is None:
        return False
    complete_recharge(recharge.id, payment.get("id", ""), link.get("amount_paid", payment.get("amount", -1)))
    return True


@transaction.atomic
def adjust(profile, staff_user, amount_paise, kind, note):
    """Staff credit or debit (refund for a cancelled lead, correction). Balance may not go below zero."""
    from rest_framework import serializers

    if kind not in ("REFUND", "ADJUSTMENT") or amount_paise == 0:
        raise serializers.ValidationError("Choose a refund or adjustment with a non-zero amount.")
    wallet = wallet_for(profile, lock=True)
    if wallet.balance_paise + amount_paise < 0:
        raise serializers.ValidationError("This would make the balance negative.")
    tx = post(wallet, kind, amount_paise, actor=staff_user, note=note)
    AuditLog.objects.create(actor=staff_user, action="WALLET_ADJUSTED", resource_type="PartnerWallet",
                            resource_id=str(wallet.id), metadata={"kind": kind, "amount_paise": amount_paise, "note": note})
    return tx


def wallet_data(profile, limit=50):
    wallet = wallet_for(profile)
    rows = wallet.transactions.select_related("assignment__booking__service").order_by("-created_at")[:limit]
    return {"balance_paise": wallet.balance_paise, "lead_charge_paise": settings.WALLET_LEAD_CHARGE_PAISE,
            "low_balance_paise": settings.WALLET_LOW_BALANCE_PAISE, "recharge_paise": settings.WALLET_RECHARGE_PAISE,
            "transactions": [{"id": str(t.id), "kind": t.kind, "amount_paise": t.amount_paise,
                              "balance_after_paise": t.balance_after_paise, "created_at": t.created_at,
                              "note": t.note, "job": _job_ref(t)} for t in rows]}


def _job_ref(tx):
    """The job a lead charge (or its refund) belongs to, so the partner can see what each deduction was for."""
    a = tx.assignment
    if a is None:
        return None
    return {"id": str(a.id), "booking_reference": a.booking.reference, "service": a.booking.service.name}


# ---- API views ----
from rest_framework import serializers as _s  # noqa: E402
from rest_framework.permissions import IsAuthenticated  # noqa: E402
from rest_framework.response import Response  # noqa: E402
from rest_framework.views import APIView  # noqa: E402


class TechnicianWalletView(APIView):
    """GET /technicians/wallet/: balance, lead charge and history (checks unpaid recharges first)."""
    permission_classes = [IsAuthenticated]

    def get(self, request):
        from .services import profile_for

        if not enabled():
            raise WalletDisabled()
        profile = profile_for(request.user)
        refresh_pending(profile)
        return Response(wallet_data(profile))


class RechargeVerifyInput(_s.Serializer):
    razorpay_order_id = _s.CharField(max_length=64)
    razorpay_payment_id = _s.CharField(max_length=64)
    razorpay_signature = _s.CharField(max_length=256)


class TechnicianWalletRechargeOrderView(APIView):
    """POST /technicians/wallet/recharge/order/: a Razorpay order for the in-app checkout."""
    permission_classes = [IsAuthenticated]

    def post(self, request):
        from .services import profile_for

        if not enabled():
            raise WalletDisabled()
        return Response(start_recharge_order(profile_for(request.user), request.user), status=201)


class TechnicianWalletRechargeVerifyView(APIView):
    """POST /technicians/wallet/recharge/verify/: confirm the in-app payment and return the updated wallet."""
    permission_classes = [IsAuthenticated]

    def post(self, request):
        from .services import profile_for

        if not enabled():
            raise WalletDisabled()
        data = RechargeVerifyInput(data=request.data)
        data.is_valid(raise_exception=True)
        v = data.validated_data
        profile = profile_for(request.user)
        verify_recharge(profile, v["razorpay_order_id"], v["razorpay_payment_id"], v["razorpay_signature"])
        return Response(wallet_data(profile))


class TechnicianWalletRechargeView(APIView):
    """POST /technicians/wallet/recharge/: a Razorpay payment link to open in the browser."""
    permission_classes = [IsAuthenticated]

    def post(self, request):
        from .services import profile_for

        if not enabled():
            raise WalletDisabled()
        recharge = start_recharge(profile_for(request.user), request.user)
        return Response({"id": str(recharge.id), "amount_paise": recharge.amount_paise,
                         "payment_url": recharge.payment_url}, status=201)


class AdjustInput(_s.Serializer):
    kind = _s.ChoiceField(choices=["REFUND", "ADJUSTMENT"])
    amount_paise = _s.IntegerField(min_value=-10_000_000, max_value=10_000_000)
    note = _s.CharField(max_length=200)


class AdminTechnicianWalletView(APIView):
    """Staff: see a partner's wallet (finance viewers) and refund or adjust it (refund approvers)."""
    permission_classes = [IsAuthenticated]

    def _profile(self, technician_id):
        from django.shortcuts import get_object_or_404

        from .models import TechnicianProfile

        return get_object_or_404(TechnicianProfile, id=technician_id)

    def get(self, request, technician_id):
        from domains.administration.rbac import require

        require(request.user, "VIEW_FINANCE")
        return Response(wallet_data(self._profile(technician_id), limit=200))

    def post(self, request, technician_id):
        from domains.administration.rbac import require

        require(request.user, "APPROVE_REFUNDS")
        data = AdjustInput(data=request.data)
        data.is_valid(raise_exception=True)
        profile = self._profile(technician_id)
        adjust(profile, request.user, data.validated_data["amount_paise"], data.validated_data["kind"],
               data.validated_data["note"])
        return Response(wallet_data(profile, limit=200), status=201)
