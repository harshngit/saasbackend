"""Launch hardening: locked-org writes, employee.staff gating, tenant upgrade requests
for the Super Admin, the reject-upgrade guard, and Balance Sheet per plan.

1. A locked organization cannot write tenant data through roles, teams, theme,
   company settings, payment-gateway settings or file upload, but can still sign in,
   read, send an upgrade request, start a Razorpay payment and attach files to a
   support ticket (POST /files/upload?purpose=support).
2. Employee Management (GET /users, GET/PATCH/DELETE /users/{id}, ...) needs
   employee.staff -- except the admin's own record. /users/assignable and
   /users/options stay open (other modules' pickers).
3. GET /superadmin/organization-upgrade-requests and
   GET /superadmin/organizations/{id}/upgrade-request show tenant requests; approve /
   reject decide them. Reject without a pending request is 409 NO_PENDING_UPGRADE.
4. report.balance_sheet: Basic false, Pro and Enterprise true.
"""
import os
import sys
import uuid

import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from fastapi.testclient import TestClient

from app.core.config import settings
from app.core.database import Base, SessionLocal, auto_add_missing_columns, engine
from app.core.security import create_access_token, hash_password
from app.main import app
from app.models import Organization, OrganizationStatus, Plan, User, UserRole
from app.seed import seed_plans
from app.services import billing_service, entitlement_service, org_service

Base.metadata.create_all(bind=engine)
auto_add_missing_columns()
with SessionLocal() as _db:
    seed_plans(_db)

client = TestClient(app)
PASSWORD = "Password@123"
LOCKED_DETAIL = "Your trial has expired. Please upgrade your plan to continue."
PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64


# ------------------------------------------------------------------ helpers


def _named_plan(name: str) -> Plan:
    with SessionLocal() as db:
        plan = db.query(Plan).filter(Plan.name == name).first()
        assert plan is not None, name
        return plan


def _plan(max_users: int | None = 10, staff: bool = True, **extra) -> Plan:
    with SessionLocal() as db:
        ent = {"employee.staff": staff, "employee.roles_permissions": True, "settings.appearance": True}
        ent.update(extra)
        plan = Plan(name=f"Plan {uuid.uuid4().hex[:8]}", price_monthly=100, price_yearly=1000,
                    max_users=max_users, is_active=True, entitlements=ent, features=[])
        db.add(plan)
        db.commit()
        db.refresh(plan)
        return plan


def _org(plan: Plan | None, status: OrganizationStatus = OrganizationStatus.ACTIVE) -> Organization:
    with SessionLocal() as db:
        org = Organization(name=f"Org {uuid.uuid4().hex[:8]}", email=f"org_{uuid.uuid4().hex[:8]}@example.com")
        org_service.start_trial(db, org)
        org.plan_id = plan.id if plan is not None else None
        org.status = status
        db.add(org)
        db.commit()
        db.refresh(org)
        return org


def _user(kind: str, org: Organization | None = None, active: bool = True) -> User:
    role = {"staff": None, "admin": UserRole.ADMIN, "super_admin": UserRole.SUPER_ADMIN}[kind]
    with SessionLocal() as db:
        user = User(
            organization_id=org.id if org else None,
            name=f"{kind} {uuid.uuid4().hex[:6]}",
            email=f"{kind}_{uuid.uuid4().hex[:10]}@example.com",
            password_hash=hash_password(PASSWORD),
            role=role, system_role=kind, is_active=active,
            status="active" if active else "inactive",
        )
        db.add(user)
        db.commit()
        db.refresh(user)
        return user


def _auth(user: User) -> dict:
    return {"Authorization": f"Bearer {create_access_token(user.id, user.system_role, user.organization_id)}"}


def _org_row(org_id: str) -> Organization:
    with SessionLocal() as db:
        return db.get(Organization, org_id)


def _is_locked(r) -> bool:
    return r.status_code == 403 and r.json().get("detail") == LOCKED_DETAIL


@pytest.fixture
def sa() -> User:
    return _user("super_admin")


@pytest.fixture
def locked():
    org = _org(_plan(), OrganizationStatus.LOCKED)
    admin = _user("admin", org)
    staff = _user("staff", org)
    return org, admin, staff


# ------------------------------------------------------------------ 1. locked org


def test_locked_org_cannot_create_roles(locked):
    _, admin, _ = locked
    r = client.post("/roles", json={"name": "Nope"}, headers=_auth(admin))
    assert _is_locked(r), r.text


def test_locked_org_cannot_create_teams(locked):
    _, admin, staff = locked
    r = client.post("/teams", json={"name": "Nope", "manager_id": staff.id}, headers=_auth(admin))
    assert _is_locked(r), r.text


def test_locked_org_cannot_change_theme(locked):
    _, admin, _ = locked
    assert _is_locked(client.patch("/organization/theme", json={"mode": "dark"}, headers=_auth(admin)))
    assert _is_locked(client.post("/organization/theme/reset", headers=_auth(admin)))


def test_locked_org_cannot_change_company_or_payment_settings(locked):
    _, admin, _ = locked
    h = _auth(admin)
    assert _is_locked(client.put("/settings/payment-gateway",
                                 json={"key_id": "rzp_test_x", "key_secret": "y"}, headers=h))
    assert _is_locked(client.delete("/settings/payment-gateway", headers=h))
    assert _is_locked(client.patch("/invoice-settings", json={}, headers=h))
    assert _is_locked(client.put("/organizations/settings", json={"name": "Renamed"}, headers=h))


def test_locked_org_cannot_upload_files_except_support_attachments(locked):
    _, admin, _ = locked
    h = _auth(admin)
    r = client.post("/files/upload", files={"file": ("a.png", PNG, "image/png")}, headers=h)
    assert _is_locked(r), r.text
    r = client.post("/files/upload", params={"purpose": "support"},
                    files={"file": ("a.png", PNG, "image/png")}, headers=h)
    assert r.status_code == 201, r.text
    r = client.post("/files/upload", params={"purpose": "support"},
                    files={"file": ("a.txt", b"hello", "text/plain")}, headers=h)
    assert r.status_code == 400, r.text


def test_locked_org_can_still_request_upgrade_and_read(locked):
    org, admin, _ = locked
    h = _auth(admin)
    r = client.post("/organizations/upgrade-request",
                    json={"requested_plan_id": _named_plan("Pro").id, "billing_cycle": "monthly"}, headers=h)
    assert r.status_code == 200, r.text
    assert _org_row(org.id).upgrade_status == "pending"
    for path in ("/auth/me", "/plans", "/organization/theme", "/customers"):
        r = client.get(path, headers=h)
        assert r.status_code == 200, (path, r.text)


def test_locked_org_can_start_razorpay_payment(locked, monkeypatch):
    _, admin, _ = locked
    monkeypatch.setattr(settings, "razorpay_key_id", "rzp_test_fake_key_id")
    monkeypatch.setattr(settings, "razorpay_key_secret", "fake_key_secret")
    monkeypatch.setattr(settings, "razorpay_webhook_secret", "fake_webhook_secret")

    class _Orders:
        def create(self, data):
            return {"id": f"order_{data['receipt']}", "amount": data["amount"], "currency": data["currency"],
                    "receipt": data["receipt"], "status": "created"}

    class _Client:
        order = _Orders()

    monkeypatch.setattr(billing_service, "_client", lambda: _Client())
    r = client.post("/billing/razorpay/order", json={"plan_id": _named_plan("Pro").id, "billing_cycle": "monthly"},
                    headers=_auth(admin))
    assert r.status_code == 200, r.text


def test_unlocked_org_writes_still_work():
    org = _org(_plan())
    admin = _user("admin", org)
    staff = _user("staff", org)
    h = _auth(admin)
    assert client.post("/teams", json={"name": "Team A", "manager_id": staff.id}, headers=h).status_code == 201
    assert client.post("/roles", json={"name": f"Role {uuid.uuid4().hex[:6]}"}, headers=h).status_code == 201
    assert client.patch("/organization/theme", json={"mode": "dark"}, headers=h).status_code == 200
    assert client.post("/files/upload", files={"file": ("a.png", PNG, "image/png")}, headers=h).status_code == 201


# ------------------------------------------------------------------ 2. employee.staff


def _feature_denied(r) -> bool:
    return (r.status_code == 403 and isinstance(r.json().get("detail"), dict)
            and r.json()["detail"].get("code") == "PLAN_FEATURE_NOT_AVAILABLE"
            and r.json()["detail"].get("feature") == "employee.staff")


def test_basic_plan_cannot_manage_employees():
    org = _org(_named_plan("Basic"))
    admin = _user("admin", org)
    other = _user("staff", org, active=False)
    h = _auth(admin)
    assert _feature_denied(client.get("/users", headers=h))
    assert _feature_denied(client.get(f"/users/{other.id}", headers=h))
    assert _feature_denied(client.get(f"/users/{other.id}/overview", headers=h))
    assert _feature_denied(client.patch(f"/users/{other.id}", json={"basic_information": {"first_name": "X"}}, headers=h))
    assert _feature_denied(client.patch(f"/users/{other.id}",
                                        json={"system_preferences": {"account_status": "active"}}, headers=h))
    assert _feature_denied(client.post(f"/users/{other.id}/reset-password",
                                       json={"new_password": "Another@1234"}, headers=h))
    assert _feature_denied(client.delete(f"/users/{other.id}", headers=h))
    with SessionLocal() as db:
        row = db.get(User, other.id)
        assert row is not None and row.is_active is False and row.first_name != "X"
    # POST /users stays blocked (the 1-seat limit answers first on Basic).
    r = client.post("/users", json={"contact_information": {"official_email": f"n_{uuid.uuid4().hex[:8]}@example.com"},
                                    "login_security": {"password": PASSWORD}}, headers=h)
    assert r.status_code == 403 and r.json()["detail"]["code"] in ("PLAN_LIMIT_REACHED", "PLAN_FEATURE_NOT_AVAILABLE")


def test_no_staff_feature_with_free_seats_blocks_create_too():
    org = _org(_plan(max_users=10, staff=False))
    admin = _user("admin", org)
    r = client.post("/users", json={"contact_information": {"official_email": f"n_{uuid.uuid4().hex[:8]}@example.com"},
                                    "login_security": {"password": PASSWORD}}, headers=_auth(admin))
    assert _feature_denied(r), r.text


def test_basic_admin_keeps_own_profile_and_shared_pickers():
    org = _org(_named_plan("Basic"))
    admin = _user("admin", org)
    h = _auth(admin)
    assert client.get("/auth/me", headers=h).status_code == 200
    assert client.get(f"/users/{admin.id}", headers=h).status_code == 200
    r = client.patch(f"/users/{admin.id}", json={"basic_information": {"first_name": "Me"}}, headers=h)
    assert r.status_code == 200, r.text
    # Pickers owned by other modules (follow-ups, report filters) are not Employee Management.
    assert client.get("/users/assignable", headers=h).status_code == 200
    assert client.get("/users/options", headers=h).status_code == 200


def test_other_firm_user_is_still_404_not_403():
    org = _org(_named_plan("Basic"))
    admin = _user("admin", org)
    stranger = _user("staff", _org(_named_plan("Pro")))
    assert client.get(f"/users/{stranger.id}", headers=_auth(admin)).status_code == 404


def test_pro_plan_manages_employees():
    org = _org(_named_plan("Pro"))
    admin = _user("admin", org)
    other = _user("staff", org)
    h = _auth(admin)
    assert client.get("/users", headers=h).status_code == 200
    assert client.get(f"/users/{other.id}", headers=h).status_code == 200
    r = client.patch(f"/users/{other.id}", json={"system_preferences": {"account_status": "inactive"}}, headers=h)
    assert r.status_code == 200 and r.json()["is_active"] is False


# ------------------------------------------------------------------ 3-5. manual upgrade


def _request(admin: User, plan: Plan, cycle: str = "monthly"):
    r = client.post("/organizations/upgrade-request", json={"requested_plan_id": plan.id, "billing_cycle": cycle},
                    headers=_auth(admin))
    assert r.status_code == 200, r.text


def _listed(sa: User, org: Organization, status: str = "pending") -> list[dict]:
    r = client.get("/superadmin/organization-upgrade-requests", params={"status": status, "search": org.name},
                   headers=_auth(sa))
    assert r.status_code == 200, r.text
    return [i for i in r.json()["items"] if i["organization_id"] == org.id]


def test_tenant_request_is_visible_to_super_admin_and_approvable(sa):
    basic, pro = _named_plan("Basic"), _named_plan("Pro")
    org = _org(basic)
    admin = _user("admin", org)
    _request(admin, pro, "yearly")

    items = _listed(sa, org)
    assert len(items) == 1
    item = items[0]
    assert item["organization"]["name"] == org.name
    assert item["current_plan"]["id"] == basic.id and item["requested_plan"]["id"] == pro.id
    assert item["billing_cycle"] == "yearly" and item["upgrade_status"] == "pending"
    assert item["requested_at"] is not None and item["organization_status"] == "active"
    detail = client.get(f"/superadmin/organizations/{org.id}/upgrade-request", headers=_auth(sa)).json()
    assert detail["requested_plan"]["id"] == pro.id

    r = client.patch(f"/superadmin/organizations/{org.id}/approve-upgrade", headers=_auth(sa))
    assert r.status_code == 200, r.text
    assert _listed(sa, org) == []
    approved = _listed(sa, org, "approved")
    assert len(approved) == 1 and approved[0]["current_plan"]["id"] == pro.id and approved[0]["requested_plan"] is None
    assert _org_row(org.id).plan_id == pro.id


def test_reject_is_coherent_and_tenant_can_request_again(sa):
    basic, pro = _named_plan("Basic"), _named_plan("Pro")
    org = _org(basic)
    admin = _user("admin", org)
    _request(admin, pro)
    before = _org_row(org.id)

    r = client.patch(f"/superadmin/organizations/{org.id}/reject-upgrade", json={"reason": "Pay online"},
                     headers=_auth(sa))
    assert r.status_code == 200, r.text
    row = _org_row(org.id)
    assert row.upgrade_status == "rejected" and row.upgrade_reject_reason == "Pay online"
    assert row.requested_plan_id is None
    assert (row.plan_id, row.status, row.billing_cycle, row.plan_expires_at, row.trial_ends_at) == \
           (before.plan_id, before.status, before.billing_cycle, before.plan_expires_at, before.trial_ends_at)
    assert _listed(sa, org) == [] and len(_listed(sa, org, "rejected")) == 1

    # Neither decision is possible any more.
    for action in ("approve-upgrade", "reject-upgrade"):
        again = client.patch(f"/superadmin/organizations/{org.id}/{action}", json={}, headers=_auth(sa))
        assert again.status_code == 409 and again.json()["detail"]["code"] == "NO_PENDING_UPGRADE"
    assert _org_row(org.id).plan_id == basic.id

    _request(admin, pro)
    row = _org_row(org.id)
    assert row.upgrade_status == "pending" and row.requested_plan_id == pro.id and row.upgrade_reject_reason is None
    assert client.patch(f"/superadmin/organizations/{org.id}/approve-upgrade", headers=_auth(sa)).status_code == 200
    assert _org_row(org.id).plan_id == pro.id


def test_reject_without_pending_changes_nothing(sa):
    basic = _named_plan("Basic")
    org = _org(basic)
    before = _org_row(org.id)
    r = client.patch(f"/superadmin/organizations/{org.id}/reject-upgrade", json={"reason": "x"}, headers=_auth(sa))
    assert r.status_code == 409 and r.json()["detail"]["code"] == "NO_PENDING_UPGRADE"
    after = _org_row(org.id)
    assert (after.plan_id, after.status, after.billing_cycle, after.plan_expires_at, after.requested_plan_id,
            after.upgrade_status, after.upgrade_reject_reason) == \
           (before.plan_id, before.status, before.billing_cycle, before.plan_expires_at, before.requested_plan_id,
            before.upgrade_status, before.upgrade_reject_reason)
    r = client.patch(f"/superadmin/organizations/{org.id}/approve-upgrade", headers=_auth(sa))
    assert r.status_code == 409 and _org_row(org.id).plan_id == basic.id


def test_upgrade_request_reads_are_super_admin_only():
    org = _org(_named_plan("Basic"))
    admin = _user("admin", org)
    assert client.get("/superadmin/organization-upgrade-requests", headers=_auth(admin)).status_code == 403
    assert client.get(f"/superadmin/organizations/{org.id}/upgrade-request", headers=_auth(admin)).status_code == 403


# ------------------------------------------------------------------ 6. balance sheet


@pytest.mark.parametrize("plan_name,expected", [("Basic", False), ("Pro", True), ("Enterprise", True)])
def test_balance_sheet_entitlement_per_plan(plan_name, expected):
    org = _org(_named_plan(plan_name))
    with SessionLocal() as db:
        assert entitlement_service.has_entitlement(db, db.get(Organization, org.id), "report.balance_sheet") is expected
    admin = _user("admin", org)
    r = client.get("/reports/balance-sheet", headers=_auth(admin))
    denied = r.status_code == 403 and isinstance(r.json().get("detail"), dict) \
        and r.json()["detail"].get("code") == "PLAN_FEATURE_NOT_AVAILABLE"
    assert denied is (not expected), r.text
