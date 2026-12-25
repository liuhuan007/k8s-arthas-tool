/**
 * 批次看板组件（增量 PRD P0-06/08/09、P1-04）
 *
 * 职责：
 * - 按目标 / 按任务双维切换（E-09 `/tasks/aggregations`）
 * - 部分成功 `partial_success` / 中断 `interrupted` 的显式标识
 * - 失败分类码筛选（E-06 `/tasks/batches/<id>/results`）
 * - 进度条（复用 toolbox.js 的 batch-result-badge / renderBatchSummary 视觉语言）
 * - 2 秒轮询 E-05（复用 execution-progress.js 节奏，不启用 WebSocket）
 *
 * 视觉：沿用项目既有暗色主题 CSS 变量，不引入框架、不自创视觉风格。
 */
const BatchDashboard = (function () {
  'use strict';

  const _POLL_INTERVAL = 2000;
  const _MAX_POLL_ATTEMPTS = 150;
  const _STATUS_LABELS = {
    pending: '待执行', running: '运行中', success: '成功',
    partial_success: '部分成功', failed: '失败', timeout: '超时',
    cancelled: '已取消', interrupted: '连接中断',
  };
  const _STATUS_TONE = {
    pending: 'info', running: 'info', success: 'ok',
    partial_success: 'warn', failed: 'fail', timeout: 'warn',
    cancelled: 'info', interrupted: 'warn',
  };
  let _root = null;
  let _dimension = 'by_target';
  let _batchId = '';
  let _failureCode = '';
  let _pollTimer = null;
  let _pollAttempts = 0;
  let _lastProgress = null;

  function _esc(value) {
    if (value === null || value === undefined) return '';
    return String(value)
      .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
      .replace(/"/g, '&quot;').replace(/'/g, '&#039;');
  }

  function _styles() {
    return `
      .bd-wrap{background:var(--bg1);border:1px solid var(--ln);border-radius:10px;padding:14px 16px;color:var(--tx);font-family:var(--mono);font-size:12px}
      .bd-head{display:flex;align-items:center;gap:10px;flex-wrap:wrap;margin-bottom:12px}
      .bd-title{font-size:13px;font-weight:700;color:var(--tx);margin:0;flex:1;letter-spacing:.3px}
      .bd-tabs{display:flex;gap:6px}
      .bd-tab{background:var(--bg2);border:1px solid var(--ln);color:var(--tx2);border-radius:6px;padding:6px 12px;font-family:var(--mono);font-size:11px;cursor:pointer;transition:background .2s,border-color .2s}
      .bd-tab:hover{border-color:var(--a)}
      .bd-tab.on{background:var(--a);border-color:var(--a);color:var(--on-accent);font-weight:700}
      .bd-tab:focus-visible,.bd-btn:focus-visible{outline:2px solid var(--a);outline-offset:2px}
      .bd-select{background:var(--bg2);border:1px solid var(--ln);border-radius:6px;color:var(--tx);padding:6px 9px;font-family:var(--mono);font-size:11px}
      .bd-btn{background:var(--bg2);border:1px solid var(--ln2);color:var(--tx);border-radius:6px;padding:6px 12px;font-family:var(--mono);font-size:11px;cursor:pointer;transition:background .2s,border-color .2s}
      .bd-btn:hover{background:var(--bg3);border-color:var(--a)}
      .bd-btn[disabled]{opacity:.5;cursor:not-allowed}
      .bd-progress{height:8px;border-radius:4px;background:var(--bg2);border:1px solid var(--ln);overflow:hidden;margin:10px 0}
      .bd-progress-fill{height:100%;background:var(--a);transition:width .25s;box-shadow:0 0 10px color-mix(in srgb,var(--a) 35%,transparent)}
      .bd-meta{display:flex;gap:10px;align-items:center;flex-wrap:wrap;color:var(--tx2);font-size:11px}
      .bd-badge{padding:3px 9px;border-radius:4px;font-size:10px;font-weight:700}
      .bd-badge.ok{background:var(--ok-soft);color:var(--ok);border:1px solid color-mix(in srgb,var(--ok) 30%,transparent)}
      .bd-badge.fail{background:var(--err-soft);color:color-mix(in srgb,var(--a5) 90%,var(--tx));border:1px solid color-mix(in srgb,var(--err) 30%,transparent)}
      .bd-badge.warn{background:var(--warn-soft);color:var(--a6);border:1px solid color-mix(in srgb,var(--warn) 30%,transparent)}
      .bd-badge.info{background:var(--soft-bg);color:var(--a2);border:1px solid color-mix(in srgb,var(--a) 30%,transparent)}
      .bd-table{width:100%;border-collapse:collapse;margin-top:12px;font-size:11px}
      .bd-table th{text-align:left;color:var(--tx3);font-weight:600;padding:7px 8px;border-bottom:1px solid var(--ln2);white-space:nowrap}
      .bd-table td{padding:7px 8px;border-bottom:1px solid var(--ln);color:var(--tx2);word-break:break-all}
      .bd-table tr:hover td{background:var(--hover-bg)}
      .bd-empty{padding:16px;text-align:center;color:var(--tx3)}
      .bd-legend{color:var(--tx3);font-size:10px;margin-top:10px;line-height:1.6}
      @media (prefers-reduced-motion:reduce){.bd-tab,.bd-btn,.bd-progress-fill{transition:none}}
    `;
  }

  function _ensureStyles() {
    if (document.getElementById('bdStyles')) return;
    const style = document.createElement('style');
    style.id = 'bdStyles';
    style.textContent = _styles();
    document.head.appendChild(style);
  }

  function _markup() {
    return `
      <div class="bd-wrap" id="bdWrap">
        <div class="bd-head">
          <h3 class="bd-title">批次结果看板</h3>
          <div class="bd-tabs" role="tablist" aria-label="聚合维度">
            <button class="bd-tab on" data-dimension="by_target" type="button" role="tab">按目标</button>
            <button class="bd-tab" data-dimension="by_task" type="button" role="tab">按任务</button>
          </div>
          <select class="bd-select" id="bdFailureCode" aria-label="失败分类码筛选">
            <option value="">全部失败分类</option>
            <option value="target_not_found">target_not_found</option>
            <option value="forbidden">forbidden</option>
            <option value="connection_lost">connection_lost</option>
            <option value="timeout">timeout</option>
            <option value="credential_invalid">credential_invalid</option>
            <option value="cancelled">cancelled</option>
            <option value="unsupported">unsupported</option>
            <option value="unknown">unknown</option>
          </select>
          <button class="bd-btn" id="bdRefreshBtn" type="button">刷新</button>
        </div>
        <div class="bd-meta" id="bdStatusRow"><span class="bd-badge info">未加载</span></div>
        <div class="bd-progress" aria-label="批次进度"><div class="bd-progress-fill" id="bdProgressFill" style="width:0%"></div></div>
        <div class="bd-meta" id="bdProgressText">done/total：0/0</div>
        <div id="bdTable"><div class="bd-empty">选择批次后查看双维聚合</div></div>
        <div class="bd-legend">
          徽标语义沿用 toolbox.js 的 <code style="color:var(--a2)">batch-result-badge</code>：
          ✓ 成功 / ✕ 失败；新增 ⚠ 表示部分成功或连接中断（专有态）。
          进度 2 秒轮询 E-05，终态后连续 3 次恒定。
        </div>
      </div>`;
  }

  function init(container, options) {
    _ensureStyles();
    const target = typeof container === 'string'
      ? document.getElementById(container) : container;
    if (!target) return null;
    _root = target;
    _batchId = (options && options.batchId) || '';
    _dimension = (options && options.dimension) || 'by_target';
    _failureCode = '';
    _lastProgress = null;
    _root.innerHTML = _markup();
    _bind();
    if (_batchId) refresh();
    return api();
  }

  function _bind() {
    _root.querySelectorAll('.bd-tab').forEach(tab => {
      tab.addEventListener('click', () => setDimension(tab.dataset.dimension));
    });
    const select = _root.querySelector('#bdFailureCode');
    if (select) select.addEventListener('change', () => {
      _failureCode = select.value || '';
      refresh();
    });
    const refreshBtn = _root.querySelector('#bdRefreshBtn');
    if (refreshBtn) refreshBtn.addEventListener('click', refresh);
  }

  function setBatchId(batchId) {
    _batchId = batchId || '';
    _lastProgress = null;
    if (_batchId) refresh();
  }

  function setDimension(dimension) {
    if (dimension !== 'by_target' && dimension !== 'by_task') return;
    _dimension = dimension;
    _root.querySelectorAll('.bd-tab').forEach(tab => {
      tab.classList.toggle('on', tab.dataset.dimension === dimension);
    });
    refresh();
  }

  function _statusBadge(status) {
    const tone = _STATUS_TONE[status] || 'info';
    const label = _STATUS_LABELS[status] || status || '未知';
    return `<span class="bd-badge ${tone}">${_esc(label)}</span>`;
  }

  /** 复用 toolbox.js renderBatchSummary / batch-result-badge 的语义（组合，不重写其实现）。 */
  function _summaryBadges(summary) {
    const safe = summary || {};
    return `<span class="bd-badge ok">✓ 成功 ${Number(safe.success || 0)}</span>
            <span class="bd-badge fail">✕ 失败 ${Number(safe.failed || 0)}</span>
            <span class="bd-badge warn">⊘ 跳过 ${Number(safe.skipped || 0)}</span>`;
  }

  function _renderProgress(progress) {
    if (!progress || !_root) return;
    _lastProgress = progress;
    const total = Number(progress.total || 0);
    const done = Number(progress.done || 0);
    const percent = total > 0 ? Math.min(100, Math.floor(done / total * 100)) : 0;
    const fill = _root.querySelector('#bdProgressFill');
    if (fill) fill.style.width = percent + '%';
    const text = _root.querySelector('#bdProgressText');
    if (text) text.textContent = `done/total：${done}/${total}（${percent}%）· 当前目标：${progress.current_target || '-'} · 重试：${progress.retry_count || 0}`;
    const statusRow = _root.querySelector('#bdStatusRow');
    if (statusRow) statusRow.innerHTML = _statusBadge(progress.status_7)
      + _summaryBadges(_summaryCache);
  }

  let _summaryCache = {};

  async function refresh() {
    if (!_root) return null;
    const refreshBtn = _root.querySelector('#bdRefreshBtn');
    if (refreshBtn) refreshBtn.disabled = true;
    try {
      // 复用 api.js safeGet / safePost（credentials:'include'，C6）
      if (_batchId) {
        const detail = await safeGet('/tasks/batches/' + encodeURIComponent(_batchId));
        _summaryCache = ((detail && detail.data) || {}).summary || {};
      }
      const params = { dimension: _dimension, batch_id: _batchId, limit: 50, offset: 0 };
      const response = await safeGet('/tasks/aggregations', params);
      const payload = (response && response.data) || { items: [], total: 0 };
      _renderTable(payload.items || []);
      if (_lastProgress) _renderProgress(_lastProgress);
      else {
        const statusRow = _root.querySelector('#bdStatusRow');
        if (statusRow) statusRow.innerHTML = _statusBadge(_lastProgress ? _lastProgress.status_7 : 'pending')
          + _summaryBadges(_summaryCache);
      }
      return payload;
    } catch (error) {
      const table = _root.querySelector('#bdTable');
      if (table) table.innerHTML = `<div class="bd-empty">加载失败：${_esc(error.message || '未知错误')}</div>`;
      if (typeof window.showBatchFailure === 'function') {
        window.showBatchFailure('unknown', { details: error.message });
      }
      return null;
    } finally {
      if (refreshBtn) refreshBtn.disabled = false;
    }
  }

  function _renderTable(items) {
    const table = _root.querySelector('#bdTable');
    if (!table) return;
    if (!items || !items.length) {
      table.innerHTML = '<div class="bd-empty">暂无聚合结果</div>';
      return;
    }
    const header = _dimension === 'by_target'
      ? '<tr><th>目标 target_key</th><th>最后状态</th><th>成功</th><th>失败</th><th>超时</th><th>取消</th><th>进行中</th><th>p50 / p95 (ms)</th></tr>'
      : '<tr><th>任务分组键</th><th>command_hash</th><th>execution_source</th><th>目标数</th><th>成功率</th><th>部分成功批次</th><th>失败分类分布</th><th>p95 (ms)</th></tr>';
    const rows = items.map(item => {
      if (_dimension === 'by_target') {
        return `<tr>
          <td>${_esc(item.group_key)}</td>
          <td>${_statusBadge(item.last_status)}</td>
          <td>${Number(item.success_count || 0)}</td>
          <td>${Number(item.failed_count || 0)}</td>
          <td>${Number(item.timeout_count || 0)}</td>
          <td>${Number(item.cancelled_count || 0)}</td>
          <td>${Number(item.in_progress_count || 0)}</td>
          <td>${Number(item.p50_duration_ms || 0)} / ${Number(item.p95_duration_ms || 0)}</td>
        </tr>`;
      }
      const distribution = item.failure_code_distribution || {};
      const codes = Object.keys(distribution).map(code => `${_esc(code)}:${distribution[code]}`).join(' ') || '-';
      return `<tr>
        <td>${_esc(item.group_key)}</td>
        <td>${_esc(item.command_hash)}</td>
        <td>${_esc(item.execution_source)}</td>
        <td>${Number(item.target_count || 0)}</td>
        <td>${(Number(item.success_rate || 0) * 100).toFixed(1)}%</td>
        <td>${Number(item.partial_success_batches || 0)}</td>
        <td>${codes}</td>
        <td>${Number(item.p95_duration_ms || 0)}</td>
      </tr>`;
    }).join('');
    table.innerHTML = `<table class="bd-table">${header}${rows}</table>`;
  }

  /** 2 秒轮询 E-05（复用 execution-progress.js 的节奏与 150 次上限，Q-04 无 WebSocket）。 */
  function startProgressPolling(batchId) {
    stopProgressPolling();
    _batchId = batchId || _batchId;
    _pollAttempts = 0;
    const tick = async () => {
      _pollAttempts += 1;
      if (_pollAttempts > _MAX_POLL_ATTEMPTS) { stopProgressPolling(); return; }
      try {
        const response = await safeGet('/tasks/batches/' + encodeURIComponent(_batchId) + '/progress');
        const progress = (response && response.data) || {};
        _renderProgress(progress);
        if (progress.finished) {
          stopProgressPolling();
          refresh();
        }
      } catch (error) {
        stopProgressPolling();
        if (typeof window.showBatchFailure === 'function') {
          window.showBatchFailure('unknown', { details: error.message });
        }
      }
    };
    tick();
    _pollTimer = setInterval(tick, _POLL_INTERVAL);
    return _pollTimer;
  }

  function stopProgressPolling() {
    if (_pollTimer) { clearInterval(_pollTimer); _pollTimer = null; }
  }

  function renderBatchSummary(summary) {
    _summaryCache = summary || {};
    return _summaryBadges(_summaryCache);
  }

  function api() {
    return {
      init, refresh, setBatchId, setDimension, startProgressPolling,
      stopProgressPolling, renderBatchSummary, _statusBadge,
    };
  }

  return api();
})();

window.BatchDashboard = BatchDashboard;
