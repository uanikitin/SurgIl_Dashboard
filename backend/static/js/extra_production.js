(function () {
  "use strict";

  var rebuildBtn = document.getElementById("ep-rebuild-btn");
  var rebuildStatus = document.getElementById("ep-rebuild-status");
  var exportLink = document.getElementById("ep-export-link");
  var applyMasksEl = document.getElementById("ep-apply-masks");

  function qsFromUrl(extra) {
    var src = new URLSearchParams(window.location.search);
    var qs = new URLSearchParams();
    ["date_from", "date_to", "rate_date"].forEach(function (k) {
      if (src.get(k)) qs.set(k, src.get(k));
    });
    Object.keys(extra || {}).forEach(function (k) { qs.set(k, extra[k]); });
    return qs;
  }

  // ── Показ затрат и прибыли ──
  // По умолчанию скрыты: финакты выписываются с задержкой, за свежие месяцы
  // затрат ещё нет и прибыль там выглядит завышенной. Выбор запоминаем.
  var COSTS_KEY = "extraProduction.showCosts";
  var showCostsEl = document.getElementById("ep-show-costs");
  if (showCostsEl) {
    var saved = localStorage.getItem(COSTS_KEY) === "1";
    showCostsEl.checked = saved;
    document.body.classList.toggle("ep-show-costs", saved);
    showCostsEl.addEventListener("change", function () {
      localStorage.setItem(COSTS_KEY, showCostsEl.checked ? "1" : "0");
      document.body.classList.toggle("ep-show-costs", showCostsEl.checked);
    });
  }

  if (exportLink) {
    exportLink.href = "/api/extra-production/export-excel?" + qsFromUrl().toString();
  }

  // ── Пересчитать (тяжёлый, явный запуск) ──
  if (rebuildBtn) {
    rebuildBtn.addEventListener("click", function () {
      rebuildBtn.disabled = true;
      rebuildBtn.textContent = "⏳ Считаю... до нескольких минут";
      rebuildStatus.textContent = "";
      var qs = qsFromUrl({ apply_masks: applyMasksEl && applyMasksEl.checked ? "true" : "false" });

      fetch("/api/extra-production/rebuild?" + qs.toString(), { method: "POST" })
        .then(function (r) {
          if (!r.ok) throw new Error("HTTP " + r.status);
          return r.json();
        })
        .then(function () { window.location.reload(); })
        .catch(function (err) {
          rebuildBtn.disabled = false;
          rebuildBtn.textContent = "⟳ Пересчитать";
          rebuildStatus.textContent = " · ошибка пересчёта: " + err.message;
        });
    });
  }

  // ── История цены газа и курса ──
  document.querySelectorAll(".ep-price-add").forEach(function (btn) {
    btn.addEventListener("click", function () {
      var kind = btn.getAttribute("data-kind");
      var dateEl = document.querySelector('.ep-price-date[data-kind="' + kind + '"]');
      var valEl = document.querySelector('.ep-price-val[data-kind="' + kind + '"]');
      var value = parseFloat(valEl.value);
      if (!dateEl.value || !value || value <= 0) {
        alert("Укажите дату и значение больше нуля");
        return;
      }
      var qs = new URLSearchParams({
        work_type: kind, value: value, effective_from: dateEl.value,
      });
      fetch("/api/extra-production/price?" + qs.toString(), { method: "POST" })
        .then(function (r) {
          if (!r.ok) throw new Error("HTTP " + r.status);
          window.location.reload();
        })
        .catch(function (err) { alert("Не удалось сохранить: " + err.message); });
    });
  });

  document.querySelectorAll(".ep-price-del").forEach(function (btn) {
    btn.addEventListener("click", function () {
      if (!confirm("Удалить это значение из истории?")) return;
      fetch("/api/extra-production/price/" + btn.getAttribute("data-id"), { method: "DELETE" })
        .then(function (r) {
          if (!r.ok) throw new Error("HTTP " + r.status);
          window.location.reload();
        })
        .catch(function (err) { alert("Не удалось удалить: " + err.message); });
    });
  });

  // ── Общий график накопленной доп. добычи ──
  var chartDataEl = document.getElementById("ep-chart-data");
  var chartData = chartDataEl ? JSON.parse(chartDataEl.textContent)
                              : { labels: [], cumulative_extra: [] };
  var ctx = document.getElementById("ep-chart");
  if (ctx && window.Chart && chartData.labels.length) {
    new Chart(ctx, {
      type: "line",
      data: {
        labels: chartData.labels,
        datasets: [{
          label: "Накопленная доп. добыча, тыс.м³",
          data: chartData.cumulative_extra,
          borderColor: "#0f766e",
          backgroundColor: "rgba(15,118,110,0.1)",
          fill: true, tension: 0.15, pointRadius: 0,
        }],
      },
      options: {
        responsive: true,
        plugins: { legend: { display: false } },
        scales: { x: { ticks: { maxTicksLimit: 12 } }, y: { title: { display: true, text: "тыс.м³" } } },
      },
    });
  }

  // ── Инфографика по каждой скважине ──
  // Строится ЛЕНИВО при раскрытии карточки: скважин десятки, суток тысячи —
  // рисовать всё сразу на загрузке страницы незачем.
  var wellsEl = document.getElementById("ep-wells-data");
  var wells = wellsEl ? JSON.parse(wellsEl.textContent) : [];
  var byId = {};
  wells.forEach(function (w) { byId[w.well_id] = w; });

  var STAGE_COLOR = { "Адаптация": "#0ea5e9", "Оптимизация": "#8b5cf6" };
  var NO_WORK_COLOR = "#f1f5f9";   // работы не велись (нет статуса за эти сутки)
  var NO_DATA_COLOR = "#e5e7eb";   // работы шли, но данных давления нет

  function addDays(iso, n) {
    var d = new Date(iso + "T00:00:00Z");
    d.setUTCDate(d.getUTCDate() + n);
    return d.toISOString().slice(0, 10);
  }

  /**
   * Растянуть сутки скважины на СПЛОШНОЙ календарь от первого до последнего дня.
   * Между этапами бывают перерывы в работах (скв 85 — 184 дня). Категориальная
   * ось Chart.js ставит строки подряд и перерыв не виден: график выглядит
   * непрерывным там, где по скважине не работали. Поэтому в пропуски
   * подставляем сутки-заглушки.
   */
  function calendarDays(days) {
    if (!days.length) return [];
    var byDate = {};
    days.forEach(function (d) { byDate[d.prod_date] = d; });
    var out = [];
    var cur = days[0].prod_date;
    var last = days[days.length - 1].prod_date;
    var guard = 0;
    while (cur <= last && guard++ < 20000) {
      out.push(byDate[cur] || { prod_date: cur, no_work: true });
      cur = addDays(cur, 1);
    }
    return out;
  }

  function buildStrip(w) {
    var strip = document.getElementById("ep-strip-" + w.well_id);
    if (!strip || strip.dataset.built) return;
    strip.dataset.built = "1";
    calendarDays(w.days).forEach(function (d) {
      var i = document.createElement("i");
      if (d.no_work) {
        i.style.background = NO_WORK_COLOR;
        i.title = d.prod_date + " · работы не велись";
      } else {
        var noData = d.q_fact === null || d.q_fact === undefined;
        i.style.background = noData ? NO_DATA_COLOR : (STAGE_COLOR[d.stage] || "#94a3b8");
        // неэффективные сутки (Q не выше базового) — приглушены
        if (!noData && !((d.delta_q || 0) > 0)) i.style.opacity = "0.35";
        i.title = d.prod_date + " · " + d.stage +
                  (noData ? " · нет данных"
                          : " · добыча " + d.q_fact + ", Δ " + (d.delta_q || 0).toFixed(2));
      }
      strip.appendChild(i);
    });
  }

  function buildCharts(w) {
    if (!window.Chart) return;
    var cal = calendarDays(w.days);
    var labels = cal.map(function (d) { return d.prod_date; });

    // накопленное в перерыве не растёт — тянем последнее значение полкой
    var cumRunning = 0;
    var cumData = cal.map(function (d) {
      if (d.extra_cum !== undefined && d.extra_cum !== null) cumRunning = d.extra_cum;
      return cumRunning;
    });

    // Обе оси задаём явно: правая (Δ) обязана совпадать с левой пиксель в
    // пиксель, иначе её ноль не ляжет на линию базы. Верх — как у Chart.js
    // по умолчанию: чуть выше данных, округлённо до 5.
    var base = w.baseline_q_avg === undefined ? null : w.baseline_q_avg;
    var peak = 0;
    w.days.forEach(function (d) {
      if (d.q_fact != null && d.q_fact > peak) peak = d.q_fact;
      if (d.q_base != null && d.q_base > peak) peak = d.q_base;
    });
    var yMax = Math.max(5, Math.ceil(peak * 1.05 / 5) * 5);

    var flowCanvas = document.querySelector('.ep-chart-flow[data-well="' + w.well_id + '"]');
    if (flowCanvas && !flowCanvas.dataset.built) {
      flowCanvas.dataset.built = "1";
      new Chart(flowCanvas, {
        type: "line",
        data: {
          labels: labels,
          datasets: [
            {
              label: "Факт, тыс.м³/сут",
              data: cal.map(function (d) { return d.no_work ? null : d.q_fact; }),
              borderColor: "#0f766e", backgroundColor: "rgba(15,118,110,0.15)",
              fill: "+1", tension: 0.15, pointRadius: 0, spanGaps: false,
            },
            {
              label: "Базовый",
              data: cal.map(function (d) { return d.no_work ? null : d.q_base; }),
              borderColor: "#dc2626", borderDash: [5, 4],
              fill: false, tension: 0, pointRadius: 0, spanGaps: false,
            },
          ],
        },
        options: {
          responsive: true,
          plugins: { legend: { labels: { boxWidth: 12, font: { size: 11 } } } },
          scales: {
            x: { ticks: { maxTicksLimit: 8, font: { size: 10 } } },
            y: { beginAtZero: true, min: 0, max: yMax },
            // Правая ось — та же шкала, сдвинутая на базовый уровень: её ноль
            // приходится ровно на красную линию базы, деления читаются как Δ.
            // includeBounds:false — иначе Chart.js подписывает дробные края
            // диапазона (+42.337 / −27.663).
            y1: base === null ? { display: false } : {
              position: "right", display: true,
              min: -base, max: yMax - base,
              grid: { drawOnChartArea: false },
              ticks: {
                font: { size: 10 }, includeBounds: false,
                callback: function (v) { return (v > 0 ? "+" : "") + v; },
              },
              title: { display: true, text: "Δ к базовому", font: { size: 10 } },
            },
          },
        },
      });
    }

    var cumCanvas = document.querySelector('.ep-chart-cum[data-well="' + w.well_id + '"]');
    if (cumCanvas && !cumCanvas.dataset.built) {
      cumCanvas.dataset.built = "1";
      new Chart(cumCanvas, {
        type: "line",
        data: {
          labels: labels,
          datasets: [{
            label: "Накоплено, тыс.м³",
            data: cumData,
            borderColor: "#2563eb", backgroundColor: "rgba(37,99,235,0.12)",
            fill: true, tension: 0.15, pointRadius: 0,
          }],
        },
        options: {
          responsive: true,
          plugins: { legend: { display: false } },
          scales: { x: { ticks: { maxTicksLimit: 8, font: { size: 10 } } }, y: { beginAtZero: true } },
        },
      });
    }
  }

  document.querySelectorAll("details.ep-well").forEach(function (det) {
    det.addEventListener("toggle", function () {
      if (!det.open) return;
      var w = byId[parseInt(det.getAttribute("data-well"), 10)];
      if (!w) return;
      buildStrip(w);
      buildCharts(w);
    });
  });
})();
