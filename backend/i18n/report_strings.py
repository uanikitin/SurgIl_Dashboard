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

CATALOG: dict[str, str] = {}
for _part in (_UNITS, _EVENTS, _STATS, _COMPARE, _REAGENT, _SEGMENTS, _SENTENCES):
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
