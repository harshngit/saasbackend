"""Load Help & Legal page text from a JSON file into legal_pages, through the same service code
(validation, versioning) as PUT /superadmin/legal-pages/{slug}.

The backend never contains legal wording: the frontend developer supplies the current text.

JSON file: one object per slug, either keyed by slug
    {"privacy-policy": {"title": "Privacy Policy", "content": {"sections": [...]}}, ...}
or a list with a "slug" field
    [{"slug": "privacy-policy", "title": "Privacy Policy", "content": {"sections": [...]}}, ...]
content shape: {"sections": [{"heading": "text", "points": ["text", "text"]}]}

Behaviour:
- Every page in the file is validated first; if any page is invalid nothing is written.
- A page whose title and content already equal the stored ones is skipped (no new version), so
  running the same file twice changes nothing the second time.
- Changed or new pages get a new version with edited_by empty and note "seed_legal_pages".

Usage (the database is the one the app would use: DATABASE_URL from the shell, else .env in the
current folder, else the local SQLite file):
    python scripts/seed_legal_pages.py pages.json --dry-run    # validate only, no database
    python scripts/seed_legal_pages.py pages.json              # asks you to type SEED
    python scripts/seed_legal_pages.py pages.json --yes        # no prompt (automation, tests)
"""
import argparse
import json
import os
import sys
from typing import Any

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

NOTE = "seed_legal_pages"


def load_pages(path: str) -> list[dict[str, Any]]:
    with open(path, encoding="utf-8") as fh:
        data = json.load(fh)
    if isinstance(data, dict):
        items = [{"slug": slug, **(value if isinstance(value, dict) else {"_bad": True})}
                 for slug, value in data.items()]
    elif isinstance(data, list):
        items = data
    else:
        raise SystemExit("The JSON file must be an object keyed by slug or a list of pages.")
    seen = set()
    for i, item in enumerate(items, start=1):
        if not isinstance(item, dict) or item.get("_bad") or not {"slug", "title", "content"} <= set(item):
            raise SystemExit(f"Page {i}: needs slug, title and content.")
        if item["slug"] in seen:
            raise SystemExit(f"Page {i}: slug '{item['slug']}' appears twice.")
        seen.add(item["slug"])
    return items


def validate(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    from app.services import legal_page_service as svc

    problems, cleaned = [], []
    for item in items:
        try:
            svc.check_slug(item["slug"])
            cleaned.append({"slug": item["slug"], "title": svc.clean_title(item["title"]),
                            "content": svc.clean_content(item["content"])})
        except svc.LegalPageError as err:
            problems.append(f"  {item['slug']}: {err.message}")
    if problems:
        raise SystemExit("Nothing was written. Fix these pages first:\n" + "\n".join(problems))
    return cleaned


def seed(items: list[dict[str, Any]]) -> list[tuple[str, str, int]]:
    """Write the (already validated) pages. Returns (slug, 'created'|'updated'|'unchanged', version)."""
    from app.core.database import SessionLocal
    from app.services import legal_page_service as svc

    results = []
    with SessionLocal() as db:
        for item in items:
            existed = svc.get_page(db, item["slug"]) is not None
            page, changed = svc.save_page(db, item["slug"], item["title"], item["content"], None,
                                          note=NOTE, only_if_changed=True)
            state = "unchanged" if not changed else ("updated" if existed else "created")
            results.append((page.slug, state, page.version))
    return results


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Load Help & Legal page text from a JSON file.")
    parser.add_argument("json_file")
    parser.add_argument("--dry-run", action="store_true", help="validate only; never opens the database")
    parser.add_argument("--yes", action="store_true", help="do not ask for confirmation")
    args = parser.parse_args(argv)

    items = validate(load_pages(args.json_file))
    print(f"{len(items)} page(s) valid: {', '.join(i['slug'] for i in items)}")
    if args.dry_run:
        print("Dry run: nothing was written.")
        return 0

    from app.core.database import engine

    print(f"Target database: {engine.dialect.name}, database '{engine.url.database}'")
    if not args.yes and input("Type SEED to write these pages: ").strip() != "SEED":
        print("Stopped. Nothing was written.")
        return 1
    for slug, state, version in seed(items):
        print(f"  {slug}: {state} (version {version})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
