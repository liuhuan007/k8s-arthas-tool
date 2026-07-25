import json
import multiprocessing
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from flask import Flask

from api import agent as agent_module
from backend.agent.diagnosis_role_contracts import AgentDelegationTask, DiagnosisRoleResult
from backend.config import Config
from models import db as db_module
from models.db import Database
from services.agent_harness.action_executor import ActionExecutor
from services.agent_harness.contracts import AgentEvent, DiagnosisPlan, DiagnosisScope, PlanStep
from services.agent_harness.safety_gate import AgentEventConfirmationStore
from services.agent_harness.session_store import AgentSessionStore


@pytest.fixture
def agent_database(tmp_path, monkeypatch):
    original_db_file = Config.DB_FILE
    Config.DB_FILE = str(tmp_path / "task8-agent.db")
    Database._instance = None
    db_module._db_instance = None
    database = Database()
    database.initialize()
    for user_id in (9001, 9002):
        database.execute(
            "INSERT INTO users (id, username, password_hash, role, status) VALUES (?, ?, ?, ?, ?)",
            (user_id, f"task8-user-{user_id}", "hash", "user", "active"),
        )
    yield database
    Database._instance = None
    db_module._db_instance = None
    Config.DB_FILE = original_db_file


def _scope(service="orders-service"):
    return DiagnosisScope(
        scope_type="service",
        cluster_name="prod",
        namespace="orders",
        service_name=service,
        runtime_target={"status": "resolved", "pod_name": "orders-1"},
    )


def _session(store, user_id=9001):
    return store.create_session(user_id, "diagnosis", _scope(), "CPU is high")


def _status(response):
    return response[1] if isinstance(response, tuple) else response.status_code


def _plan(session_id, action_id="act-1", plan_id="plan-1", requires_confirmation=True):
    return DiagnosisPlan(
        plan_id=plan_id,
        session_id=session_id,
        scope_key=_scope().stable_key(),
        version=1,
        status="active",
        steps=[
            PlanStep(
                action_id=action_id,
                plan_step_id="step-1",
                hypothesis_id="h1",
                role_key="cpu-role",
                execution_source="tool_package",
                source_id="12",
                params={"top_n": 10},
                risk_level="high",
                 requires_confirmation=requires_confirmation,
                evidence_expectation=("snapshot",),
                timeout_seconds=60,
                display={"name": "CPU snapshot"},
            )
        ],
    )


class _Assembler:
    def __init__(self, **kwargs):
        pass

    def assemble(self, scope, problem, user_id, session_id=None):
        from services.agent_harness.contracts import ContextBundle

        return ContextBundle(
            session_id=session_id or "session",
            user_id=user_id,
            scope=scope.to_dict(),
            runtime_target={"status": "resolved", "pod_name": "orders-2"},
            scope_key=scope.stable_key(),
            problem=problem,
            scene="diagnosis",
            problem_analysis={"hypotheses": [{"hypothesis_id": "h1", "title": "CPU", "confidence": 90}]},
        )


class _Coordinator:
    def __init__(self, **kwargs):
        pass

    def coordinate(self, context, selected_role_key=None):
        return [
            AgentDelegationTask(
                id="task-1",
                session_id=context.session_id,
                role_key="cpu-role",
                input_payload={
                    "context": context.to_dict(),
                    "expected_output_schema": {"type": "object"},
                },
            )
        ]

    def run(self, context, tasks):
        return [
            DiagnosisRoleResult(
                role_key="cpu-role",
                role_version="1.0.0",
                hypotheses=[{"title": "CPU", "confidence": 90, "required_evidence": ["snapshot"]}],
                capability_requests=[],
                confidence=90,
            )
        ]


class _Planner:
    def __init__(self, **kwargs):
        pass

    def build_plan(self, context, role_results, capabilities):
        return _plan(context.session_id)


def test_plan_endpoint_is_owner_filtered_and_persists_ordered_typed_events(agent_database, monkeypatch):
    store = AgentSessionStore(database=agent_database)
    session = _session(store)
    coordinator_args = {}
    monkeypatch.setattr(agent_module, "get_agent_session_store", lambda database=None: store)
    monkeypatch.setattr(agent_module, "ContextAssembler", _Assembler)
    monkeypatch.setattr(
        agent_module,
        "build_agent_coordinator",
        lambda **kwargs: coordinator_args.update(kwargs) or _Coordinator(),
    )
    monkeypatch.setattr(agent_module, "DiagnosisPlanner", _Planner)
    monkeypatch.setattr(agent_module, "current_user", SimpleNamespace(id=9001))

    app = Flask(__name__)
    with app.test_request_context(
        f"/api/agent/sessions/{session['id']}/plan",
        method="POST",
        json={
            "scope": _scope().to_dict(),
            "runtime": "builtin",
            "runtime_name": "builtin",
            "agentscope_driver": "module.path",
            "agent_factory": "module.path",
            "model_config_id": 999,
        },
    ):
        response = agent_module.plan_agent_session.__wrapped__(session["id"])

    data = response.get_json()
    assert response.status_code == 200
    assert data["plan"]["steps"][0]["action_id"] == "act-1"
    assert data["scope"]["runtime_target"]["status"] == "resolved"
    assert data["scope"]["runtime_target"]["pod_name"] == "orders-2"
    serialized = json.dumps(data)
    assert "token" not in serialized.lower()
    assert "prompt" not in serialized.lower()
    assert "canonical_draft" not in serialized
    assert [event["type"] for event in store.list_events(session["id"], user_id=9001)] == ["role_start", "role_result", "plan"]
    assert set(coordinator_args) == {"role_registry", "session_store"}

    monkeypatch.setattr(agent_module, "current_user", SimpleNamespace(id=9002))
    with app.test_request_context(
        f"/api/agent/sessions/{session['id']}/plan",
        method="POST",
        json={},
    ):
        response = agent_module.plan_agent_session.__wrapped__(session["id"])
    assert _status(response) == 404


def test_plan_endpoint_rejects_stable_scope_mismatch_and_closed_or_corrupt_sessions(agent_database, monkeypatch):
    store = AgentSessionStore(database=agent_database)
    session = _session(store)
    monkeypatch.setattr(agent_module, "get_agent_session_store", lambda database=None: store)
    monkeypatch.setattr(agent_module, "current_user", SimpleNamespace(id=9001))
    app = Flask(__name__)

    with app.test_request_context(
        f"/api/agent/sessions/{session['id']}/plan",
        method="POST",
        json={"scope": _scope("other-service").to_dict()},
    ):
        response = agent_module.plan_agent_session.__wrapped__(session["id"])
    assert _status(response) == 409

    store.update_session(session["id"], 9001, status="closed")
    with app.test_request_context(
        f"/api/agent/sessions/{session['id']}/plan",
        method="POST",
        json={},
    ):
        response = agent_module.plan_agent_session.__wrapped__(session["id"])
    assert _status(response) == 409


class _Gate:
    def __init__(self):
        self.calls = []
        self.token = "opaque-server-token"

    def evaluate(self, action, scope, user_id):
        self.calls.append(dict(action))
        if action.get("confirmation", {}).get("token") == self.token:
            return SimpleNamespace(
                status="allow",
                reason_code="confirmed",
                message="confirmed",
                risk_level="high",
                canonical_draft={"execution_source": "tool_package", "params_json": "{}", "target_json": "{}"},
                canonical_draft_hash="hash",
                required_action={},
                preflight={},
                confirmation={},
                to_dict=lambda: {"status": "allow", "reason_code": "confirmed"},
            )
        return SimpleNamespace(
            status="need_confirmation",
            reason_code="confirmation_required",
            message="confirm",
            risk_level="high",
            canonical_draft={},
            canonical_draft_hash="",
            required_action={},
            preflight={},
            confirmation={"token": self.token, "expires_at": "2099-01-01T00:00:00+00:00"},
            to_dict=lambda: {"status": "need_confirmation", "reason_code": "confirmation_required"},
        )


class _AllowGate:
    def evaluate(self, action, scope, user_id):
        return SimpleNamespace(
            status="allow",
            reason_code="allowed",
            message="allowed",
            risk_level="low",
            canonical_draft={"execution_source": "tool_package", "params_json": "{}", "target_json": "{}"},
            canonical_draft_hash="hash",
            required_action={},
            preflight={},
            confirmation={},
            to_dict=lambda: {"status": "allow", "reason_code": "allowed"},
        )


class _Bridge:
    def __init__(self, status="completed"):
        self.calls = 0
        self.status = status

    def execute_task_action(self, action, user_id):
        self.calls += 1
        return AgentEvent(
            "evidence",
            {"run_id": "run-1", "action_id": action["action_id"]},
            run_id="run-1",
            status=self.status,
        )


class _BlockingBridge(_Bridge):
    def __init__(self, release_event):
        super().__init__()
        self._release_event = release_event

    def execute_task_action(self, action, user_id):
        self.calls += 1
        self._release_event.wait(20)
        return AgentEvent("evidence", {"run_id": "run-1", "action_id": action["action_id"]}, run_id="run-1")


class _ScopeResolver:
    def resolve(self, scope, user_id):
        return scope


class _Registry:
    def get_role(self, key):
        return SimpleNamespace(role_key=key, status="published", supported_scope_types=("service",))

    def find_candidate(self, source, source_id, scope, expert, user_id):
        return SimpleNamespace(
            source=source,
            source_id=str(source_id),
            role_key=expert.role_key,
            risk_level="high",
            available=True,
            source_revision_digest="a" * 64,
            parameters_schema={
                "type": "object",
                "properties": {"top_n": {"type": "integer", "minimum": 1, "maximum": 10}},
                "additionalProperties": False,
            },
        )


class _TightSchemaRegistry(_Registry):
    def find_candidate(self, source, source_id, scope, expert, user_id):
        option = super().find_candidate(source, source_id, scope, expert, user_id)
        option.parameters_schema = {
            "type": "object",
            "properties": {"top_n": {"type": "integer", "minimum": 1, "maximum": 5}},
            "additionalProperties": False,
        }
        return option


def _execute_action_in_process(db_path, session_id, output_queue, barrier, release_event, ready_value, finished_value):
    from backend.config import Config as ChildConfig
    from models import db as child_db_module
    from models.db import Database as ChildDatabase

    ChildConfig.DB_FILE = db_path
    ChildDatabase._instance = None
    child_db_module._db_instance = None
    database = ChildDatabase()
    store = AgentSessionStore(database=database)
    bridge = _BlockingBridge(release_event)
    executor = ActionExecutor(
        session_store=store,
        scope_resolver=_ScopeResolver(),
        capability_registry=_Registry(),
        safety_gate=_Gate(),
        bridge=bridge,
    )
    with ready_value.get_lock():
        ready_value.value += 1
    barrier.wait(20)
    event = executor.execute(session_id, "act-multiprocess", confirmed=True, user_id=9001)
    with finished_value.get_lock():
        finished_value.value += 1
    output_queue.put({"event_type": event.event_type, "bridge_calls": bridge.calls})


def _consume_confirmation_in_process(db_path, binding, token, output_queue, barrier):
    from backend.config import Config as ChildConfig
    from models import db as child_db_module
    from models.db import Database as ChildDatabase

    ChildConfig.DB_FILE = db_path
    ChildDatabase._instance = None
    child_db_module._db_instance = None
    database = ChildDatabase()
    store = AgentEventConfirmationStore(database=database)
    barrier.wait(20)
    output_queue.put(store.consume(token, binding))


def test_action_executor_recovers_confirmation_token_server_side_and_is_idempotent(agent_database):
    store = AgentSessionStore(database=agent_database)
    session = _session(store)
    store.append_event(session["id"], AgentEvent("plan", {"plan": _plan(session["id"]).to_dict()}, status="completed"), user_id=9001)
    gate = _Gate()
    bridge = _Bridge()
    executor = ActionExecutor(
        session_store=store,
        scope_resolver=_ScopeResolver(),
        capability_registry=_Registry(),
        safety_gate=gate,
        bridge=bridge,
    )

    waiting = executor.execute(session["id"], "act-1", confirmed=False, user_id=9001)
    assert waiting.event_type == "need_confirmation"
    assert "opaque-server-token" not in json.dumps(waiting.to_dict())
    assert store.list_events(session["id"], user_id=9001)[-1]["type"] == "need_confirmation"

    completed = executor.execute(session["id"], "act-1", confirmed=True, user_id=9001)
    replay = executor.execute(session["id"], "act-1", confirmed=True, user_id=9001)
    assert completed.event_type == "evidence"
    assert replay.event_type == "evidence"
    assert completed.payload["run_id"] == "run-1"
    assert bridge.calls == 1
    assert any(call.get("confirmation", {}).get("token") == "opaque-server-token" for call in gate.calls)


def test_action_executor_preserves_failed_bridge_status(agent_database):
    store = AgentSessionStore(database=agent_database)
    session = _session(store)
    plan = _plan(session["id"], requires_confirmation=False)
    store.append_event(
        session["id"],
        AgentEvent("plan", {"plan": plan.to_dict()}, status="completed"),
        user_id=9001,
    )
    executor = ActionExecutor(
        session_store=store,
        scope_resolver=_ScopeResolver(),
        capability_registry=_Registry(),
        safety_gate=_AllowGate(),
        bridge=_Bridge(status="failed"),
    )

    event = executor.execute(session["id"], "act-1", confirmed=True, user_id=9001)

    assert event.event_type == "evidence"
    assert event.status == "failed"


def test_action_executor_concurrent_calls_create_at_most_one_run(agent_database):
    store = AgentSessionStore(database=agent_database)
    session = _session(store)
    store.append_event(session["id"], AgentEvent("plan", {"plan": _plan(session["id"], "act-concurrent").to_dict()}, status="completed"), user_id=9001)
    gate = _Gate()
    bridge = _Bridge()
    original_execute = bridge.execute_task_action

    def slow_execute(action, user_id):
        time.sleep(0.02)
        return original_execute(action, user_id)

    bridge.execute_task_action = slow_execute
    executor = ActionExecutor(session_store=store, scope_resolver=_ScopeResolver(), capability_registry=_Registry(), safety_gate=gate, bridge=bridge)
    executor.execute(session["id"], "act-concurrent", confirmed=False, user_id=9001)

    with ThreadPoolExecutor(max_workers=8) as pool:
        events = list(pool.map(lambda _: executor.execute(session["id"], "act-concurrent", True, 9001), range(8)))

    assert all(event.event_type == "evidence" for event in events)
    assert bridge.calls == 1


def test_action_executor_rejects_confirmation_from_an_older_active_plan(agent_database):
    store = AgentSessionStore(database=agent_database)
    session = _session(store)
    store.append_event(
        session["id"],
        AgentEvent("plan", {"plan": _plan(session["id"], plan_id="plan-1").to_dict()}, status="completed"),
        user_id=9001,
    )
    gate = _Gate()
    bridge = _Bridge()
    executor = ActionExecutor(
        session_store=store,
        scope_resolver=_ScopeResolver(),
        capability_registry=_Registry(),
        safety_gate=gate,
        bridge=bridge,
    )

    waiting = executor.execute(session["id"], "act-1", confirmed=False, user_id=9001)
    assert waiting.event_type == "need_confirmation"

    store.append_event(
        session["id"],
        AgentEvent("plan", {"plan": _plan(session["id"], plan_id="plan-2").to_dict()}, status="completed"),
        user_id=9001,
    )

    rejected = executor.execute(session["id"], "act-1", confirmed=True, user_id=9001)
    assert rejected.event_type == "deny"
    assert rejected.payload["reason_code"] == "confirmation_not_pending"
    assert bridge.calls == 0


def test_action_executor_does_not_retry_after_unfinished_tool_start(agent_database):
    store = AgentSessionStore(database=agent_database)
    session = _session(store)
    plan = _plan(session["id"])
    store.append_event(
        session["id"],
        AgentEvent("plan", {"plan": plan.to_dict()}, status="completed"),
        user_id=9001,
    )
    store.append_event(
        session["id"],
        AgentEvent(
            "tool_start",
            {"action_id": "act-1", "plan_step_id": "step-1"},
            status="running",
            action_id="act-1",
            plan_step_id="step-1",
        ),
        user_id=9001,
    )
    gate = _Gate()
    bridge = _Bridge()
    executor = ActionExecutor(
        session_store=store,
        scope_resolver=_ScopeResolver(),
        capability_registry=_Registry(),
        safety_gate=gate,
        bridge=bridge,
    )

    event = executor.execute(session["id"], "act-1", confirmed=False, user_id=9001)
    assert event.event_type == "tool_start"
    assert bridge.calls == 0


def test_action_executor_uses_durable_atomic_claim_across_processes(agent_database):
    store = AgentSessionStore(database=agent_database)
    session = _session(store)
    store.append_event(
        session["id"],
        AgentEvent(
            "plan",
            {"plan": _plan(session["id"], "act-multiprocess").to_dict()},
            status="completed",
        ),
        user_id=9001,
    )
    parent_executor = ActionExecutor(
        session_store=store,
        scope_resolver=_ScopeResolver(),
        capability_registry=_Registry(),
        safety_gate=_Gate(),
        bridge=_Bridge(),
    )
    waiting = parent_executor.execute(session["id"], "act-multiprocess", confirmed=False, user_id=9001)
    assert waiting.event_type == "need_confirmation"

    context = multiprocessing.get_context("spawn")
    output_queue = context.Queue()
    barrier = context.Barrier(2)
    release_event = context.Event()
    ready_value = context.Value("i", 0)
    finished_value = context.Value("i", 0)
    processes = [
        context.Process(
            target=_execute_action_in_process,
            args=(agent_database._db_file, session["id"], output_queue, barrier, release_event, ready_value, finished_value),
        )
        for _ in range(2)
    ]
    for process in processes:
        process.start()
    deadline = time.time() + 20
    while ready_value.value < 2 and time.time() < deadline:
        time.sleep(0.05)
    assert ready_value.value == 2
    deadline = time.time() + 20
    while finished_value.value < 1 and time.time() < deadline:
        time.sleep(0.05)
    release_event.set()
    outputs = [output_queue.get(timeout=20) for _ in processes]
    for process in processes:
        process.join(timeout=20)
        assert process.exitcode == 0

    assert sum(item["bridge_calls"] for item in outputs) == 1
    assert finished_value.value == 2
    assert sorted(item["event_type"] for item in outputs) == ["evidence", "tool_start"]


def test_action_executor_rejects_unsafe_persisted_plan_without_runner(agent_database):
    store = AgentSessionStore(database=agent_database)
    session = _session(store)
    unsafe_plan = _plan(session["id"], "act-unsafe").to_dict()
    unsafe_plan["steps"][0]["params"]["nested"] = {"command": "rm -rf /"}
    store.append_event(
        session["id"],
        AgentEvent("plan", {"plan": unsafe_plan}, status="completed"),
        user_id=9001,
    )
    bridge = _Bridge()
    executor = ActionExecutor(
        session_store=store,
        scope_resolver=_ScopeResolver(),
        capability_registry=_Registry(),
        safety_gate=_AllowGate(),
        bridge=bridge,
    )

    event = executor.execute(session["id"], "act-unsafe", confirmed=False, user_id=9001)

    assert event.event_type == "deny"
    assert event.payload["reason_code"] == "corrupt_plan"
    assert bridge.calls == 0


@pytest.mark.parametrize("anchor", ["session_id", "scope_key"])
def test_action_executor_rejects_persisted_plan_with_empty_anchor(agent_database, anchor):
    store = AgentSessionStore(database=agent_database)
    session = _session(store)
    invalid_plan = _plan(session["id"], "act-empty-anchor").to_dict()
    invalid_plan[anchor] = ""
    store.append_event(
        session["id"],
        AgentEvent("plan", {"plan": invalid_plan}, status="completed"),
        user_id=9001,
    )
    bridge = _Bridge()
    executor = ActionExecutor(
        session_store=store,
        scope_resolver=_ScopeResolver(),
        capability_registry=_Registry(),
        safety_gate=_AllowGate(),
        bridge=bridge,
    )

    event = executor.execute(session["id"], "act-empty-anchor", confirmed=False, user_id=9001)

    assert event.event_type == "deny"
    assert event.payload["reason_code"] == "corrupt_plan"
    assert bridge.calls == 0


def test_action_executor_revalidates_params_against_current_authoritative_schema(agent_database):
    store = AgentSessionStore(database=agent_database)
    session = _session(store)
    plan = _plan(session["id"], "act-schema").to_dict()
    store.append_event(
        session["id"],
        AgentEvent("plan", {"plan": plan}, status="completed"),
        user_id=9001,
    )
    bridge = _Bridge()
    executor = ActionExecutor(
        session_store=store,
        scope_resolver=_ScopeResolver(),
        capability_registry=_TightSchemaRegistry(),
        safety_gate=_AllowGate(),
        bridge=bridge,
    )

    event = executor.execute(session["id"], "act-schema", confirmed=False, user_id=9001)

    assert event.event_type == "deny"
    assert event.payload["reason_code"] == "invalid_parameters"
    assert bridge.calls == 0


def test_confirmation_store_is_shared_and_single_use_across_store_instances(agent_database):
    store = AgentSessionStore(database=agent_database)
    session = _session(store)
    binding = {
        "user_id": 9001,
        "session_id": session["id"],
        "plan_id": "plan-1",
        "action_id": "act-1",
        "scope_key": _scope().stable_key(),
        "source": "tool_package",
        "source_id": "12",
        "params": {"top_n": 10},
    }
    issued = AgentEventConfirmationStore(
        database=agent_database,
        token_factory=lambda: "cross-worker-confirmation-token",
    ).issue(binding)
    stored_confirmation = agent_database.fetch_one(
        "SELECT payload_json FROM agent_events WHERE id = ?",
        (issued["token"],),
    )
    assert "binding_hash" not in json.dumps(
        ActionExecutor._redact_payload(json.loads(stored_confirmation["payload_json"]))
    )
    worker_b = AgentEventConfirmationStore(database=agent_database)

    assert worker_b.consume(issued["token"], binding) == "accepted"
    assert worker_b.consume(issued["token"], binding) == "mismatch"
    persisted = agent_database.fetch_one(
        "SELECT status FROM agent_events WHERE id = ?",
        (issued["token"],),
    )
    assert persisted["status"] == "consumed"


def test_durable_confirmation_rejects_wrong_binding_and_persists_expiry(agent_database):
    store = AgentSessionStore(database=agent_database)
    session = _session(store)
    now = [datetime(2026, 7, 19, 12, 0, tzinfo=timezone.utc)]
    binding = {
        "user_id": 9001,
        "session_id": session["id"],
        "plan_id": "plan-expiry",
        "action_id": "act-expiry",
        "scope_key": _scope().stable_key(),
        "source": "tool_package",
        "source_id": "12",
        "params": {"top_n": 10},
    }
    confirmation_store = AgentEventConfirmationStore(
        database=agent_database,
        ttl_seconds=30,
        clock=lambda: now[0],
        token_factory=lambda: "durable-expiry-token",
    )
    issued = confirmation_store.issue(binding)

    assert confirmation_store.consume(
        issued["token"], {**binding, "action_id": "other-action"}
    ) == "mismatch"
    now[0] += timedelta(seconds=31)
    assert confirmation_store.consume(issued["token"], binding) == "expired"
    persisted = agent_database.fetch_one(
        "SELECT status FROM agent_events WHERE id = ?",
        (issued["token"],),
    )
    assert persisted["status"] == "expired"


def test_action_executor_defaults_to_durable_confirmation_store(agent_database):
    store = AgentSessionStore(database=agent_database)
    executor = ActionExecutor(
        session_store=store,
        scope_resolver=_ScopeResolver(),
        capability_registry=_Registry(),
        bridge=_Bridge(),
    )

    assert isinstance(executor._safety_gate._confirmation_store, AgentEventConfirmationStore)


def test_confirmation_store_allows_only_one_cross_process_consumer(agent_database):
    store = AgentSessionStore(database=agent_database)
    session = _session(store)
    binding = {
        "user_id": 9001,
        "session_id": session["id"],
        "plan_id": "plan-cross-process",
        "action_id": "act-cross-process",
        "scope_key": _scope().stable_key(),
        "source": "tool_package",
        "source_id": "12",
        "params": {"top_n": 10},
    }
    issued = AgentEventConfirmationStore(
        database=agent_database,
        token_factory=lambda: "cross-process-confirmation-token",
    ).issue(binding)

    context = multiprocessing.get_context("spawn")
    output_queue = context.Queue()
    barrier = context.Barrier(2)
    processes = [
        context.Process(
            target=_consume_confirmation_in_process,
            args=(agent_database._db_file, binding, issued["token"], output_queue, barrier),
        )
        for _ in range(2)
    ]
    for process in processes:
        process.start()
    outputs = [output_queue.get(timeout=20) for _ in processes]
    for process in processes:
        process.join(timeout=20)
        assert process.exitcode == 0

    assert sorted(outputs) == ["accepted", "mismatch"]
