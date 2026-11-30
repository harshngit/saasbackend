"""Admin Vehicle Loading (POST /vehicle-stock/loading, no delivery) and Edit Load
(PATCH /vehicle-stock/{id}/items): warehouse stock moves exactly once and by exactly the
difference, everything is all-or-nothing, closed runs / Day-Ends are refused, quantities
owed to open deliveries are protected, roles and firms stay apart. Two firms, QA data."""

import os
import sys
import uuid
from datetime import date

import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from fastapi.testclient import TestClient  # noqa: E402

from app.core.database import Base, SessionLocal, engine  # noqa: E402
from app.core.security import create_access_token, hash_password  # noqa: E402
from app.main import app  # noqa: E402
from app.models import (  # noqa: E402
    Delivery, DeliveryItem, Organization, Product, Role, StockMovement, User, Vehicle, VehicleLoading, Warehouse,
)
from app.models.delivery_day_end import DeliveryDayEnd  # noqa: E402
from app.models.enums import UserRole  # noqa: E402
from app.services import day_end_service, entitlement_service, role_service, stock_service  # noqa: E402

c = TestClient(app)


@pytest.fixture(scope="module", autouse=True)
def _schema():
    Base.metadata.create_all(engine)


@pytest.fixture(autouse=True)
def _no_plan_gates(monkeypatch):
    monkeypatch.setattr(entitlement_service, "check_entitlement", lambda *a, **k: None)
    monkeypatch.setattr(entitlement_service, "check_limit", lambda *a, **k: None)
    monkeypatch.setattr(entitlement_service, "has_entitlement", lambda *a, **k: True)


def _firm(stock=100):
    tag = uuid.uuid4().hex[:6]
    with SessionLocal() as db:
        org = Organization(name=f"QA-TEST VS {tag}", company_code=f"CMP-{uuid.uuid4().int % 90000 + 10000}")
        db.add(org)
        db.flush()
        role_service.seed_default_roles(db, org.id)
        db.flush()
        roles = {r.name: r for r in db.query(Role).filter(Role.organization_id == org.id)}
        users, h = {}, {}
        for key, sr, legacy, rname in (("admin", "admin", UserRole.ADMIN, None),
                                       ("dp", "staff", UserRole.DELIVERY_PARTNER, "Delivery Partner"),
                                       ("dp2", "staff", UserRole.DELIVERY_PARTNER, "Delivery Partner"),
                                       ("so", "staff", UserRole.SALES_OFFICER, "Sales Officer"),
                                       ("acct", "staff", UserRole.ACCOUNTANT, "Accountant")):
            u = User(email=f"qa.vs.{key}.{uuid.uuid4().hex[:8]}@example.com", name=f"QA-TEST {key} {tag}",
                     organization_id=org.id, system_role=sr, role=legacy,
                     role_id=roles[rname].id if rname else None, password_hash=hash_password("x"), is_active=True)
            db.add(u)
            db.flush()
            users[key] = u.id
            h[key] = {"Authorization": f"Bearer {create_access_token(u.id, sr, org.id)}"}
        wh = Warehouse(organization_id=org.id, name=f"QA-TEST WH {tag}", code=f"W{tag}", is_default=True, is_active=True)
        veh = Vehicle(organization_id=org.id, vehicle_number=f"QA{tag.upper()}", status="active", is_active=True,
                      default_driver_id=users["dp"])
        db.add_all([wh, veh])
        db.flush()
        prods = {}
        for n in ("A", "B", "C"):
            p = Product(organization_id=org.id, name=f"QA-TEST Prod {n} {tag}", sku=f"QA-{n}-{tag}", price=10)
            db.add(p)
            db.flush()
            stock_service.adjust_on_hand(db, org.id, wh.id, p.id, None, stock, movement_type="opening")
            prods[n] = p.id
        tracked = Product(organization_id=org.id, name=f"QA-TEST Serial {tag}", price=10, serial_number_tracking=False,
                          batch_tracking=True)
        db.add(tracked)
        db.flush()
        db.commit()
        return {"org": org.id, "tag": tag, "u": users, "h": h, "wh": wh.id, "veh": veh.id, "p": prods,
                "tracked": tracked.id}


def _on_hand(f, pid):
    with SessionLocal() as db:
        return stock_service.on_hand(db, f["wh"], pid, None)


def _moves(f):
    with SessionLocal() as db:
        return db.query(StockMovement).filter(StockMovement.organization_id == f["org"]).count()


def _load(f, items, who="admin", partner="dp", **extra):
    return c.post("/vehicle-stock/loading", headers=f["h"][who],
                  json={"delivery_partner_id": f["u"][partner], "vehicle_id": f["veh"], "items": items, **extra})


def _edit(f, run, items, who="admin"):
    return c.patch(f"/vehicle-stock/{run}/items", headers=f["h"][who], json={"items": items})


def _line(body, pid):
    return next(i for i in body["items"] if i["product_id"] == pid)


@pytest.fixture
def f():
    return _firm()


# ------------------------------------------------------------------ Admin Vehicle Loading


def test_admin_load_valid_and_duplicate_session(f):
    r = _load(f, [{"product_id": f["p"]["A"], "loaded_qty": 10}, {"product_id": f["p"]["B"], "loaded_qty": 4}])
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["status"] == "active" and body["vehicle_id"] == f["veh"]
    assert _line(body, f["p"]["A"])["loaded_qty"] == 10 and _on_hand(f, f["p"]["A"]) == 90
    assert _on_hand(f, f["p"]["B"]) == 96
    moves = _moves(f)
    again = _load(f, [{"product_id": f["p"]["A"], "loaded_qty": 10}])            # second run for same partner
    assert again.status_code == 400 and _on_hand(f, f["p"]["A"]) == 90 and _moves(f) == moves


def test_admin_load_uses_partner_vehicle_when_none_given(f):
    r = c.post("/vehicle-stock/loading", headers=f["h"]["admin"],
               json={"delivery_partner_id": f["u"]["dp"], "items": [{"product_id": f["p"]["A"], "loaded_qty": 1}]})
    assert r.status_code == 201, r.text
    assert r.json()["vehicle_id"] == f["veh"]


def test_admin_load_rejections_change_nothing(f):
    g = _firm()
    before = (_on_hand(f, f["p"]["A"]), _moves(f))
    cases = [
        ([{"product_id": f["p"]["A"], "loaded_qty": 101}], "admin", "dp", {}, 400),            # insufficient
        ([{"product_id": str(uuid.uuid4()), "loaded_qty": 1}], "admin", "dp", {}, 400),        # invalid product
        ([{"product_id": g["p"]["A"], "loaded_qty": 1}], "admin", "dp", {}, 400),              # other firm's product
        ([{"product_id": f["p"]["A"], "loaded_qty": 0}], "admin", "dp", {}, 422),              # zero
        ([{"product_id": f["p"]["A"], "loaded_qty": -3}], "admin", "dp", {}, 422),             # negative
        ([{"product_id": f["p"]["A"], "loaded_qty": 1.5}], "admin", "dp", {}, 422),            # decimal
        ([{"product_id": f["p"]["A"], "loaded_qty": 2}, {"product_id": f["p"]["A"], "loaded_qty": 3}],
         "admin", "dp", {}, 400),                                                              # same product twice
        ([{"product_id": f["p"]["A"], "loaded_qty": 1}], "admin", "so", {}, 400),              # not a delivery partner
        ([{"product_id": f["p"]["A"], "loaded_qty": 1}], "admin", "dp", {"vehicle_id": g["veh"]}, 400),  # other firm's vehicle
        ([{"product_id": f["p"]["A"], "loaded_qty": 1}], "so", "dp", {}, 403),                 # Sales Officer
        ([{"product_id": f["p"]["A"], "loaded_qty": 1}], "acct", "dp", {}, 403),               # Accountant
        ([{"product_id": f["p"]["A"], "loaded_qty": 1}], "dp2", "dp", {}, 403),                # another partner's van
    ]
    for items, who, partner, extra, code in cases:
        r = _load(f, items, who=who, partner=partner, **extra)
        assert r.status_code == code, (items, who, partner, extra, r.status_code, r.text)
    other_firm_partner = c.post("/vehicle-stock/loading", headers=f["h"]["admin"],
                                json={"delivery_partner_id": g["u"]["dp"], "items": [{"product_id": f["p"]["A"], "loaded_qty": 1}]})
    assert other_firm_partner.status_code == 400
    assert (_on_hand(f, f["p"]["A"]), _moves(f)) == before
    with SessionLocal() as db:
        assert db.query(VehicleLoading).filter(VehicleLoading.organization_id == f["org"]).count() == 0


def _close_day(f, partner="dp", status_="submitted"):
    from datetime import datetime, timezone
    with SessionLocal() as db:
        bdate = day_end_service.business_date_of(db, f["org"], datetime.now(timezone.utc))
        db.add(DeliveryDayEnd(organization_id=f["org"], delivery_partner_id=f["u"][partner],
                              business_date=bdate, status=status_))
        db.commit()


def test_admin_load_day_end_closed(f):
    _close_day(f)
    before = (_on_hand(f, f["p"]["A"]), _moves(f))
    r = _load(f, [{"product_id": f["p"]["A"], "loaded_qty": 1}])
    assert r.status_code == 409 and r.json()["detail"]["code"] == "DAY_END_CLOSED"
    assert (_on_hand(f, f["p"]["A"]), _moves(f)) == before


# ------------------------------------------------------------------ Edit Load


def _run(f, a=10, b=8):
    r = _load(f, [{"product_id": f["p"]["A"], "loaded_qty": a}, {"product_id": f["p"]["B"], "loaded_qty": b}])
    assert r.status_code == 201, r.text
    return r.json()["id"]


def test_edit_decrease_increase_unchanged_and_multi(f):
    run = _run(f)                                                    # A 10, B 8 -> wh A 90, B 92
    m0 = _moves(f)
    r = _edit(f, run, [{"product_id": f["p"]["A"], "quantity": 8},     # -2 back
                       {"product_id": f["p"]["B"], "quantity": 10},    # +2 out
                       {"product_id": f["p"]["C"], "quantity": 3}])    # new line +3
    assert r.status_code == 200, r.text
    body = r.json()
    a, b, cc = _line(body, f["p"]["A"]), _line(body, f["p"]["B"]), _line(body, f["p"]["C"])
    assert a["loaded_qty"] + a["extra_qty"] == 8 and b["loaded_qty"] + b["extra_qty"] == 10
    assert cc["loaded_qty"] + cc["extra_qty"] == 3
    assert _on_hand(f, f["p"]["A"]) == 92 and _on_hand(f, f["p"]["B"]) == 90 and _on_hand(f, f["p"]["C"]) == 97
    assert _moves(f) == m0 + 3                                       # one movement per changed line
    assert len(body["items"]) == 3                                   # no duplicate rows
    m1 = _moves(f)
    same = _edit(f, run, [{"product_id": f["p"]["A"], "quantity": 8}, {"product_id": f["p"]["B"], "quantity": 10}])
    assert same.status_code == 200 and _moves(f) == m1 and _on_hand(f, f["p"]["A"]) == 92   # retry: no movement
    back = _edit(f, run, [{"product_id": f["p"]["B"], "quantity": 8}])  # takes the extra off first
    assert back.status_code == 200
    bl = _line(back.json(), f["p"]["B"])
    assert (bl["loaded_qty"], bl["extra_qty"]) == (8, 0) and _on_hand(f, f["p"]["B"]) == 92
    zero = _edit(f, run, [{"product_id": f["p"]["C"], "quantity": 0}])     # zero: all back, line kept
    assert zero.status_code == 200 and _on_hand(f, f["p"]["C"]) == 100
    zl = _line(zero.json(), f["p"]["C"])
    assert zl["loaded_qty"] + zl["extra_qty"] == 0


def test_edit_all_or_nothing_and_validation(f):
    g = _firm()
    run = _run(f)
    before = (_on_hand(f, f["p"]["A"]), _on_hand(f, f["p"]["B"]), _moves(f))
    bad = [
        ([{"product_id": f["p"]["A"], "quantity": 5}, {"product_id": f["p"]["B"], "quantity": 500}], 400),  # insufficient
        ([{"product_id": f["p"]["A"], "quantity": -1}], 422),
        ([{"product_id": f["p"]["A"], "quantity": 7.5}], 422),
        ([{"product_id": f["p"]["A"], "quantity": "7"}], 422),
        ([{"product_id": str(uuid.uuid4()), "quantity": 1}], 400),
        ([{"product_id": g["p"]["A"], "quantity": 1}], 400),
        ([{"product_id": f["p"]["A"], "quantity": 5}, {"product_id": f["p"]["A"], "quantity": 6}], 400),
        ([], 422),
    ]
    for items, code in bad:
        r = _edit(f, run, items)
        assert r.status_code == code, (items, r.status_code, r.text)
    assert (_on_hand(f, f["p"]["A"]), _on_hand(f, f["p"]["B"]), _moves(f)) == before
    detail = c.get(f"/vehicle-stock/{run}", headers=f["h"]["admin"]).json()
    assert _line(detail, f["p"]["A"])["loaded_qty"] == 10 and _line(detail, f["p"]["B"])["loaded_qty"] == 8


def test_edit_permissions_and_tenancy(f):
    g = _firm()
    run = _run(f)
    item = [{"product_id": f["p"]["A"], "quantity": 9}]
    assert _edit(f, run, item, who="so").status_code == 403
    assert _edit(f, run, item, who="acct").status_code == 403
    assert _edit(f, run, item, who="dp2").status_code == 404                  # another partner's run
    assert c.patch(f"/vehicle-stock/{run}/items", headers=g["h"]["admin"], json={"items": item}).status_code == 404
    assert _on_hand(f, f["p"]["A"]) == 90
    own = _edit(f, run, item, who="dp")                                     # partner's own run: vehicle_stock:edit
    assert own.status_code == 200 and _on_hand(f, f["p"]["A"]) == 91


def test_edit_closed_run_and_day_end(f):
    run = _run(f)
    _close_day(f)
    before = (_on_hand(f, f["p"]["A"]), _moves(f))
    r = _edit(f, run, [{"product_id": f["p"]["A"], "quantity": 5}])
    assert r.status_code == 409 and r.json()["detail"]["code"] == "DAY_END_CLOSED"
    assert (_on_hand(f, f["p"]["A"]), _moves(f)) == before

    g = _firm()
    run2 = _run(g)
    assert c.post(f"/vehicle-stock/{run2}/end-of-day", headers=g["h"]["admin"],
                  json={"items": [{"product_id": g["p"]["A"], "returned_qty": 10}]}).status_code == 200
    before = (_on_hand(g, g["p"]["A"]), _moves(g))
    r = _edit(g, run2, [{"product_id": g["p"]["A"], "quantity": 5}])
    assert r.status_code == 409 and r.json()["detail"]["code"] == "LOADING_SESSION_CLOSED"
    assert (_on_hand(g, g["p"]["A"]), _moves(g)) == before


def test_edit_protects_open_deliveries_and_delivered(f):
    run = _run(f)
    with SessionLocal() as db:                  # an in-transit delivery owes 6 of A; 1 of A already delivered
        d = Delivery(organization_id=f["org"], delivery_note_number=f"DN-QA-{f['tag']}", status="in_transit",
                     delivery_partner_id=f["u"]["dp"], vehicle_id=f["veh"], warehouse_id=f["wh"])
        db.add(d)
        db.flush()
        db.add(DeliveryItem(delivery_id=d.id, product_id=f["p"]["A"], product_name="A", planned_quantity=7,
                            loaded_quantity=7, delivered_quantity=1))
        line = db.query(VehicleLoading).get(run).items
        next(i for i in line if i.product_id == f["p"]["A"]).delivered_qty = 1
        db.commit()
    before = (_on_hand(f, f["p"]["A"]), _moves(f))
    r = _edit(f, run, [{"product_id": f["p"]["A"], "quantity": 6}])   # needs 1 delivered + 6 owed = 7
    assert r.status_code == 409, r.text
    assert r.json()["detail"]["code"] == "LOAD_BELOW_COMMITTED" and r.json()["detail"]["minimum_quantity"] == 7
    assert (_on_hand(f, f["p"]["A"]), _moves(f)) == before
    ok = _edit(f, run, [{"product_id": f["p"]["A"], "quantity": 7}])
    assert ok.status_code == 200 and _on_hand(f, f["p"]["A"]) == 93
    with SessionLocal() as db:                  # once delivered, its units no longer count as owed
        d = db.query(Delivery).filter(Delivery.delivery_note_number == f"DN-QA-{f['tag']}").one()
        d.status = "delivered"
        db.commit()
    assert _edit(f, run, [{"product_id": f["p"]["A"], "quantity": 1}]).status_code == 200


def test_edit_tracked_product_reduction_refused(f):
    with SessionLocal() as db:
        run = VehicleLoading(organization_id=f["org"], delivery_partner_id=f["u"]["dp"], vehicle_id=f["veh"],
                             warehouse_id=f["wh"], status="active")
        from app.models import VehicleLoadingItem
        run.items.append(VehicleLoadingItem(product_id=f["tracked"], product_name="T", loaded_qty=5, extra_qty=0,
                                            returned_qty=0, delivered_qty=0))
        db.add(run)
        db.commit()
        run_id = run.id
    m = _moves(f)
    r = _edit(f, run_id, [{"product_id": f["tracked"], "quantity": 3}])
    assert r.status_code == 409 and r.json()["detail"]["code"] == "TRACKED_PRODUCT_REDUCTION"
    assert _moves(f) == m


def test_today_list_keeps_old_active_runs(f):
    from datetime import datetime, timedelta, timezone
    run = _run(f)
    with SessionLocal() as db:
        db.get(VehicleLoading, run).date = datetime.now(timezone.utc) - timedelta(days=6)
        db.commit()
    rows = c.get("/vehicle-stock/today", headers=f["h"]["admin"]).json()
    assert [r["id"] for r in rows] == [run]       # documented: active runs of any day + today's runs
    assert date.fromisoformat(rows[0]["date"][:10]) < date.today()
