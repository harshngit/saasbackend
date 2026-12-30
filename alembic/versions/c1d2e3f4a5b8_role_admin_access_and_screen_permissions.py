"""roles.admin_access + one permission row per sidebar screen (client points 1229)

1. New column roles.admin_access BOOLEAN NOT NULL DEFAULT false. Every existing role
   reads false, so nothing changes for anyone until an Admin turns it on.
2. Data: for every role, each split-out screen module the role has no row for yet
   (brands, categories, warehouses, vehicles, vehicle_loading, vehicle_closures,
   end_of_day, day_end, day_end_approvals, sales_overview, profit_loss, balance_sheet,
   cash_flow, receivables, purchase_returns, roles, object_fields, appearance, audit_log)
   gets a row copied from the module that gated that screen before (see
   app.core.permissions.LEGACY_SOURCES), so nobody loses a screen. Modules that were
   Admin-only before (roles, object_fields, appearance, audit_log) get an all-false row.
   The one intended loss: Vehicle Closures > Approve is NOT copied from Deliveries >
   Approve for a Delivery Partner role (client point 3).
   Idempotent: a role that already has a row for a module is left alone, so a rerun (or
   a role already saved through the new Roles screen) changes nothing.
3. Data (fix after Sushil's dev check): the web showed Accounts Payable, Supplier Payments
   and Supplier Invoices to every role with Invoices, while their APIs were gated by their
   own modules, which roles like the default Accountant never had. A role WITH an Invoices
   row and WITHOUT a row for one of these three gets that row copied from its Invoices
   flags -- only the actions the module's API checks (INVOICE_COPIES), never one the role
   lacks on Invoices; an existing row is never touched. Roles without Invoices get nothing.
   Receivables keeps its source, Reports: before 1229 its API (/reports/customer-outstanding)
   was gated by Reports, not Invoices, so copying from Reports keeps exactly that access.
   scripts/reapply_invoice_screen_rows.py runs only this step on a database that already
   ran the first version of this revision.

Downgrade drops the column. The added permission rows stay (older code ignores them).

Revision ID: c1d2e3f4a5b8
Revises: a9b0c1d2e3f5
"""

import json
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "c1d2e3f4a5b8"
down_revision: Union[str, None] = "a9b0c1d2e3f5"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

ACTIONS = ("view", "create", "edit", "delete", "approve", "export", "download")
# Frozen copy of app.core.permissions.LEGACY_SOURCES as of this revision.
SOURCES = {
    "brands": "products",
    "categories": "products",
    "warehouses": "inventory",
    "vehicles": "vehicle_stock",
    "vehicle_loading": "vehicle_stock",
    "vehicle_closures": "vehicle_stock",
    "end_of_day": "vehicle_stock",
    "day_end": "deliveries",
    "day_end_approvals": "deliveries",
    "sales_overview": "reports",
    "profit_loss": "reports",
    "balance_sheet": "reports",
    "cash_flow": "reports",
    "receivables": "reports",
    "purchase_returns": "purchases",
}
NO_SOURCE = ("roles", "object_fields", "appearance", "audit_log")
# Screens the web showed with Invoices: module -> the actions its API checks (the only ones
# copied from the role's Invoices row).
INVOICE_COPIES = {
    "accounts_payable": ("view",),
    "supplier_payments": ("view", "create", "approve"),
    "supplier_invoices": ("view", "create", "edit", "approve", "delete"),
}


def _lock_timeout() -> None:
    if op.get_bind().dialect.name == "postgresql":
        op.execute("SET LOCAL lock_timeout = '5s'")


def _has_column() -> bool:
    inspector = sa.inspect(op.get_bind())
    return any(c["name"] == "admin_access" for c in inspector.get_columns("roles"))


def _is_partner(name: str | None, workspace: str | None) -> bool:
    return (workspace or "").strip().lower() == "delivery" or (name or "").strip().lower() == "delivery partner"


def expand(perms: dict, name: str | None, workspace: str | None) -> dict:
    """The role's matrix with every missing screen row filled in (pure; used by the tests)."""
    perms = dict(perms or {})

    def src(module: str, action: str) -> bool:
        row = perms.get(module)
        return bool(row.get(action, False)) if isinstance(row, dict) else False

    for module, source in SOURCES.items():
        if module in perms:
            continue
        row = {a: src(source, a) for a in ACTIONS}
        if module == "vehicle_closures":
            row["approve"] = False if _is_partner(name, workspace) else src("deliveries", "approve")
        perms[module] = row
    for module in NO_SOURCE:
        perms.setdefault(module, {a: False for a in ACTIONS})
    return expand_invoice_screens(perms)


def expand_invoice_screens(perms: dict) -> dict:
    """Step 3 only (pure): Accounts Payable / Supplier Payments / Supplier Invoices rows
    copied from the role's Invoices row where the role has none yet."""
    perms = dict(perms or {})
    invoices = perms.get("invoices")
    if not isinstance(invoices, dict) or not any(bool(v) for v in invoices.values()):
        return perms
    for module, actions in INVOICE_COPIES.items():
        if module in perms:
            continue
        row = {a: (a in actions and bool(invoices.get(a, False))) for a in ACTIONS}
        if any(row.values()):
            perms[module] = row
    return perms


def apply(bind, step=expand) -> int:  # noqa: ANN001
    """Rewrite every role's matrix with `step`; returns how many roles changed."""
    changed = 0
    rows = bind.execute(sa.text("SELECT id, name, workspace, permissions FROM roles")).fetchall()
    for role_id, name, workspace, raw in rows:
        perms = raw if isinstance(raw, dict) else json.loads(raw or "{}")
        new = step(perms, name, workspace) if step is expand else step(perms)
        if new != perms:
            bind.execute(sa.text("UPDATE roles SET permissions = :p WHERE id = :id")
                         .bindparams(sa.bindparam("p", type_=sa.JSON())),
                         {"p": new, "id": role_id})
            changed += 1
    return changed


def upgrade() -> None:
    _lock_timeout()
    if not _has_column():
        op.add_column("roles", sa.Column("admin_access", sa.Boolean(), nullable=False,
                                         server_default=sa.false()))
    apply(op.get_bind())


def downgrade() -> None:
    _lock_timeout()
    if _has_column():
        op.drop_column("roles", "admin_access")
