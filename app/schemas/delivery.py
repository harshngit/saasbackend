from datetime import date, datetime
from pydantic import AliasChoices, BaseModel, ConfigDict, Field, field_validator, model_validator

from app.core.workflow import public_delivery_status, public_order_status


class DeliveryStatusLine(BaseModel):
    """What the customer has received in total so far on one order line (Partial)."""
    order_item_id: str
    delivered_quantity: float = Field(ge=0)


class DeliveryStatusUpdate(BaseModel):
    status: str = Field(description="Delivered | Partial | Failed | Rescheduled")
    reason: str | None = Field(default=None, max_length=500)
    items: list[DeliveryStatusLine] | None = Field(
        default=None,
        description="Partial only: the quantity delivered so far per order line (a total, not "
                    "this hand-over). Lines left out keep what was already recorded.",
    )

    @field_validator("status")
    @classmethod
    def _valid_status(cls, v: str) -> str:
        choices = {"Delivered", "Partial", "Failed", "Rescheduled"}
        if v not in choices:
            raise ValueError(f"status must be one of {choices}")
        return v

    @model_validator(mode="after")
    def _check_reason(self) -> "DeliveryStatusUpdate":
        if self.status != "Delivered" and not self.reason:
            raise ValueError("reason is required for statuses other than 'Delivered'")
        return self


class DeliveryRejectBody(BaseModel):
    reason: str | None = Field(default=None, max_length=500)


class DeliveryItemBase(BaseModel):
    product_id: str | None = None
    variant_id: str | None = None
    delivered_quantity: float


class DeliveryItemCreate(DeliveryItemBase):
    pass


class DeliveryItemOut(DeliveryItemBase):
    model_config = ConfigDict(from_attributes=True)
    id: str
    product_name: str
    product_image_url: str | None = None


class DeliveryNoteBase(BaseModel):
    delivery_note_number: str | None = Field(default=None, description="Auto-generated when omitted")
    delivery_date: datetime | None = None
    sales_order_id: str | None = None
    customer_id: str | None = None
    warehouse: str | None = None
    delivery_address: str | None = None
    delivery_status: str | None = "pending"


class DeliveryNoteCreate(DeliveryNoteBase):
    items: list[DeliveryItemCreate]


class DeliveryCustomerBrief(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: str
    name: str
    business_name: str | None = None
    phone: str | None = None
    email: str | None = None
    delivery_address: str | None = None
    outstanding_balance: float | None = None
    previous_pending_balance: float | None = None


class DeliveryOrderBrief(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: str
    order_number: str
    status: str | None = None
    fulfilment_status: str | None = None
    total: float | None = None

    @field_validator("status", mode="before")
    @classmethod
    def _public_order_status(cls, v: str | None) -> str | None:
        """This is a Sales Order status embedded in a Delivery response — same
        public Order mapping as OrderOut.status, so it can never disagree."""
        return public_order_status(v)


class DeliveryWarehouseBrief(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: str
    name: str


class DeliveryNoteOut(DeliveryNoteBase):
    model_config = ConfigDict(from_attributes=True)

    id: str
    organization_id: str
    created_at: datetime
    updated_at: datetime

    items: list[DeliveryItemOut]
    customer: DeliveryCustomerBrief | None = None
    sales_order: DeliveryOrderBrief | None = None


# --------------------------- the unified Delivery ---------------------------
# A Delivery is planned against a Sales Order, loaded onto a vehicle, dispatched, and
# then confirmed. Its own id is the identifier every endpoint below takes:
#
#     Sales Order ord_001 → Delivery del_001 → Delivery Item di_001 → Invoice inv_001


class DeliveryPlanItem(BaseModel):
    """How much of one order line this delivery will take out."""

    order_item_id: str
    planned_quantity: float = Field(gt=0)


class DeliveryPlanCreate(BaseModel):
    """Plan a delivery for an order.

    Anyone with the `deliveries` create permission may plan one — a Dispatch or
    Warehouse role, not only an Admin. Naming a partner is planning, not dispatch:
    the delivery starts `planned` and only goes in transit once it has been loaded
    and dispatched.

    Omit `items` to plan the whole outstanding quantity of every order line.
    """

    order_id: str
    delivery_partner_id: str | None = None
    vehicle_id: str | None = None
    warehouse_id: str | None = Field(
        default=None, description="Defaults to the order's own warehouse")
    scheduled_date: datetime | None = None
    delivery_address: str | None = None
    notes: str | None = Field(default=None, max_length=1000)
    items: list[DeliveryPlanItem] | None = None


class DeliveryPickItem(BaseModel):
    delivery_item_id: str
    picked_quantity: float = Field(gt=0)


class DeliveryPickBody(BaseModel):
    items: list[DeliveryPickItem]


class DeliveryPlanUpdate(BaseModel):
    """Re-plan or dispatch a delivery. Only the fields you send change.

    Setting `status` to `in_transit` is the dispatch step: it stamps `dispatched_at`
    and `dispatched_by_id`, and only then is the delivery live for the partner.
    Confirming the outcome is POST /deliveries/{id}/confirm, not this.
    """

    delivery_partner_id: str | None = None
    vehicle_id: str | None = None
    scheduled_date: datetime | None = None
    delivery_address: str | None = None
    notes: str | None = Field(default=None, max_length=1000)
    status: str | None = Field(
        default=None, pattern="^(planned|in_transit|cancelled)$",
        description="in_transit dispatches it; cancelled abandons the plan",
    )


class DeliveryLineOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    order_item_id: str | None = None
    product_id: str | None = None
    variant_id: str | None = None
    product_name: str
    planned_quantity: float = 0
    picked_quantity: float = 0
    loaded_quantity: float = 0
    delivered_quantity: float = 0
    pending_quantity: float = 0
    remaining_quantity: float = 0
    batch_number: str | None = None
    expiry_date: datetime | None = None
    serial_numbers: list | None = None
    product_image_url: str | None = None
    uom: str | None = None
    warehouse_available: float | None = None
    weight_kg: float | None = None
    # Pricing locked on the sales order line (order_item_id), never the product's current
    # price. Null on a line with no order line behind it (no price is stored for those).
    sku: str | None = Field(default=None, description="The variant's SKU for a variant line, else the product's")
    variant_name: str | None = None
    unit_price: float | None = Field(default=None, description="Order line's unit price, as ordered")
    discount_percent: float | None = Field(default=None, description="Order line's discount %")
    tax_rate: float | None = Field(default=None, description="Order line's GST rate %")
    line_total: float | None = Field(
        default=None,
        description="Value before tax for this delivery line's quantity (delivered once confirmed, "
                    "else planned), at the order line's price and discount -- the order page rule")

    @model_validator(mode="after")
    def _fill_remaining(self) -> "DeliveryLineOut":
        if self.remaining_quantity == 0 and self.pending_quantity > 0:
            self.remaining_quantity = self.pending_quantity
        elif self.pending_quantity == 0 and self.remaining_quantity > 0:
            self.pending_quantity = self.remaining_quantity
        return self


class DeliveryPartnerOption(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    name: str
    is_active: bool = True
    role: str = "delivery_partner"


class DeliveryPartnerBrief(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: str
    name: str
    phone: str | None = None
    email: str | None = None
    employee_id: str | None = None
    profile_photo: str | None = None
    designation: str | None = None

    @field_validator("profile_photo", mode="after")
    @classmethod
    def _normalize_profile_photo(cls, v: str | None) -> str | None:
        from app.core.files import normalize_file_url
        return normalize_file_url(v)


class VehicleBrief(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: str
    vehicle_number: str
    vehicle_type: str | None = None
    capacity_kg: float | None = None


class DeliveryHistoryActorBrief(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: str
    name: str


class DeliveryHistoryOut(BaseModel):
    """One Delivery timeline event — see app.models.delivery.DeliveryHistory
    and delivery_service.record_history. `actor` is built from the row's own
    denormalized actor_id/actor_name (never a join back to `users`), so it
    still reads correctly after the acting user has been deleted.
    """

    model_config = ConfigDict(from_attributes=True)

    id: str
    event_type: str
    previous_status: str | None = None
    new_status: str | None = None
    actor: DeliveryHistoryActorBrief | None = None
    notes: str | None = None
    event_metadata: dict | None = None
    created_at: datetime

    @model_validator(mode="before")
    @classmethod
    def _build_actor(cls, data: object) -> object:
        """Accepts either a DeliveryHistory ORM row (actor_id/actor_name
        columns) or an already-shaped dict; only the ORM-row case needs the
        actor object assembled."""
        if hasattr(data, "actor_id"):
            actor_id = getattr(data, "actor_id", None)
            actor_name = getattr(data, "actor_name", None)
            return {
                "id": data.id,
                "event_type": data.event_type,
                "previous_status": data.previous_status,
                "new_status": data.new_status,
                "actor": {"id": actor_id, "name": actor_name} if actor_id else None,
                "notes": data.notes,
                # confirm_fingerprint is internal (recognises a retried confirm); not shown.
                "event_metadata": (
                    {k: v for k, v in data.event_metadata.items() if k != "confirm_fingerprint"} or None
                    if isinstance(data.event_metadata, dict) and "confirm_fingerprint" in data.event_metadata
                    else data.event_metadata
                ),
                "created_at": data.created_at,
            }
        return data


class DeliveryPod(BaseModel):
    photo_file_ids: list[str] = Field(default_factory=list)
    signature_file_id: str | None = None


class DeliveryOut(BaseModel):
    """One delivery, keyed by its own id."""

    model_config = ConfigDict(from_attributes=True)

    id: str
    organization_id: str
    delivery_number: str = Field(description="Human code, DLV-… / DN-…")
    order_id: str | None = None
    order_number: str | None = None
    order_status: str | None = None
    order_total: float | None = None
    fulfilment_status: str | None = None
    order: DeliveryOrderBrief | None = None
    customer_id: str | None = None
    customer: DeliveryCustomerBrief | None = None
    delivery_partner_id: str | None = None
    delivery_partner: DeliveryPartnerBrief | None = None
    vehicle_id: str | None = None
    vehicle: VehicleBrief | None = None
    warehouse_id: str | None = None
    warehouse: DeliveryWarehouseBrief | None = None
    delivery_address: str | None = None
    scheduled_date: datetime | None = None
    status: str = Field(
        description="Client-facing Delivery status: pending | accepted | in_transit | "
                    "partially_delivered | delivered | returned | rejected | cancelled. "
                    "(Internally planned/accepted/rejected/ready/loaded/in_transit/"
                    "partially_delivered/delivered/failed/cancelled — see "
                    "app.core.workflow.public_delivery_status.)")
    # The raw, ungrouped internal status — in particular, distinguishes
    # `loaded` (goods on the vehicle, not yet dispatched) from `in_transit`
    # (dispatched), which `status` above deliberately reports identically
    # for the public/business-display contract. A timeline UI that needs a
    # genuine "Vehicle Loaded" step distinct from "In Transit" should read
    # this field (or the persisted `timeline`), not `status`.
    internal_status: str = Field(
        default="", description="planned | accepted | rejected | ready | loaded | in_transit | "
                                 "partially_delivered | delivered | failed | cancelled"
    )
    picking_status: str = "not_started"
    dispatched_at: datetime | None = None
    dispatched_by_id: str | None = None
    confirmed_at: datetime | None = None
    failure_reason: str | None = None
    receiver_name: str | None = Field(default=None, description="Who physically accepted the goods")
    notes: str | None = None
    items: list[DeliveryLineOut]
    planned_total: float = 0
    loaded_total: float = 0
    delivered_total: float = 0
    pod: DeliveryPod = Field(default_factory=DeliveryPod)
    amount_due: float = Field(
        default=0, description="Order total less what has been received against it (credit applied): "
                               "what is left to collect for the whole order, including a part not invoiced yet")
    order_remaining_balance: float = Field(
        default=0, description="The order's remaining_balance as GET /orders/{id} and "
                               "GET /dashboard/delivery-partner/orders show it (its invoices' due, credit applied). "
                               "Equal to amount_due once the whole order is invoiced and nothing was returned")
    previous_pending_balance: float | None = Field(
        default=None, description="Customer previous pending balance prior to current order"
    )
    created_at: datetime
    updated_at: datetime

    # Only populated on GET /deliveries/by-id/{id} (the detail endpoint) —
    # deliberately left empty on list responses (GET /deliveries) so listing
    # many deliveries never pulls in every one's full timeline. See
    # routers/deliveries.py::_delivery_out's `include_timeline` parameter.
    timeline: list["DeliveryHistoryOut"] = Field(default_factory=list)

    @field_validator("status", mode="before")
    @classmethod
    def _public_status(cls, v: str) -> str:
        """Normalize the internal Delivery `status` to the client-facing value at
        the API boundary — the stored value is never touched. Applies to every
        endpoint that returns DeliveryOut (list, detail, plan/update/accept/
        reject/load/confirm)."""
        return public_delivery_status(v)

    @field_validator("order_status", mode="before")
    @classmethod
    def _public_order_status(cls, v: str | None) -> str | None:
        """This is the parent Sales Order's status, carried at the top level of
        the Delivery response — same public Order mapping as OrderOut.status."""
        return public_order_status(v)


class DeliveryConfirmItem(BaseModel):
    delivery_item_id: str
    delivered_quantity: float = Field(ge=0)


class DeliveryConfirm(BaseModel):
    """Record the outcome: what was actually handed over, plus the proof.

    Delivering less than was loaded leaves the rest **on the vehicle** — it is not
    put back into the warehouse. It stays there until a re-attempt or the
    end-of-day return.
    """

    items: list[DeliveryConfirmItem] = Field(default_factory=list)
    pod_photo_file_ids: list[str] = Field(
        default_factory=list, description="file_ids from POST /files/upload")
    delivery_proof_url: str | None = Field(
        default=None, description="Single delivery proof screenshot / photo URL or file_id"
    )
    signature_file_id: str | None = None
    receiver_name: str | None = Field(
        default=None, max_length=150, description="Who physically accepted the goods"
    )
    notes: str | None = Field(default=None, max_length=1000)
    failed: bool = Field(
        default=False,
        description="Nothing was handed over. Vehicle stock is untouched and "
                    "failure_reason is required.",
    )
    failure_reason: str | None = Field(default=None, max_length=500)
    # Optional payment taken at the door. payment_amount > 0 records one customer collection
    # (awaiting approval) in the same transaction as the confirm; 0 / missing: no collection.
    payment_amount: float | None = Field(default=None, ge=0, description="Amount collected at hand-over")
    payment_method: str | None = Field(default=None, description="cash | upi | cheque | bank_transfer | card")
    payment_proof_url: str | None = Field(default=None, description="Payment proof screenshot URL or file_id")

    @model_validator(mode="after")
    def _check(self) -> "DeliveryConfirm":
        if self.failed and not self.failure_reason:
            raise ValueError("failure_reason is required when failed is true")
        if not self.failed and not self.items:
            raise ValueError("Send the delivered quantities, or set failed with a reason")
        if self.delivery_proof_url and self.delivery_proof_url not in self.pod_photo_file_ids:
            self.pod_photo_file_ids.append(self.delivery_proof_url)
        return self


class SurplusSourceOut(BaseModel):
    """One delivery on the same vehicle run with units it did not take."""

    delivery_id: str
    delivery_number: str
    delivery_item_id: str
    available: float


class DeliveryCapacityItemOut(BaseModel):
    """How much one line can receive in the delivery app right now.

    `max_allowed_delivery = own_remaining + transferable_surplus`. The surplus is
    capped by what the vehicle physically holds, so the sources can add up to more
    than `transferable_surplus`.
    """

    delivery_item_id: str
    product_id: str | None = None
    variant_id: str | None = None
    product_name: str
    batch_number: str | None = None
    ordered_quantity: float | None = None
    planned_quantity: float
    loaded_quantity: float
    delivered_quantity: float
    own_remaining: float
    transferable_surplus: float
    max_allowed_delivery: float
    redistribution_blocked_reason: str | None = None
    surplus_sources: list[SurplusSourceOut] = Field(default_factory=list)


class DeliveryCapacityOut(BaseModel):
    delivery_id: str
    delivery_number: str
    status: str
    vehicle_loading_id: str | None = None
    delivered_value: float = Field(
        default=0, description="This delivery's delivered units billed at the order lines' "
                               "price, discount and tax — what a delivery invoice would bill")
    order_delivered_value: float = Field(
        default=0, description="Every delivered unit on the order, billed the same way")
    paid_amount: float = Field(default=0, description="Paid on the order's invoices")
    app_amount_due: float = Field(
        default=0, description="max(order_delivered_value - paid_amount, 0). Unlike amount_due "
                               "(order total less payments), this follows what was delivered. "
                               "Invoice the delivery before collecting more than the order total.")
    items: list[DeliveryCapacityItemOut] = Field(default_factory=list)

    @field_validator("status", mode="before")
    @classmethod
    def _public_status(cls, v: str | None) -> str | None:
        return public_delivery_status(v)


class AppDeliveryConfirmItem(DeliveryConfirmItem):
    expected_max: float | None = Field(
        default=None, ge=0,
        description="The max_allowed_delivery the app showed. If the server's figure "
                    "has changed since, the confirm is refused with 409.",
    )


class AppDeliveryConfirm(DeliveryConfirm):
    """DeliveryConfirm for the delivery app: a line may receive more than was loaded
    for it, up to the spare units on the same vehicle run."""

    items: list[AppDeliveryConfirmItem] = Field(default_factory=list)


class ReallocationOut(BaseModel):
    from_delivery_id: str
    from_delivery_item_id: str
    to_delivery_item_id: str
    product_id: str | None = None
    variant_id: str | None = None
    quantity: float


class AppDeliveryConfirmOut(DeliveryOut):
    reallocations: list[ReallocationOut] = Field(default_factory=list)
    collection: "DeliveryCollectionOut | None" = Field(
        default=None, description="The collection recorded from payment_amount; null when none was sent")
    delivered_value: float = Field(
        default=0, description="This delivery's delivered units billed at the order lines' "
                               "price, discount and tax — what a delivery invoice would bill")
    order_delivered_value: float = Field(
        default=0, description="Every delivered unit on the order, billed the same way")
    paid_amount: float = Field(default=0, description="Paid on the order's invoices")
    app_amount_due: float = Field(
        default=0, description="max(order_delivered_value - paid_amount, 0). Unlike amount_due "
                               "(order total less payments), this follows what was delivered. "
                               "Invoice the delivery before collecting more than the order total.")


# The collection status the API reports, derived from the stored reconciliation_status.
# A field collection is not yet in the customer's accounts: it waits for an accountant.
COLLECTION_STATUS_BY_RECONCILIATION = {
    "recorded": "awaiting_reconciliation",
    "reconciled": "reconciled",
    "voided": "voided",
}


def collection_status(reconciliation_status: str | None) -> str | None:
    if reconciliation_status is None:
        return None
    return COLLECTION_STATUS_BY_RECONCILIATION.get(reconciliation_status, reconciliation_status)


class DeliveryCollectionCreate(BaseModel):
    amount: float = Field(gt=0, description="Collection amount")
    payment_mode: str = Field(default="cash", description="cash | upi | cheque | bank_transfer | card | object")
    reference: str | None = Field(default=None, max_length=150)
    notes: str | None = Field(default=None, max_length=1000)
    payment_proof_url: str | None = Field(default=None, description="Proof of payment screenshot URL or file_id")
    payment_date: datetime | str | None = Field(
        default=None, description="Business day of the payment (YYYY-MM-DD); default today. Not the record time."
    )


class CollectionAllocationIn(BaseModel):
    invoice_id: str
    amount: float = Field(gt=0)


class CustomerCollectionCreate(BaseModel):
    customer_id: str
    amount: float = Field(gt=0, description="Collection amount must be greater than zero")
    payment_method: str | None = Field(default="cash")
    payment_mode: str | None = Field(default=None)
    reference: str | None = Field(default=None, max_length=150)
    notes: str | None = Field(default=None, max_length=1000)
    payment_date: datetime | str | None = Field(default=None)
    payment_proof_url: str | None = Field(default=None, description="Proof of payment screenshot URL or file_id")
    allocations: list[CollectionAllocationIn] | None = Field(default_factory=list)
    source: str | None = Field(default="delivery_partner")
    delivery_id: str | None = Field(default=None)
    order_id: str | None = Field(
        default=None,
        validation_alias=AliasChoices("order_id", "sales_order_id"),
        description="The customer's sales order this money is for (optional). Must belong to "
                    "customer_id. Saved on the collection and used to settle that order's "
                    "invoice when the collection is reconciled.",
    )


class CollectionAllocationOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    invoice_id: str
    order_id: str | None = None
    amount: float
    invoice_number: str | None = None

    @model_validator(mode="before")
    @classmethod
    def _fill_order_id(cls, data: object) -> object:
        if hasattr(data, "invoice") and getattr(data, "invoice"):
            inv = getattr(data, "invoice")
            if hasattr(inv, "order_id"):
                return {
                    "invoice_id": getattr(data, "invoice_id", None),
                    "order_id": getattr(inv, "order_id", None),
                    "amount": getattr(data, "amount", 0.0),
                    "invoice_number": getattr(inv, "invoice_number", None),
                }
        return data



class DeliverySummaryOut(BaseModel):
    """GET /deliveries/summary: counts in one call. Every key is always present (0 when none)."""

    total: int
    by_status: dict[str, int] = Field(
        description="By the public status each delivery shows: unassigned, pending, accepted, in_transit, "
                    "partially_delivered, delivered, rejected, returned, cancelled",
    )
    by_internal_status: dict[str, int] = Field(
        description="By the stored workflow status: planned, accepted, rejected, ready, loaded, in_transit, "
                    "partially_delivered, delivered, failed, cancelled (failed is shown as returned)",
    )


class CollectionTotals(BaseModel):
    count: int
    amount: float


class CollectionSummaryOut(BaseModel):
    """GET /deliveries/collections/summary: totals for the collections the history would list."""

    total: CollectionTotals = Field(description="All matching collections, whatever their status")
    by_status: dict[str, CollectionTotals] = Field(
        description="awaiting_reconciliation, reconciled, voided (always present)"
    )
    by_payment_mode: dict[str, CollectionTotals]


class CollectionAttachmentOut(BaseModel):
    """One proof file of a collection, as a working link.
    kind: payment_proof (the collection's payment_proof_url) | delivery_photo |
    delivery_signature (the linked delivery's proof of delivery)."""

    url: str
    name: str | None = None
    kind: str | None = None


class DeliveryCollectionOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    organization_id: str
    delivery_id: str | None = None
    order_id: str | None = None
    sales_order_id: str | None = None
    customer_id: str | None = None
    delivery_partner_id: str | None = None
    collector_id: str | None = None
    source: str | None = "delivery_partner"
    amount: float
    allocated_amount: float | None = None
    unallocated_amount: float | None = None
    payment_mode: str
    reference: str | None = None
    notes: str | None = None
    payment_proof_url: str | None = None
    collected_at: datetime
    payment_date: date | None = Field(default=None, description="Business day of the payment (YYYY-MM-DD); collected_at is when it was recorded")
    reconciliation_status: str = Field(description="recorded | reconciled | voided")
    status: str | None = Field(
        default=None,
        description="awaiting_reconciliation | reconciled | voided. Derived from "
                    "reconciliation_status (recorded = awaiting_reconciliation); not stored.",
    )
    reconciled_at: datetime | None = None
    reconciled_by_id: str | None = None
    customer_payment_id: str | None = None
    allocations: list[CollectionAllocationOut] | None = Field(default_factory=list)
    created_at: datetime
    updated_at: datetime
    # The app's status: collected (taken, not completed yet) | completed (reconciled) | voided.
    collection_status: str | None = Field(default=None, description="collected | completed | voided")
    # Display fields. The collection list (plain and views) and GET /collections/{id} fill
    # them; other endpoints may leave them null. Null also when the related record is gone.
    customer_name: str | None = None
    customer_code: str | None = None
    business_name: str | None = None
    contact_name: str | None = None
    collected_by_user_id: str | None = Field(
        default=None, description="Who recorded the collection (same as delivery_partner_id / collector_id, "
                                  "which keep that meaning for older clients); may be an Admin or Accountant")
    collected_by_name: str | None = None
    assigned_delivery_partner_id: str | None = Field(
        default=None, description="The partner assigned to the linked delivery; null for a general collection")
    delivery_partner_name: str | None = Field(default=None, description="Name of assigned_delivery_partner_id")
    delivery_number: str | None = Field(default=None, description="The linked delivery's number, if any")
    order_number: str | None = Field(default=None, description="The linked sales order's number, if any")
    reconciled_by_user_id: str | None = Field(default=None, description="Who confirmed it (same as reconciled_by_id)")
    reconciled_by_name: str | None = None
    completed_at: datetime | None = Field(default=None, description="When it was confirmed (reconciled_at); "
                                                                     "null unless completed")
    receipt_number: str | None = Field(default=None, description="Receipt number of customer_payment_id, the "
                                                                 "payment the confirmation created")
    attachments: list[CollectionAttachmentOut] = Field(
        default_factory=list,
        description="Every proof as a link: payment_proof_url first (still sent on its own too), then, "
                    "in the collection list and detail, the linked delivery's proof photos and signature")

    @field_validator("payment_proof_url", mode="after")
    @classmethod
    def _normalize_payment_proof(cls, v: str | None) -> str | None:
        from app.core.files import normalize_file_url
        return normalize_file_url(v)

    @model_validator(mode="after")
    def _populate_computed_fields(self) -> "DeliveryCollectionOut":
        if not self.collector_id and self.delivery_partner_id:
            self.collector_id = self.delivery_partner_id
        self.status = collection_status(self.reconciliation_status)
        self.collection_status = CANONICAL_COLLECTION_STATUS.get(self.reconciliation_status, self.reconciliation_status)
        self.collected_by_user_id = self.delivery_partner_id
        self.reconciled_by_user_id = self.reconciled_by_id
        self.completed_at = self.reconciled_at if self.reconciliation_status == "reconciled" else None
        if self.payment_proof_url and not any(a.url == self.payment_proof_url for a in self.attachments):
            self.attachments.insert(0, CollectionAttachmentOut(
                url=self.payment_proof_url, name="Payment proof", kind="payment_proof"))
        if self.allocations:
            alloc_sum = sum(a.amount for a in self.allocations)
            self.allocated_amount = round(alloc_sum, 2)
            self.unallocated_amount = round(max(self.amount - alloc_sum, 0.0), 2)
        else:
            self.allocated_amount = self.amount
            self.unallocated_amount = 0.0
        return self


# ------------------------------------------- GET /deliveries/collections?view=pending|collected
# The app's collection status (To Collect -> Collected -> Completed). Stored
# reconciliation_status -> collection_status:
#   recorded   -> collected  (money taken by the partner; accounting not completed yet)
#   reconciled -> completed  (reconciled; the payment / receipt is recorded)
#   voided     -> voided     (cancelled / reversed; in neither view, history only)
# reconciliation_status and status (awaiting_reconciliation | ...) stay on the row unchanged.
CANONICAL_COLLECTION_STATUS = {"recorded": "collected", "reconciled": "completed", "voided": "voided"}


class CollectionsPagination(BaseModel):
    page: int
    page_size: int
    total: int
    total_pages: int


class CollectionsViewSummary(BaseModel):
    """Over every record matching the view and filters, not just this page."""

    total_pending: int = Field(default=0, description="view=pending: customers that can be collected from")
    total_pending_amount: float = Field(default=0.0, description="view=pending: their total collectable_amount")
    total_outstanding_amount: float = Field(default=0.0, description="view=pending: their total outstanding")
    total_pending_collection_amount: float = Field(
        default=0.0, description="view=pending: their collections taken but not completed yet")
    total_collected: float = Field(default=0.0, description="view=collected: collected + completed amount")
    collected_count: int = Field(default=0, description="view=collected: number of records (collected + completed)")
    collected_amount: float = Field(default=0.0, description="Status `collected` only (not completed yet)")
    collected_only_count: int = Field(default=0, description="Status `collected` only")
    completed_amount: float = 0.0
    completed_count: int = 0
    awaiting_approval_amount: float = Field(default=0.0, description="Same as collected_amount (older name)")
    awaiting_approval_count: int = Field(default=0, description="Same as collected_only_count (older name)")
    approved_amount: float = Field(default=0.0, description="Same as completed_amount (older name)")
    approved_count: int = Field(default=0, description="Same as completed_count (older name)")
    cash_total: float = 0.0
    bank_transfer_total: float = Field(default=0.0, description="bank_transfer / bank / neft / rtgs / imps")
    upi_total: float = 0.0
    cheque_total: float = 0.0
    other_total: float = 0.0
    by_payment_mode: dict[str, float] = Field(default_factory=dict)


class PendingCollectionCustomerOut(BaseModel):
    id: str = Field(description="The customer's id (same as customer_id) -- what the Collect action takes")
    customer_id: str
    customer_code: str | None = None
    customer_name: str
    business_name: str | None = None
    contact_name: str | None = None
    phone: str | None = None
    address: str | None = None
    profile_photo_url: str | None = None
    latitude: float | None = None
    longitude: float | None = None
    outstanding_amount: float
    pending_collection_amount: float = Field(
        default=0.0, description="Collected from this customer but not completed yet (voided excluded)")
    collectable_amount: float = Field(
        description="outstanding_amount - pending_collection_amount; the most a new collection may be (409 above)")
    collection_status: str | None = Field(default=None, description="Always null in this view")
    status: str = "to_collect"


class CollectedCollectionOut(DeliveryCollectionOut):
    """A collection row (same fields as GET /deliveries/collections) plus the names the
    Collected tab shows."""

    collection_id: str | None = None
    phone: str | None = None
    profile_photo_url: str | None = None
    latitude: float | None = None
    longitude: float | None = None
    amount_collected: float | None = None

    @model_validator(mode="after")
    def _collected_fields(self) -> "CollectedCollectionOut":
        self.collection_id = self.id
        self.amount_collected = self.amount
        return self


class PendingCollectionsViewOut(BaseModel):
    view: str = "pending"
    items: list[PendingCollectionCustomerOut]
    total: int
    page: int
    page_size: int
    total_pages: int
    pagination: CollectionsPagination
    summary: CollectionsViewSummary


class CollectedCollectionsViewOut(BaseModel):
    view: str = "collected"
    items: list[CollectedCollectionOut]
    total: int
    page: int
    page_size: int
    total_pages: int
    pagination: CollectionsPagination
    summary: CollectionsViewSummary


class DeliveryBatchLoadRequest(BaseModel):
    delivery_ids: list[str] = Field(min_length=1)


class DeliveryBatchLoadItemOut(BaseModel):
    delivery_id: str
    ok: bool
    detail: str = Field(description="Human-readable outcome (same text as `message`)")
    delivery: DeliveryOut | None = None
    code: str | None = Field(
        default=None, description="Machine-readable error code when the backend gives one, e.g. DAY_END_CLOSED; "
                                  "null on success and for errors without a code")
    message: str | None = Field(default=None, description="Human-readable outcome; same as `detail`")


class DeliveryBatchLoadResponse(BaseModel):
    results: list[DeliveryBatchLoadItemOut]


class DeliveryConfirmOut(DeliveryOut):
    """POST /deliveries/{id}/confirm: the delivery, plus the collection recorded from
    payment_amount (null when no payment was sent)."""

    collection: DeliveryCollectionOut | None = None


AppDeliveryConfirmOut.model_rebuild()


class PaymentNotCompletedBody(BaseModel):
    """POST /deliveries/{id}/payment-not-completed (optional body)."""

    note: str | None = Field(default=None, max_length=500)


class PaymentNotCompletedOut(BaseModel):
    """The "payment not completed" outcome of a delivery. Nothing was paid."""

    delivery_id: str
    order_id: str
    order_number: str | None = None
    payment_status: str = "payment_not_completed"
    bill_number: str
    total_amount: float
    balance_due: float
    recorded_at: datetime
    already_recorded: bool = False
    # The bill's WhatsApp message (sent | failed | skipped), or null while it is still going out.
    whatsapp_message: "WhatsAppMessageOut | None" = None


from app.schemas.whatsapp import WhatsAppMessageOut  # noqa: E402

PaymentNotCompletedOut.model_rebuild()
