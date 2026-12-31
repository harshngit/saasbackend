"""Collect Payment permission row for existing Delivery Partner roles (client points 1229, item 6)

New permission module "collect_payment" (view, create). New firms get it on the default
Delivery Partner role (app.core.permissions). Existing firms: every Delivery Partner role
(name "Delivery Partner" or workspace "delivery") WITHOUT a collect_payment row gets one
copied from its own Deliveries row -- the row the existing field collection
(POST /deliveries/collections/customer) checks: view <- deliveries.view, create <-
deliveries.create. Nothing else (approve is never given). A role whose Deliveries row grants
neither gets no row. Other roles are not touched: an Admin grants it on the Roles screen.
Idempotent: a role that already has the row is left alone. Data only, no schema change.

Downgrade removes the row from Delivery Partner roles (older code ignores it anyway).

Revision ID: e5f6a7b8c9d1
Revises: d4e5f6a7b8c0
"""

import json
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "e5f6a7b8c9d1"
down_revision: Union[str, None] = "d4e5f6a7b8c0"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

ACTIONS = ("view", "create", "edit", "delete", "approve", "export", "download")
MODULE = "collect_payment"
COPIES = {"view": "view", "create": "create"}   # collect_payment action <- deliveries action


def _lock_timeout() -> None:
    if op.get_bind().dialect.name == "postgresql":
        op.execute("SET LOCAL lock_timeout = '5s'")


def is_partner(name: str | None, workspace: str | None) -> bool:
    return (workspace or "").strip().lower() == "delivery" or (name or "").strip().lower() == "delivery partner"


def expand(perms: dict, name: str | None, workspace: str | None) -> dict:
    """The role's matrix with the collect_payment row added where it applies (pure)."""
    perms = dict(perms or {})
    if MODULE in perms or not is_partner(name, workspace):
        return perms
    deliveries = perms.get("deliveries")
    if not isinstance(deliveries, dict):
        return perms
    row = {a: False for a in ACTIONS}
    for action, source in COPIES.items():
        row[action] = bool(deliveries.get(source, False))
    if any(row.values()):
        perms[MODULE] = row
    return perms


def _rows(bind):  # noqa: ANN001, ANN202
    return bind.execute(sa.text("SELECT id, name, workspace, permissions FROM roles")).fetchall()


def _save(bind, role_id, perms) -> None:  # noqa: ANN001
    bind.execute(sa.text("UPDATE roles SET permissions = :p WHERE id = :id")
                 .bindparams(sa.bindparam("p", type_=sa.JSON())), {"p": perms, "id": role_id})


def apply(bind) -> int:  # noqa: ANN001
    changed = 0
    for role_id, name, workspace, raw in _rows(bind):
        perms = raw if isinstance(raw, dict) else json.loads(raw or "{}")
        new = expand(perms, name, workspace)
        if new != perms:
            _save(bind, role_id, new)
            changed += 1
    return changed


def upgrade() -> None:
    _lock_timeout()
    apply(op.get_bind())


def downgrade() -> None:
    _lock_timeout()
    bind = op.get_bind()
    for role_id, name, workspace, raw in _rows(bind):
        perms = raw if isinstance(raw, dict) else json.loads(raw or "{}")
        if is_partner(name, workspace) and MODULE in perms:
            perms = dict(perms)
            perms.pop(MODULE)
            _save(bind, role_id, perms)
