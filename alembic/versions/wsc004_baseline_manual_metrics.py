"""customer_baseline: purge_count + is_manual — ручной ввод показателей Наблюдения

Для архивных скважин, где данные манометров утеряны, оператор вводит
показатели этапа «Наблюдение» вручную. Все нужные метрики в таблице уже есть,
не хватало только количества продувок и признака «введено вручную».

is_manual = true означает: значения введены оператором, а не измерены.
Отсутствующие метрики остаются NULL («неизвестно») и НЕ подставляются нулём.

ТЗ: docs/tz/TZ_manual_observation_metrics.md

Revision ID: wsc004
Revises: wsc003
Create Date: 2026-08-06
"""
from alembic import op
import sqlalchemy as sa


revision = "wsc004"
down_revision = "wsc003"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "customer_baseline",
        sa.Column("purge_count", sa.Integer(), nullable=True),
    )
    op.add_column(
        "customer_baseline",
        sa.Column(
            "is_manual", sa.Boolean(), nullable=False,
            server_default=sa.text("false"),
        ),
    )


def downgrade() -> None:
    op.drop_column("customer_baseline", "is_manual")
    op.drop_column("customer_baseline", "purge_count")
