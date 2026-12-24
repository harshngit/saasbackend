from datetime import datetime
from typing import Any

from pydantic import BaseModel, ConfigDict, Field


class LegalPageSummaryOut(BaseModel):
    """One entry of GET /public/legal-pages."""
    model_config = ConfigDict(from_attributes=True)

    slug: str
    title: str
    version: int
    updated_at: datetime


class LegalPagePublicOut(BaseModel):
    """GET /public/legal-pages/{slug}."""
    model_config = ConfigDict(from_attributes=True)

    slug: str
    title: str
    content: dict[str, Any]
    version: int
    updated_at: datetime


class LegalPageAdminOut(LegalPagePublicOut):
    """Super Admin view of a page: the public view plus who saved it last."""
    updated_by: str | None


class LegalPageVersionOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    version: int
    title: str
    content: dict[str, Any]
    edited_by: str | None
    edited_at: datetime
    note: str | None


class LegalPageSave(BaseModel):
    """PUT /superadmin/legal-pages/{slug}. `content` is checked in legal_page_service.clean_content
    (shape, plain text, limits) so the API and the seed script share one set of rules."""
    model_config = ConfigDict(extra="forbid")

    title: Any
    content: Any
    expected_version: int | None = Field(default=None, ge=0)
    note: str | None = None
