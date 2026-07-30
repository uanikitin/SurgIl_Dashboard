"""add segment_override table

Revision ID: so001_segment
Revises: rc001_color
Create Date: 2026-07-20
"""
from alembic import op
import sqlalchemy as sa

revision = 'so001_segment'
down_revision = 'rc001_color'
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        'segment_override',
        sa.Column('id', sa.Integer(), primary_key=True, index=True),
        sa.Column('well_id', sa.Integer(), sa.ForeignKey('wells.id'), nullable=False, index=True),
        sa.Column('date_from', sa.Date(), nullable=False),
        sa.Column('date_to', sa.Date(), nullable=False),
        sa.Column('added_changepoints', sa.JSON(), server_default='[]'),
        sa.Column('removed_changepoints', sa.JSON(), server_default='[]'),
        sa.Column('created_at', sa.DateTime(), server_default=sa.func.now()),
        sa.Column('updated_at', sa.DateTime(), server_default=sa.func.now(), onupdate=sa.func.now()),
    )
    # Уникальный ключ: одна запись на well+period
    op.create_index('ix_segment_override_unique', 'segment_override',
                    ['well_id', 'date_from', 'date_to'], unique=True)


def downgrade():
    op.drop_index('ix_segment_override_unique', table_name='segment_override')
    op.drop_table('segment_override')
