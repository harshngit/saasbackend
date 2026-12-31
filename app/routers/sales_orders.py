from datetime import date, datetime, timezone

from fastapi import APIRouter, Depends, File, HTTPException, Query, Response, UploadFile, status
from sqlalchemy import or_
from sqlalchemy import update as sa_update
from sqlalchemy.orm import Session, joinedload, lazyload, selectinload

from app.core import business_time, partner_scope, perf, scoping, workflow
from app.core.database import get_db
from app.core.deps import require_entitlement, require_permission, require_unlocked_org
from app.core.excel_import import ImportSummaryOut
from app.core.realtime import queue_event
from app.services.order_import_service import get_order_template, import_orders_from_file
from app.models import (
    Customer,
    CustomerPayment,
    CustomerPaymentAllocation,
    Delivery,
    DeliveryCollection,
    DeliveryCollectionAllocation,
    Invoice,
    Role,
    SalesOrder,
    StockReservation,
    User,
    UserRole,
    Vehicle,
    Warehouse,
)
from app.core.pagination import paginate
from app.schemas.pagination import PaginatedResponse
from app.schemas.customer import CustomerPaymentOut
from app.schemas.sales_order import (
    OrderWarehouseBrief,
    AssignDeliveryBody,
    BulkDelete,
    BulkDeleteResult,
    CancelBody,
    OrderCreate,
    OrderListSummary,
    OrderOut,
    OrderPaymentCreate,
    OrderPaymentSummary,
    OrderUpdate,
    PickupConfirmRequest,
    RejectBody,
    UserBrief,
)
from app.services import (
    credit_display_service, delivery_service, lookup_service, notification_service, order_service,
    payment_service, stock_service,
)

router = APIRouter(
    prefix="/orders",
    tags=["sales_orders"],
    dependencies=[Depends(require_entitlement("sales.orders"))],
)

_view = require_permission("sales_orders", "view")
_create = require_permission("sales_orders", "create")
_approve = require_permission("sales_orders", "approve")
_edit = require_permission("sales_orders", "edit")
_delete = require_permission("sales_orders", "delete")



def _org_id(user: User) -> str:
    if not user.organization_id:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="No organization on this account")
    return user.organization_id


def _is_delivery_partner(db: Session, partner: User) -> bool:
    """Verify that the target user is a legitimate delivery partner."""
    return delivery_service.is_delivery_partner(db, partner)


def _owned(db: Session, order_id: str, org_id: str, user: User | None = None) -> SalesOrder:
    """The order, if this user may see it. Accepts the UUID or the human-facing code
    (order_number, sales_order_number).

    Pass `user` on anything a field role can reach: out of their scope reads as
    "not found", so they cannot probe the firm's order ids."""
    record = lookup_service.by_id_or_code(
        db, SalesOrder, order_id, org_id, SalesOrder.order_number, SalesOrder.sales_order_number
    )
    # Team Scope widens only the true CRM-ownership field (salesperson_id) to
    # teammates -- created_by/assigned_delivery_partner_id stay "this user
    # only" concepts even under team scope, same as they always were under
    # own scope. See app.core.scoping.owns_record's team_attributes param.
    out_of_scope = user is not None and not scoping.owns_record(
        db, user, record, "created_by", "salesperson_id", "assigned_delivery_partner_id",
        team_attributes=("salesperson_id",),
    ) if record is not None else False
    if out_of_scope and user is not None and partner_scope.applies(db, user):
        # An own-scope Delivery Partner also reaches the orders they deliver.
        out_of_scope = not partner_scope.sees_order(db, user, record)
    if record is None or out_of_scope:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Sales order not found")
    return record


# How a page of orders is loaded for _order_out: deliveries, invoices and the customer
# are only read for their own columns, so none of their relationships (a customer's
# collections and payments, a delivery's lines, customer and vehicle...) is loaded.
_ORDER_LIST_LOADING = (
    selectinload(SalesOrder.deliveries).lazyload("*"),
    selectinload(SalesOrder.invoices).lazyload("*"),
    joinedload(SalesOrder.customer).lazyload("*"),
)


# A payment in the order response (CustomerPaymentOut) reads its invoice's and its
# delivery collection's own columns, the collector and the splits -- not the invoice's
# or collection's relationships, which would otherwise load in a chain.
_PAYMENT_LOADING = (
    selectinload(CustomerPayment.invoice).lazyload("*"),
    selectinload(CustomerPayment.delivery_collection).lazyload("*"),
    joinedload(CustomerPayment.allocations).lazyload("*"),
)


def _order_context(db: Session, orders: list[SalesOrder]) -> dict:
    """Everything _order_out looks up per order, loaded for a whole page at once -- a
    fixed number of queries however many orders the page holds. Loaded rows stay in the
    session, so the db.get() calls in _order_out are answered without a query."""
    ids = [o.id for o in orders]
    ctx: dict = {"stock": {}, "direct_colls": {}, "alloc_colls": {}, "direct_payments": {}, "alloc_payments": {}}
    if not ids:
        return ctx
    org_ids = {o.organization_id for o in orders}
    keep = ctx["_keep"] = []  # strong references: the session's identity map is weak

    warehouse_ids = {o.warehouse_id for o in orders if o.warehouse_id}
    if warehouse_ids:
        keep += db.query(Warehouse).filter(Warehouse.id.in_(warehouse_ids)).all()
    partner_ids = {o.assigned_delivery_partner_id for o in orders if o.assigned_delivery_partner_id}
    if partner_ids:
        keep += db.query(User).filter(User.id.in_(partner_ids)).all()
    customer_ids = {o.customer_id for o in orders if o.customer_id and o.customer is None}
    if customer_ids:
        keep += db.query(Customer).filter(Customer.id.in_(customer_ids)).all()

    stock_keys = []
    for order in orders:
        if order.warehouse_id:
            stock_keys += [(order.warehouse_id, i.product_id, i.variant_id) for i in order.items if i.product_id]
    ctx["stock"] = stock_service.stock_summaries(db, stock_keys)

    id_set = set(ids)
    # Collections, ONE query for both kinds: those taken against a page order directly, and
    # those allocated to an invoice of a page order (outer join through the allocations).
    seen_colls: set[str] = set()
    for c, a, alloc_order_id in (
        db.query(DeliveryCollection, DeliveryCollectionAllocation, Invoice.order_id)
        .options(lazyload("*"), selectinload(DeliveryCollection.allocations).lazyload("*"))
        .outerjoin(DeliveryCollectionAllocation,
                   DeliveryCollectionAllocation.delivery_collection_id == DeliveryCollection.id)
        .outerjoin(Invoice, DeliveryCollectionAllocation.invoice_id == Invoice.id)
        .filter(
            DeliveryCollection.organization_id.in_(org_ids),
            DeliveryCollection.reconciliation_status == "recorded",
            or_(DeliveryCollection.sales_order_id.in_(ids), Invoice.order_id.in_(ids)),
        )
        # Oldest first, as the two separate (unordered) reads returned them in practice.
        .order_by(DeliveryCollection.created_at, DeliveryCollection.id)
    ):
        if c.sales_order_id in id_set and c.id not in seen_colls:
            seen_colls.add(c.id)
            ctx["direct_colls"].setdefault(c.sales_order_id, []).append(c)
        if a is not None and alloc_order_id in id_set:
            ctx["alloc_colls"].setdefault(alloc_order_id, []).append((a, c))
    # Payments, ONE query for both kinds in the same way: paid against a page order, or
    # allocated to an invoice of one.
    seen_payments: set[str] = set()
    for pmt, alloc_order_id in (
        db.query(CustomerPayment, Invoice.order_id)
        .options(*_PAYMENT_LOADING)
        .outerjoin(CustomerPaymentAllocation, CustomerPaymentAllocation.customer_payment_id == CustomerPayment.id)
        .outerjoin(Invoice, CustomerPaymentAllocation.invoice_id == Invoice.id)
        .filter(
            CustomerPayment.organization_id.in_(org_ids),
            or_(CustomerPayment.order_id.in_(ids), Invoice.order_id.in_(ids)),
        )
        .order_by(CustomerPayment.created_at, CustomerPayment.id)
    ):
        if pmt.order_id in id_set and pmt.id not in seen_payments:
            seen_payments.add(pmt.id)
            ctx["direct_payments"].setdefault(pmt.order_id, []).append(pmt)
        if alloc_order_id in id_set:
            ctx["alloc_payments"].setdefault(alloc_order_id, []).append(pmt)
    # Previous balance of orders whose latest delivery is finished is read as of its
    # confirmation: every such customer's invoices and payments, in three queries.
    finished = {}
    for o in orders:
        d = _latest(o.deliveries, lambda d, o=o: d.organization_id == o.organization_id and d.status != "cancelled")
        if o.customer_id and d is not None and d.status in delivery_service.FINISHED_DELIVERY_STATUSES:
            finished.setdefault(o.organization_id, set()).add(o.customer_id)
    for org_id, cids in finished.items():
        ctx.setdefault("as_of_rows", {}).update(delivery_service._as_of_rows(db, org_id, cids))
    # Display-only credit figures for every customer on the page, in three queries.
    for org_id in org_ids:
        ctx.setdefault("credit_views", {}).update(credit_display_service.views(
            db, org_id, {o.customer_id for o in orders if o.organization_id == org_id},
            [o.customer for o in orders if o.organization_id == org_id]))
    return ctx


def _latest(rows, keep) -> object | None:  # noqa: ANN001
    """The newest row (by created_at) passing `keep` -- what ORDER BY created_at DESC LIMIT 1 returned."""
    best = None
    for row in rows:
        if keep(row) and (best is None or row.created_at > best.created_at):
            best = row
    return best


def _previous_balance(db: Session, order: SalesOrder, cust: Customer | None,
                      credit_view, ctx: dict | None) -> float:  # noqa: ANN001
    """The customer's balance before this order, matching GET /deliveries for its delivery:
    ledger outstanding minus this order's invoices at their credited due (never below 0),
    or, once the order's latest delivery is finished, the balance as of its confirmation."""
    if cust is None:
        return 0.0
    latest_del = _latest(order.deliveries, lambda d: d.organization_id == order.organization_id
                         and d.status != "cancelled")
    if latest_del is not None and latest_del.status in delivery_service.FINISHED_DELIVERY_STATUSES:
        return delivery_service.previous_balance_as_of(db, latest_del, cust, ctx)
    own_unpaid = sum(
        credit_view.invoice_due.get(i.id, max((i.total or 0.0) - (i.amount_paid or 0.0), 0.0))
        if credit_view is not None else max((i.total or 0.0) - (i.amount_paid or 0.0), 0.0)
        for i in order.invoices
        if i.organization_id == order.organization_id and not i.is_credit_note
    )
    return round(max(float(cust.outstanding_balance or 0.0) - own_unpaid, 0.0), 2)


def _order_out(db: Session, order: SalesOrder, warnings: list[str] | None = None,
               ctx: dict | None = None) -> OrderOut:
    """The order plus what the warehouse now holds for it, so the sales screen sees
    the effect of placing it without a second call.

    `ctx` (from _order_context) carries the per-order lookups preloaded for a list page;
    without it every lookup is queried here, as for a single order."""
    out = OrderOut.model_validate(order)
    if order.warehouse_id:
        wh = db.get(Warehouse, order.warehouse_id)
        if wh is not None and wh.organization_id == order.organization_id:
            out.warehouse = OrderWarehouseBrief.model_validate(wh)
            out.warehouse_name = wh.name
        seen: set[tuple[str, str | None]] = set()
        summary = []
        if ctx is None:
            # Same figures as stock_summary per item, in two queries instead of two per item.
            batch = stock_service.stock_summaries(
                db, [(order.warehouse_id, i.product_id, i.variant_id) for i in order.items if i.product_id]
            )
        for item in order.items:
            key = (item.product_id, item.variant_id)
            if not item.product_id or key in seen:
                continue
            seen.add(key)
            if ctx is not None:
                summary.append(ctx["stock"][(order.warehouse_id, item.product_id, item.variant_id)])
            else:
                summary.append(batch[(order.warehouse_id, item.product_id, item.variant_id)])
        out.stock_summary = summary
    out.warnings = warnings or []

    # Ensure delivery and invoice references are populated
    if not out.delivery_id and ctx is not None:
        latest_del = _latest(order.deliveries, lambda d: d.organization_id == order.organization_id
                             and d.status != "cancelled")
        if latest_del:
            out.delivery_id = latest_del.id
            out.delivery_number = latest_del.delivery_note_number
    elif not out.delivery_id:
        latest_del = (
            db.query(Delivery)
            .filter(
                Delivery.sales_order_id == order.id,
                Delivery.organization_id == order.organization_id,
                Delivery.status != "cancelled",
            )
            .order_by(Delivery.created_at.desc())
            .first()
        )
        if latest_del:
            out.delivery_id = latest_del.id
            out.delivery_number = latest_del.delivery_note_number

    # Populate Delivery Proof URL
    from app.core.files import normalize_file_url
    if order.delivery_proof_url:
        out.delivery_proof_url = normalize_file_url(order.delivery_proof_url)
    elif out.delivery_id:
        deliv = db.get(Delivery, out.delivery_id)
        if deliv and deliv.pod_photo_file_ids:
            first_pod = deliv.pod_photo_file_ids[0]
            out.delivery_proof_url = normalize_file_url(str(first_pod))
        else:
            out.delivery_proof_url = None
    else:
        out.delivery_proof_url = None

    if not out.invoice_id and ctx is not None:
        latest_inv = _latest(order.invoices, lambda i: i.organization_id == order.organization_id
                             and not i.is_credit_note)
        if latest_inv:
            out.invoice_id = latest_inv.id
            out.invoice_number = latest_inv.invoice_number
    elif not out.invoice_id:
        latest_inv = (
            db.query(Invoice)
            .filter(
                Invoice.order_id == order.id,
                Invoice.organization_id == order.organization_id,
                Invoice.is_credit_note.is_(False),
            )
            .order_by(Invoice.created_at.desc())
            .first()
        )
        if latest_inv:
            out.invoice_id = latest_inv.id
            out.invoice_number = latest_inv.invoice_number

    # Fallback source for historical rows
    if order.source == "office":
        out.source = "quotation" if order.quotation_id else "direct"

    # Populate Financial Summary
    cust = order.customer or (db.get(Customer, order.customer_id) if order.customer_id else None)
    out.current_order_amount = round(float(order.total or 0.0), 2)

    # Paid / remaining across ALL the order's payable invoices (partial deliveries can give an
    # order several), so Order Detail always adds up to what its invoices say.
    order_invs = [i for i in order.invoices
                  if i.organization_id == order.organization_id and payment_service.is_payable(i)]
    inv_status = None
    if order_invs:
        out.paid_amount, out.remaining_balance, inv_status = payment_service.order_totals(order_invs)
    else:
        out.paid_amount = 0.0
        out.remaining_balance = out.current_order_amount

    # Display only: the customer's credit notes and unattached credit (advances) applied
    # oldest invoice first, so the order never shows more owed than the ledger
    # (credit_display_service). paid_amount and the stored invoices are unchanged.
    credit_cache = ctx.setdefault("credit_views", {}) if ctx is not None else {}
    if order.customer_id and order.customer_id not in credit_cache:
        credit_cache.update(credit_display_service.views(db, order.organization_id, [order.customer_id]))
    credit_view = credit_cache.get(order.customer_id) if order.customer_id else None
    if credit_view is not None:
        if order_invs:
            shown = round(sum(
                credit_view.invoice_due.get(i.id, max(payment_service.outstanding(i), 0.0)) for i in order_invs
            ), 2)
        else:
            shown = credit_view.order_due(order.id, out.current_order_amount)
        if shown < out.remaining_balance:
            out.remaining_balance = shown
            if shown <= 0.01 and out.current_order_amount > 0:
                inv_status = "paid"

    # Previous balance = what the customer owed BEFORE this order, the same figure the
    # delivery endpoints show (delivery_service.previous_pending_balance): the ledger
    # outstanding already holds this order's own invoices, so they are taken out at their
    # credited due; a finished delivery shows the balance as of its confirmation.
    # Display only, nothing written.
    prev_bal = _previous_balance(db, order, cust, credit_view, ctx)
    out.previous_balance = prev_bal
    out.total_due = round(prev_bal + out.remaining_balance, 2)

    # Populate Enhanced Order Flow Fields
    if order.fulfilment_method == "pickup":
        out.delivery_method = "takeaway"
    elif order.fulfilment_method == "delivery":
        out.delivery_method = "home_delivery"
    else:
        out.delivery_method = order.fulfilment_method

    # Calculate unreconciled collections recorded against this order or its invoices
    direct_colls = ctx["direct_colls"].get(order.id, []) if ctx is not None else (
        db.query(DeliveryCollection)
        .filter(
            DeliveryCollection.organization_id == order.organization_id,
            DeliveryCollection.sales_order_id == order.id,
            DeliveryCollection.reconciliation_status == "recorded",
        )
        .all()
    )

    alloc_colls = ctx["alloc_colls"].get(order.id, []) if ctx is not None else (
        db.query(DeliveryCollectionAllocation, DeliveryCollection)
        .join(DeliveryCollection, DeliveryCollectionAllocation.delivery_collection_id == DeliveryCollection.id)
        .join(Invoice, DeliveryCollectionAllocation.invoice_id == Invoice.id)
        .filter(
            DeliveryCollection.organization_id == order.organization_id,
            Invoice.order_id == order.id,
            DeliveryCollection.reconciliation_status == "recorded",
        )
        .all()
    )

    unreconciled_coll_map: dict[str, float] = {}
    for c in direct_colls:
        if not c.allocations:
            unreconciled_coll_map[c.id] = float(c.amount or 0.0)

    for a, c in alloc_colls:
        unreconciled_coll_map[c.id] = unreconciled_coll_map.get(c.id, 0.0) + float(a.amount or 0.0)

    unreconciled_amount = round(sum(unreconciled_coll_map.values()), 2)
    unreconciled_count = len(unreconciled_coll_map)

    out.unreconciled_collection_amount = unreconciled_amount
    out.unreconciled_collection_count = unreconciled_count

    if inv_status:
        st = inv_status
        if st in ("unpaid", "pending"):
            out.payment_status = "pending_reconciliation" if unreconciled_amount > 0 else "pending"
        elif st == "partial":
            out.payment_status = "pending_reconciliation" if (unreconciled_amount > 0 and out.remaining_balance <= unreconciled_amount) else "partial"
        else:
            out.payment_status = st
    else:
        out.payment_status = "pending_reconciliation" if unreconciled_amount > 0 else "pending"

    out.remaining_amount = out.remaining_balance

    if order.assigned_delivery_partner_id:
        partner_user = db.get(User, order.assigned_delivery_partner_id)
        if partner_user:
            out.delivery_partner = UserBrief.model_validate(partner_user)
        else:
            out.delivery_partner = None
    else:
        out.delivery_partner = None

    direct_payments = ctx["direct_payments"].get(order.id, []) if ctx is not None else (
        db.query(CustomerPayment)
        .filter(
            CustomerPayment.organization_id == order.organization_id,
            CustomerPayment.order_id == order.id,
        )
        .all()
    )

    alloc_payments = ctx["alloc_payments"].get(order.id, []) if ctx is not None else (
        db.query(CustomerPayment)
        .join(CustomerPaymentAllocation, CustomerPaymentAllocation.customer_payment_id == CustomerPayment.id)
        .join(Invoice, CustomerPaymentAllocation.invoice_id == Invoice.id)
        .filter(
            CustomerPayment.organization_id == order.organization_id,
            Invoice.order_id == order.id,
        )
        .all()
    )

    seen_payment_ids: set[str] = set()
    order_payments: list[CustomerPayment] = []
    for p in direct_payments + alloc_payments:
        if p.id not in seen_payment_ids:
            seen_payment_ids.add(p.id)
            order_payments.append(p)

    out.payments = [CustomerPaymentOut.model_validate(p) for p in order_payments]

    return out


def _validate_order_for_deletion(db: Session, order: SalesOrder) -> None:
    """Validate that a sales order can be safely deleted without breaking financial,
    inventory, or logistics integrity."""
    if order.fulfilment_status in workflow.DISPATCHED_FULFILMENT or order.status == "completed":
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Order {order.order_number} has already progressed ({order.fulfilment_status or order.status}) "
                   "and cannot be deleted. Use returns or cancellation flows.",
        )

    # Check for active (non-cancelled / non-credit-note) invoices
    active_invoices = (
        db.query(Invoice)
        .filter(
            Invoice.order_id == order.id,
            Invoice.organization_id == order.organization_id,
            Invoice.is_credit_note.is_(False),
            Invoice.status != "cancelled",
        )
        .all()
    )
    if active_invoices:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Cannot delete an order with existing invoices. Credit note / void the invoice first.",
        )

    # Check for active deliveries
    active_deliveries = (
        db.query(Delivery)
        .filter(
            Delivery.sales_order_id == order.id,
            Delivery.organization_id == order.organization_id,
            Delivery.status != "cancelled",
        )
        .all()
    )
    if active_deliveries:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Cannot delete order {order.order_number} because active deliveries exist. Cancel deliveries first.",
        )

    # Check for recorded payments or delivery collections
    payments_count = (
        db.query(CustomerPayment)
        .filter(
            CustomerPayment.order_id == order.id,
            CustomerPayment.organization_id == order.organization_id,
        )
        .count()
    )
    collections_count = (
        db.query(DeliveryCollection)
        .filter(
            DeliveryCollection.sales_order_id == order.id,
            DeliveryCollection.organization_id == order.organization_id,
        )
        .count()
    )
    if payments_count > 0 or collections_count > 0:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Cannot delete order {order.order_number} because payments or collections are recorded against it.",
        )


@router.post("/bulk-delete", response_model=BulkDeleteResult)
@router.delete("/bulk-delete", response_model=BulkDeleteResult)
def bulk_delete_orders(

    payload: BulkDelete,
    user: User = Depends(_delete),
    _unlocked: User = Depends(require_unlocked_org),
    db: Session = Depends(get_db),
) -> BulkDeleteResult:
    """Permanently delete multiple sales orders atomically.

    Accepts a list of order IDs (UUIDs or order numbers). Validates all orders
    against data scope and business deletion guards. If ANY order cannot be
    safely deleted, the entire transaction is aborted and rolled back.
    """
    org_id = _org_id(user)
    unique_ids = list(dict.fromkeys(payload.ids))
    if not unique_ids:
        return BulkDeleteResult(deleted=0)

    orders: list[SalesOrder] = []
    for oid in unique_ids:
        order = _owned(db, oid, org_id, user)
        orders.append(order)

    for order in orders:
        _validate_order_for_deletion(db, order)

    for order in orders:
        stock_service.release_for_order(db, order.id)
        queue_event(
            db,
            org_id=order.organization_id,
            event_name="order.deleted",
            data={
                "order_id": order.id,
                "order_number": order.order_number,
            },
            required_permission="sales_orders:view",
        )
        db.delete(order)

    db.commit()
    return BulkDeleteResult(deleted=len(orders))


from app.core.sorting import apply_sorting
from sqlalchemy import func, select

ORDER_SORTABLE_FIELDS = {
    "order_number": SalesOrder.order_number,
    "customer": select(Customer.name).where(Customer.id == SalesOrder.customer_id).scalar_subquery(),
    "customer_name": select(Customer.name).where(Customer.id == SalesOrder.customer_id).scalar_subquery(),
    "order_date": SalesOrder.order_date,
    "date": SalesOrder.order_date,
    "sales_officer": select(User.name).where(User.id == func.coalesce(SalesOrder.salesperson_id, SalesOrder.created_by)).scalar_subquery(),
    "delivery_partner": select(User.name).where(User.id == SalesOrder.assigned_delivery_partner_id).scalar_subquery(),
    "vehicle": select(Vehicle.vehicle_number).select_from(Delivery).join(Vehicle, Vehicle.id == Delivery.vehicle_id).where(Delivery.sales_order_id == SalesOrder.id, Delivery.status != "cancelled").limit(1).scalar_subquery(),
    "total": SalesOrder.total,
    "total_amount": SalesOrder.total,
    "status": SalesOrder.status,
    "order_status": SalesOrder.status,
    "fulfilment_status": SalesOrder.fulfilment_status,
    "delivery_status": SalesOrder.fulfilment_status,
    "delivery_date": SalesOrder.delivery_date,
    "created_at": SalesOrder.created_at,
    # Recent activity: last time the order row changed (status, edit, invoice/delivery sync).
    "updated_at": SalesOrder.updated_at,
}


# The internal statuses behind each public Order status (workflow.PUBLIC_ORDER_STATUS).
_PUBLIC_STATUS_GROUPS: dict[str, tuple[str, ...]] = {}
for _internal, _public in workflow.PUBLIC_ORDER_STATUS.items():
    _PUBLIC_STATUS_GROUPS[_public] = _PUBLIC_STATUS_GROUPS.get(_public, ()) + (_internal,)


def _filtered_orders(
    db: Session,
    user: User,
    status_filter: str | None,
    fulfilment_status: str | None,
    customer_id: str | None,
    assigned_delivery_partner_id: str | None,
    search: str | None,
    date_from: date | None,
    date_to: date | None,
    source: str | None,
):
    """The orders GET /orders lists and GET /orders/summary counts -- one set of filters,
    so the summary cards always add up to what the list shows."""
    org_id = _org_id(user)
    query = db.query(SalesOrder).filter(SalesOrder.organization_id == org_id)
    if status_filter:
        mapped = workflow.LEGACY_ORDER_STATUS.get(status_filter)
        if status_filter == "confirmed":
            # The public status: placed, processing and awaiting approval all read as
            # "confirmed" (the legacy mapping matched only processing + reserved).
            query = query.filter(SalesOrder.status.in_(_PUBLIC_STATUS_GROUPS["confirmed"]))
        elif mapped and status_filter not in workflow.ORDER_STATUSES:
            new_status, fulfilment = mapped
            query = query.filter(
                SalesOrder.status == new_status, SalesOrder.fulfilment_status == fulfilment
            )
        else:
            query = query.filter(SalesOrder.status == status_filter)
    if fulfilment_status:
        query = query.filter(SalesOrder.fulfilment_status == fulfilment_status)
    if customer_id:
        query = query.filter(SalesOrder.customer_id == customer_id)
    if assigned_delivery_partner_id:
        query = query.filter(SalesOrder.assigned_delivery_partner_id == assigned_delivery_partner_id)
    if search:
        query = query.filter(SalesOrder.order_number.ilike(f"%{search}%"))
    if source:
        query = query.filter(SalesOrder.source == source)
    if date_from or date_to:
        if date_from and date_to and date_from > date_to:
            raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                                detail="date_from must not be after date_to")
        # Organization-local calendar days, both inclusive, on the order date (the
        # creation time when no order date was entered) -- as the reports read it.
        tz = business_time.org_timezone(db, org_id)
        order_day = func.coalesce(SalesOrder.order_date, SalesOrder.created_at)
        if date_from:
            query = query.filter(order_day >= business_time.day_start(date_from, tz))
        if date_to:
            query = query.filter(order_day <= business_time.day_end(date_to, tz))
    if partner_scope.applies(db, user):
        return query.filter(partner_scope.order_condition(user))
    return scoping.owned_by(
        query, db, user,
        SalesOrder.created_by, SalesOrder.salesperson_id, SalesOrder.assigned_delivery_partner_id,
        team_columns=(SalesOrder.salesperson_id,),
    )


_STATUS_QUERY_DESCRIPTION = "draft | confirmed | completed | cancelled. Filter orders by public status."
_DATE_DESCRIPTION = "YYYY-MM-DD: an organization calendar day, inclusive, on the order date"
_SOURCE_DESCRIPTION = "direct | quotation | office | delivery_vehicle"


@router.get("", response_model=PaginatedResponse[OrderOut])
def list_orders(
    user: User = Depends(_view),
    status_filter: str | None = Query(default=None, alias="status", description=_STATUS_QUERY_DESCRIPTION),
    fulfilment_status: str | None = Query(
        default=None,
        description="not_started | reserved | planned | loaded | in_transit | "
                    "partially_delivered | delivered | failed",
    ),
    customer_id: str | None = Query(default=None),
    assigned_delivery_partner_id: str | None = Query(default=None),
    search: str | None = Query(default=None, description="matches order_number"),
    date_from: date | None = Query(default=None, description=_DATE_DESCRIPTION),
    date_to: date | None = Query(default=None, description=_DATE_DESCRIPTION),
    source: str | None = Query(default=None, description=_SOURCE_DESCRIPTION),
    page: int = Query(default=1, ge=1, description="Page number (1-indexed)"),
    page_size: int = Query(default=10, ge=1, le=100, description="Items per page (default 10)"),
    sort_by: str | None = Query(default=None, description="Field to sort by"),
    sort_order: str | None = Query(default=None, description="Sort order: asc or desc"),
    db: Session = Depends(get_db),
) -> PaginatedResponse[OrderOut]:
    query = _filtered_orders(db, user, status_filter, fulfilment_status, customer_id,
                             assigned_delivery_partner_id, search, date_from, date_to, source)
    query = apply_sorting(
        query,
        sort_by=sort_by,
        sort_order=sort_order,
        allowed_fields=ORDER_SORTABLE_FIELDS,
        default_order=[SalesOrder.created_at.desc(), SalesOrder.id.desc()],
        secondary_key=SalesOrder.id.desc(),
    )
    query = query.options(*_ORDER_LIST_LOADING)
    items, total, page, page_size, total_pages = paginate(query, page=page, page_size=page_size)
    ctx = _order_context(db, items)
    return PaginatedResponse(
        items=[_order_out(db, o, ctx=ctx) for o in items],
        total=total,
        page=page,
        page_size=page_size,
        total_pages=total_pages,
    )


@router.get("/summary", response_model=OrderListSummary)
def orders_summary(
    user: User = Depends(_view),
    status_filter: str | None = Query(default=None, alias="status", description=_STATUS_QUERY_DESCRIPTION),
    fulfilment_status: str | None = Query(default=None),
    customer_id: str | None = Query(default=None),
    assigned_delivery_partner_id: str | None = Query(default=None),
    search: str | None = Query(default=None, description="matches order_number"),
    date_from: date | None = Query(default=None, description=_DATE_DESCRIPTION),
    date_to: date | None = Query(default=None, description=_DATE_DESCRIPTION),
    source: str | None = Query(default=None, description=_SOURCE_DESCRIPTION),
    db: Session = Depends(get_db),
) -> OrderListSummary:
    """The cards above the Orders list: how many orders per public status and their
    value, over exactly the orders GET /orders returns for the same filters (and the
    same data scope). One query."""
    query = _filtered_orders(db, user, status_filter, fulfilment_status, customer_id,
                             assigned_delivery_partner_id, search, date_from, date_to, source)
    counts = {key: 0 for key in ("draft", "confirmed", "completed", "cancelled")}
    values = {key: 0.0 for key in counts}
    rows = (
        query.order_by(None)
        .with_entities(SalesOrder.status, func.count(SalesOrder.id), func.coalesce(func.sum(SalesOrder.total), 0))
        .group_by(SalesOrder.status)
        .all()
    )
    for internal, n, value in rows:
        public = workflow.public_order_status(internal)
        if public in counts:
            counts[public] += n
            values[public] += float(value or 0)
    values = {key: round(v, 2) for key, v in values.items()}
    return OrderListSummary(
        total=sum(counts.values()),
        **counts,
        total_value=round(values["confirmed"] + values["completed"], 2),
        draft_value=values["draft"],
        confirmed_value=values["confirmed"],
        completed_value=values["completed"],
        cancelled_value=values["cancelled"],
    )


@router.get("/{order_id}", response_model=OrderOut)
def get_order(order_id: str, user: User = Depends(_view), db: Session = Depends(get_db)) -> OrderOut:
    order = _owned(db, order_id, _org_id(user), user)
    # The list's bulk loader: stock for all lines in two queries instead of two per line.
    return _order_out(db, order, ctx=_order_context(db, [order]))


@router.get("/import/template")
def download_order_template(user: User = Depends(_view)) -> Response:
    """Download the official 10-column Excel template for bulk sales order import."""
    content = get_order_template()
    return Response(
        content=content,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": 'attachment; filename="sales-order-import-template.xlsx"'},
    )


@router.post("/import", response_model=ImportSummaryOut)
def import_orders(
    file: UploadFile = File(..., description="Excel (.xlsx) or CSV (.csv) file to import"),
    user: User = Depends(_create),
    _unlocked: User = Depends(require_unlocked_org),
    db: Session = Depends(get_db),
) -> ImportSummaryOut:
    """Bulk import sales orders from an Excel (.xlsx) or CSV (.csv) file using the 10-column template."""
    org_id = _org_id(user)
    content = file.file.read()
    filename = file.filename or "orders.xlsx"
    return import_orders_from_file(db, org_id, user, content, filename)


def _pay_previous_balance(
    db: Session,
    org_id: str,
    *,
    customer: Customer,
    new_invoice_id: str,
    amount: float,
    payment_mode: str,
    order: SalesOrder,
    user: User,
    payment_proof_url: str | None,
) -> CustomerPayment:
    """The part of an order-creation payment above the order total: one customer payment
    (no order link, so it never counts as paid on this order) spread over the customer's
    older open invoices, oldest first. Whatever no invoice takes (e.g. an opening balance)
    stays on the account and still lowers the outstanding balance. Raises ValueError if it
    would leave the customer in credit (the balance moved since it was checked)."""
    older = (
        db.query(Invoice)
        .filter(
            Invoice.organization_id == org_id,
            Invoice.customer_id == customer.id,
            Invoice.id != new_invoice_id,
            Invoice.is_credit_note.is_(False),
            Invoice.status.notin_(payment_service.UNPAYABLE_INVOICE_STATUSES),
            Invoice.total > func.coalesce(Invoice.amount_paid, 0),
        )
        .order_by(Invoice.invoice_date.asc(), Invoice.created_at.asc(), Invoice.id.asc())
        .all()
    )
    # Lock and re-read them before splitting, so the split uses the committed figures.
    payment_service.lock_for_payment(db, customer.id, [i.id for i in older])
    allocations = [
        {"invoice_id": inv.id, "amount": part}
        for inv, part in payment_service.split_over(older, amount)
    ]
    payment = payment_service.record(
        db,
        org_id,
        customer=customer,
        amount=amount,
        payment_mode=payment_mode,
        allocations=allocations or None,
        note=f"Previous balance paid during order creation ({order.order_number})",
        collected_by_user_id=user.id,
        payment_proof_url=payment_proof_url,
    )
    if float(customer.outstanding_balance or 0) < -0.01:
        raise ValueError(
            f"paid_amount is more than the order total plus the customer's previous balance "
            f"(the customer would be {abs(float(customer.outstanding_balance)):.2f} in credit)"
        )
    return payment


@router.post("", response_model=OrderOut, status_code=status.HTTP_201_CREATED)
def create_order(
    payload: OrderCreate,
    user: User = Depends(_create),
    _unlocked: User = Depends(require_unlocked_org),
    db: Session = Depends(get_db),
) -> OrderOut:
    """Place a sales order.

    Validated, priced, reserved and placed in one call — supporting:
    - Takeaway / Self Pickup
    - Home Delivery (with address validation)
    - Paid / Partial / Pending payment
    - Optional Delivery Partner & Vehicle assignment
    - Automatic Stock Reservation
    - Automatic Invoice Generation
    - Automatic Payment Recording
    """
    # Stage timings -> Server-Timing header (and the slow-request log line); see app.core.perf.
    perf.mark("validate")
    org_id = _org_id(user)
    customer = db.get(Customer, payload.customer_id)
    if customer is None or customer.organization_id != org_id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="customer_id is not a customer in your firm",
        )
    # A Delivery Partner whose role sees only its own records orders for those customers
    # only (Collect Payment lets him collect from others, never order for them; 1229 item 6).
    if partner_scope.applies(db, user) and not partner_scope.sees_customer(db, user, customer):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail={
            "code": "CUSTOMER_NOT_IN_YOUR_LIST",
            "message": "You can create orders only for customers in your own list."})

    # Resolve fulfilment_method (takeaway -> pickup, home_delivery -> delivery)
    fulfilment_method = payload.fulfilment_method
    if payload.delivery_method:
        fulfilment_method = "pickup" if payload.delivery_method.lower() in ("takeaway", "pickup") else "delivery"

    is_automated_flow = bool(
        payload.delivery_method is not None
        or payload.payment_status is not None
        or payload.paid_amount is not None
        or payload.delivery_partner_id is not None
        or payload.vehicle_id is not None
    )

    resolved_delivery_address = payload.delivery_address or payload.shipping_address or customer.delivery_address

    # Address validation for Home Delivery
    if payload.delivery_method == "home_delivery" or (is_automated_flow and fulfilment_method == "delivery"):
        if not resolved_delivery_address or not resolved_delivery_address.strip():
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="delivery_address is required for home delivery orders",
            )

    # Validate delivery partner if supplied
    if payload.delivery_partner_id:
        partner = db.get(User, payload.delivery_partner_id)
        if partner is None or partner.organization_id != org_id:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="delivery_partner_id is not a user in your firm",
            )
        if not delivery_service.is_delivery_partner(db, partner):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="User is not a delivery partner",
            )
        try:
            delivery_service.require_partner_available(db, org_id, partner, payload.delivery_date or datetime.now(timezone.utc))
        except ValueError as err:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=str(err),
            )

    # Validate vehicle if supplied
    if payload.vehicle_id:
        veh = db.get(Vehicle, payload.vehicle_id)
        if veh is None or veh.organization_id != org_id:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="vehicle_id is not a vehicle in your firm",
            )
        if getattr(veh, "status", "active") != "active":
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Vehicle '{veh.vehicle_number}' is not active",
            )

    # Own-scope users (Sales Officers) are strictly forced to their own user ID
    if scoping.scope_to_own(db, user):
        salesperson_id = user.id
    else:
        salesperson_id = payload.salesperson_id
        if salesperson_id:
            sp = db.get(User, salesperson_id)
            if sp is None or sp.organization_id != org_id:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="salesperson_id is not a user in your firm",
                )

    # Place draft order
    perf.mark("place")
    order, warnings = order_service.place_order(
        db, user, customer,
        lines=[
            order_service.OrderLine(
                product_id=it.product_id,
                variant_id=it.variant_id,
                quantity=it.quantity,
                unit_price=it.unit_price,
                discount=it.discount,
                discount_percent=it.discount_percent,
                tax_rate=it.tax_rate,
                uom=it.uom,
                cost_price=it.cost_price,
            )
            for it in payload.items
        ],
        warehouse_id=payload.warehouse_id,
        order_date=payload.order_date,
        delivery_date=payload.delivery_date,
        fulfilment_method=fulfilment_method,
        payment_type=payload.payment_type or payload.payment_method,
        payment_terms_days=payload.payment_terms_days,
        salesperson_id=salesperson_id,
        quotation_id=payload.quotation_id,
        source=payload.source,
        order_level_discount=payload.discount,
        order_level_tax=payload.tax,
        notes=payload.notes,
        order_status_label=payload.order_status,
        create_as_draft=True,
        billing_address=payload.billing_address or customer.billing_address,
        shipping_address=resolved_delivery_address,
        delivery_address=resolved_delivery_address,
        payment_terms=payload.payment_terms,
        delivery_terms=payload.delivery_terms,
        currency=payload.currency or "INR",
        customer_po_number=payload.customer_po_number,
    )

    if not is_automated_flow:
        if payload.fulfilment_method == "delivery":
            order, confirm_warnings = order_service.confirm_order(db, user, order)
            warnings = (warnings or []) + (confirm_warnings or [])
        db.commit()
        db.refresh(order)
        return _order_out(db, order, warnings)

    if payload.delivery_partner_id:
        order.assigned_delivery_partner_id = payload.delivery_partner_id

    # Confirm order & reserve stock
    perf.mark("reserve")
    order, confirm_warnings = order_service.confirm_order(db, user, order)
    warnings = (warnings or []) + (confirm_warnings or [])
    perf.mark("delivery_plan")

    # Validate payment values against calculated order total
    paid_amt = payload.paid_amount or 0.0
    p_status = payload.payment_status.lower() if payload.payment_status else None
    order_total = round(float(order.total or 0.0), 2)

    # paid_amount may also cover the customer's previous balance: up to order total + what the
    # customer already owed before this order. The order is paid first; the rest goes to the
    # older balance (see below). The customer row is locked and re-read so the cap uses the
    # committed balance.
    previous_due = 0.0
    if round(paid_amt, 2) > order_total and customer is not None:
        payment_service.lock_for_payment(db, customer.id, [])
        previous_due = max(round(
            float(customer.opening_balance or 0) + float(customer.total_billed or 0)
            - float(customer.total_received or 0), 2), 0.0)
    if round(paid_amt, 2) > round(order_total + previous_due, 2):
        if previous_due > 0:
            detail = (f"paid_amount ({paid_amt}) cannot exceed order total ({order_total}) plus the "
                      f"customer's previous balance ({previous_due}), {round(order_total + previous_due, 2)} in all")
        else:
            detail = f"paid_amount ({paid_amt}) cannot exceed order total ({order_total})"
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=detail)
    if p_status == "paid" and round(paid_amt, 2) < order_total:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"paid_amount ({paid_amt}) must equal order total ({order_total}) for paid payment_status",
        )
    if p_status == "partial" and (paid_amt <= 0 or round(paid_amt, 2) >= order_total):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"paid_amount ({paid_amt}) must be greater than zero and less than order total ({order_total}) for partial payment_status",
        )

    # Home Delivery creation
    if fulfilment_method == "delivery":
        partner_obj = db.get(User, payload.delivery_partner_id) if payload.delivery_partner_id else None
        created_delivery = delivery_service.plan(
            db,
            user,
            order,
            delivery_partner=partner_obj,
            vehicle_id=payload.vehicle_id,
            warehouse_id=payload.warehouse_id,
            scheduled_date=payload.delivery_date,
            delivery_address=resolved_delivery_address,
            notes=payload.notes,
            wanted=None,
        )
        if partner_obj is not None:
            delivery_service.notify_delivery_assignment(
                db,
                delivery=created_delivery,
                new_partner_id=partner_obj.id,
                previous_partner_id=None,
            )

    # Automatic Invoice Generation
    # Not committed here: the order, its delivery, invoice, payment and stock moves are
    # committed together at the end (one commit, and no re-read of the invoice).
    from app.routers.invoices import invoice_order
    perf.mark("invoice")
    created_invoice = invoice_order(db, user, order.id, allow_upfront=True, commit=False)
    perf.mark("payment")

    # Automatic Payment Recording -- against the invoice just made (it used to be read back
    # with a query: the order's only invoice, the same row).
    if paid_amt > 0:
        inv = created_invoice
        if inv:
            pay_mode = payload.payment_method or payload.payment_type or "cash"
            # This order's invoice first; anything above it pays the previous balance.
            order_part = round(min(paid_amt, payment_service.outstanding(inv)), 2)
            previous_part = round(paid_amt - order_part, 2)
            try:
                if order_part > 0:
                    payment_service.record(
                        db,
                        org_id,
                        customer=customer,
                        invoice=inv,
                        amount=order_part,
                        payment_mode=pay_mode,
                        order_id=order.id,
                        note=f"Payment recorded during order creation ({order.order_number})",
                        collected_by_user_id=user.id,
                        payment_proof_url=payload.payment_proof_url,
                    )
                if previous_part > 0:
                    _pay_previous_balance(
                        db, org_id, customer=customer, new_invoice_id=inv.id, amount=previous_part,
                        payment_mode=pay_mode, order=order, user=user,
                        payment_proof_url=payload.payment_proof_url,
                    )
            except ValueError as err:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail=str(err),
                )

    perf.mark("pickup")
    # Takeaway completion
    if fulfilment_method == "pickup":
        for item in order.items:
            qty = float(item.quantity or 0)
            if qty > 0 and item.product_id and order.warehouse_id:
                stock_service.adjust_on_hand(
                    db, org_id, order.warehouse_id, item.product_id, item.variant_id,
                    -qty, "sale", note=f"Pickup for order {order.order_number}", created_by=user.id,
                )
                res = (
                    db.query(StockReservation)
                    .filter(StockReservation.order_item_id == item.id, StockReservation.status == "active")
                    .first()
                )
                if res:
                    stock_service.consume_reservation(db, res, qty)
                item.delivered_quantity = qty
                item.reserved_quantity = 0.0

        order.pickup_status = "collected"
        order.collected_by = payload.notes or (customer.name if customer else None)
        order.collected_at = datetime.now(timezone.utc)
        if payload.delivery_proof_url:
            order.delivery_proof_url = payload.delivery_proof_url
        order.status = "completed"
        order.fulfilment_status = "delivered"
        from app.services import whatsapp_service
        whatsapp_service.queue_invoice(db, order)

    if customer:
        customer.recompute_outstanding()

    # One commit for the whole order. Objects are not expired by it: everything was just
    # written by this request, so re-reading the order, its lines and the warehouse for the
    # response (as refresh() did) only cost round trips.
    perf.mark("commit")
    db.expire_on_commit = False
    try:
        db.commit()
    finally:
        db.expire_on_commit = True
    # The timestamps only, as stored (one query): the database returns them in its session
    # time zone, which is what the response has always shown.
    perf.mark("response")
    db.refresh(order, attribute_names=["created_at", "updated_at", "order_date", "collected_at"])
    # Built like GET /orders/{id}: one batched context (stock, collections, payments) for
    # this order instead of the separate per-kind reads.
    return _order_out(db, order, warnings, ctx=_order_context(db, [order]))


@router.patch("/{order_id}", response_model=OrderOut)
def update_order(
    order_id: str,
    payload: OrderUpdate,
    user: User = Depends(_edit),
    _unlocked: User = Depends(require_unlocked_org),
    db: Session = Depends(get_db),
) -> OrderOut:
    """Edit a sales order before fulfillment/dispatch."""
    org_id = _org_id(user)
    order = _owned(db, order_id, org_id, user)
    order, warnings = order_service.update_order(db, user, order, payload)
    db.commit()
    db.refresh(order)
    return _order_out(db, order, warnings)


@router.post("/{order_id}/confirm", response_model=OrderOut)
def confirm_order_endpoint(
    order_id: str,
    user: User = Depends(_create),
    _unlocked: User = Depends(require_unlocked_org),
    db: Session = Depends(get_db),
) -> OrderOut:
    """Confirm a draft order: perform stock checks, reserve stock and move status to confirmed."""
    org_id = _org_id(user)
    order = _owned(db, order_id, org_id, user)
    order, warnings = order_service.confirm_order(db, user, order)
    db.commit()
    db.refresh(order)
    return _order_out(db, order, warnings)


@router.patch("/{order_id}/approve", response_model=OrderOut)
def approve_order(
    order_id: str,
    user: User = Depends(_approve),
    _unlocked: User = Depends(require_unlocked_org),
    db: Session = Depends(get_db),
) -> SalesOrder:
    """Release an order that was waiting for approval → `placed`.

    Only reachable for a firm whose `order_requires_approval` is on; by default an
    order is placed on creation and never passes through here.

    Approval moves no stock and creates no receivable. Stock was reserved when the
    order was placed and leaves the warehouse when a vehicle is loaded; the
    receivable starts at the invoice.
    """
    order = _owned(db, order_id, _org_id(user), user)
    if order.status != "awaiting_approval":
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Only an order awaiting approval can be approved (this is '{order.status}')",
        )
    order.status = "placed"
    order.approved_at = datetime.now(timezone.utc)
    db.commit()
    db.refresh(order)
    return _order_out(db, order)


@router.patch("/{order_id}/reject", response_model=OrderOut)
def reject_order(
    order_id: str,
    payload: RejectBody,
    user: User = Depends(_approve),
    _unlocked: User = Depends(require_unlocked_org),
    db: Session = Depends(get_db),
) -> SalesOrder:
    """Decline an order that was waiting for approval. Its reservations are released,
    so the stock is free for someone else immediately."""
    order = _owned(db, order_id, _org_id(user), user)
    if order.status != "awaiting_approval":
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Only an order awaiting approval can be rejected",
        )
    stock_service.release_for_order(db, order.id)
    previous_status = order.status
    order.status = "cancelled"
    order.fulfilment_status = "not_started"
    order.reject_reason = payload.reason
    notification_service.notify_order_status_changed(db, order, previous_status, actor_id=user.id)
    db.commit()
    db.refresh(order)
    return _order_out(db, order)


@router.patch("/{order_id}/assign-delivery-partner", response_model=OrderOut)
def assign_delivery_partner(
    order_id: str,
    payload: AssignDeliveryBody,
    user: User = Depends(_edit),
    _unlocked: User = Depends(require_unlocked_org),
    db: Session = Depends(get_db),
) -> SalesOrder:
    """Name who will deliver the order.

    Assigning somebody is planning, not dispatch: the order becomes `planned`, not in
    transit. Goods go in transit when a vehicle has actually been loaded and the
    delivery is dispatched.

    This also **plans a Delivery** for whatever is still outstanding on the order, so
    assigned work means one thing everywhere — the deliveries list, the partner's app
    and the Staff Detail overview all read the same records. An order whose lines are
    already planned into a delivery just changes hands, since there is nothing left to
    plan.
    """
    org_id = _org_id(user)
    order = _owned(db, order_id, org_id, user)
    if order.fulfilment_method == "pickup":
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Cannot assign delivery partner to a pickup order",
        )
    if order.status == "cancelled" or order.fulfilment_status == "delivered":
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Cannot assign delivery on a '{order.status}' order",
        )
    if order.status == "draft":
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Cannot assign delivery to a draft order. Please confirm the order first.",
        )
    partner = db.get(User, payload.delivery_partner_id)
    if partner is None or partner.organization_id != org_id:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="delivery_partner_id is not a user in your firm")
    if not _is_delivery_partner(db, partner):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Selected user is not a delivery partner")
    delivery_service.require_partner_available(db, org_id, partner, order.delivery_date or datetime.now(timezone.utc))
    order.assigned_delivery_partner_id = partner.id
    if order.status == "placed":
        order.status = "processing"
    if order.fulfilment_status in (None, "not_started", "reserved"):
        order.fulfilment_status = "planned"

    # Give the assignment a Delivery to hang off. Any delivery already raised for this
    # order simply changes hands instead — there is nothing outstanding left to plan.
    existing = (
        db.query(Delivery)
        .filter(
            Delivery.sales_order_id == order.id,
            Delivery.status.in_(workflow.OPEN_DELIVERY_STATUSES),
        )
        .all()
    )
    if existing:
        for delivery in existing:
            previous_partner_id = delivery.delivery_partner_id
            delivery.delivery_partner_id = partner.id
            if previous_partner_id != partner.id:
                delivery_service.record_history(
                    db, delivery, "reassigned" if previous_partner_id else "assigned", actor=user,
                    metadata={"previous_delivery_partner_id": previous_partner_id, "delivery_partner_id": partner.id},
                )
                delivery_service.notify_delivery_assignment(
                    db,
                    delivery=delivery,
                    new_partner_id=partner.id,
                    previous_partner_id=previous_partner_id,
                )
    else:
        try:
            created_delivery = delivery_service.plan(
                db, user, order, partner,
                vehicle_id=None, warehouse_id=None, scheduled_date=None,
                delivery_address=None, notes=None, wanted=None,
            )
            delivery_service.notify_delivery_assignment(
                db,
                delivery=created_delivery,
                new_partner_id=partner.id,
                previous_partner_id=None,
            )
        except HTTPException:
            # Nothing outstanding to plan (already delivered, or fully planned
            # elsewhere). The assignment itself still stands.
            pass

    db.commit()
    db.refresh(order)
    return _order_out(db, order)


@router.patch("/{order_id}/cancel", response_model=OrderOut)
def cancel_order(
    order_id: str,
    payload: CancelBody,
    user: User = Depends(_edit),
    _unlocked: User = Depends(require_unlocked_org),
    db: Session = Depends(get_db),
) -> SalesOrder:
    """Cancel an order and release whatever the warehouse was holding for it.

    Physical stock is untouched, because while goods are only reserved nothing
    physical has happened — no invented stock-in movements.

    Once goods have been loaded or dispatched a plain cancel is refused: those units
    are out of the warehouse, and bringing them back is the delivery-return /
    return-to-warehouse flow, not a status change.

    Any Delivery still linked to this order and still in a pre-operational
    state (planned / rejected / accepted / ready — i.e. nothing loaded onto a
    vehicle yet) is cancelled along with the order, in the same transaction,
    so an order never ends up cancelled while a Delivery still claims to be
    planned for it. The DISPATCHED_FULFILMENT guard above already refuses the
    whole operation once anything has been loaded, so nothing reachable past
    that point should ever be an operationally active Delivery — the loop
    below is a defensive belt-and-suspenders check, not the primary guard.
    """
    order = _owned(db, order_id, _org_id(user), user)
    if order.status == "cancelled":
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="This order is already cancelled")
    if order.fulfilment_status in workflow.DISPATCHED_FULFILMENT:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Goods are already {order.fulfilment_status.replace('_', ' ')}. "
                   "Use the delivery return flow to bring them back to the warehouse.",
        )
    # The order's fulfilment_status can lag behind its deliveries (older records). Check
    # the deliveries themselves: one that is loaded, in transit or (partly) delivered can
    # not be cancelled, and cancelling the order anyway left that delivery "in transit"
    # under a cancelled order.
    linked_deliveries = (
        db.query(Delivery)
        .filter(Delivery.sales_order_id == order.id, Delivery.organization_id == order.organization_id)
        .all()
    )
    stuck = [
        d for d in linked_deliveries
        if d.status != "cancelled" and "cancelled" not in workflow.DELIVERY_TRANSITIONS.get(d.status, set())
    ]
    if stuck:
        listed = ", ".join(
            f"{d.delivery_number} ({workflow.public_delivery_status(d.status)})" for d in stuck
        )
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"This order has deliveries that are already out: {listed}. "
                   "Use the delivery return flow to bring the goods back before cancelling the order.",
        )
    stock_service.release_for_order(db, order.id)
    for item in order.items:
        item.reserved_quantity = 0
    previous_status = order.status
    order.status = "cancelled"
    order.fulfilment_status = "not_started"
    if payload.reason:
        order.reject_reason = payload.reason
    notification_service.notify_order_status_changed(db, order, previous_status, actor_id=user.id)

    # Every linked delivery is cancellable here (checked above), so all of them follow
    # the order: a cancelled order never keeps a live delivery.
    for delivery in linked_deliveries:
        if delivery.status == "cancelled":
            continue
        delivery_service.cancel(db, delivery, reason=payload.reason, actor=user)

    queue_event(
        db,
        org_id=order.organization_id,
        event_name="order.cancelled",
        data={
            "order_id": order.id,
            "order_number": order.order_number,
            "status": "cancelled",
            "reason": payload.reason,
        },
        required_permission="sales_orders:view",
    )

    db.commit()
    db.refresh(order)
    return _order_out(db, order)


@router.delete("/{order_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_order(
    order_id: str,
    user: User = Depends(_delete),
    _unlocked: User = Depends(require_unlocked_org),
    db: Session = Depends(get_db),
) -> None:
    """Permanently delete a sales order.

    Refused if the order has progressed to loading/dispatch/completion, or if
    active invoices, deliveries, or payments are attached to it.
    """
    order = _owned(db, order_id, _org_id(user), user)
    _validate_order_for_deletion(db, order)

    stock_service.release_for_order(db, order.id)

    queue_event(
        db,
        org_id=order.organization_id,
        event_name="order.deleted",
        data={
            "order_id": order.id,
            "order_number": order.order_number,
        },
        required_permission="sales_orders:view",
    )

    db.delete(order)
    db.commit()


@router.post("/{order_id}/pickup/pick", response_model=OrderOut)

@router.post("/{order_id}/pickup/start", response_model=OrderOut)
def pick_order_for_pickup(
    order_id: str,
    user: User = Depends(_edit),
    _unlocked: User = Depends(require_unlocked_org),
    db: Session = Depends(get_db),
) -> OrderOut:
    """Transition a confirmed pickup order from not_started -> picking.

    No stock movement happens at this stage.
    """
    org_id = _org_id(user)
    order = _owned(db, order_id, org_id, user)
    if order.status in ("draft", "cancelled", "rejected"):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Cannot start picking a '{order.status}' order. Confirm the order first.",
        )
    if order.fulfilment_status == "delivered" or order.pickup_status == "collected":
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Order has already been collected",
        )
    order.fulfilment_method = "pickup"
    order.pickup_status = "picking"
    order.status = "processing"
    db.commit()
    db.refresh(order)
    return _order_out(db, order)


@router.post("/{order_id}/pickup/ready", response_model=OrderOut)
def ready_order_for_pickup(
    order_id: str,
    user: User = Depends(_edit),
    _unlocked: User = Depends(require_unlocked_org),
    db: Session = Depends(get_db),
) -> OrderOut:
    """Transition a pickup order from picking -> ready for customer collection.

    No stock movement happens at this stage.
    """
    org_id = _org_id(user)
    order = _owned(db, order_id, org_id, user)
    if order.status in ("draft", "cancelled", "rejected"):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Cannot mark a '{order.status}' order ready for pickup. Confirm the order first.",
        )
    if order.fulfilment_status == "delivered" or order.pickup_status == "collected":
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Order has already been collected",
        )
    order.fulfilment_method = "pickup"
    order.pickup_status = "ready"
    order.status = "processing"
    db.commit()
    db.refresh(order)
    return _order_out(db, order)


@router.post("/{order_id}/pickup/confirm", response_model=OrderOut)
def confirm_order_pickup(
    order_id: str,
    payload: PickupConfirmRequest | None = None,
    user: User = Depends(_edit),
    _unlocked: User = Depends(require_unlocked_org),
    db: Session = Depends(get_db),
) -> OrderOut:
    """Customer collects the pickup order.

    Deducts warehouse physical stock and consumes outstanding reservations.
    Updates delivered/fulfilled quantity so subsequent invoicing bills the collected items.
    No vehicle stock or delivery movements are created.
    """
    org_id = _org_id(user)
    order = _owned(db, order_id, org_id, user)
    # Serialize concurrent confirmations (double-click / retry): a real UPDATE locks
    # the row on Postgres and takes SQLite's write lock, so the second call re-reads
    # `pickup_status == "collected"` below and is refused instead of deducting again.
    db.execute(sa_update(SalesOrder).where(SalesOrder.id == order.id).values(status=SalesOrder.status))
    db.refresh(order)
    if order.status in ("draft", "cancelled", "rejected"):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Cannot confirm pickup for a '{order.status}' order. Confirm the order first.",
        )
    if order.fulfilment_status == "delivered" or order.pickup_status == "collected":
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Pickup for this order has already been confirmed",
        )

    order.fulfilment_method = "pickup"

    # Pickup deducts from exactly the order's own warehouse — never the default or
    # the firm-wide total — so an order with no warehouse cannot be collected.
    if not order.warehouse_id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="This order has no warehouse. Set the order's warehouse before confirming pickup.",
        )

    items_map = {item.id: item for item in order.items}
    if payload and payload.items:
        wanted: dict[str, float] = {}
        for item_in in payload.items:
            if items_map.get(item_in.order_item_id) is None:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail=f"Item {item_in.order_item_id} does not belong to this order",
                )
            wanted[item_in.order_item_id] = wanted.get(item_in.order_item_id, 0.0) + float(item_in.collected_quantity)
        partial = True
    else:
        wanted = {
            item.id: round(float(item.quantity or 0) - float(item.delivered_quantity or 0), 3)
            for item in order.items
        }
        partial = False

    # Lock the stock rows first, then validate everything before moving anything,
    # so a refused pickup leaves no half-applied deduction.
    lock_lines = [
        {"product_id": items_map[iid].product_id, "variant_id": items_map[iid].variant_id}
        for iid, qty in wanted.items() if qty > 0 and items_map[iid].product_id
    ]
    stock_service.lock_stock_items(db, org_id, order.warehouse_id, lock_lines)
    needed: dict[tuple[str, str | None], float] = {}
    for iid, qty in wanted.items():
        item = items_map[iid]
        remaining = round(float(item.quantity or 0) - float(item.delivered_quantity or 0), 3)
        if qty > remaining + 0.001:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"{item.product_name}: only {remaining:g} remains to be collected on this order",
            )
        if qty > 0 and item.product_id:
            key = (item.product_id, item.variant_id)
            needed[key] = needed.get(key, 0.0) + qty
    # Track Inventory OFF products have no stock to check (and adjust_on_hand skips them).
    untracked = stock_service.untracked_product_ids(db, [pid for pid, _ in needed])
    for (product_id, variant_id), qty in needed.items():
        if product_id in untracked:
            continue
        held = stock_service.on_hand(db, order.warehouse_id, product_id, variant_id)
        if qty > held + 0.001:
            name = next(i.product_name for i in order.items if i.product_id == product_id and i.variant_id == variant_id)
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail={"error": "INSUFFICIENT_STOCK", "message": f"{name}: only {held:g} on hand in the order's warehouse",
                        "warehouse_id": order.warehouse_id, "product_id": product_id, "variant_id": variant_id,
                        "required_quantity": round(qty, 3), "on_hand": held},
            )

    for iid, qty in wanted.items():
        item = items_map[iid]
        if qty > 0 and item.product_id:
            stock_service.adjust_on_hand(
                db, org_id, order.warehouse_id, item.product_id, item.variant_id,
                -qty, "sale", note=f"Pickup for order {order.order_number}", created_by=user.id,
            )
            res = (
                db.query(StockReservation)
                .filter(StockReservation.order_item_id == item.id, StockReservation.status == "active")
                .first()
            )
            if res:
                stock_service.consume_reservation(db, res, qty)
        if qty > 0:
            item.delivered_quantity = round((item.delivered_quantity or 0) + qty, 3)
            item.reserved_quantity = (
                max(0.0, round((item.reserved_quantity or 0) - qty, 3)) if partial else 0.0
            )

    previous_status = order.status
    order.pickup_status = "collected"
    order.fulfilment_status = "delivered"
    order.status = "completed"
    notification_service.notify_order_status_changed(db, order, previous_status, actor_id=user.id)
    from app.services import whatsapp_service
    whatsapp_service.queue_invoice(db, order)
    if payload:
        if payload.collected_by:
            order.collected_by = payload.collected_by
        if payload.notes:
            order.pickup_notes = payload.notes
        if payload.delivery_proof_url:
            order.delivery_proof_url = payload.delivery_proof_url
    order.collected_at = datetime.now(timezone.utc)
    order.stock_deducted = True

    db.commit()
    db.refresh(order)
    return _order_out(db, order)


@router.post("/{order_id}/ready-for-pickup", response_model=OrderOut)
def ready_order_for_pickup_alias(
    order_id: str,
    user: User = Depends(_edit),
    _unlocked: User = Depends(require_unlocked_org),
    db: Session = Depends(get_db),
) -> OrderOut:
    """Alias for POST /orders/{id}/pickup/ready."""
    return ready_order_for_pickup(order_id, user, _unlocked, db)


@router.post("/{order_id}/picked-up", response_model=OrderOut)
def confirm_order_pickup_alias(
    order_id: str,
    payload: PickupConfirmRequest | None = None,
    user: User = Depends(_edit),
    _unlocked: User = Depends(require_unlocked_org),
    db: Session = Depends(get_db),
) -> OrderOut:
    """Alias for POST /orders/{id}/pickup/confirm."""
    return confirm_order_pickup(order_id, payload, user, _unlocked, db)


@router.post("/{order_id}/payments", response_model=OrderPaymentSummary)
def record_order_payment(
    order_id: str,
    payload: OrderPaymentCreate,
    user: User = Depends(_edit),
    _unlocked: User = Depends(require_unlocked_org),
    db: Session = Depends(get_db),
) -> OrderPaymentSummary:
    """Receive a customer payment against an existing sales order's invoice.

    Validates that:
    - Order exists and belongs to user's organization
    - Order is not cancelled
    - Amount is greater than zero
    - Amount does not exceed remaining outstanding balance
    Delegates financial processing to payment_service.record(...).
    """
    org_id = _org_id(user)
    order = _owned(db, order_id, org_id, user)
    if order.status == "cancelled":
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Cannot record payment for a cancelled order",
        )

    if payload.amount <= 0:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Amount must be greater than zero",
        )

    # Locate or generate linked invoice for this order
    invoice = (
        db.query(Invoice)
        .filter(
            Invoice.order_id == order.id,
            Invoice.organization_id == org_id,
            Invoice.is_credit_note.is_(False),
        )
        .order_by(Invoice.created_at.desc())
        .first()
    )

    if invoice is None:
        from app.routers.invoices import generate_from_order
        try:
            invoice = generate_from_order(order.id, payload=None, user=user, db=db, allow_upfront=True)
        except Exception as exc:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Cannot generate invoice for order: {exc}",
            )

    due = payment_service.outstanding(invoice)
    if due <= 0:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Amount exceeds outstanding balance",
        )

    if round(payload.amount, 2) > round(due + 0.01, 2):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Amount exceeds outstanding balance",
        )

    customer = order.customer or (db.get(Customer, order.customer_id) if order.customer_id else None)

    received_on = None
    if payload.payment_date:
        if isinstance(payload.payment_date, datetime):
            received_on = payload.payment_date
        elif isinstance(payload.payment_date, str):
            try:
                if "T" in payload.payment_date or " " in payload.payment_date:
                    received_on = datetime.fromisoformat(payload.payment_date.replace("Z", "+00:00"))
                else:
                    parts = [int(p) for p in payload.payment_date.split("-")]
                    received_on = datetime(parts[0], parts[1], parts[2], tzinfo=timezone.utc)
            except Exception:
                received_on = datetime.now(timezone.utc)

    pay_mode = payload.payment_method or payload.payment_mode or "cash"

    payment = None
    try:
        payment = payment_service.record(
            db,
            org_id,
            customer=customer,
            invoice=invoice,
            amount=payload.amount,
            payment_mode=pay_mode,
            reference=payload.reference,
            note=payload.notes or f"Payment for order {order.order_number}",
            order_id=order.id,
            received_on=received_on or datetime.now(timezone.utc),
            payment_proof_url=payload.payment_proof_url,
        )
    except ValueError as err:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(err),
        )

    db.commit()
    db.refresh(order)
    db.refresh(invoice)

    order_total = round(float(order.total or 0.0), 2)
    paid_amount, remaining_amount, pay_status = payment_service.order_totals(
        payment_service.order_invoices(db, org_id, order.id))

    return OrderPaymentSummary(
        order_id=order.id,
        order_amount=order_total,
        paid_amount=paid_amount,
        remaining_amount=remaining_amount,
        payment_status=pay_status,
        payment_proof_url=payment.payment_proof_url if payment else None,
    )

