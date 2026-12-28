"""Demo requests: POST /public/demo-requests (landing page) and /admin/demo-requests."""
import os
import random
import re
import sys
import uuid

import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from fastapi.testclient import TestClient  # noqa: E402

from app.core.config import settings  # noqa: E402
from app.core.database import Base, SessionLocal, engine  # noqa: E402
from app.core.security import create_access_token, hash_password  # noqa: E402
from app.main import app  # noqa: E402
from app.models import DemoRequest, DemoRequestEvent, Notification, Organization, User  # noqa: E402
from app.models.demo_request import BUSINESS_TYPES  # noqa: E402
from app.models.enums import UserRole  # noqa: E402

client = TestClient(app)
URL = "/public/demo-requests"
ADMIN = "/admin/demo-requests"
IP_HEADER = "X-Test-Client-IP"


@pytest.fixture(scope="module", autouse=True)
def _schema():
    Base.metadata.create_all(bind=engine)


@pytest.fixture(autouse=True)
def _ip_header(monkeypatch):
    # Each submit says which IP it comes from, so tests do not share one rate limit.
    monkeypatch.setattr(settings, "client_ip_header", IP_HEADER)


def _ip() -> dict:
    return {IP_HEADER: f"10.{random.randint(0, 255)}.{random.randint(0, 255)}.{random.randint(1, 254)}"}


def _phone() -> str:
    return "98" + "".join(random.choice("0123456789") for _ in range(8))


def _form(**extra) -> dict:
    tag = uuid.uuid4().hex[:8]
    return {"name": f"Asha {tag}", "phone": _phone(), "email": f"Asha.{tag}@Example.com", **extra}


def _submit(body: dict, headers: dict | None = None):
    return client.post(URL, json=body, headers=headers or _ip())


def _auth(user: User) -> dict:
    return {"Authorization": f"Bearer {create_access_token(user.id, user.system_role, user.organization_id)}"}


def _user(db, org_id, system_role, role=None, name="User") -> User:
    u = User(email=f"{uuid.uuid4().hex[:10]}@demo.test", name=f"{name} {uuid.uuid4().hex[:4]}",
             organization_id=org_id, system_role=system_role, role=role,
             password_hash=hash_password("Password123!"), is_active=True)
    db.add(u)
    db.flush()
    return u


@pytest.fixture
def w() -> dict:
    with SessionLocal() as db:
        org = Organization(name=f"Firm {uuid.uuid4().hex[:6]}", company_code=f"CMP-{uuid.uuid4().int % 90000 + 10000}")
        db.add(org)
        db.flush()
        users = {
            "super": _user(db, None, "super_admin", UserRole.SUPER_ADMIN, "Super"),
            "sm1": _user(db, None, "sales_manager", None, "SM1"),
            "sm2": _user(db, None, "sales_manager", None, "SM2"),
            "org_admin": _user(db, org.id, "admin", UserRole.ADMIN, "Admin"),
        }
        db.commit()
        out = {}
        for key, u in users.items():
            out[key] = _auth(u)
            out[key + "_id"] = u.id
        return out


def _row(number: str) -> DemoRequest | None:
    with SessionLocal() as db:
        row = db.query(DemoRequest).filter(DemoRequest.request_number == number).first()
        if row is not None:
            db.expunge(row)
        return row


def _id(number: str) -> str:
    return _row(number).id


# ------------------------------------------------------------------ public form


def test_valid_submit_saves_every_field(w):
    body = _form(company_name="  Aqua Pure  ", business_type="Water Distribution",
                 message="Delivery app and invoices")
    body["phone"] = "+91 98765-43210"
    r = _submit(body, headers={**_ip(), "User-Agent": "LandingPage/1.0"})
    assert r.status_code == 201, r.text
    data = r.json()
    assert set(data) == {"request_number", "message"}            # no internal id
    assert re.fullmatch(r"DEMO-\d{4}-\d{4,}", data["request_number"]), data
    row = _row(data["request_number"])
    assert row.name == body["name"] and row.email == body["email"].lower()
    assert row.phone == "+919876543210"
    assert row.company_name == "Aqua Pure" and row.business_type == "Water Distribution"
    assert row.message == "Delivery app and invoices"
    assert row.status == "new" and row.source == "landing_page" and row.priority is None
    assert row.ip_address and row.user_agent == "LandingPage/1.0"
    # every active Super Admin is notified (in-app)
    with SessionLocal() as db:
        n = db.query(Notification).filter(Notification.user_id == w["super_id"],
                                          Notification.link == f"{ADMIN}/{row.id}").count()
    assert n == 1


@pytest.mark.parametrize("business_type", list(BUSINESS_TYPES) + ["", None])
def test_each_business_type_accepted(business_type):
    r = _submit(_form(business_type=business_type))
    assert r.status_code == 201, r.text
    assert _row(r.json()["request_number"]).business_type == (business_type or None)


def test_unknown_business_type_rejected():
    assert _submit(_form(business_type="Banking")).status_code == 422


@pytest.mark.parametrize("field", ["name", "phone", "email"])
def test_required_fields(field):
    body = _form()
    body.pop(field)
    assert _submit(body).status_code == 422
    body[field] = "   "
    assert _submit(body).status_code == 422


def test_invalid_phone_email_and_long_message():
    assert _submit(_form(phone="12345")).status_code == 422
    assert _submit(_form(phone="98765abcde")).status_code == 422
    assert _submit(_form(phone="+1 202 555 0143")).status_code == 422
    assert _submit(_form(email="not-an-email")).status_code == 422
    assert _submit(_form(message="x" * 2001)).status_code == 422
    assert _submit(_form(name="x" * 151)).status_code == 422


def test_honeypot_not_saved():
    body = _form(website="http://spam.example")
    with SessionLocal() as db:
        before = db.query(DemoRequest).count()
    r = _submit(body)
    assert r.status_code == 200 and r.json()["request_number"] is None
    with SessionLocal() as db:
        assert db.query(DemoRequest).count() == before


def test_rate_limit_per_ip():
    ip = _ip()
    for _ in range(5):
        assert _submit(_form(), ip).status_code == 201
    r = _submit(_form(), ip)
    assert r.status_code == 429


def test_duplicate_within_24h_returns_existing():
    body = _form()
    first = _submit(body)
    assert first.status_code == 201
    number = first.json()["request_number"]
    again = _submit({**body, "name": "Asha again"})
    assert again.status_code == 200 and again.json()["request_number"] == number
    same_phone = _submit({**_form(), "phone": body["phone"]})
    assert same_phone.status_code == 200 and same_phone.json()["request_number"] == number
    with SessionLocal() as db:
        assert db.query(DemoRequest).filter(DemoRequest.email == body["email"].lower()).count() == 1


def test_numbers_unique_under_repeated_submits():
    numbers = [_submit(_form()).json()["request_number"] for _ in range(4)]
    numbers += [_submit(_form()).json()["request_number"] for _ in range(4)]
    assert len(set(numbers)) == 8
    seqs = [int(n.rsplit("-", 1)[1]) for n in numbers]
    assert seqs == sorted(seqs)


# ------------------------------------------------------------------ admin side


def test_access_rules(w):
    # no token: refused exactly like every other protected endpoint (HTTPBearer: 403 here)
    no_token = client.get(ADMIN).status_code
    assert no_token in (401, 403) and no_token == client.get("/customers").status_code
    bad_token = client.get(ADMIN, headers={"Authorization": "Bearer not-a-token"}).status_code
    assert bad_token == 401
    assert client.get(ADMIN, headers=w["org_admin"]).status_code == 403
    assert client.get(f"{ADMIN}/stats", headers=w["org_admin"]).status_code == 403
    number = _submit(_form()).json()["request_number"]
    rid = _id(number)
    assert client.get(f"{ADMIN}/{rid}", headers=w["org_admin"]).status_code == 403
    # platform staff: nothing until it is assigned to them, and no Super Admin actions
    assert client.get(f"{ADMIN}/{rid}", headers=w["sm1"]).status_code == 404
    assert number not in [i["request_number"] for i in client.get(ADMIN, headers=w["sm1"]).json()["items"]]
    assert client.get(f"{ADMIN}/stats", headers=w["sm1"]).status_code == 403
    assert client.post(f"{ADMIN}/{rid}/assign", json={"assigned_to_user_id": w["sm1_id"]},
                       headers=w["sm1"]).status_code == 403


def test_super_admin_list_filters_and_stats(w):
    tag = uuid.uuid4().hex[:6]
    a = _submit(_form(company_name=f"Kirana {tag}", business_type="Retail & Kirana", message="POS")).json()
    b = _submit(_form(company_name=f"Pharma {tag}", business_type="Pharma & FMCG")).json()
    r = client.get(ADMIN, params={"search": tag}, headers=w["super"])
    assert r.status_code == 200, r.text
    page = r.json()
    assert [i["request_number"] for i in page["items"]] == [b["request_number"], a["request_number"]]  # newest first
    item = page["items"][1]
    for key in ("id", "name", "phone", "email", "company_name", "business_type", "message", "status",
                "priority", "source", "assigned_to", "created_at"):
        assert key in item
    assert item["business_type"] == "Retail & Kirana" and item["message"] == "POS"
    assert page["status_counts"]["new"] == 2
    f = client.get(ADMIN, params={"search": tag, "business_type": "Pharma & FMCG"}, headers=w["super"]).json()
    assert [i["request_number"] for i in f["items"]] == [b["request_number"]]
    f = client.get(ADMIN, params={"search": a["request_number"]}, headers=w["super"]).json()
    assert f["total"] == 1
    f = client.get(ADMIN, params={"search": tag, "status": "closed"}, headers=w["super"]).json()
    assert f["total"] == 0 and f["status_counts"]["new"] == 2
    f = client.get(ADMIN, params={"search": tag, "unassigned": True}, headers=w["super"]).json()
    assert f["total"] == 2
    assert client.get(ADMIN, params={"business_type": "Banking"}, headers=w["super"]).status_code == 422
    s = client.get(f"{ADMIN}/stats", headers=w["super"])
    assert s.status_code == 200
    stats = s.json()
    assert stats["by_status"]["new"] >= 2 and stats["new_today"] >= 2 and stats["unassigned"] >= 2
    assert stats["by_business_type"]["Pharma & FMCG"] >= 1


def test_assign_notify_history_and_staff_access(w):
    number = _submit(_form()).json()["request_number"]
    rid = _id(number)
    # only an active platform user can be the assignee
    bad = client.post(f"{ADMIN}/{rid}/assign", json={"assigned_to_user_id": w["org_admin_id"]}, headers=w["super"])
    assert bad.status_code == 422
    r = client.post(f"{ADMIN}/{rid}/assign", json={"assigned_to_user_id": w["sm1_id"], "note": "Call today"},
                    headers=w["super"])
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["assigned_to"]["id"] == w["sm1_id"] and d["assigned_by"]["id"] == w["super_id"] and d["assigned_at"]
    assert [(h["event_type"], h["to_value"]) for h in d["history"]] == [("created", "new"), ("assigned", w["sm1_id"])]
    with SessionLocal() as db:
        assert db.query(Notification).filter(Notification.user_id == w["sm1_id"],
                                             Notification.link == f"{ADMIN}/{rid}").count() == 1
    # the assigned staff member works it: list, view, comment, status
    mine = client.get(ADMIN, headers=w["sm1"]).json()
    assert [i["request_number"] for i in mine["items"]] == [number]
    assert client.get(f"{ADMIN}/{rid}", headers=w["sm1"]).status_code == 200
    c = client.post(f"{ADMIN}/{rid}/comments", json={"body": "Called, demo on Monday"}, headers=w["sm1"])
    assert c.status_code == 201 and c.json()["comments"][0]["body"] == "Called, demo on Monday"
    s = client.patch(f"{ADMIN}/{rid}/status", json={"status": "contacted"}, headers=w["sm1"])
    assert s.status_code == 200 and s.json()["status"] == "contacted"
    assert client.patch(f"{ADMIN}/{rid}/priority", json={"priority": "high"}, headers=w["sm1"]).status_code == 403
    assert client.patch(f"{ADMIN}/{rid}/priority", json={"priority": "high"},
                        headers=w["super"]).json()["priority"] == "high"
    # forward to another staff member: the first one loses access
    r = client.post(f"{ADMIN}/{rid}/assign", json={"assigned_to_user_id": w["sm2_id"]}, headers=w["super"])
    assert r.status_code == 200 and r.json()["assigned_to"]["id"] == w["sm2_id"]
    assert client.get(f"{ADMIN}/{rid}", headers=w["sm1"]).status_code == 404
    assert client.get(f"{ADMIN}/{rid}", headers=w["sm2"]).status_code == 200
    with SessionLocal() as db:
        kinds = [e.event_type for e in db.query(DemoRequestEvent).filter(DemoRequestEvent.demo_request_id == rid)
                 .order_by(DemoRequestEvent.created_at)]
    assert kinds == ["created", "assigned", "status_changed", "priority_changed", "assigned"]


def test_status_flow_resolved_needs_note(w):
    rid = _id(_submit(_form()).json()["request_number"])
    url = f"{ADMIN}/{rid}/status"
    assert client.patch(url, json={"status": "demo_scheduled"}, headers=w["super"]).status_code == 200
    assert client.patch(url, json={"status": "demo_scheduled"}, headers=w["super"]).status_code == 409
    assert client.patch(url, json={"status": "resolved"}, headers=w["super"]).status_code == 422
    assert client.patch(url, json={"status": "resolved", "note": "  "}, headers=w["super"]).status_code == 422
    r = client.patch(url, json={"status": "resolved", "note": "Signed up for Pro"}, headers=w["super"])
    assert r.status_code == 200
    d = r.json()
    assert d["resolution_note"] == "Signed up for Pro" and d["resolved_at"] and d["resolved_by"]["id"] == w["super_id"]
    assert client.patch(url, json={"status": "contacted"}, headers=w["super"]).status_code == 409
    assert client.patch(url, json={"status": "bogus"}, headers=w["super"]).status_code == 422
    r = client.patch(url, json={"status": "closed"}, headers=w["super"])
    assert r.status_code == 200 and r.json()["closed_at"]
    r = client.patch(url, json={"status": "in_progress"}, headers=w["super"])   # reopen
    assert r.status_code == 200 and r.json()["closed_at"] is None and r.json()["resolved_at"] is None
