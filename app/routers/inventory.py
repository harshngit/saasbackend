from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy import or_
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.core.deps import require_entitlement, require_permission, require_unlocked_org
from app.models import Product, ProductVariant, StockMovement, User, Warehouse
from app.schemas.warehouse import MAX_STOCK_QUANTITY
from app.services import stock_service, tracking_service
from app.schemas.inventory import (
    ExpiringBatch,
    InventoryDetailOut,
    InventoryItemOut,
    SetStock,
    StockAdjustmentCreate,
)

router = APIRouter(
    prefix="/inventory",
    tags=["inventory"],
    dependencies=[Depends(require_entitlement("erp.inventory"))],
)

_view = require_permission("inventory", "view")
_create = require_permission("inventory", "create")
_edit = require_permission("inventory", "edit")


def _org_id(user: User) -> str:
    if not user.organization_id:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="No organization on this account")
    return user.organization_id


def _owned_product(db: Session, product_id: str, org_id: str) -> Product:
    product = db.get(Product, product_id)
    if product is None or product.organization_id != org_id:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Product not found")
    return product


def _apply_movement(
    db: Session, product: Product, variant_id: str | None, delta: int, movement_type: str, note: str | None, user: User
) -> None:
    """Apply a signed stock change to a product or variant (the legacy, warehouse-less
    endpoints: POST /inventory/adjustments and PATCH /inventory/{id}).

    Goes through the same path as every other stock change -- stock_service, in the
    firm's DEFAULT warehouse -- so the warehouse row, the catalog counters and the
    ledger move together and the ledger row always carries its warehouse. (These
    endpoints used to edit the catalog counter directly and write a ledger row with no
    warehouse, which let the ledger and the warehouses drift apart.) The stock row is
    locked before it is read, so two reductions at once cannot both pass the check.
    """
    if variant_id is not None:
        variant = db.get(ProductVariant, variant_id)
        if variant is None or variant.product_id != product.id:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="variant_id is not a variant of this product")
    org_id = product.organization_id
    warehouse = stock_service.default_warehouse(db, org_id)
    stock_service.lock_stock_items(
        db, org_id, warehouse.id, [(product.id, variant_id)], include_untracked=True
    )
    current = stock_service.on_hand(db, warehouse.id, product.id, variant_id)
    if current + delta < 0:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Insufficient stock for this variant" if variant_id is not None else "Insufficient stock",
        )
    if current + delta > MAX_STOCK_QUANTITY:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"That would take stock above the maximum of {MAX_STOCK_QUANTITY} units",
        )
    held = stock_service.reserved(db, warehouse.id, product.id, variant_id)
    if delta < 0 and current + delta < held:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"{held} unit(s) are reserved for open orders — cannot reduce below that",
        )
    try:
        stock_service.adjust_on_hand(
            db, org_id, warehouse.id, product.id, variant_id, delta, movement_type,
            note=note, created_by=user.id, respect_tracking=False,
        )
    except tracking_service.TrackingError as exc:
        db.rollback()
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc


from datetime import datetime, timedelta, timezone
from app.schemas.pagination import PaginatedResponse
from app.core.pagination import paginate
from app.core.sorting import apply_sorting
from app.models import StockBatch
from sqlalchemy import func, select

EXPIRING_STOCK_SORTABLE_FIELDS = {
    "expiry_date": StockBatch.expiry_date,
    "batch_number": StockBatch.batch_number,
    "manufacturing_date": StockBatch.manufacturing_date,
    "quantity": StockBatch.quantity,
    "received_quantity": StockBatch.received_quantity,
    "mrp": StockBatch.mrp,
    "created_at": StockBatch.created_at,
    "product": select(Product.name).where(Product.id == StockBatch.product_id).scalar_subquery(),
    "product_name": select(Product.name).where(Product.id == StockBatch.product_id).scalar_subquery(),
    "warehouse": select(Warehouse.name).where(Warehouse.id == StockBatch.warehouse_id).scalar_subquery(),
    "warehouse_name": select(Warehouse.name).where(Warehouse.id == StockBatch.warehouse_id).scalar_subquery(),
}

from app.models.warehouse import StockReservation

_inv_reserved_subquery = select(
    func.coalesce(func.sum(StockReservation.reserved_quantity - StockReservation.consumed_quantity), 0.0)
).where(
    StockReservation.product_id == Product.id,
    StockReservation.status == "active",
).scalar_subquery()
_inv_available_subquery = Product.total_inventory - _inv_reserved_subquery

INVENTORY_BOARD_SORTABLE_FIELDS = {
    "name": Product.name,
    "product_name": Product.name,
    "sku": Product.sku,
    "brand": Product.brand,
    "reorder_level": Product.reorder_level,
    "current_stock": Product.total_inventory,
    "total_stock": Product.total_inventory,
    "total_inventory": Product.total_inventory,
    "stock": Product.total_inventory,
    "total": Product.total_inventory,
    "reserved_stock": _inv_reserved_subquery,
    "reserved": _inv_reserved_subquery,
    "available_stock": _inv_available_subquery,
    "available": _inv_available_subquery,
    "status": Product.is_active,
    "is_active": Product.is_active,
    "created_at": Product.created_at,
}


@router.get("/expiring", response_model=PaginatedResponse[ExpiringBatch])
def expiring_stock(
    page: int = Query(1, ge=1),
    page_size: int = Query(10, ge=1, le=100),
    search: str | None = None,
    warehouse_id: str | None = None,
    product_id: str | None = None,
    within_days: int = Query(default=30, ge=0, le=3650, description="How far ahead to look"),
    include_expired: bool = Query(default=True),
    sort_by: str | None = Query(default=None, description="Field to sort by"),
    sort_order: str | None = Query(default=None, description="Sort order: asc or desc"),
    user: User = Depends(_view),
    db: Session = Depends(get_db),
) -> PaginatedResponse[ExpiringBatch]:
    """Batches that are expired or expiring, soonest first."""
    org_id = _org_id(user)
    now = datetime.now(timezone.utc)
    cutoff = now + timedelta(days=within_days)
    q = (
        db.query(StockBatch)
        .filter(
            StockBatch.organization_id == org_id,
            StockBatch.quantity > 0,
            StockBatch.expiry_date.isnot(None),
            StockBatch.expiry_date <= cutoff,
        )
    )
    if not include_expired:
        q = q.filter(StockBatch.expiry_date >= now)
    if warehouse_id:
        q = q.filter(StockBatch.warehouse_id == warehouse_id)
    if product_id:
        q = q.filter(StockBatch.product_id == product_id)
    if search:
        s = f"%{search.strip()}%"
        q = q.filter(StockBatch.batch_number.ilike(s))

    q = apply_sorting(
        q,
        sort_by=sort_by,
        sort_order=sort_order,
        allowed_fields=EXPIRING_STOCK_SORTABLE_FIELDS,
        default_order=[StockBatch.expiry_date.asc(), StockBatch.id.asc()],
        secondary_key=StockBatch.id.asc(),
        default_sort_order="asc",
    )
    p = paginate(q, page=page, page_size=page_size)

    out = []
    for row in p.items:
        product = db.get(Product, row.product_id)
        warehouse = db.get(Warehouse, row.warehouse_id)
        out.append(ExpiringBatch(
            **{
                field: getattr(row, field) for field in (
                    "id", "warehouse_id", "product_id", "variant_id", "batch_number",
                    "manufacturing_date", "expiry_date", "quantity", "received_quantity", "mrp",
                )
            },
            product_name=product.name if product is not None else None,
            warehouse_name=warehouse.name if warehouse is not None else None,
        ))

    return PaginatedResponse(
        items=out,
        total=p.total,
        page=p.page,
        page_size=p.page_size,
        total_pages=p.total_pages,
    )


@router.get("", response_model=PaginatedResponse[InventoryItemOut])
def stock_board(
    page: int = Query(1, ge=1),
    page_size: int = Query(10, ge=1, le=100),
    user: User = Depends(_view),
    search: str | None = Query(default=None, description="matches name / sku / product code / barcode / brand"),
    category_id: str | None = Query(default=None),
    is_active: bool | None = Query(default=None),
    sort_by: str | None = Query(default=None, description="Field to sort by"),
    sort_order: str | None = Query(default=None, description="Sort order: asc or desc"),
    db: Session = Depends(get_db),
) -> PaginatedResponse[InventoryItemOut]:
    """Stock board: every inventory-tracked product with its current available stock (and
    per-variant). A product with Track Inventory OFF is not a stock item and is left out
    (its movement history is kept; GET /inventory/{product_id} still shows it)."""
    org_id = _org_id(user)
    query = db.query(Product).filter(Product.organization_id == org_id, Product.inventory_tracking.is_(True))
    term = (search or "").strip()
    if term:
        like = f"%{term}%"
        query = query.filter(or_(
            Product.name.ilike(like),
            Product.sku.ilike(like),
            Product.product_id.ilike(like),  # the product code shown as e.g. PRD-0060
            Product.barcode.ilike(like),
            Product.brand.ilike(like),
        ))
    if category_id is not None:
        query = query.filter(Product.category_id == category_id)
    if is_active is not None:
        query = query.filter(Product.is_active == is_active)
    query = apply_sorting(
        query,
        sort_by=sort_by,
        sort_order=sort_order,
        allowed_fields=INVENTORY_BOARD_SORTABLE_FIELDS,
        default_order=[Product.name.asc(), Product.id.asc()],
        secondary_key=Product.id.asc(),
        default_sort_order="asc",
    )
    return paginate(query, page=page, page_size=page_size)


@router.get("/{product_id}", response_model=InventoryDetailOut)
def stock_detail(product_id: str, user: User = Depends(_view), db: Session = Depends(get_db)) -> object:
    """A product's stock plus its full movement history."""
    org_id = _org_id(user)
    product = _owned_product(db, product_id, org_id)
    movements = (
        db.query(StockMovement)
        .filter(StockMovement.product_id == product_id)
        .order_by(StockMovement.created_at.desc())
        .all()
    )
    data = InventoryItemOut.model_validate(product).model_dump()
    data["movements"] = movements
    return InventoryDetailOut(**data)


@router.post("/adjustments", response_model=InventoryDetailOut, status_code=status.HTTP_201_CREATED)
def create_adjustment(
    payload: StockAdjustmentCreate,
    user: User = Depends(_create),
    _unlocked: User = Depends(require_unlocked_org),
    db: Session = Depends(get_db),
) -> object:
    """Record a stock movement (purchase received, damaged, expired, return, manual, …).
    `quantity` is signed: positive adds stock, negative removes it."""
    org_id = _org_id(user)
    product = _owned_product(db, payload.product_id, org_id)
    _apply_movement(db, product, payload.variant_id, payload.quantity, payload.movement_type, payload.note, user)
    db.commit()
    db.refresh(product)
    return stock_detail(product.id, user, db)


@router.patch("/{product_id}", response_model=InventoryDetailOut)
def set_stock(
    product_id: str,
    payload: SetStock,
    user: User = Depends(_edit),
    _unlocked: User = Depends(require_unlocked_org),
    db: Session = Depends(get_db),
) -> object:
    """Set a product/variant's stock to an exact number (records the delta as an adjustment)."""
    org_id = _org_id(user)
    product = _owned_product(db, product_id, org_id)
    # Lock first, then read the total: two "set to N" requests at once must not both
    # compute their difference from the same starting figure.
    warehouse = stock_service.default_warehouse(db, org_id)
    stock_service.lock_stock_items(
        db, org_id, warehouse.id, [(product.id, payload.variant_id)], include_untracked=True
    )
    if payload.variant_id is not None:
        variant = db.get(ProductVariant, payload.variant_id)
        if variant is None or variant.product_id != product.id:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="variant_id is not a variant of this product")
        db.refresh(variant)
        current = variant.inventory or 0
    else:
        db.refresh(product)
        current = product.total_inventory or 0
    delta = payload.quantity - current
    if delta != 0:
        _apply_movement(db, product, payload.variant_id, delta, "adjustment", payload.note, user)
        db.commit()
        db.refresh(product)
    return stock_detail(product.id, user, db)
