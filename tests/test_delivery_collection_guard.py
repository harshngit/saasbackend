"""POST /deliveries/{id}/collections is guarded by require_collection_create:
Deliveries > Create (delivery partners) or Payments > Create (accounts staff); admins always.
A Delivery Partner may only collect on a delivery assigned to them. Tests only -- the guard
already existed, no code changed."""
import os
import sys
import uuid

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from fastapi.testclient import TestClient  # noqa: E402

from app.core.database import Base, SessionLocal, auto_add_missing_columns, engine  # noqa: E402
from app.core.security import create_access_token, hash_password  # noqa: E402
from app.main import app  # noqa: E402
from app.models import Organization, OrganizationStatus, Plan, Role, User, UserRole  # noqa: E402
from app.seed import seed_plans  # noqa: E402
from app.services import org_service, role_service  # noqa: E402

Base.metadata.create_all(bind=engine)
auto_add_missing_columns()
with SessionLocal() as _db:
    seed_plans(_db)

client = TestClient(app)
PW = "Password@123"


def _h(u: User) -> dict:
    return {"Authorization": f"Bearer {create_access_token(u.id, u.system_role or 'staff', u.organization_id)}"}


def _setup() -> dict:
    with SessionLocal() as db:
        org = Organization(name=f"Firm {uuid.uuid4().hex[:6]}", email=f"o_{uuid.uuid4().hex[:8]}@example.com")
        org_service.start_trial(db, org)
        org.plan_id = db.query(Plan).filter(Plan.name == "Enterprise").first().id
        org.status = OrganizationStatus.ACTIVE
        db.add(org)
        db.flush()
        role_service.seed_default_roles(db, org.id)
        roles = {r.name: r for r in db.query(Role).filter(Role.organization_id == org.id)}
        nothing = Role(organization_id=org.id, name=f"No Collect {uuid.uuid4().hex[:4]}",
                       permissions={"deliveries": {"view": True}, "payments": {"view": True}})
        db.add(nothing)
        db.flush()

        def person(name, system_role, role, role_id=None):  # noqa: ANN001, ANN202
            u = User(organization_id=org.id, name=name, email=f"{name.lower()}_{uuid.uuid4().hex[:8]}@example.com",
                     password_hash=hash_password(PW), role=role, system_role=system_role, role_id=role_id,
                     is_active=True, status="active")
            db.add(u)
            return u
        admin = person("Admin", "admin", UserRole.ADMIN)
        p1 = person("PartnerOne", "staff", UserRole.DELIVERY_PARTNER, roles["Delivery Partner"].id)
        p2 = person("PartnerTwo", "staff", UserRole.DELIVERY_PARTNER, roles["Delivery Partner"].id)
        acc = person("Accountant", "staff", UserRole.ACCOUNTANT, roles["Accountant"].id)
        sales = person("Sales", "staff", UserRole.SALES_OFFICER, roles["Sales Officer"].id)
        plain = person("Plain", "staff", UserRole.ACCOUNTANT, nothing.id)
        db.commit()
        users = {k: db.get(User, v.id) for k, v in
                 dict(admin=admin, p1=p1, p2=p2, acc=acc, sales=sales, plain=plain).items()}
        for u in users.values():
            db.expunge(u)
    h = _h(users["admin"])
    veh = client.post("/vehicles", json={"vehicle_number": f"MH{uuid.uuid4().hex[:6].upper()}", "vehicle_type": "Van"},
                      headers=h).json()["id"]
    cust = client.post("/customers", json={"name": "Buyer"}, headers=h).json()["id"]
    prod = client.post("/products", json={"name": f"P {uuid.uuid4().hex[:4]}", "pricing": {"selling_price": 100},
                                          "opening_stock": 50}, headers=h).json()["id"]

    def delivery_for(partner: User) -> str:
        r = client.post("/orders", json={"customer_id": cust, "fulfilment_method": "delivery", "delivery_address": "x",
                                         "items": [{"product_id": prod, "quantity": 1, "unit_price": 100}]}, headers=h)
        assert r.status_code == 201, r.text
        order = r.json()
        if order["status"] == "draft":
            assert client.post(f"/orders/{order['id']}/confirm", headers=h).status_code == 200
        r = client.post("/deliveries", json={"order_id": order["id"], "delivery_partner_id": partner.id, "vehicle_id": veh,
                                             "items": [{"order_item_id": order["items"][0]["id"], "planned_quantity": 1}]},
                        headers=h)
        assert r.status_code == 201, r.text
        return r.json()["id"]
    return {"users": users, "d1": delivery_for(users["p1"]), "d2": delivery_for(users["p2"])}


def _collect(user: User, delivery_id: str):  # noqa: ANN202
    return client.post(f"/deliveries/{delivery_id}/collections", json={"amount": 10, "payment_mode": "cash"},
                       headers=_h(user))


def test_collection_guard_matrix():
    s = _setup()
    u = s["users"]
    r = _collect(u["p1"], s["d1"])                       # own delivery
    assert r.status_code == 201, r.text
    r = _collect(u["p1"], s["d2"])                       # another partner's delivery
    assert r.status_code == 403 and "not assigned to you" in r.text, r.text
    assert _collect(u["sales"], s["d1"]).status_code == 403          # neither deliveries:create nor payments:create
    assert _collect(u["plain"], s["d1"]).status_code == 403          # custom role without either right
    r = _collect(u["acc"], s["d1"])                      # default Accountant: payments:create (accounts staff)
    assert r.status_code == 201, r.text
    assert _collect(u["admin"], s["d2"]).status_code == 201           # admin: not permission-checked


def test_unknown_delivery_is_404():
    s = _setup()
    assert _collect(s["users"]["p1"], str(uuid.uuid4())).status_code == 404
