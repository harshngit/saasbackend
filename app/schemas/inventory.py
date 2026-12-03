from datetime import datetime, timezone

from pydantic import AliasChoices, BaseModel, computed_field, ConfigDict, Field, field_validator

from app.models import STOCK_MOVEMENT_TYPES


class VariantStock(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    name: str
    inventory: int


class InventoryItemOut(BaseModel):
    """A row on the stock board — a product with its current available stock."""

    model_config = ConfigDict(from_attributes=True)

    id: str
    name: str
    sku: str | None
    product_type: str | None
    brand: str | None
    category_id: str | None
    total_inventory: int          # base stock (no-variant products)
    total_stock: int              # effective available stock
    is_active: bool
    # The product's own Track Inventory setting (Product.inventory_tracking), not a copy.
    # Always true on the stock board, which lists tracked products only; the detail
    # endpoint can return an untracked product, with false.
    inventory_tracking: bool = True
    variations: list[VariantStock]
    # The product's own image, so the stock screens need no extra /products call. Read from
    # Product.display_image (cover image, else first additional image); a dict input -- e.g.
    # the detail endpoint re-validating a dumped row -- keeps its `cover_image` key.
    cover_image: str | None = Field(
        default=None,
        validation_alias=AliasChoices("display_image", "cover_image"),
        description=(
            "Product image URL: the product's cover image, or its first additional image when no "
            "cover is set. Resolved like the product API's file URLs (/files/{id}, absolute when "
            "PUBLIC_BASE_URL is configured). null when the product has no image."
        ),
    )

    @field_validator("cover_image", mode="after")
    @classmethod
    def _normalize_cover_image(cls, v: str | None) -> str | None:
        from app.core.files import normalize_file_url
        return normalize_file_url(v)


class StockMovementOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    warehouse_id: str | None = None
    product_id: str
    variant_id: str | None = None
    product_name: str | None = None
    variant_name: str | None = None
    movement_type: str
    quantity: int                 # signed: + added, - removed
    balance_after: int
    note: str | None = None
    created_by: str | None = None
    created_at: datetime


class InventoryDetailOut(InventoryItemOut):
    movements: list[StockMovementOut]


class StockAdjustmentCreate(BaseModel):
    product_id: str
    variant_id: str | None = None
    movement_type: str = Field(description="opening/purchase_in/sale_out/delivery_out/sales_return/purchase_return/damaged/expired/adjustment")
    quantity: int = Field(ge=-1_000_000_000, le=1_000_000_000,
                          description="signed whole number: positive adds stock, negative removes")
    note: str | None = None

    @field_validator("movement_type")
    @classmethod
    def _valid_type(cls, v: str) -> str:
        if v not in STOCK_MOVEMENT_TYPES:
            raise ValueError(f"movement_type must be one of {sorted(STOCK_MOVEMENT_TYPES)}")
        return v

    @field_validator("quantity")
    @classmethod
    def _nonzero(cls, v: int) -> int:
        if v == 0:
            raise ValueError("quantity cannot be 0")
        return v

    @field_validator("variant_id", mode="before")
    @classmethod
    def _blank_to_none(cls, v: object) -> object:
        return None if v == "" else v


class SetStock(BaseModel):
    """Set a product/variant's stock to an exact number (records the delta)."""

    variant_id: str | None = None
    quantity: int = Field(ge=0, le=1_000_000_000, description="new absolute stock level")
    note: str | None = None

    @field_validator("variant_id", mode="before")
    @classmethod
    def _blank_to_none(cls, v: object) -> object:
        return None if v == "" else v


class BatchOut(BaseModel):
    """One lot of a product in one warehouse, and what is left of it."""

    model_config = ConfigDict(from_attributes=True)

    id: str
    warehouse_id: str
    product_id: str
    variant_id: str | None = None
    batch_number: str | None = None
    manufacturing_date: datetime | None = None
    expiry_date: datetime | None = None
    quantity: float
    received_quantity: float
    mrp: float | None = None

    @computed_field(description="Days until it expires; negative once it has")
    @property
    def days_to_expiry(self) -> int | None:
        if self.expiry_date is None:
            return None
        expiry = self.expiry_date
        if expiry.tzinfo is None:
            expiry = expiry.replace(tzinfo=timezone.utc)
        return (expiry - datetime.now(timezone.utc)).days

    @computed_field(description="Whether this lot is already past its expiry date")
    @property
    def is_expired(self) -> bool:
        days = self.days_to_expiry
        return days is not None and days < 0


class SerialOut(BaseModel):
    """One physical unit, and where it is now."""

    model_config = ConfigDict(from_attributes=True)

    id: str
    product_id: str
    variant_id: str | None = None
    warehouse_id: str | None = None
    serial_number: str
    status: str
    invoice_item_id: str | None = None
    delivery_item_id: str | None = None
    sold_at: datetime | None = None
    created_at: datetime


class ExpiringBatch(BatchOut):
    """A lot near or past its expiry, with the product named."""

    product_name: str | None = None
    warehouse_name: str | None = None
