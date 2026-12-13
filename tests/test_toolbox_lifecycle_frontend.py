"""工具生命周期前端契约：只编排真实 API 与既有工作台入口。"""
from __future__ import annotations

import json
import pathlib
import re
import shutil
import subprocess

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[1]
COMPONENT = ROOT / "static" / "js" / "components" / "toolbox-lifecycle.js"
STYLES = ROOT / "static" / "css" / "components" / "toolbox-lifecycle.css"
TASK_API = ROOT / "api" / "task_center.py"
TOOLBOX_API = ROOT / "api" / "toolbox.py"
TOOLBOX = ROOT / "static" / "js" / "components" / "toolbox.js"
TASK_CENTER = ROOT / "static" / "js" / "components" / "task-center.js"


@pytest.fixture(scope="module")
def source():
    return COMPONENT.read_text(encoding="utf-8")


def test_component_exports_mountable_async_entry(source):
    assert "window.renderToolboxLifecycle = async function" in source
    assert "mountIdOrElement" in source
    assert "options.onNavigate" in source
    assert "options.apiGet" in source
    assert "options.apiPost" in source
    assert "options.refresh" in source
    assert "refresh: refresh" in source
    assert "destroy: destroy" in source


def test_canonical_library_uses_real_paginated_contract(source):
    assert "'/tasks/script-templates'" in source
    assert "view: 'canonical'" in source
    assert "page: state.page" in source
    assert "page_size: state.pageSize" in source
    assert "params.q = state.query.trim()" in source
    assert "@task_bp.route('/script-templates', methods=['GET'])" in TASK_API.read_text(encoding="utf-8")
    # 不退回会一次返回全部历史行的旧视图。
    assert "safeGet('/tasks/script-templates')" not in source


def test_six_lifecycle_sections_cover_the_complete_ia(source):
    sections = {
        "library": "工具库",
        "intake": "上传 / 校验",
        "distribution": "分发",
        "execution": "执行 / 定时",
        "artifacts": "运行产物",
        "governance": "生命周期治理",
    }
    for key, label in sections.items():
        assert f"key: '{key}'" in source
        assert label in source
    assert "data-lifecycle-nav" in source
    assert "data-lifecycle-section" in source
    assert "aria-current" in source


def test_canonical_totals_explain_history_without_deleting_it(source):
    for field in ("total_records", "legacy_duplicate_count", "total", "duplicate_count"):
        assert field in source
    assert "历史原始行数" in source
    assert "canonical 去重组数" in source
    assert "历史重复行数" in source
    assert "不删除" in source
    assert "DELETE" not in source
    assert "toolboxDeleteTemplate" not in source
    assert "7130" not in source


def test_actions_reuse_existing_toolbox_and_task_center_entrypoints(source):
    for entrypoint in (
        "toolboxUploadBinary",
        "toolboxCreateTemplate",
        "toolboxSyncReferenceCatalog",
        "toolboxVerify",
        "openEditBinaryModal",
        "openDistributeModal",
        "toolboxOpenBatchDistribute",
        "openDistributeHistory",
        "scOpenWizard",
        "scRunTask",
        "scEditTask",
        "scViewRuns",
        "scViewRunDetail",
        "scToggleSchedule",
    ):
        assert entrypoint in source
        assert entrypoint in TOOLBOX.read_text(encoding="utf-8") or entrypoint in TASK_CENTER.read_text(encoding="utf-8")


def test_data_and_mutation_paths_are_existing_routes(source):
    routes = (
        "/tasks/definitions",
        "/tasks/runs",
        "/tasks/schedules",
        "/tasks/tool-packages",
        "/tasks/tool-packages/distributions",
        "/tasks/runs/' + encodeURIComponent(runId) + '/artifacts",
        "/tasks/definitions/' + encodeURIComponent(payload.task_id) + '/run",
        "/toolbox/cleanup-pod",
        "/toolbox/probe-pod",
        "/tasks/batch-distribute",
    )
    for route in routes:
        assert route in source
    task_api = TASK_API.read_text(encoding="utf-8")
    toolbox_api = TOOLBOX_API.read_text(encoding="utf-8")
    for route in (
        "/definitions",
        "/runs",
        "/schedules",
        "/tool-packages",
        "/tool-packages/distributions",
        "/batch-distribute",
    ):
        assert f"@task_bp.route('{route}'" in task_api
    for route in ("/cleanup-pod", "/probe-pod"):
        assert f"@toolbox_bp.route('{route}'" in toolbox_api
    assert "record.package_id" in source
    assert "new WebSocket" not in source
    assert "setInterval" not in source


def test_navigation_payloads_are_explicit_and_overridable(source):
    assert "function navigate(section, payload)" in source
    assert "if (typeof options.onNavigate === 'function')" in source
    for action in (
        "upload_binary",
        "create_template",
        "edit_template",
        "create_task_from_template",
        "verify_package",
        "distribute_package",
        "batch_distribute",
        "cleanup_record",
        "retry_failed",
        "run_task",
        "toggle_schedule",
    ):
        assert f"'{action}'" in source


def test_failed_or_missing_data_never_becomes_a_zero_statistic(source):
    assert "暂无接口数据" in source
    assert "function metricValue(value)" in source
    assert re.search(r"Number\.isFinite\(Number\(value\)\)|Number\.isFinite\(number\)", source)
    assert "state.catalogError" in source
    assert "state.tasksError" in source
    assert "state.runsError" in source
    assert "state.schedulesError" in source
    assert "state.distributionsError" in source
    assert "state.artifactsError" in source
    assert "function checkedApiResult(data)" in source
    assert "data.ok === false" in source
    assert "data.templates || []" not in source
    assert "data.tasks || []" not in source
    assert "data.runs || []" not in source
    assert "data.schedules || []" not in source
    assert "data.artifacts || []" not in source
    assert "|| 0" not in source


def test_unsupported_governance_capabilities_are_explicit(source):
    assert "暂无接口" in source
    for label in ("责任人 / 所有者", "审批流", "产物保留周期", "产物删除"):
        assert label in source


def test_rendering_avoids_untrusted_html_and_unsafe_download_urls(source):
    assert ".innerHTML" not in source
    assert "textContent" in source
    assert "document.createElement" in source
    assert "replaceChildren" in source
    assert "function safeArtifactUrl" in source
    assert "startsWith('/api/tasks/runs/')" in source
    assert "artifacts\\/[^/?#\\\\]+\\/download" in source
    assert "encodeURIComponent" in source
    assert re.search(r"rel:\s*'noopener noreferrer'|\.setAttribute\('rel',\s*'noopener noreferrer'\)", source)
    assert source.count("rel: 'noopener noreferrer'") >= 2


def test_loading_empty_error_and_retry_states_are_rendered(source):
    for status in ("loading", "error", "empty"):
        assert f"'{status}'" in source
    assert "重试" in source
    assert "aria-busy" in source
    assert re.search(r"role:\s*'alert'|\.setAttribute\('role',\s*kind === 'error' \? 'alert' : 'status'\)", source)
    assert re.search(r"role:\s*'status'|\.setAttribute\('role',\s*kind === 'error' \? 'alert' : 'status'\)", source)


def test_component_styles_are_self_contained_responsive_and_accessible():
    css = STYLES.read_text(encoding="utf-8")
    assert ".toolbox-lifecycle" in css
    assert "--tlc-" in css
    assert "@media" in css
    assert ":focus-visible" in css
    assert "prefers-reduced-motion" in css
    assert "color-scheme: dark" in css
    assert "grid-template-columns" in css
    assert "#fff" not in css.lower()


def test_production_toolbox_mounts_lifecycle_and_opens_legacy_forms_on_demand():
    shell = (ROOT / "static" / "index.html").read_text(encoding="utf-8")
    toolbox = TOOLBOX.read_text(encoding="utf-8")
    assert 'id="toolboxLifecycleMount"' in shell
    assert 'id="toolboxLegacyWorkspace"' in shell
    assert "renderToolboxLifecycle('toolboxLifecycleMount'" in toolbox
    assert "window.openToolboxLegacyWorkspace" in toolbox
    assert "legacy.hidden = false" in toolbox


def test_history_failure_retry_reuses_existing_batch_distribution_api(source):
    assert "const record = payload.record || {}" in source
    assert "target_type: 'pods'" in source
    assert "tool_ids: [record.package_id]" in source
    assert "历史分发行不会自动重试" not in source
    assert "arrayField(retryResult, 'results', '批量分发')" in source


def test_production_script_catalog_uses_canonical_metadata():
    toolbox = TOOLBOX.read_text(encoding="utf-8")
    shell = (ROOT / "static" / "index.html").read_text(encoding="utf-8")
    assert "view: 'canonical'" in toolbox
    assert "_scriptCatalogMeta = data" in toolbox
    assert "legacy_duplicate_count" in toolbox
    assert 'id="toolboxScriptCatalogHint"' in shell
    assert "历史重复" in toolbox


def test_component_javascript_has_valid_syntax():
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is not installed")
    result = subprocess.run(
        [node, "--check", str(COMPONENT)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr


def _run_toolbox_behavior(body):
    """Execute the production component with a minimal DOM and injected API."""
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is required for toolbox interaction checks")
    script = r"""
const fs = require('fs');
const vm = require('vm');
const assert = require('assert');
const source = fs.readFileSync(process.argv[1], 'utf8');

function makeElement(id) {
  const node = {
    id, value: '', innerHTML: '', textContent: '', disabled: false,
    style: {}, dataset: {}, options: [], selectedOptions: [],
    isConnected: true, checked: false,
    querySelectorAll() { return []; },
    closest() { return null; },
    setAttribute() {}, removeAttribute() {},
    classList: { add() {}, remove() {}, toggle() {} },
  };
  Object.defineProperty(node, 'selectedOptions', {
    configurable: true,
    get() { return node.options.filter(option => option.value === node.value); },
  });
  return node;
}
const nodes = Object.create(null);
const document = {
  getElementById(id) { return nodes[id] || null; },
  querySelectorAll() { return []; },
  querySelector() { return null; },
  createElement() {
    const node = makeElement('');
    let text = '';
    Object.defineProperty(node, 'textContent', {
      get() { return text; },
      set(value) {
        text = String(value);
        node.innerHTML = text.replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;');
      },
    });
    return node;
  },
  body: { appendChild() {} },
};
const context = {
  document, console, setTimeout, clearTimeout,
  URLSearchParams, AbortController,
  localStorage: { getItem() { return null; }, setItem() {} },
  confirm() { return true; },
  toast() {},
};
context.window = context;
context.addEventListener = function () {};
context.safePost = async function () { return {}; };
context.makeElement = makeElement;
context.nodes = nodes;
context.assert = assert;
vm.runInNewContext(source, context, { filename: process.argv[1] });

const behavior = __BODY__;
const completion = vm.runInNewContext(`(async function () {\n${behavior}\n})()`, context);
completion.catch(error => {
  console.error(error && error.stack || error);
  process.exitCode = 1;
});
"""
    script = script.replace("__BODY__", json.dumps(body))
    result = subprocess.run(
        [node, "-e", script, str(TOOLBOX)],
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )
    if result.returncode:
        pytest.fail(result.stdout + result.stderr)


def _single_probe_dom():
    return r"""
const modal = makeElement('distModal-7');
const cap = makeElement('dist-cap-7');
const artifact = makeElement('dist-artifact-7');
artifact.value = 'linux-arm64';
artifact.options = [
  { value: 'linux-arm64', disabled: false, dataset: { installPath: '/tmp/tool-arm64' } },
  { value: 'linux-x64', disabled: false, dataset: { installPath: '/tmp/tool-x64' } },
];
nodes['distModal-7'] = modal;
nodes['dist-cluster-7'] = makeElement('dist-cluster-7');
nodes['dist-ns-7'] = makeElement('dist-ns-7');
nodes['dist-pod-7'] = makeElement('dist-pod-7');
nodes['dist-ctr-7'] = makeElement('dist-ctr-7');
nodes['dist-path-7'] = makeElement('dist-path-7');
nodes['dist-path-7'].value = '/tmp/tool-arm64';
nodes['dist-cap-7'] = cap;
nodes['dist-artifact-7'] = artifact;
"""


def test_single_probe_ignores_stale_target_response():
    _run_toolbox_behavior(_single_probe_dom() + r"""
const pending = [];
window.safePost = function (url, body) {
  if (url === '/toolbox/probe-pod') {
    return new Promise(resolve => pending.push({ body, resolve }));
  }
  return Promise.resolve({ capability_level: 'pod-only', java_version: '17' });
};
nodes['dist-cluster-7'].value = 'cluster-a';
nodes['dist-ns-7'].value = 'ns-a';
nodes['dist-pod-7'].value = 'pod-a';
nodes['dist-ctr-7'].value = 'container-a';
const first = window.distOnPodChange(7);
await Promise.resolve();
assert.strictEqual(pending.length, 1);

nodes['dist-pod-7'].value = 'pod-b';
nodes['dist-ctr-7'].value = 'container-b';
const second = window.distOnPodChange(7);
await Promise.resolve();
assert.strictEqual(pending.length, 2);

pending[0].resolve({ ok: true, env: {
  arch: 'x86_64', libc: 'glibc', detected_system: 'linux-x64', tmp_avail_kb: 2048,
} });
await first;
assert.strictEqual(artifact.value, 'linux-arm64', '旧 Pod 的探测结果不得改选新 Pod 的制品');
assert.strictEqual(nodes['dist-path-7'].value, '/tmp/tool-arm64');
assert.ok(!cap.innerHTML.includes('pod-a'));

pending[1].resolve({ ok: true, env: {
  arch: 'aarch64', libc: 'musl', detected_system: 'linux-arm64-musl', tmp_avail_kb: 4096,
} });
await second;
assert.ok(cap.innerHTML.includes('linux-arm64-musl'), '当前 Pod 的探测结果应正常展示');
""")


def test_single_probe_ignores_response_from_reopened_modal():
    _run_toolbox_behavior(_single_probe_dom() + r"""
let resolveProbe;
window.safePost = function (url) {
  if (url === '/toolbox/probe-pod') {
    return new Promise(resolve => { resolveProbe = resolve; });
  }
  return Promise.resolve({ capability_level: 'pod-only', java_version: '17' });
};
nodes['dist-cluster-7'].value = 'cluster-a';
nodes['dist-ns-7'].value = 'ns-a';
nodes['dist-pod-7'].value = 'pod-a';
const running = window.distOnPodChange(7);
await Promise.resolve();
nodes['distModal-7'] = makeElement('distModal-7');
resolveProbe({ ok: true, env: {
  arch: 'x86_64', libc: 'glibc', detected_system: 'linux-x64', tmp_avail_kb: 2048,
} });
await running;
assert.strictEqual(artifact.value, 'linux-arm64', '旧模态框的探测结果不得改选新模态框制品');
assert.strictEqual(cap.innerHTML, '', '旧模态框的探测结果不得写入新会话');
""")


def test_unknown_libc_does_not_infer_system_or_change_artifact():
    _run_toolbox_behavior(_single_probe_dom() + r"""
window.safePost = async function (url) {
  if (url === '/toolbox/probe-pod') {
    return { ok: true, env: {
      arch: 'x86_64', libc: 'unknown', detected_system: 'linux-x64', tmp_avail_kb: 2048,
    } };
  }
  return { capability_level: 'pod-only', java_version: '17' };
};
nodes['dist-cluster-7'].value = 'cluster-a';
nodes['dist-ns-7'].value = 'ns-a';
nodes['dist-pod-7'].value = 'pod-a';
await window.distOnPodChange(7);
assert.ok(cap.innerHTML.includes('未知'), '未知 libc 必须显式展示为未知');
assert.ok(!cap.innerHTML.includes('linux-x64'), '未知 libc 不得推断 glibc 系统');
assert.strictEqual(artifact.value, 'linux-arm64', '未知 libc 不得自动切换制品');
assert.strictEqual(nodes['dist-path-7'].value, '/tmp/tool-arm64');
""")


def test_batch_preview_discards_results_when_selected_targets_change():
    _run_toolbox_behavior(r"""
const preview = makeElement('batchEnvPreview');
preview.style.display = 'none';
const btn = makeElement('preview-button');
const label = { getAttribute(name) { return name === 'data-cluster' ? 'cluster-a' : 'ns-a'; } };
const checkbox = { value: 'pod-a', checked: true, closest() { return label; } };
const podList = makeElement('batchPodList');
podList.querySelectorAll = function () { return [checkbox]; };
nodes.batchEnvPreview = preview;
nodes.batchPodList = podList;
nodes.batchNodeList = null;
nodes.batchTargetPod = makeElement('batchTargetPod');
nodes.batchTargetPod.style.display = 'block';
nodes.batchTargetNamespace = makeElement('batchTargetNamespace');
nodes.batchTargetNamespace.style.display = 'none';
nodes.batchTargetLabel = makeElement('batchTargetLabel');
nodes.batchTargetLabel.style.display = 'none';
let resolveProbe;
window.safePost = function () {
  return new Promise(resolve => { resolveProbe = resolve; });
};
const running = window.batchPreviewPodEnv(btn);
await Promise.resolve();
checkbox.value = 'pod-b';
resolveProbe({ ok: true, env: {
  arch: 'x86_64', libc: 'glibc', detected_system: 'linux-x64', tmp_avail_kb: 2048,
} });
await running;
assert.ok(!preview.innerHTML.includes('pod-a'), '目标变化后不得展示旧目标预览');
assert.ok(preview.innerHTML.includes('重新预览'), '目标变化时应提示重新预览');
assert.strictEqual(btn.disabled, false);
""")


def test_batch_retry_binds_each_original_artifact_and_install_path():
    _run_toolbox_behavior(r"""
const modal = makeElement('batchDistModal');
const body = makeElement('batch-body');
modal.querySelector = function () { return body; };
nodes.batchDistModal = modal;
nodes.batchTargetPod = makeElement('batchTargetPod');
nodes.batchTargetPod.style.display = 'block';
nodes.batchTargetNamespace = makeElement('batchTargetNamespace');
nodes.batchTargetNamespace.style.display = 'none';
nodes.batchTargetLabel = makeElement('batchTargetLabel');
nodes.batchTargetLabel.style.display = 'none';
const label = { getAttribute(name) { return name === 'data-cluster' ? 'cluster-a' : 'ns-a'; } };
const checkbox = { value: 'pod-a', checked: true, closest() { return label; } };
const podList = makeElement('batchPodList');
podList.querySelectorAll = function () { return [checkbox]; };
nodes.batchPodList = podList;
nodes.batchNodeList = null;
document.querySelectorAll = function (selector) {
  return selector.includes('batchToolList') ? [{ value: '42' }] : [];
};
const calls = [];
let lastToast = '';
window.toast = function (message) { lastToast = message; };
window.safePost = async function (url, payload) {
  calls.push(JSON.parse(JSON.stringify(payload)));
  if (calls.length === 1) {
    return {
      results: [
        { package_id: 42, artifact_id: 0, cluster_name: 'cluster-a', namespace: 'ns-a',
          pod: 'pod-a', install_path: '/tmp/tool-x64', status: 'failed', error: 'first failure' },
        { package_id: 42, artifact_id: 1, cluster_name: 'cluster-a', namespace: 'ns-a',
          pod: 'pod-b', install_path: '/tmp/tool-arm64', status: 'failed', error: 'second failure' },
        { package_id: 42, artifact_id: null, cluster_name: 'cluster-a', namespace: 'ns-a',
          pod: 'pod-missing', install_path: '/tmp/tool-unknown', status: 'failed', error: 'identity missing' },
        { package_id: 42, artifact_id: 2, cluster_name: 'cluster-a', namespace: '',
          pod: 'pod-no-namespace', install_path: '/tmp/tool-unknown', status: 'failed', error: 'target incomplete' },
      ],
      summary: { success: 0, failed: 4, skipped: 0 },
    };
  }
  return {
    results: payload.targets.map(target => ({
      package_id: 42, artifact_id: payload.artifact_id,
      cluster_name: target.cluster_name, namespace: target.namespace,
      pod: target.pod_name, install_path: payload.install_path, status: 'success',
    })),
    summary: { success: payload.targets.length, failed: 0, skipped: 0 },
  };
};
await window.executeBatchDistribute();
await window.batchRetryFailed(makeElement('retry-button'));
assert.strictEqual(calls.length, 3, '不同 artifact 的失败记录必须分开重试');
assert.strictEqual(calls[1].artifact_id, 0);
assert.strictEqual(calls[1].install_path, '/tmp/tool-x64');
assert.deepStrictEqual(calls[1].targets.map(target => target.pod_name), ['pod-a']);
assert.strictEqual(calls[2].artifact_id, 1);
assert.strictEqual(calls[2].install_path, '/tmp/tool-arm64');
assert.deepStrictEqual(calls[2].targets.map(target => target.pod_name), ['pod-b']);
assert.ok(lastToast.includes('2 条缺少原 artifact_id'), '缺少原 artifact_id 或完整目标的记录应明确提示未自动重试');
assert.ok(body.innerHTML.includes('pod-missing'), '无法自动重试的记录应保留在结果中');
assert.ok(body.innerHTML.includes('pod-no-namespace'), '缺少原 Namespace 的记录不得按 default 猜测后重试');
""")


def test_history_retry_requires_and_submits_original_artifact(source):
    retry_block = source.split("} else if (action === 'retry_failed') {", 1)[1]
    retry_block = retry_block.split("} else if (action === 'batch_distribute'", 1)[0]
    assert "record.artifact_id !== null" in retry_block
    assert "record.artifact_id !== undefined" in retry_block
    assert "String(record.artifact_id).trim() !== ''" in retry_block
    assert "artifact_id: record.artifact_id" in retry_block
    assert "tool_ids: [record.package_id]" in retry_block
