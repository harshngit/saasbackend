from datetime import datetime, timezone

from fastapi import (
    APIRouter, Depends, File, Form, HTTPException, Query, Request, Response, UploadFile, status,
)
from sqlalchemy import or_
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, lazyload, selectinload

from app.core.database import get_db
from app.core import partner_scope, scoping
from app.core.deps import get_current_user, has_permission, require_entitlement, require_permission, require_unlocked_org
from app.core.files import content_disposition, delete_replaced_file, get_bytes, safe_filename, save_upload
from app.models import Customer, CustomerDocument, CustomerPayment, DeliveryCollection, Invoice, StoredFile, User
from app.schemas.customer_payment_lists import CollectedPaymentsOut, PendingPaymentsOut
from app.services import (
    customer_payment_lists,
    customer_profile_service,
    ledger_service,
    lookup_service,
    numbering_service,
    payment_service,
)
from app.services.customer_profile_service import DOCUMENT_TYPES, OTHER_DOCUMENT_TYPE
from app.core.reference_data import CUSTOMER_CATEGORIES, CUSTOMER_TYPES
from app.schemas.customer_profile import CustomerProfileIn, CustomerProfileOut, CustomerTypesOut
from app.core.pagination import paginate
from app.schemas.pagination import PaginatedResponse
from app.schemas.ledger import CustomerLedger
from app.schemas.customer import (
    BulkDelete,
    BulkDeleteResult,
    CustomerCreate,
    CustomerDocumentOut,
    CustomerOut,
    CustomerPaymentCreate,
    CustomerPaymentOut,
    CustomerUpdate,
)
from app.core.excel_import import ImportSummaryOut
from app.services.customer_import_service import get_customer_template, import_customers_from_file
from app.schemas.visit import VisitOut
from app.schemas.follow_up import FollowUpOut

router = APIRouter(
    prefix="/customers",
    tags=["customers"],
    dependencies=[Depends(require_entitlement("crm.customers"))],
)

# Permission gates (admin/super_admin bypass; staff checked against their role matrix).
_view = require_permission("customers", "view")
_create = require_permission("customers", "create")
_edit = require_permission("customers", "edit")
_delete = require_permission("customers", "delete")
_pay_view = require_permission("payments", "view")
_pay_create = require_permission("payments", "create")
_pay_delete = require_permission("payments", "delete")


def _customer_account_view(user: User = Depends(get_current_user), db: Session = Depends(get_db)) -> User:
    """Read one customer's payment history and ledger (Customer Detail).

    Open to `payments.view` (unchanged), and also to a role that may both see the
    customer and its orders (`customers.view` + `sales_orders.view`, e.g. the default
    Sales Officer) -- read-only, one customer at a time, and only a customer the user
    may see (_owned_customer applies the role's data scope). It deliberately does not
    hand such roles `payments.view`, which would also open cash reconciliation and
    supplier payments. Delivery Partner (no sales_orders.view) is unchanged.
    """
    if has_permission(db, user, "payments", "view") or (
        has_permission(db, user, "customers", "view") and has_permission(db, user, "sales_orders", "view")
    ):
        return user
    raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="You don't have permission to view payments")


def _org_id(user: User) -> str:
    if not user.organization_id:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="No organization on this account")
    return user.organization_id


def _is_delivery_partner(user: User) -> bool:
    from app.models.enums import UserRole
    if user.role == UserRole.DELIVERY_PARTNER:
        return True
    if user.role_detail and user.role_detail.name == "Delivery Partner":
        return True
    return False


def _owned_customer(db: Session, customer_id: str, user: User) -> Customer:
    """The customer, if this user may see it. Accepts the UUID or the customer code.

    Out of scope reads as "not found" rather than "forbidden": a field role should
    not be able to probe which customer ids exist in the firm."""
    record = lookup_service.by_id_or_code(
        db, Customer, customer_id, _org_id(user), Customer.customer_id
    )
    if record is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Customer not found")
    if partner_scope.applies(db, user):
        # Own-scope Delivery Partner: only customers tied to them (partner_scope).
        if not partner_scope.sees_customer(db, user, record):
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Customer not found")
    elif not _is_delivery_partner(user) and not scoping.owns_record(db, user, record, "assigned_sales_officer_id"):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Customer not found")
    return record


def _owned_invoice(
    db: Session, invoice_id: str | None, customer: Customer, org_id: str
) -> Invoice | None:
    """The invoice a payment settles — it must belong to this firm and this customer."""
    if not invoice_id:
        return None
    invoice = db.get(Invoice, invoice_id)
    if invoice is None or invoice.organization_id != org_id:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Invoice not found")
    if invoice.customer_id != customer.id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="That invoice belongs to a different customer",
        )
    return invoice




def _attach_documents(db: Session, customer: Customer, section) -> None:
    """Attach uploaded files named in the payload's `documents` block."""
    if section is None:
        return
    try:
        customer_profile_service.attach_documents(db, customer, section)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc


def _validate_assignee(db: Session, org_id: str, sales_officer_id: str | None) -> None:
    if sales_officer_id is None:
        return
    officer = db.get(User, sales_officer_id)
    if officer is None or officer.organization_id != org_id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="assigned_sales_officer_id is not a user in your firm",
        )


@router.post("", response_model=CustomerProfileOut, status_code=status.HTTP_201_CREATED)
def create_customer(
    payload: CustomerProfileIn,
    user: User = Depends(_create),
    _unlocked: User = Depends(require_unlocked_org),
    db: Session = Depends(get_db),
) -> CustomerProfileOut:
    """Create a customer from the sectioned profile body.

    A flat body is still accepted — any top-level field that belongs to a
    section is folded into it, so callers written against the older shape keep
    working. `customer_id` is an Auto Number and is issued here, not sent in;
    the `documents` section is filled by uploading, not by writing ids.
    """
    org_id = _org_id(user)
    data = payload.to_columns()
    _validate_assignee(db, org_id, data.get("assigned_sales_officer_id"))
    if not data.get("name"):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="basic_information.customer_name is required",
        )
    data["customer_id"] = numbering_service.next_number(
        db, org_id, Customer.customer_id, "CS"
    )
    # A field role only sees its own customers, so default the sales rep to whoever
    # is creating it — otherwise they could not see the customer they just added.
    if not data.get("assigned_sales_officer_id") and scoping.scope_to_own(db, user):
        data["assigned_sales_officer_id"] = user.id
    customer = Customer(organization_id=org_id, **data)
    customer.recompute_outstanding()  # opening_balance -> outstanding
    db.add(customer)
    db.flush()
    _attach_documents(db, customer, payload.documents)
    db.commit()
    db.refresh(customer)
    return customer_profile_service.build_profile(db, customer)


@router.get("/types", response_model=CustomerTypesOut)
def customer_types(user: User = Depends(_view)) -> CustomerTypesOut:
    """The allowed Customer Type values (the same list create / update / import check)
    and the Customer Category suggestions. Category is a separate, free-text field:
    any text up to 100 characters is saved; the list is only for the dropdown."""
    return CustomerTypesOut(customer_types=list(CUSTOMER_TYPES), customer_categories=list(CUSTOMER_CATEGORIES))


@router.get("/import/template")
def download_customer_template(user: User = Depends(_view)) -> Response:
    """Download the official 10-column Excel template for bulk customer import."""
    content = get_customer_template()
    return Response(
        content=content,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": 'attachment; filename="customer-import-template.xlsx"'},
    )


@router.post("/import", response_model=ImportSummaryOut)
def import_customers(
    file: UploadFile = File(..., description="Excel (.xlsx) or CSV (.csv) file to import"),
    user: User = Depends(_create),
    _unlocked: User = Depends(require_unlocked_org),
    db: Session = Depends(get_db),
) -> ImportSummaryOut:
    """Bulk import customers from an Excel (.xlsx) or CSV (.csv) file using the 10-column template."""
    org_id = _org_id(user)
    content = file.file.read()
    filename = file.filename or "customers.xlsx"
    return import_customers_from_file(db, org_id, user, content, filename)



from app.core.sorting import apply_sorting
from app.models import SalesOrder, Visit
from app.services.report_service import SALE_STATUSES
from sqlalchemy import func, select

CUSTOMER_SORTABLE_FIELDS = {
    "name": Customer.name,
    "customer_name": Customer.name,
    "business_name": Customer.business_name,
    "customer_id": Customer.customer_id,
    "code": Customer.customer_id,
    "customer_code": Customer.customer_id,
    "phone": Customer.phone,
    "email": Customer.email,
    "contact_person": Customer.primary_contact_person,
    "primary_contact_person": Customer.primary_contact_person,
    "location": Customer.city,
    "city": Customer.city,
    "category": Customer.category,
    "outstanding_balance": Customer.outstanding_balance,
    "balance": Customer.outstanding_balance,
    "credit_limit": Customer.credit_limit,
    "status": Customer.is_active,
    "is_active": Customer.is_active,
    "created_at": Customer.created_at,
    "sales_officer": select(User.name).where(User.id == Customer.assigned_sales_officer_id).scalar_subquery(),
    "assigned_sales_officer": select(User.name).where(User.id == Customer.assigned_sales_officer_id).scalar_subquery(),
    "last_order": select(func.max(func.coalesce(SalesOrder.order_date, SalesOrder.created_at))).where(
        SalesOrder.organization_id == Customer.organization_id,
        SalesOrder.customer_id == Customer.id,
        SalesOrder.status.in_(SALE_STATUSES),
    ).scalar_subquery(),
    "last_visit": select(func.max(Visit.visit_date)).where(
        Visit.organization_id == Customer.organization_id,
        Visit.customer_id == Customer.id,
    ).scalar_subquery(),
}


@router.get("", response_model=PaginatedResponse[CustomerOut])
def list_customers(
    user: User = Depends(_view),
    search: str | None = Query(default=None, description="matches customer code / name / business / phone / email"),
    category: str | None = Query(default=None),
    is_active: bool | None = Query(default=None),
    assigned_sales_officer_id: str | None = Query(default=None),
    has_outstanding: bool | None = Query(default=None, description="Filter customers with outstanding balance > 0"),
    has_collectable: bool | None = Query(default=None, description="true = only customers with collectable_amount > 0 "
                                         "(something left to collect after collections awaiting approval); false = the rest"),
    page: int = Query(default=1, ge=1, description="Page number (1-indexed)"),
    page_size: int = Query(default=10, ge=1, le=100, description="Items per page (default 10)"),
    sort_by: str | None = Query(default=None, description="Field to sort by"),
    sort_order: str | None = Query(default=None, description="Sort order: asc or desc"),
    db: Session = Depends(get_db),
) -> PaginatedResponse[CustomerOut]:
    org_id = _org_id(user)
    query = db.query(Customer).filter(Customer.organization_id == org_id)
    if search:
        like = f"%{search}%"
        query = query.filter(
            or_(
                Customer.name.ilike(like),
                Customer.business_name.ilike(like),
                Customer.phone.ilike(like),
                Customer.email.ilike(like),
                Customer.customer_id.ilike(like),
            )
        )
    if category is not None:
        query = query.filter(Customer.category == category)
    if is_active is not None:
        query = query.filter(Customer.is_active == is_active)
    if assigned_sales_officer_id is not None:
        query = query.filter(Customer.assigned_sales_officer_id == assigned_sales_officer_id)
    if has_outstanding is True:
        query = query.filter(Customer.outstanding_balance > 0)
    elif has_outstanding is False:
        query = query.filter(or_(Customer.outstanding_balance <= 0, Customer.outstanding_balance.is_(None)))
    if has_collectable is not None:
        # collectable_amount = outstanding_balance - collections awaiting approval (same as the row field).
        from sqlalchemy import func as sa_func, select as sa_select
        awaiting = sa_select(sa_func.coalesce(sa_func.sum(DeliveryCollection.amount), 0)).where(
            DeliveryCollection.organization_id == Customer.organization_id,
            DeliveryCollection.customer_id == Customer.id,
            DeliveryCollection.reconciliation_status == "recorded",
        ).correlate(Customer).scalar_subquery()
        collectable = sa_func.coalesce(Customer.outstanding_balance, 0) - awaiting
        query = query.filter(collectable >= 0.005 if has_collectable else collectable < 0.005)
    if partner_scope.applies(db, user):
        query = query.filter(partner_scope.customer_condition(user))
    elif not _is_delivery_partner(user):
        query = scoping.owned_by(query, db, user, Customer.assigned_sales_officer_id)

    query = apply_sorting(
        query,
        sort_by=sort_by,
        sort_order=sort_order,
        allowed_fields=CUSTOMER_SORTABLE_FIELDS,
        default_order=[Customer.created_at.desc(), Customer.id.desc()],
        secondary_key=Customer.id.desc(),
    )
    # The list row reads neither the uploaded documents (joined into every customer row
    # by default) nor anything of a collection beyond its amount and status (used for
    # the unreconciled figures) -- so neither those nor the collections' own users,
    # allocations and orders are loaded.
    query = query.options(
        lazyload(Customer.documents),
        selectinload(Customer.delivery_collections).lazyload("*"),
    )
    customers, total, page, page_size, total_pages = paginate(query, page=page, page_size=page_size)

    if customers:
        customer_ids = [c.id for c in customers]
        from sqlalchemy import func
        from app.models import SalesOrder, Visit
        from app.services.report_service import SALE_STATUSES

        # Bulk fetch last order date per customer (placed, processing, completed)
        last_orders = (
            db.query(
                SalesOrder.customer_id,
                func.max(func.coalesce(SalesOrder.order_date, SalesOrder.created_at)).label("last_order_date")
            )
            .filter(
                SalesOrder.organization_id == org_id,
                SalesOrder.customer_id.in_(customer_ids),
                SalesOrder.status.in_(SALE_STATUSES)
            )
            .group_by(SalesOrder.customer_id)
            .all()
        )
        last_order_map = {row.customer_id: row.last_order_date for row in last_orders if row.customer_id}

        # Bulk fetch last visit date per customer
        last_visits = (
            db.query(
                Visit.customer_id,
                func.max(Visit.visit_date).label("last_visit_date")
            )
            .filter(
                Visit.organization_id == org_id,
                Visit.customer_id.in_(customer_ids)
            )
            .group_by(Visit.customer_id)
            .all()
        )
        last_visit_map = {row.customer_id: row.last_visit_date for row in last_visits if row.customer_id}

        for customer in customers:
            customer.last_order_date = last_order_map.get(customer.id)
            customer.last_visit_date = last_visit_map.get(customer.id)

    return PaginatedResponse(
        items=[CustomerOut.model_validate(c) for c in customers],
        total=total,
        page=page,
        page_size=page_size,
        total_pages=total_pages,
    )


@router.get("/{customer_id}", response_model=CustomerProfileOut)
def get_customer(
    customer_id: str, user: User = Depends(_view), db: Session = Depends(get_db)
) -> CustomerProfileOut:
    """The full 360° customer profile: every section, the uploaded documents, and
    the financial and sales summaries. Accepts the UUID or the customer code."""
    customer = _owned_customer(db, customer_id, user)
    return customer_profile_service.build_profile(db, customer)


@router.patch("/{customer_id}", response_model=CustomerProfileOut)
def update_customer(
    customer_id: str,
    payload: CustomerProfileIn,
    user: User = Depends(_edit),
    _unlocked: User = Depends(require_unlocked_org),
    db: Session = Depends(get_db),
) -> CustomerProfileOut:
    """Partial update. Only the sections you send are touched, and within a
    section only the fields you send. A flat body works too."""
    org_id = _org_id(user)
    customer = _owned_customer(db, customer_id, user)
    data = payload.to_columns()
    data.pop("customer_id", None)
    if "assigned_sales_officer_id" in data:
        _validate_assignee(db, org_id, data["assigned_sales_officer_id"])
    for field, value in data.items():
        setattr(customer, field, value)
    if "opening_balance" in data:
        customer.recompute_outstanding()
    _attach_documents(db, customer, payload.documents)
    db.commit()
    db.refresh(customer)
    return customer_profile_service.build_profile(db, customer)


@router.post("/{customer_id}/payments", response_model=CustomerOut, status_code=status.HTTP_201_CREATED)
def record_customer_payment(
    customer_id: str,
    payload: CustomerPaymentCreate,
    user: User = Depends(_pay_create),
    _unlocked: User = Depends(require_unlocked_org),
    db: Session = Depends(get_db),
) -> Customer:
    """Record a payment received from a customer. Returns the customer with updated balances.

    Pass `invoice_id` to settle a specific invoice — that invoice's `amount_paid`
    and `status` move with it, and more than the invoice still owes is refused. Omit it
    and the payment is an advance that only reduces the customer's outstanding balance.

    Every payment is receipted: the row carries its own RCPT number, and the same
    payment appears under GET /payment-receipts and in the customer's ledger."""
    org_id = _org_id(user)
    customer = _owned_customer(db, customer_id, user)
    invoice = _owned_invoice(db, payload.invoice_id, customer, org_id)
    try:
        payment_service.record(
            db, org_id,
            customer=customer,
            invoice=invoice,
            amount=payload.amount,
            payment_mode=payload.payment_mode,
            reference=payload.reference,
            note=payload.note,
            received_on=payload.received_on,
            order_id=payload.order_id,
            upi_id=payload.upi_id,
            card_type=payload.card_type,
            card_last_four=payload.card_last_four,
            collection_instructions=payload.collection_instructions,
            splits=payload.splits,
            collected_by_user_id=user.id,
        )
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    db.commit()
    db.refresh(customer)
    return customer


@router.get("/{customer_id}/account-statement", response_model=CustomerLedger)
@router.get("/{customer_id}/ledger", response_model=CustomerLedger)
def customer_ledger(
    customer_id: str,
    date_from: str | None = Query(default=None, description="Start date filter (YYYY-MM-DD)"),
    date_to: str | None = Query(default=None, description="End date filter (YYYY-MM-DD)"),
    user: User = Depends(_customer_account_view),
    db: Session = Depends(get_db),
) -> CustomerLedger:
    """The customer's account statement: summary, ageing, and chronologically computed transactions.

    `summary` is the standing position, including the credit still available against
    their limit. `ageing` buckets the unpaid invoices by how long they have been
    outstanding — from each invoice's due date where it has one, from its date where it
    does not. `transactions` is the account itself, oldest first, with a running
    balance (and balance_after): an invoice debits, a payment or a credit note credits.

    The receivable starts at the invoice, never at the order — an order is a promise, an
    invoice is a bill — so an unbilled order appears nowhere here.
    """
    customer = _owned_customer(db, customer_id, user)
    return ledger_service.build(db, customer, date_from=date_from, date_to=date_to)


@router.get("/{customer_id}/payments", response_model=list[CustomerPaymentOut])
def list_customer_payments(
    customer_id: str, user: User = Depends(_customer_account_view), db: Session = Depends(get_db)
) -> list[CustomerPayment | dict]:
    """The customer's payments, newest first, plus field collections (mobile / delivery
    partner) still waiting for an accountant: those have status "awaiting_reconciliation"
    and are NOT yet in the customer's balance or ledger. Once reconciled, a collection
    becomes a real payment row here and its pending row disappears, so nothing is listed
    twice."""
    customer = _owned_customer(db, customer_id, user)
    return customer_payment_rows(db, customer, customer_id)


def customer_payment_rows(db: Session, customer: Customer, customer_id: str) -> list[CustomerPayment | dict]:
    """The rows of GET /customers/{id}/payments, newest first (also used by
    GET /customers/{id}/overview). `customer_id` is the value the payments are matched on."""
    payments: list[CustomerPayment | dict] = (
        db.query(CustomerPayment)
        .filter(CustomerPayment.customer_id == customer_id)
        .order_by(CustomerPayment.received_on.desc(), CustomerPayment.id.desc())
        .all()
    )
    pending = (
        db.query(DeliveryCollection)
        .filter(
            DeliveryCollection.organization_id == customer.organization_id,
            DeliveryCollection.customer_id == customer_id,
            DeliveryCollection.reconciliation_status == "recorded",
            DeliveryCollection.customer_payment_id.is_(None),
        )
        .all()
    )
    if not pending:
        return payments
    payments.extend(_pending_collection_row(c) for c in pending)

    def _when(row: CustomerPayment | dict) -> float:
        value = row["received_on"] if isinstance(row, dict) else row.received_on
        if value is None:
            return 0.0
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        return value.timestamp()

    payments.sort(key=_when, reverse=True)
    return payments


@router.get("/{customer_id}/payments/pending", response_model=PendingPaymentsOut)
def list_pending_payments(
    customer_id: str,
    from_date: str | None = Query(default=None, description="Invoice date from (YYYY-MM-DD, organization's timezone)"),
    to_date: str | None = Query(default=None, description="Invoice date to (YYYY-MM-DD, inclusive)"),
    due_from: str | None = Query(default=None, description="Due date from (YYYY-MM-DD)"),
    due_to: str | None = Query(default=None, description="Due date to (YYYY-MM-DD, inclusive)"),
    overdue: bool | None = Query(default=None, description="true = only overdue, false = only not overdue"),
    payment_status: str | None = Query(default=None, description="unpaid | partial"),
    search: str | None = Query(default=None, description="Invoice number contains"),
    exclude_awaiting_approval: bool = Query(default=False, description="true = leave out invoices whose whole "
                                            "outstanding is already collected and waiting for admin approval "
                                            "(only invoices with collectable_outstanding > 0)"),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=10, ge=1, le=100),
    sort_by: str | None = Query(default=None, description="invoice_date | due_date | invoice_number | total | outstanding"),
    sort_order: str | None = Query(default=None, description="asc | desc"),
    user: User = Depends(_pay_view),
    db: Session = Depends(get_db),
) -> PendingPaymentsOut:
    """The customer's invoices that still have money owing, oldest due date first.

    Outstanding = invoice total - amount paid / allocated - credit notes issued against it
    (the customer ledger's own figure). Credit notes, void / cancelled and fully settled
    invoices are not listed. Overdue = the due date is before today in the organization's
    timezone; an invoice without a due date is never overdue. `summary` covers every row
    matching the filters, not just this page."""
    customer = _owned_customer(db, customer_id, user)
    return customer_payment_lists.pending(
        db, customer, from_date=from_date, to_date=to_date, due_from=due_from, due_to=due_to, overdue=overdue,
        payment_status=payment_status, search=search, page=page, page_size=page_size,
        sort_by=sort_by, sort_order=sort_order, exclude_awaiting_approval=exclude_awaiting_approval,
    )


@router.get("/{customer_id}/payments/collected", response_model=CollectedPaymentsOut)
def list_collected_payments(
    customer_id: str,
    from_date: str | None = Query(default=None, description="Payment date from (YYYY-MM-DD, organization's timezone)"),
    to_date: str | None = Query(default=None, description="Payment date to (YYYY-MM-DD, inclusive)"),
    payment_mode: str | None = Query(default=None, description="cash | upi | card | … (also matches a split's tender)"),
    payment_status: str | None = Query(default=None, description="recorded (default: finalized payments) or awaiting_approval (collections a delivery partner submitted that an admin has not approved yet)"),
    search: str | None = Query(default=None, description="Receipt number, transaction reference or invoice number contains"),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=10, ge=1, le=100),
    sort_by: str | None = Query(default=None, description="payment_date | amount | receipt_number"),
    sort_order: str | None = Query(default=None, description="asc | desc"),
    user: User = Depends(_pay_view),
    db: Session = Depends(get_db),
) -> CollectedPaymentsOut:
    """The customer's recorded payments, newest first, each listed once with the invoices
    it was applied to and any part held on account (unallocated).

    Only finalized payments: a field / delivery collection still awaiting reconciliation
    is NOT here (GET /customers/{id}/payments shows those); once reconciled it appears
    once, as the payment the reconciliation recorded (`source: delivery_collection`). A
    voided payment is deleted and never listed. `summary` covers every row matching the
    filters, not just this page."""
    customer = _owned_customer(db, customer_id, user)
    return customer_payment_lists.collected(
        db, customer, from_date=from_date, to_date=to_date, payment_mode=payment_mode,
        payment_status=payment_status, search=search, page=page, page_size=page_size,
        sort_by=sort_by, sort_order=sort_order,
    )


def _pending_collection_row(coll: "DeliveryCollection") -> dict:
    """A not-yet-reconciled field collection in the shape of a payment row."""
    return {
        "id": coll.id,
        "customer_id": coll.customer_id,
        "receipt_number": None,
        "order_id": coll.sales_order_id,
        "invoice_id": None,
        "amount": coll.amount,
        "payment_mode": coll.payment_mode,
        "reference": coll.reference,
        "note": coll.notes,
        "received_on": coll.collected_at,
        "created_at": coll.created_at,
        "collected_by_user_id": coll.delivery_partner_id,
        "collector": coll.delivery_partner,
        "source": "delivery_cod" if coll.delivery_id else "field_collection",
        "status": "awaiting_reconciliation",
        "payment_proof_url": coll.payment_proof_url,
        "splits": [],
    }


@router.get("/{customer_id}/payments/receipt/{payment_id}")
def payment_receipt(
    customer_id: str,
    payment_id: str,
    user: User = Depends(_pay_view),
    db: Session = Depends(get_db),
) -> Response:
    """Download a PDF receipt for a customer payment."""
    org_id = _org_id(user)
    customer = _owned_customer(db, customer_id, user)
    payment = db.get(CustomerPayment, payment_id)
    if payment is None or payment.customer_id != customer_id:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Payment not found")
    from app.core.pdf_docs import payment_receipt_pdf  # lazy: fpdf is only loaded when a PDF is actually built

    pdf = payment_receipt_pdf(user.organization, customer, payment)
    return Response(
        content=pdf, media_type="application/pdf",
        headers={"Content-Disposition": f'attachment; filename="receipt-{payment_id[:8]}.pdf"'},
    )


@router.delete("/{customer_id}/payments/{payment_id}", response_model=CustomerOut)
def void_customer_payment(
    customer_id: str,
    payment_id: str,
    user: User = Depends(_pay_delete),
    _unlocked: User = Depends(require_unlocked_org),
    db: Session = Depends(get_db),
) -> Customer:
    org_id = _org_id(user)
    customer = _owned_customer(db, customer_id, user)
    payment = db.get(CustomerPayment, payment_id)
    if payment is None or payment.customer_id != customer_id:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Payment not found")
    # Undo whatever this payment did: the invoice it settled, or the advance balance.
    payment_service.void(db, payment, voided_by_id=user.id, source="customer_payment")
    db.commit()
    db.refresh(customer)
    return customer


@router.post("/bulk-delete", response_model=BulkDeleteResult)
@router.delete("/bulk-delete", response_model=BulkDeleteResult)
def bulk_delete_customers(

    payload: BulkDelete,
    user: User = Depends(_delete),
    _unlocked: User = Depends(require_unlocked_org),
    db: Session = Depends(get_db),
) -> BulkDeleteResult:
    """Permanently delete multiple customers atomically.

    Every requested id must resolve to a customer in the caller's organization
    (and, for a data-scoped role, one they own) or the whole request fails —
    no customer is deleted unless all of them can be. Each customer's own
    data (payments, documents, follow-ups, visits) is deleted with it, exactly
    as in the single-delete endpoint above; records that only reference the
    customer are preserved (`customer_id` set to NULL) by the same database
    rules. One transaction, one commit — never a partially deleted batch.

    Registered *before* DELETE /{customer_id} below: both are now the same
    HTTP method on the same router, and FastAPI/Starlette matches routes in
    registration order, so this literal path must be tried before the
    single-id path — otherwise "bulk-delete" would be consumed as a
    customer_id by the route below and this one would never be reached.
    """
    unique_ids = list(dict.fromkeys(payload.ids))

    customers = [_owned_customer(db, cid, user) for cid in unique_ids]

    for customer in customers:
        db.delete(customer)

    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Could not delete one or more of these customers — a record that does not "
                   "allow deletion still references one of them. Nothing was deleted.",
        )
    return BulkDeleteResult(deleted=len(customers))


@router.delete("/{customer_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_customer(
    customer_id: str,
    user: User = Depends(_delete),
    _unlocked: User = Depends(require_unlocked_org),
    db: Session = Depends(get_db),
) -> None:
    """Permanently delete a customer and everything that belongs to it.

    By business decision, a customer's own data — payment history
    (`CustomerPayment`, `ondelete="CASCADE"`), uploaded documents, follow-ups
    and visits — is considered part of the customer record and is deleted
    with it (enforced at the database level via each child table's FK
    `ondelete` rule, so it happens atomically with the customer row in the
    same transaction). Records that merely *reference* this customer but
    belong to their own lifecycle — SalesOrder, Invoice, SalesReturn, Lead,
    Quotation, Delivery — are preserved; their `customer_id` is set to NULL
    instead (also enforced at the database level, `ondelete="SET NULL"`).
    """
    customer = _owned_customer(db, customer_id, user)
    db.delete(customer)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Could not delete this customer — it is still referenced by a record that "
                   "does not allow deletion. Nothing was changed.",
        )


# ------------------------------ Customer documents ------------------------------
# A row per file, so the named slots (GST certificate, PAN card, …) and the
# many-file "other" slot behave identically. No base64 anywhere: the bytes go to
# stored_files and the record keeps a URL.

@router.post(
    "/{customer_id}/documents",
    response_model=CustomerDocumentOut,
    status_code=status.HTTP_201_CREATED,
)
def upload_customer_document(
    customer_id: str,
    request: Request,
    document_type: str = Form(..., description=" | ".join(DOCUMENT_TYPES)),
    file: UploadFile = File(...),
    user: User = Depends(_edit),
    _unlocked: User = Depends(require_unlocked_org),
    db: Session = Depends(get_db),
) -> CustomerDocument:
    """Upload one document against a customer.

    A named type replaces whatever was in that slot; `other` appends, so the
    customer can carry many miscellaneous files."""
    org_id = _org_id(user)
    customer = _owned_customer(db, customer_id, user)
    kind = document_type.strip().lower().replace(" ", "_").replace("-", "_")
    if kind not in DOCUMENT_TYPES:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"document_type must be one of: {', '.join(DOCUMENT_TYPES)}",
        )

    url, size = save_upload(db, org_id, file, request, allow_any=True)
    replaced: list[str] = []
    if kind != OTHER_DOCUMENT_TYPE:
        # Named slots hold one file — drop the previous one rather than leaving
        # two rows claiming to be "the" GST certificate.
        for existing in [d for d in customer.documents if d.document_type == kind]:
            replaced.append(existing.file_id or existing.url)
            db.delete(existing)

    document = CustomerDocument(
        # One id everywhere: the stored file's id is the document's id.
        id=url.rsplit("/", 1)[-1],
        customer_id=customer.id,
        organization_id=org_id,
        document_type=kind,
        name=safe_filename(file.filename or "document"),
        content_type=file.content_type or "application/octet-stream",
        size=size,
        url=url,
        file_id=url.rsplit("/", 1)[-1],
    )
    db.add(document)
    db.commit()
    for old_file_id in replaced:  # after the commit, and only if nothing else uses it
        delete_replaced_file(db, old_file_id, org_id)
    db.refresh(document)
    return document


@router.post(
    "/{customer_id}/documents/other",
    response_model=list[CustomerDocumentOut],
    status_code=status.HTTP_201_CREATED,
)
def upload_other_customer_documents(
    customer_id: str,
    request: Request,
    files: list[UploadFile] = File(..., description="One or more files"),
    user: User = Depends(_edit),
    _unlocked: User = Depends(require_unlocked_org),
    db: Session = Depends(get_db),
) -> list[CustomerDocument]:
    """Upload several "other" documents in one call. Appends to what is already
    on file and returns every other-document the customer now has."""
    org_id = _org_id(user)
    customer = _owned_customer(db, customer_id, user)
    for upload in files:
        url, size = save_upload(db, org_id, upload, request, allow_any=True)
        db.add(CustomerDocument(
            id=url.rsplit("/", 1)[-1],
            customer_id=customer.id,
            organization_id=org_id,
            document_type=OTHER_DOCUMENT_TYPE,
            name=safe_filename(upload.filename or "document"),
            content_type=upload.content_type or "application/octet-stream",
            size=size,
            url=url,
            file_id=url.rsplit("/", 1)[-1],
        ))
    db.commit()
    db.refresh(customer)
    return [d for d in customer.documents if d.document_type == OTHER_DOCUMENT_TYPE]


@router.get("/{customer_id}/documents", response_model=list[CustomerDocumentOut])
def list_customer_documents(
    customer_id: str,
    document_type: str | None = Query(default=None, description="Filter to one type"),
    user: User = Depends(_view),
    db: Session = Depends(get_db),
) -> list[CustomerDocument]:
    """Every document on file for this customer."""
    customer = _owned_customer(db, customer_id, user)
    documents = sorted(customer.documents or [], key=lambda d: d.uploaded_at)
    if document_type:
        documents = [d for d in documents if d.document_type == document_type]
    return documents


def _owned_document(db: Session, customer, document_id: str) -> CustomerDocument:
    for document in customer.documents or []:
        if document.id == document_id:
            return document
    raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Document not found")


@router.get("/{customer_id}/documents/{document_id}/download")
def download_customer_document(
    customer_id: str,
    document_id: str,
    user: User = Depends(_view),
    db: Session = Depends(get_db),
) -> Response:
    """Download the file itself, with its original filename."""
    customer = _owned_customer(db, customer_id, user)
    document = _owned_document(db, customer, document_id)
    stored = db.get(StoredFile, document.file_id) if document.file_id else None
    if stored is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="File no longer stored")
    try:
        content = get_bytes(stored)  # DB-backed or R2-backed — see app/core/files.py
    except ValueError:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="File no longer stored")
    return Response(
        content=content,
        media_type=document.content_type,
        headers={"Content-Disposition": content_disposition(document.name, "attachment")},
    )


@router.delete("/{customer_id}/documents/{document_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_customer_document(
    customer_id: str,
    document_id: str,
    user: User = Depends(_edit),
    _unlocked: User = Depends(require_unlocked_org),
    db: Session = Depends(get_db),
) -> None:
    customer = _owned_customer(db, customer_id, user)
    doc = _owned_document(db, customer, document_id)
    file_id = doc.file_id or doc.id
    db.delete(doc)
    db.commit()
    delete_replaced_file(db, file_id, _org_id(user))


@router.get("/{customer_id}/visits", response_model=list[VisitOut])
def list_customer_visits(
    customer_id: str,
    user: User = Depends(_view),
    db: Session = Depends(get_db),
):
    customer = _owned_customer(db, customer_id, user)
    from app.services import visit_service
    res = visit_service.list_visits(db, _org_id(user), user, customer_id=customer.id, page_size=100)
    return res.items


@router.get("/{customer_id}/follow-ups", response_model=list[FollowUpOut])
def list_customer_follow_ups(
    customer_id: str,
    user: User = Depends(_view),
    db: Session = Depends(get_db),
):
    customer = _owned_customer(db, customer_id, user)
    from app.services import follow_up_service
    res = follow_up_service.list_follow_ups(db, _org_id(user), user, customer_id=customer.id, page_size=100)
    return res.items

