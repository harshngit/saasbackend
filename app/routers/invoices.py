from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, Depends, HTTPException, Query, Response, status
from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.core import workflow
from app.core.deps import require_entitlement, require_permission, require_unlocked_org
from app.core.files import content_disposition, decode_data_url, document_filename, get_bytes
from app.core.sorting import apply_sorting
from app.models import (
    Customer,
    Delivery,
    Invoice,
    InvoiceItem,
    Product,
    ProductVariant,
    SalesOrder,
    StoredFile,
    User,
)
from app.services.tracking_service import TrackingError
from app.services import (
    gst_calc,
    lookup_service,
    numbering_service,
    payment_service,
    return_service,
    stock_service,
)
from app.core.pagination import paginate
from app.schemas.pagination import PaginatedResponse
from app.schemas.invoice import (
    CreditNoteBody,
    InvoiceCreate,
    InvoiceFromDelivery,
    InvoiceOut,
)
from app.schemas.payment_gateway import (
    InvoicePaymentLinkCreate,
    InvoicePaymentLinkOut,
)

router = APIRouter(
    prefix="/invoices",
    tags=["invoices"],
    dependencies=[Depends(require_entitlement("invoice.sales_invoices"))],
)
# "Invoice this order" reads better hanging off the order it belongs to, so the
# same handler is served at POST /orders/{order_id}/invoice as well.
orders_router = APIRouter(
    prefix="/orders",
    tags=["invoices"],
    dependencies=[Depends(require_entitlement("invoice.sales_invoices"))],
)

_view = require_permission("invoices", "view")
_create = require_permission("invoices", "create")
_edit = require_permission("invoices", "edit")
_approve = require_permission("invoices", "approve")

INVOICE_SORTABLE_FIELDS = {
    "invoice_number": Invoice.invoice_number,
    "customer": select(Customer.name).where(Customer.id == Invoice.customer_id).scalar_subquery(),
    "customer_name": select(Customer.name).where(Customer.id == Invoice.customer_id).scalar_subquery(),
    "invoice_date": Invoice.invoice_date,
    "date": Invoice.invoice_date,
    "due_date": Invoice.due_date,
    "total": Invoice.total,
    "total_amount": Invoice.total,
    "amount": Invoice.total,
    "amount_paid": Invoice.amount_paid,
    "outstanding_amount": (Invoice.total - Invoice.amount_paid),
    "outstanding": (Invoice.total - Invoice.amount_paid),
    "status": Invoice.status,
    "invoice_status": Invoice.invoice_status,
    "payment_status": Invoice.payment_status,
    "created_at": Invoice.created_at,
}


def _org_id(user: User) -> str:
    if not user.organization_id:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="No organization on this account")
    return user.organization_id


def _owned(db: Session, id: str, org_id: str) -> Invoice:
    """Accepts the UUID or the human-facing code (invoice_number, sales_id)."""
    record = lookup_service.by_id_or_code(
        db, Invoice, id, org_id, Invoice.invoice_number, Invoice.sales_id
    )
    if record is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Invoice not found")
    return record


def _hsn_for(db: Session, product_id: str | None) -> str | None:
    """The product's HSN/SAC, copied onto the line at invoicing time."""
    if not product_id:
        return None
    product = db.get(Product, product_id)
    return product.hsn_code if product else None


def _next_invoice_number(db: Session, org_id: str) -> str:
    # max+1, not count+1: counting reissues a number after any deletion.
    return numbering_service.next_number(db, org_id, Invoice.invoice_number, "IN")


def _due_date(order: SalesOrder | None, issued: datetime) -> datetime | None:
    """When payment falls due, from the order's agreed terms."""
    if order is None or order.payment_terms_days is None:
        return None
    return issued + timedelta(days=order.payment_terms_days)


def _billable_lines(db: Session, order: SalesOrder, delivery: Delivery | None) -> list[dict]:
    """What to bill: a delivery's delivered quantities, or the whole order as ordered.

    Rates, discounts and tax rates always come from the order line — the customer is
    billed what they agreed, at the quantity they actually received.
    """
    if delivery is None:
        return [
            {
                "order_item": item,
                "delivery_item_id": None,
                "quantity": item.quantity,
            }
            for item in order.items
        ]

    by_order_item = {item.id: item for item in order.items}
    lines = []
    for line in delivery.items:
        if not line.delivered_quantity:
            continue
        order_item = by_order_item.get(line.order_item_id)
        if order_item is None:
            continue
        already = sum(
            (row.quantity or 0)
            for row in db.query(InvoiceItem)
            .join(Invoice, InvoiceItem.invoice_id == Invoice.id)
            .filter(
                InvoiceItem.delivery_item_id == line.id,
                Invoice.is_credit_note.is_(False),
            )
        )
        outstanding = round((line.delivered_quantity or 0) - already, 3)
        if outstanding <= 0:
            continue
        lines.append(
            {"order_item": order_item, "delivery_item_id": line.id, "quantity": outstanding}
        )
    return lines


# Also exposed as POST /orders/{order_id}/invoice — the route decorator returns the
# function untouched, so stacking registers the one handler on both routers.
@orders_router.post("/{order_id}/invoice", response_model=InvoiceOut, status_code=status.HTTP_201_CREATED)
@router.post("/orders/{order_id}/invoice", response_model=InvoiceOut, status_code=status.HTTP_201_CREATED)
def generate_from_order(
    order_id: str,
    payload: InvoiceFromDelivery | None = None,
    user: User = Depends(_create),
    _unlocked: User = Depends(require_unlocked_org),
    db: Session = Depends(get_db),
    allow_upfront: bool = False,
) -> Invoice:
    """Invoice a sales order.

    Send `{"delivery_id": "del_001"}` and the invoice bills **what that delivery
    actually handed over** — 15 of 20 delivered means an invoice for 15 — at the rates,
    discounts and tax rates the order line agreed. Line by line it points back at the
    delivery item it bills, and a delivery already billed cannot be billed twice.

    Send no body to bill the whole order as ordered, which is what an order with no
    delivery behind it needs.

    For a delivered or part-delivered order: specify `delivery_id` to bill a specific
    delivery, or omit `delivery_id` once the order is fully delivered / collected to
    bill the aggregated order total.

    Tax comes from the snapshot on the order line — the line's own rate, else the
    product's. Nothing is hardcoded.
    """
    return invoice_order(db, user, order_id, payload, allow_upfront=allow_upfront)


def invoice_order(
    db: Session,
    user: User,
    order_id: str,
    payload: InvoiceFromDelivery | None = None,
    allow_upfront: bool = False,
    commit: bool = True,
) -> Invoice:
    """The work of POST /orders/{order_id}/invoice (see generate_from_order). With
    commit=False (order create, which commits once at its end) the invoice is only
    flushed, and is not re-read from the database."""
    org_id = _org_id(user)
    order = db.get(SalesOrder, order_id)
    if order is None or order.organization_id != org_id:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Sales order not found")

    # An active order can be billed; a cancelled or rejected one cannot.
    if order.status in ("cancelled", "rejected"):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Cannot invoice a '{order.status}' order",
        )

    delivery = None
    lines = None
    if payload is not None and payload.delivery_id:
        delivery = db.get(Delivery, payload.delivery_id)
        if delivery is None or delivery.organization_id != org_id:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="delivery_id is not a delivery in your firm",
            )
        if delivery.sales_order_id != order.id:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="That delivery belongs to a different order",
            )
        # An invoice for the whole order (no delivery_id: the one raised automatically
        # at order creation, or the aggregate one after full delivery) already bills
        # these goods. Its lines point at no delivery, so the per-delivery "already
        # invoiced" count below cannot see them; without this check the same goods
        # would be billed twice.
        whole_order = (
            db.query(Invoice)
            .filter(
                Invoice.order_id == order.id,
                Invoice.organization_id == org_id,
                Invoice.delivery_id.is_(None),
                Invoice.is_credit_note.is_(False),
            )
            .first()
        )
        if whole_order:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=(
                    f"This order is already invoiced as a whole ({whole_order.invoice_number}); "
                    f"a delivery-wise invoice would bill the same goods twice "
                    f"(Invoice ID: {whole_order.id})"
                ),
            )
        if delivery.delivered_total <= 0:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Nothing has been delivered on this delivery yet",
            )
        existing_del = (
            db.query(Invoice)
            .filter(
                Invoice.delivery_id == delivery.id,
                Invoice.organization_id == org_id,
                Invoice.is_credit_note.is_(False),
            )
            .first()
        )
        if existing_del:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"Invoice already exists for this delivery (Invoice ID: {existing_del.id})",
            )
    else:
        # No delivery_id provided. Check if an invoice already exists for this order.
        existing_ord = (
            db.query(Invoice)
            .filter(
                Invoice.order_id == order.id,
                Invoice.organization_id == org_id,
                Invoice.is_credit_note.is_(False),
            )
            .first()
        )
        if existing_ord:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"Invoice already exists for this order (Invoice ID: {existing_ord.id})",
            )

        total_delivered = sum(float(item.delivered_quantity or 0) for item in order.items)
        if total_delivered <= 0 and not allow_upfront:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="No delivered quantity is available for invoicing",
            )

        if (order.fulfilment_status == "delivered" or order.fulfilment_method == "pickup") and not allow_upfront:
            # Aggregate delivered qty across order items, subtract already invoiced qty
            agg_lines: list[dict] = []
            for item in order.items:
                delivered = float(item.delivered_quantity or 0)
                already = sum(
                    (row.quantity or 0)
                    for row in db.query(InvoiceItem).join(Invoice, InvoiceItem.invoice_id == Invoice.id)
                    .filter(
                        InvoiceItem.order_item_id == item.id,
                        Invoice.is_credit_note.is_(False),
                    )
                )
                outstanding = round(delivered - (already or 0), 3)
                if outstanding > 0:
                    agg_lines.append({"order_item": item, "delivery_item_id": None, "quantity": outstanding})
            if not agg_lines:
                detail = (
                    f"Invoice already exists for this order (Invoice ID: {existing_ord.id})"
                    if existing_ord
                    else "Everything delivered has already been invoiced"
                )
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail=detail,
                )
            lines = agg_lines
        else:
            lines = _billable_lines(db, order, None)

    if lines is None:
        lines = _billable_lines(db, order, delivery)
    if not lines:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Everything delivered on this delivery has already been invoiced",
        )

    issued = datetime.now(timezone.utc)
    # Load the order's products in one query; _hsn_for's db.get() below then reads them from
    # the session instead of one query per line. Kept in a local so they stay in the session.
    # (Already loaded by order create in the same request: then no query at all.)
    from app.services.order_service import _preload_products

    _products = _preload_products(db, [i.product_id for i in order.items])  # noqa: F841
    invoice = Invoice(
        organization_id=org_id,
        invoice_number=_next_invoice_number(db, org_id),
        order_id=order.id,
        delivery_id=delivery.id if delivery is not None else None,
        sales_id=numbering_service.next_number(db, org_id, Invoice.sales_id, "SALE"),
        customer_id=order.customer_id,
        invoice_date=issued,
        due_date=_due_date(order, issued),
        billing_address=order.customer.billing_address if order.customer else None,
        sales_type="Sales Order",
        sales_date=issued,
        sales_status="Confirmed",
        invoice_status="Issued",
        payment_status="Unpaid",
        status="unpaid",
        amount_paid=0.0,
        notes=order.notes,
        created_by=user.id,
    )

    # The order-level discount is split over the order's lines exactly as the order did
    # (gst_calc), so a line billed here carries its share -- also on a part delivery.
    order_shares = dict(zip(
        [it.id for it in order.items],
        gst_calc.split_discount([gst_calc.money(it.line_total) for it in order.items], order.discount or 0),
    ))
    subtotal = gst_calc.ZERO
    bill_discount = gst_calc.ZERO
    tax_total = gst_calc.ZERO
    whole_lines = True
    for line in lines:
        item = line["order_item"]
        quantity = line["quantity"]
        # Per-unit figures from the order line, applied to the billed quantity, so a
        # part delivery is billed proportionally rather than for the whole line.
        ordered = item.quantity or 1
        share = gst_calc.dec(quantity) / gst_calc.dec(ordered)
        whole_lines = whole_lines and share == 1
        discount = round((item.discount or 0) * float(share), 2)
        # line_total = value before tax (as on the order line); tax = the order line's
        # GST, already net of the order-level discount, for the quantity billed.
        value = gst_calc.money(gst_calc.dec(item.line_total) * share)
        bill_discount += gst_calc.money(order_shares.get(item.id, gst_calc.ZERO) * share)
        tax_amount = float(gst_calc.money(gst_calc.dec(item.tax_amount) * share))
        line_total = float(value)
        subtotal += value
        tax_total += gst_calc.dec(tax_amount)
        invoice.items.append(
            InvoiceItem(
                product_id=item.product_id,
                variant_id=item.variant_id,
                product_name=item.product_name,
                hsn_code=_hsn_for(db, item.product_id),
                quantity=quantity,
                unit_price=item.unit_price,
                discount=discount,
                tax=tax_amount,
                tax_amount=tax_amount,
                tax_rate=item.tax_rate,
                line_total=line_total,
                delivery_item_id=line["delivery_item_id"],
                order_item_id=item.id,
            )
        )

    if whole_lines and len(lines) == len(order.items):
        # Billing the whole order: carry the order's own totals, so an order-level
        # discount or a flat order-level tax is billed exactly as agreed.
        invoice.subtotal = order.subtotal
        invoice.discount = order.discount
        invoice.tax = order.tax
        invoice.total = order.total
    else:
        # Billing part of the order (one delivery, or what is left to bill): only the
        # lines handed over, each with its share of the order-level discount and its GST.
        invoice.subtotal = float(subtotal)
        invoice.discount = float(bill_discount)
        invoice.tax = float(tax_total)
        invoice.total = float(subtotal - bill_discount + tax_total)

    # The receivable starts here, not when the order was placed — an order is a
    # promise, an invoice is a bill. The direct-invoice route below does the same.
    if order.customer is not None:
        order.customer.total_billed = round(
            (order.customer.total_billed or 0) + invoice.total, 2
        )
        order.customer.recompute_outstanding()

    db.add(invoice)
    db.flush()
    try:
        from app.services import accounting_service
        accounting_service.post_operational_document(db, org_id, "invoice", invoice.id)
    except Exception as exc:
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to post invoice to general ledger: {exc}",
        ) from exc
    # Invoiced after the order was delivered: WhatsApp the invoice (after the commit).
    from app.services import whatsapp_service
    whatsapp_service.queue_invoice(db, order, invoice.id)
    if not commit:
        db.flush()
        return invoice
    db.commit()
    db.refresh(invoice)
    return invoice


@router.post("", response_model=InvoiceOut, status_code=status.HTTP_201_CREATED)
def create_direct_invoice(
    payload: InvoiceCreate,
    user: User = Depends(_create),
    _unlocked: User = Depends(require_unlocked_org),
    db: Session = Depends(get_db),
) -> Invoice:
    """Quick billing — the retail counter, a shop sale, an immediate sale.

    No sales order and no delivery: the goods leave the warehouse as the bill is
    raised, and the invoice, the stock movements and the payment all land in one
    transaction, so a failure anywhere leaves no half-finished sale behind.

    The buyer is either `customer_id` or a `walk_in_customer` block. A walk-in is
    snapshotted onto the invoice — no customer record is created, and an anonymous
    sale that is paid in full opens no receivable ledger at all.

    Tax is the line's `tax_rate` when given, else the product's own rate, so a counter
    sale is taxed exactly like an order for the same goods. Nothing is hardcoded.

    Send `payment` to settle it now and get back a paid invoice with its receipt
    recorded; leave it out for a credit sale, which stands unpaid as a receivable.
    """
    org_id = _org_id(user)

    customer = None
    if payload.customer_id:
        customer = db.get(Customer, payload.customer_id)
        if customer is None or customer.organization_id != org_id:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="customer_id is not a customer in your firm",
            )
    walk_in = payload.walk_in_customer
    if customer is None and walk_in is None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Send customer_id, or a walk_in_customer block for a counter sale",
        )

    warehouse = stock_service.owned_warehouse(db, payload.warehouse_id, org_id)
    if payload.warehouse_id and warehouse is None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="warehouse_id is not a warehouse in your firm",
        )
    if warehouse is None:
        warehouse = stock_service.default_warehouse(db, org_id)

    issued = payload.invoice_date or datetime.now(timezone.utc)
    invoice = Invoice(
        organization_id=org_id,
        invoice_number=_next_invoice_number(db, org_id),
        sales_id=numbering_service.next_number(db, org_id, Invoice.sales_id, "SALE"),
        customer_id=customer.id if customer is not None else None,
        walk_in_name=(walk_in.name if walk_in is not None else None),
        walk_in_phone=(walk_in.mobile_number if walk_in is not None else None),
        invoice_date=issued,
        # The sheet marks Billing Address "copied from related record at creation time".
        billing_address=payload.billing_address or (customer.billing_address if customer else None),
        sales_type=payload.sales_type or "Invoice",
        sales_date=payload.sales_date or issued,
        sales_status=payload.sales_status or "Confirmed",
        invoice_status=payload.invoice_status or "Issued",
        payment_status=payload.payment_status or "Unpaid",
        status="unpaid",
        discount=payload.discount,
        additional_charges=payload.additional_charges,
        round_off=payload.round_off,
        notes=payload.notes,
        eway_bill_number=payload.eway_bill_number,
        vehicle_number=payload.vehicle_number,
        created_by=user.id,
    )

    # One pass to resolve and price every line, so nothing moves until the whole
    # basket is known to be valid and in stock.
    lines: list[dict] = []
    priced: list[dict] = []
    subtotal = 0.0
    for entry in payload.items:
        product = db.get(Product, entry.product_id)
        if product is None or product.organization_id != org_id:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="An item's product is not in your firm",
            )
        variant = None
        if entry.variant_id:
            variant = db.get(ProductVariant, entry.variant_id)
            if variant is None or variant.product_id != product.id:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST, detail="An item's variant is invalid"
                )

        unit_price = entry.unit_price
        if unit_price is None:
            unit_price = (variant.price if variant is not None else None) or product.price or 0
        # The line's own rate, else the product's — never a hardcoded percentage.
        rate = entry.tax_rate if entry.tax_rate is not None else product.tax_rate
        # line_total = value before tax (a tax-inclusive price is taken apart); the GST is
        # set after the loop, once the bill-level discount is split over the lines.
        value, inclusive_tax = gst_calc.pre_tax_value(
            unit_price * entry.quantity - entry.discount, rate, gst_calc.effective_tax_inclusive(product, variant))
        line_total = float(value)
        tax_amount = 0.0
        priced.append({"value": value, "rate": rate, "inclusive_tax": inclusive_tax, "flat_tax": entry.tax})
        subtotal += line_total
        lines.append({
            "product": product, "variant": variant, "quantity": entry.quantity,
            "unit_price": unit_price, "discount": entry.discount, "line_total": line_total,
            "tax_rate": rate, "tax_amount": tax_amount,
            "batch_number": entry.batch_number, "serial_numbers": entry.serial_numbers,
        })

    # The bill-level discount is a discount before tax: split it over the lines, then GST
    # on what is left (gst_calc -- the same rule the order uses).
    taxed = gst_calc.tax_lines(priced, payload.discount or 0)
    for line, t in zip(lines, taxed):
        line["tax_amount"] = float(t.tax)
    line_tax_total = float(sum((t.tax for t in taxed), gst_calc.ZERO))

    wanted = [
        {"product_id": line["product"].id,
         "variant_id": line["variant"].id if line["variant"] is not None else None,
         "quantity": line["quantity"],
         "product_name": line["product"].name}
        for line in lines
    ]
    stock_service.lock_stock_items(db, org_id, warehouse.id, wanted)
    short = stock_service.shortages(db, warehouse.id, wanted)
    if short:
        detail = "; ".join(
            f"{row['product_name']}: {row['available_quantity']} available, "
            f"{row['required_quantity']} needed"
            for row in short
        )
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail=f"Not enough stock — {detail}"
        )

    for line in lines:
        variant = line["variant"]
        product = line["product"]
        try:
            _, tracked = stock_service.move_tracked(
                db, org_id, warehouse.id, product.id,
                variant.id if variant is not None else None,
                -line["quantity"],
                movement_type="sale_out",
                note=f"Direct Invoice {invoice.invoice_number}",
                created_by=user.id,
                batch={"batch_number": line["batch_number"]} if line["batch_number"] else None,
                serial_numbers=line["serial_numbers"],
            )
        except TrackingError as exc:
            db.rollback()
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
        invoice.items.append(
            InvoiceItem(
                batch_number=tracked["batch_number"],
                expiry_date=tracked["expiry_date"],
                serial_numbers=tracked["serial_numbers"] or None,
                product_id=product.id,
                variant_id=variant.id if variant is not None else None,
                product_name=product.line_item_name(variant),
                hsn_code=product.hsn_code,
                quantity=line["quantity"],
                unit_price=line["unit_price"],
                discount=line["discount"],
                tax=line["tax_amount"],
                tax_amount=line["tax_amount"],
                tax_rate=line["tax_rate"],
                line_total=line["line_total"],
            )
        )

    invoice.subtotal = round(subtotal, 2)
    # An order-level `tax` in the body is still honoured for older clients; otherwise
    # the tax is what the lines add up to.
    invoice.tax = round(payload.tax, 2) if payload.tax else round(line_tax_total, 2)
    invoice.total = round(
        invoice.subtotal
        - payload.discount
        + invoice.tax
        + (payload.additional_charges or 0)
        + (payload.round_off or 0),
        2,
    )

    # A named customer owes this from now on. An anonymous walk-in has no ledger to
    # open — the invoice itself carries whatever is unpaid.
    if customer is not None:
        customer.total_billed = round((customer.total_billed or 0) + invoice.total, 2)
        customer.recompute_outstanding()

    db.add(invoice)
    db.flush()

    try:
        from app.services import accounting_service
        accounting_service.post_operational_document(db, org_id, "invoice", invoice.id)
    except Exception as exc:
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to post invoice to general ledger: {exc}",
        ) from exc

    if payload.payment is not None:
        try:
            payment_service.record(
                db, org_id,
                customer=customer,
                invoice=invoice,
                amount=payload.payment.amount,
                payment_mode=payload.payment.payment_method,
                reference=payload.payment.transaction_reference,
                received_on=payload.payment.received_on,
                note=f"Counter payment against {invoice.invoice_number}",
                collected_by_user_id=user.id,
            )
        except ValueError as exc:
            # Nothing is committed yet, so a bad payment takes the whole sale with it
            # rather than leaving a billed-but-unsold invoice behind.
            db.rollback()
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc

    db.commit()
    db.refresh(invoice)
    return invoice


@router.get("", response_model=PaginatedResponse[InvoiceOut])
def list_invoices(
    user: User = Depends(_view),
    customer_id: str | None = Query(default=None),
    order_id: str | None = Query(default=None),
    status_filter: str | None = Query(default=None, alias="status"),
    search: str | None = Query(default=None, description="matches invoice_number"),
    page: int = Query(default=1, ge=1, description="Page number (1-indexed)"),
    page_size: int = Query(default=10, ge=1, le=100, description="Items per page (default 10)"),
    sort_by: str | None = Query(default=None, description="Field to sort by"),
    sort_order: str = Query(default="asc", description="Sort order: asc or desc"),
    db: Session = Depends(get_db),
) -> PaginatedResponse[InvoiceOut]:
    org_id = _org_id(user)
    q = db.query(Invoice).filter(Invoice.organization_id == org_id)
    if customer_id:
        q = q.filter(Invoice.customer_id == customer_id)
    if order_id:
        q = q.filter(Invoice.order_id == order_id)
    if status_filter:
        q = q.filter(Invoice.status == status_filter)
    if search:
        q = q.filter(Invoice.invoice_number.ilike(f"%{search}%"))

    q = apply_sorting(
        q,
        sort_by=sort_by,
        sort_order=sort_order,
        sortable_fields=INVOICE_SORTABLE_FIELDS,
        default_order=[Invoice.created_at.desc(), Invoice.id.desc()],
        secondary_key=Invoice.id.desc(),
    )
    items, total, page, page_size, total_pages = paginate(q, page=page, page_size=page_size)
    _set_display_outstanding(db, org_id, items)
    return PaginatedResponse(
        items=[InvoiceOut.model_validate(inv) for inv in items],
        total=total,
        page=page,
        page_size=page_size,
        total_pages=total_pages,
    )


@router.get("/{id}", response_model=InvoiceOut)
def get_invoice(id: str, user: User = Depends(_view), db: Session = Depends(get_db)) -> Invoice:
    from app.models import InvoicePaymentLink

    org_id = _org_id(user)
    invoice = _owned(db, id, org_id)

    latest_link = (
        db.query(InvoicePaymentLink)
        .filter(
            InvoicePaymentLink.invoice_id == invoice.id,
            InvoicePaymentLink.organization_id == org_id,
        )
        .order_by(InvoicePaymentLink.created_at.desc())
        .first()
    )
    if latest_link:
        invoice.has_active_payment_link = latest_link.status in ("created", "partially_paid")
        invoice.payment_link_url = latest_link.short_url if invoice.has_active_payment_link else None
        invoice.payment_link_status = latest_link.status
    else:
        invoice.has_active_payment_link = False
        invoice.payment_link_url = None
        invoice.payment_link_status = None

    _set_display_outstanding(db, org_id, [invoice])
    return invoice


def _set_display_outstanding(db: Session, org_id: str, invoices: list[Invoice]) -> None:
    """Display only: each invoice's due after the customer's credit notes and unattached
    credit, applied oldest invoice first (credit_display_service). Nothing is written."""
    from app.services import credit_display_service

    rows = [i for i in invoices if not i.is_credit_note]
    credit = credit_display_service.views(db, org_id, {i.customer_id for i in rows}, [i.customer for i in rows])
    for inv in invoices:
        view = credit.get(inv.customer_id) if not inv.is_credit_note else None
        shown = view.due_for_invoice(inv) if view is not None else None
        if shown is not None:
            inv.display_outstanding = shown


def _resolve_file_reference(db: Session, org_id: str, reference: str | None) -> bytes | None:
    """Resolve a file reference (URL, file ID, or data: URL) to raw bytes.

    Strict multi-tenant security: only files belonging to `org_id` are resolved.
    """
    if not reference:
        return None
    ref_str = str(reference).strip()
    if not ref_str:
        return None
    if ref_str.startswith("data:"):
        decoded = decode_data_url(ref_str)
        return decoded[0] if decoded else None
    file_id = ref_str.rstrip("/").rsplit("/", 1)[-1]
    stored = db.get(StoredFile, file_id)
    if stored is None or (stored.organization_id and stored.organization_id != org_id):
        return None
    try:
        return get_bytes(stored)  # DB-backed or R2-backed — see app/core/files.py
    except ValueError:
        return None


def _branding_file(db: Session, org_id: str, settings: dict, key: str) -> bytes | None:
    """The bytes behind a branding file id — the firm's logo or its signature.

    The setting holds whatever `POST /files/upload` handed back, so both a bare file id
    and a full `/files/{id}` URL resolve. Another firm's file never does.
    """
    reference = (settings.get("branding") or {}).get(key)
    return _resolve_file_reference(db, org_id, reference)


def _resolve_logo_file(db: Session, org_id: str, org, settings: dict) -> bytes | None:
    """Resolve the firm's logo bytes: explicit invoice template setting first, then org logo."""
    # 1. Template override
    ref = (settings.get("branding") or {}).get("logo_file_id")
    if ref:
        data = _resolve_file_reference(db, org_id, ref)
        if data is not None:
            return data
    # 2. Company Settings fallback
    if org is not None:
        for candidate in (getattr(org, "logo_url", None), getattr(org, "company_logo", None)):
            if candidate:
                data = _resolve_file_reference(db, org_id, candidate)
                if data is not None:
                    return data
    return None


def _resolve_signature_file(db: Session, org_id: str, org, settings: dict) -> bytes | None:
    """Resolve the authorized signature bytes: explicit invoice template setting first, then org signature."""
    # 1. Template override
    ref = (settings.get("branding") or {}).get("signature_file_id")
    if ref:
        data = _resolve_file_reference(db, org_id, ref)
        if data is not None:
            return data
    # 2. Company Settings fallback
    if org is not None:
        for candidate in (
            getattr(org, "signature_url", None),
            getattr(org, "auth_person_signature_url", None),
            getattr(org, "authorized_signature", None),
        ):
            if candidate:
                data = _resolve_file_reference(db, org_id, candidate)
                if data is not None:
                    return data
    return None


def _resolve_qr_file(db: Session, org_id: str, org, settings: dict) -> bytes | None:
    """Resolve the payment QR code image bytes if show_upi_qr is enabled:
    explicit invoice template setting first, then org payment QR."""
    fields = settings.get("fields") or {}
    payment_cfg = settings.get("payment_details") or {}
    if not fields.get("show_upi_qr", True) or not payment_cfg.get("show_upi_qr", True):
        return None
    # 1. Template override
    ref = (settings.get("branding") or {}).get("payment_qr_file_id")
    if ref:
        data = _resolve_file_reference(db, org_id, ref)
        if data is not None:
            return data
    # 2. Company Settings fallback
    if org is not None:
        for candidate in (
            getattr(org, "payment_qr_url", None),
            getattr(org, "google_pay_phonepe_paytm_qr_code", None),
        ):
            if candidate:
                data = _resolve_file_reference(db, org_id, candidate)
                if data is not None:
                    return data
    return None


def _resolve_stamp_file(db: Session, org_id: str, org, settings: dict | None = None) -> bytes | None:
    """Resolve the company stamp/seal bytes: explicit invoice template setting first, then org stamp."""
    # 1. Template override
    if settings:
        ref = (settings.get("branding") or {}).get("stamp_file_id")
        if ref:
            data = _resolve_file_reference(db, org_id, ref)
            if data is not None:
                return data
    # 2. Company Settings fallback
    if org is not None:
        candidate = getattr(org, "stamp_url", None)
        if candidate:
            return _resolve_file_reference(db, org_id, candidate)
    return None


def _resolve_letterhead_file(db: Session, org_id: str, org) -> bytes | None:
    """Resolve the company letterhead bytes directly from Organization.letterhead_url."""
    if org is not None:
        candidate = getattr(org, "letterhead_url", None)
        if candidate:
            return _resolve_file_reference(db, org_id, candidate)
    return None


def _with_pdf_overrides(
    settings: dict, template_variant: str | None, thermal_layout: str | None
) -> dict:
    """A copy of the firm's invoice settings with this download's theme override
    applied. The stored settings are never touched."""
    variant = (template_variant or "").strip().lower() or None
    layout = (thermal_layout or "").strip().lower() or None
    if variant and layout:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Send template_variant or thermal_layout, not both",
        )
    if variant:
        theme = workflow.REGULAR_THEMES_BY_ID.get(variant)
        if theme is None:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail=f"Unknown template_variant '{template_variant}'",
            )
        paper = settings.get("paper_size")
        return {
            **settings,
            "template": theme["base_template"],
            "template_variant": variant,
            "paper_size": "A4" if str(paper or "").lower() == "thermal" else paper,
        }
    if layout:
        if layout not in workflow.THERMAL_LAYOUTS:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail=f"Unknown thermal_layout '{thermal_layout}'",
            )
        return {
            **settings,
            "template": "thermal",
            "thermal_print": {**(settings.get("thermal_print") or {}), "layout": layout},
        }
    return settings


def invoice_pdf_bytes(db: Session, org, invoice: Invoice, settings: dict | None = None,  # noqa: ANN001
                      format: str = "detailed") -> bytes:
    """The invoice PDF exactly as GET /invoices/{id}/pdf builds it: the firm's own invoice
    settings (template, logo, signature, QR, stamp, letterhead) and the item images.
    Also used for the invoice sent on WhatsApp when an order is delivered."""
    from app.core.pdf_docs import invoice_detailed_pdf, invoice_simple_pdf  # lazy: fpdf is only loaded when a PDF is actually built

    org_id = org.id
    settings = settings if settings is not None else workflow.invoice_settings(org)
    builder = invoice_simple_pdf if format == "simple" else invoice_detailed_pdf

    item_images: dict[str, bytes] = {}
    for itm in invoice.items:
        img_url = itm.product_image_url
        if img_url:
            data = _resolve_file_reference(db, org_id, img_url)
            if data is not None:
                item_images[itm.id] = data

    return builder(
        org,
        invoice.customer,
        invoice,
        settings,
        logo=_resolve_logo_file(db, org_id, org, settings),
        signature=_resolve_signature_file(db, org_id, org, settings),
        qr=_resolve_qr_file(db, org_id, org, settings),
        stamp=_resolve_stamp_file(db, org_id, org, settings),
        letterhead=_resolve_letterhead_file(db, org_id, org),
        item_images=item_images,
    )


@router.get("/{id}/pdf")
def download_invoice_pdf(
    id: str,
    user: User = Depends(_view),
    format: str = Query(
        default="detailed",
        pattern="^(simple|detailed)$",
        description="`detailed` is the full tax invoice; `simple` is the short customer copy",
    ),
    template_variant: str | None = Query(
        default=None,
        description="This download only: a regular theme id from GET /invoice-templates. Not saved.",
    ),
    thermal_layout: str | None = Query(
        default=None,
        description="This download only: print as a thermal receipt in this thermal theme. Not saved.",
    ),
    db: Session = Depends(get_db),
) -> Response:
    """Download the invoice as a PDF — one record, two formats.

    `format=detailed` prints the statutory tax invoice: company and customer GSTIN,
    billing and shipping address, HSN/SAC, the tax rate and amount per line,
    discount, additional charges, round off, bank and UPI details, terms and a
    signature line.

    `format=simple` prints the short copy for the customer: items, quantity, amount,
    total, what is paid, the balance due, the due date and the payment status.

    Both are rendered from the firm's own `GET /invoice-settings`: its **template**
    (classic, modern, compact or thermal, which changes the type, the ruling and whether
    the title sits in a band of the brand colour), its paper size, its brand colour, its
    uploaded logo and signature, its terms, notes and footer, and the fifteen show/hide
    field toggles. A field the firm has switched off does not print, so nothing here is
    hardcoded.
    """
    org_id = _org_id(user)
    invoice = _owned(db, id, org_id)
    settings = _with_pdf_overrides(
        workflow.invoice_settings(user.organization), template_variant, thermal_layout
    )
    pdf_bytes = invoice_pdf_bytes(db, user.organization, invoice, settings, format)

    return Response(
        content=pdf_bytes,
        media_type="application/pdf",
        headers={
            "Content-Disposition": content_disposition(
                document_filename(f"invoice-{invoice.invoice_number}-{format}.pdf"), "attachment")
        },
    )


@router.post("/{id}/credit-note", response_model=InvoiceOut)
def create_credit_note(
    id: str,
    payload: CreditNoteBody,
    user: User = Depends(_approve),
    _unlocked: User = Depends(require_unlocked_org),
    db: Session = Depends(get_db),
) -> Invoice:
    """Credit an invoice straight away — the shortcut for goods already back in hand.

    This raises a **credit note of its own**, against this invoice: the original bill
    stays on the account as the debit it always was, and the credit note is the entry
    that cancels it. The customer's outstanding balance falls by the credited amount,
    and the goods go back into the warehouse.

    Send `items` to credit part of the invoice, or nothing to credit all of it. Because
    the goods are taken as saleable here, they re-enter stock; a return whose condition
    still has to be checked belongs on POST /sales-returns instead, which restocks only
    what someone has confirmed is fit to sell.
    """
    org_id = _org_id(user)
    invoice = _owned(db, id, org_id)

    if invoice.is_credit_note:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="That is already a credit note",
        )
    already = return_service.credited_against(db, invoice.id)
    if already + 0.01 >= (invoice.total or 0):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail="Invoice is already fully credited"
        )

    warehouse = stock_service.default_warehouse(db, org_id)

    lines = []
    for item in invoice.items:
        quantity = item.quantity
        if payload.items:
            match = next(
                (
                    row for row in payload.items
                    if row.product_id == item.product_id and row.variant_id == item.variant_id
                ),
                None,
            )
            quantity = match.quantity if match else 0
        if quantity <= 0:
            continue

        if item.product_id:
            # Back into the warehouse the goods left, through the one stock path, so the
            # warehouse row, the catalog counter and the movement ledger stay in step.
            stock_service.adjust_on_hand(
                db, org_id, warehouse.id, item.product_id, item.variant_id, quantity,
                movement_type="sales_return",
                note=f"Credit Note for {invoice.invoice_number}",
                created_by=user.id,
            )

        share = quantity / (item.quantity or 1)
        lines.append({
            "product_id": item.product_id,
            "variant_id": item.variant_id,
            "product_name": item.product_name,
            "hsn_code": item.hsn_code,
            "quantity": quantity,
            "unit_price": item.unit_price,
            "tax_rate": item.tax_rate,
            "line_total": round((item.line_total or 0) * share, 2),
        })

    if not lines:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="None of those items are on this invoice",
        )

    note = return_service.credit_note(
        db, org_id, invoice=invoice, lines=lines,
        reason=payload.reason, created_by=user.id,
    )
    db.commit()
    db.refresh(note)
    return note


# ---------------------- Razorpay Invoice Payment Links ----------------------


@router.post("/{id}/payment-link", dependencies=[Depends(require_unlocked_org)], response_model=InvoicePaymentLinkOut, status_code=status.HTTP_201_CREATED)
def create_invoice_payment_link(
    id: str,
    payload: InvoicePaymentLinkCreate = InvoicePaymentLinkCreate(),
    user: User = Depends(_create),
    db: Session = Depends(get_db),
) -> InvoicePaymentLinkOut:
    """Create or renew a Razorpay Payment Link for an invoice."""
    from app.services import invoice_payment_link_service

    org_id = _org_id(user)
    invoice = _owned(db, id, org_id)
    link = invoice_payment_link_service.create_payment_link(db, org_id, user, invoice, payload)
    return invoice_payment_link_service.to_payment_link_out(link)


@router.get("/{id}/payment-links", response_model=list[InvoicePaymentLinkOut])
def list_invoice_payment_links(
    id: str,
    user: User = Depends(_view),
    db: Session = Depends(get_db),
) -> list[InvoicePaymentLinkOut]:
    """List payment links generated for an invoice."""
    from app.services import invoice_payment_link_service

    org_id = _org_id(user)
    invoice = _owned(db, id, org_id)
    links = invoice_payment_link_service.list_invoice_payment_links(db, org_id, invoice.id)
    return [invoice_payment_link_service.to_payment_link_out(l) for l in links]


@router.post("/{id}/payment-links/{link_id}/cancel", dependencies=[Depends(require_unlocked_org)], response_model=InvoicePaymentLinkOut)
def cancel_invoice_payment_link(
    id: str,
    link_id: str,
    user: User = Depends(_edit),
    db: Session = Depends(get_db),
) -> InvoicePaymentLinkOut:
    """Cancel an unpaid active payment link."""
    from app.services import invoice_payment_link_service

    org_id = _org_id(user)
    invoice = _owned(db, id, org_id)
    link = invoice_payment_link_service.cancel_payment_link(db, org_id, invoice, link_id)
    return invoice_payment_link_service.to_payment_link_out(link)


@router.get("/{id}/payment-links/{link_id}/refresh", response_model=InvoicePaymentLinkOut)
def refresh_invoice_payment_link(
    id: str,
    link_id: str,
    user: User = Depends(_view),
    db: Session = Depends(get_db),
) -> InvoicePaymentLinkOut:
    """Fetch latest payment link status from Razorpay and reconcile locally."""
    from app.services import invoice_payment_link_service

    org_id = _org_id(user)
    invoice = _owned(db, id, org_id)
    link = invoice_payment_link_service.refresh_payment_link(db, org_id, invoice, link_id)
    return invoice_payment_link_service.to_payment_link_out(link)

