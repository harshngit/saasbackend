"""GET /dashboard/admin?delivery_partner_id=...: the dashboard narrowed to the orders whose
delivery is assigned to the selected people.

- Each order counts once, even with several deliveries or several selected people (IN subquery).
- Sales, orders, today, delivered, collections, receivables, top customers/products, trend and
  recent orders are narrowed; purchases, payables and stock are not.
- Expenses follow the customer filter's rule: left out (0, no breakdown).
- An ID that is not a user of the caller's firm -> 400, like customer_id.
- Filtered and unfiltered results never share a cache entry.

Run:  python -m pytest tests/test_dashboard_delivery_partner_filter.py -q
Isolation: own engine on a temp SQLite file.
"""

import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

_TMP = Path(tempfile.mkdtemp(prefix="dash_partner_"))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from sqlalchemy import create_engine  # noqa: E402
from sqlalchemy.orm import sessionmaker  # noqa: E402

import app.models  # noqa: E402,F401
from app.core.database import Base, get_db  # noqa: E402
from app.models import (  # noqa: E402
    Customer, CustomerPayment, Delivery, Expense, Invoice, Organization, Plan, SalesOrder, SalesOrderItem, User,
)
from app.seed import seed_plans  # noqa: E402

engine = create_engine(f"sqlite:///{(_TMP / 'dash.db').as_posix()}", connect_args={"check_same_thread": False})
SessionLocal = sessionmaker(bind=engine, autocommit=False, autoflush=False)
NOW = datetime.now(timezone.utc)


@pytest.fixture(scope="module")
def env():
    Base.metadata.create_all(bind=engine)
    with SessionLocal() as db:
        seed_plans(db)
    import app.core.database as database
    from app.main import app

    original_bind = database.SessionLocal.kw.get("bind")
    database.SessionLocal.configure(bind=engine)

    def _get_db():
        db = SessionLocal()
        try:
            yield db
        finally:
            db.close()

    app.dependency_overrides[get_db] = _get_db
    try:
        c = TestClient(app)
        r = c.post("/auth/register", json={"email": "owner@partner.example.com", "organization_name": "Partner Co",
                                           "admin_name": "Owner", "password": "Secret123"})
        assert r.status_code == 201, r.text
        c.headers["Authorization"] = f"Bearer {r.json()['tokens']['access_token']}"
        ids = {}
        with SessionLocal() as db:
            org = db.query(Organization).one()
            org.plan_id = db.query(Plan).filter(Plan.name == "Enterprise").one().id
            p1 = User(organization_id=org.id, name="Driver One", email="d1@partner.example.com", password_hash="x")
            p2 = User(organization_id=org.id, name="Driver Two", email="d2@partner.example.com", password_hash="x")
            # Balance matches its open invoices (70 + 350), so no customer credit is shown.
            cust = Customer(organization_id=org.id, name="Shop", outstanding_balance=420.0)
            db.add_all([p1, p2, cust])
            db.flush()
            orders = {}
            for name, total in (("O1", 100.0), ("O2", 200.0), ("O3", 400.0)):
                o = SalesOrder(organization_id=org.id, order_number=name, customer_id=cust.id, status="placed",
                               total=total, created_at=NOW)
                db.add(o)
                db.flush()
                db.add(SalesOrderItem(order_id=o.id, product_name=f"P-{name}", quantity=1, line_total=total))
                orders[name] = o
            n = 0

            def delivery(order, partner, status="planned"):
                nonlocal n
                n += 1
                db.add(Delivery(organization_id=org.id, delivery_note_number=f"DN-{n}", sales_order_id=order.id,
                                customer_id=cust.id, delivery_partner_id=partner.id, status=status,
                                confirmed_at=NOW if status == "delivered" else None))

            # O1: two deliveries by P1 (one delivered today) and one by P2 -> still one order.
            delivery(orders["O1"], p1, "delivered")
            delivery(orders["O1"], p1)
            delivery(orders["O1"], p2)
            delivery(orders["O2"], p2)
            # O3: no delivery at all.
            inv1 = Invoice(organization_id=org.id, invoice_number="INV-1", order_id=orders["O1"].id,
                           customer_id=cust.id, total=100.0, amount_paid=30.0, subtotal=100.0, status="partial")
            inv3 = Invoice(organization_id=org.id, invoice_number="INV-3", order_id=orders["O3"].id,
                           customer_id=cust.id, total=400.0, amount_paid=50.0, subtotal=400.0, status="partial")
            db.add_all([inv1, inv3])
            db.flush()
            # Payments settle their invoice (attached, so no unallocated customer credit).
            db.add(CustomerPayment(organization_id=org.id, customer_id=cust.id, order_id=orders["O1"].id,
                                   invoice_id=inv1.id, amount=30.0, received_on=NOW))
            db.add(CustomerPayment(organization_id=org.id, customer_id=cust.id, order_id=orders["O3"].id,
                                   invoice_id=inv3.id, amount=50.0, received_on=NOW))
            db.add(Expense(organization_id=org.id, category="Fuel", amount=999.0, status="approved",
                           expense_date=NOW))
            db.commit()
            ids = {"P1": p1.id, "P2": p2.id, **{k: o.id for k, o in orders.items()}}
        yield c, ids
    finally:
        app.dependency_overrides.pop(get_db, None)
        database.SessionLocal.configure(bind=original_bind)
        engine.dispose()


def dash(c, **params):
    r = c.get("/dashboard/admin", params=params)
    assert r.status_code == 200, r.text
    return r.json()


def test_one_partner_counts_each_order_once(env):
    c, ids = env
    d = dash(c, delivery_partner_id=ids["P1"])
    assert d["filters"]["delivery_partner_ids"] == [ids["P1"]]
    assert d["filters"]["delivery_partner_id"] == ids["P1"]
    assert d["applied_delivery_partner_ids"] == [ids["P1"]]
    assert d["summary"]["period_sales"] == 100.0
    assert d["summary"]["today_sales"] == 100.0
    assert d["orders"]["total"] == 1
    assert d["today"]["orders"] == 1
    assert d["today"]["delivered"] == 1
    assert [o["id"] for o in d["recent_orders"]] == [ids["O1"]]
    assert [(t["sales"], t["orders"]) for t in d["top_customers"]] == [(100.0, 1)]
    assert [p["sales_amount"] for p in d["top_products"]] == [100.0]
    assert sum(p["orders"] for p in d["sales_trend"]) == 1
    assert d["receivables_payables"]["receivables"] == 70.0
    assert round(sum(p["inflow"] for p in d["cashflow"]), 2) == 30.0


def test_two_partners_sharing_an_order_count_it_once(env):
    c, ids = env
    d = c.get("/dashboard/admin", params=[("delivery_partner_id", ids["P2"]), ("delivery_partner_id", ids["P1"])])
    assert d.status_code == 200, d.text
    d = d.json()
    assert d["filters"]["delivery_partner_ids"] == sorted([ids["P1"], ids["P2"]])
    assert d["applied_delivery_partner_ids"] == sorted([ids["P1"], ids["P2"]])
    assert d["summary"]["period_sales"] == 300.0
    assert d["orders"]["total"] == 2
    assert sorted(o["id"] for o in d["recent_orders"]) == sorted([ids["O1"], ids["O2"]])
    assert [(t["sales"], t["orders"]) for t in d["top_customers"]] == [(300.0, 2)]


def test_expenses_left_out_purchases_and_stock_unchanged_and_cache_separate(env):
    c, ids = env
    full = dash(c)
    narrowed = dash(c, delivery_partner_id=ids["P1"])
    again = dash(c)
    assert full == again
    assert full["applied_delivery_partner_ids"] == [] and full["filters"]["delivery_partner_ids"] == []
    assert full["filters"]["delivery_partner_id"] is None
    assert full["summary"]["period_sales"] == 700.0
    assert full["summary"]["expenses"] == 999.0
    assert narrowed["summary"]["expenses"] == 0.0
    assert narrowed["expense_breakdown"] == []
    assert narrowed["summary"]["purchases"] == full["summary"]["purchases"]
    assert narrowed["receivables_payables"]["payables"] == full["receivables_payables"]["payables"]
    assert narrowed["stock_watch"] == full["stock_watch"]
    # today_overall stays the whole firm's.
    assert narrowed["today_overall"]["orders"] == full["today_overall"]["orders"] == 3


def test_unknown_partner_is_rejected_like_customer_filter(env):
    c, _ = env
    r = c.get("/dashboard/admin", params={"delivery_partner_id": "not-a-user"})
    assert r.status_code == 400
    assert "delivery_partner_id is not in your firm" in r.text
    r = c.get("/dashboard/admin", params={"customer_id": "not-a-customer"})
    assert r.status_code == 400
