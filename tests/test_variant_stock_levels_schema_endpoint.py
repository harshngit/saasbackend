"""POST /superadmin/schema/variant-stock-levels: the one-off, Super Admin-only DDL that adds the
four per-variant stock-level columns, and the variant flows once it has run (no restart).

Starts with the columns absent (as in production), so every step is the real path."""
import os
import sys
import time
import uuid

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from fastapi.testclient import TestClient  # noqa: E402
from sqlalchemy import create_engine, event, text  # noqa: E402
from sqlalchemy.orm import sessionmaker  # noqa: E402
from sqlalchemy.pool import NullPool  # noqa: E402

from app.core.database import Base, SessionLocal, auto_add_missing_columns, engine, get_db  # noqa: E402
from app.core.security import create_access_token, hash_password  # noqa: E402
from app.main import app  # noqa: E402
from app.models import ActivityLog, Organization, OrganizationStatus, Plan, SystemRole, User, UserRole  # noqa: E402
from app.seed import seed_plans  # noqa: E402
from app.services import org_service, role_service, variant_levels  # noqa: E402

Base.metadata.create_all(bind=engine)
auto_add_missing_columns()
with SessionLocal() as _db:
    seed_plans(_db)

client = TestClient(app)
URL = "/superadmin/schema/variant-stock-levels"
LEVELS = variant_levels.LEVEL_FIELDS
NON_OWNER = "variant_ddl_non_owner"


def _drop_columns() -> None:
    with engine.begin() as conn:
        for col in LEVELS:
            conn.execute(text(f"ALTER TABLE product_variants DROP COLUMN IF EXISTS {col}"))
    variant_levels.reset_cache()


def _present() -> set:
    with engine.connect() as conn:
        return {r[0] for r in conn.execute(text(
            "SELECT column_name FROM information_schema.columns WHERE table_name = 'product_variants'"))} & set(LEVELS)


def _super_admin() -> dict:
    with SessionLocal() as db:
        u = User(email=f"sa_{uuid.uuid4().hex[:10]}@example.com", name="Super Admin",
                 password_hash=hash_password("Password@123"), organization_id=None,
                 system_role=SystemRole.SUPER_ADMIN.value, role=UserRole.SUPER_ADMIN, is_active=True)
        db.add(u)
        db.commit()
        return {"Authorization": f"Bearer {create_access_token(u.id, 'super_admin', None)}"}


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


def _audits(action: str) -> int:
    with SessionLocal() as db:
        return db.query(ActivityLog).filter(ActivityLog.entity_type == "schema", ActivityLog.action == action).count()


def _create(f: dict, variations: list) -> dict:
    r = client.post("/products", json={"name": f"Shirt {uuid.uuid4().hex[:5]}", "has_variants": True,
                                       "variations": variations}, headers=f["h"])
    assert r.status_code == 201, r.text
    return r.json()


def _get_variants(f: dict, pid: str) -> dict:
    r = client.get(f"/products/{pid}", headers=f["h"])
    assert r.status_code == 200, r.text
    return {v["name"]: v for v in r.json()["variations"]}


def _levels(v: dict) -> tuple:
    return tuple(v[k] for k in LEVELS)


_drop_columns()
SA = _super_admin()


def test_1_non_admin_is_refused():
    f = _firm()
    for params in ({}, {"dry_run": "false", "confirm": "APPLY"}):
        assert client.post(URL, params=params, headers=f["h"]).status_code == 403
    assert client.post(URL).status_code in (401, 403)
    assert _present() == set()


def test_2_dry_run_changes_nothing():
    before = _audits("dry_run")
    r = client.post(URL, headers=SA)                     # dry_run defaults to true
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["dry_run"] is True and body["applied"] is False
    assert body["columns"] == {c: False for c in LEVELS} and body["all_columns_present"] is False
    assert body["current_user"] and body["table_owner"] and isinstance(body["row_count"], int)
    assert body["is_owner"] in (True, False) and body["can_alter"] is True
    assert not any(k in str(body).lower() for k in ("password", "postgresql://", "host="))
    assert _present() == set() and not variant_levels.available()
    assert _audits("dry_run") == before + 1


def test_3_apply_needs_confirm():
    for params in ({"dry_run": "false"}, {"dry_run": "false", "confirm": "apply"}, {"dry_run": "false", "confirm": "yes"}):
        r = client.post(URL, params=params, headers=SA)
        assert r.status_code == 400, r.text
    assert client.post(URL, params={"confirm": "APPLY"}, headers=SA).json()["applied"] is False   # still a dry run
    assert _present() == set()
    assert _audits("apply_refused") >= 3


def test_4_non_owner_gets_409_and_nothing_changes():
    with engine.begin() as conn:
        exists = conn.execute(text("SELECT 1 FROM pg_roles WHERE rolname = :r"), {"r": NON_OWNER}).first()
        if not exists:
            conn.execute(text(f"CREATE ROLE {NON_OWNER} NOLOGIN"))
        conn.execute(text(f"GRANT USAGE ON SCHEMA public TO {NON_OWNER}"))
        conn.execute(text(f"GRANT SELECT, INSERT, UPDATE ON ALL TABLES IN SCHEMA public TO {NON_OWNER}"))
    other = create_engine(engine.url.render_as_string(hide_password=False), poolclass=NullPool)

    @event.listens_for(other, "connect")
    def _as_non_owner(dbapi_conn, _record):  # noqa: ANN001
        cur = dbapi_conn.cursor()
        cur.execute(f"SET ROLE {NON_OWNER}")
        cur.close()

    Session = sessionmaker(bind=other)

    def _db():
        db = Session()
        try:
            yield db
        finally:
            db.close()

    app.dependency_overrides[get_db] = _db
    try:
        dry = client.post(URL, headers=SA).json()
        assert dry["current_user"] == NON_OWNER and dry["is_owner"] is False and dry["can_alter"] is False
        r = client.post(URL, params={"dry_run": "false", "confirm": "APPLY"}, headers=SA)
        assert r.status_code == 409, r.text
        assert "does not own product_variants" in r.json()["detail"] and "Nothing was changed" in r.json()["detail"]
    finally:
        app.dependency_overrides.pop(get_db, None)
        other.dispose()
    assert _present() == set()


def test_5_lock_timeout_rolls_back():
    hold = engine.connect()
    tx = hold.begin()
    hold.execute(text("LOCK TABLE product_variants IN ACCESS SHARE MODE"))   # blocks ALTER TABLE
    try:
        started = time.monotonic()
        r = client.post(URL, params={"dry_run": "false", "confirm": "APPLY"}, headers=SA)
        assert r.status_code == 503, r.text
        assert "lock timeout" in r.json()["detail"] and time.monotonic() - started < 30
    finally:
        tx.rollback()
        hold.close()
    assert _present() == set()
    assert _audits("apply_failed") >= 1


def test_6_apply_creates_the_four_columns_then_is_a_no_op():
    # A product saved before the columns exist: levels are ignored, nothing breaks.
    f = _firm()
    old = _create(f, [{"name": "Old", "price": 5, "inventory": 2, "reorder_level": 3}])
    assert _levels(_get_variants(f, old["id"])["Old"]) == (None, None, None, None)
    assert not variant_levels.available()

    r = client.post(URL, params={"dry_run": "false", "confirm": "APPLY"}, headers=SA)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["applied"] is True and body["created"] == list(LEVELS) and body["already_present"] == []
    assert body["all_columns_present"] is True and _present() == set(LEVELS)
    with engine.connect() as conn:
        cols = conn.execute(text(
            "SELECT column_name, data_type, is_nullable, column_default FROM information_schema.columns "
            "WHERE table_name = 'product_variants' AND column_name = ANY(:c)"), {"c": list(LEVELS)}).all()
        assert {(c[1], c[2], c[3]) for c in cols} == {("integer", "YES", None)}
        idx = conn.execute(text("SELECT indexdef FROM pg_indexes WHERE tablename = 'product_variants'")).scalars().all()
        assert not any(c in i for i in idx for c in LEVELS)                     # no index added
    assert variant_levels.available()                                          # no restart needed
    assert _levels(_get_variants(f, old["id"])["Old"]) == (None, None, None, None)   # no backfill

    again = client.post(URL, params={"dry_run": "false", "confirm": "APPLY"}, headers=SA)
    assert again.status_code == 200 and again.json()["created"] == [] and again.json()["already_present"] == list(LEVELS)
    assert _audits("apply") >= 2


def test_7_variant_levels_after_apply():
    assert _present() == set(LEVELS)
    a, b = _firm(), _firm()
    p = _create(a, [
        {"name": "Small", "price": 100, "inventory": 5, "minimum_stock_level": 2, "maximum_stock_level": 50,
         "reorder_level": 4, "reorder_quantity": 20},
        {"name": "Large", "price": 120, "inventory": 7, "minimum_stock_level": 3, "maximum_stock_level": 60,
         "reorder_level": 6, "reorder_quantity": 30},
    ])
    assert {_levels(v) for v in p["variations"]} == {(2, 50, 4, 20), (3, 60, 6, 30)}      # create response
    got = _get_variants(a, p["id"])
    assert _levels(got["Small"]) == (2, 50, 4, 20) and _levels(got["Large"]) == (3, 60, 6, 30)
    assert got["Small"]["inventory"] == 5 and got["Small"]["pricing"]["selling_price"] == 100

    # PATCH changes one variant's levels
    r = client.patch(f"/products/{p['id']}", json={"variations": [
        {"id": got["Small"]["id"], "name": "Small", "minimum_stock_level": 1, "reorder_level": 9}]}, headers=a["h"])
    assert r.status_code == 200, r.text
    got = _get_variants(a, p["id"])
    assert _levels(got["Small"]) == (1, 50, 9, 20) and _levels(got["Large"]) == (3, 60, 6, 30)

    # PATCH without the fields keeps the stored values
    r = client.patch(f"/products/{p['id']}", json={"variations": [
        {"id": got["Large"]["id"], "name": "Large", "price": 125}]}, headers=a["h"])
    assert r.status_code == 200, r.text
    got = _get_variants(a, p["id"])
    assert _levels(got["Large"]) == (3, 60, 6, 30) and got["Large"]["pricing"]["selling_price"] == 125

    # Old payload (no level fields): unchanged behaviour, nulls
    q = _create(a, [{"name": "Red", "price": 10, "inventory": 3}])
    v = _get_variants(a, q["id"])["Red"]
    assert _levels(v) == (None, None, None, None) and v["inventory"] == 3

    # Another firm: separate data, and cannot read firm A's product
    assert client.get(f"/products/{p['id']}", headers=b["h"]).status_code == 404
    other = _create(b, [{"name": "Small", "price": 1, "reorder_quantity": 99}])
    assert _get_variants(b, other["id"])["Small"]["reorder_quantity"] == 99
    assert _get_variants(a, p["id"])["Small"]["reorder_quantity"] == 20
