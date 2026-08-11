# ТЗ: История диаметра штуцера (choke_diam_mm) по скважине

Автор: SQLArchitect (MODE = SPEC). Дата: 2026-08-04.
Источник данных — **только ручной ввод оператором**. Авто-backfill из `well_daily` /
журнала работ НЕ проектируется и не реализуется.

---

## 1. Краткое понимание задачи

Сейчас `well_construction.choke_diam_mm` — **одно значение на скважину**, без истории. Запись обновляется через `PUT /api/well/{well_id}/choke` (`app.py:3699`) операцией UPDATE-самой-свежей-строки, то есть **прошлое значение штуцера физически стирается**. Расчёт дебита (`calculate_flow_rate`) использует штуцер как **один скаляр на весь период расчёта**, поэтому пересчёт дебита за прошлый период (напр. скв.61, где до февраля 2026 стоял штуцер 12 мм, а сейчас в БД — 8 мм) **тихо использует неверный (текущий) штуцер** для всей истории — искажает Q задним числом без предупреждения.

Задача: спроектировать интервальную историю штуцера с ручным вводом, контракт чтения «значение на дату T», и то, как это стыкуется с расчётным трактом `flow_rate/`, не ломая существующие вызовы и golden-тест.

---

## 0. Факты, проверенные в коде (аудит перед проектированием)

### 0.1 Факты из задачи — все подтверждены

| Утверждение задачи | Подтверждено | Где |
|---|---|---|
| `well_construction.choke_diam_mm` — одно значение на well_no, ключ TEXT+TRIM, истории нет | ✅ | `backup.sql:349-366` (DDL), PK только `id` (`backup.sql:2059-2060`), **UNIQUE/INDEX по `well_no` отсутствует** |
| `app.py:3700 api_update_choke` — UPDATE самой свежей строки, стирает прошлое | ✅ | `app.py:3699-3747`, реально UPDATE на `id` из `ORDER BY data_as_of DESC NULLS LAST, id DESC LIMIT 1` |
| `data_access.py:55 get_choke_mm(well_id)` — `ORDER BY data_as_of DESC LIMIT 1` | ✅ | `backend/services/flow_rate/data_access.py:55-94` |
| `calculator.py:20 calculate_flow_rate(df, choke_mm: float, cfg)` — скаляр | ✅ | `backend/services/flow_rate/calculator.py:18-56`, `choke_sq = (choke_mm / cfg.C2) ** 2` — единое число на весь df |
| Потребители: `full_pipeline.py:126`, `scenario_service.py:218` (override `FlowScenario.choke_mm`), `summary.py:140`, `report_service.py:207` | ✅ | все 4 точки подтверждены построчно |
| Пример скв.61: choke=8мм/data_as_of=фев.2026, 12мм физически отсутствует в БД | ✅ логически | текущая схема физически не может хранить второе значение |

### 0.2 Структура `well_construction` и все читатели

**DDL** (`backup.sql:349-366`):

```
id SERIAL PK, well_no TEXT NOT NULL (без UNIQUE!), horizon, prod_casing_diam_mm,
prod_casing_depth_m, current_bottomhole_m, perf_intervals_m, tubing_diam_mm,
tubing_shoe_depth_m, packer_depth_m, adapter_depth_m, pattern_stuck_depth_m,
choke_diam_mm NUMERIC(10,2), created_at, updated_at, data_as_of DATE
```

FK на неё — только `well_perforation_interval.well_construction_id` (ON DELETE CASCADE).
**Уникальности по `well_no` нет**, но фактически в данных — ровно одна строка на well_no,
все с `data_as_of = 2025-11-27` (единая массовая загрузка).

**Все реальные читатели `choke_diam_mm` / `choke_mm`:**

1. `flow_rate/data_access.py::get_choke_mm` — единственная обёртка для расчётного тракта.
2. `flow_rate/full_pipeline.py:126`, `flow_rate/scenario_service.py:218` — потребители п.1.
3. `flow_rate/summary.py:18,140` — кладёт значение в summary-словарь (в формулах НЕ участвует).
4. `flow_rate/report_service.py:207` — форматирует в LaTeX-контекст; шаблон
   `templates/latex/flow_analysis_report.tex:60` → `Диаметр штуцера, мм & \VAR{choke_mm}`
   ожидает **голое число**, не строку с единицами.
5. `app.py:3699-3747` — единственная точка **записи**.
6. `app.py:850-859` (`_calc_daily_flow_for_tiles`) — свой прямой SQL (текущее значение).
7. `api/wells.py:91-149` (`get_well_technical_data`) — свой прямой SQL (текущее значение).
8. `work_plan_service.py:84-136` (`build_table11_prefill`) — свой прямой SQL + override
   из `well_daily.choke_mm` (текущее значение для Таблицы 1.1 акта).
9. `services/well_db_load.py:196+` — одноразовый ETL первичной загрузки (не трогаем).
10. `models/flow_analysis.py:36` — `FlowScenario.choke_mm`, override сценария,
    `NULL = авто из well_construction`.
11. `flow_rate/calculator.py:105,23` (`PurgeLossConfig.choke_diameter_m`, default 0.03 м) —
    это **другой штуцер** (штуцер продувки для расчёта потерь при стравливании),
    **не связан** с рабочим штуцером скважины. Не трогаем.

### 0.3 ⚠️ Обнаружено аудитом, НЕ упомянуто в задаче

`backend/services/adaptation_report_service.py:4826-4894` уже содержит **встроенную неполную
попытку** истории штуцера, построенную на предположении, что `well_construction` может
содержать несколько строк на один `well_no`, различаемых по `data_as_of`:

```python
rows = db.execute(text("""
    SELECT choke_diam_mm, data_as_of, id FROM well_construction
    WHERE TRIM(well_no) = :wno AND choke_diam_mm IS NOT NULL
    ORDER BY data_as_of NULLS LAST, id
"""), {"wno": ...}).fetchall()
```

`_choke_for_period(d_from, d_to)` строит текстовую метку («12 → 14 мм (смена)»),
`_choke_num_for_period(d_from, d_to)` — числовое значение на конец периода. Но:

- работает **только для текста подписи** и одного порогового числа в `adapt_stats["choke_mm"]`;
- **сам расчёт дебита в этом файле её НЕ использует** — есть отдельная локальная формула
  `_compute_hourly_flow(hourly, choke_mm, ...)` (~строки 1531-1542, дублирует `calculator.py`),
  получающая **единый `choke_mm`** (строки 3624-3629, `ORDER BY data_as_of DESC ... LIMIT 1`)
  на весь отчёт (Наблюдение + Адаптация + Периоды).

**Вывод:** тот же баг, что описан для скв.61, только в репорт-конструкторе, и там уже лежит
мёртвая заготовка под ту же фичу, не подключённая к расчёту. Правка этого файла **не входит
в обязательный скоуп** (нарушило бы «минимальные изменения»: ~4700 строк, сильно связан
с §3/§4 CODEMAP) — зафиксирована как дубль логики и бэклог-пункт (§10 шаг 11).

**Также подтверждено:** читатели «только текущего значения» (п.6-8 выше + HTML-страница
скважины `app.py:2777-2798`) **не сломаются и не требуют правки**, если колонка
`well_construction.choke_diam_mm` продолжит синхронно отражать «текущее» значение (§9).
Это осознанное решение, а не недосмотр.

---

## 2. Новая таблица истории + обоснование ключа

**Ключ: `well_id INTEGER` (FK → `wells.id`), НЕ `well_no TEXT`.**

| | `well_no TEXT` (как в `well_construction`) | `well_id INTEGER FK` (выбрано) |
|---|---|---|
| Соответствие легаси-контракту `well_construction` | да | нет (новый паттерн) |
| Референциальная целостность | нет (текст, TRIM, без FK) | да, FK на `wells.id` |
| Совпадает с параметром реальных читателей (`get_choke_mm(well_id)`, `scenario.well_id`, роут `/api/well/{well_id}/choke`) | нет — нужен JOIN через `wells.number::text` на каждое чтение | да — прямое использование |
| Риск дублей/пробелов (`' 61'` vs `'61'`) | реальный (везде защищаются TRIM) | нет |

`well_construction` — легаси, ключ по `well_no` завязан на способ первичной загрузки
(Excel/CSV по номеру). Новая таблица создаётся с нуля и не обязана наследовать долг.
Более новые таблицы проекта (`flow_scenario`, `pressure_raw`, `well_channels`) уже используют
`well_id FK → wells.id`. JOIN на `well_construction` по `well_no` остаётся только в одном
месте — сервисе записи (§9).

### DDL

```sql
CREATE EXTENSION IF NOT EXISTS btree_gist;  -- см. риск в §4

CREATE TABLE well_choke_history (
    id              SERIAL PRIMARY KEY,
    well_id         INTEGER NOT NULL REFERENCES wells(id) ON DELETE RESTRICT,

    -- NULL = «неизвестно с какого момента действовало» (см. §3 про backfill).
    -- Семантика диапазона: [valid_from, valid_to) — Кунградские КАЛЕНДАРНЫЕ ДАТЫ
    -- (без времени суток и без UTC-конверсии — оператор вводит день замены штуцера,
    -- не момент; та же гранулярность, что у well_construction.data_as_of).
    valid_from      DATE NULL,
    valid_to        DATE NULL,   -- NULL = действует по сей день

    choke_diam_mm   NUMERIC(10,2) NOT NULL CHECK (choke_diam_mm > 0),

    comment         TEXT NULL,
    created_by      VARCHAR(200) NULL,   -- login из get_current_admin
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at      TIMESTAMPTZ NOT NULL DEFAULT now(),

    CHECK (valid_to IS NULL OR valid_from IS NULL OR valid_to > valid_from),

    valid_range daterange GENERATED ALWAYS AS (
        daterange(valid_from, valid_to, '[)')
    ) STORED
);

CREATE INDEX ix_well_choke_history_well_id_valid_from
    ON well_choke_history (well_id, valid_from);

COMMENT ON TABLE well_choke_history IS
    'История диаметра штуцера по скважине. Заполняется ТОЛЬКО вручную оператором '
    '(через PUT /api/well/{well_id}/choke). Никакого авто-backfill из well_daily '
    'или журнала работ — сознательное решение, не добавлять без нового ТЗ.';
```

`NUMERIC(10,2)`, а не `FLOAT` — единообразие с исходной `well_construction.choke_diam_mm`;
не вносить новый тип данных без причины.

---

## 3. Ручная alembic-миграция + backfill

**Перед миграцией — бэкап БД (`pg_dump`).** `alembic revision --autogenerate` **запрещён**.
Идентификатор ревизии — `wch001` (конвенция проекта: `ra001`, `pm_meta001`, `rc001`, `dcmn001`).

⚠️ **Перед созданием файла миграции выполнить `alembic heads`** — в рабочей копии лежат
незакоммиченные файлы миграций (`dcmn001`, `pm_meta001`, `rc001 2.py`, `so001 2.py` и дубли
с «` 2`» в имени, см. git status). Если голов больше одной — сначала разобраться, иначе
`wch001` присоединится не туда и `alembic upgrade head` тихо не подхватит миграцию.
`down_revision` **не подставляется вслепую** — проверить непосредственно перед IMPLEMENT.

### Backfill (единственный автоматический шаг)

```sql
INSERT INTO well_choke_history
    (well_id, valid_from, valid_to, choke_diam_mm, comment, created_by, created_at, updated_at)
SELECT DISTINCT ON (w.id)
    w.id,
    NULL::date,
    NULL::date,
    wc.choke_diam_mm,
    'миграция wch001: перенос текущего значения well_construction.choke_diam_mm '
        || '(data_as_of=' || COALESCE(wc.data_as_of::text, 'NULL') || ')',
    'migration:wch001',
    now(), now()
FROM well_construction wc
JOIN wells w ON w.number IS NOT NULL AND TRIM(wc.well_no) = w.number::text
WHERE wc.choke_diam_mm IS NOT NULL AND wc.choke_diam_mm > 0
ORDER BY w.id, wc.data_as_of DESC NULLS LAST, wc.id DESC;
```

`ORDER BY w.id, wc.data_as_of DESC NULLS LAST, wc.id DESC` + `DISTINCT ON` — **дословно та же
приоритезация**, что уже используют `get_choke_mm` и `api_update_choke`. Гарантия: сразу после
миграции `get_choke_mm(well_id, at=любая_дата)` возвращает **то же число**, что возвращал
старый `get_choke_mm(well_id)` — миграция сама по себе **не меняет ни одного расчёта**.

### `valid_from` для перенесённого интервала — решение: `NULL`

| Вариант | Следствие |
|---|---|
| `valid_from = data_as_of` (2025-11-27) | Запрос `at` для любой даты раньше (а периоды Наблюдения/Адаптации часто уходят в 2024-2025) не найдёт покрывающего интервала → `ValueError` там, где раньше расчёт проходил. **Регрессия, вносимая миграцией.** |
| `valid_from = '-infinity'` | У типа `DATE` нет литерала `-infinity` (в отличие от `timestamp`) — нужен sentinel `'0001-01-01'`, т.е. магическое число. |
| **`valid_from = NULL`** (выбрано) | `daterange(NULL, x)` = «не ограничено снизу» — штатная семантика PostgreSQL, не самодельный sentinel. Интервал покрывает любую дату вплоть до первого явного изменения. Это **буквально сегодняшнее поведение**, перенесённое без потерь. |

**Следствие, которое нужно явно сообщить пользователю:** отчёты за периоды до 2025-11-27
по-прежнему будут показывать «текущий» штуцер, пока оператор не введёт вручную реальную
историческую точку смены. Миграция не решает «раньше было неверно» — она создаёт возможность
решить это точечным ручным вводом, что и было целью.

**Downgrade:** `DROP TABLE well_choke_history;` (расширение `btree_gist` не дропаем — общий
ресурс БД; его удаление не требуется для отката этой фичи).

---

## 4. Целостность: запрет пересечений + индексы

**Выбор: `EXCLUDE USING gist` (не проверка на уровне сервиса).**

```sql
ALTER TABLE well_choke_history
    ADD CONSTRAINT excl_well_choke_history_no_overlap
    EXCLUDE USING gist (well_id WITH =, valid_range WITH &&);
```

Сервисная проверка без БД-constraint подвержена гонкам (два одновременных запроса на
редактирование интервалов одной скважины), требует ручной блокировки (`SELECT ... FOR UPDATE`)
на каждое изменение и всё равно не даёт гарантии, если кто-то пишет прямым SQL мимо сервиса —
в проекте это обычная практика (см. §0.2 п.6-8). EXCLUDE защищает данные **независимо от пути записи**.

Пары `NULL`-границ обрабатываются нативной семантикой `daterange`: две открытые
«genesis»-записи (`valid_from IS NULL`) на одну скважину считаются пересекающимися
(обе «от -∞») → вторую такую вставить физически нельзя.

⚠️ **Риск, проверить ДО IMPLEMENT:** `CREATE EXTENSION btree_gist` требует прав, которых
может не быть у прикладного пользователя БД на управляемом хостинге. Если вернёт
`permission denied` — **план Б**: убрать `EXCLUDE`, заменить на `UNIQUE (well_id, valid_from)`
+ сервисная проверка пересечения внутри транзакции с `SELECT ... FOR UPDATE` по `well_id`
(единственная точка записи — `set_choke`, §9, так что риск гонки контролируем, но не
гарантирован на уровне БД). Ухудшает гарантию, не блокирует фичу.

**Индекс** `(well_id, valid_from)` — для `get_choke_series` и админ-списков. Точечный поиск
«на дату T» пойдёт через GiST-индекс EXCLUDE-ограничения (`valid_range @> :date`); отдельный
индекс не нужен — таблица маленькая (десятки строк на скважину максимум).

---

## 5. Контракт чтения

Новый модуль `backend/services/well_choke_history_service.py` (не внутри `flow_rate/` —
потребители шире одного пайплайна: уже сейчас 4 независимых прямых SQL-читателя вне `flow_rate/`).

```python
def get_choke_mm(well_id: int, at: date | None = None) -> float | None:
    """
    Диаметр штуцера, действовавший на дату `at` (Кунградский календарный день).
    at=None → сегодня по Кунграду ((utcnow()+5h).date()), НЕ CURRENT_DATE в SQL
              (сервер БД не обязан быть в TZ Кунграда).

    Приоритет поиска:
      1. Интервал well_choke_history, где valid_range @> at.
      2. Если у скважины В ИСТОРИИ ВООБЩЕ НЕТ строк (не мигрирована / новая
         скважина) — fallback на well_construction.choke_diam_mm ("зеркало", §9)
         + log.warning. Временный страховочный путь на период раскатки;
         для скважин, прошедших backfill, никогда не сработает.
      3. Если нет ни в одной из таблиц — None (как и сегодня).

    Fail loud (raise ValueError с текстом, называющим well_id / at / границы
    соседних интервалов), если:
      - история для скважины ЕСТЬ, но `at` попадает в РАЗРЫВ между интервалами;
      - `at` раньше самого раннего известного интервала (genesis-строки с NULL нет).
    Никогда не интерполировать и не тянуть ближайшее значение через разрыв.
    """

def get_choke_series(well_id: int, start: date, end: date) -> list[dict]:
    """
    Интервалы, пересекающие [start, end), обрезанные по границам периода:
    [{"valid_from": date, "valid_to": date | None, "choke_diam_mm": float}, ...]
    отсортированы по valid_from.
    Разрывы внутри [start, end) — та же политика fail loud (единая точка решения).
    """

def set_choke(db, well_id: int, choke_diam_mm: float, valid_from: date,
              comment: str | None, created_by: str | None) -> None:
    """См. §9 — единственная точка записи."""

def format_choke_label(intervals: list[dict]) -> str:
    """
    'N мм' если не менялся, 'A → B мм (смена)' если менялся —
    ПЕРЕИСПОЛЬЗУЕТ формат, уже продублированный в
    adaptation_report_service.py::_choke_for_period. Выносится в общее место,
    чтобы третья копия не появилась (CLAUDE.md: «переиспользуй существующее»).
    """
```

`flow_rate/data_access.py::get_choke_mm(well_id)` **не удаляется** — становится тонкой
обёрткой-делегатом (`return well_choke_history_service.get_choke_mm(well_id, at=None)`),
чтобы существующие импорты (`from .data_access import get_choke_mm`) не требовали правки.

**Почему fail loud, а не fallback на ближайшее значение:** физический параметр, входящий
в формулу дебита, который попадает в отчёт регулятору. Молчаливая подстановка «соседнего»
значения — фабрикация данных, что противоречит инвариантам проекта (false-zeros,
`max_fill_min`, диагностические формулировки: «не знаем → не выдумываем, явно сообщаем»).
Fallback допускается **только** для «истории вообще нет» — это не разрыв в знании, а
«функция ещё не подключена»; там сохранение текущего поведения безопаснее внезапного отказа
у всех скважин в день раскатки.

---

## 6. Влияние на `calculate_flow_rate` (сейчас скаляр)

**Контракт: per-row choke через позиционный `numpy.ndarray`, не посегментный вызов.**

Формула `calculate_flow_rate` уже полностью векторизована (`numpy`, без циклов) — при замене
скалярного `choke_mm` на `ndarray` той же длины, что и `df`, **все операции остаются
корректными поэлементно без единой структурной правки формулы**. Посегментный вызов — лишний
слой (нарезка/склейка df на границах смены штуцера, дублирование `cumulative_flow`/`purge_loss`
кусками) ради результата, который получается одним векторным вызовом.

Единственное изменение в `calculator.py`:

```python
def calculate_flow_rate(df, choke_mm: float | np.ndarray, cfg=DEFAULT_FLOW) -> pd.DataFrame:
    choke_mm = np.asarray(choke_mm, dtype=float)   # НОВАЯ строка: нормализация
    ...                                              # дальше без изменений —
    choke_sq = (choke_mm / cfg.C2) ** 2              # broadcast работает и для
                                                     # скаляра, и для array формы (N,)
```

⚠️ **Обязательное требование к вызывающему коду:** массив должен быть **позиционно** выровнен
по `df.index` (обычный `np.ndarray`, **НЕ** `pd.Series` со своим индексом) — иначе неявное
pandas index-alignment тихо подставит `NaN` там, где индексы не совпали. `np.asarray()` от
Series это не решает — Series превращается в array **на стороне вызывающего**, до передачи,
с обязательной сверкой длины с `len(df)`.

`full_pipeline.py` строит массив после шага 4 (`df.index += 5h`, т.е. уже Кунградские даты):
на каждую строку `df.index[i].date()` ищем действующий интервал через `get_choke_series`
(**один** запрос на весь период + локальное сопоставление по датам, не по SQL-запросу на строку).

### Golden regression test (`backend/tests/test_flow_regression.py`)

- Тестовое окно — март 2026, скважины 128/98/61/95/130. Backfill переносит текущее значение
  как «действует всегда» (`valid_from = NULL`) → март 2026 гарантированно попадает в этот
  единственный интервал. **Сама миграция golden не меняет.**
- Тест **обязательно** прогоняется до и после каждого шага правки `flow_rate/`
  (`pytest backend/tests/test_flow_regression.py -q`). Если числа разошлись хоть на
  `REL_TOL=1e-6 / ABS_TOL=1e-6` — это баг новой логики сопоставления choke↔дата, а не
  «ожидаемо»: golden **не перегенерируется молча**. Перегенерация (`--regen`) допустима
  только если разница объяснена (напр. кто-то параллельно внёс реальную историческую точку
  для одной из 5 скважин) — тогда дельта описывается в коммите/памяти.

---

## 7. Приоритеты значений

```
1. FlowScenario.choke_mm (override сценария, если НЕ NULL)
     → применяется СКАЛЯРОМ на весь сценарий (осознанный ручной override
       "что если штуцер был бы X" — намеренно игнорирует историю).
2. well_choke_history (per-row, по датам) — новый основной источник.
3. well_construction.choke_diam_mm (fallback) — ТОЛЬКО когда у скважины
   в истории нет ни одной строки (переходный период / новая скважина).
```

Прямое расширение существующей семантики `FlowScenario.choke_mm`
(`models/flow_analysis.py:36`, docstring «NULL = авто из well_construction» — меняется только
то, ЧТО стоит за словом «авто»).

---

## 8. Влияние на уже сохранённые снапшоты (snapshot-only)

По инварианту проекта (R1-R5, `project_snapshot_architecture_decision`) сохранённые блоки глав
(`data_snapshot` JSONB) **заморожены**: рендер не ходит в БД повторно (CODEMAP §4, R2). Правка
`well_choke_history` **не может и не должна** ретроактивно менять сохранённые PDF/HTML-блоки —
это следствие snapshot-only архитектуры, не баг (тот же принцип уже применён к маскам давления,
продувкам, вбросам реагента: «правка данных → Пересчитать → Сохранить заново»).

**Решение:** ничего специально «под откат старых снапшотов» не делать. Старые отчёты останутся
с прежним штуцером, пока оператор не нажмёт «Проанализировать» → «Сохранить» заново для
конкретного блока/периода — существующий рабочий процесс, ничего нового не требуется.

**Рекомендация (опциональная, не обязательна для приёмки):** при следующем touch любого
генератора снапшота, использующего choke, дописывать в `params` поле `"choke_source": "history_v1"` —
чтобы отличать снапшоты, посчитанные ДО подключения истории, от посчитанных ПОСЛЕ. Дёшево
(одна строка при сохранении) и облегчает будущий аудит «какие отчёты пересчитать». Оставлено
на усмотрение, не как обязательный пункт.

---

## 9. Целевое поведение `api_update_choke` (`app.py:3699`)

Сейчас: UPDATE самой свежей строки `well_construction` (стирает прошлое).
**Новое поведение — закрыть текущий интервал + открыть новый:**

```
PUT /api/well/{well_id}/choke
body: { choke_diam_mm: float, valid_from?: date (default = сегодня по Кунграду),
        comment?: str }

1. well_no = TRIM(wells.number) как сегодня.
2. Найти текущий ОТКРЫТЫЙ интервал well_choke_history (well_id, valid_to IS NULL).
3. Если choke_diam_mm совпадает со значением открытого интервала — no-op
   (защита от повторных кликов/сабмитов, не плодить нулевые интервалы).
4. Если valid_from <= valid_from открытого интервала — 400 с понятным текстом
   («нельзя открыть интервал раньше начала текущего»); правка ПРОШЛОГО значения —
   отдельная операция редактирования конкретного интервала, не через этот upsert.
5. Транзакция:
   UPDATE well_choke_history SET valid_to = :valid_from WHERE id = <открытый>;
   INSERT INTO well_choke_history (well_id, valid_from=:valid_from, valid_to=NULL,
       choke_diam_mm=:choke, created_by=:current_user, comment=:comment);
   -- Синхронизация "текущего зеркала", чтобы читатели §0.2 п.6-8
   -- (тайлы дашборда, /well/{id}, work_plan, /technical-data) не требовали правки:
   UPDATE well_construction SET choke_diam_mm = :choke, updated_at = now()
       WHERE well_no = :well_no;
6. commit.
```

Если у скважины ещё нет ни одной строки в `well_choke_history` — эндпоинт создаёт
genesis-интервал с `valid_from = NULL` (то же решение, что в backfill), плюс сразу второй
интервал с `valid_from = сегодня`, если новое значение отличается от старого в
`well_construction`; если это первый ввод вообще — одна открытая запись `valid_from=NULL`.

**Отдельная операция «править прошлый интервал»** (изменить `valid_from`/`valid_to`/значение
закрытого интервала, вставить интервал в середину истории) — не часть upsert-эндпоинта,
а административное редактирование строки истории. Контракт данных уже покрыт таблицей и
`EXCLUDE`-ограничением (`UPDATE ... WHERE id = :interval_id` в транзакции; ограничение само
не даст создать пересечение). UI/роут для этого — отдельная задача APIEngineer/UIDesigner,
не входит в SQL-спецификацию, но модель данных её поддерживает без изменений схемы.

---

## 10. План внедрения по шагам

| Шаг | Действие | Критерий приёмки |
|---|---|---|
| 0 | `pg_dump` полной БД | файл бэкапа существует, содержит `well_construction`, `wells`, `flow_scenario` |
| 1 | `alembic heads` — убедиться в единственной голове | ровно одна голова; если больше — сначала разрешить конфликт миграций (WIP-файлы из git status) |
| 2 | Проверить права на `CREATE EXTENSION btree_gist` на **реальной** БД | выполняется без `permission denied`; если нет — переключиться на план Б (§4) ДО написания финальной миграции |
| 3 | Написать миграцию `wch001` (DDL + EXCLUDE/индекс + backfill), применить на staging/копии | `alembic upgrade head` без ошибок; `count(*)` = числу скважин с непустым `choke_diam_mm`; тестовая вставка пересекающегося интервала падает с `exclusion violation` |
| 4 | Прогнать `get_choke_mm(well_id, at=любая_дата)` для всех скважин golden-теста, сравнить со значениями до миграции | значения идентичны для всех 5 скважин на любую дату |
| 5 | Реализовать `well_choke_history_service.py` | проверки трёх политик: (а) нет истории → fallback+warning, (б) разрыв → ValueError с текстом, (в) норма → верное значение на дату |
| 6 | `calculator.py`: `np.asarray` нормализация + golden **до и после** | `pytest backend/tests/test_flow_regression.py -q` — 0 diff |
| 7 | `full_pipeline.py`: построение `choke_arr` из `get_choke_series`, приоритет §7 | golden 0 diff; ручной прогон на staging для скважины с искусственным историческим интервалом даёт отличный, ОБЪЯСНИМЫЙ результат |
| 8 | `scenario_service.py`: подключение, override `FlowScenario.choke_mm` сохраняет приоритет | сценарий с явным `choke_mm` не меняет результат; сценарий с `choke_mm=NULL` подхватывает историю |
| 9 | `summary.py`/`report_service.py`: добавить `choke_changed_during_period`/`choke_intervals` как ДОПОЛНИТЕЛЬНЫЕ поля; `choke_mm` остаётся числом (значение на конец периода); `.tex` **не трогается** | PDF компилируется без правки шаблона; новое поле видно в JSON summary |
| 10 | `api_update_choke` (`app.py:3699`) — переписать на close+open (§9) | два последовательных PUT с разными значениями → 2 строки с правильными `valid_from/valid_to`; `well_construction.choke_diam_mm` синхронно отражает последнее |
| 11 (**бэклог, отдельная задача**) | `adaptation_report_service.py` — убрать дубли `_choke_for_period`/`_choke_num_for_period`/`_compute_hourly_flow`, подключить per-row choke к расчёту дебита отчёта (§0.3) | отдельное ТЗ и приёмка — здесь только зафиксирован факт находки |

---

## 11. Риски и edge cases

1. **`CREATE EXTENSION btree_gist` может быть недоступно** на текущем хостинге (§4) —
   проверить ДО финальной миграции, иначе план ломается на последнем шаге.
2. **Неопределённость `alembic heads`** — в рабочей копии несколько незакоммиченных файлов
   миграций (`dcmn001`, `pm_meta001`, `rc001 2.py`, `so001 2.py` + дубли). Реальная цепочка
   ревизий проверяется непосредственно перед созданием `wch001`, не предполагается заранее.
3. **Разрыв в истории после появления реальных данных** — как только оператор начнёт вносить
   исторические интервалы не «от начала времён», между известными интервалами возможны разрывы
   (скважина стояла на ремонте, штуцер неизвестен). Политика fail loud (§5) намеренно **не**
   маскирует это: расчёт дебита за такой период **упадёт с ошибкой**, пока оператор не заполнит
   разрыв — ожидаемое, а не побочное поведение.
4. **`well_construction.choke_diam_mm` остаётся «текущим зеркалом»** — если кто-то напишет
   прямой `UPDATE well_construction SET choke_diam_mm=...` мимо `set_choke()` (как сейчас и
   происходит), зеркало и история разойдутся молча. Принятый компромисс минимальности
   (не переписывать 4 сторонних читателя), но зафиксирован как известный риск.
5. **`ON DELETE RESTRICT`** — удаление скважины из `wells` при наличии истории штуцера будет
   заблокировано на уровне БД (осознанно: не терять аудиторские данные). Учесть, если где-то
   есть функциональность удаления скважин.
6. **Гранулярность DATE, а не timestamp** — «штуцер поменяли в 14:32» схема не даст. Осознанное
   упрощение: операторский ввод по факту не точнее, чем «в такой-то день».

---

## 12. Проверка (как понять, что всё работает)

1. `pytest backend/tests/test_flow_regression.py -q` — 0 diff сразу после миграции
   (до подключения истории к коду) И после подключения (пока нет новых ручных интервалов).
2. `SELECT well_id, valid_from, valid_to, choke_diam_mm FROM well_choke_history ORDER BY well_id;` —
   по одной открытой (`valid_to IS NULL`) записи на скважину, значения совпадают с текущими
   `well_construction.choke_diam_mm`.
3. Попытка вставить пересекающийся интервал вручную — падает с `exclusion violation`.
4. `curl -X PUT /api/well/{id}/choke` дважды подряд с разными значениями → две записи
   с корректными `valid_from`/`valid_to`; `well_construction` отражает последнее.
5. `get_choke_mm(well_id, at=<дата до 2025-11-27>)` — возвращает fallback (текущее значение)
   + `WARNING` в логе, не падает.
6. После добавления тестового исторического интервала на staging (скв.61: закрыть текущий 8 мм
   с `valid_from='2026-02-01'`, вставить `valid_from=NULL, valid_to='2026-02-01', choke=12`) —
   расчёт дебита за январь 2026 даёт другой, ожидаемо иной результат, чем за март 2026.

---

## 13. Откат

- **Код** — git revert правок в `calculator.py` / `full_pipeline.py` / `scenario_service.py` /
  `summary.py` / `app.py`: все изменения обратно совместимы по сигнатурам (скаляр `float`
  по-прежнему принимается везде).
- **Схема** — `alembic downgrade -1` → `DROP TABLE well_choke_history` (расширение `btree_gist`
  не удаляется — общий ресурс). Читатели «текущего значения» (`well_construction`) откатом
  не затронуты, так как на новую таблицу не переводились.
- ⚠️ **Перед откатом схемы — отдельный бэкап `pg_dump -t well_choke_history`**, если оператор
  уже успел вручную ввести историю: иначе ручной труд теряется безвозвратно.
