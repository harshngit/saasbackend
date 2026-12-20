"""Invoice re-send on WhatsApp for the delivery app.

POST /delivery/orders/{order_id}/whatsapp/invoice

A delivery partner can send an order's existing invoice to the order's customer again
(2nd / 3rd copy), without holding `sales_orders:edit` (which also allows cancel and
reassign). Only for orders assigned to the caller; only the order's customer's number.
At most one send per order every 30 seconds (a double tap sends once).
"""
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.core.deps import require_entitlement, require_permission, require_unlocked_org
from app.models import Delivery, SalesOrder, User, WhatsAppMessage
from app.schemas.whatsapp import WhatsAppInvoiceSend, WhatsAppMessageOut
from app.services import role_service, whatsapp_service

router = APIRouter(
    prefix="/delivery",
    tags=["delivery_whatsapp"],
    dependencies=[Depends(require_entitlement("sales.deliveries"))],
)

_view = require_permission("deliveries", "view")

RESEND_INTERVAL_SECONDS = 30

_NOT_FOUND = HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Order not found")


def _org_id(user: User) -> str:
    if not user.organization_id:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="No organization on this account")
    return user.organization_id


def _assigned_to(db: Session, order: SalesOrder, user: User) -> bool:
    """The order is the caller's to deliver: they are its assigned delivery partner, or
    the partner on one of its (not cancelled) deliveries -- a vehicle load can set the
    delivery's partner without changing the order's."""
    if order.assigned_delivery_partner_id == user.id:
        return True
    return db.query(Delivery.id).filter(
        Delivery.organization_id == order.organization_id,
        Delivery.sales_order_id == order.id,
        Delivery.delivery_partner_id == user.id,
        Delivery.status != "cancelled",
    ).first() is not None


def _aware(moment: datetime) -> datetime:
    return moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)


@router.post("/orders/{order_id}/whatsapp/invoice", response_model=WhatsAppMessageOut)
def resend_invoice(
    order_id: str,
    payload: WhatsAppInvoiceSend | None = None,
    user: User = Depends(_view),
    _unlocked: User = Depends(require_unlocked_org),
    db: Session = Depends(get_db),
) -> WhatsAppMessage:
    """Send the order's invoice to its customer on WhatsApp now (default: the latest invoice).

    Errors:
      404  the order is not in your firm, or not assigned to you
      404  `invoice_id` is not one of this order's invoices
      409  {"code": "NO_INVOICE"}: the order has no invoice yet
      429  {"code": "RESEND_TOO_SOON", "retry_after": seconds}: sent less than 30 s ago
      403  WhatsApp messages are not on the firm's plan; 503 WhatsApp is not set up
    Returns the message row: status sent | failed | skipped, with `error` when not sent.
    """
    org_id = _org_id(user)
    order = db.get(SalesOrder, order_id)
    if order is None or order.organization_id != org_id:
        raise _NOT_FOUND
    if role_service.data_scope(db, user) != "all" and not _assigned_to(db, order, user):
        raise _NOT_FOUND

    invoice_id = payload.invoice_id if payload else None
    if invoice_id:
        sendable = {inv.id for inv in whatsapp_service._sendable_invoices(db, org_id, order.id)}
        if invoice_id not in sendable:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND,
                                detail="Invoice not found for this order (credit notes and returned invoices are not sent)")
    else:
        latest = whatsapp_service.latest_invoice(db, org_id, order.id)
        if latest is None:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT,
                                detail={"code": "NO_INVOICE", "message": "This order has no invoice yet."})
        invoice_id = latest.id
    whatsapp_service.require_available(db, org_id)

    # Duplicate-tap guard. Lock the order row so a second request waits until the first
    # has committed its message row (send() commits it before calling the provider).
    db.query(SalesOrder.id).filter(SalesOrder.id == order.id).with_for_update().first()
    last = (db.query(WhatsAppMessage)
            .filter(WhatsAppMessage.organization_id == org_id,
                    WhatsAppMessage.order_id == order.id,
                    WhatsAppMessage.kind == "invoice",
                    WhatsAppMessage.trigger == "manual",
                    WhatsAppMessage.status.in_(("queued", "sent")))
            .order_by(WhatsAppMessage.created_at.desc())
            .first())
    if last is not None:
        age = (datetime.now(timezone.utc) - _aware(last.created_at)).total_seconds()
        if age < RESEND_INTERVAL_SECONDS:
            wait = max(int(RESEND_INTERVAL_SECONDS - age) + 1, 1)
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail={"code": "RESEND_TOO_SOON",
                        "message": f"The invoice was just sent. Please wait {wait} seconds before sending again.",
                        "retry_after": wait},
                headers={"Retry-After": str(wait)},
            )
    return whatsapp_service.send(db, "invoice", org_id, order.id, invoice_id, trigger="manual", requested_by=user.id)
