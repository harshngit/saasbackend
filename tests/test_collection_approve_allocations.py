"""Approving (reconciling) a collection returns the allocations its receipt really made:
invoice id, invoice number, amount -- from the database rows. Response only; a payment
linked to no invoice keeps []. Every existing field is still there."""
import os
import sys
import uuid
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from fastapi.testclient import TestClient  # noqa: E402

from app.core.database import Base, SessionLocal, auto_add_missing_columns, engine  # noqa: E402
from app.core.security import create_access_token, hash_password  # noqa: E402
from app.main import app  # noqa: E402
from app.models import (  # noqa: E402
    Customer, CustomerPayment, Invoice, Organization, OrganizationStatus, Plan, SalesOrder, User, UserRole,
)
from app.seed import seed_plans  # noqa: E402
from app.services import org_service, role_service  # noqa: E402

Base.metadata.create_all(bind=engine)
auto_add_missing_columns()
with SessionLocal() as _db:
    seed_plans(_db)

client = TestClient(app)
OLD_FIELDS = {"id", "organization_id", "delivery_id", "order_id", "sales_order_id", "customer_id", "amount",
              "allocated_amount", "unallocated_amount", "payment_mode", "reconciliation_status", "status",
              "reconciled_at", "reconciled_by_id", "customer_payment_id", "allocations", "collection_status",
              "customer_name", "order_number", "receipt_number", "payment_date", "collected_at"}


def _firm() -> dict:
    with SessionLocal() as db:
        org = Organization(name=f"Firm {uuid.uuid4().hex[:6]}", email=f"o_{uuid.uuid4().hex[:8]}@example.com")
        org_service.start_trial(db, org)
        org.plan_id = db.query(Plan).filter(Plan.name == "Enterprise").first().id
        org.status = OrganizationStatus.ACTIVE
        db.add(org)
        db.flush()
        role_service.seed_default_roles(db, org.id)
        u = User(organization_id=org.id, name="admin", email=f"a_{uuid.uuid4().hex[:10]}@example.com",
                 password_hash=hash_password("Password@123"), role=UserRole.ADMIN, system_role="admin",
                 is_active=True, status="active")
        db.add(u)
        db.commit()
        return {"org_id": org.id, "h": {"Authorization": f"Bearer {create_access_token(u.id, 'admin', org.id)}"}}


def _customer(f: dict, **extra) -> dict:
    r = client.post("/customers", json={"name": f"Cust {uuid.uuid4().hex[:4]}", **extra}, headers=f["h"])
    assert r.status_code == 201, r.text
    return r.json()


def _order(f: dict, c: dict, price: float) -> dict:
    p = client.post("/products", json={"name": f"Item {uuid.uuid4().hex[:4]}", "pricing": {"selling_price": price},
                                       "opening_stock": 50}, headers=f["h"])
    assert p.status_code == 201, p.text
    r = client.post("/orders", json={"customer_id": c["id"], "fulfilment_method": "delivery", "delivery_address": "x",
                                     "payment_status": "pending",
                                     "items": [{"product_id": p.json()["id"], "quantity": 1, "unit_price": price}]},
                    headers=f["h"])
    assert r.status_code == 201, r.text
    return r.json()


def _invoice(order: dict) -> Invoice:
    with SessionLocal() as db:
        return db.query(Invoice).filter(Invoice.order_id == order["id"], Invoice.is_credit_note.is_(False)).one()


def _collect_and_approve(f: dict, c: dict, amount: float, **extra) -> dict:
    r = client.post("/customer-payments/collections",
                    json={"customer_id": c["id"], "amount": amount, "payment_method": "cash", **extra}, headers=f["h"])
    assert r.status_code == 201, r.text
    r = client.post(f"/deliveries/collections/{r.json()['id']}/reconcile", headers=f["h"])
    assert r.status_code == 200, r.text
    return r.json()


def test_order_linked_partial_payment_shows_its_allocation():
    f = _firm()
    c = _customer(f)
    order = _order(f, c, 18.59)
    inv = _invoice(order)
    out = _collect_and_approve(f, c, 6.35, order_id=order["id"])
    assert out["allocations"] == [{"invoice_id": inv.id, "order_id": order["id"], "amount": 6.35,
                                   "invoice_number": inv.invoice_number}]
    assert (out["allocated_amount"], out["unallocated_amount"]) == (6.35, 0.0)
    with SessionLocal() as db:                                     # matches the database
        pay = db.get(CustomerPayment, out["customer_payment_id"])
        assert pay.invoice_id == inv.id and round(pay.amount, 2) == 6.35
    assert OLD_FIELDS <= set(out)
    assert out["reconciliation_status"] == "reconciled" and out["receipt_number"]


def test_full_payment_shows_the_full_amount():
    f = _firm()
    c = _customer(f)
    order = _order(f, c, 18.59)
    out = _collect_and_approve(f, c, 18.59, order_id=order["id"])
    [a] = out["allocations"]
    assert a["invoice_id"] == _invoice(order).id and a["amount"] == 18.59
    assert _invoice(order).status == "paid"


def test_payment_over_two_invoices_lists_both_rows():
    f = _firm()
    c = _customer(f)
    order = _order(f, c, 18.59)
    first = _invoice(order)
    with SessionLocal() as db:                                     # a second invoice of the same order
        o = db.get(SalesOrder, order["id"])
        second = Invoice(organization_id=o.organization_id, invoice_number=f"QA-{uuid.uuid4().hex[:6]}",
                         order_id=o.id, customer_id=o.customer_id, total=10.0, subtotal=10.0, amount_paid=0,
                         status="unpaid", invoice_date=datetime.now(timezone.utc) + timedelta(days=1))
        db.add(second)
        cust = db.get(Customer, o.customer_id)
        cust.total_billed = round((cust.total_billed or 0) + 10.0, 2)
        cust.recompute_outstanding()
        db.commit()
        second_id, second_no = second.id, second.invoice_number
    out = _collect_and_approve(f, c, 25.0, order_id=order["id"])
    got = {(a["invoice_id"], a["invoice_number"], a["amount"]) for a in out["allocations"]}
    assert got == {(first.id, first.invoice_number, 18.59), (second_id, second_no, 6.41)}
    assert out["allocated_amount"] == 25.0


def test_payment_with_no_invoice_keeps_empty_list():
    f = _firm()
    c = _customer(f, opening_balance=500)                          # owes money, but no invoice
    out = _collect_and_approve(f, c, 100.0)
    assert out["allocations"] == []
    assert out["customer_payment_id"] and out["reconciliation_status"] == "reconciled"
    assert OLD_FIELDS <= set(out)


def test_listing_is_unchanged():
    """Only the approve response is filled; GET listings keep their previous content."""
    f = _firm()
    c = _customer(f)
    order = _order(f, c, 18.59)
    out = _collect_and_approve(f, c, 6.35, order_id=order["id"])
    r = client.get("/deliveries/collections", params={"page_size": 50}, headers=f["h"])
    assert r.status_code == 200, r.text
    body = r.json()
    rows = body["items"] if isinstance(body, dict) else body
    [row] = [x for x in rows if x["id"] == out["id"]]
    assert row["allocations"] == []
