/**
 * 批量目标选择器组件（增量 PRD P0-02 / P1-05）
 *
 * 职责：
 * - 6 维筛选条件表单（node / namespace / pod / label selector / 名称匹配 / 资源类型）
 * - 调用 E-01 `/tasks/targets/preview` 展开预览（复用 api.js safePost）
 * - `requires_confirm` 二次确认、去重 / 上限提示
 * - 复用 MultiConnSelector 的多选 / 全选 / indeterminate 模式
 *
 * 视觉：沿用项目既有暗色主题与 CSS 变量（--bg/--bg1/--bg2/--ln/--a/--a3/--a5/--a6/
 * --tx/--tx2/--tx3/--mono），不引入框架、不自创视觉风格。
 */
const BatchTargetSelector = (function () {
  'use strict';

  const _POLL_INTERVAL = 2000;      // 与 execution-progress.js 一致（Q-04：2 秒轮询）
  const _MAX_POLL_ATTEMPTS = 150;   // 与 execution-progress.js 一致
  const _PREVIEW_LIMIT = 200;
  let _root = null;
  let _cluster = '';
  let _preview = null;
  let _selected = new Set();
  let _pollTimer = null;
  let _pollAttempts = 0;
  let _onSubmit = null;

  const _FILTER_FIELDS = [
    { key: 'node', label: '节点', placeholder: 'node-a, node-b' },
    { key: 'namespace', label: '命名空间', placeholder: 'default, kube-system（留空=全部）' },
    { key: 'pod', label: 'Pod', placeholder: 'java-0, java-1' },
    { key: 'label_selector', label: '标签选择器', placeholder: 'app=java,env=prod' },
    { key: 'name_pattern', label: '名称匹配', placeholder: 'java-*（仅字母数字 . _ * ? -）' },
  ];

  function _esc(value) {
    if (value === null || value === undefined) return '';
    return String(value)
      .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
      .replace(/"/g, '&quot;').replace(/'/g, '&#039;');
  }

  function _styles() {
    // 只使用项目既有 CSS 变量，不新增配色
    return `
      .bts-wrap{background:var(--bg1);border:1px solid var(--ln);border-radius:10px;padding:14px 16px;color:var(--tx);font-family:var(--mono);font-size:12px}
      .bts-title{font-size:13px;font-weight:700;color:var(--tx);margin:0 0 12px;letter-spacing:.3px}
      .bts-grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(210px,1fr));gap:10px}
      .bts-field{display:flex;flex-direction:column;gap:4px}
      .bts-field label{color:var(--tx2);font-size:11px}
      .bts-field input,.bts-field select{background:var(--bg2);border:1px solid var(--ln);border-radius:6px;color:var(--tx);padding:7px 9px;font-family:var(--mono);font-size:12px;outline:none;transition:border-color .2s,box-shadow .2s}
      .bts-field input:focus,.bts-field select:focus{border-color:var(--a);box-shadow:0 0 0 3px color-mix(in srgb,var(--a) 14%,transparent)}
      .bts-actions{display:flex;gap:8px;align-items:center;flex-wrap:wrap;margin-top:12px}
      .bts-btn{background:var(--bg2);border:1px solid var(--ln2);color:var(--tx);border-radius:6px;padding:7px 14px;font-family:var(--mono);font-size:12px;cursor:pointer;transition:background .2s,border-color .2s}
      .bts-btn:hover{background:var(--bg3);border-color:var(--a)}
      .bts-btn:focus-visible{outline:2px solid var(--a);outline-offset:2px}
      .bts-btn[disabled]{opacity:.5;cursor:not-allowed}
      .bts-btn-primary{background:var(--a);border-color:var(--a);color:var(--on-accent);font-weight:700}
      .bts-btn-primary:hover{background:var(--a2);border-color:var(--a2)}
      .bts-meta{color:var(--tx2);font-size:11px;margin-top:10px;line-height:1.6}
      .bts-warn{color:var(--a6);}
      .bts-list{margin-top:12px;max-height:260px;overflow:auto;border:1px solid var(--ln);border-radius:6px}
      .bts-row{display:flex;align-items:center;gap:8px;padding:7px 10px;border-bottom:1px solid var(--ln);transition:background .15s}
      .bts-row:last-child{border-bottom:none}
      .bts-row:hover{background:var(--hover-bg)}
      .bts-row input[type=checkbox]{accent-color:var(--a);cursor:pointer}
      .bts-row .bts-key{flex:1;color:var(--tx2);word-break:break-all}
      .bts-row .bts-node{color:var(--a2);font-size:11px}
      .bts-badge{padding:2px 7px;border-radius:4px;font-size:10px;font-weight:700}
      .bts-badge.ok{background:var(--ok-soft);color:var(--ok)}
      .bts-badge.warn{background:var(--warn-soft);color:var(--a6)}
      .bts-badge.fail{background:var(--err-soft);color:color-mix(in srgb,var(--a5) 90%,var(--tx))}
      .bts-empty{padding:14px;color:var(--tx3);text-align:center}
      @media (prefers-reduced-motion:reduce){.bts-btn,.bts-field input,.bts-field select,.bts-row{transition:none}}
    `;
  }

  function _ensureStyles() {
    if (document.getElementById('btsStyles')) return;
    const style = document.createElement('style');
    style.id = 'btsStyles';
    style.textContent = _styles();
    document.head.appendChild(style);
  }

  function _markup() {
    const fields = _FILTER_FIELDS.map(field => `
      <div class="bts-field">
        <label for="bts_${field.key}">${_esc(field.label)}</label>
        <input id="bts_${field.key}" data-filter-key="${field.key}"
               type="text" placeholder="${_esc(field.placeholder)}" />
      </div>`).join('');
    return `
      <div class="bts-wrap" id="btsWrap">
        <h3 class="bts-title">批量目标筛选（6 维 AND，同维度多值 OR）</h3>
        <div class="bts-grid">
          ${fields}
          <div class="bts-field">
            <label for="bts_resource_type">资源类型</label>
            <select id="bts_resource_type" data-filter-key="resource_type">
              <option value="pod">pod（执行单元）</option>
              <option value="deployment">deployment（展开为 pod）</option>
              <option value="statefulset">statefulset（展开为 pod）</option>
              <option value="daemonset">daemonset（展开为 pod）</option>
              <option value="node">node（本迭代仅预留，返回 unsupported）</option>
            </select>
          </div>
          <div class="bts-field">
            <label for="bts_limit">展开上限</label>
            <input id="bts_limit" type="number" min="1" max="500" value="${_PREVIEW_LIMIT}" />
          </div>
        </div>
        <div class="bts-actions">
          <button class="bts-btn" id="btsPreviewBtn" type="button">展开预览</button>
          <button class="bts-btn" id="btsSelectAllBtn" type="button">全选</button>
          <button class="bts-btn" id="btsClearBtn" type="button">清空选择</button>
          <button class="bts-btn bts-btn-primary" id="btsSubmitBtn" type="button" disabled>确认并下发批次</button>
        </div>
        <div class="bts-meta" id="btsMeta">请先展开预览确认目标边界，避免误操作全集群。</div>
        <div class="bts-list" id="btsList"><div class="bts-empty">暂无预览结果</div></div>
      </div>`;
  }

  function init(container, options) {
    _ensureStyles();
    const target = typeof container === 'string'
      ? document.getElementById(container) : container;
    if (!target) return null;
    _root = target;
    _cluster = (options && options.cluster) || '';
    _onSubmit = (options && options.onSubmit) || null;
    _selected = new Set();
    _preview = null;
    _root.innerHTML = _markup();
    _bind();
    return api();
  }

  function _bind() {
    const previewBtn = _root.querySelector('#btsPreviewBtn');
    const selectAllBtn = _root.querySelector('#btsSelectAllBtn');
    const clearBtn = _root.querySelector('#btsClearBtn');
    const submitBtn = _root.querySelector('#btsSubmitBtn');
    if (previewBtn) previewBtn.addEventListener('click', preview);
    if (selectAllBtn) selectAllBtn.addEventListener('click', selectAll);
    if (clearBtn) clearBtn.addEventListener('click', clearSelection);
    if (submitBtn) submitBtn.addEventListener('click', submit);
  }

  function _filterValue() {
    const value = { node: [], namespace: [], pod: [] };
    _root.querySelectorAll('[data-filter-key]').forEach(element => {
      const key = element.dataset.filterKey;
      const raw = (element.value || '').trim();
      if (key === 'node' || key === 'namespace' || key === 'pod') {
        value[key] = raw ? raw.split(',').map(item => item.trim()).filter(Boolean) : [];
      } else {
        value[key] = raw;
      }
    });
    value.resource_type = value.resource_type || 'pod';
    return value;
  }

  function _limit() {
    const element = _root.querySelector('#bts_limit');
    const parsed = parseInt(element && element.value, 10);
    return (Number.isFinite(parsed) && parsed > 0) ? Math.min(parsed, 500) : _PREVIEW_LIMIT;
  }

  async function preview() {
    if (!_cluster) {
      _setMeta('请先选择集群。', 'fail');
      return null;
    }
    const button = _root.querySelector('#btsPreviewBtn');
    if (button) button.disabled = true;
    try {
      // 复用 api.js safePost（credentials:'include'，C6）
      const response = await safePost('/tasks/targets/preview', {
        cluster: _cluster, filter: _filterValue(), limit: _limit(),
      });
      _preview = (response && response.data) || null;
      _selected = new Set();
      _render();
      return _preview;
    } catch (error) {
      _setMeta('展开预览失败：' + (error.message || '未知错误'), 'fail');
      return null;
    } finally {
      if (button) button.disabled = false;
    }
  }

  function _render() {
    const list = _root.querySelector('#btsList');
    const submitBtn = _root.querySelector('#btsSubmitBtn');
    if (!list) return;
    if (!_preview || !_preview.targets || !_preview.targets.length) {
      list.innerHTML = '<div class="bts-empty">未匹配到目标</div>';
      if (submitBtn) submitBtn.disabled = true;
      return;
    }
    list.innerHTML = _preview.targets.map(item => `
      <label class="bts-row" for="bts_cb_${_esc(item.target_key).replace(/[^A-Za-z0-9_-]/g, '_')}">
        <input type="checkbox" id="bts_cb_${_esc(item.target_key).replace(/[^A-Za-z0-9_-]/g, '_')}"
               data-target-key="${_esc(item.target_key)}" />
        <span class="bts-key">${_esc(item.target_key)}</span>
        <span class="bts-node">node: ${_esc(item.node || '-')}</span>
      </label>`).join('');
    list.querySelectorAll('input[type=checkbox]').forEach(checkbox => {
      checkbox.addEventListener('change', () => {
        const key = checkbox.dataset.targetKey;
        if (checkbox.checked) _selected.add(key);
        else _selected.delete(key);
        _updateMeta();
      });
    });
    if (submitBtn) submitBtn.disabled = false;
    _updateMeta();
  }

  function _updateMeta() {
    if (!_preview) return;
    const parts = [
      `展开 ${_preview.total} 个目标`,
      `去重 ${_preview.deduplicated}`,
      `已选 ${_selected.size}`,
    ];
    if (_preview.truncated) parts.push('<span class="bts-warn">已达上限并截断</span>');
    if (_preview.requires_confirm) {
      parts.push('<span class="bts-warn">跨命名空间或超上限，需二次确认</span>');
    }
    _setMeta(parts.join(' · '), _preview.requires_confirm ? 'warn' : 'ok');
  }

  function _setMeta(html, tone) {
    const meta = _root.querySelector('#btsMeta');
    if (!meta) return;
    const badge = tone === 'fail' ? 'fail' : (tone === 'warn' ? 'warn' : 'ok');
    meta.innerHTML = `<span class="bts-badge ${badge}">${_esc(tone || 'i')}</span> ${html}`;
  }

  function selectAll() {
    if (!_preview) return;
    _preview.targets.forEach(item => _selected.add(item.target_key));
    const list = _root.querySelector('#btsList');
    if (list) {
      list.querySelectorAll('input[type=checkbox]').forEach(cb => { cb.checked = true; });
    }
    _updateMeta();
  }

  function clearSelection() {
    _selected = new Set();
    const list = _root.querySelector('#btsList');
    if (list) {
      list.querySelectorAll('input[type=checkbox]').forEach(cb => { cb.checked = false; });
    }
    _updateMeta();
  }

  function getSelectedTargets() {
    return Array.from(_selected);
  }

  function submit() {
    if (!_preview) return null;
    if (_preview.requires_confirm && !window.confirm(
      '当前展开为跨命名空间或超过上限的目标集合，确认继续下发批次？')) {
      return null;
    }
    const payload = {
      cluster: _cluster,
      filter: _filterValue(),
      target_keys: getSelectedTargets(),
      confirmed: true,
      limit: _limit(),
    };
    if (typeof _onSubmit === 'function') _onSubmit(payload);
    return payload;
  }

  /**
   * 复用 execution-progress.js 的 2 秒轮询节奏，指向新增 E-05 端点。
   * 不启用 websocket-client.js（已禁用，Q-04）。
   */
  function startProgressPolling(batchId, onUpdate, onFinished) {
    stopProgressPolling();
    _pollAttempts = 0;
    const tick = async () => {
      _pollAttempts += 1;
      if (_pollAttempts > _MAX_POLL_ATTEMPTS) { stopProgressPolling(); return; }
      try {
        const response = await safeGet('/tasks/batches/' + encodeURIComponent(batchId) + '/progress');
        const progress = (response && response.data) || {};
        if (typeof onUpdate === 'function') onUpdate(progress);
        if (progress.finished) {
          stopProgressPolling();
          if (typeof onFinished === 'function') onFinished(progress);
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

  function api() {
    return {
      init, preview, selectAll, clearSelection, getSelectedTargets, submit,
      startProgressPolling, stopProgressPolling,
    };
  }

  return api();
})();

window.BatchTargetSelector = BatchTargetSelector;
