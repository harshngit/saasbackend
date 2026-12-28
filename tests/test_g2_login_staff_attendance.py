"""G2: staff login, staff creation defaults, attendance summary.

1. POST /auth/login takes an email OR a username in the existing `email` field (or a
   `username` field), case-insensitive. Same generic 401 for every failure, and when
   one text could name two accounts nobody is guessed: 401.
2. POST /users: an empty username defaults to the email (422 when the email is over
   50 characters, 409 when taken); an empty reporting manager defaults to the Admin
   creating the employee. Explicit values are kept.
3. GET /attendance/summary?date=: total / attended / not attended / percentage.
4. Staff Detail (GET /users/{id}/overview) shows the login / logout times an Admin
   records with POST /attendance and corrects with PATCH /attendance/{id}.
"""
import os
import sys
import uuid
from datetime import date, datetime, timezone

import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from fastapi.testclient import TestClient

from app.core import business_time
from app.core.config import settings
from app.core.database import Base, SessionLocal, auto_add_missing_columns, engine
from app.core.security import create_access_token, hash_password
from app.main import app
from app.models import Attendance, Organization, Plan, User, UserRole
from app.seed import seed_plans
from app.services import org_service

Base.metadata.create_all(bind=engine)
auto_add_missing_columns()
with SessionLocal() as _db:
    seed_plans(_db)

client = TestClient(app)
PASSWORD = "Password@123"
IP_HEADER = "X-Test-Client-IP"
INVALID = "Invalid email or password"


@pytest.fixture(autouse=True)
def _ip_header(monkeypatch):
    monkeypatch.setattr(settings, "client_ip_header", IP_HEADER)


def _ip() -> dict:
    n = uuid.uuid4().int
    return {IP_HEADER: f"10.{n % 250}.{(n >> 8) % 250}.{(n >> 16) % 250}"}


def _hex() -> str:
    return uuid.uuid4().hex[:10]


def _org() -> Organization:
    with SessionLocal() as db:
        org = Organization(name=f"Org {_hex()}", email=f"org_{_hex()}@example.com")
        org_service.start_trial(db, org)
        enterprise = db.query(Plan).filter(Plan.name == "Enterprise").first()
        org.plan_id = enterprise.id if enterprise else org.plan_id
        db.add(org)
        db.commit()
        db.refresh(org)
        return org


def _user(org: Organization, *, admin: bool = False, username: str | None = None,
          email: str | None = None, active: bool = True, name: str | None = None) -> User:
    with SessionLocal() as db:
        user = User(
            organization_id=org.id, name=name or ("Admin" if admin else f"Staff {_hex()}"),
            email=email or f"u_{_hex()}@example.com", username=username,
            password_hash=hash_password(PASSWORD),
            role=UserRole.ADMIN if admin else None, system_role="admin" if admin else "staff",
            is_active=active, status="active" if active else "inactive",
        )
        db.add(user)
        db.commit()
        db.refresh(user)
        return user


def _auth(user: User) -> dict:
    return {"Authorization": f"Bearer {create_access_token(user.id, user.system_role, user.organization_id)}"}


def _login(text: str, password: str = PASSWORD, field: str = "email"):
    return client.post("/auth/login", json={field: text, "password": password}, headers=_ip())


# ------------------------------ 1. login ------------------------------


def test_login_by_email_still_works():
    org = _org()
    user = _user(org, username=f"ravi_{_hex()}")
    r = _login(user.email.upper())
    assert r.status_code == 200, r.text
    assert r.json()["user"]["id"] == user.id


def test_login_by_username_in_email_field_and_username_field():
    org = _org()
    name = f"ravi_{_hex()}"
    user = _user(org, username=name)
    r = _login(name)
    assert r.status_code == 200, r.text
    assert r.json()["user"]["id"] == user.id
    r = _login(name, field="username")
    assert r.status_code == 200, r.text


def test_login_username_ignores_case():
    org = _org()
    name = f"Ravi_{_hex()}"
    user = _user(org, username=name)
    r = _login(name.upper())
    assert r.status_code == 200, r.text
    assert r.json()["user"]["id"] == user.id


def test_login_wrong_password_and_unknown_are_the_same_401():
    org = _org()
    name = f"ravi_{_hex()}"
    _user(org, username=name)
    wrong = _login(name, password="Wrong@12345")
    unknown = _login(f"nobody_{_hex()}")
    assert wrong.status_code == unknown.status_code == 401
    assert wrong.json()["detail"] == unknown.json()["detail"] == INVALID


def test_login_after_username_change():
    org = _org()
    admin = _user(org, admin=True)
    old = f"old_{_hex()}"
    staff = _user(org, username=old)
    new = f"new_{_hex()}"
    r = client.patch(f"/users/{staff.id}", json={"login_security": {"username": new}}, headers=_auth(admin))
    assert r.status_code == 200, r.text
    assert _login(new).status_code == 200
    assert _login(old).status_code == 401
    assert _login(staff.email).status_code == 200


def test_login_text_matching_two_users_is_refused():
    org = _org()
    # User A's email is user B's username: the text names two people.
    a = _user(org)
    b = _user(org, username=a.email)
    r = _login(a.email)
    assert r.status_code == 401 and r.json()["detail"] == INVALID
    # Two usernames that differ only in case (legacy data).
    base = f"twin_{_hex()}"
    _user(org, username=base)
    _user(org, username=base.upper())
    r = _login(base)
    assert r.status_code == 401 and r.json()["detail"] == INVALID
    assert b.id  # B still exists, nothing was changed


def test_login_needs_some_identifier():
    r = client.post("/auth/login", json={"password": PASSWORD}, headers=_ip())
    assert r.status_code == 422


# ------------------------------ 2. staff create defaults ------------------------------


def _create(admin: User, **sections):
    body = {
        "basic_information": {"first_name": "New", "last_name": "Person"},
        "contact_information": {"official_email": sections.pop("email", f"new_{_hex()}@example.com")},
        "login_security": {"password": PASSWORD, **sections.pop("login", {})},
    }
    body.update(sections)
    return client.post("/users", json=body, headers=_auth(admin))


def test_create_defaults_username_to_email_and_manager_to_admin():
    org = _org()
    admin = _user(org, admin=True)
    email = f"def_{_hex()}@example.com"
    r = _create(admin, email=email, login={"username": "   "},
                employment_information={"reporting_manager_id": ""})
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["login_security"]["username"] == email
    assert body["employment_information"]["reporting_manager_id"] == admin.id
    # The default username logs in too.
    assert _login(email, field="username").status_code == 200


def test_create_without_username_and_manager_keys():
    org = _org()
    admin = _user(org, admin=True)
    r = _create(admin)
    assert r.status_code == 201, r.text
    assert r.json()["login_security"]["username"] == r.json()["contact_information"]["official_email"]
    assert r.json()["employment_information"]["reporting_manager_id"] == admin.id


def test_create_long_email_needs_username():
    org = _org()
    admin = _user(org, admin=True)
    long_email = f"{'a' * 45}_{_hex()}@example.com"
    assert len(long_email) > 50
    r = _create(admin, email=long_email)
    assert r.status_code == 422
    assert "username" in r.json()["detail"].lower()
    # With a username it is fine.
    r = _create(admin, email=long_email, login={"username": f"long_{_hex()}"})
    assert r.status_code == 201, r.text


def test_create_duplicate_username_is_409():
    org = _org()
    admin = _user(org, admin=True)
    taken = f"taken_{_hex()}"
    _user(org, username=taken)
    r = _create(admin, login={"username": taken.upper()})
    assert r.status_code == 409 and r.json()["detail"] == "Username already taken"
    # The default username (the email) taken as someone's username: 409 as well.
    email = f"clash_{_hex()}@example.com"
    _user(org, username=email)
    r = _create(admin, email=email)
    assert r.status_code == 409 and r.json()["detail"] == "Username already taken"


def test_create_keeps_explicit_values_and_update_can_change_them():
    org = _org()
    admin = _user(org, admin=True)
    manager = _user(org)
    other = _user(org)
    name = f"own_{_hex()}"
    r = _create(admin, login={"username": name}, employment_information={"reporting_manager_id": manager.id})
    assert r.status_code == 201, r.text
    staff_id = r.json()["id"]
    assert r.json()["login_security"]["username"] == name
    assert r.json()["employment_information"]["reporting_manager_id"] == manager.id
    new = f"edit_{_hex()}"
    r = client.patch(f"/users/{staff_id}", json={
        "login_security": {"username": new},
        "employment_information": {"reporting_manager_id": other.id},
    }, headers=_auth(admin))
    assert r.status_code == 200, r.text
    assert r.json()["login_security"]["username"] == new
    assert r.json()["employment_information"]["reporting_manager_id"] == other.id
    # A blank username on edit leaves it alone.
    r = client.patch(f"/users/{staff_id}", json={"login_security": {"username": ""}}, headers=_auth(admin))
    assert r.status_code == 200, r.text
    assert r.json()["login_security"]["username"] == new


# ------------------------------ 3. attendance summary ------------------------------


def _check_in(org: Organization, user: User, day: date, out: bool = False) -> None:
    with SessionLocal() as db:
        db.add(Attendance(
            organization_id=org.id, user_id=user.id, day=day,
            office_check_in=datetime(day.year, day.month, day.day, 4, 0, tzinfo=timezone.utc),
            final_check_out=datetime(day.year, day.month, day.day, 12, 0, tzinfo=timezone.utc) if out else None,
        ))
        db.commit()


def test_summary_example_9_staff_2_attended():
    org = _org()
    admin = _user(org, admin=True)
    staff = [_user(org) for _ in range(9)]
    _user(org, active=False)  # inactive: not counted
    day = date(2026, 12, 20)
    _check_in(org, staff[0], day, out=True)
    _check_in(org, staff[1], day)
    _check_in(org, admin, day)  # the admin's own login is not staff attendance
    _check_in(org, staff[2], date(2026, 12, 19))  # another day
    r = client.get("/attendance/summary", params={"date": "2026-12-20"}, headers=_auth(admin))
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["date"] == "2026-12-20"
    assert (body["total_staff"], body["attended"], body["not_attended"]) == (9, 2, 7)
    assert body["attendance_percentage"] == 22.22
    assert {s["id"] for s in body["attended_staff"]} == {staff[0].id, staff[1].id}
    assert len(body["not_attended_staff"]) == 7
    first = next(s for s in body["attended_staff"] if s["id"] == staff[0].id)
    assert first["login"] is not None and first["logout"] is not None


def test_summary_zero_staff_and_default_date():
    org = _org()
    admin = _user(org, admin=True)
    r = client.get("/attendance/summary", headers=_auth(admin))
    assert r.status_code == 200, r.text
    body = r.json()
    with SessionLocal() as db:
        today = business_time.today(business_time.org_timezone(db, org.id))
    assert body["date"] == today.isoformat()
    assert (body["total_staff"], body["attended"], body["not_attended"], body["attendance_percentage"]) == (0, 0, 0, 0)


def test_summary_ignores_other_firms():
    org, other = _org(), _org()
    admin = _user(org, admin=True)
    mine = _user(org)
    theirs = [_user(other) for _ in range(3)]
    day = date(2026, 12, 21)
    _check_in(org, mine, day)
    for u in theirs:
        _check_in(other, u, day)
    body = client.get("/attendance/summary", params={"date": "2026-12-21"}, headers=_auth(admin)).json()
    assert (body["total_staff"], body["attended"], body["not_attended"], body["attendance_percentage"]) == (1, 1, 0, 100.0)


def test_summary_permission_and_bad_date():
    org = _org()
    admin = _user(org, admin=True)
    staff = _user(org)
    assert client.get("/attendance/summary", headers=_auth(staff)).status_code == 403
    assert client.get("/attendance/summary").status_code in (401, 403)
    assert client.get("/attendance/summary", params={"date": "20-12-2026"}, headers=_auth(admin)).status_code == 400


# ------------------------------ 4. Staff Detail times ------------------------------


def _find_attendance(node):
    if isinstance(node, dict):
        if isinstance(node.get("attendance"), dict) and "check_in" in node["attendance"]:
            return node["attendance"]
        for value in node.values():
            found = _find_attendance(value)
            if found is not None:
                return found
    elif isinstance(node, list):
        for value in node:
            found = _find_attendance(value)
            if found is not None:
                return found
    return None


def _parse(ts: str) -> datetime:
    moment = datetime.fromisoformat(ts.replace("Z", "+00:00"))
    return moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)


def test_staff_detail_follows_admin_create_and_patch(monkeypatch):
    org = _org()
    admin = _user(org, admin=True)
    staff = _user(org)
    with SessionLocal() as db:
        tz = business_time.org_timezone(db, org.id)
        today = business_time.today(tz)
    # PATCH refuses a future logout (G5): run as if it were the end of today.
    from app.routers import attendance as attendance_router
    monkeypatch.setattr(attendance_router, "_now", lambda: business_time.day_end(today, tz))
    login = datetime(today.year, today.month, today.day, 3, 30, tzinfo=timezone.utc)
    r = client.post("/attendance", json={
        "user_id": staff.id, "date": today.isoformat(), "office_check_in": login.isoformat(),
    }, headers=_auth(admin))
    assert r.status_code == 201, r.text
    row_id = r.json()["id"]

    att = _find_attendance(client.get(f"/users/{staff.id}/overview", headers=_auth(admin)).json())
    assert att is not None
    assert _parse(att["check_in"]) == login and att["check_out"] is None
    assert att["status"] == "checked_in"

    logout = datetime(today.year, today.month, today.day, 12, 15, tzinfo=timezone.utc)
    new_login = datetime(today.year, today.month, today.day, 3, 45, tzinfo=timezone.utc)
    r = client.patch(f"/attendance/{row_id}", json={
        "office_check_in": new_login.isoformat(), "final_check_out": logout.isoformat(),
    }, headers=_auth(admin))
    assert r.status_code == 200, r.text
    att = _find_attendance(client.get(f"/users/{staff.id}/overview", headers=_auth(admin)).json())
    assert _parse(att["check_in"]) == new_login and _parse(att["check_out"]) == logout
    assert att["status"] == "checked_out"
