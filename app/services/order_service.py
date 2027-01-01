"""Placing a sales order — the one path, wherever the order comes from.

`POST /orders` and `POST /quotations/{id}/convert-to-order` both land here, so a
converted quotation is validated, priced, reserved and placed exactly like an order
typed in by hand. Anything that changes about placing an order changes in one place.

The flow, and what it deliberately does not do:

    validate customer, products, warehouse
      → check available stock (unless the firm allows backorders)
      → create the order and its items, each snapshotting its own tax rate
      → status = draft (created) -> confirmed (on POST /orders/{id}/confirm)

No warehouse deduction: on-hand only moves when a vehicle is loaded. No receivable:
that starts at the invoice.
"""

from datetime import datetime, timezone

from fastapi import HTTPException, status
from sqlalchemy import func
from sqlalchemy.orm import Session

from app.core import scoping, workflow
from app.core.realtime import queue_event
from app.models import Customer, Delivery, Invoice, Organization, Product, ProductVariant, SalesOrder, SalesOrderItem, User
from app.schemas.sales_order import OrderUpdate
from app.core import notification_types as nt
from app.services import entitlement_service, gst_calc, notification_service, numbering_service, stock_service


class OrderLine:
    """One line to place, however the caller described it."""

    __slots__ = (
        "product_id",
        "variant_id",
        "quantity",
        "unit_price",
        "discount",
        "discount_percent",
        "tax_rate",
        "uom",
        "cost_price",
    )

    def __init__(
        self,
        product_id: str,
        quantity: float,
        variant_id: str | None = None,
        unit_price: float | None = None,
        discount: float = 0,
        discount_percent: float | None = 0,
        tax_rate: float | None = None,
        uom: str | None = None,
        cost_price: float | None = None,
    ) -> None:
        self.product_id = product_id
        self.variant_id = variant_id
        self.quantity = quantity
        self.unit_price = unit_price
        self.discount = discount or 0
        self.discount_percent = discount_percent or 0
        self.tax_rate = tax_rate
        self.uom = uom
        self.cost_price = cost_price


def stored_line_pricing(item) -> dict:  # noqa: ANN001
    """An order line's pricing input for gst_calc, read back from what was stored.

    `line_total` is the line's value before tax. When it is below the amount entered on
    the line (price x qty - line discount), the price was tax-inclusive and the difference
    is the GST that price contained -- so it is recovered exactly, not recomputed."""
    value = gst_calc.money(item.line_total)
    entered = gst_calc.money((item.unit_price or 0) * (item.quantity or 0) - (item.discount or 0))
    rate = item.tax_rate
    inclusive_tax = entered - value if (rate and entered > value) else None
    return {"value": value, "rate": rate, "inclusive_tax": inclusive_tax}


def check_order_discount(subtotal: float, discount) -> None:  # noqa: ANN001
    """Client points 1229, item 1: an order-level discount must be less than the subtotal.
    422 DISCOUNT_TOO_HIGH when the subtotal is above 0 and the discount is as big or bigger
    (it would make the order free or negative). 0 / no discount, or a subtotal of 0, pass."""
    subtotal = round(float(subtotal or 0), 2)
    discount = round(float(discount or 0), 2)
    if subtotal > 0 and discount > 0 and discount >= subtotal:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail={
                "code": "DISCOUNT_TOO_HIGH",
                "message": (f"The discount ({discount:.2f}) must be less than the order subtotal "
                            f"({subtotal:.2f})."),
                "subtotal": subtotal,
                "discount": discount,
            },
        )


def check_line_discount(product_name: str, gross: float, disc_amount: float) -> None:
    """A line's own discount may bring the line to 0 (e.g. 100 %), never below: a fixed
    discount above the line amount made a negative line, negative tax and could make the
    whole order negative. 422 LINE_DISCOUNT_TOO_HIGH."""
    gross = round(float(gross or 0), 2)
    disc_amount = round(float(disc_amount or 0), 2)
    if disc_amount > gross:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail={
                "code": "LINE_DISCOUNT_TOO_HIGH",
                "message": (f"The discount on {product_name} ({disc_amount:.2f}) is more than the line "
                            f"amount ({gross:.2f})."),
                "line_amount": gross,
                "discount": disc_amount,
            },
        )


def apply_line_tax(items, priced: list[dict], order_discount) -> float:  # noqa: ANN001
    """Split the order-level discount over the lines and set each line's GST on what is
    left. Returns the order's total line tax."""
    taxed = gst_calc.tax_lines(priced, order_discount or 0)
    for item, line in zip(items, taxed):
        item.tax_amount = float(line.tax)
    return float(sum((line.tax for line in taxed), gst_calc.ZERO))


def next_order_number(db: Session, org_id: str) -> str:
    # max+1, not count+1: counting reissues a number after any deletion.
    return numbering_service.next_number(db, org_id, SalesOrder.order_number, "SO")


def credit_warning(
    db: Session, customer: Customer, order_total: float, action: str = "warn"
) -> str | None:
    """Whether this order takes the customer past their credit limit.
    Returns a warning string when limit is exceeded (standard non-blocking behavior)."""
    limit = customer.credit_limit or 0
    if action == "ignore" or limit <= 0:
        return None
    projected = round((customer.outstanding_balance or 0) + order_total, 2)
    if projected <= limit:
        return None
    message = (
        f"{customer.name} would be at Rs {projected:,.2f} against a credit limit of "
        f"Rs {limit:,.2f}"
    )
    if action == "block":
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=message)
    return message



def _preload_products(db: Session, product_ids) -> list:  # noqa: ANN001
    """Load the order's products in one query, so the per-line db.get(Product, ...)
    below is answered from the session instead of one query per line. Products this
    request already loaded this way are not queried again (order create preloads the same
    products when placing, confirming and invoicing). They are kept in `db.info` because
    the session itself holds loaded objects only weakly; the session lives for one request."""
    ids = {pid for pid in product_ids if pid}
    kept: dict = db.info.setdefault("preloaded_products", {})
    missing = ids - kept.keys()
    if missing:
        for product in db.query(Product).filter(Product.id.in_(missing)):
            kept[product.id] = product
    return [kept[pid] for pid in ids if pid in kept]

def check_customer_in_partner_list(db: Session, user: User, customer: Customer) -> None:
    """Sushil (1229, item 6): a Delivery Partner whose role sees only its own records may
    create orders only for the customers in his own list -- the same rule his customer list
    uses (app.core.partner_scope.customer_condition: assigned to him, which includes the
    ones he created, or on a delivery / order of his). Collect Payment customers can be
    collected from, never ordered for. Admins, Accountants, other roles and partners with
    Admin Access are not limited. 403 CUSTOMER_NOT_IN_YOUR_LIST."""
    from app.core import partner_scope
    if partner_scope.applies(db, user) and not partner_scope.sees_customer(db, user, customer):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail={
            "code": "CUSTOMER_NOT_IN_YOUR_LIST",
            "message": "You can create orders only for customers in your own list."})


def place_order(
    db: Session,
    user: User,
    customer: Customer,
    lines: list[OrderLine],
    warehouse_id: str | None = None,
    order_date: datetime | None = None,
    delivery_date: datetime | None = None,
    fulfilment_method: str | None = None,
    payment_type: str | None = None,
    payment_terms_days: int | None = None,
    salesperson_id: str | None = None,
    quotation_id: str | None = None,
    source: str = "office",
    order_level_discount: float = 0,
    order_level_tax: float = 0,
    notes: str | None = None,
    order_status_label: str | None = None,
    create_as_draft: bool = False,
    billing_address: str | None = None,
    shipping_address: str | None = None,
    delivery_address: str | None = None,
    payment_terms: str | None = None,
    delivery_terms: str | None = None,
    currency: str | None = "INR",
    customer_po_number: str | None = None,
) -> tuple[SalesOrder, list[str]]:
    """Validate, price, reserve and place. Returns the order and any warnings.

    If `create_as_draft` is True this creates a draft order: products and prices
    are validated and snapshot, but no stock shortage check or reservation is
    performed, no credit warnings generated and no admin notification sent.

    Does not commit — the caller owns the transaction, so converting a quotation can
    mark it converted in the same one.
    """
    org_id = customer.organization_id
    org = getattr(user, "organization", None) or db.get(Organization, org_id)

    # Every order route (POST /orders, create-and-deliver, quotation conversion, import).
    check_customer_in_partner_list(db, user, customer)

    entitlement_service.check_entitlement(db, org, "sales.orders")

    now = datetime.now(timezone.utc)
    month_start = datetime(now.year, now.month, 1, 0, 0, 0, tzinfo=timezone.utc)
    if now.month == 12:
        next_month_start = datetime(now.year + 1, 1, 1, 0, 0, 0, tzinfo=timezone.utc)
    else:
        next_month_start = datetime(now.year, now.month + 1, 1, 0, 0, 0, tzinfo=timezone.utc)

    order_ts = func.coalesce(SalesOrder.order_date, SalesOrder.created_at)
    current_month_count = (
        db.query(SalesOrder)
        .filter(
            SalesOrder.organization_id == org_id,
            order_ts >= month_start,
            order_ts < next_month_start,
        )
        .count()
    )
    entitlement_service.check_limit(db, org, "max_orders", current_month_count)

    warehouse = stock_service.owned_warehouse(db, warehouse_id, org_id)
    if warehouse is None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="warehouse_id is not a warehouse in your firm",
        )

    number = next_order_number(db, org_id)
    resolved_shipping = shipping_address or delivery_address
    resolved_source = source
    if quotation_id and source in ("office", "direct"):
        resolved_source = "quotation"
    elif not quotation_id and source == "office":
        resolved_source = "direct"

    order = SalesOrder(
        organization_id=org_id,
        order_number=number,
        # The sheet calls it Sales Order Number; same value, kept in its own column
        # so either name works.
        sales_order_number=number,
        customer_id=customer.id,
        order_date=order_date or datetime.now(timezone.utc),
        salesperson_id=salesperson_id,
        order_status=order_status_label or "Draft",
        # If creating as a draft, set the lifecycle to draft and do not reserve.
        # Otherwise preserve existing behaviour: placed or awaiting_approval.
        status="draft" if create_as_draft else "placed",
        fulfilment_status="not_started",
        warehouse_id=warehouse.id,
        quotation_id=quotation_id,
        customer_po_number=customer_po_number,
        delivery_date=delivery_date,
        fulfilment_method=fulfilment_method,
        payment_type=payment_type,
        payment_terms_days=payment_terms_days,
        source=resolved_source,
        created_by=user.id,
        discount=order_level_discount,
        notes=notes,
        billing_address=billing_address,
        shipping_address=resolved_shipping,
        delivery_address=resolved_shipping,
        payment_terms=payment_terms,
        delivery_terms=delivery_terms,
        currency=currency or "INR",
    )

    subtotal = 0.0
    priced: list[dict] = []
    wanted: list[dict] = []
    _products = _preload_products(db, [line.product_id for line in lines])  # noqa: F841 (kept so the session holds them)
    for line in lines:
        product = db.get(Product, line.product_id)
        if product is None or product.organization_id != org_id:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="An item's product is not in your firm",
            )
        variant = None
        if line.variant_id:
            variant = db.get(ProductVariant, line.variant_id)
            if variant is None or variant.product_id != product.id:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST, detail="An item's variant is invalid"
                )
        unit_price = (
            line.unit_price
            if line.unit_price is not None
            else (variant.price if variant else product.price)
        )
        gross = unit_price * line.quantity
        disc_amount = line.discount or 0
        disc_pct = getattr(line, "discount_percent", None) or 0
        if disc_amount == 0 and disc_pct > 0:
            disc_amount = round(gross * disc_pct / 100, 2)
        check_line_discount(product.name, gross, disc_amount)
        # The line's own rate, else the product's. Never a hardcoded figure — an
        # invoice raised later bills this snapshot.
        rate = line.tax_rate if line.tax_rate is not None else product.tax_rate
        # line_total is the line's value BEFORE tax (a tax-inclusive price is taken apart);
        # tax_amount is set below, once the order-level discount is split over the lines.
        value, inclusive_tax = gst_calc.pre_tax_value(
            gross - disc_amount, rate, gst_calc.effective_tax_inclusive(product, variant))
        line_total = float(value)
        tax_amount = 0.0
        priced.append({"value": value, "rate": rate, "inclusive_tax": inclusive_tax})
        subtotal += line_total
        cost_price = (
            line.cost_price
            if getattr(line, "cost_price", None) is not None
            else (product.pricing.purchase_price if product.pricing else 0.0)
        )
        uom = getattr(line, "uom", None) or product.uom
        order.items.append(
            SalesOrderItem(
                product_id=product.id,
                variant_id=line.variant_id,
                product_name=product.line_item_name(variant),
                quantity=line.quantity,
                unit_price=unit_price,
                discount=disc_amount,
                discount_percent=disc_pct,
                cost_price=cost_price,
                uom=uom,
                tax_rate=rate,
                tax_amount=tax_amount,
                line_total=line_total,
            )
        )
        wanted.append(
            {
                "product_id": product.id,
                "variant_id": line.variant_id,
                "quantity": line.quantity,
                "product_name": product.name,
            }
        )

    # Refused before any stock is locked or anything is written.
    check_order_discount(subtotal, order_level_discount)

    # Can the warehouse actually cover it? When creating a draft we skip this
    # check; it will run at confirm time.
    if not create_as_draft and warehouse.id and wanted:
        stock_service.lock_stock_items(db, org_id, warehouse.id, wanted)
        short = stock_service.shortages(db, warehouse.id, wanted)
        if short:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail={"error": "INSUFFICIENT_STOCK", "shortages": short},
            )

    order.subtotal = round(subtotal, 2)
    line_tax = apply_line_tax(order.items, priced, order_level_discount)
    # An order-level tax overrides the per-line total when one is sent, so callers
    # written against the old flat `tax` field keep working.
    order.tax = order_level_tax if order_level_tax else line_tax
    order.total = round(order.subtotal - order_level_discount + order.tax, 2)

    warnings = []
    # Credit warnings are deferred for drafts until confirm time.
    if not create_as_draft:
        credit = credit_warning(db, customer, order.total)
        if credit:
            warnings.append(credit)

    db.add(order)
    db.flush()

    # Hold the stock. For drafts we skip reservation until confirm time.
    if not create_as_draft and warehouse.id:
        for reservation in stock_service.reserve_for_order(db, order, warehouse.id):
            item = db.get(SalesOrderItem, reservation.order_item_id)
            if item is not None:
                item.reserved_quantity = reservation.reserved_quantity
        order.fulfilment_status = "reserved"

    # Notify only for actual placed/awaiting orders, not drafts.
    if not create_as_draft:
        notification_service.notify_order_placed(db, order, user.id, nt.ORDER_CREATED, "New sales order")

    queue_event(
        db,
        org_id=org_id,
        event_name="order.created",
        data={
            "order_id": order.id,
            "order_number": order.order_number,
            "customer_id": order.customer_id,
            "status": order.status,
            "fulfilment_status": order.fulfilment_status,
            "total": order.total,
        },
        required_permission="sales_orders:view",
    )
    return order, warnings


def confirm_order(db: Session, user: User, order: SalesOrder) -> tuple[SalesOrder, list[str]]:
    """Confirm a previously-created draft order: validate, check shortages,
    reserve stock, set lifecycle status and generate warnings.

    Does not commit.
    """
    org_id = order.organization_id
    if order.status != "draft":
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Only a draft order may be confirmed (this is '{order.status}')"
        )

    # Re-validate customer
    customer = db.get(Customer, order.customer_id) if order.customer_id else None
    if customer is None or customer.organization_id != org_id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Order's customer not found in your firm"
        )

    # Re-validate products/variants and build wanted list
    wanted: list[dict] = []
    _products = _preload_products(db, [item.product_id for item in order.items])  # noqa: F841 (kept so the session holds them)
    for item in order.items:
        product = db.get(Product, item.product_id)
        if product is None or product.organization_id != org_id:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="An item's product is not in your firm"
            )
        if item.variant_id:
            variant = db.get(ProductVariant, item.variant_id)
            if variant is None or variant.product_id != product.id:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="An item's variant is invalid"
                )
        wanted.append({
            "product_id": item.product_id,
            "variant_id": item.variant_id,
            "quantity": item.quantity,
            "product_name": product.name,
        })

    # Acquire deterministic row-level locks before checking shortages/reserving
    if order.warehouse_id and wanted:
        stock_service.lock_stock_items(db, org_id, order.warehouse_id, wanted)

    # Stock shortages (the figures read are reused for the reservation events below)
    figures: dict = {}
    short = stock_service.shortages(db, order.warehouse_id, wanted, figures_out=figures)
    if short:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={"error": "INSUFFICIENT_STOCK", "shortages": short}
        )

    # Reserve required warehouse stock for every confirmed normal Sales Order
    if order.warehouse_id:
        for reservation in stock_service.reserve_for_order(
            db, order, order.warehouse_id, figures_before=figures
        ):
            item = db.get(SalesOrderItem, reservation.order_item_id)
            if item is not None:
                item.reserved_quantity = reservation.reserved_quantity
        order.fulfilment_status = "reserved"

    # Lifecycle status
    order.status = "placed"
    # The free-text label was set to "Draft" at creation; keep it from contradicting the
    # status (a label the user typed themselves is left alone).
    if (order.order_status or "Draft") == "Draft":
        order.order_status = "Confirmed"

    # Credit warnings
    warnings: list[str] = []
    credit = credit_warning(db, customer, order.total)
    if credit:
        warnings.append(credit)

    notification_service.notify_order_placed(db, order, user.id, nt.ORDER_CONFIRMED, "Sales order confirmed")

    queue_event(
        db,
        org_id=org_id,
        event_name="order.status_changed",
        data={
            "order_id": order.id,
            "order_number": order.order_number,
            "previous_status": "draft",
            "new_status": "placed",
            "fulfilment_status": order.fulfilment_status,
            "total": order.total,
        },
        required_permission="sales_orders:view",
    )
    return order, warnings


def update_order(
    db: Session, user: User, order: SalesOrder, payload: OrderUpdate
) -> tuple[SalesOrder, list[str]]:
    """Update a sales order before fulfillment/dispatch.

    Does not commit — caller owns the transaction.
    """
    org_id = order.organization_id

    # 1. Status / workflow restrictions
    if order.status in ("completed", "cancelled", "rejected"):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Cannot edit an order with status '{order.status}'",
        )
    if order.fulfilment_status in workflow.DISPATCHED_FULFILMENT:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Cannot edit order when fulfilment status is '{order.fulfilment_status}'",
        )
    if order.stock_deducted:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Cannot edit order after stock has been deducted",
        )

    # Check if an invoice has already been issued for this order
    inv = (
        db.query(Invoice)
        .filter(
            Invoice.order_id == order.id,
            Invoice.organization_id == org_id,
            Invoice.is_credit_note.is_(False),
        )
        .first()
    )
    if inv:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Cannot edit order because invoice {inv.invoice_number} has already been issued",
        )

    # If updating line items, check that active deliveries don't exist
    if payload.items is not None:
        active_deliveries = (
            db.query(Delivery)
            .filter(
                Delivery.sales_order_id == order.id,
                Delivery.status.in_(workflow.OPEN_DELIVERY_STATUSES),
            )
            .all()
        )
        if active_deliveries:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Cannot edit line items while open deliveries exist for this order. Please cancel or update deliveries first.",
            )

    # 2. Update customer if provided
    if payload.customer_id is not None and payload.customer_id != order.customer_id:
        customer = db.get(Customer, payload.customer_id)
        if customer is None or customer.organization_id != org_id:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="customer_id is not a customer in your firm",
            )
        order.customer_id = customer.id
    else:
        customer = db.get(Customer, order.customer_id) if order.customer_id else None

    # 3. Update warehouse if provided
    warehouse_changed = False
    if payload.warehouse_id is not None and payload.warehouse_id != order.warehouse_id:
        wh = stock_service.owned_warehouse(db, payload.warehouse_id, org_id)
        if wh is None:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="warehouse_id is not a warehouse in your firm",
            )
        # Open deliveries were planned against the current warehouse; moving the
        # order underneath them would split reservation and deduction across two
        # warehouses.
        open_delivery = (
            db.query(Delivery.id)
            .filter(
                Delivery.sales_order_id == order.id,
                Delivery.status.in_(workflow.OPEN_DELIVERY_STATUSES),
            )
            .first()
        )
        if open_delivery is not None:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Cannot change the warehouse while open deliveries exist for this order. "
                       "Cancel them first.",
            )
        order.warehouse_id = wh.id
        warehouse_changed = True

    # 4. Update header fields if provided
    if payload.quotation_id is not None:
        order.quotation_id = payload.quotation_id or None
    if payload.delivery_date is not None:
        order.delivery_date = payload.delivery_date
    if payload.order_date is not None:
        order.order_date = payload.order_date
    if payload.fulfilment_method is not None:
        order.fulfilment_method = payload.fulfilment_method
    if payload.payment_type is not None:
        order.payment_type = payload.payment_type
    if payload.payment_terms_days is not None:
        order.payment_terms_days = payload.payment_terms_days
    if payload.payment_terms is not None:
        order.payment_terms = payload.payment_terms
    if payload.delivery_terms is not None:
        order.delivery_terms = payload.delivery_terms
    if payload.currency is not None:
        order.currency = payload.currency
    if payload.billing_address is not None:
        order.billing_address = payload.billing_address
    if payload.shipping_address is not None or payload.delivery_address is not None:
        resolved_shipping = payload.shipping_address or payload.delivery_address
        order.shipping_address = resolved_shipping
        order.delivery_address = resolved_shipping
    if payload.source is not None:
        order.source = payload.source
    if payload.notes is not None:
        order.notes = payload.notes
    if payload.order_status is not None:
        order.order_status = payload.order_status

    # Salesperson handling (enforcing own-scope)
    if scoping.scope_to_own(db, user):
        order.salesperson_id = user.id
    elif payload.salesperson_id is not None:
        if payload.salesperson_id:
            sp = db.get(User, payload.salesperson_id)
            if sp is None or sp.organization_id != org_id:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="salesperson_id is not a user in your firm",
                )
            order.salesperson_id = sp.id
        else:
            order.salesperson_id = None

    # 5. Line items update (if provided)
    if payload.items is not None:
        if len(payload.items) == 0:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Order must contain at least one item",
            )

        # Acquire deterministic row-level locks on all affected items (both old and new)
        if order.status != "draft" and order.warehouse_id:
            all_affected_items = [
                (it.product_id, it.variant_id) for it in order.items if it.product_id
            ] + [
                (line.product_id, line.variant_id) for line in payload.items if line.product_id
            ]
            stock_service.lock_stock_items(db, org_id, order.warehouse_id, all_affected_items)

        # Release existing reservations before item changes
        if order.status != "draft":
            stock_service.release_for_order(db, order.id)

        order.items.clear()
        db.flush()

        subtotal = 0.0
        priced: list[dict] = []
        wanted: list[dict] = []
        for line in payload.items:
            product = db.get(Product, line.product_id)
            if product is None or product.organization_id != org_id:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="An item's product is not in your firm",
                )
            variant = None
            if line.variant_id:
                variant = db.get(ProductVariant, line.variant_id)
                if variant is None or variant.product_id != product.id:
                    raise HTTPException(
                        status_code=status.HTTP_400_BAD_REQUEST,
                        detail="An item's variant is invalid",
                    )
            unit_price = (
                line.unit_price
                if line.unit_price is not None
                else (variant.price if variant else product.price)
            )
            gross = unit_price * line.quantity
            disc_amount = line.discount or 0
            disc_pct = getattr(line, "discount_percent", None) or 0
            if disc_amount == 0 and disc_pct > 0:
                disc_amount = round(gross * disc_pct / 100, 2)
            check_line_discount(product.name, gross, disc_amount)
            rate = line.tax_rate if line.tax_rate is not None else product.tax_rate
            value, inclusive_tax = gst_calc.pre_tax_value(
                gross - disc_amount, rate, gst_calc.effective_tax_inclusive(product, variant))
            line_total = float(value)
            tax_amount = 0.0  # set below, after the order-level discount is split
            priced.append({"value": value, "rate": rate, "inclusive_tax": inclusive_tax})
            subtotal += line_total
            cost_price = (
                line.cost_price
                if getattr(line, "cost_price", None) is not None
                else (product.pricing.purchase_price if product.pricing else 0.0)
            )
            uom = getattr(line, "uom", None) or product.uom
            order.items.append(
                SalesOrderItem(
                    product_id=product.id,
                    variant_id=line.variant_id,
                    product_name=product.line_item_name(variant),
                    quantity=line.quantity,
                    unit_price=unit_price,
                    discount=disc_amount,
                    discount_percent=disc_pct,
                    cost_price=cost_price,
                    uom=uom,
                    tax_rate=rate,
                    tax_amount=tax_amount,
                    line_total=line_total,
                )
            )
            wanted.append(
                {
                    "product_id": product.id,
                    "variant_id": line.variant_id,
                    "quantity": line.quantity,
                    "product_name": product.name,
                }
            )

        # The discount sent now, else the order's own, against the new subtotal.
        check_order_discount(subtotal, payload.discount if payload.discount is not None else order.discount)

        # Check stock shortages if order is already active (not draft)
        if order.status != "draft" and order.warehouse_id:
            short = stock_service.shortages(db, order.warehouse_id, wanted)
            if short:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail={"error": "INSUFFICIENT_STOCK", "shortages": short},
                )

        order.subtotal = round(subtotal, 2)
        if payload.discount is not None:
            order.discount = payload.discount
        line_tax = apply_line_tax(order.items, priced, order.discount)
        if payload.tax is not None:
            order.tax = payload.tax
        else:
            order.tax = line_tax
        order.total = round(order.subtotal - order.discount + order.tax, 2)

        db.flush()

        # Re-reserve stock if order is active
        if order.status != "draft" and order.warehouse_id:
            for reservation in stock_service.reserve_for_order(db, order, order.warehouse_id):
                item = db.get(SalesOrderItem, reservation.order_item_id)
                if item is not None:
                    item.reserved_quantity = reservation.reserved_quantity
            order.fulfilment_status = "reserved"

    else:
        # Items were not replaced, but discount / tax or warehouse might have changed
        recalculate = False
        if payload.discount is not None:
            check_order_discount(order.subtotal, payload.discount)
            order.discount = payload.discount
            recalculate = True
            # The discount is before tax: re-split it and re-tax the stored lines (unless
            # a flat order-level tax is being sent in the same call).
            was_line_tax = abs((order.tax or 0) - sum((it.tax_amount or 0) for it in order.items)) <= 0.01
            line_tax = apply_line_tax(
                order.items, [stored_line_pricing(it) for it in order.items], order.discount)
            if payload.tax is None and was_line_tax:  # a flat order-level tax stays as it was
                order.tax = line_tax
        if payload.tax is not None:
            order.tax = payload.tax
            recalculate = True
        if recalculate:
            order.total = round(order.subtotal - order.discount + order.tax, 2)

        if warehouse_changed and order.status != "draft" and order.warehouse_id:
            wanted = [
                {
                    "product_id": it.product_id,
                    "variant_id": it.variant_id,
                    "quantity": it.quantity,
                    "product_name": it.product_name,
                }
                for it in order.items
                if it.product_id
            ]
            stock_service.lock_stock_items(db, org_id, order.warehouse_id, wanted)
            stock_service.release_for_order(db, order.id)
            short = stock_service.shortages(db, order.warehouse_id, wanted)
            if short:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail={"error": "INSUFFICIENT_STOCK", "shortages": short},
                )
            for reservation in stock_service.reserve_for_order(db, order, order.warehouse_id):
                item = db.get(SalesOrderItem, reservation.order_item_id)
                if item is not None:
                    item.reserved_quantity = reservation.reserved_quantity
            order.fulfilment_status = "reserved"

    order.updated_at = datetime.now(timezone.utc)

    warnings = []
    if order.status != "draft" and customer:
        credit = credit_warning(db, customer, order.total)
        if credit:
            warnings.append(credit)

    return order, warnings