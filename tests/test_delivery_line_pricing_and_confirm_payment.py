"""Delivery lines carry the LOCKED order pricing (sku, variant_name, unit_price, discount_percent,
tax_rate, line_total before tax), and a confirm that carries payment_amount records exactly one
customer collection, awaiting approval, in the confirm's own transaction."""

import os
import sys
import uuid

import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from fastapi.testclient import TestClient  # noqa: E402

from app.core.database import Base, SessionLocal, engine  # noqa: E402
from app.main import app  # noqa: E402
from app.models import Delivery, DeliveryCollection, Organization, Plan  # noqa: E402
from app.seed import seed_plans  # noqa: E402
from app.services import entitlement_service  # noqa: E402

c = TestClient(app)


@pytest.fixture(autouse=True)
def _no_plan_gates(monkeypatch):
    monkeypatch.setattr(entitlement_service, "check_entitlement", lambda *a, **k: None)
    monkeypatch.setattr(entitlement_service, "check_limit", lambda *a, **k: None)
    monkeypatch.setattr(entitlement_service, "has_entitlement", lambda *a, **k: True)


def _staff(auth, role):
    email = f"{role}_{uuid.uuid4().hex[:8]}@example.com"
    r = c.post("/users", json={"name": role, "email": email, "password": "Password123!", "role": role}, headers=auth)
    assert r.status_code == 201, r.text
    token = c.post("/auth/login", json={"email": email, "password": "Password123!"}).json()["tokens"]["access_token"]
    return r.json()["id"], {"Authorization": f"Bearer {token}"}


@pytest.fixture(scope="module")
def f():
    Base.metadata.create_all(bind=engine)
    with SessionLocal() as s:
        seed_plans(s)
        s.commit()
    r = c.post("/auth/register", json={"organization_name": f"DP {uuid.uuid4().hex[:6]}", "admin_name": "A",
               "email": f"dp_{uuid.uuid4().hex[:10]}@example.com", "password": "Password123!", "role": "admin"})
    auth = {"Authorization": f"Bearer {r.json()['tokens']['access_token']}"}
    org_id = c.get("/auth/me", headers=auth).json()["organization_id"]
    with SessionLocal() as s:
        s.query(Organization).filter(Organization.id == org_id).update(
            {"plan_id": s.query(Plan).filter(Plan.name == "Enterprise").one().id})
        s.commit()
    wh = c.post("/warehouses", json={"name": "Main", "code": f"WH-{uuid.uuid4().hex[:6]}", "is_default": True},
                headers=auth).json()["id"]
    cust = c.post("/customers", json={"name": "Shop", "phone": "9876500000", "delivery_address": "x",
                                      "billing_address": "x"}, headers=auth).json()["id"]
    sku = f"SH-{uuid.uuid4().hex[:5]}"
    prod = c.post("/products", json={
        "name": "Shirt", "sku": sku, "tax_rate": 18.0, "uom": "unit", "has_variants": True,
        "pricing": {"selling_price": 100.0, "currency": "INR"},
        "variations": [{"name": "Small", "sku": f"{sku}-S", "price": 100.0},
                       {"name": "Large", "sku": f"{sku}-L", "price": 150.0}]}, headers=auth)
    assert prod.status_code == 201, prod.text
    prod = prod.json()
    variants = {v["name"]: v for v in prod["variations"]}
    for v in variants.values():
        assert c.post(f"/warehouses/{wh}/stock/adjust", json={"product_id": prod["id"], "variant_id": v["id"],
                      "quantity": 100}, headers=auth).status_code in (200, 201)
    plain = c.post("/products", json={"name": "Soap", "sku": f"SO-{uuid.uuid4().hex[:5]}", "price": 40.0,
                   "tax_rate": 5.0, "uom": "unit", "pricing": {"selling_price": 40.0, "currency": "INR"}},
                   headers=auth).json()
    c.post(f"/warehouses/{wh}/stock/adjust", json={"product_id": plain["id"], "quantity": 100}, headers=auth)
    partner, pauth = _staff(auth, "delivery_partner")
    veh = c.post("/vehicles", json={"vehicle_number": f"MH{uuid.uuid4().hex[:6].upper()}", "vehicle_type": "Van"},
                 headers=auth).json()["id"]
    return {"auth": auth, "pauth": pauth, "wh": wh, "cust": cust, "prod": prod, "variants": variants,
            "plain": plain, "partner": partner, "veh": veh}


def _order(f, items):
    r = c.post("/orders", json={"customer_id": f["cust"], "warehouse_id": f["wh"], "delivery_method": "home_delivery",
               "payment_status": "pending", "items": items}, headers=f["auth"])
    assert r.status_code == 201, r.text
    return r.json()


def _in_transit(f, did):
    a = f["auth"]
    assert c.patch(f"/deliveries/by-id/{did}", json={"delivery_partner_id": f["partner"], "vehicle_id": f["veh"]},
                   headers=a).status_code == 200
    assert c.post(f"/deliveries/{did}/accept", headers=f["pauth"]).status_code == 200
    lines = c.get(f"/deliveries/by-id/{did}", headers=a).json()["items"]
    r = c.post(f"/deliveries/{did}/pick", json={"items": [
        {"delivery_item_id": ln["id"], "picked_quantity": ln["planned_quantity"]} for ln in lines]}, headers=a)
    assert r.status_code == 200, r.text
    assert c.post(f"/deliveries/{did}/ready", headers=a).status_code == 200
    assert c.post(f"/deliveries/{did}/load", json={}, headers=a).status_code == 200
    assert c.patch(f"/deliveries/by-id/{did}", json={"status": "in_transit"}, headers=a).status_code == 200
    return lines


def _soap_delivery(f, qty=2):
    order = _order(f, [{"product_id": f["plain"]["id"], "quantity": qty}])
    did = order["delivery_id"]
    lines = _in_transit(f, did)
    return order, did, lines


def _collections(did):
    with SessionLocal() as s:
        return s.query(DeliveryCollection).filter(DeliveryCollection.delivery_id == did).all()


def _confirm_body(lines, **extra):
    return {"items": [{"delivery_item_id": ln["id"], "delivered_quantity": ln["planned_quantity"]} for ln in lines],
            "receiver_name": "Ravi", **extra}


# ------------------------------------------------------------------------- part 1: pricing


def test_lines_carry_locked_order_pricing(f):
    small, large = f["variants"]["Small"], f["variants"]["Large"]
    order = _order(f, [
        {"product_id": f["prod"]["id"], "variant_id": small["id"], "quantity": 2, "discount_percent": 10},
        {"product_id": f["prod"]["id"], "variant_id": large["id"], "quantity": 3},
    ])
    did = order["delivery_id"]
    order_lines = {i["variant_id"]: i for i in c.get(f"/orders/{order['id']}", headers=f["auth"]).json()["items"]}

    # The product's prices change after the order was placed.
    r = c.patch(f"/products/{f['prod']['id']}", json={"variations": [
        {"id": small["id"], "name": "Small", "price": 999.0}, {"id": large["id"], "name": "Large", "price": 888.0}]},
        headers=f["auth"])
    assert r.status_code == 200, r.text

    lines = {ln["variant_id"]: ln for ln in c.get(f"/deliveries/by-id/{did}", headers=f["auth"]).json()["items"]}
    s, lg = lines[small["id"]], lines[large["id"]]
    assert (s["unit_price"], lg["unit_price"]) == (100.0, 150.0)            # locked, and per variant
    assert s["discount_percent"] == 10.0 and lg["discount_percent"] == 0.0
    assert s["tax_rate"] == 18.0 and lg["tax_rate"] == 18.0
    assert s["line_total"] == 180.0 and lg["line_total"] == 450.0           # value before tax
    assert s["line_total"] == order_lines[small["id"]]["line_total"]        # same as the order page
    assert lg["line_total"] == order_lines[large["id"]]["line_total"]
    assert s["sku"] == small["sku"] and lg["sku"] == large["sku"]
    assert s["variant_name"] == "Small" and lg["variant_name"] == "Large"
    assert s["weight_kg"] is None or isinstance(s["weight_kg"], float)       # unchanged field still there

    # The same figures on the list endpoint, and after a partial hand-over the line value
    # follows the delivered quantity at the same locked price.
    listed = c.get("/deliveries", params={"page_size": 100}, headers=f["auth"]).json()["items"]
    row = next(d for d in listed if d["id"] == did)
    assert {ln["unit_price"] for ln in row["items"]} == {100.0, 150.0}
    tl = _in_transit(f, did)
    by_var = {ln["variant_id"]: ln for ln in tl}
    r = c.post(f"/deliveries/{did}/confirm", json={"items": [
        {"delivery_item_id": by_var[small["id"]]["id"], "delivered_quantity": 1},
        {"delivery_item_id": by_var[large["id"]]["id"], "delivered_quantity": 3}]}, headers=f["pauth"])
    assert r.status_code == 200, r.text
    after = {ln["variant_id"]: ln for ln in r.json()["items"]}
    assert after[small["id"]]["unit_price"] == 100.0 and after[small["id"]]["line_total"] == 90.0
    assert after[large["id"]]["line_total"] == 450.0


def test_plain_product_sku_and_no_variant(f):
    _, did, lines = _soap_delivery(f)
    ln = c.get(f"/deliveries/by-id/{did}", headers=f["auth"]).json()["items"][0]
    assert ln["sku"] == f["plain"]["sku"] and ln["variant_name"] is None
    assert ln["unit_price"] == 40.0 and ln["tax_rate"] == 5.0 and ln["line_total"] == 80.0


def test_line_without_order_line_has_null_prices():
    from app.services import delivery_service
    assert delivery_service.line_pricing(None, 5) == {
        "unit_price": None, "discount_percent": None, "tax_rate": None, "line_total": None}


# ------------------------------------------------------------------- part 2: confirm payment


def test_confirm_with_payment_creates_one_awaiting_collection(f):
    order, did, lines = _soap_delivery(f)
    body = _confirm_body(lines, payment_amount=50, payment_method="upi", payment_proof_url="https://x.test/p.png")
    r = c.post(f"/deliveries/{did}/confirm", json=body, headers=f["pauth"])
    assert r.status_code == 200, r.text
    coll = r.json()["collection"]
    assert coll["amount"] == 50.0 and coll["payment_mode"] == "upi"
    assert coll["reconciliation_status"] == "recorded" and coll["status"] == "awaiting_reconciliation"
    assert coll["delivery_id"] == did and coll["customer_id"] == f["cust"]
    assert coll["sales_order_id"] == order["id"] and coll["delivery_partner_id"] == f["partner"]
    assert r.json()["internal_status"] == "delivered"
    rows = _collections(did)
    assert len(rows) == 1 and rows[0].id == coll["id"]

    # Repeated identical confirm (client retry): no second collection, same one returned.
    again = c.post(f"/deliveries/{did}/confirm", json=body, headers=f["pauth"])
    assert again.status_code == 200, again.text
    assert again.json()["collection"]["id"] == coll["id"]
    assert len(_collections(did)) == 1


def test_confirm_without_payment_is_unchanged(f):
    _, did, lines = _soap_delivery(f)
    r = c.post(f"/deliveries/{did}/confirm", json=_confirm_body(lines), headers=f["pauth"])
    assert r.status_code == 200, r.text
    assert r.json()["collection"] is None and r.json()["internal_status"] == "delivered"
    assert _collections(did) == []
    _, did2, lines2 = _soap_delivery(f)
    r = c.post(f"/deliveries/{did2}/confirm", json=_confirm_body(lines2, payment_amount=0), headers=f["pauth"])
    assert r.status_code == 200 and r.json()["collection"] is None and _collections(did2) == []


def test_over_payment_rejected_and_nothing_saved(f):
    order, did, lines = _soap_delivery(f)                 # 2 x 40 + 5% GST = 84
    r = c.post(f"/deliveries/{did}/confirm", json=_confirm_body(lines, payment_amount=500), headers=f["pauth"])
    assert r.status_code == 400 and "exceeds" in r.json()["detail"]
    assert _collections(did) == []
    with SessionLocal() as s:
        assert s.get(Delivery, did).status == "in_transit"   # the confirm rolled back too
    # The same hand-over with a valid amount then goes through.
    r = c.post(f"/deliveries/{did}/confirm", json=_confirm_body(lines, payment_amount=84), headers=f["pauth"])
    assert r.status_code == 200, r.text
    assert r.json()["collection"]["amount"] == 84.0 and len(_collections(did)) == 1


def test_app_confirm_with_payment(f):
    _, did, lines = _soap_delivery(f)
    body = _confirm_body(lines, payment_amount=30, payment_method="cash")
    r = c.post(f"/deliveries/{did}/app/confirm", json=body, headers=f["pauth"])
    assert r.status_code == 200, r.text
    assert r.json()["collection"]["amount"] == 30.0 and r.json()["collection"]["status"] == "awaiting_reconciliation"
    assert len(_collections(did)) == 1
    coll_id = r.json()["collection"]["id"]
    # An identical repeat (client retry) returns the first result: same collection, no second.
    again = c.post(f"/deliveries/{did}/app/confirm", json=body, headers=f["pauth"])
    assert again.status_code == 200, again.text
    assert again.json()["collection"]["id"] == coll_id and again.json()["internal_status"] == "delivered"
    assert again.json()["reallocations"] == []
    assert len(_collections(did)) == 1
    # A different confirm on the finished delivery is still refused.
    other = _confirm_body(lines, payment_amount=30, payment_method="cash", notes="again")
    assert c.post(f"/deliveries/{did}/app/confirm", json=other, headers=f["pauth"]).status_code == 400
    assert len(_collections(did)) == 1


def test_pending_collections_count_against_the_confirm_payment(f):
    """Collections already recorded for the order but still awaiting approval reduce what a
    confirm can take: order 84 (2 x 40 + 5% GST), 60 already collected and pending -> 24 left."""
    _, did, lines = _soap_delivery(f)
    r = c.post(f"/deliveries/{did}/collections", json={"amount": 60, "payment_mode": "cash"}, headers=f["pauth"])
    assert r.status_code == 201, r.text
    r = c.post(f"/deliveries/{did}/confirm", json=_confirm_body(lines, payment_amount=30), headers=f["pauth"])
    assert r.status_code == 400 and "exceeds" in r.json()["detail"]
    assert len(_collections(did)) == 1
    with SessionLocal() as s:
        assert s.get(Delivery, did).status == "in_transit"
    r = c.post(f"/deliveries/{did}/confirm", json=_confirm_body(lines, payment_amount=24), headers=f["pauth"])
    assert r.status_code == 200, r.text
    assert sorted(x.amount for x in _collections(did)) == [24.0, 60.0]


def test_retried_app_confirm_does_not_collect_the_same_money_twice(f):
    """A partial /app/confirm with the full payment. The identical retry (timeout) returns the
    first collection and hands nothing over again; a genuinely different second hand-over
    carrying the same 84 is refused (the pending 84 already covers the order) and rolls back."""
    _, did, lines = _soap_delivery(f)
    line = lines[0]["id"]
    first = {"items": [{"delivery_item_id": line, "delivered_quantity": 1}], "payment_amount": 84,
             "payment_method": "cash"}
    r = c.post(f"/deliveries/{did}/app/confirm", json=first, headers=f["pauth"])
    assert r.status_code == 200, r.text
    assert r.json()["internal_status"] == "partially_delivered" and r.json()["collection"]["amount"] == 84.0
    coll_id = r.json()["collection"]["id"]

    r = c.post(f"/deliveries/{did}/app/confirm", json=first, headers=f["pauth"])
    assert r.status_code == 200, r.text
    assert r.json()["collection"]["id"] == coll_id and r.json()["internal_status"] == "partially_delivered"
    assert len(_collections(did)) == 1
    with SessionLocal() as s:
        d = s.get(Delivery, did)
        assert d.status == "partially_delivered" and d.delivered_total == 1   # not handed over twice

    second = {"items": [{"delivery_item_id": line, "delivered_quantity": 1}], "payment_amount": 84,
              "payment_method": "cash", "notes": "rest"}
    r = c.post(f"/deliveries/{did}/app/confirm", json=second, headers=f["pauth"])
    assert r.status_code == 400 and "exceeds" in r.json()["detail"], r.text
    assert len(_collections(did)) == 1
    with SessionLocal() as s:
        assert s.get(Delivery, did).status == "partially_delivered"   # that hand-over rolled back


@pytest.mark.parametrize("endpoint", ["confirm", "app/confirm"])
def test_failed_confirm_ignores_the_payment(f, endpoint):
    """failed: true hands nothing over: payment_amount / method / proof are ignored, no
    collection is created and `collection` is null."""
    _, did, lines = _soap_delivery(f)
    body = {"items": [], "failed": True, "failure_reason": "Shop closed", "payment_amount": 50,
            "payment_method": "upi", "payment_proof_url": "https://x.test/p.png"}
    r = c.post(f"/deliveries/{did}/{endpoint}", json=body, headers=f["pauth"])
    assert r.status_code == 200, r.text
    assert r.json()["internal_status"] == "failed" and r.json()["collection"] is None
    assert _collections(did) == []
    again = c.post(f"/deliveries/{did}/{endpoint}", json=body, headers=f["pauth"])   # identical retry
    assert again.status_code == 200 and again.json()["collection"] is None
    assert _collections(did) == []
