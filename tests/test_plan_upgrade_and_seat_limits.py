"""Plan upgrade approval and user-seat enforcement.

1. PATCH /superadmin/organizations/{id}/approve-upgrade approves only a request that is
   pending right now. A second approval, or one with nothing pending, is 409
   NO_PENDING_UPGRADE and changes nothing -- it can never leave the org with plan_id NULL.
2. Reactivating a user (PATCH /users/{id}, account_status inactive -> active) takes a seat
   exactly like POST /users: max_users (plan or override) and the employee.staff feature,
   with the same PLAN_LIMIT_REACHED / PLAN_FEATURE_NOT_AVAILABLE errors.
3. Concurrency: two approvals racing apply once; two requests racing for the last seat
   let exactly one through. The seat test needs PostgreSQL (row locks); it is skipped on
   SQLite, which has no SELECT ... FOR UPDATE.
4. One default plan: marking a plan default unmarks the others, and new trials start on it.
"""
import os
import sys
import threading
import uuid

import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from fastapi.testclient import TestClient

from app.core.database import Base, SessionLocal, auto_add_missing_columns, engine
from app.core.security import create_access_token, hash_password
from app.main import app
from app.models import Organization, OrganizationStatus, Plan, User, UserRole
from app.models.organization_override import OrganizationLimitOverride
from app.seed import seed_plans
from app.services import entitlement_service, org_service

Base.metadata.create_all(bind=engine)
auto_add_missing_columns()
with SessionLocal() as _db:
    seed_plans(_db)

client = TestClient(app)
PASSWORD = "Password@123"
IS_SQLITE = engine.dialect.name == "sqlite"


# ------------------------------------------------------------------ helpers


def _plan(max_users: int | None = 1, staff: bool = True, active: bool = True, name: str | None = None) -> Plan:
    db = SessionLocal()
    try:
        plan = Plan(name=name or f"Plan {uuid.uuid4().hex[:8]}", price_monthly=100, price_yearly=1000,
                    max_users=max_users, is_active=active, entitlements={"employee.staff": staff}, features=[])
        db.add(plan)
        db.commit()
        db.refresh(plan)
        return plan
    finally:
        db.close()


def _named_plan(name: str) -> Plan:
    with SessionLocal() as db:
        plan = db.query(Plan).filter(Plan.name == name).first()
        assert plan is not None, name
        return plan


def _org(plan: Plan | None) -> Organization:
    db = SessionLocal()
    try:
        org = Organization(name=f"Org {uuid.uuid4().hex[:8]}", email=f"org_{uuid.uuid4().hex[:8]}@example.com")
        org_service.start_trial(db, org)
        org.plan_id = plan.id if plan is not None else None
        org.status = OrganizationStatus.ACTIVE
        db.add(org)
        db.commit()
        db.refresh(org)
        return org
    finally:
        db.close()


def _user(kind: str, org: Organization | None = None, active: bool = True) -> User:
    role = {"staff": None, "admin": UserRole.ADMIN, "super_admin": UserRole.SUPER_ADMIN}[kind]
    db = SessionLocal()
    try:
        user = User(
            organization_id=org.id if org else None,
            name=f"{kind} {uuid.uuid4().hex[:6]}",
            email=f"{kind}_{uuid.uuid4().hex[:10]}@example.com",
            password_hash=hash_password(PASSWORD),
            role=role,
            system_role=kind,
            is_active=active,
            status="active" if active else "inactive",
        )
        db.add(user)
        db.commit()
        db.refresh(user)
        return user
    finally:
        db.close()


def _auth(user: User) -> dict:
    return {"Authorization": f"Bearer {create_access_token(user.id, user.system_role, user.organization_id)}"}


def _org_row(org_id: str) -> Organization:
    with SessionLocal() as db:
        return db.get(Organization, org_id)


def _active_count(org_id: str) -> int:
    with SessionLocal() as db:
        return db.query(User).filter(User.organization_id == org_id, User.is_active.is_(True)).count()


def _limit_override(org_id: str, value: int | None) -> None:
    with SessionLocal() as db:
        db.add(OrganizationLimitOverride(organization_id=org_id, limit_key="max_users", value=value))
        db.commit()
    entitlement_service.clear_override_cache()


def _set_status(admin: User, user_id: str, account_status: str):
    return client.patch(f"/users/{user_id}", json={"system_preferences": {"account_status": account_status}},
                        headers=_auth(admin))


@pytest.fixture
def sa() -> User:
    return _user("super_admin")


# ------------------------------------------------------------------ 1. approve-upgrade


def _approve(org_id: str, sa: User):
    return client.patch(f"/superadmin/organizations/{org_id}/approve-upgrade", headers=_auth(sa))


def _request(admin: User, plan: Plan, cycle: str = "monthly"):
    r = client.post("/organizations/upgrade-request", json={"requested_plan_id": plan.id, "billing_cycle": cycle},
                    headers=_auth(admin))
    assert r.status_code == 200, r.text
    return r


def test_valid_pending_upgrade_is_applied_once_and_second_approve_is_refused(sa):
    current, target = _plan(), _plan(max_users=5)
    org = _org(current)
    admin = _user("admin", org)
    _request(admin, target, "yearly")
    assert _org_row(org.id).upgrade_status == "pending"

    r = _approve(org.id, sa)
    assert r.status_code == 200, r.text
    row = _org_row(org.id)
    assert row.plan_id == target.id
    assert row.requested_plan_id is None
    assert row.upgrade_status == "approved"
    assert row.status == OrganizationStatus.ACTIVE
    assert row.billing_cycle == "yearly"
    approved_snapshot = (row.plan_id, row.status, row.billing_cycle, row.plan_expires_at, row.upgrade_status)

    again = _approve(org.id, sa)
    assert again.status_code == 409, again.text
    assert again.json()["detail"]["code"] == "NO_PENDING_UPGRADE"
    row = _org_row(org.id)
    assert row.plan_id == target.id  # never NULL
    assert (row.plan_id, row.status, row.billing_cycle, row.plan_expires_at, row.upgrade_status) == approved_snapshot


def test_approve_with_no_request_ever_is_refused_and_changes_nothing(sa):
    current = _plan()
    org = _org(current)
    before = _org_row(org.id)
    r = _approve(org.id, sa)
    assert r.status_code == 409 and r.json()["detail"]["code"] == "NO_PENDING_UPGRADE"
    after = _org_row(org.id)
    assert after.plan_id == current.id
    assert (after.status, after.upgrade_status, after.requested_plan_id, after.trial_ends_at, after.billing_cycle) == \
           (before.status, before.upgrade_status, before.requested_plan_id, before.trial_ends_at, before.billing_cycle)


def test_pending_status_with_null_requested_plan_is_refused(sa):
    current = _plan()
    org = _org(current)
    with SessionLocal() as db:
        row = db.get(Organization, org.id)
        row.upgrade_status = "pending"
        row.requested_plan_id = None
        db.commit()
    r = _approve(org.id, sa)
    assert r.status_code == 409 and r.json()["detail"]["code"] == "NO_PENDING_UPGRADE"
    row = _org_row(org.id)
    assert row.plan_id == current.id and row.upgrade_status == "pending"


def test_requested_plan_without_pending_status_is_refused(sa):
    """A leftover requested_plan_id on a rejected request is not something to approve."""
    current, target = _plan(), _plan()
    org = _org(current)
    admin = _user("admin", org)
    _request(admin, target)
    assert client.patch(f"/superadmin/organizations/{org.id}/reject-upgrade", json={"reason": "no"},
                        headers=_auth(sa)).status_code == 200
    r = _approve(org.id, sa)
    assert r.status_code == 409 and r.json()["detail"]["code"] == "NO_PENDING_UPGRADE"
    assert _org_row(org.id).plan_id == current.id


def test_requested_plan_deactivated_after_request_is_refused(sa):
    current, target = _plan(), _plan()
    org = _org(current)
    admin = _user("admin", org)
    _request(admin, target)
    with SessionLocal() as db:
        db.get(Plan, target.id).is_active = False
        db.commit()
    r = _approve(org.id, sa)
    assert r.status_code == 409 and r.json()["detail"]["code"] == "REQUESTED_PLAN_UNAVAILABLE"
    row = _org_row(org.id)
    assert row.plan_id == current.id and row.requested_plan_id == target.id and row.upgrade_status == "pending"


def test_unknown_org_is_404(sa):
    assert _approve("does-not-exist", sa).status_code == 404


def test_concurrent_approvals_apply_once(sa):
    current, target = _plan(), _plan()
    org = _org(current)
    admin = _user("admin", org)
    _request(admin, target)

    barrier = threading.Barrier(2)
    codes: list[int] = []

    def go():
        barrier.wait()
        codes.append(_approve(org.id, sa).status_code)

    threads = [threading.Thread(target=go) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert sorted(codes) == [200, 409], codes
    row = _org_row(org.id)
    assert row.plan_id == target.id and row.requested_plan_id is None


def test_platform_upgrade_request_flow_still_applies_plan(sa):
    """Sales Manager -> Super Admin flow is separate and unaffected."""
    current, target = _plan(), _plan()
    org = _org(current)
    sm_email = f"sm_{uuid.uuid4().hex[:10]}@example.com"
    r = client.post("/platform/staff", json={"name": "SM", "email": sm_email, "password": PASSWORD,
                                            "role": "sales_manager"}, headers=_auth(sa))
    assert r.status_code == 201, r.text
    tok = client.post("/auth/login", json={"email": sm_email, "password": PASSWORD}).json()["tokens"]["access_token"]
    req = client.post(f"/platform/organizations/{org.id}/upgrade-requests",
                      json={"requested_plan_id": target.id, "reason": "needs more"},
                      headers={"Authorization": f"Bearer {tok}"})
    assert req.status_code == 201, req.text
    ok = client.post(f"/platform/upgrade-requests/{req.json()['id']}/approve", headers=_auth(sa))
    assert ok.status_code == 200, ok.text
    assert _org_row(org.id).plan_id == target.id
    # The tenant-side approve has nothing pending afterwards and leaves the plan alone.
    r = _approve(org.id, sa)
    assert r.status_code == 409 and _org_row(org.id).plan_id == target.id


def test_platform_approval_consumes_matching_tenant_request(sa):
    current, target = _plan(), _plan()
    org = _org(current)
    admin = _user("admin", org)
    _request(admin, target)
    sm_email = f"sm_{uuid.uuid4().hex[:10]}@example.com"
    client.post("/platform/staff", json={"name": "SM", "email": sm_email, "password": PASSWORD,
                                         "role": "sales_manager"}, headers=_auth(sa))
    tok = client.post("/auth/login", json={"email": sm_email, "password": PASSWORD}).json()["tokens"]["access_token"]
    req = client.post(f"/platform/organizations/{org.id}/upgrade-requests",
                      json={"requested_plan_id": target.id, "reason": "x"}, headers={"Authorization": f"Bearer {tok}"})
    assert client.post(f"/platform/upgrade-requests/{req.json()['id']}/approve", headers=_auth(sa)).status_code == 200
    row = _org_row(org.id)
    assert row.plan_id == target.id and row.upgrade_status == "approved" and row.requested_plan_id is None
    assert _approve(org.id, sa).status_code == 409
    assert _org_row(org.id).plan_id == target.id


# ------------------------------------------------------------------ 2. reactivation


def test_basic_one_seat_blocks_reactivation():
    org = _org(_plan(max_users=1))
    admin = _user("admin", org)
    idle = _user("staff", org, active=False)
    assert _active_count(org.id) == 1

    r = _set_status(admin, idle.id, "active")
    assert r.status_code == 403, r.text
    detail = r.json()["detail"]
    assert detail["code"] == "PLAN_LIMIT_REACHED"
    assert detail["limit_key"] == "max_users" and detail["limit"] == 1 and detail["current"] == 1
    assert detail["message"]
    assert _active_count(org.id) == 1
    with SessionLocal() as db:
        assert db.get(User, idle.id).is_active is False


def test_reactivation_error_matches_create_error_shape():
    org = _org(_plan(max_users=1))
    admin = _user("admin", org)
    idle = _user("staff", org, active=False)
    created = client.post("/users", json={"contact_information": {"official_email": f"n_{uuid.uuid4().hex[:8]}@example.com"},
                                          "login_security": {"password": PASSWORD}}, headers=_auth(admin))
    reactivated = _set_status(admin, idle.id, "active")
    assert created.status_code == reactivated.status_code == 403
    assert set(created.json()["detail"]) == set(reactivated.json()["detail"])


def test_pro_five_seats_allows_up_to_limit_then_blocks():
    org = _org(_plan(max_users=5))
    admin = _user("admin", org)
    for _ in range(3):
        _user("staff", org)
    first, second = _user("staff", org, active=False), _user("staff", org, active=False)
    assert _active_count(org.id) == 4

    r = _set_status(admin, first.id, "active")
    assert r.status_code == 200, r.text
    assert r.json()["is_active"] is True
    assert _active_count(org.id) == 5

    r = _set_status(admin, second.id, "active")
    assert r.status_code == 403 and r.json()["detail"]["code"] == "PLAN_LIMIT_REACHED"
    assert r.json()["detail"]["current"] == 5
    assert _active_count(org.id) == 5


def test_active_user_edits_never_hit_the_limit():
    org = _org(_plan(max_users=1))
    admin = _user("admin", org)
    staff = _user("staff", org)  # already over the limit (2 active on a 1-seat plan)
    # active -> active, and a plain profile edit, do not count as taking a seat
    r = _set_status(admin, staff.id, "active")
    assert r.status_code == 200, r.text
    r = client.patch(f"/users/{staff.id}", json={"basic_information": {"first_name": "Renamed"}}, headers=_auth(admin))
    assert r.status_code == 200, r.text
    # active -> inactive is always allowed
    r = _set_status(admin, staff.id, "inactive")
    assert r.status_code == 200 and r.json()["is_active"] is False
    assert _active_count(org.id) == 1
    # an inactive user edited while staying inactive takes no seat either
    r = client.patch(f"/users/{staff.id}", json={"basic_information": {"first_name": "Again"}}, headers=_auth(admin))
    assert r.status_code == 200, r.text
    r = _set_status(admin, staff.id, "inactive")
    assert r.status_code == 200, r.text


def test_enterprise_unlimited_reactivation():
    org = _org(_named_plan("Enterprise"))
    admin = _user("admin", org)
    for _ in range(6):
        _user("staff", org)
    idle = _user("staff", org, active=False)
    r = _set_status(admin, idle.id, "active")
    assert r.status_code == 200, r.text
    assert _active_count(org.id) == 8


def test_limit_override_is_respected():
    org = _org(_plan(max_users=1))
    admin = _user("admin", org)
    _limit_override(org.id, 2)
    a, b = _user("staff", org, active=False), _user("staff", org, active=False)
    assert _set_status(admin, a.id, "active").status_code == 200
    r = _set_status(admin, b.id, "active")
    assert r.status_code == 403 and r.json()["detail"]["limit"] == 2


def test_null_override_means_unlimited():
    org = _org(_plan(max_users=1))
    admin = _user("admin", org)
    _limit_override(org.id, None)
    for _ in range(3):
        idle = _user("staff", org, active=False)
        assert _set_status(admin, idle.id, "active").status_code == 200
    assert _active_count(org.id) == 4


def test_plan_without_employee_staff_cannot_reactivate():
    org = _org(_plan(max_users=10, staff=False))
    admin = _user("admin", org)
    idle = _user("staff", org, active=False)
    r = _set_status(admin, idle.id, "active")
    assert r.status_code == 403 and r.json()["detail"]["code"] == "PLAN_FEATURE_NOT_AVAILABLE"
    assert r.json()["detail"]["feature"] == "employee.staff"
    with SessionLocal() as db:
        assert db.get(User, idle.id).is_active is False


def test_refused_reactivation_writes_nothing_else():
    org = _org(_plan(max_users=1))
    admin = _user("admin", org)
    idle = _user("staff", org, active=False)
    r = client.patch(f"/users/{idle.id}", json={"basic_information": {"first_name": "Changed"},
                                                "system_preferences": {"account_status": "active"}},
                     headers=_auth(admin))
    assert r.status_code == 403
    with SessionLocal() as db:
        row = db.get(User, idle.id)
        assert row.first_name != "Changed" and row.is_active is False and row.status == "inactive"


# ------------------------------------------------------------------ 3. seat race


def _race(n: int, fn) -> list[int]:
    barrier = threading.Barrier(n)
    codes: list[int] = []

    def go(i):
        barrier.wait()
        codes.append(fn(i).status_code)

    threads = [threading.Thread(target=go, args=(i,)) for i in range(n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    return codes


@pytest.mark.skipif(IS_SQLITE, reason="row locks need PostgreSQL")
def test_parallel_reactivations_for_last_seat_let_exactly_one_through():
    org = _org(_plan(max_users=2))
    admin = _user("admin", org)
    idle = [_user("staff", org, active=False) for _ in range(4)]
    codes = _race(4, lambda i: _set_status(admin, idle[i].id, "active"))
    assert sorted(codes) == [200, 403, 403, 403], codes
    assert _active_count(org.id) == 2


@pytest.mark.skipif(IS_SQLITE, reason="row locks need PostgreSQL")
def test_parallel_create_and_reactivate_for_last_seat_let_exactly_one_through():
    org = _org(_plan(max_users=2))
    admin = _user("admin", org)
    idle = [_user("staff", org, active=False) for _ in range(2)]

    def act(i):
        if i < 2:
            return _set_status(admin, idle[i].id, "active")
        return client.post("/users", json={
            "contact_information": {"official_email": f"race_{uuid.uuid4().hex[:10]}@example.com"},
            "login_security": {"password": PASSWORD}}, headers=_auth(admin))

    codes = _race(4, act)
    assert sorted(codes) == [201, 403, 403, 403] or sorted(codes) == [200, 403, 403, 403], codes
    assert _active_count(org.id) == 2


# ------------------------------------------------------------------ 4. default plan


def test_only_one_default_plan_and_new_trials_start_on_it(sa):
    with SessionLocal() as db:
        original = [p.id for p in db.query(Plan).filter(Plan.is_default.is_(True)).all()]
    try:
        a = client.post("/superadmin/plans", json={"name": f"DefA {uuid.uuid4().hex[:6]}", "price_monthly": 1,
                                                   "price_yearly": 10, "is_default": True}, headers=_auth(sa))
        assert a.status_code == 201, a.text
        b = client.post("/superadmin/plans", json={"name": f"DefB {uuid.uuid4().hex[:6]}", "price_monthly": 1,
                                                   "price_yearly": 10}, headers=_auth(sa))
        assert b.status_code == 201, b.text
        with SessionLocal() as db:
            assert [p.id for p in db.query(Plan).filter(Plan.is_default.is_(True)).all()] == [a.json()["id"]]

        r = client.put(f"/superadmin/plans/{b.json()['id']}", json={"is_default": True}, headers=_auth(sa))
        assert r.status_code == 200 and r.json()["is_default"] is True
        with SessionLocal() as db:
            assert [p.id for p in db.query(Plan).filter(Plan.is_default.is_(True)).all()] == [b.json()["id"]]
            org = Organization(name="Trial", email=f"t_{uuid.uuid4().hex[:8]}@example.com")
            org_service.start_trial(db, org)
            assert org.plan_id == b.json()["id"] and org.status == OrganizationStatus.TRIAL

        # Editing something else on a plan never touches the default flag elsewhere.
        r = client.put(f"/superadmin/plans/{a.json()['id']}", json={"price_monthly": 2}, headers=_auth(sa))
        assert r.status_code == 200 and r.json()["is_default"] is False
        with SessionLocal() as db:
            assert db.get(Plan, b.json()["id"]).is_default is True
    finally:
        with SessionLocal() as db:
            db.query(Plan).update({Plan.is_default: False})
            db.query(Plan).filter(Plan.id.in_(original)).update({Plan.is_default: True}, synchronize_session=False)
            db.commit()


def test_no_default_plan_leaves_trial_plan_null():
    with SessionLocal() as db:
        original = [p.id for p in db.query(Plan).filter(Plan.is_default.is_(True)).all()]
        db.query(Plan).update({Plan.is_default: False})
        db.commit()
        try:
            org = Organization(name="Trial", email=f"t_{uuid.uuid4().hex[:8]}@example.com")
            org_service.start_trial(db, org)
            assert org.plan_id is None and org.status == OrganizationStatus.TRIAL
        finally:
            db.query(Plan).filter(Plan.id.in_(original)).update({Plan.is_default: True}, synchronize_session=False)
            db.commit()
