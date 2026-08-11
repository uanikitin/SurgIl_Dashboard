"""daily_production: материализованный суточный расчёт доп. добычи

Заменяет медленный "на лету" пересчёт (compute_general_analysis на каждую
пару скважина×месяц) материализованной таблицей — заполняется явным
пересчётом (кнопка/скрипт), страница /extra-production только читает.

Одна строка = одни сутки одной скважины в периоде Адаптация/Оптимизация:
  q_fact  — фактический среднесуточный дебит (тыс.м³/сут), по данным
            датчиков после масок (см. daily_production_service.py)
  q_base  — базовый дебит скважины на момент пересчёта (тыс.м³/сут)
  extra   — max(0, q_fact - q_base), тыс.м³ за сутки

Revision ID: dpr001
Revises: dchk001
Create Date: 2026-08-10
"""
from alembic import op
import sqlalchemy as sa


revision = "dpr001"
down_revision = "dchk001"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "daily_production",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("well_id", sa.Integer(),
                  sa.ForeignKey("wells.id", ondelete="CASCADE"),
                  nullable=False),
        sa.Column("prod_date", sa.Date(), nullable=False),
        sa.Column("stage", sa.String(32), nullable=False),
        sa.Column("q_fact", sa.Float(), nullable=True),
        sa.Column("q_base", sa.Float(), nullable=True),
        sa.Column("extra", sa.Float(), nullable=True),
        sa.Column("computed_at", sa.DateTime(), nullable=False,
                  server_default=sa.text("now()")),
    )
    op.create_index(
        "uq_daily_production_well_date", "daily_production",
        ["well_id", "prod_date"], unique=True,
    )
    op.create_index(
        "ix_daily_production_prod_date", "daily_production", ["prod_date"],
    )


def downgrade() -> None:
    op.drop_index("ix_daily_production_prod_date", table_name="daily_production")
    op.drop_index("uq_daily_production_well_date", table_name="daily_production")
    op.drop_table("daily_production")
