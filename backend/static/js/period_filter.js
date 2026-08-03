/**
 * period_filter.js — Фильтр диапазона по периодам (этапам) и событиям
 *
 * Позволяет:
 * 1. Мультивыбор этапов (Наблюдение, Адаптация, ...) → объединённый диапазон
 * 2. Выбор от события (вброс, продувка, установка) с ручным концом
 *
 * Интегрируется с window.updateAllCharts для обновления графиков.
 */

(function () {
  'use strict';

  // ══════════════════ Инициализация ══════════════════

  const toggleBtn = document.getElementById('period-filter-toggle');
  const panel = document.getElementById('period-filter-panel');
  const toggleIcon = document.getElementById('period-filter-toggle-icon');

  if (!toggleBtn || !panel) {
    console.log('[period_filter] Panel not found, skipping init');
    return;
  }

  console.log('[period_filter] Initializing...');

  // Элементы управления
  const modeRadios = document.querySelectorAll('input[name="period-filter-mode"]');
  const stagesBlock = document.getElementById('period-filter-stages');
  const eventsBlock = document.getElementById('period-filter-events');
  const stageCheckboxes = document.querySelectorAll('.period-stage-checkbox');
  const eventStartSelect = document.getElementById('period-event-start');
  const eventEndSelect = document.getElementById('period-event-end');
  const eventEndDateInput = document.getElementById('period-event-end-date');
  const rangeDisplay = document.getElementById('period-filter-range');
  const applyBtn = document.getElementById('period-filter-apply');
  const resetBtn = document.getElementById('period-filter-reset');

  // ══════════════════ Состояние ══════════════════

  let currentMode = 'stages';  // 'stages' или 'events'
  let computedStart = null;    // Date
  let computedEnd = null;      // Date

  // ══════════════════ Утилиты ══════════════════

  function formatDate(d) {
    if (!d) return '—';
    const dd = String(d.getDate()).padStart(2, '0');
    const mm = String(d.getMonth() + 1).padStart(2, '0');
    const yyyy = d.getFullYear();
    return `${dd}.${mm}.${yyyy}`;
  }

  function formatDateTime(d) {
    if (!d) return '—';
    const dd = String(d.getDate()).padStart(2, '0');
    const mm = String(d.getMonth() + 1).padStart(2, '0');
    const yyyy = d.getFullYear();
    const hh = String(d.getHours()).padStart(2, '0');
    const min = String(d.getMinutes()).padStart(2, '0');
    return `${dd}.${mm}.${yyyy} ${hh}:${min}`;
  }

  /* Строки приходят из двух источников с разным форматом:
     этапы (well_status, timestamptz) → "2026-02-06T09:53:00+00:00" — момент задан;
     события (events, timestamp без tz) → "2026-03-03T10:24:32" — наивное кунградское.
     Наивную строку new Date() трактует как местное время браузера, поэтому
     явно навешиваем +05:00 — иначе период уезжает на часовой пояс браузера. */
  function parseISODate(str) {
    if (!str) return null;
    const hasTZ = /(?:Z|[+-]\d{2}:?\d{2})$/.test(str);
    const d = new Date(hasTZ ? str : str + '+05:00');
    return isNaN(d.getTime()) ? null : d;
  }

  // ══════════════════ Переключение панели ══════════════════

  toggleBtn.addEventListener('click', function () {
    const isHidden = panel.style.display === 'none';
    panel.style.display = isHidden ? 'block' : 'none';
    toggleIcon.textContent = isHidden ? '▼' : '▶';
  });

  // ══════════════════ Переключение режима ══════════════════

  modeRadios.forEach(function (radio) {
    radio.addEventListener('change', function () {
      currentMode = this.value;
      if (currentMode === 'stages') {
        stagesBlock.style.display = 'flex';
        eventsBlock.style.display = 'none';
      } else {
        stagesBlock.style.display = 'none';
        eventsBlock.style.display = 'flex';
      }
      updateRangeDisplay();
    });
  });

  // ══════════════════ Вычисление диапазона (этапы) ══════════════════

  function getSelectedStagesPeriods() {
    const periods = [];
    stageCheckboxes.forEach(function (cb) {
      if (cb.checked) {
        const label = cb.closest('label');
        const start = parseISODate(label.dataset.stageStart);
        const end = parseISODate(label.dataset.stageEnd);
        if (start) {
          periods.push({ start: start, end: end || new Date() });
        }
      }
    });
    return periods;
  }

  function computeUnionRange(periods) {
    if (periods.length === 0) return { start: null, end: null };
    let minStart = periods[0].start;
    let maxEnd = periods[0].end;
    periods.forEach(function (p) {
      if (p.start < minStart) minStart = p.start;
      if (p.end > maxEnd) maxEnd = p.end;
    });
    return { start: minStart, end: maxEnd };
  }

  // ══════════════════ Вычисление диапазона (события) ══════════════════

  function getEventRange() {
    const startVal = eventStartSelect.value;
    if (!startVal) return { start: null, end: null };

    const startDate = parseISODate(startVal);
    if (!startDate) return { start: null, end: null };

    // Конец: либо datetime-local, либо dropdown события
    let endDate = null;
    if (eventEndDateInput.value) {
      endDate = parseISODate(eventEndDateInput.value);
    } else if (eventEndSelect.value) {
      endDate = parseISODate(eventEndSelect.value);
    }

    // Если конец не указан — до сейчас
    if (!endDate || isNaN(endDate.getTime())) {
      endDate = new Date();
    }

    return { start: startDate, end: endDate };
  }

  // ══════════════════ Обновление отображения диапазона ══════════════════

  function updateRangeDisplay() {
    let range;
    if (currentMode === 'stages') {
      const periods = getSelectedStagesPeriods();
      range = computeUnionRange(periods);
    } else {
      range = getEventRange();
    }

    computedStart = range.start;
    computedEnd = range.end;

    if (computedStart && computedEnd) {
      rangeDisplay.textContent = formatDate(computedStart) + ' — ' + formatDate(computedEnd);
      rangeDisplay.style.color = '#1b5e20';
    } else {
      rangeDisplay.textContent = 'Не выбрано';
      rangeDisplay.style.color = '#6b7280';
    }
  }

  // Слушатели для автообновления диапазона
  stageCheckboxes.forEach(function (cb) {
    cb.addEventListener('change', updateRangeDisplay);
  });
  eventStartSelect.addEventListener('change', updateRangeDisplay);
  eventEndSelect.addEventListener('change', updateRangeDisplay);
  eventEndDateInput.addEventListener('change', updateRangeDisplay);

  // ══════════════════ Заполнение dropdown событий ══════════════════

  function populateEventDropdowns() {
    const eventsData = window.wellEventsData;
    if (!eventsData) {
      console.log('[period_filter] No wellEventsData');
      return;
    }

    const allEvents = [];

    // Вбросы реагентов
    (eventsData.timelineInjections || []).forEach(function (inj) {
      allEvents.push({
        t: inj.t,
        type: 'reagent',
        label: 'Вброс: ' + (inj.reagent || '?') + ' (' + formatDateTime(new Date(inj.t)) + ')'
      });
    });

    // Другие события
    (eventsData.timelineEvents || []).forEach(function (evt) {
      const typeLabels = {
        purge: 'Продувка',
        equip: 'Оборудование',
        pressure: 'Замер давления',
        other: 'Другое'
      };
      const typeLabel = typeLabels[evt.type] || evt.type;
      allEvents.push({
        t: evt.t,
        type: evt.type,
        label: typeLabel + ' (' + formatDateTime(new Date(evt.t)) + ')'
      });
    });

    // Сортировка по времени (по убыванию — свежие первые)
    allEvents.sort(function (a, b) {
      return new Date(b.t) - new Date(a.t);
    });

    // Фильтруем только нужные типы для начала
    const startTypes = ['reagent', 'equip', 'purge'];
    const startEvents = allEvents.filter(function (e) {
      return startTypes.includes(e.type);
    });

    // Заполняем dropdown начала
    eventStartSelect.innerHTML = '<option value="">-- Выберите событие (начало) --</option>';
    startEvents.forEach(function (evt) {
      const opt = document.createElement('option');
      opt.value = evt.t;
      opt.textContent = evt.label;
      eventStartSelect.appendChild(opt);
    });

    // Заполняем dropdown конца (все события)
    eventEndSelect.innerHTML = '<option value="">-- Событие (конец) --</option>';
    allEvents.forEach(function (evt) {
      const opt = document.createElement('option');
      opt.value = evt.t;
      opt.textContent = evt.label;
      eventEndSelect.appendChild(opt);
    });
  }

  // ══════════════════ Применение фильтра ══════════════════

  applyBtn.addEventListener('click', function () {
    if (!computedStart || !computedEnd) {
      alert('Выберите период для фильтрации');
      return;
    }

    // UTC с суффиксом Z — бэкенд трактует aware-дату как UTC (_iso_to_naive_utc)
    const startISO = computedStart.toISOString();
    const endISO = computedEnd.toISOString();

    console.log('[period_filter] Applying filter:', startISO, '—', endISO);

    // Обновляем графики (undefined для days/interval — сохраняем текущие значения)
    if (window.updateAllCharts) {
      window.updateAllCharts(undefined, undefined, startISO, endISO);
    } else {
      console.warn('[period_filter] window.updateAllCharts not found');
    }

    // Фильтруем таблицу событий
    filterEventsTable(computedStart, computedEnd);

    // Визуальная индикация активного фильтра
    toggleBtn.style.background = '#2e7d32';
    toggleBtn.style.color = 'white';
    toggleBtn.style.borderColor = '#1b5e20';
  });

  // ══════════════════ Сброс фильтра ══════════════════

  resetBtn.addEventListener('click', function () {
    // Сбрасываем чекбоксы
    stageCheckboxes.forEach(function (cb) {
      cb.checked = false;
    });

    // Сбрасываем dropdown'ы
    eventStartSelect.value = '';
    eventEndSelect.value = '';
    eventEndDateInput.value = '';

    // Обновляем отображение
    updateRangeDisplay();

    // Показываем все строки таблицы
    showAllEventsRows();

    // Сбрасываем стиль кнопки
    toggleBtn.style.background = '#e8f5e9';
    toggleBtn.style.color = '#2e7d32';
    toggleBtn.style.borderColor = '#a5d6a7';

    // Перезагружаем график с дефолтным периодом (7 дней, сброс start/end)
    if (window.updateAllCharts) {
      window.updateAllCharts(7, undefined, null, null);
    }
  });

  // ══════════════════ Фильтрация таблицы событий ══════════════════

  function filterEventsTable(startDate, endDate) {
    const table = document.querySelector('.events-table');
    if (!table) return;

    const tbody = table.querySelector('tbody');
    if (!tbody) return;

    const rows = tbody.querySelectorAll('tr');
    let visibleCount = 0;
    let lastVisibleSeparator = null;

    rows.forEach(function (row) {
      // Строки-разделители дат
      if (row.classList.contains('events-date-separator')) {
        // Скрываем пока, покажем если есть видимые строки после
        row.style.display = 'none';
        row._pendingSeparator = true;
        lastVisibleSeparator = row;
        return;
      }

      // Обычные строки событий
      if (!row.classList.contains('events-table__row')) {
        return;
      }

      // Ищем ячейку с датой (класс events-table__time)
      const dateCell = row.querySelector('.events-table__time');
      if (!dateCell) {
        row.style.display = '';
        visibleCount++;
        if (lastVisibleSeparator) {
          lastVisibleSeparator.style.display = '';
          lastVisibleSeparator = null;
        }
        return;
      }

      // Парсим дату из текста ячейки (формат: dd.mm.yyyy HH:MM)
      const dateText = dateCell.textContent.trim();
      const match = dateText.match(/(\d{2})\.(\d{2})\.(\d{4})\s+(\d{2}):(\d{2})/);
      if (!match) {
        row.style.display = '';
        visibleCount++;
        if (lastVisibleSeparator) {
          lastVisibleSeparator.style.display = '';
          lastVisibleSeparator = null;
        }
        return;
      }

      const rowDate = new Date(
        parseInt(match[3]),     // year
        parseInt(match[2]) - 1, // month (0-indexed)
        parseInt(match[1]),     // day
        parseInt(match[4]),     // hour
        parseInt(match[5])      // minute
      );

      if (rowDate >= startDate && rowDate <= endDate) {
        row.style.display = '';
        visibleCount++;
        // Показываем разделитель перед этой строкой
        if (lastVisibleSeparator) {
          lastVisibleSeparator.style.display = '';
          lastVisibleSeparator = null;
        }
      } else {
        row.style.display = 'none';
      }
    });

    // Обновляем статистику
    updateFilteredStats(startDate, endDate);

    console.log('[period_filter] Filtered events table:', visibleCount, 'visible');
  }

  function showAllEventsRows() {
    const table = document.querySelector('.events-table');
    if (!table) return;

    const rows = table.querySelectorAll('tbody tr');
    rows.forEach(function (row) {
      row.style.display = '';
    });

    // Сбрасываем статистику к серверным значениям
    resetStats();
  }

  // ══════════════════ Обновление статистики ══════════════════

  function updateFilteredStats(startDate, endDate) {
    // Пересчитываем статистику по видимым событиям
    const eventsData = window.wellEventsData;
    if (!eventsData) return;

    let reagentCount = 0;
    let reagentQty = 0;
    let purgeCount = 0;

    // Считаем вбросы
    (eventsData.timelineInjections || []).forEach(function (inj) {
      const t = new Date(inj.t);
      if (t >= startDate && t <= endDate) {
        reagentCount++;
        reagentQty += inj.qty || 0;
      }
    });

    // Считаем продувки
    (eventsData.timelineEvents || []).forEach(function (evt) {
      const t = new Date(evt.t);
      if (t >= startDate && t <= endDate) {
        if (evt.type === 'purge') purgeCount++;
      }
    });

    // Обновляем UI
    const reagentCountEl = document.getElementById('stat-reagent-count');
    const reagentQtyEl = document.getElementById('stat-reagent-qty');
    const purgeCountEl = document.getElementById('stat-purge-count');
    const periodEl = document.getElementById('stat-period');

    if (reagentCountEl) reagentCountEl.textContent = reagentCount;
    if (reagentQtyEl) reagentQtyEl.textContent = reagentQty.toFixed(2);
    if (purgeCountEl) purgeCountEl.textContent = purgeCount;
    if (periodEl) {
      periodEl.textContent = 'Период: ' + formatDate(startDate) + ' — ' + formatDate(endDate) + ' (фильтр)';
    }
  }

  function resetStats() {
    // Статистика сбрасывается при перезагрузке страницы
    // Здесь просто убираем "(фильтр)" из периода
    const periodEl = document.getElementById('stat-period');
    if (periodEl && periodEl.textContent.includes('(фильтр)')) {
      periodEl.textContent = periodEl.textContent.replace(' (фильтр)', '');
    }
  }

  // ══════════════════ Инициализация ══════════════════

  // Заполняем dropdown'ы событий после загрузки данных
  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', populateEventDropdowns);
  } else {
    // Задержка для ожидания wellEventsData
    setTimeout(populateEventDropdowns, 100);
  }

  console.log('[period_filter] Initialized');

})();
