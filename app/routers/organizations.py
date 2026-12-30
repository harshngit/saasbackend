import json
import uuid
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, File, HTTPException, Query, Request, UploadFile, status
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.core.files import delete_replaced_file, normalize_file_url, save_upload
from app.core.deps import get_current_user, require_any_permission, require_permission, require_system_role, require_unlocked_org
from app.core import reference_data as R
from app.core.reference_data import (
    BANK_NAMES,
    BUSINESS_TYPES,
    COUNTRIES,
    CURRENCIES,
    INDIAN_STATES,
    INDUSTRIES,
    LANGUAGES,
    TIME_ZONES,
)
from app.models import Organization, Plan, SystemRole, User
from app.schemas.company import (
    BusinessDocumentSlot,
    CompanyCompleteness,
    CompanyOptions,
    CompanySettingsOut,
    CompanySettingsUpdate,
    CompanyStatus,
    FieldSettingsOut,
    FieldSettingsUpdate,
    OtherDocument,
    UploadResponse,
)
from app.schemas.organization import OrganizationOut, OrganizationStorageUsageOut, UpgradeRequest
from app.schemas.organization_override import OrganizationEntitlementsOut
from app.schemas.overview import CompanyOverviewOut
from app.services import (
    activity_service,
    entitlement_service,
    field_settings_service,
    numbering_service,
    org_service,
    overview_service,
    role_service,
    storage_service,
)

router = APIRouter(prefix="/organizations", tags=["organizations"])

_ADMIN = require_system_role(SystemRole.ADMIN)
# Limits from the sheet's validation rules: images up to 5 MB, documents up to 10 MB.
_MAX_UPLOAD_BYTES = 5 * 1024 * 1024
_MAX_DOCUMENT_BYTES = 10 * 1024 * 1024
_MAX_OTHER_DOCUMENTS = 20  # "Other Business Documents" is multi-file, but not unbounded


def _admin_org(admin: User, db: Session) -> Organization:
    org = admin.organization
    if org is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="No organization")
    # Every Company Settings request comes through here, which is where a firm
    # created before company codes existed picks one up.
    org_service.ensure_company_code(db, org)
    return org


def _store_image(db: Session, org_id: str | None, file: UploadFile, request: Request) -> str:
    """Store an uploaded image and return the URL it is served from."""
    url, _size = save_upload(
        db, org_id, file, request, allow_pdf=False, max_bytes=_MAX_UPLOAD_BYTES
    )
    return url


@router.get("/me", response_model=OrganizationOut)
def my_organization(
    admin: User = Depends(require_system_role(SystemRole.ADMIN)),
    db: Session = Depends(get_db),
) -> object:
    """Current org state (status, plan, trial, upgrade status). Works even when locked."""
    org = org_service.apply_trial_expiry(db, admin.organization)
    if org is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="No organization")
    return org


@router.get("/me/entitlements", response_model=OrganizationEntitlementsOut)
def my_organization_entitlements(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict:
    """Effective organization features, limits, and plan details. Works for any authenticated tenant user."""
    org = current_user.organization
    if org is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="User has no organization")
    org = org_service.apply_trial_expiry(db, org)
    return entitlement_service.get_effective_organization_entitlements(db, org)


@router.get("/me/storage-usage", response_model=OrganizationStorageUsageOut)
def my_organization_storage_usage(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict:
    """Effective organization storage breakdown, limits, and usage metrics."""
    org = current_user.organization
    if org is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="User has no organization")
    return storage_service.get_storage_usage(org.id, db)


@router.post("/upgrade-request", response_model=OrganizationOut)
def request_upgrade(
    payload: UpgradeRequest,
    # Plans / Billing: a real Admin only, never a role with Admin Access.
    admin: User = Depends(require_system_role(SystemRole.ADMIN, admin_access=False)),
    db: Session = Depends(get_db),
) -> object:
    """Admin submits an upgrade request. Allowed even while locked — this is how a
    locked org escapes the lock. A Super Admin then approves it."""
    org = admin.organization
    if org is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="No organization")

    plan = db.get(Plan, payload.requested_plan_id)
    if plan is None or not plan.is_active:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Selected plan does not exist or is no longer available",
        )
    return org_service.request_upgrade(db, org, plan, payload.billing_cycle, actor_id=admin.id)


# ------------------------------- Company Settings -------------------------------


@router.get("/overview", response_model=CompanyOverviewOut)
def company_overview(
    activity_limit: int = Query(
        default=10, ge=1, le=100, description="How many Recent Activity entries to return"
    ),
    admin: User = Depends(_ADMIN),
    db: Session = Depends(get_db),
) -> CompanyOverviewOut:
    """Everything the Company Settings dashboard shows, in one call.

    One block per card on the page: `company` (header + plan), `counts` (the stat
    tiles), `storage`, `profile_completion`, `authorized_person`, `documents`,
    `addresses` and `recent_activity`. All read-only and derived — edit the
    underlying values through PUT /settings and the document endpoints.
    """
    org = _admin_org(admin, db)
    return overview_service.build_overview(
        db, org, REQUIRED_COMPANY_FIELDS, activity_limit=activity_limit
    )


# What an invoice preview / print shows about the firm. Everything else in the company
# profile (CIN, incorporation, field settings, branches, map pin...) stays Admin only.
_INVOICE_PRINT_FIELDS = (
    "id", "name", "legal_name", "gst_number", "pan_number", "address", "registered_address", "city",
    "state", "country", "pin_code", "phone", "primary_mobile", "email", "website", "logo_url", "signature_url",
)


@router.get("/settings", response_model=CompanySettingsOut)
def get_company_settings(
    user: User = Depends(require_any_permission(("invoices", "view"))), db: Session = Depends(get_db)
) -> Organization | CompanySettingsOut:
    """Full company profile for the Company Settings page (Admin). Anyone else who can view
    invoices gets only what an invoice preview / print shows (name, address, GST / PAN, contact,
    logo, signature); every other field is empty for them."""
    if role_service.is_full_access(user):
        return _admin_org(user, db)
    org = user.organization
    if org is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="No organization")
    full = CompanySettingsOut.model_validate(org)
    keep = {k: getattr(full, k) for k in _INVOICE_PRINT_FIELDS}
    return CompanySettingsOut(business_type=None, financial_year=None, **keep)


def _check_receipt_banner(db: Session, org_id: str, reference: str) -> None:
    """The Receipt Banner must be an image file of this firm (any size: the receipt PDF fits it
    to 1200 x 600, 2 : 1). 422 otherwise, so a bad upload is caught at save, not on a receipt."""
    from app.core.whatsapp_pdf import fit_banner
    from app.routers.invoices import _resolve_file_reference
    if fit_banner(_resolve_file_reference(db, org_id, reference)) is None:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Receipt banner must be an image uploaded for this company (PNG, JPG or WebP)",
        )


@router.put("/settings", dependencies=[Depends(require_unlocked_org)], response_model=CompanySettingsOut)
def update_company_settings(
    payload: CompanySettingsUpdate,
    admin: User = Depends(_ADMIN),
    db: Session = Depends(get_db),
) -> Organization:
    """Partial update of the company profile (send only changed fields).

    `status` / `company_status` here is the Company Master's active-inactive toggle;
    the subscription lifecycle (trial / locked / …) is not editable from this page.
    """
    org = _admin_org(admin, db)
    changes = payload.model_dump(exclude_unset=True)
    if changes.get("receipt_banner_url"):
        _check_receipt_banner(db, org.id, changes["receipt_banner_url"])
    for field, value in changes.items():
        if isinstance(value, CompanyStatus):
            value = value.value
        elif field in ("tax_configuration", "invoice_settings") and isinstance(value, dict):
            value = json.dumps(value)  # TEXT column, so config panels ride as JSON
        elif field == "branch_addresses" and value is not None:
            value = _numbered_branches(value)
            # Keep the single legacy field pointing at the first branch.
            org.branch_address = value[0]["address"] if value else None
        setattr(org, field, value)
    activity_service.record_field_changes(db, org.id, admin, list(changes))
    db.commit()
    db.refresh(org)
    return org


# The Company Master sheet's mandatory fields, in sheet order. Used by
# /settings/completeness — see CompanyCompleteness for why these are reported
# rather than enforced on every partial update.
REQUIRED_COMPANY_FIELDS = [
    "name", "legal_name", "business_type", "industry",
    "primary_mobile", "email",
    "registered_address", "city", "state", "country", "pin_code",
    "logo_url", "signature_url", "payment_qr_url",
    "currency", "timezone", "language", "tax_configuration", "invoice_settings",
    "auth_person_name", "auth_person_designation", "auth_person_mobile", "auth_person_email",
    "company_status",
]


@router.get("/settings/options", response_model=CompanyOptions)
def company_options(
    admin: User = Depends(_ADMIN), db: Session = Depends(get_db)
) -> CompanyOptions:
    """Every dropdown list the app needs: Company Master fields, plus the allowed
    values the field sheet spells out for customers, sales, purchases and expenses,
    plus this firm's auto-number prefixes."""
    return CompanyOptions(
        business_types=BUSINESS_TYPES,
        industries=INDUSTRIES,
        currencies=CURRENCIES,
        time_zones=TIME_ZONES,
        languages=LANGUAGES,
        countries=COUNTRIES,
        states=INDIAN_STATES,
        bank_names=BANK_NAMES,
        company_statuses=[s.value for s in CompanyStatus],
        number_series={
            series: numbering_service.prefix_for(db, admin.organization_id, series)
            for series in ("CS", "IN", "SO", "DO", "PO", "EMP", "L", "QT", "SUP", "PRD", "CMP")
        },
        customer_statuses=R.CUSTOMER_STATUSES,
        customer_types=R.CUSTOMER_TYPES,
        customer_categories=R.CUSTOMER_CATEGORIES,
        product_types=R.PRODUCT_TYPES,
        sales_types=R.SALES_TYPES,
        sales_statuses=R.SALES_STATUSES,
        order_statuses=R.ORDER_STATUSES_SHEET,
        invoice_statuses=R.INVOICE_STATUSES,
        invoice_payment_statuses=R.INVOICE_PAYMENT_STATUSES,
        purchase_types=R.PURCHASE_TYPES,
        purchase_statuses=R.PURCHASE_STATUSES,
        receiving_statuses=R.RECEIVING_STATUSES,
        purchase_payment_statuses=R.PURCHASE_PAYMENT_STATUSES,
        expense_types=R.EXPENSE_TYPES,
        expense_statuses=R.EXPENSE_STATUSES_SHEET,
        expense_payment_statuses=R.EXPENSE_PAYMENT_STATUSES,
        approval_statuses=R.APPROVAL_STATUSES,
        return_types=R.RETURN_TYPES,
        return_statuses=R.RETURN_STATUSES,
        payment_methods=R.PAYMENT_METHODS,
        payment_method_groups=R.PAYMENT_METHOD_GROUPS,
        units_of_measure=R.UNITS_OF_MEASURE,
    )


@router.get("/settings/completeness", response_model=CompanyCompleteness)
def company_completeness(
    admin: User = Depends(_ADMIN), db: Session = Depends(get_db)
) -> CompanyCompleteness:
    """Which mandatory Company Master fields are still blank, so the UI can show
    a "profile 18/24 complete" indicator and flag what is left."""
    org = _admin_org(admin, db)
    missing = [f for f in REQUIRED_COMPANY_FIELDS if not getattr(org, f, None)]
    return CompanyCompleteness(
        complete=not missing,
        filled=len(REQUIRED_COMPANY_FIELDS) - len(missing),
        total=len(REQUIRED_COMPANY_FIELDS),
        missing=missing,
        required=REQUIRED_COMPANY_FIELDS,
    )


def _numbered_branches(branches: list[dict]) -> list[dict]:
    """Give every branch a stable id so the front-end can edit or delete one."""
    return [{**b, "id": b.get("id") or str(uuid.uuid4())} for b in branches]


@router.post("/settings/logo", dependencies=[Depends(require_unlocked_org)], response_model=UploadResponse)
def upload_logo(
    request: Request,
    file: UploadFile = File(...),
    admin: User = Depends(_ADMIN),
    db: Session = Depends(get_db),
) -> UploadResponse:
    org = _admin_org(admin, db)
    old_logo = org.logo_url
    new_logo = org.logo_url = _store_image(db, org.id, file, request)
    activity_service.record(db, org.id, admin, "branding", "Company logo updated")
    db.commit()
    # Only after the commit, and only if it is this firm's file and nothing else uses it.
    if old_logo and old_logo != new_logo:
        delete_replaced_file(db, old_logo, org.id)
    return UploadResponse(url=normalize_file_url(new_logo))


@router.post("/settings/signature", dependencies=[Depends(require_unlocked_org)], response_model=UploadResponse)
def upload_signature(
    request: Request,
    file: UploadFile = File(...),
    admin: User = Depends(_ADMIN),
    db: Session = Depends(get_db),
) -> UploadResponse:
    org = _admin_org(admin, db)
    old_sig = org.signature_url
    new_sig = org.signature_url = _store_image(db, org.id, file, request)
    activity_service.record(db, org.id, admin, "branding", "Authorized signature updated")
    db.commit()
    # Only after the commit, and only if it is this firm's file and nothing else uses it.
    if old_sig and old_sig != new_sig:
        delete_replaced_file(db, old_sig, org.id)
    return UploadResponse(url=normalize_file_url(new_sig))


def _is_document(content_type: str) -> bool:
    """PDF / PNG / JPG / DOCX — the formats the Company Master accepts for documents."""
    return (
        content_type.startswith("image/")
        or content_type == "application/pdf"
        or content_type.startswith("application/vnd")
        or content_type.endswith("document")
        or content_type == "application/octet-stream"
    )


def _store_document(
    db: Session, org_id: str | None, file: UploadFile, request: Request
) -> tuple[str, int]:
    """Validate + store one document upload, returning its URL and byte size."""
    content_type = file.content_type or ""
    if not _is_document(content_type):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Unsupported file format for '{file.filename}' (allowed: PDF, PNG, JPG, DOCX)",
        )
    return save_upload(
        db, org_id, file, request, allow_any=True, max_bytes=_MAX_DOCUMENT_BYTES
    )


@router.post("/settings/upload-file", dependencies=[Depends(require_unlocked_org)], response_model=UploadResponse)
def upload_settings_file(
    request: Request,
    file: UploadFile = File(...),
    admin: User = Depends(_ADMIN),
    db: Session = Depends(get_db),
) -> UploadResponse:
    """Generic file uploader for company settings assets (images, PDFs, documents up to 5 MB)."""
    org = _admin_org(admin, db)
    url, _ = _store_document(db, org.id, file, request)
    db.commit()
    return UploadResponse(url=normalize_file_url(url))




# --------------------------- Other Business Documents ---------------------------
# The one Company Master slot that holds many files (the rest are single-document
# fields like doc_gst_url). Stored as a JSON list on the org.


def _other_documents(org: Organization) -> list[dict]:
    return list(org.doc_other_files or [])


def _save_documents(db: Session, org: Organization, documents: list[dict]) -> list[dict]:
    """Persist the document list. Reassigned wholesale — SQLAlchemy does not track
    in-place mutation of a JSON column. `doc_other_url` mirrors the first file so
    clients still reading the single-file field keep working."""
    org.doc_other_files = documents
    org.doc_other_url = documents[0]["url"] if documents else None
    db.commit()
    db.refresh(org)
    return _other_documents(org)


@router.get("/settings/documents/other", response_model=list[OtherDocument])
def list_other_documents(admin: User = Depends(_ADMIN), db: Session = Depends(get_db)) -> list[dict]:
    """Every "Other Business Document" on file for this company."""
    return _other_documents(_admin_org(admin, db))


@router.post(
    "/settings/documents/other",
    dependencies=[Depends(require_unlocked_org)],
    response_model=list[OtherDocument],
    status_code=status.HTTP_201_CREATED,
)
def upload_other_documents(
    request: Request,
    files: list[UploadFile] = File(..., description="One or more PDF / PNG / JPG / DOCX files"),
    admin: User = Depends(_ADMIN),
    db: Session = Depends(get_db),
) -> list[dict]:
    """Upload one or more "Other Business Documents" — they're appended to whatever
    is already on file, so uploading again does not replace the earlier ones.
    Returns the full list."""
    org = _admin_org(admin, db)
    documents = _other_documents(org)
    if len(documents) + len(files) > _MAX_OTHER_DOCUMENTS:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"At most {_MAX_OTHER_DOCUMENTS} other documents "
                   f"({len(documents)} already uploaded). Delete some first.",
        )

    # Validate and read every file before writing, so a bad one in the batch
    # doesn't leave the company profile half-updated.
    for file in files:
        url, size = _store_document(db, org.id, file, request)
        documents.append(
            {
                "id": str(uuid.uuid4()),
                "name": file.filename or "document",
                "url": url,
                "content_type": file.content_type,
                "size": size,
                "uploaded_at": datetime.now(timezone.utc).isoformat(),
            }
        )
    activity_service.record(
        db, org.id, admin, "document", "Document uploaded",
        f"{len(files)} other business document(s) uploaded",
    )
    return _save_documents(db, org, documents)


@router.delete("/settings/documents/other/{document_id}", dependencies=[Depends(require_unlocked_org)], response_model=list[OtherDocument])
def delete_other_document(
    document_id: str,
    admin: User = Depends(_ADMIN),
    db: Session = Depends(get_db),
) -> list[dict]:
    """Remove one uploaded document. Returns the remaining list."""
    org = _admin_org(admin, db)
    documents = _other_documents(org)
    doc_to_delete = next((d for d in documents if d.get("id") == document_id), None)
    if not doc_to_delete:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Document not found")
    remaining = [d for d in documents if d.get("id") != document_id]
    activity_service.record(db, org.id, admin, "document", "Document removed")
    result = _save_documents(db, org, remaining)  # commits, the activity entry included
    delete_replaced_file(db, doc_to_delete.get("url"), org.id)
    return result


@router.delete("/settings/documents/other", dependencies=[Depends(require_unlocked_org)], status_code=status.HTTP_204_NO_CONTENT)
def clear_other_documents(admin: User = Depends(_ADMIN), db: Session = Depends(get_db)) -> None:
    """Remove every "Other Business Document" for this company."""
    org = _admin_org(admin, db)
    docs_to_delete = list(_other_documents(org))
    _save_documents(db, org, [])  # commits first
    for doc in docs_to_delete:
        delete_replaced_file(db, doc.get("url"), org.id)


# ------------------------- Single business documents -------------------------
# GST certificate, PAN, incorporation certificate, trade licence, MSME, FSSAI —
# one file each. These are plain URL columns, so they can still be set through
# PUT /settings; the endpoints below just make "pick a file, it's saved" one call
# instead of upload-file followed by a settings update.
#
# Registered *after* the /documents/other routes on purpose: "other" is not a
# BusinessDocumentSlot, and a path parameter declared first would shadow it.


@router.post("/settings/documents/{slot}", dependencies=[Depends(require_unlocked_org)], response_model=CompanySettingsOut)
def upload_business_document(
    request: Request,
    slot: BusinessDocumentSlot,
    file: UploadFile = File(..., description="PDF / PNG / JPG / DOCX, max 5 MB"),
    admin: User = Depends(_ADMIN),
    db: Session = Depends(get_db),
) -> Organization:
    """Upload one of the single-file business documents. Replaces whatever was in
    that slot. The many-file slot is /settings/documents/other."""
    org = _admin_org(admin, db)
    old_url = getattr(org, slot.column, None)
    url, _ = _store_document(db, org.id, file, request)
    setattr(org, slot.column, url)
    activity_service.record(
        db, org.id, admin, "document", "Document uploaded",
        f"{slot.value.replace('_', ' ').title()} uploaded",
    )
    db.commit()
    if old_url and old_url != url:
        delete_replaced_file(db, old_url, org.id)
    db.refresh(org)
    return org


@router.delete("/settings/documents/{slot}", dependencies=[Depends(require_unlocked_org)], response_model=CompanySettingsOut)
def clear_business_document(
    slot: BusinessDocumentSlot,
    admin: User = Depends(_ADMIN),
    db: Session = Depends(get_db),
) -> Organization:
    """Remove one of the single-file business documents."""
    org = _admin_org(admin, db)
    old_url = getattr(org, slot.column, None)
    setattr(org, slot.column, None)
    activity_service.record(
        db, org.id, admin, "document", "Document removed",
        f"{slot.value.replace('_', ' ').title()} removed",
    )
    db.commit()
    if old_url:
        delete_replaced_file(db, old_url, org.id)
    db.refresh(org)
    return org


# ------------------------------- Field Settings -------------------------------

# The canonical catalog of configurable form fields; see app/services/field_settings_service.py.
AVAILABLE_FIELDS = field_settings_service.available_fields()


@router.get("/settings/fields", response_model=FieldSettingsOut)
def get_field_settings(
    user: User = Depends(get_current_user),
) -> dict:
    """The field catalog of every module, and which fields this firm's forms show.

    Readable by every signed-in member of the firm (forms need it); only an admin can
    change it. The firm is always the caller's own.

    `field_settings` is the effective visibility of every catalog field: locked fields
    (mandatory, conditional, non-configurable) are always true; an optional field is true
    unless the firm saved `false` for it, or the field it depends on is hidden. Visibility
    only shapes the forms -- every module API validates as before.
    """
    org = user.organization
    if org is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="No organization")
    return {
        "field_settings": field_settings_service.effective_settings(org.field_settings),
        "available_fields": AVAILABLE_FIELDS,
    }


@router.put("/settings/fields", dependencies=[Depends(require_unlocked_org)], response_model=FieldSettingsOut)
def update_field_settings(
    payload: FieldSettingsUpdate,
    # Object Fields screen: Admin, or a role with Object Fields > Edit (client points 1229).
    admin: User = Depends(require_permission("object_fields", "edit")),
    db: Session = Depends(get_db),
) -> dict:
    """Show or hide optional fields -- send only the ones being changed.

    Everything not sent keeps its saved value. Unknown modules or fields, non-boolean
    values, hiding a locked field, and showing a field whose parent stays hidden (e.g. a
    product's Subcategory without its Category) are rejected with 422, and nothing is
    saved. Hiding a parent alone is fine: its dependent fields are hidden with it. Older
    names (`sales`, `expenses`, and the previous catalogs' field keys) are still accepted.
    """
    org = _admin_org(admin, db)
    updates, errors = field_settings_service.parse_update(payload.field_settings)
    if not errors:
        errors = field_settings_service.dependency_errors(org.field_settings, updates)
    if errors:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=errors)
    org.field_settings = field_settings_service.merged(org.field_settings, updates)
    db.commit()
    db.refresh(org)
    return {
        "field_settings": field_settings_service.effective_settings(org.field_settings),
        "available_fields": AVAILABLE_FIELDS,
    }
