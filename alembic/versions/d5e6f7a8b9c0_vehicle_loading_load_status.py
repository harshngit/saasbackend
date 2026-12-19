"""vehicle_loading_load_status: draft / pending / confirmed on vehicle loading sessions

Adds vehicle_loadings.load_status VARCHAR(20) NOT NULL DEFAULT 'confirmed'.

A constant default makes this metadata-only in Postgres 11+ (no table rewrite). Every
existing session reads as 'confirmed', so nothing open today is blocked at end of day.
New sessions are written as 'draft' by the API.

Safe to run twice: the column is added only when missing (and dropped only when present).
Waits at most 5 s for a table lock instead of queueing behind traffic.

Revision ID: d5e6f7a8b9c0
Revises: b2c3d4e5f6a7
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "d5e6f7a8b9c0"
down_revision: Union[str, None] = "b2c3d4e5f6a7"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_TABLE = "vehicle_loadings"
_COLUMN = "load_status"


def _exists() -> bool:
    return _COLUMN in {c["name"] for c in sa.inspect(op.get_bind()).get_columns(_TABLE)}


def upgrade() -> None:
    if op.get_bind().dialect.name == "postgresql":
        op.execute("SET LOCAL lock_timeout = '5s'")
    if not _exists():
        op.add_column(
            _TABLE,
            sa.Column(_COLUMN, sa.String(20), nullable=False, server_default="confirmed"),
        )


def downgrade() -> None:
    if op.get_bind().dialect.name == "postgresql":
        op.execute("SET LOCAL lock_timeout = '5s'")
    if _exists():
        op.drop_column(_TABLE, _COLUMN)
