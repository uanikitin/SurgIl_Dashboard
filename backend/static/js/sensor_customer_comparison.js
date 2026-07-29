/**
 * Сопоставление данных мониторинга LoRa и суточных сводок УзКорГаз
 *
 * Использование:
 *   openSensorCustomerComparison({ wellId: 123, wellNumber: '456', chapter: 'observation' });
 */

(function () {
  'use strict';

  // ─── Состояние модуля ───
  let _state = {
    wellId: null,
    wellNumber: null,
    chapter: null,       // 'observation' | 'adaptation'
    computeResult: null, // результат API
  };

  const $ = id => document.getElementById(id);

  // ─── Открытие модалки ───
  window.openSensorCustomerComparison = function (opts) {
    _state.wellId = opts.wellId;
    _state.wellNumber = opts.wellNumber || '';
    _state.chapter = opts.chapter || 'observation';
    _state.period_report_id = opts.period_report_id || null;  // изоляция отчёта (глава period)
    _state.computeResult = null;

    // Даты: из периода, заданного выше (opts.dateFrom/dateTo), иначе последние 30 дней.
    // Поля остаются редактируемыми — можно поменять вручную.
    const today = new Date();
    const from = new Date(today);
    from.setDate(from.getDate() - 30);

    $('sc-well-number').value = _state.wellNumber;
    $('sc-date-from').value = opts.dateFrom || from.toISOString().slice(0, 10);
    $('sc-date-to').value = opts.dateTo || today.toISOString().slice(0, 10);
    $('sc-status').textContent = '';
    $('sc-results').style.display = 'none';
    $('sc-add-btn').disabled = true;

    $('sensor-customer-modal').style.display = 'flex';
  };

  // ─── Закрытие модалки ───
  window.closeSensorCustomerModal = function () {
    $('sensor-customer-modal').style.display = 'none';
    _state.computeResult = null;
  };

  // ─── Расчёт ───
  window.scCompute = async function () {
    const wellNumber = $('sc-well-number').value.trim();
    const dateFrom = $('sc-date-from').value;
    const dateTo = $('sc-date-to').value;

    if (!wellNumber || !dateFrom || !dateTo) {
      $('sc-status').textContent = 'Заполните все поля';
      return;
    }

    $('sc-status').textContent = 'Загрузка...';
    $('sc-add-btn').disabled = true;

    try {
      const resp = await fetch('/api/comparison/sensor-customer/compute', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          well_number: wellNumber,
          period_from: dateFrom,
          period_to: dateTo,
        }),
      });

      if (!resp.ok) {
        const err = await resp.json().catch(() => ({}));
        throw new Error(err.detail || `HTTP ${resp.status}`);
      }

      const data = await resp.json();
      _state.computeResult = data;

      $('sc-results').style.display = 'block';
      _scRenderPreview();
      $('sc-status').textContent = '';
      $('sc-add-btn').disabled = false;

    } catch (e) {
      console.error('scCompute error:', e);
      $('sc-status').textContent = 'Ошибка: ' + e.message;
    }
  };

  // ─── Превью результатов: ТОТ ЖЕ рендер, что в отчёте/PDF (WYSIWYG, паритет) ───
  // Раньше модалка рисовала свой урезанный набор (summary/Q/ΔP/таблица/заключение)
  // и НЕ показывала график отклонения, методику, анализ согласия и характер
  // динамики. Теперь строим блок и рендерим его через window.renderChapter —
  // оператор видит ровно то, что попадёт в отчёт.
  function _scParts() {
    const ck = (id) => ($(id) ? $(id).checked : true);
    return {
      methodology: ck('sc-show-methodology'),
      show_q_chart: ck('sc-show-q-chart'),
      show_dp_chart: ck('sc-show-dp-chart'),
      trend_character: ck('sc-show-trend'),
      show_table: ck('sc-show-table'),
      show_conclusion: ck('sc-show-conclusion'),
    };
  }
  function _scDisplay() {
    const num = (id, def) => { const v = parseFloat(($(id) || {}).value); return isNaN(v) || v <= 0 ? def : v; };
    return {
      dev_style: ($('sc-dev-style') && $('sc-dev-style').value) || 'line',
      dev_tol_green: num('sc-dev-tol1', 15),
      dev_tol_amber: num('sc-dev-tol2', 30),
    };
  }
  function _scSnapshot() {
    const d = _state.computeResult || {};
    return {
      period_from: d.period_from, period_to: d.period_to, well_number: d.well_number,
      curves: d.curves, daily_diff: d.daily_diff, summary: d.summary,
      conclusion: d.conclusion, analysis: d.analysis,
      methodology: d.methodology, trend_character: d.trend_character,
      trend_characters: d.trend_characters,
      deviation_summary: d.deviation_summary,
      display: _scDisplay(),
      settings: _scParts(),
    };
  }
  function _scRenderPreview() {
    if (!_state.computeResult) return;
    const block = {
      id: 'scprev', kind: 'sensor_customer_comparison',
      title: 'Сопоставление LoRa / УзКорГаз', in_report: true,
      params: { chapter: _state.chapter, parts: _scParts() },
      data_snapshot: _scSnapshot(),
    };
    if (typeof window.renderChapter === 'function') {
      window.renderChapter([block], { containerId: 'sc-preview', chapterTitle: 'Превью' });
    } else {
      $('sc-preview').textContent = 'Снимок получен (рендер недоступен).';
    }
  }
  // Перерисовка по смене стиля/настроек — без пересчёта.
  window.scRedraw = function () { _scRenderPreview(); };

  // ─── Добавление в отчёт ───
  window.scAddToReport = async function () {
    if (!_state.computeResult) {
      alert('Сначала выполните расчёт');
      return;
    }

    const data = _state.computeResult;

    // Snapshot = ровно то, что в превью (вкл. analysis/methodology/trend_character/
    // display/parts) — иначе сохранённый блок не покажет график отклонения,
    // методику и характер динамики в отчёте/PDF.
    const snapshot = _scSnapshot();
    const parts = _scParts();

    // Заголовок блока
    const title = `Сопоставление LoRa/УзКорГаз (${data.period_from} — ${data.period_to})`;

    // Определяем kind в зависимости от chapter
    const kind = 'sensor_customer_comparison';

    // Создаём блок через API
    try {
      const resp = await fetch('/api/customer-daily/blocks', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          well_id: _state.wellId,
          kind: kind,
          title: title,
          params: {
            chapter: _state.chapter,
            period_report_id: _state.period_report_id,
            period_from: data.period_from,
            period_to: data.period_to,
            parts: parts,
          },
          data_snapshot: snapshot,
        }),
      });

      if (!resp.ok) {
        const err = await resp.json().catch(() => ({}));
        throw new Error(err.detail || `HTTP ${resp.status}`);
      }

      const result = await resp.json();
      alert('Блок добавлен в отчёт (ID: ' + result.id + ')');
      closeSensorCustomerModal();

      // Обновляем список блоков на странице (если есть функция)
      if (typeof refreshBlocksList === 'function') {
        refreshBlocksList();
      }
      if (typeof wz3LoadBlocks === 'function') {
        wz3LoadBlocks();
      }
      if (typeof wz5LoadBlocks === 'function') {
        wz5LoadBlocks();
      }

    } catch (e) {
      console.error('scAddToReport error:', e);
      alert('Ошибка сохранения: ' + e.message);
    }
  };

  // Закрытие по клику на overlay
  document.addEventListener('click', function (e) {
    if (e.target.id === 'sensor-customer-modal') {
      closeSensorCustomerModal();
    }
  });

  // Закрытие по Escape
  document.addEventListener('keydown', function (e) {
    if (e.key === 'Escape' && $('sensor-customer-modal')?.style.display === 'flex') {
      closeSensorCustomerModal();
    }
  });

})();
