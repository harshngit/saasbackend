from datetime import date as date_type, datetime
from pydantic import (
    AliasChoices,
    BaseModel,
    ConfigDict,
    Field,
    field_validator,
    model_validator,
)


class VehicleLoadingItemIn(BaseModel):
    product_id: str | None = None
    variant_id: str | None = None
    loaded_qty: int = Field(
        gt=0, validation_alias=AliasChoices("loaded_qty", "loaded_quantity"),
        description="Also accepted as `loaded_quantity`",
    )
    delivery_item_id: str | None = Field(
        default=None,
        description="Load against a planned delivery line. Given this, the product is "
                    "taken from the line and the delivery's loaded quantity moves too.",
    )

    @field_validator("variant_id", mode="before")
    @classmethod
    def _blank_to_none(cls, v: object) -> object:
        return None if v == "" else v


class VehicleLoadingItemOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    product_id: str | None
    variant_id: str | None
    product_name: str
    sku: str | None = None
    uom: str | None = None
    variant_name: str | None = None
    loaded_qty: int
    extra_qty: int
    returned_qty: int
    delivered_qty: int
    remaining_qty: int = 0
    expected_closing_qty: int = 0

    @model_validator(mode="after")
    def _compute_quantities(self) -> "VehicleLoadingItemOut":
        l_qty = self.loaded_qty or 0
        e_qty = self.extra_qty or 0
        d_qty = self.delivered_qty or 0
        r_qty = self.returned_qty or 0
        self.remaining_qty = max((l_qty + e_qty) - d_qty, 0)
        self.expected_closing_qty = max((l_qty + e_qty) - d_qty - r_qty, 0)
        return self


class VehiclePartnerBrief(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: str
    name: str
    designation: str | None = None


class VehicleBrief(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: str
    vehicle_number: str
    vehicle_type: str | None = None
    capacity_kg: float | None = None


class VehicleClosureItemOut(BaseModel):
    loading_item_id: str | None = None
    product_id: str | None = None
    variant_id: str | None = None
    product_name: str | None = None
    loaded_qty: int = 0
    extra_qty: int = 0
    delivered_qty: int = 0
    returned_qty: int = 0
    auto_filled: bool = False
    # Why returned_qty is what it is (the approver's view). remaining_qty and
    # left_on_vehicle_qty are always filled; the two figures the server only knows at
    # submit time (held / expected return) are null on submissions made before they
    # were recorded.
    remaining_qty: int = Field(default=0, description="On the vehicle at submit: loaded + extra - delivered")
    held_for_open_deliveries_qty: int | None = Field(
        default=None, description="Kept on the vehicle for the partner's deliveries still loaded / in transit")
    expected_return_qty: int | None = Field(
        default=None, description="What should come back: remaining_qty - held_for_open_deliveries_qty")
    left_on_vehicle_qty: int = Field(default=0, description="remaining_qty - returned_qty (stays on the vehicle)")

    @model_validator(mode="after")
    def _derived(self) -> "VehicleClosureItemOut":
        computed = max((self.loaded_qty or 0) + (self.extra_qty or 0) - (self.delivered_qty or 0), 0)
        if not self.remaining_qty:
            self.remaining_qty = computed
        self.left_on_vehicle_qty = max(self.remaining_qty - (self.returned_qty or 0), 0)
        return self


# closure.status -> the run's approval_status ("" = never submitted).
APPROVAL_STATUS_BY_CLOSURE = {"pending_approval": "pending", "approved": "approved", "rejected": "rejected"}


def approval_fields(closure) -> tuple[str, str | None]:  # noqa: ANN001
    """(approval_status, rejection_reason) from a run's newest closure (row, dict or None)."""
    if closure is None:
        return "", None
    get = closure.get if isinstance(closure, dict) else (lambda k: getattr(closure, k, None))
    state = APPROVAL_STATUS_BY_CLOSURE.get(get("status") or "", get("status") or "")
    return state, (get("rejection_reason") if state == "rejected" else None)


class VehicleClosureOut(BaseModel):
    """One closure submission of a run. status: pending_approval | approved | rejected."""
    model_config = ConfigDict(from_attributes=True)

    id: str
    loading_id: str
    status: str
    items: list[VehicleClosureItemOut] = []
    note: str | None = None
    submitted_by_id: str | None = None
    submitted_at: datetime
    reviewed_by_id: str | None = None
    reviewed_at: datetime | None = None
    review_note: str | None = None
    rejection_reason: str | None = None
    review_history: list[dict] = Field(
        default_factory=list,
        description="Earlier rejected submissions of this run, oldest first: {items, note, "
                    "submitted_by_id, submitted_at, reviewed_by_id, reviewed_at, rejection_reason}")

    @field_validator("review_history", mode="before")
    @classmethod
    def _history_list(cls, v):  # noqa: ANN001, ANN206
        return v or []


class VehicleLoadingOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    organization_id: str
    delivery_partner_id: str
    delivery_partner: VehiclePartnerBrief | None = None
    vehicle_id: str | None = None
    vehicle: VehicleBrief | None = None
    warehouse_id: str | None = None
    date: datetime
    status: str
    load_status: str = "confirmed"
    session_date: date_type | None = None
    carried_over: bool = False
    items: list[VehicleLoadingItemOut]
    # The newest closure submission (null when the run was never submitted). `status` of the
    # run itself: active | pending_approval | closed.
    closure: VehicleClosureOut | None = None
    # Flat copies of the newest closure, for apps that do not read `closure`:
    # "" (never submitted) | pending | approved | rejected; the reason only when rejected.
    approval_status: str = ""
    rejection_reason: str | None = None
    created_at: datetime
    updated_at: datetime

    @model_validator(mode="after")
    def _approval(self) -> "VehicleLoadingOut":
        self.approval_status, self.rejection_reason = approval_fields(
            self.closure.model_dump() if self.closure is not None else None)
        return self


class VehicleLoadSummaryOut(BaseModel):
    """One row of the Vehicle Stock page tables (today's loads, load history).

    `id` is the loading session id: open the detail page with GET /vehicle-stock/{id}.
    Units are summed over the session's lines:
      order_units      loaded at the first load (what was loaded for the orders)
      loaded_units     everything that went on the vehicle (first load + extra loads)
      delivered_units  delivered to customers
      returned_units   returned to the warehouse at end of day
      available_units  still on the vehicle: loaded - delivered - returned
    """

    id: str
    date: datetime
    vehicle_id: str | None = None
    vehicle_number: str | None = None
    delivery_partner_id: str
    driver_name: str | None = None
    warehouse_id: str | None = None
    order_units: int
    loaded_units: int
    delivered_units: int
    returned_units: int
    available_units: int
    item_count: int
    status: str
    load_status: str = "confirmed"
    session_date: date_type | None = None
    carried_over: bool = False
    approval_status: str = Field(default="", description='"" | pending | approved | rejected (newest closure)')
    rejection_reason: str | None = None
    updated_at: datetime


class VehicleLoadingCreate(BaseModel):
    """Load a vehicle.

    Two ways to use it. Give a `delivery_id` and per-item `delivery_item_id`s to load
    against a planned delivery — the delivery's loaded quantities move, its
    reservations are consumed and the delivery becomes `loaded`. Or give plain
    product quantities to stock a vehicle with no delivery behind it (a van doing
    ad-hoc field sales).
    """

    delivery_partner_id: str | None = Field(
        default=None, description="Required unless delivery_id is given, which names the partner")
    delivery_id: str | None = None
    warehouse_id: str | None = None
    vehicle_id: str | None = None
    date: datetime | None = None
    items: list[VehicleLoadingItemIn] = Field(default_factory=list)

    @model_validator(mode="after")
    def _check(self) -> "VehicleLoadingCreate":
        if not self.delivery_id and not self.delivery_partner_id:
            raise ValueError("Give delivery_partner_id, or delivery_id to take it from the delivery")
        if not self.delivery_id and not self.items:
            raise ValueError("Give the items to load")
        for item in self.items:
            if not item.delivery_item_id and not item.product_id:
                raise ValueError("Each item needs a product_id, or a delivery_item_id to take it from")
        return self


class LoadedLineOut(BaseModel):
    """What one line's load did to the warehouse and the vehicle."""

    delivery_item_id: str | None = None
    loaded_quantity: float
    warehouse_on_hand_after: float
    vehicle_stock_after: float


class DeliveryLoadOut(BaseModel):
    """The result of loading against a delivery."""

    loading_id: str
    delivery_id: str
    status: str = Field(description="The delivery's status after loading")
    load_status: str | None = Field(
        default=None, description="The vehicle run's load status after loading: draft | pending | confirmed")
    items: list[LoadedLineOut]


class ExtraLoadItem(BaseModel):
    product_id: str
    variant_id: str | None = None
    quantity: int = Field(gt=0)

    @field_validator("variant_id", mode="before")
    @classmethod
    def _blank_to_none(cls, v: object) -> object:
        return None if v == "" else v


class ExtraLoadBody(BaseModel):
    items: list[ExtraLoadItem] = Field(min_length=1)


class EditLoadItem(BaseModel):
    product_id: str
    variant_id: str | None = None
    quantity: int = Field(
        ge=0, strict=True,
        description="The corrected TOTAL loaded on the vehicle for this product (first load + extra "
                    "loads), not a change. Whole units only.")

    @field_validator("variant_id", mode="before")
    @classmethod
    def _blank_to_none(cls, v: object) -> object:
        return None if v == "" else v


class EditLoadBody(BaseModel):
    """Edit Load: the corrected loaded quantity per product of an ACTIVE vehicle run."""

    items: list[EditLoadItem] = Field(min_length=1)


class EndOfDayItem(BaseModel):
    """One line's returned quantity. Name the line by `loading_item_id`, or by
    `product_id` (+ `variant_id`). `returned_qty` left out or null: the server fills
    what is left on the vehicle."""
    loading_item_id: str | None = None
    product_id: str | None = None
    variant_id: str | None = None
    returned_qty: int | None = Field(default=None, ge=0)

    @model_validator(mode="after")
    def _named(self) -> "EndOfDayItem":
        if not self.loading_item_id and not self.product_id:
            raise ValueError("loading_item_id or product_id is required")
        return self

    @field_validator("variant_id", mode="before")
    @classmethod
    def _blank_to_none(cls, v: object) -> object:
        return None if v == "" else v


class EndOfDayBody(BaseModel):
    """Submit the run for closure. Lines not listed (or listed without returned_qty) get
    returned = loaded + extra - delivered (less what is still out for open deliveries)."""
    items: list[EndOfDayItem] = Field(default_factory=list)
    note: str | None = Field(default=None, max_length=500)


class ClosureApproveBody(BaseModel):
    note: str | None = Field(default=None, max_length=500)


class ClosureRejectBody(BaseModel):
    reason: str = Field(min_length=1, max_length=500)


class ReconcileItemIn(BaseModel):
    product_id: str | None = None
    variant_id: str | None = None
    loading_item_id: str | None = None
    physical_qty: int = Field(ge=0, description="Actual physical count counted on vehicle")
    notes: str | None = Field(default=None, max_length=300)

    @field_validator("variant_id", mode="before")
    @classmethod
    def _blank_to_none(cls, v: object) -> object:
        return None if v == "" else v


class ReconcileBody(BaseModel):
    items: list[ReconcileItemIn] = Field(min_length=1)
    notes: str | None = Field(default=None, max_length=500)


class VehicleReconciliationItemOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    loading_item_id: str | None = None
    product_id: str | None = None
    variant_id: str | None = None
    product_name: str
    loaded_qty: int
    extra_qty: int
    delivered_qty: int
    returned_qty: int
    expected_closing_qty: int
    physical_qty: int
    variance_qty: int
    notes: str | None = None


class VehicleReconciliationOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    organization_id: str
    loading_id: str
    reconciled_by_id: str
    status: str
    notes: str | None = None
    created_at: datetime
    updated_at: datetime
    items: list[VehicleReconciliationItemOut] = Field(default_factory=list)

