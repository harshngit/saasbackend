"""Launch hardening: inventory / product integrity and the parked Users / Roles / Plan bugs.

A. Transfer dispatch / receive are atomic (row lock): two concurrent requests move stock
   once. Warehouse name / code unique per firm (trim, case-insensitive). SKU unique
   across products AND variants; variant names unique per product. Product payloads
   cannot create stock. Adjustments are bounded non-zero whole numbers. The legacy
   /inventory endpoints write warehouse-aware ledger rows.
B. Price / discount bounds, blank names refused, blank SKU -> null, upload content
   must match its declared type.
C. Role names unique ignoring case / spaces; staff mobile validated + canonical;
   inactive staff can be created at a full seat limit; blank names refused.
D. A non-trial firm reports trial_days_left 0.
F. Sales return approve, vehicle end-of-day and GRN confirm lock their row.
"""
import os
import sys
import threading
import uuid

import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from fastapi.testclient import TestClient  # noqa: E402

from app.core.database import Base, SessionLocal, auto_add_missing_columns, engine  # noqa: E402
from app.core.security import create_access_token, hash_password  # noqa: E402
from app.main import app  # noqa: E402
from app.models import (  # noqa: E402
    Organization, OrganizationStatus, Plan, Product, Role, StockMovement, User, UserRole, Warehouse,
    WarehouseStock,
)
from app.seed import seed_plans  # noqa: E402
from app.services import org_service, role_service  # noqa: E402

Base.metadata.create_all(bind=engine)
auto_add_missing_columns()
with SessionLocal() as _db:
    seed_plans(_db)

client = TestClient(app)
PASSWORD = "Password@123"
IS_SQLITE = engine.dialect.name == "sqlite"
PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64


# ------------------------------------------------------------------ helpers


def _org(plan_name: str = "Enterprise", status: OrganizationStatus = OrganizationStatus.ACTIVE,
         max_users: int | None = None) -> Organization:
    with SessionLocal() as db:
        org = Organization(name=f"Org {uuid.uuid4().hex[:8]}", email=f"o_{uuid.uuid4().hex[:8]}@example.com")
        org_service.start_trial(db, org)
        plan = db.query(Plan).filter(Plan.name == plan_name).first()
        if max_users is not None:
            plan = Plan(name=f"Seats {uuid.uuid4().hex[:6]}", price_monthly=1, price_yearly=10, max_users=max_users,
                        is_active=True, features=[],
                        entitlements={**(plan.entitlements or {}), "employee.staff": True})
            db.add(plan)
            db.flush()
        org.plan_id = plan.id
        org.status = status
        db.add(org)
        db.flush()
        role_service.seed_default_roles(db, org.id)
        db.commit()
        db.refresh(org)
        return org


def _admin(org: Organization) -> User:
    with SessionLocal() as db:
        u = User(organization_id=org.id, name="Admin", email=f"adm_{uuid.uuid4().hex[:10]}@example.com",
                 password_hash=hash_password(PASSWORD), role=UserRole.ADMIN, system_role="admin",
                 is_active=True, status="active")
        db.add(u)
        db.commit()
        db.refresh(u)
        return u


def _h(user: User) -> dict:
    return {"Authorization": f"Bearer {create_access_token(user.id, user.system_role, user.organization_id)}"}


@pytest.fixture
def firm():
    org = _org()
    return org, _h(_admin(org))


def _warehouse(h: dict, name: str | None = None, code: str | None = None) -> dict:
    body = {"name": name or f"WH {uuid.uuid4().hex[:6]}"}
    if code is not None:
        body["code"] = code
    r = client.post("/warehouses", json=body, headers=h)
    assert r.status_code == 201, r.text
    return r.json()


def _product(h: dict, **extra) -> dict:
    body = {"name": f"P {uuid.uuid4().hex[:6]}", "pricing": {"selling_price": 10, "purchase_price": 5}}
    body.update(extra)
    r = client.post("/products", json=body, headers=h)
    assert r.status_code == 201, r.text
    return r.json()


def _adjust(h: dict, wh_id: str, product_id: str, qty, **extra):
    return client.post(f"/warehouses/{wh_id}/stock/adjust",
                       json={"product_id": product_id, "quantity": qty, **extra}, headers=h)


def _on_hand(wh_id: str, product_id: str) -> float:
    with SessionLocal() as db:
        row = db.query(WarehouseStock).filter(WarehouseStock.warehouse_id == wh_id,
                                              WarehouseStock.product_id == product_id).first()
        return row.on_hand_quantity if row else 0


def _race(n: int, fn) -> list[int]:
    barrier = threading.Barrier(n)
    codes: list[int] = []

    def go(i):
        barrier.wait()
        codes.append(fn(i).status_code)

    threads = [threading.Thread(target=go, args=(i,)) for i in range(n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    return codes


def _transfer_setup(h: dict, qty_a: int = 10, move: int = 1):
    a, b, p = _warehouse(h), _warehouse(h), _product(h)
    assert _adjust(h, a["id"], p["id"], qty_a).status_code == 200
    assert _adjust(h, b["id"], p["id"], 8).status_code == 200
    t = client.post("/transfers", json={"source_warehouse_id": a["id"], "destination_warehouse_id": b["id"],
                                        "items": [{"product_id": p["id"], "quantity": move}]}, headers=h)
    assert t.status_code == 201, t.text
    return a, b, p, t.json()


def _movements(note: str) -> int:
    with SessionLocal() as db:
        return db.query(StockMovement).filter(StockMovement.note == note).count()


# ------------------------------------------------------------------ A1 transfer race


@pytest.mark.skipif(IS_SQLITE, reason="row locks need PostgreSQL")
def test_concurrent_dispatch_moves_stock_once(firm):
    _, h = firm
    a, b, p, t = _transfer_setup(h)
    codes = _race(4, lambda i: client.post(f"/transfers/{t['id']}/dispatch", headers=h))
    assert sorted(codes) == [200, 400, 400, 400], codes
    assert _on_hand(a["id"], p["id"]) == 9
    assert _movements(f"Transfer Dispatch {t['transfer_number']}") == 1


@pytest.mark.skipif(IS_SQLITE, reason="row locks need PostgreSQL")
def test_concurrent_receive_moves_stock_once(firm):
    _, h = firm
    a, b, p, t = _transfer_setup(h)
    assert client.post(f"/transfers/{t['id']}/dispatch", headers=h).status_code == 200
    codes = _race(4, lambda i: client.post(f"/transfers/{t['id']}/receive", headers=h))
    assert sorted(codes) == [200, 400, 400, 400], codes
    assert _on_hand(a["id"], p["id"]) == 9 and _on_hand(b["id"], p["id"]) == 9
    assert _movements(f"Transfer Receipt {t['transfer_number']}") == 1


@pytest.mark.skipif(IS_SQLITE, reason="row locks need PostgreSQL")
def test_dispatch_racing_cancel_only_one_wins(firm):
    _, h = firm
    a, _, p, t = _transfer_setup(h)
    codes = _race(2, lambda i: client.post(f"/transfers/{t['id']}/{'dispatch' if i == 0 else 'cancel'}", headers=h))
    assert sorted(codes) == [200, 400], codes
    status = client.get(f"/transfers/{t['id']}", headers=h).json()["status"]
    assert (status == "in_transit") == (_on_hand(a["id"], p["id"]) == 9)


def test_sequential_repeat_dispatch_and_receive_refused(firm):
    _, h = firm
    a, b, p, t = _transfer_setup(h)
    assert client.post(f"/transfers/{t['id']}/dispatch", headers=h).status_code == 200
    assert client.post(f"/transfers/{t['id']}/dispatch", headers=h).status_code == 400
    assert client.post(f"/transfers/{t['id']}/receive", headers=h).status_code == 200
    assert client.post(f"/transfers/{t['id']}/receive", headers=h).status_code == 400
    assert _on_hand(a["id"], p["id"]) == 9 and _on_hand(b["id"], p["id"]) == 9


def test_transfer_quantity_validation(firm):
    _, h = firm
    a, b, p = _warehouse(h), _warehouse(h), _product(h)
    for bad in (0, -1, 1.5, 10**12):
        r = client.post("/transfers", json={"source_warehouse_id": a["id"], "destination_warehouse_id": b["id"],
                                            "items": [{"product_id": p["id"], "quantity": bad}]}, headers=h)
        assert r.status_code == 422, (bad, r.text)
    r = client.post("/transfers", json={"source_warehouse_id": a["id"], "destination_warehouse_id": a["id"],
                                        "items": [{"product_id": p["id"], "quantity": 1}]}, headers=h)
    assert r.status_code == 400


def test_draft_over_stock_allowed_but_dispatch_refused_and_nothing_moves(firm):
    _, h = firm
    a, b, p, t = _transfer_setup(h, qty_a=3, move=5)
    r = client.post(f"/transfers/{t['id']}/dispatch", headers=h)
    assert r.status_code == 400 and "Insufficient" in r.text
    assert _on_hand(a["id"], p["id"]) == 3


# ------------------------------------------------------------------ A2 warehouses


@pytest.mark.parametrize("dup", ["Main Store", "main store", "  MAIN   store  "])
def test_warehouse_duplicate_name_refused(firm, dup):
    _, h = firm
    _warehouse(h, name="Main Store")
    r = client.post("/warehouses", json={"name": dup}, headers=h)
    assert r.status_code == 409 and "name" in r.json()["detail"], r.text


@pytest.mark.parametrize("dup", ["WH-X1", "wh-x1", "  wh-X1 "])
def test_warehouse_duplicate_code_refused(firm, dup):
    _, h = firm
    _warehouse(h, code="WH-X1")
    r = client.post("/warehouses", json={"name": f"Other {uuid.uuid4().hex[:4]}", "code": dup}, headers=h)
    assert r.status_code == 409 and "code" in r.json()["detail"], r.text


def test_warehouse_blank_name_refused_and_trimmed(firm):
    _, h = firm
    assert client.post("/warehouses", json={"name": "    "}, headers=h).status_code == 422
    w = _warehouse(h, name="  North   Depot ", code="  ND-1 ")
    assert w["name"] == "North Depot" and w["code"] == "ND-1"


def test_warehouse_rename_to_lookalike_refused(firm):
    _, h = firm
    _warehouse(h, name="Alpha", code="AL-1")
    other = _warehouse(h, name="Beta", code="BE-1")
    assert client.patch(f"/warehouses/{other['id']}", json={"name": " ALPHA "}, headers=h).status_code == 409
    assert client.patch(f"/warehouses/{other['id']}", json={"code": "al-1"}, headers=h).status_code == 409
    assert client.patch(f"/warehouses/{other['id']}", json={"code": "  "}, headers=h).status_code == 422
    assert client.patch(f"/warehouses/{other['id']}", json={"name": "beta"}, headers=h).status_code == 200


def test_warehouse_same_name_other_firm_allowed(firm):
    _, h = firm
    _warehouse(h, name="Shared Name", code="SH-1")
    other_h = _h(_admin(_org()))
    _warehouse(other_h, name="Shared Name", code="SH-1")


@pytest.mark.skipif(IS_SQLITE, reason="row locks need PostgreSQL")
def test_concurrent_lookalike_warehouses_only_one_created(firm):
    org, h = firm
    codes = _race(3, lambda i: client.post("/warehouses", json={"name": ["Race", "race", " RACE "][i]}, headers=h))
    assert sorted(codes) == [201, 409, 409], codes


# ------------------------------------------------------------------ A3 SKU / variants


def test_variant_sku_equal_to_base_sku_refused(firm):
    _, h = firm
    r = client.post("/products", json={"name": "Shirt", "sku": "SH-100",
                                       "variations": [{"name": "Red", "sku": " sh-100 "}]}, headers=h)
    assert r.status_code == 409, r.text


def test_variant_variant_duplicate_sku_refused(firm):
    _, h = firm
    r = client.post("/products", json={"name": "Shirt", "variations": [
        {"name": "Red", "sku": "V-1"}, {"name": "Blue", "sku": "v-1 "}]}, headers=h)
    assert r.status_code == 409, r.text


def test_variant_sku_matching_other_product_or_its_variant_refused(firm):
    _, h = firm
    _product(h, sku="BASE-9", variations=[{"name": "Only", "sku": "VAR-9"}])
    for sku in ("base-9", " VAR-9"):
        r = client.post("/products", json={"name": f"New {sku}", "variations": [{"name": "X", "sku": sku}]}, headers=h)
        assert r.status_code == 409, (sku, r.text)
    # Base SKU equal to another product's VARIANT sku is refused too.
    assert client.post("/products", json={"name": "Clash", "sku": "var-9"}, headers=h).status_code == 409


def test_variant_sku_duplicate_on_edit_refused(firm):
    _, h = firm
    _product(h, sku="EDIT-1")
    p = _product(h, variations=[{"name": "A", "sku": "OK-1"}])
    vid = p["variations"][0]["id"]
    r = client.patch(f"/products/{p['id']}", json={"variations": [{"id": vid, "name": "A", "sku": "edit-1"}]}, headers=h)
    assert r.status_code == 409, r.text
    r = client.patch(f"/products/{p['id']}", json={"variations": [{"name": "B", "sku": "ok-1"}]}, headers=h)
    assert r.status_code == 409, r.text
    # Re-sending the variant unchanged is fine.
    r = client.patch(f"/products/{p['id']}", json={"variations": [{"id": vid, "name": "A", "sku": "OK-1"}]}, headers=h)
    assert r.status_code == 200, r.text


def test_duplicate_variant_names_refused(firm):
    _, h = firm
    r = client.post("/products", json={"name": "Cap", "variations": [{"name": "Large"}, {"name": "  large "}]},
                    headers=h)
    assert r.status_code == 409, r.text
    p = _product(h, variations=[{"name": "Small"}])
    r = client.patch(f"/products/{p['id']}", json={"variations": [{"name": "SMALL"}]}, headers=h)
    assert r.status_code == 409, r.text


def test_blank_sku_stored_as_null(firm):
    _, h = firm
    p = _product(h, sku="   ", variations=[{"name": "One", "sku": "  "}, {"name": "Two", "sku": ""}])
    assert p["sku"] is None and all(v["sku"] is None for v in p["variations"])


# ------------------------------------------------------------------ A4 mass assignment


def test_total_inventory_in_create_payload_creates_no_stock(firm):
    _, h = firm
    p = _product(h, total_inventory=50)
    assert p["total_inventory"] == 0
    with SessionLocal() as db:
        assert db.query(StockMovement).filter(StockMovement.product_id == p["id"]).count() == 0
        assert db.get(Product, p["id"]).total_inventory == 0


def test_total_inventory_in_update_refused(firm):
    _, h = firm
    p = _product(h)
    assert client.patch(f"/products/{p['id']}", json={"total_inventory": 50}, headers=h).status_code == 422


def test_opening_stock_is_a_real_movement(firm):
    _, h = firm
    p = _product(h, opening_stock=7)
    assert p["total_inventory"] == 7
    with SessionLocal() as db:
        moves = db.query(StockMovement).filter(StockMovement.product_id == p["id"]).all()
        assert [(m.movement_type, m.quantity) for m in moves] == [("opening", 7)]
        assert all(m.warehouse_id for m in moves)


def test_new_variant_inventory_is_an_opening_movement(firm):
    _, h = firm
    p = _product(h, variations=[{"name": "Red", "inventory": 4}])
    with SessionLocal() as db:
        moves = db.query(StockMovement).filter(StockMovement.product_id == p["id"]).all()
        assert [(m.movement_type, m.quantity) for m in moves] == [("opening", 4)]
        assert moves[0].warehouse_id and moves[0].variant_id == p["variations"][0]["id"]


# ------------------------------------------------------------------ A5 / B3 adjustments


@pytest.mark.parametrize("qty", [0, 14.5, 9999999999999, -9999999999999, "abc"])
def test_adjustment_invalid_quantity_422_and_no_movement(firm, qty):
    _, h = firm
    w, p = _warehouse(h), _product(h)
    r = _adjust(h, w["id"], p["id"], qty)
    assert r.status_code == 422, (qty, r.text)
    with SessionLocal() as db:
        assert db.query(StockMovement).filter(StockMovement.product_id == p["id"]).count() == 0


def test_adjustment_below_zero_refused(firm):
    _, h = firm
    w, p = _warehouse(h), _product(h)
    assert _adjust(h, w["id"], p["id"], 3).status_code == 200
    assert _adjust(h, w["id"], p["id"], -4).status_code == 400
    assert _on_hand(w["id"], p["id"]) == 3


@pytest.mark.skipif(IS_SQLITE, reason="row locks need PostgreSQL")
def test_concurrent_reductions_never_go_negative(firm):
    _, h = firm
    w, p = _warehouse(h), _product(h)
    assert _adjust(h, w["id"], p["id"], 5).status_code == 200
    codes = _race(3, lambda i: _adjust(h, w["id"], p["id"], -3))
    assert sorted(codes) == [200, 400, 400], codes
    assert _on_hand(w["id"], p["id"]) == 2


# ------------------------------------------------------------------ A6 legacy ledger


def test_legacy_inventory_endpoints_write_warehouse_aware_ledger(firm):
    org, h = firm
    p = _product(h)
    assert client.post("/inventory/adjustments", json={"product_id": p["id"], "movement_type": "adjustment",
                                                       "quantity": 6}, headers=h).status_code == 201
    assert client.patch(f"/inventory/{p['id']}", json={"quantity": 10}, headers=h).status_code == 200
    with SessionLocal() as db:
        moves = db.query(StockMovement).filter(StockMovement.product_id == p["id"]).all()
        assert sorted(m.quantity for m in moves) == [4, 6]
        assert all(m.warehouse_id for m in moves)
        default = db.query(Warehouse).filter(Warehouse.organization_id == org.id, Warehouse.is_default.is_(True)).one()
        assert _on_hand(default.id, p["id"]) == 10
        assert db.get(Product, p["id"]).total_inventory == 10
    assert client.post("/inventory/adjustments", json={"product_id": p["id"], "movement_type": "adjustment",
                                                       "quantity": -11}, headers=h).status_code == 400
    assert client.post("/inventory/adjustments", json={"product_id": p["id"], "movement_type": "adjustment",
                                                       "quantity": 10**13}, headers=h).status_code == 422


# ------------------------------------------------------------------ B1 / B2 product validation


@pytest.mark.parametrize("pricing", [{"selling_price": -1}, {"purchase_price": -5}, {"selling_price": 1e18},
                                     {"discount_percent": -1}, {"discount_percent": 101}, {"mrp": -1}])
def test_product_price_and_discount_bounds(firm, pricing):
    _, h = firm
    r = client.post("/products", json={"name": "Bad", "pricing": pricing}, headers=h)
    assert r.status_code == 422, (pricing, r.text)
    p = _product(h)
    assert client.patch(f"/products/{p['id']}", json={"pricing": pricing}, headers=h).status_code == 422


def test_variant_price_bounds(firm):
    _, h = firm
    for v in ({"name": "V", "price": -1}, {"name": "V", "pricing": {"discount_percent": 150}}):
        assert client.post("/products", json={"name": "Bad", "variations": [v]}, headers=h).status_code == 422


def test_blank_names_refused(firm):
    _, h = firm
    assert client.post("/products", json={"name": "   "}, headers=h).status_code == 422
    assert client.post("/products", json={"name": "Ok", "variations": [{"name": "  "}]}, headers=h).status_code == 422
    assert client.post("/brands", json={"name": "   "}, headers=h).status_code == 422
    p = _product(h, name="  Trimmed   Name ")
    assert p["name"] == "Trimmed Name"


def test_brand_duplicate_case_insensitive(firm):
    _, h = firm
    assert client.post("/brands", json={"name": "Acme"}, headers=h).status_code == 201
    assert client.post("/brands", json={"name": " ACME "}, headers=h).status_code == 409


# ------------------------------------------------------------------ B5 upload content


def test_text_renamed_jpg_refused_real_png_accepted(firm):
    _, h = firm
    r = client.post("/files/upload", files={"file": ("photo.jpg", b"just some text", "image/jpeg")}, headers=h)
    assert r.status_code == 400, r.text
    r = client.post("/files/upload", files={"file": ("photo.png", PNG, "image/png")}, headers=h)
    assert r.status_code == 201, r.text
    r = client.post("/files/upload", files={"file": ("doc.pdf", b"%PDF-1.4\n...", "application/pdf")}, headers=h)
    assert r.status_code == 201, r.text
    r = client.post("/files/upload", files={"file": ("pic.png", b"GIF89a....", "image/png")}, headers=h)
    assert r.status_code == 400, r.text


# ------------------------------------------------------------------ C1 roles


@pytest.mark.parametrize("dup", ["Sales Officer", "sales officer", " SALES   OFFICER "])
def test_role_name_duplicate_refused(firm, dup):
    _, h = firm
    r = client.post("/roles", json={"name": dup}, headers=h)
    assert r.status_code == 409, r.text


def test_role_rename_to_lookalike_refused(firm):
    _, h = firm
    r = client.post("/roles", json={"name": "Field  Lead "}, headers=h)
    assert r.status_code == 201 and r.json()["name"] == "Field Lead"
    role_id = r.json()["id"]
    assert client.patch(f"/roles/{role_id}", json={"name": "accountant"}, headers=h).status_code == 409
    assert client.patch(f"/roles/{role_id}", json={"name": "FIELD LEAD"}, headers=h).status_code == 200
    assert client.post("/roles", json={"name": "   "}, headers=h).status_code == 422


def test_role_same_name_other_firm_allowed(firm):
    _, h = firm
    assert client.post("/roles", json={"name": "Night Shift"}, headers=h).status_code == 201
    assert client.post("/roles", json={"name": "night shift"}, headers=_h(_admin(_org()))).status_code == 201


# ------------------------------------------------------------------ C2 / C4 staff mobile + names


def _staff(h: dict, **contact):
    body = {"contact_information": {"official_email": f"s_{uuid.uuid4().hex[:10]}@example.com", **contact},
            "login_security": {"password": PASSWORD}}
    return client.post("/users", json=body, headers=h)


def _new_mobile() -> str:
    return "9" + str(uuid.uuid4().int)[:9]


def test_staff_mobile_normalized(firm):
    _, h = firm
    m = _new_mobile()
    r = _staff(h, mobile_number=f"+91 {m[:5]}-{m[5:]}")
    assert r.status_code == 201, r.text
    with SessionLocal() as db:
        assert db.get(User, r.json()["id"]).phone == f"+91{m}"


@pytest.mark.parametrize("bad", ["12345", "abcdefghij", "1234567890", "98765abc10", "5876543210"])
def test_staff_mobile_invalid_refused(firm, bad):
    _, h = firm
    r = _staff(h, mobile_number=bad)
    assert r.status_code == 422, (bad, r.text)


def test_staff_mobile_duplicate_after_normalization_refused(firm):
    _, h = firm
    m = _new_mobile()
    assert _staff(h, mobile_number=m).status_code == 201
    r = _staff(_h(_admin(_org())), mobile_number=f"+91-{m}")
    assert r.status_code == 409, r.text


def test_staff_mobile_on_edit(firm):
    _, h = firm
    staff_id = _staff(h).json()["id"]
    bad = client.patch(f"/users/{staff_id}", json={"contact_information": {"mobile_number": "12345"}}, headers=h)
    assert bad.status_code == 422
    m = _new_mobile()
    ok = client.patch(f"/users/{staff_id}", json={"contact_information": {"mobile_number": f"0{m}"}}, headers=h)
    assert ok.status_code == 200, ok.text
    with SessionLocal() as db:
        assert db.get(User, staff_id).phone == f"+91{m}"


def test_staff_blank_name_refused_and_trimmed(firm):
    _, h = firm
    body = {"name": "    ",
            "contact_information": {"official_email": f"n_{uuid.uuid4().hex[:8]}@example.com"},
            "login_security": {"password": PASSWORD}}
    assert client.post("/users", json=body, headers=h).status_code == 422
    body.pop("name")
    body["basic_information"] = {"first_name": "  Asha ", "last_name": "  Rao  "}
    r = client.post("/users", json=body, headers=h)
    assert r.status_code == 201, r.text
    with SessionLocal() as db:
        assert db.get(User, r.json()["id"]).name == "Asha Rao"
    long = {"name": "x" * 151,
            "contact_information": {"official_email": f"l_{uuid.uuid4().hex[:8]}@example.com"},
            "login_security": {"password": PASSWORD}}
    assert client.post("/users", json=long, headers=h).status_code == 422


# ------------------------------------------------------------------ C3 inactive seat


def test_inactive_staff_created_at_full_seat_limit_but_cannot_activate():
    org = _org(max_users=1)
    h = _h(_admin(org))  # the admin fills the only seat
    full = _staff(h)
    assert full.status_code == 403 and full.json()["detail"]["code"] == "PLAN_LIMIT_REACHED"
    body = {"contact_information": {"official_email": f"i_{uuid.uuid4().hex[:8]}@example.com"},
            "login_security": {"password": PASSWORD}, "system_preferences": {"account_status": "inactive"}}
    r = client.post("/users", json=body, headers=h)
    assert r.status_code == 201, r.text
    staff_id = r.json()["id"]
    with SessionLocal() as db:
        assert db.get(User, staff_id).is_active is False
    r = client.patch(f"/users/{staff_id}", json={"system_preferences": {"account_status": "active"}}, headers=h)
    assert r.status_code == 403 and r.json()["detail"]["code"] == "PLAN_LIMIT_REACHED", r.text


# ------------------------------------------------------------------ D1 trial metadata


def test_active_paid_org_reports_no_trial_days():
    org = _org(status=OrganizationStatus.ACTIVE)
    h = _h(_admin(org))
    body = client.get("/auth/me", headers=h).json()
    assert body["organization"]["trial_days_left"] == 0
    trial = _org(status=OrganizationStatus.TRIAL)
    assert client.get("/auth/me", headers=_h(_admin(trial))).json()["organization"]["trial_days_left"] > 0
