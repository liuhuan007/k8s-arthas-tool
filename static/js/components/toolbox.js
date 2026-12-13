/**
 * 工具箱组件 - 工具包与脚本模板管理
 */
(function() {
  'use strict';

  // ═══════════════════════════════════════════════════════════════
  // State & Constants
  // ═══════════════════════════════════════════════════════════════

  let _allTools = { binary: [], script: [] };
  let _scriptCatalogMeta = null;
  let _scriptCatalogPage = 1;
  let _scriptCatalogPageSize = 20;
  let _scriptSearchTimer = null;
  let _scriptCatalogRequest = 0;
  let _toolboxLifecycleController = null;
  let _distProbeRequest = 0;
  let _toolboxSearch = { binary: '', script: '', dist: '' };

  const RECENT_TARGETS_KEY = 'toolbox-recent-targets';
  const MAX_RECENT_TARGETS = 5;

  window.renderToolbox = async function() {
    const mount = document.getElementById('toolboxLifecycleMount');
    const legacy = document.getElementById('toolboxLegacyWorkspace');
    if (!mount || typeof window.renderToolboxLifecycle !== 'function') {
      return window.openToolboxLegacyWorkspace();
    }
    if (legacy) legacy.hidden = true;
    mount.hidden = false;
    _toolboxLifecycleController = await window.renderToolboxLifecycle('toolboxLifecycleMount', {
      refresh: async function () {
        if (_toolboxLifecycleController) await _toolboxLifecycleController.refresh();
      }
    });
    return _toolboxLifecycleController;
  };

  window.openToolboxLegacyWorkspace = async function() {
    const legacy = document.getElementById('toolboxLegacyWorkspace');
    const mount = document.getElementById('toolboxLifecycleMount');
    if (legacy) legacy.hidden = false;
    if (mount) mount.hidden = true;
    await Promise.all([loadBinaryTools(), loadScriptTemplates()]);
    hardenToolboxSearchInputs();
    initToolboxRealtimeRefresh();
  };

  // ═══════════════════════════════════════════════════════════════
  // Tab Switching & Search
  // ═══════════════════════════════════════════════════════════════

  window.switchToolboxTab = function(tab, btn) {
    document.querySelectorAll('.toolbox-tab').forEach(t => t.classList.remove('active'));
    btn.classList.add('active');
    document.querySelectorAll('.tab-content').forEach(c => c.classList.remove('active'));
    document.getElementById('tab-' + tab).classList.add('active');
    hardenToolboxSearchInputs();
  };

  window.filterBinaryTools = function(query) {
    if (!_toolboxSearch.binary && isToolboxAutofillValue(query)) {
      hardenToolboxSearchInputs();
      return;
    }
    _toolboxSearch.binary = (query || '').trim();
    query = String(query || '').toLowerCase();
    const filtered = _allTools.binary.filter(t =>
      !query || t.name?.toLowerCase().includes(query) ||
      t.file_name?.toLowerCase().includes(query) ||
      t.tool_type?.toLowerCase().includes(query) ||
      t.description?.toLowerCase().includes(query) ||
      t.usage_markdown?.toLowerCase().includes(query) ||
      (t.supported_systems || []).join(' ').toLowerCase().includes(query)
    );
    renderBinaryToolCards(filtered);
    document.getElementById('countBinary').textContent = _allTools.binary.length;
  };

  function isToolboxAutofillValue(value) {
    const text = String(value || '').trim().toLowerCase();
    return text === 'admin' || text === 'administrator' || text.includes('@');
  }

  function syncToolboxSearchInput(input) {
    if (!input) return;
    const expected = input.id === 'searchBinary'
      ? _toolboxSearch.binary
      : input.id === 'searchScript'
        ? _toolboxSearch.script
        : input.id === 'distHistorySearch'
          ? _toolboxSearch.dist
          : '';
    if (isToolboxAutofillValue(input.value) && !expected) {
      input.value = '';
      input.dispatchEvent(new Event('input', { bubbles: true }));
    }
  }

  function hardenToolboxSearchInputs() {
    ['searchBinary', 'searchScript', 'distHistorySearch'].forEach(id => {
      const input = document.getElementById(id);
      if (!input) return;
      if (window.ConnectionPool && typeof window.ConnectionPool.hardenSearchInput === 'function') {
        window.ConnectionPool.hardenSearchInput(input);
      }
      input.setAttribute('name', '');
      input.setAttribute('autocomplete', 'off');
      input.setAttribute('autocorrect', 'off');
      input.setAttribute('autocapitalize', 'off');
      input.setAttribute('spellcheck', 'false');
      input.setAttribute('data-lpignore', 'true');
      input.setAttribute('data-1p-ignore', 'true');
      input.setAttribute('data-bwignore', 'true');
      input.setAttribute('data-form-type', 'other');
      syncToolboxSearchInput(input);
      [120, 350, 800, 1500, 3000].forEach(delay => setTimeout(() => syncToolboxSearchInput(input), delay));
    });
  }

  function setText(id, text) {
    const el = document.getElementById(id);
    if (el) el.textContent = text;
  }

  function updateToolboxMetrics() {
    const binary = _allTools.binary || [];
    const active = binary.filter(tool => tool.status === 'active' && !toolRequiresUpload(tool)).length;
    const pending = binary.filter(tool => toolRequiresUpload(tool) || toolHasMissingArtifacts(tool)).length;
    setText('tbMetricActive', active);
    setText('tbMetricPending', pending);
    setText('tbMetricScript', _scriptCatalogMeta ? _scriptCatalogMeta.total : '—');
  }

  function updateScriptCatalogMeta() {
    if (!_scriptCatalogMeta) return;
    const meta = _scriptCatalogMeta;
    setText('countScript', meta.total);
    setText('tbMetricScript', meta.total);
    setText('toolboxScriptCatalogHint',
      `历史 ${meta.total_records} 条记录，canonical 去重后 ${meta.total} 个模板，历史重复 ${meta.legacy_duplicate_count} 条；历史记录保留不删除。`);
    setText('toolboxScriptPageHint', `第 ${meta.page} / ${Math.max(1, Math.ceil(meta.total / meta.page_size))} 页`);
    const previous = document.getElementById('toolboxScriptPrevPage');
    const next = document.getElementById('toolboxScriptNextPage');
    if (previous) previous.disabled = meta.page <= 1;
    if (next) next.disabled = meta.page * meta.page_size >= meta.total;
  }

  function updateSearchFeedback(type, visibleCount, totalCount) {
    const query = _toolboxSearch[type] || '';
    const hintId = type === 'binary' ? 'toolboxBinaryResultHint' : 'toolboxScriptResultHint';
    const clearId = type === 'binary' ? 'clearSearchBinary' : 'clearSearchScript';
    const noun = type === 'binary' ? '工具' : '脚本';
    setText(hintId, query ? `匹配 ${visibleCount} / ${totalCount} 个${noun}` : `显示全部 ${totalCount} 个${noun}`);
    const clear = document.getElementById(clearId);
    if (clear) clear.classList.toggle('show', !!query);
  }

  window.toolboxClearSearch = function(type) {
    if (type !== 'binary' && type !== 'script') return;
    _toolboxSearch[type] = '';
    const input = document.getElementById(type === 'binary' ? 'searchBinary' : 'searchScript');
    if (input) input.value = '';
    if (type === 'binary') {
      renderBinaryToolCards(_allTools.binary || []);
    } else {
      _scriptCatalogPage = 1;
      loadScriptTemplates();
    }
  };

  function renderSupportedSystems(tool) {
    const systems = tool.supported_systems || [];
    if (!systems.length) return '<span class="badge badge-low">system: auto</span>';
    return systems.slice(0, 5).map(s => `<span class="badge badge-low">${esc(s)}</span>`).join('');
  }

  function renderArtifactSummary(tool) {
    const artifacts = tool.artifacts || [];
    if (!artifacts.length) return '';
    return `
      <div class="toolbox-artifacts">
        ${artifacts.map(a => `
          <span class="toolbox-artifact-chip" title="${esc(a.file_path || a.source_url || '')}">
            ${esc(a.system || 'universal')} · ${esc(a.file_name || '-')} · ${a.file_path ? '已下载' : '待上传'}
          </span>
        `).join('')}
      </div>
    `;
  }

  function toolRequiresUpload(tool) {
    const artifacts = Array.isArray(tool.artifacts) ? tool.artifacts : [];
    return artifacts.length > 0 && artifacts.every(a => !a.file_path);
  }

  function toolHasMissingArtifacts(tool) {
    const artifacts = Array.isArray(tool.artifacts) ? tool.artifacts : [];
    return artifacts.some(a => !a.file_path);
  }

  function renderUploadPendingNotice(tool) {
    if (!toolRequiresUpload(tool) && !toolHasMissingArtifacts(tool)) return '';
    const title = toolRequiresUpload(tool) ? '待上传制品' : '部分系统待补齐';
    const text = toolRequiresUpload(tool)
      ? '当前只有说明和使用方法，macOS/Linux/Windows 制品需要从系统后台上传后才能分发。'
      : '已有部分系统制品可用，未上传系统会在分发时禁用，避免误选空占位。';
    return `
      <div class="toolbox-card-usage" style="border-color:color-mix(in srgb, var(--warn) 35%, transparent);background:var(--warn-soft)">
        <div class="toolbox-card-usage-title" style="color:var(--warn)">${title}</div>
        <div class="toolbox-card-usage-text">${text}</div>
      </div>
    `;
  }

  function _findTool(toolId, toolType) {
    return (_allTools[toolType] || []).find(t => String(t.id) === String(toolId)) || null;
  }

  function _distributionArtifacts(tool) {
    const artifacts = Array.isArray(tool?.artifacts) ? tool.artifacts : [];
    if (artifacts.length) {
      const priority = system => {
        const text = String(system || '').toLowerCase();
        if (text === 'linux' || text === 'linux-x64') return 0;
        if (text === 'universal') return 1;
        if (text.includes('linux')) return 2;
        if (text.includes('mac') || text.includes('darwin')) return 3;
        if (text.includes('win')) return 4;
        return 5;
      };
      return [...artifacts].sort((left, right) => {
        const leftReady = left.file_path ? 0 : 1;
        const rightReady = right.file_path ? 0 : 1;
        if (leftReady !== rightReady) return leftReady - rightReady;
        return priority(left.system) - priority(right.system);
      });
    }
    return (tool?.supported_systems || []).map(system => ({
      system,
      file_name: tool.file_name || tool.name || '',
      install_path: tool.install_path || '',
    }));
  }

  function _artifactLabel(artifact) {
    const system = artifact.system || 'universal';
    const fileName = artifact.file_name ? ` · ${artifact.file_name}` : '';
    const status = artifact.file_path ? '' : ' · 未下载';
    return `${system}${fileName}${status}`;
  }

  function renderUsageBlock(tool) {
    const usage = tool.usage_markdown || tool.launch_command || tool.description || '';
    if (!usage) return '';
    const firstLine = usage.split('\n').find(Boolean) || usage;
    return `
      <div class="toolbox-card-usage">
        <div class="toolbox-card-usage-title" style="display:flex;align-items:center;justify-content:space-between;gap:8px">
          <span>Usage</span>
          <button class="btn btn-g btn-sm" style="padding:2px 8px;font-size:11px" onclick="openToolUsageModal(${tool.id}, 'binary')">查看使用方法</button>
        </div>
        <div class="toolbox-card-usage-text">${esc(firstLine)}</div>
        ${tool.launch_command ? `<code>${esc(tool.launch_command)}</code>` : ''}
      </div>
    `;
  }

  window.openToolUsageModal = function(toolId, toolType = 'binary') {
    const tool = _findTool(toolId, toolType);
    if (!tool) { toast('工具不存在', 'warn'); return; }

    const artifacts = _distributionArtifacts(tool);
    const pendingUpload = toolRequiresUpload(tool);
    const usage = tool.usage_markdown || tool.description || '暂无使用说明，请在编辑工具时补充 Usage / runbook。';
    const systems = (tool.supported_systems || []).length ? tool.supported_systems.join(', ') : 'auto / universal';
    const artifactRows = artifacts.length ? artifacts.map(a => `
      <div style="display:grid;grid-template-columns:110px minmax(120px,1fr) minmax(160px,1fr);gap:8px;padding:8px 0;border-bottom:1px solid var(--ln);font-size:12px">
        <span style="color:var(--a);font-weight:600">${esc(a.system || 'universal')}</span>
        <span title="${esc(a.file_path || a.source_url || '')}">${esc(a.file_name || tool.file_name || tool.name || '-')}</span>
        <span style="color:var(--tx2)" title="${esc(a.install_path || tool.install_path || '')}">${esc(a.install_path || tool.install_path || '-')}</span>
      </div>
    `).join('') : '<div style="font-size:12px;color:var(--tx3);padding:8px 0">暂无多系统制品信息</div>';

    const body = `
      <div style="display:flex;flex-direction:column;gap:14px">
        <div style="display:grid;grid-template-columns:90px 1fr;gap:8px;font-size:12px">
          <span style="color:var(--tx3)">工具名称</span><strong>${esc(tool.name || tool.file_name || '-')}</strong>
          <span style="color:var(--tx3)">工具类型</span><span>${esc(tool.tool_type || '-')}</span>
          <span style="color:var(--tx3)">支持系统</span><span>${esc(systems)}</span>
          <span style="color:var(--tx3)">安装路径</span><code style="white-space:normal;word-break:break-all">${esc(tool.install_path || '-')}</code>
        </div>
        ${tool.launch_command ? `
          <div>
            <div style="display:flex;align-items:center;justify-content:space-between;margin-bottom:6px">
              <label class="fl" style="margin:0">启动命令</label>
              <button class="btn btn-g btn-sm" onclick="toolboxCopyToolField(${tool.id}, '${toolType}', 'launch_command')">复制命令</button>
            </div>
            <pre style="margin:0;background:var(--bg2);border:1px solid var(--ln);border-radius:8px;padding:10px;white-space:pre-wrap;word-break:break-all;color:var(--tx);font-size:12px">${esc(tool.launch_command)}</pre>
          </div>
        ` : ''}
        <div>
          <div style="display:flex;align-items:center;justify-content:space-between;margin-bottom:6px">
            <label class="fl" style="margin:0">使用方法 / Runbook</label>
            <button class="btn btn-g btn-sm" onclick="toolboxCopyToolField(${tool.id}, '${toolType}', 'usage_markdown')">复制说明</button>
          </div>
          <pre style="margin:0;max-height:260px;overflow:auto;background:var(--bg2);border:1px solid var(--ln);border-radius:8px;padding:12px;white-space:pre-wrap;word-break:break-word;color:var(--tx);font-size:12px;line-height:1.65">${esc(usage)}</pre>
        </div>
        <div>
          <div style="display:flex;align-items:center;justify-content:space-between;margin-bottom:6px">
            <label class="fl" style="margin:0">多系统制品</label>
            <button class="btn btn-g btn-sm" onclick="toolboxCopyToolField(${tool.id}, '${toolType}', 'install_path')">复制安装路径</button>
          </div>
          <div style="background:var(--bg3);border:1px solid var(--ln);border-radius:8px;padding:0 10px">${artifactRows}</div>
        </div>
      </div>
    `;
    const footer = `
      <button class="btn btn-g" onclick="this.closest('.capability-modal-overlay').remove()">关闭</button>
      ${pendingUpload
        ? `<button class="btn btn-p" onclick="openEditBinaryModal(${tool.id}); this.closest('.capability-modal-overlay').remove()">上传制品</button>`
        : `<button class="btn btn-p" onclick="openDistributeModal(${tool.id}, '${toolType}', '${esc(tool.install_path || '')}'); this.closest('.capability-modal-overlay').remove()">去分发</button>`}
    `;
    _openModal(`工具使用方法：${esc(tool.name || tool.file_name || '-')}`, body, footer);
  };

  window.toolboxCopyToolField = async function(toolId, toolType, field) {
    const tool = _findTool(toolId, toolType || 'binary');
    if (!tool) { toast('工具不存在', 'warn'); return; }
    const text = tool[field] || '';
    if (!text) { toast('暂无可复制内容', 'warn'); return; }
    try {
      if (navigator.clipboard?.writeText) {
        await navigator.clipboard.writeText(text);
      } else {
        const textarea = document.createElement('textarea');
        textarea.value = text;
        textarea.style.position = 'fixed';
        textarea.style.left = '-9999px';
        document.body.appendChild(textarea);
        textarea.select();
        document.execCommand('copy');
        textarea.remove();
      }
      toast('已复制', 'ok');
    } catch (e) {
      toast(`复制失败：${e.message}`, 'err');
    }
  };

  window.filterScriptTemplates = function(query) {
    if (!_toolboxSearch.script && isToolboxAutofillValue(query)) {
      hardenToolboxSearchInputs();
      return;
    }
    _toolboxSearch.script = (query || '').trim();
    _scriptCatalogPage = 1;
    const clear = document.getElementById('clearSearchScript');
    if (clear) clear.classList.toggle('show', !!_toolboxSearch.script);
    clearTimeout(_scriptSearchTimer);
    _scriptSearchTimer = setTimeout(loadScriptTemplates, 250);
  };

  window.toolboxScriptPage = function(delta) {
    const totalPages = _scriptCatalogMeta
      ? Math.max(1, Math.ceil(_scriptCatalogMeta.total / _scriptCatalogPageSize))
      : 1;
    _scriptCatalogPage = Math.min(totalPages, Math.max(1, _scriptCatalogPage + delta));
    loadScriptTemplates();
  };

  window.refreshToolboxLegacy = async function() {
    await Promise.all([loadBinaryTools(), loadScriptTemplates()]);
    hardenToolboxSearchInputs();
  };

  // ═══════════════════════════════════════════════════════════════
  // Recent Targets (localStorage)
  // ═══════════════════════════════════════════════════════════════

  function _loadRecentTargets() {
    try {
      const raw = localStorage.getItem(RECENT_TARGETS_KEY);
      return raw ? JSON.parse(raw) : [];
    } catch (e) {
      return [];
    }
  }

  function _saveRecentTarget(target) {
    const targets = _loadRecentTargets();
    const key = `${target.cluster}/${target.namespace}/${target.pod}/${target.container || ''}`;
    const existing = targets.findIndex(t =>
      `${t.cluster}/${t.namespace}/${t.pod}/${t.container || ''}` === key
    );
    if (existing >= 0) {
      targets.splice(existing, 1);
    }
    targets.unshift({ ...target, last_used: new Date().toISOString() });
    if (targets.length > MAX_RECENT_TARGETS) {
      targets.length = MAX_RECENT_TARGETS;
    }
    localStorage.setItem(RECENT_TARGETS_KEY, JSON.stringify(targets));
  }

  function _renderRecentTargets(containerId) {
    const container = document.getElementById(containerId);
    if (!container) return;
    const targets = _loadRecentTargets();
    if (targets.length === 0) {
      container.innerHTML = '<div class="dist-recent-empty">暂无最近使用的目标</div>';
      return;
    }
    container.innerHTML = targets.map((t, i) => `
      <div class="dist-recent-item" data-index="${i}">
        <div class="dist-recent-target">
          <span>${esc(t.cluster)}</span>
          <span class="sep">/</span>
          <span>${esc(t.namespace)}</span>
          <span class="sep">/</span>
          <span>${esc(t.pod)}</span>
          ${t.container ? `<span class="sep">(${esc(t.container)})</span>` : ''}
        </div>
        <span class="dist-recent-select">选择</span>
      </div>
    `).join('');
  }

  // ═══════════════════════════════════════════════════════════════
  // Modal Management
  // ═══════════════════════════════════════════════════════════════

  window.openModal = function(modalId) {
    const modal = document.getElementById(modalId);
    if (modal) modal.classList.remove('hidden');
  };

  window.closeModal = function(modalId) {
    if (modalId) {
      const modal = document.getElementById(modalId);
      if (modal) modal.classList.add('hidden');
    } else {
      document.querySelectorAll('.modal-overlay').forEach(m => m.classList.add('hidden'));
      document.querySelectorAll('.dist-modal-overlay').forEach(m => m.remove());
    }
  };

  window.openDistributeHistory = function() {
    openModal('distHistoryModal');
    loadDistHistory();
  };

  let _distHistoryData = [];
  let _distHistoryFiltered = [];
  let _distHistoryFilter = 'all';

  async function loadDistHistory(page = 1) {
    const container = document.getElementById('distHistoryList');
    if (!container) return;
    container.innerHTML = '<div style="text-align:center;padding:40px;color:var(--tx2)">加载中...</div>';

    try {
      const limit = 10;
      const offset = (page - 1) * limit;
      const data = await safeGet(`/tasks/tool-packages/distributions?limit=${limit}&offset=${offset}`);
      _distHistoryData = data.distributions || [];
      renderDistHistory(_distHistoryData);
    } catch (e) {
      container.innerHTML = '<div style="text-align:center;padding:40px;color:var(--tx2)">加载失败</div>';
    }
  }

  function renderDistHistory(records) {
    const container = document.getElementById('distHistoryList');
    const countEl = document.getElementById('distHistoryCount');
    if (!container) return;

    let filtered = records;
    if (_distHistoryFilter !== 'all') {
      filtered = records.filter(r => r.status === _distHistoryFilter);
    }
    _distHistoryFiltered = filtered;

    if (filtered.length === 0) {
      container.innerHTML = '<div style="text-align:center;padding:40px;color:var(--tx2)">暂无分发记录</div>';
      if (countEl) countEl.textContent = '共 0 条记录';
      return;
    }

    if (countEl) countEl.textContent = `共 ${filtered.length} 条记录`;

    container.innerHTML = filtered.map((r, index) => {
      const statusClass = r.status === 'success' ? 'running' : 'stopped';
      const statusText = r.status === 'success' ? '成功' : '失败';
      const recordTime = r.distributed_at || r.created_at;
      const time = recordTime ? new Date(recordTime).toLocaleString('zh-CN') : '-';
      const target = `${r.target_cluster || ''} / ${r.target_namespace || ''} / ${r.target_pod || ''}`;
      const duration = r.duration_ms ? `${(r.duration_ms / 1000).toFixed(1)}s` : '-';
      const toolName = r.tool_name || r.package_name || r.tool_id || '-';
      const failReason = formatDistFailureReason(r);
      const canCleanup = r.status === 'success' && r.install_path;
      const cleanupCell = canCleanup
        ? `<button class="btn btn-g btn-sm" onclick="cleanupDistributedRecord(${index})">清理</button>`
        : '<span style="color:var(--tx3)">-</span>';

      return `
        <div style="display:grid;grid-template-columns:60px 130px minmax(160px,1fr) minmax(180px,1.2fr) 70px 70px 90px;gap:8px;padding:12px 16px;border-bottom:1px solid var(--ln);font-size:12px;align-items:center">
          <div><span style="background:var(--soft-bg);color:var(--a);padding:2px 6px;border-radius:4px;font-size:10px">Pod</span></div>
          <div style="color:var(--tx2);font-size:11px">${esc(time)}</div>
          <div>
            <div style="font-weight:600">${esc(target)}</div>
            <div style="font-size:10px;color:var(--tx3)">${esc(toolName)}</div>
          </div>
          <div title="${esc(failReason.full)}" style="font-size:10px;color:${failReason.text === '-' ? 'var(--tx3)' : 'var(--err)'};line-height:1.45;word-break:break-word">${esc(failReason.text)}</div>
          <div><span class="badge badge-${statusClass}">${statusText}</span></div>
          <div style="color:var(--tx2);font-size:11px">${duration}</div>
          <div>${cleanupCell}</div>
        </div>
      `;
    }).join('');
  }

  window.cleanupDistributedRecord = async function (index) {
    const record = _distHistoryFiltered[index];
    if (!record || !record.install_path) return;
    const who = `${record.target_cluster}/${record.target_namespace}/${record.target_pod}`;
    if (!confirm(`确认清理 ${who} 上的 ${record.install_path}？`)) return;
    try {
      const res = await _cleanupPodPath({
        cluster_name: record.target_cluster,
        namespace: record.target_namespace,
        pod_name: record.target_pod,
        container_name: record.target_container || '',
      }, record.install_path);
      if (res && res.ok === false) {
        toast(`清理失败：${res.error || '未知错误'}`, 'err');
        return;
      }
      toast('清理完成', 'ok');
      loadDistHistory();
    } catch (e) {
      toast(`清理失败：${e.message}`, 'err');
    }
  };

  function formatDistFailureReason(record) {
    const raw = [record.error_message, record.stderr].filter(Boolean).join('\n').trim();
    if (!raw) return { text: '-', full: '' };
    let reason = raw
      .replace(/^kubectl cp\s*失败[:：]?\s*/i, '')
      .replace(/^error:\s*/i, '')
      .replace(/\s+/g, ' ')
      .trim();
    if (/one of src or dest must be a local file specification/i.test(reason)) {
      reason = 'kubectl cp 目标路径格式错误，请重新发起分发';
    }
    return { text: reason.length > 90 ? reason.slice(0, 90) + '…' : reason, full: raw };
  }

  window.filterDistHistory = function(query) {
    if (!_toolboxSearch.dist && isToolboxAutofillValue(query)) {
      hardenToolboxSearchInputs();
      return;
    }
    _toolboxSearch.dist = (query || '').trim();
    query = String(query || '').toLowerCase();
    const filtered = _distHistoryData.filter(r =>
      !query ||
      (r.tool_name || '').toLowerCase().includes(query) ||
      (r.target_cluster || '').toLowerCase().includes(query) ||
      (r.target_pod || '').toLowerCase().includes(query)
    );
    renderDistHistory(filtered);
  };

  window.filterDistByStatus = function(status, btn) {
    _distHistoryFilter = status;
    btn.parentElement.querySelectorAll('.btn').forEach(b => b.classList.remove('active'));
    btn.classList.add('active');
    renderDistHistory(_distHistoryData);
  };

  // ═══════════════════════════════════════════════════════════════
  // 执行 Modal（脚本）
  // ═══════════════════════════════════════════════════════════════

  window.openExecuteModal = function(toolId, toolName, command) {
    const modal = document.createElement('div');
    modal.className = 'dist-modal-overlay';
    modal.id = `executeModal-${toolId}`;
    modal.innerHTML = `
      <div class="dist-modal" style="width:560px">
        <div class="dist-modal-header">
          <h3>执行: ${esc(toolName)}</h3>
          <button class="btn-close" onclick="closeModal('executeModal-${toolId}')">✕</button>
        </div>
        <div class="dist-modal-body">
          <div style="margin-bottom:16px">
            <label style="font-size:12px;font-weight:600;color:var(--tx2);display:block;margin-bottom:6px">命令预览</label>
            <div style="background:var(--bg2);padding:10px;border-radius:6px;font-family:monospace;font-size:12px;color:var(--a2)">
              ${esc(command || 'echo "Hello"')}
            </div>
          </div>

          <div style="margin-bottom:16px">
            <label style="font-size:12px;font-weight:600;color:var(--tx2);display:block;margin-bottom:6px">目标 Pod</label>
            <div style="display:flex;gap:12px">
              <div style="flex:1">
                <select class="inp"><option>选择集群...</option></select>
              </div>
              <div style="flex:1">
                <select class="inp"><option>选择 Pod...</option></select>
              </div>
            </div>
          </div>

          <div id="execResult-${toolId}" style="display:none">
            <label style="font-size:12px;font-weight:600;color:var(--tx2);display:block;margin-bottom:6px">执行结果</label>
            <div style="background:var(--bg2);border:1px solid var(--ln);border-radius:6px;padding:12px;font-family:monospace;font-size:11px;max-height:200px;overflow-y:auto">
              <div style="color:var(--tx3);margin-bottom:4px">$ ${esc(command || 'echo "Hello"')}</div>
              <div style="color:var(--ok)">Hello</div>
              <div style="color:var(--tx3);margin-top:8px">执行完成 (0.2s)</div>
            </div>
          </div>
        </div>
        <div class="dist-modal-footer">
          <button class="btn btn-g btn-sm" onclick="closeModal('executeModal-${toolId}')">取消</button>
          <button class="btn btn-p btn-sm" onclick="executeScript(${toolId})">执行</button>
        </div>
      </div>
    `;
    document.body.appendChild(modal);
  };

  window.executeScript = function(toolId) {
    const resultEl = document.getElementById(`execResult-${toolId}`);
    if (resultEl) {
      resultEl.style.display = 'block';
      toast('脚本执行成功', 'ok');
    }
  };

  // ═══════════════════════════════════════════════════════════════
  // 分发结果 Modal
  // ═══════════════════════════════════════════════════════════════

  window.openDistResultModal = function(results) {
    const modal = document.createElement('div');
    modal.className = 'modal-overlay';
    modal.id = 'distResultModal';

    const successCount = results.filter(r => r.status === 'success').length;
    const failedCount = results.filter(r => r.status === 'failed').length;

    modal.innerHTML = `
      <div class="modal" style="width:600px">
        <div class="modal-header">
          <h3>分发结果</h3>
          <button class="btn-close" onclick="closeModal('distResultModal')">✕</button>
        </div>
        <div class="modal-body">
          <div style="display:flex;gap:16px;margin-bottom:20px">
            <div style="flex:1;padding:12px;background:var(--ok-soft);border-radius:8px;text-align:center">
              <div style="font-size:24px;font-weight:700;color:var(--ok)">${successCount}</div>
              <div style="font-size:11px;color:var(--tx2)">成功</div>
            </div>
            <div style="flex:1;padding:12px;background:var(--err-soft);border-radius:8px;text-align:center">
              <div style="font-size:24px;font-weight:700;color:var(--err)">${failedCount}</div>
              <div style="font-size:11px;color:var(--tx2)">失败</div>
            </div>
          </div>
          <div style="display:flex;flex-direction:column;gap:8px">
            ${results.map(r => `
              <div style="display:flex;align-items:center;gap:10px;padding:10px;background:${r.status === 'success' ? 'var(--ok-soft)' : 'var(--err-soft)'};border:1px solid ${r.status === 'success' ? 'color-mix(in srgb, var(--ok) 20%, transparent)' : 'color-mix(in srgb, var(--err) 20%, transparent)'};border-radius:6px">
                <span style="color:${r.status === 'success' ? 'var(--ok)' : 'var(--err)'};font-size:14px">${r.status === 'success' ? '✓' : '✗'}</span>
                <div style="flex:1">
                  <div style="font-size:12px;font-weight:600">${esc(r.pod || '未知')}</div>
                  <div style="font-size:11px;color:var(--tx2)">${esc(r.cluster || '')} / ${esc(r.namespace || '')}</div>
                  ${r.error ? `<div style="font-size:10px;color:var(--err);margin-top:4px">${esc(r.error)}</div>` : ''}
                </div>
                <span class="badge badge-${r.status === 'success' ? 'running' : 'stopped'}" style="font-size:10px">${r.status === 'success' ? '成功' : '失败'}</span>
              </div>
            `).join('')}
          </div>
        </div>
        <div class="modal-footer">
          <button class="btn btn-g btn-sm" onclick="closeModal('distResultModal')">关闭</button>
        </div>
      </div>
    `;
    document.body.appendChild(modal);
  };

  // ═══════════════════════════════════════════════════════════════
  // Arthas 文档 Modal
  // ═══════════════════════════════════════════════════════════════

  window.openArthasDocModal = function(command) {
    const docs = {
      'jad': {
        title: 'jad - 反编译已运行代码',
        desc: '反编译指定类的源代码。可以用来查看正在运行的 Java 类的源码。',
        usage: 'jad [option] class-pattern [filter条件]',
        examples: [
          { comment: '反编译单个类', cmd: 'jad com.example.MyClass' },
          { comment: '反编译并输出到文件', cmd: 'jad -d /tmp arthas com.example.MyClass' },
          { comment: '只反编译指定方法', cmd: 'jad com.example.MyClass *testMethod*' },
        ],
        url: 'https://arthas.aliyun.com/doc/jad.html'
      },
      'thread': {
        title: 'thread - 线程堆栈',
        desc: '查看当前 JVM 线程堆栈信息。',
        usage: 'thread [option]',
        examples: [
          { comment: '查看所有线程', cmd: 'thread' },
          { comment: '查看最忙的3个线程', cmd: 'thread -n 3' },
          { comment: '查看指定线程', cmd: 'thread <id>' },
        ],
        url: 'https://arthas.aliyun.com/doc/thread.html'
      },
      'dashboard': {
        title: 'dashboard - 实时面板',
        desc: '实时展示 JVM 运行数据：线程、内存、GC、运行时信息。',
        usage: 'dashboard [option]',
        examples: [
          { comment: '查看实时面板', cmd: 'dashboard' },
          { comment: '只显示线程面板', cmd: 'dashboard -i 2000 -n 1' },
        ],
        url: 'https://arthas.aliyun.com/doc/dashboard.html'
      },
      'watch': {
        title: 'watch - 方法执行数据',
        desc: '观察方法执行的入参、返回值、异常等信息。',
        usage: 'watch class-pattern method-pattern [expressions]',
        examples: [
          { comment: '观察方法入参和返回值', cmd: 'watch com.example.MyClass myMethod "{params, returnObj}"' },
          { comment: '观察耗时超过100ms的调用', cmd: 'watch com.example.MyClass myMethod "#cost > 100"' },
        ],
        url: 'https://arthas.aliyun.com/doc/watch.html'
      },
      'trace': {
        title: 'trace - 方法调用链',
        desc: '跟踪方法内部调用路径和耗时。',
        usage: 'trace class-pattern method-pattern',
        examples: [
          { comment: '跟踪方法调用', cmd: 'trace com.example.MyClass myMethod' },
          { comment: '只显示耗时超过100ms的调用', cmd: 'trace com.example.MyClass myMethod "#cost > 100"' },
        ],
        url: 'https://arthas.aliyun.com/doc/trace.html'
      },
    };

    const doc = docs[command] || docs['jad'];

    const modal = document.createElement('div');
    modal.className = 'modal-overlay';
    modal.id = 'arthasDocModal';
    modal.innerHTML = `
      <div class="modal" style="width:640px">
        <div class="modal-header">
          <h3>Arthas 文档: ${esc(doc.title)}</h3>
          <button class="btn-close" onclick="closeModal('arthasDocModal')">✕</button>
        </div>
        <div class="modal-body">
          <div style="margin-bottom:16px">
            <p style="font-size:12px;color:var(--tx2);line-height:1.6">${esc(doc.desc)}</p>
          </div>
          <div style="margin-bottom:16px">
            <div style="font-size:13px;font-weight:600;margin-bottom:8px">用法</div>
            <div style="background:var(--bg2);padding:10px;border-radius:6px;font-family:monospace;font-size:12px;color:var(--a2)">
              ${esc(doc.usage)}
            </div>
          </div>
          <div style="margin-bottom:16px">
            <div style="font-size:13px;font-weight:600;margin-bottom:8px">示例</div>
            <div style="background:var(--bg2);padding:10px;border-radius:6px;font-family:monospace;font-size:11px">
              ${doc.examples.map(ex => `
                <div style="margin-bottom:8px">
                  <div style="color:var(--tx3);margin-bottom:4px"># ${esc(ex.comment)}</div>
                  <div style="color:var(--a2)">${esc(ex.cmd)}</div>
                </div>
              `).join('')}
            </div>
          </div>
          <a href="${doc.url}" target="_blank" style="color:var(--a);font-size:12px">查看完整文档 →</a>
        </div>
        <div class="modal-footer">
          <button class="btn btn-g btn-sm" onclick="closeModal('arthasDocModal')">关闭</button>
        </div>
      </div>
    `;
    document.body.appendChild(modal);
  };

  window.openEditBinaryModal = function(toolId) {
    const tool = _allTools.binary.find(t => t.id === toolId);
    if (!tool) { toast('工具不存在', 'warn'); return; }
    const firstSystem = (tool.supported_systems || [])[0] || '';

    const modal = document.createElement('div');
    modal.className = 'dist-modal-overlay';
    modal.id = `editBinaryModal-${toolId}`;
    modal.innerHTML = `
      <div class="dist-modal" style="width:560px">
        <div class="dist-modal-header">
          <h3>编辑工具: ${esc(tool.name || tool.file_name)}</h3>
          <button class="btn-close" onclick="closeModal('editBinaryModal-${toolId}')">✕</button>
        </div>
        <div class="dist-modal-body">
          <div style="display:flex;flex-direction:column;gap:14px">
            <div>
              <label style="font-size:12px;font-weight:600;color:var(--tx2);display:block;margin-bottom:6px">工具名称 *</label>
              <input id="editBinName-${toolId}" class="inp" value="${esc(tool.name || tool.file_name)}">
            </div>
            <div style="display:flex;gap:12px">
              <div style="flex:1">
                <label style="font-size:12px;font-weight:600;color:var(--tx2);display:block;margin-bottom:6px">工具类型</label>
                <select id="editBinType-${toolId}" class="inp">
                  <option value="arthas" ${tool.tool_type === 'arthas' ? 'selected' : ''}>Arthas</option>
                  <option value="async-profiler" ${tool.tool_type === 'async-profiler' ? 'selected' : ''}>async-profiler</option>
                  <option value="generic" ${tool.tool_type === 'generic' ? 'selected' : ''}>通用</option>
                </select>
              </div>
              <div style="flex:1">
                <label style="font-size:12px;font-weight:600;color:var(--tx2);display:block;margin-bottom:6px">版本</label>
                <input id="editBinVersion-${toolId}" class="inp" value="${esc(tool.version || '')}">
              </div>
            </div>
            <div>
              <label style="font-size:12px;font-weight:600;color:var(--tx2);display:block;margin-bottom:6px">安装路径 *</label>
              <input id="editBinPath-${toolId}" class="inp" value="${esc(tool.install_path || '')}">
              <div style="margin-top:10px">
                <label style="font-size:12px;font-weight:600;color:var(--tx2);display:block;margin-bottom:6px">Supported systems</label>
                <input id="editBinSystems-${toolId}" class="inp" value="${esc((tool.supported_systems || []).join(', '))}" placeholder="linux-x64, linux-arm64, darwin-arm64">
              </div>
              <div style="margin-top:10px">
                <label style="font-size:12px;font-weight:600;color:var(--tx2);display:block;margin-bottom:6px">替换文件系统版本</label>
                <input id="editBinArtifactSystem-${toolId}" class="inp" value="${esc(firstSystem)}" placeholder="当前替换文件对应系统，如 linux-arm64">
              </div>
              <div style="margin-top:10px">
                <label style="font-size:12px;font-weight:600;color:var(--tx2);display:block;margin-bottom:6px">Usage / runbook</label>
                <textarea id="editBinUsage-${toolId}" class="inp" rows="4" style="font-family:monospace;font-size:12px;resize:vertical">${esc(tool.usage_markdown || '')}</textarea>
              </div>
              <div style="margin-top:10px">
                <label style="font-size:12px;font-weight:600;color:var(--tx2);display:block;margin-bottom:6px">Launch command</label>
                <input id="editBinLaunch-${toolId}" class="inp" value="${esc(tool.launch_command || '')}" placeholder="/tmp/arthas/tool --help">
              </div>
              <div style="font-size:11px;color:var(--tx3);margin-top:4px">分发到 Pod 时的默认安装路径</div>
            </div>
            <div>
              <label style="font-size:12px;font-weight:600;color:var(--tx2);display:block;margin-bottom:6px">当前文件</label>
              <div style="background:var(--bg2);padding:10px;border-radius:6px;font-size:12px">
                <div style="color:var(--tx2);margin-bottom:4px">文件名: <span style="color:var(--tx)">${esc(tool.file_name || tool.name)}</span></div>
                <div style="color:var(--tx2);margin-bottom:4px">SHA256: <span style="color:var(--tx);font-family:monospace;font-size:11px">${esc(tool.sha256 ? tool.sha256.slice(0, 20) + '...' : '未校验')}</span></div>
              </div>
            </div>
            <div>
              <label style="font-size:12px;font-weight:600;color:var(--tx2);display:block;margin-bottom:6px">替换文件（可选）</label>
              <div style="display:flex;gap:8px;align-items:center">
                <button class="btn btn-g btn-sm" onclick="document.getElementById('editBinFile-${toolId}').click()">选择新文件</button>
                <span id="editBinFileName-${toolId}" style="font-size:12px;color:var(--tx3)">未选择文件</span>
                <input id="editBinFile-${toolId}" type="file" style="display:none" onchange="document.getElementById('editBinFileName-${toolId}').textContent=this.files?.[0]?.name||'未选择文件'">
              </div>
              <div style="font-size:11px;color:var(--tx3);margin-top:4px">选择新文件后将替换当前文件</div>
            </div>
          </div>
        </div>
        <div class="dist-modal-footer">
          <button class="btn btn-g btn-sm" onclick="closeModal('editBinaryModal-${toolId}')">取消</button>
          <button class="btn btn-p btn-sm" onclick="saveBinaryTool(${toolId})">保存</button>
        </div>
      </div>
    `;
    document.body.appendChild(modal);
  };

  window.saveBinaryTool = async function(toolId) {
    const name = document.getElementById(`editBinName-${toolId}`)?.value;
    const toolType = document.getElementById(`editBinType-${toolId}`)?.value;
    const version = document.getElementById(`editBinVersion-${toolId}`)?.value;
    const installPath = document.getElementById(`editBinPath-${toolId}`)?.value;
    const supportedSystems = (document.getElementById(`editBinSystems-${toolId}`)?.value || '')
      .split(',').map(s => s.trim()).filter(Boolean);
    const artifactSystem = document.getElementById(`editBinArtifactSystem-${toolId}`)?.value?.trim() || '';
    const usageMarkdown = document.getElementById(`editBinUsage-${toolId}`)?.value || '';
    const launchCommand = document.getElementById(`editBinLaunch-${toolId}`)?.value || '';
    const fileEl = document.getElementById(`editBinFile-${toolId}`);
    const file = fileEl?.files?.[0];

    if (!name) { toast('请输入工具名称', 'warn'); return; }
    if (!installPath) { toast('请输入安装路径', 'warn'); return; }

    try {
      if (file) {
        const form = new FormData();
        form.append('file', file);
        form.append('name', name);
        form.append('tool_type', toolType);
        form.append('version', version || '');
        form.append('install_path', installPath);
        form.append('supported_systems', supportedSystems.join(','));
        form.append('artifact_system', artifactSystem);
        form.append('usage_markdown', usageMarkdown);
        form.append('launch_command', launchCommand);
        await safeUploadToolPackage('/tasks/tool-packages/upload', form, 300000);
      } else {
        await safePut(`/tasks/tool-packages/${toolId}`, {
          name, tool_type: toolType, version, install_path: installPath,
          supported_systems: supportedSystems,
          usage_markdown: usageMarkdown,
          launch_command: launchCommand,
        });
      }
      toast('保存成功', 'ok');
      closeModal(`editBinaryModal-${toolId}`);
      loadBinaryTools();
    } catch (e) {
      toast(`保存失败：${e.message}`, 'err');
    }
  };

  // ═══════════════════════════════════════════════════════════════
  // 二进制工具
  // ═══════════════════════════════════════════════════════════════

  async function loadBinaryTools() {
    try {
      const data = await safeGet('/tasks/tool-packages');
      _allTools.binary = data.packages || [];
      renderBinaryToolCards(_allTools.binary);
      document.getElementById('countBinary').textContent = _allTools.binary.length;
      _loadDistributionStatus();
    } catch (e) {
      console.error('加载二进制工具失败:', e);
    }
  }

  let _distStatusByPackage = {};

  async function _loadDistributionStatus() {
    try {
      const data = await safeGet('/tasks/tool-packages/distributions?limit=200');
      const map = {};
      (data.distributions || []).forEach(d => {
        const pid = d.package_id;
        if (pid == null) return;
        const prev = map[pid];
        if (!prev || (prev.created_at || '') <= (d.created_at || '')) {
          map[pid] = d;
        }
      });
      _distStatusByPackage = map;
      _applyDistBadges();
    } catch (e) {
      console.warn('加载分发状态失败:', e);
    }
  }

  function _applyDistBadges() {
    Object.keys(_distStatusByPackage).forEach(pid => {
      const el = document.getElementById('distBadge-' + pid);
      if (!el) return;
      const d = _distStatusByPackage[pid];
      if (!d) {
        el.className = 'badge badge-low';
        el.textContent = '未分发';
        return;
      }
      if (d.status === 'success') {
        el.className = 'badge badge-success';
        el.textContent = '已分发';
      } else if (d.status === 'failed') {
        el.className = 'badge badge-error';
        el.textContent = '分发失败';
      } else {
        el.className = 'badge badge-low';
        el.textContent = '分发: ' + (d.status || '未知');
      }
    });
  }

  window.toolboxSyncReferenceCatalog = async function() {
    try {
      const result = await safePost('/tasks/tool-packages/catalog/sync', {}, 300000);
      const okCount = (result.results || []).filter(r => r.ok).length;
      const failCount = (result.results || []).filter(r => !r.ok).length;
      const downloadedCount = (result.results || []).filter(r => r.downloaded).length;
      const uploadCount = (result.results || []).filter(r => r.requires_upload).length;
      toast(`参考工具同步完成：下载 ${downloadedCount}，待上传 ${uploadCount}，成功 ${okCount}，失败 ${failCount}`, failCount ? 'warn' : 'ok');
      loadBinaryTools();
    } catch (e) {
      toast(`同步参考工具失败：${e.message}`, 'err');
    }
  };

  window.toolboxImportReferenceCatalog = function() {
    const sample = JSON.stringify([{
      name: 'arthas-boot',
      tool_type: 'arthas',
      version: '3.x',
      supported_systems: ['linux-x64', 'linux-arm64'],
      install_path: '/tmp/arthas/arthas-boot.jar',
      usage_markdown: '1. 分发到 Pod。\\n2. java -jar /tmp/arthas/arthas-boot.jar',
      launch_command: 'java -jar /tmp/arthas/arthas-boot.jar',
      artifacts: [{
        system: 'universal',
        file_name: 'arthas-boot.jar',
        install_path: '/tmp/arthas/arthas-boot.jar'
      }]
    }], null, 2);
    const body = `
      <div style="display:flex;flex-direction:column;gap:12px">
        <div style="font-size:12px;color:var(--tx2);line-height:1.6">
        粘贴后台整理好的工具说明 JSON 或 CSV。这里不从飞书 URL 自动导入制品；说明型条目会先登记为待上传，制品请通过“上传工具”补齐。字段支持中文别名：工具名称、工具类型、支持系统、使用方法、启动命令。
        </div>
        <textarea id="tbImportCatalogJson" class="inp" rows="12" style="font-family:monospace;font-size:12px;resize:vertical" spellcheck="false">${esc(sample)}</textarea>
        <label style="display:flex;align-items:center;gap:8px;font-size:12px;color:var(--tx2)">
          <input id="tbImportCatalogDownload" type="checkbox">
          条目包含可信下载源时才下载；说明型目录请保持未勾选
        </label>
      </div>
    `;
    const footer = `
      <button class="btn btn-g" onclick="this.closest('.capability-modal-overlay').remove()">取消</button>
      <button class="btn btn-p" id="tbImportCatalogBtn">导入目录</button>
    `;
    const modal = _openModal('导入参考说明目录', body, footer);
    modal.querySelector('#tbImportCatalogBtn').onclick = async () => {
      const text = modal.querySelector('#tbImportCatalogJson')?.value || '';
      const download = !!modal.querySelector('#tbImportCatalogDownload')?.checked;
      let payload;
      try {
        const trimmed = text.trim();
        if (!trimmed) {
          toast('请粘贴 JSON 或 CSV 内容', 'warn');
          return;
        }
        if (trimmed.startsWith('[') || trimmed.startsWith('{')) {
          const parsed = JSON.parse(trimmed);
          const tools = Array.isArray(parsed) ? parsed : (parsed.tools || parsed.entries || parsed.rows || []);
          if (!Array.isArray(tools) || !tools.length) {
            toast('请提供工具目录数组', 'warn');
            return;
          }
          payload = { tools, download };
        } else {
          payload = { csv: trimmed, download };
        }
      } catch (e) {
        toast(`导入内容解析失败：${e.message}`, 'err');
        return;
      }
      try {
        const result = await safePost('/tasks/tool-packages/catalog/import', payload, 300000);
        const okCount = (result.results || []).filter(r => r.ok).length;
        const failCount = (result.results || []).filter(r => !r.ok).length;
        toast(`导入完成：成功 ${okCount}，失败 ${failCount}`, failCount ? 'warn' : 'ok');
        modal.remove();
        loadBinaryTools();
      } catch (e) {
        toast(`导入失败：${e.message}`, 'err');
      }
    };
  };

  function renderBinaryToolCards(packages) {
    const container = document.getElementById('toolboxBinaryTools');
    if (!container) return;
    const totalCount = (_allTools.binary || []).length;
    updateSearchFeedback('binary', packages.length, totalCount);
    updateToolboxMetrics();
    if (packages.length === 0) {
      const hasQuery = !!(_toolboxSearch.binary || '').trim();
      container.innerHTML = `
        <div class="toolbox-empty-state">
          <div class="toolbox-empty-icon">&#8756;</div>
          <div class="toolbox-empty-title">${hasQuery ? '\u672a\u627e\u5230\u5339\u914d\u5de5\u5177' : '\u6682\u65e0\u4e8c\u8fdb\u5236\u5de5\u5177'}</div>
          <div class="toolbox-empty-desc">${hasQuery ? '\u6362\u4e2a\u5173\u952e\u8bcd\u8bd5\u8bd5\uff0c\u6216\u6e05\u7a7a\u641c\u7d22\u67e5\u770b\u5168\u90e8\u5de5\u5177\u3002' : '\u4e0a\u4f20\u5236\u54c1\u540e\u5373\u53ef\u6821\u9a8c\u3001\u5206\u53d1\u5230\u76ee\u6807 Pod\u3002'}</div>
          <div class="toolbox-empty-actions">
            ${hasQuery ? '<button class="btn btn-g btn-sm" onclick="toolboxClearSearch(\'binary\')">\u6e05\u7a7a\u641c\u7d22</button>' : '<button class="btn btn-p btn-sm" onclick="toolboxUploadBinary()">\u4e0a\u4f20\u5de5\u5177</button>'}
          </div>
        </div>`;
      return;
    }
    container.innerHTML = packages.map(p => {
      const pendingUpload = toolRequiresUpload(p);
      const missingArtifacts = toolHasMissingArtifacts(p);
      const sha = p.sha256 ? `${p.sha256.slice(0, 12)}...` : '\u672a\u6821\u9a8c';
      const statusClass = p.status === 'active' ? 'running' : 'stopped';
      const statusText = p.status === 'active' ? '\u53ef\u7528' : '\u505c\u7528';
      const readinessClass = pendingUpload ? 'needs-upload' : missingArtifacts ? 'partial' : p.status === 'active' ? 'ready' : 'inactive';
      const readinessText = pendingUpload ? '\u5f85\u4e0a\u4f20\u5236\u54c1' : missingArtifacts ? '\u90e8\u5206\u7cfb\u7edf\u5f85\u8865\u9f50' : p.status === 'active' ? '\u53ef\u5206\u53d1' : '\u505c\u7528';
      const displayName = p.file_name || p.name;
      return `
        <div class="toolbox-card toolbox-card-binary is-${readinessClass}" data-id="${p.id}" data-tool-status="${readinessClass}">
          <div class="toolbox-card-header">
            <div class="toolbox-card-icon">
              <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M21 16V8a2 2 0 0 0-1-1.73l-7-4a2 2 0 0 0-2 0l-7 4A2 2 0 0 0 3 8v8a2 2 0 0 0 1 1.73l7 4a2 2 0 0 0 2 0l7-4A2 2 0 0 0 21 16z"/><polyline points="3.27 6.96 12 12.01 20.73 6.96"/><line x1="12" y1="22.08" x2="12" y2="12"/></svg>
            </div>
            <span class="toolbox-card-name" title="${esc(displayName)}">${esc(displayName)}</span>
            ${p.is_builtin ? '<span class="badge badge-low">\u5185\u7f6e</span>' : ''}
            <span class="badge ${statusClass}">${statusText}</span>
            <span class="toolbox-readiness-pill is-${readinessClass}">${readinessText}</span>
            <span id="distBadge-${p.id}" class="badge badge-low">分发: 加载中</span>
          </div>
          <div class="toolbox-card-meta">
            <span><b>\u7c7b\u578b</b>${esc(p.tool_type || '-')}</span>
            <span><b>\u7248\u672c</b>${esc(p.version || '-')}</span>
            <span><b>SHA</b>${esc(sha)}</span>
          </div>
          <div class="toolbox-card-systems">${renderSupportedSystems(p)}</div>
          ${renderArtifactSummary(p)}
          <div class="toolbox-card-path">${esc(p.install_path || '-')}</div>
          ${renderUploadPendingNotice(p)}
          ${renderUsageBlock(p)}
          <div class="toolbox-card-actions">
            <button class="btn btn-g btn-sm" onclick="openEditBinaryModal(${p.id})">\u7f16\u8f91</button>
            <button class="btn btn-g btn-sm" onclick="toolboxVerify(${p.id})">
              <svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M22 11.08V12a10 10 0 1 1-5.93-9.14"/><polyline points="22 4 12 14.01 9 11.01"/></svg>
              \u6821\u9a8c
            </button>
            ${pendingUpload ? `
            <button class="btn btn-p btn-sm" onclick="openEditBinaryModal(${p.id})">
              <svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4"/><polyline points="17 8 12 3 7 8"/><line x1="12" y1="3" x2="12" y2="15"/></svg>
              \u4e0a\u4f20\u5236\u54c1
            </button>` : `
            <button class="btn btn-p btn-sm" onclick="openDistributeModal(${p.id}, 'binary', '${esc(p.install_path || '')}')">
              <svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><line x1="22" y1="2" x2="11" y2="13"/><polygon points="22 2 15 22 11 13 2 9 22 2"/></svg>
              \u5206\u53d1&rarr;
            </button>
            `}
            ${!p.is_builtin ? `<button class="btn btn-s btn-sm" onclick="toolboxDeleteBinary(${p.id})">
              <svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><polyline points="3 6 5 6 21 6"/><path d="M19 6v14a2 2 0 0 1-2 2H7a2 2 0 0 1-2-2V6m3 0V4a2 2 0 0 1 2-2h4a2 2 0 0 1 2 2v2"/></svg>
              \u5220\u9664
            </button>` : ''}
          </div>
        </div>
      `;
    }).join('');
  }

  async function loadScriptTemplates() {
    const requestId = ++_scriptCatalogRequest;
    const container = document.getElementById('toolboxScriptTemplates');
    if (container) container.setAttribute('aria-busy', 'true');
    try {
      const data = await safeGet('/tasks/script-templates', {
        view: 'canonical',
        page: _scriptCatalogPage,
        page_size: _scriptCatalogPageSize,
        q: _toolboxSearch.script,
      });
      if (requestId !== _scriptCatalogRequest) return;
      if (!data || data.ok === false || !Array.isArray(data.templates)) {
        throw new Error('脚本目录响应格式无效');
      }
      _scriptCatalogMeta = data;
      _scriptCatalogPage = Number(data.page) || _scriptCatalogPage;
      _allTools.script = data.templates;
      renderScriptTemplateCards(_allTools.script);
    } catch (e) {
      if (requestId !== _scriptCatalogRequest) return;
      console.error('加载脚本模板失败:', e);
      _scriptCatalogMeta = null;
      setText('tbMetricScript', '—');
      setText('countScript', '—');
      setText('toolboxScriptCatalogHint', '脚本目录加载失败，请重试；不会用当前页条数代替总数。');
      setText('toolboxScriptPageHint', '分页不可用');
      if (container) {
        container.removeAttribute('aria-busy');
        container.innerHTML = '<div class="toolbox-empty-state"><div class="toolbox-empty-title">脚本目录加载失败</div><div class="toolbox-empty-desc"></div><div class="toolbox-empty-actions"><button class="btn btn-g btn-sm" onclick="refreshToolboxLegacy()">重试</button></div></div>';
        const description = container.querySelector('.toolbox-empty-desc');
        if (description) description.textContent = e.message || '请检查服务后重试';
      }
    } finally {
      if (requestId === _scriptCatalogRequest && container) container.removeAttribute('aria-busy');
    }
  }

  window.openEditTemplateModal = function(templateId) {
    const template = _allTools.script.find(item => item.id === templateId);
    if (!template) { toast('脚本模板不存在', 'warn'); return; }

    const modal = document.createElement('div');
    modal.className = 'dist-modal-overlay';
    modal.id = `editTemplateModal-${templateId}`;
    modal.innerHTML = `
      <div class="dist-modal" style="width:640px">
        <div class="dist-modal-header">
          <h3>编辑脚本模板: ${esc(template.name)}</h3>
          <button class="btn-close" onclick="closeModal('editTemplateModal-${templateId}')">✕</button>
        </div>
        <div class="dist-modal-body">
          <!-- LLM Assist Box -->
          <div style="background:var(--soft-bg);border:1px solid color-mix(in srgb, var(--a) 30%, transparent);border-radius:8px;padding:12px;margin-bottom:16px">
            <div style="display:flex;align-items:center;gap:8px;margin-bottom:10px">
              <div style="width:24px;height:24px;background:var(--a);border-radius:6px;display:flex;align-items:center;justify-content:center;font-size:12px">🤖</div>
              <span style="font-size:12px;font-weight:600;color:var(--a)">AI 辅助优化脚本</span>
            </div>
            <div style="font-size:11px;color:var(--tx2);margin-bottom:10px">描述你想要的改进，AI 会帮你优化脚本</div>
            <div style="display:flex;gap:8px">
              <input id="llmOptimizeInput-${templateId}" class="inp" placeholder="例如：添加错误处理，支持多线程分析" style="flex:1">
              <button class="btn btn-p btn-sm" onclick="optimizeScriptWithLLM(${templateId})">优化</button>
            </div>
          </div>

          <div style="display:flex;flex-direction:column;gap:14px">
            <div>
              <label style="font-size:12px;font-weight:600;color:var(--tx2);display:block;margin-bottom:6px">脚本名称 *</label>
              <input id="editScrName-${templateId}" class="inp" value="${esc(template.name)}">
            </div>
            <div style="display:flex;gap:12px">
              <div style="flex:1">
                <label style="font-size:12px;font-weight:600;color:var(--tx2);display:block;margin-bottom:6px">运行时</label>
                <select id="editScrRuntime-${templateId}" class="inp">
                  <option value="python" ${template.runtime === 'python' ? 'selected' : ''}>Python</option>
                  <option value="shell" ${template.runtime === 'shell' ? 'selected' : ''}>Shell</option>
                </select>
              </div>
              <div style="flex:1">
                <label style="font-size:12px;font-weight:600;color:var(--tx2);display:block;margin-bottom:6px">说明</label>
                <input id="editScrDesc-${templateId}" class="inp" value="${esc(template.description || '')}">
              </div>
            </div>
            <div>
              <label style="font-size:12px;font-weight:600;color:var(--tx2);display:block;margin-bottom:6px">脚本内容 *</label>
              <textarea id="editScrBody-${templateId}" class="inp" style="min-height:180px;font-family:monospace;font-size:12px;resize:vertical">${esc(template.script_body || '')}</textarea>
            </div>
          </div>
        </div>
        <div class="dist-modal-footer">
          <button class="btn btn-g btn-sm" onclick="closeModal('editTemplateModal-${templateId}')">取消</button>
          <button class="btn btn-p btn-sm" onclick="saveScriptTemplate(${templateId})">保存</button>
        </div>
      </div>
    `;
    document.body.appendChild(modal);
  };

  window.saveScriptTemplate = async function(templateId) {
    const name = document.getElementById(`editScrName-${templateId}`)?.value;
    const runtime = document.getElementById(`editScrRuntime-${templateId}`)?.value;
    const description = document.getElementById(`editScrDesc-${templateId}`)?.value;
    const scriptBody = document.getElementById(`editScrBody-${templateId}`)?.value;

    if (!name) { toast('请输入脚本名称', 'warn'); return; }
    if (!scriptBody) { toast('请输入脚本内容', 'warn'); return; }

    try {
      await safePut(`/tasks/script-templates/${templateId}`, {
        name, runtime, description, script_body: scriptBody
      });
      toast('保存成功', 'ok');
      closeModal(`editTemplateModal-${templateId}`);
      loadScriptTemplates();
    } catch (e) {
      toast(`保存失败：${e.message}`, 'err');
    }
  };

  window.optimizeScriptWithLLM = async function(toolId) {
    const input = document.getElementById(`llmOptimizeInput-${toolId}`)?.value;
    const scriptBody = document.getElementById(`editScrBody-${toolId}`)?.value;

    if (!input) { toast('请输入优化需求', 'warn'); return; }

    toast('AI 正在优化脚本...', 'info');

    try {
      const result = await safePost('/ai/chat', {
        messages: [
          { role: 'system', content: '你是一个 Python/Shell 脚本优化助手。根据用户需求优化脚本，只返回优化后的代码，不要解释。' },
          { role: 'user', content: `当前脚本:\n\`\`\`\n${scriptBody}\n\`\`\`\n\n优化需求: ${input}` }
        ]
      });

      if (result.choices && result.choices[0]) {
        const newScript = result.choices[0].message.content.replace(/```[\s\S]*?```/g, '').trim();
        document.getElementById(`editScrBody-${toolId}`).value = newScript;
        toast('脚本已优化', 'ok');
      }
    } catch (e) {
      toast(`优化失败：${e.message}`, 'err');
    }
  };

  function renderScriptTemplateCards(templates) {
    const container = document.getElementById('toolboxScriptTemplates');
    if (!container) return;
    const totalCount = _scriptCatalogMeta ? _scriptCatalogMeta.total : '—';
    updateSearchFeedback('script', templates.length, totalCount);
    updateToolboxMetrics();
    updateScriptCatalogMeta();
    if (templates.length === 0) {
      const hasQuery = !!(_toolboxSearch.script || '').trim();
      container.innerHTML = `
        <div class="toolbox-empty-state">
          <div class="toolbox-empty-icon">&#955;</div>
          <div class="toolbox-empty-title">${hasQuery ? '\u672a\u627e\u5230\u5339\u914d\u811a\u672c\u6a21\u677f' : '\u6682\u65e0\u811a\u672c\u6a21\u677f'}</div>
          <div class="toolbox-empty-desc">${hasQuery ? '\u6e05\u7a7a\u641c\u7d22\u6216\u8f93\u5165\u6a21\u677f\u540d\u3001\u8fd0\u884c\u65f6\u7ee7\u7eed\u7b5b\u9009\u3002' : '\u521b\u5efa\u6a21\u677f\u540e\u53ef\u5728\u4efb\u52a1\u4e2d\u9009\u62e9\u548c\u6267\u884c\u3002'}</div>
          <div class="toolbox-empty-actions">
            ${hasQuery ? '<button class="btn btn-g btn-sm" onclick="toolboxClearSearch(\'script\')">\u6e05\u7a7a\u641c\u7d22</button>' : '<button class="btn btn-p btn-sm" onclick="toolboxCreateTemplate()">+ \u65b0\u5efa</button>'}
          </div>
        </div>`;
      return;
    }
    const runtimeIcons = {
      python: '<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M12 2C6.48 2 2 6.48 2 12s4.48 10 10 10 10-4.48 10-10S17.52 2 12 2z"/><path d="M8 14s1.5 2 4 2 4-2 4-2"/><line x1="9" y1="9" x2="9.01" y2="9"/><line x1="15" y1="9" x2="15.01" y2="9"/></svg>',
      shell: '<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><polyline points="4 17 10 11 4 5"/><line x1="12" y1="19" x2="20" y2="19"/></svg>',
      node: '<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><polygon points="12 2 2 7 12 12 22 7 12 2"/><polyline points="2 17 12 22 22 17"/><polyline points="2 12 12 17 22 12"/></svg>',
    };
    container.innerHTML = templates.map(t => {
      const icon = runtimeIcons[t.runtime] || '<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8z"/><polyline points="14 2 14 8 20 8"/></svg>';
      return `
        <div class="toolbox-card toolbox-card-template" data-id="${t.id}" data-tool-status="template">
          <div class="toolbox-card-header">
            <div class="toolbox-card-icon">${icon}</div>
            <span class="toolbox-card-name" title="${esc(t.name)}">${esc(t.name)}</span>
            <span class="toolbox-readiness-pill is-ready">${esc(t.review_status || 'approved')}</span>
          </div>
          <div class="toolbox-card-meta">
            <span><b>\u8fd0\u884c\u65f6</b>${esc(t.runtime || '-')}</span>
            ${t.capability_id ? '<span><b>\u80fd\u529b</b>\u5df2\u5173\u8054\u8bca\u65ad\u80fd\u529b</span>' : '<span><b>\u80fd\u529b</b>\u72ec\u7acb\u811a\u672c</span>'}
          </div>
          <div class="toolbox-card-actions">
            <button class="btn btn-g btn-sm" onclick="openEditTemplateModal(${t.id})">
              <svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M11 4H4a2 2 0 0 0-2 2v14a2 2 0 0 0 2 2h14a2 2 0 0 0 2-2v-7"/><path d="M18.5 2.5a2.121 2.121 0 0 1 3 3L12 15l-4 1 1-4 9.5-9.5z"/></svg>
              \u7f16\u8f91
            </button>
            <button class="btn btn-s btn-sm" onclick="toolboxDeleteTemplate(${t.id})">
              <svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><polyline points="3 6 5 6 21 6"/><path d="M19 6v14a2 2 0 0 1-2 2H7a2 2 0 0 1-2-2V6m3 0V4a2 2 0 0 1 2-2h4a2 2 0 0 1 2 2v2"/></svg>
              \u5220\u9664
            </button>
          </div>
        </div>
      `;
    }).join('');
  }

  // ═══════════════════════════════════════════════════════════════
  // 新建/上传弹窗
  // ═══════════════════════════════════════════════════════════════

  function _openModal(title, bodyHtml, footerHtml) {
    const modal = document.createElement('div');
    modal.className = 'capability-modal-overlay';
    modal.innerHTML = `
      <div class="capability-modal" style="max-width:560px">
        <div class="modal-header">
          <h3>${title}</h3>
          <button class="btn-close" onclick="this.closest('.capability-modal-overlay').remove()">✕</button>
        </div>
        <div class="modal-body" style="padding:20px">${bodyHtml}</div>
        ${footerHtml ? `<div class="modal-footer" style="padding:16px 20px;border-top:1px solid var(--ln);display:flex;justify-content:flex-end;gap:8px">${footerHtml}</div>` : ''}
      </div>
    `;
    document.body.appendChild(modal);
    modal.addEventListener('click', (e) => { if (e.target === modal) modal.remove(); });
    return modal;
  }

  window.toolboxUploadBinary = function() {
    const body = `
      <div style="display:flex;flex-direction:column;gap:12px">
        <div><label class="fl">工具名称</label><input id="tbUpName" class="inp" placeholder="例如：arthas-boot-3.7.2"></div>
        <div><label class="fl">工具类型</label><select id="tbUpType" class="inp"><option value="arthas">Arthas</option><option value="async-profiler">async-profiler</option><option value="generic">通用</option></select></div>
        <div><label class="fl">版本</label><input id="tbUpVer" class="inp" placeholder="可选"></div>
        <div><label class="fl">安装路径</label><input id="tbUpPath" class="inp" value="/tmp/arthas/arthas-boot.jar"></div>
        <div><label class="fl">Supported systems</label><input id="tbUpSystems" class="inp" placeholder="linux-x64, linux-arm64"></div>
        <div><label class="fl">Artifact system</label><input id="tbUpArtifactSystem" class="inp" placeholder="当前文件对应系统，如 linux-x64"></div>
        <div><label class="fl">Usage / runbook</label><textarea id="tbUpUsage" class="inp" rows="4" style="font-family:monospace;font-size:12px;resize:vertical"></textarea></div>
        <div><label class="fl">Launch command</label><input id="tbUpLaunch" class="inp" placeholder="/tmp/arthas/tool --help"></div>
        <div><label class="fl">说明</label><input id="tbUpDesc" class="inp" placeholder="可选"></div>
        <div>
          <label class="fl">二进制文件</label>
          <div class="toolchain-file-picker">
            <input id="tbUpFile" class="inp toolchain-file-input" type="file" onchange="document.getElementById('tbUpFileName').textContent=this.files?.[0]?.name||'未选择文件'">
            <button class="btn btn-g" type="button" onclick="document.getElementById('tbUpFile')?.click()">选择文件</button>
            <span id="tbUpFileName">未选择文件</span>
          </div>
        </div>
      </div>
    `;
    const footer = `
      <button class="btn btn-g" onclick="this.closest('.capability-modal-overlay').remove()">取消</button>
      <button class="btn btn-p" id="tbUpSubmitBtn">上传并登记</button>
    `;
    const modal = _openModal('上传二进制工具', body, footer);
    modal.querySelector('#tbUpSubmitBtn').onclick = async () => {
      const fileEl = modal.querySelector('#tbUpFile');
      const file = fileEl?.files?.[0];
      if (!file) { toast('请选择文件', 'warn'); return; }
      const form = new FormData();
      form.append('file', file);
      form.append('name', modal.querySelector('#tbUpName')?.value?.trim() || file.name);
      form.append('tool_type', modal.querySelector('#tbUpType')?.value || 'arthas');
      form.append('version', modal.querySelector('#tbUpVer')?.value?.trim() || '');
      form.append('install_path', modal.querySelector('#tbUpPath')?.value?.trim() || '/tmp/arthas/arthas-boot.jar');
      form.append('description', modal.querySelector('#tbUpDesc')?.value?.trim() || '');
      form.append('supported_systems', modal.querySelector('#tbUpSystems')?.value?.trim() || '');
      form.append('artifact_system', modal.querySelector('#tbUpArtifactSystem')?.value?.trim() || '');
      form.append('usage_markdown', modal.querySelector('#tbUpUsage')?.value?.trim() || '');
      form.append('launch_command', modal.querySelector('#tbUpLaunch')?.value?.trim() || '');
      try {
        await safeUploadToolPackage('/tasks/tool-packages/upload', form, 300000);
        toast('工具已上传', 'ok');
        modal.remove();
        loadBinaryTools();
      } catch (e) { toast(`上传失败：${e.message}`, 'err'); }
    };
  };

  window.toolboxCreateTemplate = function() {
    const body = `
      <div style="display:flex;flex-direction:column;gap:12px">
        <div><label class="fl">脚本名称</label><input id="tbScrName" class="inp" placeholder="例如：GC日志分析"></div>
        <div><label class="fl">运行时</label><select id="tbScrRuntime" class="inp"><option value="python">Python</option><option value="shell">Shell</option><option value="node">Node.js</option></select></div>
        <div><label class="fl">说明</label><input id="tbScrDesc" class="inp" placeholder="可选"></div>
        <div><label class="fl">脚本内容</label><textarea id="tbScrBody" class="inp" rows="8" placeholder="#!/usr/bin/env python\nimport sys\n..." style="font-family:monospace;font-size:12px;resize:vertical"></textarea></div>
      </div>
    `;
    const footer = `
      <button class="btn btn-g" onclick="this.closest('.capability-modal-overlay').remove()">取消</button>
      <button class="btn btn-p" id="tbScrSubmitBtn">创建</button>
    `;
    const modal = _openModal('新建脚本模板', body, footer);
    modal.querySelector('#tbScrSubmitBtn').onclick = async () => {
      const name = modal.querySelector('#tbScrName')?.value?.trim();
      const script_body = modal.querySelector('#tbScrBody')?.value?.trim();
      if (!name) { toast('请填写脚本名称', 'warn'); return; }
      if (!script_body) { toast('请填写脚本内容', 'warn'); return; }
      try {
        await safePost('/tasks/script-templates', {
          name,
          runtime: modal.querySelector('#tbScrRuntime')?.value || 'python',
          description: modal.querySelector('#tbScrDesc')?.value?.trim() || '',
          script_body,
        });
        toast('脚本模板已创建', 'ok');
        modal.remove();
        loadScriptTemplates();
      } catch (e) { toast(`创建失败：${e.message}`, 'err'); }
    };
  };

  // ═══════════════════════════════════════════════════════════════
  // 单个分发
  // ═══════════════════════════════════════════════════════════════

  let _distClusterCache = null;

  async function _loadDistClusters() {
    if (_distClusterCache) return _distClusterCache;
    try {
      const data = await safeGet('/clusters');
      _distClusterCache = data.clusters || [];
    } catch (e) { _distClusterCache = []; }
    return _distClusterCache;
  }

  window.openDistributeModal = async function(toolId, toolType, defaultPath, prefillTarget) {
    // Remove existing modal if any
    const existing = document.getElementById(`distModal-${toolId}`);
    if (existing) existing.remove();

    // Get tool info from card
    const tool = _findTool(toolId, toolType) || {};
    if (toolRequiresUpload(tool)) {
      toast('该工具还没有可分发制品，请先上传对应系统文件', 'warn');
      openEditBinaryModal(toolId);
      return;
    }
    const artifacts = _distributionArtifacts(tool);
    const primaryArtifact = artifacts[0] || {};
    const card = document.querySelector(`.toolbox-card[data-id="${toolId}"]`);
    const toolName = tool.name || card?.querySelector('.toolbox-card-name')?.textContent || `Tool #${toolId}`;
    const initialInstallPath = primaryArtifact.install_path || defaultPath || tool.install_path || '/tmp/arthas/arthas-boot.jar';
    const artifactSelector = artifacts.length ? `
            <div class="dist-form-row" style="display:flex;align-items:flex-start;gap:10px">
              <label style="font-size:12px;color:var(--tx2);min-width:70px;font-weight:600;padding-top:8px">系统版本</label>
              <div style="flex:1;display:flex;flex-direction:column;gap:5px">
                <select id="dist-artifact-${toolId}" class="inp" onchange="distOnArtifactChange(${toolId})">
                  ${artifacts.map((a, index) => `
                    <option value="${esc(a.system || '')}" data-install-path="${esc(a.install_path || '')}" data-file-name="${esc(a.file_name || '')}" ${a.file_path ? '' : 'disabled'} ${index === 0 ? 'selected' : ''}>
                      ${esc(_artifactLabel(a))}
                    </option>
                  `).join('')}
                </select>
                <div style="font-size:11px;color:var(--tx3)">按目标 Pod 架构选择对应工具包，避免 x64/arm64 混发。</div>
              </div>
            </div>` : '';

    // Load clusters
    const clusters = await _loadDistClusters();
    const clusterOptions = clusters.map(c =>
      `<option value="${esc(c.name)}">${esc(c.name)}</option>`
    ).join('');

    // Create modal
    const modal = document.createElement('div');
    modal.className = 'dist-modal-overlay';
    modal.id = `distModal-${toolId}`;
    modal.innerHTML = `
      <div class="dist-modal">
        <div class="dist-modal-header">
          <h3>分发工具: ${esc(toolName)}</h3>
          <button class="btn-close" onclick="closeModal('distModal-${toolId}')">✕</button>
        </div>
        <div class="dist-modal-body">
          <div class="dist-recent-section">
            <div class="dist-section-title">⭐ 最近使用</div>
            <div class="dist-recent-list" id="distRecentList-${toolId}"></div>
          </div>
          <div class="dist-divider">或手动选择目标</div>
          <div class="dist-form" style="display:flex;flex-direction:column;gap:12px">
            ${artifactSelector}
            <div class="dist-form-row" style="display:flex;align-items:center;gap:10px">
              <label style="font-size:12px;color:var(--tx2);min-width:70px;font-weight:600">集群</label>
              <select id="dist-cluster-${toolId}" class="inp" onchange="distOnClusterChange(${toolId})">
                <option value="">选择集群</option>
                ${clusterOptions}
              </select>
            </div>
            <div class="dist-form-row" style="display:flex;align-items:center;gap:10px">
              <label style="font-size:12px;color:var(--tx2);min-width:70px;font-weight:600">Namespace</label>
              <select id="dist-ns-${toolId}" class="inp" onchange="distOnNsChange(${toolId})">
                <option value="">选择集群后加载</option>
              </select>
            </div>
            <div class="dist-form-row" style="display:flex;align-items:center;gap:10px">
              <label style="font-size:12px;color:var(--tx2);min-width:70px;font-weight:600">Pod</label>
              <div style="flex:1;display:flex;align-items:center;gap:8px">
                <select id="dist-pod-${toolId}" class="inp" style="flex:1" onchange="distOnPodChange(${toolId})">
                  <option value="">选择 Namespace 后加载</option>
                </select>
                <span id="dist-cap-${toolId}"></span>
              </div>
            </div>
            <div class="dist-form-row" style="display:flex;align-items:center;gap:10px">
              <label style="font-size:12px;color:var(--tx2);min-width:70px;font-weight:600">容器</label>
              <select id="dist-ctr-${toolId}" class="inp" onchange="distOnPodChange(${toolId})">
                <option value="">默认容器</option>
              </select>
            </div>
            <div class="dist-form-row" style="display:flex;align-items:center;gap:10px">
              <label style="font-size:12px;color:var(--tx2);min-width:70px;font-weight:600">安装路径</label>
              <input id="dist-path-${toolId}" class="inp" value="${esc(initialInstallPath)}">
            </div>
          </div>
        </div>
        <div class="dist-modal-footer">
          <button class="btn btn-s btn-sm" onclick="cleanupModalPodTool(${toolId})">清理 Pod 路径</button>
          <button class="btn btn-g btn-sm" onclick="closeModal('distModal-${toolId}')">取消</button>
          <button class="btn btn-p btn-sm" onclick="confirmModalDistribute(${toolId}, '${toolType}')">
            确认分发
          </button>
        </div>
      </div>
    `;

    document.body.appendChild(modal);

    // Render recent targets
    _renderRecentTargets(`distRecentList-${toolId}`);

    // Add click handlers for recent targets
    modal.querySelectorAll('.dist-recent-item').forEach(item => {
      item.onclick = () => {
        const idx = parseInt(item.dataset.index);
        const targets = _loadRecentTargets();
        if (targets[idx]) {
          _fillDistributeForm(toolId, targets[idx]);
        }
      };
    });

    if (prefillTarget) {
      const target = {
        cluster: prefillTarget.cluster || prefillTarget.cluster_name || '',
        namespace: prefillTarget.namespace || 'default',
        pod: prefillTarget.pod || prefillTarget.pod_name || '',
        container: prefillTarget.container || '',
        artifact_system: prefillTarget.artifact_system || '',
      };
      setTimeout(() => _fillDistributeForm(toolId, target), 0);
    }
  };

  window.distOnArtifactChange = function(toolId) {
    const artifactSelect = document.getElementById(`dist-artifact-${toolId}`);
    const pathInput = document.getElementById(`dist-path-${toolId}`);
    const installPath = artifactSelect?.selectedOptions?.[0]?.dataset?.installPath || '';
    if (pathInput && installPath) pathInput.value = installPath;
  };

  window.distOnClusterChange = async function(toolId) {
    const clusterName = document.getElementById(`dist-cluster-${toolId}`)?.value;
    const nsSelect = document.getElementById(`dist-ns-${toolId}`);
    if (!clusterName || !nsSelect) return;
    nsSelect.innerHTML = '<option value="">加载中...</option>';
    try {
      const nsData = await safeGet(`/clusters/${encodeURIComponent(clusterName)}/namespaces`);
      const namespaces = nsData.namespaces || ['default'];
      nsSelect.innerHTML = namespaces.map(ns =>
        `<option value="${esc(ns)}">${esc(ns)}</option>`
      ).join('');
      distOnNsChange(toolId);
    } catch (e) {
      nsSelect.innerHTML = '<option value="default">default</option>';
    }
  };

  window.distOnNsChange = async function(toolId) {
    const clusterName = document.getElementById(`dist-cluster-${toolId}`)?.value;
    const ns = document.getElementById(`dist-ns-${toolId}`)?.value;
    const podSelect = document.getElementById(`dist-pod-${toolId}`);
    const ctrSelect = document.getElementById(`dist-ctr-${toolId}`);
    if (!clusterName || !ns || !podSelect) return;
    podSelect.innerHTML = '<option value="">加载中...</option>';
    try {
      const podsData = await safeGet(`/clusters/${encodeURIComponent(clusterName)}/pods?namespace=${encodeURIComponent(ns)}`);
      const pods = podsData.pods || [];
      podSelect.innerHTML = '<option value="">选择 Pod</option>' +
        pods.map(p => {
          const ctrs = (p.containers || []).join(',');
          return `<option value="${esc(p.name)}" data-c="${esc(ctrs)}" data-phase="${esc(p.phase || '')}">${esc(p.name)} [${esc(p.phase || '')}]</option>`;
        }).join('');
      podSelect.onchange = function() {
        const opt = podSelect.options[podSelect.selectedIndex];
        const ctrs = (opt?.dataset.c || '').split(',').filter(Boolean);
        if (ctrSelect) {
          ctrSelect.innerHTML = '<option value="">默认容器</option>' + ctrs.map(c => `<option value="${esc(c)}">${esc(c)}</option>`).join('');
          if (ctrs.length === 1) ctrSelect.value = ctrs[0];
        }
      };
      podSelect.onchange();
    } catch (e) {
      podSelect.innerHTML = '<option value="">加载失败</option>';
    }
  };

  function _distributeTarget(toolId) {
    return {
      cluster: document.getElementById(`dist-cluster-${toolId}`)?.value || '',
      namespace: document.getElementById(`dist-ns-${toolId}`)?.value || '',
      pod: document.getElementById(`dist-pod-${toolId}`)?.value || '',
      container: document.getElementById(`dist-ctr-${toolId}`)?.value || '',
    };
  }

  function _probeLibc(env) {
    const libc = String(env && env.libc || '').trim().toLowerCase();
    return libc === 'musl' || libc === 'glibc' ? libc : '未知';
  }

  function _probeDetectedSystem(env) {
    const libc = _probeLibc(env);
    if (libc === '未知') return '';
    const system = String(env && env.detected_system || '').trim().toLowerCase();
    if (!system) return '';
    if ((libc === 'musl' && !system.includes('musl')) || (libc === 'glibc' && system.includes('musl'))) return '';
    return system;
  }

  window.distOnPodChange = async function(toolId) {
    const target = _distributeTarget(toolId);
    const targetKey = JSON.stringify(target);
    const requestId = ++_distProbeRequest;
    const modal = document.getElementById(`distModal-${toolId}`);
    const capEl = document.getElementById(`dist-cap-${toolId}`);

    if (!capEl) return;
    capEl.innerHTML = '';

    if (!target.cluster || !target.namespace || !target.pod) return;
    const isCurrent = function () {
      return requestId === _distProbeRequest &&
        document.getElementById(`distModal-${toolId}`) === modal &&
        JSON.stringify(_distributeTarget(toolId)) === targetKey;
    };

    try {
      const [capRes, probeRes] = await Promise.allSettled([
        safePost('/tasks/detect-capability', {
          cluster: target.cluster, namespace: target.namespace, pod: target.pod, container: target.container,
        }),
        safePost('/toolbox/probe-pod', {
          cluster_name: target.cluster, namespace: target.namespace,
          pod_name: target.pod, container_name: target.container,
        })
      ]);
      if (!isCurrent()) return;
      const badges = [];
      if (capRes.status === 'fulfilled') {
        const result = capRes.value;
        if (result.capability_level === 'pod+arthas') {
          badges.push('<span class="dist-cap-badge cap-ok">✅ Java + Arthas</span>');
        } else if (result.capability_level === 'pod-only') {
          badges.push(`<span class="dist-cap-badge cap-warn">⚠️ ${esc(result.java_version || 'Java')} (需 Arthas)</span>`);
        } else {
          badges.push('<span class="dist-cap-badge cap-error">❌ 不兼容</span>');
        }
      }
      if (probeRes.status === 'fulfilled' && probeRes.value && probeRes.value.env) {
        const env = probeRes.value.env;
        const detectedSystem = _probeDetectedSystem(env);
        const sys = detectedSystem || env.arch || '';
        const libc = _probeLibc(env);
        const hasTmp = typeof env.tmp_avail_kb === 'number' && Number.isFinite(env.tmp_avail_kb) && env.tmp_avail_kb >= 0;
        const tmpMb = hasTmp ? `${Math.round(env.tmp_avail_kb / 1024)}MB` : '';
        if (sys || hasTmp || libc === '未知') {
          badges.push(`<span class="dist-cap-badge">${esc([sys, libc, tmpMb ? `/tmp ${tmpMb}` : ''].filter(Boolean).join(' · '))}</span>`);
        }
        const artifactEl = document.getElementById(`dist-artifact-${toolId}`);
        if (artifactEl && detectedSystem) {
          const opt = Array.from(artifactEl.options).find(o => !o.disabled && o.value.toLowerCase() === detectedSystem);
          if (opt) {
            artifactEl.value = opt.value;
            if (typeof distOnArtifactChange === 'function') distOnArtifactChange(toolId);
          }
        }
      }
      capEl.innerHTML = badges.join(' ');
    } catch (e) {
      // Ignore capability detection errors
    }
  };

  window.cleanupModalPodTool = async function(toolId) {
    const cluster = document.getElementById(`dist-cluster-${toolId}`)?.value;
    const ns = document.getElementById(`dist-ns-${toolId}`)?.value || 'default';
    const pod = document.getElementById(`dist-pod-${toolId}`)?.value;
    const ctr = document.getElementById(`dist-ctr-${toolId}`)?.value || '';
    const installPath = document.getElementById(`dist-path-${toolId}`)?.value?.trim();
    if (!cluster || !pod || !installPath) {
      toast('请先选择集群、Pod 并填写安装路径', 'warn');
      return;
    }
    try {
      const res = await safePost('/toolbox/cleanup-pod', {
        cluster_name: cluster, namespace: ns, pod_name: pod, container_name: ctr, install_path: installPath
      });
      toast(res.ok ? `已清理 ${installPath}` : (res.error || '清理失败'), res.ok ? 'success' : 'error');
    } catch (e) {
      toast('清理失败: ' + (e.message || e), 'error');
    }
  };

  function _fillDistributeForm(toolId, target) {
    const clusterEl = document.getElementById(`dist-cluster-${toolId}`);
    const nsEl = document.getElementById(`dist-ns-${toolId}`);
    const podEl = document.getElementById(`dist-pod-${toolId}`);
    const ctrEl = document.getElementById(`dist-ctr-${toolId}`);
    const artifactEl = document.getElementById(`dist-artifact-${toolId}`);

    if (artifactEl && target.artifact_system) {
      artifactEl.value = target.artifact_system;
      distOnArtifactChange(toolId);
    }
    if (clusterEl) {
      clusterEl.value = target.cluster;
      distOnClusterChange(toolId).then(() => {
        if (nsEl) {
          nsEl.value = target.namespace;
          distOnNsChange(toolId).then(() => {
            if (podEl) {
              podEl.value = target.pod;
              distOnPodChange(toolId).then(() => {
                if (ctrEl && target.container) {
                  ctrEl.value = target.container;
                  distOnPodChange(toolId);
                }
              });
            }
          });
        }
      });
    }
  }

  window.confirmModalDistribute = async function(toolId, toolType) {
    const cluster = document.getElementById(`dist-cluster-${toolId}`)?.value || '';
    const ns = document.getElementById(`dist-ns-${toolId}`)?.value || 'default';
    const pod = document.getElementById(`dist-pod-${toolId}`)?.value || '';
    const ctr = document.getElementById(`dist-ctr-${toolId}`)?.value || '';
    const path = document.getElementById(`dist-path-${toolId}`)?.value || '/tmp/arthas/arthas-boot.jar';
    const artifactSystem = document.getElementById(`dist-artifact-${toolId}`)?.value || '';

    if (!cluster) { toast('请选择集群', 'warn'); return; }
    if (!pod) { toast('请选择 Pod', 'warn'); return; }

    const payload = { tool_id: toolId, cluster, namespace: ns, pod, container: ctr, install_path: path, artifact_system: artifactSystem };

    // Show progress modal
    const progressModal = document.createElement('div');
    progressModal.className = 'dist-modal-overlay';
    progressModal.id = 'distProgressModal';
    progressModal.innerHTML = `
      <div class="dist-modal" style="width:480px">
        <div class="dist-modal-header">
          <h3>分发进度</h3>
        </div>
        <div class="dist-modal-body">
          <div style="margin-bottom:16px">
            <div style="display:flex;justify-content:space-between;margin-bottom:8px">
              <span style="font-size:12px;color:var(--tx2)">正在分发到 ${esc(pod)}...</span>
              <span id="distProgressText" style="font-size:12px;color:var(--a)">进行中</span>
            </div>
            <div style="height:4px;background:var(--bg3);border-radius:2px;overflow:hidden">
              <div id="distProgressBar" style="height:100%;background:var(--a);border-radius:2px;width:60%;transition:width .3s"></div>
            </div>
          </div>
          <div id="distProgressLog" style="background:var(--bg2);border:1px solid var(--ln);border-radius:6px;padding:12px;font-family:monospace;font-size:11px;max-height:150px;overflow-y:auto">
            <div style="color:var(--tx3);margin-bottom:4px">[${new Date().toLocaleTimeString()}] 开始分发...</div>
          </div>
        </div>
      </div>
    `;
    document.body.appendChild(progressModal);
    closeModal(`distModal-${toolId}`);

    try {
      const startTime = Date.now();
      await safePost('/tasks/distribute', payload);
      const duration = ((Date.now() - startTime) / 1000).toFixed(1);

      _saveRecentTarget({ cluster, namespace: ns, pod, container: ctr, artifact_system: artifactSystem });

      // Update progress
      const progressBar = document.getElementById('distProgressBar');
      const progressText = document.getElementById('distProgressText');
      const progressLog = document.getElementById('distProgressLog');

      if (progressBar) progressBar.style.width = '100%';
      if (progressText) { progressText.textContent = '成功'; progressText.style.color = 'var(--ok)'; }
      if (progressLog) {
        progressLog.innerHTML += `<div style="color:var(--ok)">[${new Date().toLocaleTimeString()}] ✓ 分发完成 (${duration}s)</div>`;
      }

      setTimeout(() => {
        closeModal('distProgressModal');
        toast('分发成功', 'ok');
      }, 1500);

    } catch (e) {
      const progressText = document.getElementById('distProgressText');
      const progressLog = document.getElementById('distProgressLog');

      if (progressText) { progressText.textContent = '失败'; progressText.style.color = 'var(--err)'; }
      if (progressLog) {
        progressLog.innerHTML += `<div style="color:var(--err)">[${new Date().toLocaleTimeString()}] ✗ ${esc(e.message)}</div>`;
      }

      setTimeout(() => {
        closeModal('distProgressModal');
        toast(`分发失败：${e.message}`, 'err');
      }, 2000);
    }
  };

  // ═══════════════════════════════════════════════════════════════
  // 批量分发浮层
  // ═══════════════════════════════════════════════════════════════

  window.toolboxOpenBatchDistribute = function() {
    const modal = document.createElement('div');
    modal.className = 'modal-overlay';
    modal.id = 'batchDistModal';
    modal.innerHTML = `
      <div class="modal" style="width:680px;max-height:85vh">
        <div class="modal-header">
          <h3>批量分发工具</h3>
          <button class="btn-close" onclick="closeModal('batchDistModal')">✕</button>
        </div>
        <div class="modal-body">
          <!-- Step 1: 选择工具 -->
          <div style="margin-bottom:20px">
            <div style="font-size:12px;font-weight:600;color:var(--tx2);margin-bottom:10px;text-transform:uppercase">Step 1: 选择工具</div>
            <div style="display:flex;align-items:center;gap:8px;padding:6px 10px;background:var(--bg2);border:1px solid var(--ln);border-radius:6px;margin-bottom:10px">
              <svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><circle cx="11" cy="11" r="8"/><line x1="21" y1="21" x2="16.65" y2="16.65"/></svg>
              <input type="search" name="" placeholder="搜索工具..." inputmode="search" autocomplete="off" autocorrect="off" autocapitalize="off" spellcheck="false" data-lpignore="true" data-1p-ignore="true" data-bwignore="true" data-form-type="other" style="flex:1;background:none;border:none;color:var(--tx);font-size:12px;outline:none">
            </div>
            <div style="display:flex;gap:4px;margin-bottom:10px;padding:3px;background:var(--bg2);border-radius:6px">
              <button class="btn btn-sm" style="flex:1;background:var(--soft-bg);color:var(--a)" onclick="switchBatchToolTab('binary', this)">📦 二进制</button>
              <button class="btn btn-sm" style="flex:1" onclick="switchBatchToolTab('script', this)">🐍 脚本</button>
            </div>
            <div id="batchToolListBinary" style="display:flex;flex-direction:column;gap:8px">加载中...</div>
            <div id="batchToolListScript" style="display:none;flex-direction:column;gap:8px"></div>
          </div>

          <!-- Step 2: 选择目标 -->
          <div style="margin-bottom:20px">
            <div style="font-size:12px;font-weight:600;color:var(--tx2);margin-bottom:10px;text-transform:uppercase">Step 2: 选择目标</div>
            <div style="display:flex;gap:4px;margin-bottom:12px;padding:3px;background:var(--bg2);border-radius:6px">
              <button class="btn btn-sm" style="flex:1;background:var(--soft-bg);color:var(--a)" onclick="switchBatchTargetTab('pod', this)">📦 按 Pod</button>
              <button class="btn btn-sm" style="flex:1" onclick="switchBatchTargetTab('node', this)">🖥️ 按 Node</button>
              <button class="btn btn-sm" style="flex:1" onclick="switchBatchTargetTab('namespace', this)">📁 按 NS</button>
              <button class="btn btn-sm" style="flex:1" onclick="switchBatchTargetTab('label', this)">🏷️ 按标签</button>
            </div>

            <!-- Pod 选择 -->
            <div id="batchTargetPod">
              <div style="display:flex;gap:12px;margin-bottom:10px">
                <div style="flex:1">
                  <label style="font-size:11px;color:var(--tx2);display:block;margin-bottom:4px">集群</label>
                  <select class="inp" onchange="loadBatchPods()"><option>选择集群...</option></select>
                </div>
                <div style="flex:1">
                  <label style="font-size:11px;color:var(--tx2);display:block;margin-bottom:4px">Namespace</label>
                  <select class="inp" onchange="loadBatchPods()"><option>选择 NS...</option></select>
                </div>
              </div>
              <div style="display:flex;align-items:center;gap:8px;padding:6px 10px;background:var(--bg2);border:1px solid var(--ln);border-radius:6px;margin-bottom:8px">
                <svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><circle cx="11" cy="11" r="8"/><line x1="21" y1="21" x2="16.65" y2="16.65"/></svg>
                <input type="search" name="" placeholder="搜索 Pod..." inputmode="search" autocomplete="off" autocorrect="off" autocapitalize="off" spellcheck="false" data-lpignore="true" data-1p-ignore="true" data-bwignore="true" data-form-type="other" style="flex:1;background:none;border:none;color:var(--tx);font-size:12px;outline:none">
              </div>
              <div style="display:flex;gap:6px;margin-bottom:10px;flex-wrap:wrap">
                <button class="btn btn-g btn-sm">全部</button>
                <button class="btn btn-g btn-sm">Java Pod</button>
                <button class="btn btn-g btn-sm">已连接</button>
              </div>
              <div id="batchPodList" style="display:flex;flex-direction:column;gap:6px;max-height:200px;overflow-y:auto">
                <div style="text-align:center;color:var(--tx2);font-size:12px;padding:20px">请先选择集群和 Namespace</div>
              </div>
            </div>

            <!-- Node 选择 -->
            <div id="batchTargetNode" style="display:none">
              <div style="margin-bottom:10px">
                <label style="font-size:11px;color:var(--tx2);display:block;margin-bottom:4px">集群</label>
                <select class="inp"><option>选择集群...</option></select>
              </div>
              <div style="display:flex;align-items:center;gap:8px;padding:6px 10px;background:var(--bg2);border:1px solid var(--ln);border-radius:6px;margin-bottom:8px">
                <svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><circle cx="11" cy="11" r="8"/><line x1="21" y1="21" x2="16.65" y2="16.65"/></svg>
                <input type="search" name="" placeholder="搜索 Node..." inputmode="search" autocomplete="off" autocorrect="off" autocapitalize="off" spellcheck="false" data-lpignore="true" data-1p-ignore="true" data-bwignore="true" data-form-type="other" style="flex:1;background:none;border:none;color:var(--tx);font-size:12px;outline:none">
              </div>
              <div id="batchNodeList" style="display:flex;flex-direction:column;gap:6px;max-height:200px;overflow-y:auto">
                <div style="text-align:center;color:var(--tx2);font-size:12px;padding:20px">请先选择集群</div>
              </div>
              <div style="font-size:11px;color:var(--tx3);margin-top:8px">选择 Node 后将自动选择其上的所有 Java Pod</div>
            </div>

            <!-- Namespace 选择 -->
            <div id="batchTargetNamespace" style="display:none">
              <div style="margin-bottom:10px">
                <label style="font-size:11px;color:var(--tx2);display:block;margin-bottom:4px">集群</label>
                <select class="inp"><option>选择集群...</option></select>
              </div>
              <div style="display:flex;align-items:center;gap:8px;padding:6px 10px;background:var(--bg2);border:1px solid var(--ln);border-radius:6px;margin-bottom:8px">
                <svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><circle cx="11" cy="11" r="8"/><line x1="21" y1="21" x2="16.65" y2="16.65"/></svg>
                <input type="search" name="" placeholder="搜索 Namespace..." inputmode="search" autocomplete="off" autocorrect="off" autocapitalize="off" spellcheck="false" data-lpignore="true" data-1p-ignore="true" data-bwignore="true" data-form-type="other" style="flex:1;background:none;border:none;color:var(--tx);font-size:12px;outline:none">
              </div>
              <div id="batchNsList" style="display:flex;flex-direction:column;gap:6px;max-height:200px;overflow-y:auto">
                <div style="text-align:center;color:var(--tx2);font-size:12px;padding:20px">请先选择集群</div>
              </div>
              <div style="font-size:11px;color:var(--tx3);margin-top:8px">选择 Namespace 后将自动选择其中的所有 Java Pod</div>
            </div>

            <!-- 标签选择 -->
            <div id="batchTargetLabel" style="display:none">
              <div style="margin-bottom:10px">
                <label style="font-size:11px;color:var(--tx2);display:block;margin-bottom:4px">集群</label>
                <select class="inp"><option>选择集群...</option></select>
              </div>
              <div style="margin-bottom:10px">
                <label style="font-size:11px;color:var(--tx2);display:block;margin-bottom:4px">标签选择器</label>
                <input class="inp" placeholder="例如: app=frontend, env=production">
                <div style="font-size:11px;color:var(--tx3);margin-top:4px">使用 Kubernetes 标签格式: key=value</div>
              </div>
            </div>
          </div>

          <!-- 分发摘要 -->
          <div style="background:var(--soft-bg);border:1px solid color-mix(in srgb, var(--a) 20%, transparent);border-radius:8px;padding:12px">
            <div style="font-size:12px;font-weight:600;color:var(--a);margin-bottom:4px">分发摘要</div>
            <div id="batchSummary" style="font-size:12px;color:var(--tx2)">
              将 <b style="color:var(--tx)">0</b> 个工具分发到 <b style="color:var(--tx)">0</b> 个目标
            </div>
            <div id="batchEnvPreview" style="display:none;margin-top:10px;font-size:11px;color:var(--tx2)"></div>
          </div>
        </div>
        <div class="modal-footer">
          <button class="btn btn-g btn-sm" onclick="closeModal('batchDistModal')">取消</button>
          <button class="btn btn-g btn-sm" onclick="batchPreviewPodEnv(this)">分发前环境预览</button>
          <button class="btn btn-p btn-sm" onclick="executeBatchDistribute()">确认分发</button>
        </div>
      </div>
    `;
    document.body.appendChild(modal);
    if (window.ConnectionPool && typeof ConnectionPool.hardenSearchInput === 'function') {
      modal.querySelectorAll('input[type=search][data-form-type="other"]').forEach(input => {
        ConnectionPool.hardenSearchInput(input);
      });
    }
    loadBatchToolLists();
    initBatchClusterSelects();
  };

  let _batchState = { step: 1, selectedTools: [], selectedPods: [] };

  async function loadBatchToolList() {
    try {
      const data = await safeGet('/tasks/tool-packages');
      const packages = data.packages || [];
      const container = document.getElementById('batchToolList');
      if (!container) return;
      container.innerHTML = packages.map(p => {
        const toolDisplayName = p.file_name || p.name;
        return `
        <label class="batch-item">
          <input type="checkbox" value="${p.id}" data-name="${esc(toolDisplayName)}" data-path="${esc(p.install_path || '')}" onchange="batchUpdateTools()">
          <span class="batch-item-name">${esc(toolDisplayName)}</span>
          <span class="batch-item-meta">${esc(p.tool_type)} · ${esc(p.version || '-')}</span>
        </label>
      `}).join('');
    } catch (e) {
      console.error('加载工具列表失败:', e);
    }
  }

  window.switchBatchToolTab = function(tab, btn) {
    btn.parentElement.querySelectorAll('.btn').forEach(b => {
      b.style.background = '';
      b.style.color = '';
    });
    btn.style.background = 'var(--soft-bg)';
    btn.style.color = 'var(--a)';
    document.getElementById('batchToolListBinary').style.display = tab === 'binary' ? 'flex' : 'none';
    document.getElementById('batchToolListScript').style.display = tab === 'script' ? 'flex' : 'none';
  };

  window.switchBatchTargetTab = function(tab, btn) {
    btn.parentElement.querySelectorAll('.btn').forEach(b => {
      b.style.background = '';
      b.style.color = '';
    });
    btn.style.background = 'var(--soft-bg)';
    btn.style.color = 'var(--a)';
    ['Pod', 'Node', 'Namespace', 'Label'].forEach(t => {
      const el = document.getElementById('batchTarget' + t);
      if (el) el.style.display = t.toLowerCase() === tab ? 'block' : 'none';
    });
  };

  async function loadBatchToolLists() {
    try {
      const data = await safeGet('/tasks/tool-packages');
      const packages = data.packages || [];
      const binaryList = document.getElementById('batchToolListBinary');
      if (binaryList) {
        binaryList.innerHTML = packages.filter(p => p.tool_type !== 'script').map(p => `
          <label style="display:flex;align-items:center;gap:10px;padding:10px;background:var(--bg2);border:1px solid var(--ln);border-radius:8px;cursor:pointer">
            <input type="checkbox" value="${p.id}" style="width:16px;height:16px">
            <div style="flex:1">
              <div style="font-size:13px;font-weight:600">${esc(p.file_name || p.name)}</div>
              <div style="font-size:11px;color:var(--tx2)">${esc(p.tool_type)} · ${esc(p.version || '-')}</div>
            </div>
            <span class="badge badge-running">可用</span>
          </label>
        `).join('');
      }
    } catch (e) {
      console.error('加载工具列表失败:', e);
    }
  }

  async function _loadBatchClusters() {
    try {
      const data = await safeGet('/clusters');
      return data.clusters || [];
    } catch (e) {
      return [];
    }
  }

  async function _loadBatchNamespaces(cluster) {
    try {
      const data = await safeGet(`/clusters/${encodeURIComponent(cluster)}/namespaces`);
      return data.namespaces || [];
    } catch (e) {
      return ['default'];
    }
  }

  async function _loadBatchPods(cluster, namespace) {
    try {
      const data = await safeGet(`/clusters/${encodeURIComponent(cluster)}/pods?namespace=${encodeURIComponent(namespace)}`);
      return data.pods || [];
    } catch (e) {
      return [];
    }
  }

  window.initBatchClusterSelects = async function() {
    const clusters = await _loadBatchClusters();
    const clusterOptions = clusters.map(c => `<option value="${esc(c.name)}">${esc(c.name)}</option>`).join('');

    // Pod target cluster select
    const podCluster = document.querySelector('#batchTargetPod select');
    if (podCluster) {
      podCluster.innerHTML = '<option value="">选择集群</option>' + clusterOptions;
      podCluster.onchange = async () => {
        const ns = await _loadBatchNamespaces(podCluster.value);
        const nsSelect = document.querySelectorAll('#batchTargetPod select')[1];
        if (nsSelect) {
          nsSelect.innerHTML = ns.map(n => `<option value="${esc(n)}">${esc(n)}</option>`).join('');
          nsSelect.onchange = () => loadBatchPodList(podCluster.value, nsSelect.value);
          if (ns.length > 0) loadBatchPodList(podCluster.value, ns[0]);
        }
      };
    }

    // Node target cluster select
    const nodeCluster = document.querySelector('#batchTargetNode select');
    if (nodeCluster) {
      nodeCluster.innerHTML = '<option value="">选择集群</option>' + clusterOptions;
    }

    // NS target cluster select
    const nsCluster = document.querySelector('#batchTargetNamespace select');
    if (nsCluster) {
      nsCluster.innerHTML = '<option value="">选择集群</option>' + clusterOptions;
      nsCluster.onchange = async () => {
        const nsContainer = document.getElementById('batchNsList');
        if (!nsContainer) return;
        if (!nsCluster.value) {
          nsContainer.innerHTML = '<div style="text-align:center;color:var(--tx2);font-size:12px;padding:20px">请先选择集群</div>';
          return;
        }
        nsContainer.innerHTML = '<div style="text-align:center;color:var(--tx2);font-size:12px;padding:20px">加载中...</div>';
        const nss = await _loadBatchNamespaces(nsCluster.value);
        if (!nss.length) {
          nsContainer.innerHTML = '<div style="text-align:center;color:var(--tx2);font-size:12px;padding:20px">暂无 Namespace</div>';
          return;
        }
        nsContainer.innerHTML = nss.map(n => `
          <label style="display:flex;align-items:center;gap:10px;padding:8px 10px;background:var(--bg2);border:1px solid var(--ln);border-radius:6px;cursor:pointer">
            <input type="checkbox" value="${esc(n)}" style="width:14px;height:14px">
            <span style="flex:1;font-size:12px;font-weight:600">${esc(n)}</span>
          </label>
        `).join('');
      };
    }

    // Label target cluster select
    const labelCluster = document.querySelector('#batchTargetLabel select');
    if (labelCluster) {
      labelCluster.innerHTML = '<option value="">选择集群</option>' + clusterOptions;
    }
  };

  async function loadBatchPodList(cluster, namespace) {
    const container = document.getElementById('batchPodList');
    if (!container || !cluster || !namespace) return;
    container.innerHTML = '<div style="text-align:center;padding:20px;color:var(--tx2)">加载中...</div>';

    const pods = await _loadBatchPods(cluster, namespace);
    if (pods.length === 0) {
      container.innerHTML = '<div style="text-align:center;padding:20px;color:var(--tx2)">暂无 Pod</div>';
      return;
    }

    container.innerHTML = pods.map(p => `
      <label style="display:flex;align-items:center;gap:10px;padding:8px 10px;background:var(--bg2);border:1px solid var(--ln);border-radius:6px;cursor:pointer" data-cluster="${esc(cluster)}" data-namespace="${esc(namespace)}">
        <input type="checkbox" value="${esc(p.name)}" style="width:14px;height:14px">
        <div style="flex:1;font-size:12px">
          <span style="font-weight:600">${esc(p.name)}</span>
          <span style="color:var(--tx2);margin:0 4px">${esc(p.phase || 'Unknown')}</span>
        </div>
      </label>
    `).join('');
  }

  window.loadBatchPods = function() {
    const cluster = document.querySelector('#batchTargetPod select')?.value;
    const ns = document.querySelectorAll('#batchTargetPod select')[1]?.value;
    if (cluster && ns) {
      loadBatchPodList(cluster, ns);
    }
  };

  function _batchTargetVisible(id) {
    const el = document.getElementById(id);
    return el && el.style.display !== 'none';
  }

  function _batchCollectPods(containerId) {
    const container = document.getElementById(containerId);
    if (!container) return [];
    return Array.from(container.querySelectorAll('input[type=checkbox]:checked')).map(c => {
      const label = c.closest('label');
      const cluster = label?.getAttribute('data-cluster') || '';
      const namespace = label?.getAttribute('data-namespace') || 'default';
      return {
        cluster_name: cluster,
        namespace: namespace,
        pod_name: c.value,
      };
    });
  }

  function _batchPreviewTargets() {
    if (_batchTargetVisible('batchTargetNamespace') || _batchTargetVisible('batchTargetLabel')) {
      return [];
    }
    return _batchCollectPods('batchPodList').concat(_batchCollectPods('batchNodeList'));
  }

  function _probePodEnv(target) {
    return safePost('/toolbox/probe-pod', {
      cluster_name: target.cluster_name,
      namespace: target.namespace || 'default',
      pod_name: target.pod_name,
      container_name: target.container_name || '',
    }, 30000);
  }

  function _cleanupPodPath(target, installPath) {
    return safePost('/toolbox/cleanup-pod', {
      cluster_name: target.cluster_name,
      namespace: target.namespace || 'default',
      pod_name: target.pod_name,
      container_name: target.container_name || '',
      install_path: installPath,
    }, 30000);
  }

  function _formatTmpKb(kb) {
    if (typeof kb !== 'number') return '未知';
    return kb >= 1024 ? `${(kb / 1024).toFixed(1)}MB` : `${kb}KB`;
  }

  let _batchPreviewRequest = 0;

  window.batchPreviewPodEnv = async function (btn) {
    const container = document.getElementById('batchEnvPreview');
    if (!container) return;
    const requestId = ++_batchPreviewRequest;
    const modal = document.getElementById('batchDistModal');
    const targets = _batchPreviewTargets();
    const targetKey = JSON.stringify(targets);
    container.style.display = 'block';
    if (!targets.length) {
      container.innerHTML = '<span style="color:var(--tx3)">按 Namespace/标签分发时，请先切换到「按 Pod」勾选目标，再预览架构、libc 与 /tmp 余量。</span>';
      return;
    }
    const isCurrent = function () {
      return requestId === _batchPreviewRequest &&
        document.getElementById('batchEnvPreview') === container &&
        document.getElementById('batchDistModal') === modal;
    };
    const targetsChanged = function () {
      return JSON.stringify(_batchPreviewTargets()) !== targetKey;
    };
    if (btn) { btn.disabled = true; btn.textContent = '探测中...'; }
    container.innerHTML = `<div style="color:var(--tx3)">正在探测 ${targets.length} 个目标 Pod...</div>`;
    const rows = [];
    let lowTmp = 0;
    let muslCount = 0;
    let unknownLibcCount = 0;
    try {
      for (const target of targets) {
        if (!isCurrent()) return;
        if (targetsChanged()) {
          container.innerHTML = '<span style="color:var(--warn)">目标选择已变化，请重新预览；旧结果未写入当前目标。</span>';
          return;
        }
        const who = `${esc(target.cluster_name)}/${esc(target.namespace)}/${esc(target.pod_name)}`;
        try {
          const data = await _probePodEnv(target);
          if (!isCurrent()) return;
          if (targetsChanged()) {
            container.innerHTML = '<span style="color:var(--warn)">目标选择已变化，请重新预览；旧结果未写入当前目标。</span>';
            return;
          }
          const env = data.env || {};
          const arch = env.arch || '未知';
          const libc = _probeLibc(env);
          const low = typeof env.tmp_avail_kb === 'number' && env.tmp_avail_kb < 1024;
          if (low) lowTmp += 1;
          if (libc === 'musl') muslCount += 1;
          if (libc === '未知') unknownLibcCount += 1;
          rows.push(`
            <div style="display:flex;gap:8px;padding:4px 8px;border:1px solid var(--ln);border-radius:6px;margin-bottom:4px">
              <span style="flex:1;overflow:hidden;text-overflow:ellipsis;white-space:nowrap">${who}</span>
              <span title="架构">${esc(arch)}</span>
              <span title="libc" style="color:${libc === 'musl' ? 'var(--warn)' : 'var(--tx2)'}">${esc(libc)}</span>
              <span title="/tmp 可用空间" style="color:${low ? 'var(--err)' : 'var(--ok)'}">/tmp ${esc(_formatTmpKb(env.tmp_avail_kb))}</span>
            </div>`);
        } catch (e) {
          if (!isCurrent()) return;
          if (targetsChanged()) {
            container.innerHTML = '<span style="color:var(--warn)">目标选择已变化，请重新预览；旧结果未写入当前目标。</span>';
            return;
          }
          rows.push(`<div style="padding:4px 8px;color:var(--err)">${who} · 探测失败：${esc(e.message)}</div>`);
        }
      }
      if (!isCurrent()) return;
      if (targetsChanged()) {
        container.innerHTML = '<span style="color:var(--warn)">目标选择已变化，请重新预览；旧结果未写入当前目标。</span>';
        return;
      }
      const warnings = [];
      if (lowTmp) warnings.push(`${lowTmp} 个 Pod /tmp 余量不足 1MB`);
      if (muslCount) warnings.push(`${muslCount} 个 Pod 为 musl(Alpine)，请选择 musl 制品`);
      if (unknownLibcCount) warnings.push(`${unknownLibcCount} 个 Pod libc 未知，未按 glibc/musl 推断`);
      container.innerHTML = `
        <div style="font-weight:600;color:var(--tx);margin-bottom:6px">目标环境预览</div>
        ${rows.join('')}
        ${warnings.length ? `<div style="margin-top:6px;color:var(--warn)">⚠ ${esc(warnings.join('；'))}</div>` : ''}
      `;
    } finally {
      if (btn && isCurrent()) { btn.disabled = false; btn.textContent = '分发前环境预览'; }
    }
  };

  window.executeBatchDistribute = async function() {
    const toolIds = Array.from(
      document.querySelectorAll('#batchToolListBinary input:checked, #batchToolListScript input:checked')
    ).map(c => parseInt(c.value, 10)).filter(Boolean);
    if (!toolIds.length) {
      toast('请先选择至少一个工具', 'warn');
      return;
    }

    let requests = [];
    if (_batchTargetVisible('batchTargetNamespace')) {
      const cluster = document.querySelector('#batchTargetNamespace select')?.value;
      const namespaces = Array.from(
        document.querySelectorAll('#batchNsList input[type=checkbox]:checked')
      ).map(c => c.value);
      if (!cluster) { toast('请选择集群', 'warn'); return; }
      if (!namespaces.length) { toast('请选择至少一个 Namespace', 'warn'); return; }
      // 后端按单个 Namespace 展开，逐一对每个 Namespace 发起请求并聚合结果。
      requests = namespaces.map(ns => ({
        tool_ids: toolIds, target_type: 'namespace', cluster_name: cluster, namespace: ns,
      }));
    } else if (_batchTargetVisible('batchTargetLabel')) {
      const cluster = document.querySelector('#batchTargetLabel select')?.value;
      const selector = document.querySelector('#batchTargetLabel input.inp')?.value?.trim();
      if (!cluster) { toast('请选择集群', 'warn'); return; }
      if (!selector) { toast('请填写标签选择器（如 app=frontend）', 'warn'); return; }
      requests = [{ tool_ids: toolIds, target_type: 'selector', cluster_name: cluster, label_selector: selector }];
    } else {
      // 按 Pod / Node：收集勾选的 Pod
      const pods = _batchCollectPods('batchPodList').concat(_batchCollectPods('batchNodeList'));
      if (!pods.length) { toast('请选择至少一个 Pod', 'warn'); return; }
      requests = [{ tool_ids: toolIds, target_type: 'pods', targets: pods }];
    }

    const btn = document.querySelector('#batchDistModal .modal-footer .btn-p');
    if (btn) { btn.disabled = true; btn.textContent = '分发中...'; }

    let allResults = [];
    let totalSuccess = 0, totalFailed = 0, totalSkipped = 0;
    for (const req of requests) {
      try {
        const data = await safePost('/tasks/batch-distribute', req);
        const results = data.results || [];
        allResults = allResults.concat(results);
        totalSuccess += (data.summary?.success) || 0;
        totalFailed += (data.summary?.failed) || 0;
        totalSkipped += (data.summary?.skipped) || 0;
      } catch (e) {
        totalFailed += 1;
        allResults.push({ error: '请求失败: ' + (e?.message || e) });
      }
    }

    if (btn) { btn.disabled = false; btn.textContent = '确认分发'; }
    _renderBatchResult(allResults, { success: totalSuccess, failed: totalFailed, skipped: totalSkipped });
  };

  function _renderBatchResult(results, summary) {
    const modal = document.getElementById('batchDistModal');
    if (!modal) return;
    const body = modal.querySelector('.modal-body');
    if (!body) return;
    _batchRunState.results = (results || []).map(_normalizeDistResult);
    const rows = _batchRunState.results.map(r => {
      const statusBadge = _distStatusBadge(r.status);
      const detail = r.error
        ? `${esc(r.cluster_name)}/${esc(r.namespace)}/${esc(r.pod)} · ${esc(r.error)}`
        : `${esc(r.cluster_name)}/${esc(r.namespace)}/${esc(r.pod)} · ${statusBadge}` +
          (r.sha256_match === true ? ' · sha✓' : (r.sha256_match === false ? ' · sha✗' : ''));
      return `<div style="padding:6px 10px;background:var(--bg2);border:1px solid var(--ln);border-radius:6px;font-size:12px;margin-bottom:4px">${detail}</div>`;
    }).join('');
    const failedCount = _batchRunState.results.filter(r => r.status === 'failed').length;
    const cleanupable = _batchRunState.results.filter(r => r.status === 'success' && r.install_path).length;
    body.innerHTML = `
      <div style="font-size:14px;font-weight:600;color:var(--tx);margin-bottom:12px">批量分发完成</div>
      <div style="display:flex;gap:16px;margin-bottom:14px">
        <span style="color:var(--ok)">成功 ${summary.success}</span>
        <span style="color:var(--err)">失败 ${summary.failed}</span>
        <span style="color:var(--a)">跳过 ${summary.skipped}</span>
      </div>
      <div style="max-height:50vh;overflow-y:auto">${rows || '<div style="color:var(--tx2);font-size:12px">无结果</div>'}</div>
      <div style="margin-top:16px;display:flex;gap:8px;justify-content:flex-end">
        ${failedCount ? `<button class="btn btn-p btn-sm" onclick="batchRetryFailed(this)">重试失败目标 (${failedCount})</button>` : ''}
        ${cleanupable ? `<button class="btn btn-g btn-sm" onclick="batchCleanupDistributed(this)">清理已分发文件 (${cleanupable})</button>` : ''}
        <button class="btn btn-g btn-sm" onclick="closeModal('batchDistModal')">关闭</button>
      </div>
    `;
  }

  function _normalizeDistResult(r) {
    const t = r.target || {};
    return {
      package_id: r.package_id,
      artifact_id: r.artifact_id,
      cluster_name: r.cluster_name || t.cluster_name || '',
      namespace: r.namespace || t.namespace || '',
      pod: r.pod || r.pod_name || t.pod_name || '',
      container_name: r.container_name || t.container_name || '',
      install_path: r.install_path || '',
      status: r.status || (r.error ? 'failed' : 'unknown'),
      sha256_match: r.sha256_match,
      error: r.error || r.error_message || '',
      duration_ms: r.duration_ms,
    };
  }

  function _hasArtifactId(value) {
    return value !== null && value !== undefined && String(value).trim() !== '';
  }

  window.batchRetryFailed = async function (btn) {
    const failed = _batchRunState.results.filter(r => r.status === 'failed');
    if (!failed.length) return;
    const retryable = failed.filter(r =>
      _hasArtifactId(r.artifact_id) && r.package_id !== null && r.package_id !== undefined &&
      r.cluster_name && r.namespace && r.pod
    );
    const skipped = failed.length - retryable.length;
    if (!retryable.length) {
      toast('无法自动重试：失败记录缺少原 artifact_id、工具或完整目标信息', 'warn');
      return;
    }

    // batch-distribute 每次只接受一个 artifact_id；按原 artifact 与安装路径分组，
    // 避免把不同架构制品混在同一次请求中重新推断。
    const groups = new Map();
    retryable.forEach(r => {
      const key = JSON.stringify([r.artifact_id, r.install_path || '']);
      if (!groups.has(key)) groups.set(key, []);
      groups.get(key).push(r);
    });

    if (btn) { btn.disabled = true; btn.textContent = '重试中...'; }
    const retried = [];
    const requestFailures = [];
    for (const records of groups.values()) {
      const first = records[0];
      const payload = {
        tool_ids: Array.from(new Set(records.map(r => r.package_id))),
        target_type: 'pods',
        targets: records.map(r => ({
          cluster_name: r.cluster_name,
          namespace: r.namespace || 'default',
          pod_name: r.pod,
          container_name: r.container_name || '',
        })),
        artifact_id: first.artifact_id,
      };
      if (first.install_path) payload.install_path = first.install_path;
      try {
        const data = await safePost('/tasks/batch-distribute', payload);
        if (!Array.isArray(data.results)) throw new Error('批量分发响应缺少 results 数组');
        retried.push(...data.results.map(_normalizeDistResult));
      } catch (e) {
        requestFailures.push(...records);
      }
    }

    // 只移除本次实际尝试过的失败记录；缺少原 artifact_id 等无法自动重试的记录
    // 必须继续保留，避免一次部分重试后从结果和失败计数中消失。
    const retryableRecords = new Set(retryable);
    const merged = _batchRunState.results.filter(r =>
      r.status !== 'failed' || !retryableRecords.has(r)
    ).concat(retried, requestFailures);
    const summary = {
      success: merged.filter(r => r.status === 'success').length,
      failed: merged.filter(r => r.status === 'failed').length,
      skipped: merged.filter(r => r.status === 'skipped').length,
    };
    let message = `重试完成：成功 ${summary.success}，失败 ${summary.failed}`;
    if (skipped) message += `；${skipped} 条缺少原 artifact_id 或完整目标，未自动重试`;
    if (requestFailures.length) message += `；${requestFailures.length} 条重试请求失败`;
    toast(message, summary.failed ? 'warn' : 'ok');
    _renderBatchResult(merged, summary);
  };

  window.batchCleanupDistributed = async function (btn) {
    const items = _batchRunState.results.filter(r => r.status === 'success' && r.install_path);
    if (!items.length) return;
    if (!confirm(`确认清理 ${items.length} 个目标 Pod 内已分发的工具文件？该操作会删除 Pod 上的文件。`)) return;
    if (btn) { btn.disabled = true; btn.textContent = '清理中...'; }
    let ok = 0;
    let failed = 0;
    for (const item of items) {
      try {
        const res = await _cleanupPodPath(item, item.install_path);
        if (res && res.ok === false) failed += 1; else ok += 1;
      } catch (e) {
        failed += 1;
      }
    }
    if (btn) { btn.disabled = false; btn.textContent = `清理已分发文件 (${items.length})`; }
    toast(`清理完成：成功 ${ok}，失败 ${failed}`, failed ? 'warn' : 'ok');
  };

  let _batchRunState = { results: [] };

  function _distStatusBadge(status) {
    const map = {
      success: ['badge-success', '已分发'],
      skipped: ['badge-running', '已是最新'],
      failed: ['badge-error', '失败'],
    };
    const [cls, label] = map[status] || ['badge', status];
    return `<span class="badge ${cls}">${label}</span>`;
  }

  function _updateBatchStepIndicator(step) {
    const indicators = document.querySelectorAll('#batchWizardSteps .batch-step-indicator');
    const lines = document.querySelectorAll('#batchWizardSteps .batch-step-line');
    indicators.forEach((el, i) => {
      const s = i + 1;
      el.classList.remove('active', 'done');
      if (s < step) el.classList.add('done');
      else if (s === step) el.classList.add('active');
    });
    lines.forEach((el, i) => {
      el.classList.toggle('done', i + 1 < step);
    });
  }

  window.batchNextStep = function() {
    if (_batchState.step === 1) {
      if (_batchState.selectedTools.length === 0) { toast('请选择至少一个工具', 'warn'); return; }
      _batchState.step = 2;
      document.getElementById('batchStep1').style.display = 'none';
      document.getElementById('batchStep2').style.display = 'block';
      _updateBatchStepIndicator(2);
      loadBatchPodList();
    } else if (_batchState.step === 2) {
      if (_batchState.selectedPods.length === 0) { toast('请选择至少一个 Pod', 'warn'); return; }
      _batchState.step = 3;
      document.getElementById('batchStep2').style.display = 'none';
      document.getElementById('batchStep3').style.display = 'block';
      _updateBatchStepIndicator(3);
      renderBatchSummary();
      document.getElementById('batchNextBtn').innerHTML = '<svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><polyline points="20 6 9 17 4 12"/></svg> 确认分发';
      document.getElementById('batchNextBtn').onclick = batchExecute;
    }
  };

  let _batchPodData = [];

  async function loadBatchPodList() {
    try {
      const data = await safeGet('/clusters');
      const clusters = data.clusters || [];
      const container = document.getElementById('batchPodList');
      if (!container) return;
      container.innerHTML = '<div class="sb-empty">加载中...</div>';
      _batchPodData = [];
      for (const c of clusters) {
        let namespaces = ['default'];
        try {
          const nsData = await safeGet(`/clusters/${c.name}/namespaces`);
          if (nsData.namespaces && nsData.namespaces.length) namespaces = nsData.namespaces;
        } catch (e) { /* use default */ }
        for (const ns of namespaces) {
          try {
            const podsData = await safeGet(`/clusters/${c.name}/pods?namespace=${encodeURIComponent(ns)}`);
            const pods = podsData.pods || [];
            for (const pod of pods) {
              _batchPodData.push({
                cluster: c.name,
                namespace: ns,
                pod: pod.name,
                phase: pod.phase || '',
              });
            }
          } catch (e) { /* skip namespace */ }
        }
      }
      _renderBatchPodList(_batchPodData);
    } catch (e) {
      console.error('加载 Pod 列表失败:', e);
    }
  }

  function _renderBatchPodList(pods) {
    const container = document.getElementById('batchPodList');
    if (!container) return;
    if (pods.length === 0) {
      container.innerHTML = '<div class="sb-empty">无可用 Pod</div>';
      return;
    }
    container.innerHTML = pods.map(p => `
      <label class="batch-item">
        <input type="checkbox" value="${esc(p.cluster)}:${esc(p.namespace)}:${esc(p.pod)}" onchange="batchUpdatePods()">
        <span class="batch-item-name">${esc(p.pod)}</span>
        <span class="batch-item-meta">${esc(p.cluster)}/${esc(p.namespace)} · ${esc(p.phase)}</span>
      </label>
    `).join('');
  }

  window.batchFilterPods = function(filter) {
    document.getElementById('batchFilterAll')?.classList.toggle('active-filter', filter === 'all');
    document.getElementById('batchFilterJava')?.classList.toggle('active-filter', filter === 'java');
    if (filter === 'java') {
      _renderBatchPodList(_batchPodData.filter(p => /java|jvm|jdk|jre/i.test(p.pod)));
    } else {
      _renderBatchPodList(_batchPodData);
    }
  };

  window.batchUpdatePods = function() {
    const checkboxes = document.querySelectorAll('#batchPodList input[type=checkbox]:checked');
    _batchState.selectedPods = Array.from(checkboxes).map(cb => {
      const [cluster, namespace, pod] = cb.value.split(':');
      return { cluster, namespace, pod };
    });
  };

  function renderBatchSummary() {
    const el = document.getElementById('batchSummary');
    if (!el) return;
    const toolCount = _batchState.selectedTools.length;
    const podCount = _batchState.selectedPods.length;
    const total = toolCount * podCount;
    el.innerHTML = `
      <div class="batch-summary-card">
        <div class="batch-summary-stat">
          <div class="num">${toolCount}</div>
          <div class="label">工具</div>
        </div>
        <div class="batch-summary-icon">
          <svg width="24" height="24" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><line x1="5" y1="12" x2="19" y2="12"/><polyline points="12 5 19 12 12 19"/></svg>
        </div>
        <div class="batch-summary-stat">
          <div class="num">${podCount}</div>
          <div class="label">Pod</div>
        </div>
        <div class="batch-summary-icon">=</div>
        <div class="batch-summary-stat">
          <div class="num">${total}</div>
          <div class="label">次分发</div>
        </div>
      </div>
    `;
  }

  window.batchExecute = async function() {
    const btn = document.getElementById('batchNextBtn');
    if (btn) { btn.disabled = true; btn.innerHTML = '<svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" class="spin"><circle cx="12" cy="12" r="10"/></svg> 分发中...'; }
    const progressEl = document.getElementById('batchProgress');
    if (progressEl) progressEl.innerHTML = '<div class="batch-progress-bar"><div class="batch-progress-fill" style="width:30%"></div></div>';
    try {
      const result = await safePost('/tasks/batch-distribute', {
        tool_ids: _batchState.selectedTools.map(t => t.id),
        tool_type: 'binary',
        targets: _batchState.selectedPods,
        install_path: _batchState.selectedTools[0]?.install_path || '/tmp/arthas/arthas-boot.jar',
      });
      if (progressEl) {
        const summary = result.summary || {};
        progressEl.innerHTML = `
          <div class="batch-result">
            <div class="batch-result-header">
              <span class="batch-result-badge ok">✓ 成功 ${summary.success || 0}</span>
              <span class="batch-result-badge fail">✕ 失败 ${summary.failed || 0}</span>
            </div>
            <div class="batch-result-list">
              ${(result.results || []).map(r => `
                <div class="batch-result-item ${r.status}">
                  ${r.status === 'success'
                    ? '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M22 11.08V12a10 10 0 1 1-5.93-9.14"/><polyline points="22 4 12 14.01 9 11.01"/></svg>'
                    : '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><circle cx="12" cy="12" r="10"/><line x1="15" y1="9" x2="9" y2="15"/><line x1="9" y1="9" x2="15" y2="15"/></svg>'}
                  <span>${esc(r.tool)} → ${esc(r.pod)}</span>
                  ${r.error ? `<span class="batch-error">${esc(r.error)}</span>` : ''}
                  ${r.duration_ms ? `<span class="batch-duration">${r.duration_ms}ms</span>` : ''}
                </div>
              `).join('')}
            </div>
          </div>
        `;
      }
      toast('批量分发完成', 'ok');
    } catch (e) {
      if (progressEl) progressEl.innerHTML = `<div style="display:flex;align-items:center;gap:6px;color:var(--err);font-size:13px"><svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><circle cx="12" cy="12" r="10"/><line x1="15" y1="9" x2="9" y2="15"/><line x1="9" y1="9" x2="15" y2="15"/></svg> ${esc(e.message)}</div>`;
      toast(`批量分发失败：${e.message}`, 'err');
    } finally {
      if (btn) { btn.disabled = false; btn.innerHTML = '<svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><polyline points="20 6 9 17 4 12"/></svg> 确认分发'; }
    }
  };

  // ═══════════════════════════════════════════════════════════════
  // 工具操作
  // ═══════════════════════════════════════════════════════════════

  window.toolboxVerify = async function(id) {
    try {
      await safePost(`/tasks/tool-packages/${id}/verify`);
      toast('校验完成', 'ok');
      loadBinaryTools();
    } catch (e) { toast(`校验失败：${e.message}`, 'err'); }
  };

  window.toolboxDeleteBinary = async function(id) {
    if (!confirm('确认删除此工具包？')) return;
    try {
      await safeDelete(`/tasks/tool-packages/${id}`);
      toast('已删除', 'ok');
      loadBinaryTools();
    } catch (e) { toast(`删除失败：${e.message}`, 'err'); }
  };

  window.toolboxDeleteTemplate = async function(id) {
    if (!confirm('确认删除此脚本模板？')) return;
    try {
      await safeDelete(`/tasks/script-templates/${id}`);
      toast('已删除', 'ok');
      loadScriptTemplates();
    } catch (e) { toast(`删除失败：${e.message}`, 'err'); }
  };

  // ═══════════════════════════════════════════════════════════════
  // 工具函数
  // ═══════════════════════════════════════════════════════════════

  function esc(text) {
    if (!text) return '';
    const div = document.createElement('div');
    div.textContent = text;
    return div.innerHTML;
  }

  function riskText(level) {
    return { low: '低风险', medium: '中风险', high: '高风险' }[level] || '低风险';
  }

  function updateSummary(elId, count) {
    const el = document.getElementById(elId);
    if (el) el.textContent = count;
  }

  // ═══════════════════════════════════════════════════════════════
  // 实时刷新
  // ═══════════════════════════════════════════════════════════════

  let _refreshInterval = null;

  function initToolboxRealtimeRefresh() {
    if (_refreshInterval) clearInterval(_refreshInterval);
    _refreshInterval = setInterval(() => {
      const panel = document.getElementById('panel-toolchain-center');
      if (panel && panel.style.display !== 'none') {
        loadBinaryTools();
        hardenToolboxSearchInputs();
      }
    }, 30000);
  }

  window.addEventListener('beforeunload', () => {
    if (_refreshInterval) clearInterval(_refreshInterval);
  });

})();
