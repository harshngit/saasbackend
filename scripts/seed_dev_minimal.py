"""One-time setup of an EMPTY dev database: the plans and the Super Admin only
(no demo firm, no demo users).

Run once, after scripts/migrate_dev.py has created the schema on the dev database:

    $env:DEV_DB_USERNAME = "<role username from PlanetScale Settings > Roles>"
    $env:DATABASE_URL = "<dev database URL>"          # typed in your shell, never committed
    $env:SUPER_ADMIN_EMAIL = "<email>"
    $env:SUPER_ADMIN_PASSWORD = "<password>"
    python scripts/migrate_dev.py
    python scripts/seed_dev_minimal.py

Two guards:
  1. scripts/dev_db_guard.py: DATABASE_URL must be set in the shell (no .env fallback),
     must be a postgresql:// or postgres:// URL whose username is exactly DEV_DB_USERNAME,
     and must not contain "crm_backend". Nothing from the URL is printed. You must type
     DEV to continue.
  2. The database must be empty of firms.
Safe to run twice (plans and the Super Admin are only added when missing).
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from dev_db_guard import require_dev_database  # noqa: E402

# Before any app import: importing app.core.database builds the engine from DATABASE_URL.
require_dev_database()

from app.core.database import SessionLocal  # noqa: E402
from app.models import Organization, Plan, User  # noqa: E402
from app.seed import seed_plans, seed_super_admin  # noqa: E402


def main() -> int:
    with SessionLocal() as db:
        firms = db.query(Organization).count()
        if firms:
            print(f"Refusing: this database already has {firms} firm(s). It is not an empty dev database.")
            return 1
        seed_plans(db)
        seed_super_admin(db)
        db.commit()
        plans = sorted(p.name for p in db.query(Plan))
        print(f"Done. Plans: {', '.join(plans)}. Users: {db.query(User).count()}.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
