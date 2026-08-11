/**
 * pressure_masks.js — Chart.js graph with mask annotations,
 * drag-select for manual mask creation, CRUD operations.
 */
(function () {
  "use strict";

  // ─── Constants ───
  const API_MASKS = "/api/pressure-masks";
  const API_CHART = "/api/pressure/chart";

  const PROBLEM_COLORS = {
    sensor_fault:          { bg: "rgba(239,68,68,0.18)",   border: "#ef4444",  label: "Неисправность датчика" },
    comm_loss:             { bg: "rgba(249,115,22,0.18)",  border: "#f97316",  label: "Потеря связи" },
    pipeline_maintenance:  { bg: "rgba(59,130,246,0.18)",  border: "#3b82f6",  label: "Профилактика трубопровода" },
    gsp_switch:            { bg: "rgba(99,102,241,0.18)",  border: "#6366f1",  label: "Переключение ГСП" },
    well_shutdown:         { bg: "rgba(107,114,128,0.18)", border: "#6b7280",  label: "Скважина не работала" },
    gdis:                  { bg: "rgba(139,92,246,0.18)",  border: "#8b5cf6",  label: "ГДИС / Простой" },
    hydrate:               { bg: "rgba(168,85,247,0.18)",  border: "#a855f7",  label: "Гидраты" },
    purge:                 { bg: "rgba(20,184,166,0.18)",  border: "#14b8a6",  label: "Продувка" },
    degradation:           { bg: "rgba(234,179,8,0.18)",   border: "#eab308",  label: "Деградация датчика" },
    manual:                { bg: "rgba(156,163,175,0.18)", border: "#9ca3af",  label: "Ручная коррекция" },
  };

  const METHOD_LABELS = {
    interpolate_noise: "Интерполяция + шум",
    bridge_median:     "Мост по медиане (робастно)",
    interpolate:       "Линейная интерполяция",
    delta_reconstruct: "По хорошему датчику + ΔP",
    delta_noise:       "По хорошему датчику + ΔP + шум",
    seasonal_reconstruct: "Сезонная реконструкция (STL)",
    spectral_reconstruct: "Спектральная реконструкция (FFT)",
    exclude:           "Исключить (NaN)",
    zero_flow:         "Дебит = 0",
    zero_all:          "Простой (все = 0)",
    note:              "Только метка",
    median_3d:         "Медиана (3 дня)",
    median_1d:         "Медиана (1 день)",
  };

  // ─── State ───
  let chart = null;
  let masks = [];
  let candidates = [];      // raw candidates from auto-detect
  let groupedCandidates = []; // after merge
  let selectedMaskId = null;
  let selectMode = false;
  let dragStart = null;      // for drag-select

  // ─── DOM refs ───
  const $well       = document.getElementById("pmWell");
  const $dateFrom   = document.getElementById("pmDateFrom");
  const $dateTo     = document.getElementById("pmDateTo");
  const $load       = document.getElementById("pmLoad");
  const $autoDetect = document.getElementById("pmAutoDetect");
  const $selectMode = document.getElementById("pmSelectMode");
  const $resetZoom  = document.getElementById("pmResetZoom");
  const $canvas     = document.getElementById("pmChart");
  const $status     = document.getElementById("pmStatus");
  const $maskList   = document.getElementById("pmMaskList");
  const $candidateList = document.getElementById("pmCandidateList");
  const $detail     = document.getElementById("pmDetail");
  const $mergeGap   = document.getElementById("pmMergeGap");

  // Detail form
  const $dtStart     = document.getElementById("pmDtStart");
  const $dtEnd       = document.getElementById("pmDtEnd");
  const $problemType = document.getElementById("pmProblemType");
  const $sensor      = document.getElementById("pmSensor");
  const $method      = document.getElementById("pmMethod");
  const $methodHint  = document.getElementById("pmMethodHint");
  const $reason      = document.getElementById("pmReason");
  const $maskId      = document.getElementById("pmMaskId");
  const $detailTitle = document.getElementById("pmDetailTitle");
  const $saveMask    = document.getElementById("pmSaveMask");
  const $cancelMask  = document.getElementById("pmCancelMask");
  const $deleteMask  = document.getElementById("pmDeleteMask");

  // ─── Init ───
  setDefaultDates();
  applyUrlParams();
  const METHOD_HINTS = {
    interpolate_noise:
      "Прямая линия между робастными якорями (медиана 30 мин чистых данных) + шум.\n" +
      "Нули и спайки у границ маски отбрасываются — устойчиво к ложным нулям LoRa.\n" +
      "Шум оценивается по 6ч чистых данных перед маской (MAD, робастно).\n" +
      "Параметр «Шум»: 0 = гладкая линия, 1 = естественный уровень, 2-3 = усиленный.\n" +
      "Рекомендуется для: коротких пропусков (до 6-12ч), потеря связи.",
    bridge_median:
      "Мост по медиане: робастная медиана 60 мин чистых данных с каждой стороны\n" +
      "+ линейная интерполяция + лёгкий шум. Игнорирует нули и спайки в буфере.\n" +
      "Шире окно якоря → надёжнее при грязных границах (частые ложные нули LoRa).\n" +
      "Рекомендуется для: когда «Интерполяция + шум» даёт провалы из-за мусора у границ.",
    interpolate:
      "Прямая линия между робастными якорями (без шума). Максимально гладкая.\n" +
      "Нули и спайки у границ маски отбрасываются автоматически.\n" +
      "Рекомендуется для: очень коротких пропусков (<1ч), интервалы между замерами.",
    delta_reconstruct:
      "Восстанавливает один датчик через второй + медиана ΔP (перепад давления).\n" +
      "Медиана ΔP рассчитывается за 24ч до проблемы.\n" +
      "Рекомендуется для: сбой одного из двух датчиков, когда второй работает корректно.",
    seasonal_reconstruct:
      "STL-разложение: тренд + сезонность + шум.\n" +
      "Тренд: привязан к реальным значениям на границах маски.\n" +
      "Сезонность: период автоматически из интервалов вбросов реагентов.\n" +
      "Параметр «Шум»: амплитуда оценивается из исходных 1-мин данных.\n" +
      "  0 = гладкая, 1 = естественный, 2-5 = усиленный.\n" +
      "Параметр «Смещение»: сдвиг всей кривой вверх/вниз (атм).\n" +
      "Рекомендуется для: длительных пропусков (>12ч), где важно сохранить ритм скважины.",
    spectral_reconstruct:
      "FFT-разложение: тренд + частотные полосы из эталона.\n" +
      "Тренд: линейная регрессия по данным ДО и ПОСЛЕ пропуска.\n" +
      "Эталонное окно: участок с типичными колебаниями, спектр копируется.\n" +
      "Частотные полосы: 2-5 диапазонов частот (медленные → быстрые).\n" +
      "Амплитуда: масштаб колебаний (0.5 = сглаженно, 1.0 = как эталон, 2.0 = усиленно).\n" +
      "Используйте «Авто» для автоматического выбора окна перед пропуском.\n" +
      "Рекомендуется для: сложных колебаний с несколькими периодами.",
    exclude:
      "Полностью убирает данные (NaN). Пропуски заполняются ближайшим значением.\n" +
      "Рекомендуется для: явно ошибочные данные, которые нельзя восстановить.",
    median_3d:
      "Заменяет весь участок одним значением — медианой за 3 дня до проблемы.\n" +
      "Рекомендуется для: длительные аномалии с примерно постоянным уровнем давления.",
    median_1d:
      "Заменяет участок медианой за 1 день до проблемы.\n" +
      "Рекомендуется для: кратковременные сбои (до 6ч).",
    zero_all:
      "Обнуляет все давления на выбранном участке.\n" +
      "Скважина не работала: ГДИС, ремонт, консервация, передача на исследование.\n" +
      "Используйте affected_sensor='both' для обнуления обоих датчиков.",
    note:
      "Не изменяет данные — только ставит метку на графике.\n" +
      "Используйте для пояснений: что происходило на скважине в этот период.\n" +
      "Текст пояснения вводите в поле «Примечание».",
  };
  const $noiseGroup  = document.getElementById("pmNoiseGroup");
  const $noiseFactor = document.getElementById("pmNoiseFactor");
  const $noiseLabel  = document.getElementById("pmNoiseLabel");

  const $seasonalGroup  = document.getElementById("pmSeasonalGroup");
  const $trainWindow    = document.getElementById("pmTrainWindow");
  const $offset         = document.getElementById("pmOffset");
  const $offsetLabel    = document.getElementById("pmOffsetLabel");
  const $seasonalPeriod = document.getElementById("pmSeasonalPeriod");
  const $seasonalPeriodLabel = document.getElementById("pmSeasonalPeriodLabel");
  const $seasonalStrength = document.getElementById("pmSeasonalStrength");
  const $seasonalStrengthLabel = document.getElementById("pmSeasonalStrengthLabel");
  const $noiseFloor     = document.getElementById("pmNoiseFloor");
  const $noiseFloorLabel = document.getElementById("pmNoiseFloorLabel");
  const $noiseFreq      = document.getElementById("pmNoiseFreq");
  const $noiseFreqLabel = document.getElementById("pmNoiseFreqLabel");
  const $refStart       = document.getElementById("pmRefStart");
  const $refEnd         = document.getElementById("pmRefEnd");
  const $refClear       = document.getElementById("pmRefClear");

  // Spectral reconstruct controls
  const $spectralGroup  = document.getElementById("pmSpectralGroup");
  const $numBands       = document.getElementById("pmNumBands");
  const $numBandsLabel  = document.getElementById("pmNumBandsLabel");
  const $amplitudeScale = document.getElementById("pmAmplitudeScale");
  const $amplitudeScaleLabel = document.getElementById("pmAmplitudeScaleLabel");
  const $spectralRefStart = document.getElementById("pmSpectralRefStart");
  const $spectralRefEnd = document.getElementById("pmSpectralRefEnd");
  const $spectralRefAuto = document.getElementById("pmSpectralRefAuto");
  const $spectralRefSelect = document.getElementById("pmSpectralRefSelect");

  // Preview controls
  const $preview = document.getElementById("pmPreview");
  const $autoPreview = document.getElementById("pmAutoPreview");
  let previewData = null;  // {points: [...], raw_points: [...]}
  let refSelectMode = false;  // режим выбора эталонного окна мышкой
  let refSelectStart = null;  // первый клик для ref window
  let _refMouseX = null;  // текущая позиция курсора при выборе ref window

  // Обработчик кнопки "Сбросить" для эталонного окна
  if ($refClear) {
    $refClear.addEventListener("click", () => {
      if ($refStart) $refStart.value = "";
      if ($refEnd) $refEnd.value = "";
    });
  }

  function updateMethodHint() {
    if ($methodHint) {
      const hint = METHOD_HINTS[$method.value] || "";
      $methodHint.innerHTML = hint.replace(/\n/g, "<br>");
    }
    const showNoise = ($method.value === "interpolate_noise"
                    || $method.value === "bridge_median"
                    || $method.value === "seasonal_reconstruct");
    const showSeasonal = $method.value === "seasonal_reconstruct";
    const showSpectral = $method.value === "spectral_reconstruct";
    if ($noiseGroup) $noiseGroup.style.display = showNoise ? "" : "none";
    if ($seasonalGroup) $seasonalGroup.style.display = showSeasonal ? "" : "none";
    if ($spectralGroup) $spectralGroup.style.display = showSpectral ? "" : "none";
  }
  $method.addEventListener("change", () => {
    updateMethodHint();
    triggerAutoPreview();
  });
  $sensor.addEventListener("change", triggerAutoPreview);
  updateMethodHint();

  if ($noiseFactor) {
    $noiseFactor.addEventListener("input", () => {
      if ($noiseLabel) $noiseLabel.textContent = parseFloat($noiseFactor.value).toFixed(1) + "x";
      triggerAutoPreview();
    });
  }
  if ($offset) {
    $offset.addEventListener("input", () => {
      if ($offsetLabel) $offsetLabel.textContent = parseFloat($offset.value).toFixed(1);
    });
  }
  if ($seasonalPeriod) {
    $seasonalPeriod.addEventListener("input", () => {
      if ($seasonalPeriodLabel) $seasonalPeriodLabel.textContent = $seasonalPeriod.value;
    });
  }
  if ($seasonalStrength) {
    $seasonalStrength.addEventListener("input", () => {
      if ($seasonalStrengthLabel) $seasonalStrengthLabel.textContent = parseFloat($seasonalStrength.value).toFixed(1);
    });
  }
  if ($noiseFloor) {
    $noiseFloor.addEventListener("input", () => {
      if ($noiseFloorLabel) $noiseFloorLabel.textContent = parseFloat($noiseFloor.value).toFixed(2);
    });
  }
  if ($noiseFreq) {
    $noiseFreq.addEventListener("input", () => {
      const v = parseInt($noiseFreq.value);
      let label = "средняя";
      if (v <= 20) label = "плавный дрейф";
      else if (v <= 40) label = "низкая";
      else if (v <= 60) label = "средняя";
      else if (v <= 80) label = "высокая";
      else label = "быстрые колебания";
      if ($noiseFreqLabel) $noiseFreqLabel.textContent = label;
    });
  }
  // Spectral controls
  if ($numBands) {
    $numBands.addEventListener("input", () => {
      if ($numBandsLabel) $numBandsLabel.textContent = $numBands.value;
      triggerAutoPreview();
    });
  }
  if ($amplitudeScale) {
    $amplitudeScale.addEventListener("input", () => {
      if ($amplitudeScaleLabel) $amplitudeScaleLabel.textContent = parseFloat($amplitudeScale.value).toFixed(1);
      triggerAutoPreview();
    });
  }

  // Авто-выбор эталонного окна
  if ($spectralRefAuto) {
    $spectralRefAuto.addEventListener("click", autoSelectRefWindow);
  }

  // Режим выбора мышкой
  if ($spectralRefSelect) {
    $spectralRefSelect.addEventListener("click", function(e) {
      e.stopPropagation();
      toggleRefSelectMode();
    });
  }

  // Preview button
  if ($preview) {
    $preview.addEventListener("click", runPreview);
  }

  // Debounced auto-preview
  let previewTimeout = null;
  function triggerAutoPreview() {
    if (!$autoPreview || !$autoPreview.checked) return;
    if (!$detail.classList.contains("open")) return;
    clearTimeout(previewTimeout);
    previewTimeout = setTimeout(runPreview, 300);
  }

  // Trigger preview on parameter changes
  [$noiseFactor, $offset, $seasonalPeriod, $seasonalStrength, $noiseFloor].forEach(el => {
    if (el) el.addEventListener("input", triggerAutoPreview);
  });

  // Trigger preview on ref window changes
  [$refStart, $refEnd, $spectralRefStart, $spectralRefEnd].forEach(el => {
    if (el) el.addEventListener("change", triggerAutoPreview);
  });

  $well.addEventListener("change", onWellChange);
  $load.addEventListener("click", loadData);
  $resetZoom.addEventListener("click", () => { if (chart) chart.resetZoom(); });
  $saveMask.addEventListener("click", saveMask);
  $cancelMask.addEventListener("click", closeDetail);
  $deleteMask.addEventListener("click", deleteMask);

  if ($autoDetect) $autoDetect.addEventListener("click", runAutoDetect);
  if ($selectMode) $selectMode.addEventListener("click", toggleSelectMode);

  // Tabs
  document.querySelectorAll(".pm-tab").forEach(tab => {
    tab.addEventListener("click", () => {
      document.querySelectorAll(".pm-tab").forEach(t => t.classList.remove("active"));
      document.querySelectorAll(".pm-tab-content").forEach(c => c.classList.remove("active"));
      tab.classList.add("active");
      document.getElementById("tab-" + tab.dataset.tab).classList.add("active");
    });
  });

  // Merge gap regroup
  if (document.getElementById("pmRegroup")) {
    document.getElementById("pmRegroup").addEventListener("click", () => {
      groupedCandidates = mergeCandidates(candidates, parseInt($mergeGap.value) || 30);
      renderCandidates();
      updateAnnotations();
    });
  }

  // Bulk actions
  const $selectAll = document.getElementById("pmSelectAll");
  const $approveSelected = document.getElementById("pmApproveSelected");
  const $rejectSelected = document.getElementById("pmRejectSelected");
  if ($selectAll) $selectAll.addEventListener("click", toggleSelectAllCandidates);
  if ($approveSelected) $approveSelected.addEventListener("click", () => bulkAction("approve"));
  if ($rejectSelected)  $rejectSelected.addEventListener("click",  () => bulkAction("reject"));

  // ─── Functions ───

  function setDefaultDates() {
    const today = new Date();
    const weekAgo = new Date(today);
    weekAgo.setDate(weekAgo.getDate() - 7);
    $dateTo.value = fmt(today);
    $dateFrom.value = fmt(weekAgo);
  }

  /** Если страница открыта с параметрами в URL (well_id, start, end, days) —
   *  проставляем соответствующие поля и автоматически загружаем данные.
   *  Используется при открытии из страницы скважины через "↗ В новом окне". */
  function applyUrlParams() {
    const qs = new URLSearchParams(window.location.search);
    const wellIdParam = qs.get("well_id");
    if (wellIdParam) {
      // Проверяем что такая опция есть в селекте — если нет, просто игнорируем
      const opt = Array.from($well.options).find(o => o.value === wellIdParam);
      if (opt) $well.value = wellIdParam;
    }
    const startParam = qs.get("start");
    const endParam = qs.get("end");
    if (startParam) $dateFrom.value = startParam.slice(0, 10);
    if (endParam) $dateTo.value = endParam.slice(0, 10);
    // days имеет приоритет только если start/end не заданы
    if (!startParam && !endParam) {
      const daysParam = parseInt(qs.get("days") || "", 10);
      if (Number.isFinite(daysParam) && daysParam > 0) {
        const today = new Date();
        const since = new Date(today);
        since.setDate(since.getDate() - daysParam);
        $dateTo.value = fmt(today);
        $dateFrom.value = fmt(since);
      }
    }
    if (wellIdParam && $well.value === wellIdParam) {
      // Enable кнопки как после onWellChange и сразу стартуем загрузку
      onWellChange();
      // Даём DOM дорисоваться, затем грузим
      setTimeout(() => loadData().catch(err => console.error("[pm] auto-load failed:", err)), 50);
    }
  }

  function fmt(d) {
    return d.toISOString().slice(0, 10);
  }

  function fmtLocal(isoStr) {
    if (!isoStr) return "—";
    const d = new Date(isoStr);
    return d.toLocaleString("ru-RU", { day:"2-digit", month:"2-digit", hour:"2-digit", minute:"2-digit" });
  }

  function fmtLocalFull(isoStr) {
    if (!isoStr) return "";
    return isoStr.slice(0, 16); // for datetime-local input
  }

  function onWellChange() {
    const hasWell = !!$well.value;
    $load.disabled = !hasWell;
    if ($autoDetect) $autoDetect.disabled = true;
    if ($selectMode) $selectMode.disabled = true;
    $resetZoom.disabled = true;
    // Кнопка «← Скважина»
    const backBtn = document.getElementById("pmBackToWell");
    if (backBtn) {
      if (hasWell) {
        backBtn.href = "/well/" + $well.value;
        backBtn.style.display = "";
      } else {
        backBtn.style.display = "none";
      }
    }
  }

  // ─── Load data (chart + masks) ───

  async function loadData() {
    const wellId = $well.value;
    if (!wellId) return;

    $status.textContent = "Загрузка...";
    $load.disabled = true;

    try {
      // Load chart data and masks in parallel
      const [chartData, masksData] = await Promise.all([
        fetchChart(wellId),
        fetchMasks(wellId),
      ]);

      masks = masksData;
      renderChart(chartData);
      renderMaskList();
      buildLegend();

      if ($autoDetect) $autoDetect.disabled = false;
      if ($selectMode) $selectMode.disabled = false;
      $resetZoom.disabled = false;

      // Если selectMode был активен до перезагрузки — восстанавливаем состояние
      // (новый chart создаётся с zoom/pan enabled по умолчанию)
      if (selectMode && chart) {
        chart.options.plugins.zoom.pan.enabled = false;
        chart.options.plugins.zoom.zoom.wheel.enabled = false;
        chart.update("none");
      }
      $status.textContent = `Точек: ${chartData.points.length}, масок: ${masks.length}`;
    } catch (e) {
      $status.textContent = "Ошибка: " + e.message;
      console.error(e);
    } finally {
      $load.disabled = false;
    }
  }

  async function fetchChart(wellId) {
    const params = new URLSearchParams({
      start: $dateFrom.value + "T00:00:00",
      end:   $dateTo.value + "T23:59:59",
      interval: "5",
      filter_zeros: "true",
      apply_masks: "true",
      include_raw: "true",
      _t: Date.now(),  // cache-busting: гарантия свежих данных после сохранения маски
    });
    const r = await fetch(`${API_CHART}/${wellId}?${params}`);
    if (!r.ok) throw new Error(await r.text());
    return r.json();
  }

  async function fetchMasks(wellId) {
    const r = await fetch(`${API_MASKS}?well_id=${wellId}`);
    if (!r.ok) throw new Error(await r.text());
    const all = await r.json();
    // Filter to current date range
    const from = new Date($dateFrom.value + "T00:00:00");
    const to   = new Date($dateTo.value + "T23:59:59");
    return all.filter(m => {
      const ms = new Date(m.dt_start);
      const me = new Date(m.dt_end);
      return ms < to && me > from;
    });
  }

  // ─── Chart ───

  function renderChart(data) {
    const points = data.points || [];
    const pointsRaw = data.points_raw || null;
    const labels = points.map(p => p.t);
    const pTube  = points.map(p => p.p_tube_avg);
    const pLine  = points.map(p => p.p_line_avg);

    if (chart) chart.destroy();

    // Строим datasets: скорректированные (сплошные) + сырые (пунктир) если есть
    const datasets = [
      {
        label: "P труб (атм)",
        data: pTube,
        borderColor: "#ef4444",
        backgroundColor: "rgba(239,68,68,0.1)",
        borderWidth: 1.5,
        pointRadius: 0,
        tension: 0.1,
      },
      {
        label: "P лин (атм)",
        data: pLine,
        borderColor: "#3b82f6",
        backgroundColor: "rgba(59,130,246,0.1)",
        borderWidth: 1.5,
        pointRadius: 0,
        tension: 0.1,
      },
    ];

    // Пунктирный сырой overlay
    if (pointsRaw && pointsRaw.length > 0) {
      const rawByT = new Map(pointsRaw.map(p => [p.t, p]));
      let hasDiff = false;
      for (const p of points) {
        const r = rawByT.get(p.t);
        if (r && ((Math.abs((p.p_tube_avg||0) - (r.p_tube_avg||0)) > 0.01) ||
                  (Math.abs((p.p_line_avg||0) - (r.p_line_avg||0)) > 0.01))) {
          hasDiff = true; break;
        }
      }
      if (hasDiff) {
        datasets.push({
          label: "P труб (сырые)",
          data: pointsRaw.map(p => p.p_tube_avg),
          borderColor: "rgba(239,68,68,0.4)",
          borderWidth: 1,
          borderDash: [4, 4],
          pointRadius: 0,
          tension: 0.1,
          fill: false,
        });
        datasets.push({
          label: "P лин (сырые)",
          data: pointsRaw.map(p => p.p_line_avg),
          borderColor: "rgba(59,130,246,0.4)",
          borderWidth: 1,
          borderDash: [4, 4],
          pointRadius: 0,
          tension: 0.1,
          fill: false,
        });
      }
    }

    if (data.masks_applied) {
      $status.textContent = `Точек: ${points.length}, масок: ${masks.length}, скорректировано: ${data.mask_corrected_points || 0}`;
    }

    const ctx = $canvas.getContext("2d");
    chart = new Chart(ctx, {
      type: "line",
      data: {
        labels,
        datasets,
      },
      options: {
        responsive: true,
        maintainAspectRatio: true,
        aspectRatio: 2.5,
        interaction: { mode: "index", intersect: false },
        scales: {
          x: {
            type: "time",
            time: { tooltipFormat: "dd.MM HH:mm", displayFormats: { hour: "dd.MM HH:mm", day: "dd.MM" } },
            ticks: { maxTicksLimit: 20, font: { size: 10 } },
          },
          y: {
            title: { display: true, text: "атм", font: { size: 11 } },
            ticks: { font: { size: 10 } },
          },
        },
        plugins: {
          legend: { position: "top", labels: { font: { size: 11 }, usePointStyle: true, pointStyle: "line" } },
          zoom: {
            pan: { enabled: true, mode: "x" },
            zoom: {
              wheel: { enabled: true },
              pinch: { enabled: true },
              mode: "x",
            },
          },
          annotation: { annotations: {} },
          tooltip: {
            callbacks: {
              title: (items) => {
                if (!items.length) return "";
                const d = new Date(items[0].parsed.x);
                return d.toLocaleString("ru-RU", { day:"2-digit", month:"2-digit", year:"numeric", hour:"2-digit", minute:"2-digit" });
              },
            },
          },
        },
      },
      plugins: [dragSelectPlugin],
    });

    updateAnnotations();
  }

  // ─── Annotations (mask zones on chart) ───

  function updateAnnotations() {
    if (!chart) return;

    const annotations = {};

    // Active masks
    masks.forEach((m, i) => {
      const colors = PROBLEM_COLORS[m.problem_type] || PROBLEM_COLORS.manual;
      const isSelected = m.id === selectedMaskId;
      annotations[`mask_${m.id}`] = {
        type: "box",
        xMin: m.dt_start,
        xMax: m.dt_end,
        backgroundColor: isSelected ? colors.bg.replace("0.18", "0.35") : colors.bg,
        borderColor: colors.border,
        borderWidth: isSelected ? 3 : 1,
        borderDash: m.is_verified ? [] : [4, 4],
        label: {
          display: true,
          content: colors.label,
          position: "start",
          font: { size: 9, weight: isSelected ? "bold" : "normal" },
          color: colors.border,
          padding: 2,
        },
        click: () => openMaskForEdit(m),
      };
    });

    // Candidate zones
    groupedCandidates.forEach((c, i) => {
      annotations[`cand_${i}`] = {
        type: "box",
        xMin: c.dt_start,
        xMax: c.dt_end,
        backgroundColor: "rgba(255,205,86,0.15)",
        borderColor: "#eab308",
        borderWidth: 1,
        borderDash: [5, 5],
        label: {
          display: true,
          content: c.count > 1 ? `? x${c.count}` : "?",
          position: "start",
          font: { size: 9 },
          color: "#ca8a04",
          padding: 2,
        },
      };
    });

    chart.options.plugins.annotation.annotations = annotations;
    chart.update("none");
  }

  // ─── Click-click range selection plugin ───
  // Первый клик = начало, второй = конец. Между кликами рисуем
  // полупрозрачную зону напрямую на canvas (afterDraw), БЕЗ chart.update()
  // — иначе перерисовка 4000+ точек на каждый mousemove тормозит.
  let _selMouseX = null;  // текущая позиция курсора (пиксели canvas)
  let _selFixed = null;   // {start, end} — зафиксированное выделение (между 2-м кликом и закрытием формы)

  const dragSelectPlugin = {
    id: "dragSelect",

    beforeEvent(chartInstance, args) {
      const evt = args.event;
      const area = chartInstance.chartArea;
      const inArea = evt.x >= area.left && evt.x <= area.right
                  && evt.y >= area.top  && evt.y <= area.bottom;

      // === Режим выбора эталонного окна: только mousemove для рисования ===
      // Клики обрабатываются через capture handler (см. конец файла)
      if (refSelectMode) {
        if (evt.type === "mousemove" && inArea) {
          _refMouseX = evt.x;
          chartInstance.draw();
        }
        return;
      }

      if (!selectMode || !IS_ADMIN) return;

      if (evt.type === "click" && inArea) {
        const valAtClick = chartInstance.scales.x.getValueForPixel(evt.x);
        if (dragStart === null) {
          // Первый клик — запоминаем начало
          dragStart = valAtClick;
          _selMouseX = evt.x;
          // Лёгкий update чтобы afterDraw нарисовал линию старта
          chartInstance.draw();
        } else {
          // Второй клик — фиксируем конец
          const minT = Math.min(dragStart, valAtClick);
          const maxT = Math.max(dragStart, valAtClick);
          _selFixed = { start: minT, end: maxT };  // сохраняем для afterDraw
          dragStart = null;
          _selMouseX = null;
          chartInstance.draw();
          if ((maxT - minT) > 60000) {
            openDetailForNew(new Date(minT), new Date(maxT));
          }
        }
        return;
      }

      // Запоминаем позицию курсора — afterDraw использует её для отрисовки зоны.
      // Никакого chart.update() — просто requestAnimationFrame для перерисовки overlay.
      if (evt.type === "mousemove" && dragStart !== null && inArea) {
        _selMouseX = evt.x;
        chartInstance.draw();
      }
    },

    afterDraw(chartInstance) {
      // Рисуем selection overlay напрямую на canvas — дешёво, без пересчёта datasets.
      // 1. Зафиксированное выделение (после второго клика, пока форма открыта)
      if (_selFixed) {
        const area = chartInstance.chartArea;
        const ctx = chartInstance.ctx;
        const left = chartInstance.scales.x.getPixelForValue(_selFixed.start);
        const right = chartInstance.scales.x.getPixelForValue(_selFixed.end);
        ctx.save();
        ctx.fillStyle = "rgba(123, 31, 162, 0.12)";
        ctx.fillRect(left, area.top, right - left, area.bottom - area.top);
        ctx.strokeStyle = "#7b1fa2";
        ctx.lineWidth = 2;
        ctx.strokeRect(left, area.top, right - left, area.bottom - area.top);
        ctx.restore();
      }
      // 2. Выбор эталонного окна (refSelectMode)
      if (refSelectMode && refSelectStart !== null) {
        const area = chartInstance.chartArea;
        const ctx = chartInstance.ctx;
        const startPx = chartInstance.scales.x.getPixelForValue(refSelectStart);

        ctx.save();
        if (_refMouseX !== null && _refMouseX !== startPx) {
          // Полупрозрачная фиолетовая зона от старта до курсора
          const left = Math.max(area.left, Math.min(startPx, _refMouseX));
          const right = Math.min(area.right, Math.max(startPx, _refMouseX));
          ctx.fillStyle = "rgba(139, 92, 246, 0.18)";  // фиолетовый
          ctx.fillRect(left, area.top, right - left, area.bottom - area.top);
          // Пунктирные границы
          ctx.strokeStyle = "#8b5cf6";
          ctx.lineWidth = 2;
          ctx.setLineDash([4, 4]);
          ctx.strokeRect(left, area.top, right - left, area.bottom - area.top);
          ctx.setLineDash([]);
        }
        // Вертикальная линия старта
        ctx.strokeStyle = "#8b5cf6";
        ctx.lineWidth = 2;
        ctx.beginPath();
        ctx.moveTo(startPx, area.top);
        ctx.lineTo(startPx, area.bottom);
        ctx.stroke();
        ctx.restore();
      }

      // 3. Незавершённое выделение (после первого клика) для selectMode
      if (!selectMode || dragStart === null) return;
      const area = chartInstance.chartArea;
      const ctx = chartInstance.ctx;
      const startPx = chartInstance.scales.x.getPixelForValue(dragStart);

      ctx.save();
      if (_selMouseX !== null && _selMouseX !== startPx) {
        // Полупрозрачная зона от старта до курсора
        const left = Math.max(area.left, Math.min(startPx, _selMouseX));
        const right = Math.min(area.right, Math.max(startPx, _selMouseX));
        ctx.fillStyle = "rgba(220, 38, 38, 0.12)";
        ctx.fillRect(left, area.top, right - left, area.bottom - area.top);
        // Пунктирные границы
        ctx.strokeStyle = "#dc2626";
        ctx.lineWidth = 2;
        ctx.setLineDash([4, 4]);
        ctx.strokeRect(left, area.top, right - left, area.bottom - area.top);
        ctx.setLineDash([]);
      }
      // Вертикальная линия старта (всегда)
      ctx.strokeStyle = "#dc2626";
      ctx.lineWidth = 2;
      ctx.beginPath();
      ctx.moveTo(startPx, area.top);
      ctx.lineTo(startPx, area.bottom);
      ctx.stroke();
      ctx.restore();
    },
  };

  function toggleSelectMode() {
    selectMode = !selectMode;
    $selectMode.classList.toggle("active", selectMode);
    $canvas.style.cursor = selectMode ? "crosshair" : "";

    // Сбрасываем незавершённое выделение при выходе из режима
    if (!selectMode) {
      dragStart = null;
      _selMouseX = null;
    }

    // Disable zoom in select mode to avoid conflict
    // Также отключаем tooltip чтобы не мешал при выделении
    if (chart) {
      chart.options.plugins.zoom.pan.enabled = !selectMode;
      chart.options.plugins.zoom.zoom.wheel.enabled = !selectMode;
      chart.options.plugins.tooltip.enabled = !selectMode;
      chart.update("none");
    }
  }

  // Escape отменяет незавершённое выделение (после первого клика)
  document.addEventListener("keydown", (e) => {
    if (e.key === "Escape" && selectMode && dragStart !== null) {
      dragStart = null;
      _selMouseX = null;
      if (chart) chart.draw();
    }
  });

  // ─── Mask list (sidebar) ───

  function renderMaskList() {
    if (!masks.length) {
      $maskList.innerHTML = '<div style="color:#9ca3af; text-align:center; padding:20px;">Нет масок за выбранный период</div>';
      return;
    }

    $maskList.innerHTML = masks.map(m => {
      const colors = PROBLEM_COLORS[m.problem_type] || PROBLEM_COLORS.manual;
      const isSelected = m.id === selectedMaskId;
      return `
        <div class="pm-mask-card ${isSelected ? 'selected' : ''}" data-id="${m.id}">
          <div class="mc-color" style="background:${colors.border}"></div>
          <div class="mc-info">
            <div class="mc-time">${fmtLocal(m.dt_start)} — ${fmtLocal(m.dt_end)}</div>
            <div class="mc-type">${colors.label}${m.is_verified ? '' : ' (не подтв.)'}</div>
            <div class="mc-method">${METHOD_LABELS[m.correction_method] || m.correction_method}</div>
            ${m.reason ? `<div class="mc-method" style="color:#6b7280;">${m.reason}</div>` : ''}
          </div>
          ${IS_ADMIN ? `<div class="mc-actions">
            <button class="mc-btn" onclick="event.stopPropagation(); window._pmEditMask(${m.id})">Изм.</button>
            <button class="mc-btn danger" onclick="event.stopPropagation(); window._pmQuickDelete(${m.id})">✕</button>
          </div>` : ''}
        </div>
      `;
    }).join("");

    // Click to highlight on chart
    $maskList.querySelectorAll(".pm-mask-card").forEach(card => {
      card.addEventListener("click", () => {
        const id = parseInt(card.dataset.id);
        selectedMaskId = selectedMaskId === id ? null : id;
        renderMaskList();
        updateAnnotations();

        // Zoom to mask
        if (selectedMaskId) {
          const m = masks.find(x => x.id === id);
          if (m && chart) {
            const pad = (new Date(m.dt_end) - new Date(m.dt_start)) * 0.5;
            chart.zoomScale("x", {
              min: new Date(m.dt_start).getTime() - pad,
              max: new Date(m.dt_end).getTime() + pad,
            });
          }
        }
      });
    });
  }

  // ─── Global handlers for inline onclick ───

  window._pmEditMask = function (id) {
    const m = masks.find(x => x.id === id);
    if (m) openMaskForEdit(m);
  };

  window._pmQuickDelete = async function (id) {
    if (!confirm("Удалить маску?")) return;
    try {
      const r = await fetch(`${API_MASKS}/${id}`, { method: "DELETE" });
      if (!r.ok) throw new Error(await r.text());
      await loadData();
    } catch (e) {
      alert("Ошибка: " + e.message);
    }
  };

  // ─── Detail panel ───

  function openDetailForNew(dtFrom, dtTo) {
    $maskId.value = "";
    $detailTitle.textContent = "Новая маска";
    $dtStart.value = toLocalInput(dtFrom);
    $dtEnd.value = toLocalInput(dtTo);
    $problemType.value = "manual";
    $sensor.value = "both";
    $method.value = "interpolate_noise";
    $reason.value = "";
    // Сбрасываем spectral параметры
    if ($numBands) { $numBands.value = 3; if ($numBandsLabel) $numBandsLabel.textContent = "3"; }
    if ($amplitudeScale) { $amplitudeScale.value = 1.0; if ($amplitudeScaleLabel) $amplitudeScaleLabel.textContent = "1.0"; }
    if ($spectralRefStart) $spectralRefStart.value = "";
    if ($spectralRefEnd) $spectralRefEnd.value = "";
    updateMethodHint();
    $deleteMask.style.display = "none";
    $detail.classList.add("open");

    // Запускаем превью
    triggerAutoPreview();
  }

  function openMaskForEdit(m) {
    if (!IS_ADMIN) return;
    $maskId.value = m.id;
    $detailTitle.textContent = "Редактирование маски #" + m.id;
    $dtStart.value = fmtLocalFull(m.dt_start);
    $dtEnd.value = fmtLocalFull(m.dt_end);
    $problemType.value = m.problem_type;
    $sensor.value = m.affected_sensor;
    $method.value = m.correction_method;
    $reason.value = m.reason || "";
    // Восстанавливаем параметры из manual_delta_p (полиморфное поле)
    if ($noiseFactor && (
         m.correction_method === "interpolate_noise"
      || m.correction_method === "bridge_median"
      || m.correction_method === "seasonal_reconstruct")) {
      $noiseFactor.value = m.manual_delta_p != null ? m.manual_delta_p : 1.0;
      if ($noiseLabel) $noiseLabel.textContent = parseFloat($noiseFactor.value).toFixed(1) + "x";
    }
    // Параметры seasonal_reconstruct (хранятся в meta)
    if (m.correction_method === "seasonal_reconstruct" && m.meta) {
      if ($noiseFloor) {
        $noiseFloor.value = m.meta.noise_floor != null ? m.meta.noise_floor : 0.5;
        if ($noiseFloorLabel) $noiseFloorLabel.textContent = parseFloat($noiseFloor.value).toFixed(2);
      }
      if ($noiseFreq) {
        $noiseFreq.value = m.meta.noise_freq != null ? m.meta.noise_freq : 50;
        // обновляем label
        const v = parseInt($noiseFreq.value);
        let label = "средняя";
        if (v <= 20) label = "плавный дрейф";
        else if (v <= 40) label = "низкая";
        else if (v <= 60) label = "средняя";
        else if (v <= 80) label = "высокая";
        else label = "быстрые колебания";
        if ($noiseFreqLabel) $noiseFreqLabel.textContent = label;
      }
      if ($offset && m.meta.offset_atm != null) {
        $offset.value = m.meta.offset_atm;
        if ($offsetLabel) $offsetLabel.textContent = parseFloat($offset.value).toFixed(1);
      }
      if ($seasonalPeriod) {
        $seasonalPeriod.value = m.meta.seasonal_period != null ? m.meta.seasonal_period : 6;
        if ($seasonalPeriodLabel) $seasonalPeriodLabel.textContent = $seasonalPeriod.value;
      }
      if ($seasonalStrength) {
        $seasonalStrength.value = m.meta.seasonal_strength != null ? m.meta.seasonal_strength : 1.0;
        if ($seasonalStrengthLabel) $seasonalStrengthLabel.textContent = parseFloat($seasonalStrength.value).toFixed(1);
      }
      // Эталонное окно
      if ($refStart) $refStart.value = m.meta.ref_start ? m.meta.ref_start.slice(0, 16) : "";
      if ($refEnd) $refEnd.value = m.meta.ref_end ? m.meta.ref_end.slice(0, 16) : "";
    }
    // Параметры spectral_reconstruct (из meta)
    if (m.correction_method === "spectral_reconstruct" && m.meta) {
      if ($numBands) {
        $numBands.value = m.meta.num_bands != null ? m.meta.num_bands : 3;
        if ($numBandsLabel) $numBandsLabel.textContent = $numBands.value;
      }
      if ($amplitudeScale) {
        $amplitudeScale.value = m.meta.amplitude_scale != null ? m.meta.amplitude_scale : 1.0;
        if ($amplitudeScaleLabel) $amplitudeScaleLabel.textContent = parseFloat($amplitudeScale.value).toFixed(1);
      }
      // Эталонное окно для спектра
      if ($spectralRefStart) $spectralRefStart.value = m.meta.ref_start ? m.meta.ref_start.slice(0, 16) : "";
      if ($spectralRefEnd) $spectralRefEnd.value = m.meta.ref_end ? m.meta.ref_end.slice(0, 16) : "";
    }
    updateMethodHint();
    $deleteMask.style.display = "inline-block";
    $detail.classList.add("open");

    selectedMaskId = m.id;
    renderMaskList();
    updateAnnotations();

    // Запускаем превью для существующей маски
    triggerAutoPreview();
  }

  function closeDetail() {
    $detail.classList.remove("open");
    $maskId.value = "";
    selectedMaskId = null;
    _selFixed = null;  // убрать выделение
    clearPreview();  // убрать превью с графика
    renderMaskList();
    updateAnnotations();
  }

  function toLocalInput(d) {
    // Format Date to datetime-local value
    const pad = (n) => String(n).padStart(2, "0");
    return `${d.getFullYear()}-${pad(d.getMonth()+1)}-${pad(d.getDate())}T${pad(d.getHours())}:${pad(d.getMinutes())}`;
  }

  // ─── Save / Delete mask ───

  async function saveMask() {
    const wellId = $well.value;
    if (!wellId) return;

    const body = {
      well_id: parseInt(wellId),
      dt_start: $dtStart.value + ":00",
      dt_end:   $dtEnd.value + ":00",
      problem_type: $problemType.value,
      affected_sensor: $sensor.value,
      correction_method: $method.value,
      reason: $reason.value || null,
    };
    // Передаём noise_factor только для методов с шумом
    if (($method.value === "interpolate_noise" || $method.value === "bridge_median") && $noiseFactor) {
      body.noise_factor = parseFloat($noiseFactor.value);
    }
    if ($method.value === "seasonal_reconstruct") {
      if ($offset) body.offset_atm = parseFloat($offset.value) || 0;
      if ($noiseFactor) body.seasonal_noise = parseFloat($noiseFactor.value);
      if ($noiseFloor) body.noise_floor = parseFloat($noiseFloor.value);
      if ($noiseFreq) body.noise_freq = parseInt($noiseFreq.value);
      if ($seasonalPeriod) body.seasonal_period = parseInt($seasonalPeriod.value);
      if ($seasonalStrength) body.seasonal_strength = parseFloat($seasonalStrength.value);
      // Эталонное окно (опционально)
      if ($refStart && $refStart.value) body.ref_start = $refStart.value + ":00";
      if ($refEnd && $refEnd.value) body.ref_end = $refEnd.value + ":00";
    }
    if ($method.value === "spectral_reconstruct") {
      if ($numBands) body.num_bands = parseInt($numBands.value);
      if ($amplitudeScale) body.amplitude_scale = parseFloat($amplitudeScale.value);
      if ($noiseFactor) body.noise_factor = parseFloat($noiseFactor.value);
      // Эталонное окно для спектра
      if ($spectralRefStart && $spectralRefStart.value) body.ref_start = $spectralRefStart.value + ":00";
      if ($spectralRefEnd && $spectralRefEnd.value) body.ref_end = $spectralRefEnd.value + ":00";
    }

    const maskId = $maskId.value;
    try {
      let r;
      if (maskId) {
        r = await fetch(`${API_MASKS}/${maskId}`, {
          method: "PUT",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(body),
        });
      } else {
        r = await fetch(API_MASKS, {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(body),
        });
      }
      if (!r.ok) throw new Error(await r.text());

      closeDetail();
      await loadData();
    } catch (e) {
      alert("Ошибка сохранения: " + e.message);
    }
  }

  async function deleteMask() {
    const maskId = $maskId.value;
    if (!maskId || !confirm("Удалить маску?")) return;

    try {
      const r = await fetch(`${API_MASKS}/${maskId}`, { method: "DELETE" });
      if (!r.ok) throw new Error(await r.text());
      closeDetail();
      await loadData();
    } catch (e) {
      alert("Ошибка: " + e.message);
    }
  }

  // ─── Auto-detect ───

  async function runAutoDetect() {
    const wellId = $well.value;
    if (!wellId) return;

    $autoDetect.disabled = true;
    $autoDetect.textContent = "Поиск...";

    try {
      const daysDiff = Math.ceil((new Date($dateTo.value) - new Date($dateFrom.value)) / 86400000);
      const r = await fetch(`${API_MASKS}/detect?well_id=${wellId}&days=${Math.max(daysDiff, 7)}`);
      if (!r.ok) throw new Error(await r.text());
      const data = await r.json();

      candidates = (data.anomalies || []).map(a => ({
        ...a,
        dt_start: a.dt_start,
        dt_end: a.dt_end,
        checked: false,
      }));

      groupedCandidates = mergeCandidates(candidates, parseInt($mergeGap.value) || 30);
      renderCandidates();
      updateAnnotations();

      // Switch to candidates tab
      document.querySelectorAll(".pm-tab").forEach(t => t.classList.remove("active"));
      document.querySelectorAll(".pm-tab-content").forEach(c => c.classList.remove("active"));
      document.querySelector('[data-tab="candidates"]').classList.add("active");
      document.getElementById("tab-candidates").classList.add("active");

      $status.textContent = `Найдено аномалий: ${candidates.length}, групп: ${groupedCandidates.length}`;
    } catch (e) {
      alert("Ошибка автодетекции: " + e.message);
    } finally {
      $autoDetect.disabled = false;
      $autoDetect.textContent = "Автодетекция";
    }
  }

  // ─── Merge candidates ───

  function mergeCandidates(cands, gapMinutes) {
    if (!cands.length) return [];

    const sorted = [...cands].sort((a, b) => new Date(a.dt_start) - new Date(b.dt_start));
    const gapMs = gapMinutes * 60000;
    const groups = [];
    let group = { ...sorted[0], count: 1, items: [sorted[0]] };

    for (let i = 1; i < sorted.length; i++) {
      const c = sorted[i];
      const prevEnd = new Date(group.dt_end).getTime();
      const curStart = new Date(c.dt_start).getTime();

      if (curStart - prevEnd <= gapMs) {
        // Merge
        group.dt_end = c.dt_end;
        group.count++;
        group.items.push(c);
        // Take highest confidence
        if ((c.confidence || 0) > (group.confidence || 0)) {
          group.confidence = c.confidence;
          group.affected_sensor = c.affected_sensor;
        }
      } else {
        groups.push(group);
        group = { ...c, count: 1, items: [c] };
      }
    }
    groups.push(group);
    return groups;
  }

  // ─── Render candidates list ───

  function renderCandidates() {
    if (!groupedCandidates.length) {
      $candidateList.innerHTML = '<div style="color:#9ca3af; text-align:center; padding:20px;">Аномалий не найдено</div>';
      updateBulkButtons();
      return;
    }

    $candidateList.innerHTML = groupedCandidates.map((c, i) => {
      const dur = ((new Date(c.dt_end) - new Date(c.dt_start)) / 3600000).toFixed(1);
      const conf = c.confidence ? `${Math.round(c.confidence * 100)}%` : "—";
      return `
        <div class="pm-mask-card" data-idx="${i}">
          <input type="checkbox" class="cand-check" data-idx="${i}" ${c.checked ? 'checked' : ''}
                 onclick="event.stopPropagation(); window._pmToggleCand(${i}, this.checked)">
          <div class="mc-color" style="background:#eab308"></div>
          <div class="mc-info">
            <div class="mc-time">${fmtLocal(c.dt_start)} — ${fmtLocal(c.dt_end)}</div>
            <div class="mc-type">
              ${c.affected_sensor || 'p_tube'} · ${dur}ч · уверенность ${conf}
              ${c.count > 1 ? ` · <b>x${c.count}</b> аномалий` : ''}
            </div>
            <div class="mc-method">${c.suggested_method || 'interpolate'}</div>
          </div>
          ${IS_ADMIN ? `<div class="mc-actions">
            <button class="mc-btn" onclick="event.stopPropagation(); window._pmApproveCand(${i})"
                    title="Создать маску">&#10003;</button>
          </div>` : ''}
        </div>
      `;
    }).join("");

    // Click to zoom
    $candidateList.querySelectorAll(".pm-mask-card").forEach(card => {
      card.addEventListener("click", () => {
        const idx = parseInt(card.dataset.idx);
        const c = groupedCandidates[idx];
        if (c && chart) {
          const pad = (new Date(c.dt_end) - new Date(c.dt_start)) * 0.5;
          chart.zoomScale("x", {
            min: new Date(c.dt_start).getTime() - pad,
            max: new Date(c.dt_end).getTime() + pad,
          });
        }
      });
    });

    updateBulkButtons();
  }

  window._pmToggleCand = function (idx, checked) {
    groupedCandidates[idx].checked = checked;
    updateBulkButtons();
  };

  window._pmApproveCand = function (idx) {
    const c = groupedCandidates[idx];
    if (!c) return;
    // Open detail panel pre-filled
    openDetailForNew(new Date(c.dt_start), new Date(c.dt_end));
    $sensor.value = c.affected_sensor || "p_tube";
    $method.value = c.suggested_method || "interpolate_noise";
    $problemType.value = "sensor_fault";
  };

  function toggleSelectAllCandidates() {
    const allChecked = groupedCandidates.every(c => c.checked);
    groupedCandidates.forEach(c => c.checked = !allChecked);
    renderCandidates();
  }

  function updateBulkButtons() {
    const checkedCount = groupedCandidates.filter(c => c.checked).length;
    if ($approveSelected) {
      $approveSelected.disabled = checkedCount === 0;
      $approveSelected.textContent = checkedCount > 0 ? `Утвердить (${checkedCount})` : "Утвердить";
    }
    if ($rejectSelected) {
      $rejectSelected.disabled = checkedCount === 0;
    }
  }

  async function bulkAction(action) {
    const selected = groupedCandidates.filter(c => c.checked);
    if (!selected.length) return;

    if (action === "approve") {
      // Create masks for all selected candidates
      const wellId = parseInt($well.value);
      let created = 0;
      for (const c of selected) {
        try {
          const r = await fetch(API_MASKS, {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({
              well_id: wellId,
              dt_start: c.dt_start,
              dt_end: c.dt_end,
              problem_type: "sensor_fault",
              affected_sensor: c.affected_sensor || "p_tube",
              correction_method: c.suggested_method || "interpolate_noise",
              reason: `Авто: ${c.dp_deviation || ''} атм, ${c.duration_hours || ''}ч`,
            }),
          });
          if (r.ok) created++;
        } catch (e) {
          console.error(e);
        }
      }
      alert(`Создано масок: ${created}`);
      // Remove approved from candidates
      groupedCandidates = groupedCandidates.filter(c => !c.checked);
      renderCandidates();
      await loadData();
    } else {
      // Reject — just remove from list
      groupedCandidates = groupedCandidates.filter(c => !c.checked);
      renderCandidates();
      updateAnnotations();
    }
  }

  // ─── Legend ───

  function buildLegend() {
    const $legend = document.getElementById("pmLegend");
    const usedTypes = new Set(masks.map(m => m.problem_type));
    if (!usedTypes.size) {
      $legend.innerHTML = "";
      return;
    }
    $legend.innerHTML = [...usedTypes].map(t => {
      const c = PROBLEM_COLORS[t] || PROBLEM_COLORS.manual;
      return `<div class="pm-legend-item"><div class="dot" style="background:${c.border}"></div>${c.label}</div>`;
    }).join("");
  }

  // ─── Preview ───

  async function runPreview() {
    const wellId = $well.value;
    if (!wellId || !$dtStart.value || !$dtEnd.value) return;

    if ($preview) {
      $preview.disabled = true;
      $preview.textContent = "...";
    }

    const body = {
      well_id: parseInt(wellId),
      dt_start: $dtStart.value + ":00",
      dt_end:   $dtEnd.value + ":00",
      problem_type: $problemType.value,
      affected_sensor: $sensor.value,
      correction_method: $method.value,
    };

    // Добавляем параметры в зависимости от метода
    if ($method.value === "interpolate_noise" || $method.value === "bridge_median") {
      if ($noiseFactor) body.noise_factor = parseFloat($noiseFactor.value);
    }
    if ($method.value === "seasonal_reconstruct") {
      if ($offset) body.offset_atm = parseFloat($offset.value) || 0;
      if ($noiseFactor) body.seasonal_noise = parseFloat($noiseFactor.value);
      if ($noiseFloor) body.noise_floor = parseFloat($noiseFloor.value);
      if ($noiseFreq) body.noise_freq = parseInt($noiseFreq.value);
      if ($seasonalPeriod) body.seasonal_period = parseInt($seasonalPeriod.value);
      if ($seasonalStrength) body.seasonal_strength = parseFloat($seasonalStrength.value);
      if ($refStart && $refStart.value) body.ref_start = $refStart.value + ":00";
      if ($refEnd && $refEnd.value) body.ref_end = $refEnd.value + ":00";
    }
    if ($method.value === "spectral_reconstruct") {
      if ($numBands) body.num_bands = parseInt($numBands.value);
      if ($amplitudeScale) body.amplitude_scale = parseFloat($amplitudeScale.value);
      if ($noiseFactor) body.noise_factor = parseFloat($noiseFactor.value);
      if ($spectralRefStart && $spectralRefStart.value) body.ref_start = $spectralRefStart.value + ":00";
      if ($spectralRefEnd && $spectralRefEnd.value) body.ref_end = $spectralRefEnd.value + ":00";
    }

    try {
      const r = await fetch(`${API_MASKS}/preview`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(body),
      });
      if (!r.ok) throw new Error(await r.text());
      previewData = await r.json();
      updateChartWithPreview();
      $status.textContent = `Превью: ${previewData.points?.length || 0} точек`;
    } catch (e) {
      console.error("[preview]", e);
      $status.textContent = "Ошибка превью: " + e.message;
    } finally {
      if ($preview) {
        $preview.disabled = false;
        $preview.textContent = "Превью";
      }
    }
  }

  function updateChartWithPreview() {
    if (!chart || !previewData) return;

    // Удаляем старые превью-датасеты
    chart.data.datasets = chart.data.datasets.filter(d => !d._isPreview);

    if (!previewData.points || previewData.points.length === 0) {
      chart.update("none");
      return;
    }

    const sensor = $sensor.value;
    const showTube = sensor === "both" || sensor === "p_tube";
    const showLine = sensor === "both" || sensor === "p_line";

    // Преобразуем время в Date объекты для корректной работы с time scale
    const previewParsed = previewData.points.map(p => ({
      t: new Date(p.t),
      p_tube: p.p_tube,
      p_line: p.p_line,
    }));

    if (showTube) {
      chart.data.datasets.push({
        label: "Превью P труб",
        data: previewParsed.filter(p => p.p_tube != null).map(p => ({ x: p.t, y: p.p_tube })),
        borderColor: "#16a34a",
        backgroundColor: "transparent",
        borderWidth: 3,
        borderDash: [8, 4],
        pointRadius: 0,
        tension: 0.2,
        fill: false,
        _isPreview: true,
      });
    }
    if (showLine) {
      chart.data.datasets.push({
        label: "Превью P лин",
        data: previewParsed.filter(p => p.p_line != null).map(p => ({ x: p.t, y: p.p_line })),
        borderColor: "#0891b2",
        backgroundColor: "transparent",
        borderWidth: 3,
        borderDash: [8, 4],
        pointRadius: 0,
        tension: 0.2,
        fill: false,
        _isPreview: true,
      });
    }

    chart.update("none");
  }

  function clearPreview() {
    previewData = null;
    if (chart) {
      chart.data.datasets = chart.data.datasets.filter(d => !d._isPreview);
      chart.update("none");
    }
  }

  // ─── Авто-выбор эталонного окна ───

  function autoSelectRefWindow() {
    if (!$dtStart.value || !$dtEnd.value) {
      alert("Сначала укажите время пропуска (С/По)");
      return;
    }

    const gapStart = new Date($dtStart.value);
    const gapEnd = new Date($dtEnd.value);
    const gapDuration = gapEnd - gapStart;  // ms

    // Эталонное окно = такой же ширины, непосредственно перед пропуском
    const refEnd = new Date(gapStart.getTime() - 60000);  // 1 мин до пропуска
    const refStart = new Date(refEnd.getTime() - gapDuration);

    // Форматируем для datetime-local
    const fmt = (d) => {
      const pad = (n) => String(n).padStart(2, "0");
      return `${d.getFullYear()}-${pad(d.getMonth()+1)}-${pad(d.getDate())}T${pad(d.getHours())}:${pad(d.getMinutes())}`;
    };

    if ($spectralRefStart) $spectralRefStart.value = fmt(refStart);
    if ($spectralRefEnd) $spectralRefEnd.value = fmt(refEnd);

    triggerAutoPreview();
  }

  // ─── Режим выбора эталонного окна мышкой ───

  function toggleRefSelectMode() {
    console.log("[toggleRefSelectMode] CALLED, current refSelectMode=", refSelectMode);
    // Если входим в режим ref window — отключаем selectMode (выделение пропуска)
    // но НЕ сбрасываем _selFixed — пользователь должен видеть свой пропуск
    if (!refSelectMode && selectMode) {
      selectMode = false;
      $selectMode.classList.remove("active");
      dragStart = null;
      _selMouseX = null;
    }

    refSelectMode = !refSelectMode;
    refSelectStart = null;
    _refMouseX = null;
    console.log("[toggleRefSelectMode] NOW refSelectMode=", refSelectMode);

    if ($spectralRefSelect) {
      $spectralRefSelect.classList.toggle("active", refSelectMode);
      $spectralRefSelect.textContent = refSelectMode ? "① Кликните начало" : "Мышкой";
    }
    if ($canvas) {
      $canvas.style.cursor = refSelectMode ? "crosshair" : "";
    }

    // Отключаем tooltip и zoom/pan при выборе окна
    if (chart) {
      chart.options.plugins.tooltip.enabled = !refSelectMode;
      // КРИТИЧНО: отключаем pan/zoom чтобы клики не двигали график
      chart.options.plugins.zoom.pan.enabled = !refSelectMode;
      chart.options.plugins.zoom.zoom.wheel.enabled = !refSelectMode;
      chart.update("none");
    }

    // При выходе из режима убираем выделение
    if (!refSelectMode && chart) {
      chart.draw();
    }
  }

  // Escape отменяет выбор ref window
  document.addEventListener("keydown", function(e) {
    if (e.key === "Escape" && refSelectMode) {
      refSelectMode = false;
      refSelectStart = null;
      _refMouseX = null;
      if ($spectralRefSelect) {
        $spectralRefSelect.classList.remove("active");
        $spectralRefSelect.textContent = "Мышкой";
      }
      $canvas.style.cursor = "";
      if (chart) {
        chart.options.plugins.tooltip.enabled = true;
        chart.options.plugins.zoom.pan.enabled = true;
        chart.options.plugins.zoom.zoom.wheel.enabled = true;
        chart.draw();
      }
    }
  });

  // ═══════════════════════════════════════════════════════════════════
  // НАДЁЖНЫЙ ОБРАБОТЧИК КЛИКОВ ДЛЯ ВЫБОРА ЭТАЛОННОГО ОКНА
  // capture: true — срабатывает ДО Chart.js
  // ═══════════════════════════════════════════════════════════════════
  $canvas.addEventListener("click", function(e) {
    if (!refSelectMode || !chart) return;

    const rect = $canvas.getBoundingClientRect();
    const x = e.clientX - rect.left;
    const y = e.clientY - rect.top;

    const area = chart.chartArea;
    if (x < area.left || x > area.right || y < area.top || y > area.bottom) return;

    e.stopPropagation();
    e.preventDefault();

    const valAtClick = chart.scales.x.getValueForPixel(x);
    console.log("[REF CLICK] refSelectStart=", refSelectStart, "valAtClick=", new Date(valAtClick));

    if (refSelectStart === null) {
      // Первый клик
      refSelectStart = valAtClick;
      if ($spectralRefSelect) $spectralRefSelect.textContent = "② Кликните конец";
      chart.draw();
    } else {
      // Второй клик
      const minT = Math.min(refSelectStart, valAtClick);
      const maxT = Math.max(refSelectStart, valAtClick);

      const fmt = (d) => {
        const pad = (n) => String(n).padStart(2, "0");
        return `${d.getFullYear()}-${pad(d.getMonth()+1)}-${pad(d.getDate())}T${pad(d.getHours())}:${pad(d.getMinutes())}`;
      };

      if ($spectralRefStart) $spectralRefStart.value = fmt(new Date(minT));
      if ($spectralRefEnd) $spectralRefEnd.value = fmt(new Date(maxT));

      console.log("[REF CLICK] DONE:", fmt(new Date(minT)), "→", fmt(new Date(maxT)));

      // Выходим из режима
      refSelectMode = false;
      refSelectStart = null;
      _refMouseX = null;
      if ($spectralRefSelect) {
        $spectralRefSelect.classList.remove("active");
        $spectralRefSelect.textContent = "Мышкой";
      }
      $canvas.style.cursor = "";
      chart.options.plugins.tooltip.enabled = true;
      chart.options.plugins.zoom.pan.enabled = true;
      chart.options.plugins.zoom.zoom.wheel.enabled = true;
      chart.draw();

      $status.textContent = `Эталонное окно: ${((maxT - minT) / 3600000).toFixed(1)} ч`;
      triggerAutoPreview();
    }
  }, true);  // capture: true — ВАЖНО!

})();
