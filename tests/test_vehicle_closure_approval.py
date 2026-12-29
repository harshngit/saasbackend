"""Vehicle stock closure with Admin / Accountant approval (G1).

end-of-day = submit (pending_approval, nothing moves in the warehouse); approve = closed +
returned stock into the warehouse, exactly once; reject = active again, resubmittable.
Blank lines are filled with what is left on the vehicle; previous-day runs can be closed;
the field-sales "Partial" status counts only what was delivered, never twice."""

import os
import sys
import uuid
from datetime import datetime, timedelta, timezone

import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from fastapi import HTTPException  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from app.core.database import Base, SessionLocal, engine  # noqa: E402
from app.core.security import create_access_token, hash_password  # noqa: E402
from app.main import app  # noqa: E402
from app.models import (  # noqa: E402
    Customer, DeliveryDayEnd, Organization, Product, Role, SalesOrder, SalesOrderItem, User, Vehicle,
    VehicleLoading, VehicleLoadingClosure, Warehouse,
)
from app.models.enums import UserRole  # noqa: E402
from app.services import entitlement_service, role_service, stock_service, vehicle_closure_service  # noqa: E402

c = TestClient(app)


@pytest.fixture(scope="module", autouse=True)
def _schema():
    Base.metadata.create_all(engine)


@pytest.fixture(autouse=True)
def _no_plan_gates(monkeypatch):
    monkeypatch.setattr(entitlement_service, "check_entitlement", lambda *a, **k: None)
    monkeypatch.setattr(entitlement_service, "check_limit", lambda *a, **k: None)
    monkeypatch.setattr(entitlement_service, "has_entitlement", lambda *a, **k: True)


def _firm():
    tag = uuid.uuid4().hex[:6]
    with SessionLocal() as db:
        org = Organization(name=f"QA-TEST VC {tag}", company_code=f"CMP-{uuid.uuid4().int % 90000 + 10000}")
        db.add(org)
        db.flush()
        role_service.seed_default_roles(db, org.id)
        db.flush()
        roles = {r.name: r for r in db.query(Role).filter(Role.organization_id == org.id)}
        users, h = {}, {}
        for key, sr, legacy, rname in (("admin", "admin", UserRole.ADMIN, None),
                                       ("dp", "staff", UserRole.DELIVERY_PARTNER, "Delivery Partner"),
                                       ("dp2", "staff", UserRole.DELIVERY_PARTNER, "Delivery Partner"),
                                       ("acc", "staff", UserRole.ACCOUNTANT, "Accountant")):
            u = User(email=f"qa.vc.{key}.{uuid.uuid4().hex[:8]}@example.com", name=f"QA-TEST {key} {tag}",
                     organization_id=org.id, system_role=sr, role=legacy,
                     role_id=roles[rname].id if rname else None, password_hash=hash_password("x"), is_active=True)
            db.add(u)
            db.flush()
            users[key] = u.id
            h[key] = {"Authorization": f"Bearer {create_access_token(u.id, sr, org.id)}"}
        wh = Warehouse(organization_id=org.id, name=f"QA-TEST WH {tag}", code=f"W{tag}", is_default=True, is_active=True)
        veh = Vehicle(organization_id=org.id, vehicle_number=f"QA{tag.upper()}", status="active", is_active=True,
                      default_driver_id=users["dp"])
        veh2 = Vehicle(organization_id=org.id, vehicle_number=f"QB{tag.upper()}", status="active", is_active=True,
                       default_driver_id=users["dp2"])
        db.add_all([wh, veh, veh2])
        db.flush()
        prods = {}
        for n in ("A", "B"):
            p = Product(organization_id=org.id, name=f"QA-TEST Prod {n} {tag}", sku=f"QA-{n}-{tag}", price=10)
            db.add(p)
            db.flush()
            stock_service.adjust_on_hand(db, org.id, wh.id, p.id, None, 100, movement_type="opening")
            prods[n] = p.id
        db.commit()
        return {"org": org.id, "u": users, "h": h, "wh": wh.id, "veh": veh.id, "veh2": veh2.id, "p": prods}


@pytest.fixture
def f():
    return _firm()


def _run(f, a=5, b=3, partner="dp", veh="veh", who="admin"):
    items = [{"product_id": f["p"]["A"], "loaded_qty": a}]
    if b:
        items.append({"product_id": f["p"]["B"], "loaded_qty": b})
    r = c.post("/vehicle-stock/loading", headers=f["h"][who],
               json={"delivery_partner_id": f["u"][partner], "vehicle_id": f[veh], "items": items})
    assert r.status_code == 201, r.text
    return r.json()["id"]


def _deliver(run_id, product_id, qty):
    with SessionLocal() as db:
        run = db.get(VehicleLoading, run_id)
        next(i for i in run.items if i.product_id == product_id).delivered_qty = qty
        db.commit()


def _on_hand(f, key):
    with SessionLocal() as db:
        return stock_service.on_hand(db, f["wh"], f["p"][key], None)


def _lines(body):
    return {i["product_id"]: i for i in body["items"]}


def _submit(f, run_id, who="dp", items=None):
    return c.post(f"/vehicle-stock/{run_id}/end-of-day", headers=f["h"][who],
                  json={"items": items or []})


def _approve(f, run_id, who="admin"):
    return c.post(f"/vehicle-stock/{run_id}/closure/approve", headers=f["h"][who], json={})


def _reject(f, run_id, who="admin", reason="Count again"):
    return c.post(f"/vehicle-stock/{run_id}/closure/reject", headers=f["h"][who], json={"reason": reason})


# ------------------------------------------------------------------ submit


def test_matching_quantities_still_wait_for_approval(f):
    run = _run(f, a=5, b=0)
    _deliver(run, f["p"]["A"], 5)                      # loaded = delivered: nothing to return
    before = _on_hand(f, "A")
    r = _submit(f, run)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["status"] == "pending_approval"
    assert body["closure"]["status"] == "pending_approval"
    assert _lines(body)[f["p"]["A"]]["returned_qty"] == 0
    assert _on_hand(f, "A") == before                 # nothing moves before approval
    # Frozen while pending: no extra load, no second submit.
    assert c.post(f"/vehicle-stock/{run}/extra-load", headers=f["h"]["dp"],
                  json={"items": [{"product_id": f["p"]["A"], "quantity": 1}]}).status_code == 400
    r = _submit(f, run)
    assert r.status_code == 409 and r.json()["detail"]["code"] == "CLOSURE_PENDING"


def test_blank_lines_are_filled_and_sent_values_kept(f):
    run = _run(f, a=5, b=3)
    _deliver(run, f["p"]["A"], 2)
    # Old app shape (product_id + returned_qty) for A only; B left out entirely.
    r = _submit(f, run, items=[{"product_id": f["p"]["A"], "returned_qty": 1}])
    assert r.status_code == 200, r.text
    lines = _lines(r.json())
    assert lines[f["p"]["A"]]["returned_qty"] == 1     # the partner's value is kept
    assert lines[f["p"]["B"]]["returned_qty"] == 3     # left out: loaded - delivered
    snap = {i["product_id"]: i for i in r.json()["closure"]["items"]}
    assert snap[f["p"]["A"]]["auto_filled"] is False and snap[f["p"]["B"]]["auto_filled"] is True


def test_null_returned_qty_is_filled_and_too_much_is_refused(f):
    run = _run(f, a=5, b=0)
    _deliver(run, f["p"]["A"], 1)
    r = _submit(f, run, items=[{"product_id": f["p"]["A"], "returned_qty": 9}])
    assert r.status_code == 400 and "cannot exceed" in r.json()["detail"]
    r = c.post(f"/vehicle-stock/{run}/end-of-day", headers=f["h"]["dp"])   # no body at all
    assert r.status_code == 200, r.text
    assert _lines(r.json())[f["p"]["A"]]["returned_qty"] == 4


# ------------------------------------------------------------------ approve


def test_approval_adds_stock_once(f):
    run = _run(f, a=5, b=3)
    _deliver(run, f["p"]["A"], 2)
    a0, b0 = _on_hand(f, "A"), _on_hand(f, "B")
    assert _submit(f, run).status_code == 200
    r = _approve(f, run)
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "closed" and r.json()["closure"]["status"] == "approved"
    assert _on_hand(f, "A") == a0 + 3 and _on_hand(f, "B") == b0 + 3
    again = _approve(f, run)
    assert again.status_code == 409 and again.json()["detail"]["code"] == "CLOSURE_NOT_PENDING"
    assert _on_hand(f, "A") == a0 + 3 and _on_hand(f, "B") == b0 + 3
    assert _reject(f, run).status_code == 409


def test_concurrent_approval_moves_stock_once(f):
    """The loser of a race read the run as pending before the winner committed: the
    conditional UPDATE (pending_approval -> closed) changes no row and nothing moves."""
    run = _run(f, a=4, b=0)
    assert _submit(f, run).status_code == 200
    a0 = _on_hand(f, "A")
    with SessionLocal() as stale_db:
        stale = stale_db.get(VehicleLoading, run)
        assert stale.status == "pending_approval"
        assert _approve(f, run).status_code == 200      # the winner
        with pytest.raises(HTTPException) as exc:
            vehicle_closure_service._move_status(stale_db, stale, "closed")
        assert exc.value.status_code == 409
    assert _on_hand(f, "A") == a0 + 4


def test_accountant_approves_partner_cannot(f):
    run = _run(f, a=3, b=0)
    assert _submit(f, run).status_code == 200
    assert _approve(f, run, who="dp").status_code == 403
    assert _reject(f, run, who="dp").status_code == 403
    assert c.get("/vehicle-stock/closures/pending", headers=f["h"]["dp"]).status_code == 403
    pending = c.get("/vehicle-stock/closures/pending", headers=f["h"]["acc"])
    assert pending.status_code == 200 and [x["id"] for x in pending.json()] == [run]
    r = _approve(f, run, who="acc")
    assert r.status_code == 200 and r.json()["status"] == "closed"
    assert r.json()["closure"]["reviewed_by_id"] == f["u"]["acc"]


# ------------------------------------------------------------------ reject


def test_rejection_reopens_and_allows_resubmission(f):
    run = _run(f, a=5, b=0)
    a0 = _on_hand(f, "A")
    assert _submit(f, run, items=[{"product_id": f["p"]["A"], "returned_qty": 2}]).status_code == 200
    assert c.post(f"/vehicle-stock/{run}/closure/reject", headers=f["h"]["admin"], json={}).status_code == 422
    r = _reject(f, run, reason="Physical count is 5")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["status"] == "active" and _lines(body)[f["p"]["A"]]["returned_qty"] == 0
    assert body["closure"]["status"] == "rejected" and body["closure"]["rejection_reason"] == "Physical count is 5"
    assert _on_hand(f, "A") == a0
    r = _submit(f, run)                                  # corrected: all 5 come back
    assert r.status_code == 200 and r.json()["status"] == "pending_approval"
    assert _approve(f, run).status_code == 200
    assert _on_hand(f, "A") == a0 + 5
    hist = c.get(f"/vehicle-stock/{run}/closures", headers=f["h"]["dp"])
    # One reconciliation record per run: the rejected submission lives in its review_history.
    assert hist.status_code == 200 and [x["status"] for x in hist.json()] == ["approved"]
    assert [h["rejection_reason"] for h in hist.json()[0]["review_history"]] == ["Physical count is 5"]


# ------------------------------------------------------------------ previous days


def _backdate(run_id, days=2):
    with SessionLocal() as db:
        db.get(VehicleLoading, run_id).date = datetime.now(timezone.utc) - timedelta(days=days)
        db.commit()


def test_previous_day_run_closed_by_partner_even_after_todays_day_end(f):
    run = _run(f, a=5, b=0)
    _backdate(run)
    with SessionLocal() as db:   # today's Day-End already submitted: no longer blocks the closure
        from app.services import day_end_service
        db.add(DeliveryDayEnd(organization_id=f["org"], delivery_partner_id=f["u"]["dp"],
                              business_date=day_end_service.today(db, f["org"]), status="submitted"))
        db.commit()
    r = _submit(f, run)
    assert r.status_code == 200 and r.json()["status"] == "pending_approval", r.text
    assert _approve(f, run).status_code == 200


def test_company_admin_lists_and_closes_previous_day_runs(f):
    old = _run(f, a=4, b=0, partner="dp2", veh="veh2")
    _backdate(old, days=3)
    today_run = _run(f, a=2, b=0)
    listed = c.get("/vehicle-stock/previous-days/open", headers=f["h"]["admin"])
    assert listed.status_code == 200
    assert [x["id"] for x in listed.json()] == [old]
    assert c.get("/vehicle-stock/previous-days/open", headers=f["h"]["dp"]).status_code == 403
    a0 = _on_hand(f, "A")
    assert _submit(f, old, who="admin").status_code == 200          # Admin submits for the partner
    still = c.get("/vehicle-stock/previous-days/open", headers=f["h"]["admin"]).json()
    assert [(x["id"], x["status"]) for x in still] == [(old, "pending_approval")]
    assert _approve(f, old).status_code == 200
    assert _on_hand(f, "A") == a0 + 4
    assert c.get("/vehicle-stock/previous-days/open", headers=f["h"]["admin"]).json() == []
    assert today_run  # today's run is not listed


# ------------------------------------------------------------------ existing runs


def test_runs_from_before_the_change_keep_working(f):
    """Old rows: an active run with no closure rows submits normally; a run closed the old
    way (status closed, no closure row) reads with closure = null and cannot be reviewed."""
    old_closed = _run(f, a=1, b=0)
    with SessionLocal() as db:
        db.get(VehicleLoading, old_closed).status = "closed"
        db.commit()
    r = c.get(f"/vehicle-stock/{old_closed}", headers=f["h"]["admin"])
    assert r.status_code == 200 and r.json()["status"] == "closed" and r.json()["closure"] is None
    assert _approve(f, old_closed).status_code == 409
    assert _submit(f, old_closed).status_code == 400
    today = c.get("/vehicle-stock/today", headers=f["h"]["admin"])
    assert today.status_code == 200
    with SessionLocal() as db:
        assert db.query(VehicleLoadingClosure).filter(VehicleLoadingClosure.loading_id == old_closed).count() == 0


# ------------------------------------------------------------------ field-sales Partial


def _vehicle_order(f, qty=4):
    with SessionLocal() as db:
        cust = Customer(organization_id=f["org"], name="QA-TEST Cust")
        db.add(cust)
        db.flush()
        order = SalesOrder(organization_id=f["org"], order_number=f"SO-QA-{uuid.uuid4().hex[:6]}",
                           customer_id=cust.id, source="delivery_vehicle", status="processing",
                           assigned_delivery_partner_id=f["u"]["dp"])
        order.items.append(SalesOrderItem(product_id=f["p"]["A"], product_name="A", quantity=qty, unit_price=10))
        db.add(order)
        db.commit()
        return order.id, order.items[0].id


def _delivered_on_run(run_id, product_id):
    with SessionLocal() as db:
        return next(i for i in db.get(VehicleLoading, run_id).items if i.product_id == product_id).delivered_qty


def _status(f, order_id, body):
    return c.patch(f"/deliveries/{order_id}/status", headers=f["h"]["admin"], json=body)


def test_partial_counts_only_what_was_delivered_and_never_twice(f):
    run = _run(f, a=5, b=0)
    order_id, line_id = _vehicle_order(f, qty=4)
    r = _status(f, order_id, {"status": "Partial", "reason": "Customer took 1"})     # no quantities
    assert r.status_code == 200, r.text
    assert _delivered_on_run(run, f["p"]["A"]) == 0                               # was 4 before the fix
    r = _status(f, order_id, {"status": "Partial", "reason": "1 so far",
                              "items": [{"order_item_id": line_id, "delivered_quantity": 1}]})
    assert r.status_code == 200, r.text
    assert _delivered_on_run(run, f["p"]["A"]) == 1
    r = _status(f, order_id, {"status": "Partial", "reason": "retry",
                              "items": [{"order_item_id": line_id, "delivered_quantity": 1}]})
    assert _delivered_on_run(run, f["p"]["A"]) == 1                               # same total: no change
    assert _status(f, order_id, {"status": "Delivered"}).status_code == 200
    assert _delivered_on_run(run, f["p"]["A"]) == 4                               # 1 + the other 3
    assert _status(f, order_id, {"status": "Delivered"}).status_code == 200
    assert _delivered_on_run(run, f["p"]["A"]) == 4                               # not counted twice
    r = _status(f, order_id, {"status": "Partial", "reason": "x",
                              "items": [{"order_item_id": "nope", "delivered_quantity": 1}]})
    assert r.status_code == 400
