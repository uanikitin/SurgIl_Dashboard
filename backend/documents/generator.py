# backend/documents/generator.py
"""
Генератор PDF и Excel документов
"""

import os
import subprocess
import hashlib
import json
from typing import Optional
from pathlib import Path
from jinja2 import Template, Environment, FileSystemLoader
from datetime import date

from .models import Document
from backend.utils.latex import find_xelatex as _find_xelatex


class DocumentGenerator:
    """Генератор документов (PDF через LaTeX, Excel через openpyxl)"""

    def __init__(self, templates_dir: str = "backend/documents/templates"):
        """
        Args:
            templates_dir: Директория с шаблонами
        """
        self.templates_dir = Path(templates_dir)
        self.latex_dir = self.templates_dir / "latex"
        self.excel_dir = self.templates_dir / "excel"
        self.output_dir = Path("backend/static/generated")
        self.output_dir.mkdir(parents=True, exist_ok=True)

        # Создаём под директории
        (self.output_dir / "pdf").mkdir(exist_ok=True)
        (self.output_dir / "excel").mkdir(exist_ok=True)
        (self.output_dir / "temp").mkdir(exist_ok=True)

        # Jinja2 environment для LaTeX
        self.latex_env = Environment(
            loader=FileSystemLoader(str(self.latex_dir)),
            block_start_string='\\BLOCK{',
            block_end_string='}',
            variable_start_string='\\VAR{',
            variable_end_string='}',
            comment_start_string='\\#{',
            comment_end_string='}',
            line_statement_prefix='%%',
            line_comment_prefix='%#',
            trim_blocks=True,
            autoescape=False,
        )

    # ==========================================
    # ГЕНЕРАЦИЯ PDF
    # ==========================================

    def generate_pdf(self, document: Document) -> str:
        """
        Сгенерировать PDF для документа

        Args:
            document: Объект Document

        Returns:
            str: Путь к сгенерированному PDF (относительно static/)
        """
        # Получаем имя шаблона (fallback для work_plan)
        template_name = document.doc_type.latex_template_name
        if not template_name:
            code = getattr(document.doc_type, "code", "")
            if code == "work_plan":
                template_name = "work_plan.tex"
            else:
                raise ValueError(f"Для типа '{document.doc_type.code}' не указан LaTeX шаблон")

        # Готовим данные для шаблона
        context = self._prepare_context(document)

        # Рендерим LaTeX
        latex_source = self._render_latex_template(template_name, context)

        # Сохраняем исходник в документ
        document.latex_source = latex_source

        # Компилируем в PDF
        pdf_path = self._compile_latex_to_pdf(document, latex_source)

        # Сохраняем путь в документ
        document.pdf_filename = f"generated/pdf/{Path(pdf_path).name}"

        return document.pdf_filename

    def _prepare_context(self, document: Document) -> dict:
        """
        Подготовить контекст для шаблона

        Args:
            document: Объект Document

        Returns:
            dict: Контекст для Jinja2
        """
        # Базовый контекст
        context = {
            "doc": document,
            "doc_number": document.doc_number,
            "doc_type": document.doc_type,
            "well": document.well,
            "items": document.items,
            "period_start": document.period_start,
            "period_end": document.period_end,
            "metadata": document.metadata,
        }

        # Добавляем метаданные
        if document.metadata:
            context.update(document.metadata)

        # Специфичная обработка для акта расхода реагентов
        if document.doc_type.code == 'reagent_expense':
            context.update(self._prepare_reagent_expense_context(document))

        # Финансовый акт и счёт-фактура (одинаковый контекст, разные шаблоны)
        if document.doc_type.code in ('financial_act', 'financial_invoice'):
            context.update(self._prepare_financial_act_context(document))

        # План работ (work_plan) — Таблица 1.1 + подписанты
        if document.doc_type.code == 'work_plan':
            context.update(self._prepare_work_plan_context(document))

        return context

    # ==========================================
    # ФИНАНСОВЫЙ АКТ (общий контекст для .docx и PDF — инвариант PARITY)
    # ==========================================

    @staticmethod
    def _fin_fmt(x) -> str:
        """Число → '1 234 567,89' (пробел-разделитель тысяч, запятая-десятичная)."""
        from decimal import Decimal
        d = Decimal(str(x or 0)).quantize(Decimal("0.01"))
        s = f"{d:,.2f}"  # '1,234,567.89'
        return s.replace(",", " ").replace(".", ",")

    def _prepare_financial_act_context(self, document: Document) -> dict:
        """Единый источник данных финансового акта (для .docx и LaTeX)."""
        m = document.meta or {}
        order = ["adaptation", "optimization", "foam_dosing", "inhibitor_dosing"]
        titles = {
            "adaptation": "Адаптация / Adaptation",
            "optimization": "Оптимизация (дни/дней в месяце × ежемесячный платёж) / Optimization",
            "foam_dosing": "Дозирование пенных реагентов / Foam reagent dosing",
            "inhibitor_dosing": "Дозирование ингибирующих реагентов / Inhibitor reagent dosing",
        }
        buckets: dict[str, list] = {k: [] for k in order}
        for it in document.items:
            buckets.setdefault(it.work_group or "", []).append(it)

        groups = []
        for key in order:
            rows = buckets.get(key) or []
            if not rows:
                continue
            out = []
            for n, it in enumerate(rows, start=1):
                out.append({
                    "n": n,
                    "well": it.well_number or "",
                    "period": it.period_label or "",
                    "unit": it.unit or "",
                    "qty": it.quantity or 0,
                    "price": self._fin_fmt(it.price_per_unit),
                    "amount": self._fin_fmt(it.amount),
                    "vat": self._fin_fmt(it.vat_amount),
                    "total": self._fin_fmt(it.amount_with_vat),
                })
            groups.append({"title": titles.get(key, key), "rows": out})

        # Плоский список строк для docxtpl-цикла: название — только в первой строке группы
        flat = []
        for g in groups:
            for i, row in enumerate(g["rows"]):
                flat.append({**row, "name": g["title"] if i == 0 else ""})

        return {
            "rows": flat,
            "act_no": document.doc_number,  # ACT-YY-MM
            "invoice_no": m.get("invoice_no", ""),
            "act_date": (document.period_end.strftime("%d.%m.%Y") if document.period_end else ""),
            "contract_ref": m.get("contract_ref", ""),
            "period_from": document.period_start.strftime("%d.%m.%Y") if document.period_start else "",
            "period_to": document.period_end.strftime("%d.%m.%Y") if document.period_end else "",
            "fin_groups": groups,
            "total_amount": self._fin_fmt(m.get("total_amount")),
            "total_vat": self._fin_fmt(m.get("total_vat")),
            "total_with_vat": self._fin_fmt(m.get("total_with_vat")),
            "words_ru": m.get("total_with_vat_words_ru", ""),
            "words_en": m.get("total_with_vat_words_en", ""),
            "vat_words_ru": m.get("total_vat_words_ru", ""),
            "vat_words_en": m.get("total_vat_words_en", ""),
            "wells_str": ", ".join(m.get("wells", [])),
            **self._decision_context(m),
            **self._signatory_context(m),
        }

    @staticmethod
    def _decision_context(m: dict) -> dict:
        """Строки решений: продолжить (по умолч. все) / прекратить (выбранные)."""
        cont = m.get("continue_wells", m.get("wells", []))
        stop = m.get("stop_wells", [])

        cc = m.get("continue_clause", "3.9")
        sc = m.get("stop_clause", "3.17")

        def phrase(wells, verb, clause):
            if not wells:
                return ""
            head = "На скважине №" if len(wells) == 1 else "На скважинах №№ "
            return f"{head}{', '.join(wells)} {verb} в соответствии с пунктом {clause} Договора."

        def phrase_en(wells, verb, clause):
            if not wells:
                return ""
            head = "At well #" if len(wells) == 1 else "At wells #"
            return f"{head}{', '.join(wells)} {verb} in accordance with clause {clause} of the Contract."

        return {
            "decision_continue": phrase(cont, "продолжить работы по оптимизации/обслуживанию", cc),
            "decision_stop": phrase(stop, "прекратить работы", sc),
            "decision_continue_en": phrase_en(cont, "continue optimization/maintenance work", cc),
            "decision_stop_en": phrase_en(stop, "cease works", sc),
        }

    @staticmethod
    def _signatory_context(m: dict) -> dict:
        """Из header_sigs/sign_sigs → строки шапки (по сторонам) и списки подписей."""
        header = m.get("header_sigs", [])
        sign = m.get("sign_sigs", [])

        def hstr(side, lang):
            key_p, key_n = (f"position_{lang}", f"name_{lang}")
            parts = [f"{s.get(key_p,'')} {s.get(key_n,'')}".strip()
                     for s in header if s.get("side") == side]
            return ", ".join(p for p in parts if p)

        return {
            "header_contractor": hstr("contractor", "ru"),
            "header_customer": hstr("customer", "ru"),
            "header_contractor_en": hstr("contractor", "en"),
            "header_customer_en": hstr("customer", "en"),
            "sign_contractor": [s for s in sign if s.get("side") == "contractor"],
            "sign_customer": [s for s in sign if s.get("side") == "customer"],
        }

    # ==========================================
    # ПЛАН РАБОТ (docx-шаблон + картинки печать/подпись)
    # ==========================================

    # Ассеты по умолчанию (можно переопределить путём в meta: seal_path / signature_path)
    DEFAULT_SEAL_PATH = "backend/static/img/unitool_seal.png"
    DEFAULT_SIGNATURE_PATH = "backend/static/img/verba_signature.png"

    def _prepare_work_plan_context(self, document: Document) -> dict:
        """Текстовый контекст «Плана работ»: Таблица 1.1 + подписанты.
        Печать/подпись накладываются ЗА текст отдельно (`_overlay_seal_signature`)."""
        from backend.services.work_plan_service import TABLE11_KEYS, DEFAULT_SIGS

        m = document.meta or {}
        t = {k: "" for k in TABLE11_KEYS}
        t.update(m.get("table11", {}) or {})

        ctx = {"t": t, "well_no": t.get("well_no", "")}
        for k, default in DEFAULT_SIGS.items():
            ctx[k] = m.get(k) or default
        return ctx

    @staticmethod
    def _overlay_seal_signature(path: str, document: Document) -> None:
        """Наложить печать (4 см) и подпись ЗА текст блока УТВЕРЖДАЮ (правая ячейка
        шапки). Плавающие якоря behindDoc, привязка к абзацу «ФИО» — двигаются
        вместе с блоком. Пропорции сохраняются."""
        from docx import Document as Docx
        from docx.oxml import parse_xml
        from docx.oxml.ns import nsdecls
        from PIL import Image as PILImage

        m = document.meta or {}
        EMU_MM = 36000  # 1 мм
        seal_p = (m.get("seal_path") or DocumentGenerator.DEFAULT_SEAL_PATH)
        sig_p = (m.get("signature_path") or DocumentGenerator.DEFAULT_SIGNATURE_PATH)

        d = Docx(path)
        # правая ячейка шапки (таблица 0, строка 0, ячейка 1) → абзац «ФИО»
        cell = d.tables[0].rows[0].cells[1]
        # абзац с «_____ {ФИО}» — предпоследний непустой (перед строкой даты)
        name_par = None
        for p in cell.paragraphs:
            if "___" in p.text and "  " in p.text:
                name_par = p
                break  # первая строка с подчёркиванием — ФИО, не дата
        anchor_par = name_par or cell.paragraphs[-1]

        def add(img_path, w_mm, h_mm, x_mm, y_mm, zid, name):
            if not img_path or not os.path.exists(img_path):
                return
            rId, _ = d.part.get_or_add_image(img_path)
            cx, cy = int(w_mm * EMU_MM), int(h_mm * EMU_MM)
            x, y = int(x_mm * EMU_MM), int(y_mm * EMU_MM)
            xml = (
                f'<w:drawing {nsdecls("w", "wp", "a", "pic", "r")}>'
                f'<wp:anchor behindDoc="1" distT="0" distB="0" distL="0" distR="0" '
                f'simplePos="0" locked="0" layoutInCell="1" allowOverlap="1" relativeHeight="{zid}">'
                f'<wp:simplePos x="0" y="0"/>'
                f'<wp:positionH relativeFrom="column"><wp:posOffset>{x}</wp:posOffset></wp:positionH>'
                f'<wp:positionV relativeFrom="paragraph"><wp:posOffset>{y}</wp:posOffset></wp:positionV>'
                f'<wp:extent cx="{cx}" cy="{cy}"/>'
                f'<wp:effectExtent l="0" t="0" r="0" b="0"/><wp:wrapNone/>'
                f'<wp:docPr id="{zid}" name="{name}"/><wp:cNvGraphicFramePr/>'
                f'<a:graphic><a:graphicData uri="http://schemas.openxmlformats.org/drawingml/2006/picture">'
                f'<pic:pic><pic:nvPicPr><pic:cNvPr id="{zid}" name="{name}"/><pic:cNvPicPr/></pic:nvPicPr>'
                f'<pic:blipFill><a:blip r:embed="{rId}"/><a:stretch><a:fillRect/></a:stretch></pic:blipFill>'
                f'<pic:spPr><a:xfrm><a:off x="0" y="0"/><a:ext cx="{cx}" cy="{cy}"/></a:xfrm>'
                f'<a:prstGeom prst="rect"><a:avLst/></a:prstGeom></pic:spPr></pic:pic>'
                f'</a:graphicData></a:graphic></wp:anchor></w:drawing>'
            )
            anchor_par.add_run()._r.append(parse_xml(xml))

        # печать 40×40 мм; подпись — 28 мм по ширине, высота по пропорции
        if m.get("include_signature", True):
            try:
                w, h = PILImage.open(sig_p).size
            except Exception:
                w, h = 244, 137
            sig_w = 28.0
            sig_h = sig_w * h / w
            # подпись на подчёркивании: x=5мм, y=-5мм
            add(sig_p, sig_w, sig_h, x_mm=5, y_mm=-5, zid=101, name="signature")
        if m.get("include_seal", True):
            # печать накрывает подпись, не залезает на заголовок: y=-25мм
            add(seal_p, 40.0, 40.0, x_mm=10, y_mm=-25, zid=100, name="seal")

        d.save(path)

    def _docx_template_path(self, document: Document) -> Path:
        """Путь к .docx-шаблону, из которого строится документ. Общий для
        generate_docx и для сигнатуры кэша PDF (_content_signature) — правка
        шаблона обязана инвалидировать кэш."""
        code = getattr(document.doc_type, "code", "")
        default_tpl = ("financial_invoice_template.docx" if code == "financial_invoice"
                       else "financial_act_template.docx")
        tpl_name = getattr(document.doc_type, "docx_template_name", None) or default_tpl
        tpl_path = self.templates_dir / "docx" / tpl_name
        if not tpl_path.exists():
            tpl_path = self.templates_dir / "docx" / default_tpl
        return tpl_path

    def generate_docx(self, document: Document) -> str:
        """.docx по docxtpl-шаблону (реальный файл клиента). Иначе — программно (fallback)."""
        # шаблон по имени из типа; страховка — по коду (чтобы неверное имя в БД
        # не роняло в программный fallback)
        code = getattr(document.doc_type, "code", "")
        # Акты дозирования реагентов — своих .docx-шаблонов клиента нет
        # (docx_template_name=None), поэтому дефолт _docx_template_path()
        # молча подставил бы financial_act_template.docx — перехватываем ДО
        # этого, отдельные программные генераторы (инвариант PARITY с PDF).
        if code == "reagent_expense":
            return self._generate_reagent_expense_docx(document)
        if code == "reagent_dosing_monthly":
            return self._generate_reagent_dosing_monthly_docx(document)
        tpl_path = self._docx_template_path(document)
        if tpl_path.exists():
            from docxtpl import DocxTemplate
            tpl = DocxTemplate(str(tpl_path))
            if code == "work_plan":
                ctx = self._prepare_work_plan_context(document)
            else:
                ctx = self._prepare_financial_act_context(document)
            tpl.render(ctx)
            base_name = document.doc_number.replace("/", "-")
            (self.output_dir / "docx").mkdir(exist_ok=True)
            out = self.output_dir / "docx" / f"{base_name}.docx"
            tpl.save(str(out))
            if code in ("financial_act", "financial_invoice"):
                self._style_work_table(str(out))  # жирные разделители + merge названий групп
                kind = "Счёт-фактура" if code == "financial_invoice" else "Акт"
                self._add_running_footer(
                    str(out), f"{kind} № {document.doc_number} от {ctx.get('act_date', '')}")
            elif code == "work_plan":
                self._overlay_seal_signature(str(out), document)  # печать+подпись ЗА текст
            return f"generated/docx/{out.name}"
        return self._generate_docx_programmatic(document)

    @staticmethod
    def _style_work_table(path: str) -> None:
        """Постобработка таблицы работ: жирная линия перед каждой группой +
        вертикальное объединение ячейки «Наименование» по группам + правила
        вёрстки P1/P2/P3 (CODEMAP.md «Вёрстка актов и счетов-фактур»)."""
        from docx import Document as Docx
        from docx.oxml import OxmlElement
        from docx.oxml.ns import qn
        W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"

        def thick_top(tc):
            tcPr = tc.find(W + "tcPr")
            if tcPr is None:
                tcPr = OxmlElement("w:tcPr"); tc.insert(0, tcPr)
            borders = tcPr.find(W + "tcBorders")
            if borders is None:
                borders = OxmlElement("w:tcBorders"); tcPr.append(borders)
            for old in borders.findall(W + "top"):
                borders.remove(old)
            top = OxmlElement("w:top")
            top.set(qn("w:val"), "single"); top.set(qn("w:sz"), "18")
            top.set(qn("w:space"), "0"); top.set(qn("w:color"), "000000")
            borders.append(top)

        def set_vmerge(tc, restart):
            tcPr = tc.find(W + "tcPr")
            if tcPr is None:
                tcPr = OxmlElement("w:tcPr"); tc.insert(0, tcPr)
            for old in tcPr.findall(W + "vMerge"):
                tcPr.remove(old)
            vm = OxmlElement("w:vMerge")
            if restart:
                vm.set(qn("w:val"), "restart")
            tcPr.append(vm)

        def close_bottom(tc):  # явная нижняя граница ячейки — закрывает merged-колонку,
            tcPr = tc.find(W + "tcPr")   # чтобы её боковые линии не «протекали» вниз
            if tcPr is None:
                tcPr = OxmlElement("w:tcPr"); tc.insert(0, tcPr)
            borders = tcPr.find(W + "tcBorders")
            if borders is None:
                borders = OxmlElement("w:tcBorders"); tcPr.append(borders)
            for old in borders.findall(W + "bottom"):
                borders.remove(old)
            b = OxmlElement("w:bottom")
            b.set(qn("w:val"), "single"); b.set(qn("w:sz"), "6")
            b.set(qn("w:space"), "0"); b.set(qn("w:color"), "000000")
            borders.append(b)

        def _trPr(tr):
            trPr = tr.find(W + "trPr")
            if trPr is None:
                trPr = OxmlElement("w:trPr"); tr.insert(0, trPr)  # w:trPr обязан быть первым
            return trPr

        def cant_split(tr):   # строка не разрывается между страницами
            trPr = _trPr(tr)
            if trPr.find(W + "cantSplit") is None:
                trPr.append(OxmlElement("w:cantSplit"))

        def drop_tbl_header(tr):   # не повторять эту строку как шапку на след. странице
            trPr = tr.find(W + "trPr")
            if trPr is None:
                return
            for old in trPr.findall(W + "tblHeader"):
                trPr.remove(old)

        def keep_next_p(p):   # абзац держится вместе со следующим блоком
            pPr = p.find(W + "pPr")
            if pPr is None:
                pPr = OxmlElement("w:pPr"); p.insert(0, pPr)
            if pPr.find(W + "keepNext") is None:
                pPr.append(OxmlElement("w:keepNext"))

        def keep_next(row):   # держать содержимое строки вместе со следующей строкой
            for tc in row._tr.findall(W + "tc"):
                for p in tc.findall(W + "p"):
                    keep_next_p(p)

        d = Docx(path)
        t = d.tables[1]
        rows = t.rows
        n = len(rows)
        # группы: строка-начало = непустая ячейка «Наименование» (физ. индекс 1); строки 2..n-2 — данные
        starts = []
        for i in range(2, n - 1):
            tcs = rows[i]._tr.findall(W + "tc")
            if len(tcs) > 1 and "".join(tcs[1].itertext()).strip():
                starts.append(i)
        for k, s in enumerate(starts):
            e = (starts[k + 1] - 1) if k + 1 < len(starts) else (n - 2)
            for tc in rows[s]._tr.findall(W + "tc"):  # жирная верхняя линия у всей строки
                thick_top(tc)
            for idx in range(s, e + 1):               # vMerge названия по группе
                tcs = rows[idx]._tr.findall(W + "tc")
                if len(tcs) > 1:
                    set_vmerge(tcs[1], restart=(idx == s))
                    if idx == s:                       # центрировать название по вертикали
                        tcPr = tcs[1].find(W + "tcPr")
                        for old in tcPr.findall(W + "vAlign"):
                            tcPr.remove(old)
                        va = OxmlElement("w:vAlign"); va.set(qn("w:val"), "center")
                        tcPr.append(va)
                    if idx == e:                       # закрыть нижнюю границу merged-ячейки
                        close_bottom(tcs[1])           # (иначе её боковые линии текут вниз)

        if n >= 2:  # жирная линия перед «Всего» + закрыть низ таблицы явной границей
            for tc in rows[n - 1]._tr.findall(W + "tc"):
                thick_top(tc)
                close_bottom(tc)

        # P3: на странице-продолжении повторяем ТОЛЬКО строку номеров колонок
        # (rows[1]), полную шапку с названиями (rows[0]) — не дублируем.
        drop_tbl_header(rows[0]._tr)
        # P1: строка таблицы работ не разрывается между страницами.
        for r in rows:
            cant_split(r._tr)

        # P2: блок подписей атомарен — заголовок «ПОДПИСИ СТОРОН» держится за
        # строкой с подписями, сама строка не рвётся (иначе должность последнего
        # подписанта повисает одна на следующей странице).
        sig_idx = next((i for i, tb in enumerate(d.tables)
                        if tb.rows and "SIGNATURES OF THE PARTIES" in tb.rows[0].cells[0].text), None)
        sig = d.tables[sig_idx] if sig_idx is not None else None
        if sig is not None:
            for r in sig.rows:
                cant_split(r._tr)
            for r in sig.rows[:-1]:
                keep_next(r)
            # шаблон повторяет 2 пустых абзаца после КАЖДОГО подписанта; хвостовые
            # (после последнего) — мёртвая высота, из-за неё блок чаще не влезает
            # в остаток страницы и уезжает на отдельный лист (нарушение P2)
            for c in sig.rows[-1].cells:
                while len(c.paragraphs) > 1 and not c.paragraphs[-1].text.strip():
                    el = c.paragraphs[-1]._p
                    el.getparent().remove(el)
            # Если блок подписей не влез в остаток страницы, он уходит на отдельный
            # лист — лист «только с подписями» недопустим. Привязываем к нему
            # последнюю строку блока выводов: она уедет вместе с подписями, и на
            # последней странице всегда будет текст перед ними.
            if sig_idx:
                body = list(d.element.body)
                j = body.index(sig._tbl) - 1
                while j >= 0 and body[j].tag == W + "p":   # пустые абзацы-разделители
                    keep_next_p(body[j]); j -= 1           # тоже должны ехать следом
                keep_next(d.tables[sig_idx - 1].rows[-1])

        # Хвостовой пустой абзац после последней таблицы выдавливает лишнюю
        # пустую страницу — ужимаем его до 1pt (удалить нельзя: OOXML требует
        # абзац в конце body).
        tail = [c for c in d.element.body if c.tag == W + "p"]
        if tail and not "".join(tail[-1].itertext()).strip():
            pPr = tail[-1].find(W + "pPr")
            if pPr is None:
                pPr = OxmlElement("w:pPr"); tail[-1].insert(0, pPr)
            for old in pPr.findall(W + "spacing"):
                pPr.remove(old)
            sp = OxmlElement("w:spacing")
            sp.set(qn("w:before"), "0"); sp.set(qn("w:after"), "0")
            sp.set(qn("w:line"), "20"); sp.set(qn("w:lineRule"), "exact")
            pPr.append(sp)
            rPr = pPr.find(W + "rPr")
            if rPr is None:
                rPr = OxmlElement("w:rPr"); pPr.append(rPr)
            for old in rPr.findall(W + "sz"):
                rPr.remove(old)
            szel = OxmlElement("w:sz"); szel.set(qn("w:val"), "2")
            rPr.append(szel)
        d.save(path)

    @staticmethod
    def _add_running_footer(path: str, title: str) -> None:
        """Колонтитул на каждой странице: номер+дата документа слева, «стр. N»
        справа — как в СФ (financial_invoice.tex, \\fancyfoot)."""
        from docx import Document as Docx
        from docx.shared import Pt
        from docx.enum.text import WD_TAB_ALIGNMENT
        from docx.oxml import OxmlElement
        from docx.oxml.ns import qn

        d = Docx(path)
        for section in d.sections:
            section.footer.is_linked_to_previous = False
            p = (section.footer.paragraphs[0] if section.footer.paragraphs
                 else section.footer.add_paragraph())
            for r in list(p.runs):
                r._r.getparent().remove(r._r)
            pf = p.paragraph_format
            pf.tab_stops.clear_all()
            pf.tab_stops.add_tab_stop(
                section.page_width - section.left_margin - section.right_margin,
                WD_TAB_ALIGNMENT.RIGHT)
            run = p.add_run(f"{title}\tстр. ")
            run.font.size = Pt(8)
            fld = OxmlElement("w:fldSimple")          # поле PAGE — номер страницы
            fld.set(qn("w:instr"), "PAGE")
            fr = OxmlElement("w:r")
            frPr = OxmlElement("w:rPr")
            fsz = OxmlElement("w:sz"); fsz.set(qn("w:val"), "16")
            frPr.append(fsz); fr.append(frPr)
            ft = OxmlElement("w:t"); ft.text = "1"
            fr.append(ft); fld.append(fr)
            p._p.append(fld)
        d.save(path)

    def _generate_docx_programmatic(self, document: Document) -> str:
        """Fallback: собрать .docx программно (без шаблона клиента)."""
        from docx import Document as Docx
        from docx.shared import Pt
        from docx.enum.text import WD_ALIGN_PARAGRAPH

        ctx = self._prepare_financial_act_context(document)
        d = Docx()

        h = d.add_paragraph()
        h.alignment = WD_ALIGN_PARAGRAPH.CENTER
        r = h.add_run(f"Акт приёма-передачи выполненных работ {document.doc_number} от {ctx['act_date']}\n"
                      f"Act of acceptance of rendered services {document.doc_number} dated {ctx['act_date']}")
        r.bold = True

        d.add_paragraph(
            f"согласно Контракту № {ctx['contract_ref']} / in accordance with Contract no {ctx['contract_ref']}"
        ).alignment = WD_ALIGN_PARAGRAPH.CENTER

        d.add_paragraph(
            "Мы, нижеподписавшиеся, представители заказчика СП ООО «Uz-Kor Gas Chemical» "
            "и представитель подрядчика ООО «UNITOOL», составили настоящий Акт о том, что "
            f"специалистами Исполнителя в период с {ctx['period_from']} по {ctx['period_to']} "
            "были выполнены следующие работы:"
        )

        headers = ["№", "Наименование работ / Name of work", "№ скв", "Период / Period",
                   "Ед. / unit", "К-во", "Цена за ед / Price", "Стоимость / Cost",
                   "НДС 12% / VAT", "С НДС / with VAT"]
        table = d.add_table(rows=1, cols=len(headers))
        table.style = "Table Grid"
        for c, txt in zip(table.rows[0].cells, headers):
            c.paragraphs[0].add_run(txt).bold = True

        for g in ctx["fin_groups"]:
            gr = table.add_row().cells
            gr[0].merge(gr[len(headers) - 1])
            gr[0].paragraphs[0].add_run(g["title"]).bold = True
            for row in g["rows"]:
                cells = table.add_row().cells
                vals = [str(row["n"]), "", row["well"], row["period"], row["unit"],
                        str(row["qty"]), row["price"], row["amount"], row["vat"], row["total"]]
                for cell, v in zip(cells, vals):
                    cell.paragraphs[0].add_run(v)

        tr = table.add_row().cells
        tr[0].merge(tr[6])
        tr[0].paragraphs[0].add_run("Всего / Total").bold = True
        for cell, v in zip(tr[7:], [ctx["total_amount"], ctx["total_vat"], ctx["total_with_vat"]]):
            cell.paragraphs[0].add_run(v).bold = True

        d.add_paragraph(
            f"\nОбщая стоимость работ по акту: {ctx['total_with_vat']} ({ctx['words_ru']}), "
            f"в том числе НДС {ctx['total_vat']} ({ctx['vat_words_ru']})."
        )
        d.add_paragraph(
            f"Total cost of work according to the act: {ctx['total_with_vat']} ({ctx['words_en']}), "
            f"including VAT {ctx['total_vat']} ({ctx['vat_words_en']})."
        )
        if ctx["wells_str"]:
            d.add_paragraph(
                f"По результатам работ: на скважинах №№ {ctx['wells_str']} продолжить работы "
                "по оптимизации/обслуживанию. Стороны претензий не имеют."
            )

        d.add_paragraph("\nПОДПИСИ СТОРОН / SIGNATURES OF THE PARTIES")
        d.add_paragraph("Исполнитель / The Contractor: ____________ Яцкив А. П., Директор / Director")
        d.add_paragraph("Заказчик / The Customer: ____________ Israilov U. T., Председатель Правления")
        d.add_paragraph("____________ Cho Eun Sang, Первый Заместитель Председателя Правления")

        base_name = document.doc_number.replace("/", "-")
        (self.output_dir / "docx").mkdir(exist_ok=True)
        out = self.output_dir / "docx" / f"{base_name}.docx"
        d.save(str(out))
        return f"generated/docx/{out.name}"

    # ==========================================
    # АКТЫ ДОЗИРОВАНИЯ РЕАГЕНТОВ (.docx программно — шаблона клиента нет)
    # ==========================================
    # Контент ОБЯЗАН совпадать со своим PDF (инвариант PARITY, CLAUDE.md):
    # источник данных — document.items, группировка/итоги продублированы из
    # PDF-генераторов backend/routers/documents_pages.py
    # (document_generate_pdf для reagent_expense,
    # _generate_reagent_dosing_monthly_pdf для reagent_dosing_monthly) —
    # при правке PDF-логики обновить и здесь.

    @staticmethod
    def _dosing_act_ctx(document: Document) -> dict:
        """Общие поля шапки акта дозирования: номер/месяц/дата/период/стороны —
        та же fallback-цепочка, что у PDF-генераторов."""
        from calendar import monthrange as _monthrange
        m = document.meta or {}
        theactnum = document.doc_number or f"ID{document.id}"
        theactmonth = (f"{document.period_month:02d}.{document.period_year}"
                       if document.period_month and document.period_year else "")
        theactdate = m.get("act_date") or ""

        ps = m.get("period_start")
        pe = m.get("period_end")
        if not ps and getattr(document, "period_start", None):
            ps = str(document.period_start)
        if not pe and getattr(document, "period_end", None):
            pe = str(document.period_end)
        if (not ps or not pe) and document.period_year and document.period_month:
            last_day = _monthrange(document.period_year, document.period_month)[1]
            ps = str(date(document.period_year, document.period_month, 1))
            pe = str(date(document.period_year, document.period_month, last_day))

        def _fmt_ru(d):
            return d.strftime("%d.%m.%Y") if d else ""

        def _parse_iso(x):
            try:
                return date.fromisoformat(str(x))
            except Exception:
                return None

        return {
            "theactnum": theactnum,
            "theactmonth": theactmonth,
            "theactdate": theactdate,
            "period_start_str": _fmt_ru(_parse_iso(ps)),
            "period_end_str": _fmt_ru(_parse_iso(pe)),
            "field_name": m.get("field_name", "Сургил"),
            "company_executor": m.get("company_executor", "ООО «UNITOOL»"),
            "company_client": m.get("company_client", "СП ООО «Uz-Kor Gas Chemical»"),
        }

    def _generate_reagent_expense_docx(self, document: Document) -> str:
        """.docx акта расхода реагентов по скважине — контент = reagent_expense.tex:
        таблица № | Вид работ | Дата и время вброса | К-во | Тип реагента | Этап,
        «Всего вбросов — N», «Итоги по видам работ» (пенные/ингибирующие)."""
        from docx import Document as Docx
        from docx.enum.text import WD_ALIGN_PARAGRAPH
        from backend.documents.services.reagent_expense import WORK_TYPE_INHIBITOR

        ctx = self._dosing_act_ctx(document)
        theactwell = document.well.number if document.well else ""
        items = sorted(document.items, key=lambda x: x.line_number)

        summary_foam = 0
        summary_inhibitor = 0
        for it in items:
            qty = int(it.quantity or 0)
            if it.work_type == WORK_TYPE_INHIBITOR:
                summary_inhibitor += qty
            else:
                summary_foam += qty

        d = Docx()
        h = d.add_paragraph()
        h.alignment = WD_ALIGN_PARAGRAPH.CENTER
        h.add_run(
            f"Акт №{ctx['theactnum']}-{ctx['theactmonth']}\n"
            f"дозирования реагентов на скважине №{theactwell}\n"
            f"месторождения {ctx['field_name']}\n"
            f"в период с {ctx['period_start_str']} по {ctx['period_end_str']}"
        ).bold = True

        d.add_paragraph(
            f"Дата: {ctx['theactdate']}    Скважина №{theactwell} месторождение {ctx['field_name']}"
        )
        d.add_paragraph(
            f"Мы, нижеподписавшиеся, представитель Исполнителя компании {ctx['company_executor']}"
        )
        d.add_paragraph("_" * 90)
        d.add_paragraph(f"представитель Заказчика {ctx['company_client']}")
        d.add_paragraph("_" * 90)
        d.add_paragraph(
            f"составили настоящий акт о том, что в период с {ctx['period_start_str']} года "
            f"по {ctx['period_end_str']} года на скважине №{theactwell} месторождения "
            f"{ctx['field_name']} были выполнены следующие операции дозирования:"
        )

        headers = ["№", "Вид работ", "Дата и время вброса", "К-во", "Тип реагента", "Этап"]
        table = d.add_table(rows=1, cols=len(headers))
        table.style = "Table Grid"
        for c, txt in zip(table.rows[0].cells, headers):
            c.paragraphs[0].add_run(txt).bold = True

        for it in items:
            cells = table.add_row().cells
            vals = [str(it.line_number), it.work_type or "", it.event_time_str or "",
                    str(it.quantity or 0), it.reagent_name or "", it.stage or ""]
            for cell, v in zip(cells, vals):
                cell.paragraphs[0].add_run(v)

        tr = table.add_row().cells
        tr[0].merge(tr[len(headers) - 1])
        tr[0].paragraphs[0].add_run(f"Всего вбросов — {len(items)}").bold = True

        d.add_paragraph()
        d.add_paragraph().add_run("Итоги по видам работ:").bold = True
        sum_table = d.add_table(rows=1, cols=2)
        sum_table.style = "Table Grid"
        for c, txt in zip(sum_table.rows[0].cells, ["Вид работ", "Сумма (К-во)"]):
            c.paragraphs[0].add_run(txt).bold = True
        for label, val in (("Всего дозирование пенных реагентов", summary_foam),
                           ("Всего дозирование ингибирующих реагентов", summary_inhibitor)):
            cells = sum_table.add_row().cells
            cells[0].paragraphs[0].add_run(label)
            cells[1].paragraphs[0].add_run(str(val))

        d.add_paragraph()
        d.add_paragraph(f"Представитель Исполнителя {ctx['company_executor']}")
        d.add_paragraph("_" * 60)
        d.add_paragraph()
        d.add_paragraph(f"Представитель Заказчика {ctx['company_client']}")
        d.add_paragraph("_" * 45)

        base_name = document.doc_number.replace("/", "-")
        (self.output_dir / "docx").mkdir(exist_ok=True)
        out = self.output_dir / "docx" / f"{base_name}.docx"
        d.save(str(out))
        return f"generated/docx/{out.name}"

    def _generate_reagent_dosing_monthly_docx(self, document: Document) -> str:
        """.docx сводного акта дозирования за месяц — контент =
        reagent_dosing_monthly.tex: 2 таблицы (пенные/ингибирующие),
        № | Скважина | Количество, шт | Тип реагента, «Итого …», «Всего скважин»."""
        from docx import Document as Docx
        from docx.enum.text import WD_ALIGN_PARAGRAPH

        ctx = self._dosing_act_ctx(document)
        m = document.meta or {}
        items = sorted(document.items, key=lambda x: x.line_number)

        rows_by_well: dict[str, dict] = {}
        order: list[str] = []
        for it in items:
            wn = it.well_number or "—"
            if wn not in rows_by_well:
                rows_by_well[wn] = {"foam_qty": 0, "foam_names": "—", "inh_qty": 0, "inh_names": "—"}
                order.append(wn)
            if it.work_group == "inhibitor":
                rows_by_well[wn]["inh_qty"] = int(it.quantity or 0)
                rows_by_well[wn]["inh_names"] = it.reagent_name or "—"
            else:
                rows_by_well[wn]["foam_qty"] = int(it.quantity or 0)
                rows_by_well[wn]["foam_names"] = it.reagent_name or "—"

        total_foam = m.get("total_foam", sum(r["foam_qty"] for r in rows_by_well.values()))
        total_inhibitor = m.get("total_inhibitor", sum(r["inh_qty"] for r in rows_by_well.values()))

        d = Docx()
        h = d.add_paragraph()
        h.alignment = WD_ALIGN_PARAGRAPH.CENTER
        h.add_run(
            f"Акт №{ctx['theactnum']}-{ctx['theactmonth']}\n"
            "дозирования реагентов за месяц (сводный, все скважины)\n"
            f"месторождения {ctx['field_name']}\n"
            f"в период с {ctx['period_start_str']} по {ctx['period_end_str']}"
        ).bold = True

        d.add_paragraph(f"Дата: {ctx['theactdate']}    Месторождение {ctx['field_name']}")
        d.add_paragraph(
            f"Мы, нижеподписавшиеся, представитель Исполнителя компании {ctx['company_executor']}"
        )
        d.add_paragraph("_" * 90)
        d.add_paragraph(f"представитель Заказчика {ctx['company_client']}")
        d.add_paragraph("_" * 90)
        d.add_paragraph(
            f"составили настоящий акт о том, что в период с {ctx['period_start_str']} года "
            f"по {ctx['period_end_str']} года на скважинах месторождения {ctx['field_name']} "
            "были выполнены следующие операции дозирования реагентов:"
        )

        def _add_group_table(title, qty_key, names_key, total_label, total_val):
            d.add_paragraph().add_run(title).bold = True
            table = d.add_table(rows=1, cols=4)
            table.style = "Table Grid"
            for c, txt in zip(table.rows[0].cells, ["№", "Скважина", "Количество, шт", "Тип реагента"]):
                c.paragraphs[0].add_run(txt).bold = True
            n = 0
            for wn in order:
                row = rows_by_well[wn]
                if not row[qty_key]:
                    continue
                n += 1
                cells = table.add_row().cells
                vals = [str(n), wn, str(row[qty_key]), row[names_key] or "—"]
                for cell, v in zip(cells, vals):
                    cell.paragraphs[0].add_run(v)
            if n == 0:
                cells = table.add_row().cells
                cells[0].merge(cells[3])
                cells[0].paragraphs[0].add_run("—")
            tr = table.add_row().cells
            tr[0].merge(tr[1])
            tr[0].paragraphs[0].add_run(total_label).bold = True
            tr[2].paragraphs[0].add_run(str(total_val)).bold = True

        _add_group_table("1. Дозирование пенных реагентов", "foam_qty", "foam_names",
                         "Итого пенных", total_foam)
        d.add_paragraph()
        _add_group_table("2. Дозирование ингибирующих реагентов", "inh_qty", "inh_names",
                         "Итого ингибирующих", total_inhibitor)

        d.add_paragraph()
        d.add_paragraph(f"Всего скважин — {len(rows_by_well)}.")

        d.add_paragraph()
        d.add_paragraph(f"Представитель Исполнителя {ctx['company_executor']}")
        d.add_paragraph("_" * 60)
        d.add_paragraph()
        d.add_paragraph(f"Представитель Заказчика {ctx['company_client']}")
        d.add_paragraph("_" * 45)

        base_name = document.doc_number.replace("/", "-")
        (self.output_dir / "docx").mkdir(exist_ok=True)
        out = self.output_dir / "docx" / f"{base_name}.docx"
        d.save(str(out))
        return f"generated/docx/{out.name}"

    # ==========================================
    # КЭШ PDF ПО ПОДПИСИ ДОКУМЕНТА (финансовый акт / СФ)
    # ==========================================
    # .docx→PDF (LibreOffice) и СФ (xelatex) — тяжёлая конвертация (5-20 с),
    # раньше запускалась при КАЖДОМ открытии превью, даже если акт не менялся
    # с прошлого раза. Кэш: готовый PDF валиден, пока сигнатура совпадает —
    # тогда LibreOffice/xelatex не запускаются вовсе. Хранится sidecar-файлом
    # `<pdf_stem>.sig` рядом с PDF (без миграций/полей БД).
    #
    # В сигнатуру входят: doc_number, updated_at, meta (JSONB), строки items,
    # mtime+размер шаблона (.docx/.tex). updated_at УЖЕ меняется при любом
    # содержательном действии над актом (build_financial_act/
    # financial_doc_status всегда делают `doc.meta = {...}` — переприсвоение,
    # а не мутацию на месте, поэтому onupdate срабатывает) — это покрывает
    # «Пересобрать», правки строк/подписантов/пунктов/курса/решений по
    # скважинам. meta/items хэшируются дополнительно (defense-in-depth), файл
    # шаблона — чтобы правка .docx/.tex-шаблона тоже сбрасывала кэш.

    @staticmethod
    def _item_sig_fields(it) -> dict:
        return {
            "line_number": it.line_number, "work_type": it.work_type, "work_group": it.work_group,
            "well_number": it.well_number, "period_label": it.period_label, "unit": it.unit,
            "quantity": it.quantity, "price_per_unit": str(it.price_per_unit),
            "amount": str(it.amount), "vat_amount": str(it.vat_amount),
            "amount_with_vat": str(it.amount_with_vat),
        }

    def _content_signature(self, document: Document, template_paths: list) -> str:
        """sha256 подписи содержимого документа + шаблона(ов), из которых
        строится PDF. Меняется при ЛЮБОЙ правке — тогда PDF пересобирается."""
        payload = {
            "doc_number": document.doc_number,
            "updated_at": document.updated_at.isoformat() if document.updated_at else None,
            "meta": document.meta or {},
            "items": [self._item_sig_fields(it)
                      for it in sorted(document.items, key=lambda x: x.line_number)],
            "templates": [],
        }
        for p in template_paths:
            try:
                st = p.stat()
                payload["templates"].append([p.name, st.st_mtime_ns, st.st_size])
            except OSError:
                payload["templates"].append([p.name, None, None])
        blob = json.dumps(payload, sort_keys=True, default=str, ensure_ascii=False)
        return hashlib.sha256(blob.encode("utf-8")).hexdigest()

    @staticmethod
    def _sig_path(pdf_path: Path) -> Path:
        return pdf_path.with_suffix(".sig")

    @classmethod
    def _read_cached_sig(cls, pdf_path: Path) -> Optional[str]:
        try:
            return cls._sig_path(pdf_path).read_text(encoding="utf-8").strip() or None
        except OSError:
            return None

    @classmethod
    def _write_sig(cls, pdf_path: Path, sig: str) -> None:
        cls._sig_path(pdf_path).write_text(sig, encoding="utf-8")

    @staticmethod
    def _pdf_looks_valid(path: Path) -> bool:
        """Файл кэша — действительно читаемый PDF, а не обрубок (сборка могла
        оборваться посреди записи)."""
        try:
            size = path.stat().st_size
            if size < 1024:
                return False
            with path.open("rb") as f:
                if f.read(5) != b"%PDF-":
                    return False
                f.seek(max(0, size - 2048))
                return b"%%EOF" in f.read()
        except OSError:
            return False

    @staticmethod
    def _find_soffice() -> str:
        import shutil
        for c in ("soffice", "libreoffice"):
            p = shutil.which(c)
            if p:
                return p
        mac = "/Applications/LibreOffice.app/Contents/MacOS/soffice"
        if os.path.exists(mac):
            return mac
        raise RuntimeError("LibreOffice (soffice) не найден — не могу сделать PDF из .docx")

    def generate_pdf_from_docx(self, document: Document, force: bool = False) -> str:
        """PDF финансового акта = конвертация того же .docx через LibreOffice
        (гарантирует идентичность .docx и PDF — инвариант PARITY).

        Кэш по подписи документа (см. блок «КЭШ PDF ПО ПОДПИСИ ДОКУМЕНТА»):
        если готовый PDF существует и его подпись совпадает — отдаём файл БЕЗ
        повторной генерации .docx и БЕЗ запуска LibreOffice. force=True
        обходит кэш (страховка, не для обычного превью)."""
        import shutil
        import time
        import fcntl
        import logging
        log = logging.getLogger(__name__)

        base_name = document.doc_number.replace("/", "-")
        pdf_dir = (self.output_dir / "pdf").resolve()
        pdf_dir.mkdir(exist_ok=True)
        pdf_path = pdf_dir / f"{base_name}.pdf"
        tpl_path = self._docx_template_path(document)
        # этот модуль тоже участвует в вёрстке (_style_work_table) — его правка
        # обязана инвалидировать кэш, иначе отдаётся старый PDF
        sig = self._content_signature(document, [tpl_path, Path(__file__)])
        rel_name = f"generated/pdf/{pdf_path.name}"

        if (not force and pdf_path.exists() and self._pdf_looks_valid(pdf_path)
                and self._read_cached_sig(pdf_path) == sig):
            if document.pdf_filename != rel_name:  # не трогать атрибут без нужды —
                document.pdf_filename = rel_name    # иначе onupdate сбросит сигнатуру
            return rel_name

        docx_rel = self.generate_docx(document)
        # Все пути абсолютные для надёжности
        docx_path = (Path("backend/static") / docx_rel).resolve()
        temp_dir = (self.output_dir / "temp").resolve()
        temp_dir.mkdir(exist_ok=True)

        # Глобальный лок для сериализации доступа к LibreOffice
        lock_file = temp_dir / "libreoffice.lock"

        max_retries = 3
        last_err = ""

        with open(lock_file, "w") as lf:
            fcntl.flock(lf, fcntl.LOCK_EX)  # Ждём эксклюзивный доступ
            try:
                for attempt in range(max_retries):
                    # Убиваем ВСЕ headless процессы soffice перед каждой попыткой
                    subprocess.run(["pkill", "-9", "-f", "soffice.*headless"],
                                   capture_output=True, timeout=5)
                    time.sleep(0.5)

                    # Удаляем старый PDF если есть
                    if pdf_path.exists():
                        pdf_path.unlink()

                    # Уникальный профиль
                    profile = temp_dir / f"lo_{attempt}"
                    if profile.exists():
                        shutil.rmtree(profile, ignore_errors=True)
                    profile.mkdir(parents=True, exist_ok=True)

                    # LibreOffice на macOS не корректно обрабатывает кириллицу в путях.
                    # Копируем docx во временный файл с ASCII именем, конвертируем,
                    # затем переименовываем PDF в целевое имя.
                    temp_docx = temp_dir / f"_convert_{attempt}.docx"
                    temp_pdf = pdf_dir / f"_convert_{attempt}.pdf"
                    shutil.copy2(docx_path, temp_docx)
                    if temp_pdf.exists():
                        temp_pdf.unlink()

                    cmd = [
                        self._find_soffice(),
                        f"-env:UserInstallation=file://{profile}",
                        "--headless", "--convert-to", "pdf",
                        "--outdir", str(pdf_dir),
                        str(temp_docx),
                    ]
                    log.info("LibreOffice cmd: %s", " ".join(cmd))
                    result = subprocess.run(
                        cmd,
                        stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=60,
                    )
                    log.info("LibreOffice return=%d stdout=%s stderr=%s",
                             result.returncode,
                             result.stdout.decode("utf-8", "ignore")[:300],
                             result.stderr.decode("utf-8", "ignore")[:300])

                    # Даём время на запись файла
                    time.sleep(0.5)

                    # Переименовываем temp PDF → целевое имя
                    if temp_pdf.exists():
                        shutil.move(str(temp_pdf), str(pdf_path))
                        log.info("Moved %s → %s", temp_pdf, pdf_path)
                    else:
                        # Debug: список файлов в pdf_dir
                        pdf_files = list(pdf_dir.glob("*.pdf"))
                        log.warning(
                            "temp_pdf not found: %s, pdf_dir files: %s",
                            temp_pdf, [f.name for f in pdf_files[:10]],
                        )

                    # Чистим временный docx
                    temp_docx.unlink(missing_ok=True)

                    if pdf_path.exists():
                        document.pdf_filename = rel_name
                        shutil.rmtree(profile, ignore_errors=True)
                        self._write_sig(pdf_path, sig)
                        return document.pdf_filename

                    last_err = result.stderr.decode("utf-8", "ignore")
                    if attempt < max_retries - 1:
                        time.sleep(1)

                raise RuntimeError(f"LibreOffice не создал PDF после {max_retries} попыток: {last_err}")
            finally:
                fcntl.flock(lf, fcntl.LOCK_UN)

    def generate_invoice_pdf(self, document: Document, force: bool = False) -> str:
        """PDF счёта-фактуры через xelatex/longtable.

        longtable штатно повторяет на продолжении только строку номеров колонок
        (\\endhead) и не «протекает» вертикальными линиями — то, что недостижимо
        в docx→LibreOffice. Контекст — общий с актом (_prepare_financial_act_context).
        Выгрузка .docx (generate_docx) остаётся отдельно, как редактируемый вариант.

        Кэш по подписи документа — см. generate_pdf_from_docx. force=True
        обходит кэш."""
        from backend.services.daily_report_service import _get_latex_env, _compile_latex, LATEX_TEMPLATES_DIR

        base_name = document.doc_number.replace("/", "-")
        pdf_path = (self.output_dir / "pdf" / f"{base_name}.pdf").resolve()
        tpl_path = LATEX_TEMPLATES_DIR / "financial_invoice.tex"
        sig = self._content_signature(document, [tpl_path])
        rel_name = f"generated/pdf/{pdf_path.name}"

        if (not force and pdf_path.exists() and self._pdf_looks_valid(pdf_path)
                and self._read_cached_sig(pdf_path) == sig):
            if document.pdf_filename != rel_name:  # не трогать атрибут без нужды —
                document.pdf_filename = rel_name    # иначе onupdate сбросит сигнатуру
            return rel_name

        ctx = self._prepare_financial_act_context(document)
        # Формат номера СФ: из doc_number (INV-YY-MM)
        ctx["invoice_label"] = document.doc_number
        env = _get_latex_env()
        tex = env.get_template("financial_invoice.tex").render(**ctx)
        pdf = _compile_latex(tex, base_name)
        document.pdf_filename = rel_name
        self._write_sig(pdf_path, sig)
        return document.pdf_filename

    def _prepare_reagent_expense_context(self, document: Document) -> dict:
        """Подготовить контекст для акта расхода реагентов"""
        # Форматируем даты
        period_start_str = document.period_start.strftime("%d.%m.%Y") if document.period_start else ""
        period_end_str = document.period_end.strftime("%d.%m.%Y") if document.period_end else ""

        # Номер акта (число) и месяц
        doc_num_parts = document.doc_number.split('-')
        act_num = doc_num_parts[-1] if len(doc_num_parts) > 0 else "1"
        act_month = document.metadata.get("act_month_name_ru", "")

        # Номер скважины
        well_number = document.metadata.get("well_number",
                                            str(document.well.number) if document.well and document.well.number else "")

        # Дата акта (последний день периода)
        act_date = period_end_str

        # Подсчёты
        total_injections = len(document.items)
        summary = document.metadata.get("summary_by_type", {})

        return {
            "theactnum": act_num,
            "theactmonth": act_month,
            "theactwell": well_number,
            "theactdate": act_date,
            "period_start_str": period_start_str,
            "period_end_str": period_end_str,
            "total_injections": total_injections,
            "summary_foam": summary.get("foam", 0),
            "summary_inhibitor": summary.get("inhibitor", 0),
            "company_executor": document.metadata.get("company_executor", "ООО «UNITOOL»"),
            "company_client": document.metadata.get("company_client", "СП ООО «Uz-Kor Gas Chemical»"),
            "field_name": document.metadata.get("field_name", "Сургил"),
        }

    def _render_latex_template(self, template_name: str, context: dict) -> str:
        """
        Рендерить LaTeX шаблон

        Args:
            template_name: Имя файла шаблона
            context: Контекст для Jinja2

        Returns:
            str: Рендеренный LaTeX код
        """
        template = self.latex_env.get_template(template_name)
        return template.render(**context)

    def _compile_latex_to_pdf(self, document: Document, latex_source: str) -> str:
        """
        Скомпилировать LaTeX в PDF

        Args:
            document: Объект Document
            latex_source: LaTeX код

        Returns:
            str: Полный путь к PDF файлу
        """
        # Имя файла без расширения
        base_name = f"{document.doc_number.replace('/', '-')}"

        # Временная директория
        temp_dir = self.output_dir / "temp"
        tex_file = temp_dir / f"{base_name}.tex"

        # Сохраняем .tex файл
        with open(tex_file, 'w', encoding='utf-8') as f:
            f.write(latex_source)

        # Компилируем в PDF (xelatex для поддержки русского)
        # Запускаем дважды для правильных ссылок
        # close_fds=False + без cwd= → posix_spawn (избегаем SIGSEGV при fork)
        for _ in range(2):
            result = subprocess.run(
                [_find_xelatex(), '-interaction=nonstopmode',
                 f'-output-directory={temp_dir.resolve()}', str(tex_file.resolve())],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                close_fds=False,
            )

            if result.returncode != 0:
                error_msg = result.stderr.decode('utf-8', errors='ignore')
                raise RuntimeError(f"Ошибка компиляции LaTeX: {error_msg}")

        # Перемещаем PDF в output
        temp_pdf = temp_dir / f"{base_name}.pdf"
        final_pdf = self.output_dir / "pdf" / f"{base_name}.pdf"

        if temp_pdf.exists():
            temp_pdf.rename(final_pdf)
        else:
            raise FileNotFoundError(f"PDF файл не создан: {temp_pdf}")

        # Очищаем временные файлы
        for ext in ['.aux', '.log', '.out', '.tex']:
            temp_file = temp_dir / f"{base_name}{ext}"
            if temp_file.exists():
                temp_file.unlink()

        return str(final_pdf)

    # ==========================================
    # ГЕНЕРАЦИЯ EXCEL
    # ==========================================

    def generate_excel(self, document: Document) -> str:
        """
        Сгенерировать Excel для документа

        Args:
            document: Объект Document

        Returns:
            str: Путь к сгенерированному Excel (относительно static/)
        """
        try:
            from openpyxl import Workbook, load_workbook
            from openpyxl.styles import Font, Alignment, Border, Side
        except ImportError:
            raise ImportError("Установите openpyxl: pip install openpyxl")

        # Получаем имя шаблона
        template_name = document.doc_type.excel_template_name

        if template_name and (self.excel_dir / template_name).exists():
            # Используем шаблон
            wb = load_workbook(self.excel_dir / template_name)
            ws = wb.active
        else:
            # Создаём с нуля
            wb = Workbook()
            ws = wb.active
            ws.title = "Акт"

        # Для акта расхода реагентов
        if document.doc_type.code == 'reagent_expense':
            self._fill_reagent_expense_excel(ws, document)

        # Сохраняем
        base_name = f"{document.doc_number.replace('/', '-')}"
        excel_path = self.output_dir / "excel" / f"{base_name}.xlsx"
        wb.save(excel_path)

        # Сохраняем путь в документ
        document.excel_filename = f"generated/excel/{excel_path.name}"

        return document.excel_filename

    def _fill_reagent_expense_excel(self, ws, document: Document):
        """Заполнить Excel для акта расхода реагентов"""
        from openpyxl.styles import Font, Alignment

        # Заголовок
        ws['A1'] = f"Акт №{document.doc_number}"
        ws['A1'].font = Font(bold=True, size=14)

        ws['A2'] = f"дозирования реагентов на скважине №{document.metadata.get('well_number', '')}"
        ws['A3'] = f"месторождения {document.metadata.get('field_name', 'Сургил')}"
        ws[
            'A4'] = f"в период с {document.period_start.strftime('%d.%m.%Y')} по {document.period_end.strftime('%d.%m.%Y')}"

        # Заголовки таблицы
        row = 6
        headers = ['№', 'Вид работ', 'Дата и время вброса', 'К-во', 'Тип реагента', 'Этап']
        for col, header in enumerate(headers, start=1):
            cell = ws.cell(row=row, column=col, value=header)
            cell.font = Font(bold=True)
            cell.alignment = Alignment(horizontal='center')

        # Данные
        row += 1
        for item in document.items:
            ws.cell(row=row, column=1, value=item.line_number)
            ws.cell(row=row, column=2, value=item.work_type)
            ws.cell(row=row, column=3, value=item.event_time_str)
            ws.cell(row=row, column=4, value=item.quantity)
            ws.cell(row=row, column=5, value=item.reagent_name)
            ws.cell(row=row, column=6, value=item.stage)
            row += 1

        # Итого
        row += 1
        ws.cell(row=row, column=1, value=f"Всего вбросов — {len(document.items)}")
        ws.cell(row=row, column=1).font = Font(bold=True)

        # Ширина колонок
        ws.column_dimensions['A'].width = 5
        ws.column_dimensions['B'].width = 35
        ws.column_dimensions['C'].width = 20
        ws.column_dimensions['D'].width = 8
        ws.column_dimensions['E'].width = 20
        ws.column_dimensions['F'].width = 25