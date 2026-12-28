"""The invoice PDF prints a PAID / PARTIALLY PAID tag with Amount Paid and Balance Due once
the invoice has received money -- on the regular (A4/A5) layout and on thermal, for both
the detailed and the simple format. Nothing for an unpaid invoice or a credit note.

The text drawn into the PDF is recorded at FPDF.cell (the output is compressed)."""
import os
import sys
import uuid
from types import SimpleNamespace
from unittest.mock import patch

import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from fastapi.testclient import TestClient  # noqa: E402
from fpdf import FPDF  # noqa: E402

from app.core.database import Base, SessionLocal, auto_add_missing_columns, engine  # noqa: E402
from app.core.invoice_regular_pdf import payment_tag  # noqa: E402
from app.core.security import create_access_token, hash_password  # noqa: E402
from app.main import app  # noqa: E402
from app.models import Invoice, Organization, OrganizationStatus, Plan, User, UserRole  # noqa: E402
from app.seed import seed_plans  # noqa: E402
from app.services import org_service, role_service  # noqa: E402

Base.metadata.create_all(bind=engine)
auto_add_missing_columns()
with SessionLocal() as _db:
    seed_plans(_db)

client = TestClient(app)


def _firm() -> dict:
    with SessionLocal() as db:
        org = Organization(name=f"Store {uuid.uuid4().hex[:6]}", email=f"o_{uuid.uuid4().hex[:8]}@example.com")
        org_service.start_trial(db, org)
        org.plan_id = db.query(Plan).filter(Plan.name == "Pro").first().id
        org.status = OrganizationStatus.ACTIVE
        db.add(org)
        db.flush()
        role_service.seed_default_roles(db, org.id)
        u = User(organization_id=org.id, name="admin", email=f"a_{uuid.uuid4().hex[:10]}@example.com",
                 password_hash=hash_password("Password@123"), role=UserRole.ADMIN, system_role="admin",
                 is_active=True, status="active")
        db.add(u)
        db.commit()
        return {"h": {"Authorization": f"Bearer {create_access_token(u.id, 'admin', org.id)}"}}


def _invoiced_order(f: dict, qty: int = 2) -> tuple[dict, str]:
    c = client.post("/customers", json={"name": f"Rahul {uuid.uuid4().hex[:4]}"}, headers=f["h"])
    assert c.status_code == 201, c.text
    p = client.post("/products", json={"name": f"Earbuds {uuid.uuid4().hex[:4]}", "pricing": {"selling_price": 1000},
                                       "opening_stock": 100}, headers=f["h"])
    assert p.status_code == 201, p.text
    r = client.post("/orders", json={"customer_id": c.json()["id"], "fulfilment_method": "delivery",
                                     "delivery_address": "1 MG Road", "payment_status": "pending",
                                     "items": [{"product_id": p.json()["id"], "quantity": qty, "unit_price": 1000.0}]},
                    headers=f["h"])
    assert r.status_code == 201, r.text
    with SessionLocal() as db:
        inv = db.query(Invoice).filter(Invoice.order_id == r.json()["id"], Invoice.is_credit_note.is_(False)).one()
        return r.json(), inv.id


def _pay(f: dict, order: dict, amount: float) -> None:
    r = client.post(f"/orders/{order['id']}/payments", json={"amount": amount, "payment_method": "cash"},
                    headers=f["h"])
    assert r.status_code == 200, r.text


def _drawn(f: dict, invoice_id: str, query: str = "") -> str:
    drawn: list[str] = []
    original = FPDF.cell

    def record(self, *args, **kwargs):  # noqa: ANN001, ANN202
        text = kwargs.get("text", kwargs.get("txt", args[2] if len(args) > 2 else ""))
        drawn.append(str(text or ""))
        return original(self, *args, **kwargs)

    with patch.object(FPDF, "cell", record):
        r = client.get(f"/invoices/{invoice_id}/pdf{query}", headers=f["h"])
    assert r.status_code == 200, r.text
    assert r.content.startswith(b"%PDF")
    return " | ".join(drawn)


LAYOUTS = ["", "?format=simple", "?thermal_layout=thermal-classic",
           "?format=simple&thermal_layout=thermal-classic"]


def test_payment_tag_rule():
    tag = lambda total, paid, credit=False: payment_tag(  # noqa: E731
        SimpleNamespace(total=total, amount_paid=paid, is_credit_note=credit))
    assert tag(1000, 0) is None
    assert tag(1000, 400) == ("PARTIALLY PAID", 400.0, 600.0)
    assert tag(1000, 1000) == ("PAID", 1000.0, 0.0)
    assert tag(1000, 999.995) == ("PAID", 1000.0, 0.0)
    assert tag(1000, 1000, credit=True) is None


@pytest.mark.parametrize("query", LAYOUTS)
def test_unpaid_invoice_prints_no_tag(query):
    f = _firm()
    _, invoice_id = _invoiced_order(f)
    text = _drawn(f, invoice_id, query)
    assert "PAID" not in text and "Balance Due" not in text and "Amount Paid" not in text


@pytest.mark.parametrize("query", LAYOUTS)
def test_partly_paid_invoice_prints_partially_paid_with_amounts(query):
    f = _firm()
    order, invoice_id = _invoiced_order(f)
    _pay(f, order, 500)
    with SessionLocal() as db:
        inv = db.get(Invoice, invoice_id)
        assert inv.amount_paid == 500
        balance = round(inv.total - 500, 2)
    text = _drawn(f, invoice_id, query)
    assert "PARTIALLY PAID" in text and "Amount Paid" in text and "Balance Due" in text
    assert "500.00" in text and f"{balance:,.2f}" in text


@pytest.mark.parametrize("query", LAYOUTS)
def test_fully_paid_invoice_prints_paid(query):
    f = _firm()
    order, invoice_id = _invoiced_order(f)
    with SessionLocal() as db:
        total = db.get(Invoice, invoice_id).total
    _pay(f, order, total)
    text = _drawn(f, invoice_id, query)
    assert "PAID" in text and "PARTIALLY PAID" not in text
    assert "Amount Paid" in text and "Balance Due" in text and "0.00" in text
