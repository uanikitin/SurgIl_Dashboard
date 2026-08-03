"""add monthly_report_status table

Revision ID: mrs001
Revises: eff001
Create Date: 2026-08-01
"""
from alembic import op
import sqlalchemy as sa


revision = "mrs001"
down_revision = "eff001"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "monthly_report_status",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("well_id", sa.Integer(), nullable=False),
        sa.Column("stage", sa.String(20), nullable=False),
        sa.Column("year", sa.Integer(), nullable=False),
        sa.Column("month", sa.Integer(), nullable=False),
        sa.Column("report_ready", sa.Boolean(), nullable=False, server_default="false"),
        sa.Column("report_approved", sa.Boolean(), nullable=False, server_default="false"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("well_id", "stage", "year", "month", name="uq_monthly_report_status"),
    )
    op.create_index("ix_monthly_report_status_well_id", "monthly_report_status", ["well_id"])
    op.create_index("ix_monthly_report_status_well_stage", "monthly_report_status", ["well_id", "stage"])


def downgrade():
    op.drop_index("ix_monthly_report_status_well_stage", table_name="monthly_report_status")
    op.drop_index("ix_monthly_report_status_well_id", table_name="monthly_report_status")
    op.drop_table("monthly_report_status")
