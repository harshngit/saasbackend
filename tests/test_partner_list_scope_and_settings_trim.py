"""Sushil's answers: the partner order list shows only the partner's own orders (the
ORDER_NOT_IN_YOUR_LIST rule), and settings values are trimmed before type parsing."""
import os
import sys
import uuid

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from app.core.config import Settings  # noqa: E402
from app.core.database import SessionLocal  # noqa: E402
from app.models import Role, User  # noqa: E402
from tests.test_bill_collect_payment_pending import (  # noqa: E402,F401  (wa: autouse fixture)
    PRICE, _approve, _collect, _customer, _invoice, _order, _ship, client, wa,
)
from tests.test_delivery_payment_not_completed import _firm, _partner  # noqa: E402


def _list(h, **params):  # noqa: ANN001, ANN202
    r = client.get("/dashboard/delivery-partner/orders", params={"page_size": 100, **params}, headers=h)
    assert r.status_code == 200, r.text
    return r.json()


def _admin_access(user_id, on=True):  # noqa: ANN001, ANN202
    with SessionLocal() as db:
        db.get(Role, db.get(User, user_id).role_id).admin_access = on
        db.commit()


def _setup():  # noqa: ANN202
    f = _firm()
    p1, p2 = _partner(f), _partner(f)
    mine_cust = _customer(f)
    mine = _order(f, mine_cust)
    _ship(f, p1, mine)                                   # delivered by p1
    _invoice(f, mine["id"])
    _approve(f, _collect(f["h"], mine_cust, 500))
    others = _order(f, _customer(f))
    _ship(f, p2, others)                                 # another partner's delivery
    admin_only = _order(f, _customer(f))                 # another customer, nobody's list
    return f, p1, p2, mine, others, admin_only


def test_partner_list_shows_only_his_own_orders_with_money_and_matching_totals(wa):
    f, p1, p2, mine, others, admin_only = _setup()
    body = _list(p1["h"])
    ids = {o["id"] for o in body["items"]}
    assert ids == {mine["id"]}
    assert body["total"] == 1 and body["total_pages"] == 1
    row = body["items"][0]
    detail = client.get(f"/orders/{mine['id']}", headers=f["h"]).json()
    assert row["paid_amount"] == detail["paid_amount"] == 500.0
    assert row["remaining_balance"] == detail["remaining_balance"] == PRICE - 500
    # search / filters / paging keep the rule
    assert _list(p1["h"], search=others["order_number"])["total"] == 0
    assert _list(p1["h"], search=mine["order_number"])["total"] == 1
    assert _list(p1["h"], page_size=1, page=2)["items"] == []
    # the other partner sees his own only
    assert {o["id"] for o in _list(p2["h"])["items"]} == {others["id"]}
    # the counter matches the list
    dash = client.get("/dashboard/delivery-partner", headers=p1["h"]).json()
    assert dash["total_company_orders"] == 1
    # GET /orders already used the same rule
    r = client.get("/orders", params={"page_size": 100}, headers=p1["h"])
    if r.status_code == 200:
        assert {o["id"] for o in r.json()["items"]} == {mine["id"]}


def test_admin_and_admin_access_are_not_filtered(wa):
    f, p1, p2, mine, others, admin_only = _setup()
    everything = {mine["id"], others["id"], admin_only["id"]}
    body = _list(f["h"])
    assert everything <= {o["id"] for o in body["items"]} and body["total"] >= 3
    _admin_access(p1["id"])
    body = _list(p1["h"])
    assert everything <= {o["id"] for o in body["items"]} and body["total"] >= 3
    assert client.get("/dashboard/delivery-partner", headers=p1["h"]).json()["total_company_orders"] >= 3


# ------------------------------------------------------------------ settings trimming


def _settings(monkeypatch, **env):  # noqa: ANN001, ANN202
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    return Settings(_env_file=None)


def test_booleans_ints_urls_lists_and_secrets_are_trimmed(monkeypatch):
    s = _settings(monkeypatch, WHATSAPP_ENABLED="true\n", DB_POOL_SIZE="8000\n",
                  PUBLIC_BASE_URL="https://api.example.com\n", CORS_ORIGINS="https://a.example,https://b.example\n",
                  JWT_SECRET="s3cr3t-value\r\n", WHATSAPP_AUTO_SEND_INVOICES=" false \r\n")
    assert s.whatsapp_enabled is True
    assert s.whatsapp_auto_send_invoices is False
    assert s.db_pool_size == 8000
    assert s.public_base_url == "https://api.example.com"
    assert s.cors_origin_list == ["https://a.example", "https://b.example"]
    assert s.jwt_secret == "s3cr3t-value"


def test_inside_of_a_value_is_kept_and_empty_stays_empty(monkeypatch):
    s = _settings(monkeypatch, CLIENT_IP_HEADER="", SMTP_FROM="  CRM Team <crm@example.com>\t\n")
    assert s.client_ip_header == ""
    assert s.smtp_from == "CRM Team <crm@example.com>"
