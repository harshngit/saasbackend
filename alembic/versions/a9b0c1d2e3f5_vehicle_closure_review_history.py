"""vehicle_loading_closures.review_history: one reconciliation record per run

One new nullable JSON column; nothing existing is changed and no row is rewritten.
A resubmission after a reject now reuses the run's closure row and first copies the
rejected submission (items, note, reviewer, reason) into this column. Existing rows
read as NULL = no history. lock_timeout 5 s, as in the newest migrations.

Downgrade drops the column (the history it holds is lost; the rows themselves stay).

Revision ID: a9b0c1d2e3f5
Revises: e7f8a9b0c1d2
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "a9b0c1d2e3f5"
down_revision: Union[str, None] = "e7f8a9b0c1d2"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

TABLE = "vehicle_loading_closures"
COLUMN = "review_history"


def _has_column() -> bool:
    inspector = sa.inspect(op.get_bind())
    if not inspector.has_table(TABLE):
        return False
    return any(c["name"] == COLUMN for c in inspector.get_columns(TABLE))


def _lock_timeout() -> None:
    if op.get_bind().dialect.name == "postgresql":
        op.execute("SET LOCAL lock_timeout = '5s'")


def upgrade() -> None:
    _lock_timeout()
    if _has_column():
        return  # already added (e.g. by the app's startup column check)
    op.add_column(TABLE, sa.Column(COLUMN, sa.JSON(), nullable=True))


def downgrade() -> None:
    _lock_timeout()
    if _has_column():
        op.drop_column(TABLE, COLUMN)
