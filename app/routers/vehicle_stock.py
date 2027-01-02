from datetime import date, datetime, timezone

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy import func, select
from sqlalchemy import update as sa_update
from sqlalchemy.orm import Session

from app.core import scoping
from app.core.locking import lock_owned
from app.core.database import get_db
from app.core.deps import get_current_user, require_any_permission, require_entitlement, require_permission, require_unlocked_org
from app.core.sorting import apply_sorting
from app.models import (
    Delivery,
    DeliveryItem,
    Product,
    ProductVariant,
    StockMovement,
    User,
    Vehicle,
    VehicleLoading,
    VehicleLoadingItem,
    VehicleReconciliationItem,
    VehicleStockReconciliation,
)
from app.core.pagination import paginate
from app.schemas.pagination import PaginatedResponse
from app.services import day_end_service
from app.services import delivery_service, stock_service, vehicle_closure_service, vehicle_session_service
from app.schemas.vehicle_stock import (
    ClosureApproveBody,
    ClosureRejectBody,
    DeliveryLoadOut,
    EditLoadBody,
    EndOfDayBody,
    ExtraLoadBody,
    LoadedLineOut,
    ReconcileBody,
    VehicleLoadingCreate,
    VehicleLoadSummaryOut,
    VehicleLoadingOut,
    VehicleClosureOut,
    VehicleReconciliationOut,
    approval_fields,
)

# The run statuses that are still open (not closed): GET /vehicle-stock?status=open.
_OPEN_RUN_STATUSES = ("active", "pending_approval")

router = APIRouter(
    prefix="/vehicle-stock",
    tags=["vehicle_stock"],
    dependencies=[Depends(require_entitlement("sales.vehicle_stock"))],
)

# Client points 1229: Vehicle Loading (load / extra load / edit lines / confirm / reconcile)
# = `vehicle_loading`; submitting the run's returns = `end_of_day`; reading runs is either
# the Vehicle Stock or the Vehicle Loading screen; closure history also Vehicle Closures.
# Roles with no row for a split-out module keep their old Vehicle Stock right
# (app.core.permissions.LEGACY_SOURCES). Approve / reject / pending: vehicle_closure_service.
_view = require_any_permission(("vehicle_stock", "view"), ("vehicle_loading", "view"))
_create = require_permission("vehicle_loading", "create")
_edit = require_permission("vehicle_loading", "edit")
_end_of_day = require_permission("end_of_day", "edit")
_closure_view = require_any_permission(("vehicle_loading", "view"), ("vehicle_closures", "view"),
                                       ("vehicle_stock", "view"))

VEHICLE_LOADING_SORTABLE_FIELDS = {
    "date": VehicleLoading.date,
    "session_date": VehicleLoading.date,
    "status": VehicleLoading.status,
    "vehicle": select(Vehicle.vehicle_number).where(Vehicle.id == VehicleLoading.vehicle_id).scalar_subquery(),
    "vehicle_number": select(Vehicle.vehicle_number).where(Vehicle.id == VehicleLoading.vehicle_id).scalar_subquery(),
    "delivery_partner": select(User.name).where(User.id == VehicleLoading.delivery_partner_id).scalar_subquery(),
    "created_at": VehicleLoading.created_at,
    "updated_at": VehicleLoading.updated_at,
    "updated_time": VehicleLoading.updated_at,
}


def _refuse_untracked(product: Product) -> None:
    """Vehicle stock is warehouse stock on a van: a Track Inventory OFF product has none,
    so it cannot be loaded, extra-loaded or have its load edited by hand. (It still goes
    out on deliveries: loading a delivery skips its stock.)"""
    if not product.inventory_tracking:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"{product.name} has Track Inventory off, so it is not loaded as vehicle stock. "
                   "Deliver it through a delivery instead.",
        )


def _org_id(user: User) -> str:
    if not user.organization_id:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="No organization on this account")
    return user.organization_id


def _owned(db: Session, id: str, org_id: str, user: User) -> VehicleLoading:
    """A loading session by its own id. An "own"-scope user (Delivery Partner,
    or any custom role with data_scope=="own") may only reach a session that
    is actually theirs — the same dynamic scope check every other module
    uses (see app.core.scoping), not a hardcoded role-name check. Knowing
    another partner's session UUID does not grant access: out of scope reads
    as not found, same as the org check above. "all"-scope (Admin, or a
    custom org-wide role) is unaffected.
    """
    loading = db.get(VehicleLoading, id)
    if loading is None or loading.organization_id != org_id:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Vehicle loading session not found")
    # team_attributes=(): Vehicle Stock is explicitly excluded from Team Scope.
    if not scoping.owns_record(db, user, loading, "delivery_partner_id", team_attributes=()):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Vehicle loading session not found")
    return loading


@router.post("/loading", status_code=status.HTTP_201_CREATED,
             response_model=DeliveryLoadOut | VehicleLoadingOut)
def load_vehicle(
    payload: VehicleLoadingCreate,
    user: User = Depends(_create),
    _unlocked: User = Depends(require_unlocked_org),
    db: Session = Depends(get_db),
) -> object:
    """Load a delivery vehicle.

    **Against a planned delivery** — send `delivery_id`, and per item a
    `delivery_item_id` with its `loaded_quantity`. One transaction moves all four
    figures:

        warehouse on hand ↓   reservation consumed ↓   vehicle stock ↑   loaded_quantity ↑

    Safe to call twice: a line can only ever be loaded up to its planned quantity, so
    a repeat call loads whatever is left and then nothing. The same units are never
    deducted twice. Returns the loading, the delivery's new status, and per line the
    resulting warehouse and vehicle figures.

    **Without a delivery** — send `delivery_partner_id` and plain product quantities
    to stock a van for ad-hoc field sales, as before.
    """
    org_id = _org_id(user)

    if payload.vehicle_id:
        v_check = db.get(Vehicle, payload.vehicle_id)
        if v_check is None or v_check.organization_id != org_id:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="vehicle_id is not a vehicle in your firm",
            )
        if not v_check.is_active or v_check.status != "active":
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Vehicle '{v_check.vehicle_number}' is {v_check.status} and cannot be used for new vehicle loading",
            )

    if payload.delivery_id:
        delivery = db.get(Delivery, payload.delivery_id)
        if delivery is None or delivery.organization_id != org_id:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="delivery_id is not a delivery in your firm",
            )
        # An "own"-scope user may only load stock onto a Delivery actually
        # assigned to them — same dynamic scope check as everywhere else in
        # this module. Without this, any Delivery Partner could load (and
        # thereby deduct warehouse stock for) any delivery in the org just by
        # knowing its id.
        if not scoping.owns_record(db, user, delivery, "delivery_partner_id", team_attributes=()):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="delivery_id is not a delivery in your firm",
            )
        # Enforce workflow: deliveries must be marked `ready` before initial loading.
        if delivery.status not in ("ready", "loaded"):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=(
                    "Delivery must be marked ready before loading. "
                    f"Current status: {delivery.status}. Call POST /deliveries/{payload.delivery_id}/ready first."
                ),
            )
        if payload.delivery_partner_id and not delivery.delivery_partner_id:
            delivery.delivery_partner_id = payload.delivery_partner_id
        if payload.vehicle_id:
            delivery.vehicle_id = payload.vehicle_id
        wanted = (
            [
                {"delivery_item_id": it.delivery_item_id, "loaded_quantity": it.loaded_qty}
                for it in payload.items
                if it.delivery_item_id
            ]
            or None
        )
        loading, results = delivery_service.load(db, user, delivery, wanted=wanted)
        db.commit()
        db.refresh(delivery)
        db.refresh(loading)
        return DeliveryLoadOut(
            loading_id=loading.id,
            delivery_id=delivery.id,
            status=delivery.status,
            load_status=loading.load_status,
            items=[LoadedLineOut(**row) for row in results],
        )

    partner = db.get(User, payload.delivery_partner_id)
    if partner is None or partner.organization_id != org_id:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="delivery_partner_id is not a user in your firm")
    if not partner.is_active or not delivery_service.is_delivery_partner(db, partner):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="delivery_partner_id is not an active delivery partner in your firm",
        )
    day_end_service.require_stock_day_open(db, org_id, partner.id)
    # An "own"-scope user may only start a loading session for themselves —
    # not stock a van "for" a colleague.
    if scoping.scope_to_own(db, user) and partner.id != user.id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="You may only start a vehicle loading session for yourself",
        )

    # Every line names a product, and each product (and variant) once: two lines for the
    # same product would silently become two rows on the vehicle.
    seen: set[tuple[str, str | None]] = set()
    for it in payload.items:
        if not it.product_id:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Each item needs a product_id (delivery_item_id is only for loading against a delivery_id)",
            )
        key = (it.product_id, it.variant_id)
        if key in seen:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="The same product is listed twice. Send each product once with its total quantity.",
            )
        seen.add(key)

    # Serialise concurrent starts for the same partner (a double-tapped button), so two
    # requests can't both pass the "no active session" check and deduct stock twice.
    db.query(User.id).filter(User.id == partner.id).with_for_update().first()

    # Check for active session
    active = (
        db.query(VehicleLoading)
        .filter(
            VehicleLoading.organization_id == org_id,
            VehicleLoading.delivery_partner_id == partner.id,
            VehicleLoading.status == "active",
        )
        .first()
    )
    if active:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Delivery partner already has an active vehicle loading session.",
        )

    warehouse = stock_service.owned_warehouse(db, getattr(payload, "warehouse_id", None), org_id, require_active=True)
    if warehouse is None:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid warehouse")

    vehicle_id = payload.vehicle_id
    if not vehicle_id:
        # No vehicle named: the partner's assigned active vehicle, as a delivery load does.
        assigned = delivery_service.get_driver_active_vehicle(db, org_id, partner.id)
        vehicle_id = assigned.id if assigned is not None else None

    loading = VehicleLoading(
        organization_id=org_id,
        delivery_partner_id=partner.id,
        vehicle_id=vehicle_id,
        warehouse_id=warehouse.id,
        date=payload.date or datetime.now(timezone.utc),
        status="active",
        load_status=vehicle_session_service.DRAFT,
    )

    for it in payload.items:
        product = db.get(Product, it.product_id)
        if product is None or product.organization_id != org_id:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="An item's product is not in your firm")
        _refuse_untracked(product)
        
        variant = None
        if it.variant_id:
            variant = db.get(ProductVariant, it.variant_id)
            if variant is None or variant.product_id != product.id:
                raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="An item's variant is invalid")

        # Check available stock in warehouse
        current_avail = stock_service.available(db, warehouse.id, product.id, it.variant_id)
        if current_avail < it.loaded_qty:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Insufficient warehouse stock for {product.name}",
            )

        # Deduct warehouse stock safely
        stock_service.adjust_on_hand(
            db, org_id, warehouse.id, product.id, it.variant_id,
            -it.loaded_qty, movement_type="delivery_out",
            note=f"Vehicle Loading for partner {partner.name}",
            created_by=user.id,
        )

        loading.items.append(
            VehicleLoadingItem(
                product_id=product.id,
                variant_id=it.variant_id,
                product_name=product.line_item_name(variant),
                loaded_qty=it.loaded_qty,
                extra_qty=0,
                returned_qty=0,
                delivered_qty=0,
            )
        )

    db.add(loading)
    db.commit()
    db.refresh(loading)
    vehicle_session_service.annotate(db, org_id, [loading])
    return loading


@router.get("/current", response_model=VehicleLoadingOut)
def get_my_current_stock(
    delivery_partner_id: str | None = Query(
        default=None,
        description="Whose run. Left out: the caller's own. A Delivery Partner (own scope) may "
                    "only name themselves; another id reads as 404."),
    user: User = Depends(_view),
    db: Session = Depends(get_db),
) -> VehicleLoading:
    """The caller's open run (or the named partner's): the same answer as
    GET /vehicle-stock/current/{delivery_partner_id}, including a run an Admin loaded for
    the partner. Before this route existed, /current fell through to GET /{id} with
    id="current" and always gave 404. 404 only when there is no open run."""
    return _current_run(db, user, delivery_partner_id or user.id)


@router.get("/current/{delivery_partner_id}", response_model=VehicleLoadingOut)
def get_current_stock(
    delivery_partner_id: str,
    user: User = Depends(_view),
    db: Session = Depends(get_db),
) -> VehicleLoading:
    """Retrieve what's currently loaded on a delivery partner's vehicle: the newest open run
    (`active`, or `pending_approval` while its closure waits for an Admin / Accountant, with
    approval_status "pending"). An active session from an earlier day is returned with
    `carried_over: true`. 404 only when the partner has no open run."""
    return _current_run(db, user, delivery_partner_id)


def _current_run(db: Session, user: User, delivery_partner_id: str) -> VehicleLoading:
    org_id = _org_id(user)
    # An "own"-scope user may only look up their own current stock — the path
    # param alone (any other partner's user id) must not grant access.
    if scoping.scope_to_own(db, user) and delivery_partner_id != user.id:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="No active loading session found for this delivery partner.",
        )
    loading = (
        db.query(VehicleLoading)
        .filter(
            VehicleLoading.delivery_partner_id == delivery_partner_id,
            VehicleLoading.organization_id == org_id,
            VehicleLoading.status.in_(_OPEN_RUN_STATUSES),
        )
        # An active run wins over one waiting for approval; then the newest.
        .order_by((VehicleLoading.status == "active").desc(), VehicleLoading.date.desc(), VehicleLoading.id.desc())
        .first()
    )
    if not loading:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="No active loading session found for this delivery partner.",
        )
    vehicle_session_service.annotate(db, org_id, [loading])
    return loading


@router.post("/{id}/extra-load", response_model=VehicleLoadingOut)
def add_extra_load(
    id: str,
    payload: ExtraLoadBody,
    user: User = Depends(_edit),
    _unlocked: User = Depends(require_unlocked_org),
    db: Session = Depends(get_db),
) -> VehicleLoading:
    """Add extra stock mid-day. Deducts from warehouse."""
    org_id = _org_id(user)
    loading = _owned(db, id, org_id, user)
    if loading.status != "active":
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Loading session is not active")
    # A submitted / approved Day-End freezes that day's vehicle stock: refuse before any write.
    day_end_service.require_stock_day_open(db, org_id, loading.delivery_partner_id)

    wh_id = loading.warehouse_id or stock_service.default_warehouse(db, org_id).id
    warehouse = stock_service.owned_warehouse(db, wh_id, org_id, require_active=True)
    if warehouse is None:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid source warehouse for extra load")

    for it in payload.items:
        product = db.get(Product, it.product_id)
        if product is None or product.organization_id != org_id:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="An item's product is not in your firm")
        _refuse_untracked(product)
        
        variant = None
        if it.variant_id:
            variant = db.get(ProductVariant, it.variant_id)
            if variant is None or variant.product_id != product.id:
                raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="An item's variant is invalid")

        # Check warehouse stock
        current_avail = stock_service.available(db, warehouse.id, product.id, it.variant_id)
        if current_avail < it.quantity:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Insufficient warehouse stock for {product.name}",
            )

        # Deduct warehouse stock
        stock_service.adjust_on_hand(
            db, org_id, warehouse.id, product.id, it.variant_id,
            -it.quantity, movement_type="delivery_out",
            note=f"Vehicle Extra Load (Session: {id[:8]})",
            created_by=user.id,
        )

        # Find existing item in loading session
        match = next(
            (
                x
                for x in loading.items
                if x.product_id == it.product_id and x.variant_id == it.variant_id
            ),
            None,
        )
        if match:
            match.extra_qty += it.quantity
        else:
            loading.items.append(
                VehicleLoadingItem(
                    product_id=product.id,
                    variant_id=it.variant_id,
                    product_name=product.line_item_name(variant),
                    loaded_qty=0,
                    extra_qty=it.quantity,
                    returned_qty=0,
                    delivered_qty=0,
                )
            )

    if payload.items:
        vehicle_session_service.mark_stock_changed(loading)
    db.commit()
    db.refresh(loading)
    vehicle_session_service.annotate(db, org_id, [loading])
    return loading


# Deliveries whose loaded goods are on the vehicle and not yet handed over (a failed one's
# goods stay on the vehicle until the end-of-day return, or are moved to another delivery).
_OPEN_DELIVERY_STATUSES = ("loaded", "in_transit", "partially_delivered", "failed")


def _owed_to_open_deliveries(db: Session, org_id: str, partner_id: str) -> dict[tuple[str, str | None], float]:
    """Per (product, variant): units loaded for this partner's open deliveries and not yet
    delivered. An Edit Load may never take the vehicle below these plus what was already
    delivered / returned on the run."""
    rows = (
        db.query(
            DeliveryItem.product_id,
            DeliveryItem.variant_id,
            func.sum(DeliveryItem.loaded_quantity - DeliveryItem.delivered_quantity),
        )
        .join(Delivery, Delivery.id == DeliveryItem.delivery_id)
        .filter(
            Delivery.organization_id == org_id,
            Delivery.delivery_partner_id == partner_id,
            Delivery.status.in_(_OPEN_DELIVERY_STATUSES),
        )
        .group_by(DeliveryItem.product_id, DeliveryItem.variant_id)
        .all()
    )
    return {(p, v): max(float(q or 0), 0.0) for p, v, q in rows if p}


def _load_conflict(code: str, message: str, **extra) -> HTTPException:  # noqa: ANN003
    return HTTPException(status_code=status.HTTP_409_CONFLICT, detail={"code": code, "message": message, **extra})


@router.patch("/{id}/items", response_model=VehicleLoadingOut)
def edit_load(
    id: str,
    payload: EditLoadBody,
    user: User = Depends(_edit),
    _unlocked: User = Depends(require_unlocked_org),
    db: Session = Depends(get_db),
) -> VehicleLoading:
    """Edit Load: correct what is loaded on an ACTIVE vehicle run.

    Each item's `quantity` is the corrected TOTAL on the vehicle for that product (first
    load + extra loads), not a change. Going up takes the difference out of the run's
    warehouse; going down puts it back. Same quantity: nothing moves. All lines or none.

    Refused (nothing changes):
      - the run is closed (409 LOADING_SESSION_CLOSED) or the partner's Day-End for today is
        submitted / approved (409 DAY_END_CLOSED);
      - a quantity below what was delivered, returned, or is still owed to the partner's open
        deliveries (loaded / in transit / partially delivered / failed) (409 LOAD_BELOW_COMMITTED);
      - a reduction of a batch- or serial-tracked product: which lot or serial goes back is
        unknown, so use the end-of-day return (409 TRACKED_PRODUCT_REDUCTION);
      - not enough available warehouse stock for an increase (400), a product not in your
        firm or a variant not of that product (400), the same product twice (400).
    """
    from app.services import tracking_service

    org_id = _org_id(user)
    loading = _owned(db, id, org_id, user)
    # Lock the run (as a delivery confirm does) so a concurrent confirm, extra load or
    # second edit waits and is validated against what this one commits.
    db.execute(sa_update(VehicleLoading).where(VehicleLoading.id == loading.id).values(status=VehicleLoading.status))
    db.refresh(loading)
    db.query(VehicleLoadingItem).filter(VehicleLoadingItem.loading_id == loading.id).populate_existing().all()
    if loading.status != "active":
        raise _load_conflict("LOADING_SESSION_CLOSED", "This vehicle run is closed; its load can no longer be edited.")
    day_end_service.require_stock_day_open(db, org_id, loading.delivery_partner_id)

    wh_id = loading.warehouse_id or stock_service.default_warehouse(db, org_id).id
    warehouse = stock_service.owned_warehouse(db, wh_id, org_id, require_active=True)
    if warehouse is None:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid source warehouse for this run")

    owed = _owed_to_open_deliveries(db, org_id, loading.delivery_partner_id)
    plan: list[tuple] = []          # (line or None, product, variant, delta, name)
    seen: set[tuple[str, str | None]] = set()
    for it in payload.items:
        key = (it.product_id, it.variant_id)
        if key in seen:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="The same product is listed twice. Send each product once with its corrected quantity.",
            )
        seen.add(key)
        product = db.get(Product, it.product_id)
        if product is None or product.organization_id != org_id:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="An item's product is not in your firm")
        _refuse_untracked(product)
        variant = None
        if it.variant_id:
            variant = db.get(ProductVariant, it.variant_id)
            if variant is None or variant.product_id != product.id:
                raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="An item's variant is invalid")

        line = next((x for x in loading.items if x.product_id == it.product_id and x.variant_id == it.variant_id), None)
        current = (line.loaded_qty or 0) + (line.extra_qty or 0) if line is not None else 0
        delta = it.quantity - current
        if delta == 0:
            continue
        name = line.product_name if line is not None else product.line_item_name(variant)
        if delta < 0:
            done = (line.delivered_qty or 0) + (line.returned_qty or 0)
            floor = done + owed.get(key, 0)
            if it.quantity < floor:
                raise _load_conflict(
                    "LOAD_BELOW_COMMITTED",
                    f"{name}: at least {floor:g} must stay on the vehicle (delivered, returned or still to be "
                    f"delivered on open deliveries), so it cannot be set to {it.quantity}.",
                    product_id=product.id, variant_id=it.variant_id, minimum_quantity=floor,
                )
            if tracking_service.tracks_batches(product) or tracking_service.tracks_serials(product):
                raise _load_conflict(
                    "TRACKED_PRODUCT_REDUCTION",
                    f"{name} is batch / serial tracked: return it with the end-of-day return instead.",
                    product_id=product.id, variant_id=it.variant_id,
                )
        else:
            avail = stock_service.available(db, warehouse.id, product.id, it.variant_id)
            if avail < delta:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail=f"Insufficient warehouse stock for {name}: {delta} more needed, {avail:g} available",
                )
        plan.append((line, product, variant, delta, name))

    # Every line checked: now move the stock. Any failure below rolls back the whole request.
    for line, product, variant, delta, name in plan:
        variant_id = variant.id if variant is not None else None
        if delta > 0:
            stock_service.adjust_on_hand(
                db, org_id, warehouse.id, product.id, variant_id, -delta, movement_type="delivery_out",
                note=f"Vehicle Load Edit +{delta} (Session: {loading.id[:8]})", created_by=user.id,
            )
            if line is None:
                loading.items.append(VehicleLoadingItem(
                    product_id=product.id, variant_id=variant_id, product_name=name,
                    loaded_qty=0, extra_qty=delta, returned_qty=0, delivered_qty=0,
                ))
            else:
                line.extra_qty = (line.extra_qty or 0) + delta
        else:
            back = -delta
            stock_service.adjust_on_hand(
                db, org_id, warehouse.id, product.id, variant_id, back, movement_type="adjustment",
                note=f"Vehicle Load Edit -{back} (Session: {loading.id[:8]})", created_by=user.id,
            )
            from_extra = min(line.extra_qty or 0, back)   # extra loads come off first
            line.extra_qty = (line.extra_qty or 0) - from_extra
            line.loaded_qty = (line.loaded_qty or 0) - (back - from_extra)

    if plan:
        vehicle_session_service.mark_stock_changed(loading)
    db.commit()
    db.refresh(loading)
    vehicle_session_service.annotate(db, org_id, [loading])
    return loading


@router.post("/{id}/end-of-day", response_model=VehicleLoadingOut)
def record_returns(
    id: str,
    payload: EndOfDayBody | None = None,
    user: User = Depends(_end_of_day),
    _unlocked: User = Depends(require_unlocked_org),
    db: Session = Depends(get_db),
) -> VehicleLoading:
    """Submit the run for closure (end of day): status becomes `pending_approval`.

    Every line gets a returned quantity: the one sent for it, else what is left on the
    vehicle (loaded + extra - delivered, less what is still out for the partner's open
    deliveries). Nothing goes back into the warehouse yet: that happens when an Admin or
    Accountant approves (POST /vehicle-stock/{id}/closure/approve). Also a run from an
    earlier day can be submitted.

    Errors: 400 the run is closed / an item is not on the run / a returned quantity is
    more than is left; 409 {"code": "CLOSURE_PENDING"} already waiting for approval."""
    org_id = _org_id(user)
    loading = _owned(db, id, org_id, user)
    body = payload or EndOfDayBody()
    loading = vehicle_closure_service.submit(db, user, loading, body.items, body.note)
    vehicle_session_service.annotate(db, org_id, [loading])
    return loading


def _review_target(db: Session, id: str, user: User) -> str:
    org_id = _org_id(user)
    vehicle_closure_service.require_reviewer(db, user)
    loading = db.get(VehicleLoading, id)
    if loading is None or loading.organization_id != org_id:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Vehicle loading session not found")
    # Nobody reviews the closure of their own run -- whatever the role, Admin Access included
    # (client points 1229, B): the stock they bring back must be checked by someone else.
    if loading.delivery_partner_id == user.id:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail={
            "code": "OWN_CLOSURE",
            "message": "You cannot approve or reject the closure of your own vehicle run. "
                       "Another Admin or Accountant must review it.",
        })
    return org_id


@router.post("/{id}/closure/approve", response_model=VehicleLoadingOut)
def approve_closure(
    id: str,
    payload: ClosureApproveBody | None = None,
    user: User = Depends(get_current_user),
    _unlocked: User = Depends(require_unlocked_org),
    db: Session = Depends(get_db),
) -> VehicleLoading:
    """Admin / Accountant: approve a submitted closure. The run becomes `closed` and each
    line's returned quantity is added to the run's warehouse -- exactly once (a repeated or
    concurrent approval gets 409 {"code": "CLOSURE_NOT_PENDING"} and moves nothing)."""
    org_id = _review_target(db, id, user)
    loading = vehicle_closure_service.approve(db, user, id, org_id, payload.note if payload else None)
    vehicle_session_service.annotate(db, org_id, [loading])
    return loading


@router.post("/{id}/closure/reject", response_model=VehicleLoadingOut)
def reject_closure(
    id: str,
    payload: ClosureRejectBody,
    user: User = Depends(get_current_user),
    _unlocked: User = Depends(require_unlocked_org),
    db: Session = Depends(get_db),
) -> VehicleLoading:
    """Admin / Accountant: reject a submitted closure (reason required). The run is
    `active` again with returned quantities back to 0; correct it and submit again."""
    org_id = _review_target(db, id, user)
    loading = vehicle_closure_service.reject(db, user, id, org_id, payload.reason)
    vehicle_session_service.annotate(db, org_id, [loading])
    return loading


@router.get("/{id}/closures", response_model=list[VehicleClosureOut])
def closure_history(
    id: str,
    user: User = Depends(_closure_view),
    db: Session = Depends(get_db),
) -> list:
    """Every closure submission of the run, newest first."""
    org_id = _org_id(user)
    loading = _owned(db, id, org_id, user)
    return vehicle_closure_service.history(db, loading.id)


@router.post("/{id}/confirm", response_model=VehicleLoadingOut)
def confirm_load(
    id: str,
    user: User = Depends(_edit),
    _unlocked: User = Depends(require_unlocked_org),
    db: Session = Depends(get_db),
) -> VehicleLoading:
    """Confirm what is loaded on the vehicle: load_status becomes `confirmed`.

    The owning delivery partner (or an org-wide user such as Admin) confirms after the
    first load (draft) and again after any extra load or Edit Load (pending). Already
    confirmed: returns the session unchanged. No stock moves.

    Refused: the run is closed (409 LOADING_SESSION_CLOSED), or nothing is loaded on it
    (409 LOAD_EMPTY). Another partner's session reads as 404.
    """
    org_id = _org_id(user)
    loading = _owned(db, id, org_id, user)
    loading = lock_owned(db, VehicleLoading, loading.id, org_id)
    if loading.status != "active":
        raise _load_conflict("LOADING_SESSION_CLOSED", "This vehicle run is closed; there is nothing to confirm.")
    if vehicle_session_service.loaded_units(loading) <= 0:
        raise _load_conflict("LOAD_EMPTY", "Nothing is loaded on this vehicle run yet. Load stock first.")
    if loading.load_status != vehicle_session_service.CONFIRMED:
        loading.load_status = vehicle_session_service.CONFIRMED
        db.commit()
        db.refresh(loading)
    vehicle_session_service.annotate(db, org_id, [loading])
    return loading


@router.post("/{id}/reconcile", response_model=VehicleReconciliationOut, status_code=status.HTTP_201_CREATED)
def reconcile_vehicle_stock(
    id: str,
    payload: ReconcileBody,
    user: User = Depends(_edit),
    _unlocked: User = Depends(require_unlocked_org),
    db: Session = Depends(get_db),
) -> VehicleStockReconciliation:
    """Record physical stock count and calculate variance against expected vehicle closing stock.

    Authoritative formulas:
        expected_closing_qty = loaded_qty + extra_qty - delivered_qty - returned_qty
        variance_qty = physical_qty - expected_closing_qty

    Variance interpretation:
        0: Reconciled exactly
        < 0: Physical shortage (missing items)
        > 0: Physical surplus (extra items)
    """
    org_id = _org_id(user)
    loading = _owned(db, id, org_id, user)

    reconciliation = VehicleStockReconciliation(
        organization_id=org_id,
        loading_id=loading.id,
        reconciled_by_id=user.id,
        status="reconciled",
        notes=payload.notes,
    )

    for it in payload.items:
        match = None
        if it.loading_item_id:
            match = next((x for x in loading.items if x.id == it.loading_item_id), None)
        if not match and it.product_id:
            match = next(
                (x for x in loading.items if x.product_id == it.product_id and x.variant_id == it.variant_id),
                None,
            )

        if not match:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Item not found in this loading session for reconciliation.",
            )

        l_qty = match.loaded_qty or 0
        e_qty = match.extra_qty or 0
        d_qty = match.delivered_qty or 0
        r_qty = match.returned_qty or 0
        expected_closing = max((l_qty + e_qty) - d_qty - r_qty, 0)
        variance = it.physical_qty - expected_closing

        reconciliation.items.append(
            VehicleReconciliationItem(
                loading_item_id=match.id,
                product_id=match.product_id,
                variant_id=match.variant_id,
                product_name=match.product_name,
                loaded_qty=l_qty,
                extra_qty=e_qty,
                delivered_qty=d_qty,
                returned_qty=r_qty,
                expected_closing_qty=expected_closing,
                physical_qty=it.physical_qty,
                variance_qty=variance,
                notes=it.notes,
            )
        )

    db.add(reconciliation)
    db.commit()
    db.refresh(reconciliation)
    return reconciliation


@router.get("/{id}/reconciliations", response_model=list[VehicleReconciliationOut])
def get_session_reconciliations(
    id: str,
    user: User = Depends(_view),
    db: Session = Depends(get_db),
) -> list[VehicleStockReconciliation]:
    """List historical stock reconciliation records for a vehicle loading session."""
    org_id = _org_id(user)
    loading = _owned(db, id, org_id, user)
    return (
        db.query(VehicleStockReconciliation)
        .filter(
            VehicleStockReconciliation.loading_id == loading.id,
            VehicleStockReconciliation.organization_id == org_id,
        )
        .order_by(VehicleStockReconciliation.created_at.desc())
        .all()
    )


@router.get("", response_model=PaginatedResponse[VehicleLoadingOut])
def list_all_loadings(
    page: int = Query(1, ge=1),
    page_size: int = Query(10, ge=1, le=100),
    sort_by: str | None = Query(default=None, description="Field to sort by"),
    sort_order: str = Query(default="asc", description="Sort order: asc or desc"),
    search: str | None = Query(default=None),
    delivery_partner_id: str | None = Query(default=None),
    status_filter: str | None = Query(
        default=None, alias="status",
        description="active | pending_approval | closed (exact), or open = active + pending_approval"),
    user: User = Depends(_view),
    db: Session = Depends(get_db),
) -> PaginatedResponse[VehicleLoadingOut]:
    """Organization-wide overview for an "all"-scope user (Admin, or a custom
    org-wide role); an "own"-scope user (e.g. Delivery Partner) sees only
    their own sessions — same dynamic list-scoping helper as everywhere else.
    `status=open` lists every run not closed yet (any day), including runs waiting
    for closure approval.
    """
    org_id = _org_id(user)
    q = db.query(VehicleLoading).filter(VehicleLoading.organization_id == org_id)
    if delivery_partner_id:
        q = q.filter(VehicleLoading.delivery_partner_id == delivery_partner_id)
    if status_filter and status_filter.strip().lower() == "open":
        q = q.filter(VehicleLoading.status.in_(_OPEN_RUN_STATUSES))
    elif status_filter:
        q = q.filter(VehicleLoading.status == status_filter)
    # team_columns=(): Vehicle Stock is explicitly excluded from Team Scope.
    q = scoping.owned_by(q, db, user, VehicleLoading.delivery_partner_id, team_columns=())
    q = apply_sorting(
        q,
        sort_by=sort_by,
        sort_order=sort_order,
        sortable_fields=VEHICLE_LOADING_SORTABLE_FIELDS,
        default_order=[VehicleLoading.date.desc(), VehicleLoading.created_at.desc(), VehicleLoading.id.desc()],
        secondary_key=VehicleLoading.id.desc(),
    )
    result = paginate(q, page=page, page_size=page_size)
    vehicle_session_service.annotate(db, org_id, result.items)
    return result



# ------------------------------------------------------------------ Vehicle Stock page tables


def _summary(loading: VehicleLoading) -> VehicleLoadSummaryOut:
    items = loading.items or []
    order_units = sum(i.loaded_qty or 0 for i in items)
    loaded = order_units + sum(i.extra_qty or 0 for i in items)
    delivered = sum(i.delivered_qty or 0 for i in items)
    returned = sum(i.returned_qty or 0 for i in items)
    approval_status, rejection_reason = approval_fields(getattr(loading, "closure", None))
    return VehicleLoadSummaryOut(
        id=loading.id,
        date=loading.date,
        vehicle_id=loading.vehicle_id,
        vehicle_number=loading.vehicle.vehicle_number if loading.vehicle is not None else None,
        delivery_partner_id=loading.delivery_partner_id,
        driver_name=loading.delivery_partner.name if loading.delivery_partner is not None else None,
        warehouse_id=loading.warehouse_id,
        order_units=order_units,
        loaded_units=loaded,
        delivered_units=delivered,
        returned_units=returned,
        available_units=max(loaded - delivered - returned, 0),
        item_count=len(items),
        status=loading.status,
        load_status=loading.load_status,
        session_date=getattr(loading, "session_date", None),
        carried_over=getattr(loading, "carried_over", False),
        approval_status=approval_status,
        rejection_reason=rejection_reason,
        updated_at=loading.updated_at,
    )


def _scoped_loadings(db: Session, user: User, org_id: str):  # noqa: ANN202
    q = db.query(VehicleLoading).filter(VehicleLoading.organization_id == org_id)
    # Same scope rule as GET /vehicle-stock: an "own"-scope user (Delivery Partner)
    # sees only their own sessions; Vehicle Stock is excluded from Team Scope.
    return scoping.owned_by(q, db, user, VehicleLoading.delivery_partner_id, team_columns=())


@router.get("/today", response_model=list[VehicleLoadSummaryOut])
def todays_vehicle_loads(
    user: User = Depends(_view),
    db: Session = Depends(get_db),
) -> list[VehicleLoadSummaryOut]:
    """"Today's Vehicle Load Information": every vehicle that is loaded right now
    (status active, whatever day it was loaded) plus every session started today
    (business day in the organization's timezone, default Asia/Kolkata), closed or not.
    Active sessions first, then newest first. Not paginated (one row per vehicle run)."""
    from sqlalchemy import or_

    from app.core import business_time

    org_id = _org_id(user)
    tz = business_time.org_timezone(db, org_id)
    day = business_time.today(tz)
    q = _scoped_loadings(db, user, org_id).filter(
        or_(
            VehicleLoading.status.in_(("active", "pending_approval")),
            VehicleLoading.date.between(business_time.day_start(day, tz), business_time.day_end(day, tz)),
        )
    )
    rows = q.order_by(VehicleLoading.date.desc(), VehicleLoading.id.desc()).all()
    rows.sort(key=lambda r: r.status == "closed")  # stable: open (active / pending) first, newest first within
    vehicle_session_service.annotate(db, org_id, rows)
    return [_summary(r) for r in rows]


@router.get("/history", response_model=PaginatedResponse[VehicleLoadSummaryOut])
def vehicle_load_history(
    page: int = Query(1, ge=1),
    page_size: int = Query(10, ge=1, le=100),
    search: str | None = Query(default=None, description="Vehicle number or driver name (partial, case-insensitive)"),
    date_from: date | None = Query(default=None, description="Loaded on/after (YYYY-MM-DD, organization timezone)"),
    date_to: date | None = Query(default=None, description="Loaded on/before (YYYY-MM-DD, organization timezone)"),
    vehicle_id: str | None = Query(default=None),
    delivery_partner_id: str | None = Query(default=None),
    status_filter: str | None = Query(default=None, alias="status", description="active or closed"),
    sort_by: str | None = Query(default=None, description="date, vehicle_number, delivery_partner, status, updated_at"),
    sort_order: str = Query(default="desc", description="asc or desc"),
    user: User = Depends(_view),
    db: Session = Depends(get_db),
) -> PaginatedResponse[VehicleLoadSummaryOut]:
    """"Vehicle Load History": every loading session, newest first, paginated, with
    `total`. Open a row with GET /vehicle-stock/{id}."""
    from sqlalchemy import or_

    from app.core import business_time

    org_id = _org_id(user)
    tz = business_time.org_timezone(db, org_id)
    q = _scoped_loadings(db, user, org_id)
    if vehicle_id:
        q = q.filter(VehicleLoading.vehicle_id == vehicle_id)
    if delivery_partner_id:
        q = q.filter(VehicleLoading.delivery_partner_id == delivery_partner_id)
    if status_filter:
        q = q.filter(VehicleLoading.status == status_filter.strip().lower())
    if date_from:
        q = q.filter(VehicleLoading.date >= business_time.day_start(date_from, tz))
    if date_to:
        q = q.filter(VehicleLoading.date <= business_time.day_end(date_to, tz))
    if search and search.strip():
        term = f"%{search.strip()}%"
        q = q.filter(or_(
            VehicleLoading.vehicle_id.in_(
                select(Vehicle.id).where(Vehicle.organization_id == org_id, Vehicle.vehicle_number.ilike(term))
            ),
            VehicleLoading.delivery_partner_id.in_(
                select(User.id).where(User.organization_id == org_id, User.name.ilike(term))
            ),
        ))
    q = apply_sorting(
        q,
        sort_by=sort_by,
        sort_order=sort_order,
        sortable_fields=VEHICLE_LOADING_SORTABLE_FIELDS,
        default_order=[VehicleLoading.date.desc(), VehicleLoading.created_at.desc(), VehicleLoading.id.desc()],
        secondary_key=VehicleLoading.id.desc(),
    )
    result = paginate(q, page=page, page_size=page_size)
    vehicle_session_service.annotate(db, org_id, result.items)
    return PaginatedResponse[VehicleLoadSummaryOut](
        items=[_summary(r) for r in result.items],
        total=result.total,
        page=result.page,
        page_size=result.page_size,
        total_pages=result.total_pages,
    )


@router.get("/closures/pending", response_model=list[VehicleLoadingOut])
def pending_closures(
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> list[VehicleLoading]:
    """Admin / Accountant: every run waiting for closure approval, oldest first."""
    org_id = _org_id(user)
    vehicle_closure_service.require_reviewer(db, user)
    rows = vehicle_closure_service.pending_runs(db, org_id)
    vehicle_session_service.annotate(db, org_id, rows)
    return rows


@router.get("/previous-days/open", response_model=list[VehicleLoadingOut])
def previous_day_open_runs(
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> list[VehicleLoading]:
    """Admin / Accountant: runs started before today that are still `active` or
    `pending_approval`, oldest first. Submit one with POST /{id}/end-of-day (Admin), approve
    with POST /{id}/closure/approve."""
    org_id = _org_id(user)
    vehicle_closure_service.require_reviewer(db, user)
    rows = vehicle_closure_service.previous_day_runs(db, org_id)
    vehicle_session_service.annotate(db, org_id, rows)
    return rows


@router.get("/{id}", response_model=VehicleLoadingOut)
def get_loading_session(
    id: str,
    user: User = Depends(_view),
    db: Session = Depends(get_db),
) -> VehicleLoading:
    """One loading session by id (active or closed) -- the detail page for a row of
    /today or /history. An "own"-scope user only reaches their own sessions."""
    org_id = _org_id(user)
    loading = _owned(db, id, org_id, user)
    vehicle_session_service.annotate(db, org_id, [loading])
    return loading
