from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy import func, or_
from sqlalchemy.orm import Session

from app.core.database import commit_or_email_conflict, get_db
from app.core.deps import require_system_role
from app.core.security import hash_password
from app.models import (
    ActivityLog,
    Customer,
    Invoice,
    Organization,
    OrganizationFeatureOverride,
    OrganizationLimitOverride,
    OrganizationStatus,
    Plan,
    SalesOrder,
    SystemRole,
    UpgradeStatus,
    User,
    UserRole,
)
from app.schemas.organization import (
    OrganizationInventoryOut,
    OrganizationOut,
    OrganizationStorageUsageOut,
    OrgStatusUpdate,
    RejectUpgrade,
)
from app.schemas.organization_override import (
    FeatureOverrideOut,
    FeatureOverrideUpsert,
    LimitOverrideOut,
    LimitOverrideUpsert,
    OrganizationAdminEntitlementsOut,
)
from app.schemas.plan import PlanCreate, PlanOut, PlanStatusUpdate, PlanUpdate
from app.schemas.razorpay import SubscriptionPaymentOut
from app.schemas.superadmin import (
    EmailTestRequest,
    EmailTestResult,
    ManualUpgradeRequestOut,
    SuperAdminCreate,
    SuperAdminUpdate,
)
from app.schemas.user import UserOut
from app.schemas.pagination import PaginatedResponse
from app.core.pagination import paginate
from app.core.sorting import apply_sorting, validate_sort_params
from app.core.entitlements import ALL_ENTITLEMENT_KEYS, ALL_LIMIT_KEYS, normalize_entitlement_key
from app.services import (
    activity_service,
    billing_service,
    email_service,
    entitlement_service,
    org_service,
    password_service,
    rate_limit_service,
    storage_service,
)

# Every endpoint here is Super Admin only.
_super_admin_guard = require_system_role(SystemRole.SUPER_ADMIN)

router = APIRouter(
    prefix="/superadmin",
    tags=["superadmin"],
    dependencies=[Depends(_super_admin_guard)],
)


@router.post("/email/test", response_model=EmailTestResult)
def send_test_email(
    payload: EmailTestRequest,
    db: Session = Depends(get_db),
    current: User = Depends(_super_admin_guard),
) -> EmailTestResult:
    """Send one email synchronously with the live configuration and report the real
    outcome -- the diagnostic for "reset emails don't arrive". 5 per hour per admin."""
    rate_limit_service.hold(db, ("email_test", current.id))
    if rate_limit_service.exceeded(db, "email_test", current.id, rate_limit_service.EMAIL_TEST_USER):
        db.commit()
        raise HTTPException(status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                            detail="Too many test emails. Please try again later.")
    rate_limit_service.record(db, "email_test", current.id)
    db.commit()

    mode = email_service.delivery_mode()
    try:
        duration_ms = email_service.send_test_email(str(payload.to))
    except email_service.EmailError as exc:
        return EmailTestResult(sent=False, mode=mode, error=str(exc))
    if mode == "console":
        return EmailTestResult(sent=False, mode=mode, error="Email is not configured (console mode): nothing was sent")
    return EmailTestResult(sent=True, mode=mode, duration_ms=duration_ms)


def _get_org(db: Session, org_id: str) -> Organization:
    org = db.get(Organization, org_id)
    if org is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Organization not found")
    return org


# --------------------------- Super Admin management ---------------------------
# Super Admin is a platform-level account (organization_id is always NULL — see
# User's docstring), so there is no tenant/organization to scope these by. The
# router-level `_super_admin_guard` dependency already keeps every route below
# unreachable for a normal user or a firm Admin.


def _is_super_admin(candidate: User) -> bool:
    return candidate.system_role == SystemRole.SUPER_ADMIN.value or candidate.role == UserRole.SUPER_ADMIN


def _get_super_admin(db: Session, admin_id: str) -> User:
    target = db.get(User, admin_id)
    if target is None or not _is_super_admin(target):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Super Admin not found")
    return target


def _super_admin_count(db: Session) -> int:
    return (
        db.query(User)
        .filter(or_(User.system_role == SystemRole.SUPER_ADMIN.value, User.role == UserRole.SUPER_ADMIN))
        .count()
    )


def _email_taken(db: Session, email: str, exclude_id: str | None = None) -> bool:
    query = db.query(User).filter(func.lower(User.email) == email.strip().lower())
    if exclude_id is not None:
        query = query.filter(User.id != exclude_id)
    return db.query(query.exists()).scalar()


@router.post("/admins", response_model=UserOut, status_code=status.HTTP_201_CREATED)
def create_super_admin(payload: SuperAdminCreate, db: Session = Depends(get_db)) -> User:
    """Create another platform Super Admin.

    Only a Super Admin can reach this route (enforced by the router-level guard,
    the same `require_system_role` dependency every other endpoint here uses — not
    a bare `role ==` check). The new account is global: `organization_id` is null,
    exactly like the seeded Super Admin in `app.seed`.
    """
    if _email_taken(db, payload.email):
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Email already registered")
    admin = User(
        organization_id=None,
        name=payload.name,
        email=payload.email,
        phone=payload.phone,
        password_hash=hash_password(payload.password),
        # Both fields, matching app.seed.seed_super_admin — role is what
        # POST /auth/refresh reads, system_role is what everything else reads.
        role=UserRole.SUPER_ADMIN,
        system_role=SystemRole.SUPER_ADMIN.value,
    )
    db.add(admin)
    commit_or_email_conflict(db)
    db.refresh(admin)
    return admin


@router.get("/admins", response_model=list[UserOut])
def list_super_admins(db: Session = Depends(get_db)) -> list[User]:
    """Every platform Super Admin. `UserOut` never carries `password_hash`."""
    return (
        db.query(User)
        .filter(or_(User.system_role == SystemRole.SUPER_ADMIN.value, User.role == UserRole.SUPER_ADMIN))
        .order_by(User.created_at.desc())
        .all()
    )


@router.patch("/admins/{admin_id}", response_model=UserOut)
def update_super_admin(
    admin_id: str,
    payload: SuperAdminUpdate,
    caller: User = Depends(_super_admin_guard),
    db: Session = Depends(get_db),
) -> User:
    """Change a Super Admin's own account details.

    There is no separate Super Admin "role" to reassign or transfer — system_role
    is a fixed platform flag on the user row (see User.effective_system_role), so
    "change Super Admin" here means editing that account: name, email, phone,
    password or active state. Same shape as PATCH /users/{id} uses for firm staff.
    """
    target = _get_super_admin(db, admin_id)
    data = payload.model_dump(exclude_unset=True)

    if data.get("email") and data["email"] != target.email and _email_taken(db, data["email"], exclude_id=target.id):
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Email already registered")

    password = data.pop("password", None)
    is_active = data.pop("is_active", None)
    for field, value in data.items():
        setattr(target, field, value)
    if password:
        target.password_hash = hash_password(password)
    if is_active is not None:
        if target.id == caller.id and not is_active:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST, detail="You cannot deactivate your own account"
            )
        target.is_active = is_active

    commit_or_email_conflict(db)
    if password:
        # A new password ends the sessions opened with the old one.
        password_service.revoke_all_refresh_tokens(db, target.id)
    db.refresh(target)
    return target


@router.delete("/admins/{admin_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_super_admin(
    admin_id: str,
    caller: User = Depends(_super_admin_guard),
    db: Session = Depends(get_db),
) -> None:
    """Permanently remove a platform Super Admin (hard delete, matching DELETE
    /users/{id} and DELETE /superadmin/organizations/{id} conventions elsewhere).

    A Super Admin cannot delete their own account, and the last remaining Super
    Admin can never be deleted — the platform must always keep at least one.
    """
    target = _get_super_admin(db, admin_id)
    if target.id == caller.id:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="You cannot delete your own account")
    if _super_admin_count(db) <= 1:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail="Cannot delete the last remaining Super Admin"
        )
    password_service.revoke_all_refresh_tokens(db, target.id)
    db.delete(target)
    db.commit()


ORGANIZATION_SORTABLE_FIELDS = {
    "name": Organization.name,
    "email": Organization.email,
    "phone": Organization.phone,
    "status": Organization.status,
    "business_type": Organization.business_type,
    "gst_number": Organization.gst_number,
    "pan_number": Organization.pan_number,
    "plan_id": Organization.plan_id,
    "billing_cycle": Organization.billing_cycle,
    "upgrade_status": Organization.upgrade_status,
    "created_at": Organization.created_at,
    "trial_ends_at": Organization.trial_ends_at,
    "plan_expires_at": Organization.plan_expires_at,
    "company_code": Organization.company_code,
}


@router.get("/organizations", response_model=PaginatedResponse[OrganizationOut])
def list_organizations(
    page: int = Query(1, ge=1),
    page_size: int = Query(10, ge=1, le=100),
    search: str | None = Query(default=None),
    status_filter: OrganizationStatus | None = Query(default=None, alias="status"),
    upgrade_status: UpgradeStatus | None = Query(default=None),
    sort_by: str | None = Query(default=None),
    sort_order: str | None = Query(default="desc"),
    db: Session = Depends(get_db),
) -> PaginatedResponse[OrganizationOut]:
    """List all organizations, optionally filtered by ?status= and ?upgrade_status=."""
    validate_sort_params(sort_by, sort_order, ORGANIZATION_SORTABLE_FIELDS)
    query = db.query(Organization)
    if status_filter is not None:
        query = query.filter(Organization.status == status_filter)
    if upgrade_status is not None:
        query = query.filter(Organization.upgrade_status == upgrade_status.value)
    if search:
        s = f"%{search.strip()}%"
        query = query.filter(
            or_(
                Organization.name.ilike(s),
                Organization.company_code.ilike(s),
                Organization.email.ilike(s),
            )
        )
    query = apply_sorting(
        query,
        sort_by=sort_by,
        sort_order=sort_order,
        sortable_fields=ORGANIZATION_SORTABLE_FIELDS,
        default_sort=Organization.created_at.desc(),
        secondary_sort=Organization.id.desc(),
    )
    return paginate(query, page=page, page_size=page_size)


@router.get("/organizations/inventory", response_model=list[OrganizationInventoryOut])
def get_organizations_inventory(
    db: Session = Depends(get_db),
) -> list[OrganizationInventoryOut]:
    """Super Admin organization inventory with aggregate counts and activity metrics."""
    orgs = db.query(Organization).order_by(Organization.created_at.desc()).all()
    if not orgs:
        return []

    # Aggregate counts across all organizations in single queries to prevent N+1.
    user_counts = dict(
        db.query(User.organization_id, func.count(User.id))
        .filter(User.organization_id.isnot(None))
        .group_by(User.organization_id)
        .all()
    )
    customer_counts = dict(
        db.query(Customer.organization_id, func.count(Customer.id))
        .group_by(Customer.organization_id)
        .all()
    )
    order_counts = dict(
        db.query(SalesOrder.organization_id, func.count(SalesOrder.id))
        .group_by(SalesOrder.organization_id)
        .all()
    )
    invoice_counts = dict(
        db.query(Invoice.organization_id, func.count(Invoice.id))
        .group_by(Invoice.organization_id)
        .all()
    )

    # Activity timestamps
    activity_dates = dict(
        db.query(ActivityLog.organization_id, func.max(ActivityLog.created_at))
        .filter(ActivityLog.organization_id.isnot(None))
        .group_by(ActivityLog.organization_id)
        .all()
    )
    invoice_dates = dict(
        db.query(Invoice.organization_id, func.max(Invoice.created_at))
        .group_by(Invoice.organization_id)
        .all()
    )
    order_dates = dict(
        db.query(SalesOrder.organization_id, func.max(SalesOrder.created_at))
        .group_by(SalesOrder.organization_id)
        .all()
    )

    # Deterministic seed detection
    seed_emails = {"admin@demo.com", "testing@gmail.com"}
    seed_names = {"SAAS Distributors", "Testing Paid Org"}
    seed_user_org_ids = set(
        r[0]
        for r in db.query(User.organization_id)
        .filter(User.email.in_(seed_emails), User.organization_id.isnot(None))
        .all()
    )

    inventory_list = []
    for org in orgs:
        timestamps = [
            t
            for t in [
                activity_dates.get(org.id),
                invoice_dates.get(org.id),
                order_dates.get(org.id),
                org.created_at,
            ]
            if t is not None
        ]
        last_activity = max(timestamps) if timestamps else org.created_at

        is_seed = (
            org.id in seed_user_org_ids
            or (org.email in seed_emails if org.email else False)
            or org.name in seed_names
        )

        inventory_list.append(
            OrganizationInventoryOut(
                id=org.id,
                name=org.name,
                created_at=org.created_at,
                plan_id=org.plan_id,
                status=org.status,
                user_count=user_counts.get(org.id, 0),
                customer_count=customer_counts.get(org.id, 0),
                order_count=order_counts.get(org.id, 0),
                invoice_count=invoice_counts.get(org.id, 0),
                last_activity_date=last_activity,
                created_by_seed=is_seed,
            )
        )

    return inventory_list


# ----------------------------- Plan catalog management -----------------------------


@router.get("/plans", response_model=list[PlanOut])
def list_all_plans(db: Session = Depends(get_db)) -> list[Plan]:
    """All plans (active + inactive) for the Super Admin management view."""
    return db.query(Plan).order_by(Plan.price_monthly).all()


def _make_sole_default(db: Session, plan: Plan) -> None:
    """There is one default plan — the one new trial organizations start on
    (org_service.start_trial). Marking a plan default unmarks every other plan;
    no organization's plan_id is changed by this."""
    db.query(Plan).filter(Plan.id != plan.id, Plan.is_default.is_(True)).update(
        {Plan.is_default: False}, synchronize_session="fetch"
    )


@router.post("/plans", response_model=PlanOut, status_code=status.HTTP_201_CREATED)
def create_plan(payload: PlanCreate, db: Session = Depends(get_db)) -> Plan:
    plan = Plan(**payload.model_dump())
    db.add(plan)
    db.flush()
    if plan.is_default:
        _make_sole_default(db, plan)
    db.commit()
    db.refresh(plan)
    return plan


@router.put("/plans/{plan_id}", response_model=PlanOut)
def update_plan(plan_id: str, payload: PlanUpdate, db: Session = Depends(get_db)) -> Plan:
    plan = db.get(Plan, plan_id)
    if plan is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Plan not found")
    changes = payload.model_dump(exclude_unset=True)
    for field, value in changes.items():
        setattr(plan, field, value)
    if changes.get("is_default"):
        _make_sole_default(db, plan)
    db.commit()
    db.refresh(plan)
    return plan


@router.patch("/plans/{plan_id}/status", response_model=PlanOut)
def set_plan_status(plan_id: str, payload: PlanStatusUpdate, db: Session = Depends(get_db)) -> Plan:
    """Toggle a plan active/inactive (both directions). Inactive plans are hidden
    from GET /plans but never hard-deleted, so existing subscribers keep working."""
    plan = db.get(Plan, plan_id)
    if plan is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Plan not found")
    plan.is_active = payload.is_active
    db.commit()
    db.refresh(plan)
    return plan


@router.patch("/plans/{plan_id}/deactivate", response_model=PlanOut)
def deactivate_plan(plan_id: str, db: Session = Depends(get_db)) -> Plan:
    """(Kept for compatibility — prefer PATCH /plans/{id}/status.) Hide a plan."""
    plan = db.get(Plan, plan_id)
    if plan is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Plan not found")
    plan.is_active = False
    db.commit()
    db.refresh(plan)
    return plan


@router.delete("/plans/{plan_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_plan(plan_id: str, db: Session = Depends(get_db)) -> None:
    """Permanently remove an unused subscription plan from the catalog.

    Refused if the plan is currently assigned to any organization (plan_id) or has
    pending/historical upgrade requests referencing it (requested_plan_id) — deactivate
    the plan via PATCH /plans/{id}/status instead so existing subscribers keep functioning.
    Default plans cannot be deleted.
    """
    plan = db.get(Plan, plan_id)
    if plan is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Plan not found")

    if plan.is_default:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="The default plan cannot be deleted. Set another plan as default first.",
        )

    used_count = db.query(Organization).filter(Organization.plan_id == plan.id).count()
    if used_count > 0:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Cannot delete plan: {used_count} organization(s) are currently on this plan. Deactivate it instead.",
        )

    requested_count = db.query(Organization).filter(Organization.requested_plan_id == plan.id).count()
    if requested_count > 0:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Cannot delete plan: {requested_count} organization(s) have requested this plan. Deactivate it instead.",
        )

    db.delete(plan)
    db.commit()


@router.get("/organizations/{org_id}", response_model=OrganizationOut)
def get_organization(org_id: str, db: Session = Depends(get_db)) -> Organization:
    return _get_org(db, org_id)


# -------------------- Tenant (manual) upgrade requests --------------------
# What a tenant Admin sends with POST /organizations/upgrade-request lives on the
# organization row itself (requested_plan_id / upgrade_status / upgrade_requested_at),
# one per organization. These two reads put it in front of the Super Admin; deciding
# it is PATCH .../approve-upgrade and .../reject-upgrade. Separate from the
# platform-staff requests under /platform/upgrade-requests.


def _manual_request_out(org: Organization) -> ManualUpgradeRequestOut:
    def plan_brief(plan: Plan | None) -> dict | None:
        if plan is None:
            return None
        return {"id": plan.id, "name": plan.name,
                "price_monthly": plan.price_monthly, "price_yearly": plan.price_yearly}

    status_value = org.status.value if hasattr(org.status, "value") else str(org.status)
    return ManualUpgradeRequestOut(
        organization_id=org.id,
        organization={"id": org.id, "name": org.name, "company_code": org.company_code, "email": org.email},
        organization_status=status_value,
        current_plan=plan_brief(org.plan),
        requested_plan=plan_brief(org.requested_plan),
        billing_cycle=org.billing_cycle,
        upgrade_status=org.upgrade_status,
        requested_at=org.upgrade_requested_at,
        reject_reason=org.upgrade_reject_reason,
        trial_ends_at=org.trial_ends_at,
        plan_expires_at=org.plan_expires_at,
    )


@router.get("/organization-upgrade-requests", response_model=PaginatedResponse[ManualUpgradeRequestOut])
def list_manual_upgrade_requests(
    status_filter: str = Query(
        default="pending", alias="status",
        pattern="^(pending|approved|rejected|all)$",
        description="pending (default) | approved | rejected | all",
    ),
    search: str | None = Query(default=None, description="Organization name, company code or email"),
    page: int = Query(1, ge=1),
    page_size: int = Query(10, ge=1, le=100),
    db: Session = Depends(get_db),
) -> PaginatedResponse[ManualUpgradeRequestOut]:
    """Tenant upgrade requests, newest first. Default: the ones waiting for a decision."""
    query = db.query(Organization)
    if status_filter == "all":
        query = query.filter(Organization.upgrade_status.in_(("pending", "approved", "rejected")))
    else:
        query = query.filter(Organization.upgrade_status == status_filter)
    if search and search.strip():
        like = f"%{search.strip()}%"
        query = query.filter(or_(Organization.name.ilike(like), Organization.company_code.ilike(like),
                                 Organization.email.ilike(like)))
    query = query.order_by(Organization.upgrade_requested_at.desc().nulls_last(), Organization.id.desc())
    result = paginate(query, page=page, page_size=page_size)
    result.items = [_manual_request_out(org) for org in result.items]
    return result


@router.get("/organizations/{org_id}/upgrade-request", response_model=ManualUpgradeRequestOut)
def get_manual_upgrade_request(org_id: str, db: Session = Depends(get_db)) -> ManualUpgradeRequestOut:
    """One organization's tenant upgrade request, whatever its state (`upgrade_status`
    is `none` / null when it never sent one)."""
    return _manual_request_out(_get_org(db, org_id))


@router.patch("/organizations/{org_id}/approve-upgrade", response_model=OrganizationOut)
def approve_upgrade(org_id: str, db: Session = Depends(get_db)) -> Organization:
    """Approve the pending tenant upgrade: activate the org on its requested plan.
    409 NO_PENDING_UPGRADE when nothing is pending (incl. a second click)."""
    org = _get_org(db, org_id)
    return org_service.approve_upgrade(db, org)


@router.patch("/organizations/{org_id}/reject-upgrade", response_model=OrganizationOut)
def reject_upgrade(org_id: str, payload: RejectUpgrade, db: Session = Depends(get_db)) -> Organization:
    """Reject the pending tenant upgrade. 409 NO_PENDING_UPGRADE when nothing is
    pending; otherwise upgrade_status = rejected and requested_plan_id is cleared."""
    org = _get_org(db, org_id)
    return org_service.reject_upgrade(db, org, payload.reason)


@router.patch("/organizations/{org_id}/status", response_model=OrganizationOut)
def override_status(org_id: str, payload: OrgStatusUpdate, db: Session = Depends(get_db)) -> Organization:
    """Manual status override (e.g. suspend an abusive account, or reactivate)."""
    org = _get_org(db, org_id)
    return org_service.set_status(db, org, payload.status)


@router.delete("/organizations/{org_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_organization(org_id: str, db: Session = Depends(get_db)) -> None:
    """Permanently delete an organization and all its data (users, customers,
    products, roles, etc. cascade). Irreversible — Super Admin only."""
    org = _get_org(db, org_id)
    db.delete(org)
    db.commit()


# ----------------------- Organization Entitlements & Overrides -----------------------


@router.get(
    "/organizations/{org_id}/entitlements",
    response_model=OrganizationAdminEntitlementsOut,
)
def get_organization_entitlements_admin(
    org_id: str,
    db: Session = Depends(get_db),
) -> dict:
    """Super Admin view of effective entitlements, limits, and all active/configured overrides."""
    org = _get_org(db, org_id)
    org = org_service.apply_trial_expiry(db, org)
    summary = entitlement_service.get_effective_organization_entitlements(db, org)

    feature_overrides = (
        db.query(OrganizationFeatureOverride)
        .filter(OrganizationFeatureOverride.organization_id == org_id)
        .order_by(OrganizationFeatureOverride.created_at.desc())
        .all()
    )
    limit_overrides = (
        db.query(OrganizationLimitOverride)
        .filter(OrganizationLimitOverride.organization_id == org_id)
        .order_by(OrganizationLimitOverride.created_at.desc())
        .all()
    )

    summary["feature_overrides"] = feature_overrides
    summary["limit_overrides"] = limit_overrides
    return summary


@router.get(
    "/organizations/{org_id}/storage-usage",
    response_model=OrganizationStorageUsageOut,
)
def get_organization_storage_usage_admin(
    org_id: str,
    db: Session = Depends(get_db),
) -> dict:
    """Super Admin inspection of an organization's storage usage and effective limits."""
    _get_org(db, org_id)
    return storage_service.get_storage_usage(org_id, db)


@router.post(
    "/organizations/{org_id}/storage-usage/recalculate",
    response_model=OrganizationStorageUsageOut,
)
def recalculate_organization_storage_admin(
    org_id: str,
    db: Session = Depends(get_db),
) -> dict:
    """Super Admin force recalculation of an organization's storage usage."""
    org = _get_org(db, org_id)
    storage_service.recalculate_organization_storage(org_id, db)
    activity_service.record(db, org_id, None, "storage", f"Storage usage recalculated by Super Admin for {org.name}")
    db.commit()
    return storage_service.get_storage_usage(org_id, db)


@router.get(
    "/organizations/{org_id}/overrides/features",
    response_model=list[FeatureOverrideOut],
)
def list_feature_overrides(
    org_id: str,
    db: Session = Depends(get_db),
) -> list[OrganizationFeatureOverride]:
    """List all feature overrides configured for the organization."""
    _get_org(db, org_id)
    return (
        db.query(OrganizationFeatureOverride)
        .filter(OrganizationFeatureOverride.organization_id == org_id)
        .order_by(OrganizationFeatureOverride.created_at.desc())
        .all()
    )


@router.post(
    "/organizations/{org_id}/overrides/features",
    response_model=FeatureOverrideOut,
)
@router.put(
    "/organizations/{org_id}/overrides/features",
    response_model=FeatureOverrideOut,
)
def upsert_feature_override(
    org_id: str,
    payload: FeatureOverrideUpsert,
    caller: User = Depends(_super_admin_guard),
    db: Session = Depends(get_db),
) -> OrganizationFeatureOverride:
    """Create or update a feature override (ALLOW/BLOCK) for an organization."""
    org = _get_org(db, org_id)
    override = (
        db.query(OrganizationFeatureOverride)
        .filter(
            OrganizationFeatureOverride.organization_id == org_id,
            OrganizationFeatureOverride.entitlement_key == payload.entitlement_key,
        )
        .first()
    )

    is_allowed = payload.effect == "ALLOW"
    if override is None:
        override = OrganizationFeatureOverride(
            organization_id=org_id,
            entitlement_key=payload.entitlement_key,
            effect=payload.effect,
            is_allowed=is_allowed,
            expires_at=payload.expires_at,
            reason=payload.reason,
            created_by_user_id=caller.id,
        )
        db.add(override)
    else:
        override.effect = payload.effect
        override.is_allowed = is_allowed
        override.expires_at = payload.expires_at
        override.reason = payload.reason
        override.created_by_user_id = caller.id

    db.commit()
    db.refresh(override)

    activity_service.record(
        db,
        org_id,
        caller,
        "entitlements",
        "Feature override updated",
        f"Set feature override for '{payload.entitlement_key}' to {payload.effect} (expires: {payload.expires_at})",
    )
    return override


@router.delete(
    "/organizations/{org_id}/overrides/features/{entitlement_key}",
    status_code=status.HTTP_204_NO_CONTENT,
)
def delete_feature_override(
    org_id: str,
    entitlement_key: str,
    caller: User = Depends(_super_admin_guard),
    db: Session = Depends(get_db),
) -> None:
    """Delete a feature override, resetting the feature back to plan default."""
    _get_org(db, org_id)
    norm_key = normalize_entitlement_key(entitlement_key)
    override = (
        db.query(OrganizationFeatureOverride)
        .filter(
            OrganizationFeatureOverride.organization_id == org_id,
            OrganizationFeatureOverride.entitlement_key.in_([norm_key, entitlement_key]),
        )
        .first()
    )
    if override is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Feature override for '{entitlement_key}' not found",
        )

    db.delete(override)
    db.commit()

    activity_service.record(
        db,
        org_id,
        caller,
        "entitlements",
        "Feature override removed",
        f"Removed feature override for '{norm_key}'",
    )



@router.get(
    "/organizations/{org_id}/overrides/limits",
    response_model=list[LimitOverrideOut],
)
def list_limit_overrides(
    org_id: str,
    db: Session = Depends(get_db),
) -> list[OrganizationLimitOverride]:
    """List all limit overrides configured for the organization."""
    _get_org(db, org_id)
    return (
        db.query(OrganizationLimitOverride)
        .filter(OrganizationLimitOverride.organization_id == org_id)
        .order_by(OrganizationLimitOverride.created_at.desc())
        .all()
    )


@router.post(
    "/organizations/{org_id}/overrides/limits",
    response_model=LimitOverrideOut,
)
@router.put(
    "/organizations/{org_id}/overrides/limits",
    response_model=LimitOverrideOut,
)
def upsert_limit_override(
    org_id: str,
    payload: LimitOverrideUpsert,
    caller: User = Depends(_super_admin_guard),
    db: Session = Depends(get_db),
) -> OrganizationLimitOverride:
    """Create or update a numeric limit override for an organization."""
    org = _get_org(db, org_id)
    override = (
        db.query(OrganizationLimitOverride)
        .filter(
            OrganizationLimitOverride.organization_id == org_id,
            OrganizationLimitOverride.limit_key == payload.limit_key,
        )
        .first()
    )

    if override is None:
        override = OrganizationLimitOverride(
            organization_id=org_id,
            limit_key=payload.limit_key,
            value=payload.value,
            expires_at=payload.expires_at,
            reason=payload.reason,
            created_by_user_id=caller.id,
        )
        db.add(override)
    else:
        override.value = payload.value
        override.expires_at = payload.expires_at
        override.reason = payload.reason
        override.created_by_user_id = caller.id

    db.commit()
    db.refresh(override)

    activity_service.record(
        db,
        org_id,
        caller,
        "entitlements",
        "Limit override updated",
        f"Set limit override for '{payload.limit_key}' to {payload.value} (expires: {payload.expires_at})",
    )
    return override


@router.delete(
    "/organizations/{org_id}/overrides/limits/{limit_key}",
    status_code=status.HTTP_204_NO_CONTENT,
)
def delete_limit_override(
    org_id: str,
    limit_key: str,
    caller: User = Depends(_super_admin_guard),
    db: Session = Depends(get_db),
) -> None:
    """Delete a limit override, resetting the limit back to plan default."""
    _get_org(db, org_id)
    override = (
        db.query(OrganizationLimitOverride)
        .filter(
            OrganizationLimitOverride.organization_id == org_id,
            OrganizationLimitOverride.limit_key == limit_key,
        )
        .first()
    )
    if override is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Limit override for '{limit_key}' not found",
        )

    db.delete(override)
    db.commit()

    activity_service.record(
        db,
        org_id,
        caller,
        "entitlements",
        "Limit override removed",
        f"Removed limit override for '{limit_key}'",
    )


@router.post("/organizations/{org_id}/overrides/reset-all")
def reset_all_overrides(
    org_id: str,
    caller: User = Depends(_super_admin_guard),
    db: Session = Depends(get_db),
) -> dict:
    """Reset all feature and limit overrides for an organization."""
    _get_org(db, org_id)
    num_features = (
        db.query(OrganizationFeatureOverride)
        .filter(OrganizationFeatureOverride.organization_id == org_id)
        .delete(synchronize_session=False)
    )
    num_limits = (
        db.query(OrganizationLimitOverride)
        .filter(OrganizationLimitOverride.organization_id == org_id)
        .delete(synchronize_session=False)
    )
    db.commit()

    activity_service.record(
        db,
        org_id,
        caller,
        "entitlements",
        "All overrides reset",
        f"Reset all overrides ({num_features} features, {num_limits} limits removed)",
    )
    return {
        "message": "All overrides reset successfully",
        "deleted_feature_overrides": num_features,
        "deleted_limit_overrides": num_limits,
    }


GRANT_FULL_ACCESS_REASON = "Granted full access (Super Admin)"


@router.post(
    "/organizations/{org_id}/overrides/grant-full-access",
    response_model=OrganizationAdminEntitlementsOut,
)
def grant_full_access(
    org_id: str,
    caller: User = Depends(_super_admin_guard),
    db: Session = Depends(get_db),
) -> dict:
    """The opposite of reset-all: in one transaction, an ALLOW override for every
    entitlement key and an unlimited (null) override for every limit key, no expiry —
    replacing any existing override for those keys (a BLOCK included). One activity
    entry, not one per override. Returns the same body as GET .../entitlements."""
    _get_org(db, org_id)
    # Serializes two grants for one firm, so they cannot both insert the same key.
    db.query(Organization).filter(Organization.id == org_id).with_for_update(of=Organization).first()

    features = {
        o.entitlement_key: o
        for o in db.query(OrganizationFeatureOverride).filter(OrganizationFeatureOverride.organization_id == org_id)
    }
    for key in sorted(ALL_ENTITLEMENT_KEYS):
        override = features.get(key)
        if override is None:
            override = OrganizationFeatureOverride(organization_id=org_id, entitlement_key=key)
            db.add(override)
        override.effect = "ALLOW"
        override.is_allowed = True
        override.expires_at = None
        override.reason = GRANT_FULL_ACCESS_REASON
        override.created_by_user_id = caller.id

    limits = {
        o.limit_key: o
        for o in db.query(OrganizationLimitOverride).filter(OrganizationLimitOverride.organization_id == org_id)
    }
    for key in sorted(ALL_LIMIT_KEYS):
        override = limits.get(key)
        if override is None:
            override = OrganizationLimitOverride(organization_id=org_id, limit_key=key)
            db.add(override)
        override.value = None  # unlimited
        override.expires_at = None
        override.reason = GRANT_FULL_ACCESS_REASON
        override.created_by_user_id = caller.id

    activity_service.record(
        db,
        org_id,
        caller,
        "entitlements",
        "Granted full access",
        f"All {len(ALL_ENTITLEMENT_KEYS)} features allowed and all {len(ALL_LIMIT_KEYS)} limits "
        "set to unlimited, with no expiry",
    )
    db.commit()
    return get_organization_entitlements_admin(org_id, db)



# ----------------------- Subscription payments (Razorpay, Phase 1) -----------------------


@router.get("/subscription-payments", response_model=PaginatedResponse[SubscriptionPaymentOut])
def list_subscription_payments(
    page: int = Query(1, ge=1),
    page_size: int = Query(10, ge=1, le=100),
    search: str | None = Query(default=None),
    status: str | None = Query(default=None),
    organization_id: str | None = Query(default=None),
    sort_by: str | None = Query(default=None),
    sort_order: str | None = Query(default="desc"),
    db: Session = Depends(get_db),
) -> PaginatedResponse[SubscriptionPaymentOut]:
    """Every Razorpay subscription payment, optionally filtered by
    ?organization_id=. Without it, lists across every organization."""
    return billing_service.list_payments(
        db,
        organization_id=organization_id,
        page=page,
        page_size=page_size,
        search=search,
        status=status,
        sort_by=sort_by,
        sort_order=sort_order,
    )


# ------------------------------------------------------------------ one-off schema changes


@router.post("/schema/variant-stock-levels")
def variant_stock_levels_schema(
    dry_run: bool = Query(True, description="true (default): read-only report, nothing changes."),
    confirm: str | None = Query(None, description="Must be APPLY, together with dry_run=false, to change the schema."),
    db: Session = Depends(get_db),
    current: User = Depends(_super_admin_guard),
) -> dict:
    """Add the four per-variant stock-level columns (minimum_stock_level, maximum_stock_level,
    reorder_level, reorder_quantity) to product_variants. Super Admin only.

    dry_run=true (default): read-only state. dry_run=false&confirm=APPLY: ALTER TABLE ... ADD
    COLUMN IF NOT EXISTS ... INTEGER in one transaction with a 5 s lock timeout. Idempotent.
    409 when the app's database role does not own the table (nothing changed). Every call is
    written to the platform activity log."""
    from sqlalchemy.exc import DBAPIError

    from app.services import variant_levels, variant_levels_schema as schema

    if db.get_bind().dialect.name != "postgresql":
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "This operation is only available on PostgreSQL")

    def audit(action: str, description: str) -> None:
        activity_service.record(db, None, current, "platform", "Schema: variant stock levels", description,
                                entity_type="schema", entity_id=None, action=action)
        db.commit()

    if dry_run:
        state = schema.inspect_state(db.connection())
        db.rollback()
        audit("dry_run", f"Dry run: columns present {sum(state['columns'].values())}/4, "
                         f"role is owner: {state['is_owner']}, may alter: {state['can_alter']}")
        return {"dry_run": True, "applied": False, **state}

    if confirm != "APPLY":
        audit("apply_refused", "Apply refused: confirm=APPLY was not given")
        raise HTTPException(status.HTTP_400_BAD_REQUEST,
                            "Pass dry_run=false and confirm=APPLY to change the schema. Nothing was changed.")

    try:
        result = schema.apply(db.connection())
        db.commit()
    except schema.NotOwner as exc:
        db.rollback()
        audit("apply_refused", str(exc))
        raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from None
    except (DBAPIError, RuntimeError) as exc:
        db.rollback()
        orig = getattr(exc, "orig", None)
        timed_out = "55P03" in (getattr(orig, "sqlstate", None), getattr(orig, "pgcode", None))   # lock_not_available
        message = ("The product_variants table is busy (lock timeout after 5 s). Nothing was changed; try again."
                   if timed_out else
                   f"Schema change failed and was rolled back: {type(getattr(exc, 'orig', exc)).__name__}")
        audit("apply_failed", message)
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE if timed_out else status.HTTP_500_INTERNAL_SERVER_ERROR,
                            message) from None

    # This instance uses the columns at once; other instances never cache "missing".
    variant_levels.reset_cache()
    variant_levels.available()
    state = schema.inspect_state(db.connection())
    db.rollback()
    audit("apply", f"Applied: created {result['created'] or 'none'}, already present {result['already_present'] or 'none'}")
    return {"dry_run": False, "applied": True, **result, **state}
