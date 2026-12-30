from collections.abc import Callable

import jwt
from fastapi import Depends, HTTPException, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy.orm import Session, joinedload

from app.core.database import get_db
from app.core.security import ACCESS_TOKEN, decode_token
from app.models import LOCKED_STATUSES, OrganizationStatus, Role, SystemRole, User, UserRole
from app.services import org_service

bearer_scheme = HTTPBearer(auto_error=True)

_CREDENTIALS_ERROR = HTTPException(
    status_code=status.HTTP_401_UNAUTHORIZED,
    detail="Could not validate credentials",
    headers={"WWW-Authenticate": "Bearer"},
)


def get_current_user(
    credentials: HTTPAuthorizationCredentials = Depends(bearer_scheme),
    db: Session = Depends(get_db),
) -> User:
    """Resolve the authenticated user from a Bearer access token."""
    try:
        payload = decode_token(credentials.credentials)
    except jwt.PyJWTError:
        raise _CREDENTIALS_ERROR

    if payload.get("type") != ACCESS_TOKEN:
        raise _CREDENTIALS_ERROR

    user_id = payload.get("sub")
    if not user_id:
        raise _CREDENTIALS_ERROR

    # The organization comes in the same query: plan gates, the trial lock and most
    # handlers read it, and a separate lookup is one more database round trip.
    user = db.get(User, user_id, options=[joinedload(User.organization)])
    if user is None or not user.is_active:
        raise _CREDENTIALS_ERROR
    return user


def require_unlocked_org(
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> User:
    """Gate for data-mutation endpoints: block if the org's trial has expired /
    it's locked or suspended. Super Admin (no org) is always allowed. Also lazily
    flips an expired trial to locked."""
    ensure_org_unlocked(db, user)
    return user


def ensure_org_unlocked(db: Session, user: User) -> None:
    """The check behind require_unlocked_org, for routes that decide per request
    whether it applies (e.g. POST /files/upload, open to locked firms for support
    attachments only)."""
    if user.effective_system_role == SystemRole.SUPER_ADMIN.value:
        return
    org = org_service.apply_trial_expiry(db, user.organization)
    if org is not None and org.status in LOCKED_STATUSES:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=org_blocked_message(org.status))


# What a blocked organization is told. Kept as plain strings (the shape clients already
# read); only the wording differs, so a suspended or deactivated firm is not told to
# upgrade a plan that would not unblock it.
ORG_LOCKED_MESSAGE = "Your trial has expired. Please upgrade your plan to continue."
ORG_SUSPENDED_MESSAGE = "Your organization is suspended. Please contact support."
ORG_INACTIVE_MESSAGE = "Your organization is inactive. Please contact support."


def org_blocked_message(org_status) -> str:  # noqa: ANN001 -- enum member or raw string
    value = getattr(org_status, "value", org_status)
    if value == OrganizationStatus.SUSPENDED.value:
        return ORG_SUSPENDED_MESSAGE
    if value == OrganizationStatus.INACTIVE.value:
        return ORG_INACTIVE_MESSAGE
    return ORG_LOCKED_MESSAGE


def require_system_role(*roles: SystemRole, admin_access: bool = True) -> Callable[[User], User]:
    """Restrict an endpoint to the given system roles (super_admin / admin / staff).

    A staff user whose role has Admin Access passes an Admin guard too, unless the
    guard is built with admin_access=False (Plans / Billing and Roles)."""

    allowed = {r.value for r in roles}

    def _guard(user: User = Depends(get_current_user)) -> User:
        if user.effective_system_role not in allowed and not (
            admin_access and SystemRole.ADMIN.value in allowed and _admin_access(user)
        ):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="You do not have permission to perform this action",
            )
        return user

    return _guard


def require_roles(*roles: UserRole) -> Callable[[User], User]:
    """Legacy guard (checks the old role enum). Prefer require_system_role."""

    allowed = set(roles)

    def _guard(user: User = Depends(get_current_user)) -> User:
        if user.role not in allowed:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="You do not have permission to perform this action",
            )
        return user

    return _guard


def _admin_access(user: User) -> bool:
    from app.services import role_service
    return role_service.has_admin_access(user)


def has_permission(db: Session, user: User, module: str, action: str) -> bool:
    """True when the user's role matrix grants module.action (admin/super_admin always;
    a role with Admin Access too, for every module but Roles). Split-out per-screen
    modules fall back to their old module while the role has no row for them."""
    from app.core.permissions import ADMIN_ACCESS_EXCLUDED_MODULES, grants

    if user.effective_system_role in (SystemRole.ADMIN.value, SystemRole.SUPER_ADMIN.value):
        return True
    role = db.get(Role, user.role_id) if user.role_id else None
    if role is not None and role.admin_access and module not in ADMIN_ACCESS_EXCLUDED_MODULES:
        return True
    perms = (role.permissions if role else {}) or {}
    return grants(perms, module, action)


def user_has_any_permission(db: Session, user: User, pairs: tuple[tuple[str, str], ...]) -> bool:
    """True when the user's role grants any (module, action) in `pairs` (admins always). A
    legacy account without a role is judged by its legacy role's default matrix."""
    if any(has_permission(db, user, module, action) for module, action in pairs):
        return True
    if not user.role_id:
        from app.core.permissions import default_role_matrices
        from app.models.enums import STAFF_ROLE_NAME, UserRole
        try:
            legacy = UserRole(user.role) if user.role else None
        except ValueError:
            legacy = None
        from app.core.permissions import grants
        matrix = default_role_matrices().get(STAFF_ROLE_NAME.get(legacy, ""), {})
        return any(grants(matrix, module, action) for module, action in pairs)
    return False


def require_any_permission(*pairs: tuple[str, str]) -> Callable[[User], User]:
    """Gate a read-only helper endpoint by any one of several module.action rights."""

    def _guard(user: User = Depends(get_current_user), db: Session = Depends(get_db)) -> User:
        if not user_has_any_permission(db, user, pairs):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="You do not have permission to perform this action",
            )
        return user

    return _guard


# Screens that filter by category / brand / user (GST Summary, Financial Reports, invoices).
FILTER_OPTION_READERS = (("products", "view"), ("reports", "view"), ("gst", "view"), ("invoices", "view"),
                         ("brands", "view"), ("categories", "view"))

# Product picker for report / invoice filters.
PRODUCT_OPTION_READERS = (("products", "view"), ("reports", "view"), ("invoices", "view"))


def require_permission(module: str, action: str) -> Callable[[User], User]:
    """Gate a module action by the staff user's role permission matrix.

    admin/super_admin bypass (full access in their scope); staff are checked against
    their role's permissions. This is the reusable check every future business
    module (products, orders, invoices, …) will apply.
    """

    def _guard(user: User = Depends(get_current_user), db: Session = Depends(get_db)) -> User:
        if not has_permission(db, user, module, action):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"You don't have permission to {action} {module}",
            )
        return user

    return _guard


def require_entitlement(entitlement_key: str) -> Callable[[User], User]:
    """Gate an endpoint by organization plan entitlement / organization override.

    Super Admin (platform-level) is allowed.
    For tenant users, verifies that their organization has the specified entitlement.
    """
    from app.services import entitlement_service

    def _guard(user: User = Depends(get_current_user), db: Session = Depends(get_db)) -> User:
        if user.effective_system_role == SystemRole.SUPER_ADMIN.value:
            return user
        if not user.organization:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="User does not belong to an organization",
            )
        entitlement_service.check_entitlement(db, user.organization, entitlement_key)
        return user

    return _guard

