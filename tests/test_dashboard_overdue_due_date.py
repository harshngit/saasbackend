"""Admin Dashboard overdue receivables use the same overdue rule as the Customer Outstanding
report: an open invoice is overdue once today is past its due date (its invoice date when it
has no due date); void and cancelled invoices never count.

Live case (QA, 16 Dec): two invoices due 07-Dec and 12-Dec, issued less than 30 days ago.
The report showed total_overdue 1164.25, the dashboard overdue_receivables 0, because the
dashboard ignored due_date and waited 30 days from the invoice date.

Run:  python -m pytest tests/test_dashboard_overdue_due_date.py -q
Isolation: own engine on a temp SQLite file.
"""

import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

_TMP = Path(tempfile.mkdtemp(prefix="dash_overdue_"))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from sqlalchemy import create_engine  # noqa: E402
from sqlalchemy.orm import sessionmaker  # noqa: E402

import app.models  # noqa: E402,F401
from app.core.database import Base, get_db  # noqa: E402
from app.models import Customer, Invoice, Organization, Plan  # noqa: E402
from app.seed import seed_plans  # noqa: E402

engine = create_engine(f"sqlite:///{(_TMP / 'dash.db').as_posix()}", connect_args={"check_same_thread": False})
SessionLocal = sessionmaker(bind=engine, autocommit=False, autoflush=False)
NOW = datetime.now(timezone.utc)


def ago(days):
    return NOW - timedelta(days=days)


# customer -> list of (number, issued, due, total, paid, status); want = report's total_overdue
CASES = {
    # The live shape: issued 14 and 10 days ago, due 9 and 4 days ago -> both overdue.
    "LIVE": ([("IN-L-1", ago(14), ago(9), 600.00, 0, "unpaid"),
              ("IN-L-2", ago(10), ago(4), 664.25, 100, "partial")], 1164.25),
    # Due in 4 days -> not overdue yet.
    "NOTDUE": ([("IN-N-1", ago(3), ago(-4), 500.00, 0, "unpaid")], 0.0),
    # Cancelled, long past due -> never overdue (the dashboard counted it before).
    "CANCEL": ([("IN-C-1", ago(60), ago(59), 400.00, 0, "cancelled")], 0.0),
    # No due date, issued 5 days ago -> the report uses the invoice date: overdue.
    "NODUE": ([("IN-D-1", ago(5), None, 250.00, 0, "unpaid")], 250.0),
}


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
    r = c.post("/auth/register", json={"email": "owner@dash.example.com", "organization_name": "Dash Co",
                                       "admin_name": "Owner", "password": "Secret123"})
    assert r.status_code == 201, r.text
    c.headers["Authorization"] = f"Bearer {r.json()['tokens']['access_token']}"
    ids = {}
    with SessionLocal() as db:
        org = db.query(Organization).one()
        org.plan_id = db.query(Plan).filter(Plan.name == "Enterprise").one().id
        for name, (invoices, _) in CASES.items():
            cu = Customer(organization_id=org.id, name=name, opening_balance=0, total_billed=0, total_received=0)
            db.add(cu)
            db.flush()
            for number, issued, due, total, paid, status in invoices:
                db.add(Invoice(organization_id=org.id, invoice_number=number, customer_id=cu.id, total=total,
                               subtotal=total, amount_paid=paid, status=status, invoice_date=issued,
                               created_at=issued, due_date=due))
                if status != "cancelled":
                    cu.total_billed = round(cu.total_billed + total, 2)
                    cu.total_received = round(cu.total_received + paid, 2)
            db.flush()
            cu.recompute_outstanding()
            ids[name] = cu.id
        db.commit()
    yield c, ids
    app.dependency_overrides.pop(get_db, None)


@pytest.mark.parametrize("name", list(CASES))
def test_dashboard_overdue_matches_report(env, name):
    c, ids = env
    want = CASES[name][1]
    r = c.get("/reports/customer-outstanding", params={"customer_id": ids[name]})
    assert r.status_code == 200, r.text
    assert r.json()["summary"]["total_overdue"] == want
    r = c.get("/dashboard/admin", params={"customer_id": ids[name]})
    assert r.status_code == 200, r.text
    assert r.json()["receivables_payables"]["overdue_receivables"] == want


def test_firm_wide_totals_agree(env):
    c, _ = env
    report = c.get("/reports/customer-outstanding").json()["summary"]["total_overdue"]
    dash = c.get("/dashboard/admin").json()["receivables_payables"]["overdue_receivables"]
    assert report == dash == round(sum(want for _, want in CASES.values()), 2)
