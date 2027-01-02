from datetime import date, datetime

from pydantic import BaseModel, ConfigDict, Field, field_validator

VEHICLE_STATUSES = {"active", "inactive", "maintenance"}
VEHICLE_YEAR_MIN = 1950


def _year_max() -> int:
    return date.today().year + 1


def _clean_text(v: str | None) -> str | None:
    """Trimmed; blank -> None (so "" clears a field on update)."""
    if v is None:
        return None
    v = v.strip()
    return v or None


def _check_year(v: int | None) -> int | None:
    if v is not None and not (VEHICLE_YEAR_MIN <= v <= _year_max()):
        raise ValueError(f"year must be between {VEHICLE_YEAR_MIN} and {_year_max()}")
    return v


class DeliveryPartnerBrief(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    name: str
    email: str | None = None
    phone: str | None = None
    profile_photo: str | None = None
    designation: str | None = None

    @field_validator("profile_photo", mode="after")
    @classmethod
    def _normalize_profile_photo(cls, v: str | None) -> str | None:
        from app.core.files import normalize_file_url
        return normalize_file_url(v)


class VehicleOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    organization_id: str
    vehicle_number: str
    vehicle_type: str | None = None
    capacity_kg: float | None = None
    make: str | None = None
    model: str | None = None
    year: int | None = None
    notes: str | None = None
    default_driver_id: str | None = None
    assigned_delivery_partner: DeliveryPartnerBrief | None = None
    status: str = "active"
    is_active: bool = True
    created_at: datetime
    updated_at: datetime


class VehicleCreate(BaseModel):
    vehicle_number: str = Field(min_length=1, max_length=30, examples=["DL 8S AB 2481"])
    vehicle_type: str | None = Field(default=None, max_length=50, examples=["Tempo", "Truck"])
    capacity_kg: float | None = Field(default=None, ge=0)
    make: str | None = Field(default=None, max_length=100, examples=["Tata"])
    model: str | None = Field(default=None, max_length=100, examples=["Ace Gold"])
    year: int | None = Field(default=None, description=f"Model year, {VEHICLE_YEAR_MIN} to next year", examples=[2022])
    notes: str | None = Field(default=None, max_length=1000)
    default_driver_id: str | None = Field(
        default=None, description="An employee in the firm. A delivery can still name anybody."
    )
    status: str | None = Field(default="active", description="active | inactive | maintenance")
    is_active: bool = True

    _text = field_validator("make", "model", "notes")(_clean_text)
    _year = field_validator("year")(_check_year)

    @field_validator("status")
    @classmethod
    def _validate_status(cls, v: str | None) -> str | None:
        if v is not None and v not in VEHICLE_STATUSES:
            raise ValueError(f"status must be one of {sorted(VEHICLE_STATUSES)}")
        return v


class VehicleUpdate(BaseModel):
    """Partial update — only the fields you send change."""

    vehicle_number: str | None = Field(default=None, min_length=1, max_length=30)
    vehicle_type: str | None = Field(default=None, max_length=50)
    capacity_kg: float | None = Field(default=None, ge=0)
    make: str | None = Field(default=None, max_length=100)
    model: str | None = Field(default=None, max_length=100)
    year: int | None = Field(default=None, description=f"Model year, {VEHICLE_YEAR_MIN} to next year; null clears it")
    notes: str | None = Field(default=None, max_length=1000)
    default_driver_id: str | None = None
    status: str | None = Field(default=None, description="active | inactive | maintenance")
    is_active: bool | None = None

    _text = field_validator("make", "model", "notes")(_clean_text)
    _year = field_validator("year")(_check_year)

    @field_validator("status")
    @classmethod
    def _validate_status(cls, v: str | None) -> str | None:
        if v is not None and v not in VEHICLE_STATUSES:
            raise ValueError(f"status must be one of {sorted(VEHICLE_STATUSES)}")
        return v


class VehicleAssignmentHistoryOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    vehicle_id: str
    delivery_partner_id: str | None = None
    assigned_delivery_partner: DeliveryPartnerBrief | None = None
    assigned_by_id: str | None = None
    assigned_at: datetime
    unassigned_at: datetime | None = None
    notes: str | None = None


class VehicleActivityOut(BaseModel):
    type: str
    timestamp: datetime
    description: str
    reference_type: str | None = None
    reference_id: str | None = None


from app.schemas.bulk import BulkDelete, BulkDeleteResult  # noqa: E402

__all__ = [
    "DeliveryPartnerBrief",
    "VehicleOut",
    "VehicleCreate",
    "VehicleUpdate",
    "VehicleAssignmentHistoryOut",
    "VehicleActivityOut",
    "BulkDelete",
    "BulkDeleteResult",
]

