"""G5: compatibility fields for the Flutter app (all additive).

1. Vehicle runs: top-level approval_status ("" | pending | approved | rejected) and
   rejection_reason on current/{partner}, the list, the single route and the table rows;
   current/{partner} returns a run waiting for approval; GET /vehicle-stock?status=open.
2. Closure snapshot: remaining / held for open deliveries / expected return / left on vehicle.
3. Attendance: GET /attendance?date=, user_name, PATCH refuses a future or other-day
   logout (422), working_minutes.
4. /users/{id}/overview attendance also under office_check_in / final_check_out.
5. Customer list rows carry customer_category (= category).
6. Collections: attachments[] (payment proof + the linked delivery's proof), with
   payment_proof_url unchanged.
"""
import os
import sys
import uuid
from datetime import datetime, timedelta, timezone

import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from fastapi.testclient import TestClient  # noqa: E402

from app.core import business_time  # noqa: E402
from app.core.config import settings  # noqa: E402
from app.core.database import Base, SessionLocal, engine  # noqa: E402
from app.core.security import create_access_token, hash_password  # noqa: E402
from app.main import app  # noqa: E402
from app.models import (  # noqa: E402
    Customer, Delivery, DeliveryCollection, Organization, Product, Role, User, Vehicle, Warehouse,
)
from app.models.enums import UserRole  # noqa: E402
from app.routers import attendance as attendance_router  # noqa: E402
from app.services import entitlement_service, role_service, stock_service, vehicle_closure_service  # noqa: E402

c = TestClient(app)
BASE = "https://api.example.test"
FILE_A = "3f2b8c1e-0000-4000-8000-0000000000a1"
FILE_B = "3f2b8c1e-0000-4000-8000-0000000000b2"
FILE_S = "3f2b8c1e-0000-4000-8000-0000000000c3"


@pytest.fixture(scope="module", autouse=True)
def _schema():
    Base.metadata.create_all(engine)


@pytest.fixture(autouse=True)
def _gates(monkeypatch):
    monkeypatch.setattr(entitlement_service, "check_entitlement", lambda *a, **k: None)
    monkeypatch.setattr(entitlement_service, "check_limit", lambda *a, **k: None)
    monkeypatch.setattr(entitlement_service, "has_entitlement", lambda *a, **k: True)
    monkeypatch.setattr(settings, "public_base_url", BASE)


def _firm():
    tag = uuid.uuid4().hex[:6]
    with SessionLocal() as db:
        org = Organization(name=f"QA-TEST G5 {tag}", company_code=f"CMP-{uuid.uuid4().int % 90000 + 10000}")
        db.add(org)
        db.flush()
        role_service.seed_default_roles(db, org.id)
        db.flush()
        roles = {r.name: r for r in db.query(Role).filter(Role.organization_id == org.id)}
        users, h = {}, {}
        for key, sr, legacy, rname in (("admin", "admin", UserRole.ADMIN, None),
                                       ("dp", "staff", UserRole.DELIVERY_PARTNER, "Delivery Partner")):
            u = User(email=f"qa.g5.{key}.{uuid.uuid4().hex[:8]}@example.com", name=f"QA-TEST {key} {tag}",
                     organization_id=org.id, system_role=sr, role=legacy,
                     role_id=roles[rname].id if rname else None, password_hash=hash_password("x"), is_active=True)
            db.add(u)
            db.flush()
            users[key] = u.id
            h[key] = {"Authorization": f"Bearer {create_access_token(u.id, sr, org.id)}"}
        wh = Warehouse(organization_id=org.id, name=f"QA-TEST WH {tag}", code=f"W{tag}", is_default=True, is_active=True)
        veh = Vehicle(organization_id=org.id, vehicle_number=f"QG{tag.upper()}", status="active", is_active=True,
                      default_driver_id=users["dp"])
        db.add_all([wh, veh])
        db.flush()
        p = Product(organization_id=org.id, name=f"QA-TEST Prod {tag}", sku=f"QA-G5-{tag}", price=10)
        db.add(p)
        db.flush()
        stock_service.adjust_on_hand(db, org.id, wh.id, p.id, None, 100, movement_type="opening")
        db.commit()
        return {"org": org.id, "u": users, "h": h, "wh": wh.id, "veh": veh.id, "p": p.id, "tag": tag}


@pytest.fixture
def f():
    return _firm()


def _run(f, qty=5):
    r = c.post("/vehicle-stock/loading", headers=f["h"]["admin"],
               json={"delivery_partner_id": f["u"]["dp"], "vehicle_id": f["veh"],
                     "items": [{"product_id": f["p"], "loaded_qty": qty}]})
    assert r.status_code == 201, r.text
    return r.json()["id"]


def _submit(f, run_id, items=None):
    r = c.post(f"/vehicle-stock/{run_id}/end-of-day", headers=f["h"]["dp"], json={"items": items or []})
    assert r.status_code == 200, r.text
    return r.json()


def _list(f, **params):
    r = c.get("/vehicle-stock", headers=f["h"]["admin"], params={"page_size": 100, **params})
    assert r.status_code == 200, r.text
    return {row["id"]: row for row in r.json()["items"]}


def _current(f):
    return c.get(f"/vehicle-stock/current/{f['u']['dp']}", headers=f["h"]["dp"])


# ------------------------------------------------------------------ 1. approval_status


def test_new_run_has_empty_approval_status(f):
    run = _run(f)
    body = _current(f).json()
    assert body["id"] == run and body["status"] == "active"
    assert body["approval_status"] == "" and body["rejection_reason"] is None
    assert body["closure"] is None


def test_pending_run_everywhere_and_status_open(f):
    run = _run(f)
    body = _submit(f, run)
    assert body["status"] == "pending_approval"            # unchanged status value
    assert body["closure"]["status"] == "pending_approval"  # unchanged closure object
    assert body["approval_status"] == "pending" and body["rejection_reason"] is None

    cur = _current(f)                                       # was 404 before G5
    assert cur.status_code == 200, cur.text
    assert cur.json()["id"] == run and cur.json()["approval_status"] == "pending"

    assert _list(f)[run]["approval_status"] == "pending"
    assert run in _list(f, status="open")
    assert run not in _list(f, status="active")             # status=active stays exact
    assert run in _list(f, status="pending_approval")

    one = c.get(f"/vehicle-stock/{run}", headers=f["h"]["admin"]).json()
    assert one["approval_status"] == "pending"
    row = _list(f)[run]
    assert row["session_date"] and row["delivery_partner_id"] == f["u"]["dp"]
    assert row["items"][0]["product_name"].startswith("QA-TEST Prod")

    today = {r["id"]: r for r in c.get("/vehicle-stock/today", headers=f["h"]["admin"]).json()}
    assert today[run]["approval_status"] == "pending"
    hist = c.get("/vehicle-stock/history", headers=f["h"]["admin"], params={"page_size": 100}).json()["items"]
    assert {r["id"]: r for r in hist}[run]["approval_status"] == "pending"


def test_status_open_also_lists_active_runs_of_earlier_days(f):
    run = _run(f)
    with SessionLocal() as db:
        from app.models import VehicleLoading
        db.get(VehicleLoading, run).date = datetime.now(timezone.utc) - timedelta(days=3)
        db.commit()
    rows = _list(f, status="open")
    assert run in rows and rows[run]["carried_over"] is True


def test_rejected_run_shows_reason(f):
    run = _run(f)
    _submit(f, run)
    r = c.post(f"/vehicle-stock/{run}/closure/reject", headers=f["h"]["admin"], json={"reason": "Count again"})
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "active"
    assert r.json()["approval_status"] == "rejected" and r.json()["rejection_reason"] == "Count again"
    cur = _current(f).json()
    assert cur["approval_status"] == "rejected" and cur["rejection_reason"] == "Count again"
    assert _list(f, status="active")[run]["rejection_reason"] == "Count again"
    # Submitted again: pending, the old reason is no longer reported at the top level.
    again = _submit(f, run)
    assert again["approval_status"] == "pending" and again["rejection_reason"] is None


def test_approved_run(f):
    run = _run(f)
    _submit(f, run)
    r = c.post(f"/vehicle-stock/{run}/closure/approve", headers=f["h"]["admin"], json={})
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "closed" and r.json()["approval_status"] == "approved"
    assert _current(f).status_code == 404                  # no open run left
    assert run not in _list(f, status="open")
    assert _list(f, status="closed")[run]["approval_status"] == "approved"


# ------------------------------------------------------------------ 2. closure snapshot


def test_closure_snapshot_explains_zero_return(f, monkeypatch):
    run = _run(f, qty=10)
    with SessionLocal() as db:
        from app.models import VehicleLoading
        db.get(VehicleLoading, run).items[0].delivered_qty = 3
        db.commit()
    # 4 units still loaded for the partner's deliveries that are out (loaded / in transit).
    monkeypatch.setattr(vehicle_closure_service, "_out_for_deliveries", lambda db, o, p: {(f["p"], None): 4})
    body = _submit(f, run)
    line = body["closure"]["items"][0]
    assert line["loaded_qty"] == 10 and line["delivered_qty"] == 3
    assert line["remaining_qty"] == 7
    assert line["held_for_open_deliveries_qty"] == 4
    assert line["expected_return_qty"] == 3
    assert line["returned_qty"] == 3 and line["auto_filled"] is True
    assert line["left_on_vehicle_qty"] == 4
    pending = c.get("/vehicle-stock/closures/pending", headers=f["h"]["admin"]).json()
    assert next(r for r in pending if r["id"] == run)["closure"]["items"][0]["held_for_open_deliveries_qty"] == 4


def test_closure_snapshot_returned_zero_by_hand(f):
    run = _run(f, qty=5)
    body = _submit(f, run, items=[{"product_id": f["p"], "returned_qty": 0}])
    line = body["closure"]["items"][0]
    assert line["returned_qty"] == 0 and line["auto_filled"] is False
    assert line["remaining_qty"] == 5 and line["expected_return_qty"] == 5
    assert line["held_for_open_deliveries_qty"] == 0 and line["left_on_vehicle_qty"] == 5


def test_old_snapshot_without_new_figures_still_reads(f):
    run = _run(f, qty=5)
    _submit(f, run)
    from app.models import VehicleLoadingClosure
    with SessionLocal() as db:
        cl = db.query(VehicleLoadingClosure).filter(VehicleLoadingClosure.loading_id == run).one()
        old = [{k: v for k, v in it.items()
                if k not in ("remaining_qty", "held_for_open_deliveries_qty", "expected_return_qty",
                             "left_on_vehicle_qty")} for it in cl.items]
        old[0]["returned_qty"] = 2
        cl.items = old
        db.commit()
    line = c.get(f"/vehicle-stock/{run}", headers=f["h"]["admin"]).json()["closure"]["items"][0]
    assert line["remaining_qty"] == 5 and line["left_on_vehicle_qty"] == 3
    assert line["held_for_open_deliveries_qty"] is None and line["expected_return_qty"] is None


# ------------------------------------------------------------------ 3. attendance


def _today(f):
    with SessionLocal() as db:
        tz = business_time.org_timezone(db, f["org"])
    return business_time.today(tz), tz


def _at(day, hh, mm, tz):
    return datetime(day.year, day.month, day.day, hh, mm, tzinfo=tz).astimezone(timezone.utc)


def test_attendance_date_filter_and_user_name(f):
    today, tz = _today(f)
    yesterday = today - timedelta(days=1)
    for day in (today, yesterday):
        r = c.post("/attendance", headers=f["h"]["admin"], json={
            "user_id": f["u"]["dp"], "date": day.isoformat(),
            "office_check_in": _at(day, 0, 5, tz).isoformat()})
        assert r.status_code == 201, r.text
        assert r.json()["user_name"] == f"QA-TEST dp {f['tag']}"
    r = c.get("/attendance", headers=f["h"]["admin"],
              params={"date": yesterday.isoformat(), "page": 1, "page_size": 5})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["total"] == 1 and body["page_size"] == 5
    row = body["items"][0]
    assert row["date"] == yesterday.isoformat() and row["user_id"] == f["u"]["dp"]
    assert row["user_name"] == f"QA-TEST dp {f['tag']}"
    # date wins over a range; the range alone still works.
    assert c.get("/attendance", headers=f["h"]["admin"], params={
        "date": today.isoformat(), "date_from": yesterday.isoformat()}).json()["total"] == 1
    assert c.get("/attendance", headers=f["h"]["admin"], params={
        "date_from": yesterday.isoformat(), "date_to": today.isoformat()}).json()["total"] == 2
    assert c.get("/attendance", headers=f["h"]["admin"], params={"date": "28-12-2026"}).status_code == 400
    assert c.get("/attendance", headers=f["h"]["dp"], params={"date": today.isoformat()}).status_code == 403


def _row(f, day, tz):
    r = c.post("/attendance", headers=f["h"]["admin"], json={
        "user_id": f["u"]["dp"], "date": day.isoformat(), "office_check_in": _at(day, 9, 0, tz).isoformat()})
    assert r.status_code == 201, r.text
    return r.json()["id"]


def test_patch_refuses_future_and_other_day_logout(f, monkeypatch):
    today, tz = _today(f)
    row = _row(f, today, tz)
    monkeypatch.setattr(attendance_router, "_now", lambda: _at(today, 12, 0, tz))
    r = c.patch(f"/attendance/{row}", headers=f["h"]["admin"],
                json={"final_check_out": _at(today, 18, 0, tz).isoformat()})
    assert r.status_code == 422 and "future" in r.json()["detail"]
    r = c.patch(f"/attendance/{row}", headers=f["h"]["admin"],
                json={"final_check_out": _at(today + timedelta(days=1), 0, 30, tz).isoformat()})
    assert r.status_code == 422
    # A time within 2 minutes of the server clock is accepted (device clock drift).
    r = c.patch(f"/attendance/{row}", headers=f["h"]["admin"],
                json={"final_check_out": (_at(today, 12, 0, tz) + timedelta(seconds=60)).isoformat()})
    assert r.status_code == 200, r.text
    assert r.json()["working_minutes"] == 181
    # Before the login is still the old 400 check.
    r = c.patch(f"/attendance/{row}", headers=f["h"]["admin"],
                json={"final_check_out": _at(today, 8, 0, tz).isoformat()})
    assert r.status_code == 400


def test_patch_other_day_logout_on_a_past_day(f):
    day, tz = _today(f)
    day = day - timedelta(days=5)
    row = _row(f, day, tz)
    r = c.patch(f"/attendance/{row}", headers=f["h"]["admin"],
                json={"final_check_out": _at(day + timedelta(days=1), 10, 0, tz).isoformat()})
    assert r.status_code == 422 and "same day" in r.json()["detail"]
    r = c.patch(f"/attendance/{row}", headers=f["h"]["admin"],
                json={"final_check_out": _at(day, 17, 30, tz).isoformat()})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["working_minutes"] == 510 and body["user_name"] == f"QA-TEST dp {f['tag']}"
    listed = c.get("/attendance", headers=f["h"]["admin"], params={"date": day.isoformat()}).json()["items"][0]
    assert listed["working_minutes"] == 510
    # Clearing the logout clears working_minutes; still Admin only.
    r = c.patch(f"/attendance/{row}", headers=f["h"]["admin"], json={"final_check_out": None})
    assert r.status_code == 200 and r.json()["working_minutes"] is None
    assert c.patch(f"/attendance/{row}", headers=f["h"]["dp"], json={"final_check_out": None}).status_code == 403


# ------------------------------------------------------------------ 4. overview names


def test_overview_has_attendance_api_names(f, monkeypatch):
    today, tz = _today(f)
    row = _row(f, today, tz)
    monkeypatch.setattr(attendance_router, "_now", lambda: business_time.day_end(today, tz))
    assert c.patch(f"/attendance/{row}", headers=f["h"]["admin"],
                   json={"final_check_out": _at(today, 17, 0, tz).isoformat()}).status_code == 200
    r = c.get(f"/users/{f['u']['dp']}/overview", headers=f["h"]["admin"])
    assert r.status_code == 200, r.text
    att = r.json()["attendance"]
    assert att["office_check_in"] == att["check_in"] and att["check_in"] is not None
    assert att["final_check_out"] == att["check_out"] and att["check_out"] is not None
    assert att["status"] == "checked_out"


# ------------------------------------------------------------------ 5. customer_category


def test_customer_list_has_customer_category(f):
    with SessionLocal() as db:
        cust = Customer(organization_id=f["org"], name=f"QA-TEST Cust {f['tag']}", category="VIP")
        none = Customer(organization_id=f["org"], name=f"QA-TEST Cust2 {f['tag']}")
        db.add_all([cust, none])
        db.commit()
        ids = (cust.id, none.id)
    rows = {r["id"]: r for r in c.get("/customers", headers=f["h"]["admin"],
                                      params={"page_size": 100}).json()["items"]}
    assert rows[ids[0]]["category"] == "VIP" and rows[ids[0]]["customer_category"] == "VIP"
    assert rows[ids[1]]["category"] is None and rows[ids[1]]["customer_category"] is None


# ------------------------------------------------------------------ 6. collection attachments


def test_collection_attachments(f):
    with SessionLocal() as db:
        cust = Customer(organization_id=f["org"], name=f"QA-TEST Cust {f['tag']}")
        db.add(cust)
        db.flush()
        dlv = Delivery(organization_id=f["org"], delivery_note_number=f"DN-{f['tag']}", status="delivered",
                       customer_id=cust.id, delivery_partner_id=f["u"]["dp"],
                       pod_photo_file_ids=[FILE_A, FILE_B], pod_signature_file_id=FILE_S)
        db.add(dlv)
        db.flush()
        with_all = DeliveryCollection(organization_id=f["org"], customer_id=cust.id, delivery_id=dlv.id,
                                      delivery_partner_id=f["u"]["dp"], amount=100, payment_mode="upi",
                                      payment_proof_url=FILE_A)
        proof_only = DeliveryCollection(organization_id=f["org"], customer_id=cust.id, amount=50,
                                        payment_mode="upi", payment_proof_url="https://cdn.example.test/p.jpg")
        nothing = DeliveryCollection(organization_id=f["org"], customer_id=cust.id, amount=20, payment_mode="cash")
        db.add_all([with_all, proof_only, nothing])
        db.commit()
        ids = {"all": with_all.id, "proof": proof_only.id, "none": nothing.id}

    def detail(key):
        r = c.get(f"/deliveries/collections/{ids[key]}", headers=f["h"]["admin"])
        assert r.status_code == 200, r.text
        return r.json()

    full = detail("all")
    assert full["payment_proof_url"] == f"{BASE}/files/{FILE_A}"          # unchanged
    assert [(a["kind"], a["url"]) for a in full["attachments"]] == [
        ("payment_proof", f"{BASE}/files/{FILE_A}"),                        # not repeated as a photo
        ("delivery_photo", f"{BASE}/files/{FILE_B}"),
        ("delivery_signature", f"{BASE}/files/{FILE_S}"),
    ]
    assert full["attachments"][0]["name"] == "Payment proof"
    proof = detail("proof")
    assert proof["payment_proof_url"] == "https://cdn.example.test/p.jpg"
    assert proof["attachments"] == [{"url": "https://cdn.example.test/p.jpg", "name": "Payment proof",
                                     "kind": "payment_proof"}]
    assert detail("none")["attachments"] == [] and detail("none")["payment_proof_url"] is None

    rows = {r["id"]: r for r in c.get("/deliveries/collections", headers=f["h"]["admin"],
                                      params={"page_size": 100}).json()["items"]}
    assert rows[ids["all"]]["attachments"] == full["attachments"]
    collected = c.get("/deliveries/collections", headers=f["h"]["admin"],
                      params={"view": "collected", "status": "collected", "page_size": 100})
    assert collected.status_code == 200, collected.text
    got = {r["id"]: r for r in collected.json()["items"]}
    assert got[ids["all"]]["attachments"] == full["attachments"]
