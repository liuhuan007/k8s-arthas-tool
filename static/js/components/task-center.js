/**
 * task-center.js — 任务中心内容面板（无内部侧边栏）
 * 侧边栏子菜单由主侧边栏提供，此文件只负责渲染内容区
 */
(function () {
  'use strict';

  var _activePanel = 'tasks';
  var _tasks = [];
  var _runs = [];
  var _schedules = [];
  var _stats = {};
  var _distributionGuides = {};
  var _sourceGuides = {};
  var _promotionGuides = {};
  var _taskPreflightResults = {};
  var _runCommandSnippets = {};
  var _runDetailOverlay = null;

  // ── 公开入口 ──────────────────────────────────────────────────────────
  window.initTaskCenterV2 = async function () {
    window.scCloseRunDetail();
    _renderContent();
    await _loadAll();
  };

  window.scSwitchPanel = function (panel) {
    window.scCloseRunDetail();
    _activePanel = panel;
    // 更新主侧边栏高亮
    document.querySelectorAll('[data-nav-tab]').forEach(function (el) {
      var tab = el.getAttribute('data-nav-tab');
      var isActive = (tab === 'task-center' && panel === 'tasks')
        || (tab === 'task-schedules' && panel === 'schedules')
        || (tab === 'task-runs' && panel === 'runs')
        || (tab === 'task-scripts' && panel === 'scripts');
      el.classList.toggle('on', isActive);
    });
    // 更新内容面板
    document.querySelectorAll('.sc-panel').forEach(function (el) {
      el.classList.toggle('active', el.id === 'sc-panel-' + panel);
    });
    // 渲染
    if (panel === 'tasks') _renderTaskCards();
    if (panel === 'schedules') _renderScheduleList();
    if (panel === 'runs') _renderRunTable();
    if (panel === 'scripts') _renderScriptLibrary();
  };

  // ── 内容渲染（无内部侧边栏） ─────────────────────────────────────────
  function _renderContent() {
    var container = document.getElementById('panel-task-center');
    if (!container) return;

    // 隐藏旧的 hero / tabs / stats
    var opsPage = container.querySelector('.ops-page');
    if (opsPage) { opsPage.style.padding = '0'; opsPage.style.overflow = 'hidden'; }
    var hero = container.querySelector('.ops-hero');
    if (hero) hero.style.display = 'none';
    var tabs = container.querySelector('.task-center-tabs');
    if (tabs) tabs.style.display = 'none';
    var statsDash = container.querySelector('.tc-stats-dashboard');
    if (statsDash) statsDash.style.display = 'none';

    container.innerHTML = ''
      + '<div style="display:flex;flex-direction:column;height:100%;overflow:hidden">'
      // 顶栏
      + '<div class="sc-topbar">'
      + '  <span class="sc-topbar-title" id="sc-topbar-title">📋 任务列表</span>'
      + '  <div class="sc-topbar-stats" id="sc-topbar-stats"></div>'
      + '  <button class="sc-btn-new" onclick="scOpenWizard()">+ 新建任务</button>'
      + '</div>'
      // 内容区
      + '<div class="sc-content">'
      + '  <div class="sc-panel active" id="sc-panel-tasks"></div>'
      + '  <div class="sc-panel" id="sc-panel-schedules"></div>'
      + '  <div class="sc-panel" id="sc-panel-runs"></div>'
      + '  <div class="sc-panel" id="sc-panel-scripts"></div>'
      + '</div>'
      + '</div>';
  }

  // ── 数据加载 ──────────────────────────────────────────────────────────
  async function _loadAll() {
    try {
      var data = await safeGet('/tasks/definitions', {});
      _tasks = (data.tasks || []).map(_normalizeTaskDefinition);
    } catch (e) { console.error('[task-center] load definitions:', e); }
    try {
      var rData = await safeGet('/tasks/runs', { limit: 100 });
      _runs = rData.runs || [];
    } catch (e) { console.error('[task-center] load runs:', e); }
    try {
      var sData = await safeGet('/tasks/schedules', {});
      _schedules = sData.schedules || [];
    } catch (e) { _schedules = []; }
    try {
      _stats = await safeGet('/tasks/overview', {});
    } catch (e) {}
    _updateStats();
    _renderTaskCards();
  }

  window.scLoadTasks = async function () {
    try {
      var data = await safeGet('/tasks/definitions', {});
      _tasks = (data.tasks || []).map(_normalizeTaskDefinition);
    } catch (e) {}
    try {
      var rData = await safeGet('/tasks/runs', { limit: 100 });
      _runs = rData.runs || [];
    } catch (e) {}
    try {
      var sData = await safeGet('/tasks/schedules', {});
      _schedules = sData.schedules || [];
    } catch (e) { _schedules = []; }
    _updateStats();
    _renderTaskCards();
  };

  function _normalizeTaskDefinition(task) {
    task = task || {};
    var params = task.params || {};
    var snapshot = params.source_snapshot || {};
    task.description = task.description || params.description || '';
    task.execution_source = params.execution_source || 'inline_script';
    task.tool_package_id = params.tool_package_id || null;
    task.capability_id = params.capability_id || null;
    task.template_id = params.template_id || task.template_id || null;
    task.tool_params = params.tool_params || {};
    task.source_snapshot = snapshot;
    task.source_label = snapshot.name || snapshot.label || task.template_name || _sourceLabel(task.execution_source);
    task.target_type = task.execution_mode === 'pod' ? 'pod' : 'node';
    task.target_config = task.target || {};
    task.script_content = task.script_body || task.script_content || '';
    task.script_source = params.scheduler_wizard && params.scheduler_wizard.script_source
      ? params.scheduler_wizard.script_source
      : (task.execution_source === 'inline_script' ? 'inline' : 'tool_option');
    if (task.execution_source === 'tool_package') task._tool_option_id = task.tool_package_id;
    if (task.execution_source === 'diagnosis_capability') task._tool_option_id = task.capability_id;
    if (task.execution_source === 'script_template') task._tool_option_id = task.template_id;
    return task;
  }

  function _updateStats() {
    var el = document.getElementById('sc-topbar-stats');
    if (!el) return;
    var activeSchedules = _schedules.filter(function (s) { return s.status === 'active'; }).length;
    el.innerHTML = ''
      + '<span class="sc-stat-badge all">全部 ' + (_stats.tasks || _stats.total_tasks || _tasks.length) + '</span>'
      + '<span class="sc-stat-badge active">工具任务 ' + (_tasks.filter(function (t) { return t.execution_source === 'tool_package'; }).length) + '</span>'
      + '<span class="sc-stat-badge scheduled">调度中 ' + (_stats.schedules || activeSchedules || 0) + '</span>';
  }

  // ── 任务列表 ──────────────────────────────────────────────────────────
  function _renderTaskCards() {
    var panel = document.getElementById('sc-panel-tasks');
    if (!panel) return;
    if (_tasks.length === 0) {
      panel.innerHTML = '<div class="sc-empty">'
        + '<div class="sc-empty-icon">📋</div>'
        + '<div class="sc-empty-title">暂无任务</div>'
        + '<div class="sc-empty-desc">创建你的第一个脚本任务，支持 Shell/Python/Binary 运行时，可配置定时调度</div>'
        + '<button class="sc-empty-action" onclick="scOpenWizard()">+ 新建任务</button>'
        + '</div>';
      return;
    }
    panel.innerHTML = _tasks.map(function (t) { return _renderTaskCard(t); }).join('');
  }

  function _renderTaskCard(task) {
    var runtimeTag = '<span class="sc-tag ' + (task.runtime || 'shell') + '">' + (task.runtime || 'shell').toUpperCase() + '</span>';
    var targetTag = '<span class="sc-tag ' + (task.target_type || 'node') + '">' + _targetLabel(task.target_type) + '</span>';
    var sourceTag = '<span class="sc-tag tool-source">' + _sourceLabel(task.execution_source) + '</span>';
    var schedTag = '';
    var taskSchedule = _schedules.find(function (s) { return String(s.task_id) === String(task.id) && s.status === 'active'; });
    if (taskSchedule) {
      var schedText = '⏱ ' + (taskSchedule.interval_seconds || 0) + 's';
      schedTag = '<span class="sc-tag schedule">' + schedText + '</span>';
    }
    var lastRun = '';
    if (task.last_run) {
      var cls = task.last_run.status === 'success' ? 'success' : task.last_run.status === 'failed' ? 'failed' : 'pending';
      var label = task.last_run.status === 'success' ? '● 上次成功' : task.last_run.status === 'failed' ? '● 上次失败' : '● ' + task.last_run.status;
      var time = task.last_run.completed_at ? _timeAgo(task.last_run.completed_at) : '';
      lastRun = '<span class="sc-task-last-run ' + cls + '">' + label + ' ' + time + '</span>';
    }
    var preflightAction = task.execution_source === 'tool_package' && (task.execution_mode || task.target_type) === 'pod'
      ? '  <button class="sc-btn-sm secondary" onclick="scPreflightTask(\'' + task.id + '\')">预检</button>'
      : '';
    return '<div class="sc-task-card">'
      + '<div class="sc-task-header">'
      + '  <span class="sc-task-name">' + _esc(task.name) + '</span>'
      + '  ' + runtimeTag + ' ' + targetTag + ' ' + sourceTag + ' ' + schedTag
      + '  ' + lastRun
      + '</div>'
      + '<div class="sc-task-desc">' + _esc((task.params && task.params.description) || task.source_label || '暂无描述') + '</div>'
      + _renderTaskSourceMeta(task)
      + _renderTaskPreflightState(task)
      + '<div class="sc-task-actions">'
      + '  <button class="sc-btn-sm primary" onclick="scRunTask(\'' + task.id + '\')">▶ 立即执行</button>'
      + preflightAction
      + '  <button class="sc-btn-sm secondary" onclick="scEditTask(\'' + task.id + '\')">编辑</button>'
      + '  <button class="sc-btn-sm secondary" onclick="scViewRuns(\'' + task.id + '\')">查看记录</button>'
      + '  <button class="sc-btn-sm danger" onclick="scDeleteTask(\'' + task.id + '\')">删除</button>'
      + '</div>'
    + '</div>';
  }

  function _renderTaskSourceMeta(task) {
    task = task || {};
    var snapshot = task.source_snapshot || {};
    var source = task.execution_source || 'inline_script';
    var sourceId = _taskSourceId(task);
    var sourceName = task.source_label || snapshot.name || snapshot.label || '-';
    var details = [
      { label: '任务来源', value: _sourceLabel(source) },
      { label: '工具/能力', value: source === 'inline_script' ? '内联脚本' : sourceName },
    ];
    if (sourceId) {
      details.push({ label: '来源 ID', value: sourceId });
    }
    if (source === 'tool_package') {
      var commandPreview = snapshot.launch_command || '';
      var installPath = snapshot.install_path || '';
      if (commandPreview) {
        details.push({ label: '命令', value: _compactText(commandPreview, 72) });
      } else if (installPath) {
        details.push({ label: '安装路径', value: _compactText(installPath, 72) });
      }
      if ((task.execution_mode || task.target_type) === 'pod') {
        details.push({ label: '执行前置', value: '运行前检查 Pod 分发状态' });
      }
    }
    return '<div class="sc-task-source-meta" aria-label="任务来源回显">'
      + details.map(function (detail) {
        return '<span><b>' + _esc(detail.label) + '</b>' + _esc(detail.value || '-') + '</span>';
      }).join('')
      + '</div>';
  }

  function _renderTaskPreflightState(task) {
    task = task || {};
    if (task.execution_source !== 'tool_package' || (task.execution_mode || task.target_type) !== 'pod') return '';
    var result = _taskPreflightResults[String(task.id)];
    if (!result) return '';
    var status = _preflightStatusClass(result.status || (result.can_run ? 'ready' : 'failed'));
    var target = result.target || {};
    var targetText = [
      target.cluster_name || target.cluster || '',
      target.namespace || '',
      target.pod_name || target.pod || '',
    ].filter(Boolean).join(' / ');
    var title = result.title || _preflightStatusTitle(status, result.can_run);
    var checkedAt = result.checked_at ? new Date(result.checked_at).toLocaleTimeString('zh-CN', { hour12: false }) : '';
    var meta = [
      targetText ? '目标 ' + targetText : '',
      checkedAt ? '检查 ' + checkedAt : '',
    ].filter(Boolean).join(' · ');
    var action = !result.can_run && result.guide_key
      ? '<button class="sc-btn-sm secondary" onclick="scOpenToolDistribution(\'' + _escAttr(result.guide_key) + '\')">去工具箱分发</button>'
      : '';
    return '<div class="sc-task-preflight-state ' + status + '" aria-live="polite">'
      + '<span class="sc-task-preflight-dot"></span>'
      + '<div class="sc-task-preflight-copy">'
      + '<div class="sc-task-preflight-title">' + _esc(title) + '</div>'
      + '<div class="sc-task-preflight-meta">' + _esc(result.message || meta || '最近一次任务级预检结果') + '</div>'
      + '</div>'
      + action
      + '</div>';
  }

  // ── 调度管理 ──────────────────────────────────────────────────────────
  function _renderScheduleList() {
    var panel = document.getElementById('sc-panel-schedules');
    if (!panel) return;
    if (_schedules.length === 0) {
      panel.innerHTML = '<div class="sc-empty">'
        + '<div class="sc-empty-icon">?</div>'
        + '<div class="sc-empty-title">No schedules yet</div>'
        + '<div class="sc-empty-desc">Create an interval schedule in wizard step 3. Runs are written to task_logs.</div>'
        + '</div>';
      return;
    }
    var rows = _schedules.map(function (s) {
      var nextRun = s.next_run_at ? new Date(s.next_run_at).toLocaleString('zh-CN') : '-';
      var lastRun = s.last_run_at ? _timeAgo(s.last_run_at) : '-';
      var statusBadge = s.status === 'active'
        ? '<span class="sc-run-status success">Active</span>'
        : '<span class="sc-run-status pending">Paused</span>';
      return '<tr>'
        + '<td>' + _esc(s.name) + '</td>'
        + '<td>' + statusBadge + '</td>'
        + '<td>' + _esc('every ' + (s.interval_seconds || 0) + 's') + '</td>'
        + '<td>' + nextRun + '</td>'
        + '<td>' + lastRun + '</td>'
        + '<td><button class="sc-btn-sm secondary" onclick="scToggleSchedule(\'' + s.id + '\',\'' + (s.status === 'active' ? 'paused' : 'active') + '\')">' + (s.status === 'active' ? 'Pause' : 'Resume') + '</button></td>'
      + '</tr>';
    }).join('');
    panel.innerHTML = '<table class="sc-run-table"><thead><tr>'
      + '<th>Schedule</th><th>Status</th><th>Rule</th><th>Next</th><th>Last</th><th>Action</th>'
      + '</tr></thead><tbody>' + rows + '</tbody></table>';
  }

  // ── Runs ──────────────────────────────────────────────────────────
  function _renderRunTable() {
    var panel = document.getElementById('sc-panel-runs');
    if (!panel) return;
    if (_runs.length === 0) {
      panel.innerHTML = '<div class="sc-empty">'
        + '<div class="sc-empty-icon">📊</div>'
        + '<div class="sc-empty-title">暂无执行记录</div>'
        + '<div class="sc-empty-desc">执行任务后，运行记录将在此显示</div>'
        + '</div>';
      return;
    }
    var rows = _runs.map(function (r) {
      var statusCls = r.status || 'pending';
      var source = (r.params && r.params.execution_source) || r.execution_source || r.execution_type || '-';
      var duration = r.duration_ms != null
        ? r.duration_ms + 'ms'
        : ((r.started_at && r.finished_at)
          ? ((new Date(r.finished_at) - new Date(r.started_at)) / 1000).toFixed(1) + 's'
          : '-');
      return '<tr>'
        + '<td>' + _esc(r.task_name || r.task_id) + '</td>'
        + '<td><span class="sc-run-status ' + statusCls + '">' + _statusText(r.status) + '</span></td>'
        + '<td>' + _esc(r.execution_mode || '-') + '</td>'
        + '<td>' + _esc(_sourceLabel(source)) + '</td>'
        + '<td>' + duration + '</td>'
        + '<td>' + (r.exit_code != null ? r.exit_code : '-') + '</td>'
        + '<td>' + _timeAgo(r.created_at) + '</td>'
        + '<td><button class="sc-btn-sm secondary" onclick="scViewRunDetail(\'' + r.id + '\')">查看</button></td>'
      + '</tr>';
    }).join('');
    panel.innerHTML = '<table class="sc-run-table"><thead><tr>'
      + '<th>任务</th><th>状态</th><th>触发</th><th>来源</th><th>耗时</th><th>退出码</th><th>时间</th><th>操作</th>'
      + '</tr></thead><tbody>' + rows + '</tbody></table>';
  }

  // ── 脚本库 ──────────────────────────────────────────────────────────
  function _renderScriptLibrary() {
    var panel = document.getElementById('sc-panel-scripts');
    if (!panel) return;
    var scripts = _tasks.filter(function (t) { return t.script_content; });
    if (scripts.length === 0) {
      panel.innerHTML = '<div class="sc-empty">'
        + '<div class="sc-empty-icon">📁</div>'
        + '<div class="sc-empty-title">暂无脚本</div>'
        + '<div class="sc-empty-desc">创建任务时编写脚本，会自动收录到脚本库</div>'
        + '</div>';
      return;
    }
    panel.innerHTML = scripts.map(function (t) {
      var preview = (t.script_content || '').substring(0, 200);
      return '<div class="sc-task-card">'
        + '<div class="sc-task-header">'
        + '  <span class="sc-task-name">' + _esc(t.name) + '</span>'
        + '  <span class="sc-tag ' + (t.runtime || 'shell') + '">' + (t.runtime || 'shell').toUpperCase() + '</span>'
        + '</div>'
        + '<pre style="background:var(--bg);border:1px solid var(--ln);border-radius:6px;padding:10px;font-size:11px;line-height:1.6;color:var(--tx2);max-height:120px;overflow:auto;margin:0 0 8px 0;white-space:pre-wrap">' + _esc(preview) + '</pre>'
        + '<div class="sc-task-actions">'
        + '  <button class="sc-btn-sm primary" onclick="scOpenWizard(_getTaskById(\'' + t.id + '\'))">编辑</button>'
        + '  <button class="sc-btn-sm secondary" onclick="scCopyScript(\'' + t.id + '\')">复制脚本</button>'
        + '</div>'
      + '</div>';
    }).join('');
  }

  // ── 操作函数 ──────────────────────────────────────────────────────────
  window.scRunTask = async function (taskId) {
    try {
      var task = _tasks.find(function (t) { return String(t.id) === String(taskId); });
      if (task) {
        var preflightReady = await _preflightToolPackageRun(task);
        if (!preflightReady) return;
      }
      var result = await safePost('/tasks/definitions/' + taskId + '/run', {}, 650000);
      if (result && result.ok) {
        if (typeof toast === 'function') toast('任务已触发执行', 'success');
        await scLoadTasks();
        if (result.run && result.run.id) setTimeout(function () { scViewRunDetail(result.run.id); }, 80);
      }
    } catch (e) { alert('执行失败: ' + e.message); }
  };

  window.scPreflightTask = async function (taskId) {
    var task = _tasks.find(function (t) { return String(t.id) === String(taskId); });
    if (!task) {
      if (typeof toast === 'function') toast('未找到任务定义', 'warn');
      return;
    }
    if (task.execution_source !== 'tool_package' || (task.execution_mode || task.target_type) !== 'pod') {
      if (typeof toast === 'function') toast('该任务不需要工具包 Pod 分发预检', 'info');
      return;
    }
    await _preflightToolPackageRun(task);
  };

  window.scEditTask = async function (taskId) {
    var task = _tasks.find(function (t) { return String(t.id) === String(taskId); });
    if (!task) return;
    try {
      var detail = await safeGet('/tasks/definitions/' + encodeURIComponent(taskId), {});
      if (detail && detail.task) {
        task = _normalizeTaskDefinition(detail.task);
      }
    } catch (e) {
      if (typeof toast === 'function') toast('任务详情加载失败，使用列表快照编辑：' + e.message, 'warn');
    }
    var taskSchedule = _schedules.find(function (s) {
      return String(s.task_id) === String(task.id) && s.status === 'active';
    }) || _schedules.find(function (s) {
      return String(s.task_id) === String(task.id);
    });
    var editTask = Object.assign({}, task);
    if (taskSchedule) {
      editTask.schedule_id = taskSchedule.id;
      editTask.schedule_type = taskSchedule.status === 'active' ? 'interval' : 'none';
      editTask.interval_seconds = taskSchedule.interval_seconds || 3600;
    } else {
      editTask.schedule_type = 'none';
    }
    scOpenWizard(editTask);
  };

  window.scDeleteTask = async function (taskId) {
    if (!confirm('确定要删除此任务？')) return;
    try {
      await safeDelete('/tasks/definitions/' + taskId);
      if (typeof toast === 'function') toast('任务已删除', 'success');
      await scLoadTasks();
    } catch (e) { alert('删除失败: ' + e.message); }
  };

  window.scViewRuns = async function (taskId) {
    try {
      var data = await safeGet('/tasks/runs', { limit: 100 });
      _runs = (data.runs || []).filter(function (run) { return String(run.task_id) === String(taskId); });
    } catch (e) { _runs = []; }
    scSwitchPanel('runs');
  };

  window.scToggleSchedule = async function (scheduleId, status) {
    try {
      await safePut('/tasks/schedules/' + scheduleId, { status: status });
      await scLoadTasks();
      if (_activePanel === 'schedules') _renderScheduleList();
    } catch (e) { alert('操作失败: ' + e.message); }
  };

  function _closeRunDetail(overlay) {
    if (!overlay) return;
    if (overlay._escapeListener) document.removeEventListener('keydown', overlay._escapeListener);
    overlay.remove();
    if (_runDetailOverlay === overlay) _runDetailOverlay = null;
  }

  window.scCloseRunDetail = function () {
    _closeRunDetail(_runDetailOverlay);
  };

  function _runDetailHeader(runId) {
    return '<div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:16px">'
      + '<div><h3 style="font-size:14px;color:var(--tx);margin:0">运行详情</h3>'
      + '<div style="font-size:11px;color:var(--tx3)">Run: ' + _esc(runId) + '</div></div>'
      + '<button type="button" class="sc-btn-sm secondary" data-close-run-detail>关闭</button>'
      + '</div>';
  }

  function _renderRunDetailBody(overlay, runId, body, busy) {
    overlay.innerHTML = '<div class="sc-run-detail" role="dialog" aria-modal="true" aria-label="运行详情" aria-busy="'
      + (busy ? 'true' : 'false') + '">' + _runDetailHeader(runId) + body + '</div>';
    var close = overlay.querySelector('[data-close-run-detail]');
    close.onclick = function () { _closeRunDetail(overlay); };
    close.focus();
  }

  window.scViewRunDetail = async function (runId, isCurrent) {
    if (runId == null || String(runId) === '' || (isCurrent && !isCurrent())) return;
    var detailRunId = String(runId);
    // A single owned dialog is opened immediately, so closing or selecting
    // another run invalidates every outstanding response for the old run.
    window.scCloseRunDetail();
    var overlay = document.createElement('div');
    overlay.className = 'sc-run-detail-overlay';
    overlay.dataset.runId = detailRunId;
    _runDetailOverlay = overlay;
    overlay.onclick = function (e) { if (e.target === overlay) _closeRunDetail(overlay); };
    overlay._escapeListener = function (e) { if (e.key === 'Escape') _closeRunDetail(overlay); };
    document.addEventListener('keydown', overlay._escapeListener);
    document.body.appendChild(overlay);
    _renderRunDetailBody(overlay, detailRunId, '<div role="status">正在加载运行详情与产物…</div>', true);
    function current() {
      if (_runDetailOverlay !== overlay || !overlay.isConnected) return false;
      if (isCurrent && !isCurrent()) {
        _closeRunDetail(overlay);
        return false;
      }
      return true;
    }
    try {
      var data = await safeGet('/tasks/runs/' + encodeURIComponent(detailRunId) + '/logs', {});
      if (!current()) return;
      var run = data && data.run;
      if (!run) throw new Error('运行记录不存在或无权查看');
      if (String(run.id || run.run_id || run.execution_id || '') !== detailRunId) {
        throw new Error('运行记录与所选 Run 不匹配');
      }
      var artifactError = '';
      var artifacts = [];
      try {
        var artifactData = await safeGet('/tasks/runs/' + encodeURIComponent(detailRunId) + '/artifacts', {});
        if (!current()) return;
        if (!artifactData || artifactData.ok !== true || String(artifactData.run_id || '') !== detailRunId ||
            !Array.isArray(artifactData.artifacts)) {
          throw new Error('产物清单与所选 Run 不匹配');
        }
        artifacts = artifactData.artifacts;
      } catch (artifactFetchError) {
        if (!current()) return;
        // Embedded snapshots are not proof that a file is still accessible.
        artifactError = artifactFetchError.message || '产物清单加载失败';
      }
      if (!current()) return;
      var source = (run.params && run.params.execution_source) || run.execution_source || run.execution_type || '-';
      var snapshot = run.source_snapshot || run.capability_snapshot || {};
      var errorText = run.error || run.error_message || '';
      var distributionGuide = _buildDistributionGuide(run, source, snapshot, errorText);
      var sourceGuide = _buildSourceGuide(run, source, snapshot);
      var promotionGuide = _buildPromotionGuide(run, source, snapshot);
      var statusClass = ['success', 'failed', 'running', 'pending', 'cancelled'].includes(run.status) ? run.status : '';
      _renderRunDetailBody(overlay, detailRunId,
        '<div style="display:grid;grid-template-columns:1fr 1fr;gap:8px;margin-bottom:16px;font-size:12px">'
        + '  <div><span style="color:var(--tx3)">任务:</span> ' + _esc(run.task_name || run.task_id) + '</div>'
        + '  <div><span style="color:var(--tx3)">状态:</span> <span class="sc-run-status ' + statusClass + '">' + _esc(_statusText(run.status)) + '</span></div>'
        + '  <div><span style="color:var(--tx3)">触发:</span> ' + _esc(run.execution_mode || '-') + '</div>'
        + '  <div><span style="color:var(--tx3)">来源:</span> ' + _esc(_sourceLabel(source)) + '</div>'
        + '  <div><span style="color:var(--tx3)">退出码:</span> ' + _esc(run.exit_code != null ? run.exit_code : '-') + '</div>'
        + '  <div><span style="color:var(--tx3)">工具:</span> ' + _esc(snapshot.name || snapshot.label || '-') + '</div>'
        + '</div>'
        + _renderSourceGuide(sourceGuide)
        + _renderRunParameterSnapshot(run, source)
        + _renderDistributionGuide(distributionGuide)
        + _renderArtifactsGuide(detailRunId, artifacts, artifactError)
        + _renderPromotionGuide(promotionGuide)
        + (run.stdout ? '<div style="margin-bottom:12px"><div style="font-size:11px;color:var(--tx3);margin-bottom:4px">STDOUT</div><pre>' + _esc(run.stdout) + '</pre></div>' : '')
        + (run.stderr ? '<div style="margin-bottom:12px"><div style="font-size:11px;color:var(--tx3);margin-bottom:4px">STDERR</div><pre style="border-color:var(--err)">' + _esc(run.stderr) + '</pre></div>' : '')
        + (errorText ? '<div style="margin-bottom:12px"><div style="font-size:11px;color:var(--err);margin-bottom:4px">ERROR</div><pre style="border-color:var(--err)">' + _esc(errorText) + '</pre></div>' : ''), false);
    } catch (e) {
      if (current()) _renderRunDetailBody(overlay, detailRunId,
        '<div role="alert">加载失败: ' + _esc(e.message) + '</div>', false);
    }
  };

  window.scOpenToolDistribution = function (runId) {
    var guide = _distributionGuides[String(runId)];
    if (!guide) {
      if (typeof toast === 'function') toast('未找到工具分发上下文', 'warn');
      return;
    }
    window.scCloseRunDetail();
    var renderPromise = null;
    if (typeof showToolbox === 'function') {
      showToolbox();
    } else if (typeof switchTasksTab === 'function') {
      switchTasksTab('toolchain-center');
      if (typeof renderToolbox === 'function') {
        renderPromise = renderToolbox();
      }
    } else if (typeof navigateTo === 'function') {
      navigateTo('toolchain-center');
    }
    Promise.resolve(renderPromise).catch(function () {}).then(function () { setTimeout(function () {
      if (typeof openDistributeModal === 'function') {
        openDistributeModal(guide.tool_package_id, 'binary', guide.install_path, guide.target);
      } else if (typeof toast === 'function') {
        toast('请打开工具箱后手动分发工具包', 'info');
      }
    }, 180); });
  };

  window.scOpenSourceDetail = function (runId) {
    var guide = _sourceGuides[String(runId)];
    if (!guide) {
      if (typeof toast === 'function') toast('未找到任务来源上下文', 'warn');
      return;
    }
    if (guide.source === 'tool_package') {
      window.scCloseRunDetail();
      var renderPromise = null;
      if (typeof showToolbox === 'function') {
        showToolbox();
      } else if (typeof switchTasksTab === 'function') {
        switchTasksTab('toolchain-center');
      } else if (typeof navigateTo === 'function') {
        navigateTo('toolchain-center');
      }
      if (typeof renderToolbox === 'function') {
        renderPromise = renderToolbox();
      }
      Promise.resolve(renderPromise).catch(function () {}).then(function () {
        setTimeout(function () {
          if (typeof openToolUsageModal === 'function') {
            openToolUsageModal(guide.source_id, 'binary');
          } else if (typeof toast === 'function') {
            toast('请打开工具箱后手动查看工具详情', 'info');
          }
        }, 180);
      });
      return;
    }
    if (guide.source === 'diagnosis_capability') {
      _openCapabilityDetailModal(guide);
      return;
    }
    _openSourceSnapshotModal(guide);
  };

  window.scOpenPromoteRunCase = function (runId) {
    var guide = _promotionGuides[String(runId)];
    if (!guide) {
      if (typeof toast === 'function') toast('未找到可沉淀的运行上下文', 'warn');
      return;
    }
    _openPromoteRunModal(guide);
  };

  window.scSubmitPromoteRunCase = async function (runId) {
    var guide = _promotionGuides[String(runId)];
    if (!guide) return;
    var modal = document.getElementById('scPromoteCaseModal');
    if (!modal) return;
    var title = (modal.querySelector('#scPromoteTitle') || {}).value || '';
    var conclusion = (modal.querySelector('#scPromoteConclusion') || {}).value || '';
    var tags = (modal.querySelector('#scPromoteTags') || {}).value || '';
    var serviceName = (modal.querySelector('#scPromoteService') || {}).value || '';
    var writeMemory = !!((modal.querySelector('#scPromoteMemory') || {}).checked);
    if (!title.trim()) {
      if (typeof toast === 'function') toast('请填写案例标题', 'warn');
      return;
    }
    try {
      var result = await safePost('/tasks/runs/' + encodeURIComponent(runId) + '/promote-case', {
        title: title.trim(),
        conclusion: conclusion.trim(),
        tags: tags,
        service_name: serviceName.trim(),
        cluster_name: guide.cluster_name || '',
        namespace: guide.namespace || '',
        write_memory_candidate: writeMemory,
        evidence_run_ids_json: [runId],
      });
      var message = '已沉淀为案例 #' + result.diagnosis_case_id;
      if (result.memory_path) message += '，候选记忆：' + result.memory_path;
      if (typeof toast === 'function') toast(message, 'success');
      modal.remove();
    } catch (e) {
      if (typeof toast === 'function') toast('沉淀失败：' + e.message, 'err');
      else alert('沉淀失败：' + e.message);
    }
  };

  window.scCopyScript = function (taskId) {
    var task = _tasks.find(function (t) { return String(t.id) === String(taskId); });
    if (task && task.script_content) {
      _copyTextToClipboard(task.script_content, '脚本已复制');
    }
  };

  window.scCopyRunCommand = function (commandKey) {
    var command = _runCommandSnippets[String(commandKey)] || '';
    if (!command) {
      if (typeof toast === 'function') toast('未找到可复制命令', 'warn');
      return;
    }
    _copyTextToClipboard(command, '渲染后命令已复制');
  };

  window._getTaskById = function (id) {
    return _tasks.find(function (t) { return String(t.id) === String(id); });
  };

  // ── 工具函数 ──────────────────────────────────────────────────────────
  async function _preflightToolPackageRun(task) {
    task = task || {};
    if (task.execution_source !== 'tool_package') return true;
    if ((task.execution_mode || task.target_type) !== 'pod') return true;

    var guide = _buildTaskDistributionGuide(task, '运行前需要确认工具包已分发到目标 Pod');
    if (!guide || !guide.tool_package_id) return true;

    try {
      if (typeof toast === 'function') toast('正在执行任务预检...', 'info');
      var result = await safeGet(
        '/tasks/definitions/' + encodeURIComponent(task.id) + '/preflight',
        {}
      );
      if (result && result.can_run) {
        _rememberTaskPreflightResult(task, {
          can_run: true,
          status: result.status || 'ready',
          message: result.message || '工具包已分发，可执行',
          target: result.target || (guide && guide.target) || {},
        }, guide);
        if (typeof toast === 'function') toast(result.message || '预检通过，开始执行任务', 'success');
        return true;
      }
      guide.reason = (result && result.message) || '任务预检未通过';
      guide.status = (result && result.status) || 'missing';
      if (result && result.install_path) guide.install_path = result.install_path;
      if (result && result.target) {
        guide.target = {
          cluster: result.target.cluster_name || result.target.cluster || guide.target.cluster,
          namespace: result.target.namespace || guide.target.namespace,
          pod: result.target.pod_name || result.target.pod || guide.target.pod,
          container: result.target.container || guide.target.container || '',
        };
      }
      if (result && result.distribution && result.distribution.expected_sha256) {
        guide.sha256 = result.distribution.expected_sha256;
      }
      _distributionGuides[String(guide.run_id)] = guide;
      _rememberTaskPreflightResult(task, {
        can_run: false,
        status: guide.status,
        message: guide.reason,
        target: guide.target,
      }, guide);
      _showRunPreflightBlocked(guide);
      return false;
    } catch (e) {
      guide.reason = e.message || '分发状态检查失败';
      guide.status = 'failed';
      _distributionGuides[String(guide.run_id)] = guide;
      _rememberTaskPreflightResult(task, {
        can_run: false,
        status: 'failed',
        message: guide.reason,
        target: guide.target,
      }, guide);
      _showRunPreflightBlocked(guide);
      return false;
    }
  }

  function _rememberTaskPreflightResult(task, result, guide) {
    task = task || {};
    if (!task.id) return;
    result = result || {};
    _taskPreflightResults[String(task.id)] = {
      task_id: task.id,
      can_run: !!result.can_run,
      status: result.status || (result.can_run ? 'ready' : 'failed'),
      title: result.title || '',
      message: result.message || '',
      target: result.target || {},
      guide_key: guide && guide.run_id ? String(guide.run_id) : '',
      checked_at: new Date().toISOString(),
    };
    if (_activePanel === 'tasks') _renderTaskCards();
  }

  function _preflightStatusClass(status) {
    status = String(status || '').toLowerCase();
    if (status === 'ready' || status === 'success') return 'ready';
    if (status === 'sha256_mismatch') return 'sha256_mismatch';
    if (status === 'missing' || status === 'not_distributed') return 'missing';
    if (status === 'unauthorized' || status === 'forbidden') return 'unauthorized';
    if (status === 'invalid') return 'invalid';
    return 'failed';
  }

  function _preflightStatusTitle(status, canRun) {
    if (canRun || status === 'ready') return '工具包已分发，可执行';
    var m = {
      missing: '工具包未分发，去工具箱分发',
      sha256_mismatch: 'sha256 不一致，需重新分发',
      unauthorized: '无权限访问目标 Namespace',
      invalid: '任务配置不完整',
      failed: '预检失败，需排查工具分发',
    };
    return m[status] || '任务预检未通过';
  }

  function _buildTaskDistributionGuide(task, reason) {
    task = task || {};
    var snapshot = task.source_snapshot || {};
    var params = task.params || {};
    var target = task.target_config || task.target || {};
    var toolPackageId = task.tool_package_id || params.tool_package_id || snapshot.tool_package_id || snapshot.id;
    if (!toolPackageId) return null;
    var guideKey = 'task-' + String(task.id || toolPackageId);
    var guide = {
      run_id: guideKey,
      task_id: task.id,
      tool_package_id: toolPackageId,
      tool_name: snapshot.name || snapshot.label || task.source_label || ('Tool #' + toolPackageId),
      install_path: snapshot.install_path || params.install_path || target.install_path || '/tmp/arthas/arthas-boot.jar',
      sha256: snapshot.sha256 || params.sha256 || '',
      target: {
        cluster: target.cluster_name || target.cluster || '',
        namespace: target.namespace || 'default',
        pod: target.pod_name || target.pod || '',
        container: target.container || '',
      },
      reason: reason || '',
    };
    _distributionGuides[String(guideKey)] = guide;
    return guide;
  }

  function _showRunPreflightBlocked(guide) {
    guide = guide || {};
    var target = guide.target || {};
    var targetText = [
      target.cluster || '-',
      target.namespace || 'default',
      target.pod || '-',
      target.container || '默认容器',
    ].join(' / ');
    var text = '工具包未就绪，任务尚未真正开始执行，也不会创建失败 run。'
      + '\n\n工具：' + (guide.tool_name || '-')
      + '\n目标：' + targetText
      + '\n安装路径：' + (guide.install_path || '-')
      + '\n原因：' + (guide.reason || '-')
      + '\n\n是否现在打开工具箱分发？';
    if (confirm(text)) {
      scOpenToolDistribution(guide.run_id);
    } else if (typeof toast === 'function') {
      toast('已取消执行：请先完成工具包分发', 'warn');
    }
  }

  function _esc(s) {
    if (s == null) return '';
    var d = document.createElement('div');
    d.textContent = String(s);
    return d.innerHTML;
  }
  function _escAttr(s) {
    return _esc(s).replace(/'/g, '&#39;').replace(/"/g, '&quot;');
  }
  function _copyTextToClipboard(text, successMessage) {
    text = String(text || '');
    if (!text) return;
    if (navigator.clipboard && navigator.clipboard.writeText) {
      navigator.clipboard.writeText(text).then(function () {
        if (typeof toast === 'function') toast(successMessage || '已复制', 'success');
      }).catch(function () {
        _copyTextFallback(text, successMessage);
      });
      return;
    }
    _copyTextFallback(text, successMessage);
  }
  function _copyTextFallback(text, successMessage) {
    var textarea = document.createElement('textarea');
    textarea.value = text;
    textarea.setAttribute('readonly', 'readonly');
    textarea.style.position = 'fixed';
    textarea.style.opacity = '0';
    document.body.appendChild(textarea);
    textarea.select();
    try {
      document.execCommand('copy');
      if (typeof toast === 'function') toast(successMessage || '已复制', 'success');
    } finally {
      textarea.remove();
    }
  }
  function _buildDistributionGuide(run, source, snapshot, errorText) {
    run = run || {};
    snapshot = snapshot || {};
    var message = String(errorText || run.stderr || '').trim();
    var isDistributionFailure = source === 'tool_package'
      && run.status === 'failed'
      && (message.indexOf('工具包尚未分发到目标 Pod') >= 0 || message.indexOf('sha256 不一致') >= 0);
    if (!isDistributionFailure) return null;

    var params = run.params || {};
    var target = run.target || {};
    var toolPackageId = params.tool_package_id || snapshot.tool_package_id || snapshot.id || run.tool_package_id;
    if (!toolPackageId) return null;
    var guide = {
      run_id: run.id || run.run_id,
      tool_package_id: toolPackageId,
      tool_name: snapshot.name || snapshot.label || ('Tool #' + toolPackageId),
      install_path: snapshot.install_path || params.install_path || target.install_path || '/tmp/arthas/arthas-boot.jar',
      target: {
        cluster: target.cluster_name || target.cluster || '',
        namespace: target.namespace || 'default',
        pod: target.pod_name || target.pod || '',
        container: target.container || '',
      },
      reason: message,
    };
    _distributionGuides[String(guide.run_id)] = guide;
    return guide;
  }
  function _buildSourceGuide(run, source, snapshot) {
    run = run || {};
    snapshot = snapshot || {};
    var params = run.params || {};
    var sourceId = null;
    if (source === 'tool_package') {
      sourceId = params.tool_package_id || snapshot.tool_package_id || snapshot.id || run.tool_package_id;
    } else if (source === 'diagnosis_capability') {
      sourceId = params.capability_id || snapshot.capability_id || snapshot.id || run.capability_id;
    } else if (source === 'script_template') {
      sourceId = params.template_id || snapshot.template_id || snapshot.id || run.template_id;
    }
    var guide = {
      run_id: run.id || run.run_id,
      source: source,
      source_id: sourceId,
      name: snapshot.name || snapshot.label || run.capability_name || _sourceLabel(source),
      snapshot: snapshot,
    };
    if (guide.run_id) _sourceGuides[String(guide.run_id)] = guide;
    return guide;
  }
  function _buildPromotionGuide(run, source, snapshot) {
    run = run || {};
    snapshot = snapshot || {};
    if (run.status !== 'success') return null;
    var target = run.target || {};
    var params = run.params || {};
    var runId = run.id || run.run_id;
    if (!runId) return null;
    var sourceName = snapshot.name || snapshot.label || run.task_name || _sourceLabel(source);
    var guide = {
      run_id: runId,
      title: sourceName + ' 诊断案例',
      conclusion: _defaultPromotionConclusion(run),
      source: source,
      source_name: sourceName,
      cluster_name: target.cluster_name || params.cluster_name || '',
      namespace: target.namespace || params.namespace || 'default',
      service_name: target.service_name || params.service_name || '',
    };
    _promotionGuides[String(runId)] = guide;
    return guide;
  }
  function _renderArtifactsGuide(runId, artifacts, errorText) {
    artifacts = Array.isArray(artifacts) ? artifacts : [];
    var body = '';
    if (errorText) {
      body = '<div class="sc-artifacts-empty">当前产物状态未知，请重新打开运行详情重试；未提供下载。</div>';
    } else if (artifacts.length) {
      body = '<div class="sc-artifacts-list">'
        + artifacts.map(function (artifact) { return _renderArtifactItem(runId, artifact); }).join('')
        + '</div>';
    } else {
      body = '<div class="sc-artifacts-empty">暂无运行产物。工具需要把报告、JSON、HTML 或压缩包写入 <code>TASK_OUTPUT_DIR</code>。</div>';
    }
    return '<div class="sc-artifacts-card" aria-label="运行产物下载">'
      + '<div class="sc-artifacts-head">'
      + '<div>'
      + '<div class="sc-artifacts-title">运行产物</div>'
      + '<div class="sc-artifacts-subtitle">归属当前 run，可作为报告、案例和服务记忆证据。</div>'
      + '</div>'
      + '<span class="sc-artifacts-count">' + (errorText ? '—' : artifacts.length + ' 个文件') + '</span>'
      + '</div>'
      + (errorText ? '<div class="sc-artifacts-error">产物清单刷新失败：' + _esc(errorText) + '</div>' : '')
      + body
      + '</div>';
  }
  function _renderArtifactItem(runId, artifact) {
    artifact = artifact || {};
    var name = artifact.name || artifact.relative_path || 'artifact';
    var href = _artifactDownloadHref(runId, artifact);
    var meta = [];
    if (artifact.size != null) meta.push(_formatBytes(artifact.size));
    if (artifact.content_type) meta.push(artifact.content_type);
    if (artifact.pod_path) meta.push('Pod: ' + artifact.pod_path);
    return '<div class="sc-artifact-item">'
      + '<div class="sc-artifact-main">'
      + '<div class="sc-artifact-name" title="' + _escAttr(name) + '">' + _esc(name) + '</div>'
      + '<div class="sc-artifact-meta">' + _esc(meta.join(' · ') || '本地归档') + '</div>'
      + (artifact.sha256 ? '<div class="sc-artifact-sha">sha256: ' + _esc(_compactText(artifact.sha256, 28)) + '</div>' : '')
      + '</div>'
      + (href
        ? '<a class="sc-btn-sm primary sc-artifact-download" href="' + _escAttr(href) + '" download>下载产物</a>'
        : '<button class="sc-btn-sm secondary" disabled>不可下载</button>')
      + '</div>';
  }
  function _artifactDownloadHref(runId, artifact) {
    var id = String((artifact || {}).id || '');
    if (!/^[A-Za-z0-9_-]+$/.test(String(runId)) || !/^[A-Za-z0-9_-]+$/.test(id)) return '';
    var expected = '/api/tasks/runs/' + encodeURIComponent(runId) + '/artifacts/' + encodeURIComponent(id) + '/download';
    var url = String((artifact || {}).download_url || '').trim();
    return !url || url === expected ? expected : '';
  }
  function _formatBytes(value) {
    var bytes = Number(value || 0);
    if (!isFinite(bytes) || bytes < 0) return '-';
    if (bytes < 1024) return bytes + ' B';
    var units = ['KB', 'MB', 'GB'];
    var size = bytes / 1024;
    for (var i = 0; i < units.length; i++) {
      if (size < 1024 || i === units.length - 1) {
        return (size >= 10 ? size.toFixed(1) : size.toFixed(2)).replace(/\.0+$/, '') + ' ' + units[i];
      }
      size = size / 1024;
    }
    return bytes + ' B';
  }
  function _defaultPromotionConclusion(run) {
    var result = run.result || {};
    var text = run.stdout || result.stdout || run.error || '';
    text = String(text || '').trim();
    if (!text) return '该任务已成功执行，建议人工补充根因、处置动作和适用边界。';
    return text.length > 260 ? text.slice(0, 260) + '…' : text;
  }
  function _renderPromotionGuide(guide) {
    if (!guide) return '';
    return '<div class="sc-promotion-guide" style="margin-bottom:12px;padding:12px;border:1px solid var(--ln);border-radius:10px;background:var(--ok-soft)">'
      + '<div style="display:flex;justify-content:space-between;gap:12px;align-items:flex-start">'
      + '<div>'
      + '<div style="font-size:12px;font-weight:700;color:var(--ok);margin-bottom:4px">结果闭环 · 沉淀为案例/记忆</div>'
      + '<div style="font-size:11px;color:var(--tx2);line-height:1.6">成功 run 可转为 diagnosis_cases 草稿，并以 evidence_run_ids_json 引用当前 run。</div>'
      + '<div style="font-size:11px;color:var(--tx3);line-height:1.6">如填写 service_name，可同步追加到 data/memory/.../CANDIDATES.md 等待审核。</div>'
      + '</div>'
      + '<button class="sc-btn-sm primary" onclick="scOpenPromoteRunCase(\'' + _esc(String(guide.run_id)) + '\')">沉淀为案例/记忆</button>'
      + '</div>'
      + '</div>';
  }
  function _renderSourceGuide(guide) {
    if (!guide || !guide.source || guide.source === 'inline_script') return '';
    var actionLabel = guide.source === 'tool_package'
      ? '查看工具详情'
      : guide.source === 'diagnosis_capability'
        ? '查看能力详情'
        : '查看来源快照';
    var desc = guide.source === 'tool_package'
      ? '该任务来源于工具箱工具，点击后会进入工具箱并打开对应工具的使用方法、制品和分发入口。'
      : guide.source === 'diagnosis_capability'
        ? '该任务引用诊断能力，点击后查看能力分类、层级、风险和参数 Schema。'
        : '该任务来源于脚本模板，点击后查看创建任务时固化的来源快照。';
    var disabled = !guide.source_id && guide.source !== 'script_template';
    return '<div class="sc-source-guide" style="margin-bottom:12px;padding:12px;border:1px solid var(--ln);border-radius:10px;background:var(--soft-bg)">'
      + '<div style="display:flex;justify-content:space-between;gap:12px;align-items:flex-start">'
      + '<div>'
      + '<div style="font-size:12px;font-weight:700;color:var(--a);margin-bottom:4px">来源闭环 · ' + _esc(_sourceLabel(guide.source)) + '</div>'
      + '<div style="font-size:11px;color:var(--tx2);line-height:1.6">工具/能力：' + _esc(guide.name || '-') + (guide.source_id ? ' · ID：' + _esc(guide.source_id) : '') + '</div>'
      + '<div style="font-size:11px;color:var(--tx3);line-height:1.6">' + _esc(desc) + '</div>'
      + '</div>'
      + '<button class="sc-btn-sm primary" ' + (disabled ? 'disabled ' : '') + 'onclick="scOpenSourceDetail(\'' + _esc(String(guide.run_id)) + '\')">' + actionLabel + '</button>'
      + '</div>'
      + '</div>';
  }
  function _renderRunParameterSnapshot(run, source) {
    run = run || {};
    var params = run.params || {};
    var snapshot = run.source_snapshot || run.capability_snapshot || {};
    var toolParams = run.tool_params || params.tool_params || {};
    var hasToolParams = toolParams && Object.keys(toolParams).length > 0;
    var launchCommand = snapshot.launch_command || '';
    var renderedCommand = run.rendered_tool_command || params.rendered_tool_command || '';
    if (!hasToolParams && !launchCommand && !renderedCommand) return '';
    var runId = run.id || run.run_id || run.execution_id || 'run';
    var commandKey = 'rendered-' + String(runId).replace(/[^A-Za-z0-9_-]/g, '_');
    if (renderedCommand) _runCommandSnippets[commandKey] = renderedCommand;
    var paramsBlock = hasToolParams
      ? '<pre style="margin:8px 0 0;max-height:160px;overflow:auto">' + _esc(JSON.stringify(toolParams, null, 2)) + '</pre>'
      : '<div style="font-size:11px;color:var(--tx3);margin-top:6px">该 run 未记录工具参数，可能使用工具默认值。</div>';
    return '<div class="sc-run-param-snapshot" style="margin-bottom:12px;padding:12px;border:1px solid var(--ln);border-radius:10px;background:var(--bg2)">'
      + '<div style="font-size:12px;font-weight:700;color:var(--tx);margin-bottom:4px">参数快照 · ' + _esc(_sourceLabel(source)) + '</div>'
      + (renderedCommand ? '<div style="display:flex;align-items:flex-start;justify-content:space-between;gap:10px;font-size:11px;color:var(--tx2);line-height:1.6"><div style="min-width:0">渲染后命令：<code>' + _esc(renderedCommand) + '</code></div><button class="sc-btn-sm secondary" aria-label="复制渲染后命令" onclick="scCopyRunCommand(\'' + _esc(commandKey) + '\')">复制命令</button></div>' : '')
      + (launchCommand ? '<div style="font-size:11px;color:var(--tx3);line-height:1.6">入口模板：<code>' + _esc(launchCommand) + '</code></div>' : '')
      + '<div style="font-size:11px;color:var(--tx3);line-height:1.6">来自 `task_logs.params_json.tool_params`，用于复盘本次工具执行。</div>'
      + paramsBlock
      + '</div>';
  }
  function _renderDistributionGuide(guide) {
    if (!guide) return '';
    var targetText = [
      guide.target.cluster || '-',
      guide.target.namespace || 'default',
      guide.target.pod || '-',
      guide.target.container || '默认容器',
    ].join(' / ');
    return '<div class="sc-distribution-guide" style="margin-bottom:12px;padding:12px;border:1px solid var(--ln);border-radius:10px;background:var(--warn-soft)">'
      + '<div style="display:flex;justify-content:space-between;gap:12px;align-items:flex-start">'
      + '<div>'
      + '<div style="font-size:12px;font-weight:700;color:var(--warn);margin-bottom:4px">工具包需要先完成 Pod 分发</div>'
      + '<div style="font-size:11px;color:var(--tx2);line-height:1.6">工具：' + _esc(guide.tool_name) + ' · 目标：' + _esc(targetText) + '</div>'
      + '<div style="font-size:11px;color:var(--tx3);line-height:1.6">安装路径：' + _esc(guide.install_path) + '</div>'
      + '</div>'
      + '<button class="sc-btn-sm primary" onclick="scOpenToolDistribution(\'' + _esc(String(guide.run_id)) + '\')">去工具箱分发</button>'
      + '</div>'
      + '</div>';
  }
  async function _openCapabilityDetailModal(guide) {
    var capability = null;
    try {
      var data = await safeGet('/tasks/capabilities/' + guide.source_id, {});
      capability = data.capability || null;
    } catch (e) {
      capability = guide.snapshot || {};
      capability._load_error = e.message || '加载能力详情失败';
    }
    capability = capability || guide.snapshot || {};
    var schema = _parseMaybeJson(
      capability.parameters_schema || capability.params_schema || capability.param_schema || capability.schema,
      {}
    );
    var body = '<div style="display:grid;gap:12px;font-size:12px">'
      + (capability._load_error ? '<div style="padding:8px;border:1px solid var(--ln);border-radius:8px;color:var(--err);background:var(--err-soft)">接口读取失败，以下展示任务创建时的来源快照：' + _esc(capability._load_error) + '</div>' : '')
      + '<div style="display:grid;grid-template-columns:92px 1fr;gap:8px">'
      + '<span style="color:var(--tx3)">能力名称</span><strong>' + _esc(capability.name || guide.name || '-') + '</strong>'
      + '<span style="color:var(--tx3)">分类</span><span>' + _esc(capability.category || '-') + '</span>'
      + '<span style="color:var(--tx3)">层级</span><span>' + _esc(capability.level || '-') + '</span>'
      + '<span style="color:var(--tx3)">风险</span><span>' + _esc(capability.risk_level || '-') + '</span>'
      + '<span style="color:var(--tx3)">状态</span><span>' + _esc(capability.status || '-') + '</span>'
      + '<span style="color:var(--tx3)">handler_key</span><code style="white-space:normal;word-break:break-all">' + _esc(capability.handler_key || '-') + '</code>'
      + '</div>'
      + (capability.description ? '<div><div style="color:var(--tx3);margin-bottom:4px">说明</div><div style="line-height:1.7;color:var(--tx2)">' + _esc(capability.description) + '</div></div>' : '')
      + '<div><div style="color:var(--tx3);margin-bottom:4px">参数 Schema</div>' + _renderSchemaPreview(schema) + '</div>'
      + '</div>';
    _openDetailModal('诊断能力详情：' + (capability.name || guide.name || guide.source_id), body);
  }
  function _openSourceSnapshotModal(guide) {
    var body = '<div style="display:grid;gap:10px;font-size:12px">'
      + '<div style="color:var(--tx2)">该来源当前仅展示任务创建时固化的快照，不执行任何迁移或重新绑定。</div>'
      + '<pre style="margin:0;background:var(--bg2);border:1px solid var(--ln);border-radius:8px;padding:12px;white-space:pre-wrap;word-break:break-word;color:var(--tx);font-size:12px;line-height:1.65">' + _esc(JSON.stringify(guide.snapshot || {}, null, 2)) + '</pre>'
      + '</div>';
    _openDetailModal('来源快照：' + _sourceLabel(guide.source), body);
  }
  function _openPromoteRunModal(guide) {
    document.querySelectorAll('#scPromoteCaseModal').forEach(function (el) { el.remove(); });
    var modal = document.createElement('div');
    modal.id = 'scPromoteCaseModal';
    modal.className = 'capability-modal-overlay';
    modal.style.cssText = 'position:fixed;inset:0;background:var(--scrim);z-index:10060;display:flex;align-items:center;justify-content:center;padding:20px';
    modal.onclick = function (e) { if (e.target === modal) modal.remove(); };
    modal.innerHTML = '<div class="capability-modal" style="width:min(680px,96vw);max-height:86vh;overflow:auto;background:var(--bg2);border:1px solid var(--ln2);border-radius:14px;box-shadow:var(--shadow)">'
      + '<div style="display:flex;align-items:center;justify-content:space-between;gap:12px;padding:14px 16px;border-bottom:1px solid var(--ln)">'
      + '<h3 style="margin:0;color:var(--tx);font-size:14px">沉淀 run 为诊断案例</h3>'
      + '<button class="sc-btn-sm secondary" onclick="this.closest(\'.capability-modal-overlay\').remove()">关闭</button>'
      + '</div>'
      + '<div style="padding:16px;display:grid;gap:12px;font-size:12px">'
      + '<div style="padding:10px;border:1px solid var(--ln);border-radius:10px;background:var(--soft-bg);color:var(--tx2);line-height:1.7">证据来源：<code>evidence_run_ids_json=[&quot;' + _esc(guide.run_id) + '&quot;]</code>。本操作不执行迁移、不新建记忆表。</div>'
      + '<label style="display:grid;gap:6px;color:var(--tx2)">案例标题<input id="scPromoteTitle" value="' + _esc(guide.title || '') + '" style="height:34px;border:1px solid var(--ln2);border-radius:8px;background:var(--bg);color:var(--tx);padding:0 10px"></label>'
      + '<label style="display:grid;gap:6px;color:var(--tx2)">结论 / 根因<textarea id="scPromoteConclusion" rows="5" style="border:1px solid var(--ln2);border-radius:8px;background:var(--bg);color:var(--tx);padding:10px;resize:vertical">' + _esc(guide.conclusion || '') + '</textarea></label>'
      + '<label style="display:grid;gap:6px;color:var(--tx2)">标签<input id="scPromoteTags" value="' + _esc([guide.source, guide.source_name].filter(Boolean).join(', ')) + '" placeholder="cpu, arthas, order-service" style="height:34px;border:1px solid var(--ln2);border-radius:8px;background:var(--bg);color:var(--tx);padding:0 10px"></label>'
      + '<label style="display:grid;gap:6px;color:var(--tx2)">service_name<input id="scPromoteService" value="' + _esc(guide.service_name || '') + '" placeholder="可选；填写后可写入服务候选记忆" style="height:34px;border:1px solid var(--ln2);border-radius:8px;background:var(--bg);color:var(--tx);padding:0 10px"></label>'
      + '<label style="display:flex;gap:8px;align-items:center;color:var(--tx2)"><input id="scPromoteMemory" type="checkbox"> 同步追加到服务 CANDIDATES.md（需 service_name）</label>'
      + '</div>'
      + '<div style="display:flex;justify-content:flex-end;gap:8px;padding:14px 16px;border-top:1px solid var(--ln)">'
      + '<button class="sc-btn-sm secondary" onclick="this.closest(\'.capability-modal-overlay\').remove()">取消</button>'
      + '<button class="sc-btn-sm primary" onclick="scSubmitPromoteRunCase(\'' + _esc(String(guide.run_id)) + '\')">创建案例草稿</button>'
      + '</div>'
      + '</div>';
    document.body.appendChild(modal);
  }
  function _openDetailModal(title, bodyHtml) {
    var modal = document.createElement('div');
    modal.className = 'capability-modal-overlay';
    modal.style.cssText = 'position:fixed;inset:0;background:var(--scrim);z-index:10050;display:flex;align-items:center;justify-content:center;padding:20px';
    modal.onclick = function (e) { if (e.target === modal) modal.remove(); };
    modal.innerHTML = '<div class="capability-modal" style="width:min(720px,96vw);max-height:86vh;overflow:auto;background:var(--bg2);border:1px solid var(--ln2);border-radius:14px;box-shadow:var(--shadow)">'
      + '<div style="display:flex;align-items:center;justify-content:space-between;gap:12px;padding:14px 16px;border-bottom:1px solid var(--ln)">'
      + '<h3 style="margin:0;color:var(--tx);font-size:14px">' + _esc(title) + '</h3>'
      + '<button class="sc-btn-sm secondary" onclick="this.closest(\'.capability-modal-overlay\').remove()">关闭</button>'
      + '</div>'
      + '<div style="padding:16px">' + bodyHtml + '</div>'
      + '</div>';
    document.body.appendChild(modal);
  }
  function _renderSchemaPreview(schema) {
    schema = schema || {};
    var props = schema.properties || schema.fields || schema;
    if (!props || typeof props !== 'object' || Array.isArray(props) || Object.keys(props).length === 0) {
      return '<div class="sc-empty" style="padding:10px;border:1px dashed var(--ln);border-radius:8px">暂无参数 Schema</div>';
    }
    return '<div style="display:grid;gap:6px">' + Object.keys(props).map(function (key) {
      var field = props[key] || {};
      return '<div style="display:grid;grid-template-columns:130px 86px 1fr;gap:8px;padding:8px;border:1px solid var(--ln);border-radius:8px;background:var(--bg3)">'
        + '<strong style="color:var(--tx)">' + _esc(key) + '</strong>'
        + '<span style="color:var(--a);font-family:var(--mono)">' + _esc(field.type || 'any') + '</span>'
        + '<span style="color:var(--tx3)">' + _esc(field.description || field.label || '') + '</span>'
        + '</div>';
    }).join('') + '</div>';
  }
  function _parseMaybeJson(value, fallback) {
    if (!value) return fallback;
    if (typeof value === 'object') return value;
    try { return JSON.parse(value); } catch (e) { return fallback; }
  }
  function _taskSourceId(task) {
    task = task || {};
    var source = task.execution_source || 'inline_script';
    if (source === 'tool_package') return task.tool_package_id || (task.source_snapshot || {}).id || '';
    if (source === 'diagnosis_capability') return task.capability_id || (task.source_snapshot || {}).id || '';
    if (source === 'script_template') return task.template_id || (task.source_snapshot || {}).id || '';
    return '';
  }
  function _compactText(value, maxLength) {
    var text = String(value || '').replace(/\s+/g, ' ').trim();
    var limit = maxLength || 72;
    return text.length > limit ? text.slice(0, limit - 1) + '…' : text;
  }
  function _targetLabel(type) {
    var m = { node: 'NODE', pod: 'POD', pods: 'PODS', namespace: 'NS' };
    return m[type] || (type || 'NODE').toUpperCase();
  }
  function _sourceLabel(source) {
    var m = {
      inline_script: '内联脚本',
      script_template: '脚本模板',
      tool_package: '工具箱工具',
      diagnosis_capability: '诊断能力',
    };
    return m[source] || source || '内联脚本';
  }
  function _statusText(s) {
    var m = { success: '成功', failed: '失败', running: '运行中', pending: '等待中', cancelled: '已取消' };
    return m[s] || s || '未知';
  }
  function _timeAgo(ts) {
    if (!ts) return '';
    var diff = (Date.now() - new Date(ts).getTime()) / 1000;
    if (diff < 60) return '刚刚';
    if (diff < 3600) return Math.floor(diff / 60) + '分钟前';
    if (diff < 86400) return Math.floor(diff / 3600) + '小时前';
    return Math.floor(diff / 86400) + '天前';
  }

})();
