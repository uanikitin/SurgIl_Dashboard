"""Общий помощник: проверка дублей при создании документа (CODEMAP §7).

Проблема, которую он закрывает: генераторы актов молча заводили второй
документ на ту же скважину + тип + дату/период (пример — АПС-30-202603-001
и АПС-30-202603-002, один и тот же приём скважины 30 от 30.03.2026,
оформленный дважды с разницей в три месяца). Теперь при обнаружении
такого дубля показывается страница выбора: «Перезаписать существующий»
(на месте — тот же id/doc_number) или «Создать новый».

Образец подхода — `equipment_documents.equipment_doc_create` (on_duplicate
Form-параметр, страница выбора, ветка overwrite_target). Этот модуль
выносит общую разметку и правило блокировки, чтобы все создатели актов
вели себя одинаково.

Правило блокировки: документы в статусе "signed"/"sent" перезаписи не
подлежат — на странице выбора кнопка «Перезаписать» скрывается, остаётся
только «Создать новый»; при попытке всё же перезаписать такой документ —
HTTPException 400.
"""
from __future__ import annotations

from html import escape as _esc
from typing import Callable, Iterable

from fastapi import HTTPException
from fastapi.responses import HTMLResponse

from backend.documents.models import Document

LOCKED_STATUSES = ("signed", "sent")


def is_locked(doc: Document) -> bool:
    """Подписанный/отправленный документ перезаписи не подлежит."""
    return doc.status in LOCKED_STATUSES


def pick_overwrite_target(
    existing: list[Document],
    *,
    forbid_message: str = (
        "Существующий документ подписан или отправлен — перезапись запрещена"
    ),
) -> Document:
    """Вернуть первый неблокированный документ из `existing` для перезаписи.

    Если все документы в списке заблокированы (signed/sent) — 400.
    """
    target = next((d for d in existing if not is_locked(d)), None)
    if target is None:
        raise HTTPException(status_code=400, detail=forbid_message)
    return target


def duplicate_choice_page(
    *,
    title: str,
    intro_html: str,
    existing: list[Document],
    row_fmt: Callable[[Document], str],
    action_url: str,
    hidden_fields: Iterable[tuple[str, str]],
    cancel_url: str = "/documents",
    noun: str = "документ",
    btn_new_label: str = "Создать новый документ",
) -> HTMLResponse:
    """Страница «уже существует» с двумя кнопками — перезаписать / создать новый.

    `hidden_fields` — список пар (имя, значение), пробрасываемых обратно в
    ту же форму (в т.ч. повторяющиеся ключи для multi-value полей типа
    `well_ids`/`equipment_ids`).
    """
    rows = "".join(f"<li>{row_fmt(d)}</li>" for d in existing)
    locked = [d for d in existing if is_locked(d)]
    lock_note = (
        f"<p style='color:#b91c1c;'>Существующий {noun} подписан или отправлен — "
        "перезапись недоступна, можно только создать новый.</p>"
    ) if locked else ""
    fields = "".join(
        f'<input type="hidden" name="{_esc(k)}" value="{_esc(str(v))}">'
        for k, v in hidden_fields
    )
    btn_ow = "" if locked else (
        '<button name="on_duplicate" value="overwrite" style="padding:10px 18px;'
        'background:#2563eb;color:#fff;border:none;border-radius:8px;cursor:pointer;">'
        'Перезаписать существующий</button>'
    )
    return HTMLResponse(f"""
    <div style="font:15px/1.5 sans-serif;max-width:720px;margin:40px auto;">
      <h2 style="margin:0 0 10px;">{title}</h2>
      {intro_html}
      <ul>{rows}</ul>
      {lock_note}
      <form method="post" action="{action_url}"
            style="display:flex;gap:12px;align-items:center;margin-top:20px;">
        {fields}
        {btn_ow}
        <button name="on_duplicate" value="new" style="padding:10px 18px;background:#0f766e;
          color:#fff;border:none;border-radius:8px;cursor:pointer;">{btn_new_label}</button>
        <a href="{cancel_url}" style="padding:10px 18px;color:#374151;">Отмена</a>
      </form>
    </div>""")
