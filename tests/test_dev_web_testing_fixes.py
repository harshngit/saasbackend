"""DEV web-testing fixes (Sushil, 2026-12-29).

1/2  File storage: an R2 failure on upload, or an R2-backed file on a server without R2
     settings, is a 503 FILE_STORAGE_UNAVAILABLE JSON, not a raw 500 / a broken redirect.
3    last_login_at on the user list, user detail and staff overview, set by POST /auth/login.
4    GET /vehicle-stock/current (no id) returns the caller's run, also one an Admin loaded
     for them; nobody else's.
5    Resubmitting after a reject reuses the run's closure record; the rejection is kept in
     review_history; approve once, 409 on a second approval.
"""

import io
import os
import sys
import uuid

import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from fastapi.testclient import TestClient  # noqa: E402

from app.core import r2  # noqa: E402
from app.core.config import settings  # noqa: E402
from app.core.database import Base, SessionLocal, engine  # noqa: E402
from app.core.security import hash_password  # noqa: E402
from app.main import app  # noqa: E402
from app.models import StoredFile, User, VehicleLoadingClosure  # noqa: E402
from app.services import entitlement_service  # noqa: E402

from tests.test_vehicle_closure_approval import (  # noqa: E402
    _approve, _firm, _lines, _on_hand, _reject, _run, _submit,
)

c = TestClient(app)


@pytest.fixture(scope="module", autouse=True)
def _schema():
    Base.metadata.create_all(engine)


@pytest.fixture(autouse=True)
def _no_plan_gates(monkeypatch):
    monkeypatch.setattr(entitlement_service, "check_entitlement", lambda *a, **k: None)
    monkeypatch.setattr(entitlement_service, "check_limit", lambda *a, **k: None)
    monkeypatch.setattr(entitlement_service, "has_entitlement", lambda *a, **k: True)


@pytest.fixture
def f():
    return _firm()


# ------------------------------------------------------------------ 1 / 2 file storage


def _fake_r2(monkeypatch, client):
    for name in ("r2_account_id", "r2_access_key_id", "r2_secret_access_key", "r2_bucket_name"):
        monkeypatch.setattr(settings, name, "test-value")
    monkeypatch.setattr(r2, "_get_client", lambda: client)


class _DeniedClient:
    def put_object(self, **kwargs):  # noqa: ANN003
        from botocore.exceptions import ClientError
        raise ClientError({"Error": {"Code": "AccessDenied", "Message": "denied"}}, "PutObject")


def test_upload_r2_failure_is_503_json_not_500(f, monkeypatch):
    _fake_r2(monkeypatch, _DeniedClient())
    r = c.post("/files/upload", headers=f["h"]["admin"],
               files={"file": ("a.pdf", io.BytesIO(b"%PDF-1.4 test"), "application/pdf")})
    assert r.status_code == 503, r.text
    detail = r.json()["detail"]
    assert detail["code"] == "FILE_STORAGE_UNAVAILABLE" and detail["reason"] == "AccessDenied"
    with SessionLocal() as db:   # nothing half-written
        assert db.query(StoredFile).filter(StoredFile.organization_id == f["org"]).count() == 0


def test_upload_without_r2_still_stores_in_db(f):
    assert not settings.r2_configured
    r = c.post("/files/upload", headers=f["h"]["admin"],
               files={"file": ("a.pdf", io.BytesIO(b"%PDF-1.4 test"), "application/pdf")})
    assert r.status_code == 201, r.text
    assert c.get(f"/files/{r.json()['file_id']}").content == b"%PDF-1.4 test"


def test_r2_file_on_server_without_r2_is_503(f):
    assert not settings.r2_configured
    with SessionLocal() as db:
        row = StoredFile(id=str(uuid.uuid4()), organization_id=f["org"], filename="x.png",
                         content_type="image/png", size=3, storage_key=f"org/{f['org']}/seeded", data=None)
        db.add(row)
        db.commit()
        file_id = row.id
    r = c.get(f"/files/{file_id}", follow_redirects=False)
    assert r.status_code == 503 and r.json()["detail"]["reason"] == "R2_NOT_CONFIGURED"


def test_r2_file_redirects_to_presigned_url(f, monkeypatch):
    class _Client:
        def generate_presigned_url(self, op, Params, ExpiresIn):  # noqa: N803
            return f"https://r2.example/{Params['Bucket']}/{Params['Key']}?sig=1"

    _fake_r2(monkeypatch, _Client())
    with SessionLocal() as db:
        row = StoredFile(id=str(uuid.uuid4()), organization_id=f["org"], filename="x.png",
                         content_type="image/png", size=3, storage_key=f"org/{f['org']}/k", data=None)
        db.add(row)
        db.commit()
        file_id = row.id
    r = c.get(f"/files/{file_id}", follow_redirects=False)
    assert r.status_code == 302 and r.headers["location"].endswith(f"/org/{f['org']}/k?sig=1")


# ------------------------------------------------------------------ 3 last_login_at


def test_last_login_at_set_on_login_and_returned(f):
    email = f"qa.login.{uuid.uuid4().hex[:8]}@example.com"
    with SessionLocal() as db:
        admin = db.get(User, f["u"]["admin"])
        admin.email = email
        admin.password_hash = hash_password("Secret123!")
        db.commit()
    never = f["u"]["dp2"]

    r = c.post("/auth/login", json={"email": email, "password": "Secret123!"})
    assert r.status_code == 200, r.text
    with SessionLocal() as db:
        assert db.get(User, f["u"]["admin"]).last_login is not None

    rows = {u["id"]: u for u in c.get("/users?page_size=100", headers=f["h"]["admin"]).json()["items"]}
    assert rows[f["u"]["admin"]]["last_login_at"] is not None
    assert rows[f["u"]["admin"]]["last_login_at"] == rows[f["u"]["admin"]]["last_login"]
    assert rows[never]["last_login_at"] is None

    detail = c.get(f"/users/{f['u']['admin']}", headers=f["h"]["admin"])
    assert detail.status_code == 200 and detail.json()["last_login_at"] is not None
    assert c.get(f"/users/{never}", headers=f["h"]["admin"]).json()["last_login_at"] is None

    ov = c.get(f"/users/{f['u']['admin']}/overview", headers=f["h"]["admin"])
    assert ov.status_code == 200, ov.text
    assert ov.json()["last_login_at"] is not None
    assert c.get(f"/users/{never}/overview", headers=f["h"]["admin"]).json()["last_login_at"] is None


# ------------------------------------------------------------------ 4 /vehicle-stock/current


def test_partner_sees_run_admin_loaded_for_them_and_nobody_elses(f):
    run = _run(f, a=4, b=0, partner="dp", who="admin")      # Admin manual load for dp

    r = c.get("/vehicle-stock/current", headers=f["h"]["dp"])
    assert r.status_code == 200, r.text
    assert r.json()["id"] == run and r.json()["delivery_partner_id"] == f["u"]["dp"]
    assert c.get(f"/vehicle-stock/current/{f['u']['dp']}", headers=f["h"]["dp"]).json()["id"] == run

    # Another partner: not dp's run, by any route.
    assert c.get("/vehicle-stock/current", headers=f["h"]["dp2"]).status_code == 404
    assert c.get(f"/vehicle-stock/current?delivery_partner_id={f['u']['dp']}",
                 headers=f["h"]["dp2"]).status_code == 404
    assert c.get(f"/vehicle-stock/current/{f['u']['dp']}", headers=f["h"]["dp2"]).status_code == 404
    assert c.get(f"/vehicle-stock/{run}", headers=f["h"]["dp2"]).status_code == 404

    # An Admin names the partner.
    a = c.get(f"/vehicle-stock/current?delivery_partner_id={f['u']['dp']}", headers=f["h"]["admin"])
    assert a.status_code == 200 and a.json()["id"] == run


def test_current_still_returns_run_waiting_for_approval(f):
    run = _run(f, a=2, b=0, partner="dp", who="admin")
    assert _submit(f, run).status_code == 200
    r = c.get("/vehicle-stock/current", headers=f["h"]["dp"])
    assert r.status_code == 200 and r.json()["status"] == "pending_approval"


# ------------------------------------------------------------------ 5 one closure per run


def _closures(run_id):
    with SessionLocal() as db:
        return db.query(VehicleLoadingClosure).filter(VehicleLoadingClosure.loading_id == run_id).all()


def test_resubmit_after_reject_reuses_the_closure_record(f):
    run = _run(f, a=5, b=0)
    a0 = _on_hand(f, "A")
    assert _submit(f, run, items=[{"product_id": f["p"]["A"], "returned_qty": 2}]).status_code == 200
    first_id = _closures(run)[0].id
    assert _reject(f, run, reason="Count is 5").status_code == 200
    assert _submit(f, run, items=[{"product_id": f["p"]["A"], "returned_qty": 4}]).status_code == 200
    assert _reject(f, run, reason="Count is 5, really").status_code == 200

    r = _submit(f, run)                                    # corrected: all 5 back
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["status"] == "pending_approval" and body["closure"]["status"] == "pending_approval"
    assert body["closure"]["rejection_reason"] is None
    assert body["approval_status"] == "pending"

    rows = _closures(run)
    assert len(rows) == 1 and rows[0].id == first_id      # one reconciliation record per run
    row = rows[0]
    assert row.status == "pending_approval" and row.reviewed_by_id is None and row.reviewed_at is None
    assert [i["returned_qty"] for i in row.items] == [5]
    hist = row.review_history
    assert [h["rejection_reason"] for h in hist] == ["Count is 5", "Count is 5, really"]
    assert [h["items"][0]["returned_qty"] for h in hist] == [2, 4]
    assert all(h["reviewed_by_id"] == f["u"]["admin"] and h["reviewed_at"] for h in hist)
    assert _on_hand(f, "A") == a0                          # nothing moved before approval

    assert _approve(f, run).status_code == 200
    second = _approve(f, run)
    assert second.status_code == 409 and second.json()["detail"]["code"] == "CLOSURE_NOT_PENDING"
    assert _on_hand(f, "A") == a0 + 5                      # returned once

    listed = c.get(f"/vehicle-stock/{run}/closures", headers=f["h"]["admin"]).json()
    assert len(listed) == 1 and listed[0]["status"] == "approved"
    assert [h["rejection_reason"] for h in listed[0]["review_history"]] == ["Count is 5", "Count is 5, really"]
    assert _lines(c.get(f"/vehicle-stock/{run}", headers=f["h"]["admin"]).json())[f["p"]["A"]]["returned_qty"] == 5


def test_first_submission_has_empty_history(f):
    run = _run(f, a=3, b=0)
    assert _submit(f, run).status_code == 200
    listed = c.get(f"/vehicle-stock/{run}/closures", headers=f["h"]["admin"]).json()
    assert len(listed) == 1 and listed[0]["review_history"] == []
