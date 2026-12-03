"""Order Bill / payment Receipt PDFs and their WhatsApp messages, for the order screen.

GET  /orders/{order_id}/bill/pdf                          the bill PDF, as of now
GET  /orders/{order_id}/payments/{payment_id}/receipt/pdf  one payment's receipt PDF
GET  /orders/{order_id}/whatsapp                          can this firm send + message history
POST /orders/{order_id}/whatsapp/bill                     (re)send the bill now
POST /orders/{order_id}/whatsapp/receipt                  (re)send a payment's receipt now

Bills and receipts are also sent automatically (see whatsapp_service); these endpoints are
for previewing/downloading and for sending again by hand.
"""
from fastapi import APIRouter, Depends, HTTPException, Response, status
from sqlalchemy.orm import Session

from app.core import whatsapp_pdf
from app.core.database import get_db
from app.core.deps import require_entitlement, require_unlocked_org
from app.core.files import content_disposition
from app.models import CustomerPayment, User, WhatsAppMessage
from app.routers.sales_orders import _edit, _org_id, _owned, _view
from app.schemas.whatsapp import WhatsAppMessageOut, WhatsAppReceiptSend, WhatsAppStatusOut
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


@router.get("/{order_id}/bill/pdf")
def bill_pdf(order_id: str, download: bool = False, user: User = Depends(_view),
             db: Session = Depends(get_db)) -> Response:
    order = _owned(db, order_id, _org_id(user), user)
    doc, _, filename = whatsapp_service.build_bill(db, order)
    return _pdf(whatsapp_pdf.render(doc), filename, download)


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


@router.post("/{order_id}/whatsapp/bill", response_model=WhatsAppMessageOut)
def send_bill(order_id: str, user: User = Depends(_edit), _unlocked: User = Depends(require_unlocked_org),
              db: Session = Depends(get_db)) -> WhatsAppMessage:
    org_id = _org_id(user)
    order = _owned(db, order_id, org_id, user)
    if order.status in ("draft", "cancelled", "awaiting_approval"):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST,
                            detail=f"A bill cannot be sent for an order that is '{order.status}'")
    whatsapp_service.require_available(db, org_id)
    return whatsapp_service.send(db, "bill", org_id, order.id, trigger="manual", requested_by=user.id)


@router.post("/{order_id}/whatsapp/receipt", response_model=WhatsAppMessageOut)
def send_receipt(order_id: str, payload: WhatsAppReceiptSend, user: User = Depends(_edit),
                 _unlocked: User = Depends(require_unlocked_org), db: Session = Depends(get_db)) -> WhatsAppMessage:
    org_id = _org_id(user)
    order = _owned(db, order_id, org_id, user)
    payment = _order_payment(db, order, payload.payment_id)
    whatsapp_service.require_available(db, org_id)
    return whatsapp_service.send(db, "receipt", org_id, order.id, payment.id, trigger="manual", requested_by=user.id)
