"""Client points 1229, item 1: the order-level discount must be less than the subtotal.

POST /orders, POST /orders/create-and-deliver and PATCH /orders/{id} answer 422
DISCOUNT_TOO_HIGH (with subtotal and discount) when the subtotal is above 0 and the discount
is as big or bigger; nothing is saved. A line's own discount may bring the line to 0
(100 %), never below: 422 LINE_DISCOUNT_TOO_HIGH."""
import os
import sys

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from app.core.database import SessionLocal  # noqa: E402
from app.models import SalesOrder  # noqa: E402
from tests.test_create_and_deliver import (  # noqa: E402,F401  (f: fixture)
    URL, _body, _counts, _customer, _key, _product, client, f,
)


def _order_body(product, customer, qty=3, price=100.0, **extra):  # noqa: ANN001, ANN202
    body = {"customer_id": customer, "fulfilment_method": "delivery", "delivery_address": "1 MG Road",
            "items": [{"product_id": product, "quantity": qty, "unit_price": price}]}
    body.update(extra)
    return body


def _create(f, body):  # noqa: ANN001, ANN202
    return client.post("/orders", json=body, headers=f["ah"])


def _too_high(r, subtotal, discount):  # noqa: ANN001, ANN202
    assert r.status_code == 422, r.text
    d = r.json()["detail"]
    assert d["code"] == "DISCOUNT_TOO_HIGH"
    assert d["subtotal"] == subtotal and d["discount"] == discount
    assert "less than" in d["message"]


def test_discount_below_subtotal_is_fine(f):
    product, customer = _product(f), _customer(f)
    r = _create(f, _order_body(product, customer, discount=299.99))
    assert r.status_code == 201, r.text
    assert r.json()["subtotal"] == 300 and r.json()["discount"] == 299.99
    assert round(r.json()["total"], 2) == 0.01


def test_no_discount_and_zero_discount_are_fine(f):
    product, customer = _product(f), _customer(f)
    assert _create(f, _order_body(product, customer)).status_code == 201
    assert _create(f, _order_body(product, customer, discount=0)).status_code == 201


def test_discount_equal_to_subtotal_is_refused_and_nothing_saved(f):
    product, customer = _product(f), _customer(f)
    before = _counts(f["org_id"])
    _too_high(_create(f, _order_body(product, customer, discount=300)), 300.0, 300.0)
    assert _counts(f["org_id"]) == before


def test_discount_above_subtotal_is_refused(f):
    product, customer = _product(f), _customer(f)
    before = _counts(f["org_id"])
    _too_high(_create(f, _order_body(product, customer, discount=1170)), 300.0, 1170.0)
    assert _counts(f["org_id"]) == before


def test_subtotal_zero_stays_as_today(f):
    product, customer = _product(f), _customer(f)
    r = _create(f, _order_body(product, customer, price=0.0))
    assert r.status_code == 201, r.text
    assert r.json()["subtotal"] == 0 and r.json()["total"] == 0


def test_create_and_deliver_is_refused_and_saves_nothing(f):
    product, customer = _product(f), _customer(f)
    before = _counts(f["org_id"])
    r = client.post(URL, json=_body(f, product, customer, qty=3, discount=300), headers={**f["ph"], **_key()})
    _too_high(r, 300.0, 300.0)
    assert _counts(f["org_id"]) == before


def test_edit_with_too_high_discount_is_refused_and_order_unchanged(f):
    product, customer = _product(f), _customer(f)
    r = _create(f, _order_body(product, customer, discount=50))
    assert r.status_code == 201, r.text
    order = r.json()
    # POST /orders invoices at once and an invoiced order cannot be edited: take the invoice
    # away so the order is editable, as a draft converted from a quotation is.
    with SessionLocal() as db:
        o = db.get(SalesOrder, order["id"])
        for inv in list(o.invoices):
            db.delete(inv)
        db.commit()
    for discount in (300, 500):
        p = client.patch(f"/orders/{order['id']}", json={"discount": discount}, headers=f["ah"])
        _too_high(p, 300.0, float(discount))
    with SessionLocal() as db:
        o = db.get(SalesOrder, order["id"])
        assert o.discount == 50 and o.total == order["total"]
    ok = client.patch(f"/orders/{order['id']}", json={"discount": 100}, headers=f["ah"])
    assert ok.status_code == 200, ok.text
    assert ok.json()["total"] == 200


def test_line_discount_100_percent_is_allowed_but_never_below_zero(f):
    product, customer = _product(f), _customer(f)
    full = _order_body(product, customer)
    full["items"][0]["discount_percent"] = 100
    r = _create(f, full)
    assert r.status_code == 201, r.text
    assert r.json()["subtotal"] == 0 and r.json()["total"] == 0          # free line: as today

    exact = _order_body(product, customer)
    exact["items"][0]["discount"] = 300                                   # = line amount: line 0
    assert _create(f, exact).status_code == 201

    before = _counts(f["org_id"])
    over = _order_body(product, customer)
    over["items"][0]["discount"] = 300.01                                 # negative line: refused
    r = _create(f, over)
    assert r.status_code == 422, r.text
    d = r.json()["detail"]
    assert d["code"] == "LINE_DISCOUNT_TOO_HIGH" and d["line_amount"] == 300.0 and d["discount"] == 300.01
    assert _counts(f["org_id"]) == before

