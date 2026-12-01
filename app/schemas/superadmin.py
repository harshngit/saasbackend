from datetime import datetime

from pydantic import BaseModel, EmailStr, Field

from app.schemas.user import LoginEmail


class SuperAdminCreate(BaseModel):
    """Create another platform Super Admin — a global account, no organization."""

    name: str = Field(min_length=1, max_length=150)
    email: LoginEmail
    password: str = Field(min_length=8, max_length=128)
    phone: str | None = None


class SuperAdminUpdate(BaseModel):
    """Partial update — only the fields sent are changed."""

    name: str | None = None
    email: LoginEmail | None = None
    phone: str | None = None
    password: str | None = Field(default=None, min_length=8, max_length=128)
    is_active: bool | None = None


class EmailTestRequest(BaseModel):
    to: EmailStr


class EmailTestResult(BaseModel):
    """`sent` false carries the delivery error (safe: no secrets) instead of failing the call."""

    sent: bool
    mode: str
    duration_ms: int | None = None
    error: str | None = None


class ManualUpgradeRequestOut(BaseModel):
    """A tenant's own upgrade request (POST /organizations/upgrade-request), read from
    the organization row -- one per organization, not the platform-staff request table."""

    organization_id: str
    organization: "OrganizationBriefOut"
    organization_status: str
    current_plan: "PlanBriefOut | None" = None
    requested_plan: "PlanBriefOut | None" = Field(
        default=None, description="Set only while the request is pending"
    )
    billing_cycle: str | None = None
    upgrade_status: str | None = Field(default=None, description="pending | approved | rejected | none")
    requested_at: datetime | None = Field(default=None, description="When the tenant sent (or changed) the request")
    reject_reason: str | None = None
    trial_ends_at: datetime | None = None
    plan_expires_at: datetime | None = None


class OrganizationBriefOut(BaseModel):
    id: str
    name: str
    company_code: str | None = None
    email: str | None = None


class PlanBriefOut(BaseModel):
    id: str
    name: str
    price_monthly: float | None = None
    price_yearly: float | None = None


ManualUpgradeRequestOut.model_rebuild()
