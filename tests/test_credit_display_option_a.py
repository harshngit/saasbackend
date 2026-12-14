"""Option A: a customer's unattached credit is applied (display only) to their open invoices,
oldest first, so no due figure asks for money the ledger says is settled.

Covers credit_display_service itself and every place that shows it: delivery amount_due
(list ctx and single), the app's app_amount_due, the staff overview rows, invoice
list / detail outstanding_amount, order remaining_balance / payment_status
(/orders/{id}, /deliveries/assigned), and the account statement's overdue.

Run:  python -m pytest tests/test_credit_display_option_a.py -q

Isolation: own engine on a temp SQLite file (conftest imports the app first, so the global
engine is bound to the .env database; it is never used here).
"""

import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

_TMP = Path(tempfile.mkdtemp(prefix="credit_display_"))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from sqlalchemy import create_engine  # noqa: E402
from sqlalchemy.orm import sessionmaker  # noqa: E402

import app.models  # noqa: E402,F401
from app.core.database import Base, get_db  # noqa: E402
from app.models import Customer, Delivery, Invoice, Organization, Plan, SalesOrder, User  # noqa: E402
from app.seed import seed_plans  # noqa: E402
from app.services import credit_display_service as cds  # noqa: E402
from app.services import delivery_service, ledger_service  # noqa: E402
from app.services.delivery_redistribution_service import delivered_amounts  # noqa: E402

engine = create_engine(f"sqlite:///{(_TMP / 'credit.db').as_posix()}", connect_args={"check_same_thread": False})
SessionLocal = sessionmaker(bind=engine, autocommit=False, autoflush=False)
NOW = datetime.now(timezone.utc)
PAST = NOW - timedelta(days=40)


@pytest.fixture(scope="module")
def client():
    Base.metadata.create_all(bind=engine)
    with SessionLocal() as db:
        seed_plans(db)
    import app.core.database as database
    from app.main import app

    database.SessionLocal.configure(bind=engine)

    def _get_db():
        db = SessionLocal()
        try:
            yield db
        finally:
            db.close()

    app.dependency_overrides[get_db] = _get_db
    c = TestClient(app)
    r = c.post("/auth/register", json={"email": "owner@credit.example.com", "organization_name": "Credit Co",
                                       "admin_name": "Owner", "password": "Secret123"})
    assert r.status_code == 201, r.text
    c.headers["Authorization"] = f"Bearer {r.json()['tokens']['access_token']}"
    with SessionLocal() as db:
        org = db.query(Organization).one()
        org.plan_id = db.query(Plan).filter(Plan.name == "Enterprise").one().id
        db.commit()
    yield c
    app.dependency_overrides.pop(get_db, None)


def _org(db) -> Organization:
    return db.query(Organization).one()


_seq = {"n": 0}


def _n(prefix: str) -> str:
    _seq["n"] += 1
    return f"{prefix}-{_seq['n']:04d}"


def _customer(db, org, name, opening=0.0) -> Customer:
    c = Customer(organization_id=org.id, name=name, opening_balance=opening, total_billed=0, total_received=0)
    db.add(c)
    db.flush()
    return c


def _order(db, org, cust, total, when, status="placed", partner=None) -> SalesOrder:
    o = SalesOrder(organization_id=org.id, order_number=_n("SO"), customer_id=cust.id, total=total,
                   status=status, created_at=when, fulfilment_status="planned",
                   assigned_delivery_partner_id=partner)
    db.add(o)
    db.flush()
    return o


def _invoice(db, org, cust, order, total, paid, when, due=None) -> Invoice:
    inv = Invoice(organization_id=org.id, invoice_number=_n("IN"), customer_id=cust.id,
                  order_id=order.id if order else None, total=total, subtotal=total, amount_paid=paid,
                  status="paid" if paid >= total else ("partial" if paid else "unpaid"),
                  invoice_date=when, created_at=when, due_date=due or when)
    db.add(inv)
    cust.total_billed = round((cust.total_billed or 0) + total, 2)
    cust.total_received = round((cust.total_received or 0) + paid, 2)
    db.flush()
    return inv


def _credit_note(db, org, cust, source, amount, when) -> Invoice:
    note = Invoice(organization_id=org.id, invoice_number=_n("CN"), customer_id=cust.id, total=amount,
                   subtotal=amount, is_credit_note=True, credit_note_for_invoice_id=source.id,
                   status="issued", invoice_date=when, created_at=when)
    db.add(note)
    cust.total_billed = round((cust.total_billed or 0) - amount, 2)
    db.flush()
    return note


def _advance(cust, amount):
    """An on-account payment: raises total_received only (no invoice change)."""
    cust.total_received = round((cust.total_received or 0) + amount, 2)


def _delivery(db, org, cust, order) -> Delivery:
    d = Delivery(organization_id=org.id, delivery_note_number=_n("DO"), customer_id=cust.id,
                 sales_order_id=order.id, status="planned")
    db.add(d)
    db.flush()
    return d


def _close(db, *customers):
    for c in customers:
        c.recompute_outstanding()
    db.commit()


# ------------------------------------------------------------------ TESTER-K


@pytest.fixture(scope="module")
def tester_k(client):
    with SessionLocal() as db:
        org = _org(db)
        admin = db.query(User).filter(User.email == "owner@credit.example.com").one()
        cust = _customer(db, org, "TESTER-K")
        so_1268 = _order(db, org, cust, 1200, PAST, partner=admin.id)
        inv_1268 = _invoice(db, org, cust, so_1268, 1200, 584, PAST, due=PAST + timedelta(days=1))
        _advance(cust, 616)  # unattached credit
        so_1270 = _order(db, org, cust, 1000, PAST + timedelta(days=5), partner=admin.id)
        inv_1270 = _invoice(db, org, cust, so_1270, 1000, 0, PAST + timedelta(days=5),
                            due=PAST + timedelta(days=6))
        d_1268 = _delivery(db, org, cust, so_1268)
        d_1270 = _delivery(db, org, cust, so_1270)
        _close(db, cust)
        return {k: v.id for k, v in dict(cust=cust, so_1268=so_1268, so_1270=so_1270, inv_1268=inv_1268,
                                          inv_1270=inv_1270, d_1268=d_1268, d_1270=d_1270).items()}


def test_tester_k_service_and_ledger(tester_k):
    with SessionLocal() as db:
        cust = db.get(Customer, tester_k["cust"])
        assert cust.outstanding_balance == 1000
        v = cds.view(db, cust.organization_id, cust.id)
        assert v.credit == 616
        assert v.invoice_due == {tester_k["inv_1268"]: 0.0, tester_k["inv_1270"]: 1000.0}
        stmt = ledger_service.build(db, cust)
        assert stmt.summary.overdue == 1000 and stmt.summary.overdue_amount == 1000  # not 1,616
        assert stmt.summary.outstanding == 1000                                     # ledger untouched
        assert sum(stmt.ageing.model_dump().values()) == 1000


def test_tester_k_delivery_amount_due_single_and_list(tester_k):
    with SessionLocal() as db:
        d1, d2 = db.get(Delivery, tester_k["d_1268"]), db.get(Delivery, tester_k["d_1270"])
        assert delivery_service.amount_due(db, d1) == 0.0
        assert delivery_service.amount_due(db, d2) == 1000.0
        ctx = delivery_service.delivery_list_context(db, [d1, d2])
        assert delivery_service.amount_due(db, d1, ctx) == 0.0
        assert delivery_service.amount_due(db, d2, ctx) == 1000.0
        assert delivered_amounts(db, d1)["app_amount_due"] == 0.0


def test_tester_k_http(client, tester_k):
    # GET /deliveries (list) carries amount_due
    r = client.get("/deliveries", params={"page_size": 100})
    assert r.status_code == 200, r.text
    dues = {row["id"]: row["amount_due"] for row in r.json()["items"]}
    assert dues[tester_k["d_1268"]] == 0.0 and dues[tester_k["d_1270"]] == 1000.0

    # Invoice list and detail
    r = client.get("/invoices", params={"customer_id": tester_k["cust"], "page_size": 100})
    assert r.status_code == 200, r.text
    out = {row["id"]: row for row in r.json()["items"]}
    assert out[tester_k["inv_1268"]]["outstanding_amount"] == 0.0
    assert out[tester_k["inv_1268"]]["amount_paid"] == 584  # stored figure unchanged
    assert out[tester_k["inv_1270"]]["outstanding_amount"] == 1000.0
    assert "display_outstanding" not in out[tester_k["inv_1268"]]
    r = client.get(f"/invoices/{tester_k['inv_1268']}")
    assert r.status_code == 200 and r.json()["outstanding_amount"] == 0.0

    # Order detail and the delivery partner's /deliveries/assigned
    r = client.get(f"/orders/{tester_k['so_1268']}")
    assert r.status_code == 200, r.text
    assert r.json()["remaining_balance"] == 0.0 and r.json()["payment_status"] == "paid"
    assert r.json()["paid_amount"] == 584
    r = client.get("/deliveries/assigned", params={"page_size": 100})
    assert r.status_code == 200, r.text
    rows = {row["id"]: row for row in r.json()["items"]}
    assert rows[tester_k["so_1268"]]["remaining_balance"] == 0.0
    assert rows[tester_k["so_1268"]]["payment_status"] == "paid"
    assert rows[tester_k["so_1270"]]["remaining_balance"] == 1000.0

    # Account statement
    r = client.get(f"/customers/{tester_k['cust']}/account-statement")
    assert r.status_code == 200, r.text
    assert r.json()["summary"]["overdue"] == 1000 and r.json()["summary"]["outstanding"] == 1000

    # Nothing was written: the invoice still says partial / 584
    with SessionLocal() as db:
        inv = db.get(Invoice, tester_k["inv_1268"])
        assert inv.amount_paid == 584 and inv.status == "partial"


def test_staff_overview_rows_use_the_capped_due(tester_k):
    from app.services.staff_overview_service import _amount_due, _payment_type

    with SessionLocal() as db:
        so = db.get(SalesOrder, tester_k["so_1268"])
        credit = cds.views(db, so.organization_id, [so.customer_id])
        paid = {so.id: 584}
        assert _amount_due(so, paid) == 616            # without credit: the old figure
        assert _amount_due(so, paid, credit) == 0.0
        assert _payment_type(so, paid, credit) == "prepaid"


# ------------------------------------------------------------------ other cases


def test_no_credit_changes_nothing(client):
    with SessionLocal() as db:
        org = _org(db)
        cust = _customer(db, org, "No Credit")
        o1 = _order(db, org, cust, 500, PAST)
        i1 = _invoice(db, org, cust, o1, 500, 200, PAST)
        o2 = _order(db, org, cust, 300, PAST + timedelta(days=1))
        i2 = _invoice(db, org, cust, o2, 300, 0, PAST + timedelta(days=1))
        d1 = _delivery(db, org, cust, o1)
        _close(db, cust)
        v = cds.view(db, org.id, cust.id)
        assert v.credit == 0 and v.invoice_due == {i1.id: 300.0, i2.id: 300.0}
        assert delivery_service.amount_due(db, d1) == 300.0
        assert ledger_service.build(db, cust).summary.overdue == 600


def test_credit_larger_than_all_invoices_never_negative(client):
    with SessionLocal() as db:
        org = _org(db)
        cust = _customer(db, org, "Big Advance")
        o1 = _order(db, org, cust, 400, PAST)
        i1 = _invoice(db, org, cust, o1, 400, 0, PAST)
        _advance(cust, 1500)
        o2 = _order(db, org, cust, 700, NOW)  # not invoiced yet: leftover credit covers it
        o3 = _order(db, org, cust, 900, NOW + timedelta(seconds=1))
        d1, d2, d3 = (_delivery(db, org, cust, o) for o in (o1, o2, o3))
        _close(db, cust)
        assert cust.outstanding_balance == -1100
        v = cds.view(db, org.id, cust.id)
        assert v.invoice_due == {i1.id: 0.0}
        assert delivery_service.amount_due(db, d1) == 0.0
        assert delivery_service.amount_due(db, d2) == 0.0     # 1,100 left: 700 here
        assert delivery_service.amount_due(db, d3) == 500.0   # 400 left of the credit
        stmt = ledger_service.build(db, cust)
        assert stmt.summary.overdue == 0 and min(stmt.ageing.model_dump().values()) >= 0


def test_several_invoices_oldest_first(client):
    with SessionLocal() as db:
        org = _org(db)
        cust = _customer(db, org, "Oldest First")
        invs = []
        for k, total in enumerate((300, 500, 400)):
            o = _order(db, org, cust, total, PAST + timedelta(days=k))
            invs.append(_invoice(db, org, cust, o, total, 0, PAST + timedelta(days=k)))
        _advance(cust, 650)
        _close(db, cust)
        v = cds.view(db, org.id, cust.id)
        assert [v.invoice_due[i.id] for i in invs] == [0.0, 150.0, 400.0]
        assert sum(v.invoice_due.values()) == cust.outstanding_balance == 550


def test_credit_note_only(client):
    with SessionLocal() as db:
        org = _org(db)
        cust = _customer(db, org, "Credit Note Only")
        # A: fully paid, then a 300 credit note -> 300 of free credit
        oa = _order(db, org, cust, 1000, PAST)
        ia = _invoice(db, org, cust, oa, 1000, 1000, PAST)
        _credit_note(db, org, cust, ia, 300, PAST + timedelta(days=1))
        # B: unpaid 500; C: unpaid 800 with a 200 credit note against it
        ob = _order(db, org, cust, 500, PAST + timedelta(days=2))
        ib = _invoice(db, org, cust, ob, 500, 0, PAST + timedelta(days=2))
        oc = _order(db, org, cust, 800, PAST + timedelta(days=3))
        ic = _invoice(db, org, cust, oc, 800, 0, PAST + timedelta(days=3))
        _credit_note(db, org, cust, ic, 200, PAST + timedelta(days=4))
        db_, dc = _delivery(db, org, cust, ob), _delivery(db, org, cust, oc)
        _close(db, cust)
        assert cust.outstanding_balance == 800  # 1000+500+800-300-200-1000
        v = cds.view(db, org.id, cust.id)
        assert v.invoice_due[ia.id] == 0.0 and v.invoice_due[ib.id] == 200.0 and v.invoice_due[ic.id] == 600.0
        assert delivery_service.amount_due(db, db_) == 200.0
        assert delivery_service.amount_due(db, dc) == 600.0  # credit note on its own invoice counted
        assert ledger_service.build(db, cust).summary.overdue == 800


def test_advance_only(client):
    with SessionLocal() as db:
        org = _org(db)
        cust = _customer(db, org, "Advance Only")
        _advance(cust, 250)
        o = _order(db, org, cust, 1000, NOW)
        i = _invoice(db, org, cust, o, 1000, 0, NOW)
        d = _delivery(db, org, cust, o)
        _close(db, cust)
        assert cust.outstanding_balance == 750
        assert cds.view(db, org.id, cust.id).invoice_due == {i.id: 750.0}
        assert delivery_service.amount_due(db, d) == 750.0


def test_opening_balance_debt_takes_credit_first(client):
    with SessionLocal() as db:
        org = _org(db)
        cust = _customer(db, org, "Opening Debt", opening=400)
        o = _order(db, org, cust, 1000, NOW)
        i = _invoice(db, org, cust, o, 1000, 0, NOW)
        _advance(cust, 300)
        _close(db, cust)
        assert cust.outstanding_balance == 1100
        # The 300 went to the older opening balance; the invoice still owes all of it.
        assert cds.view(db, org.id, cust.id).invoice_due == {i.id: 1000.0}


def test_no_customer_or_walk_in_untouched(client):
    with SessionLocal() as db:
        org = _org(db)
        assert cds.views(db, org.id, [None, ""]) == {}
        assert cds.order_due(db, None, 123.456) == 123.46


# ------------------------------------------------- previous balance (Fix 1) + credit notes


def test_tester_k_previous_balance_adds_up_to_the_ledger(tester_k):
    with SessionLocal() as db:
        d1, d2 = db.get(Delivery, tester_k["d_1268"]), db.get(Delivery, tester_k["d_1270"])
        for ctx in (None, delivery_service.delivery_list_context(db, [d1, d2])):
            # SO-1268: nothing due on it any more, the 1,000 of SO-1270 is the other balance
            assert delivery_service.previous_pending_balance(db, d1, ctx) == 1000.0
            assert delivery_service.amount_due(db, d1, ctx) == 0.0
            # SO-1270: no previous balance, 1,000 due on this delivery
            assert delivery_service.previous_pending_balance(db, d2, ctx) == 0.0
            assert delivery_service.amount_due(db, d2, ctx) == 1000.0


def test_in_progress_delivery_with_credit(client):
    with SessionLocal() as db:
        org = _org(db)
        cust = _customer(db, org, "In Progress Credit")
        o_old = _order(db, org, cust, 600, PAST)
        _invoice(db, org, cust, o_old, 600, 0, PAST)
        _advance(cust, 200)
        o_new = _order(db, org, cust, 900, NOW)
        _invoice(db, org, cust, o_new, 900, 0, NOW)
        d = _delivery(db, org, cust, o_new)
        _close(db, cust)
        assert cust.outstanding_balance == 1300
        prev, due = delivery_service.previous_pending_balance(db, d), delivery_service.amount_due(db, d)
        assert (prev, due) == (400.0, 900.0)       # credit went to the older invoice
        assert prev + due == cust.outstanding_balance


def test_in_progress_delivery_without_credit(client):
    with SessionLocal() as db:
        org = _org(db)
        cust = _customer(db, org, "In Progress No Credit")
        o_old = _order(db, org, cust, 600, PAST)
        _invoice(db, org, cust, o_old, 600, 100, PAST)
        o_new = _order(db, org, cust, 900, NOW)
        _invoice(db, org, cust, o_new, 900, 0, NOW)
        d = _delivery(db, org, cust, o_new)
        _close(db, cust)
        prev, due = delivery_service.previous_pending_balance(db, d), delivery_service.amount_due(db, d)
        assert (prev, due) == (500.0, 900.0)       # unchanged from before
        assert prev + due == cust.outstanding_balance == 1400


def test_credit_note_outstanding_is_zero(client):
    with SessionLocal() as db:
        org = _org(db)
        cust = _customer(db, org, "CN Label")
        o = _order(db, org, cust, 1000, PAST)
        inv = _invoice(db, org, cust, o, 1000, 1000, PAST)
        note = _credit_note(db, org, cust, inv, 308, PAST + timedelta(days=1))
        _close(db, cust)
        note_id, cust_id, total_billed = note.id, cust.id, cust.total_billed
    r = client.get("/invoices", params={"customer_id": cust_id, "page_size": 100})
    assert r.status_code == 200, r.text
    row = {x["id"]: x for x in r.json()["items"]}[note_id]
    assert row["is_credit_note"] is True and row["outstanding_amount"] == 0.0 and row["total"] == 308
    r = client.get(f"/invoices/{note_id}")
    assert r.status_code == 200 and r.json()["outstanding_amount"] == 0.0
    with SessionLocal() as db:  # nothing written
        assert db.get(Invoice, note_id).total == 308 and db.get(Customer, cust_id).total_billed == total_billed


# ------------------------------------------------- previous balance as of the delivery date (Fix 2)


def _payment(db, org, cust, amount, when, order=None, invoice=None):
    from app.models import CustomerPayment

    db.add(CustomerPayment(organization_id=org.id, customer_id=cust.id, amount=amount, received_on=when,
                           created_at=when, order_id=order.id if order else None,
                           invoice_id=invoice.id if invoice else None))
    cust.total_received = round((cust.total_received or 0) + amount, 2)
    if invoice is not None:
        invoice.amount_paid = round((invoice.amount_paid or 0) + amount, 2)
    db.flush()


def _delivered(db, org, cust, order, when) -> Delivery:
    d = Delivery(organization_id=org.id, delivery_note_number=_n("DO"), customer_id=cust.id,
                 sales_order_id=order.id, status="delivered", confirmed_at=when)
    db.add(d)
    db.flush()
    return d


def test_tester_k_delivered_so_1268_has_no_previous_balance(tester_k):
    with SessionLocal() as db:
        org = _org(db)
        cust = db.get(Customer, tester_k["cust"])
        so_1268 = db.get(SalesOrder, tester_k["so_1268"])
        # DO-0196: SO-1268 delivered after its invoice, before SO-1270 existed
        d = _delivered(db, org, cust, so_1268, PAST + timedelta(days=2))
        db.commit()
        for ctx in (None, delivery_service.delivery_list_context(db, [d])):
            assert delivery_service.previous_pending_balance(db, d, ctx) == 0.0
            assert delivery_service.amount_due(db, d, ctx) == 0.0
        # SO-1270 still in progress: previous 0, due 1,000
        d2 = db.get(Delivery, tester_k["d_1270"])
        assert d2.status == "planned"
        assert delivery_service.previous_pending_balance(db, d2) == 0.0
        assert delivery_service.amount_due(db, d2) == 1000.0
        # ledger untouched
        assert db.get(Customer, tester_k["cust"]).outstanding_balance == 1000


def test_earlier_delivered_order_ignores_a_later_unpaid_order(client):
    with SessionLocal() as db:
        org = _org(db)
        cust = _customer(db, org, "Two Orders")
        o1 = _order(db, org, cust, 700, PAST)
        i1 = _invoice(db, org, cust, o1, 700, 0, PAST)
        _payment(db, org, cust, 700, PAST + timedelta(hours=2), order=o1, invoice=i1)
        d1 = _delivered(db, org, cust, o1, PAST + timedelta(hours=1))
        o2 = _order(db, org, cust, 450, PAST + timedelta(days=3))
        _invoice(db, org, cust, o2, 450, 0, PAST + timedelta(days=3))
        _close(db, cust)
        assert cust.outstanding_balance == 450
        assert delivery_service.previous_pending_balance(db, d1) == 0.0  # the later 450 is not "previous"


def test_delivered_order_keeps_real_earlier_dues(client):
    with SessionLocal() as db:
        org = _org(db)
        cust = _customer(db, org, "Earlier Dues", opening=100)
        o_old = _order(db, org, cust, 500, PAST)
        i_old = _invoice(db, org, cust, o_old, 500, 0, PAST)
        _payment(db, org, cust, 200, PAST + timedelta(days=1), invoice=i_old)   # part paid before
        _payment(db, org, cust, 50, PAST + timedelta(days=1))                     # an advance before
        o_new = _order(db, org, cust, 900, PAST + timedelta(days=2))
        i_new = _invoice(db, org, cust, o_new, 900, 0, PAST + timedelta(days=2))
        d = _delivered(db, org, cust, o_new, PAST + timedelta(days=3))
        # after the delivery: more payments and a later order -- all ignored
        _payment(db, org, cust, 300, PAST + timedelta(days=4), invoice=i_old)
        o_later = _order(db, org, cust, 999, PAST + timedelta(days=5))
        _invoice(db, org, cust, o_later, 999, 0, PAST + timedelta(days=5))
        _payment(db, org, cust, 400, PAST + timedelta(days=4), order=o_new, invoice=i_new)
        _close(db, cust)
        # 100 opening + 500 old invoice - 200 - 50 paid before = 350
        assert delivery_service.previous_pending_balance(db, d) == 350.0
        ctx = delivery_service.delivery_list_context(db, [d])
        assert delivery_service.previous_pending_balance(db, d, ctx) == 350.0


def test_in_progress_delivery_behaviour_unchanged(client):
    with SessionLocal() as db:
        org = _org(db)
        cust = _customer(db, org, "Still In Progress")
        o_old = _order(db, org, cust, 600, PAST)
        _invoice(db, org, cust, o_old, 600, 100, PAST)
        o_new = _order(db, org, cust, 900, NOW)
        _invoice(db, org, cust, o_new, 900, 0, NOW)
        o_later = _order(db, org, cust, 300, NOW + timedelta(seconds=5))
        _invoice(db, org, cust, o_later, 300, 0, NOW + timedelta(seconds=5))
        d = _delivery(db, org, cust, o_new)  # status planned
        _close(db, cust)
        # current ledger (1,700) minus this order's 900: every other open due counts
        assert delivery_service.previous_pending_balance(db, d) == 800.0
        assert delivery_service.amount_due(db, d) == 900.0


# ------------------------------- order response: previous_balance + remaining = total_due
# GET /orders/{id} and GET /deliveries/assigned used to show the whole ledger outstanding as
# previous_balance, which already holds the order's own invoice, so a new Rs 100 order showed
# previous 100 and total 200. Now they match GET /deliveries for the same delivery.


def _partner(db) -> User:
    return db.query(User).filter(User.email == "owner@credit.example.com").one()


def _order_rows(client, order_id, delivery_id):
    r = client.get("/deliveries/assigned", params={"page_size": 100})
    assert r.status_code == 200, r.text
    assigned = {row["id"]: row for row in r.json()["items"]}.get(order_id)
    r = client.get(f"/orders/{order_id}")
    assert r.status_code == 200, r.text
    detail = r.json()
    r = client.get("/deliveries", params={"page_size": 100})
    assert r.status_code == 200, r.text
    deliv = {row["id"]: row for row in r.json()["items"]}[delivery_id]
    r = client.get(f"/deliveries/by-id/{delivery_id}")
    assert r.status_code == 200, r.text
    single = r.json()
    assert deliv["previous_pending_balance"] == single["previous_pending_balance"]
    assert deliv["amount_due"] == single["amount_due"]
    return assigned, detail, deliv


def _check(row, deliv, previous, remaining, current):
    assert row["previous_balance"] == previous
    assert row["remaining_balance"] == remaining
    assert row["current_order_amount"] == current
    assert row["total_due"] == round(previous + remaining, 2)
    # the same figures as the delivery endpoints
    assert row["previous_balance"] == deliv["previous_pending_balance"]
    assert row["remaining_balance"] == deliv["amount_due"]


def test_new_order_with_its_invoice_is_not_counted_twice(client):
    with SessionLocal() as db:
        org = _org(db)
        cust = _customer(db, org, "tester new order")
        o = _order(db, org, cust, 100, NOW, partner=_partner(db).id)
        _invoice(db, org, cust, o, 100, 0, NOW)
        d = _delivery(db, org, cust, o)
        _close(db, cust)
        assert cust.outstanding_balance == 100
        ids = o.id, d.id
    assigned, detail, deliv = _order_rows(client, *ids)
    assert assigned is not None
    for row in (assigned, detail):
        _check(row, deliv, previous=0.0, remaining=100.0, current=100.0)
        assert row["total_due"] == 100.0  # was 200


def test_other_open_invoices_are_previous_balance_once(client):
    with SessionLocal() as db:
        org = _org(db)
        cust = _customer(db, org, "other open dues")
        o_old = _order(db, org, cust, 600, PAST)
        _invoice(db, org, cust, o_old, 600, 100, PAST)                 # 500 still due
        o = _order(db, org, cust, 900, NOW, partner=_partner(db).id)
        _invoice(db, org, cust, o, 900, 0, NOW)
        d = _delivery(db, org, cust, o)
        _close(db, cust)
        assert cust.outstanding_balance == 1400
        ids = o.id, d.id
    assigned, detail, deliv = _order_rows(client, *ids)
    for row in (assigned, detail):
        _check(row, deliv, previous=500.0, remaining=900.0, current=900.0)
        assert row["total_due"] == 1400.0  # = ledger outstanding, not 2,300


def test_order_with_credit_adds_up_to_the_ledger(client):
    with SessionLocal() as db:
        org = _org(db)
        cust = _customer(db, org, "with credit")
        o_old = _order(db, org, cust, 200, PAST)
        _invoice(db, org, cust, o_old, 200, 0, PAST)
        _advance(cust, 300)                                             # unattached credit
        o = _order(db, org, cust, 500, NOW, partner=_partner(db).id)
        _invoice(db, org, cust, o, 500, 0, NOW)
        d = _delivery(db, org, cust, o)
        _close(db, cust)
        assert cust.outstanding_balance == 400
        ids = o.id, d.id
    assigned, detail, deliv = _order_rows(client, *ids)
    for row in (assigned, detail):
        # credit 300 clears the old 200 first, the other 100 comes off this order
        _check(row, deliv, previous=0.0, remaining=400.0, current=500.0)
        assert row["total_due"] == 400.0


def test_delivered_order_previous_balance_as_of_confirmation(client):
    with SessionLocal() as db:
        org = _org(db)
        cust = _customer(db, org, "delivered order", opening=100)
        o_old = _order(db, org, cust, 300, PAST)
        _invoice(db, org, cust, o_old, 300, 0, PAST)
        o = _order(db, org, cust, 500, PAST + timedelta(days=2), partner=_partner(db).id)
        o.fulfilment_status = "partially_delivered"                     # still on the partner's list
        _invoice(db, org, cust, o, 500, 0, PAST + timedelta(days=2))
        d = _delivered(db, org, cust, o, PAST + timedelta(days=3))
        o_later = _order(db, org, cust, 999, PAST + timedelta(days=5))  # after: not "previous"
        _invoice(db, org, cust, o_later, 999, 0, PAST + timedelta(days=5))
        _close(db, cust)
        assert cust.outstanding_balance == 1899
        ids = o.id, d.id
    assigned, detail, deliv = _order_rows(client, *ids)
    assert assigned is not None
    for row in (assigned, detail):
        # 100 opening + 300 old invoice before the confirmation
        _check(row, deliv, previous=400.0, remaining=500.0, current=500.0)
        assert row["total_due"] == 900.0
