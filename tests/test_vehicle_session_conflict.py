"""A partner's open vehicle run on another vehicle than the one now assigned.

Order create / deliver (no vehicle id sent):
  - an empty run, or one fully delivered with no delivery out, no longer blocks: it is
    closed automatically (approved closure record, all returns 0, no stock moves);
  - a run still holding stock, or with a delivery out, blocks: 409 VEHICLE_SESSION_CONFLICT
    with the blocking session, its date and both vehicle numbers; the old text in message.
Vehicle assignment change: refused while the run the partner loses holds stock or has a
delivery out; a settled one is closed automatically. A run with no items closes through
the normal end-of-day + approval."""
import os
import sys
import uuid
from datetime import datetime, timezone

import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from fastapi.testclient import TestClient  # noqa: E402

from app.core.database import Base, SessionLocal, auto_add_missing_columns, engine  # noqa: E402
from app.core.security import create_access_token, hash_password  # noqa: E402
from app.main import app  # noqa: E402
from app.models import (  # noqa: E402
    Delivery, Organization, OrganizationStatus, Plan, SalesOrder, User, UserRole, Vehicle,
    VehicleLoading, VehicleLoadingClosure, VehicleLoadingItem, WarehouseStock,
)
from app.seed import seed_plans  # noqa: E402
from app.services import org_service, role_service, stock_service  # noqa: E402

Base.metadata.create_all(bind=engine)
auto_add_missing_columns()
with SessionLocal() as _db:
    seed_plans(_db)

client = TestClient(app)
OLD_TEXT = "The active vehicle loading session for this delivery partner belongs to a different vehicle"


@pytest.fixture()
def f() -> dict:
    with SessionLocal() as db:
        org = Organization(name=f"Store {uuid.uuid4().hex[:6]}", email=f"o_{uuid.uuid4().hex[:8]}@example.com")
        org_service.start_trial(db, org)
        org.plan_id = db.query(Plan).filter(Plan.name == "Pro").first().id
        org.status = OrganizationStatus.ACTIVE
        db.add(org)
        db.flush()
        role_service.seed_default_roles(db, org.id)
        admin = User(organization_id=org.id, name="admin", email=f"a_{uuid.uuid4().hex[:10]}@example.com",
                     password_hash=hash_password("Password@123"), role=UserRole.ADMIN, system_role="admin",
                     is_active=True, status="active")
        db.add(admin)
        db.commit()
        org_id = org.id
        ah = {"Authorization": f"Bearer {create_access_token(admin.id, 'admin', org.id)}"}
    partners = []
    for n in range(2):
        email = f"d{n}_{uuid.uuid4().hex[:6]}@example.com"
        r = client.post("/users", json={"name": f"Driver {n}", "email": email, "password": "Password@123",
                                        "role": "delivery_partner"}, headers=ah)
        assert r.status_code == 201, r.text
        login = client.post("/auth/login", json={"email": email, "password": "Password@123"})
        partners.append((r.json()["id"], {"Authorization": f"Bearer {login.json()['tokens']['access_token']}"}))
    vehicles = {}
    for key in ("A", "B", "C"):
        num = f"MH{key}-{uuid.uuid4().hex[:4].upper()}"
        r = client.post("/vehicles", json={"vehicle_number": num, "vehicle_type": "Truck"}, headers=ah)
        assert r.status_code == 201, r.text
        vehicles[key] = (r.json()["id"], num)
    product = client.post("/products", json={"name": f"Rice {uuid.uuid4().hex[:4]}",
                                             "pricing": {"selling_price": 100}, "opening_stock": 50}, headers=ah)
    assert product.status_code == 201, product.text
    # In the first partner's own list (he places the orders): partners order only for their
    # own customers (Sushil, 1229 item 6).
    customer = client.post("/customers", json={"name": f"Rahul {uuid.uuid4().hex[:4]}", "phone": "9876543210",
                                               "assigned_sales_officer_id": partners[0][0]}, headers=ah)
    assert customer.status_code == 201, customer.text
    return {"org": org_id, "ah": ah, "dp": partners[0][0], "ph": partners[0][1], "dp2": partners[1][0],
            "veh": vehicles, "product": product.json()["id"], "customer": customer.json()["id"]}


def _assign(f, key, partner_id):
    r = client.patch(f"/vehicles/{f['veh'][key][0]}", json={"default_driver_id": partner_id}, headers=f["ah"])
    return r


def _run(f, key, loaded=0, delivered=0, partner="dp"):
    """An active run for the partner on vehicle `key` (written directly: an old run)."""
    with SessionLocal() as db:
        wh = stock_service.default_warehouse(db, f["org"])
        run = VehicleLoading(organization_id=f["org"], delivery_partner_id=f[partner], vehicle_id=f["veh"][key][0],
                             warehouse_id=wh.id, date=datetime.now(timezone.utc), status="active", load_status="draft")
        if loaded:
            run.items.append(VehicleLoadingItem(product_id=f["product"], product_name="Rice", loaded_qty=loaded,
                                                delivered_qty=delivered))
        db.add(run)
        db.commit()
        return run.id


def _on_hand(f):
    with SessionLocal() as db:
        return sorted(s.on_hand_quantity for s in db.query(WarehouseStock).filter(WarehouseStock.organization_id == f["org"]))


def _create_and_deliver(f, qty=2):
    body = {"customer_id": f["customer"], "fulfilment_method": "delivery", "delivery_address": "1 MG Road",
            "items": [{"product_id": f["product"], "quantity": qty, "unit_price": 100.0}]}
    return client.post("/orders/create-and-deliver", json=body,
                       headers={**f["ph"], "Idempotency-Key": str(uuid.uuid4())})


def _status(run_id):
    with SessionLocal() as db:
        run = db.get(VehicleLoading, run_id)
        closures = db.query(VehicleLoadingClosure).filter(VehicleLoadingClosure.loading_id == run_id).all()
        return run.status, closures


# ------------------------------------------------------------------ order create / deliver


def test_empty_run_on_old_vehicle_no_longer_blocks(f):
    old = _run(f, "A")                                   # no items at all
    assert _assign(f, "B", f["dp"]).status_code == 200   # settled: closed automatically
    run_status, closures = _status(old)
    assert run_status == "closed"
    assert len(closures) == 1 and closures[0].status == "approved"
    r = _create_and_deliver(f)
    assert r.status_code == 201, r.text


def test_empty_run_closed_by_the_load_itself(f):
    assert _assign(f, "B", f["dp"]).status_code == 200
    old = _run(f, "A")                                   # appears after the vehicle change
    before = _on_hand(f)
    r = _create_and_deliver(f)
    assert r.status_code == 201, r.text
    run_status, closures = _status(old)
    assert run_status == "closed"
    assert [c.status for c in closures] == ["approved"]
    assert closures[0].reviewed_by_id is None and closures[0].items == []
    assert "Closed automatically" in closures[0].review_note
    with SessionLocal() as db:
        new = db.query(VehicleLoading).filter(VehicleLoading.delivery_partner_id == f["dp"],
                                              VehicleLoading.id != old).one()
        assert new.vehicle_id == f["veh"]["B"][0]
    assert _on_hand(f) == [before[0] - 2]                # only the new order's 2 units left


def test_fully_delivered_run_closes_without_moving_stock(f):
    assert _assign(f, "B", f["dp"]).status_code == 200
    old = _run(f, "A", loaded=5, delivered=5)
    before = _on_hand(f)
    r = _create_and_deliver(f)
    assert r.status_code == 201, r.text
    run_status, closures = _status(old)
    assert run_status == "closed"
    assert closures[0].status == "approved"
    assert [i["returned_qty"] for i in closures[0].items] == [0]
    assert _on_hand(f) == [before[0] - 2]                # nothing returned from the old run


def test_run_with_stock_blocks_with_structured_error(f):
    assert _assign(f, "B", f["dp"]).status_code == 200
    old = _run(f, "A", loaded=5, delivered=2)
    before = _on_hand(f)
    with SessionLocal() as db:
        orders_before = db.query(SalesOrder).filter(SalesOrder.organization_id == f["org"]).count()
    r = _create_and_deliver(f)
    assert r.status_code == 409, r.text
    d = r.json()["detail"]
    assert d["code"] == "VEHICLE_SESSION_CONFLICT"
    assert d["message"] == OLD_TEXT
    assert d["blocking_session_id"] == old
    assert len(d["session_date"]) == 10 and d["session_date"][4] == "-"   # YYYY-MM-DD, business day
    assert d["session_vehicle_number"] == f["veh"]["A"][1]
    assert d["expected_vehicle_number"] == f["veh"]["B"][1]
    assert d["remaining_units"] == 3 and d["open_deliveries"] == 0
    assert _status(old)[0] == "active" and _status(old)[1] == []
    assert _on_hand(f) == before
    with SessionLocal() as db:
        assert db.query(SalesOrder).filter(SalesOrder.organization_id == f["org"]).count() == orders_before


def test_run_with_delivery_out_blocks_even_with_nothing_left(f):
    # Partner on vehicle A: create an order and load it (delivery 'loaded', on the run).
    assert _assign(f, "A", f["dp"]).status_code == 200
    r = client.post("/orders", json={"customer_id": f["customer"], "fulfilment_method": "delivery",
                                     "delivery_address": "1 MG Road", "delivery_partner_id": f["dp"],
                                     "items": [{"product_id": f["product"], "quantity": 2, "unit_price": 100.0}]},
                    headers=f["ah"])
    assert r.status_code == 201, r.text
    did = r.json()["delivery_id"]
    with SessionLocal() as db:
        db.get(Delivery, did).status = "ready"
        db.commit()
    assert client.post(f"/deliveries/{did}/load", headers=f["ah"]).status_code == 200
    with SessionLocal() as db:
        run = db.query(VehicleLoading).filter(VehicleLoading.delivery_partner_id == f["dp"]).one()
        for line in run.items:
            line.delivered_qty = line.loaded_qty           # nothing left on the run's lines
        db.commit()
        run_id = run.id
    r = _assign(f, "B", f["dp"])                           # delivery still 'loaded' on A
    assert r.status_code == 409, r.text
    d = r.json()["detail"]
    assert d["code"] == "VEHICLE_SESSION_CONFLICT" and d["blocking_session_id"] == run_id
    assert d["open_deliveries"] == 1 and d["remaining_units"] == 0
    assert run_id in d["message"]
    assert _status(run_id)[0] == "active"


def test_same_vehicle_run_with_stock_is_reused(f):
    assert _assign(f, "B", f["dp"]).status_code == 200
    run = _run(f, "B", loaded=4)
    r = _create_and_deliver(f)
    assert r.status_code == 201, r.text
    with SessionLocal() as db:
        assert db.query(VehicleLoading).filter(VehicleLoading.delivery_partner_id == f["dp"]).count() == 1
        assert db.get(VehicleLoading, run).status == "active"


def test_batch_load_reports_the_code(f):
    assert _assign(f, "B", f["dp"]).status_code == 200
    _run(f, "A", loaded=3)
    r = client.post("/orders", json={"customer_id": f["customer"], "fulfilment_method": "delivery",
                                     "delivery_address": "1 MG Road", "delivery_partner_id": f["dp"],
                                     "items": [{"product_id": f["product"], "quantity": 1, "unit_price": 100.0}]},
                    headers=f["ah"])
    assert r.status_code == 201, r.text
    did = r.json()["delivery_id"]
    with SessionLocal() as db:
        db.get(Delivery, did).status = "ready"
        db.commit()
    single = client.post(f"/deliveries/{did}/load", headers=f["ah"])
    assert single.status_code == 409 and single.json()["detail"]["code"] == "VEHICLE_SESSION_CONFLICT"
    batch = client.post("/deliveries/load-batch", json={"delivery_ids": [did]}, headers=f["ah"])
    assert batch.status_code == 200, batch.text
    row = batch.json()["results"][0]
    assert row["ok"] is False and row["code"] == "VEHICLE_SESSION_CONFLICT" and row["message"] == OLD_TEXT


# ------------------------------------------------------------------ vehicle assignment change


def test_reassign_refused_while_new_partner_run_holds_stock(f):
    old = _run(f, "A", loaded=5)
    r = _assign(f, "B", f["dp"])
    assert r.status_code == 409, r.text
    d = r.json()["detail"]
    assert d["code"] == "VEHICLE_SESSION_CONFLICT" and d["blocking_session_id"] == old
    assert d["expected_vehicle_number"] == f["veh"]["B"][1]
    assert old in d["message"]
    with SessionLocal() as db:
        assert db.get(Vehicle, f["veh"]["B"][0]).default_driver_id is None
    assert _status(old)[0] == "active"


def test_taking_vehicle_off_partner_refused_while_run_holds_stock(f):
    assert _assign(f, "A", f["dp"]).status_code == 200
    old = _run(f, "A", loaded=5)
    r = _assign(f, "A", f["dp2"])
    assert r.status_code == 409, r.text
    assert r.json()["detail"]["blocking_session_id"] == old
    with SessionLocal() as db:
        assert db.get(Vehicle, f["veh"]["A"][0]).default_driver_id == f["dp"]


def test_taking_vehicle_off_partner_closes_settled_run(f):
    assert _assign(f, "A", f["dp"]).status_code == 200
    old = _run(f, "A", loaded=5, delivered=5)
    before = _on_hand(f)
    assert _assign(f, "A", f["dp2"]).status_code == 200
    run_status, closures = _status(old)
    assert run_status == "closed" and closures[0].status == "approved"
    assert _on_hand(f) == before


def test_new_vehicle_for_partner_refused_while_run_holds_stock(f):
    old = _run(f, "A", loaded=2)
    r = client.post("/vehicles", json={"vehicle_number": f"MHN-{uuid.uuid4().hex[:4].upper()}",
                                       "vehicle_type": "Truck", "default_driver_id": f["dp"]}, headers=f["ah"])
    assert r.status_code == 409, r.text
    assert r.json()["detail"]["blocking_session_id"] == old


# ------------------------------------------------------------------ closing a run with no items


def test_empty_run_closes_through_normal_approval(f):
    run = _run(f, "A")
    r = client.post(f"/vehicle-stock/{run}/end-of-day", json={"items": []}, headers=f["ph"])
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "pending_approval"
    r = client.post(f"/vehicle-stock/{run}/closure/approve", json={}, headers=f["ah"])
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "closed"
    h = client.get(f"/vehicle-stock/{run}/closures", headers=f["ah"])
    assert h.status_code == 200 and len(h.json()) == 1 and h.json()[0]["status"] == "approved"


def test_auto_close_keeps_rejected_attempt_in_history(f):
    old = _run(f, "A", loaded=3, delivered=3)
    assert client.post(f"/vehicle-stock/{old}/end-of-day", json={"items": []}, headers=f["ph"]).status_code == 200
    r = client.post(f"/vehicle-stock/{old}/closure/reject", json={"reason": "Count again"}, headers=f["ah"])
    assert r.status_code == 200, r.text
    assert _assign(f, "B", f["dp"]).status_code == 200
    run_status, closures = _status(old)
    assert run_status == "closed"
    assert len(closures) == 1 and closures[0].status == "approved"
    assert [h["rejection_reason"] for h in closures[0].review_history] == ["Count again"]
