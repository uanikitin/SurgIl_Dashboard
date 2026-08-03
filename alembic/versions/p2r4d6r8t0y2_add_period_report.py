"""add period_report table for arbitrary period reports

Revision ID: p2r4d6r8t0y2
Revises: m1r2p3o4t5y6
Create Date: 2026-06-18
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op


revision: str = "p2r4d6r8t0y2"
down_revision: Union[str, Sequence[str], None] = "m1r2p3o4t5y6"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "period_report",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column(
            "well_id", sa.Integer(),
            sa.ForeignKey("wells.id", ondelete="CASCADE"),
            nullable=False, index=True,
        ),
        sa.Column("title", sa.String(length=200), nullable=False),
        sa.Column("period_start", sa.Date(), nullable=False),
        sa.Column("period_end", sa.Date(), nullable=False),
        sa.Column(
            "blocks_snapshot", sa.dialects.postgresql.JSONB(),
            nullable=False, server_default=sa.text("'[]'::jsonb"),
        ),
        sa.Column(
            "status", sa.String(length=20),
            nullable=False, server_default=sa.text("'draft'"),
        ),
        sa.Column(
            "created_at", sa.DateTime(),
            nullable=False, server_default=sa.text("CURRENT_TIMESTAMP"),
        ),
        sa.Column(
            "updated_at", sa.DateTime(),
            nullable=False, server_default=sa.text("CURRENT_TIMESTAMP"),
        ),
    )
    op.create_index(
        "ix_period_report_well_period",
        "period_report", ["well_id", "period_start", "period_end"],
    )


def downgrade() -> None:
    op.drop_index("ix_period_report_well_period", table_name="period_report")
    op.drop_table("period_report")
