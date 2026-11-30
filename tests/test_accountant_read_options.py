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
from app.models import Brand, Category, Invoice, Organization, Product, Role, SalesOrder, User  # noqa: E402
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
        prods = [Product(organization_id=org.id, name=f"QA-TEST {n} Widget {tag}", sku=f"SKU-{tag}-{n}".upper(),
                         price=99.5, description="QA-TEST secret description", is_active=active,
                         status="active" if active else "inactive")
                 for n, active in (("Alpha", True), ("Bravo", False), ("Charlie", True))]
        db.add_all(prods)
        order = SalesOrder(organization_id=org.id, order_number=f"SO-10001-2026-{tag}", sales_order_number=f"SO-10001-2026-{tag}")
        db.add(order)
        db.flush()
        linked = Invoice(organization_id=org.id, invoice_number=f"INV-L-{tag}", order_id=order.id, total=10)
        direct = Invoice(organization_id=org.id, invoice_number=f"INV-D-{tag}", total=5)
        db.add_all([linked, direct])
        db.commit()
        return {"org": org.id, "h": h, "ids": ids, "cat": cat.id, "sub": sub.id, "brand": brand.id, "tag": tag,
                "products": {p.name.split()[1]: p.id for p in prods}, "order": order.id,
                "order_number": order.order_number, "linked": linked.invoice_number, "direct": direct.invoice_number}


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


def test_product_options_minimal_for_accountant(firms):
    a, b = firms
    r = c.get("/products/options", headers=a["h"]["acct"])
    assert r.status_code == 200, r.text
    rows = r.json()
    assert rows and all(set(x) == {"id", "name", "sku"} for x in rows), rows[:2]
    assert {x["id"] for x in rows} == set(a["products"].values())          # own firm, inactive included
    assert [x["name"] for x in rows] == sorted(x["name"] for x in rows)
    assert b["tag"] not in r.text and "99.5" not in r.text and "secret" not in r.text
    assert c.get("/products/options", headers=a["h"]["zero"]).status_code == 403
    assert c.get("/products/options", headers=a["h"]["admin"]).status_code == 200
    assert c.get("/products", headers=a["h"]["acct"]).status_code == 403  # full list unchanged


def test_product_options_search_and_page_size(firms):
    a, b = firms
    by_name = c.get("/products/options", headers=a["h"]["acct"], params={"search": "  bravo WIDGET  "}).json()
    assert [x["id"] for x in by_name] == [a["products"]["Bravo"]]
    by_sku = c.get("/products/options", headers=a["h"]["acct"],
                   params={"search": f" sku-{a['tag']}-charlie ".lower()}).json()
    assert [x["id"] for x in by_sku] == [a["products"]["Charlie"]]
    other = c.get("/products/options", headers=a["h"]["acct"], params={"search": b["tag"]}).json()
    assert other == []                                                     # never the other firm's
    blank = c.get("/products/options", headers=a["h"]["acct"], params={"search": "   "}).json()
    assert len(blank) == 3
    with SessionLocal() as db:
        db.add_all([Product(organization_id=a["org"], name=f"QA-TEST Bulk {i:03d} {a['tag']}", price=1)
                    for i in range(105)])
        db.commit()
    big = c.get("/products/options", headers=a["h"]["acct"], params={"page_size": 500})
    assert big.status_code == 200 and len(big.json()) == 100
    assert len(c.get("/products/options", headers=a["h"]["acct"]).json()) == 50   # default
    assert len(c.get("/products/options", headers=a["h"]["acct"], params={"page_size": 2}).json()) == 2


# Top-level InvoiceOut keys before order_number was added, in response order.
_INVOICE_KEYS = [
    "id", "organization_id", "invoice_number", "order_id", "customer_id", "customer", "walk_in_name",
    "walk_in_phone", "delivery_id", "invoice_date", "due_date", "status", "subtotal", "discount", "tax",
    "tax_amount", "taxable_total", "cgst_total", "sgst_total", "igst_total", "supply_type", "place_of_supply",
    "customer_gstin", "seller_gstin", "additional_charges", "round_off", "total", "amount_paid", "notes",
    "is_credit_note", "credit_note_reason", "items", "created_at", "updated_at", "sales_id", "sales_type",
    "sales_date", "sales_status", "invoice_status", "payment_status", "billing_address", "eway_bill_number",
    "vehicle_number", "has_active_payment_link", "payment_link_url", "payment_link_status",
    "outstanding_amount",
]


def test_invoice_carries_order_number(firms):
    a, b = firms
    linked = c.get(f"/invoices/{a['linked']}", headers=a["h"]["acct"])
    assert linked.status_code == 200, linked.text
    body = linked.json()
    assert body["order_number"] == a["order_number"] and body["order_id"] == a["order"]
    assert [k for k in body if k != "order_number"] == _INVOICE_KEYS    # old fields, same order
    direct = c.get(f"/invoices/{a['direct']}", headers=a["h"]["acct"]).json()
    assert direct["order_number"] is None
    # The order itself stays behind the Orders right.
    assert c.get(f"/orders/{a['order']}", headers=a["h"]["acct"]).status_code == 403
    assert c.get(f"/invoices/{a['linked']}", headers=a["h"]["zero"]).status_code == 403
    assert c.get(f"/invoices/{b['linked']}", headers=a["h"]["acct"]).status_code == 404
    listed = c.get("/invoices", headers=a["h"]["acct"], params={"page_size": 100}).json()["items"]
    numbers = {x["invoice_number"]: x["order_number"] for x in listed}
    assert numbers == {a["linked"]: a["order_number"], a["direct"]: None}


def test_order_number_never_from_another_firm(firms):
    a, b = firms
    with SessionLocal() as db:   # a corrupt cross-firm link must not leak the other firm's number
        inv = Invoice(organization_id=a["org"], invoice_number=f"INV-X-{a['tag']}", order_id=b["order"], total=1)
        db.add(inv)
        db.commit()
    body = c.get(f"/invoices/INV-X-{a['tag']}", headers=a["h"]["acct"]).json()
    assert body["order_number"] is None and b["tag"] not in str(body.get("order_number"))
