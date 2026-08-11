/*
 * pressure_spectrum_widget.js — модалка «Спектр распределения давления».
 *
 * Поток: openPressureSpectrum() → psCompute() (POST /api/pressure-spectrum/compute)
 *   → превью через window.renderChapter (тот же рендер, что в отчёте — паритет)
 *   → psAddToReport() (POST /api/customer-daily/blocks, kind='pressure_spectrum').
 *
 * Переиспользуемо: chapter передаётся в opts и пишется в params.chapter блока.
 *   openPressureSpectrum({ wellId, wellNumber, chapter: 'observation' });
 */
(function () {
  function $(id) { return document.getElementById(id); }

  const _state = { wellId: null, wellNumber: '', chapter: 'observation', snapshot: null, available: [] };

  // ── Сравнение спектров: список доступных сохранённых спектров скважины ──
  const _CH_RU = { observation: 'Наблюдение', adaptation: 'Адаптация', customer: 'Заказчик' };
  function _psEsc(s) { return String(s == null ? '' : s).replace(/[&<>"]/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;' }[c])); }
  function _psOverlayLabel(b) {
    const per = (b.data_snapshot || {}).period || {};
    const ch = (b.params && b.params.chapter) || '';
    const chRu = _CH_RU[ch] || ch || 'спектр';
    return chRu + ': ' + (per.from || '?') + '–' + (per.to || '?');
  }
  async function _psFetchAvailable() {
    const list = $('ps-compare-list');
    _state.available = [];
    if (list) list.innerHTML = '<span style="color:#9ca3af;">Загрузка списка…</span>';
    if (!_state.wellId) return;
    try {
      // Список для сравнения — только спектры ТЕКУЩЕГО цикла. Без этого в
      // блок 2026 г. подмешивались спектры 2024 г. с другого захода.
      // Цикл не выбран → как раньше, все спектры скважины.
      const _cyc = window.wzCycleId ? ('&cycle_id=' + window.wzCycleId) : '';
      const r = await fetch('/api/customer-daily/blocks?well_id=' + _state.wellId + '&kinds=pressure_spectrum' + _cyc);
      const j = await r.json();
      _state.available = (j.blocks || []).filter((b) => b.data_snapshot && b.data_snapshot.signals);
      _psRenderCompareList();
    } catch (e) {
      console.warn('ps compare list', e);
      if (list) list.innerHTML = '<span style="color:#dc2626;">Ошибка загрузки списка спектров.</span>';
    }
  }
  function _psRenderCompareList() {
    const list = $('ps-compare-list');
    if (!list) return;
    if (!_state.available.length) {
      list.innerHTML = '<span style="color:#9ca3af;">Нет сохранённых спектров для этой скважины.</span>';
      return;
    }
    list.innerHTML = _state.available.map((b) =>
      `<label style="display:flex;align-items:center;gap:0.4rem;cursor:pointer;">
        <input type="checkbox" value="${b.id}" onchange="psRedraw()">
        <span>${_psEsc(_psOverlayLabel(b))}${b.title ? ' — ' + _psEsc(b.title) : ''}</span>
      </label>`).join('');
  }
  // Считывает отмеченные спектры из чек-листа → snapshot.overlays.
  function _psApplyOverlays() {
    if (!_state.snapshot) return;
    const boxes = document.querySelectorAll('#ps-compare-list input[type=checkbox]:checked');
    const overlays = [];
    boxes.forEach((cb) => {
      const blk = _state.available.find((b) => String(b.id) === cb.value);
      const s = blk && blk.data_snapshot;
      if (!s || !s.signals) return;
      overlays.push({
        block_id: blk.id,
        label: _psOverlayLabel(blk),
        period: s.period || {},
        signals: { p_tube: s.signals.p_tube, dp: s.signals.dp },
      });
    });
    _state.snapshot.overlays = overlays;
  }

  // Настройки отображения (тип/цвет) — frontend, применяются перерисовкой.
  function _psDisplay() {
    const ct = $('ps-chart-type'); const ca = $('ps-color-auto'); const cc = $('ps-color');
    const sn = $('ps-show-normal');
    return {
      chart_type: ct ? ct.value : 'stairs',
      color_auto: ca ? !!ca.checked : true,
      color: cc ? cc.value : '#2563eb',
      show_normal: sn ? !!sn.checked : false,
    };
  }
  // Настройки "parts" — флаги отображения секций (show_bimodal и др.)
  function _psParts() {
    const sb = $('ps-show-bimodal');
    return {
      show_bimodal: sb ? !!sb.checked : true,  // по умолчанию включено
    };
  }
  // Критерии стабильности — применяются при расчёте (backend).
  function _psCriteria() {
    const num = (id) => { const v = parseFloat(($(id) || {}).value); return isNaN(v) ? null : v; };
    return {
      cv_threshold: num('ps-cv'),
      outlier_threshold: num('ps-outl'),
      niqr_p_stable: num('ps-niqr-p-s'),
      niqr_p_moderate: num('ps-niqr-p-m'),
      niqr_dp_stable: num('ps-niqr-dp-s'),
      niqr_dp_moderate: num('ps-niqr-dp-m'),
      remove_outliers: !!(($('ps-remove-outliers') || {}).checked),
    };
  }
  function _psRenderPreview() {
    if (!_state.snapshot) return;
    _state.snapshot.display = _psDisplay();
    _psApplyOverlays();  // синхронизируем наложения из чек-листа перед рендером
    const block = {
      id: 'pspreview', kind: 'pressure_spectrum',
      title: 'Спектр распределения давления', in_report: true,
      params: { chapter: _state.chapter, parts: _psParts() },
      data_snapshot: _state.snapshot,
    };
    if (typeof window.renderChapter === 'function') {
      window.renderChapter([block], { containerId: 'ps-preview-container', chapterTitle: 'Превью' });
    } else {
      $('ps-preview-container').textContent = 'Снимок получен (рендер недоступен).';
    }
  }
  // Перерисовка превью по смене типа/цвета (без пересчёта).
  window.psRedraw = function () { _psRenderPreview(); };

  window.openPressureSpectrum = function (opts) {
    opts = opts || {};
    _state.wellId = opts.wellId;
    _state.wellNumber = opts.wellNumber || '';
    _state.chapter = opts.chapter || 'observation';
    _state.period_report_id = opts.period_report_id || null;  // изоляция отчёта (глава period)
    _state.snapshot = null;

    if (!_state.wellId) { alert('Сначала выберите скважину.'); return; }

    // Период по умолчанию: переданный или последние 30 дней
    const today = new Date();
    const from = new Date(today); from.setDate(from.getDate() - 30);
    $('ps-well-number').value = _state.wellNumber;
    $('ps-date-from').value = opts.dateFrom || from.toISOString().slice(0, 10);
    $('ps-date-to').value = opts.dateTo || today.toISOString().slice(0, 10);
    $('ps-bin-p').value = opts.binP || 0.2;
    $('ps-bin-dp').value = opts.binDp || 0.1;
    $('ps-status').textContent = '';
    $('ps-preview-container').innerHTML = '';
    $('ps-add-btn').disabled = true;
    // Сброс отображения к умолчанию
    if ($('ps-chart-type')) $('ps-chart-type').value = 'stairs';
    if ($('ps-color-auto')) $('ps-color-auto').checked = true;
    if ($('ps-show-normal')) $('ps-show-normal').checked = false;
    if ($('ps-remove-outliers')) $('ps-remove-outliers').checked = false;
    if ($('ps-show-bimodal')) $('ps-show-bimodal').checked = true;  // вкл по умолчанию

    // Список доступных спектров для сравнения (наложения)
    if ($('ps-compare-details')) $('ps-compare-details').open = false;
    _psFetchAvailable();

    $('pressure-spectrum-modal').style.display = 'flex';
  };

  window.closePressureSpectrumModal = function () {
    $('pressure-spectrum-modal').style.display = 'none';
    _state.snapshot = null;
  };

  window.psCompute = async function () {
    const df = $('ps-date-from').value;
    const dt = $('ps-date-to').value;
    const bp = parseFloat($('ps-bin-p').value) || 0.2;
    const bdp = parseFloat($('ps-bin-dp').value) || 0.1;

    if (!_state.wellId || !df || !dt) { $('ps-status').textContent = 'Заполните период.'; return; }

    $('ps-status').textContent = 'Расчёт...';
    $('ps-add-btn').disabled = true;
    try {
      const resp = await fetch('/api/pressure-spectrum/compute', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(Object.assign({
          well_id: _state.wellId, period_from: df, period_to: dt,
          bin_width_pressure: bp, bin_width_dp: bdp,
        }, _psCriteria())),
      });
      if (!resp.ok) {
        const err = await resp.json().catch(() => ({}));
        throw new Error(err.detail || ('HTTP ' + resp.status));
      }
      const data = await resp.json();
      _state.snapshot = data.snapshot;

      // Превью тем же рендером, что и отчёт (PARITY) + текущее отображение
      _psRenderPreview();

      if (data.ok) {
        $('ps-status').textContent = '';
        $('ps-add-btn').disabled = false;
      } else {
        $('ps-status').textContent = 'Нет данных за период (' + (data.snapshot.block_status || '') + ').';
      }
    } catch (e) {
      console.error('psCompute error:', e);
      $('ps-status').textContent = 'Ошибка: ' + e.message;
    }
  };

  window.psAddToReport = async function () {
    if (!_state.snapshot) { alert('Сначала выполните расчёт.'); return; }
    const s = _state.snapshot;
    const per = s.period || {};
    // Встраиваем наложения + готовый вердикт сравнения (для HTML и PDF —
    // единый источник, PDF-форматтер только отображает s.comparison).
    _psApplyOverlays();
    const hasOverlays = (s.overlays || []).length > 0;
    s.comparison = (hasOverlays && window.buildPressureSpectrumComparison)
      ? window.buildPressureSpectrumComparison(s) : null;
    const title = `Спектр распределения давления (${per.from || ''} — ${per.to || ''})`
      + (hasOverlays ? ' — сравнение' : '');
    try {
      // Явная привязка к текущему циклу. Без неё сервер падает на
      // resolve_cycle_id по дате, а у спектра date_from нет (период лежит в
      // params.period) → блок уезжал в последний цикл скважины и «пропадал».
      const _cycQ = window.wzCycleId ? ('?cycle_id=' + window.wzCycleId) : '';
      const resp = await fetch('/api/customer-daily/blocks' + _cycQ, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          well_id: _state.wellId,
          kind: 'pressure_spectrum',
          title: title,
          params: {
            chapter: _state.chapter, source: _state.chapter,
            period_report_id: _state.period_report_id,
            period: per,
            bin_width_pressure: s.bin_width_pressure,
            bin_width_dp: s.bin_width_dp,
            overlay_count: (s.overlays || []).length,
            parts: _psParts(),
          },
          data_snapshot: s,
        }),
      });
      if (!resp.ok) {
        const err = await resp.json().catch(() => ({}));
        throw new Error(err.detail || ('HTTP ' + resp.status));
      }
      const result = await resp.json();
      alert('Блок «Спектр давления» добавлен в отчёт (ID: ' + (result.id || result.block_id) + ')');
      closePressureSpectrumModal();

      // Обновить списки блоков, если функции доступны
      if (typeof wz3LoadAttachedBlocks === 'function') wz3LoadAttachedBlocks();
      if (typeof wz3LoadBlocks === 'function') wz3LoadBlocks();
      if (typeof refreshBlocksList === 'function') refreshBlocksList();
    } catch (e) {
      console.error('psAddToReport error:', e);
      alert('Ошибка сохранения: ' + e.message);
    }
  };

  document.addEventListener('click', function (e) {
    if (e.target && e.target.id === 'pressure-spectrum-modal') closePressureSpectrumModal();
  });
  document.addEventListener('keydown', function (e) {
    const m = $('pressure-spectrum-modal');
    if (e.key === 'Escape' && m && m.style.display === 'flex') closePressureSpectrumModal();
  });
})();
