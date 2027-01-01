import asyncio
import json
import re
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from flask import Flask

from api import agent as agent_api
from api import mcp_proxy, task_center
from backend.config import Config
from models.db import Database
from tests.db_singletons import reset_db_singletons
from services import profiler_service as profiler_service_module
from services import mcp_server
from services.agent_harness.action_executor import ActionExecutor
from services.agent_harness.capability_registry import CapabilityOption
from services.agent_harness.contracts import (
    AgentEvent,
    DiagnosisPlan,
    DiagnosisScope,
    PlanStep,
)
from services.agent_harness.memory_candidate_extractor import MemoryCandidateExtractor
from services.agent_harness.report_context import (
    ReportContextError,
    ReportContextLoader,
    _safe_correlation_text,
)
from services.agent_harness.report_writer import ReportWriter
from services.agent_harness.safety_gate import AgentEventConfirmationStore
from services.agent_harness.session_store import AgentSessionStore
from services.agent_harness.task_center_bridge import AgentTaskCenterBridge
from services.agent_harness import report_writer as report_writer_module
from services.profiler_service import ProfilerService


USER_ID = 9751
REGISTRATION_ID = 9752
RAW_SECRET = "raw-profiler-output token=secret-token connection_id=conn-orders-new"
CPU_CONFIRMATION_REASON = "CPU sampling consumes target resources and creates an artifact"


def _future_expiry():
    return (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()


def _scope():
    return DiagnosisScope(
        scope_type="service",
        cluster_name="prod",
        namespace="orders",
        service_name="orders-service",
        container_name="app",
    )


def _tool_definition(name="profiler_cpu"):
    from services import mcp_server

    return next(tool for tool in mcp_server.TOOLS if tool["name"] == name)


def _authority(name="profiler_cpu"):
    expiry = _future_expiry()
    scope = _scope()
    tool = _tool_definition(name)
    token = {
        "id": REGISTRATION_ID,
        "name": "orders-profiler",
        "user_id": USER_ID,
        "is_active": 1,
        "expires_at": expiry,
        "scope_type": "service",
        "scope_json": json.dumps(scope.to_dict()),
        "allowed_tools_json": json.dumps([name]),
    }
    registration = {
        "id": REGISTRATION_ID,
        "name": "orders-profiler",
        "user_id": USER_ID,
        "is_active": 1,
        "expires_at": expiry,
        "scope_type": "service",
        "scope_json": scope.to_dict(),
        "allowed_tools_json": [name],
        "connected": True,
        "tools": [tool],
    }
    return token, registration


class _ScopeResolver:
    def resolve(self, scope, user_id):
        return DiagnosisScope.from_dict(scope.to_dict())


class _ProfilerRegistry:
    def __init__(self, option):
        self.option = option

    def get_role(self, role_key):
        if role_key != self.option.role_key:
            return None
        return SimpleNamespace(
            role_key=role_key,
            status="published",
            supported_scope_types=("service",),
            supports_scope=lambda scope_type: scope_type == "service",
        )

    def find_candidate(self, source, source_id, scope, role, user_id):
        if source == self.option.source and str(source_id) == self.option.source_id:
            return self.option
        return None


class _ControlledWorkflow:
    profile = b"java/lang/Thread.run;com/example/Hot.spinCpu 100\n"

    def __init__(self, connection, progress_callback, started, release, fail):
        self.connection = connection
        self.progress_callback = progress_callback
        self.started = started
        self.release = release
        self.fail = fail
        self.logs = []

    def run(self, *, duration, fmt, output_dir, mode, event):
        assert duration == 30
        assert fmt == "collapsed"
        assert mode == "profiler"
        assert event == "cpu"
        self.started.set()
        assert self.release.wait(2)
        if self.fail:
            raise RuntimeError(RAW_SECRET)
        generated_dir = Path(output_dir) / "workflow-generated"
        generated_dir.mkdir(parents=True, exist_ok=True)
        generated = generated_dir / f"profiler-output-from-workflow.{fmt}"
        generated.write_bytes(self.profile)
        return {
            "status": "completed",
            "local_file": str(generated),
            "message": "raw workflow completion",
            "stdout": RAW_SECRET,
        }

    def cancel(self):
        return None


@pytest.fixture
def profiler_confirmation_env(tmp_path, monkeypatch, request):
    tool_name = getattr(request, "param", "profiler_cpu")
    dump = tool_name == "thread_dump"
    role = "thread-concurrency-role" if dump else "cpu-performance-role"
    expectation = ("thread_dump_facts",) if dump else ("cpu_profile",)
    original_db_file = Config.DB_FILE
    Config.DB_FILE = str(tmp_path / "cpu-profiler-confirmation.db")
    reset_db_singletons()
    database = Database()
    database.initialize()
    database.execute(
        "INSERT INTO users (id, username, password_hash, role, status) VALUES (?, ?, ?, ?, ?)",
        (USER_ID, "cpu-profiler-user", "hash", "admin", "active"),
    )
    for connection_id, pod_name in (
        ("conn-orders-old", "orders-old"),
        ("conn-orders-new", "orders-new"),
    ):
        database.insert(
            "connections",
            {
                "id": connection_id,
                "cluster_name": "prod",
                "namespace": "orders",
                "pod_name": pod_name,
                "container_name": "app",
                "level": "arthas",
                "owner_user_id": USER_ID,
                "status": "connected",
            },
        )

    run_log_root = tmp_path / "task-logs"
    profiler_root = tmp_path / "profiler"
    monkeypatch.setattr(task_center, "_RUN_LOG_ROOT", run_log_root)
    monkeypatch.setattr(task_center, "_PROFILER_OUTPUT_ROOT", profiler_root, raising=False)

    token, registration = _authority(tool_name)
    monkeypatch.setattr(
        mcp_proxy,
        "get_user_mcp_token",
        lambda user_id, registration_id: token
        if user_id == USER_ID and int(registration_id) == REGISTRATION_ID
        else None,
    )
    monkeypatch.setattr(
        mcp_proxy,
        "list_user_mcp_registrations",
        lambda user_id: [registration] if user_id == USER_ID else [],
    )

    started = threading.Event()
    release = threading.Event()
    workflow_connections = []
    state = {"fail": False, "resolution_calls": 0}

    old_connection = SimpleNamespace(
        connection_id="conn-orders-old",
        target=SimpleNamespace(
            cluster_name="prod",
            namespace="orders",
            pod_name="orders-old",
            container="app",
        ),
        is_alive=lambda: True,
    )
    new_connection = SimpleNamespace(
        connection_id="conn-orders-new",
        target=SimpleNamespace(
            cluster_name="prod",
            namespace="orders",
            pod_name="orders-new",
            container="app",
        ),
        is_alive=lambda: True,
    )

    def resolve_connection(entry):
        state["resolution_calls"] += 1
        connection = old_connection if state["resolution_calls"] == 1 else new_connection
        return {
            "connection_id": connection.connection_id,
            "connection": connection,
            "runtime_target": {
                "status": "resolved",
                "cluster_name": "prod",
                "namespace": "orders",
                "pod_name": connection.target.pod_name,
                "container_name": "app",
            },
        }, None

    monkeypatch.setattr(mcp_proxy, "resolve_mcp_token_connection", resolve_connection)

    def workflow_factory(connection, progress_callback=None):
        workflow_connections.append(connection.connection_id)
        return _ControlledWorkflow(
            connection,
            progress_callback,
            started,
            release,
            state["fail"],
        )

    service = ProfilerService()
    service.db = database
    service.task_run_root = run_log_root
    profiler_root.mkdir(exist_ok=True)
    service.output_root = profiler_root
    service.workflow_factory = workflow_factory
    profiler_service_module._profiler_service = service

    digest = mcp_proxy.mcp_source_revision_digest(registration, registration["tools"][0])
    option = CapabilityOption(
        source="mcp_tool",
        source_id=f"{REGISTRATION_ID}:{tool_name}",
        name=tool_name,
        description="CPU profiler",
        parameters_schema=mcp_proxy.mcp_tool_parameters_schema(registration["tools"][0]),
        evidence_expectation=expectation,
        risk_level="medium",
        available=False,
        unavailable_reason={
            "code": "execution_adapter_missing",
            "message": "Task 5 adapter was not connected",
        },
        source_snapshot={
            "source": "mcp_tool",
            "source_id": f"{REGISTRATION_ID}:{tool_name}",
            "registration_id": REGISTRATION_ID,
            "tool_name": tool_name,
        },
        role_key=role,
        reference_id=tool_name,
        runtime="shell",
        source_revision_digest=digest,
    )
    registry = _ProfilerRegistry(option)
    store = AgentSessionStore(database=database)
    session = store.create_session(USER_ID, "diagnosis", _scope(), "CPU is high")
    plan = DiagnosisPlan(
        plan_id="plan-profiler-confirmation",
        session_id=session["id"],
        scope_key=_scope().stable_key(),
        version=1,
        status="active",
        steps=[
            PlanStep(
                action_id="action-profiler-cpu",
                plan_step_id="thread.dump" if dump else "cpu.profiler",
                hypothesis_id="thread_deadlock" if dump else "hypothesis-cpu",
                role_key=role,
                execution_source="mcp_tool",
                source_id=f"{REGISTRATION_ID}:{tool_name}",
                params={} if dump else {"duration": 30, "event": "cpu"},
                risk_level="medium",
                requires_confirmation=True,
                evidence_expectation=expectation,
                timeout_seconds=60,
                display={"name": tool_name},
            )
        ],
    )
    store.append_event(
        session["id"],
        AgentEvent("plan", {"plan": plan.to_dict()}, status="completed"),
        user_id=USER_ID,
    )
    bridge = AgentTaskCenterBridge(
        preflight_runner=agent_api._agent_task_preflight_runner,
        execution_runner=agent_api._agent_task_execution_runner,
        capability_registry=registry,
        confirmation_store=AgentEventConfirmationStore(database=database),
    )
    executor = ActionExecutor(
        session_store=store,
        scope_resolver=_ScopeResolver(),
        capability_registry=registry,
        safety_gate=bridge._safety_gate,
        bridge=bridge,
    )
    monkeypatch.setattr(agent_api, "get_agent_session_store", lambda database=None: store)
    monkeypatch.setattr(agent_api, "_task8_action_executor", lambda current_store: executor)
    monkeypatch.setattr(agent_api, "current_user", SimpleNamespace(id=USER_ID))

    yield {
        "database": database,
        "store": store,
        "session": session,
        "executor": executor,
        "service": service,
        "started": started,
        "release": release,
        "state": state,
        "workflow_connections": workflow_connections,
        "run_log_root": run_log_root,
        "profiler_root": profiler_root,
    }

    release.set()
    profiler_service_module._profiler_service = None
    reset_db_singletons()
    Config.DB_FILE = original_db_file


def _request_confirmation(env, *, ensure_pending=True):
    app = Flask(__name__)
    session_id = env["session"]["id"]
    pending = env["executor"].execute(
        session_id,
        "action-profiler-cpu",
        confirmed=False,
        user_id=USER_ID,
    )
    if ensure_pending:
        assert pending.event_type == "need_confirmation"
        assert pending.payload["reason"] == CPU_CONFIRMATION_REASON
    with app.test_request_context(
        f"/api/agent/sessions/{session_id}/actions/action-profiler-cpu/confirm",
        method="POST",
        json={},
    ):
        response = agent_api.confirm_agent_session_action.__wrapped__(
            session_id,
            "action-profiler-cpu",
        )
    return response


def _serialized_public_state(env, response_payload, run_id):
    database = env["database"]
    run = database.fetch_one("SELECT * FROM task_logs WHERE id = ?", (run_id,))
    events = env["store"].list_events(env["session"]["id"], user_id=USER_ID)
    return json.dumps(
        {
            "response": response_payload,
            "result": json.loads(run["result_json"]),
            "events": events,
        },
        ensure_ascii=False,
    )


def _mcp_artifact_call(tool_name, arguments, *, user_id=USER_ID, registration_id=REGISTRATION_ID):
    with mcp_server.trusted_mcp_identity(user_id, registration_id):
        return json.loads(asyncio.run(mcp_server.execute_tool(tool_name, arguments)))


def test_governed_tool_schema_separates_request_from_persisted_parameters():
    tool = _tool_definition()
    public_tool = mcp_proxy.public_mcp_tool_definition(tool)
    request = public_tool["inputSchema"]
    assert set(request["properties"]) == {"session_id", "action_id", "confirmed"}
    assert set(request["required"]) == {"session_id", "action_id"}
    assert "duration" not in request["properties"]
    assert "event" not in request["properties"]
    assert "executionParametersSchema" not in public_tool
    persisted = mcp_proxy.mcp_tool_parameters_schema(tool)
    assert persisted == tool["executionParametersSchema"]
    assert persisted["properties"]["duration"]["const"] == 30
    assert persisted["properties"]["event"]["const"] == "cpu"
    assert set(persisted["required"]) == {"duration", "event"}


@pytest.mark.parametrize("content", ["[]", "null", '"invalid"', "1"])
def test_cpu_facts_recovery_marks_non_object_sidecar_as_corrupt(
    tmp_path, monkeypatch, content,
):
    run_id = "b" * 32
    profiler_root = tmp_path / "profiler"
    run_dir = profiler_root / run_id
    run_dir.mkdir(parents=True)
    source = run_dir / "cpu.collapsed"
    source.write_text("java/lang/Thread.run;com/example/Hot.spinCpu 100\n", encoding="utf-8")
    facts_path = run_dir / "cpu.facts.json"
    facts_path.write_text(content, encoding="utf-8")
    monkeypatch.setattr(task_center, "_PROFILER_OUTPUT_ROOT", str(profiler_root))

    artifact = task_center._recover_cpu_facts_artifact(
        run_id, f"data/profiler/{run_id}/cpu.collapsed",
    )

    payload = json.loads(facts_path.read_text(encoding="utf-8"))
    assert payload["status"] == "corrupt"
    assert payload["error"]
    assert artifact["artifact_type"] == "cpu_profile_facts"
    assert not [key for key in artifact if key.startswith("headline_")]


def test_report_correlation_text_accepts_java_method_names_but_rejects_paths():
    statement = (
        "Evidence ev-1 records "
        "attribute.headline_top_self_method=com/example/Hot.spinCpu"
    )
    validators = (
        (_safe_correlation_text, ReportContextError),
        (
            report_writer_module._validate_narrative_text,
            report_writer_module.ReportDataCorruptError,
        ),
    )

    for validator, error_type in validators:
        assert validator(statement) == statement
        for path_text in (
            "artifact=/etc/passwd",
            "artifact=/var/log/app.log",
            r"artifact=C:\logs\app.log",
        ):
            with pytest.raises(error_type):
                validator(path_text)

    assert report_writer_module._contains_unsafe_model_text(statement) is False
    assert report_writer_module._contains_unsafe_model_text("artifact=/etc/passwd") is True


def test_mcp_profiler_rejects_confirmation_without_pending_request(profiler_confirmation_env):
    response = _mcp_artifact_call("profiler_cpu", {
        "session_id": profiler_confirmation_env["session"]["id"],
        "action_id": "action-profiler-cpu",
        "confirmed": True,
    })

    assert response["status"] == "failed"
    assert response["reason_code"] == "confirmation_not_pending"
    assert profiler_confirmation_env["database"].count("task_logs") == 0


def test_mcp_profiler_reuses_governed_confirmation_run_and_evidence(profiler_confirmation_env):
    env = profiler_confirmation_env
    session_id = env["session"]["id"]
    arguments = {"session_id": session_id, "action_id": "action-profiler-cpu"}

    pending = _mcp_artifact_call("profiler_cpu", {**arguments, "confirmed": False})
    assert pending["status"] == "needs_confirmation"
    assert pending["reason_code"] == "confirmation_required"
    assert pending["risk_level"] == "medium"
    assert env["database"].count("task_logs") == 0

    app = Flask(__name__)
    with app.test_request_context(
        f"/api/agent/sessions/{session_id}/actions/action-profiler-cpu/confirm",
        method="POST",
        json={},
    ):
        confirmation = agent_api.confirm_agent_session_action.__wrapped__(
            session_id,
            "action-profiler-cpu",
        )
    assert confirmation.status_code == 200

    running = _mcp_artifact_call("profiler_cpu", {**arguments, "confirmed": True})
    assert running["status"] == "running"
    run_id = running["run_id"]
    profiler_task_id = running["profiler_task_id"]
    assert run_id
    assert env["started"].wait(1)
    assert env["workflow_connections"] == ["conn-orders-new"]

    replay = _mcp_artifact_call("profiler_cpu", {**arguments, "confirmed": True})
    assert replay["run_id"] == run_id
    database = env["database"]
    assert len(database.fetch_all("SELECT * FROM task_logs")) == 1
    assert len(database.fetch_all("SELECT * FROM profiler_tasks")) == 1
    assert database.fetch_one(
        "SELECT run_id FROM profiler_tasks WHERE id = ?", (profiler_task_id,),
    )["run_id"] == run_id

    env["release"].set()
    assert env["service"].wait_for_task(profiler_task_id, timeout=2)
    events = env["store"].list_events(session_id, user_id=USER_ID)
    evidence = [event for event in events if event["type"] == "evidence" and event["run_id"] == run_id]
    assert len(evidence) == 1
    assert evidence[0]["payload"]["evidence"]["run_id"] == run_id
    assert RAW_SECRET not in json.dumps({"pending": pending, "running": running, "evidence": evidence})


def test_mcp_profiler_rejects_action_from_another_registration(profiler_confirmation_env):
    response = _mcp_artifact_call("profiler_cpu", {
        "session_id": profiler_confirmation_env["session"]["id"],
        "action_id": "action-profiler-cpu",
        "confirmed": False,
    }, registration_id=REGISTRATION_ID + 1)

    assert response["status"] == "failed"
    assert response["reason_code"] == "mcp_tool_identity_mismatch"
    assert profiler_confirmation_env["database"].count("task_logs") == 0
    assert not profiler_confirmation_env["started"].wait(0.1)


def test_mcp_profiler_rejects_cross_user_session(profiler_confirmation_env):
    response = _mcp_artifact_call("profiler_cpu", {
        "session_id": profiler_confirmation_env["session"]["id"],
        "action_id": "action-profiler-cpu",
        "confirmed": False,
    }, user_id=USER_ID + 1)

    assert response["status"] == "failed"
    assert response["reason_code"] == "diagnosis_access_denied"
    assert profiler_confirmation_env["database"].count("task_logs") == 0


@pytest.mark.parametrize("profiler_confirmation_env", ["thread_dump"], indirect=True)
def test_dump_requires_prior_confirmation(profiler_confirmation_env):
    args = {"session_id": profiler_confirmation_env["session"]["id"], "action_id": "action-profiler-cpu"}
    result = _mcp_artifact_call("thread_dump", {**args, "confirmed": True})
    assert result["reason_code"] == "confirmation_not_pending"
    assert profiler_confirmation_env["database"].count("task_logs") == 0


@pytest.mark.parametrize("profiler_confirmation_env", ["thread_dump"], indirect=True)
def test_mcp_thread_dump_confirmation_and_deadlock_evidence(profiler_confirmation_env):
    from backend.core.profiler import ProfilerWorkflow
    env = profiler_confirmation_env
    sid = env["session"]["id"]
    args = {"session_id": sid, "action_id": "action-profiler-cpu"}

    def call(**fields):
        return _mcp_artifact_call("thread_dump", {**args, **fields})

    assert call(duration=42)["reason_code"] == "tool_arguments_invalid"
    pending = call()
    assert pending["status"] == "needs_confirmation", pending
    assert env["database"].count("task_logs") == 0

    def workflow(connection, progress_callback):
        connection.executor = SimpleNamespace(get_pod_json=lambda *a: {}, get_pod_phase=lambda *a: "Running")
        connection.connect = lambda: (True, "ok")
        identity = {"pod_uid": "orders-new", "pid": 17, "start_ticks": 42, "container": "app"}
        connection.profiler_identity = lambda: dict(identity)
        connection.matches_profiler_identity = lambda value: value == identity
        threads = [
            dict(id=1, name="worker1", state="BLOCKED", lockName="L@a", lockOwnerId=2),
            dict(id=2, name="worker2", state="BLOCKED", lockName="L@b", lockOwnerId=1),
        ]

        def execute(cmd, **kwargs):
            assert cmd in ("thread -n 9999", "thread -b")
            nested = [{"threadInfo": dict(threadId=t["id"], threadName=t["name"],
                                          threadState=t["state"], lockName=t["lockName"],
                                          lockOwnerId=t["lockOwnerId"], stackTrace=None)}
                      for t in threads]
            return {"state": "SUCCEEDED", "body": {"results": [{"busyThreads": nested}]}}
        connection.client = SimpleNamespace(exec_once=execute)
        return ProfilerWorkflow(connection, progress_callback)

    env["service"].workflow_factory = workflow
    with Flask(__name__).test_request_context("/", method="POST", json={}):
        assert agent_api.confirm_agent_session_action.__wrapped__(sid, args["action_id"]).status_code == 200
    running = call(confirmed=True)
    assert running["status"] == "running", running
    assert env["service"].wait_for_task(running["profiler_task_id"], timeout=5)
    run = env["database"].fetch_one("SELECT * FROM task_logs WHERE id=?", (running["run_id"],))
    assert run["status"] == "success" and run["capability_id"] == "thread_dump"
    events = env["store"].list_events(sid, user_id=USER_ID)
    event, = [e for e in events if e["type"] == "evidence"]
    item, = [e for e in event["payload"]["evidence_items"] if e["evidence_type"] == "thread_dump_facts"]
    assert item["attributes"]["headline_deadlock_count"] == 1
    assert item["attributes"]["headline_blocked_count"] == 2
    assert item["run_id"] == running["run_id"]
    assert env["database"].count("task_logs") == 1
    from services.agent_harness.correlation_analyzer import CorrelationAnalyzer
    context = ReportContextLoader(session_store=env["store"]).load(sid, USER_ID)
    correlation = CorrelationAnalyzer().analyze("deadlock", list(context.hypotheses), list(context.evidence))
    assert "thread_deadlock" in correlation.supported_hypotheses
    row = env["database"].fetch_one("SELECT * FROM profiler_tasks WHERE id=?", (running["profiler_task_id"],))
    recovered = task_center._profiler_recovery_result(row)
    assert recovered["artifacts"][1]["headline_deadlock_count"] == 1
    (env["profiler_root"] / running["run_id"] / "threads.json").unlink()
    assert task_center._profiler_recovery_result(row)["status"] == "failed"


def test_execute_rejects_string_confirmation_without_starting_profiler(
    profiler_confirmation_env,
):
    env = profiler_confirmation_env
    app = Flask(__name__)

    with app.test_request_context(
        f"/api/agent/sessions/{env['session']['id']}/execute",
        method="POST",
        json={"action_id": "action-profiler-cpu", "confirmed": "false"},
    ):
        response = agent_api.execute_agent_session_action.__wrapped__(env["session"]["id"])

    response, status = response if isinstance(response, tuple) else (response, response.status_code)
    assert status == 400
    assert response.get_json()["success"] is False
    assert not env["started"].wait(0.1)
    assert env["database"].count("task_logs") == 0
    assert env["database"].count("profiler_tasks") == 0


def test_confirmed_profiler_starts_one_bound_running_run_and_completes_once(
    profiler_confirmation_env,
):
    env = profiler_confirmation_env

    response = _request_confirmation(env)
    payload = response.get_json()

    assert response.status_code == 200, payload["event"]["payload"]
    assert payload["success"] is True
    assert payload["status"] == "running"
    assert payload["run_id"]
    assert payload["profiler_task_id"]
    assert env["started"].wait(1)
    assert env["workflow_connections"] == ["conn-orders-new"]

    run_id = payload["run_id"]
    profiler_task_id = payload["profiler_task_id"]
    database = env["database"]
    runs = database.fetch_all("SELECT * FROM task_logs")
    profiler_tasks = database.fetch_all("SELECT * FROM profiler_tasks")
    assert len(runs) == 1
    assert len(profiler_tasks) == 1
    assert profiler_tasks[0]["run_id"] == run_id
    assert profiler_tasks[0]["id"] == profiler_task_id
    assert profiler_tasks[0]["connection_id"] == "conn-orders-new"
    assert profiler_tasks[0]["duration"] == 30
    assert profiler_tasks[0]["event"] == "cpu"
    assert profiler_tasks[0]["format"] == "collapsed"
    running_result = json.loads(runs[0]["result_json"])
    assert running_result == {
        "status": "running",
        "message": "CPU profiler sampling started",
        "artifact_refs": [],
        "log_ref": {"path": f"{run_id}/execution.log"},
    }
    assert runs[0]["finished_at"] is None
    assert runs[0]["exit_code"] is None
    assert "connection_id" not in runs[0]["params_json"]
    assert "connection_id" not in runs[0]["target_json"]
    target = json.loads(runs[0]["target_json"])
    assert target["service_name"] == "orders-service"
    assert target["runtime_target"]["pod_name"] == "orders-new"
    running_events = env["store"].list_events(env["session"]["id"], user_id=USER_ID)
    action_starts = [
        event
        for event in running_events
        if event["type"] == "tool_start" and event["action_id"] == "action-profiler-cpu"
    ]
    assert len(action_starts) == 1
    assert action_starts[0]["run_id"] == run_id
    assert action_starts[0]["payload"]["profiler_task_id"] == profiler_task_id
    assert not any(event["type"] in {"evidence", "failed"} for event in running_events)

    env["release"].set()
    assert env["service"].wait_for_task(profiler_task_id, timeout=2)
    assert profiler_task_id not in env["service"]._running_threads

    completed_run = database.fetch_one("SELECT * FROM task_logs WHERE id = ?", (run_id,))
    completed_task = database.fetch_one(
        "SELECT * FROM profiler_tasks WHERE id = ?",
        (profiler_task_id,),
    )
    result = json.loads(completed_run["result_json"])
    assert completed_run["status"] == "success"
    assert completed_task["status"] == "completed"
    assert completed_task["run_id"] == run_id
    assert len(result["artifact_refs"]) == 2
    artifact = result["artifact_refs"][0]
    assert artifact["artifact_type"] == "profiler_artifact"
    assert artifact["format"] == "collapsed"
    assert re.fullmatch(
        rf"data/profiler/{run_id}/arthas-profiler-orders-new-\d{{14}}\.collapsed",
        artifact["path"],
    )
    facts_artifact = result["artifact_refs"][1]
    assert facts_artifact["artifact_type"] == "cpu_profile_facts"
    assert facts_artifact["format"] == "json"
    assert completed_task["output_path"] == artifact["path"]
    audits = database.fetch_all(
        "SELECT * FROM audit_logs WHERE user_id = ? AND action = 'task_executed' ORDER BY id",
        (USER_ID,),
    )
    assert len(audits) == 2
    artifact_file = env["profiler_root"] / run_id / Path(artifact["path"]).name
    assert artifact_file.is_file()
    import hashlib
    assert artifact['size'] == artifact_file.stat().st_size
    assert artifact['sha256'] == hashlib.sha256(artifact_file.read_bytes()).hexdigest()
    log_file = env["run_log_root"] / completed_run["log_path"]
    assert log_file.is_file()
    assert RAW_SECRET in log_file.read_text(encoding="utf-8")

    final_events = env["store"].list_events(env["session"]["id"], user_id=USER_ID)
    final = [event for event in final_events if event["run_id"] == run_id and event["type"] == "evidence"]
    assert len(final) == 1
    assert final[0]["payload"]["evidence"]["run_id"] == run_id
    assert final[0]["payload"]["artifacts"][0]["path"] == artifact["path"]
    artifact_ref = final[0]["payload"]["evidence"]["attributes"]["artifact_refs"][0]
    assert artifact_ref["path"] == artifact["path"]
    assert artifact_ref["type"] == artifact["artifact_type"]
    assert artifact_ref["format"] == artifact["format"]
    from tools.run_cpu_release_e2e import _matches_headline, _matches_profile, _parse_collapsed_artifact, _same_target
    recorded = final[0]["payload"]["evidence"]
    assert _same_target(recorded["target_snapshot"], {
        "cluster_name": "prod", "namespace": "orders", "pod_name": "orders-new",
        "container_name": "app", "pod_uid": "orders-new",
    })
    assert _matches_profile(recorded, run_id, artifact_file)
    assert _matches_headline(recorded, _parse_collapsed_artifact(artifact_file))

    task_center._complete_profiler_run(
        run_id,
        profiler_task_id,
        {},
        {},
        {"status": "success"},
        USER_ID,
    )
    idempotent_events = env["store"].list_events(env["session"]["id"], user_id=USER_ID)
    assert len([event for event in idempotent_events if event["run_id"] == run_id and event["type"] == "evidence"]) == 1

    replay = _request_confirmation(env, ensure_pending=False)
    replay_payload = replay.get_json()
    assert replay.status_code == 200
    assert replay_payload["run_id"] == run_id
    assert len(database.fetch_all("SELECT * FROM task_logs")) == 1
    assert len(database.fetch_all("SELECT * FROM profiler_tasks")) == 1
    replay_events = env["store"].list_events(env["session"]["id"], user_id=USER_ID)
    assert len([event for event in replay_events if event["run_id"] == run_id and event["type"] == "evidence"]) == 1

    public_state = _serialized_public_state(env, replay_payload, run_id)
    assert RAW_SECRET not in public_state
    assert "secret-token" not in public_state
    assert "conn-orders-new" not in public_state


def test_fast_profiler_completion_is_not_overwritten_by_running_marker(
    profiler_confirmation_env,
):
    env = profiler_confirmation_env
    response = _request_confirmation(env)
    payload = response.get_json()
    assert "run_id" in payload, json.dumps(payload, ensure_ascii=False)
    run_id = payload["run_id"]
    profiler_task_id = payload["profiler_task_id"]

    assert env["started"].wait(1)
    env["release"].set()
    assert env["service"].wait_for_task(profiler_task_id, timeout=2)

    marked = task_center._mark_run_running_record(run_id, payload)
    assert marked["status"] == "success"
    assert env["database"].fetch_one(
        "SELECT status FROM task_logs WHERE id = ?",
        (run_id,),
    )["status"] == "success"


@pytest.mark.parametrize("suffix", [".collapsed", ".facts.json"])
def test_publication_rejects_changes_after_parsing(profiler_confirmation_env, monkeypatch, suffix):
    env = profiler_confirmation_env
    service = env["service"]
    parse = service._profile_facts_artifact

    def alter(task, artifacts, event):
        facts = parse(task, artifacts, event)
        path, = (env["profiler_root"] / task["run_id"]).glob("*" + suffix)
        path.write_bytes(path.read_bytes().replace(b"spinCpu", b"fakeCpu"))
        return facts

    monkeypatch.setattr(service, "_profile_facts_artifact", alter)
    payload = _request_confirmation(env).get_json()
    assert env["started"].wait(2)
    env["release"].set()
    assert service.wait_for_task(payload["profiler_task_id"], timeout=5)
    row = env["database"].fetch_one("SELECT * FROM task_logs WHERE id=?", (payload["run_id"],))
    assert row["status"] == "failed"
    assert not json.loads(row["result_json"])["artifact_refs"]


@pytest.mark.parametrize("suffix", [".collapsed", ".facts.json"])
def test_recovery_rejects_replaced_evidence(profiler_confirmation_env, monkeypatch, suffix):
    env = profiler_confirmation_env
    with monkeypatch.context() as patch:
        patch.setattr(task_center, "_finish_profiler_run_record", Mock(side_effect=RuntimeError("offline")))
        payload = _request_confirmation(env).get_json()
        run_id = payload["run_id"]
        assert env["started"].wait(2)
        env["release"].set()
        assert env["service"].wait_for_task(payload["profiler_task_id"], timeout=5)
    path, = (env["profiler_root"] / run_id).glob("*" + suffix)
    before = path.read_bytes()
    after = before.replace(b"spinCpu", b"fakeCpu")
    assert after != before
    path.write_bytes(after)
    assert task_center.reconcile_profiler_runs()["reconciled"] == 1
    row = env["database"].fetch_one("SELECT * FROM task_logs WHERE id=?", (run_id,))
    assert row["status"] == "failed"
    assert not json.loads(row["result_json"])["artifact_refs"]
    assert path.read_bytes() == after


def test_terminal_profiler_task_reconciles_after_completion_callback_failure(
    profiler_confirmation_env,
    monkeypatch,
):
    env = profiler_confirmation_env
    original_finish = task_center._finish_profiler_run_record

    def fail_finish_once(run_id, result):
        raise RuntimeError("transient task log failure")

    monkeypatch.setattr(task_center, "_finish_profiler_run_record", fail_finish_once)
    response = _request_confirmation(env)
    payload = response.get_json()
    assert "run_id" in payload, json.dumps(payload, ensure_ascii=False)
    run_id = payload["run_id"]
    profiler_task_id = payload["profiler_task_id"]

    assert env["started"].wait(1)
    env["release"].set()
    assert env["service"].wait_for_task(profiler_task_id, timeout=2)
    assert profiler_task_id not in env["service"]._running_threads
    assert env["database"].fetch_one(
        "SELECT status FROM profiler_tasks WHERE id = ?",
        (profiler_task_id,),
    )["status"] == "completed"
    assert env["database"].fetch_one(
        "SELECT status FROM task_logs WHERE id = ?",
        (run_id,),
    )["status"] == "running"
    execution_log = env["run_log_root"] / run_id / "execution.log"
    assert execution_log.is_file()
    assert RAW_SECRET in execution_log.read_text(encoding="utf-8")

    monkeypatch.setattr(task_center, "_finish_profiler_run_record", original_finish)
    result = task_center.reconcile_profiler_runs()

    assert result["reconciled"] == 1
    assert env["database"].fetch_one(
        "SELECT status FROM task_logs WHERE id = ?",
        (run_id,),
    )["status"] == "success"
    recovered_run = env["database"].fetch_one(
        "SELECT * FROM task_logs WHERE id = ?",
        (run_id,),
    )
    recovered_artifacts = json.loads(recovered_run["result_json"])["artifact_refs"]
    assert len(recovered_artifacts) == 2
    assert recovered_artifacts[0]["format"] == "collapsed"
    assert all(len(a["sha256"]) == 64 and a["size"] > 0 for a in recovered_artifacts)
    recovered_facts = recovered_artifacts[1]
    assert recovered_facts["artifact_type"] == "cpu_profile_facts"
    assert recovered_facts["format"] == "json"
    assert recovered_facts.get("headline_total_samples", 0) > 0, recovered_facts
    assert recovered_facts["headline_top_self_method"]
    facts_path = env["profiler_root"] / run_id / Path(recovered_facts["path"]).name
    assert json.loads(facts_path.read_text(encoding="utf-8"))["status"] == "success"
    events = env["store"].list_events(env["session"]["id"], user_id=USER_ID)
    final = [event for event in events if event["run_id"] == run_id and event["type"] == "evidence"]
    assert len(final) == 1
    assert final[0]["payload"]["evidence"]["target_snapshot"]["pod_name"] == "orders-new"
    assert final[0]["payload"]["evidence"]["attributes"]["headline_top_self_method"] == (
        recovered_facts["headline_top_self_method"]
    )
    completion_audits = env["database"].fetch_all(
        """SELECT * FROM audit_logs
           WHERE user_id = ? AND action = 'task_executed'
             AND resource_type = 'task_run' AND resource_id = ?""",
        (USER_ID, run_id),
    )
    assert len(completion_audits) == 1
    assert task_center.reconcile_profiler_runs() == {
        "scanned": 0,
        "reconciled": 0,
        "failed": 0,
    }


def test_rejects_mismatch_between_resolved_target_and_connection(profiler_confirmation_env, monkeypatch):
    env = profiler_confirmation_env
    resolve = mcp_proxy.resolve_mcp_token_connection

    def inconsistent(entry):
        result, error = resolve(entry)
        result["runtime_target"]["pod_name"] = "other-instance"
        return result, error

    monkeypatch.setattr(mcp_proxy, "resolve_mcp_token_connection", inconsistent)
    response = _request_confirmation(env)
    assert response.status_code == 409
    assert not env["started"].is_set()
    assert env["database"].count("profiler_tasks") == 0
    assert env["database"].fetch_one("SELECT status FROM task_logs")["status"] == "failed"


def test_restart_reconciles_unsubmitted_confirmation_once(profiler_confirmation_env, monkeypatch):
    from services import profiler_recovery

    env = profiler_confirmation_env
    db = env["database"]
    # Simulate a service exiting between reservation and the first instruction of its worker.
    monkeypatch.setattr(env["service"], "_run_task", lambda *args: None)
    payload = _request_confirmation(env).get_json()
    task_id, run_id = payload["profiler_task_id"], payload["run_id"]
    env["service"]._running_threads[task_id].join(2)
    env["service"]._release_slot(env["service"]._active_tasks[task_id])
    assert db.exists("profiler_tasks", "id=? AND status='starting'", (task_id,))
    assert not env["started"].is_set()
    monkeypatch.setattr(profiler_recovery, "_PROCESS", "new-instance")
    assert task_center.reconcile_profiler_runs()["reconciled"] == 0  # original PID still alive
    monkeypatch.setattr(profiler_recovery, "_pid_exited", lambda pid: True)
    assert task_center.reconcile_profiler_runs()["reconciled"] == 1
    assert task_center.reconcile_profiler_runs()["reconciled"] == 0
    assert db.exists("profiler_tasks", "id=? AND status='failed' AND output_path IS NULL", (task_id,))
    run = db.fetch_one("SELECT * FROM task_logs WHERE id=?", (run_id,))
    assert run["status"] == "failed" and json.loads(run["result_json"])["artifact_refs"] == []
    events = env["store"].list_events(env["session"]["id"], user_id=USER_ID)
    assert [e["type"] for e in events if e["run_id"] == run_id and e["type"] in ("failed", "evidence")] == ["failed"]


def test_profiler_worker_start_failure_does_not_leave_running_state(
    profiler_confirmation_env,
    monkeypatch,
):
    env = profiler_confirmation_env

    def fail_start(_thread):
        raise RuntimeError("thread start rejected")

    monkeypatch.setattr(profiler_service_module.threading.Thread, "start", fail_start)
    response = _request_confirmation(env)
    payload = response.get_json()

    assert response.status_code == 409
    assert payload["success"] is False
    assert env["service"]._running_threads == {}
    profiler_task = env["database"].fetch_one("SELECT * FROM profiler_tasks")
    task_log = env["database"].fetch_one("SELECT * FROM task_logs")
    assert profiler_task["status"] == "failed"
    assert task_log["status"] == "failed"


def test_profiler_recovery_rejects_uncontained_run_id():
    with pytest.raises(ValueError, match="invalid run_id"):
        task_center._profiler_recovery_result({
            "run_id": "../escape",
            "status": "completed",
            "output_path": "data/profiler/escape/report.html",
        })
    with pytest.raises(ValueError, match="invalid run_id"):
        task_center._finish_profiler_run_record(
            "../escape",
            {"status": "success", "log_ref": {"path": "../escape/execution.log"}},
        )


def test_confirmed_profiler_failure_updates_same_run_and_appends_one_failed_event(
    profiler_confirmation_env,
):
    env = profiler_confirmation_env
    env["state"]["fail"] = True

    response = _request_confirmation(env)
    payload = response.get_json()

    assert response.status_code == 200, payload["event"]["payload"]
    assert payload["status"] == "running"
    assert env["started"].wait(1)
    env["release"].set()
    assert env["service"].wait_for_task(payload["profiler_task_id"], timeout=2)

    database = env["database"]
    run = database.fetch_one("SELECT * FROM task_logs WHERE id = ?", (payload["run_id"],))
    profiler_task = database.fetch_one(
        "SELECT * FROM profiler_tasks WHERE id = ?",
        (payload["profiler_task_id"],),
    )
    assert run["status"] == "failed"
    assert profiler_task["status"] == "failed"
    assert len(database.fetch_all("SELECT * FROM task_logs")) == 1
    assert len(database.fetch_all("SELECT * FROM profiler_tasks")) == 1
    result = json.loads(run["result_json"])
    assert result["artifact_refs"] == []
    assert result["message"] == "CPU profiler execution failed"
    assert RAW_SECRET not in json.dumps(result, ensure_ascii=False)
    log_file = env["run_log_root"] / run["log_path"]
    assert RAW_SECRET in log_file.read_text(encoding="utf-8")

    events = env["store"].list_events(env["session"]["id"], user_id=USER_ID)
    failed = [event for event in events if event["run_id"] == payload["run_id"] and event["type"] == "failed"]
    assert len(failed) == 1
    assert failed[0]["payload"]["evidence"]["run_id"] == payload["run_id"]
    assert RAW_SECRET not in json.dumps(failed[0], ensure_ascii=False)

    replay = _request_confirmation(env, ensure_pending=False)
    assert replay.status_code == 409
    assert len(database.fetch_all("SELECT * FROM task_logs")) == 1
    assert len(database.fetch_all("SELECT * FROM profiler_tasks")) == 1
    replay_events = env["store"].list_events(env["session"]["id"], user_id=USER_ID)
    assert len([event for event in replay_events if event["run_id"] == payload["run_id"] and event["type"] == "failed"]) == 1


def _persisted_profiler_task(env):
    registration = mcp_proxy.list_user_mcp_registrations(USER_ID)[0]
    digest = mcp_proxy.mcp_source_revision_digest(registration, registration["tools"][0])
    return {
        "name": "CPU profiler",
        "execution_mode": "pod",
        "runtime": "shell",
        "target_json": json.dumps(_scope().to_dict()),
        "params_json": json.dumps({
            "execution_source": "mcp_tool",
            "source_id": f"{REGISTRATION_ID}:profiler_cpu",
            "registration_id": REGISTRATION_ID,
            "tool_name": "profiler_cpu",
            "source_snapshot": {
                "source": "mcp_tool",
                "source_id": f"{REGISTRATION_ID}:profiler_cpu",
                "registration_id": REGISTRATION_ID,
                "tool_name": "profiler_cpu",
            },
            "tool_params": {"duration": 30, "event": "cpu"},
            "source_revision_digest": digest,
            "agent_context": {
                "session_id": env["session"]["id"],
                "plan_id": "plan-profiler-confirmation",
                "action_id": "action-profiler-cpu",
                "plan_step_id": "cpu.profiler",
                "hypothesis_id": "hypothesis-cpu",
                "role_key": "cpu-performance-role",
            },
        }),
    }


@pytest.mark.parametrize("field", [
    "session_id", "plan_id", "action_id", "plan_step_id", "hypothesis_id", "role_key",
])
def test_profiler_preflight_rejects_forged_persisted_action_anchors(
    profiler_confirmation_env, field,
):
    env = profiler_confirmation_env
    task = _persisted_profiler_task(env)
    params = json.loads(task["params_json"])
    params["agent_context"][field] = f"forged-{field}"
    task["params_json"] = json.dumps(params)

    with task_center.governed_agent_execution():
        preflight = task_center._preflight_task_definition(task, USER_ID)

    assert preflight["can_run"] is False
    assert preflight["reason_code"] == "governed_action_invalid"
    assert env["database"].count("task_logs") == 0
    assert env["database"].count("profiler_tasks") == 0
    assert not env["started"].wait(0.1)


def test_profiler_preflight_is_ready_only_for_fixed_authoritative_cpu_parameters(
    profiler_confirmation_env,
):
    env = profiler_confirmation_env
    def task(params):
        draft = _persisted_profiler_task(env)
        metadata = json.loads(draft["params_json"])
        metadata["tool_params"] = params
        draft["params_json"] = json.dumps(metadata)
        return draft

    direct = task_center._preflight_task_definition(
        task({"duration": 30, "event": "cpu"}),
        USER_ID,
    )
    with task_center.governed_agent_execution():
        ready = task_center._preflight_task_definition(
            task({"duration": 30, "event": "cpu"}),
            USER_ID,
        )
        invalid_duration = task_center._preflight_task_definition(
            task({"duration": 31, "event": "cpu"}),
            USER_ID,
        )
        invalid_event = task_center._preflight_task_definition(
            task({"duration": 30, "event": "alloc"}),
            USER_ID,
        )

    assert direct["can_run"] is False
    assert direct["reason_code"] == "free_form_execution_forbidden"
    assert ready["can_run"] is True
    assert ready["status"] == "ready"
    assert invalid_duration["can_run"] is False
    assert invalid_duration["reason_code"] == "governed_action_invalid"
    assert invalid_event["can_run"] is False
    assert invalid_event["reason_code"] == "governed_action_invalid"
    assert env["database"].count("task_logs") == 0


def test_profiler_preflight_rejects_non_authoritative_params_without_plan_anchor(
    profiler_confirmation_env,
):
    env = profiler_confirmation_env
    draft = _persisted_profiler_task(env)
    metadata = json.loads(draft["params_json"])
    metadata["agent_context"] = {}
    metadata["tool_params"] = {"duration": 31, "event": "cpu"}
    draft["params_json"] = json.dumps(metadata)

    with task_center.governed_agent_execution():
        result = task_center._preflight_task_definition(draft, USER_ID)

    assert result["can_run"] is False
    assert result["reason_code"] == "execution_adapter_missing"
    assert env["database"].count("task_logs") == 0


def test_real_profiler_completion_generates_report_and_idempotent_service_memory_candidate(
    profiler_confirmation_env,
    tmp_path,
    monkeypatch,
):
    # Offline replay of the release workload, with real kernel and JVM frames.
    capture = Path(__file__).parent / "fixtures" / "hotspot.collapsed"
    monkeypatch.setattr(_ControlledWorkflow, "profile", capture.read_bytes())
    env = profiler_confirmation_env
    response = _request_confirmation(env)
    response_payload = response.get_json()
    run_id = response_payload["run_id"]
    profiler_task_id = response_payload["profiler_task_id"]

    assert response.status_code == 200
    assert env["started"].wait(1)
    env["release"].set()
    assert env["service"].wait_for_task(profiler_task_id, timeout=2)

    run = env["database"].fetch_one("SELECT * FROM task_logs WHERE id = ?", (run_id,))
    profiler_task = env["database"].fetch_one(
        "SELECT * FROM profiler_tasks WHERE id = ?",
        (profiler_task_id,),
    )
    assert run["status"] == "success"
    assert profiler_task["status"] == "completed"
    assert profiler_task["run_id"] == run_id

    loader = ReportContextLoader(session_store=env["store"])
    context = loader.load(env["session"]["id"], USER_ID)
    profiler_evidence = [item for item in context.evidence if item.evidence_type == "cpu_profile"]
    assert len(profiler_evidence) == 1
    assert profiler_evidence[0].run_id == run_id
    assert profiler_evidence[0].status == "success"
    assert profiler_evidence[0].target_snapshot["pod_name"] == "orders-new"
    from tools.run_cpu_release_e2e import HarnessConfig, _hot_method_in_facts, _matches_headline, _parse_collapsed_artifact
    profile = _parse_collapsed_artifact(capture)
    assert profile["total_samples"] == 3005
    assert profile["stack_count"] == 8
    assert profile["top_self_methods"][0]["samples"] == 2997
    assert _hot_method_in_facts(profile, HarnessConfig().expected_hot_method_regex)
    assert _matches_headline(profiler_evidence[0].to_dict(), profile)

    monkeypatch.setattr(report_writer_module, "REPORT_ROOT", tmp_path / "reports")
    monkeypatch.setattr(
        report_writer_module,
        "load_default_model_config",
        lambda user_id, database=None: None,
    )
    writer = ReportWriter(
        database=env["database"],
        session_store=env["store"],
        context_loader=loader,
    )
    generated = writer.generate(env["session"]["id"], USER_ID)
    report = generated["report_json"]

    assert report["status"] == "generated"
    assert "cpu_profile" not in {item["evidence_type"] for item in report["missing_evidence"]}
    assert any(
        "com.example.HotCpuApplication.spinCpu" in fact["text"].replace("/", ".")
        and profiler_evidence[0].evidence_id in fact["evidence_ids"]
        for fact in report["facts"]
    )
    assert report["confidence"] > 70
    assert run_id in report["evidence_run_ids"]
    assert report["root_causes"]
    from tools.run_cpu_release_e2e import _supports_profile_hotspot
    allowed_ids = set(report["evidence_ids"])
    assert _supports_profile_hotspot(report, profiler_evidence[0].evidence_id, allowed_ids)
    for statement in report["root_causes"] + report["exclusions"]:
        assert statement["evidence_ids"]
        assert set(statement["evidence_ids"]).issubset(allowed_ids)

    serialized_report = json.dumps(report, ensure_ascii=False)
    for private_value in (
        RAW_SECRET,
        "raw-profiler-output",
        "secret-token",
        "conn-orders-old",
        "conn-orders-new",
    ):
        assert private_value not in serialized_report
    assert "stdout" not in serialized_report.casefold()

    extractor = MemoryCandidateExtractor(
        memory_root=tmp_path / "memory",
        report_writer=writer,
    )
    first = extractor.append(generated, USER_ID, evidence_case_ids=[8123])
    second = extractor.append(generated, USER_ID, evidence_case_ids=[8123])
    candidate = first["candidates"][0]
    candidate_path = (
        tmp_path
        / "memory"
        / "services"
        / "prod"
        / "orders"
        / "orders-service"
        / "CANDIDATES.md"
    )
    content = candidate_path.read_text(encoding="utf-8")

    assert first["appended"] is True
    assert second["appended"] is False
    assert candidate["status"] == "pending_review"
    assert candidate["source_report_id"] == report["report_id"]
    assert run_id in candidate["evidence_run_ids_json"]
    assert candidate["evidence_case_ids_json"] == ["8123"]
    assert content.count("candidate_id:") == 1
    assert "status: pending_review" in content
    assert f"source_report_id: {report['report_id']}" in content
    assert run_id in content
    assert 'evidence_case_ids_json: ["8123"]' in content


def test_sparse_completed_profile_stays_unresolved_through_report_and_memory(
    profiler_confirmation_env, tmp_path, monkeypatch,
):
    from services.agent_harness.memory_candidate_extractor import MemoryCandidateError

    # A deliberately concentrated small sample must not qualify solely on percentage.
    monkeypatch.setattr(_ControlledWorkflow, "profile", b"java/lang/Thread.run;com/example/Hot.spinCpu 19\n")
    env = profiler_confirmation_env
    response = _request_confirmation(env)
    assert response.status_code == 200
    payload = response.get_json()
    assert env["started"].wait(2)
    env["release"].set()
    assert env["service"].wait_for_task(payload["profiler_task_id"], timeout=8)
    run = env["database"].fetch_one("SELECT status FROM task_logs WHERE id=?", (payload["run_id"],))
    assert run["status"] == "success"
    loader = ReportContextLoader(session_store=env["store"])
    context = loader.load(env["session"]["id"], USER_ID)
    evidence, = [item for item in context.evidence if item.evidence_type == "cpu_profile"]
    assert evidence.run_id == payload["run_id"]
    assert evidence.attributes["headline_total_samples"] == 19
    assert evidence.attributes["headline_top_self_samples"] == 19
    assert evidence.attributes["headline_top_self_percent"] == 100
    monkeypatch.setattr(report_writer_module, "REPORT_ROOT", tmp_path / "reports")
    monkeypatch.setattr(report_writer_module, "load_default_model_config", lambda *a, **kw: None)
    writer = ReportWriter(database=env["database"], session_store=env["store"], context_loader=loader)
    saved = writer.generate(env["session"]["id"], USER_ID)
    report = writer.get_report(saved["report_id"], USER_ID)["report_json"]
    assert report["status"] == "generated" and report["confidence"] == 0
    assert not report["root_causes"] and not report["exclusions"]
    assert not any(item["evidence_type"] == "cpu_profile" for item in report["missing_evidence"])
    assert any(item.get("field") == "headline_total_samples" and evidence.evidence_id in item["evidence_ids"]
               for item in report["unresolved_items"])
    assert "19" in report["summary"] and "样本" in report["summary"]
    assert "不能" in report["root_cause"]
    from tools.run_cpu_release_e2e import _supports_profile_hotspot
    assert not _supports_profile_hotspot(report, evidence.evidence_id, set(report["evidence_ids"]))
    markdown, = (tmp_path / "reports").rglob("*.md")
    content = markdown.read_text(encoding="utf-8")
    assert report["summary"] in content and report["root_cause"] in content
    assert writer.is_current(env["session"]["id"], USER_ID, saved)
    assert "missing authoritative evidence" not in str(report["recommendations"])
    extractor = MemoryCandidateExtractor(memory_root=tmp_path / "memory", report_writer=writer)
    with pytest.raises(MemoryCandidateError, match="cannot create"):
        extractor.append(saved, USER_ID)
    assert not list((tmp_path / "memory").rglob("CANDIDATES.md"))


def test_callback_cannot_publish_evidence_after_ownership_change(profiler_confirmation_env):
    env = profiler_confirmation_env
    payload = _request_confirmation(env).get_json()
    assert env["started"].wait(1)
    task_id = payload["profiler_task_id"]
    env["database"].update("profiler_tasks", {"user_id": None}, "id=?", (task_id,))
    env["release"].set()
    assert env["service"].wait_for_task(task_id, timeout=3)
    run = env["database"].fetch_one("SELECT * FROM task_logs WHERE id=?", (payload["run_id"],))
    assert run["status"] == "failed"
    assert not json.loads(run["result_json"])["artifact_refs"]
    events = env["store"].list_events(env["session"]["id"], user_id=USER_ID)
    assert not any(e["type"] == "evidence" and e["run_id"] == run["id"] for e in events)
