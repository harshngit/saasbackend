"""BUG-PROD-021 inventory search by product code, BUG-PROD-008 Track Inventory OFF products
on the stock screens, BUG-PLAN-RET-001 Balance Sheet plan access."""
import os
import sys
import uuid

import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from fastapi.testclient import TestClient  # noqa: E402

from app.core.database import Base, SessionLocal, auto_add_missing_columns, engine  # noqa: E402
from app.core.security import create_access_token, hash_password  # noqa: E402
from app.main import app  # noqa: E402
from app.models import Organization, OrganizationStatus, Plan, StockMovement, User, UserRole  # noqa: E402
from app.seed import seed_plans  # noqa: E402
from app.services import org_service, role_service  # noqa: E402

Base.metadata.create_all(bind=engine)
auto_add_missing_columns()
with SessionLocal() as _db:
    seed_plans(_db)

client = TestClient(app)


def _org(plan_name: str = "Enterprise") -> Organization:
    with SessionLocal() as db:
        org = Organization(name=f"Org {uuid.uuid4().hex[:8]}", email=f"o_{uuid.uuid4().hex[:8]}@example.com")
        org_service.start_trial(db, org)
        org.plan_id = db.query(Plan).filter(Plan.name == plan_name).first().id
        org.status = OrganizationStatus.ACTIVE
        db.add(org)
        db.flush()
        role_service.seed_default_roles(db, org.id)
        db.commit()
        db.refresh(org)
        return org


def _admin_headers(org: Organization) -> dict:
    with SessionLocal() as db:
        u = User(organization_id=org.id, name="admin", email=f"a_{uuid.uuid4().hex[:10]}@example.com",
                 password_hash=hash_password("Password@123"), role=UserRole.ADMIN, system_role="admin",
                 is_active=True, status="active")
        db.add(u)
        db.commit()
        db.refresh(u)
        return {"Authorization": f"Bearer {create_access_token(u.id, u.system_role, u.organization_id)}"}


def _super_admin_headers() -> dict:
    with SessionLocal() as db:
        u = User(organization_id=None, name="sa", email=f"sa_{uuid.uuid4().hex[:10]}@example.com",
                 password_hash=hash_password("Password@123"), role=None, system_role="super_admin",
                 is_active=True, status="active")
        db.add(u)
        db.commit()
        db.refresh(u)
        return {"Authorization": f"Bearer {create_access_token(u.id, u.system_role, None)}"}


def _product(h: dict, name: str, sku: str | None = None, tracked: bool = True,
             opening_stock: int | None = None, minimum: int | None = None) -> dict:
    """The product code (product_id, e.g. PRD-0001) is assigned by the server, per firm."""
    body = {"name": name, "pricing": {"selling_price": 10}, "inventory_tracking": tracked}
    if sku:
        body["sku"] = sku
    if opening_stock is not None:
        body["opening_stock"] = opening_stock
    if minimum is not None:
        body["minimum_stock_level"] = minimum
    r = client.post("/products", json=body, headers=h)
    assert r.status_code == 201, r.text
    return r.json()


def _board(h: dict, **params) -> dict:
    r = client.get("/inventory", params={"page_size": 100, **params}, headers=h)
    assert r.status_code == 200, r.text
    return r.json()


def _ids(page: dict) -> set[str]:
    return {row["id"] for row in page["items"]}


@pytest.fixture
def firm():
    org = _org()
    return org, _admin_headers(org)


# --------------------------------------------------------- BUG-PROD-021: inventory search


def test_inventory_search_by_product_code_name_sku(firm):
    _, h = firm
    tag = uuid.uuid4().hex[:6].upper()
    p = _product(h, f"Steel Bolt {tag}", sku=f"SKU-{tag}")
    other = _product(h, f"Copper Wire {tag}")
    code = p["product_id"]
    assert code.startswith("PRD-") and other["product_id"] != code

    assert _ids(_board(h, search=code)) == {p["id"]}                      # exact product code
    assert _ids(_board(h, search=f"SKU-{tag}")) == {p["id"]}              # exact SKU
    assert _ids(_board(h, search=f"Steel Bolt {tag}")) == {p["id"]}       # name
    assert _ids(_board(h, search=code[1:])) == {p["id"]}                  # partial code
    assert _ids(_board(h, search="PRD-")) == {p["id"], other["id"]}       # code prefix
    assert _ids(_board(h, search=f"bolt {tag.lower()}")) == {p["id"]}     # partial name, other case
    assert _ids(_board(h, search=code.lower())) == {p["id"]}              # code, other case
    assert _ids(_board(h, search=f"   {code}  ")) == {p["id"]}            # surrounding spaces
    assert _board(h, search=f"NOPE-{tag}")["items"] == []                 # no match
    assert _board(h, search=f"NOPE-{tag}")["total"] == 0
    assert other["id"] in _ids(_board(h, search=tag))                     # still a LIKE search


def test_inventory_search_keeps_pagination_and_filters(firm):
    _, h = firm
    tag = uuid.uuid4().hex[:6].upper()
    for i in range(3):
        _product(h, f"Item {tag} {i}")
    page = client.get("/inventory", params={"search": "PRD-", "page": 1, "page_size": 2}, headers=h).json()
    assert page["total"] == 3 and len(page["items"]) == 2 and page["total_pages"] == 2
    assert _board(h, search="PRD-", is_active=False)["total"] == 0


def test_inventory_search_does_not_leak_other_firms(firm):
    _, h = firm
    tag = uuid.uuid4().hex[:6].upper()
    mine = _product(h, f"Shared Name {tag}", sku=f"SKU-{tag}")
    other_h = _admin_headers(_org())
    theirs = _product(other_h, f"Shared Name {tag}", sku=f"SKU-{tag}")
    assert mine["product_id"] == theirs["product_id"]  # each firm numbers from PRD-0001
    for term in (mine["product_id"], f"SKU-{tag}", f"Shared Name {tag}"):
        assert _ids(_board(h, search=term)) == {mine["id"]}
        assert _ids(_board(other_h, search=term)) == {theirs["id"]}


def test_warehouse_stock_search_finds_product_code(firm):
    _, h = firm
    tag = uuid.uuid4().hex[:6].upper()
    p = _product(h, f"Hinge {tag}", opening_stock=4)
    r = client.get("/warehouses/stock", params={"search": f"  {p['product_id'].lower()} "}, headers=h)
    assert r.status_code == 200, r.text
    assert [row["product_id"] for row in r.json()["items"]] == [p["id"]]


# ------------------------------------------- BUG-PROD-008: Track Inventory OFF products


def test_untracked_product_not_on_stock_board_or_counts(firm):
    _, h = firm
    tag = uuid.uuid4().hex[:6].upper()
    tracked = _product(h, f"Tracked {tag}", opening_stock=5)
    untracked = _product(h, f"Service {tag}", tracked=False)

    board = _board(h, search=tag)
    assert _ids(board) == {tracked["id"]} and board["total"] == 1
    assert all(row["inventory_tracking"] is True for row in board["items"])
    assert _board(h, search=untracked["product_id"])["total"] == 0
    assert _board(h)["total"] == 1  # the tracked-product count excludes it

    stock = client.get("/warehouses/stock", params={"search": tag}, headers=h).json()
    assert [row["product_id"] for row in stock["items"]] == [tracked["id"]]

    # The product itself still exists and can be opened.
    detail = client.get(f"/inventory/{untracked['id']}", headers=h)
    assert detail.status_code == 200 and detail.json()["inventory_tracking"] is False


def test_untracked_product_not_in_dashboard_stock_watch_or_inventory_report(firm):
    _, h = firm
    tag = uuid.uuid4().hex[:6].upper()
    low = _product(h, f"Low {tag}", opening_stock=1, minimum=5)
    untracked = _product(h, f"Untracked {tag}", tracked=False, minimum=5)  # 0 stock: would read "out of stock"

    watch = client.get("/dashboard/admin", headers=h)
    assert watch.status_code == 200, watch.text
    watched = {item["product_id"] for item in watch.json()["stock_watch"]}
    assert low["id"] in watched and untracked["id"] not in watched

    rep = client.get("/reports/inventory-summary", headers=h)
    assert rep.status_code == 200, rep.text
    assert rep.json()["summary"]["sku_count"] == 1
    assert all(row["product"] != untracked["name"] for row in rep.json()["rows"])


def test_tracking_on_to_off_to_on_keeps_history(firm):
    _, h = firm
    tag = uuid.uuid4().hex[:6].upper()
    p = _product(h, f"Toggle {tag}", opening_stock=7)
    code = p["product_id"]
    with SessionLocal() as db:
        history_before = db.query(StockMovement).filter(StockMovement.product_id == p["id"]).count()
    assert history_before >= 1
    assert _ids(_board(h, search=code)) == {p["id"]}

    r = client.patch(f"/products/{p['id']}", json={"inventory_tracking": False}, headers=h)
    assert r.status_code == 200, r.text
    assert _board(h, search=code)["total"] == 0
    detail = client.get(f"/inventory/{p['id']}", headers=h).json()
    assert detail["inventory_tracking"] is False and len(detail["movements"]) == history_before
    with SessionLocal() as db:
        assert db.query(StockMovement).filter(StockMovement.product_id == p["id"]).count() == history_before

    r = client.patch(f"/products/{p['id']}", json={"inventory_tracking": True}, headers=h)
    assert r.status_code == 200, r.text
    row = _board(h, search=code)["items"]
    assert [x["id"] for x in row] == [p["id"]] and row[0]["total_stock"] == 7


def test_tracking_filter_is_firm_scoped(firm):
    _, h = firm
    tag = uuid.uuid4().hex[:6].upper()
    mine = _product(h, f"Scoped {tag}", tracked=False)
    other_h = _admin_headers(_org())
    theirs = _product(other_h, f"Scoped {tag}")
    assert _board(h, search=f"Scoped {tag}")["total"] == 0
    assert _ids(_board(other_h, search=f"Scoped {tag}")) == {theirs["id"]}
    assert client.get(f"/inventory/{theirs['id']}", headers=h).status_code == 404
    assert mine["id"] not in _ids(_board(other_h, search=f"Scoped {tag}"))


# ----------------------------------------------- BUG-PLAN-RET-001: Balance Sheet access


def _balance_sheet(h: dict):  # noqa: ANN202
    return client.get("/reports/balance-sheet", headers=h)


@pytest.mark.parametrize("plan_name, expected", [("Basic", 403), ("Pro", 200), ("Enterprise", 200)])
def test_balance_sheet_by_plan(plan_name, expected):
    r = _balance_sheet(_admin_headers(_org(plan_name)))
    assert r.status_code == expected, r.text
    if expected == 403:
        assert r.json()["detail"]["code"] == "PLAN_FEATURE_NOT_AVAILABLE"
        assert r.json()["detail"]["feature"] == "report.balance_sheet"
    notes = client.get("/reports/notes-to-balance-sheet", params={"schedule": "cash_and_bank"},
                       headers=_admin_headers(_org(plan_name)))
    assert notes.status_code == expected, notes.text


def test_balance_sheet_entitlement_not_inherited_across_firms():
    basic_h, pro_h = _admin_headers(_org("Basic")), _admin_headers(_org("Pro"))
    assert _balance_sheet(pro_h).status_code == 200
    assert _balance_sheet(basic_h).status_code == 403
    assert _balance_sheet(pro_h).status_code == 200


def test_stale_stored_plan_value_is_the_cause_and_plan_edit_fixes_it():
    """Plans seeded before b0e3ce7 store "report.balance_sheet": false; the stored value wins
    over the code default. Correcting the stored plan (Super Admin plan edit) restores access."""
    pro_h = _admin_headers(_org("Pro"))
    with SessionLocal() as db:
        plan = db.query(Plan).filter(Plan.name == "Pro").first()
        plan_id, original = plan.id, dict(plan.entitlements or {})
        plan.entitlements = {**original, "report.balance_sheet": False}
        db.commit()
    try:
        assert _balance_sheet(pro_h).status_code == 403
        r = client.put(f"/superadmin/plans/{plan_id}", headers=_super_admin_headers(),
                       json={"entitlements": {**original, "report.balance_sheet": True}})
        assert r.status_code == 200, r.text
        assert _balance_sheet(pro_h).status_code == 200
    finally:
        with SessionLocal() as db:
            db.get(Plan, plan_id).entitlements = original
            db.commit()
