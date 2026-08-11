"""Материализованный суточный расчёт дополнительной добычи газа.

Одна строка = одни сутки одной скважины в периоде обслуживания
(Адаптация/Оптимизация). Заполняется явным пересчётом
(`daily_production_service.rebuild_daily_production`), НЕ на каждый
запрос страницы — см. модульный docstring сервиса.
"""
from __future__ import annotations

from sqlalchemy import (
    Column, Date, DateTime, Float, ForeignKey, Integer, String,
    UniqueConstraint,
)
from sqlalchemy.sql import func

from ..db import Base


class DailyProduction(Base):
    __tablename__ = "daily_production"

    id = Column(Integer, primary_key=True)
    well_id = Column(
        Integer, ForeignKey("wells.id", ondelete="CASCADE"),
        nullable=False, index=True,
    )
    prod_date = Column(Date, nullable=False)
    stage = Column(String(32), nullable=False)  # 'Адаптация' | 'Оптимизация'

    q_fact = Column(Float, nullable=True)  # тыс.м³/сут, факт (после масок)
    q_base = Column(Float, nullable=True)  # тыс.м³/сут, базовый дебит
    extra = Column(Float, nullable=True)   # тыс.м³ за сутки, max(0, q_fact-q_base)

    computed_at = Column(DateTime, nullable=False, server_default=func.now())

    __table_args__ = (
        UniqueConstraint("well_id", "prod_date", name="uq_daily_production_well_date"),
    )

    def __repr__(self) -> str:
        return (
            f"<DailyProduction well_id={self.well_id} date={self.prod_date} "
            f"stage={self.stage!r} extra={self.extra}>"
        )
