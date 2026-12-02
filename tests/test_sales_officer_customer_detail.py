"""Customer Detail for the Sales Officer: the related reads it needs, and nothing more.

The default Sales Officer (customers.view + sales_orders.view + visits.view, no
payments) can read, for a customer it may see: the customer, its orders, its visits,
its payments and its ledger. It still cannot record or delete payments, open cash
reconciliation or supplier payments. Other firms' customers stay 404; a role without
sales_orders.view (Delivery Partner, a custom role) is still 403; Admin and Accountant
are unchanged.
"""
import os
import sys
import uuid

import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from fastapi.testclient import TestClient  # noqa: E402

from app.core.database import Base, SessionLocal, engine  # noqa: E402
from app.core.security import create_access_token, hash_password  # noqa: E402
from app.main import app  # noqa: E402
from app.models import Customer, Organization, Role, User  # noqa: E402
from app.models.enums import UserRole  # noqa: E402
from app.scripts import grant_sales_officer_reads  # noqa: E402
from app.services import entitlement_service, role_service  # noqa: E402

client = TestClient(app)


@pytest.fixture(scope="module", autouse=True)
def _schema():
    Base.metadata.create_all(bind=engine)


@pytest.fixture(autouse=True)
def _no_plan_gates(monkeypatch):
    # Plan entitlements are not what is under test here.
    monkeypatch.setattr(entitlement_service, "check_entitlement", lambda *a, **k: None)
    monkeypatch.setattr(entitlement_service, "check_limit", lambda *a, **k: None)
    monkeypatch.setattr(entitlement_service, "has_entitlement", lambda *a, **k: True)


def _auth(user: User) -> dict:
    return {"Authorization": f"Bearer {create_access_token(user.id, user.system_role, user.organization_id)}"}


def _make_org() -> dict:
    with SessionLocal() as db:
        o = Organization(name=f"SO {uuid.uuid4().hex[:6]}", company_code=f"CMP-{uuid.uuid4().int % 90000 + 10000}")
        db.add(o)
        db.flush()
        role_service.seed_default_roles(db, o.id)
        db.add(Role(organization_id=o.id, name="Customers Only", data_scope="all",
                    permissions={"customers": {"view": True}}))
        db.flush()
        roles = {r.name: r for r in db.query(Role).filter(Role.organization_id == o.id)}
        users = {}
        for key, system_role, legacy, role_name in (
            ("admin", "admin", UserRole.ADMIN, None),
            ("sales_officer", "staff", UserRole.SALES_OFFICER, "Sales Officer"),
            ("accountant", "staff", UserRole.ACCOUNTANT, "Accountant"),
            ("delivery_partner", "staff", UserRole.DELIVERY_PARTNER, "Delivery Partner"),
            ("customers_only", "staff", None, "Customers Only"),
        ):
            u = User(email=f"{key}.{uuid.uuid4().hex[:8]}@so.test", name=f"{key} user", organization_id=o.id,
                     system_role=system_role, role=legacy, role_id=roles[role_name].id if role_name else None,
                     password_hash=hash_password("Password123!"), is_active=True)
            db.add(u)
            db.flush()
            users[key] = u
        customer = Customer(organization_id=o.id, name="Buyer", customer_id=f"CUS-{uuid.uuid4().hex[:6]}",
                            assigned_sales_officer_id=users["sales_officer"].id)
        db.add(customer)
        db.commit()
        return {"id": o.id, "customer": customer.id, "roles": {k: v.id for k, v in roles.items()},
                "users": {k: _auth(u) for k, u in users.items()}}


@pytest.fixture
def org():
    return _make_org()


def _reads(customer_id: str) -> dict[str, str]:
    return {
        "customer": f"/customers/{customer_id}",
        "orders": f"/orders?customer_id={customer_id}",
        "visits": f"/visits?customer_id={customer_id}",
        "payments": f"/customers/{customer_id}/payments",
        "ledger": f"/customers/{customer_id}/ledger",
    }


def test_sales_officer_reads_customer_detail(org):
    h = org["users"]["sales_officer"]
    for name, path in _reads(org["customer"]).items():
        r = client.get(path, headers=h)
        assert r.status_code == 200, (name, r.status_code, r.text)
    assert client.get(f"/customers/{org['customer']}/account-statement", headers=h).status_code == 200


def test_sales_officer_still_cannot_write_or_open_finance(org):
    h, cid = org["users"]["sales_officer"], org["customer"]
    r = client.post(f"/customers/{cid}/payments", json={"amount": 100, "payment_mode": "cash"}, headers=h)
    assert r.status_code == 403, r.text
    r = client.delete(f"/customers/{cid}/payments/{uuid.uuid4()}", headers=h)
    assert r.status_code == 403, r.text
    assert client.get("/cash-reconciliation", headers=h).status_code == 403
    assert client.get(f"/suppliers/{uuid.uuid4()}/payments", headers=h).status_code == 403
    assert client.post("/roles", json={"name": "Nope"}, headers=h).status_code == 403


def test_sales_officer_default_role_has_no_payments_permission(org):
    with SessionLocal() as db:
        perms = db.get(Role, org["roles"]["Sales Officer"]).permissions
    assert "payments" not in perms
    assert perms["sales_orders"]["view"] and perms["visits"]["view"] and perms["customers"]["view"]


def test_cross_org_customer_stays_hidden(org):
    other = _make_org()
    h = org["users"]["sales_officer"]
    for name in ("customer", "payments", "ledger"):
        r = client.get(_reads(other["customer"])[name], headers=h)
        assert r.status_code == 404, (name, r.text)
    # Listing with another firm's customer id returns nothing of theirs.
    for name in ("orders", "visits"):
        r = client.get(_reads(other["customer"])[name], headers=h)
        assert r.status_code == 200 and r.json()["items"] == [], (name, r.text)


def test_unassigned_customer_hidden_from_own_scope_sales_officer(org):
    with SessionLocal() as db:
        c = Customer(organization_id=org["id"], name="Someone else's", customer_id=f"CUS-{uuid.uuid4().hex[:6]}")
        db.add(c)
        db.commit()
        cid = c.id
    h = org["users"]["sales_officer"]
    assert client.get(f"/customers/{cid}/payments", headers=h).status_code == 404
    assert client.get(f"/customers/{cid}/ledger", headers=h).status_code == 404


@pytest.mark.parametrize("who", ["delivery_partner", "customers_only"])
def test_roles_without_order_read_still_403(org, who):
    h, cid = org["users"][who], org["customer"]
    for path in (f"/customers/{cid}/payments", f"/customers/{cid}/ledger"):
        r = client.get(path, headers=h)
        assert r.status_code == 403 and r.json()["detail"] == "You don't have permission to view payments", r.text


@pytest.mark.parametrize("who", ["admin", "accountant"])
def test_admin_and_accountant_unchanged(org, who):
    h, cid = org["users"][who], org["customer"]
    for path in (f"/customers/{cid}/payments", f"/customers/{cid}/ledger"):
        assert client.get(path, headers=h).status_code == 200, (who, path)


def test_backfill_script_touches_only_default_sales_officer_view_flags(org):
    with SessionLocal() as db:
        so = db.get(Role, org["roles"]["Sales Officer"])
        so.permissions = {k: v for k, v in so.permissions.items() if k not in ("sales_orders", "visits")}
        custom = Role(organization_id=org["id"], name="Sales Officer Lite", permissions={"customers": {"view": True}})
        db.add(custom)
        db.commit()
        custom_id, before_custom = custom.id, dict(custom.permissions)

    assert client.get(f"/visits?customer_id={org['customer']}", headers=org["users"]["sales_officer"]).status_code == 403

    with SessionLocal() as db:
        changes = grant_sales_officer_reads.plan_changes(db)
        mine = [(r, m) for r, m in changes if r.organization_id == org["id"]]
        assert [m for _, m in mine] == [["sales_orders", "visits"]]
        grant_sales_officer_reads.apply_changes(db, mine)

    with SessionLocal() as db:
        perms = db.get(Role, org["roles"]["Sales Officer"]).permissions
        assert perms["sales_orders"]["view"] and not any(v for k, v in perms["sales_orders"].items() if k != "view")
        assert perms["visits"]["view"] and not any(v for k, v in perms["visits"].items() if k != "view")
        assert "payments" not in perms
        assert db.get(Role, custom_id).permissions == before_custom
        assert not [r for r, _ in grant_sales_officer_reads.plan_changes(db) if r.organization_id == org["id"]]

    for path in _reads(org["customer"]).values():
        assert client.get(path, headers=org["users"]["sales_officer"]).status_code == 200, path
