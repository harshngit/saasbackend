from datetime import datetime

from pydantic import BaseModel, ConfigDict, field_validator

from app.core.phone import mask


class WhatsAppMessageOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    order_id: str
    payment_id: str | None = None
    kind: str                     # bill | receipt
    trigger: str                  # auto | manual
    status: str                   # queued | sent | failed | skipped ("sent" = accepted by MSG91)
    error: str | None = None      # user-safe reason when failed / skipped
    to_phone: str | None = None   # masked, e.g. +91******10
    document_url: str | None = None
    document_name: str | None = None
    requested_by: str | None = None
    created_at: datetime
    sent_at: datetime | None = None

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


class WhatsAppReceiptSend(BaseModel):
    payment_id: str
