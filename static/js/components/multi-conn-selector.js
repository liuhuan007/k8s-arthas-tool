/**
 * 多连接选择器组件
 *
 * 功能:
 * - 当用户需要操作但当前没有选中连接时,弹出模态框展示所有活跃连接
 * - 用户可以选择一个连接作为当前操作上下文
 * - 支持连接卡片展示(集群/命名空间/Pod/运行时/状态)
 * - 只有 1 个活跃连接时自动选中,不弹出
 */

// ═══════════════════════════════════════════════════════════
// 多连接选择器
// ═══════════════════════════════════════════════════════════

const MultiConnSelector = (function() {
  'use strict';

  let _modal = null;
  let _connections = [];
  let _onSelect = null;
  // P1-05：单选 → 多选（默认 multiple=false，既有单选调用方零回归）
  let _multiple = false;
  let _selectedTargets = new Set();

  /**
   * 初始化模态框 DOM
   */
  function init() {
    if (_modal) return;

    _modal = document.createElement('div');
    _modal.id = 'multiConnSelectorModal';
    _modal.className = 'mcs-modal';
    _modal.innerHTML = `
      <div class="mcs-backdrop" onclick="MultiConnSelector.close()"></div>
      <div class="mcs-dialog">
        <div class="mcs-header">
          <h3>🔌 选择连接</h3>
          <p>请选择一个活跃连接作为当前操作上下文</p>
          <button class="mcs-close" onclick="MultiConnSelector.close()">✕</button>
        </div>
        <div class="mcs-body" id="mcsConnList">
          <!-- 连接卡片将在这里渲染 -->
        </div>
        <div class="mcs-footer">
          <button class="mcs-btn mcs-btn-cancel" onclick="MultiConnSelector.close()">取消</button>
        </div>
      </div>
    `;

    document.body.appendChild(_modal);
  }

  /**
   * 显示选择器
   * @param {Array} connections - 连接列表
   * @param {Function} onSelect - 选择回调 function(connId)
   */
  function show(connections, onSelect, options) {
    init();
    _connections = connections || [];
    _onSelect = onSelect;
    // options.multiple 默认 false：保持既有单选 API 与 DOM 结构向后兼容
    _multiple = !!(options && options.multiple);
    _selectedTargets = new Set();

    if (_connections.length === 0) {
      toast('没有活跃的连接', 'warn');
      return;
    }

    // 只有 1 个活跃连接时,自动选中（多选模式下也直接回传数组形式由调用方决定）
    if (_connections.length === 1) {
      const conn = _connections[0];
      toast(`自动选中连接: ${conn.cluster_name || conn.cluster}/${conn.namespace}/${conn.pod_name || conn.pod}`, 'i');
      if (_multiple) {
        _selectedTargets.add(conn.id);
        if (onSelect) onSelect([conn.id]);
      } else if (onSelect) {
        onSelect(conn.id);
      }
      return;
    }

    renderConnections();
    _modal.classList.add('show');
  }

  /**
   * 渲染连接卡片列表
   */
  function renderConnections() {
    const list = document.getElementById('mcsConnList');
    if (!list) return;

    if (_connections.length === 0) {
      list.innerHTML = '<div class="mcs-empty">暂无活跃连接</div>';
      return;
    }

    list.innerHTML = _connections.map(conn => {
      const level = inferLevel(conn);
      const levelIcon = level === 'arthas' ? '⚡' : '🔵';
      const levelLabel = level === 'arthas' ? 'Arthas' : 'Pod';
      const runtime = getRuntimeInfo(conn);
      const isActive = conn.id === window._currentConnId;

      const checked = _selectedTargets.has(conn.id) ? 'checked' : '';
      // 多选模式下用 checkbox + indeterminate 模式（复用 connections.js /
      // sampling-history.js 的全选 / 取消全选交互）；单选模式保持原卡片点击语义。
      const checkbox = _multiple
        ? `<input type="checkbox" class="mcs-check" data-conn-id="${esc(conn.id)}" ${checked}
                  aria-label="选择连接 ${esc(conn.id)}" />`
        : '';
      const clickHandler = _multiple
        ? ''
        : `onclick="MultiConnSelector.select('${esc(conn.id)}')"`;
      return `
        <div class="mcs-card ${isActive ? 'active' : ''}" ${clickHandler}>
          <div class="mcs-card-header">
            ${checkbox}
            <span class="mcs-level-badge ${level}">${levelIcon} ${levelLabel}</span>
            ${isActive ? '<span class="mcs-active-badge">✓ 当前</span>' : ''}
          </div>
          <div class="mcs-card-body">
            <div class="mcs-row">
              <span class="mcs-label">集群</span>
              <span class="mcs-value">${esc(conn.cluster_name || conn.cluster || '—')}</span>
            </div>
            <div class="mcs-row">
              <span class="mcs-label">命名空间</span>
              <span class="mcs-value">${esc(conn.namespace || '—')}</span>
            </div>
            <div class="mcs-row">
              <span class="mcs-label">Pod</span>
              <span class="mcs-value">${esc(conn.pod_name || conn.pod || '—')}</span>
            </div>
            ${runtime ? `
            <div class="mcs-row">
              <span class="mcs-label">运行时</span>
              <span class="mcs-value">${runtime}</span>
            </div>
            ` : ''}
            ${conn.java_pid ? `
            <div class="mcs-row">
              <span class="mcs-label">Java PID</span>
              <span class="mcs-value">${conn.java_pid}</span>
            </div>
            ` : ''}
            ${conn.arthas_version ? `
            <div class="mcs-row">
              <span class="mcs-label">Arthas</span>
              <span class="mcs-value">v${esc(conn.arthas_version)}</span>
            </div>
            ` : ''}
          </div>
        </div>
      `;
    }).join('');

    if (_multiple) {
      // 全选 / 取消全选 + indeterminate 状态计算（P1-05）
      const footer = _modal.querySelector('.mcs-footer');
      if (footer && !footer.querySelector('#mcsSelectAll')) {
        const selectAll = document.createElement('label');
        selectAll.className = 'mcs-select-all';
        selectAll.innerHTML = `<input type="checkbox" id="mcsSelectAll" /> 全选 <span id="mcsSelectedCount">0</span> 项`;
        footer.insertBefore(selectAll, footer.firstChild);
        const confirm = document.createElement('button');
        confirm.className = 'mcs-btn mcs-btn-confirm';
        confirm.id = 'mcsConfirmMulti';
        confirm.textContent = '确认选择';
        footer.appendChild(confirm);
        footer.addEventListener('change', _onFooterChange);
        footer.addEventListener('click', _onFooterClick);
      }
      list.querySelectorAll('.mcs-check').forEach(checkbox => {
        checkbox.addEventListener('change', () => {
          const connId = checkbox.dataset.connId;
          if (checkbox.checked) _selectedTargets.add(connId);
          else _selectedTargets.delete(connId);
          _syncSelectAll();
        });
      });
      _syncSelectAll();
    }
  }

  function _onFooterChange(event) {
    if (!event.target || event.target.id !== 'mcsSelectAll') return;
    _selectedTargets = event.target.checked
      ? new Set(_connections.map(conn => conn.id))
      : new Set();
    const list = document.getElementById('mcsConnList');
    if (list) {
      list.querySelectorAll('.mcs-check').forEach(checkbox => {
        checkbox.checked = _selectedTargets.has(checkbox.dataset.connId);
      });
    }
    _syncSelectAll();
  }

  function _onFooterClick(event) {
    if (!event.target || event.target.id !== 'mcsConfirmMulti') return;
    if (_onSelect) _onSelect(getSelectedTargets());
    close();
  }

  function _syncSelectAll() {
    const all = document.getElementById('mcsSelectAll');
    const count = document.getElementById('mcsSelectedCount');
    if (count) count.textContent = String(_selectedTargets.size);
    if (all) {
      const total = _connections.length;
      all.checked = total > 0 && _selectedTargets.size === total;
      // indeterminate 语义与 sampling-history.js:259-270 一致
      all.indeterminate = _selectedTargets.size > 0 && _selectedTargets.size < total;
    }
  }

  /** 返回 target_key[] / connection id[]，供 batch-target-selector.js 消费。 */
  function getSelectedTargets() {
    return Array.from(_selectedTargets);
  }

  /** 既有单选调用方保留：返回首个选中值。 */
  function getSelected() {
    return _selectedTargets.size ? Array.from(_selectedTargets)[0] : '';
  }

  /**
   * 选择连接（单选模式原语义不变）
   */
  function select(connId) {
    if (_multiple) {
      if (_selectedTargets.has(connId)) _selectedTargets.delete(connId);
      else _selectedTargets.add(connId);
      renderConnections();
      return;
    }
    _selectedTargets = new Set([connId]);
    if (_onSelect) {
      _onSelect(connId);
    }
    close();
  }

  /**
   * 关闭选择器
   */
  function close() {
    if (_modal) {
      _modal.classList.remove('show');
    }
    _connections = [];
    _onSelect = null;
    _multiple = false;
    _selectedTargets = new Set();
  }

  /**
   * 推断连接层级
   */
  function inferLevel(conn) {
    if (conn.level) return conn.level;
    if (conn.local_port || conn.arthas_version || conn.java_pid) return 'arthas';
    if (conn.runtime_type || conn.runtime) return 'pod';
    return 'pod';
  }

  /**
   * 获取运行时信息
   */
  function getRuntimeInfo(conn) {
    if (conn.runtime && typeof conn.runtime === 'object') {
      const rt = conn.runtime;
      const type = rt.type || rt.runtime_type;
      const ver = rt.version || rt.runtime_version;
      return ver ? `${type} ${ver}` : type;
    }
    if (conn.runtime_type) {
      return conn.runtime_version ? `${conn.runtime_type} ${conn.runtime_version}` : conn.runtime_type;
    }
    return null;
  }

  /**
   * HTML 转义
   */
  function esc(str) {
    if (!str) return '';
    return String(str)
      .replace(/&/g, '&amp;')
      .replace(/</g, '&lt;')
      .replace(/>/g, '&gt;')
      .replace(/"/g, '&quot;')
      .replace(/'/g, '&#039;');
  }

  // 暴露公共 API（既有 init/show/select/close 签名不变，新增多选能力）
  return {
    init,
    show,
    select,
    close,
    getSelectedTargets,
    getSelected
  };
})();

// 暴露到全局
window.MultiConnSelector = MultiConnSelector;

// ── [batch] 新增批次组件的懒加载引导（index.html 冻结，不改） ────────────────
// 架构设计要求「新增文件为主、既有文件最小增量」；static/index.html 不在本次
// 允许修改的 5 个既有文件内，因此由此处一次性注入两个新增组件的 <script>，
// 保证 window.BatchTargetSelector / window.BatchDashboard 真实可用且只加载一次。
(function ensureBatchComponents() {
  'use strict';
  const sources = [
    'js/components/batch-target-selector.js?v=20261107a',
    'js/components/batch-dashboard.js?v=20261107a'
  ];
  function inject() {
    sources.forEach(function (src) {
      if (document.querySelector('script[src="' + src + '"]')) return;
      const script = document.createElement('script');
      script.src = src;
      script.async = false;
      document.head.appendChild(script);
    });
  }
  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', inject, { once: true });
  } else {
    inject();
  }
  window.BatchComponents = window.BatchComponents || { reload: inject };
})();
