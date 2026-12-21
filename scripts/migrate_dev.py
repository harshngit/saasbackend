"""Build or update the schema of the DEV database: `alembic upgrade head`, behind the dev
database guard.

    $env:DEV_DB_USERNAME = "<role username from PlanetScale Settings > Roles>"
    $env:DATABASE_URL = "<dev database URL>"          # typed in your shell, never committed
    python scripts/migrate_dev.py

Refuses (scripts/dev_db_guard.py) unless DATABASE_URL comes from the shell (not .env), is a
postgresql:// or postgres:// URL whose username is exactly DEV_DB_USERNAME, and does not
contain "crm_backend"; you must type DEV to continue. Nothing from the URL is printed. Use
this instead of running `python -m alembic upgrade head` by hand for dev.
"""
import os
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.abspath(os.path.join(HERE, ".."))
sys.path.insert(0, HERE)

from dev_db_guard import require_dev_database  # noqa: E402


def main() -> int:
    require_dev_database()
    for step in (["current"], ["upgrade", "head"], ["current"]):
        print(f"--- alembic {' '.join(step)}")
        result = subprocess.run([sys.executable, "-m", "alembic", *step], cwd=ROOT, env=os.environ.copy())
        if result.returncode != 0:
            print(f"alembic {' '.join(step)} failed (exit {result.returncode}).")
            return result.returncode
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
