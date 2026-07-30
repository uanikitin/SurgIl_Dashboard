"""
plotly_png_service — рендер графиков главы в PNG через headless-браузер.

PDF (LaTeX) и HTML должны содержать ОДНИ И ТЕ ЖЕ графики. Поэтому графики для
PDF не рисуются отдельно (matplotlib), а снимаются с того же рендера, что и
HTML: window.renderChapter(blocks, cfg) из chapter_render.js.

Поток:
  1) блоки скважины (как берёт фронт: /api/customer-daily/blocks);
  2) временная HTML: локальный Plotly + chapter_render.js + вшитые блоки
     + renderChapter(...);
  3) headless Chromium (Playwright) открывает, ждёт отрисовки;
  4) снимаем КАЖДЫЙ график (.js-plotly-plot) по id в PNG;
  5) обрезаем поля; возвращаем {chart_id: png_path}.

Файлы кладутся в out_dir (временная папка сборки) и не хранятся — вызывающий
код чистит папку после компиляции. Дублей не возникает.

CLI (вызов из пайплайна отдельным процессом — изоляция от event-loop):
  python -m backend.services.plotly_png_service --well 17 --out /tmp/build \
      --chapter adaptation --base-url http://127.0.0.1:8000
"""

from __future__ import annotations

import argparse
import hashlib
import json
import logging
import os
import re
import shutil
import time
from datetime import date, datetime
from pathlib import Path

log = logging.getLogger(__name__)


def _json_serial(obj):
    """JSON serializer for objects not serializable by default."""
    if isinstance(obj, (datetime, date)):
        return obj.isoformat()
    raise TypeError(f"Object of type {type(obj).__name__} is not JSON serializable")

ADAPTATION_KINDS = [
    "adaptation_period_analysis",
    "optimal_window",
    "reagent_irv_summary",
    "adaptation_comparison",
    "adaptation_effectiveness",
    "segment_analysis",
    "sensor_customer_comparison",
    "pressure_spectrum",
    "param_correlation",
]

# Виды блоков главы «Отчёт за период» (Шаг 8 мастера, chapter='period').
# Зеркало ADAPTATION_KINDS: те же Plotly-графики (chapter_render.js) снимаются
# headless-браузером для PDF — чтобы PDF и HTML содержали идентичные графики
# (PARITY). period_full_analysis рисует те же диви, что adaptation_period_analysis.
PERIOD_KINDS = [
    "period_full_analysis",
    "period_comparison",
    # «Оценка эффективности» периода — переиспользуем kind adaptation_effectiveness
    # (те же функции/настройки/стили, что в Адаптации), но chapter='period'.
    "adaptation_effectiveness",
    # ИРВ реагентов периода — переиспользуем kind reagent_irv_summary (те же
    # Plotly-графики: круговая вбросов + Score по времени), но chapter='period'.
    "reagent_irv_summary",
    "segment_analysis",
    "segment_comparison",
    "sensor_customer_comparison",
    "pressure_spectrum",
    "param_correlation",
]

# Виды блоков главы «Наблюдение» (Шаг 3 мастера). Те же Plotly-графики
# (chapter_render.js), что в HTML, снимаются headless-браузером для PDF —
# чтобы PDF и HTML содержали идентичные графики (PARITY).
OBSERVATION_KINDS = [
    "observation_analysis",
    "observation_baseline",
    "observation_period",
    "observation_segment",
    "segment_analysis",
    "segment_comparison",
    "sensor_customer_comparison",
    "pressure_spectrum",
    "param_correlation",
    "stability_rose",   # роза нестабильности (глава Заказчик): диви prev-{id}-strose/-strosebar
]

_REPO = Path(__file__).resolve().parents[2]
_STATIC = _REPO / "backend" / "static"
_PLOTLY_JS = _STATIC / "vendor" / "plotly-2.32.0.min.js"
_RENDER_JS = _STATIC / "js" / "chapter_render.js"

# ── Кэш PNG-графиков (per-block) ─────────────────────────────────────────────
# Графики блока детерминированы из его замороженного снапшота + кода рендера
# (chapter_render.js + этот файл + версия Plotly). Ключ = хэш этих входов.
# Пересборка с тем же снапшотом берёт готовый PNG → Chromium НЕ стартует.
# PARITY HTML/PDF держится ключом по снапшоту: PNG для PDF = тот же Plotly, что
# HTML рисует из того же снапшота. Ключ НЕ зависит от .tex-шаблонов и прочего
# render_signature — правка вёрстки отчёта не сбрасывает PNG.
_CHART_CACHE_DIR = _REPO / "backend" / "generated" / "pdf" / "charts"
_CHART_CACHE_CAP = 800           # макс. число закэшированных блоков (LRU по mtime)
_RENDER_PNG_VERSION = "1"        # ручной бэкстоп: бампить при правке логики скриншота
# Префиксы id графиков (chapter_render.js): id всегда «<prefix><block_id>-…».
# ВАЖНО: список должен покрывать ВСЕ префиксы, которые реально использует
# chapter_render.js (adapt-, prcmp-, segprev-, segcmp- — блоки Адаптации/Периода/
# Сегментов), иначе их PNG рендерятся, но НИКОГДА не попадают в manifest.json
# блока (см. _chart_belongs_to) → при повторной сборке пустой manifest.json
# трактуется как «кэш-хит с нулём графиков» и графики блока пропадают навсегда.
_CHART_ID_PREFIXES = ("prev-", "scc-", "ps-", "pc-", "irv-",
                      "adapt-", "prcmp-", "segprev-", "segcmp-")


def _render_fingerprint() -> str:
    """Отпечаток кода, определяющего внешний вид графиков.

    Меняется при правке chapter_render.js / этого модуля / версии Plotly →
    все PNG инвалидируются (нужно для PARITY: график в PDF должен совпадать с
    новым HTML). НЕ включает .tex и прочий render_signature.
    """
    h = hashlib.sha256()
    h.update(_RENDER_PNG_VERSION.encode())
    h.update(_PLOTLY_JS.name.encode())
    for f in (_RENDER_JS, Path(__file__).resolve()):
        try:
            h.update(f.read_bytes())
        except Exception:
            pass
    return h.hexdigest()[:16]


def _block_id_str(block) -> str:
    bid = block.get("id") or block.get("block_id")
    return "" if bid is None else str(bid)


def _block_cache_key(block, fingerprint: str, profile: str = "full", lang: str = "ru") -> str:
    """Ключ кэша PNG блока = хэш(отпечаток кода + id + kind + params + снапшот + профиль + язык).

    profile влияет на РАЗМЕР PNG (brief рисует все графики широкими, см.
    _browser_render_pngs) — обязан входить в ключ, иначе brief получит
    full-размерные PNG из кэша (или молча перезатрёт кэш full своими).

    lang влияет на подписи ВНУТРИ графика (renderChapter рисует их на языке
    report_lang) — обязан входить в ключ, иначе английские PNG будут браться
    из русского кэша (или наоборот).
    """
    h = hashlib.sha256()
    h.update(fingerprint.encode())
    h.update(_block_id_str(block).encode())
    h.update(str(block.get("kind") or "").encode())
    h.update(json.dumps(block.get("params") or {}, sort_keys=True,
                        ensure_ascii=False, default=_json_serial).encode())
    h.update(json.dumps(block.get("data_snapshot") or {}, sort_keys=True,
                        ensure_ascii=False, default=_json_serial).encode())
    h.update(("profile:" + str(profile)).encode())
    h.update(("lang:" + str(lang)).encode())
    return h.hexdigest()


def _chart_prefixes_for_block(block) -> tuple:
    """Возможные префиксы id графиков блока — «<prefix><block_id>-»."""
    bid = _block_id_str(block)
    if not bid:
        return ()
    return tuple(p + bid + "-" for p in _CHART_ID_PREFIXES)


def _chart_belongs_to(chart_id: str, prefixes) -> bool:
    return any(chart_id.startswith(p) for p in prefixes)


def _prune_chart_cache() -> None:
    """LRU-обрезка кэша: держим не более _CHART_CACHE_CAP блок-папок."""
    try:
        dirs = [d for d in _CHART_CACHE_DIR.iterdir() if d.is_dir()]
    except FileNotFoundError:
        return
    if len(dirs) <= _CHART_CACHE_CAP:
        return
    dirs.sort(key=lambda d: d.stat().st_mtime)
    for d in dirs[:len(dirs) - _CHART_CACHE_CAP]:
        shutil.rmtree(d, ignore_errors=True)

_HTML_TMPL = """<!doctype html><html><head><meta charset="utf-8">
<script src="{plotly}"></script>
<script src="{render}"></script>
<style>body{{font-family:'Times New Roman',serif;padding:16px;width:1200px;background:#fff;}}
.js-plotly-plot .svg-container{{position:relative!important;}}
.js-plotly-plot .main-svg{{position:absolute!important;top:0!important;left:0!important;}}
.modebar,.modebar-container{{display:none!important;}}</style>
</head><body><div id="root"></div>
<script>window.__BLOCKS__={blocks_json};</script>
<script>
window.__done=false; window.__err=null;
try {{
  var raw=window.__BLOCKS__||{{}};
  var items=raw.blocks||raw.items||[];
  var blocks=items.map(function(b){{ if(!b.id&&b.block_id)b.id=b.block_id; return b; }});
  var KINDS={kinds_json};
  // Фильтр ТОЛЬКО по kinds — как HTML (без params.chapter)
  blocks=blocks.filter(function(b){{ return KINDS.indexOf(b.kind)!==-1; }});
  // PDF-рендер: все блоки идут в отчёт (in_report=true для renderChapter)
  blocks.forEach(function(b){{ b.in_report=true; }});
  window.__nblocks=blocks.length;
  window.renderChapter(blocks,{{containerId:"root",chapterTitle:"{chapter_title}",reportLang:"{lang}"}});
  window.__done=true;
}} catch(e) {{ window.__err=String(e&&e.stack||e); }}
</script></body></html>
"""

# Заголовок "Глава" — плейсхолдер над плитками (см. chapter_render.js), выводится
# как подпись при рендере графиков в PNG. Локализуется вместе с report_lang
# (см. GLOSSARY_report_en.md «Структура документа»).
_CHAPTER_TITLE_BY_LANG = {"ru": "Глава", "en": "Chapter"}


def _autocrop(path: str, pad: int = 6) -> None:
    try:
        from PIL import Image, ImageChops
    except Exception:
        return
    try:
        im = Image.open(path).convert("RGB")
        bg = Image.new("RGB", im.size, (255, 255, 255))
        diff = ImageChops.difference(im, bg)
        bbox = diff.getbbox()
        if not bbox:
            return
        l, t, r, b = bbox
        l = max(0, l - pad); t = max(0, t - pad)
        r = min(im.width, r + pad); b = min(im.height, b + pad)
        im.crop((l, t, r, b)).save(path)
    except Exception:
        pass


def _browser_render_pngs(blocks_payload, out, scale, timeout_ms, kinds, profile="full", lang="ru"):
    """Снять PNG всех графиков payload через headless Chromium.

    Возвращает {chart_id: png_path в out}. Единственное место, где стартует
    браузер. С тайминг-логами (launch / load+plotly / relayout / screenshots).
    """
    from playwright.sync_api import sync_playwright

    local_plotly = out / "plotly.min.js"
    local_render = out / "chapter_render.js"
    if not local_plotly.exists():
        shutil.copy(_PLOTLY_JS, local_plotly)
    shutil.copy(_RENDER_JS, local_render)

    html = _HTML_TMPL.format(
        plotly="plotly.min.js",
        render="chapter_render.js",
        blocks_json=json.dumps(blocks_payload, ensure_ascii=False, default=_json_serial),
        kinds_json=json.dumps(kinds or ADAPTATION_KINDS),
        chapter_title=_CHAPTER_TITLE_BY_LANG.get(lang, _CHAPTER_TITLE_BY_LANG["ru"]),
        lang=lang,
    )
    html_path = out / "_render.html"
    html_path.write_text(html, encoding="utf-8")

    result = {}
    _t0 = time.perf_counter()
    with sync_playwright() as p:
        b = p.chromium.launch()
        _t_launch = time.perf_counter()
        ctx = b.new_context(device_scale_factor=scale,
                            viewport={"width": 1300, "height": 1600})
        pg = ctx.new_page()
        pg.goto(html_path.as_uri())
        try:
            pg.wait_for_function("window.__done===true || window.__err!==null",
                                 timeout=timeout_ms)
        except Exception:
            pass
        err = pg.evaluate("window.__err")
        if err:
            b.close()
            raise RuntimeError("renderChapter error: " + str(err))
        pg.wait_for_timeout(1200)
        _t_plotly = time.perf_counter()
        # ── Перерендер графиков под ПЕЧАТЬ: размер PNG = целевой ширине в .tex ──
        # Главное: график генерируется СРАЗУ под нужную ширину (а не узким и потом
        # растягивается в LaTeX → мыло/огромные шрифты). И жёстко задаём ширину
        # САМОГО элемента — иначе .js-plotly-plot держит width:100% (≈850px) и
        # скриншот захватывает пустую полосу родителя справа от графика.
        # Классы по ширине отображения: half=0.49\textwidth, mid=0.7, full=1.0.
        # profile="brief" (сокращённый отчёт): .tex вставляет графики БЕЗ height
        # (только width=\textwidth) — высота на странице целиком задаётся пропорцией
        # PNG. Поэтому в brief ВСЕ графики рисуем одной широкой пропорцией (≈4.2:1),
        # кроме сегментного (двухпанельный — Q + простои), для него чуть выше.
        try:
            pg.evaluate(
                """(BRIEF) => {
                  document.querySelectorAll('.js-plotly-plot').forEach(function(el){
                    var id = el.id || '';
                    var half = (/^scc-.*-chart-(q|dp)$/.test(id)) || (/^ps-.*-chart-(ptube|dp)$/.test(id));
                    var mid  = (/^pc-.*-chart$/.test(id));
                    var pie  = (/-pie$/.test(id));              // донат реагентов — квадрат, крупнее
                    var dev  = (/^scc-.*-chart-dev$/.test(id)); // отклонение — уже по ширине, выше
                    var segChart = (/^segprev-.*-qchart$/.test(id)); // сегментный — двухпанельный (Q + простои)
                    // Горизонтальные диаграммы «Оценка эффективности»: число баров
                    // = число периодов и растёт. При фиксированной высоте бары
                    // становятся нитками, а подписи внутри них — нечитаемыми.
                    // Высоту считаем от числа баров, ширину не трогаем.
                    var effDiff = (/-eff-(q|dp|down)$/.test(id));
                    var nBars = 0;
                    if (effDiff) {
                      try {
                        var d0 = (el.data && el.data[0]) || {};
                        var cat = (d0.orientation === 'h') ? d0.y : d0.x;
                        nBars = (cat && cat.length) ? cat.length : 0;
                      } catch (e) { nBars = 0; }
                    }
                    var w, h, ff, tf;
                    if (BRIEF) {
                      // ВАЖНО: ширина не должна превышать контейнер страницы
                      // (body width:1200px, viewport 1300) — иначе элемент
                      // переполняет вёрстку и el.screenshot() зависает.
                      var specCmp = (/^ps-.*-chart-(ptube|dp)-cmp$/.test(id));
                      // Спектры идут 2 в ряд (0.49 ширины). Если рендерить их
                      // широкими, LaTeX ужимает картинку вдвое и подписи
                      // становятся нечитаемыми, а столбики гистограммы —
                      // ниткой. Рендерим ближе к конечному размеру: меньше
                      // пикселей по ширине, больше по высоте, крупнее шрифт.
                      if (specCmp)       { w = 640; h = 470; ff = 15; tf = 16; }
                      else if (segChart) { w = 1180; h = 396; ff = 14; tf = 16; }
                      else if (effDiff && nBars > 0) {
                        // 46 px на бар + место под заголовок и ось X.
                        w = 1180; h = Math.max(300, 46 * nBars + 110); ff = 15; tf = 17;
                      }
                      else               { w = 1180; h = 282; ff = 14; tf = 16; }
                    } else if (pie)       { w = 480;  h = 480; ff = 14; tf = 16; }
                    else if (dev)  { w = 1120; h = 300; ff = 14; tf = 16; }  // полная ширина, ниже исходного (440)
                    else if (half) { w = 560;  h = 380; ff = 13; tf = 14; }
                    else if (mid)  { w = 820;  h = 540; ff = 14; tf = 16; }
                    else           { w = 1120; h = 440; ff = 15; tf = 18; }  // full-width
                    try {
                      var rl = {
                        width: w, height: h, autosize: false,
                        'font.size': ff, 'title.font.size': tf,
                        'font.family': 'Arial, Helvetica, sans-serif'
                      };
                      if (BRIEF && effDiff) {
                        // Бар на всю дорожку категории + подпись внутри бара
                        // не сжимается (иначе цифра в баре нечитаема).
                        rl['bargap'] = 0.25;
                        rl['uniformtext.mode'] = 'show';
                        rl['uniformtext.minsize'] = 12;
                        try { Plotly.restyle(el, { width: 0.82, 'textfont.size': 13 }); } catch (e) {}
                      }
                      if (BRIEF && specCmp) {
                        // ТОЛЬКО спектры: у них легенда стоит сверху (y=1.16) и
                        // налезает на заголовок. Уводим её под график.
                        // ВАЖНО: не применять к остальным графикам — у них своя
                        // выверенная легенда (напр. отцентрованная снизу), и
                        // общий сдвиг ломает композицию.
                        rl['legend.orientation'] = 'h';
                        rl['legend.yanchor'] = 'top';
                        rl['legend.y'] = -0.18;
                        rl['legend.x'] = 0;
                        rl['margin.t'] = 46;
                        rl['margin.b'] = 64;
                      }
                      Plotly.relayout(el, rl);
                    } catch(e) {}
                    // bounding box элемента == ширине графика → нет пустой полосы
                    el.style.width = w + 'px';
                    el.style.maxWidth = w + 'px';
                    el.style.height = h + 'px';
                    el.style.flex = '0 0 ' + w + 'px';
                    el.style.display = 'block';
                  });
                }""",
                profile == "brief",
            )
            pg.wait_for_timeout(800)
        except Exception:
            pass
        _t_relayout = time.perf_counter()
        plots = pg.query_selector_all(".js-plotly-plot")
        for i, el in enumerate(plots):
            cid = el.get_attribute("id") or ("chart_%d" % i)
            png = out / ("chart_%s.png" % cid)
            try:
                el.screenshot(path=str(png))
                _autocrop(str(png))
                # Проверяем что файл реально создан (защита от race condition)
                if png.exists() and png.stat().st_size > 100:
                    result[cid] = str(png)
            except Exception:
                continue
        b.close()
    _t_shots = time.perf_counter()
    log.info(
        "plotly render timing: launch=%.1fs plotly=%.1fs relayout=%.1fs "
        "screenshots=%.1fs (%d charts) total=%.1fs",
        _t_launch - _t0, _t_plotly - _t_launch, _t_relayout - _t_plotly,
        _t_shots - _t_relayout, len(result), _t_shots - _t0,
    )
    return result


def render_chart_pngs(blocks_payload, out_dir, chapter="adaptation",
                      kinds=None, scale=3, timeout_ms=20000, profile="full", lang="ru"):
    """Отрисовать графики главы в PNG. Возвращает {chart_id: png_path}.

    Блок-кэш: PNG каждого блока детерминированы из его снапшота + кода рендера
    (см. _block_cache_key). Уже закэшированные блоки берутся с диска, браузер
    рендерит ТОЛЬКО недостающие. Если всё в кэше — Chromium не стартует.

    profile: "full" (по умолчанию, без изменений) | "brief" — сокращённый
    отчёт: все графики рисуются одной широкой пропорцией (см. _browser_render_pngs).
    Входит в ключ кэша (_block_cache_key), поэтому full/brief PNG не путаются.

    lang: "ru" (по умолчанию) | "en" — подписи внутри графиков (renderChapter).
    Входит в ключ кэша (_block_cache_key), поэтому ru/en PNG не путаются.
    """
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)

    raw = blocks_payload or {}
    items = raw.get("blocks") or raw.get("items") or []
    kinds_set = set(kinds or ADAPTATION_KINDS)
    # Только блоки, которые вообще рисуются (kind в фильтре) — как JS-фильтр.
    render_blocks = [b for b in items if b.get("kind") in kinds_set]

    fp = _render_fingerprint()
    result = {}
    to_render = []          # блоки без кэша → в браузер
    render_meta = []        # (block, key, prefixes) для сохранения после рендера

    for blk in render_blocks:
        key = _block_cache_key(blk, fp, profile, lang)
        cdir = _CHART_CACHE_DIR / key
        manifest = cdir / "manifest.json"
        prefixes = _chart_prefixes_for_block(blk)
        hit = False
        if manifest.exists():
            try:
                mp = json.loads(manifest.read_text(encoding="utf-8"))
                paths = {cid: str(cdir / fn) for cid, fn in mp.items()}
                if all(Path(p).exists() for p in paths.values()):
                    result.update(paths)
                    os.utime(cdir, None)  # LRU: отметить недавнее использование
                    hit = True
            except Exception:
                hit = False
        if not hit:
            to_render.append(blk)
            render_meta.append((blk, key, prefixes))

    if not to_render:
        log.info("plotly PNG cache: %d/%d blocks HIT — Chromium skipped",
                 len(render_blocks), len(render_blocks))
        return result

    # Рендерим только недостающие блоки (payload сужен → браузер быстрее).
    rendered = _browser_render_pngs(
        {"blocks": to_render}, out, scale, timeout_ms, kinds, profile, lang,
    )
    result.update(rendered)

    # Раскладываем свежие PNG по блок-папкам кэша + manifest.
    _CHART_CACHE_DIR.mkdir(parents=True, exist_ok=True)
    for blk, key, prefixes in render_meta:
        if not prefixes:
            continue
        cdir = _CHART_CACHE_DIR / key
        cdir.mkdir(parents=True, exist_ok=True)
        mp = {}
        for cid, src in rendered.items():
            if not _chart_belongs_to(cid, prefixes):
                continue
            fn = re.sub(r"[^A-Za-z0-9_.-]", "_", "chart_%s.png" % cid)
            dst = cdir / fn
            try:
                shutil.copy(src, dst)
                mp[cid] = fn
                result[cid] = str(dst)  # отдаём персистентный путь
            except Exception:
                log.exception("chart cache copy failed: %s", cid)
        try:
            (cdir / "manifest.json").write_text(
                json.dumps(mp, ensure_ascii=False), encoding="utf-8")
        except Exception:
            log.exception("chart cache manifest write failed: %s", key)

    _prune_chart_cache()
    log.info("plotly PNG cache: %d rendered, %d cached; %d block(s) in browser",
             len(rendered), len(render_blocks) - len(to_render), len(to_render))
    return result


_PDF_HTML_TMPL = """<!doctype html><html><head><meta charset="utf-8">
<script src="{plotly}"></script>
<script src="{render}"></script>
<style>
@page {{ size: A4; margin: 14mm 12mm; }}
html,body{{font-family:'Times New Roman',serif;background:#fff;color:#111;}}
body{{margin:0;padding:0;}}
#root{{width:100%;}}
.js-plotly-plot .modebar,.modebar-container{{display:none!important;}}
table{{page-break-inside:auto;}} tr{{page-break-inside:avoid;}}
h1,h2,h3,h4{{page-break-after:avoid;}}
img,.js-plotly-plot{{page-break-inside:avoid;}}
</style>
</head><body><div id="root"></div>
<script>window.__BLOCKS__={blocks_json};</script>
<script>
window.__done=false; window.__err=null;
try {{
  var raw=window.__BLOCKS__||{{}};
  var items=raw.blocks||raw.items||[];
  var blocks=items.map(function(b){{ if(!b.id&&b.block_id)b.id=b.block_id; return b; }});
  var KINDS={kinds_json};
  // Фильтр ТОЛЬКО по kinds — как HTML (без params.chapter)
  blocks=blocks.filter(function(b){{ return KINDS.indexOf(b.kind)!==-1; }});
  // PDF-рендер: все блоки идут в отчёт (in_report=true для renderChapter)
  blocks.forEach(function(b){{ b.in_report=true; }});
  window.__nblocks=blocks.length;
  window.renderChapter(blocks,{{containerId:"root",chapterTitle:{title_json}}});
  window.__done=true;
}} catch(e) {{ window.__err=String(e&&e.stack||e); }}
</script></body></html>
"""


def render_chapter_pdf(blocks_payload, out_pdf, chapter="adaptation",
                       kinds=None, title="Глава", timeout_ms=30000, scale=2):
    """Печать главы в PDF из ТОГО ЖЕ renderChapter(snapshot), что и HTML.

    Единый источник: PDF == HTML по построению (headless Chromium → page.pdf()).
    Возвращает путь к PDF.
    """
    from playwright.sync_api import sync_playwright

    out = Path(out_pdf)
    out.parent.mkdir(parents=True, exist_ok=True)
    work = out.parent
    local_plotly = work / "plotly.min.js"
    local_render = work / "chapter_render.js"
    if not local_plotly.exists():
        shutil.copy(_PLOTLY_JS, local_plotly)
    shutil.copy(_RENDER_JS, local_render)

    html = _PDF_HTML_TMPL.format(
        plotly="plotly.min.js",
        render="chapter_render.js",
        blocks_json=json.dumps(blocks_payload, ensure_ascii=False, default=_json_serial),
        kinds_json=json.dumps(kinds or ADAPTATION_KINDS),
        title_json=json.dumps(title),
    )
    html_path = work / "_chapter_pdf.html"
    html_path.write_text(html, encoding="utf-8")

    with sync_playwright() as p:
        b = p.chromium.launch()
        ctx = b.new_context(device_scale_factor=scale)
        pg = ctx.new_page()
        pg.goto(html_path.as_uri())
        try:
            pg.wait_for_function("window.__done===true || window.__err!==null",
                                 timeout=timeout_ms)
        except Exception:
            pass
        err = pg.evaluate("window.__err")
        if err:
            b.close()
            raise RuntimeError("renderChapter error: " + str(err))
        pg.wait_for_timeout(1500)
        pg.pdf(path=str(out), format="A4", print_background=True,
               margin={"top": "14mm", "bottom": "14mm", "left": "12mm", "right": "12mm"})
        b.close()
    return str(out)


def _fetch_blocks(base_url, well_id):
    import urllib.request
    url = "%s/api/customer-daily/blocks?well_id=%d" % (base_url.rstrip("/"), well_id)
    with urllib.request.urlopen(url, timeout=30) as r:
        return json.loads(r.read().decode("utf-8"))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--well", type=int, required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--chapter", default="adaptation")
    ap.add_argument("--base-url", default="http://127.0.0.1:8000")
    a = ap.parse_args()
    payload = _fetch_blocks(a.base_url, a.well)
    mapping = render_chart_pngs(payload, a.out, chapter=a.chapter)
    print(json.dumps(mapping, ensure_ascii=False))


if __name__ == "__main__":
    main()
