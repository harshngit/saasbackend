"""Vehicles: make, model, year and notes are saved on create / update and returned by the list
and detail (migration d4e5f6a7b8c0). All optional; vehicles work without them."""
import os
import sys
import uuid
from datetime import date

import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from app.core.database import Base, engine  # noqa: E402
from app.services import entitlement_service  # noqa: E402
from tests.test_vehicle_closure_approval import _firm, c  # noqa: E402


@pytest.fixture(scope="module", autouse=True)
def _schema():
    Base.metadata.create_all(engine)


@pytest.fixture(autouse=True)
def _no_plan_gates(monkeypatch):
    monkeypatch.setattr(entitlement_service, "check_entitlement", lambda *a, **k: None)
    monkeypatch.setattr(entitlement_service, "check_limit", lambda *a, **k: None)
    monkeypatch.setattr(entitlement_service, "has_entitlement", lambda *a, **k: True)


def _num() -> str:
    return f"QA-MM{uuid.uuid4().hex[:6].upper()}"


def test_fields_are_saved_and_returned_in_detail_and_list():
    f = _firm()
    h = f["h"]["admin"]
    body = {"vehicle_number": _num(), "vehicle_type": "Tempo", "make": "  Tata ", "model": "Ace Gold",
            "year": 2022, "notes": "Spare key in the office"}
    r = c.post("/vehicles", json=body, headers=h)
    assert r.status_code == 201, r.text
    v = r.json()
    assert (v["make"], v["model"], v["year"], v["notes"]) == ("Tata", "Ace Gold", 2022, "Spare key in the office")
    d = c.get(f"/vehicles/{v['id']}", headers=h).json()
    assert (d["make"], d["model"], d["year"], d["notes"]) == ("Tata", "Ace Gold", 2022, "Spare key in the office")
    items = c.get("/vehicles", params={"page_size": 100}, headers=h).json()["items"]
    row = next(i for i in items if i["id"] == v["id"])
    assert (row["make"], row["model"], row["year"], row["notes"]) == ("Tata", "Ace Gold", 2022, "Spare key in the office")

    r = c.patch(f"/vehicles/{v['id']}", json={"model": "Intra V30", "year": 2023}, headers=h)
    assert r.status_code == 200, r.text
    assert (r.json()["make"], r.json()["model"], r.json()["year"]) == ("Tata", "Intra V30", 2023)
    r = c.patch(f"/vehicles/{v['id']}", json={"notes": "", "year": None}, headers=h)   # clear
    assert r.status_code == 200 and r.json()["notes"] is None and r.json()["year"] is None
    assert r.json()["vehicle_type"] == "Tempo" and r.json()["make"] == "Tata"            # others kept


def test_vehicle_without_the_new_fields_still_works():
    f = _firm()
    r = c.post("/vehicles", json={"vehicle_number": _num()}, headers=f["h"]["admin"])
    assert r.status_code == 201, r.text
    assert all(r.json()[k] is None for k in ("make", "model", "year", "notes"))
    assert r.json()["status"] == "active" and r.json()["default_driver_id"] is None
    # Existing vehicles (no values) list fine.
    assert c.get("/vehicles", headers=f["h"]["admin"]).status_code == 200


@pytest.mark.parametrize("bad", [
    {"year": 1949}, {"year": date.today().year + 2}, {"year": "old"},
    {"make": "x" * 101}, {"model": "y" * 101}, {"notes": "z" * 1001},
])
def test_validation(bad):
    f = _firm()
    r = c.post("/vehicles", json={"vehicle_number": _num(), **bad}, headers=f["h"]["admin"])
    assert r.status_code == 422, (bad, r.status_code)
    ok = c.post("/vehicles", json={"vehicle_number": _num(), "year": date.today().year + 1}, headers=f["h"]["admin"])
    assert ok.status_code == 201
    vid = ok.json()["id"]
    assert c.patch(f"/vehicles/{vid}", json=bad, headers=f["h"]["admin"]).status_code == 422
