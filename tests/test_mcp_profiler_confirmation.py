#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""MCP profiler_cpu 确认门与结构化返回契约测试（Phase C / C2）。

MCP 入口此前直接调用 ProfilerWorkflow，绕过了 SafetyGate 对 profiler_cpu 的
中风险确认要求。这些测试锁定：未显式确认不得采样；确认后返回结构化事实。
"""
from __future__ import annotations

import asyncio
import json

import pytest

import services.mcp_server as mcp_server
from backend.core import profiler as profiler_module

COLLAPSED = (
    "java/lang/Thread.run;com/seeyon/udc/service/OrderService.calcTotal;"
    "com/seeyon/udc/util/Money.round;620\n"
    "java/lang/Thread.run;com/seeyon/udc/repo/OrderDao.findByUser;180\n"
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
