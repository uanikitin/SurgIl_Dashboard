"""add doc_control_monthly_note

Помесячные пометки оператора на вкладке «Работы по месяцам» страницы
/doc-control: оценка эффективности работ и свободный комментарий.
ТЗ: docs/tz/TZ_monthly_works_tab.md §3.

Миграция написана ВРУЧНУЮ (autogenerate в проекте запрещён — роняет таблицы).
Изменение строго добавляющее: создаётся одна новая таблица, существующие
не затрагиваются.

Revision ID: dcmn001
Revises: ra001
Create Date: 2026-08-03
"""
from alembic import op
import sqlalchemy as sa

revision = "dcmn001"
down_revision = "ra001"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "doc_control_monthly_note",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("well_id", sa.Integer(),
                  sa.ForeignKey("wells.id", ondelete="CASCADE"), nullable=False),
        sa.Column("year", sa.Integer(), nullable=False),
        sa.Column("month", sa.Integer(), nullable=False),
        # effective / ineffective / unclear / NULL — диапазон проверяется в API,
        # без CheckConstraint (как у period_report.status).
        sa.Column("effectiveness_mark", sa.String(length=20), nullable=True),
        sa.Column("comment", sa.Text(), nullable=True),
        sa.Column("author_user_id", sa.Integer(),
                  sa.ForeignKey("dashboard_users.id", ondelete="SET NULL"),
                  nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False,
                  server_default=sa.text("now()")),
        sa.Column("updated_at", sa.DateTime(), nullable=False,
                  server_default=sa.text("now()")),
        sa.UniqueConstraint("well_id", "year", "month",
                            name="uq_dcmn_well_year_month"),
    )
    # «Все пометки за месяц» — основной запрос вкладки и выгрузки.
    op.create_index("ix_dcmn_year_month", "doc_control_monthly_note",
                    ["year", "month"])


def downgrade() -> None:
    op.drop_index("ix_dcmn_year_month", table_name="doc_control_monthly_note")
    op.drop_table("doc_control_monthly_note")
