"""The Flutter developer's backend list: partner order list money fields, partner WhatsApp
history, business_name, query counts, Collect Payment idempotency and vehicle PATCH order.
MSG91 mocked."""
import os
import sys
import uuid
from contextlib import contextmanager

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from sqlalchemy import event  # noqa: E402

from app.core.database import SessionLocal, engine  # noqa: E402
from app.models import Customer, DeliveryCollection, WhatsAppMessage  # noqa: E402
from tests.test_bill_collect_payment_pending import (  # noqa: E402,F401  (wa: autouse fixture)
    PRICE, _approve, _collect, _customer, _invoice, _order, _ship, client, wa,
)
from tests.test_delivery_payment_not_completed import PHONE, _firm, _partner  # noqa: E402

MONEY = ("paid_amount", "remaining_amount", "remaining_balance", "total_due", "previous_balance",
         "unreconciled_collection_amount", "payment_status", "current_order_amount")


@contextmanager
def _count_queries():
    seen = []

    def _on(conn, cursor, statement, *a):  # noqa: ANN001, ANN202
        seen.append(statement)
    event.listen(engine, "before_cursor_execute", _on)
    try:
        yield seen
    finally:
        event.remove(engine, "before_cursor_execute", _on)


def _list_row(partner, order_number):  # noqa: ANN001, ANN202
    r = client.get("/dashboard/delivery-partner/orders", params={"search": order_number, "page_size": 100},
                   headers=partner["h"])
    assert r.status_code == 200, r.text
    return [o for o in r.json()["items"] if o["order_number"] == order_number][0]


def _delivered_with_part_paid(f, partner):  # noqa: ANN001, ANN202
    cust = _customer(f)
    order = _order(f, cust)
    _ship(f, partner, order)
    _invoice(f, order["id"])
    _approve(f, _collect(f["h"], cust, 1000))          # approved Collect Payment
    _collect(f["h"], cust, 300)                          # waiting for approval
    return cust, order


# ------------------------------------------------------------------ 1. partner list money


def test_partner_list_money_equals_order_detail(wa):
    f = _firm()
    partner = _partner(f)
    _, order = _delivered_with_part_paid(f, partner)
    detail = client.get(f"/orders/{order['id']}", headers=f["h"]).json()
    row = _list_row(partner, order["order_number"])
    assert {k: row[k] for k in MONEY} == {k: detail[k] for k in MONEY}
    assert row["paid_amount"] == 1000.0 and row["remaining_balance"] == PRICE - 1000
    assert row["unreconciled_collection_amount"] == 300.0 and row["payment_status"]


def test_delivery_amount_due_and_order_remaining_balance_agree_when_fully_invoiced(wa):
    f = _firm()
    partner = _partner(f)
    _, order = _delivered_with_part_paid(f, partner)
    d = client.get("/deliveries", params={"order_id": order["id"]}, headers=f["h"]).json()["items"]
    d = [x for x in d if (x.get("order") or {}).get("id") == order["id"]][0]
    row = _list_row(partner, order["order_number"])
    assert d["amount_due"] == d["order_remaining_balance"] == row["remaining_balance"] == PRICE - 1000


def test_partner_list_100_rows_query_count_is_flat(wa):
    f = _firm()
    partner = _partner(f)
    # The customer belongs to the partner (assigned to him) and he takes the orders, so every
    # order is in his own list (the ORDER_NOT_IN_YOUR_LIST rule, unchanged).
    cust = _customer(f)
    with SessionLocal() as db:
        db.get(Customer, cust).assigned_sales_officer_id = partner["id"]
        db.commit()
    p = client.post("/products", json={"name": f"Item {uuid.uuid4().hex[:4]}", "pricing": {"selling_price": 10},
                                       "opening_stock": 1000}, headers=f["h"]).json()["id"]

    def make(n):  # noqa: ANN001, ANN202
        for _ in range(n):
            r = client.post("/orders", json={"customer_id": cust, "fulfilment_method": "delivery",
                                             "delivery_address": "x",
                                             "items": [{"product_id": p, "quantity": 1, "unit_price": 10}]},
                            headers=partner["h"])
            assert r.status_code == 201, r.text

    make(5)
    with _count_queries() as few:
        r = client.get("/dashboard/delivery-partner/orders", params={"page_size": 100}, headers=partner["h"])
    assert r.status_code == 200 and len(r.json()["items"]) == 5
    make(95)
    with _count_queries() as many:
        r = client.get("/dashboard/delivery-partner/orders", params={"page_size": 100}, headers=partner["h"])
    assert r.status_code == 200 and len(r.json()["items"]) == 100
    print(f"\nQUERIES partner list: 5 rows {len(few)}, 100 rows {len(many)}")
    assert len(many) <= len(few) + 5, (len(few), len(many))
    assert len(many) <= 40, len(many)


# ------------------------------------------------------------------ 2. partner WhatsApp history


def test_partner_reads_whatsapp_history_of_his_own_orders_only(wa):
    f = _firm()
    partner = _partner(f)
    _, order = _delivered_with_part_paid(f, partner)
    with SessionLocal() as db:
        db.add(WhatsAppMessage(organization_id=f["org_id"], order_id=order["id"], kind="bill", trigger="auto",
                               template="t", to_phone=PHONE, status="sent",
                               document_url="/files/x", requested_by=None))
        db.commit()
    for ref in (order["id"], order["order_number"]):
        r = client.get(f"/dashboard/delivery-partner/orders/{ref}/whatsapp", headers=partner["h"])
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["order_number"] == order["order_number"]
        kinds = {(m["kind"], m["status"]) for m in body["messages"]}
        assert ("bill", "sent") in kinds
        for m in body["messages"]:
            assert "document_url" not in m and "requested_by" not in m
            assert m["to_phone"] is None or PHONE[-10:] not in m["to_phone"]
    other = _order(f, _customer(f))                       # an Admin's order, not in his list
    r = client.get(f"/dashboard/delivery-partner/orders/{other['id']}/whatsapp", headers=partner["h"])
    assert r.status_code == 403 and r.json()["detail"]["code"] == "ORDER_NOT_IN_YOUR_LIST", r.text
    assert client.get(f"/dashboard/delivery-partner/orders/{uuid.uuid4()}/whatsapp",
                      headers=partner["h"]).status_code == 404
    # The Admin keeps the existing route; the partner route is for partners.
    assert client.get(f"/orders/{order['id']}/whatsapp", headers=f["h"]).status_code == 200
    r = client.get(f"/dashboard/delivery-partner/orders/{order['id']}/whatsapp", headers=f["h"])
    assert r.status_code == 403 and r.json()["detail"]["code"] == "DELIVERY_PARTNER_ONLY"


# ------------------------------------------------------------------ 3. business_name


def test_business_name_on_collect_search_and_my_delivery(wa):
    f = _firm()
    partner = _partner(f)
    shop = f"Sharma Stores {uuid.uuid4().hex[:4]}"
    person = f"Ravi Sharma {uuid.uuid4().hex[:4]}"
    c = client.post("/customers", json={"name": person, "business_name": shop, "phone": PHONE},
                    headers=f["h"])
    assert c.status_code == 201, c.text
    cust = c.json()["id"]
    order = _order(f, cust)
    d = _ship(f, partner, order, confirm=False)
    rows = client.get("/collect-payment/customers", params={"q": person[:8]}, headers=partner["h"]).json()
    row = [r for r in rows if r["id"] == cust]
    if row:   # listed only while money is due (not invoiced yet here may give 0)
        assert set(row[0]) == {"id", "name", "business_name", "phone", "area", "pending_amount"}
        assert row[0]["name"] == person and row[0]["business_name"] == shop
    dash = client.get("/dashboard/me/delivery", headers=partner["h"]).json()
    open_rows = [x for x in dash["open_deliveries"] if x["id"] == d["id"]]
    assert open_rows, dash["open_deliveries"]
    assert open_rows[0]["customer"] == {"id": cust, "name": person, "business_name": shop}
    dl = client.get(f"/deliveries/by-id/{d['id']}", headers=f["h"]).json()
    assert dl["customer"]["name"] == person and dl["customer"]["business_name"] == shop


def test_collect_search_business_name_fields(wa):
    f = _firm()
    partner = _partner(f)
    shop = f"Gupta Kirana {uuid.uuid4().hex[:4]}"
    c = client.post("/customers", json={"name": "Amit Gupta", "business_name": shop, "phone": PHONE},
                    headers=f["h"])
    cust = c.json()["id"]
    order = _order(f, cust)
    _ship(f, partner, order)
    _invoice(f, order["id"])
    rows = client.get("/collect-payment/customers", params={"q": shop[:10]}, headers=partner["h"]).json()
    row = [r for r in rows if r["id"] == cust][0]
    assert set(row) == {"id", "name", "business_name", "phone", "area", "pending_amount"}
    assert row["name"] == "Amit Gupta" and row["business_name"] == shop and row["pending_amount"] == PRICE


# ------------------------------------------------------------------ 4. idempotency + query count


def _owing_customer(f, partner):  # noqa: ANN001, ANN202
    cust = _customer(f)
    order = _order(f, cust)
    _ship(f, partner, order)
    _invoice(f, order["id"])
    return cust


def _rows(cust):  # noqa: ANN001, ANN202
    with SessionLocal() as db:
        return db.query(DeliveryCollection).filter(DeliveryCollection.customer_id == cust).count()


def test_idempotency_key_returns_the_same_collection(wa):
    f = _firm()
    partner = _partner(f)
    cust = _owing_customer(f, partner)
    url = f"/collect-payment/customers/{cust}/collections"
    body = {"amount": 100, "payment_mode": "cash"}
    h = {**partner["h"], "Idempotency-Key": "k-1"}
    first = client.post(url, json=body, headers=h)
    assert first.status_code == 201, first.text
    again = client.post(url, json=body, headers=h)
    assert again.status_code == 200, again.text
    assert again.json()["id"] == first.json()["id"] and _rows(cust) == 1
    # The body field works the same way; a different key makes a new collection.
    b = client.post(url, json={**body, "client_request_id": "k-2"}, headers=partner["h"])
    b2 = client.post(url, json={**body, "client_request_id": "k-2"}, headers=partner["h"])
    assert b.status_code == 201 and b2.status_code == 200 and b.json()["id"] == b2.json()["id"]
    assert b.json()["id"] != first.json()["id"] and _rows(cust) == 2
    # Same key, different amount: refused, nothing saved.
    r = client.post(url, json={"amount": 50, "payment_mode": "cash"}, headers=h)
    assert r.status_code == 409 and r.json()["detail"]["code"] == "IDEMPOTENCY_KEY_REUSED"
    # Without a key nothing changes: two saves, two rows.
    assert client.post(url, json=body, headers=partner["h"]).status_code == 201
    assert _rows(cust) == 3


def test_idempotency_key_is_per_user(wa):
    f = _firm()
    partner = _partner(f)
    other = _partner(f)
    cust = _owing_customer(f, partner)
    url = f"/collect-payment/customers/{cust}/collections"
    a = client.post(url, json={"amount": 100}, headers={**partner["h"], "Idempotency-Key": "same"})
    b = client.post(url, json={"amount": 100}, headers={**other["h"], "Idempotency-Key": "same"})
    assert a.status_code == 201 and b.status_code == 201 and a.json()["id"] != b.json()["id"]


def test_collection_save_query_count_does_not_grow_with_invoices(wa):
    f = _firm()
    partner = _partner(f)

    def owing(n):  # noqa: ANN001, ANN202
        cust = _customer(f)
        for _ in range(n):
            o = _order(f, cust, price=100.0)
            _ship(f, partner, o)
            _invoice(f, o["id"])
        return cust

    small, big = owing(1), owing(8)
    with _count_queries() as few:
        assert client.post(f"/collect-payment/customers/{small}/collections", json={"amount": 50},
                           headers=partner["h"]).status_code == 201
    with _count_queries() as many:
        assert client.post(f"/collect-payment/customers/{big}/collections", json={"amount": 750},
                           headers=partner["h"]).status_code == 201
    print(f"\nQUERIES collection save: 1 invoice {len(few)}, 8 invoices {len(many)}")
    assert len(many) <= len(few) + 8, (len(few), len(many))


# ------------------------------------------------------------------ 5. vehicles


def test_partner_vehicle_writes_are_403_before_the_lookup(wa):
    f = _firm()
    partner = _partner(f)
    random_id = str(uuid.uuid4())
    assert client.patch(f"/vehicles/{random_id}", json={"vehicle_type": "Van"},
                        headers=partner["h"]).status_code == 403
    assert client.delete(f"/vehicles/{random_id}", headers=partner["h"]).status_code == 403
    assert client.post("/vehicles", json={"vehicle_number": f"QA-{uuid.uuid4().hex[:5]}"},
                       headers=partner["h"]).status_code == 403
    v = client.post("/vehicles", json={"vehicle_number": f"QA-{uuid.uuid4().hex[:5]}"}, headers=f["h"])
    assert v.status_code == 201, v.text
    assert client.patch(f"/vehicles/{v.json()['id']}", json={"vehicle_type": "Van"},
                        headers=partner["h"]).status_code == 403
    assert client.patch(f"/vehicles/{v.json()['id']}", json={"vehicle_type": "Van"},
                        headers=f["h"]).status_code == 200
    assert client.patch(f"/vehicles/{random_id}", json={"vehicle_type": "Van"}, headers=f["h"]).status_code == 404
