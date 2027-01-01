"""Re-apply ONLY the Invoices -> Accounts Payable / Supplier Payments / Supplier Invoices role
copy of migration c1d2e3f4a5b8 (step 3), on a database that already ran the first version
of that revision (dev). Idempotent: a role that already has a row for one of these modules
is never touched, and a role without Invoices gets nothing, so running it twice changes nothing.

    python scripts/reapply_invoice_screen_rows.py            # dry run (default): counts only
    python scripts/reapply_invoice_screen_rows.py --apply    # write, in one transaction

The database: DATABASE_URL from the environment if it is set; otherwise the script asks for
the DEV database URL at a HIDDEN prompt (getpass: nothing is echoed). The URL is kept only in
this process's memory -- never printed, logged, echoed or written to a file, not even its
host or user name; connection errors are reported without their details. There is no safe,
non-secret way to tell a dev database from a live one, so the script always prints
"Check this is the DEV database" and continues only when you type DEV.

Output is counts only: no role names, no permissions. Not needed where c1d2e3f4a5b8 has not
run yet (live): the corrected migration does this itself.
"""
import argparse
import importlib.util
import json
import os
import sys

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, ROOT)

import sqlalchemy as sa  # noqa: E402

MIGRATION = os.path.join(ROOT, "alembic", "versions", "c1d2e3f4a5b8_role_admin_access_and_screen_permissions.py")


def load_migration():  # noqa: ANN201
    spec = importlib.util.spec_from_file_location("mig_c1d2e3f4a5b8", MIGRATION)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def plan(bind, mig) -> tuple[int, dict[str, int], list[tuple[str, dict]]]:  # noqa: ANN001
    """(roles seen, roles gaining each module, [(role id, new matrix)]) -- nothing written."""
    rows = bind.execute(sa.text("SELECT id, permissions FROM roles")).fetchall()
    per_module = {m: 0 for m in mig.INVOICE_COPIES}
    updates = []
    for role_id, raw in rows:
        perms = raw if isinstance(raw, dict) else json.loads(raw or "{}")
        new = mig.expand_invoice_screens(perms)
        if new != perms:
            for m in mig.INVOICE_COPIES:
                if m in new and m not in perms:
                    per_module[m] += 1
            updates.append((role_id, new))
    return len(rows), per_module, updates


def run(bind, apply: bool) -> int:  # noqa: ANN001
    mig = load_migration()
    seen, per_module, updates = plan(bind, mig)
    print(f"roles checked: {seen}; roles to update: {len(updates)}")
    for m, n in per_module.items():
        print(f"  {m}: {n} role(s) get the row copied from Invoices")
    if not apply:
        print("dry run: nothing written (pass --apply to write)")
        return len(updates)
    for role_id, new in updates:
        bind.execute(sa.text("UPDATE roles SET permissions = :p WHERE id = :id")
                     .bindparams(sa.bindparam("p", type_=sa.JSON())), {"p": new, "id": role_id})
    print(f"written: {len(updates)} role(s)")
    return len(updates)


def database_url(environ=os.environ, ask=None) -> str:  # noqa: ANN001
    """DATABASE_URL from the environment, else a hidden prompt. Never printed."""
    url = (environ.get("DATABASE_URL") or "").strip()
    if url:
        return url
    if ask is None:
        import getpass
        ask = getpass.getpass
    url = (ask("DEV database URL (hidden, not echoed): ") or "").strip()
    if not url:
        raise SystemExit("No database URL given. Stopping.")
    return url


def confirm_dev(read=input) -> None:  # noqa: ANN001
    print("Check this is the DEV database. This script is for dev only.")
    if (read("Type DEV to continue: ") or "").strip() != "DEV":
        raise SystemExit("Not confirmed. Stopping; nothing was changed.")


def _engine(url: str):  # noqa: ANN202
    """An engine for `url`, normalised like the app's (postgres:// -> psycopg 3, PlanetScale
    sslrootcert). hide_parameters keeps values out of any SQL error text."""
    from app.core.config import Settings
    return sa.create_engine(Settings(database_url=url).sqlalchemy_database_url,
                            hide_parameters=True, pool_pre_ping=True)


def main(argv=None, environ=os.environ, ask=None, read=input) -> int:  # noqa: ANN001
    parser = argparse.ArgumentParser(description="Re-apply the Invoices payables role rows (dev).")
    parser.add_argument("--apply", action="store_true", help="write the changes (default: dry run)")
    args = parser.parse_args(argv)
    url = database_url(environ, ask)
    confirm_dev(read)
    try:
        engine = _engine(url)
        try:
            with engine.begin() as conn:
                return run(conn, args.apply)
        finally:
            engine.dispose()
    except SystemExit:
        raise
    except Exception as exc:  # noqa: BLE001 -- the message may contain the URL: never shown
        raise SystemExit(f"Could not use the database ({type(exc).__name__}; details hidden). "
                         "Nothing was changed.") from None


if __name__ == "__main__":
    main()
