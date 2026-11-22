"""reviews.ai_raw_text: keep the unedited generated answer for zero-edit metrics

Revision ID: d4e5f6071829
Revises: c1a2b3d4e5f6
Create Date: 2026-11-22 05:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = 'd4e5f6071829'
down_revision: str | Sequence[str] | None = 'c1a2b3d4e5f6'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # Nullable: existing rows simply have no recorded raw text.
    op.add_column('reviews', sa.Column('ai_raw_text', sa.Text(), nullable=True))


def downgrade() -> None:
    op.drop_column('reviews', 'ai_raw_text')
