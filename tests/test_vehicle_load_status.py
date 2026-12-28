"""Vehicle load status (draft / pending / confirmed), POST /vehicle-stock/{id}/confirm, and
session_date / carried_over. All additions: the existing flow is unchanged (end of day
works without a confirm, old runs are never closed automatically). QA data, two firms."""

import os
import sys
import uuid
from datetime import datetime, timedelta, timezone

import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from fastapi.testclient import TestClient  # noqa: E402

from app.core.database import Base, SessionLocal, engine  # noqa: E402
from app.core.security import create_access_token, hash_password  # noqa: E402
from app.main import app  # noqa: E402
from app.models import (  # noqa: E402
    Delivery, DeliveryItem, Organization, Product, Role, User, Vehicle, VehicleLoading, Warehouse,
)
from app.models.enums import UserRole  # noqa: E402
from app.services import entitlement_service, role_service, stock_service  # noqa: E402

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
        org = Organization(name=f"QA-TEST LS {tag}", company_code=f"CMP-{uuid.uuid4().int % 90000 + 10000}")
        db.add(org)
        db.flush()
        role_service.seed_default_roles(db, org.id)
        db.flush()
        roles = {r.name: r for r in db.query(Role).filter(Role.organization_id == org.id)}
        users, h = {}, {}
        for key, sr, legacy, rname in (("admin", "admin", UserRole.ADMIN, None),
                                       ("dp", "staff", UserRole.DELIVERY_PARTNER, "Delivery Partner"),
                                       ("dp2", "staff", UserRole.DELIVERY_PARTNER, "Delivery Partner")):
            u = User(email=f"qa.ls.{key}.{uuid.uuid4().hex[:8]}@example.com", name=f"QA-TEST {key} {tag}",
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
        return {"org": org.id, "tag": tag, "u": users, "h": h, "wh": wh.id, "veh": veh.id, "veh2": veh2.id,
                "p": prods}


@pytest.fixture
def f():
    return _firm()


def _load(f, qty=5, who="dp", partner="dp", veh="veh"):
    return c.post("/vehicle-stock/loading", headers=f["h"][who],
                  json={"delivery_partner_id": f["u"][partner], "vehicle_id": f[veh],
                        "items": [{"product_id": f["p"]["A"], "loaded_qty": qty}]})


def _run(f, **kw):
    r = _load(f, **kw)
    assert r.status_code == 201, r.text
    return r.json()


def _confirm(f, run_id, who="dp"):
    return c.post(f"/vehicle-stock/{run_id}/confirm", headers=f["h"][who])


def _eod(f, run_id, who="dp", returned=0):
    return c.post(f"/vehicle-stock/{run_id}/end-of-day", headers=f["h"][who],
                  json={"items": [{"product_id": f["p"]["A"], "returned_qty": returned}]})


def _backdate(run_id, days=2, delivered=None):
    with SessionLocal() as db:
        run = db.get(VehicleLoading, run_id)
        run.date = datetime.now(timezone.utc) - timedelta(days=days)
        if delivered is not None:
            run.items[0].delivered_qty = delivered
        db.commit()


def _status(run_id):
    with SessionLocal() as db:
        run = db.get(VehicleLoading, run_id)
        return run.status, run.load_status


# ------------------------------------------------------------------ 1. load status


def test_new_load_is_draft_and_confirm_makes_it_confirmed(f):
    run = _run(f)
    assert run["load_status"] == "draft" and run["status"] == "active"
    assert run["carried_over"] is False and run["session_date"]
    r = _confirm(f, run["id"])
    assert r.status_code == 200, r.text
    assert r.json()["load_status"] == "confirmed"
    again = _confirm(f, run["id"])                       # idempotent
    assert again.status_code == 200 and again.json()["load_status"] == "confirmed"


def test_extra_load_and_edit_set_pending_then_confirm(f):
    run = _run(f)
    assert _confirm(f, run["id"]).status_code == 200
    r = c.post(f"/vehicle-stock/{run['id']}/extra-load", headers=f["h"]["dp"],
               json={"items": [{"product_id": f["p"]["B"], "quantity": 2}]})
    assert r.status_code == 200, r.text
    assert r.json()["load_status"] == "pending"
    assert _confirm(f, run["id"]).json()["load_status"] == "confirmed"
    e = c.patch(f"/vehicle-stock/{run['id']}/items", headers=f["h"]["dp"],
                json={"items": [{"product_id": f["p"]["A"], "quantity": 4}]})
    assert e.status_code == 200, e.text
    assert e.json()["load_status"] == "pending"
    same = c.patch(f"/vehicle-stock/{run['id']}/items", headers=f["h"]["dp"],      # no change: stays pending
                   json={"items": [{"product_id": f["p"]["A"], "quantity": 4}]})
    assert same.json()["load_status"] == "pending"


def test_extra_load_on_draft_stays_draft(f):
    run = _run(f)
    r = c.post(f"/vehicle-stock/{run['id']}/extra-load", headers=f["h"]["dp"],
               json={"items": [{"product_id": f["p"]["B"], "quantity": 1}]})
    assert r.json()["load_status"] == "draft"


def test_load_status_returned_by_every_read(f):
    run = _run(f)
    rid = run["id"]
    cur = c.get(f"/vehicle-stock/current/{f['u']['dp']}", headers=f["h"]["dp"]).json()
    one = c.get(f"/vehicle-stock/{rid}", headers=f["h"]["dp"]).json()
    lst = c.get("/vehicle-stock", headers=f["h"]["admin"]).json()["items"]
    today = c.get("/vehicle-stock/today", headers=f["h"]["admin"]).json()
    hist = c.get("/vehicle-stock/history", headers=f["h"]["admin"]).json()["items"]
    assert cur["load_status"] == one["load_status"] == "draft"
    for rows in (lst, today, hist):
        row = next(x for x in rows if x["id"] == rid)
        assert row["load_status"] == "draft" and row["carried_over"] is False and row["session_date"]


def test_confirm_rules(f):
    run = _run(f)
    assert _confirm(f, run["id"], who="dp2").status_code == 404           # another partner
    assert _confirm(f, run["id"], who="admin").status_code == 200         # admin may confirm
    other = _firm()
    assert c.post(f"/vehicle-stock/{run['id']}/confirm", headers=other["h"]["admin"]).status_code == 404
    assert _eod(f, run["id"]).status_code == 200
    closed = _confirm(f, run["id"])
    assert closed.status_code == 409 and closed.json()["detail"]["code"] == "LOADING_SESSION_CLOSED"


def test_confirm_refused_when_nothing_loaded(f):
    run = _run(f)
    c.patch(f"/vehicle-stock/{run['id']}/items", headers=f["h"]["dp"],
            json={"items": [{"product_id": f["p"]["A"], "quantity": 0}]})
    r = _confirm(f, run["id"])
    assert r.status_code == 409 and r.json()["detail"]["code"] == "LOAD_EMPTY"


def test_delivery_load_new_run_is_draft_and_adding_to_confirmed_run_sets_pending(f):
    def delivery(n):
        with SessionLocal() as db:
            d = Delivery(organization_id=f["org"], delivery_note_number=f"DN-QA-{f['tag']}-{n}", status="ready",
                         delivery_partner_id=f["u"]["dp"], vehicle_id=f["veh"], warehouse_id=f["wh"])
            db.add(d)
            db.flush()
            db.add(DeliveryItem(delivery_id=d.id, product_id=f["p"]["A"], product_name="A", planned_quantity=3,
                                loaded_quantity=0, delivered_quantity=0))
            db.commit()
            return d.id

    r = c.post("/vehicle-stock/loading", headers=f["h"]["dp"], json={"delivery_id": delivery(1), "items": []})
    assert r.status_code == 201, r.text
    assert r.json()["load_status"] == "draft"
    run_id = r.json()["loading_id"]
    assert _confirm(f, run_id).status_code == 200
    r2 = c.post("/vehicle-stock/loading", headers=f["h"]["dp"], json={"delivery_id": delivery(2), "items": []})
    assert r2.status_code == 201, r2.text
    assert r2.json()["loading_id"] == run_id and r2.json()["load_status"] == "pending"


# ------------------------------------------------------------------ existing flow unchanged


def test_end_of_day_still_works_without_confirm(f):
    run = _run(f)
    assert run["load_status"] == "draft"
    ok = _eod(f, run["id"], returned=5)
    assert ok.status_code == 200, ok.text
    # End of day submits the run; it closes (stock back) when an Admin approves (G1).
    assert ok.json()["status"] == "pending_approval"
    with SessionLocal() as db:
        assert stock_service.on_hand(db, f["wh"], f["p"]["A"], None) == 95
    approved = c.post(f"/vehicle-stock/{run['id']}/closure/approve", headers=f["h"]["admin"], json={})
    assert approved.status_code == 200 and approved.json()["status"] == "closed"
    with SessionLocal() as db:
        assert stock_service.on_hand(db, f["wh"], f["p"]["A"], None) == 100


def test_end_of_day_on_pending_still_works(f):
    run = _run(f)
    _confirm(f, run["id"])
    c.post(f"/vehicle-stock/{run['id']}/extra-load", headers=f["h"]["dp"],
           json={"items": [{"product_id": f["p"]["A"], "quantity": 1}]})
    assert _status(run["id"]) == ("active", "pending")
    assert _eod(f, run["id"], returned=6).status_code == 200


def test_reconcile_unchanged(f):
    run = _run(f)
    r = c.post(f"/vehicle-stock/{run['id']}/reconcile", headers=f["h"]["dp"],
               json={"items": [{"product_id": f["p"]["A"], "physical_qty": 5}]})
    assert r.status_code == 201, r.text


def test_old_run_stays_open_and_is_marked_carried_over(f):
    run = _run(f)
    _backdate(run["id"], delivered=5)                                   # nothing left, still not closed
    cur = c.get(f"/vehicle-stock/current/{f['u']['dp']}", headers=f["h"]["dp"])
    assert cur.status_code == 200 and cur.json()["id"] == run["id"]
    assert cur.json()["carried_over"] is True
    today = c.get("/vehicle-stock/today", headers=f["h"]["admin"]).json()
    assert next(x for x in today if x["id"] == run["id"])["carried_over"] is True
    assert _load(f).status_code == 400                                  # same rule as before
    assert _status(run["id"])[0] == "active"
