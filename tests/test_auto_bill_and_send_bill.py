"""Bug 1 (client points 2026-12-29): the BILL goes out automatically, plus a manual Send Bill.

Automatic: a delivery confirmed delivered / partially delivered, nothing collected on it and
a balance due on the order (an earlier payment / advance does not stop it) -> the same BILL as
POST /deliveries/{id}/payment-not-completed, once per delivery, after the commit; it never
fails the confirm. Manual: POST /orders/{id}/whatsapp/bill (alias /orders/{id}/send-bill),
Send Invoice's permission, always sends. MSG91 mocked at the HTTP boundary; sends inline."""
import os
import sys

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from app.core.database import SessionLocal  # noqa: E402
from app.models import Customer, Delivery, SalesOrder, WhatsAppMessage  # noqa: E402
from app.services import whatsapp_service  # noqa: E402
from tests.test_delivery_payment_not_completed import (  # noqa: E402,F401  (wa: autouse fixture)
    _act, _bill_calls, _bills, _delivered, _firm, _partner, client, wa,
)


def _line(delivery_id: str) -> str:
    with SessionLocal() as db:
        return db.get(Delivery, delivery_id).items[0].id


def _confirm(delivery_id: str, partner: dict, qty: int, payment: float | None = None):  # noqa: ANN202
    body = {"items": [{"delivery_item_id": _line(delivery_id), "delivered_quantity": qty}]}
    if payment:
        body.update(payment_amount=payment, payment_method="cash")
    return client.post(f"/deliveries/{delivery_id}/confirm", json=body, headers=partner["h"])


def _auto(order_id: str) -> list[WhatsAppMessage]:
    return [m for m in _bills(order_id) if m.trigger == "auto"]


def test_auto_bill_on_delivered_unpaid(wa):
    f = _firm()
    partner = _partner(f)
    order, delivery_id = _delivered(f, partner)
    rows = _auto(order["id"])
    assert len(rows) == 1 and rows[0].status == "sent" and rows[0].payment_id == delivery_id
    assert len(_bill_calls(wa)) == 1


def test_auto_bill_on_partially_delivered_unpaid(wa):
    f = _firm()
    partner = _partner(f)
    order, delivery_id = _delivered(f, partner, qty=2, confirm=False)
    r = _confirm(delivery_id, partner, 1)
    assert r.status_code == 200, r.text
    with SessionLocal() as db:
        assert db.get(Delivery, delivery_id).status == "partially_delivered"
    assert len(_auto(order["id"])) == 1 and len(_bill_calls(wa)) == 1


def test_no_bill_when_fully_paid(wa):
    f = _firm()
    partner = _partner(f)
    order, delivery_id = _delivered(f, partner, confirm=False)
    pay = client.post(f"/orders/{order['id']}/payments", json={"amount": 2000, "payment_method": "cash"},
                      headers=f["h"])
    assert pay.status_code == 200, pay.text
    assert _confirm(delivery_id, partner, 2).status_code == 200
    assert _auto(order["id"]) == [] and _bill_calls(wa) == []


def test_no_bill_when_something_was_collected(wa):
    f = _firm()
    partner = _partner(f)
    order, delivery_id = _delivered(f, partner, payment=500)
    assert _auto(order["id"]) == [] and _bill_calls(wa) == []


def test_auto_bill_when_an_advance_was_paid_earlier_and_a_balance_is_due(wa):
    f = _firm()
    partner = _partner(f)
    order, delivery_id = _delivered(f, partner, confirm=False)
    pay = client.post(f"/orders/{order['id']}/payments", json={"amount": 500, "payment_method": "cash"},
                      headers=f["h"])
    assert pay.status_code == 200, pay.text
    assert _confirm(delivery_id, partner, 2).status_code == 200
    rows = _auto(order["id"])
    assert len(rows) == 1 and rows[0].status == "sent" and rows[0].payment_id == delivery_id
    calls = _bill_calls(wa)
    assert len(calls) == 1
    comps = calls[0]["payload"]["template"]["to_and_components"][0]["components"]
    assert comps["body_5"]["value"] == "1,500.00"          # the balance after the advance
    # Repeating the confirm is a replay: still one automatic bill.
    assert _confirm(delivery_id, partner, 2).status_code == 200
    assert len(_auto(order["id"])) == 1 and len(_bill_calls(wa)) == 1


def test_no_bill_when_the_balance_is_zero_after_an_advance(wa):
    f = _firm()
    partner = _partner(f)
    order, delivery_id = _delivered(f, partner, confirm=False)
    for amount in (500, 1500):
        assert client.post(f"/orders/{order['id']}/payments", json={"amount": amount, "payment_method": "cash"},
                           headers=f["h"]).status_code == 200
    assert _confirm(delivery_id, partner, 2).status_code == 200
    assert _auto(order["id"]) == [] and _bill_calls(wa) == []


def test_no_bill_when_collected_at_this_delivery_after_an_advance(wa):
    f = _firm()
    partner = _partner(f)
    order, delivery_id = _delivered(f, partner, confirm=False)
    assert client.post(f"/orders/{order['id']}/payments", json={"amount": 500, "payment_method": "cash"},
                       headers=f["h"]).status_code == 200
    r = _confirm(delivery_id, partner, 2, payment=300)          # part collected now, balance still due
    assert r.status_code == 200, r.text
    assert _auto(order["id"]) == [] and _bill_calls(wa) == []


def test_no_duplicate_bill_on_repeated_confirm(wa):
    f = _firm()
    partner = _partner(f)
    order, delivery_id = _delivered(f, partner, qty=2, confirm=False)
    assert _confirm(delivery_id, partner, 1).status_code == 200      # partial: bill
    again = _confirm(delivery_id, partner, 1)                         # double tap / retry
    assert again.status_code == 200, again.text
    later = _confirm(delivery_id, partner, 2)                         # a later confirm of the same delivery
    assert later.status_code in (200, 400, 409), later.text
    assert len(_auto(order["id"])) == 1 and len(_bill_calls(wa)) == 1
    # The old app button after that: recorded, nothing sent again.
    r = _act(delivery_id, partner["h"])
    assert r.status_code == 200, r.text
    assert len(_bill_calls(wa)) == 1 and len(_bills(order["id"])) == 1


def test_confirm_succeeds_when_the_bill_fails(wa, monkeypatch):
    f = _firm()
    partner = _partner(f)

    def boom(*a, **k):  # noqa: ANN002, ANN003
        raise RuntimeError("PDF engine down")

    monkeypatch.setattr(whatsapp_service, "build_bill", boom)
    order, delivery_id = _delivered(f, partner)                        # asserts the confirm is 200
    rows = _auto(order["id"])
    assert len(rows) == 1 and rows[0].status == "failed" and rows[0].error == whatsapp_service.DOCUMENT_FAILED


def test_confirm_succeeds_when_the_auto_bill_crashes(wa, monkeypatch):
    f = _firm()
    partner = _partner(f)

    def boom(*a, **k):  # noqa: ANN002, ANN003
        raise RuntimeError("unexpected")

    monkeypatch.setattr(whatsapp_service, "_auto_bill_locked", boom)
    order, delivery_id = _delivered(f, partner)
    rows = _auto(order["id"])
    assert len(rows) == 1 and rows[0].status == "failed" and _bill_calls(wa) == []


def test_old_endpoint_after_auto_bill_is_idempotent(wa):
    f = _firm()
    partner = _partner(f)
    order, delivery_id = _delivered(f, partner)
    first, second = _act(delivery_id, partner["h"]), _act(delivery_id, partner["h"])
    assert first.status_code == second.status_code == 200
    assert first.json()["whatsapp_message"]["status"] == "sent" and second.json()["already_recorded"] is True
    assert len(_bill_calls(wa)) == 1 and len(_bills(order["id"])) == 1


def test_manual_send_bill_sends_and_resends(wa):
    f = _firm()
    partner = _partner(f)
    order, delivery_id = _delivered(f, partner)                        # auto bill: 1
    r = client.post(f"/orders/{order['id']}/whatsapp/bill", headers=f["h"])
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["kind"] == "bill" and body["status"] == "sent" and body["trigger"] == "manual"
    r2 = client.post(f"/orders/{order['id']}/send-bill", json={"delivery_id": delivery_id}, headers=f["h"])
    assert r2.status_code == 200 and r2.json()["status"] == "sent"
    assert len(_bill_calls(wa)) == 3
    assert len([m for m in _bills(order["id"]) if m.trigger == "manual"]) == 2


def test_manual_send_bill_errors_and_permission(wa):
    f = _firm()
    partner = _partner(f)
    order, delivery_id = _delivered(f, partner)
    # A Delivery Partner has no Orders > Edit (Send Invoice's permission).
    assert client.post(f"/orders/{order['id']}/whatsapp/bill", headers=partner["h"]).status_code == 403
    with SessionLocal() as db:
        db.get(Customer, db.get(SalesOrder, order["id"]).customer_id).phone = None
        db.commit()
    r = client.post(f"/orders/{order['id']}/whatsapp/bill", headers=f["h"])
    assert r.status_code == 422 and r.json()["detail"]["code"] == "NO_PHONE"
    pay = client.post(f"/orders/{order['id']}/payments", json={"amount": 2000, "payment_method": "cash"},
                      headers=f["h"])
    assert pay.status_code == 200, pay.text
    r = client.post(f"/orders/{order['id']}/whatsapp/bill", headers=f["h"])
    assert r.status_code == 409 and r.json()["detail"]["code"] == "NOTHING_DUE"
