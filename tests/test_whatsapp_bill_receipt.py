"""Customer WhatsApp bill (on order placement) and receipts (on every order payment) via MSG91.

MSG91 is mocked at the HTTP boundary (requests.post in whatsapp_service): nothing real is
sent. Background sends are run inline so the tests can see the result."""
import os
import sys
import uuid
from unittest.mock import MagicMock, patch

import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

import requests  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from app.core.config import settings  # noqa: E402
from app.core.database import Base, SessionLocal, auto_add_missing_columns, engine  # noqa: E402
from app.core.security import create_access_token, hash_password  # noqa: E402
from app.main import app  # noqa: E402
from app.models import (  # noqa: E402
    CustomerPayment, Organization, OrganizationStatus, Plan, SalesOrder, User, UserRole, WhatsAppMessage,
)
from app.seed import seed_plans  # noqa: E402
from app.services import org_service, role_service, whatsapp_service  # noqa: E402

Base.metadata.create_all(bind=engine)
auto_add_missing_columns()
with SessionLocal() as _db:
    seed_plans(_db)

client = TestClient(app)
PHONE = "9876543210"


def _resp(status_code: int = 200, body: object = None) -> MagicMock:
    r = MagicMock()
    r.status_code = status_code
    if body is None:
        r.json.side_effect = ValueError("not json")
    else:
        r.json.return_value = body
    return r


OK = _resp(200, {"status": "success", "hasError": False, "data": "req-123"})


@pytest.fixture(autouse=True)
def wa(monkeypatch):
    """WhatsApp switched on and configured; sends inline; MSG91 mocked (returns OK)."""
    monkeypatch.setattr(whatsapp_service, "_submit", whatsapp_service._auto_send)
    with patch.multiple(settings, whatsapp_enabled=True, msg91_auth_key="test-key",
                        msg91_whatsapp_number="917981182186", public_base_url="https://api.example.com",
                        r2_account_id=""):
        with patch("app.services.whatsapp_service.http_requests.post", return_value=OK) as post:
            yield post


def _firm(plan: str = "Pro") -> dict:
    with SessionLocal() as db:
        org = Organization(name=f"Store {uuid.uuid4().hex[:6]}", email=f"o_{uuid.uuid4().hex[:8]}@example.com")
        org_service.start_trial(db, org)
        org.plan_id = db.query(Plan).filter(Plan.name == plan).first().id
        org.status = OrganizationStatus.ACTIVE
        db.add(org)
        db.flush()
        role_service.seed_default_roles(db, org.id)
        u = User(organization_id=org.id, name="admin", email=f"a_{uuid.uuid4().hex[:10]}@example.com",
                 password_hash=hash_password("Password@123"), role=UserRole.ADMIN, system_role="admin",
                 is_active=True, status="active")
        db.add(u)
        db.commit()
        h = {"Authorization": f"Bearer {create_access_token(u.id, 'admin', org.id)}"}
        return {"org_id": org.id, "org_name": org.name, "h": h}


def _customer(f: dict, phone: str | None = PHONE) -> dict:
    body = {"name": f"Rahul {uuid.uuid4().hex[:4]}"}
    if phone:
        body["phone"] = phone
    r = client.post("/customers", json=body, headers=f["h"])
    assert r.status_code == 201, r.text
    return {**r.json(), "name": body["name"]}


def _product(f: dict) -> dict:
    r = client.post("/products", json={"name": f"Earbuds {uuid.uuid4().hex[:4]}", "pricing": {"selling_price": 1000},
                                       "opening_stock": 100}, headers=f["h"])
    assert r.status_code == 201, r.text
    return r.json()


def _order(f: dict, customer: dict, qty: int = 1, **extra) -> dict:
    body = {"customer_id": customer["id"], "fulfilment_method": "delivery", "delivery_address": "1 MG Road",
            "items": [{"product_id": _product(f)["id"], "quantity": qty, "unit_price": 1000.0}]}
    body.update(extra)
    r = client.post("/orders", json=body, headers=f["h"])
    assert r.status_code == 201, r.text
    return r.json()


def _paid_order(f: dict, customer: dict, paid: float, qty: int = 1, method: str = "cash") -> dict:
    """An order placed with money taken at once (counter sale): its bill goes out."""
    status_ = "paid" if paid >= qty * 1000 else "partial"
    return _order(f, customer, qty=qty, fulfilment_method="pickup", delivery_method="takeaway",
                  payment_status=status_, paid_amount=paid, payment_method=method)


def _pay(f: dict, order: dict, amount: float, method: str = "cash"):  # noqa: ANN202
    return client.post(f"/orders/{order['id']}/payments", json={"amount": amount, "payment_method": method},
                       headers=f["h"])


def _messages(order_id: str) -> list[WhatsAppMessage]:
    with SessionLocal() as db:
        return (db.query(WhatsAppMessage).filter(WhatsAppMessage.order_id == order_id)
                .order_by(WhatsAppMessage.created_at).all())


def _sent_payload(post: MagicMock, index: int = -1) -> dict:
    return post.call_args_list[index].kwargs["json"]


def _template(payload: dict) -> dict:
    return payload["payload"]["template"]


def _components(payload: dict) -> dict:
    return _template(payload)["to_and_components"][0]["components"]


# ------------------------------------------------------------------ bill


def test_bill_sent_when_order_placed_with_a_payment(wa):
    f = _firm()
    c = _customer(f)
    order = _paid_order(f, c, paid=400)
    msgs = _messages(order["id"])
    assert [(m.kind, m.trigger, m.status) for m in msgs] == [("bill", "auto", "sent")]
    assert msgs[0].to_phone == f"+91{PHONE}" and msgs[0].provider_request_id == "req-123"
    assert msgs[0].document_url.startswith("/files/") and msgs[0].document_name == f"Bill-{order['order_number']}.pdf"

    payload = _sent_payload(wa)
    assert payload["integrated_number"] == "917981182186" and payload["content_type"] == "template"
    tpl = _template(payload)
    assert tpl["name"] == "order_bill_pdf" and tpl["language"]["code"] == "en"
    assert tpl["to_and_components"][0]["to"] == [f"91{PHONE}"]
    comp = _components(payload)
    assert comp["header_1"]["type"] == "document"
    assert comp["header_1"]["value"].startswith("https://api.example.com/files/")
    assert comp["header_1"]["filename"] == f"Bill-{order['order_number']}.pdf"
    # Approved text: "Hi {{1}}, your payment of ₹{{2}} for order {{3}} on {{4}} has been received
    # successfully. The bill for this purchase from {{5}} is attached for your reference."
    body = [comp[f"body_{i}"]["value"] for i in range(1, 6)]
    assert body[0] == c["name"] and body[1] == "400.00" and body[2] == order["order_number"]
    assert body[4] == f["org_name"] and len(body[3].split()) == 3  # e.g. "19 Nov 2026"
    assert "body_6" not in comp
    with SessionLocal() as db:
        doc, _, _ = whatsapp_service.build_bill(db, db.get(SalesOrder, order["id"]))
    assert doc["payment_summary"]["label"] == "PARTIALLY PAID"
    assert ("Balance Due", "₹600.00", True) in doc["payment_summary"]["rows"]
    assert wa.call_args.kwargs["headers"]["authkey"] == "test-key"

    # The stored PDF is a real PDF, reachable without a login (the link WhatsApp downloads)
    pdf = client.get(msgs[0].document_url)
    assert pdf.status_code == 200 and pdf.content.startswith(b"%PDF")


def test_order_paid_in_full_at_creation_gets_one_paid_bill_and_no_receipt(wa):
    f = _firm()
    order = _paid_order(f, _customer(f), paid=2000, qty=2, method="upi")
    msgs = _messages(order["id"])
    assert [(m.kind, m.status) for m in msgs] == [("bill", "sent")]
    with SessionLocal() as db:
        doc, values, _ = whatsapp_service.build_bill(db, db.get(SalesOrder, order["id"]))
    assert doc["headline"] == "Payment Received!" and doc["headline_amount"] == 2000
    assert doc["payment_summary"]["label"] == "FULLY PAID"
    assert ("wallet", "Payment Method", "UPI") in doc["info_rows"]


def test_unpaid_bill_shows_amount_due():
    f = _firm()
    order = _order(f, _customer(f))
    with SessionLocal() as db:
        doc, _, _ = whatsapp_service.build_bill(db, db.get(SalesOrder, order["id"]))
    assert doc["headline"] == "Order Confirmed!" and doc["payment_summary"]["label"] == "UNPAID"
    assert ("wallet", "Payment Method", "Not paid yet") in doc["info_rows"]


# ------------------------------------------------------------------ receipts


def test_partial_then_full_payment_each_get_a_receipt(wa):
    f = _firm()
    order = _order(f, _customer(f), qty=5)  # 5,000
    assert _pay(f, order, 2000).status_code == 200
    assert _pay(f, order, 3000, method="upi").status_code == 200
    msgs = _messages(order["id"])
    assert [(m.kind, m.status) for m in msgs] == [("bill", "skipped"), ("receipt", "sent"), ("receipt", "sent")]
    first, second = msgs[1], msgs[2]
    assert first.payment_id != second.payment_id

    receipt_payloads = [c.kwargs["json"] for c in wa.call_args_list if _template(c.kwargs["json"])["name"] == "order_receipt_pdf"]
    assert len(receipt_payloads) == 2
    assert _components(receipt_payloads[0])["body_2"]["value"] == "2,000.00"
    assert _components(receipt_payloads[1])["body_2"]["value"] == "3,000.00"
    assert _components(receipt_payloads[0])["header_1"]["filename"].startswith(f"Receipt-{order['order_number']}-")

    with SessionLocal() as db:
        o = db.get(SalesOrder, order["id"])
        p1, p2 = db.get(CustomerPayment, first.payment_id), db.get(CustomerPayment, second.payment_id)
        d1, _, _ = whatsapp_service.build_receipt(db, o, p1)
        d2, _, _ = whatsapp_service.build_receipt(db, o, p2)
    assert d1["payment_summary"]["label"] == "PARTIALLY PAID" and d1["headline_amount"] == 2000
    assert ("Balance Due", "₹3,000.00", True) in d1["payment_summary"]["rows"]
    assert d2["payment_summary"]["label"] == "FULLY PAID" and d2["headline_amount"] == 3000
    assert ("Balance Due", "₹0.00", True) in d2["payment_summary"]["rows"]
    assert ("wallet", "Payment Method", "UPI") in d2["info_rows"]


def test_payment_receipts_route_also_sends_a_receipt(wa):
    f = _firm()
    c = _customer(f)
    order = _order(f, c, qty=3)
    assert _pay(f, order, 1000).status_code == 200
    with SessionLocal() as db:
        inv = db.query(CustomerPayment).filter(CustomerPayment.order_id == order["id"]).first().invoice_id
    r = client.post("/payment-receipts", json={"invoice_reference_id": inv, "amount_received": 500,
                                                "payment_method": "cash"}, headers=f["h"])
    assert r.status_code == 201, r.text
    assert [m.kind for m in _messages(order["id"])] == ["bill", "receipt", "receipt"]


def test_failed_payment_sends_nothing(wa):
    f = _firm()
    order = _order(f, _customer(f))
    calls = wa.call_count
    assert _pay(f, order, 99999).status_code == 400
    assert wa.call_count == calls and [m.kind for m in _messages(order["id"])] == ["bill"]


# ------------------------------------------------------------------ when nothing is sent


def test_customer_without_mobile_is_skipped(wa):
    f = _firm()
    order = _order(f, _customer(f, phone=None))
    msgs = _messages(order["id"])
    assert [(m.status, m.error) for m in msgs] == [("skipped", whatsapp_service.NO_PHONE)]
    wa.assert_not_called()


def test_basic_plan_sends_nothing(wa):
    f = _firm("Basic")
    order = _order(f, _customer(f))
    assert _pay(f, order, 500).status_code == 200
    assert _messages(order["id"]) == [] and wa.call_count == 0
    st = client.get(f"/orders/{order['id']}/whatsapp", headers=f["h"]).json()
    assert st["available"] is False and "plan" in st["unavailable_reason"]
    r = client.post(f"/orders/{order['id']}/whatsapp/bill", headers=f["h"])
    assert r.status_code == 403 and r.json()["detail"]["code"] == "PLAN_FEATURE_NOT_AVAILABLE"


def test_switched_off_sends_nothing(wa):
    f = _firm()
    with patch.object(settings, "whatsapp_enabled", False):
        order = _order(f, _customer(f))
        assert _pay(f, order, 500).status_code == 200
        st = client.get(f"/orders/{order['id']}/whatsapp", headers=f["h"]).json()
        assert st["available"] is False
        assert client.post(f"/orders/{order['id']}/whatsapp/bill", headers=f["h"]).status_code == 503
    assert _messages(order["id"]) == [] and wa.call_count == 0


# ------------------------------------------------------------------ provider errors


@pytest.mark.parametrize("response, reason", [
    (_resp(200, {"status": "fail", "hasError": True, "errors": "Template not found"}), whatsapp_service.PROVIDER_CONFIG),
    (_resp(401, {"status": "fail", "hasError": True, "errors": "Invalid authkey"}), whatsapp_service.PROVIDER_CONFIG),
    (_resp(200, {"status": "fail", "hasError": True, "errors": "Invalid recipient number"}),
     whatsapp_service.NOT_ON_WHATSAPP),
    (_resp(200, None), whatsapp_service.PROVIDER_DOWN),
    (_resp(502, {"status": "fail"}), whatsapp_service.PROVIDER_DOWN),
])
def test_provider_errors_are_logged_sanitized_and_never_break_the_order(wa, response, reason):
    wa.return_value = response
    f = _firm()
    order = _paid_order(f, _customer(f), paid=500)   # the order itself still succeeds
    msgs = _messages(order["id"])
    assert [(m.status, m.error) for m in msgs] == [("failed", reason)]
    st = client.get(f"/orders/{order['id']}/whatsapp", headers=f["h"]).json()
    assert "Template not found" not in str(st) and "authkey" not in str(st).lower()


def test_network_error_is_provider_down(wa):
    wa.side_effect = requests.ConnectionError("boom")
    f = _firm()
    order = _paid_order(f, _customer(f), paid=500)
    assert [(m.status, m.error) for m in _messages(order["id"])] == [("failed", whatsapp_service.PROVIDER_DOWN)]


# ------------------------------------------------------------------ endpoints


def test_status_resend_and_pdfs(wa):
    f = _firm()
    order = _order(f, _customer(f), qty=2)
    assert _pay(f, order, 500).status_code == 200
    st = client.get(f"/orders/{order['id']}/whatsapp", headers=f["h"])
    assert st.status_code == 200, st.text
    body = st.json()
    assert body["available"] is True and [m["kind"] for m in body["messages"]] == ["receipt", "bill"]
    assert body["messages"][0]["to_phone"] == "+91******10"
    payment_id = body["messages"][0]["payment_id"]

    r = client.post(f"/orders/{order['id']}/whatsapp/bill", headers=f["h"])
    assert r.status_code == 200 and r.json()["trigger"] == "manual" and r.json()["status"] == "sent"
    r = client.post(f"/orders/{order['id']}/whatsapp/receipt", json={"payment_id": payment_id}, headers=f["h"])
    assert r.status_code == 200 and r.json()["kind"] == "receipt" and r.json()["payment_id"] == payment_id
    assert len(_messages(order["id"])) == 4  # 2 automatic + 2 manual

    bill = client.get(f"/orders/{order['id']}/bill/pdf", headers=f["h"])
    assert bill.status_code == 200 and bill.headers["content-type"] == "application/pdf"
    assert bill.content.startswith(b"%PDF") and "inline" in bill.headers["content-disposition"]
    rec = client.get(f"/orders/{order['id']}/payments/{payment_id}/receipt/pdf?download=true", headers=f["h"])
    assert rec.status_code == 200 and rec.content.startswith(b"%PDF")
    assert "attachment" in rec.headers["content-disposition"]


def test_endpoints_are_firm_scoped(wa):
    f, other = _firm(), _firm()
    order = _order(f, _customer(f))
    assert _pay(f, order, 300).status_code == 200
    payment_id = _messages(order["id"])[-1].payment_id
    for method, url in (("GET", f"/orders/{order['id']}/whatsapp"), ("GET", f"/orders/{order['id']}/bill/pdf"),
                        ("POST", f"/orders/{order['id']}/whatsapp/bill"),
                        ("GET", f"/orders/{order['id']}/payments/{payment_id}/receipt/pdf")):
        assert client.request(method, url, headers=other["h"]).status_code == 404, url
    other_order = _order(other, _customer(other))
    r = client.post(f"/orders/{other_order['id']}/whatsapp/receipt", json={"payment_id": payment_id},
                    headers=other["h"])
    assert r.status_code == 404


def test_automatic_send_happens_once_per_bill_and_payment(wa):
    f = _firm()
    order = _paid_order(f, _customer(f), paid=1000)
    whatsapp_service._auto_send("bill", f["org_id"], order["id"], None, None)
    assert len(_messages(order["id"])) == 1 and wa.call_count == 1


def test_request_matches_msg91_sample_including_namespace(wa):
    """Shape copied from MSG91's own code sample for order_receipt_pdf (Templates -> <>)."""
    f = _firm()
    with patch.object(settings, "msg91_wa_namespace", "c7ddacff_b771_4f4f_9cb3_a8bc648642f1"):
        order = _order(f, _customer(f), qty=2)
        assert _pay(f, order, 500).status_code == 200
    assert wa.call_args.args[0] == "https://api.msg91.com/api/v5/whatsapp/whatsapp-outbound-message/bulk/"
    payload = _sent_payload(wa)
    assert set(payload) == {"integrated_number", "content_type", "payload"}
    assert payload["payload"]["messaging_product"] == "whatsapp" and payload["payload"]["type"] == "template"
    tpl = _template(payload)
    assert tpl["name"] == "order_receipt_pdf"
    assert tpl["language"] == {"code": "en", "policy": "deterministic"}
    assert tpl["namespace"] == "c7ddacff_b771_4f4f_9cb3_a8bc648642f1"
    comp = _components(payload)
    assert set(comp) == {"header_1", "body_1", "body_2", "body_3", "body_4", "body_5"}
    assert set(comp["header_1"]) == {"filename", "type", "value"} and comp["header_1"]["type"] == "document"
    assert all(comp[f"body_{i}"]["type"] == "text" for i in range(1, 6))


def test_unpaid_order_bill_is_skipped_and_first_payment_gets_the_receipt(wa):
    """The approved bill text confirms a payment, so an unpaid order gets no bill message."""
    f = _firm()
    order = _order(f, _customer(f), qty=2)
    msgs = _messages(order["id"])
    assert [(m.kind, m.status, m.error) for m in msgs] == [("bill", "skipped", whatsapp_service.BILL_UNPAID)]
    assert wa.call_count == 0
    r = client.post(f"/orders/{order['id']}/whatsapp/bill", headers=f["h"])
    assert r.status_code == 200 and r.json()["status"] == "skipped" and r.json()["error"] == whatsapp_service.BILL_UNPAID
    assert client.get(f"/orders/{order['id']}/bill/pdf", headers=f["h"]).status_code == 200  # still downloadable
    assert _pay(f, order, 700).status_code == 200
    assert [(m.kind, m.status) for m in _messages(order["id"])][-1] == ("receipt", "sent")
    # Now that something is paid, a manual bill goes out with the paid amount
    r = client.post(f"/orders/{order['id']}/whatsapp/bill", headers=f["h"])
    assert r.json()["status"] == "sent"
    assert _components(_sent_payload(wa))["body_2"]["value"] == "700.00"
