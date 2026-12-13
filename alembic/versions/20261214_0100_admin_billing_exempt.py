"""admin billing_exempt toggle

Revision ID: 202612140100
Revises: d4e5f6071829
Create Date: 2026-12-14 01:00:00.000000
"""

from collections.abc import Sequence

from alembic import op
import sqlalchemy as sa


revision: str = '202612140100'
down_revision: str | Sequence[str] | None = 'd4e5f6071829'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column('admin_users', sa.Column('billing_exempt', sa.Boolean(), server_default=sa.false(), nullable=False))


def downgrade() -> None:
    op.drop_column('admin_users', 'billing_exempt')
