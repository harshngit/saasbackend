import math
import uuid
from datetime import datetime, timezone

from sqlalchemy import DateTime, Enum, Float, ForeignKey, JSON, String, Text
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.database import Base
from app.models.enums import OrganizationStatus


def _uuid() -> str:
    return str(uuid.uuid4())


def _now() -> datetime:
    return datetime.now(timezone.utc)


class Organization(Base):
    """A firm/shop/business — the tenant boundary. All firm data is scoped to it."""

    __tablename__ = "organizations"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    name: Mapped[str] = mapped_column(String(200), nullable=False)
    # Human-facing firm code (CMP-10001, CMP-10002, …), issued once and never reused.
    # Assigned lazily by org_service.ensure_company_code — nullable so the live DB
    # auto-migrates and pre-existing firms get theirs on first read.
    company_code: Mapped[str | None] = mapped_column(String(20), nullable=True, index=True)

    # Business profile.
    business_type: Mapped[str | None] = mapped_column(String(100), nullable=True)
    gst_number: Mapped[str | None] = mapped_column(String(20), nullable=True)
    pan_number: Mapped[str | None] = mapped_column(String(20), nullable=True)
    phone: Mapped[str | None] = mapped_column(String(20), nullable=True)
    email: Mapped[str | None] = mapped_column(String(255), nullable=True)
    address: Mapped[str | None] = mapped_column(String(500), nullable=True)
    financial_year: Mapped[str | None] = mapped_column(String(20), nullable=True)
    # logo/signature can hold a data: URL (base64) or an external URL — use Text (no length cap).
    logo_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    signature_url: Mapped[str | None] = mapped_column(Text, nullable=True)  # used on invoices

    # Basic Info (Ext)
    legal_name: Mapped[str | None] = mapped_column(String(200), nullable=True)
    industry: Mapped[str | None] = mapped_column(String(100), nullable=True)
    date_of_incorporation: Mapped[str | None] = mapped_column(String(50), nullable=True)
    cin_number: Mapped[str | None] = mapped_column(String(50), nullable=True)
    gstin_pan: Mapped[str | None] = mapped_column(String(50), nullable=True)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)

    # Contact Info (Ext)
    primary_mobile: Mapped[str | None] = mapped_column(String(20), nullable=True)
    alternate_mobile: Mapped[str | None] = mapped_column(String(20), nullable=True)
    landline: Mapped[str | None] = mapped_column(String(20), nullable=True)
    website: Mapped[str | None] = mapped_column(String(200), nullable=True)
    customer_support_number: Mapped[str | None] = mapped_column(String(20), nullable=True)

    # Address Info (Ext)
    registered_address: Mapped[str | None] = mapped_column(Text, nullable=True)
    branch_address: Mapped[str | None] = mapped_column(Text, nullable=True)
    city: Mapped[str | None] = mapped_column(String(100), nullable=True)
    state: Mapped[str | None] = mapped_column(String(100), nullable=True)
    country: Mapped[str | None] = mapped_column(String(100), nullable=True)
    pin_code: Mapped[str | None] = mapped_column(String(20), nullable=True)
    # Map pin for the registered office (branches carry their own in branch_addresses).
    maps_latitude: Mapped[float | None] = mapped_column(Float, nullable=True)
    maps_longitude: Mapped[float | None] = mapped_column(Float, nullable=True)

    # Branding (Ext)
    stamp_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    letterhead_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    banner_url: Mapped[str | None] = mapped_column(Text, nullable=True)

    # Digital Payments (Ext)
    payment_qr_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    upi_id: Mapped[str | None] = mapped_column(String(100), nullable=True)
    bank_account_details: Mapped[str | None] = mapped_column(Text, nullable=True)
    bank_account_holder: Mapped[str | None] = mapped_column(String(200), nullable=True)
    bank_ifsc: Mapped[str | None] = mapped_column(String(20), nullable=True)
    bank_name: Mapped[str | None] = mapped_column(String(200), nullable=True)

    # Social Presence (Ext)
    facebook_url: Mapped[str | None] = mapped_column(String(200), nullable=True)
    instagram_url: Mapped[str | None] = mapped_column(String(200), nullable=True)
    linkedin_url: Mapped[str | None] = mapped_column(String(200), nullable=True)
    twitter_url: Mapped[str | None] = mapped_column(String(200), nullable=True)
    youtube_url: Mapped[str | None] = mapped_column(String(200), nullable=True)
    whatsapp_number: Mapped[str | None] = mapped_column(String(20), nullable=True)

    # Business Settings (Ext)
    currency: Mapped[str | None] = mapped_column(String(10), nullable=True)
    timezone: Mapped[str | None] = mapped_column(String(50), nullable=True)
    language: Mapped[str | None] = mapped_column(String(50), nullable=True)
    tax_configuration: Mapped[str | None] = mapped_column(Text, nullable=True)
    invoice_settings: Mapped[str | None] = mapped_column(Text, nullable=True)
    # Prefix for the auto-generated employee codes (EMP-0001, ACME-0001, …).
    employee_id_prefix: Mapped[str | None] = mapped_column(String(20), nullable=True)
    # Per-series overrides for the auto-number prefixes, e.g. {"QT": "EST", "INV": "BILL"}.
    # Anything absent falls back to the series' built-in prefix.
    number_prefixes: Mapped[dict | None] = mapped_column(JSON, default=dict, nullable=True)
    # Repeatable Branch / Office Addresses. `branch_address` above keeps the first
    # one as plain text so clients reading the old single field still work.
    branch_addresses: Mapped[list | None] = mapped_column(JSON, default=list, nullable=True)

    # Documents (Ext)
    doc_gst_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    doc_pan_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    doc_coi_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    doc_trade_license_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    doc_msme_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    doc_fssai_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    # First "other" document, kept so clients written against the single-file field
    # keep working; the full set lives in doc_other_files below.
    doc_other_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    # "Other Business Documents" is the one multi-upload slot on the Company Master:
    # a list of {id, name, url, content_type, size, uploaded_at}.
    doc_other_files: Mapped[list | None] = mapped_column(JSON, default=list, nullable=True)

    # Authorized Person (Ext)
    auth_person_name: Mapped[str | None] = mapped_column(String(200), nullable=True)
    auth_person_designation: Mapped[str | None] = mapped_column(String(100), nullable=True)
    auth_person_mobile: Mapped[str | None] = mapped_column(String(20), nullable=True)
    auth_person_email: Mapped[str | None] = mapped_column(String(255), nullable=True)
    auth_person_photo_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    auth_person_signature_url: Mapped[str | None] = mapped_column(Text, nullable=True)

    # Additional Info (Ext)
    employee_count: Mapped[int | None] = mapped_column(nullable=True)
    business_hours: Mapped[str | None] = mapped_column(String(100), nullable=True)
    mission_vision: Mapped[str | None] = mapped_column(Text, nullable=True)
    notes: Mapped[str | None] = mapped_column(Text, nullable=True)
    # Company Master "Status" (active / inactive) — whether the firm is operating.
    # Admin-editable, and deliberately NOT the `status` column further down, which is
    # the SaaS subscription lifecycle that only a Super Admin moves.
    company_status: Mapped[str | None] = mapped_column(String(20), nullable=True)

    # Specified Columns (Backward-Compat / Sheet Specific)
    pin_zip_code: Mapped[str | None] = mapped_column(String(10), nullable=True)
    company_logo: Mapped[str | None] = mapped_column(Text, nullable=True)
    authorized_signature: Mapped[str | None] = mapped_column(Text, nullable=True)
    google_pay_phonepe_paytm_qr_code: Mapped[str | None] = mapped_column(Text, nullable=True)
    time_zone: Mapped[str | None] = mapped_column(String(50), nullable=True)
    owner_director_name: Mapped[str | None] = mapped_column(String(200), nullable=True)
    designation: Mapped[str | None] = mapped_column(String(100), nullable=True)
    mobile_number: Mapped[str | None] = mapped_column(String(20), nullable=True)

    status: Mapped[OrganizationStatus] = mapped_column(
        Enum(OrganizationStatus), default=OrganizationStatus.TRIAL, nullable=False
    )

    # --- Subscription & trial lifecycle (all nullable so they auto-migrate on the live DB) ---
    plan_id: Mapped[str | None] = mapped_column(
        String(36), ForeignKey("plans.id"), nullable=True, index=True
    )
    requested_plan_id: Mapped[str | None] = mapped_column(
        String(36), ForeignKey("plans.id"), nullable=True
    )
    # "monthly" / "yearly" (BillingCycle value); which cycle the org is/wants to be billed on.
    billing_cycle: Mapped[str | None] = mapped_column(String(10), nullable=True)

    trial_ends_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # When the current *paid* plan period ends (Razorpay Phase 1). None for an
    # org that has never had a paid plan activated online. Distinct from
    # trial_ends_at — a paid org's trial is already over; see
    # app.services.org_service.apply_trial_expiry for how this is enforced
    # (the same lazy-expiry function handles both cases).
    plan_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    upgrade_requested_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # UpgradeStatus value ("none"/"pending"/"approved"/"rejected").
    upgrade_status: Mapped[str | None] = mapped_column(String(20), nullable=True)
    upgrade_reject_reason: Mapped[str | None] = mapped_column(String(500), nullable=True)

    field_settings: Mapped[dict | None] = mapped_column(JSON, default=dict, nullable=True)
    # Invoice template, branding and which fields to print — served by
    # GET/PATCH /invoice-settings. Deliberately NOT called `invoice_settings`: that
    # name is already taken above by the Company Master's numbering/config panel,
    # and reusing it would silently shadow that column. Read through
    # app.core.workflow.invoice_settings() for the defaults.
    invoice_template_settings: Mapped[dict | None] = mapped_column(JSON, default=dict, nullable=True)

    # Company Branding > Receipt Banner: the image printed across the top of the customer
    # payment receipt PDF. Kept inside invoice_template_settings (document branding JSON), so
    # it needs no new column; exposed as a plain field on the company settings API.
    @property
    def receipt_banner_url(self) -> str | None:
        return (self.invoice_template_settings or {}).get("receipt_banner_url") or None

    @receipt_banner_url.setter
    def receipt_banner_url(self, value: str | None) -> None:
        settings = dict(self.invoice_template_settings or {})
        if value:
            settings["receipt_banner_url"] = value
        else:
            settings.pop("receipt_banner_url", None)
        self.invoice_template_settings = settings  # reassign: a JSON column must see a new value

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now, nullable=False)

    users: Mapped[list["User"]] = relationship(  # noqa: F821
        back_populates="organization", cascade="all, delete-orphan"
    )
    plan: Mapped["Plan | None"] = relationship(  # noqa: F821
        foreign_keys=[plan_id], lazy="joined"
    )
    requested_plan: Mapped["Plan | None"] = relationship(  # noqa: F821
        foreign_keys=[requested_plan_id], lazy="joined"
    )
    # One row per org at most (organization_themes.organization_id is UNIQUE).
    # May be None — a row is only created on the first PATCH/upload, not at
    # organization creation; see app.services.theme_service.effective_theme
    # for how GET still returns full defaults before that happens.
    theme: Mapped["OrganizationTheme | None"] = relationship(  # noqa: F821
        back_populates="organization", uselist=False, cascade="all, delete-orphan"
    )
    payment_gateway: Mapped["OrgPaymentGateway | None"] = relationship(  # noqa: F821
        back_populates="organization", uselist=False, cascade="all, delete-orphan"
    )
    feature_overrides: Mapped[list["OrganizationFeatureOverride"]] = relationship(  # noqa: F821
        "OrganizationFeatureOverride", back_populates="organization", cascade="all, delete-orphan"
    )
    limit_overrides: Mapped[list["OrganizationLimitOverride"]] = relationship(  # noqa: F821
        "OrganizationLimitOverride", back_populates="organization", cascade="all, delete-orphan"
    )

    @property
    def subscription_status(self) -> str:
        """`status` as a plain string, exposed read-only on the company profile so the
        Company Master's own `company_status` toggle can't be confused with it."""
        return self.status.value if isinstance(self.status, OrganizationStatus) else self.status

    @property
    def trial_days_left(self) -> int | None:
        """Whole days remaining in the trial (0 if past), or None if no trial set.

        0 whenever the firm is not on trial (active / paid, locked, suspended,
        inactive): an old `trial_ends_at` stays stored as history, but must not read as
        an active trial. Response-only; nothing is rewritten."""
        if self.trial_ends_at is None:
            return None
        status_value = self.status.value if isinstance(self.status, OrganizationStatus) else self.status
        if status_value != OrganizationStatus.TRIAL.value:
            return 0
        end = self.trial_ends_at
        if end.tzinfo is None:
            end = end.replace(tzinfo=timezone.utc)
        seconds = (end - datetime.now(timezone.utc)).total_seconds()
        return max(0, math.ceil(seconds / 86400))

    @property
    def days_left(self) -> int | None:
        """Whole days remaining on the current paid plan period (0 if past),
        or None if plan_expires_at was never set (no paid plan activated
        online yet). Same rounding rule as trial_days_left."""
        if self.plan_expires_at is None:
            return None
        end = self.plan_expires_at
        if end.tzinfo is None:
            end = end.replace(tzinfo=timezone.utc)
        seconds = (end - datetime.now(timezone.utc)).total_seconds()
        return max(0, math.ceil(seconds / 86400))
