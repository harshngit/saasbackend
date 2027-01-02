"""Deliveries: planning, loading, dispatch and confirmation.

The Delivery is the record the fulfilment half of the flow turns on, and its own id
is what every endpoint takes:

    Sales Order ord_001
      └── Delivery del_001
            └── Delivery Item di_001   (planned / loaded / delivered)

Naming a partner is **planning**, not dispatch. Goods only leave the warehouse when a
vehicle is loaded, and the partner only sees the delivery as live once it has been
dispatched. Each step is deliberately separate because each one is a different real
event.
"""

from datetime import datetime, timedelta, timezone

from fastapi import HTTPException, status
from sqlalchemy import update as sa_update
from sqlalchemy.orm import Session, lazyload

from app.core import perf
from app.core.realtime import queue_event
from app.core.workflow import DeliveryTransitionError, public_order_status, validate_delivery_transition
from app.models import (
    Customer,
    Delivery,
    DeliveryHistory,
    DeliveryItem,
    Invoice,
    Leave,
    Product,
    ProductVariant,
    Role,
    SalesOrder,
    SalesOrderItem,
    StockReservation,
    User,
    UserRole,
    Vehicle,
    VehicleLoading,
    VehicleLoadingItem,
    Warehouse,
)
from app.services.tracking_service import TrackingError
from app.core import notification_types as nt
from app.services import credit_display_service, notification_service, numbering_service, stock_service


def _require_transition(current: str, new: str) -> None:
    """validate_delivery_transition, translated to the HTTPException every caller
    in this module already raises on an invalid change."""
    try:
        validate_delivery_transition(current, new)
    except DeliveryTransitionError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=exc.message) from exc


def get_driver_active_vehicle(db: Session, org_id: str, driver_id: str) -> Vehicle | None:
    """Find the active vehicle assigned to a delivery partner/driver.

    Deterministically orders by most recent update/assignment (updated_at desc, created_at desc, id desc).
    """
    if not driver_id or not org_id:
        return None
    assigned = (
        db.query(Vehicle)
        .filter(
            Vehicle.organization_id == org_id,
            Vehicle.default_driver_id == driver_id,
            Vehicle.status == "active",
            Vehicle.is_active.is_(True),
        )
        .order_by(Vehicle.updated_at.desc(), Vehicle.created_at.desc(), Vehicle.id.desc())
        .first()
    )
    if assigned is not None:
        return assigned
    # A vehicle need not have an assigned delivery partner (the partner is chosen at Vehicle
    # Loading): then it is the vehicle of the partner's open run, if that vehicle is active.
    from app.models import VehicleLoading
    return (
        db.query(Vehicle)
        .join(VehicleLoading, VehicleLoading.vehicle_id == Vehicle.id)
        .filter(
            VehicleLoading.organization_id == org_id,
            VehicleLoading.delivery_partner_id == driver_id,
            VehicleLoading.status.in_(("active", "pending_approval")),
            Vehicle.organization_id == org_id,
            Vehicle.status == "active",
            Vehicle.is_active.is_(True),
        )
        .order_by((VehicleLoading.status == "active").desc(), VehicleLoading.date.desc(), VehicleLoading.id.desc())
        .first()
    )


def is_delivery_partner(db: Session, partner: User) -> bool:
    """Verify that the target user is a legitimate delivery partner."""
    if partner.role == UserRole.DELIVERY_PARTNER:
        return True
    if partner.role_id:
        role = db.get(Role, partner.role_id)
        if role:
            if role.workspace == "delivery":
                return True
            if role.name and role.name.strip().lower().replace("_", " ").replace("-", " ") == "delivery partner":
                return True
    return False


def resolve_delivery_warehouse(db: Session, delivery: Delivery) -> Warehouse | None:
    """Resolve warehouse for an existing delivery using the canonical hierarchy:
    1. delivery.sales_order.warehouse_id — an order is fulfilled from exactly the
       warehouse it was placed (and reserved) against, so for an order delivery
       this always wins; a stale delivery.warehouse_id can never redirect the
       deduction to another warehouse.
    2. delivery.warehouse_id (deliveries with no order)
    3. None (no org-default fallback during loading/serialization)
    """
    org_id = delivery.organization_id
    order_wh_id = None
    if delivery.sales_order_id:
        if delivery.sales_order and delivery.sales_order.warehouse_id:
            order_wh_id = delivery.sales_order.warehouse_id
        else:
            order = db.get(SalesOrder, delivery.sales_order_id)
            if order and order.warehouse_id:
                order_wh_id = order.warehouse_id
    if order_wh_id:
        wh = stock_service.owned_warehouse(db, order_wh_id, org_id)
        if wh is not None:
            return wh

    if delivery.warehouse_id:
        wh = stock_service.owned_warehouse(db, delivery.warehouse_id, org_id)
        if wh is not None:
            return wh

    return None


def available_for_delivery_line(
    db: Session,
    warehouse_id: str,
    delivery: Delivery,
    item: DeliveryItem | None,
    product_id: str | None,
    variant_id: str | None = None,
    ctx: dict | None = None,
) -> float | None:
    """Compute how much stock is legitimately available for a specific delivery line.

    Answers: 'How much stock can THIS delivery load from this warehouse?'
    - Accounts for warehouse physical on-hand stock.
    - Subtracts active reservations belonging to OTHER orders/lines.
    - Does NOT penalize this delivery's own active reservation on the associated sales order.

    `ctx` (from delivery_list_context) carries the stock rows preloaded for a whole page.
    """
    if not warehouse_id or not product_id:
        return None
    try:
        if ctx is not None:
            figures = ctx["stock"].get((warehouse_id, product_id, variant_id)) or stock_service.stock_summary(
                db, warehouse_id, product_id, variant_id)
            on_hand_qty, generic_avail = figures["on_hand"], figures["available"]
            this_res_qty = 0.0
            if delivery.sales_order_id:
                this_res_qty = sum(
                    h.outstanding_quantity or 0.0
                    for h in ctx["order_reservations"].get(delivery.sales_order_id, [])
                    if h.organization_id == delivery.organization_id
                    and h.warehouse_id == warehouse_id
                    and h.product_id == product_id
                    and h.variant_id == variant_id
                    and not (item and item.order_item_id and h.order_item_id != item.order_item_id)
                )
            return round(min(on_hand_qty, max(0.0, generic_avail + this_res_qty)), 3)

        on_hand_qty = stock_service.on_hand(db, warehouse_id, product_id, variant_id)
        generic_avail = stock_service.available(db, warehouse_id, product_id, variant_id)

        this_res_qty = 0.0
        if delivery.sales_order_id:
            q = db.query(StockReservation).filter(
                StockReservation.organization_id == delivery.organization_id,
                StockReservation.warehouse_id == warehouse_id,
                StockReservation.order_id == delivery.sales_order_id,
                StockReservation.product_id == product_id,
                StockReservation.variant_id == variant_id,
                StockReservation.status == "active",
            )
            if item and item.order_item_id:
                q = q.filter(StockReservation.order_item_id == item.order_item_id)

            holds = q.all()
            this_res_qty = sum(h.outstanding_quantity or 0.0 for h in holds)

        avail_for_line = min(on_hand_qty, max(0.0, generic_avail + this_res_qty))
        return round(avail_for_line, 3)
    except Exception:
        return None


def compute_weight_kg(product: Product | None, variant: ProductVariant | None = None) -> float | None:
    """Compute per-unit weight in kilograms.

    Converts per-unit weight based on product.weight_unit:
      kg -> x1
      g  -> /1000
      lb -> *0.453592
      oz -> *0.0283495
      ton/tonne -> *1000

    Returns None if product, weight, or weight_unit is missing/unknown.
    """
    if product is None:
        return None
    raw_weight = None
    if variant is not None and variant.weight is not None:
        raw_weight = variant.weight
    elif product.weight is not None:
        raw_weight = product.weight

    if raw_weight is None:
        return None

    if not product.weight_unit:
        return None

    unit = product.weight_unit.strip().lower()
    if unit in ("kg", "kgs", "kilogram", "kilograms"):
        return round(float(raw_weight), 4)
    elif unit in ("g", "gm", "gms", "gram", "grams"):
        return round(float(raw_weight) / 1000.0, 4)
    elif unit in ("lb", "lbs", "pound", "pounds"):
        return round(float(raw_weight) * 0.453592, 4)
    elif unit in ("oz", "ounce", "ounces"):
        return round(float(raw_weight) * 0.0283495, 4)
    elif unit in ("ton", "tonne", "t", "metric ton"):
        return round(float(raw_weight) * 1000.0, 4)
    else:
        return None


def next_delivery_number(db: Session, org_id: str) -> str:
    return numbering_service.next_number(db, org_id, Delivery.delivery_note_number, "DO")


def record_history(
    db: Session,
    delivery: Delivery,
    event_type: str,
    actor: User | None = None,
    previous_status: str | None = None,
    new_status: str | None = None,
    notes: str | None = None,
    metadata: dict | None = None,
) -> DeliveryHistory:
    """Add one Delivery timeline event. Does not commit — joins whatever
    transaction the caller is already in, so a business action and its
    history entry always land together or not at all (same pairing
    activity_service.record() already establishes for the org-wide activity
    feed elsewhere in this project).
    """
    entry = DeliveryHistory(
        organization_id=delivery.organization_id,
        delivery_id=delivery.id,
        event_type=event_type,
        previous_status=previous_status,
        new_status=new_status,
        actor_id=actor.id if actor is not None else None,
        actor_name=actor.name if actor is not None else None,
        notes=notes,
        event_metadata=metadata,
    )
    db.add(entry)
    return entry


def notify_delivery_assignment(
    db: Session,
    delivery: Delivery,
    new_partner_id: str | None,
    previous_partner_id: str | None = None,
    is_reassignment: bool | None = None,
) -> None:
    """Send an assignment or reassignment notification to the new delivery partner."""
    if not new_partner_id or (previous_partner_id and previous_partner_id == new_partner_id):
        return

    delivery_num = delivery.delivery_number or delivery.delivery_note_number or "assigned"
    reassigned = is_reassignment if is_reassignment is not None else bool(previous_partner_id)
    if reassigned:
        body = f"Delivery {delivery_num} has been reassigned to you"
    else:
        body = f"Delivery {delivery_num} has been assigned to you"

    return notification_service.notify(
        db,
        user_id=new_partner_id,
        title="New delivery assigned",
        body=body,
        type="delivery",
        link=delivery.id,
        organization_id=delivery.organization_id,
        data=nt.build_data(nt.DELIVERY_ASSIGNED, delivery_id=delivery.id),
    )


def _approved_leave_on(db: Session, org_id: str, partner_id: str, on_date) -> Leave | None:
    """The partner's approved Leave covering `on_date`, if any.

    Only `status == "approved"` blocks assignment — a pending leave has not
    been decided yet and a rejected/cancelled one never took effect, so
    neither should stop an assignment (see app.models.leave.LEAVE_STATUSES).
    Scoped to `org_id`, so a leave record cannot affect a partner outside its
    own organization even if ids collided.
    """
    if on_date is None:
        return None
    day = on_date.date() if hasattr(on_date, "date") else on_date
    return (
        db.query(Leave)
        .filter(
            Leave.organization_id == org_id,
            Leave.user_id == partner_id,
            Leave.status == "approved",
            Leave.start_date <= day,
            Leave.end_date >= day,
        )
        .first()
    )


def require_partner_available(db: Session, org_id: str, partner: User, on_date) -> None:
    """Raise 400 if `partner` has an approved Leave covering `on_date`.

    Called at every place a Delivery Partner is assigned or reassigned to a
    Delivery — planning a new one (`plan`), reassigning an existing one
    (routers/deliveries.py::update_delivery), and the Order-side shortcut
    (routers/sales_orders.py::assign_delivery_partner) — so the rule is
    enforced server-side everywhere assignment can happen, not just in one
    of them.
    """
    leave = _approved_leave_on(db, org_id, partner.id, on_date)
    if leave is not None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"{partner.name} is on approved leave from {leave.start_date} to "
                   f"{leave.end_date} and cannot be assigned a delivery on that date",
        )


def amount_due(db: Session, delivery: Delivery, ctx: dict | None = None) -> float:
    """What the customer still owes on the order behind this delivery — what the
    partner needs to know before handing anything over."""
    if not delivery.sales_order_id:
        return 0.0
    order = db.get(SalesOrder, delivery.sales_order_id)
    if order is None:
        return 0.0
    invoices = (
        ctx["order_invoices"].get(order.id, []) if ctx is not None
        else db.query(Invoice).filter(Invoice.order_id == order.id, Invoice.is_credit_note.is_(False))
    )
    paid = sum(i.amount_paid or 0 for i in invoices)
    # Display only: the customer's credit notes and unattached credit (advances) are
    # applied oldest invoice first, so this never asks for money the ledger says is settled.
    cache = ctx.setdefault("credit_views", {}) if ctx is not None else None
    return credit_display_service.order_due(db, order, (order.total or 0) - paid, cache)


def order_remaining_balance(db: Session, delivery: Delivery, ctx: dict | None = None) -> float:
    """The order's remaining_balance exactly as GET /orders/{id} and the partner order list
    show it: its payable invoices' due (credit applied). Differs from amount_due only by
    design: amount_due is the order total less money received, so it also counts a part of
    the order not invoiced yet and the value of a returned invoice."""
    if not delivery.sales_order_id:
        return 0.0
    order = db.get(SalesOrder, delivery.sales_order_id)
    if order is None:
        return 0.0
    if ctx is None:
        return credit_display_service.shown_order_due(db, order)
    return credit_display_service.shown_order_due(
        db, order, ctx["order_invoices"].get(order.id, []), ctx.setdefault("credit_views", {}))


def previous_pending_balance(db: Session, delivery: Delivery, ctx: dict | None = None) -> float:
    """The customer's receivable/pending balance immediately before the current order/delivery financial impact.

    outstanding = opening_balance + total_billed - total_received.
    When invoices have already been issued for this delivery or for its parent sales order,
    their uncollected portion has already increased customer.outstanding_balance.
    To report the balance prior to this transaction, we subtract any billed-but-unpaid
    amount of invoices associated with this delivery or its parent sales order.
    """
    cust = delivery.customer
    if cust is None and delivery.customer_id:
        cust = db.get(Customer, delivery.customer_id)
    if cust is None and delivery.sales_order and delivery.sales_order.customer:
        cust = delivery.sales_order.customer

    if cust is None:
        return 0.0

    if delivery.status in FINISHED_DELIVERY_STATUSES:
        # A finished delivery shows the balance as it stood when it was confirmed, so
        # later orders never appear as its "previous" balance (display only).
        return previous_balance_as_of(db, delivery, cust, ctx)

    current_outstanding = float(cust.outstanding_balance or 0.0)

    # Invoices associated with this delivery or its parent sales order in the same tenant org
    invoices_current = []
    if ctx is not None:
        org = delivery.organization_id
        invoices_current.extend(
            inv for inv in ctx["delivery_invoices"].get(delivery.id, []) if inv.organization_id == org)
        for inv in ctx["order_invoices"].get(delivery.sales_order_id, []) if delivery.sales_order_id else []:
            if inv.organization_id == org and inv not in invoices_current:
                invoices_current.append(inv)
    elif delivery.id:
        invoices_current.extend(
            db.query(Invoice).filter(
                Invoice.delivery_id == delivery.id,
                Invoice.organization_id == delivery.organization_id,
                Invoice.is_credit_note.is_(False),
            ).all()
        )
    if ctx is None and delivery.sales_order_id:
        order_invoices = (
            db.query(Invoice).filter(
                Invoice.order_id == delivery.sales_order_id,
                Invoice.organization_id == delivery.organization_id,
                Invoice.is_credit_note.is_(False),
            ).all()
        )
        for inv in order_invoices:
            if inv not in invoices_current:
                invoices_current.append(inv)

    # This order's invoices at their CREDITED due (credit notes + unattached credit applied
    # oldest first, as amount_due shows them), so previous balance + amount_due adds up to
    # the ledger outstanding. Display only; nothing is written.
    cache = ctx.setdefault("credit_views", {}) if ctx is not None else {}
    if cust.id not in cache:
        cache.update(credit_display_service.views(db, cust.organization_id, [cust.id], [cust]))
    credit_view = cache.get(cust.id)
    current_unpaid_invoiced = sum(
        credit_view.invoice_due.get(inv.id, max((inv.total or 0.0) - (inv.amount_paid or 0.0), 0.0))
        if credit_view is not None else max((inv.total or 0.0) - (inv.amount_paid or 0.0), 0.0)
        for inv in invoices_current
    )

    return round(max(current_outstanding - current_unpaid_invoiced, 0.0), 2)


# Deliveries whose previous balance is frozen at the moment they were confirmed.
FINISHED_DELIVERY_STATUSES = ("delivered", "completed", "failed")


def _as_of_rows(db: Session, org_id: str, customer_ids: set[str]) -> dict:
    """Every invoice, payment and payment allocation of these customers, grouped by
    customer -- what previous_balance_as_of reads. Three queries for any number."""
    from app.models import CustomerPayment, CustomerPaymentAllocation

    rows: dict = {cid: {"invoices": [], "payments": [], "allocs": {}} for cid in customer_ids}
    if not customer_ids:
        return rows
    for inv in (db.query(Invoice).options(lazyload("*"))
                .filter(Invoice.organization_id == org_id, Invoice.customer_id.in_(customer_ids))):
        rows[inv.customer_id]["invoices"].append(inv)
    payments = (db.query(CustomerPayment).options(lazyload("*"))
                .filter(CustomerPayment.organization_id == org_id, CustomerPayment.customer_id.in_(customer_ids))
                .all())
    for pmt in payments:
        rows[pmt.customer_id]["payments"].append(pmt)
    by_payment = {pmt.id: pmt.customer_id for pmt in payments}
    if by_payment:
        for alloc in (db.query(CustomerPaymentAllocation).options(lazyload("*"))
                      .filter(CustomerPaymentAllocation.customer_payment_id.in_(list(by_payment)))):
            rows[by_payment[alloc.customer_payment_id]]["allocs"].setdefault(
                alloc.customer_payment_id, []).append(alloc)
    return rows


def _aware_utc(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    return value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)


def previous_balance_as_of(db: Session, delivery: Delivery, cust: Customer, ctx: dict | None = None) -> float:
    """The customer's balance just before this delivery was confirmed, leaving out this
    order itself: opening balance + invoices dated before then - credit notes and payments
    dated before then, none of them belonging to this order. Never below 0.

    Display only (no stored snapshot, nothing written); `Customer.outstanding_balance`
    and the ledger are untouched. Uses confirmed_at, else the delivery's last update."""
    as_of = _aware_utc(delivery.confirmed_at) or _aware_utc(delivery.updated_at) or datetime.now(timezone.utc)
    cache = ctx.setdefault("as_of_rows", {}) if ctx is not None else {}
    if cust.id not in cache:
        cache.update(_as_of_rows(db, cust.organization_id, {cust.id}))
    data = cache[cust.id]

    order_id = delivery.sales_order_id
    own = {inv.id for inv in data["invoices"]
           if not inv.is_credit_note and ((order_id and inv.order_id == order_id) or inv.delivery_id == delivery.id)}

    def before(moment: datetime | None) -> bool:
        moment = _aware_utc(moment)
        return moment is not None and moment < as_of

    balance = float(cust.opening_balance or 0.0)
    for inv in data["invoices"]:
        if not before(inv.invoice_date):
            continue
        if inv.is_credit_note:
            if inv.credit_note_for_invoice_id not in own:
                balance -= float(inv.total or 0.0)
        elif inv.id not in own and (inv.status or "") not in ("void", "cancelled"):
            balance += float(inv.total or 0.0)
    for pmt in data["payments"]:
        if not before(pmt.received_on):
            continue
        if (order_id and pmt.order_id == order_id) or pmt.invoice_id in own:
            continue  # paid for this order: part of this delivery, not of the earlier balance
        amount = float(pmt.amount or 0.0)
        amount -= sum(float(a.amount or 0.0) for a in data["allocs"].get(pmt.id, []) if a.invoice_id in own)
        balance -= amount
    return round(max(balance, 0.0), 2)


def outstanding_for_order_item(db: Session, item: SalesOrderItem) -> float:
    """How much of an order line no delivery has planned yet, so two deliveries
    cannot promise the same units."""
    lines = (
        db.query(DeliveryItem, Delivery.status)
        .join(Delivery, DeliveryItem.delivery_id == Delivery.id)
        .filter(DeliveryItem.order_item_id == item.id, Delivery.status != "cancelled")
        .all()
    )
    in_flight_statuses = {"planned", "accepted", "ready", "loaded", "in_transit"}
    consumed = 0.0
    for line, delivery_status in lines:
        if delivery_status in in_flight_statuses:
            consumed += float(line.planned_quantity or 0.0)
        else:
            consumed += float(line.delivered_quantity or 0.0)
    return round(max((item.quantity or 0) - consumed, 0.0), 3)


def outstanding_for_order_items(db: Session, items) -> dict[str, float]:  # noqa: ANN001
    """outstanding_for_order_item for many lines in one query: {order_item_id: outstanding}."""
    items = [i for i in items if i.id]
    if not items:
        return {}
    in_flight_statuses = {"planned", "accepted", "ready", "loaded", "in_transit"}
    consumed: dict[str, float] = {}
    rows = (
        db.query(DeliveryItem, Delivery.status)
        .join(Delivery, DeliveryItem.delivery_id == Delivery.id)
        .filter(DeliveryItem.order_item_id.in_([i.id for i in items]), Delivery.status != "cancelled")
        .all()
    )
    for line, delivery_status in rows:
        qty = line.planned_quantity if delivery_status in in_flight_statuses else line.delivered_quantity
        consumed[line.order_item_id] = consumed.get(line.order_item_id, 0.0) + float(qty or 0.0)
    return {i.id: round(max((i.quantity or 0) - consumed.get(i.id, 0.0), 0.0), 3) for i in items}


def plan(
    db: Session,
    user: User,
    order: SalesOrder,
    delivery_partner: User | None,
    vehicle_id: str | None,
    warehouse_id: str | None,
    scheduled_date: datetime | None,
    delivery_address: str | None,
    notes: str | None,
    wanted: list[dict] | None,
) -> Delivery:
    """Create one Delivery for an order. Does not commit.

    `wanted` is [{order_item_id, planned_quantity}], or None to plan everything still
    outstanding on the order.
    """
    org_id = order.organization_id
    by_id = {item.id: item for item in order.items}

    # An order ships from the one warehouse it was placed and reserved against.
    # A different warehouse here would deduct stock the order never reserved.
    if warehouse_id and order.warehouse_id and warehouse_id != order.warehouse_id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="warehouse_id must be the order's own warehouse — a sales order is "
                   "fulfilled only from the warehouse selected on it",
        )
    if warehouse_id and stock_service.owned_warehouse(db, warehouse_id, org_id) is None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="warehouse_id is not a warehouse in your firm",
        )

    if delivery_partner is not None:
        require_partner_available(db, org_id, delivery_partner, scheduled_date or datetime.now(timezone.utc))

    if vehicle_id is None and delivery_partner is not None:
        driver_vehicle = get_driver_active_vehicle(db, org_id, delivery_partner.id)
        if driver_vehicle is not None:
            vehicle_id = driver_vehicle.id

    # What each line still has to plan, for all lines in one query.
    outstanding_by_item = outstanding_for_order_items(db, order.items)
    if wanted is None:
        lines = [
            {"order_item_id": item.id, "planned_quantity": outstanding_by_item.get(item.id, 0.0)}
            for item in order.items
        ]
        lines = [line for line in lines if line["planned_quantity"] > 0]
        if not lines:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Every line on this order is already planned into a delivery",
            )
    else:
        lines = wanted

    delivery = Delivery(
        organization_id=org_id,
        delivery_note_number=next_delivery_number(db, org_id),
        delivery_date=scheduled_date or datetime.now(timezone.utc),
        sales_order_id=order.id,
        customer_id=order.customer_id,
        warehouse_id=order.warehouse_id or warehouse_id,
        delivery_address=(
            delivery_address
            or (
                (order.customer.delivery_address or order.customer.billing_address)
                if order.customer is not None
                else None
            )
        ),
        delivery_partner_id=delivery_partner.id if delivery_partner else None,
        vehicle_id=vehicle_id,
        scheduled_date=scheduled_date,
        status="planned",
        delivery_status="pending",
        notes=notes,
        created_by=user.id,
    )

    for line in lines:
        item = by_id.get(line["order_item_id"])
        if item is None:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"order_item_id {line['order_item_id']} is not a line on this order",
            )
        outstanding = outstanding_by_item.get(item.id, 0.0)
        if line["planned_quantity"] > outstanding + 0.001:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"{item.product_name}: only {outstanding:g} left to plan "
                       f"(asked for {line['planned_quantity']:g})",
            )
        # Two lines for the same order line in one request share its outstanding.
        outstanding_by_item[item.id] = round(outstanding - line["planned_quantity"], 3)
        delivery.items.append(
            DeliveryItem(
                order_item_id=item.id,
                product_id=item.product_id,
                variant_id=item.variant_id,
                product_name=item.product_name,
                planned_quantity=line["planned_quantity"],
            )
        )

    db.add(delivery)
    db.flush()
    record_history(db, delivery, "created", actor=user, new_status="planned")
    if delivery_partner is not None:
        record_history(
            db, delivery, "assigned", actor=user,
            metadata={"delivery_partner_id": delivery_partner.id, "delivery_partner_name": delivery_partner.name},
        )

    # Planning is not dispatch — the order is being worked on, nothing has moved.
    if order.status == "placed":
        order.status = "processing"
    if order.fulfilment_status in (None, "not_started", "reserved"):
        order.fulfilment_status = "planned"
    if delivery_partner is not None:
        order.assigned_delivery_partner_id = delivery_partner.id
        queue_event(
            db,
            org_id=delivery.organization_id,
            event_name="delivery.assigned",
            data={
                "delivery_id": delivery.id,
                "delivery_number": delivery.delivery_number,
                "sales_order_id": delivery.sales_order_id,
                "delivery_partner_id": delivery_partner.id,
                "status": delivery.status,
            },
            required_permission="deliveries:view",
        )
    return delivery


def _lock_and_reread(db: Session, delivery: Delivery) -> None:
    """Row-lock the delivery and re-read it (after flushing this request's own changes), so
    a status check sees what a simultaneous request may just have committed. A SELECT ...
    FOR UPDATE, not the no-op UPDATE of lock_delivery_row: it must not touch updated_at when
    the action turns out to be a repeat."""
    db.flush()
    (
        db.query(Delivery)
        .options(lazyload("*"))
        .filter(Delivery.id == delivery.id)
        .with_for_update(of=Delivery)
        .populate_existing()
        .first()
    )


def accept(db: Session, user: User, delivery: Delivery) -> Delivery:
    """Partner accepts a planned delivery. Does not commit.

    A repeat by the assigned partner on a delivery already accepted (an app retry) is a
    no-op: the delivery as it is, no new history entry or event."""
    _lock_and_reread(db, delivery)
    if delivery.status == "accepted" and delivery.delivery_partner_id == user.id:
        return delivery
    _require_transition(delivery.status, "accepted")
    if delivery.delivery_partner_id != user.id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="This delivery is not assigned to you",
        )
    previous = delivery.status
    delivery.status = "accepted"
    record_history(db, delivery, "accepted", actor=user, previous_status=previous, new_status="accepted")
    queue_event(
        db,
        org_id=delivery.organization_id,
        event_name="delivery.status_changed",
        data={
            "delivery_id": delivery.id,
            "delivery_number": delivery.delivery_number,
            "sales_order_id": delivery.sales_order_id,
            "previous_status": previous,
            "new_status": "accepted",
        },
        required_permission="deliveries:view",
    )
    return delivery


def reject(db: Session, user: User, delivery: Delivery, reason: str | None = None) -> Delivery:
    """Partner rejects a planned delivery. Clears partner + vehicle. Does not commit."""
    _require_transition(delivery.status, "rejected")
    if delivery.delivery_partner_id != user.id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="This delivery is not assigned to you",
        )
    previous = delivery.status
    delivery.status = "rejected"
    reason_str = reason.strip() if reason and reason.strip() else "no reason given"
    note_text = f"Rejected by partner: {reason_str}"
    if delivery.notes:
        delivery.notes = f"{delivery.notes}\n{note_text}"
    else:
        delivery.notes = note_text
    delivery.delivery_partner_id = None
    delivery.vehicle_id = None
    record_history(
        db, delivery, "rejected", actor=user, previous_status=previous, new_status="rejected", notes=reason_str
    )
    queue_event(
        db,
        org_id=delivery.organization_id,
        event_name="delivery.status_changed",
        data={
            "delivery_id": delivery.id,
            "delivery_number": delivery.delivery_number,
            "sales_order_id": delivery.sales_order_id,
            "previous_status": previous,
            "new_status": "rejected",
            "reason": reason_str,
        },
        required_permission="deliveries:view",
    )
    return delivery


def cancel(db: Session, delivery: Delivery, reason: str | None = None, actor: User | None = None) -> Delivery:
    """Cancel a Delivery that has not had anything loaded onto a vehicle yet.
    Does not commit.

    A no-op if already cancelled. Raises HTTPException if the current status
    cannot legally reach 'cancelled' (see workflow.DELIVERY_TRANSITIONS —
    once loaded/in_transit/etc, this must not be used; that is the delivery
    return / end-of-day flow instead) or if, despite the status, some
    quantity is already loaded (defensive — mirrors the same check
    routers/deliveries.py::update_delivery makes before cancelling).

    Touches no stock: nothing physical has happened for any status this
    can reach 'cancelled' from (planned/rejected/accepted/ready), so there
    is nothing to reverse — matching the existing manual cancel path.
    """
    if delivery.status == "cancelled":
        return delivery
    _require_transition(delivery.status, "cancelled")
    if delivery.loaded_total > 0:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Goods are already on the vehicle. Bring them back with the "
                   "end-of-day return instead of cancelling.",
        )
    previous = delivery.status
    delivery.status = "cancelled"
    if reason:
        note_text = f"Cancelled: {reason}"
        delivery.notes = f"{delivery.notes}\n{note_text}" if delivery.notes else note_text
    record_history(
        db, delivery, "cancelled", actor=actor, previous_status=previous, new_status="cancelled", notes=reason
    )
    notification_service.notify_delivery_status_changed(
        db, delivery, previous, actor_id=actor.id if actor else None
    )
    queue_event(
        db,
        org_id=delivery.organization_id,
        event_name="delivery.status_changed",
        data={
            "delivery_id": delivery.id,
            "delivery_number": delivery.delivery_number,
            "sales_order_id": delivery.sales_order_id,
            "previous_status": previous,
            "new_status": "cancelled",
        },
        required_permission="deliveries:view",
    )
    return delivery


def _open_loading(db: Session, org_id: str, partner_id: str) -> VehicleLoading | None:
    return (
        db.query(VehicleLoading)
        .filter(
            VehicleLoading.organization_id == org_id,
            VehicleLoading.delivery_partner_id == partner_id,
            VehicleLoading.status == "active",
        )
        .order_by(VehicleLoading.date.desc())
        .first()
    )


def _consume_holds(holds: list, quantity: float) -> None:
    """_consume_reservations() on holds already loaded (and row values not yet flushed):
    the same arithmetic, oldest-loaded first, no query and no flush."""
    remaining = quantity
    for hold in holds:
        if remaining <= 0:
            break
        if hold.status != "active":
            continue
        take = min(hold.outstanding_quantity, remaining)
        if take <= 0:
            continue
        stock_service.consume_reservation(None, hold, take, flush=False)
        remaining -= take


def _consume_reservations(db: Session, order_id: str, item: DeliveryItem, quantity: float) -> None:
    """Take `quantity` out of the holds on this order line. The reservation closes
    once all of it has gone out; a partial load leaves the rest held."""
    remaining = quantity
    holds = (
        db.query(StockReservation)
        .filter(
            StockReservation.order_id == order_id,
            StockReservation.order_item_id == item.order_item_id,
            StockReservation.status == "active",
        )
        .all()
    )
    for hold in holds:
        if remaining <= 0:
            break
        take = min(hold.outstanding_quantity, remaining)
        if take <= 0:
            continue
        stock_service.consume_reservation(db, hold, take)
        remaining -= take


def load(
    db: Session, user: User, delivery: Delivery, wanted: list[dict] | None
) -> tuple[VehicleLoading, list[dict]]:
    """Move the goods from the warehouse onto the vehicle. Does not commit.

    This is the one place physical stock leaves the warehouse:

        warehouse on hand ↓   reservation consumed ↓   vehicle stock ↑   loaded_qty ↑

    Idempotent by quantity: each delivery line can only ever be loaded up to its
    planned quantity, so calling this twice loads the remainder and then nothing —
    it never deducts the same units twice.

    Locks the delivery before reading it or its items. Without this, two
    concurrent /load calls on the same delivery each read the same pre-load
    `loaded_quantity`, each independently compute the same "remaining room",
    and each deduct it from the warehouse — the delivery's own bookkeeping
    still looks like a single load happened, but stock silently leaves the
    warehouse twice.

    This locks with a real `UPDATE`, not `SELECT ... FOR UPDATE`. Postgres
    would genuinely block a second transaction's `SELECT ... FOR UPDATE` on
    this row — the pattern stock_service already uses for warehouse rows —
    but SQLite does not: it accepts the clause without error and silently
    does not enforce it, so a second connection's plain `SELECT` sails
    straight through while the first transaction is still mid-load. An
    `UPDATE` takes a lock on both engines: the row lock on Postgres, and on
    SQLite — which has no row-level locking at all — the file-level write
    lock that actually forces a concurrent second /load call to wait for
    this one to commit. The assignment is a no-op (`status` set to its own
    current value); its only purpose is to be a write.
    """
    # A submitted / approved Day-End freezes that day's vehicle stock: refuse before any write.
    from app.services import day_end_service
    day_end_service.require_stock_day_open(db, delivery.organization_id, delivery.delivery_partner_id)
    org_id = delivery.organization_id
    from app.services import vehicle_closure_service, vehicle_session_service
    db.execute(sa_update(Delivery).where(Delivery.id == delivery.id).values(status=Delivery.status))
    db.refresh(delivery)
    locked_items = (
        db.query(DeliveryItem)
        .options(
            lazyload(DeliveryItem.product),
            lazyload(DeliveryItem.variant),
        )
        .filter(DeliveryItem.delivery_id == delivery.id)
        .with_for_update(nowait=False)
        .populate_existing()
        .all()
    )
    _require_transition(delivery.status, "loaded")
    if not delivery.delivery_partner_id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Name a delivery partner before loading — the stock goes onto their vehicle",
        )
    if delivery.vehicle_id:
        vehicle = db.get(Vehicle, delivery.vehicle_id)
        if (
            vehicle is None
            or vehicle.organization_id != org_id
            or not vehicle.is_active
            or vehicle.status != "active"
        ):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Vehicle '{vehicle.vehicle_number if vehicle else delivery.vehicle_id}' is not an active vehicle in your firm",
            )
    else:
        active_vehicle = get_driver_active_vehicle(db, org_id, delivery.delivery_partner_id)
        if active_vehicle is None:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="No active vehicle is assigned to this delivery partner. Please contact the administrator.",
            )
        delivery.vehicle_id = active_vehicle.id
    warehouse = resolve_delivery_warehouse(db, delivery)
    if warehouse is None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Unable to determine a warehouse for this delivery. Please assign a warehouse to the delivery or order.",
        )
    if delivery.warehouse_id != warehouse.id:
        delivery.warehouse_id = warehouse.id

    by_id = {item.id: item for item in locked_items}
    if wanted is None:
        lines = [
            {"delivery_item_id": item.id,
             "loaded_quantity": round((item.planned_quantity or 0) - (item.loaded_quantity or 0), 3)}
            for item in locked_items
        ]
        lines = [line for line in lines if line["loaded_quantity"] > 0]
        if not lines:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Everything planned on this delivery is already loaded",
            )
    else:
        lines = wanted

    loading = _open_loading(db, org_id, delivery.delivery_partner_id)
    # The partner's open run is on another vehicle (their assigned vehicle changed): an
    # empty or fully delivered run is closed automatically, one still holding stock or
    # with deliveries out blocks with 409 VEHICLE_SESSION_CONFLICT.
    if delivery.vehicle_id and vehicle_closure_service.clear_for_vehicle(
        db, user, loading, delivery.vehicle_id,
        vehicle_closure_service.LOAD_CONFLICT_MESSAGE, "the partner loaded another vehicle",
    ):
        loading = None
    if loading is None:
        loading = VehicleLoading(
            organization_id=org_id,
            delivery_partner_id=delivery.delivery_partner_id,
            vehicle_id=delivery.vehicle_id,
            # Remembered so the end-of-day return puts unsold goods back into the
            # warehouse they came out of, not the firm's default.
            warehouse_id=warehouse.id,
            date=datetime.now(timezone.utc),
            status="active",
            load_status=vehicle_session_service.DRAFT,
        )
        db.add(loading)
        db.flush()
    else:
        if loading.warehouse_id is None:
            loading.warehouse_id = warehouse.id
        elif loading.warehouse_id != warehouse.id:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="This delivery partner's active vehicle run is loaded from another "
                       "warehouse. Close that run (end of day) before loading from "
                       f"{warehouse.name}, so returns go back to the right warehouse.",
            )
        if loading.vehicle_id is None and delivery.vehicle_id:
            loading.vehicle_id = delivery.vehicle_id

    # All the warehouse rows these lines touch, created if missing and row-locked in one
    # go, and the order lines' active holds in one query (instead of ~13 queries per line).
    # The loop below is the same line-by-line logic, in the same order, on those rows.
    with perf.stage("lock_stock"):
        mover = stock_service.BatchStockMove(
            db, org_id, warehouse.id,
            [(by_id[ln["delivery_item_id"]].product_id, by_id[ln["delivery_item_id"]].variant_id)
             for ln in lines if ln.get("delivery_item_id") in by_id],
        )
        order_item_ids = {by_id[ln["delivery_item_id"]].order_item_id for ln in lines
                          if ln.get("delivery_item_id") in by_id and by_id[ln["delivery_item_id"]].order_item_id}
        holds_by_item: dict[str, list] = {}
        if delivery.sales_order_id and order_item_ids:
            for hold in (
                db.query(StockReservation)
                .filter(
                    StockReservation.order_id == delivery.sales_order_id,
                    StockReservation.order_item_id.in_(order_item_ids),
                    StockReservation.status == "active",
                )
            ):
                holds_by_item.setdefault(hold.order_item_id, []).append(hold)

    results = []
    perf.mark("lines")
    for line in lines:
        item = by_id.get(line["delivery_item_id"])
        if item is None:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"delivery_item_id {line['delivery_item_id']} is not on this delivery",
            )
        quantity = line["loaded_quantity"]
        room = round((item.planned_quantity or 0) - (item.loaded_quantity or 0), 3)
        if quantity > room + 0.001:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"{item.product_name}: {item.loaded_quantity:g} of {item.planned_quantity:g} "
                       f"is already loaded, so at most {room:g} more can go on",
            )
        if quantity <= 0:
            continue
        if not item.product_id:
            continue

        if not mover.tracks(item.product_id):
            # Track Inventory OFF: no stock check, no warehouse movement and nothing put
            # on the vehicle run. The line still counts as loaded so the delivery can go
            # out and be confirmed (partially or in full) like any other. A hold left
            # from before tracking was switched off is used up rather than left open.
            if delivery.sales_order_id:
                _consume_holds(holds_by_item.get(item.order_item_id, []), quantity)
            item.loaded_quantity = round((item.loaded_quantity or 0) + quantity, 3)
            results.append(
                {
                    "delivery_item_id": item.id,
                    "loaded_quantity": item.loaded_quantity,
                    "warehouse_on_hand_after": 0.0,
                    "vehicle_stock_after": 0.0,
                }
            )
            continue

        on_hand = mover.on_hand(item.product_id, item.variant_id)
        if quantity > on_hand + 0.001:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"{item.product_name}: only {on_hand:g} on hand in {warehouse.name}",
            )

        # Warehouse ↓ and the ledger row for it. For a tracked product the lot and the
        # units go with it — the order line's request if it named one, else earliest
        # expiry first — and the challan then says which lot the customer received.
        order_line = db.get(SalesOrderItem, item.order_item_id) if item.order_item_id else None
        requested_batch = getattr(order_line, "batch_number", None)
        requested_serials = getattr(order_line, "serial_numbers", None)
        try:
            after, tracked = mover.move(
                item.product_id, item.variant_id,
                -quantity, "delivery_out",
                note=f"Loaded onto vehicle for {delivery.delivery_note_number}",
                created_by=user.id,
                batch={"batch_number": requested_batch} if requested_batch else None,
                serial_numbers=requested_serials,
            )
        except TrackingError as exc:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)
            ) from exc
        if tracked["batch_number"]:
            item.batch_number = tracked["batch_number"]
        if tracked["expiry_date"]:
            item.expiry_date = tracked["expiry_date"]
        if tracked["serial_numbers"]:
            item.serial_numbers = (item.serial_numbers or []) + tracked["serial_numbers"]
        # The hold is now taken rather than promised.
        if delivery.sales_order_id:
            _consume_holds(holds_by_item.get(item.order_item_id, []), quantity)
        # Vehicle ↑.
        match = next(
            (
                x for x in loading.items
                if x.product_id == item.product_id and x.variant_id == item.variant_id
            ),
            None,
        )
        if match is None:
            match = VehicleLoadingItem(
                loading_id=loading.id,
                product_id=item.product_id,
                variant_id=item.variant_id,
                product_name=item.product_name,
                loaded_qty=0,
            )
            loading.items.append(match)
        match.loaded_qty = int((match.loaded_qty or 0) + quantity)
        vehicle_session_service.mark_stock_changed(loading)

        item.loaded_quantity = round((item.loaded_quantity or 0) + quantity, 3)
        results.append(
            {
                "delivery_item_id": item.id,
                "loaded_quantity": item.loaded_quantity,
                "warehouse_on_hand_after": after,
                "vehicle_stock_after": match.loaded_qty,
            }
        )
    # One flush for every line's writes, then the catalog counters from one grouped sum.
    perf.mark("flush")
    mover.finish()
    perf.mark(None)

    # Only when this call actually loaded something new -- a retry that finds
    # nothing left to load (results empty) writes no event, so calling this
    # twice never duplicates the timeline entry.
    if results:
        previous = delivery.status
        record_history(
            db, delivery, "loaded", actor=user, previous_status=previous,
            new_status="loaded" if delivery.loaded_total > 0 else previous,
            metadata={"lines": results},
        )
    if delivery.loaded_total > 0:
        delivery.status = "loaded"
        order = db.get(SalesOrder, delivery.sales_order_id) if delivery.sales_order_id else None
        if order is not None:
            order.fulfilment_status = "loaded"
    return loading, results


def dispatch(db: Session, user: User, delivery: Delivery) -> None:
    """Send it out. Only now is the delivery live for the partner.

    A repeat on a delivery already in transit ("Start Delivery" pressed again, an app
    retry) is a no-op: dispatched_at / dispatched_by and the order are left as they are and
    no new history entry is written. Any other invalid move is refused as before."""
    _lock_and_reread(db, delivery)
    if delivery.status == "in_transit":
        return
    _require_transition(delivery.status, "in_transit")
    if delivery.loaded_total <= 0:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Nothing has been loaded onto the vehicle yet",
        )
    previous = delivery.status
    delivery.status = "in_transit"
    delivery.dispatched_at = datetime.now(timezone.utc)
    delivery.dispatched_by_id = user.id
    record_history(db, delivery, "dispatched", actor=user, previous_status=previous, new_status="in_transit")
    order = db.get(SalesOrder, delivery.sales_order_id) if delivery.sales_order_id else None
    if order is not None:
        order.fulfilment_status = "in_transit"
        if order.status == "placed":
            order.status = "processing"


def lock_delivery_row(db: Session, delivery_id: str) -> None:
    """Write-lock one delivery with a no-op UPDATE — see load() for why this and
    not SELECT ... FOR UPDATE (SQLite silently ignores the latter)."""
    db.execute(sa_update(Delivery).where(Delivery.id == delivery_id).values(status=Delivery.status))


def lock_run_for_confirm(db: Session, delivery: Delivery) -> VehicleLoading | None:
    """Lock the partner's active vehicle run, then the delivery, and re-read both.

    Always in that order — run, then delivery — so a website confirm and a delivery
    app confirm (which also moves spare units between deliveries on the run) queue
    behind one another instead of deadlocking. Anything read before this call may
    be stale: a request that waited here sees what the one ahead of it committed,
    so the hand-over is validated against the current loaded / delivered figures
    rather than the ones it started with.

    Returns the run, or None when the partner has no active one. Does not commit.
    """
    loading = (
        _open_loading(db, delivery.organization_id, delivery.delivery_partner_id)
        if delivery.delivery_partner_id else None
    )
    if loading is not None:
        db.execute(
            sa_update(VehicleLoading)
            .where(VehicleLoading.id == loading.id)
            .values(status=VehicleLoading.status)
        )
    lock_delivery_row(db, delivery.id)

    db.refresh(delivery)
    (
        db.query(DeliveryItem)
        .options(lazyload(DeliveryItem.product), lazyload(DeliveryItem.variant))
        .filter(DeliveryItem.delivery_id == delivery.id)
        .populate_existing()
        .all()
    )
    if loading is not None:
        db.refresh(loading)
        if loading.status != "active":
            return None
    return loading


CONFIRM_FINGERPRINT_KEY = "confirm_fingerprint"
CONFIRM_REPLAY_WINDOW = timedelta(minutes=30)
# A delivery still partially delivered can legitimately get a second, identical confirm (a
# second hand-over of the same quantities). Only one that arrives this soon after the first
# was recorded is treated as a retry: a retry sent after a client timeout either waited on
# the run lock for the first to commit (a gap of milliseconds) or followed within seconds,
# while a real second hand-over comes after the driver has seen the first result.
PARTIAL_RETRY_WINDOW = timedelta(seconds=30)


def confirm_fingerprint(lines, pod_photo_file_ids, signature_file_id, notes, failed, failure_reason,  # noqa: ANN001
                        receiver_name) -> str:
    """sha256 of a confirm request's content (lines summed per delivery line, POD, notes,
    outcome). Stored on the confirm's history entry so an identical retry can be recognised."""
    import hashlib
    import json

    per_line: dict[str, float] = {}
    for line in lines:
        per_line[line["delivery_item_id"]] = round(per_line.get(line["delivery_item_id"], 0.0)
                                                   + float(line["delivered_quantity"] or 0), 3)
    payload = {
        "lines": sorted(per_line.items()), "pod": sorted(pod_photo_file_ids or []), "signature": signature_file_id,
        "notes": notes or None, "failed": bool(failed), "failure_reason": failure_reason or None,
        "receiver_name": receiver_name or None,
    }
    return hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()


def _already_confirmed_with(db: Session, delivery: Delivery, fingerprint: str) -> bool:
    """Whether this request repeats the delivery's latest recorded confirm. One query.

    Same content (fingerprint) is required, and the time since that confirm was recorded
    must be within the window for the delivery's state now: CONFIRM_REPLAY_WINDOW when it is
    delivered or failed (nothing is left to hand over, so an identical confirm can only be a
    retry), PARTIAL_RETRY_WINDOW while it is partially delivered (an identical confirm later
    than that is a genuine second hand-over and is applied). Entries written before
    fingerprints were stored never match, so they behave exactly as before."""
    last = (
        db.query(DeliveryHistory)
        .filter(
            DeliveryHistory.delivery_id == delivery.id,
            DeliveryHistory.event_type.in_(["delivered", "partially_delivered", "failed"]),
        )
        .order_by(DeliveryHistory.created_at.desc())
        .first()
    )
    if last is None or (last.event_metadata or {}).get(CONFIRM_FINGERPRINT_KEY) != fingerprint:
        return False
    created = last.created_at
    if created is not None and created.tzinfo is None:
        created = created.replace(tzinfo=timezone.utc)
    window = CONFIRM_REPLAY_WINDOW if delivery.status in ("delivered", "failed") else PARTIAL_RETRY_WINDOW
    return created is None or datetime.now(timezone.utc) - created <= window


def confirm(
    db: Session,
    user: User,
    delivery: Delivery,
    lines: list[dict],
    pod_photo_file_ids: list[str],
    signature_file_id: str | None,
    notes: str | None,
    failed: bool,
    failure_reason: str | None,
    receiver_name: str | None = None,
    replay_check: bool = False,
) -> bool:
    """Record what was actually handed over. Does not commit.

    Vehicle stock falls by the **delivered** quantity only. Anything loaded but not
    handed over stays on the vehicle until a re-attempt or the end-of-day return — it
    is never silently put back into the warehouse.
    """
    # "delivered" is checked as the representative target: in this workflow the
    # states that may reach "delivered" (in_transit, partially_delivered) are
    # exactly the states that may reach "partially_delivered" too, so validating
    # against either representative target correctly gates the real outcome,
    # which is computed further down once the delivered quantity is known.
    # A submitted / approved Day-End freezes that day's vehicle stock: refuse before any write.
    from app.services import day_end_service
    day_end_service.require_stock_day_open(db, delivery.organization_id, delivery.delivery_partner_id)
    fingerprint = confirm_fingerprint(lines, pod_photo_file_ids, signature_file_id, notes, failed,
                                      failure_reason, receiver_name)
    with perf.stage("lock"):
        loading = lock_run_for_confirm(db, delivery)
    # A retry of a confirm that was already recorded (the client timed out while the first
    # request was still running, then sent it again): the lock above waited for the first
    # one to commit, so its history entry is visible now. Nothing is applied twice.
    if replay_check and _already_confirmed_with(db, delivery, fingerprint):
        return False
    previous = delivery.status
    _require_transition(delivery.status, "failed" if failed else "delivered")

    delivery.pod_photo_file_ids = list(pod_photo_file_ids or [])
    delivery.pod_signature_file_id = signature_file_id
    if notes:
        delivery.notes = notes
    if receiver_name:
        delivery.receiver_name = receiver_name
    delivery.confirmed_at = datetime.now(timezone.utc)

    if failed:
        # Nothing was handed over: the goods are still on the vehicle.
        delivery.status = "failed"
        delivery.failure_reason = failure_reason
        delivery.delivery_status = "failed"
        record_history(
            db, delivery, "failed", actor=user, previous_status=previous, new_status="failed",
            notes=failure_reason, metadata={CONFIRM_FINGERPRINT_KEY: fingerprint},
        )
        order = db.get(SalesOrder, delivery.sales_order_id) if delivery.sales_order_id else None
        if order is not None:
            order.fulfilment_status = "failed"
        notification_service.notify_delivery_status_changed(db, delivery, previous, actor_id=user.id)
        return True

    by_id = {item.id: item for item in delivery.items}
    # `loading` is the partner's active run, already locked and re-read above (the same row
    # _open_loading() returns; it used to be loaded a second time here).
    with perf.stage("lines"):
        _apply_confirm_lines(db, delivery, by_id, lines, loading)

    with perf.stage("order_fulfilment"):
        delivered = delivery.delivered_total
        planned = delivery.planned_total
        delivery.status = "delivered" if delivered + 0.001 >= planned else "partially_delivered"
        delivery.delivery_status = "delivered" if delivery.status == "delivered" else "partial"
        order = db.get(SalesOrder, delivery.sales_order_id) if delivery.sales_order_id else None
        if order is not None:
            _settle_order_fulfilment(db, order, actor_id=user.id)
            # Unpaid with a balance due: the BILL goes out on WhatsApp after the commit
            # (decided then; at most once per delivery; never fails or slows the confirm).
            from app.services import whatsapp_service
            whatsapp_service.queue_auto_bill(db, delivery)

    with perf.stage("history_events"):
        record_history(
            db, delivery, delivery.status, actor=user, previous_status=previous, new_status=delivery.status,
            metadata={
                "pod_photo_file_ids": delivery.pod_photo_file_ids,
                "pod_signature_file_id": delivery.pod_signature_file_id,
                "receiver_name": delivery.receiver_name,
                CONFIRM_FINGERPRINT_KEY: fingerprint,
            },
        )
        notification_service.notify_delivery_status_changed(db, delivery, previous, actor_id=user.id)
        queue_event(
            db,
            org_id=delivery.organization_id,
            event_name="delivery.status_changed",
            data={
                "delivery_id": delivery.id,
                "delivery_number": delivery.delivery_number,
                "sales_order_id": delivery.sales_order_id,
                "previous_status": previous,
                "new_status": delivery.status,
            },
            required_permission="deliveries:view",
        )
    return True


def _apply_confirm_lines(db: Session, delivery: Delivery, by_id: dict, lines: list[dict], loading) -> None:  # noqa: ANN001
    """The per-line part of confirm(), unchanged: validate each line against what is still
    on the vehicle, then move delivery line, vehicle run line and order line together.
    A Track Inventory OFF product never touches the vehicle run's figures."""
    untracked = stock_service.untracked_product_ids(
        db, [by_id[ln["delivery_item_id"]].product_id for ln in lines if ln.get("delivery_item_id") in by_id]
    )
    for line in lines:
        item = by_id.get(line["delivery_item_id"])
        if item is None:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"delivery_item_id {line['delivery_item_id']} is not on this delivery",
            )
        quantity = line["delivered_quantity"]
        room = round((item.loaded_quantity or 0) - (item.delivered_quantity or 0), 3)
        if quantity > room + 0.001:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"{item.product_name}: only {room:g} of what was loaded is still "
                       f"on the vehicle",
            )
        if quantity <= 0:
            continue
        item.delivered_quantity = round((item.delivered_quantity or 0) + quantity, 3)
        # Vehicle stock falls by what was handed over.
        if loading is not None and item.product_id not in untracked:
            match = next(
                (
                    x for x in loading.items
                    if x.product_id == item.product_id and x.variant_id == item.variant_id
                ),
                None,
            )
            if match is not None:
                match.delivered_qty = int((match.delivered_qty or 0) + quantity)
        # And the order line records what the customer actually received.
        if item.order_item_id:
            order_item = db.get(SalesOrderItem, item.order_item_id)
            if order_item is not None:
                order_item.delivered_quantity = round(
                    (order_item.delivered_quantity or 0) + quantity, 3
                )


def _settle_order_fulfilment(db: Session, order: SalesOrder, actor_id: str | None = None) -> None:
    """The order is delivered once every line has been, across all its deliveries."""
    ordered = sum(item.quantity or 0 for item in order.items)
    delivered = sum(item.delivered_quantity or 0 for item in order.items)
    if delivered <= 0:
        return
    if delivered + 0.001 >= ordered:
        previous_status = order.status
        order.fulfilment_status = "delivered"
        order.status = "completed"
        notification_service.notify_order_status_changed(db, order, previous_status, actor_id=actor_id)
    else:
        order.fulfilment_status = "partially_delivered"
        order.status = "processing"
    # Every confirmed delivery, part or full: WhatsApp any of the order's invoices not sent yet.
    from app.services import whatsapp_service
    whatsapp_service.queue_invoice(db, order)


def delivery_list_context(db: Session, deliveries: list[Delivery]) -> dict:
    """Everything the delivery response looks up per delivery and per line, loaded for a
    whole page at once -- a fixed number of queries however many deliveries (and lines)
    the page holds. Rows loaded here stay in the session, so the db.get() calls made
    while building each response are answered without a query."""
    ctx: dict = {"order_invoices": {}, "delivery_invoices": {}, "stock": {}, "order_reservations": {},
                 "order_items": {}}
    if not deliveries:
        return ctx
    keep = ctx["_keep"] = []  # strong references: the session's identity map is weak
    delivery_ids = [d.id for d in deliveries]

    # The order lines behind every delivery line (their locked prices), in one query.
    order_item_ids = {i.order_item_id for d in deliveries for i in (d.items or []) if i.order_item_id}
    if order_item_ids:
        ctx["order_items"] = {
            oi.id: oi for oi in db.query(SalesOrderItem).options(lazyload("*"))
            .filter(SalesOrderItem.id.in_(order_item_ids))
        }
    order_ids = {d.sales_order_id for d in deliveries if d.sales_order_id}

    partner_ids = {d.delivery_partner_id for d in deliveries if d.delivery_partner_id}
    if partner_ids:
        keep += db.query(User).filter(User.id.in_(partner_ids)).all()
    orders = {o.id: o for o in (d.sales_order for d in deliveries) if o is not None}
    missing = order_ids - set(orders)
    if missing:
        orders.update({o.id: o for o in db.query(SalesOrder).filter(SalesOrder.id.in_(missing))})
    keep += list(orders.values())
    ctx["credit_views"] = credit_display_service.views(
        db, deliveries[0].organization_id, {o.customer_id for o in orders.values()})
    finished = {d.customer_id or (orders[d.sales_order_id].customer_id if d.sales_order_id in orders else None)
                for d in deliveries if d.status in FINISHED_DELIVERY_STATUSES}
    ctx["as_of_rows"] = _as_of_rows(db, deliveries[0].organization_id, {c for c in finished if c})
    warehouse_ids = {o.warehouse_id for o in orders.values() if o.warehouse_id}
    warehouse_ids |= {d.warehouse_id for d in deliveries if d.warehouse_id}
    if warehouse_ids:
        keep += db.query(Warehouse).filter(Warehouse.id.in_(warehouse_ids)).all()

    invoice_filter = Invoice.delivery_id.in_(delivery_ids)
    if order_ids:
        invoice_filter = invoice_filter | Invoice.order_id.in_(order_ids)
    # Only the invoices' own amounts are read: none of their relationships is loaded.
    for inv in db.query(Invoice).options(lazyload("*")).filter(invoice_filter, Invoice.is_credit_note.is_(False)):
        keep.append(inv)
        if inv.order_id in order_ids:
            ctx["order_invoices"].setdefault(inv.order_id, []).append(inv)
        if inv.delivery_id is not None:
            ctx["delivery_invoices"].setdefault(inv.delivery_id, []).append(inv)

    stock_keys = []
    for d in deliveries:
        wh = resolve_delivery_warehouse(db, d)
        if wh is None:
            continue
        stock_keys += [(wh.id, i.product_id, i.variant_id) for i in (d.items or []) if i.product_id]
    if stock_keys:
        # A line only counts its own order's reservations for the same warehouse and
        # product -- all among the rows the stock figures load anyway.
        reservations: list = []
        ctx["stock"] = stock_service.stock_summaries(db, stock_keys, reservations_out=reservations)
        for h in reservations:
            if h.order_id in order_ids:
                ctx["order_reservations"].setdefault(h.order_id, []).append(h)
    return ctx


def sync_delivery_view(db: Session, delivery: Delivery, ctx: dict | None = None) -> dict:
    """The extra fields the response carries beyond the columns.

    Built as plain dicts merged onto DeliveryOut via setattr() (see
    routers/deliveries.py::_delivery_out), which bypasses Pydantic field
    validation — so the Order status embedded here must already be the
    public value; DeliveryOut/DeliveryOrderBrief's own validators only
    protect callers that construct them the normal (model_validate) way.
    """
    order = db.get(SalesOrder, delivery.sales_order_id) if delivery.sales_order_id else None
    order_public_status = public_order_status(order.status) if order is not None else None
    return {
        # `delivery_number` and `order_id` come off the model as properties.
        "order_number": order.order_number if order is not None else None,
        "order_status": order_public_status,
        "order_total": order.total if order is not None else None,
        "fulfilment_status": order.fulfilment_status if order is not None else None,
        "order": {
            "id": order.id,
            "order_number": order.order_number,
            "status": order_public_status,
            "fulfilment_status": order.fulfilment_status,
            "total": order.total,
        } if order is not None else None,
        "amount_due": amount_due(db, delivery, ctx),
        "order_remaining_balance": order_remaining_balance(db, delivery, ctx),
        "previous_pending_balance": previous_pending_balance(db, delivery, ctx),
        "pod": {
            "photo_file_ids": list(delivery.pod_photo_file_ids or []),
            "signature_file_id": delivery.pod_signature_file_id,
        },
    }


def line_pricing(order_item: SalesOrderItem | None, quantity: float) -> dict:
    """A delivery line's price fields from its LOCKED order line (never the product's
    current price): unit price, discount %, GST rate, and the value before tax for
    `quantity` units -- the order line's own value before tax, pro rata, so a full
    delivery shows exactly the order page's line total. All null without an order line."""
    empty = {"unit_price": None, "discount_percent": None, "tax_rate": None, "line_total": None}
    if order_item is None:
        return empty
    ordered = float(order_item.quantity or 0)
    unit_price = float(order_item.unit_price or 0)
    discount_percent = order_item.discount_percent
    if not discount_percent and order_item.discount and ordered and unit_price:
        # Discount given as an amount: shown as the equivalent percentage.
        discount_percent = round(float(order_item.discount) / (unit_price * ordered) * 100, 2)
    line_total = None
    if ordered > 0:
        line_total = round(float(order_item.line_total or 0) * float(quantity or 0) / ordered, 2)
    return {
        "unit_price": unit_price,
        "discount_percent": float(discount_percent or 0),
        "tax_rate": float(order_item.tax_rate) if order_item.tax_rate is not None else None,
        "line_total": line_total,
    }
