"""Admin Dashboard payables and overdue payables use the same rule as the Supplier
Outstanding report: open recorded supplier invoices, outstanding = grand total - returns
- paid; overdue once today is past the due date (never when there is no due date).

QA case: the report showed 500 payable, the dashboard 100, because the dashboard read
the supplier counters (opening + total_purchases - total_paid) and total_purchases is
never raised by a purchase. Overdue payables read purchase bills older than 30 days.

Run:  python -m pytest tests/test_dashboard_payables_match_report.py -q
Isolation: own engine on a temp SQLite file.
"""

import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

_TMP = Path(tempfile.mkdtemp(prefix="dash_payables_"))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from sqlalchemy import create_engine  # noqa: E402
from sqlalchemy.orm import sessionmaker  # noqa: E402

import app.models  # noqa: E402,F401
from app.core.database import Base, get_db  # noqa: E402
from app.models import Organization, Plan, PurchaseInvoice, Supplier, SupplierInvoice  # noqa: E402
from app.seed import seed_plans  # noqa: E402

engine = create_engine(f"sqlite:///{(_TMP / 'dash.db').as_posix()}", connect_args={"check_same_thread": False})
SessionLocal = sessionmaker(bind=engine, autocommit=False, autoflush=False)
NOW = datetime.now(timezone.utc)


def ago(days):
    return NOW - timedelta(days=days)


# supplier -> (counters (opening, total_purchases, total_paid),
#              [(number, issued, due, grand_total, returned, paid, status)],
#              want payable, want overdue)
CASES = {
    # The QA shape: one 500 bill, counters say 100 (opening 100, purchases never counted).
    "QA": ((100.0, 0.0, 0.0), [("SI-Q-1", ago(5), ago(-25), 500.0, 0, 0, "recorded")], 500.0, 0.0),
    # Due 3 days ago, part paid and part returned -> 1000 - 100 - 300 = 600, all overdue.
    "OVERDUE": ((0.0, 0.0, 0.0), [("SI-O-1", ago(20), ago(3), 1000.0, 100, 300, "recorded")], 600.0, 600.0),
    # Issued 60 days ago, no due date -> payable, never overdue (old rule counted it after 30 days).
    "NODUE": ((0.0, 0.0, 0.0), [("SI-N-1", ago(60), None, 250.0, 0, 0, "recorded")], 250.0, 0.0),
    # Draft and fully paid bills -> nothing payable.
    "CLOSED": ((0.0, 0.0, 0.0), [("SI-C-1", ago(40), ago(10), 300.0, 0, 0, "draft"),
                                 ("SI-C-2", ago(40), ago(10), 300.0, 0, 300, "recorded")], 0.0, 0.0),
}


@pytest.fixture(scope="module")
def env():
    Base.metadata.create_all(bind=engine)
    with SessionLocal() as db:
        seed_plans(db)
    import app.core.database as database
    from app.main import app

    # The app's SessionLocal is global: remember its bind and put it back in teardown, so
    # test modules that run after this one in the same session use the app's own engine.
    original_bind = database.SessionLocal.kw.get("bind")
    database.SessionLocal.configure(bind=engine)

    def _get_db():
        db = SessionLocal()
        try:
            yield db
        finally:
            db.close()

    app.dependency_overrides[get_db] = _get_db
    try:  # everything after the rebind, so a failing setup also restores it
        c = TestClient(app)
        r = c.post("/auth/register", json={"email": "owner@payables.example.com", "organization_name": "Pay Co",
                                           "admin_name": "Owner", "password": "Secret123"})
        assert r.status_code == 201, r.text
        c.headers["Authorization"] = f"Bearer {r.json()['tokens']['access_token']}"
        ids = {}
        with SessionLocal() as db:
            org = db.query(Organization).one()
            org.plan_id = db.query(Plan).filter(Plan.name == "Enterprise").one().id
            for name, ((opening, purchased, paid_total), bills, _, _) in CASES.items():
                su = Supplier(organization_id=org.id, name=name, opening_balance=opening,
                              total_purchases=purchased, total_paid=paid_total)
                db.add(su)
                db.flush()
                for number, issued, due, total, returned, paid, status in bills:
                    pi = PurchaseInvoice(organization_id=org.id, invoice_number=number, supplier_id=su.id,
                                         invoice_date=issued, status="approved", subtotal=total, total=total,
                                         return_amount=returned, amount_paid=paid)
                    db.add(pi)
                    db.flush()
                    db.add(SupplierInvoice(organization_id=org.id, supplier_id=su.id, purchase_id=pi.id,
                                           supplier_invoice_number=number, supplier_invoice_date=issued,
                                           due_date=due, status=status, subtotal=total, grand_total=total,
                                           return_amount=returned, amount_paid=paid))
                ids[name] = su.id
            db.commit()
        yield c, ids
    finally:
        app.dependency_overrides.pop(get_db, None)
        database.SessionLocal.configure(bind=original_bind)
        engine.dispose()


@pytest.mark.parametrize("name", list(CASES))
def test_dashboard_payables_match_report(env, name):
    c, ids = env
    _, _, want_payable, want_overdue = CASES[name]
    r = c.get("/reports/supplier-outstanding", params={"supplier_id": ids[name]})
    assert r.status_code == 200, r.text
    summary = r.json()["summary"]
    assert (summary["total_payable"], summary["total_overdue"]) == (want_payable, want_overdue)
    r = c.get("/dashboard/admin", params={"supplier_id": ids[name]})
    assert r.status_code == 200, r.text
    rp = r.json()["receivables_payables"]
    assert (rp["payables"], rp["overdue_payables"]) == (want_payable, want_overdue)


def test_firm_wide_totals_agree(env):
    c, _ = env
    report = c.get("/reports/supplier-outstanding").json()["summary"]
    rp = c.get("/dashboard/admin").json()["receivables_payables"]
    assert report["total_payable"] == rp["payables"] == round(sum(v[2] for v in CASES.values()), 2)
    assert report["total_overdue"] == rp["overdue_payables"] == round(sum(v[3] for v in CASES.values()), 2)
