"""Client points 1229, item 6: Collect Payment for the Delivery Partner.

GET  /collect-payment/customers?q=   firm customers with money due (5 fields only)
POST /collect-payment/customers/{id}/collections   waits for approval, capped at pending
GET  /collect-payment/collections    the caller's own collections made here

The partner's own customer list is unchanged, he still cannot order / plan deliveries for
customers outside it, and he cannot approve. MSG91 mocked; sends inline."""
import importlib.util
import os
import sys
import uuid
from pathlib import Path

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from app.core import permissions  # noqa: E402
from app.core.database import SessionLocal  # noqa: E402
from app.models import ActivityLog, DeliveryCollection, Role, User  # noqa: E402
from tests.test_delivery_payment_not_completed import (  # noqa: E402,F401  (wa: autouse fixture)
    PHONE, _delivered, _firm, _order, _partner, client, wa,
)

FIELDS = {"id", "name", "phone", "area", "pending_amount"}


def _search(h, q):  # noqa: ANN001, ANN202
    return client.get("/collect-payment/customers", params={"q": q}, headers=h)


def _collect(h, customer_id, amount):  # noqa: ANN001, ANN202
    return client.post(f"/collect-payment/customers/{customer_id}/collections",
                       json={"amount": amount, "payment_mode": "cash"}, headers=h)


def _owing(f, tag="Zeta"):  # noqa: ANN001, ANN202
    """A customer of the firm (made by the Admin, delivered by ANOTHER partner, so outside the
    test partner's list) who owes the delivered order's total. Returns (id, name, total)."""
    order, _ = _delivered(f, _partner(f))
    inv = client.post(f"/invoices/orders/{order['id']}/invoice", headers=f["h"])   # billed: now owed
    assert inv.status_code == 201, inv.text
    name = f"{tag} {uuid.uuid4().hex[:5]}"
    client.patch(f"/customers/{order['customer_id']}", json={"name": name, "city": "Kothrud"}, headers=f["h"])
    return order["customer_id"], name, float(order["total"])


def test_search_needs_three_characters(wa):
    f = _firm()
    p = _partner(f)
    for q in ("ab", "  a  "):
        assert _search(p["h"], q).status_code == 422


def test_search_returns_only_five_fields_and_only_customers_with_money_due(wa):
    f = _firm()
    p = _partner(f)
    cid, name, total = _owing(f)
    nothing_due = client.post("/customers", json={"name": f"{name} Two"}, headers=f["h"]).json()["id"]
    r = _search(p["h"], name[:6])
    assert r.status_code == 200, r.text
    rows = r.json()
    assert [row["id"] for row in rows] == [cid]                       # the one without dues is not listed
    assert nothing_due not in [row["id"] for row in rows]
    assert set(rows[0]) == FIELDS
    assert rows[0]["pending_amount"] == total and rows[0]["area"] == "Kothrud"
    by_phone = _search(p["h"], PHONE[-5:]).json()                     # by part of the phone
    assert cid in [row["id"] for row in by_phone]


def test_other_firms_customers_never_returned(wa):
    f, g = _firm(), _firm()
    p = _partner(f)
    _, name, _ = _owing(g, tag="Gamma")
    assert _search(p["h"], name).json() == []
    assert _collect(p["h"], _owing(g)[0], 10).status_code == 404


def test_amount_over_pending_is_refused(wa):
    f = _firm()
    p = _partner(f)
    cid, _, total = _owing(f)
    r = _collect(p["h"], cid, total + 1)
    assert r.status_code == 422, r.text
    d = r.json()["detail"]
    assert d["code"] == "AMOUNT_OVER_PENDING" and d["pending_amount"] == total
    assert _collect(p["h"], cid, 0).status_code == 422
    ok = _collect(p["h"], cid, total - 100)                           # waiting for approval
    assert ok.status_code == 201, ok.text
    again = _collect(p["h"], cid, 200)                                # only 100 is left now
    assert again.status_code == 422 and again.json()["detail"]["pending_amount"] == 100


def test_pending_then_admin_approval_and_partner_cannot_approve(wa):
    f = _firm()
    p = _partner(f)
    cid, name, total = _owing(f)
    r = _collect(p["h"], cid, 500)
    assert r.status_code == 201, r.text
    coll = r.json()
    assert coll["reconciliation_status"] == "recorded"
    mine = client.get("/collect-payment/collections", headers=p["h"]).json()
    assert [c["id"] for c in mine] == [coll["id"]] and mine[0]["reconciliation_status"] == "recorded"
    assert _search(p["h"], name).json()[0]["pending_amount"] == total - 500
    assert client.post(f"/deliveries/collections/{coll['id']}/reconcile", headers=p["h"]).status_code == 403
    ok = client.post(f"/deliveries/collections/{coll['id']}/reconcile", headers=f["h"])
    assert ok.status_code == 200, ok.text
    mine = client.get("/collect-payment/collections", headers=p["h"]).json()
    assert mine[0]["reconciliation_status"] == "reconciled"
    assert client.get("/collect-payment/collections", params={"status": "recorded"}, headers=p["h"]).json() == []
    with SessionLocal() as db:
        c = db.get(DeliveryCollection, coll["id"])
        assert c.customer_payment_id is not None and c.customer_id == cid


def test_own_customer_list_is_unchanged(wa):
    f = _firm()
    p = _partner(f)
    cid, name, _ = _owing(f)
    own = client.get("/customers", params={"search": name}, headers=p["h"])
    assert own.status_code == 200 and own.json()["items"] == []
    assert _collect(p["h"], cid, 100).status_code == 201
    own = client.get("/customers", params={"search": name}, headers=p["h"])
    assert own.json()["items"] == []
    assert client.get(f"/customers/{cid}", headers=p["h"]).status_code in (403, 404)


def test_no_orders_or_deliveries_for_customers_outside_his_list(wa):
    f = _firm()
    p = _partner(f)
    cid, _, _ = _owing(f)
    prod = client.post("/products", json={"name": f"Oil {uuid.uuid4().hex[:4]}", "pricing": {"selling_price": 100},
                                          "opening_stock": 50}, headers=f["h"]).json()["id"]
    body = {"customer_id": cid, "fulfilment_method": "delivery", "delivery_address": "x",
            "items": [{"product_id": prod, "quantity": 1, "unit_price": 100.0}]}
    r = client.post("/orders", json=body, headers=p["h"])
    assert r.status_code == 403 and r.json()["detail"]["code"] == "CUSTOMER_NOT_IN_YOUR_LIST", r.text
    r = client.post("/orders/create-and-deliver", json=body, headers=p["h"])
    assert r.status_code == 403, r.text
    order = _order(f)                                                 # an Admin's order, not his
    r = client.post("/deliveries", json={"order_id": order["id"], "delivery_partner_id": p["id"]}, headers=p["h"])
    assert r.status_code == 403 and r.json()["detail"]["code"] == "ORDER_NOT_IN_YOUR_LIST", r.text
    # ...while a customer he creates himself is his, and he may order for it.
    own = client.post("/customers", json={"name": f"Own {uuid.uuid4().hex[:4]}"}, headers=p["h"])
    if own.status_code == 201:
        r = client.post("/orders", json={**body, "customer_id": own.json()["id"]}, headers=p["h"])
        assert r.status_code != 403, r.text


def test_permission_denied_without_the_permission(wa):
    f = _firm()
    p = _partner(f)
    cid, name, _ = _owing(f)
    with SessionLocal() as db:
        role = db.get(Role, db.get(User, p["id"]).role_id)
        perms = dict(role.permissions or {})
        assert perms.get("collect_payment", {}).get("create") is True   # default Delivery Partner (new firm)
        perms.pop("collect_payment")
        role.permissions = perms
        db.commit()
    assert _search(p["h"], name).status_code == 403
    assert _collect(p["h"], cid, 10).status_code == 403
    assert client.get("/collect-payment/collections", headers=p["h"]).status_code == 403
    assert _search(f["h"], name).status_code == 200                      # the Admin always may


def test_search_audit_never_keeps_the_phone_in_plain(wa):
    f = _firm()
    p = _partner(f)
    _owing(f)
    assert _search(p["h"], PHONE).status_code == 200
    with SessionLocal() as db:
        rows = db.query(ActivityLog).filter(ActivityLog.organization_id == f["org_id"],
                                            ActivityLog.type == "collect_payment").all()
        text = " ".join(f"{r.title} {r.description}" for r in rows)
        assert rows and rows[-1].user_id == p["id"]
        assert PHONE not in text and PHONE[-4:] in text and "1 result" in text


def test_catalogue_default_role_and_migration():
    assert "collect_payment" in permissions.MODULES
    assert any(m["key"] == "collect_payment" for m in permissions.catalog()["modules"])
    dp = permissions.default_role_matrices()["Delivery Partner"]["collect_payment"]
    assert dp["view"] and dp["create"] and not dp["approve"]
    assert ("Delivery Partner", "collect_payment") in permissions.NEW_ORG_ONLY_MODULES
    path = Path(__file__).resolve().parent.parent / "alembic" / "versions" / "e5f6a7b8c9d1_collect_payment_permission.py"
    spec = importlib.util.spec_from_file_location("m_e5f6", path)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    assert m.down_revision == "d4e5f6a7b8c0"
    full = {"view": True, "create": True, "edit": True, "approve": False}
    got = m.expand({"deliveries": full}, "Delivery Partner", None)["collect_payment"]
    assert got["view"] and got["create"] and not got["approve"] and not got["edit"]
    view_only = m.expand({"deliveries": {"view": True}}, "Driver", "delivery")["collect_payment"]
    assert view_only["view"] and not view_only["create"]
    kept = {"deliveries": full, "collect_payment": {"view": False}}
    assert m.expand(kept, "Delivery Partner", None) == kept                     # never rewritten
    assert "collect_payment" not in m.expand({"deliveries": full}, "Accountant", None)
    assert "collect_payment" not in m.expand({"deliveries": {"view": False}}, "Delivery Partner", None)
