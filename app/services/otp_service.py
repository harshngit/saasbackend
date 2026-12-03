"""Staff mobile OTP login: MSG91 SendOTP calls.

MSG91 generates, sends, expires and checks the code -- this backend never sees or stores it
beyond passing the user's attempt through. Calls go to the MSG91 OTP v5 REST API with
`requests`, the same way google_auth_service talks to Google.

Provider errors are mapped to the agreed statuses and sanitized: MSG91's own messages, the
AuthKey (sent only in a header), the code and the full phone number are never logged or
returned. Errors are reduced to a fixed category before anything is logged.
"""
import logging

import requests as http_requests

from app.core.config import settings
from app.core.phone import mask

logger = logging.getLogger("crm.otp")

_BASE_URL = "https://control.msg91.com/api/v5/otp"
_TIMEOUT_SECONDS = 10
_OTP_LENGTH = 6  # the router requires 6 digits; MSG91's default is 4

UNAVAILABLE = "Phone login is temporarily unavailable"


class OtpError(Exception):
    """OTP login cannot proceed. `status_code` is what the endpoint answers with."""

    def __init__(self, message: str, status_code: int) -> None:
        super().__init__(message)
        self.message = message
        self.status_code = status_code


def require_configured() -> None:
    """Fail closed: no MSG91 settings, no OTP login (other sign-in methods are unaffected)."""
    if not settings.msg91_configured:
        raise OtpError("Phone login not configured", status_code=503)


def _mobile(e164: str) -> str:
    """+919876543210 -> 919876543210 (MSG91 wants the country code, no plus)."""
    return e164.lstrip("+")


def _request(method: str, url: str, params: dict, label: str, e164: str) -> http_requests.Response:
    """One MSG91 call. The AuthKey travels only in the header and is never logged."""
    headers = {"authkey": settings.msg91_auth_key.strip(), "accept": "application/json"}
    try:
        return http_requests.request(method, url, params=params, headers=headers, timeout=_TIMEOUT_SECONDS)
    except http_requests.RequestException as exc:
        logger.warning("MSG91 %s for %s request failed: %s", label, mask(e164), type(exc).__name__)
        raise OtpError(UNAVAILABLE, status_code=502) from exc


def _json(response: http_requests.Response) -> dict:
    try:
        body = response.json()
    except ValueError:
        return {}
    return body if isinstance(body, dict) else {}


def _category(message: object) -> str:
    """Reduce MSG91's free-text error to a fixed category; the raw text is never kept or logged."""
    text = str(message or "").lower()
    if "limit" in text:
        return "limit"
    if "already verified" in text:
        return "used"
    if "expire" in text:
        return "expired"
    if "not match" in text or "invalid otp" in text or "otp not" in text:
        return "mismatch"
    if "mobile" in text:
        return "mobile"
    if "auth" in text or "template" in text:
        return "config"
    return "other"


def _outcome(response: http_requests.Response) -> tuple[bool, str]:
    """(success, category). Success needs HTTP 200 and body type == "success"."""
    body = _json(response)
    if response.status_code == 200 and body.get("type") == "success":
        return True, "success"
    if body.get("type") == "error":
        return False, _category(body.get("message"))
    return False, "other"


def start_verification(e164: str) -> None:
    """Ask MSG91 to text a 6-digit code to `e164`. Raises OtpError on any failure."""
    response = _request(
        "POST",
        _BASE_URL,
        {
            "template_id": settings.msg91_otp_template_id.strip(),
            "mobile": _mobile(e164),
            "otp_length": _OTP_LENGTH,
            "otp_expiry": settings.msg91_otp_expiry_minutes,
        },
        "send",
        e164,
    )
    ok, category = _outcome(response)
    if ok:
        return
    logger.warning("MSG91 send for %s failed: HTTP %s (%s)", mask(e164), response.status_code, category)
    if category == "limit":
        raise OtpError("Too many OTP requests. Please try again later.", status_code=429)
    if category == "mobile":
        raise OtpError("Invalid phone number or OTP", status_code=400)
    raise OtpError(UNAVAILABLE, status_code=502)


def check_verification(e164: str, code: str) -> bool:
    """True only when MSG91 approves `code` for this very number.

    False for a wrong, expired, already-used or over-attempted code (the user's failed
    attempt). Raises OtpError (502) for any other provider or network failure.
    """
    response = _request("GET", f"{_BASE_URL}/verify", {"otp": code, "mobile": _mobile(e164)}, "verify", e164)
    ok, category = _outcome(response)
    if ok:
        return True
    logger.warning("MSG91 verify for %s failed: HTTP %s (%s)", mask(e164), response.status_code, category)
    if category in ("mismatch", "expired", "used", "limit"):
        return False
    raise OtpError(UNAVAILABLE, status_code=502)
