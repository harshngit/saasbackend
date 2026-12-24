"""legal_pages_cms: Super Admin editable Help & Legal pages

1. legal_pages: one row per public page (slug is one of help-faq, privacy-policy,
   terms-of-service, subscription-refund-policy, acceptable-use-policy, contact-support;
   the whitelist is enforced in app.services.legal_page_service). Plain-text JSON content,
   version counter, who saved it last.
   ix_legal_pages_slug: UNIQUE index on slug.
2. legal_page_versions: every saved state of a page (history / audit).
   ix_legal_page_versions_page_version: UNIQUE index on (page_id, version), so two concurrent
   saves can never both become the same version.

Only creates two NEW tables: no existing table is rewritten and no data is touched. The foreign
keys to users take a brief SHARE ROW EXCLUSIVE lock on users while the table is created; the
lock_timeout below makes that give up after 5s instead of queueing behind traffic.

No rows are inserted: the backend never ships legal wording (see scripts/seed_legal_pages.py).

Safe to run twice: each table and index is created only when missing (the startup create_all
step may already have created them on a local database).

Downgrade drops these two tables only (and with them any page text saved through the CMS).

Revision ID: a9b0c1d2e3f4
Revises: f6a7b8c9d0e1
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "a9b0c1d2e3f4"
down_revision: Union[str, None] = "f6a7b8c9d0e1"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_PAGES = "legal_pages"
_VERSIONS = "legal_page_versions"
_SLUG_INDEX = "ix_legal_pages_slug"
_VERSION_INDEX = "ix_legal_page_versions_page_version"


def _has_table(table: str) -> bool:
    return sa.inspect(op.get_bind()).has_table(table)


def _indexes(table: str) -> set[str]:
    return {ix["name"] for ix in sa.inspect(op.get_bind()).get_indexes(table)}


def upgrade() -> None:
    if op.get_bind().dialect.name == "postgresql":
        op.execute("SET LOCAL lock_timeout = '5s'")

    if not _has_table(_PAGES):
        op.create_table(
            _PAGES,
            sa.Column("id", sa.String(36), primary_key=True),
            sa.Column("slug", sa.String(64), nullable=False),
            sa.Column("title", sa.String(200), nullable=False),
            sa.Column("content", sa.JSON(), nullable=False),
            sa.Column("version", sa.Integer(), nullable=False),
            sa.Column("updated_by", sa.String(36), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        )
    if _SLUG_INDEX not in _indexes(_PAGES):
        op.create_index(_SLUG_INDEX, _PAGES, ["slug"], unique=True)

    if not _has_table(_VERSIONS):
        op.create_table(
            _VERSIONS,
            sa.Column("id", sa.String(36), primary_key=True),
            sa.Column("page_id", sa.String(36), sa.ForeignKey("legal_pages.id", ondelete="CASCADE"), nullable=False),
            sa.Column("version", sa.Integer(), nullable=False),
            sa.Column("title", sa.String(200), nullable=False),
            sa.Column("content", sa.JSON(), nullable=False),
            sa.Column("edited_by", sa.String(36), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
            sa.Column("edited_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("note", sa.String(500), nullable=True),
        )
    if _VERSION_INDEX not in _indexes(_VERSIONS):
        op.create_index(_VERSION_INDEX, _VERSIONS, ["page_id", "version"], unique=True)


def downgrade() -> None:
    if op.get_bind().dialect.name == "postgresql":
        op.execute("SET LOCAL lock_timeout = '5s'")
    # Only these two tables; dropping a table also drops its own indexes.
    if _has_table(_VERSIONS):
        op.drop_table(_VERSIONS)
    if _has_table(_PAGES):
        op.drop_table(_PAGES)
