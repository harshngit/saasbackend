"""Client points 1229, part 2: the firm's name at the top of the bill and the receipt PDFs.

The bill and receipt used to show only the BEAS Suite logo, so the customer could not tell who
sent them. Now the firm's name is printed under the title. A missing / blank name leaves the
line out (no failure); a long name is cut and wraps to at most two lines; control characters
and PDF syntax in the name are harmless. The company's receipt banner is unchanged."""
import os
import sys

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from app.core import whatsapp_pdf  # noqa: E402
from app.core.database import SessionLocal  # noqa: E402
from app.models import CustomerPayment, Delivery, Organization, SalesOrder  # noqa: E402
from app.services import whatsapp_service  # noqa: E402
from tests.test_delivery_payment_not_completed import (  # noqa: E402,F401  (wa: autouse fixture)
    _delivered, _firm, _order, _partner, _render_text, client, wa,
)


def _rename(org_id: str, name: str) -> None:
    with SessionLocal() as db:
        db.get(Organization, org_id).name = name
        db.commit()


def _docs(f: dict, order_id: str, delivery_id: str | None = None) -> tuple[dict, dict]:
    """(bill doc, receipt doc) for the order; the receipt is for its first payment."""
    with SessionLocal() as db:
        o = db.get(SalesOrder, order_id)
        delivery = db.get(Delivery, delivery_id) if delivery_id else None
        bill, _, _ = whatsapp_service.build_bill(db, o, delivery)
        payment = (db.query(CustomerPayment).filter(CustomerPayment.order_id == order_id)
                   .order_by(CustomerPayment.created_at).first())
        receipt, _, _ = whatsapp_service.build_receipt(db, o, payment)
        return bill, receipt


def _paid_order(f: dict) -> dict:
    order = _order(f)
    r = client.post(f"/orders/{order['id']}/payments", json={"amount": 500, "payment_method": "cash"},
                    headers=f["h"])
    assert r.status_code == 200, r.text
    return order


def test_firm_name_on_bill_and_receipt(wa):
    f = _firm()
    order = _paid_order(f)
    bill, receipt = _docs(f, order["id"])
    assert bill["store_name"] == f["org_name"] and receipt["store_name"] == f["org_name"]
    for doc in (bill, receipt):
        text = _render_text(doc)
        lines = text.split("\n")
        assert f["org_name"] in lines
        assert lines.index(f["org_name"]) == lines.index(doc["title"]) + 1   # right under the title
    assert bill["title"] == "BILL" and receipt["title"] == "Receipt"
    # The receipt PDF endpoint still works and carries the name.
    with SessionLocal() as db:
        payment_id = db.query(CustomerPayment.id).filter(CustomerPayment.order_id == order["id"]).scalar()
    r = client.get(f"/orders/{order['id']}/payments/{payment_id}/receipt/pdf", headers=f["h"])
    assert r.status_code == 200 and r.content.startswith(b"%PDF")


def test_missing_or_blank_name_leaves_the_line_out(wa):
    f = _firm()
    order = _paid_order(f)
    for blank in ("", "   ", "\t\n "):
        _rename(f["org_id"], blank)
        bill, receipt = _docs(f, order["id"])
        assert bill["store_name"] is None and receipt["store_name"] is None
        for doc in (bill, receipt):
            text = _render_text(doc)                     # renders, does not fail
            assert doc["title"] in text
    with SessionLocal() as db:
        assert whatsapp_service._firm_name(db, "no-such-org") is None


def test_long_name_is_cut_and_wraps_to_two_lines(wa):
    f = _firm()
    order = _paid_order(f)
    long_name = "Shree Ganesh Hardware Electricals Plumbing Sanitary and General Traders " * 4
    _rename(f["org_id"], long_name)
    bill, receipt = _docs(f, order["id"])
    name = bill["store_name"]
    assert name == receipt["store_name"]
    assert len(name) <= whatsapp_service.FIRM_NAME_MAX and name.endswith("...")
    assert name.startswith("Shree Ganesh Hardware")
    pdf = whatsapp_pdf._Pdf(400)
    lines = whatsapp_pdf._name_lines(pdf, name)
    assert 1 <= len(lines) <= whatsapp_pdf.NAME_MAX_LINES
    pdf.font(10, "B")
    assert all(pdf.get_string_width(ln) <= whatsapp_pdf.CONTENT_W + 0.01 for ln in lines)
    for doc in (bill, receipt):
        assert _render_text(doc)                          # renders
    # Even a name longer than two lines at the renderer is cut with "...".
    many = whatsapp_pdf._name_lines(pdf, "W" * 300)
    assert len(many) == whatsapp_pdf.NAME_MAX_LINES and many[-1].endswith("...")


def test_name_with_control_characters_and_pdf_syntax_is_safe(wa):
    f = _firm()
    order = _paid_order(f)
    nasty = "Ram\x00 (Traders) \\ ) Tj ET <script>alert(1)</script>\r\n/JavaScript  ​\u0007"
    _rename(f["org_id"], nasty)
    bill, receipt = _docs(f, order["id"])
    name = bill["store_name"]
    assert "\x00" not in name and "\n" not in name and "\r" not in name and "\x07" not in name
    assert "  " not in name
    assert name.startswith("Ram (Traders)")
    for doc in (bill, receipt):
        content = whatsapp_pdf.render(doc)
        assert content.startswith(b"%PDF") and content.rstrip().endswith(b"%%EOF")
        assert b"/JavaScript" not in content.split(b"stream")[0]   # never becomes a PDF object


def test_non_latin_name_does_not_fail(wa):
    f = _firm()
    order = _paid_order(f)
    _rename(f["org_id"], "श्री गणेश ट्रेडर्स")
    bill, receipt = _docs(f, order["id"])
    assert bill["store_name"] == "श्री गणेश ट्रेडर्स"
    for doc in (bill, receipt):
        assert whatsapp_pdf.render(doc).startswith(b"%PDF")


def test_bill_after_delivery_carries_the_name_and_keeps_no_banner_default(wa):
    f = _firm()
    partner = _partner(f)
    order, delivery_id = _delivered(f, partner)
    with SessionLocal() as db:
        bill, _, _ = whatsapp_service.build_bill(db, db.get(SalesOrder, order["id"]), db.get(Delivery, delivery_id))
    assert bill["store_name"] == f["org_name"]
    assert bill["banner"] is None                         # no banner set: none is made up
