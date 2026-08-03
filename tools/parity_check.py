"""
parity_check — проверка парности содержимого HTML-главы и PDF-главы.

Эталон — HTML (renderChapter). PDF обязан содержать тот же контент.
Скрипт ищет маркеры контента (из чек-листа парности) в обоих документах и
печатает расхождения. Не сверяет вёрстку/стиль — только наличие контента.

Запуск:
  python tools/parity_check.py --html chapter.html --pdf chapter.pdf
Код возврата 0 — расхождений нет; 1 — есть.
"""
from __future__ import annotations
import argparse, re, subprocess, sys, html as _html

# (имя, подстрока, правило)
#   both       — должно быть И в HTML, И в PDF
#   forbid_pdf — НЕ должно быть в PDF (PDF-only мусор / дубль / обёртка)
CHECKS = [
    # Реагенты — плитки
    ("Реагенты: плитка «После группировки»", "После группировки", "both"),
    ("Реагенты: плитка «Типов реагентов»",   "Типов реагентов",   "both"),
    ("Реагенты: плитка «Темп»",              "Темп",              "both"),
    ("Реагенты: плитка «Штуцер»",            "Штуцер",            "both"),
    # Реагенты — «Описание словами»
    ("Реагенты: нарратив «после группировки»","после группировки", "both"),
    ("Реагенты: нарратив «Чаще всего применялся»", "Чаще всего применялся", "both"),
    # Реагенты — таблица 11 колонок
    ("Реагенты: колонка «Деград.»",          "Деград",            "both"),
    ("Реагенты: колонка «Флаги»",            "Флаги",             "both"),
    ("Реагенты: колонка «ΔP прирост»/«gain»","прирост",           "both"),
    # Реагенты — детальная таблица по вбросам
    ("Реагенты: детальная таблица (Дата вброса)", "Дата вброса",  "both"),
    ("Реагенты: детальная таблица (Статус)",    "Статус",         "both"),
    # Сегменты — русские типы
    ("Сегменты: тип «Резкое снижение» (рус.)", "Резкое снижение", "both"),
    ("Сегменты: тип «Начальный» (рус.)",       "Начальный",       "both"),
    # B2→R таблица
    ("Сравнение B2→R: строка «P труб. медиана»", "P труб. медиана", "both"),
    # Выводы
    ("Выводы (оценка эффективности)",          "оценка эффективности", "both"),
    # ─── чего НЕ должно быть в PDF ───
    ("PDF-мусор: английский код «sharp_decline»", "sharp_decline", "forbid_pdf"),
    ("PDF-мусор: английский код «decline»",       "decline",       "forbid_pdf"),
    ("PDF-дубль: короткий нарратив «выделено 2 сегмента»", "выделено 2 сегмента", "forbid_pdf"),
    ("PDF-обёртка: «Рабочие параметры»",          "Рабочие параметры", "forbid_pdf"),
    ("PDF-обёртка: пустой период «01.01.2025»",   "01.01.2025",        "forbid_pdf"),
]

def html_text(p):
    s=open(p,encoding="utf-8",errors="ignore").read()
    s=re.sub(r"<[^>]+>"," ",s)
    return _html.unescape(s)

def pdf_text(p):
    try:
        return subprocess.check_output(["pdftotext","-layout",p,"-"],
                                       stderr=subprocess.DEVNULL).decode("utf-8","ignore")
    except Exception as e:
        print("Не удалось извлечь текст PDF:",e); sys.exit(2)

def main():
    ap=argparse.ArgumentParser()
    ap.add_argument("--html",required=True); ap.add_argument("--pdf",required=True)
    a=ap.parse_args()
    H=html_text(a.html); P=pdf_text(a.pdf)
    fails=0
    print("%-48s %-6s %-6s %s"%("Проверка","HTML","PDF","Итог"))
    print("-"*78)
    for name,sub,rule in CHECKS:
        h=sub.lower() in H.lower(); d=sub.lower() in P.lower()
        if rule=="both":
            ok = (h==d) and h    # есть в обоих
            # если в HTML нет — это не про парность данного well, помечаем n/a
            if not h: status="n/a (нет в HTML)"; ok=True
            else: status="OK" if d else "FAIL: нет в PDF"
        else: # forbid_pdf
            ok = not d
            status="OK" if not d else "FAIL: есть в PDF (убрать)"
        if not ok: fails+=1
        print("%-48s %-6s %-6s %s"%(name[:48], "да" if h else "нет",
                                    "да" if d else "нет", status))
    print("-"*78)
    print("Расхождений:",fails)
    sys.exit(1 if fails else 0)

if __name__=="__main__":
    main()
