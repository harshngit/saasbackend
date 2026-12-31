"""Collect Payment (client points 1229, item 6): a Delivery Partner collects money from a
customer OUTSIDE his own list -- a customer of the firm who owes money -- without seeing
anything else about that customer.

GET  /collect-payment/customers?q=...                 search the firm's customers with money due
POST /collect-payment/customers/{customer_id}/collections
                                                     record a collection (waits for approval)
GET  /collect-payment/collections                     the caller's own collections made here

Permission: module "collect_payment" (view: search + own list; create: record). Admins /
owners and Admin Access roles pass as for every module. The partner's own customer list
(GET /customers, data scope "own") is unchanged: this search is separate and returns only
id, name, phone, area and pending_amount.

pending_amount is what can still be collected: the customer's outstanding balance less the
collections already waiting for approval (Customer.collectable_amount). A collection made
here is the existing general field collection (POST /deliveries/collections/customer): it is
saved as "recorded" (waiting for approval), split over THAT customer's oldest open invoices,
and counts only after an Admin / Accountant approves it (POST
/deliveries/collections/{id}/reconcile -- the receipt goes out then, as today). A Delivery
Partner has no collections approve right, so he cannot approve it.
"""
from __future__ import annotations

import re
from datetime import datetime

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel, Field
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.core.deps import require_permission, require_unlocked_org
from app.models import ActivityLog, Customer, DeliveryCollection, User
from app.schemas.delivery import CustomerCollectionCreate, DeliveryCollectionOut
from app.services import activity_service

router = APIRouter(prefix="/collect-payment", tags=["collect-payment"])

_view = require_permission("collect_payment", "view")
_create = require_permission("collect_payment", "create")

SEARCH_MIN = 3
SEARCH_MAX_RESULTS = 20
AUDIT_TYPE = "collect_payment"
AUDIT_ACTION = "collect_payment"


class CollectCustomerOut(BaseModel):
    """Only these five fields: no orders, addresses, emails, history or GST."""
    id: str
    name: str
    phone: str | None = None
    area: str | None = None
    pending_amount: float


class CollectPaymentCreate(BaseModel):
    amount: float = Field(gt=0, description="More than 0 and not more than the customer's pending_amount")
    payment_mode: str | None = Field(default="cash", description="cash | upi | cheque | bank_transfer | card")
    reference: str | None = Field(default=None, max_length=150)
    notes: str | None = Field(default=None, max_length=1000)
    payment_date: datetime | str | None = Field(default=None, description="Business day of the payment (default today)")
    payment_proof_url: str | None = Field(default=None, description="Proof photo URL or file_id (POST /files/upload)")


def _org_id(user: User) -> str:
    if not user.organization_id:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="User has no organization")
    return user.organization_id


def _pending_sum(org_id: str):  # noqa: ANN202
    """Per customer: collections still waiting for approval (as a correlated scalar)."""
    return (select(func.coalesce(func.sum(DeliveryCollection.amount), 0.0))
            .where(DeliveryCollection.organization_id == org_id,
                   DeliveryCollection.customer_id == Customer.id,
                   DeliveryCollection.reconciliation_status == "recorded")
            .correlate(Customer).scalar_subquery())


def _mask_search(q: str) -> str:
    """What the audit log keeps of the search text: never a phone number in plain."""
    digits = re.sub(r"\D", "", q)
    if len(digits) >= 4:
        return f"by phone (****{digits[-4:]})"
    if digits:
        return "by phone (partial)"
    return f"by name ({len(q)} characters)"


@router.get("/customers", response_model=list[CollectCustomerOut])
def search_customers(
    q: str = Query(..., min_length=SEARCH_MIN, max_length=100,
                   description="At least 3 characters: part of the name, or of the phone number"),
    user: User = Depends(_view),
    db: Session = Depends(get_db),
) -> list[CollectCustomerOut]:
    """The firm's active customers who still owe money (pending_amount above 0), matched by
    name or phone; at most 20, sorted by name."""
    org_id = _org_id(user)
    text = q.strip()
    if len(text) < SEARCH_MIN:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail={
            "code": "SEARCH_TOO_SHORT", "message": "Type at least 3 characters to search."})
    like = f"%{text.lower()}%"
    conditions = [func.lower(Customer.name).like(like), func.lower(Customer.business_name).like(like)]
    digits = re.sub(r"\D", "", text)
    if len(digits) >= SEARCH_MIN:
        conditions.append(Customer.phone.like(f"%{digits}%"))
        conditions.append(Customer.alternate_mobile_number.like(f"%{digits}%"))
    pending = _pending_sum(org_id)
    collectable = func.coalesce(Customer.outstanding_balance, 0.0) - pending
    rows = (db.query(Customer.id, Customer.name, Customer.phone, Customer.city, collectable.label("left"))
            .filter(Customer.organization_id == org_id, Customer.is_active.is_(True),
                    or_(*conditions), collectable > 0.009)
            .order_by(func.lower(Customer.name).asc(), Customer.id.asc())
            .limit(SEARCH_MAX_RESULTS)
            .all())
    out = [CollectCustomerOut(id=r.id, name=r.name, phone=r.phone, area=r.city,
                              pending_amount=round(float(r.left or 0.0), 2)) for r in rows]
    activity_service.record(db, org_id, user, AUDIT_TYPE, "Collect Payment: customer search",
                            f"Searched {_mask_search(text)}; {len(out)} result(s)", action="search")
    db.commit()
    return out


@router.post("/customers/{customer_id}/collections", response_model=DeliveryCollectionOut,
             status_code=status.HTTP_201_CREATED)
def record_collection(
    customer_id: str,
    payload: CollectPaymentCreate,
    user: User = Depends(_create),
    _unlocked: User = Depends(require_unlocked_org),
    db: Session = Depends(get_db),
) -> DeliveryCollection:
    """Record money collected from this customer. Saved as waiting for approval; it counts
    only once an Admin / Accountant approves it. 422 AMOUNT_OVER_PENDING when the amount is
    more than what can still be collected (re-checked with the customer row locked, so two
    collections at the same moment cannot pass it together)."""
    org_id = _org_id(user)
    customer = (db.query(Customer)
                .filter(Customer.id == customer_id, Customer.organization_id == org_id)
                .with_for_update(of=Customer).populate_existing().first())
    if customer is None or not customer.is_active:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Customer not found in your organization")
    waiting = round(float(
        db.query(func.coalesce(func.sum(DeliveryCollection.amount), 0.0))
        .filter(DeliveryCollection.organization_id == org_id, DeliveryCollection.customer_id == customer.id,
                DeliveryCollection.reconciliation_status == "recorded")
        .scalar() or 0.0), 2)
    pending = round(max(float(customer.outstanding_balance or 0.0) - waiting, 0.0), 2)
    if round(payload.amount, 2) > pending + 0.009:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail={
            "code": "AMOUNT_OVER_PENDING",
            "message": (f"The amount ({payload.amount:.2f}) is more than this customer's pending amount "
                        f"({pending:.2f})."),
            "amount": round(payload.amount, 2),
            "pending_amount": pending})

    # The existing general field collection does the rest (oldest open invoices of THIS
    # customer, waiting for approval, Day-End check) and commits.
    from app.routers.deliveries import record_general_customer_collection
    body = CustomerCollectionCreate(
        customer_id=customer.id, amount=payload.amount, payment_mode=payload.payment_mode,
        reference=payload.reference, notes=payload.notes, payment_date=payload.payment_date,
        payment_proof_url=payload.payment_proof_url, allocations=[], source="collect_payment")
    out = record_general_customer_collection(body, user=user, _unlocked=user, db=db)
    activity_service.record(db, org_id, user, AUDIT_TYPE, "Collect Payment: collection recorded",
                            f"{out.amount:.2f} recorded, waiting for approval",
                            entity_type="delivery_collection", entity_id=out.id, action=AUDIT_ACTION)
    db.commit()
    return out


@router.get("/collections", response_model=list[DeliveryCollectionOut])
def my_collections(
    collection_status: str | None = Query(default=None, alias="status",
                                          description="recorded (waiting) | reconciled (approved) | voided"),
    limit: int = Query(default=50, ge=1, le=200),
    user: User = Depends(_view),
    db: Session = Depends(get_db),
) -> list:
    """The caller's own collections made through Collect Payment, newest first, with their
    reconciliation_status (recorded = waiting for approval, reconciled = approved, voided)."""
    from app.routers.deliveries import _collections_out
    org_id = _org_id(user)
    mine = (select(ActivityLog.entity_id)
            .where(ActivityLog.organization_id == org_id, ActivityLog.user_id == user.id,
                   ActivityLog.entity_type == "delivery_collection", ActivityLog.action == AUDIT_ACTION))
    q = db.query(DeliveryCollection).filter(
        DeliveryCollection.organization_id == org_id,
        DeliveryCollection.delivery_partner_id == user.id,
        DeliveryCollection.id.in_(mine))
    if collection_status:
        q = q.filter(DeliveryCollection.reconciliation_status == collection_status)
    rows = q.order_by(DeliveryCollection.collected_at.desc(), DeliveryCollection.id.desc()).limit(limit).all()
    return _collections_out(db, rows)

