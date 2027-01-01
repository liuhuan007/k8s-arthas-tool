"""Contract tests for the permission-scoped diagnosis operations overview.

The production component is plain browser JavaScript. A small DOM harness runs
that real file under Node; no browser, server, credentials or cluster is used.
Session details come only from the existing bundle and reports APIs.
"""
import base64
import json
import pathlib
import shutil
import subprocess

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[1]
JS = ROOT / "static" / "js" / "components" / "diagnosis-overview.js"
CSS = ROOT / "static" / "css" / "components" / "diagnosis-overview.css"


DOM_HARNESS = r"""
class Element {
  constructor(tag = 'div') {
    this.tagName = tag.toUpperCase();
    this.innerHTML = '';
    this.textContent = '';
    this.dataset = {};
    this.attributes = {};
    this.listeners = {};
    this.disabled = false;
    this.classList = { add(){}, remove(){}, toggle(){} };
  }
  setAttribute(name, value) { this.attributes[name] = String(value); }
  addEventListener(name, fn) { (this.listeners[name] ||= []).push(fn); }
  removeEventListener(name, fn) { this.listeners[name] = (this.listeners[name] || []).filter(item => item !== fn); }
  contains(target) { return target === this || (target && target.closest && !!target.closest('[data-action]')); }
  closest(selector) {
    if (selector === '[data-action]' && this.dataset.action) return this;
    return null;
  }
}
const mount = new Element('section');
const document = {
  readyState: 'complete',
  getElementById(id) { return id === 'overview-test' ? mount : null; },
  createElement(tag) { return new Element(tag); },
  querySelectorAll() { return []; },
  addEventListener(){}
};
const window = {
  location: { protocol: 'http:', host: '127.0.0.1:5005' },
  navigateToDiagnosis(section) { calls.push(['section', section]); },
  navigateToTaskCenter(panel) { calls.push(['task-center', panel]); }
};
const calls = [];
let requestCount = 0;
const routes = JSON.parse(process.env.OVERVIEW_ROUTES);
async function safeGet(path, params) {
  if (path.startsWith('/api/')) throw new Error('safeGet already prefixes /api: ' + path);
  requestCount += 1;
  calls.push(['get', path, params || {}]);
  const route = routes[path];
  if (!route) throw new Error('Unexpected API: ' + path);
  if (route.error) throw new Error(route.error);
  return route.data;
}
window.safeGet = safeGet;
global.document = document;
global.window = window;
global.calls = calls;
global.URLSearchParams = URLSearchParams;
global.setTimeout = setTimeout;
"""


def test_production_shell_defaults_to_global_overview_and_opens_saved_session():
    center = (ROOT / "static/js/components/diagnosis-center.js").read_text(encoding="utf-8")
    shell = (ROOT / "static/index.html").read_text(encoding="utf-8")
    navigation = (ROOT / "static/js/app-ui.js").read_text(encoding="utf-8")
    assert "var _activeSection = 'overview';" in center
    assert "overview: true" in center
    assert "renderDiagnosisOperationsOverview" in center
    assert "DiagnosisAgentWorkbench.switchSession" in center
    assert 'id="dc-panel-overview"' in shell
    assert 'id="diagnosisOverviewMount"' in shell
    assert 'diagnosis-overview.css' in shell
    assert 'diagnosis-overview.js' in shell
    assert shell.index("diagnosis-overview.js") < shell.index("diagnosis-center.js")
    assert "overview: 'diagnosis-overview'" in navigation


def run_component(script, routes=None):
    if not JS.exists():
        pytest.fail("diagnosis-overview.js is not implemented yet")
    node = shutil.which("node")
    assert node, "Node.js is required for frontend interaction tests"
    metrics = JS.with_name("diagnosis-metrics.js")
    payload = DOM_HARNESS + f"\nrequire({json.dumps(metrics.as_posix())});\n" + script
    env = {
        "OVERVIEW_ROUTES": json.dumps(routes or {}, ensure_ascii=False),
        "PATH": __import__("os").environ["PATH"],
    }
    result = subprocess.run(
        [node, "-e", payload], cwd=ROOT, env=env,
        text=True, encoding="utf-8", errors="replace", capture_output=True, timeout=20,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    return json.loads(base64.b64decode(result.stdout.strip()).decode("utf-8"))


def empty_routes():
    return {
        "/agent/sessions": {"data": {"success": True, "sessions": []}},
        "/anomaly/events": {"data": {"ok": True, "events": [], "total": 0}},
        "/tasks/diagnosis/history": {"data": {"ok": True, "history": [], "total": 0}},
        "/tasks/runs": {"data": {"runs": [], "total": 0}},
    }


def load_and_render(options="{}"):
    return f"""
const source = require({json.dumps(JS.as_posix())});
(async () => {{
  const api = await window.renderDiagnosisOperationsOverview('overview-test', {options});
  const output = {{ html: mount.innerHTML, calls, requestCount }};
  console.log(Buffer.from(JSON.stringify(output), 'utf8').toString('base64'));
}})().catch(error => {{ console.error(error); process.exit(1); }});
"""


def test_exports_only_explicit_renderer_and_never_auto_initializes():
    source = JS.read_text(encoding="utf-8") if JS.exists() else ""
    assert "window.renderDiagnosisOperationsOverview" in source
    assert "addEventListener('DOMContentLoaded'" not in source
    assert "connStatusBar" not in source
    assert "workspaceTabs" not in source
    assert "ConnectionStore" not in source


def test_real_api_contract_stats_lists_and_navigation():
    routes = {
        "/agent/sessions": {"data": {"success": True, "sessions": [
            {"session_id": "s1", "problem": "订单服务 CPU 升高", "status": "active",
             "current_stage": "need_confirmation", "scene": "diagnosis",
             "scope": {"scope_type": "service", "cluster_name": "prod", "namespace": "mall",
                       "service_name": "order-service"},
             "created_at": "2026-06-20T10:00:00", "updated_at": "2026-06-20T11:00:00"}
        ]}},
        "/anomaly/events": {"data": {"ok": True, "total": 9, "events": [
            {"id": 3, "severity": "critical", "rule_name": "CPU 高", "created_at": "2026-06-20T09:00:00"}
        ]}},
        "/tasks/diagnosis/history": {"data": {"ok": True, "total": 7, "history": [
            {"id": "d1", "capability_name": "线程分析", "status": "running", "started_at": "2026-06-20T08:00:00"},
            {"id": "d2", "capability_name": "已完成诊断", "status": "completed", "created_at": "2026-06-19T08:00:00"}
        ]}},
        "/tasks/runs": {"data": {"total": 2, "runs": [
            {"id": "r1", "task_name": "采集脚本", "status": "pending", "created_at": "2026-06-20T07:00:00"}
        ]}},
    }
    output = run_component(load_and_render(), routes)
    paths = [call[1] for call in output["calls"] if call[0] == "get"]
    assert set(paths) == set(routes)
    assert output["requestCount"] == 4
    html = output["html"]
    for text in ("异常发现", "Scope / 证据采集", "自动规划 / 分析", "HITL", "报告", "验证状态",
                 "CPU 高", "线程分析", "采集脚本", "s1", "订单服务 CPU 升高", "prod / mall / order-service",
                 "进入 AI 诊断", "查看会话状态", "快捷诊断", "场景方案", "诊断历史",
                 "会话级证据", "EvidenceBundle", "会话内确认", "版本化报告", "不作自动判定"):
        assert text in html
    assert 'data-stat="anomalies"' in html and '>9</strong>' in html
    assert 'data-stat="active"' in html and '>2</strong>' in html
    assert "已加载记录中的活跃任务" in html
    assert "已加载会话" in html
    assert "0 条消息" not in html
    for stale in ("暂无接口", "需要接口", "没有证据列表", "没有待确认列表"):
        assert stale not in html
    for fabricated in ('data-stat="evidence"', 'data-stat="hitl"', 'data-stat="reports"', 'data-stat="validation"'):
        assert fabricated not in html
    assert "connStatusBar" not in html and "workspaceTabs" not in html


def session_detail_routes():
    routes = empty_routes()
    routes["/agent/sessions"]["data"]["sessions"] = [{
        "session_id": "session/one", "problem": "CPU 持续升高", "status": "active",
        "current_stage": "need_confirmation", "scene": "diagnosis",
        "scope": {"scope_type": "pod", "cluster_name": "prod", "namespace": "mall", "pod_name": "order-1"},
        "created_at": "2026-06-20T10:00:00", "updated_at": "2026-06-20T11:00:00"
    }]
    routes["/agent/sessions/session%2Fone/bundle"] = {"data": {
        "success": True,
        "bundle": {
            "session_id": "session/one", "status": "active",
            "current_stage": "need_confirmation", "problem": "CPU 持续升高", "evidence_count": 3,
            "evidence_items": [
                {"evidence_id": "ev-1", "evidence_type": "jvm_dashboard", "status": "success",
                 "run_id": "run-1", "time_range": {"start": "2026-06-20T10:10:00", "end": "2026-06-20T10:10:05"}},
                {"evidence_id": "ev-2", "evidence_type": "cpu_profile", "status": "success",
                 "run_id": "run-2", "time_range": {"start": "2026-06-20T10:11:00", "end": "2026-06-20T10:11:30"}}
            ],
            "pending_confirmations": [{
                "action_id": "act-1", "payload": {"risk_level": "medium", "reason": "CPU 采样需要人工确认"}
            }],
            "correlation": {"status": "completed", "evidence_ids": ["ev-1", "ev-2"]},
            "scope_key": "pod|prod|mall|order-1", "exported_at": "2026-06-20T11:00:00"
        }
    }}
    routes["/agent/sessions/session%2Fone/reports"] = {"data": {
        "success": True, "session_id": "session/one", "status": {"status": "generated", "version": 2},
        "reports": [
            {"report_id": "report-1", "session_id": "session/one", "version": 1, "status": "generated"},
            {"report_id": "report-2", "session_id": "session/one", "version": 2, "status": "generated",
             "report_json": {"unresolved_items": [{"code": "missing_evidence"}], "missing_evidence": []}}
        ]
    }}
    return routes


def recovery_routes():
    routes = session_detail_routes()
    routes["/agent/sessions/session%2Fone/bundle"]["data"]["bundle"]["scope"] = {
        "scope_type": "pod", "pod_name": "order-1", "pod_uid": "stable-instance"}
    routes["/agent/sessions/session%2Fone/bundle"]["data"]["bundle"]["evidence_items"].extend([
        {"evidence_id": "ev-remediation", "evidence_type": "task_run", "status": "success",
         "run_id": "run-remediation", "time_range": {"start": "2026-06-20T11:01:00", "end": "2026-06-20T11:01:02"}},
        {"evidence_id": "ev-verification", "evidence_type": "task_run", "status": "success",
         "run_id": "run-verification", "time_range": {"start": "2026-06-20T11:02:00", "end": "2026-06-20T11:02:02"}},
    ])
    routes["/tasks/runs/run-remediation/logs"] = {"data": {"run": {
        "id": "run-remediation", "run_id": "run-remediation", "session_id": "session/one",
        "target": {"pod_name": "order-1", "runtime_target": {"pod_uid": "stable-instance"}},
        "action_id": "action-remediate", "plan_step_id": "step-remediate",
        "capability_name": "授权修复", "status": "success", "exit_code": 0,
        "started_at": "2026-06-20T11:01:00", "finished_at": "2026-06-20T11:01:02",
        "result": {"status": "success"},
    }}}
    routes["/tasks/runs/run-verification/logs"] = {"data": {"run": {
        "id": "run-verification", "run_id": "run-verification", "session_id": "session/one",
        "target": {"pod_name": "order-1", "runtime_target": {"pod_uid": "stable-instance"}},
        "action_id": "action-verify", "plan_step_id": "step-verify",
        "capability_name": "修复后验证", "status": "success", "exit_code": 0,
        "started_at": "2026-06-20T11:02:00", "finished_at": "2026-06-20T11:02:02",
        "result": {"status": "success"},
    }}}
    routes["/tasks/runs/run-remediation/artifacts"] = {"data": {
        "ok": True, "run_id": "run-remediation", "total": 1,
        "artifacts": [{"id": "artifact-remediation", "name": "remediation.txt", "size_bytes": 128}],
    }}
    routes["/tasks/runs/run-verification/artifacts"] = {"data": {
        "ok": True, "run_id": "run-verification", "total": 1,
        "artifacts": [{"id": "artifact-verification", "name": "verification.txt", "size_bytes": 256}],
    }}
    return routes


def recovery_run_response(*, remediation="run-remediation", verification="run-verification", state="completed"):
    return {
        "success": True,
        "run": {
            "session_id": "session/one", "state": state, "plan_id": "plan-recovery",
            "last_sequence_no": 20, "remediation_run_id": remediation,
            "verification_run_id": verification,
        },
        "plan": {"plan_id": "plan-recovery", "steps": [
            {"action_id": "action-remediate", "display": {"intent": "remediation"}},
            {"action_id": "action-verify", "display": {"intent": "recovery_verification"}},
        ]},
        "execution_events": [], "pending_confirmation": None,
    }


def render_observed_session_detail(routes, response):
    return run_component("""
const runResponse = RUN_RESPONSE;
const originalResponse = {ok: true, status: 200, clone(){return {json: async () => runResponse};}};
window.fetch = async (url, options) => {
  calls.push(['post', url, options || {}]);
  return originalResponse;
};
require(SOURCE);
(async () => {
  const api = await window.renderDiagnosisOperationsOverview('overview-test', {});
  const returned = await window.fetch('/api/agent/sessions/session%2Fone/run', {method: 'POST', body: '{"trigger":"start"}'});
  await new Promise(resolve => setTimeout(resolve, 0));
  await mount.listeners.click[0]({
    preventDefault(){}, target: {dataset: {action: 'session-detail', sessionId: 'session/one'},
    closest(){return this;}}
  });
  console.log(Buffer.from(JSON.stringify({html: mount.innerHTML, calls, requestCount,
    responseUnchanged: returned === originalResponse}), 'utf8').toString('base64'));
})().catch(error => { console.error(error); process.exit(1); });
""".replace("SOURCE", json.dumps(JS.as_posix())).replace("RUN_RESPONSE", json.dumps(response)), routes)


def test_observed_run_response_displays_real_recovery_runs_status_evidence_and_artifacts():
    output = render_observed_session_detail(recovery_routes(), recovery_run_response())
    html = output["html"]
    assert output["responseUnchanged"] is True
    assert 'data-recovery-state="passed"' in html
    assert "修复后验证已通过" in html
    assert "修复执行" in html and "验证执行" in html
    assert "run-remediation" in html and "run-verification" in html
    assert "action-remediate" in html and "action-verify" in html
    assert "ev-remediation" in html and "ev-verification" in html
    assert "remediation.txt" in html and "verification.txt" in html
    assert "运行产物" in html and "正式 Evidence" in html
    paths = [call[1] for call in output["calls"] if call[0] == "get"]
    for run_id in ("run-remediation", "run-verification"):
        assert f"/tasks/runs/{run_id}/logs" in paths
        assert f"/tasks/runs/{run_id}/artifacts" in paths
    posts = [call for call in output["calls"] if call[0] == "post"]
    assert len(posts) == 1 and posts[0][2]["method"] == "POST"
    assert output["requestCount"] == 10


@pytest.mark.parametrize("uid", ["", "replacement"])
def test_recovery_does_not_claim_success_across_pod_replacement_or_missing_uid(uid):
    routes = recovery_routes()
    routes["/tasks/runs/run-verification/logs"]["data"]["run"]["target"]["runtime_target"]["pod_uid"] = uid
    html = render_observed_session_detail(routes, recovery_run_response())["html"]
    assert ("复测目标发生变化" if uid else "实例身份待核实") in html
    assert 'data-recovery-state="passed"' not in html


def test_successful_remediation_without_verification_is_need_action_not_closed():
    output = render_observed_session_detail(
        recovery_routes(), recovery_run_response(verification="", state="need_action"),
    )
    html = output["html"]
    assert 'data-recovery-state="need_action"' in html
    assert "修复后验证未执行" in html
    assert "修复运行成功，修复后验证未执行" in html
    assert "修复后验证已通过" not in html
    assert "/tasks/runs/run-verification/logs" not in [call[1] for call in output["calls"]]


def test_failed_verification_never_claims_a_closed_loop():
    routes = recovery_routes()
    routes["/tasks/runs/run-verification/logs"]["data"]["run"].update({
        "status": "failed", "exit_code": 1, "result": {"status": "failed"},
    })
    routes["/agent/sessions/session%2Fone/bundle"]["data"]["bundle"]["evidence_items"][-1]["status"] = "failed"
    html = render_observed_session_detail(routes, recovery_run_response(state="completed_with_gaps"))["html"]
    assert 'data-recovery-state="need_action"' in html
    assert "验证未通过" in html
    assert "修复后验证已通过" not in html


def test_artifacts_do_not_substitute_for_missing_formal_evidence():
    routes = recovery_routes()
    routes["/agent/sessions/session%2Fone/bundle"]["data"]["bundle"]["evidence_items"] = \
        routes["/agent/sessions/session%2Fone/bundle"]["data"]["bundle"]["evidence_items"][:2]
    html = render_observed_session_detail(routes, recovery_run_response())["html"]
    assert 'data-recovery-state="need_action"' in html
    assert "证据不足" in html and "未关联正式 Evidence" in html
    assert "remediation.txt" in html and "verification.txt" in html
    assert "修复后验证已通过" not in html


def test_mismatched_run_session_is_not_used_as_recovery_evidence():
    routes = recovery_routes()
    routes["/tasks/runs/run-remediation/logs"]["data"]["run"]["session_id"] = "other/session"
    html = render_observed_session_detail(routes, recovery_run_response())["html"]
    assert 'data-recovery-state="need_action"' in html
    assert "关联异常" in html and "关联会话不匹配" in html
    assert "修复后验证已通过" not in html


def test_run_response_for_another_session_is_ignored_without_false_empty_success():
    routes = recovery_routes()
    response = recovery_run_response()
    response["run"]["session_id"] = "other/session"
    output = render_observed_session_detail(routes, response)
    assert "本次 run 未关联修复或验证记录" in output["html"]
    assert "修复后验证已通过" not in output["html"]
    assert output["requestCount"] == 6


@pytest.mark.parametrize("field,value", [
    ("result", {"status": "failed"}),
    ("exit_code", 1),
    ("exit_code", ""),
    ("finished_at", ""),
])
def test_incomplete_verification_result_is_not_a_closed_loop(field, value):
    routes = recovery_routes()
    routes["/tasks/runs/run-verification/logs"]["data"]["run"][field] = value
    html = render_observed_session_detail(routes, recovery_run_response())["html"]
    assert 'data-recovery-state="need_action"' in html
    assert "验证未确认成功" in html
    assert "修复后验证已通过" not in html


def test_completed_with_gaps_is_not_presented_as_full_closure():
    html = render_observed_session_detail(
        recovery_routes(), recovery_run_response(state="completed_with_gaps"),
    )["html"]
    assert 'data-recovery-state="need_action"' in html
    assert "诊断仍有缺口" in html
    assert "修复后验证已通过" not in html


def test_missing_expected_action_binding_fails_closed():
    response = recovery_run_response()
    response["plan"]["steps"][0]["action_id"] = ""
    html = render_observed_session_detail(recovery_routes(), response)["html"]
    assert 'data-recovery-state="need_action"' in html
    assert "关联动作未确认" in html
    assert "修复后验证已通过" not in html


def test_report_outage_does_not_hide_real_recovery_runs():
    routes = recovery_routes()
    routes["/agent/sessions/session%2Fone/reports"] = {"error": "reports offline"}
    html = render_observed_session_detail(routes, recovery_run_response())["html"]
    assert "诊断报告暂不可用" in html
    assert 'data-recovery-state="passed"' in html
    assert "run-remediation" in html and "run-verification" in html
    assert "ev-remediation" in html and "ev-verification" in html


def test_older_response_from_previous_plan_cannot_replace_newer_run_binding():
    newer = recovery_run_response()
    older = recovery_run_response(
        remediation="stale-remediation", verification="stale-verification", state="need_action",
    )
    older["run"]["plan_id"] = "plan-old"
    older["run"]["last_sequence_no"] = 10
    older["plan"]["plan_id"] = "plan-old"
    output = run_component("""
const newerResponse = NEWER_RESPONSE;
const olderResponse = OLDER_RESPONSE;
window.fetch = async () => ({ok: true, status: 200, clone(){return {json: async () => currentResponse};}});
let currentResponse = newerResponse;
require(SOURCE);
(async () => {
  await window.renderDiagnosisOperationsOverview('overview-test', {});
  await window.fetch('/api/agent/sessions/session%2Fone/run', {method: 'POST'});
  currentResponse = olderResponse;
  await window.fetch('/api/agent/sessions/session%2Fone/run', {method: 'POST'});
  await mount.listeners.click[0]({
    preventDefault(){}, target: {dataset: {action: 'session-detail', sessionId: 'session/one'},
    closest(){return this;}}
  });
  console.log(Buffer.from(JSON.stringify({html: mount.innerHTML, calls}), 'utf8').toString('base64'));
})().catch(error => { console.error(error); process.exit(1); });
""".replace("SOURCE", json.dumps(JS.as_posix())).replace("NEWER_RESPONSE", json.dumps(newer))
   .replace("OLDER_RESPONSE", json.dumps(older)), recovery_routes())
    assert 'data-recovery-state="passed"' in output["html"]
    assert "stale-remediation" not in output["html"]
    assert "/tasks/runs/stale-remediation/logs" not in [call[1] for call in output["calls"]]


def test_late_observed_run_response_refreshes_selected_session_without_reopening():
    output = run_component("""
const runResponse = RUN_RESPONSE;
window.fetch = async () => ({ok: true, status: 200, clone(){return {json: async () => runResponse};}});
require(SOURCE);
(async () => {
  await window.renderDiagnosisOperationsOverview('overview-test', {});
  await mount.listeners.click[0]({
    preventDefault(){}, target: {dataset: {action: 'session-detail', sessionId: 'session/one'},
    closest(){return this;}}
  });
  if (!mount.innerHTML.includes('本次 run 未关联修复或验证记录')) throw new Error('initial state was not truthful');
  await window.fetch('/api/agent/sessions/session%2Fone/run', {method: 'POST'});
  await new Promise(resolve => setTimeout(resolve, 0));
  await new Promise(resolve => setTimeout(resolve, 0));
  console.log(Buffer.from(JSON.stringify({html: mount.innerHTML, requestCount}), 'utf8').toString('base64'));
})().catch(error => { console.error(error); process.exit(1); });
""".replace("SOURCE", json.dumps(JS.as_posix())).replace("RUN_RESPONSE", json.dumps(recovery_run_response())), recovery_routes())
    assert 'data-recovery-state="passed"' in output["html"]
    assert "修复后验证已通过" in output["html"]
    assert output["requestCount"] == 10


@pytest.mark.parametrize("case", ["linked", "wrong_step", "conflict", "unavailable"])
def test_reopen_recovery_reads_bound_runs_without_executing(case):
    routes = recovery_routes()
    bundle = routes["/agent/sessions/session%2Fone/bundle"]["data"]["bundle"]
    bundle["recovery"] = dict(
        sequence=22, state="history", plan_id="plan-recovery",
        remediation=dict(action_id="action-remediate", plan_step_id="step-remediate", run_id="run-remediation"),
        verification=dict(action_id="action-verify", plan_step_id="step-verify", run_id="run-verification"))
    if case == "wrong_step":
        bundle["recovery"]["verification"]["plan_step_id"] = "wrong"
    if case == "conflict":
        bundle["evidence_items"].append(dict(run_id="run-verification", status="failed", evidence_id="ev-failed"))
    if case == "unavailable":
        bundle["recovery"] = {"state": "unavailable"}
    output = run_component("""
require(SOURCE);
window.scViewRunDetail = async (id, current) => {if (current()) calls.push(['view', id]);};
(async () => {
  await window.renderDiagnosisOperationsOverview('overview-test', {});
  const click = dataset => mount.listeners.click[0]({preventDefault(){},target:{dataset,closest(){return this;}}});
  await click({action:'session-detail',sessionId:'session/one'});
  await click({action:'recovery-detail',role:'verification',runId:'run-verification'});
  console.log(Buffer.from(JSON.stringify({html:mount.innerHTML,calls,requestCount}), 'utf8').toString('base64'));
})().catch(error => { console.error(error); process.exit(1); });
""".replace("SOURCE", json.dumps(JS.as_posix())), routes)
    html = output["html"]
    assert "刷新验证状态" in html and 'data-recovery-state="passed"' not in html
    assert not any(call[0] == "post" for call in output["calls"])
    assert output["requestCount"] == (6 if case == "unavailable" else 10)
    assert {"linked": "两次任务均已成功", "wrong_step": "验证关联异常",
            "conflict": "证据不足", "unavailable": "关联待核实"}[case] in html
    assert (["view", "run-verification"] in output["calls"]) == (case in ("linked", "conflict"))


def open_session_detail(routes):
    return run_component("""
require(SOURCE);
(async () => {
  await window.renderDiagnosisOperationsOverview('overview-test', {});
  await mount.listeners.click[0]({
    preventDefault(){}, target: {dataset: {action: 'session-detail', sessionId: 'session/one'},
    closest(){return this;}}
  });
  console.log(Buffer.from(JSON.stringify({html: mount.innerHTML, calls, requestCount}), 'utf8').toString('base64'));
})().catch(error => { console.error(error); process.exit(1); });
""".replace("SOURCE", json.dumps(JS.as_posix())), routes)


@pytest.mark.parametrize("case", ["current", "stale", "unavailable", "wrong_session", "foreign_report"])
def test_report_decisions_are_scoped_and_separate_from_business_outcomes(case):
    routes = session_detail_routes()
    base = "/agent/sessions/session%2Fone"
    bundle = routes[base + "/bundle"]["data"]["bundle"]
    bundle.update(personal_review=True, recovery=dict(sequence=3, state="history", plan_id="current"))
    row = routes[base + "/reports"]["data"]["reports"][-1]
    row["report_json"].update(
        session_id="other" if case == "foreign_report" else "session/one", report_id=row["report_id"],
        plan_id="old" if case == "stale" else "current", recommendations=["检查 <b>流量</b>"],
        root_causes=[dict(text="线程阻塞", evidence_ids=["ev-1", "missing"], contradicting_evidence_ids=["ev-2"])])
    routes[base + "/incident-review"] = {"error": "unavailable"} if case == "unavailable" else {"data": {
        "success": True, "session_id": "other" if case == "wrong_session" else "session/one",
        "source_session_id": "alert-1", "review": {"change_ref": "OPS-55", "pod": "recovered", "service": "relapsed"}}}
    output = open_session_detail(routes)
    html = output["html"]
    assert ["get", base + "/incident-review", {"view": "summary"}] in output["calls"]
    if case in ("stale", "foreign_report"):
        assert "线程阻塞" not in html and "检查 &lt;b&gt;" not in html
    else:
        assert "部分证据待核实" in html and "反证 ev-2" in html
        assert "检查 &lt;b&gt;流量&lt;/b&gt;" in html and "<b>流量" not in html
    if case in ("unavailable", "wrong_session"):
        assert "调查记录暂不可用" in html and "OPS-55" not in html
    else:
        assert "OPS-55" in html and "/incidents#alert-1" in html
        assert "Pod 指标 · 已恢复" in html and "服务指标 · 故障复发" in html


@pytest.mark.parametrize("case", ["failed", "other_plan", "sparse", "valid"])
def test_cause_shows_only_usable_facts_and_flags_sparse_samples(case):
    routes = session_detail_routes()
    base = "/agent/sessions/session%2Fone"
    bundle = routes[base + "/bundle"]["data"]["bundle"]
    bundle.update(recovery=dict(sequence=3, state="history", plan_id="current"))
    item = bundle["evidence_items"][1]
    item.update(plan_id="old" if case == "other_plan" else "current",
                status="failed" if case == "failed" else "success",
                attributes=dict(headline_top_self_method="app.Work.run", headline_total_samples=12))
    row = routes[base + "/reports"]["data"]["reports"][-1]
    issues = [dict(code="claim_not_observed", field="headline_total_samples", evidence_ids=["ev-2"])]
    row["report_json"].update(session_id="session/one", plan_id="current", report_id=row["report_id"],
                              root_causes=[dict(text="热点候选", evidence_ids=["ev-2"])],
                              unresolved_items=issues if case == "sparse" else [])
    html = open_session_detail(routes)["html"]
    panel = html.split("核对依据 1 条", 1)[1].split("</details>", 1)[0]
    assert ("部分证据待核实" in panel) == (case != "valid")
    assert ("样本不足" in panel) == (case == "sparse")
    assert ("app.Work.run" in panel) == (case in ("sparse", "valid"))


def test_session_metrics_keep_gaps_and_counters_distinct_from_window_rates():
    routes = session_detail_routes()
    base = "/agent/sessions/session%2Fone"
    bundle = routes[base + "/bundle"]["data"]["bundle"]
    bundle.update(personal_review=True)
    for kind, status, attrs in [
        ("cpu_profile_facts", "success", dict(headline_total_samples=120, headline_top_self_percent=32,
                                              headline_top_self_method="app.Foo.<init>")),
        ("top_cpu_threads", "observed", dict(headline_top_thread_name="pool-1", headline_top_thread_cpu_percent=80)),
        ("gc_summary", "success", dict(headline_gc_count=2871, headline_gc_total_ms=99423, headline_deadlock_count=0)),
        ("gc_log_facts", "success", dict(headline_pause_ms_p95=97.5)),
        ("thread_dump_facts", "failed", dict(headline_top_blocked_lock="hidden-lock")),
    ]:
        bundle["evidence_items"].append(dict(evidence_id=kind, evidence_type=kind, status=status, attributes=attrs))
    series = {"metrics": {"p95_ms": dict(before=100, during=400, after=[200, None, 150]),
                          "gc_cpu_ratio": dict(before=.01, during=.4, after=[.2, .04, .01]),
                          "blocked_threads": dict(before=0, during=5, after=[3, 0, 0])},
              "signals": ["signal", "unknown", "not_observed"], "reasons": ["missing_p95_ms"]}
    routes[base + "/incident-review"] = {"data": dict(
        success=True, session_id="session/one", source_session_id="alert",
        review=dict(change_ref="OPS-9", pod_windows=series))}
    html = open_session_detail(routes)["html"]
    for label in ("app.Foo.&lt;init&gt;", "自身样本占比 32%", "总样本 120", "热点线程 pool-1",
                  "累计收集耗时 99423 ms", "死锁 0", "暂停 P95 97.5 ms", "增加 39 个百分点",
                  "减少 62.5%", "增加 5</td>", "仍在 → 缺数据 → 未观察到", "缺少 P95 数据",
                  "200 ms</td><td>缺数据</td><td>150 ms"):
        assert label in html
    assert "hidden-lock" not in html and "Infinity" not in html


def test_session_details_use_real_bundle_and_reports_without_global_rollups():
    output = open_session_detail(session_detail_routes())
    html = output["html"]
    assert "CPU 持续升高" in html
    assert "3 条证据" in html
    assert "jvm_dashboard" in html and "cpu_profile" in html
    assert "run-1" in html and "run-2" in html
    assert "1 个动作待确认" in html
    assert "act-1" in html and "CPU 采样需要人工确认" in html
    assert "报告 v2" in html and "已生成" in html
    assert "存在报告未决项" in html
    assert "修复后验证" in html
    assert "未执行" in html and "need_action" in html
    assert "本次 run 未关联修复或验证记录" in html
    assert "不代表修复效果已验证" in html
    paths = [call[1] for call in output["calls"] if call[0] == "get"]
    assert "/agent/sessions/session%2Fone/bundle" in paths
    assert "/agent/sessions/session%2Fone/reports" in paths
    assert output["requestCount"] == 6
    for fabricated in ('data-stat="evidence"', 'data-stat="hitl"', 'data-stat="reports"', 'data-stat="validation"'):
        assert fabricated not in html


def test_generated_report_without_unresolved_items_is_not_fix_validation():
    routes = session_detail_routes()
    routes["/agent/sessions/session%2Fone/reports"]["data"]["reports"][1]["report_json"] = {
        "unresolved_items": [], "missing_evidence": []
    }
    output = run_component("""
require(SOURCE);
(async () => {
  await window.renderDiagnosisOperationsOverview('overview-test', {});
  await mount.listeners.click[0]({
    preventDefault(){}, target: {dataset: {action: 'session-detail', sessionId: 'session/one'},
    closest(){return this;}}
  });
  console.log(Buffer.from(JSON.stringify(mount.innerHTML, 'utf8')).toString('base64'));
})().catch(error => { console.error(error); process.exit(1); });
""".replace("SOURCE", json.dumps(JS.as_posix())), routes)
    html = output
    assert "报告 v2" in html and "已生成" in html
    assert "报告未列出未决项" in html and "不作自动判定" in html
    assert "不代表修复效果已验证" in html
    assert 'data-stat="validation"' not in html


def test_session_detail_partial_failure_does_not_turn_missing_data_into_zero():
    routes = session_detail_routes()
    routes["/agent/sessions/session%2Fone/bundle"] = {"error": "bundle offline"}
    routes["/agent/sessions/session%2Fone/reports"]["data"]["status"] = {"status": "not_generated", "version": 0}
    routes["/agent/sessions/session%2Fone/reports"]["data"]["reports"] = []
    output = run_component("""
require(SOURCE);
(async () => {
  await window.renderDiagnosisOperationsOverview('overview-test', {});
  await mount.listeners.click[0]({
    preventDefault(){}, target: {dataset: {action: 'session-detail', sessionId: 'session/one'},
    closest(){return this;}}
  });
  console.log(Buffer.from(JSON.stringify(mount.innerHTML, 'utf8')).toString('base64'));
})().catch(error => { console.error(error); process.exit(1); });
""".replace("SOURCE", json.dumps(JS.as_posix())), routes)
    html = output
    assert "会话证据与 HITL 状态暂不可用" in html
    assert "HITL 状态暂不可用" in html
    assert "尚无验证结论" in html
    assert "未生成报告" in html
    assert "证据 · 0 条证据" not in html and "HITL · 0 个动作待确认" not in html
    assert 'data-session-id="session/one"' in html


def test_session_detail_values_are_escaped():
    routes = session_detail_routes()
    routes["/agent/sessions/session%2Fone/bundle"]["data"]["bundle"]["evidence_items"][0]["evidence_type"] = "<img src=x onerror=globalThis.pwned=1>"
    routes["/agent/sessions/session%2Fone/bundle"]["data"]["bundle"]["pending_confirmations"][0]["payload"]["reason"] = "<script>globalThis.pwned=2</script>"
    routes["/agent/sessions/session%2Fone/reports"]["data"]["reports"][1]["report_id"] = '"><svg onload=globalThis.pwned=3>'
    html = run_component("""
require(SOURCE);
(async () => {
  await window.renderDiagnosisOperationsOverview('overview-test', {});
  await mount.listeners.click[0]({
    preventDefault(){}, target: {dataset: {action: 'session-detail', sessionId: 'session/one'},
    closest(){return this;}}
  });
  console.log(Buffer.from(JSON.stringify(mount.innerHTML, 'utf8')).toString('base64'));
})().catch(error => { console.error(error); process.exit(1); });
""".replace("SOURCE", json.dumps(JS.as_posix())), routes)
    assert "<img" not in html and "<script>" not in html and "<svg" not in html
    assert "&lt;img" in html and "&lt;script&gt;" in html and "&lt;svg" in html


def render_session_detail(routes, options="{}"):
    return run_component("""
require(SOURCE);
(async () => {
  await window.renderDiagnosisOperationsOverview('overview-test', OPTIONS);
  await mount.listeners.click[0]({
    preventDefault(){}, target: {dataset: {action: 'session-detail', sessionId: 'session/one'},
    closest(){return this;}}
  });
  console.log(Buffer.from(JSON.stringify({html: mount.innerHTML, calls, requestCount}), 'utf8').toString('base64'));
})().catch(error => { console.error(error); process.exit(1); });
""".replace("SOURCE", json.dumps(JS.as_posix())).replace("OPTIONS", options), routes)


def test_report_failure_preserves_evidence_and_hitl_without_fake_validation():
    routes = session_detail_routes()
    routes["/agent/sessions/session%2Fone/reports"] = {"error": "reports offline"}
    output = render_session_detail(routes)
    html = output["html"]
    assert "3 条证据" in html and "act-1" in html
    assert "诊断报告暂不可用" in html
    assert "验证状态：未获取" in html
    assert "报告 v2" not in html and 'data-stat="validation"' not in html


def test_unparseable_report_is_not_claimed_to_have_no_unresolved_items():
    routes = session_detail_routes()
    routes["/agent/sessions/session%2Fone/reports"]["data"]["reports"][1]["report_json"] = "{broken"
    html = render_session_detail(routes)["html"]
    assert "报告内容不可解析" in html
    assert "验证状态：未获取" in html
    assert "报告未列出未决项" not in html


def test_session_open_still_delegates_exact_id_to_existing_workbench():
    output = run_component("""
require(SOURCE);
(async () => {
  await window.renderDiagnosisOperationsOverview('overview-test', {
    onOpenSession(id) { calls.push(['open-session', id]); }
  });
  mount.listeners.click[0]({
    preventDefault(){}, target: {dataset: {action: 'session', sessionId: 'session/one'},
    closest(){return this;}}
  });
  console.log(Buffer.from(JSON.stringify({calls, requestCount}), 'utf8').toString('base64'));
})().catch(error => { console.error(error); process.exit(1); });
""".replace("SOURCE", json.dumps(JS.as_posix())), session_detail_routes())
    assert ["open-session", "session/one"] in output["calls"]
    assert output["requestCount"] == 4


def test_navigation_delegates_to_existing_center_without_execution_engine():
    output = run_component("""
require(SOURCE);
(async () => {
  await window.renderDiagnosisOperationsOverview('overview-test', {});
  const click = (action) => mount.listeners.click[0]({
    preventDefault(){}, target: {dataset: {action}, closest(){return this;}}
  });
  click('ai'); click('quick'); click('scenario'); click('history'); click('tasks');
  console.log(Buffer.from(JSON.stringify({html: mount.innerHTML, calls, requestCount}), 'utf8').toString('base64'));
})().catch(error => { console.error(error); process.exit(1); });
""".replace("SOURCE", json.dumps(JS.as_posix())), empty_routes())
    navigations = [call for call in output["calls"] if call[0] != "get"]
    assert navigations == [
        ["section", "ai"], ["section", "quick"], ["section", "scenario"],
        ["section", "history"], ["task-center", "runs"],
    ]
    assert "safePost" not in JS.read_text(encoding="utf-8")
    assert "/tasks/diagnosis/execute" not in JS.read_text(encoding="utf-8")


def test_duplicate_render_is_idempotent_but_refresh_requests_new_data():
    output = run_component("""
require(SOURCE);
(async () => {
  await window.renderDiagnosisOperationsOverview('overview-test', {});
  await window.renderDiagnosisOperationsOverview(mount, {});
  if (requestCount !== 4) throw new Error('duplicate initialization fetched data');
  await window.renderDiagnosisOperationsOverview('overview-test', {refresh: true});
  console.log(Buffer.from(JSON.stringify({html: mount.innerHTML, calls, requestCount}), 'utf8').toString('base64'));
})().catch(error => { console.error(error); process.exit(1); });
""".replace("SOURCE", json.dumps(JS.as_posix())), empty_routes())
    assert output["requestCount"] == 8
    assert output["html"].count('data-overview-root="true"') == 1
    assert "暂无诊断会话" in output["html"]
    assert "暂无异常事件" in output["html"]
    assert "暂无活跃任务" in output["html"]


def test_partial_failure_preserves_successes_and_retries_only_failed_source():
    routes = empty_routes()
    routes["/anomaly/events"] = {"error": "网络不可用"}
    output = run_component("""
require(SOURCE);
(async () => {
  await window.renderDiagnosisOperationsOverview('overview-test', {});
  const before = mount.innerHTML;
  mount.listeners.click[0]({
    preventDefault(){}, target: {dataset: {action: 'retry', source: 'anomalies'},
    closest(){return this;}}
  });
  console.log(Buffer.from(JSON.stringify({before, html: mount.innerHTML, calls, requestCount}), 'utf8').toString('base64'));
})().catch(error => { console.error(error); process.exit(1); });
""".replace("SOURCE", json.dumps(JS.as_posix())), routes)
    assert "部分数据加载失败" in output["before"]
    assert "异常事件暂不可用" in output["before"]
    assert "线程分析" not in output["before"]
    assert "重试" in output["before"]
    retries = [call for call in output["calls"] if call[0] == "get" and call[1] == "/anomaly/events"]
    assert len(retries) == 2


def test_all_sources_fail_shows_error_not_false_zero_or_empty_success():
    routes = {path: {"error": "offline"} for path in empty_routes()}
    output = run_component(load_and_render(), routes)
    assert "总览数据加载失败" in output["html"]
    assert "暂不可用" in output["html"]
    assert 'data-stat="anomalies"' not in output["html"]
    assert "进入 AI 诊断" in output["html"]


@pytest.mark.parametrize("field,value", [
    ("rule_name", '<img src=x onerror="globalThis.pwned=1">'),
    ("capability_name", '<script>globalThis.pwned=2</script>'),
    ("session_id", '"><svg onload=globalThis.pwned=3>'),
    ("task_name", '<b>unsafe</b>'),
])
def test_api_text_is_html_escaped(field, value):
    routes = empty_routes()
    routes["/anomaly/events"]["data"]["events"] = [{"id": 1, "rule_name": value}]
    routes["/tasks/diagnosis/history"]["data"]["history"] = [{"id": "d", field: value}]
    routes["/agent/sessions"]["data"]["sessions"] = [{"session_id": value, field: value}]
    routes["/tasks/runs"]["data"]["runs"] = [{"id": "r", field: value}]
    html = run_component(load_and_render(), routes)["html"]
    assert "<script>" not in html and "<img" not in html and "<svg" not in html and "<b>unsafe</b>" not in html
    assert "&lt;script&gt;" in html or "&lt;img" in html or "&lt;svg" in html or "&lt;b&gt;" in html


def test_api_success_false_and_malformed_payload_are_not_treated_as_empty():
    routes = empty_routes()
    routes["/agent/sessions"]["data"] = {"success": False, "error": "拒绝访问"}
    routes["/tasks/runs"]["data"] = {"runs": "not-an-array"}
    html = run_component(load_and_render(), routes)["html"]
    assert "诊断会话暂不可用" in html
    assert "任务运行暂不可用" in html
    assert "部分数据加载失败" in html


def test_component_style_is_responsive_accessible_and_token_based():
    css = CSS.read_text(encoding="utf-8")
    assert "--dio-gap" in css and "var(--a)" in css and "var(--bg1)" in css
    assert "@media (max-width: 760px)" in css
    assert ":focus-visible" in css
    assert "prefers-reduced-motion" in css
    assert "min-height: 44px" in css
    assert "grid-template-columns" in css


def test_javascript_syntax():
    node = shutil.which("node")
    assert node
    subprocess.run([node, "--check", str(JS)], cwd=ROOT, check=True, capture_output=True)


@pytest.mark.parametrize("legacy", [True, False])
def test_unknown_top_cpu_frame_cannot_be_presented_as_verified_cause(legacy):
    routes = session_detail_routes()
    base = "/agent/sessions/session%2Fone"
    bundle = routes[base + "/bundle"]["data"]["bundle"]
    bundle.update(recovery=dict(sequence=3, state="history", plan_id="current"))
    item = bundle["evidence_items"][1]
    item.update(plan_id="current", status="success", evidence_type="cpu_profile",
                attributes=dict(headline_top_self_method="[unknown_Java]",
                                headline_top_self_percent=80, headline_total_samples=100))
    row = routes[base + "/reports"]["data"]["reports"][-1]
    issues = [dict(code="claim_not_observed", field="headline_top_self_method", evidence_ids=["ev-2"])]
    row["report_json"].update(session_id="session/one", plan_id="current", report_id=row["report_id"],
                              root_causes=[dict(text="历史热点候选", evidence_ids=["ev-2"])],
                              unresolved_items=[] if legacy else issues)
    html = open_session_detail(routes)["html"]
    panel = html.split("核对依据 1 条", 1)[1].split("</details>", 1)[0]
    assert "部分证据待核实" in panel
    assert "[unknown_Java]" in panel and "栈顶帧未解析" in panel
    assert "不能确认或排除热点" in panel


def test_rounded_hotspot_share_displays_original_count_and_unverified_warning():
    routes = session_detail_routes()
    base = "/agent/sessions/session%2Fone"
    bundle = routes[base + "/bundle"]["data"]["bundle"]
    bundle.update(recovery=dict(sequence=3, state="history", plan_id="current"))
    item = bundle["evidence_items"][1]
    item.update(plan_id="current", status="success", evidence_type="cpu_profile",
                attributes=dict(headline_top_self_method="app.Work.run",
                                headline_top_self_percent=20.0, headline_top_self_samples=19999,
                                headline_total_samples=100000))
    row = routes[base + "/reports"]["data"]["reports"][-1]
    row["report_json"].update(session_id="session/one", plan_id="current", report_id=row["report_id"],
                              root_causes=[dict(text="热点候选", evidence_ids=["ev-2"])],
                              unresolved_items=[dict(code="claim_not_observed", field="headline_top_self_samples",
                                                     evidence_ids=["ev-2"])])
    panel = open_session_detail(routes)["html"].split("核对依据 1 条", 1)[1].split("</details>", 1)[0]
    assert "自身样本 19999" in panel and "总样本 100000" in panel
    assert "部分证据待核实" in panel and "原始样本数未达到" in panel
