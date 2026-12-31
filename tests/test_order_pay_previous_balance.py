"""paid_amount on POST /orders and POST /orders/create-and-deliver may cover the customer's
previous balance: up to order total + what the customer owed before. The order is paid
first, the rest pays the older balance; all in one transaction."""
import os
import sys
import uuid
from unittest.mock import patch

import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from fastapi.testclient import TestClient  # noqa: E402

from app.core.database import Base, SessionLocal, auto_add_missing_columns, engine  # noqa: E402
from app.core.security import create_access_token, hash_password  # noqa: E402
from app.main import app  # noqa: E402
from app.models import (  # noqa: E402
    Customer, CustomerPayment, Invoice, Organization, OrganizationStatus, Plan, SalesOrder, User, UserRole,
)
from app.seed import seed_plans  # noqa: E402
from app.services import org_service, role_service  # noqa: E402

Base.metadata.create_all(bind=engine)
auto_add_missing_columns()
with SessionLocal() as _db:
    seed_plans(_db)

client = TestClient(app)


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
    prod = client.post("/products", json={"name": f"Rice {uuid.uuid4().hex[:4]}", "pricing": {"selling_price": 100},
                                          "opening_stock": 500}, headers=ah)
    assert prod.status_code == 201, prod.text
    # In the partner's own list: partners order only for their own customers (1229 item 6).
    cust = client.post("/customers", json={"name": f"Rahul {uuid.uuid4().hex[:4]}", "phone": "9876543210",
                                           "assigned_sales_officer_id": partner_id}, headers=ah)
    assert cust.status_code == 201, cust.text
    return {"org_id": org_id, "ah": ah, "ph": ph, "vehicle_id": veh.json()["id"],
            "product_id": prod.json()["id"], "customer_id": cust.json()["id"]}


def _body(f: dict, qty: int, paid: float = 0, status: str | None = None) -> dict:
    body = {"customer_id": f["customer_id"], "fulfilment_method": "delivery", "delivery_address": "1 MG Road",
            "vehicle_id": f["vehicle_id"],
            "items": [{"product_id": f["product_id"], "quantity": qty, "unit_price": 100.0}]}
    if paid:
        body.update(paid_amount=paid, payment_method="cash", payment_status=status or "paid")
    return body


def _previous_order(f: dict, qty: int) -> str:
    """An unpaid, delivered order: the customer owes qty * 100 before the new one."""
    r = client.post("/orders/create-and-deliver", json=_body(f, qty), headers=f["ph"])
    assert r.status_code == 201, r.text
    return r.json()["order_id"]


def _state(f: dict) -> dict:
    with SessionLocal() as db:
        cust = db.get(Customer, f["customer_id"])
        return {
            "outstanding": round(cust.outstanding_balance, 2),
            "received": round(cust.total_received or 0, 2),
            "orders": db.query(SalesOrder).filter(SalesOrder.organization_id == f["org_id"]).count(),
            "invoices": db.query(Invoice).filter(Invoice.organization_id == f["org_id"]).count(),
            "payments": db.query(CustomerPayment).filter(CustomerPayment.organization_id == f["org_id"]).count(),
        }


def _invoice(order_id: str) -> tuple:
    with SessionLocal() as db:
        inv = db.query(Invoice).filter(Invoice.order_id == order_id, Invoice.is_credit_note.is_(False)).one()
        return round(inv.total, 2), round(inv.amount_paid or 0, 2), inv.status


def _check_settled(f: dict, old_id: str, new_id: str, new_total: float, old_total: float) -> None:
    assert _invoice(new_id) == (new_total, new_total, "paid")
    assert _invoice(old_id) == (old_total, old_total, "paid")
    assert _state(f)["outstanding"] == 0
    with SessionLocal() as db:
        on_order = db.query(CustomerPayment).filter(CustomerPayment.order_id == new_id).all()
        assert [round(p.amount, 2) for p in on_order] == [new_total]   # only the order's part
        prev = db.query(CustomerPayment).filter(CustomerPayment.organization_id == f["org_id"],
                                                CustomerPayment.order_id.is_(None)).all()
        assert [round(p.amount, 2) for p in prev] == [old_total]
        assert prev[0].remaining_receivable == 0


@pytest.mark.parametrize("url,headers", [("/orders", "ah"), ("/orders/create-and-deliver", "ph")])
def test_pays_order_and_previous_balance(f: dict, url: str, headers: str) -> None:
    old_id = _previous_order(f, 16)                       # owes 1600
    assert _state(f)["outstanding"] == 1600
    r = client.post(url, json=_body(f, 6, paid=2200), headers=f[headers])   # 600 + 1600
    assert r.status_code == 201, r.text
    new_id = r.json().get("order_id") or r.json()["id"]
    if url.endswith("create-and-deliver"):
        assert r.json()["amount_due"] == 0
    _check_settled(f, old_id, new_id, 600, 1600)


def test_part_of_previous_balance(f: dict) -> None:
    old_id = _previous_order(f, 16)
    r = client.post("/orders", json=_body(f, 6, paid=1000), headers=f["ah"])   # 600 + 400 of 1600
    assert r.status_code == 201, r.text
    assert _invoice(r.json()["id"]) == (600, 600, "paid")
    assert _invoice(old_id) == (1600, 400, "partial")
    assert _state(f)["outstanding"] == 1200


def test_more_than_order_plus_previous_is_refused(f: dict) -> None:
    _previous_order(f, 16)
    before = _state(f)
    for url, h in (("/orders", "ah"), ("/orders/create-and-deliver", "ph")):
        r = client.post(url, json=_body(f, 6, paid=2201), headers=f[h])
        assert r.status_code == 400, r.text
        assert "2200" in r.text and "previous balance" in r.text
    assert _state(f) == before


def test_no_previous_balance_keeps_old_rule(f: dict) -> None:
    r = client.post("/orders", json=_body(f, 6, paid=601), headers=f["ah"])
    assert r.status_code == 400
    assert "cannot exceed order total (600.0)" in r.text


def test_failure_in_previous_part_saves_nothing(f: dict) -> None:
    _previous_order(f, 16)
    before = _state(f)
    for url, h in (("/orders", "ah"), ("/orders/create-and-deliver", "ph")):
        with patch("app.routers.sales_orders._pay_previous_balance", side_effect=ValueError("boom")):
            r = client.post(url, json=_body(f, 6, paid=2200), headers=f[h])
        assert r.status_code == 400, r.text
        assert _state(f) == before
