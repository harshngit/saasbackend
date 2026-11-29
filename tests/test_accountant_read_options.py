"""Accountant (Reports / GST / Invoices View, no Products / Users / Settings rights) can load
the filter pickers and the invoice preview data -- minimal fields only -- while everyone
without those rights still gets 403 and no other firm's data ever appears. Two firms."""

import os
import sys
import uuid

import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from fastapi.testclient import TestClient  # noqa: E402

from app.core.database import Base, SessionLocal, engine  # noqa: E402
from app.core.security import create_access_token, hash_password  # noqa: E402
from app.main import app  # noqa: E402
from app.models import Brand, Category, Organization, Role, User  # noqa: E402
from app.models.enums import UserRole  # noqa: E402
from app.services import entitlement_service, role_service  # noqa: E402

c = TestClient(app)


@pytest.fixture(scope="module", autouse=True)
def _schema():
    Base.metadata.create_all(engine)


@pytest.fixture(autouse=True)
def _no_plan_gates(monkeypatch):
    monkeypatch.setattr(entitlement_service, "check_entitlement", lambda *a, **k: None)
    monkeypatch.setattr(entitlement_service, "check_limit", lambda *a, **k: None)
    monkeypatch.setattr(entitlement_service, "has_entitlement", lambda *a, **k: True)


def _firm():
    tag = uuid.uuid4().hex[:5]
    with SessionLocal() as db:
        org = Organization(name=f"QA-TEST Firm {tag}", company_code=f"CMP-{uuid.uuid4().int % 90000 + 10000}",
                           currency="INR", gst_number=f"27AAAAA{tag[:4].upper()}1Z5", pan_number="AAAAA1234A",
                           address=f"QA-TEST Street {tag}", logo_url=f"https://example.com/{tag}.png",
                           cin_number=f"CIN-SECRET-{tag}", website="https://qa.example.com")
        db.add(org)
        db.flush()
        role_service.seed_default_roles(db, org.id)
        db.flush()
        roles = {r.name: r for r in db.query(Role).filter(Role.organization_id == org.id)}
        zero = Role(organization_id=org.id, name=f"Nothing {tag}", permissions={})
        db.add(zero)
        db.flush()
        h, ids = {}, {}
        for key, sr, legacy, rid in (("admin", "admin", UserRole.ADMIN, None),
                                     ("acct", "staff", UserRole.ACCOUNTANT, roles["Accountant"].id),
                                     ("zero", "staff", UserRole.SALES_OFFICER, zero.id)):
            u = User(email=f"qa.{key}.{uuid.uuid4().hex[:8]}@example.com", name=f"QA-TEST {key} {tag}",
                     organization_id=org.id, system_role=sr, role=legacy, role_id=rid, phone="9876543210",
                     password_hash=hash_password("Password123!"), is_active=True)
            db.add(u)
            db.flush()
            h[key] = {"Authorization": f"Bearer {create_access_token(u.id, sr, org.id)}"}
            ids[key] = u.id
        cat = Category(organization_id=org.id, name=f"QA-TEST Cat {tag}", is_active=True)
        db.add(cat)
        db.flush()
        sub = Category(organization_id=org.id, name=f"QA-TEST Sub {tag}", parent_id=cat.id, is_active=True)
        brand = Brand(organization_id=org.id, name=f"QA-TEST Brand {tag}", is_active=True)
        db.add_all([sub, brand])
        db.commit()
        return {"org": org.id, "h": h, "ids": ids, "cat": cat.id, "sub": sub.id, "brand": brand.id, "tag": tag}


@pytest.fixture(scope="module")
def firms():
    return _firm(), _firm()


def test_filter_pickers_minimal_for_accountant(firms):
    a, b = firms
    for path, own in (("/categories/options", {a["cat"], a["sub"]}), ("/brands/options", {a["brand"]}),
                      ("/users/options", set(a["ids"].values()))):
        r = c.get(path, headers=a["h"]["acct"])
        assert r.status_code == 200, (path, r.text)
        rows = r.json()
        assert rows and all(set(x) == {"id", "name"} for x in rows), (path, rows[:2])
        assert {x["id"] for x in rows} == own, path                     # own firm, nothing else
        assert b["tag"] not in r.text, path
        assert c.get(path, headers=a["h"]["zero"]).status_code == 403, path
        assert c.get(path, headers=a["h"]["admin"]).status_code == 200, path
    users = c.get("/users/options", headers=a["h"]["acct"]).text
    assert "@example.com" not in users and "9876543210" not in users and "password" not in users.lower()
    top = c.get("/categories/options", headers=a["h"]["acct"], params={"top_level": "true"}).json()
    assert [x["id"] for x in top] == [a["cat"]]
    # The full lists / staff directory are unchanged: still not for the Accountant.
    for path in ("/users", "/categories", "/brands"):
        assert c.get(path, headers=a["h"]["acct"]).status_code == 403, path


def test_invoice_settings_readable_with_invoice_view(firms):
    a, _ = firms
    acct = c.get("/invoice-settings", headers=a["h"]["acct"])
    assert acct.status_code == 200, acct.text
    assert acct.json() == c.get("/invoice-settings", headers=a["h"]["admin"]).json()   # print layout only
    assert c.get("/invoice-settings", headers=a["h"]["zero"]).status_code == 403
    assert c.patch("/invoice-settings", headers=a["h"]["acct"], json={"terms": "x"}).status_code == 403


def test_company_settings_print_fields_only_for_accountant(firms):
    a, b = firms
    full = c.get("/organizations/settings", headers=a["h"]["admin"])
    assert full.status_code == 200 and full.json()["cin_number"] == f"CIN-SECRET-{a['tag']}"   # admin unchanged
    r = c.get("/organizations/settings", headers=a["h"]["acct"])
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["id"] == a["org"] and body["name"] == f"QA-TEST Firm {a['tag']}"
    assert body["gst_number"] and body["address"] and body["logo_url"] and body["pan_number"]
    assert body["cin_number"] is None and body["field_settings"] is None and body["company_code"] is None
    assert body["branch_addresses"] == [] and body["maps_latitude"] is None
    assert "CIN-SECRET" not in r.text and b["tag"] not in r.text
    assert c.get("/organizations/settings", headers=a["h"]["zero"]).status_code == 403
    assert c.put("/organizations/settings", headers=a["h"]["acct"], json={"name": "x"}).status_code == 403


def test_payment_gateway_status_only_for_accountant(firms):
    a, _ = firms
    admin = c.get("/settings/payment-gateway", headers=a["h"]["admin"])
    assert admin.status_code == 200 and admin.json()["webhook_url"]          # admin unchanged
    r = c.get("/settings/payment-gateway", headers=a["h"]["acct"])
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["key_id"] is None and body["webhook_url"] is None and body["verified_at"] is None
    assert body["is_active"] is False and body["configured"] is False
    assert c.get("/settings/payment-gateway", headers=a["h"]["zero"]).status_code == 403
    assert c.put("/settings/payment-gateway", headers=a["h"]["acct"],
                 json={"key_id": "rzp_test_x", "key_secret": "y"}).status_code == 403
