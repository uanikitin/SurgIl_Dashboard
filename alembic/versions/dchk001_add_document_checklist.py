"""document_checklist: чек-лист оператора — «распечатано» / «подписано» по акту

Отдельная таблица, `documents` НЕ меняется. `Document.status` — состояние
документа в системе (draft/generated/sent/signed); printed/signed здесь —
ручные отметки оператора (в т.ч. про живую подпись на бумаге), с
`Document.status` напрямую не связаны.

Revision ID: dchk001
Revises: wsc004
Create Date: 2026-08-07
"""
from alembic import op
import sqlalchemy as sa


revision = "dchk001"
down_revision = "wsc004"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "document_checklist",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("document_id", sa.Integer(),
                  sa.ForeignKey("documents.id", ondelete="CASCADE"),
                  nullable=False),
        sa.Column("printed", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("printed_at", sa.DateTime(), nullable=True),
        sa.Column("signed", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("signed_at", sa.DateTime(), nullable=True),
        sa.Column("updated_by", sa.Integer(),
                  sa.ForeignKey("dashboard_users.id", ondelete="SET NULL"),
                  nullable=True),
        sa.UniqueConstraint("document_id", name="uq_document_checklist_document_id"),
    )
    op.create_index("ix_document_checklist_document_id", "document_checklist", ["document_id"])


def downgrade() -> None:
    op.drop_index("ix_document_checklist_document_id", table_name="document_checklist")
    op.drop_table("document_checklist")
