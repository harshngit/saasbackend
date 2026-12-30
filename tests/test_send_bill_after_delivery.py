"""Client points 1229, part 1: the manual Send Bill only after delivery and while money is due.

POST /orders/{id}/whatsapp/bill and its alias /orders/{id}/send-bill send the BILL only when the
order is delivered or partially delivered (order fulfilment_status, or one of its deliveries)
AND a balance is due. Otherwise 409 NOT_DELIVERED / NOTHING_DUE, nothing is sent and no
whatsapp_messages row is written. MSG91 mocked at the HTTP boundary; sends inline."""
import os
import sys

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from tests.test_auto_bill_and_send_bill import _confirm  # noqa: E402
from tests.test_delivery_payment_not_completed import (  # noqa: E402,F401  (wa: autouse fixture)
    _bill_calls, _bills, _delivered, _firm, _order, _partner, client, wa,
)

URLS = ("/orders/{id}/whatsapp/bill", "/orders/{id}/send-bill")


def _manual(order_id: str) -> list:
    return [m for m in _bills(order_id) if m.trigger == "manual"]


def test_confirmed_only_order_is_not_delivered_on_both_urls(wa):
    f = _firm()
    order = _order(f)                                   # confirmed, no delivery yet
    for url in URLS:
        r = client.post(url.format(id=order["id"]), headers=f["h"])
        assert r.status_code == 409, r.text
        assert r.json()["detail"]["code"] == "NOT_DELIVERED"
        assert r.json()["detail"]["message"]
    assert _bills(order["id"]) == [] and _bill_calls(wa) == []


def test_in_transit_order_is_not_delivered(wa):
    f = _firm()
    partner = _partner(f)
    order, delivery_id = _delivered(f, partner, confirm=False)   # dispatched, not confirmed
    for url in URLS:
        r = client.post(url.format(id=order["id"]), headers=f["h"])
        assert r.status_code == 409 and r.json()["detail"]["code"] == "NOT_DELIVERED", r.text
    r = client.post(f"/orders/{order['id']}/send-bill", json={"delivery_id": delivery_id}, headers=f["h"])
    assert r.status_code == 409 and r.json()["detail"]["code"] == "NOT_DELIVERED", r.text
    assert _bills(order["id"]) == [] and _bill_calls(wa) == []


def test_delivered_with_balance_sends_one_message(wa):
    f = _firm()
    partner = _partner(f)
    order, _ = _delivered(f, partner)                   # the automatic bill is 1 call
    before = len(_bill_calls(wa))
    r = client.post(f"/orders/{order['id']}/whatsapp/bill", headers=f["h"])
    assert r.status_code == 200, r.text
    assert r.json()["kind"] == "bill" and r.json()["status"] == "sent" and r.json()["trigger"] == "manual"
    assert len(_manual(order["id"])) == 1 and len(_bill_calls(wa)) == before + 1


def test_partially_delivered_with_balance_sends(wa):
    f = _firm()
    partner = _partner(f)
    order, delivery_id = _delivered(f, partner, qty=2, confirm=False)
    assert _confirm(delivery_id, partner, 1).status_code == 200
    r = client.post(f"/orders/{order['id']}/send-bill", headers=f["h"])
    assert r.status_code == 200, r.text
    assert len(_manual(order["id"])) == 1


def test_delivered_fully_paid_is_nothing_due(wa):
    f = _firm()
    partner = _partner(f)
    order, delivery_id = _delivered(f, partner, confirm=False)
    pay = client.post(f"/orders/{order['id']}/payments", json={"amount": 2000, "payment_method": "cash"},
                      headers=f["h"])
    assert pay.status_code == 200, pay.text
    assert _confirm(delivery_id, partner, 2).status_code == 200
    for url in URLS:
        r = client.post(url.format(id=order["id"]), headers=f["h"])
        assert r.status_code == 409 and r.json()["detail"]["code"] == "NOTHING_DUE", r.text
    assert _bills(order["id"]) == [] and _bill_calls(wa) == []


def test_not_found_and_permission_come_first(wa):
    f = _firm()
    partner = _partner(f)
    order = _order(f)                                   # not delivered: NOT_DELIVERED would follow
    assert client.post("/orders/does-not-exist/whatsapp/bill", headers=f["h"]).status_code == 404
    other = _firm()
    assert client.post(f"/orders/{order['id']}/whatsapp/bill", headers=other["h"]).status_code == 404
    assert client.post(f"/orders/{order['id']}/send-bill", headers=partner["h"]).status_code == 403
    r = client.post(f"/orders/{order['id']}/send-bill", json={"delivery_id": "nope"}, headers=f["h"])
    assert r.status_code == 404, r.text
    assert _bills(order["id"]) == []
