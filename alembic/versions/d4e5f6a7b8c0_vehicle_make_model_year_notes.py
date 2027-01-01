"""vehicles.make / model / year / notes: optional descriptive fields

Four new nullable columns on vehicles (make VARCHAR(100), model VARCHAR(100), year INTEGER,
notes TEXT). Additive only: no existing row is rewritten (they read NULL). Safe to run twice:
each column is added only when missing. lock_timeout 5 s on Postgres, as in the newest
migrations. Downgrade drops the four columns (their values are lost; the rows stay).

Revision ID: d4e5f6a7b8c0
Revises: c1d2e3f4a5b8
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "d4e5f6a7b8c0"
down_revision: Union[str, None] = "c1d2e3f4a5b8"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

TABLE = "vehicles"
COLUMNS = (
    ("make", sa.String(100)),
    ("model", sa.String(100)),
    ("year", sa.Integer()),
    ("notes", sa.Text()),
)


def _existing() -> set[str]:
    inspector = sa.inspect(op.get_bind())
    if not inspector.has_table(TABLE):
        return set()
    return {c["name"] for c in inspector.get_columns(TABLE)}


def _lock_timeout() -> None:
    if op.get_bind().dialect.name == "postgresql":
        op.execute("SET LOCAL lock_timeout = '5s'")


def upgrade() -> None:
    _lock_timeout()
    have = _existing()
    for name, type_ in COLUMNS:
        if name not in have:
            op.add_column(TABLE, sa.Column(name, type_, nullable=True))


def downgrade() -> None:
    _lock_timeout()
    have = _existing()
    for name, _ in reversed(COLUMNS):
        if name in have:
            op.drop_column(TABLE, name)
