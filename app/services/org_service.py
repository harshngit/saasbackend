from datetime import datetime, timedelta, timezone

from fastapi import HTTPException, status
from sqlalchemy.orm import Session, lazyload

from app.core.config import settings
from app.models import BillingCycle, Organization, OrganizationStatus, Plan, UpgradeStatus


COMPANY_CODE_PREFIX = "CMP-"
_FIRST_COMPANY_NUMBER = 10001


def get_default_plan(db: Session) -> Plan | None:
    """The plan new trial orgs are placed on (the free/default plan), if one is set.

    Only one plan is meant to be default (the Super Admin plan endpoints keep it
    that way). Should older data carry more than one, the earliest-created wins, so
    the answer never depends on the order the database happens to return rows in.
    """
    return (
        db.query(Plan)
        .filter(Plan.is_default.is_(True))
        .order_by(Plan.created_at.asc(), Plan.id.asc())
        .first()
    )


def ensure_company_code(db: Session, org: Organization, auto_commit: bool = True) -> str:
    """The firm's human-facing code (`CMP-10001`), issued on first use.

    Assigned lazily rather than at registration so firms created before the column
    existed also get one, and never reused: the next number is one past the highest
    code in use, so deleting a firm does not hand its code to the next one.
    """
    if org.company_code:
        return org.company_code
    codes = [
        row[0] for row in db.query(Organization.company_code)
        .filter(Organization.company_code.isnot(None)).all()
    ]
    numbers = [int(c[len(COMPANY_CODE_PREFIX):]) for c in codes
               if c.startswith(COMPANY_CODE_PREFIX) and c[len(COMPANY_CODE_PREFIX):].isdigit()]
    org.company_code = f"{COMPANY_CODE_PREFIX}{max(numbers, default=_FIRST_COMPANY_NUMBER - 1) + 1}"
    if auto_commit:
        db.commit()
        db.refresh(org)
    else:
        db.flush()
    return org.company_code


def start_trial(db: Session, org: Organization) -> None:
    """Initialise a freshly-created org onto the free trial + default plan."""
    org.status = OrganizationStatus.TRIAL
    org.trial_ends_at = datetime.now(timezone.utc) + timedelta(days=settings.trial_days)
    org.upgrade_status = UpgradeStatus.NONE.value
    default_plan = get_default_plan(db)
    if default_plan is not None:
        org.plan_id = default_plan.id


def apply_trial_expiry(db: Session, org: Organization | None) -> Organization | None:
    """Lazily flip an expired trial — or an expired *paid* plan period
    (Razorpay Phase 1's `plan_expires_at`) — to `locked`. Called on login /
    me / gated requests (including app.core.deps.require_unlocked_org, so
    every data-mutation endpoint already gets this for free).

    Reuses the same LOCKED status and upgrade-to-continue flow for both
    cases rather than inventing a second one: an org only ever has
    plan_expires_at set once it's had a plan activated online (see
    app.services.billing_service.activate_subscription), so this never
    fires for an org on the manual-approval flow, which doesn't touch that
    column — existing trial behavior is unaffected.
    """
    if org is None:
        return None
    if org.status == OrganizationStatus.TRIAL and org.trial_ends_at is not None:
        end = org.trial_ends_at
        if end.tzinfo is None:
            end = end.replace(tzinfo=timezone.utc)
        if end < datetime.now(timezone.utc):
            org.status = OrganizationStatus.LOCKED
            db.commit()
            db.refresh(org)
    elif org.status == OrganizationStatus.ACTIVE and org.plan_expires_at is not None:
        end = org.plan_expires_at
        if end.tzinfo is None:
            end = end.replace(tzinfo=timezone.utc)
        if end < datetime.now(timezone.utc):
            org.status = OrganizationStatus.LOCKED
            db.commit()
            db.refresh(org)
    return org


def request_upgrade(db: Session, org: Organization, plan: Plan, billing_cycle: BillingCycle,
                    actor_id: str | None = None) -> Organization:
    # Re-sending the same pending request (a retry, a double click) changes nothing the
    # platform team needs to hear about again.
    unchanged = (
        org.upgrade_status == UpgradeStatus.PENDING.value
        and org.requested_plan_id == plan.id
        and org.billing_cycle == billing_cycle.value
    )
    org.requested_plan_id = plan.id
    org.billing_cycle = billing_cycle.value
    org.upgrade_status = UpgradeStatus.PENDING.value
    if not unchanged or org.upgrade_requested_at is None:
        org.upgrade_requested_at = datetime.now(timezone.utc)
    org.upgrade_reject_reason = None
    if not unchanged:
        from app.services import notification_service

        notification_service.notify_upgrade_requested(
            db, org, plan.name, requested_at=org.upgrade_requested_at, actor_id=actor_id,
        )
    db.commit()
    db.refresh(org)
    return org


def _no_pending_upgrade(message: str, code: str = "NO_PENDING_UPGRADE") -> HTTPException:
    return HTTPException(status_code=status.HTTP_409_CONFLICT, detail={"code": code, "message": message})


def approve_upgrade(db: Session, org: Organization) -> Organization:
    """Super Admin approves: move the org onto its requested plan and activate it.

    Only a request that is pending right now is approved. Without one (already
    approved, rejected, never sent, or the requested plan cleared) this answers 409
    NO_PENDING_UPGRADE and writes nothing — it never copies an empty
    requested_plan_id into plan_id.

    The write is a compare-and-set on (upgrade_status = pending, requested_plan_id =
    the plan checked here), so of two approvals racing each other exactly one
    matches the row; the other finds the request already consumed and gets the same
    409, leaving the org on the plan the first one applied.
    """
    db.refresh(org)  # judge the request as it is now, not as an earlier read saw it
    requested_plan_id = org.requested_plan_id
    if org.upgrade_status != UpgradeStatus.PENDING.value or requested_plan_id is None:
        raise _no_pending_upgrade("This organization has no pending upgrade request to approve")
    plan = db.get(Plan, requested_plan_id)
    if plan is None or not plan.is_active:
        # Same rule as raising the request and as the platform-staff approval flow.
        raise _no_pending_upgrade(
            "The requested plan no longer exists or is no longer available",
            code="REQUESTED_PLAN_UNAVAILABLE",
        )

    applied = (
        db.query(Organization)
        .filter(
            Organization.id == org.id,
            Organization.upgrade_status == UpgradeStatus.PENDING.value,
            Organization.requested_plan_id == requested_plan_id,
        )
        .update(
            {
                Organization.plan_id: requested_plan_id,
                Organization.status: OrganizationStatus.ACTIVE,
                Organization.upgrade_status: UpgradeStatus.APPROVED.value,
                Organization.upgrade_reject_reason: None,
                Organization.requested_plan_id: None,  # clear the pending request
            },
            synchronize_session=False,
        )
    )
    if applied != 1:
        db.rollback()
        raise _no_pending_upgrade("This upgrade request has already been decided")
    db.commit()
    db.refresh(org)
    return org


def reject_upgrade(db: Session, org: Organization, reason: str | None) -> Organization:
    """Super Admin rejects the pending request.

    Same rule as approve_upgrade: only a request pending right now, else 409
    NO_PENDING_UPGRADE with nothing written. A rejection leaves the plan, status,
    billing cycle and expiry alone and ends the request: upgrade_status = rejected,
    upgrade_reject_reason = the reason, requested_plan_id cleared (so, as after an
    approval, requested_plan_id is set only while a request is pending). The tenant
    can send a new request straight away. Compare-and-set, so a reject racing an
    approve (or another reject) cannot both apply.
    """
    db.refresh(org)
    requested_plan_id = org.requested_plan_id
    if org.upgrade_status != UpgradeStatus.PENDING.value or requested_plan_id is None:
        raise _no_pending_upgrade("This organization has no pending upgrade request to reject")
    applied = (
        db.query(Organization)
        .filter(
            Organization.id == org.id,
            Organization.upgrade_status == UpgradeStatus.PENDING.value,
            Organization.requested_plan_id == requested_plan_id,
        )
        .update(
            {
                Organization.upgrade_status: UpgradeStatus.REJECTED.value,
                Organization.upgrade_reject_reason: reason,
                Organization.requested_plan_id: None,
            },
            synchronize_session=False,
        )
    )
    if applied != 1:
        db.rollback()
        raise _no_pending_upgrade("This upgrade request has already been decided")
    db.commit()
    db.refresh(org)
    return org


def set_status(db: Session, org: Organization, status: OrganizationStatus) -> Organization:
    """Super Admin manual override (e.g. suspend/reactivate)."""
    org.status = status
    db.commit()
    db.refresh(org)
    return org


def lock_org(db: Session, organization_id: str) -> Organization | None:
    """Row-lock the firm (SELECT ... FOR UPDATE on PostgreSQL; a no-op on SQLite) until
    this transaction ends.

    Used where a per-firm uniqueness rule (warehouse name/code, role name, SKU) is
    checked in code because the database has no case-insensitive unique index for it:
    two requests creating look-alikes at the same moment are serialized, and the second
    one's duplicate check sees the first one's committed row.
    """
    return (
        db.query(Organization)
        .filter(Organization.id == organization_id)
        .options(lazyload("*"))
        .with_for_update(of=Organization)
        .populate_existing()
        .first()
    )
