"""whatsapp_messages: one row per customer WhatsApp bill / receipt sent (or attempted)

NOT LIVE YET. This file sits in alembic/pending/, which Alembic does not scan, so
`alembic upgrade head` does not apply it. To release it, after the database backup: move it
to alembic/versions/ and set down_revision below to the current head (`alembic heads`). If
other pending revisions are released at the same time, chain one after the other.

Until it is released no WhatsApp message is sent at all (whatsapp_service.log_available()
is False), so the app behaves exactly as before. Nothing that computes totals or balances
reads this table.

New, empty table; creating it locks nothing existing (its foreign keys only reference
organizations and sales_orders). Downgrade drops it (only the message history is lost).

Revision ID: w1a2b3c4d5e6
Revises: e7f1a2b3c4d5
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "w1a2b3c4d5e6"
down_revision: Union[str, None] = "e7f1a2b3c4d5"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    if sa.inspect(op.get_bind()).has_table("whatsapp_messages"):
        return  # created earlier by the app's startup create_all
    op.create_table(
        "whatsapp_messages",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("organization_id", sa.String(36), sa.ForeignKey("organizations.id", ondelete="CASCADE"),
                  nullable=False),
        sa.Column("order_id", sa.String(36), sa.ForeignKey("sales_orders.id", ondelete="CASCADE"), nullable=False),
        sa.Column("payment_id", sa.String(36), nullable=True),
        sa.Column("customer_id", sa.String(36), nullable=True),
        sa.Column("kind", sa.String(20), nullable=False),
        sa.Column("trigger", sa.String(20), nullable=False),
        sa.Column("template", sa.String(100), nullable=False),
        sa.Column("to_phone", sa.String(20), nullable=True),
        sa.Column("status", sa.String(20), nullable=False, server_default="queued"),
        sa.Column("error", sa.String(200), nullable=True),
        sa.Column("provider_request_id", sa.String(100), nullable=True),
        sa.Column("document_url", sa.String(500), nullable=True),
        sa.Column("document_name", sa.String(150), nullable=True),
        sa.Column("requested_by", sa.String(36), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("sent_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_index("ix_whatsapp_messages_organization_id", "whatsapp_messages", ["organization_id"])
    op.create_index("ix_whatsapp_messages_payment_id", "whatsapp_messages", ["payment_id"])
    op.create_index("ix_whatsapp_messages_order_kind", "whatsapp_messages", ["order_id", "kind"])


def downgrade() -> None:
    op.drop_table("whatsapp_messages")
