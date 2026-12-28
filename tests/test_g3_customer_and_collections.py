"""G3: customer detail image link, Customer Type / Category list, collection links.

1. GET /customers/{id}: basic_information.profile_image_id stays as stored;
   basic_information.profile_image_url is a working link (normalize_file_url).
   A customer saved with a Customer Type no longer in the list still opens.
2. GET /customers/types serves the one Type list (the one validation uses) and the
   Category suggestions; Category is a separate free-text field.
3. Collection detail / list return payment_proof_url as a working link.
"""
import os
import sys
import uuid

import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from fastapi.testclient import TestClient

from app.core.config import settings
from app.core.database import Base, SessionLocal, auto_add_missing_columns, engine
from app.core.reference_data import CUSTOMER_CATEGORIES, CUSTOMER_TYPES
from app.core.security import create_access_token, hash_password
from app.main import app
from app.models import Customer, DeliveryCollection, Organization, Plan, User, UserRole
from app.seed import seed_plans
from app.services import org_service

Base.metadata.create_all(bind=engine)
auto_add_missing_columns()
with SessionLocal() as _db:
    seed_plans(_db)

client = TestClient(app)
BASE = "https://api.example.test"
FILE_ID = "3f2b8c1e-0000-4000-8000-000000000001"


@pytest.fixture(autouse=True)
def _public_base(monkeypatch):
    monkeypatch.setattr(settings, "public_base_url", BASE)


def _hex() -> str:
    return uuid.uuid4().hex[:10]


def _org() -> Organization:
    with SessionLocal() as db:
        org = Organization(name=f"Org {_hex()}", email=f"org_{_hex()}@example.com")
        org_service.start_trial(db, org)
        enterprise = db.query(Plan).filter(Plan.name == "Enterprise").first()
        org.plan_id = enterprise.id if enterprise else org.plan_id
        db.add(org)
        db.commit()
        db.refresh(org)
        return org


def _user(org: Organization, admin: bool = True) -> User:
    with SessionLocal() as db:
        user = User(
            organization_id=org.id, name="Admin" if admin else "Staff", email=f"u_{_hex()}@example.com",
            password_hash=hash_password("Password@123"),
            role=UserRole.ADMIN if admin else None, system_role="admin" if admin else "staff",
            is_active=True, status="active",
        )
        db.add(user)
        db.commit()
        db.refresh(user)
        return user


def _auth(user: User) -> dict:
    return {"Authorization": f"Bearer {create_access_token(user.id, user.system_role, user.organization_id)}"}


def _customer(org: Organization, **cols) -> Customer:
    with SessionLocal() as db:
        c = Customer(organization_id=org.id, name=f"Cust {_hex()}", customer_id=f"CS-{_hex()}", **cols)
        db.add(c)
        db.commit()
        db.refresh(c)
        return c


def _basic(admin: User, customer_id: str) -> dict:
    r = client.get(f"/customers/{customer_id}", headers=_auth(admin))
    assert r.status_code == 200, r.text
    return r.json()["basic_information"]


# ------------------------------ 1. image link ------------------------------


@pytest.mark.parametrize("stored, expected", [
    (FILE_ID, f"{BASE}/files/{FILE_ID}"),
    (f"/files/{FILE_ID}", f"{BASE}/files/{FILE_ID}"),
    ("https://cdn.example.test/a.png", "https://cdn.example.test/a.png"),
    (None, None),
])
def test_detail_image_link(stored, expected):
    org = _org()
    admin = _user(org)
    c = _customer(org, profile_image_id=stored)
    basic = _basic(admin, c.id)
    assert basic["profile_image_id"] == stored  # unchanged, apps send it back
    assert basic["profile_image_url"] == expected


def test_list_and_detail_give_the_same_link():
    org = _org()
    admin = _user(org)
    c = _customer(org, profile_image_id=FILE_ID)
    rows = client.get("/customers", headers=_auth(admin)).json()["items"]
    row = next(r for r in rows if r["id"] == c.id)
    assert row["profile_image_url"] == _basic(admin, c.id)["profile_image_url"]


# ------------------------------ 2. Type / Category ------------------------------


def test_types_endpoint_serves_the_validation_list():
    org = _org()
    admin = _user(org)
    r = client.get("/customers/types", headers=_auth(admin))
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["customer_types"] == CUSTOMER_TYPES
    assert body["customer_categories"] == CUSTOMER_CATEGORIES
    assert body["category_is_free_text"] is True


def test_type_validation_and_category_saved():
    org = _org()
    admin = _user(org)
    r = client.post("/customers", json={"basic_information": {
        "customer_name": "Ravi", "customer_type": "Retail Customer", "customer_category": "My Own Category",
    }}, headers=_auth(admin))
    assert r.status_code == 201, r.text
    cid = r.json()["id"]
    assert r.json()["basic_information"]["customer_type"] == "retail customer"
    assert r.json()["basic_information"]["customer_category"] == "My Own Category"
    basic = _basic(admin, cid)
    assert basic["customer_type"] == "retail customer" and basic["customer_category"] == "My Own Category"

    r = client.post("/customers", json={"basic_information": {
        "customer_name": "Bad", "customer_type": "spaceship"}}, headers=_auth(admin))
    assert r.status_code == 422

    r = client.patch(f"/customers/{cid}", json={"basic_information": {
        "customer_type": "dealer", "customer_category": "VIP"}}, headers=_auth(admin))
    assert r.status_code == 200, r.text
    basic = _basic(admin, cid)
    assert basic["customer_type"] == "dealer" and basic["customer_category"] == "VIP"
    rows = client.get("/customers", params={"category": "VIP"}, headers=_auth(admin)).json()["items"]
    assert any(row["id"] == cid and row["category"] == "VIP" for row in rows)


def test_old_type_value_still_opens():
    org = _org()
    admin = _user(org)
    c = _customer(org, customer_type="Retail")  # saved before the list was enforced
    assert _basic(admin, c.id)["customer_type"] == "Retail"
    # Editing something else keeps it.
    r = client.patch(f"/customers/{c.id}", json={"basic_information": {"customer_category": "Regular"}},
                     headers=_auth(admin))
    assert r.status_code == 200, r.text
    assert r.json()["basic_information"]["customer_type"] == "Retail"


def test_permissions_and_firm_scope():
    org, other = _org(), _org()
    admin = _user(org)
    staff = _user(org, admin=False)  # no role: no customers permission
    theirs = _customer(other, profile_image_id=FILE_ID)
    assert client.get("/customers/types", headers=_auth(staff)).status_code == 403
    assert client.get("/customers/types").status_code in (401, 403)
    assert client.get(f"/customers/{theirs.id}", headers=_auth(admin)).status_code == 404


# ------------------------------ 3. collection links ------------------------------


def test_collection_proof_links():
    org = _org()
    admin = _user(org)
    c = _customer(org)
    links = {}
    with SessionLocal() as db:
        for stored in (FILE_ID, f"/files/{FILE_ID}", "https://cdn.example.test/p.jpg", None):
            coll = DeliveryCollection(organization_id=org.id, customer_id=c.id, amount=100,
                                      payment_mode="upi", payment_proof_url=stored)
            db.add(coll)
            db.flush()
            links[coll.id] = stored
        db.commit()
    expected = {
        FILE_ID: f"{BASE}/files/{FILE_ID}",
        f"/files/{FILE_ID}": f"{BASE}/files/{FILE_ID}",
        "https://cdn.example.test/p.jpg": "https://cdn.example.test/p.jpg",
        None: None,
    }
    for coll_id, stored in links.items():
        r = client.get(f"/deliveries/collections/{coll_id}", headers=_auth(admin))
        assert r.status_code == 200, r.text
        assert r.json()["payment_proof_url"] == expected[stored]
    rows = client.get("/deliveries/collections", params={"page_size": 100}, headers=_auth(admin)).json()["items"]
    got = {row["id"]: row["payment_proof_url"] for row in rows if row["id"] in links}
    assert got == {cid: expected[s] for cid, s in links.items()}
    # Another firm's collection is not visible.
    other_admin = _user(_org())
    some_id = next(iter(links))
    assert client.get(f"/deliveries/collections/{some_id}", headers=_auth(other_admin)).status_code == 404
