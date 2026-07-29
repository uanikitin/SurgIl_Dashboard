/*
 * param_correlation_widget.js — модалка «Зависимость двух параметров».
 *
 * openParamCorrelation() → pcCompute() (POST /api/param-correlation/compute)
 *   → превью через window.renderChapter (паритет с отчётом)
 *   → pcAddToReport() (POST /api/customer-daily/blocks, kind='param_correlation').
 */
(function () {
  function $(id) { return document.getElementById(id); }

  const _state = { wellId: null, wellNumber: '', chapter: 'observation', snapshot: null };

  // Пресеты «что сравнить» → (x_signal, y_signal). Только осмысленные (не расчётные) пары.
  const PRESETS = {
    q_cross:   { x: 'q',        y: 'cust_q_total' },
    qw_cross:  { x: 'q_working', y: 'cust_q_working' },
    dp_cross:  { x: 'dp',       y: 'cust_dp' },
    pu_cross:  { x: 'p_tube',   y: 'cust_p_wellhead' },
    pl_cross:  { x: 'p_line',   y: 'cust_p_flowline' },
    p_pair:    { x: 'p_tube',   y: 'p_line' },
    dpq_valid: { x: 'dp',       y: 'cust_q_total' },
  };

  window.openParamCorrelation = function (opts) {
    opts = opts || {};
    _state.wellId = opts.wellId;
    _state.wellNumber = opts.wellNumber || '';
    _state.chapter = opts.chapter || 'observation';
    _state.period_report_id = opts.period_report_id || null;  // изоляция отчёта (глава period)
    _state.snapshot = null;

    if (!_state.wellId) { alert('Сначала выберите скважину.'); return; }

    const today = new Date();
    const from = new Date(today); from.setDate(from.getDate() - 30);
    $('pc-well-number').value = _state.wellNumber;
    $('pc-date-from').value = opts.dateFrom || from.toISOString().slice(0, 10);
    $('pc-date-to').value = opts.dateTo || today.toISOString().slice(0, 10);
    if ($('pc-preset')) $('pc-preset').value = 'q_cross';
    $('pc-status').textContent = '';
    $('pc-preview-container').innerHTML = '';
    $('pc-add-btn').disabled = true;

    $('param-correlation-modal').style.display = 'flex';
  };

  window.closeParamCorrelationModal = function () {
    $('param-correlation-modal').style.display = 'none';
    _state.snapshot = null;
  };

  window.pcCompute = async function () {
    const df = $('pc-date-from').value;
    const dt = $('pc-date-to').value;
    const preset = ($('pc-preset') || {}).value || 'q_cross';
    const pair = PRESETS[preset] || PRESETS.q_cross;
    const xs = pair.x, ys = pair.y;

    if (!_state.wellId || !df || !dt) { $('pc-status').textContent = 'Заполните период.'; return; }

    $('pc-status').textContent = 'Расчёт...';
    $('pc-add-btn').disabled = true;
    try {
      const resp = await fetch('/api/param-correlation/compute', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ well_id: _state.wellId, period_from: df, period_to: dt, x_signal: xs, y_signal: ys }),
      });
      if (!resp.ok) {
        const err = await resp.json().catch(() => ({}));
        throw new Error(err.detail || ('HTTP ' + resp.status));
      }
      const data = await resp.json();
      _state.snapshot = data.snapshot;

      const block = {
        id: 'pcpreview', kind: 'param_correlation',
        title: 'Зависимость параметров', in_report: true,
        params: { chapter: _state.chapter, parts: {} },
        data_snapshot: data.snapshot,
      };
      if (typeof window.renderChapter === 'function') {
        window.renderChapter([block], { containerId: 'pc-preview-container', chapterTitle: 'Превью' });
      } else {
        $('pc-preview-container').textContent = 'Снимок получен (рендер недоступен).';
      }

      if (data.ok) {
        $('pc-status').textContent = '';
        $('pc-add-btn').disabled = false;
      } else {
        $('pc-status').textContent = 'Нет данных за период (' + (data.snapshot.block_status || '') + ').';
      }
    } catch (e) {
      console.error('pcCompute error:', e);
      $('pc-status').textContent = 'Ошибка: ' + e.message;
    }
  };

  window.pcAddToReport = async function () {
    if (!_state.snapshot) { alert('Сначала выполните расчёт.'); return; }
    const s = _state.snapshot;
    const per = s.period || {};
    const xl = (s.x || {}).label || 'X', yl = (s.y || {}).label || 'Y';
    const title = `Зависимость ${xl} → ${yl} (${per.from || ''} — ${per.to || ''})`;
    try {
      const resp = await fetch('/api/customer-daily/blocks', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          well_id: _state.wellId,
          kind: 'param_correlation',
          title: title,
          params: {
            chapter: _state.chapter, source: _state.chapter,
            period_report_id: _state.period_report_id,
            period: per,
            x_signal: (s.x || {}).key, y_signal: (s.y || {}).key,
            parts: {},
          },
          data_snapshot: s,
        }),
      });
      if (!resp.ok) {
        const err = await resp.json().catch(() => ({}));
        throw new Error(err.detail || ('HTTP ' + resp.status));
      }
      const result = await resp.json();
      alert('Блок «Зависимость параметров» добавлен в отчёт (ID: ' + (result.id || result.block_id) + ')');
      closeParamCorrelationModal();

      if (typeof wz3LoadAttachedBlocks === 'function') wz3LoadAttachedBlocks();
      if (typeof wz3LoadBlocks === 'function') wz3LoadBlocks();
      if (typeof refreshBlocksList === 'function') refreshBlocksList();
    } catch (e) {
      console.error('pcAddToReport error:', e);
      alert('Ошибка сохранения: ' + e.message);
    }
  };

  document.addEventListener('click', function (e) {
    if (e.target && e.target.id === 'param-correlation-modal') closeParamCorrelationModal();
  });
  document.addEventListener('keydown', function (e) {
    const m = $('param-correlation-modal');
    if (e.key === 'Escape' && m && m.style.display === 'flex') closeParamCorrelationModal();
  });
})();
