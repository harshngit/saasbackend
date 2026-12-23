"""POST /auth/apple (Sign in with Apple), without a real Apple account.

Each test signs identity tokens with an RSA key generated here and serves a fake JWKS in
place of https://appleid.apple.com/auth/keys (requests.get is patched), so the real
verification code path (signature, kid, iss, aud, exp, nonce) runs unchanged.
"""
import hashlib
import json
import os
import sys
import time
import uuid
from unittest.mock import MagicMock, patch

sys.path.insert(0, os.path.abspath("."))

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi.testclient import TestClient

from app.core.config import settings
from app.core.database import Base, SessionLocal, auto_add_missing_columns, engine
from app.core.security import hash_password
from app.main import app
from app.models import OAuthRegistrationTicket, Organization, User, UserRole
from app.services import apple_auth_service, auth_service, org_service

Base.metadata.create_all(bind=engine)
for _table_name in ("oauth_registration_tickets", "oauth_exchange_tickets"):
    Base.metadata.tables[_table_name].create(bind=engine, checkfirst=True)
auto_add_missing_columns()

client = TestClient(app, follow_redirects=False)

BUNDLE_ID = settings.apple_bundle_id
ISSUER = "https://appleid.apple.com"
KEYS_PATCH = "app.services.apple_auth_service.http_requests.get"


def _new_key(kid: str):
    private = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    public_jwk = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(private.public_key()))
    public_jwk.update({"kid": kid, "alg": "RS256", "use": "sig"})
    return private, public_jwk


KEY_A, JWK_A = _new_key("kid-a")
KEY_B, JWK_B = _new_key("kid-b")
KEY_OTHER, _ = _new_key("kid-a")  # same kid, key Apple never published


def _jwks_response(*jwks):
    resp = MagicMock()
    resp.status_code = 200
    resp.raise_for_status.return_value = None
    resp.json.return_value = {"keys": list(jwks)}
    return resp


@pytest.fixture(autouse=True)
def _fresh_key_cache():
    apple_auth_service.reset_key_cache()
    yield
    apple_auth_service.reset_key_cache()


def _token(sub: str, *, nonce: str = "raw-nonce", email: str | None = None, email_verified=True,
           iss: str = ISSUER, aud: str | None = None, exp_in: int = 600, kid: str = "kid-a", key=None,
           nonce_claim: str | None = None) -> str:
    now = int(time.time())
    claims = {
        "iss": iss,
        "aud": aud or BUNDLE_ID,
        "exp": now + exp_in,
        "iat": now - 5,
        "sub": sub,
        "nonce": nonce_claim if nonce_claim is not None else hashlib.sha256(nonce.encode()).hexdigest(),
        "nonce_supported": True,
    }
    if email is not None:
        claims["email"] = email
        claims["email_verified"] = email_verified
    return jwt.encode(claims, key or KEY_A, algorithm="RS256", headers={"kid": kid})


def _post(token: str, nonce: str = "raw-nonce", **extra):
    with patch(KEYS_PATCH, return_value=_jwks_response(JWK_A)) as get:
        res = client.post("/auth/apple", json={"identity_token": token, "nonce": nonce, **extra})
    return res, get


def _user(email: str, *, is_active: bool = True, apple_sub: str | None = None, name: str = "Existing User") -> User:
    db = SessionLocal()
    try:
        org = Organization(name=f"Org {uuid.uuid4().hex[:6]}", email=f"org_{uuid.uuid4().hex[:6]}@example.com")
        org_service.start_trial(db, org)
        db.add(org)
        db.flush()
        user = User(organization_id=org.id, name=name, email=email, password_hash=hash_password("Password@123"),
                    role=UserRole.ADMIN, system_role="admin", is_active=is_active, apple_sub=apple_sub)
        db.add(user)
        db.commit()
        db.refresh(user)
        return user
    finally:
        db.close()


def _reload(user_id: str) -> User:
    db = SessionLocal()
    try:
        return db.get(User, user_id)
    finally:
        db.close()


def _sub() -> str:
    return f"001234.{uuid.uuid4().hex}.0101"


def _email() -> str:
    return f"apple_{uuid.uuid4().hex[:10]}@example.com"


# --- login, linking, registration ---------------------------------------------------------

def test_valid_login_by_apple_sub():
    sub = _sub()
    user = _user(_email(), apple_sub=sub)
    res, _ = _post(_token(sub))  # no email in the token: matched by sub alone
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["user"]["id"] == user.id
    assert body["tokens"]["access_token"] and body["tokens"]["refresh_token"]
    assert body["organization"]["id"] == user.organization_id


def test_links_existing_user_by_email_case_insensitive():
    email = _email()
    user = _user(email.upper())
    sub = _sub()
    res, _ = _post(_token(sub, email=email))
    assert res.status_code == 200, res.text
    assert res.json()["user"]["id"] == user.id
    assert _reload(user.id).apple_sub == sub
    # Next sign-in, no email in the token, still the same user via apple_sub.
    res2, _ = _post(_token(sub))
    assert res2.status_code == 200 and res2.json()["user"]["id"] == user.id


def test_unverified_email_is_never_linked():
    email = _email()
    user = _user(email)
    res, _ = _post(_token(_sub(), email=email, email_verified=False))
    assert res.status_code == 400
    assert res.json()["detail"]["error"] == "apple_email_required"
    assert _reload(user.id).apple_sub is None


def test_unknown_identity_returns_registration_required():
    email, sub = _email(), _sub()
    res, _ = _post(_token(sub, email=email), first_name="Asha", last_name="Rao")
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["status"] == "registration_required"
    assert body["registration_code"]
    db = SessionLocal()
    try:
        assert db.query(User).filter(User.email == email).first() is None  # nothing created
    finally:
        db.close()
    info = client.post("/auth/google/registration-info", json={"registration_code": body["registration_code"]})
    assert info.status_code == 200
    assert info.json() == {"email": email, "name": "Asha Rao"}


def test_request_email_is_never_trusted():
    victim = _user(_email())
    res, _ = _post(_token(_sub()), email=victim.email)  # token has no email
    assert res.status_code == 400
    assert _reload(victim.id).apple_sub is None


def test_first_sign_in_data_saved_once():
    """Name/email from the request only prefill the first registration ticket; on later
    sign-ins of a linked user they never change the account."""
    email, sub = _email(), _sub()
    res, _ = _post(_token(sub, email=email), first_name="First", last_name="Name", email=email)
    code = res.json()["registration_code"]

    done = client.post("/auth/google/complete-registration", json={
        "registration_code": code,
        "organization_name": f"Apple Firm {uuid.uuid4().hex[:6]}",
        "admin_name": "First Name",
        "password": "Password123",
    })
    assert done.status_code == 201, done.text
    user_id = done.json()["user"]["id"]
    created = _reload(user_id)
    assert created.apple_sub == sub and created.google_id is None
    assert created.email == email and created.name == "First Name"

    res2, _ = _post(_token(sub, email=email), first_name="Other", last_name="Person", email="x@example.com")
    assert res2.status_code == 200 and res2.json()["user"]["id"] == user_id
    after = _reload(user_id)
    assert after.name == "First Name" and after.email == email
    db = SessionLocal()
    try:
        tickets = db.query(OAuthRegistrationTicket).filter(OAuthRegistrationTicket.google_sub == sub).all()
        assert len(tickets) == 1 and tickets[0].provider == "apple"
    finally:
        db.close()


# --- token checks: all answer 401 with the same generic message ---------------------------

def _assert_invalid(res):
    assert res.status_code == 401, res.text
    assert res.json()["detail"] == apple_auth_service.INVALID_TOKEN


def test_wrong_issuer():
    _assert_invalid(_post(_token(_sub(), iss="https://evil.example.com"))[0])


def test_wrong_audience():
    _assert_invalid(_post(_token(_sub(), aud="com.other.app"))[0])


def test_expired_token():
    _assert_invalid(_post(_token(_sub(), exp_in=-60))[0])


def test_wrong_nonce():
    _assert_invalid(_post(_token(_sub(), nonce="raw-nonce"), nonce="different-nonce")[0])


def test_raw_nonce_in_claim_is_rejected():
    _assert_invalid(_post(_token(_sub(), nonce_claim="raw-nonce"), nonce="raw-nonce")[0])


def test_bad_signature():
    _assert_invalid(_post(_token(_sub(), key=KEY_OTHER))[0])


def test_garbage_token():
    _assert_invalid(_post("not.a.jwt")[0])


def test_unknown_kid_refetches_once_then_401():
    _post(_token(_sub()))  # warm the cache with kid-a
    with patch(KEYS_PATCH, return_value=_jwks_response(JWK_A)) as get:
        res = client.post("/auth/apple", json={"identity_token": _token(_sub(), kid="kid-b", key=KEY_B),
                                               "nonce": "raw-nonce"})
    _assert_invalid(res)
    assert get.call_count == 0  # cache is seconds old: no refetch storm


def test_unknown_kid_found_after_refetch():
    sub = _sub()
    user = _user(_email(), apple_sub=sub)
    with patch(KEYS_PATCH, side_effect=[_jwks_response(JWK_A), _jwks_response(JWK_A, JWK_B)]) as get:
        client.post("/auth/apple", json={"identity_token": _token(_sub()), "nonce": "raw-nonce"})
        # Make the cache older than the refetch guard, as if Apple rotated keys later.
        apple_auth_service._fetched_at -= apple_auth_service.UNKNOWN_KID_REFETCH_SECONDS + 1
        res = client.post("/auth/apple", json={"identity_token": _token(sub, kid="kid-b", key=KEY_B),
                                               "nonce": "raw-nonce"})
    assert res.status_code == 200, res.text
    assert res.json()["user"]["id"] == user.id
    assert get.call_count == 2


def test_apple_keys_unavailable_returns_503():
    with patch(KEYS_PATCH, side_effect=ConnectionError("down")):
        res = client.post("/auth/apple", json={"identity_token": _token(_sub()), "nonce": "raw-nonce"})
    assert res.status_code == 503
    assert "down" not in res.text


def test_apple_keys_http_error_returns_503():
    bad = MagicMock()
    bad.raise_for_status.side_effect = RuntimeError("HTTP 500")
    with patch(KEYS_PATCH, return_value=bad):
        res = client.post("/auth/apple", json={"identity_token": _token(_sub()), "nonce": "raw-nonce"})
    assert res.status_code == 503


# --- account states ------------------------------------------------------------------------

def test_deactivated_user_linked_by_sub_gets_403():
    sub = _sub()
    _user(_email(), apple_sub=sub, is_active=False)
    res, _ = _post(_token(sub))
    assert res.status_code == 403


def test_deactivated_user_matched_by_email_gets_403_and_is_not_linked():
    email = _email()
    user = _user(email, is_active=False)
    res, _ = _post(_token(_sub(), email=email))
    assert res.status_code == 403
    assert _reload(user.id).apple_sub is None


def test_email_linked_to_another_apple_id_is_409():
    email, other_sub = _email(), _sub()
    user = _user(email, apple_sub=other_sub)
    res, _ = _post(_token(_sub(), email=email))
    assert res.status_code == 409
    assert res.json()["detail"]["error"] == "apple_identity_conflict"
    assert _reload(user.id).apple_sub == other_sub  # never overwritten


def test_token_is_never_logged(caplog):
    token = _token(_sub(), aud="com.other.app")
    with caplog.at_level("DEBUG"):
        _post(token)
    assert token not in caplog.text
    assert token.split(".")[1] not in caplog.text


def test_google_registration_still_links_google_id():
    """Regression: a Google ticket (default provider) still sets google_id, not apple_sub."""
    db = SessionLocal()
    try:
        email, gsub = _email(), f"g-{uuid.uuid4().hex}"
        code = auth_service.create_registration_ticket(db, google_sub=gsub, google_email=email, google_name="G")
    finally:
        db.close()
    done = client.post("/auth/google/complete-registration", json={
        "registration_code": code,
        "organization_name": f"Google Firm {uuid.uuid4().hex[:6]}",
        "admin_name": "G User",
        "password": "Password123",
    })
    assert done.status_code == 201, done.text
    created = _reload(done.json()["user"]["id"])
    assert created.google_id == gsub and created.apple_sub is None
