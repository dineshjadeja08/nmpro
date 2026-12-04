"""Payment receipts, distinct from tax invoices.

NammaPros receives the online advance; the independent professional receives
payments made at the visit. The receipt identifies each payee explicitly.
"""
import io
from pathlib import Path
from xml.sax.saxutils import escape

from django.http import FileResponse, Http404
from django.shortcuts import get_object_or_404
from django.utils import timezone
from rest_framework.permissions import IsAuthenticated
from rest_framework.views import APIView

from domains.bookings.models import Booking

from .models import Payment


def receipt_lines(booking):
    payments = list(Payment.objects.filter(booking=booking, status="CAPTURED").order_by("verified_at", "created_at"))
    assignment = getattr(booking, "technician_assignment", None)
    pro = assignment.technician.display_name if assignment else "the service professional"
    lines = []
    for p in payments:
        when = timezone.localtime(p.verified_at or p.created_at).strftime("%d %b %Y")
        if p.payment_method == "ONLINE":
            lines.append((f"{when}  Advance paid online - received by NammaPros (ref {p.provider_payment_id[-10:]})",
                          p.amount_paise))
        else:
            label = "Approved extra work" if p.payment_type == "EXTRA_WORK" else "Service balance"
            lines.append((f"{when}  {label} - paid by {p.payment_method} directly to {pro}", p.amount_paise))
    return payments, lines, pro


def receipt_available(booking):
    return Payment.objects.filter(booking=booking, status="CAPTURED").exists()


def build_receipt_pdf(booking):
    from reportlab.lib import colors
    from reportlab.lib.enums import TA_CENTER, TA_RIGHT
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import ParagraphStyle
    from reportlab.platypus import Image, Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

    payments, _, pro = receipt_lines(booking)
    if not payments:
        raise Http404

    ink = colors.HexColor("#171717")
    burgundy = colors.HexColor("#800020")
    line = colors.HexColor("#C9C2C4")
    pale = colors.HexColor("#FAF7F8")
    page_width, _ = A4
    body_width = page_width - 96
    styles = {
        "title": ParagraphStyle("receipt-title", fontName="Helvetica-Bold", fontSize=25, leading=30, textColor=ink),
        "label": ParagraphStyle("receipt-label", fontName="Helvetica-Bold", fontSize=10, leading=15, textColor=ink),
        "body": ParagraphStyle("receipt-body", fontName="Helvetica", fontSize=9, leading=14, textColor=ink),
        "small": ParagraphStyle("receipt-small", fontName="Helvetica", fontSize=8, leading=12,
                                textColor=colors.HexColor("#57534E")),
        "right": ParagraphStyle("receipt-right", fontName="Helvetica", fontSize=9, leading=14,
                                textColor=ink, alignment=TA_RIGHT),
        "right_bold": ParagraphStyle("receipt-right-bold", fontName="Helvetica-Bold", fontSize=10,
                                     leading=15, textColor=ink, alignment=TA_RIGHT),
        "center": ParagraphStyle("receipt-center", fontName="Helvetica-Bold", fontSize=9,
                                 leading=14, textColor=ink, alignment=TA_CENTER),
    }

    def p(value, style="body"):
        return Paragraph(escape(str(value)).replace("\n", "<br/>"), styles[style])

    def money(paise):
        return f"INR {paise / 100:,.2f}"

    def footer(pdf, doc):
        pdf.saveState()
        pdf.setFillColor(burgundy)
        pdf.rect(0, 0, page_width, 9, stroke=0, fill=1)
        pdf.setFillColor(colors.HexColor("#57534E"))
        pdf.setFont("Helvetica", 8)
        pdf.drawString(48, 35, "NammaPros  |  Your Home. Our Expertise.")
        pdf.drawRightString(page_width - 48, 35, f"Page {doc.page}")
        pdf.restoreState()

    buf = io.BytesIO()
    doc = SimpleDocTemplate(buf, pagesize=A4, leftMargin=48, rightMargin=48,
                            topMargin=42, bottomMargin=64,
                            title=f"Payment receipt {booking.reference}", author="NammaPros")
    story = []
    logo_path = Path(__file__).with_name("assets") / "nammapros-logo.png"
    logo = Image(str(logo_path), width=150, height=31.15) if logo_path.is_file() else p("NammaPros", "title")
    heading = Table([[p("PAYMENT RECEIPT", "title"), logo]], colWidths=[body_width - 170, 170])
    heading.setStyle(TableStyle([("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
                                 ("ALIGN", (1, 0), (1, 0), "RIGHT"),
                                 ("LEFTPADDING", (0, 0), (-1, -1), 0),
                                 ("RIGHTPADDING", (0, 0), (-1, -1), 0)]))
    story.extend([heading, Spacer(1, 12)])

    latest = max(payment.verified_at or payment.created_at for payment in payments)
    meta = Table([[p(f"Booking reference: {booking.reference}"),
                   p(f"Receipt date: {timezone.localtime(latest):%d/%m/%Y}", "right")]],
                 colWidths=[body_width / 2] * 2)
    meta.setStyle(TableStyle([("LEFTPADDING", (0, 0), (-1, -1), 0),
                              ("RIGHTPADDING", (0, 0), (-1, -1), 0)]))
    story.extend([meta, Spacer(1, 31)])

    customer = booking.user.get_full_name() or booking.user.username
    address = booking.address if booking.address_id else None
    address_text = ", ".join(str(part) for part in (
        address.line_1 if address else "", address.locality if address else "",
        address.city if address else "", address.postal_code if address else "") if part)
    visit = timezone.localtime(booking.slot.start_at).strftime("%d %b %Y, %I:%M %p") if booking.slot_id else "To be scheduled"
    details = Table([
        [p("BOOKING DETAILS", "label"), p("BILL TO", "label")],
        [p(f"{booking.service.name} - {booking.package.name}\nVisit: {visit}\nProfessional: {pro}"),
         p(f"{customer}\n{address_text}")],
    ], colWidths=[body_width * .55, body_width * .45])
    details.setStyle(TableStyle([("VALIGN", (0, 0), (-1, -1), "TOP"),
                                 ("LEFTPADDING", (0, 0), (-1, -1), 0),
                                 ("RIGHTPADDING", (0, 0), (0, -1), 18),
                                 ("RIGHTPADDING", (1, 0), (1, -1), 0),
                                 ("BOTTOMPADDING", (0, 0), (-1, 0), 8)]))
    story.extend([details, Spacer(1, 28)])

    rows = [[p("PAYMENT DETAILS", "label"), p("METHOD", "center"), p("AMOUNT", "right_bold")]]
    for payment in payments:
        when = timezone.localtime(payment.verified_at or payment.created_at).strftime("%d %b %Y")
        if payment.payment_method == "ONLINE":
            title = "Online advance"
            payee = "Received by NammaPros"
            ref = f" | Ref {payment.provider_payment_id[-10:]}" if payment.provider_payment_id else ""
        else:
            title = "Approved extra work" if payment.payment_type == "EXTRA_WORK" else "Service balance"
            payee = f"Received directly by {pro}"
            ref = ""
        detail = Paragraph(f"<b>{escape(title)}</b><br/><font color='#57534E' size='8'>"
                           f"{escape(when + ' | ' + payee + ref)}</font>", styles["body"])
        rows.append([detail, p(payment.payment_method, "center"), p(money(payment.amount_paise), "right")])
    grid = Table(rows, colWidths=[body_width - 188, 75, 113], repeatRows=1)
    grid.setStyle(TableStyle([("BACKGROUND", (0, 0), (-1, 0), pale),
                              ("BOX", (0, 0), (-1, -1), .7, ink),
                              ("INNERGRID", (0, 0), (-1, -1), .5, line),
                              ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
                              ("TOPPADDING", (0, 0), (-1, -1), 11),
                              ("BOTTOMPADDING", (0, 0), (-1, -1), 11)]))
    story.extend([grid, Spacer(1, 28)])

    snapshot = getattr(booking, "price_snapshot", None)
    summary_rows = []
    if snapshot is not None:
        discount = -sum(int(item.get("amount_paise", 0)) for item in (snapshot.lines or [])
                        if isinstance(item, dict) and item.get("code") == "DISCOUNT")
        summary_rows.append([p("Booked price"), p(money(snapshot.total_paise + discount), "right")])
        if discount:
            summary_rows.append([p("Referral discount"), p(f"- {money(discount)}", "right")])
    summary_rows.append([p("TOTAL PAID TO DATE", "label"),
                         p(money(sum(payment.amount_paise for payment in payments)), "right_bold")])
    summary = Table(summary_rows, colWidths=[137, 108])
    summary.setStyle(TableStyle([("BOX", (0, 0), (-1, -1), .7, ink),
                                 ("INNERGRID", (0, 0), (-1, -1), .5, line),
                                 ("BACKGROUND", (0, -1), (-1, -1), pale),
                                 ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
                                 ("TOPPADDING", (0, 0), (-1, -1), 10),
                                 ("BOTTOMPADDING", (0, 0), (-1, -1), 10)]))
    notes = [p("NOTES / TERMS", "label"), Spacer(1, 8),
             p("This is a payment receipt, not a tax invoice."), Spacer(1, 6),
             p("NammaPros is the booking platform. It receives only the online advance. "
               "The independent professional receives payments made at the visit directly.", "small")]
    closing = Table([[notes, summary]], colWidths=[body_width - 257, 257])
    closing.setStyle(TableStyle([("VALIGN", (0, 0), (-1, -1), "TOP"),
                                 ("LEFTPADDING", (0, 0), (-1, -1), 0),
                                 ("RIGHTPADDING", (0, 0), (0, 0), 14),
                                 ("RIGHTPADDING", (1, 0), (1, 0), 0)]))
    story.append(closing)
    doc.build(story, onFirstPage=footer, onLaterPages=footer)
    buf.seek(0)
    return buf


def _response(booking):
    return FileResponse(build_receipt_pdf(booking), as_attachment=True,
                        filename=f"{booking.reference}-receipt.pdf", content_type="application/pdf")


class CustomerReceiptView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request, booking_id):
        booking = get_object_or_404(Booking.objects.select_related("user", "service", "package", "slot", "address",
                                                                    "price_snapshot"), id=booking_id, user=request.user)
        return _response(booking)


class TechnicianReceiptView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request, job_id):
        from domains.technicians.models import JobAssignment
        from domains.technicians.services import profile_for

        profile = profile_for(request.user, verified=True)
        job = get_object_or_404(JobAssignment.objects.select_related(
            "booking__user", "booking__service", "booking__package", "booking__slot", "booking__address",
            "booking__price_snapshot"), id=job_id, technician=profile)
        return _response(job.booking)
