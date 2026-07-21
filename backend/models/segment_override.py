# backend/models/segment_override.py
"""
Хранение пользовательских правок сегментов (дельты поверх автодетекции).

Гибридный режим:
  auto_changepoints + added_changepoints - removed_changepoints = финальные CP
"""
from datetime import datetime, date
from sqlalchemy import Column, Integer, Date, DateTime, ForeignKey, JSON
from sqlalchemy.orm import relationship
from backend.db import Base


class SegmentOverride(Base):
    __tablename__ = "segment_override"

    id = Column(Integer, primary_key=True, index=True)
    well_id = Column(Integer, ForeignKey("wells.id"), nullable=False, index=True)
    date_from = Column(Date, nullable=False)
    date_to = Column(Date, nullable=False)

    # Дельты: индексы changepoints (не даты, а позиции в массиве данных)
    added_changepoints = Column(JSON, default=list)      # [idx1, idx2, ...]
    removed_changepoints = Column(JSON, default=list)    # [idx1, idx2, ...]

    created_at = Column(DateTime, default=datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    well = relationship("Well", backref="segment_overrides")

    def __repr__(self):
        return f"<SegmentOverride well={self.well_id} {self.date_from}..{self.date_to}>"
