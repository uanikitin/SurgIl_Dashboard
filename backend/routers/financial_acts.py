"""Роутер «Финансовые акты» — подвкладка на странице «Акты» (/documents).

Только для админа (request.session['is_admin']). Создание ежемесячного
финансового акта из данных БД, скачивание .docx/PDF, настройка прайса и
классификации реагентов.
"""
from __future__ import annotations

import re
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import quote
from calendar import monthrange
from io import BytesIO

import sqlalchemy as sa
from fastapi import APIRouter, Body, Depends, Form, HTTPException, Request
from fastapi.responses import FileResponse, RedirectResponse, StreamingResponse
from sqlalchemy.orm import Session

from backend.db import get_db
from backend.web.templates import templates, base_context
from backend.documents.models import Document, DocumentItem, DocumentType
from backend.documents.generator import DocumentGenerator
from backend.documents.services.financial_act import (
    build_financial_act, get_well_catalog, create_invoice_from_act, _DEFAULT_SIGS, VAT_RATE,
)
from backend.models.reagent_catalog import ReagentCatalog
from backend.models.wells import Well
from backend.models.well_status import WellStatus
from backend.models.act_signatory import ActSignatory, SIDE_CONTRACTOR, SIDE_CUSTOMER
from backend.services.doc_control_service import browse_directories, export_documents_by_ids

router = APIRouter()


def _require_admin(request: Request):
    if not request.session.get("is_admin", False):
        raise HTTPException(status_code=403, detail="Только для администратора")


def _signatory_library(db: Session) -> list:
    """Библиотека подписантов (для чекбоксов шапки/подписи)."""
    return [s.as_dict() for s in db.query(ActSignatory).order_by(
        ActSignatory.side.desc(), ActSignatory.id).all()]


def _split_side(sigs: list, side: str) -> list:
    return [{"position_ru": s.get("position_ru", ""), "name_ru": s.get("name_ru", "")}
            for s in (sigs or []) if s.get("side") == side]


def _sig_defaults(db: Session, dt_id: int | None) -> dict:
    """Строки по умолчанию: из последнего акта (остаются последние значения), иначе из образца."""
    last = None
    if dt_id:
        last = (db.query(Document)
                .filter(Document.doc_type_id == dt_id, Document.deleted_at.is_(None))
                .order_by(Document.created_at.desc()).first())
    hdr = (last.meta.get("header_sigs") if last and last.meta else None) or _DEFAULT_SIGS
    sgn = (last.meta.get("sign_sigs") if last and last.meta else None) or _DEFAULT_SIGS
    return {
        "def_h_customer": _split_side(hdr, "customer"), "def_h_contractor": _split_side(hdr, "contractor"),
        "def_s_customer": _split_side(sgn, "customer"), "def_s_contractor": _split_side(sgn, "contractor"),
    }


def _sig_used(db: Session) -> dict:
    """Использованные значения (для datalist), по сторонам: должности и ФИО."""
    lib = db.query(ActSignatory).all()
    def dedup(side, attr):
        return sorted({getattr(s, attr) for s in lib if s.side == side and getattr(s, attr)})
    return {
        "pos_customer": dedup("customer", "position_ru"), "name_customer": dedup("customer", "name_ru"),
        "pos_contractor": dedup("contractor", "position_ru"), "name_contractor": dedup("contractor", "name_ru"),
    }


def _optimization_wells(db: Session) -> list:
    rows = (db.query(Well.number).join(WellStatus, WellStatus.well_id == Well.id)
            .filter(WellStatus.status == "Оптимизация").distinct().all())
    return sorted({str(r[0]).strip() for r in rows if r[0] is not None}, key=lambda x: (len(x), x))


def _redirect(msg: str, msg_type: str = "success", selected: int | None = None):
    url = f"/documents/financial-acts?msg={quote(msg)}&msg_type={msg_type}"
    if selected:
        url += f"&selected={selected}"
    return RedirectResponse(url=url, status_code=303)


@router.get("/documents/financial-acts")
def financial_acts_page(request: Request, db: Session = Depends(get_db),
                        msg: str | None = None, msg_type: str | None = None,
                        selected: int | None = None):
    _require_admin(request)
    dt = db.query(DocumentType).filter(DocumentType.code == "financial_act").first()
    types = (db.query(DocumentType)
             .filter(DocumentType.code.in_(["financial_act", "financial_invoice"])).all())
    type_ids = [t.id for t in types]
    docs = []
    if type_ids:
        docs = (db.query(Document)
                .filter(Document.doc_type_id.in_(type_ids), Document.deleted_at.is_(None))
                .order_by(Document.period_year.desc(), Document.period_month.desc(),
                          Document.doc_type_id.asc())
                .all())
    prices = db.execute(sa.text("""
        SELECT cp.id, cp.work_type, cp.well_id, w.number AS well_number,
               cp.price_per_unit, cp.effective_from, cp.contract_ref
        FROM contract_price cp LEFT JOIN wells w ON w.id = cp.well_id
        ORDER BY cp.work_type, cp.effective_from DESC
    """)).fetchall()
    reagents = (db.query(ReagentCatalog)
                .order_by(ReagentCatalog.act_group.desc().nullsfirst(), ReagentCatalog.name)
                .all())

    ctx = base_context(request)
    ctx.update({
        "request": request, "docs": docs, "prices": prices, "reagents": reagents,
        "msg": msg, "msg_type": msg_type, "selected": selected,
        "sig_library": _signatory_library(db),
        "opt_wells": _optimization_wells(db),
        **_sig_defaults(db, dt.id if dt else None), **_sig_used(db),
        "cur_year": date.today().year, "cur_month": date.today().month,
    })
    return templates.TemplateResponse("documents/financial_acts.html", ctx)


@router.post("/documents/financial-acts/create")
def financial_act_create(request: Request, year: int = Form(...), month: int = Form(...),
                         hc_pos: list[str] = Form(default=[]), hc_name: list[str] = Form(default=[]),
                         hi_pos: list[str] = Form(default=[]), hi_name: list[str] = Form(default=[]),
                         sc_pos: list[str] = Form(default=[]), sc_name: list[str] = Form(default=[]),
                         si_pos: list[str] = Form(default=[]), si_name: list[str] = Form(default=[]),
                         stop_wells: list[str] = Form(default=[]),
                         continue_clause: str = Form("3.9"), stop_clause: str = Form("3.17"),
                         db: Session = Depends(get_db)):
    _require_admin(request)
    if not (1 <= month <= 12):
        return _redirect("Некорректный месяц", "error")

    # библиотека для подтягивания EN и сохранения новых значений
    lib_map = {(s.side, s.position_ru, s.name_ru): s for s in db.query(ActSignatory).all()}

    def build(side: str, poss: list, names: list) -> list:
        out = []
        for p, n in zip(poss, names):
            p, n = (p or "").strip(), (n or "").strip()
            if not (p or n):
                continue
            ex = lib_map.get((side, p, n))
            out.append({"side": side, "position_ru": p, "name_ru": n,
                        "position_en": ex.position_en if ex else "",
                        "name_en": ex.name_en if ex else ""})
            if not ex and p and n:  # сохранить новое значение в справочник
                new = ActSignatory(side=side, position_ru=p, name_ru=n)
                db.add(new)
                lib_map[(side, p, n)] = new
        return out

    try:
        header_sigs = build("customer", hc_pos, hc_name) + build("contractor", hi_pos, hi_name)
        sign_sigs = build("customer", sc_pos, sc_name) + build("contractor", si_pos, si_name)
        db.flush()
        excluded = [w.strip() for w in stop_wells if w and w.strip()]

        doc = build_financial_act(
            db, year, month, created_by_name=request.session.get("username"),
            header_sigs=header_sigs or None, sign_sigs=sign_sigs or None,
            excluded_wells=excluded,
            continue_clause=continue_clause.strip() or "3.9",
            stop_clause=stop_clause.strip() or "3.17",
        )
        n = db.query(DocumentItem).filter(DocumentItem.document_id == doc.id).count()
        db.commit()
    except Exception as e:
        db.rollback()
        import traceback
        traceback.print_exc()
        return _redirect(f"Ошибка создания акта: {type(e).__name__}: {e}", "error")
    return _redirect(f"Акт {doc.doc_number} создан ({n} строк)", selected=doc.id)


@router.get("/documents/financial-acts/{doc_id}/catalog")
def financial_act_catalog(doc_id: int, request: Request, db: Session = Depends(get_db)):
    """Каталог «Скважины и этапы» акта (на лету) — для панели ревизии. Работает для
    ЛЮБОГО акта, не зависит от того, что сохранено в meta."""
    from fastapi.responses import JSONResponse
    _require_admin(request)
    doc = db.query(Document).filter(Document.id == doc_id).first()
    if not doc:
        raise HTTPException(404, "Акт не найден")
    m = doc.meta or {}
    decisions = m.get("well_decisions", {})
    catalog, warnings = get_well_catalog(db, doc.period_year, doc.period_month, decisions)
    # строки акта для сводки
    items = [{
        "work_type": it.work_type,
        "well": it.well_number,
        "period": it.period_label,
        "unit": it.unit,
        "qty": it.quantity,
        "price": float(it.price_per_unit) if it.price_per_unit else 0,
        "amount": float(it.amount) if it.amount else 0,
        "vat": float(it.vat_amount) if it.vat_amount else 0,
        "total": float(it.amount_with_vat) if it.amount_with_vat else 0,
    } for it in doc.items]
    return JSONResponse({
        "catalog": catalog, "warnings": warnings, "decisions": decisions,
        "stop_wells": m.get("stop_wells", []),
        "continue_clause": m.get("continue_clause", "3.9"),
        "stop_clause": m.get("stop_clause", "3.17"),
        "items": items,
        "totals": {
            "amount": m.get("total_amount"),
            "vat": m.get("total_vat"),
            "with_vat": m.get("total_with_vat"),
        },
        "period": {"month": doc.period_month, "year": doc.period_year},
    })


@router.post("/documents/financial-acts/{act_id}/invoice")
def financial_act_make_invoice(act_id: int, request: Request, db: Session = Depends(get_db)):
    """Создать/пересобрать Счёт-фактуру из акта (сумма идентична акту)."""
    _require_admin(request)
    try:
        inv = create_invoice_from_act(db, act_id, created_by_name=request.session.get("username"))
        db.commit()
    except Exception as e:
        db.rollback()
        import traceback
        traceback.print_exc()
        return _redirect(f"Ошибка создания СФ: {type(e).__name__}: {e}", "error")
    return _redirect(f"Счёт-фактура {inv.doc_number} создана из акта", selected=inv.id)


@router.post("/documents/financial-acts/{doc_id}/status")
def financial_doc_status(doc_id: int, request: Request, action: str = Form(...),
                         db: Session = Depends(get_db)):
    """Отметить документ (акт или СФ): отправлен / принят заказчиком / сброс."""
    _require_admin(request)
    doc = db.query(Document).filter(Document.id == doc_id).first()
    if not doc:
        raise HTTPException(404, "Документ не найден")
    from datetime import datetime
    now = datetime.now().strftime("%d.%m.%Y %H:%M")
    m = dict(doc.meta or {})
    if action == "sent":
        m["sent_at"] = now
    elif action == "accepted":
        m["accepted_at"] = now
        m.setdefault("sent_at", now)
    elif action == "reset":
        m.pop("sent_at", None); m.pop("accepted_at", None)
    doc.meta = m
    db.commit()
    return _redirect("Статус обновлён", selected=doc_id)


@router.post("/documents/financial-acts/{doc_id}/rebuild")
async def financial_act_rebuild(doc_id: int, request: Request, db: Session = Depends(get_db)):
    """Пересборка акта с ручными решениями по скважинам («Скважины и этапы»).
    Подписанты/пункты/исключения берутся из текущего акта — меняются только решения."""
    _require_admin(request)
    doc = db.query(Document).filter(Document.id == doc_id).first()
    if not doc:
        raise HTTPException(404, "Акт не найден")
    meta = doc.meta or {}
    form = await request.form()
    # каталог на лету → знаем адаптационные и оптимизационные скважины (для любого акта)
    catalog, _ = get_well_catalog(db, doc.period_year, doc.period_month, meta.get("well_decisions", {}))
    adapt_wells = [c["well"] for c in catalog if c.get("stage") == "adaptation"]
    opt_wells = [c["well"] for c in catalog if c.get("stage") == "optimization"]

    # решения по адаптации (mode, adaptation_fee, reagents, time)
    # mode = пункт договора (4.2/4.3.1/4.3.2), галочки определяют расчёт
    decisions = {}
    for w in adapt_wells:
        decisions[w] = {
            "mode": form.get(f"mode_{w}", "4.2"),
            "adaptation_fee": form.get(f"adaptation_fee_{w}") is not None,
            "reagents": form.get(f"reagents_{w}") is not None,
            "time": form.get(f"time_{w}") is not None,
        }
    # оптимизация: продолжить (по умолч.) / прекратить (stop_<well> отмечен)
    stop_opt = [w for w in opt_wells if form.get(f"stop_{w}") is not None]
    # адаптация: mode="4.3.2" (Неэффективна) → тоже прекратить, НО только если у
    # скважины нет строки Оптимизации: там решение задаёт галочка stop_<well>
    # явно, и автоправило не должно её перезатирать (иначе снятая галочка
    # возвращается при каждой пересборке).
    stop_adapt = [w for w in adapt_wells
                  if decisions.get(w, {}).get("mode") == "4.3.2" and w not in opt_wells]
    excluded = stop_opt + stop_adapt
    cont_clause = (form.get("continue_clause") or "3.9").strip() or "3.9"
    stop_clause = (form.get("stop_clause") or "3.17").strip() or "3.17"
    try:
        doc2 = build_financial_act(
            db, doc.period_year, doc.period_month,
            created_by_name=request.session.get("username"),
            header_sigs=meta.get("header_sigs"), sign_sigs=meta.get("sign_sigs"),
            excluded_wells=excluded,
            continue_clause=cont_clause, stop_clause=stop_clause,
            well_decisions=decisions,
        )
        db.commit()
    except Exception as e:
        db.rollback()
        import traceback
        traceback.print_exc()
        return _redirect(f"Ошибка пересборки: {type(e).__name__}: {e}", "error", selected=doc_id)
    return _redirect(f"Акт {doc2.doc_number} пересобран по решениям", selected=doc2.id)


@router.post("/documents/financial-acts/signatory/add")
def signatory_add(request: Request, side: str = Form(...), position_ru: str = Form(...),
                  name_ru: str = Form(...), position_en: str = Form(""),
                  name_en: str = Form(""), db: Session = Depends(get_db)):
    _require_admin(request)
    if side not in (SIDE_CONTRACTOR, SIDE_CUSTOMER):
        return _redirect("Неверная сторона", "error")
    db.add(ActSignatory(side=side, position_ru=position_ru.strip(), name_ru=name_ru.strip(),
                        position_en=position_en.strip() or None, name_en=name_en.strip() or None))
    db.commit()
    return _redirect("Подписант добавлен")


@router.post("/documents/financial-acts/signatory/{sig_id}/delete")
def signatory_delete(sig_id: int, request: Request, db: Session = Depends(get_db)):
    _require_admin(request)
    db.query(ActSignatory).filter(ActSignatory.id == sig_id).delete()
    db.commit()
    return _redirect("Подписант удалён")


@router.get("/documents/financial-acts/{doc_id}/download.docx")
def financial_act_docx(doc_id: int, request: Request, db: Session = Depends(get_db)):
    _require_admin(request)
    doc = db.query(Document).filter(Document.id == doc_id).first()
    if not doc:
        raise HTTPException(404, "Акт не найден")
    rel = DocumentGenerator().generate_docx(doc)
    path = Path("backend/static") / rel
    fn = f"{doc.doc_number}.docx"
    return FileResponse(
        str(path),
        media_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        headers={"Content-Disposition":
                 f"attachment; filename*=UTF-8''{quote(fn)}"},
    )


@router.get("/documents/financial-acts/{doc_id}/download.pdf")
def financial_act_pdf(doc_id: int, request: Request, fresh: int = 0, db: Session = Depends(get_db)):
    """fresh=1 — принудительно обойти кэш PDF (страховка на случай "залипшего"
    кэша); обычное превью в iframe кэш использует."""
    _require_admin(request)
    doc = db.query(Document).filter(Document.id == doc_id).first()
    if not doc:
        raise HTTPException(404, "Акт не найден")
    try:
        # Счёт-фактура → PDF через xelatex/longtable (решает разрыв таблицы и
        # вертикальные линии). Акт → прежний путь docx→LibreOffice.
        if doc.doc_type and doc.doc_type.code == "financial_invoice":
            rel = DocumentGenerator().generate_invoice_pdf(doc, force=bool(fresh))
        else:
            rel = DocumentGenerator().generate_pdf_from_docx(doc, force=bool(fresh))
        db.commit()
    except Exception as e:
        import traceback
        traceback.print_exc()
        # читаемое сообщение в iframe вместо generic-500
        from fastapi.responses import HTMLResponse
        return HTMLResponse(
            f"<div style='font:14px sans-serif;padding:16px;color:#b91c1c;'>"
            f"Не удалось сгенерировать PDF: {type(e).__name__}: {e}<br><br>"
            f"Проверьте, что установлен LibreOffice (soffice) и он не заблокирован.</div>",
            status_code=200,
        )
    path = Path("backend/static") / rel
    fn = f"{doc.doc_number}.pdf"
    # no-store: URL превью не меняется при пересборке акта, и браузер иначе
    # показывает в iframe свою старую копию PDF (запрос до сервера не доходит).
    # Скорость от этого не страдает — на сервере PDF отдаётся из кэша по подписи.
    return FileResponse(str(path), media_type="application/pdf",
                        headers={"Content-Disposition": f"inline; filename*=UTF-8''{quote(fn)}",
                                 "Cache-Control": "no-store, must-revalidate"})


def _delete_documents(db: Session, ids: list[int]) -> int:
    """Удаляет документы + их дочерние СФ (parent_id) + строки.
    Каскад по parent_id вручную — FK fk_documents_parent_id без ON DELETE CASCADE."""
    ids = [int(i) for i in ids]
    if not ids:
        return 0
    child_ids = [c[0] for c in db.query(Document.id)
                 .filter(Document.parent_id.in_(ids)).all()]
    drop = list(dict.fromkeys(ids + child_ids))
    db.query(DocumentItem).filter(DocumentItem.document_id.in_(drop)).delete(synchronize_session=False)
    return db.query(Document).filter(Document.id.in_(drop)).delete(synchronize_session=False)


@router.post("/documents/financial-acts/{doc_id}/delete")
def financial_act_delete(doc_id: int, request: Request, db: Session = Depends(get_db)):
    _require_admin(request)
    _delete_documents(db, [doc_id])
    db.commit()
    return _redirect("Документ удалён")


@router.post("/documents/financial-acts/bulk-delete")
def financial_acts_bulk_delete(request: Request, ids: list[int] = Form([]),
                               db: Session = Depends(get_db)):
    _require_admin(request)
    if not ids:
        return _redirect("Не выбрано ни одного документа", "error")
    n = _delete_documents(db, ids)
    db.commit()
    return _redirect(f"Удалено документов: {n}")


# ─────────────────── Сохранение выбранных в папку ───────────────────

@router.get("/documents/financial-acts/browse")
def financial_acts_browse(request: Request, path: str = "/"):
    """Просмотр директорий на сервере для выбора папки выгрузки (мультивыбор).
    Переиспользует ту же функцию листинга, что и /api/doc-control/browse, но
    под обычным admin-доступом страницы актов (без второго пароля /doc-control)."""
    _require_admin(request)
    return browse_directories(path)


@router.post("/documents/financial-acts/export-selected")
def financial_acts_export_selected(request: Request,
                                   path: str = Body(...),
                                   doc_ids: list[int] = Body(...),
                                   db: Session = Depends(get_db)):
    """Выгрузка выбранных документов (акты + СФ) плоским списком в папку."""
    _require_admin(request)
    if not path or not path.strip():
        raise HTTPException(status_code=400, detail="Путь не указан")
    if not doc_ids:
        raise HTTPException(status_code=400, detail="Не выбрано ни одного документа")
    try:
        return export_documents_by_ids(db, path.strip(), doc_ids)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.post("/documents/financial-acts/export-excel")
def financial_acts_export_excel(request: Request,
                                doc_ids: list[int] = Body(..., embed=True),
                                db: Session = Depends(get_db)):
    """Excel-выгрузка выбранных документов (акты/СФ): по листу на документ
    (строки из document_items, формулы Сумма/НДС/С НДС + ИТОГО) + сводный
    лист первым (формулы-ссылки на итоги листов)."""
    _require_admin(request)
    import openpyxl
    from openpyxl.styles import Font, PatternFill, Alignment
    from openpyxl.utils import get_column_letter

    doc_ids = [int(i) for i in doc_ids]
    if not doc_ids:
        raise HTTPException(status_code=400, detail="Не выбрано ни одного документа")
    docs = (db.query(Document)
            .filter(Document.id.in_(doc_ids), Document.deleted_at.is_(None))
            .order_by(Document.period_year.asc(), Document.period_month.asc(), Document.doc_type_id.asc())
            .all())
    if not docs:
        raise HTTPException(status_code=404, detail="Документы не найдены")

    vat_pct = float(VAT_RATE) * 100
    HEADERS = ["Работа", "Скв", "Период", "Кол", "Цена", "Сумма", f"НДС {vat_pct:g}%", "С НДС"]
    header_fill = PatternFill("solid", fgColor="D9E2F3")
    header_font = Font(bold=True, size=10)
    money_fmt = "#,##0.00"

    wb = openpyxl.Workbook()
    ws_sum = wb.active
    ws_sum.title = "Сводка"

    sheet_totals = []  # (doc, sheet_title, totals_row)
    for doc in docs:
        title = re.sub(r'[\\/*?:\[\]]', "_", doc.doc_number or f"doc{doc.id}")[:31] or f"doc{doc.id}"
        ws = wb.create_sheet(title)
        for col, h in enumerate(HEADERS, 1):
            c = ws.cell(row=1, column=col, value=h)
            c.font = header_font
            c.fill = header_fill
            c.alignment = Alignment(horizontal="center")
        items = sorted(doc.items, key=lambda it: it.line_number or 0)
        row = 2
        for it in items:
            ws.cell(row=row, column=1, value=it.work_type)
            ws.cell(row=row, column=2, value=it.well_number)
            ws.cell(row=row, column=3, value=it.period_label)
            ws.cell(row=row, column=4, value=it.quantity)
            price_cell = ws.cell(row=row, column=5,
                                 value=float(it.price_per_unit) if it.price_per_unit is not None else 0)
            price_cell.number_format = money_fmt
            # ROUND до копеек — иначе итог в Excel расходится с подписанным
            # актом/PDF в третьем знаке (там суммы уже округлены).
            amount_cell = ws.cell(row=row, column=6, value=f"=ROUND(D{row}*E{row},2)")
            amount_cell.number_format = money_fmt
            vat_cell = ws.cell(row=row, column=7, value=f"=ROUND(F{row}*{float(VAT_RATE)},2)")
            vat_cell.number_format = money_fmt
            total_cell = ws.cell(row=row, column=8, value=f"=F{row}+G{row}")
            total_cell.number_format = money_fmt
            row += 1
        totals_row = row
        ws.cell(row=totals_row, column=1, value="ИТОГО").font = Font(bold=True)
        for col in (6, 7, 8):
            letter = get_column_letter(col)
            value = f"=SUM({letter}2:{letter}{totals_row - 1})" if items else 0
            cell = ws.cell(row=totals_row, column=col, value=value)
            cell.font = Font(bold=True)
            cell.number_format = money_fmt

        widths = [len(h) for h in HEADERS]
        for it in items:
            for idx, val in enumerate((it.work_type, it.well_number, it.period_label, it.quantity)):
                widths[idx] = max(widths[idx], len(str(val)) if val is not None else 0)
        for col, w in enumerate(widths, 1):
            ws.column_dimensions[get_column_letter(col)].width = min(max(w + 2, 10), 60)

        sheet_totals.append((doc, title, totals_row))

    # ── Сводный лист (первый) ──
    sum_headers = ["Документ", "Год", "Месяц", "Сумма", "НДС", "С НДС"]
    for col, h in enumerate(sum_headers, 1):
        c = ws_sum.cell(row=1, column=col, value=h)
        c.font = header_font
        c.fill = header_fill
        c.alignment = Alignment(horizontal="center")
    r = 2
    for doc, title, totals_row in sheet_totals:
        ws_sum.cell(row=r, column=1, value=doc.doc_number)
        ws_sum.cell(row=r, column=2, value=doc.period_year)
        ws_sum.cell(row=r, column=3, value=doc.period_month)
        for col, letter in ((4, "F"), (5, "G"), (6, "H")):
            c = ws_sum.cell(row=r, column=col, value=f"='{title}'!{letter}{totals_row}")
            c.number_format = money_fmt
        r += 1
    if len(sheet_totals) > 1:
        c = ws_sum.cell(row=r, column=1, value="ИТОГО")
        c.font = Font(bold=True)
        for col, letter in ((4, "D"), (5, "E"), (6, "F")):
            cc = ws_sum.cell(row=r, column=col, value=f"=SUM({letter}2:{letter}{r - 1})")
            cc.font = Font(bold=True)
            cc.number_format = money_fmt
    widths_sum = [max(len(h), 12) for h in sum_headers]
    for doc, _title, _totals_row in sheet_totals:
        widths_sum[0] = max(widths_sum[0], len(str(doc.doc_number or "")))
    for col, w in enumerate(widths_sum, 1):
        ws_sum.column_dimensions[get_column_letter(col)].width = min(w + 2, 40)

    buf = BytesIO()
    wb.save(buf)
    buf.seek(0)
    filename = f"financial_acts_{datetime.now().strftime('%Y%m%d_%H%M')}.xlsx"
    return StreamingResponse(
        buf,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f"attachment; filename*=UTF-8''{quote(filename)}"},
    )


# ─────────────────── Прайс контракта ───────────────────

@router.post("/documents/financial-acts/prices/add")
def price_add(request: Request, work_type: str = Form(...), price_per_unit: float = Form(...),
              effective_from: str = Form(...), well_number: str = Form(""),
              contract_ref: str = Form(""), db: Session = Depends(get_db)):
    _require_admin(request)
    well_id = None
    if well_number.strip():
        w = db.query(Well).filter(sa.cast(Well.number, sa.String) == well_number.strip()).first()
        if not w:
            return _redirect(f"Скважина {well_number} не найдена", "error")
        well_id = w.id
    db.execute(sa.text("""
        INSERT INTO contract_price (work_type, well_id, price_per_unit, effective_from, contract_ref, created_at)
        VALUES (:wt, :wid, :p, :ef, :cr, now())
    """), {"wt": work_type, "wid": well_id, "p": price_per_unit,
           "ef": effective_from, "cr": contract_ref or None})
    db.commit()
    return _redirect("Цена добавлена")


@router.post("/documents/financial-acts/prices/{price_id}/delete")
def price_delete(price_id: int, request: Request, db: Session = Depends(get_db)):
    _require_admin(request)
    db.execute(sa.text("DELETE FROM contract_price WHERE id=:i"), {"i": price_id})
    db.commit()
    return _redirect("Цена удалена")


# ─────────────────── Классификация реагентов ───────────────────

@router.post("/documents/financial-acts/reagents/{reagent_id}/update")
def reagent_update(reagent_id: int, request: Request, act_group: str = Form(...),
                   unit_cost: str = Form(""), db: Session = Depends(get_db)):
    _require_admin(request)
    r = db.query(ReagentCatalog).filter(ReagentCatalog.id == reagent_id).first()
    if not r:
        return _redirect("Реагент не найден", "error")
    r.act_group = act_group if act_group in ("foam", "inhibitor") else None
    r.unit_cost = float(unit_cost) if unit_cost.strip() else None
    db.commit()
    return _redirect(f"Реагент «{r.name}» обновлён")


# ─────────────────── Выгрузка периодов скважин ───────────────────

@router.get("/documents/financial-acts/export-periods")
def export_periods(request: Request, db: Session = Depends(get_db)):
    """Выгрузка отчёта по периодам скважин (Наблюдение/Адаптация/Оптимизация) в Excel."""
    _require_admin(request)
    import pandas as pd

    USD_RATE = 12900  # Курс доллара

    # Загружаем цены
    prices_result = db.execute(sa.text('''
        SELECT work_type, price_per_unit FROM contract_price
    '''))
    prices = {r.work_type: float(r.price_per_unit) for r in prices_result}

    # Адаптация - фиксированная сумма, Оптимизация - за день
    ADAPTATION_PRICE = prices.get('adaptation', 185_000_000)
    OPTIMIZATION_DAILY = prices.get('optimization', 45_200_000) / 30
    FOAM_DOSING_PRICE = prices.get('foam_dosing', 468_630)
    INHIBITOR_DOSING_PRICE = prices.get('inhibitor_dosing', 507_375)

    # Загружаем классификацию реагентов
    reagent_groups_result = db.execute(sa.text('''
        SELECT name, act_group FROM reagent_catalog WHERE act_group IS NOT NULL
    '''))
    REAGENT_GROUPS = {r.name: r.act_group for r in reagent_groups_result}

    # Загружаем периоды
    result = db.execute(sa.text('''
        SELECT ws.well_id, w.name as well, ws.status, ws.dt_start, ws.dt_end
        FROM well_status ws
        JOIN wells w ON ws.well_id = w.id
        WHERE ws.status IN ('Наблюдение', 'Адаптация', 'Оптимизация')
        ORDER BY ws.dt_start
    '''))
    periods = result.fetchall()

    if not periods:
        raise HTTPException(status_code=404, detail="Нет данных о периодах")

    # Множество (well_id, дата) стартов ЛЮБЫХ статусов скважин (включая
    # «Простой» и др.) — то же правило, что в financial_act._last_status_day:
    # dt_end статуса — момент перехода, но последний факт. день = dt_end.date()
    # только если ДРУГОЙ статус той же скважины не стартует в тот же день
    # (иначе день уже принадлежит следующему статусу → dt_end.date() - 1).
    transition_starts = {
        (r.well_id, r.dt_start.date())
        for r in db.execute(sa.text('SELECT well_id, dt_start FROM well_status'))
    }

    now = datetime.now(timezone.utc)
    STATUS_ORDER = {'Наблюдение': 1, 'Адаптация': 2, 'Оптимизация': 3}

    # Диапазон месяцев
    min_date = min(p.dt_start for p in periods)
    max_date = max(p.dt_end or now for p in periods)

    months = []
    current = datetime(min_date.year, min_date.month, 1, tzinfo=timezone.utc)
    end = datetime(max_date.year, max_date.month, 1, tzinfo=timezone.utc)
    while current <= end:
        months.append(current)
        if current.month == 12:
            current = datetime(current.year + 1, 1, 1, tzinfo=timezone.utc)
        else:
            current = datetime(current.year, current.month + 1, 1, tzinfo=timezone.utc)

    output_rows = []
    for month_start in months:
        _, last_day = monthrange(month_start.year, month_start.month)
        month_end = datetime(month_start.year, month_start.month, last_day, 23, 59, 59, tzinfo=timezone.utc)
        month_name = month_start.strftime('%Y %B')

        month_start_d = month_start.date()
        month_end_d = month_end.date()

        active_periods = []
        for p in periods:
            p_start_d = p.dt_start.date()
            if p.dt_end is None:
                p_end_d = now.date()
            else:
                end_date = p.dt_end.date()
                # день перехода принадлежит следующему статусу только если
                # у этой же скважины другой статус стартует в тот же день
                p_end_d = end_date - timedelta(days=1) if (p.well_id, end_date) in transition_starts else end_date
            if p_start_d <= month_end_d and p_end_d >= month_start_d:
                effective_start = max(p_start_d, month_start_d)
                effective_end = min(p_end_d, month_end_d)
                days_in_month = (effective_end - effective_start).days + 1
                if days_in_month < 1:
                    days_in_month = 1
                # Адаптация - фиксированная, Оптимизация - за день
                if p.status == 'Адаптация':
                    cost = ADAPTATION_PRICE
                elif p.status == 'Оптимизация':
                    cost = days_in_month * OPTIMIZATION_DAILY
                else:
                    cost = 0
                active_periods.append({
                    'well': p.well or 'Без имени',
                    'status': p.status,
                    'status_order': STATUS_ORDER.get(p.status, 99),
                    'period_start': p_start_d.strftime('%d.%m.%Y'),
                    'period_end': p_end_d.strftime('%d.%m.%Y') if p.dt_end else 'по н.в.',
                    'days_in_month': days_in_month,
                    'cost': cost,
                    'cost_usd': cost / USD_RATE
                })

        if active_periods:
            output_rows.append({
                'Месяц': month_name, 'Скважина': '', 'Период': '',
                'Начало периода': '', 'Конец периода': '', 'Дней в месяце': '',
                'Стоимость (сум)': '', 'Стоимость ($)': ''
            })
            for ap in sorted(active_periods, key=lambda x: (x['status_order'], x['well'])):
                output_rows.append({
                    'Месяц': '', 'Скважина': ap['well'], 'Период': ap['status'],
                    'Начало периода': ap['period_start'], 'Конец периода': ap['period_end'],
                    'Дней в месяце': ap['days_in_month'],
                    'Стоимость (сум)': ap['cost'], 'Стоимость ($)': round(ap['cost_usd'], 2)
                })

    output_df = pd.DataFrame(output_rows)

    # Определяем периоды адаптации для исключения шашек
    adaptation_periods = {}  # {well: [(start, end), ...]}
    for p in periods:
        if p.status == 'Адаптация':
            well = p.well or 'Без имени'
            if well not in adaptation_periods:
                adaptation_periods[well] = []
            adaptation_periods[well].append((p.dt_start, p.dt_end or now))

    def is_in_adaptation(well, event_time):
        """Проверяет, попадает ли событие в период адаптации"""
        if well not in adaptation_periods:
            return False
        for start, end in adaptation_periods[well]:
            if start <= event_time <= end:
                return True
        return False

    # Загружаем данные по шашкам с датой события
    reagent_result = db.execute(sa.text('''
        SELECT
            TO_CHAR(event_time, 'YYYY-MM') as month,
            well,
            reagent,
            event_time,
            SUM(qty) as total_qty,
            COUNT(*) as count
        FROM events
        WHERE event_type = 'reagent' AND reagent IS NOT NULL AND reagent != ''
        GROUP BY month, well, reagent, event_time
        ORDER BY month, well, reagent
    '''))
    reagent_data = reagent_result.fetchall()

    # Группируем шашки по месяцам со стоимостью
    reagent_rows = []
    current_month = None
    for r in reagent_data:
        if r.month != current_month:
            current_month = r.month
            reagent_rows.append({
                'Месяц': r.month, 'Скважина': '', 'Реагент': '', 'Количество': '',
                'Вбросов': '', 'Группа': '', 'Стоимость (сум)': '', 'Стоимость ($)': '', 'Примечание': ''
            })
        # Определяем группу и цену
        group = REAGENT_GROUPS.get(r.reagent, 'foam')
        price_per_op = INHIBITOR_DOSING_PRICE if group == 'inhibitor' else FOAM_DOSING_PRICE
        cost = r.count * price_per_op

        # Проверяем, в адаптации ли
        in_adapt = is_in_adaptation(r.well, r.event_time)
        note = 'Адаптация (не возм.)' if in_adapt else ''
        if in_adapt:
            cost = 0

        reagent_rows.append({
            'Месяц': '', 'Скважина': r.well, 'Реагент': r.reagent,
            'Количество': r.total_qty, 'Вбросов': r.count,
            'Группа': 'Ингибитор' if group == 'inhibitor' else 'Пенный',
            'Стоимость (сум)': cost, 'Стоимость ($)': round(cost / USD_RATE, 2),
            'Примечание': note
        })

    reagent_df = pd.DataFrame(reagent_rows) if reagent_rows else pd.DataFrame()

    # Сводка по шашкам за месяц (без разбивки по скважинам)
    summary_result = db.execute(sa.text('''
        SELECT
            TO_CHAR(event_time, 'YYYY-MM') as month,
            reagent,
            SUM(qty) as total_qty,
            COUNT(*) as count
        FROM events
        WHERE event_type = 'reagent' AND reagent IS NOT NULL AND reagent != ''
        GROUP BY month, reagent
        ORDER BY month, reagent
    '''))
    summary_data = summary_result.fetchall()

    summary_rows = []
    current_month = None
    for r in summary_data:
        if r.month != current_month:
            current_month = r.month
            summary_rows.append({
                'Месяц': r.month, 'Реагент': '', 'Количество': '', 'Вбросов': '',
                'Группа': '', 'Цена за вброс': '', 'Стоимость (сум)': '', 'Стоимость ($)': ''
            })
        group = REAGENT_GROUPS.get(r.reagent, 'foam')
        price_per_op = INHIBITOR_DOSING_PRICE if group == 'inhibitor' else FOAM_DOSING_PRICE
        cost = r.count * price_per_op
        summary_rows.append({
            'Месяц': '', 'Реагент': r.reagent, 'Количество': r.total_qty, 'Вбросов': r.count,
            'Группа': 'Ингибитор' if group == 'inhibitor' else 'Пенный',
            'Цена за вброс': price_per_op,
            'Стоимость (сум)': cost, 'Стоимость ($)': round(cost / USD_RATE, 2)
        })

    summary_df = pd.DataFrame(summary_rows) if summary_rows else pd.DataFrame()

    # Генерируем Excel в память
    buffer = BytesIO()
    with pd.ExcelWriter(buffer, engine='openpyxl') as writer:
        output_df.to_excel(writer, index=False, sheet_name='Периоды по месяцам')
        if not summary_df.empty:
            summary_df.to_excel(writer, index=False, sheet_name='Шашки по месяцам')
        if not reagent_df.empty:
            reagent_df.to_excel(writer, index=False, sheet_name='Шашки по скважинам')
    buffer.seek(0)

    filename = f"periods_{datetime.now().strftime('%Y%m%d')}.xlsx"
    return StreamingResponse(
        buffer,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f"attachment; filename*=UTF-8''{quote(filename)}"}
    )
