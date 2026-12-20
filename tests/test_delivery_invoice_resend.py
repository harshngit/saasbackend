"""POST /delivery/orders/{order_id}/whatsapp/invoice: a delivery partner re-sends an order's
invoice to its customer. Only orders assigned to them; repeat sends allowed; one per 30 s
per order; distinct error when there is no invoice.

MSG91 is mocked at the HTTP boundary: nothing real is sent."""
import os
import sys
import uuid
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, patch

import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from fastapi.testclient import TestClient  # noqa: E402

from app.core.config import settings  # noqa: E402
from app.core.database import Base, SessionLocal, auto_add_missing_columns, engine  # noqa: E402
from app.core.security import create_access_token, hash_password  # noqa: E402
from app.main import app  # noqa: E402
from app.models import (  # noqa: E402
    Delivery, Organization, OrganizationStatus, Plan, Role, SalesOrder, User, UserRole, WhatsAppMessage,
)
from app.seed import seed_plans  # noqa: E402
from app.services import entitlement_service, org_service, role_service, whatsapp_service  # noqa: E402

Base.metadata.create_all(bind=engine)
auto_add_missing_columns()
with SessionLocal() as _db:
    seed_plans(_db)

client = TestClient(app)
PHONE = "9876543210"


def _resp(status_code: int, body: object) -> MagicMock:
    r = MagicMock()
    r.status_code = status_code
    r.json.return_value = body
    return r


OK = _resp(200, {"status": "success", "hasError": False, "data": "req-123"})
FAIL = _resp(400, {"status": "fail", "hasError": True, "errors": "template rejected"})


@pytest.fixture(autouse=True)
def _no_plan_gates(monkeypatch):
    monkeypatch.setattr(entitlement_service, "check_entitlement", lambda *a, **k: None)
    monkeypatch.setattr(entitlement_service, "check_limit", lambda *a, **k: None)
    monkeypatch.setattr(entitlement_service, "has_entitlement", lambda *a, **k: True)


@pytest.fixture(autouse=True)
def post(monkeypatch):
    monkeypatch.setattr(whatsapp_service, "_submit", whatsapp_service._auto_send)
    with patch.multiple(settings, whatsapp_enabled=True, msg91_auth_key="test-key",
                        msg91_whatsapp_number="917981182186", public_base_url="https://api.example.com",
                        r2_account_id=""):
        with patch("app.services.whatsapp_service.http_requests.post", return_value=OK) as p:
            yield p


def _firm() -> dict:
    with SessionLocal() as db:
        org = Organization(name=f"Store {uuid.uuid4().hex[:6]}", email=f"o_{uuid.uuid4().hex[:8]}@example.com")
        org_service.start_trial(db, org)
        org.plan_id = db.query(Plan).filter(Plan.name == "Pro").first().id
        org.status = OrganizationStatus.ACTIVE
        db.add(org)
        db.flush()
        role_service.seed_default_roles(db, org.id)
        db.flush()
        dp_role = db.query(Role).filter(Role.organization_id == org.id, Role.name == "Delivery Partner").one()
        ids, h = {}, {}
        for key, sr, legacy, role_id in (("admin", "admin", UserRole.ADMIN, None),
                                         ("dp", "staff", UserRole.DELIVERY_PARTNER, dp_role.id),
                                         ("dp2", "staff", UserRole.DELIVERY_PARTNER, dp_role.id)):
            u = User(organization_id=org.id, name=key, email=f"{key}_{uuid.uuid4().hex[:10]}@example.com",
                     password_hash=hash_password("Password@123"), role=legacy, system_role=sr, role_id=role_id,
                     is_active=True, status="active")
            db.add(u)
            db.flush()
            ids[key] = u.id
            h[key] = {"Authorization": f"Bearer {create_access_token(u.id, sr, org.id)}"}
        db.commit()
        return {"org_id": org.id, "u": ids, "h": h}


def _order(f: dict, invoiced: bool = True, assign: str | None = "dp") -> dict:
    a = f["h"]["admin"]
    cust = client.post("/customers", json={"name": f"Rahul {uuid.uuid4().hex[:4]}", "phone": PHONE}, headers=a)
    assert cust.status_code == 201, cust.text
    prod = client.post("/products", json={"name": f"Earbuds {uuid.uuid4().hex[:4]}",
                                          "pricing": {"selling_price": 1000}, "opening_stock": 100}, headers=a)
    assert prod.status_code == 201, prod.text
    body = {"customer_id": cust.json()["id"], "fulfilment_method": "delivery", "delivery_address": "1 MG Road",
            "items": [{"product_id": prod.json()["id"], "quantity": 1, "unit_price": 1000.0}]}
    if invoiced:
        body["payment_status"] = "pending"      # the one-step flow invoices it at once
    r = client.post("/orders", json=body, headers=a)
    assert r.status_code == 201, r.text
    order = r.json()
    if assign:
        with SessionLocal() as db:
            db.get(SalesOrder, order["id"]).assigned_delivery_partner_id = f["u"][assign]
            db.commit()
    return order


def _send(f: dict, order_id: str, who: str = "dp", json: dict | None = None):  # noqa: ANN202
    return client.post(f"/delivery/orders/{order_id}/whatsapp/invoice", headers=f["h"][who], json=json)


def _manual(order_id: str) -> list[WhatsAppMessage]:
    with SessionLocal() as db:
        return (db.query(WhatsAppMessage)
                .filter(WhatsAppMessage.order_id == order_id, WhatsAppMessage.kind == "invoice",
                        WhatsAppMessage.trigger == "manual")
                .order_by(WhatsAppMessage.created_at).all())


def _age_messages(order_id: str, seconds: int = 31) -> None:
    with SessionLocal() as db:
        for m in db.query(WhatsAppMessage).filter(WhatsAppMessage.order_id == order_id):
            m.created_at = datetime.now(timezone.utc) - timedelta(seconds=seconds)
        db.commit()


@pytest.fixture
def f():
    return _firm()


def test_assigned_partner_sends_and_repeat_sends_are_allowed(f, post):
    order = _order(f)
    r = _send(f, order["id"])
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "sent" and r.json()["kind"] == "invoice" and r.json()["invoice_id"]
    assert r.json()["requested_by"] == f["u"]["dp"]
    for _ in range(2):                                   # 2nd and 3rd copy, 30 s apart
        _age_messages(order["id"])
        again = _send(f, order["id"])
        assert again.status_code == 200, again.text
    assert len(_manual(order["id"])) == 3


def test_double_tap_sends_once(f, post):
    order = _order(f)
    assert _send(f, order["id"]).status_code == 200
    calls = post.call_count
    r = _send(f, order["id"])
    assert r.status_code == 429, r.text
    detail = r.json()["detail"]
    assert detail["code"] == "RESEND_TOO_SOON" and 1 <= detail["retry_after"] <= 30
    assert r.headers.get("Retry-After") == str(detail["retry_after"])
    assert len(_manual(order["id"])) == 1 and post.call_count == calls


def test_failed_send_does_not_block_a_retry(f, post):
    order = _order(f)
    post.return_value = FAIL
    r = _send(f, order["id"])
    assert r.status_code == 200 and r.json()["status"] == "failed" and r.json()["error"]
    post.return_value = OK
    retry = _send(f, order["id"])
    assert retry.status_code == 200 and retry.json()["status"] == "sent"


def test_not_assigned_and_other_firm_are_not_found(f):
    order = _order(f)
    assert _send(f, order["id"], who="dp2").status_code == 404
    other = _firm()
    assert _send(other, order["id"], who="admin").status_code == 404
    assert _send(f, str(uuid.uuid4())).status_code == 404
    assert _manual(order["id"]) == []


def test_partner_on_the_delivery_may_send(f):
    order = _order(f, assign=None)
    assert _send(f, order["id"]).status_code == 404
    with SessionLocal() as db:
        db.add(Delivery(organization_id=f["org_id"], sales_order_id=order["id"],
                        delivery_note_number=f"DN-{uuid.uuid4().hex[:6]}", status="in_transit",
                        delivery_partner_id=f["u"]["dp"]))
        db.commit()
    assert _send(f, order["id"]).status_code == 200


def test_admin_may_send_any_order(f):
    order = _order(f, assign=None)
    assert _send(f, order["id"], who="admin").status_code == 200


def test_no_invoice_is_a_distinct_error(f):
    order = _order(f, invoiced=False)
    r = _send(f, order["id"])
    assert r.status_code == 409, r.text
    assert r.json()["detail"]["code"] == "NO_INVOICE"
    assert _manual(order["id"]) == []


def test_invoice_of_another_order_is_refused(f):
    order = _order(f)
    other = _order(f)
    inv = _send(f, other["id"]).json()["invoice_id"]
    r = _send(f, order["id"], json={"invoice_id": inv})
    assert r.status_code == 404
    assert _manual(order["id"]) == []


def test_default_partner_role_is_refused_on_the_order_route(f):
    """Why the app saw 403: the default Delivery Partner role has no sales_orders edit."""
    order = _order(f)
    r = client.post(f"/orders/{order['id']}/whatsapp/invoice", headers=f["h"]["dp"])
    assert r.status_code == 403, r.text
    assert _send(f, order["id"]).status_code == 200
