"""One-off, Super Admin-triggered DDL: the four per-variant stock-level columns.

The production console login does not own product_variants, but the app's own database role
does, so the columns are added from inside the app, on request only -- never at startup or
on import (a boot-time ALTER caused the 29 Nov outage). Same DDL as
alembic/pending/variant_stock_levels.sql: four nullable INTEGER columns, no default, no
backfill, no index. Idempotent (ADD COLUMN IF NOT EXISTS).

Nothing here reads or returns connection settings or credentials."""

from sqlalchemy import text
from sqlalchemy.engine import Connection

from app.services.variant_levels import LEVEL_FIELDS

TABLE = "product_variants"
LOCK_TIMEOUT = "5s"


class NotOwner(Exception):
    """The database role may not ALTER the table: nothing was changed."""


def present_columns(conn: Connection) -> set[str]:
    rows = conn.execute(text(
        "SELECT column_name FROM information_schema.columns "
        "WHERE table_schema = current_schema() AND table_name = :t AND column_name = ANY(:cols)"),
        {"t": TABLE, "cols": list(LEVEL_FIELDS)})
    return {r[0] for r in rows}


def inspect_state(conn: Connection) -> dict:
    """Read-only: who we are, who owns the table, whether we may alter it, which of the four
    columns exist, and how many variant rows there are."""
    row = conn.execute(text(
        "SELECT current_user AS db_user, pg_get_userbyid(c.relowner) AS table_owner, "
        "       current_user = pg_get_userbyid(c.relowner) AS is_owner, "
        "       pg_has_role(current_user, c.relowner, 'USAGE') AS can_alter "
        "FROM pg_class c WHERE c.oid = to_regclass(:t)"), {"t": TABLE}).mappings().first()
    if row is None:
        raise LookupError(f"Table {TABLE} was not found")
    present = present_columns(conn)
    return {
        "current_user": row["db_user"],
        "table_owner": row["table_owner"],
        "is_owner": bool(row["is_owner"]),
        # Owner, or a member of the owner role (with its privileges): may ALTER the table.
        "can_alter": bool(row["can_alter"]),
        "columns": {name: name in present for name in LEVEL_FIELDS},
        "all_columns_present": set(LEVEL_FIELDS) <= present,
        "row_count": conn.execute(text(f"SELECT count(*) FROM {TABLE}")).scalar_one(),
    }


def apply(conn: Connection) -> dict:
    """Add the missing columns inside the caller's open transaction (the caller commits or
    rolls back). Raises NotOwner before any change when the role may not alter the table."""
    state = inspect_state(conn)
    if not state["can_alter"]:
        raise NotOwner(
            f"Database role {state['current_user']} does not own {TABLE} (owner: {state['table_owner']}) "
            "and is not a member of the owner role. Nothing was changed.")
    before = present_columns(conn)
    conn.execute(text(f"SET LOCAL lock_timeout = '{LOCK_TIMEOUT}'"))
    for name in LEVEL_FIELDS:
        conn.execute(text(f"ALTER TABLE {TABLE} ADD COLUMN IF NOT EXISTS {name} INTEGER"))
    after = present_columns(conn)
    missing = [c for c in LEVEL_FIELDS if c not in after]
    if missing:
        raise RuntimeError(f"Columns still missing after ALTER: {', '.join(missing)}")
    return {
        "created": [c for c in LEVEL_FIELDS if c not in before],
        "already_present": [c for c in LEVEL_FIELDS if c in before],
    }
