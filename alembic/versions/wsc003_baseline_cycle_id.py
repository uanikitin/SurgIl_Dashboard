"""customer_baseline.cycle_id — явная принадлежность baseline циклу

Цикл — независимый контейнер исследования в рамках скважины. Циклов может
быть сколько угодно, они не закрывают друг друга и могут перекрываться по
датам. Поэтому принадлежность определяется ЯВНО (cycle_id), а не по датам.

Существующие baseline-ы остаются с cycle_id = NULL (вне циклов) — привязать
их можно из мастера, кнопкой «Привязать блоки» на шаге 1.

Revision ID: wsc003
Revises: wsc002
Create Date: 2026-08-05
"""
from alembic import op
import sqlalchemy as sa


revision = "wsc003"
down_revision = "wsc002"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "customer_baseline",
        sa.Column(
            "cycle_id", sa.Integer(),
            sa.ForeignKey("well_service_cycle.id", ondelete="SET NULL"),
            nullable=True,
        ),
    )
    op.create_index(
        "ix_customer_baseline_cycle", "customer_baseline", ["cycle_id"],
    )


def downgrade() -> None:
    op.drop_index("ix_customer_baseline_cycle", table_name="customer_baseline")
    op.drop_column("customer_baseline", "cycle_id")
