"""One WhatsApp message (payment receipt or delivered-order invoice) sent, or attempted, to a customer.

The table is created by alembic/pending/..._whatsapp_messages.py. Until that is released,
whatsapp_service.log_available() is False and no WhatsApp message is sent at all (nothing
else in the app reads this table)."""
import uuid
from datetime import datetime, timezone

from sqlalchemy import DateTime, ForeignKey, Index, String
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base

# "bill" rows may exist from before bills were replaced by the invoice; none are made now.
WHATSAPP_KINDS = ("receipt", "invoice", "bill")
WHATSAPP_TRIGGERS = ("auto", "manual")
# queued -> sent | failed | skipped. "sent" means MSG91 accepted it, not that it was read.
WHATSAPP_STATUSES = ("queued", "sent", "failed", "skipped")


def _uuid() -> str:
    return str(uuid.uuid4())


def _now() -> datetime:
    return datetime.now(timezone.utc)


class WhatsAppMessage(Base):
    __tablename__ = "whatsapp_messages"
    __table_args__ = (
        Index("ix_whatsapp_messages_order_kind", "order_id", "kind"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    organization_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False, index=True
    )
    order_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("sales_orders.id", ondelete="CASCADE"), nullable=False
    )
    # The payment a receipt is for, or the invoice an "invoice" message is for. A plain id,
    # not a foreign key: voiding deletes the payment row, and the history must survive that.
    payment_id: Mapped[str | None] = mapped_column(String(36), nullable=True, index=True)
    customer_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    kind: Mapped[str] = mapped_column(String(20), nullable=False)           # receipt | invoice
    trigger: Mapped[str] = mapped_column(String(20), nullable=False)        # auto | manual
    template: Mapped[str] = mapped_column(String(100), nullable=False)
    to_phone: Mapped[str | None] = mapped_column(String(20), nullable=True)  # E.164, +91XXXXXXXXXX
    status: Mapped[str] = mapped_column(String(20), default="queued", nullable=False)
    # A fixed, user-safe reason (never MSG91's raw text), e.g. "Customer has no valid mobile number".
    error: Mapped[str | None] = mapped_column(String(200), nullable=True)
    provider_request_id: Mapped[str | None] = mapped_column(String(100), nullable=True)
    document_url: Mapped[str | None] = mapped_column(String(500), nullable=True)  # /files/{id}
    document_name: Mapped[str | None] = mapped_column(String(150), nullable=True)
    requested_by: Mapped[str | None] = mapped_column(String(36), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_now, onupdate=_now, nullable=False
    )
    sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
