"""Invoices go out on WhatsApp only when a user presses Send (customer request).

Default WHATSAPP_AUTO_SEND_INVOICES = False: delivery, pickup, counter sale and invoicing
send no invoice. The Send endpoints (order screen and delivery app) send the order's
latest invoice. Payment receipts are unchanged (still automatic). With the setting on,
the old automatic invoice send comes back.

MSG91 is mocked at the HTTP boundary (requests.post in whatsapp_service): nothing real is
sent. Background sends are run inline so the tests can see the result."""
import os
import sys
import uuid
from unittest.mock import MagicMock, patch

import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from fastapi.testclient import TestClient  # noqa: E402

from app.core.config import Settings, settings  # noqa: E402
from app.core.database import Base, SessionLocal, auto_add_missing_columns, engine  # noqa: E402
from app.core.security import create_access_token, hash_password  # noqa: E402
from app.main import app  # noqa: E402
from app.models import (  # noqa: E402
    Invoice, Organization, OrganizationStatus, Plan, SalesOrder, User, UserRole, WhatsAppMessage,
)
from app.seed import seed_plans  # noqa: E402
from app.services import org_service, role_service, whatsapp_service  # noqa: E402

Base.metadata.create_all(bind=engine)
auto_add_missing_columns()
with SessionLocal() as _db:
    seed_plans(_db)

client = TestClient(app)
PHONE = "9876543210"

OK = MagicMock(status_code=200)
OK.json.return_value = {"status": "success", "hasError": False, "data": "req-123"}


@pytest.fixture(autouse=True)
def wa(monkeypatch):
    """WhatsApp on and configured, WHATSAPP_AUTO_SEND_INVOICES left at its default; inline sends."""
    monkeypatch.setattr(whatsapp_service, "_submit", whatsapp_service._auto_send)
    with patch.multiple(settings, whatsapp_enabled=True, msg91_auth_key="test-key",
                        msg91_whatsapp_number="917981182186", public_base_url="https://api.example.com",
                        r2_account_id=""):
        with patch("app.services.whatsapp_service.http_requests.post", return_value=OK) as post:
            yield post


def _firm() -> dict:
    with SessionLocal() as db:
        org = Organization(name=f"Store {uuid.uuid4().hex[:6]}", email=f"o_{uuid.uuid4().hex[:8]}@example.com")
        org_service.start_trial(db, org)
        org.plan_id = db.query(Plan).filter(Plan.name == "Pro").first().id
        org.status = OrganizationStatus.ACTIVE
        db.add(org)
        db.flush()
        role_service.seed_default_roles(db, org.id)
        u = User(organization_id=org.id, name="admin", email=f"a_{uuid.uuid4().hex[:10]}@example.com",
                 password_hash=hash_password("Password@123"), role=UserRole.ADMIN, system_role="admin",
                 is_active=True, status="active")
        db.add(u)
        db.commit()
        return {"org_id": org.id, "h": {"Authorization": f"Bearer {create_access_token(u.id, 'admin', org.id)}"}}


def _customer(f: dict) -> dict:
    r = client.post("/customers", json={"name": f"Rahul {uuid.uuid4().hex[:4]}", "phone": PHONE}, headers=f["h"])
    assert r.status_code == 201, r.text
    return r.json()


def _order(f: dict, qty: int = 1, **extra) -> dict:
    p = client.post("/products", json={"name": f"Earbuds {uuid.uuid4().hex[:4]}", "pricing": {"selling_price": 1000},
                                       "opening_stock": 100}, headers=f["h"])
    assert p.status_code == 201, p.text
    body = {"customer_id": _customer(f)["id"], "fulfilment_method": "delivery", "delivery_address": "1 MG Road",
            "items": [{"product_id": p.json()["id"], "quantity": qty, "unit_price": 1000.0}]}
    body.update(extra)
    r = client.post("/orders", json=body, headers=f["h"])
    assert r.status_code == 201, r.text
    return r.json()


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


def _invoice_template_calls(post: MagicMock) -> int:
    return sum(1 for c in post.call_args_list
               if c.kwargs["json"]["payload"]["template"]["name"] == settings.msg91_wa_invoice_template)


def _mark_delivered(f: dict, order: dict):  # noqa: ANN202
    return client.patch(f"/deliveries/{order['id']}/status", json={"status": "Delivered"}, headers=f["h"])


def _order_with_two_invoices(f: dict) -> tuple[dict, str, str]:
    """Delivered in two parts through the real delivery flow, each delivery invoiced on its own."""
    email = f"d_{uuid.uuid4().hex[:6]}@example.com"
    partner = client.post("/users", json={"name": "Driver", "email": email, "password": "Password@123",
                                          "role": "delivery_partner"}, headers=f["h"])
    assert partner.status_code == 201, partner.text
    login = client.post("/auth/login", json={"email": email, "password": "Password@123"})
    ph = {"Authorization": f"Bearer {login.json()['tokens']['access_token']}"}
    veh = client.post("/vehicles", json={"vehicle_number": f"MH12-{uuid.uuid4().hex[:4].upper()}",
                                         "vehicle_type": "Truck"}, headers=f["h"])
    assert veh.status_code == 201, veh.text
    order = _order(f, qty=4)
    if order["status"] == "draft":
        assert client.post(f"/orders/{order['id']}/confirm", headers=f["h"]).status_code == 200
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
        assert client.post(f"/deliveries/{d['id']}/load", json={}, headers=f["h"]).status_code == 200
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

    inv1 = invoice_delivery(deliver(1))
    inv2 = invoice_delivery(deliver(3))
    return order, inv1, inv2


# ------------------------------------------------------------------ default: no automatic invoice


def test_setting_defaults_to_off_in_code():
    assert Settings.model_fields["whatsapp_auto_send_invoices"].default is False


def test_delivered_order_sends_no_invoice(wa):
    f = _firm()
    order = _order(f, qty=2, payment_status="pending")       # invoiced when placed
    assert len(_invoices(order["id"])) == 1
    assert _mark_delivered(f, order).status_code == 200
    assert _messages(order["id"], "invoice") == [] and wa.call_count == 0


def test_counter_sale_sends_receipt_but_no_invoice(wa):
    """Paid and collected at once: the receipt still goes out automatically, the invoice does not."""
    f = _firm()
    order = _order(f, qty=2, fulfilment_method="pickup", delivery_method="takeaway",
                   payment_status="paid", paid_amount=2000, payment_method="upi")
    assert [(m.kind, m.status) for m in _messages(order["id"])] == [("receipt", "sent")]
    assert _invoice_template_calls(wa) == 0


def test_delivery_flow_and_invoicing_send_no_invoice(wa):
    """Confirmed deliveries (partial and full) and invoices made after delivery: nothing sent,
    and no "skipped / no invoice yet" row either."""
    f = _firm()
    order, inv1, inv2 = _order_with_two_invoices(f)
    assert {inv.id for inv in _invoices(order["id"])} == {inv1, inv2}
    assert _messages(order["id"], "invoice") == [] and wa.call_count == 0


def test_queue_invoice_does_nothing_when_off(wa):
    """Every automatic trigger goes through queue_invoice: nothing is queued while off."""
    f = _firm()
    order = _order(f, qty=1, payment_status="pending")
    with SessionLocal() as db:
        o = db.get(SalesOrder, order["id"])
        o.items[0].delivered_quantity = 1
        o.fulfilment_status = "delivered"
        whatsapp_service.queue_invoice(db, o)
        assert not db.info.get("crm_whatsapp_queue")
        db.commit()
    assert _messages(order["id"]) == [] and wa.call_count == 0


# ------------------------------------------------------------------ manual Send: latest invoice


def test_send_buttons_send_the_latest_invoice(wa):
    f = _firm()
    order, inv1, inv2 = _order_with_two_invoices(f)
    # Delivery app Send (first: it has the 30 s double-tap guard on manual sends).
    r = client.post(f"/delivery/orders/{order['id']}/whatsapp/invoice", headers=f["h"])
    assert r.status_code == 200, r.text
    assert r.json()["invoice_id"] == inv2 and r.json()["trigger"] == "manual" and r.json()["status"] == "sent"
    # Order screen Send.
    r = client.post(f"/orders/{order['id']}/whatsapp/invoice", headers=f["h"])
    assert r.status_code == 200, r.text
    assert r.json()["invoice_id"] == inv2 and r.json()["status"] == "sent"
    # A chosen invoice can still be sent on purpose.
    r = client.post(f"/orders/{order['id']}/whatsapp/invoice", json={"invoice_id": inv1}, headers=f["h"])
    assert r.status_code == 200 and r.json()["invoice_id"] == inv1
    assert [(m.trigger, m.payment_id) for m in _messages(order["id"], "invoice")] == [
        ("manual", inv2), ("manual", inv2), ("manual", inv1)]
    assert _invoice_template_calls(wa) == 3


def test_send_button_without_an_invoice(wa):
    f = _firm()
    order = _order(f, qty=1)
    if not _invoices(order["id"]):
        assert client.post(f"/orders/{order['id']}/whatsapp/invoice", headers=f["h"]).status_code == 400
        r = client.post(f"/delivery/orders/{order['id']}/whatsapp/invoice", headers=f["h"])
        assert r.status_code == 409 and r.json()["detail"]["code"] == "NO_INVOICE"
    assert _messages(order["id"], "invoice") == [] and wa.call_count == 0


# ------------------------------------------------------------------ setting on: old behaviour


def test_setting_on_brings_back_the_automatic_invoice(wa):
    f = _firm()
    order = _order(f, qty=2, payment_status="pending")
    invoice = _invoices(order["id"])[0]
    with patch.object(settings, "whatsapp_auto_send_invoices", True):
        assert _mark_delivered(f, order).status_code == 200
    assert [(m.trigger, m.status, m.payment_id) for m in _messages(order["id"], "invoice")] == [
        ("auto", "sent", invoice.id)]
    assert _invoice_template_calls(wa) == 1
