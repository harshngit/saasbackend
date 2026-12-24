"""Payment Receipt PDFs, and the WhatsApp receipt / invoice messages, for the order screen.

GET  /orders/{order_id}/payments/{payment_id}/receipt/pdf  one payment's receipt PDF
GET  /orders/{order_id}/whatsapp                          can this firm send + message history
POST /orders/{order_id}/whatsapp/receipt                  (re)send a payment's receipt now
POST /orders/{order_id}/whatsapp/invoice                  (re)send an invoice now

Receipts (each payment) are also sent automatically. Invoices go out only from these Send
endpoints, unless WHATSAPP_AUTO_SEND_INVOICES is on -- see whatsapp_service. The invoice PDF
itself is GET /invoices/{id}/pdf.
"""
from fastapi import APIRouter, Depends, HTTPException, Response, status
from sqlalchemy.orm import Session

from app.core import whatsapp_pdf
from app.core.database import get_db
from app.core.deps import require_entitlement, require_unlocked_org
from app.core.files import content_disposition
from app.models import CustomerPayment, User, WhatsAppMessage
from app.routers.sales_orders import _edit, _org_id, _owned, _view
from app.schemas.whatsapp import WhatsAppInvoiceSend, WhatsAppMessageOut, WhatsAppReceiptSend, WhatsAppStatusOut
from app.services import whatsapp_service

router = APIRouter(
    prefix="/orders",
    tags=["order_whatsapp"],
    dependencies=[Depends(require_entitlement("sales.orders"))],
)


def _pdf(content: bytes, filename: str, download: bool) -> Response:
    return Response(
        content=content,
        media_type="application/pdf",
        headers={"Content-Disposition": content_disposition(filename, "attachment" if download else "inline"),
                 "Cache-Control": "no-store"},
    )


def _order_payment(db: Session, order, payment_id: str) -> CustomerPayment:  # noqa: ANN001
    payment = db.get(CustomerPayment, payment_id)
    if payment is None or payment.order_id != order.id or payment.organization_id != order.organization_id:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Payment not found for this order")
    return payment


@router.get("/{order_id}/payments/{payment_id}/receipt/pdf")
def receipt_pdf(order_id: str, payment_id: str, download: bool = False, user: User = Depends(_view),
                db: Session = Depends(get_db)) -> Response:
    order = _owned(db, order_id, _org_id(user), user)
    payment = _order_payment(db, order, payment_id)
    doc, _, filename = whatsapp_service.build_receipt(db, order, payment)
    return _pdf(whatsapp_pdf.render(doc), filename, download)


@router.get("/{order_id}/whatsapp", response_model=WhatsAppStatusOut)
def whatsapp_status(order_id: str, user: User = Depends(_view), db: Session = Depends(get_db)) -> dict:
    org_id = _org_id(user)
    order = _owned(db, order_id, org_id, user)
    reason = whatsapp_service.unavailable_reason(db, org_id)
    messages = []
    if whatsapp_service.log_available(db):
        messages = (db.query(WhatsAppMessage)
                    .filter(WhatsAppMessage.order_id == order.id, WhatsAppMessage.organization_id == org_id)
                    .order_by(WhatsAppMessage.created_at.desc()).all())
    return {"available": reason is None, "unavailable_reason": reason, "messages": messages}


@router.post("/{order_id}/whatsapp/receipt", response_model=WhatsAppMessageOut)
def send_receipt(order_id: str, payload: WhatsAppReceiptSend, user: User = Depends(_edit),
                 _unlocked: User = Depends(require_unlocked_org), db: Session = Depends(get_db)) -> WhatsAppMessage:
    org_id = _org_id(user)
    order = _owned(db, order_id, org_id, user)
    payment = _order_payment(db, order, payload.payment_id)
    whatsapp_service.require_available(db, org_id)
    return whatsapp_service.send(db, "receipt", org_id, order.id, payment.id, trigger="manual", requested_by=user.id)


@router.post("/{order_id}/whatsapp/invoice", response_model=WhatsAppMessageOut)
def send_invoice(order_id: str, payload: WhatsAppInvoiceSend | None = None, user: User = Depends(_edit),
                 _unlocked: User = Depends(require_unlocked_org), db: Session = Depends(get_db)) -> WhatsAppMessage:
    """Send one of the order's invoices on WhatsApp now (default: its latest invoice). Any
    order with an invoice can be sent by hand; the automatic send waits for delivery."""
    org_id = _org_id(user)
    order = _owned(db, order_id, org_id, user)
    invoice_id = payload.invoice_id if payload else None
    sendable = {inv.id: inv for inv in whatsapp_service._sendable_invoices(db, org_id, order.id)}
    if invoice_id:
        if invoice_id not in sendable:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND,
                                detail="Invoice not found for this order (credit notes and returned invoices are not sent)")
    else:
        latest = whatsapp_service.latest_invoice(db, org_id, order.id)
        if latest is None:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST,
                                detail="This order has no invoice yet")
        invoice_id = latest.id
    whatsapp_service.require_available(db, org_id)
    return whatsapp_service.send(db, "invoice", org_id, order.id, invoice_id, trigger="manual", requested_by=user.id)
