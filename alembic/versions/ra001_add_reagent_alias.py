"""add reagent_alias table

Справочник полевых написаний реагентов: имя из журнала работ → позиция каталога.
Нужен для импорта исторических данных (Excel «Сургил Сводка работ»),
где один продукт записывался несколькими способами.

Revision ID: ra001
Revises: dc1password01
Create Date: 2026-08-01
"""
from alembic import op
import sqlalchemy as sa


revision = "ra001"
down_revision = "dc1password01"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "reagent_alias",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("alias", sa.Text(), nullable=False),
        sa.Column("reagent_id", sa.Integer(), nullable=False),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("alias"),
        sa.ForeignKeyConstraint(["reagent_id"], ["reagent_catalog.id"], ondelete="CASCADE"),
    )


def downgrade():
    op.drop_table("reagent_alias")
