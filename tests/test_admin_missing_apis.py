"""Bulk delete for staff / roles / warehouses, editing a draft transfer, and the Admin's
attendance corrections (create a missed day, correct times, delete)."""
import os
import sys
import uuid

import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from fastapi.testclient import TestClient  # noqa: E402

from app.core.database import Base, SessionLocal, auto_add_missing_columns, engine  # noqa: E402
from app.core.security import create_access_token, hash_password  # noqa: E402
from app.main import app  # noqa: E402
from app.models import Organization, OrganizationStatus, Plan, Role, User, UserRole, Warehouse  # noqa: E402
from app.seed import seed_plans  # noqa: E402
from app.services import org_service, role_service  # noqa: E402

Base.metadata.create_all(bind=engine)
auto_add_missing_columns()
with SessionLocal() as _db:
    seed_plans(_db)

client = TestClient(app)
PASSWORD = "Password@123"


def _org() -> Organization:
    with SessionLocal() as db:
        org = Organization(name=f"Org {uuid.uuid4().hex[:8]}", email=f"o_{uuid.uuid4().hex[:8]}@example.com")
        org_service.start_trial(db, org)
        org.plan_id = db.query(Plan).filter(Plan.name == "Enterprise").first().id
        org.status = OrganizationStatus.ACTIVE
        db.add(org)
        db.flush()
        role_service.seed_default_roles(db, org.id)
        db.commit()
        db.refresh(org)
        return org


def _user(org: Organization, kind: str = "staff", role_id: str | None = None) -> User:
    with SessionLocal() as db:
        if kind == "staff" and role_id is None:
            role_id = db.query(Role.id).filter(Role.organization_id == org.id, Role.name == "Sales Officer").scalar()
        u = User(organization_id=org.id, name=kind, email=f"{kind}_{uuid.uuid4().hex[:10]}@example.com",
                 password_hash=hash_password(PASSWORD), role=UserRole.ADMIN if kind == "admin" else None,
                 system_role=kind, role_id=role_id, is_active=True, status="active")
        db.add(u)
        db.commit()
        db.refresh(u)
        return u


def _h(u: User) -> dict:
    return {"Authorization": f"Bearer {create_access_token(u.id, u.system_role, u.organization_id)}"}


def _exists(model, rid: str) -> bool:  # noqa: ANN001
    with SessionLocal() as db:
        return db.get(model, rid) is not None


@pytest.fixture
def firm():
    org = _org()
    admin = _user(org, "admin")
    return org, admin, _h(admin)


# ------------------------------------------------------------------ bulk delete: staff


def test_bulk_delete_staff(firm):
    org, _, h = firm
    a, b = _user(org), _user(org)
    r = client.post("/users/bulk-delete", json={"ids": [a.id, b.id]}, headers=h)
    assert r.status_code == 200 and r.json() == {"deleted": 2}, r.text
    assert not _exists(User, a.id) and not _exists(User, b.id)


def test_bulk_delete_staff_all_or_nothing(firm):
    org, admin, h = firm
    a = _user(org)
    r = client.post("/users/bulk-delete", json={"ids": [a.id, admin.id]}, headers=h)
    assert r.status_code == 400  # cannot delete yourself -> nobody deleted
    assert _exists(User, a.id)
    other = _user(_org())
    r = client.request("DELETE", "/users/bulk-delete", json={"ids": [a.id, other.id]}, headers=h)
    assert r.status_code == 404 and _exists(User, a.id) and _exists(User, other.id)


def test_bulk_delete_staff_admin_only(firm):
    org, _, _ = firm
    a, staff = _user(org), _user(org)
    assert client.post("/users/bulk-delete", json={"ids": [a.id]}, headers=_h(staff)).status_code == 403
    assert _exists(User, a.id)


# ------------------------------------------------------------------ bulk delete: roles


def _role(h: dict) -> str:
    r = client.post("/roles", json={"name": f"Custom {uuid.uuid4().hex[:6]}"}, headers=h)
    assert r.status_code == 201, r.text
    return r.json()["id"]


def test_bulk_delete_roles(firm):
    _, _, h = firm
    r1, r2 = _role(h), _role(h)
    r = client.post("/roles/bulk-delete", json={"ids": [r1, r2]}, headers=h)
    assert r.status_code == 200 and r.json() == {"deleted": 2}
    assert not _exists(Role, r1) and not _exists(Role, r2)


def test_bulk_delete_roles_refuses_default_or_assigned(firm):
    org, _, h = firm
    custom = _role(h)
    with SessionLocal() as db:
        default_id = db.query(Role.id).filter(Role.organization_id == org.id, Role.name == "Accountant").scalar()
    assert client.post("/roles/bulk-delete", json={"ids": [custom, default_id]}, headers=h).status_code == 400
    assert _exists(Role, custom)
    _user(org, role_id=custom)
    r = client.post("/roles/bulk-delete", json={"ids": [custom]}, headers=h)
    assert r.status_code == 400 and "assigned" in r.json()["detail"]
    staff = _user(org)
    assert client.post("/roles/bulk-delete", json={"ids": [custom]}, headers=_h(staff)).status_code == 403


# ------------------------------------------------------------------ bulk delete: warehouses


def _warehouse(h: dict) -> dict:
    r = client.post("/warehouses", json={"name": f"WH {uuid.uuid4().hex[:6]}"}, headers=h)
    assert r.status_code == 201, r.text
    return r.json()


def _product(h: dict) -> dict:
    r = client.post("/products", json={"name": f"P {uuid.uuid4().hex[:6]}", "pricing": {"selling_price": 10}}, headers=h)
    assert r.status_code == 201, r.text
    return r.json()


def test_bulk_delete_warehouses(firm):
    _, _, h = firm
    _warehouse(h)  # the first one becomes the default
    w1, w2 = _warehouse(h), _warehouse(h)
    r = client.post("/warehouses/bulk-delete", json={"ids": [w1["id"], w2["id"]]}, headers=h)
    assert r.status_code == 200 and r.json() == {"deleted": 2}, r.text


def test_bulk_delete_warehouses_refuses_stock_or_default(firm):
    org, _, h = firm
    default = _warehouse(h)
    w1, w2 = _warehouse(h), _warehouse(h)
    p = _product(h)
    assert client.post(f"/warehouses/{w2['id']}/stock/adjust", json={"product_id": p["id"], "quantity": 3},
                       headers=h).status_code == 200
    assert client.post("/warehouses/bulk-delete", json={"ids": [w1["id"], w2["id"]]}, headers=h).status_code == 409
    assert _exists(Warehouse, w1["id"])
    with SessionLocal() as db:
        default_id = db.query(Warehouse.id).filter(Warehouse.organization_id == org.id,
                                                   Warehouse.is_default.is_(True)).scalar()
    assert client.post("/warehouses/bulk-delete", json={"ids": [w1["id"], default_id]}, headers=h).status_code == 400
    assert _exists(Warehouse, w1["id"])


# ------------------------------------------------------------------ edit draft transfer


def test_edit_draft_transfer(firm):
    _, _, h = firm
    a, b, c = _warehouse(h), _warehouse(h), _warehouse(h)
    p1, p2 = _product(h), _product(h)
    t = client.post("/transfers", json={"source_warehouse_id": a["id"], "destination_warehouse_id": b["id"],
                                        "items": [{"product_id": p1["id"], "quantity": 2}]}, headers=h).json()
    r = client.patch(f"/transfers/{t['id']}", json={"destination_warehouse_id": c["id"], "notes": "fixed",
                                                    "items": [{"product_id": p2["id"], "quantity": 5}]}, headers=h)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["destination_warehouse_id"] == c["id"] and body["notes"] == "fixed"
    assert [(i["product_id"], i["quantity"]) for i in body["items"]] == [(p2["id"], 5)]
    # Same source and destination, bad quantity
    assert client.patch(f"/transfers/{t['id']}", json={"destination_warehouse_id": a["id"]}, headers=h).status_code == 400
    assert client.patch(f"/transfers/{t['id']}", json={"items": [{"product_id": p1["id"], "quantity": 0}]},
                        headers=h).status_code == 422


def test_edit_non_draft_transfer_refused(firm):
    _, _, h = firm
    a, b, p = _warehouse(h), _warehouse(h), _product(h)
    assert client.post(f"/warehouses/{a['id']}/stock/adjust", json={"product_id": p["id"], "quantity": 5},
                       headers=h).status_code == 200
    t = client.post("/transfers", json={"source_warehouse_id": a["id"], "destination_warehouse_id": b["id"],
                                        "items": [{"product_id": p["id"], "quantity": 1}]}, headers=h).json()
    assert client.post(f"/transfers/{t['id']}/dispatch", headers=h).status_code == 200
    r = client.patch(f"/transfers/{t['id']}", json={"notes": "late"}, headers=h)
    assert r.status_code == 400 and "draft" in r.json()["detail"]


# ------------------------------------------------------------------ attendance corrections


def test_admin_attendance_create_correct_delete(firm):
    org, _, h = firm
    staff = _user(org)
    r = client.post("/attendance", json={"user_id": staff.id, "date": "2026-11-20",
                                         "office_check_in": "2026-11-20T04:00:00Z",
                                         "final_check_out": "2026-11-20T13:00:00Z"}, headers=h)
    assert r.status_code == 201, r.text
    att = r.json()
    dup = client.post("/attendance", json={"user_id": staff.id, "date": "2026-11-20"}, headers=h)
    assert dup.status_code == 409
    r = client.patch(f"/attendance/{att['id']}", json={"final_check_out": "2026-11-20T14:30:00Z"}, headers=h)
    from datetime import datetime, timezone
    assert r.status_code == 200
    assert datetime.fromisoformat(r.json()["final_check_out"]) == datetime(2026, 11, 20, 14, 30, tzinfo=timezone.utc)
    # Out of order / missing check-in
    bad = client.patch(f"/attendance/{att['id']}", json={"final_check_out": "2026-11-20T03:00:00Z"}, headers=h)
    assert bad.status_code == 400
    bad = client.patch(f"/attendance/{att['id']}", json={"office_check_in": None}, headers=h)
    assert bad.status_code == 400
    assert client.delete(f"/attendance/{att['id']}", headers=h).status_code == 204


def test_attendance_corrections_admin_only_and_firm_scoped(firm):
    org, _, h = firm
    staff = _user(org)
    assert client.post("/attendance", json={"user_id": staff.id, "date": "2026-11-21"},
                       headers=_h(staff)).status_code == 403
    other_org = _org()
    other_staff, other_admin = _user(other_org), _user(other_org, "admin")
    assert client.post("/attendance", json={"user_id": other_staff.id, "date": "2026-11-21"}, headers=h).status_code == 404
    att = client.post("/attendance", json={"user_id": other_staff.id, "date": "2026-11-21"},
                      headers=_h(other_admin)).json()
    assert client.patch(f"/attendance/{att['id']}", json={"office_check_in": "2026-11-21T04:00:00Z"},
                        headers=h).status_code == 404
    assert client.delete(f"/attendance/{att['id']}", headers=h).status_code == 404
