/**
 * scheduler-wizard.js — 3 步任务创建向导
 * Step 1: 基本信息 + 执行目标
 * Step 2: 脚本配置
 * Step 3: 调度设置
 */
(function () {
  'use strict';

  var _step = 1;
  var _formData = {};
  var _overlay = null;
  var _toolOptions = [];
  var _toolOptionsLoading = false;
  var _toolOptionsLoaded = false;
  var _toolOptionsError = '';
  var _toolOptionsQuery = '';
  var _toolOptionsSearchTimer = null;

  // ── 公开入口 ──────────────────────────────────────────────────────────
  window.scOpenWizard = function (editTask) {
    _step = 1;
    var defaults = {
      name: '',
      description: '',
      runtime: 'shell',
      target_type: 'node',
      target_config: {},
      script_source: 'inline',
      script_content: '',
      ai_script_prompt: '',
      execution_source: 'inline_script',
      tool_package_id: null,
      capability_id: null,
      template_id: null,
      source_snapshot: {},
      tool_params: {},
      distribution_check: null,
      timeout_seconds: 300,
      schedule_type: 'none',
      cron_expr: '0 2 * * *',
      interval_seconds: 3600,
    };
    _formData = Object.assign({}, defaults, editTask || {});
    _formData.target_config = Object.assign({}, _formData.target_config || {});
    _formData.source_snapshot = Object.assign({}, _formData.source_snapshot || {});
    _formData.tool_params = Object.assign({}, _formData.tool_params || {});
    _render();
    _ensureToolOptionsLoaded();
  };

  window.scCloseWizard = function () {
    if (_overlay && _overlay.parentNode) {
      _overlay.parentNode.removeChild(_overlay);
    }
    _overlay = null;
  };

  // ── 渲染 ──────────────────────────────────────────────────────────────
  function _render() {
    if (_overlay && _overlay.parentNode) _overlay.parentNode.removeChild(_overlay);
    _overlay = document.createElement('div');
    _overlay.className = 'sc-wizard-overlay';
    _overlay.onclick = function (e) { if (e.target === _overlay) scCloseWizard(); };

    var wizard = document.createElement('div');
    wizard.className = 'sc-wizard';
    wizard.innerHTML = '<div class="sc-wizard-title">' + (_formData.id ? '编辑任务' : '新建任务') + '</div>'
      + _renderSteps()
      + (_step === 1 ? _renderStep1() : _step === 2 ? _renderStep2() : _renderStep3());

    _overlay.appendChild(wizard);
    document.body.appendChild(_overlay);

    // 绑定事件
    _bindEvents();
    if (_step === 2) _syncStep2SourceAreas();
  }

  function _renderSteps() {
    return '<div class="sc-steps">'
      + '<div class="sc-step-bar ' + (_step >= 1 ? 'active' : '') + (_step > 1 ? ' done' : '') + '"></div>'
      + '<div class="sc-step-bar ' + (_step >= 2 ? 'active' : '') + (_step > 2 ? ' done' : '') + '"></div>'
      + '<div class="sc-step-bar ' + (_step >= 3 ? 'active' : '') + '"></div>'
    + '</div>';
  }

  function _renderStep1() {
    return ''
      + '<div class="sc-field">'
      + '  <div class="sc-field-label">任务名称 *</div>'
      + '  <input class="sc-field-input" id="sc-wiz-name" value="' + _esc(_formData.name || '') + '" placeholder="如: k8s_scan 集群巡检">'
      + '</div>'
      + '<div class="sc-field">'
      + '  <div class="sc-field-label">说明</div>'
      + '  <input class="sc-field-input" id="sc-wiz-desc" value="' + _esc(_formData.description || '') + '" placeholder="简要描述任务用途">'
      + '</div>'
      + '<div class="sc-field">'
      + '  <div class="sc-field-label">运行时</div>'
      + '  <div class="sc-option-group" id="sc-wiz-runtime">'
      + '    <div class="sc-option-btn' + (_formData.runtime === 'shell' ? ' active' : '') + '" data-val="shell">Shell</div>'
      + '    <div class="sc-option-btn' + (_formData.runtime === 'python' ? ' active' : '') + '" data-val="python">Python</div>'
      + '    <div class="sc-option-btn' + (_formData.runtime === 'binary' ? ' active' : '') + '" data-val="binary">Binary</div>'
      + '  </div>'
      + '</div>'
      + '<div class="sc-field">'
      + '  <div class="sc-field-label">执行目标</div>'
      + '  <div class="sc-option-group" id="sc-wiz-target">'
      + '    <div class="sc-option-btn' + (_formData.target_type === 'node' ? ' active' : '') + '" data-val="node">🖥 Node 本机</div>'
      + '    <div class="sc-option-btn' + (_formData.target_type === 'pod' ? ' active' : '') + '" data-val="pod">📌 Pod / 服务</div>'
      + '    <div class="sc-option-btn' + (_formData.target_type === 'namespace' ? ' active' : '') + '" data-val="namespace">🌐 按 NS</div>'
      + '  </div>'
      + (_formData.target_type === 'node'
        ? '<div class="sc-hint">Node 模式：脚本在服务器本机执行，无需选择 Pod</div>'
        : (_formData.target_type === 'pod' ? _renderPodTargetForm() : _renderLegacyTargetJson()))
      + '<div class="sc-field">'
      + '  <div class="sc-field-label">超时时间 (秒)</div>'
      + '  <div style="display:flex;align-items:center;gap:8px">'
      + '    <input class="sc-field-input" id="sc-wiz-timeout" type="number" value="' + (_formData.timeout_seconds || 300) + '" style="width:100px;text-align:center" min="1" max="3600">'
      + '    <span style="font-size:11px;color:var(--tx3)">秒 (1~3600)</span>'
      + '  </div>'
      + '</div>'
      + '<div class="sc-wizard-actions">'
      + '  <button class="sc-btn-cancel" onclick="scCloseWizard()">取消</button>'
      + '  <button class="sc-btn-next" onclick="scWizardNext()">下一步 →</button>'
      + '</div>';
  }

  function _renderPodTargetForm() {
    var target = _formData.target_config || {};
    var mode = _targetMode(target);
    return '<div class="sc-target-card" aria-label="Pod 或服务目标配置">'
      + '<div class="sc-target-mode-head">'
      + '<div>'
      + '<div class="sc-field-label" style="margin-bottom:4px">目标绑定方式</div>'
      + '<div class="sc-hint" style="margin:0">推荐按服务名绑定；每次预检/执行前重新解析当前 Ready Pod。</div>'
      + '</div>'
      + '<div class="sc-option-group compact" id="sc-wiz-pod-target-mode">'
      + '<div class="sc-option-btn' + (mode === 'service' ? ' active' : '') + '" data-val="service">按服务名</div>'
      + '<div class="sc-option-btn' + (mode === 'pod' ? ' active' : '') + '" data-val="pod">指定 Pod</div>'
      + '</div>'
      + '</div>'
      + '<div class="sc-target-grid">'
      + _targetInput('cluster_name', '集群 *', target.cluster_name || target.cluster || '', 'prod')
      + _targetInput('namespace', 'Namespace *', target.namespace || 'default', 'default')
      + (mode === 'service'
        ? _targetInput('service_name', '服务名 *', target.service_name || target.service || '', 'order-service')
          + _targetInput('label_selector', '标签选择器（可选）', target.label_selector || target.selector || '', 'app=order')
        : _targetInput('pod_name', 'Pod 名称 *', target.pod_name || target.pod || '', 'order-7cc5-abcde'))
      + _targetInput('container', '容器（可选）', target.container || '', 'app')
      + '</div>'
      + '<div class="sc-target-json-preview">target_json：<code>' + _esc(_targetPreviewJson(mode, target)) + '</code></div>'
      + '</div>';
  }

  function _renderLegacyTargetJson() {
    return '<div class="sc-field" style="margin-top:8px">'
      + '  <div class="sc-field-label">目标配置 (JSON)</div>'
      + '  <textarea class="sc-field-input" id="sc-wiz-target-config" rows="3" placeholder=\'{"namespace":"default","pod_name":"my-pod"}\'>' + _esc(JSON.stringify(_formData.target_config || {})) + '</textarea>'
      + '</div>';
  }

  function _targetInput(key, label, value, placeholder) {
    return '<label class="sc-target-field">'
      + '<span>' + _esc(label) + '</span>'
      + '<input class="sc-field-input sc-wiz-target-input" data-target-key="' + _esc(key) + '" value="' + _esc(value || '') + '" placeholder="' + _esc(placeholder || '') + '">'
      + '</label>';
  }

  function _targetMode(target) {
    target = target || {};
    return (target.target_mode || target.bind_mode || (target.service_name || target.service ? 'service' : 'pod')) === 'service'
      ? 'service'
      : 'pod';
  }

  function _targetPreviewJson(mode, target) {
    return JSON.stringify(_buildStructuredTarget(mode, target || {}));
  }

  function _renderStep2() {
    return ''
      + '<div class="sc-field">'
      + '  <div class="sc-field-label">脚本来源</div>'
      + '  <div class="sc-option-group" id="sc-wiz-script-source">'
      + '    <div class="sc-option-btn' + (_formData.script_source === 'inline' ? ' active' : '') + '" data-val="inline">✏️ 在线编写</div>'
      + '    <div class="sc-option-btn' + (_formData.script_source === 'upload' ? ' active' : '') + '" data-val="upload">📁 上传文件</div>'
      + '    <div class="sc-option-btn' + (_formData.script_source === 'path' ? ' active' : '') + '" data-val="path">🔗 工具路径</div>'
      + '    <div class="sc-option-btn' + (_formData.script_source === 'tool_option' ? ' active' : '') + '" data-val="tool_option">🧰 工具箱/能力</div>'
      + '  </div>'
      + '</div>'
      + _renderToolOptionArea()
      + '<div class="sc-field" id="sc-wiz-ai-script-area">'
      + '  <div class="sc-field-label">AI 生成脚本</div>'
      + '  <textarea class="sc-field-input" id="sc-wiz-ai-prompt" rows="3" placeholder="用自然语言描述任务，例如：在 Pod 内检查 Java 进程、输出 top 线程和最近 GC 关键日志">' + _esc(_formData.ai_script_prompt || '') + '</textarea>'
      + '  <div style="display:flex;justify-content:space-between;gap:8px;align-items:center;margin-top:8px">'
      + '    <div class="sc-hint" style="margin:0">生成结果会填入“在线编写”脚本；请人工审核后再创建任务。</div>'
      + '    <button type="button" class="sc-btn-next" id="sc-wiz-ai-generate" onclick="scWizardGenerateScript()">AI 生成脚本</button>'
      + '  </div>'
      + '</div>'
      + '<div class="sc-field" id="sc-wiz-editor-area">'
      + '  <div class="sc-field-label">脚本内容</div>'
      + '  <textarea class="sc-field-input" id="sc-wiz-script" rows="8" style="font-family:var(--mono);line-height:1.7" placeholder="#!/bin/bash\necho Hello" oninput="scWizardUpdateScriptRisk(this.value)">' + _esc(_formData.script_content || '') + '</textarea>'
      + _renderInlineScriptRiskNotice()
      + '</div>'
      + '<div class="sc-field" id="sc-wiz-file-area" style="display:none">'
      + '  <div class="sc-field-label" id="sc-wiz-file-label">选择文件</div>'
      + '  <input type="file" id="sc-wiz-file-input" style="display:none" accept=".sh,.py,.bin,.txt,.bash">'
      + '  <div onclick="document.getElementById(\'sc-wiz-file-input\').click()" style="padding:20px;border:2px dashed var(--ln2);border-radius:8px;text-align:center;cursor:pointer;color:var(--tx3);font-size:12px;transition:border-color .15s" onmouseover="this.style.borderColor=\'var(--a)\'" onmouseout="this.style.borderColor=\'\'">'
      + '    <div style="font-size:24px;margin-bottom:8px">📁</div>'
      + '    <div>点击选择文件，或将文件拖拽到此处</div>'
      + '    <div style="font-size:10px;margin-top:4px;color:var(--tx3)">支持 .sh .py .bin .txt 格式</div>'
      + '  </div>'
      + '  <div id="sc-wiz-file-name" style="margin-top:8px;font-size:11px;color:var(--tx2);' + (_formData.uploaded_file_name ? '' : 'display:none') + '">'
      + (_formData.uploaded_file_name ? '已上传: ' + _esc(_formData.uploaded_file_name) : '')
      + '</div>'
      + '</div>'
      + '<div class="sc-field" id="sc-wiz-path-area" style="display:none">'
      + '  <div class="sc-field-label">工具路径</div>'
      + '  <input class="sc-field-input" id="sc-wiz-tool-path" placeholder="/opt/tools/k8s_scan" value="' + _esc(_formData.tool_path || '') + '">'
      + '</div>'
      + '<div class="sc-field">'
      + '  <div class="sc-field-label">环境变量 (可选)</div>'
      + '  <div id="sc-wiz-env-list">'
      + _renderEnvRows()
      + '  </div>'
      + '  <div class="sc-env-add" onclick="scWizardAddEnv()">+ 添加变量</div>'
      + '</div>'
      + '<div class="sc-wizard-actions">'
      + '  <button class="sc-btn-cancel" onclick="scCloseWizard()">取消</button>'
      + '  <button class="sc-btn-next" onclick="scWizardPrev()">← 上一步</button>'
      + '  <button class="sc-btn-next" onclick="scWizardNext()">下一步 →</button>'
      + '</div>';
  }

  function _renderToolOptionArea() {
    var visibleStyle = _formData.script_source === 'tool_option' ? '' : 'display:none';
    if (_toolOptionsLoading) {
      return '<div class="sc-field" id="sc-wiz-tool-option-area" style="' + visibleStyle + '">'
        + '<div class="sc-field-label">选择工具</div>'
        + '<div class="sc-hint">正在加载工具箱工具、诊断能力和脚本模板...</div>'
        + '<div class="sc-skeleton-list">'
        + '  <div class="sc-skeleton-row"></div><div class="sc-skeleton-row"></div>'
        + '  <div class="sc-skeleton-row"></div><div class="sc-skeleton-row"></div>'
        + '</div>'
        + '</div>';
    }
    if (_toolOptionsError) {
      return '<div class="sc-field" id="sc-wiz-tool-option-area" style="' + visibleStyle + '">'
        + '<div class="sc-field-label">选择工具</div>'
        + '<div class="sc-hint" style="color:var(--sc-warning)">加载失败：' + _esc(_toolOptionsError) + '</div>'
        + '<button class="btn btn-g btn-sm" style="margin-top:8px" onclick="_retryToolOptions()">重试</button>'
        + '</div>';
    }
    var selectedValue = _formData.execution_source && _formData._tool_option_id
      ? _formData.execution_source + ':' + _formData._tool_option_id
      : '';
    var optionsHtml = _toolOptions.map(function (item) {
      var value = item.source + ':' + item.id;
      var label = '[' + _sourceLabel(item.source) + '] ' + (item.label || item.id);
      return '<option value="' + _esc(value) + '"' + (value === selectedValue ? ' selected' : '') + '>'
        + _esc(label)
        + '</option>';
    }).join('');
    var selected = _findSelectedToolOption();
    return '<div class="sc-field" id="sc-wiz-tool-option-area" style="' + visibleStyle + '">'
      + '  <div class="sc-field-label">选择工具箱工具 / 诊断能力 / 脚本模板</div>'
      + '  <input class="sc-field-input" id="sc-wiz-tool-option-search" type="text" placeholder="搜索名称或描述（后端分页检索）" value="' + _esc(_toolOptionsQuery) + '" style="margin-bottom:8px" />'
      + '  <select class="sc-field-input" id="sc-wiz-tool-option">'
      + '    <option value="">请选择一个来源</option>'
      + optionsHtml
      + '  </select>'
      + (selected
        ? _renderSelectedToolOptionDetail(selected)
        : '<div class="sc-hint" style="margin-top:8px">选择后会把 execution_source、tool_package_id/capability_id/template_id 和 source_snapshot 写入任务定义。</div>')
      + '</div>';
  }

  function _renderSelectedToolOptionDetail(option) {
    var risk = option.risk_level || 'low';
    var snapshot = option.source_snapshot || {};
    var commandPreview = _buildCommandPreview(option);
    var schema = _normalizeParameterSchema(option.parameters_schema || option.params_schema || {});
    var resolvedRuntime = _resolveRuntimeForOption(option);
    return '<div class="sc-tool-option-detail">'
      + '<div class="sc-tool-option-summary" style="margin-top:8px;padding:10px;border:1px solid var(--sc-neutral-border);border-radius:8px;background:var(--sc-surface)">'
      + '<div style="display:flex;justify-content:space-between;gap:10px;align-items:flex-start">'
      + '<div style="min-width:0">'
      + '<div style="font-size:12px;font-weight:700;color:var(--tx);margin-bottom:4px">' + _esc(option.label || option.name || '工具') + '</div>'
      + '<div style="font-size:11px;color:var(--tx3);line-height:1.6">' + _esc(option.description || '将保存工具来源引用，执行记录进入 task_logs。') + '</div>'
      + '</div>'
      + '<div style="display:flex;gap:6px;flex-wrap:wrap;justify-content:flex-end">'
      + '<span class="sc-tag tool-source">' + _esc(_sourceLabel(option.source)) + '</span>'
      + '<span class="sc-tag ' + _esc(risk) + '">risk:' + _esc(risk) + '</span>'
      + '<span class="sc-tag ' + _esc(resolvedRuntime) + '">runtime:' + _esc(resolvedRuntime) + '</span>'
      + '</div>'
      + '</div>'
      + '<div style="display:grid;grid-template-columns:1fr 1fr;gap:8px;margin-top:9px;font-size:11px;color:var(--tx2)">'
      + '<div><span style="color:var(--tx3)">分发要求:</span> ' + (option.requires_distribution ? '需要先分发到目标 Pod' : '无需分发') + '</div>'
      + '<div><span style="color:var(--tx3)">版本:</span> ' + _esc(snapshot.version || '-') + '</div>'
      + '<div><span style="color:var(--tx3)">安装路径:</span> ' + _esc(option.install_path || snapshot.install_path || '-') + '</div>'
      + '<div><span style="color:var(--tx3)">sha256:</span> ' + _esc(snapshot.sha256 || '-') + '</div>'
      + '</div>'
      + _renderToolExecutionContract(option)
      + _renderToolDistributionCheck(option)
      + (commandPreview
        ? '<div style="margin-top:10px"><div style="font-size:11px;color:var(--tx3);margin-bottom:4px">命令预览</div><pre style="margin:0;padding:8px;border:1px solid var(--sc-neutral-border);border-radius:6px;background:var(--sc-code-bg);color:var(--tx2);font-size:11px;white-space:pre-wrap">' + _esc(commandPreview) + '</pre></div>'
        : '')
      + _renderRiskConfirmNotice(option)
      + '</div>'
      + _renderToolParams(schema)
      + '</div>';
  }

  function _renderToolDistributionCheck(option) {
    if (!option || option.source !== 'tool_package') return '';
    var status = _formData.distribution_check || null;
    var target = _formData.target_config || {};
    var canCheck = _formData.target_type === 'pod'
      && target.cluster_name
      && target.namespace
      && (target.pod_name || target.service_name)
      && (option.tool_package_id || _formData.tool_package_id);
    var statusClass = status ? (status.status || (status.distributed ? 'ready' : 'missing')) : 'unknown';
    var statusText = status
      ? (status.message || (status.distributed ? '工具包已分发' : '工具包未分发'))
      : (canCheck ? '尚未检查目标 Pod/服务分发状态' : '请先在 Step 1 选择 Pod 或服务目标，再检查分发状态');
    var meta = status && status.target_text
      ? '<div class="sc-tool-dist-meta">目标：' + _esc(status.target_text) + ' · 安装：<code>' + _esc(status.install_path || '-') + '</code></div>'
      : '';
    var sha = status && (status.expected_sha256 || status.local_sha256 || status.pod_sha256)
      ? '<div class="sc-tool-dist-meta">sha256：expected <code>' + _esc(status.expected_sha256 || '-') + '</code> · local <code>' + _esc(status.local_sha256 || '-') + '</code> · pod <code>' + _esc(status.pod_sha256 || '-') + '</code></div>'
      : '';
    return '<div class="sc-tool-dist-check ' + _esc(statusClass) + '" aria-label="工具分发预检">'
      + '<div class="sc-tool-dist-main">'
      + '<div>'
      + '<div class="sc-tool-dist-title">分发预检</div>'
      + '<div class="sc-tool-dist-text">' + _esc(statusText) + '</div>'
      + meta
      + sha
      + '</div>'
      + '<button type="button" class="sc-tool-dist-btn" onclick="scWizardCheckToolDistribution()" ' + (canCheck ? '' : 'disabled') + '>检查分发</button>'
      + '</div>'
      + '</div>';
  }

  function _renderToolExecutionContract(option) {
    if (!option || option.source !== 'tool_package') return '';
    var snapshot = option.source_snapshot || {};
    var installPath = option.install_path || snapshot.install_path || '';
    var archivePath = option.archive_path || snapshot.archive_path || (_isArchivePath(installPath) ? installPath : '');
    var extractDir = option.extract_dir || snapshot.extract_dir || '';
    var executablePath = option.executable_path || snapshot.executable_path || '';
    var outputDir = option.output_dir || snapshot.output_dir || '${TASK_OUTPUT_DIR}';
    var localArtifactDir = 'data/task_runs/{run_id}/artifacts/';
    var rows = [
      { label: archivePath ? 'Pod 制品包' : 'Pod 安装路径', value: archivePath || installPath || '-' },
      { label: '解压目录', value: archivePath ? (extractDir || '默认 {install_dir}/current') : '无需解压' },
      { label: '执行入口', value: executablePath || option.launch_command || '由 launch_command 指定' },
      { label: '运行输出', value: outputDir },
      { label: '本地归档', value: localArtifactDir },
    ];
    return '<div class="sc-tool-exec-contract" aria-label="工具执行契约">'
      + '<div class="sc-tool-exec-title">执行闭环</div>'
      + '<div class="sc-tool-exec-flow">分发校验 → 解压/进入目录 → 注入参数 → 写入输出 → 拉回归档</div>'
      + '<div class="sc-tool-exec-grid">'
      + rows.map(function (row) {
        return '<div class="sc-tool-exec-row"><span>' + _esc(row.label) + '</span><code>' + _esc(row.value) + '</code></div>';
      }).join('')
      + '</div>'
      + '<div class="sc-tool-exec-note">参数来自下方表单，执行时同时渲染 ${param} 并导出 TOOL_PARAM_*；下载入口在运行详情的“运行产物”。</div>'
      + '</div>';
  }

  function _isArchivePath(path) {
    return /\.(?:tar\.gz|tgz|zip)$/i.test(String(path || '').trim());
  }

  function _renderRiskConfirmNotice(option) {
    if (!_requiresRiskConfirm(option)) return '';
    return '<div class="sc-risk-confirm-notice" style="margin-top:10px;padding:9px;border:1px solid var(--sc-warning-border);border-radius:8px;background:var(--sc-warning-soft);color:var(--sc-warning);font-size:11px;line-height:1.65">'
      + '<b style="display:block;color:var(--sc-warning);margin-bottom:3px">高风险确认</b>'
      + '该工具/能力创建任务前会弹出二次确认；执行阶段仍需遵守任务中心风险闸门与目标 Pod 分发校验。'
      + '</div>';
  }

  function _renderInlineScriptRiskNotice() {
    var assessment = _assessInlineScriptRisk(_formData.script_content || '');
    var palette = {
      readonly: {
        title: '只读策略：通过',
        border: 'var(--sc-success-border)',
        bg: 'var(--sc-success-soft)',
        color: 'var(--sc-success)',
        text: assessment.summary || '脚本当前未命中破坏性规则，仍需人工审核目标范围和输出路径。',
      },
      warn: {
        title: '只读策略：需确认',
        border: 'var(--sc-warning-border)',
        bg: 'var(--sc-warning-soft)',
        color: 'var(--sc-warning)',
        text: assessment.summary || '脚本包含可能修改环境或长期运行的动作，创建任务前需要二次确认。',
      },
      block: {
        title: '只读策略：阻断',
        border: 'var(--sc-danger-border)',
        bg: 'var(--sc-danger-soft)',
        color: 'var(--sc-danger)',
        text: assessment.summary || '脚本包含删除、kill、修改 JVM 或 Kubernetes 变更类动作，请删除后再创建任务。',
      },
    };
    var style = palette[assessment.level] || palette.readonly;
    var hits = assessment.hits.length
      ? '<div style="margin-top:6px;color:var(--tx3)">命中规则：' + _esc(assessment.hits.join('、')) + '</div>'
      : '';
    return '<div id="sc-wiz-readonly-policy" class="sc-readonly-policy ' + _esc(assessment.level) + '" style="margin-top:8px;padding:9px;border:1px solid ' + style.border + ';border-radius:8px;background:' + style.bg + ';color:' + style.color + ';font-size:11px;line-height:1.65">'
      + '<b style="display:block;margin-bottom:3px">' + _esc(style.title) + '</b>'
      + _esc(style.text)
      + hits
      + '</div>';
  }

  function _assessInlineScriptRisk(script) {
    var content = String(script || '').replace(/^\s*#.*$/gm, '').toLowerCase();
    if (!content.trim()) {
      return {
        level: 'readonly',
        hits: [],
        summary: 'AI 生成或在线脚本默认应只采集证据；创建任务前会再次校验 kill、删除、JVM 修改和 K8s 变更类命令。',
      };
    }
    var rules = [
      { level: 'block', label: '删除文件', pattern: /\brm\s+-[^\n;|&]*[rf]/ },
      { level: 'block', label: '终止进程', pattern: /\b(?:kill|killall|pkill)\b/ },
      { level: 'block', label: 'K8s 变更', pattern: /\bkubectl\s+(?:delete|apply|patch|replace|scale|cordon|drain|taint)\b/ },
      { level: 'block', label: '重启工作负载', pattern: /\bkubectl\s+rollout\s+restart\b/ },
      { level: 'block', label: 'JVM 参数修改', pattern: /\b(?:jcmd|jinfo)\b[^\n;|&]*(?:vm\.set_flag|-flag|\+|-)/ },
      { level: 'block', label: 'Arthas 热更新', pattern: /\b(?:redefine|retransform|stop)\b/ },
      { level: 'warn', label: '权限或属主修改', pattern: /\b(?:chmod|chown|chgrp)\b/ },
      { level: 'warn', label: '文件移动覆盖', pattern: /\b(?:mv|cp)\b[^\n;|&]*(?:\s\/|\s\.)/ },
      { level: 'warn', label: '系统包安装', pattern: /\b(?:apt|apt-get|yum|dnf|apk|pip|npm)\s+install\b/ },
      { level: 'warn', label: '远程脚本执行', pattern: /\b(?:curl|wget)\b[^\n;|&]*(?:\|\s*(?:sh|bash)|-x\s+(?:post|put|delete))/ },
      { level: 'warn', label: '输出重定向', pattern: /(^|[\s;|&])>\s*(?:\/|\.\/|\w)/ },
      { level: 'warn', label: '长期循环', pattern: /\bwhile\s+true\b|\bfor\s*\(\s*;\s*;\s*\)/ },
    ];
    var hits = [];
    var level = 'readonly';
    rules.forEach(function (rule) {
      if (!rule.pattern.test(content)) return;
      hits.push(rule.label);
      if (rule.level === 'block') level = 'block';
      if (rule.level === 'warn' && level !== 'block') level = 'warn';
    });
    var summary = level === 'block'
      ? '脚本未通过只读策略校验：包含高风险变更动作，不能创建任务。'
      : level === 'warn'
        ? '脚本包含可能修改环境或长期运行的动作，创建任务前会要求二次确认。'
        : '脚本当前符合只读采集优先策略，建议继续人工审核命令范围、目标 Pod 和输出路径。';
    return { level: level, hits: hits, summary: summary };
  }

  function _buildCommandPreview(option) {
    if (!option) return '';
    if (option.launch_command) return option.launch_command;
    if (option.source === 'tool_package') {
      var snapshot = option.source_snapshot || {};
      var executablePath = option.executable_path || snapshot.executable_path || '';
      if (executablePath) return executablePath + ' "$@"';
      var installPath = option.install_path || (option.source_snapshot && option.source_snapshot.install_path) || '';
      return installPath ? installPath + ' "$@"' : '';
    }
    if (option.source === 'script_template') return '使用脚本模板 #' + option.template_id + ' 渲染执行';
    if (option.source === 'diagnosis_capability') return '通过诊断能力 #' + option.capability_id + ' 进入受控执行网关';
    return '';
  }

  function _normalizeParameterSchema(schema) {
    if (!schema) return [];
    if (typeof schema === 'string') {
      try { schema = JSON.parse(schema); } catch (_) { return []; }
    }
    if (Array.isArray(schema)) return schema;
    if (Array.isArray(schema.fields)) return schema.fields;
    if (schema.properties && typeof schema.properties === 'object') {
      var required = Array.isArray(schema.required) ? schema.required : [];
      return Object.keys(schema.properties).map(function (name) {
        var prop = schema.properties[name] || {};
        return {
          name: name,
          key: name,
          label: prop.title || name,
          type: prop.enum ? 'select' : (prop.type || 'text'),
          options: prop.enum || prop.options || [],
          default: prop.default,
          description: prop.description || '',
          required: required.indexOf(name) >= 0,
        };
      });
    }
    return Object.keys(schema).map(function (name) {
      var value = schema[name];
      return typeof value === 'object'
        ? Object.assign({ name: name, key: name, label: value.label || name }, value)
        : { name: name, key: name, label: name, type: 'text', default: value };
    });
  }

  function _renderToolParams(fields) {
    fields = Array.isArray(fields) ? fields : [];
    if (!fields.length) {
      return '<div class="sc-hint" style="margin-top:8px">该来源暂无参数 Schema，执行时只使用任务目标和工具快照。</div>';
    }
    return '<div class="sc-field" id="sc-wiz-tool-params" style="margin-top:10px">'
      + '<div class="sc-field-label">工具参数</div>'
      + fields.map(function (field) { return _renderToolParamField(field); }).join('')
      + '</div>';
  }

  function _renderToolParamField(field) {
    var key = field.key || field.name || field.id;
    var label = field.label || field.title || key;
    var type = field.type || 'text';
    var value = _formData.tool_params && _formData.tool_params[key] != null
      ? _formData.tool_params[key]
      : (field.default != null ? field.default : '');
    var required = field.required ? ' *' : '';
    var helper = field.description || field.help || '';
    var input = '';
    if (type === 'select') {
      var options = field.options || field.enum || [];
      input = '<select class="sc-field-input sc-tool-param-input" data-param-key="' + _esc(key) + '">'
        + options.map(function (item) {
          var optionValue = typeof item === 'object' ? (item.value || item.label || '') : item;
          var optionLabel = typeof item === 'object' ? (item.label || item.value || '') : item;
          return '<option value="' + _esc(optionValue) + '"' + (String(optionValue) === String(value) ? ' selected' : '') + '>' + _esc(optionLabel) + '</option>';
        }).join('')
        + '</select>';
    } else if (type === 'boolean' || type === 'bool') {
      input = '<label style="display:flex;align-items:center;gap:6px;font-size:11px;color:var(--tx2)">'
        + '<input type="checkbox" class="sc-tool-param-input" data-param-key="' + _esc(key) + '" data-param-type="boolean"' + (value ? ' checked' : '') + '>'
        + '启用</label>';
    } else if (type === 'textarea') {
      input = '<textarea class="sc-field-input sc-tool-param-input" data-param-key="' + _esc(key) + '" rows="3">' + _esc(value) + '</textarea>';
    } else {
      var htmlType = type === 'number' || type === 'integer' ? 'number' : 'text';
      input = '<input class="sc-field-input sc-tool-param-input" data-param-key="' + _esc(key) + '" type="' + htmlType + '" value="' + _esc(value) + '">';
    }
    return '<div style="margin-top:8px">'
      + '<div style="font-size:11px;color:var(--tx2);margin-bottom:4px">' + _esc(label) + required + '</div>'
      + input
      + (helper ? '<div style="font-size:10px;color:var(--tx3);margin-top:3px">' + _esc(helper) + '</div>' : '')
      + '</div>';
  }

  function _sourceLabel(source) {
    return {
      tool_package: '工具包',
      diagnosis_capability: '诊断能力',
      script_template: '脚本模板',
    }[source] || source;
  }

  function _renderEnvRows() {
    var envs = _formData._envs || [];
    if (envs.length === 0) {
      return '<div class="sc-env-row">'
        + '<input class="sc-field-input sc-env-key" placeholder="KEY" data-idx="0">'
        + '<input class="sc-field-input sc-env-val" placeholder="VALUE" data-idx="0">'
      + '</div>';
    }
    return envs.map(function (e, i) {
      return '<div class="sc-env-row">'
        + '<input class="sc-field-input sc-env-key" value="' + _esc(e.key) + '" data-idx="' + i + '">'
        + '<input class="sc-field-input sc-env-val" value="' + _esc(e.val) + '" data-idx="' + i + '">'
      + '</div>';
    }).join('');
  }

  function _renderStep3() {
    if (_formData.schedule_type === 'cron') {
      _formData.schedule_type = 'none';
    }
    var cronPresets = [
      { label: '每小时', expr: '0 * * * *' },
      { label: '每天 02:00', expr: '0 2 * * *' },
      { label: '每周一', expr: '0 9 * * 1' },
      { label: '每月1号', expr: '0 9 1 * *' },
    ];
    return ''
      + '<div class="sc-field">'
      + '  <div class="sc-field-label">执行方式</div>'
      + '  <div class="sc-option-group" id="sc-wiz-schedule">'
      + '    <div class="sc-option-btn orange disabled" data-disabled="1" title="P0 暂不落库 Cron，先使用固定间隔；Cron 在 P1 接入" data-val="cron">⏱ Cron 定时（P1）</div>'
      + '    <div class="sc-option-btn' + (_formData.schedule_type === 'interval' ? ' active' : '') + '" data-val="interval">🔁 固定间隔</div>'
      + '    <div class="sc-option-btn' + (_formData.schedule_type === 'none' ? ' active' : '') + '" data-val="none">☝ 仅手动</div>'
      + '  </div>'
      + '</div>'
      + (_formData.schedule_type === 'cron'
        ? '<div class="sc-field">'
          + '  <div class="sc-field-label">Cron 表达式</div>'
          + '  <div style="display:flex;gap:8px;align-items:center">'
          + '    <input class="sc-field-input" id="sc-wiz-cron" value="' + _esc(_formData.cron_expr || '0 2 * * *') + '" style="width:160px;font-family:var(--mono);color:var(--sc-warning)">'
          + '    <span style="font-size:11px;color:var(--tx3)">= ' + _cronDesc(_formData.cron_expr || '0 2 * * *') + '</span>'
          + '  </div>'
          + '  <div class="sc-cron-quick" id="sc-wiz-cron-quick">'
          + cronPresets.map(function (p) {
            return '<div class="sc-cron-tag' + (p.expr === _formData.cron_expr ? ' active' : '') + '" data-expr="' + p.expr + '">' + p.label + '</div>';
          }).join('')
          + '  </div>'
          + '  <div class="sc-next-run" id="sc-wiz-next-run">下次执行: ' + _cronNextPreview(_formData.cron_expr || '0 2 * * *') + '</div>'
          + '</div>'
        : '')
      + (_formData.schedule_type === 'interval'
        ? '<div class="sc-field">'
          + '  <div class="sc-field-label">间隔 (秒)</div>'
          + '  <input class="sc-field-input" id="sc-wiz-interval" type="number" value="' + (_formData.interval_seconds || 3600) + '" style="width:120px" min="60">'
          + '</div>'
        : '')
      + '<div class="sc-field">'
      + '  <div class="sc-field-label">失败告警</div>'
      + '  <label style="display:flex;align-items:center;gap:6px;cursor:pointer">'
      + '    <input type="checkbox" id="sc-wiz-alert" checked style="accent-color:var(--a)">'
      + '    <span style="font-size:11px;color:var(--tx)">执行失败时发送告警通知</span>'
      + '  </label>'
      + '</div>'
      + '<div class="sc-wizard-actions">'
      + '  <button class="sc-btn-cancel" onclick="scCloseWizard()">取消</button>'
      + '  <button class="sc-btn-next" onclick="scWizardPrev()">← 上一步</button>'
      + '  <button class="sc-btn-submit" onclick="scWizardSubmit()">✓ ' + (_formData.id ? '保存' : '创建任务') + '</button>'
      + '</div>';
  }

  function _classifyToolOptionsError(e) {
    var msg = (e && e.message) ? e.message : 'unknown error';
    if (/timeout|超时|timed out|timedout/i.test(msg)) return '网络超时：工具列表加载较慢，可点击重试';
    if (/403|无权限|permission|forbidden|unauthorized/i.test(msg)) return '无权限：当前账号无权访问工具来源';
    if (/404|not found|no (available )?tool/i.test(msg)) return '无可用工具：后端未返回工具来源';
    return '加载失败：' + msg;
  }

  window._retryToolOptions = function () {
    _toolOptionsError = '';
    _toolOptionsLoaded = false;
    _ensureToolOptionsLoaded(_toolOptionsQuery);
  };

  async function _ensureToolOptionsLoaded(query) {
    if (_toolOptionsLoading) return;
    _toolOptionsLoading = true;
    _toolOptionsError = '';
    _toolOptionsQuery = typeof query === 'string' ? query : (_toolOptionsQuery || '');
    try {
      var params = { limit: 100, offset: 0 };
      if (_toolOptionsQuery) params.q = _toolOptionsQuery;
      var data = await safeGet('/tasks/tool-options', params);
      _toolOptions = Array.isArray(data.options) ? data.options : [];
      _toolOptionsLoaded = true;
    } catch (e) {
      _toolOptionsError = _classifyToolOptionsError(e);
    } finally {
      _toolOptionsLoading = false;
      if (_step === 2 && _overlay) _render();
    }
  }

  function _syncStep2SourceAreas() {
    var source = _formData.script_source || 'inline';
    var fileArea = document.getElementById('sc-wiz-file-area');
    var editorArea = document.getElementById('sc-wiz-editor-area');
    var pathArea = document.getElementById('sc-wiz-path-area');
    var toolOptionArea = document.getElementById('sc-wiz-tool-option-area');

    if (fileArea) fileArea.style.display = source === 'upload' ? '' : 'none';
    if (pathArea) pathArea.style.display = source === 'path' ? '' : 'none';
    if (toolOptionArea) toolOptionArea.style.display = source === 'tool_option' ? '' : 'none';
    if (editorArea) editorArea.style.display = source === 'inline' ? '' : 'none';
  }

  function _findSelectedToolOption() {
    if (!_formData.execution_source || !_formData._tool_option_id) return null;
    return _toolOptions.find(function (item) {
      return item.source === _formData.execution_source && String(item.id) === String(_formData._tool_option_id);
    }) || null;
  }

  function _applyToolOptionValue(value) {
    var parts = String(value || '').split(':');
    if (parts.length !== 2) return;
    var source = parts[0];
    var id = parts[1];
    var option = _toolOptions.find(function (item) {
      return item.source === source && String(item.id) === String(id);
    });
    if (!option) return;

    var previousValue = (_formData.execution_source || '') + ':' + (_formData._tool_option_id || '');
    var nextValue = option.source + ':' + option.id;
    _formData._tool_option_id = option.id;
    _formData.execution_source = option.source;
    _formData.tool_package_id = option.tool_package_id || null;
    _formData.capability_id = option.capability_id || null;
    _formData.template_id = option.template_id || null;
    _formData.source_snapshot = option.source_snapshot || {};
    _formData.tool_params = previousValue && previousValue !== ':' && previousValue !== nextValue ? {} : (_formData.tool_params || {});
    if (previousValue !== nextValue) _formData.distribution_check = null;
    _formData.runtime = _resolveRuntimeForOption(option);
  }

  // ── 事件绑定 ──────────────────────────────────────────────────────────
  function _bindEvents() {
    // Runtime 选项
    _bindOptionGroup('sc-wiz-runtime', function (val) { _formData.runtime = val; });
    _bindOptionGroup('sc-wiz-target', function (val) {
      _formData.target_type = val;
      _formData.distribution_check = null;
      _render();
    });
    _bindOptionGroup('sc-wiz-pod-target-mode', function (val) {
      _formData.target_config = _buildStructuredTarget(val, _formData.target_config || {});
      _formData.distribution_check = null;
      _render();
    });
    _bindOptionGroup('sc-wiz-script-source', function (val) {
      _formData.script_source = val;
      if (val !== 'tool_option') {
        _clearToolOptionSelection();
      }
      if (val === 'tool_option') _ensureToolOptionsLoaded();
      _syncStep2SourceAreas();
    });
    _bindOptionGroup('sc-wiz-schedule', function (val) {
      _formData.schedule_type = val;
      _render();
    });

    var toolOptionSelect = document.getElementById('sc-wiz-tool-option');
    if (toolOptionSelect) {
      toolOptionSelect.onchange = function () {
        _applyToolOptionValue(this.value);
        _render();
      };
    }

    var toolOptionSearch = document.getElementById('sc-wiz-tool-option-search');
    if (toolOptionSearch) {
      toolOptionSearch.oninput = function () {
        var value = this.value || '';
        if (_toolOptionsSearchTimer) clearTimeout(_toolOptionsSearchTimer);
        _toolOptionsSearchTimer = setTimeout(function () {
          _toolOptionsLoaded = false;
          _ensureToolOptionsLoaded(value);
        }, 300);
      };
    }

    // 文件上传
    var fileInput = document.getElementById('sc-wiz-file-input');
    if (fileInput) {
      fileInput.onchange = function () {
        var file = this.files[0];
        if (!file) return;
        _formData.uploaded_file_name = file.name;
        var nameEl = document.getElementById('sc-wiz-file-name');
        if (nameEl) { nameEl.textContent = '已选择: ' + file.name + ' (' + (file.size / 1024).toFixed(1) + ' KB)'; nameEl.style.display = ''; }
        var reader = new FileReader();
        reader.onload = function (e) {
          _formData.script_content = e.target.result;
          var scriptEl = document.getElementById('sc-wiz-script');
          if (scriptEl) scriptEl.value = _formData.script_content;
        };
        reader.readAsText(file);
      };
    }

    // Cron 快捷标签
    var cronQuick = document.getElementById('sc-wiz-cron-quick');
    if (cronQuick) {
      cronQuick.onclick = function (e) {
        var tag = e.target.closest('.sc-cron-tag');
        if (!tag) return;
        var expr = tag.dataset.expr;
        _formData.cron_expr = expr;
        var input = document.getElementById('sc-wiz-cron');
        if (input) input.value = expr;
        cronQuick.querySelectorAll('.sc-cron-tag').forEach(function (t) { t.classList.remove('active'); });
        tag.classList.add('active');
        var preview = document.getElementById('sc-wiz-next-run');
        if (preview) preview.textContent = '下次执行: ' + _cronNextPreview(expr);
      };
    }
  }

  function _bindOptionGroup(id, onChange) {
    var el = document.getElementById(id);
    if (!el) return;
    el.onclick = function (e) {
      var btn = e.target.closest('.sc-option-btn');
      if (!btn) return;
      if (btn.dataset.disabled === '1') {
        if (typeof toast === 'function') toast('当前版本暂不支持 Cron 落库，请先使用固定间隔', 'warning');
        return;
      }
      el.querySelectorAll('.sc-option-btn').forEach(function (b) { b.classList.remove('active'); });
      btn.classList.add('active');
      if (onChange) onChange(btn.dataset.val);
    };
  }

  // ── 步骤导航 ──────────────────────────────────────────────────────────
  window.scWizardNext = function () {
    _collectStepData();
    if (_step === 1 && !_formData.name.trim()) {
      alert('请输入任务名称');
      return;
    }
    if (_step === 2 && _formData.script_source === 'tool_option' && !_formData._tool_option_id) {
      alert('请选择工具箱工具、诊断能力或脚本模板');
      return;
    }
    if (_step < 3) { _step++; _render(); }
  };

  window.scWizardPrev = function () {
    _collectStepData();
    if (_step > 1) { _step--; _render(); }
  };

  function _collectStepData() {
    if (_step === 1) {
      var nameEl = document.getElementById('sc-wiz-name');
      var descEl = document.getElementById('sc-wiz-desc');
      var timeoutEl = document.getElementById('sc-wiz-timeout');
      var configEl = document.getElementById('sc-wiz-target-config');
      if (nameEl) _formData.name = nameEl.value;
      if (descEl) _formData.description = descEl.value;
      if (timeoutEl) _formData.timeout_seconds = parseInt(timeoutEl.value, 10) || 300;
      if (_formData.target_type === 'pod') {
        var mode = _targetMode(_formData.target_config || {});
        var nextStructuredTarget = _collectStructuredTarget(mode);
        if (JSON.stringify(nextStructuredTarget) !== JSON.stringify(_formData.target_config || {})) {
          _formData.distribution_check = null;
        }
        _formData.target_config = nextStructuredTarget;
      } else if (configEl) {
        try {
          var nextTargetConfig = JSON.parse(configEl.value);
          if (JSON.stringify(nextTargetConfig) !== JSON.stringify(_formData.target_config || {})) {
            _formData.distribution_check = null;
          }
          _formData.target_config = nextTargetConfig;
        } catch (_) {}
      }
    }
    if (_step === 2) {
      var scriptEl = document.getElementById('sc-wiz-script');
      if (scriptEl) _formData.script_content = scriptEl.value;
      var aiPromptEl = document.getElementById('sc-wiz-ai-prompt');
      if (aiPromptEl) _formData.ai_script_prompt = aiPromptEl.value;
      var toolOptionSelect = document.getElementById('sc-wiz-tool-option');
      if (toolOptionSelect && toolOptionSelect.value) {
        _applyToolOptionValue(toolOptionSelect.value);
      }
      _formData.tool_params = _collectToolParams();
      // 路径模式
      if (_formData.script_source === 'path') {
        var pathEl = document.getElementById('sc-wiz-tool-path');
        if (pathEl) _formData.tool_path = pathEl.value;
      }
      // 收集环境变量
      var envRows = document.querySelectorAll('#sc-wiz-env-list .sc-env-row');
      var envs = [];
      envRows.forEach(function (row) {
        var k = row.querySelector('.sc-env-key');
        var v = row.querySelector('.sc-env-val');
        if (k && v && k.value.trim()) envs.push({ key: k.value.trim(), val: v.value });
      });
      _formData._envs = envs;
    }
    if (_step === 3) {
      var cronEl = document.getElementById('sc-wiz-cron');
      var intervalEl = document.getElementById('sc-wiz-interval');
      if (cronEl) _formData.cron_expr = cronEl.value;
      if (intervalEl) _formData.interval_seconds = parseInt(intervalEl.value, 10) || 3600;
    }
  }

  window.scWizardAddEnv = function () {
    if (!_formData._envs) _formData._envs = [];
    _formData._envs.push({ key: '', val: '' });
    var list = document.getElementById('sc-wiz-env-list');
    if (list) list.innerHTML = _renderEnvRows();
  };

  window.scWizardUpdateScriptRisk = function (value) {
    _formData.script_content = value || '';
    var notice = document.getElementById('sc-wiz-readonly-policy');
    if (notice) notice.outerHTML = _renderInlineScriptRiskNotice();
  };

  window.scWizardCheckToolDistribution = async function () {
    _collectStepData();
    var option = _findSelectedToolOption();
    if (!option || option.source !== 'tool_package') {
      if (typeof toast === 'function') toast('请选择工具箱工具后再检查分发状态', 'warn');
      return;
    }
    var target = _formData.target_config || {};
    if (_formData.target_type !== 'pod' || !target.cluster_name || !target.namespace || !(target.pod_name || target.service_name)) {
      if (typeof toast === 'function') toast('请先在 Step 1 填写 Pod 或服务目标', 'warn');
      return;
    }
    var packageId = option.tool_package_id || _formData.tool_package_id || option.id;
    var snapshot = option.source_snapshot || {};
    try {
      _formData.distribution_check = {
        status: 'checking',
        message: '正在检查工具包分发状态...',
      };
      _render();
      var result = null;
      if (target.service_name) {
        result = await _preflightDraftToolTask(option, target);
      } else {
        var params = new URLSearchParams();
        params.set('cluster_name', target.cluster_name || '');
        params.set('namespace', target.namespace || '');
        params.set('pod_name', target.pod_name || '');
        if (target.container) params.set('container', target.container);
        params.set('install_path', option.install_path || snapshot.install_path || '');
        if (snapshot.sha256) params.set('sha256', snapshot.sha256);
        result = await safeGet('/tasks/tool-packages/' + encodeURIComponent(packageId) + '/distribution-status?' + params.toString(), {});
      }
      _formData.distribution_check = result;
      _render();
      if (typeof toast === 'function') {
        toast(result.distributed && result.status === 'ready' ? '工具包已分发，可执行' : (result.message || '工具包未就绪'), result.distributed && result.status === 'ready' ? 'success' : 'warn');
      }
    } catch (e) {
      _formData.distribution_check = {
        status: 'failed',
        message: e.message || '分发预检失败',
      };
      _render();
    }
  };

  async function _preflightDraftToolTask(option, target) {
    var payload = {
      execution_mode: 'pod',
      target: target || {},
      execution_source: 'tool_package',
      tool_package_id: option.tool_package_id || _formData.tool_package_id || option.id,
      source_snapshot: option.source_snapshot || {},
      tool_params: _formData.tool_params || {},
    };
    var result = await safePost('/tasks/definitions/preflight', payload, 120000);
    var distribution = result && result.distribution ? result.distribution : result;
    return Object.assign({}, distribution || {}, {
      can_run: !!(result && result.can_run),
      status: (result && result.status) || (distribution && distribution.status) || 'missing',
      message: (result && result.message) || (distribution && distribution.message) || '任务预检未通过',
      target: (result && result.target) || target || {},
      target_text: distribution && distribution.target_text
        ? distribution.target_text
        : _targetText((result && result.target) || target || {}),
    });
  }

  window.scWizardGenerateScript = async function () {
    _collectStepData();
    var prompt = String(_formData.ai_script_prompt || '').trim();
    if (!prompt) {
      alert('请先用自然语言描述希望生成的任务脚本');
      return;
    }

    var runtime = _formData.runtime === 'python' ? 'python' : 'shell';
    var targetType = _formData.target_type || 'node';
    var targetText = '{}';
    try { targetText = JSON.stringify(_formData.target_config || {}, null, 2); } catch (_) {}

    var btn = document.getElementById('sc-wiz-ai-generate');
    var oldText = btn ? btn.textContent : '';
    if (btn) {
      btn.disabled = true;
      btn.textContent = '生成中...';
    }

    try {
      var result = await safePost('/ai/chat', {
        stream: false,
        messages: [
          {
            role: 'system',
            content: [
              '你是 Kubernetes 在线 JVM 诊断平台的任务脚本生成助手。',
              '根据用户自然语言描述生成一个可直接执行的任务脚本。',
              '只返回脚本代码，不要 Markdown，不要解释，不要代码围栏。',
              '默认禁止破坏性操作：不要删除业务文件、不要 kill 进程、不要修改 JVM 参数、不要长期后台运行。',
              '脚本应优先只读采集证据，输出清晰分段，失败时给出可读错误。',
              runtime === 'python'
                ? '运行时是 Python，尽量只使用标准库。'
                : '运行时是 Shell，尽量兼容 POSIX sh；如果需要 bash 特性请显式写 shebang。'
            ].join('\n')
          },
          {
            role: 'user',
            content: [
              '任务描述：',
              prompt,
              '',
              '执行位置：' + targetType,
              '目标配置 JSON：',
              targetText,
              '',
              '请生成 ' + runtime + ' 脚本。'
            ].join('\n')
          }
        ]
      }, 120000);

      var content = result && result.choices && result.choices[0] && result.choices[0].message
        ? result.choices[0].message.content
        : '';
      content = _extractScriptContent(content);
      if (!content) throw new Error('模型未返回脚本内容');

      _formData.script_source = 'inline';
      _formData.execution_source = 'inline_script';
      _clearToolOptionSelection();
      _formData.script_content = content;
      _render();
      if (typeof toast === 'function') toast('AI 已生成脚本，请审核后继续', 'success');
    } catch (e) {
      if (typeof toast === 'function') toast('AI 生成失败：' + e.message, 'err');
      else alert('AI 生成失败：' + e.message);
    } finally {
      if (btn) {
        btn.disabled = false;
        btn.textContent = oldText || 'AI 生成脚本';
      }
    }
  };

  // ── 提交 ──────────────────────────────────────────────────────────────
  window.scWizardSubmit = async function () {
    _collectStepData();
    if (!_formData.name.trim()) { alert('请输入任务名称'); return; }
    if (_formData.script_source === 'tool_option' && !_formData._tool_option_id) {
      alert('请选择工具箱工具、诊断能力或脚本模板');
      return;
    }
    var selectedOption = _findSelectedToolOption();
    if (_requiresRiskConfirm(selectedOption)) {
      var riskLevel = selectedOption.risk_level || 'high';
      if (!confirm('当前选择的是 ' + riskLevel + ' 风险工具/能力，执行前可能影响线上 JVM 或 Pod。确认继续创建任务？')) return;
    }

    var runtime = (_formData.runtime === 'python') ? 'python' : 'shell';
    var executionMode = _formData.target_type === 'pod' ? 'pod' : 'node';
    var scriptBody = _formData.script_content || '';
    var executionSource = 'inline_script';
    if (_formData.script_source === 'path') {
      scriptBody = _buildPathScript(_formData.tool_path || '');
    } else if (_formData.script_source === 'tool_option') {
      executionSource = _formData.execution_source || 'tool_package';
      scriptBody = '';
    }
    var readonlyPolicy = null;
    if (executionSource === 'inline_script') {
      readonlyPolicy = _assessInlineScriptRisk(scriptBody);
      if (readonlyPolicy.level === 'block') {
        alert('脚本未通过只读策略校验：' + readonlyPolicy.hits.join('、') + '。请删除高风险命令后再创建任务。');
        return;
      }
      if (readonlyPolicy.level === 'warn') {
        var warningText = readonlyPolicy.hits.length ? readonlyPolicy.hits.join('、') : '潜在非只读动作';
        if (!confirm('脚本命中风险规则：' + warningText + '。请确认这是受控采集动作，并已人工审核，是否继续创建任务？')) return;
      }
    }

    if (_formData.schedule_type === 'cron') {
      alert('当前版本暂不支持 Cron 落库，请先使用固定间隔；Cron 会作为 P1 调度能力接入。');
      return;
    }

    var payload = {
      name: _formData.name,
      execution_mode: executionMode,
      target_type: _formData.target_type || (executionMode === 'pod' ? 'pod' : 'node'),
      runtime: runtime,
      target: executionMode === 'pod' ? (_formData.target_config || {}) : {},
      template_id: _formData.template_id || null,
      script_body: scriptBody,
      timeout_seconds: _formData.timeout_seconds,
      execution_source: executionSource,
      tool_package_id: _formData.tool_package_id || null,
      tool_artifact_id: _formData.tool_artifact_id || (selectedOption && selectedOption.tool_artifact_id) || null,
      capability_id: _formData.capability_id || null,
      source_snapshot: _formData.source_snapshot || {},
      tool_option: selectedOption || null,
      tool_params: _formData.tool_params || {},
      params: {
        description: _formData.description || '',
        scheduler_wizard: {
          script_source: _formData.script_source,
          uploaded_file_name: _formData.uploaded_file_name || '',
          tool_path: _formData.tool_path || '',
          schedule_type: _formData.schedule_type || 'none',
          cron_expr: _formData.cron_expr || '',
          interval_seconds: _formData.interval_seconds || 0,
        },
        readonly_policy: readonlyPolicy,
      },
    };

    try {
      var isEditing = !!_formData.id;
      var result = isEditing
        ? await safePut('/tasks/definitions/' + encodeURIComponent(_formData.id), payload)
        : await safePost('/tasks/definitions', payload);
      var taskId = (result && result.id) || _formData.id;
      if (taskId && _formData.schedule_type === 'interval') {
        var schedulePayload = {
          name: (_formData.name || 'task') + ' 调度',
          interval_seconds: _formData.interval_seconds || 3600,
          status: 'active',
        };
        if (_formData.schedule_id) {
          await safePut('/tasks/schedules/' + encodeURIComponent(_formData.schedule_id), schedulePayload);
        } else {
          await safePost('/tasks/schedules', Object.assign({
            task_id: Number(taskId),
            schedule_config: {
              source: 'scheduler_wizard',
              schedule_type: 'interval',
            },
          }, schedulePayload));
        }
      } else if (_formData.schedule_id) {
        await safePut('/tasks/schedules/' + encodeURIComponent(_formData.schedule_id), { status: 'paused' });
      }
      scCloseWizard();
      if (typeof scLoadTasks === 'function') scLoadTasks();
      if (typeof loadTaskCenter === 'function') loadTaskCenter();
      if (typeof toast === 'function') toast(_formData.id ? '任务已更新' : '任务已创建', 'success');
    } catch (e) {
      alert('操作失败: ' + e.message);
    }
  };

  // ── 工具 ──────────────────────────────────────────────────────────────
  function _buildPathScript(path) {
    path = String(path || '').trim();
    if (!path) return '';
    var quoted = path.replace(/'/g, "'\\''");
    return "set -e\nTOOL_PATH='" + quoted + "'\nif [ -x \"$TOOL_PATH\" ]; then\n  \"$TOOL_PATH\"\nelse\n  sh \"$TOOL_PATH\"\nfi\n";
  }

  function _collectStructuredTarget(mode) {
    var values = {};
    document.querySelectorAll('.sc-wiz-target-input').forEach(function (input) {
      var key = input.getAttribute('data-target-key');
      if (key) values[key] = input.value.trim();
    });
    return _buildStructuredTarget(mode, values);
  }

  function _buildStructuredTarget(mode, values) {
    values = values || {};
    var target = {
      cluster_name: values.cluster_name || values.cluster || '',
      namespace: values.namespace || 'default',
      container: values.container || '',
    };
    if (mode === 'service') {
      target.target_mode = 'service';
      target.service_name = values.service_name || values.service || '';
      if (values.label_selector || values.selector) target.label_selector = values.label_selector || values.selector;
    } else {
      target.target_mode = 'pod';
      target.pod_name = values.pod_name || values.pod || '';
    }
    return target;
  }

  function _targetText(target) {
    target = target || {};
    return [
      target.cluster_name || target.cluster || '-',
      target.namespace || 'default',
      target.pod_name || target.pod || target.service_name || target.service || '-',
      target.container || '',
    ].filter(Boolean).join('/');
  }

  function _collectToolParams() {
    var params = Object.assign({}, _formData.tool_params || {});
    var inputs = document.querySelectorAll('#sc-wiz-tool-params .sc-tool-param-input');
    inputs.forEach(function (input) {
      var key = input.getAttribute('data-param-key');
      if (!key) return;
      if (input.getAttribute('data-param-type') === 'boolean' || input.type === 'checkbox') {
        params[key] = !!input.checked;
      } else if (input.type === 'number') {
        params[key] = input.value === '' ? null : Number(input.value);
      } else {
        params[key] = input.value;
      }
    });
    return params;
  }

  function _extractScriptContent(content) {
    content = String(content || '').trim();
    var fence = content.match(/```(?:bash|sh|shell|python|py)?\s*([\s\S]*?)```/i);
    if (fence && fence[1]) return fence[1].trim();
    return content;
  }

  function _clearToolOptionSelection() {
    _formData._tool_option_id = null;
    _formData.tool_package_id = null;
    _formData.capability_id = null;
    _formData.template_id = null;
    _formData.source_snapshot = {};
    _formData.tool_params = {};
    _formData.distribution_check = null;
    _formData.execution_source = 'inline_script';
  }

  function _resolveRuntimeForOption(option) {
    if (!option) return _formData.runtime || 'shell';
    if (option.runtime === 'python' || option.runtime === 'shell') return option.runtime;
    if (option.source === 'tool_package' || option.source === 'diagnosis_capability' || option.source === 'script_template') {
      return 'shell';
    }
    return _formData.runtime || 'shell';
  }

  function _requiresRiskConfirm(option) {
    if (!option) return false;
    var risk = String(option.risk_level || '').toLowerCase();
    return risk === 'high' || risk === 'critical';
  }

  function _esc(s) {
    var d = document.createElement('div');
    d.textContent = String(s);
    return d.innerHTML;
  }

  var _cronDescMap = {
    '0 * * * *': '每小时',
    '0 2 * * *': '每天凌晨 2:00',
    '0 9 * * 1': '每周一 9:00',
    '0 9 1 * *': '每月1号 9:00',
  };
  function _cronDesc(expr) { return _cronDescMap[expr] || expr; }

  function _cronNextPreview(expr) {
    var now = new Date();
    var parts = expr.split(' ');
    if (parts.length !== 5) return '(无法解析)';
    var next = new Date(now);
    var minute = parseInt(parts[0], 10);
    var hour = parseInt(parts[1], 10);
    if (!isNaN(minute)) next.setMinutes(minute);
    if (!isNaN(hour)) next.setHours(hour);
    next.setSeconds(0);
    if (next <= now) next.setDate(next.getDate() + 1);
    return next.toLocaleString('zh-CN') + ' (约 ' + Math.round((next - now) / 3600000) + ' 小时后)';
  }

})();
