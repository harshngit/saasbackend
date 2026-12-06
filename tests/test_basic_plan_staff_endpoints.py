"""Basic plan (no employee.staff feature): Employee Management (staff list, another user's
record and edit) answers 403 PLAN_FEATURE_NOT_AVAILABLE -- the same code as the Roles
endpoints. Login, your own profile (/auth/me, change-password, editing your own record) and the
shared pickers (/users/assignable for follow-ups, /users/options) keep working; Pro /
Enterprise are unchanged. The gate already existed (users._require_staff_feature); this file
locks the whole Basic / Pro / Enterprise x Admin / staff matrix."""
import os
import sys
import uuid

import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from fastapi.testclient import TestClient  # noqa: E402

from app.core.database import Base, SessionLocal, auto_add_missing_columns, engine  # noqa: E402
from app.core.security import create_access_token, hash_password  # noqa: E402
from app.main import app  # noqa: E402
from app.models import Organization, OrganizationStatus, Plan, Role, User, UserRole  # noqa: E402
from app.seed import seed_plans  # noqa: E402
from app.services import org_service, role_service  # noqa: E402

Base.metadata.create_all(bind=engine)
auto_add_missing_columns()
with SessionLocal() as _db:
    seed_plans(_db)

client = TestClient(app)
PW = "Password@123"
FEATURE = "PLAN_FEATURE_NOT_AVAILABLE"


def _firm(plan: str) -> dict:
    """A firm on `plan` with an admin and a Sales Officer (staff can exist on Basic after a
    downgrade). Users are written directly: POST /users itself is plan-gated."""
    with SessionLocal() as db:
        org = Organization(name=f"Firm {uuid.uuid4().hex[:6]}", email=f"o_{uuid.uuid4().hex[:8]}@example.com")
        org_service.start_trial(db, org)
        org.plan_id = db.query(Plan).filter(Plan.name == plan).first().id
        org.status = OrganizationStatus.ACTIVE
        db.add(org)
        db.flush()
        role_service.seed_default_roles(db, org.id)
        sales_role = db.query(Role).filter(Role.organization_id == org.id, Role.name == "Sales Officer").one()
        out = {"plan": plan}
        for key, system_role, role, role_id in (("admin", "admin", UserRole.ADMIN, None),
                                               ("staff", "staff", UserRole.SALES_OFFICER, sales_role.id)):
            email = f"{key}_{uuid.uuid4().hex[:8]}@example.com"
            u = User(organization_id=org.id, name=key.title(), email=email, password_hash=hash_password(PW),
                     role=role, system_role=system_role, role_id=role_id, is_active=True, status="active")
            db.add(u)
            db.flush()
            out[key] = {"id": u.id, "email": email,
                        "h": {"Authorization": f"Bearer {create_access_token(u.id, system_role, org.id)}"}}
        db.commit()
    return out


def _is_feature_403(r) -> bool:  # noqa: ANN001
    return r.status_code == 403 and isinstance(r.json().get("detail"), dict) and r.json()["detail"]["code"] == FEATURE


@pytest.mark.parametrize("plan", ["Basic", "Pro", "Enterprise"])
def test_admin_matrix(plan):
    f = _firm(plan)
    a, s = f["admin"], f["staff"]
    gated = plan == "Basic"
    calls = {
        "list staff": client.get("/users", headers=a["h"]),
        "another user's record": client.get(f"/users/{s['id']}", headers=a["h"]),
        "edit another user": client.patch(f"/users/{s['id']}", json={"designation": "Lead"}, headers=a["h"]),
    }
    for name, r in calls.items():
        if gated:
            assert _is_feature_403(r), (plan, name, r.status_code, r.text)
        else:
            assert r.status_code == 200, (plan, name, r.text)
    # never gated: own record, shared pickers, auth
    assert client.get("/users/assignable", headers=a["h"]).status_code == 200
    assert client.patch(f"/users/{a['id']}", json={"designation": "Owner"}, headers=a["h"]).status_code == 200
    assert client.get("/users/options", headers=a["h"]).status_code == 200
    assert client.get("/auth/me", headers=a["h"]).status_code == 200
    login = client.post("/auth/login", json={"email": a["email"], "password": PW})
    assert login.status_code == 200, login.text
    r = client.post("/auth/change-password", json={"current_password": PW, "new_password": "NewPassword@456"},
                    headers=a["h"])
    assert r.status_code == 200, r.text
    # Roles keep their existing gate (same code on Basic)
    roles = client.get("/roles", headers=a["h"])
    assert _is_feature_403(roles) if gated else roles.status_code == 200


@pytest.mark.parametrize("plan", ["Basic", "Pro", "Enterprise"])
def test_staff_matrix(plan):
    f = _firm(plan)
    s = f["staff"]
    assert client.get("/users", headers=s["h"]).status_code == 403          # admin-only on every plan
    r = client.get("/users/assignable", headers=s["h"])                       # follow-up picker: every plan
    assert r.status_code == 200, (plan, r.text)
    assert client.get("/auth/me", headers=s["h"]).status_code == 200
    login = client.post("/auth/login", json={"email": s["email"], "password": PW})
    assert login.status_code == 200, login.text
