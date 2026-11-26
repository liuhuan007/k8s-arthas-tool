# -*- coding: utf-8 -*-
"""MCP 双通道治理单测：allowlist 过滤、Token user_id 强制注入、resources 鉴权。

不连接真实集群，也不读写真实令牌表；仅验证调用路径上的授权与作用域约束。
"""

import json
from types import SimpleNamespace

import pytest
from flask import request as flask_request

import api.mcp_proxy as proxy
import api.mcp_standard as standard
from server import app

TOKEN_USER = 7


def _entry(allowed=("diagnosis_list_sessions",), **overrides):
    entry = {
        "id": 1,
        "user_id": TOKEN_USER,
        "name": "token",
        "scope_type": "pod",
        "scope_json": json.dumps({
            "scope_type": "pod",
            "cluster_name": "prod",
            "namespace": "order",
            "pod_name": "order-1",
            "container_name": "app",
        }),
        "allowed_tools_json": json.dumps(list(allowed)),
        "is_active": 1,
    }
    entry.update(overrides)
    return entry


def _rpc(method, params=None, rpc_id=1):
    return {"jsonrpc": "2.0", "id": rpc_id, "method": method, "params": params or {}}


def _call_proxy(payload, entry):
    with app.test_request_context("/mcp/tok", method="POST", json=payload):
        return proxy._proxy_post("http://127.0.0.1:1/mcp", flask_request, token_entry=entry)


def test_authorized_token_enforces_owner_active_expiry_and_allowlist(monkeypatch):
    entry = _entry()
    monkeypatch.setattr(standard, "current_user", SimpleNamespace(id=TOKEN_USER))
    monkeypatch.setattr(
        proxy, "get_user_mcp_token",
        lambda user_id, token_id: entry if user_id == TOKEN_USER else None,
    )
    monkeypatch.setattr(proxy, "_token_is_expired", lambda item: False)
    monkeypatch.setattr(
        proxy, "resolve_mcp_token_connection",
        lambda item: ({"connection_id": "conn-1"}, None),
    )

    with app.test_request_context("/"):
        assert standard._authorized_token({})[2][1] == 400
        resolved, resolution, error = standard._authorized_token({"token_id": 1})
        assert error is None
        assert resolved is entry
        assert resolution["connection_id"] == "conn-1"
        assert standard._authorized_token({"token_id": 1}, tool_name="thread_top")[2][1] == 403

        entry["is_active"] = 0
        assert standard._authorized_token({"token_id": 1})[2][1] == 401
        entry["is_active"] = 1

        monkeypatch.setattr(proxy, "_token_is_expired", lambda item: True)
        assert standard._authorized_token({"token_id": 1})[2][1] == 401
        monkeypatch.setattr(proxy, "_token_is_expired", lambda item: False)

        entry["allowed_tools_json"] = "[]"
        assert standard._authorized_token({"token_id": 1})[2][1] == 403

        monkeypatch.setattr(proxy, "get_user_mcp_token", lambda user_id, token_id: None)
        assert standard._authorized_token({"token_id": 1})[2][1] == 404


def test_standard_list_tools_filters_allowlist_and_hides_connection_id(monkeypatch):
    tools = [
        {
            "name": "diagnosis_list_sessions",
            "inputSchema": {
                "properties": {"connection_id": {}, "limit": {}},
                "required": ["connection_id"],
            },
        },
        {"name": "jvm_info", "inputSchema": {"properties": {"connection_id": {}}}},
    ]
    monkeypatch.setattr(standard, "TOOLS", tools)
    entry = _entry()
    monkeypatch.setattr(
        standard, "_authorized_token",
        lambda payload, tool_name="", resolve_target=True: (entry, {"connection_id": "conn-1"}, None),
    )

    with app.test_request_context("/api/mcp/v1/tools?token_id=1"):
        response = standard.list_tools.__wrapped__()

    payload = response.get_json()
    assert [tool["name"] for tool in payload["tools"]] == ["diagnosis_list_sessions"]
    schema = payload["tools"][0]["inputSchema"]
    assert "connection_id" not in schema["properties"]
    assert schema["required"] == []


def test_standard_call_tool_forces_current_user_id_for_hub_tool(monkeypatch):
    captured = {}

    async def fake_execute(name, arguments):
        captured["name"] = name
        captured["args"] = dict(arguments)
        return "ok"

    monkeypatch.setattr(standard, "execute_tool", fake_execute)
    monkeypatch.setattr(standard, "current_user", SimpleNamespace(id=TOKEN_USER))
    entry = _entry(allowed=("diagnosis_submit_analysis",))
    monkeypatch.setattr(
        standard, "_authorized_token",
        lambda payload, tool_name="", resolve_target=True: (entry, {"connection_id": "conn-1"}, None),
    )

    with app.test_request_context(
        "/api/mcp/v1/tools/diagnosis_submit_analysis/call",
        method="POST",
        json={"token_id": 1, "user_id": 999, "session_id": "s1", "summary": "x"},
    ):
        response = standard.call_tool.__wrapped__("diagnosis_submit_analysis")

    assert response.get_json()["tool"] == "diagnosis_submit_analysis"
    assert captured["name"] == "diagnosis_submit_analysis"
    assert captured["args"]["user_id"] == TOKEN_USER
    assert captured["args"]["session_id"] == "s1"
    assert "token_id" not in captured["args"]


def test_standard_analysis_tool_propagates_report_refresh_status(monkeypatch):
    class _Hub:
        def ingest_analysis_feedback(self, session_id, user_id, payload, *, agent_source):
            return {
                "ok": True,
                "report_id": "report-2",
                "report_version": 2,
                "report_status": "generated",
            }

    monkeypatch.setattr("services.agent_harness.evidence_hub.get_evidence_hub", lambda: _Hub())
    monkeypatch.setattr(standard, "current_user", SimpleNamespace(id=TOKEN_USER))
    entry = _entry(allowed=("diagnosis_submit_analysis",))
    monkeypatch.setattr(
        standard, "_authorized_token",
        lambda payload, tool_name="", resolve_target=True: (entry, {"connection_id": "conn-1"}, None),
    )

    with app.test_request_context(
        "/api/mcp/v1/tools/diagnosis_submit_analysis/call",
        method="POST",
        json={"token_id": 1, "session_id": "s1", "summary": "External analysis"},
    ):
        response = standard.call_tool.__wrapped__("diagnosis_submit_analysis")

    assert response.status_code == 200
    result = json.loads(response.get_json()["result"])
    assert result["report_id"] == "report-2"
    assert result["report_version"] == 2
    assert result["report_status"] == "generated"


def test_standard_call_tool_failure_does_not_expose_internal_details(monkeypatch):
    sensitive_error = "provider rejected key sk-live-secret at 10.20.30.40"

    async def fail_execute(name, arguments):
        raise RuntimeError(sensitive_error)

    monkeypatch.setattr(standard, "execute_tool", fail_execute)
    monkeypatch.setattr(standard, "current_user", SimpleNamespace(id=TOKEN_USER))
    entry = _entry(allowed=("jvm_dashboard",))
    monkeypatch.setattr(
        standard, "_authorized_token",
        lambda payload, tool_name="", resolve_target=True: (
            entry,
            {"connection_id": "internal-connection-secret"},
            None,
        ),
    )

    with app.test_request_context(
        "/api/mcp/v1/tools/jvm_dashboard/call",
        method="POST",
        json={"token_id": 1},
    ):
        response = standard.call_tool.__wrapped__("jvm_dashboard")

    assert response[1] == 500
    body = response[0].get_json()
    assert body == {
        "error": {
            "status": "failed",
            "reason_code": "tool_execution_failed",
            "message": "工具执行失败，请查看服务端日志。",
        },
        "tool": "jvm_dashboard",
    }
    assert sensitive_error not in response[0].get_data(as_text=True)
    assert "internal-connection-secret" not in response[0].get_data(as_text=True)


def test_proxy_tools_call_forces_token_user_id(monkeypatch):
    captured = {}

    def fake_execute(name, arguments):
        captured["name"] = name
        captured["args"] = dict(arguments)
        return "ok"

    monkeypatch.setattr("services.mcp_server._execute_evidence_hub_tool", fake_execute)
    entry = _entry(allowed=("diagnosis_submit_analysis",))

    response = _call_proxy(_rpc("tools/call", {
        "name": "diagnosis_submit_analysis",
        "arguments": {"session_id": "s1", "user_id": 999, "summary": "x"},
    }), entry)

    assert response.status_code == 200
    assert captured["name"] == "diagnosis_submit_analysis"
    assert captured["args"]["user_id"] == TOKEN_USER
    assert captured["args"]["session_id"] == "s1"


def test_proxy_tools_call_rejects_tool_outside_allowlist(monkeypatch):
    monkeypatch.setattr(
        "services.mcp_server._execute_evidence_hub_tool",
        lambda name, arguments: pytest.fail("must not execute a non-allowlisted tool"),
    )
    entry = _entry(allowed=("diagnosis_list_sessions",))

    response = _call_proxy(_rpc("tools/call", {"name": "profiler_cpu", "arguments": {}}), entry)

    assert response.status_code == 403
    body = json.loads(response.get_data(as_text=True))
    assert body["error"]["code"] == -32004


def test_proxy_resources_read_scopes_to_token_user(monkeypatch):
    calls = []

    class _FakeHub:
        def get_evidence_bundle(self, session_id, user_id):
            calls.append((session_id, user_id))
            if session_id != "own":
                raise LookupError("not found")
            return {"session_id": session_id, "evidence_count": 0}

    monkeypatch.setattr(
        "services.agent_harness.evidence_hub.get_evidence_hub",
        lambda: _FakeHub(),
    )
    entry = _entry()

    ok = _call_proxy(
        _rpc("resources/read", {"uri": "diagnosis://sessions/own/evidence-bundle"}),
        entry,
    )
    assert ok.status_code == 200
    payload = json.loads(ok.get_data(as_text=True))
    content = json.loads(payload["result"]["contents"][0]["text"])
    assert content["session_id"] == "own"
    assert calls == [("own", TOKEN_USER)]

    foreign = _call_proxy(
        _rpc("resources/read", {"uri": "diagnosis://sessions/foreign/evidence-bundle"}),
        entry,
    )
    assert foreign.status_code == 403

    unknown_uri = _call_proxy(
        _rpc("resources/read", {"uri": "diagnosis://scopes/x/memory"}),
        entry,
    )
    assert unknown_uri.status_code == 403


def test_proxy_resources_list_uses_token_user(monkeypatch):
    seen = {}

    class _FakeHub:
        def list_sessions_summary(self, user_id, limit=20):
            seen["user_id"] = user_id
            seen["limit"] = limit
            return [{"session_id": "own", "problem": "cpu high"}]

    monkeypatch.setattr(
        "services.agent_harness.evidence_hub.get_evidence_hub",
        lambda: _FakeHub(),
    )
    entry = _entry()

    response = _call_proxy(_rpc("resources/list"), entry)

    assert response.status_code == 200
    payload = json.loads(response.get_data(as_text=True))
    resources = payload["result"]["resources"]
    assert resources[0]["uri"] == "diagnosis://sessions/own/evidence-bundle"
    assert seen == {"user_id": TOKEN_USER, "limit": 20}
