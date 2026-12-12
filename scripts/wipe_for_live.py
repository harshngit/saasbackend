"""Empty a NEW live database: delete every organization and all business data,
keep the plan catalog and alembic_version, and create one platform Super Admin.

NEVER run this against the current production database. It is meant for a fresh
copy (branch) of the database that is about to become the new live one.

Safety:
  * Refuses to do anything unless
      EXPECTED_DB_NAME == the database it is connected to (PostgreSQL:
                          current_database(); SQLite: the file name, with or
                          without its extension), and
      CONFIRM_WIPE     == "YES".
  * Dry run by default: prints, per table, how many rows would be deleted, and
    changes nothing (PostgreSQL: a READ ONLY transaction). Deletes only with
    --execute.
  * Refuses --execute when the database holds a table this script does not know
    (not an app model, not kept), or when a kept / unknown table has a foreign key
    into a table that is being emptied.
  * Everything (deletes + the new Super Admin) runs in ONE transaction: any error
    rolls all of it back.

Connection: the app's own DATABASE_URL (same settings, same engine as the app).

Super Admin: SUPERADMIN_EMAIL and SUPERADMIN_PASSWORD from the environment
(SUPERADMIN_NAME optional, default "Super Admin"). The password is hashed with the
app's hash_password() and is never printed. It must pass the app's password policy.

Usage (PowerShell):
    $env:DATABASE_URL      = "postgresql://...new-database..."
    $env:EXPECTED_DB_NAME  = "<name of the NEW database>"
    $env:CONFIRM_WIPE      = "YES"
    $env:SUPERADMIN_EMAIL  = "..."
    $env:SUPERADMIN_PASSWORD = "..."
    python -m scripts.wipe_for_live              # dry run
    python -m scripts.wipe_for_live --execute    # really delete
"""

from __future__ import annotations

import argparse
import os
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path

# Runnable as `python scripts/wipe_for_live.py` as well as `python -m scripts.wipe_for_live`.
_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from sqlalchemy import MetaData, Table, delete, func, inspect, select, text, update  # noqa: E402
from sqlalchemy.engine import Connection, Engine  # noqa: E402

# Tables that are never touched.
#   alembic_version: Alembic's record of the schema revision. Without it the container's
#                    boot command (`alembic upgrade head`) would try to create every table
#                    again on a database that already has them.
#   plans:           the plan catalog (prices, limits, feature bullets, entitlements such
#                    as report.balance_sheet). Not tenant data; new signups are placed on
#                    the plan flagged is_default.
KEEP_TABLES: dict[str, str] = {
    "alembic_version": "Alembic schema revision; the boot-time `alembic upgrade head` needs it",
    "plans": "plan catalog with features/entitlements; signup puts new firms on the default plan",
}

# The plan entitlement the brief asks to verify: Balance Sheet OFF for Basic, ON for Pro and
# Enterprise. Checked and reported; the plans table is never changed by this script.
EXPECTED_BALANCE_SHEET = {"basic": False, "pro": True, "enterprise": True}
BALANCE_SHEET_KEY = "report.balance_sheet"

EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


class Refused(Exception):
    """A safety rule stopped the run before anything was changed."""


@dataclass
class Plan:
    """What the run will do, worked out from the live schema (not only the models)."""

    delete_order: list[str]
    null_first: list[tuple[str, list[str]]]          # (table, nullable FK columns) to clear first
    kept: list[str]
    unknown: list[str]
    blocking: list[str] = field(default_factory=list)  # reasons --execute must refuse


# --------------------------------------------------------------------------- safety


def connected_db_name(conn: Connection) -> tuple[str, set[str]]:
    """(name to print, names EXPECTED_DB_NAME may match)."""
    dialect = conn.dialect.name
    if dialect == "postgresql":
        name = conn.execute(text("SELECT current_database()")).scalar_one()
        return name, {name}
    if dialect == "sqlite":
        rows = conn.execute(text("PRAGMA database_list")).fetchall()
        path = next((r[2] for r in rows if r[1] == "main"), "") or ""
        if not path:
            return "(in-memory sqlite)", set()
        p = Path(path)
        return p.name, {p.name, p.stem}
    raise Refused(f"Unsupported database dialect '{dialect}'. Only PostgreSQL and SQLite.")


def check_guards(conn: Connection, environ: dict[str, str]) -> str:
    """Refuse unless EXPECTED_DB_NAME matches the connected database and CONFIRM_WIPE=YES."""
    expected = (environ.get("EXPECTED_DB_NAME") or "").strip()
    confirm = environ.get("CONFIRM_WIPE") or ""
    shown, names = connected_db_name(conn)
    if not expected:
        raise Refused("EXPECTED_DB_NAME is not set. Set it to the name of the NEW database.")
    if expected not in names:
        raise Refused(
            f"Connected to database '{shown}', but EXPECTED_DB_NAME is '{expected}'. "
            "Nothing was changed. Check DATABASE_URL."
        )
    if confirm != "YES":
        raise Refused('CONFIRM_WIPE must be exactly "YES". Nothing was changed.')
    return shown


def superadmin_from_env(environ: dict[str, str]) -> tuple[str, str, str]:
    from app.core.password_policy import validate_new_password

    email = (environ.get("SUPERADMIN_EMAIL") or "").strip().lower()
    password = environ.get("SUPERADMIN_PASSWORD") or ""
    name = (environ.get("SUPERADMIN_NAME") or "").strip() or "Super Admin"
    if not email or not EMAIL_RE.match(email):
        raise Refused("SUPERADMIN_EMAIL is missing or not a valid email address.")
    if not password:
        raise Refused("SUPERADMIN_PASSWORD is not set.")
    try:
        validate_new_password(password)
    except ValueError as exc:
        raise Refused(f"SUPERADMIN_PASSWORD does not meet the app's password policy: {exc}") from None
    return email, password, name


# --------------------------------------------------------------------------- planning


def model_tables() -> set[str]:
    import app.models  # noqa: F401  (registers every model on Base.metadata)
    from app.core.database import Base

    return set(Base.metadata.tables)


def build_plan(conn: Connection) -> Plan:
    insp = inspect(conn)
    in_db = set(insp.get_table_names())
    known = model_tables()

    kept = sorted(t for t in in_db if t in KEEP_TABLES)
    to_empty = {t for t in in_db if t in known and t not in KEEP_TABLES}
    unknown = sorted(in_db - to_empty - set(KEEP_TABLES))
    blocking: list[str] = []

    missing_keep = [t for t in KEEP_TABLES if t not in in_db]
    if missing_keep:
        blocking.append(
            f"kept table(s) missing from this database: {', '.join(missing_keep)} "
            "(alembic_version missing = boot would try to recreate the schema)"
        )
    if unknown:
        blocking.append(
            "unknown table(s) not in the app models: " + ", ".join(unknown)
            + " (review them; this script does not touch them)"
        )

    # child -> {parent: [fk columns]} for tables being emptied (from the real schema).
    edges: dict[str, dict[str, list[list[str]]]] = {t: {} for t in to_empty}
    nullable: dict[str, dict[str, bool]] = {}
    for t in sorted(in_db):
        fks = insp.get_foreign_keys(t)
        if t in to_empty:
            nullable[t] = {c["name"]: bool(c.get("nullable", True)) for c in insp.get_columns(t)}
        for fk in fks:
            parent = fk.get("referred_table")
            if parent not in to_empty:
                continue
            if t not in to_empty:
                blocking.append(
                    f"table '{t}' (kept or unknown) has a foreign key into '{parent}', "
                    "which is being emptied"
                )
                continue
            if parent == t:
                continue  # self-reference: emptying the whole table in one DELETE is fine
            edges[t].setdefault(parent, []).append(list(fk.get("constrained_columns") or []))

    # Kahn's algorithm: a table can be emptied once no remaining table references it.
    order: list[str] = []
    null_first: list[tuple[str, list[str]]] = []
    remaining = set(to_empty)
    while remaining:
        referenced = {p for c in remaining for p in edges[c] if p in remaining}
        ready = sorted(t for t in remaining if t not in referenced)
        if ready:
            order.extend(ready)
            remaining -= set(ready)
            continue
        # A cycle: clear one nullable foreign key inside it, then carry on.
        broke = False
        for child in sorted(remaining):
            for parent in sorted(p for p in edges[child] if p in remaining):
                col_sets = edges[child][parent]
                if all(nullable[child].get(c, False) for cols in col_sets for c in cols):
                    cols = sorted({c for cols in col_sets for c in cols})
                    null_first.append((child, cols))
                    del edges[child][parent]
                    broke = True
                    break
            if broke:
                break
        if not broke:
            raise Refused(
                "Cannot order the deletes: a foreign-key cycle with no nullable column among "
                + ", ".join(sorted(remaining))
            )
    return Plan(delete_order=order, null_first=null_first, kept=kept, unknown=unknown, blocking=blocking)


# --------------------------------------------------------------------------- reporting


def count_rows(conn: Connection, table: str) -> int:
    t = Table(table, MetaData(), autoload_with=conn)
    return int(conn.execute(select(func.count()).select_from(t)).scalar_one())


def plan_report(conn: Connection) -> list[str]:
    """The plan catalog, and whether report.balance_sheet matches the brief."""
    lines: list[str] = []
    plans = Table("plans", MetaData(), autoload_with=conn)
    rows = conn.execute(select(plans.c.name, plans.c.is_active, plans.c.is_default, plans.c.entitlements)).fetchall()
    if not rows:
        return ["  WARNING: the plans table is EMPTY. New signups would get no plan."]
    defaults = []
    for name, is_active, is_default, ent in sorted(rows, key=lambda r: (r[0] or "").lower()):
        if isinstance(ent, str):
            import json

            try:
                ent = json.loads(ent)
            except ValueError:
                ent = {}
        ent = ent or {}
        bs = ent.get(BALANCE_SHEET_KEY)
        want = EXPECTED_BALANCE_SHEET.get((name or "").strip().lower())
        verdict = "" if want is None else ("ok" if bs is want else f"MISMATCH (expected {want})")
        if is_default:
            defaults.append(name)
        lines.append(
            f"  {name:<12} active={bool(is_active)!s:<5} default={bool(is_default)!s:<5} "
            f"balance_sheet={bs!s:<5} {verdict}"
        )
    for want_name in EXPECTED_BALANCE_SHEET:
        if not any((r[0] or "").strip().lower() == want_name for r in rows):
            lines.append(f"  WARNING: no plan named '{want_name.title()}'.")
    if not defaults:
        lines.append("  WARNING: no plan has is_default=true. New signups would be created with NO plan.")
    else:
        lines.append(f"  New signups are placed on: {', '.join(defaults)} (is_default)")
    return lines


# --------------------------------------------------------------------------- run


def _limit_lock_wait(conn: Connection) -> None:
    if conn.dialect.name == "postgresql":
        conn.execute(text("SET LOCAL lock_timeout = '5s'"))


def run(engine: Engine, *, execute: bool, environ: dict[str, str] | None = None, out=print) -> dict:
    """The whole job. Returns {"deleted": {table: rows}, "kept": {...}, "executed": bool}."""
    environ = dict(os.environ if environ is None else environ)

    # ---------------- checks and dry-run report (read only)
    with engine.connect() as conn:
        if conn.dialect.name == "postgresql":
            conn.execute(text("SET TRANSACTION READ ONLY"))  # the checks and counts never write
        db_name = check_guards(conn, environ)
        su_email, su_password, su_name = superadmin_from_env(environ)
        plan = build_plan(conn)
        counts = {t: count_rows(conn, t) for t in plan.delete_order}
        kept_counts = {t: count_rows(conn, t) for t in plan.kept}
        unknown_counts = {t: count_rows(conn, t) for t in plan.unknown}
        version = None
        if "alembic_version" in plan.kept:
            version = conn.execute(text("SELECT version_num FROM alembic_version")).scalars().all()
        plan_lines = plan_report(conn) if "plans" in plan.kept else []
        conn.rollback()

    out(f"Database      : {db_name} ({engine.dialect.name})")
    out(f"Mode          : {'EXECUTE (rows will be deleted)' if execute else 'DRY RUN (nothing is changed)'}")
    out(f"Alembic       : {', '.join(version) if version else 'NOT FOUND'}")
    out(f"New superadmin: {su_email} (password from SUPERADMIN_PASSWORD, not shown)")
    out("")
    out("Plans (kept, not changed):")
    for line in plan_lines:
        out(line)
    out("")
    if plan.null_first:
        out("Foreign-key cycles broken first (nullable columns set to NULL):")
        for table, cols in plan.null_first:
            out(f"  {table}.{', '.join(cols)}")
        out("")
    out(f"Delete order ({len(plan.delete_order)} tables, children before parents):")
    total = 0
    for i, t in enumerate(plan.delete_order, 1):
        out(f"  {i:>3}. {t:<36} {counts[t]:>10} rows")
        total += counts[t]
    out(f"       {'TOTAL':<36} {total:>10} rows")
    out("")
    out("Kept (never touched):")
    for t in plan.kept:
        out(f"  {t:<36} {kept_counts[t]:>10} rows   {KEEP_TABLES[t]}")
    if plan.unknown:
        out("")
        out("UNKNOWN tables (not app models, not touched):")
        for t in plan.unknown:
            out(f"  {t:<36} {unknown_counts[t]:>10} rows")
    out("")
    out("Afterwards: all users (firm users AND platform users) are gone; ONE Super Admin")
    out("is created. number_sequences is emptied, so every series starts again at 0001,")
    out("and company codes start again at CMP-10001.")

    result = {"deleted": counts, "kept": kept_counts, "unknown": unknown_counts,
              "order": plan.delete_order, "null_first": plan.null_first, "executed": False}

    if plan.blocking:
        out("")
        for reason in plan.blocking:
            out(f"BLOCKED: {reason}")
        if execute:
            raise Refused("Not executed: fix the BLOCKED items above first. Nothing was changed.")
    if not execute:
        out("")
        out("DRY RUN finished. Nothing was changed. Run again with --execute to delete.")
        return result

    # ---------------- the real run: one transaction
    from app.core.security import hash_password
    from app.models import User, UserRole
    from sqlalchemy.orm import Session

    metadata = MetaData()
    tables = {t: Table(t, metadata, autoload_with=engine) for t in plan.delete_order}
    with engine.begin() as conn:
        _limit_lock_wait(conn)
        if conn.dialect.name == "sqlite":
            conn.execute(text("PRAGMA defer_foreign_keys = ON"))
        for table, cols in plan.null_first:
            conn.execute(update(tables[table]).values({c: None for c in cols}))
        deleted: dict[str, int] = {}
        for t in plan.delete_order:
            deleted[t] = conn.execute(delete(tables[t])).rowcount
        leftovers = {t: n for t in plan.delete_order if (n := count_rows(conn, t))}
        if leftovers:
            raise RuntimeError(f"Rows left after delete (rolled back): {leftovers}")

        session = Session(bind=conn)
        session.add(User(
            organization_id=None,
            name=su_name,
            email=su_email,
            password_hash=hash_password(su_password),
            role=UserRole.SUPER_ADMIN,
            system_role="super_admin",
        ))
        session.flush()
        users = count_rows(conn, "users")
        if users != 1:
            raise RuntimeError(f"Expected exactly 1 user after the run, found {users} (rolled back)")
        session.close()

    result["deleted"] = deleted
    result["executed"] = True
    out("")
    out(f"DONE. Deleted {sum(deleted.values())} rows from {len(deleted)} tables; created Super Admin {su_email}.")
    return result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--execute", action="store_true", help="really delete (default: dry run)")
    args = parser.parse_args(argv)

    from app.core.database import engine

    try:
        run(engine, execute=args.execute)
    except Refused as exc:
        print(f"REFUSED: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
