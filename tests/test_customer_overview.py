"""GET /customers/{customer_id}/overview (BACKEND_CUSTOMER_OVERVIEW.md): one read-only
response for the mobile Customer Details screen, gated only by "may this user see this
customer?"."""
import os
import sys
import uuid
from datetime import datetime, timedelta, timezone
from unittest.mock import patch
from urllib.parse import parse_qs, urlparse

import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from fastapi.testclient import TestClient  # noqa: E402

from app.core import r2  # noqa: E402
from app.core.config import settings  # noqa: E402
from app.core.database import Base, SessionLocal, auto_add_missing_columns, engine  # noqa: E402
from app.core.security import create_access_token, hash_password  # noqa: E402
from app.main import app  # noqa: E402
from app.models import (  # noqa: E402
    Customer, CustomerDocument, Organization, OrganizationStatus, Plan, Role, StoredFile, Team, User, UserRole, Visit,
)
from app.seed import seed_plans  # noqa: E402
from app.services import org_service, role_service  # noqa: E402

Base.metadata.create_all(bind=engine)
auto_add_missing_columns()
with SessionLocal() as _db:
    seed_plans(_db)

client = TestClient(app)

CUSTOMER_KEYS = {
    "id", "customer_id", "name", "business_name", "profile_photo_url", "is_active", "category", "industry",
    "contact_person", "designation", "phone", "alternate_mobile_number", "email", "website",
    "communication_preference", "billing_address", "delivery_address", "city", "state", "country", "pin_code",
    "map_latitude", "map_longitude", "gst_number", "pan_number", "tax_category", "tax_exempt", "currency",
    "assigned_sales_officer_id", "assigned_sales_officer_name", "lead_source", "territory", "customer_priority",
    "customer_tags", "customer_since", "payment_method", "notes", "credit_limit", "opening_balance",
    "total_billed", "total_received", "outstanding", "collection_status", "collectable_amount",
    "last_order_date", "last_visit_date", "created_at", "updated_at",
}
TOP_KEYS = {"customer", "summary", "ageing", "transactions", "orders", "payments", "pending_payments",
            "collected_payments", "visits", "documents"}
SUMMARY_KEYS = {"total_orders", "total_billed", "total_received", "opening_balance", "outstanding",
                "overdue_amount", "credit_limit", "available_credit"}
ORDER_KEYS = {"id", "order_number", "order_date", "status", "fulfillment_status", "total", "paid_amount", "balance",
              "payment_status", "fulfilment_method", "delivery_id", "delivery_number", "delivery_partner_id"}
PAYMENT_KEYS = {"id", "reference_number", "payment_date", "amount", "payment_method", "status", "payment_proof_url"}
TX_KEYS = {"type", "reference_id", "reference_number", "date", "description", "debit", "credit", "balance",
           "due_date", "status"}
VISIT_KEYS = {"id", "visit_date", "purpose", "outcome", "status", "notes", "check_in_time", "check_out_time",
              "visited_by_name"}
DOC_KEYS = {"file_id", "name", "document_type", "mime_type", "url"}


def _h(user_id: str, org_id: str, system_role: str = "staff") -> dict:
    return {"Authorization": f"Bearer {create_access_token(user_id, system_role, org_id)}"}


def _user(db, org_id: str, name: str, role: Role | None, team_id: str | None = None,  # noqa: ANN001
          legacy: UserRole | None = None) -> User:
    u = User(organization_id=org_id, name=name, email=f"{name.lower()}_{uuid.uuid4().hex[:8]}@example.com",
             password_hash=hash_password("Password@123"), role=legacy, role_id=role.id if role else None,
             team_id=team_id, is_active=True, status="active")
    db.add(u)
    db.flush()
    return u


def _firm() -> dict:
    with SessionLocal() as db:
        org = Organization(name=f"Store {uuid.uuid4().hex[:6]}", email=f"o_{uuid.uuid4().hex[:8]}@example.com")
        org_service.start_trial(db, org)
        org.plan_id = db.query(Plan).filter(Plan.name == "Pro").first().id
        org.status = OrganizationStatus.ACTIVE
        db.add(org)
        db.flush()
        role_service.seed_default_roles(db, org.id)
        roles = {r.name: r for r in db.query(Role).filter(Role.organization_id == org.id)}
        admin = User(organization_id=org.id, name="Admin", email=f"a_{uuid.uuid4().hex[:10]}@example.com",
                     password_hash=hash_password("Password@123"), role=UserRole.ADMIN, system_role="admin",
                     is_active=True, status="active")
        db.add(admin)
        db.flush()
        # Sales Manager: a custom "team" role with no orders / payments / visits permission at all.
        manager_role = Role(organization_id=org.id, name="Sales Manager", workspace="sales", data_scope="team",
                            permissions={"customers": {"view": True}})
        # A custom delivery role (not named "Delivery Partner", own scope): sees a customer only
        # through a delivery assigned to it.
        driver_role = Role(organization_id=org.id, name="Driver", workspace="delivery", data_scope="own",
                           permissions={"customers": {"view": True}, "deliveries": {"view": True, "edit": True}})
        bare_role = Role(organization_id=org.id, name="Viewer", workspace="sales", data_scope="all", permissions={})
        db.add_all([manager_role, driver_role, bare_role])
        db.flush()
        team = Team(organization_id=org.id, name="North")
        db.add(team)
        db.flush()
        partner = _user(db, org.id, "Partner", roles["Delivery Partner"], legacy=UserRole.DELIVERY_PARTNER)
        partner2 = _user(db, org.id, "Partner2", roles["Delivery Partner"], legacy=UserRole.DELIVERY_PARTNER)
        officer = _user(db, org.id, "Officer", roles["Sales Officer"], legacy=UserRole.SALES_OFFICER)
        teammate = _user(db, org.id, "Teammate", roles["Sales Officer"], team_id=team.id, legacy=UserRole.SALES_OFFICER)
        manager = _user(db, org.id, "Manager", manager_role, team_id=team.id)
        driver = _user(db, org.id, "Driver", driver_role)
        viewer = _user(db, org.id, "Viewer", bare_role)
        team.manager_id = manager.id
        db.commit()
        ids = {k: v.id for k, v in dict(partner=partner, partner2=partner2, officer=officer, teammate=teammate,
                                        manager=manager, driver=driver, viewer=viewer).items()}
        return {"org_id": org.id, "ah": _h(admin.id, org.id, "admin"), "admin_id": admin.id, **ids,
                **{f"h_{k}": _h(v, org.id) for k, v in ids.items()}}


def _customer(f: dict, assigned_to: str | None = None, name: str = "Cust") -> str:
    body = {"name": f"{name} {uuid.uuid4().hex[:4]}", "phone": "9876543210", "billing_address": "1 MG Road",
            "delivery_address": "1 MG Road"}
    r = client.post("/customers", json=body, headers=f["ah"])
    assert r.status_code == 201, r.text
    cid = r.json()["id"]
    with SessionLocal() as db:
        c = db.get(Customer, cid)
        c.assigned_sales_officer_id = assigned_to
        c.maps_latitude, c.maps_longitude = 28.6139, 77.209
        db.commit()
    return cid


def _product(f: dict) -> str:
    r = client.post("/products", json={"name": f"Rice {uuid.uuid4().hex[:4]}", "pricing": {"selling_price": 100},
                                       "opening_stock": 100}, headers=f["ah"])
    assert r.status_code == 201, r.text
    return r.json()["id"]


def _order(f: dict, customer_id: str, **extra) -> dict:
    body = {"customer_id": customer_id, "fulfilment_method": "delivery", "delivery_address": "1 MG Road",
            "items": [{"product_id": _product(f), "quantity": 2, "unit_price": 100.0}]}
    body.update(extra)
    r = client.post("/orders", json=body, headers=f["ah"])
    assert r.status_code == 201, r.text
    return r.json()


def _full_customer(f: dict, assigned_to: str | None) -> dict:
    """Takeaway (paid) + a delivery order delivered by another partner, both made by the
    admin; a completed and a planned visit by the admin; a document and a profile photo in R2."""
    cid = _customer(f, assigned_to)
    takeaway = _order(f, cid, fulfilment_method="pickup", delivery_method="takeaway",
                      payment_status="paid", paid_amount=200, payment_method="cash")
    delivered = _order(f, cid, payment_status="pending", delivery_partner_id=f["partner2"])
    r = client.patch(f"/deliveries/{delivered['id']}/status", json={"status": "Delivered"}, headers=f["ah"])
    assert r.status_code == 200, r.text
    now = datetime.now(timezone.utc)
    with SessionLocal() as db:
        db.add_all([
            Visit(organization_id=f["org_id"], customer_id=cid, user_id=f["admin_id"], visit_date=now - timedelta(days=2),
                  visit_type="meeting", purpose="Intro", status="completed"),
            Visit(organization_id=f["org_id"], customer_id=cid, user_id=f["admin_id"], visit_date=now + timedelta(days=1),
                  visit_type="meeting", purpose="Follow up", status="planned"),
        ])
        photo = StoredFile(organization_id=f["org_id"], filename="face.jpg", content_type="image/jpeg", size=10,
                           storage_key=f"{f['org_id']}/{uuid.uuid4()}")
        doc_file = StoredFile(organization_id=f["org_id"], filename="gst.pdf", content_type="application/pdf",
                              size=10, storage_key=f"{f['org_id']}/{uuid.uuid4()}")
        db.add_all([photo, doc_file])
        db.flush()
        db.add(CustomerDocument(customer_id=cid, organization_id=f["org_id"], document_type="gst_certificate",
                                name="gst.pdf", content_type="application/pdf", size=10,
                                url=f"/files/{doc_file.id}", file_id=doc_file.id))
        db.get(Customer, cid).profile_image_id = f"/files/{photo.id}"
        db.commit()
    return {"id": cid, "takeaway": takeaway["id"], "delivered": delivered["id"]}


@pytest.fixture()
def r2_fake():
    """R2 'configured' with fake credentials: presigned URLs are computed locally (no network)."""
    r2._client = None
    with patch.multiple(settings, r2_account_id="acct123", r2_access_key_id="AKIAFAKEKEY",
                        r2_secret_access_key="fake-secret", r2_bucket_name="private-bucket"):
        yield
    r2._client = None


def _get(f: dict, who: str, cid: str):  # noqa: ANN202
    return client.get(f"/customers/{cid}/overview", headers=f["ah"] if who == "admin" else f[f"h_{who}"])


def _assert_full(body: dict, c: dict) -> None:
    assert set(body) == TOP_KEYS
    assert set(body["customer"]) == CUSTOMER_KEYS
    assert set(body["summary"]) == SUMMARY_KEYS
    assert set(body["ageing"]) == {"0_30", "31_60", "61_90", "90_plus"}
    assert set(body["pending_payments"]) == {"summary", "items"} and set(body["collected_payments"]) == {"summary", "items"}
    assert set(body["visits"]) == {"summary", "items"}
    orders = body["orders"]
    assert {o["id"] for o in orders} == {c["takeaway"], c["delivered"]}
    assert all(set(o) == ORDER_KEYS for o in orders)
    assert {o["fulfilment_method"] for o in orders} == {"pickup", "delivery"}
    delivered = next(o for o in orders if o["id"] == c["delivered"])
    assert delivered["fulfillment_status"] == "delivered" and delivered["delivery_id"]
    assert [o["order_date"] for o in orders] == sorted((o["order_date"] for o in orders), reverse=True)
    assert body["payments"] and all(set(p) == PAYMENT_KEYS for p in body["payments"])
    assert all(set(t) == TX_KEYS for t in body["transactions"]) and body["transactions"]
    v = body["visits"]
    assert v["summary"] == {"total": 2, "completed": 1, "pending": 1}
    assert all(set(i) == VISIT_KEYS for i in v["items"]) and v["items"][0]["status"] == "planned"
    assert v["items"][0]["visited_by_name"] == "Admin"
    assert len(body["documents"]) == 1 and set(body["documents"][0]) == DOC_KEYS
    # numbers are numbers
    cu = body["customer"]
    for key in ("credit_limit", "opening_balance", "total_billed", "total_received", "outstanding",
                "collectable_amount", "map_latitude", "map_longitude"):
        assert isinstance(cu[key], (int, float)) and not isinstance(cu[key], bool), key
    assert all(isinstance(body["summary"][k], (int, float)) for k in SUMMARY_KEYS)
    assert all(isinstance(o[k], (int, float)) for o in orders for k in ("total", "paid_amount", "balance"))
    assert cu["total_billed"] == 400 and cu["customer_tags"] == []
    # signed URLs: open without a token
    for url in (cu["profile_photo_url"], body["documents"][0]["url"]):
        q = parse_qs(urlparse(url).query)
        assert url.startswith("https://acct123.r2.cloudflarestorage.com/private-bucket/")
        assert "X-Amz-Signature" in q and q["X-Amz-Expires"] == ["3600"]


# ------------------------------------------------------------------ each role, in scope


@pytest.mark.parametrize("who, assigned", [
    # partner: an own-scope Delivery Partner sees a customer assigned to them (client points
    # 2026-12-29: not every customer of the firm any more).
    ("admin", None), ("partner", "partner"), ("officer", "officer"), ("manager", "teammate"), ("viewer", None),
])
def test_in_scope_customer_full_response(r2_fake, who, assigned):
    """viewer: a role with NO sales_orders / payments / visits permission, scope all."""
    f = _firm()
    c = _full_customer(f, f[assigned] if assigned else None)
    r = _get(f, who, c["id"])
    assert r.status_code == 200, r.text
    _assert_full(r.json(), c)


# ------------------------------------------------------------------ out of scope


def test_sales_officer_only_assigned(r2_fake):
    f = _firm()
    mine, other = _customer(f, f["officer"]), _customer(f, f["teammate"])
    assert _get(f, "officer", mine).status_code == 200
    r = _get(f, "officer", other)
    assert r.status_code == 404 and r.json() == {"detail": "Customer not found"}


def test_sales_manager_only_team(r2_fake):
    f = _firm()
    team_c, outside = _customer(f, f["teammate"]), _customer(f, f["officer"])
    assert _get(f, "manager", team_c).status_code == 200
    assert _get(f, "manager", outside).status_code == 404


def test_custom_delivery_role_sees_customer_through_its_delivery(r2_fake):
    f = _firm()
    plain, delivered_to = _customer(f), _customer(f)
    _order(f, delivered_to, payment_status="pending", delivery_partner_id=f["driver"])
    assert client.get(f"/customers/{plain}", headers=f["h_driver"]).status_code == 404     # GET /customers rule
    assert _get(f, "driver", plain).status_code == 404
    assert _get(f, "driver", delivered_to).status_code == 200


def test_unknown_and_other_firm_are_the_same_404(r2_fake):
    f, other = _firm(), _firm()
    theirs = _customer(other)
    for who in ("admin", "partner", "officer", "manager"):
        a, b = _get(f, who, theirs), _get(f, who, str(uuid.uuid4()))
        assert a.status_code == b.status_code == 404 and a.json() == b.json()


def test_no_token_is_401():
    f = _firm()
    cid = _customer(f)
    assert client.get(f"/customers/{cid}/overview").status_code == 401
    assert client.get(f"/customers/{cid}/overview", headers={"Authorization": "Bearer nope"}).status_code == 401


def test_empty_customer_lists_are_empty(r2_fake):
    f = _firm()
    body = _get(f, "admin", _customer(f)).json()
    for key in ("transactions", "orders", "payments", "documents"):
        assert body[key] == [], key
    assert body["visits"]["items"] == [] and body["pending_payments"]["items"] == []
    assert body["customer"]["profile_photo_url"] is None and body["customer"]["last_order_date"] is None


def test_file_not_in_r2_gives_null_url():
    """Without R2 (DB-stored files) there is no URL that opens without a token: null."""
    f = _firm()
    cid = _customer(f)
    with SessionLocal() as db:
        stored = StoredFile(organization_id=f["org_id"], filename="x.jpg", content_type="image/jpeg", size=1, data=b"x")
        db.add(stored)
        db.flush()
        db.get(Customer, cid).profile_image_id = stored.id
        db.commit()
    assert _get(f, "admin", cid).json()["customer"]["profile_photo_url"] is None


# ------------------------------------------------------------------ existing endpoints unchanged


def test_existing_customer_endpoints_unchanged():
    f = _firm()
    c = _full_customer(f, f["officer"])
    # The partner still gets 403 where it did before; the payments list is the same rows.
    assert client.get(f"/customers/{c['id']}/payments", headers=f["h_partner"]).status_code == 403
    assert client.get(f"/orders/{c['takeaway']}", headers=f["h_partner"]).status_code == 403
    rows = client.get(f"/customers/{c['id']}/payments", headers=f["ah"])
    assert rows.status_code == 200 and len(rows.json()) == 1
    assert client.get(f"/customers/{c['id']}", headers=f["h_officer"]).status_code == 200
    assert client.get(f"/customers/{c['id']}", headers=f["h_manager"]).status_code == 404   # team != assignee here
