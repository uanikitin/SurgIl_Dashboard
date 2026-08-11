"""well_service_cycle — циклы обслуживания скважины

Скважину обслуживают заходами: поработали в 2024-2025, прекратили, вернулись
в 2026. Каждый заход — свой полный набор глав (Наблюдение, Заказчик, Адаптация,
Периоды) со своими блоками. Раньше блоки лежали плоско по well_id и разделялись
сравнением дат в params — хрупко (см. HANDOFF 2026-08-04, блок-призрак 1396).

Привязка блоков — через params.cycle_id (JSONB, миграции блоков не требует),
ровно как уже работает params.period_report_id для главы «Отчёт за период».

Revision ID: wsc001
Revises: dcmn001
Create Date: 2026-08-04
"""
from alembic import op
import sqlalchemy as sa


revision = "wsc001"
down_revision = "dcmn001"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "well_service_cycle",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("well_id", sa.Integer(), sa.ForeignKey("wells.id"), nullable=False),
        sa.Column("title", sa.String(200), nullable=False),
        # Дата установки оборудования — начало цикла с точки зрения оператора
        sa.Column("equipment_installed_at", sa.Date(), nullable=True),
        sa.Column("date_from", sa.Date(), nullable=True),
        sa.Column("date_to", sa.Date(), nullable=True),
        sa.Column("comment", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=False),
                  nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=False),
                  nullable=False, server_default=sa.func.now()),
    )
    op.create_index(
        "ix_wsc_well_from", "well_service_cycle", ["well_id", "date_from"],
    )

    # Глава «Отчёт за период» хранится отдельной таблицей — ей тоже нужен цикл.
    op.add_column(
        "period_report",
        sa.Column("cycle_id", sa.Integer(), sa.ForeignKey("well_service_cycle.id"),
                  nullable=True),
    )


def downgrade() -> None:
    op.drop_column("period_report", "cycle_id")
    op.drop_index("ix_wsc_well_from", table_name="well_service_cycle")
    op.drop_table("well_service_cycle")
