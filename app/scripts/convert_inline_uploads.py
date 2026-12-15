"""Manually run the inline-upload -> stored-file conversion.

    python -m app.scripts.convert_inline_uploads [--dry-run] [--only Category]
                                                 [--backup FILE.jsonl] [--allow-db-storage]

Does exactly what the (now startup-gated, see CONVERT_INLINE_UPLOADS_ON_STARTUP
in app/core/config.py) startup step used to do unconditionally: scans every
model in app.services.file_migration_service.TARGETS for legacy `data:` URLs
and replaces them with stored-file links. Safe to run repeatedly — already-
converted values are skipped (see that module's own docstring).

  --dry-run           change nothing; list every value that would be converted.
  --only NAME         convert only these models (repeatable), e.g. --only Category.
  --backup FILE       before each model is committed, append its old values (one JSON
                      object per line: model, id, column, old, new) -- for a rollback.
                      Required for a real run.
  --allow-db-storage  convert even when R2 is not configured (the bytes then go into the
                      stored_files table instead of R2). Refused by default.
  --restore FILE      rollback: put the old values from a --backup file back, only where the
                      column still holds the link the conversion wrote. The new stored files
                      are left in place (unreferenced, harmless).

Uses the application's normal SessionLocal via convert_inline_uploads() itself
(app/core/database.py) — no separate DB connection is opened here.
"""

import argparse
import json
import logging
import sys

logging.basicConfig(level=logging.INFO, format="%(levelname)-5.5s [%(name)s] %(message)s")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Convert inline base64 uploads into stored files.")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--only", action="append", metavar="MODEL")
    parser.add_argument("--backup", metavar="FILE")
    parser.add_argument("--allow-db-storage", action="store_true")
    parser.add_argument("--restore", metavar="FILE")
    args = parser.parse_args(argv)
    if args.restore:
        return restore(args.restore)

    from sqlalchemy.engine import make_url

    from app.core.config import settings
    from app.services.file_migration_service import TARGETS, convert_inline_uploads

    known = {name for name, _, _ in TARGETS}
    if args.only and set(args.only) - known:
        print(f"Unknown model(s): {', '.join(sorted(set(args.only) - known))}. Known: {', '.join(sorted(known))}")
        return 2
    url = make_url(settings.sqlalchemy_database_url)
    print(f"Database: {url.drivername} host={url.host or '-'} db={url.database}")
    print(f"Storage for converted files: {'R2 bucket ' + settings.r2_bucket_name if settings.r2_configured else 'stored_files table (R2 NOT configured)'}")
    if not args.dry_run:
        if not settings.r2_configured and not args.allow_db_storage:
            print("Refusing: R2 is not configured, so the bytes would go back into the database. "
                  "Configure R2 or pass --allow-db-storage.")
            return 2
        if not args.backup:
            print("Refusing: a real run needs --backup FILE (old values, for a rollback).")
            return 2

    def save_backup(model_records: list) -> None:
        with open(args.backup, "a", encoding="utf-8") as fh:
            for rec in model_records:
                fh.write(json.dumps(rec) + "\n")
            fh.flush()

    records: list = []
    result = convert_inline_uploads(
        dry_run=args.dry_run, only=set(args.only) if args.only else None, records=records,
        before_commit=None if args.dry_run else save_backup,
    )
    for rec in records:
        print(f"  {rec['model']}.{rec['column']} id={rec['id']} {rec['chars']:,} chars -> {rec['bytes']:,} bytes "
              f"{rec['content_type']} -> {rec['new'] or '(dry run: /files/<new id>)'}")
    verb = "Would convert" if args.dry_run else "Converted"
    print(f"{verb} {result.converted} inline upload(s), {sum(r['chars'] for r in records):,} chars in total.")
    if result.failed_models:
        print(f"FAILED for model(s): {', '.join(result.failed_models)} — see the log above for details.")
        return 1
    print("No failures.")
    return 0


def restore(path: str) -> int:
    from app import models
    from app.core.database import SessionLocal
    from app.services.file_migration_service import TARGETS

    single = {name: set(cols) for name, cols, _ in TARGETS}
    restored = skipped = 0
    db = SessionLocal()
    try:
        with open(path, encoding="utf-8") as fh:
            for line in fh:
                rec = json.loads(line)
                if rec["column"] not in single.get(rec["model"], set()):
                    print(f"  skip {rec['model']}.{rec['column']} id={rec['id']}: list column, restore by hand")
                    skipped += 1
                    continue
                row = db.get(getattr(models, rec["model"]), rec["id"])
                if row is None or getattr(row, rec["column"]) != rec["new"]:
                    print(f"  skip {rec['model']}.{rec['column']} id={rec['id']}: row gone or changed since")
                    skipped += 1
                    continue
                setattr(row, rec["column"], rec["old"])
                restored += 1
        db.commit()
    finally:
        db.close()
    print(f"Restored {restored} value(s), skipped {skipped}.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
