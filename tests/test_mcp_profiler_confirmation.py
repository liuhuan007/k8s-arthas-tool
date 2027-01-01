#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""MCP profiler_cpu 确认门与结构化返回契约测试（Phase C / C2）。

MCP 入口此前直接调用 ProfilerWorkflow，绕过了 SafetyGate 对 profiler_cpu 的
中风险确认要求。这些测试锁定：未显式确认不得采样；确认后返回结构化事实。
"""
from __future__ import annotations

import asyncio
import json
import sys
import types

import pytest

import services.mcp_server as mcp_server
from backend.core import profiler as profiler_module

COLLAPSED = (
    "java/lang/Thread.run;com/seeyon/udc/service/OrderService.calcTotal;"
    "com/seeyon/udc/util/Money.round 620\n"
    "java/lang/Thread.run;com/seeyon/udc/repo/OrderDao.findByUser 180\n"
)


class _StubWorkflow:
    def __init__(self, conn, local_file):
        self.conn = conn
        self.local_file = local_file
        self.run_calls = []

    def run(self, **kwargs):
        self.run_calls.append(kwargs)
        return {
            "status": "completed",
            "local_file": self.local_file,
            "message": "ok",
            "thread_facts": None,
        }


@pytest.fixture
def stub_env(monkeypatch, tmp_path):
    collapsed = tmp_path / "cpu.collapsed"
    collapsed.write_text(COLLAPSED, encoding="utf-8")
    holder = {"workflow": None}

    def factory(conn):
        holder["workflow"] = _StubWorkflow(conn, str(collapsed))
        return holder["workflow"]

    monkeypatch.setattr(profiler_module, "ProfilerWorkflow", factory)
    monkeypatch.setattr(mcp_server, "_get_connection", lambda conn_id: object())
    return holder


def _call(tool, arguments):
    return asyncio.run(mcp_server.execute_tool(tool, arguments))


@pytest.mark.parametrize("tool_name", ["profiler_cpu", "thread_dump"])
def test_artifact_tools_refuse_without_authenticated_identity(stub_env, tool_name):
    response_text = _call(tool_name, {
        "connection_id": "c/n/p",
        "session_id": "session-1",
        "action_id": "action-1",
        "confirmed": True,
    })
    response = json.loads(response_text)

    assert response["status"] == "failed"
    assert response["reason_code"] == "trusted_identity_required"
    assert stub_env["workflow"] is None or stub_env["workflow"].run_calls == []


@pytest.mark.parametrize(("tool_name", "arguments"), [
    ("profiler_cpu", {"connection_id": "c/n/p", "confirmed": True}),
    ("thread_dump", {"connection_id": "c/n/p"}),
])
def test_artifact_tools_refuse_without_persisted_diagnosis_context(stub_env, tool_name, arguments):
    response_text = _call(tool_name, arguments)
    response = json.loads(response_text)

    assert response["status"] == "failed"
    assert response["reason_code"] == "diagnosis_context_required"
    assert stub_env["workflow"] is None or stub_env["workflow"].run_calls == []


@pytest.mark.parametrize("tool_name", ["profiler_cpu", "thread_dump"])
def test_artifact_tools_refuse_caller_supplied_identity(stub_env, tool_name):
    response = json.loads(_call(tool_name, {
        "connection_id": "c/n/p",
        "session_id": "session-1",
        "action_id": "action-1",
        "user_id": 9751,
        "registration_id": 9752,
        "confirmed": True,
    }))

    assert response["status"] == "failed"
    assert response["reason_code"] == "trusted_identity_required"
    assert stub_env["workflow"] is None or stub_env["workflow"].run_calls == []


@pytest.mark.parametrize("tool_name", ["profiler_cpu", "thread_dump"])
@pytest.mark.parametrize("override", [
    {"connection_id": "c/other/pod"},
    {"duration": 60},
    {"event": "alloc"},
    {"output_format": "html"},
])
def test_artifact_tools_refuse_caller_overrides(stub_env, tool_name, override):
    arguments = {
        "session_id": "session-1",
        "action_id": "action-1",
        "confirmed": False,
        **override,
    }
    with mcp_server.trusted_mcp_identity(9751, 9752):
        response = json.loads(_call(tool_name, arguments))

    assert response["status"] == "failed"
    assert response["reason_code"] == "tool_arguments_invalid"
    assert stub_env["workflow"] is None or stub_env["workflow"].run_calls == []



def test_unavailable_connection_does_not_expose_internal_identifier(monkeypatch):
    connection_id = "internal-connection-secret"
    monkeypatch.setattr(mcp_server, "_get_connection", lambda conn_id: None)

    response_text = _call("pod_status", {"connection_id": connection_id})
    response = json.loads(response_text)

    assert response["status"] == "need_action"
    assert response["reason_code"] == "connection_unavailable"
    assert connection_id not in response_text
    assert "connection_id" not in response


def test_pod_status_does_not_expose_internal_connection_identifier(monkeypatch):
    connection_id = "internal-connection-secret"

    class _Target:
        cluster_name = "prod"
        namespace = "order"
        pod_name = "order-1"
        container = "app"

    class _Connection:
        target = _Target()

        def is_alive(self):
            return True

        java_pid = "42"
        arthas_version = "3.7.4"

    monkeypatch.setattr(mcp_server, "_get_connection", lambda conn_id: _Connection())

    response_text = _call("pod_status", {"connection_id": connection_id})
    response = json.loads(response_text)

    assert response["alive"] is True
    assert response["java_pid"] == "42"
    assert "connection_id" not in response
    assert connection_id not in response_text


def test_pod_metrics_does_not_expose_process_command_lines(monkeypatch):
    from backend import pod_monitor

    class _Target:
        namespace = "order"
        pod_name = "order-1"
        container = "app"

    class _Connection:
        target = _Target()
        executor = object()

    monkeypatch.setattr(mcp_server, "_get_connection", lambda conn_id: _Connection())
    monkeypatch.setattr(pod_monitor, "collect_pod_snapshot", lambda runner, namespace, pod, container: {
        "container_metrics": {"cgroup_mem_limit_bytes": 1024},
        "top_metrics": {"cpu_millicores": 250, "memory_bytes": 512},
        "processes": [{
            "pid": "42", "cpu": "20%", "mem": "30%",
            "cmd": "java -Dapi.token=sk-live-secret -Dpassword=private-value -jar app.jar",
        }],
    })

    response_text = _call("pod_metrics", {"connection_id": "internal-connection-secret"})
    response = json.loads(response_text)

    assert response["top_processes"] == [{"pid": "42", "cpu": "20%", "mem": "30%"}]
    assert "sk-live-secret" not in response_text
    assert "private-value" not in response_text
    assert "internal-connection-secret" not in response_text


def test_tool_failure_does_not_expose_raw_exception_details(monkeypatch):
    sensitive_error = "provider rejected key sk-live-secret at 10.20.30.40"

    def fail_connection(conn_id):
        raise RuntimeError(sensitive_error)

    monkeypatch.setattr(mcp_server, "_get_connection", fail_connection)

    response_text = _call("pod_status", {"connection_id": "c/n/p"})
    response = json.loads(response_text)

    assert response["status"] == "failed"
    assert response["reason_code"] == "tool_execution_failed"
    assert sensitive_error not in response_text
    assert "sk-live-secret" not in response_text
    assert "10.20.30.40" not in response_text


def test_evidence_hub_failure_does_not_expose_raw_exception_details(monkeypatch):
    sensitive_error = "database failed at private-host with credential secret"

    def fail_query(tool_name, arguments):
        raise RuntimeError(sensitive_error)

    monkeypatch.setattr(mcp_server, "_execute_evidence_hub_tool", fail_query)

    response_text = _call("diagnosis_list_sessions", {})
    response = json.loads(response_text)

    assert response["status"] == "failed"
    assert response["reason_code"] == "evidence_hub_failed"
    assert sensitive_error not in response_text
    assert "private-host" not in response_text
    assert "credential" not in response_text


def test_returned_arthas_failure_does_not_expose_raw_details(monkeypatch):
    from backend.core.arthas_executor import ArthasCommandExecutor

    sensitive_error = "provider rejected key sk-live-secret at 10.20.30.40"
    monkeypatch.setattr(ArthasCommandExecutor, "execute", lambda conn, command: {
        "state": "FAILED",
        "message": sensitive_error,
        "body": sensitive_error,
    })

    response_text = mcp_server.execute_tool_with_connection(object(), "jvm_dashboard", {})
    response = json.loads(response_text)

    assert response["status"] == "failed"
    assert response["reason_code"] == "arthas_command_failed"
    assert sensitive_error not in response_text
    assert "sk-live-secret" not in response_text
    assert "10.20.30.40" not in response_text


def test_successful_arthas_result_preserves_diagnostic_output(monkeypatch):
    from backend.core.arthas_executor import ArthasCommandExecutor

    diagnostic_output = "Thread cpu=42% stack=com.example.OrderService.calc"
    monkeypatch.setattr(ArthasCommandExecutor, "execute", lambda conn, command: {
        "state": "SUCCEEDED",
        "body": diagnostic_output,
    })

    response_text = mcp_server.execute_tool_with_connection(object(), "jvm_dashboard", {})

    assert response_text == diagnostic_output


def test_arthas_confirmation_result_does_not_expose_raw_command(monkeypatch):
    from backend.core.arthas_executor import ArthasCommandExecutor

    sensitive_command = "dashboard -n 1 --private/shared-token"
    monkeypatch.setattr(ArthasCommandExecutor, "execute", lambda conn, command: {
        "state": "REQUIRE_CONFIRM",
        "message": "confirmation required",
        "command": sensitive_command,
        "risk_level": "high",
    })

    response_text = mcp_server.execute_tool_with_connection(object(), "jvm_dashboard", {})
    response = json.loads(response_text)

    assert response["status"] == "needs_confirmation"
    assert response["reason_code"] == "arthas_confirmation_required"
    assert response["risk_level"] == "high"
    assert sensitive_command not in response_text
    assert "shared-token" not in response_text


def test_governed_artifact_failure_does_not_expose_workflow_details(monkeypatch):
    from api import agent as agent_api
    from services.agent_harness import session_store as session_store_module

    sensitive_error = "collection failed at private-host with credential secret"

    def fail_executor(store):
        raise RuntimeError(sensitive_error)

    monkeypatch.setattr(agent_api, "_task8_action_executor", fail_executor)
    monkeypatch.setattr(session_store_module, "get_agent_session_store", lambda: object())
    with mcp_server.trusted_mcp_identity(9751, 9752):
        response_text = _call("profiler_cpu", {
            "session_id": "session-1", "action_id": "action-1", "confirmed": False,
        })
    response = json.loads(response_text)

    assert response["status"] == "failed"
    assert response["reason_code"] == "tool_execution_failed"
    assert sensitive_error not in response_text
    assert "private-host" not in response_text
    assert "credential" not in response_text


def _registered_call_tool(monkeypatch):
    class _Server:
        def __init__(self, name):
            self.handlers = {}

        def list_tools(self):
            def register(handler):
                self.handlers["list_tools"] = handler
                return handler
            return register

        def call_tool(self):
            def register(handler):
                self.handlers["call_tool"] = handler
                return handler
            return register

    class _Value:
        def __init__(self, **values):
            self.__dict__.update(values)

    server_module = types.ModuleType("mcp.server")
    server_module.Server = _Server
    types_module = types.ModuleType("mcp.types")
    types_module.Tool = _Value
    types_module.TextContent = _Value
    monkeypatch.setitem(sys.modules, "mcp.server", server_module)
    monkeypatch.setitem(sys.modules, "mcp.types", types_module)
    return mcp_server.create_mcp_server().handlers["call_tool"]


def test_stdio_mcp_returns_facts_as_structured_content(monkeypatch):
    facts = {"total_samples": 800, "top_self_methods": [{"method": "OrderService.calc", "percent": 77.5}]}
    payload = {"status": "completed", "facts_status": "success", "facts": facts}
    serialized = json.dumps(payload)

    async def execute(name, arguments):
        return serialized

    monkeypatch.setattr(mcp_server, "execute_tool", execute)
    call_tool = _registered_call_tool(monkeypatch)

    content, structured = asyncio.run(call_tool("profiler_cpu", {}))

    assert json.loads(content[0].text) == payload
    assert content[0].text == serialized
    assert structured == payload
    assert structured["facts"] == facts


@pytest.mark.parametrize("diagnostic_output", ["42", "[1,2]", '"diagnostic"', "null"])
def test_stdio_mcp_wraps_non_object_json_without_rewriting_text(monkeypatch, diagnostic_output):
    async def execute(name, arguments):
        return diagnostic_output

    monkeypatch.setattr(mcp_server, "execute_tool", execute)
    call_tool = _registered_call_tool(monkeypatch)

    content, structured = asyncio.run(call_tool("jvm_dashboard", {}))

    assert content[0].text == diagnostic_output
    assert structured == {"format": "text", "result": diagnostic_output}


def test_stdio_mcp_wraps_unstructured_diagnostic_output_without_rewriting_text(monkeypatch):
    diagnostic_output = "Thread cpu=42% stack=com.example.OrderService.calc"

    async def execute(name, arguments):
        return diagnostic_output

    monkeypatch.setattr(mcp_server, "execute_tool", execute)
    call_tool = _registered_call_tool(monkeypatch)

    content, structured = asyncio.run(call_tool("jvm_dashboard", {}))

    assert content[0].text == diagnostic_output
    assert structured == {"format": "text", "result": diagnostic_output}


def test_stdio_mcp_returns_safe_failures_as_structured_content(monkeypatch):
    payload = {
        "status": "failed",
        "reason_code": "tool_execution_failed",
        "message": "工具执行失败，请查看服务端日志。",
    }
    serialized = json.dumps(payload)

    async def execute(name, arguments):
        return serialized

    monkeypatch.setattr(mcp_server, "execute_tool", execute)
    call_tool = _registered_call_tool(monkeypatch)

    content, structured = asyncio.run(call_tool("pod_status", {}))

    assert json.loads(content[0].text) == payload
    assert content[0].text == serialized
    assert structured == payload


def test_stdio_mcp_sanitizes_unexpected_tool_exceptions(monkeypatch):
    sensitive_error = "provider rejected key sk-live-secret at 10.20.30.40"

    async def execute(name, arguments):
        raise RuntimeError(sensitive_error)

    monkeypatch.setattr(mcp_server, "execute_tool", execute)
    call_tool = _registered_call_tool(monkeypatch)

    content, structured = asyncio.run(call_tool("pod_status", {}))

    assert json.loads(content[0].text) == {
        "status": "failed",
        "reason_code": "tool_execution_failed",
        "message": "工具执行失败，请查看服务端日志。",
    }
    assert structured == json.loads(content[0].text)
    assert sensitive_error not in content[0].text


def test_stdio_mcp_sanitizes_governed_result_formatting_failures(monkeypatch):
    monkeypatch.setattr(
        mcp_server,
        "_governed_event_result",
        lambda event: (_ for _ in ()).throw(RuntimeError("internal formatting secret")),
    )
    with mcp_server.trusted_mcp_identity(7, 42):
        result = json.loads(asyncio.run(mcp_server.execute_tool(
            "profiler_cpu", {"session_id": "s1", "action_id": "a1"},
        )))
    assert result["reason_code"] == "tool_execution_failed"
    assert "internal formatting secret" not in json.dumps(result)


def test_stdio_mcp_without_valid_identity_fails_closed(monkeypatch):
    monkeypatch.delenv("MCP_STDIO_USER_ID", raising=False)
    monkeypatch.delenv("MCP_STDIO_REGISTRATION_ID", raising=False)
    call_tool = _registered_call_tool(monkeypatch)

    content, structured = asyncio.run(call_tool(
        "diagnosis_list_sessions", {"user_id": 999},
    ))

    assert json.loads(content[0].text)["reason_code"] == "trusted_identity_required"
    assert structured == json.loads(content[0].text)


def test_runtime_tool_inventory_is_fully_partitioned_by_execution_boundary():
    partitions = {
        "evidence_hub": {
            "diagnosis_list_sessions",
            "diagnosis_get_evidence_bundle",
            "diagnosis_get_scope_context",
            "diagnosis_submit_analysis",
        },
        "governed_artifact": {"profiler_cpu", "thread_dump"},
        "read_only_pod": {"pod_status", "pod_metrics"},
        "legacy_direct_fail_closed": {
            "jvm_dashboard",
            "thread_top",
            "thread_stack",
            "deadlock_detect",
            "memory_info",
            "jvm_info",
            "trace_method",
            "watch_method",
            "jad_class",
            "search_class",
            "stack_trace",
            "monitor_method",
            "execute_arthas",
        },
    }
    runtime_names = {tool["name"] for tool in mcp_server.TOOLS}
    partitioned_names = set().union(*partitions.values())

    assert len(mcp_server.TOOLS) == len(runtime_names) == 21
    assert runtime_names == partitioned_names
    assert sum(map(len, partitions.values())) == len(runtime_names)
    assert partitions["evidence_hub"] == mcp_server._EVIDENCE_HUB_TOOLS
    assert partitions["governed_artifact"] == mcp_server._GOVERNED_ARTIFACT_TOOLS
    assert partitions["legacy_direct_fail_closed"] == mcp_server._DIRECT_EXECUTION_TOOLS
    for tool in mcp_server.TOOLS:
        if tool["name"] in partitions["legacy_direct_fail_closed"]:
            assert "governed_execution_required" in tool["description"] or "MCP 直连已禁用" in tool["description"]


@pytest.mark.parametrize(
    "tool_name",
    [
        "jvm_dashboard",
        "thread_top",
        "thread_stack",
        "deadlock_detect",
        "memory_info",
        "jvm_info",
        "trace_method",
        "watch_method",
        "jad_class",
        "search_class",
        "stack_trace",
        "monitor_method",
        "execute_arthas",
    ],
)
def test_legacy_direct_execution_tools_fail_closed_before_connection_lookup(
    monkeypatch,
    tool_name,
):
    monkeypatch.setattr(
        mcp_server,
        "_get_connection",
        lambda connection_id: pytest.fail("legacy direct tools must not resolve connections"),
    )

    response = json.loads(asyncio.run(mcp_server.execute_tool(
        tool_name,
        {"connection_id": "internal-connection-secret", "command": "thread"},
    )))

    assert response == {
        "status": "need_action",
        "reason_code": "governed_execution_required",
        "message": "该工具只能通过受治理的 Task Center 诊断计划执行，不能从 MCP 直连 Arthas。",
    }
    assert "internal-connection-secret" not in json.dumps(response)


@pytest.mark.parametrize("readable", [False, True])
def test_pod_metrics_keeps_unknown_process_count_and_normalized_throttling(monkeypatch, readable):
    from backend import pod_monitor

    class _Target:
        namespace = "order"
        pod_name = "order-1"
        container = "app"

    class _Connection:
        target = _Target()
        executor = object()

    monkeypatch.setattr(mcp_server, "_get_connection", lambda conn_id: _Connection())
    monkeypatch.setattr(pod_monitor, "collect_pod_snapshot", lambda *a: {
        "container_metrics": {"cgroup_mem_limit_unbounded": True, "cpu_throttled_time": 1250000000,
                              "cpu_nr_throttled": 2, "open_fds": 0},
        "top_metrics": {"cpu_millicores": 0, "memory_bytes": 0},
        "processes": [{"pid": "42", "cpu_ticks": 150}] if readable else [],
        "processes_error": "" if readable else "read failed",
    })
    response = json.loads(_call("pod_metrics", {"connection_id": "internal-connection-secret"}))
    assert response["cpu"] == 0 and response["memory"] == 0
    assert response["process_count"] == (1 if readable else None)
    assert response["process_status"] == ("observed" if readable else "unknown")
    assert response["memory_limit_state"] == "unbounded_at_cgroup"
    assert response["cpu_throttled_time_ns"] == 1250000000
    assert response["cpu_nr_throttled"] == 2 and response["pid1_open_fds"] == 0
    assert response["top_processes"] == ([{"pid": "42", "cpu": None, "mem": None, "cpu_ticks": 150}]
                                          if readable else [])
