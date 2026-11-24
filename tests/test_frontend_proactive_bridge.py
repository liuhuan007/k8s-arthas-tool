# -*- coding: utf-8 -*-
"""前端联动的源码契约：工具箱探测/清理入口与主动简报 WebSocket 桥接。"""

from pathlib import Path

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


def test_agent_chat_consumes_live_session_updates():
    source = (STATIC / "components" / "agent-chat.js").read_text(encoding="utf-8")

    assert "window.addEventListener('proactive_diagnosis_brief'" in source
    assert "window.addEventListener('agent_session_update'" in source
