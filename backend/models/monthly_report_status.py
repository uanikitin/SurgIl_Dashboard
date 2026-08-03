"""Статус помесячных отчётов для контроля документации.

Хранит ручные галочки: отчёт готов / утверждён по каждой скважине,
этапу и месяцу.
"""
from __future__ import annotations

from sqlalchemy import (
    Column, Integer, String, Boolean, UniqueConstraint, Index,
)

from ..db import Base


class MonthlyReportStatus(Base):
    """Статус отчёта за месяц для скважины на этапе."""
    __tablename__ = "monthly_report_status"

    id = Column(Integer, primary_key=True, autoincrement=True)

    well_id = Column(Integer, nullable=False, index=True)
    # "adaptation" | "optimization"
    stage = Column(String(20), nullable=False)
    year = Column(Integer, nullable=False)
    month = Column(Integer, nullable=False)

    # Ручные галочки
    report_ready = Column(Boolean, nullable=False, default=False)
    report_approved = Column(Boolean, nullable=False, default=False)

    __table_args__ = (
        UniqueConstraint("well_id", "stage", "year", "month", name="uq_monthly_report_status"),
        Index("ix_monthly_report_status_well_stage", "well_id", "stage"),
    )

    def __repr__(self) -> str:
        return f"<MonthlyReportStatus well={self.well_id} {self.stage} {self.year}-{self.month:02d}>"
