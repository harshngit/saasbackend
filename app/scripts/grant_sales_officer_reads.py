"""One-time, opt-in: give existing firms' DEFAULT "Sales Officer" role the read rights
Customer Detail needs -- sales_orders.view and visits.view.

New firms already get both from app.core.permissions.default_role_matrices; firms whose
default role predates a module (visits arrived later) or whose role lost it do not, and
nothing at startup re-adds it in production.

Narrow on purpose:
- only roles with is_default = true AND name = "Sales Officer" (custom roles untouched);
- only the `view` flag of `sales_orders` and `visits` is turned on; every other action
  and every other module is left exactly as it is;
- dry run unless --apply: prints each firm's role and what would change.

    python -m app.scripts.grant_sales_officer_reads            # dry run
    python -m app.scripts.grant_sales_officer_reads --apply    # write

Note: it cannot tell a module that was never granted from one an Admin deliberately
unticked. Review the dry-run list before --apply.
"""
import argparse

from app.core.database import SessionLocal
from app.core.permissions import normalize_permissions
from app.models import Organization, Role

ROLE_NAME = "Sales Officer"
READS = ("sales_orders", "visits")


def plan_changes(db) -> list[tuple[Role, list[str]]]:  # noqa: ANN001
    changes = []
    roles = db.query(Role).filter(Role.is_default.is_(True), Role.name == ROLE_NAME).all()
    for role in roles:
        perms = role.permissions or {}
        missing = [m for m in READS if not (perms.get(m) or {}).get("view")]
        if missing:
            changes.append((role, missing))
    return changes


def apply_changes(db, changes) -> None:  # noqa: ANN001
    for role, missing in changes:
        perms = {k: dict(v) for k, v in (role.permissions or {}).items()}
        for module in missing:
            perms.setdefault(module, {})["view"] = True
        role.permissions = normalize_permissions(perms)
    db.commit()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--apply", action="store_true", help="write the changes (default: dry run)")
    args = parser.parse_args()
    with SessionLocal() as db:
        changes = plan_changes(db)
        for role, missing in changes:
            org = db.get(Organization, role.organization_id)
            print(f"{org.name if org else role.organization_id} ({role.organization_id}) "
                  f"role {role.id}: add view on {', '.join(missing)}")
        print(f"{len(changes)} default Sales Officer role(s) to update")
        if args.apply and changes:
            apply_changes(db, changes)
            print("applied")
        elif changes:
            print("dry run: nothing written (use --apply)")


if __name__ == "__main__":
    main()
