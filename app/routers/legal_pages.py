"""Help & Legal pages: public read, Super Admin edit (legal_pages CMS).

Public (no login): the web app's Help & FAQ, Privacy Policy, Terms of Service, Subscription /
Cancellation / Refund Policy, Acceptable Use Policy and Contact & Support pages read their text
here. 404 legal_page_not_configured means "not set up yet": the frontend shows its built-in text.

Super Admin only: create / replace a page (every save is a new version), list versions, restore
an old version (saved as a new version). Firm admins, staff, platform Sales Managers and anonymous
callers can never write.
"""
from fastapi import APIRouter, Depends, HTTPException, Query, Response
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.core.deps import require_system_role
from app.models import SystemRole, User
from app.schemas.legal_page import (
    LegalPageAdminOut,
    LegalPagePublicOut,
    LegalPageSave,
    LegalPageSummaryOut,
    LegalPageVersionOut,
)
from app.services import legal_page_service as svc
from app.services.legal_page_service import LegalPageError

# Short, so a Super Admin's edit shows on the public pages within a minute.
PUBLIC_CACHE_CONTROL = "public, max-age=60"

_super_admin_guard = require_system_role(SystemRole.SUPER_ADMIN)

public_router = APIRouter(prefix="/public/legal-pages", tags=["legal-pages"])
admin_router = APIRouter(
    prefix="/superadmin/legal-pages",
    tags=["legal-pages", "superadmin"],
    dependencies=[Depends(_super_admin_guard)],
)


def _http(err: LegalPageError) -> HTTPException:
    return HTTPException(status_code=err.status_code,
                         detail={"code": err.code, "message": err.message, **err.extra})


# --- public ------------------------------------------------------------------------------------

@public_router.get("", response_model=list[LegalPageSummaryOut])
def list_public_pages(response: Response, db: Session = Depends(get_db)):
    """The pages that have been set up (slug, title, version, updated_at). A page missing
    from the list is not configured yet."""
    response.headers["Cache-Control"] = PUBLIC_CACHE_CONTROL
    return svc.list_pages(db)


@public_router.get("/{slug}", response_model=LegalPagePublicOut)
def get_public_page(slug: str, response: Response, db: Session = Depends(get_db)):
    try:
        page = svc.require_page(db, slug)
    except LegalPageError as err:
        raise _http(err)
    response.headers["Cache-Control"] = PUBLIC_CACHE_CONTROL
    return page


# --- Super Admin -------------------------------------------------------------------------------

@admin_router.get("/{slug}", response_model=LegalPageAdminOut)
def get_admin_page(slug: str, db: Session = Depends(get_db)):
    try:
        return svc.require_page(db, slug)
    except LegalPageError as err:
        raise _http(err)


@admin_router.put("/{slug}", response_model=LegalPageAdminOut)
def save_admin_page(
    slug: str,
    payload: LegalPageSave,
    db: Session = Depends(get_db),
    current: User = Depends(_super_admin_guard),
):
    """Create or replace the page. Every save writes a new version (1, 2, 3, ...).
    Send expected_version (the version you loaded; 0 for a new page) to get 409 instead of
    overwriting someone else's save."""
    try:
        page, _ = svc.save_page(db, slug, payload.title, payload.content, current,
                                expected_version=payload.expected_version, note=payload.note)
    except LegalPageError as err:
        raise _http(err)
    return page


@admin_router.get("/{slug}/versions", response_model=list[LegalPageVersionOut])
def list_admin_versions(
    slug: str,
    limit: int = Query(50, ge=1, le=200),
    db: Session = Depends(get_db),
):
    """Saved versions, newest first."""
    try:
        return svc.list_versions(db, slug, limit=limit)
    except LegalPageError as err:
        raise _http(err)


@admin_router.post("/{slug}/restore/{version}", response_model=LegalPageAdminOut)
def restore_admin_version(
    slug: str,
    version: int,
    db: Session = Depends(get_db),
    current: User = Depends(_super_admin_guard),
):
    """Make an old version current again. It is saved as a NEW version; history is never rewritten."""
    try:
        return svc.restore_version(db, slug, version, current)
    except LegalPageError as err:
        raise _http(err)
