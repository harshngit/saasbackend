"""Invoice WhatsApp message (order_invoice_pdf): paid_amount / balance_due are the bill's
figures (whatsapp_service.bill_figures), so an approved Collect Payment collection (a
customer payment with no order_id) counts as paid (Sushil's Part A, item 1). MSG91 mocked."""
import os
import sys

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from app.core.database import SessionLocal  # noqa: E402
from app.models import Invoice, SalesOrder  # noqa: E402
from app.services import whatsapp_service  # noqa: E402
from tests.test_bill_collect_payment_pending import (  # noqa: E402,F401  (wa: autouse fixture)
    PRICE, _approve, _collect, _customer, _invoice, _order, _ship, client, wa,
)
from tests.test_delivery_payment_not_completed import _firm, _partner  # noqa: E402


def _money(v):  # noqa: ANN001, ANN202
    return whatsapp_service._amount_text(v)


def _invoice_values(order_id, invoice_id):  # noqa: ANN001, ANN202
    with SessionLocal() as db:
        order = db.get(SalesOrder, order_id)
        _, values, _ = whatsapp_service.build_invoice(db, order, db.get(Invoice, invoice_id))
        total, balance = whatsapp_service.bill_figures(db, order)
        _, bill_values, _ = whatsapp_service.build_bill(db, order, None)
        return values, total, balance, bill_values


def _delivered_invoiced(f, partner):  # noqa: ANN001, ANN202
    cust = _customer(f)
    order = _order(f, cust)
    _ship(f, partner, order)
    inv = _invoice(f, order["id"])
    return cust, order, inv


def _pay_order(f, order_id, amount):  # noqa: ANN001, ANN202
    r = client.post(f"/orders/{order_id}/payments", json={"amount": amount, "payment_method": "cash"},
                    headers=f["h"])
    assert r.status_code in (200, 201), r.text


def test_approved_collect_payment_counts_as_paid_like_the_bill(wa):
    f = _firm()
    partner = _partner(f)
    cust, order, inv = _delivered_invoiced(f, partner)
    _approve(f, _collect(f["h"], cust, 100))
    values, total, balance, bill_values = _invoice_values(order["id"], inv["id"])
    assert balance == PRICE - 100
    assert values["paid_amount"] == _money(100)
    assert values["balance_due"] == _money(PRICE - 100) == bill_values["balance_due"]


def test_no_payments(wa):
    f = _firm()
    partner = _partner(f)
    _, order, inv = _delivered_invoiced(f, partner)
    values, total, balance, bill_values = _invoice_values(order["id"], inv["id"])
    assert values["paid_amount"] == _money(0)
    assert values["balance_due"] == _money(PRICE) == bill_values["balance_due"]


def test_part_payment_on_the_order(wa):
    f = _firm()
    partner = _partner(f)
    _, order, inv = _delivered_invoiced(f, partner)
    _pay_order(f, order["id"], 500)
    values, total, balance, bill_values = _invoice_values(order["id"], inv["id"])
    assert values["paid_amount"] == _money(500)
    assert values["balance_due"] == _money(PRICE - 500) == bill_values["balance_due"]


def test_fully_paid_mixed_order_payment_and_collect_payment(wa):
    f = _firm()
    partner = _partner(f)
    cust, order, inv = _delivered_invoiced(f, partner)
    _pay_order(f, order["id"], 599)
    _approve(f, _collect(f["h"], cust, PRICE - 599))
    values, total, balance, _ = _invoice_values(order["id"], inv["id"])
    assert balance == 0.0
    assert values["paid_amount"] == _money(PRICE)
    assert values["balance_due"] == _money(0)
