/* Shared Session-backed intelligent diagnosis workbench. */
(function () {
  'use strict';

  var SCOPE_TYPES = ['service', 'workload', 'pod', 'node', 'cluster', 'incident'];
  var SCOPE_TYPE_LABELS = {
    service: '服务',
    workload: '工作负载',
    pod: 'Pod',
    node: '节点',
    cluster: '集群',
    incident: '故障事件'
  };
  var EVENT_TYPES = ['analysis', 'external_analysis', 'role_start', 'role_result', 'plan', 'need_confirmation', 'need_action', 'tool_start', 'evidence', 'failed', 'correlation', 'report', 'error'];
  var EVENT_LABELS = {
    analysis: '问题分析',
    external_analysis: '外部/集成 Agent 分析回传',
    role_start: '诊断角色开始分析',
    role_result: '诊断角色分析完成',
    plan: '诊断计划',
    need_confirmation: '等待人工确认',
    need_action: '需要人工处理',
    tool_start: '任务开始执行',
    evidence: '诊断证据已生成',
    failed: '执行失败',
    correlation: '证据关联完成',
    report: '报告已更新',
    action_retry: '补采决策',
    action_reconciliation_confirmed: '已人工核对任务未启动',
    report_generation_start: '开始生成报告',
    report_generation_failed: '报告生成失败',
    incident_comparison: '告警前后对比',
    incident_feedback: '人工处置决定',
    incident_cause: '人工确认根因',
    incident_verification: 'Pod 复测',
    service_verification: '服务复测',
    error: '诊断异常'
  };
  var SCOPE_LABELS = {
    scope_type: '目标类型',
    cluster_name: '集群',
    namespace: '命名空间',
    service_name: '服务名',
    workload_kind: '工作负载类型',
    workload_name: '工作负载名称',
    pod_name: 'Pod',
    node_name: '节点',
    incident_id: '事件 ID'
  };
  var SCENARIOS = [
    {id:'cpu', label:'CPU 突增', prompt:'CPU 升高，请区分流量增长、容器限流、GC 与业务线程热点，列出证据和排除依据。',
      check:'对照异常前后的请求量、CPU 限额和受限周期，比较同版本副本。',
      evidence:'按线程 CPU 增量定位繁忙线程，核对线程栈；仍不明确时评估短时 CPU 采样。',
      caution:'单次利用率不能证明热点，采样前确认开销和停止条件。'},
    {id:'memory', label:'内存上涨', prompt:'内存上涨，请区分 Java 堆、堆外内存与容器占用，检查 GC 后基线和重启记录。',
      check:'查看容器内存限额、工作集趋势和 OOM 事件，核对 JVM 启动时间。',
      evidence:'比较多次 GC 后堆占用、直接内存和线程数量，标出持续增长的部分。',
      caution:'RSS 上涨不能证明泄漏。堆转储可能暂停应用并写入敏感数据，先核对磁盘与审批。'},
    {id:'gc', label:'GC 异常', prompt:'GC 异常，请分析暂停时长、回收频率、分配速率与回收后堆占用的关系。',
      check:'确认收集器和进程启动时间，将暂停窗口与接口延迟对齐。',
      evidence:'优先使用已有 GC 日志，比较各代回收前后占用和分配速率。',
      caution:'暂停时长不能替代 GC CPU 占比，避免为取证主动触发 Full GC。'},
    {id:'threads', label:'线程阻塞', prompt:'请求线程阻塞，请区分锁竞争、线程池耗尽与下游等待，定位持锁者或等待位置。',
      check:'核对阻塞线程趋势、线程池队列和下游超时。',
      evidence:'对比同一 JVM 多个时点的线程栈，沿锁标识查找持有者和等待链。',
      caution:'线程总数不代表阻塞数，单份线程栈不能证明持续竞争。'},
    {id:'latency', label:'接口变慢', prompt:'接口变慢，请结合请求量、延迟分位数、错误率与下游调用耗时定位瓶颈。',
      check:'补充接口路径和异常时段，按相同路由、版本和流量对照健康副本。',
      evidence:'先查慢请求链路和下游耗时，再对齐 GC 暂停、排队与锁等待。',
      caution:'平均值无法还原 P95，方法跟踪需要限制类、方法和次数。'}
  ];

  var connectionDrafts = new Map();

  function draftKey(scope) {
    var target = parseObject(scope && scope.runtime_target);
    return target.connection_id ? JSON.stringify([scopeKey(scope),runtimeAnchorKey(scope),target.java_pid || '']) : '';
  }

  function chooseScenario(item) {
    var prior = state.scenario;
    if (!state.problem.trim() || (prior && state.problem === prior.prompt)) state.problem = item.prompt;
    state.scenario = item;
    notify();
  }

  function scenarioGuide(item) {
    var panel = el('div', 'diagnosis-scenario-guide');
    panel.setAttribute('aria-live', 'polite');
    [['先核对',item.check],['再取证',item.evidence],['注意',item.caution]].forEach(function (row) {
      var line = el('div', '');
      line.appendChild(el('strong', '', row[0]));
      line.appendChild(el('span', '', row[1]));
      panel.appendChild(line);
    });
    if (state.problem !== item.prompt && !state.problem.includes(item.prompt)) {
      panel.appendChild(button('将排查要求追加到描述', function () {
        if (!state.problem.includes(item.prompt)) state.problem = [state.problem.trim(),item.prompt].filter(Boolean).join('\n');
        notify();
      }, 'diagnosis-agent-button'));
    }
    return panel;
  }

  var state = {
    sessionId: null,
    scope: { scope_type: 'service', cluster_name: '', namespace: '', service_name: '', runtime_target: {} },
    runtimeTarget: {},
    problem: '',
    analysis: null,
    plan: null,
    events: [],
    evidenceItems: [],
    timelineLimit: 20,
    decisionsOnly: false,
    evidenceSignature: '',
    collectionReview: null,
    activeEvidenceId: null,
    correlation: null,
    correlationLoading: false,
    correlationError: '',
    correlationGeneration: 0,
    correlationOperationToken: null,
    correlationSessionId: null,
    correlationEvidenceSignature: '',
    correlationEventFloor: 0,
    correlationEventSequence: 0,
    runDetails: null,
    runArtifacts: [],
    loadingRunId: null,
    runLoadGeneration: 0,
    runLoadRunId: null,
    runLoadOperationToken: null,
    runLoadSessionId: null,
    runDetailsError: '',
    runArtifactsError: '',
    reports: [],
    activeReport: null,
    reportStatus: 'not_generated',
    lastSequence: 0,
    stableScope: false,
    loading: false,
    error: '',
    executingActionId: null,
    confirmingActionId: null,
    promoting: false,
    creatingMemory: false,
    loadingVersion: false,
    knowledge: [],
    activeTab: 'evidence',
    composerExpanded: true,
    mobileStage: 'process',
    mounts: [],
    subscribers: [],
    polling: null,
    advancingRun: false,
    runState: '',
    runReasonCode: '',
    requiredAction: '',
    runId: '',
    evidenceTerminal: false,
    evidenceStatus: '',
    evidenceMessage: '',
    eventKeys: {},
    actionStates: {},
    actionPlanRevision: '',
    operationToken: 0,
    followupDraft: '',
    sessions: [],
    sessionsLoading: false,
    sessionsError: '',
    switchingSessionId: null,
    deletingSessionId: null,
    pendingDeleteSessionId: null,
    sessionListGeneration: 0,
    sessionsCollapsed: false,
    sessionQuery: '',
    collapsedScopeGroups: {},
    proactiveBriefs: []
  };

  function refreshCurrentSession() {
    var sessionId = state.sessionId;
    if (!sessionId) return;
    var token = state.operationToken;
    Promise.all([
      streamEvents(token, sessionId),
      loadEvidence(token, sessionId),
      loadReports(token, sessionId)
    ]).catch(function () {});
  }

  function handleProactiveBrief(brief) {
    if (!brief || !brief.session_id) return;
    var exists = state.proactiveBriefs.some(function (item) { return item.session_id === brief.session_id; });
    if (!exists) {
      state.proactiveBriefs = [brief].concat(state.proactiveBriefs).slice(0, 8);
      notify();
    }
  }

  try {
    window.addEventListener('proactive_diagnosis_brief', function (evt) {
      handleProactiveBrief(evt && evt.detail);
    });
    window.addEventListener('agent_session_update', function (evt) {
      var msg = evt && evt.detail;
      if (!msg || !msg.session_id || msg.session_id !== state.sessionId) return;
      refreshCurrentSession();
    });
    window.addEventListener('arthas_ws_restored', function () {
      refreshCurrentSession();
    });
    if (typeof BroadcastChannel === 'function') {
      var _proactiveBc = new BroadcastChannel('arthas-proactive-diagnosis');
      _proactiveBc.onmessage = function (evt) {
        if (evt && evt.data && evt.data.type === 'proactive_diagnosis_brief') {
          handleProactiveBrief(evt.data);
        }
      };
    }
  } catch (_) {}

  function safeText(value) {
    return value === null || value === undefined ? '' : String(value);
  }

  function el(tag, className, value) {
    var node = document.createElement(tag);
    if (className) node.className = className;
    if (value !== undefined) node.textContent = safeText(value);
    return node;
  }

  function button(label, handler, className) {
    var node = el('button', className || 'diagnosis-agent-button', label);
    node.type = 'button';
    node.setAttribute('aria-label', label);
    node.addEventListener('click', handler);
    return node;
  }

  function notify() {
    state.mounts = state.mounts.filter(function (mount) { return mount && mount.isConnected; });
    state.mounts.forEach(renderMount);
    state.subscribers.slice().forEach(function (listener) { listener(state); });
  }

  function error(message) {
    state.error = safeText(message);
    notify();
  }

  async function request(url, options) {
    var config = options || {};
    var response = await fetch(url, {
      method: config.method || 'GET',
      credentials: 'include',
      headers: { 'Content-Type': 'application/json' },
      body: config.body === undefined ? undefined : JSON.stringify(config.body)
    });
    var data = await response.json().catch(function () { return {}; });
    if (!response.ok || data.success === false) {
      var failure = new Error(data.error || data.message || ('HTTP ' + response.status));
      failure.data = data;
      failure.status = response.status;
      throw failure;
    }
    return data;
  }

  function scopeFields(type) {
    var common = ['cluster_name'];
    if (type === 'service') return common.concat(['namespace', 'service_name']);
    if (type === 'workload') return common.concat(['namespace', 'workload_kind', 'workload_name']);
    if (type === 'pod') return common.concat(['namespace', 'pod_name']);
    if (type === 'node') return common.concat(['node_name']);
    if (type === 'incident') return common.concat(['incident_id']);
    return common;
  }

  function requiredScopeFields(scope) {
    return scopeFields(scope.scope_type).filter(function (field) {
      return field !== 'cluster_name' || scope.scope_type !== 'incident';
    });
  }

  function parseObject(value) {
    if (typeof value !== 'string') return value && typeof value === 'object' ? value : {};
    try { return JSON.parse(value); } catch (_) { return {}; }
  }

  function normalizeScope(input) {
    var raw = input && (input.scope || input) || {};
    var source = typeof raw === 'string' ? parseObject(raw) : raw;
    var type = SCOPE_TYPES.indexOf(source.scope_type) >= 0 ? source.scope_type : 'service';
    var scope = {
      scope_type: type,
      cluster_name: source.cluster_name || source.cluster || '',
      namespace: source.namespace || '',
      service_name: source.service_name || '',
      workload_kind: source.workload_kind || '',
      workload_name: source.workload_name || '',
      pod_name: source.pod_name || '',
      container_name: source.container_name || source.container || parseObject(source.runtime_target).container_name || '',
      node_name: source.node_name || '',
      incident_id: source.incident_id || '',
      runtime_target: parseObject(source.runtime_target),
      metadata: parseObject(source.metadata)
    };
    if (type === 'pod' && source.pod_uid) scope.pod_uid = source.pod_uid;
    var identifier = source.identifier || '';
    var target = { service: 'service_name', workload: 'workload_name', pod: 'pod_name', node: 'node_name', incident: 'incident_id' }[type];
    if (target && !scope[target]) scope[target] = identifier;
    return scope;
  }

  function scopeKey(scope) {
    return [scope.scope_type].concat(scopeFields(scope.scope_type).map(function (field) { return scope[field] || ''; })).join('|');
  }

  function runtimeAnchorKey(scope) {
    var target = parseObject(scope && scope.runtime_target);
    return [target.connection_id || '', scope && scope.container_name || target.container_name || '',
      scope && scope.pod_uid || target.pod_uid || ''].join('|');
  }

  function sameDiagnosisContext(left, right) {
    if (scopeKey(left) !== scopeKey(right)) return false;
    if (left.scope_type !== 'pod' && right.scope_type !== 'pod') return true;
    return runtimeAnchorKey(left) === runtimeAnchorKey(right);
  }

  function validateScope(scope) {
    var missing = requiredScopeFields(scope).filter(function (field) { return !safeText(scope[field]).trim(); });
    if (missing.length) throw new Error('请填写范围字段：' + missing.map(function (field) { return SCOPE_LABELS[field] || field; }).join('、'));
  }

  function scopeIdentity(scope) {
    if (scope.scope_type === 'service') return scope.service_name || '未选择服务';
    if (scope.scope_type === 'workload') return [scope.workload_kind, scope.workload_name].filter(Boolean).join('/') || '未选择工作负载';
    if (scope.scope_type === 'pod') return scope.pod_name || '未选择 Pod';
    if (scope.scope_type === 'node') return scope.node_name || '未选择节点';
    if (scope.scope_type === 'incident') return scope.incident_id || '未选择事件';
    return scope.cluster_name || '未选择集群';
  }

  function scopePath(scope) {
    return [scope.scope_type, scope.cluster_name, scope.namespace, scopeIdentity(scope)].filter(Boolean).join(' / ');
  }

  function parseSseFrames(raw) {
    return safeText(raw).split(/\r?\n\r?\n/).reduce(function (events, frame) {
      var data = frame.split(/\r?\n/).filter(function (line) { return line.indexOf('data:') === 0; }).map(function (line) { return line.slice(5).trim(); }).join('\n');
      if (!data) return events;
      try { events.push(JSON.parse(data)); } catch (_) {}
      return events;
    }, []);
  }

  function addEvent(event) {
    var sequence = Number(event.sequence_no || event.sequence || event.seq || 0);
    var actionId = eventActionId(event);
    var eventRevision = eventPlanRevision(event) || state.actionPlanRevision;
    var key = sequence
      ? 'sequence:' + sequence
      : (event.event_id || (actionId ? 'plan:' + eventRevision + '|action:' + actionId + '|type:' + safeText(event.type) + '|status:' + safeText(event.status || event.payload && event.payload.status) + '|run:' + safeText(event.run_id || event.payload && event.payload.run_id) : JSON.stringify(event)));
    if (state.eventKeys[key]) return false;
    state.eventKeys[key] = true;
    var normalized = Object.assign({}, event, {
      sequence_no: sequence,
      plan_revision: eventRevision,
      payload: event.payload && typeof event.payload === 'object' ? event.payload : {}
    });
    state.events.push(normalized);
    state.lastSequence = Math.max(state.lastSequence, sequence);
    recordActionState(normalized);
    if (normalized.type === 'analysis') state.analysis = normalized.payload;
    if (normalized.type === 'plan') {
      var previousPlanId = currentPlanId();
      adoptPlan(normalized.payload.plan || normalized.payload);
      if (currentPlanId() !== previousPlanId) {
        state.correlationEventFloor = Math.max(state.correlationEventFloor, sequence);
        clearCorrelation();
        restoreCorrelationFromEvents();
      }
    }
    if (normalized.type === 'correlation') applyCorrelation(normalized.payload, sequence);
    return true;
  }

  function actionRunId(event, previous) {
    var payload = event.payload || {};
    return event.run_id || payload.run_id || event.profiler_task_id || payload.profiler_task_id || previous && previous.run_id || '';
  }

  function planRevision(plan) {
    var value = plan || {};
    var planId = safeText(value.plan_id || value.id).trim();
    var version = value.version !== undefined && value.version !== null
      ? safeText(value.version).trim()
      : safeText(value.plan_version || value.revision).trim();
    return planId || version ? 'plan:' + planId + '|version:' + version : '';
  }

  function eventPlanRevision(event) {
    if (event && event.plan_revision) return safeText(event.plan_revision).trim();
    var payload = event && event.payload && typeof event.payload === 'object' ? event.payload : {};
    var actionPlan = event && event.plan_id || payload.plan_id;
    if (event && event.action_id && actionPlan && actionPlan === currentPlanId() &&
        !event.plan_version && !event.version && !payload.plan_version && !payload.version &&
        !event.plan && !payload.plan) return state.actionPlanRevision;
    return planRevision({
      plan_id: event && (event.plan_id || event.plan && event.plan.plan_id) || payload.plan_id || payload.plan && payload.plan.plan_id,
      version: event && (event.plan_version || event.version || event.plan && event.plan.version) || payload.plan_version || payload.version || payload.plan && payload.plan.version
    });
  }

  function adoptPlan(plan) {
    var nextPlan = plan || {};
    var nextRevision = planRevision(nextPlan);
    if (nextRevision && nextRevision !== state.actionPlanRevision) {
      state.actionStates = {};
      state.actionPlanRevision = nextRevision;
    }
    state.plan = nextPlan;
  }

  function recordActionState(event) {
    var actionId = eventActionId(event);
    if (!actionId) return;
    var previous = state.actionStates[actionId] || {};
    var revision = event.plan_revision || eventPlanRevision(event) || state.actionPlanRevision;
    if (revision && state.actionPlanRevision && revision !== state.actionPlanRevision) return;
    var sequence = Number(event.sequence_no || event.sequence || event.seq || 0);
    var attempt = actionEventAttempt(event, actionId, sequence);
    if (attempt < (previous.attempt || 1)) return;
    if (attempt === (previous.attempt || 1) && sequence && previous.sequence && sequence < previous.sequence) return;
    var payload = event.payload || {};
    var type = safeText(event.type).toLowerCase();
    var status = safeText(event.status || payload.status).toLowerCase();
    var next = null;
    if (type === 'action_retry') next = 'pending';
    if (type === 'need_confirmation' || type === 'need_action') next = 'pending';
    if (type === 'tool_start' || type === 'running' || status === 'running' || payload.running === true) next = 'running';
    if (type === 'evidence' || type === 'failed' || (type === 'error' && actionId) || status === 'failed') next = 'terminal';
    if (!next) return;
    var ranks = { idle: 0, pending: 1, running: 2, terminal: 3 };
    if (attempt === (previous.attempt || 1) && ranks[next] < ranks[previous.state || 'idle']) return;
    if (attempt > (previous.attempt || 1)) previous = {};
    state.actionStates[actionId] = {
      action_id: actionId,
      attempt: attempt,
      state: next,
      sequence: sequence || previous.sequence || 0,
      run_id: actionRunId(event, previous),
      profiler_task_id: event.profiler_task_id || payload.profiler_task_id || previous.profiler_task_id || '',
      outcome: next === 'terminal' ? (previous.state === 'terminal' && previous.outcome ? previous.outcome : (type === 'failed' || type === 'error' || status === 'failed' ? 'failed' : 'success')) : '',
      reason: payload.reason || event.reason || previous.reason || '',
      plan_revision: revision
    };
  }

  function setActionRunning(actionId, data) {
    if (!actionId) return;
    var previous = state.actionStates[actionId] || {};
    if (previous.state === 'terminal') return;
    var payload = data || {};
    state.actionStates[actionId] = {
      action_id: actionId,
      attempt: previous.attempt || 1,
      state: 'running',
      sequence: previous.sequence || 0,
      run_id: payload.run_id || payload.id || payload.profiler_task_id || previous.run_id || '',
      profiler_task_id: payload.profiler_task_id || previous.profiler_task_id || '',
      outcome: '',
      reason: previous.reason || '',
      plan_revision: state.actionPlanRevision
    };
  }

  function actionStatus(actionId) {
    return state.actionStates[actionId] || { action_id: actionId || '', state: 'idle', attempt: 1, run_id: '', profiler_task_id: '', outcome: '' };
  }

  function actionEventAttempt(event, actionId, sequence) {
    var payload = event.payload && typeof event.payload === 'object' ? event.payload : {};
    var explicit = Number(payload.attempt || 0);
    if (explicit > 0) return explicit;
    var attempt = 1;
    state.events.forEach(function (marker) {
      var markerSequence = Number(marker.sequence_no || 0);
      if (marker.action_id !== actionId || marker.type !== 'action_retry' || markerSequence > sequence) return;
      attempt = Math.max(attempt, Number(marker.payload && marker.payload.attempt || 1));
    });
    return attempt;
  }

  function applyPlanResponse(data) {
    var response = data || {};
    adoptPlan(response.plan || response);
    (Array.isArray(response.execution_events) ? response.execution_events : []).forEach(addEvent);
    var pending = response.pending_confirmation;
    if (pending && pending.action_id && actionStatus(pending.action_id).state !== 'pending') {
      addEvent({
        event_id: 'pending_confirmation:' + state.actionPlanRevision + ':' + pending.action_id,
        type: 'need_confirmation',
        action_id: pending.action_id,
        plan_revision: state.actionPlanRevision,
        payload: pending
      });
    }
  }

  function runAdvancesAutomatically() {
    return ['planning', 'executing', 'waiting_run', 'reporting'].indexOf(state.runState) >= 0;
  }

  function applyRunResponse(data) {
    var response = data || {};
    if (response.plan || response.execution_events || response.pending_confirmation) applyPlanResponse(response);
    var run = response.run || {};
    if (!run.state) return run;
    state.runState = safeText(run.state);
    state.runReasonCode = safeText(run.reason_code);
    state.requiredAction = safeText(run.required_action);
    state.runId = safeText(run.run_id);
    if (['completed', 'completed_with_gaps'].indexOf(state.runState) >= 0 && state.activeReport) {
      state.activeTab = 'report';
      state.mobileStage = 'results';
    }
    if (!runAdvancesAutomatically()) stopPolling();
    notify();
    return run;
  }

  async function advanceRun(trigger, body) {
    var sessionId = state.sessionId;
    if (!sessionId || state.advancingRun) return null;
    var operationToken = state.operationToken;
    state.advancingRun = true;
    state.error = '';
    stopPolling();
    notify();
    try {
      var data = await request('/api/agent/sessions/' + encodeURIComponent(sessionId) + '/run', {
        method: 'POST',
        body: Object.assign({ trigger: trigger || 'start' }, body || {})
      });
      if (!sessionOperationIsCurrent(operationToken, sessionId)) return null;
      if (data.scope) applyResolvedScope(data.scope);
      if (trigger === 'retry_failed') state.reviewReportId = null;
      applyRunResponse(data);
      var results = await Promise.allSettled([
        streamEvents(operationToken, sessionId),
        loadReports(operationToken, sessionId),
        loadEvidence(operationToken, sessionId)
      ]);
      if (!sessionOperationIsCurrent(operationToken, sessionId)) return null;
      var failures = results.filter(function (result) { return result.status === 'rejected'; }).length;
      if (failures) state.error = '计划已生成，诊断运行已推进，但事件、报告或证据刷新失败；将自动重试同步。';
      if (runAdvancesAutomatically()) pollEvents(operationToken, sessionId);
      return data;
    } catch (reason) {
      if (!sessionOperationIsCurrent(operationToken, sessionId)) return null;
      if (reason.data) applyRunResponse(reason.data);
      state.error = reason.message || '自动诊断推进失败';
      throw reason;
    } finally {
      if (sessionOperationIsCurrent(operationToken, sessionId)) {
        state.advancingRun = false;
        notify();
      }
    }
  }

  function retryStep(step, sequence) {
    if (!Number.isSafeInteger(sequence) || sequence <= 0 ||
        actionStatus(step.action_id).sequence !== sequence || !planSteps().includes(step)) {
      return error('失败记录已变化，请刷新后核对。');
    }
    return advanceRun('retry_failed', {retry_sequence: sequence}).catch(function (reason) {
      var code = reason.data && reason.data.error;
      if (code === 'retry_superseded') error('失败记录已变化，请刷新后核对。');
      if (code === 'retry_action_running') error('已有任务运行中，请等待任务完成。');
      if (code === 'retry_evidence_already_present_or_uncertain') error('已有证据或步骤不可用，请核对计划及证据。');
    });
  }

  function retryFailed(reconciliation) {
    var body = reconciliation ? { reconciliation: reconciliation } : undefined;
    return advanceRun('retry_failed', body);
  }

  function requiredAction(event) {
    var payload = event && event.payload || {};
    return payload.action_required || payload.required_action || null;
  }

  function reconciliationActionId(event) {
    var action = requiredAction(event);
    if (!action || action.type !== 'reconcile_task_center_run') return '';
    return safeText(eventActionId(event) || action.action_id);
  }

  function requestReconciliationRetry(event) {
    var actionId = reconciliationActionId(event);
    if (!actionId || !state.sessionId || state.advancingRun) return;
    var sessionId = state.sessionId;
    var operationToken = state.operationToken;
    var host = overlayHost();
    if (!host) return;
    var backdrop = el('div', 'diagnosis-agent-dialog-backdrop');
    backdrop.setAttribute('data-agent-dialog', 'reconcile-task-run');
    var dialog = el('div', 'diagnosis-agent-dialog');
    dialog.setAttribute('role', 'dialog');
    dialog.setAttribute('aria-modal', 'true');
    dialog.setAttribute('aria-labelledby', 'diagnosis-agent-reconcile-title');
    dialog.setAttribute('aria-describedby', 'diagnosis-agent-reconcile-description');
    var title = el('h3', '', '人工核对 Task Center 运行');
    title.id = 'diagnosis-agent-reconcile-title';
    var description = el('p', '', 'Task Center 可能已提交任务，但 Agent 尚未绑定 run_id。请先核对是否已经启动；只有确认未启动后，才能重试，避免重复执行。');
    description.id = 'diagnosis-agent-reconcile-description';
    var actions = el('div', 'diagnosis-agent-dialog-actions');
    var cancel = button('取消', function () { backdrop.remove(); }, 'diagnosis-agent-button');
    cancel.setAttribute('data-agent-focus', 'dialog-cancel');
    var confirmButton = button('已核对未启动，重试执行', async function () {
      confirmButton.disabled = true;
      confirmButton.textContent = '正在提交核对结果…';
      try {
        await retryFailed({ action_id: actionId, outcome: 'not_started' });
        if (sessionOperationIsCurrent(operationToken, sessionId)) backdrop.remove();
      } catch (reason) {
        confirmButton.disabled = false;
        confirmButton.textContent = '已核对未启动，重试执行';
        showToast(reason.message || '核对结果提交失败');
      }
    }, 'diagnosis-agent-primary');
    confirmButton.setAttribute('data-agent-focus', 'dialog-confirm');
    actions.appendChild(cancel);
    actions.appendChild(confirmButton);
    dialog.appendChild(title);
    dialog.appendChild(description);
    dialog.appendChild(actions);
    backdrop.appendChild(dialog);
    backdrop.addEventListener('click', function (event) { if (event.target === backdrop) backdrop.remove(); });
    backdrop.addEventListener('keydown', function (event) {
      if (event.key === 'Escape') backdrop.remove();
    });
    host.appendChild(backdrop);
    cancel.focus();
  }

  function sessionOperationIsCurrent(operationToken, sessionId) {
    return operationToken === state.operationToken && sessionId === state.sessionId;
  }

  async function streamEvents(operationToken, sessionId) {
    operationToken = operationToken === undefined ? state.operationToken : operationToken;
    sessionId = sessionId || state.sessionId;
    if (!sessionId || !sessionOperationIsCurrent(operationToken, sessionId)) return [];
    var endpoint = '/api/agent/sessions/' + encodeURIComponent(sessionId) + '/events?after_sequence=' + encodeURIComponent(state.lastSequence || 0);
    var response = await fetch(endpoint, { credentials: 'include', headers: { 'Content-Type': 'application/json' } });
    if (!response.ok) throw new Error('事件流请求失败：HTTP ' + response.status);
    var raw = '';
    if (response.body && response.body.getReader) {
      var reader = response.body.getReader();
      var decoder = new TextDecoder();
      var read;
      while (!(read = await reader.read()).done) raw += decoder.decode(read.value, { stream: true });
      raw += decoder.decode();
    } else {
      raw = await response.text();
    }
    if (!sessionOperationIsCurrent(operationToken, sessionId)) return [];
    var events = parseSseFrames(raw);
    var changed = events.reduce(function (result, event) { return addEvent(event) || result; }, false);
    if (changed) notify();
    return events;
  }

  function stopPolling() {
    if (state.polling) {
      window.clearTimeout(state.polling);
      state.polling = null;
    }
  }

  function pollEvents(operationToken, sessionId) {
    operationToken = operationToken === undefined ? state.operationToken : operationToken;
    sessionId = sessionId || state.sessionId;
    stopPolling();
    if (!sessionId || !sessionOperationIsCurrent(operationToken, sessionId)) return;
    // 切换到新会话/重新轮询时，先清除上一次遗留的终态标记，避免误停新会话的轮询。
    state.evidenceTerminal = false;
    state.polling = window.setTimeout(function () {
      if (!sessionOperationIsCurrent(operationToken, sessionId)) return;
      Promise.all([streamEvents(operationToken, sessionId), loadEvidence(operationToken, sessionId)]).then(function () {
        if (sessionOperationIsCurrent(operationToken, sessionId) && runAdvancesAutomatically()) {
          return advanceRun('task_run_updated');
        }
        return null;
      }).catch(function (reason) {
        if (!sessionOperationIsCurrent(operationToken, sessionId)) return;
        state.error = reason.message;
        notify();
      }).finally(function () {
        if (sessionOperationIsCurrent(operationToken, sessionId) && !state.evidenceTerminal && (!state.runState || runAdvancesAutomatically())) pollEvents(operationToken, sessionId);
      });
    }, 3000);
  }

  function parseReport(item) {
    var content = item && item.report_json;
    if (typeof content === 'string') {
      try { content = JSON.parse(content); } catch (_) { content = {}; }
    }
    content = content && typeof content === 'object' ? content : {};
    return Object.assign({}, item || {}, content, {
      report_id: item && item.report_id,
      status: item && item.status || 'not_generated',
      error_message: item && item.error_message || content.error_message || ''
    });
  }

  function applyReports(data) {
    var statusInfo = data.status && typeof data.status === 'object' ? data.status : {};
    state.reportStatus = typeof data.status === 'string' ? data.status : (statusInfo.status || 'not_generated');
    state.reports = (data.reports || []).map(parseReport).sort(function (left, right) { return Number(left.version || 0) - Number(right.version || 0); });
    var authoritativeId = statusInfo.report_id || data.report_id;
    var latest = data.latest || state.reports.find(function (item) { return item.report_id === authoritativeId; }) || state.reports[state.reports.length - 1] || null;
    state.activeReport = latest ? parseReport(latest) : null;
    if (state.activeReport) state.reportStatus = state.activeReport.status || state.reportStatus;
    notify();
  }

  async function loadReports(operationToken, sessionId) {
    operationToken = operationToken === undefined ? state.operationToken : operationToken;
    sessionId = sessionId || state.sessionId;
    if (!sessionId || !sessionOperationIsCurrent(operationToken, sessionId)) return;
    var data = await request('/api/agent/sessions/' + encodeURIComponent(sessionId) + '/reports');
    if (sessionOperationIsCurrent(operationToken, sessionId)) applyReports(data);
  }

  async function selectReport(reportId) {
    state.activeTab = 'report';
    state.mobileStage = 'results';
    var local = state.reports.find(function (item) { return item.report_id === reportId; });
    if (local) {
      state.activeReport = local;
      notify();
      return;
    }
    var operationToken = state.operationToken;
    var sessionId = state.sessionId;
    state.loadingVersion = true;
    notify();
    try {
      var data = await request('/api/agent/sessions/' + encodeURIComponent(sessionId) + '/reports/' + encodeURIComponent(reportId));
      if (operationToken === state.operationToken && sessionId === state.sessionId) state.activeReport = parseReport(data.report);
    } finally {
      if (operationToken === state.operationToken && sessionId === state.sessionId) {
        state.loadingVersion = false;
        notify();
      }
    }
  }

  function applyEvidence(data) {
    var items = Array.isArray(data && data.evidence_items) ? data.evidence_items : data && data.evidence ? [data.evidence] : [];
    var normalizedItems = items.filter(function (item) { return item && item.evidence_id; }).map(function (item) {
      return Object.assign({}, item, {
        target_snapshot: item.target_snapshot && typeof item.target_snapshot === 'object' ? item.target_snapshot : {},
        scope_snapshot: item.scope_snapshot && typeof item.scope_snapshot === 'object' ? item.scope_snapshot : {},
        time_range: item.time_range && typeof item.time_range === 'object' ? item.time_range : {},
        attributes: item.attributes && typeof item.attributes === 'object' ? item.attributes : {}
      });
    });
    var review = data && data.collection_review;
    state.collectionReview = review && review.plan_id === data.plan_id && data.session_id === state.sessionId &&
      Array.isArray(review.pending) ? review : null;
    var signature = JSON.stringify([normalizedItems, state.collectionReview]);
    if (signature === state.evidenceSignature) return false;
    if (state.evidenceSignature) state.correlationEventFloor = Math.max(state.correlationEventFloor, state.lastSequence);
    state.evidenceItems = normalizedItems;
    state.evidenceSignature = signature;
    if (!state.evidenceItems.some(function (item) { return item.evidence_id === state.activeEvidenceId; })) {
      state.activeEvidenceId = state.evidenceItems.length ? state.evidenceItems[0].evidence_id : null;
    }
    clearCorrelation();
    restoreCorrelationFromEvents();
    clearRunInspector();
    notify();
    return true;
  }

  function correlationEvidenceIds(correlation) {
    return Array.isArray(correlation && correlation.evidence_ids)
      ? correlation.evidence_ids.filter(function (item) { return safeText(item).trim(); }).map(String).sort()
      : [];
  }

  function currentEvidenceIds() {
    return state.evidenceItems.map(function (item) { return String(item.evidence_id); }).sort();
  }

  function currentPlanId() {
    return safeText(state.plan && state.plan.plan_id).trim();
  }

  function correlationMatchesPlan(correlation) {
    var planId = currentPlanId();
    return !planId || safeText(correlation && correlation.plan_id).trim() === planId;
  }

  function correlationMatchesEvidence(correlation) {
    var expected = correlationEvidenceIds(correlation);
    var current = currentEvidenceIds();
    return expected.length === current.length && expected.every(function (id, index) { return id === current[index]; });
  }

  function clearCorrelation() {
    state.correlationGeneration += 1;
    state.correlation = null;
    state.correlationLoading = false;
    state.correlationError = '';
    state.correlationOperationToken = null;
    state.correlationSessionId = null;
    state.correlationEvidenceSignature = '';
    state.correlationEventSequence = 0;
  }

  function applyCorrelation(correlation, sequence) {
    var eventSequence = Number(sequence || 0);
    if (!correlation || typeof correlation !== 'object' || !correlationMatchesPlan(correlation) || !correlationMatchesEvidence(correlation)) {
      return false;
    }
    if (eventSequence && eventSequence <= state.correlationEventFloor) return false;
    state.correlation = correlation;
    state.correlationEventSequence = eventSequence;
    state.correlationError = '';
    return true;
  }

  function restoreCorrelationFromEvents() {
    var latest = null;
    state.events.forEach(function (event) {
      var sequence = Number(event.sequence_no || 0);
      if (event.type === 'correlation'
        && sequence > state.correlationEventFloor
        && event.payload
        && correlationMatchesPlan(event.payload)
        && correlationMatchesEvidence(event.payload)
        && (!latest || sequence > latest.sequence)) {
        latest = { correlation: event.payload, sequence: sequence };
      }
    });
    if (latest) applyCorrelation(latest.correlation, latest.sequence);
  }

  function correlationRequestIsCurrent(operationToken, sessionId, evidenceSignature, correlationGeneration) {
    return operationToken === state.operationToken
      && sessionId === state.sessionId
      && evidenceSignature === state.evidenceSignature
      && correlationGeneration === state.correlationGeneration;
  }

  async function correlate() {
    if (state.correlationLoading) return null;
    if (!state.sessionId) {
      state.correlationError = '请先创建或恢复诊断会话，再关联 Evidence。';
      notify();
      return null;
    }
    var evidenceIds = currentEvidenceIds();
    if (!evidenceIds.length) {
      state.correlationError = '当前计划没有正式 Evidence，无法执行关联分析。';
      notify();
      return null;
    }
    var operationToken = state.operationToken;
    var sessionId = state.sessionId;
    var evidenceSignature = state.evidenceSignature;
    var correlationGeneration = state.correlationGeneration + 1;
    var eventFloor = state.lastSequence;
    state.correlationGeneration = correlationGeneration;
    state.correlationEventFloor = Math.max(state.correlationEventFloor, eventFloor);
    state.correlation = null;
    state.correlationLoading = true;
    state.correlationError = '';
    state.correlationOperationToken = operationToken;
    state.correlationSessionId = sessionId;
    state.correlationEvidenceSignature = evidenceSignature;
    notify();
    try {
      var data = await request('/api/agent/sessions/' + encodeURIComponent(sessionId) + '/correlate', {
        method: 'POST',
        body: { evidence_ids: evidenceIds }
      });
      if (!correlationRequestIsCurrent(operationToken, sessionId, evidenceSignature, correlationGeneration)) return null;
      if (state.correlationEventSequence > eventFloor) return state.correlation;
      var correlation = data.correlation || data;
      if (correlation && typeof correlation === 'object' && !correlation.plan_id && data.plan_id) {
        correlation = Object.assign({}, correlation, { plan_id: data.plan_id });
      }
      applyCorrelation(correlation);
      return state.correlation;
    } catch (reason) {
      if (correlationRequestIsCurrent(operationToken, sessionId, evidenceSignature, correlationGeneration)) {
        state.correlationError = reason.message || 'Evidence 关联分析失败。';
      }
      return null;
    } finally {
      if (correlationRequestIsCurrent(operationToken, sessionId, evidenceSignature, correlationGeneration)) {
        state.correlationLoading = false;
        notify();
      }
    }
  }

  async function loadEvidence(operationToken, sessionId) {
    operationToken = operationToken === undefined ? state.operationToken : operationToken;
    sessionId = sessionId || state.sessionId;
    if (!sessionId || !sessionOperationIsCurrent(operationToken, sessionId)) return;
    try {
      var data = await request('/api/agent/sessions/' + encodeURIComponent(sessionId) + '/evidence');
      if (!sessionOperationIsCurrent(operationToken, sessionId)) return;
      var evidenceChanged = applyEvidence(data);
      handleEvidenceStatus(data);
      var active = activeEvidence();
      var runId = active && active.run_id;
      if (safeText(runId).trim() && (evidenceChanged || runInspectorNeedsLoad(runId, operationToken, sessionId))) {
        return loadRunInspector(runId);
      }
      return active;
    } catch (reason) {
      if (/current_plan_missing|session has no current plan|plan_required|current_plan_invalid|current_plan_scope_mismatch|corrupt_plan_payload|corrupt_session_scope/i.test(reason.message || '')) return;
      throw reason;
    }
  }

  // 处理 evidence 接口返回的计划/Scope 状态：
  // - plan_required 属正常等待态，继续轮询，不报错；
  // - current_plan_invalid / current_plan_scope_mismatch / corrupt_plan_payload / corrupt_session_scope
  //   为不可恢复的终态，置位 evidenceTerminal 以停止轮询，并给出可读提示；
  // - 其余为健康态，清除终态标记与错误提示。
  function handleEvidenceStatus(data) {
    var status = data && data.status;
    var terminalStatuses = {
      current_plan_invalid: 1,
      current_plan_scope_mismatch: 1,
      corrupt_plan_payload: 1,
      corrupt_session_scope: 1
    };
    if (terminalStatuses[status]) {
      state.evidenceStatus = status;
      state.evidenceTerminal = true;
      state.evidenceMessage = (data && data.message) || '会话诊断状态异常，请重新发起诊断';
      state.error = state.evidenceMessage;
      notify();
      return;
    }
    if (status === 'plan_required') {
      state.evidenceStatus = status;
      state.evidenceTerminal = false;
      state.evidenceMessage = (data && data.message) || '诊断计划尚未生成';
      state.error = '';
      notify();
      return;
    }
    state.evidenceStatus = '';
    state.evidenceTerminal = false;
    state.evidenceMessage = '';
    state.error = '';
  }

  function activeEvidence() {
    return state.evidenceItems.find(function (item) { return item.evidence_id === state.activeEvidenceId; }) || state.evidenceItems[0] || null;
  }

  function clearRunInspector() {
    state.runLoadGeneration += 1;
    state.runDetails = null;
    state.runArtifacts = [];
    state.loadingRunId = null;
    state.runLoadRunId = null;
    state.runLoadOperationToken = null;
    state.runLoadSessionId = null;
    state.runDetailsError = '';
    state.runArtifactsError = '';
  }

  function runInspectorNeedsLoad(runId, operationToken, sessionId) {
    return state.runLoadRunId !== safeText(runId)
      || state.runLoadOperationToken !== operationToken
      || state.runLoadSessionId !== sessionId;
  }

  function runRequestIsCurrent(operationToken, sessionId, runId, runLoadGeneration) {
    var active = activeEvidence();
    return operationToken === state.operationToken
      && sessionId === state.sessionId
      && runLoadGeneration === state.runLoadGeneration
      && active
      && safeText(active.run_id) === safeText(runId);
  }

  function runErrorMessage(result, fallback) {
    return result && result.reason && result.reason.message || fallback;
  }

  async function loadRunInspector(runId) {
    if (!safeText(runId).trim()) {
      clearRunInspector();
      notify();
      return;
    }
    var operationToken = state.operationToken;
    var sessionId = state.sessionId;
    var runLoadGeneration = state.runLoadGeneration + 1;
    var encodedRunId = encodeURIComponent(runId);
    state.runLoadGeneration = runLoadGeneration;
    state.runDetails = null;
    state.runArtifacts = [];
    state.runDetailsError = '';
    state.runArtifactsError = '';
    state.loadingRunId = safeText(runId);
    state.runLoadRunId = safeText(runId);
    state.runLoadOperationToken = operationToken;
    state.runLoadSessionId = sessionId;
    notify();
    var results = await Promise.allSettled([
      request('/api/tasks/runs/' + encodedRunId + '/logs'),
      request('/api/tasks/runs/' + encodedRunId + '/artifacts')
    ]);
    if (!runRequestIsCurrent(operationToken, sessionId, runId, runLoadGeneration)) return;
    var logs = results[0];
    var artifacts = results[1];
    state.runDetails = logs.status === 'fulfilled' ? logs.value.run || null : null;
    state.runArtifacts = artifacts.status === 'fulfilled' && Array.isArray(artifacts.value.artifacts) ? artifacts.value.artifacts : [];
    state.runDetailsError = logs.status === 'rejected' ? runErrorMessage(logs, '运行详情加载失败') : '';
    state.runArtifactsError = artifacts.status === 'rejected' ? runErrorMessage(artifacts, '运行产物加载失败') : '';
    state.loadingRunId = null;
    notify();
  }

  function selectEvidence(evidenceId) {
    var selected = state.evidenceItems.find(function (item) { return item.evidence_id === evidenceId; });
    if (!selected) return Promise.resolve();
    state.activeEvidenceId = evidenceId;
    state.activeTab = 'evidence';
    state.mobileStage = 'results';
    return loadRunInspector(selected.run_id);
  }

  function applySession(session) {
    state.sessionId = session.session_id || session.id || null;
    if (!state.sessionId) throw new Error('服务未返回 session.session_id');
    state.scope = normalizeScope(session.scope || session.scope_json || session);
    state.runtimeTarget = parseObject(session.runtime_target || state.scope.runtime_target);
    state.scope.runtime_target = state.runtimeTarget;
    state.scenario = null;
    state.problem = safeText(session.problem || session.question || state.problem);
    state.stableScope = true;
    try { localStorage.setItem('diagnosis_agent_session_id', state.sessionId); } catch (_) {}
  }

  function sessionIdOf(session) {
    return safeText(session && (session.session_id || session.id)).trim();
  }

  function sessionScope(session) {
    return normalizeScope(session && (session.scope || session.scope_json || session));
  }

  function sessionSelectable(session) {
    if (!sessionIdOf(session) || session && session.scope_corrupt) return false;
    var scope = sessionScope(session);
    return requiredScopeFields(scope).every(function (field) { return safeText(scope[field]).trim(); });
  }

  function upsertSession(session) {
    var sessionId = sessionIdOf(session);
    if (!sessionId) return;
    var index = state.sessions.findIndex(function (item) { return sessionIdOf(item) === sessionId; });
    if (index < 0) state.sessions.unshift(session);
    else state.sessions[index] = Object.assign({}, state.sessions[index], session);
  }

  function removeSession(sessionId) {
    state.sessions = state.sessions.filter(function (item) { return sessionIdOf(item) !== sessionId; });
  }

  async function loadSessions() {
    var generation = ++state.sessionListGeneration;
    state.sessionsLoading = true;
    state.sessionsError = '';
    notify();
    try {
      var data = await request('/api/agent/sessions?limit=200');
      if (generation !== state.sessionListGeneration) return state.sessions;
      state.sessions = Array.isArray(data.sessions) ? data.sessions : [];
      return state.sessions;
    } catch (reason) {
      if (generation === state.sessionListGeneration) state.sessionsError = reason.message || '诊断会话列表加载失败。';
      return null;
    } finally {
      if (generation === state.sessionListGeneration) {
        state.sessionsLoading = false;
        notify();
      }
    }
  }

  function applyResolvedScope(scopePayload) {
    if (!scopePayload) return false;
    var next = normalizeScope(scopePayload);
    if (state.stableScope && !sameDiagnosisContext(next, state.scope)) return false;
    state.scope = next;
    state.runtimeTarget = next.runtime_target || {};
    return true;
  }

  function reset(context) {
    stopPolling();
    state.switchingSessionId = null;
    state.pendingDeleteSessionId = null;
    state.sessionId = null;
    state.scope = normalizeScope(context || {});
    state.runtimeTarget = state.scope.runtime_target || {};
    state.scenario = null;
    state.problem = safeText(context && context.problem);
    state.analysis = null;
    state.plan = null;
    state.events = [];
    state.timelineLimit = 20;
    state.decisionsOnly = false;
    state.evidenceItems = [];
    state.evidenceSignature = '';
    state.collectionReview = null;
    state.evidenceTerminal = false;
    state.evidenceStatus = '';
    state.evidenceMessage = '';
    state.activeEvidenceId = null;
    clearCorrelation();
    clearRunInspector();
    state.reports = [];
    state.activeReport = null;
    state.reviewReportId = null;
    state.reportStatus = 'not_generated';
    state.lastSequence = 0;
    state.correlationEventFloor = 0;
    state.stableScope = false;
    state.eventKeys = {};
    state.actionStates = {};
    state.actionPlanRevision = '';
    state.knowledge = [];
    state.activeTab = 'evidence';
    state.composerExpanded = true;
    state.mobileStage = 'process';
    state.sessionsCollapsed = false;
    state.sessionQuery = '';
    state.error = '';
    state.sessionsError = '';
    state.loading = false;
    state.executingActionId = null;
    state.confirmingActionId = null;
    state.promoting = false;
    state.creatingMemory = false;
    state.loadingVersion = false;
    state.followupDraft = '';
    state.operationToken += 1;
    state.advancingRun = false;
    state.runState = '';
    state.runReasonCode = '';
    state.requiredAction = '';
    state.runId = '';
    notify();
  }

  function newDiagnosis(context) {
    if (diagnosisInProgress()) {
      openNewDiagnosisDialog(context || {});
      return;
    }
    applyNewDiagnosis(context || {});
  }

  function diagnosisInProgress() {
    if (!state.sessionId) return false;
    if (hasLiveDiagnosisWork()) return true;
    return state.reportStatus !== 'generated';
  }

  function hasLiveDiagnosisWork() {
    if (['completed', 'completed_with_gaps', 'failed', 'invalidated'].indexOf(state.runState) >= 0) return false;
    if (state.loading || state.advancingRun || state.executingActionId || state.confirmingActionId) return true;
    if (['planning', 'executing', 'waiting_run', 'reporting', 'need_confirmation', 'need_action'].indexOf(state.runState) >= 0) return true;
    return planSteps().some(function (step) {
      var actionState = actionStatus(step.action_id).state;
      return actionState === 'running' || actionState === 'pending';
    });
  }

  function applyNewDiagnosis(context) {
    try { localStorage.removeItem('diagnosis_agent_session_id'); } catch (_) {}
    reset(context);
    var mount = state.mounts[0];
    if (mount) {
      if (typeof mount.scrollIntoView === 'function') mount.scrollIntoView({ behavior: 'smooth', block: 'start' });
      else if (typeof window.scrollTo === 'function') window.scrollTo({ top: 0, behavior: 'smooth' });
      var composer = mount.querySelector && mount.querySelector('[data-agent-focus="problem"]');
      if (composer && typeof composer.focus === 'function') composer.focus();
    }
    showToast('已新建诊断会话，请在下方输入问题描述。');
  }

  // Toast and dialog are appended to <body>; without a body (non-DOM hosts) there is
  // nothing to render and nothing a user could have seen as "in progress".
  function overlayHost() {
    var body = document.body;
    return body && typeof body.appendChild === 'function' ? body : null;
  }

  function openNewDiagnosisDialog(context) {
    closeNewDiagnosisDialog();
    var host = overlayHost();
    if (!host) { applyNewDiagnosis(context); return; }
    var opener = document.activeElement;
    var backdrop = el('div', 'diagnosis-agent-dialog-backdrop');
    backdrop.setAttribute('data-agent-dialog', 'new-diagnosis');
    var dialog = el('div', 'diagnosis-agent-dialog');
    dialog.setAttribute('role', 'dialog');
    dialog.setAttribute('aria-modal', 'true');
    dialog.setAttribute('aria-labelledby', 'diagnosis-agent-dialog-title');
    dialog.setAttribute('aria-describedby', 'diagnosis-agent-dialog-description');
    var title = el('h3', '', '当前诊断尚未完成');
    title.id = 'diagnosis-agent-dialog-title';
    var description = el('p', '', '仍有自动执行中或等待人工确认的动作。新建诊断不会删除该会话，可稍后在「历史会话」中恢复，但当前页面将切换到新会话。');
    description.id = 'diagnosis-agent-dialog-description';
    var actions = el('div', 'diagnosis-agent-dialog-actions');
    var cancel = button('取消', function () { closeNewDiagnosisDialog(opener); }, 'diagnosis-agent-button');
    cancel.setAttribute('data-agent-focus', 'dialog-cancel');
    var confirmButton = button('确定新建', function () {
      closeNewDiagnosisDialog(null);
      applyNewDiagnosis(context);
    }, 'diagnosis-agent-primary');
    confirmButton.setAttribute('data-agent-focus', 'dialog-confirm');
    actions.appendChild(cancel);
    actions.appendChild(confirmButton);
    dialog.appendChild(title);
    dialog.appendChild(description);
    dialog.appendChild(actions);
    backdrop.appendChild(dialog);
    backdrop.addEventListener('click', function (event) { if (event.target === backdrop) closeNewDiagnosisDialog(opener); });
    backdrop.addEventListener('keydown', function (event) {
      if (event.key === 'Escape') {
        event.preventDefault();
        event.stopPropagation();
        closeNewDiagnosisDialog(opener);
        return;
      }
      if (event.key !== 'Tab') return;
      var focusable = Array.prototype.slice.call(dialog.querySelectorAll('[data-agent-focus]'));
      var first = focusable[0];
      var last = focusable[focusable.length - 1];
      if (event.shiftKey && document.activeElement === first) { event.preventDefault(); last.focus(); }
      else if (!event.shiftKey && document.activeElement === last) { event.preventDefault(); first.focus(); }
    });
    host.appendChild(backdrop);
    cancel.focus();
  }

  function closeNewDiagnosisDialog(opener) {
    var host = overlayHost();
    var backdrop = host && host.querySelector && host.querySelector('[data-agent-dialog="new-diagnosis"]');
    if (!backdrop) return;
    backdrop.remove();
    if (opener && opener.isConnected !== false && typeof opener.focus === 'function') opener.focus();
  }

  var toastTimer = null;
  function showToast(message) {
    var host = overlayHost();
    if (!host) return;
    var existing = host.querySelector && host.querySelector('[data-agent-toast]');
    if (existing) existing.remove();
    var toast = el('div', 'diagnosis-agent-toast', message);
    toast.setAttribute('role', 'status');
    toast.setAttribute('aria-live', 'polite');
    toast.setAttribute('data-agent-toast', '');
    host.appendChild(toast);
    if (toastTimer) clearTimeout(toastTimer);
    toastTimer = setTimeout(function () {
      toast.classList.add('is-leaving');
      toastTimer = setTimeout(function () { toast.remove(); }, 240);
    }, 2600);
  }

  async function readReviewEvents(token, id) {
    // The SSE endpoint emits at most 200 stored events per request.
    while (sessionOperationIsCurrent(token, id)) {
      var after = state.lastSequence;
      var events = await streamEvents(token, id);
      if (events.length < 200) return;
      if (state.lastSequence <= after) throw new Error('会话事件序号未推进');
    }
  }

  async function openSessionReview(sessionId, reportId) {
    if (!sessionId) return;
    reset({});
    var token = state.operationToken;
    var rows = await loadSessions();
    if (token !== state.operationToken) return;
    if (!rows || !rows.some(function (item) { return sessionIdOf(item) === sessionId; })) {
      state.error = state.sessionsError || '原会话不可用，请返回运营总览刷新。';
      notify();
      return;
    }
    await switchSession(sessionId, {review: true, reportId: reportId});
  }

  async function switchSession(sessionId, options) {
    var session = state.sessions.find(function (item) { return sessionIdOf(item) === sessionId; });
    if (!session) return;
    if (!sessionSelectable(session)) {
      state.sessionsError = '该会话的诊断范围已损坏或不完整，不能切换，但仍可删除。';
      notify();
      return;
    }
    reset(session);
    var operationToken = state.operationToken;
    applySession(session);
    state.composerExpanded = false;
    state.mobileStage = 'process';
    state.switchingSessionId = sessionId;
    state.sessionsError = '';
    notify();
    try {
      var results = await Promise.allSettled([
        options && options.review ? readReviewEvents(operationToken, sessionId) : streamEvents(operationToken, sessionId),
        loadReports(operationToken, sessionId),
        loadEvidence(operationToken, sessionId)
      ]);
      if (sessionOperationIsCurrent(operationToken, sessionId)) {
        var labels = ['事件', '报告', '证据'];
        var failures = results.reduce(function (items, result, index) {
          if (result.status === 'rejected') items.push(labels[index]);
          return items;
        }, []);
        state.sessionsError = failures.length ? '会话恢复部分失败：' + failures.join('、') + '。' : '';
        var restoredState = safeText(session.status || session.current_stage);
        if (options && options.review) {
          if (options.reportId) {
            state.reviewReportId = options.reportId;
            state.activeTab = 'report';
            state.mobileStage = 'results';
            if (!state.activeReport || state.activeReport.report_id !== options.reportId) {
              state.error = '报告版本已变化或无法读取，请核对最新报告。';
            }
          }
          return;
        }
        if (['planning', 'executing', 'waiting_run', 'reporting'].indexOf(restoredState) >= 0) {
          try { await advanceRun('resume'); } catch (_) {}
        } else {
          pollEvents(operationToken, sessionId);
        }
      }
    } finally {
      if (operationToken === state.operationToken && state.sessionId === sessionId) {
        state.switchingSessionId = null;
        notify();
      }
    }
  }

  function requestDeleteSession(sessionId) {
    if (!state.sessions.some(function (item) { return sessionIdOf(item) === sessionId; })) return;
    state.pendingDeleteSessionId = state.pendingDeleteSessionId === sessionId ? null : sessionId;
    notify();
  }

  async function deleteSession(sessionId) {
    if (state.deletingSessionId || !state.sessions.some(function (item) { return sessionIdOf(item) === sessionId; })) return;
    var operationToken = state.operationToken;
    var activeSessionId = state.sessionId;
    state.deletingSessionId = sessionId;
    state.pendingDeleteSessionId = null;
    state.sessionsError = '';
    notify();
    try {
      var result = await request('/api/agent/sessions/' + encodeURIComponent(sessionId), { method: 'DELETE' });
      if (!result || result.deleted !== true) throw new Error('删除诊断会话未完成。');
      removeSession(sessionId);
      if (operationToken === state.operationToken && activeSessionId === sessionId && state.sessionId === sessionId) {
        try { localStorage.removeItem('diagnosis_agent_session_id'); } catch (_) {}
        reset(resolveDiagnosisAgentContext());
      }
    } catch (reason) {
      state.sessionsError = reason.message || '删除诊断会话失败。';
    } finally {
      if (state.deletingSessionId === sessionId) {
        state.deletingSessionId = null;
        notify();
      }
    }
  }

  async function start(problem) {
    if (state.loading) return;
    var nextProblem = safeText(problem || state.problem).trim();
    if (!nextProblem) return error('请描述需要诊断的问题。');
    var operationToken = ++state.operationToken;
    state.problem = nextProblem;
    clearCorrelation();
    clearRunInspector();
    state.loading = true;
    state.error = '';
    notify();
    try {
      if (!state.sessionId) {
        validateScope(state.scope);
        var created = await request('/api/agent/sessions', { method: 'POST', body: { scope: state.scope, problem: state.problem } });
        if (operationToken !== state.operationToken) return;
        applySession(created.session || {});
        upsertSession(created.session || {});
        state.analysis = created.analysis || state.analysis;
      } else {
        var analysis = await request('/api/agent/sessions/' + encodeURIComponent(state.sessionId) + '/analyze', { method: 'POST', body: { problem: state.problem } });
        if (operationToken !== state.operationToken) return;
        applyResolvedScope(analysis.scope);
        state.analysis = analysis.analysis || analysis;
      }
      var plan = await request('/api/agent/sessions/' + encodeURIComponent(state.sessionId) + '/plan', { method: 'POST', body: {} });
      if (operationToken !== state.operationToken) return;
      applyResolvedScope(plan.scope);
      applyPlanResponse(plan);
      var sessionId = state.sessionId;
      state.composerExpanded = false;
      notify();
      await advanceRun('start');
    } catch (reason) {
      if (operationToken === state.operationToken) state.error = reason.message || '诊断请求失败';
    } finally {
      if (operationToken === state.operationToken) {
        state.loading = false;
        notify();
      }
    }
  }

  async function execute(actionId) {
    if (!actionId || state.executingActionId) return;
    var operationToken = state.operationToken;
    var sessionId = state.sessionId;
    state.executingActionId = actionId;
    state.error = '';
    notify();
    try {
      var data = await request('/api/agent/sessions/' + encodeURIComponent(sessionId) + '/execute', { method: 'POST', body: { action_id: actionId } });
      if (operationToken !== state.operationToken || sessionId !== state.sessionId) return null;
      if (data.event) addEvent(data.event);
      await Promise.all([streamEvents(), loadReports(), loadEvidence()]);
      if (sessionOperationIsCurrent(operationToken, sessionId)) await advanceRun('task_run_updated');
      return data;
    } catch (reason) {
      if (operationToken === state.operationToken && sessionId === state.sessionId) {
        if (reason.data && reason.data.event) addEvent(reason.data.event);
        state.error = reason.message;
      }
      return null;
    } finally {
      if (operationToken === state.operationToken && sessionId === state.sessionId) {
        state.executingActionId = null;
        notify();
      }
    }
  }

  async function confirm(actionId) {
    if (!actionId || state.confirmingActionId || actionStatus(actionId).state === 'running') return;
    var operationToken = state.operationToken;
    var sessionId = state.sessionId;
    state.confirmingActionId = actionId;
    state.error = '';
    notify();
    try {
      var data = await request('/api/agent/sessions/' + encodeURIComponent(sessionId) + '/actions/' + encodeURIComponent(actionId) + '/confirm', { method: 'POST' });
      if (operationToken !== state.operationToken || sessionId !== state.sessionId) return null;
      if (data.event) addEvent(data.event);
      if (data && (data.status === 'running' || data.running === true || data.tool_start || data.run_id || data.profiler_task_id)) setActionRunning(actionId, data.run || data);
      await Promise.all([streamEvents(), loadReports(), loadEvidence()]);
      if (sessionOperationIsCurrent(operationToken, sessionId)) await advanceRun('confirmation_granted');
      return data;
    } catch (reason) {
      if (operationToken === state.operationToken && sessionId === state.sessionId) {
        if (reason.data && reason.data.event) addEvent(reason.data.event);
        state.error = reason.message;
      }
      return null;
    } finally {
      if (operationToken === state.operationToken && sessionId === state.sessionId) {
        state.confirmingActionId = null;
        notify();
      }
    }
  }

  async function generate(regenerate) {
    if (state.loading || !state.sessionId) return;
    if (!state.evidenceItems.length) return error('至少需要一条正式 Evidence 才能生成诊断报告。');
    var operationToken = state.operationToken;
    var sessionId = state.sessionId;
    state.activeTab = 'report';
    state.mobileStage = 'results';
    state.loading = true;
    state.activeReport = null;
    state.reportStatus = 'generating';
    state.error = '';
    notify();
    try {
      await request('/api/agent/sessions/' + encodeURIComponent(sessionId) + (regenerate ? '/report/regenerate' : '/report'), { method: 'POST', body: {} });
      if (operationToken !== state.operationToken || sessionId !== state.sessionId) return;
      state.reviewReportId = null;
      await loadReports(operationToken, sessionId);
    } catch (reason) {
      if (operationToken === state.operationToken && sessionId === state.sessionId) {
        state.error = reason.message || '报告生成失败，请稍后重试。';
        state.reportStatus = 'failed';
      }
    } finally {
      if (operationToken === state.operationToken && sessionId === state.sessionId) {
        state.loading = false;
        notify();
      }
    }
  }

  function knowledgeRunIds(item) {
    var value = item && (item.evidence_run_ids !== undefined ? item.evidence_run_ids : item.evidence_run_ids_json);
    if (typeof value === 'string') {
      try { value = JSON.parse(value); } catch (_) { value = []; }
    }
    if (!Array.isArray(value)) value = item && (Array.isArray(item.run_ids) ? item.run_ids : item.run_id ? [item.run_id] : []);
    return value.filter(function (runId) { return runId !== null && runId !== undefined && String(runId).trim(); }).map(String);
  }

  async function knowledge(path, flag) {
    var reportId = state.activeReport && state.activeReport.report_id;
    if (!reportId || state[flag]) return;
    var operationToken = state.operationToken;
    var sessionId = state.sessionId;
    state[flag] = true;
    notify();
    try {
      var data = await request('/api/agent/sessions/' + encodeURIComponent(sessionId) + path, { method: 'POST', body: { report_id: reportId } });
      if (operationToken !== state.operationToken || sessionId !== state.sessionId) return;
      var candidates = data.candidates;
      if (candidates && Array.isArray(candidates.candidates)) {
        candidates.candidates.forEach(function (candidate) {
          state.knowledge.push(Object.assign({}, candidate, {
            path: candidates.path || 'CANDIDATES.md',
            candidate_ids: candidates.candidate_ids || [],
            appended: candidates.appended,
            evidence_run_ids: knowledgeRunIds(candidate)
          }));
        });
      } else {
        state.knowledge.push(data.case || data.candidate || data.memory_candidate || data);
      }
    } catch (reason) {
      if (operationToken === state.operationToken && sessionId === state.sessionId) state.error = reason.message;
    } finally {
      if (operationToken === state.operationToken && sessionId === state.sessionId) {
        state[flag] = false;
        notify();
      }
    }
  }

  async function restore() {
    var operationToken = state.operationToken;
    var saved;
    try { saved = localStorage.getItem('diagnosis_agent_session_id'); } catch (_) {}
    var sessions = await loadSessions();
    if (operationToken !== state.operationToken || state.sessionId || !sessions || !saved) return;
    var session = sessions.find(function (item) { return sessionIdOf(item) === saved; });
    if (!session || !sessionSelectable(session)) {
      try { localStorage.removeItem('diagnosis_agent_session_id'); } catch (_) {}
      if (session) {
        state.sessionsError = '已保存的诊断会话范围已损坏或不完整，已回到新建诊断。';
        notify();
      }
      return;
    }
    await switchSession(sessionIdOf(session));
  }

  function setContext(context) {
    var source = context && (context.scope || context);
    var meaningful = source && (SCOPE_TYPES.indexOf(source.scope_type) >= 0 || scopeFields(source.scope_type || 'service').some(function (field) { return Boolean(source[field] || source.identifier); }));
    if (!meaningful) return;
    var next = normalizeScope(context);
    if (state.sessionId && state.stableScope && !sameDiagnosisContext(next, state.scope)) {
      reset(context);
      return;
    }
    if (!state.sessionId) {
      var previousKey = draftKey(state.scope);
      var nextKey = draftKey(next);
      if (previousKey !== nextKey) {
        if (previousKey && state.problem) {
          connectionDrafts.set(previousKey, {problem:state.problem, scenario:state.scenario});
          if (connectionDrafts.size > 10) connectionDrafts.delete(connectionDrafts.keys().next().value);
        }
        var saved = connectionDrafts.get(nextKey);
        connectionDrafts.delete(nextKey);
        state.scenario = saved?.scenario || null;
        state.problem = saved?.problem || '';
      }
      state.scope = next;
      state.runtimeTarget = next.runtime_target || {};
    }
    if (context && context.problem) state.problem = safeText(context.problem);
  }

  function eventSummary(event) {
    var payload = event.payload || {};
    return payload.summary || payload.message || payload.reason || payload.reason_text || event.summary || event.message || event.status || '已更新';
  }

  function sessionStatus(session) {
    return safeText(session && (session.status || session.current_stage) || '状态未提供');
  }

  function sessionUpdatedAt(session) {
    return safeText(session && (session.updated_at || session.created_at) || '时间未提供');
  }

  function sessionGroupOf(session) {
    var raw = safeText(session && (session.updated_at || session.created_at)).trim();
    var time = raw ? Date.parse(raw) : NaN;
    if (!Number.isFinite(time)) return '更早';
    var dayStart = new Date(); dayStart.setHours(0, 0, 0, 0);
    var start = dayStart.getTime();
    var weekStart = start - ((dayStart.getDay() + 6) % 7) * 86400000;
    if (time >= start) return '今天';
    if (time >= start - 86400000) return '昨天';
    if (time >= weekStart) return '本周';
    if (time >= weekStart - 7 * 86400000) return '上周';
    return '更早';
  }

  function sessionTimeLabel(session) {
    var raw = safeText(session && (session.updated_at || session.created_at)).trim();
    var date = raw ? new Date(raw) : null;
    if (!date || !Number.isFinite(date.getTime())) return sessionUpdatedAt(session);
    var today = new Date(); today.setHours(0, 0, 0, 0);
    if (date.getTime() >= today.getTime()) {
      return ('0' + date.getHours()).slice(-2) + ':' + ('0' + date.getMinutes()).slice(-2);
    }
    return (date.getMonth() + 1) + '/' + date.getDate();
  }

  var SESSION_GROUP_ORDER = ['今天', '昨天', '本周', '上周', '更早'];
  var SCOPE_GROUP_ORDER = ['当前目标', '同集群', '其他范围'];

  function scopeGroupOf(session, current) {
    if (!current) return null;
    var scope = sessionScope(session);
    if (sameDiagnosisTarget(current, scope)) return '当前目标';
    if (safeText(scope.cluster_name).trim() && scope.cluster_name === current.cluster_name) return '同集群';
    return '其他范围';
  }

  // 当前为 service/workload 时，其下的 Pod 会话也视为同一目标；反向（当前为 Pod 时看所属服务）无法从 Pod 推断，不纳入。
  function sameDiagnosisTarget(current, scope) {
    if (scopeKey(current) === scopeKey(scope)) return true;
    var parentType = current.scope_type;
    if ((parentType !== 'service' && parentType !== 'workload') || scope.scope_type !== 'pod') return false;
    if (!safeText(scope.pod_name).trim() || !safeText(current.namespace).trim() || scope.namespace !== current.namespace) return false;
    var parentName = parentType === 'service' ? current.service_name : current.workload_name;
    var prefix = safeText(parentName).trim();
    return Boolean(prefix) && scope.pod_name.indexOf(prefix) === 0;
  }

  function currentScopeGrouping() {
    var scope = state.scope;
    if (!scope || !safeText(scope.cluster_name).trim()) return null;
    if (!requiredScopeFields(scope).every(function (field) { return safeText(scope[field]).trim(); })) return null;
    return scope;
  }

  function scopeGroupCollapsed(key) {
    if (key === '当前目标') return Boolean(state.collapsedScopeGroups[key]);
    return state.collapsedScopeGroups[key] !== false;
  }

  function visibleSessions() {
    var query = state.sessionQuery.trim().toLowerCase();
    return state.sessions.filter(function (session) {
      if (!query) return true;
      var haystack = [session.problem, session.question, scopePath(sessionScope(session))].join(' ').toLowerCase();
      return haystack.indexOf(query) >= 0;
    });
  }

  function renderDateGroups(items) {
    var wrapper = el('div', 'diagnosis-agent-sessions-dates');
    var groups = {};
    items.forEach(function (session) {
      var key = sessionGroupOf(session);
      (groups[key] = groups[key] || []).push(session);
    });
    SESSION_GROUP_ORDER.forEach(function (key) {
      if (!groups[key]) return;
      var group = el('div', 'diagnosis-agent-sessions-group');
      group.setAttribute('role', 'group');
      group.setAttribute('aria-label', key);
      group.appendChild(el('div', 'diagnosis-agent-sessions-group-label', key));
      groups[key].forEach(function (session) { group.appendChild(sessionCard(session)); });
      wrapper.appendChild(group);
    });
    return wrapper;
  }

  function sessionCountLabel() {
    var total = visibleSessions().length;
    var current = currentScopeGrouping();
    if (!current) return String(total);
    var matched = visibleSessions().filter(function (session) { return scopeGroupOf(session, current) === '当前目标'; }).length;
    return matched + '/' + total;
  }

  function renderSessions(container) {
    var section = el('section', 'diagnosis-agent-sessions' + (state.sessionsCollapsed ? ' is-collapsed' : ''));
    section.setAttribute('aria-label', '诊断会话');
    var head = el('div', 'diagnosis-agent-sessions-head');
    var top = el('div', 'diagnosis-agent-sessions-top');
    var title = el('div', 'diagnosis-agent-sessions-title');
    title.appendChild(el('span', '', '历史会话'));
    title.appendChild(el('span', 'diagnosis-agent-count', sessionCountLabel()));
    top.appendChild(title);
    var collapse = button('⟨', function () {
      state.sessionsCollapsed = !state.sessionsCollapsed;
      notify();
    }, 'diagnosis-agent-sessions-collapse');
    collapse.title = state.sessionsCollapsed ? '展开会话栏' : '收起会话栏';
    collapse.setAttribute('aria-label', state.sessionsCollapsed ? '展开会话栏' : '收起会话栏');
    collapse.setAttribute('aria-controls', 'diagnosis-agent-sessions-list');
    collapse.setAttribute('aria-expanded', String(!state.sessionsCollapsed));
    top.appendChild(collapse);
    head.appendChild(top);
    var actions = el('div', 'diagnosis-agent-sessions-actions');
    var create = button('', function () { newDiagnosis(state.scope); }, 'diagnosis-agent-button diagnosis-agent-session-new');
    var plus = el('span', 'diagnosis-agent-plus', '+');
    plus.setAttribute('aria-hidden', 'true');
    create.appendChild(plus);
    create.appendChild(el('span', '', '新建诊断'));
    create.setAttribute('aria-label', '新建诊断');
    create.disabled = Boolean(state.loading);
    actions.appendChild(create);
    var refresh = button(state.sessionsLoading ? '正在刷新' : '↻', loadSessions, 'diagnosis-agent-button diagnosis-agent-session-refresh');
    refresh.disabled = state.sessionsLoading;
    refresh.title = '刷新会话列表';
    refresh.setAttribute('aria-label', '刷新会话列表');
    refresh.setAttribute('aria-busy', String(state.sessionsLoading));
    actions.appendChild(refresh);
    head.appendChild(actions);
    var search = el('label', 'diagnosis-agent-sessions-search' + (state.sessionQuery ? ' has-query' : ''));
    var input = document.createElement('input');
    input.setAttribute('type', 'search');
    input.className = 'diagnosis-agent-sessions-search-input';
    input.value = state.sessionQuery;
    input.placeholder = '搜索会话…';
    input.setAttribute('aria-label', '搜索历史会话');
    input.setAttribute('autocomplete', 'off');
    input.setAttribute('data-agent-focus', 'session-search');
    input.addEventListener('input', function () { state.sessionQuery = input.value; notify(); });
    search.appendChild(input);
    var clear = button('×', function () {
      state.sessionQuery = '';
      notify();
      var next = document.querySelector('[data-agent-focus="session-search"]');
      if (next) next.focus();
    }, 'diagnosis-agent-search-clear');
    clear.type = 'button';
    clear.setAttribute('aria-label', '清除搜索');
    search.appendChild(clear);
    head.appendChild(search);
    section.appendChild(head);

    var list = el('div', 'diagnosis-agent-sessions-list');
    list.id = 'diagnosis-agent-sessions-list';
    list.setAttribute('role', 'list');
    list.setAttribute('aria-busy', String(state.sessionsLoading));
    var items = visibleSessions();
    var query = state.sessionQuery.trim();
    if (!items.length) {
      list.appendChild(el('p', 'diagnosis-agent-empty', query ? '没有匹配「' + query + '」的会话。' : '暂无可恢复的诊断会话。新建诊断后会显示在这里。'));
    }
    var current = currentScopeGrouping();
    if (current) {
      var tiers = {};
      items.forEach(function (session) {
        var tier = scopeGroupOf(session, current);
        (tiers[tier] = tiers[tier] || []).push(session);
      });
      SCOPE_GROUP_ORDER.forEach(function (tier) {
        if (!tiers[tier]) return;
        var collapsed = scopeGroupCollapsed(tier);
        var section = el('div', 'diagnosis-agent-sessions-group diagnosis-agent-sessions-tier' + (collapsed ? ' is-collapsed' : ''));
        section.setAttribute('role', 'group');
        section.setAttribute('aria-label', tier);
        var toggle = button(tier, function () {
          state.collapsedScopeGroups[tier] = !collapsed;
          notify();
        }, 'diagnosis-agent-sessions-tier-toggle');
        toggle.setAttribute('aria-expanded', String(!collapsed));
        toggle.appendChild(el('span', 'diagnosis-agent-sessions-tier-count', String(tiers[tier].length)));
        section.appendChild(toggle);
        if (!collapsed) section.appendChild(renderDateGroups(tiers[tier]));
        list.appendChild(section);
      });
    } else {
      list.appendChild(renderDateGroups(items));
    }
    section.appendChild(list);
    if (state.sessionsError) {
      var message = el('p', 'diagnosis-agent-sessions-error', state.sessionsError);
      message.setAttribute('role', 'status');
      message.setAttribute('aria-live', 'polite');
      section.appendChild(message);
    }
    container.appendChild(section);
  }

  function sessionCard(session) {
    var sessionId = sessionIdOf(session);
    var selectable = sessionSelectable(session);
    var active = sessionId === state.sessionId;
    var confirming = state.pendingDeleteSessionId === sessionId;
    var card = el('article', 'diagnosis-agent-session-card' + (active ? ' is-active' : '') + (!selectable ? ' is-unavailable' : '') + (confirming ? ' is-confirming' : ''));
    card.setAttribute('role', 'listitem');
    card.setAttribute('data-session-id', sessionId);
    var sessionLabel = session.problem || session.question || '未命名诊断';
    var main = button('', function () { switchSession(sessionId); }, 'diagnosis-agent-session-select');
    main.disabled = !selectable || state.switchingSessionId === sessionId || state.deletingSessionId === sessionId;
    main.setAttribute('aria-current', active ? 'true' : 'false');
    main.setAttribute('aria-label', '切换诊断会话：' + sessionLabel);
    main.setAttribute('aria-busy', String(state.switchingSessionId === sessionId));
    main.appendChild(el('span', 'diagnosis-agent-session-problem', sessionLabel));
    main.appendChild(el('span', 'diagnosis-agent-session-scope', selectable ? scopePath(sessionScope(session)) : '诊断范围不可用'));
    card.appendChild(main);
    var meta = el('div', 'diagnosis-agent-session-meta');
    meta.appendChild(el('span', 'diagnosis-agent-status-pill' + (active ? ' diagnosis-agent-status-good' : ''), sessionStatus(session)));
    meta.appendChild(el('time', '', sessionTimeLabel(session)));
    card.appendChild(meta);
    var controls = el('div', 'diagnosis-agent-session-controls');
    if (confirming) {
      var confirm = button('确认删除', function () { deleteSession(sessionId); }, 'diagnosis-agent-button diagnosis-agent-session-delete-confirm');
      confirm.disabled = state.deletingSessionId === sessionId;
      controls.appendChild(confirm);
      controls.appendChild(button('取消', function () { requestDeleteSession(sessionId); }, 'diagnosis-agent-button diagnosis-agent-session-cancel'));
    } else {
      var remove = button('✕', function () { requestDeleteSession(sessionId); }, 'diagnosis-agent-button diagnosis-agent-session-delete');
      remove.disabled = state.deletingSessionId === sessionId || state.switchingSessionId === sessionId;
      remove.setAttribute('aria-busy', String(state.deletingSessionId === sessionId));
      remove.title = '删除会话';
      remove.setAttribute('aria-label', '删除诊断会话：' + sessionLabel);
      controls.appendChild(remove);
    }
    card.appendChild(controls);
    return card;
  }

  function eventActionId(event) {
    return event.action_id || event.payload && event.payload.action_id || '';
  }

  function pendingConfirmation(actionId) {
    var action = actionStatus(actionId);
    if (action.state !== 'pending') return null;
    var latest = null;
    var latestSequence = -1;
    var latestIndex = -1;
    state.events.forEach(function (event, index) {
      if (eventActionId(event) !== actionId) return;
      if (event.type !== 'need_confirmation' && event.type !== 'need_action') return;
      if (event.plan_revision && state.actionPlanRevision && event.plan_revision !== state.actionPlanRevision) return;
      var sequence = Number(event.sequence_no || event.sequence || event.seq || 0);
      if (actionEventAttempt(event, actionId, sequence) !== (action.attempt || 1)) return;
      if (sequence > latestSequence || (sequence === latestSequence && index > latestIndex)) {
        latest = event;
        latestSequence = sequence;
        latestIndex = index;
      }
    });
    return latest || { type: 'need_confirmation', action_id: actionId, payload: { reason: action.reason || '' } };
  }

  function planSteps() {
    var plan = state.plan || {};
    return plan.steps || plan.actions || [];
  }

  function isBlockedStep(step) {
    return safeText(step && step.execution_state).trim().toLowerCase() === 'blocked';
  }

  function blockingReasonText(step, event) {
    var payload = event && event.payload || {};
    var code = safeText(
      step && step.blocking_reason_code
      || payload.reason_code
      || event && event.reason_code
    ).trim().toLowerCase();
    var reasons = {
      capability_unavailable: '所需诊断能力当前不可用',
      risk_policy_conflict: '能力风险策略与固定诊断计划冲突',
      action_claim_reconciliation_required: 'Task Center 提交状态不确定，必须先人工核对是否已启动'
    };
    return reasons[code] || safeText(payload.reason || event && event.reason || '需要先处理运行条件');
  }

  function hasValidProblem() {
    return Boolean(safeText(state.problem).trim());
  }

  function hasActionEvent(types) {
    return state.events.some(function (event) { return types.indexOf(event.type) >= 0; });
  }

  function taskStages() {
    var steps = planSteps();
    var confirmationSteps = steps.filter(function (step) { return step.requires_confirmation; });
    var hasConfirmationSteps = confirmationSteps.length > 0;
    var hasNeedAction = steps.some(function (step) {
      if (isBlockedStep(step)) return true;
      var pending = pendingConfirmation(step.action_id);
      return pending && pending.type === 'need_action';
    });
    var executionStarted = state.evidenceItems.length > 0 || hasActionEvent(['tool_start', 'evidence', 'failed']);
    var autoSteps = steps.filter(function (step) { return !step.requires_confirmation; });
    // Automatic execution is done once no step is still running or blocked; a confirmation
    // step that merely waits on the user belongs to the "待确认" stage, and a never-dispatched
    // (idle) step must not hold the stepper back once a report has been produced.
    var executionComplete = steps.length > 0 && executionStarted && !hasNeedAction &&
      steps.every(function (step) { return actionStatus(step.action_id).state !== 'running'; }) &&
      autoSteps.every(function (step) { return actionStatus(step.action_id).state !== 'pending'; });
    var confirmationComplete = hasConfirmationSteps && confirmationSteps.every(function (step) {
      return actionStatus(step.action_id).state === 'terminal';
    });
    var rawCompleted = [
      Boolean(state.analysis || steps.length || hasActionEvent(['analysis', 'role_result'])),
      steps.length > 0,
      executionComplete,
      executionComplete && (!hasConfirmationSteps || confirmationComplete),
      state.evidenceItems.length > 0,
      state.reportStatus === 'generated'
    ];
    var completed = rawCompleted.map(function () { return false; });
    var prefixComplete = true;
    rawCompleted.forEach(function (value, index) {
      completed[index] = prefixComplete && value;
      prefixComplete = completed[index];
    });
    var currentIndex = completed.indexOf(false);
    if (currentIndex < 0) currentIndex = completed.length - 1;
    var labels = ['问题分析', '诊断计划', '自动执行', '待确认', 'Evidence', '诊断报告'];
    return labels.map(function (label, index) {
      var current = index === currentIndex;
      var status = '待开始';
      if (completed[index]) {
        status = index === 3 && executionComplete && !hasConfirmationSteps ? '无需确认' : '已完成';
      } else if (current) {
        if (index === 3 && hasConfirmationSteps) {
          status = confirmationSteps.some(function (step) { return actionStatus(step.action_id).state === 'running'; }) ? '进行中' : '待确认';
        } else {
          status = '进行中';
        }
      }
      return {
        key: ['analysis', 'plan', 'execution', 'confirmation', 'evidence', 'report'][index],
        label: label,
        complete: completed[index],
        current: current,
        status: status
      };
    });
  }

  function isProfilerCpu(step) {
    var value = [step && step.source_id, step && step.reference_id, step && step.name, step && step.display && step.display.name].filter(Boolean).join(' ').toLowerCase();
    return !!(step && step.plan_step_id === 'cpu.profiler') || value.indexOf('profiler_cpu') >= 0;
  }

  function profilerMetadata(step) {
    var params = step && (step.params || step.tool_params || step.parameters) || {};
    var runtime = state.runtimeTarget || state.scope.runtime_target || {};
    var pod = runtime.pod_name || state.scope.pod_name || '';
    var container = runtime.container_name || state.scope.container_name || '';
    var action = actionStatus(step && step.action_id);
    var runId = action.run_id || '{run_id}';
    var podTemplate = pod || '{pod}';
    var artifactTemplate = 'data/profiler/{run_id}/arthas-profiler-{pod}-{timestamp}.collapsed';
    return {
      duration: safeText(params.duration || 30) + 's',
      event: safeText(params.event || 'cpu'),
      target: pod ? ('Pod ' + pod + (container ? ' / container ' + container : '')) : 'service scope',
      risk: safeText(step && step.risk_level || 'medium'),
      output: 'CPU 折叠栈（.collapsed）',
      artifact: artifactTemplate.replace('{run_id}', runId).replace('{pod}', podTemplate),
      running: action.state === 'running'
    };
  }

  function cpuEvidenceLabel(item) {
    var type = safeText(item && (item.evidence_type || item.type || item.source_id)).toLowerCase();
    if (type.indexOf('jvm') >= 0) return 'JVM 概览';
    if (type.indexOf('top_cpu_threads') >= 0 || type.indexOf('thread_top') >= 0 || type.indexOf('hot_thread') >= 0) return '热点线程';
    if (type.indexOf('thread_stack') >= 0 || type.indexOf('stack') >= 0) return '线程堆栈';
    if (type.indexOf('gc') >= 0) return 'GC 摘要';
    if (type.indexOf('cpu_profile') >= 0 || type.indexOf('profiler_cpu') >= 0) return 'CPU 采样';
    if (type === 'pod_snapshot') return 'Pod 快照';
    if (type === 'kubernetes_event') return 'Kubernetes 事件';
    if (type === 'task_run') return '任务结果';
    return '诊断证据';
  }

  function evidenceStatusLabel(item) {
    var status = safeText(item && item.status).toLowerCase();
    return status === 'failed' || status === 'error' ? '采集失败' : (status || '已采集');
  }

  function resultSummary() {
    var summary = {
      label: '等待问题描述',
      tone: 'waiting',
      planCount: planSteps().length,
      evidenceCount: state.evidenceItems.length,
      reportCount: state.reports.length
    };
    if (hasValidProblem() && state.loading) {
      summary.label = 'Agent 正在分析';
      summary.tone = 'running';
    } else if (state.reportStatus === 'generated') {
      summary.label = '正式报告已生成';
      summary.tone = 'success';
    } else if (state.evidenceItems.length) {
      summary.label = '初步结论，待生成报告';
      summary.tone = 'pending';
    } else if (planSteps().length) {
      summary.label = '计划已生成，等待证据';
      summary.tone = 'pending';
    } else if (hasValidProblem()) {
      summary.label = '等待开始诊断';
      summary.tone = 'waiting';
    }
    return summary;
  }

  function stepTitle(step, index) {
    return step.display && (step.display.name || step.display.title) || step.title || step.name || ('诊断步骤 ' + (index + 1));
  }

  function stepRisk(step) {
    var risk = safeText(step.risk_level || step.risk || '').toLowerCase();
    return ['low', 'medium', 'high'].indexOf(risk) >= 0 ? risk : 'unknown';
  }

  function stepSource(step) {
    return [step.execution_source || step.source, step.source_id].filter(Boolean).join(' / ');
  }

  function stepEvidenceExpectation(step) {
    var expected = step.evidence_expectation || step.evidence_expectations || [];
    return Array.isArray(expected) ? expected.join('、') : safeText(expected);
  }

  function evidenceForStep(step, requiredType) {
    var action = actionStatus(step.action_id);
    if (action.state === 'running' || action.state === 'pending' || action.outcome === 'failed') return null;
    var matches = state.evidenceItems.filter(function (item) {
      if (item.status && !['success', 'observed'].includes(item.status)) return false;
      if (requiredType) {
        var target = item.target_snapshot || {};
        var runtime = state.runtimeTarget || {};
        if (['pod_name', 'pod_uid', 'container_name'].some(function (key) {
          var expected = state.scope[key] || runtime[key];
          return expected && target[key] && target[key] !== expected;
        })) return false;
      }
      if (requiredType && (item.status !== 'success' || item.evidence_type !== requiredType ||
          !item.session_id || !item.plan_id || !item.action_id || !item.plan_step_id || !item.run_id)) return false;
      if (item.session_id && item.session_id !== state.sessionId) return false;
      if (item.plan_id && currentPlanId() && item.plan_id !== currentPlanId()) return false;
      if (item.action_id && step.action_id && item.action_id !== step.action_id) return false;
      if (item.plan_step_id && step.plan_step_id && item.plan_step_id !== step.plan_step_id) return false;
      if (item.run_id && action.run_id && item.run_id !== action.run_id) return false;
      return (step.action_id && item.action_id === step.action_id) || (step.plan_step_id && item.plan_step_id === step.plan_step_id);
    });
    if (requiredType && matches.length !== 1) return null;
    return matches[0] || null;
  }

  function renderProfilerCard(card, step) {
    if (!isProfilerCpu(step)) return;
    var metadata = profilerMetadata(step);
    var panel = el('section', 'diagnosis-agent-profiler-card');
    panel.setAttribute('aria-label', 'CPU 采样只读执行参数');
    panel.appendChild(el('strong', '', 'CPU Profiler 采样参数（服务端已持久化）'));
    var facts = el('dl', 'diagnosis-agent-profiler-facts');
    [
      ['时长', metadata.duration],
      ['事件', metadata.event],
      ['目标', metadata.target],
      ['Pod UID', state.scope.pod_uid || state.runtimeTarget.pod_uid || '未记录，请核对实例'],
      ['风险', metadata.risk],
      ['预计产物', metadata.output],
      ['预计路径', metadata.artifact]
    ].forEach(function (row) {
      facts.appendChild(el('dt', '', row[0]));
      facts.appendChild(el('dd', '', row[1]));
    });
    panel.appendChild(facts);
    panel.appendChild(el('p', 'diagnosis-agent-profiler-impact', '采样会增加目标 JVM 的 CPU 和 I/O 开销。执行参数由服务端计划固定，实际文件以任务中心归档为准。'));
    card.appendChild(panel);
  }

  function appendSectionHeading(container, title, note) {
    var heading = el('div', 'diagnosis-agent-section-heading');
    heading.appendChild(el('h3', '', title));
    if (note) heading.appendChild(el('span', '', note));
    container.appendChild(heading);
  }

  function renderProactiveInbox(container) {
    var seen = {};
    var items = [];
    (state.proactiveBriefs || []).forEach(function (brief) {
      var sid = brief && brief.session_id;
      if (sid && !seen[sid]) {
        seen[sid] = true;
        items.push({
          session_id: sid,
          title: (brief.rule_name || '异常自动预检') + ' · ' + [brief.cluster, brief.namespace, brief.pod].filter(Boolean).join('/'),
          state: brief.state || 'ready',
          severity: brief.severity || 'warning'
        });
      }
    });
    (state.sessions || []).forEach(function (sess) {
      var sid = sessionIdOf(sess);
      var prob = safeText(sess && sess.problem);
      if (sid && !seen[sid] && prob.indexOf('[主动异常预检]') === 0) {
        seen[sid] = true;
        items.push({
          session_id: sid,
          title: prob,
          state: sessionStatus(sess),
          severity: 'info'
        });
      }
    });
    if (!items.length) return;
    var box = el('section', 'diagnosis-agent-context-banner');
    box.setAttribute('aria-label', '系统主动发现的异常诊断');
    var copy = el('div', 'diagnosis-agent-context-main');
    var latest = items[0];
    copy.appendChild(el('strong', '', '系统主动发现异常并完成低风险预检 (' + items.length + ')'));
    copy.appendChild(el('span', 'diagnosis-agent-context-path', latest.title + ' · 状态 ' + latest.state));
    box.appendChild(copy);
    var actions = el('div', 'diagnosis-agent-context-badges');
    actions.appendChild(button('查看预检与确认', function () { switchSession(latest.session_id); }, 'diagnosis-agent-primary'));
    box.appendChild(actions);
    container.appendChild(box);
  }

  function renderContextBanner(container) {
    var banner = el('section', 'diagnosis-agent-context-banner');
    var main = el('div', 'diagnosis-agent-context-main');
    var runtime = state.runtimeTarget || state.scope.runtime_target || {};
    var runtimeName = runtime.pod_name || runtime.workload_name || runtime.node_name || '';
    var contextCopy = el('div', '');
    contextCopy.appendChild(el('strong', '', (state.stableScope ? '已绑定 ' : '准备绑定 ') + scopeIdentity(state.scope) + ' 诊断上下文'));
    contextCopy.appendChild(el('span', 'diagnosis-agent-context-path', scopePath(state.scope) + (runtimeName ? ' · 当前运行目标 ' + runtimeName : '')));
    if (runtime.source === 'connection_pool') contextCopy.appendChild(el('span', 'diagnosis-agent-context-source', '由连接池当前连接提供运行目标'));
    main.appendChild(contextCopy);
    banner.appendChild(main);
    var badges = el('div', 'diagnosis-agent-context-badges');
    var runtimeStatus = safeText(runtime.status || (runtimeName ? 'resolved' : 'unresolved')).toLowerCase();
    var runtimeResolved = runtimeStatus === 'resolved' || runtimeStatus === 'ready';
    var runtimeLabel = runtimeResolved
      ? (state.scope.scope_type === 'service' ? '运行目标已按服务解析' : '运行目标已解析')
      : '运行目标未解析';
    badges.appendChild(el('span', 'diagnosis-agent-status-pill ' + (runtimeResolved ? 'diagnosis-agent-status-good' : 'diagnosis-agent-status-warning'), runtimeLabel));
    badges.appendChild(el('span', 'diagnosis-agent-status-pill', state.sessionId ? '会话已持久化' : '等待创建会话'));
    banner.appendChild(badges);
    container.appendChild(banner);
  }

  function scopeSummaryText() {
    if (!state.stableScope) return '设置诊断目标';
    var parts = [state.scope.cluster_name, state.scope.namespace];
    var target = state.scope.service_name || state.scope.pod_name || state.scope.node_name || state.scope.workload_name;
    if (target) parts.push(target);
    var summary = parts.filter(Boolean).join(' / ');
    return summary ? '诊断目标：' + summary : '查看诊断目标';
  }

  function renderScope(container) {
    var details = el('details', 'diagnosis-agent-scope');
    details.open = !state.stableScope;
    var summary = el('summary', '', scopeSummaryText());
    details.appendChild(summary);
    var fields = el('div', 'diagnosis-agent-scope-fields');
    fields.appendChild(el('p', 'diagnosis-agent-scope-help', '选择要排查的 Kubernetes 对象，系统将围绕该目标采集只读证据。'));
    var typeField = el('label', 'diagnosis-agent-scope-field');
    typeField.appendChild(el('span', '', '目标类型'));
    var type = document.createElement('select');
    type.disabled = state.stableScope;
    type.setAttribute('data-agent-focus', 'scope-type');
    SCOPE_TYPES.forEach(function (value) {
      var option = el('option', '', SCOPE_TYPE_LABELS[value]);
      option.value = value;
      option.selected = state.scope.scope_type === value;
      type.appendChild(option);
    });
    type.addEventListener('change', function () {
      state.scope = normalizeScope({ scope_type: type.value, cluster_name: state.scope.cluster_name });
      notify();
    });
    typeField.appendChild(type);
    fields.appendChild(typeField);
    scopeFields(state.scope.scope_type).forEach(function (field) {
      var fieldLabel = SCOPE_LABELS[field] || field;
      var wrapper = el('label', 'diagnosis-agent-scope-field');
      wrapper.appendChild(el('span', '', fieldLabel));
      var input = document.createElement('input');
      input.value = state.scope[field] || '';
      input.placeholder = fieldLabel;
      input.setAttribute('data-agent-focus', 'scope-' + field);
      input.disabled = state.stableScope;
      input.addEventListener('input', function () {
        if (state.scope.scope_type === 'pod' && state.scope[field] !== input.value) {
          delete state.scope.pod_uid;
          state.scope.container_name = '';
          state.runtimeTarget = state.scope.runtime_target = {};
        }
        state.scope[field] = input.value;
      });
      wrapper.appendChild(input);
      fields.appendChild(wrapper);
    });
    var actions = el('div', 'diagnosis-agent-scope-actions');
    actions.appendChild(button('新建诊断', function () { newDiagnosis(state.scope); }, 'diagnosis-agent-button'));
    fields.appendChild(actions);
    details.appendChild(fields);
    container.appendChild(details);
  }

  function renderTaskProgress(container) {
    var stages = taskStages();
    var section = el('section', 'diagnosis-agent-task-progress' + (hasLiveDiagnosisWork() ? ' is-active' : ''));
    section.setAttribute('aria-label', '诊断任务进度');
    section.setAttribute('role', 'status');
    section.setAttribute('aria-live', 'polite');
    var list = el('ol', 'diagnosis-agent-task-stage-list');
    stages.forEach(function (stage, index) {
      var className = 'diagnosis-agent-task-stage';
      if (stage.complete) className += ' is-complete';
      if (stage.current) className += ' is-current';
      var item = el('li', className);
      item.setAttribute('data-stage', stage.key);
      if (stage.current) item.setAttribute('aria-current', 'step');
      item.setAttribute('aria-label', stage.label + '：' + stage.status);
      item.appendChild(el('span', 'diagnosis-agent-task-stage-dot', stage.complete ? '✓' : String(index + 1)));
      var label = el('span', 'diagnosis-agent-task-stage-label');
      label.appendChild(el('strong', '', stage.label));
      label.appendChild(el('span', 'diagnosis-agent-task-stage-status', stage.status));
      item.appendChild(label);
      list.appendChild(item);
    });
    section.appendChild(list);
    container.appendChild(section);
  }

  function renderMobileNavigation(container) {
    var navigation = el('nav', 'diagnosis-agent-mobile-nav');
    navigation.setAttribute('aria-label', '诊断阶段导航');
    [
      ['process', '过程'],
      ['plan', '计划'],
      ['results', '结果'],
      ['followup', '追问']
    ].forEach(function (item) {
      var stage = item[0];
      var control = button(item[1], function () {
        state.mobileStage = stage;
        notify();
      }, 'diagnosis-agent-mobile-stage-button');
      control.setAttribute('aria-pressed', String(state.mobileStage === stage));
      navigation.appendChild(control);
    });
    container.appendChild(navigation);
  }

  function renderComposer(container) {
    var composer = el('section', 'diagnosis-agent-composer' + (state.composerExpanded ? '' : ' is-collapsed'));
    composer.setAttribute('data-mobile-panel', 'process');
    if (!state.composerExpanded) {
      var summary = el('div', 'diagnosis-agent-problem-summary');
      var summaryCopy = el('div', 'diagnosis-agent-problem-summary-copy');
      summaryCopy.appendChild(el('strong', '', '当前问题摘要'));
      summaryCopy.appendChild(el('p', 'diagnosis-agent-problem-summary-text', state.problem || '等待问题描述'));
      summary.appendChild(summaryCopy);
      summary.appendChild(button('编辑问题', function () {
        state.composerExpanded = true;
        state.mobileStage = 'process';
        notify();
      }, 'diagnosis-agent-button diagnosis-agent-problem-edit'));
      composer.appendChild(summary);
      container.appendChild(composer);
      return;
    }
    var head = el('div', 'diagnosis-agent-composer-head');
    var copy = el('div', '');
    copy.appendChild(el('strong', '', state.sessionId ? '继续描述或补充问题' : '描述需要诊断的问题'));
    copy.appendChild(el('span', '', '选择场景查看排查步骤，可补充异常时间、影响范围和近期变更。'));
    head.appendChild(copy);
    head.appendChild(el('span', 'diagnosis-agent-status-pill diagnosis-agent-status-ai', 'Agent 生成计划 · 执行受 SafetyGate 管控'));
    composer.appendChild(head);
    var problem = document.createElement('textarea');
    problem.value = state.problem;
    problem.placeholder = '例如：payment-service CPU 持续超过 80%，接口 P99 同时升高，请定位最可能原因。';
    problem.setAttribute('aria-label', '诊断问题描述');
    problem.setAttribute('data-agent-focus', 'problem');
    problem.addEventListener('input', function () { state.problem = problem.value; });
    composer.appendChild(problem);
    var actions = el('div', 'diagnosis-agent-composer-actions');
    var suggestions = el('div', 'diagnosis-agent-suggestions');
    suggestions.setAttribute('role', 'group');
    suggestions.setAttribute('aria-label', '选择排查场景');
    SCENARIOS.forEach(function (item) {
      var chip = button(item.label, function () { chooseScenario(item); }, 'diagnosis-agent-chip');
      chip.setAttribute('aria-pressed', String(state.scenario === item));
      chip.setAttribute('data-agent-focus', 'scenario-' + item.id);
      chip.disabled = state.loading;
      suggestions.appendChild(chip);
    });
    composer.appendChild(suggestions);
    if (state.scenario) composer.appendChild(scenarioGuide(state.scenario));
    actions.appendChild(el('span', '', '仅提交输入框内的描述，选择场景不会执行采集。'));
    var startButton = button(state.loading ? '诊断处理中…' : state.sessionId ? '更新诊断计划' : '开始智能诊断', function () { start(problem.value); }, 'diagnosis-agent-primary');
    startButton.disabled = state.loading;
    actions.appendChild(startButton);
    composer.appendChild(actions);
    container.appendChild(composer);
  }

  var COLLECTION_REASONS = {
    deadlock_observed: '已检测到死锁。核对线程栈，并用完整线程转储检查锁持有关系，繁忙线程栈可能遗漏阻塞线程。',
    gc_worker_busy: '繁忙线程包含 GC 工作线程。先核对收集器和 JVM 启动时间，累计耗时不能代表当前 GC 压力。',
    busy_thread: '已有繁忙线程记录。优先核对同一时段的调用栈，确认 CPU 消耗位置。',
    plan_order: '按原计划补齐低风险证据。',
    confirm_after_checks: '先核对低风险结果，再评估是否需要此步骤。'
  };

  function timelineReport(payload) {
    return payload.report_id && state.reports.find(function (row) {
      return row.report_id === payload.report_id && row.session_id === state.sessionId &&
        row.version === payload.version;
    });
  }

  function timelineEvidence(item, eventStatus) {
    var attributes = item.attributes || {};
    var signal = item.source === 'anomaly_detector' && item.governed === false && !item.run_id &&
      ['pod_snapshot', 'kubernetes_event'].includes(item.evidence_type);
    var observed = signal && !item.status && eventStatus === 'completed';
    var recorded = observed || ['success', 'observed'].includes(item.status);
    var label = recorded ? (signal ? '告警现场' : '已记录') : (item.status ? evidenceStatusLabel(item) : '状态未提供');
    var detail = item.evidence_type === 'pod_snapshot' ? attributes.status?.phase || attributes.phase :
      item.evidence_type === 'kubernetes_event' ? attributes.reason : '';
    return {failed: !recorded, text: [cpuEvidenceLabel(item), label, recorded && detail].filter(Boolean).join(' · ')};
  }

  function timelineEntry(event) {
    var p = event.payload || {};
    var type = event.type;
    var title = Object.hasOwn(EVENT_LABELS, type) ? EVENT_LABELS[type] : '诊断事件';
    var text = eventSummary(event);
    var refs = [];
    var metrics = window.DiagnosisMetrics || {};
    var label = function (labels, key, fallback) {
      return labels && Object.hasOwn(labels, key) ? labels[key] : fallback;
    };
    var time = function (seconds) {
      return Number.isFinite(seconds) ? new Date(seconds * 1000).toLocaleString('zh-CN', {hour12:false}) : '';
    };
    var failed = ['failed','error','report_generation_failed'].includes(type) ||
      ['failed','cancelled','error','corrupt','timeout','unavailable','partial'].includes(event.status);
    var change = p.change_ref ? ' · ' + p.change_ref : '';
    if (type === 'action_retry') {
      var d = p.collection_decision || {};
      var target = d.evidence_type ? cpuEvidenceLabel(d) : event.plan_step_id || event.action_id;
      text = [target, p.attempt && '第 ' + p.attempt + ' 次尝试', p.retry_of_sequence_no && '重试 #' + p.retry_of_sequence_no,
        label(COLLECTION_REASONS,d.reason,''), d.source_evidence_id && '依据 ' + d.source_evidence_id].filter(Boolean).join(' · ');
      if (d.source_evidence_id) refs.push(d.source_evidence_id);
    } else if (type === 'evidence') {
      var items = Array.isArray(p.evidence_items) ? p.evidence_items.filter(Boolean) : [];
      var facts = items.map(function (item) { return timelineEvidence(item, event.status); });
      failed = failed || facts.some(function (fact) { return fact.failed; });
      if (failed || !items.length) title = failed ? '采集异常' : '等待核对证据';
      refs = items.map(function (item) { return item.evidence_id; }).filter(Boolean);
      text = facts.map(function (fact) { return fact.text; }).join('，') || p.reason || '未返回可核实的证据条目。';
    } else if (type === 'correlation') {
      var hypotheses = function (list) {
        return Array.isArray(list) && list.length ? list.map(function (id) {
          return label(metrics.names,id,id);
        }).join('、') : '无';
      };
      text = '有证据支持的假设 · ' + hypotheses(p.supported_hypotheses) +
        '。存在反证的假设 · ' + hypotheses(p.contradicted_hypotheses) + '。';
    } else if (type === 'report') {
      var report = timelineReport(p);
      failed = failed || p.status === 'failed' || report?.status === 'failed';
      title = failed ? '报告生成失败' : '诊断报告';
      text = (p.version ? '版本 ' + p.version : '报告记录') +
        (Array.isArray(p.evidence_ids) ? ' · 引用 ' + p.evidence_ids.length + ' 条证据' : '');
      if (!failed && report?.status === 'generated' && Array.isArray(report.root_causes)) {
        var cause = report.root_causes.find(function (item) { return item && item.text; });
        if (cause) text += ' · 当时的候选根因 · ' + safeText(cause.text).slice(0,180);
      }
    } else if (type === 'incident_comparison') {
      var signals = (Array.isArray(p.candidates) ? p.candidates : []).filter(function (c) { return c && c.state === 'signal'; });
      text = (time(p.during?.start) ? '告警触发 ' + time(p.during.start) + ' · ' : '') +
        (signals.map(function (c) { return label(metrics.names, c.id, '待核实线索'); }).join('、') || '暂无明确的 Pod 异常线索');
    } else if (type === 'incident_feedback' || type === 'incident_cause') {
      text = (type === 'incident_feedback' ? label(metrics.decisions,p.decision,'待核实') + ' · ' : '') +
        label(metrics.names,p.recommendation || p.cause,'未分类建议') + change;
    } else if (type === 'service_verification' || type === 'incident_verification') {
      var outcome = p.assessment?.outcome || p.outcome;
      failed = ['relapsed','not_recovered'].includes(outcome);
      var reasons = (Array.isArray(p.assessment?.reasons) ? p.assessment.reasons : [])
        .map(function (key) { return label(metrics.reasons,key,''); }).filter(Boolean);
      text = label(metrics.effects,outcome,'证据不足') + change + (reasons.length ? ' · ' + reasons.join('，') : '');
    } else if (type === 'plan') {
      text = Array.isArray((p.plan || p).steps) ? '计划包含 ' + (p.plan || p).steps.length + ' 个步骤' : '计划已记录';
    } else if (type === 'tool_start' || type === 'failed') {
      text = [event.plan_step_id || event.action_id, event.run_id, p.reason || p.reason_code].filter(Boolean).join(' · ') || text;
    }
    return {title:title, text:text, refs:refs, failed:failed,
      stamp:time(p.observed_at) || safeText(event.created_at).replace('T',' ').slice(0,19)};
  }

  function renderTimeline(container) {
    var pane = el('section', 'diagnosis-agent-timeline');
    pane.setAttribute('data-mobile-panel', 'process');
    var events = state.events.filter(function (event) {
      return !state.decisionsOnly || ['need_confirmation','need_action','action_retry','action_reconciliation_confirmed',
        'failed','error','report','correlation','report_generation_failed','incident_feedback','incident_cause',
        'incident_comparison','incident_verification','service_verification'].includes(event.type) ||
        (event.type === 'evidence' && timelineEntry(event).failed);
    });
    events.sort(function (a,b) { return (a.sequence_no || Infinity) - (b.sequence_no || Infinity); });
    appendSectionHeading(pane, '诊断过程', state.events.length ?
      '显示 ' + Math.min(state.timelineLimit,events.length) + ' / ' + events.length + ' 条' : '等待开始');
    if (state.events.length) {
      var toggle = button('只看决策与异常', function () {
        state.decisionsOnly = !state.decisionsOnly;
        state.timelineLimit = 20;
        notify();
      });
      toggle.setAttribute('aria-pressed', String(state.decisionsOnly));
      toggle.setAttribute('data-agent-focus','timeline-filter');
      pane.appendChild(toggle);
    }
    if (events.length > state.timelineLimit) {
      var more = button('查看更早记录', function () { state.timelineLimit += 20; notify(); });
      more.setAttribute('data-agent-focus','timeline-more');
      pane.appendChild(more);
    }
    if (!events.length && state.decisionsOnly) pane.appendChild(el('p','diagnosis-agent-empty','暂无决策或异常记录。'));
    events.slice(-state.timelineLimit).forEach(function (event) {
      var entry = timelineEntry(event);
      var type = EVENT_TYPES.indexOf(event.type) >= 0 ? event.type : 'analysis';
      var card = el('article', 'diagnosis-agent-event diagnosis-agent-event-' + (entry.failed ? 'failed' : type));
      var header = el('div', 'diagnosis-agent-event-head');
      header.appendChild(el('strong', '', entry.title));
      header.appendChild(el('span', '', [entry.stamp, event.sequence_no && '#' + event.sequence_no].filter(Boolean).join(' · ')));
      card.appendChild(header);
      card.appendChild(el('p', '', entry.text));
      var payload = event.payload || {};
      if (entry.refs.length) renderCorrelationEvidenceRefs(card, entry.refs);
      if (event.type === 'report' && timelineReport(payload)) {
        card.appendChild(button('查看报告版本 ' + payload.version, function () { selectReport(payload.report_id); }));
      }
      if (event.type === 'analysis' && Array.isArray(payload.hypotheses) && payload.hypotheses.length) {
        card.appendChild(el('p', 'diagnosis-agent-event-detail', '假设：' + payload.hypotheses.map(function (item) { return item.title || item.summary || item; }).join('；')));
      }
      if (event.type === 'external_analysis') {
        var sourceLabel = payload.agent_name || payload.agent_source || 'external_mcp';
        var detailText = '来源 ' + sourceLabel + (payload.root_cause ? ' · 根因：' + payload.root_cause : '');
        card.appendChild(el('p', 'diagnosis-agent-event-detail', detailText));
        if (Array.isArray(payload.supporting_evidence_ids) && payload.supporting_evidence_ids.length) {
          renderCorrelationEvidenceRefs(card, payload.supporting_evidence_ids);
        }
        if (payload.requires_human_decision) {
          card.appendChild(el('small', 'diagnosis-agent-event-detail', '需人工结合业务确认最终归因或执行建议'));
        }
      }
      if (event.type === 'role_result') card.appendChild(el('p', 'diagnosis-agent-event-detail', '诊断角色：' + (payload.role_name || payload.role_key || event.role_key || '已完成')));
      if (event.type === 'evidence' && (event.run_id || payload.run_id)) {
        card.appendChild(el('p', 'diagnosis-agent-event-detail', '任务编号 · ' + (event.run_id || payload.run_id)));
      }
      if (event.type === 'need_action' && event.action_id && pendingConfirmation(event.action_id) === event) {
        var target = payload.navigation || payload.target;
        if (reconciliationActionId(event)) {
          card.appendChild(button('人工核对 Task Center 是否已启动', function () { requestReconciliationRetry(event); }, 'diagnosis-agent-primary'));
        } else if (target === 'advanced-diagnosis' && typeof window.navigateToDiagnosis === 'function') {
          card.appendChild(button('前往高级诊断', function () { window.navigateToDiagnosis('quick'); }, 'diagnosis-agent-button'));
        } else if (state.sessionId) {
          card.appendChild(button('问题处理后重新规划', function () { start(state.problem); }, 'diagnosis-agent-button'));
        }
      }
      pane.appendChild(card);
    });
    if (state.events.length === 0) pane.appendChild(el('p', 'diagnosis-agent-empty', 'Agent 尚未开始分析。创建会话后会显示问题理解、诊断角色输出、计划、执行和 Evidence 事件。'));
    container.appendChild(pane);
  }

  function gapStep(report, type) {
    if (!report || !type || report.status !== 'generated' || report.session_id !== state.sessionId ||
        (state.reviewReportId && state.reviewReportId !== report.report_id) ||
        (state.plan && state.plan.session_id && state.plan.session_id !== state.sessionId) ||
        report !== state.activeReport || !currentPlanId() || report.plan_id !== currentPlanId() ||
        state.switchingSessionId || state.sessionsError || state.evidenceTerminal ||
        state.reports.some(function (row) { return Number(row.version) > Number(report.version); })) return null;
    var matches = planSteps().filter(function (step) {
      return step.action_id && Array.isArray(step.evidence_expectation) && step.evidence_expectation.includes(type);
    });
    return matches.length === 1 ? matches[0] : null;
  }

  // Reuse only the current plan's validated /evidence projection, never report prose.
  function gapEvidence(report, type) {
    var step = gapStep(report, type);
    return step ? evidenceForStep(step, type) : null;
  }

  function gapPriority(report, type, step) {
    if (state.collectionReview?.plan_id === report.plan_id && state.collectionReview.reason === 'target_changed') {
      return [null, '证据来自不同实例，先核对目标。'];
    }
    if (step.requires_confirmation || isProfilerCpu(step) || stepRisk(step) !== 'low') {
      return [100, '先核对低风险结果，再评估是否需要此步骤。'];
    }
    var review = state.collectionReview;
    if (review && review.plan_id === report.plan_id) {
      var decision = review.pending.find(function (item) {
        return item.action_id === step.action_id && item.evidence_type === type;
      });
      if (!decision) return [null, '请核对已归档证据与计划状态。'];
      var signalTypes = {deadlock_observed:'gc_summary', gc_worker_busy:'top_cpu_threads', busy_thread:'top_cpu_threads'};
      var source = Object.hasOwn(signalTypes, decision.reason) && gapEvidence(report, signalTypes[decision.reason]);
      if (source && source.evidence_id === decision.source_evidence_id) {
        return [decision.priority, COLLECTION_REASONS[decision.reason]];
      }
    }
    return [10 + planSteps().indexOf(step), '按原计划补齐低风险证据。'];
  }

  function gapGuide(report, type) {
    var step = gapStep(report, type);
    if (!step) return null;
    var risk = {high:'高风险', medium:'中风险', low:'低风险', unknown:'风险未知'}[stepRisk(step)];
    var duration = step.params && step.params.duration;
    var info = [stepTitle(step, planSteps().indexOf(step)), risk];
    if (isProfilerCpu(step) && Number.isFinite(duration)) info.push('采样 ' + duration + ' 秒');
    else if (Number.isFinite(step.timeout_seconds)) info.push('超时上限 ' + step.timeout_seconds + ' 秒');
    var action = actionStatus(step.action_id);
    var existing = gapEvidence(report, type);
    var priority = gapPriority(report, type, step);
    var unavailable = isBlockedStep(step) || action.state === 'running' || action.state === 'pending' ||
      (action.state === 'terminal' && action.outcome !== 'failed') || Boolean(existing);
    if (state.collectionReview?.plan_id === report.plan_id && state.collectionReview.reason === 'target_changed') {
      info.push('证据来自不同实例，先核对目标');
    } else if (existing) info.push('已有成功证据，请查看后重新生成报告，无需重复采集');
    else if (action.state === 'running') info.push('任务运行中，请等待结果');
    else if (action.state === 'terminal') info.push(action.outcome === 'failed' ?
      '上次执行失败，先核对失败原因' : '任务已结束，先核对证据是否归档');
    else if (isBlockedStep(step) || pendingConfirmation(step.action_id)?.type === 'need_action') info.push('需先处理阻塞');
    else if (action.state === 'pending') info.push('等待处理原请求，请勿重复提交');
    else if (step.requires_confirmation) info.push('需人工确认');
    return {
      description: info.join(' · '),
      priority: unavailable ? null : priority[0],
      reason: action.outcome === 'failed' ? priority[1] + '先检查失败原因，确认可重试后再补采。' : priority[1],
      inspect: existing ? function () {
        if (gapEvidence(report, type) === existing) selectEvidence(existing.evidence_id);
      } : null,
      locate: function () {
        if (gapStep(report, type) !== step) return;
        state.mobileStage = 'plan';
        notify();
        var index = planSteps().indexOf(step);
        state.mounts.forEach(function (mount) {
          var card = mount.querySelector('[data-agent-step-index="' + index + '"]');
          if (card && card.getClientRects().length) {
            card.focus({preventScroll:true});
            card.scrollIntoView({block:'center', inline:'nearest'});
          }
        });
      }
    };
  }

  function renderPlan(container) {
    var pane = el('section', 'diagnosis-agent-plan');
    pane.setAttribute('data-mobile-panel', 'plan');
    var steps = planSteps();
    appendSectionHeading(pane, '诊断计划', steps.length ? steps.length + ' 个受控步骤' : '等待生成');
    var hypotheses = state.plan && state.plan.hypotheses || state.analysis && state.analysis.hypotheses || [];
    if (hypotheses.length) pane.appendChild(el('p', 'diagnosis-agent-plan-hypotheses', '当前假设：' + hypotheses.map(function (item) { return item.title || item.summary || item; }).join('；')));
    var grid = el('div', 'diagnosis-agent-plan-grid');
    steps.forEach(function (step, index) {
      var evidence = evidenceForStep(step);
      var pending = pendingConfirmation(step.action_id);
      var action = actionStatus(step.action_id);
      var risk = stepRisk(step);
      var needsAction = isBlockedStep(step) || Boolean(pending && pending.type === 'need_action');
      var card = el('article', 'diagnosis-agent-step' + (needsAction ? ' diagnosis-agent-step-blocked' : evidence ? ' diagnosis-agent-step-complete' : action.state === 'running' ? ' diagnosis-agent-step-running' : pending ? ' diagnosis-agent-step-confirm' : action.state === 'terminal' && action.outcome === 'failed' ? ' diagnosis-agent-step-failed' : ''));
      card.setAttribute('data-agent-step-index', String(index));
      card.setAttribute('tabindex', '-1');
      var header = el('div', 'diagnosis-agent-step-head');
      header.appendChild(el('span', 'diagnosis-agent-step-index', 'STEP ' + String(index + 1).padStart(2, '0')));
      header.appendChild(el('span', 'diagnosis-agent-risk diagnosis-agent-risk-' + risk, risk === 'high' ? '高风险' : risk === 'medium' ? '中风险' : risk === 'low' ? '低风险' : '风险未知'));
      card.appendChild(header);
      card.appendChild(el('strong', 'diagnosis-agent-step-title', stepTitle(step, index)));
      card.appendChild(el('p', '', step.description || step.summary || step.display && step.display.description || '由诊断计划生成的受控能力调用。'));
      renderProfilerCard(card, step);
      var meta = el('div', 'diagnosis-agent-step-meta');
      meta.appendChild(el('span', '', '来源 ' + (stepSource(step) || '平台能力')));
      meta.appendChild(el('span', '', '证据预期 ' + (stepEvidenceExpectation(step) || '运行事实')));
      meta.appendChild(el('span', '', '超时 ' + safeText(step.timeout_seconds || 60) + ' 秒'));
      meta.appendChild(el('span', '', '人工确认 ' + (step.requires_confirmation ? '需要' : '不需要')));
      card.appendChild(meta);
      if (needsAction) {
        card.appendChild(el('span', 'diagnosis-agent-step-state diagnosis-agent-step-state-blocked', '需要处理 · ' + blockingReasonText(step, pending)));
        var reqAction = requiredAction(pending);
        if (reqAction && reqAction.type === 'reconcile_task_center_run') {
          card.appendChild(button('人工核对 Task Center 是否已启动', function () { requestReconciliationRetry(pending); }, 'diagnosis-agent-primary'));
        } else if (reqAction && reqAction.type === 'toolbox_distribution') {
          if (typeof window.switchTab === 'function') {
            card.appendChild(button('前往工具箱分发', function () { window.switchTab('toolbox'); }, 'diagnosis-agent-button'));
          }
          if (state.sessionId) {
            card.appendChild(button('分发后重试继续', function () { retryFailed(); }, 'diagnosis-agent-primary'));
          }
        }
      } else if (evidence) {
        card.appendChild(el('span', 'diagnosis-agent-step-state diagnosis-agent-step-state-complete', '已生成证据 ' + evidence.evidence_id));
        card.appendChild(button('查看证据', function () { selectEvidence(evidence.evidence_id); }, 'diagnosis-agent-button'));
      } else if (action.state === 'running') {
        card.appendChild(el('span', 'diagnosis-agent-step-state diagnosis-agent-step-state-running', isProfilerCpu(step) ? '采样运行中' : '执行运行中'));
        var runningButton = button(isProfilerCpu(step) ? '采样运行中' : '执行运行中', function () {}, 'diagnosis-agent-button');
        runningButton.disabled = true;
        card.appendChild(runningButton);
      } else if (action.state === 'terminal') {
        if (action.outcome === 'failed') {
          card.appendChild(el('span', 'diagnosis-agent-step-state diagnosis-agent-step-state-failed', isProfilerCpu(step) ? 'CPU 采样失败，可重试' : '执行失败，可重试'));
          card.appendChild(button(isProfilerCpu(step) ? '重试 CPU 采样' : '重试执行', function () { retryStep(step, action.sequence); }, 'diagnosis-agent-button'));
        } else {
          card.appendChild(el('span', 'diagnosis-agent-step-state diagnosis-agent-step-state-complete', '执行完成，等待 Evidence 归档'));
        }
      } else if (pending) {
        card.appendChild(el('span', 'diagnosis-agent-step-state diagnosis-agent-step-state-confirm', '等待人工确认'));
        var confirmLabel = state.confirmingActionId === step.action_id ? '确认处理中…' : (isProfilerCpu(step) ? '确认并开始 30 秒 CPU 采样' : '确认并执行');
        var confirmButton = button(confirmLabel, function () { confirm(step.action_id); }, 'diagnosis-agent-primary');
        confirmButton.disabled = state.confirmingActionId === step.action_id;
        card.appendChild(confirmButton);
      } else if (step.action_id) {
        var executeButton = button(risk === 'unknown' ? '风险未知，禁止执行' : state.executingActionId === step.action_id ? '预检与执行中…' : step.requires_confirmation ? '查看风险并准备执行' : '执行低风险步骤', function () { execute(step.action_id); }, step.requires_confirmation ? 'diagnosis-agent-button' : 'diagnosis-agent-primary');
        executeButton.disabled = risk === 'unknown' || state.executingActionId === step.action_id;
        card.appendChild(executeButton);
      }
      grid.appendChild(card);
    });
    if (!steps.length) {
      grid.appendChild(el('p', 'diagnosis-agent-empty', state.sessionId ? '当前专家没有匹配到可执行能力，或运行目标尚未解析。请检查工具分发、能力适配和 Scope 状态。' : '描述问题后，Agent 会基于专家假设和 Capability Registry 生成计划。'));
      if (state.sessionId && typeof window.navigateToDiagnosis === 'function') {
        grid.appendChild(button('转到高级人工诊断', function () { window.navigateToDiagnosis('quick'); }, 'diagnosis-agent-button'));
      }
    }
    pane.appendChild(grid);
    container.appendChild(pane);
  }

  function renderDecision(container) {
    var decision = el('section', 'diagnosis-agent-decision');
    var steps = planSteps();
    var nextStep = steps.find(function (step) { return !evidenceForStep(step); });
    var review = state.collectionReview;
    if (review && review.plan_id === currentPlanId() && nextStep && actionStatus(nextStep.action_id).outcome === 'failed') {
      var retry = review.pending.find(function (item) {
        return actionStatus(item.action_id).outcome === 'failed';
      });
      if (retry) nextStep = steps.find(function (step) { return step.action_id === retry.action_id; }) || nextStep;
    }
    var copy = el('div', 'diagnosis-agent-decision-copy');
    copy.appendChild(el('span', 'diagnosis-agent-decision-kicker', '推荐下一步'));
    if (review && review.plan_id === currentPlanId()) {
      var coverage = {complete:'计划证据已齐，仍需核实根因', unknown:'证据质量或执行条件待核实',
        needs_collection:'尚缺 ' + review.pending.length + ' 类证据'};
      if (review.reason === 'target_changed') copy.appendChild(el('p', '', '证据来自不同实例，请核对目标后重新诊断。'));
      else if (Object.hasOwn(coverage, review.state)) copy.appendChild(el('p', '', coverage[review.state]));
    }
    if (!nextStep) {
      copy.appendChild(el('strong', '', steps.length ? '诊断步骤已完成，可生成或更新报告' : state.sessionId ? '当前没有可执行计划' : '等待 Agent 生成诊断计划'));
      copy.appendChild(el('p', '', steps.length ? '正式报告只引用当前会话的 Evidence，不把模型文本当作执行事实。' : state.sessionId ? '检查运行目标和能力适配，或转到高级人工诊断继续处理。' : '先描述问题并确认稳定诊断范围。'));
    } else {
      var pending = pendingConfirmation(nextStep.action_id);
      var nextAction = actionStatus(nextStep.action_id);
      copy.appendChild(el('strong', '', nextAction.state === 'running' ? (isProfilerCpu(nextStep) ? 'CPU 采样运行中' : '执行运行中') : pending ? '确认执行：' + stepTitle(nextStep, steps.indexOf(nextStep)) : stepTitle(nextStep, steps.indexOf(nextStep))));
      copy.appendChild(el('p', '', nextAction.state === 'terminal' ? (nextAction.outcome === 'failed' ? '执行失败，请通过明确的重试操作重新发起。' : '执行已完成，等待 Evidence 归档。') : pending ? eventSummary(pending) : '该步骤将先经过 Capability Registry、SafetyGate 和 Task Center，完成后生成可追溯 Evidence。'));
      var facts = el('div', 'diagnosis-agent-decision-facts');
      facts.appendChild(el('span', '', '风险 ' + (stepRisk(nextStep) === 'unknown' ? '未知（禁止执行）' : stepRisk(nextStep))));
      facts.appendChild(el('span', '', '超时 ' + safeText(nextStep.timeout_seconds || 60) + ' 秒'));
      facts.appendChild(el('span', '', '目标 ' + safeText(nextStep.target || scopeIdentity(state.scope))));
      facts.appendChild(el('span', '', '产出 ' + (stepEvidenceExpectation(nextStep) || 'Evidence')));
      copy.appendChild(facts);
    }
    decision.appendChild(copy);
    var actions = el('div', 'diagnosis-agent-decision-actions');
    if (nextStep && nextStep.action_id) {
      var confirmation = pendingConfirmation(nextStep.action_id);
      var nextActionStatus = actionStatus(nextStep.action_id);
      if (nextActionStatus.state === 'running') {
        var running = button(isProfilerCpu(nextStep) ? '采样运行中' : '执行运行中', function () {}, 'diagnosis-agent-primary');
        running.disabled = true;
        actions.appendChild(running);
      } else if (confirmation && reconciliationActionId(confirmation)) {
        actions.appendChild(button('人工核对 Task Center 是否已启动', function () { requestReconciliationRetry(confirmation); }, 'diagnosis-agent-primary'));
      } else if (nextActionStatus.state === 'terminal' && nextActionStatus.outcome === 'failed') {
        actions.appendChild(button(isProfilerCpu(nextStep) ? '重试 CPU 采样' : '重试执行', function () { retryStep(nextStep, nextActionStatus.sequence); }, 'diagnosis-agent-primary'));
      } else if (nextActionStatus.state !== 'terminal') {
        var actionButton = confirmation
          ? button(state.confirmingActionId === nextStep.action_id ? '确认处理中…' : (isProfilerCpu(nextStep) ? '确认并开始 30 秒 CPU 采样' : '确认并执行'), function () { confirm(nextStep.action_id); }, 'diagnosis-agent-primary')
          : button(state.executingActionId === nextStep.action_id ? '处理中…' : nextStep.requires_confirmation ? '查看风险并准备执行' : '执行推荐步骤', function () { execute(nextStep.action_id); }, 'diagnosis-agent-primary');
        actionButton.disabled = stepRisk(nextStep) === 'unknown' || state.confirmingActionId === nextStep.action_id || state.executingActionId === nextStep.action_id;
        actions.appendChild(actionButton);
      }
    } else if (steps.length && state.sessionId) {
      var reportButton = button(state.reportStatus === 'generated' ? '重新生成报告' : '生成诊断报告', function () { generate(state.reportStatus === 'generated'); }, 'diagnosis-agent-primary');
      reportButton.disabled = state.evidenceItems.length === 0;
      actions.appendChild(reportButton);
    }
    decision.appendChild(actions);
    container.appendChild(decision);
  }

  function renderFollowup(container) {
    var followup = el('section', 'diagnosis-agent-followup');
    followup.setAttribute('data-mobile-panel', 'followup');
    var copy = el('div', '');
    copy.appendChild(el('strong', '', '继续追问 Agent'));
    copy.appendChild(el('span', '', state.sessionId ? '保留当前 Scope、计划和 Evidence 上下文。' : '创建诊断会话后可持续追问。'));
    followup.appendChild(copy);
    var form = el('div', 'diagnosis-agent-followup-form');
    var input = document.createElement('input');
    input.value = state.followupDraft;
    input.placeholder = '例如：为什么暂时排除 GC？';
    input.setAttribute('aria-label', '继续追问 Agent');
    input.setAttribute('data-agent-focus', 'followup');
    input.disabled = !state.sessionId || state.loading;
    input.addEventListener('input', function () { state.followupDraft = input.value; });
    var send = function () {
      var question = input.value.trim();
      if (!question) return;
      state.followupDraft = '';
      start(question);
    };
    input.addEventListener('keydown', function (event) { if (event.key === 'Enter') { event.preventDefault(); send(); } });
    form.appendChild(input);
    var sendButton = button('发送追问', send, 'diagnosis-agent-button');
    sendButton.disabled = input.disabled;
    form.appendChild(sendButton);
    followup.appendChild(form);
    container.appendChild(followup);
  }

  function evidenceTarget(item) {
    var target = item.target_snapshot || {};
    return target.pod_name || target.service_name || target.workload_name || target.node_name || item.source_ref || '未提供';
  }

  function evidenceTime(item) {
    var range = item.time_range || {};
    return range.start && range.end ? range.start + ' → ' + range.end : item.collected_at || '未提供';
  }

  function formatBytes(value) {
    var bytes = Number(value);
    if (!isFinite(bytes) || bytes < 0) return '未提供';
    if (bytes < 1024) return bytes + ' B';
    var units = ['KB', 'MB', 'GB'];
    var size = bytes;
    for (var index = 0; index < units.length; index += 1) {
      size = size / 1024;
      if (size < 1024 || index === units.length - 1) return size.toFixed(size >= 10 ? 1 : 2).replace(/\.0+$/, '') + ' ' + units[index];
    }
    return bytes + ' B';
  }

  function outputSummary(value) {
    var output = safeText(value).trim();
    if (!output) return '无输出';
    return output.length > 1200 ? output.slice(0, 1200) + '…' : output;
  }

  function artifactDownloadUrl(runId, artifact) {
    var url = safeText(artifact && artifact.download_url).trim();
    var artifactId = artifact && (artifact.id || artifact.artifact_id);
    var fallback = runId && artifactId ? '/api/tasks/runs/' + encodeURIComponent(runId) + '/artifacts/' + encodeURIComponent(artifactId) + '/download' : '';
    if (!url) return fallback;
    try {
      var origin = window.location && window.location.origin || 'http://localhost';
      var parsed = new URL(url, origin);
      return parsed.origin === origin && parsed.pathname === fallback ? url : fallback;
    } catch (_) {
      return fallback;
    }
  }

  function renderRunInspector(container, evidence) {
    var runId = safeText(evidence.run_id).trim();
    if (!runId) return;
    var section = el('section', 'diagnosis-agent-run-inspector');
    section.setAttribute('role', 'status');
    section.setAttribute('aria-live', 'polite');
    section.setAttribute('aria-busy', String(state.loadingRunId === runId));
    appendSectionHeading(section, 'Task Center 运行详情', '运行 ID ' + runId);
    if (state.loadingRunId === runId) section.appendChild(el('p', 'diagnosis-agent-run-loading', '正在加载运行详情和产物…'));
    if (state.runDetailsError) section.appendChild(el('p', 'diagnosis-agent-run-warning', '运行详情不可用：' + state.runDetailsError));
    if (state.runArtifactsError) section.appendChild(el('p', 'diagnosis-agent-run-warning', '产物清单不可用：' + state.runArtifactsError));
    if (state.runDetails) {
      var details = state.runDetails;
      var meta = el('div', 'diagnosis-agent-run-meta');
      [
        ['运行状态', details.status || 'unknown'],
        ['开始时间', details.started_at || '未提供'],
        ['结束时间', details.finished_at || '未提供'],
        ['退出码', details.exit_code === undefined || details.exit_code === null ? '未提供' : details.exit_code]
      ].forEach(function (row) {
        var item = el('div', '');
        item.appendChild(el('span', '', row[0]));
        item.appendChild(el('strong', '', row[1]));
        meta.appendChild(item);
      });
      section.appendChild(meta);
      if (details.error || details.error_message) section.appendChild(el('p', 'diagnosis-agent-run-error', details.error || details.error_message));
      [['STDOUT', details.stdout], ['STDERR', details.stderr]].forEach(function (entry) {
        if (!safeText(entry[1]).trim()) return;
        var log = el('details', 'diagnosis-agent-run-log');
        log.appendChild(el('summary', '', entry[0] + ' 摘要'));
        log.appendChild(el('pre', '', outputSummary(entry[1])));
        section.appendChild(log);
      });
    }
    var artifactSection = el('div', 'diagnosis-agent-run-artifacts');
    artifactSection.appendChild(el('strong', '', '运行产物'));
    if (state.runArtifacts.length) {
      var artifactList = el('div', 'diagnosis-agent-run-artifact-list');
      state.runArtifacts.forEach(function (artifact) {
        var row = el('div', 'diagnosis-agent-run-artifact');
        var info = el('div', '');
        var artifactName = artifact.name || artifact.filename || artifact.id || artifact.artifact_id || '未命名产物';
        info.appendChild(el('strong', '', artifactName));
        info.appendChild(el('span', '', formatBytes(artifact.size_bytes === undefined ? artifact.size : artifact.size_bytes) + ' · ' + (artifact.type || artifact.content_type || artifact.mime_type || '未知类型')));
        row.appendChild(info);
        var downloadUrl = artifactDownloadUrl(runId, artifact);
        if (downloadUrl) {
          var download = el('a', 'diagnosis-agent-button diagnosis-agent-run-download', '下载');
          download.href = downloadUrl;
          download.setAttribute('download', '');
          download.setAttribute('aria-label', '下载产物 ' + artifactName);
          row.appendChild(download);
        }
        artifactList.appendChild(row);
      });
      artifactSection.appendChild(artifactList);
    } else if (state.loadingRunId !== runId && !state.runArtifactsError) {
      artifactSection.appendChild(el('p', 'diagnosis-agent-empty', '该运行没有可下载产物。'));
    }
    section.appendChild(artifactSection);
    container.appendChild(section);
  }

  function renderCorrelationEvidenceRefs(container, evidenceIds) {
    var ids = Array.isArray(evidenceIds) ? evidenceIds.filter(function (item) {
      var evidenceId = safeText(item).trim();
      return evidenceId && state.evidenceItems.some(function (evidence) { return String(evidence.evidence_id) === evidenceId; });
    }).map(String) : [];
    if (!ids.length) return false;
    var refs = el('div', 'diagnosis-agent-correlation-refs');
    ids.forEach(function (evidenceId) {
      var ref = button(evidenceId, function () { selectEvidence(evidenceId); }, 'diagnosis-agent-evidence-ref');
      ref.setAttribute('aria-label', '跳转到证据 ' + evidenceId);
      refs.appendChild(ref);
    });
    container.appendChild(refs);
    return true;
  }

  function renderCorrelationStatement(container, item, type) {
    var card = el('article', 'diagnosis-agent-correlation-statement diagnosis-agent-correlation-' + type);
    var label = type === 'fact' ? '事实' : '推断 · 非事实';
    card.appendChild(el('span', 'diagnosis-agent-correlation-label', label));
    var evidenceIds = Array.isArray(item && item.evidence_ids) ? item.evidence_ids.filter(function (evidenceId) { return safeText(evidenceId).trim(); }).map(String) : [];
    var factIsSafe = item
      && item.kind === 'fact'
      && evidenceIds.length
      && evidenceIds.every(function (evidenceId) {
        return state.evidenceItems.some(function (evidence) { return String(evidence.evidence_id) === evidenceId; });
      });
    if (type === 'fact' && !factIsSafe) {
      card.appendChild(el('p', 'diagnosis-agent-correlation-warning', '该项缺少 Evidence 引用，不能作为事实展示。'));
      container.appendChild(card);
      return;
    }
    card.appendChild(el('p', '', item && (item.text || item.message || item.summary) || '未提供说明'));
    if (!renderCorrelationEvidenceRefs(card, item && item.evidence_ids)) {
      card.appendChild(el('p', 'diagnosis-agent-correlation-warning', '未提供可跳转的 Evidence 引用。'));
    }
    container.appendChild(card);
  }

  function unresolvedSummary(item) {
    if (typeof item === 'string') return item;
    var source = item && typeof item === 'object' ? item : {};
    var parts = [];
    if (source.code) parts.push('代码 ' + source.code);
    if (source.message || source.summary || source.text) parts.push(source.message || source.summary || source.text);
    return parts.join(' · ') || '未提供安全结构化摘要。';
  }

  function renderCorrelation(container) {
    var section = el('section', 'diagnosis-agent-correlation');
    section.setAttribute('aria-label', 'Evidence 关联分析');
    appendSectionHeading(section, 'Evidence 关联分析', '事实与推断分层展示');
    var controls = el('div', 'diagnosis-agent-correlation-controls');
    var action = button(state.correlationLoading ? '关联分析中…' : '关联当前 Evidence', correlate, 'diagnosis-agent-button');
    action.disabled = !state.evidenceItems.length || state.correlationLoading || !state.sessionId;
    action.setAttribute('data-agent-focus', 'correlate');
    controls.appendChild(action);
    controls.appendChild(el('span', 'diagnosis-agent-correlation-count', '已选择 ' + state.evidenceItems.length + ' 条正式 Evidence'));
    section.appendChild(controls);
    if (state.correlationLoading) {
      var loading = el('p', 'diagnosis-agent-correlation-loading', '正在关联当前正式 Evidence，不会影响证据、日志或产物查看。');
      loading.setAttribute('role', 'status');
      loading.setAttribute('aria-live', 'polite');
      section.appendChild(loading);
    }
    if (state.correlationError) {
      var failure = el('p', 'diagnosis-agent-correlation-error', state.correlationError);
      failure.setAttribute('role', 'alert');
      section.appendChild(failure);
    }
    var correlation = state.correlation;
    if (!correlation) {
      if (!state.correlationLoading && !state.correlationError) section.appendChild(el('p', 'diagnosis-agent-empty', state.evidenceItems.length ? '关联当前 Evidence 后，将展示可追溯事实、推断和待补证据项。' : '当前计划没有正式 Evidence，不能执行关联分析。'));
      container.appendChild(section);
      return;
    }
    var facts = Array.isArray(correlation.facts) ? correlation.facts : [];
    var inferences = Array.isArray(correlation.inferences) ? correlation.inferences : [];
    var unresolved = Array.isArray(correlation.unresolved_items) ? correlation.unresolved_items : [];
    appendSectionHeading(section, 'Facts', facts.length + ' 项 · 必须可追溯');
    facts.forEach(function (item) { renderCorrelationStatement(section, item, 'fact'); });
    if (!facts.length) section.appendChild(el('p', 'diagnosis-agent-empty', '本次关联尚未形成可展示的事实。'));
    appendSectionHeading(section, 'Inferences', inferences.length + ' 项 · 推断，非事实');
    inferences.forEach(function (item) { renderCorrelationStatement(section, item, 'inference'); });
    if (!inferences.length) section.appendChild(el('p', 'diagnosis-agent-empty', '没有可展示的推断。'));
    appendSectionHeading(section, 'Unresolved items', unresolved.length + ' 项');
    unresolved.forEach(function (item) {
      var unresolvedItem = el('article', 'diagnosis-agent-correlation-unresolved');
      unresolvedItem.appendChild(el('p', '', unresolvedSummary(item)));
      renderCorrelationEvidenceRefs(unresolvedItem, item && item.evidence_ids);
      section.appendChild(unresolvedItem);
    });
    if (!unresolved.length) section.appendChild(el('p', 'diagnosis-agent-empty', '没有未解决的 Evidence 关联项。'));
    var hypotheses = el('div', 'diagnosis-agent-correlation-hypotheses');
    hypotheses.appendChild(el('span', '', '支持的假设：' + (Array.isArray(correlation.supported_hypotheses) && correlation.supported_hypotheses.length ? correlation.supported_hypotheses.join('、') : '无')));
    hypotheses.appendChild(el('span', '', '反证的假设：' + (Array.isArray(correlation.contradicted_hypotheses) && correlation.contradicted_hypotheses.length ? correlation.contradicted_hypotheses.join('、') : '无')));
    section.appendChild(hypotheses);
    container.appendChild(section);
  }

  function renderEvidence(container) {
    var inspector = el('section', 'diagnosis-agent-evidence-inspector');
    var active = activeEvidence();
    appendSectionHeading(inspector, active ? active.evidence_id + ' · ' + cpuEvidenceLabel(active) : '诊断证据', '来自实际运行，不是 AI 推测');
    if (active) {
      inspector.appendChild(el('p', 'diagnosis-agent-evidence-summary', active.summary || active.content || '无摘要'));
      var meta = el('div', 'diagnosis-agent-evidence-meta');
      [
        ['采集状态', evidenceStatusLabel(active)],
        ['来源运行', active.run_id || '外部来源'],
        ['计划步骤', active.plan_step_id || '前置检查'],
        ['目标对象', evidenceTarget(active)],
        ['采集来源', [active.source, active.source_ref].filter(Boolean).join(' / ')],
        ['时间范围', evidenceTime(active)],
        ['产物', active.artifact_id || active.external_ref || active.source_ref || '无独立产物'],
        ['完整性锚点', active.provenance_hash || '由服务端校验']
      ].forEach(function (row) {
        var item = el('div', '');
        item.appendChild(el('span', '', row[0]));
        item.appendChild(el('strong', '', row[1] || '未提供'));
        meta.appendChild(item);
      });
      inspector.appendChild(meta);
      var facts = el('details', 'diagnosis-agent-raw-facts');
      facts.appendChild(el('summary', '', '查看结构化事实'));
      facts.appendChild(el('pre', '', JSON.stringify(active.attributes || {}, null, 2)));
      inspector.appendChild(facts);
      renderRunInspector(inspector, active);
    } else {
      inspector.appendChild(el('p', 'diagnosis-agent-empty', '执行计划后，Task Center 运行、指标快照、日志、Arthas 输出和产物会归一为 Evidence。'));
    }
    container.appendChild(inspector);

    renderCorrelation(container);

    var list = el('div', 'diagnosis-agent-evidence-list');
    state.evidenceItems.forEach(function (item) {
      var card = button('', function () { selectEvidence(item.evidence_id); }, 'diagnosis-agent-evidence-card' + (item.evidence_id === state.activeEvidenceId ? ' is-active' : ''));
      card.removeAttribute('aria-label');
      var head = el('div', 'diagnosis-agent-evidence-card-head');
      head.appendChild(el('strong', '', item.evidence_id + ' · ' + cpuEvidenceLabel(item)));
      head.appendChild(el('span', '', evidenceStatusLabel(item)));
      card.appendChild(head);
      card.appendChild(el('p', '', item.summary || item.content || '无摘要'));
      card.appendChild(el('small', '', '运行 ' + (item.run_id || '外部来源') + ' · 步骤 ' + (item.plan_step_id || '前置检查') + ' · 时间 ' + evidenceTime(item) + ' · 产物 ' + (item.artifact_id || item.external_ref || '无')));
      card.setAttribute('aria-label', '查看证据 ' + item.evidence_id);
      card.setAttribute('aria-pressed', String(item.evidence_id === state.activeEvidenceId));
      card.setAttribute('aria-current', item.evidence_id === state.activeEvidenceId ? 'true' : 'false');
      list.appendChild(card);
    });
    if (!state.evidenceItems.length) list.appendChild(el('p', 'diagnosis-agent-empty', '当前计划尚未生成正式 Evidence。模型分析只能作为 inference，不能替代运行事实。'));
    container.appendChild(list);
  }

  function renderOverview(container) {
    var overview = el('section', 'diagnosis-agent-overview');
    var metrics = el('div', 'diagnosis-agent-metric-grid');
    [
      ['诊断步骤', planSteps().length],
      ['正式 Evidence', state.evidenceItems.length],
      ['报告版本', state.reports.length],
      ['知识候选', state.knowledge.length]
    ].forEach(function (item) {
      var card = el('div', 'diagnosis-agent-metric');
      card.appendChild(el('span', '', item[0]));
      card.appendChild(el('strong', '', item[1]));
      metrics.appendChild(card);
    });
    overview.appendChild(metrics);
    var matchedKnowledge = state.plan && state.plan.metadata && state.plan.metadata.matched_knowledge;
    if (matchedKnowledge && (matchedKnowledge.has_playbooks || matchedKnowledge.episodic_case_count)) {
      appendSectionHeading(overview, '历史知识匹配', '命中历史同类故障模式');
      if (matchedKnowledge.has_playbooks && matchedKnowledge.playbook_preview) {
        overview.appendChild(el('p', 'diagnosis-agent-overview-hypothesis', 'Playbook: ' + matchedKnowledge.playbook_preview));
      }
      if (Array.isArray(matchedKnowledge.top_case_titles) && matchedKnowledge.top_case_titles.length) {
        overview.appendChild(el('p', 'diagnosis-agent-overview-hypothesis', '相似案例: ' + matchedKnowledge.top_case_titles.join('；')));
      }
    }
    var hypotheses = state.plan && state.plan.hypotheses || state.analysis && state.analysis.hypotheses || [];
    appendSectionHeading(overview, '当前诊断假设', hypotheses.length ? hypotheses.length + ' 项' : '等待分析');
    hypotheses.forEach(function (item) {
      overview.appendChild(el('p', 'diagnosis-agent-overview-hypothesis', (item.title || item.summary || safeText(item)) + (item.confidence !== undefined ? ' · 置信度 ' + item.confidence : '')));
    });
    if (!hypotheses.length) overview.appendChild(el('p', 'diagnosis-agent-empty', '开始诊断后显示问题理解和专家假设。'));
    container.appendChild(overview);
  }

  async function promoteMemoryCandidate(item, targetDoc) {
    var candidateId = item && (item.candidate_id || (Array.isArray(item.candidate_ids) && item.candidate_ids[0]));
    if (!candidateId) return;
    try {
      await request('/api/knowledge/memory-candidates/' + encodeURIComponent(candidateId) + '/promote', {
        method: 'POST',
        body: { target_doc: targetDoc || 'MEMORY.md' }
      });
      item.status = 'promoted';
      item.path = targetDoc || 'MEMORY.md';
      notify();
    } catch (reason) {
      state.error = reason.message;
      notify();
    }
  }

  function renderKnowledge(container) {
    var section = el('section', 'diagnosis-agent-knowledge');
    appendSectionHeading(section, '知识候选', '必须人工审核后进入服务记忆');
    state.knowledge.forEach(function (item) {
      var card = el('article', 'diagnosis-agent-knowledge-card');
      card.appendChild(el('strong', '', item.candidate_id || item.id || item.candidate_ids && item.candidate_ids.join(',') || '候选知识'));
      card.appendChild(el('p', '', item.summary || item.content || '等待审核'));
      card.appendChild(el('small', '', '状态 ' + safeText(item.status || 'pending_review') + ' · run ' + knowledgeRunIds(item).join(',') + ' · ' + safeText(item.path || 'CANDIDATES.md')));
      var cid = item.candidate_id || (Array.isArray(item.candidate_ids) && item.candidate_ids[0]);
      if (cid && item.status !== 'promoted') {
        var actions = el('div', 'diagnosis-agent-knowledge-actions');
        actions.appendChild(button('晋升至 MEMORY.md', function () { promoteMemoryCandidate(item, 'MEMORY.md'); }, 'diagnosis-agent-button'));
        actions.appendChild(button('晋升至 PLAYBOOKS.md', function () { promoteMemoryCandidate(item, 'PLAYBOOKS.md'); }, 'diagnosis-agent-button'));
        card.appendChild(actions);
      }
      section.appendChild(card);
    });
    if (!state.knowledge.length) section.appendChild(el('p', 'diagnosis-agent-empty', '报告生成后可创建案例或追加到 CANDIDATES.md，不会自动写入 MEMORY.md。'));
    container.appendChild(section);
  }

  function renderResultSummary(container) {
    var summary = resultSummary();
    var section = el('section', 'diagnosis-agent-result-summary is-' + summary.tone);
    var copy = el('div', 'diagnosis-agent-result-summary-copy');
    copy.appendChild(el('span', 'diagnosis-agent-result-summary-kicker', '当前状态'));
    copy.appendChild(el('strong', '', summary.label));
    copy.appendChild(el('p', '', summary.evidenceCount
      ? '当前结论仅基于已采集的正式 Evidence；模型假设仍作为推断展示。'
      : '尚无正式 Evidence，当前仅展示问题、计划和执行状态。'));
    section.appendChild(copy);
    var counts = el('div', 'diagnosis-agent-result-summary-counts');
    [
      ['Plan', summary.planCount],
      ['Evidence', summary.evidenceCount],
      ['Report', summary.reportCount]
    ].forEach(function (item) {
      var count = el('span', 'diagnosis-agent-result-summary-count');
      count.appendChild(el('strong', '', item[1]));
      count.appendChild(el('span', '', item[0]));
      counts.appendChild(count);
    });
    section.appendChild(counts);
    container.appendChild(section);
  }

  function activateResultTab(name) {
    state.activeTab = name;
    state.mobileStage = 'results';
    notify();
  }

  function handleResultTabKeydown(event, name, names) {
    var index = names.indexOf(name);
    var nextIndex = -1;
    if (event.key === 'ArrowRight' || event.key === 'ArrowDown') nextIndex = (index + 1) % names.length;
    if (event.key === 'ArrowLeft' || event.key === 'ArrowUp') nextIndex = (index - 1 + names.length) % names.length;
    if (event.key === 'Home') nextIndex = 0;
    if (event.key === 'End') nextIndex = names.length - 1;
    if (nextIndex < 0) return;
    event.preventDefault();
    event.currentTarget.setAttribute('data-agent-focus', 'result-tab-' + names[nextIndex]);
    activateResultTab(names[nextIndex]);
  }

  function renderResultPanelContent(body, name) {
    if (name === 'plan') {
      renderOverview(body);
    } else if (name === 'evidence') {
      renderEvidence(body);
    } else if (name === 'knowledge') {
      renderKnowledge(body);
    } else if (typeof window.renderAgentReport === 'function') {
      window.renderAgentReport(body, state.activeReport || { status: state.reportStatus, error: state.error }, state.reports, {
        gapGuide: gapGuide,
        onGenerate: function () { generate(false); },
        onRegenerate: function () { generate(true); },
        onSelect: selectReport,
        onEvidenceSelect: selectEvidence,
        onPromoteCase: function () { knowledge('/promote-case', 'promoting'); },
        onMemoryCandidate: function () { knowledge('/memory-candidates', 'creatingMemory'); },
        scope: state.scope,
        promoting: state.promoting,
        creatingMemory: state.creatingMemory,
        loadingVersion: state.loadingVersion,
        canGenerate: state.evidenceItems.length > 0
      });
    } else {
      body.appendChild(el('p', 'diagnosis-agent-empty', '报告组件尚未加载。'));
    }
  }

  function renderResults(container) {
    var aside = el('aside', 'diagnosis-agent-results');
    aside.setAttribute('data-mobile-panel', 'results');
    var summary = resultSummary();
    var header = el('div', 'diagnosis-agent-results-head');
    header.appendChild(el('h3', '', '诊断结果'));
    header.appendChild(el('span', 'diagnosis-agent-status-pill diagnosis-agent-result-status is-' + summary.tone, summary.label));
    aside.appendChild(header);
    renderResultSummary(aside);
    renderDecision(aside);
    var tabs = el('div', 'diagnosis-agent-tabs');
    tabs.setAttribute('role', 'tablist');
    tabs.setAttribute('aria-label', '诊断结果内容');
    var tabNames = ['plan', 'evidence', 'report', 'knowledge'];
    tabNames.forEach(function (name) {
      var labels = { plan: '总览', evidence: '证据', report: '报告', knowledge: '知识' };
      var counts = { plan: planSteps().length, evidence: state.evidenceItems.length, report: state.reports.length, knowledge: state.knowledge.length };
      var tab = button(labels[name] + ' ' + counts[name], function () { activateResultTab(name); }, 'diagnosis-agent-tab');
      tab.id = 'diagnosis-agent-tab-' + name;
      tab.setAttribute('role', 'tab');
      tab.setAttribute('aria-selected', String(state.activeTab === name));
      tab.setAttribute('aria-controls', 'diagnosis-agent-panel-' + name);
      tab.setAttribute('tabindex', state.activeTab === name ? '0' : '-1');
      tab.setAttribute('data-agent-focus', 'result-tab-' + name);
      tab.addEventListener('keydown', function (event) { handleResultTabKeydown(event, name, tabNames); });
      tabs.appendChild(tab);
    });
    aside.appendChild(tabs);
    var panels = el('div', 'diagnosis-agent-results-panels');
    tabNames.forEach(function (name) {
      var body = el('div', 'diagnosis-agent-results-body');
      var active = state.activeTab === name;
      body.id = 'diagnosis-agent-panel-' + name;
      body.setAttribute('role', 'tabpanel');
      body.setAttribute('aria-labelledby', 'diagnosis-agent-tab-' + name);
      body.hidden = !active;
      if (!active) body.setAttribute('hidden', '');
      renderResultPanelContent(body, name);
      panels.appendChild(body);
    });
    aside.appendChild(panels);
    container.appendChild(aside);
  }

  function renderAgent(container) {
    container.replaceChildren();
    var app = el('section', 'diagnosis-agent-workbench has-sidebar');
    app.setAttribute('aria-label', '智能诊断工作台');
    app.setAttribute('data-mobile-stage', state.mobileStage);
    var shell = el('div', 'diagnosis-agent-shell' + (state.sessionsCollapsed ? ' is-collapsed' : ''));
    renderSessions(shell);
    var body = el('div', 'diagnosis-agent-body');
    var reveal = button('⟩', function () {
      state.sessionsCollapsed = false;
      notify();
    }, 'diagnosis-agent-reveal');
    reveal.title = '展开会话栏';
    reveal.setAttribute('aria-label', '展开会话栏');
    reveal.setAttribute('aria-controls', 'diagnosis-agent-sessions-list');
    reveal.setAttribute('aria-expanded', String(!state.sessionsCollapsed));
    body.appendChild(reveal);
    var header = el('header', 'diagnosis-agent-workbench-header');
    var title = el('div', 'diagnosis-agent-title-group');
    var heading = el('h2', 'diagnosis-agent-title', '智能诊断工作台');
    heading.title = '从问题描述到受控执行、诊断证据和版本化报告的统一闭环';
    title.appendChild(heading);
    title.appendChild(el('span', 'diagnosis-agent-status-pill ' + (state.loading ? 'diagnosis-agent-status-ai' : 'diagnosis-agent-status-good'), state.loading ? 'Agent 工作中' : 'Agent 就绪'));
    header.appendChild(title);
    var headerActions = el('div', 'diagnosis-agent-header-actions');
    var historyBtn = button(state.sessionsCollapsed ? '展开会话栏' : '收起会话栏', function () {
      state.sessionsCollapsed = !state.sessionsCollapsed;
      notify();
    }, 'diagnosis-agent-button diagnosis-agent-history-toggle');
    historyBtn.setAttribute('aria-expanded', String(!state.sessionsCollapsed));
    historyBtn.setAttribute('aria-controls', 'diagnosis-agent-sessions-list');
    historyBtn.title = state.sessionsCollapsed ? '展开历史诊断会话栏' : '收起历史诊断会话栏';
    headerActions.appendChild(historyBtn);
    var newBtn = button('新建诊断', function () { newDiagnosis(state.scope); }, 'diagnosis-agent-button diagnosis-agent-new-diagnosis');
    newBtn.disabled = Boolean(state.loading);
    newBtn.title = state.loading ? 'Agent 正在处理，请稍后再新建诊断' : '新建一个诊断会话，沿用当前诊断范围';
    newBtn.setAttribute('data-agent-focus', 'new-diagnosis');
    headerActions.appendChild(newBtn);
    header.appendChild(headerActions);
    body.appendChild(header);
    renderMobileNavigation(body);
    renderContextBanner(body);
    renderScope(body);
    renderTaskProgress(body);
    if (state.error) {
      var errorMessage = el('p', 'diagnosis-agent-error', state.error);
      errorMessage.setAttribute('role', 'alert');
      body.appendChild(errorMessage);
    }
    renderComposer(body);
    var layout = el('div', 'diagnosis-agent-layout');
    var main = el('div', 'diagnosis-agent-main');
    renderTimeline(main);
    renderPlan(main);
    renderFollowup(main);
    layout.appendChild(main);
    renderResults(layout);
    body.appendChild(layout);
    shell.appendChild(body);
    app.appendChild(shell);
    container.appendChild(app);
  }

  function renderMount(mount) {
    var active = document.activeElement;
    var focusKey = active && mount.contains(active) ? active.getAttribute('data-agent-focus') : '';
    var selectionStart = active && typeof active.selectionStart === 'number' ? active.selectionStart : null;
    var selectionEnd = active && typeof active.selectionEnd === 'number' ? active.selectionEnd : null;
    renderAgent(mount);
    if (focusKey) {
      var replacement = mount.querySelector('[data-agent-focus="' + focusKey + '"]');
      if (replacement && !replacement.disabled) {
        replacement.focus();
        if (selectionStart !== null && typeof replacement.setSelectionRange === 'function') {
          replacement.setSelectionRange(selectionStart, selectionEnd);
        }
      }
    }
  }

  function mount(container, context) {
    if (!container) return null;
    setContext(context);
    if (state.mounts.indexOf(container) < 0) state.mounts.push(container);
    renderMount(container);
    return {
      destroy: function () {
        state.mounts = state.mounts.filter(function (item) { return item !== container; });
        stopPolling();
      }
    };
  }

  window.DiagnosisAgentWorkbench = {
    state: state,
    switchSession: openSessionReview,
    subscribe: function (listener) {
      state.subscribers.push(listener);
      return function () { state.subscribers = state.subscribers.filter(function (item) { return item !== listener; }); };
    },
    __test: {
      reset: reset,
      start: start,
      advanceRun: advanceRun,
      retryFailed: retryFailed,
      retryStep: retryStep,
      applyRunResponse: applyRunResponse,
      hasLiveDiagnosisWork: hasLiveDiagnosisWork,
      execute: execute,
      confirm: confirm,
      gapGuide: gapGuide,
      selectReport: selectReport,
      parseSse: parseSseFrames,
      addEvent: addEvent,
      applyPlanResponse: applyPlanResponse,
      actionStatus: actionStatus,
      pendingConfirmation: pendingConfirmation,
      applyReports: applyReports,
      applyEvidence: applyEvidence,
      correlate: correlate,
      applyCorrelation: applyCorrelation,
      applyResolvedScope: applyResolvedScope,
      selectEvidence: selectEvidence,
      activeEvidence: activeEvidence,
      loadEvidence: loadEvidence,
      streamEvents: streamEvents,
      pollEvents: pollEvents,
      loadRunInspector: loadRunInspector,
      renderRunInspector: renderRunInspector,
      renderPlan: renderPlan,
      renderTimeline: renderTimeline,
      timelineEntry: timelineEntry,
      renderEvidence: renderEvidence,
      renderCorrelation: renderCorrelation,
      renderComposer: renderComposer,
      renderTaskProgress: renderTaskProgress,
      renderMobileNavigation: renderMobileNavigation,
      renderResults: renderResults,
      renderAgent: renderAgent,
      taskStages: taskStages,
      resultSummary: resultSummary,
      artifactDownloadUrl: artifactDownloadUrl,
      stepTitle: stepTitle,
      stepRisk: stepRisk,
      profilerMetadata: profilerMetadata,
      cpuEvidenceLabel: cpuEvidenceLabel,
      generate: generate,
      restore: restore,
      loadSessions: loadSessions,
      switchSession: switchSession,
      requestDeleteSession: requestDeleteSession,
      deleteSession: deleteSession,
      newDiagnosis: newDiagnosis,
      diagnosisInProgress: diagnosisInProgress,
      renderSessions: renderSessions,
      renderContextBanner: renderContextBanner,
      renderScope: renderScope,
      applySession: applySession,
      sessionSelectable: sessionSelectable,
      memory: function () { return knowledge('/memory-candidates', 'creatingMemory'); },
      knowledgeRunIds: knowledgeRunIds
    },
    open: function (context) {
      if (!context || typeof context !== 'object' || !Object.keys(context).length) {
        reset({});
        return;
      }
      setContext(context);
      notify();
    }
  };

  window.renderDiagnosisAgentWorkbench = function (container, context) {
    return mount(typeof container === 'string' ? document.getElementById(container) : container, context);
  };

  function resolveDiagnosisAgentContext(context) {
    if (context && typeof context === 'object' && Object.keys(context).length) return context;
    if (window.ConnectionWorkspace && typeof ConnectionWorkspace.getDiagnosisContext === 'function') {
      return ConnectionWorkspace.getDiagnosisContext() || {};
    }
    return {};
  }

  window.openDiagnosisAgent = function (context) {
    var resolvedContext = resolveDiagnosisAgentContext(context);
    window.DiagnosisAgentWorkbench.open(resolvedContext);
    if (window.pageShell && typeof window.pageShell.openDiagnosisDrawer === 'function') window.pageShell.openDiagnosisDrawer(resolvedContext);
  };

  document.addEventListener('DOMContentLoaded', function () {
    var full = document.getElementById('dcAgentWorkbenchMount');
    if (full) mount(full, {});
    restore();
  });
})();
