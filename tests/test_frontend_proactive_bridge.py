# -*- coding: utf-8 -*-
"""前端联动的源码契约：工具箱探测/清理入口与主动简报 WebSocket 桥接。"""

import json
from pathlib import Path
import shutil
import subprocess

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[1]
STATIC = PROJECT_ROOT / "static" / "js"


def test_toolbox_wires_probe_and_cleanup_endpoints():
    source = (STATIC / "components" / "toolbox.js").read_text(encoding="utf-8")

    assert "safePost('/toolbox/probe-pod'" in source
    assert "safePost('/toolbox/cleanup-pod'" in source
    assert "batchPreviewPodEnv" in source
    assert "batchRetryFailed" in source
    assert "batchCleanupDistributed" in source
    assert "cleanupDistributedRecord" in source
    # 预览必须展示架构 / libc / tmp 余量三个维度
    assert "env.arch" in source
    assert "env.libc" in source
    assert "env.tmp_avail_kb" in source


def test_websocket_client_bridges_proactive_brief_and_session_update():
    source = (STATIC / "core" / "websocket-client.js").read_text(encoding="utf-8")

    assert "const WS_ENABLED = true;" in source
    assert "case 'proactive_diagnosis_brief':" in source
    assert "case 'agent_session_update':" in source
    assert (
        "window.dispatchEvent(new CustomEvent('proactive_diagnosis_brief', { detail: message }))"
        in source
    )
    assert (
        "window.dispatchEvent(new CustomEvent('agent_session_update', { detail: message }))"
        in source
    )


@pytest.mark.skipif(shutil.which("node") is None, reason="Node.js is required")
def test_websocket_client_auth_does_not_read_or_send_session_cookie():
    script = r"""
const fs = require('node:fs');
const vm = require('node:vm');
const source = fs.readFileSync(process.argv[1], 'utf8');
const sockets = [];
const messages = [];
let cookieReads = 0;

class FakeWebSocket {
  static OPEN = 1;
  constructor(url) {
    this.url = url;
    this.readyState = FakeWebSocket.OPEN;
    sockets.push(this);
  }
  send(message) {
    messages.push(JSON.parse(message));
  }
  close() {}
}

const context = {
  window: {
    location: { host: 'arthas.test' },
    addEventListener() {},
    dispatchEvent() {},
  },
  document: {
    readyState: 'complete',
    get cookie() {
      cookieReads += 1;
      return '';
    },
    addEventListener() {},
  },
  WebSocket: FakeWebSocket,
  CustomEvent: class {},
  console: { log() {}, warn() {}, error() {} },
  setInterval() { return 1; },
  clearInterval() {},
  setTimeout() {},
};

vm.runInNewContext(source, context);
sockets[0].onopen();
process.stdout.write(JSON.stringify({ cookieReads, messages, url: sockets[0].url }));
"""
    node = shutil.which("node")
    result = subprocess.run(
        [node, "-e", script, str(STATIC / "core" / "websocket-client.js")],
        capture_output=True,
        text=True,
        timeout=15,
    )

    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == {
        "cookieReads": 0,
        "messages": [{"type": "auth"}],
        "url": "ws://arthas.test/ws",
    }


def test_agent_chat_consumes_live_session_updates():
    source = (STATIC / "components" / "agent-chat.js").read_text(encoding="utf-8")

    assert "window.addEventListener('proactive_diagnosis_brief'" in source
    assert "window.addEventListener('agent_session_update'" in source


@pytest.mark.skipif(shutil.which("node") is None, reason="Node.js is required")
def test_session_update_also_dispatches_proactive_brief_event():
    script = r"""
const fs = require('node:fs');
const vm = require('node:vm');
const source = fs.readFileSync(process.argv[1], 'utf8');
const sockets = [];
const dispatched = [];

class FakeWebSocket {
  static OPEN = 1;
  constructor() {
    this.readyState = FakeWebSocket.OPEN;
    sockets.push(this);
  }
  send() {}
  close() {}
}

class FakeCustomEvent {
  constructor(type, init) {
    this.type = type;
    this.detail = init && init.detail;
  }
}

const context = {
  window: {
    location: { host: 'arthas.test' },
    addEventListener() {},
    dispatchEvent(event) { dispatched.push(event); },
  },
  document: { readyState: 'complete', addEventListener() {} },
  WebSocket: FakeWebSocket,
  CustomEvent: FakeCustomEvent,
  console: { log() {}, warn() {}, error() {} },
  setInterval() { return 1; },
  clearInterval() {},
  setTimeout() {},
  showNotification() {},
};

vm.runInNewContext(source, context);
sockets[0].onopen();
dispatched.length = 0;
sockets[0].onmessage({ data: JSON.stringify({ type: 'agent_session_update', session_id: 'sess-1' }) });

const names = dispatched.map((event) => event.type);
process.stdout.write(JSON.stringify({
  names,
  detail: dispatched.map((event) => event.detail),
}));
"""
    node = shutil.which("node")
    result = subprocess.run(
        [node, "-e", script, str(STATIC / "core" / "websocket-client.js")],
        capture_output=True,
        text=True,
        timeout=15,
    )

    assert result.returncode == 0, result.stderr
    payload = json.loads(result.stdout)
    assert sorted(payload["names"]) == ["agent_session_update", "proactive_diagnosis_brief"]
    assert all(item == {"type": "agent_session_update", "session_id": "sess-1"} for item in payload["detail"])


@pytest.mark.skipif(shutil.which("node") is None, reason="Node.js is required")
def test_websocket_timeout_backoff_and_page_lifecycle():
    script = r"""
const assert = require('node:assert/strict');
const sockets = [], handlers = {}, timeouts = new Map(), intervals = new Map(), errors = [];
let counter = 0;
class Socket {
  static CONNECTING=0; static OPEN=1; static CLOSING=2; static CLOSED=3;
  constructor(url) { this.url=url; this.readyState=0; sockets.push(this); }
  send(data) { this.last=JSON.parse(data); }
  close() { this.readyState=3; this.onclose(); }
  greet() {
    this.readyState=1;
    this.onopen();
    assert.equal(this.last.type,'auth');
    this.onmessage({data:JSON.stringify({type:'system_notification',level:'success'})});
  }
}
const window = {
  location:{protocol:'https:',host:'qa.test'},
  addEventListener(name,fn){ handlers[name]=fn; },
  dispatchEvent(){}, toast(msg){ errors.push(msg); }
};
const context = {window, document:{readyState:'complete'}, WebSocket:Socket, console,
  CustomEvent: class {},
  setTimeout(fn,ms){timeOutCheck(ms);timeouts.set(++counter,{fn,ms});return counter;},
  clearTimeout(id){timeouts.delete(id);},
  setInterval(fn){intervals.set(++counter,fn);return counter;},
  clearInterval(id){intervals.delete(id);}
};
function timeOutCheck(ms){assert.equal(timeouts.size,0);assert.ok(ms>0);}
function tick(){ assert.equal(intervals.size,1); [...intervals.values()][0](); }
function retry(ms){
  assert.equal(timeouts.size,1);
  const timer=[...timeouts.values()][0];
  assert.equal(timer.ms,ms);
  timeouts.clear(); timer.fn();
}
require('node:vm').runInNewContext(require('node:fs').readFileSync(process.argv[1],'utf8'), context);
const api=window.WebSocketClient;
api.connect();
assert.equal(sockets.length,1);
assert.equal(sockets[0].url,'wss://qa.test/ws');
sockets[0].greet();
tick();
assert.equal(sockets[0].last.type,'ping');
tick(); // no pong
assert.equal(api.isConnected(),false);
for (const ms of [1000,2000,4000,8000,16000]) {
  retry(ms);
  tick(); // connection without a welcome
}
assert.equal(errors.length,1);
assert.equal(timeouts.size,0);
handlers.online();
sockets.at(-1).greet();
assert.equal(api.isConnected(),true);
handlers.pagehide();
assert.equal(intervals.size,0);
handlers.pageshow({persisted:true});
sockets.at(-1).greet();
sockets.at(-1).close();
assert.equal(timeouts.size,1);
api.disconnect();
assert.equal(timeouts.size,0);
assert.equal(intervals.size,0);
"""
    subprocess.run(["node", "-e", script, str(STATIC / "core" / "websocket-client.js")],
                   check=True, timeout=15)
