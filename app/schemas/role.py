from datetime import datetime
from typing import Annotated

from pydantic import BaseModel, BeforeValidator, ConfigDict, Field, field_validator
from app.core.text_rules import clean_name

from app.core.permissions import DATA_SCOPES, DEFAULT_DATA_SCOPE

# permissions shape: { "<module>": { "view": bool, "create": bool, ... }, ... }
PermissionMatrix = dict[str, dict[str, bool]]


def _normalize_scope(value: object) -> object:
    """Accept "All" / "OWN" for the two data scopes."""
    return value.strip().lower() if isinstance(value, str) else value


def _scope_or_default(value: object) -> object:
    """Roles written before this column existed hold NULL — read those as "all",
    the same widest-scope default a new role gets. Without this, one legacy row
    makes the whole roles list fail to serialize."""
    return DEFAULT_DATA_SCOPE if value is None else _normalize_scope(value)


# On the way in: a scope must be one of the two. On the way out: NULL from an old
# row reads as the default rather than failing.
DataScope = Annotated[
    str, BeforeValidator(_normalize_scope), Field(pattern=f"^({'|'.join(DATA_SCOPES)})$")
]
DataScopeOut = Annotated[str, BeforeValidator(_scope_or_default)]

_SCOPE_HELP = (
    "all = the role sees every record in the firm; "
    "own = list endpoints return only records assigned to or created by the "
    "logged-in user (customers, leads, quotations, sales orders, deliveries); "
    "team = records owned by the logged-in user plus records owned by anyone "
    "currently on the same Team (see app.core.scoping) -- applies to leads, "
    "customers, visits, follow-ups, quotations and sales orders; a user with "
    "no Team falls back to own-only"
)


_ADMIN_ACCESS_HELP = (
    "Admin Access: holders of this role can do everything an Admin can, except Plans / "
    "Billing and Roles (those need a real Admin; Roles can still be granted through the "
    "`roles` permission row). Only an Admin can turn it on or off. A Delivery Partner role "
    "with Admin Access can also approve vehicle closures and create / delete vehicles."
)


class RoleOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    organization_id: str
    name: str
    workspace: str | None = None
    description: str | None = None
    data_scope: DataScopeOut = Field(default=DEFAULT_DATA_SCOPE, description=_SCOPE_HELP)
    is_default: bool
    permissions: PermissionMatrix
    admin_access: bool = Field(default=False, description=_ADMIN_ACCESS_HELP)
    # How many staff currently hold this role — the Roles screen shows it, and it
    # is why a delete can be refused.
    assigned_users: int = 0
    created_at: datetime
    updated_at: datetime


class RoleCreate(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    workspace: str | None = Field(
        default=None, max_length=50,
        description="Which dashboard to open after login, e.g. sales / delivery / accounts",
    )
    description: str | None = Field(default=None, max_length=500)
    data_scope: DataScope = Field(default="all", description=_SCOPE_HELP)
    permissions: PermissionMatrix = Field(default_factory=dict)
    admin_access: bool = Field(default=False, description=_ADMIN_ACCESS_HELP)
    reference_role_id: str | None = Field(
        default=None,
        description=(
            "Optional: one of the firm's roles (GET /roles) to start from, e.g. the default "
            "Sales Officer / Delivery Partner / Accountant. When `permissions` is empty or "
            "omitted, that role's current permissions are copied; `workspace` and "
            "`data_scope` are copied too when not sent. Nothing links the two roles afterwards."
        ),
    )

    @field_validator("name")
    @classmethod
    def _clean_name(cls, v: str) -> str:
        return clean_name(v, "Role name")


class RoleUpdate(BaseModel):
    """Partial update — only the fields you send change. `permissions` is a full
    replace of the matrix, so send the whole thing as the Edit Role screen has it."""

    name: str | None = Field(default=None, min_length=1, max_length=100)
    workspace: str | None = Field(default=None, max_length=50)
    description: str | None = Field(default=None, max_length=500)
    data_scope: DataScope | None = Field(default=None, description=_SCOPE_HELP)
    permissions: PermissionMatrix | None = None
    admin_access: bool | None = Field(default=None, description=_ADMIN_ACCESS_HELP)

    @field_validator("name")
    @classmethod
    def _clean_name(cls, v: str | None) -> str | None:
        if v is None:
            raise ValueError("Role name cannot be blank")
        return clean_name(v, "Role name")


class RoleBriefOut(BaseModel):
    """The role as /auth/me reports it — what the frontend routes on."""

    model_config = ConfigDict(from_attributes=True)

    id: str
    name: str
    workspace: str | None = None
    data_scope: DataScopeOut = DEFAULT_DATA_SCOPE
    is_default: bool = False
    admin_access: bool = False
