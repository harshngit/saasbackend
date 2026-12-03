"""Warehouse stock, and the reservations held against it.

The rule the whole sales flow rests on:

    available = on_hand − outstanding reservations

`on_hand` moves only on a real goods movement — a purchase received, a vehicle
loaded, a return taken back in. Placing an order never touches it; that holds a
reservation, so two orders cannot promise the same unit and cancelling an order
releases the hold instead of inventing a stock-in that never happened.

The legacy per-product `total_inventory` / per-variant `inventory` counters are kept
in step with the sum across warehouses, so every existing product, inventory and
report endpoint keeps reporting the same figure it always did.
"""

from fastapi import HTTPException, status
from sqlalchemy import func
from sqlalchemy.orm import Session, lazyload

from app.core.realtime import queue_event
from app.models import (
    Product,
    ProductVariant,
    StockMovement,
    StockReservation,
    Warehouse,
    WarehouseStock,
)
from app.services import tracking_service

DEFAULT_WAREHOUSE_NAME = "Main Warehouse"
DEFAULT_WAREHOUSE_CODE = "WH-001"


# ------------------------------- warehouses --------------------------------


def default_warehouse(db: Session, org_id: str) -> Warehouse:
    """The firm's default warehouse, created on first use.

    Every firm needs somewhere for stock to live before anyone opens a warehouse
    screen, and a caller that never mentions a warehouse has to land somewhere
    real — so this is created lazily rather than demanded up front.
    """
    # Deterministic: if (old data) more than one is flagged, the oldest flagged one is the
    # default; the flags themselves are left as they are.
    existing = (
        db.query(Warehouse)
        .filter(Warehouse.organization_id == org_id, Warehouse.is_default.is_(True))
        .order_by(Warehouse.created_at, Warehouse.id)
        .first()
    )
    if existing is not None:
        return existing
    # A firm may already have warehouses without one marked default (an import, or
    # the flag cleared by hand) — promote the oldest rather than adding another.
    any_warehouse = (
        db.query(Warehouse)
        .filter(Warehouse.organization_id == org_id)
        .order_by(Warehouse.created_at, Warehouse.id)
        .first()
    )
    if any_warehouse is not None:
        any_warehouse.is_default = True
        db.flush()
        return any_warehouse

    warehouse = Warehouse(
        organization_id=org_id,
        name=DEFAULT_WAREHOUSE_NAME,
        code=DEFAULT_WAREHOUSE_CODE,
        is_default=True,
    )
    db.add(warehouse)
    db.flush()
    # Whatever the product catalog already counted as stock belongs somewhere: fold
    # it into this warehouse so `available` is right from the first order.
    _seed_from_catalog(db, org_id, warehouse)
    return warehouse


def _seed_from_catalog(db: Session, org_id: str, warehouse: Warehouse) -> None:
    """Open the default warehouse with whatever the catalog already holds."""
    for product in db.query(Product).filter(Product.organization_id == org_id):
        variants = product.variations or []
        if variants:
            for variant in variants:
                if variant.inventory:
                    _row(db, org_id, warehouse.id, product.id, variant.id).on_hand_quantity = (
                        variant.inventory
                    )
        elif product.total_inventory:
            _row(db, org_id, warehouse.id, product.id, None).on_hand_quantity = (
                product.total_inventory
            )
    db.flush()


def owned_warehouse(
    db: Session, warehouse_id: str | None, org_id: str, require_active: bool = False
) -> Warehouse | None:
    """The warehouse if it belongs to this firm, else None. No id means the default."""
    if not warehouse_id:
        wh = default_warehouse(db, org_id)
    else:
        wh = db.get(Warehouse, warehouse_id)
        if wh is None or wh.organization_id != org_id:
            return None
        # Keep it for the rest of the request (the session holds objects only weakly), so
        # the next lookup of the same warehouse is answered without a query.
        db.info.setdefault("kept_warehouses", {})[wh.id] = wh
    if require_active and wh is not None and not wh.is_active:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Warehouse '{wh.name}' ({wh.code}) is inactive and cannot perform operational transactions",
        )
    return wh


# ------------------------------ stock figures ------------------------------


def _row(
    db: Session, org_id: str, warehouse_id: str, product_id: str, variant_id: str | None
) -> WarehouseStock:
    """The stock row for one item in one warehouse, created at zero if absent."""
    row = (
        db.query(WarehouseStock)
        .filter(
            WarehouseStock.warehouse_id == warehouse_id,
            WarehouseStock.product_id == product_id,
            WarehouseStock.variant_id == variant_id,
        )
        .first()
    )
    if row is None:
        row = WarehouseStock(
            organization_id=org_id,
            warehouse_id=warehouse_id,
            product_id=product_id,
            variant_id=variant_id,
            # An item nobody has tracked per warehouse yet opens with whatever the
            # catalog counter says — see on_hand() for why. Only the firm's
            # default warehouse inherits it: that counter is the firm-wide,
            # pre-warehouse figure, and handing it to whichever warehouse is
            # touched first would let an order on W2 draw on stock that was
            # never in W2.
            on_hand_quantity=(
                _untracked_catalog_stock(db, org_id, product_id, variant_id)
                if _is_default_warehouse(db, warehouse_id)
                else 0.0
            ),
        )
        db.add(row)
        db.flush()
    return row


# ------------------------- Track Inventory OFF ------------------------------
# A product with inventory_tracking = false is not a stock item. Order, billing,
# delivery, return and purchase flows leave its stock alone: no availability check,
# no reservation, no movement, no warehouse row. Its historical rows and movements are
# kept as they are. The flag is read when the operation happens, so a product switched
# OFF stops moving from then on, and one switched back ON is a stock item again.
# Explicit stock operations (manual adjust / set stock, warehouse transfers) pass
# include_untracked / respect_tracking=False and behave exactly as before.

NO_TRACKING_SNAPSHOT = {"batch_number": None, "expiry_date": None, "serial_numbers": []}


def untracked_product_ids(db: Session, product_ids) -> set[str]:  # noqa: ANN001
    """The given products that have Track Inventory OFF (one query)."""
    ids = {pid for pid in product_ids if pid}
    if not ids:
        return set()
    return {
        pid for (pid,) in db.query(Product.id).filter(
            Product.id.in_(ids), Product.inventory_tracking.is_(False)
        )
    }


def tracks_stock(db: Session, product_id: str | None) -> bool:
    """False only for an existing product with Track Inventory OFF."""
    if not product_id:
        return True
    return product_id not in untracked_product_ids(db, [product_id])


def _pair(item) -> tuple[str | None, str | None]:  # noqa: ANN001
    if isinstance(item, dict):
        return item.get("product_id"), item.get("variant_id")
    if isinstance(item, (tuple, list)) and len(item) >= 2:
        return item[0], item[1]
    return getattr(item, "product_id", None), getattr(item, "variant_id", None)


def lock_stock_items(
    db: Session,
    org_id: str,
    warehouse_id: str,
    items: list[dict | tuple[str, str | None]],
    include_untracked: bool = False,
) -> list[WarehouseStock]:
    """Acquire pessimistic row-level locks on warehouse stock rows in a deterministic order.

    Deduplicates items, ensures each WarehouseStock row exists physically, sorts
    deterministically by (warehouse_id, product_id, variant_id or "") to eliminate
    PostgreSQL deadlocks across concurrent multi-item transactions, and locks each row
    using .with_for_update(nowait=False), re-reading it (populate_existing) so the caller
    sees the committed figures.
    """
    if not warehouse_id or not items:
        return []
    if not include_untracked:
        # Track Inventory OFF products get no warehouse row and no lock.
        skip = untracked_product_ids(db, [_pair(i)[0] for i in items])
        if skip:
            items = [i for i in items if _pair(i)[0] not in skip]
            if not items:
                return []

    # Extract unique (product_id, variant_id)
    unique_pairs: set[tuple[str, str | None]] = set()
    for item in items:
        if isinstance(item, dict):
            pid = item.get("product_id")
            vid = item.get("variant_id")
        elif isinstance(item, (tuple, list)) and len(item) >= 2:
            pid, vid = item[0], item[1]
        elif hasattr(item, "product_id"):
            pid = item.product_id
            vid = getattr(item, "variant_id", None)
        else:
            continue
        if pid:
            unique_pairs.add((pid, vid))

    # Deterministic sorting to prevent cyclic lock dependency deadlocks
    sorted_pairs = sorted(unique_pairs, key=lambda p: (warehouse_id, p[0], p[1] or ""))

    # Rows that already exist are locked with ONE `SELECT ... ORDER BY product_id,
    # variant_id FOR UPDATE` (Postgres takes the row locks in that sorted order, so the
    # deadlock-free ordering is kept). `WarehouseStock.warehouse` is lazy="joined" at
    # the mapper level, which would otherwise pull a LEFT OUTER JOIN into the statement
    # — Postgres refuses FOR UPDATE on the nullable side of an outer join — hence the
    # lazyload(). The query may also lock other variants of the same products in this
    # warehouse; that only narrows concurrency, never correctness.
    wanted = set(sorted_pairs)
    existing = (
        db.query(WarehouseStock)
        .filter(
            WarehouseStock.warehouse_id == warehouse_id,
            WarehouseStock.product_id.in_({pid for pid, _ in sorted_pairs}),
        )
        .options(lazyload(WarehouseStock.warehouse))
        .order_by(WarehouseStock.product_id, WarehouseStock.variant_id)
        .with_for_update(nowait=False)
        .populate_existing()  # the committed figures, never a stale copy from this session
        .all()
    )
    by_pair = {(r.product_id, r.variant_id): r for r in existing if (r.product_id, r.variant_id) in wanted}

    locked_rows: list[WarehouseStock] = []
    for pid, vid in sorted_pairs:
        if (pid, vid) in by_pair:
            locked_rows.append(by_pair[(pid, vid)])
            continue
        # No row yet: create it (as before), then lock it on its own.
        _row(db, org_id, warehouse_id, pid, vid)
        query = (
            db.query(WarehouseStock)
            .filter(
                WarehouseStock.warehouse_id == warehouse_id,
                WarehouseStock.product_id == pid,
                WarehouseStock.variant_id == vid,
            )
            .options(lazyload(WarehouseStock.warehouse))
            .with_for_update(nowait=False)
            .populate_existing()  # the committed figures, never a stale copy from this session
        )
        row = query.first()
        if row is not None:
            locked_rows.append(row)

    return locked_rows


def _is_default_warehouse(db: Session, warehouse_id: str | None) -> bool:
    """Whether this is its firm's default warehouse (promoting one if the firm
    has none flagged yet, exactly as default_warehouse() does)."""
    if not warehouse_id:
        return False
    wh = db.get(Warehouse, warehouse_id)
    if wh is None:
        return False
    # Flagged or not, only THE default counts (the oldest flagged one if several are).
    return default_warehouse(db, wh.organization_id).id == wh.id


def _untracked_catalog_stock(
    db: Session, org_id: str, product_id: str, variant_id: str | None
) -> float:
    """The catalog's own counter, but only while no warehouse tracks this item.

    Once any warehouse holds a row for it the warehouses are the truth, so this
    returns 0 and the counter is never counted twice.
    """
    already_tracked = (
        db.query(WarehouseStock.id)
        .filter(
            WarehouseStock.organization_id == org_id,
            WarehouseStock.product_id == product_id,
            WarehouseStock.variant_id == variant_id,
        )
        .first()
    )
    if already_tracked is not None:
        return 0.0
    return _catalog_stock(db, product_id, variant_id)


def _catalog_stock(db: Session, product_id: str, variant_id: str | None) -> float:
    """The product/variant's own counter — the pre-warehouse view of its stock."""
    if variant_id:
        variant = db.get(ProductVariant, variant_id)
        return float(variant.inventory or 0) if variant is not None else 0.0
    product = db.get(Product, product_id)
    return float(product.total_inventory or 0) if product is not None else 0.0


def on_hand(db: Session, warehouse_id: str, product_id: str, variant_id: str | None) -> float:
    """What is physically in this warehouse.

    An item no warehouse tracks yet reads from the catalog counter instead: products
    are created with a `total_inventory`, and purchases received before warehouses
    existed only moved that counter. Without the fallback such stock would read as
    zero the first time an order looked for it. As soon as any warehouse holds a row
    for the item, the warehouses are the truth and the counter is ignored.
    """
    rows = db.query(WarehouseStock).filter(
        WarehouseStock.product_id == product_id, WarehouseStock.variant_id == variant_id
    )
    tracked = rows.all()
    if not tracked:
        # The untracked catalog figure lives in the default warehouse only (see
        # _row): any other warehouse genuinely holds none of it.
        if not _is_default_warehouse(db, warehouse_id):
            return 0.0
        return round(_catalog_stock(db, product_id, variant_id), 3)
    return round(sum(r.on_hand_quantity or 0 for r in tracked if r.warehouse_id == warehouse_id), 3)


def reserved(db: Session, warehouse_id: str, product_id: str, variant_id: str | None) -> float:
    """Outstanding reservations — what is promised but not yet loaded out."""
    rows = db.query(StockReservation).filter(
        StockReservation.warehouse_id == warehouse_id,
        StockReservation.product_id == product_id,
        StockReservation.variant_id == variant_id,
        StockReservation.status == "active",
    )
    return round(sum(row.outstanding_quantity for row in rows), 3)


def available(db: Session, warehouse_id: str, product_id: str, variant_id: str | None) -> float:
    return round(
        on_hand(db, warehouse_id, product_id, variant_id)
        - reserved(db, warehouse_id, product_id, variant_id),
        3,
    )


def stock_summary(
    db: Session, warehouse_id: str, product_id: str, variant_id: str | None
) -> dict:
    """The three figures together, which is what an order response reports."""
    held = on_hand(db, warehouse_id, product_id, variant_id)
    promised = reserved(db, warehouse_id, product_id, variant_id)
    return {
        "product_id": product_id,
        "variant_id": variant_id,
        "warehouse_id": warehouse_id,
        "on_hand": held,
        "reserved": promised,
        "available": round(held - promised, 3),
    }


def stock_summaries(db: Session, keys, reservations_out: list | None = None) -> dict:  # noqa: ANN001
    """stock_summary for many (warehouse_id, product_id, variant_id) at once -- two
    queries instead of two per item, the same figures. An item no warehouse tracks yet
    (the catalog-counter fallback in on_hand) is resolved one by one, exactly as before.

    `reservations_out`, when given, receives the active reservation rows loaded (every
    reservation for these warehouses and products), for a caller that needs them too."""
    keys = list(dict.fromkeys(keys))
    if not keys:
        return {}
    product_ids = {k[1] for k in keys}
    warehouse_ids = {k[0] for k in keys}
    stock_rows: dict[tuple, list] = {}
    for row in db.query(WarehouseStock).filter(WarehouseStock.product_id.in_(product_ids)):
        stock_rows.setdefault((row.product_id, row.variant_id), []).append(row)
    reservations: dict[tuple, list] = {}
    for row in db.query(StockReservation).filter(
        StockReservation.warehouse_id.in_(warehouse_ids),
        StockReservation.product_id.in_(product_ids),
        StockReservation.status == "active",
    ):
        reservations.setdefault((row.warehouse_id, row.product_id, row.variant_id), []).append(row)
        if reservations_out is not None:
            reservations_out.append(row)

    out = {}
    is_default: dict[str, bool] = {}
    for warehouse_id, product_id, variant_id in keys:
        tracked = stock_rows.get((product_id, variant_id))
        if tracked:
            held = round(sum(r.on_hand_quantity or 0 for r in tracked if r.warehouse_id == warehouse_id), 3)
        else:
            # Same as on_hand() for an item no warehouse tracks (stock_rows already holds
            # every row of these products, so none exists): the catalog counter, in the
            # default warehouse only. The default check is made once per warehouse.
            if warehouse_id not in is_default:
                is_default[warehouse_id] = _is_default_warehouse(db, warehouse_id)
            held = round(_catalog_stock(db, product_id, variant_id), 3) if is_default[warehouse_id] else 0.0
        promised = round(sum(r.outstanding_quantity for r in reservations.get((warehouse_id, product_id, variant_id), [])), 3)
        out[(warehouse_id, product_id, variant_id)] = {
            "product_id": product_id,
            "variant_id": variant_id,
            "warehouse_id": warehouse_id,
            "on_hand": held,
            "reserved": promised,
            "available": round(held - promised, 3),
        }
    return out


# --------------------------- physical stock moves ---------------------------


def adjust_on_hand(
    db: Session,
    org_id: str,
    warehouse_id: str,
    product_id: str,
    variant_id: str | None,
    delta: float,
    movement_type: str,
    note: str | None = None,
    created_by: str | None = None,
    batch: dict | None = None,
    serial_numbers: list[str] | None = None,
    respect_tracking: bool = True,
) -> float:
    """Move physical stock and record it in the ledger. Returns the new on-hand.

    A Track Inventory OFF product is left alone (nothing moves, 0.0 is returned) unless
    the caller passes respect_tracking=False (manual adjustments, transfers).

    Every caller goes through here so the warehouse row, the legacy catalog
    counters and the stock_movements ledger can never drift apart.

    For a product whose tracking flags are on, the lots and the serial numbers move
    with it — see `move_tracked` when the caller needs to know which lot it got.
    """
    return move_tracked(
        db, org_id, warehouse_id, product_id, variant_id, delta, movement_type,
        note=note, created_by=created_by, batch=batch, serial_numbers=serial_numbers,
        respect_tracking=respect_tracking,
    )[0]


def move_tracked(
    db: Session,
    org_id: str,
    warehouse_id: str,
    product_id: str,
    variant_id: str | None,
    delta: float,
    movement_type: str,
    note: str | None = None,
    created_by: str | None = None,
    batch: dict | None = None,
    serial_numbers: list[str] | None = None,
    respect_tracking: bool = True,
) -> tuple[float, dict]:
    """The same movement, and the batch / serials it actually moved.

    Returns `(on_hand, {batch_number, expiry_date, serial_numbers})`. A sale keeps that
    snapshot on its line, so an invoice or a challan can say which lot went out and
    which units — which is the whole point of tracking them.

    Track Inventory OFF (and respect_tracking): no movement, returns (0.0, no lot/serials).
    """
    if respect_tracking and not tracks_stock(db, product_id):
        return 0.0, dict(NO_TRACKING_SNAPSHOT)
    _row(db, org_id, warehouse_id, product_id, variant_id)
    # See lock_stock_items() above: lazyload() keeps the eager-joined `warehouse`
    # relationship out of this FOR UPDATE statement so Postgres doesn't see it
    # as locking the nullable side of a LEFT OUTER JOIN.
    row = (
        db.query(WarehouseStock)
        .filter(
            WarehouseStock.warehouse_id == warehouse_id,
            WarehouseStock.product_id == product_id,
            WarehouseStock.variant_id == variant_id,
        )
        .options(lazyload(WarehouseStock.warehouse))
        .with_for_update(nowait=False)
        .first()
    )
    if row is None:
        row = _row(db, org_id, warehouse_id, product_id, variant_id)
    before = row.on_hand_quantity or 0
    row.on_hand_quantity = round((row.on_hand_quantity or 0) + delta, 3)
    # This session runs with autoflush off, so the new figure has to be written
    # before the sum below can see it — otherwise the catalog counter is set from
    # the pre-change total and silently drifts from the warehouses.
    db.flush()
    _sync_catalog_counter(db, org_id, product_id, variant_id)
    db.add(
        StockMovement(
            organization_id=org_id,
            warehouse_id=warehouse_id,
            product_id=product_id,
            variant_id=variant_id,
            movement_type=movement_type,
            quantity=delta,
            balance_after=row.on_hand_quantity,
            note=note,
            created_by=created_by,
        )
    )
    db.flush()

    # Lots and serials move with the goods, whichever part of the app moved them.
    snapshot = tracking_service.apply(
        db, org_id, warehouse_id, product_id, variant_id, delta,
        batch=batch, serial_numbers=serial_numbers,
    )
    available_now = available(db, warehouse_id, product_id, variant_id)
    queue_event(
        db,
        org_id=org_id,
        event_name="inventory.stock_updated",
        data={
            "product_id": product_id,
            "variant_id": variant_id,
            "warehouse_id": warehouse_id,
            "on_hand_quantity": row.on_hand_quantity,
            "available_quantity": available_now,
        },
        required_permission="inventory:view",
    )
    if delta < 0:  # only an outbound move can cross into low / out of stock
        from app.services import notification_service

        notification_service.notify_stock_transition(
            db, org_id, warehouse_id, product_id, variant_id, before, row.on_hand_quantity, available_now,
        )
    return row.on_hand_quantity, snapshot


class BatchStockMove:
    """move_tracked() for many lines of one warehouse with a fixed number of queries.

    The same movement, line by line and in the caller's order -- warehouse row, ledger row
    (balance_after), lots / serials, the stock_updated event and the low-stock alert -- but:
      - the rows are created if missing and row-locked ALL AT ONCE (lock_stock_items: one
        SELECT ... FOR UPDATE, deterministic order) instead of check + lock per line;
      - the event's `available` is worked out from the locked rows and the warehouse's
        active reservations loaded once, instead of two queries per line;
      - nothing is flushed per line; finish() flushes once and then sets the catalog
        counters from one grouped sum, instead of a sum + update per line.
    on_hand() answers from the locked row (what stock_service.on_hand returns once the row
    exists: _row seeds it from the catalog exactly as move_tracked's _row call did)."""

    def __init__(self, db: Session, org_id: str, warehouse_id: str, keys) -> None:  # noqa: ANN001
        self.db, self.org_id, self.warehouse_id = db, org_id, warehouse_id
        keys = list(dict.fromkeys((pid, vid) for pid, vid in keys if pid))
        # Track Inventory OFF products: no row, no lock, and move() is a no-op for them.
        self.untracked = untracked_product_ids(db, [pid for pid, _ in keys])
        keys = [(pid, vid) for pid, vid in keys if pid not in self.untracked]
        self.rows = {
            (r.product_id, r.variant_id): r
            for r in lock_stock_items(db, org_id, warehouse_id, [{"product_id": p, "variant_id": v} for p, v in keys])
        }
        product_ids = {pid for pid, _ in keys}
        self.holds = (
            db.query(StockReservation)
            .filter(
                StockReservation.warehouse_id == warehouse_id,
                StockReservation.product_id.in_(product_ids),
                StockReservation.status == "active",
            )
            .all()
        ) if product_ids else []
        self.moved: set[tuple] = set()

    def tracks(self, product_id: str) -> bool:
        return product_id not in self.untracked

    def on_hand(self, product_id: str, variant_id: str | None) -> float:
        row = self.rows.get((product_id, variant_id))
        return round(row.on_hand_quantity or 0, 3) if row is not None else 0.0

    def _available(self, product_id: str, variant_id: str | None, on_hand_now: float) -> float:
        promised = sum(
            h.outstanding_quantity for h in self.holds
            if h.status == "active" and h.product_id == product_id and h.variant_id == variant_id
        )
        return round(on_hand_now - round(promised, 3), 3)

    def move(self, product_id: str, variant_id: str | None, delta: float, movement_type: str, note: str | None = None,
             created_by: str | None = None, batch: dict | None = None,
             serial_numbers: list[str] | None = None) -> tuple[float, dict]:
        db, org_id, warehouse_id = self.db, self.org_id, self.warehouse_id
        if product_id in self.untracked:
            return 0.0, dict(NO_TRACKING_SNAPSHOT)
        row = self.rows[(product_id, variant_id)]
        before = row.on_hand_quantity or 0
        row.on_hand_quantity = round((row.on_hand_quantity or 0) + delta, 3)
        db.add(StockMovement(
            organization_id=org_id, warehouse_id=warehouse_id, product_id=product_id, variant_id=variant_id,
            movement_type=movement_type, quantity=delta, balance_after=row.on_hand_quantity,
            note=note, created_by=created_by,
        ))
        self.moved.add((product_id, variant_id))
        snapshot = tracking_service.apply(
            db, org_id, warehouse_id, product_id, variant_id, delta, batch=batch, serial_numbers=serial_numbers,
        )
        available_now = self._available(product_id, variant_id, row.on_hand_quantity)
        queue_event(
            db,
            org_id=org_id,
            event_name="inventory.stock_updated",
            data={
                "product_id": product_id,
                "variant_id": variant_id,
                "warehouse_id": warehouse_id,
                "on_hand_quantity": row.on_hand_quantity,
                "available_quantity": available_now,
            },
            required_permission="inventory:view",
        )
        if delta < 0:
            from app.services import notification_service

            notification_service.notify_stock_transition(
                db, org_id, warehouse_id, product_id, variant_id, before, row.on_hand_quantity, available_now,
            )
        return row.on_hand_quantity, snapshot

    def finish(self) -> None:
        """One flush, then the catalog counters of everything moved from one grouped sum."""
        db = self.db
        db.flush()
        if not self.moved:
            return
        totals = {
            (pid, vid): total
            for pid, vid, total in db.query(
                WarehouseStock.product_id, WarehouseStock.variant_id,
                func.coalesce(func.sum(WarehouseStock.on_hand_quantity), 0.0),
            )
            .filter(
                WarehouseStock.organization_id == self.org_id,
                WarehouseStock.product_id.in_({pid for pid, _ in self.moved}),
            )
            .group_by(WarehouseStock.product_id, WarehouseStock.variant_id)
        }
        for pid, vid in self.moved:
            total = totals.get((pid, vid)) or 0
            if vid:
                variant = db.get(ProductVariant, vid)
                if variant is not None:
                    variant.inventory = int(total)
            else:
                product = db.get(Product, pid)
                if product is not None:
                    product.total_inventory = int(total)
        db.flush()


def _sync_catalog_counter(db: Session, org_id: str, product_id: str, variant_id: str | None) -> None:
    """Keep `product.total_inventory` / `variant.inventory` equal to the sum across
    warehouses, so every endpoint written against those still reports the truth."""
    total = (
        db.query(func.coalesce(func.sum(WarehouseStock.on_hand_quantity), 0.0))
        .filter(
            WarehouseStock.organization_id == org_id,
            WarehouseStock.product_id == product_id,
            WarehouseStock.variant_id == variant_id,
        )
        .scalar()
        or 0
    )
    if variant_id:
        variant = db.get(ProductVariant, variant_id)
        if variant is not None:
            variant.inventory = int(total)
        return
    product = db.get(Product, product_id)
    if product is not None:
        product.total_inventory = int(total)


# ------------------------------ reservations -------------------------------


def shortages(db: Session, warehouse_id: str, wanted: list[dict], figures_out: dict | None = None) -> list[dict]:
    """Which of the wanted lines the warehouse cannot cover.

    `wanted` is [{product_id, variant_id, quantity, order_item_id?}]. Lines for the
    same item are summed first — two lines of the same product must not each be
    checked against the full availability.

    `figures_out`, when given, receives the stock figures read for the check (keyed
    (warehouse_id, product_id, variant_id)), for reserve_for_order to reuse.
    """
    # Track Inventory OFF products are never short: they have no stock to check.
    skip = untracked_product_ids(db, [line["product_id"] for line in wanted])
    needed: dict[tuple[str, str | None], float] = {}
    for line in wanted:
        if line["product_id"] in skip:
            continue
        key = (line["product_id"], line.get("variant_id"))
        needed[key] = needed.get(key, 0) + (line.get("quantity") or 0)

    # All figures in two queries (stock rows + active reservations), not two per item.
    figures = stock_summaries(db, [(warehouse_id, pid, vid) for pid, vid in needed])
    if figures_out is not None:
        figures_out.update(figures)
    short = []
    for (product_id, variant_id), quantity in needed.items():
        free = figures[(warehouse_id, product_id, variant_id)]["available"]
        if quantity > free:
            first = next(
                line for line in wanted
                if line["product_id"] == product_id and line.get("variant_id") == variant_id
            )
            short.append(
                {
                    "order_item_id": first.get("order_item_id"),
                    "product_id": product_id,
                    "variant_id": variant_id,
                    "product_name": first.get("product_name"),
                    "required_quantity": round(quantity, 3),
                    "available_quantity": free,
                    "short_quantity": round(quantity - free, 3),
                }
            )
    return short


def reserve_for_order(
    db: Session, order, warehouse_id: str, figures_before: dict | None = None,  # noqa: ANN001
) -> list[StockReservation]:
    """Hold stock for every line of an order. No physical movement happens.

    `figures_before`: the figures shortages() read for these items just before (under the
    stock row locks). The availability after the holds is then that minus what this order
    holds, with no second read; without it the figures are read again."""
    held = []
    # Track Inventory OFF lines hold nothing.
    skip = untracked_product_ids(db, [item.product_id for item in order.items])
    for item in order.items:
        if not item.product_id or not item.quantity or item.product_id in skip:
            continue
        reservation = StockReservation(
            organization_id=order.organization_id,
            warehouse_id=warehouse_id,
            order_id=order.id,
            order_item_id=item.id,
            product_id=item.product_id,
            variant_id=item.variant_id,
            reserved_quantity=item.quantity,
            status="active",
        )
        db.add(reservation)
        held.append(reservation)
    db.flush()
    # One stock_updated event per item with the availability after this order's holds,
    # read in two queries for all items instead of two per line -- or none, from the
    # figures shortages() just read: available falls by exactly what is held here.
    keys = [(warehouse_id, r.product_id, r.variant_id) for r in held]
    if figures_before is not None and all(k in figures_before for k in keys):
        held_qty: dict[tuple, float] = {}
        for r in held:
            k = (warehouse_id, r.product_id, r.variant_id)
            held_qty[k] = held_qty.get(k, 0.0) + float(r.reserved_quantity or 0)
        figures = {
            k: {"available": round(figures_before[k]["available"] - held_qty[k], 3)} for k in held_qty
        }
    else:
        figures = stock_summaries(db, keys)
    seen: set[tuple] = set()
    for r in held:
        key = (warehouse_id, r.product_id, r.variant_id)
        if key in seen:
            continue
        seen.add(key)
        queue_event(
            db,
            org_id=order.organization_id,
            event_name="inventory.stock_updated",
            data={
                "product_id": r.product_id,
                "variant_id": r.variant_id,
                "warehouse_id": warehouse_id,
                "available_quantity": figures[key]["available"],
            },
            required_permission="inventory:view",
        )
    return held


def active_reservations(db: Session, order_id: str) -> list[StockReservation]:
    return (
        db.query(StockReservation)
        .filter(StockReservation.order_id == order_id, StockReservation.status == "active")
        .all()
    )


def release_for_order(db: Session, order_id: str) -> int:
    """Drop the holds on an order — what cancelling does. Physical stock is
    untouched, because nothing physical ever happened."""
    rows = active_reservations(db, order_id)
    for row in rows:
        row.status = "released"
        queue_event(
            db,
            org_id=row.organization_id,
            event_name="inventory.stock_updated",
            data={
                "product_id": row.product_id,
                "variant_id": row.variant_id,
                "warehouse_id": row.warehouse_id,
                "available_quantity": available(db, row.warehouse_id, row.product_id, row.variant_id),
            },
            required_permission="inventory:view",
        )
    db.flush()
    return len(rows)


def consume_reservation(db: Session, reservation: StockReservation, quantity: float, flush: bool = True) -> None:
    """Mark part of a hold as taken — called when goods are loaded onto a vehicle.
    The hold closes once all of it has gone out. `flush=False` leaves the write to the
    caller's next flush (BatchStockMove)."""
    reservation.consumed_quantity = round((reservation.consumed_quantity or 0) + quantity, 3)
    if reservation.consumed_quantity + 0.001 >= (reservation.reserved_quantity or 0):
        reservation.status = "consumed"
    if flush:
        db.flush()


# ------------------------- startup migration -------------------------------


def migrate_order_statuses() -> None:
    """Split the old single order status into status + fulfilment_status.

    Idempotent: only rows still holding a legacy value are touched, so it is safe to
    run on every boot. Rows already on the new vocabulary are left alone.
    """
    from app.core.database import SessionLocal
    from app.core.workflow import LEGACY_ORDER_STATUS
    from app.models import SalesOrder

    db = SessionLocal()
    try:
        changed = 0
        for order in db.query(SalesOrder).filter(SalesOrder.status.in_(list(LEGACY_ORDER_STATUS))):
            new_status, fulfilment = LEGACY_ORDER_STATUS[order.status]
            order.status = new_status
            if not order.fulfilment_status or order.fulfilment_status == "not_started":
                order.fulfilment_status = fulfilment
            changed += 1
        # Anything created before the column existed reads as not_started.
        for order in db.query(SalesOrder).filter(SalesOrder.fulfilment_status.is_(None)):
            order.fulfilment_status = "not_started"
            changed += 1
        if changed:
            db.commit()
    finally:
        db.close()
