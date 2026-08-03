"""Add performance indexes for flow_segment and customer_report_block

Revision ID: idx001perf
Revises: fa3signatories02
Create Date: 2026-07-03
"""
from typing import Sequence, Union

from alembic import op


revision: str = "idx001perf"
down_revision: Union[str, Sequence[str], None] = "fa3signatories02"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # flow_segment: индекс на (well_id, dt_start) для быстрого поиска сегментов по времени
    op.create_index(
        "ix_flow_segment_well_dt_start",
        "flow_segment",
        ["well_id", "dt_start"],
        unique=False,
    )

    # customer_report_block: индекс на kind для фильтрации по типу блока
    op.create_index(
        "ix_crb_kind",
        "customer_report_block",
        ["kind"],
        unique=False,
    )

    # customer_report_block: составной индекс (well_id, kind) для типичных запросов
    op.create_index(
        "ix_crb_well_kind",
        "customer_report_block",
        ["well_id", "kind"],
        unique=False,
    )


def downgrade() -> None:
    op.drop_index("ix_crb_well_kind", table_name="customer_report_block")
    op.drop_index("ix_crb_kind", table_name="customer_report_block")
    op.drop_index("ix_flow_segment_well_dt_start", table_name="flow_segment")
