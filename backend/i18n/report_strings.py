"""Каталог строк отчёта RU→EN.

ПРАВИЛО (см. память проекта): локализация не должна ничего сломать.
Ключ каталога — САМА русская строка. При lang="ru" функция L() возвращает её
без изменений, поэтому русская версия отчёта физически не может измениться:
никакого поиска, никакой подстановки не происходит.

Если перевода нет — возвращается русский оригинал (документ не ломается,
непереведённое место видно глазами и ловится тестом-сторожем).

Применение в генераторах:
    from backend.i18n.report_strings import L
    label = L("Вброс реагента", lang)

Термины согласованы по docs/tz/GLOSSARY_report_en.md.
"""
from __future__ import annotations

# ─────────────────────────── единицы измерения ───────────────────────────
_UNITS = {
    "тыс.м³/сут": "10³ m³/day",
    "тыс. м³/сут": "10³ m³/day",
    "тыс.м3/сут": "10³ m³/day",
    "тыс.м³": "10³ m³",
    "тыс.м3": "10³ m³",
    "кгс/см²": "kgf/cm²",
    "кгс/см2": "kgf/cm²",
    "мин": "min",
    "сут": "days",
    "сут.": "days",
    "ч": "h",
    "шт": "pcs",
    "п.п.": "pp",
    "%": "%",
}

# ─────────────────────────── журнал работ / события ───────────────────────────
_EVENTS = {
    "Вброс реагента": "Reagent injection",
    "Продувка": "Blowdown",
    "продувка": "blowdown",
    "Прочее": "Other",
    "прочее": "other",
    "событие": "event",
    "Начало продувки": "Blowdown start",
    "Набор давления": "Pressure build-up",
    "Остановка продувки": "Blowdown stop",
    "Пуск скважины в линию": "Well start-up to line",
    "Замер давления": "Pressure measurement",
    "Оборудование": "Equipment",
}

# ─────────────────────────── таблица статистики ───────────────────────────
_STATS = {
    "Дебит Q, тыс.м³/сут": "Gas flow rate Q, 10³ m³/day",
    "P трубное, кгс/см²": "Tubing pressure, kgf/cm²",
    "P линейное, кгс/см²": "Flowline pressure, kgf/cm²",
    "Перепад ΔP, кгс/см²": "Differential pressure ΔP, kgf/cm²",
    "Q мед.": "Q med.",
    "Q ср.": "Q avg.",
    "Показатель": "Indicator",
    "Среднее": "Mean",
    "Медиана": "Median",
    "Мин": "Min",
    "Макс": "Max",
    "Итого": "Total",
}

# ─────────────────────────── сравнительная таблица ───────────────────────────
_COMPARE = {
    "УзКорГаз (сводки)": "UzKorGaz (reports)",
    "УзКорГаз": "UzKorGaz",
    "(сводки)": "(reports)",
    "Наблюдение": "Observation",
    "Адаптация": "Adaptation",
    "Оптим.": "Optimum",
    "Этап": "Stage",
    "∆Период": "∆Period",
    "/ Набл.": "/ Obs.",
    "КИВ, %": "RBD, %",
    "КИВ": "RBD",
    "Q медиана": "Q median",
    "Q среднее": "Q mean",
    "Q максимум": "Q maximum",
    "Q накопл.": "Q cumulative",
    "ΔP медиана": "ΔP median",
    "ΔP среднее": "ΔP mean",
    "P трубное мед.": "Tubing pressure med.",
    "P линейное мед.": "Flowline pressure med.",
    "Простой, ч": "Downtime, h",
    "Вбросов реагента": "Reagent injections",
    "вбросов реагента": "reagent injections",
    "Продувок": "Blowdowns",
    "продувок": "blowdowns",
    "Длительность": "Duration",
    "Простой": "Downtime",
    # секции сравнительной таблицы
    "Дебит": "Flow rate",
    "Давления и ΔP": "Pressures and ΔP",
    "Режим работы": "Operating mode",
    # подписи серий в таблице «Оценка эффективности»
    "B2 (Наблюдение)": "B2 (Observation)",
    "Адаптация (ист.)": "Adaptation (hist.)",
    "Период": "Period",
    "P устьевое": "Wellhead pressure",
    "событие": "event",
    "прочее": "other",
    # шапки колонок сравнительной таблицы (LaTeX \shortstack — переводим целиком)
    r"\textbf{\shortstack{УзКорГаз\\(сводки)}}": r"\textbf{\shortstack{UzKorGaz\\(reports)}}",
    r"\textbf{\shortstack{Этап\\Наблюдение}}": r"\textbf{\shortstack{Observation\\stage}}",
    r"\textbf{\shortstack{Этап\\Адаптация}}": r"\textbf{\shortstack{Adaptation\\stage}}",
    r"\textbf{Оптим.}": r"\textbf{Optimum}",
    r"\textbf{Набл.}": r"\textbf{Obs.}",
    r"\textbf{Адапт.}": r"\textbf{Adapt.}",
    r"\textbf{\shortstack{$\Delta$ Адапт.\\/ Набл.}}": r"\textbf{\shortstack{$\Delta$ Adapt.\\/ Obs.}}",
    r"\textbf{\shortstack{$\Delta$ Адапт.\\/ УзКорГаз}}": r"\textbf{\shortstack{$\Delta$ Adapt.\\/ UzKorGaz}}",
    r"\textbf{\shortstack{$\Delta$ Период\\/ Набл.}}": r"\textbf{\shortstack{$\Delta$ Period\\/ Obs.}}",
    r"\textbf{\shortstack{$\Delta$ Период\\/ Адапт.}}": r"\textbf{\shortstack{$\Delta$ Period\\/ Adapt.}}",
    r"\textbf{\shortstack{$\Delta$ Период\\/ УзКорГаз}}": r"\textbf{\shortstack{$\Delta$ Period\\/ UzKorGaz}}",
    r"\textbf{\shortstack{$\Delta$ Оптим.\\/ Набл.}}": r"\textbf{\shortstack{$\Delta$ Optimum\\/ Obs.}}",
    # шапка таблицы наложения спектров
    r"\textbf{Сигнал} & \textbf{Медиана (оп.$\to$тек.)} & \textbf{nIQR (оп.$\to$тек.)} & \textbf{Режим} \\":
        r"\textbf{Signal} & \textbf{Median (ref.$\to$curr.)} & \textbf{nIQR (ref.$\to$curr.)} & \textbf{Regime} \\",
}

# ─────────────────────────── оценка реагента ───────────────────────────
_REAGENT = {
    # категории реакции — по скорости отклика (см. _REACTION_LABEL_RU)
    "быстрая": "fast",
    "медленная": "slow",
    "невысокая": "low",
    "выраженная": "pronounced",
    "умеренная": "moderate",
    "слабо выраженная": "weak",
    "слабая": "weak",
    "высокая": "high",
    "хорошая": "good",
    "средняя": "medium",
    "низкая": "low",
    "мало данных": "insufficient data",
    "недостаточно данных": "insufficient data",
    "нестабильный": "unstable",
    "стабильное удержание": "stable retention",
    "нет роста ΔP": "no ΔP increase",
    "короткий интервал": "short interval",
}

# ─────────────────────────── сегменты и режимы ───────────────────────────
_SEGMENTS = {
    "рост": "rise",
    "Рост": "Rise",
    "снижение": "decline",
    "Снижение": "Decline",
    "стабильно": "stable",
    "Стабильный": "Stable",
    "Резкий рост": "Sharp rise",
    "Резкое снижение": "Sharp decline",
    "Начальный": "Initial",
    "Стабильно": "Stable",
    "Стабильный": "Stable",
    "Падение": "Fall",
    "неопределён": "undefined",
    "Волатильный": "Volatile",
    "Неопределён": "Undefined",
    "устойчивый": "steady",
    "стабильный": "stable",
    "нестабильный": "unstable",
    "КАНДИДАТ на проверку": "CANDIDATE for review",
    "бимодальный": "bimodal",
    "унимодальный": "unimodal",
    "широкий": "wide",
    "узкий": "narrow",
    "регулярный": "regular",
    "нерегулярный": "irregular",
    "умеренно регулярный": "moderately regular",
}

# ─────────────────────────── месяцы (заголовки периодов) ───────────────────────────
MONTHS_EN = {
    "Январь": "January", "Февраль": "February", "Март": "March",
    "Апрель": "April", "Май": "May", "Июнь": "June",
    "Июль": "July", "Август": "August", "Сентябрь": "September",
    "Октябрь": "October", "Ноябрь": "November", "Декабрь": "December",
}

# ─────────────────────────── цельные предложения-шаблоны ───────────────────────────
# Переводятся ЦЕЛИКОМ, а не по кускам: в английском другой порядок слов.
_SENTENCES = {
    "Скважина работала {wh} ч из {total_h} ч периода":
        "The well operated {wh} h out of {total_h} h of the period",
    "Коэффициент использования времени (КИВ) составил {kiv}%":
        "Time utilisation factor (RBD) was {kiv}%",
    "Медианное трубное давление составило {pt} кгс/см²":
        "Median tubing pressure was {pt} kgf/cm²",
    "Медианный дебит {qm} тыс.м³/сут":
        "Median flow rate {qm} 10³ m³/day",
    "Диапазон Q: от {qmin} до {qmax} тыс.м³/сут":
        "Q range: from {qmin} to {qmax} 10³ m³/day",
    "Зафиксировано {dwh} ч простоев":
        "{dwh} h of downtime recorded",
    "{reagents} вбросов реагента":
        "{reagents} reagent injections",
    "{purges} продувок":
        "{purges} blowdowns",
}

# ─────────── таблица «Оценка эффективности» и выводы (LaTeX-метки) ───────────
_EFF_TABLE = {
    r"Дебит $Q$ (медиана), тыс.м$^3$/сут": r"Flow rate $Q$ (median), 10$^3$ m$^3$/day",
    r"Дебит $Q$ (среднее), тыс.м$^3$/сут": r"Flow rate $Q$ (mean), 10$^3$ m$^3$/day",
    r"Перепад $\Delta P$, кгс/см$^2$": r"Differential $\Delta P$, kgf/cm$^2$",
    r"Нерабочее время, ч": "Downtime, h",
    r"КИВ (рабочее время), \%": r"RBD (operating time), \%",
    r"R$^\star$ (Оптимум)": r"R$^\star$ (Optimum)",
    "Вывод по сегментам:": "Segment conclusion:",
    "Оптимум": "Optimum",
    "улучшение": "improvement",
    "ухудшение": "deterioration",
    "без изменений": "no change",
    "нет изменений": "no change",
    "критический": "critical",
    "комбинированный": "combined",
    "устьевое": "wellhead",
    "Начальный": "Initial",
    "R (Адаптация)": "R (Adaptation)",
    # 2-строчные шапки транспонированной таблицы периодов (\shortstack)
    r"\shortstack{$Q$ медиана\\тыс.м$^3$/сут}": r"\shortstack{$Q$ median\\10$^3$ m$^3$/day}",
    r"\shortstack{$Q$ среднее\\тыс.м$^3$/сут}": r"\shortstack{$Q$ mean\\10$^3$ m$^3$/day}",
    r"\shortstack{$\Delta P$\\кгс/см$^2$}": r"\shortstack{$\Delta P$\\kgf/cm$^2$}",
    r"\shortstack{Нерабочее\\время, ч}": r"\shortstack{Downtime\\h}",
    r"\shortstack{КИВ, \%}": r"\shortstack{RBD, \%}",
    # сводная таблица сравнения этапов
    "Q максимум": "Q maximum",
    "Q накопл.": "Q cumulative",
    "тыс.м³/сут": "10³ m³/day",
    "кгс/см²": "kgf/cm²",
}

CATALOG: dict[str, str] = {}
for _part in (_UNITS, _EVENTS, _STATS, _COMPARE, _REAGENT, _SEGMENTS,
              _EFF_TABLE, _SENTENCES):
    CATALOG.update(_part)


def L(ru: str, lang: str = "ru") -> str:
    """Перевод строки отчёта. lang='ru' → возвращает оригинал без изменений."""
    if lang != "en" or not ru:
        return ru
    return CATALOG.get(ru, ru)


def month_en(label: str) -> str:
    """«Отчёт Март 2026» → «Report March 2026». Не нашли месяц — вернём как есть."""
    out = label.replace("Отчёт", "Report")
    for ru, en in MONTHS_EN.items():
        if ru in out:
            return out.replace(ru, en)
    return out

# ─────────── заголовки блоков (приходят из БД/снапшота по-русски) ───────────
# Заголовок = русская фраза + даты: «Сегментный анализ 2026-02-17 — 2026-02-27».
# Переводим ЧАСТИ (фразу-префикс, месяц, суффикс), даты не трогаем.
_TITLE_PARTS = {
    "Спектр распределения давления": "Pressure distribution spectrum",
    "Оценка эффективности": "Effectiveness assessment",
    "Сегментный анализ": "Segment analysis",
    "Сравнение участков": "Segment comparison",
    "Сравнение периодов": "Period comparison",
    "Анализ периода": "Period analysis",
    "Оптимальное окно": "Optimal window",
    "Реагенты": "Reagents",
    "Наблюдение": "Observation",
    "Адаптация": "Adaptation",
    "Базовый период": "Baseline period",
    "Отчёт": "Report",
    "сравнение": "comparison",
    "Данные заказчика": "Customer data",
    "Анализ периода": "Period analysis",
    "Анализ нестабильности": "Instability analysis",
    "Анализ наблюдения": "Observation analysis",
    "Сопоставление LoRa/УзКорГаз": "LoRa/UzKorGaz comparison",
    "Сопоставление LoRa / УзКорГаз": "LoRa / UzKorGaz comparison",
    "Наблюдение за период": "Observation for the period",
    "Анализ данных": "Data analysis",
    "скв.": "well",
    "ПАВ": "surfactant",
}


def title_en(title: str, lang: str = "ru") -> str:
    """Заголовок блока RU→EN. lang='ru' → возвращает оригинал без изменений."""
    if lang != "en" or not title:
        return title
    out = title
    # единицы длительности внутри заголовка: «(16 сут.)» → «(16 days)»
    out = out.replace(" сут.)", " days)").replace(" сут)", " days)")
    for ru, en in sorted(_TITLE_PARTS.items(), key=lambda kv: -len(kv[0])):
        if ru in out:
            out = out.replace(ru, en)
    for ru, en in MONTHS_EN.items():
        if ru in out:
            out = out.replace(ru, en)
    return out


# ─────────── машинные примечания из журнала (events.description) ───────────
# Приложение само записывает в БД строку фиксированной формы
# «[Давления ДО: Труб.=X атм; Лин.=Y атм | ПОСЛЕ: Труб.=Z атм; Лин.=W атм]».
# Это не свободный текст оператора — переводим по образцу, числа не трогаем.
_NOTE_PARTS = (
    ("Давления ДО:", "Pressures BEFORE:"),
    ("ПОСЛЕ:", "AFTER:"),
    ("Труб.=", "Tub.="),
    ("Лин.=", "Line.="),
    (" атм", " atm"),
)


def note_en(note: str, lang: str = "ru") -> str:
    """Машинное примечание журнала RU→EN. lang='ru' → оригинал без изменений."""
    if lang != "en" or not note:
        return note
    out = note
    for ru, en in _NOTE_PARTS:
        out = out.replace(ru, en)
    return out


# ─────────── длительности «3 сут.» / «1 сут. 12 ч» / «5 ч» ───────────
import re as _re

_DUR_RE = ((_re.compile(r"(\d)\s*сут\."), r"\1 days"),
           (_re.compile(r"(\d)\s*ч\b"), r"\1 h"),
           (_re.compile(r"(\d)\s*мин\b"), r"\1 min"))


def dur_en(s: str, lang: str = "ru") -> str:
    """Длительность RU→EN. lang='ru' → оригинал без изменений."""
    if lang != "en" or not s:
        return s
    out = s
    for rx, rep in _DUR_RE:
        out = rx.sub(rep, out)
    return out
