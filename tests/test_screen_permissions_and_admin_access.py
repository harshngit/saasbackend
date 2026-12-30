"""Client points 2026-12-29, features 4 and 5.

4. One permission row per sidebar screen. A role with no row for a split-out module is
   judged by the module that gated the screen before (no lost access); once the row is
   stored it alone decides. Migration c1d2e3f4a5b8 fills the rows in (idempotent).
5. roles.admin_access: everything an Admin can do except Plans / Billing and Roles.
"""
import importlib.util
import os
import sys
import uuid

import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from app.core.database import Base, SessionLocal, engine  # noqa: E402
from app.core.permissions import ACTIONS, MODULES, catalog, effective_matrix, grants, normalize_permissions  # noqa: E402
from app.core.security import create_access_token, hash_password  # noqa: E402
from app.models import Role, User  # noqa: E402
from app.services import entitlement_service  # noqa: E402
from tests.test_vehicle_closure_approval import _approve, _firm, _run, _submit, c  # noqa: E402

NEW = ["brands", "categories", "warehouses", "vehicles", "vehicle_loading", "vehicle_closures", "end_of_day",
       "day_end", "day_end_approvals", "sales_overview", "audit_log", "profit_loss", "balance_sheet", "cash_flow",
       "receivables", "roles", "object_fields", "appearance"]
FULL = {a: True for a in ACTIONS}
NONE = {a: False for a in ACTIONS}


@pytest.fixture(scope="module", autouse=True)
def _schema():
    Base.metadata.create_all(engine)


@pytest.fixture(autouse=True)
def _no_plan_gates(monkeypatch):
    monkeypatch.setattr(entitlement_service, "check_entitlement", lambda *a, **k: None)
    monkeypatch.setattr(entitlement_service, "check_limit", lambda *a, **k: None)
    monkeypatch.setattr(entitlement_service, "has_entitlement", lambda *a, **k: True)


def _staff(f, permissions, admin_access=False, workspace=None, name=None):  # noqa: ANN001
    """A staff user on a fresh custom role; returns (headers, user_id, role_id)."""
    with SessionLocal() as db:
        role = Role(organization_id=f["org"], name=name or f"QA-TEST role {uuid.uuid4().hex[:6]}", is_default=False,
                    workspace=workspace, data_scope="all", permissions=permissions, admin_access=admin_access)
        db.add(role)
        db.flush()
        u = User(email=f"qa.sp.{uuid.uuid4().hex[:10]}@example.com", name="QA-TEST staff", organization_id=f["org"],
                 system_role="staff", role_id=role.id, password_hash=hash_password("x"), is_active=True)
        db.add(u)
        db.commit()
        return {"Authorization": f"Bearer {create_access_token(u.id, 'staff', f['org'])}"}, u.id, role.id


# ------------------------------------------------------------------ feature 4: catalogue

def test_catalogue_lists_every_new_module_with_the_usual_actions():
    keys = {m["key"] for m in catalog()["modules"]}
    for m in NEW + ["accounts_payable", "supplier_payments", "supplier_invoices", "purchase_returns"]:
        assert m in MODULES and m in keys
    assert [a["key"] for a in catalog()["actions"]] == list(ACTIONS)
    # "roles" is its own module now (it used to be an alias of users).
    assert "roles" in normalize_permissions({"roles": {"view": True}})


def test_all_false_row_of_a_split_module_is_kept_as_an_explicit_deny():
    out = normalize_permissions({"brands": NONE, "products": {"view": True}, "leads": NONE})
    assert out["brands"] == NONE and "leads" not in out
    assert grants(out, "brands", "view") is False
    assert grants({"products": {"view": True}}, "brands", "view") is True          # legacy fallback
    assert grants({"deliveries": {"approve": True}}, "vehicle_closures", "approve") is True
    assert grants({"vehicle_stock": FULL}, "vehicle_closures", "approve") is False
    assert grants({}, "roles", "view") is False
    eff = effective_matrix({"reports": {"view": True}})
    assert eff["profit_loss"]["view"] and eff["balance_sheet"]["view"] and eff["receivables"]["view"]


# ------------------------------------------------------------------ feature 4: enforcement

def test_brands_categories_follow_their_own_row_or_fall_back_to_products():
    f = _firm()
    legacy, _, _ = _staff(f, {"products": {"view": True}})
    assert c.get("/brands", headers=legacy).status_code == 200
    assert c.get("/categories", headers=legacy).status_code == 200
    split, _, _ = _staff(f, {"products": FULL, "brands": NONE, "categories": {"view": True}})
    assert c.get("/brands", headers=split).status_code == 403
    assert c.post("/brands", json={"name": "QA-TEST b"}, headers=split).status_code == 403
    assert c.get("/categories", headers=split).status_code == 200
    only_brands, _, _ = _staff(f, {"brands": FULL})
    assert c.get("/brands", headers=only_brands).status_code == 200
    assert c.get("/products", headers=only_brands).status_code == 403


def test_warehouses_and_vehicles_have_their_own_rows():
    f = _firm()
    h, _, _ = _staff(f, {"inventory": FULL, "warehouses": NONE, "vehicle_stock": FULL, "vehicles": NONE})
    assert c.post("/warehouses", json={"name": "QA-TEST W2", "code": "QW2"}, headers=h).status_code == 403
    assert c.get("/warehouses", headers=h).status_code == 200            # picker: inventory view reads the list
    assert c.get(f"/warehouses/{f['wh']}", headers=h).status_code == 403
    assert c.get("/warehouses/stock", headers=h).status_code == 200      # stock screens stay on inventory
    assert c.post("/vehicles", json={"vehicle_number": "QA-X1"}, headers=h).status_code == 403
    assert c.patch(f"/vehicles/{f['veh']}", json={"vehicle_type": "Van"}, headers=h).status_code == 403
    w, _, _ = _staff(f, {"warehouses": FULL, "vehicles": FULL})
    assert c.get(f"/warehouses/{f['wh']}", headers=w).status_code == 200
    r = c.post("/vehicles", json={"vehicle_number": f"QA-V{uuid.uuid4().hex[:5]}"}, headers=w)
    assert r.status_code == 201, r.text


def test_vehicle_loading_end_of_day_and_closures_rows():
    f = _firm()
    run = _run(f, a=2, b=0, partner="dp")
    no_load, _, _ = _staff(f, {"vehicle_stock": FULL, "vehicle_loading": NONE, "vehicle_closures": NONE})
    body = {"delivery_partner_id": f["u"]["dp2"], "vehicle_id": f["veh2"],
            "items": [{"product_id": f["p"]["A"], "loaded_qty": 1}]}
    assert c.post("/vehicle-stock/loading", json=body, headers=no_load).status_code == 403
    assert c.get("/vehicle-stock", headers=no_load).status_code == 200          # Vehicle Stock view still reads runs
    assert _submit(f, run, who="dp").status_code == 200
    # Closures: Vehicle Closures > Approve decides once the row is stored.
    acc_like, _, _ = _staff(f, {"deliveries": FULL, "vehicle_closures": {"view": True}})
    assert c.post(f"/vehicle-stock/{run}/closure/approve", json={}, headers=acc_like).status_code == 403
    closer, _, _ = _staff(f, {"vehicle_closures": FULL})
    assert c.get("/vehicle-stock/closures/pending", headers=closer).status_code == 200
    assert c.post(f"/vehicle-stock/{run}/closure/approve", json={}, headers=closer).status_code == 200


def test_reports_are_gated_per_screen():
    f = _firm()
    h, _, _ = _staff(f, {"reports": FULL, "profit_loss": NONE, "sales_overview": {"view": True}})
    assert c.get("/reports/profit-loss", headers=h).status_code == 403
    assert c.get("/reports/statement-of-pl", headers=h).status_code == 403
    assert c.get("/reports/sales-overview", headers=h).status_code == 200
    assert c.get("/reports/balance-sheet", headers=h).status_code == 200    # no row: falls back to reports
    only_pl, _, _ = _staff(f, {"profit_loss": {"view": True}})
    assert c.get("/reports/profit-loss", headers=only_pl).status_code == 200
    assert c.get("/reports/sales", headers=only_pl).status_code == 403


def test_day_end_and_approvals_rows():
    f = _firm()
    h, _, _ = _staff(f, {"deliveries": FULL, "day_end": NONE, "day_end_approvals": NONE})
    assert c.get("/delivery-day-ends", headers=h).status_code == 403
    reviewer, _, _ = _staff(f, {"day_end_approvals": FULL})
    assert c.get("/delivery-day-ends", headers=reviewer).status_code == 200


def test_roles_appearance_object_fields_need_their_rows():
    f = _firm()
    nobody, _, _ = _staff(f, {"settings": FULL, "users": FULL})
    assert c.get("/roles", headers=nobody).status_code == 403
    assert c.post("/organization/theme/reset", headers=nobody).status_code == 403
    assert c.put("/organizations/settings/fields", json={"field_settings": {}}, headers=nobody).status_code == 403
    h, _, own_role = _staff(f, {"roles": FULL, "appearance": {"edit": True}, "object_fields": {"edit": True}})
    assert c.get("/roles", headers=h).status_code == 200
    assert c.post("/organization/theme/reset", headers=h).status_code == 200
    assert c.put("/organizations/settings/fields", json={"field_settings": {}}, headers=h).status_code in (200, 422)
    # A Roles permission cannot raise anyone to Admin Access, nor edit its own role.
    r = c.post("/roles", json={"name": f"QA-TEST AA {uuid.uuid4().hex[:4]}", "admin_access": True}, headers=h)
    assert r.status_code == 403
    assert c.patch(f"/roles/{own_role}", json={"description": "x"}, headers=h).status_code == 403
    ok = c.post("/roles", json={"name": f"QA-TEST R {uuid.uuid4().hex[:4]}", "permissions": {"brands": {"view": True}}},
                headers=h)
    assert ok.status_code == 201 and ok.json()["admin_access"] is False


# ------------------------------------------------------------------ feature 4: migration

def _migration():
    path = os.path.join(os.path.dirname(__file__), "..", "alembic", "versions",
                        "c1d2e3f4a5b8_role_admin_access_and_screen_permissions.py")
    spec = importlib.util.spec_from_file_location("mig_c1d2", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_migration_copies_old_rights_and_is_idempotent():
    mig = _migration()
    old = {"products": {"view": True, "edit": True}, "deliveries": {"view": True, "approve": True},
           "vehicle_stock": FULL, "reports": {"view": True, "export": True}, "purchases": {"view": True},
           "brands": {"view": False, "create": True}}
    new = mig.expand(old, "Accountant", "accounts")
    assert new["brands"] == {"view": False, "create": True}                   # existing row untouched
    assert new["categories"]["view"] and new["categories"]["edit"] and not new["categories"]["delete"]
    assert new["vehicles"] == FULL and new["vehicle_loading"] == FULL and new["end_of_day"] == FULL
    assert new["vehicle_closures"]["approve"] is True and new["vehicle_closures"]["view"] is True
    assert new["day_end_approvals"]["approve"] and new["day_end"]["view"]
    assert new["profit_loss"]["export"] and new["receivables"]["view"] and new["purchase_returns"]["view"]
    assert new["roles"] == NONE and new["appearance"] == NONE
    assert new["warehouses"] == NONE                                          # had no inventory right
    assert mig.expand(new, "Accountant", "accounts") == new                   # rerun changes nothing
    for m in old:
        assert new[m] == old[m]                                               # old rows unchanged
    # Every role keeps exactly the access it had: enforcement after == fallback before.
    for module in NEW:
        for action in ACTIONS:
            if module == "brands":
                continue
            assert grants(new, module, action) == grants(old, module, action), (module, action)
    # The one intended loss (point 3): a Delivery Partner role gets no closure approval.
    dp = mig.expand(old, "Delivery Partner", "delivery")
    assert dp["vehicle_closures"]["approve"] is False and dp["day_end_approvals"]["approve"] is True


# ------------------------------------------------------------------ feature 5: admin_access

def test_admin_access_role_is_admin_except_billing_and_roles():
    f = _firm()
    h, _, role_id = _staff(f, {}, admin_access=True)
    assert c.get("/brands", headers=h).status_code == 200
    assert c.get("/reports/profit-loss", headers=h).status_code == 200
    assert c.get("/teams", headers=h).status_code == 200                       # an Admin-only screen
    assert c.post("/organization/theme/reset", headers=h).status_code == 200
    assert c.get("/roles", headers=h).status_code == 403
    assert c.get("/roles/catalog", headers=h).status_code == 403
    assert c.get("/billing/subscription", headers=h).status_code in (403, 404)
    assert c.post("/organizations/upgrade-request", json={"plan": "enterprise"}, headers=h).status_code in (403, 422)
    me = c.get("/auth/me", headers=h).json()
    assert me["admin_access"] is True and me["full_access"] is False and me["data_scope"] == "all"
    assert "roles" not in me["permissions"] and me["permissions"]["brands"]["view"] is True
    assert me["role"]["admin_access"] is True


def test_admin_sets_admin_access_on_create_update_and_read():
    f = _firm()
    r = c.post("/roles", json={"name": f"QA-TEST Ops {uuid.uuid4().hex[:4]}", "admin_access": True}, headers=f["h"]["admin"])
    assert r.status_code == 201, r.text
    rid = r.json()["id"]
    assert r.json()["admin_access"] is True
    assert c.get(f"/roles/{rid}", headers=f["h"]["admin"]).json()["admin_access"] is True
    r = c.patch(f"/roles/{rid}", json={"admin_access": False}, headers=f["h"]["admin"])
    assert r.status_code == 200 and r.json()["admin_access"] is False
    plain = c.post("/roles", json={"name": f"QA-TEST Plain {uuid.uuid4().hex[:4]}"}, headers=f["h"]["admin"])
    assert plain.json()["admin_access"] is False


def test_delivery_partner_with_admin_access_may_approve_and_manage_vehicles():
    """Chosen: point 3's block applies unless the partner's role is marked Admin Access."""
    f = _firm()
    with SessionLocal() as db:
        role = db.get(Role, db.get(User, f["u"]["dp"]).role_id)
        role.admin_access = True
        db.commit()
    run = _run(f, a=2, b=0, partner="dp2")
    assert _submit(f, run, who="dp2").status_code == 200
    assert _approve(f, run, who="dp").status_code == 200
    r = c.post("/vehicles", json={"vehicle_number": f"QA-AA{uuid.uuid4().hex[:4]}"}, headers=f["h"]["dp"])
    assert r.status_code == 201, r.text
    # A plain Delivery Partner role (no Admin Access) stays blocked whatever it grants.
    plain, _, _ = _staff(f, {"vehicles": FULL, "vehicle_closures": FULL, "deliveries": FULL},
                         workspace="delivery", name=f"Delivery Partner {uuid.uuid4().hex[:4]}")
    assert c.post("/vehicles", json={"vehicle_number": "QA-NO"}, headers=plain).status_code == 403
    assert c.get("/vehicle-stock/closures/pending", headers=plain).status_code == 403
