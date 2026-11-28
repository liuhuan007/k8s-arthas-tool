# -*- coding: utf-8 -*-
"""MCP 双通道治理单测：allowlist 过滤、Token user_id 强制注入、resources 鉴权。

不连接真实集群，也不读写真实令牌表；仅验证调用路径上的授权与作用域约束。
"""

import asyncio
import json
import urllib.error
from types import SimpleNamespace

import pytest
from flask import request as flask_request

import api.mcp_proxy as proxy
import api.mcp_standard as standard
from server import app
from services import mcp_server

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


def _stub_token_owner(monkeypatch, entry):
    def fetch_one(query, params=()):
        if "FROM mcp_tokens" in query:
            return entry
        if "FROM users" in query:
            return {
                "id": entry["user_id"],
                "username": "active-owner",
                "auth_source": "local",
                "status": "active",
            }
        return None

    monkeypatch.setattr(proxy.db(), "fetch_one", fetch_one)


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


def test_standard_call_tool_injects_trusted_identity_for_hub_tool(monkeypatch):
    captured = {}

    async def fake_execute(name, arguments):
        captured["name"] = name
        captured["args"] = dict(arguments)
        captured["identity"] = mcp_server.get_trusted_mcp_identity()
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
    assert captured["identity"] == {"user_id": TOKEN_USER, "registration_id": entry["id"]}
    assert captured["args"] == {"session_id": "s1", "summary": "x"}


def test_standard_governed_tool_injects_authenticated_registration(monkeypatch):
    captured = {}

    async def fake_execute(name, arguments):
        captured["name"] = name
        captured["args"] = dict(arguments)
        captured["identity"] = mcp_server.get_trusted_mcp_identity()
        return "ok"

    monkeypatch.setattr(standard, "execute_tool", fake_execute)
    monkeypatch.setattr(standard, "current_user", SimpleNamespace(id=TOKEN_USER))
    entry = _entry(allowed=("profiler_cpu",), id=42)
    monkeypatch.setattr(
        standard, "_authorized_token",
        lambda payload, tool_name="", resolve_target=True: (entry, {"connection_id": None}, None),
    )

    with app.test_request_context(
        "/api/mcp/v1/tools/profiler_cpu/call",
        method="POST",
        json={
            "token_id": 1, "session_id": "s1", "action_id": "a1",
            "user_id": 999, "registration_id": 999, "connection_id": "forged",
        },
    ):
        response = standard.call_tool.__wrapped__("profiler_cpu")

    assert response.status_code == 200
    assert captured["name"] == "profiler_cpu"
    assert captured["identity"] == {"user_id": TOKEN_USER, "registration_id": 42}
    assert captured["args"] == {"session_id": "s1", "action_id": "a1"}


def test_proxy_rejects_unusable_token_owner(monkeypatch):
    entry = _entry()

    def fetch_one(query, params=()):
        if "FROM mcp_tokens" in query:
            return entry
        if "FROM users" in query:
            return owner
        return None

    monkeypatch.setattr(proxy.db(), "fetch_one", fetch_one)
    monkeypatch.setattr(proxy.db(), "update", lambda *args, **kwargs: None)
    monkeypatch.setattr(proxy, "_token_is_expired", lambda item: False)

    for owner, status in (
        (None, 401),
        ({"id": TOKEN_USER, "username": "inactive", "auth_source": "local", "status": "inactive"}, 401),
        ({"id": TOKEN_USER, "username": "system:proactive-diagnosis", "auth_source": "system", "status": "inactive"}, 401),
    ):
        with app.test_client() as client:
            response = client.post("/mcp/tok", json=_rpc("tools/list"))
        assert response.status_code == status


def test_proxy_lists_allowlisted_governed_tools_without_live_upstream(monkeypatch):
    entry = _entry(allowed=("profiler_cpu",), id=42)
    _stub_token_owner(monkeypatch, entry)
    monkeypatch.setattr(proxy.db(), "update", lambda *args, **kwargs: None)
    monkeypatch.setattr(proxy, "_token_is_expired", lambda item: False)
    monkeypatch.setattr(
        proxy,
        "_resolve_token_connection",
        lambda item: pytest.fail("tool discovery must not require a live Pod"),
    )
    monkeypatch.setattr(
        proxy,
        "_fetch_native_tool_definitions",
        lambda *args, **kwargs: pytest.fail(
            "governed-only discovery must not require an upstream"
        ),
    )

    with app.test_client() as client:
        response = client.post("/mcp/tok", json=_rpc("tools/list"))

    assert response.status_code == 200
    tools = response.get_json()["result"]["tools"]
    governed = next(tool for tool in tools if tool["name"] == "profiler_cpu")
    assert set(governed["inputSchema"]["properties"]) == {
        "session_id", "action_id", "confirmed",
    }
    assert "executionParametersSchema" not in governed


def test_proxy_governed_route_does_not_require_live_pod(monkeypatch):
    entry = _entry(allowed=("profiler_cpu",), id=42)
    captured = {}

    async def fake_execute(name, arguments):
        captured["name"] = name
        return json.dumps({"status": "failed", "reason_code": "diagnosis_context_invalid"})

    _stub_token_owner(monkeypatch, entry)
    monkeypatch.setattr(proxy.db(), "update", lambda *args, **kwargs: None)
    monkeypatch.setattr(proxy, "_token_is_expired", lambda item: False)
    monkeypatch.setattr(
        proxy,
        "_resolve_token_connection",
        lambda item: pytest.fail("governed requests must resolve their persisted action target"),
    )
    monkeypatch.setattr(mcp_server, "execute_tool", fake_execute)

    with app.test_client() as client:
        response = client.post("/mcp/tok", json=_rpc("tools/call", {
            "name": "profiler_cpu",
            "arguments": {"session_id": "s1", "action_id": "a1"},
        }))

    assert response.status_code == 200
    assert captured["name"] == "profiler_cpu"
    result = response.get_json()["result"]
    assert json.loads(result["content"][0]["text"])["reason_code"] == "diagnosis_context_invalid"


def test_proxy_governed_tool_executes_locally_with_authenticated_registration(monkeypatch):
    captured = {}

    async def fake_execute(name, arguments):
        captured["name"] = name
        captured["args"] = dict(arguments)
        captured["identity"] = mcp_server.get_trusted_mcp_identity()
        return json.dumps({"status": "running", "run_id": "run-1"})

    def unexpected_upstream(*args, **kwargs):
        raise AssertionError("governed tools must not be forwarded to stdio")

    monkeypatch.setattr(mcp_server, "execute_tool", fake_execute)
    monkeypatch.setattr(proxy, "_fetch_native_tool_definitions", unexpected_upstream)
    entry = _entry(allowed=("profiler_cpu",), id=42)

    response = _call_proxy(_rpc("tools/call", {
        "name": "profiler_cpu",
        "arguments": {"session_id": "s1", "action_id": "a1", "confirmed": False},
    }), entry)

    assert response.status_code == 200
    result = response.get_json()["result"]
    assert json.loads(result["content"][0]["text"])["run_id"] == "run-1"
    assert captured["name"] == "profiler_cpu"
    assert captured["identity"] == {"user_id": TOKEN_USER, "registration_id": 42}
    assert captured["args"] == {"session_id": "s1", "action_id": "a1", "confirmed": False}

    captured.clear()
    response = _call_proxy(_rpc("tools/call", {
        "name": "profiler_cpu",
        "arguments": {
            "session_id": "s1", "action_id": "a1", "confirmed": False,
            "user_id": 999, "registration_id": 999, "connection_id": "forged",
        },
    }), entry)
    assert response.status_code == 403
    assert response.get_json()["error"]["reason_code"] == "governed_action_required"
    assert captured == {}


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


def test_proxy_tools_call_injects_trusted_token_identity(monkeypatch):
    captured = {}

    async def fake_execute(name, arguments):
        captured["name"] = name
        captured["args"] = dict(arguments)
        captured["identity"] = mcp_server.get_trusted_mcp_identity()
        return "ok"

    monkeypatch.setattr(mcp_server, "execute_tool", fake_execute)
    entry = _entry(allowed=("diagnosis_submit_analysis",))

    response = _call_proxy(_rpc("tools/call", {
        "name": "diagnosis_submit_analysis",
        "arguments": {"session_id": "s1", "summary": "x"},
    }), entry)

    assert response.status_code == 200
    assert captured["name"] == "diagnosis_submit_analysis"
    assert captured["identity"] == {"user_id": TOKEN_USER, "registration_id": entry["id"]}
    assert captured["args"] == {"session_id": "s1", "summary": "x"}

    captured.clear()
    response = _call_proxy(_rpc("tools/call", {
        "name": "diagnosis_submit_analysis",
        "arguments": {"session_id": "s1", "user_id": 999, "summary": "x"},
    }), entry)
    assert response.status_code == 403
    assert response.get_json()["error"]["reason_code"] == "governed_action_required"
    assert captured == {}


def test_evidence_hub_schemas_hide_user_id():
    tools = {tool["name"]: tool for tool in mcp_server.TOOLS if tool["name"] in mcp_server._EVIDENCE_HUB_TOOLS}
    assert set(tools) == {
        "diagnosis_list_sessions",
        "diagnosis_get_evidence_bundle",
        "diagnosis_get_scope_context",
        "diagnosis_submit_analysis",
    }
    for tool in tools.values():
        assert "user_id" not in tool["inputSchema"].get("properties", {})


def test_registration_discovery_returns_only_public_tool_metadata(monkeypatch):
    tool = {
        "name": "profiler_cpu",
        "description": "CPU sample",
        "inputSchema": {
            "type": "object",
            "properties": {"connection_id": {"type": "string"}, "confirmed": {"type": "boolean"}},
            "required": ["connection_id"],
        },
        "executionParametersSchema": {
            "type": "object",
            "properties": {
                "duration": {"type": "integer", "const": 30},
                "event": {"type": "string", "const": "cpu"},
            },
            "required": ["duration", "event"],
            "additionalProperties": False,
        },
        "connection_id": "internal-connection",
        "token": "internal-token",
    }
    row = _entry(allowed=("profiler_cpu",), created_at="2026-01-01", last_used_at=None)
    monkeypatch.setattr(proxy.db(), "fetch_all", lambda *args, **kwargs: [row])
    monkeypatch.setattr(proxy, "_known_mcp_tool_definitions", lambda: {"profiler_cpu": tool})

    registration = proxy.list_user_mcp_registrations(TOKEN_USER)[0]

    assert registration["tools"] == [{
        **proxy.public_mcp_tool_definition(tool),
        "source_revision_digest": proxy.mcp_source_revision_digest(row, tool),
        "executionParametersSchema": tool["executionParametersSchema"],
    }]
    assert "connection_id" not in registration["tools"][0]
    assert "connection_id" not in registration["tools"][0]["inputSchema"]["properties"]
    assert registration["tools"][0]["inputSchema"]["required"] == []


def test_malformed_tool_name_is_rejected_without_set_membership_error(monkeypatch):
    entry = _entry()
    with app.test_request_context("/mcp/tok", method="POST", json=_rpc("tools/call", {
        "name": ["profiler_cpu"],
        "arguments": {},
    })):
        # Malformed tool calls stay on the local deny path and never trigger
        # connection resolution or native upstream forwarding.
        assert proxy._is_local_only_mcp_request(entry) is True
        response = proxy._proxy_post("http://127.0.0.1:1/mcp", flask_request, token_entry=entry)
    assert response.status_code == 403
    assert proxy._tool_is_allowed(entry, {"name": "profiler_cpu"}) is False


def test_direct_evidence_hub_call_fails_closed_without_trusted_identity(monkeypatch):
    monkeypatch.setattr(
        "services.agent_harness.evidence_hub.get_evidence_hub",
        lambda: pytest.fail("untrusted calls must not access evidence"),
    )
    result = json.loads(asyncio.run(mcp_server.execute_tool(
        "diagnosis_list_sessions", {"user_id": 999},
    )))
    assert result["status"] == "failed"
    assert result["reason_code"] == "trusted_identity_required"


def test_evidence_hub_uses_trusted_identity_and_ignores_forged_user_id(monkeypatch):
    seen = {}

    class _Hub:
        def list_sessions_summary(self, user_id, limit=20):
            seen.update(user_id=user_id, limit=limit)
            return []

    monkeypatch.setattr("services.agent_harness.evidence_hub.get_evidence_hub", lambda: _Hub())
    with mcp_server.trusted_mcp_identity(TOKEN_USER, 42):
        result = json.loads(asyncio.run(mcp_server.execute_tool(
            "diagnosis_list_sessions", {"user_id": 999},
        )))
    assert result == []
    assert seen == {"user_id": TOKEN_USER, "limit": 20}


def test_proxy_evidence_hub_failure_does_not_expose_internal_details(monkeypatch):
    sensitive_error = "provider rejected key sk-live-secret at 10.20.30.40"

    def fail_execute(name, arguments):
        raise RuntimeError(sensitive_error)

    monkeypatch.setattr("services.mcp_server._execute_evidence_hub_tool", fail_execute)
    entry = _entry(allowed=("diagnosis_submit_analysis",))

    response = _call_proxy(_rpc("tools/call", {
        "name": "diagnosis_submit_analysis",
        "arguments": {"session_id": "s1", "summary": "x"},
    }), entry)

    assert response.status_code == 200
    body = response.get_data(as_text=True)
    assert sensitive_error not in body
    assert "10.20.30.40" not in body
    assert "sk-live-secret" not in body
    result = response.get_json()["result"]
    assert result["structuredContent"]["reason_code"] == "evidence_hub_failed"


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


@pytest.mark.parametrize("method", ["resources/list", "resources/read"])
@pytest.mark.parametrize("user_id", [None, 0, "not-an-id"])
def test_proxy_resources_fail_closed_without_valid_token_user(monkeypatch, method, user_id):
    entry = _entry(user_id=user_id)
    monkeypatch.setattr(
        "services.agent_harness.evidence_hub.get_evidence_hub",
        lambda: pytest.fail("invalid token identity must not reach EvidenceHub"),
    )
    params = {"uri": "diagnosis://sessions/own/evidence-bundle"} if method == "resources/read" else {}

    response = _call_proxy(_rpc(method, params), entry)

    assert response.status_code == 403


def test_proxy_protocol_handshake_works_without_live_pod(monkeypatch):
    entry = _entry(allowed=("diagnosis_list_sessions",))
    _stub_token_owner(monkeypatch, entry)
    monkeypatch.setattr(proxy.db(), "update", lambda *args, **kwargs: None)
    monkeypatch.setattr(proxy, "_token_is_expired", lambda item: False)
    monkeypatch.setattr(
        proxy,
        "_resolve_token_connection",
        lambda item: pytest.fail("protocol handshake must not require a live Pod"),
    )

    with app.test_client() as client:
        initialized = client.post("/mcp/tok", json=_rpc("initialize", {
            "protocolVersion": "2025-06-18",
            "capabilities": {},
            "clientInfo": {"name": "holmesgpt", "version": "0.47"},
        }))
        notified = client.post("/mcp/tok", json=_rpc("notifications/initialized", rpc_id=None))

    assert initialized.status_code == 200
    result = initialized.get_json()["result"]
    assert result["protocolVersion"] == "2025-06-18"
    assert result["serverInfo"]["name"] == "arthas-diagnosis"
    assert "tools" in result["capabilities"]
    assert notified.status_code == 202


@pytest.mark.parametrize("method", ["resources/list", "resources/read"])
def test_proxy_resource_requests_still_require_live_pod_resolution(monkeypatch, method):
    entry = _entry(allowed=("diagnosis_list_sessions",))
    _stub_token_owner(monkeypatch, entry)
    monkeypatch.setattr(proxy, "_token_is_expired", lambda item: False)
    monkeypatch.setattr(
        proxy,
        "_resolve_token_connection",
        lambda item: (None, "No Ready Pod is connected"),
    )
    params = {"uri": "diagnosis://sessions/own/evidence-bundle"} if method == "resources/read" else {}

    with app.test_client() as client:
        response = client.post("/mcp/tok", json=_rpc(method, params))

    assert response.status_code == 503
    assert response.get_json()["error"]["code"] == -32002


@pytest.mark.parametrize(
    ("error", "status", "code", "message"),
    [
        (
            urllib.error.HTTPError(
                "http://127.0.0.1:8563/mcp",
                500,
                "Internal Server Error",
                {"Content-Type": "application/json"},
                __import__("io").BytesIO(b'{"error":"secret token at 10.20.30.40"}'),
            ),
            500,
            -32000,
            "Arthas MCP request failed",
        ),
        (
            urllib.error.URLError("secret token at 10.20.30.40"),
            502,
            -32003,
            "Cannot reach Arthas MCP",
        ),
        (
            RuntimeError("secret token at 10.20.30.40"),
            500,
            -32603,
            "Internal proxy error",
        ),
    ],
)
def test_proxy_errors_do_not_expose_internal_details(
    monkeypatch, error, status, code, message,
):
    entry = _entry(allowed=("jvm_dashboard",))
    _stub_token_owner(monkeypatch, entry)
    monkeypatch.setattr(proxy.db(), "update", lambda *args, **kwargs: None)
    monkeypatch.setattr(proxy, "_token_is_expired", lambda item: False)
    monkeypatch.setattr(
        proxy,
        "_resolve_token_connection",
        lambda item: (SimpleNamespace(client=object(), local_port=8563), None),
    )
    monkeypatch.setattr(
        proxy.urllib.request,
        "urlopen",
        lambda *args, **kwargs: (_ for _ in ()).throw(error),
    )

    with app.test_client() as client:
        response = client.post("/mcp/tok", json=_rpc("ping"))

    assert response.status_code == status
    body = response.get_data(as_text=True)
    assert response.get_json()["error"] == {"code": code, "message": message}
    assert "secret token" not in body
    assert "10.20.30.40" not in body


@pytest.mark.parametrize(
    ("function_name", "args"),
    [("_proxy_get", ("http://127.0.0.1:8563/mcp",)), ("_proxy_delete", ("http://127.0.0.1:8563/mcp",))],
)
def test_proxy_transport_http_errors_are_sanitized(monkeypatch, function_name, args):
    error = urllib.error.HTTPError(
        "http://127.0.0.1:8563/mcp",
        502,
        "secret token at 10.20.30.40",
        {"Content-Type": "application/json"},
        __import__("io").BytesIO(b'{"error":"secret token at 10.20.30.40"}'),
    )
    monkeypatch.setattr(
        proxy.urllib.request,
        "urlopen",
        lambda *call_args, **kwargs: (_ for _ in ()).throw(error),
    )
    with app.test_request_context("/mcp/tok", method="DELETE"):
        call_args = args if function_name == "_proxy_get" else (*args, flask_request)
        response = getattr(proxy, function_name)(*call_args)

    assert response.status_code == 502
    assert response.get_data(as_text=True) == "Arthas MCP request failed"
    assert "secret token" not in response.get_data(as_text=True)
    assert error.fp is None or error.fp.closed


def test_proxy_local_tool_exceptions_are_logged_and_sanitized(monkeypatch, caplog):
    sensitive_error = "provider rejected key sk-live-secret at 10.20.30.40"
    entry = _entry(allowed=("profiler_cpu",))

    def fail_execute(name, arguments):
        raise RuntimeError(sensitive_error)

    monkeypatch.setattr(mcp_server, "execute_tool", fail_execute)
    response = _call_proxy(_rpc("tools/call", {
        "name": "profiler_cpu",
        "arguments": {"session_id": "s1", "action_id": "a1"},
    }), entry)

    assert response.status_code == 403
    assert sensitive_error not in response.get_data(as_text=True)
    assert "sk-live-secret" in caplog.text


def test_perf_tool_exception_is_sanitized(monkeypatch):
    entry = _entry(allowed=("arthas_get_dashboard",))
    conn = SimpleNamespace(is_alive=lambda: True)
    monkeypatch.setattr(proxy, "_resolve_token_connection", lambda item: (conn, None))
    monkeypatch.setattr(
        proxy.ArthasCommandExecutor,
        "execute",
        lambda *args, **kwargs: (_ for _ in ()).throw(RuntimeError("secret token at 10.20.30.40")),
    )

    result = proxy._handle_perf_mcp_tool(entry, "arthas_get_dashboard", {})

    assert json.loads(result["content"][0]["text"]) == {
        "error": {
            "status": "failed",
            "reason_code": "tool_execution_failed",
            "message": "工具执行失败，请查看服务端日志。",
        }
    }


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
