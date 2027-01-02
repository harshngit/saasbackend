"""Bug 2 (client points 2026-12-29): an "own"-scope Delivery Partner sees only records tied
to them -- customers of their deliveries (any status) or created by / assigned to them, the
orders they deliver, payments of those orders, their vehicles -- and all of those, with
correct totals. Another partner's records are 404. Admin is unchanged."""
import os
import sys

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from app.core.database import SessionLocal  # noqa: E402
from app.models import Role, User  # noqa: E402
from tests.test_delivery_payment_not_completed import (  # noqa: E402,F401  (wa: autouse fixture)
    _delivered, _firm, _order, _partner, client, wa,
)


def _assigned_only(f, partner):  # noqa: ANN001, ANN202
    """An order with a delivery planned for `partner` (not loaded or delivered)."""
    order = _order(f)
    r = client.post("/deliveries", json={"order_id": order["id"], "delivery_partner_id": partner["id"],
                                         "items": [{"order_item_id": order["items"][0]["id"], "planned_quantity": 2}]},
                    headers=f["h"])
    assert r.status_code == 201, r.text
    return order, r.json()["id"]


def _grant(user_id: str, **modules):  # noqa: ANN003
    """Add rights to the partner's own role (all partners of the firm share it)."""
    with SessionLocal() as db:
        role = db.get(Role, db.get(User, user_id).role_id)
        perms = dict(role.permissions or {})
        for module, actions in modules.items():
            row = dict(perms.get(module) or {})
            row.update({a: True for a in actions})
            perms[module] = row
        role.permissions = perms
        db.commit()


def _ids(r) -> set:  # noqa: ANN001
    assert r.status_code == 200, r.text
    body = r.json()
    items = body["items"] if isinstance(body, dict) else body
    return {x["id"] for x in items}


def _customer_of(order: dict) -> str:
    return order["customer_id"]


def test_partner_sees_only_their_records_and_admin_everything(wa):
    f = _firm()
    p1, p2 = _partner(f), _partner(f)
    o_done, d_done = _delivered(f, p1)                       # delivered by p1
    o_open, d_open = _assigned_only(f, p1)                   # assigned to p1, not delivered yet
    o_other, d_other = _delivered(f, p2)                     # p2's
    lonely = client.post("/customers", json={"name": "Nobody's", "phone": "9876500000"}, headers=f["h"])
    assert lonely.status_code == 201
    _grant(p1["id"], customers=["create"], sales_orders=["view"], payment_receipts=["view"])
    mine = client.post("/customers", json={"name": "Made by p1", "phone": "9876500001"}, headers=p1["h"])
    assert mine.status_code == 201, mine.text

    want = {_customer_of(o_done), _customer_of(o_open), mine.json()["id"]}
    r = client.get("/customers?page_size=100", headers=p1["h"])
    assert _ids(r) == want and r.json()["total"] == 3
    # Paging shows all of them, no gaps.
    pages = set()
    for page in (1, 2, 3):
        pages |= _ids(client.get(f"/customers?page_size=1&page={page}", headers=p1["h"]))
    assert pages == want
    # Search stays inside the scope.
    assert _ids(client.get("/customers?search=Nobody", headers=p1["h"])) == set()

    other = _customer_of(o_other)
    assert client.get(f"/customers/{other}", headers=p1["h"]).status_code == 404
    assert client.get(f"/customers/{lonely.json()['id']}", headers=p1["h"]).status_code == 404
    assert client.get(f"/customers/{other}/overview", headers=p1["h"]).status_code == 404
    assert client.get(f"/customers/{_customer_of(o_done)}", headers=p1["h"]).status_code == 200
    assert client.get(f"/customers/{_customer_of(o_open)}/overview", headers=p1["h"]).status_code == 200

    # Orders: the ones they deliver; another partner's is 404.
    assert _ids(client.get("/orders?page_size=100", headers=p1["h"])) == {o_done["id"], o_open["id"]}
    assert client.get(f"/orders/{o_other['id']}", headers=p1["h"]).status_code == 404
    assert client.get(f"/orders/{o_done['id']}", headers=p1["h"]).status_code == 200

    # Deliveries: only their own.
    assert _ids(client.get("/deliveries?page_size=100", headers=p1["h"])) == {d_done, d_open}

    # Payments: only of their orders.
    for o in (o_done, o_other):
        pay = client.post(f"/orders/{o['id']}/payments", json={"amount": 100, "payment_method": "cash"},
                          headers=f["h"])
        assert pay.status_code == 200, pay.text
    receipts = client.get("/payment-receipts?page_size=100", headers=p1["h"])
    assert receipts.status_code == 200, receipts.text
    rows = receipts.json()["items"]
    assert len(rows) == 1 and rows[0]["customer_id"] == _customer_of(o_done)

    # Vehicles: the ones of their deliveries only.
    mine_v = _ids(client.get("/vehicles?page_size=100", headers=p1["h"]))
    all_v = _ids(client.get("/vehicles?page_size=100", headers=f["h"]))
    assert len(mine_v) == 1 and mine_v < all_v
    other_v = (all_v - mine_v).pop()
    assert client.get(f"/vehicles/{other_v}", headers=p1["h"]).status_code == 404

    # Admin unchanged: everything.
    admin_c = _ids(client.get("/customers?page_size=100", headers=f["h"]))
    assert want | {other, lonely.json()["id"]} <= admin_c
    assert {o_done["id"], o_open["id"], o_other["id"]} <= _ids(client.get("/orders?page_size=100", headers=f["h"]))
