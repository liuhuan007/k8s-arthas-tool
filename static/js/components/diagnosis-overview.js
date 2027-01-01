/**
 * Global diagnosis operations overview.
 *
 * Read-only: consumes the existing session, anomaly, diagnosis-history and
 * task-run APIs. Evidence, pending confirmations and reports are loaded only
 * for a selected session through its bundle and reports APIs. It deliberately
 * does not create a second execution engine or cross-session capability totals.
 *
 * Integration (after diagnosis.css, before the host calls it):
 *   <link rel="stylesheet" href="css/components/diagnosis-overview.css">
 *   <script src="js/components/diagnosis-overview.js"></script>
 *   window.renderDiagnosisOperationsOverview('diagnosisOverviewMount');
 *
 * Options: { refresh, apiGet, endpoints, onOpenSession }. Calling again for the
 * same mount reuses the instance; pass { refresh: true } to reload. The promise
 * resolves to { refresh, destroy }. No DOMContentLoaded auto-initialization.
 */
(function () {
  'use strict';

  var instances = new WeakMap();
  var runResponseObservers = new Set();
  var observedFetch = null;
  var ACTIVE_STATUSES = { pending: true, queued: true, running: true };
  var SUCCESS_STATUSES = { success: true, succeeded: true, completed: true };
  var FAILURE_STATUSES = { failed: true, cancelled: true, stopped: true, timeout: true, denied: true };
  var STATUS_TEXT = {
    pending: '等待中', queued: '排队中', running: '执行中',
    success: '成功', succeeded: '成功', completed: '成功', partial: '部分成功',
    failed: '失败', cancelled: '已取消', stopped: '已停止', timeout: '超时', denied: '已拒绝',
    planning: '规划中', executing: '执行中', waiting_run: '等待运行', reporting: '报告生成中',
    completed_with_gaps: '完成但有缺口', need_action: '需要处理', invalidated: '已失效',
    not_generated: '未生成', generating: '生成中', generated: '已生成', corrupt: '数据损坏',
    need_confirmation: '待人工确认', plan_required: '需要规划', not_executed: '未执行'
  };
  var SEVERITY_TEXT = {
    info: '提示', warning: '警告', critical: '严重', emergency: '紧急'
  };
  var REPORT_STATUS_TEXT = {
    generating: '生成中', generated: '已生成', failed: '失败', corrupt: '数据损坏', not_generated: '未生成'
  };
  var SOURCES = {
    sessions: {
      path: '/agent/sessions', params: { limit: 200 }, key: 'sessions', label: '诊断会话'
    },
    anomalies: {
      path: '/anomaly/events', params: { page: 1, page_size: 8 }, key: 'events', label: '异常事件'
    },
    history: {
      path: '/tasks/diagnosis/history', params: { limit: 12, offset: 0 }, key: 'history', label: '诊断历史'
    },
    runs: {
      path: '/tasks/runs', params: { limit: 12, offset: 0 }, key: 'runs', label: '任务运行'
    }
  };

  function text(value) {
    return value === null || value === undefined ? '' : String(value).trim();
  }

  function isObject(value) {
    return Boolean(value && typeof value === 'object' && !Array.isArray(value));
  }

  function normalizeRunResponse(sessionId, data) {
    if (!isObject(data) || data.success === false || !isObject(data.run)) return null;
    var run = data.run;
    if (text(run.session_id) !== sessionId) return null;
    var actionIds = {};
    var steps = isObject(data.plan) && Array.isArray(data.plan.steps) ? data.plan.steps : [];
    steps.forEach(function (step) {
      if (!isObject(step) || !isObject(step.display)) return;
      var intent = text(step.display.intent);
      if (intent === 'remediation' || intent === 'recovery_verification') {
        actionIds[intent] = text(step.action_id);
      }
    });
    return {
      sessionId: sessionId,
      state: text(run.state),
      planId: text(run.plan_id),
      sequence: number(run.last_sequence_no, 0),
      remediationRunId: text(run.remediation_run_id),
      verificationRunId: text(run.verification_run_id),
      remediationActionId: actionIds.remediation || '',
      verificationActionId: actionIds.recovery_verification || ''
    };
  }

  function restoreRecovery(detail) {
    var snapshot = detail.bundle.ok && detail.bundle.value.recovery;
    if (!isObject(snapshot)) return;
    var live = detail.run;
    var sequence = number(snapshot.sequence, 0);
    if (live && sequence && live.sequence > sequence) return;
    var repair = snapshot.remediation || {};
    var check = snapshot.verification || {};
    if (snapshot.state !== 'history' || !text(snapshot.plan_id) || !sequence) {
      detail.run = {state:'unavailable', sequence:sequence};
      return;
    }
    var same = live && live.planId === snapshot.plan_id &&
      live.remediationRunId === text(repair.run_id) && live.verificationRunId === text(check.run_id) &&
      live.sequence === sequence;
    detail.run = {
      sessionId: detail.id, planId: snapshot.plan_id, sequence: sequence,
      state: same ? live.state : 'history',
      remediationRunId: text(repair.run_id), remediationActionId: text(repair.action_id),
      remediationStepId: text(repair.plan_step_id),
      verificationRunId: text(check.run_id), verificationActionId: text(check.action_id),
      verificationStepId: text(check.plan_step_id)
    };
  }

  function mergeRunResponse(previous, next) {
    if (!previous || next.sequence > previous.sequence ||
        (next.sequence === previous.sequence && previous.planId !== next.planId)) return next;
    if (next.sequence < previous.sequence) return previous;
    return Object.assign({}, previous, next, {
      remediationRunId: next.remediationRunId || previous.remediationRunId,
      verificationRunId: next.verificationRunId || previous.verificationRunId,
      remediationActionId: next.remediationActionId || previous.remediationActionId,
      verificationActionId: next.verificationActionId || previous.verificationActionId
    });
  }

  function runResponseTarget(input, init) {
    var config = isObject(init) ? init : {};
    var method = text(config.method || (input && input.method) || 'GET').toUpperCase();
    var url = typeof input === 'string' ? input : text(input && input.url);
    var match = url.match(/\/api\/agent\/sessions\/([^/?#]+)\/run(?:[?#]|$)/);
    if (method !== 'POST' || !match) return null;
    try {
      return decodeURIComponent(match[1]);
    } catch (_) {
      return null;
    }
  }

  function observeRunResponses(callback) {
    runResponseObservers.add(callback);
    if (observedFetch || typeof window.fetch !== 'function') return;
    var nativeFetch = window.fetch;
    var observer = function (input, init) {
      var target = runResponseTarget(input, init);
      var result = Reflect.apply(nativeFetch, this, arguments);
      if (!target) return result;
      return Promise.resolve(result).then(async function (response) {
        if (response && typeof response.clone === 'function') {
          try {
            var data = await response.clone().json();
            var normalized = normalizeRunResponse(target, data);
            if (normalized) {
              runResponseObservers.forEach(function (notify) {
                try { notify(normalized); } catch (_) { /* Observation must never change the workbench response. */ }
              });
            }
          } catch (_) { /* Non-JSON responses carry no usable run contract. */ }
        }
        return response;
      });
    };
    try {
      window.fetch = observer;
      observedFetch = observer;
    } catch (_) {
      runResponseObservers.delete(callback);
    }
  }

  function resolveMount(mountIdOrElement) {
    if (mountIdOrElement && typeof mountIdOrElement === 'object' &&
        typeof mountIdOrElement.addEventListener === 'function') {
      return mountIdOrElement;
    }
    if (typeof mountIdOrElement !== 'string' || !mountIdOrElement.trim()) return null;
    return document.getElementById(mountIdOrElement);
  }

  function esc(value) {
    if (value === null || value === undefined) return '';
    return String(value).replace(/[&<>"']/g, function (char) {
      return { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[char];
    });
  }

  function number(value, fallback) {
    var parsed = Number(value);
    return Number.isFinite(parsed) && parsed >= 0 ? parsed : fallback;
  }

  function timeText(value) {
    if (!value) return '时间未知';
    var text = String(value).replace('T', ' ');
    return text.length > 19 ? text.slice(0, 19) : text;
  }

  function sortRecent(rows) {
    return rows.slice().sort(function (a, b) {
      return String(b.updated_at || b.started_at || b.created_at || '').localeCompare(
        String(a.updated_at || a.started_at || a.created_at || ''));
    });
  }

  function scopeText(scope) {
    if (!scope || typeof scope !== 'object') return '未提供 Scope';
    if (scope.scope_key) return String(scope.scope_key);
    var target = scope.pod_name || scope.service_name || scope.deployment_name || scope.node_name || '';
    return [scope.cluster_name, scope.namespace, target].filter(Boolean).join(' / ') || '未提供 Scope';
  }

  function validateSessionDetail(name, data, sessionId) {
    if (!data || typeof data !== 'object' || Array.isArray(data) || data.success === false) {
      throw new Error(data && (data.error || data.message) || '会话详情响应格式无效');
    }
    if (name === 'bundle') {
      if (!data.bundle || typeof data.bundle !== 'object' || Array.isArray(data.bundle)) {
        throw new Error('EvidenceBundle 缺少有效对象');
      }
      data = data.bundle;
    }
    if (data.session_id && String(data.session_id) !== sessionId) throw new Error('会话详情标识不匹配');
    if (name === 'bundle') {
      if (!Array.isArray(data.evidence_items) || !Array.isArray(data.pending_confirmations)) {
        throw new Error('EvidenceBundle 缺少有效列表');
      }
      if (!Number.isFinite(Number(data.evidence_count))) throw new Error('EvidenceBundle 缺少证据计数');
    } else if (!Array.isArray(data.reports)) {
      throw new Error('诊断报告缺少有效列表');
    }
    return data;
  }

  function defaultGet(path, params) {
    if (typeof window.safeGet === 'function') return window.safeGet(path, params || {});
    var query = new URLSearchParams(params || {}).toString();
    return fetch('/api' + path + (query ? '?' + query : ''), {
      credentials: 'include',
      headers: { Accept: 'application/json' }
    }).then(function (response) {
      if (!response.ok) throw new Error('请求失败 (HTTP ' + response.status + ')');
      return response.json();
    });
  }

  function validateSource(name, data) {
    var source = SOURCES[name];
    if (!data || typeof data !== 'object' || Array.isArray(data)) {
      throw new Error(source.label + '接口响应格式无效');
    }
    if (data.success === false || data.ok === false) {
      throw new Error(data.error || data.message || source.label + '接口返回失败');
    }
    if (!Array.isArray(data[source.key])) {
      throw new Error(source.label + '接口缺少有效列表');
    }
    return {
      rows: data[source.key],
      total: number(data.total, data[source.key].length)
    };
  }

  function action(actionName, label, extra, primary) {
    return '<button type="button" class="dio-action' + (primary ? ' dio-action-primary' : '') + '"' +
      ' data-action="' + esc(actionName) + '"' + (extra || '') + '>' + esc(label) + '</button>';
  }

  function unavailable(label, source) {
    return '<div class="dio-unavailable" role="status">' +
      '<strong>' + esc(label) + '暂不可用</strong>' +
      '<span>本次未获取到可信数据，请勿视为 0。</span>' +
      action('retry', '重试', ' data-source="' + esc(source) + '"') +
      '</div>';
  }

  function empty(text) {
    return '<div class="dio-empty">' + esc(text) + '</div>';
  }

  function statusBadge(status) {
    var known = Object.prototype.hasOwnProperty.call(STATUS_TEXT, status);
    var tone = ACTIVE_STATUSES[status] ? 'active' :
      (FAILURE_STATUSES[status] ? 'danger' :
      (status === 'completed' || status === 'success' || status === 'succeeded' ? 'success' :
      (status === 'partial' || status === 'completed_with_gaps' || status === 'need_action' ? 'warning' : 'neutral')));
    return '<span class="dio-status dio-status-' + tone + '">' +
      esc(known ? STATUS_TEXT[status] : (status || '未知')) + '</span>';
  }

  function renderLifecycle() {
    var stages = [
      ['01', '异常发现', '汇总真实异常事件'],
      ['02', 'Scope / 证据采集', '在诊断工作台执行'],
      ['03', '自动规划 / 分析', '复用现有诊断与 AI 能力'],
      ['04', 'HITL', '等待人工确认'],
      ['05', '报告', '查看诊断结论'],
      ['06', '修复 / 验证', '仅依据真实 run 与正式证据判定']
    ];
    return '<section class="dio-card dio-lifecycle" aria-labelledby="dio-lifecycle-title">' +
      '<div class="dio-card-head"><div><p class="dio-kicker">OPERATIONS LOOP</p>' +
      '<h3 id="dio-lifecycle-title">诊断闭环</h3></div>' +
      '<span class="dio-muted">路径总览，不代表每个会话均已到达该阶段</span></div>' +
      '<ol class="dio-stages">' + stages.map(function (stage) {
        return '<li><span class="dio-stage-number" aria-hidden="true">' + stage[0] + '</span>' +
          '<strong>' + esc(stage[1]) + '</strong><span>' + esc(stage[2]) + '</span></li>';
      }).join('') + '</ol></section>';
  }

  function renderCapabilities() {
    return '<section class="dio-card dio-capabilities" aria-labelledby="dio-capabilities-title">' +
      '<div class="dio-card-head"><div><p class="dio-kicker">CAPABILITY STATUS</p>' +
      '<h3 id="dio-capabilities-title">会话级能力边界</h3></div></div>' +
      '<div class="dio-capability-grid">' +
      '<div><strong>会话级证据</strong><span>EvidenceBundle</span><small>查看所选会话的证据条目、Scope 与关联关系，不聚合为跨会话统计。</small></div>' +
      '<div><strong>会话内确认</strong><span>HITL</span><small>展示已持久化的待确认动作；确认操作仍回到 AI 诊断工作台。</small></div>' +
      '<div><strong>版本化报告 / 修复验证</strong><span>会话级读取</span><small>展示报告未决项与验证状态，报告未决项不作自动判定；消费诊断 /run 响应展示真实修复/验证 run、Task Center 状态和正式 Evidence，未执行或证据不足显示 need_action。</small></div>' +
      '</div></section>';
  }

  function renderStats(state) {
    var available = state.sources.sessions.ok && state.sources.anomalies.ok &&
      state.sources.history.ok && state.sources.runs.ok;
    if (!available) return '';
    var active = state.activeHistory.concat(state.activeRuns).length;
    var stats = [
      ['anomalies', '异常事件', state.sources.anomalies.value.total, '全量异常事件'],
      ['active', '活跃任务', active, '已加载记录中的活跃任务'],
      ['sessions', '诊断会话', state.sources.sessions.value.rows.length, '已加载会话（最多 200 条）'],
      ['history', '诊断历史', state.sources.history.value.total, '全量诊断执行记录']
    ];
    return '<section class="dio-stats" aria-label="运营统计">' + stats.map(function (stat) {
      return '<article class="dio-stat"><span>' + esc(stat[1]) + '</span>' +
        '<strong data-stat="' + stat[0] + '">' + esc(stat[2]) + '</strong>' +
        '<small>' + esc(stat[3]) + '</small></article>';
    }).join('') + '</section>';
  }

  function renderAnomalies(state) {
    var source = state.sources.anomalies;
    var body;
    if (!source.ok) body = unavailable('异常事件', 'anomalies');
    else if (!source.value.rows.length) body = empty('暂无异常事件');
    else body = '<ul class="dio-event-list">' + sortRecent(source.value.rows).slice(0, 5).map(function (event) {
      var severity = String(event.severity || 'info').toLowerCase();
      return '<li><span class="dio-severity dio-severity-' + esc(severity) + '">' +
        esc(SEVERITY_TEXT[severity] || severity) + '</span><div><strong>' +
        esc(event.rule_name || event.message || '异常事件') + '</strong>' +
        '<span>' + esc([event.cluster, event.namespace, event.pod].filter(Boolean).join(' / ') || '未提供目标') +
        ' · ' + esc(timeText(event.created_at)) + '</span></div></li>';
    }).join('') + '</ul>';
    return '<section class="dio-card" aria-labelledby="dio-anomalies-title">' +
      '<div class="dio-card-head"><div><p class="dio-kicker">DISCOVERY</p>' +
      '<h3 id="dio-anomalies-title">最近异常事件</h3></div></div>' + body + '</section>';
  }

  function renderSessions(state, options) {
    var source = state.sources.sessions;
    var body;
    if (!source.ok) body = unavailable('诊断会话', 'sessions');
    else if (!source.value.rows.length) body = empty('暂无诊断会话');
    else body = '<ul class="dio-session-list">' + sortRecent(source.value.rows).slice(0, 5).map(function (session) {
      var id = String(session.session_id || '');
      return '<li><div><strong>' + esc(session.problem || id || '未命名会话') + '</strong>' +
        '<span class="dio-session-meta">' + statusBadge(session.status) + ' ' +
        esc(session.current_stage || '阶段未知') + ' · ' + esc(timeText(session.updated_at || session.created_at)) + '</span>' +
        '<small>' + esc(id || '缺少会话 ID') + ' · ' + esc(scopeText(session.scope)) + '</small></div>' +
        '<div class="dio-session-actions">' + action('session', '进入 AI 诊断', ' data-session-id="' + esc(id) + '"') +
        action('session-detail', '查看会话状态', ' data-session-id="' + esc(id) + '"' +
          (state.detail && state.detail.id === id ? ' aria-expanded="true"' : '')) + '</div></li>';
    }).join('') + '</ul>';
    return '<section class="dio-card" aria-labelledby="dio-sessions-title">' +
      '<div class="dio-card-head"><div><p class="dio-kicker">AI SESSIONS</p>' +
      '<h3 id="dio-sessions-title">最近诊断会话</h3></div>' +
      action('ai', '进入 AI 诊断', '', true) + '</div>' + body + renderSessionDetail(state) +
      (typeof options.onOpenSession === 'function' ? '' :
        '<p class="dio-footnote">会话入口打开 AI 诊断；恢复指定会话由主应用接线。</p>') + '</section>';
  }

  function reportStatusText(value) {
    return Object.prototype.hasOwnProperty.call(REPORT_STATUS_TEXT, value) ? REPORT_STATUS_TEXT[value] : (value || '未知');
  }

  function reportJson(report) {
    var value = report && report.report_json;
    if (typeof value === 'string') {
      try { value = JSON.parse(value); } catch (error) { return null; }
    }
    return value && typeof value === 'object' && !Array.isArray(value) ? value : null;
  }

  function reportMatchesPlan(detail, latest, report) {
    var snapshot = detail.bundle.ok && detail.bundle.value.recovery;
    return latest.session_id === detail.id && report.session_id === detail.id &&
      report.report_id === latest.report_id && report.plan_id && snapshot &&
      snapshot.plan_id === report.plan_id && (!detail.run || detail.run.planId === report.plan_id);
  }

  function reportVerification(value, detail) {
    var statusValue = value.status && typeof value.status === 'object' ? value.status.status : value.status;
    var generated = latestReport(value);
    if (generated && generated.status !== 'generated') statusValue = generated.status;
    if (statusValue === 'generating') return ['报告生成中', '尚无验证结论'];
    if (statusValue === 'corrupt' || statusValue === 'failed') return ['报告状态异常', '未获取验证状态'];
    if (!generated) return ['报告未列出未决项', '尚无验证结论'];
    var parsed = reportJson(generated);
    if (!parsed) return ['报告内容不可解析', '验证状态：未获取'];
    if (parsed.plan_id && !reportMatchesPlan(detail, generated, parsed)) return ['报告关联待核实', '不作自动判定'];
    if (!Array.isArray(parsed.unresolved_items) || !Array.isArray(parsed.missing_evidence)) {
      return ['报告未提供未决项清单', '验证状态：未获取'];
    }
    var unresolved = parsed.unresolved_items;
    var missing = parsed.missing_evidence;
    if (unresolved.length || missing.length) return ['存在报告未决项', '不作自动判定'];
    return ['报告未列出未决项', '不作自动判定'];
  }

  function unresolvedCpuFrame(item) {
    if (!item || !['cpu_profile', 'cpu_profile_facts'].includes(item.evidence_type)) return false;
    var method = item.attributes && item.attributes.headline_top_self_method;
    return typeof method === 'string' && (!method.trim() || method.trim().startsWith('[unknown'));
  }

  function performanceFacts(item) {
    if (!['success', 'observed'].includes(item.status) || !isObject(item.attributes)) return '';
    var a = item.attributes;
    var result = [];
    function measure(key, label, unit) {
      var value = a['headline_' + key];
      if (Number.isFinite(value) && value >= 0) result.push(label + ' ' + value + (unit || ''));
    }
    function name(key, label) {
      var value = a['headline_' + key];
      if (typeof value === 'string' && value.trim()) result.push(label + ' ' + value);
    }
    switch (item.evidence_type) {
      case 'cpu_profile':
      case 'cpu_profile_facts':
        name('top_self_method', '栈顶帧');
        if (unresolvedCpuFrame(item)) result.push('栈顶帧未解析，不能确认或排除热点');
        measure('top_self_percent', '自身样本占比', '%');
        measure('top_self_samples', '自身样本');
        measure('total_samples', '总样本');
        measure('unresolved_percent', '未解析', '%');
        break;
      case 'thread_stacks':
      case 'top_cpu_threads':
        name('top_thread_name', '热点线程');
        measure('top_thread_cpu_percent', '线程 CPU', '%');
        name('top_frame', '栈顶');
        break;
      case 'gc_summary':
      case 'jvm_overview':
        name('gc_collector', '收集器');
        measure('gc_count', '累计 GC', ' 次');
        measure('gc_total_ms', '累计收集耗时', ' ms');
        measure('thread_count', '线程数');
        measure('deadlock_count', '死锁');
        break;
      case 'gc_log_facts':
        measure('pause_count', '暂停次数');
        measure('pause_ms_p95', '暂停 P95', ' ms');
        measure('full_gc_count', 'Full GC 次数');
        break;
      case 'thread_dump_facts':
        measure('blocked_count', '阻塞线程');
        measure('deadlock_count', '死锁');
        name('top_blocked_lock', '主要阻塞锁');
        break;
    }
    return result.length ? '<p class="dio-facts">' + esc(result.join(' · ')) + '</p>' : '';
  }

  function renderBundleDetail(detail, sessionId) {
    if (!detail.ok) return '<div class="dio-detail-error" role="status"><strong>会话证据与 HITL 状态暂不可用</strong>' +
      '<span>未获取到可信 EvidenceBundle，不视为 0 条证据。</span>' +
      action('session-detail', '重试会话详情', ' data-session-id="' + esc(sessionId) + '"') + '</div>';
    var bundle = detail.value;
    var items = bundle.evidence_items;
    var pending = bundle.pending_confirmations;
    return '<div class="dio-detail-columns"><section aria-labelledby="dio-evidence-title">' +
      '<h4 id="dio-evidence-title">证据 · ' + esc(number(bundle.evidence_count, items.length)) + ' 条证据</h4>' +
      '<p class="dio-footnote">Scope：' + esc(scopeText(bundle.scope || bundle.scope_key)) + '</p>' +
      (items.length ? '<ul class="dio-evidence-list">' + items.map(function (item) {
        var range = item.time_range || {};
        return '<li><strong>' + esc(item.evidence_type || '未分类证据') + '</strong>' +
          '<span>' + esc(item.evidence_id || '缺少证据 ID') + ' · ' + esc(item.run_id || '未关联运行') +
          ' · ' + esc(item.status || '状态未知') + '</span>' +
          performanceFacts(item) + '<small>' + esc([range.start, range.end].filter(Boolean).join(' → ') || '未提供时间范围') + '</small></li>';
      }).join('') + '</ul>' : empty('该会话尚无已采集证据')) + '</section>' +
      '<section aria-labelledby="dio-hitl-title"><h4 id="dio-hitl-title">HITL · ' +
      esc(pending.length) + ' 个动作待确认</h4>' +
      (pending.length ? '<ul class="dio-evidence-list">' + pending.map(function (confirmation) {
        var payload = confirmation.payload && typeof confirmation.payload === 'object' ? confirmation.payload : {};
        return '<li><strong>' + esc(payload.tool_name || payload.action_name || '待确认动作') + '</strong>' +
          '<span>' + esc(confirmation.action_id || '缺少动作 ID') + ' · ' + esc(payload.risk_level || '风险未知') + '</span>' +
          '<small>' + esc(payload.reason || payload.description || '请回到 AI 诊断工作台确认动作参数。') + '</small></li>';
      }).join('') + '</ul>' : empty('该会话无待确认动作')) +
      '<p class="dio-footnote">总览只展示持久化动作，不替代工作台中的确认操作。</p></section></div>';
  }

  function validateLinkedRun(name, data, runId) {
    if (!isObject(data) || data.success === false || data.ok === false) {
      throw new Error((data && (data.error || data.message)) || '关联运行响应格式无效');
    }
    if (name === 'logs') {
      if (!isObject(data.run)) throw new Error('关联运行缺少有效记录');
      var actualId = text(data.run.run_id || data.run.id);
      if (actualId !== runId) throw new Error('关联运行标识不匹配');
      return data.run;
    }
    if (data.run_id && text(data.run_id) !== runId) throw new Error('运行产物关联标识不匹配');
    if (!Array.isArray(data.artifacts)) throw new Error('运行产物缺少有效列表');
    return data.artifacts;
  }

  function recoveryConfig(role) {
    return role === 'remediation' ? {
      label: '修复执行', idKey: 'remediationRunId', actionKey: 'remediationActionId'
    } : {
      label: '验证执行', idKey: 'verificationRunId', actionKey: 'verificationActionId'
    };
  }

  function recoveryEntry(detail, role) {
    return detail && detail.recovery ? detail.recovery[role] : null;
  }

  function recoveryBindingError(detail, role, entry) {
    if (!entry || !entry.logs.ok) return '';
    var run = entry.logs.value;
    if (text(run.session_id) !== detail.id) return '关联会话不匹配';
    var config = recoveryConfig(role);
    var expectedAction = detail.run ? detail.run[config.actionKey] : '';
    if (!expectedAction) return '关联动作未确认';
    if (text(run.action_id) !== expectedAction) return '关联动作不匹配';
    var expectedStep = detail.run[role + 'StepId'];
    if (expectedStep && text(run.plan_step_id) !== expectedStep) return '关联步骤不匹配';
    return '';
  }

  function recoveryRunSucceeded(detail, role, entry) {
    if (!entry || !entry.logs.ok || recoveryBindingError(detail, role, entry)) return false;
    var run = entry.logs.value;
    var resultStatus = isObject(run.result) ? text(run.result.status).toLowerCase() : '';
    return SUCCESS_STATUSES[text(run.status).toLowerCase()] && SUCCESS_STATUSES[resultStatus] &&
      (run.exit_code === null || run.exit_code === undefined || text(run.exit_code) === '0') &&
      Boolean(text(run.finished_at));
  }

  function recoveryEvidence(detail, runId) {
    if (!detail.bundle.ok || !runId) return null;
    return detail.bundle.value.evidence_items.filter(function (item) {
      return text(item.run_id) === runId && (!text(item.session_id) || text(item.session_id) === detail.id);
    });
  }

  function recoveryHasSuccessfulEvidence(detail, runId) {
    var items = recoveryEvidence(detail, runId);
    return Boolean(items && items.length && items.every(function (item) {
      return SUCCESS_STATUSES[text(item.status).toLowerCase()];
    }));
  }

  function renderRecoveryEvidence(detail, runId) {
    if (!detail.bundle.ok) return '<p class="dio-recovery-note">正式 Evidence 暂不可用，不能据此判定闭环。</p>';
    var items = recoveryEvidence(detail, runId);
    if (!items.length) return '<p class="dio-recovery-note">未关联正式 Evidence</p>';
    return '<ul class="dio-evidence-list dio-recovery-evidence">' + items.map(function (item) {
      var range = item.time_range || {};
      return '<li><strong>' + esc(item.evidence_type || '未分类证据') + '</strong>' +
        '<span>' + esc(item.evidence_id || '缺少证据 ID') + ' · ' + esc(runId) + '</span>' +
        '<small>状态：' + esc(item.status || '未知') + ' · ' +
        esc([range.start, range.end].filter(Boolean).join(' → ') || '未提供时间范围') + '</small></li>';
    }).join('') + '</ul>';
  }

  function renderRecoveryArtifacts(entry, runId) {
    if (entry.loading) return '<p class="dio-recovery-note">正在读取运行产物…</p>';
    if (!entry.artifacts.ok) return '<p class="dio-recovery-note">运行产物暂不可用，未视为 0 个产物。</p>';
    if (!entry.artifacts.value.length) return '<p class="dio-recovery-note">暂无运行产物</p>';
    return '<ul class="dio-evidence-list dio-recovery-evidence">' + entry.artifacts.value.map(function (artifact) {
      var name = artifact.name || artifact.filename || artifact.path || artifact.artifact_id || '未命名产物';
      var size = artifact.size_bytes === null || artifact.size_bytes === undefined ? '' :
        ' · ' + esc(number(artifact.size_bytes, 0)) + ' bytes';
      return '<li><strong>' + esc(name) + '</strong><span>' + esc(runId) + size + '</span></li>';
    }).join('') + '</ul>';
  }

  function renderRecoveryRun(detail, role) {
    var config = recoveryConfig(role);
    var entry = recoveryEntry(detail, role);
    var runId = detail.run ? detail.run[config.idKey] : '';
    var status;
    var meta;
    if (!runId) {
      status = statusBadge('not_executed');
      meta = '<p class="dio-recovery-note">未关联 ' + esc(config.label) + ' run。</p>';
    } else if (!entry || entry.loading) {
      status = statusBadge('running');
      meta = '<p class="dio-recovery-note">正在读取真实运行状态与产物…</p>';
    } else {
      var retry = action('recovery-run', '重试关联运行', ' data-role="' + esc(role) + '" data-run-id="' + esc(runId) + '"');
      if (!entry.logs.ok) {
        status = '<span class="dio-status">状态未获取</span>';
        meta = '<p class="dio-recovery-note">未获取到可信 Task Center 运行记录，不视为成功。</p>' + retry;
      } else {
        var run = entry.logs.value;
        var bindingError = recoveryBindingError(detail, role, entry);
        status = bindingError ? '<span class="dio-status dio-status-danger">关联异常</span>' : statusBadge(text(run.status).toLowerCase() || 'unknown');
        meta = '<p class="dio-recovery-note">' + esc(bindingError || (run.capability_name || run.task_name || '未命名运行')) + '</p>' +
          '<dl class="dio-recovery-meta"><div><dt>动作</dt><dd>' + esc(run.action_id || '未提供') + '</dd></div>' +
          '<div><dt>步骤</dt><dd>' + esc(run.plan_step_id || '未提供') + '</dd></div>' +
          '<div><dt>开始</dt><dd>' + esc(timeText(run.started_at)) + '</dd></div>' +
          '<div><dt>结束</dt><dd>' + esc(timeText(run.finished_at)) + '</dd></div>' +
          '<div><dt>退出码</dt><dd>' + esc(run.exit_code === null || run.exit_code === undefined ? '未提供' : run.exit_code) + '</dd></div>' +
          '<div><dt>结果状态</dt><dd>' + esc(isObject(run.result) ? run.result.status || '未提供' : '未提供') + '</dd></div></dl>' +
          (bindingError ? retry : (typeof window.scViewRunDetail === 'function' ?
            action('recovery-detail', '查看任务详情', ' data-role="' + esc(role) + '" data-run-id="' + esc(runId) + '"') : ''));
      }
    }
    return '<article class="dio-recovery-run" data-recovery-role="' + esc(role) + '">' +
      '<div class="dio-recovery-run-head"><strong>' + esc(config.label) + '</strong>' + status + '</div>' +
      '<code>' + esc(runId || '未关联 run') + '</code>' + meta +
      (runId ? '<h5>正式 Evidence</h5>' + renderRecoveryEvidence(detail, runId) +
        '<h5>运行产物</h5>' + renderRecoveryArtifacts(entry || {loading: true, artifacts: {ok: false}}, runId) : '') +
      '</article>';
  }

  function recoveryIdentity(detail, repair, check) {
    var scope = detail.bundle.ok && detail.bundle.value.scope || {};
    var identities = [scope];
    var targets = [repair, check].map(function (entry) {
      var target = entry.logs.value.target || {};
      var runtime = target.runtime_target || {};
      identities.push(target, runtime);
      (recoveryEvidence(detail, entry.runId) || []).forEach(function (item) {
        if (item.target_snapshot) identities.push(item.target_snapshot);
      });
      return text(runtime.pod_uid || target.pod_uid);
    });
    var conflict = ['cluster_name', 'namespace', 'pod_name', 'container_name', 'pod_uid'].some(function (key) {
      return new Set(identities.map(function (item) { return text(item[key]); }).filter(Boolean)).size > 1;
    });
    if (conflict) return ['need_action', '复测目标发生变化', '修复与复测记录指向不同目标，请核对实例和发布记录。'];
    if ((scope.scope_type === 'pod' || identities.some(function (item) { return item.pod_name || item.pod_uid; })) &&
        !targets.every(Boolean)) {
      return ['need_action', '实例身份待核实', '任务缺少 Pod UID，无法确认修复与复测是否针对同一实例。'];
    }
    return null;
  }

  function recoverySummary(detail) {
    var remediation = recoveryEntry(detail, 'remediation');
    var verification = recoveryEntry(detail, 'verification');
    var remediationId = detail.run ? detail.run.remediationRunId : '';
    var verificationId = detail.run ? detail.run.verificationRunId : '';
    if (detail.run && detail.run.state === 'unavailable')
      return ['need_action', '关联待核实', '运行记录不完整或关联冲突，请进入诊断会话核对，勿重复执行。'];
    if (!remediationId && !verificationId) return ['need_action', '未执行', '本次 run 未关联修复或验证记录。'];
    if (!remediationId) return ['need_action', '修复未执行', '存在验证 run，但缺少修复关联，不能视为闭环。'];
    if (!remediation || remediation.loading) return ['running', '状态读取中', '正在读取修复 run 的真实状态。'];
    if (!remediation.logs.ok) return ['need_action', '修复状态未获取', '未获取到可信修复运行记录。'];
    if (recoveryBindingError(detail, 'remediation', remediation)) return ['need_action', '修复关联异常', '修复 run 与当前会话或动作不匹配。'];
    if (FAILURE_STATUSES[text(remediation.logs.value.status).toLowerCase()]) return ['need_action', '修复失败', '修复 run 未成功，不进入成功闭环判定。'];
    if (!recoveryRunSucceeded(detail, 'remediation', remediation)) {
      return ACTIVE_STATUSES[text(remediation.logs.value.status).toLowerCase()] ?
        ['running', '修复执行中', '等待修复 run 完成。'] : ['need_action', '修复未确认成功', '修复状态、结果或完成时间不完整。'];
    }
    if (!verificationId) return ['need_action', '修复后验证未执行', '修复运行成功，修复后验证未执行。'];
    if (!verification || verification.loading) return ['running', '验证状态读取中', '正在读取验证 run 的真实状态。'];
    if (!verification.logs.ok) return ['need_action', '验证状态未获取', '未获取到可信验证运行记录。'];
    if (recoveryBindingError(detail, 'verification', verification)) return ['need_action', '验证关联异常', '验证 run 与当前会话或动作不匹配。'];
    if (FAILURE_STATUSES[text(verification.logs.value.status).toLowerCase()]) return ['need_action', '验证未通过', '验证 run 未成功，不能宣称修复效果已验证。'];
    if (!recoveryRunSucceeded(detail, 'verification', verification)) {
      return ACTIVE_STATUSES[text(verification.logs.value.status).toLowerCase()] ?
        ['running', '验证执行中', '等待修复后验证 run 完成。'] : ['need_action', '验证未确认成功', '验证状态、结果或完成时间不完整。'];
    }
    if (!recoveryHasSuccessfulEvidence(detail, remediationId) || !recoveryHasSuccessfulEvidence(detail, verificationId)) {
      return ['need_action', '证据不足', '修复与验证均需关联成功正式 Evidence；运行产物不能替代。'];
    }
    var identityGap = recoveryIdentity(detail, remediation, verification);
    if (identityGap) return identityGap;
    if (detail.run.state === 'history')
      return ['need_action', '两次任务均已成功', '已从会话恢复修复和复测记录，请核对业务指标与报告未决项。'];
    if (detail.run.state === 'completed_with_gaps') return ['need_action', '诊断仍有缺口', '修复验证已通过，但诊断 run 声明仍有缺口。'];
    if (detail.run.state !== 'completed') return ['need_action', '闭环未完成', '修复与验证记录存在，但诊断 run 尚未完成。'];
    return ['passed', '修复后验证已通过', '修复与复测任务均成功，已关联证据。业务是否恢复仍需核对指标。'];
  }

  function renderRecoveryDetail(detail) {
    var summary = recoverySummary(detail);
    return '<section class="dio-recovery" aria-labelledby="dio-recovery-title" data-recovery-state="' + esc(summary[0]) + '">' +
      '<div class="dio-recovery-summary is-' + esc(summary[0]) + '"><div><h4 id="dio-recovery-title">修复后验证</h4>' +
      '<strong>' + esc(summary[1]) + '</strong><span>' + esc(summary[2]) + '</span></div>' +
      '<span class="dio-status dio-status-' + (summary[0] === 'passed' ? 'success' : summary[0] === 'running' ? 'active' : 'warning') + '">' +
      esc(summary[0] === 'passed' ? 'verified' : summary[0] === 'running' ? 'running' : 'need_action') + '</span></div>' +
      '<div class="dio-recovery-runs">' + renderRecoveryRun(detail, 'remediation') + renderRecoveryRun(detail, 'verification') + '</div>' +
      action('session-detail', '刷新验证状态', ' data-session-id="' + esc(detail.id) + '"') +
      '<p class="dio-footnote">刷新只读取会话证据和任务记录，不会重新执行修复或复测。' +
      '报告未决项不代表修复效果已验证。</p></section>';
  }

  function latestReport(value) {
    return value.reports.filter(isObject).sort(function (a, b) {
      return number(b.version, 0) - number(a.version, 0);
    })[0];
  }

  function renderMetricWindows(label, series) {
    var display = window.DiagnosisMetrics;
    if (!display || !isObject(series) || !isObject(series.metrics)) return '';
    var keys = Object.keys(series.metrics).filter(function (key) {
      return Object.hasOwn(display.metrics, key) && isObject(series.metrics[key]);
    });
    if (!keys.length) return '';
    var reviewed = keys.some(function (key) { return series.metrics[key].after?.length === 3; });
    var rows = keys.map(function (key) {
      var m = series.metrics[key];
      var after = Array.isArray(m.after) && m.after.length === 3 ? m.after : [null, null, null];
      var cell = function (value) { return '<td>' + esc(display.fmt(key, value)) + '</td>'; };
      var match = function (from, to) { return '<td>' + esc(display.delta(key, from, to)) + '</td>'; };
      return '<tr><th scope="row">' + esc(display.metrics[key][0]) + '</th>' + cell(m.before) + cell(m.during) +
        match(m.before, m.during) + (reviewed ? after.map(cell).join('') + match(m.during, after[2]) : '') + '</tr>';
    }).join('');
    var reasons = (Array.isArray(series.reasons) ? series.reasons : []).filter(function (key) {
      return Object.hasOwn(display.reasons, key);
    }).map(function (key) { return display.reasons[key]; });
    var signal = {signal:'仍在', not_observed:'未观察到', unknown:'缺数据'};
    var states = Array.isArray(series.signals) ? series.signals : [];
    var title = label + ' · ' + (reviewed ? '处置前后对比' : '告警前后对比');
    return (reasons.length ? '<p>' + label + ' · ' + esc(reasons.join('，')) + '</p>' : '') +
      '<details class="dio-metrics"><summary>' + title + '</summary>' +
      (reviewed && Array.isArray(series.checks) && series.checks.length === 3 ?
        series.checks.map(function (item, index) {
          return isObject(item) ? '<p>' + esc(display.checkText(item, index)) + '</p>' : '';
        }).join('') : '') +
      '<small>每窗 5 分钟。变化按相邻标注的基准计算，基准为零时显示绝对增量。</small>' +
      '<div tabindex="0" role="region" aria-label="' + title + '"><table><thead><tr>' +
      '<th>指标</th><th>告警前</th><th>告警后</th><th>相对告警前</th>' +
      (reviewed ? '<th>复测 1</th><th>复测 2</th><th>复测 3</th><th>末窗相对告警后</th>' : '') +
      '</tr></thead><tbody>' + rows + '</tbody></table></div>' +
      (states.length === 3 ? '<small>原异常信号 · ' + states.map(function (state) {
        return Object.hasOwn(signal, state) ? signal[state] : '缺数据';
      }).join(' → ') + '</small>' : '') + '</details>';
  }

  function renderDecision(detail) {
    var bundle = detail.bundle.ok && detail.bundle.value;
    var latest = detail.reports.ok && latestReport(detail.reports.value);
    var report = latest && latest.status === 'generated' && reportJson(latest);
    var problem = bundle && text(bundle.problem);
    var html = problem ? '<h4>问题现象</h4><p>' + esc(problem) + '</p>' : '';
    if (report && !reportMatchesPlan(detail, latest, report)) {
      html += '<p class="dio-footnote">无法确认报告属于当前计划，已隐藏根因和建议。</p>';
    } else if (report) {
      if (Array.isArray(report.missing_evidence) && report.missing_evidence.length) {
        html += action('session', '查看补采步骤（' + report.missing_evidence.length + '）',
          ' data-session-id="' + esc(detail.id) + '" data-report-id="' + esc(latest.report_id) + '"');
      }
      var causes = Array.isArray(report.root_causes) ? report.root_causes.filter(isObject) : [];
      var advice = Array.isArray(report.recommendations) ? report.recommendations.map(text).filter(Boolean) : [];
      var known = new Map(bundle.evidence_items.filter(isObject).map(function (e) { return [e.evidence_id, e]; }));
      var issues = Array.isArray(report.unresolved_items) ? report.unresolved_items : [];
      html += '<h4>候选根因 · 报告 v' + esc(latest.version) + '</h4>';
      html += causes.length ? causes.map(function (cause) {
        var ids = Array.isArray(cause.evidence_ids) ? cause.evidence_ids : [];
        var against = Array.isArray(cause.contradicting_evidence_ids) ? cause.contradicting_evidence_ids : [];
        var refs = Array.from(new Set(ids.concat(against)));
        var missing = !ids.length;
        var facts = refs.map(function (id) {
          var item = known.get(id);
          var role = against.includes(id) ? '反证' : '依据';
          var usable = item && ['success', 'observed'].includes(item.status) &&
            (!item.plan_id || item.plan_id === report.plan_id) && (!item.session_id || item.session_id === detail.id);
          var sparse = issues.some(function (issue) {
            return issue && issue.code === 'claim_not_observed' && issue.field === 'headline_total_samples' &&
              Array.isArray(issue.evidence_ids) && issue.evidence_ids.includes(id);
          });
          var unresolvedFrame = usable && (unresolvedCpuFrame(item) || issues.some(function (issue) {
            return issue && issue.code === 'claim_not_observed' && issue.field === 'headline_top_self_method' &&
              Array.isArray(issue.evidence_ids) && issue.evidence_ids.includes(id);
          }));
          var unverifiedShare = usable && issues.some(function (issue) {
            return issue && issue.code === 'claim_not_observed' && issue.field === 'headline_top_self_samples' &&
              Array.isArray(issue.evidence_ids) && issue.evidence_ids.includes(id);
          });
          if (!usable || sparse || unresolvedFrame || unverifiedShare) missing = true;
          var label = role + ' ' + id + ' · ' + (usable ? item.evidence_type || '未分类证据' : '无可核实的采集结果');
          return '<li>' + esc(label) + (usable ? performanceFacts(item) : '') +
            (sparse ? '<small>样本不足或总数未知，不能确认或排除热点。</small>' : '') +
            (unresolvedFrame ? '<small>栈顶帧未解析，不能确认或排除热点。</small>' : '') +
            (unverifiedShare ? '<small>原始样本数未达到或无法证实热点阈值，不能凭显示占比确认热点。</small>' : '') + '</li>';
        }).join('');
        var note = (missing ? ' · 部分证据待核实' : '') + (against.length ? ' · 有反证，需复核' : '');
        return '<p>' + esc(cause.text) + '</p>' + (facts ?
          '<details class="dio-metrics"><summary>核对依据 ' + ids.length + ' 条、反证 ' + against.length +
          ' 条' + note + '</summary><ul class="dio-evidence-list">' + facts + '</ul></details>' :
          '<small>未提供依据，无法核实</small>');
      }).join('') : '<p>报告暂无带证据引用的候选根因。</p>';
      if (advice.length) html += '<h4>报告建议 · 需人工评估</h4><ol>' + advice.map(function (line) {
        return '<li>' + esc(line) + '</li>';
      }).join('') + '</ol>';
    }
    if (detail.incident) {
      var review = detail.incident.review;
      html += '<h4>外部处置与业务复测</h4>';
      if (!review) html += '<p>调查记录暂不可用，请刷新验证状态。</p>';
      else {
        var labels = {recovered:'已恢复', partially_recovered:'部分恢复', not_recovered:'未恢复',
          relapsed:'故障复发', unknown:'证据不足'};
        var outcome = function (key) { return Object.hasOwn(labels, key) ? labels[key] : '待验证'; };
        html += review.change_ref ? '<p>变更单 ' + esc(review.change_ref) +
          (review.advice ? ' · ' + esc(review.advice) : '') + '</p><p>Pod 指标 · ' + outcome(review.pod) +
          '　服务指标 · ' + outcome(review.service) + '</p>' : '<p>尚未登记已实施的变更。</p>';
        html += renderMetricWindows('Pod', review.pod_windows) + renderMetricWindows('服务', review.service_windows);
        html += '<a class="dio-action" target="_blank" rel="noopener" href="/incidents#' +
          esc(encodeURIComponent(detail.incident.source_session_id)) + '">打开故障调查</a>';
      }
    }
    return html ? '<section class="dio-decision">' + html + '</section>' : '';
  }

  function renderReportsDetail(reports, detail, sessionId) {
    var reportStatus;
    var verification;
    if (!reports.ok) {
      reportStatus = '<div class="dio-detail-error" role="status"><strong>诊断报告暂不可用</strong>' +
        '<span>未获取到可信报告数据；验证状态：未获取，不作自动判定。</span>' +
        action('session-detail', '重试会话详情', ' data-session-id="' + esc(sessionId) + '"') + '</div>';
      verification = ['报告状态不可用', '未获取验证状态'];
    } else {
      var value = reports.value;
      var statusValue = value.status && typeof value.status === 'object' ? value.status.status : value.status;
      var latest = latestReport(value);
      reportStatus = '<h4>报告状态 · ' +
        esc(latest ? '报告 v' + number(latest.version, 0) : reportStatusText(statusValue)) + '</h4>' +
        '<p class="dio-footnote">' + esc(latest ? '最新记录状态：' + reportStatusText(latest.status) +
          ' · 报告 ID：' + (latest.report_id || '未提供') :
          '当前未生成报告；报告生成入口保留在 AI 诊断工作台。') + '</p>';
      verification = reportVerification(value, detail);
    }
    return '<div class="dio-report-summary"><div>' + reportStatus + '</div>' +
      '<div><h4>报告未决项 / 验证状态</h4><p class="dio-verification"><strong>' + esc(verification[0]) + '</strong>' +
      '<span>' + esc(verification[1]) + '</span></p></div></div>' + renderRecoveryDetail(detail);
  }

  function renderSessionDetail(state) {
    var detail = state.detail;
    if (!detail) return '';
    return '<section class="dio-session-detail" aria-labelledby="dio-session-detail-title" aria-live="polite">' +
      '<div class="dio-card-head"><div><p class="dio-kicker">SESSION DETAIL</p>' +
      '<h4 id="dio-session-detail-title">会话状态 · ' + esc(detail.id) + '</h4></div>' +
      action('session', '进入 AI 诊断', ' data-session-id="' + esc(detail.id) + '"', true) + '</div>' +
      (detail.loading ? '<div class="dio-detail-loading" role="status">正在读取该会话的证据、HITL 与报告状态…</div>' :
        renderDecision(detail) + renderBundleDetail(detail.bundle, detail.id) + renderReportsDetail(detail.reports, detail, detail.id)) + '</section>';
  }

  function renderTasks(state) {
    var history = state.sources.history;
    var runs = state.sources.runs;
    var activeRows = state.activeHistory.map(function (row) { return { row: row, type: 'diagnosis' }; })
      .concat(state.activeRuns.map(function (row) { return { row: row, type: 'run' }; }));
    var activeBody;
    if (!activeRows.length && history.ok && runs.ok) activeBody = empty('暂无活跃任务');
    else if (activeRows.length) activeBody = '<ul class="dio-task-list">' + activeRows.slice(0, 6).map(function (item) {
      var row = item.row;
      return '<li><div><strong>' + esc(row.capability_name || row.task_name || '未命名任务') + '</strong>' +
        '<span>' + (item.type === 'diagnosis' ? '诊断执行' : '脚本任务') + ' · ' +
        esc(timeText(row.started_at || row.created_at)) + '</span></div>' + statusBadge(row.status) + '</li>';
    }).join('') + '</ul>';
    else activeBody = '<div class="dio-task-errors">' +
      (!history.ok ? unavailable('诊断任务', 'history') : '') +
      (!runs.ok ? unavailable('任务运行', 'runs') : '') + '</div>';

    var recentBody;
    if (!history.ok) recentBody = unavailable('诊断历史', 'history');
    else if (!history.value.rows.length) recentBody = empty('暂无诊断历史');
    else recentBody = '<ul class="dio-task-list">' + sortRecent(history.value.rows).slice(0, 5).map(function (row) {
      return '<li><div><strong>' + esc(row.capability_name || '即时诊断') + '</strong><span>' +
        esc(timeText(row.started_at || row.created_at)) + '</span></div><div class="dio-row-actions">' +
        statusBadge(row.status) + action('history-detail', '查看', ' data-run-id="' + esc(row.id) + '"') +
        '</div></li>';
    }).join('') + '</ul>';

    return '<section class="dio-card dio-task-card" aria-labelledby="dio-tasks-title">' +
      '<div class="dio-card-head"><div><p class="dio-kicker">EXECUTION</p>' +
      '<h3 id="dio-tasks-title">活跃任务与诊断历史</h3></div>' +
      '<div class="dio-head-actions">' + action('tasks', '任务中心') + action('history', '全部历史', '', true) + '</div></div>' +
      '<div class="dio-task-columns"><div><h4>活跃任务</h4>' + activeBody + '</div>' +
      '<div><h4>最近诊断</h4>' + recentBody + '</div></div></section>';
  }

  function render(state, options) {
    var failed = Object.keys(SOURCES).filter(function (name) { return !state.sources[name].ok; });
    var successCount = Object.keys(SOURCES).length - failed.length;
    var banner = failed.length === 4 ?
      '<div class="dio-alert dio-alert-error" role="alert"><strong>总览数据加载失败</strong>' +
      '<span>未展示伪造的零值或空列表。请检查服务与登录状态后重试。</span>' +
      action('refresh', '重新加载') + '</div>' :
      (failed.length ? '<div class="dio-alert dio-alert-warning" role="status"><strong>部分数据加载失败</strong>' +
        '<span>' + esc(failed.map(function (name) { return SOURCES[name].label; }).join('、')) +
        ' 不可用，其余数据已保留。</span>' + action('refresh', '重新加载') + '</div>' : '');

    state.mount.innerHTML = '<div class="dio-root" data-overview-root="true">' +
      '<header class="dio-header"><div><p class="dio-kicker">DIAGNOSIS OPERATIONS</p>' +
      '<h2>全局运营总览</h2><p>跨会话查看异常、诊断执行与任务进展；所有动作进入现有诊断工作台。</p></div>' +
      '<div class="dio-header-actions"><span class="dio-freshness" role="status" aria-live="polite">' +
      esc(state.loading ? '正在加载真实接口数据…' : '已加载 ' + successCount + '/4 个数据源' +
        (state.lastUpdated ? ' · ' + timeText(state.lastUpdated) : '')) + '</span>' +
      action('refresh', state.loading ? '加载中' : '刷新总览', '', true) + '</div></header>' +
      banner + renderLifecycle() +
      '<nav class="dio-quick-nav" aria-label="诊断入口">' +
      action('ai', '进入 AI 诊断', '', true) + action('quick', '快捷诊断') +
      action('scenario', '场景方案') + action('history', '诊断历史') + '</nav>' +
      renderStats(state) + renderCapabilities() +
      '<div class="dio-overview-grid">' + renderAnomalies(state) + renderSessions(state, options) + '</div>' +
      renderTasks(state) +
      '<footer class="dio-footer">只读总览 · 不发起诊断执行 · 数据范围遵循现有接口权限</footer>' +
      '</div>';
    state.mount.setAttribute('aria-busy', state.loading ? 'true' : 'false');
  }

  function renderSkeleton(mount) {
    mount.innerHTML = '<div class="dio-root" data-overview-root="true" aria-busy="true">' +
      '<header class="dio-header"><div><p class="dio-kicker">DIAGNOSIS OPERATIONS</p>' +
      '<h2>全局运营总览</h2><p>正在加载真实接口数据…</p></div></header>' +
      '<div class="dio-skeleton" aria-label="加载中"><span></span><span></span><span></span><span></span></div></div>';
  }

  function createInstance(mount, options) {
    var state = {
      mount: mount, options: options, sources: {}, activeHistory: [], activeRuns: [], detail: null,
      runResponses: {}, loading: true, lastUpdated: '', generation: 0, destroyed: false, ready: null
    };
    Object.keys(SOURCES).forEach(function (name) {
      state.sources[name] = { ok: false, loading: true, value: { rows: [], total: 0 }, error: '' };
    });
    observeRunResponses(onRunResponse);

    function navigate(section) {
      if (typeof window.navigateToDiagnosis === 'function') window.navigateToDiagnosis(section);
      else if (typeof window.dcSwitchSection === 'function') window.dcSwitchSection(section);
      else window.location.href = '/diagnosis-center#' + encodeURIComponent(section);
    }

    async function loadSource(name) {
      var source = state.sources[name];
      var definition = SOURCES[name];
      source.loading = true;
      if (options.endpoints && options.endpoints[name] === null) {
        source.ok = false;
        source.error = '未配置该数据接口';
        source.loading = false;
        return;
      }
      try {
        var path = options.endpoints && options.endpoints[name] || definition.path;
        var get = typeof options.apiGet === 'function' ? options.apiGet : defaultGet;
        var data = await get(path, definition.params);
        if (state.destroyed) return;
        source.value = validateSource(name, data);
        source.ok = true;
        source.error = '';
      } catch (error) {
        if (state.destroyed) return;
        source.ok = false;
        source.error = error && error.message ? error.message : '请求失败';
        source.value = { rows: [], total: 0 };
      } finally {
        source.loading = false;
      }
    }

    function onRunResponse(run) {
      if (state.destroyed) return;
      var previous = state.runResponses[run.sessionId];
      var merged = mergeRunResponse(previous, run);
      if (previous === merged) return;
      state.runResponses[run.sessionId] = merged;
      if (state.detail && state.detail.id === run.sessionId) {
        state.detail.run = merged;
        if (!state.detail.loading) {
          state.detail.recovery = {};
          render(state, state.options);
          syncRecoveryRuns(state.detail);
        }
      }
    }

    function recoveryDetailIsCurrent(detail) {
      return !state.destroyed && state.detail === detail;
    }

    async function loadRecoveryRun(detail, role) {
      var entry = recoveryEntry(detail, role);
      if (!entry || !entry.runId || !recoveryDetailIsCurrent(detail)) return;
      var runId = entry.runId;
      entry.loading = true;
      render(state, state.options);
      var get = typeof options.apiGet === 'function' ? options.apiGet : defaultGet;
      var base = '/tasks/runs/' + encodeURIComponent(runId);
      var results = await Promise.allSettled([get(base + '/logs', {}), get(base + '/artifacts', {})]);
      if (!recoveryDetailIsCurrent(detail) || recoveryEntry(detail, role) !== entry) return;
      results.forEach(function (result, index) {
        var key = index === 0 ? 'logs' : 'artifacts';
        try {
          if (result.status !== 'fulfilled') throw result.reason;
          entry[key] = {ok: true, value: validateLinkedRun(key, result.value, runId)};
        } catch (error) {
          entry[key] = {ok: false, error: error && error.message ? error.message : '请求失败'};
        }
      });
      entry.loading = false;
      render(state, state.options);
    }

    function syncRecoveryRuns(detail) {
      if (!detail || !detail.run) return [];
      detail.recovery = detail.recovery || {};
      var pending = ['remediation', 'verification'].map(function (role) {
        var config = recoveryConfig(role);
        var runId = detail.run[config.idKey];
        var current = detail.recovery[role];
        if (!runId) {
          delete detail.recovery[role];
          return null;
        }
        if (current && current.runId === runId) return null;
        detail.recovery[role] = {
          role: role, runId: runId, loading: true,
          logs: {ok: false}, artifacts: {ok: false}
        };
        return loadRecoveryRun(detail, role);
      }).filter(Boolean);
      render(state, state.options);
      return pending;
    }

    function derive() {
      state.activeHistory = state.sources.history.ok ? state.sources.history.value.rows.filter(function (row) {
        return ACTIVE_STATUSES[row.status];
      }) : [];
      state.activeRuns = state.sources.runs.ok ? state.sources.runs.value.rows.filter(function (row) {
        return ACTIVE_STATUSES[row.status];
      }) : [];
    }

    async function refresh() {
      if (state.destroyed) return;
      var generation = ++state.generation;
      state.loading = true;
      state.detail = null;
      render(state, state.options);
      await Promise.all(Object.keys(SOURCES).map(loadSource));
      if (state.destroyed || generation !== state.generation) return;
      derive();
      state.loading = false;
      state.lastUpdated = new Date().toISOString();
      render(state, state.options);
    }

    async function retry(name) {
      if (!Object.prototype.hasOwnProperty.call(SOURCES, name) || state.destroyed) return;
      await loadSource(name);
      if (state.destroyed) return;
      derive();
      render(state, state.options);
    }

    async function loadSessionDetail(sessionId) {
      if (!sessionId || state.destroyed) return;
      var id = String(sessionId);
      var detail = {
        id: id, loading: true, bundle: { ok: false }, reports: { ok: false },
        run: state.runResponses[id] || null, recovery: {}
      };
      state.detail = detail;
      render(state, state.options);
      var get = typeof options.apiGet === 'function' ? options.apiGet : defaultGet;
      var base = '/agent/sessions/' + encodeURIComponent(id);
      var results = await Promise.allSettled([get(base + '/bundle', {}), get(base + '/reports', {})]);
      if (state.destroyed || state.detail !== detail) return;
      results.forEach(function (result, index) {
        var key = index === 0 ? 'bundle' : 'reports';
        try {
          if (result.status !== 'fulfilled') throw result.reason;
          detail[key] = { ok: true, value: validateSessionDetail(key, result.value, id) };
        } catch (error) {
          detail[key] = { ok: false, error: error && error.message ? error.message : '请求失败' };
        }
      });
      if (state.destroyed || state.detail !== detail) return;
      restoreRecovery(detail);
      detail.loading = false;
      render(state, state.options);
      var reads = syncRecoveryRuns(detail);
      if (detail.bundle.ok && detail.bundle.value.personal_review === true) {
        reads.push(get(base + '/incident-review', {view:'summary'}).then(function (data) {
          if (!data || data.success !== true || data.session_id !== id || !text(data.source_session_id) ||
              !isObject(data.review)) throw new Error('调查关联不匹配');
          detail.incident = data;
        }).catch(function () { detail.incident = {}; }).then(function () {
          if (recoveryDetailIsCurrent(detail)) render(state, state.options);
        }));
      }
      await Promise.all(reads);
    }

    function onClick(event) {
      var target = event.target && typeof event.target.closest === 'function' ?
        event.target.closest('[data-action]') : null;
      if (!target || !state.mount.contains(target)) return;
      var data = target.dataset || {};
      if (target.disabled) return;
      if (data.action === 'refresh') refresh();
      else if (data.action === 'retry') retry(data.source);
      else if (data.action === 'ai' || data.action === 'quick' ||
               data.action === 'scenario' || data.action === 'history') navigate(data.action);
      else if (data.action === 'session-detail') return loadSessionDetail(data.sessionId);
      else if (data.action === 'recovery-run' || data.action === 'recovery-detail') {
        if (!state.detail || !state.detail.recovery || state.destroyed) return;
        var role = data.role;
        if (role !== 'remediation' && role !== 'verification') return;
        var entry = state.detail.recovery[role];
        if (!entry || entry.runId !== data.runId) return;
        if (data.action === 'recovery-detail') {
          var detail = state.detail;
          if (!entry.logs.ok || recoveryBindingError(detail, role, entry) || typeof window.scViewRunDetail !== 'function') return;
          return window.scViewRunDetail(entry.runId, function () {
            return recoveryDetailIsCurrent(detail) && recoveryEntry(detail, role) === entry;
          });
        }
        delete state.detail.recovery[role];
        return Promise.all(syncRecoveryRuns(state.detail));
      }
      else if (data.action === 'session') {
        if (typeof state.options.onOpenSession === 'function') return state.options.onOpenSession(data.sessionId || '', data.reportId);
        else navigate('ai');
      } else if (data.action === 'history-detail') {
        navigate('history');
        if (data.runId && typeof window.dcViewHistoryDetail === 'function') {
          window.setTimeout(function () { window.dcViewHistoryDetail(data.runId); }, 120);
        }
      } else if (data.action === 'tasks') {
        if (typeof window.navigateToTaskCenter === 'function') window.navigateToTaskCenter('runs');
        else window.location.href = '/tasks#task-runs';
      }
    }

    function destroy() {
      state.destroyed = true;
      state.generation += 1;
      mount.removeEventListener('click', onClick);
      runResponseObservers.delete(onRunResponse);
      instances.delete(mount);
    }

    mount.addEventListener('click', onClick);
    state.ready = refresh();
    return { refresh: refresh, retry: retry, destroy: destroy, ready: state.ready };
  }

  window.renderDiagnosisOperationsOverview = function (mountIdOrElement, options) {
    var mount = resolveMount(mountIdOrElement);
    if (!mount) return Promise.reject(new Error('未找到总览挂载节点'));
    options = options || {};
    var existing = instances.get(mount);
    if (existing) return options.refresh ? existing.refresh() : existing.ready;
    renderSkeleton(mount);
    var instance = createInstance(mount, options);
    instances.set(mount, instance);
    return instance.ready.then(function () { return instance; });
  };
})();
