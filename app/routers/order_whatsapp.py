"""Payment Receipt PDFs, and the WhatsApp receipt / invoice messages, for the order screen.

GET  /orders/{order_id}/payments/{payment_id}/receipt/pdf  one payment's receipt PDF
GET  /orders/{order_id}/whatsapp                          can this firm send + message history
POST /orders/{order_id}/whatsapp/receipt                  (re)send a payment's receipt now
POST /orders/{order_id}/whatsapp/invoice                  (re)send an invoice now
POST /orders/{order_id}/whatsapp/bill                     (re)send the BILL (payment not completed) now;
                                                          delivered / partially delivered + balance due only
POST /orders/{order_id}/send-bill                         the same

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
from app.models import CustomerPayment, Delivery, User, WhatsAppMessage
from app.routers.sales_orders import _edit, _org_id, _owned, _view
from app.schemas.whatsapp import WhatsAppBillSend, WhatsAppInvoiceSend, WhatsAppMessageOut, WhatsAppReceiptSend, WhatsAppStatusOut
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


@router.post("/{order_id}/whatsapp/bill", response_model=WhatsAppMessageOut)
@router.post("/{order_id}/send-bill", response_model=WhatsAppMessageOut)
def send_bill(order_id: str, payload: WhatsAppBillSend | None = None, user: User = Depends(_edit),
              _unlocked: User = Depends(require_unlocked_org), db: Session = Depends(get_db)) -> WhatsAppMessage:
    """Send the BILL ("PAYMENT NOT COMPLETED": total and balance due) on WhatsApp now -- the
    same PDF and template as the automatic bill. A resend is on purpose, so it sends every
    time -- but only after the goods reached the customer and while money is still due
    (client points 1229). Same permission as Send Invoice. `delivery_id` is optional
    (default: the order's latest delivered / partially delivered delivery; the bill is dated
    today when there is none, e.g. a collected pickup order).

    Checks, in this order (nothing is sent or recorded when one fails):
    404 / 403                     order (or the given delivery) not found / no permission
    409 {"code": "NOT_DELIVERED"} the order is not delivered or partially delivered yet
                                  (or the given delivery is not)
    409 {"code": "NOTHING_DUE"}   the order has no balance due
    409 {"code": "COLLECTION_PENDING_APPROVAL", "pending_amount", "balance_due"}
                                  collections waiting for approval already cover the balance
                                  (a part cover still sends: the bill shows the approved figures)
    422 {"code": "NO_PHONE"}      the customer has no valid Indian mobile number
    503 / 403                     WhatsApp not set up / not on the plan (as Send Invoice)"""
    org_id = _org_id(user)
    order = _owned(db, order_id, org_id, user)
    delivery_id = payload.delivery_id if payload else None
    delivery = None
    if delivery_id:
        delivery = db.get(Delivery, delivery_id)
        if delivery is None or delivery.sales_order_id != order.id or delivery.organization_id != org_id:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Delivery not found for this order")
    delivered = (delivery.status in whatsapp_service.BILL_DELIVERED_STATES if delivery is not None
                 else whatsapp_service.order_delivered(db, order))
    if not delivered:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail={
            "code": "NOT_DELIVERED",
            "message": "The bill can be sent only after the order is delivered or partially delivered."})
    balance = whatsapp_service.bill_figures(db, order)[1]
    if balance <= 0.009:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT,
                            detail={"code": "NOTHING_DUE", "message": "This order has no balance due."})
    covered, pending, balance = whatsapp_service.pending_covers_balance(db, order)
    if covered:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail={
            "code": "COLLECTION_PENDING_APPROVAL",
            "message": ("Money collected for this order (or a Collect Payment collection of the customer "
                        "that goes to this order) is waiting for approval and covers the balance. "
                        "Approve or void the collection first."),
            "pending_amount": pending,
            "balance_due": balance})
    if whatsapp_service._customer_phone(order.customer) is None:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                            detail={"code": "NO_PHONE", "message": whatsapp_service.NO_PHONE})
    if not delivery_id:
        latest = (db.query(Delivery)
                  .filter(Delivery.organization_id == org_id, Delivery.sales_order_id == order.id,
                          Delivery.status.in_(whatsapp_service.BILL_DELIVERED_STATES))
                  .order_by(Delivery.confirmed_at.desc().nullslast(), Delivery.id.desc()).first())
        delivery_id = latest.id if latest is not None else None
    whatsapp_service.require_available(db, org_id)
    return whatsapp_service.send(db, "bill", org_id, order.id, delivery_id, trigger="manual", requested_by=user.id)
