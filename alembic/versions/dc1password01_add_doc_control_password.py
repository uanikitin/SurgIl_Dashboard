"""add dashboard_users.doc_control_password_hash (персональный второй пароль /doc-control)

Revision ID: dc1password01
Revises: idx001perf
Create Date: 2026-07-18
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op


revision: str = "dc1password01"
down_revision: Union[str, Sequence[str], None] = "idx001perf"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "dashboard_users",
        sa.Column("doc_control_password_hash", sa.String(length=255), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("dashboard_users", "doc_control_password_hash")
