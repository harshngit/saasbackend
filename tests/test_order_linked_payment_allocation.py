"""A payment / collection linked to an order pays THAT order's invoices -- never the
customer's oldest open invoice of another order.

Priority: explicit invoice allocations > order_id (that order's payable invoices, oldest
first; leftover stays on the customer's account) > general customer collection (oldest open
invoice first). Collections are allocated when approved, exactly once."""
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
    Customer, CustomerPayment, CustomerPaymentAllocation, Invoice, Organization, OrganizationStatus, Plan,
    SalesOrder, User, UserRole,
)
from app.seed import seed_plans  # noqa: E402
from app.services import org_service, role_service, whatsapp_service  # noqa: E402

Base.metadata.create_all(bind=engine)
auto_add_missing_columns()
with SessionLocal() as _db:
    seed_plans(_db)

client = TestClient(app)


def _firm() -> dict:
    with SessionLocal() as db:
        org = Organization(name=f"Store {uuid.uuid4().hex[:6]}", email=f"o_{uuid.uuid4().hex[:8]}@example.com")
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


def _customer(f: dict) -> dict:
    r = client.post("/customers", json={"name": f"Sushil QA {uuid.uuid4().hex[:4]}"}, headers=f["h"])
    assert r.status_code == 201, r.text
    return r.json()


def _order(f: dict, customer: dict, price: float) -> dict:
    """One-step order with payment pending: invoiced at once (one invoice)."""
    p = client.post("/products", json={"name": f"Item {uuid.uuid4().hex[:4]}", "pricing": {"selling_price": price},
                                       "opening_stock": 50}, headers=f["h"])
    assert p.status_code == 201, p.text
    r = client.post("/orders", json={
        "customer_id": customer["id"], "fulfilment_method": "delivery", "delivery_address": "1 MG Road",
        "payment_status": "pending",
        "items": [{"product_id": p.json()["id"], "quantity": 1, "unit_price": price}]}, headers=f["h"])
    assert r.status_code == 201, r.text
    return r.json()


def _invoices(order_id: str) -> list[Invoice]:
    with SessionLocal() as db:
        return (db.query(Invoice).filter(Invoice.order_id == order_id)
                .order_by(Invoice.invoice_date, Invoice.created_at, Invoice.id).all())


def _inv(invoice_id: str) -> Invoice:
    with SessionLocal() as db:
        return db.get(Invoice, invoice_id)


def _only_invoice(order: dict) -> Invoice:
    rows = [i for i in _invoices(order["id"]) if not i.is_credit_note]
    assert len(rows) == 1
    return rows[0]


def _extra_invoice(order: dict, total: float, *, days: int = 0, status: str = "unpaid",
                   credit_note: bool = False) -> str:
    """Another invoice on the same order (as partial deliveries give), dated `days` from now.
    A payable one is billed to the customer like a real invoice."""
    with SessionLocal() as db:
        o = db.get(SalesOrder, order["id"])
        inv = Invoice(organization_id=o.organization_id, invoice_number=f"QA-{uuid.uuid4().hex[:8]}",
                      order_id=o.id, customer_id=o.customer_id, total=total, subtotal=total, amount_paid=0,
                      status=status, is_credit_note=credit_note,
                      invoice_date=datetime.now(timezone.utc) + timedelta(days=days))
        db.add(inv)
        if not credit_note and status not in ("cancelled", "void", "returned"):
            c = db.get(Customer, o.customer_id)
            c.total_billed = round((c.total_billed or 0) + total, 2)
            c.recompute_outstanding()
        db.commit()
        return inv.id


def _outstanding(customer: dict) -> float:
    with SessionLocal() as db:
        return round(float(db.get(Customer, customer["id"]).outstanding_balance or 0), 2)


def _order_detail(f: dict, order: dict) -> dict:
    r = client.get(f"/orders/{order['id']}", headers=f["h"])
    assert r.status_code == 200, r.text
    return r.json()


def _collect(f: dict, customer: dict, amount: float, **extra):  # noqa: ANN202
    body = {"customer_id": customer["id"], "amount": amount, "payment_method": "cash", **extra}
    return client.post("/customer-payments/collections", json=body, headers=f["h"])


def _approve(f: dict, coll_id: str):  # noqa: ANN202
    return client.post(f"/deliveries/collections/{coll_id}/reconcile", headers=f["h"])


def _receipt_paid(order: dict) -> float:
    """What the receipt PDF shows as "Paid so far" for the order."""
    with SessionLocal() as db:
        return whatsapp_service._paid(db, db.get(SalesOrder, order["id"]))


def _setup():  # noqa: ANN202
    """Customer with an OLD unpaid order (100.00) and a NEW order (18.59), both invoiced."""
    f = _firm()
    c = _customer(f)
    old = _order(f, c, 100.0)
    new = _order(f, c, 18.59)
    # Make the old invoice unambiguously the oldest open one.
    with SessionLocal() as db:
        inv = db.get(Invoice, _only_invoice(old).id)
        inv.invoice_date = datetime.now(timezone.utc) - timedelta(days=30)
        db.commit()
    return f, c, old, new


# --- Case A / B / C: order-linked collection, approval, idempotency ---------------------------

def test_order_linked_collection_pays_that_order_not_the_oldest_invoice():
    f, c, old, new = _setup()
    old_inv, new_inv = _only_invoice(old), _only_invoice(new)
    assert round(new_inv.total, 2) == 18.59
    before = _outstanding(c)

    r = _collect(f, c, 6.35, order_id=new["id"])
    assert r.status_code == 201, r.text
    coll = r.json()
    # Not posted yet: nothing paid before approval.
    assert _inv(new_inv.id).amount_paid == 0 and _inv(old_inv.id).amount_paid == 0
    assert _outstanding(c) == before

    r = _approve(f, coll["id"])
    assert r.status_code == 200, r.text
    n, o = _inv(new_inv.id), _inv(old_inv.id)
    assert (round(n.amount_paid, 2), n.status) == (6.35, "partial")
    assert round(n.total - n.amount_paid, 2) == 12.24
    assert (o.amount_paid, o.status) == (0, "unpaid")                  # Case C: old invoice untouched
    assert _outstanding(c) == round(before - 6.35, 2)

    d = _order_detail(f, new)
    assert (d["paid_amount"], d["remaining_amount"], d["payment_status"]) == (6.35, 12.24, "partial")
    assert _receipt_paid(new) == d["paid_amount"]                       # receipt == order detail
    assert round(float(new["total"]) - _receipt_paid(new), 2) == d["remaining_amount"]
    assert _order_detail(f, old)["paid_amount"] == 0

    # Repeat approval: refused, nothing applied twice.
    r = _approve(f, coll["id"])
    assert r.status_code == 400
    assert round(_inv(new_inv.id).amount_paid, 2) == 6.35
    assert _outstanding(c) == round(before - 6.35, 2)
    with SessionLocal() as db:
        pays = db.query(CustomerPayment).filter(CustomerPayment.order_id == new["id"]).all()
        assert len(pays) == 1
        assert db.query(CustomerPaymentAllocation).filter(
            CustomerPaymentAllocation.customer_payment_id == pays[0].id).count() == 0
        assert pays[0].invoice_id == new_inv.id

    # Case B: the rest settles it.
    r = _collect(f, c, 12.24, order_id=new["id"])
    assert r.status_code == 201, r.text
    assert _approve(f, r.json()["id"]).status_code == 200
    n = _inv(new_inv.id)
    assert (round(n.amount_paid, 2), n.status) == (18.59, "paid")
    d = _order_detail(f, new)
    assert (d["paid_amount"], d["remaining_amount"], d["payment_status"]) == (18.59, 0, "paid")
    assert _receipt_paid(new) == 18.59
    assert _inv(old_inv.id).amount_paid == 0
    assert _outstanding(c) == round(before - 18.59, 2)


def test_record_payment_with_order_id_only_pays_that_order():
    """POST /customers/{id}/payments with just customer + order_id + amount (no invoice):
    it settles the order's invoice -- it used to be an unallocated advance."""
    f, c, old, new = _setup()
    r = client.post(f"/customers/{c['id']}/payments",
                    json={"amount": 6.35, "payment_mode": "cash", "order_id": new["id"]}, headers=f["h"])
    assert r.status_code == 201, r.text
    assert round(_inv(_only_invoice(new).id).amount_paid, 2) == 6.35
    assert _inv(_only_invoice(old).id).amount_paid == 0
    d = _order_detail(f, new)
    assert (d["paid_amount"], d["remaining_amount"]) == (6.35, 12.24)
    assert _receipt_paid(new) == 6.35


def test_order_payment_endpoint_still_pays_its_invoice():
    f, c, old, new = _setup()
    r = client.post(f"/orders/{new['id']}/payments", json={"amount": 6.35, "payment_method": "cash"}, headers=f["h"])
    assert r.status_code in (200, 201), r.text
    body = r.json()
    assert (body["paid_amount"], body["remaining_amount"], body["payment_status"]) == (6.35, 12.24, "partial")
    assert _inv(_only_invoice(old).id).amount_paid == 0
    d = _order_detail(f, new)
    assert (d["paid_amount"], d["remaining_amount"]) == (6.35, 12.24)


# --- Priority: explicit allocation > order > general ----------------------------------------

def test_explicit_allocation_wins_over_order_id():
    f, c, old, new = _setup()
    old_inv = _only_invoice(old)
    r = _collect(f, c, 5.0, order_id=new["id"], allocations=[{"invoice_id": old_inv.id, "amount": 5.0}])
    assert r.status_code == 201, r.text
    assert _approve(f, r.json()["id"]).status_code == 200
    assert round(_inv(old_inv.id).amount_paid, 2) == 5.0
    assert _inv(_only_invoice(new).id).amount_paid == 0


def test_general_collection_keeps_oldest_invoice_first():
    f, c, old, new = _setup()
    r = _collect(f, c, 30.0)
    assert r.status_code == 201, r.text
    assert _approve(f, r.json()["id"]).status_code == 200
    assert round(_inv(_only_invoice(old).id).amount_paid, 2) == 30.0
    assert _inv(_only_invoice(new).id).amount_paid == 0


# --- Multi-invoice orders, ineligible invoices ----------------------------------------------

def test_multi_invoice_order_allocates_only_within_the_order_oldest_first():
    f, c, old, new = _setup()
    first = _only_invoice(new)
    second = _extra_invoice(new, 10.0, days=1)                     # newer invoice of the same order
    before = _outstanding(c)

    r = _collect(f, c, 25.0, order_id=new["id"])
    assert r.status_code == 201, r.text
    assert _approve(f, r.json()["id"]).status_code == 200
    a, b = _inv(first.id), _inv(second)
    assert (round(a.amount_paid, 2), a.status) == (18.59, "paid")   # oldest of the order first
    assert (round(b.amount_paid, 2), b.status) == (6.41, "partial")
    assert _inv(_only_invoice(old).id).amount_paid == 0             # no cross-order allocation
    with SessionLocal() as db:
        pay = db.query(CustomerPayment).filter(CustomerPayment.order_id == new["id"]).one()
        allocs = {x.invoice_id: round(x.amount, 2) for x in pay.allocations}
        assert allocs == {first.id: 18.59, second: 6.41}

    d = _order_detail(f, new)
    assert (d["paid_amount"], d["remaining_amount"], d["payment_status"]) == (25.0, 3.59, "partial")
    assert _receipt_paid(new) == 25.0
    assert _outstanding(c) == round(before - 25.0, 2)


def test_credit_notes_and_cancelled_void_returned_invoices_are_skipped():
    f, c, old, new = _setup()
    real = _only_invoice(new)
    skipped = [_extra_invoice(new, 50.0, days=-60, credit_note=True)]
    skipped += [_extra_invoice(new, 50.0, days=-50, status=s) for s in ("cancelled", "void", "returned")]

    r = _collect(f, c, 6.35, order_id=new["id"])
    assert r.status_code == 201, r.text
    assert _approve(f, r.json()["id"]).status_code == 200
    assert round(_inv(real.id).amount_paid, 2) == 6.35
    assert all(_inv(i).amount_paid == 0 for i in skipped)
    d = _order_detail(f, new)
    assert (d["paid_amount"], d["remaining_amount"]) == (6.35, 12.24)

    # An explicit allocation to one of them is refused.
    for inv_id in skipped:
        r = _collect(f, c, 1.0, allocations=[{"invoice_id": inv_id, "amount": 1.0}])
        assert r.status_code == 400, r.text


def test_order_linked_collection_over_what_the_order_owes_is_refused():
    f, c, old, new = _setup()
    r = _collect(f, c, 18.61, order_id=new["id"])
    assert r.status_code == 400, r.text
    # ...counting what is already collected against it and awaiting approval.
    assert _collect(f, c, 10.0, order_id=new["id"]).status_code == 201
    assert _collect(f, c, 8.61, order_id=new["id"]).status_code == 400
    assert _collect(f, c, 8.59, order_id=new["id"]).status_code == 201


def test_record_payment_over_order_due_leaves_rest_on_account_not_on_other_orders():
    f, c, old, new = _setup()
    before = _outstanding(c)
    r = client.post(f"/customers/{c['id']}/payments",
                    json={"amount": 20.0, "payment_mode": "cash", "order_id": new["id"]}, headers=f["h"])
    assert r.status_code == 201, r.text
    assert _inv(_only_invoice(new).id).status == "paid"
    assert _inv(_only_invoice(old).id).amount_paid == 0
    assert _outstanding(c) == round(before - 20.0, 2)


def test_void_after_approval_restores_the_order_invoice():
    f, c, old, new = _setup()
    before = _outstanding(c)
    r = _collect(f, c, 6.35, order_id=new["id"])
    coll_id = r.json()["id"]
    assert _approve(f, coll_id).status_code == 200
    r = client.post(f"/deliveries/collections/{coll_id}/void", headers=f["h"])
    assert r.status_code == 200, r.text
    assert _inv(_only_invoice(new).id).amount_paid == 0
    assert _outstanding(c) == before
    d = _order_detail(f, new)
    assert (d["paid_amount"], d["remaining_amount"]) == (0, 18.59)


def test_payment_against_another_customers_order_is_refused():
    f, c, old, new = _setup()
    other = _customer(f)
    r = client.post(f"/customers/{other['id']}/payments",
                    json={"amount": 1.0, "payment_mode": "cash", "order_id": new["id"]}, headers=f["h"])
    assert r.status_code == 400, r.text
    r = _collect(f, other, 1.0, order_id=new["id"])
    assert r.status_code in (400, 404), r.text
