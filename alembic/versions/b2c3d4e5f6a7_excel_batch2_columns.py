"""excel_batch2_columns: new optional columns from the field Excel (Batch 2)

Chain at launch: e7f1a2b3c4d5 -> w1a2b3c4d5e6 -> c3d4e5f6a7b8 -> b2c3d4e5f6a7 (head). Safe to
run twice: each column is added only when missing (and dropped only when present). Waits at
most 5 s for a table lock instead of queueing behind traffic. No model declares these columns
yet; the code that reads and writes them ships later, after the columns exist.

Adds (all NULLABLE, no default, no backfill -> metadata-only in Postgres, no table rewrite):
  leads.expected_budget           NUMERIC(14, 2)
  leads.expected_closing_date     DATE
  sales_orders.priority           VARCHAR(20)   (Low / Normal / High / Urgent; validated in the API)
  deliveries.courier_name         VARCHAR(150)
  deliveries.tracking_number      VARCHAR(100)

Not in this migration, because the columns already exist:
  organizations.tax_configuration (TEXT, accepted by PUT /organizations/settings)
  purchase_invoices.requested_by  (VARCHAR(36)); exposing it as requested_by_id is API code only.

Downgrade drops the five columns (any values typed into them are lost).

Revision ID: b2c3d4e5f6a7
Revises: c3d4e5f6a7b8
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "b2c3d4e5f6a7"
down_revision: Union[str, None] = "c3d4e5f6a7b8"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_COLUMNS = [
    ("leads", sa.Column("expected_budget", sa.Numeric(14, 2), nullable=True)),
    ("leads", sa.Column("expected_closing_date", sa.Date(), nullable=True)),
    ("sales_orders", sa.Column("priority", sa.String(20), nullable=True)),
    ("deliveries", sa.Column("courier_name", sa.String(150), nullable=True)),
    ("deliveries", sa.Column("tracking_number", sa.String(100), nullable=True)),
]


def _existing(table: str) -> set[str]:
    return {c["name"] for c in sa.inspect(op.get_bind()).get_columns(table)}


def upgrade() -> None:
    if op.get_bind().dialect.name == "postgresql":
        op.execute("SET LOCAL lock_timeout = '5s'")  # fail fast instead of queueing behind traffic
    for table, column in _COLUMNS:
        if column.name not in _existing(table):
            op.add_column(table, column)


def downgrade() -> None:
    if op.get_bind().dialect.name == "postgresql":
        op.execute("SET LOCAL lock_timeout = '5s'")
    for table, column in reversed(_COLUMNS):
        if column.name in _existing(table):
            op.drop_column(table, column.name)
