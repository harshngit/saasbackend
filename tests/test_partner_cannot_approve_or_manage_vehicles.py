"""Bug 3 (client points 2026-12-29): a Delivery Partner cannot approve / reject vehicle
closures, see the approval list, or create / delete vehicles -- even when the role has
Deliveries > Approve and full Vehicle Stock rights. They still submit their own end of day;
Admin and Accountant keep their access."""
import os
import sys

import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from app.core.database import Base, SessionLocal, engine  # noqa: E402
from app.models import Role, User  # noqa: E402
from app.services import entitlement_service  # noqa: E402
from tests.test_vehicle_closure_approval import _approve, _firm, _reject, _run, _submit, c  # noqa: E402


@pytest.fixture(scope="module", autouse=True)
def _schema():
    Base.metadata.create_all(engine)


@pytest.fixture(autouse=True)
def _no_plan_gates(monkeypatch):
    monkeypatch.setattr(entitlement_service, "check_entitlement", lambda *a, **k: None)
    monkeypatch.setattr(entitlement_service, "check_limit", lambda *a, **k: None)
    monkeypatch.setattr(entitlement_service, "has_entitlement", lambda *a, **k: True)


def _give_partner_everything(f):  # noqa: ANN001
    with SessionLocal() as db:
        role = db.get(Role, db.get(User, f["u"]["dp"]).role_id)
        perms = dict(role.permissions or {})
        full = {a: True for a in ("view", "create", "edit", "delete", "approve", "export", "download")}
        perms["deliveries"] = full
        perms["vehicle_stock"] = full
        role.permissions = perms
        db.commit()


def test_partner_with_deliveries_approve_cannot_review_closures():
    f = _firm()
    _give_partner_everything(f)
    run = _run(f, a=3, b=0, partner="dp2")                 # another partner's run
    assert _submit(f, run, who="dp2").status_code == 200
    assert _approve(f, run, who="dp").status_code == 403
    assert _reject(f, run, who="dp").status_code == 403
    assert c.get("/vehicle-stock/closures/pending", headers=f["h"]["dp"]).status_code == 403
    assert c.get("/vehicle-stock/previous-days/open", headers=f["h"]["dp"]).status_code == 403
    # Admin and Accountant unchanged.
    assert c.get("/vehicle-stock/closures/pending", headers=f["h"]["acc"]).status_code == 200
    assert _approve(f, run, who="acc").status_code == 200


def test_partner_still_submits_own_end_of_day():
    f = _firm()
    _give_partner_everything(f)
    run = _run(f, a=2, b=0, partner="dp")
    r = _submit(f, run, who="dp")
    assert r.status_code == 200 and r.json()["status"] == "pending_approval"
    assert _approve(f, run, who="admin").status_code == 200


def test_partner_cannot_create_or_delete_vehicles():
    f = _firm()
    _give_partner_everything(f)
    r = c.post("/vehicles", json={"vehicle_number": "QA-NEW-1", "vehicle_type": "Van"}, headers=f["h"]["dp"])
    assert r.status_code == 403
    assert c.delete(f"/vehicles/{f['veh2']}", headers=f["h"]["dp"]).status_code == 403
    assert c.post("/vehicles/bulk-delete", json={"ids": [f["veh2"]]}, headers=f["h"]["dp"]).status_code == 403
    ok = c.post("/vehicles", json={"vehicle_number": "QA-NEW-2", "vehicle_type": "Van"}, headers=f["h"]["admin"])
    assert ok.status_code == 201, ok.text
    assert c.delete(f"/vehicles/{ok.json()['id']}", headers=f["h"]["admin"]).status_code == 204
