"""Super Admin editable Help & Legal pages (legal_pages CMS).

Fresh SQLite DB. Public read without login; only the Super Admin writes; every save is a version;
optimistic locking (409); restore; plain-text validation and limits; the seed script is
idempotent; Alembic has one head.
"""
import importlib.util
import json
import os
import sys
import uuid
from pathlib import Path

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from app.core.database import Base, SessionLocal, auto_add_missing_columns, engine  # noqa: E402
from app.core.security import create_access_token, hash_password  # noqa: E402
from app.main import app  # noqa: E402
from app.models import LegalPage, LegalPageVersion, Organization, OrganizationStatus, User, UserRole  # noqa: E402
from app.seed import seed_plans  # noqa: E402
from app.services import legal_page_service as svc  # noqa: E402
from app.services import org_service  # noqa: E402

Base.metadata.create_all(bind=engine)
auto_add_missing_columns()
with SessionLocal() as _db:
    seed_plans(_db)

client = TestClient(app)
REPO = Path(__file__).resolve().parents[1]


def _user(role: UserRole, system_role: str, org_id: str | None) -> dict:
    with SessionLocal() as db:
        user = User(organization_id=org_id, name=f"{system_role} {uuid.uuid4().hex[:4]}",
                    email=f"lp_{uuid.uuid4().hex[:10]}@example.com",
                    password_hash=hash_password("Password@123"), role=role, system_role=system_role,
                    is_active=True, status="active")
        db.add(user)
        db.commit()
        return {"id": user.id,
                "h": {"Authorization": f"Bearer {create_access_token(user.id, role.value, org_id)}"}}


def _firm_id() -> str:
    with SessionLocal() as db:
        org = Organization(name=f"LP Firm {uuid.uuid4().hex[:6]}", email=f"o_{uuid.uuid4().hex[:8]}@example.com")
        org_service.start_trial(db, org)
        org.status = OrganizationStatus.ACTIVE
        db.add(org)
        db.commit()
        return org.id


SUPER = _user(UserRole.SUPER_ADMIN, "super_admin", None)
_ORG = _firm_id()
FIRM_ADMIN = _user(UserRole.ADMIN, "admin", _ORG)
STAFF = _user(UserRole.SALES_OFFICER, "staff", _ORG)
SALES_MANAGER = _user(UserRole.SALES_OFFICER, "sales_manager", None)


def _reset(slug: str) -> None:
    with SessionLocal() as db:
        page = db.query(LegalPage).filter(LegalPage.slug == slug).first()
        if page is not None:
            db.query(LegalPageVersion).filter(LegalPageVersion.page_id == page.id).delete()
            db.delete(page)
            db.commit()


def _content(*points: str, heading: str = "Section") -> dict:
    return {"sections": [{"heading": heading, "points": list(points) or ["A point."]}]}


def _put(slug: str, body: dict, h=None):
    return client.put(f"/superadmin/legal-pages/{slug}", headers=SUPER["h"] if h is None else h, json=body)


@pytest.fixture()
def page_slug():
    _reset("terms-of-service")
    yield "terms-of-service"
    _reset("terms-of-service")


# --- public ------------------------------------------------------------------------------------

def test_public_list_and_get_need_no_login(page_slug):
    assert _put(page_slug, {"title": "  Terms  ", "content": _content("  First.  ", "Second.")}).status_code == 200
    listed = client.get("/public/legal-pages")
    assert listed.status_code == 200, listed.text
    assert listed.headers["cache-control"] == "public, max-age=60"
    entry = next(p for p in listed.json() if p["slug"] == page_slug)
    assert set(entry) == {"slug", "title", "version", "updated_at"}
    got = client.get(f"/public/legal-pages/{page_slug}")
    assert got.status_code == 200, got.text
    assert got.headers["cache-control"] == "public, max-age=60"
    body = got.json()
    assert body["title"] == "Terms" and body["version"] == 1 and "updated_by" not in body
    assert body["content"] == {"sections": [{"heading": "Section", "points": ["First.", "Second."]}]}


def test_unknown_slug_is_404():
    for path in ("/public/legal-pages/cookie-policy", "/public/legal-pages/..%2F"):
        r = client.get(path)
        assert r.status_code == 404
    r = client.get("/public/legal-pages/cookie-policy")
    assert r.json()["detail"]["code"] == "legal_page_unknown"


def test_page_without_row_is_not_configured():
    _reset("acceptable-use-policy")
    r = client.get("/public/legal-pages/acceptable-use-policy")
    assert r.status_code == 404
    assert r.json()["detail"]["code"] == "legal_page_not_configured"
    assert all(p["slug"] != "acceptable-use-policy" for p in client.get("/public/legal-pages").json())
    admin = client.get("/superadmin/legal-pages/acceptable-use-policy", headers=SUPER["h"])
    assert admin.status_code == 404 and admin.json()["detail"]["code"] == "legal_page_not_configured"


# --- who may write -----------------------------------------------------------------------------

@pytest.mark.parametrize("who", ["firm_admin", "staff", "sales_manager"])
def test_non_super_admins_get_403(page_slug, who):
    h = {"firm_admin": FIRM_ADMIN, "staff": STAFF, "sales_manager": SALES_MANAGER}[who]["h"]
    body = {"title": "Terms", "content": _content()}
    assert _put(page_slug, body, h=h).status_code == 403
    assert client.get(f"/superadmin/legal-pages/{page_slug}", headers=h).status_code == 403
    assert client.get(f"/superadmin/legal-pages/{page_slug}/versions", headers=h).status_code == 403
    assert client.post(f"/superadmin/legal-pages/{page_slug}/restore/1", headers=h).status_code == 403
    assert client.get(f"/public/legal-pages/{page_slug}").status_code == 404  # nothing was written


def test_anonymous_cannot_write(page_slug):
    r = client.put(f"/superadmin/legal-pages/{page_slug}", json={"title": "Terms", "content": _content()})
    assert r.status_code in (401, 403)
    assert client.post(f"/superadmin/legal-pages/{page_slug}/restore/1").status_code in (401, 403)
    assert client.get(f"/public/legal-pages/{page_slug}").status_code == 404


# --- versions, locking, restore ----------------------------------------------------------------

def test_put_creates_versions_and_lists_them(page_slug):
    first = _put(page_slug, {"title": "Terms v1", "content": _content("One."), "note": "first"})
    assert first.status_code == 200, first.text
    assert first.json()["version"] == 1 and first.json()["updated_by"] == SUPER["id"]
    second = _put(page_slug, {"title": "Terms v2", "content": _content("Two.")})
    assert second.status_code == 200 and second.json()["version"] == 2
    versions = client.get(f"/superadmin/legal-pages/{page_slug}/versions", headers=SUPER["h"])
    assert versions.status_code == 200
    rows = versions.json()
    assert [v["version"] for v in rows] == [2, 1]
    assert rows[1]["title"] == "Terms v1" and rows[1]["note"] == "first" and rows[1]["edited_by"] == SUPER["id"]
    assert rows[0]["content"]["sections"][0]["points"] == ["Two."]


def test_expected_version_mismatch_is_409(page_slug):
    assert _put(page_slug, {"title": "T", "content": _content(), "expected_version": 0}).status_code == 200
    stale = _put(page_slug, {"title": "T", "content": _content("x"), "expected_version": 0})
    assert stale.status_code == 409
    assert stale.json()["detail"]["code"] == "legal_page_version_conflict"
    assert stale.json()["detail"]["current_version"] == 1
    assert _put(page_slug, {"title": "T", "content": _content("y"), "expected_version": 5}).status_code == 409
    ok = _put(page_slug, {"title": "T", "content": _content("z"), "expected_version": 1})
    assert ok.status_code == 200 and ok.json()["version"] == 2


def test_concurrent_save_of_same_version_is_409_not_500(page_slug):
    assert _put(page_slug, {"title": "T", "content": _content()}).status_code == 200
    with SessionLocal() as db:  # another save took version 2 between our read and our write
        page = db.query(LegalPage).filter(LegalPage.slug == page_slug).first()
        db.add(LegalPageVersion(page_id=page.id, version=2, title="T", content=_content("other")))
        db.commit()
    r = _put(page_slug, {"title": "T", "content": _content("mine")})
    assert r.status_code == 409 and r.json()["detail"]["code"] == "legal_page_version_conflict"


def test_restore_creates_new_version_with_old_content(page_slug):
    _put(page_slug, {"title": "Old title", "content": _content("Old point.")})
    _put(page_slug, {"title": "New title", "content": _content("New point.")})
    r = client.post(f"/superadmin/legal-pages/{page_slug}/restore/1", headers=SUPER["h"])
    assert r.status_code == 200, r.text
    assert r.json()["version"] == 3 and r.json()["title"] == "Old title"
    assert r.json()["content"]["sections"][0]["points"] == ["Old point."]
    rows = client.get(f"/superadmin/legal-pages/{page_slug}/versions", headers=SUPER["h"]).json()
    assert [v["version"] for v in rows] == [3, 2, 1] and rows[0]["note"] == "Restored from version 1"
    missing = client.post(f"/superadmin/legal-pages/{page_slug}/restore/99", headers=SUPER["h"])
    assert missing.status_code == 404 and missing.json()["detail"]["code"] == "legal_page_version_not_found"
    assert client.get(f"/public/legal-pages/{page_slug}").json()["title"] == "Old title"


# --- validation --------------------------------------------------------------------------------

@pytest.mark.parametrize("bad_point", [
    "Click <b>here</b>", "<script>alert(1)</script>", "line<br/>break", "<!-- note -->", "a</p>",
    "<a href='x'>link</a>", "<img src=x onerror=alert(1)>",
])
def test_html_in_a_point_is_rejected(page_slug, bad_point):
    r = _put(page_slug, {"title": "T", "content": _content("Fine.", bad_point)})
    assert r.status_code == 422
    assert r.json()["detail"]["code"] == "legal_content_invalid"
    assert "HTML" in r.json()["detail"]["message"]


def test_html_in_title_or_heading_is_rejected(page_slug):
    assert _put(page_slug, {"title": "<b>T</b>", "content": _content()}).status_code == 422
    assert _put(page_slug, {"title": "T", "content": _content(heading="<h1>Q</h1>")}).status_code == 422


def test_plain_text_with_angle_brackets_is_allowed(page_slug):
    r = _put(page_slug, {"title": "T", "content": _content("Plans for < 5 users and > 2 branches.", "Use <= 3 tries.")})
    assert r.status_code == 200, r.text


@pytest.mark.parametrize("body,needle", [
    ({"title": "x" * 201, "content": _content()}, "Title"),
    ({"title": "   ", "content": _content()}, "Title"),
    ({"title": "T", "content": {"sections": [{"heading": "h", "points": ["p"]}] * 51}}, "51 sections"),
    ({"title": "T", "content": {"sections": [{"heading": "h", "points": ["p"] * 101}]}}, "101 points"),
    ({"title": "T", "content": _content("x" * 2001)}, "2001 characters"),
    ({"title": "T", "content": _content(heading="h" * 301)}, "Heading"),
    ({"title": "T", "content": {"sections": []}}, "at least one section"),
    ({"title": "T", "content": {"sections": [{"heading": "h", "points": []}]}}, "at least one point"),
    ({"title": "T", "content": _content("ok", "   ")}, "empty"),
    ({"title": "T", "content": _content("bad\x00char")}, "control character"),
    ({"title": "T", "content": _content("two\nlines")}, "control character"),
    ({"title": "T", "content": {"sections": [{"heading": "h", "points": ["p"], "html": "x"}]}}, "Section 1"),
    ({"title": "T", "content": {"sections": [], "extra": 1}}, "sections"),
    ({"title": "T", "content": {"sections": [{"heading": "h", "points": [5]}]}}, "text"),
    ({"title": "T", "content": "just a string"}, "sections"),
])
def test_limits_and_shape_are_enforced(page_slug, body, needle):
    r = _put(page_slug, body)
    assert r.status_code == 422, r.text
    assert r.json()["detail"]["code"] == "legal_content_invalid"
    assert needle in r.json()["detail"]["message"]
    assert client.get(f"/public/legal-pages/{page_slug}").status_code == 404


def test_limits_at_the_maximum_are_accepted(page_slug):
    content = {"sections": [{"heading": "h" * 300, "points": ["p" * 2000] * 2}] + [{"points": ["p"]}] * 49}
    r = _put(page_slug, {"title": "x" * 200, "content": content})
    assert r.status_code == 200, r.text
    assert r.json()["content"]["sections"][1] == {"heading": "", "points": ["p"]}


def test_bad_slug_is_rejected_on_write():
    for slug in ("cookie-policy", "HELP-FAQ", "help_faq"):
        r = _put(slug, {"title": "T", "content": _content()})
        assert r.status_code == 404 and r.json()["detail"]["code"] == "legal_page_unknown"
    with SessionLocal() as db:
        assert db.query(LegalPage).filter(LegalPage.slug.in_(["cookie-policy", "HELP-FAQ", "help_faq"])).count() == 0


def test_unknown_body_field_is_rejected(page_slug):
    r = _put(page_slug, {"title": "T", "content": _content(), "version": 9})
    assert r.status_code == 422


# --- seed script -------------------------------------------------------------------------------

def _seed_module():
    spec = importlib.util.spec_from_file_location("seed_legal_pages", REPO / "scripts" / "seed_legal_pages.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_seed_script_is_idempotent(tmp_path, capsys):
    for slug in ("help-faq", "contact-support"):
        _reset(slug)
    seed = _seed_module()
    data = {
        "help-faq": {"title": "Help & FAQ", "content": {"sections": [
            {"heading": "Question one?", "points": ["Answer line one.", "Answer line two."]}]}},
        "contact-support": {"title": "Contact & Support", "content": _content("Line.")},
    }
    path = tmp_path / "pages.json"
    path.write_text(json.dumps(data), encoding="utf-8")

    assert seed.main([str(path), "--yes"]) == 0
    assert "help-faq: created (version 1)" in capsys.readouterr().out
    assert seed.main([str(path), "--yes"]) == 0
    second = capsys.readouterr().out
    assert "help-faq: unchanged (version 1)" in second and "contact-support: unchanged (version 1)" in second

    data["help-faq"]["content"]["sections"][0]["points"].append("Answer line three.")
    path.write_text(json.dumps(data), encoding="utf-8")
    assert seed.main([str(path), "--yes"]) == 0
    third = capsys.readouterr().out
    assert "help-faq: updated (version 2)" in third and "contact-support: unchanged (version 1)" in third
    rows = client.get("/superadmin/legal-pages/help-faq/versions", headers=SUPER["h"]).json()
    assert [v["version"] for v in rows] == [2, 1] and rows[0]["note"] == "seed_legal_pages" and rows[0]["edited_by"] is None

    # list form, and an invalid page anywhere in the file writes nothing at all
    bad = [{"slug": "contact-support", "title": "Changed", "content": _content("New.")},
           {"slug": "help-faq", "title": "Help", "content": _content("<b>x</b>")}]
    path.write_text(json.dumps(bad), encoding="utf-8")
    with pytest.raises(SystemExit) as exc:
        seed.main([str(path), "--yes"])
    assert "Nothing was written" in str(exc.value)
    assert client.get("/public/legal-pages/contact-support").json()["title"] == "Contact & Support"
    for slug in ("help-faq", "contact-support"):
        _reset(slug)


def test_seed_dry_run_writes_nothing(tmp_path, capsys):
    _reset("privacy-policy")
    path = tmp_path / "pages.json"
    path.write_text(json.dumps([{"slug": "privacy-policy", "title": "Privacy", "content": _content()}]), encoding="utf-8")
    assert _seed_module().main([str(path), "--dry-run"]) == 0
    assert "Dry run" in capsys.readouterr().out
    assert client.get("/public/legal-pages/privacy-policy").status_code == 404


# --- migration ---------------------------------------------------------------------------------

def test_alembic_has_one_head_the_legal_pages_revision():
    from alembic.config import Config
    from alembic.script import ScriptDirectory

    script = ScriptDirectory.from_config(Config(str(REPO / "alembic.ini")))
    # One head; later migrations (demo_requests, c1d2e3f4a5b6) sit on top of the merge revision.
    heads = script.get_heads()
    assert len(heads) == 1
    assert "49d0fb5078b8" in {r.revision for r in script.walk_revisions("base", heads[0])}
    assert tuple(script.get_revision("49d0fb5078b8").down_revision) == ("f8a9b0c1d2e3", "a9b0c1d2e3f4")
    assert script.get_revision("a9b0c1d2e3f4").down_revision == "f6a7b8c9d0e1"


def test_service_slug_whitelist_matches_the_spec():
    assert set(svc.LEGAL_PAGE_SLUGS) == {
        "help-faq", "privacy-policy", "terms-of-service", "subscription-refund-policy",
        "acceptable-use-policy", "contact-support",
    }
