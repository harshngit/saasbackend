"""vehicle_loading_closures: closure submissions of a vehicle run, approved by Admin / Accountant

One new, empty table; nothing existing is changed. vehicle_loadings.status (String(20))
gains the value "pending_approval" without a schema change; existing "active" and
"closed" runs are untouched. The foreign keys briefly lock vehicle_loadings, users and
organizations (Postgres), so lock_timeout is 5 s, as in the newest migrations.

Indexes: loading_id, organization_id, (organization_id, status).
Downgrade drops the table (its rows are lost). A run left in "pending_approval" would then
need its status set back to "active" by hand.

Revision ID: e7f8a9b0c1d2
Revises: c1d2e3f4a5b6
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "e7f8a9b0c1d2"
down_revision: Union[str, None] = "c1d2e3f4a5b6"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

TABLE = "vehicle_loading_closures"


def _has(table: str) -> bool:
    return sa.inspect(op.get_bind()).has_table(table)


def _lock_timeout() -> None:
    if op.get_bind().dialect.name == "postgresql":
        op.execute("SET LOCAL lock_timeout = '5s'")


def _user_fk() -> sa.ForeignKey:
    return sa.ForeignKey("users.id", ondelete="SET NULL")


def upgrade() -> None:
    _lock_timeout()
    if _has(TABLE):
        return
    op.create_table(
        TABLE,
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("organization_id", sa.String(36),
                  sa.ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False),
        sa.Column("loading_id", sa.String(36),
                  sa.ForeignKey("vehicle_loadings.id", ondelete="CASCADE"), nullable=False),
        sa.Column("status", sa.String(20), nullable=False, server_default="pending_approval"),
        sa.Column("items", sa.JSON(), nullable=False),
        sa.Column("note", sa.String(500), nullable=True),
        sa.Column("submitted_by_id", sa.String(36), _user_fk(), nullable=True),
        sa.Column("submitted_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("reviewed_by_id", sa.String(36), _user_fk(), nullable=True),
        sa.Column("reviewed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("review_note", sa.String(500), nullable=True),
        sa.Column("rejection_reason", sa.String(500), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_vehicle_loading_closures_loading_id", TABLE, ["loading_id"])
    op.create_index("ix_vehicle_loading_closures_organization_id", TABLE, ["organization_id"])
    op.create_index("ix_vehicle_loading_closures_org_status", TABLE, ["organization_id", "status"])


def downgrade() -> None:
    _lock_timeout()
    if _has(TABLE):
        op.drop_table(TABLE)
