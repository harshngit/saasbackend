"""Staff roles, as reported during onboarding (Dec 2026):

1. A newly created custom role must be offered when editing a staff member.
2. Staff detail must return the role's id and name (not blank), for default and custom roles.
3. Creating a role from a reference role (Sales Officer / Delivery Partner / Accountant)
   must copy that role's permissions; a role created without a reference is unchanged.

Fresh SQLite DB, firm on Enterprise (Roles + Employees features on).
"""
import os
import sys
import uuid

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from app.core.database import Base, SessionLocal, auto_add_missing_columns, engine  # noqa: E402
from app.core.security import create_access_token, hash_password  # noqa: E402
from app.main import app  # noqa: E402
from app.models import Organization, OrganizationStatus, Plan, User, UserRole  # noqa: E402
from app.seed import seed_plans  # noqa: E402
from app.services import org_service, role_service  # noqa: E402

Base.metadata.create_all(bind=engine)
auto_add_missing_columns()
with SessionLocal() as _db:
    seed_plans(_db)

client = TestClient(app)
DEFAULTS = ("Sales Officer", "Delivery Partner", "Accountant")


def _firm() -> dict:
    with SessionLocal() as db:
        org = Organization(name=f"Firm {uuid.uuid4().hex[:6]}", email=f"o_{uuid.uuid4().hex[:8]}@example.com")
        org_service.start_trial(db, org)
        org.plan_id = db.query(Plan).filter(Plan.name == "Enterprise").first().id
        org.status = OrganizationStatus.ACTIVE
        db.add(org)
        db.flush()
        role_service.seed_default_roles(db, org.id)
        admin = User(organization_id=org.id, name="Admin", email=f"a_{uuid.uuid4().hex[:8]}@example.com",
                     password_hash=hash_password("Password@123"), role=UserRole.ADMIN, system_role="admin",
                     is_active=True, status="active")
        db.add(admin)
        db.commit()
        return {"org_id": org.id, "h": {"Authorization": f"Bearer {create_access_token(admin.id, 'admin', org.id)}"}}


@pytest.fixture()
def firm() -> dict:
    return _firm()


def _roles(h) -> dict:
    r = client.get("/roles", headers=h)
    assert r.status_code == 200, r.text
    return {role["name"]: role for role in r.json()}


def _create_staff(h, **role_fields) -> dict:
    r = client.post("/users", headers=h, json={
        "name": f"Staff {uuid.uuid4().hex[:4]}",
        "contact_information": {"official_email": f"s_{uuid.uuid4().hex[:8]}@example.com"},
        "login_security": {"password": "Password@123"},
        **role_fields,
    })
    assert r.status_code == 201, r.text
    return r.json()


# --- 1. the custom role is an option on the staff edit page -------------------------------

def test_custom_role_is_listed_with_the_defaults_and_assignable_on_edit(firm):
    h = firm["h"]
    created = client.post("/roles", headers=h, json={"name": "Sales Person", "workspace": "sales"})
    assert created.status_code == 201, created.text
    roles = _roles(h)
    assert set(DEFAULTS) | {"Sales Person"} <= set(roles)  # the edit page's role options

    staff = _create_staff(h, role="Sales Officer")
    r = client.patch(f"/users/{staff['id']}", headers=h,
                     json={"employment_information": {"role_id": roles["Sales Person"]["id"]}})
    assert r.status_code == 200, r.text
    assert r.json()["employment_information"]["role_id"] == roles["Sales Person"]["id"]


# --- 2. staff detail returns the role's id and name ----------------------------------------

@pytest.mark.parametrize("role_name", ["Sales Officer", "Sales Person"])
@pytest.mark.parametrize("sent_as", ["name", "id"])
def test_staff_detail_returns_role_id_and_name(firm, role_name, sent_as):
    h = firm["h"]
    if role_name not in DEFAULTS:
        assert client.post("/roles", headers=h, json={"name": role_name}).status_code == 201
    role = _roles(h)[role_name]
    body = ({"role": role_name} if sent_as == "name"
            else {"employment_information": {"role_id": role["id"]}})
    staff = _create_staff(h, **body)

    detail = client.get(f"/users/{staff['id']}", headers=h)
    assert detail.status_code == 200, detail.text
    emp = detail.json()["employment_information"]
    assert emp["role_id"] == role["id"]
    assert emp["role_detail"]["id"] == role["id"]
    assert emp["role_detail"]["name"] == role_name

    rows = client.get("/users", headers=h, params={"page_size": 100}).json()["items"]
    row = next(x for x in rows if x["id"] == staff["id"])
    assert row["role_id"] == role["id"] and row["role_detail"]["name"] == role_name


# --- 3. create a role from a reference role ------------------------------------------------

@pytest.mark.parametrize("reference", DEFAULTS)
def test_role_from_reference_copies_permissions(firm, reference):
    h = firm["h"]
    ref = _roles(h)[reference]
    assert ref["permissions"]  # the default mapping is not empty
    r = client.post("/roles", headers=h, json={"name": f"From {reference}", "reference_role_id": ref["id"]})
    assert r.status_code == 201, r.text
    new = r.json()
    assert new["permissions"] == ref["permissions"]
    assert new["workspace"] == ref["workspace"]
    assert new["data_scope"] == ref["data_scope"]
    assert new["is_default"] is False and new["id"] != ref["id"]
    assert client.get(f"/roles/{new['id']}", headers=h).json()["permissions"] == ref["permissions"]


def test_reference_role_with_empty_permissions_still_copies(firm):
    h = firm["h"]
    ref = _roles(h)["Delivery Partner"]
    r = client.post("/roles", headers=h,
                    json={"name": "Driver", "reference_role_id": ref["id"], "permissions": {}})
    assert r.status_code == 201 and r.json()["permissions"] == ref["permissions"]


def test_explicit_fields_win_over_the_reference(firm):
    h = firm["h"]
    ref = _roles(h)["Sales Officer"]
    mine = {"leads": {"view": True}}
    r = client.post("/roles", headers=h, json={
        "name": "Lead Viewer", "reference_role_id": ref["id"],
        "permissions": mine, "workspace": "accounts", "data_scope": "all",
    })
    assert r.status_code == 201, r.text
    body = r.json()
    assert list(body["permissions"]) == ["leads"] and body["permissions"]["leads"]["view"] is True
    assert body["workspace"] == "accounts" and body["data_scope"] == "all"


def test_copy_is_independent_of_the_reference(firm):
    h = firm["h"]
    ref = _roles(h)["Accountant"]
    new = client.post("/roles", headers=h, json={"name": "Finance", "reference_role_id": ref["id"]}).json()
    client.patch(f"/roles/{ref['id']}", headers=h, json={"permissions": {"dashboard": {"view": True}}})
    assert client.get(f"/roles/{new['id']}", headers=h).json()["permissions"] == ref["permissions"]


def test_reference_from_another_firm_or_unknown_is_400(firm):
    h = firm["h"]
    other = _roles(_firm()["h"])["Sales Officer"]
    for bad in (other["id"], str(uuid.uuid4())):
        r = client.post("/roles", headers=h, json={"name": f"Bad {bad[:6]}", "reference_role_id": bad})
        assert r.status_code == 400, r.text
    assert not any(name.startswith("Bad ") for name in _roles(h))


def test_role_without_reference_is_unchanged(firm):
    h = firm["h"]
    empty = client.post("/roles", headers=h, json={"name": "Blank"})
    assert empty.status_code == 201
    assert empty.json()["permissions"] == {} and empty.json()["workspace"] is None
    assert empty.json()["data_scope"] == "all"
    given = client.post("/roles", headers=h, json={"name": "Given", "permissions": {"orders": {"view": True}}})
    assert given.status_code == 201
    assert list(given.json()["permissions"]) == ["sales_orders"]
