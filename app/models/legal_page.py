import uuid
from datetime import datetime, timezone

from sqlalchemy import JSON, DateTime, ForeignKey, Index, Integer, String
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base


def _uuid() -> str:
    return str(uuid.uuid4())


def _now() -> datetime:
    return datetime.now(timezone.utc)


class LegalPage(Base):
    """One public Help & Legal page (Help & FAQ, Privacy Policy, ...), edited by the Super Admin.

    Platform-wide, not per firm. `slug` is one of app.services.legal_page_service.LEGAL_PAGE_SLUGS.
    `content` is plain text only: {"sections": [{"heading": str, "points": [str, ...]}]}.
    `version` goes up by one on every save; each save also writes a LegalPageVersion row.
    """

    __tablename__ = "legal_pages"
    __table_args__ = (Index("ix_legal_pages_slug", "slug", unique=True),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    slug: Mapped[str] = mapped_column(String(64), nullable=False)
    title: Mapped[str] = mapped_column(String(200), nullable=False)
    content: Mapped[dict] = mapped_column(JSON, nullable=False)
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    updated_by: Mapped[str | None] = mapped_column(
        String(36), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now, nullable=False)


class LegalPageVersion(Base):
    """Every saved state of a LegalPage (the page's history and audit trail). Never edited."""

    __tablename__ = "legal_page_versions"
    __table_args__ = (
        # Unique: two concurrent saves of the same page cannot both become version N.
        Index("ix_legal_page_versions_page_version", "page_id", "version", unique=True),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    page_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("legal_pages.id", ondelete="CASCADE"), nullable=False
    )
    version: Mapped[int] = mapped_column(Integer, nullable=False)
    title: Mapped[str] = mapped_column(String(200), nullable=False)
    content: Mapped[dict] = mapped_column(JSON, nullable=False)
    edited_by: Mapped[str | None] = mapped_column(
        String(36), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    edited_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now, nullable=False)
    note: Mapped[str | None] = mapped_column(String(500), nullable=True)
