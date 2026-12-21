"""Guard shared by the dev database scripts (seed_dev_minimal.py, migrate_dev.py).

Refuses unless DATABASE_URL, set in this shell's environment, is the DEV database:
  - DEV_DB_USERNAME must be set in this shell (non-empty): the dev role's username, from
    PlanetScale > the dev database > Settings > Roles. It is not a secret, but it is kept
    out of the repo, so it is typed in the shell like DATABASE_URL;
  - DATABASE_URL must parse as a postgresql:// or postgres:// URL, and its USERNAME must be
    exactly DEV_DB_USERNAME (case-sensitive; a longer or shorter name is refused);
  - DATABASE_URL must NOT contain "crm_backend" anywhere, in any case.

DATABASE_URL must come from the environment: the app would otherwise fall back to the
.env file, which may hold another database. Nothing from the URL is printed: not the URL,
the username, the host or the password.

Import and call require_dev_database() BEFORE importing anything from app.*, because
importing app.core.database builds the engine from DATABASE_URL.
"""
import os
import sys
from urllib.parse import unquote, urlsplit

PROD_MARKER = "crm_backend"                 # production database role
ALLOWED_SCHEMES = ("postgresql", "postgres")
SET_USERNAME_HELP = (
    'In PowerShell: $env:DEV_DB_USERNAME = "<role username from PlanetScale Settings > Roles>"'
)


def check_dev_database_url(url: str, dev_username: str) -> None:
    """Raise ValueError (with a message that holds no part of the URL) unless url is the dev DB."""
    dev_username = (dev_username or "").strip()
    if not dev_username:
        raise ValueError("DEV_DB_USERNAME is not set in this shell (or is empty). " + SET_USERNAME_HELP)

    url = (url or "").strip()
    if not url:
        raise ValueError("DATABASE_URL is not set in this shell. Set it to the DEV database "
                         "first (the .env file is not used by this script).")

    if PROD_MARKER in url.lower():
        raise ValueError(f"DATABASE_URL contains '{PROD_MARKER}' (the production database "
                         "role). This script only runs on the dev database.")

    try:
        parts = urlsplit(url)
        raw_username = parts.username
    except ValueError:
        raise ValueError("DATABASE_URL could not be parsed as a URL.") from None

    if parts.scheme not in ALLOWED_SCHEMES:
        raise ValueError("DATABASE_URL must start with postgresql:// or postgres://.")
    if raw_username is None:
        raise ValueError("DATABASE_URL has no username.")
    if unquote(raw_username) != dev_username:
        raise ValueError("DATABASE_URL's username does not match DEV_DB_USERNAME.")


def require_dev_database(confirm: bool = True) -> None:
    """Exit with an error unless DATABASE_URL is the dev database; then ask for DEV."""
    try:
        check_dev_database_url(os.environ.get("DATABASE_URL", ""),
                               os.environ.get("DEV_DB_USERNAME", ""))
    except ValueError as exc:
        sys.exit(f"Refusing: {exc}")
    print("DATABASE_URL accepted: username matches DEV_DB_USERNAME.")

    if confirm:
        answer = input("This writes to the DEV database. Type DEV to continue: ")
        if answer.strip() != "DEV":
            sys.exit("Stopped: you did not type DEV.")
