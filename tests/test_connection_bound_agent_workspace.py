"""Contract tests for connection-bound diagnosis agent workspace support."""

import json
import subprocess
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
WORKSPACE_JS = ROOT / 'static' / 'js' / 'components' / 'connection-workspace.js'
AGENT_CHAT_JS = ROOT / 'static' / 'js' / 'components' / 'agent-chat.js'
CONNECTION_STORE_JS = ROOT / 'static' / 'js' / 'core' / 'connection-store.js'
APP_UI_JS = ROOT / 'static' / 'js' / 'app-ui.js'


def get_diagnosis_context(connection):
    script = """
const fs = require('fs');
const vm = require('vm');
const source = fs.readFileSync(process.argv[1], 'utf8');
const connection = JSON.parse(process.argv[2]);
const sandbox = { window: {}, console, setTimeout, clearTimeout };
vm.createContext(sandbox);
vm.runInContext(source, sandbox);
const context = sandbox.window.ConnectionWorkspace.getDiagnosisContext(connection);
process.stdout.write(JSON.stringify(context));
"""
    result = subprocess.run(
        ['node', '-e', script, str(WORKSPACE_JS), json.dumps(connection)],
        check=True,
        capture_output=True,
        text=True,
    )
    return json.loads(result.stdout)


def normalize_context_with_agent_chat(connection):
    script = """
const fs = require('fs');
const vm = require('vm');
const workspaceSource = fs.readFileSync(process.argv[1], 'utf8');
const agentChatSource = fs.readFileSync(process.argv[2], 'utf8');
const connection = JSON.parse(process.argv[3]);
const sandbox = {
  window: {},
  console,
  setTimeout,
  clearTimeout,
  document: { addEventListener() {} },
};
vm.createContext(sandbox);
vm.runInContext(workspaceSource, sandbox);
const context = sandbox.window.ConnectionWorkspace.getDiagnosisContext(connection);
vm.runInContext(agentChatSource, sandbox);
sandbox.window.DiagnosisAgentWorkbench.open(context);
const state = sandbox.window.DiagnosisAgentWorkbench.state;
process.stdout.write(JSON.stringify({ scope: state.scope, runtime_target: state.runtimeTarget }));
"""
    result = subprocess.run(
        ['node', '-e', script, str(WORKSPACE_JS), str(AGENT_CHAT_JS), json.dumps(connection)],
        check=True,
        capture_output=True,
        text=True,
    )
    return json.loads(result.stdout)


def test_agent_tab_follows_monitor_and_is_available_for_pod_connection():
    source = WORKSPACE_JS.read_text(encoding='utf-8')
    tabs_section = source[source.index('function getWorkspaceTabs'):source.index('function resolveWorkspaceTab')]

    assert tabs_section.index("{ id: 'monitor'") < tabs_section.index("{ id: 'agent'")
    assert tabs_section.index("{ id: 'agent'") < tabs_section.index("if (vm.level === 'arthas' && vm.state === 'connected')")


def test_diagnosis_context_uses_pod_scope_without_service_metadata():
    connection = {
        'id': 'prod/orders/orders-7d8f9c',
        'cluster': 'prod',
        'namespace': 'orders',
        'pod': 'orders-7d8f9c',
        'container': 'application',
        'level': 'pod',
        'java_pid': '42',
        'state': 'connected',
    }

    context = get_diagnosis_context(connection)

    assert context['scope']['scope_type'] == 'pod'
    assert 'service_name' not in context['scope']
    assert context['scope']['pod_name'] == 'orders-7d8f9c'
    assert context['scope']['runtime_target'] == {
        'cluster_name': 'prod',
        'namespace': 'orders',
        'pod_name': 'orders-7d8f9c',
        'container_name': 'application',
        'connection_id': 'prod/orders/orders-7d8f9c',
        'level': 'pod',
        'java_pid': '42',
        'status': 'resolved',
        'source': 'connection_pool',
    }
    assert 'runtime_target' not in context


def test_diagnosis_context_keeps_explicit_service_name_as_pod_metadata():
    connection = {
        'id': 'prod/payments/payments-6c9bd',
        'cluster': 'prod',
        'namespace': 'payments',
        'pod': 'payments-6c9bd',
        'container': 'application',
        'serviceName': 'payment-service',
        'level': 'arthas',
        'pid': 99,
        'state': 'connected',
    }

    context = get_diagnosis_context(connection)

    assert context['scope'] == {
        'scope_type': 'pod',
        'cluster_name': 'prod',
        'namespace': 'payments',
        'pod_name': 'payments-6c9bd',
        'container_name': 'application',
        'metadata': {'service_name': 'payment-service'},
        'runtime_target': {
            'cluster_name': 'prod',
            'namespace': 'payments',
            'pod_name': 'payments-6c9bd',
            'container_name': 'application',
            'connection_id': 'prod/payments/payments-6c9bd',
            'level': 'arthas',
            'java_pid': '99',
            'status': 'resolved',
            'source': 'connection_pool',
        },
    }
    assert 'runtime_target' not in context


def test_diagnosis_context_survives_agent_chat_normalization():
    connection = {
        'id': 'prod/orders/orders-7d8f9c',
        'cluster': 'prod',
        'namespace': 'orders',
        'pod': 'orders-7d8f9c',
        'container': 'application',
        'service_name': 'orders-service',
        'level': 'pod',
        'java_pid': '42',
        'state': 'connected',
    }

    normalized = normalize_context_with_agent_chat(connection)

    assert normalized['scope']['scope_type'] == 'pod'
    assert normalized['scope']['container_name'] == 'application'
    assert normalized['scope']['metadata'] == {'service_name': 'orders-service'}
    assert normalized['scope']['runtime_target']['connection_id'] == connection['id']
    assert normalized['runtime_target'] == normalized['scope']['runtime_target']


def test_same_pod_with_different_connection_anchor_resets_active_session():
    script = r"""
const fs = require('fs');
const vm = require('vm');
const workspaceSource = fs.readFileSync(process.argv[1], 'utf8');
const agentChatSource = fs.readFileSync(process.argv[2], 'utf8');
const sandbox = {
  window: {},
  console,
  setTimeout,
  clearTimeout,
  document: { addEventListener() {} },
  localStorage: { setItem() {}, getItem() { return null; }, removeItem() {} },
};
vm.createContext(sandbox);
vm.runInContext(workspaceSource, sandbox);
vm.runInContext(agentChatSource, sandbox);
const connection = id => ({
  id,
  cluster: 'prod',
  namespace: 'orders',
  pod: 'orders-7d8f9c',
  container: 'application',
  level: 'pod',
  state: 'connected',
});
const first = sandbox.window.ConnectionWorkspace.getDiagnosisContext(connection('conn-a'));
const second = sandbox.window.ConnectionWorkspace.getDiagnosisContext(connection('conn-b'));
const workbench = sandbox.window.DiagnosisAgentWorkbench;
workbench.__test.reset(first);
workbench.__test.applySession({ session_id: 'session-a', scope: first.scope });
workbench.open(second);
process.stdout.write(JSON.stringify({
  session_id: workbench.state.sessionId,
  stable_scope: workbench.state.stableScope,
  connection_id: workbench.state.runtimeTarget.connection_id,
}));
"""
    result = subprocess.run(
        ['node', '-e', script, str(WORKSPACE_JS), str(AGENT_CHAT_JS)],
        check=True,
        capture_output=True,
        text=True,
    )

    state = json.loads(result.stdout)
    assert state == {
        'session_id': None,
        'stable_scope': False,
        'connection_id': 'conn-b',
    }


def test_connecting_pod_runtime_keeps_agent_terminal_and_files_tabs_available():
    script = r"""
const fs = require('fs');
const vm = require('vm');
const source = fs.readFileSync(process.argv[1], 'utf8');
const sandbox = { window: {}, console, setTimeout, clearTimeout };
vm.createContext(sandbox);
vm.runInContext(source, sandbox);
const connection = {
  id: 'conn-upgrading',
  cluster: 'prod',
  namespace: 'orders',
  pod: 'orders-7d8f9c',
  container: 'application',
  state: 'arthas_upgrading',
  level: 'pod',
  runtime: { type: 'java', version: '17' },
};
const tabs = ['agent', 'terminal', 'files'].map(tab =>
  sandbox.window.ConnectionWorkspace.resolveTab({ ...connection, tab })
);
process.stdout.write(JSON.stringify(tabs));
"""
    result = subprocess.run(
        ['node', '-e', script, str(WORKSPACE_JS)],
        check=True,
        capture_output=True,
        text=True,
    )

    assert json.loads(result.stdout) == ['agent', 'terminal', 'files']


def test_set_connections_repairs_missing_focus_to_first_connection_or_null():
    script = r"""
const fs = require('fs');
const vm = require('vm');
const source = fs.readFileSync(process.argv[1], 'utf8');
const sandbox = {
  window: {},
  console,
  setInterval,
  clearInterval,
  localStorage: { setItem() {}, getItem() { return null; }, removeItem() {} },
  document: { addEventListener() {} },
  BroadcastChannel: function () { this.postMessage = function () {}; },
};
vm.createContext(sandbox);
vm.runInContext(source, sandbox);
const store = sandbox.window.ConnectionStore;
store.setConnections([{ id: 'old' }]);
store.setFocus('old');
store.setConnections([{ id: 'new-first' }, { id: 'new-second' }]);
const repaired = store.getFocusId();
store.setConnections([]);
process.stdout.write(JSON.stringify({ repaired, empty: store.getFocusId() }));
"""
    result = subprocess.run(
        ['node', '-e', script, str(CONNECTION_STORE_JS)],
        check=True,
        capture_output=True,
        text=True,
    )

    assert json.loads(result.stdout) == {'repaired': 'new-first', 'empty': None}


def test_workspace_render_hides_stale_content_when_focus_connection_is_missing():
    script = r"""
const fs = require('fs');
const vm = require('vm');
const source = fs.readFileSync(process.argv[1], 'utf8');
const elements = {
  wsEmpty: { style: { display: 'none' } },
  wsContent: { style: { display: 'flex' } },
};
const sandbox = {
  window: {},
  console,
  setTimeout,
  clearTimeout,
  document: { getElementById(id) { return elements[id] || null; } },
  ConnectionStore: {
    getFocusId() { return 'missing'; },
    getFocusConnection() { return null; },
    subscribe() {},
  },
};
sandbox.window.ConnectionStore = sandbox.ConnectionStore;
vm.createContext(sandbox);
vm.runInContext(source, sandbox);
sandbox.window.ConnectionWorkspace.render();
process.stdout.write(JSON.stringify({
  empty: elements.wsEmpty.style.display,
  content: elements.wsContent.style.display,
}));
"""
    result = subprocess.run(
        ['node', '-e', script, str(WORKSPACE_JS)],
        check=True,
        capture_output=True,
        text=True,
    )

    assert json.loads(result.stdout) == {'empty': 'flex', 'content': 'none'}


def test_agent_deep_links_and_managed_tab_are_declared():
    source = APP_UI_JS.read_text(encoding='utf-8')

    assert "agent: 'agent'," in source
    assert "'intelligent-diagnosis': 'agent'," in source
    assert "'diagnosis-agent': 'agent'," in source
    assert "'agent'" in source[source.index('const WORKSPACE_MANAGED_TABS'):source.index('function normalizeWorkspaceDeepLinkTab')]


def test_restored_socket_refresh_is_bound_to_current_session():
    script = r"""
const assert = require('node:assert/strict');
const vm = require('node:vm');
const pending = [], handlers = {};
const sandbox = {
  window:{ addEventListener(name, fn) { handlers[name] = fn; } },
  console, setTimeout, clearTimeout, document:{addEventListener(){}},
  localStorage:{setItem(){}, getItem(){return null;}, removeItem(){}},
  fetch(url, opts) {
    assert.equal(opts.method || 'GET','GET');
    return new Promise(resolve => pending.push({url, resolve}));
  }
};
vm.createContext(sandbox);
for (const file of process.argv.slice(1)) vm.runInContext(require('fs').readFileSync(file,'utf8'),sandbox);
const work = sandbox.window.DiagnosisAgentWorkbench;
const target = id => sandbox.window.ConnectionWorkspace.getDiagnosisContext({
  id, cluster:'prod', namespace:'orders', pod:id, container:'app', level:'pod', state:'connected'
});
function select(id) {
  const context=target(id);
  work.open(context);
  work.__test.applySession({session_id:id, scope:context.scope});
}
async function deliver(id) {
  const batch = pending.splice(0);
  assert.equal(batch.length,3);
  for (const {url,resolve} of batch) {
    assert.ok(url.startsWith('/api/agent/sessions/'+id+'/'));
    resolve({ok:true, text:async()=> 'data: {"sequence_no":9,"type":"test"}\n\n',
      json:async()=>({reports:[{report_id:id}],evidence_items:[{evidence_id:id}]})});
  }
  await new Promise(resolve=>setImmediate(resolve));
}
(async()=>{
  handlers.arthas_ws_restored();
  assert.equal(pending.length,0);
  select('pod-a');
  handlers.arthas_ws_restored();
  select('pod-b');
  await deliver('pod-a');
  assert.equal(work.state.sessionId,'pod-b');
  assert.equal(work.state.lastSequence,0);
  assert.equal(work.state.activeReport,null);
  assert.equal(work.state.evidenceItems.length,0);
  handlers.arthas_ws_restored();
  await deliver('pod-b');
  assert.equal(work.state.lastSequence,9);
  assert.equal(work.state.activeReport.report_id,'pod-b');
  assert.equal(work.state.evidenceItems[0].evidence_id,'pod-b');
})().catch(err=>{ console.error(err); process.exitCode=1; });
"""
    subprocess.run(['node', '-e', script, str(WORKSPACE_JS), str(AGENT_CHAT_JS)], check=True, timeout=15)
