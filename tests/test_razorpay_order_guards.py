"""POST /billing/razorpay/order guards.

- A free plan (price 0 for the chosen cycle) answers 400 "This plan needs no payment"
  and never reaches Razorpay.
- A Razorpay SDK error answers 502 instead of an unhandled 500.
- Any other error (not from Razorpay) is not turned into a 502.

Calls the route function directly with stub objects: no database, no network.
"""
from types import SimpleNamespace

import pytest
import razorpay
from fastapi import HTTPException

from app.core.config import settings
from app.routers import billing as billing_router
from app.schemas.razorpay import RazorpayOrderRequest
from app.services import billing_service


class _StubDb:
    """Just enough of a Session for create_razorpay_order / create_order."""

    def __init__(self, plan):
        self.plan = plan
        self.added: list = []
        self.commits = 0

    def get(self, model, pk):
        return self.plan if pk == self.plan.id else None

    def add(self, obj):
        self.added.append(obj)

    def commit(self):
        self.commits += 1

    def refresh(self, obj):
        pass


def _setup(monkeypatch, price: float, order_create):
    monkeypatch.setattr(settings, "razorpay_key_id", "rzp_test_fake_key_id")
    monkeypatch.setattr(settings, "razorpay_key_secret", "fake_key_secret")
    monkeypatch.setattr(settings, "razorpay_webhook_secret", "fake_webhook_secret")

    calls: list = []

    def create(data=None, **_kwargs):
        calls.append(data)
        return order_create(data)

    fake_client = SimpleNamespace(order=SimpleNamespace(create=create))
    monkeypatch.setattr(billing_service, "_client", lambda: fake_client)

    plan = SimpleNamespace(id="plan-1", name="Test plan", is_active=True,
                           price_monthly=price, price_yearly=price)
    admin = SimpleNamespace(id="user-1", name="Admin", email="admin@example.com", phone=None,
                            organization=SimpleNamespace(id="org-1"))
    return _StubDb(plan), admin, calls


def _call(db, admin):
    payload = RazorpayOrderRequest(plan_id="plan-1", billing_cycle="monthly")
    return billing_router.create_razorpay_order(payload, admin=admin, db=db)


def test_free_plan_returns_400_and_never_calls_razorpay(monkeypatch):
    db, admin, calls = _setup(monkeypatch, 0, lambda data: {"id": "order_unused"})

    with pytest.raises(HTTPException) as exc_info:
        _call(db, admin)

    assert exc_info.value.status_code == 400
    assert exc_info.value.detail == "This plan needs no payment"
    assert calls == []
    assert db.added == [] and db.commits == 0


def test_razorpay_sdk_error_returns_502_and_adds_no_payment(monkeypatch):
    def fail(data):
        raise razorpay.errors.BadRequestError("Order amount less than minimum amount allowed")

    db, admin, calls = _setup(monkeypatch, 499, fail)

    with pytest.raises(HTTPException) as exc_info:
        _call(db, admin)

    assert exc_info.value.status_code == 502
    assert exc_info.value.detail == "Could not start the payment with Razorpay. Please try again."
    assert len(calls) == 1
    assert db.added == [] and db.commits == 0


def test_non_razorpay_error_is_not_turned_into_502(monkeypatch):
    def fail(data):
        raise RuntimeError("bug in our own code")

    db, admin, calls = _setup(monkeypatch, 499, fail)

    with pytest.raises(RuntimeError, match="bug in our own code"):
        _call(db, admin)

    assert len(calls) == 1
    assert db.added == []
