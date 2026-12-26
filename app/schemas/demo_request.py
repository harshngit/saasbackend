"""Demo requests: the public "Book a Free Demo" form and the platform (Super Admin) API."""

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, EmailStr, Field, field_validator

from app.models.demo_request import (
    COMPANY_MAX,
    EMAIL_MAX,
    MESSAGE_MAX,
    NAME_MAX,
    NOTE_MAX,
    PHONE_MAX,
)

BusinessType = Literal[
    "Water Distribution",
    "Distributors & Wholesale",
    "Retail & Kirana",
    "Manufacturing",
    "Pharma & FMCG",
    "Logistics",
    "Service Businesses",
    "Multi-branch Groups",
    "Other",
]
DemoStatus = Literal["new", "contacted", "demo_scheduled", "in_progress", "resolved", "closed"]
DemoPriority = Literal["low", "medium", "high", "urgent"]


def _blank_to_none(value):  # noqa: ANN001, ANN202
    if isinstance(value, str):
        value = value.strip()
        return value or None
    return value


# ------------------------------------------------------------------ public


class DemoRequestCreate(BaseModel):
    """The landing page form. Unknown fields are ignored."""

    name: str = Field(min_length=1, max_length=NAME_MAX)
    phone: str = Field(min_length=1, max_length=PHONE_MAX, description="Indian mobile, with or without +91")
    email: EmailStr = Field(max_length=EMAIL_MAX)
    company_name: str | None = Field(default=None, max_length=COMPANY_MAX)
    business_type: BusinessType | None = Field(default=None, description="One of the 9 types, or empty")
    message: str | None = Field(default=None, max_length=MESSAGE_MAX, description="What would you like to see?")
    # Honeypot: a hidden field people never fill in. Filled -> 200 and nothing is saved.
    website: str | None = Field(default=None, max_length=500)

    @field_validator("name", "phone", "email", mode="before")
    @classmethod
    def _trim_required(cls, value):  # noqa: ANN001, ANN206
        return value.strip() if isinstance(value, str) else value

    @field_validator("company_name", "business_type", "message", "website", mode="before")
    @classmethod
    def _trim_optional(cls, value):  # noqa: ANN001, ANN206
        return _blank_to_none(value)


class DemoRequestAccepted(BaseModel):
    request_number: str | None = None
    message: str


# ------------------------------------------------------------------ platform


class DemoUserBrief(BaseModel):
    id: str
    name: str | None = None
    email: str | None = None


class DemoRequestListItem(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    request_number: str
    name: str
    phone: str
    email: str
    company_name: str | None = None
    business_type: str | None = None
    message: str | None = None
    status: str
    priority: str | None = None
    source: str
    assigned_to: DemoUserBrief | None = None
    assigned_at: datetime | None = None
    resolved_at: datetime | None = None
    closed_at: datetime | None = None
    created_at: datetime
    updated_at: datetime


class DemoRequestCommentOut(BaseModel):
    id: str
    body: str
    author: DemoUserBrief | None = None
    created_at: datetime


class DemoRequestEventOut(BaseModel):
    id: str
    event_type: str
    from_value: str | None = None
    to_value: str | None = None
    note: str | None = None
    actor: DemoUserBrief | None = None
    created_at: datetime


class DemoRequestOut(DemoRequestListItem):
    assigned_by: DemoUserBrief | None = None
    resolution_note: str | None = None
    resolved_by: DemoUserBrief | None = None
    ip_address: str | None = None
    user_agent: str | None = None
    comments: list[DemoRequestCommentOut] = Field(default_factory=list)
    history: list[DemoRequestEventOut] = Field(default_factory=list)


class DemoRequestPage(BaseModel):
    """PaginatedResponse fields, plus counts per status for the same filters (status excluded)."""

    items: list[DemoRequestListItem] = Field(default_factory=list)
    total: int = 0
    page: int = 1
    page_size: int = 20
    total_pages: int = 0
    status_counts: dict[str, int] = Field(default_factory=dict)


class DemoStatusUpdate(BaseModel):
    status: DemoStatus
    note: str | None = Field(default=None, max_length=NOTE_MAX,
                             description="Required (as the resolution note) for resolved")

    @field_validator("note", mode="before")
    @classmethod
    def _trim(cls, value):  # noqa: ANN001, ANN206
        return _blank_to_none(value)


class DemoAssign(BaseModel):
    assigned_to_user_id: str | None = Field(description="An active platform staff user; null unassigns")
    note: str | None = Field(default=None, max_length=NOTE_MAX)


class DemoPriorityUpdate(BaseModel):
    priority: DemoPriority | None


class DemoCommentCreate(BaseModel):
    body: str = Field(min_length=1, max_length=NOTE_MAX)

    @field_validator("body", mode="before")
    @classmethod
    def _trim(cls, value):  # noqa: ANN001, ANN206
        return value.strip() if isinstance(value, str) else value


class DemoStatsOut(BaseModel):
    total: int
    by_status: dict[str, int]
    by_business_type: dict[str, int]
    new_today: int
    unassigned: int
