from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.core.text_rules import clean_code, clean_name


class WarehouseOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    organization_id: str
    name: str
    code: str
    address: str | None = None
    city: str | None = None
    state: str | None = None
    pincode: str | None = None
    country: str | None = None
    contact_person: str | None = None
    contact_number: str | None = None
    email: str | None = None
    notes: str | None = None
    is_default: bool
    is_active: bool
    created_at: datetime
    updated_at: datetime


class WarehouseCreate(BaseModel):
    name: str = Field(min_length=1, max_length=150)
    code: str | None = Field(
        default=None, max_length=30, description="Auto-assigned (WH-002, WH-003, …) when omitted")
    address: str | None = None
    city: str | None = Field(default=None, max_length=100)
    state: str | None = Field(default=None, max_length=100)
    pincode: str | None = Field(default=None, max_length=20)
    country: str | None = Field(default=None, max_length=100)
    contact_person: str | None = Field(default=None, max_length=150)
    contact_number: str | None = Field(default=None, max_length=20)
    email: str | None = Field(default=None, max_length=255)
    notes: str | None = Field(default=None, max_length=1000)
    is_default: bool = Field(
        default=False, description="Making one default clears the flag on the previous one")
    is_active: bool = True

    @field_validator("name")
    @classmethod
    def _name(cls, v: str) -> str:
        return clean_name(v, "Warehouse name")

    @field_validator("code")
    @classmethod
    def _code(cls, v: str | None) -> str | None:
        return clean_code(v)  # blank -> None -> auto-assigned


class WarehouseUpdate(BaseModel):
    """Partial update — only the fields you send change."""

    name: str | None = Field(default=None, min_length=1, max_length=150)
    code: str | None = Field(default=None, max_length=30)
    address: str | None = None
    city: str | None = Field(default=None, max_length=100)
    state: str | None = Field(default=None, max_length=100)
    pincode: str | None = Field(default=None, max_length=20)
    country: str | None = Field(default=None, max_length=100)
    contact_person: str | None = Field(default=None, max_length=150)
    contact_number: str | None = Field(default=None, max_length=20)
    email: str | None = Field(default=None, max_length=255)
    notes: str | None = Field(default=None, max_length=1000)
    is_default: bool | None = None
    is_active: bool | None = None

    @field_validator("name")
    @classmethod
    def _name(cls, v: str | None) -> str | None:
        if v is None:
            raise ValueError("Warehouse name cannot be blank")
        return clean_name(v, "Warehouse name")

    @field_validator("code")
    @classmethod
    def _code(cls, v: str | None) -> str | None:
        cleaned = clean_code(v)
        if cleaned is None:
            raise ValueError("Warehouse code cannot be blank")
        return cleaned


class StockRow(BaseModel):
    """One item's position in one warehouse.

    `available` is what an order is checked against: on hand, less everything already
    promised to other orders.
    """

    warehouse_id: str
    warehouse_name: str | None = None
    product_id: str
    product_name: str | None = None
    variant_id: str | None = None
    variant_name: str | None = None
    on_hand: float
    reserved: float
    available: float
    minimum_stock_level: int | None = None


class BatchIn(BaseModel):
    """The lot the goods belong to.

    Only meaningful for a product with batch or expiry tracking on. On the way in it
    creates or tops up the lot; on the way out it says which lot to take from.
    """

    batch_number: str | None = Field(default=None, max_length=60)
    manufacturing_date: datetime | None = None
    expiry_date: datetime | None = None
    mrp: float | None = None


# The largest single stock movement accepted. Stock quantities are whole units and the
# ledger column (stock_movements.quantity) is a 32-bit integer, so anything near 2^31
# would overflow it (a 500); one billion is far beyond any real movement.
MAX_STOCK_QUANTITY = 1_000_000_000


class StockAdjustment(BaseModel):
    """A manual correction — a stock take, a write-off, an opening balance, goods received.

    For a batch-tracked product, send `batch` and the lot is created or topped up with
    it; for a serial-tracked one, send `serial_numbers` and each unit is recorded. Leave
    them out and the goods go into (or come out of) the untracked pool, oldest first.
    """

    product_id: str
    variant_id: str | None = None
    quantity: int = Field(
        ge=-MAX_STOCK_QUANTITY, le=MAX_STOCK_QUANTITY,
        description="Signed whole number: positive adds, negative removes; never 0")
    movement_type: str = Field(
        default="adjustment",
        pattern="^(opening|adjustment|damaged|expired|purchase_in)$",
        description="opening | adjustment | damaged | expired | purchase_in",
    )
    note: str | None = Field(default=None, max_length=300)
    batch: BatchIn | None = None
    serial_numbers: list[str] | None = Field(
        default=None, description="One per unit, for a serial-tracked product"
    )

    @field_validator("quantity")
    @classmethod
    def _non_zero(cls, v: int) -> int:
        if v == 0:
            raise ValueError("Adjustment quantity cannot be zero")
        return v
