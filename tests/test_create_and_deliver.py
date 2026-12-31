"""POST /orders/create-and-deliver: one request, one transaction, same result as the
10 separate calls the delivery app makes today."""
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
    Customer, CustomerPayment, Delivery, IdempotencyKey, Invoice, Organization, OrganizationStatus, Plan,
    SalesOrder, StockMovement, User, UserRole, VehicleLoading, VehicleLoadingItem, WarehouseStock, WhatsAppMessage,
)
from app.seed import seed_plans  # noqa: E402
from app.services import org_service, role_service, whatsapp_service  # noqa: E402

Base.metadata.create_all(bind=engine)
auto_add_missing_columns()
with SessionLocal() as _db:
    seed_plans(_db)

client = TestClient(app)
crash_client = TestClient(app, raise_server_exceptions=False)
URL = "/orders/create-and-deliver"


@pytest.fixture()
def f() -> dict:
    with SessionLocal() as db:
        org = Organization(name=f"Store {uuid.uuid4().hex[:6]}", email=f"o_{uuid.uuid4().hex[:8]}@example.com")
        org_service.start_trial(db, org)
        org.plan_id = db.query(Plan).filter(Plan.name == "Pro").first().id
        org.status = OrganizationStatus.ACTIVE
        db.add(org)
        db.flush()
        role_service.seed_default_roles(db, org.id)
        admin = User(organization_id=org.id, name="admin", email=f"a_{uuid.uuid4().hex[:10]}@example.com",
                     password_hash=hash_password("Password@123"), role=UserRole.ADMIN, system_role="admin",
                     is_active=True, status="active")
        db.add(admin)
        db.commit()
        org_id = org.id
        ah = {"Authorization": f"Bearer {create_access_token(admin.id, 'admin', org.id)}"}
    email = f"d_{uuid.uuid4().hex[:6]}@example.com"
    r = client.post("/users", json={"name": "Driver", "email": email, "password": "Password@123",
                                    "role": "delivery_partner"}, headers=ah)
    assert r.status_code == 201, r.text
    partner_id = r.json()["id"]
    login = client.post("/auth/login", json={"email": email, "password": "Password@123"})
    ph = {"Authorization": f"Bearer {login.json()['tokens']['access_token']}"}
    veh = client.post("/vehicles", json={"vehicle_number": f"MH12-{uuid.uuid4().hex[:4].upper()}",
                                         "vehicle_type": "Truck"}, headers=ah)
    assert veh.status_code == 201, veh.text
    return {"org_id": org_id, "ah": ah, "ph": ph, "partner_id": partner_id, "vehicle_id": veh.json()["id"]}


def _product(f: dict, stock: int = 50) -> str:
    r = client.post("/products", json={"name": f"Rice {uuid.uuid4().hex[:4]}", "pricing": {"selling_price": 100},
                                       "opening_stock": stock}, headers=f["ah"])
    assert r.status_code == 201, r.text
    return r.json()["id"]


def _customer(f: dict, own: bool = True) -> str:
    """A customer in the partner's own list (assigned to him), as van sales need: a Delivery
    Partner orders only for his own customers (Sushil, 1229 item 6). own=False: one outside."""
    body = {"name": f"Rahul {uuid.uuid4().hex[:4]}", "phone": "9876543210"}
    if own:
        body["assigned_sales_officer_id"] = f["partner_id"]
    r = client.post("/customers", json=body, headers=f["ah"])
    assert r.status_code == 201, r.text
    return r.json()["id"]


def _body(f: dict, product_id: str, customer_id: str, qty: int = 3, paid: float = 0, **extra) -> dict:
    body = {"customer_id": customer_id, "fulfilment_method": "delivery", "delivery_address": "1 MG Road",
            "vehicle_id": f["vehicle_id"],
            "items": [{"product_id": product_id, "quantity": qty, "unit_price": 100.0}]}
    if paid:
        body.update(paid_amount=paid, payment_status="paid" if paid >= qty * 100 else "partial",
                    payment_method="cash")
    body.update(extra)
    return body


def _key() -> dict:
    return {"Idempotency-Key": str(uuid.uuid4())}


def _counts(org_id: str) -> dict:
    with SessionLocal() as db:
        def n(model) -> int:  # noqa: ANN001
            return db.query(model).filter(model.organization_id == org_id).count()
        return {
            "orders": n(SalesOrder), "deliveries": n(Delivery), "movements": n(StockMovement),
            "invoices": n(Invoice), "payments": n(CustomerPayment), "loadings": n(VehicleLoading),
            "keys": n(IdempotencyKey),
            "on_hand": sorted((s.product_id, s.on_hand_quantity) for s in
                              db.query(WarehouseStock).filter(WarehouseStock.organization_id == org_id)),
        }


def _snapshot(order_id: str, product_id: str) -> dict:
    """Everything the flow touches, for one order (ids left out)."""
    with SessionLocal() as db:
        order = db.get(SalesOrder, order_id)
        deliveries = db.query(Delivery).filter(Delivery.sales_order_id == order_id).all()
        invoices = db.query(Invoice).filter(Invoice.order_id == order_id).all()
        payments = db.query(CustomerPayment).filter(CustomerPayment.order_id == order_id).all()
        moves = db.query(StockMovement).filter(StockMovement.product_id == product_id).all()
        vli = db.query(VehicleLoadingItem).filter(VehicleLoadingItem.product_id == product_id).all()
        stock = db.query(WarehouseStock).filter(WarehouseStock.product_id == product_id).one()
        cust = db.get(Customer, order.customer_id)
        return {
            "order": (order.status, order.fulfilment_status, order.total,
                      [(i.quantity, i.delivered_quantity, i.reserved_quantity) for i in order.items]),
            "deliveries": [(d.status, d.delivery_partner_id, [(i.planned_quantity, i.picked_quantity,
                            i.loaded_quantity, i.delivered_quantity) for i in d.items]) for d in deliveries],
            "invoices": sorted((i.status, i.total, i.is_credit_note) for i in invoices),
            "payments": sorted((p.amount, p.payment_mode) for p in payments),
            "moves": sorted((m.movement_type, m.quantity) for m in moves),
            "vehicle": sorted((v.loaded_qty, v.delivered_qty) for v in vli),
            "on_hand": stock.on_hand_quantity,
            "customer": (cust.total_billed, cust.outstanding_balance),
        }


def _manual(f: dict, body: dict) -> str:
    """The app's 10 calls today (assign done by the admin: a default partner role gets 403 on it)."""
    ph = f["ph"]
    r = client.post("/orders", json={**body, "delivery_partner_id": f["partner_id"]}, headers=ph)
    assert r.status_code == 201, r.text
    order_id = r.json()["id"]
    r = client.patch(f"/orders/{order_id}/assign-delivery-partner",
                     json={"delivery_partner_id": f["partner_id"]}, headers=f["ah"])
    assert r.status_code == 200, r.text
    did = r.json()["delivery_id"]
    assert did
    assert client.post(f"/deliveries/{did}/accept", headers=ph).status_code == 200
    d = client.get(f"/deliveries/by-id/{did}", headers=ph).json()
    lines = [(i["id"], i["planned_quantity"]) for i in d["items"]]
    assert client.post(f"/deliveries/{did}/pick", json={"items": [
        {"delivery_item_id": i, "picked_quantity": q} for i, q in lines]}, headers=ph).status_code == 200
    assert client.post(f"/deliveries/{did}/ready", headers=ph).status_code == 200
    r = client.post(f"/deliveries/{did}/load", json={}, headers=ph)
    assert r.status_code == 200, r.text
    assert client.patch(f"/deliveries/by-id/{did}", json={"status": "in_transit"}, headers=ph).status_code == 200
    r = client.post(f"/deliveries/{did}/confirm", json={"items": [
        {"delivery_item_id": i, "delivered_quantity": q} for i, q in lines], "payment_amount": 0}, headers=ph)
    assert r.status_code == 200, r.text
    return order_id


# ------------------------------------------------------------------ happy path


def test_same_result_as_the_ten_manual_calls(f):
    p_manual, p_new = _product(f), _product(f)
    c_manual, c_new = _customer(f), _customer(f)
    manual_id = _manual(f, _body(f, p_manual, c_manual, qty=3, paid=200))

    r = client.post(URL, json=_body(f, p_new, c_new, qty=3, paid=200), headers={**f["ph"], **_key()})
    assert r.status_code == 201, r.text
    out = r.json()
    assert out["idempotent_replay"] is False and out["amount_due"] == 100.0
    assert out["delivery_id"] and out["invoice_id"] and out["payment_id"]
    assert _snapshot(out["order_id"], p_new) == _snapshot(manual_id, p_manual)
    snap = _snapshot(out["order_id"], p_new)
    assert snap["order"][:2] == ("completed", "delivered") and snap["deliveries"][0][0] == "delivered"
    assert snap["on_hand"] == 47 and snap["payments"] == [(200.0, "cash")]


def test_assign_delivery_partner_returns_delivery_id(f):
    r = client.post("/orders", json=_body(f, _product(f), _customer(f)), headers=f["ah"])
    assert r.status_code == 201, r.text
    r = client.patch(f"/orders/{r.json()['id']}/assign-delivery-partner",
                     json={"delivery_partner_id": f["partner_id"]}, headers=f["ah"])
    assert r.status_code == 200 and r.json()["delivery_id"]


# ------------------------------------------------------------------ all or nothing


@pytest.mark.parametrize("target", [
    "app.services.order_service.place_order",       # order creation
    "app.services.delivery_service.plan",           # delivery creation
    "app.services.delivery_service.load",           # stock move
    "app.routers.invoices.invoice_order",           # invoice
    "app.services.payment_service.record",          # payment
    "app.services.delivery_service.confirm",        # the last step: everything else already done
])
def test_failure_at_any_stage_saves_nothing(f, target):
    product, customer = _product(f), _customer(f)
    before = _counts(f["org_id"])
    with patch(target, side_effect=RuntimeError("injected")):
        r = crash_client.post(URL, json=_body(f, product, customer, paid=100), headers={**f["ph"], **_key()})
    assert r.status_code == 500
    assert _counts(f["org_id"]) == before


def test_insufficient_stock_keeps_the_error_shape_and_saves_nothing(f):
    product, customer = _product(f, stock=2), _customer(f)
    before = _counts(f["org_id"])
    r = client.post(URL, json=_body(f, product, customer, qty=5), headers={**f["ph"], **_key()})
    assert r.status_code == 400, r.text
    assert r.json()["detail"]["error"] == "INSUFFICIENT_STOCK"
    assert _counts(f["org_id"]) == before


# ------------------------------------------------------------------ idempotency


def test_retry_with_the_same_key_creates_nothing(f):
    body, key = _body(f, _product(f), _customer(f), paid=300), _key()
    first = client.post(URL, json=body, headers={**f["ph"], **key})
    assert first.status_code == 201, first.text
    after_first = _counts(f["org_id"])
    again = client.post(URL, json=body, headers={**f["ph"], **key})
    assert again.status_code == 200, again.text
    assert again.json() == {**first.json(), "idempotent_replay": True}
    assert _counts(f["org_id"]) == after_first


def test_same_key_with_another_body_is_409(f):
    product, customer, key = _product(f), _customer(f), _key()
    assert client.post(URL, json=_body(f, product, customer, qty=1), headers={**f["ph"], **key}).status_code == 201
    r = client.post(URL, json=_body(f, product, customer, qty=2), headers={**f["ph"], **key})
    assert r.status_code == 409 and r.json()["detail"]["code"] == "IDEMPOTENCY_KEY_REUSED"


def test_two_requests_with_the_same_key_at_the_same_time_make_one_order(f):
    """Race: the second request passed its key lookup before the first one committed. Its own
    commit then hits uq_idempotency_user_endpoint_key, everything it did is rolled back and it
    returns the first request's result."""
    from app.routers import create_and_deliver as cad

    body, key = _body(f, _product(f), _customer(f), paid=300), _key()
    first = client.post(URL, json=body, headers={**f["ph"], **key})
    assert first.status_code == 201, first.text
    after_first = _counts(f["org_id"])

    real = cad._stored
    calls = []

    def lookup_before_the_first_commit(db, user_id, k):
        calls.append(k)
        return None if len(calls) == 1 else real(db, user_id, k)

    with patch.object(cad, "_stored", side_effect=lookup_before_the_first_commit):
        second = client.post(URL, json=body, headers={**f["ph"], **key})
    assert len(calls) == 2  # the up-front lookup, then the one after the IntegrityError
    assert second.status_code == 200, second.text
    assert second.json() == {**first.json(), "idempotent_replay": True}
    assert _counts(f["org_id"]) == after_first  # one order, one payment, one key row, stock unchanged

def test_without_a_key_each_call_is_a_new_order(f):
    body = _body(f, _product(f), _customer(f))
    a = client.post(URL, json=body, headers=f["ph"])
    b = client.post(URL, json=body, headers=f["ph"])
    assert a.status_code == b.status_code == 201 and a.json()["order_id"] != b.json()["order_id"]


# ------------------------------------------------------------------ rules


def test_only_a_delivery_partner(f):
    r = client.post(URL, json=_body(f, _product(f), _customer(f)), headers={**f["ah"], **_key()})
    assert r.status_code == 403 and r.json()["detail"]["code"] == "NOT_A_DELIVERY_PARTNER"


def test_another_partner_in_the_body_is_refused(f):
    product, customer = _product(f), _customer(f)
    with SessionLocal() as db:
        admin_id = db.query(User).filter(User.organization_id == f["org_id"], User.system_role == "admin").first().id
    before = _counts(f["org_id"])
    r = client.post(URL, json=_body(f, product, customer, delivery_partner_id=admin_id), headers=f["ph"])
    assert r.status_code == 422 and r.json()["detail"]["code"] == "DELIVERY_PARTNER_MISMATCH"
    assert _counts(f["org_id"]) == before
    r = client.post(URL, json=_body(f, product, customer, delivery_partner_id=f["partner_id"]), headers=f["ph"])
    assert r.status_code == 201, r.text


def test_future_delivery_date_is_422(f):
    from datetime import datetime, timedelta, timezone
    future = (datetime.now(timezone.utc) + timedelta(days=2)).isoformat()
    r = client.post(URL, json=_body(f, _product(f), _customer(f), delivery_date=future), headers=f["ph"])
    assert r.status_code == 422 and r.json()["detail"]["code"] == "DELIVERY_DATE_IN_FUTURE"
    past = (datetime.now(timezone.utc) - timedelta(days=3)).isoformat()
    assert client.post(URL, json=_body(f, _product(f), _customer(f), delivery_date=past),
                       headers=f["ph"]).status_code == 201


def test_pickup_is_refused(f):
    r = client.post(URL, json=_body(f, _product(f), _customer(f), fulfilment_method="pickup"), headers=f["ph"])
    assert r.status_code == 422 and r.json()["detail"]["code"] == "DELIVERY_ONLY"


def test_paid_amount_makes_exactly_one_payment_and_no_payment_when_unpaid(f):
    paid = client.post(URL, json=_body(f, _product(f), _customer(f), qty=2, paid=200), headers=f["ph"]).json()
    unpaid = client.post(URL, json=_body(f, _product(f), _customer(f), qty=2), headers=f["ph"]).json()
    with SessionLocal() as db:
        assert db.query(CustomerPayment).filter(CustomerPayment.order_id == paid["order_id"]).count() == 1
        assert db.query(CustomerPayment).filter(CustomerPayment.order_id == unpaid["order_id"]).count() == 0
    assert paid["amount_due"] == 0 and unpaid["payment_id"] is None and unpaid["amount_due"] == 200


def test_whatsapp_receipt_as_usual_and_no_automatic_invoice(f, monkeypatch):
    ok = MagicMock(status_code=200)
    ok.json.return_value = {"status": "success", "hasError": False, "data": "req-1"}
    monkeypatch.setattr(whatsapp_service, "_submit", whatsapp_service._auto_send)
    with patch.multiple(settings, whatsapp_enabled=True, msg91_auth_key="test-key",
                        msg91_whatsapp_number="917981182186", public_base_url="https://api.example.com",
                        r2_account_id=""), \
            patch("app.services.whatsapp_service.http_requests.post", return_value=ok):
        r = client.post(URL, json=_body(f, _product(f), _customer(f), qty=2, paid=200), headers=f["ph"])
        assert r.status_code == 201, r.text
        with patch("app.services.delivery_service.confirm", side_effect=RuntimeError("injected")):
            failed = crash_client.post(URL, json=_body(f, _product(f), _customer(f), qty=1, paid=100),
                                       headers=f["ph"])
        assert failed.status_code == 500
    with SessionLocal() as db:
        msgs = db.query(WhatsAppMessage).filter(WhatsAppMessage.organization_id == f["org_id"]).all()
    assert [(m.kind, m.status, m.order_id) for m in msgs] == [("receipt", "sent", r.json()["order_id"])]


# ------------------------------------------------- own customers only (Sushil, 1229 item 6)

def _set_admin_access(user_id: str, on: bool) -> None:
    from app.models import Role
    with SessionLocal() as db:
        role = db.get(Role, db.get(User, user_id).role_id)
        role.admin_access = on
        db.commit()


def test_partner_cannot_van_sell_to_a_customer_outside_his_list_and_nothing_is_saved(f):
    product, outside = _product(f), _customer(f, own=False)
    before = _counts(f["org_id"])
    r = client.post(URL, json=_body(f, product, outside), headers={**f["ph"], **_key()})
    assert r.status_code == 403, r.text
    assert r.json()["detail"]["code"] == "CUSTOMER_NOT_IN_YOUR_LIST"
    assert _counts(f["org_id"]) == before


def test_van_sales_for_his_own_customer_work(f):
    product, own = _product(f), _customer(f)
    r = client.post(URL, json=_body(f, product, own), headers={**f["ph"], **_key()})
    assert r.status_code == 201, r.text


def test_partner_with_admin_access_may_van_sell_to_any_customer(f):
    product, outside = _product(f), _customer(f, own=False)
    _set_admin_access(f["partner_id"], True)
    try:
        r = client.post(URL, json=_body(f, product, outside), headers={**f["ph"], **_key()})
        assert r.status_code == 201, r.text
    finally:
        _set_admin_access(f["partner_id"], False)
