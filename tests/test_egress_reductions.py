"""PlanetScale egress reductions: what is read from the database shrinks, what the API
returns does not change.

1. Category.image is deferred: a product / order / invoice line reaches its category
   through joined loads and no longer pulls the (possibly multi-MB base64) image; the
   category list and detail still return it.
2. The inline-upload conversion script: --dry-run changes nothing, --only limits it,
   a real run writes a backup first, --restore puts the old values back.
3. Staff Detail (build_staff_overview) sales block: "last order" per assigned customer
   now comes from one grouped query; it must equal the old load-every-order loop.
4. Reminder sweep: the default interval is 900 s.

Run:  python -m pytest tests/test_egress_reductions.py -q
Isolation: own engine on a temp SQLite file.
"""

import base64
import json
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

_TMP = Path(tempfile.mkdtemp(prefix="egress_"))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from sqlalchemy import create_engine, inspect  # noqa: E402
from sqlalchemy.orm import sessionmaker  # noqa: E402

import app.models  # noqa: E402,F401
from app.core.database import Base, get_db  # noqa: E402
from app.models import (  # noqa: E402
    Category, Customer, Invoice, InvoiceItem, Organization, Plan, Product, SalesOrder, SalesOrderItem, User,
)
from app.seed import seed_plans  # noqa: E402

engine = create_engine(f"sqlite:///{(_TMP / 'egress.db').as_posix()}", connect_args={"check_same_thread": False})
SessionLocal = sessionmaker(bind=engine, autocommit=False, autoflush=False)
BIG_IMAGE = "data:image/png;base64," + "A" * 400_000  # stands in for the 2.4 MB live images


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
    r = c.post("/auth/register", json={"email": "owner@egress.example.com", "organization_name": "Egress Co",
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


def _owner(db) -> User:
    return db.query(User).filter(User.email == "owner@egress.example.com").one()


# ------------------------------------------------------------ 1. Category.image


@pytest.fixture(scope="module")
def catalog(client):
    with SessionLocal() as db:
        org = _org(db)
        parent = Category(organization_id=org.id, name="Drinks", image=BIG_IMAGE)
        db.add(parent)
        db.flush()
        sub = Category(organization_id=org.id, name="Cola", parent_id=parent.id, image=BIG_IMAGE)
        db.add(sub)
        db.flush()
        prod = Product(organization_id=org.id, name="Cola 1L", sku="COLA-1", category_id=parent.id,
                       sub_category_id=sub.id, inventory_tracking=False)
        db.add(prod)
        cust = Customer(organization_id=org.id, name="Shop", opening_balance=0, total_billed=0, total_received=0)
        db.add(cust)
        db.flush()
        inv = Invoice(organization_id=org.id, invoice_number="IN-EG-1", customer_id=cust.id, total=100,
                      subtotal=100, amount_paid=0, status="unpaid")
        db.add(inv)
        db.flush()
        db.add(InvoiceItem(invoice_id=inv.id, product_id=prod.id, product_name="Cola 1L", quantity=1,
                           unit_price=100, line_total=100))
        so = SalesOrder(organization_id=org.id, order_number="SO-EG-1", customer_id=cust.id, total=100,
                        status="placed")
        db.add(so)
        db.flush()
        db.add(SalesOrderItem(order_id=so.id, product_id=prod.id, product_name="Cola 1L", quantity=1, unit_price=100,
                              line_total=100))
        db.commit()
        return {"parent": parent.id, "sub": sub.id, "product": prod.id, "invoice": inv.id, "order": so.id}


def _image_loaded(db) -> list[str]:
    """Names of the categories in this session whose image was read from the database."""
    return [obj.name for obj in db.identity_map.values()
            if isinstance(obj, Category) and "image" in inspect(obj).dict]


def test_invoice_order_and_product_loads_do_not_read_the_category_image(catalog):
    with SessionLocal() as db:
        inv = db.get(Invoice, catalog["invoice"])
        assert [i.product.category.name for i in inv.items] == ["Drinks"]
        assert inv.items[0].product.subcategory.parent_name == "Drinks"
        so = db.get(SalesOrder, catalog["order"])
        assert [i.product.category.name for i in so.items if i.product] == ["Drinks"]
        db.query(Product).all()
        assert _image_loaded(db) == []  # nothing read the multi-MB column


def test_category_list_and_detail_still_return_the_image(client, catalog):
    r = client.get("/categories")
    assert r.status_code == 200, r.text
    images = {row["id"]: row["image"] for row in r.json()}
    assert images[catalog["parent"]] == BIG_IMAGE and images[catalog["sub"]] == BIG_IMAGE
    r = client.get(f"/categories/{catalog['sub']}")
    assert r.status_code == 200, r.text
    assert r.json()["image"] == BIG_IMAGE and r.json()["parent_name"] == "Drinks"
    # options: id and name only, and the image is not read for it
    r = client.get("/categories/options")
    assert r.status_code == 200 and "image" not in r.json()[0]


def test_product_responses_unchanged(client, catalog):
    r = client.get(f"/products/{catalog['product']}")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["category"]["name"] == "Drinks" and body["subcategory"]["name"] == "Cola"
    assert "image" not in body["category"]


def test_category_image_update_still_works(client, catalog):
    r = client.patch(f"/categories/{catalog['sub']}", json={"image": "https://cdn.example.com/cola.png"})
    assert r.status_code == 200, r.text
    assert r.json()["image"] == "https://cdn.example.com/cola.png"
    r = client.patch(f"/categories/{catalog['sub']}", json={"image": BIG_IMAGE})
    assert r.status_code == 200 and r.json()["image"] == BIG_IMAGE


# ------------------------------------------------------- 2. conversion script


def _png_data_url() -> str:
    png = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg==")
    return "data:image/png;base64," + base64.b64encode(png).decode()


def test_conversion_dry_run_only_backup_and_restore(client, catalog, monkeypatch, capsys):
    from app.scripts import convert_inline_uploads as script

    with SessionLocal() as db:
        org = _org(db)
        cat = Category(organization_id=org.id, name="Convert Me", image=_png_data_url())
        db.add(cat)
        prod = db.get(Product, catalog["product"])
        prod.cover_image = _png_data_url()  # another model: --only Category must leave it
        db.commit()
        cat_id = cat.id

    def image_of(model, row_id, column):
        with SessionLocal() as db:
            return getattr(db.get(model, row_id), column)

    # dry run: lists it, changes nothing
    assert script.main(["--dry-run", "--only", "Category"]) == 0
    out = capsys.readouterr().out
    assert f"Category.image id={cat_id}" in out and "Would convert" in out
    assert image_of(Category, cat_id, "image").startswith("data:")

    # a real run needs a backup file, and R2 (or the explicit DB-storage flag)
    assert script.main(["--only", "Category", "--allow-db-storage"]) == 2
    assert script.main(["--only", "Category", "--backup", str(_TMP / "x.jsonl")]) == 2  # no R2 in tests

    backup = _TMP / "categories.jsonl"
    assert script.main(["--only", "Category", "--allow-db-storage", "--backup", str(backup)]) == 0
    new = image_of(Category, cat_id, "image")
    assert new.startswith("/files/")
    assert image_of(Product, catalog["product"], "cover_image").startswith("data:")  # untouched
    recs = [json.loads(line) for line in backup.read_text().splitlines()]
    assert {r["id"] for r in recs} >= {cat_id, catalog["parent"], catalog["sub"]}
    assert all(r["old"].startswith("data:") and r["new"].startswith("/files/") for r in recs)

    # the file is served
    r = client.get(new)
    assert r.status_code == 200 and r.content.startswith(b"\x89PNG")

    # second run: nothing left
    assert script.main(["--only", "Category", "--allow-db-storage", "--backup", str(_TMP / "again.jsonl")]) == 0
    assert "Converted 0 inline upload(s)" in capsys.readouterr().out

    # rollback
    assert script.main(["--restore", str(backup)]) == 0
    assert image_of(Category, cat_id, "image") == _png_data_url()
    assert image_of(Category, catalog["parent"], "image") == BIG_IMAGE


# ----------------------------------------------- 3. Staff Detail last order


def _old_last_order(db, staff) -> dict:
    """The loop this replaced, verbatim: every sale order of the employee, loaded whole."""
    from app.services import staff_overview_service as so
    from app.services.report_service import SALE_STATUSES

    last_order = {}
    for order in so._their_orders(db, staff).filter(SalesOrder.status.in_(SALE_STATUSES)).all():
        if order.customer_id:
            day = so._local_day(order.order_date or order.created_at)
            if order.customer_id not in last_order or day > last_order[order.customer_id]:
                last_order[order.customer_id] = day
    return last_order


def test_staff_detail_last_order_matches_the_old_loop(client):
    from app.services import staff_overview_service as so

    utc = timezone.utc
    base = datetime(2026, 11, 1, 12, tzinfo=utc)
    with SessionLocal() as db:
        org, staff = _org(db), _owner(db)
        other = User(organization_id=org.id, email="other@egress.example.com", name="Other",
                     password_hash="x", is_active=True)
        db.add(other)
        db.flush()

        def cust(name):
            c = Customer(organization_id=org.id, name=name, assigned_sales_officer_id=staff.id,
                         opening_balance=0, total_billed=0, total_received=0)
            db.add(c)
            db.flush()
            return c

        def order(c, status="placed", created=base, order_date=None, created_by=staff.id, salesperson=None):
            o = SalesOrder(organization_id=org.id, order_number=f"SO-LO-{len(db.new)}-{created.timestamp()}",
                           customer_id=c.id if c else None, total=10, status=status, created_at=created,
                           order_date=order_date, created_by=created_by, salesperson_id=salesperson)
            db.add(o)
            db.flush()

        a = cust("A order_date wins")
        order(a, created=base, order_date=base - timedelta(days=20))
        order(a, created=base - timedelta(days=5))                      # latest by coalesce
        b = cust("B local midnight")
        order(b, created=datetime(2026, 11, 3, 19, 0, tzinfo=utc))      # 4 Nov 00:30 IST
        c = cust("C no sale order")
        order(c, status="draft", created=base + timedelta(days=3))
        order(c, status="cancelled", created=base + timedelta(days=4))
        d = cust("D other staff only")
        order(d, created_by=other.id)
        e = cust("E salesperson, not creator")
        order(e, created_by=other.id, salesperson=staff.id, created=base + timedelta(days=1))
        order(None)                                                     # no customer
        db.commit()

    with SessionLocal() as db:
        staff = _owner(db)
        so._use_org_timezone(db, staff)
        old = _old_last_order(db, staff)
        _, start, end, df, dt = so._resolve_range("month", None, None)
        blocks = so._sales_blocks(db, staff, start, end, df, dt)
        rows = {r.id: r.last_order_date for r in blocks["assigned_customers"]}
        assert rows, "the staff member has assigned customers"
        for customer_id, shown in rows.items():
            expected = old[customer_id].isoformat() if customer_id in old else None
            assert shown == expected, (customer_id, shown, expected)
        names = {r.name: r.last_order_date for r in blocks["assigned_customers"]}
        assert names["B local midnight"] == "2026-11-04"
        assert names["C no sale order"] is None and names["D other staff only"] is None
        assert names["A order_date wins"] == (base - timedelta(days=5)).date().isoformat()


def test_staff_overview_endpoint_still_answers(client):
    with SessionLocal() as db:
        staff_id = _owner(db).id
    r = client.get(f"/users/{staff_id}/overview", params={"period": "month"})
    assert r.status_code == 200, r.text


# --------------------------------------------------------- 4. reminder sweep


def test_reminder_default_interval_is_15_minutes():
    from app.core.config import Settings

    assert Settings(_env_file=None).follow_up_reminder_interval_seconds == 900

