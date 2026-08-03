"""add well effectiveness columns

Revision ID: eff001
Revises:
Create Date: 2026-08-01
"""
from alembic import op
import sqlalchemy as sa


revision = "eff001"
down_revision = None
branch_labels = None
depends_on = None


def _column_exists(table, column):
    """Check if column exists (PostgreSQL)."""
    conn = op.get_bind()
    result = conn.execute(sa.text(
        "SELECT 1 FROM information_schema.columns "
        "WHERE table_name = :table AND column_name = :column"
    ), {"table": table, "column": column})
    return result.fetchone() is not None


def upgrade():
    # effectiveness_status: null | "observation_only" | "ineffective"
    if not _column_exists("wells", "effectiveness_status"):
        op.add_column(
            "wells",
            sa.Column("effectiveness_status", sa.String(32), nullable=True),
        )
    if not _column_exists("wells", "effectiveness_note"):
        op.add_column(
            "wells",
            sa.Column("effectiveness_note", sa.Text(), nullable=True),
        )
    # Ручные галочки для отчётов (doc-control)
    if not _column_exists("wells", "has_report"):
        op.add_column(
            "wells",
            sa.Column("has_report", sa.Boolean(), nullable=False, server_default="false"),
        )
    if not _column_exists("wells", "report_approved"):
        op.add_column(
            "wells",
            sa.Column("report_approved", sa.Boolean(), nullable=False, server_default="false"),
        )


def downgrade():
    op.drop_column("wells", "report_approved")
    op.drop_column("wells", "has_report")
    op.drop_column("wells", "effectiveness_note")
    op.drop_column("wells", "effectiveness_status")
