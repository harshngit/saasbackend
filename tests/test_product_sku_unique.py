"""SKU is unique per organization on POST /products and PATCH /products/{id}: 409
{"detail": "A product with this SKU already exists"}; trimmed + case-insensitive; blank SKU
not checked; a product keeps its own SKU; another firm may reuse it. QA-TEST data, two firms."""

import os
import sys
import uuid

import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from fastapi.testclient import TestClient  # noqa: E402

from app.core.database import Base, SessionLocal, engine  # noqa: E402
from app.core.security import create_access_token, hash_password  # noqa: E402
from app.main import app  # noqa: E402
from app.models import Organization, Product, User  # noqa: E402
from app.models.enums import UserRole  # noqa: E402
from app.services import entitlement_service, role_service  # noqa: E402

c = TestClient(app)
DUP = {"detail": "A product with this SKU already exists"}


@pytest.fixture(scope="module", autouse=True)
def _schema():
    Base.metadata.create_all(engine)


@pytest.fixture(autouse=True)
def _no_plan_gates(monkeypatch):
    monkeypatch.setattr(entitlement_service, "check_entitlement", lambda *a, **k: None)
    monkeypatch.setattr(entitlement_service, "check_limit", lambda *a, **k: None)
    monkeypatch.setattr(entitlement_service, "has_entitlement", lambda *a, **k: True)


def _firm():
    with SessionLocal() as db:
        org = Organization(name=f"QA-TEST SKU {uuid.uuid4().hex[:5]}",
                           company_code=f"CMP-{uuid.uuid4().int % 90000 + 10000}", currency="INR")
        db.add(org)
        db.flush()
        role_service.seed_default_roles(db, org.id)
        u = User(email=f"qa.sku.{uuid.uuid4().hex[:8]}@example.com", name="QA-TEST Admin", organization_id=org.id,
                 system_role="admin", role=UserRole.ADMIN, password_hash=hash_password("Password123!"), is_active=True)
        db.add(u)
        db.commit()
        return {"org": org.id, "h": {"Authorization": f"Bearer {create_access_token(u.id, 'admin', org.id)}"}}


def _create(f, sku, name="QA-TEST Item"):
    body = {"name": f"{name} {uuid.uuid4().hex[:4]}", "price": 100.0}
    if sku is not ...:
        body["sku"] = sku
    return c.post("/products", headers=f["h"], json=body)


def test_create_rejects_duplicate_sku_trimmed_and_case_insensitive():
    f, other = _firm(), _firm()
    sku = f"QA-SKU-{uuid.uuid4().hex[:6].upper()}"
    first = _create(f, sku)
    assert first.status_code == 201, first.text
    for variant in (sku, sku.lower(), f"  {sku}  ", f"\t{sku.title()} "):
        r = _create(f, variant)
        assert r.status_code == 409 and r.json() == DUP, (variant, r.text)
    with SessionLocal() as db:
        assert db.query(Product).filter(Product.organization_id == f["org"]).count() == 1
    # Another firm may use the same SKU.
    assert _create(other, sku).status_code == 201
    # Blank / missing SKUs are never "duplicates".
    for blank in (None, "", "   ", ...):
        assert _create(f, blank).status_code == 201, repr(blank)
    assert _create(f, "   ").status_code == 201


def test_update_rejects_another_products_sku_but_keeps_its_own():
    f = _firm()
    a_sku, b_sku = f"QA-A-{uuid.uuid4().hex[:6]}", f"QA-B-{uuid.uuid4().hex[:6]}"
    a = _create(f, a_sku).json()["id"]
    b = _create(f, b_sku).json()["id"]
    for variant in (a_sku, a_sku.upper(), f" {a_sku} "):
        r = c.patch(f"/products/{b}", headers=f["h"], json={"sku": variant})
        assert r.status_code == 409 and r.json() == DUP, (variant, r.text)
    with SessionLocal() as db:
        assert db.get(Product, b).sku == b_sku                      # unchanged
    # Own SKU (same, re-cased, re-spaced) and other fields: fine.
    assert c.patch(f"/products/{a}", headers=f["h"], json={"sku": a_sku}).status_code == 200
    assert c.patch(f"/products/{a}", headers=f["h"], json={"sku": f" {a_sku.upper()} "}).status_code == 200
    assert c.patch(f"/products/{a}", headers=f["h"], json={"name": "QA-TEST renamed"}).status_code == 200
    # Clearing or changing to a free SKU is fine; then the old SKU is free for others.
    assert c.patch(f"/products/{b}", headers=f["h"], json={"sku": ""}).status_code == 200
    assert c.patch(f"/products/{a}", headers=f["h"], json={"sku": f"QA-NEW-{uuid.uuid4().hex[:6]}"}).status_code == 200
    assert c.patch(f"/products/{b}", headers=f["h"], json={"sku": a_sku}).status_code == 200
