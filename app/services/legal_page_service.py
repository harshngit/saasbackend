"""Super Admin editable Help & Legal pages (legal_pages CMS).

Used by app.routers.legal_pages and by scripts/seed_legal_pages.py, so the API and the seed
script apply exactly the same validation and versioning.

The backend never writes or invents legal wording: a page exists only once a Super Admin (or
the seed script, with text supplied by the frontend developer) saves it. Until then the public
endpoint answers 404 legal_page_not_configured and the frontend shows its built-in text.

Content is plain text only: {"sections": [{"heading": str, "points": [str, ...]}]}.
For Help & FAQ the heading is the question and the points are the answer lines.
"""
import re
import unicodedata
from datetime import datetime, timezone
from typing import Any

from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.models import LegalPage, LegalPageVersion, User

LEGAL_PAGE_SLUGS: tuple[str, ...] = (
    "help-faq",
    "privacy-policy",
    "terms-of-service",
    "subscription-refund-policy",
    "acceptable-use-policy",
    "contact-support",
)

MAX_TITLE = 200
MAX_SECTIONS = 50
MAX_POINTS_PER_SECTION = 100
MAX_POINT_CHARS = 2000
MAX_HEADING_CHARS = 300
MAX_NOTE_CHARS = 500

# A tag needs a letter, "/", "!" or "?" straight after "<", as in HTML itself, so plain text such
# as "a < b and c > d" or "<= 5 users" is still accepted while <b>, </p>, <br/>, <!-- and <?xml
# are refused.
_HTML_TAG = re.compile(r"</?[A-Za-z][^<>]*>|<!|<\?|</")


class LegalPageError(Exception):
    """A request the service refuses. The router turns it into an HTTP error with this status
    and detail {"code": code, "message": message, **extra}."""

    def __init__(self, status_code: int, code: str, message: str, **extra: Any):
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message
        self.extra = extra


def _invalid(message: str) -> LegalPageError:
    return LegalPageError(422, "legal_content_invalid", message)


def check_slug(slug: str) -> str:
    if slug not in LEGAL_PAGE_SLUGS:
        raise LegalPageError(
            404, "legal_page_unknown",
            f"Unknown page '{slug[:64]}'. Allowed: {', '.join(LEGAL_PAGE_SLUGS)}.",
        )
    return slug


def _clean_text(value: Any, where: str, max_chars: int, *, allow_empty: bool = False) -> str:
    if not isinstance(value, str):
        raise _invalid(f"{where} must be text.")
    text = value.strip()
    if not text and not allow_empty:
        raise _invalid(f"{where} is empty.")
    if len(text) > max_chars:
        raise _invalid(f"{where} is {len(text)} characters long; the limit is {max_chars}.")
    if any(unicodedata.category(ch) == "Cc" for ch in text):
        raise _invalid(f"{where} contains a control character (such as a line break or tab). "
                       "Put each line in its own point.")
    if _HTML_TAG.search(text):
        raise _invalid(f"{where} contains HTML. Only plain text is allowed.")
    return text


def clean_title(title: Any) -> str:
    return _clean_text(title, "Title", MAX_TITLE)


def clean_note(note: Any) -> str | None:
    if note is None:
        return None
    text = _clean_text(note, "Note", MAX_NOTE_CHARS, allow_empty=True)
    return text or None


def clean_content(content: Any) -> dict:
    """Validate and trim page content; returns the normalized copy that gets stored."""
    if not isinstance(content, dict) or set(content) != {"sections"}:
        raise _invalid('Content must be an object with exactly one key, "sections".')
    sections = content["sections"]
    if not isinstance(sections, list) or not sections:
        raise _invalid("Content needs at least one section.")
    if len(sections) > MAX_SECTIONS:
        raise _invalid(f"Content has {len(sections)} sections; the limit is {MAX_SECTIONS}.")
    cleaned = []
    for s_no, section in enumerate(sections, start=1):
        if not isinstance(section, dict) or not set(section) <= {"heading", "points"} or "points" not in section:
            raise _invalid(f'Section {s_no} must be an object with "heading" (optional) and "points".')
        heading = _clean_text(section.get("heading", ""), f"Heading of section {s_no}",
                              MAX_HEADING_CHARS, allow_empty=True)
        points = section["points"]
        if not isinstance(points, list) or not points:
            raise _invalid(f"Section {s_no} needs at least one point.")
        if len(points) > MAX_POINTS_PER_SECTION:
            raise _invalid(f"Section {s_no} has {len(points)} points; the limit is {MAX_POINTS_PER_SECTION}.")
        cleaned.append({
            "heading": heading,
            "points": [_clean_text(p, f"Point {p_no} of section {s_no}", MAX_POINT_CHARS)
                       for p_no, p in enumerate(points, start=1)],
        })
    return {"sections": cleaned}


def get_page(db: Session, slug: str) -> LegalPage | None:
    return db.query(LegalPage).filter(LegalPage.slug == check_slug(slug)).first()


def require_page(db: Session, slug: str) -> LegalPage:
    page = get_page(db, slug)
    if page is None:
        raise LegalPageError(
            404, "legal_page_not_configured",
            "This page has not been set up yet; the app shows its built-in text.",
        )
    return page


def list_pages(db: Session) -> list[LegalPage]:
    order = {slug: i for i, slug in enumerate(LEGAL_PAGE_SLUGS)}
    pages = db.query(LegalPage).filter(LegalPage.slug.in_(LEGAL_PAGE_SLUGS)).all()
    return sorted(pages, key=lambda p: order[p.slug])


def list_versions(db: Session, slug: str, limit: int = 50) -> list[LegalPageVersion]:
    page = require_page(db, slug)
    return (db.query(LegalPageVersion)
            .filter(LegalPageVersion.page_id == page.id)
            .order_by(LegalPageVersion.version.desc())
            .limit(limit)
            .all())


def _write(db: Session, page: LegalPage | None, slug: str, title: str, content: dict,
           actor: User | None, note: str | None) -> LegalPage:
    now = datetime.now(timezone.utc)
    actor_id = actor.id if actor is not None else None
    if page is None:
        page = LegalPage(slug=slug, title=title, content=content, version=1,
                         updated_by=actor_id, updated_at=now, created_at=now)
        db.add(page)
        db.flush()
    else:
        page.title = title
        page.content = content
        page.version = page.version + 1
        page.updated_by = actor_id
        page.updated_at = now
    db.add(LegalPageVersion(page_id=page.id, version=page.version, title=title, content=content,
                            edited_by=actor_id, edited_at=now, note=note))
    try:
        db.commit()
    except IntegrityError:
        # Another save of the same page committed first (same slug or same version number).
        db.rollback()
        current = get_page(db, slug)
        raise LegalPageError(
            409, "legal_page_version_conflict",
            "Someone else saved this page at the same time. Reload it and apply your changes again.",
            current_version=current.version if current else None,
        )
    db.refresh(page)
    return page


def save_page(db: Session, slug: str, title: Any, content: Any, actor: User | None,
              expected_version: int | None = None, note: Any = None,
              only_if_changed: bool = False) -> tuple[LegalPage, bool]:
    """Create or replace a page; every save is a new version. Returns (page, changed).

    expected_version: optimistic locking. 0 means "the page must not exist yet"; any other
    number must equal the current version, otherwise 409 legal_page_version_conflict.
    only_if_changed: used by the seed script; when title and content equal the current ones,
    nothing is written and changed is False.
    """
    check_slug(slug)
    title = clean_title(title)
    content = clean_content(content)
    note = clean_note(note)
    page = get_page(db, slug)
    current_version = page.version if page is not None else 0
    if expected_version is not None and expected_version != current_version:
        raise LegalPageError(
            409, "legal_page_version_conflict",
            f"The page is at version {current_version}, not {expected_version}. "
            "Reload it and apply your changes again.",
            current_version=current_version,
        )
    if only_if_changed and page is not None and page.title == title and page.content == content:
        return page, False
    return _write(db, page, slug, title, content, actor, note), True


def restore_version(db: Session, slug: str, version: int, actor: User | None) -> LegalPage:
    """Make an old version current again by saving its title and content as a NEW version."""
    page = require_page(db, slug)
    old = (db.query(LegalPageVersion)
           .filter(LegalPageVersion.page_id == page.id, LegalPageVersion.version == version)
           .first())
    if old is None:
        raise LegalPageError(404, "legal_page_version_not_found",
                             f"Version {version} of this page does not exist.")
    return _write(db, page, slug, old.title, old.content, actor, f"Restored from version {version}")
