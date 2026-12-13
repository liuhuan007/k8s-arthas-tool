import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from flask import Flask

from api import agent as agent_api
from api import mcp_proxy, task_center
from backend import app_context
from backend.agent.diagnosis_role_registry import create_default_diagnosis_role_registry
from backend.config import Config
from models.db import Database
from tests.db_singletons import reset_db_singletons
from services.agent_harness.capability_registry import CapabilityRegistry
from services.agent_harness.contracts import ContextBundle, DiagnosisScope
from services.agent_harness.diagnosis_planner import DiagnosisPlanner
from services.agent_harness.diagnostic_reporter import DeterministicDiagnosisReporter
from services.agent_harness.session_store import AgentSessionStore
from services.agent_harness.task_center_bridge import AgentTaskCenterBridge


USER_ID = 9601
TOKEN_ID = 971
CPU_TOOLS = ("jvm_dashboard", "thread_top", "thread_stack", "jvm_info", "profiler_cpu")
SECRET_OUTPUT = "JAVA_TOOL_OPTIONS=-Dapi.token=credential-secret"


@pytest.fixture
def authoritative_cpu_database(tmp_path, monkeypatch):
    original_db_file = Config.DB_FILE
    Config.DB_FILE = str(tmp_path / "cpu-task34-authority.db")
    reset_db_singletons()
    database = Database()
    database.initialize()
    database.execute(
        "INSERT INTO users (id, username, password_hash, role, status) VALUES (?, ?, ?, ?, ?)",
        (USER_ID, "cpu-task34-admin", "hash", "admin", "active"),
    )
    database.insert(
        "connections",
        {
            "id": "conn-orders-old",
            "cluster_name": "prod",
            "namespace": "orders",
            "pod_name": "orders-old",
            "container_name": "app",
            "level": "arthas",
            "owner_user_id": USER_ID,
            "status": "connected",
        },
    )
    database.insert(
        "mcp_tokens",
        {
            "id": TOKEN_ID,
            "token": "physical-token-secret",
            "name": "orders-cpu-mcp",
            "user_id": USER_ID,
            "is_active": 1,
            "scope_type": "service",
            "scope_json": json.dumps(
                {
                    "scope_type": "service",
                    "cluster_name": "prod",
                    "namespace": "orders",
                    "service_name": "orders-service",
                    "container_name": "app",
                }
            ),
            "allowed_tools_json": json.dumps(list(CPU_TOOLS)),
            "expires_at": (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat(),
        },
    )
    monkeypatch.setattr(task_center, "_RUN_LOG_ROOT", tmp_path / "task-logs")
    yield database, tmp_path / "task-logs"
    with app_context.connections_lock:
        app_context.connections.clear()
    reset_db_singletons()
    Config.DB_FILE = original_db_file


def _scope():
    return DiagnosisScope(
        scope_type="service",
        cluster_name="prod",
        namespace="orders",
        service_name="orders-service",
        container_name="app",
    )


def _connection(pod_name, label):
    return SimpleNamespace(
        label=label,
        target=SimpleNamespace(
            cluster_name="prod",
            namespace="orders",
            pod_name=pod_name,
            container="app",
        ),
        is_alive=lambda: True,
    )


def test_authoritative_cpu_mcp_vertical_chain_is_container_bound_revision_safe_and_output_private(
    authoritative_cpu_database,
    monkeypatch,
):
    """Exercise the in-process governance chain; this is not external G5 evidence."""
    database, log_root = authoritative_cpu_database
    runtime_state = {"pod_name": "orders-old"}
    resolver_calls = []

    def resolve_runtime_scope(scope, user_id):
        resolver_calls.append((scope.stable_key(), user_id, runtime_state["pod_name"]))
        return {
            "status": "resolved",
            "cluster_name": "prod",
            "namespace": "orders",
            "service_name": scope.service_name,
            "pod_name": runtime_state["pod_name"],
            "container_name": "app",
            "label_selector": "app=orders-api",
            "resolved_from_service": True,
            "resolved_service_name": scope.service_name,
        }

    monkeypatch.setattr(mcp_proxy, "resolve_runtime_scope_target", resolve_runtime_scope)
    old_connection = _connection("orders-old", "old")
    new_connection = _connection("orders-new", "new")
    with app_context.connections_lock:
        app_context.connections.clear()
        app_context.connections["conn-orders-old"] = {
            "owner_user_id": USER_ID,
            "conn": old_connection,
        }

    executed = []

    def execute_arthas(connection, command):
        executed.append((connection.label, command))
        output = SECRET_OUTPUT if command == "jvm" else f"{connection.label}:{command}:ok"
        return {"body": output}

    monkeypatch.setattr(
        "backend.core.arthas_executor.ArthasCommandExecutor.execute",
        execute_arthas,
    )

    scope = _scope()
    role_registry = create_default_diagnosis_role_registry()
    role = role_registry.get_published("cpu-performance-role")
    registry = CapabilityRegistry(role_registry=role_registry)
    registrations = mcp_proxy.list_user_mcp_registrations(USER_ID)
    options = registry.list_available(scope, role, USER_ID)
    mcp_options = {
        option.source_id: option
        for option in options
        if option.source == "mcp_tool" and option.reference_id in CPU_TOOLS
    }

    assert len(registrations) == 1
    assert "token" not in registrations[0]
    assert set(option.reference_id for option in mcp_options.values()) == set(CPU_TOOLS)
    assert all(option.source_revision_digest for option in mcp_options.values())
    assert all("connection_id" not in json.dumps(option.to_dict()) for option in mcp_options.values())

    # task_logs.session_id is a foreign key into agent_sessions (D11); the
    # bridge writes it for every governed step, so the session must exist first.
    AgentSessionStore(database=database).create_session(
        USER_ID, "diagnosis", scope, "CPU is high", session_id="cpu-task34-session",
    )

    context = ContextBundle(
        session_id="cpu-task34-session",
        user_id=USER_ID,
        scope=scope.to_dict(),
        runtime_target=resolve_runtime_scope(scope, USER_ID),
        scope_key=scope.stable_key(),
        problem="CPU is high",
        scene="diagnosis",
        problem_analysis={"symptom": {"type": "cpu_high"}, "hypotheses": []},
    )
    plan = DiagnosisPlanner().build_plan(context, [], list(mcp_options.values()))
    assert [step.display["name"] for step in plan.steps] == list(CPU_TOOLS)

    bridge = AgentTaskCenterBridge(
        preflight_runner=agent_api._agent_task_preflight_runner,
        execution_runner=agent_api._agent_task_execution_runner,
        capability_registry=registry,
    )
    events = []
    flask_app = Flask(__name__)
    with flask_app.test_request_context("/api/agent/cpu-task34", method="POST"):
        for index, step in enumerate(plan.steps[:4]):
            if index == 1:
                runtime_state["pod_name"] = "orders-new"
                database.insert(
                    "connections",
                    {
                        "id": "conn-orders-new",
                        "cluster_name": "prod",
                        "namespace": "orders",
                        "pod_name": "orders-new",
                        "container_name": "app",
                        "level": "arthas",
                        "owner_user_id": USER_ID,
                        "status": "connected",
                    },
                )
                with app_context.connections_lock:
                    app_context.connections.clear()
                    app_context.connections["conn-orders-new"] = {
                        "owner_user_id": USER_ID,
                        "conn": new_connection,
                    }
            plan_step = step.to_dict()
            plan_step.update({"session_id": plan.session_id, "plan_id": plan.plan_id})
            action = bridge.build_task_action(
                plan_step,
                mcp_options[step.source_id],
                scope.to_dict(),
            )
            events.append(bridge.execute_task_action(action, USER_ID))

        profiler_step = plan.steps[4]
        profiler_action = bridge.build_task_action(
            profiler_step.to_dict(),
            mcp_options[profiler_step.source_id],
            scope.to_dict(),
        )
        profiler_event = bridge.execute_task_action(profiler_action, USER_ID)

    assert [event.event_type for event in events] == ["evidence"] * 4, json.dumps(
        [event.to_dict() for event in events],
        ensure_ascii=False,
        sort_keys=True,
    )
    assert events[0].status == "completed"
    assert executed[0][0] == "old"
    assert all(label == "new" for label, _ in executed[1:])
    assert profiler_event.event_type == "need_confirmation"
    assert profiler_event.payload["reason_code"] == "confirmation_required"
    assert "token" not in json.dumps(profiler_event.to_dict(), ensure_ascii=False)
    assert any(call[2] == "orders-old" for call in resolver_calls)
    assert any(call[2] == "orders-new" for call in resolver_calls)

    jvm_event = events[3]
    run = database.fetch_one("SELECT * FROM task_logs WHERE id = ?", (jvm_event.run_id,))
    result = json.loads(run["result_json"])
    api_run = task_center._row_to_run(run, include_logs=True)
    log_text = (log_root / run["log_path"]).read_text(encoding="utf-8")
    report_sections = DeterministicDiagnosisReporter().build_evidence_sections(
        {"facts": jvm_event.payload["evidence_items"], "inferences": [], "unresolved_items": []},
        {"scope_key": scope.stable_key()},
    )

    assert set(result) == {
        "status", "message", "exit_code", "artifact_refs", "log_ref",
        "_evidence_delivery", "delivery_state",
    }
    assert result["_evidence_delivery"] == "governed"
    assert result["delivery_state"] == "governed"
    assert result["log_ref"] == {"path": run["log_path"]}
    assert SECRET_OUTPUT in log_text
    for public_value in (result, api_run, jvm_event.to_dict(), report_sections):
        serialized = json.dumps(public_value, ensure_ascii=False)
        assert SECRET_OUTPUT not in serialized
        assert "credential-secret" not in serialized
        assert "physical-token-secret" not in serialized
        assert "conn-orders-old" not in serialized
        assert "conn-orders-new" not in serialized
    assert api_run.get("log_preview") is None
    assert api_run["id"] == run["id"] == jvm_event.run_id
    assert jvm_event.payload["evidence_items"][0]["status"] == "success"
    assert jvm_event.payload["evidence_items"][0]["run_id"] == jvm_event.run_id
    assert jvm_event.payload["evidence_items"][0]["source_ref"] == (
        f"task-run:{jvm_event.run_id}"
    )
