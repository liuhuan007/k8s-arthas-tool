from pathlib import Path
import shutil
import subprocess
import textwrap


ROOT = Path(__file__).resolve().parents[1]
NODE = shutil.which("node")

if NODE is None:
    raise RuntimeError(
        "node is required to execute frontend contract scripts; "
        "install node or make it available on PATH"
    )


def run_contract(script):
    result = subprocess.run(
        [NODE, "-e", textwrap.dedent(script)],
        cwd=ROOT,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=30,
    )
    assert result.returncode == 0, result.stderr or result.stdout


def test_scope_selector_explains_target_with_localized_labels_and_preserves_canonical_values():
    run_contract(
        r'''
        const fs = require('fs');
        const vm = require('vm');
        class Node {
          constructor(tag) { this.tagName = String(tag).toUpperCase(); this.children = []; this.attributes = {}; this.className = ''; this.textContent = ''; this.handlers = {}; this.open = false; }
          appendChild(child) { this.children.push(child); return child; }
          setAttribute(name, value) { this.attributes[name] = String(value); }
          getAttribute(name) { return Object.prototype.hasOwnProperty.call(this.attributes, name) ? this.attributes[name] : null; }
          addEventListener(name, handler) { this.handlers[name] = handler; }
        }
        const walk = (node, predicate, found = []) => { if (predicate(node)) found.push(node); node.children.forEach(child => walk(child, predicate, found)); return found; };
        global.window = { setTimeout: () => 0, clearTimeout: () => {}, location: { search: '', hash: '' } };
        global.document = { addEventListener: () => {}, getElementById: () => null, createElement: tag => new Node(tag) };
        global.localStorage = { setItem: () => {}, getItem: () => null };
        global.fetch = async () => ({ ok: true, status: 200, json: async () => ({}) });
        vm.runInThisContext(fs.readFileSync('static/js/components/agent-chat.js', 'utf8'));
        const workbench = window.DiagnosisAgentWorkbench;
        workbench.__test.reset({ scope: { scope_type: 'pod', cluster_name: 'prod', namespace: 'orders', pod_name: 'orders-1' } });
        const root = new Node('div');
        workbench.__test.renderScope(root);
        const select = walk(root, node => node.tagName === 'SELECT')[0];
        const options = select.children.map(node => [node.value, node.textContent]);
        const expected = [['service', '服务'], ['workload', '工作负载'], ['pod', 'Pod'], ['node', '节点'], ['cluster', '集群'], ['incident', '故障事件']];
        if (JSON.stringify(options) !== JSON.stringify(expected)) throw new Error('scope options are not localized with canonical values: ' + JSON.stringify(options));
        if (!walk(root, node => node.className === 'diagnosis-agent-scope-help').some(node => node.textContent.includes('只读证据'))) throw new Error('scope purpose is not explained');
        const controls = walk(root, node => node.tagName === 'SELECT' || node.tagName === 'INPUT');
        if (controls.length !== 4) throw new Error('unexpected scope control count: ' + controls.length);
        controls.forEach(control => {
          const label = walk(root, node => node.tagName === 'LABEL').find(node => node.children.includes(control));
          if (!label || !walk(label, node => node.tagName === 'SPAN').some(node => node.textContent.trim())) throw new Error('scope control has no visible label');
        });
        select.value = 'service';
        select.handlers.change();
        if (workbench.state.scope.scope_type !== 'service' || workbench.state.scope.cluster_name !== 'prod') throw new Error('changing target type lost the canonical scope contract');
        '''
    )


def test_agent_controller_consumes_real_session_sse_execute_and_report_contracts():
    run_contract(
        r'''
        const fs = require('fs');
        const vm = require('vm');
        const calls = [];
        let runCount = 0;
        let evidenceCount = 0;
        const plan = { steps: [{ action_id: 'action-1', plan_step_id: 'step-1', title: 'Legacy title', execution_source: 'capability', source_id: 'cpu', risk_level: 'low', requires_confirmation: false, timeout_seconds: 60, evidence_expectation: ['CPU sample'], display: { name: 'CPU snapshot', description: 'Collect CPU facts' } }] };
        const scope = { scope_type: 'service', cluster_name: 'prod', namespace: 'orders', service_name: 'orders', runtime_target: { status: 'resolved', pod_name: 'orders-replacement-1' } };
        const reports = [
          { report_id: 'report-1', version: 1, status: 'generated', report_json: '{"facts":["old"]}' },
          { report_id: 'report-2', version: 2, status: 'generated', report_json: '{"facts":["latest"],"recommendations":["scale"]}' }
        ];
        const evidence = [
          { evidence_id: 'evidence-1', evidence_type: 'metric_snapshot', source: 'kubelet', source_ref: 'metrics://orders', summary: 'CPU reached 88%', run_id: 'run-1', plan_step_id: 'step-1', action_id: 'action-1', target_snapshot: { pod_name: 'orders-1' }, time_range: { start: '2026-07-22T02:00:00Z', end: '2026-07-22T02:01:00Z' }, attributes: { measurements: { cpu_percent: 88 } } },
          { evidence_id: 'evidence-2', evidence_type: 'task_run', source: 'task_center', source_ref: 'run-2', summary: 'execution completed', run_id: 'run-2', plan_step_id: 'step-1', action_id: 'action-1', target_snapshot: { pod_name: 'orders-1' }, time_range: { start: '2026-07-22T02:02:00Z', end: '2026-07-22T02:02:02Z' }, attributes: { status: 'success' } }
        ];
        const response = (json, text) => ({
          ok: true,
          status: 200,
          headers: { get: () => text !== undefined ? 'text/event-stream' : 'application/json' },
          json: async () => json,
          text: async () => text || ''
        });
        global.window = { setTimeout: () => 0, clearTimeout: () => {}, location: { search: '', hash: '' } };
        global.document = { addEventListener: () => {}, getElementById: () => null };
        global.localStorage = { setItem: () => {}, getItem: () => null };
        global.fetch = async (url, options = {}) => {
          calls.push({ url, options });
          if (url === '/api/agent/sessions') return response({ session: { session_id: 'session-1', scope, problem: 'CPU high' } });
          if (url.endsWith('/plan')) return response({ scope, plan });
          if (url.endsWith('/run')) {
            runCount += 1;
            return response({ success: true, run: { session_id: 'session-1', state: runCount === 1 ? 'need_confirmation' : 'completed', run_id: 'run-1' } });
          }
          if (url.includes('/events?')) return response({}, runCount === 1 ? 'data: {"sequence_no":7,"type":"need_confirmation","payload":{"reason":"risk review"},"action_id":"action-1"}\n\ndata: {"sequence_no":8,"type":"evidence","payload":{"summary":"CPU sample","run_id":"run-1"},"run_id":"run-1"}\n\n' : '');
          if (url.endsWith('/reports')) return response({ status: 'generated', reports });
          if (url.endsWith('/evidence')) return response({ evidence_items: [evidence[Math.min(evidenceCount++, 1)]] });
          if (url.endsWith('/execute')) return response({ success: true, event: { sequence_no: 9, type: 'evidence', payload: { summary: 'executed', run_id: 'run-2' }, run_id: 'run-2' } });
          throw new Error('unexpected request ' + url);
        };
        vm.runInThisContext(fs.readFileSync('static/js/components/agent-chat.js', 'utf8'));
        const workbench = window.DiagnosisAgentWorkbench;
        (async () => {
          workbench.__test.reset({ scope: { scope_type: 'service', cluster_name: 'prod', namespace: 'orders', service_name: 'orders' } });
          await workbench.__test.start('CPU high');
          if (workbench.state.sessionId !== 'session-1') throw new Error('session.session_id was not used');
          if (workbench.state.lastSequence !== 8 || workbench.state.events[0].payload.reason !== 'risk review') throw new Error('SSE payload/sequence_no was not consumed');
          if (workbench.state.activeReport.report_id !== 'report-2' || workbench.state.activeReport.facts[0] !== 'latest') throw new Error('latest report_json was not selected');
          if (workbench.state.evidenceItems.length !== 1 || workbench.state.activeEvidenceId !== 'evidence-1') throw new Error('typed evidence was not loaded or selected');
          if (workbench.state.scope.runtime_target.pod_name !== 'orders-replacement-1') throw new Error('refreshed service runtime target was not applied');
          if (workbench.__test.stepTitle(workbench.state.plan.steps[0], 0) !== 'CPU snapshot' || workbench.__test.stepRisk(workbench.state.plan.steps[0]) !== 'low') throw new Error('real PlanStep display/risk fields were not mapped');
          await workbench.__test.execute('action-1');
          const execute = calls.find(call => call.url.endsWith('/api/agent/sessions/session-1/execute'));
          if (!execute || execute.options.body !== JSON.stringify({ action_id: 'action-1' })) throw new Error('execute contract mismatch');
          workbench.__test.selectReport('report-1');
          if (workbench.state.activeReport.report_id !== 'report-1' || workbench.state.activeReport.facts[0] !== 'old') throw new Error('version selection failed');
        })().catch(error => { console.error(error); process.exit(1); });
        '''
    )


def test_start_advances_governed_run_and_waits_for_task_without_confirming_high_risk_actions():
    run_contract(
        r'''
        const fs = require('fs');
        const vm = require('vm');
        const calls = [];
        let runState = 'waiting_run';
        let reportGenerated = false;
        const plan = { plan_id: 'plan-1', steps: [
          { action_id: 'auto-1', risk_level: 'low', requires_confirmation: false },
          { action_id: 'risk-1', risk_level: 'high', requires_confirmation: true }
        ] };
        const response = (data, text) => ({ ok: true, status: 200, json: async () => data, text: async () => text || '' });
        global.window = { setTimeout: () => 1, clearTimeout: () => {}, location: { search: '', hash: '' } };
        global.document = { addEventListener: () => {}, getElementById: () => null };
        global.localStorage = { setItem: () => {}, getItem: () => null };
        global.fetch = async (url, options = {}) => {
          calls.push({ url, body: options.body });
          if (url === '/api/agent/sessions') return response({ session: { session_id: 'session-auto', scope: { scope_type: 'service', cluster_name: 'prod', namespace: 'orders', service_name: 'orders' } } });
          if (url.endsWith('/plan')) return response({ plan });
          if (url.endsWith('/run')) return response({ success: true, run: { session_id: 'session-auto', state: runState, current_action_id: 'auto-1', run_id: 'run-auto', required_action: 'wait_for_task_run' } });
          if (url.includes('/events?')) return response({}, 'data: {"sequence_no":1,"type":"tool_start","action_id":"auto-1","run_id":"run-auto","payload":{"run_id":"run-auto"}}\n\n');
          if (url.endsWith('/reports')) return response({ status: reportGenerated ? 'generated' : 'not_generated', reports: reportGenerated ? [{ report_id: 'report-auto', version: 1, status: 'generated', report_json: '{"facts":["verified"]}' }] : [] });
          if (url.endsWith('/evidence')) return response({ evidence_items: reportGenerated ? [{ evidence_id: 'ev-auto', run_id: 'run-auto', summary: 'CPU recovered', target_snapshot: {}, attributes: {} }] : [] });
          throw new Error('unexpected request ' + url);
        };
        vm.runInThisContext(fs.readFileSync('static/js/components/agent-chat.js', 'utf8'));
        const workbench = window.DiagnosisAgentWorkbench;
        (async () => {
          workbench.__test.reset({ scope: { scope_type: 'service', cluster_name: 'prod', namespace: 'orders', service_name: 'orders' } });
          await workbench.__test.start('CPU high');
          const run = calls.find(call => call.url.endsWith('/run'));
          if (!run || run.body !== JSON.stringify({ trigger: 'start' })) throw new Error('start did not invoke governed run');
          if (workbench.state.runState !== 'waiting_run' || !workbench.__test.hasLiveDiagnosisWork()) throw new Error('waiting task was not retained as live work');
          if (calls.some(call => call.url.includes('/actions/') && call.url.endsWith('/confirm'))) throw new Error('automatic run bypassed HITL');
          if (workbench.state.activeReport || workbench.state.mobileStage !== 'process') throw new Error('unfinished run displayed a completed result');

          runState = 'need_confirmation';
          await workbench.__test.advanceRun('task_run_updated');
          if (workbench.state.runState !== 'need_confirmation' || workbench.state.requiredAction !== 'wait_for_task_run') throw new Error('confirmation state did not stop automatic progression');
          if (calls.filter(call => call.url.endsWith('/run')).length !== 2) throw new Error('confirmation state advanced more than once');

          runState = 'completed';
          reportGenerated = true;
          await workbench.__test.advanceRun('confirmation_granted');
          if (workbench.state.runState !== 'completed' || workbench.__test.hasLiveDiagnosisWork()) throw new Error('completed run remained live');
          if (workbench.state.activeReport.report_id !== 'report-auto' || workbench.state.evidenceItems[0].evidence_id !== 'ev-auto') throw new Error('completion did not refresh evidence and report');
        })().catch(error => { console.error(error); process.exit(1); });
        '''
    )


def test_stale_run_response_cannot_overwrite_a_switched_session():
    run_contract(
        r'''
        const fs = require('fs');
        const vm = require('vm');
        let resolveRun;
        global.window = { setTimeout: () => 1, clearTimeout: () => {}, location: { search: '', hash: '' } };
        global.document = { addEventListener: () => {}, getElementById: () => null };
        global.localStorage = { setItem: () => {}, getItem: () => null };
        global.fetch = async (url) => {
          if (url.endsWith('/run')) return new Promise(resolve => { resolveRun = resolve; });
          return { ok: true, status: 200, json: async () => ({ evidence_items: [], reports: [], status: 'not_generated' }), text: async () => '' };
        };
        vm.runInThisContext(fs.readFileSync('static/js/components/agent-chat.js', 'utf8'));
        const workbench = window.DiagnosisAgentWorkbench;
        (async () => {
          workbench.__test.reset({ scope: { scope_type: 'service', cluster_name: 'prod', namespace: 'orders', service_name: 'orders' } });
          workbench.state.sessionId = 'session-old';
          const pending = workbench.__test.advanceRun('start');
          workbench.__test.reset({ scope: { scope_type: 'service', cluster_name: 'prod', namespace: 'payments', service_name: 'payments' } });
          workbench.state.sessionId = 'session-new';
          resolveRun({ ok: true, status: 200, json: async () => ({ run: { session_id: 'session-old', state: 'completed' } }) });
          await pending;
          if (workbench.state.sessionId !== 'session-new' || workbench.state.runState) throw new Error('stale run response overwrote the new session');
        })().catch(error => { console.error(error); process.exit(1); });
        '''
    )
    run_contract(
        r'''
        const fs = require('fs');
        const vm = require('vm');
        global.window = { setTimeout: () => 0, clearTimeout: () => {}, location: { search: '', hash: '' } };
        global.document = { addEventListener: () => {}, getElementById: () => null };
        global.localStorage = { setItem: () => {}, getItem: () => null };
        global.fetch = async () => ({ ok: true, status: 200, json: async () => ({}) });
        vm.runInThisContext(fs.readFileSync('static/js/components/agent-chat.js', 'utf8'));
        const workbench = window.DiagnosisAgentWorkbench;
        workbench.__test.reset({ scope: { scope_type: 'service', cluster_name: 'prod', namespace: 'orders', service_name: 'orders' } });
        workbench.__test.applyEvidence({ evidence_items: [
          { evidence_id: 'ev-1', evidence_type: 'arthas_output', source: 'arthas', source_ref: 'run://run-1', summary: 'PriceRuleEngine.evaluate is hot', run_id: 'run-1', plan_step_id: 'step-1', action_id: 'action-1', hypothesis_id: 'h1', target_snapshot: { pod_name: 'orders-1' }, time_range: { start: '2026-07-22T02:00:00Z', end: '2026-07-22T02:00:03Z' }, attributes: { measurements: { cpu_percent: 46.8 }, command: 'thread -n 5' } },
          { evidence_id: 'ev-2', evidence_type: 'metric_snapshot', source: 'metrics', source_ref: 'metrics://orders', summary: 'Old GC stayed flat', run_id: 'run-2', plan_step_id: 'precheck', action_id: '', hypothesis_id: 'h2', target_snapshot: { service_name: 'orders' }, time_range: { start: '2026-07-22T02:00:00Z', end: '2026-07-22T02:05:00Z' }, attributes: { measurements: { old_gc_rate: 0.02 } } }
        ] });
        if (workbench.state.evidenceItems.length !== 2 || workbench.state.activeEvidenceId !== 'ev-1') throw new Error('evidence selection failed');
        const first = workbench.__test.activeEvidence();
        if (first.run_id !== 'run-1' || first.plan_step_id !== 'step-1' || first.target_snapshot.pod_name !== 'orders-1') throw new Error('evidence provenance was lost');
        if (first.attributes.measurements.cpu_percent !== 46.8) throw new Error('factual attributes were lost');
        if (workbench.__test.stepRisk({ risk_level: 'critical' }) !== 'unknown') throw new Error('unknown risk was downgraded');
        workbench.__test.selectEvidence('ev-2');
        if (workbench.__test.activeEvidence().summary !== 'Old GC stayed flat') throw new Error('evidence selection did not change');
        '''
    )


def test_confirmation_flow_submits_only_persisted_action_id_and_empty_confirm_body():
    run_contract(
        r'''
        const fs = require('fs');
        const vm = require('vm');
        const calls = [];
        let runCount = 0;
        let confirmed = false;
        const scope = { scope_type: 'service', cluster_name: 'prod', namespace: 'orders', service_name: 'orders' };
        const plan = { steps: [{ action_id: 'action-confirm', plan_step_id: 'step-confirm', execution_source: 'tool_package', source_id: '12', risk_level: 'high', requires_confirmation: true, timeout_seconds: 60, evidence_expectation: ['thread_snapshot'], display: { name: 'Thread snapshot' } }] };
        const response = (json, text = '') => ({ ok: true, status: 200, json: async () => json, text: async () => text });
        global.window = { setTimeout: () => 0, clearTimeout: () => {}, location: { search: '', hash: '' } };
        global.document = { addEventListener: () => {}, getElementById: () => null };
        global.localStorage = { setItem: () => {}, getItem: () => null };
        global.fetch = async (url, options = {}) => {
          calls.push({ url, options });
          if (url === '/api/agent/sessions') return response({ session: { session_id: 'session-confirm', scope, problem: 'CPU high' }, analysis: { symptom: 'cpu' } });
          if (url.endsWith('/plan')) return response({ plan });
          if (url.endsWith('/run')) {
            runCount += 1;
            return response({ success: true, run: { session_id: 'session-confirm', state: confirmed ? 'completed' : 'need_confirmation', run_id: 'run-confirm' } });
          }
          if (url.includes('/events?')) return response({});
          if (url.endsWith('/reports')) return response({ status: 'not_generated', reports: [] });
          if (url.endsWith('/evidence')) return response({ evidence_items: confirmed ? [{ evidence_id: 'ev-confirm', evidence_type: 'task_run', source: 'task_center', source_ref: 'run-confirm', summary: 'confirmed execution', run_id: 'run-confirm', plan_step_id: 'step-confirm', action_id: 'action-confirm', target_snapshot: { pod_name: 'orders-1' }, time_range: { start: '2026-07-22T03:00:00Z', end: '2026-07-22T03:00:02Z' }, attributes: { status: 'success' } }] : [] });
          if (url.endsWith('/execute')) return response({ success: true, event: { sequence_no: 1, type: 'need_confirmation', action_id: 'action-confirm', payload: { reason: 'high risk' } } });
          if (url.endsWith('/actions/action-confirm/confirm')) {
            confirmed = true;
            return response({ success: true, event: { sequence_no: 2, type: 'evidence', action_id: 'action-confirm', run_id: 'run-confirm', payload: { run_id: 'run-confirm' } } });
          }
          throw new Error('unexpected request ' + url);
        };
        vm.runInThisContext(fs.readFileSync('static/js/components/agent-chat.js', 'utf8'));
        const workbench = window.DiagnosisAgentWorkbench;
        (async () => {
          workbench.__test.reset({ scope: { scope_type: 'service', cluster_name: 'prod', namespace: 'orders', service_name: 'orders' } });
          await workbench.__test.start('CPU high');
          await workbench.__test.execute('action-confirm');
          if (!workbench.state.events.some(event => event.type === 'need_confirmation')) throw new Error('need_confirmation was not retained');
          await workbench.__test.confirm('action-confirm');
          const execute = calls.find(call => call.url.endsWith('/api/agent/sessions/session-confirm/execute'));
          const confirm = calls.find(call => call.url.endsWith('/api/agent/sessions/session-confirm/actions/action-confirm/confirm'));
          if (!execute || execute.options.body !== JSON.stringify({ action_id: 'action-confirm' })) throw new Error('execute sent client action fields');
          if (!confirm || confirm.options.body !== undefined) throw new Error('confirm request sent a body');
          if (workbench.state.evidenceItems[0].evidence_id !== 'ev-confirm') throw new Error('confirmed execution evidence was not refreshed');
        })().catch(error => { console.error(error); process.exit(1); });
        '''
    )


def test_latest_terminal_action_event_clears_confirmation_and_report_generation_requires_evidence():
    run_contract(
        r'''
        const fs = require('fs');
        const vm = require('vm');
        let fetchCount = 0;
        global.window = { setTimeout: () => 0, clearTimeout: () => {}, location: { search: '', hash: '' } };
        global.document = { addEventListener: () => {}, getElementById: () => null };
        global.localStorage = { setItem: () => {}, getItem: () => null, removeItem: () => null };
        global.fetch = async () => { fetchCount += 1; return { ok: true, status: 200, json: async () => ({}) }; };
        vm.runInThisContext(fs.readFileSync('static/js/components/agent-chat.js', 'utf8'));
        const workbench = window.DiagnosisAgentWorkbench;
        workbench.__test.reset({ scope: { scope_type: 'service', cluster_name: 'prod', namespace: 'orders', service_name: 'orders' } });
        workbench.state.sessionId = 'session-1';
        workbench.__test.addEvent({ sequence_no: 1, type: 'need_confirmation', action_id: 'action-1', payload: { reason: 'review' } });
        if (!workbench.__test.pendingConfirmation('action-1')) throw new Error('pending confirmation missing');
        workbench.__test.addEvent({ sequence_no: 2, type: 'evidence', action_id: 'action-1', run_id: 'run-1', payload: { run_id: 'run-1' } });
        workbench.__test.addEvent({ sequence_no: 1, type: 'need_confirmation', action_id: 'action-1', payload: { reason: 'late old frame' } });
        if (workbench.__test.pendingConfirmation('action-1')) throw new Error('terminal evidence did not clear confirmation');
        (async () => {
          await workbench.__test.generate(false);
          if (fetchCount !== 0 || !workbench.state.error.includes('Evidence')) throw new Error('report generation was not guarded');
        })().catch(error => { console.error(error); process.exit(1); });
        '''
    )


def test_stale_report_and_restore_responses_cannot_overwrite_new_scope():
    run_contract(
        r'''
        const fs = require('fs');
        const vm = require('vm');
        const resolvers = [];
        global.window = { setTimeout: () => 0, clearTimeout: () => {}, location: { search: '', hash: '' } };
        global.document = { addEventListener: () => {}, getElementById: () => null };
        global.localStorage = { setItem: () => {}, getItem: () => 'old-session', removeItem: () => null };
        global.fetch = (url) => new Promise(resolve => resolvers.push({ url, resolve }));
        vm.runInThisContext(fs.readFileSync('static/js/components/agent-chat.js', 'utf8'));
        const workbench = window.DiagnosisAgentWorkbench;
        workbench.__test.reset({ scope: { scope_type: 'service', cluster_name: 'prod', namespace: 'old', service_name: 'old-service' } });
        workbench.state.sessionId = 'old-session'; workbench.state.stableScope = true;
        const reportPromise = workbench.__test.selectReport('remote-report');
        workbench.__test.reset({ scope: { scope_type: 'service', cluster_name: 'prod', namespace: 'new', service_name: 'new-service' } });
        resolvers.shift().resolve({ ok: true, status: 200, json: async () => ({ report: { report_id: 'remote-report', status: 'generated', report_json: '{"facts":["old"]}' } }) });
        (async () => {
          await reportPromise;
          if (workbench.state.activeReport !== null || workbench.state.scope.service_name !== 'new-service') throw new Error('stale report overwrote new scope');
          const restorePromise = workbench.__test.restore();
          workbench.__test.reset({ scope: { scope_type: 'service', cluster_name: 'prod', namespace: 'latest', service_name: 'latest-service' } });
          resolvers.shift().resolve({ ok: true, status: 200, json: async () => ({ sessions: [{ session_id: 'old-session', scope: { scope_type: 'service', cluster_name: 'prod', namespace: 'old', service_name: 'old-service' } }] }) });
          await restorePromise;
          if (workbench.state.sessionId !== null || workbench.state.scope.service_name !== 'latest-service') throw new Error('stale restore overwrote new scope');
        })().catch(error => { console.error(error); process.exit(1); });
        '''
    )


def test_retry_uses_new_attempt_and_ignores_old_attempt_failures():
    run_contract(
        r'''
        const fs = require('fs');
        const vm = require('vm');
        const calls = [];
        global.window = { setTimeout: () => 0, clearTimeout: () => {}, location: { search: '', hash: '' } };
        global.document = { addEventListener: () => {}, getElementById: () => null };
        global.localStorage = { setItem: () => {}, getItem: () => null };
        global.fetch = async (url, options = {}) => {
          calls.push({url, body: options.body});
          return {ok:true, status:200, json:async()=>({reports:[], evidence_items:[]}), text:async()=>''};
        };
        vm.runInThisContext(fs.readFileSync('static/js/components/agent-chat.js', 'utf8'));
        const workbench = window.DiagnosisAgentWorkbench;
        const api = workbench.__test;
        api.reset({scope:{scope_type:'pod', cluster_name:'prod', namespace:'orders', pod_name:'orders-1'}});
        workbench.state.sessionId = 'session-1';
        api.applyPlanResponse({
          plan:{plan_id:'plan-1', version:1, steps:[{action_id:'cpu', plan_step_id:'step-1'}]},
          execution_events:[
            {sequence_no:4, action_id:'cpu', type:'failed', run_id:'old-run', status:'failed', payload:{plan_id:'plan-1',attempt:1, reason:'offline'}},
            {sequence_no:5, action_id:'cpu', type:'action_retry', status:'pending', payload:{plan_id:'plan-1',attempt:2}},
            {sequence_no:6, action_id:'cpu', type:'tool_start', status:'running', payload:{attempt:2}},
            {sequence_no:1, action_id:'cpu', type:'failed', status:'failed', payload:{attempt:1}}
          ]
        });
        if (api.actionStatus('cpu').run_id) throw new Error('failed run leaked into retry');
        if (api.actionStatus('cpu').state !== 'running' || api.actionStatus('cpu').attempt !== 2) throw new Error('new attempt did not supersede terminal attempt');
        api.applyPlanResponse({plan:workbench.state.plan, execution_events:[
          {sequence_no:7, action_id:'cpu', type:'evidence', status:'success', payload:{attempt:2}},
          {sequence_no:8, action_id:'cpu', type:'failed', status:'failed', payload:{attempt:1}}
        ]});
        if (api.actionStatus('cpu').state !== 'terminal' || api.actionStatus('cpu').attempt !== 2 || api.actionStatus('cpu').outcome !== 'success') throw new Error('old attempt failure overwrote new attempt success');
        calls.length = 0;
        api.addEvent({sequence_no:9,action_id:'cpu',type:'failed',status:'failed',payload:{plan_id:'plan-1',attempt:3}});
        const selected = workbench.state.plan.steps[0];
        api.retryStep(selected,4);
        if (calls.length) throw new Error('stale retry submitted');
        api.retryStep(selected,9).then(() => {
          const runCalls = calls.filter(call => call.url === '/api/agent/sessions/session-1/run');
          if (runCalls.length !== 1 || runCalls[0].body !== JSON.stringify({trigger:'retry_failed',retry_sequence:9})) throw new Error('retry did not claim a new governed attempt: ' + JSON.stringify(calls));
          if (calls.some(call => call.url.endsWith('/execute'))) throw new Error('retry bypassed retry_failed orchestration');
        }).catch(error => { console.error(error); process.exit(1); });
        '''
    )


def test_gap_priority_uses_only_successful_current_run_and_keeps_sampling_last():
    run_contract(
        r'''
        const assert = require('node:assert/strict');
        global.window = {location:{search:'', hash:''}};
        global.document = {addEventListener(){}, getElementById:()=>null};
        global.localStorage = {getItem:()=>null,setItem(){},removeItem(){}};
        require('./static/js/components/agent-chat.js');
        const {state, __test:api} = window.DiagnosisAgentWorkbench;
        state.sessionId = 's';
        const anchor = {session_id:'s',plan_id:'p'};
        const types = ['cpu_profile','jvm_overview','gc_summary','thread_stacks','top_cpu_threads'];
        const steps = types.map(type=>({plan_step_id:type,action_id:type,evidence_expectation:[type],
          risk_level:type==='cpu_profile'?'medium':'low',requires_confirmation:type==='cpu_profile'}));
        api.applyPlanResponse({plan:{...anchor,steps}});
        api.applyReports({reports:[{...anchor,status:'generated',version:1,report_id:'r',missing_evidence:types}]});
        const guide = type=>api.gapGuide(state.activeReport,type);
        const priority = type=>guide(type).priority;
        const facts = (type,attributes)=>({...anchor,action_id:type,plan_step_id:type,run_id:'run',
          evidence_type:type,evidence_id:type,status:'success',attributes});
        const top = facts('top_cpu_threads',{headline_top_thread_name:'pool-1',headline_top_thread_cpu_percent:62});
        const set = (...items)=>api.applyEvidence({...anchor,evidence_items:items,
          collection_review:{plan_id:'p',pending:types.map(type=>({
            evidence_type:type,action_id:type,priority: type==='gc_summary'?1:2,
            source_evidence_id:'top_cpu_threads',reason:type==='gc_summary'?'gc_worker_busy':type==='thread_stacks'?'busy_thread':'plan_order'
          }))}});
        assert.ok(priority('jvm_overview') < priority('cpu_profile'));
        set(top);
        state.collectionReview.pending.find(i=>i.action_id==='gc_summary').reason='plan_order';
        assert.ok(priority('thread_stacks') < priority('jvm_overview'));
        assert.equal(priority('top_cpu_threads'),null);
        assert.equal(typeof guide('top_cpu_threads').inspect,'function');
        top.attributes.headline_top_thread_name = 'G1 Conc#0';
        set(top);
        assert.ok(priority('gc_summary') < priority('thread_stacks'));
        set(top,facts('gc_summary',{headline_deadlock_count:1}));
        Object.assign(state.collectionReview.pending.find(i=>i.action_id==='thread_stacks'),
          {reason:'deadlock_observed',source_evidence_id:'gc_summary',priority:0});
        assert.match(guide('thread_stacks').reason,/死锁/);
        for (const mismatch of [{status:'failed'},{session_id:'other'},{plan_id:'other'},
          {plan_step_id:'other'},{action_id:'other'},{run_id:''}]) {
          set({...top,...mismatch});
          assert.equal(guide('top_cpu_threads').inspect,null);
          assert.ok(priority('jvm_overview') < priority('gc_summary'));
        }
        state.runtimeTarget = {pod_uid:'new-pod'};
        set({...top,target_snapshot:{pod_uid:'old-pod'}});
        assert.equal(guide('top_cpu_threads').inspect,null);
        set({...top,target_snapshot:{pod_uid:'new-pod'}});
        assert.equal(typeof guide('top_cpu_threads').inspect,'function');
        state.actionStates.top_cpu_threads = {run_id:'new',state:'running'};
        assert.equal(guide('top_cpu_threads').inspect,null);
        assert.equal(priority('top_cpu_threads'),null);
        assert.ok(priority('jvm_overview') < priority('gc_summary'));
        state.actionStates.top_cpu_threads = {run_id:'new',state:'terminal',outcome:'failed'};
        assert.match(guide('top_cpu_threads').reason,/失败原因/);
        assert.equal(guide('top_cpu_threads').inspect,null);
        steps[1].execution_state = 'blocked';
        assert.equal(priority('jvm_overview'),null);
        '''
    )


def test_timeline_explains_decisions_without_borrowing_another_report_or_action():
    run_contract(
        r"""
        const assert=require('node:assert/strict');
        global.window={location:{search:'',hash:''}};
        global.document={addEventListener(){},getElementById:()=>null};
        require('./static/js/components/diagnosis-metrics.js');
        require('./static/js/components/agent-chat.js');
        const {state,__test:api}=window.DiagnosisAgentWorkbench;
        const entry=(type,payload,status='completed')=>api.timelineEntry({type,payload,status});
        state.sessionId='s';
        const report={report_id:'r',version:2};
        state.reports=[{...report,session_id:'s',status:'generated',root_causes:[{text:'疑似锁竞争'}]}];
        assert.match(entry('report',report).text,/疑似锁竞争/);
        assert.doesNotMatch(entry('report',{...report,version:3}).text,/疑似锁竞争/);
        assert.doesNotMatch(entry('report',report,'failed').text,/疑似锁竞争/);
        state.sessionId='other';
        assert.doesNotMatch(entry('report',report).text,/疑似锁竞争/);
        const retry=entry('action_retry',{retry_of_sequence_no:4,attempt:2,collection_decision:{
          reason:'deadlock_observed',source_evidence_id:'ev-1',evidence_type:'thread_stacks'}});
        assert.deepEqual(retry.refs,['ev-1']);
        assert.match(retry.text,/线程堆栈.*重试 #4.*死锁/);
        const failed=entry('evidence',{evidence_items:[{status:'failed',evidence_type:'gc_summary'}]});
        assert.ok(failed.failed);
        assert.match(failed.title,/采集异常/);
        const snapshot={source:'anomaly_detector',governed:false,run_id:'',evidence_type:'pod_snapshot',
          attributes:{status:{phase:'Running'}}};
        const observed=entry('evidence',{evidence_items:[snapshot]});
        assert.equal(observed.failed,false);
        assert.match(observed.text,/Pod 快照 · 告警现场 · Running/);
        assert.equal(entry('evidence',{evidence_items:[{...snapshot,status:'failed'}]}).failed,true);
        assert.equal(entry('evidence',{evidence_items:[{...snapshot,governed:true}]}).failed,true);
        assert.equal(entry('evidence',{evidence_items:[snapshot]},'failed').failed,true);
        assert.match(entry('correlation',{supported_hypotheses:['gc_cpu_pressure'],
          contradicted_hypotheses:['cpu_throttling']}).text,/GC 压力.*反证.*CPU 限流/);
        const result=entry('incident_verification',{outcome:'recovered',change_ref:'OPS-6',
          assessment:{outcome:'partially_recovered',reasons:['signal_persists']}});
        assert.match(result.text,/部分恢复.*OPS-6.*原异常/);
        assert.match(entry('incident_cause',{cause:'gc_cpu_pressure',change_ref:'OPS-6'}).text,/GC 压力.*OPS-6/);
        assert.equal(entry('service_verification',{outcome:'relapsed'}).failed,true);
        """
    )


def test_review_loads_all_event_pages_without_resuming_and_rejects_stale_gap_links():
    run_contract(
        r'''
        const assert = require('node:assert/strict');
        const session = {session_id:'s', status:'executing', scope:{scope_type:'pod',
          cluster_name:'qa', namespace:'orders', pod_name:'orders-1', pod_uid:'instance-a'}};
        const step = {plan_step_id:'cpu.profiler', action_id:'a', params:{duration:30},
          risk_level:'medium', requires_confirmation:true, evidence_expectation:['cpu_profile']};
        const plan = {session_id:'s', plan_id:'p', steps:[step]};
        const report = {session_id:'s', plan_id:'p', status:'generated', version:2, report_id:'r'};
        const pages = [];
        let timers = 0, writes = 0;
        global.window = {setTimeout:()=>++timers, clearTimeout(){}, location:{search:'',hash:''}};
        global.document = {addEventListener(){}, getElementById:()=>null};
        global.localStorage = {setItem(){},getItem:()=>null,removeItem(){}};
        global.fetch = async (url, opts={}) => {
          if ((opts.method || 'GET') !== 'GET') writes++;
          let data = {sessions:[session],reports:[report],evidence_items:[]};
          let events = [];
          if (url.includes('/events?')) {
            const after = Number(url.split('after_sequence=')[1]);
            pages.push(after);
            events = after === 0 ? Array.from({length:200}, (_,i)=>({sequence_no:i+1,type:'message',payload:{}}))
              : [{sequence_no:201,type:'plan',status:'completed',payload:{plan}}];
          }
          return {ok:true,status:200,json:async()=>data,
            text:async()=>events.map(event=>'data: '+JSON.stringify(event)+'\n\n').join('')};
        };
        require('./static/js/components/agent-chat.js');
        const workbench = window.DiagnosisAgentWorkbench;
        const state = workbench.state;
        const guide = () => workbench.__test.gapGuide(state.activeReport, 'cpu_profile');
        (async()=>{
          await workbench.switchSession('s','r');
          assert.deepEqual(pages,[0,200]);
          assert.equal(state.activeTab,'report');
          assert.equal(state.scope.pod_uid,'instance-a');
          assert.match(guide().description,/采样 30 秒/);
          state.plan.steps.push(step);
          assert.equal(guide(),null);
          state.plan.steps.pop();
          state.plan.session_id = 'other';
          assert.equal(guide(),null);
          await workbench.switchSession('s','old');
          assert.match(state.error,/报告版本/);
          assert.equal(guide(),null);
          assert.equal(timers,0);
          assert.equal(writes,0);
        })().catch(err=>{ console.error(err); process.exitCode=1; });
        '''
    )


def test_restore_resumes_automatic_runs_without_advancing_hitl_or_terminal_sessions():
    run_contract(
        r'''
        const fs = require('fs');
        const vm = require('vm');
        const calls = [];
        let session;
        let runState;
        global.window = { setTimeout: () => 0, clearTimeout: () => {}, location: { search: '', hash: '' } };
        global.document = { addEventListener: () => {}, getElementById: () => null };
        global.localStorage = { setItem: () => {}, getItem: key => key === 'diagnosis_agent_session_id' && session ? session.session_id : null, removeItem: () => {} };
        global.fetch = async (url, options = {}) => {
          calls.push({url, body:options.body});
          let data = {reports:[], evidence_items:[]};
          if (url === '/api/agent/sessions?limit=200') data = {sessions:[session]};
          if (url.endsWith('/run')) data = {run:{session_id:session.session_id, state:runState}, plan:null, execution_events:[]};
          return {ok:true, status:200, json:async()=>data, text:async()=>''};
        };
        vm.runInThisContext(fs.readFileSync('static/js/components/agent-chat.js', 'utf8'));
        const api = window.DiagnosisAgentWorkbench.__test;
        (async () => {
          for (runState of ['planning','executing','waiting_run','reporting']) {
            calls.length = 0;
            api.reset({});
            session = {session_id:'session-1', status:runState, problem:'恢复中', scope:{scope_type:'pod', cluster_name:'prod', namespace:'orders', pod_name:'orders-1'}};
            await api.restore();
            const runs = calls.filter(call => call.url === '/api/agent/sessions/session-1/run');
            if (runs.length !== 1 || runs[0].body !== JSON.stringify({trigger:'resume'})) throw new Error(runState + ' did not resume: ' + JSON.stringify(calls));
          }
          for (runState of ['need_confirmation','need_action','completed','completed_with_gaps','failed','invalidated']) {
            calls.length = 0;
            api.reset({});
            session = {session_id:'session-1', status:runState, problem:'恢复中', scope:{scope_type:'pod', cluster_name:'prod', namespace:'orders', pod_name:'orders-1'}};
            await api.restore();
            if (calls.some(call => call.url.endsWith('/run'))) throw new Error(runState + ' was advanced without authorization');
          }
        })().catch(error => { console.error(error); process.exit(1); });
        '''
    )


def test_session_workspace_lists_server_sessions_and_recovers_saved_session_without_stale_overwrite():
    run_contract(
        r'''
        const fs = require('fs');
        const vm = require('vm');
        const requests = [];
        const storage = { diagnosis_agent_session_id: 'session-b' };
        global.window = { setTimeout: () => 0, clearTimeout: () => {}, location: { search: '', hash: '' } };
        global.document = { addEventListener: () => {}, getElementById: () => null };
        global.localStorage = { setItem: (key, value) => { storage[key] = String(value); }, getItem: key => storage[key] || null, removeItem: key => { delete storage[key]; } };
        global.fetch = url => new Promise(resolve => requests.push({ url, resolve }));
        vm.runInThisContext(fs.readFileSync('static/js/components/agent-chat.js', 'utf8'));
        const workbench = window.DiagnosisAgentWorkbench;
        const oldList = workbench.__test.loadSessions();
        const newList = workbench.__test.loadSessions();
        requests.shift().resolve({ ok: true, status: 200, json: async () => ({ sessions: [{ session_id: 'stale-session', scope: { scope_type: 'service', cluster_name: 'prod', namespace: 'old', service_name: 'old' } }] }) });
        requests.shift().resolve({ ok: true, status: 200, json: async () => ({ sessions: [{ session_id: 'session-b', problem: 'Memory grows', status: 'active', updated_at: '2026-07-22T10:00:00', scope: { scope_type: 'service', cluster_name: 'prod', namespace: 'orders', service_name: 'orders' } }, { session_id: 'corrupt-session', scope_corrupt: true, problem: 'bad data' }] }) });
        (async () => {
          await Promise.all([oldList, newList]);
          if (workbench.state.sessions.length !== 2 || workbench.state.sessions[0].session_id !== 'session-b') throw new Error('newer server session list was not retained in server order');
          const restore = workbench.__test.restore();
          requests.shift().resolve({ ok: true, status: 200, json: async () => ({ sessions: [{ session_id: 'session-b', problem: 'Memory grows', status: 'active', scope: { scope_type: 'service', cluster_name: 'prod', namespace: 'orders', service_name: 'orders' } }, { session_id: 'corrupt-session', scope_corrupt: true, problem: 'bad data' }] }) });
          await new Promise(resolve => setImmediate(resolve));
          requests.shift().resolve({ ok: true, status: 200, text: async () => '' });
          requests.shift().resolve({ ok: true, status: 200, json: async () => ({ reports: [] }) });
          requests.shift().resolve({ ok: true, status: 200, json: async () => ({ evidence_items: [] }) });
          await restore;
          if (workbench.state.sessionId !== 'session-b' || workbench.state.lastSequence !== 0) throw new Error('saved session was not recovered from the loaded list');
          if (workbench.__test.sessionSelectable(workbench.state.sessions[1])) throw new Error('corrupt session was selectable');
          workbench.__test.newDiagnosis({});
          storage.diagnosis_agent_session_id = 'corrupt-session';
          const corruptRestore = workbench.__test.restore();
          requests.shift().resolve({ ok: true, status: 200, json: async () => ({ sessions: [{ session_id: 'session-b', problem: 'Memory grows', scope: { scope_type: 'service', cluster_name: 'prod', namespace: 'orders', service_name: 'orders' } }, { session_id: 'corrupt-session', scope_corrupt: true, problem: 'bad data' }] }) });
          await corruptRestore;
          if (storage.diagnosis_agent_session_id !== undefined) throw new Error('unselectable saved session was not cleared from local storage');
          if (workbench.state.sessions.length !== 2 || !workbench.state.sessionsError) throw new Error('corrupt saved session did not retain the list and show a local recovery error');
        })().catch(error => { console.error(error); process.exit(1); });
        '''
    )


def test_session_workspace_switches_safely_and_deletes_with_token_guard():
    run_contract(
        r'''
        const fs = require('fs');
        const vm = require('vm');
        const requests = [];
        const scheduled = [];
        const storage = { diagnosis_agent_session_id: 'session-a' };
        global.window = { setTimeout: callback => { scheduled.push(callback); return scheduled.length; }, clearTimeout: () => {}, location: { search: '', hash: '' } };
        global.document = { addEventListener: () => {}, getElementById: () => null };
        global.localStorage = { setItem: (key, value) => { storage[key] = String(value); }, getItem: key => storage[key] || null, removeItem: key => { delete storage[key]; } };
        global.fetch = (url, options) => new Promise((resolve, reject) => requests.push({ url, options: options || {}, resolve, reject }));
        vm.runInThisContext(fs.readFileSync('static/js/components/agent-chat.js', 'utf8'));
        const workbench = window.DiagnosisAgentWorkbench;
        if (workbench.state.sessionsCollapsed !== false) throw new Error('session sidebar should be expanded initially');
        const response = data => ({ ok: true, status: 200, json: async () => data, text: async () => data });
        const byUrl = suffix => {
          const index = requests.findIndex(request => request.url.endsWith(suffix));
          if (index < 0) throw new Error('missing request: ' + suffix);
          return requests.splice(index, 1)[0];
        };
        const sessionA = { session_id: 'session-a', scope: { scope_type: 'service', cluster_name: 'prod', namespace: 'a', service_name: 'a' } };
        const sessionB = { session_id: 'session-b', problem: 'CPU high', scope: { scope_type: 'service', cluster_name: 'prod', namespace: 'b', service_name: 'b' } };
        const sessionC = { session_id: 'session-c', problem: 'Memory high', scope: { scope_type: 'service', cluster_name: 'prod', namespace: 'c', service_name: 'c' } };
        workbench.__test.reset({ scope: sessionA.scope });
        workbench.__test.applySession(sessionA);
        workbench.state.sessions = [sessionA, sessionB, sessionC];
        workbench.state.events = [{ sequence_no: 9, type: 'analysis', payload: { stale: true } }];
        workbench.state.lastSequence = 9;
        (async () => {
          const switchingB = workbench.__test.switchSession('session-b');
          const operationB = workbench.state.operationToken;
          const switchingC = workbench.__test.switchSession('session-c');
          if (workbench.state.switchingSessionId !== 'session-c' || workbench.state.sessionId !== 'session-c' || workbench.state.operationToken <= operationB) throw new Error('rapid B to C selection did not apply the latest session immediately');
          byUrl('/session-b/events?after_sequence=0').resolve({ ok: true, status: 200, text: async () => 'data: {"sequence_no":1,"type":"analysis","payload":{"old":true}}\n\n' });
          byUrl('/session-b/reports').resolve(response({ reports: [{ report_id: 'old-report', status: 'generated' }] }));
          byUrl('/session-b/evidence').resolve(response({ evidence_items: [{ evidence_id: 'old-evidence', summary: 'old', target_snapshot: {}, attributes: {} }] }));
          byUrl('/session-c/events?after_sequence=0').resolve({ ok: true, status: 200, text: async () => 'data: {"sequence_no":1,"type":"analysis","payload":{"current":true}}\n\n' });
          byUrl('/session-c/reports').resolve(response({ reports: [{ report_id: 'current-report', status: 'generated' }] }));
          byUrl('/session-c/evidence').resolve(response({ evidence_items: [{ evidence_id: 'current-evidence', summary: 'current', target_snapshot: {}, attributes: {} }] }));
          await Promise.all([switchingB, switchingC]);
          if (workbench.state.sessionId !== 'session-c' || !workbench.state.events[0].payload.current || workbench.state.reports[0].report_id !== 'current-report' || workbench.state.evidenceItems[0].evidence_id !== 'current-evidence') throw new Error('old B recovery data polluted the active C session');

          const stalePoll = scheduled.pop();
          stalePoll();
          const switchingBAgain = workbench.__test.switchSession('session-b');
          const oldEventPoll = byUrl('/session-c/events?after_sequence=1');
          const oldEvidencePoll = byUrl('/session-c/evidence');
          oldEventPoll.reject(new Error('old poll failure'));
          oldEvidencePoll.resolve(response({ evidence_items: [] }));
          await new Promise(resolve => setImmediate(resolve));
          if (workbench.state.error) throw new Error('old poll error wrote the current B session state');
          if (scheduled.length) throw new Error('old poll callback restarted a polling loop for another session');
          byUrl('/session-b/events?after_sequence=0').resolve({ ok: true, status: 200, text: async () => 'data: {"sequence_no":2,"type":"analysis","payload":{"restored":true}}\n\n' });
          byUrl('/session-b/reports').reject(new Error('reports unavailable'));
          byUrl('/session-b/evidence').resolve(response({ evidence_items: [] }));
          await switchingBAgain;
          if (workbench.state.sessionId !== 'session-b' || !workbench.state.events[0].payload.restored || !workbench.state.sessionsError.includes('报告') || !scheduled.length) throw new Error('partial recovery failure blocked current-session polling or omitted its local error');

          const deleting = workbench.__test.deleteSession('session-c');
          const deletion = byUrl('/session-c');
          if (deletion.options.method !== 'DELETE' || deletion.options.body !== undefined) throw new Error('session deletion sent an invalid request body');
          const switchA = workbench.__test.switchSession('session-a');
          byUrl('/session-a/events?after_sequence=0').resolve({ ok: true, status: 200, text: async () => '' });
          byUrl('/session-a/reports').resolve(response({ reports: [] }));
          byUrl('/session-a/evidence').resolve(response({ evidence_items: [] }));
          await switchA;
          deletion.resolve(response({ deleted: false }));
          await deleting;
          if (workbench.state.sessionId !== 'session-a' || storage.diagnosis_agent_session_id !== 'session-a') throw new Error('failed late deletion cleared the newly selected session');
          if (!workbench.state.sessions.some(item => item.session_id === 'session-c') || !workbench.state.sessionsError) throw new Error('deleted=false removed the session or hid the local deletion error');
        })().catch(error => { console.error(error); process.exit(1); });
        '''
    )


def test_session_workspace_reset_clears_pending_switch_and_unknown_status_is_not_active():
    run_contract(
        r'''
        const fs = require('fs');
        const vm = require('vm');
        const requests = [];
        class FakeNode {
          constructor(tag) { this.tagName = String(tag).toUpperCase(); this.children = []; this.attributes = {}; this.handlers = {}; this.className = ''; this.disabled = false; this._text = ''; }
          get textContent() { return this._text + this.children.map(child => child.textContent).join(''); }
          set textContent(value) { this._text = String(value); }
          appendChild(child) { this.children.push(child); return child; }
          setAttribute(name, value) { this.attributes[name] = String(value); }
          getAttribute(name) { return Object.prototype.hasOwnProperty.call(this.attributes, name) ? this.attributes[name] : null; }
          addEventListener(type, handler) { this.handlers[type] = handler; }
        }
        const walk = (node, predicate, found = []) => { if (predicate(node)) found.push(node); node.children.forEach(child => walk(child, predicate, found)); return found; };
        global.window = { setTimeout: () => 0, clearTimeout: () => {}, location: { search: '', hash: '' } };
        global.document = { addEventListener: () => {}, getElementById: () => null, createElement: tag => new FakeNode(tag) };
        global.localStorage = { setItem: () => {}, getItem: () => null, removeItem: () => {} };
        global.fetch = (url, options) => new Promise((resolve, reject) => requests.push({ url, options: options || {}, resolve, reject }));
        vm.runInThisContext(fs.readFileSync('static/js/components/agent-chat.js', 'utf8'));
        const workbench = window.DiagnosisAgentWorkbench;
        const response = data => ({ ok: true, status: 200, json: async () => data, text: async () => data });
        const take = suffix => {
          const index = requests.findIndex(request => request.url.endsWith(suffix));
          if (index < 0) throw new Error('missing request: ' + suffix);
          return requests.splice(index, 1)[0];
        };
        const sessionA = { session_id: 'session-a', scope: { scope_type: 'service', cluster_name: 'prod', namespace: 'a', service_name: 'a' } };
        const sessionB = { session_id: 'session-b', scope: { scope_type: 'service', cluster_name: 'prod', namespace: 'b', service_name: 'b' } };
        workbench.__test.reset({ scope: sessionA.scope });
        if (workbench.state.sessionsCollapsed !== false || workbench.state.sessionQuery !== '') throw new Error('reset did not keep the session sidebar expanded and the search cleared');
        workbench.__test.applySession(sessionA);
        workbench.state.sessions = [sessionA, sessionB];
        workbench.__test.requestDeleteSession('session-a');
        workbench.__test.reset({ scope: sessionA.scope });
        if (workbench.state.pendingDeleteSessionId !== null) throw new Error('reset did not clear pending session deletion');
        workbench.__test.applySession(sessionA);
        workbench.state.sessions = [sessionA, sessionB];
        (async () => {
          const successfulSwitch = workbench.__test.switchSession('session-b');
          workbench.state.evidenceTerminal = true;
          workbench.state.evidenceStatus = 'current_plan_invalid';
          workbench.state.evidenceMessage = 'old session is invalid';
          workbench.state.sessionsError = 'old session error';
          workbench.__test.newDiagnosis({});
          if (workbench.state.switchingSessionId !== null || workbench.state.sessionId !== null || workbench.state.sessionsCollapsed !== false) throw new Error('new diagnosis did not clear a pending session switch and keep the sidebar expanded');
          if (workbench.state.evidenceTerminal || workbench.state.evidenceStatus || workbench.state.evidenceMessage || workbench.state.sessionsError) throw new Error('new diagnosis retained stale session or evidence errors');
          take('/session-b/events?after_sequence=0').resolve({ ok: true, status: 200, text: async () => '' });
          take('/session-b/reports').resolve(response({ reports: [] }));
          take('/session-b/evidence').resolve(response({ evidence_items: [] }));
          await successfulSwitch;
          if (workbench.state.switchingSessionId !== null || workbench.state.sessionId !== null || workbench.state.sessionsError) throw new Error('stale successful switch wrote state after new diagnosis');

          const failedSwitch = workbench.__test.switchSession('session-b');
          workbench.__test.reset({});
          if (workbench.state.switchingSessionId !== null || workbench.state.sessionId !== null) throw new Error('reset did not clear a pending session switch immediately');
          take('/session-b/events?after_sequence=0').reject(new Error('old events failed'));
          take('/session-b/reports').reject(new Error('old reports failed'));
          take('/session-b/evidence').reject(new Error('old evidence failed'));
          await failedSwitch;
          if (workbench.state.switchingSessionId !== null || workbench.state.sessionId !== null || workbench.state.sessionsError) throw new Error('stale failed switch wrote state after reset');

          workbench.state.sessions = [{ session_id: 'unknown-status', problem: 'No server state', scope: sessionA.scope }];
          const sessions = new FakeNode('div');
          workbench.__test.renderSessions(sessions);
          const status = walk(sessions, node => String(node.className).includes('diagnosis-agent-status-pill'))[0];
          if (!status || status.textContent === 'active') throw new Error('UI displayed active when the server did not provide session status');
        })().catch(error => { console.error(error); process.exit(1); });
        '''
    )


def test_session_workspace_ui_contract_is_accessible_and_responsive():
    agent = (ROOT / "static/js/components/agent-chat.js").read_text(encoding="utf-8")
    css = (ROOT / "static/css/components/diagnosis.css").read_text(encoding="utf-8")

    assert "诊断会话" in agent
    assert "aria-expanded" in agent
    assert "aria-busy" in agent
    assert "aria-live" in agent
    assert "pendingDeleteSessionId" in agent
    assert ".diagnosis-agent-sessions" in css
    session_css = css[css.index(".diagnosis-agent-sessions"):]
    assert "min-inline-size: 44px" in session_css
    assert "min-block-size: 44px" in session_css
    assert ".diagnosis-agent-shell" in css
    assert "grid-template-columns: 268px minmax(0, 1fr)" in css
    assert ".diagnosis-agent-shell.is-collapsed" in css
    run_contract(
        r'''
        const fs = require('fs');
        const vm = require('vm');
        class FakeNode {
          constructor(tag) { this.tagName = String(tag).toUpperCase(); this.children = []; this.attributes = {}; this.handlers = {}; this.className = ''; this.disabled = false; this._text = ''; }
          get textContent() { return this._text + this.children.map(child => child.textContent).join(''); }
          set textContent(value) { this._text = String(value); }
          appendChild(child) { this.children.push(child); return child; }
          replaceChildren(...children) { this.children = children; this._text = ''; }
          setAttribute(name, value) { this.attributes[name] = String(value); }
          getAttribute(name) { return Object.prototype.hasOwnProperty.call(this.attributes, name) ? this.attributes[name] : null; }
          addEventListener(type, handler) { this.handlers[type] = handler; }
        }
        const walk = (node, predicate, found = []) => { if (predicate(node)) found.push(node); node.children.forEach(child => walk(child, predicate, found)); return found; };
        const RealDate = Date;
        const fixedNow = new RealDate(2026, 10, 26, 12, 0, 0);
        class FixedDate extends RealDate {
          constructor(...args) { super(...(args.length ? args : [fixedNow.getTime()])); }
          static now() { return fixedNow.getTime(); }
        }
        global.Date = FixedDate;
        const storage = { diagnosis_agent_session_id: 'session-a' };
        global.window = { setTimeout: () => 0, clearTimeout: () => {}, location: { search: '', hash: '' } };
        global.document = { addEventListener: () => {}, getElementById: () => null, createElement: tag => new FakeNode(tag) };
        global.localStorage = { setItem: (key, value) => { storage[key] = String(value); }, getItem: key => storage[key] || null, removeItem: key => { delete storage[key]; } };
        global.fetch = async () => ({ ok: true, status: 200, json: async () => ({}) });
        vm.runInThisContext(fs.readFileSync('static/js/components/agent-chat.js', 'utf8'));
        const workbench = window.DiagnosisAgentWorkbench;
        const sessionA = { session_id: 'session-a', problem: 'CPU high', scope: { scope_type: 'service', cluster_name: 'prod', namespace: 'a', service_name: 'a' } };
        const sessionB = { session_id: 'session-b', problem: 'Memory high', scope: { scope_type: 'service', cluster_name: 'prod', namespace: 'b', service_name: 'b' } };
        workbench.__test.reset({ scope: sessionA.scope });
        workbench.__test.applySession(sessionA);
        workbench.state.sessions = [sessionA, sessionB];
        const sessions = new FakeNode('div');
        workbench.__test.renderSessions(sessions);
        const collapse = walk(sessions, node => String(node.className).includes('diagnosis-agent-sessions-collapse'))[0];
        const expandedList = walk(sessions, node => node.id === 'diagnosis-agent-sessions-list')[0];
        if (!collapse || collapse.getAttribute('aria-expanded') !== 'true' || !expandedList || collapse.getAttribute('aria-controls') !== expandedList.id) throw new Error('session sidebar collapse button must target the always-rendered session list');
        const search = walk(sessions, node => String(node.className).includes('diagnosis-agent-sessions-search-input'))[0];
        if (!search || search.getAttribute('aria-label') !== '搜索历史会话' || search.getAttribute('type') !== 'search') throw new Error('session sidebar is missing an accessible search input');
        const groupLabels = walk(expandedList, node => String(node.className).includes('diagnosis-agent-sessions-group-label')).map(node => node.textContent);
        if (groupLabels.join('|') !== '更早') throw new Error('sessions without a parseable updated_at must fall into the 更早 group inside the expanded tier: ' + groupLabels.join('|'));
        const tierLabels = walk(expandedList, node => String(node.className).includes('diagnosis-agent-sessions-tier-toggle')).map(node => node.textContent);
        if (tierLabels.join('|') !== '当前目标1|同集群1') throw new Error('scope-aware sidebar must order tiers as 当前目标 then 同集群 with counts, hiding empty tiers: ' + tierLabels.join('|'));
        const tierNodes = walk(expandedList, node => String(node.className).split(/\s+/).includes('diagnosis-agent-sessions-tier'));
        const tierState = tierNodes.map(node => (String(node.className).includes('is-collapsed') ? '-' : '+') + node.getAttribute('aria-label'));
        if (tierState.join('|') !== '+当前目标|-同集群') throw new Error('当前目标 must be expanded while other tiers start collapsed: ' + tierState.join('|'));
        const countBadge = walk(sessions, node => String(node.className).includes('diagnosis-agent-count')).map(node => node.textContent).join('');
        if (countBadge !== '1/2') throw new Error('scope-aware count badge must read 当前/全部: ' + countBadge);
        const sameClusterToggle = walk(expandedList, node => String(node.className).includes('diagnosis-agent-sessions-tier-toggle') && node.textContent.startsWith('同集群'))[0];
        sameClusterToggle.handlers.click();
        const afterExpand = new FakeNode('div');
        workbench.__test.renderSessions(afterExpand);
        const afterLabels = walk(afterExpand, node => String(node.className).includes('diagnosis-agent-sessions-group-label')).map(node => node.textContent);
        if (afterLabels.join('|') !== '更早|更早') throw new Error('expanding a collapsed tier must reveal its date groups: ' + afterLabels.join('|'));
        const selectB = walk(afterExpand, node => node.tagName === 'BUTTON' && String(node.className).includes('diagnosis-agent-session-select') && node.textContent.includes('Memory high'))[0];
        const problemLabels = selectB && selectB.children.filter(child => String(child.className).includes('diagnosis-agent-session-problem'));
        if (!selectB || selectB.disabled || selectB._text || !problemLabels || problemLabels.length !== 1 || problemLabels[0].textContent !== 'Memory high' || selectB.getAttribute('aria-selected') !== null || selectB.getAttribute('aria-label') !== '切换诊断会话：Memory high') throw new Error('session selection button has duplicated text, invalid ARIA, or global deletion lock');

        workbench.state.sessionsCollapsed = true;
        const collapsedSessions = new FakeNode('div');
        workbench.__test.renderSessions(collapsedSessions);
        const collapsedToggle = walk(collapsedSessions, node => String(node.className).includes('diagnosis-agent-sessions-collapse'))[0];
        if (!collapsedToggle || collapsedToggle.getAttribute('aria-expanded') !== 'false' || walk(collapsedSessions, node => node.id === 'diagnosis-agent-sessions-list').length !== 1) throw new Error('collapsed sidebar must keep the list in the DOM for aria-controls and hide it with CSS only');
        workbench.state.sessionsCollapsed = false;

        const isoDaysAgo = days => {
          const value = new Date();
          value.setHours(12, 0, 0, 0);
          value.setDate(value.getDate() - days);
          return value.toISOString();
        };
        workbench.state.sessions = [
          { session_id: 'today', problem: 'today', scope: sessionA.scope, updated_at: isoDaysAgo(0) },
          { session_id: 'yesterday', problem: 'yesterday', scope: sessionA.scope, updated_at: isoDaysAgo(1) },
          { session_id: 'week', problem: 'this week', scope: sessionA.scope, updated_at: isoDaysAgo(3) },
          { session_id: 'last-week', problem: 'last week', scope: sessionA.scope, updated_at: isoDaysAgo(9) },
          { session_id: 'older', problem: 'older', scope: sessionA.scope, updated_at: isoDaysAgo(40) }
        ];
        const grouped = new FakeNode('div');
        workbench.__test.renderSessions(grouped);
        const groupedLabels = walk(grouped, node => String(node.className).includes('diagnosis-agent-sessions-group-label')).map(node => node.textContent);
        if (groupedLabels.join('|') !== '今天|昨天|本周|上周|更早') throw new Error('sessions are not grouped in 今天/昨天/本周/上周/更早 order: ' + groupedLabels.join('|'));
        workbench.state.sessionQuery = 'THIS week';
        const filtered = new FakeNode('div');
        workbench.__test.renderSessions(filtered);
        const filteredSelects = walk(filtered, node => String(node.className).includes('diagnosis-agent-session-select'));
        const filteredLabels = walk(filtered, node => String(node.className).includes('diagnosis-agent-sessions-group-label')).map(node => node.textContent);
        const countNode = walk(filtered, node => String(node.className).includes('diagnosis-agent-count'))[0];
        if (filteredSelects.length !== 1 || !filteredSelects[0].textContent.includes('this week') || filteredLabels.join('|') !== '本周' || !countNode || countNode.textContent !== '1/1') throw new Error('case-insensitive session search did not filter cards, groups, and the count together: ' + (countNode && countNode.textContent));
        workbench.state.sessionQuery = 'no-such-session';
        const empty = new FakeNode('div');
        workbench.__test.renderSessions(empty);
        if (!walk(empty, node => String(node.className).includes('diagnosis-agent-empty') && node.textContent.includes('no-such-session')).length) throw new Error('empty search result did not explain the unmatched query');
        workbench.state.sessionQuery = '';
        workbench.state.sessions = [sessionA, sessionB];

        const newSession = walk(sessions, node => String(node.className).includes('diagnosis-agent-session-new'))[0];
        newSession.handlers.click();
        if (storage.diagnosis_agent_session_id !== undefined) throw new Error('session-panel new diagnosis did not clear saved session');
        storage.diagnosis_agent_session_id = 'session-a';
        const scope = new FakeNode('div');
        workbench.__test.renderScope(scope);
        const scopeNew = walk(scope, node => node.tagName === 'BUTTON' && node.textContent === '新建诊断')[0];
        scopeNew.handlers.click();
        if (storage.diagnosis_agent_session_id !== undefined) throw new Error('scope new diagnosis did not clear saved session');
        if (workbench.state.scope.cluster_name !== 'prod' || workbench.state.scope.namespace !== 'a' || workbench.state.scope.service_name !== 'a') throw new Error('scope new diagnosis discarded the current diagnosis target');
        workbench.state.runtimeTarget = { source: 'connection_pool', status: 'resolved', pod_name: 'orders-1' };
        workbench.state.scope.runtime_target = workbench.state.runtimeTarget;
        const context = new FakeNode('div');
        workbench.__test.renderContextBanner(context);
        if (!context.textContent.includes('由连接池当前连接提供运行目标')) throw new Error('connection pool runtime target hint was not rendered');
        ''',
    )


def test_active_pages_only_mount_the_shared_agent_workbench():
    index = (ROOT / "static/index.html").read_text(encoding="utf-8")
    center = (ROOT / "static/diagnosis-center.html").read_text(encoding="utf-8")
    for content in (index, center):
        assert "dcAgentWorkbenchMount" in content
        assert "dcAgentPreviewAnalysis" not in content
        assert "dcAgentQuickAsk" not in content
        assert "dcChatInput" not in content
        assert "data-legacy-phase" not in content
    assert "ai-chat.js" not in index
    assert 'id="panel-ai"' not in index


def test_report_status_empty_context_and_memory_candidates_follow_backend_shapes():
    run_contract(
        r'''
        const fs = require('fs');
        const vm = require('vm');
        global.window = { setTimeout: () => 0, clearTimeout: () => {}, location: { search: '', hash: '' } };
        global.document = { addEventListener: () => {}, getElementById: () => null };
        global.localStorage = { setItem: () => {}, getItem: () => null };
        global.fetch = async () => ({ ok: true, status: 200, json: async () => ({ candidates: { path: 'CANDIDATES.md', candidate_ids: ['candidate-1'], candidates: [{ candidate_id: 'candidate-1', evidence_ids: ['evidence-1'], evidence_run_ids: ['run-1'], status: 'pending_review' }], appended: true } }) });
        vm.runInThisContext(fs.readFileSync('static/js/components/agent-chat.js', 'utf8'));
        const workbench = window.DiagnosisAgentWorkbench;
        workbench.__test.reset({ scope: { scope_type: 'service', cluster_name: 'prod', namespace: 'orders', service_name: 'orders' } });
        workbench.__test.applyReports({ status: { status: 'generated', report_id: 'report-1', version: 1 }, reports: [{ report_id: 'report-1', version: 1, status: 'generated', report_json: '{"facts":["authoritative"]}' }, { report_id: 'report-2', version: 2, status: 'generated', report_json: '{"facts":["newer"]}' }] });
        if (workbench.state.reportStatus !== 'generated' || workbench.state.activeReport.report_id !== 'report-1') throw new Error('status object or report_id authority failed');
        workbench.__test.applyReports({ status: { status: 'not_generated' }, reports: [] });
        if (workbench.state.reportStatus !== 'not_generated') throw new Error('empty reports produced a non-string status');
        workbench.state.sessionId = 'restored'; workbench.state.stableScope = true;
        workbench.open({});
        if (workbench.state.sessionId !== null || workbench.state.stableScope !== false || workbench.state.scope.cluster_name) throw new Error('empty drawer context retained a stable session or scope');
        if (workbench.__test.knowledgeRunIds({ evidence_run_ids_json: '["run-json"]' })[0] !== 'run-json') throw new Error('evidence_run_ids_json was not parsed');
        workbench.state.activeReport = { report_id: 'report-1', status: 'generated' };
        (async () => { await workbench.__test.memory(); const item = workbench.state.knowledge[0]; if (workbench.state.knowledge.length !== 1 || item.candidate_id !== 'candidate-1' || item.path !== 'CANDIDATES.md' || workbench.__test.knowledgeRunIds(item)[0] !== 'run-1') throw new Error('MemoryCandidate evidence_run_ids were not normalized'); })().catch(error => { console.error(error); process.exit(1); });
        '''
    )


def test_deleting_active_session_restores_current_focus_connection_context():
    run_contract(
        r'''
        const fs = require('fs');
        const vm = require('vm');
        const requests = [];
        const focusContext = {
          scope: {
            scope_type: 'pod',
            cluster_name: 'prod',
            namespace: 'orders',
            pod_name: 'orders-current',
            container_name: 'app',
            runtime_target: { connection_id: 'conn-current', container_name: 'app' }
          }
        };
        global.window = {
          setTimeout: () => 0,
          clearTimeout: () => {},
          location: { search: '', hash: '' },
          ConnectionWorkspace: { getDiagnosisContext: () => focusContext }
        };
        global.ConnectionWorkspace = global.window.ConnectionWorkspace;
        global.document = { addEventListener: () => {}, getElementById: () => null };
        global.localStorage = { setItem: () => {}, getItem: () => null, removeItem: () => {} };
        global.fetch = (url, options) => new Promise(resolve => requests.push({ url, options: options || {}, resolve }));
        vm.runInThisContext(fs.readFileSync('static/js/components/agent-chat.js', 'utf8'));
        const workbench = window.DiagnosisAgentWorkbench;
        const oldScope = { scope_type: 'pod', cluster_name: 'prod', namespace: 'orders', pod_name: 'orders-old', container_name: 'app', runtime_target: { connection_id: 'conn-old', container_name: 'app' } };
        workbench.__test.reset({ scope: oldScope });
        workbench.__test.applySession({ session_id: 'session-old', scope: oldScope });
        workbench.state.sessions = [{ session_id: 'session-old', scope: oldScope }];
        (async () => {
          const deleting = workbench.__test.deleteSession('session-old');
          requests.shift().resolve({ ok: true, status: 200, json: async () => ({ deleted: true }) });
          await deleting;
          if (workbench.state.sessionId !== null || workbench.state.scope.pod_name !== 'orders-current' || workbench.state.runtimeTarget.connection_id !== 'conn-current') throw new Error('active deletion did not restore focused connection context');
        })().catch(error => { console.error(error); process.exit(1); });
        '''
    )


def test_page_shell_direct_and_toggle_openings_use_current_connection_context_or_clear_it():
    run_contract(
        r'''
        const fs = require('fs');
        const vm = require('vm');
        class FakeNode {
          constructor(tag) { this.tagName = String(tag).toUpperCase(); this.children = []; this.attributes = {}; this.hidden = false; this.inert = false; this.handlers = {}; this.parentNode = null; }
          append(...nodes) { nodes.forEach(node => this.appendChild(node)); }
          appendChild(node) { node.parentNode = this; this.children.push(node); return node; }
          setAttribute(name, value) { this.attributes[name] = String(value); }
          getAttribute(name) { return Object.prototype.hasOwnProperty.call(this.attributes, name) ? this.attributes[name] : null; }
          removeAttribute(name) { delete this.attributes[name]; }
          addEventListener(type, handler) { this.handlers[type] = handler; }
          contains(node) { return node === this || this.children.some(child => child.contains && child.contains(node)); }
          focus() {}
        }
        const body = new FakeNode('body');
        const listeners = {};
        const findById = (node, id) => node.id === id ? node : node.children.reduce((found, child) => found || findById(child, id), null);
        global.document = {
          readyState: 'complete',
          body,
          activeElement: null,
          createElement: tag => new FakeNode(tag),
          getElementById: id => findById(body, id),
          querySelector: () => body,
          querySelectorAll: () => [],
          addEventListener: (type, handler) => { listeners[type] = handler; },
          removeEventListener: () => {},
        };
        const contexts = [];
        let focusContext = { scope: { scope_type: 'pod', cluster_name: 'prod', namespace: 'orders', pod_name: 'pod-a', runtime_target: { connection_id: 'conn-a' } } };
        global.window = {
          ConnectionWorkspace: { getDiagnosisContext: () => focusContext },
          DiagnosisAgentWorkbench: { open: context => contexts.push(context) },
          renderDiagnosisAgentWorkbench: () => {},
        };
        global.ConnectionWorkspace = global.window.ConnectionWorkspace;
        vm.runInThisContext(fs.readFileSync('static/js/components/page-shell.js', 'utf8'));
        window.pageShell.openDiagnosisDrawer();
        window.pageShell.closeDiagnosisDrawer();
        focusContext = { scope: { scope_type: 'pod', cluster_name: 'prod', namespace: 'orders', pod_name: 'pod-b', runtime_target: { connection_id: 'conn-b' } } };
        window.pageShell.toggleAIDrawer();
        window.pageShell.closeDiagnosisDrawer();
        focusContext = null;
        window.pageShell.toggleAIDrawer();
        if (contexts.length !== 3 || contexts[0].scope.runtime_target.connection_id !== 'conn-a' || contexts[1].scope.runtime_target.connection_id !== 'conn-b' || Object.keys(contexts[2]).length !== 0) throw new Error('drawer openings did not inherit or clear connection context');
        '''
    )


def test_scope_report_and_drawer_contracts_are_implemented_without_legacy_fallbacks():
    agent = (ROOT / "static/js/components/agent-chat.js").read_text(encoding="utf-8")
    report = (ROOT / "static/js/components/diagnosis-report.js").read_text(encoding="utf-8")
    shell = (ROOT / "static/js/components/page-shell.js").read_text(encoding="utf-8")
    assert "workload_kind" in agent
    assert "sequence_no" in agent and "parseSse" in agent
    assert "report_id" in agent
    assert "pending_review" in agent
    assert "onEvidenceSelect" in report
    assert "inert" in shell and "focusin" in shell
    assert "diagnosis-agent-fab" in shell
    assert "diagnosis-agent-top-entry" not in shell
    assert "document.body.children" in shell and "backgroundNodes" in shell


def test_production_workbench_contains_action_center_evidence_inspector_and_responsive_layout():
    agent = (ROOT / "static/js/components/agent-chat.js").read_text(encoding="utf-8")
    styles = (ROOT / "static/css/components/diagnosis.css").read_text(encoding="utf-8")
    assert "loadEvidence" in agent
    assert "diagnosis-agent-context-banner" in agent
    assert "diagnosis-agent-decision" in agent
    assert "diagnosis-agent-evidence-inspector" in agent
    assert "来自实际运行，不是 AI 推测" in agent
    assert "diagnosis-agent-followup" in agent
    assert "followupDraft" in agent and "data-agent-focus" in agent
    assert "operationToken" in agent
    assert "运行目标未解析" in agent
    assert "canGenerate: state.evidenceItems.length > 0" in agent
    assert "/api/agent/sessions?limit=200" in agent
    assert ".diagnosis-agent-decision" in styles
    assert ".diagnosis-agent-evidence-inspector" in styles
    assert "@media (max-width: 768px)" in styles


def test_evidence_run_inspector_loads_task_center_details_artifacts_and_ignores_stale_responses():
    run_contract(
        r'''
        const fs = require('fs');
        const vm = require('vm');
        const pending = [];
        const calls = [];
        global.window = { setTimeout: () => 0, clearTimeout: () => {}, location: { search: '', hash: '' } };
        global.document = { addEventListener: () => {}, getElementById: () => null };
        global.localStorage = { setItem: () => {}, getItem: () => null };
        global.fetch = (url) => {
          calls.push(url);
          return new Promise(resolve => pending.push({ url, resolve }));
        };
        vm.runInThisContext(fs.readFileSync('static/js/components/agent-chat.js', 'utf8'));
        const workbench = window.DiagnosisAgentWorkbench;
        const response = (data) => ({ ok: true, status: 200, json: async () => data });
        (async () => {
          workbench.__test.reset({ scope: { scope_type: 'service', cluster_name: 'prod', namespace: 'orders', service_name: 'orders' } });
          workbench.__test.applyEvidence({ evidence_items: [
            { evidence_id: 'with-run-a', run_id: 'run-a', summary: 'A', target_snapshot: {}, attributes: {} },
            { evidence_id: 'with-run-b', run_id: 'run-b', summary: 'B', target_snapshot: {}, attributes: {} },
            { evidence_id: 'without-run', summary: 'External', target_snapshot: {}, attributes: {} }
          ] });

          const firstLoad = workbench.__test.selectEvidence('with-run-a');
          if (workbench.state.loadingRunId !== 'run-a' || pending.length !== 2) throw new Error('run A did not start parallel Task Center requests');
          const secondLoad = workbench.__test.selectEvidence('with-run-b');
          if (workbench.state.loadingRunId !== 'run-b' || pending.length !== 4) throw new Error('run B did not replace the active run request');
          pending[0].resolve(response({ run: { id: 'run-a', status: 'failed', stdout: '<script>old</script>' } }));
          pending[1].resolve(response({ artifacts: [{ id: 'a-old', name: 'old.html', size: 12 }] }));
          pending[2].resolve(response({ run: { id: 'run-b', status: 'success', started_at: '2026-07-22T02:00:00Z', finished_at: '2026-07-22T02:01:00Z', stdout: 'safe output', stderr: '', error: '' } }));
          pending[3].resolve(response({ artifacts: [{ id: 'a-new', name: 'report.html', size: 2048, type: 'text/html' }] }));
          await Promise.all([firstLoad, secondLoad]);
          if (workbench.state.runDetails.id !== 'run-b' || workbench.state.runArtifacts[0].id !== 'a-new') throw new Error('stale Task Center response polluted active Evidence');
          if (workbench.state.loadingRunId !== null) throw new Error('completed run load stayed pending');
          if (!workbench.__test.artifactDownloadUrl('run-b', { id: 'a-new' }).endsWith('/api/tasks/runs/run-b/artifacts/a-new/download')) throw new Error('artifact fallback download URL was not built');

          const requestCount = calls.length;
          await workbench.__test.selectEvidence('without-run');
          if (calls.length !== requestCount) throw new Error('Evidence without run_id called Task Center');
          if (workbench.state.runDetails !== null || workbench.state.runArtifacts.length !== 0 || workbench.state.loadingRunId !== null) throw new Error('Evidence without run_id did not clear previous run details');
        })().catch(error => { console.error(error); process.exit(1); });
        '''
    )


def test_load_evidence_initial_run_selection_loads_inspector_and_clears_replaced_or_empty_evidence():
    run_contract(
        r'''
        const fs = require('fs');
        const vm = require('vm');
        const pending = [];
        const calls = [];
        global.window = { setTimeout: () => 0, clearTimeout: () => {}, location: { search: '', hash: '' } };
        global.document = { addEventListener: () => {}, getElementById: () => null };
        global.localStorage = { setItem: () => {}, getItem: () => null };
        global.fetch = (url) => {
          calls.push(url);
          if (url.endsWith('/evidence')) return Promise.resolve({ ok: true, status: 200, json: async () => ({
            evidence_items: [{ evidence_id: 'initial-run', run_id: 'run-initial', summary: 'Initial run', target_snapshot: {}, attributes: {} }]
          }) });
          return new Promise(resolve => pending.push({ url, resolve }));
        };
        vm.runInThisContext(fs.readFileSync('static/js/components/agent-chat.js', 'utf8'));
        const workbench = window.DiagnosisAgentWorkbench;
        const response = (data) => ({ ok: true, status: 200, json: async () => data });
        (async () => {
          workbench.__test.reset({ scope: { scope_type: 'service', cluster_name: 'prod', namespace: 'orders', service_name: 'orders' } });
          workbench.state.sessionId = 'session-initial';
          await workbench.__test.loadEvidence();
          if (workbench.state.activeEvidenceId !== 'initial-run') throw new Error('loadEvidence did not select its initial Evidence');
          if (pending.length !== 2 || !calls.some(url => url.endsWith('/api/tasks/runs/run-initial/logs')) || !calls.some(url => url.endsWith('/api/tasks/runs/run-initial/artifacts'))) throw new Error('initial run did not start parallel Task Center logs and artifacts requests');
          pending[0].resolve(response({ run: { id: 'run-initial', status: 'success' } }));
          pending[1].resolve(response({ artifacts: [{ id: 'initial-artifact', name: 'initial.txt' }] }));
          await new Promise(resolve => setImmediate(resolve));
          if (workbench.state.runDetails.id !== 'run-initial' || workbench.state.runArtifacts[0].id !== 'initial-artifact') throw new Error('initial run details were not stored');

          workbench.__test.applyEvidence({ evidence_items: [{ evidence_id: 'external', summary: 'External evidence', target_snapshot: {}, attributes: {} }] });
          if (workbench.state.runDetails !== null || workbench.state.runArtifacts.length !== 0 || workbench.state.loadingRunId !== null) throw new Error('replaced Evidence retained prior run details');
          workbench.__test.applyEvidence({ evidence_items: [] });
          if (workbench.state.activeEvidenceId !== null || workbench.state.runDetails !== null || workbench.state.runArtifacts.length !== 0) throw new Error('cleared Evidence retained prior run details');
        })().catch(error => { console.error(error); process.exit(1); });
        '''
    )


def test_evidence_run_inspector_ignores_same_run_reverse_responses_and_stale_evidence_operations():
    run_contract(
        r'''
        const fs = require('fs');
        const vm = require('vm');
        const pending = [];
        const calls = [];
        global.window = { setTimeout: () => 0, clearTimeout: () => {}, location: { origin: 'http://task-center.test', search: '', hash: '' } };
        global.document = { addEventListener: () => {}, getElementById: () => null };
        global.localStorage = { setItem: () => {}, getItem: () => null };
        const response = (data) => ({ ok: true, status: 200, json: async () => data });
        global.fetch = (url) => {
          calls.push(url);
          if (url.endsWith('/run-partial/logs')) return Promise.reject(new Error('logs unavailable'));
          if (url.endsWith('/run-partial/artifacts')) return Promise.resolve(response({ artifacts: [{ id: 'partial-artifact', name: 'partial.txt' }] }));
          return new Promise(resolve => pending.push({ url, resolve }));
        };
        vm.runInThisContext(fs.readFileSync('static/js/components/agent-chat.js', 'utf8'));
        const workbench = window.DiagnosisAgentWorkbench;
        (async () => {
          workbench.__test.reset({ scope: { scope_type: 'service', cluster_name: 'prod', namespace: 'orders', service_name: 'orders' } });
          workbench.state.sessionId = 'session-race';
          workbench.__test.applyEvidence({ evidence_items: [{ evidence_id: 'same-run', run_id: 'run-same', summary: 'same run', target_snapshot: {}, attributes: {} }] });

          const oldest = workbench.__test.selectEvidence('same-run');
          const newest = workbench.__test.selectEvidence('same-run');
          if (pending.length !== 4) throw new Error('same run did not create two overlapping request batches');
          pending[2].resolve(response({ run: { id: 'run-same', status: 'newest' } }));
          pending[3].resolve(response({ artifacts: [{ id: 'newest-artifact', name: 'newest.txt' }] }));
          await newest;
          pending[0].resolve(response({ run: { id: 'run-same', status: 'oldest' } }));
          pending[1].resolve(response({ artifacts: [{ id: 'oldest-artifact', name: 'oldest.txt' }] }));
          await oldest;
          if (workbench.state.runDetails.status !== 'newest' || workbench.state.runArtifacts[0].id !== 'newest-artifact') throw new Error('older same-run response overwrote the newest batch');
          if (workbench.state.loadingRunId !== null) throw new Error('stale same-run load left the inspector loading');

          workbench.__test.applyEvidence({ evidence_items: [{ evidence_id: 'partial', run_id: 'run-partial', summary: 'partial', target_snapshot: {}, attributes: {} }] });
          await workbench.__test.selectEvidence('partial');
          if (!workbench.state.runDetailsError || workbench.state.runArtifacts[0].id !== 'partial-artifact' || workbench.state.runArtifactsError) throw new Error('partial Task Center failure did not preserve successful artifacts and details error');

          const oldEvidenceLoad = workbench.__test.loadEvidence();
          if (!pending.some(item => item.url.endsWith('/evidence'))) throw new Error('Evidence request was not started');
          workbench.state.operationToken += 1;
          const oldEvidence = pending.find(item => item.url.endsWith('/evidence'));
          oldEvidence.resolve(response({ evidence_items: [{ evidence_id: 'stale-evidence', run_id: 'stale-run', summary: 'stale', target_snapshot: {}, attributes: {} }] }));
          await oldEvidenceLoad;
          if (workbench.state.activeEvidenceId !== 'partial') throw new Error('old Evidence operation response replaced current state');

          const recoveryLoad = workbench.__test.loadEvidence();
          const recoveryEvidence = pending[pending.length - 1];
          recoveryEvidence.resolve(response({ evidence_items: [{ evidence_id: 'partial', run_id: 'run-partial', summary: 'partial', target_snapshot: {}, attributes: {} }] }));
          await recoveryLoad;
          if (workbench.state.runLoadOperationToken !== workbench.state.operationToken || workbench.state.runLoadRunId !== 'run-partial') throw new Error('unchanged Evidence did not restore the current inspector after an operation change');
          await new Promise(resolve => setImmediate(resolve));
          if (workbench.state.loadingRunId !== null || workbench.state.runArtifacts[0].id !== 'partial-artifact') throw new Error('restored inspector stayed loading or lost its successful partial data');

          const fallback = '/api/tasks/runs/run%20same/artifacts/artifact%2Fid/download';
          if (workbench.__test.artifactDownloadUrl('run same', { id: 'artifact/id' }) !== fallback) throw new Error('encoded artifact fallback URL changed');
          if (workbench.__test.artifactDownloadUrl('run-safe', { id: 'fallback', download_url: '/api/tasks/runs/run-safe/artifacts/fallback/download?token=ok' }) !== '/api/tasks/runs/run-safe/artifacts/fallback/download?token=ok') throw new Error('valid Task Center download URL was rejected');
          ['javascript:alert(1)', 'data:text/plain,unsafe', 'https://evil.test/api/tasks/runs/run-safe/artifacts/fallback/download'].forEach(url => {
            if (workbench.__test.artifactDownloadUrl('run-safe', { id: 'fallback', download_url: url }) !== '/api/tasks/runs/run-safe/artifacts/fallback/download') throw new Error('unsafe download URL was accepted: ' + url);
          });
        })().catch(error => { console.error(error); process.exit(1); });
        '''
    )


def test_evidence_run_inspector_exposes_accessible_status_selection_and_download_contracts():
    agent = (ROOT / "static/js/components/agent-chat.js").read_text(encoding="utf-8")
    styles = (ROOT / "static/css/components/diagnosis.css").read_text(encoding="utf-8")

    assert "section.setAttribute('role', 'status')" in agent
    assert "section.setAttribute('aria-live', 'polite')" in agent
    assert "section.setAttribute('aria-busy', String(state.loadingRunId === runId))" in agent
    assert "card.setAttribute('aria-pressed', String(item.evidence_id === state.activeEvidenceId))" in agent
    assert "card.setAttribute('aria-current', item.evidence_id === state.activeEvidenceId ? 'true' : 'false')" in agent
    assert "download.setAttribute('aria-label', '下载产物 ' + artifactName)" in agent
    assert ".diagnosis-agent-run-download" in styles
    assert "min-block-size: 44px" in styles


def test_starting_a_new_problem_clears_pending_run_inspector_when_analysis_fails():
    run_contract(
        r'''
        const fs = require('fs');
        const vm = require('vm');
        const pendingRunRequests = [];
        let analyzeResponse;
        let fetchCalls = 0;
        let analyzeObservedClearedInspector = false;
        let priorGeneration = 0;
        const response = (data, ok = true) => ({ ok, status: ok ? 200 : 500, json: async () => data, text: async () => '' });
        global.window = { setTimeout: () => 0, clearTimeout: () => {}, location: { origin: 'http://task-center.test', search: '', hash: '' } };
        global.document = { addEventListener: () => {}, getElementById: () => null };
        global.localStorage = { setItem: () => {}, getItem: () => null };
        global.fetch = (url) => {
          fetchCalls += 1;
          if (url.includes('/api/tasks/runs/old-run/')) {
            return new Promise(resolve => pendingRunRequests.push({ url, resolve }));
          }
          if (url.endsWith('/analyze')) {
            analyzeObservedClearedInspector = workbench.state.loadingRunId === null
              && workbench.state.runDetails === null
              && workbench.state.runArtifacts.length === 0
              && !workbench.state.runDetailsError
              && !workbench.state.runArtifactsError
              && workbench.state.runLoadGeneration > priorGeneration;
            return new Promise(resolve => { analyzeResponse = resolve; });
          }
          throw new Error('unexpected request: ' + url);
        };
        vm.runInThisContext(fs.readFileSync('static/js/components/agent-chat.js', 'utf8'));
        const workbench = window.DiagnosisAgentWorkbench;
        (async () => {
          workbench.__test.reset({ scope: { scope_type: 'service', cluster_name: 'prod', namespace: 'orders', service_name: 'orders' } });
          const untouchedDetails = { id: 'untouched-run' };
          const untouchedArtifacts = [{ id: 'untouched-artifact' }];
          workbench.state.runDetails = untouchedDetails;
          workbench.state.runArtifacts = untouchedArtifacts;
          workbench.state.loadingRunId = 'untouched-run';
          const untouchedGeneration = workbench.state.runLoadGeneration;
          await workbench.__test.start('');
          if (fetchCalls !== 0
              || workbench.state.runDetails !== untouchedDetails
              || workbench.state.runArtifacts !== untouchedArtifacts
              || workbench.state.loadingRunId !== 'untouched-run'
              || workbench.state.runLoadGeneration !== untouchedGeneration) {
            throw new Error('empty problem changed the inspector or called fetch');
          }

          workbench.state.sessionId = 'session-start-race';
          workbench.__test.applyEvidence({ evidence_items: [{ evidence_id: 'old-evidence', run_id: 'old-run', summary: 'old run', target_snapshot: {}, attributes: {} }] });
          const oldRunLoad = workbench.__test.selectEvidence('old-evidence');
          if (pendingRunRequests.length !== 2 || workbench.state.loadingRunId !== 'old-run') throw new Error('old inspector load did not start');

          workbench.state.runDetails = { id: 'old-run', status: 'running' };
          workbench.state.runArtifacts = [{ id: 'old-artifact' }];
          workbench.state.runDetailsError = 'old details error';
          workbench.state.runArtifactsError = 'old artifacts error';
          priorGeneration = workbench.state.runLoadGeneration;
          const newProblem = workbench.__test.start('new diagnosis problem');

          if (workbench.state.loadingRunId !== null
              || workbench.state.runDetails !== null
              || workbench.state.runArtifacts.length !== 0
              || workbench.state.runDetailsError
              || workbench.state.runArtifactsError
              || workbench.state.runLoadGeneration <= priorGeneration) {
            throw new Error('new problem did not immediately invalidate the run inspector');
          }

          pendingRunRequests[0].resolve(response({ run: { id: 'old-run', status: 'stale' } }));
          pendingRunRequests[1].resolve(response({ artifacts: [{ id: 'stale-artifact' }] }));
          await oldRunLoad;
          if (!analyzeObservedClearedInspector) throw new Error('new problem did not clear the inspector before analyze fetch');
          analyzeResponse(response({ error: 'analysis failed' }, false));
          await newProblem;

          if (workbench.state.loadingRunId !== null || workbench.state.loading) throw new Error('failed analysis left a loading state behind');
          if (workbench.state.runDetails !== null || workbench.state.runArtifacts.length !== 0) throw new Error('old run response rewrote the new problem inspector');
          if (workbench.state.error !== 'analysis failed') throw new Error('analysis failure was not retained');
        })().catch(error => { console.error(error); process.exit(1); });
        '''
    )


def test_evidence_load_response_is_scoped_to_session_even_when_operation_token_is_unchanged():
    run_contract(
        r'''
        const fs = require('fs');
        const vm = require('vm');
        const pending = [];
        const calls = [];
        const response = (data) => ({ ok: true, status: 200, json: async () => data });
        global.window = { setTimeout: () => 0, clearTimeout: () => {}, location: { origin: 'http://task-center.test', search: '', hash: '' } };
        global.document = { addEventListener: () => {}, getElementById: () => null };
        global.localStorage = { setItem: () => {}, getItem: () => null };
        global.fetch = (url) => {
          calls.push(url);
          return new Promise(resolve => pending.push({ url, resolve }));
        };
        vm.runInThisContext(fs.readFileSync('static/js/components/agent-chat.js', 'utf8'));
        const workbench = window.DiagnosisAgentWorkbench;
        (async () => {
          workbench.__test.reset({ scope: { scope_type: 'service', cluster_name: 'prod', namespace: 'orders', service_name: 'orders' } });
          workbench.state.sessionId = 'session-a';
          workbench.__test.applyEvidence({ evidence_items: [{ evidence_id: 'session-b-evidence', summary: 'current evidence', target_snapshot: {}, attributes: {} }] });
          const token = workbench.state.operationToken;
          const oldLoad = workbench.__test.loadEvidence();
          if (pending.length !== 1 || !pending[0].url.endsWith('/sessions/session-a/evidence')) throw new Error('session A Evidence request did not start');

          workbench.state.sessionId = 'session-b';
          if (workbench.state.operationToken !== token) throw new Error('test changed the operation token');
          pending[0].resolve(response({ evidence_items: [{ evidence_id: 'stale-session-a', run_id: 'stale-run', summary: 'stale', target_snapshot: {}, attributes: {} }] }));
          await oldLoad;

          if (workbench.state.activeEvidenceId !== 'session-b-evidence' || workbench.state.evidenceItems[0].evidence_id !== 'session-b-evidence') throw new Error('old session Evidence response overwrote current Evidence');
          if (calls.some(url => url.includes('/api/tasks/runs/'))) throw new Error('old session Evidence response started a run inspector request');
        })().catch(error => { console.error(error); process.exit(1); });
        '''
    )


def test_evidence_rendering_uses_safe_fake_dom_and_accessible_run_inspector_contracts():
    run_contract(
        r'''
        const fs = require('fs');
        const vm = require('vm');
        class FakeNode {
          constructor(tagName) {
            this.tagName = String(tagName || '').toUpperCase();
            this.children = [];
            this.attributes = {};
            this.className = '';
            this.textContent = '';
          }
          appendChild(child) { this.children.push(child); return child; }
          setAttribute(name, value) { this.attributes[name] = String(value); }
          getAttribute(name) { return Object.prototype.hasOwnProperty.call(this.attributes, name) ? this.attributes[name] : null; }
          removeAttribute(name) { delete this.attributes[name]; }
          addEventListener() {}
        }
        const walk = (node, matches, found = []) => {
          if (matches(node)) found.push(node);
          node.children.forEach(child => walk(child, matches, found));
          return found;
        };
        global.window = { setTimeout: () => 0, clearTimeout: () => {}, location: { origin: 'http://task-center.test', search: '', hash: '' } };
        global.document = { addEventListener: () => {}, getElementById: () => null, createElement: tag => new FakeNode(tag) };
        global.localStorage = { setItem: () => {}, getItem: () => null };
        global.fetch = async () => ({ ok: true, status: 200, json: async () => ({}) });
        vm.runInThisContext(fs.readFileSync('static/js/components/agent-chat.js', 'utf8'));
        const workbench = window.DiagnosisAgentWorkbench;
        (async () => {
          workbench.__test.reset({ scope: { scope_type: 'service', cluster_name: 'prod', namespace: 'orders', service_name: 'orders' } });
          workbench.__test.applyEvidence({ evidence_items: [
            { evidence_id: 'active-evidence', evidence_type: 'task_run', run_id: 'safe-run', status: 'observed', summary: 'safe', target_snapshot: {}, attributes: {} },
            { evidence_id: 'other-evidence', evidence_type: 'metric_snapshot', summary: 'other', target_snapshot: {}, attributes: {} }
          ] });
          workbench.state.loadingRunId = 'safe-run';
          workbench.state.runDetails = { id: 'safe-run', status: 'success', stdout: '<script>alert(1)</script>' };
          workbench.state.runArtifacts = [{ id: 'safe-artifact', name: 'safe-output.txt', size: 12, type: 'text/plain' }];
          workbench.state.runArtifactsError = 'artifact index delayed';

          const directInspector = new FakeNode('div');
          workbench.__test.renderRunInspector(directInspector, workbench.__test.activeEvidence());
          const runSection = walk(directInspector, node => node.className === 'diagnosis-agent-run-inspector')[0];
          if (!runSection || runSection.getAttribute('role') !== 'status' || runSection.getAttribute('aria-live') !== 'polite' || runSection.getAttribute('aria-busy') !== 'true') throw new Error('run inspector loading accessibility contract failed');
          const warning = walk(directInspector, node => node.className === 'diagnosis-agent-run-warning')[0];
          const download = walk(directInspector, node => node.tagName === 'A')[0];
          const output = walk(directInspector, node => node.tagName === 'PRE')[0];
          if (!warning || !download || download.getAttribute('aria-label').indexOf('safe-output.txt') < 0) throw new Error('partial failure did not keep successful artifact download accessible');
          if (!output || output.textContent !== '<script>alert(1)</script>' || walk(directInspector, node => node.tagName === 'SCRIPT').length || 'innerHTML' in output) throw new Error('stdout was not rendered as safe pre textContent');

          workbench.state.loadingRunId = null;
          const idleInspector = new FakeNode('div');
          workbench.__test.renderRunInspector(idleInspector, workbench.__test.activeEvidence());
          if (walk(idleInspector, node => node.className === 'diagnosis-agent-run-inspector')[0].getAttribute('aria-busy') !== 'false') throw new Error('run inspector did not clear aria-busy after loading');

          const evidenceContainer = new FakeNode('div');
          workbench.__test.renderEvidence(evidenceContainer);
          const evidenceCards = walk(evidenceContainer, node => String(node.className).split(/\s+/).indexOf('diagnosis-agent-evidence-card') >= 0);
          const activeCard = evidenceCards.find(node => node.getAttribute('aria-current') === 'true');
          if (!activeCard || activeCard.getAttribute('aria-pressed') !== 'true' || evidenceCards.length !== 2) throw new Error('current Evidence selection accessibility contract failed');
        })().catch(error => { console.error(error); process.exit(1); });
        '''
    )


def test_artifact_download_url_requires_exact_current_run_and_artifact_endpoint():
    run_contract(
        r'''
        const fs = require('fs');
        const vm = require('vm');
        global.window = { setTimeout: () => 0, clearTimeout: () => {}, location: { origin: 'http://task-center.test', search: '', hash: '' } };
        global.document = { addEventListener: () => {}, getElementById: () => null };
        global.localStorage = { setItem: () => {}, getItem: () => null };
        global.fetch = async () => ({ ok: true, status: 200, json: async () => ({}) });
        vm.runInThisContext(fs.readFileSync('static/js/components/agent-chat.js', 'utf8'));
        const downloadUrl = window.DiagnosisAgentWorkbench.__test.artifactDownloadUrl;
        const runId = 'run safe';
        const artifactId = 'artifact/id';
        const fallback = '/api/tasks/runs/run%20safe/artifacts/artifact%2Fid/download';
        const allowed = '/api/tasks/runs/run%20safe/artifacts/artifact%2Fid/download?token=ok';
        if (downloadUrl(runId, { id: artifactId, download_url: allowed }) !== allowed) throw new Error('valid encoded Task Center download URL was rejected');
        if (downloadUrl(runId, { id: artifactId, download_url: 'http://task-center.test' + allowed }) !== 'http://task-center.test' + allowed) throw new Error('valid same-origin absolute download URL was rejected');
        [
          '/api/tasks/runs/other-run/artifacts/artifact%2Fid/download',
          '/api/tasks/runs/run%20safe/artifacts/other-artifact/download',
          '/api/tasks/runs/run%20safe/artifacts/artifact%2Fid/download/extra',
          'javascript:alert(1)',
          'data:text/plain,unsafe',
          'https://evil.test/api/tasks/runs/run%20safe/artifacts/artifact%2Fid/download'
        ].forEach(url => {
          if (downloadUrl(runId, { id: artifactId, download_url: url }) !== fallback) throw new Error('invalid download URL was accepted: ' + url);
        });
        '''
    )


def test_evidence_correlation_panel_uses_selectors_restores_events_and_rejects_stale_results():
    run_contract(
        r'''
        const fs = require('fs');
        const vm = require('vm');
        const pending = [];
        const calls = [];
        global.window = { setTimeout: () => 0, clearTimeout: () => {}, location: { search: '', hash: '' } };
        global.document = { addEventListener: () => {}, getElementById: () => null };
        global.localStorage = { setItem: () => {}, getItem: () => null };
        global.fetch = (url, options = {}) => {
          calls.push({ url, options });
          return new Promise(resolve => pending.push({ url, resolve }));
        };
        const response = data => ({ ok: true, status: 200, json: async () => data });
        const correlation = {
          evidence_ids: ['evidence-1', 'evidence-2'],
          status: 'needs_evidence',
          facts: [{ kind: 'fact', text: 'CPU reached 88%', evidence_ids: ['evidence-1'] }],
          inferences: [{ kind: 'inference', text: 'CPU saturation is plausible', evidence_ids: ['evidence-1'], confidence: 72 }],
          unresolved_items: [{ code: 'missing_evidence', message: 'Collect lock snapshot', evidence_ids: ['evidence-2'] }],
          supported_hypotheses: ['cpu-saturation'],
          contradicted_hypotheses: ['gc-pressure']
        };
        vm.runInThisContext(fs.readFileSync('static/js/components/agent-chat.js', 'utf8'));
        const workbench = window.DiagnosisAgentWorkbench;
        (async () => {
          workbench.__test.reset({ scope: { scope_type: 'service', cluster_name: 'prod', namespace: 'orders', service_name: 'orders' } });
          workbench.state.sessionId = 'session-a';
          workbench.__test.applyEvidence({ evidence_items: [
            { evidence_id: 'evidence-1', summary: 'CPU reached 88%', content: 'must never leave the browser', target_snapshot: {}, attributes: {} },
            { evidence_id: 'evidence-2', summary: 'GC flat', target_snapshot: {}, attributes: {} }
          ] });
          const first = workbench.__test.correlate();
          if (!workbench.state.correlationLoading || !workbench.state.correlationGeneration) throw new Error('correlation loading state was not recorded');
          const request = calls[0];
          if (!request || !request.url.endsWith('/api/agent/sessions/session-a/correlate')) throw new Error('correlation endpoint was not requested');
          if (request.options.body !== JSON.stringify({ evidence_ids: ['evidence-1', 'evidence-2'] })) throw new Error('correlation sent fields beyond the allowed evidence selector');
          workbench.__test.applyEvidence({ evidence_items: [{ evidence_id: 'evidence-3', summary: 'replacement', target_snapshot: {}, attributes: {} }] });
          pending.shift().resolve(response({ correlation }));
          await first;
          if (workbench.state.correlation !== null || workbench.state.correlationLoading) throw new Error('stale correlation overwrote changed Evidence');

          workbench.__test.applyEvidence({ evidence_items: [] });
          const beforeEmpty = calls.length;
          await workbench.__test.correlate();
          if (calls.length !== beforeEmpty || !workbench.state.correlationError.includes('Evidence')) throw new Error('empty Evidence did not prevent correlation request');

          workbench.__test.applyEvidence({ evidence_items: [{ evidence_id: 'evidence-1', summary: 'CPU reached 88%', target_snapshot: {}, attributes: {} }, { evidence_id: 'evidence-2', summary: 'GC flat', target_snapshot: {}, attributes: {} }] });
          const current = workbench.__test.correlate();
          pending.shift().resolve(response({ correlation }));
          await current;
          if (workbench.state.correlation !== correlation || workbench.state.correlationError || workbench.state.correlationLoading) throw new Error('current correlation result was not stored');

          workbench.__test.addEvent({ sequence_no: 9, type: 'correlation', payload: correlation });
          if (workbench.state.correlation !== correlation) throw new Error('correlation event did not restore its payload');
          workbench.__test.applyEvidence({ evidence_items: [{ evidence_id: 'evidence-9', summary: 'new evidence', target_snapshot: {}, attributes: {} }] });
          if (workbench.state.correlation !== null) throw new Error('mismatched Evidence did not clear restored correlation');
        })().catch(error => { console.error(error); process.exit(1); });
        '''
    )


    _assert_correlation_events_are_plan_evidence_and_sequence_guarded_while_requests_coalesce()
    _assert_correlation_facts_fail_closed_and_only_current_evidence_references_are_actionable()


def _assert_correlation_events_are_plan_evidence_and_sequence_guarded_while_requests_coalesce():
    run_contract(
        r'''
        const fs = require('fs');
        const vm = require('vm');
        const pending = [];
        const calls = [];
        const response = (data, ok = true) => ({ ok, status: ok ? 200 : 500, json: async () => data });
        global.window = { setTimeout: () => 0, clearTimeout: () => {}, location: { search: '', hash: '' } };
        global.document = { addEventListener: () => {}, getElementById: () => null };
        global.localStorage = { setItem: () => {}, getItem: () => null };
        global.fetch = (url, options = {}) => {
          calls.push({ url, options });
          return new Promise(resolve => pending.push(resolve));
        };
        vm.runInThisContext(fs.readFileSync('static/js/components/agent-chat.js', 'utf8'));
        const workbench = window.DiagnosisAgentWorkbench;
        const correlation = (text, planId = 'plan-current') => ({
          plan_id: planId,
          evidence_ids: ['evidence-1'],
          facts: [{ kind: 'fact', text, evidence_ids: ['evidence-1'] }],
          inferences: [], unresolved_items: []
        });
        (async () => {
          workbench.__test.reset({ scope: { scope_type: 'service', cluster_name: 'prod', namespace: 'orders', service_name: 'orders' } });
          workbench.state.sessionId = 'session-a';
          workbench.state.plan = { plan_id: 'plan-current' };
          workbench.__test.applyEvidence({ plan_id: 'plan-current', evidence_items: [{ evidence_id: 'evidence-1', summary: 'before update', target_snapshot: {}, attributes: {} }] });

          workbench.__test.addEvent({ sequence_no: 1, type: 'correlation', payload: correlation('wrong plan', 'plan-other') });
          if (workbench.state.correlation !== null) throw new Error('plan-mismatched correlation was restored');
          workbench.__test.addEvent({ sequence_no: 2, type: 'correlation', payload: correlation('old evidence') });
          if (workbench.state.correlation.facts[0].text !== 'old evidence') throw new Error('matching correlation did not restore');

          workbench.__test.applyEvidence({ plan_id: 'plan-current', evidence_items: [{ evidence_id: 'evidence-1', summary: 'after update', target_snapshot: {}, attributes: {} }] });
          if (workbench.state.correlation !== null) throw new Error('same-id Evidence content update restored an old correlation');

          workbench.__test.addEvent({ sequence_no: 3, type: 'correlation', payload: correlation('new evidence') });
          if (workbench.state.correlation.facts[0].text !== 'new evidence') throw new Error('newer correlation did not restore');
          workbench.__test.addEvent({ sequence_no: 10, type: 'message', payload: {} });
          const first = workbench.__test.correlate();
          const second = workbench.__test.correlate();
          if (calls.length !== 1) throw new Error('overlapping correlation sent more than one request');
          if (calls[0].options.body !== JSON.stringify({ evidence_ids: ['evidence-1'] })) throw new Error('correlation request sent fields beyond evidence_ids');

          workbench.__test.addEvent({ sequence_no: 9, type: 'correlation', payload: correlation('pre-request event') });
          if (workbench.state.correlation !== null) throw new Error('old event replaced an in-flight local correlation');
          pending.shift()(response({ plan_id: 'plan-current', correlation: correlation('local response') }));
          await Promise.all([first, second]);
          if (workbench.state.correlation.facts[0].text !== 'local response') throw new Error('local correlation response was not retained');

          workbench.__test.addEvent({ sequence_no: 11, type: 'correlation', payload: correlation('new server event') });
          if (workbench.state.correlation.facts[0].text !== 'new server event') throw new Error('new server correlation event did not take over');

          const failed = workbench.__test.correlate();
          pending.shift()(response({ error: 'correlation service unavailable' }, false));
          await failed;
          if (!workbench.state.correlationError.includes('correlation service unavailable') || workbench.state.correlationLoading) throw new Error('HTTP error did not clear loading and surface failure');
        })().catch(error => { console.error(error); process.exit(1); });
        '''
    )

    run_contract(
        r'''
        const fs = require('fs');
        const vm = require('vm');
        global.window = { setTimeout: () => 0, clearTimeout: () => {}, location: { search: '', hash: '' } };
        global.document = { addEventListener: () => {}, getElementById: () => null };
        global.localStorage = { setItem: () => {}, getItem: () => null };
        global.fetch = async url => url.includes('/events?')
          ? { ok: true, status: 200, text: async () => 'data: {"sequence_no":4,"type":"correlation","payload":{"plan_id":"plan-current","evidence_ids":["evidence-1"],"facts":[],"inferences":[],"unresolved_items":[]}}\n\n' }
          : { ok: true, status: 200, json: async () => ({ plan_id: 'plan-current', evidence_items: [{ evidence_id: 'evidence-1', summary: 'loaded in parallel', target_snapshot: {}, attributes: {} }] }) };
        vm.runInThisContext(fs.readFileSync('static/js/components/agent-chat.js', 'utf8'));
        const workbench = window.DiagnosisAgentWorkbench;
        (async () => {
          workbench.__test.reset({ scope: { scope_type: 'service', cluster_name: 'prod', namespace: 'orders', service_name: 'orders' } });
          workbench.state.sessionId = 'session-a';
          workbench.state.plan = { plan_id: 'plan-current' };
          await Promise.all([workbench.__test.streamEvents(), workbench.__test.loadEvidence()]);
          if (!workbench.state.correlation || workbench.state.correlation.evidence_ids[0] !== 'evidence-1') throw new Error('parallel event and Evidence restore lost the matching correlation');
        })().catch(error => { console.error(error); process.exit(1); });
        '''
    )


def _assert_correlation_facts_fail_closed_and_only_current_evidence_references_are_actionable():
    agent = (ROOT / "static/js/components/agent-chat.js").read_text(encoding="utf-8")
    css = (ROOT / "static/css/components/diagnosis.css").read_text(encoding="utf-8")
    assert ".diagnosis-agent-evidence-ref" in css
    assert "min-inline-size: 44px" in css[css.index(".diagnosis-agent-evidence-ref"):]
    assert "min-block-size: 44px" in css[css.index(".diagnosis-agent-evidence-ref"):]
    run_contract(
        r'''
        const fs = require('fs');
        const vm = require('vm');
        class Node {
          constructor(tag) { this.tagName = String(tag).toUpperCase(); this.children = []; this.attributes = {}; this.className = ''; this.textContent = ''; this.handlers = {}; }
          appendChild(child) { this.children.push(child); return child; }
          setAttribute(name, value) { this.attributes[name] = String(value); }
          getAttribute(name) { return Object.prototype.hasOwnProperty.call(this.attributes, name) ? this.attributes[name] : null; }
          addEventListener(name, handler) { this.handlers[name] = handler; }
        }
        const walk = (node, predicate, found = []) => { if (predicate(node)) found.push(node); node.children.forEach(child => walk(child, predicate, found)); return found; };
        global.window = { setTimeout: () => 0, clearTimeout: () => {}, location: { search: '', hash: '' } };
        global.document = { addEventListener: () => {}, getElementById: () => null, createElement: tag => new Node(tag) };
        global.localStorage = { setItem: () => {}, getItem: () => null };
        global.fetch = async () => ({ ok: true, status: 200, json: async () => ({}) });
        vm.runInThisContext(fs.readFileSync('static/js/components/agent-chat.js', 'utf8'));
        const workbench = window.DiagnosisAgentWorkbench;
        workbench.__test.reset({ scope: { scope_type: 'service', cluster_name: 'prod', namespace: 'orders', service_name: 'orders' } });
        workbench.state.sessionId = 'session-a';
        workbench.state.plan = { plan_id: 'plan-current' };
        workbench.__test.applyEvidence({ plan_id: 'plan-current', evidence_items: [
          { evidence_id: 'evidence-1', summary: 'first', target_snapshot: {}, attributes: {} },
          { evidence_id: 'evidence-2', summary: 'second', target_snapshot: {}, attributes: {} }
        ] });
        workbench.__test.applyCorrelation({
          plan_id: 'plan-current', evidence_ids: ['evidence-1', 'evidence-2'],
          facts: [
            { kind: 'inference', text: 'must not render as fact', evidence_ids: ['evidence-1'] },
            { kind: 'fact', text: 'must not render without references', evidence_ids: [] },
            { kind: 'fact', text: 'must not render with unknown reference', evidence_ids: ['unknown'] },
            { kind: 'fact', text: 'valid fact', evidence_ids: ['evidence-2'] }
          ],
          inferences: [{ kind: 'inference', text: 'inference', evidence_ids: ['unknown', 'evidence-1'] }],
          unresolved_items: []
        });
        const root = new Node('div');
        workbench.__test.renderCorrelation(root);
        const texts = walk(root, () => true).map(node => node.textContent).join('|');
        if (texts.includes('must not render as fact') || texts.includes('must not render without references') || texts.includes('must not render with unknown reference')) throw new Error('invalid fact content was rendered as fact');
        const warnings = walk(root, node => node.className === 'diagnosis-agent-correlation-warning');
        if (warnings.length < 3) throw new Error('invalid facts did not render safe warnings');
        const refs = walk(root, node => node.className === 'diagnosis-agent-evidence-ref');
        if (refs.length !== 2 || refs.some(ref => ref.textContent === 'unknown')) throw new Error('unknown Evidence reference was actionable');
        const validRef = refs.find(ref => ref.textContent === 'evidence-2');
        validRef.handlers.click();
        if (workbench.state.activeEvidenceId !== 'evidence-2') throw new Error('valid Evidence reference did not select its Evidence');
        '''
    )


def test_task_oriented_composer_expands_for_new_and_failed_diagnosis_then_collapses_after_success_or_restore():
    run_contract(
        r'''
        const fs = require('fs');
        const vm = require('vm');
        let mode = 'success';
        global.window = { setTimeout: () => 0, clearTimeout: () => {}, location: { search: '', hash: '' } };
        global.document = { addEventListener: () => {}, getElementById: () => null };
        global.localStorage = { setItem: () => {}, getItem: () => null, removeItem: () => {} };
        const response = (data, ok = true, text = '') => ({ ok, status: ok ? 200 : 500, json: async () => data, text: async () => text });
        global.fetch = async (url, options = {}) => {
          if (mode === 'plan-failure' && url.endsWith('/plan')) return response({ error: 'plan failed' }, false);
          if (mode === 'refresh-failure' && url.includes('/events?')) return response({ error: 'events unavailable' }, false);
          if (mode === 'report-failure' && url.endsWith('/reports')) return response({ error: 'reports unavailable' }, false);
          if (mode === 'evidence-failure' && url.endsWith('/evidence')) return response({ error: 'evidence unavailable' }, false);
          if (options.method === 'POST' && url === '/api/agent/sessions') {
            return response({ session: { session_id: mode === 'plan-failure' ? 'session-failed' : 'session-success', scope: { scope_type: 'service', cluster_name: 'prod', namespace: 'orders', service_name: 'orders' }, problem: 'CPU high' } });
          }
          if (url.endsWith('/plan')) return response({ plan: { steps: [{ action_id: 'action-1', risk_level: 'low' }] } });
          if (url.endsWith('/run')) return response({ success: true, run: { session_id: 'session-success', state: 'planning' } });
          if (url.includes('/events?')) return response({}, true, '');
          if (url.endsWith('/reports')) return response({ status: 'not_generated', reports: [] });
          if (url.endsWith('/evidence')) return response({ evidence_items: [] });
          return response({});
        };
        vm.runInThisContext(fs.readFileSync('static/js/components/agent-chat.js', 'utf8'));
        const workbench = window.DiagnosisAgentWorkbench;
        const scope = { scope_type: 'service', cluster_name: 'prod', namespace: 'orders', service_name: 'orders' };
        (async () => {
          workbench.__test.reset({ scope });
              if (workbench.state.composerExpanded !== true || workbench.state.mobileStage !== 'process' || workbench.state.sessionsCollapsed !== false) throw new Error('new diagnosis did not start with an expanded composer, expanded session sidebar, and process stage');

          await workbench.__test.start('CPU high');
          if (workbench.state.composerExpanded !== false) throw new Error('successful plan generation did not collapse composer');

          workbench.__test.newDiagnosis({ scope });
          mode = 'refresh-failure';
          await workbench.__test.start('CPU high');
          if (workbench.state.composerExpanded !== false || !workbench.state.plan || !workbench.state.error.includes('计划已生成') || !workbench.state.error.includes('事件')) throw new Error('successful plan was treated as failed when an auxiliary refresh failed');

          for (const scenario of [['report-failure', '报告'], ['evidence-failure', '证据']]) {
            workbench.__test.newDiagnosis({ scope });
            mode = scenario[0];
            await workbench.__test.start('CPU high');
            if (workbench.state.composerExpanded !== false || !workbench.state.plan || !workbench.state.error.includes('计划已生成') || !workbench.state.error.includes(scenario[1])) throw new Error(scenario[1] + ' refresh failure did not preserve the generated plan');
          }

          workbench.__test.newDiagnosis({ scope });
          mode = 'plan-failure';
          await workbench.__test.start('CPU high');
          if (workbench.state.composerExpanded !== true || !workbench.state.error.includes('plan failed')) throw new Error('failed request collapsed composer or hid failure');

          mode = 'restore';
          workbench.__test.reset({ scope });
          workbench.state.sessions = [{ session_id: 'session-restored', scope, problem: 'Restored problem' }];
          await workbench.__test.switchSession('session-restored');
          if (workbench.state.composerExpanded !== false || workbench.state.sessionsCollapsed !== false || workbench.state.problem !== 'Restored problem') throw new Error('restored session did not collapse the composer while keeping the session sidebar expanded with restored problem');

          workbench.__test.newDiagnosis({ scope });
          if (workbench.state.composerExpanded !== true || workbench.state.mobileStage !== 'process') throw new Error('new diagnosis did not restore expanded process state');
        })().catch(error => { console.error(error); process.exit(1); });
        '''
    )


def test_task_oriented_fake_dom_renders_one_problem_summary_progress_decision_region_and_mobile_navigation():
    run_contract(
        r'''
        const fs = require('fs');
        const vm = require('vm');
        class FakeNode {
          constructor(tagName) {
            this.tagName = String(tagName || '').toUpperCase();
            this.children = [];
            this.attributes = {};
            this.handlers = {};
            this.className = '';
            this.textContent = '';
            this.value = '';
            this.disabled = false;
          }
          appendChild(child) { this.children.push(child); return child; }
          replaceChildren(...children) { this.children = children; }
          setAttribute(name, value) { this.attributes[name] = String(value); }
          getAttribute(name) { return Object.prototype.hasOwnProperty.call(this.attributes, name) ? this.attributes[name] : null; }
          removeAttribute(name) { delete this.attributes[name]; }
          addEventListener(name, handler) { this.handlers[name] = handler; }
          focus() {}
        }
        const classes = node => String(node.className || '').split(/\s+/).filter(Boolean);
        const walk = (node, predicate, found = []) => {
          if (predicate(node)) found.push(node);
          node.children.forEach(child => walk(child, predicate, found));
          return found;
        };
        global.window = { setTimeout: () => 0, clearTimeout: () => {}, location: { search: '', hash: '' } };
        global.document = { addEventListener: () => {}, getElementById: () => null, createElement: tag => new FakeNode(tag) };
        global.localStorage = { setItem: () => {}, getItem: () => null, removeItem: () => {} };
        global.fetch = async () => ({ ok: true, status: 200, json: async () => ({}) });
        vm.runInThisContext(fs.readFileSync('static/js/components/agent-chat.js', 'utf8'));
        const workbench = window.DiagnosisAgentWorkbench;
        const scope = { scope_type: 'service', cluster_name: 'prod', namespace: 'orders', service_name: 'orders' };
        workbench.__test.reset({ scope, problem: 'CPU high once' });
        workbench.state.composerExpanded = false;

        const collapsed = new FakeNode('div');
        workbench.__test.renderComposer(collapsed);
        const summaries = walk(collapsed, node => classes(node).includes('diagnosis-agent-problem-summary'));
        const summaryTexts = walk(collapsed, node => classes(node).includes('diagnosis-agent-problem-summary-text'));
        const edit = walk(collapsed, node => node.tagName === 'BUTTON' && node.textContent === '编辑问题')[0];
        if (summaries.length !== 1 || summaryTexts.length !== 1 || summaryTexts[0].textContent !== 'CPU high once') throw new Error('collapsed composer did not render exactly one current problem summary');
        if (!edit || !edit.handlers.click) throw new Error('collapsed composer did not render an edit button');
        edit.handlers.click();
        if (workbench.state.composerExpanded !== true || workbench.state.mobileStage !== 'process') throw new Error('edit problem did not restore expanded process composer');

        workbench.state.plan = { steps: [{ action_id: 'action-1', risk_level: 'low', title: 'Collect CPU facts' }] };
        const stages = workbench.__test.taskStages();
        if (stages.map(item => item.label).join('|') !== '问题分析|诊断计划|自动执行|待确认|Evidence|诊断报告') throw new Error('six task stages were not rendered in the required order');
        if (!stages[0].complete || !stages[1].complete || !stages[2].current || stages[2].complete || stages[3].complete || stages[3].status !== '待开始' || stages[4].complete || stages[5].current) throw new Error('task stage state was not derived from problem and plan');

        workbench.state.composerExpanded = false;
        const root = new FakeNode('div');
        workbench.__test.renderAgent(root);
        const app = walk(root, node => classes(node).includes('diagnosis-agent-workbench'))[0];
        const main = walk(root, node => classes(node).includes('diagnosis-agent-main'))[0];
        const results = walk(root, node => classes(node).includes('diagnosis-agent-results'))[0];
        if (!app || !main || !results) throw new Error('desktop workbench, main, and results regions were not rendered');
        if (walk(main, node => classes(node).includes('diagnosis-agent-decision')).length !== 0) throw new Error('recommended actions still render in the main column');
        if (walk(results, node => classes(node).includes('diagnosis-agent-decision')).length !== 1) throw new Error('recommended actions did not render in the results decision region');
        const resultChildren = results.children.map(node => classes(node)[0] || '');
        if (resultChildren.indexOf('diagnosis-agent-result-summary') < 0 || resultChildren.indexOf('diagnosis-agent-decision') < resultChildren.indexOf('diagnosis-agent-result-summary') || resultChildren.indexOf('diagnosis-agent-tabs') < resultChildren.indexOf('diagnosis-agent-decision')) throw new Error('results summary, decision, and tabs order is incorrect');

        const mobileButtons = walk(root, node => node.tagName === 'BUTTON' && classes(node).includes('diagnosis-agent-mobile-stage-button'));
        if (mobileButtons.map(node => node.textContent).join('|') !== '过程|计划|结果|追问') throw new Error('mobile task navigation does not contain the four required buttons');
        if (mobileButtons.filter(node => node.getAttribute('aria-pressed') === 'true').length !== 1 || mobileButtons[0].getAttribute('aria-pressed') !== 'true') throw new Error('mobile task navigation aria-pressed state is invalid');
        const appOrder = app.children.map(node => classes(node)[0] || '');
        if (walk(root, node => classes(node).includes('diagnosis-agent-mobile-nav')).length !== 1) throw new Error('mobile task navigation was not rendered');
        const shell = walk(root, node => classes(node).includes('diagnosis-agent-shell'))[0];
        const body = walk(root, node => classes(node).includes('diagnosis-agent-body'))[0];
        const sidebar = walk(root, node => classes(node).includes('diagnosis-agent-sessions'))[0];
        if (!shell || !body || !sidebar) throw new Error('workbench did not render the sidebar shell with a sessions column and a diagnosis body');
        if (walk(sidebar, node => classes(node).includes('diagnosis-agent-main')).length) throw new Error('diagnosis main column leaked into the sessions sidebar');
        if (!String(app.className).includes('has-sidebar')) throw new Error('workbench did not opt into the sidebar layout class');
        const shellOrder = shell.children.map(node => classes(node)[0] || '');
        if (shellOrder[0] !== 'diagnosis-agent-sessions' || shellOrder.indexOf('diagnosis-agent-body') !== 1) throw new Error('sidebar shell must render sessions first and the diagnosis body second');
        const bodyOrder = body.children.map(node => classes(node)[0] || '');
        if (bodyOrder.indexOf('diagnosis-agent-mobile-nav') < 0 || bodyOrder.indexOf('diagnosis-agent-scope') < 0 || bodyOrder.indexOf('diagnosis-agent-task-progress') < 0) throw new Error('diagnosis body lost the mobile navigation, scope, or task progress');
        if (bodyOrder.indexOf('diagnosis-agent-reveal') < 0) throw new Error('collapsed sidebar needs a reveal button in the diagnosis body');

        workbench.__test.applyEvidence({ evidence_items: [{ evidence_id: 'evidence-1', summary: 'CPU reached 88%', target_snapshot: {}, attributes: {} }] });
        workbench.state.mobileStage = 'process';
        workbench.__test.selectEvidence('evidence-1');
        if (workbench.state.mobileStage !== 'results' || workbench.state.activeTab !== 'evidence') throw new Error('selecting Evidence did not activate the mobile results stage');
        '''
    )


def test_task_oriented_progress_result_summary_and_css_contracts_are_fact_driven_and_readable():
    agent = (ROOT / "static/js/components/agent-chat.js").read_text(encoding="utf-8")
    styles = (ROOT / "static/css/components/diagnosis.css").read_text(encoding="utf-8")
    assert "等待问题描述" in agent
    assert "等待开始诊断" in agent
    assert "Agent 正在分析" in agent
    assert "计划已生成，等待证据" in agent
    assert "初步结论，待生成报告" in agent
    assert "正式报告已生成" in agent
    assert "diagnosis-agent-task-progress" in agent
    assert "推荐下一步" in agent
    assert "Recommended Next Action" not in agent
    assert ".diagnosis-agent-mobile-nav" in styles
    assert '[data-mobile-panel]' in styles
    assert 'data-mobile-stage="results"' in styles
    assert ':not([data-mobile-stage="process"]) .diagnosis-agent-sessions' in styles
    assert '.diagnosis-agent-shell.is-collapsed .diagnosis-agent-sessions > *' in styles
    assert '.diagnosis-agent-sessions-search' in styles
    assert '.diagnosis-agent-sessions-group-label' in styles
    assert '.diagnosis-agent-decision-copy > strong' in styles
    assert ".diagnosis-agent-sessions-actions > * {\n    width: auto;" in styles
    assert "min-inline-size: 44px" in styles
    assert "min-block-size: 44px" in styles
    assert "font-size: 13px" in styles
    assert "font-size: 11px" in styles
    assert "@media (prefers-reduced-motion: reduce)" in styles
    body_rule_start = styles.index(".diagnosis-agent-event p,")
    body_rule = styles[body_rule_start:styles.index("}", body_rule_start)]
    assert "font-size: 13px" in body_rule

    run_contract(
        r'''
        const fs = require('fs');
        const vm = require('vm');
        global.window = { setTimeout: () => 0, clearTimeout: () => {}, location: { search: '', hash: '' } };
        global.document = { addEventListener: () => {}, getElementById: () => null };
        global.localStorage = { setItem: () => {}, getItem: () => null };
        global.fetch = async () => ({ ok: true, status: 200, json: async () => ({}) });
        vm.runInThisContext(fs.readFileSync('static/js/components/agent-chat.js', 'utf8'));
        const workbench = window.DiagnosisAgentWorkbench;
        const scope = { scope_type: 'service', cluster_name: 'prod', namespace: 'orders', service_name: 'orders' };
        const assertSummary = (expected, planCount, evidenceCount, reportCount) => {
          const summary = workbench.__test.resultSummary();
          if (summary.label !== expected || summary.planCount !== planCount || summary.evidenceCount !== evidenceCount || summary.reportCount !== reportCount) throw new Error('fact-driven result summary mismatch for ' + expected);
        };
        workbench.__test.reset({ scope });
        assertSummary('等待问题描述', 0, 0, 0);
        workbench.state.problem = 'CPU high';
        assertSummary('等待开始诊断', 0, 0, 0);
        workbench.state.loading = true;
        assertSummary('Agent 正在分析', 0, 0, 0);
        workbench.state.plan = { steps: [{ action_id: 'action-1' }] };
        assertSummary('Agent 正在分析', 1, 0, 0);
        workbench.state.loading = false;
        assertSummary('计划已生成，等待证据', 1, 0, 0);
        workbench.__test.applyEvidence({ evidence_items: [{ evidence_id: 'evidence-1', summary: 'CPU 88%', target_snapshot: {}, attributes: {} }] });
        assertSummary('初步结论，待生成报告', 1, 1, 0);
        workbench.__test.applyReports({ status: 'generated', reports: [{ report_id: 'report-1', status: 'generated', report_json: '{}' }] });
        assertSummary('正式报告已生成', 1, 1, 1);
        const complete = workbench.__test.taskStages();
        if (!complete.every(item => item.complete) || !complete[5].current) throw new Error('fully completed task did not keep report as the current completed stage');
        '''
    )


def test_cpu_task9_plan_response_action_state_and_six_stage_contract():
    """CPU Task 9: the plan response is immediately actionable before another SSE poll."""
    run_contract(
        r'''
        const fs = require('fs');
        const vm = require('vm');
        global.window = { setTimeout: () => 0, clearTimeout: () => {}, location: { search: '', hash: '' } };
        global.document = { addEventListener: () => {}, getElementById: () => null };
        global.localStorage = { setItem: () => {}, getItem: () => null, removeItem: () => {} };
        global.fetch = async () => ({ ok: true, status: 200, json: async () => ({}) });
        vm.runInThisContext(fs.readFileSync('static/js/components/agent-chat.js', 'utf8'));
        const workbench = window.DiagnosisAgentWorkbench;
        const scope = { scope_type: 'pod', cluster_name: 'prod', namespace: 'orders', pod_name: 'orders-7cc5', container_name: 'app' };
        workbench.__test.reset({ scope });
        workbench.__test.applyPlanResponse({
          plan: { steps: [{ action_id: 'action-profiler', plan_step_id: 'step-profiler', source_id: 'profiler_cpu', requires_confirmation: true, risk_level: 'medium', params: { duration: 30, event: 'cpu' } }] },
          execution_events: [
            { sequence_no: 41, type: 'evidence', action_id: 'action-jvm', run_id: 'run-jvm', payload: { summary: 'JVM overview' } },
            { sequence_no: 42, type: 'need_confirmation', action_id: 'action-profiler', payload: { reason: 'CPU profiling can consume resources' } }
          ],
          pending_confirmation: { action_id: 'action-profiler', risk_level: 'medium', reason: 'CPU profiling can consume resources' }
        });
        if (workbench.state.events.length !== 2 || !workbench.__test.pendingConfirmation('action-profiler')) throw new Error('plan execution events were not applied immediately');
        if (workbench.__test.actionStatus('action-profiler').state !== 'pending') throw new Error('pending profiler state was not retained');
        if (workbench.__test.taskStages().map(stage => stage.label).join('|') !== '问题分析|诊断计划|自动执行|待确认|Evidence|诊断报告') throw new Error('six diagnostic stages are missing');
        workbench.__test.addEvent({ sequence_no: 43, type: 'tool_start', action_id: 'action-profiler', run_id: 'run-profiler', payload: { run_id: 'run-profiler' } });
        if (workbench.__test.actionStatus('action-profiler').state !== 'running' || workbench.__test.actionStatus('action-profiler').run_id !== 'run-profiler') throw new Error('running profiler state or run id was lost');
        workbench.__test.addEvent({ sequence_no: 44, type: 'evidence', action_id: 'action-profiler', run_id: 'run-profiler', payload: { summary: 'CPU flame graph' } });
        if (workbench.__test.actionStatus('action-profiler').state !== 'terminal' || workbench.__test.pendingConfirmation('action-profiler')) throw new Error('terminal evidence did not close confirmation state');
        if (workbench.__test.cpuEvidenceLabel({ evidence_type: 'cpu_profile' }) !== 'CPU 采样') throw new Error('CPU evidence label is not explicit');
        if (workbench.__test.profilerMetadata(workbench.state.plan.steps[0]).duration !== '30s') throw new Error('persisted profiler metadata was not rendered');
        '''
    )


def test_cpu_task9_frontend_accessibility_evidence_report_and_demo_contract():
    agent = (ROOT / "static/js/components/agent-chat.js").read_text(encoding="utf-8")
    report = (ROOT / "static/js/components/diagnosis-report.js").read_text(encoding="utf-8")
    css = (ROOT / "static/css/components/diagnosis.css").read_text(encoding="utf-8")
    demo = (ROOT / "static/demo.html").read_text(encoding="utf-8")

    for label in ("JVM 概览", "热点线程", "线程堆栈", "GC 摘要", "CPU 采样"):
        assert label in agent
    for label in ("问题分析", "诊断计划", "自动执行", "待确认", "Evidence", "诊断报告"):
        assert label in agent
    assert "采样运行中" in agent
    assert "CPU 折叠栈（.collapsed）" in agent
    assert "HTML CPU flame graph" not in agent
    assert "data/profiler/{run_id}/arthas-profiler-" in agent
    assert "role', 'tablist'" in agent
    assert "aria-selected" in agent and "aria-controls" in agent and "role', 'tabpanel'" in agent
    assert "role', 'status'" in agent and "role', 'alert'" in agent
    assert "missing_evidence" in report
    assert "CPU 采样证据缺失，当前置信度最高 70%" in report
    assert "root_causes" in report and "exclusions" in report and "evidence_ids" in report
    assert "details" in report and "summary" in report
    assert ".diagnosis-agent-profiler-card" in css
    assert "transition: border-color 180ms" in css
    assert "prefers-reduced-motion" in css
    assert 'href="/?tab=agent"' in demo
    assert "自动采集、Profiler确认、Evidence、报告" in demo


def test_cpu_blocked_plan_steps_use_authoritative_state_and_suppress_actions():
    run_contract(
        r'''
        const fs = require('fs');
        const vm = require('vm');
        class FakeNode {
          constructor(tagName) { this.tagName = String(tagName || '').toUpperCase(); this.children = []; this.attributes = {}; this.handlers = {}; this.className = ''; this.disabled = false; this._text = ''; }
          get textContent() { return this._text + this.children.map(child => child.textContent || '').join(''); }
          set textContent(value) { this._text = String(value); this.children = []; }
          appendChild(child) { this.children.push(child); return child; }
          setAttribute(name, value) { this.attributes[name] = String(value); }
          getAttribute(name) { return Object.prototype.hasOwnProperty.call(this.attributes, name) ? this.attributes[name] : null; }
          removeAttribute(name) { delete this.attributes[name]; }
          addEventListener(name, handler) { this.handlers[name] = handler; }
        }
        const classes = node => String(node.className || '').split(/\s+/);
        const walk = (node, predicate, found = []) => { if (predicate(node)) found.push(node); (node.children || []).forEach(child => walk(child, predicate, found)); return found; };
        global.window = { setTimeout: () => 0, clearTimeout: () => {}, location: { search: '', hash: '' } };
        global.document = { addEventListener: () => {}, getElementById: () => null, createElement: tag => new FakeNode(tag) };
        global.localStorage = { setItem: () => {}, getItem: () => null, removeItem: () => {} };
        global.fetch = async () => ({ ok: true, status: 200, json: async () => ({}) });
        vm.runInThisContext(fs.readFileSync('static/js/components/agent-chat.js', 'utf8'));
        const workbench = window.DiagnosisAgentWorkbench;
        workbench.__test.reset({ scope: { scope_type: 'pod', cluster_name: 'prod', namespace: 'orders', pod_name: 'orders-7cc5' }, problem: 'CPU high' });
        workbench.state.plan = { steps: [
          { action_id: 'ready-display-only', title: 'Ready CPU fact', risk_level: 'low', execution_state: 'ready', display: { execution_state: 'blocked', blocking_reason_code: 'capability_unavailable' } },
          { action_id: 'blocked-thread-top', title: 'Top CPU threads', risk_level: 'low', execution_state: 'blocked', blocking_reason_code: 'capability_unavailable', display: { execution_state: 'ready', blocking_reason_code: 'risk_policy_conflict' } },
          { action_id: 'needs-action', title: 'CPU profiler', risk_level: 'medium', requires_confirmation: true, execution_state: 'ready' }
        ] };
        workbench.__test.addEvent({ sequence_no: 1, type: 'need_action', action_id: 'needs-action', payload: { reason: '运行目标需要处理' } });
        const stages = workbench.__test.taskStages();
        if (stages[2].complete || stages[3].complete) throw new Error('blocked or need_action plan incorrectly completed execution stages');
        const plan = new FakeNode('div');
        workbench.__test.renderPlan(plan);
        const cards = walk(plan, node => classes(node).includes('diagnosis-agent-step'));
        const ready = cards.find(node => node.textContent.includes('Ready CPU fact'));
        const blocked = cards.filter(node => classes(node).includes('diagnosis-agent-step-blocked'));
        if (!ready || !walk(ready, node => node.tagName === 'BUTTON').length) throw new Error('display execution state incorrectly blocked a ready PlanStep');
        if (blocked.length !== 2 || blocked.some(node => !node.textContent.includes('需要处理') || walk(node, child => child.tagName === 'BUTTON').length)) throw new Error('blocked plan card did not suppress confirmation or execution actions');
        if (!blocked[0].textContent.includes('所需诊断能力当前不可用')) throw new Error('blocking reason code was not rendered in Chinese');
        workbench.__test.applyEvidence({ evidence_items: [{ evidence_id: 'top-threads', evidence_type: 'top_cpu_threads', summary: 'hot', target_snapshot: {}, attributes: {} }] });
        const evidence = new FakeNode('div');
        workbench.__test.renderEvidence(evidence);
        if (!evidence.textContent.includes('热点线程')) throw new Error('top_cpu_threads did not render the hotspot thread label');
        '''
    )
