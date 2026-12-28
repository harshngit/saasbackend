"""demo_requests: landing page "Book a Free Demo" requests, worked by platform staff

Three new, empty tables; nothing existing is changed. The foreign keys to users briefly
lock that table (Postgres), so lock_timeout is 5 s, as in the newest migrations.
  demo_requests          the request (numbered DEMO-YYYY-NNNN), status, assignment
  demo_request_comments  internal notes
  demo_request_events    status / assignment / priority history
Indexes: status, created_at, assigned_to_user_id, email, business_type; unique
request_number.

Downgrade drops the three tables (their rows are lost).

Revision ID: c1d2e3f4a5b6
Revises: 49d0fb5078b8
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "c1d2e3f4a5b6"
down_revision: Union[str, None] = "49d0fb5078b8"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

TABLES = ("demo_request_events", "demo_request_comments", "demo_requests")


def _has(table: str) -> bool:
    return sa.inspect(op.get_bind()).has_table(table)


def _lock_timeout() -> None:
    if op.get_bind().dialect.name == "postgresql":
        op.execute("SET LOCAL lock_timeout = '5s'")


def _user_fk() -> sa.ForeignKey:
    return sa.ForeignKey("users.id", ondelete="SET NULL")


def _ts(name: str, nullable: bool = True) -> sa.Column:
    return sa.Column(name, sa.DateTime(timezone=True), nullable=nullable)


def upgrade() -> None:
    _lock_timeout()
    if not _has("demo_requests"):
        op.create_table(
            "demo_requests",
            sa.Column("id", sa.String(36), primary_key=True),
            sa.Column("request_number", sa.String(30), nullable=False),
            sa.Column("name", sa.String(150), nullable=False),
            sa.Column("phone", sa.String(20), nullable=False),
            sa.Column("email", sa.String(254), nullable=False),
            sa.Column("company_name", sa.String(200), nullable=True),
            sa.Column("business_type", sa.String(50), nullable=True),
            sa.Column("message", sa.Text(), nullable=True),
            sa.Column("status", sa.String(30), nullable=False, server_default="new"),
            sa.Column("priority", sa.String(20), nullable=True),
            sa.Column("source", sa.String(50), nullable=False, server_default="landing_page"),
            sa.Column("assigned_to_user_id", sa.String(36), _user_fk(), nullable=True),
            sa.Column("assigned_by", sa.String(36), _user_fk(), nullable=True),
            _ts("assigned_at"),
            sa.Column("resolution_note", sa.Text(), nullable=True),
            _ts("resolved_at"),
            sa.Column("resolved_by", sa.String(36), _user_fk(), nullable=True),
            _ts("closed_at"),
            sa.Column("ip_address", sa.String(64), nullable=True),
            sa.Column("user_agent", sa.String(500), nullable=True),
            _ts("created_at", nullable=False),
            _ts("updated_at", nullable=False),
            sa.UniqueConstraint("request_number", name="uq_demo_requests_request_number"),
        )
        op.create_index("ix_demo_requests_status", "demo_requests", ["status"])
        op.create_index("ix_demo_requests_created_at", "demo_requests", ["created_at"])
        op.create_index("ix_demo_requests_assigned_to", "demo_requests", ["assigned_to_user_id"])
        op.create_index("ix_demo_requests_email", "demo_requests", ["email"])
        op.create_index("ix_demo_requests_business_type", "demo_requests", ["business_type"])
    if not _has("demo_request_comments"):
        op.create_table(
            "demo_request_comments",
            sa.Column("id", sa.String(36), primary_key=True),
            sa.Column("demo_request_id", sa.String(36),
                      sa.ForeignKey("demo_requests.id", ondelete="CASCADE"), nullable=False),
            sa.Column("author_user_id", sa.String(36), _user_fk(), nullable=True),
            sa.Column("body", sa.Text(), nullable=False),
            _ts("created_at", nullable=False),
        )
        op.create_index("ix_demo_request_comments_demo_request_id", "demo_request_comments", ["demo_request_id"])
    if not _has("demo_request_events"):
        op.create_table(
            "demo_request_events",
            sa.Column("id", sa.String(36), primary_key=True),
            sa.Column("demo_request_id", sa.String(36),
                      sa.ForeignKey("demo_requests.id", ondelete="CASCADE"), nullable=False),
            sa.Column("event_type", sa.String(30), nullable=False),
            sa.Column("from_value", sa.String(100), nullable=True),
            sa.Column("to_value", sa.String(100), nullable=True),
            sa.Column("note", sa.Text(), nullable=True),
            sa.Column("actor_user_id", sa.String(36), _user_fk(), nullable=True),
            _ts("created_at", nullable=False),
        )
        op.create_index("ix_demo_request_events_demo_request_id", "demo_request_events", ["demo_request_id"])


def downgrade() -> None:
    _lock_timeout()
    for table in TABLES:
        if _has(table):
            op.drop_table(table)
