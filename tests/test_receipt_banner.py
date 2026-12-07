"""Company Branding > Receipt Banner: saved on the company settings, printed across the top of
the customer payment receipt PDF, fitted to one fixed size (1200 x 600, 2 : 1) whatever the
upload's dimensions. Only the company's own banner is used; none -> the receipt is unchanged."""
import io
import os
import sys
import uuid

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from fastapi.testclient import TestClient  # noqa: E402
from PIL import Image  # noqa: E402

from app.core import whatsapp_pdf  # noqa: E402
from app.core.database import Base, SessionLocal, auto_add_missing_columns, engine  # noqa: E402
from app.core.security import create_access_token, hash_password  # noqa: E402
from app.main import app  # noqa: E402
from app.models import CustomerPayment, Organization, OrganizationStatus, Plan, User, UserRole  # noqa: E402
from app.seed import seed_plans  # noqa: E402
from app.services import org_service, role_service  # noqa: E402

Base.metadata.create_all(bind=engine)
auto_add_missing_columns()
with SessionLocal() as _db:
    seed_plans(_db)

client = TestClient(app)


def _firm() -> dict:
    with SessionLocal() as db:
        org = Organization(name=f"Paradise {uuid.uuid4().hex[:6]}", email=f"o_{uuid.uuid4().hex[:8]}@example.com")
        org_service.start_trial(db, org)
        org.plan_id = db.query(Plan).filter(Plan.name == "Enterprise").first().id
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


def _png(size: tuple[int, int], mode: str = "RGB") -> bytes:
    buf = io.BytesIO()
    Image.new(mode, size, (139, 0, 0) if mode == "RGB" else (139, 0, 0, 200)).save(buf, "PNG")
    return buf.getvalue()


def _upload(f: dict, data: bytes, name: str = "banner.png", ctype: str = "image/png") -> str:
    r = client.post("/files/upload", files={"file": (name, data, ctype)}, headers=f["h"])
    assert r.status_code == 201, r.text
    return r.json()["url"]


def _receipt_pdf(f: dict) -> bytes:
    c = client.post("/customers", json={"name": "Buyer", "phone": "9876543210"}, headers=f["h"]).json()
    p = client.post("/products", json={"name": f"Biryani {uuid.uuid4().hex[:4]}", "pricing": {"selling_price": 250},
                                       "opening_stock": 20}, headers=f["h"]).json()
    r = client.post("/orders", json={"customer_id": c["id"], "fulfilment_method": "pickup", "delivery_method": "takeaway",
                                     "payment_status": "partial", "paid_amount": 100, "payment_method": "cash",
                                     "items": [{"product_id": p["id"], "quantity": 1, "unit_price": 250}]}, headers=f["h"])
    assert r.status_code == 201, r.text
    order_id = r.json()["id"]
    with SessionLocal() as db:
        pay = db.query(CustomerPayment).filter(CustomerPayment.order_id == order_id).first()
    r = client.get(f"/orders/{order_id}/payments/{pay.id}/receipt/pdf", headers=f["h"])
    assert r.status_code == 200 and r.content[:4] == b"%PDF", r.text[:200]
    return r.content


def _page_height_pt(pdf: bytes) -> float:
    import re
    m = re.search(rb"/MediaBox\s*\[\s*0(?:\.0+)?\s+0(?:\.0+)?\s+([\d.]+)\s+([\d.]+)\s*\]", pdf)
    return float(m.group(2))


def test_fit_banner_always_gives_the_fixed_size():
    for size, mode in (((1600, 450), "RGB"), ((300, 900), "RGB"), ((50, 25), "RGB"), ((2000, 1000), "RGBA")):
        out = whatsapp_pdf.fit_banner(_png(size, mode))
        img = Image.open(io.BytesIO(out))
        assert img.size == (1200, 600) and img.format == "JPEG", (size, mode)
    assert whatsapp_pdf.fit_banner(b"not an image") is None
    assert whatsapp_pdf.fit_banner(None) is None


def test_save_get_clear_and_invoice_settings_untouched():
    f = _firm()
    url = _upload(f, _png((1600, 450)))
    r = client.put("/organizations/settings", json={"receipt_banner_url": url}, headers=f["h"])
    assert r.status_code == 200, r.text
    assert r.json()["receipt_banner_url"] == url
    assert client.get("/organizations/settings", headers=f["h"]).json()["receipt_banner_url"] == url
    # Saving invoice settings keeps the banner; the banner does not leak into invoice settings.
    r = client.patch("/invoice-settings", json={"template": "classic"}, headers=f["h"])
    assert r.status_code == 200, r.text
    assert "receipt_banner_url" not in r.json()
    assert client.get("/organizations/settings", headers=f["h"]).json()["receipt_banner_url"] == url
    # Other branding fields are independent.
    other = _upload(f, _png((400, 200)))
    client.put("/organizations/settings", json={"banner_url": other}, headers=f["h"])
    got = client.get("/organizations/settings", headers=f["h"]).json()
    assert got["receipt_banner_url"] == url and got["banner_url"] == other
    # Clear
    r = client.put("/organizations/settings", json={"receipt_banner_url": None}, headers=f["h"])
    assert r.status_code == 200 and r.json()["receipt_banner_url"] is None


def test_invalid_or_foreign_banner_refused():
    f, other = _firm(), _firm()
    pdf_url = _upload(f, b"%PDF-1.4 not an image", "doc.pdf", "application/pdf")
    r = client.put("/organizations/settings", json={"receipt_banner_url": pdf_url}, headers=f["h"])
    assert r.status_code == 422, r.text
    foreign = _upload(other, _png((800, 400)))
    r = client.put("/organizations/settings", json={"receipt_banner_url": foreign}, headers=f["h"])
    assert r.status_code == 422, r.text
    assert client.get("/organizations/settings", headers=f["h"]).json()["receipt_banner_url"] is None


def test_receipt_pdf_prints_the_company_banner_on_top():
    f = _firm()
    plain = _receipt_pdf(f)                                    # no banner set: unchanged layout
    url = _upload(f, _png((1600, 450)))
    assert client.put("/organizations/settings", json={"receipt_banner_url": url}, headers=f["h"]).status_code == 200
    with_banner = _receipt_pdf(f)
    # The banner (60 mm + 4 mm gap) replaces the plain top margin.
    grown = _page_height_pt(with_banner) - _page_height_pt(plain)
    expected_mm = whatsapp_pdf.BANNER_H + 4 - (whatsapp_pdf.MARGIN + 2)
    assert abs(grown - expected_mm * 72 / 25.4) < 1, grown
    assert with_banner.count(b"/Subtype /Image") == plain.count(b"/Subtype /Image") + 1
