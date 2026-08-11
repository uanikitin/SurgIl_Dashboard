"""ORM-модель `well_service_cycle` — цикл обслуживания скважины.

Скважину обслуживают заходами: поработали в 2024-2025, прекратили, вернулись
в 2026. Каждый заход — свой полный набор глав (Наблюдение, Заказчик, Адаптация,
Периоды) со своими блоками и своим Наблюдением как точкой отсчёта.

Блоки привязаны через `params.cycle_id` (JSONB) — так же, как глава
«Отчёт за период» уже привязана через `params.period_report_id`.
"""
from __future__ import annotations

from sqlalchemy import (
    Column, Date, DateTime, ForeignKey, Index, Integer, String, Text,
)
from sqlalchemy.sql import func

from ..db import Base


class WellServiceCycle(Base):
    __tablename__ = "well_service_cycle"

    id = Column(Integer, primary_key=True, autoincrement=True)
    well_id = Column(Integer, ForeignKey("wells.id"), nullable=False, index=True)

    # Наблюдение, открывающее цикл: оно задаёт метрики, с которыми
    # сравниваются Адаптация и Периоды этого цикла.
    baseline_id = Column(
        Integer, ForeignKey("customer_baseline.id", ondelete="SET NULL"),
        nullable=True, index=True,
    )

    title = Column(String(200), nullable=False)  # "Цикл 2026"

    # Дата установки оборудования — начало цикла с точки зрения оператора
    equipment_installed_at = Column(Date, nullable=True)
    date_from = Column(Date, nullable=True)
    date_to = Column(Date, nullable=True)  # NULL = цикл продолжается

    comment = Column(Text, nullable=True)

    created_at = Column(
        DateTime(timezone=False), nullable=False, server_default=func.now(),
    )
    updated_at = Column(
        DateTime(timezone=False), nullable=False,
        server_default=func.now(), onupdate=func.now(),
    )

    __table_args__ = (
        Index("ix_wsc_well_from", "well_id", "date_from"),
    )

    def __repr__(self) -> str:
        return f"<WellServiceCycle id={self.id} well={self.well_id} {self.title!r}>"
