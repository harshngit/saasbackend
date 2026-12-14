from datetime import datetime
from app.schemas.choices import InvoicePaymentStatus, SalesStatus, SalesType
from pydantic import BaseModel, ConfigDict, Field, computed_field, field_validator


class InvoiceItemIn(BaseModel):
    """One line of a directly billed sale.

    Send `tax_rate` as a percentage and the tax amount is worked out from the line.
    Send neither and the product's own rate applies, so a counter sale is taxed the
    same as an order for the same goods. `tax` as a flat amount is still accepted for
    older clients.
    """

    product_id: str
    variant_id: str | None = None
    quantity: int = Field(gt=0)
    unit_price: float | None = Field(default=None, ge=0)
    discount: float = Field(default=0, ge=0)
    tax_rate: float | None = Field(
        default=None, ge=0, le=100, description="Tax % on this line. Defaults to the product's rate"
    )
    tax: float = Field(default=0, ge=0, description="Flat tax amount. Ignored when tax_rate applies")
    batch_number: str | None = Field(
        default=None, max_length=60, description="Sell from this lot. Otherwise earliest expiry first"
    )
    serial_numbers: list[str] | None = Field(
        default=None, description="The exact units sold, for a serial-tracked product"
    )

    @field_validator("variant_id", mode="before")
    @classmethod
    def _blank_to_none(cls, v: object) -> object:
        return None if v == "" else v


class WalkInCustomer(BaseModel):
    """The buyer at the counter who is not worth a customer record.

    Whatever they gave is snapshotted onto the invoice; no customer is created and no
    receivable ledger is opened. A walk-in sale that is not fully paid still shows its
    own balance on the invoice.
    """

    name: str | None = Field(default=None, max_length=200)
    mobile_number: str | None = Field(default=None, max_length=20)


class InvoicePaymentIn(BaseModel):
    """The money taken at the counter, settled with the invoice in one transaction."""

    payment_method: str | None = Field(default=None, max_length=30, description="cash | upi | card | …")
    amount: float = Field(gt=0)
    transaction_reference: str | None = Field(default=None, max_length=150)
    received_on: datetime | None = None


class InvoiceItemOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    product_id: str | None
    variant_id: str | None
    product_name: str
    hsn_code: str | None = None
    quantity: int
    unit_price: float
    discount: float
    tax: float = Field(description="Tax amount on the line")
    tax_amount: float | None = Field(default=None, description="Same as `tax` (GST on the line)")
    tax_rate: float | None = Field(default=None, description="The rate it was billed at, as a %")
    line_total: float = Field(description="The line's value before tax, after its own line discount")
    taxable_value: float | None = Field(
        default=None, description="line_total less the line's share of the invoice-level discount; GST is charged on this")
    cgst_rate: float | None = Field(default=None, description="Intra-state supply: half the rate. Null when the supply type is unknown")
    cgst_amount: float | None = None
    sgst_rate: float | None = None
    sgst_amount: float | None = None
    igst_rate: float | None = Field(default=None, description="Inter-state supply: the full rate")
    igst_amount: float | None = None
    # Which lot and which units went out on this line.
    batch_number: str | None = None
    expiry_date: datetime | None = None
    serial_numbers: list[str] | None = None
    delivery_item_id: str | None = None
    order_item_id: str | None = None
    product_image_url: str | None = None



class CustomerBrief(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    name: str
    business_name: str | None


class InvoiceOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    organization_id: str
    invoice_number: str
    order_id: str | None
    customer_id: str | None
    customer: CustomerBrief | None
    walk_in_name: str | None = None
    walk_in_phone: str | None = None
    delivery_id: str | None = None
    invoice_date: datetime
    due_date: datetime | None = None
    status: str
    subtotal: float
    discount: float
    tax: float
    tax_amount: float | None = Field(default=None, description="Same as `tax`")
    taxable_total: float | None = Field(default=None, description="Sum of the lines' taxable_value")
    cgst_total: float | None = Field(default=None, description="Null when the supply type is unknown")
    sgst_total: float | None = None
    igst_total: float | None = None
    supply_type: str | None = Field(
        default=None,
        description="intra_state (CGST + SGST) | inter_state (IGST) | null when the seller's or the "
                    "buyer's state is unknown. State = GSTIN state code, else the state on the record")
    place_of_supply: str | None = Field(default=None, description="The buyer's state, lower-case")
    customer_gstin: str | None = None
    seller_gstin: str | None = None
    additional_charges: float | None = None
    round_off: float | None = None
    total: float
    amount_paid: float
    notes: str | None
    is_credit_note: bool
    credit_note_reason: str | None
    items: list[InvoiceItemOut]
    created_at: datetime
    updated_at: datetime

    # Full Invoice sheet fields
    sales_id: str | None = None
    sales_type: str | None = None
    sales_date: datetime | None = None
    sales_status: str | None = None
    invoice_status: str | None = None
    payment_status: str | None = None
    billing_address: str | None = None
    eway_bill_number: str | None = None
    vehicle_number: str | None = None

    # Razorpay Part B — Invoice Payment Link summary
    has_active_payment_link: bool | None = None
    payment_link_url: str | None = None
    payment_link_status: str | None = None

    order_number: str | None = Field(
        default=None, description="The linked sales order's number (e.g. SO-10001-2026-1253); null without one")

    # Set by GET /invoices and GET /invoices/{id}: the due after the customer's credit notes
    # and unattached credit (display only, see credit_display_service). Not serialised.
    display_outstanding: float | None = Field(default=None, exclude=True)

    @computed_field(description="What is still owed on this invoice (after the customer's "
                                "credit notes and unattached credit on list / detail)")
    @property
    def outstanding_amount(self) -> float:
        if self.is_credit_note:
            return 0.0  # a credit note gives value back; it is never money owed
        if self.display_outstanding is not None:
            return self.display_outstanding
        return round((self.total or 0) - (self.amount_paid or 0), 2)


class InvoiceFromDelivery(BaseModel):
    """Bill an order for what a delivery actually handed over.

    Send `delivery_id` to bill that specific delivery's **delivered** quantities.
    Omit `delivery_id` once the order is fully delivered / collected to bill the aggregated
    order total.
    """

    delivery_id: str | None = None


class InvoiceCreate(BaseModel):
    """Bill a sale directly — the retail counter, a shop sale, a walk-in buyer.

    No sales order and no delivery are involved: stock leaves the warehouse as the
    invoice is raised. Send `payment` and the sale is settled and receipted in the
    same transaction; leave it out and the invoice stands unpaid as a receivable.

    The buyer is either a `customer_id` or a `walk_in_customer` block. One of the two
    is needed — an invoice with neither belongs to nobody.
    """

    customer_id: str | None = None
    walk_in_customer: WalkInCustomer | None = None
    warehouse_id: str | None = Field(
        default=None, description="Which warehouse the goods leave. Defaults to the firm's default"
    )
    payment: InvoicePaymentIn | None = Field(
        default=None, description="Money taken now. Omit for a credit sale"
    )
    invoice_date: datetime | None = None
    discount: float = Field(default=0, ge=0)
    tax: float = Field(default=0, ge=0)
    additional_charges: float | None = Field(
        default=None, description="Freight, packing or delivery fee added to the total"
    )
    round_off: float | None = Field(
        default=None, description="Paise rounding, positive or negative, applied to the total"
    )
    notes: str | None = None
    items: list[InvoiceItemIn] = Field(min_length=1)

    # Full Invoice sheet fields (sales_id / invoice_number are auto-generated)
    sales_type: SalesType | None = Field(default=None, description="Quotation | Sales Order | Invoice | POS Sale | Return | Credit Note")
    sales_date: datetime | None = None
    sales_status: SalesStatus | None = Field(default=None, description="Draft | Confirmed | Completed | Cancelled | Returned")
    invoice_status: str | None = Field(default=None, max_length=30, description="Draft, Issued, Paid, …")
    payment_status: InvoicePaymentStatus | None = Field(default=None, description="Unpaid | Partial | Paid | Refunded")
    billing_address: str | None = Field(default=None, description="Defaults to the customer's billing address")
    eway_bill_number: str | None = Field(default=None, max_length=50, description="GST E-Way Bill Number")
    vehicle_number: str | None = Field(default=None, max_length=50, description="Transport Vehicle Number")


class CreditNoteItem(BaseModel):
    product_id: str
    variant_id: str | None = None
    quantity: int = Field(gt=0)

    @field_validator("variant_id", mode="before")
    @classmethod
    def _blank_to_none(cls, v: object) -> object:
        return None if v == "" else v


class CreditNoteBody(BaseModel):
    items: list[CreditNoteItem] | None = None
    reason: str | None = Field(default=None, max_length=500)
