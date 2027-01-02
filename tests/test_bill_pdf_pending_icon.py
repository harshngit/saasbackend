"""Client points 1229, item 2: the bill PDF while money is due.

No green tick on a bill: an amber "pending" mark drawn with shapes instead. A part payment
adds a "Paid so far" line (Total, Paid so far, Balance Due); without one the bill keeps
Total and Balance Due only. A fully paid receipt keeps the tick; a part-paid receipt shows
the pending mark."""
import os
import sys
from unittest.mock import patch

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from app.core import whatsapp_pdf  # noqa: E402
from app.core.database import SessionLocal  # noqa: E402
from app.models import CustomerPayment, SalesOrder  # noqa: E402
from app.services import whatsapp_service  # noqa: E402
from tests.test_delivery_payment_not_completed import (  # noqa: E402,F401  (wa: autouse fixture)
    _firm, _order, _render_text, client, wa,
)


def _pay(f, order_id, amount):  # noqa: ANN001, ANN202
    r = client.post(f"/orders/{order_id}/payments", json={"amount": amount, "payment_method": "cash"},
                    headers=f["h"])
    assert r.status_code == 200, r.text


def _bill(order_id):  # noqa: ANN001, ANN202
    with SessionLocal() as db:
        doc, _, _ = whatsapp_service.build_bill(db, db.get(SalesOrder, order_id), None)
        return doc


def _receipt(order_id):  # noqa: ANN001, ANN202
    with SessionLocal() as db:
        payment = (db.query(CustomerPayment).filter(CustomerPayment.order_id == order_id)
                   .order_by(CustomerPayment.created_at.desc()).first())
        doc, _, _ = whatsapp_service.build_receipt(db, db.get(SalesOrder, order_id), payment)
        return doc


def _drawn(doc):  # noqa: ANN001, ANN202
    """Which status icons were drawn, and the PDF bytes."""
    calls = []
    with patch.object(whatsapp_pdf, "_tick", side_effect=lambda *a, **k: calls.append("tick")), \
            patch.object(whatsapp_pdf, "_pending", side_effect=lambda *a, **k: calls.append("pending")):
        pdf = whatsapp_pdf.render(doc)
    return calls, pdf


def test_bill_with_balance_due_has_no_green_tick(wa):
    f = _firm()
    doc = _bill(_order(f)["id"])
    calls, pdf = _drawn(doc)
    assert "tick" not in calls and calls.count("pending") == 2      # measured once, drawn once
    assert pdf.startswith(b"%PDF")


def test_bill_without_part_payment_has_no_paid_so_far_line(wa):
    f = _firm()
    doc = _bill(_order(f)["id"])
    labels = [row[0] for row in doc["payment_summary"]["rows"]]
    assert labels == ["Total Amount", "Balance Due"]
    assert "Paid so far" not in _render_text(doc)


def test_bill_with_part_payment_shows_paid_so_far(wa):
    f = _firm()
    order = _order(f)                     # 2 x 1000
    _pay(f, order["id"], 500)
    doc = _bill(order["id"])
    rows = doc["payment_summary"]["rows"]
    assert [r[0] for r in rows] == ["Total Amount", "Paid so far", "Balance Due"]
    total = float(order["total"])
    assert rows[1][1] == whatsapp_pdf.money(500) and rows[2][1] == whatsapp_pdf.money(total - 500)
    text = _render_text(doc)
    assert "Paid so far" in text and "Balance Due" in text


def test_receipt_icons_tick_only_when_fully_paid(wa):
    f = _firm()
    order = _order(f)
    _pay(f, order["id"], 500)
    part = _receipt(order["id"])
    assert part["icon"] == "pending"
    assert _drawn(part)[0] == ["pending", "pending"]
    _pay(f, order["id"], float(order["total"]) - 500)
    full = _receipt(order["id"])
    assert full["icon"] == "tick"
    assert _drawn(full)[0] == ["tick", "tick"]


def test_rendering_never_fails_for_the_pending_mark(wa):
    f = _firm()
    order = _order(f)
    _pay(f, order["id"], 1)
    for doc in (_bill(order["id"]), _receipt(order["id"])):
        assert whatsapp_pdf.render(doc).startswith(b"%PDF")
    # an old doc without "icon" still works: amber tone -> pending, default -> tick
    assert whatsapp_pdf._status_icon({"headline_tone": "amber"}) == "pending"
    assert whatsapp_pdf._status_icon({}) == "tick"
