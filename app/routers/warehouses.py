"""Warehouses and their stock positions.

Gated by the `inventory` module permission, so a firm can let a warehouse or
dispatch role manage stock without making them an Admin.
"""

import math
from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy import or_
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.core.deps import require_any_permission, require_entitlement, require_permission, require_unlocked_org
from app.core.pagination import paginate
from app.models import Product, ProductVariant, StockMovement, StockReservation, User, Warehouse, WarehouseStock
from app.schemas.inventory import StockMovementOut
from app.schemas.bulk import BulkDelete, BulkDeleteResult
from app.schemas.pagination import PaginatedResponse
from app.schemas.warehouse import (
    MAX_STOCK_QUANTITY,
    StockAdjustment,
    StockRow,
    WarehouseCreate,
    WarehouseOut,
    WarehouseUpdate,
)
from app.core.text_rules import code_key, name_key
from app.services import entitlement_service, org_service, stock_service
from app.services.tracking_service import TrackingError

router = APIRouter(
    prefix="/warehouses",
    tags=["warehouses"],
    dependencies=[Depends(require_entitlement("erp.warehouses"))],
)

# Warehouses screen (master data) = `warehouses` module (was inventory until client points
# 1229). Stock positions, adjustments and movements are inventory screens and stay there.
# The list also feeds warehouse pickers on inventory screens, so inventory view reads it.
_view = require_permission("warehouses", "view")
_pick = require_any_permission(("warehouses", "view"), ("inventory", "view"))
_create = require_permission("warehouses", "create")
_edit = require_permission("warehouses", "edit")
_delete = require_permission("warehouses", "delete")
_stock_view = require_permission("inventory", "view")
_stock_edit = require_permission("inventory", "edit")


def _org_id(user: User) -> str:
    if not user.organization_id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail="No organization on this account"
        )
    return user.organization_id


def _owned(db: Session, warehouse_id: str, org_id: str) -> Warehouse:
    warehouse = db.get(Warehouse, warehouse_id)
    if warehouse is None or warehouse.organization_id != org_id:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Warehouse not found")
    return warehouse


def _next_code(db: Session, org_id: str) -> str:
    used = {
        code for (code,) in db.query(Warehouse.code).filter(Warehouse.organization_id == org_id)
    }
    number = len(used) + 1
    while f"WH-{number:03d}" in used:
        number += 1
    return f"WH-{number:03d}"


def _check_identity(
    db: Session, org_id: str, name: str | None, code: str | None, exclude_id: str | None = None
) -> None:
    """409 when another warehouse of this firm already has this name or code, compared
    trimmed and case-insensitively (names also ignore repeated spaces) -- so `Main`,
    `main` and ` MAIN ` are one warehouse, and a stock adjustment can never be aimed at
    a look-alike. Other firms may use the same name or code.

    There is no case-insensitive unique index behind this (adding one would need a
    migration, and could fail on existing look-alike rows), so callers lock the firm's
    row first (org_service.lock_org): concurrent creates/renames are serialized and the
    second sees the first. Existing duplicates are left as they are.
    """
    rows = db.query(Warehouse.id, Warehouse.name, Warehouse.code).filter(Warehouse.organization_id == org_id)
    if exclude_id is not None:
        rows = rows.filter(Warehouse.id != exclude_id)
    for _id, other_name, other_code in rows.all():
        if name is not None and name_key(other_name) == name_key(name):
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT, detail="A warehouse with this name already exists"
            )
        if code is not None and code_key(other_code) == code_key(code):
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT, detail="A warehouse with this code already exists"
            )


def _clear_other_defaults(db: Session, org_id: str, keep_id: str | None) -> None:
    """Exactly one warehouse per firm is the default."""
    for other in db.query(Warehouse).filter(
        Warehouse.organization_id == org_id, Warehouse.is_default.is_(True)
    ):
        if other.id != keep_id:
            other.is_default = False


@router.get("", response_model=list[WarehouseOut])
def list_warehouses(
    user: User = Depends(_pick),
    is_active: bool | None = Query(default=None),
    db: Session = Depends(get_db),
) -> list[Warehouse]:
    """This firm's warehouses. The default one is created on first read, so the list
    is never empty and every stock figure has somewhere to live."""
    org_id = _org_id(user)
    stock_service.default_warehouse(db, org_id)
    db.commit()
    query = db.query(Warehouse).filter(Warehouse.organization_id == org_id)
    if is_active is not None:
        query = query.filter(Warehouse.is_active == is_active)
    return query.order_by(Warehouse.is_default.desc(), Warehouse.code).all()


@router.post("", response_model=WarehouseOut, status_code=status.HTTP_201_CREATED)
def create_warehouse(
    payload: WarehouseCreate,
    user: User = Depends(_create),
    _unlocked: User = Depends(require_unlocked_org),
    db: Session = Depends(get_db),
) -> Warehouse:
    org_id = _org_id(user)
    org_service.lock_org(db, org_id)  # serializes look-alike creates (see _check_identity)
    wh_count = db.query(Warehouse).filter(Warehouse.organization_id == org_id).count()
    entitlement_service.check_limit(db, user.organization, "max_warehouses", wh_count)

    code = payload.code or _next_code(db, org_id)
    _check_identity(db, org_id, payload.name, code)
    warehouse = Warehouse(
        organization_id=org_id,
        **payload.model_dump(exclude={"code"}),
        code=code,
    )
    # A firm's first warehouse is its default, whatever was sent.
    if wh_count == 0:
        warehouse.is_default = True
    db.add(warehouse)
    db.flush()
    if warehouse.is_default:
        # One default per firm: the previous one is cleared in this same transaction.
        _clear_other_defaults(db, org_id, warehouse.id)
    db.commit()
    db.refresh(warehouse)
    return warehouse


from app.core.sorting import apply_sorting
from sqlalchemy import select

WAREHOUSE_STOCK_SORTABLE_FIELDS = {
    "name": Product.name,
    "product_name": Product.name,
    "sku": Product.sku,
    "brand": Product.brand,
    "price": Product.price,
    "created_at": Product.created_at,
}

WAREHOUSE_MOVEMENT_SORTABLE_FIELDS = {
    "created_at": StockMovement.created_at,
    "quantity": StockMovement.quantity,
    "balance_after": StockMovement.balance_after,
    "movement_type": StockMovement.movement_type,
    "product": select(Product.name).where(Product.id == StockMovement.product_id).scalar_subquery(),
}


def _stock_rows(db: Session, warehouse: Warehouse, products: list) -> list[StockRow]:  # noqa: ANN001
    """One StockRow per product (or per variant), in the products' order. All figures
    come from one stock_summaries() call -- two queries for the whole page -- instead
    of stock_summary() per row, which cost ~2 database round trips each."""
    items = [
        (product, variant_id, variant_name)
        for product in products
        for variant_id, variant_name in (
            [(v.id, v.name) for v in (product.variations or [])] or [(None, None)]
        )
    ]
    figures = stock_service.stock_summaries(
        db, [(warehouse.id, product.id, variant_id) for product, variant_id, _ in items]
    )
    rows = []
    for product, variant_id, variant_name in items:
        summary = figures[(warehouse.id, product.id, variant_id)]
        rows.append(
            StockRow(
                warehouse_id=warehouse.id,
                warehouse_name=warehouse.name,
                product_id=product.id,
                product_name=product.name,
                variant_id=variant_id,
                variant_name=variant_name,
                minimum_stock_level=product.minimum_stock_level,
                **{k: summary[k] for k in ("on_hand", "reserved", "available")},
            )
        )
    return rows


@router.get("/stock", response_model=PaginatedResponse[StockRow])
def stock_positions(
    page: int = Query(1, ge=1),
    page_size: int = Query(10, ge=1, le=100),
    user: User = Depends(_stock_view),
    warehouse_id: str | None = Query(default=None, description="Defaults to the firm's default warehouse"),
    product_id: str | None = Query(default=None),
    search: str | None = Query(default=None),
    low_stock_only: bool = Query(default=False, description="Only items at or below their minimum level"),
    sort_by: str | None = Query(default=None, description="Field to sort by"),
    sort_order: str | None = Query(default=None, description="Sort order: asc or desc"),
    db: Session = Depends(get_db),
) -> PaginatedResponse[StockRow]:
    """On hand, reserved and available for every item in a warehouse.

    `available = on_hand − outstanding reservations` — that is the figure an order is
    validated against, and the reason placing an order never moves physical stock.
    """
    org_id = _org_id(user)
    warehouse = stock_service.owned_warehouse(db, warehouse_id, org_id)
    if warehouse is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Warehouse not found")
    db.commit()

    # Track Inventory OFF products are not stock items, so they are not listed here.
    products_query = db.query(Product).filter(Product.organization_id == org_id,
                                              Product.inventory_tracking.is_(True))
    if product_id:
        products_query = products_query.filter(Product.id == product_id)
    term = (search or "").strip()
    if term:
        s = f"%{term}%"
        products_query = products_query.filter(
            or_(
                Product.name.ilike(s),
                Product.sku.ilike(s),
                Product.product_id.ilike(s),
                Product.barcode.ilike(s),
                Product.brand.ilike(s),
            )
        )

    from app.models.warehouse import WarehouseStock, StockReservation
    from sqlalchemy import func

    wh_on_hand = select(
        func.coalesce(func.sum(WarehouseStock.on_hand_quantity), 0.0)
    ).where(
        WarehouseStock.product_id == Product.id,
        WarehouseStock.warehouse_id == warehouse.id,
    ).scalar_subquery()

    wh_reserved = select(
        func.coalesce(func.sum(StockReservation.reserved_quantity - StockReservation.consumed_quantity), 0.0)
    ).where(
        StockReservation.product_id == Product.id,
        StockReservation.warehouse_id == warehouse.id,
        StockReservation.status == "active",
    ).scalar_subquery()

    wh_available = wh_on_hand - wh_reserved

    wh_sortable = {
        **WAREHOUSE_STOCK_SORTABLE_FIELDS,
        "on_hand": wh_on_hand,
        "stock": wh_on_hand,
        "reserved": wh_reserved,
        "reserved_stock": wh_reserved,
        "available": wh_available,
        "available_stock": wh_available,
    }

    products_query = apply_sorting(
        products_query,
        sort_by=sort_by,
        sort_order=sort_order,
        allowed_fields=wh_sortable,
        default_order=[Product.name.asc(), Product.id.asc()],
        secondary_key=Product.id.asc(),
        default_sort_order="asc",
    )

    if not low_stock_only:
        p = paginate(products_query, page=page, page_size=page_size)
        return PaginatedResponse(
            items=_stock_rows(db, warehouse, p.items),
            total=p.total,
            page=p.page,
            page_size=p.page_size,
            total_pages=p.total_pages,
        )
    else:
        matching_rows = [
            row for row in _stock_rows(db, warehouse, products_query.all())
            if row.minimum_stock_level and row.available <= row.minimum_stock_level
        ]
        total = len(matching_rows)
        effective_page_size = min(max(page_size, 1), 100)
        total_pages = math.ceil(total / effective_page_size) if total > 0 else 0
        offset = (page - 1) * effective_page_size
        sliced = matching_rows[offset: offset + effective_page_size]
        return PaginatedResponse(
            items=sliced,
            total=total,
            page=page,
            page_size=effective_page_size,
            total_pages=total_pages,
        )


@router.get("/{warehouse_id}", response_model=WarehouseOut)
def get_warehouse(
    warehouse_id: str, user: User = Depends(_view), db: Session = Depends(get_db)
) -> Warehouse:
    return _owned(db, warehouse_id, _org_id(user))


@router.patch("/{warehouse_id}", response_model=WarehouseOut)
def update_warehouse(
    warehouse_id: str,
    payload: WarehouseUpdate,
    user: User = Depends(_edit),
    _unlocked: User = Depends(require_unlocked_org),
    db: Session = Depends(get_db),
) -> Warehouse:
    org_id = _org_id(user)
    warehouse = _owned(db, warehouse_id, org_id)
    data = payload.model_dump(exclude_unset=True)
    if "name" in data or "code" in data:
        org_service.lock_org(db, org_id)
        _check_identity(db, org_id, data.get("name"), data.get("code"), exclude_id=warehouse.id)
    if warehouse.is_default and (data.get("is_default") is False or data.get("is_active") is False):
        other_defaults = db.query(Warehouse.id).filter(
            Warehouse.organization_id == org_id,
            Warehouse.is_default.is_(True),
            Warehouse.id != warehouse.id,
        ).first()
        if other_defaults is None:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="This is the default warehouse. Choose another default first, then "
                       "un-tick or deactivate this one.",
            )
    for field, value in data.items():
        setattr(warehouse, field, value)
    if data.get("is_default"):
        # One default per firm: the previous one is cleared in this same transaction.
        _clear_other_defaults(db, org_id, warehouse.id)
    db.commit()
    db.refresh(warehouse)
    return warehouse


@router.post("/{warehouse_id}/stock/adjust", response_model=StockRow)
def adjust_stock(
    warehouse_id: str,
    payload: StockAdjustment,
    user: User = Depends(_stock_edit),
    _unlocked: User = Depends(require_unlocked_org),
    db: Session = Depends(get_db),
) -> StockRow:
    """Correct a warehouse's physical stock — a stock take, a write-off, an opening
    balance. Recorded in the stock ledger like any other movement.

    Reservations are untouched: a correction says what is on the shelf, not what has
    been promised. Taking stock below what is already reserved is refused, since
    those units are committed to orders.
    """
    org_id = _org_id(user)
    warehouse = _owned(db, warehouse_id, org_id)
    if not warehouse.is_active:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Warehouse '{warehouse.name}' is inactive and cannot perform operational transactions",
        )
    product = db.get(Product, payload.product_id)
    if product is None or product.organization_id != org_id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail="product_id is not a product in your firm"
        )
    if payload.variant_id:
        variant = db.get(ProductVariant, payload.variant_id)
        if variant is None or variant.product_id != product.id:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST, detail="variant_id is not a variant of that product"
            )

    # Lock the stock row before reading it: two reductions at once must not both pass
    # the checks below against the same starting figure.
    stock_service.lock_stock_items(
        db, org_id, warehouse.id, [{"product_id": payload.product_id, "variant_id": payload.variant_id}],
        include_untracked=True,
    )
    current = stock_service.on_hand(db, warehouse.id, payload.product_id, payload.variant_id)
    held = stock_service.reserved(db, warehouse.id, payload.product_id, payload.variant_id)
    if current + payload.quantity > MAX_STOCK_QUANTITY:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"That would take stock above the maximum of {MAX_STOCK_QUANTITY} units",
        )
    if current + payload.quantity < 0:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"That would take stock below zero (on hand {current})",
        )
    if current + payload.quantity < held:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"{held} unit(s) are reserved for open orders — cannot reduce below that",
        )

    try:
        stock_service.adjust_on_hand(
            db, org_id, warehouse.id, payload.product_id, payload.variant_id,
            payload.quantity, payload.movement_type,
            note=payload.note or f"Manual {payload.movement_type}", created_by=user.id,
            batch=payload.batch.model_dump() if payload.batch is not None else None,
            serial_numbers=payload.serial_numbers, respect_tracking=False,
        )
    except TrackingError as exc:
        db.rollback()
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    db.commit()
    summary = stock_service.stock_summary(db, warehouse.id, payload.product_id, payload.variant_id)
    variant = db.get(ProductVariant, payload.variant_id) if payload.variant_id else None
    return StockRow(
        warehouse_id=warehouse.id,
        warehouse_name=warehouse.name,
        product_id=payload.product_id,
        product_name=product.name,
        variant_id=payload.variant_id,
        variant_name=variant.name if variant else None,
        minimum_stock_level=product.minimum_stock_level,
        **{k: summary[k] for k in ("on_hand", "reserved", "available")},
    )


def _check_warehouse_deletable(db: Session, warehouse: Warehouse) -> None:
    """Refused while it still holds stock or has open reservations, and the firm's
    default cannot be deleted -- deleting either would silently lose a stock position."""
    if warehouse.is_default:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="The default warehouse cannot be deleted. Make another one default first.",
        )
    holding = (
        db.query(WarehouseStock)
        .filter(WarehouseStock.warehouse_id == warehouse.id, WarehouseStock.on_hand_quantity != 0)
        .count()
    )
    if holding:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"{holding} item(s) still hold stock in '{warehouse.name}'. Move or write them off first.",
        )
    open_holds = (
        db.query(StockReservation)
        .filter(StockReservation.warehouse_id == warehouse.id, StockReservation.status == "active")
        .count()
    )
    if open_holds:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"{open_holds} open reservation(s) point to '{warehouse.name}'. Cancel or fulfil those orders first.",
        )


@router.post("/bulk-delete", response_model=BulkDeleteResult)
@router.delete("/bulk-delete", response_model=BulkDeleteResult)
def bulk_delete_warehouses(
    payload: BulkDelete,
    user: User = Depends(_delete),
    _unlocked: User = Depends(require_unlocked_org),
    db: Session = Depends(get_db),
) -> BulkDeleteResult:
    """Delete several warehouses at once (1-100 ids). All or nothing: each must be this
    firm's (404), not the default (400), hold no stock and have no open reservations
    (409) before any is deleted."""
    org_id = _org_id(user)
    warehouses = [_owned(db, wid, org_id) for wid in dict.fromkeys(payload.ids)]
    for warehouse in warehouses:
        _check_warehouse_deletable(db, warehouse)
    for warehouse in warehouses:
        db.delete(warehouse)
    db.commit()
    return BulkDeleteResult(deleted=len(warehouses))


@router.delete("/{warehouse_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_warehouse(
    warehouse_id: str,
    user: User = Depends(_delete),
    _unlocked: User = Depends(require_unlocked_org),
    db: Session = Depends(get_db),
) -> None:
    """Remove a warehouse. Refused while it still holds stock or has open
    reservations, and the firm's default cannot be deleted — deleting either would
    silently lose a stock position."""
    warehouse = _owned(db, warehouse_id, _org_id(user))
    _check_warehouse_deletable(db, warehouse)
    db.delete(warehouse)
    db.commit()


@router.get("/{warehouse_id}/movements", response_model=PaginatedResponse[StockMovementOut])
def list_warehouse_movements(
    warehouse_id: str,
    page: int = Query(1, ge=1),
    page_size: int = Query(10, ge=1, le=100),
    search: str | None = None,
    product_id: str | None = Query(default=None),
    variant_id: str | None = Query(default=None),
    movement_type: str | None = Query(default=None),
    sort_by: str | None = Query(default=None, description="Field to sort by"),
    sort_order: str | None = Query(default=None, description="Sort order: asc or desc"),
    user: User = Depends(_stock_view),
    db: Session = Depends(get_db),
) -> PaginatedResponse[StockMovementOut]:
    """Canonical read API for warehouse stock movement audit ledger."""
    org_id = _org_id(user)
    warehouse = _owned(db, warehouse_id, org_id)

    query = db.query(StockMovement).filter(
        StockMovement.organization_id == org_id,
        StockMovement.warehouse_id == warehouse.id,
    )
    if product_id:
        query = query.filter(StockMovement.product_id == product_id)
    if variant_id:
        query = query.filter(StockMovement.variant_id == variant_id)
    if movement_type:
        query = query.filter(StockMovement.movement_type == movement_type)
    if search:
        s = f"%{search.strip()}%"
        query = query.filter(
            or_(
                StockMovement.movement_type.ilike(s),
                StockMovement.note.ilike(s),
            )
        )

    query = apply_sorting(
        query,
        sort_by=sort_by,
        sort_order=sort_order,
        allowed_fields=WAREHOUSE_MOVEMENT_SORTABLE_FIELDS,
        default_order=[StockMovement.created_at.desc(), StockMovement.id.desc()],
        secondary_key=StockMovement.id.desc(),
    )
    p = paginate(query, page=page, page_size=page_size)

    results = []
    for m in p.items:
        results.append(
            StockMovementOut(
                id=m.id,
                warehouse_id=m.warehouse_id,
                product_id=m.product_id,
                variant_id=m.variant_id,
                product_name=m.product.name if m.product else None,
                variant_name=m.variant.name if m.variant else None,
                movement_type=m.movement_type,
                quantity=m.quantity,
                balance_after=m.balance_after,
                note=m.note,
                created_by=m.created_by,
                created_at=m.created_at,
            )
        )
    return PaginatedResponse(
        items=results,
        total=p.total,
        page=p.page,
        page_size=p.page_size,
        total_pages=p.total_pages,
    )

