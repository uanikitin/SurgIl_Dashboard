"""ORM-модель `doc_control_monthly_note` — помесячные пометки оператора.

Вкладка «Работы по месяцам» страницы /doc-control: оценка эффективности работ
за конкретный месяц по конкретной скважине плюс свободный комментарий.
ТЗ: docs/tz/TZ_monthly_works_tab.md §3.

Одна строка на пару (скважина, месяц) — при повторном сохранении
перезаписывается, история правок не ведётся (решение §9 п.3).
"""
from __future__ import annotations

from sqlalchemy import (
    Column, DateTime, ForeignKey, Index, Integer, String, Text, UniqueConstraint,
)
from sqlalchemy.sql import func

from ..db import Base

# Допустимые значения effectiveness_mark. Проверяются в API — в БД
# CheckConstraint не ставится (как у period_report.status).
EFFECTIVENESS_MARKS = ("effective", "ineffective", "unclear")


class DocControlMonthlyNote(Base):
    __tablename__ = "doc_control_monthly_note"

    id = Column(Integer, primary_key=True, autoincrement=True)
    well_id = Column(Integer, ForeignKey("wells.id", ondelete="CASCADE"),
                     nullable=False)

    year = Column(Integer, nullable=False)
    month = Column(Integer, nullable=False)  # 1..12, диапазон проверяет API

    # effective | ineffective | unclear | None («не оценивалось»)
    effectiveness_mark = Column(String(20), nullable=True)
    comment = Column(Text, nullable=True)

    # Кто сохранил пометку последним. SET NULL — удаление пользователя
    # не должно уносить сам комментарий.
    author_user_id = Column(Integer,
                            ForeignKey("dashboard_users.id", ondelete="SET NULL"),
                            nullable=True)

    created_at = Column(DateTime, nullable=False, server_default=func.now())
    updated_at = Column(DateTime, nullable=False, server_default=func.now())

    __table_args__ = (
        UniqueConstraint("well_id", "year", "month",
                         name="uq_dcmn_well_year_month"),
        Index("ix_dcmn_year_month", "year", "month"),
    )

    def __repr__(self) -> str:  # pragma: no cover - отладочное представление
        return (f"<DocControlMonthlyNote well={self.well_id} "
                f"{self.year}-{self.month:02d} mark={self.effectiveness_mark}>")
