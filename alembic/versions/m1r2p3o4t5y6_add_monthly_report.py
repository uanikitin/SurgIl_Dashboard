"""add monthly_report table for monthly effectiveness reports

Revision ID: m1r2p3o4t5y6
Revises: f7e8d9c0b1a2
Create Date: 2026-06-17
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op


revision: str = "m1r2p3o4t5y6"
down_revision: Union[str, Sequence[str], None] = "f7e8d9c0b1a2"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "monthly_report",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column(
            "well_id", sa.Integer(),
            sa.ForeignKey("wells.id", ondelete="CASCADE"),
            nullable=False, index=True,
        ),
        sa.Column("period_from", sa.Date(), nullable=False),
        sa.Column("period_to", sa.Date(), nullable=False),
        sa.Column("period_label", sa.String(length=50), nullable=True),
        sa.Column("title", sa.String(length=255), nullable=True),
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
        sa.Column("created_by", sa.String(length=100), nullable=True),
        sa.Column(
            "data_snapshot", sa.dialects.postgresql.JSONB(),
            nullable=False, server_default=sa.text("'{}'::jsonb"),
        ),
        sa.CheckConstraint(
            "status IN ('draft','published')",
            name="ck_monthly_report_status",
        ),
    )
    op.create_index(
        "ix_monthly_report_well_period",
        "monthly_report", ["well_id", "period_from", "period_to"],
        unique=True,
    )
    op.create_index(
        "ix_monthly_report_well_status",
        "monthly_report", ["well_id", "status"],
    )


def downgrade() -> None:
    op.drop_index("ix_monthly_report_well_status", table_name="monthly_report")
    op.drop_index("ix_monthly_report_well_period", table_name="monthly_report")
    op.drop_table("monthly_report")
