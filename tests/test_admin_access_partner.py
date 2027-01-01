"""Client points 1229, decision B: a Delivery Partner role with Admin Access sees ALL records
(the Bug 2 partner scope does not apply), manages vehicles and reviews closures -- but nobody,
whatever the role, approves or rejects the closure of their own run (403 OWN_CLOSURE).
Without Admin Access the Bug 3 blocks stay."""
import os
import sys
import uuid

import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from app.core.database import SessionLocal  # noqa: E402
from app.models import Role, User  # noqa: E402
from app.services import entitlement_service  # noqa: E402
from tests.test_delivery_payment_not_completed import (  # noqa: E402,F401  (wa: autouse fixture)
    _delivered, _firm as _bill_firm, _partner, client, wa,
)
from tests.test_vehicle_closure_approval import _approve, _firm, _reject, _run, _submit, c  # noqa: E402


@pytest.fixture(autouse=True)
def _no_plan_gates(monkeypatch):
    monkeypatch.setattr(entitlement_service, "check_entitlement", lambda *a, **k: None)
    monkeypatch.setattr(entitlement_service, "check_limit", lambda *a, **k: None)
    monkeypatch.setattr(entitlement_service, "has_entitlement", lambda *a, **k: True)


def _admin_access(user_id: str, on: bool = True) -> None:
    with SessionLocal() as db:
        role = db.get(Role, db.get(User, user_id).role_id)
        role.admin_access = on
        db.commit()


def _ids(r) -> set:  # noqa: ANN001
    assert r.status_code == 200, r.text
    body = r.json()
    return {x["id"] for x in (body["items"] if isinstance(body, dict) else body)}


def test_admin_access_partner_sees_all_records(wa):
    f = _bill_firm()
    p1, p2 = _partner(f), _partner(f)
    o_other, d_other = _delivered(f, p2)                      # p2's order and delivery
    lonely = client.post("/customers", json={"name": "QA-TEST unlinked", "phone": "9000000000"}, headers=f["h"])
    assert lonely.status_code == 201, lonely.text
    # Without Admin Access the own-scope partner does not see them (Bug 2).
    assert lonely.json()["id"] not in _ids(client.get("/customers", headers=p1["h"]))
    assert client.get(f"/customers/{lonely.json()['id']}", headers=p1["h"]).status_code == 404
    _admin_access(p1["id"])
    assert {lonely.json()["id"], o_other["customer_id"]} <= _ids(client.get("/customers", headers=p1["h"]))
    assert client.get(f"/customers/{lonely.json()['id']}", headers=p1["h"]).status_code == 200
    assert o_other["id"] in _ids(client.get("/orders", headers=p1["h"]))
    assert client.get(f"/orders/{o_other['id']}", headers=p1["h"]).status_code == 200
    assert d_other in _ids(client.get("/deliveries", headers=p1["h"]))
    assert client.get(f"/deliveries/by-id/{d_other}", headers=p1["h"]).status_code == 200
    assert client.get("/payment-receipts", headers=p1["h"]).status_code == 200
    assert client.get("/vehicles", headers=p1["h"]).status_code == 200


def test_admin_access_partner_manages_vehicles():
    f = _firm()
    _admin_access(f["u"]["dp"])
    h = f["h"]["dp"]
    r = c.post("/vehicles", json={"vehicle_number": f"QA-AA{uuid.uuid4().hex[:5]}"}, headers=h)
    assert r.status_code == 201, r.text
    vid = r.json()["id"]
    assert c.patch(f"/vehicles/{vid}", json={"vehicle_type": "Van"}, headers=h).status_code == 200
    assert c.get(f"/vehicles/{f['veh2']}", headers=h).status_code == 200      # another partner's vehicle
    assert c.delete(f"/vehicles/{vid}", headers=h).status_code == 204


def test_admin_access_partner_reviews_other_runs_but_not_its_own():
    f = _firm()
    _admin_access(f["u"]["dp"])                        # dp and dp2 share the default role
    other = _run(f, a=2, b=0, partner="dp2", veh="veh2")
    assert _submit(f, other, who="dp2").status_code == 200
    assert c.get("/vehicle-stock/closures/pending", headers=f["h"]["dp"]).status_code == 200
    assert _approve(f, other, who="dp").status_code == 200

    own = _run(f, a=2, b=0, partner="dp")
    assert _submit(f, own, who="dp").status_code == 200
    for r in (_approve(f, own, who="dp"), _reject(f, own, who="dp")):
        assert r.status_code == 403, r.text
        assert r.json()["detail"]["code"] == "OWN_CLOSURE"
    # Still pending: someone else reviews it.
    assert _reject(f, own, who="dp2").status_code == 200          # dp2 also has Admin Access
    assert _submit(f, own, who="dp").status_code == 200
    assert _approve(f, own, who="admin").status_code == 200


def test_without_admin_access_the_partner_blocks_stay():
    f = _firm()
    other = _run(f, a=2, b=0, partner="dp2", veh="veh2")
    assert _submit(f, other, who="dp2").status_code == 200
    assert _approve(f, other, who="dp").status_code == 403
    assert _reject(f, other, who="dp").status_code == 403
    assert c.post("/vehicles", json={"vehicle_number": "QA-NOAA"}, headers=f["h"]["dp"]).status_code == 403
    assert c.delete(f"/vehicles/{f['veh2']}", headers=f["h"]["dp"]).status_code == 403
    assert _approve(f, other, who="acc").status_code == 200
