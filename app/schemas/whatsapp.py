from datetime import datetime

from pydantic import BaseModel, ConfigDict, field_validator, model_validator

from app.core.phone import mask


class WhatsAppMessageOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    order_id: str
    payment_id: str | None = None   # receipts: the payment
    invoice_id: str | None = None   # invoices: the invoice
    delivery_id: str | None = None  # bills ("payment not completed"): the delivery
    kind: str                     # receipt | invoice | bill
    trigger: str                  # auto | manual
    status: str                   # queued | sent | failed | skipped ("sent" = accepted by MSG91)
    error: str | None = None      # user-safe reason when failed / skipped
    to_phone: str | None = None   # masked, e.g. +91******10
    document_url: str | None = None
    document_name: str | None = None
    requested_by: str | None = None
    created_at: datetime
    sent_at: datetime | None = None

    @model_validator(mode="after")
    def _invoice_ref(self) -> "WhatsAppMessageOut":
        # The row keeps an invoice message's invoice id in payment_id (no extra column).
        if self.kind == "invoice":
            self.invoice_id, self.payment_id = self.payment_id, None
        elif self.kind == "bill":
            self.delivery_id, self.payment_id = self.payment_id, None
        return self

    @field_validator("to_phone", mode="after")
    @classmethod
    def _mask(cls, v: str | None) -> str | None:
        return mask(v) if v else None

    @field_validator("document_url", mode="after")
    @classmethod
    def _url(cls, v: str | None) -> str | None:
        from app.core.files import normalize_file_url
        return normalize_file_url(v)


class WhatsAppStatusOut(BaseModel):
    available: bool                       # can this firm send WhatsApp messages now
    unavailable_reason: str | None = None
    messages: list[WhatsAppMessageOut]    # newest first


class PartnerWhatsAppMessageOut(BaseModel):
    """A WhatsApp history row for the Delivery Partner app: no document link, no requester."""
    id: str
    kind: str                       # receipt | invoice | bill
    trigger: str                    # auto | manual
    status: str                     # queued | sent | failed | skipped
    error: str | None = None
    to_phone: str | None = None     # masked, e.g. +91******10
    document_name: str | None = None
    payment_id: str | None = None
    invoice_id: str | None = None
    delivery_id: str | None = None
    created_at: datetime
    sent_at: datetime | None = None


class PartnerWhatsAppStatusOut(BaseModel):
    order_id: str
    order_number: str
    available: bool
    unavailable_reason: str | None = None
    messages: list[PartnerWhatsAppMessageOut]   # newest first


class WhatsAppReceiptSend(BaseModel):
    payment_id: str


class WhatsAppInvoiceSend(BaseModel):
    invoice_id: str | None = None   # omit for the order's latest invoice


class WhatsAppBillSend(BaseModel):
    delivery_id: str | None = None   # omit for the order's latest delivered delivery (or none)
