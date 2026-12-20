"""Guard shared by the dev database scripts (seed_dev_minimal.py, migrate_dev.py).

Refuses unless DATABASE_URL, set in this shell's environment, is the DEV database:
  - it must NOT contain "crm_backend" (the production database role), and
  - it must contain at least one dev marker: the dev role "crm_dev" or the dev database
    name "crm-saas-dev".

DATABASE_URL must come from the environment: the app would otherwise fall back to the
.env file, which may hold another database. Only the name of the marker that matched is
printed: never the URL, the host, the user or the password.

Import and call require_dev_database() BEFORE importing anything from app.*, because
importing app.core.database builds the engine from DATABASE_URL.
"""
import os
import sys

PROD_MARKER = "crm_backend"                 # production database role
DEV_MARKERS = ("crm_dev", "crm-saas-dev")   # dev role, dev database name


def require_dev_database(confirm: bool = True) -> list[str]:
    """Return the dev markers found, or exit with an error if this is not the dev database."""
    url = os.environ.get("DATABASE_URL", "").strip()
    if not url:
        sys.exit("Refusing: DATABASE_URL is not set in this shell. Set it to the DEV database "
                 "first (the .env file is not used by this script).")

    if PROD_MARKER in url.lower():
        sys.exit(f"Refusing: DATABASE_URL contains '{PROD_MARKER}' (the production database "
                 "role). This script only runs on the dev database.")

    matched = [m for m in DEV_MARKERS if m in url]
    if not matched:
        sys.exit("Refusing: DATABASE_URL contains neither the dev role 'crm_dev' nor the dev "
                 "database name 'crm-saas-dev'.")
    print(f"DATABASE_URL accepted as dev. Marker(s) matched: {', '.join(matched)}")

    if confirm:
        answer = input("This writes to the DEV database. Type DEV to continue: ")
        if answer.strip() != "DEV":
            sys.exit("Stopped: you did not type DEV.")
    return matched
