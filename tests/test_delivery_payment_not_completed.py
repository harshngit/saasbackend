"""G4: "Payment not completed" delivery action and the BILL PDF; the partial receipt tag.

POST /deliveries/{id}/payment-not-completed -- the delivery partner, on their own
delivered delivery with nothing collected and a balance due: records the outcome, creates
no payment / receipt / collection / journal entry, and sends a BILL PDF on WhatsApp once.

MSG91 is mocked at the HTTP boundary; background sends run inline."""
import os
import sys
import uuid
from unittest.mock import MagicMock, patch

import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from fastapi.testclient import TestClient  # noqa: E402

from app.core.config import settings  # noqa: E402
from app.core.database import Base, SessionLocal, auto_add_missing_columns, engine  # noqa: E402
from app.core.security import create_access_token, hash_password  # noqa: E402
from app.main import app  # noqa: E402
from app.models import (  # noqa: E402
    CustomerPayment, Delivery, DeliveryCollection, DeliveryHistory, JournalEntry, Organization,
    OrganizationStatus, Plan, SalesOrder, User, UserRole, WhatsAppMessage,
)
from app.seed import seed_plans  # noqa: E402
from app.services import org_service, role_service, whatsapp_service  # noqa: E402

Base.metadata.create_all(bind=engine)
auto_add_missing_columns()
with SessionLocal() as _db:
    seed_plans(_db)

client = TestClient(app)
PHONE = "9876543210"
BILL_TEMPLATE = "delivery_payment_pending_bill"
PASSWORD = "Password@123"


def _ok() -> MagicMock:
    r = MagicMock()
    r.status_code = 200
    r.json.return_value = {"status": "success", "hasError": False, "data": "req-123"}
    return r


@pytest.fixture(autouse=True)
def wa(monkeypatch):
    monkeypatch.setattr(whatsapp_service, "_submit", whatsapp_service._auto_send)
    with patch.multiple(settings, whatsapp_enabled=True, msg91_auth_key="test-key",
                        msg91_whatsapp_number="917981182186", public_base_url="https://api.example.com",
                        r2_account_id="", msg91_wa_bill_template=BILL_TEMPLATE):
        with patch("app.services.whatsapp_service.http_requests.post", return_value=_ok()) as post:
            yield post


def _bill_calls(post: MagicMock) -> list[dict]:
    return [c.kwargs["json"] for c in post.call_args_list
            if c.kwargs["json"]["payload"]["template"]["name"] == BILL_TEMPLATE]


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
                 password_hash=hash_password(PASSWORD), role=UserRole.ADMIN, system_role="admin",
                 is_active=True, status="active")
        db.add(u)
        db.commit()
        return {"org_id": org.id, "org_name": org.name,
                "h": {"Authorization": f"Bearer {create_access_token(u.id, 'admin', org.id)}"}}


def _partner(f: dict) -> dict:
    email = f"d_{uuid.uuid4().hex[:8]}@example.com"
    r = client.post("/users", json={"name": "Driver", "email": email, "password": PASSWORD,
                                    "role": "delivery_partner"}, headers=f["h"])
    assert r.status_code == 201, r.text
    login = client.post("/auth/login", json={"email": email, "password": PASSWORD})
    assert login.status_code == 200, login.text
    return {"id": r.json()["id"], "h": {"Authorization": f"Bearer {login.json()['tokens']['access_token']}"}}


def _order(f: dict, qty: int = 2) -> dict:
    name = f"Rahul {uuid.uuid4().hex[:4]}"
    c = client.post("/customers", json={"name": name, "phone": PHONE}, headers=f["h"])
    assert c.status_code == 201, c.text
    p = client.post("/products", json={"name": f"Earbuds {uuid.uuid4().hex[:4]}", "pricing": {"selling_price": 1000},
                                       "opening_stock": 100}, headers=f["h"])
    assert p.status_code == 201, p.text
    r = client.post("/orders", json={"customer_id": c.json()["id"], "fulfilment_method": "delivery",
                                     "delivery_address": "1 MG Road",
                                     "items": [{"product_id": p.json()["id"], "quantity": qty, "unit_price": 1000.0}]},
                    headers=f["h"])
    assert r.status_code == 201, r.text
    order = r.json()
    if order["status"] == "draft":
        assert client.post(f"/orders/{order['id']}/confirm", headers=f["h"]).status_code == 200
    return {**order, "customer_name": name}


def _delivered(f: dict, partner: dict, qty: int = 2, payment: float | None = None, confirm: bool = True):
    order = _order(f, qty)
    veh = client.post("/vehicles", json={"vehicle_number": f"MH12-{uuid.uuid4().hex[:4].upper()}",
                                         "vehicle_type": "Truck"}, headers=f["h"])
    assert veh.status_code == 201, veh.text
    r = client.post("/deliveries", json={"order_id": order["id"], "delivery_partner_id": partner["id"],
                                         "vehicle_id": veh.json()["id"],
                                         "items": [{"order_item_id": order["items"][0]["id"], "planned_quantity": qty}]},
                    headers=f["h"])
    assert r.status_code == 201, r.text
    d = r.json()
    line = d["items"][0]["id"]
    assert client.post(f"/deliveries/{d['id']}/accept", headers=partner["h"]).status_code == 200
    assert client.post(f"/deliveries/{d['id']}/pick", json={"items": [
        {"delivery_item_id": line, "picked_quantity": qty}]}, headers=f["h"]).status_code == 200
    assert client.post(f"/deliveries/{d['id']}/ready", headers=f["h"]).status_code == 200
    assert client.post(f"/deliveries/{d['id']}/load", json={}, headers=f["h"]).status_code == 200
    assert client.patch(f"/deliveries/by-id/{d['id']}", json={"status": "in_transit"},
                        headers=f["h"]).status_code == 200
    if confirm:
        body = {"items": [{"delivery_item_id": line, "delivered_quantity": qty}]}
        if payment:
            body.update(payment_amount=payment, payment_method="cash")
        r = client.post(f"/deliveries/{d['id']}/confirm", json=body, headers=partner["h"])
        assert r.status_code == 200, r.text
    return order, d["id"]


def _counts(org_id: str) -> tuple[int, int, int]:
    with SessionLocal() as db:
        return (db.query(CustomerPayment).filter(CustomerPayment.organization_id == org_id).count(),
                db.query(DeliveryCollection).filter(DeliveryCollection.organization_id == org_id).count(),
                db.query(JournalEntry).filter(JournalEntry.organization_id == org_id).count())


def _bills(order_id: str) -> list[WhatsAppMessage]:
    with SessionLocal() as db:
        return db.query(WhatsAppMessage).filter(WhatsAppMessage.order_id == order_id,
                                                WhatsAppMessage.kind == "bill").all()


def _act(delivery_id: str, h: dict):  # noqa: ANN202
    return client.post(f"/deliveries/{delivery_id}/payment-not-completed", headers=h)


# ------------------------------------------------------------------ the action


def test_payment_zero_sends_the_bill_once_and_records_nothing_paid(wa):
    f = _firm()
    partner = _partner(f)
    order, delivery_id = _delivered(f, partner)
    before = _counts(f["org_id"])

    r = _act(delivery_id, partner["h"])
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["payment_status"] == "payment_not_completed" and body["already_recorded"] is False
    assert body["total_amount"] == 2000 and body["balance_due"] == 2000
    assert body["whatsapp_message"]["status"] == "sent"
    assert body["whatsapp_message"]["kind"] == "bill" and body["whatsapp_message"]["delivery_id"] == delivery_id

    calls = _bill_calls(wa)
    assert len(calls) == 1
    comps = calls[0]["payload"]["template"]["to_and_components"][0]["components"]
    assert comps["header_1"]["type"] == "document"
    assert comps["header_1"]["filename"] == f"Bill-{body['bill_number']}-Payment-Not-Completed.pdf"
    assert [comps[f"body_{i}"]["value"] for i in range(1, 6)] == [
        order["customer_name"], body["bill_number"], f["org_name"], "2,000.00", "2,000.00"]

    assert _counts(f["org_id"]) == before  # no payment, collection or journal entry
    with SessionLocal() as db:
        events = db.query(DeliveryHistory).filter(DeliveryHistory.delivery_id == delivery_id,
                                                  DeliveryHistory.event_type == "payment_not_completed").all()
        assert len(events) == 1
        assert db.get(SalesOrder, order["id"]).total == 2000


def test_bill_variable_order_total_and_balance_differ(wa):
    """{{1}} name, {{2}} order/invoice no., {{3}} company, {{4}} total, {{5}} balance due; amounts
    without the rupee sign (the template has its own)."""
    f = _firm()
    partner = _partner(f)
    order, delivery_id = _delivered(f, partner, confirm=False)
    pay = client.post(f"/orders/{order['id']}/payments", json={"amount": 500, "payment_method": "cash"},
                      headers=f["h"])
    assert pay.status_code == 200, pay.text  # paid earlier on the order, nothing on this delivery
    # Confirm now: an earlier payment does not stop the automatic bill (it shows the balance);
    # the action afterwards is idempotent and sends nothing more.
    with SessionLocal() as db:
        line = db.get(Delivery, delivery_id).items[0].id
    assert client.post(f"/deliveries/{delivery_id}/confirm", json={"items": [
        {"delivery_item_id": line, "delivered_quantity": 2}]}, headers=partner["h"]).status_code == 200
    assert len(_bill_calls(wa)) == 1
    r = _act(delivery_id, partner["h"])
    assert r.status_code == 200, r.text
    assert r.json()["total_amount"] == 2000 and r.json()["balance_due"] == 1500
    calls = _bill_calls(wa)
    assert len(calls) == 1
    comps = calls[0]["payload"]["template"]["to_and_components"][0]["components"]
    body = [comps[f"body_{i}"]["value"] for i in range(1, 6)]
    assert body == [order["customer_name"], r.json()["bill_number"], f["org_name"], "2,000.00", "1,500.00"]
    assert not any("₹" in v for v in body)
    assert "body_6" not in comps


def test_retry_and_double_tap_send_once(wa):
    f = _firm()
    partner = _partner(f)
    order, delivery_id = _delivered(f, partner)
    first = _act(delivery_id, partner["h"])
    second = _act(delivery_id, partner["h"])
    assert first.status_code == second.status_code == 200
    assert second.json()["already_recorded"] is True
    assert second.json()["recorded_at"] == first.json()["recorded_at"]
    assert len(_bill_calls(wa)) == 1
    assert len(_bills(order["id"])) == 1


def test_amount_collected_is_rejected(wa):
    f = _firm()
    partner = _partner(f)
    _, delivery_id = _delivered(f, partner, payment=500)
    r = _act(delivery_id, partner["h"])
    assert r.status_code == 409 and r.json()["detail"]["code"] == "PAYMENT_COLLECTED"
    assert _bill_calls(wa) == []


def test_not_delivered_yet_is_rejected(wa):
    f = _firm()
    partner = _partner(f)
    _, delivery_id = _delivered(f, partner, confirm=False)
    r = _act(delivery_id, partner["h"])
    assert r.status_code == 409 and r.json()["detail"]["code"] == "NOT_DELIVERED"


def test_nothing_due_is_rejected(wa):
    f = _firm()
    partner = _partner(f)
    order, delivery_id = _delivered(f, partner)
    pay = client.post(f"/orders/{order['id']}/payments", json={"amount": 2000, "payment_method": "cash"},
                      headers=f["h"])
    assert pay.status_code == 200, pay.text
    r = _act(delivery_id, partner["h"])
    assert r.status_code == 409 and r.json()["detail"]["code"] == "NOTHING_DUE"


def test_another_partners_delivery_is_rejected(wa):
    f = _firm()
    partner, other = _partner(f), _partner(f)
    _, delivery_id = _delivered(f, partner)
    assert _act(delivery_id, other["h"]).status_code == 404
    other_firm = _firm()
    assert _act(delivery_id, other_firm["h"]).status_code == 404
    assert len(_bill_calls(wa)) == 1   # only the automatic bill of the confirm, none from the refused calls


def test_empty_template_skips_the_send_but_succeeds(wa):
    f = _firm()
    partner = _partner(f)
    with patch.object(settings, "msg91_wa_bill_template", ""):
        order, delivery_id = _delivered(f, partner)   # the automatic bill is skipped too
        r = _act(delivery_id, partner["h"])
    assert r.status_code == 200, r.text
    assert r.json()["whatsapp_message"]["status"] == "skipped"
    assert _bill_calls(wa) == []
    rows = _bills(order["id"])
    assert len(rows) == 1 and rows[0].status == "skipped"


def test_provider_failure_still_succeeds(wa):
    f = _firm()
    partner = _partner(f)
    wa.side_effect = whatsapp_service.http_requests.RequestException("down")
    order, delivery_id = _delivered(f, partner)       # the automatic bill fails too
    r = _act(delivery_id, partner["h"])
    assert r.status_code == 200, r.text
    assert r.json()["whatsapp_message"]["status"] == "failed"


def test_whatsapp_off_records_skipped(wa):
    f = _firm()
    partner = _partner(f)
    with patch.object(settings, "whatsapp_enabled", False):
        order, delivery_id = _delivered(f, partner)   # the automatic bill is skipped too
        r = _act(delivery_id, partner["h"])
    assert r.status_code == 200, r.text
    rows = _bills(order["id"])
    assert len(rows) == 1 and rows[0].status == "skipped"
    assert _bill_calls(wa) == []


# ------------------------------------------------------------------ the documents


def _render_text(doc: dict) -> str:
    """Every text the renderer draws (cell / multi_cell), captured while it builds the PDF."""
    from fpdf import FPDF
    from app.core import whatsapp_pdf
    drawn: list[str] = []
    real_cell, real_multi = FPDF.cell, FPDF.multi_cell

    def cell(self, *args, **kwargs):  # noqa: ANN001, ANN002, ANN003, ANN202
        text = kwargs.get("text", kwargs.get("txt", args[2] if len(args) > 2 else ""))
        drawn.append(str(text or ""))
        return real_cell(self, *args, **kwargs)

    def multi(self, *args, **kwargs):  # noqa: ANN001, ANN002, ANN003, ANN202
        text = kwargs.get("text", kwargs.get("txt", args[2] if len(args) > 2 else ""))
        drawn.append(str(text or ""))
        return real_multi(self, *args, **kwargs)

    with patch.object(FPDF, "cell", cell), patch.object(FPDF, "multi_cell", multi):
        content = whatsapp_pdf.render(doc)
    assert content.startswith(b"%PDF")
    return "\n".join(drawn)


def test_bill_pdf_title_tag_balance_and_name():
    f = _firm()
    partner = _partner(f)
    order, delivery_id = _delivered(f, partner)
    with SessionLocal() as db:
        o = db.get(SalesOrder, order["id"])
        doc, values, filename = whatsapp_service.build_bill(db, o, db.get(Delivery, delivery_id))
    assert doc["title"] == "BILL"
    assert doc["headline"] == "PAYMENT NOT COMPLETED" and doc["headline_caption"] == "Balance Due"
    assert doc["payment_summary"]["label"] == "PAYMENT NOT COMPLETED"
    assert doc["payment_summary"]["rows"] == [("Total Amount", "₹2,000.00", False), ("Balance Due", "₹2,000.00", True)]
    assert filename == f"Bill-{values['bill_number']}-Payment-Not-Completed.pdf"
    text = _render_text(doc)
    assert "BILL" in text and "PAYMENT NOT COMPLETED" in text and "Balance Due" in text
    assert "paid" not in text.lower() and "Receipt" not in text


def test_partial_receipt_shows_payment_incomplete_and_full_is_unchanged():
    f = _firm()
    order = _order(f, qty=2)
    assert client.post(f"/orders/{order['id']}/payments", json={"amount": 500, "payment_method": "cash"},
                       headers=f["h"]).status_code == 200
    assert client.post(f"/orders/{order['id']}/payments", json={"amount": 1500, "payment_method": "cash"},
                       headers=f["h"]).status_code == 200
    with SessionLocal() as db:
        o = db.get(SalesOrder, order["id"])
        p1, p2 = (db.query(CustomerPayment).filter(CustomerPayment.order_id == o.id)
                  .order_by(CustomerPayment.created_at, CustomerPayment.id).all())
        d1, _, n1 = whatsapp_service.build_receipt(db, o, p1)
        d2, _, n2 = whatsapp_service.build_receipt(db, o, p2)
    assert d1["title"] == "Receipt" and d1["payment_summary"]["label"] == "PAYMENT INCOMPLETE"
    assert ("Balance Due", "₹1,500.00", True) in d1["payment_summary"]["rows"]
    assert n1.endswith("-Payment-Incomplete.pdf") and n1.startswith(f"Receipt-{o.order_number}")
    assert d2["payment_summary"]["label"] == "FULLY PAID"
    assert ("Balance Due", "₹0.00", True) in d2["payment_summary"]["rows"]
    assert n2 == f"Receipt-{o.order_number}-{p2.receipt_number}.pdf" if p2.receipt_number \
        else n2 == f"Receipt-{o.order_number}.pdf"
