"""Client points 1229, item 3: manual Send Bill while collected money waits for approval.

After NOT_DELIVERED and NOTHING_DUE: when collections for the order that are still waiting
for approval (delivery_collections.reconciliation_status "recorded") cover the balance due,
POST /orders/{id}/whatsapp/bill and /send-bill answer 409 COLLECTION_PENDING_APPROVAL with
pending_amount and balance_due, and send / save nothing. A part cover still sends; the bill
shows the approved figures (pending money is not taken off). MSG91 mocked."""
import os
import sys

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from app.core.database import SessionLocal  # noqa: E402
from app.models import DeliveryCollection  # noqa: E402
from tests.test_delivery_payment_not_completed import (  # noqa: E402,F401  (wa: autouse fixture)
    _bill_calls, _bills, _delivered, _firm, _partner, client, wa,
)

URLS = ("/orders/{id}/whatsapp/bill", "/orders/{id}/send-bill")


def _collections(delivery_id):  # noqa: ANN001, ANN202
    with SessionLocal() as db:
        return [(c.id, c.amount, c.reconciliation_status)
                for c in db.query(DeliveryCollection).filter(DeliveryCollection.delivery_id == delivery_id)]


def test_full_pending_collection_blocks_the_manual_bill(wa):
    f = _firm()
    partner = _partner(f)
    probe, _ = _delivered(f, _partner(f), confirm=False)   # the same order's total, on another run
    total = float(probe["total"])
    order, delivery_id = _delivered(f, partner, payment=total)        # all collected, waiting for approval
    assert [c[2] for c in _collections(delivery_id)] == ["recorded"]
    assert _bills(order["id"]) == []                                 # automatic bill: skipped (collected)
    calls = len(_bill_calls(wa))
    for url in URLS:
        r = client.post(url.format(id=order["id"]), headers=f["h"])
        assert r.status_code == 409, r.text
        d = r.json()["detail"]
        assert d["code"] == "COLLECTION_PENDING_APPROVAL"
        assert d["pending_amount"] == total and d["balance_due"] == total
        assert d["message"]
    assert _bills(order["id"]) == [] and len(_bill_calls(wa)) == calls   # nothing sent, nothing saved


def test_partly_covering_pending_collection_still_sends(wa):
    f = _firm()
    partner = _partner(f)
    order, delivery_id = _delivered(f, partner, payment=500)           # 500 of the total, waiting
    total = float(order["total"])
    calls = len(_bill_calls(wa))
    r = client.post(f"/orders/{order['id']}/whatsapp/bill", headers=f["h"])
    assert r.status_code == 200 and r.json()["status"] == "sent", r.text
    assert len(_bill_calls(wa)) == calls + 1
    sent = _bill_calls(wa)[-1]
    params = str(sent["payload"]["template"])
    assert f"{total:,.0f}" in params or f"{total:.2f}" in params or str(int(total)) in params


def test_after_approval_the_answer_is_nothing_due(wa):
    f = _firm()
    partner = _partner(f)
    probe, _ = _delivered(f, _partner(f), confirm=False)   # the same order's total, on another run
    order, delivery_id = _delivered(f, partner, payment=float(probe["total"]))
    (coll_id, _, _), = _collections(delivery_id)
    ok = client.post(f"/deliveries/collections/{coll_id}/reconcile", headers=f["h"])
    assert ok.status_code == 200, ok.text
    r = client.post(f"/orders/{order['id']}/whatsapp/bill", headers=f["h"])
    assert r.status_code == 409 and r.json()["detail"]["code"] == "NOTHING_DUE", r.text


def test_not_delivered_still_comes_first(wa):
    f = _firm()
    partner = _partner(f)
    order, _ = _delivered(f, partner, confirm=False)
    r = client.post(f"/orders/{order['id']}/whatsapp/bill", headers=f["h"])
    assert r.status_code == 409 and r.json()["detail"]["code"] == "NOT_DELIVERED"
