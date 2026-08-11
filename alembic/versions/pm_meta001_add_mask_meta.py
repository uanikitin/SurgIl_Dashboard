"""Add meta JSONB column to pressure_mask.

Revision ID: pm_meta001
Revises:
Create Date: 2026-08-04
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

revision = 'pm_meta001'
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column('pressure_mask', sa.Column('meta', JSONB, nullable=True))


def downgrade() -> None:
    op.drop_column('pressure_mask', 'meta')
