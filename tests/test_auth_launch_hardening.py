"""Auth launch hardening (live E2E findings):

1. Login throttle: failed logins (wrong password or unknown email alike) are counted per
   client IP + email and per client IP; past the limit the answer is 429 -- even for the
   right password -- until the window passes. A successful login resets the count.
2. Forgot password: same body for registered and unregistered addresses, no token in
   it, the email is sent after the response, and both paths do the same database work.
3. One password policy for register, reset-password and change-password.
4. Blocked organizations are told why: locked (trial / plan expired), suspended,
   inactive.
"""
import os
import sys
import uuid
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from fastapi.testclient import TestClient
from sqlalchemy import event

from app.core.config import settings
from app.core.database import Base, SessionLocal, auto_add_missing_columns, engine
from app.core.password_policy import validate_new_password
from app.core.security import create_access_token, hash_password
from app.main import app
from app.models import AuthRateLimitEvent, Organization, OrganizationStatus, PasswordResetToken, Plan, User, UserRole
from app.routers import auth as auth_router
from app.seed import seed_plans
from app.services import org_service, rate_limit_service

Base.metadata.create_all(bind=engine)
auto_add_missing_columns()
with SessionLocal() as _db:
    seed_plans(_db)

client = TestClient(app)
PASSWORD = "Password@123"
IP_HEADER = "X-Test-Client-IP"
GENERIC = "If that email is registered, a reset link has been sent."
THROTTLED = "Too many attempts. Please try again later."


@pytest.fixture(autouse=True)
def _ip_header(monkeypatch):
    # Each test sends its own client IP, so the per-IP counters never leak between tests.
    monkeypatch.setattr(settings, "client_ip_header", IP_HEADER)


def _ip() -> dict:
    return {IP_HEADER: f"10.{uuid.uuid4().int % 250}.{uuid.uuid4().int % 250}.{uuid.uuid4().int % 250}"}


def _org(status: OrganizationStatus = OrganizationStatus.ACTIVE) -> Organization:
    with SessionLocal() as db:
        org = Organization(name=f"Org {uuid.uuid4().hex[:8]}", email=f"org_{uuid.uuid4().hex[:8]}@example.com")
        org_service.start_trial(db, org)
        # Every feature on, so a 403 can only come from the organization's status.
        enterprise = db.query(Plan).filter(Plan.name == "Enterprise").first()
        org.plan_id = enterprise.id if enterprise else org.plan_id
        org.status = status
        db.add(org)
        db.commit()
        db.refresh(org)
        return org


def _admin(org: Organization | None = None, active: bool = True) -> User:
    org = org or _org()
    with SessionLocal() as db:
        user = User(
            organization_id=org.id, name="Admin", email=f"admin_{uuid.uuid4().hex[:10]}@example.com",
            password_hash=hash_password(PASSWORD), role=UserRole.ADMIN, system_role="admin",
            is_active=active, status="active" if active else "inactive",
        )
        db.add(user)
        db.commit()
        db.refresh(user)
        return user


def _auth(user: User) -> dict:
    return {"Authorization": f"Bearer {create_access_token(user.id, user.system_role, user.organization_id)}"}


def _login(email: str, password: str, headers: dict):
    return client.post("/auth/login", json={"email": email, "password": password}, headers=headers)


def _age_login_failures(minutes: int) -> None:
    """Move every recorded login failure `minutes` into the past (as if time passed)."""
    with SessionLocal() as db:
        db.query(AuthRateLimitEvent).filter(AuthRateLimitEvent.scope.like("login_failure_%")).update(
            {AuthRateLimitEvent.created_at: datetime.now(timezone.utc) - timedelta(minutes=minutes)},
            synchronize_session=False,
        )
        db.commit()


# ------------------------------------------------------------------ 1. login throttle

LIMIT = rate_limit_service.LOGIN_FAILURES_IP_EMAIL[0][0]


def test_normal_login_unaffected():
    user = _admin()
    r = _login(user.email, PASSWORD, _ip())
    assert r.status_code == 200, r.text
    assert r.json()["tokens"]["access_token"]


def test_repeated_wrong_password_eventually_429():
    user, h = _admin(), _ip()
    for _ in range(LIMIT):
        r = _login(user.email, "Wrong@1234", h)
        assert r.status_code == 401 and r.json() == {"detail": "Invalid email or password"}
    r = _login(user.email, "Wrong@1234", h)
    assert r.status_code == 429 and r.json() == {"detail": THROTTLED}
    assert r.headers.get("Retry-After") == str(rate_limit_service.LOGIN_RETRY_AFTER_SECONDS)
    # Throttled means throttled: the right password is not even checked.
    assert _login(user.email, PASSWORD, h).status_code == 429


def test_unknown_email_follows_same_policy():
    h = _ip()
    email = f"nobody_{uuid.uuid4().hex[:8]}@example.com"
    for _ in range(LIMIT):
        r = _login(email, "Wrong@1234", h)
        assert r.status_code == 401 and r.json() == {"detail": "Invalid email or password"}
    r = _login(email, "Wrong@1234", h)
    assert r.status_code == 429 and r.json() == {"detail": THROTTLED}


def test_throttle_key_is_normalized_email():
    user, h = _admin(), _ip()
    for i in range(LIMIT):
        variant = user.email.upper() if i % 2 else f"  {user.email}  ".strip()
        assert _login(variant, "Wrong@1234", h).status_code == 401
    assert _login(user.email.upper(), PASSWORD, h).status_code == 429


def test_other_ip_and_other_account_not_blocked():
    user, other, h = _admin(), _admin(), _ip()
    for _ in range(LIMIT + 1):
        _login(user.email, "Wrong@1234", h)
    assert _login(user.email, PASSWORD, _ip()).status_code == 200      # same account, other IP
    assert _login(other.email, PASSWORD, h).status_code == 200          # same IP, other account


def test_correct_password_works_after_window():
    user, h = _admin(), _ip()
    for _ in range(LIMIT + 1):
        _login(user.email, "Wrong@1234", h)
    assert _login(user.email, PASSWORD, h).status_code == 429
    _age_login_failures(16)
    assert _login(user.email, PASSWORD, h).status_code == 200


def test_successful_login_resets_failure_count():
    user, h = _admin(), _ip()
    for _ in range(LIMIT - 1):
        assert _login(user.email, "Wrong@1234", h).status_code == 401
    assert _login(user.email, PASSWORD, h).status_code == 200
    # The count started over: another LIMIT - 1 typos still do not throttle.
    for _ in range(LIMIT - 1):
        assert _login(user.email, "Wrong@1234", h).status_code == 401
    assert _login(user.email, PASSWORD, h).status_code == 200


def test_per_ip_limit_across_many_emails():
    h = _ip()
    ip_limit = rate_limit_service.LOGIN_FAILURES_IP[0][0]
    for i in range(ip_limit):
        assert _login(f"spray_{i}_{uuid.uuid4().hex[:6]}@example.com", "Wrong@1234", h).status_code == 401
    user = _admin()
    assert _login(user.email, PASSWORD, h).status_code == 429


def test_inactive_user_still_403_and_not_counted_as_failure():
    user, h = _admin(active=False), _ip()
    for _ in range(LIMIT + 2):
        r = _login(user.email, PASSWORD, h)
        assert r.status_code == 403 and r.json() == {"detail": "Account is deactivated"}


# ------------------------------------------------------------------ 2. forgot password


def _count_statements(fn):
    statements = []

    def _on(conn, cursor, statement, *args):
        statements.append(statement.split()[0].upper())

    event.listen(engine, "before_cursor_execute", _on)
    try:
        result = fn()
    finally:
        event.remove(engine, "before_cursor_execute", _on)
    return result, statements


def test_forgot_password_same_response_known_and_unknown_and_no_token():
    user = _admin()
    with patch.object(auth_router, "send_password_reset") as send, \
            patch.object(settings, "expose_reset_token", False):
        known = client.post("/auth/forgot-password", json={"email": user.email}, headers=_ip())
        unknown = client.post("/auth/forgot-password",
                              json={"email": f"ghost_{uuid.uuid4().hex[:8]}@example.com"}, headers=_ip())
    assert known.status_code == unknown.status_code == 200
    assert known.json() == unknown.json() == {"detail": GENERIC, "reset_token": None}
    assert set(known.headers) == set(unknown.headers)
    # Only the registered address gets an email, and it carries a real, single link.
    send.assert_called_once()
    assert send.call_args.kwargs["to"] == user.email
    assert send.call_args.kwargs["reset_link"]


def test_forgot_password_email_is_sent_after_the_response():
    """The send is a background task: the handler itself never calls the mail provider."""
    user = _admin()
    with patch.object(auth_router, "send_password_reset") as send, \
            patch("fastapi.BackgroundTasks.add_task") as add_task:
        r = client.post("/auth/forgot-password", json={"email": user.email}, headers=_ip())
    assert r.status_code == 200
    send.assert_not_called()
    add_task.assert_called_once()
    assert add_task.call_args.args[0] is auth_router._send_reset_email


def test_forgot_password_mail_failure_still_generic():
    user = _admin()
    with patch.object(auth_router, "send_password_reset", side_effect=RuntimeError("smtp down")):
        r = client.post("/auth/forgot-password", json={"email": user.email}, headers=_ip())
    assert r.status_code == 200 and r.json() == {"detail": GENERIC, "reset_token": None}


def test_forgot_password_known_and_unknown_do_same_database_work():
    user = _admin()
    with patch.object(auth_router, "send_password_reset"):
        _, known = _count_statements(
            lambda: client.post("/auth/forgot-password", json={"email": user.email}, headers=_ip()))
        _, unknown = _count_statements(
            lambda: client.post("/auth/forgot-password",
                                json={"email": f"ghost_{uuid.uuid4().hex[:8]}@example.com"}, headers=_ip()))
    assert len(known) == len(unknown), (known, unknown)
    # The unknown path writes nothing.
    with SessionLocal() as db:
        assert db.query(PasswordResetToken).filter(PasswordResetToken.user_id == user.id).count() == 1


# ------------------------------------------------------------------ 3. password policy

INVALID = ["12345678", "        ", "abcdefgh", "Short1", " Password1", "Password1 ", "a1" * 65]
VALID = ["Password123!", "Password@123", "NewPass@123", "StrongPass123", "abc12345", "pass word 1"]


@pytest.mark.parametrize("pw", INVALID)
def test_policy_rejects(pw):
    with pytest.raises(ValueError):
        validate_new_password(pw)


@pytest.mark.parametrize("pw", VALID)
def test_policy_accepts(pw):
    assert validate_new_password(pw) == pw


def _register(pw: str):
    return client.post("/auth/register", json={
        "email": f"reg_{uuid.uuid4().hex[:10]}@example.com", "organization_name": "Acme",
        "admin_name": "Owner", "password": pw,
    })


@pytest.mark.parametrize("pw", ["12345678", "        ", "abcdefgh", " Password1"])
def test_register_rejects_weak_password(pw):
    r = _register(pw)
    assert r.status_code == 422, r.text


def test_register_accepts_valid_password():
    assert _register("Password123!").status_code == 201


@pytest.mark.parametrize("pw", ["12345678", "        ", "abcdefgh"])
def test_change_password_rejects_weak(pw):
    user = _admin()
    r = client.post("/auth/change-password", json={"current_password": PASSWORD, "new_password": pw},
                    headers=_auth(user))
    assert r.status_code == 422, r.text


def test_change_password_accepts_valid():
    user = _admin()
    r = client.post("/auth/change-password", json={"current_password": PASSWORD, "new_password": "Brand@New1"},
                    headers=_auth(user))
    assert r.status_code == 200, r.text


@pytest.mark.parametrize("pw", ["12345678", "        ", "abcdefgh"])
def test_reset_password_rejects_weak_before_consuming_token(pw):
    user = _admin()
    from app.services import password_service
    with SessionLocal() as db:
        raw = password_service.create_reset_token(db, db.get(User, user.id))
    r = client.post("/auth/reset-password", json={"token": raw, "new_password": pw})
    assert r.status_code == 422, r.text
    # The token was not spent on a refused password: a valid one still works.
    r = client.post("/auth/reset-password", json={"token": raw, "new_password": "Brand@New1"})
    assert r.status_code == 200, r.text


def test_policy_error_message_is_readable():
    r = _register("12345678")
    assert "at least one letter" in r.text


def test_login_not_subject_to_policy():
    """Accounts created before the rule keep signing in."""
    org = _org()
    with SessionLocal() as db:
        user = User(organization_id=org.id, name="Old", email=f"old_{uuid.uuid4().hex[:8]}@example.com",
                    password_hash=hash_password("12345678"), role=UserRole.ADMIN, system_role="admin",
                    is_active=True, status="active")
        db.add(user)
        db.commit()
        email = user.email
    assert _login(email, "12345678", _ip()).status_code == 200


# ------------------------------------------------------------------ 4. org status messages


@pytest.mark.parametrize("status,message", [
    (OrganizationStatus.LOCKED, "Your trial has expired. Please upgrade your plan to continue."),
    (OrganizationStatus.SUSPENDED, "Your organization is suspended. Please contact support."),
    (OrganizationStatus.INACTIVE, "Your organization is inactive. Please contact support."),
])
def test_blocked_org_write_message(status, message):
    admin = _admin(_org(status))
    r = client.post("/roles", json={"name": "Nope"}, headers=_auth(admin))
    assert r.status_code == 403 and r.json() == {"detail": message}, r.text


def test_expired_trial_gets_locked_message():
    org = _org(OrganizationStatus.TRIAL)
    with SessionLocal() as db:
        row = db.get(Organization, org.id)
        row.trial_ends_at = datetime.now(timezone.utc) - timedelta(days=1)
        db.commit()
    admin = _admin(org)
    r = client.post("/roles", json={"name": "Nope"}, headers=_auth(admin))
    assert r.status_code == 403
    assert r.json()["detail"] == "Your trial has expired. Please upgrade your plan to continue."


@pytest.mark.parametrize("status", [OrganizationStatus.ACTIVE, OrganizationStatus.TRIAL])
def test_open_org_can_write(status):
    admin = _admin(_org(status))
    r = client.post("/roles", json={"name": f"Role {uuid.uuid4().hex[:6]}"}, headers=_auth(admin))
    assert r.status_code == 201, r.text


def test_locked_org_can_still_log_in_and_read():
    admin = _admin(_org(OrganizationStatus.LOCKED))
    assert _login(admin.email, PASSWORD, _ip()).status_code == 200
    assert client.get("/auth/me", headers=_auth(admin)).status_code == 200
