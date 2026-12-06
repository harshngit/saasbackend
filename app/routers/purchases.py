from datetime import date, datetime, timezone
from fastapi import APIRouter, Depends, File, HTTPException, Query, Request, Response, UploadFile, status
from sqlalchemy import and_, case, func, or_
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.core.deps import require_entitlement, require_permission, require_unlocked_org
from app.core import business_time
from app.core.files import save_upload
from app.core.excel_import import ImportSummaryOut
from app.services.purchase_import_service import get_purchase_template, import_purchases_from_file
from app.models import (
    PAYMENT_STATUSES,
    Product,
    ProductVariant,
    PurchaseInvoice,
    PurchaseInvoiceItem,
    StockMovement,
    Supplier,
    User,
    Warehouse,
)
from app.services import (
    activity_service,
    entitlement_service,
    lookup_service,
    numbering_service,
    purchase_return_service,
    purchase_service,
    stock_service,
    supplier_invoice_service,
    supplier_payment_service,
)
from app.core.pagination import paginate
from app.schemas.pagination import PaginatedResponse
from app.schemas.purchase import (
    BulkDelete,
    BulkDeleteResult,
    CancelBody,
    PaymentStatusUpdate,
    PurchaseCreate,
    PurchaseItemIn,
    PurchaseOut,
    PurchaseReturnBody,
    PurchaseUpdate,
)

router = APIRouter(
    prefix="",
    tags=["purchases"],
    dependencies=[Depends(require_entitlement("erp.purchases"))],
)

_view = require_permission("purchases", "view")
_create = require_permission("purchases", "create")
_edit = require_permission("purchases", "edit")
_approve = require_permission("purchases", "approve")
_delete = require_permission("purchases", "delete")


def _org_id(user: User) -> str:
    if not user.organization_id:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="No organization on this account")
    return user.organization_id


def _owned(db: Session, id: str, org_id: str) -> PurchaseInvoice:
    """Accepts UUID or human-facing codes (purchase_number, purchase_id, invoice_number, grn_number)."""
    record = lookup_service.by_id_or_code(
        db,
        PurchaseInvoice,
        id,
        org_id,
        PurchaseInvoice.purchase_number,
        PurchaseInvoice.purchase_id,
        PurchaseInvoice.invoice_number,
        PurchaseInvoice.grn_number,
    )
    if record is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Purchase invoice not found")
    return record


@router.get("/import/template")
def download_purchase_template(user: User = Depends(_view)) -> Response:
    """Download the official 10-column Excel template for bulk purchase invoice import."""
    content = get_purchase_template()
    return Response(
        content=content,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": 'attachment; filename="purchase-import-template.xlsx"'},
    )


@router.post("/import", response_model=ImportSummaryOut)
def import_purchases(
    file: UploadFile = File(..., description="Excel (.xlsx) or CSV (.csv) file to import"),
    user: User = Depends(_create),
    _unlocked: User = Depends(require_unlocked_org),
    db: Session = Depends(get_db),
) -> ImportSummaryOut:
    """Bulk import purchase invoices from an Excel (.xlsx) or CSV (.csv) file using the 10-column template."""
    org_id = _org_id(user)
    content = file.file.read()
    filename = file.filename or "purchases.xlsx"
    return import_purchases_from_file(db, org_id, user, content, filename)


@router.post("", response_model=PurchaseOut, status_code=status.HTTP_201_CREATED)
def create_purchase(
    payload: PurchaseCreate,
    user: User = Depends(_create),
    _unlocked: User = Depends(require_unlocked_org),
    db: Session = Depends(get_db),
) -> PurchaseInvoice:
    org_id = _org_id(user)
    supplier = purchase_service.validate_supplier(db, org_id, payload.supplier_id)
    if payload.warehouse_id:
        purchase_service.validate_warehouse(db, org_id, payload.warehouse_id)

    # Build items and calculate line math server-side
    built_items, subtotal, item_discounts, item_taxes = purchase_service.build_and_calculate_items(
        db, org_id, payload.items
    )

    # Calculate overall totals with additional charges and round off
    net_subtotal, effective_discount, effective_tax, grand_total = purchase_service.calculate_header_totals(
        subtotal=subtotal,
        item_discounts=item_discounts,
        item_taxes=item_taxes,
        overall_discount=payload.discount,
        header_tax=payload.tax,
        freight_charges=payload.freight_charges,
        packing_charges=payload.packing_charges,
        insurance_charges=payload.insurance_charges,
        other_charges=payload.other_charges,
        round_off=payload.round_off,
    )

    # Auto-populate supplier contact fields if not manually provided
    contact_person = payload.contact_person or (supplier.contact_person if supplier else None)
    mobile_number = payload.mobile_number or (supplier.phone if supplier else None)
    email_address = payload.email_address or (supplier.email if supplier else None)
    payee_gstin = payload.payee_gstin or (supplier.gst_number if supplier else None)
    billing_address = payload.billing_address or (supplier.address if supplier else None)

    # A purchase's amount paid is derived from supplier payments allocated to its supplier
    # invoices; it cannot be typed in. Pay after confirming, via PATCH /{id}/payment-status
    # (which records a real supplier payment) or POST /supplier-payments.
    if round(payload.amount_paid or 0.0, 2) > 0:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="amount_paid cannot be set when creating a purchase. Confirm the purchase, then record "
                   "the payment (PATCH /purchases/{id}/payment-status or POST /supplier-payments).",
        )
    amt_paid = 0.0
    pay_status = "unpaid"

    initial_status = "draft"
    if payload.purchase_status:
        st_lower = payload.purchase_status.lower()
        if st_lower in ("draft", "pending", "confirmed", "approved", "closed", "cancelled"):
            initial_status = st_lower

    rec_status = "not_received"
    if payload.receiving_status:
        rec_lower = payload.receiving_status.lower()
        if rec_lower in ("not_received", "partially_received", "fully_received", "pending", "partial", "completed"):
            rec_status = payload.receiving_status

    inv = PurchaseInvoice(
        organization_id=org_id,
        invoice_number=payload.invoice_number,
        supplier_id=supplier.id if supplier else None,
        invoice_date=payload.invoice_date or datetime.now(timezone.utc),
        status=initial_status,
        payment_status=pay_status,
        subtotal=net_subtotal,
        discount=effective_discount,
        tax=effective_tax,
        total=grand_total,
        amount_paid=amt_paid,
        notes=payload.notes,
        attachment_url=payload.attachment_url,
        created_by=user.id,
        # 1. Basic Information
        purchase_id=numbering_service.next_number(db, org_id, PurchaseInvoice.purchase_id, "PO"),
        purchase_number=numbering_service.next_number(db, org_id, PurchaseInvoice.purchase_number, "PO"),
        purchase_type=payload.purchase_type or "Direct Purchase",
        purchase_date=payload.purchase_date or payload.invoice_date or datetime.now(timezone.utc),
        financial_year=payload.financial_year,
        purchase_status=payload.purchase_status or "Draft",
        reference_number=payload.reference_number or payload.invoice_number,
        # 2. Supplier Details
        contact_person=contact_person,
        mobile_number=mobile_number,
        email_address=email_address,
        payee_gstin=payee_gstin,
        billing_address=billing_address,
        shipping_address=payload.shipping_address,
        # 4. Totals (Additional charges)
        freight_charges=payload.freight_charges,
        packing_charges=payload.packing_charges,
        insurance_charges=payload.insurance_charges,
        other_charges=payload.other_charges,
        round_off=payload.round_off,
        # 5. Goods Receipt
        grn_number=payload.grn_number or numbering_service.next_number(db, org_id, PurchaseInvoice.grn_number, "GRN"),
        received_date=payload.received_date,
        warehouse_id=payload.warehouse_id,
        received_by=payload.received_by,
        receiving_status=rec_status,
        # 6. Payment Details
        payment_method=payload.payment_method,
        payment_terms=payload.payment_terms,
        due_date=payload.due_date,
        payment_reference=payload.payment_reference,
        # 7. Accounting
        purchase_account_id=payload.purchase_account_id,
        tax_category=payload.tax_category,
        cost_center_id=payload.cost_center_id,
        project_id=payload.project_id,
        # 8. Approval
        requested_by=payload.requested_by or user.id,
        approval_status=payload.approval_status or "Pending",
        # 9. Documents
        supplier_quotation_url=payload.supplier_quotation_url,
        purchase_order_url=payload.purchase_order_url,
        supplier_invoice_url=payload.supplier_invoice_url or payload.attachment_url,
        delivery_challan_url=payload.delivery_challan_url,
        supporting_documents=list(payload.supporting_documents or []),
        # 10. Additional Info
        terms_and_conditions=payload.terms_and_conditions,
        internal_remarks=payload.internal_remarks or payload.notes,
        tags=list(payload.tags or []),
    )
    inv.items = built_items
    db.add(inv)
    db.commit()
    db.refresh(inv)

    if inv.status in ("confirmed", "approved") and inv.supplier_id:
        supplier_invoice_service.auto_create_from_purchase(
            db=db,
            purchase=inv,
            org_id=org_id,
            user_id=user.id if user else None,
        )
        db.commit()
        db.refresh(inv)

    return inv


from app.core.sorting import apply_sorting
from sqlalchemy import select

PURCHASE_SORTABLE_FIELDS = {
    "purchase_number": PurchaseInvoice.purchase_number,
    "purchase_id": PurchaseInvoice.purchase_id,
    "invoice_number": PurchaseInvoice.invoice_number,
    "supplier": select(Supplier.name).where(Supplier.id == PurchaseInvoice.supplier_id).scalar_subquery(),
    "supplier_name": select(Supplier.name).where(Supplier.id == PurchaseInvoice.supplier_id).scalar_subquery(),
    "purchase_date": PurchaseInvoice.purchase_date,
    "date": PurchaseInvoice.purchase_date,
    "total": PurchaseInvoice.total,
    "total_amount": PurchaseInvoice.total,
    "amount": PurchaseInvoice.total,
    "amount_paid": PurchaseInvoice.amount_paid,
    "payment_status": PurchaseInvoice.payment_status,
    "status": PurchaseInvoice.status,
    "purchase_status": PurchaseInvoice.status,
    "receiving_status": PurchaseInvoice.receiving_status,
    "due_date": PurchaseInvoice.due_date,
    "created_at": PurchaseInvoice.created_at,
}


def _purchases_query(
    db: Session,
    org_id: str,
    *,
    supplier_id: str | None = None,
    status_filter: str | None = None,
    payment_status: str | None = None,
    purchase_type: str | None = None,
    receiving_status: str | None = None,
    warehouse_id: str | None = None,
    cost_center_id: str | None = None,
    project_id: str | None = None,
    tag: str | None = None,
    search: str | None = None,
    date_from: date | None = None,
    date_to: date | None = None,
):
    """The purchases GET /purchases lists and GET /purchases/summary totals -- one set of
    filters, so the summary always adds up to what the list shows (all pages)."""
    q = db.query(PurchaseInvoice).filter(PurchaseInvoice.organization_id == org_id)
    if supplier_id:
        q = q.filter(PurchaseInvoice.supplier_id == supplier_id)
    if status_filter:
        q = q.filter(PurchaseInvoice.status == status_filter)
    if payment_status:
        # "partial" (older rows / clients) and "partially_paid" (current) are the same status.
        wanted = {"partial", "partially_paid"} if payment_status in ("partial", "partially_paid") else {payment_status}
        q = q.filter(PurchaseInvoice.payment_status.in_(wanted))
    if purchase_type:
        q = q.filter(PurchaseInvoice.purchase_type == purchase_type)
    if receiving_status:
        q = q.filter(PurchaseInvoice.receiving_status == receiving_status)
    if warehouse_id:
        q = q.filter(PurchaseInvoice.warehouse_id == warehouse_id)
    if cost_center_id:
        q = q.filter(PurchaseInvoice.cost_center_id == cost_center_id)
    if project_id:
        q = q.filter(PurchaseInvoice.project_id == project_id)
    if tag:
        # Filter JSON tags
        q = q.filter(PurchaseInvoice.tags.contains(tag))
    if search:
        s = f"%{search}%"
        q = q.filter(
            or_(
                PurchaseInvoice.invoice_number.ilike(s),
                PurchaseInvoice.purchase_number.ilike(s),
                PurchaseInvoice.purchase_id.ilike(s),
                PurchaseInvoice.reference_number.ilike(s),
            )
        )
    if date_from or date_to:
        if date_from and date_to and date_from > date_to:
            raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                                detail="date_from must not be after date_to")
        # Organization-local calendar days, both inclusive, on the purchase date (the creation
        # time when no purchase date was entered) -- the same rule as GET /orders.
        tz = business_time.org_timezone(db, org_id)
        purchase_day = func.coalesce(PurchaseInvoice.purchase_date, PurchaseInvoice.created_at)
        if date_from:
            q = q.filter(purchase_day >= business_time.day_start(date_from, tz))
        if date_to:
            q = q.filter(purchase_day <= business_time.day_end(date_to, tz))
    return q


_PURCHASE_DATE_DOC = "YYYY-MM-DD, inclusive, on the purchase date, in the firm's business timezone"


@router.get("", response_model=PaginatedResponse[PurchaseOut])
def list_purchases(
    user: User = Depends(_view),
    supplier_id: str | None = Query(default=None),
    status_filter: str | None = Query(default=None, alias="status"),
    payment_status: str | None = Query(default=None),
    purchase_type: str | None = Query(default=None),
    receiving_status: str | None = Query(default=None),
    warehouse_id: str | None = Query(default=None),
    cost_center_id: str | None = Query(default=None),
    project_id: str | None = Query(default=None),
    tag: str | None = Query(default=None),
    search: str | None = Query(default=None, description="matches invoice_number, purchase_number, or reference_number"),
    page: int = Query(default=1, ge=1, description="Page number (1-indexed)"),
    page_size: int = Query(default=10, ge=1, le=100, description="Items per page (default 10)"),
    sort_by: str | None = Query(default=None, description="Field to sort by"),
    sort_order: str | None = Query(default=None, description="Sort order: asc or desc"),
    date_from: date | None = Query(default=None, description=_PURCHASE_DATE_DOC),
    date_to: date | None = Query(default=None, description=_PURCHASE_DATE_DOC),
    db: Session = Depends(get_db),
) -> PaginatedResponse[PurchaseOut]:
    org_id = _org_id(user)
    q = _purchases_query(
        db, org_id, supplier_id=supplier_id, status_filter=status_filter, payment_status=payment_status,
        purchase_type=purchase_type, receiving_status=receiving_status, warehouse_id=warehouse_id,
        cost_center_id=cost_center_id, project_id=project_id, tag=tag, search=search,
        date_from=date_from, date_to=date_to,
    )
    q = apply_sorting(
        q,
        sort_by=sort_by,
        sort_order=sort_order,
        allowed_fields=PURCHASE_SORTABLE_FIELDS,
        default_order=[PurchaseInvoice.created_at.desc(), PurchaseInvoice.id.desc()],
        secondary_key=PurchaseInvoice.id.desc(),
    )
    items, total, page, page_size, total_pages = paginate(q, page=page, page_size=page_size)
    return PaginatedResponse(
        items=[PurchaseOut.model_validate(inv) for inv in items],
        total=total,
        page=page,
        page_size=page_size,
        total_pages=total_pages,
    )


# Purchases that are not waiting for goods: never confirmed, called off, or closed.
_NOT_AWAITING_GOODS = ("draft", "cancelled", "closed")


@router.get("/summary")
def purchases_summary(
    user: User = Depends(_view),
    supplier_id: str | None = Query(default=None),
    status_filter: str | None = Query(default=None, alias="status"),
    payment_status: str | None = Query(default=None),
    purchase_type: str | None = Query(default=None),
    receiving_status: str | None = Query(default=None),
    warehouse_id: str | None = Query(default=None),
    cost_center_id: str | None = Query(default=None),
    project_id: str | None = Query(default=None),
    tag: str | None = Query(default=None),
    search: str | None = Query(default=None),
    date_from: date | None = Query(default=None, description=_PURCHASE_DATE_DOC),
    date_to: date | None = Query(default=None, description=_PURCHASE_DATE_DOC),
    db: Session = Depends(get_db),
) -> dict:
    """Totals of every purchase GET /purchases would list with the same filters (all pages).

    - `count`: purchases matched (= the list's `total`).
    - `total_value`: sum of `total`, cancelled purchases excluded.
    - `outstanding`: what is still to be paid, sum of max(total - amount_paid, 0), cancelled
      excluded.
    - `pending_receipts`: purchases still waiting for goods -- not fully received and not
      draft / cancelled / closed; `pending_receipts_value` is their total.
    """
    org_id = _org_id(user)
    q = _purchases_query(
        db, org_id, supplier_id=supplier_id, status_filter=status_filter, payment_status=payment_status,
        purchase_type=purchase_type, receiving_status=receiving_status, warehouse_id=warehouse_id,
        cost_center_id=cost_center_id, project_id=project_id, tag=tag, search=search,
        date_from=date_from, date_to=date_to,
    )
    sub = q.with_entities(
        PurchaseInvoice.status.label("status"),
        PurchaseInvoice.receiving_status.label("receiving_status"),
        PurchaseInvoice.total.label("total"),
        PurchaseInvoice.amount_paid.label("amount_paid"),
    ).subquery()
    live = sub.c.status != "cancelled"
    awaiting = and_(sub.c.status.notin_(_NOT_AWAITING_GOODS),
                    func.coalesce(sub.c.receiving_status, "not_received") != "fully_received")
    row = db.query(
        func.count(),
        func.coalesce(func.sum(case((live, sub.c.total), else_=0.0)), 0.0),
        func.coalesce(func.sum(case((live, func.greatest(sub.c.total - func.coalesce(sub.c.amount_paid, 0.0), 0.0)),
                                    else_=0.0)), 0.0),
        func.coalesce(func.sum(case((awaiting, 1), else_=0)), 0),
        func.coalesce(func.sum(case((awaiting, sub.c.total), else_=0.0)), 0.0),
    ).select_from(sub).one()
    count, total_value, outstanding, pending, pending_value = row
    return {
        "count": int(count or 0),
        "total_value": round(float(total_value or 0), 2),
        "outstanding": round(float(outstanding or 0), 2),
        "pending_receipts": int(pending or 0),
        "pending_receipts_value": round(float(pending_value or 0), 2),
    }


@router.get("/{id}", response_model=PurchaseOut)
def get_purchase(id: str, user: User = Depends(_view), db: Session = Depends(get_db)) -> PurchaseInvoice:
    return _owned(db, id, _org_id(user))


@router.put("/{id}", response_model=PurchaseOut)
@router.patch("/{id}", response_model=PurchaseOut)
def update_purchase(
    id: str,
    payload: PurchaseUpdate,
    user: User = Depends(_edit),
    _unlocked: User = Depends(require_unlocked_org),
    db: Session = Depends(get_db),
) -> PurchaseInvoice:
    org_id = _org_id(user)
    inv = _owned(db, id, org_id)
    if inv.status not in ("draft", "pending"):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Only draft purchases can be edited (current status: '{inv.status}')",
        )

    data = payload.model_dump(exclude_unset=True)
    items_raw = data.pop("items", None)

    # The stored `discount` is item discounts + the order-level discount; recover the
    # order-level part before anything changes, unless this request sends a new one.
    if "discount" in data:
        order_discount = data.pop("discount") or 0.0
    else:
        order_discount = max(
            round((inv.discount or 0.0) - sum(round(i.discount or 0.0, 2) for i in inv.items), 2), 0.0
        )

    for field, value in data.items():
        setattr(inv, field, value)

    if items_raw is not None:
        built_items, subtotal, item_discounts, item_taxes = purchase_service.build_and_calculate_items(
            db, org_id, [PurchaseItemIn(**i) for i in items_raw]
        )
        inv.items = built_items
    else:
        subtotal = sum(round(i.purchase_price * i.quantity, 2) for i in inv.items)
        item_discounts = sum(round(i.discount or 0.0, 2) for i in inv.items)
        item_taxes = sum(round(i.tax or 0.0, 2) for i in inv.items)

    net_subtotal, effective_discount, effective_tax, grand_total = purchase_service.calculate_header_totals(
        subtotal=subtotal,
        item_discounts=item_discounts,
        item_taxes=item_taxes,
        overall_discount=order_discount,
        header_tax=inv.tax,
        freight_charges=inv.freight_charges,
        packing_charges=inv.packing_charges,
        insurance_charges=inv.insurance_charges,
        other_charges=inv.other_charges,
        round_off=inv.round_off,
    )
    inv.subtotal = net_subtotal
    inv.discount = effective_discount
    inv.tax = effective_tax
    inv.total = grand_total

    db.commit()
    db.refresh(inv)
    return inv


def _do_confirm_purchase(inv: PurchaseInvoice, user: User, db: Session) -> PurchaseInvoice:
    if inv.status in ("closed", "cancelled"):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Cannot confirm purchase in '{inv.status}' status",
        )
    if inv.status in ("confirmed", "approved"):
        if inv.supplier_id:
            supplier_invoice_service.auto_create_from_purchase(
                db=db,
                purchase=inv,
                org_id=inv.organization_id,
                user_id=user.id if user else None,
            )
            db.commit()
            db.refresh(inv)
        return inv

    org_id = inv.organization_id
    if inv.supplier_id:
        purchase_service.validate_supplier(db, org_id, inv.supplier_id)

    if inv.warehouse_id:
        purchase_service.validate_warehouse(db, org_id, inv.warehouse_id)

    now = datetime.now(timezone.utc)
    inv.status = "confirmed"
    inv.approval_status = "Approved"
    inv.approved_by = user.id
    inv.approved_at = now
    # CRITICAL ARCHITECTURE RULE: Confirmation does NOT mutate warehouse stock.
    # Stock inwarding is strictly owned by the GRN module upon receipt confirmation.
    if not inv.receiving_status or inv.receiving_status in ("Pending", "pending"):
        inv.receiving_status = "not_received"

    # Automatically create/link the corresponding Supplier Invoice
    if inv.supplier_id:
        supplier_invoice_service.auto_create_from_purchase(
            db=db,
            purchase=inv,
            org_id=org_id,
            user_id=user.id if user else None,
        )

    db.commit()
    db.refresh(inv)
    return inv


@router.post("/{id}/confirm", response_model=PurchaseOut)
def confirm_purchase(
    id: str,
    user: User = Depends(_approve),
    _unlocked: User = Depends(require_unlocked_org),
    db: Session = Depends(get_db),
) -> PurchaseInvoice:
    """Canonical route: Confirm purchase order (draft -> confirmed). NO stock movement."""
    org_id = _org_id(user)
    inv = _owned(db, id, org_id)
    return _do_confirm_purchase(inv, user, db)


@router.patch("/{id}/approve", response_model=PurchaseOut)
def approve_purchase(
    id: str,
    user: User = Depends(_approve),
    _unlocked: User = Depends(require_unlocked_org),
    db: Session = Depends(get_db),
) -> PurchaseInvoice:
    """Legacy alias route for confirm_purchase."""
    org_id = _org_id(user)
    inv = _owned(db, id, org_id)
    return _do_confirm_purchase(inv, user, db)


@router.post("/{id}/close", response_model=PurchaseOut)
def close_purchase(
    id: str,
    user: User = Depends(_edit),
    _unlocked: User = Depends(require_unlocked_org),
    db: Session = Depends(get_db),
) -> PurchaseInvoice:
    """Canonical route: Close purchase order (confirmed -> closed, allowed ONLY when fully_received)."""
    org_id = _org_id(user)
    inv = _owned(db, id, org_id)
    if inv.status != "confirmed":
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Only confirmed purchases can be closed (current status: '{inv.status}')",
        )
    if inv.receiving_status != "fully_received":
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Purchase cannot be closed until all goods are received.",
        )
    inv.status = "closed"
    db.commit()
    db.refresh(inv)
    return inv


@router.patch("/{id}/payment-status", response_model=PurchaseOut)
def set_payment_status(
    id: str,
    payload: PaymentStatusUpdate,
    user: User = Depends(_edit),
    _unlocked: User = Depends(require_unlocked_org),
    db: Session = Depends(get_db),
) -> PurchaseInvoice:
    """Record / update payment on a purchase -- through the supplier payment ledger.

    The purchase's amount paid is never written directly: it is derived from supplier payments
    allocated to its supplier invoices. `amount_paid` here is the new TOTAL the user says has
    been paid; the backend records one real Supplier Payment for the difference (allocated to
    the purchase's invoices, oldest first) and the summary follows from it. Lowering the total
    is refused -- void the supplier payment instead, which keeps the history auditable.
    """
    org_id = _org_id(user)
    inv = _owned(db, id, org_id)
    if payload.payment_status not in PAYMENT_STATUSES:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"payment_status must be one of {sorted(PAYMENT_STATUSES)}",
        )

    stored = (round(inv.amount_paid or 0.0, 2), inv.payment_status)
    supplier_payment_service.recalculate_purchase_payment(db, inv)
    paid_now = round(inv.amount_paid or 0.0, 2)
    if stored != (paid_now, inv.payment_status):
        # An older figure typed straight onto the purchase, with no supplier payment behind
        # it, is replaced by the ledger's -- and the replacement is logged, not silent.
        activity_service.record(
            db, org_id, user, "purchase", "Payment summary reconciled",
            f"Purchase {inv.purchase_number or inv.invoice_number}: stored {stored[0]} ({stored[1]}) -> "
            f"{paid_now} ({inv.payment_status}) from supplier payments",
        )
    payable = round(max((inv.total or 0.0) - (inv.return_amount or 0.0), 0.0), 2)
    if payload.amount_paid is not None:
        target = round(payload.amount_paid, 2)
    elif payload.payment_status == "paid":
        target = payable
    elif payload.payment_status == "unpaid":
        target = 0.0
    else:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="amount_paid is required to record a partial payment",
        )

    if target < paid_now - 0.005:
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"This purchase already has {paid_now} paid through supplier payments. To reduce it, "
                   "void the supplier payment (POST /supplier-payments/{payment_id}/void).",
        )
    if target > paid_now + 0.005:
        # A real supplier payment is created, so the same permission and plan feature apply as
        # for POST /supplier-payments.
        require_permission("supplier_payments", "create")(user=user, db=db)
        entitlement_service.check_entitlement(db, user.organization, "finance.supplier_payments")
        supplier_payment_service.pay_purchase(
            db, org_id, inv, round(target - paid_now, 2),
            payment_method=payload.payment_method, reference=payload.payment_reference, user_id=user.id,
        )

    inv = _owned(db, id, org_id)
    if payload.payment_method:
        inv.payment_method = payload.payment_method
    if payload.payment_reference:
        inv.payment_reference = payload.payment_reference
    supplier_payment_service.recalculate_purchase_payment(db, inv)
    db.commit()
    db.refresh(inv)
    return inv


def _do_cancel_purchase(inv: PurchaseInvoice, payload: CancelBody | None, user: User, db: Session) -> PurchaseInvoice:
    if inv.status == "cancelled":
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Already cancelled")
    if inv.status == "closed":
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Cannot cancel a closed purchase")

    # If goods have already been received, cancellation is blocked.
    if (inv.receiving_status in ("partially_received", "fully_received", "Partial", "Completed") and inv.stock_added) or any((item.received_qty or 0) > 0 for item in inv.items):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Cannot cancel purchase after goods have been received. Use Purchase Return instead.",
        )

    # CRITICAL ARCHITECTURE RULE: Cancellation does NOT reverse stock (confirmation never added stock).
    inv.status = "cancelled"
    inv.approval_status = "Rejected"
    if payload and payload.reason:
        inv.approval_remarks = payload.reason
    db.commit()
    db.refresh(inv)
    return inv


@router.post("/{id}/cancel", response_model=PurchaseOut)
def cancel_purchase_canonical(
    id: str,
    payload: CancelBody | None = None,
    user: User = Depends(_approve),
    _unlocked: User = Depends(require_unlocked_org),
    db: Session = Depends(get_db),
) -> PurchaseInvoice:
    """Canonical route: Cancel purchase order (draft or confirmed -> cancelled). NO stock movement."""
    org_id = _org_id(user)
    inv = _owned(db, id, org_id)
    return _do_cancel_purchase(inv, payload, user, db)


@router.patch("/{id}/cancel", response_model=PurchaseOut)
def cancel_purchase_legacy(
    id: str,
    payload: CancelBody | None = None,
    user: User = Depends(_approve),
    _unlocked: User = Depends(require_unlocked_org),
    db: Session = Depends(get_db),
) -> PurchaseInvoice:
    """Legacy alias route for cancel_purchase."""
    org_id = _org_id(user)
    inv = _owned(db, id, org_id)
    return _do_cancel_purchase(inv, payload, user, db)


@router.patch("/{id}/reject", response_model=PurchaseOut)
def reject_purchase(
    id: str,
    payload: CancelBody | None = None,
    user: User = Depends(_approve),
    _unlocked: User = Depends(require_unlocked_org),
    db: Session = Depends(get_db),
) -> PurchaseInvoice:
    """Legacy alias route for reject/cancel purchase."""
    org_id = _org_id(user)
    inv = _owned(db, id, org_id)
    return _do_cancel_purchase(inv, payload, user, db)


@router.post("/{id}/documents", response_model=PurchaseOut)
def upload_document(
    request: Request,
    id: str,
    file: UploadFile = File(...),
    user: User = Depends(_edit),
    _unlocked: User = Depends(require_unlocked_org),
    db: Session = Depends(get_db),
) -> PurchaseInvoice:
    """Attach a supporting document (invoice scan/photo — image or PDF, max 10 MB)."""
    inv = _owned(db, id, _org_id(user))
    doc_url, _ = save_upload(db, inv.organization_id, file, request)
    inv.attachment_url = doc_url
    inv.supplier_invoice_url = doc_url
    docs = list(inv.supporting_documents or [])
    docs.append({"name": file.filename or "Document", "url": doc_url})
    inv.supporting_documents = docs
    db.commit()
    db.refresh(inv)
    return inv


@router.post("/{id}/returns", response_model=PurchaseOut)
def purchase_return(
    id: str,
    payload: PurchaseReturnBody,
    user: User = Depends(_approve),
    _unlocked: User = Depends(require_unlocked_org),
    db: Session = Depends(get_db),
) -> PurchaseInvoice:
    """Return items to the supplier: creates a canonical PurchaseReturn, removes stock, and reduces the supplier's payable."""
    org_id = _org_id(user)
    inv = _owned(db, id, org_id)
    if inv.status not in ("approved", "confirmed"):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Only confirmed purchases can be returned")

    items_data = [
        {"product_id": ri.product_id, "variant_id": ri.variant_id, "quantity": ri.quantity}
        for ri in payload.items
    ]
    purchase_return_service.process_legacy_purchase_return(
        db, org_id, inv, items_data, payload.reason, user
    )
    db.refresh(inv)
    return inv


_PROTECTED_PURCHASE_STATUSES = ("approved", "confirmed", "closed")


def _validate_purchase_for_deletion(purchase: PurchaseInvoice) -> None:
    """Shared by single and bulk delete, so bulk can never be looser than single."""
    if purchase.status in _PROTECTED_PURCHASE_STATUSES:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Cancel a confirmed purchase before deleting",
        )


@router.post("/bulk-delete", response_model=BulkDeleteResult)
@router.delete("/bulk-delete", response_model=BulkDeleteResult)
def bulk_delete_purchases(

    payload: BulkDelete,
    user: User = Depends(_delete),
    _unlocked: User = Depends(require_unlocked_org),
    db: Session = Depends(get_db),
) -> BulkDeleteResult:
    """Permanently delete multiple purchase invoices atomically. An approved,
    confirmed, or closed invoice blocks the whole request, exactly as it would
    for a single delete.

    Registered *before* DELETE /{id} below: both are now the same HTTP method,
    and route matching follows registration order, so this literal path must
    be tried first or it would never be reached. (This router is mounted
    twice — under /purchase-invoices and /purchases — so this ordering
    applies identically on both paths.)
    """
    org_id = _org_id(user)
    unique_ids = list(dict.fromkeys(payload.ids))

    purchases = [_owned(db, pid, org_id) for pid in unique_ids]
    for purchase in purchases:
        _validate_purchase_for_deletion(purchase)

    for purchase in purchases:
        db.delete(purchase)
    db.commit()
    return BulkDeleteResult(deleted=len(purchases))


@router.delete("/{id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_purchase(
    id: str,
    user: User = Depends(_delete),
    _unlocked: User = Depends(require_unlocked_org),
    db: Session = Depends(get_db),
) -> None:
    inv = _owned(db, id, _org_id(user))
    _validate_purchase_for_deletion(inv)
    db.delete(inv)
    db.commit()
