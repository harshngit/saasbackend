from datetime import datetime
from enum import Enum
from typing import Annotated

from pydantic import (
    AfterValidator,
    BaseModel,
    BeforeValidator,
    ConfigDict,
    EmailStr,
    Field,
    field_validator,
    model_validator,
)

from app.core.permissions import DEFAULT_DATA_SCOPE
from app.models.enums import UserRole
from app.schemas.role import DataScopeOut


class EmploymentType(str, Enum):
    """How the employee is engaged by the firm."""

    FULL_TIME = "full_time"
    PART_TIME = "part_time"
    CONTRACT = "contract"
    INTERN = "intern"
    TEMPORARY = "temporary"


class EmployeeStatus(str, Enum):
    """Where the employee is in their employment lifecycle (distinct from
    `is_active`, which controls whether they can log in)."""

    ACTIVE = "active"
    PROBATION = "probation"
    ON_LEAVE = "on_leave"
    NOTICE_PERIOD = "notice_period"
    RESIGNED = "resigned"
    TERMINATED = "terminated"
    RETIRED = "retired"


class AccountStatus(str, Enum):
    """The login account's state. Richer than the `is_active` boolean, which is
    what the login check reads — setting this keeps `is_active` in sync
    (only ACTIVE can log in)."""

    ACTIVE = "active"
    INACTIVE = "inactive"
    SUSPENDED = "suspended"
    LOCKED = "locked"


class EmployeeDocumentCollection(str, Enum):
    """The employee's many-file slots. Written through the `documents` section of
    PATCH /users/{id}; named here so one file can be dropped from a list with
    DELETE /users/{id}/documents/{collection}.

    `other_documents` is the profile's name for the slot whose column is called
    `uploaded_documents`; both spellings work in the path."""

    other_documents = "other_documents"
    uploaded_documents = "uploaded_documents"
    experience_certificates = "experience_certificates"
    educational_certificates = "educational_certificates"


# The column behind each collection.
COLLECTION_COLUMN = {
    EmployeeDocumentCollection.other_documents: "uploaded_documents",
    EmployeeDocumentCollection.uploaded_documents: "uploaded_documents",
    EmployeeDocumentCollection.experience_certificates: "experience_certificates",
    EmployeeDocumentCollection.educational_certificates: "educational_certificates",
}


def _normalize_choice(value: object) -> object:
    """Accept "Full Time" / "Full-time" / "FULL_TIME" for the snake_case enums."""
    if isinstance(value, str):
        return value.strip().lower().replace(" ", "_").replace("-", "_")
    return value


def _as_list(value: object) -> object:
    """JSON columns added to an already-populated DB come back null — read those as []."""
    return value or []


EmploymentTypeIn = Annotated[EmploymentType, BeforeValidator(_normalize_choice)]
EmployeeStatusIn = Annotated[EmployeeStatus, BeforeValidator(_normalize_choice)]
AccountStatusIn = Annotated[AccountStatus, BeforeValidator(_normalize_choice)]
StringList = Annotated[list[str], BeforeValidator(_as_list)]


def _normalize_login_email(value: object) -> object:
    """The login email is matched case-insensitively, so it is stored lowercased:
    the same rule self-registration, Google sign-in and forgot-password already use."""
    return value.strip().lower() if isinstance(value, str) else value


# Every field that writes or looks up `users.email` (the login identifier).
LoginEmail = Annotated[EmailStr, AfterValidator(_normalize_login_email)]


class RoleBrief(BaseModel):
    """The role as it appears nested inside an employee.

    `workspace` is what the Staff Detail page switches on to pick a layout — read
    that, not the role's name, since a firm can call its sales role anything.
    """

    model_config = ConfigDict(from_attributes=True)

    id: str
    name: str
    workspace: str | None = None
    data_scope: DataScopeOut = DEFAULT_DATA_SCOPE
    is_default: bool
    permissions: dict[str, dict[str, bool]]


class TeamBrief(BaseModel):
    """The Team as it appears nested inside a user — just enough for a
    frontend list/detail view; see GET /teams/{id} for the full roster."""

    model_config = ConfigDict(from_attributes=True)

    id: str
    name: str
    manager_id: str | None = None


class EmployeeDocument(BaseModel):
    """One file in an employee's multi-file document slots."""

    id: str
    name: str
    url: str
    content_type: str | None = None
    size: int | None = None
    uploaded_at: datetime | None = None

    @field_validator("url", mode="after")
    @classmethod
    def _normalize_url(cls, v: str) -> str:
        """Response-only: absolutize against PUBLIC_BASE_URL. The JSON list
        stored on the user row keeps holding the relative value."""
        from app.core.files import normalize_file_url
        return normalize_file_url(v)


DocumentList = Annotated[list[EmployeeDocument], BeforeValidator(_as_list)]


class UserOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    organization_id: str | None
    name: str
    email: EmailStr
    username: str | None
    phone: str | None
    phone_verified: bool = False       # signed in by an OTP texted to `phone`
    last_login: datetime | None = None
    last_login_at: datetime | None = Field(
        default=None, description="Last successful sign-in (UTC); null if never. Same value as last_login")

    @model_validator(mode="after")
    def _fill_last_login_at(self):  # noqa: ANN202
        if self.last_login_at is None:
            self.last_login_at = self.last_login
        return self
    system_role: str | None            # super_admin / admin / staff
    role_id: str | None
    role_detail: RoleBrief | None      # the staff member's role + permissions
    role: UserRole | None              # legacy fixed-role enum (kept for backward-compat)
    team_id: str | None = None
    team: TeamBrief | None = None      # the Team this user currently belongs to, if any
    google_id: str | None = None
    is_active: bool
    created_at: datetime

    # Employee profile. The choice fields are typed as plain strings on the way
    # out so rows written before these choices were validated still serialize.
    employee_id: str | None = None

    # 1. Basic information
    first_name: str | None = None
    last_name: str | None = None
    display_name: str | None = None
    gender: str | None = None
    date_of_birth: datetime | None = None
    marital_status: str | None = None
    blood_group: str | None = None
    nationality: str | None = None

    # 2. Contact information
    alternate_mobile_number: str | None = None
    personal_email: str | None = None
    emergency_contact_name: str | None = None
    emergency_contact_number: str | None = None
    emergency_contact_relationship: str | None = None

    # 3. Address information
    current_address: str | None = None
    permanent_address: str | None = None
    city: str | None = None
    state: str | None = None
    country: str | None = None
    pin_zip_code: str | None = None

    # 4. Employment information
    designation: str | None = None
    reporting_manager_id: str | None = None
    employment_type: str | None = None
    date_of_joining: datetime | None = None
    date_of_exit: datetime | None = None
    work_location: str | None = None
    shift: str | None = None
    employee_status: str | None = None

    # 6. Payroll information
    basic_salary: float | None = None
    bank_name: str | None = None
    account_number: str | None = None
    ifsc_swift_code: str | None = None
    account_holder_name: str | None = None
    upi_id: str | None = None

    # 7. Uploads
    profile_photo: str | None = None
    identity_proof_type: str | None = None
    identity_proof_file: str | None = None
    identify_proofs: str | None = None
    resume_cv: str | None = None
    offer_letter: str | None = None
    appointment_letter: str | None = None
    uploaded_documents: DocumentList = Field(default_factory=list)
    experience_certificates: DocumentList = Field(default_factory=list)
    educational_certificates: DocumentList = Field(default_factory=list)
    skills: StringList = Field(default_factory=list)

    # 8. System preferences
    language: str | None = None
    time_zone: str | None = None
    status: str | None = None

    @model_validator(mode="after")
    def _status_fallback(self) -> "UserOut":
        """Rows created before `status` existed report one derived from `is_active`,
        so clients never have to handle a null account status."""
        if self.status is None:
            self.status = (AccountStatus.ACTIVE if self.is_active else AccountStatus.INACTIVE).value
        return self

    @field_validator("profile_photo", mode="after")
    @classmethod
    def _normalize_profile_photo(cls, v: str | None) -> str | None:
        """Nothing validates this on write (PATCH /users/{id}'s basic_information.
        profile_photo accepts any string), so a bare file_id pasted here instead of
        the /files/{id} URL POST /files/upload returns must still resolve."""
        from app.core.files import normalize_file_url
        return normalize_file_url(v)


class AdminResetPassword(BaseModel):
    new_password: str = Field(min_length=8, max_length=128)


class AssignableStaffOut(BaseModel):
    """One row in the minimal assignee picker (GET /users/assignable).

    Deliberately narrow — no email, permissions, or profile data — since this
    is served to non-admin roles (e.g. Sales Officer) for a task-assignee
    dropdown, unlike the full GET /users (admin-only) listing.
    """

    model_config = ConfigDict(from_attributes=True)

    id: str
    name: str
    role: str
    designation: str | None = None
