"""Однократно: завести DocumentType 'work_plan' (План работ).

NB: сиды типов документов пока не в миграциях (как и financial_act/financial_invoice) —
свежая БД их не получит без запуска этого скрипта. Тех-долг: seed-миграция.

Запуск:  .venv/bin/python scripts/seed_work_plan_type.py
"""
import backend.app  # регистрация мапперов
from backend.db import SessionLocal
from backend.documents.models import DocumentType


def main():
    db = SessionLocal()
    try:
        dt = db.query(DocumentType).filter(DocumentType.code == "work_plan").first()
        if dt:
            dt.docx_template_name = "work_plan_template.docx"
            dt.name_ru = "План работ"
            dt.name_en = "Plan of Work"
            print("Updated existing DocumentType id=", dt.id)
        else:
            dt = DocumentType(
                code="work_plan",
                name_ru="План работ",
                name_en="Plan of Work",
                category="operational",
                docx_template_name="work_plan_template.docx",
                requires_well=True,
                requires_period=False,
                is_active=True,
                sort_order=50,
            )
            db.add(dt)
            print("Created DocumentType 'work_plan'")
        db.commit()
        print("OK. id=", dt.id, "docx_template_name=", dt.docx_template_name)
    finally:
        db.close()


if __name__ == "__main__":
    main()
