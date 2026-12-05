"""Final plan decision: Basic 1 user / no Balance Sheet; Pro 5 users / Balance Sheet;
Enterprise Balance Sheet. Plan enforcement and role permissions keep applying."""
import os
import sys
import uuid

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from fastapi.testclient import TestClient  # noqa: E402

from app.core.database import Base, SessionLocal, engine  # noqa: E402
from app.core.entitlements import default_entitlements_for_plan, default_limits_for_plan  # noqa: E402
from app.core.security import hash_password  # noqa: E402
from app.main import app  # noqa: E402
from app.models import Organization, Plan, Role, User  # noqa: E402
from app.models.enums import UserRole  # noqa: E402
from app.seed import _DEFAULT_PLANS, seed_plans  # noqa: E402
from app.services import entitlement_service  # noqa: E402

Base.metadata.create_all(bind=engine)
with SessionLocal() as _s:
    seed_plans(_s)

c = TestClient(app)
PW = "Password123!"


def _org(plan: str):
    r = c.post("/auth/register", json={"organization_name": f"PL {uuid.uuid4().hex[:6]}", "admin_name": "A",
               "email": f"pl_{uuid.uuid4().hex[:10]}@example.com", "password": PW, "role": "admin"})
    assert r.status_code == 201, r.text
    auth = {"Authorization": f"Bearer {r.json()['tokens']['access_token']}"}
    org_id = c.get("/auth/me", headers=auth).json()["organization_id"]
    with SessionLocal() as s:
        s.query(Organization).filter(Organization.id == org_id).update(
            {"plan_id": s.query(Plan).filter(Plan.name == plan).one().id})
        s.commit()
    return org_id, auth


def _add_user(auth):  # noqa: ANN202
    return c.post("/users", json={"name": "S", "email": f"u_{uuid.uuid4().hex[:8]}@example.com", "password": PW,
                                  "role": "sales_officer"}, headers=auth)


def _limit_reached(r) -> bool:  # noqa: ANN001
    return r.status_code == 403 and r.json()["detail"]["code"] == "PLAN_LIMIT_REACHED"


# ------------------------------------------------------------------ source-of-truth values

def test_code_defaults_and_seed_catalog():
    assert default_limits_for_plan("Basic")["max_users"] == 1
    assert default_limits_for_plan("Pro")["max_users"] == 5
    assert default_entitlements_for_plan("Basic")["report.balance_sheet"] is False
    assert default_entitlements_for_plan("Pro")["report.balance_sheet"] is True
    assert default_entitlements_for_plan("Enterprise")["report.balance_sheet"] is True
    seeded = {p["name"]: p for p in _DEFAULT_PLANS}
    assert seeded["Basic"]["max_users"] == 1 and seeded["Pro"]["max_users"] == 5
    assert seeded["Basic"]["entitlements"]["report.balance_sheet"] is False
    assert seeded["Pro"]["entitlements"]["report.balance_sheet"] is True
    assert seeded["Enterprise"]["entitlements"]["report.balance_sheet"] is True


def test_seeded_plan_rows_resolve_to_the_decision():
    with SessionLocal() as s:
        plans = {p.name: p for p in s.query(Plan).all()}
        assert plans["Basic"].max_users == 1 and plans["Pro"].max_users == 5
        for name, want in (("Basic", False), ("Pro", True), ("Enterprise", True)):
            org = Organization(name=f"X {uuid.uuid4().hex[:6]}", plan_id=plans[name].id)
            s.add(org)
            s.flush()
            assert entitlement_service.has_entitlement(s, org, "report.balance_sheet") is want, name
        s.rollback()


# ------------------------------------------------------------------ user limits

def test_basic_second_user_blocked():
    _, admin = _org("Basic")
    assert _limit_reached(_add_user(admin))


def test_pro_allows_five_users_blocks_sixth_and_reactivation():
    org_id, admin = _org("Pro")
    ids = []
    for _ in range(4):                                   # admin + 4 = 5 active users
        r = _add_user(admin)
        assert r.status_code == 201, r.text
        ids.append(r.json()["id"])
    r = _add_user(admin)                                 # 6th
    assert _limit_reached(r) and r.json()["detail"]["limit"] == 5
    # Free a seat, fill it, then reactivating the first one would be the 6th: blocked.
    assert c.patch(f"/users/{ids[0]}", json={"status": "inactive"}, headers=admin).status_code == 200
    assert _add_user(admin).status_code == 201
    assert _limit_reached(c.patch(f"/users/{ids[0]}", json={"status": "active"}, headers=admin))
    with SessionLocal() as s:
        assert s.query(User).filter(User.organization_id == org_id, User.is_active.is_(True)).count() == 5


# ------------------------------------------------------------------ balance sheet

def test_balance_sheet_by_plan():
    for plan, allowed in (("Basic", False), ("Pro", True), ("Enterprise", True)):
        _, admin = _org(plan)
        r = c.get("/reports/balance-sheet", headers=admin)
        if allowed:
            assert r.status_code == 200, (plan, r.text)
        else:
            assert r.status_code == 403 and r.json()["detail"]["code"] == "PLAN_FEATURE_NOT_AVAILABLE", (plan, r.text)


def test_role_permission_still_applies_on_pro():
    org_id, _ = _org("Pro")
    with SessionLocal() as s:
        role = Role(organization_id=org_id, name=f"NoReports {uuid.uuid4().hex[:4]}", permissions={"orders": {"view": True}})
        s.add(role)
        s.flush()
        email = f"nr_{uuid.uuid4().hex[:8]}@example.com"
        s.add(User(email=email, name="NR", organization_id=org_id, system_role="staff", role=UserRole.ACCOUNTANT,
                   role_id=role.id, password_hash=hash_password(PW), is_active=True))
        s.commit()
    token = c.post("/auth/login", json={"email": email, "password": PW}).json()["tokens"]["access_token"]
    r = c.get("/reports/balance-sheet", headers={"Authorization": f"Bearer {token}"})
    assert r.status_code == 403, r.text                  # plan allows it; the role does not
