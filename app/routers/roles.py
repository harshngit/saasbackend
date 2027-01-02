from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import func
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.core.deps import require_entitlement, require_permission, require_unlocked_org
from app.core.permissions import catalog, normalize_permissions
from app.models import Role, SystemRole, User
from app.schemas.role import RoleCreate, RoleOut, RoleUpdate
from app.schemas.bulk import BulkDelete, BulkDeleteResult
from app.services import org_service, role_service

router = APIRouter(
    prefix="/roles",
    tags=["roles"],
    dependencies=[Depends(require_entitlement("employee.roles_permissions"))],
)

# Roles screen: an Admin, or a role with the Roles permission (client points 1229). A role
# with Admin Access does NOT get Roles from it (app.core.permissions.ADMIN_ACCESS_EXCLUDED_MODULES).
_ADMIN = require_permission("roles", "view")
_CREATE = require_permission("roles", "create")
_EDIT = require_permission("roles", "edit")
_DELETE = require_permission("roles", "delete")


def _guard_sensitive(admin: User, role: Role | None, sets_admin_access: bool) -> None:
    """Only a real Admin turns Admin Access on or off, or edits a role that has it or the
    role they hold themselves -- so a Roles permission cannot be used to raise oneself."""
    if role_service.is_admin(admin):
        return
    if sets_admin_access or (role is not None and (role.admin_access or role.id == admin.role_id)):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN,
                            detail="Only an Admin can change Admin Access or edit this role")


def _get_owned_role(db: Session, role_id: str, admin: User) -> Role:
    role = role_service.get_role_in_org(db, admin.organization_id, role_id)
    if role is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Role not found")
    return role


def _out(db: Session, role: Role) -> RoleOut:
    """The role plus how many staff hold it, which the Roles screen shows."""
    out = RoleOut.model_validate(role)
    out.assigned_users = db.query(func.count(User.id)).filter(User.role_id == role.id).scalar() or 0
    return out


# NOTE: /catalog must be declared before /{role_id} so it isn't captured as an id.
@router.get("/catalog")
def permission_catalog(_admin: User = Depends(_ADMIN)) -> dict:
    """All modules + actions (with labels) so the frontend can render the matrix UI."""
    return catalog()


@router.get("", response_model=list[RoleOut])
def list_roles(
    admin: User = Depends(_ADMIN),
    db: Session = Depends(get_db),
) -> list[RoleOut]:
    """Every role this organization has — its own custom roles and the seeded
    defaults. Never another firm's."""
    roles = (
        db.query(Role)
        .filter(Role.organization_id == admin.organization_id)
        .order_by(Role.is_default.desc(), Role.name)
        .all()
    )
    return [_out(db, role) for role in roles]


@router.post("", dependencies=[Depends(require_unlocked_org)], response_model=RoleOut, status_code=status.HTTP_201_CREATED)
def create_role(
    payload: RoleCreate,
    admin: User = Depends(_CREATE),
    db: Session = Depends(get_db),
) -> RoleOut:
    """Admin creates a role and sets its permission matrix.

    `workspace` is what the frontend routes on after login (sales / delivery /
    accounts / …). `data_scope` decides whether holders of this role see the whole
    firm's records or only their own — see the field description.

    Module keys are normalized: `orders` is accepted for `sales_orders`, and any
    module with no granted action is dropped (deny-by-default). GET /roles/catalog
    lists the canonical keys.
    """
    _guard_sensitive(admin, None, bool(payload.admin_access))
    org_service.lock_org(db, admin.organization_id)
    if role_service.name_taken(db, admin.organization_id, payload.name):
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="A role with this name already exists")

    workspace, data_scope, permissions = payload.workspace, payload.data_scope, payload.permissions
    if payload.reference_role_id:
        # "Create from an existing role": start from that role's current setup. What the
        # body sends explicitly still wins; the new role is independent afterwards.
        reference = role_service.get_role_in_org(db, admin.organization_id, payload.reference_role_id)
        if reference is None:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="reference_role_id is not a role in your firm",
            )
        if not normalize_permissions(permissions):
            permissions = dict(reference.permissions or {})
        if "workspace" not in payload.model_fields_set:
            workspace = reference.workspace
        if "data_scope" not in payload.model_fields_set and reference.data_scope:
            data_scope = reference.data_scope

    role = Role(
        organization_id=admin.organization_id,
        name=payload.name,
        workspace=workspace,
        description=payload.description,
        data_scope=data_scope,
        is_default=False,
        permissions=normalize_permissions(permissions),
        admin_access=bool(payload.admin_access),
    )
    db.add(role)
    db.commit()
    db.refresh(role)
    return _out(db, role)


@router.get("/{role_id}", response_model=RoleOut)
def get_role(
    role_id: str,
    admin: User = Depends(_ADMIN),
    db: Session = Depends(get_db),
) -> RoleOut:
    """Full role details + permission matrix — what the Edit Role screen loads."""
    return _out(db, _get_owned_role(db, role_id, admin))


@router.patch("/{role_id}", dependencies=[Depends(require_unlocked_org)], response_model=RoleOut)
def update_role(
    role_id: str,
    payload: RoleUpdate,
    admin: User = Depends(_EDIT),
    db: Session = Depends(get_db),
) -> RoleOut:
    """Edit a role's name, workspace, description, data scope and/or permissions.
    Allowed on the seeded default roles too. Takes effect for every staff member
    holding the role on their next request — nothing is copied onto the users."""
    role = _get_owned_role(db, role_id, admin)
    data = payload.model_dump(exclude_unset=True)
    _guard_sensitive(admin, role, data.get("admin_access") is not None
                     and bool(data["admin_access"]) != bool(role.admin_access))

    if "name" in data and data["name"] != role.name:
        org_service.lock_org(db, admin.organization_id)
        if role_service.name_taken(db, admin.organization_id, data["name"], exclude_id=role.id):
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="A role with this name already exists")
        role.name = data["name"]
    for field in ("workspace", "description", "data_scope"):
        if field in data:
            setattr(role, field, data[field])
    if data.get("permissions") is not None:
        role.permissions = normalize_permissions(data["permissions"])
    if data.get("admin_access") is not None:
        role.admin_access = bool(data["admin_access"])

    db.commit()
    db.refresh(role)
    return _out(db, role)


def _check_role_deletable(db: Session, role: Role) -> None:
    if role.is_default:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Default roles cannot be deleted (you can edit their permissions instead)",
        )
    assigned = db.query(func.count(User.id)).filter(User.role_id == role.id).scalar() or 0
    if assigned > 0:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Cannot delete '{role.name}': {assigned} user(s) are assigned to this role. Reassign them first.",
        )


@router.post("/bulk-delete", dependencies=[Depends(require_unlocked_org)], response_model=BulkDeleteResult)
@router.delete("/bulk-delete", dependencies=[Depends(require_unlocked_org)], response_model=BulkDeleteResult)
def bulk_delete_roles(
    payload: BulkDelete,
    admin: User = Depends(_DELETE),
    db: Session = Depends(get_db),
) -> BulkDeleteResult:
    """Admin only: delete several custom roles at once (1-100 ids). All or nothing:
    every id must be a role of this firm (404), not a default role (400) and held by
    no user (400) before any is deleted."""
    roles = [_get_owned_role(db, rid, admin) for rid in dict.fromkeys(payload.ids)]
    for role in roles:
        _guard_sensitive(admin, role, False)
        _check_role_deletable(db, role)
    for role in roles:
        db.delete(role)
    db.commit()
    return BulkDeleteResult(deleted=len(roles))


@router.delete("/{role_id}", dependencies=[Depends(require_unlocked_org)], status_code=status.HTTP_204_NO_CONTENT)
def delete_role(
    role_id: str,
    admin: User = Depends(_DELETE),
    db: Session = Depends(get_db),
) -> None:
    """Delete a custom role. The seeded defaults cannot be deleted (edit their
    permissions instead), and a role still held by staff is refused — reassign
    those users first."""
    role = _get_owned_role(db, role_id, admin)
    _guard_sensitive(admin, role, False)
    _check_role_deletable(db, role)
    db.delete(role)
    db.commit()
