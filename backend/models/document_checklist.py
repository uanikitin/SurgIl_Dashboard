"""Чек-лист оператора: отметки «распечатано» / «подписано» по документам.

`Document.status` (draft/generated/sent/signed) отражает состояние документа
в системе (сгенерирован PDF, отправлен и т.п.) и здесь НЕ меняется. «Подписано»
в этой таблице — отдельная ручная отметка оператора о живой подписи на бумаге,
не связанная с `Document.status`.
"""
from __future__ import annotations

from sqlalchemy import (
    Column, Integer, Boolean, DateTime, ForeignKey,
)

from ..db import Base


class DocumentChecklist(Base):
    """Отметки чек-листа по документу (одна строка на document_id)."""
    __tablename__ = "document_checklist"

    id = Column(Integer, primary_key=True, autoincrement=True)
    document_id = Column(Integer, ForeignKey("documents.id", ondelete="CASCADE"),
                         nullable=False, unique=True, index=True)

    printed = Column(Boolean, nullable=False, default=False)
    printed_at = Column(DateTime, nullable=True)

    signed = Column(Boolean, nullable=False, default=False)
    signed_at = Column(DateTime, nullable=True)

    updated_by = Column(Integer, ForeignKey("dashboard_users.id", ondelete="SET NULL"),
                        nullable=True)

    def __repr__(self) -> str:
        return (f"<DocumentChecklist document_id={self.document_id} "
                f"printed={self.printed} signed={self.signed}>")
