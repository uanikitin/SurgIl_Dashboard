"""add color column to reagent_catalog

Revision ID: rc001_color
Revises: idx001perf
Create Date: 2026-07-12
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op


revision: str = "rc001_color"
down_revision: Union[str, Sequence[str], None] = "idx001perf"
branch_labels = None
depends_on = None


# Палитра цветов для первичного заполнения
PALETTE = [
    '#3b82f6', '#ef4444', '#16a34a', '#f59e0b', '#8b5cf6',
    '#ec4899', '#0ea5e9', '#22c55e', '#d946ef', '#14b8a6',
]


def upgrade() -> None:
    # Добавляем колонку color (если не существует)
    conn = op.get_bind()
    result = conn.execute(sa.text(
        "SELECT column_name FROM information_schema.columns "
        "WHERE table_name = 'reagent_catalog' AND column_name = 'color'"
    ))
    if not result.fetchone():
        op.add_column(
            "reagent_catalog",
            sa.Column("color", sa.String(length=20), nullable=True),
        )

    # Присваиваем цвета реагентам без цвета (по алфавиту)
    reagents = conn.execute(
        sa.text("SELECT id, name FROM reagent_catalog WHERE color IS NULL ORDER BY name")
    ).fetchall()

    for i, (reagent_id, _) in enumerate(reagents):
        color = PALETTE[i % len(PALETTE)]
        conn.execute(
            sa.text("UPDATE reagent_catalog SET color = :color WHERE id = :id"),
            {"color": color, "id": reagent_id},
        )
    if reagents:
        conn.commit()


def downgrade() -> None:
    op.drop_column("reagent_catalog", "color")
