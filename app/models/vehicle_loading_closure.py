"""Closure requests for a vehicle loading session (run).

A run is never closed by the partner alone: the end-of-day return is a *submission*
(run status pending_approval) that an Admin or Accountant approves -- the run closes and
the returned quantities go back into warehouse stock -- or rejects -- the run is active
again and can be corrected and resubmitted. One row per run: a resubmission after a
reject reuses that row (back to pending with the new figures) and first copies the
rejected submission -- its items, note, reviewer and reason -- into `review_history`, so
a rejection stays on record. (Rows from before that change: a run may still have several.)

status: pending_approval | approved | rejected
"""
import uuid
from datetime import datetime, timezone

from sqlalchemy import JSON, DateTime, ForeignKey, Index, String
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base


def _uuid() -> str:
    return str(uuid.uuid4())


def _now() -> datetime:
    return datetime.now(timezone.utc)


CLOSURE_PENDING = "pending_approval"
CLOSURE_APPROVED = "approved"
CLOSURE_REJECTED = "rejected"
CLOSURE_STATUSES = (CLOSURE_PENDING, CLOSURE_APPROVED, CLOSURE_REJECTED)


class VehicleLoadingClosure(Base):
    __tablename__ = "vehicle_loading_closures"
    __table_args__ = (
        Index("ix_vehicle_loading_closures_org_status", "organization_id", "status"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    organization_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False, index=True
    )
    loading_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("vehicle_loadings.id", ondelete="CASCADE"), nullable=False, index=True
    )
    status: Mapped[str] = mapped_column(String(20), default=CLOSURE_PENDING, nullable=False)
    # [{loading_item_id, product_id, variant_id, product_name, loaded_qty, extra_qty,
    #   delivered_qty, returned_qty, auto_filled}] as submitted.
    items: Mapped[list] = mapped_column(JSON, default=list, nullable=False)
    note: Mapped[str | None] = mapped_column(String(500), nullable=True)

    submitted_by_id: Mapped[str | None] = mapped_column(
        String(36), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    submitted_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now, nullable=False)
    reviewed_by_id: Mapped[str | None] = mapped_column(
        String(36), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    reviewed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    review_note: Mapped[str | None] = mapped_column(String(500), nullable=True)
    rejection_reason: Mapped[str | None] = mapped_column(String(500), nullable=True)
    # Earlier rejected submissions of this run, oldest first: [{items, note, submitted_by_id,
    # submitted_at, reviewed_by_id, reviewed_at, rejection_reason}]. NULL / [] = none.
    review_history: Mapped[list | None] = mapped_column(JSON, nullable=True)

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_now, onupdate=_now, nullable=False
    )
