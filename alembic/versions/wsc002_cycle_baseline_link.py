"""well_service_cycle.baseline_id — цикл открывается Наблюдением

Наблюдение (customer_baseline с source='observation') — точка отсчёта цикла:
оно задаёт метрики, с которыми сравниваются Адаптация и Периоды. Утверждение
Наблюдения открывает цикл.

Revision ID: wsc002
Revises: wsc001
Create Date: 2026-08-04
"""
from alembic import op
import sqlalchemy as sa


revision = "wsc002"
down_revision = "wsc001"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "well_service_cycle",
        sa.Column(
            "baseline_id", sa.Integer(),
            sa.ForeignKey("customer_baseline.id", ondelete="SET NULL"),
            nullable=True,
        ),
    )
    op.create_index(
        "ix_wsc_baseline", "well_service_cycle", ["baseline_id"],
    )


def downgrade() -> None:
    op.drop_index("ix_wsc_baseline", table_name="well_service_cycle")
    op.drop_column("well_service_cycle", "baseline_id")
