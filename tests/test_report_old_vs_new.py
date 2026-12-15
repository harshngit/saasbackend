"""Reports read less from the database; what they return does not change.

The report builders were changed to read only the columns they show, to page the sales
transactions in SQL and to default to the current month when called with no dates. This
test runs the report module as it was before those changes (commit 778537e, read with
`git show`) and the current one on the same small but varied data, and requires identical
output: rows, pagination meta, summary, totals and the export, for every report type,
over no dates (current month), 30 days and one year, with the filters each report takes.

The data covers what the reports branch on: tax rates and an invoice discount (GST split,
intra and inter state), sale-time cost snapshots (some missing), walk-in invoices, lines
whose product was removed, void invoices, cash / UPI / card / split / on-account payments,
customers with and without a business name, and expenses.

Run:  python -m pytest tests/test_report_old_vs_new.py -q
Isolation: own engine on a temp SQLite file. Skipped when git or the commit is missing.
"""

import importlib.util
import json
import random
import subprocess
import sys
import tempfile
import uuid
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent
_TMP = Path(tempfile.mkdtemp(prefix="report_old_new_"))
sys.path.insert(0, str(_ROOT))

import pytest  # noqa: E402
from fastapi import HTTPException  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from sqlalchemy import create_engine  # noqa: E402
from sqlalchemy.orm import sessionmaker  # noqa: E402

import app.models  # noqa: E402,F401
from app.core.database import Base, get_db  # noqa: E402
from app.models import (  # noqa: E402
    Customer, CustomerPayment, Invoice, InvoiceItem, Organization, Plan, Product, SalesOrder, SalesOrderItem, User,
)
from app.models.customer import PaymentSplit  # noqa: E402
from app.models.expense import Expense  # noqa: E402
from app.models.purchase_invoice import PurchaseInvoice  # noqa: E402
from app.models.supplier import Supplier  # noqa: E402
from app.models.supplier_invoice import SupplierInvoice  # noqa: E402
from app.seed import seed_plans  # noqa: E402
from app.services import report_service as new  # noqa: E402

OLD_COMMIT = "778537e"  # report_service.py before the memory changes

engine = create_engine(f"sqlite:///{(_TMP / 'reports.db').as_posix()}", connect_args={"check_same_thread": False})
SessionLocal = sessionmaker(bind=engine, autocommit=False, autoflush=False)


def _load_old():
    try:
        src = subprocess.run(
            ["git", "show", f"{OLD_COMMIT}:app/services/report_service.py"],
            cwd=_ROOT, capture_output=True, text=True, encoding="utf-8", check=True,
        ).stdout
    except (OSError, subprocess.CalledProcessError):
        pytest.skip(f"git or commit {OLD_COMMIT} not available")
    path = _TMP / "old_report_service.py"
    path.write_text(src, encoding="utf-8")
    spec = importlib.util.spec_from_file_location("old_report_service", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _seed(db, org: Organization, owner: User) -> None:
    rnd = random.Random(7)
    org.state = "Maharashtra"
    org.gst_number = "27ABCDE1234F1Z5"
    now = datetime.now(timezone.utc)
    prods = []
    for i in range(6):
        p = Product(organization_id=org.id, name=f"Prod {i}", sku=f"SK-{i}" if i % 2 else None,
                    inventory_tracking=False)
        db.add(p)
        prods.append(p)
    custs = []
    for i in range(10):
        c = Customer(organization_id=org.id, name=f"Cust {i}", phone=f"98{i:08d}", city="Pune",
                     business_name=f"Biz {i} Pvt Ltd" if i % 3 == 0 else None,
                     state="Maharashtra" if i % 2 else "Karnataka",
                     gst_number=("27" if i % 2 else "29") + f"AAAAA{i:04d}A1Z5" if i % 4 else None,
                     credit_limit=5000.0 if i % 5 == 0 else None,
                     assigned_sales_officer_id=owner.id, opening_balance=0, total_billed=0, total_received=0)
        db.add(c)
        custs.append(c)
    db.flush()
    for n in range(240):
        when = now - timedelta(hours=n * 40 + rnd.randint(0, 5))
        walk_in = n % 15 == 7
        cu = None if walk_in else custs[n % len(custs)]
        so = SalesOrder(id=str(uuid.uuid4()), organization_id=org.id, order_number=f"SO-{n}",
                        customer_id=cu.id if cu else None, total=0, status="placed", created_at=when,
                        created_by=owner.id, salesperson_id=owner.id if n % 4 else None)
        lines = []
        for k in range(1 + n % 3):
            prod = prods[(n + k) % len(prods)]
            qty = 1 + (n + k) % 4
            price = round(50 + rnd.random() * 200, 2)
            rate = (0, 5, 12, 18)[(n + k) % 4]
            line_total = round(qty * price, 2)
            tax = round(line_total * rate / 100, 2)
            cost = None if (n + k) % 6 == 0 else (0.0 if (n + k) % 6 == 1 else round(price * 0.6, 2))
            lines.append((prod, qty, price, rate, line_total, tax, cost, (n + k) % 9 == 4))
        subtotal = round(sum(x[4] for x in lines), 2)
        tax_total = round(sum(x[5] for x in lines), 2)
        discount = 25.0 if n % 5 == 0 else 0.0
        total = round(subtotal - discount + tax_total, 2)
        so.total = total
        status = "void" if n % 23 == 11 else ("paid" if n % 3 == 0 else ("unpaid" if n % 3 == 1 else "partially_paid"))
        paid = total if status == "paid" else (round(total / 2, 2) if status == "partially_paid" else 0.0)
        inv = Invoice(id=str(uuid.uuid4()), organization_id=org.id, invoice_number=f"INV-{n:04d}",
                      customer_id=cu.id if cu else None, walk_in_name=f"Walk-in {n}" if walk_in else None,
                      order_id=so.id, subtotal=subtotal, discount=discount, tax=tax_total, total=total,
                      amount_paid=paid, status=status, invoice_date=when, created_at=when,
                      due_date=when + timedelta(days=15 if n % 2 else 45))
        db.add_all([so, inv])
        for prod, qty, price, rate, line_total, tax, cost, no_product in lines:
            soi = SalesOrderItem(id=str(uuid.uuid4()), order_id=so.id, product_id=prod.id, product_name=prod.name,
                                 quantity=qty, unit_price=price, line_total=line_total, tax_rate=rate,
                                 tax_amount=tax, cost_price=cost)
            db.add(soi)
            db.add(InvoiceItem(invoice_id=inv.id, product_id=None if no_product else prod.id,
                               product_name="" if no_product and n % 2 else prod.name, quantity=qty,
                               unit_price=price, line_total=line_total, tax=tax, tax_amount=tax, tax_rate=rate,
                               order_item_id=soi.id if n % 7 else None))
        if paid:
            mode = ("cash", "upi", "Google Pay", "card", "split", "cheque")[n % 6]
            pay = CustomerPayment(organization_id=org.id, customer_id=cu.id if cu else None, amount=paid,
                                  received_on=when + timedelta(hours=2), created_at=when, order_id=so.id,
                                  invoice_id=inv.id if n % 8 else None, payment_mode=mode,
                                  receipt_number=f"RCPT-{n:04d}" if n % 5 else None,
                                  reference=f"REF{n}" if n % 4 == 0 else None)
            db.add(pay)
            db.flush()
            if mode == "split":
                half = round(paid / 2, 2)
                db.add(PaymentSplit(organization_id=org.id, payment_id=pay.id, payment_mode="cash", amount=half))
                db.add(PaymentSplit(organization_id=org.id, payment_id=pay.id, payment_mode="upi",
                                    amount=round(paid - half, 2)))
        if cu:
            cu.total_billed = (cu.total_billed or 0) + total
            cu.total_received = (cu.total_received or 0) + paid
        if n % 6 == 0:
            db.add(Expense(organization_id=org.id, category=("Fuel", "Rent", "Salary")[n % 3],
                           amount=100.0 + n, expense_date=when, payment_mode="cash", status="approved"))
    db.flush()
    for cu in custs:
        cu.recompute_outstanding()
    # Supplier bills for supplier-outstanding: recorded and draft, unpaid / part / fully paid,
    # returns, due dates past, future and missing, suppliers with and without a code.
    sups = []
    for i in range(5):
        s = Supplier(organization_id=org.id, name=f"Vendor {i}", supplier_code=f"V-{i}" if i % 2 else None)
        db.add(s)
        sups.append(s)
    db.flush()
    for n in range(60):
        su = sups[n % len(sups)]
        when = now - timedelta(days=n * 3)
        total = round(500 + n * 17.5, 2)
        pi = PurchaseInvoice(id=str(uuid.uuid4()), organization_id=org.id, supplier_id=su.id,
                             invoice_number=f"PB-{n}", invoice_date=when, status="received",
                             subtotal=total, total=total)
        db.add(pi)
        paid = 0.0 if n % 3 == 0 else (total if n % 4 == 1 else round(total / 3, 2))
        ret = 40.0 if n % 7 == 0 else 0.0
        db.add(SupplierInvoice(organization_id=org.id, supplier_id=su.id, purchase_id=pi.id,
                               supplier_invoice_number=f"SINV-{n:03d}", supplier_invoice_date=when,
                               due_date=None if n % 9 == 0 else when + timedelta(days=(15, 30, 60, 120)[n % 4]),
                               status="draft" if n % 11 == 0 else "recorded",
                               verification_status=("pending", "verified", "mismatch")[n % 3],
                               payment_status="unpaid" if not paid else ("paid" if paid >= total - ret else "partial"),
                               subtotal=total, grand_total=total, amount_paid=paid, return_amount=ret,
                               created_at=when))
    db.commit()


@pytest.fixture(scope="module")
def env():
    old = _load_old()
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
    r = c.post("/auth/register", json={"email": "owner@reports.example.com", "organization_name": "Reports Co",
                                       "admin_name": "Owner", "password": "Secret123"})
    assert r.status_code == 201, r.text
    app.dependency_overrides.pop(get_db, None)
    db = SessionLocal()
    org = db.query(Organization).one()
    org.plan_id = db.query(Plan).filter(Plan.name == "Enterprise").one().id
    _seed(db, org, db.query(User).filter(User.email == "owner@reports.example.com").one())
    yield old, db, org.id
    db.close()


# Includes the edge cases the frontend paging (Excel built page by page) can hit: past the
# last page, size 1, size 0, page 0 and a size above the cap.
PAGES = [(1, 25), (2, 25), (3, 7), (1, 1000), (99, 25), (1, 1), (1, 0), (0, 25), (1, 20000)]
# Old code read these sources with no ORDER BY, so rows on the same date came in whatever
# order the database returned; the new code orders them. Rows are compared as a set there.
UNORDERED_TIES = {"daily-transaction"}


def _j(x) -> str:
    return json.dumps(x, sort_keys=True, default=str)


def _call(db, org_id, mod, rtype, df, dt, filters, export=False, page=1, size=25):
    f = dict(filters)
    if not export:
        f.update(page=page, page_size=size)
    try:
        return mod.build_report(db, org_id, rtype, df, dt, f, is_export=export)
    except HTTPException as e:
        return {"error": e.status_code, "detail": e.detail}


def _filters(db, org_id) -> dict:
    cust = db.query(Customer).filter(Customer.organization_id == org_id, Customer.business_name.isnot(None)).first()
    prod = db.query(Product).filter(Product.organization_id == org_id).first()
    sup = db.query(Supplier).filter(Supplier.organization_id == org_id, Supplier.name == "Vendor 1").one()
    return {
        "sales": [{}, {"group_by": "customer"}, {"group_by": "salesperson"}, {"group_by": "product"},
                  {"customer_id": cust.id}, {"search": "INV-01"}, {"product_id": prod.id},
                  {"payment_status": "unpaid"}],
        "customer-outstanding": [{}, {"overdue_only": "true"}, {"ageing_bucket": "31_60"},
                                 {"customer_id": cust.id}, {"search": "Biz"}],
        "payment-collection": [{}, {"payment_mode": "cash"}, {"payment_mode": "upi"}, {"payment_mode": "card"},
                               {"customer_id": cust.id}, {"search": "Cust 1"}],
        "cash-collection": [{}, {"customer_id": cust.id}, {"search": "Biz"}],
        "daily-transaction": [{}, {"search": "Cust 3"}, {"search": "sale"}],
        "cash-flow-sheet": [{}, {"search": "cash"}],
        "gst-summary": [{}, {"group_by": "transaction"}, {"group_by": "transaction", "customer_id": cust.id},
                        {"group_by": "transaction", "search": "INV-01", "sort_by": "total_amount",
                         "sort_order": "asc"}],
        "statement-of-pl": [{}, {"section": "revenue"}, {"section": "cogs"}, {"search": "Prod 2"}],
        "notes-to-pl": [{"line_item": "revenue"}, {"line_item": "cogs"}, {"line_item": "cogs", "search": "Prod 1"}],
        "supplier-outstanding": [{}, {"overdue_only": "true"}, {"ageing_bucket": "31_60"}, {"ageing_bucket": "90_plus"},
                                 {"supplier_id": sup.id}, {"search": "Vendor 1"}, {"payment_status": "partial"},
                                 {"verification_status": "verified"}],
        "sales-overview": [{}, {"search": "SO-1"}, {"customer_id": cust.id}],
    }


@pytest.mark.parametrize("rtype", sorted(new.REPORT_TYPES))
def test_report_matches_old_code(env, rtype):
    old, db, org_id = env
    today = date.today()
    ranges = [(None, None),
              ((today - timedelta(days=30)).isoformat(), today.isoformat()),
              ((today - timedelta(days=365)).isoformat(), today.isoformat())]
    unordered = rtype in UNORDERED_TIES
    old_paginate = old._paginate
    mismatches = []

    def check(label, a, b, as_set=False):
        if as_set:
            a = dict(a, rows=sorted(_j(r) for r in a["rows"]))
            b = dict(b, rows=sorted(_j(r) for r in b["rows"]))
        if _j(a) != _j(b):
            diff = [k for k in sorted(set(a) | set(b)) if _j(a.get(k)) != _j(b.get(k))]
            mismatches.append(f"{label}: {diff} old={_j({k: a.get(k) for k in diff})[:300]} "
                              f"new={_j({k: b.get(k) for k in diff})[:300]}")

    for filters in _filters(db, org_id).get(rtype, [{}]):
        for nd, ndt in ranges:
            # The old code is called with the dates the new one defaults to (current month).
            df, dt = (new.default_period(db, org_id) if nd is None and ndt is None and rtype in new.PERIOD_REPORTS
                      else (nd, ndt))
            old._paginate = lambda rows, page, size: (rows, {"page": 1, "page_size": size, "total": len(rows),
                                                             "total_pages": 1})
            try:
                full = _call(db, org_id, old, rtype, df, dt, filters, page=1, size=10**9)
            finally:
                old._paginate = old_paginate
            label = f"{rtype} {filters} {nd}..{ndt}"
            for page, size in PAGES:
                b = _call(db, org_id, new, rtype, nd, ndt, filters, page=page, size=size)
                if "error" in full:
                    check(f"{label} p{page}/{size}", full, b)
                    continue
                rows, meta = old_paginate(full["rows"], page, size)
                a = dict(full, rows=rows, pagination=meta, date_from=df, date_to=dt)
                if unordered:
                    a = dict(a, rows=len(rows))
                    b = dict(b, rows=len(b.get("rows", [])))
                check(f"{label} p{page}/{size}", a, b)
            if unordered and "error" not in full:
                b = _call(db, org_id, new, rtype, nd, ndt, filters, page=1, size=10000)
                check(f"{label} all rows", {"rows": full["rows"]}, {"rows": b["rows"]}, as_set=True)
            a = _call(db, org_id, old, rtype, df, dt, filters, export=True)
            b = _call(db, org_id, new, rtype, nd, ndt, filters, export=True)
            if "error" not in a:
                a = dict(a, date_from=df, date_to=dt)
            check(f"{label} export", a, b, as_set=unordered and "error" not in a)
            db.expunge_all()
    assert not mismatches, "\n".join(mismatches[:10])


def test_month_default_only_when_no_dates(env):
    """No dates: only sales and daily-transaction cover the 1st of this month to today (and
    say so); every other report keeps its no-dates meaning (all time, or balances as of
    today) -- the Accountant Dashboard calls customer-outstanding, supplier-outstanding and
    gst-summary with no dates. With one end given, nothing is defaulted."""
    _, db, org_id = env
    first, today = new.default_period(db, org_id)
    assert first.endswith("-01") and first[:7] == today[:7]
    assert new.PERIOD_REPORTS == {"sales", "daily-transaction"}
    for rtype in ("sales", "daily-transaction"):
        r = new.build_report(db, org_id, rtype, None, None, {})
        assert (r["date_from"], r["date_to"]) == (first, today), rtype
    r = new.build_report(db, org_id, "sales", "2020-01-01", None, {})
    assert (r["date_from"], r["date_to"]) == ("2020-01-01", None)
    for rtype in sorted(new.REPORT_TYPES - new.PERIOD_REPORTS):
        params = {"notes-to-pl": {"line_item": "revenue"},
                  "notes-to-balance-sheet": {"line_item": "cash_and_bank"}}.get(rtype, {})
        r = new.build_report(db, org_id, rtype, None, None, params)
        assert (r.get("date_from"), r.get("date_to")) == (None, None), rtype
