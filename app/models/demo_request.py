"""Demo requests: the landing page's "Book a Free Demo" form, worked by platform staff.

Same shape as support tickets (app/models/support_ticket.py), but with no organization:
the visitor is not a user yet. Three tables (alembic c1d2e3f4a5b6):
  demo_requests          one per request, numbered DEMO-YYYY-NNNN (platform-wide counter)
  demo_request_comments  internal notes (Super Admin and the assigned staff member only)
  demo_request_events    status / assignment / priority history

Values are plain strings checked against the tuples below, like every other status column
in this codebase (no native PostgreSQL enums).
"""

import uuid
from datetime import datetime, timezone

from sqlalchemy import DateTime, ForeignKey, Index, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.database import Base

BUSINESS_TYPES = (
    "Water Distribution",
    "Distributors & Wholesale",
    "Retail & Kirana",
    "Manufacturing",
    "Pharma & FMCG",
    "Logistics",
    "Service Businesses",
    "Multi-branch Groups",
    "Other",
)
DEMO_STATUSES = ("new", "contacted", "demo_scheduled", "in_progress", "resolved", "closed")
DEMO_PRIORITIES = ("low", "medium", "high", "urgent")  # the ticket priorities
EVENT_TYPES = ("created", "status_changed", "assigned", "priority_changed")

NAME_MAX = 150
PHONE_MAX = 20
EMAIL_MAX = 254
COMPANY_MAX = 200
MESSAGE_MAX = 2000
NOTE_MAX = 5000
USER_AGENT_MAX = 500


def _uuid() -> str:
    return str(uuid.uuid4())


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _user_fk() -> ForeignKey:
    # SET NULL keeps the request and its history if a platform user is deleted.
    return ForeignKey("users.id", ondelete="SET NULL")


class DemoRequest(Base):
    __tablename__ = "demo_requests"
    __table_args__ = (
        UniqueConstraint("request_number", name="uq_demo_requests_request_number"),
        Index("ix_demo_requests_status", "status"),
        Index("ix_demo_requests_created_at", "created_at"),
        Index("ix_demo_requests_assigned_to", "assigned_to_user_id"),
        Index("ix_demo_requests_email", "email"),
        Index("ix_demo_requests_business_type", "business_type"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    request_number: Mapped[str] = mapped_column(String(30), nullable=False)
    name: Mapped[str] = mapped_column(String(NAME_MAX), nullable=False)
    phone: Mapped[str] = mapped_column(String(PHONE_MAX), nullable=False)  # +91XXXXXXXXXX
    email: Mapped[str] = mapped_column(String(EMAIL_MAX), nullable=False)  # lower-case
    company_name: Mapped[str | None] = mapped_column(String(COMPANY_MAX), nullable=True)
    business_type: Mapped[str | None] = mapped_column(String(50), nullable=True)
    message: Mapped[str | None] = mapped_column(Text, nullable=True)
    status: Mapped[str] = mapped_column(String(30), default="new", nullable=False)
    priority: Mapped[str | None] = mapped_column(String(20), nullable=True)
    source: Mapped[str] = mapped_column(String(50), default="landing_page", nullable=False)
    assigned_to_user_id: Mapped[str | None] = mapped_column(String(36), _user_fk(), nullable=True)
    assigned_by: Mapped[str | None] = mapped_column(String(36), _user_fk(), nullable=True)
    assigned_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    resolution_note: Mapped[str | None] = mapped_column(Text, nullable=True)
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    resolved_by: Mapped[str | None] = mapped_column(String(36), _user_fk(), nullable=True)
    closed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    ip_address: Mapped[str | None] = mapped_column(String(64), nullable=True)
    user_agent: Mapped[str | None] = mapped_column(String(USER_AGENT_MAX), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_now, onupdate=_now, nullable=False
    )

    assigned_to = relationship("User", foreign_keys=[assigned_to_user_id])
    comments: Mapped[list["DemoRequestComment"]] = relationship(
        back_populates="demo_request", cascade="all, delete-orphan", order_by="DemoRequestComment.created_at"
    )
    events: Mapped[list["DemoRequestEvent"]] = relationship(
        back_populates="demo_request", cascade="all, delete-orphan", order_by="DemoRequestEvent.created_at"
    )


class DemoRequestComment(Base):
    """An internal note. Never shown to the visitor (there is no visitor side)."""

    __tablename__ = "demo_request_comments"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    demo_request_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("demo_requests.id", ondelete="CASCADE"), nullable=False, index=True
    )
    author_user_id: Mapped[str | None] = mapped_column(String(36), _user_fk(), nullable=True)
    body: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now, nullable=False)

    demo_request: Mapped[DemoRequest] = relationship(back_populates="comments")
    author = relationship("User", foreign_keys=[author_user_id])


class DemoRequestEvent(Base):
    """One history entry: created, status_changed, assigned (also re-assign / unassign),
    priority_changed. from_value / to_value hold the status, user id or priority."""

    __tablename__ = "demo_request_events"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    demo_request_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("demo_requests.id", ondelete="CASCADE"), nullable=False, index=True
    )
    event_type: Mapped[str] = mapped_column(String(30), nullable=False)
    from_value: Mapped[str | None] = mapped_column(String(100), nullable=True)
    to_value: Mapped[str | None] = mapped_column(String(100), nullable=True)
    note: Mapped[str | None] = mapped_column(Text, nullable=True)
    actor_user_id: Mapped[str | None] = mapped_column(String(36), _user_fk(), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now, nullable=False)

    demo_request: Mapped[DemoRequest] = relationship(back_populates="events")
    actor = relationship("User", foreign_keys=[actor_user_id])
