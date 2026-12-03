"""Customer WhatsApp messages through MSG91: the order Bill and each payment Receipt, as PDF.

When they go out (automatically):
- Bill: once, when an order becomes "placed" (order_service.confirm_order / approval), if
  something has already been paid -- the approved template confirms a payment ("your payment
  of ₹{{2}} ... has been received"). The bill PDF shows paid so far and the balance, and that
  first payment gets no separate receipt. An unpaid order's bill is "skipped" (its first
  payment's receipt goes out instead); the bill PDF is still available to download.
- Receipt: for every payment recorded against an order (payment_service.record -- every
  route that takes a payment goes through it). A partial payment gets a "Partially Paid"
  receipt; the payment that settles the order gets a "Fully Paid" one.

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
# The approved bill template says "your payment of ₹{{2}} ... has been received", so a bill
# only goes out once something has been paid; the first payment's receipt covers the rest.
BILL_UNPAID = "Nothing paid yet: the bill message confirms a payment, so the receipt will be sent when the customer pays"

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


def queue_bill(db: Session, order, requested_by: str | None = None) -> None:  # noqa: ANN001
    """Send this order's bill once the current transaction commits."""
    if not settings.whatsapp_enabled or order is None:
        return
    _queue(db).append(("bill", order.organization_id, order.id, None, requested_by))


def queue_receipt(db: Session, payment) -> None:  # noqa: ANN001
    """Send a receipt for this payment once the current transaction commits (order payments only)."""
    if not settings.whatsapp_enabled or payment is None or not payment.order_id:
        return
    _queue(db).append(("receipt", payment.organization_id, payment.order_id, payment.id,
                       payment.collected_by_user_id))


@event.listens_for(Session, "after_commit")
def _dispatch_after_commit(session: Session) -> None:
    if session.in_nested_transaction():
        return
    jobs = session.info.pop(_QUEUE_KEY, None)
    if not jobs:
        return
    # An order whose bill goes out in this same commit: its bill already shows the payment.
    billed = {order_id for kind, _, order_id, _, _ in jobs if kind == "bill"}
    seen: set = set()
    for kind, org_id, order_id, payment_id, requested_by in jobs:
        if kind == "receipt" and order_id in billed:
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
            if unavailable_reason(db, org_id):
                return
            send(db, kind, org_id, order_id, payment_id, trigger="auto", requested_by=requested_by)
    except Exception:  # noqa: BLE001 -- a background send must never raise into the pool
        logger.exception("WhatsApp %s for order %s failed unexpectedly", kind, order_id)


# ------------------------------------------------------------------ sending


def send(db: Session, kind: str, org_id: str, order_id: str, payment_id: str | None = None,
         trigger: str = "manual", requested_by: str | None = None):  # noqa: ANN201
    """Build the PDF and send it. Returns the WhatsAppMessage row (committed).

    An automatic send is done at most once per bill / per payment; a manual send (re-send
    from the order screen) always makes a new attempt."""
    from app.models import CustomerPayment, SalesOrder, WhatsAppMessage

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
    payment = db.get(CustomerPayment, payment_id) if payment_id else None
    if kind == "receipt" and (payment is None or payment.order_id != order.id):
        return None

    template = settings.msg91_wa_bill_template if kind == "bill" else settings.msg91_wa_receipt_template
    customer = order.customer
    phone = _customer_phone(customer)
    message = WhatsAppMessage(
        organization_id=org_id, order_id=order.id, payment_id=payment_id,
        customer_id=order.customer_id, kind=kind, trigger=trigger, template=template.strip(),
        to_phone=phone, status="queued", requested_by=requested_by,
    )
    db.add(message)
    db.commit()

    if phone is None:
        return _finish(db, message, "skipped", NO_PHONE)
    if kind == "bill" and _paid(db, order) <= 0:
        return _finish(db, message, "skipped", BILL_UNPAID)

    try:
        doc, values, filename = (build_bill(db, order) if kind == "bill" else build_receipt(db, order, payment))
        from app.core import whatsapp_pdf
        content = whatsapp_pdf.render(doc)
        file_url, link = _store_document(db, org_id, content, filename)
    except Exception as exc:  # noqa: BLE001
        db.rollback()
        logger.warning("WhatsApp %s PDF for order %s failed: %s", kind, order.id, type(exc).__name__)
        return _finish(db, message, "failed", DOCUMENT_FAILED)
    message.document_url = file_url
    message.document_name = filename

    body_vars = settings.msg91_wa_bill_body_vars if kind == "bill" else settings.msg91_wa_receipt_body_vars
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
    label = "FULLY PAID" if settled else ("PARTIALLY PAID" if paid > 0 else "UNPAID")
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


def build_bill(db: Session, order) -> tuple[dict, dict, str]:  # noqa: ANN001
    """(PDF doc, template values, file name) for the order's bill, as of now."""
    from app.models import CustomerPayment
    total = round(float(order.total or 0), 2)
    paid = _paid(db, order)
    summary, balance, settled = _summary(total, paid)
    payments = (db.query(CustomerPayment).filter(CustomerPayment.order_id == order.id)
                .order_by(CustomerPayment.created_at).all())
    method = " + ".join(dict.fromkeys(_mode_label(p) for p in payments)) if payments else "Not paid yet"
    values = _common(db, order)
    values.update(amount=_amount_text(total), paid_amount=_amount_text(paid), balance_due=_amount_text(balance),
                  payment_date=values["order_date"])
    doc = {
        "title": "Bill",
        "store_name": values["store_name"],
        "headline": "Payment Received!" if settled else "Order Confirmed!",
        "headline_amount": paid if settled else total,
        "headline_caption": "Amount Paid" if settled else "Bill Amount",
        "info_rows": [
            ("doc", "Bill / Order No", order.order_number),
            ("person", "Customer", values["customer_name"]),
            ("calendar", "Date & Time", _when(db, order.organization_id, order.order_date or order.created_at)),
            ("wallet", "Payment Method", method),
        ],
        "items": _items(db, order),
        "totals": _totals(order),
        "total": total,
        "payment_summary": summary,
        "keep_note": "Please keep this bill for your records.",
        "generated_note": f"Bill for order {order.order_number} from {values['store_name']} · generated by BEAS Suite",
    }
    return doc, values, f"Bill-{order.order_number}.pdf"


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
        "store_name": None,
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
        "generated_note": (f"Receipt {payment.receipt_number or ''} from {values['store_name']}"
                           " · generated by BEAS Suite").replace("  ", " "),
    }
    suffix = f"-{payment.receipt_number}" if payment.receipt_number else ""
    return doc, values, f"Receipt-{order.order_number}{suffix}.pdf"


def require_available(db: Session, org_id: str) -> None:
    """For the manual (re)send endpoints: 403 for the plan, 503 when not set up."""
    if not settings.whatsapp_configured or not log_available(db):
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="WhatsApp sending is not set up")
    from app.services import entitlement_service
    entitlement_service.check_entitlement(db, org_id, FEATURE_KEY)


__all__ = [
    "BODY_VALUES", "build_bill", "build_receipt", "log_available",
    "queue_bill", "queue_receipt", "require_available", "send", "unavailable_reason",
]
