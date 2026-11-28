import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

import api.mcp_proxy as mcp_proxy
import api.task_center as task_center
import services.mcp_server as mcp_server
from backend.agent.diagnosis_role_registry import create_default_diagnosis_role_registry
from services.agent_harness.capability_registry import CapabilityRegistry
from services.agent_harness.contracts import ContextBundle, DiagnosisScope
from services.agent_harness.diagnosis_planner import DiagnosisPlanner
from services.task_execution_gateway import TaskExecutionGateway, task_execution_metadata


def _future_expiry():
    return (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()


def _service_scope():
    return DiagnosisScope(
        scope_type="service",
        cluster_name="prod",
        namespace="orders",
        service_name="orders-service",
        container_name="app",
    )


def _resolved_scope(scope, user_id):
    refreshed = DiagnosisScope.from_dict(scope.to_dict())
    refreshed.runtime_target = {
        "status": "resolved",
        "cluster_name": "prod",
        "namespace": "orders",
        "pod_name": "orders-1",
        "container_name": "app",
    }
    return refreshed


def _tool_definition(tool_name):
    return next(tool for tool in mcp_server.TOOLS if tool["name"] == tool_name)


def _registration(tool_names, **overrides):
    scope = _service_scope()
    registration = {
        "id": 71,
        "name": "orders-mcp",
        "user_id": 7,
        "is_active": 1,
        "expires_at": _future_expiry(),
        "scope_type": "service",
        "scope_json": scope.to_dict(),
        "allowed_tools_json": list(tool_names),
        "connected": True,
        "tools": [_tool_definition(name) for name in tool_names],
    }
    registration.update(overrides)
    return registration


def _token(tool_names=("jvm_dashboard",), **overrides):
    token = {
        "id": 71,
        "name": "orders-mcp",
        "user_id": 7,
        "is_active": 1,
        "expires_at": _future_expiry(),
        "scope_type": "service",
        "scope_json": json.dumps(_service_scope().to_dict()),
        "allowed_tools_json": json.dumps(list(tool_names)),
    }
    token.update(overrides)
    return token


def _mcp_task(tool_name="jvm_dashboard", tool_params=None, source_revision_digest=""):
    source_id = f"71:{tool_name}"
    return {
        "id": 9,
        "name": f"Agent capability mcp_tool:{source_id}",
        "execution_mode": "pod",
        "runtime": "shell",
        "target_json": json.dumps(_service_scope().to_dict()),
        "params_json": json.dumps({
            "execution_source": "mcp_tool",
            "source_id": source_id,
            "registration_id": 71,
            "tool_name": tool_name,
            "source_snapshot": {
                "source": "mcp_tool",
                "source_id": source_id,
                "registration_id": 71,
                "tool_name": tool_name,
            },
            "tool_params": tool_params or {},
            "source_revision_digest": source_revision_digest,
        }),
    }


def _patch_mcp_authority(monkeypatch, tool_names=("jvm_dashboard",), resolution=None, error=None):
    token = _token(tool_names)
    registration = _registration(tool_names, expires_at=token["expires_at"])
    monkeypatch.setattr(mcp_proxy, "get_user_mcp_token", lambda user_id, token_id: token if user_id == 7 and int(token_id) == 71 else None)
    monkeypatch.setattr(mcp_proxy, "list_user_mcp_registrations", lambda user_id: [registration] if user_id == 7 else [])
    monkeypatch.setattr(
        mcp_proxy,
        "resolve_mcp_token_connection",
        lambda entry: (resolution, error),
    )
    return token, registration


def test_thread_stack_is_a_connection_free_public_tool_and_uses_trusted_connection(monkeypatch):
    definition = _tool_definition("thread_stack")
    assert "connection_id" not in definition["inputSchema"].get("properties", {})
    assert "connection_id" not in definition["inputSchema"].get("required", [])
    assert definition["inputSchema"]["properties"]["count"]["default"] == 10

    commands = []
    monkeypatch.setattr(
        "backend.core.arthas_executor.ArthasCommandExecutor.execute",
        lambda connection, command: commands.append((connection, command)) or {"body": "hot stacks"},
    )
    connection = object()

    result = mcp_server.execute_tool_with_connection(connection, "thread_stack", {"count": 3})

    assert result == "hot stacks"
    assert commands == [(connection, "thread -n 3")]


def test_gateway_dispatches_mcp_after_run_creation_and_finishes_failed_exceptions():
    events = []
    gateway = TaskExecutionGateway(
        create_run_record=lambda task, user_id, mode: events.append(("create", task["id"], user_id, mode)) or "run-1",
        execute_task=lambda run_id, task, user_id: pytest.fail("MCP must not use script executor"),
        execute_mcp_tool=lambda run_id, task, user_id: events.append(("execute", run_id, user_id)) or (_ for _ in ()).throw(RuntimeError("mcp boom")),
        finish_run_record=lambda run_id, result: events.append(("finish", run_id, result["status"])) or {"id": run_id, **result},
        audit_callback=lambda run, task, user_id, mode: events.append(("audit", run["id"], run["status"])),
    )

    result = gateway.execute_definition(_mcp_task(), user_id=7, execution_mode="agent")

    assert result["status"] == "failed"
    assert result["error_message"] == "MCP tool execution failed"
    assert result["stderr"] == "mcp boom"
    assert events == [
        ("create", 9, 7, "agent"),
        ("execute", "run-1", 7),
        ("finish", "run-1", "failed"),
        ("audit", "run-1", "failed"),
    ]


def test_task_execution_metadata_preserves_authoritative_mcp_source_id_without_connection():
    metadata = task_execution_metadata(_mcp_task("thread_stack", {"count": 10}))

    assert metadata["execution_source"] == "mcp_tool"
    assert metadata["execution_type"] == "mcp_tool"
    assert metadata["source_id"] == "71:thread_stack"
    assert metadata["registration_id"] == 71
    assert metadata["tool_name"] == "thread_stack"
    assert "connection_id" not in json.dumps(metadata)


def test_mcp_revision_digest_is_deterministic_public_and_authority_sensitive():
    registration = _registration(("jvm_dashboard", "thread_top"))
    tool = _tool_definition("jvm_dashboard")

    first = mcp_proxy.mcp_source_revision_digest(registration, tool)
    reordered = mcp_proxy.mcp_source_revision_digest(
        {**registration, "allowed_tools_json": ["thread_top", "jvm_dashboard"]},
        json.loads(json.dumps(tool)),
    )
    changed = mcp_proxy.mcp_source_revision_digest(
        registration,
        {**tool, "description": f"{tool.get('description') or ''} changed"},
    )

    assert first == reordered
    assert first != changed
    assert len(first) == 64
    assert "service-token-secret" not in json.dumps(
        mcp_proxy.mcp_source_revision_semantics(registration, tool),
        ensure_ascii=False,
    )


@pytest.mark.parametrize(
    "tool_params",
    [
        {"connection_id": "forged"},
        {"connection": {"id": "forged"}},
        {"credential": "secret"},
        {"nested": {"access_token": "secret"}},
    ],
)
def test_task_center_rejects_client_connection_or_secret_fields(monkeypatch, tool_params):
    _patch_mcp_authority(monkeypatch)

    with pytest.raises(task_center._TaskSourceError) as error:
        task_center._resolve_authoritative_task_source(
            {
                **task_execution_metadata(_mcp_task(tool_params=tool_params)),
                "target": _service_scope().to_dict(),
            },
            user_id=7,
            require_digest=False,
        )

    assert error.value.reason_code == "mcp_params_forbidden"


@pytest.mark.parametrize(
    ("token_overrides", "registration_overrides", "expected_reason"),
    [
        ({"is_active": 0}, {}, "inactive"),
        (
            {"expires_at": (datetime.now(timezone.utc) - timedelta(minutes=1)).isoformat()},
            {},
            "expired",
        ),
        ({"allowed_tools_json": "[]"}, {"allowed_tools_json": []}, "invalid_allowlist"),
        (
            {
                "scope_json": json.dumps(
                    DiagnosisScope(
                        scope_type="service",
                        cluster_name="prod",
                        namespace="orders",
                        service_name="billing-service",
                        container_name="app",
                    ).to_dict()
                )
            },
            {
                "scope_json": DiagnosisScope(
                    scope_type="service",
                    cluster_name="prod",
                    namespace="orders",
                    service_name="billing-service",
                    container_name="app",
                ).to_dict()
            },
            "scope_mismatch",
        ),
        ({}, {"tools": []}, "tool_definition_missing"),
    ],
)
def test_task_center_revalidates_mcp_registration_authority(
    monkeypatch,
    token_overrides,
    registration_overrides,
    expected_reason,
):
    token = _token(**token_overrides)
    registration = _registration(("jvm_dashboard",), **registration_overrides)
    monkeypatch.setattr(mcp_proxy, "get_user_mcp_token", lambda user_id, token_id: token)
    monkeypatch.setattr(mcp_proxy, "list_user_mcp_registrations", lambda user_id: [registration])

    with pytest.raises(task_center._TaskSourceError) as error:
        task_center._resolve_authoritative_task_source(
            {
                **task_execution_metadata(_mcp_task()),
                "target": _service_scope().to_dict(),
            },
            user_id=7,
            require_digest=False,
        )

    assert error.value.reason_code == expected_reason


def test_task_center_rejects_foreign_mcp_owner_and_invalid_source_id(monkeypatch):
    monkeypatch.setattr(mcp_proxy, "get_user_mcp_token", lambda user_id, token_id: None)

    with pytest.raises(task_center._TaskSourceError) as foreign_error:
        task_center._resolve_authoritative_task_source(
            {
                **task_execution_metadata(_mcp_task()),
                "target": _service_scope().to_dict(),
            },
            user_id=8,
            require_digest=False,
        )
    assert foreign_error.value.reason_code == "foreign_owner"

    invalid_task = _mcp_task()
    invalid_params = json.loads(invalid_task["params_json"])
    invalid_params["source_snapshot"]["source_id"] = "invalid"
    invalid_task["params_json"] = json.dumps(invalid_params)
    with pytest.raises(task_center._TaskSourceError) as source_error:
        task_center._resolve_authoritative_task_source(
            {
                **task_execution_metadata(invalid_task),
                "target": _service_scope().to_dict(),
            },
            user_id=7,
            require_digest=False,
        )
    assert source_error.value.reason_code == "source_invalid"


def test_task_center_mcp_preflight_reports_disconnected_without_success(monkeypatch):
    _patch_mcp_authority(
        monkeypatch,
        resolution=None,
        error="need_action: Arthas connection for the current stable-scope target is not active",
    )

    direct = task_center._preflight_task_definition(_mcp_task(), user_id=7)
    assert direct["can_run"] is False
    assert direct["reason_code"] == "free_form_execution_forbidden"

    with task_center.governed_agent_execution():
        preflight = task_center._preflight_task_definition(_mcp_task(), user_id=7)

    assert preflight["can_run"] is False
    assert preflight["status"] == "need_action"
    assert preflight["reason_code"] == "mcp_disconnected"
    assert preflight["execution_source"] == "mcp_tool"


def test_task_center_generic_profiler_adapter_remains_disabled(monkeypatch):
    connection = SimpleNamespace(is_alive=lambda: True, connection_id="server-only")
    _, registration = _patch_mcp_authority(
        monkeypatch,
        tool_names=("profiler_cpu",),
        resolution={
            "connection_id": "server-only",
            "connection": connection,
            "runtime_target": {"status": "resolved", "pod_name": "orders-1", "container_name": "app"},
        },
    )

    task = _mcp_task("profiler_cpu", {"duration": 30, "event": "cpu"})
    direct = task_center._preflight_task_definition(task, user_id=7)
    assert direct["can_run"] is False
    assert direct["reason_code"] == "free_form_execution_forbidden"

    with task_center.governed_agent_execution():
        preflight = task_center._preflight_task_definition(task, user_id=7)

    assert preflight["can_run"] is False
    assert preflight["status"] == "need_action"
    assert preflight["reason_code"] == "execution_adapter_missing"

    digest = mcp_proxy.mcp_source_revision_digest(registration, registration["tools"][0])
    task = _mcp_task("profiler_cpu", {"duration": 30, "event": "cpu"}, digest)
    params = json.loads(task["params_json"])
    params["agent_context"] = {
        "session_id": "forged-session",
        "plan_id": "forged-plan",
        "action_id": "forged-action",
        "plan_step_id": "forged-step",
    }
    task["params_json"] = json.dumps(params)
    monkeypatch.setattr(
        "services.profiler_service.get_profiler_service",
        lambda: pytest.fail("generic MCP adapter must not start CPU sampling"),
    )
    with pytest.raises(task_center._TaskSourceError) as error:
        task_center._execute_mcp_task("run-profiler", task, 7)
    assert error.value.reason_code == "execution_adapter_missing"


def test_task_center_mcp_execution_re_resolves_replacement_pod_and_never_injects_connection_id(monkeypatch):
    old_connection = SimpleNamespace(is_alive=lambda: True)
    new_connection = SimpleNamespace(is_alive=lambda: True)
    resolutions = iter(
        [
            {
                "connection_id": "conn-old-secret",
                "connection": old_connection,
                "runtime_target": {"status": "resolved", "pod_name": "orders-old", "container_name": "app"},
            },
            {
                "connection_id": "conn-new-secret",
                "connection": new_connection,
                "runtime_target": {"status": "resolved", "pod_name": "orders-new", "container_name": "app"},
            },
        ]
    )
    _, registration = _patch_mcp_authority(monkeypatch)
    monkeypatch.setattr(mcp_proxy, "resolve_mcp_token_connection", lambda entry: (next(resolutions), None))
    executed = []
    monkeypatch.setattr(
        mcp_server,
        "execute_tool_with_connection",
        lambda connection, tool_name, arguments: executed.append((connection, tool_name, dict(arguments))) or "dashboard output",
    )

    digest = mcp_proxy.mcp_source_revision_digest(
        registration,
        registration["tools"][0],
    )
    task = _mcp_task(source_revision_digest=digest)
    first = task_center._execute_mcp_task("run-1", task, 7)
    second = task_center._execute_mcp_task("run-2", task, 7)

    assert first["status"] == second["status"] == "success"
    assert first["stdout"] == second["stdout"] == "dashboard output"
    assert executed == [
        (old_connection, "jvm_dashboard", {"refresh_count": 1}),
        (new_connection, "jvm_dashboard", {"refresh_count": 1}),
    ]
    assert "conn-old-secret" not in json.dumps(first)
    assert "conn-new-secret" not in json.dumps(second)


def test_task_center_mcp_execution_rejects_revision_change_after_preflight(monkeypatch):
    connection = SimpleNamespace(is_alive=lambda: True)
    token = _token(("jvm_dashboard",))
    registration = _registration(("jvm_dashboard",))
    monkeypatch.setattr(mcp_proxy, "get_user_mcp_token", lambda user_id, token_id: token)
    monkeypatch.setattr(mcp_proxy, "list_user_mcp_registrations", lambda user_id: [registration])
    monkeypatch.setattr(
        mcp_proxy,
        "resolve_mcp_token_connection",
        lambda entry: ({
            "connection_id": "server-only",
            "connection": connection,
            "runtime_target": {
                "status": "resolved",
                "cluster_name": "prod",
                "namespace": "orders",
                "pod_name": "orders-1",
                "container_name": "app",
            },
        }, None),
    )
    initial = task_center._resolve_mcp_task_source(
        {
            **task_execution_metadata(_mcp_task()),
            "target": _service_scope().to_dict(),
        },
        7,
    )
    task = _mcp_task(source_revision_digest=initial["source_revision_digest"])

    direct = task_center._preflight_task_definition(task, user_id=7)
    assert direct["can_run"] is False
    assert direct["reason_code"] == "free_form_execution_forbidden"
    with task_center.governed_agent_execution():
        preflight = task_center._preflight_task_definition(task, user_id=7)
    assert preflight["can_run"] is True

    registration["tools"][0] = {
        **registration["tools"][0],
        "description": "authoritative definition changed after confirmation",
    }
    monkeypatch.setattr(
        mcp_server,
        "execute_tool_with_connection",
        lambda *args, **kwargs: pytest.fail("changed MCP definition must fail before execution"),
    )

    with pytest.raises(task_center._TaskSourceError) as error:
        task_center._execute_mcp_task("run-revision", task, 7)

    assert error.value.reason_code == "source_revision_mismatch"


def test_mcp_result_keeps_raw_output_only_in_physical_run_log(monkeypatch, tmp_path):
    monkeypatch.setattr(task_center, "_RUN_LOG_ROOT", tmp_path / "task-logs")
    secret_output = "JAVA_TOOL_OPTIONS=-Dapi.token=credential-secret"
    result = {
        "status": "success",
        "stdout": secret_output,
        "stderr": "",
        "exit_code": 0,
        "duration_ms": 2,
        "error_message": "",
        "message": "MCP tool jvm_info completed",
        "command": "mcp:thread_stack",
        "runtime_target": {"pod_name": "orders-new"},
    }

    payload = task_center._task_result_payload(
        "run-mcp-1",
        result,
        include_output_preview=False,
    )
    row = {
        "id": "run-mcp-1",
        "params_json": _mcp_task("jvm_info")["params_json"],
        "target_json": _mcp_task("jvm_info")["target_json"],
        "result_json": json.dumps(payload),
        "log_path": payload["log_ref"]["path"],
    }
    api_run = task_center._row_to_run(row, include_logs=True)

    assert set(payload) == {"status", "message", "exit_code", "artifact_refs", "log_ref"}
    assert payload["status"] == "success"
    assert payload["message"] == "MCP tool jvm_info completed"
    assert payload["log_ref"] == {"path": "run-mcp-1/execution.log"}
    log_path = tmp_path / "task-logs" / payload["log_ref"]["path"]
    assert secret_output in log_path.read_text(encoding="utf-8")
    assert secret_output not in json.dumps(payload, ensure_ascii=False)
    assert api_run.get("log_preview") is None
    assert secret_output not in json.dumps(api_run, ensure_ascii=False)


def test_real_registry_and_cpu_planner_produce_five_step_mcp_plan():
    tool_names = ("jvm_dashboard", "thread_top", "thread_stack", "jvm_info", "profiler_cpu")
    role_registry = create_default_diagnosis_role_registry()
    role = role_registry.get_published("cpu-performance-role")
    registry = CapabilityRegistry(
        scope_resolver=SimpleNamespace(resolve=_resolved_scope),
        authorization_checker=lambda scope, user_id: (True, ""),
        task_center_provider=lambda user_id: [],
        skill_provider=lambda user_id: [],
        mcp_registration_provider=lambda user_id: [_registration(tool_names)],
        platform_tool_provider=lambda user_id: [],
        role_registry=role_registry,
    )
    scope = _service_scope()
    options = registry.list_available(scope, role, user_id=7)
    context = ContextBundle(
        session_id="cpu-session",
        user_id=7,
        scope=scope.to_dict(),
        runtime_target={"status": "resolved", "pod_name": "orders-1", "container_name": "app"},
        scope_key=scope.stable_key(),
        problem="CPU is high",
        scene="diagnosis",
        problem_analysis={"symptom": {"type": "cpu_high"}, "hypotheses": []},
    )

    plan = DiagnosisPlanner().build_plan(context, [], options)

    assert [step.plan_step_id for step in plan.steps] == [
        "cpu.jvm_overview",
        "cpu.thread_top",
        "cpu.thread_stack",
        "cpu.jvm_info",
        "cpu.profiler",
    ]
    assert [step.source_id for step in plan.steps] == [
        "71:jvm_dashboard",
        "71:thread_top",
        "71:thread_stack",
        "71:jvm_info",
        "71:profiler_cpu",
    ]
    assert "connection_id" not in json.dumps(plan.to_dict())
