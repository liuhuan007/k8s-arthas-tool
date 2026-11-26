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


def test_profiler_cpu_refuses_without_explicit_confirmation(stub_env):
    response = json.loads(_call("profiler_cpu", {"connection_id": "c/n/p", "duration": 30}))

    assert response["status"] == "needs_confirmation"
    assert response["risk_level"] == "medium"
    assert stub_env["workflow"] is None or stub_env["workflow"].run_calls == []


def test_profiler_cpu_runs_and_returns_structured_facts_when_confirmed(stub_env):
    response = json.loads(_call("profiler_cpu", {
        "connection_id": "c/n/p", "duration": 30, "confirmed": True,
    }))

    call = stub_env["workflow"].run_calls[0]
    assert {k: v for k, v in call.items() if k != "output_dir"} == {
        "duration": 30, "fmt": "collapsed", "mode": "profiler", "event": "cpu",
    }
    assert response["status"] == "completed"
    assert response["facts_status"] == "success"
    facts = response["facts"]
    assert facts["total_samples"] == 800
    assert facts["top_self_methods"][0]["method"] == "com/seeyon/udc/util/Money.round"
    assert facts["top_self_methods"][0]["percent"] == 77.5


def test_profiler_cpu_html_format_returns_artifact_without_facts(stub_env):
    response = json.loads(_call("profiler_cpu", {
        "connection_id": "c/n/p", "confirmed": True, "output_format": "html",
    }))

    assert stub_env["workflow"].run_calls[0]["fmt"] == "html"
    assert "facts" not in response
    assert response["output_format"] == "html"


def test_thread_dump_returns_structured_facts(stub_env, monkeypatch):
    threads = [
        {"id": "11", "name": "worker-A", "state": "BLOCKED",
         "lockName": "java.lang.Object@1a2b3c4d", "lockOwnerId": "22",
         "lockedMonitors": [{"identityHashCode": "5e6f7a8b", "className": "java.lang.Object"}],
         "stackTrace": []},
        {"id": "22", "name": "worker-B", "state": "BLOCKED",
         "lockName": "java.lang.Object@5e6f7a8b", "lockOwnerId": "11",
         "lockedMonitors": [{"identityHashCode": "1a2b3c4d", "className": "java.lang.Object"}],
         "stackTrace": []},
    ]
    from services.evidence_parsers import analyze_thread_dump
    expected = analyze_thread_dump(threads).to_dict()

    class _ThreadWorkflow:
        def __init__(self, conn):
            pass

        def run(self, **kwargs):
            return {
                "status": "completed",
                "local_file": "/tmp/x.html",
                "threads_json_file": "/tmp/x.json",
                "message": "2 线程",
                "thread_facts": expected,
            }

    monkeypatch.setattr(profiler_module, "ProfilerWorkflow", _ThreadWorkflow)

    response = json.loads(_call("thread_dump", {"connection_id": "c/n/p"}))

    assert response["facts"]["deadlock_count"] == 1
    assert set(response["facts"]["deadlock_cycles"][0]["thread_names"]) == {"worker-A", "worker-B"}
    assert response["threads_json"] == "/tmp/x.json"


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
    monkeypatch.setattr(mcp_server, "_get_connection", lambda conn_id: object())
    monkeypatch.setattr(ArthasCommandExecutor, "execute", lambda conn, command: {
        "state": "FAILED",
        "message": sensitive_error,
        "body": sensitive_error,
    })

    response_text = _call("jvm_dashboard", {"connection_id": "c/n/p"})
    response = json.loads(response_text)

    assert response["status"] == "failed"
    assert response["reason_code"] == "arthas_command_failed"
    assert sensitive_error not in response_text
    assert "sk-live-secret" not in response_text
    assert "10.20.30.40" not in response_text


def test_successful_arthas_result_preserves_diagnostic_output(monkeypatch):
    from backend.core.arthas_executor import ArthasCommandExecutor

    diagnostic_output = "Thread cpu=42% stack=com.example.OrderService.calc"
    monkeypatch.setattr(mcp_server, "_get_connection", lambda conn_id: object())
    monkeypatch.setattr(ArthasCommandExecutor, "execute", lambda conn, command: {
        "state": "SUCCEEDED",
        "body": diagnostic_output,
    })

    response_text = _call("jvm_dashboard", {"connection_id": "c/n/p"})

    assert response_text == diagnostic_output


def test_arthas_confirmation_result_does_not_expose_raw_command(monkeypatch):
    from backend.core.arthas_executor import ArthasCommandExecutor

    sensitive_command = "profiler start --output=/private/shared-token"
    monkeypatch.setattr(mcp_server, "_get_connection", lambda conn_id: object())
    monkeypatch.setattr(ArthasCommandExecutor, "execute", lambda conn, command: {
        "state": "REQUIRE_CONFIRM",
        "message": "confirmation required",
        "command": sensitive_command,
        "risk_level": "high",
    })

    response_text = _call("execute_arthas", {
        "connection_id": "c/n/p", "command": sensitive_command,
    })
    response = json.loads(response_text)

    assert response["status"] == "needs_confirmation"
    assert response["reason_code"] == "arthas_confirmation_required"
    assert response["risk_level"] == "high"
    assert sensitive_command not in response_text
    assert "shared-token" not in response_text


@pytest.mark.parametrize(("tool_name", "arguments"), [
    ("profiler_cpu", {"connection_id": "c/n/p", "confirmed": True}),
    ("thread_dump", {"connection_id": "c/n/p"}),
])
def test_artifact_failure_does_not_expose_workflow_details(
    monkeypatch, tool_name, arguments,
):
    sensitive_error = "collection failed at private-host with credential secret"

    class _FailedWorkflow:
        def __init__(self, conn):
            pass

        def run(self, **kwargs):
            return {
                "status": "failed",
                "local_file": "/private/partial-artifact",
                "message": sensitive_error,
                "thread_facts": None,
            }

    monkeypatch.setattr(mcp_server, "_get_connection", lambda conn_id: object())
    monkeypatch.setattr(profiler_module, "ProfilerWorkflow", _FailedWorkflow)

    response_text = _call(tool_name, arguments)
    response = json.loads(response_text)

    assert response["status"] == "failed"
    assert response["reason_code"] == "artifact_collection_failed"
    assert sensitive_error not in response_text
    assert "private-host" not in response_text
    assert "partial-artifact" not in response_text


def test_profiler_parse_failure_does_not_expose_parser_details(stub_env, monkeypatch):
    from services.evidence_parsers import CpuProfileParseError

    sensitive_error = "invalid profile line sk-live-secret from /private/profile"
    sensitive_message = "workflow detail credential secret"
    original_run = _StubWorkflow.run

    def run_with_sensitive_message(self, **kwargs):
        result = original_run(self, **kwargs)
        result["message"] = sensitive_message
        return result

    def fail_parse(path, event):
        raise CpuProfileParseError(sensitive_error)

    monkeypatch.setattr(_StubWorkflow, "run", run_with_sensitive_message)
    monkeypatch.setattr("services.evidence_parsers.parse_collapsed_file", fail_parse)

    response_text = _call("profiler_cpu", {
        "connection_id": "c/n/p", "confirmed": True,
    })
    response = json.loads(response_text)

    assert response["status"] == "completed"
    assert response["facts_status"] == "corrupt"
    assert sensitive_error not in response_text
    assert sensitive_message not in response_text
    assert "sk-live-secret" not in response_text
    assert "/private/profile" not in response_text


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
