"""Collect Payment permission, robust re-grant for Delivery Partner roles (Sushil's dev check)

e5f6a7b8c9d1 added the collect_payment row only when the role had NO row at all, matched the
role only by the exact name "delivery partner" or workspace "delivery", and read only the
canonical "deliveries" key. This revision repeats the grant more robustly and is safe on a
database that already ran e5f6a7b8c9d1 (dev) and on one that runs both now (live):

- A Delivery Partner role is one whose workspace is "delivery", or whose name is "Delivery
  Partner" ignoring case, repeated spaces, "_" and "-" (so "delivery_partner" and
  "Delivery  Partner " match). No other role is touched.
- The source is the role's own Deliveries row ("deliveries", or the legacy alias "delivery").
- collect_payment.view  is set True when Deliveries view   is True;
  collect_payment.create is set True when Deliveries create is True.
  A missing row is created; an empty / partial row is filled. Nothing is ever set False and
  no other action (approve, edit, ...) is given.
- A role whose Deliveries row grants neither view nor create gets nothing.
- Idempotent: a second run changes nothing. Data only, no schema change.

Downgrade does nothing (it never removes a right; e5f6a7b8c9d1's downgrade removes the row).

Revision ID: f6a7b8c9d0e2
Revises: e5f6a7b8c9d1
"""

import json
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "f6a7b8c9d0e2"
down_revision: Union[str, None] = "e5f6a7b8c9d1"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

ACTIONS = ("view", "create", "edit", "delete", "approve", "export", "download")
MODULE = "collect_payment"
SOURCES = ("deliveries", "delivery")            # canonical key first, then the legacy alias
COPIES = {"view": "view", "create": "create"}   # collect_payment action <- deliveries action


def _lock_timeout() -> None:
    if op.get_bind().dialect.name == "postgresql":
        op.execute("SET LOCAL lock_timeout = '5s'")


def _key(text: str | None) -> str:
    return " ".join((text or "").lower().replace("_", " ").replace("-", " ").split())


def is_partner(name: str | None, workspace: str | None) -> bool:
    return _key(workspace) == "delivery" or _key(name) == "delivery partner"


def _source(perms: dict) -> dict:
    """The Deliveries rights, merged over the canonical key and the legacy alias."""
    out = {a: False for a in COPIES.values()}
    for key in SOURCES:
        row = perms.get(key)
        if isinstance(row, dict):
            for a in out:
                out[a] = out[a] or bool(row.get(a, False))
    return out


def expand(perms: dict, name: str | None, workspace: str | None) -> dict:
    """The role's matrix with collect_payment view/create granted where Deliveries has them (pure)."""
    perms = dict(perms or {})
    if not is_partner(name, workspace):
        return perms
    src = _source(perms)
    wanted = {target for target, source in COPIES.items() if src[source]}
    if not wanted:
        return perms
    current = perms.get(MODULE)
    row = {a: bool(current.get(a, False)) for a in ACTIONS} if isinstance(current, dict) else {a: False for a in ACTIONS}
    for action in wanted:
        row[action] = True
    if not isinstance(current, dict) or any(current.get(a) is not row[a] for a in ACTIONS):
        perms[MODULE] = row
    return perms


def _load(raw):  # noqa: ANN001, ANN202
    if isinstance(raw, dict):
        return raw
    try:
        value = json.loads(raw or "{}")
        if isinstance(value, str):          # double-encoded JSON
            value = json.loads(value or "{}")
    except (TypeError, ValueError):
        return None
    return value if isinstance(value, dict) else None


def apply(bind) -> int:  # noqa: ANN001
    changed = 0
    for role_id, name, workspace, raw in bind.execute(
            sa.text("SELECT id, name, workspace, permissions FROM roles")).fetchall():
        perms = _load(raw)
        if perms is None:                   # unreadable matrix: leave it exactly as it is
            continue
        new = expand(perms, name, workspace)
        if new != perms:
            bind.execute(sa.text("UPDATE roles SET permissions = :p WHERE id = :id")
                         .bindparams(sa.bindparam("p", type_=sa.JSON())), {"p": new, "id": role_id})
            changed += 1
    return changed


def upgrade() -> None:
    _lock_timeout()
    apply(op.get_bind())


def downgrade() -> None:
    # Never removes a right: rolling back to e5f6a7b8c9d1 keeps the rows (older code reads them
    # the same way). e5f6a7b8c9d1's own downgrade removes the row from Delivery Partner roles.
    pass
