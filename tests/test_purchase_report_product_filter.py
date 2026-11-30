"""GET /reports/purchase?product_id=... keeps only the supplier invoices with a line for that
product: summary, transaction list, "By Product" and the Excel / PDF export all use that set.
Without product_id the report is unchanged. Another firm's invoices never appear. Two firms."""

import io
import os
import sys
import uuid
from datetime import datetime, timezone

import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from fastapi.testclient import TestClient  # noqa: E402

from app.core.database import Base, SessionLocal, engine  # noqa: E402
from app.core.security import create_access_token  # noqa: E402
from app.main import app  # noqa: E402
from app.models import (  # noqa: E402
    Organization, Product, PurchaseInvoice, PurchaseInvoiceItem, Supplier, SupplierInvoice, SupplierInvoiceItem,
    User,
)
from app.models.enums import UserRole  # noqa: E402
from app.services import entitlement_service  # noqa: E402

c = TestClient(app)
RANGE = {"date_from": "2026-01-01", "date_to": "2026-12-31"}


@pytest.fixture(scope="module", autouse=True)
def _schema():
    Base.metadata.create_all(engine)


@pytest.fixture(autouse=True)
def _no_plan_gates(monkeypatch):
    monkeypatch.setattr(entitlement_service, "check_entitlement", lambda *a, **k: None)
    monkeypatch.setattr(entitlement_service, "check_limit", lambda *a, **k: None)
    monkeypatch.setattr(entitlement_service, "has_entitlement", lambda *a, **k: True)


def _mk(model, **kw):
    return model(**{k: v for k, v in kw.items() if hasattr(model, k)})


def _firm():
    """Invoices: P1 only (x2), P2 only (x1), P1 + P2 (x1). Totals 1000, 2000, 4000, 8000."""
    tag = uuid.uuid4().hex[:5]
    when = datetime(2026, 11, 20, 6, 0, tzinfo=timezone.utc)
    with SessionLocal() as db:
        org = Organization(name=f"QA-TEST Purchase Firm {tag}", company_code=f"CMP-{uuid.uuid4().int % 90000 + 10000}")
        db.add(org)
        db.flush()
        u = User(email=f"qa.p.{uuid.uuid4().hex[:8]}@example.com", name=f"QA-TEST Admin {tag}",
                 organization_id=org.id, system_role="admin", role=UserRole.ADMIN, password_hash="x", is_active=True)
        sup = _mk(Supplier, organization_id=org.id, name=f"QA-TEST Supplier {tag}", supplier_code=f"S{tag}")
        p1 = Product(organization_id=org.id, name=f"QA-TEST P1 {tag}", sku=f"P1-{tag}", price=10)
        p2 = Product(organization_id=org.id, name=f"QA-TEST P2 {tag}", sku=f"P2-{tag}", price=10)
        db.add_all([u, sup, p1, p2])
        db.flush()
        numbers = {}
        for i, (prods, total) in enumerate((((p1,), 1000.0), ((p1,), 2000.0), ((p2,), 4000.0), ((p1, p2), 8000.0))):
            pi = _mk(PurchaseInvoice, organization_id=org.id, invoice_number=f"PUR-{tag}-{i}", supplier_id=sup.id,
                     invoice_date=when, purchase_date=when, status="received", total=total, subtotal=total)
            db.add(pi)
            db.flush()
            si = _mk(SupplierInvoice, organization_id=org.id, supplier_id=sup.id, purchase_id=pi.id,
                     supplier_invoice_number=f"SI-{tag}-{i}", supplier_invoice_date=when, due_date=when,
                     status="recorded", verification_status="verified", payment_status="unpaid",
                     subtotal=total, tax_amount=0.0, grand_total=total, amount_paid=0.0)
            db.add(si)
            db.flush()
            for p in prods:
                pii = _mk(PurchaseInvoiceItem, purchase_invoice_id=pi.id, invoice_id=pi.id, product_id=p.id,
                          product_name=p.name, quantity=1, unit_price=total / len(prods))
                db.add(pii)
                db.flush()
                db.add(SupplierInvoiceItem(supplier_invoice_id=si.id, purchase_item_id=pii.id, product_id=p.id,
                                           billed_qty=i + 1, unit_price=total / len(prods),
                                           line_total=total / len(prods)))
            numbers[i] = si.supplier_invoice_number
        db.commit()
        return {"org": org.id, "tag": tag, "p1": p1.id, "p2": p2.id, "p1_name": p1.name, "p2_name": p2.name,
                "sup": sup.id, "pi": pi.id, "numbers": numbers,
                "h": {"Authorization": f"Bearer {create_access_token(u.id, 'admin', org.id)}"}}


@pytest.fixture(scope="module")
def firms():
    a, b = _firm(), _firm()
    # A corrupt line: firm B's invoice pointing at firm A's product must never show in A's report.
    with SessionLocal() as db:
        si = _mk(SupplierInvoice, organization_id=b["org"], supplier_id=b["sup"], purchase_id=b["pi"],
                 supplier_invoice_number=f"SI-{b['tag']}-X", supplier_invoice_date=datetime(2026, 11, 20, tzinfo=timezone.utc),
                 status="recorded", verification_status="verified", payment_status="unpaid",
                 subtotal=99.0, tax_amount=0.0, grand_total=99.0, amount_paid=0.0)
        db.add(si)
        db.flush()
        pii = _mk(PurchaseInvoiceItem, purchase_invoice_id=b["pi"], invoice_id=b["pi"], product_id=a["p1"],
                  product_name="x", quantity=1, unit_price=99.0)
        db.add(pii)
        db.flush()
        db.add(SupplierInvoiceItem(supplier_invoice_id=si.id, purchase_item_id=pii.id, product_id=a["p1"],
                                   billed_qty=1, unit_price=99.0, line_total=99.0))
        db.commit()
    return a, b


def _get(f, **params):
    r = c.get("/reports/purchase", headers=f["h"], params={**RANGE, "page_size": 100, **params})
    assert r.status_code == 200, r.text
    return r.json()


def test_product_filter_keeps_only_matching_invoices(firms):
    a, b = firms
    body = _get(a, product_id=a["p1"])
    nums = {row["invoice_number"] for row in body["rows"]}
    assert nums == {a["numbers"][0], a["numbers"][1], a["numbers"][3]}
    assert body["summary"]["total_invoices"] == 3
    assert body["summary"]["total_purchases"] == 11000.0
    assert b["tag"] not in str(body)
    p2 = _get(a, product_id=a["p2"])
    assert {row["invoice_number"] for row in p2["rows"]} == {a["numbers"][2], a["numbers"][3]}
    assert p2["summary"]["total_purchases"] == 12000.0


def test_product_filter_by_product_view(firms):
    a, _ = firms
    body = _get(a, product_id=a["p1"], group_by="product")
    assert [r["product"] for r in body["rows"]] == [a["p1_name"]]
    assert body["rows"][0]["quantity_purchased"] == 1 + 2 + 4
    assert body["rows"][0]["purchase_value"] == 1000.0 + 2000.0 + 4000.0
    assert body["summary"]["total_invoices"] == 3
    sup = _get(a, product_id=a["p1"], group_by="supplier")
    assert sup["rows"][0]["transaction_count"] == 3 and sup["rows"][0]["purchase_value"] == 11000.0


def test_without_product_filter_unchanged(firms):
    a, b = firms
    body = _get(a)
    assert {row["invoice_number"] for row in body["rows"]} == set(a["numbers"].values())
    assert body["summary"]["total_invoices"] == 4 and body["summary"]["total_purchases"] == 15000.0
    byp = {r["product"]: r for r in _get(a, group_by="product")["rows"]}
    assert set(byp) == {a["p1_name"], a["p2_name"]}
    assert b["tag"] not in str(body)
    # Firm B sees its own 5 invoices (incl. the corrupt one), never firm A's.
    bb = _get(b)
    assert bb["summary"]["total_invoices"] == 5 and a["tag"] not in str(bb)


def test_other_firms_product_id(firms):
    a, b = firms
    r = c.get("/reports/purchase", headers=a["h"], params={**RANGE, "product_id": b["p1"]})
    plain = c.get("/reports/purchase", headers=a["h"], params={**RANGE, "product_id": str(uuid.uuid4())})
    assert r.status_code == plain.status_code == 404        # unchanged validation, as for an unknown id
    assert b["tag"] not in r.text


def test_export_uses_product_filter(firms):
    from openpyxl import load_workbook

    a, _ = firms
    r = c.get("/reports/purchase/export", headers=a["h"], params={**RANGE, "product_id": a["p2"], "format": "excel"})
    assert r.status_code == 200, r.text
    ws = load_workbook(io.BytesIO(r.content)).active
    text = " ".join(str(v) for row in ws.iter_rows(values_only=True) for v in row if v is not None)
    assert a["numbers"][2] in text and a["numbers"][3] in text
    assert a["numbers"][0] not in text and a["numbers"][1] not in text
    full = c.get("/reports/purchase/export", headers=a["h"], params={**RANGE, "format": "excel"})
    ws = load_workbook(io.BytesIO(full.content)).active
    text = " ".join(str(v) for row in ws.iter_rows(values_only=True) for v in row if v is not None)
    assert all(n in text for n in a["numbers"].values())
    pdf = c.get("/reports/purchase/export", headers=a["h"], params={**RANGE, "product_id": a["p2"], "format": "pdf"})
    assert pdf.status_code == 200 and pdf.content[:4] == b"%PDF"
