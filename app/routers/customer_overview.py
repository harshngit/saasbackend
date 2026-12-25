"""GET /customers/{customer_id}/overview: everything the mobile Customer Details screen shows,
in one read-only response (spec: BACKEND_CUSTOMER_OVERVIEW.md).

Access is "may this user see this customer?" only -- no module permission
(sales_orders.view, payments.view, payment-receipts view or visits view are NOT needed):
  - the organisation first: another organisation's customer is 404;
  - the same rule as GET /customers/{id} (customers._owned_customer): a delivery partner
    sees the firm's customers, a Sales Officer ("own") the customers assigned to them, a
    "team" role its team's customers, "all" / Admin every customer;
  - plus, for a delivery partner, any customer with a delivery assigned to them.
A customer the user may not see is 404 with the same body as one that does not exist.

Once visible, every order, collection and visit of the customer is listed, whoever made
it. Lists are newest first and complete (no paging). Photos and documents come as R2
presigned URLs (1 hour) that open without an Authorization header; null when the file is
not in R2. It grants nothing else: no create / edit / delete, no firm-wide list.
"""
from datetime import date, datetime

from fastapi import APIRouter, Depends, HTTPException, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy import func
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.database import get_db
from app.core.deps import get_current_user, require_entitlement
from app.models import Customer, Delivery, SalesOrder, StoredFile, User, Visit
from app.routers import customers as customers_router
from app.schemas.customer import CustomerOut, CustomerPaymentOut
from app.services import customer_payment_lists, delivery_service, ledger_service, lookup_service


SIGNED_URL_SECONDS = 3600
_ALL = 1_000_000   # "every row" for the paged payment-list services
_NOT_FOUND = HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Customer not found")
_optional_bearer = HTTPBearer(auto_error=False)


def _signed_in_user(credentials: HTTPAuthorizationCredentials | None = Depends(_optional_bearer),
                    db: Session = Depends(get_db)) -> User:
    """get_current_user, but a missing token is 401 (as the spec asks) instead of the
    shared bearer scheme's 403. Only this endpoint uses it; no other endpoint changes."""
    if credentials is None:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Not authenticated",
                            headers={"WWW-Authenticate": "Bearer"})
    return get_current_user(credentials=credentials, db=db)


router = APIRouter(
    prefix="/customers",
    tags=["customers"],
    dependencies=[Depends(_signed_in_user), Depends(require_entitlement("crm.customers"))],
)


# ------------------------------------------------------------------ access


def visible_customer(db: Session, user: User, customer_id: str) -> Customer:
    """The customer if this user may see it, else 404 (same body either way)."""
    try:
        return customers_router._owned_customer(db, customer_id, user)
    except HTTPException as exc:
        if exc.status_code != status.HTTP_404_NOT_FOUND:
            raise
    # Out of the role's scope: a delivery partner still sees a customer it delivers to.
    if not delivery_service.is_delivery_partner(db, user):
        raise _NOT_FOUND
    record = lookup_service.by_id_or_code(db, Customer, customer_id, customers_router._org_id(user),
                                          Customer.customer_id)
    if record is None:
        raise _NOT_FOUND
    assigned = (db.query(Delivery.id)
                .join(SalesOrder, SalesOrder.id == Delivery.sales_order_id)
                .filter(Delivery.organization_id == record.organization_id,
                        Delivery.delivery_partner_id == user.id,
                        SalesOrder.customer_id == record.id)
                .first())
    if assigned is None:
        raise _NOT_FOUND
    return record


def apply_role_visibility(user: User, overview: dict) -> dict:
    """The one place to hide parts of the overview from a role (e.g. PAN, credit limit,
    documents or the statement for delivery partners). Open business question: today
    every role that may see the customer gets everything, so this changes nothing."""
    return overview


# ------------------------------------------------------------------ files


def signed_file_url(db: Session, org_id: str, ref: str | None, filename: str | None = None) -> str | None:
    """A presigned R2 GET URL (1 hour) for a stored file of this firm, or None when the
    file is unknown, of another firm, or not in R2 (the bucket itself stays private)."""
    if not ref:
        return None
    from app.core import files, r2
    file_id = files.extract_file_id_from_url(ref) or ref
    stored = db.get(StoredFile, file_id)
    if stored is None or stored.organization_id != org_id or not stored.storage_key or not settings.r2_configured:
        return None
    return r2.presigned_get_url(
        stored.storage_key, content_type=stored.content_type,
        content_disposition=files.content_disposition(filename or stored.filename, "inline"),
        expires_in=SIGNED_URL_SECONDS,
    )


# ------------------------------------------------------------------ sections


def _iso_date(value) -> str | None:  # noqa: ANN001
    if value is None:
        return None
    return value.date().isoformat() if isinstance(value, datetime) else value.isoformat() if isinstance(value, date) else str(value)


def _customer_section(db: Session, customer: Customer, last_order, last_visit) -> dict:  # noqa: ANN001
    row = CustomerOut.model_validate(customer)
    officer = customer.assigned_sales_officer
    tags = customer.customer_tags
    return {
        "id": customer.id,
        "customer_id": customer.customer_id,
        "name": customer.name,
        "business_name": customer.business_name,
        "profile_photo_url": signed_file_url(db, customer.organization_id, customer.profile_image_id),
        "is_active": bool(customer.is_active),
        "category": customer.category,
        "industry": customer.industry,

        "contact_person": customer.primary_contact_person,
        "designation": customer.designation,
        "phone": customer.phone,
        "alternate_mobile_number": customer.alternate_mobile_number,
        "email": customer.email,
        "website": customer.website,
        "communication_preference": customer.preferred_communication,

        "billing_address": customer.billing_address,
        "delivery_address": customer.delivery_address,
        "city": customer.city,
        "state": customer.state,
        "country": customer.country,
        "pin_code": customer.pin_zip_code,
        "map_latitude": float(customer.maps_latitude) if customer.maps_latitude is not None else None,
        "map_longitude": float(customer.maps_longitude) if customer.maps_longitude is not None else None,

        "gst_number": customer.gst_number,
        "pan_number": customer.pan_business_registration_no,
        "tax_category": customer.tax_category,
        "tax_exempt": bool(customer.tax_exempt),
        "currency": customer.currency,

        "assigned_sales_officer_id": customer.assigned_sales_officer_id,
        "assigned_sales_officer_name": officer.name if officer is not None else None,
        "lead_source": customer.lead_source,
        "territory": customer.territory,
        "customer_priority": customer.customer_priority,
        "customer_tags": list(tags) if isinstance(tags, (list, tuple)) else ([tags] if tags else []),
        "customer_since": _iso_date(customer.customer_since),
        "payment_method": customer.preferred_payment_method,
        "notes": customer.notes,

        "credit_limit": float(customer.credit_limit or 0),
        "opening_balance": float(customer.opening_balance or 0),
        "total_billed": float(customer.total_billed or 0),
        "total_received": float(customer.total_received or 0),
        "outstanding": float(customer.outstanding_balance or 0),
        "collection_status": row.collection_status,
        "collectable_amount": float(row.collectable_amount or 0),

        "last_order_date": _iso_date(last_order),
        "last_visit_date": _iso_date(last_visit),
        "created_at": customer.created_at,
        "updated_at": customer.updated_at,
    }


def _orders(db: Session, customer: Customer) -> list[dict]:
    from app.routers.sales_orders import _order_context, _order_out
    orders = (db.query(SalesOrder)
              .filter(SalesOrder.organization_id == customer.organization_id, SalesOrder.customer_id == customer.id)
              .order_by(func.coalesce(SalesOrder.order_date, SalesOrder.created_at).desc(), SalesOrder.id.desc())
              .all())
    if not orders:
        return []
    ctx = _order_context(db, orders)
    out = []
    for order in orders:
        o = _order_out(db, order, ctx=ctx)
        out.append({
            "id": o.id,
            "order_number": o.order_number,
            "order_date": o.order_date or o.created_at,
            "status": o.status,
            "fulfillment_status": o.fulfilment_status,
            "total": float(o.total or 0),
            "paid_amount": float(o.paid_amount or 0),
            "balance": float(o.remaining_amount or 0),
            "payment_status": o.payment_status,
            "fulfilment_method": o.fulfilment_method,
            "delivery_id": o.delivery_id,
            "delivery_number": o.delivery_number,
            "delivery_partner_id": o.assigned_delivery_partner_id,
        })
    return out


def _payments(db: Session, customer: Customer) -> list[dict]:
    rows = [CustomerPaymentOut.model_validate(r) for r in customers_router.customer_payment_rows(db, customer, customer.id)]
    return [{
        "id": r.id,
        "reference_number": r.receipt_number,
        "payment_date": r.received_on,
        "amount": float(r.amount or 0),
        "payment_method": r.payment_mode,
        "status": r.status,
        "payment_proof_url": r.payment_proof_url,
    } for r in rows]


def _visits(db: Session, customer: Customer) -> dict:
    visits = (db.query(Visit)
              .filter(Visit.organization_id == customer.organization_id, Visit.customer_id == customer.id)
              .order_by(Visit.visit_date.desc(), Visit.created_at.desc(), Visit.id.desc())
              .all())
    completed = sum(1 for v in visits if v.status == "completed")
    pending = sum(1 for v in visits if v.status not in ("completed", "cancelled"))
    return {
        "summary": {"total": len(visits), "completed": completed, "pending": pending},
        "items": [{
            "id": v.id,
            "visit_date": v.visit_date,
            "purpose": v.purpose,
            "outcome": v.outcome,
            "status": v.status,
            "notes": v.notes,
            "check_in_time": v.checked_in_at,
            "check_out_time": v.checked_out_at,
            "visited_by_name": v.user.name if v.user is not None else None,
        } for v in visits],
    }


def _documents(db: Session, customer: Customer) -> list[dict]:
    docs = sorted(customer.documents or [], key=lambda d: d.uploaded_at, reverse=True)
    return [{
        "file_id": d.file_id,
        "name": d.name,
        "document_type": d.document_type,
        "mime_type": d.content_type,
        "url": signed_file_url(db, customer.organization_id, d.file_id or d.url, d.name),
    } for d in docs]


# ------------------------------------------------------------------ endpoint


@router.get("/{customer_id}/overview")
def customer_overview(customer_id: str, user: User = Depends(_signed_in_user),
                      db: Session = Depends(get_db)) -> dict:
    """The Customer Details screen in one call. 401 without a valid token; 404 for a
    customer that does not exist or that you may not see."""
    customer = visible_customer(db, user, customer_id)
    orders = _orders(db, customer)
    visits = _visits(db, customer)
    last_order = max((o["order_date"] for o in orders if o["order_date"]), default=None)
    last_visit = max((v["visit_date"] for v in visits["items"] if v["visit_date"]), default=None)

    ledger = ledger_service.build(db, customer)
    summary = ledger.summary
    pending = customer_payment_lists.pending(db, customer, page=1, page_size=_ALL)
    collected = customer_payment_lists.collected(db, customer, page=1, page_size=_ALL)

    overview = {
        "customer": _customer_section(db, customer, last_order, last_visit),
        "summary": {
            "total_orders": len(orders),
            "total_billed": float(summary.total_billed),
            "total_received": float(summary.total_received),
            "opening_balance": float(summary.opening_balance),
            "outstanding": float(summary.outstanding),
            "overdue_amount": float(summary.overdue_amount),
            "credit_limit": float(summary.credit_limit),
            "available_credit": float(summary.available_credit),
        },
        "ageing": ledger.ageing.model_dump(by_alias=True),
        "transactions": [{
            "type": t.type, "reference_id": t.reference_id, "reference_number": t.reference_number,
            "date": t.date, "description": t.description, "debit": float(t.debit), "credit": float(t.credit),
            "balance": float(t.balance), "due_date": t.due_date, "status": t.status,
        } for t in reversed(ledger.transactions)],
        "orders": orders,
        "payments": _payments(db, customer),
        "pending_payments": {"summary": pending.summary.model_dump(mode="json"),
                             "items": [i.model_dump(mode="json") for i in pending.items]},
        "collected_payments": {"summary": collected.summary.model_dump(mode="json"),
                               "items": [i.model_dump(mode="json") for i in collected.items]},
        "visits": visits,
        "documents": _documents(db, customer),
    }
    return apply_role_visibility(user, overview)
