"""Payment receipts — money received from a customer, and the receipt for it.

A receipt is not a second kind of payment: it is the document over the one
`customer_payments` row every payment surface writes. So a receipt taken here, a
payment recorded on the customer, and cash taken with a quick bill all move the same
invoice, the same balance and the same ledger.
"""

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from app.core import partner_scope
from app.core.database import get_db
from app.core.deps import require_entitlement, require_permission, require_unlocked_org
from app.core.pagination import paginate
from app.core.sorting import apply_sorting
from app.models import Customer, CustomerPayment, Invoice, User
from app.schemas.customer import CollectorBrief
from app.schemas.pagination import PaginatedResponse
from app.schemas.payment_receipt import (
    PaymentReceiptCreate,
    PaymentReceiptOut,
    PaymentReceiptUpdate,
    PaymentSplitOut,
)
from app.services import notification_service, payment_service

router = APIRouter(
    prefix="/payment-receipts",
    tags=["payment_receipts"],
    dependencies=[Depends(require_entitlement("finance.receivables"))],
)

_view = require_permission("payment_receipts", "view")
_create = require_permission("payment_receipts", "create")
_edit = require_permission("payment_receipts", "edit")
_delete = require_permission("payment_receipts", "delete")

PAYMENT_RECEIPT_SORTABLE_FIELDS = {
    "receipt_number": CustomerPayment.receipt_number,
    "received_on": CustomerPayment.received_on,
    "receipt_date": CustomerPayment.received_on,
    "business_date": CustomerPayment.received_on,
    "date": CustomerPayment.received_on,
    "customer": select(Customer.name).where(Customer.id == CustomerPayment.customer_id).scalar_subquery(),
    "customer_name": select(Customer.name).where(Customer.id == CustomerPayment.customer_id).scalar_subquery(),
    "collector": select(User.name).where(User.id == CustomerPayment.collected_by_user_id).scalar_subquery(),
    "collected_by": select(User.name).where(User.id == CustomerPayment.collected_by_user_id).scalar_subquery(),
    "amount": CustomerPayment.amount,
    "amount_received": CustomerPayment.amount,
    "amount_collected": CustomerPayment.amount,
    "payment_mode": CustomerPayment.payment_mode,
    "payment_method": CustomerPayment.payment_mode,
    "reference": CustomerPayment.reference,
    "transaction_reference": CustomerPayment.reference,
    "created_at": CustomerPayment.created_at,
}


def _org_id(user: User) -> str:
    if not user.organization_id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail="No organization on this account"
        )
    return user.organization_id


def _owned(db: Session, receipt_id: str, org_id: str, user: User | None = None) -> CustomerPayment:
    receipt = db.get(CustomerPayment, receipt_id)
    if receipt is None or receipt.organization_id != org_id:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Payment receipt not found")
    # An own-scope Delivery Partner reaches only payments tied to them.
    if user is not None and partner_scope.applies(db, user) and not partner_scope.sees_payment(db, user, receipt):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Payment receipt not found")
    return receipt


def _out(db: Session, payment: CustomerPayment) -> PaymentReceiptOut:
    """One receipt, with where its invoice stands afterwards."""
    invoice = db.get(Invoice, payment.invoice_id) if payment.invoice_id else None
    customer = db.get(Customer, payment.customer_id) if payment.customer_id else None
    return PaymentReceiptOut(
        id=payment.id,
        organization_id=payment.organization_id,
        receipt_number=payment.receipt_number,
        receipt_date=payment.received_on,
        customer_id=payment.customer_id,
        invoice_reference_id=payment.invoice_id,
        invoice_id=payment.invoice_id,
        amount_received=payment.amount,
        amount_collected=payment.amount,
        payment_method=payment.payment_mode,
        transaction_reference=payment.reference,
        note=payment.note,
        upi_id=payment.upi_id,
        card_type=payment.card_type,
        card_last_four=payment.card_last_four,
        collection_instructions=payment.collection_instructions,
        payment_proof_url=payment.payment_proof_url,
        invoice_total=invoice.total if invoice is not None else None,
        total_paid=invoice.amount_paid if invoice is not None else None,
        outstanding_amount=payment_service.outstanding(invoice) if invoice is not None else None,
        payment_status=payment_service.payment_status(invoice) if invoice is not None else None,
        order_amount=payment.order_amount,
        previous_pending=payment.previous_pending,
        remaining_receivable=payment.remaining_receivable,
        created_at=payment.created_at,
        customer=customer,
        invoice=invoice,
        collected_by_user_id=payment.collected_by_user_id,
        collector=CollectorBrief.model_validate(payment.collector).model_dump() if payment.collector else None,
        splits=[PaymentSplitOut.model_validate(s) for s in payment.splits] if payment.splits else [],
    )


def _preload(db: Session, model, ids) -> list:  # noqa: ANN001
    """Load these rows (and their eager relationships) in one query, so the per-row
    db.get() calls in _out / _voided_out are answered from the session instead of one
    round trip each. The response is built exactly as before. The caller keeps the
    returned list alive while it builds the page: the session only holds weak refs."""
    ids = list({i for i in ids if i})
    return db.query(model).filter(model.id.in_(ids)).all() if ids else []


@router.post("", response_model=PaymentReceiptOut, status_code=status.HTTP_201_CREATED)
def create_receipt(
    payload: PaymentReceiptCreate,
    user: User = Depends(_create),
    _unlocked: User = Depends(require_unlocked_org),
    db: Session = Depends(get_db),
) -> PaymentReceiptOut:
    """Record a payment and issue its receipt.

    Send `invoice_reference_id` and the customer comes from the invoice — the app never
    has to send who paid twice. In one transaction this moves the invoice's paid
    figure and status, the customer's received and outstanding totals, and the ledger.

    Paying more than the invoice still owes is refused. Money genuinely held on account
    is an advance: send `customer_id` with no invoice.
    """
    org_id = _org_id(user)

    invoice = None
    if payload.invoice_reference_id:
        invoice = db.get(Invoice, payload.invoice_reference_id)
        if invoice is None or invoice.organization_id != org_id:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="invoice_reference_id is not an invoice in your firm",
            )

    # The customer is whoever the invoice was raised for. An explicit customer_id is
    # only for an advance — and if both arrive they have to agree.
    customer = None
    if invoice is not None and invoice.customer_id:
        customer = db.get(Customer, invoice.customer_id)
        if payload.customer_id and payload.customer_id != customer.id:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="That invoice was raised for a different customer",
            )
    elif payload.customer_id:
        customer = db.get(Customer, payload.customer_id)
        if customer is None or customer.organization_id != org_id:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="customer_id is not a customer in your firm",
            )

    if customer is None and invoice is None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Send invoice_reference_id, or customer_id for an advance payment",
        )

    if payload.receipt_number:
        taken = (
            db.query(CustomerPayment)
            .filter(
                CustomerPayment.organization_id == org_id,
                CustomerPayment.receipt_number == payload.receipt_number,
            )
            .first()
        )
        if taken is not None:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="A receipt with this number already exists",
            )

    try:
        payment = payment_service.record(
            db, org_id,
            customer=customer,
            invoice=invoice,
            amount=payload.amount_received,
            payment_mode=payload.payment_method,
            reference=payload.transaction_reference,
            note=payload.note,
            received_on=payload.receipt_date,
            receipt_number=payload.receipt_number,
            upi_id=payload.upi_id,
            card_type=payload.card_type,
            card_last_four=payload.card_last_four,
            collection_instructions=payload.collection_instructions,
            splits=payload.splits,
            collected_by_user_id=user.id,
            payment_proof_url=payload.payment_proof_url,
        )
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc

    notification_service.notify_payment_received(
        db, payment, invoice, admin_title="Payment received", admin_body=payment.receipt_number,
        link=f"/invoices/{invoice.id}" if invoice is not None else None, actor_id=user.id,
    )
    db.commit()
    db.refresh(payment)
    return _out(db, payment)


def _voided_out(db: Session, row) -> PaymentReceiptOut:  # noqa: ANN001
    customer = db.get(Customer, row.customer_id) if row.customer_id else None
    snap = row.snapshot or {}
    return PaymentReceiptOut(
        id=row.id, organization_id=row.organization_id, receipt_number=row.receipt_number,
        receipt_date=row.received_on, customer_id=row.customer_id, invoice_reference_id=row.invoice_id,
        invoice_id=row.invoice_id, amount_received=row.amount, amount_collected=row.amount,
        payment_method=row.payment_mode, transaction_reference=row.reference, note=row.note,
        upi_id=snap.get("upi_id"), card_type=snap.get("card_type"), card_last_four=snap.get("card_last_four"),
        created_at=row.created_at, customer=customer, collected_by_user_id=snap.get("collected_by_user_id"),
        receipt_status="void", voided_at=row.voided_at,
    )


def _list_with_voided(db: Session, org_id: str, *, customer_id, invoice_id, search, page, page_size):  # noqa: ANN001
    """Live and voided receipts in one register, newest first; voided ones count in no total."""
    from sqlalchemy import literal, select, union_all
    from app.models import VoidedCustomerPayment as V

    live = select(CustomerPayment.id.label("id"), CustomerPayment.received_on.label("at"),
                  literal("active").label("kind")).where(CustomerPayment.organization_id == org_id)
    dead = select(V.id.label("id"), V.received_on.label("at"), literal("void").label("kind")).where(
        V.organization_id == org_id)
    if customer_id:
        live = live.where(CustomerPayment.customer_id == customer_id)
        dead = dead.where(V.customer_id == customer_id)
    if invoice_id:
        live = live.where(CustomerPayment.invoice_id == invoice_id)
        dead = dead.where(V.invoice_id == invoice_id)
    if search:
        s = f"%{search}%"
        live = live.where(or_(CustomerPayment.receipt_number.ilike(s), CustomerPayment.reference.ilike(s),
                              CustomerPayment.note.ilike(s)))
        dead = dead.where(or_(V.receipt_number.ilike(s), V.reference.ilike(s), V.note.ilike(s)))
    both = union_all(live, dead).subquery()
    total = db.execute(select(func.count()).select_from(both)).scalar() or 0
    rows = db.execute(select(both.c.id, both.c.kind).order_by(both.c.at.desc(), both.c.id.desc())
                      .offset((page - 1) * page_size).limit(page_size)).all()
    loaded = _preload(db, CustomerPayment, [rid for rid, kind in rows if kind == "active"])
    loaded += _preload(db, V, [rid for rid, kind in rows if kind != "active"])
    loaded += _preload(db, Customer, [r.customer_id for r in loaded])
    items = []
    for rid, kind in rows:
        items.append(_out(db, db.get(CustomerPayment, rid)) if kind == "active" else _voided_out(db, db.get(V, rid)))
    total_pages = max((total + page_size - 1) // page_size, 1)
    return PaginatedResponse(items=items, total=total, page=page, page_size=page_size, total_pages=total_pages)


@router.get("", response_model=PaginatedResponse[PaymentReceiptOut])
def list_receipts(
    user: User = Depends(_view),
    customer_id: str | None = Query(default=None),
    invoice_id: str | None = Query(default=None, description="Receipts against one invoice"),
    search: str | None = Query(default=None, description="matches receipt_number, reference, or note"),
    page: int = Query(default=1, ge=1, description="Page number (1-indexed)"),
    page_size: int = Query(default=10, ge=1, le=100, description="Items per page (default 10)"),
    sort_by: str | None = Query(default=None, description="Field to sort by"),
    sort_order: str = Query(default="asc", description="Sort order: asc or desc"),
    include_voided: bool = Query(default=False, description="true = also list voided receipts (receipt_status "
                                 "'void', number kept), newest first; sort_by is ignored then"),
    db: Session = Depends(get_db),
) -> PaginatedResponse[PaymentReceiptOut]:
    """Every payment this firm has received, newest first."""
    org_id = _org_id(user)
    # (The voided archive is not offered to an own-scope Delivery Partner: it is not scoped.)
    if include_voided and payment_service.voided_archive_available(db) and not partner_scope.applies(db, user):
        return _list_with_voided(db, org_id, customer_id=customer_id, invoice_id=invoice_id, search=search,
                                 page=page, page_size=page_size)
    query = db.query(CustomerPayment).filter(CustomerPayment.organization_id == org_id)
    if partner_scope.applies(db, user):
        query = query.filter(partner_scope.payment_condition(user))
    if customer_id:
        query = query.filter(CustomerPayment.customer_id == customer_id)
    if invoice_id:
        query = query.filter(CustomerPayment.invoice_id == invoice_id)
    if search:
        s = f"%{search}%"
        query = query.filter(
            or_(
                CustomerPayment.receipt_number.ilike(s),
                CustomerPayment.reference.ilike(s),
                CustomerPayment.note.ilike(s),
            )
        )
    query = apply_sorting(
        query,
        sort_by=sort_by,
        sort_order=sort_order,
        sortable_fields=PAYMENT_RECEIPT_SORTABLE_FIELDS,
        default_order=[CustomerPayment.received_on.desc(), CustomerPayment.id.desc()],
        secondary_key=CustomerPayment.id.desc(),
    )
    items, total, page, page_size, total_pages = paginate(query, page=page, page_size=page_size)
    customers = _preload(db, Customer, [row.customer_id for row in items])  # noqa: F841 (kept alive)
    return PaginatedResponse(
        items=[_out(db, row) for row in items],
        total=total,
        page=page,
        page_size=page_size,
        total_pages=total_pages,
    )


@router.get("/{id}", response_model=PaymentReceiptOut)
def get_receipt_detail(
    id: str, user: User = Depends(_view), db: Session = Depends(get_db)
) -> PaymentReceiptOut:
    return _out(db, _owned(db, id, _org_id(user), user))


@router.patch("/{id}", response_model=PaymentReceiptOut)
def update_receipt(
    id: str,
    payload: PaymentReceiptUpdate,
    user: User = Depends(_edit),
    _unlocked: User = Depends(require_unlocked_org),
    db: Session = Depends(get_db),
) -> PaymentReceiptOut:
    """Correct a receipt's details — its method, reference, date or number.

    The amount is deliberately not editable: void the receipt and record it again, so
    the invoice and the customer's balance are restated together rather than drifting
    from a silent edit.
    """
    org_id = _org_id(user)
    receipt = _owned(db, id, org_id, user)
    data = payload.model_dump(exclude_unset=True)

    if data.get("receipt_number") and data["receipt_number"] != receipt.receipt_number:
        taken = (
            db.query(CustomerPayment)
            .filter(
                CustomerPayment.organization_id == org_id,
                CustomerPayment.receipt_number == data["receipt_number"],
                CustomerPayment.id != receipt.id,
            )
            .first()
        )
        if taken is not None:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="A receipt with this number already exists",
            )

    columns = {
        "payment_method": "payment_mode",
        "transaction_reference": "reference",
        "receipt_date": "received_on",
        "receipt_number": "receipt_number",
        "note": "note",
        "upi_id": "upi_id",
        "card_type": "card_type",
        "card_last_four": "card_last_four",
        "collection_instructions": "collection_instructions",
        "payment_proof_url": "payment_proof_url",
    }
    for field, column in columns.items():
        if field in data:
            value = data[field]
            if column == "received_on" and value is None:
                continue  # a receipt always has a date
            setattr(receipt, column, value)
    db.commit()
    db.refresh(receipt)
    return _out(db, receipt)


@router.delete("/{id}", status_code=status.HTTP_204_NO_CONTENT)
def void_receipt(
    id: str,
    user: User = Depends(_delete),
    _unlocked: User = Depends(require_unlocked_org),
    db: Session = Depends(get_db),
) -> None:
    """Void a receipt — the money is taken back off the invoice and the customer's
    balance, leaving both exactly as they were before it."""
    receipt = _owned(db, id, _org_id(user), user)
    payment_service.void(db, receipt, voided_by_id=user.id, source="payment_receipt")
    db.commit()
