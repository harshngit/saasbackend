"""Product SKU uniqueness per firm, ignoring case and ALL whitespace (inside too).
The stored SKU stays as sent. Blank SKUs never clash; other firms may reuse a SKU.
Variant SKU rules are unchanged. A unique-index violation (race) is the same 409."""
import os
import sys
import uuid

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from fastapi.testclient import TestClient  # noqa: E402
from sqlalchemy import text  # noqa: E402
from sqlalchemy.exc import IntegrityError  # noqa: E402
from sqlalchemy.orm import Session as OrmSession  # noqa: E402

from app.core.database import Base, SessionLocal, auto_add_missing_columns, engine  # noqa: E402
from app.core.security import create_access_token, hash_password  # noqa: E402
from app.main import app  # noqa: E402
from app.models import Organization, OrganizationStatus, Plan, Product, User, UserRole  # noqa: E402
from app.routers import products as products_router  # noqa: E402
from app.seed import seed_plans  # noqa: E402
from app.services import org_service, role_service  # noqa: E402

Base.metadata.create_all(bind=engine)
auto_add_missing_columns()
with SessionLocal() as _db:
    seed_plans(_db)

client = TestClient(app)
DUP = "A product with this SKU already exists"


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
        return {"org_id": org.id, "h": {"Authorization": f"Bearer {create_access_token(u.id, 'admin', org.id)}"}}


def _create(f: dict, sku: str | None, **extra):  # noqa: ANN202
    body = {"name": f"P {uuid.uuid4().hex[:6]}", "pricing": {"selling_price": 10}, **extra}
    if sku is not None:
        body["sku"] = sku
    return client.post("/products", json=body, headers=f["h"])


def _stored_sku(pid: str) -> str | None:
    with SessionLocal() as db:
        return db.get(Product, pid).sku


def test_inside_space_is_a_duplicate():
    f = _firm()
    first = _create(f, "AB12")
    assert first.status_code == 201, first.text
    for sku in ("AB 12", "A B 1 2", "ab\t12"):
        r = _create(f, sku)
        assert r.status_code == 409 and r.json()["detail"] == DUP, (sku, r.text)


def test_case_and_outer_spaces_are_duplicates_and_sku_is_stored_as_sent():
    f = _firm()
    r = _create(f, "Rice 5kg")
    assert r.status_code == 201, r.text
    assert _stored_sku(r.json()["id"]) == "Rice 5kg"                    # kept as sent
    for sku in ("rice 5KG", "  RICE 5kg  ", "rice5kg"):
        assert _create(f, sku).status_code == 409, sku


def test_blank_skus_never_clash():
    f = _firm()
    for sku in (None, "", "   ", None):
        assert _create(f, sku).status_code == 201, repr(sku)


def test_other_firm_may_use_the_same_sku():
    a, b = _firm(), _firm()
    assert _create(a, "SHARED 1").status_code == 201
    assert _create(b, "shared1").status_code == 201


def test_patch_keeps_own_sku_and_refuses_anothers():
    f = _firm()
    mine = _create(f, "OWN 7").json()["id"]
    other = _create(f, "OTHER7").json()["id"]
    r = client.patch(f"/products/{mine}", json={"sku": "own7"}, headers=f["h"])   # its own SKU, respaced
    assert r.status_code == 200, r.text
    assert _stored_sku(mine) == "own7"
    r = client.patch(f"/products/{mine}", json={"sku": "other 7"}, headers=f["h"])
    assert r.status_code == 409 and r.json()["detail"] == DUP
    r = client.patch(f"/products/{other}", json={"name": "Renamed"}, headers=f["h"])    # SKU not sent
    assert r.status_code == 200, r.text


def test_integrity_error_from_the_index_is_the_same_409(monkeypatch):
    f = _firm()
    real_commit = OrmSession.commit
    calls = {"n": 0}

    def commit_once_failing(self):  # noqa: ANN001, ANN202
        calls["n"] += 1
        if calls["n"] == 1:
            raise IntegrityError("INSERT INTO products ...", {}, Exception(
                'duplicate key value violates unique constraint "ux_products_org_sku_norm"'))
        return real_commit(self)

    monkeypatch.setattr(OrmSession, "commit", commit_once_failing)
    r = _create(f, "RACE 1")
    assert r.status_code == 409 and r.json()["detail"] == DUP, r.text


def test_other_integrity_errors_are_not_turned_into_409(monkeypatch):
    f = _firm()

    def failing(self):  # noqa: ANN001, ANN202
        raise IntegrityError("INSERT ...", {}, Exception('violates foreign key constraint "fk_something"'))

    monkeypatch.setattr(OrmSession, "commit", failing)
    c = TestClient(app, raise_server_exceptions=False)
    r = c.post("/products", json={"name": "X", "sku": "FK 1", "pricing": {"selling_price": 1}}, headers=f["h"])
    assert r.status_code == 500


def test_real_unique_index_race_is_409(monkeypatch):
    """With the pending index built, a request that slipped past the app checks (as in a race)
    is stopped by the database and answered with the same 409."""
    f = _firm()
    with engine.begin() as conn:
        conn.execute(text(
            "CREATE UNIQUE INDEX IF NOT EXISTS ux_products_org_sku_norm ON products "
            "(organization_id, (lower(regexp_replace(sku, '\\s', '', 'g')))) WHERE sku IS NOT NULL AND btrim(sku) <> ''"))
    try:
        assert _create(f, "IDX 9").status_code == 201
        monkeypatch.setattr(products_router, "_check_sku_unique", lambda *a, **k: None)
        monkeypatch.setattr(products_router, "_check_catalog_identity", lambda *a, **k: None)
        r = _create(f, "idx9")
        assert r.status_code == 409 and r.json()["detail"] == DUP, r.text
    finally:
        with engine.begin() as conn:
            conn.execute(text("DROP INDEX IF EXISTS ux_products_org_sku_norm"))


def test_variant_sku_behaviour_unchanged():
    """Variant SKUs keep their old rule (trimmed, case-insensitive): an inside space still
    makes a different variant SKU, so these are accepted exactly as before."""
    f = _firm()
    a = _create(f, None, has_variants=True, variations=[{"name": "Small", "sku": "VAR 1", "price": 5}])
    assert a.status_code == 201, a.text
    b = _create(f, None, has_variants=True, variations=[{"name": "Small", "sku": "var1", "price": 5}])
    assert b.status_code == 201, b.text
    c = _create(f, None, has_variants=True, variations=[{"name": "Small", "sku": " VAR 1 ", "price": 5}])
    assert c.status_code == 409, c.text                                   # same as before: trimmed match
