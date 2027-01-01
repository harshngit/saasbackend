"""GET /products must not run one query per product or per variant.

Seeds 500 products (stock in 2 warehouses, categories with a parent, brand, supplier,
pricing, 100 of them with 2 variants each), then counts the SQL statements and the time
of one GET /products?page_size=100 -- the call the Create Purchase screen makes. The
count must be a small fixed number, the same for 100 or 10 products on the page.

Runs with the four variant stock-level columns present (as on DEV / production) and
also without them (a fresh database), since both code paths used to query per variant.
"""

import os
import sys
import time
import uuid

import pytest
from sqlalchemy import event, text

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from fastapi.testclient import TestClient  # noqa: E402

from app.core.database import Base, SessionLocal, engine  # noqa: E402
from app.core.security import create_access_token, hash_password  # noqa: E402
from app.main import app  # noqa: E402
from app.models import (  # noqa: E402
    Brand, Category, Organization, Product, ProductPricing, ProductVariant, Supplier, User, Warehouse,
)
from app.models.enums import UserRole  # noqa: E402
from app.services import entitlement_service, role_service, stock_service, variant_levels  # noqa: E402

c = TestClient(app)

N_PRODUCTS = 500
MAX_STATEMENTS = 12   # whatever the page size: fixed, never per product / variant


@pytest.fixture(scope="module", autouse=True)
def _schema():
    Base.metadata.create_all(engine)


@pytest.fixture(autouse=True)
def _no_plan_gates(monkeypatch):
    monkeypatch.setattr(entitlement_service, "check_entitlement", lambda *a, **k: None)
    monkeypatch.setattr(entitlement_service, "check_limit", lambda *a, **k: None)
    monkeypatch.setattr(entitlement_service, "has_entitlement", lambda *a, **k: True)


@pytest.fixture(scope="module")
def firm():
    tag = uuid.uuid4().hex[:6]
    with SessionLocal() as db:
        org = Organization(name=f"QA-TEST PL {tag}", company_code=f"CMP-{uuid.uuid4().int % 90000 + 10000}")
        db.add(org)
        db.flush()
        role_service.seed_default_roles(db, org.id)
        admin = User(email=f"qa.pl.{tag}@example.com", name="QA admin", organization_id=org.id,
                     system_role="admin", role=UserRole.ADMIN, password_hash=hash_password("x"), is_active=True)
        db.add(admin)
        whs = [Warehouse(organization_id=org.id, name=f"WH{i} {tag}", code=f"W{i}{tag}", is_default=(i == 0),
                         is_active=True) for i in range(2)]
        parent = Category(organization_id=org.id, name=f"Parent {tag}")
        db.add_all(whs + [parent])
        db.flush()
        sub = Category(organization_id=org.id, name=f"Sub {tag}", parent_id=parent.id)
        brand = Brand(organization_id=org.id, name=f"Brand {tag}")
        supplier = Supplier(organization_id=org.id, name=f"Supplier {tag}")
        db.add_all([sub, brand, supplier])
        db.flush()
        for i in range(N_PRODUCTS):
            p = Product(organization_id=org.id, name=f"QA-TEST P{i:04d} {tag}", sku=f"PL-{tag}-{i}", price=10 + i,
                        category_id=parent.id, sub_category_id=sub.id, brand_id=brand.id,
                        preferred_supplier_id=supplier.id, product_tags=["a", "b"])
            p.pricing = ProductPricing(purchase_price=5, selling_price=10 + i)
            if i % 5 == 0:
                p.has_variants = True
                p.variations = [ProductVariant(organization_id=org.id, variant_code=f"V{i}-{k}",
                                               name=f"Size {k}", price=10, inventory=0) for k in range(2)]
            db.add(p)
            db.flush()
            if not p.has_variants:
                for w in whs:
                    stock_service.adjust_on_hand(db, org.id, w.id, p.id, None, 3, movement_type="opening")
        db.commit()
        return {"h": {"Authorization": f"Bearer {create_access_token(admin.id, 'admin', org.id)}"}}


def _measure(firm, query):
    statements = []

    def _count(conn, cursor, statement, params, context, executemany):  # noqa: ANN001
        statements.append(statement)

    event.listen(engine, "before_cursor_execute", _count)
    try:
        start = time.perf_counter()
        r = c.get(f"/products{query}", headers=firm["h"])
        elapsed = time.perf_counter() - start
    finally:
        event.remove(engine, "before_cursor_execute", _count)
    assert r.status_code == 200, r.text
    return r.json(), len(statements), elapsed


def _with_level_columns(present: bool):
    with engine.begin() as conn:
        cols = {row[1] for row in conn.execute(text("PRAGMA table_info(product_variants)"))}
        for name in variant_levels.LEVEL_FIELDS:
            if present and name not in cols:
                conn.execute(text(f"ALTER TABLE product_variants ADD COLUMN {name} INTEGER"))
            if not present and name in cols:
                conn.execute(text(f"ALTER TABLE product_variants DROP COLUMN {name}"))
    variant_levels.reset_cache()


@pytest.mark.parametrize("levels_present", [True, False])
def test_products_list_statement_count_is_fixed(firm, levels_present):
    _with_level_columns(levels_present)
    try:
        c.get("/products?page_size=1", headers=firm["h"])     # warm-up (auth, caches)
        body, n100, t100 = _measure(firm, "?page_size=100")
        _, n10, t10 = _measure(firm, "?page_size=10")
        print(f"\n[levels_present={levels_present}] page_size=100: {n100} statements, {t100:.3f}s; "
              f"page_size=10: {n10} statements, {t10:.3f}s")
        assert body["total"] == N_PRODUCTS and len(body["items"]) == 100
        with_variants = [p for p in body["items"] if p["variations"]]
        assert with_variants and all(len(p["variations"]) == 2 for p in with_variants)
        v = with_variants[0]["variations"][0]
        assert set(variant_levels.LEVEL_FIELDS) <= set(v)     # the four fields are still returned
        first = body["items"][0]
        assert first["category"]["name"].startswith("Parent") and first["subcategory"]["parent_name"].startswith("Parent")
        assert first["supplier"]["name"].startswith("Supplier") and first["brand_ref"]["name"].startswith("Brand")
        assert first["pricing"]["purchase_price"] == 5
        assert n100 <= MAX_STATEMENTS, f"{n100} statements for 100 products"
        # At most one more: the single batched stock-level read for a page that has variants.
        assert n100 - n10 <= 1, "statement count grows with the number of products on the page"
    finally:
        _with_level_columns(False)
