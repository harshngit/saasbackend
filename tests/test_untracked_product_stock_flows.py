"""Track Inventory OFF products in the stock-moving flows.

A product with inventory_tracking = false is sold, delivered and billed like any other,
but its stock is never checked, held, moved, created or put on a vehicle. Tracked lines
on the same document behave exactly as before. The flag is read at the time of each
stock operation, and history recorded under the old setting is left untouched.
"""
import os
import sys
import uuid

import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from fastapi.testclient import TestClient  # noqa: E402

from app.core.database import Base, SessionLocal, auto_add_missing_columns, engine  # noqa: E402
from app.main import app  # noqa: E402
from app.models import (  # noqa: E402
    Organization, Plan, StockMovement, User, StockReservation, VehicleLoading, VehicleLoadingItem, WarehouseStock,
)
from app.seed import seed_plans  # noqa: E402

Base.metadata.create_all(bind=engine)
auto_add_missing_columns()
with SessionLocal() as _db:
    seed_plans(_db)

client = TestClient(app)
PW = "Password123!"


# ------------------------------------------------------------------ helpers
def _register() -> dict:
    tag = uuid.uuid4().hex[:8]
    r = client.post("/auth/register", json={
        "organization_name": f"Untracked {tag}", "admin_name": "Admin",
        "email": f"admin_{tag}@untracked.com", "password": PW, "role": "admin",
    })
    assert r.status_code == 201, r.text
    with SessionLocal() as db:  # room for a delivery partner (the trial allows one user)
        org = db.get(Organization, db.query(User).filter_by(email=f"admin_{tag}@untracked.com").one().organization_id)
        org.plan_id = db.query(Plan).filter(Plan.name == "Enterprise").one().id
        db.commit()
    return {"Authorization": f"Bearer {r.json()['tokens']['access_token']}"}


def _staff(h: dict, role: str) -> tuple[dict, dict]:
    email = f"{role}_{uuid.uuid4().hex[:6]}@example.com"
    r = client.post("/users", json={"name": "Driver", "email": email, "password": PW, "role": role}, headers=h)
    assert r.status_code == 201, r.text
    login = client.post("/auth/login", json={"email": email, "password": PW})
    assert login.status_code == 200, login.text
    return r.json(), {"Authorization": f"Bearer {login.json()['tokens']['access_token']}"}


def _product(h: dict, name: str, tracked: bool) -> str:
    r = client.post("/products", json={
        "name": f"{name} {uuid.uuid4().hex[:4]}", "tax_rate": 0.0, "uom": "unit",
        "pricing": {"purchase_price": 50.0, "selling_price": 100.0, "currency": "INR"},
        "inventory_tracking": tracked,
    }, headers=h)
    assert r.status_code == 201, r.text
    return r.json()["id"]


def _set_tracking(h: dict, pid: str, tracked: bool) -> None:
    r = client.patch(f"/products/{pid}", json={"inventory_tracking": tracked}, headers=h)
    assert r.status_code == 200, r.text
    assert r.json()["inventory_tracking"] is tracked


def _stock_in(h: dict, wh: str, pid: str, qty: float) -> None:
    r = client.post(f"/warehouses/{wh}/stock/adjust", json={"product_id": pid, "quantity": qty}, headers=h)
    assert r.status_code in (200, 201), r.text


def _on_hand(wh: str, pid: str) -> float | None:
    with SessionLocal() as db:
        row = db.query(WarehouseStock).filter_by(warehouse_id=wh, product_id=pid, variant_id=None).first()
        return None if row is None else float(row.on_hand_quantity or 0)


def _has_row(wh: str, pid: str) -> bool:
    with SessionLocal() as db:
        return db.query(WarehouseStock).filter_by(warehouse_id=wh, product_id=pid).count() > 0


def _movements(pid: str) -> list[tuple[str, float]]:
    with SessionLocal() as db:
        rows = db.query(StockMovement).filter_by(product_id=pid).order_by(StockMovement.created_at).all()
        return [(m.movement_type, float(m.quantity)) for m in rows]


def _active_holds(order_id: str, pid: str) -> float:
    with SessionLocal() as db:
        return sum(
            float(r.outstanding_quantity or 0) for r in db.query(StockReservation).filter_by(
                order_id=order_id, product_id=pid, status="active")
        )


def _vehicle_line(partner_id: str, pid: str):  # noqa: ANN202
    with SessionLocal() as db:
        return (
            db.query(VehicleLoadingItem)
            .join(VehicleLoading, VehicleLoading.id == VehicleLoadingItem.loading_id)
            .filter(VehicleLoading.delivery_partner_id == partner_id, VehicleLoadingItem.product_id == pid)
            .first()
        )


def _order(h: dict, f: dict, lines: list[tuple[str, float]], confirm: bool = True) -> dict:
    r = client.post("/orders", json={
        "customer_id": f["cust"], "warehouse_id": f["wh"], "source": "office",
        "items": [{"product_id": pid, "quantity": q, "unit_price": 100.0} for pid, q in lines],
    }, headers=h)
    assert r.status_code == 201, r.text
    order = r.json()
    if confirm:
        r = client.post(f"/orders/{order['id']}/confirm", headers=h)
        assert r.status_code == 200, r.text
        order = r.json()
    return order


def _deliver(f: dict, order: dict, plan: dict[str, float], deliver: dict[str, float]) -> dict:
    """Plan a delivery for {product_id: qty}, take it through load and confirm
    {product_id: qty delivered}. Returns the confirmed delivery."""
    h = f["h"]
    item_by_pid = {i["product_id"]: i["id"] for i in order["items"]}
    r = client.post("/deliveries", json={
        "order_id": order["id"], "delivery_partner_id": f["partner_id"], "vehicle_id": f["veh"],
        "warehouse_id": f["wh"],
        "items": [{"order_item_id": item_by_pid[pid], "planned_quantity": q} for pid, q in plan.items()],
    }, headers=h)
    assert r.status_code == 201, r.text
    d = r.json()
    line_by_pid = {i["product_id"]: i["id"] for i in d["items"]}
    assert client.post(f"/deliveries/{d['id']}/accept", headers=f["partner_h"]).status_code == 200
    r = client.post(f"/deliveries/{d['id']}/pick", json={"items": [
        {"delivery_item_id": line_by_pid[pid], "picked_quantity": q} for pid, q in plan.items()]}, headers=h)
    assert r.status_code == 200, r.text
    assert client.post(f"/deliveries/{d['id']}/ready", headers=h).status_code == 200
    r = client.post(f"/deliveries/{d['id']}/load", json={}, headers=h)
    assert r.status_code == 200, r.text
    r = client.patch(f"/deliveries/by-id/{d['id']}", json={"status": "in_transit"}, headers=h)
    assert r.status_code == 200, r.text
    r = client.post(f"/deliveries/{d['id']}/confirm", json={"items": [
        {"delivery_item_id": line_by_pid[pid], "delivered_quantity": q} for pid, q in deliver.items()]},
        headers=h)
    assert r.status_code == 200, r.text
    return r.json()


def _quick_bill(f: dict, lines: list[tuple[str, float]]):  # noqa: ANN202
    return client.post("/invoices", json={
        "customer_id": f["cust"], "warehouse_id": f["wh"],
        "items": [{"product_id": pid, "quantity": q} for pid, q in lines],
    }, headers=f["h"])


@pytest.fixture
def firm() -> dict:
    h = _register()
    wh = client.post("/warehouses", json={"name": "Main WH", "code": f"WH-{uuid.uuid4().hex[:6]}"}, headers=h)
    assert wh.status_code == 201, wh.text
    veh = client.post("/vehicles", json={"vehicle_number": f"MH12-{uuid.uuid4().hex[:4].upper()}",
                                         "vehicle_type": "Truck"}, headers=h)
    partner, partner_h = _staff(h, "delivery_partner")
    cust = client.post("/customers", json={
        "name": "Acme", "phone": "9876543210", "billing_address": "1 Road", "delivery_address": "1 Road",
    }, headers=h)
    assert cust.status_code == 201, cust.text
    return {
        "h": h, "wh": wh.json()["id"], "veh": veh.json()["id"] if veh.status_code == 201 else None,
        "partner_id": partner["id"], "partner_h": partner_h, "cust": cust.json()["id"],
    }


# ------------------------------------------------------------------ 1-3: order confirmation
def test_untracked_order_confirms_with_no_stock(firm):
    untracked = _product(firm["h"], "Service Kit", tracked=False)
    order = _order(firm["h"], firm, [(untracked, 25)])
    assert order["status"] != "draft"
    assert _active_holds(order["id"], untracked) == 0
    assert not _has_row(firm["wh"], untracked)       # no warehouse row was created
    assert _movements(untracked) == []


def test_tracked_product_short_stock_still_refused(firm):
    tracked = _product(firm["h"], "Bolt", tracked=True)
    untracked = _product(firm["h"], "Service Kit", tracked=False)
    _stock_in(firm["h"], firm["wh"], tracked, 5)
    order = _order(firm["h"], firm, [(tracked, 10), (untracked, 3)], confirm=False)
    r = client.post(f"/orders/{order['id']}/confirm", headers=firm["h"])
    assert r.status_code in (400, 409), r.text
    assert "INSUFFICIENT_STOCK" in r.text
    shortages = r.json()["detail"]["shortages"]
    assert [s["product_id"] for s in shortages] == [tracked]   # only the tracked line is short
    assert _on_hand(firm["wh"], tracked) == 5


def test_mixed_order_reserves_only_tracked_item(firm):
    tracked = _product(firm["h"], "Bolt", tracked=True)
    untracked = _product(firm["h"], "Service Kit", tracked=False)
    _stock_in(firm["h"], firm["wh"], tracked, 50)
    order = _order(firm["h"], firm, [(tracked, 10), (untracked, 7)])
    assert _active_holds(order["id"], tracked) == 10
    assert _active_holds(order["id"], untracked) == 0
    items = {i["product_id"]: i for i in order["items"]}
    assert items[untracked]["reserved_quantity"] in (0, 0.0, None)
    assert not _has_row(firm["wh"], untracked)


# ------------------------------------------------------------------ 4-6: delivery
def test_untracked_delivery_deducts_nothing(firm):
    untracked = _product(firm["h"], "Service Kit", tracked=False)
    order = _order(firm["h"], firm, [(untracked, 4)])
    d = _deliver(firm, order, {untracked: 4}, {untracked: 4})
    assert d["items"][0]["delivered_quantity"] == 4
    assert d["items"][0].get("warehouse_available") is None
    assert not _has_row(firm["wh"], untracked)
    assert _movements(untracked) == []
    assert _vehicle_line(firm["partner_id"], untracked) is None   # vehicle stock untouched
    o = client.get(f"/orders/{order['id']}", headers=firm["h"]).json()
    assert o["items"][0]["delivered_quantity"] == 4


def test_mixed_delivery_deducts_only_tracked_item(firm):
    tracked = _product(firm["h"], "Bolt", tracked=True)
    untracked = _product(firm["h"], "Service Kit", tracked=False)
    _stock_in(firm["h"], firm["wh"], tracked, 50)
    order = _order(firm["h"], firm, [(tracked, 10), (untracked, 6)])
    _deliver(firm, order, {tracked: 10, untracked: 6}, {tracked: 10, untracked: 6})
    assert _on_hand(firm["wh"], tracked) == 40
    assert ("delivery_out", -10.0) in _movements(tracked)
    assert _movements(untracked) == [] and not _has_row(firm["wh"], untracked)
    line = _vehicle_line(firm["partner_id"], tracked)
    assert line is not None and line.loaded_qty == 10 and line.delivered_qty == 10
    assert _vehicle_line(firm["partner_id"], untracked) is None


def test_partial_delivery_moves_nothing_for_untracked_item(firm):
    tracked = _product(firm["h"], "Bolt", tracked=True)
    untracked = _product(firm["h"], "Service Kit", tracked=False)
    _stock_in(firm["h"], firm["wh"], tracked, 50)
    order = _order(firm["h"], firm, [(tracked, 10), (untracked, 10)])
    _deliver(firm, order, {tracked: 4, untracked: 3}, {tracked: 4, untracked: 2})
    assert _on_hand(firm["wh"], tracked) == 46
    assert _active_holds(order["id"], tracked) == 6     # the rest still held
    assert _movements(untracked) == [] and not _has_row(firm["wh"], untracked)
    o = client.get(f"/orders/{order['id']}", headers=firm["h"]).json()
    items = {i["product_id"]: i for i in o["items"]}
    assert items[tracked]["delivered_quantity"] == 4 and items[untracked]["delivered_quantity"] == 2
    assert o["fulfilment_status"] == "partially_delivered"
    # A second delivery finishes the untracked line, still with no stock effect.
    _deliver(firm, o, {untracked: 8}, {untracked: 8})
    assert _movements(untracked) == []


# ------------------------------------------------------------------ 7-8: quick billing
def test_quick_bill_untracked_item_without_stock(firm):
    untracked = _product(firm["h"], "Service Kit", tracked=False)
    r = _quick_bill(firm, [(untracked, 9)])
    assert r.status_code == 201, r.text
    assert r.json()["items"][0]["quantity"] == 9
    assert _movements(untracked) == [] and not _has_row(firm["wh"], untracked)


def test_mixed_quick_bill_changes_only_tracked_stock(firm):
    tracked = _product(firm["h"], "Bolt", tracked=True)
    untracked = _product(firm["h"], "Service Kit", tracked=False)
    _stock_in(firm["h"], firm["wh"], tracked, 20)
    r = _quick_bill(firm, [(tracked, 5), (untracked, 100)])
    assert r.status_code == 201, r.text
    assert _on_hand(firm["wh"], tracked) == 15
    assert ("sale_out", -5.0) in _movements(tracked)
    assert _movements(untracked) == [] and not _has_row(firm["wh"], untracked)
    # The tracked line is still checked: more than is on hand is refused.
    r = _quick_bill(firm, [(tracked, 16), (untracked, 1)])
    assert r.status_code == 400 and "Not enough stock" in r.text
    assert _on_hand(firm["wh"], tracked) == 15


# ------------------------------------------------------------------ 9-11: switching the flag
def test_switch_on_to_off_stops_stock_changes_and_keeps_history(firm):
    pid = _product(firm["h"], "Bolt", tracked=True)
    _stock_in(firm["h"], firm["wh"], pid, 30)
    r = _quick_bill(firm, [(pid, 5)])
    assert r.status_code == 201, r.text
    before = _movements(pid)
    assert _on_hand(firm["wh"], pid) == 25 and len(before) == 2

    _set_tracking(firm["h"], pid, False)
    # Future sales: no check (100 > 25 on hand), no hold, no movement.
    assert _quick_bill(firm, [(pid, 100)]).status_code == 201
    order = _order(firm["h"], firm, [(pid, 60)])
    assert _active_holds(order["id"], pid) == 0
    _deliver(firm, order, {pid: 60}, {pid: 60})

    # History is intact: same on-hand, same ledger, nothing rewritten or deleted.
    assert _on_hand(firm["wh"], pid) == 25
    assert _movements(pid) == before


def test_switch_off_to_on_resumes_normal_stock_rules(firm):
    pid = _product(firm["h"], "Service Kit", tracked=False)
    assert _quick_bill(firm, [(pid, 3)]).status_code == 201
    assert _movements(pid) == []

    _set_tracking(firm["h"], pid, True)
    # Now a stock item: refused with no stock ...
    order = _order(firm["h"], firm, [(pid, 4)], confirm=False)
    r = client.post(f"/orders/{order['id']}/confirm", headers=firm["h"])
    assert r.status_code in (400, 409) and "INSUFFICIENT_STOCK" in r.text
    assert _quick_bill(firm, [(pid, 1)]).status_code == 400
    # ... and held / moved normally once stocked, exactly once each.
    _stock_in(firm["h"], firm["wh"], pid, 10)
    r = client.post(f"/orders/{order['id']}/confirm", headers=firm["h"])
    assert r.status_code == 200, r.text
    assert _active_holds(order["id"], pid) == 4
    _deliver(firm, r.json(), {pid: 4}, {pid: 4})
    assert _on_hand(firm["wh"], pid) == 6
    assert [m for m in _movements(pid) if m[0] == "delivery_out"] == [("delivery_out", -4.0)]


def test_cancelled_order_with_hold_from_before_switch_releases_cleanly(firm):
    pid = _product(firm["h"], "Bolt", tracked=True)
    _stock_in(firm["h"], firm["wh"], pid, 10)
    order = _order(firm["h"], firm, [(pid, 4)])
    assert _active_holds(order["id"], pid) == 4
    _set_tracking(firm["h"], pid, False)
    r = client.patch(f"/orders/{order['id']}/cancel", json={"reason": "test"}, headers=firm["h"])
    assert r.status_code == 200, r.text
    assert _active_holds(order["id"], pid) == 0      # the old hold is freed, not left behind
    assert _on_hand(firm["wh"], pid) == 10           # and on-hand is untouched


# ------------------------------------------------------------------ manual stock paths
def test_manual_vehicle_load_refuses_untracked_product(firm):
    untracked = _product(firm["h"], "Service Kit", tracked=False)
    r = client.post("/vehicle-stock/loading", json={
        "delivery_partner_id": firm["partner_id"], "warehouse_id": firm["wh"],
        "items": [{"product_id": untracked, "loaded_qty": 2}],
    }, headers=firm["h"])
    assert r.status_code == 400 and "Track Inventory off" in r.text
    assert _vehicle_line(firm["partner_id"], untracked) is None


def test_manual_adjustment_still_works_for_untracked_product(firm):
    """Explicit stock operations are unchanged: an admin can still post stock by hand."""
    untracked = _product(firm["h"], "Service Kit", tracked=False)
    _stock_in(firm["h"], firm["wh"], untracked, 7)
    assert _on_hand(firm["wh"], untracked) == 7
    assert len(_movements(untracked)) == 1
