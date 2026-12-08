"""Per-variant minimum / maximum / reorder level / reorder quantity: saved on POST and PATCH,
returned by GET /products/{id}. Before alembic/pending/archive/variant_stock_levels.sql has run (no
columns), variants work exactly as before and the four values come back null."""
import os
import sys
import uuid

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from fastapi.testclient import TestClient  # noqa: E402
from sqlalchemy import text  # noqa: E402

from app.core.database import Base, SessionLocal, auto_add_missing_columns, engine  # noqa: E402
from app.core.security import create_access_token, hash_password  # noqa: E402
from app.main import app  # noqa: E402
from app.models import Organization, OrganizationStatus, Plan, User, UserRole  # noqa: E402
from app.seed import seed_plans  # noqa: E402
from app.services import org_service, role_service, variant_levels  # noqa: E402

Base.metadata.create_all(bind=engine)
auto_add_missing_columns()
with SessionLocal() as _db:
    seed_plans(_db)

client = TestClient(app)
LEVELS = variant_levels.LEVEL_FIELDS
# What alembic/pending/archive/variant_stock_levels.sql does (applied in production 2026-12-08).
with engine.begin() as _conn:
    for _col in LEVELS:
        _conn.execute(text(f"ALTER TABLE product_variants ADD COLUMN IF NOT EXISTS {_col} INTEGER"))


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
        return {"h": {"Authorization": f"Bearer {create_access_token(u.id, 'admin', org.id)}"}}


def _levels(v: dict) -> tuple:
    return tuple(v[k] for k in LEVELS)


def _create(f: dict, variations: list) -> dict:
    r = client.post("/products", json={"name": f"Shirt {uuid.uuid4().hex[:5]}", "has_variants": True,
                                       "variations": variations}, headers=f["h"])
    assert r.status_code == 201, r.text
    return r.json()


def _get(f: dict, pid: str) -> dict:
    r = client.get(f"/products/{pid}", headers=f["h"])
    assert r.status_code == 200, r.text
    return r.json()


def _by_name(product: dict) -> dict:
    return {v["name"]: v for v in product["variations"]}


def test_create_get_and_patch_variant_levels():
    variant_levels.reset_cache()
    f = _firm()
    p = _create(f, [
        {"name": "Small", "price": 100, "inventory": 5, "minimum_stock_level": 2, "maximum_stock_level": 50,
         "reorder_level": 4, "reorder_quantity": 20},
        {"name": "Large", "price": 120, "inventory": 7, "minimum_stock_level": 3, "maximum_stock_level": 60,
         "reorder_level": 6, "reorder_quantity": 30},
    ])
    assert {_levels(v) for v in p["variations"]} == {(2, 50, 4, 20), (3, 60, 6, 30)}   # create response
    got = _by_name(_get(f, p["id"]))
    assert _levels(got["Small"]) == (2, 50, 4, 20) and _levels(got["Large"]) == (3, 60, 6, 30)
    assert got["Small"]["inventory"] == 5                                               # opening stock unchanged

    # PATCH one variant's levels; the other is left alone
    small = got["Small"]
    r = client.patch(f"/products/{p['id']}", json={"variations": [
        {"id": small["id"], "name": "Small", "minimum_stock_level": 1, "reorder_level": 9}]}, headers=f["h"])
    assert r.status_code == 200, r.text
    got = _by_name(_get(f, p["id"]))
    assert _levels(got["Small"]) == (1, 50, 9, 20)
    assert _levels(got["Large"]) == (3, 60, 6, 30)


def test_old_payload_without_levels_unchanged():
    f = _firm()
    p = _create(f, [{"name": "Red", "price": 10, "inventory": 3}])
    v = _get(f, p["id"])["variations"][0]
    assert _levels(v) == (None, None, None, None) and v["inventory"] == 3
    # a PATCH that does not send the levels keeps them
    p2 = _create(f, [{"name": "Blue", "price": 10, "reorder_level": 8}])
    vid = p2["variations"][0]["id"]
    r = client.patch(f"/products/{p2['id']}", json={"variations": [{"id": vid, "name": "Blue", "price": 11}]},
                     headers=f["h"])
    assert r.status_code == 200, r.text
    assert _get(f, p2["id"])["variations"][0]["reorder_level"] == 8


def test_negative_level_refused():
    f = _firm()
    r = client.post("/products", json={"name": "Bad", "has_variants": True,
                                       "variations": [{"name": "X", "minimum_stock_level": -1}]}, headers=f["h"])
    assert r.status_code == 422


def test_other_firm_is_separate():
    a, b = _firm(), _firm()
    p = _create(a, [{"name": "S", "price": 1, "reorder_quantity": 12}])
    assert client.get(f"/products/{p['id']}", headers=b["h"]).status_code == 404
    q = _create(b, [{"name": "S", "price": 1, "reorder_quantity": 99}])
    assert _get(a, p["id"])["variations"][0]["reorder_quantity"] == 12
    assert _get(b, q["id"])["variations"][0]["reorder_quantity"] == 99


def test_columns_missing_old_flow_still_works():
    """Production before the pending SQL runs: the columns do not exist."""
    with engine.begin() as conn:
        for col in LEVELS:
            conn.execute(text(f"ALTER TABLE product_variants DROP COLUMN IF EXISTS {col}"))
    variant_levels.reset_cache()
    try:
        auto_add_missing_columns()                       # the startup auto-add must NOT add them
        with engine.connect() as conn:
            cols = {r[0] for r in conn.execute(text(
                "SELECT column_name FROM information_schema.columns WHERE table_name = 'product_variants'"))}
        assert not (set(LEVELS) & cols)
        f = _firm()
        p = _create(f, [{"name": "M", "price": 5, "inventory": 2, "minimum_stock_level": 1, "reorder_level": 3}])
        got = _get(f, p["id"])
        v = got["variations"][0]
        assert _levels(v) == (None, None, None, None) and v["inventory"] == 2
        r = client.patch(f"/products/{p['id']}", json={"variations": [
            {"id": v["id"], "name": "M", "price": 6, "reorder_level": 4}]}, headers=f["h"])
        assert r.status_code == 200, r.text
        assert client.get("/products", headers=f["h"]).status_code == 200
    finally:
        with engine.begin() as conn:                     # what the pending SQL does
            for col in LEVELS:
                conn.execute(text(f"ALTER TABLE product_variants ADD COLUMN IF NOT EXISTS {col} INTEGER"))
        variant_levels.reset_cache()
    assert variant_levels.available()
