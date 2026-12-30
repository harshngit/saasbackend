"""Re-apply ONLY the Invoices -> Accounts Payable / Supplier Payments / Supplier Invoices role
copy of migration c1d2e3f4a5b8 (step 3), on a database that already ran the first version
of that revision (dev). Idempotent: a role that already has a row for one of these modules
is never touched, and a role without Invoices gets nothing, so running it twice changes nothing.

Default is a dry run: it prints how many roles would change, per module, and writes nothing.

    python scripts/reapply_invoice_screen_rows.py            # dry run
    python scripts/reapply_invoice_screen_rows.py --apply    # write, in one transaction

It uses the app's DATABASE_URL (the same settings the app uses); it prints no connection
string, no role names and no permissions. Not needed where c1d2e3f4a5b8 has not run yet
(live): the corrected migration does this itself.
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


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--apply", action="store_true", help="write the changes (default: dry run)")
    args = parser.parse_args()
    from app.core.database import engine
    with engine.begin() as conn:
        run(conn, args.apply)


if __name__ == "__main__":
    main()
