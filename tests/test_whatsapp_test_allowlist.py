"""Client points 1229, D: WHATSAPP_TEST_ALLOWLIST (a DEV safety net). Set and not empty:
customer WhatsApp goes only to the listed numbers (normalised like the sender does); any other
number is recorded as "skipped" with a clear reason and MSG91 is never called. Empty / unset:
exactly as before. Logs show at most the last 4 digits. All numbers here are fake."""
import logging
import os
import sys
from unittest.mock import patch

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from app.core.config import settings  # noqa: E402
from app.services import whatsapp_service  # noqa: E402
from tests.test_delivery_payment_not_completed import (  # noqa: E402,F401  (wa: autouse fixture)
    PHONE, _bill_calls, _bills, _delivered, _firm, _partner, client, wa,
)

FAKE_OTHER = "9000000001"


def _send_bill(f, order_id):  # noqa: ANN001, ANN202
    return client.post(f"/orders/{order_id}/whatsapp/bill", json={}, headers=f["h"])


def _delivered_order(f):  # noqa: ANN001, ANN202
    """A delivered order with a balance due: the only state a manual bill is sent in (1229, part 1)."""
    order, _ = _delivered(f, _partner(f))
    return order


def test_allowlist_parsing_and_masking():
    with patch.object(settings, "whatsapp_test_allowlist", ""):
        assert whatsapp_service.test_allowlist() is None
        assert whatsapp_service.allowlisted("+919000000002") is True
    with patch.object(settings, "whatsapp_test_allowlist", " +91 90000-00002 , 09000000003,  ,junk "):
        allowed = whatsapp_service.test_allowlist()
        assert allowed == {"+919000000002", "+919000000003"}
        assert whatsapp_service.allowlisted("+919000000002") is True
        assert whatsapp_service.allowlisted("+919000000009") is False
        assert whatsapp_service.allowlisted(None) is False
    with patch.object(settings, "whatsapp_test_allowlist", "junk"):
        assert whatsapp_service.test_allowlist() == frozenset()    # set but nothing valid: allows nothing
        assert whatsapp_service.allowlisted("+919000000002") is False
    assert whatsapp_service.mask_last4("+919000001234") == "******1234"
    assert whatsapp_service.mask_last4(None) == "<none>"


def test_unlisted_number_is_skipped_and_never_sent(wa, caplog):
    f = _firm()
    with patch.object(settings, "whatsapp_test_allowlist", FAKE_OTHER), caplog.at_level(logging.INFO):
        order = _delivered_order(f)
        r = _send_bill(f, order["id"])
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "skipped"
    assert r.json()["error"] == whatsapp_service.NOT_ALLOWLISTED
    assert wa.call_count == 0
    assert PHONE not in caplog.text and PHONE[-4:] in caplog.text   # masked: last 4 digits only


def test_listed_number_is_sent(wa):
    f = _firm()
    order = _delivered_order(f)
    before = len(_bill_calls(wa))                                 # the automatic bill on confirm
    with patch.object(settings, "whatsapp_test_allowlist", f"{FAKE_OTHER}, +91 {PHONE}"):
        r = _send_bill(f, order["id"])
    assert r.status_code == 200 and r.json()["status"] == "sent", r.text
    assert len(_bill_calls(wa)) == before + 1


def test_empty_allowlist_changes_nothing(wa):
    f = _firm()
    order = _delivered_order(f)
    before = len(_bill_calls(wa))                                 # the automatic bill on confirm
    with patch.object(settings, "whatsapp_test_allowlist", "  "):
        r = _send_bill(f, order["id"])
    assert r.status_code == 200 and r.json()["status"] == "sent", r.text
    assert len(_bill_calls(wa)) == before + 1


def test_automatic_bill_respects_the_allowlist(wa):
    f = _firm()
    partner = _partner(f)
    with patch.object(settings, "whatsapp_test_allowlist", FAKE_OTHER):
        order, _ = _delivered(f, partner)
    rows = _bills(order["id"])
    assert [m.status for m in rows] == ["skipped"] and rows[0].error == whatsapp_service.NOT_ALLOWLISTED
    assert wa.call_count == 0


def test_sender_blocks_even_if_called_directly(wa):
    with patch.object(settings, "whatsapp_test_allowlist", FAKE_OTHER):
        ok, request_id, error = whatsapp_service._post_template("t", "+919000000002", "https://x/y.pdf", "y.pdf", [])
    assert (ok, request_id, error) == (False, None, whatsapp_service.NOT_ALLOWLISTED)
    assert wa.call_count == 0
