"""Customer WhatsApp messages through MSG91: each payment Receipt and the order's Invoice, as PDF.

When they go out:
- Receipt (automatic): for every payment recorded against an order (payment_service.record -- every
  route that takes a payment goes through it). A partial payment gets a "Partially Paid"
  receipt; the payment that settles the order gets a "Fully Paid" one.
- Bill ("PAYMENT NOT COMPLETED"), automatic: when a delivery is confirmed delivered or
  partially delivered, nothing was collected on it, nothing has been paid on the order and
  a balance is due (checked after the confirm commits). At most once per delivery, shared
  with POST /deliveries/{id}/payment-not-completed. Manual: POST /orders/{id}/whatsapp/bill
  (also /orders/{id}/send-bill) sends again, but only once the order is delivered or
  partially delivered and a balance is due (409 NOT_DELIVERED / NOTHING_DUE otherwise).
- Invoice: only when a user presses Send (POST /orders/{id}/whatsapp/invoice or
  POST /delivery/orders/{id}/whatsapp/invoice), default the order's latest invoice.
  The automatic send below runs only when WHATSAPP_AUTO_SEND_INVOICES is on (default off):
  whenever a delivery is confirmed -- partial or full -- (and on pickup / "Delivered"),
  each of the order's invoices not sent yet -- the same PDF GET /invoices/{id}/pdf gives
  (format=detailed, the firm's own invoice settings). An invoice made after something was
  delivered (e.g. a per-delivery invoice) goes out when it is made. Credit notes and
  returned invoices are never sent.
  Each invoice goes out automatically at most once; the order screen can send it again.
  On the message row, payment_id holds the invoice id for kind "invoice" (no new column);
  the API shows it as invoice_id.

How: the request only *queues* the message on its database session. After that session
COMMITS, the message is built and sent on a background thread, so a WhatsApp problem can
never fail or slow down an order or a payment, and nothing is sent for work that rolled back.
Every attempt is a row in whatsapp_messages (status queued -> sent | failed | skipped).

When nothing is sent: WHATSAPP_ENABLED off / MSG91 not configured, the whatsapp_messages
table not created yet (alembic/pending), or the firm's plan lacks
notifications.whatsapp_delivery. A customer without a valid Indian mobile number gets a
"skipped" row, so the order screen can say why.

Errors are sanitized like otp_service: MSG91's own text, the AuthKey and full phone numbers
are never logged or returned.
"""
from __future__ import annotations

import logging
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone

import requests as http_requests
from fastapi import HTTPException, status
from sqlalchemy import event, func
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.phone import mask, normalize_indian_mobile

logger = logging.getLogger("crm.whatsapp")

SEND_URL = "https://api.msg91.com/api/v5/whatsapp/whatsapp-outbound-message/bulk/"
_TIMEOUT_SECONDS = 15
_QUEUE_KEY = "crm_whatsapp_queue"
FEATURE_KEY = "notifications.whatsapp_delivery"
_MAX_IMAGE_BYTES = 3 * 1024 * 1024
_MAX_ITEM_IMAGES = 20
_LINK_SECONDS = 24 * 3600  # WhatsApp copies the document when it delivers the message

# Sanitized, user-facing reasons stored on a message row.
NO_PHONE = "Customer has no valid Indian mobile number"
NOT_ON_WHATSAPP = "The customer's number could not receive the WhatsApp message"
PROVIDER_CONFIG = "WhatsApp template or account settings were rejected by the provider"
PROVIDER_DOWN = "WhatsApp provider is unavailable; try again later"
DOCUMENT_FAILED = "The PDF could not be prepared"
NO_INVOICE = "Delivered, but the order has no invoice yet: it is sent when the invoice is generated"
NO_BILL_TEMPLATE = "The bill WhatsApp template is not set"
NOT_ALLOWLISTED = ("Not sent: this number is not on the WhatsApp test allowlist "
                   "(WHATSAPP_TEST_ALLOWLIST is set on this server)")


def mask_last4(e164: str | None) -> str:
    """Log-safe number: every digit but the last 4 hidden."""
    digits = "".join(ch for ch in (e164 or "") if ch.isdigit())
    return f"******{digits[-4:]}" if len(digits) >= 4 else "<none>"


def test_allowlist() -> frozenset[str] | None:
    """The numbers WhatsApp may go to on this server, or None for no restriction. Entries
    are normalised like customer numbers; a set list whose entries are all invalid allows
    nothing (fails safe)."""
    raw = (settings.whatsapp_test_allowlist or "").strip()
    if not raw:
        return None
    numbers = {normalize_indian_mobile(part.strip()) for part in raw.split(",") if part.strip()}
    numbers.discard(None)
    return frozenset(numbers)


def allowlisted(e164: str | None) -> bool:
    allowed = test_allowlist()
    return allowed is None or (e164 is not None and e164 in allowed)

# Partial-payment receipt tag (label on the PDF and in its file name).
PAYMENT_INCOMPLETE = "PAYMENT INCOMPLETE"
# The "payment not completed" bill.
PAYMENT_NOT_COMPLETED = "PAYMENT NOT COMPLETED"

_PAYMENT_MODES = {
    "cash": "Cash", "upi": "UPI", "card": "Card", "bank_transfer": "Bank Transfer",
    "bank": "Bank Transfer", "neft": "NEFT", "rtgs": "RTGS", "imps": "IMPS",
    "cheque": "Cheque", "online": "Online", "razorpay": "Online", "wallet": "Wallet",
    "credit": "Credit", "split": "Split",
}

# Names usable in MSG91_WA_*_BODY_VARS, in the template's {{1}}, {{2}}, ... order.
BODY_VALUES = (
    "customer_name", "store_name", "order_number", "order_date", "payment_date",
    "amount", "order_total", "paid_amount", "balance_due", "receipt_number",
    "invoice_number", "invoice_date", "invoice_amount", "delivery_date", "bill_number",
)

_executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix="whatsapp")
_LOG_READY = False


# ------------------------------------------------------------------ availability


def log_available(db: Session) -> bool:
    """True once the whatsapp_messages table exists (alembic/pending migration). Only a
    positive answer is cached, so sending starts as soon as the table appears."""
    global _LOG_READY
    if not _LOG_READY:
        from sqlalchemy import inspect
        try:
            _LOG_READY = inspect(db.connection()).has_table("whatsapp_messages")
        except Exception:  # noqa: BLE001
            return False
    return _LOG_READY


def unavailable_reason(db: Session, org_id: str) -> str | None:
    """Why this firm cannot send WhatsApp messages now, or None when it can."""
    if not settings.whatsapp_configured:
        return "WhatsApp sending is not set up"
    if not log_available(db):
        return "WhatsApp sending is not set up"
    from app.services import entitlement_service
    if not entitlement_service.has_entitlement(db, org_id, FEATURE_KEY):
        return "WhatsApp messages are not available on the current plan"
    return None


# ------------------------------------------------------------------ queueing (request side)


def _queue(db: Session) -> list:
    return db.info.setdefault(_QUEUE_KEY, [])


def queue_invoice(db: Session, order, invoice_id: str | None = None) -> None:  # noqa: ANN001
    """Once the current transaction commits, send the order's invoice(s): the one given, or
    every invoice of the order. Nothing is sent unless something has been delivered by then.
    Only when WHATSAPP_AUTO_SEND_INVOICES is on (default off): otherwise invoices go out
    only from the Send button (the manual endpoints call send() directly)."""
    if not settings.whatsapp_enabled or not settings.whatsapp_auto_send_invoices or order is None:
        return
    _queue(db).append(("invoice", order.organization_id, order.id, invoice_id, None))


def queue_receipt(db: Session, payment) -> None:  # noqa: ANN001
    """Send a receipt for this payment once the current transaction commits (order payments only)."""
    if not settings.whatsapp_enabled or payment is None or not payment.order_id:
        return
    _queue(db).append(("receipt", payment.organization_id, payment.order_id, payment.id,
                       payment.collected_by_user_id))


def queue_bill(db: Session, delivery) -> None:  # noqa: ANN001
    """Once the current transaction commits, send the "payment not completed" bill for this
    delivery (on the message row, payment_id holds the delivery id). Queued even when WhatsApp
    is off, so a "skipped" row says why nothing went out."""
    if delivery is None or not delivery.sales_order_id:
        return
    _queue(db).append(("bill", delivery.organization_id, delivery.sales_order_id, delivery.id, None))


def queue_auto_bill(db: Session, delivery) -> None:  # noqa: ANN001
    """A delivery was just confirmed delivered / partially delivered: once the transaction
    commits, send the bill if the customer paid nothing and a balance is due (decided then,
    so a collection taken in the same request counts)."""
    if not settings.whatsapp_enabled or delivery is None or not delivery.sales_order_id:
        return   # as receipts: nothing is queued while WhatsApp is off
    _queue(db).append(("auto_bill", delivery.organization_id, delivery.sales_order_id, delivery.id, None))


# Bills of one delivery are decided and sent one at a time in this process, so a double
# confirm (two commits close together) cannot send two bills.
_bill_locks: dict[str, threading.Lock] = {}
_bill_locks_guard = threading.Lock()


def _bill_lock(delivery_id: str) -> threading.Lock:
    with _bill_locks_guard:
        return _bill_locks.setdefault(delivery_id, threading.Lock())


BILL_DELIVERED_STATES = ("delivered", "partially_delivered")


def order_delivered(db: Session, order) -> bool:  # noqa: ANN001
    """The goods (or some of them) have reached the customer: the order's fulfilment_status is
    delivered / partially_delivered (set by delivery confirm and by pickup collect), or one of
    its deliveries is. The manual Send Bill needs this (client points 1229, part 1)."""
    from app.models import Delivery
    if (order.fulfilment_status or "") in BILL_DELIVERED_STATES:
        return True
    return db.query(Delivery.id).filter(
        Delivery.organization_id == order.organization_id,
        Delivery.sales_order_id == order.id,
        Delivery.status.in_(BILL_DELIVERED_STATES),
    ).first() is not None


def pending_collections(db: Session, order) -> float:  # noqa: ANN001
    """Money collected for this order that is still waiting for approval: delivery_collections
    rows with reconciliation_status "recorded" (approval makes them "reconciled" and records
    the CustomerPayment; a void makes them "voided"). Counted the way Order Detail counts its
    unreconciled collections: a collection on the order without allocations by its amount,
    one allocated to the order's invoices by those allocations.

    That second part is what covers Collect Payment (and any general customer collection): it
    has no order and no delivery, and is split over the customer's open invoices, oldest first,
    when it is recorded (deliveries.record_general_customer_collection, split_over). Approval
    pays exactly those stored allocations (reconcile_delivery_collection passes them to
    payment_service.record), so the part allocated to THIS order's invoices is exactly what
    approval will put on this order: each pending rupee counts against one invoice, one order."""
    from app.models import DeliveryCollection, DeliveryCollectionAllocation, Invoice
    amounts: dict[str, float] = {}
    direct = db.query(DeliveryCollection).filter(
        DeliveryCollection.organization_id == order.organization_id,
        DeliveryCollection.sales_order_id == order.id,
        DeliveryCollection.reconciliation_status == "recorded",
    ).all()
    for c in direct:
        if not c.allocations:
            amounts[c.id] = float(c.amount or 0.0)
    allocated = (db.query(DeliveryCollectionAllocation.delivery_collection_id, DeliveryCollectionAllocation.amount)
                 .join(DeliveryCollection, DeliveryCollectionAllocation.delivery_collection_id == DeliveryCollection.id)
                 .join(Invoice, DeliveryCollectionAllocation.invoice_id == Invoice.id)
                 .filter(DeliveryCollection.organization_id == order.organization_id,
                         Invoice.order_id == order.id,
                         DeliveryCollection.reconciliation_status == "recorded")
                 .all())
    for coll_id, amount in allocated:
        amounts[coll_id] = amounts.get(coll_id, 0.0) + float(amount or 0.0)
    return round(sum(amounts.values()), 2)


# The automatic bill's skip reason (and the start of its "skipped" row's error) when money
# waiting for approval covers the balance -- the code the manual Send Bill answers with.
PENDING_APPROVAL_SKIP = "COLLECTION_PENDING_APPROVAL"


def auto_bill_skip_reason(db: Session, order, delivery) -> str | None:  # noqa: ANN001
    """None when the automatic bill applies to this delivery, else why not."""
    from app.models import DeliveryCollection
    if delivery is None or order is None or delivery.status not in BILL_DELIVERED_STATES:
        return "not delivered"
    collected = db.query(func.coalesce(func.sum(DeliveryCollection.amount), 0.0)).filter(
        DeliveryCollection.organization_id == delivery.organization_id,
        DeliveryCollection.delivery_id == delivery.id,
        DeliveryCollection.reconciliation_status != "voided",
    ).scalar() or 0.0
    if float(collected) > 0.009:
        return "collected on the delivery"
    # An earlier payment or advance on the order does not stop the bill (Sushil, 1229):
    # the bill shows the balance still due.
    if bill_figures(db, order)[1] <= 0.009:
        return "nothing due"
    # Money waiting for approval (this order's collections, and the part of the customer's
    # Collect Payment / general collections allocated to this order's invoices) covers the
    # balance: no bill, as the manual Send Bill answers 409 (recorded as a skipped row).
    if pending_covers_balance(db, order)[0]:
        return PENDING_APPROVAL_SKIP
    return None


def _auto_bill(db: Session, org_id: str, order_id: str, delivery_id: str) -> None:
    with _bill_lock(delivery_id):
        prev = getattr(_held, "delivery", None)
        _held.delivery = delivery_id   # send() below sees the lock is already ours
        try:
            _auto_bill_locked(db, org_id, order_id, delivery_id)
        finally:
            _held.delivery = prev


def _auto_bill_locked(db: Session, org_id: str, order_id: str, delivery_id: str) -> None:
    from app.models import Delivery, SalesOrder
    order = db.get(SalesOrder, order_id)
    delivery = db.get(Delivery, delivery_id)
    if order is None or order.organization_id != org_id:
        return
    skip = auto_bill_skip_reason(db, order, delivery)
    if skip == PENDING_APPROVAL_SKIP:
        _, pending, balance = pending_covers_balance(db, order)
        logger.info("Automatic bill for order %s skipped: %.2f waiting for approval covers the balance %.2f",
                    order.id, pending, balance)
        _note_bill_skipped(db, org_id, order_id, delivery_id,
                           f"{PENDING_APPROVAL_SKIP}: {pending:.2f} waiting for approval covers the balance "
                           f"{balance:.2f}", None)
        return
    if skip is not None:
        return
    reason = unavailable_reason(db, org_id)
    if reason:
        _note_bill_skipped(db, org_id, order_id, delivery_id, reason, None)
        return
    send(db, "bill", org_id, order_id, delivery_id, trigger="auto")


@event.listens_for(Session, "after_commit")
def _dispatch_after_commit(session: Session) -> None:
    if session.in_nested_transaction():
        return
    jobs = session.info.pop(_QUEUE_KEY, None)
    if not jobs:
        return
    # "Every invoice of the order" already covers a single invoice of the same order queued
    # in this commit: one job, so two workers never send the same invoice at once.
    whole_order = {order_id for kind, _, order_id, ref, _ in jobs if kind == "invoice" and ref is None}
    seen: set = set()
    for kind, org_id, order_id, payment_id, requested_by in jobs:
        if kind == "invoice" and payment_id is not None and order_id in whole_order:
            continue
        key = (kind, order_id, payment_id)
        if key in seen:
            continue
        seen.add(key)
        _submit(kind, org_id, order_id, payment_id, requested_by)


@event.listens_for(Session, "after_rollback")
def _drop_after_rollback(session: Session) -> None:
    session.info.pop(_QUEUE_KEY, None)


def _submit(kind: str, org_id: str, order_id: str, payment_id: str | None, requested_by: str | None) -> None:
    """Run the send off the request thread. Tests replace this to run inline."""
    _executor.submit(_auto_send, kind, org_id, order_id, payment_id, requested_by)


def _auto_send(kind: str, org_id: str, order_id: str, payment_id: str | None, requested_by: str | None) -> None:
    from app.core.database import SessionLocal

    try:
        with SessionLocal() as db:
            if kind == "auto_bill":
                _auto_bill(db, org_id, order_id, payment_id)
                return
            reason = unavailable_reason(db, org_id)
            if kind == "bill" and reason:
                _note_bill_skipped(db, org_id, order_id, payment_id, reason, requested_by)
                return
            if reason:
                return
            if kind == "invoice":
                invoice_ids = _invoices_to_send(db, org_id, order_id, payment_id)
                if invoice_ids is None:
                    _note_no_invoice(db, org_id, order_id)
                for invoice_id in invoice_ids or []:
                    send(db, "invoice", org_id, order_id, invoice_id, trigger="auto")
                return
            send(db, kind, org_id, order_id, payment_id, trigger="auto", requested_by=requested_by)
    except Exception:  # noqa: BLE001 -- a background send must never raise into the pool
        logger.exception("WhatsApp %s for order %s failed unexpectedly", kind, order_id)
        if kind in ("bill", "auto_bill"):
            _note_bill_failed(org_id, order_id, payment_id)


def _note_bill_failed(org_id: str, order_id: str, delivery_id: str | None) -> None:
    """Best effort: leave a "failed" bill row when the automatic bill crashed, so the order
    screen shows it (and the automatic bill is not tried again for this delivery)."""
    from app.core.database import SessionLocal
    from app.models import SalesOrder, WhatsAppMessage
    try:
        with SessionLocal() as db:
            if not log_available(db):
                return
            exists = db.query(WhatsAppMessage.id).filter(
                WhatsAppMessage.order_id == order_id, WhatsAppMessage.kind == "bill",
                WhatsAppMessage.trigger == "auto", WhatsAppMessage.payment_id == delivery_id).first()
            order = db.get(SalesOrder, order_id)
            if exists is not None or order is None:
                return
            db.add(WhatsAppMessage(
                organization_id=org_id, order_id=order_id, payment_id=delivery_id, customer_id=order.customer_id,
                kind="bill", trigger="auto", template=settings.msg91_wa_bill_template.strip(),
                to_phone=_customer_phone(order.customer), status="failed", error=DOCUMENT_FAILED,
            ))
            db.commit()
    except Exception:  # noqa: BLE001
        logger.warning("Could not record the failed bill for order %s", order_id)


def _sendable_invoices(db: Session, org_id: str, order_id: str) -> list:
    """The order's invoices that can go to the customer: not credit notes, not returned."""
    from app.models import Invoice
    return (db.query(Invoice)
            .filter(Invoice.order_id == order_id, Invoice.organization_id == org_id,
                    Invoice.is_credit_note.is_(False), Invoice.status.notin_(("returned", "void", "cancelled")))
            .order_by(Invoice.created_at, Invoice.id).all())


def _invoices_to_send(db: Session, org_id: str, order_id: str, invoice_id: str | None) -> list[str] | None:
    """Automatic invoice sends: only once something has been delivered (part or full), as the
    order stands after the commit. None = delivered but no invoice to send yet."""
    from app.models import SalesOrder
    order = db.get(SalesOrder, order_id)
    if order is None or order.organization_id != org_id or not _has_deliveries(order):
        return []
    ids = [inv.id for inv in _sendable_invoices(db, org_id, order_id)]
    if invoice_id:
        return [invoice_id] if invoice_id in ids else []
    return ids or None


def _has_deliveries(order) -> bool:  # noqa: ANN001
    if order.fulfilment_status in ("delivered", "partially_delivered"):
        return True
    return any((item.delivered_quantity or 0) > 0 for item in order.items)


def _note_no_invoice(db: Session, org_id: str, order_id: str) -> None:
    """Delivered with no invoice: one "skipped" row (once per order) so the screen can say why."""
    from app.models import SalesOrder, WhatsAppMessage
    exists = db.query(WhatsAppMessage.id).filter(
        WhatsAppMessage.order_id == order_id, WhatsAppMessage.kind == "invoice",
        WhatsAppMessage.trigger == "auto", WhatsAppMessage.payment_id.is_(None)).first()
    if exists is not None:
        return
    order = db.get(SalesOrder, order_id)
    db.add(WhatsAppMessage(
        organization_id=org_id, order_id=order_id, payment_id=None, customer_id=order.customer_id,
        kind="invoice", trigger="auto", template=settings.msg91_wa_invoice_template.strip(),
        to_phone=_customer_phone(order.customer), status="skipped", error=NO_INVOICE,
    ))
    db.commit()


def _note_bill_skipped(db: Session, org_id: str, order_id: str, delivery_id: str, reason: str,
                       requested_by: str | None) -> None:
    """The bill could not be sent at all (WhatsApp off / not on the plan): one "skipped" row
    per delivery, when the message log exists."""
    from app.models import SalesOrder, WhatsAppMessage
    if not log_available(db):
        return
    exists = db.query(WhatsAppMessage.id).filter(
        WhatsAppMessage.order_id == order_id, WhatsAppMessage.kind == "bill",
        WhatsAppMessage.trigger == "auto", WhatsAppMessage.payment_id == delivery_id).first()
    if exists is not None:
        return
    order = db.get(SalesOrder, order_id)
    if order is None or order.organization_id != org_id:
        return
    db.add(WhatsAppMessage(
        organization_id=org_id, order_id=order_id, payment_id=delivery_id, customer_id=order.customer_id,
        kind="bill", trigger="auto", template=settings.msg91_wa_bill_template.strip(),
        to_phone=_customer_phone(order.customer), status="skipped", error=reason, requested_by=requested_by,
    ))
    db.commit()


def latest_invoice(db: Session, org_id: str, order_id: str):  # noqa: ANN201
    found = _sendable_invoices(db, org_id, order_id)
    return found[-1] if found else None


# ------------------------------------------------------------------ sending


def send(db: Session, kind: str, org_id: str, order_id: str, payment_id: str | None = None,
         trigger: str = "manual", requested_by: str | None = None):  # noqa: ANN201
    """Build the PDF and send it. Returns the WhatsAppMessage row (committed).

    kind "receipt": payment_id is the payment. kind "invoice": payment_id is the invoice.
    An automatic send is done at most once per payment / per invoice; a manual send (re-send
    from the order screen) always makes a new attempt."""
    if kind == "bill" and trigger == "auto" and payment_id:
        lock = _bill_lock(payment_id)
        if not lock.acquire(blocking=False):
            # Re-entered from _auto_bill (which holds it) or another worker is on it: wait.
            if getattr(_held, "delivery", None) != payment_id:
                lock.acquire()
            else:
                lock = None
        try:
            prev = getattr(_held, "delivery", None)
            _held.delivery = payment_id
            return _send(db, kind, org_id, order_id, payment_id, trigger, requested_by)
        finally:
            _held.delivery = prev
            if lock is not None:
                lock.release()
    return _send(db, kind, org_id, order_id, payment_id, trigger, requested_by)


_held = threading.local()


def _send(db: Session, kind: str, org_id: str, order_id: str, payment_id: str | None,
          trigger: str, requested_by: str | None):  # noqa: ANN202
    from app.models import CustomerPayment, Delivery, Invoice, SalesOrder, WhatsAppMessage

    if trigger == "auto":
        existing = db.query(WhatsAppMessage).filter(
            WhatsAppMessage.order_id == order_id,
            WhatsAppMessage.kind == kind,
            WhatsAppMessage.trigger == "auto",
            (WhatsAppMessage.payment_id == payment_id) if payment_id else WhatsAppMessage.payment_id.is_(None),
        ).first()
        if existing is not None:
            return existing

    order = db.get(SalesOrder, order_id)
    if order is None or order.organization_id != org_id:
        return None
    payment = invoice = delivery = None
    if kind == "bill":
        delivery = db.get(Delivery, payment_id) if payment_id else None
        if delivery is None and not (trigger == "manual" and payment_id is None):
            return None   # a manual bill may name no delivery (an order never delivered here)
        if delivery is not None and (delivery.sales_order_id != order.id or delivery.organization_id != org_id):
            return None
    elif kind == "receipt":
        payment = db.get(CustomerPayment, payment_id) if payment_id else None
        if payment is None or payment.order_id != order.id:
            return None
    elif kind == "invoice":
        invoice = db.get(Invoice, payment_id) if payment_id else None
        if invoice is None or invoice.order_id != order.id or invoice.organization_id != org_id:
            return None
    else:
        return None

    template = {"invoice": settings.msg91_wa_invoice_template, "receipt": settings.msg91_wa_receipt_template,
                "bill": settings.msg91_wa_bill_template}[kind]
    customer = order.customer
    phone = _customer_phone(customer)
    message = WhatsAppMessage(
        organization_id=org_id, order_id=order.id, payment_id=payment_id,
        customer_id=order.customer_id, kind=kind, trigger=trigger, template=template.strip(),
        to_phone=phone, status="queued", requested_by=requested_by,
    )
    db.add(message)
    db.commit()

    if kind == "bill" and not template.strip():
        return _finish(db, message, "skipped", NO_BILL_TEMPLATE)
    if phone is None:
        return _finish(db, message, "skipped", NO_PHONE)
    if not allowlisted(phone):
        logger.info("WhatsApp %s for order %s skipped: %s is not on the test allowlist",
                    kind, order.id, mask_last4(phone))
        return _finish(db, message, "skipped", NOT_ALLOWLISTED)

    try:
        if kind == "invoice":
            content, values, filename = build_invoice(db, order, invoice)
        elif kind == "bill":
            doc, values, filename = build_bill(db, order, delivery)
            from app.core import whatsapp_pdf
            content = whatsapp_pdf.render(doc)
        else:
            doc, values, filename = build_receipt(db, order, payment)
            from app.core import whatsapp_pdf
            content = whatsapp_pdf.render(doc)
        file_url, link = _store_document(db, org_id, content, filename)
    except Exception as exc:  # noqa: BLE001
        db.rollback()
        logger.warning("WhatsApp %s PDF for order %s failed: %s", kind, order.id, type(exc).__name__)
        return _finish(db, message, "failed", DOCUMENT_FAILED)
    message.document_url = file_url
    message.document_name = filename

    body_vars = {"invoice": settings.msg91_wa_invoice_body_vars, "receipt": settings.msg91_wa_receipt_body_vars,
                 "bill": settings.msg91_wa_bill_body_vars}[kind]
    ok, request_id, error = _post_template(template, phone, link, filename, _body_values(body_vars, values))
    message.provider_request_id = request_id
    if ok:
        message.sent_at = datetime.now(timezone.utc)
        return _finish(db, message, "sent", None)
    return _finish(db, message, "failed", error)


def _finish(db: Session, message, state: str, error: str | None):  # noqa: ANN001, ANN202
    message.status = state
    message.error = error
    db.commit()
    db.refresh(message)
    return message


def _customer_phone(customer) -> str | None:  # noqa: ANN001
    if customer is None:
        return None
    for raw in (customer.phone, getattr(customer, "alternate_mobile_number", None)):
        e164 = normalize_indian_mobile(raw) if raw else None
        if e164:
            return e164
    return None


def _store_document(db: Session, org_id: str, content: bytes, filename: str) -> tuple[str, str]:
    """Save the PDF as a firm file; return (/files/{id}, a link WhatsApp can download)."""
    from app.core import files
    from app.models import StoredFile

    path = files.save_bytes(db, org_id, content, filename, "application/pdf")
    db.commit()
    stored = db.get(StoredFile, files.extract_file_id_from_url(path))
    if stored is not None and stored.storage_key:
        from app.core import r2
        link = r2.presigned_get_url(stored.storage_key, content_type="application/pdf",
                                    content_disposition=files.content_disposition(filename),
                                    expires_in=_LINK_SECONDS)
    else:
        link = f"{settings.public_base_url.strip().rstrip('/')}{path}"
    return path, link


def _body_values(spec: str, values: dict) -> list[str]:
    names = [n.strip() for n in (spec or "").split(",") if n.strip()]
    return [str(values.get(n, "")) or "-" for n in names]


def _post_template(template: str, e164: str, link: str, filename: str, body: list[str]) -> tuple[bool, str | None, str | None]:
    """One MSG91 WhatsApp template send with a document header. (ok, request id, reason)."""
    if not allowlisted(e164):   # last line of defence; _send records the skip first
        logger.info("MSG91 WhatsApp send to %s blocked by the test allowlist", mask_last4(e164))
        return False, None, NOT_ALLOWLISTED
    components = {"header_1": {"type": "document", "value": link, "filename": filename}}
    for i, value in enumerate(body, start=1):
        components[f"body_{i}"] = {"type": "text", "value": value}
    language = {"code": settings.msg91_wa_language.strip() or "en", "policy": "deterministic"}
    tpl = {
        "name": template.strip(),
        "language": language,
        "to_and_components": [{"to": [e164.lstrip("+")], "components": components}],
    }
    if settings.msg91_wa_namespace.strip():
        tpl["namespace"] = settings.msg91_wa_namespace.strip()
    payload = {
        "integrated_number": settings.msg91_whatsapp_number.strip(),
        "content_type": "template",
        "payload": {"messaging_product": "whatsapp", "type": "template", "template": tpl},
    }
    headers = {"authkey": settings.msg91_auth_key.strip(), "accept": "application/json",
               "content-type": "application/json"}
    try:
        response = http_requests.post(SEND_URL, json=payload, headers=headers, timeout=_TIMEOUT_SECONDS)
    except http_requests.RequestException as exc:
        logger.warning("MSG91 WhatsApp send to %s failed: %s", mask(e164), type(exc).__name__)
        return False, None, PROVIDER_DOWN
    try:
        body_json = response.json()
    except ValueError:
        body_json = None
    body_json = body_json if isinstance(body_json, dict) else {}
    request_id = body_json.get("request_id") or body_json.get("requestId")
    if not request_id and isinstance(body_json.get("data"), (str, int)):
        request_id = str(body_json["data"])
    request_id = str(request_id)[:100] if request_id else None
    failed = bool(body_json.get("hasError")) or str(body_json.get("status", "")).lower() in ("fail", "failed", "error") \
        or str(body_json.get("type", "")).lower() == "error"
    if 200 <= response.status_code < 300 and body_json and not failed:
        return True, request_id, None
    category = _category(body_json.get("errors") or body_json.get("message") or body_json.get("data"))
    logger.warning("MSG91 WhatsApp send to %s failed: HTTP %s (%s)", mask(e164), response.status_code, category)
    if category == "number":
        return False, request_id, NOT_ON_WHATSAPP
    if category == "config" or response.status_code in (401, 403):
        return False, request_id, PROVIDER_CONFIG
    return False, request_id, PROVIDER_DOWN


def _category(message: object) -> str:
    """Reduce MSG91's free text to a fixed category; the raw text is never kept or logged."""
    text = str(message or "").lower()
    if "template" in text or "auth" in text or "namespace" in text or "integrated" in text:
        return "config"
    if "number" in text or "mobile" in text or "recipient" in text or "whatsapp user" in text:
        return "number"
    return "other"


# ------------------------------------------------------------------ documents


def _local(db: Session, org_id: str, moment: datetime | None) -> datetime:
    from app.core.business_time import org_timezone
    moment = moment or datetime.now(timezone.utc)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(org_timezone(db, org_id))


def _when(db: Session, org_id: str, moment: datetime | None) -> str:
    return _local(db, org_id, moment).strftime("%d %b %Y, %I:%M %p")


def _mode_label(payment) -> str:  # noqa: ANN001
    if payment.payment_mode == "split" and payment.splits:
        return " + ".join(dict.fromkeys(_PAYMENT_MODES.get(s.payment_mode, s.payment_mode.title())
                                        for s in payment.splits))
    mode = (payment.payment_mode or "cash").lower()
    return _PAYMENT_MODES.get(mode, mode.replace("_", " ").title())


def _amount_text(value: float) -> str:
    """Template body amount, without the rupee sign (the template has its own ₹)."""
    from app.core.whatsapp_pdf import money
    return money(value).replace("₹", "")


def _paid(db: Session, order, upto=None) -> float:  # noqa: ANN001
    """Money received for this order -- up to and including `upto` (a payment) if given."""
    from app.models import CustomerPayment
    q = db.query(func.coalesce(func.sum(CustomerPayment.amount), 0.0)).filter(
        CustomerPayment.order_id == order.id, CustomerPayment.organization_id == order.organization_id,
    )
    if upto is not None:
        q = q.filter((CustomerPayment.created_at < upto.created_at)
                     | ((CustomerPayment.created_at == upto.created_at) & (CustomerPayment.id <= upto.id)))
    return round(float(q.scalar() or 0.0), 2)


def _items(db: Session, order) -> list[dict]:  # noqa: ANN001
    from app.core import files
    from app.models import StoredFile

    out = []
    for index, item in enumerate(order.items):
        image = None
        product = item.product
        if index < _MAX_ITEM_IMAGES and product is not None:
            file_id = files.extract_file_id_from_url(product.display_image)
            stored = db.get(StoredFile, file_id) if file_id else None
            if stored is not None and (stored.size or 0) <= _MAX_IMAGE_BYTES:
                try:
                    image = files.get_bytes(stored)
                except Exception:  # noqa: BLE001 -- no image is fine
                    image = None
        name = item.product_name or (product.name if product else "Item")
        if item.variant is not None and item.variant.name and item.variant.name not in name:
            name = f"{name} ({item.variant.name})"
        qty = item.quantity or 0
        uom = (item.uom or "").strip()
        qty_label = f"Qty: {qty:g}" + (f" {uom}" if uom and uom.lower() not in ("piece", "pcs", "nos", "unit") else "")
        out.append({"name": name, "qty_label": qty_label, "amount": float(item.line_total or 0), "image": image})
    return out


def _totals(order) -> list[tuple[str, str]]:  # noqa: ANN001
    from app.core.whatsapp_pdf import money
    rows = [("Subtotal", money(order.subtotal))]
    if round(float(order.discount or 0), 2) > 0:
        rows.append(("Discount", f"-{money(order.discount)}"))
    rates = {round(float(i.tax_rate), 2) for i in order.items if i.tax_rate}
    label = f"GST ({next(iter(rates)):g}%)" if len(rates) == 1 else "GST"
    rows.append((label, money(order.tax)))
    return rows


def _summary(total: float, paid: float) -> tuple[dict, float, bool]:
    from app.core.whatsapp_pdf import money
    balance = round(max(total - paid, 0.0), 2)
    settled = balance <= 0.009
    label = "FULLY PAID" if settled else (PAYMENT_INCOMPLETE if paid > 0 else "UNPAID")
    rows = [("Order Total", money(total), False), ("Paid so far", money(paid), False),
            ("Balance Due", money(balance), True)]
    return {"label": label, "settled": settled, "rows": rows}, balance, settled


def _common(db: Session, order) -> dict:  # noqa: ANN001
    from app.models import Organization
    org = db.get(Organization, order.organization_id)
    customer = order.customer
    return {
        "store_name": (org.name if org else "") or "",
        "customer_name": (customer.name if customer else "") or "Customer",
        "order_number": order.order_number,
        "order_date": _local(db, order.organization_id, order.order_date or order.created_at).strftime("%d %b %Y"),
        "order_total": _amount_text(order.total),
    }


def build_invoice(db: Session, order, invoice) -> tuple[bytes, dict, str]:  # noqa: ANN001
    """(PDF bytes, template values, file name) for one of the order's invoices -- the same
    PDF as GET /invoices/{id}/pdf (detailed, the firm's own invoice settings)."""
    from app.models import Organization
    from app.routers.invoices import invoice_pdf_bytes

    org = db.get(Organization, order.organization_id)
    content = invoice_pdf_bytes(db, org, invoice)
    values = _common(db, order)
    # Paid and balance as the bill shows them (bill_figures): approved money on the order's
    # invoices, a Collect Payment collection (no order_id) included, plus order advances.
    total, balance = bill_figures(db, order)
    values.update(
        invoice_number=invoice.invoice_number,
        invoice_date=_local(db, order.organization_id, invoice.invoice_date).strftime("%d %b %Y"),
        invoice_amount=_amount_text(invoice.total),
        amount=_amount_text(invoice.total),
        paid_amount=_amount_text(round(max(total - balance, 0.0), 2)),
        balance_due=_amount_text(balance),
        delivery_date=_local(db, order.organization_id, None).strftime("%d %b %Y"),
    )
    safe = "".join(ch if ch.isalnum() or ch in "-_" else "-" for ch in invoice.invoice_number)
    return content, values, f"Invoice-{safe}.pdf"


FIRM_NAME_MAX = 80


def _firm_name(db: Session, org_id: str) -> str | None:
    """The firm's name for the top of the bill / receipt, so the customer sees who sent it
    (client points 1229, part 2). Control characters are dropped, runs of spaces collapsed and
    a very long name is cut at FIRM_NAME_MAX characters; the PDF engine escapes the text
    itself. None (the line is left out) when the firm has no name or only blanks."""
    import unicodedata
    from app.models import Organization
    org = db.get(Organization, org_id)
    raw = str(getattr(org, "name", None) or "")
    text = "".join(" " if unicodedata.category(ch).startswith(("C", "Z")) else ch for ch in raw)
    text = " ".join(text.split())
    if not text:
        return None
    if len(text) > FIRM_NAME_MAX:
        text = text[:FIRM_NAME_MAX - 3].rstrip() + "..."
    return text


def _receipt_banner(db: Session, org_id: str) -> bytes | None:
    """The company's own Receipt Banner (Company Branding), fitted to the receipt's fixed banner
    size. None when the company has not set one -- the receipt is then drawn without a banner;
    no default banner is ever used."""
    from app.core.whatsapp_pdf import fit_banner
    from app.models import Organization
    from app.routers.invoices import _resolve_file_reference
    org = db.get(Organization, org_id)
    ref = org.receipt_banner_url if org is not None else None
    if not ref:
        return None
    return fit_banner(_resolve_file_reference(db, org_id, ref))


def build_receipt(db: Session, order, payment) -> tuple[dict, dict, str]:  # noqa: ANN001
    """(PDF doc, template values, file name) for one payment, with the balance after it."""
    total = round(float(order.total or 0), 2)
    paid = _paid(db, order, upto=payment)
    summary, balance, _ = _summary(total, paid)
    values = _common(db, order)
    values.update(amount=_amount_text(payment.amount), paid_amount=_amount_text(paid),
                  balance_due=_amount_text(balance), receipt_number=payment.receipt_number or "",
                  payment_date=_local(db, order.organization_id, payment.received_on).strftime("%d %b %Y"))
    doc = {
        "title": "Receipt",
        "store_name": _firm_name(db, order.organization_id),
        "icon": "tick" if summary["settled"] else "pending",   # no green tick while money is still due
        "headline": "Payment Received!",
        "headline_amount": float(payment.amount or 0),
        "headline_caption": "Amount Paid",
        "info_rows": [
            ("doc", "Order ID", order.order_number),
            ("calendar", "Date & Time", _when(db, order.organization_id, payment.received_on)),
            ("wallet", "Payment Method", _mode_label(payment)),
        ],
        "items": _items(db, order),
        "totals": _totals(order),
        "total": total,
        "payment_summary": summary,
        "keep_note": "Please keep this receipt for your records.",
        "banner": _receipt_banner(db, order.organization_id),
    }
    suffix = f"-{payment.receipt_number}" if payment.receipt_number else ""
    tag = "" if summary["settled"] else "-Payment-Incomplete"
    return doc, values, _safe_name(f"Receipt-{order.order_number}{suffix}{tag}.pdf")


def _safe_name(name: str) -> str:
    from app.core.files import document_filename
    return document_filename(name)


def bill_paid(db: Session, order) -> float:  # noqa: ANN001
    """Approved money on this order, as the bill shows it ("Paid so far"):
    - everything allocated to the order's payable invoices (invoice.amount_paid, which every
      approved payment moves, whatever its kind: a payment linked to the order, a delivery
      collection, or a Collect Payment collection, which is a customer payment with no order_id
      that approval allocates to the customer's invoices, oldest first), plus
    - payments linked to the order that sit on no invoice (an advance on an order not yet
      invoiced: order_id set, no invoice_id, no allocation row).
    The same paid figure Order Detail shows (order_totals over the invoices), plus advances."""
    from app.models import CustomerPayment, CustomerPaymentAllocation
    from app.services import payment_service
    invoices = payment_service.order_invoices(db, order.organization_id, order.id)
    on_invoices = sum(float(i.amount_paid or 0.0) for i in invoices)
    allocated = db.query(CustomerPaymentAllocation.id).filter(
        CustomerPaymentAllocation.customer_payment_id == CustomerPayment.id).exists()
    advances = db.query(func.coalesce(func.sum(CustomerPayment.amount), 0.0)).filter(
        CustomerPayment.organization_id == order.organization_id,
        CustomerPayment.order_id == order.id,
        CustomerPayment.invoice_id.is_(None),
        ~allocated,
    ).scalar() or 0.0
    return round(on_invoices + float(advances), 2)


def bill_figures(db: Session, order) -> tuple[float, float]:  # noqa: ANN001
    """(order total, balance due) as the bill shows them: the total less the approved money
    (bill_paid), and never more than the order screen shows as owed (the customer's unattached
    credit / credit notes taken off oldest first, credit_display_service.shown_order_due).
    Money waiting for approval is never taken off."""
    from app.services import credit_display_service
    total = round(float(order.total or 0), 2)
    balance = round(max(total - bill_paid(db, order), 0.0), 2)
    return total, round(min(balance, credit_display_service.shown_order_due(db, order)), 2)


def pending_covers_balance(db: Session, order) -> tuple[bool, float, float]:  # noqa: ANN001
    """(pending covers the balance, pending amount, balance due) -- the COLLECTION_PENDING_APPROVAL
    check shared by the manual Send Bill and the automatic bill."""
    balance = bill_figures(db, order)[1]
    pending = pending_collections(db, order)
    return (balance > 0.009 and pending > 0.009 and pending + 0.009 >= balance), pending, balance


def _bill_rows(total: float, balance: float) -> list[tuple[str, str, bool]]:
    """Total, then "Paid so far" only when something was paid (a part payment), then the
    balance due (client points 1229, item 2)."""
    from app.core.whatsapp_pdf import money
    paid = round(max(total - balance, 0.0), 2)
    rows = [("Total Amount", money(total), False)]
    if paid > 0.009:
        rows.append(("Paid so far", money(paid), False))
    rows.append(("Balance Due", money(balance), True))
    return rows


def bill_number(db: Session, order) -> str:  # noqa: ANN001
    """The number the bill carries: the order's latest invoice number, else the order number."""
    latest = latest_invoice(db, order.organization_id, order.id)
    return (latest.invoice_number if latest is not None else None) or order.order_number


def build_bill(db: Session, order, delivery) -> tuple[dict, dict, str]:  # noqa: ANN001
    """(PDF doc, template values, file name) for the "payment not completed" BILL: the receipt's
    design, titled BILL, with the total and the balance due and no paid amount."""
    from app.core.whatsapp_pdf import money
    total, balance = bill_figures(db, order)
    number = bill_number(db, order)
    values = _common(db, order)
    moment = delivery.confirmed_at if delivery is not None else None
    values.update(bill_number=number, balance_due=_amount_text(balance), amount=_amount_text(balance),
                  delivery_date=_local(db, order.organization_id, moment).strftime("%d %b %Y"))
    doc = {
        "title": "BILL",
        "store_name": _firm_name(db, order.organization_id),
        "headline": PAYMENT_NOT_COMPLETED,
        "headline_amount": balance,
        "headline_caption": "Balance Due",
        "headline_tone": "amber",
        "info_rows": [
            ("doc", "Order ID", order.order_number),
            ("calendar", "Date & Time", _when(db, order.organization_id, moment)),
            ("wallet", "Bill No.", number),
        ],
        "items": _items(db, order),
        "totals": _totals(order),
        "total": total,
        "icon": "pending",                    # money is due: never the green tick
        "payment_summary": {"label": PAYMENT_NOT_COMPLETED, "settled": False, "rows": _bill_rows(total, balance)},
        "keep_note": "Please clear the pending amount at the earliest.",
        "banner": _receipt_banner(db, order.organization_id),
    }
    return doc, values, _safe_name(f"Bill-{number}-Payment-Not-Completed.pdf")


def require_available(db: Session, org_id: str) -> None:
    """For the manual (re)send endpoints: 403 for the plan, 503 when not set up."""
    if not settings.whatsapp_configured or not log_available(db):
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="WhatsApp sending is not set up")
    from app.services import entitlement_service
    entitlement_service.check_entitlement(db, org_id, FEATURE_KEY)


__all__ = [
    "BODY_VALUES", "bill_figures", "bill_number", "build_bill", "build_invoice", "build_receipt",
    "auto_bill_skip_reason", "bill_paid", "latest_invoice", "log_available", "order_delivered", "pending_collections", "pending_covers_balance", "queue_auto_bill", "queue_bill", "queue_invoice", "queue_receipt", "require_available", "send", "unavailable_reason",
]
