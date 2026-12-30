"""Feature 6 (client points 2026-12-29): a vehicle can be created without an assigned
delivery partner (the partner is chosen at Vehicle Loading). It is listed and read with
`assigned_delivery_partner: null`, can be loaded to a partner and closed, and a delivery
of that partner without a vehicle of its own picks up the run's vehicle."""
import os
import sys

import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from app.core.database import Base, SessionLocal, engine  # noqa: E402
from app.services import delivery_service, entitlement_service  # noqa: E402
from tests.test_vehicle_closure_approval import _approve, _firm, _submit, c  # noqa: E402


@pytest.fixture(scope="module", autouse=True)
def _schema():
    Base.metadata.create_all(engine)


@pytest.fixture(autouse=True)
def _no_plan_gates(monkeypatch):
    monkeypatch.setattr(entitlement_service, "check_entitlement", lambda *a, **k: None)
    monkeypatch.setattr(entitlement_service, "check_limit", lambda *a, **k: None)
    monkeypatch.setattr(entitlement_service, "has_entitlement", lambda *a, **k: True)


def test_vehicle_without_partner_create_list_load_close():
    f = _firm()
    r = c.post("/vehicles", json={"vehicle_number": "QA-NOPARTNER", "vehicle_type": "Van"}, headers=f["h"]["admin"])
    assert r.status_code == 201, r.text
    vid = r.json()["id"]
    assert r.json()["default_driver_id"] is None and r.json()["assigned_delivery_partner"] is None

    listed = c.get("/vehicles?page_size=100", headers=f["h"]["admin"]).json()["items"]
    assert vid in {v["id"] for v in listed}
    got = c.get(f"/vehicles/{vid}", headers=f["h"]["admin"])
    assert got.status_code == 200 and got.json()["assigned_delivery_partner"] is None
    # Editing it without a partner keeps it without one.
    patched = c.patch(f"/vehicles/{vid}", json={"vehicle_type": "Truck"}, headers=f["h"]["admin"])
    assert patched.status_code == 200 and patched.json()["default_driver_id"] is None

    # dp2's own assigned vehicle is veh2; use dp's assigned one out of the way: load dp onto
    # the new vehicle explicitly.
    load = c.post("/vehicle-stock/loading", headers=f["h"]["admin"],
                  json={"delivery_partner_id": f["u"]["dp"], "vehicle_id": vid,
                        "items": [{"product_id": f["p"]["A"], "loaded_qty": 3}]})
    assert load.status_code == 201, load.text
    run = load.json()["id"]
    assert load.json()["vehicle_id"] == vid

    # The vehicle is found for the partner through the run (no assigned partner on it).
    with SessionLocal() as db:
        from app.models import Vehicle
        db.get(Vehicle, f["veh"]).default_driver_id = None    # dp has no assigned vehicle now
        db.commit()
        found = delivery_service.get_driver_active_vehicle(db, f["org"], f["u"]["dp"])
        assert found is not None and found.id == vid

    assert _submit(f, run, who="dp").status_code == 200
    closed = _approve(f, run, who="admin")
    assert closed.status_code == 200 and closed.json()["status"] == "closed"
    assert c.get(f"/vehicles/{vid}", headers=f["h"]["admin"]).status_code == 200
