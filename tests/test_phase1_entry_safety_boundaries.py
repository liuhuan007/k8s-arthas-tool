"""Phase 1 entry boundaries: no free commands or arbitrary file reads.

These tests use only isolated temporary paths and mocked execution boundaries.
"""
import importlib
import json
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from flask import request as flask_request

import api.diagnosis as diagnosis
import api.mcp_proxy as mcp_proxy
import api.skills as skills
import api.task_center as task_center
import backend.core.arthas_client as arthas_client
import backend.core.diagnosis_capabilities as diagnosis_capabilities
import backend.core.diagnosis_executor_pool as diagnosis_executor_pool
import server
import services.workflow_engine as workflow_engine
from services import mcp_server
from services.agent_tool_gateway import AgentToolGateway


def _unwrapped(view):
    return getattr(view, "__wrapped__", view)


def _response_json(response):
    return json.loads(response.get_data(as_text=True))


def _download_bytes(response):
    response.direct_passthrough = False
    try:
        return response.get_data(as_text=True)
    finally:
        response.close()


def _entry(allowed=("profiler_cpu", "thread_dump", "arthas_get_dashboard")):
    return {
        "id": 71,
        "user_id": 7,
        "allowed_tools_json": json.dumps(list(allowed)),
    }


def _call_proxy(payload, entry=None, target="http://127.0.0.1:1/mcp"):
    entry = entry or _entry()
    with server.app.test_request_context("/mcp/test", method="POST", json=payload):
        return mcp_proxy._proxy_post(target, flask_request, token_entry=entry)


@pytest.mark.parametrize(
    ("view_name", "json_body"),
    [
        ("arthas_exec", {"command": "thread -n 1", "conn_id": "c1"}),
        ("arthas_session_exec", {"command": "thread -n 1", "session_id": "s1"}),
        ("pod_exec", {"command": "id", "pod_name": "p1"}),
        ("pod_exec_cwd", {"pod_name": "p1"}),
        ("list_pod_files", {"path": "/etc", "pod_name": "p1"}),
        ("read_pod_file", {"path": "/etc/passwd", "pod_name": "p1"}),
        ("download_pod_file", {"path": "/etc/passwd", "pod_name": "p1"}),
        ("tail_pod_file", {"path": "/var/log/syslog", "pod_name": "p1"}),
    ],
)
def test_rest_raw_exec_and_pod_file_routes_are_gone_without_side_effects(
    monkeypatch, view_name, json_body
):
    make_runner = MagicMock(side_effect=AssertionError("runner must not be created"))
    ensure_connection = MagicMock(side_effect=AssertionError("connection must not be created"))
    monkeypatch.setattr(server, "_make_runner", make_runner)
    monkeypatch.setattr(server, "_ensure_connection", ensure_connection)

    with server.app.test_request_context("/", method="POST", json=json_body):
        response, status = _unwrapped(getattr(server, view_name))()

    assert status == 410
    assert _response_json(response)["reason_code"] == "governed_action_required"
    make_runner.assert_not_called()
    ensure_connection.assert_not_called()


@pytest.mark.parametrize(
    ("endpoint", "json_body"),
    [
        ("arthas.arthas_exec", {"command": "retransform /tmp/Service.class", "conn_id": "c1"}),
        ("arthas.arthas_session_exec", {"command": "mc /tmp/A.java -d /tmp", "session_id": "s1"}),
    ],
)
def test_registered_arthas_blueprint_exec_routes_are_gone_without_side_effects(
    monkeypatch, endpoint, json_body
):
    """The blueprint, not the server.py stub, owns these URLs in url_map."""
    import api.arthas_routes as arthas_routes
    import backend.core.arthas_executor as arthas_executor

    view = server.app.view_functions[endpoint]
    assert view.__module__ == "api.arthas_routes", "test must target the blueprint view"

    ensure_connection = MagicMock(side_effect=AssertionError("connection must not be created"))
    monkeypatch.setattr(arthas_routes, "ensure_connection", ensure_connection)
    monkeypatch.setattr(arthas_routes, "save_arthas_command", MagicMock(side_effect=AssertionError("history must not be written")))
    # Patching a method on the shared lazy proxy restores a stale bound database method.
    database = MagicMock()
    database.update.side_effect = AssertionError("db must not be written")
    monkeypatch.setattr(arthas_routes, "db", database)
    execute = MagicMock(side_effect=AssertionError("executor must not run"))
    monkeypatch.setattr(arthas_executor.ArthasCommandExecutor, "execute", execute)
    monkeypatch.setattr(arthas_executor.ArthasCommandExecutor, "execute_async", execute)

    with server.app.test_request_context("/", method="POST", json=json_body):
        response, status = _unwrapped(view)()

    assert status == 410
    assert _response_json(response)["reason_code"] == "governed_action_required"
    ensure_connection.assert_not_called()
    database.update.assert_not_called()
    execute.assert_not_called()


def test_local_download_allows_managed_file_and_rejects_traversal_or_absolute_escape(
    monkeypatch, tmp_path, conformant_database
):
    root = tmp_path / "profiler"
    root.mkdir()
    managed = root / "nested" / "result.html"
    managed.parent.mkdir()
    managed.write_text("managed", encoding="utf-8")
    outside = tmp_path / "outside.txt"
    outside.write_text("secret", encoding="utf-8")
    monkeypatch.setattr(server, "OUTPUT_DIR", root)
    monkeypatch.setattr(server, "current_user", SimpleNamespace(id=1, is_admin=True))
    monkeypatch.setattr(
        "services.audit_service.AuditService.log_file_downloaded", lambda *args: None
    )

    with server.app.test_request_context("/"):
        response = _unwrapped(server.download_local_file)("nested/result.html")
    assert _download_bytes(response) == "managed"

    for filename in ("../outside.txt", str(outside)):
        with server.app.test_request_context("/"):
            response, status = _unwrapped(server.download_local_file)(filename)
        assert status == 403
        assert _response_json(response)["reason_code"] == "managed_path_forbidden"


def test_local_download_rejects_symlink_escape(monkeypatch, tmp_path):
    root = tmp_path / "profiler"
    root.mkdir()
    outside = tmp_path / "outside.txt"
    outside.write_text("secret", encoding="utf-8")
    link = root / "leak.txt"
    try:
        link.symlink_to(outside)
    except OSError as exc:
        pytest.skip(f"symlinks are unavailable: {exc}")
    monkeypatch.setattr(server, "OUTPUT_DIR", root)
    monkeypatch.setattr(server, "current_user", SimpleNamespace(id=7, is_admin=True))

    with server.app.test_request_context("/"):
        response, status = _unwrapped(server.download_local_file)("leak.txt")
    assert status == 403
    assert _response_json(response)["reason_code"] == "managed_path_forbidden"


def test_profile_download_accepts_managed_absolute_path_but_rejects_escape(
    monkeypatch, tmp_path, conformant_database
):
    root = tmp_path / "profiler"
    root.mkdir()
    managed = root / "cpu.html"
    managed.write_text("profile", encoding="utf-8")
    outside = tmp_path / "outside.hprof"
    outside.write_text("secret", encoding="utf-8")
    monkeypatch.setattr("services.audit_service.AuditService.log_profiler_download", lambda *args: None)
    database = server.db
    database.insert("connections", dict(id="qa", owner_user_id=1, cluster_name="qa", namespace="ns", pod_name="pod"))
    database.insert("profiler_tasks", dict(id="task-1", status="completed", user_id=1, output_path=str(managed),
                                           connection_id="qa", type="cpu"))
    monkeypatch.setattr(server, "OUTPUT_DIR", root)
    monkeypatch.setattr(server, "current_user", SimpleNamespace(id=1, is_admin=True))

    with server.app.test_request_context("/"):
        response = _unwrapped(server.download_profiler_result)("task-1")
    assert _download_bytes(response) == "profile"

    database.update("profiler_tasks", {"output_path": str(outside)}, "id=?", ("task-1",))
    with server.app.test_request_context("/"):
        response, status = _unwrapped(server.download_profiler_result)("task-1")
    assert status == 403
    assert _response_json(response)["reason_code"] == "managed_path_forbidden"


def test_mcp_native_tool_call_and_list_never_reach_upstream(monkeypatch):
    fetch_native = MagicMock(side_effect=AssertionError("native discovery must not run"))
    urlopen = MagicMock(side_effect=AssertionError("native forwarding must not run"))
    monkeypatch.setattr(mcp_proxy, "_fetch_native_tool_definitions", fetch_native)
    monkeypatch.setattr(mcp_proxy.urllib.request, "urlopen", urlopen)
    entry = _entry(("thread_top",))

    response = _call_proxy({
        "jsonrpc": "2.0", "id": 1, "method": "tools/call",
        "params": {"name": "thread_top", "arguments": {"count": 1}},
    }, entry)
    assert response.status_code == 403
    assert _response_json(response)["error"]["reason_code"] == "governed_action_required"

    response = _call_proxy({
        "jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {},
    }, entry)
    assert response.status_code == 200
    assert _response_json(response)["result"]["tools"] == []
    fetch_native.assert_not_called()
    urlopen.assert_not_called()


@pytest.mark.parametrize(
    "params",
    [
        {
            "name": "profiler_cpu",
            "function": {"name": "thread_top"},
            "arguments": {"duration": 1},
        },
        {"name": "profiler_cpu", "arguments": {"user_id": 1}},
        {"name": "profiler_cpu", "arguments": {"command": "thread -n 1"}},
        {"name": "profiler_cpu", "arguments": {"params": {"path": "/etc/passwd"}}},
        {
            "tool_calls": [{
                "name": "profiler_cpu",
                "arguments": {"params": {"command": "reset"}},
            }],
        },
    ],
)
def test_mcp_rejects_disguised_names_and_nested_execution_overrides(monkeypatch, params):
    execute = MagicMock(side_effect=AssertionError("local tool must not run"))
    perf = MagicMock(side_effect=AssertionError("perf tool must not run"))
    fetch_native = MagicMock(side_effect=AssertionError("native discovery must not run"))
    monkeypatch.setattr(mcp_server, "execute_tool", execute)
    monkeypatch.setattr(mcp_proxy, "_handle_perf_mcp_tool", perf)
    monkeypatch.setattr(mcp_proxy, "_fetch_native_tool_definitions", fetch_native)

    response = _call_proxy({
        "jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": params,
    })
    assert response.status_code == 403
    assert _response_json(response)["error"]["reason_code"] == "governed_action_required"
    execute.assert_not_called()
    perf.assert_not_called()
    fetch_native.assert_not_called()


def test_mcp_governed_artifact_and_perf_tools_still_execute_locally(monkeypatch):
    executed = []

    async def execute_tool(name, arguments):
        executed.append((name, arguments))
        return json.dumps({"success": True})

    monkeypatch.setattr(mcp_server, "execute_tool", execute_tool)
    monkeypatch.setattr(
        mcp_proxy, "_handle_perf_mcp_tool",
        lambda entry, name, arguments: {"content": [{"type": "text", "text": "dashboard"}]},
    )
    for index, name in enumerate(("profiler_cpu", "arthas_get_dashboard")):
        response = _call_proxy({
            "jsonrpc": "2.0", "id": index, "method": "tools/call",
            "params": {"name": name, "arguments": {"duration": 1}},
        })
        assert response.status_code == 200
        assert "result" in _response_json(response)
    assert [name for name, _ in executed] == ["profiler_cpu"]


def test_mcp_resources_remain_local_and_authorized(monkeypatch):
    hub = MagicMock()
    hub.list_sessions_summary.return_value = [{"session_id": "s1", "problem": "cpu"}]
    hub.get_evidence_bundle.return_value = {"session_id": "s1", "owner": 7}
    monkeypatch.setattr(
        "services.agent_harness.evidence_hub.get_evidence_hub", lambda: hub
    )
    entry = _entry(("diagnosis_list_sessions",))

    response = _call_proxy({
        "jsonrpc": "2.0", "id": 1, "method": "resources/list", "params": {},
    }, entry)
    assert response.status_code == 200
    assert _response_json(response)["result"]["resources"][0]["uri"].startswith("diagnosis://")

    response = _call_proxy({
        "jsonrpc": "2.0", "id": 2, "method": "resources/read",
        "params": {"uri": "diagnosis://sessions/s1/evidence-bundle"},
    }, entry)
    assert response.status_code == 200
    hub.get_evidence_bundle.assert_called_once_with("s1", 7)

    response = _call_proxy({
        "jsonrpc": "2.0", "id": 3, "method": "resources/read",
        "params": {"uri": "file:///etc/passwd"},
    }, entry)
    assert response.status_code == 403
    assert hub.get_evidence_bundle.call_count == 1


def test_legacy_agent_execute_route_and_internal_gateway_are_gone(monkeypatch):
    gateway = MagicMock()
    monkeypatch.setattr(skills, "get_agent_tool_gateway", lambda: gateway)
    with server.app.test_request_context("/", method="POST", json={"params": {}}):
        monkeypatch.setattr(skills, "current_user", SimpleNamespace(id=7))
        response, status = _unwrapped(skills.execute_agent_tool)("execute_arthas_command")
    assert status == 410
    assert _response_json(response)["reason_code"] == "governed_action_required"
    gateway.execute_tool.assert_not_called()

    direct = AgentToolGateway.__new__(AgentToolGateway)
    direct.tools = {"execute_arthas_command": {"risk_level": "medium"}}
    direct._get_connection = MagicMock(side_effect=AssertionError("connection must not be read"))
    direct._log_audit = MagicMock(side_effect=AssertionError("denial must not reach execution audit"))
    result = direct.execute_tool("execute_arthas_command", {"command": "thread -n 1"}, user_id=7)
    assert result["success"] is False
    assert result["reason_code"] == "governed_action_required"
    assert result["status_code"] == 410
    direct._get_connection.assert_not_called()
    direct._log_audit.assert_not_called()


def _legacy_task(source="inline_script", mode="pod"):
    return {
        "id": 9,
        "name": "legacy",
        "execution_mode": mode,
        "runtime": "shell",
        "script_body": "id",
        "target_json": "{}",
        "params_json": json.dumps({"execution_source": source, "tool_params": {}}),
    }


@pytest.mark.parametrize(
    ("mode", "source", "reason"),
    [
        ("node", "tool_package", "unsupported_remote_node_execution"),
        ("pod", "inline_script", "free_form_execution_forbidden"),
        ("pod", "script_template", "free_form_execution_forbidden"),
        ("pod", "mcp_tool", "free_form_execution_forbidden"),
        ("pod", "platform_tool", "free_form_execution_forbidden"),
    ],
)
def test_task_builder_preflight_and_execute_gate_legacy_definitions_without_side_effects(
    monkeypatch, mode, source, reason
):
    actor = SimpleNamespace(is_admin=True)
    monkeypatch.setattr(task_center, "_source_actor", lambda user_id: actor)
    with server.app.test_request_context("/", method="POST", json={}):
        payload, error = task_center._build_task_definition_payload({
            "name": "unsafe", "execution_mode": mode, "execution_source": source,
            "target": {"cluster_name": "prod", "pod_name": "p1"},
        }, user_id=7)
    assert payload is None
    assert error[1] == 410
    assert _response_json(error[0])["reason_code"] == reason

    task = _legacy_task(source, mode)
    bind = MagicMock(side_effect=AssertionError("source binding must not run"))
    prepare = MagicMock(side_effect=AssertionError("runner preparation must not run"))
    create_run = MagicMock(side_effect=AssertionError("task_logs must not be created"))
    monkeypatch.setattr(task_center, "_bind_task_source_revision", bind)
    monkeypatch.setattr(task_center, "_prepare_task_for_execution", prepare)
    monkeypatch.setattr(task_center, "_create_run_record", create_run)

    preflight = task_center._preflight_task_definition(task, user_id=7)
    assert preflight["can_run"] is False
    assert preflight["reason_code"] == reason
    with pytest.raises(ValueError) as exc_info:
        task_center._execute_task_definition(task, user_id=7)
    assert getattr(exc_info.value, "reason_code", None) == reason
    bind.assert_not_called()
    prepare.assert_not_called()
    create_run.assert_not_called()


def test_task_definition_create_rejects_nested_inline_source_before_database_write(monkeypatch):
    database = MagicMock()
    monkeypatch.setattr(task_center, "db", database)
    monkeypatch.setattr(task_center, "current_user", SimpleNamespace(id=7))
    payload = {
        "name": "nested-free-form", "execution_mode": "pod",
        "params": {"execution_source": "inline", "script_body": "id"},
    }
    with server.app.test_request_context("/", method="POST", json=payload):
        response, status = _unwrapped(task_center.create_definition)()
    assert status == 410
    assert _response_json(response)["reason_code"] == "free_form_execution_forbidden"
    database.insert.assert_not_called()


def test_task_center_keeps_allowed_capability_and_trusted_agent_mcp_paths(monkeypatch):
    capability_task = _legacy_task("diagnosis_capability", "pod")
    monkeypatch.setattr(task_center, "_bind_task_source_revision", lambda task, user_id: task)
    monkeypatch.setattr(
        task_center, "_preflight_diagnosis_capability_task",
        lambda task, user_id: {"can_run": True, "status": "ready"},
    )
    assert task_center._preflight_task_definition(capability_task, 7)["can_run"] is True

    mcp_task = _legacy_task("mcp_tool", "pod")
    resolved = {
        "source_id": "71:profiler_cpu", "registration_id": 71,
        "tool_name": "profiler_cpu", "connection": SimpleNamespace(connection_id="c1"),
        "runtime_target": {},
    }
    monkeypatch.setattr(task_center, "_resolve_mcp_task_source", lambda *args, **kwargs: resolved)
    monkeypatch.setattr(task_center, "_ensure_governed_profiler_action", lambda task, user_id: None)
    monkeypatch.setattr(task_center, "_validate_profiler_cpu_params", lambda metadata: None)
    assert task_center._preflight_task_definition(mcp_task, 7)["reason_code"] == "free_form_execution_forbidden"
    with task_center.governed_agent_execution():
        trusted = task_center._preflight_task_definition(mcp_task, 7)
    assert trusted["can_run"] is True
    assert trusted["tool_name"] == "profiler_cpu"


def test_due_schedule_rejects_legacy_definition_without_prepare_or_failed_log(monkeypatch):
    schedule = {"id": 1, "task_id": 9, "user_id": 7, "interval_seconds": 60}
    task = _legacy_task()
    database = MagicMock()
    database.fetch_all.return_value = [schedule]
    database.fetch_one.return_value = task
    monkeypatch.setattr(task_center, "db", database)
    monkeypatch.setattr(
        task_center, "_prepare_task_for_execution",
        MagicMock(side_effect=AssertionError("preparation must not run")),
    )
    monkeypatch.setattr(
        task_center, "_create_failed_task_log",
        MagicMock(side_effect=AssertionError("safety denial must not create task_logs")),
    )
    monkeypatch.setattr(
        task_center, "_execute_task_definition",
        MagicMock(side_effect=AssertionError("runner must not run")),
    )

    assert task_center._run_due_schedules_once() == 1
    database.insert.assert_not_called()
    database.update.assert_called_once()


def test_schedule_creation_rejects_legacy_definition_without_insert(monkeypatch):
    database = MagicMock()
    database.fetch_one.return_value = _legacy_task()
    monkeypatch.setattr(task_center, "db", database)
    monkeypatch.setattr(task_center, "current_user", SimpleNamespace(id=7))
    body = {"task_id": 9, "name": "legacy schedule", "interval_seconds": 60}
    with server.app.test_request_context("/", method="POST", json=body):
        response, status = _unwrapped(task_center.create_schedule)()
    assert status == 410
    assert _response_json(response)["reason_code"] == "free_form_execution_forbidden"
    database.insert.assert_not_called()


def _diagnosis_boundary_traps(monkeypatch):
    """Make every execution side effect observable before the HTTP route layer."""
    database = MagicMock()
    capabilities = {
        1: {
            "id": 1, "name": "quick", "category": "quick",
            "arthas_command": "thread", "parameters_schema": "{}",
        },
        2: {
            "id": 2, "name": "scenario", "category": "scenario",
            "steps_json": json.dumps({"steps": [{"command": "thread"}]}),
            "parameters_schema": "{}",
        },
        3: {
            "id": 3, "name": "ai", "category": "ai", "handler": "intelligent_diagnosis",
            "parameters_schema": "{}",
        },
    }
    skill_registry = {
        11: {
            "id": 11, "name": "command skill", "arthas_command": "thread",
            "parameters_schema": "{}",
        },
        12: {"id": 12, "name": "dsl skill", "dsl": "{}"},
    }

    def fetch_one(sql, params=()):
        if "FROM diagnosis_capabilities" in sql:
            return capabilities.get(params[0])
        if "FROM skill_registry" in sql:
            return skill_registry.get(params[0])
        return None

    database.fetch_one.side_effect = fetch_one
    monkeypatch.setattr(importlib.import_module("models.db"), "get_db", lambda: database)
    permission = MagicMock(return_value=True)
    monkeypatch.setattr(diagnosis_capabilities, "check_capability_permission", permission)

    traps = {
        "connection": MagicMock(side_effect=AssertionError("connection lookup must not run")),
        "execute": MagicMock(side_effect=AssertionError("Arthas execute must not run")),
        "execute_async": MagicMock(side_effect=AssertionError("Arthas async execute must not run")),
        "execute_batch": MagicMock(side_effect=AssertionError("Arthas batch execute must not run")),
        "poll_execution": MagicMock(side_effect=AssertionError("status polling must not run")),
        "cancel_execution": MagicMock(side_effect=AssertionError("cancel must not run")),
        "connection_validation": MagicMock(side_effect=AssertionError("connection validation must not run")),
        "http": MagicMock(side_effect=AssertionError("HTTP must not run")),
        "workflow": MagicMock(side_effect=AssertionError("WorkflowEngine must not run")),
        "pool": MagicMock(side_effect=AssertionError("executor pool must not run")),
    }
    monkeypatch.setattr(diagnosis, "_get_arthas_connection", traps["connection"])
    for name in ("execute", "execute_async", "execute_batch", "poll_execution", "cancel_execution"):
        monkeypatch.setattr(diagnosis.ArthasCommandExecutor, name, traps[name])
    monkeypatch.setattr(
        diagnosis.ConnectionSelector, "validate_connection", traps["connection_validation"],
        raising=False,
    )
    monkeypatch.setattr(arthas_client.urllib.request, "urlopen", traps["http"])
    monkeypatch.setattr(workflow_engine, "get_workflow_engine", traps["workflow"])
    monkeypatch.setattr(
        diagnosis_executor_pool, "get_diagnosis_executor_pool", traps["pool"],
    )
    return database, permission, traps


@pytest.mark.parametrize(
    ("path", "payload"),
    [
        pytest.param(
            "/api/diagnosis/execute",
            {
                "capability_id": 1, "connection_id": "c1", "mode": "sync",
                "command": "thread -n 1", "commands": [{"command": "thread"}],
                "params": {"command": "thread", "path": "/etc/passwd"},
                "execution_source": "diagnosis_capability", "trusted_agent_mcp": True,
                "user_id": 1, "registration_id": 71, "session_id": "s1",
                "action_id": "a1", "confirmed": True,
            },
            id="execute-quick-disguised",
        ),
        pytest.param(
            "/api/diagnosis/execute",
            {
                "capability_id": 2, "connection_id": "c1", "mode": "sync",
                "params": {"path": "/etc/passwd"},
                "execution_source": "diagnosis_capability", "trusted_agent_mcp": True,
            },
            id="execute-scenario-sync",
        ),
        pytest.param(
            "/api/diagnosis/execute",
            {"capability_id": 2, "connection_id": "c1", "mode": "async"},
            id="execute-scenario-async",
        ),
        pytest.param(
            "/api/diagnosis/execute",
            {
                "capability_id": 3, "connection_id": "c1", "mode": "async",
                "params": {"command": "thread"},
                "execution_source": "diagnosis_capability", "trusted_agent_mcp": True,
            },
            id="execute-ai",
        ),
        pytest.param("/api/diagnosis/execute", {}, id="execute-empty"),
        pytest.param(
            "/api/diagnosis/execute-skill",
            {
                "skill_id": 11, "connection_id": "c1", "confirmed": True,
                "command": "thread", "params": {"path": "/etc/passwd"},
                "execution_source": "tool_package", "trusted_agent_mcp": True,
                "action_id": "a1", "session_id": "s1",
            },
            id="execute-skill-command-confirmed",
        ),
        pytest.param(
            "/api/diagnosis/execute-skill",
            {
                "skill_id": 12, "connection_id": "c1", "params": {"command": "thread"},
                "execution_source": "diagnosis_capability", "trusted_agent_mcp": True,
            },
            id="execute-skill-dsl",
        ),
        pytest.param("/api/diagnosis/execute-skill", {}, id="execute-skill-empty"),
        pytest.param(
            "/api/diagnosis/batch-execute",
            {
                "connection_id": "c1", "commands": [{"command": "thread -n 1"}],
                "params": {"path": "/etc/passwd"}, "fail_fast": True,
            },
            id="batch-commands",
        ),
        pytest.param(
            "/api/diagnosis/batch-execute",
            {
                "connection_id": "c1", "commands": [{"command": "watch ${command}"}],
                "params": {"command": "thread", "path": "/etc/passwd"},
                "execution_source": "diagnosis_capability", "trusted_agent_mcp": True,
                "user_id": 1, "registration_id": 71, "session_id": "s1",
                "action_id": "a1", "confirmed": True,
            },
            id="batch-disguised",
        ),
        pytest.param("/api/diagnosis/batch-execute", {}, id="batch-empty"),
        pytest.param(
            "/api/diagnosis/cancel/exec-legacy",
            {
                "connection_id": "c1", "execution_source": "diagnosis_capability",
                "trusted_agent_mcp": True, "action_id": "a1", "session_id": "s1",
            },
            id="cancel-legacy-execution",
        ),
    ],
)
def test_legacy_diagnosis_execution_http_entries_fail_closed_before_side_effects(
    monkeypatch, path, payload,
):
    database, permission, traps = _diagnosis_boundary_traps(monkeypatch)
    monkeypatch.setitem(server.app.config, "LOGIN_DISABLED", True)

    response = server.app.test_client().post(path, json=payload)

    assert response.status_code == 410
    assert _response_json(response)["reason_code"] == "governed_action_required"
    database.fetch_one.assert_not_called()
    database.insert.assert_not_called()
    database.update.assert_not_called()
    permission.assert_not_called()
    for trap in traps.values():
        trap.assert_not_called()


def test_legacy_diagnosis_status_is_metadata_only_and_never_connects(monkeypatch):
    snapshot = {
        "execution_id": "exec-legacy", "status": "running", "result": None,
        "created_at": "2026-01-01T00:00:00Z",
    }
    get_execution = MagicMock(return_value=snapshot)
    poll_execution = MagicMock(side_effect=AssertionError("polling must not run"))
    connection = MagicMock(side_effect=AssertionError("connection lookup must not run"))
    http = MagicMock(side_effect=AssertionError("HTTP must not run"))
    monkeypatch.setitem(server.app.config, "LOGIN_DISABLED", True)
    monkeypatch.setattr(diagnosis.ArthasCommandExecutor, "get_execution", get_execution)
    monkeypatch.setattr(diagnosis.ArthasCommandExecutor, "poll_execution", poll_execution)
    monkeypatch.setattr(diagnosis, "_get_arthas_connection", connection)
    monkeypatch.setattr(arthas_client.urllib.request, "urlopen", http)

    response = server.app.test_client().get(
        "/api/diagnosis/status/exec-legacy?connection_id=c1",
    )

    assert response.status_code == 200
    assert _response_json(response) == {"ok": True, "status": snapshot}
    get_execution.assert_called_once_with("exec-legacy")
    poll_execution.assert_not_called()
    connection.assert_not_called()
    http.assert_not_called()


def test_diagnosis_connection_summary_route_remains_available(monkeypatch):
    connection = SimpleNamespace(connection_id="c1")
    info = {"type": "arthas", "cluster_name": "cluster-a", "namespace": "ns", "pod_name": "pod-a"}
    get_connection = MagicMock(return_value=connection)
    get_info = MagicMock(return_value=info)
    monkeypatch.setitem(server.app.config, "LOGIN_DISABLED", True)
    monkeypatch.setattr(diagnosis, "_get_arthas_connection", get_connection)
    monkeypatch.setattr(diagnosis.ConnectionSelector, "get_connection_info", get_info)

    response = server.app.test_client().get("/api/diagnosis/connections/c1/info")

    assert response.status_code == 200
    assert _response_json(response) == {"ok": True, "info": info}
    get_connection.assert_called_once_with("c1")
    get_info.assert_called_once_with(connection)


def test_governed_task_center_diagnosis_execute_route_remains_available(monkeypatch):
    monkeypatch.setitem(server.app.config, "LOGIN_DISABLED", True)

    response = server.app.test_client().post("/api/tasks/diagnosis/execute", json={})

    assert response.status_code == 400
    assert "capability_id" in _response_json(response)["error"]
