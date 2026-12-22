"""Sign in with Apple: verify an Apple identity token (JWT) for POST /auth/apple.

Apple signs identity tokens with RS256 keys published at APPLE_KEYS_URL. The keys are
kept in memory for KEYS_TTL_SECONDS; a token whose `kid` is not in the cache triggers
one refetch (at most once every UNKNOWN_KID_REFETCH_SECONDS, so junk tokens cannot make
every request call Apple).

Never logs the token, its claims or the nonce: only exception class names.
"""

import hashlib
import hmac
import logging
import threading
import time
from typing import Any

import jwt
import requests as http_requests

from app.core.config import settings

logger = logging.getLogger("crm.auth.apple")

APPLE_KEYS_URL = "https://appleid.apple.com/auth/keys"
APPLE_ISSUER = "https://appleid.apple.com"
KEYS_TTL_SECONDS = 6 * 60 * 60
UNKNOWN_KID_REFETCH_SECONDS = 60
_FETCH_TIMEOUT_SECONDS = 5

# The one answer any bad token gets: it never says which check failed.
INVALID_TOKEN = "Invalid Apple identity token"
KEYS_UNAVAILABLE = "Sign in with Apple is temporarily unavailable. Please try again."


class AppleAuthError(Exception):
    def __init__(self, message: str, status_code: int = 401) -> None:
        super().__init__(message)
        self.message = message
        self.status_code = status_code


_lock = threading.Lock()
_keys: dict[str, jwt.PyJWK] = {}
_fetched_at: float = 0.0


def reset_key_cache() -> None:
    """Forget the cached Apple keys (tests)."""
    global _keys, _fetched_at
    with _lock:
        _keys = {}
        _fetched_at = 0.0


def _fetch_keys() -> dict[str, jwt.PyJWK]:
    try:
        response = http_requests.get(APPLE_KEYS_URL, timeout=_FETCH_TIMEOUT_SECONDS)
        response.raise_for_status()
        raw_keys = response.json().get("keys") or []
    except Exception as exc:  # noqa: BLE001 - network, HTTP status or JSON
        logger.warning("Apple public keys could not be fetched: %s", type(exc).__name__)
        raise AppleAuthError(KEYS_UNAVAILABLE, status_code=503) from None

    keys: dict[str, jwt.PyJWK] = {}
    for jwk in raw_keys:
        if not isinstance(jwk, dict) or jwk.get("kty") != "RSA" or not jwk.get("kid"):
            continue
        try:
            keys[str(jwk["kid"])] = jwt.PyJWK(jwk, algorithm="RS256")
        except Exception:  # noqa: BLE001 - one malformed key must not hide the others
            continue
    if not keys:
        logger.warning("Apple public keys response held no usable RSA key")
        raise AppleAuthError(KEYS_UNAVAILABLE, status_code=503)
    return keys


def _signing_key(kid: str) -> jwt.PyJWK:
    global _keys, _fetched_at
    with _lock:
        now = time.monotonic()
        fresh = bool(_keys) and now - _fetched_at < KEYS_TTL_SECONDS
        if fresh and kid in _keys:
            return _keys[kid]
        if fresh and now - _fetched_at < UNKNOWN_KID_REFETCH_SECONDS:
            # Just fetched and the kid is still not there: refetching again would not help.
            raise AppleAuthError(INVALID_TOKEN)
        try:
            _keys = _fetch_keys()
            _fetched_at = now
        except AppleAuthError:
            if kid in _keys:  # Apple unreachable: a key we already trusted still verifies
                return _keys[kid]
            raise
        key = _keys.get(kid)
    if key is None:
        raise AppleAuthError(INVALID_TOKEN)
    return key


def _is_true(value: Any) -> bool:
    return value is True or str(value).strip().lower() == "true"


def nonce_hash(raw_nonce: str) -> str:
    return hashlib.sha256(raw_nonce.encode("utf-8")).hexdigest()


def verify_identity_token(identity_token: str, raw_nonce: str) -> dict[str, Any]:
    """Verify an Apple identity token. Returns {"sub", "email" (lowercased or None),
    "email_verified", "is_private_email"}. Raises AppleAuthError: 401 for any invalid
    token, 503 when Apple's keys cannot be fetched."""
    audience = (settings.apple_bundle_id or "").strip()
    if not audience:
        logger.error("Sign in with Apple attempted without APPLE_BUNDLE_ID configured")
        raise AppleAuthError(KEYS_UNAVAILABLE, status_code=503)
    if not identity_token or not raw_nonce:
        raise AppleAuthError(INVALID_TOKEN)

    try:
        header = jwt.get_unverified_header(identity_token)
    except jwt.PyJWTError:
        raise AppleAuthError(INVALID_TOKEN) from None
    kid = header.get("kid")
    if header.get("alg") != "RS256" or not isinstance(kid, str) or not kid:
        raise AppleAuthError(INVALID_TOKEN)

    key = _signing_key(kid)
    try:
        claims = jwt.decode(
            identity_token,
            key.key,
            algorithms=["RS256"],
            audience=audience,
            issuer=APPLE_ISSUER,
            options={"require": ["iss", "aud", "exp", "sub"]},
        )
    except jwt.PyJWTError as exc:
        logger.info("Apple identity token rejected: %s", type(exc).__name__)
        raise AppleAuthError(INVALID_TOKEN) from None

    token_nonce = claims.get("nonce")
    if not isinstance(token_nonce, str) or not hmac.compare_digest(
        token_nonce.encode("utf-8"), nonce_hash(raw_nonce).encode("utf-8")
    ):
        logger.info("Apple identity token rejected: nonce mismatch")
        raise AppleAuthError(INVALID_TOKEN)

    sub = claims.get("sub")
    if not isinstance(sub, str) or not sub.strip():
        raise AppleAuthError(INVALID_TOKEN)

    email = claims.get("email")
    email = str(email).strip().lower() if isinstance(email, str) and email.strip() else None
    return {
        "sub": sub.strip(),
        "email": email,
        "email_verified": _is_true(claims.get("email_verified")),
        "is_private_email": _is_true(claims.get("is_private_email")),
    }
