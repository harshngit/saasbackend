"""Sushil's dev case (order SO-10001-2026-0022): total 3599, 100 approved through Collect Payment,
3499 recorded through Collect Payment and waiting for approval.

Collect Payment money is a delivery_collections row with no delivery and no order, split over
the customer's open invoices (oldest first) when recorded; approval records a CustomerPayment
with no order_id, allocated to those invoices. Covered here:
- the bill's Paid so far / Balance Due count approved Collect Payment money (invoice.amount_paid);
- manual Send Bill answers 409 COLLECTION_PENDING_APPROVAL when the pending part that reaches
  this order covers the balance; a part cover still sends, with the approved figures only;
- the automatic bill at delivery confirm is skipped (a "skipped" row says why) when pending
  Collect Payment money covers the balance, and sent when there is none or only a part;
- a customer's pending money that goes to an OLDER invoice first never blocks the newer order;
- another customer's pending money never blocks. MSG91 mocked."""
import os
import sys
import uuid

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from app.core import whatsapp_pdf  # noqa: E402
from app.core.database import SessionLocal  # noqa: E402
from app.models import DeliveryCollection, SalesOrder  # noqa: E402
from app.services import whatsapp_service  # noqa: E402
from tests.test_delivery_payment_not_completed import (  # noqa: E402,F401  (wa: autouse fixture)
    PHONE, _bill_calls, _bills, _firm, _partner, _render_text, client, wa,
)

PRICE = 3599.0


def _customer(f):  # noqa: ANN001, ANN202
    c = client.post("/customers", json={"name": f"Sushil Test {uuid.uuid4().hex[:4]}", "phone": PHONE}, headers=f["h"])
    assert c.status_code == 201, c.text
    return c.json()["id"]


def _order(f, customer_id, price=PRICE):  # noqa: ANN001, ANN202
    p = client.post("/products", json={"name": f"Item {uuid.uuid4().hex[:4]}", "pricing": {"selling_price": price},
                                       "opening_stock": 100}, headers=f["h"])
    assert p.status_code == 201, p.text
    r = client.post("/orders", json={"customer_id": customer_id, "fulfilment_method": "delivery",
                                     "delivery_address": "1 MG Road",
                                     "items": [{"product_id": p.json()["id"], "quantity": 1, "unit_price": price}]},
                    headers=f["h"])
    assert r.status_code == 201, r.text
    order = r.json()
    if order["status"] == "draft":
        assert client.post(f"/orders/{order['id']}/confirm", headers=f["h"]).status_code == 200
    return order


def _ship(f, partner, order, confirm=True):  # noqa: ANN001, ANN202
    """Plan, load and (optionally) confirm the whole order delivered, with nothing collected."""
    veh = client.post("/vehicles", json={"vehicle_number": f"MH12-{uuid.uuid4().hex[:4].upper()}",
                                         "vehicle_type": "Truck"}, headers=f["h"])
    assert veh.status_code == 201, veh.text
    r = client.post("/deliveries", json={"order_id": order["id"], "delivery_partner_id": partner["id"],
                                         "vehicle_id": veh.json()["id"],
                                         "items": [{"order_item_id": order["items"][0]["id"], "planned_quantity": 1}]},
                    headers=f["h"])
    assert r.status_code == 201, r.text
    d = r.json()
    line = d["items"][0]["id"]
    assert client.post(f"/deliveries/{d['id']}/accept", headers=partner["h"]).status_code == 200
    assert client.post(f"/deliveries/{d['id']}/pick", json={"items": [
        {"delivery_item_id": line, "picked_quantity": 1}]}, headers=f["h"]).status_code == 200
    assert client.post(f"/deliveries/{d['id']}/ready", headers=f["h"]).status_code == 200
    assert client.post(f"/deliveries/{d['id']}/load", json={}, headers=f["h"]).status_code == 200
    assert client.patch(f"/deliveries/by-id/{d['id']}", json={"status": "in_transit"},
                        headers=f["h"]).status_code == 200
    if confirm:
        _confirm(partner, d)
    return d


def _confirm(partner, d):  # noqa: ANN001, ANN202
    body = {"items": [{"delivery_item_id": d["items"][0]["id"], "delivered_quantity": 1}]}
    r = client.post(f"/deliveries/{d['id']}/confirm", json=body, headers=partner["h"])
    assert r.status_code == 200, r.text


def _invoice(f, order_id):  # noqa: ANN001, ANN202
    r = client.post(f"/invoices/orders/{order_id}/invoice", headers=f["h"])
    assert r.status_code == 201, r.text
    return r.json()


def _collect(h, customer_id, amount):  # noqa: ANN001, ANN202
    r = client.post(f"/collect-payment/customers/{customer_id}/collections",
                    json={"amount": amount, "payment_mode": "cash"}, headers=h)
    assert r.status_code == 201, r.text
    body = r.json()
    with SessionLocal() as db:
        c = db.get(DeliveryCollection, body["id"])
        assert c.delivery_id is None and c.sales_order_id is None and c.reconciliation_status == "recorded"
    return body["id"]


def _approve(f, coll_id):  # noqa: ANN001, ANN202
    r = client.post(f"/deliveries/collections/{coll_id}/reconcile", headers=f["h"])
    assert r.status_code == 200, r.text


def _figures(order_id):  # noqa: ANN001, ANN202
    with SessionLocal() as db:
        order = db.get(SalesOrder, order_id)
        total, balance = whatsapp_service.bill_figures(db, order)
        doc, values, _ = whatsapp_service.build_bill(db, order, None)
        return {"total": total, "paid": whatsapp_service.bill_paid(db, order), "balance": balance,
                "pending": whatsapp_service.pending_collections(db, order), "doc": doc, "values": values}


def _send(f, order_id):  # noqa: ANN001, ANN202
    return client.post(f"/orders/{order_id}/whatsapp/bill", headers=f["h"])


def _sushil_order(f, partner):  # noqa: ANN001, ANN202
    """Delivered, invoiced, 100 approved through Collect Payment."""
    cust = _customer(f)
    order = _order(f, cust)
    assert float(order["total"]) == PRICE, order["total"]
    _ship(f, partner, order)
    _invoice(f, order["id"])
    _approve(f, _collect(f["h"], cust, 100))
    return cust, order


# ------------------------------------------------------------------ Sushil's case


def test_sushil_case_bill_shows_approved_100_and_manual_send_is_refused(wa):
    f = _firm()
    partner = _partner(f)
    cust, order = _sushil_order(f, partner)
    _collect(f["h"], cust, 3499)                              # waiting for approval

    fig = _figures(order["id"])
    assert (fig["total"], fig["paid"], fig["balance"], fig["pending"]) == (3599.0, 100.0, 3499.0, 3499.0)
    rows = fig["doc"]["payment_summary"]["rows"]
    assert [r[0] for r in rows] == ["Total Amount", "Paid so far", "Balance Due"]
    assert rows[1][1] == whatsapp_pdf.money(100) and rows[2][1] == whatsapp_pdf.money(3499)
    assert fig["doc"]["headline_amount"] == 3499.0
    text = _render_text(fig["doc"])
    assert "Paid so far" in text and whatsapp_pdf.money(100) in text

    bills, calls = len(_bills(order["id"])), len(_bill_calls(wa))
    for url in ("/orders/{id}/whatsapp/bill", "/orders/{id}/send-bill"):
        r = client.post(url.format(id=order["id"]), headers=f["h"])
        assert r.status_code == 409, r.text
        d = r.json()["detail"]
        assert d["code"] == "COLLECTION_PENDING_APPROVAL"
        assert d["pending_amount"] == 3499.0 and d["balance_due"] == 3499.0
    assert len(_bills(order["id"])) == bills and len(_bill_calls(wa)) == calls   # nothing sent or saved


def test_pending_part_of_the_balance_still_sends_with_approved_figures(wa):
    f = _firm()
    partner = _partner(f)
    cust, order = _sushil_order(f, partner)
    _collect(f["h"], cust, 1000)                              # covers only part of 3499
    fig = _figures(order["id"])
    assert (fig["paid"], fig["balance"], fig["pending"]) == (100.0, 3499.0, 1000.0)
    calls = len(_bill_calls(wa))
    r = _send(f, order["id"])
    assert r.status_code == 200 and r.json()["status"] == "sent", r.text
    assert len(_bill_calls(wa)) == calls + 1
    assert fig["values"]["balance_due"] == whatsapp_service._amount_text(3499)   # pending not taken off


def test_without_pending_the_bill_shows_paid_so_far_and_sends(wa):
    f = _firm()
    partner = _partner(f)
    _, order = _sushil_order(f, partner)
    assert _figures(order["id"])["balance"] == 3499.0
    r = _send(f, order["id"])
    assert r.status_code == 200 and r.json()["status"] == "sent", r.text


# ------------------------------------------------------------------ automatic bill at confirm


def _auto_case(f, partner, pending):  # noqa: ANN001, ANN202
    """An order cannot be invoiced before it is delivered, so the confirm runs with WhatsApp off
    (no automatic bill queued), then the order is invoiced, `pending` is recorded through
    Collect Payment, and the automatic bill decision that runs after a confirm commits
    (whatsapp_service._auto_bill, what the after-commit dispatch calls) runs for that delivery."""
    from unittest.mock import patch
    from app.core.config import settings
    cust = _customer(f)
    order = _order(f, cust)
    with patch.object(settings, "whatsapp_enabled", False):
        d = _ship(f, partner, order)
    assert _bills(order["id"]) == []
    _invoice(f, order["id"])
    if pending:
        _collect(f["h"], cust, pending)
    with SessionLocal() as db:
        whatsapp_service._auto_bill(db, f["org_id"], order["id"], d["id"])
    return order, d


def test_auto_bill_skipped_when_pending_collect_payment_covers_the_balance(wa):
    f = _firm()
    partner = _partner(f)
    calls = len(_bill_calls(wa))
    order, d = _auto_case(f, partner, PRICE)
    assert len(_bill_calls(wa)) == calls                      # nothing sent
    rows = _bills(order["id"])
    assert len(rows) == 1 and rows[0].status == "skipped" and rows[0].trigger == "auto"
    assert rows[0].payment_id == d["id"]
    assert rows[0].error.startswith("COLLECTION_PENDING_APPROVAL")
    assert "3599.00" in rows[0].error


def test_auto_bill_sent_once_without_pending(wa):
    f = _firm()
    partner = _partner(f)
    calls = len(_bill_calls(wa))
    order, _ = _auto_case(f, partner, 0)
    assert len(_bill_calls(wa)) == calls + 1
    assert [b.status for b in _bills(order["id"])] == ["sent"]


def test_auto_bill_sent_when_pending_covers_only_part(wa):
    f = _firm()
    partner = _partner(f)
    calls = len(_bill_calls(wa))
    order, _ = _auto_case(f, partner, 1000)
    assert len(_bill_calls(wa)) == calls + 1
    assert [b.status for b in _bills(order["id"])] == ["sent"]
    assert _figures(order["id"])["balance"] == PRICE          # pending not taken off


# ------------------------------------------------------------------ which order the money reaches


def test_pending_money_for_the_older_invoice_does_not_block_the_newer_order(wa):
    f = _firm()
    partner = _partner(f)
    cust = _customer(f)
    older = _order(f, cust, price=2000.0)
    _ship(f, partner, older)
    _invoice(f, older["id"])
    newer = _order(f, cust, price=PRICE)
    _ship(f, partner, newer)
    _invoice(f, newer["id"])
    _collect(f["h"], cust, 2000)                              # oldest first: all of it on the older invoice
    assert _figures(older["id"])["pending"] == 2000.0
    assert _figures(newer["id"])["pending"] == 0.0            # never counted twice
    r = _send(f, newer["id"])
    assert r.status_code == 200 and r.json()["status"] == "sent", r.text
    blocked = _send(f, older["id"])
    assert blocked.status_code == 409 and blocked.json()["detail"]["code"] == "COLLECTION_PENDING_APPROVAL"


def test_spill_over_counts_only_the_part_that_reaches_the_order(wa):
    f = _firm()
    partner = _partner(f)
    cust = _customer(f)
    older = _order(f, cust, price=2000.0)
    _ship(f, partner, older)
    _invoice(f, older["id"])
    newer = _order(f, cust, price=PRICE)
    _ship(f, partner, newer)
    _invoice(f, newer["id"])
    _collect(f["h"], cust, 2000 + PRICE)                      # pays the older one, then all of the newer
    assert _figures(older["id"])["pending"] == 2000.0
    assert _figures(newer["id"])["pending"] == PRICE
    assert _send(f, newer["id"]).status_code == 409


def test_another_customers_pending_money_never_blocks(wa):
    f = _firm()
    partner = _partner(f)
    mine = _customer(f)
    order = _order(f, mine)
    _ship(f, partner, order)
    _invoice(f, order["id"])
    other = _customer(f)
    other_order = _order(f, other)
    _ship(f, partner, other_order)
    _invoice(f, other_order["id"])
    _collect(f["h"], other, PRICE)
    assert _figures(order["id"])["pending"] == 0.0
    r = _send(f, order["id"])
    assert r.status_code == 200 and r.json()["status"] == "sent", r.text
