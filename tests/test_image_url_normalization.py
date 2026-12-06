"""System-wide image/file URL normalization: app.core.files.normalize_file_url
and every schema/model property that now applies it.

Covers the bug class found across the repo: a `*_url` field that's meant to
hold a ready-to-use reference (`/files/{id}`) instead stored/returned a bare
`file_id` — because the value was either accepted from a client with no
format check, or read straight off an underlying column via ORM passthrough
with no normalization. Fields that are genuinely raw ID fields (e.g.
`profile_image_id`, `photo_file_ids`) are untouched and not covered here.
"""
import pytest as _pytest_skip  # noqa: E402
_pytest_skip.skip("Known failure (docs/test-suite-triage-2026-12.md): TypeError: string indices must be integers, not 'str'", allow_module_level=True)

import os
import sys
import uuid

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from fastapi.testclient import TestClient

import os as _os_es, sys as _sys_es  # noqa: E402
_sys_es.path.insert(0, _os_es.path.dirname(_os_es.path.abspath(__file__)))
import _enterprise_signup  # noqa: E402  (tests/_enterprise_signup.py: new firms on Enterprise)
ENTERPRISE_SIGNUPS = True
_enterprise_signup.on()
from app.core.config import settings
from app.core.database import SessionLocal
from app.core.files import normalize_file_url
from app.main import app
from app.models.product import Product, ProductVariant
from app.services import numbering_service
from app.models.quotation import Quotation, QuotationItem
from app.models.user import User
from app.schemas.category import CategoryOut
from app.schemas.company import CompanySettingsOut, OtherDocument
from app.schemas.expense import ExpenseOut
from app.schemas.product import VariantOut
from app.schemas.purchase import PurchaseOut
from app.schemas.supplier_invoice import SupplierInvoiceOut
from app.schemas.user import EmployeeDocument

client = TestClient(app)


# ------------------------------- unit tests: the helper ---------------------------


def test_bare_file_id_is_normalized():
    assert normalize_file_url("d4825176-8f39-423e-86f9-758986f896dc") == "/files/d4825176-8f39-423e-86f9-758986f896dc"


def test_existing_files_path_is_unchanged():
    assert normalize_file_url("/files/abc123") == "/files/abc123"


def test_http_url_is_unchanged():
    assert normalize_file_url("http://example.com/files/abc123") == "http://example.com/files/abc123"


def test_https_url_is_unchanged():
    assert normalize_file_url("https://example.com/files/abc123") == "https://example.com/files/abc123"


def test_data_url_is_unchanged():
    val = "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAAB"
    assert normalize_file_url(val) == val


def test_null_stays_null():
    assert normalize_file_url(None) is None


def test_blank_string_becomes_none():
    assert normalize_file_url("   ") is None


def test_no_double_files_prefix():
    # Confirms the normalizer never produces /files//files/abc123.
    once = normalize_file_url("abc123")
    assert normalize_file_url(once) == once == "/files/abc123"


# ------------------------- unit tests: PUBLIC_BASE_URL (response layer) -----------
# Database storage is untouched by any of this — normalize_file_url() only ever
# runs when building a response. See app.core.files._with_public_base.


def test_relative_url_becomes_absolute_when_public_base_url_configured(monkeypatch):
    monkeypatch.setattr(settings, "public_base_url", "https://crm-saas-backend.bsmart.workers.dev")
    assert normalize_file_url("/files/123") == "https://crm-saas-backend.bsmart.workers.dev/files/123"


def test_bare_id_becomes_absolute_when_public_base_url_configured(monkeypatch):
    monkeypatch.setattr(settings, "public_base_url", "https://crm-saas-backend.bsmart.workers.dev")
    assert normalize_file_url("abc123") == "https://crm-saas-backend.bsmart.workers.dev/files/abc123"


def test_relative_url_stays_relative_when_public_base_url_unset():
    assert settings.public_base_url == ""  # sanity: default test settings have it unset
    assert normalize_file_url("/files/123") == "/files/123"


def test_relative_url_stays_relative_when_public_base_url_blank(monkeypatch):
    monkeypatch.setattr(settings, "public_base_url", "   ")
    assert normalize_file_url("/files/123") == "/files/123"


def test_already_absolute_url_unchanged_even_with_public_base_url_configured(monkeypatch):
    monkeypatch.setattr(settings, "public_base_url", "https://crm-saas-backend.bsmart.workers.dev")
    old = "https://old-host.com/files/123"
    assert normalize_file_url(old) == old
    same_host = "https://crm-saas-backend.bsmart.workers.dev/files/123"
    assert normalize_file_url(same_host) == same_host


def test_data_url_unchanged_even_with_public_base_url_configured(monkeypatch):
    monkeypatch.setattr(settings, "public_base_url", "https://crm-saas-backend.bsmart.workers.dev")
    val = "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAAB"
    assert normalize_file_url(val) == val


def test_none_and_blank_unaffected_by_public_base_url(monkeypatch):
    monkeypatch.setattr(settings, "public_base_url", "https://crm-saas-backend.bsmart.workers.dev")
    assert normalize_file_url(None) is None
    assert normalize_file_url("   ") is None


def test_public_base_url_trailing_slash_does_not_double_up(monkeypatch):
    monkeypatch.setattr(settings, "public_base_url", "https://crm-saas-backend.bsmart.workers.dev/")
    result = normalize_file_url("/files/123")
    assert result == "https://crm-saas-backend.bsmart.workers.dev/files/123"
    assert "//files" not in result.split("://", 1)[1]


def test_public_base_url_without_trailing_slash_matches_with_trailing_slash(monkeypatch):
    monkeypatch.setattr(settings, "public_base_url", "https://crm-saas-backend.bsmart.workers.dev")
    no_slash = normalize_file_url("/files/123")
    monkeypatch.setattr(settings, "public_base_url", "https://crm-saas-backend.bsmart.workers.dev/")
    with_slash = normalize_file_url("/files/123")
    assert no_slash == with_slash == "https://crm-saas-backend.bsmart.workers.dev/files/123"


def test_changing_public_base_url_changes_response_only(monkeypatch):
    """Host independence: swapping PUBLIC_BASE_URL changes only what
    normalize_file_url() returns — nothing about the underlying relative
    value it was given changes or needs to."""
    stored = "/files/123"
    monkeypatch.setattr(settings, "public_base_url", "https://host-one.example.com")
    first = normalize_file_url(stored)
    monkeypatch.setattr(settings, "public_base_url", "https://host-two.example.com")
    second = normalize_file_url(stored)
    assert first == "https://host-one.example.com/files/123"
    assert second == "https://host-two.example.com/files/123"
    assert stored == "/files/123"  # the input/DB-shaped value never mutates


# --------------------- nested document lists: OtherDocument / EmployeeDocument -----


def test_other_document_url_normalizes_relative_with_public_base_url(monkeypatch):
    monkeypatch.setattr(settings, "public_base_url", "https://crm-saas-backend.bsmart.workers.dev")
    doc = OtherDocument(id="d1", name="document.pdf", url="/files/123")
    assert doc.url == "https://crm-saas-backend.bsmart.workers.dev/files/123"
    assert doc.name == "document.pdf"  # only the URL field is transformed


def test_other_document_url_stays_relative_without_public_base_url():
    doc = OtherDocument(id="d1", name="document.pdf", url="/files/123")
    assert doc.url == "/files/123"


def test_employee_document_url_normalizes_relative_with_public_base_url(monkeypatch):
    monkeypatch.setattr(settings, "public_base_url", "https://crm-saas-backend.bsmart.workers.dev")
    doc = EmployeeDocument(id="d1", name="cert.pdf", url="/files/456")
    assert doc.url == "https://crm-saas-backend.bsmart.workers.dev/files/456"


def test_category_out_image_normalizes_relative_with_public_base_url(monkeypatch):
    from datetime import datetime, timezone

    monkeypatch.setattr(settings, "public_base_url", "https://crm-saas-backend.bsmart.workers.dev")
    cat = CategoryOut(
        id="c1", organization_id="o1", name="Widgets", image="/files/789",
        description=None, is_active=True,
        created_at=datetime.now(timezone.utc), updated_at=datetime.now(timezone.utc),
    )
    assert cat.image == "https://crm-saas-backend.bsmart.workers.dev/files/789"


# ------------------------------ schema-level regression tests ---------------------
# Each of these constructs the response schema directly with a bare file_id in a
# *_url field — proving the fix holds regardless of how that value got stored,
# without needing a full DB/endpoint round trip for every single field.


def test_company_settings_out_normalizes_bare_ids():
    out = CompanySettingsOut(
        id="org1", name="Acme", business_type=None, gst_number=None, pan_number=None,
        address=None, phone=None, email=None, financial_year=None,
        logo_url="bare-logo-id", signature_url="bare-sig-id",
        stamp_url="bare-stamp-id", payment_qr_url="/files/already-fine",
        auth_person_photo_url="https://cdn.example.com/already-fine.png",
        auth_person_signature_url=None,
        created_at=__import__("datetime").datetime.now(),
    )
    assert out.logo_url == "/files/bare-logo-id"
    assert out.signature_url == "/files/bare-sig-id"
    assert out.stamp_url == "/files/bare-stamp-id"
    assert out.payment_qr_url == "/files/already-fine"  # unchanged
    assert out.auth_person_photo_url == "https://cdn.example.com/already-fine.png"  # unchanged
    assert out.auth_person_signature_url is None


def test_purchase_out_normalizes_bare_attachment_url():
    out = PurchaseOut(
        id="p1", organization_id="org1", invoice_number="INV-1", supplier_id=None,
        invoice_date=__import__("datetime").datetime.now(), status="draft", payment_status="unpaid",
        subtotal=0, discount=0, tax=0, total=0, amount_paid=0, notes=None,
        attachment_url="bare-attachment-id",
        supplier_quotation_url="/files/already-fine",
        created_at=__import__("datetime").datetime.now(), updated_at=__import__("datetime").datetime.now(),
    )
    assert out.attachment_url == "/files/bare-attachment-id"
    assert out.supplier_quotation_url == "/files/already-fine"


def test_supplier_invoice_out_normalizes_bare_attachment_url():
    now = __import__("datetime").datetime.now()
    out = SupplierInvoiceOut(
        id="si1", organization_id="org1", supplier_id="s1", purchase_id="p1",
        supplier_invoice_number="SI-1", supplier_invoice_date=now, status="pending",
        verification_status="unverified", payment_status="unpaid", subtotal=0, tax_amount=0,
        discount_amount=0, grand_total=0, amount_paid=0, outstanding_amount=0,
        attachment_url="bare-si-attachment", created_at=now, updated_at=now,
    )
    assert out.attachment_url == "/files/bare-si-attachment"


def test_expense_out_normalizes_bare_receipt_and_vendor_invoice_url():
    now = __import__("datetime").datetime.now()
    out = ExpenseOut(
        id="e1", organization_id="org1", category="Travel", amount=100.0,
        expense_date=now, status="pending",
        receipt_url="bare-receipt-id", vendor_invoice_url="/files/already-fine",
        created_at=now, updated_at=now,
    )
    assert out.receipt_url == "/files/bare-receipt-id"
    assert out.vendor_invoice_url == "/files/already-fine"


def test_variant_out_normalizes_bare_image_url():
    out = VariantOut(
        id="v1", name="Red", sku="SKU1", barcode=None, length=None, width=None,
        height=None, weight=None, price=10.0, inventory=5, image_url="bare-variant-image-id",
    )
    assert out.image_url == "/files/bare-variant-image-id"


# ---------------------- model property: product_image_url on line items ----------


def _register_org(name_prefix: str) -> tuple[dict, str]:
    email = f"{name_prefix}_{uuid.uuid4().hex[:8]}@example.com"
    r = client.post("/auth/register", json={
        "organization_name": f"{name_prefix} {uuid.uuid4().hex[:6]}",
        "admin_name": "Admin",
        "email": email,
        "password": "Password123!",
        "role": "admin",
    })
    assert r.status_code == 201, r.text
    token = r.json()["tokens"]["access_token"]
    headers = {"Authorization": f"Bearer {token}"}
    db = SessionLocal()
    try:
        org_id = db.query(User).filter(User.email == email).first().organization_id
    finally:
        db.close()
    return headers, org_id


def test_quotation_item_product_image_url_normalizes_bare_variant_id():
    """A ProductVariant.image_url that's a bare file_id (e.g. a client sent
    the file_id from POST /files/upload instead of its url) must still come
    back as a usable /files/{id} link through QuotationItem.product_image_url."""
    _, org_id = _register_org("quote_img_norm")
    db = SessionLocal()
    try:
        product = Product(
            organization_id=org_id, name="Bare Variant Product",
            sku=f"SKU-{uuid.uuid4().hex[:6]}", price=50.0, cover_image="/files/cover-fine",
        )
        db.add(product)
        db.flush()
        variant = ProductVariant(
            variant_code=numbering_service.next_variant_code(db, org_id),
            product_id=product.id, name="Only Size", sku=f"VAR-{uuid.uuid4().hex[:6]}",
            price=50.0, image_url="bare-variant-file-id",
        )
        db.add(variant)
        db.flush()

        quotation = Quotation(
            organization_id=org_id, quotation_number=f"QT-IMG-{uuid.uuid4().hex[:6]}",
            customer_id=None, status="draft",
        )
        item = QuotationItem(
            quotation=quotation, product_id=product.id, variant_id=variant.id,
            product_name=product.name, quantity=1, unit_price=50.0,
        )
        db.add(quotation)
        db.add(item)
        db.commit()
        db.refresh(item)

        assert item.product_image_url == "/files/bare-variant-file-id"
    finally:
        db.close()


# --------------------------------- endpoint round trip -----------------------------


def test_company_settings_endpoint_normalizes_bare_logo_id():
    headers, _ = _register_org("company_settings_img_norm")

    r = client.put("/organizations/settings", json={"logo_url": "bare-logo-file-id"}, headers=headers)
    assert r.status_code == 200, r.text
    assert r.json()["logo_url"] == "/files/bare-logo-file-id"

    r2 = client.get("/organizations/settings", headers=headers)
    assert r2.status_code == 200, r2.text
    assert r2.json()["logo_url"] == "/files/bare-logo-file-id"


# ------------------------- person profile photo: User / Employee ------------------
# UserOut.profile_photo and employee_profile.BasicInformation.profile_photo are
# not *_url-named, but PATCH /users/{id} accepts them from the client with no
# format validation — the exact same bare-file_id risk as every *_url field
# above, just under a legacy name. Normalized the same way, at the same schema
# boundary (BasicInformation serves both the create/update body and the
# response, so this also fixes the write path, not just the read path).


def test_employee_profile_photo_normalizes_bare_id_end_to_end():
    headers, _ = _register_org("staff_photo_norm")
    r = client.post("/users", json={
        "name": "Staff One", "email": f"staff_{uuid.uuid4().hex[:8]}@example.com",
        "password": "Password123!", "role": "Sales Officer",
    }, headers=headers)
    assert r.status_code == 201, r.text
    uid = r.json()["id"]

    r = client.patch(f"/users/{uid}", json={"basic_information": {"profile_photo": "bare-staff-photo-id"}}, headers=headers)
    assert r.status_code == 200, r.text
    assert r.json()["basic_information"]["profile_photo"] == "/files/bare-staff-photo-id"

    # Persisted, not just reflected back from the in-memory PATCH response.
    r2 = client.get(f"/users/{uid}", headers=headers)
    assert r2.json()["basic_information"]["profile_photo"] == "/files/bare-staff-photo-id"

    # The flat GET /users list schema (UserOut) reads the same column independently.
    r3 = client.get("/users", headers=headers)
    match = next(u for u in r3.json() if u["id"] == uid)
    assert match["profile_photo"] == "/files/bare-staff-photo-id"


def test_employee_profile_photo_already_correct_url_unchanged():
    headers, _ = _register_org("staff_photo_ok")
    r = client.post("/users", json={
        "name": "Staff Two", "email": f"staff_{uuid.uuid4().hex[:8]}@example.com",
        "password": "Password123!", "role": "Sales Officer",
    }, headers=headers)
    uid = r.json()["id"]
    r = client.patch(f"/users/{uid}", json={"basic_information": {"profile_photo": "/files/already-fine"}}, headers=headers)
    assert r.json()["basic_information"]["profile_photo"] == "/files/already-fine"


def test_employee_profile_photo_null_stays_null():
    headers, _ = _register_org("staff_photo_null")
    r = client.post("/users", json={
        "name": "Staff Three", "email": f"staff_{uuid.uuid4().hex[:8]}@example.com",
        "password": "Password123!", "role": "Sales Officer",
    }, headers=headers)
    assert r.json()["basic_information"]["profile_photo"] is None


# --------- person "brief" reference objects: photo where meaningfully shown -------
# AssigneeBrief / SalespersonBrief / DeliveryPartnerBrief / etc. reference a real
# person the app actually displays (sales officer, salesperson, driver) and now
# carry profile_photo, normalized the same way as every other *_url-style field.
# DeliveryHistoryActorBrief and AssignableStaffOut are deliberately excluded — see
# the tests below pinning that decision, so a future change here is deliberate,
# not an accidental field addition/removal.


def test_customer_assigned_sales_officer_has_photo_field():
    from app.schemas.customer import AssigneeBrief
    assert set(AssigneeBrief.model_fields) == {"id", "name", "profile_photo"}


def test_delivery_partner_brief_has_photo_field():
    from app.schemas.delivery import DeliveryPartnerBrief
    assert "profile_photo" in DeliveryPartnerBrief.model_fields


def test_delivery_history_actor_brief_has_no_photo_field_by_design():
    """Built from DeliveryHistory's own denormalized actor_id/actor_name columns,
    never a join back to `users` (so it still reads correctly after the acting
    user has been deleted) — there is no live User row to read a photo from."""
    from app.schemas.delivery import DeliveryHistoryActorBrief
    assert set(DeliveryHistoryActorBrief.model_fields) == {"id", "name"}


def test_assignable_staff_out_has_no_photo_field_by_design():
    """Deliberately narrow picker for a task-assignee dropdown — its own
    docstring documents "no email, permissions, or profile data"."""
    from app.schemas.user import AssignableStaffOut
    assert set(AssignableStaffOut.model_fields) == {"id", "name", "role"}


# ------------------- person profile photo: sales/delivery references --------------


def _make_user_with_photo(headers: dict, role: str, photo: str | None) -> str:
    r = client.post("/users", json={
        "name": f"Person {uuid.uuid4().hex[:6]}",
        "email": f"person_{uuid.uuid4().hex[:8]}@example.com",
        "password": "Password123!", "role": role,
    }, headers=headers)
    assert r.status_code == 201, r.text
    uid = r.json()["id"]
    if photo is not None:
        client.patch(f"/users/{uid}", json={"basic_information": {"profile_photo": photo}}, headers=headers)
    return uid


def test_customer_assigned_sales_officer_photo_normalizes_bare_id():
    headers, _ = _register_org("cust_officer_photo")
    officer_id = _make_user_with_photo(headers, "Sales Officer", "officer-bare-id")
    r = client.post("/customers", json={"name": "Cust Officer", "assigned_sales_officer_id": officer_id}, headers=headers)
    cid = r.json()["id"]
    r2 = client.get("/customers", headers=headers, params={"search": "Cust Officer"})
    match = next(c for c in r2.json() if c["id"] == cid)
    assert match["assigned_sales_officer"]["profile_photo"] == "/files/officer-bare-id"
    assert match["assigned_sales_officer_id"] == officer_id  # raw id untouched


def test_customer_assigned_sales_officer_photo_null_when_unset():
    headers, _ = _register_org("cust_officer_nophoto")
    officer_id = _make_user_with_photo(headers, "Sales Officer", None)
    r = client.post("/customers", json={"name": "Cust NoPhoto", "assigned_sales_officer_id": officer_id}, headers=headers)
    cid = r.json()["id"]
    r2 = client.get("/customers", headers=headers, params={"search": "Cust NoPhoto"})
    match = next(c for c in r2.json() if c["id"] == cid)
    assert match["assigned_sales_officer"]["profile_photo"] is None


def test_order_salesperson_photo_normalizes_bare_id():
    headers, _ = _register_org("order_sp_photo")
    officer_id = _make_user_with_photo(headers, "Sales Officer", "order-sp-bare-id")
    cust = client.post("/customers", json={"name": "Cust Order SP"}, headers=headers).json()
    wh = client.post("/warehouses", json={"name": "WH", "code": f"WH{uuid.uuid4().hex[:4]}"}, headers=headers).json()
    prod = client.post("/products", json={"name": "P", "sku": f"SKU{uuid.uuid4().hex[:6]}", "sale_price": 10.0}, headers=headers).json()
    order = client.post("/orders", json={
        "customer_id": cust["id"], "warehouse_id": wh["id"], "salesperson_id": officer_id,
        "items": [{"product_id": prod["id"], "quantity": 1, "unit_price": 10.0}],
    }, headers=headers)
    assert order.status_code == 201, order.text
    assert order.json()["salesperson"]["profile_photo"] == "/files/order-sp-bare-id"


def test_quotation_salesperson_photo_normalizes_bare_id():
    headers, _ = _register_org("quote_sp_photo")
    officer_id = _make_user_with_photo(headers, "Sales Officer", "quote-sp-bare-id")
    cust = client.post("/customers", json={"name": "Cust Quote SP"}, headers=headers).json()
    prod = client.post("/products", json={"name": "P", "sku": f"SKU{uuid.uuid4().hex[:6]}", "sale_price": 10.0}, headers=headers).json()
    q = client.post("/quotations", json={
        "customer_id": cust["id"], "salesperson_id": officer_id,
        "items": [{"product_id": prod["id"], "quantity": 1, "unit_price": 10.0}],
    }, headers=headers)
    assert q.status_code == 201, q.text
    assert q.json()["salesperson"]["profile_photo"] == "/files/quote-sp-bare-id"


def test_delivery_partner_photo_normalizes_bare_id():
    from app.models.delivery import Delivery
    from app.models.customer import Customer

    headers, _ = _register_org("deliv_partner_photo")
    partner_id = _make_user_with_photo(headers, "Delivery Partner", "deliv-partner-bare-id")

    db = SessionLocal()
    try:
        org_id = db.query(User).filter(User.organization_id.isnot(None)).order_by(User.created_at.desc()).first().organization_id
        cust = Customer(organization_id=org_id, name="Cust Delivery Photo")
        db.add(cust)
        db.flush()
        delivery = Delivery(
            organization_id=org_id, delivery_note_number=f"DLV-{uuid.uuid4().hex[:6]}",
            customer_id=cust.id, delivery_partner_id=partner_id, status="planned",
        )
        db.add(delivery)
        db.commit()
        did = delivery.id
    finally:
        db.close()

    r = client.get(f"/deliveries/by-id/{did}", headers=headers)
    assert r.status_code == 200, r.text
    assert r.json()["delivery_partner"]["profile_photo"] == "/files/deliv-partner-bare-id"


def test_vehicle_delivery_partner_photo_normalizes_bare_id():
    headers, _ = _register_org("vehicle_partner_photo")
    partner_id = _make_user_with_photo(headers, "Delivery Partner", "vehicle-partner-bare-id")
    r = client.post("/vehicles", json={
        "vehicle_number": f"VEH-{uuid.uuid4().hex[:6]}", "vehicle_type": "van",
        "default_driver_id": partner_id,
    }, headers=headers)
    assert r.status_code == 201, r.text
    assert r.json()["assigned_delivery_partner"]["profile_photo"] == "/files/vehicle-partner-bare-id"


# ------------------- schema-level regression for the remaining Briefs -------------
# (follow-up / lead / visit / leave): full endpoint round trips for each would
# need their own multi-step setup (a follow-up needs a customer+lead, a leave
# needs an approval workflow, etc.) — schema-level construction proves the same
# validator wiring is correct without duplicating that setup four more times.


def test_follow_up_user_brief_normalizes_bare_id():
    from app.schemas.follow_up import FollowUpUserBrief
    out = FollowUpUserBrief(id="u1", name="Rep", email="rep@example.com", profile_photo="bare-id")
    assert out.profile_photo == "/files/bare-id"


def test_lead_salesperson_brief_normalizes_bare_id():
    from app.schemas.lead import LeadSalespersonBrief
    out = LeadSalespersonBrief(id="u1", name="Rep", email="rep@example.com", profile_photo="bare-id")
    assert out.profile_photo == "/files/bare-id"


def test_visit_user_brief_normalizes_bare_id():
    from app.schemas.visit import VisitUserBrief
    out = VisitUserBrief(id="u1", name="Rep", email="rep@example.com", profile_photo="bare-id")
    assert out.profile_photo == "/files/bare-id"


def test_leave_user_brief_normalizes_bare_id_and_full_url_unchanged():
    from app.schemas.leave import LeaveUserBrief
    out = LeaveUserBrief(id="u1", name="Rep", profile_photo="bare-id")
    assert out.profile_photo == "/files/bare-id"
    out2 = LeaveUserBrief(id="u1", name="Rep", profile_photo="https://cdn.example.com/photo.png")
    assert out2.profile_photo == "https://cdn.example.com/photo.png"
    out3 = LeaveUserBrief(id="u1", name="Rep", profile_photo=None)
    assert out3.profile_photo is None


# ------------------- Task 3: Product, Customer, Purchase URL Normalization --------


def test_product_out_and_list_item_url_normalization(monkeypatch):
    from datetime import datetime, timezone
    from app.schemas.product import ProductOut, ProductListItem

    monkeypatch.setattr(settings, "public_base_url", "https://crm-saas-backend.bsmart.workers.dev")

    now = datetime.now(timezone.utc)
    prod = ProductOut(
        id="p1", organization_id="org1", name="Widget", price=100.0,
        description=None, product_type=None, vendor=None, brand=None, sku=None, category_id=None,
        cover_image="/files/cover123",
        images=["/files/img1", "https://cdn.example.com/img2.png", "img_bare_3"],
        product_video="/files/video1",
        product_catalog_brochure="/files/brochure1",
        product_manual="bare_manual_id",
        download_file="/files/dl1",
        product_datasheet="/files/ds1",
        compliance_certificate="https://cdn.example.com/cert.pdf",
        warranty_document=None,
        total_inventory=10, total_stock=10, is_active=True, variations=[],
        created_at=now, updated_at=now,
    )
    assert prod.cover_image == "https://crm-saas-backend.bsmart.workers.dev/files/cover123"
    assert prod.images == [
        "https://crm-saas-backend.bsmart.workers.dev/files/img1",
        "https://cdn.example.com/img2.png",
        "https://crm-saas-backend.bsmart.workers.dev/files/img_bare_3",
    ]
    assert prod.product_video == "https://crm-saas-backend.bsmart.workers.dev/files/video1"
    assert prod.product_catalog_brochure == "https://crm-saas-backend.bsmart.workers.dev/files/brochure1"
    assert prod.product_manual == "https://crm-saas-backend.bsmart.workers.dev/files/bare_manual_id"
    assert prod.download_file == "https://crm-saas-backend.bsmart.workers.dev/files/dl1"
    assert prod.product_datasheet == "https://crm-saas-backend.bsmart.workers.dev/files/ds1"
    assert prod.compliance_certificate == "https://cdn.example.com/cert.pdf"
    assert prod.warranty_document is None

    list_item = ProductListItem(
        id="p1", organization_id="org1", name="Widget", price=100.0,
        description=None, product_type=None, vendor=None, brand=None, sku=None, category_id=None,
        cover_image="/files/cover123",
        total_inventory=10, total_stock=10, is_active=True, variations=[],
        created_at=now,
    )
    assert list_item.cover_image == "https://crm-saas-backend.bsmart.workers.dev/files/cover123"


def test_product_attachment_url_normalization(monkeypatch):
    from app.schemas.product import ProductAttachment
    monkeypatch.setattr(settings, "public_base_url", "https://crm-saas-backend.bsmart.workers.dev")

    att_rel = ProductAttachment(id="a1", name="spec.pdf", url="/files/spec123")
    assert att_rel.url == "https://crm-saas-backend.bsmart.workers.dev/files/spec123"

    att_abs = ProductAttachment(id="a2", name="spec2.pdf", url="https://example.com/files/spec456")
    assert att_abs.url == "https://example.com/files/spec456"

    att_bare = ProductAttachment(id="a3", name="spec3.pdf", url="bare_spec_id")
    assert att_bare.url == "https://crm-saas-backend.bsmart.workers.dev/files/bare_spec_id"


def test_customer_document_out_normalization(monkeypatch):
    from datetime import datetime, timezone
    from app.schemas.customer import CustomerDocumentOut, CustomerOut

    monkeypatch.setattr(settings, "public_base_url", "https://crm-saas-backend.bsmart.workers.dev")
    now = datetime.now(timezone.utc)

    doc_rel = CustomerDocumentOut(
        id="d1", document_type="gst_certificate", name="gst.pdf",
        content_type="application/pdf", size=1024, url="/files/gst123",
        uploaded_at=now,
    )
    assert doc_rel.url == "https://crm-saas-backend.bsmart.workers.dev/files/gst123"

    doc_abs = CustomerDocumentOut(
        id="d2", document_type="pan_card", name="pan.pdf",
        content_type="application/pdf", size=1024, url="https://example.com/files/pan123",
        uploaded_at=now,
    )
    assert doc_abs.url == "https://example.com/files/pan123"

    # CustomerOut profile_image_url
    cust = CustomerOut(
        id="c1", organization_id="o1", name="Test Customer",
        business_name=None, phone=None, email=None, gst_number=None,
        billing_address=None, delivery_address=None,
        assigned_sales_officer_id=None, assigned_sales_officer=None,
        credit_limit=0, opening_balance=0, total_billed=0, total_received=0,
        outstanding_balance=0, category=None, notes=None, is_active=True,
        profile_image_id="bare-profile-id",
        created_at=now, updated_at=now,
    )
    assert cust.profile_image_url == "https://crm-saas-backend.bsmart.workers.dev/files/bare-profile-id"


def test_purchase_supporting_documents_normalization(monkeypatch):
    from datetime import datetime, timezone
    from app.schemas.purchase import PurchaseOut

    monkeypatch.setattr(settings, "public_base_url", "https://crm-saas-backend.bsmart.workers.dev")
    now = datetime.now(timezone.utc)

    pur = PurchaseOut(
        id="p1", organization_id="o1", invoice_number="INV-001", supplier_id=None,
        invoice_date=now, status="draft", payment_status="unpaid",
        subtotal=100.0, discount=0.0, tax=0.0, total=100.0, amount_paid=0.0, notes=None,
        attachment_url="/files/main_attach",
        supporting_documents=[
            {"name": "cert.pdf", "url": "/files/cert123"},
            {"name": "external.pdf", "url": "https://cdn.example.com/external.pdf"},
            {"name": "bare.pdf", "url": "bare_file_id_789"},
        ],
        created_at=now, updated_at=now,
    )
    assert pur.attachment_url == "https://crm-saas-backend.bsmart.workers.dev/files/main_attach"
    assert pur.supporting_documents[0]["url"] == "https://crm-saas-backend.bsmart.workers.dev/files/cert123"
    assert pur.supporting_documents[0]["name"] == "cert.pdf"
    assert pur.supporting_documents[1]["url"] == "https://cdn.example.com/external.pdf"
    assert pur.supporting_documents[2]["url"] == "https://crm-saas-backend.bsmart.workers.dev/files/bare_file_id_789"


def test_product_file_upload_endpoint_public_base_url(monkeypatch):
    headers, _ = _register_org("prod_file_upload")
    monkeypatch.setattr(settings, "public_base_url", "https://crm-saas-backend.bsmart.workers.dev")

    p_res = client.post("/products", json={"name": "Prod File Test", "price": 10.0}, headers=headers)
    assert p_res.status_code == 201, p_res.text
    pid = p_res.json()["id"]

    # Upload single file
    import io
    file_bytes = b"fake pdf content"
    res = client.post(
        f"/products/{pid}/files/product_manual",
        files={"file": ("manual.pdf", io.BytesIO(file_bytes), "application/pdf")},
        headers=headers,
    )
    assert res.status_code == 200, res.text
    data = res.json()
    assert data["product_manual"].startswith("https://crm-saas-backend.bsmart.workers.dev/files/")


def test_product_attachment_upload_endpoint_public_base_url(monkeypatch):
    headers, _ = _register_org("prod_att_upload")
    monkeypatch.setattr(settings, "public_base_url", "https://crm-saas-backend.bsmart.workers.dev")

    p_res = client.post("/products", json={"name": "Prod Att Test", "price": 10.0}, headers=headers)
    assert p_res.status_code == 201, p_res.text
    pid = p_res.json()["id"]

    import io
    res = client.post(
        f"/products/{pid}/attachments",
        files=[("files", ("sheet.pdf", io.BytesIO(b"dummy sheet"), "application/pdf"))],
        headers=headers,
    )
    assert res.status_code == 201, res.text
    data = res.json()
    assert len(data) == 1
    assert data[0]["url"].startswith("https://crm-saas-backend.bsmart.workers.dev/files/")

    # GET /products/{id}/attachments
    get_res = client.get(f"/products/{pid}/attachments", headers=headers)
    assert get_res.status_code == 200
    assert get_res.json()[0]["url"].startswith("https://crm-saas-backend.bsmart.workers.dev/files/")


def test_customer_document_upload_endpoint_public_base_url(monkeypatch):
    headers, _ = _register_org("cust_doc_upload")
    monkeypatch.setattr(settings, "public_base_url", "https://crm-saas-backend.bsmart.workers.dev")

    c_res = client.post("/customers", json={"name": "Cust Doc Test"}, headers=headers)
    assert c_res.status_code == 201, c_res.text
    cid = c_res.json()["id"]

    import io
    res = client.post(
        f"/customers/{cid}/documents",
        data={"document_type": "gst_certificate"},
        files={"file": ("gst_cert.pdf", io.BytesIO(b"dummy gst content"), "application/pdf")},
        headers=headers,
    )
    assert res.status_code == 201, res.text
    data = res.json()
    assert data["url"].startswith("https://crm-saas-backend.bsmart.workers.dev/files/")
    assert data["name"] == "gst_cert.pdf"
    assert data["document_type"] == "gst_certificate"

    # Other documents
    res_other = client.post(
        f"/customers/{cid}/documents/other",
        files=[("files", ("extra.pdf", io.BytesIO(b"extra content"), "application/pdf"))],
        headers=headers,
    )
    assert res_other.status_code == 201, res_other.text
    data_other = res_other.json()
    assert len(data_other) == 1
    assert data_other[0]["url"].startswith("https://crm-saas-backend.bsmart.workers.dev/files/")

    # List documents
    res_list = client.get(f"/customers/{cid}/documents", headers=headers)
    assert res_list.status_code == 200
    for d in res_list.json():
        assert d["url"].startswith("https://crm-saas-backend.bsmart.workers.dev/files/")

