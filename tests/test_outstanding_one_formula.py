"""One outstanding formula: GET /invoices, the Customer Outstanding report and the Admin
Dashboard's overdue receivables all show an invoice's due as credit_display_service works
it out -- total - paid - credit notes against it (approved returns), less the customer's
unattached credit (advances), oldest invoice first. The dashboard `receivables` card stays
the sum of the customers' balances.

Cases: an invoice with an approved sales return (through return_service.approve, which
raises the credit note), a customer with an advance, a customer with neither (unchanged).

Run:  python -m pytest tests/test_outstanding_one_formula.py -q
Isolation: own engine on a temp SQLite file.
"""

import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

_TMP = Path(tempfile.mkdtemp(prefix="one_formula_"))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from sqlalchemy import create_engine  # noqa: E402
from sqlalchemy.orm import sessionmaker  # noqa: E402

import app.models  # noqa: E402,F401
from app.core.database import Base, get_db  # noqa: E402
from app.models import Customer, Invoice, Organization, Plan, User  # noqa: E402
from app.models.sales_return import ReturnItem, SalesReturn  # noqa: E402
from app.seed import seed_plans  # noqa: E402
from app.services import return_service  # noqa: E402

engine = create_engine(f"sqlite:///{(_TMP / 'one.db').as_posix()}", connect_args={"check_same_thread": False})
SessionLocal = sessionmaker(bind=engine, autocommit=False, autoflush=False)
OLD = datetime.now(timezone.utc) - timedelta(days=60)  # past the 30-day due period: overdue


@pytest.fixture(scope="module")
def env():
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
    r = c.post("/auth/register", json={"email": "owner@one.example.com", "organization_name": "One Co",
                                       "admin_name": "Owner", "password": "Secret123"})
    assert r.status_code == 201, r.text
    c.headers["Authorization"] = f"Bearer {r.json()['tokens']['access_token']}"
    with SessionLocal() as db:
        org = db.query(Organization).one()
        org.plan_id = db.query(Plan).filter(Plan.name == "Enterprise").one().id
        owner = db.query(User).filter(User.email == "owner@one.example.com").one()
        ids = {}

        def customer(name):
            cu = Customer(organization_id=org.id, name=name, opening_balance=0, total_billed=0, total_received=0)
            db.add(cu)
            db.flush()
            return cu

        def invoice(cu, number, total, paid):
            inv = Invoice(organization_id=org.id, invoice_number=number, customer_id=cu.id, total=total,
                          subtotal=total, amount_paid=paid, status="partial" if paid else "unpaid",
                          invoice_date=OLD, created_at=OLD, due_date=OLD + timedelta(days=1))
            db.add(inv)
            cu.total_billed = round(cu.total_billed + total, 2)
            cu.total_received = round(cu.total_received + paid, 2)
            db.flush()
            return inv

        # 1. TESTER-K: 1,200 billed, 584 paid, an approved return worth 300 -> due 316.
        k = customer("TESTER-K")
        inv_k = invoice(k, "IN-K-1", 1200, 584)
        sr = SalesReturn(organization_id=org.id, return_number="RET-1", customer_id=k.id,
                         invoice_reference_id=inv_k.id, return_status="received", return_reason="Damaged")
        sr.items.append(ReturnItem(product_name="Widget", quantity_returned=3, received_quantity=3,
                                   unit_price=100, tax_rate=0, line_total=300, condition="damaged", restock=False))
        db.add(sr)
        db.flush()
        note = return_service.approve(db, org.id, sr, None, owner.id)
        assert note is not None and note.total == 300
        # 2. ADV: 1,000 billed, nothing paid against it, an advance (on-account) of 200 -> due 800.
        a = customer("ADV")
        inv_a = invoice(a, "IN-A-1", 1000, 0)
        a.total_received = round(a.total_received + 200, 2)
        # 3. PLAIN: no return, no advance -> due is total - paid, as before.
        p = customer("PLAIN")
        inv_p = invoice(p, "IN-P-1", 500, 120)
        for cu in (k, a, p):
            cu.recompute_outstanding()
        db.commit()
        ids = {"k": (k.id, inv_k.id), "a": (a.id, inv_a.id), "p": (p.id, inv_p.id)}
    yield c, ids
    app.dependency_overrides.pop(get_db, None)


EXPECTED = {"k": 316.0, "a": 800.0, "p": 380.0}


@pytest.mark.parametrize("who", ["k", "a", "p"])
def test_invoice_report_and_overdue_agree(env, who):
    c, ids = env
    cust_id, inv_id = ids[who]
    want = EXPECTED[who]

    r = c.get("/invoices", params={"customer_id": cust_id})
    assert r.status_code == 200, r.text
    listed = {i["id"]: i["outstanding_amount"] for i in r.json()["items"]}
    assert listed[inv_id] == want

    r = c.get("/reports/customer-outstanding", params={"customer_id": cust_id})
    assert r.status_code == 200, r.text
    rows = {row["invoice_id"]: row["outstanding"] for row in r.json()["rows"]}
    assert rows[inv_id] == want
    assert r.json()["summary"]["total_outstanding"] == want

    r = c.get("/dashboard/admin", params={"customer_id": cust_id})
    assert r.status_code == 200, r.text
    rp = r.json()["receivables_payables"]
    assert rp["overdue_receivables"] == want


def test_receivables_card_is_the_customer_balances(env):
    c, ids = env
    with SessionLocal() as db:
        for who, (cust_id, _) in ids.items():
            balance = db.get(Customer, cust_id).outstanding_balance
            r = c.get("/dashboard/admin", params={"customer_id": cust_id})
            assert r.status_code == 200, r.text
            assert r.json()["receivables_payables"]["receivables"] == round(max(balance, 0), 2), who
    # TESTER-K's balance already took the return off: 1,200 - 300 - 584.
    with SessionLocal() as db:
        assert db.get(Customer, ids["k"][0]).outstanding_balance == 316.0
