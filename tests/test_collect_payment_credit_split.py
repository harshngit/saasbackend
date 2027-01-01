"""Collect Payment split with the customer's unattached credit (Sushil's dev shape, 31 Dec).

Dev shape: three delivered orders of 2000, each invoiced. Invoice 1 has 500 paid on it; the
customer also holds 2000 of credit on no invoice (an advance / unallocated payment), so the
ledger outstanding is 3500 while the invoices' own dues are 1500, 2000, 2000. The order
screen applies the credit oldest first: it shows 0, 1500, 2000.

Before: the Collect Payment split used the raw invoice dues, so 3500 collected went 1500 on
invoice 1 (shown as paid) and 2000 on invoice 2 -- nothing on the newest order, whose bill
was then sent although everything owed had been collected. Now the split uses the order
screen's figure. MSG91 mocked."""
import os
import sys

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from app.core.database import SessionLocal  # noqa: E402
from app.models import Customer, DeliveryCollection, Invoice  # noqa: E402
from app.services import payment_service  # noqa: E402
from tests.test_bill_collect_payment_pending import (  # noqa: E402,F401  (wa: autouse fixture)
    _approve, _customer, _figures, _invoice, _order, _send, _ship, client, wa,
)
from tests.test_delivery_payment_not_completed import _firm, _partner  # noqa: E402


def _post_collect(h, customer_id, amount):  # noqa: ANN001, ANN202
    return client.post(f"/collect-payment/customers/{customer_id}/collections",
                       json={"amount": amount, "payment_mode": "cash"}, headers=h)


def _allocs(coll_id):  # noqa: ANN001, ANN202
    with SessionLocal() as db:
        c = db.get(DeliveryCollection, coll_id)
        return {a.invoice_id: round(a.amount, 2) for a in c.allocations}


def _screen(f, order_id):  # noqa: ANN001, ANN202
    r = client.get(f"/orders/{order_id}", headers=f["h"])
    assert r.status_code == 200, r.text
    return float(r.json()["remaining_balance"])


def _dev_shape(f, partner, credit=2000.0, paid_on_first=500.0):  # noqa: ANN001, ANN202
    """-> (customer id, [orders], [invoice ids]) in the dev shape."""
    cust = _customer(f)
    orders, invs = [], []
    for _ in range(3):
        o = _order(f, cust, price=2000.0)
        _ship(f, partner, o)
        invs.append(_invoice(f, o["id"])["id"])
        orders.append(o)
    with SessionLocal() as db:
        first = db.get(Invoice, invs[0])
        first.amount_paid = paid_on_first
        first.status = "partial"
        c = db.get(Customer, cust)
        c.outstanding_balance = round(float(c.outstanding_balance or 0) - paid_on_first - credit, 2)
        db.commit()
        assert c.outstanding_balance == 6000.0 - paid_on_first - credit
    return cust, orders, invs


def _search_pending(partner, cust):  # noqa: ANN001, ANN202
    with SessionLocal() as db:
        name = db.get(Customer, cust).name
    rows = client.get("/collect-payment/customers", params={"q": name}, headers=partner["h"]).json()
    return [r["pending_amount"] for r in rows if r["id"] == cust][0]


def test_dev_shape_order_screen_and_collectable(wa):
    f = _firm()
    partner = _partner(f)
    cust, orders, _ = _dev_shape(f, partner)
    assert [_screen(f, o["id"]) for o in orders] == [0.0, 1500.0, 2000.0]
    assert _search_pending(partner, cust) == 3500.0


def test_full_collectable_lands_on_the_really_unpaid_invoices_and_blocks_the_newest_bill(wa):
    f = _firm()
    partner = _partner(f)
    cust, orders, invs = _dev_shape(f, partner)
    r = _post_collect(partner["h"], cust, 3500)
    assert r.status_code == 201, r.text
    split = _allocs(r.json()["id"])
    assert split == {invs[1]: 1500.0, invs[2]: 2000.0}          # nothing on the invoice shown as paid
    assert round(sum(split.values()), 2) == 3500.0
    # Send Bill now matches the order screen
    newest = _send(f, orders[2]["id"])
    assert newest.status_code == 409, newest.text
    d = newest.json()["detail"]
    assert d["code"] == "COLLECTION_PENDING_APPROVAL" and d["pending_amount"] == 2000.0 and d["balance_due"] == 2000.0
    middle = _send(f, orders[1]["id"]).json()["detail"]
    assert middle["code"] == "COLLECTION_PENDING_APPROVAL" and middle["balance_due"] == 1500.0
    assert _send(f, orders[0]["id"]).json()["detail"]["code"] == "NOTHING_DUE"
    # approval uses the stored rows
    _approve(f, r.json()["id"])
    with SessionLocal() as db:
        assert [round(db.get(Invoice, i).amount_paid, 2) for i in invs] == [500.0, 1500.0, 2000.0]
    assert _send(f, orders[2]["id"]).json()["detail"]["code"] == "NOTHING_DUE"


def test_bill_figures_match_the_order_screen(wa):
    f = _firm()
    partner = _partner(f)
    _, orders, _ = _dev_shape(f, partner)
    for o in orders:
        fig = _figures(o["id"])
        assert fig["balance"] == _screen(f, o["id"]), (o["order_number"], fig["balance"])
    assert [_figures(o["id"])["balance"] for o in orders] == [0.0, 1500.0, 2000.0]


def test_part_collection_goes_to_the_oldest_really_unpaid_invoice(wa):
    f = _firm()
    partner = _partner(f)
    cust, orders, invs = _dev_shape(f, partner)
    r = _post_collect(partner["h"], cust, 1000)
    assert r.status_code == 201, r.text
    assert _allocs(r.json()["id"]) == {invs[1]: 1000.0}
    sent = _send(f, orders[2]["id"])                            # the newest is not covered: bill goes out
    assert sent.status_code == 200 and sent.json()["status"] == "sent", sent.text


def test_second_waiting_collection_skips_money_already_placed(wa):
    f = _firm()
    partner = _partner(f)
    cust, _, invs = _dev_shape(f, partner)
    one = _post_collect(partner["h"], cust, 1500)
    two = _post_collect(partner["h"], cust, 2000)
    assert one.status_code == 201 and two.status_code == 201, (one.text, two.text)
    assert _allocs(one.json()["id"]) == {invs[1]: 1500.0}
    assert _allocs(two.json()["id"]) == {invs[2]: 2000.0}       # not on invoice 2 again


def test_over_collection_still_refused(wa):
    f = _firm()
    partner = _partner(f)
    cust, _, _ = _dev_shape(f, partner)
    over = _post_collect(partner["h"], cust, 3500.5)
    assert over.status_code == 422 and over.json()["detail"]["code"] == "AMOUNT_OVER_PENDING"
    assert _post_collect(partner["h"], cust, 3000).status_code == 201
    again = _post_collect(partner["h"], cust, 600)
    assert again.status_code == 422 and again.json()["detail"]["pending_amount"] == 500.0


def test_without_credit_the_split_is_exactly_as_before(wa):
    f = _firm()
    partner = _partner(f)
    cust = _customer(f)
    invs = []
    for _ in range(2):
        o = _order(f, cust, price=2000.0)
        _ship(f, partner, o)
        invs.append(_invoice(f, o["id"])["id"])
    with SessionLocal() as db:
        before = payment_service.split_over(
            [db.get(Invoice, i) for i in invs], 2500.0)
        expected = {inv.id: part for inv, part in before}
    r = _post_collect(partner["h"], cust, 2500)
    assert r.status_code == 201, r.text
    assert _allocs(r.json()["id"]) == expected == {invs[0]: 2000.0, invs[1]: 500.0}


def test_opening_balance_without_invoices_still_accepted_unallocated(wa):
    f = _firm()
    partner = _partner(f)
    cust = _customer(f)
    with SessionLocal() as db:
        c = db.get(Customer, cust)
        c.opening_balance = c.outstanding_balance = 1200.0
        db.commit()
    r = _post_collect(partner["h"], cust, 1000)
    assert r.status_code == 201, r.text
    assert _allocs(r.json()["id"]) == {}
