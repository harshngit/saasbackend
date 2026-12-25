"""merge idempotency keys and legal pages

Revision ID: 49d0fb5078b8
Revises: f8a9b0c1d2e3, a9b0c1d2e3f4
Create Date: 2026-12-25 14:49:17.433478

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = '49d0fb5078b8'
down_revision: Union[str, Sequence[str], None] = ('f8a9b0c1d2e3', 'a9b0c1d2e3f4')
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    pass


def downgrade() -> None:
    """Downgrade schema."""
    pass
