from datetime import datetime
from pydantic import BaseModel, ConfigDict, Field, field_validator


class WarehouseTransferItemIn(BaseModel):
    product_id: str
    variant_id: str | None = None
    # Whole units, 1..MAX_STOCK_QUANTITY (decimals / zero / negatives are 422). A draft
    # may ask for more than is free today -- nothing moves until dispatch, which rechecks
    # the source stock under a row lock and refuses a shortfall.
    quantity: int = Field(gt=0, le=1_000_000_000, description="Quantity must be greater than zero")

    @field_validator("variant_id", mode="before")
    @classmethod
    def _blank_to_none(cls, v: object) -> object:
        return None if v == "" else v


class WarehouseTransferItemOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    transfer_id: str
    product_id: str
    variant_id: str | None = None
    quantity: int


class WarehouseBrief(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    name: str
    code: str | None = None


class WarehouseTransferOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    organization_id: str
    transfer_number: str
    source_warehouse_id: str
    destination_warehouse_id: str
    status: str
    notes: str | None = None

    created_by: str | None = None
    dispatched_by: str | None = None
    dispatched_at: datetime | None = None
    received_by: str | None = None
    received_at: datetime | None = None

    created_at: datetime
    updated_at: datetime

    items: list[WarehouseTransferItemOut] = Field(default_factory=list)
    source_warehouse: WarehouseBrief | None = None
    destination_warehouse: WarehouseBrief | None = None


class WarehouseTransferCreate(BaseModel):
    source_warehouse_id: str
    destination_warehouse_id: str
    items: list[WarehouseTransferItemIn] = Field(min_length=1)
    notes: str | None = Field(default=None, max_length=500)


class WarehouseTransferUpdate(BaseModel):
    """Edit a DRAFT transfer. Only the fields you send change; `items`, when sent,
    replaces the whole item list."""

    source_warehouse_id: str | None = None
    destination_warehouse_id: str | None = None
    items: list[WarehouseTransferItemIn] | None = Field(default=None, min_length=1)
    notes: str | None = Field(default=None, max_length=500)
