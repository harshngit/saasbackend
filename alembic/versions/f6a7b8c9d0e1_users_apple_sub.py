"""users_apple_sub: Sign in with Apple (POST /auth/apple)

1. users.apple_sub VARCHAR(255) NULL: the Apple `sub` of a linked user.
2. oauth_registration_tickets.provider VARCHAR(20) NOT NULL DEFAULT 'google': which provider
   verified a pending registration, so completing an Apple registration sets apple_sub and
   never google_id.
3. ix_users_apple_sub: UNIQUE index on users.apple_sub (one Apple ID = one user; NULLs are
   allowed many times).

Safe and quick on a large table:
- Adding a nullable column, or one with a constant default, is metadata-only in Postgres 11+
  (no table rewrite). The env sets lock_timeout, so it never queues behind traffic for long.
- On Postgres the index is built CONCURRENTLY, outside the transaction, so writes to users
  keep going while it builds. An earlier interrupted build leaves an INVALID index: that is
  dropped and built again. Every value is NULL, so there can be no duplicate to fail on.

Safe to run twice: each column and the index are added only when missing. The startup
auto_add_missing_columns step may already have added the columns (it never adds indexes).

Revision ID: f6a7b8c9d0e1
Revises: d5e6f7a8b9c0
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "f6a7b8c9d0e1"
down_revision: Union[str, None] = "d5e6f7a8b9c0"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_USERS = "users"
_TICKETS = "oauth_registration_tickets"
_INDEX = "ix_users_apple_sub"


def _columns(table: str) -> set[str]:
    return {c["name"] for c in sa.inspect(op.get_bind()).get_columns(table)}


def _has_table(table: str) -> bool:
    return sa.inspect(op.get_bind()).has_table(table)


def _indexes(table: str) -> set[str]:
    return {ix["name"] for ix in sa.inspect(op.get_bind()).get_indexes(table)}


def _invalid_on_postgres(name: str) -> bool:
    row = op.get_bind().execute(
        sa.text("SELECT NOT i.indisvalid FROM pg_index i JOIN pg_class c ON c.oid = i.indexrelid "
                "WHERE c.relname = :name"),
        {"name": name},
    ).first()
    return bool(row and row[0])


def upgrade() -> None:
    if op.get_bind().dialect.name == "postgresql":
        op.execute("SET LOCAL lock_timeout = '5s'")
    postgres = op.get_bind().dialect.name == "postgresql"

    if "apple_sub" not in _columns(_USERS):
        op.add_column(_USERS, sa.Column("apple_sub", sa.String(255), nullable=True))
    if _has_table(_TICKETS) and "provider" not in _columns(_TICKETS):
        op.add_column(
            _TICKETS,
            sa.Column("provider", sa.String(20), nullable=False, server_default="google"),
        )

    if postgres:
        if _INDEX in _indexes(_USERS) and not _invalid_on_postgres(_INDEX):
            return
        with op.get_context().autocommit_block():
            op.execute(sa.text(f'DROP INDEX CONCURRENTLY IF EXISTS "{_INDEX}"'))
            op.create_index(_INDEX, _USERS, ["apple_sub"], unique=True, postgresql_concurrently=True)
    elif _INDEX not in _indexes(_USERS):
        op.create_index(_INDEX, _USERS, ["apple_sub"], unique=True)


def downgrade() -> None:
    if op.get_bind().dialect.name == "postgresql":
        op.execute("SET LOCAL lock_timeout = '5s'")
    postgres = op.get_bind().dialect.name == "postgresql"
    if _INDEX in _indexes(_USERS):
        if postgres:
            with op.get_context().autocommit_block():
                op.drop_index(_INDEX, table_name=_USERS, postgresql_concurrently=True)
        else:
            op.drop_index(_INDEX, table_name=_USERS)
    if _has_table(_TICKETS) and "provider" in _columns(_TICKETS):
        op.drop_column(_TICKETS, "provider")
    if "apple_sub" in _columns(_USERS):
        op.drop_column(_USERS, "apple_sub")
