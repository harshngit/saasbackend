"""Customer WhatsApp receipts (on every order payment) and the invoice (when the order is
delivered) via MSG91. There is no bill message any more.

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
    CustomerPayment, Invoice, Organization, OrganizationStatus, Plan, SalesOrder, User, UserRole, WhatsAppMessage,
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
    """WhatsApp switched on and configured; sends inline; MSG91 mocked (returns OK).
    WHATSAPP_AUTO_SEND_INVOICES on: these tests cover the old automatic invoice send (now
    opt-in). The default (manual Send only) is in test_whatsapp_manual_invoice_send.py."""
    monkeypatch.setattr(whatsapp_service, "_submit", whatsapp_service._auto_send)
    with patch.multiple(settings, whatsapp_enabled=True, whatsapp_auto_send_invoices=True, msg91_auth_key="test-key",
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


def _invoiced_order(f: dict, customer: dict, qty: int = 1) -> dict:
    """Placed with payment still pending: the one-step flow invoices it at once."""
    return _order(f, customer, qty=qty, payment_status="pending")


def _paid_order(f: dict, customer: dict, paid: float, qty: int = 1, method: str = "cash") -> dict:
    """A counter sale: money taken and goods collected at once, so the order is delivered."""
    status_ = "paid" if paid >= qty * 1000 else "partial"
    return _order(f, customer, qty=qty, fulfilment_method="pickup", delivery_method="takeaway",
                  payment_status=status_, paid_amount=paid, payment_method=method)


def _pay(f: dict, order: dict, amount: float, method: str = "cash"):  # noqa: ANN202
    return client.post(f"/orders/{order['id']}/payments", json={"amount": amount, "payment_method": method},
                       headers=f["h"])


def _messages(order_id: str, kind: str | None = None) -> list[WhatsAppMessage]:
    with SessionLocal() as db:
        q = db.query(WhatsAppMessage).filter(WhatsAppMessage.order_id == order_id)
        if kind:
            q = q.filter(WhatsAppMessage.kind == kind)
        return q.order_by(WhatsAppMessage.created_at).all()


def _invoices(order_id: str) -> list[Invoice]:
    with SessionLocal() as db:
        return (db.query(Invoice).filter(Invoice.order_id == order_id, Invoice.is_credit_note.is_(False))
                .order_by(Invoice.created_at).all())


def _mark_delivered(f: dict, order: dict):  # noqa: ANN202
    """The one-step "Delivered" route (field sales); the full delivery flow is tested below."""
    return client.patch(f"/deliveries/{order['id']}/status", json={"status": "Delivered"}, headers=f["h"])


def _payloads(post: MagicMock, template: str) -> list[dict]:
    return [c.kwargs["json"] for c in post.call_args_list if _template(c.kwargs["json"])["name"] == template]


def _sent_payload(post: MagicMock, index: int = -1) -> dict:
    return post.call_args_list[index].kwargs["json"]


def _template(payload: dict) -> dict:
    return payload["payload"]["template"]


def _components(payload: dict) -> dict:
    return _template(payload)["to_and_components"][0]["components"]


# ------------------------------------------------------------------ invoice on delivery


def test_no_message_when_order_is_placed(wa):
    """The bill message is gone: placing an order (paid or not) sends nothing by itself."""
    f = _firm()
    order = _order(f, _customer(f), qty=2)
    assert _messages(order["id"]) == [] and wa.call_count == 0


def test_invoice_sent_when_order_is_delivered(wa):
    f = _firm()
    c = _customer(f)
    order = _invoiced_order(f, c, qty=2)
    invoice = _invoices(order["id"])[0]
    assert _messages(order["id"], "invoice") == []          # not before delivery
    r = _mark_delivered(f, order)
    assert r.status_code == 200, r.text

    msgs = _messages(order["id"], "invoice")
    assert [(m.trigger, m.status, m.payment_id) for m in msgs] == [("auto", "sent", invoice.id)]
    assert msgs[0].to_phone == f"+91{PHONE}" and msgs[0].provider_request_id == "req-123"
    assert msgs[0].document_name == f"Invoice-{invoice.invoice_number}.pdf"

    payload = _payloads(wa, "order_invoice_pdf")[-1]
    assert payload["integrated_number"] == "917981182186"
    comp = _components(payload)
    assert comp["header_1"]["type"] == "document"
    assert comp["header_1"]["filename"] == f"Invoice-{invoice.invoice_number}.pdf"
    assert comp["header_1"]["value"].startswith("https://api.example.com/files/")
    # Default order: customer_name, order_number, store_name, invoice_number (no amount)
    body = [comp[f"body_{i}"]["value"] for i in range(1, 5)]
    assert body == [c["name"], order["order_number"], f["org_name"], invoice.invoice_number]
    assert "body_5" not in comp

    # The attached document is the backend's real invoice PDF, reachable without a login.
    pdf = client.get(msgs[0].document_url)
    assert pdf.status_code == 200 and pdf.content.startswith(b"%PDF") and len(pdf.content) > 1000
    own = client.get(f"/invoices/{invoice.id}/pdf", headers=f["h"])
    assert own.status_code == 200 and own.content.startswith(b"%PDF")

    # Marking it delivered again (or a retry) does not send the invoice twice.
    _mark_delivered(f, order)
    whatsapp_service._auto_send("invoice", f["org_id"], order["id"], None, None)
    assert len(_messages(order["id"], "invoice")) == 1


def test_counter_sale_gets_receipt_and_invoice(wa):
    """Paid and collected at once: the payment's receipt and the invoice (no bill)."""
    f = _firm()
    order = _paid_order(f, _customer(f), paid=2000, qty=2, method="upi")
    msgs = _messages(order["id"])
    assert sorted((m.kind, m.status) for m in msgs) == [("invoice", "sent"), ("receipt", "sent")]
    assert len(_payloads(wa, "order_invoice_pdf")) == 1 and len(_payloads(wa, "order_receipt_pdf")) == 1


def test_partial_deliveries_each_get_their_invoice(wa):
    """Plain order (no invoice yet), delivered in two parts through the real delivery flow,
    each delivery invoiced on its own: every delivery's invoice goes out, partial included."""
    f = _firm()
    email = f"d_{uuid.uuid4().hex[:6]}@example.com"
    partner = client.post("/users", json={"name": "Driver", "email": email, "password": "Password123!",
                                          "role": "delivery_partner"}, headers=f["h"])
    assert partner.status_code == 201, partner.text
    login = client.post("/auth/login", json={"email": email, "password": "Password123!"})
    ph = {"Authorization": f"Bearer {login.json()['tokens']['access_token']}"}
    veh = client.post("/vehicles", json={"vehicle_number": f"MH12-{uuid.uuid4().hex[:4].upper()}",
                                         "vehicle_type": "Truck"}, headers=f["h"])
    assert veh.status_code == 201, veh.text
    order = _order(f, _customer(f), qty=4)
    if order["status"] == "draft":
        r = client.post(f"/orders/{order['id']}/confirm", headers=f["h"])
        assert r.status_code == 200, r.text
    assert _invoices(order["id"]) == []
    item_id = order["items"][0]["id"]

    def deliver(qty: float) -> str:
        r = client.post("/deliveries", json={"order_id": order["id"], "delivery_partner_id": partner.json()["id"],
                                             "vehicle_id": veh.json()["id"],
                                             "items": [{"order_item_id": item_id, "planned_quantity": qty}]},
                        headers=f["h"])
        assert r.status_code == 201, r.text
        d = r.json()
        line = d["items"][0]["id"]
        assert client.post(f"/deliveries/{d['id']}/accept", headers=ph).status_code == 200
        assert client.post(f"/deliveries/{d['id']}/pick", json={"items": [
            {"delivery_item_id": line, "picked_quantity": qty}]}, headers=f["h"]).status_code == 200
        assert client.post(f"/deliveries/{d['id']}/ready", headers=f["h"]).status_code == 200
        r = client.post(f"/deliveries/{d['id']}/load", json={}, headers=f["h"])
        assert r.status_code == 200, r.text
        assert client.patch(f"/deliveries/by-id/{d['id']}", json={"status": "in_transit"},
                            headers=f["h"]).status_code == 200
        r = client.post(f"/deliveries/{d['id']}/confirm", json={"items": [
            {"delivery_item_id": line, "delivered_quantity": qty}]}, headers=f["h"])
        assert r.status_code == 200, r.text
        return d["id"]

    def invoice_delivery(delivery_id: str) -> str:
        r = client.post(f"/invoices/orders/{order['id']}/invoice", json={"delivery_id": delivery_id}, headers=f["h"])
        assert r.status_code == 201, r.text
        return r.json()["id"]

    first = deliver(1)                                         # partial delivery, no invoice yet
    msgs = _messages(order["id"], "invoice")
    assert [(m.status, m.error) for m in msgs] == [("skipped", whatsapp_service.NO_INVOICE)]
    assert client.post(f"/orders/{order['id']}/whatsapp/invoice", headers=f["h"]).status_code == 400
    assert wa.call_count == 0

    inv1 = invoice_delivery(first)                             # its invoice goes out at once
    sent = [(m.status, m.payment_id) for m in _messages(order["id"], "invoice") if m.status == "sent"]
    assert sent == [("sent", inv1)]

    second = deliver(3)                                        # rest delivered: inv1 not sent again
    assert len(_payloads(wa, "order_invoice_pdf")) == 1
    inv2 = invoice_delivery(second)
    sent = [m.payment_id for m in _messages(order["id"], "invoice") if m.status == "sent"]
    assert sent == [inv1, inv2] and len(_payloads(wa, "order_invoice_pdf")) == 2


def test_order_invoiced_upfront_is_sent_at_the_first_partial_delivery(wa):
    """One-step order (invoiced when placed): its invoice goes out on the first part delivery,
    once. The send rule is "something delivered", checked after the commit."""
    f = _firm()
    order = _invoiced_order(f, _customer(f), qty=4)
    invoice = _invoices(order["id"])[0]
    with SessionLocal() as db:
        o = db.get(SalesOrder, order["id"])
        o.items[0].delivered_quantity = 1
        o.fulfilment_status = "partially_delivered"
        whatsapp_service.queue_invoice(db, o)
        db.commit()
    assert [(m.status, m.payment_id) for m in _messages(order["id"], "invoice")] == [("sent", invoice.id)]
    with SessionLocal() as db:                                 # next delivery: not sent twice
        o = db.get(SalesOrder, order["id"])
        o.items[0].delivered_quantity = 4
        o.fulfilment_status = "delivered"
        whatsapp_service.queue_invoice(db, o)
        db.commit()
    assert len(_messages(order["id"], "invoice")) == 1

def test_manual_invoice_resend_and_errors(wa):
    f = _firm()
    order = _invoiced_order(f, _customer(f), qty=1)
    invoice = _invoices(order["id"])[0]
    # Sending by hand works before delivery too (default: the latest invoice).
    r = client.post(f"/orders/{order['id']}/whatsapp/invoice", headers=f["h"])
    assert r.status_code == 200, r.text
    out = r.json()
    assert out["kind"] == "invoice" and out["trigger"] == "manual" and out["status"] == "sent"
    assert out["invoice_id"] == invoice.id and out["payment_id"] is None
    r = client.post(f"/orders/{order['id']}/whatsapp/invoice", json={"invoice_id": invoice.id}, headers=f["h"])
    assert r.status_code == 200 and r.json()["invoice_id"] == invoice.id
    r = client.post(f"/orders/{order['id']}/whatsapp/invoice", json={"invoice_id": "nope"}, headers=f["h"])
    assert r.status_code == 404
    st = client.get(f"/orders/{order['id']}/whatsapp", headers=f["h"]).json()
    assert [m["kind"] for m in st["messages"]] == ["invoice", "invoice"]
    assert all(m["invoice_id"] == invoice.id for m in st["messages"])
    # The manual Send Bill is back (client points 2026-12-29, see test_auto_bill_and_send_bill);
    # the order bill PDF route stays gone.
    assert client.post(f"/orders/{order['id']}/whatsapp/bill", headers=f["h"]).status_code in (200, 409, 422)
    assert client.get(f"/orders/{order['id']}/bill/pdf", headers=f["h"]).status_code in (404, 405)


def test_customer_without_mobile_is_skipped(wa):
    f = _firm()
    order = _invoiced_order(f, _customer(f, phone=None))
    assert _mark_delivered(f, order).status_code == 200
    msgs = _messages(order["id"])
    assert [(m.kind, m.status, m.error) for m in msgs] == [("invoice", "skipped", whatsapp_service.NO_PHONE)]
    wa.assert_not_called()


# ------------------------------------------------------------------ receipts (unchanged)


def test_partial_then_full_payment_each_get_a_receipt(wa):
    f = _firm()
    order = _order(f, _customer(f), qty=5)  # 5,000
    assert _pay(f, order, 2000).status_code == 200
    assert _pay(f, order, 3000, method="upi").status_code == 200
    msgs = _messages(order["id"])
    assert [(m.kind, m.status) for m in msgs] == [("receipt", "sent"), ("receipt", "sent")]
    first, second = msgs
    assert first.payment_id != second.payment_id

    receipt_payloads = _payloads(wa, "order_receipt_pdf")
    assert len(receipt_payloads) == 2
    assert _components(receipt_payloads[0])["body_2"]["value"] == "2,000.00"
    assert _components(receipt_payloads[1])["body_2"]["value"] == "3,000.00"
    assert _components(receipt_payloads[0])["header_1"]["filename"].startswith(f"Receipt-{order['order_number']}-")

    with SessionLocal() as db:
        o = db.get(SalesOrder, order["id"])
        p1, p2 = db.get(CustomerPayment, first.payment_id), db.get(CustomerPayment, second.payment_id)
        d1, _, _ = whatsapp_service.build_receipt(db, o, p1)
        d2, _, _ = whatsapp_service.build_receipt(db, o, p2)
    assert d1["payment_summary"]["label"] == "PAYMENT INCOMPLETE" and d1["headline_amount"] == 2000
    assert ("Balance Due", "₹3,000.00", True) in d1["payment_summary"]["rows"]
    assert d2["payment_summary"]["label"] == "FULLY PAID" and d2["headline_amount"] == 3000
    assert ("Balance Due", "₹0.00", True) in d2["payment_summary"]["rows"]
    assert ("wallet", "Payment Method", "UPI") in d2["info_rows"]


def test_payment_at_order_creation_gets_a_receipt(wa):
    """Before, the first payment was covered by the bill; now it gets its own receipt."""
    f = _firm()
    order = _order(f, _customer(f), qty=2, payment_status="partial", paid_amount=400, payment_method="cash")
    msgs = _messages(order["id"])
    assert [(m.kind, m.status) for m in msgs] == [("receipt", "sent")]
    assert _components(_payloads(wa, "order_receipt_pdf")[0])["body_2"]["value"] == "400.00"


def test_receipt_body_values_order(wa):
    """Receipt template body: {{1}} name, {{2}} amount, {{3}} order no, {{4}} ORDER date (not the
    payment date), {{5}} store -- the default and MSG91_WA_RECEIPT_BODY_VARS on Cloudflare."""
    from datetime import datetime, timezone
    assert settings.msg91_wa_receipt_body_vars == "customer_name,amount,order_number,order_date,store_name"
    f = _firm()
    c = _customer(f)
    order = _order(f, c, qty=2, payment_status="pending")
    with SessionLocal() as db:   # an order placed weeks before the payment
        db.get(SalesOrder, order["id"]).order_date = datetime(2026, 1, 15, 6, 0, tzinfo=timezone.utc)
        db.commit()
    assert _pay(f, order, 500).status_code == 200
    comp = _components(_payloads(wa, "order_receipt_pdf")[-1])
    body = [comp[f"body_{i}"]["value"] for i in range(1, 6)]
    assert body == [c["name"], "500.00", order["order_number"], "15 Jan 2026", f["org_name"]]
    assert "body_6" not in comp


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
    assert [m.kind for m in _messages(order["id"])] == ["receipt", "receipt"]


def test_failed_payment_sends_nothing(wa):
    f = _firm()
    order = _order(f, _customer(f))
    calls = wa.call_count
    assert _pay(f, order, 99999).status_code == 400
    assert wa.call_count == calls and _messages(order["id"]) == []


# ------------------------------------------------------------------ when nothing is sent


def test_basic_plan_sends_nothing(wa):
    f = _firm("Basic")
    order = _order(f, _customer(f))
    assert _pay(f, order, 500).status_code == 200
    assert _mark_delivered(f, order).status_code == 200
    assert _messages(order["id"]) == [] and wa.call_count == 0
    st = client.get(f"/orders/{order['id']}/whatsapp", headers=f["h"]).json()
    assert st["available"] is False and "plan" in st["unavailable_reason"]
    r = client.post(f"/orders/{order['id']}/whatsapp/invoice", headers=f["h"])
    assert r.status_code == 403 and r.json()["detail"]["code"] == "PLAN_FEATURE_NOT_AVAILABLE"


def test_switched_off_sends_nothing(wa):
    f = _firm()
    with patch.object(settings, "whatsapp_enabled", False):
        order = _order(f, _customer(f))
        assert _pay(f, order, 500).status_code == 200
        assert _mark_delivered(f, order).status_code == 200
        st = client.get(f"/orders/{order['id']}/whatsapp", headers=f["h"]).json()
        assert st["available"] is False
        assert client.post(f"/orders/{order['id']}/whatsapp/invoice", headers=f["h"]).status_code == 503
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
    order = _order(f, _customer(f))
    assert _pay(f, order, 500).status_code == 200        # the payment itself still succeeds
    assert _mark_delivered(f, order).status_code == 200   # and so does the delivery
    msgs = _messages(order["id"])
    assert [(m.kind, m.status, m.error) for m in msgs] == [("receipt", "failed", reason), ("invoice", "failed", reason)]
    st = client.get(f"/orders/{order['id']}/whatsapp", headers=f["h"]).json()
    assert "Template not found" not in str(st) and "authkey" not in str(st).lower()


def test_network_error_is_provider_down(wa):
    wa.side_effect = requests.ConnectionError("boom")
    f = _firm()
    order = _order(f, _customer(f))
    assert _pay(f, order, 500).status_code == 200
    assert [(m.status, m.error) for m in _messages(order["id"])] == [("failed", whatsapp_service.PROVIDER_DOWN)]


# ------------------------------------------------------------------ endpoints


def test_status_resend_and_receipt_pdf(wa):
    f = _firm()
    order = _order(f, _customer(f), qty=2)
    assert _pay(f, order, 500).status_code == 200
    st = client.get(f"/orders/{order['id']}/whatsapp", headers=f["h"])
    assert st.status_code == 200, st.text
    body = st.json()
    assert body["available"] is True and [m["kind"] for m in body["messages"]] == ["receipt"]
    assert body["messages"][0]["to_phone"] == "+91******10"
    payment_id = body["messages"][0]["payment_id"]
    assert body["messages"][0]["invoice_id"] is None

    r = client.post(f"/orders/{order['id']}/whatsapp/receipt", json={"payment_id": payment_id}, headers=f["h"])
    assert r.status_code == 200 and r.json()["kind"] == "receipt" and r.json()["payment_id"] == payment_id
    assert len(_messages(order["id"])) == 2  # 1 automatic + 1 manual

    rec = client.get(f"/orders/{order['id']}/payments/{payment_id}/receipt/pdf?download=true", headers=f["h"])
    assert rec.status_code == 200 and rec.content.startswith(b"%PDF")
    assert "attachment" in rec.headers["content-disposition"]


def test_endpoints_are_firm_scoped(wa):
    f, other = _firm(), _firm()
    order = _order(f, _customer(f))
    assert _pay(f, order, 300).status_code == 200
    payment_id = _messages(order["id"])[-1].payment_id
    for method, url in (("GET", f"/orders/{order['id']}/whatsapp"),
                        ("POST", f"/orders/{order['id']}/whatsapp/invoice"),
                        ("GET", f"/orders/{order['id']}/payments/{payment_id}/receipt/pdf")):
        assert client.request(method, url, headers=other["h"]).status_code == 404, url
    other_order = _order(other, _customer(other))
    r = client.post(f"/orders/{other_order['id']}/whatsapp/receipt", json={"payment_id": payment_id},
                    headers=other["h"])
    assert r.status_code == 404
    r = client.post(f"/orders/{other_order['id']}/whatsapp/invoice",
                    json={"invoice_id": _invoices(order["id"])[0].id}, headers=other["h"])
    assert r.status_code == 404


def test_automatic_send_happens_once_per_payment(wa):
    f = _firm()
    order = _order(f, _customer(f))
    assert _pay(f, order, 300).status_code == 200
    payment_id = _messages(order["id"])[0].payment_id
    whatsapp_service._auto_send("receipt", f["org_id"], order["id"], payment_id, None)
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
