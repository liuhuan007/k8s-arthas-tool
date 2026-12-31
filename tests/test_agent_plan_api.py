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
from models.db import Database
from services.agent_harness.action_executor import ActionExecutor
from services.agent_harness.contracts import AgentEvent, DiagnosisPlan, DiagnosisScope, PlanStep
from services.agent_harness.diagnosis_planning_service import DiagnosisPlanningService
from services.agent_harness.report_context import ReportContextError, _events_before_plan, load_current_plan
from services.agent_harness.safety_gate import AgentEventConfirmationStore
from services.agent_harness.session_store import AgentSessionStore
from tests.db_singletons import reset_db_singletons


@pytest.fixture
def agent_database(tmp_path, monkeypatch):
    original_db_file = Config.DB_FILE
    Config.DB_FILE = str(tmp_path / "task8-agent.db")
    reset_db_singletons()
    database = Database()
    database.initialize()
    for user_id in (9001, 9002):
        database.execute(
            "INSERT INTO users (id, username, password_hash, role, status) VALUES (?, ?, ?, ?, ?)",
            (user_id, f"task8-user-{user_id}", "hash", "user", "active"),
        )
    yield database
    reset_db_singletons()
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
    monkeypatch.setattr(agent_module.agent_runtime, "ContextAssembler", _Assembler)
    monkeypatch.setattr(
        "services.agent_harness.agent_coordinator_factory.build_agent_coordinator",
        lambda **kwargs: coordinator_args.update(kwargs) or _Coordinator(),
    )
    monkeypatch.setattr(agent_module.agent_runtime, "DiagnosisPlanner", _Planner)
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
        rejected = agent_module.plan_agent_session.__wrapped__(session["id"])
    assert _status(rejected) == 400

    with app.test_request_context(
        f"/api/agent/sessions/{session['id']}/plan",
        method="POST",
        json={"scope": _scope().to_dict()},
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
    assert [event["type"] for event in store.list_events(session["id"], user_id=9001)] == ["plan_start", "role_start", "role_result", "plan"]
    assert set(coordinator_args) == {"role_registry", "session_store"}

    with app.test_request_context(
        f"/api/agent/sessions/{session['id']}/plan",
        method="POST",
        json={},
    ):
        replay = agent_module.plan_agent_session.__wrapped__(session["id"])
    assert replay.status_code == 200
    assert [event["type"] for event in store.list_events(session["id"], user_id=9001)] == ["plan_start", "role_start", "role_result", "plan"]

    with app.test_request_context(
        f"/api/agent/sessions/{session['id']}/plan",
        method="POST",
        json={"problem": "a different incident"},
    ):
        mismatch = agent_module.plan_agent_session.__wrapped__(session["id"])
    assert _status(mismatch) == 409
    assert store.get_session(session["id"], user_id=9001)["problem"] == "CPU is high"

    with app.test_request_context(
        f"/api/agent/sessions/{session['id']}/plan",
        method="POST",
        json={"selected_role_key": "other-role"},
    ):
        role_mismatch = agent_module.plan_agent_session.__wrapped__(session["id"])
    assert _status(role_mismatch) == 409

    monkeypatch.setattr(agent_module, "current_user", SimpleNamespace(id=9002))
    with app.test_request_context(
        f"/api/agent/sessions/{session['id']}/plan",
        method="POST",
        json={},
    ):
        response = agent_module.plan_agent_session.__wrapped__(session["id"])
    assert _status(response) == 404


def test_run_endpoint_wires_thin_orchestrator_and_rejects_execution_overrides(agent_database, monkeypatch):
    store = AgentSessionStore(database=agent_database)
    session = _session(store)
    captured = {}

    class _RunState:
        state = "need_confirmation"

        @staticmethod
        def to_dict():
            return {
                "session_id": session["id"],
                "state": "need_confirmation",
                "current_action_id": "act-profiler",
                "required_action": "confirm_action",
            }

    class _RunOrchestrator:
        def __init__(self, **kwargs):
            captured["dependencies"] = set(kwargs)

        def advance(self, session_id, user_id, **kwargs):
            captured["advance"] = (session_id, user_id, kwargs)
            return _RunState()

    monkeypatch.setattr(agent_module, "get_agent_session_store", lambda database=None: store)
    monkeypatch.setattr(agent_module, "current_user", SimpleNamespace(id=9001))
    monkeypatch.setattr(agent_module, "DiagnosisRunOrchestrator", _RunOrchestrator)
    monkeypatch.setattr(agent_module, "_agent_planning_service", lambda selected_store: "planning")
    monkeypatch.setattr(agent_module, "_task8_action_executor", lambda selected_store: "executor")
    monkeypatch.setattr(agent_module, "ReportWriter", lambda **kwargs: SimpleNamespace())
    monkeypatch.setattr(agent_module, "MemoryCandidateExtractor", lambda **kwargs: "memory")

    run_plan = _plan(session["id"], action_id="act-profiler", plan_id="plan-profiler")
    store.append_event(
        session["id"],
        AgentEvent("plan", {"plan": run_plan.to_dict()}, status="completed"),
        user_id=9001,
    )
    store.append_event(
        session["id"],
        AgentEvent(
            "need_confirmation",
            {"risk_level": "high", "reason": "CPU sampling requires approval"},
            status="pending",
            action_id="act-profiler",
        ),
        user_id=9001,
    )

    app = Flask(__name__)
    with app.test_request_context(
        f"/api/agent/sessions/{session['id']}/run",
        method="POST",
        json={"trigger": "resume", "selected_role_key": "cpu-performance-role"},
    ):
        response, status = agent_module.advance_agent_diagnosis_run.__wrapped__(session["id"])

    assert status == 200
    assert response.get_json()["run"]["state"] == "need_confirmation"
    assert captured["dependencies"] == {
        "session_store",
        "planning_service",
        "action_executor",
        "report_writer",
        "memory_extractor",
    }
    assert captured["advance"] == (
        session["id"],
        9001,
        {"trigger": "resume", "selected_role_key": "cpu-performance-role"},
    )

    with app.test_request_context(
        f"/api/agent/sessions/{session['id']}/run",
        method="POST",
        json={"confirmed": True},
    ):
        rejected = agent_module.advance_agent_diagnosis_run.__wrapped__(session["id"])
    assert _status(rejected) == 400

    for invalid_body in (
        {"trigger": "force_execute"},
        {"trigger": "retry_failed", "retry_sequence": True},
        {"trigger": "retry_failed", "retry_sequence": -1},
        {"trigger": "resume", "retry_sequence": 4},
        {"trigger": "retry_failed", "retry_sequence": 4, "selected_role_key": "other"},
        {"trigger": None},
        {"trigger": ""},
        {"trigger": "   "},
        {"role_key": "cpu-performance-role"},
        {"selected_role_key": 123},
        {"trigger": "retry_failed", "reconciliation": {"action_id": "act-1", "outcome": "unknown"}},
    ):
        with app.test_request_context(
            f"/api/agent/sessions/{session['id']}/run",
            method="POST",
            json=invalid_body,
        ):
            invalid = agent_module.advance_agent_diagnosis_run.__wrapped__(session["id"])
        assert _status(invalid) == 400

    with app.test_request_context(
        f"/api/agent/sessions/{session['id']}/run",
        method="POST",
        data="{",
        content_type="application/json",
    ):
        malformed = agent_module.advance_agent_diagnosis_run.__wrapped__(session["id"])
    assert _status(malformed) == 400

    reconciliation_plan = _plan(session["id"])
    store.append_event(
        session["id"],
        AgentEvent("plan", {"plan": reconciliation_plan.to_dict()}, status="completed"),
        user_id=9001,
    )
    store.append_event(
        session["id"],
        AgentEvent(
            "need_action",
            {
                "reason_code": "action_claim_reconciliation_required",
                "attempt": 1,
            },
            status="completed",
            action_id="act-1",
        ),
        user_id=9001,
    )
    with app.test_request_context(
        f"/api/agent/sessions/{session['id']}/run",
        method="POST",
        json={
            "trigger": "retry_failed",
            "reconciliation": {"action_id": "act-1", "outcome": "not_started"},
        },
    ):
        reconciled, reconciled_status = agent_module.advance_agent_diagnosis_run.__wrapped__(session["id"])
    assert reconciled_status == 200
    assert reconciled.get_json()["run"]["state"] == "need_confirmation"
    assert len([
        item
        for item in store.list_events(session["id"], user_id=9001, limit=100)
        if item["type"] == "action_reconciliation_confirmed"
    ]) == 1

    class _FailingRunOrchestrator(_RunOrchestrator):
        def advance(self, session_id, user_id, **kwargs):
            raise RuntimeError("internal detail must not leak")

    monkeypatch.setattr(agent_module, "DiagnosisRunOrchestrator", _FailingRunOrchestrator)
    with app.test_request_context(
        f"/api/agent/sessions/{session['id']}/run",
        method="POST",
        json={},
    ):
        failed, failed_status = agent_module.advance_agent_diagnosis_run.__wrapped__(session["id"])
    assert failed_status == 500
    assert failed.get_json()["run"]["reason_code"] == "orchestration_failed"
    assert "internal detail" not in json.dumps(failed.get_json())
    assert store.list_events(session["id"], user_id=9001)[-1]["type"] == "run_failed"


def test_reconciliation_context_error_returns_conflict_without_acknowledging(agent_database, monkeypatch):
    store = AgentSessionStore(database=agent_database)
    session = _session(store)
    monkeypatch.setattr(agent_module, "get_agent_session_store", lambda database=None: store)
    monkeypatch.setattr(agent_module, "current_user", SimpleNamespace(id=9001))

    def corrupt_context(*args, **kwargs):
        raise ReportContextError("corrupt_correlation_anchor")

    monkeypatch.setattr(agent_module, "load_current_plan", corrupt_context)
    app = Flask(__name__)
    with app.test_request_context(
        f"/api/agent/sessions/{session['id']}/run",
        method="POST",
        json={
            "trigger": "retry_failed",
            "reconciliation": {"action_id": "act-1", "outcome": "not_started"},
        },
    ):
        response, status = agent_module.advance_agent_diagnosis_run.__wrapped__(session["id"])

    assert status == 409
    assert response.get_json() == {"success": False, "error": "corrupt_correlation_anchor"}
    assert not [item for item in store.list_events(session["id"], user_id=9001, limit=100)
                if item["type"] == "action_reconciliation_confirmed"]


def test_run_success_restores_current_plan_events_confirmation_and_redacted_scope(agent_database, monkeypatch):
    store = AgentSessionStore(database=agent_database)
    scope = _scope()
    connection_id = "prod/orders/orders-1"
    scope.runtime_target = {
        "status": "resolved",
        "pod_name": "orders-1",
        "connection_id": connection_id,
    }
    session = store.create_session(9001, "diagnosis", scope, "CPU is high")
    store.append_event(
        session["id"],
        AgentEvent("analysis", {"connection_id": connection_id}, status="completed"),
        user_id=9001,
    )
    current_plan = _plan(
        session["id"],
        action_id="act-profiler",
        plan_id="plan-current",
    )
    run_payload = {
        "session_id": session["id"],
        "state": "need_confirmation",
        "plan_id": "plan-current",
        "current_action_id": "act-profiler",
        "required_action": "confirm_action",
    }
    captured = {}

    class _RunState:
        state = "need_confirmation"

        @staticmethod
        def to_dict():
            return run_payload

    class _RunOrchestrator:
        def __init__(self, **kwargs):
            captured["dependencies"] = set(kwargs)

        def advance(self, session_id, user_id, **kwargs):
            captured["advance"] = (session_id, user_id, kwargs)
            refreshed_scope = scope.to_dict()
            refreshed_scope["runtime_target"] = {
                "status": "resolved",
                "pod_name": "orders-2",
                "connection_id": connection_id,
            }
            store.update_session(session_id, user_id, scope=DiagnosisScope.from_dict(refreshed_scope))
            store.append_event(
                session_id,
                AgentEvent(
                    "plan",
                    {"plan": current_plan.to_dict(), "connection_id": connection_id},
                    status="completed",
                ),
                user_id=user_id,
            )
            store.append_event(
                session_id,
                AgentEvent(
                    "need_confirmation",
                    {
                        "risk_level": "high",
                        "reason": "CPU sampling requires approval",
                        "target": {
                            "pod_name": "orders-2",
                            "connection_id": connection_id,
                        },
                        "_internal_confirmation_token": "internal-only-token",
                    },
                    status="pending",
                    action_id="act-profiler",
                ),
                user_id=user_id,
            )
            return _RunState()

    monkeypatch.setattr(agent_module, "get_agent_session_store", lambda database=None: store)
    monkeypatch.setattr(agent_module, "current_user", SimpleNamespace(id=9001))
    monkeypatch.setattr(agent_module, "DiagnosisRunOrchestrator", _RunOrchestrator)
    monkeypatch.setattr(agent_module, "_agent_planning_service", lambda selected_store: "planning")
    monkeypatch.setattr(agent_module, "_task8_action_executor", lambda selected_store: "executor")
    monkeypatch.setattr(agent_module, "ReportWriter", lambda **kwargs: SimpleNamespace())
    monkeypatch.setattr(agent_module, "MemoryCandidateExtractor", lambda **kwargs: "memory")

    app = Flask(__name__)
    with app.test_request_context(
        f"/api/agent/sessions/{session['id']}/run",
        method="POST",
        json={"trigger": "start"},
    ):
        response, status = agent_module.advance_agent_diagnosis_run.__wrapped__(session["id"])

    assert status == 200
    data = response.get_json()
    assert data["success"] is True
    assert data["run"] == run_payload
    assert data["plan"]["plan_id"] == "plan-current"
    assert data["plan"]["steps"][0]["action_id"] == "act-profiler"
    assert data["scope"]["runtime_target"] == {
        "status": "resolved",
        "pod_name": "orders-2",
    }
    assert [event["type"] for event in data["execution_events"]] == ["need_confirmation"]
    assert data["execution_events"][0]["action_id"] == "act-profiler"
    assert data["execution_events"][0]["payload"]["target"] == {"pod_name": "orders-2"}
    assert data["pending_confirmation"] == {
        "status": "needs_confirmation",
        "action_id": "act-profiler",
        "risk_level": "high",
        "reason": "CPU sampling requires approval",
    }
    assert captured["advance"] == (session["id"], 9001, {"trigger": "start", "selected_role_key": None})
    serialized = json.dumps(data)
    assert "connection_id" not in serialized
    assert connection_id not in serialized
    assert "internal-only-token" not in serialized


def test_run_planning_returns_progress_without_requiring_persisted_plan(agent_database, monkeypatch):
    store = AgentSessionStore(database=agent_database)
    scope = _scope()
    scope.runtime_target = {"status": "resolved", "pod_name": "orders-1", "connection_id": "prod/orders/orders-1"}
    session = store.create_session(9001, "diagnosis", scope, "CPU is high")
    run_payload = {
        "session_id": session["id"],
        "state": "planning",
        "required_action": "wait_for_plan",
    }

    class _RunState:
        state = "planning"

        @staticmethod
        def to_dict():
            return run_payload

    class _RunOrchestrator:
        def __init__(self, **kwargs):
            pass

        def advance(self, session_id, user_id, **kwargs):
            return _RunState()

    monkeypatch.setattr(agent_module, "get_agent_session_store", lambda database=None: store)
    monkeypatch.setattr(agent_module, "current_user", SimpleNamespace(id=9001))
    monkeypatch.setattr(agent_module, "DiagnosisRunOrchestrator", _RunOrchestrator)
    monkeypatch.setattr(agent_module, "_agent_planning_service", lambda selected_store: "planning")
    monkeypatch.setattr(agent_module, "_task8_action_executor", lambda selected_store: "executor")
    monkeypatch.setattr(agent_module, "ReportWriter", lambda **kwargs: SimpleNamespace())
    monkeypatch.setattr(agent_module, "MemoryCandidateExtractor", lambda **kwargs: "memory")

    app = Flask(__name__)
    with app.test_request_context(
        f"/api/agent/sessions/{session['id']}/run",
        method="POST",
        json={"trigger": "start"},
    ):
        response, status = agent_module.advance_agent_diagnosis_run.__wrapped__(session["id"])

    assert status == 200
    assert response.get_json() == {
        "success": True,
        "run": run_payload,
        "plan": None,
        "execution_events": [],
        "pending_confirmation": None,
        "scope": {
            **scope.to_dict(),
            "runtime_target": {"status": "resolved", "pod_name": "orders-1"},
        },
    }


def test_planning_service_claims_one_plan_across_concurrent_workers(agent_database):
    store = AgentSessionStore(database=agent_database)
    session = _session(store)
    coordinator_calls = 0
    coordinator_lock = threading.Lock()

    class _SlowCoordinator(_Coordinator):
        def run(self, context, tasks):
            time.sleep(0.15)
            return super().run(context, tasks)

    def coordinator_factory(**kwargs):
        nonlocal coordinator_calls
        with coordinator_lock:
            coordinator_calls += 1
        return _SlowCoordinator()

    capability_registry_factory = lambda **kwargs: SimpleNamespace(
        get_role=lambda role_key: None,
        list_available=lambda *args, **kwargs: [],
    )

    def build_service():
        return DiagnosisPlanningService(
            session_store=store,
            scope_resolver=_ScopeResolver(),
            role_registry=SimpleNamespace(),
            context_assembler_factory=_Assembler,
            coordinator_factory=coordinator_factory,
            capability_registry_factory=capability_registry_factory,
            planner_factory=_Planner,
        )

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(
            pool.map(
                lambda service: service.ensure_plan(session["id"], 9001),
                [build_service(), build_service()],
            )
        )

    assert [result.plan.plan_id for result in results] == ["plan-1", "plan-1"]
    assert coordinator_calls == 1
    event_types = [item["type"] for item in store.list_events(session["id"], user_id=9001)]
    assert event_types.count("plan_start") == 1
    assert event_types.count("plan") == 1


def test_memory_candidate_claim_and_event_are_durable_and_idempotent(agent_database):
    store = AgentSessionStore(database=agent_database)
    session = _session(store)
    workers = [AgentSessionStore(database=agent_database), AgentSessionStore(database=agent_database)]

    with ThreadPoolExecutor(max_workers=2) as pool:
        claims = list(
            pool.map(
                lambda worker: worker.claim_memory_candidate(session["id"], 9001, "report-1"),
                workers,
            )
        )

    assert sorted(item["status"] for item in claims) == ["claimed", "in_progress"]
    event = AgentEvent(
        "memory_candidate",
        {
            "report_id": "report-1",
            "candidate_ids": ["candidate-1"],
            "candidates": [{
                "candidate_id": "candidate-1",
                "status": "pending_review",
                "source_report_id": "report-1",
                "session_id": session["id"],
            }],
        },
        status="pending_review",
    )
    first = workers[0].append_memory_candidate_event_once(
        session["id"], 9001, "report-1", event
    )
    replay = workers[1].append_memory_candidate_event_once(
        session["id"], 9001, "report-1", event
    )

    assert first["id"] == replay["id"]
    memory_events = [
        item
        for item in store.list_events(session["id"], user_id=9001)
        if item["type"] == "memory_candidate"
    ]
    assert len(memory_events) == 1


def test_automatic_need_action_uses_durable_action_claim(agent_database):
    store = AgentSessionStore(database=agent_database)
    session = _session(store)
    plan = _plan(session["id"], action_id="act-auto-gap", requires_confirmation=False)
    store.append_event(
        session["id"],
        AgentEvent("plan", {"plan": plan.to_dict()}, status="completed"),
        user_id=9001,
    )
    workers = [AgentSessionStore(database=agent_database), AgentSessionStore(database=agent_database)]

    def claim(worker):
        return worker.claim_action(
            session["id"],
            9001,
            plan.plan_id,
            "act-auto-gap",
            AgentEvent(
                "need_action",
                {"reason_code": "capability_unavailable"},
                status="completed",
                action_id="act-auto-gap",
            ),
        )

    with ThreadPoolExecutor(max_workers=2) as pool:
        claims = list(pool.map(claim, workers))

    assert sorted(item["status"] for item in claims) == ["already_claimed", "claimed"]
    gap_events = [
        item
        for item in store.list_events(session["id"], user_id=9001)
        if item["type"] == "need_action" and item["action_id"] == "act-auto-gap"
    ]
    assert len(gap_events) == 1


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
    reset_db_singletons()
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
    reset_db_singletons()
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


def test_cpu_collection_decisions_use_successful_anchors_and_observed_facts():
    from services.agent_harness.contracts import CPU_STEP_EVIDENCE_TYPES
    from services.agent_harness.cpu_collection import cpu_collection_review
    from services.evidence_parsers.cpu_profile import MIN_HOTSPOT_SAMPLES

    steps = [PlanStep(action_id="act-" + name, plan_step_id=name, hypothesis_id="h1",
                      role_key="cpu-performance-role", execution_source="mcp_tool", source_id=name,
                      risk_level="medium" if kind == "cpu_profile" else "low",
                      requires_confirmation=kind == "cpu_profile", evidence_expectation=(kind,))
             for name, kind in CPU_STEP_EVIDENCE_TYPES.items()]
    plan = DiagnosisPlan(plan_id="p", session_id="s", scope_key=_scope().stable_key(),
                         version=1, status="active", steps=steps)

    def facts(step, **attrs):
        return SimpleNamespace(plan_step_id=step.plan_step_id, action_id=step.action_id, plan_id="p",
                               session_id="s", evidence_type=step.evidence_expectation[0], status="success", target_snapshot={"pod_uid": "one"},
                               run_id="run-" + step.action_id, evidence_id=step.action_id, attributes=attrs)

    top = facts(steps[1], headline_top_thread_name="G1 Conc#0", headline_top_thread_cpu_percent=17)
    gc = facts(steps[3], headline_deadlock_count=1)
    review = cpu_collection_review(plan, [top])
    assert review["state"] == "needs_collection"
    assert review["pending"][0]["reason"] == "gc_worker_busy"
    assert review["pending"][0]["source_evidence_id"] == top.evidence_id
    assert review["pending"][-1]["reason"] == "confirm_after_checks"
    assert cpu_collection_review(plan, [gc])["pending"][0]["reason"] == "deadlock_observed"
    top.attributes["headline_top_thread_name"] = "app-1"
    assert cpu_collection_review(plan, [top])["pending"][0]["reason"] == "busy_thread"
    top.status = "failed"
    assert cpu_collection_review(plan, [top])["pending"][0]["reason"] == "plan_order"
    top.status = "success"
    all_items = [facts(steps[0]), top, facts(steps[2]), gc, facts(steps[4], headline_total_samples=2)]
    sparse = cpu_collection_review(plan, all_items)
    assert sparse["state"] == "unknown" and sparse["uncertain"] == ["cpu_profile"] and not sparse["pending"]
    all_items[-1].attributes["headline_total_samples"] = MIN_HOTSPOT_SAMPLES
    assert cpu_collection_review(plan, all_items)["state"] == "complete"
    assert cpu_collection_review(plan, all_items + [top])["state"] == "unknown"
    gc.target_snapshot["pod_uid"] = "two"
    conflict = cpu_collection_review(plan, [top, gc])
    assert conflict["reason"] == "target_changed" and not conflict["pending"]


def test_cpu_retry_targets_one_failure_and_rejects_replay(agent_database, monkeypatch):
    from services.agent_harness.contracts import CPU_STEP_EVIDENCE_TYPES

    store = AgentSessionStore(database=agent_database)
    sid = _session(store)["id"]
    steps = [PlanStep(action_id="act-" + name, plan_step_id=name, hypothesis_id="h1",
                      role_key="cpu-role", execution_source="tool_package", source_id="12",
                      params={"top_n": 5}, risk_level="low", evidence_expectation=(kind,))
             for name, kind in CPU_STEP_EVIDENCE_TYPES.items()]
    plan = DiagnosisPlan(plan_id="cpu", session_id=sid, scope_key=_scope().stable_key(),
                         version=1, status="active", steps=steps)
    store.append_event(sid, AgentEvent("plan", {"plan": plan.to_dict()}, status="completed"), user_id=9001)
    failures = [store.append_event(sid, AgentEvent("failed", {"attempt": 1}, status="failed",
                action_id=step.action_id, plan_step_id=step.plan_step_id), user_id=9001) for step in steps]
    calls = []

    class Bridge:
        def execute_task_action(self, action, user_id):
            calls.append(action["action_id"])
            run_id = f"retry-run-{len(calls)}"
            return AgentEvent("evidence", {"attempt": action["attempt"], "run_id": run_id,
                              "evidence_items": []}, run_id=run_id, status="failed", action_id=action["action_id"])

    executor = ActionExecutor(session_store=store, scope_resolver=_ScopeResolver(),
                              capability_registry=_Registry(), safety_gate=_AllowGate(), bridge=Bridge())
    sequence = failures[2]["sequence_no"]
    executor.advance_current_plan(sid, 9001, retry_failed=True, retry_sequence=sequence)
    assert calls == ["act-cpu.thread_stack"]
    with pytest.raises(ValueError, match="retry_superseded"):
        executor.advance_current_plan(sid, 9001, retry_failed=True, retry_sequence=sequence)
    assert store.claim_action_retry(sid, 9001, "cpu", steps[2].action_id,
                                    expected_sequence=sequence)["status"] == "superseded"
    executor.advance_current_plan(sid, 9001, retry_failed=True)
    assert calls == ["act-cpu.thread_stack", "act-cpu.jvm_overview"]
    retries = [e for e in store.list_events(sid, user_id=9001) if e["type"] == "action_retry"]
    assert len(retries) == 2
    assert retries[0]["payload"]["retry_of_sequence_no"] == sequence
    assert retries[0]["payload"]["collection_decision"]["reason"] == "plan_order"

    # A new successful GC observation now makes stacks more useful than another overview.
    from services.agent_harness.contracts import Evidence
    gc = steps[3]
    stamp = "2026-07-19T02:00:00+00:00"
    item = Evidence(evidence_id="gc", evidence_type="gc_summary", status="success", source="mcp_tool",
                    source_ref="run-gc", summary="JVM facts",
                    scope_snapshot={**_scope().to_dict(), "scope_key": plan.scope_key},
                    target_snapshot={"pod_name": "orders-1"}, time_range={"start": stamp, "end": stamp},
                    collected_at=stamp, run_id="run-gc", session_id=sid, plan_id=plan.plan_id,
                    action_id=gc.action_id, plan_step_id=gc.plan_step_id, role_key=gc.role_key,
                    hypothesis_id=gc.hypothesis_id, attributes={"headline_deadlock_count": 1})
    payload = {"plan_id": "cpu", "run_id": "run-gc", "evidence_items": [item.to_dict()]}
    store.append_event(sid, AgentEvent("evidence", payload, status="completed", action_id=gc.action_id,
                                       plan_step_id=gc.plan_step_id, run_id="run-gc"), user_id=9001)
    monkeypatch.setattr(agent_module, "get_agent_session_store", lambda **kwargs: store)
    monkeypatch.setattr(agent_module, "current_user", SimpleNamespace(id=9001))
    app = Flask(__name__)
    with app.test_request_context(f"/api/agent/sessions/{sid}/evidence"):
        response = agent_module.list_agent_session_evidence.__wrapped__(sid)
        assert not isinstance(response, tuple), response[0].get_json()
        decision = response.get_json()["collection_review"]["pending"][0]
    assert decision["reason"] == "deadlock_observed" and decision["source_evidence_id"] == "gc"
    executor.advance_current_plan(sid, 9001, retry_failed=True)
    assert calls == ["act-cpu.thread_stack", "act-cpu.jvm_overview", "act-cpu.thread_stack"]
    last = [e for e in store.list_events(sid, user_id=9001) if e["type"] == "action_retry"][-1]
    assert last["payload"]["collection_decision"] == decision


def test_failed_action_retries_only_after_explicit_new_attempt(agent_database):
    store = AgentSessionStore(database=agent_database)
    session = _session(store)
    plan = DiagnosisPlan(
        plan_id="plan-retry",
        session_id=session["id"],
        scope_key=_scope().stable_key(),
        version=1,
        status="active",
        steps=[PlanStep(
            action_id="act-retry",
            plan_step_id="step-retry",
            hypothesis_id="h1",
            role_key="cpu-role",
            execution_source="tool_package",
            source_id="12",
            params={"top_n": 5},
            risk_level="low",
            requires_confirmation=False,
            evidence_expectation=("snapshot",),
            timeout_seconds=60,
            display={"name": "Retryable snapshot"},
        )],
    )
    store.append_event(
        session["id"],
        AgentEvent("plan", {"plan": plan.to_dict()}, status="completed"),
        user_id=9001,
    )

    class _SequencedBridge:
        def __init__(self):
            self.actions = []

        def execute_task_action(self, action, user_id):
            self.actions.append(dict(action))
            attempt = len(self.actions)
            return AgentEvent(
                "evidence",
                {"run_id": f"run-{attempt}", "action_id": action["action_id"]},
                run_id=f"run-{attempt}",
                status="failed" if attempt == 1 else "completed",
            )

    bridge = _SequencedBridge()
    executor = ActionExecutor(
        session_store=store,
        scope_resolver=_ScopeResolver(),
        capability_registry=_Registry(),
        safety_gate=_AllowGate(),
        bridge=bridge,
    )

    first = executor.advance_current_plan(session["id"], user_id=9001)
    replay = executor.advance_current_plan(session["id"], user_id=9001)
    retried = executor.advance_current_plan(
        session["id"],
        user_id=9001,
        retry_failed=True,
    )

    assert [item.status for item in first] == ["failed"]
    assert replay == []
    assert [item.status for item in retried] == ["completed"]
    assert [item["attempt"] for item in bridge.actions] == [1, 2]
    assert bridge.actions[0]["execution_key"] != bridge.actions[1]["execution_key"]
    persisted = store.list_events(session["id"], user_id=9001, limit=100)
    assert len([item for item in persisted if item["type"] == "action_retry"]) == 1
    assert [
        item["payload"]["attempt"]
        for item in persisted
        if item["type"] == "evidence"
    ] == [1, 2]


@pytest.mark.parametrize("decision_status", ["need_confirmation", "deny", "need_action"])
def test_safety_decision_is_persisted_once_across_worker_locks(agent_database, decision_status):
    store = AgentSessionStore(database=agent_database)
    session = _session(store)
    store.append_event(
        session["id"],
        AgentEvent("plan", {"plan": _plan(session["id"]).to_dict()}, status="completed"),
        user_id=9001,
    )
    barrier = threading.Barrier(2)

    class _BarrierDecisionGate:
        def evaluate(self, action, scope, user_id):
            barrier.wait(10)
            confirmation = (
                {"token": f"token-{threading.get_ident()}", "expires_at": "2099-01-01T00:00:00+00:00"}
                if decision_status == "need_confirmation"
                else {}
            )
            return SimpleNamespace(
                status=decision_status,
                reason_code=f"{decision_status}_reason",
                message=decision_status,
                risk_level="high",
                canonical_draft={},
                canonical_draft_hash="",
                required_action={},
                preflight={},
                confirmation=confirmation,
                to_dict=lambda: {"status": decision_status, "reason_code": f"{decision_status}_reason"},
            )

    executor_types = [
        type(
            f"IndependentExecutor{index}",
            (ActionExecutor,),
            {"_locks": {}, "_locks_guard": threading.Lock()},
        )
        for index in range(2)
    ]
    executors = [
        executor_type(
            session_store=store,
            scope_resolver=_ScopeResolver(),
            capability_registry=_Registry(),
            safety_gate=_BarrierDecisionGate(),
            bridge=_Bridge(),
        )
        for executor_type in executor_types
    ]

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(
            pool.map(
                lambda executor: executor.execute(session["id"], "act-1", False, 9001),
                executors,
            )
        )

    assert all(item.event_type == decision_status for item in results)
    persisted = store.list_events(session["id"], user_id=9001, limit=100)
    assert len([item for item in persisted if item["type"] == decision_status]) == 1


def test_confirmation_issue_reuses_one_durable_token_for_same_binding(agent_database):
    store = AgentSessionStore(database=agent_database)
    session = _session(store)
    confirmation_stores = [
        AgentEventConfirmationStore(database=agent_database),
        AgentEventConfirmationStore(database=agent_database),
    ]
    binding = {
        "user_id": 9001,
        "session_id": session["id"],
        "plan_id": "plan-1",
        "action_id": "act-1",
        "role_key": "cpu-role",
        "source": "tool_package",
        "source_id": "12",
        "scope_key": _scope().stable_key(),
        "params": {"top_n": 10},
        "canonical_draft_hash": "hash",
        "source_revision_digest": "a" * 64,
        "attempt": 1,
    }

    with ThreadPoolExecutor(max_workers=2) as pool:
        issued = list(pool.map(lambda item: item.issue(binding), confirmation_stores))

    assert issued[0]["token"] == issued[1]["token"]
    persisted = store.list_events(session["id"], user_id=9001, limit=100)
    assert len([item for item in persisted if item["type"] == "confirmation"]) == 1


def test_generic_plan_advance_executes_low_risk_and_stops_at_confirmation(agent_database):
    store = AgentSessionStore(database=agent_database)
    session = _session(store)
    plan = DiagnosisPlan(
        plan_id="plan-generic-advance",
        session_id=session["id"],
        scope_key=_scope().stable_key(),
        version=1,
        status="active",
        steps=[
            PlanStep(
                action_id="act-low",
                plan_step_id="step-low",
                hypothesis_id="h1",
                role_key="cpu-role",
                execution_source="tool_package",
                source_id="12",
                params={"top_n": 5},
                risk_level="low",
                requires_confirmation=False,
                evidence_expectation=("snapshot",),
                timeout_seconds=60,
                display={"name": "Low-risk snapshot"},
            ),
            PlanStep(
                action_id="act-medium",
                plan_step_id="step-medium",
                hypothesis_id="h1",
                role_key="cpu-role",
                execution_source="tool_package",
                source_id="13",
                params={"top_n": 5},
                risk_level="medium",
                requires_confirmation=True,
                evidence_expectation=("profile",),
                timeout_seconds=60,
                display={"name": "Confirmed profile"},
            ),
        ],
    )
    store.append_event(
        session["id"],
        AgentEvent("plan", {"plan": plan.to_dict()}, status="completed"),
        user_id=9001,
    )

    class _RiskAwareRegistry(_Registry):
        def find_candidate(self, source, source_id, scope, expert, user_id):
            option = super().find_candidate(source, source_id, scope, expert, user_id)
            option.risk_level = "low" if str(source_id) == "12" else "medium"
            return option

    class _RiskAwareGate(_Gate):
        def evaluate(self, action, scope, user_id):
            if action["source_id"] == "12":
                return _AllowGate().evaluate(action, scope, user_id)
            return super().evaluate(action, scope, user_id)

    bridge = _Bridge()
    executor = ActionExecutor(
        session_store=store,
        scope_resolver=_ScopeResolver(),
        capability_registry=_RiskAwareRegistry(),
        safety_gate=_RiskAwareGate(),
        bridge=bridge,
    )

    first = executor.advance_current_plan(session["id"], user_id=9001)
    replay = executor.advance_current_plan(session["id"], user_id=9001)

    assert [event.event_type for event in first] == ["evidence", "need_confirmation"]
    assert [event.event_type for event in replay] == ["need_confirmation"]
    assert bridge.calls == 1
    persisted = store.list_events(session["id"], user_id=9001)
    assert len([event for event in persisted if event["type"] == "evidence"]) == 1
    assert len([event for event in persisted if event["type"] == "need_confirmation"]) == 1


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


def test_stale_unbound_action_claim_requires_manual_reconciliation(agent_database):
    store = AgentSessionStore(database=agent_database)
    session = _session(store)
    plan_payload = _plan(session["id"], requires_confirmation=False).to_dict()
    plan_payload["steps"][0]["risk_level"] = "low"
    plan = DiagnosisPlan.from_dict(plan_payload)
    store.append_event(
        session["id"],
        AgentEvent("plan", {"plan": plan.to_dict()}, status="completed"),
        user_id=9001,
    )
    store.append_event(
        session["id"],
        AgentEvent(
            "tool_start",
            {"action_id": "act-1", "plan_step_id": "step-1", "attempt": 1},
            status="running",
            action_id="act-1",
            plan_step_id="step-1",
            created_at=(datetime.now(timezone.utc) - timedelta(minutes=10)).isoformat(),
        ),
        user_id=9001,
    )
    gate = _AllowGate()
    bridge = _Bridge()
    executor = ActionExecutor(
        session_store=store,
        scope_resolver=_ScopeResolver(),
        capability_registry=_Registry(),
        safety_gate=gate,
        bridge=bridge,
        claim_stale_seconds=1,
    )

    event = executor.execute(session["id"], "act-1", confirmed=False, user_id=9001)
    replay = executor.execute(session["id"], "act-1", confirmed=False, user_id=9001)
    assert event.event_type == "need_action"
    assert event.payload["reason_code"] == "action_claim_reconciliation_required"
    assert replay.event_type == "need_action"
    assert bridge.calls == 0
    rejected_retry = executor.advance_current_plan(
        session["id"],
        user_id=9001,
        retry_failed=True,
    )
    assert rejected_retry == []
    assert bridge.calls == 0
    acknowledgement = store.acknowledge_action_reconciliation(
        session["id"],
        9001,
        plan.plan_id,
        "act-1",
    )
    assert acknowledgement["status"] == "confirmed"
    retried = executor.advance_current_plan(
        session["id"],
        user_id=9001,
        retry_failed=True,
    )
    assert [item.event_type for item in retried] == ["evidence"]
    assert bridge.calls == 1
    persisted = store.list_events(session["id"], user_id=9001, limit=100)
    assert len([
        item
        for item in persisted
        if item["type"] == "need_action"
        and item.get("payload", {}).get("reason_code") == "action_claim_reconciliation_required"
    ]) == 1
    assert len([item for item in persisted if item["type"] == "action_retry"]) == 1
    assert len([
        item
        for item in persisted
        if item["type"] == "action_reconciliation_confirmed"
    ]) == 1


def test_report_generation_claim_is_durable_and_stale_recoverable(agent_database):
    store = AgentSessionStore(database=agent_database)
    session = _session(store)
    workers = [AgentSessionStore(database=agent_database), AgentSessionStore(database=agent_database)]

    with ThreadPoolExecutor(max_workers=2) as pool:
        claims = list(
            pool.map(
                lambda worker: worker.claim_report_generation(session["id"], 9001),
                workers,
            )
        )

    assert sorted(item["status"] for item in claims) == ["claimed", "in_progress"]
    claimed = next(item for item in claims if item["status"] == "claimed")
    agent_database.execute(
        "UPDATE agent_events SET created_at = ? WHERE id = ?",
        (
            (datetime.now() - timedelta(minutes=10)).isoformat(),
            claimed["event"]["id"],
        ),
    )

    recovered = workers[0].claim_report_generation(
        session["id"],
        9001,
        stale_after_seconds=1,
    )

    assert recovered["status"] == "claimed"
    persisted = store.list_events(session["id"], user_id=9001, limit=100)
    starts = [
        item
        for item in persisted
        if item["type"] == "report_generation_start"
    ]
    failures = [
        item
        for item in persisted
        if item["type"] == "report_generation_failed"
    ]
    assert [item["payload"]["attempt"] for item in starts] == [1, 2]
    assert len(failures) == 1
    assert failures[0]["payload"]["start_sequence_no"] == starts[0]["sequence_no"]


def test_action_executor_reads_latest_plan_after_more_than_500_events(agent_database):
    store = AgentSessionStore(database=agent_database)
    session = _session(store)
    for index in range(501):
        store.append_event(
            session["id"],
            AgentEvent("message", {"index": index}, status="completed"),
            user_id=9001,
        )
    plan = DiagnosisPlan(
        plan_id="plan-after-500",
        session_id=session["id"],
        scope_key=_scope().stable_key(),
        version=1,
        status="active",
        steps=[PlanStep(
            action_id="act-after-500",
            plan_step_id="step-after-500",
            hypothesis_id="h1",
            role_key="cpu-role",
            execution_source="tool_package",
            source_id="12",
            params={"top_n": 5},
            risk_level="low",
            requires_confirmation=False,
            evidence_expectation=("snapshot",),
            timeout_seconds=60,
            display={"name": "Latest snapshot"},
        )],
    )
    store.append_event(
        session["id"],
        AgentEvent("plan", {"plan": plan.to_dict()}, status="completed"),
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

    events = executor.advance_current_plan(session["id"], user_id=9001)

    assert [item.event_type for item in events] == ["evidence"]
    assert bridge.calls == 1


def test_report_context_reads_all_events_after_latest_plan(agent_database):
    store = AgentSessionStore(database=agent_database)
    session = _session(store)
    plan = _plan(session["id"], action_id="act-long-plan", requires_confirmation=False)
    store.append_event(
        session["id"],
        AgentEvent("plan", {"plan": plan.to_dict()}, status="completed"),
        user_id=9001,
    )
    created_at = datetime.now().isoformat()
    with agent_database.connection() as connection:
        rows = [
            (
                f"bulk-event-{index}",
                session["id"],
                index + 2,
                0,
                "message",
                "completed",
                json.dumps({"index": index}),
                created_at,
            )
            for index in range(5001)
        ]
        rows.append(
            (
                "bulk-evidence-final",
                session["id"],
                5003,
                0,
                "evidence",
                "completed",
                json.dumps({"run_id": "run-final"}),
                created_at,
            )
        )
        connection.executemany(
            """INSERT INTO agent_events
               (id, session_id, sequence_no, round_index, event_type, status,
                payload_json, created_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
            rows,
        )

    _, events, plan_event, loaded_plan = load_current_plan(
        store,
        session["id"],
        9001,
    )

    assert plan_event["sequence_no"] == 1
    assert loaded_plan.plan_id == plan.plan_id
    assert len(events) == 5003
    assert events[-1]["type"] == "evidence"
    assert events[-1]["payload"]["run_id"] == "run-final"


def test_action_executor_fallback_paginates_current_plan_events(agent_database):
    store = AgentSessionStore(database=agent_database)
    session = _session(store)
    plan = _plan(session["id"], action_id="act-fallback", requires_confirmation=False)
    store.append_event(
        session["id"],
        AgentEvent("plan", {"plan": plan.to_dict()}, status="completed"),
        user_id=9001,
    )
    created_at = datetime.now().isoformat()
    with agent_database.connection() as connection:
        connection.executemany(
            """INSERT INTO agent_events
               (id, session_id, sequence_no, round_index, event_type, status,
                payload_json, created_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
            [
                (
                    f"fallback-message-{index}",
                    session["id"],
                    index + 2,
                    0,
                    "message",
                    "completed",
                    json.dumps({"index": index}),
                    created_at,
                )
                for index in range(5001)
            ],
        )
    store.append_event(
        session["id"],
        AgentEvent(
            "evidence",
            {"run_id": "run-existing"},
            status="completed",
            action_id="act-fallback",
            run_id="run-existing",
        ),
        user_id=9001,
    )

    class _LegacyStoreView:
        list_current_plan_events = None

        def __getattr__(self, name):
            return getattr(store, name)

    bridge = _Bridge()
    executor = ActionExecutor(
        session_store=_LegacyStoreView(),
        scope_resolver=_ScopeResolver(),
        capability_registry=_Registry(),
        safety_gate=_AllowGate(),
        bridge=bridge,
    )

    events = executor.advance_current_plan(session["id"], user_id=9001)

    assert events == []
    assert bridge.calls == 0


def test_report_context_database_history_before_plan_is_not_truncated(agent_database):
    store = AgentSessionStore(database=agent_database)
    session = _session(store)
    created_at = datetime.now().isoformat()
    with agent_database.connection() as connection:
        rows = [
            (
                "history-role-result",
                session["id"],
                1,
                0,
                "role_result",
                "completed",
                json.dumps({"role_key": "cpu-role"}),
                created_at,
            )
        ]
        rows.extend(
            (
                f"history-message-{index}",
                session["id"],
                index + 2,
                0,
                "message",
                "completed",
                json.dumps({"index": index}),
                created_at,
            )
            for index in range(5000)
        )
        connection.executemany(
            """INSERT INTO agent_events
               (id, session_id, sequence_no, round_index, event_type, status,
                payload_json, created_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
            rows,
        )
    plan = _plan(session["id"])
    stored_plan = store.append_event(
        session["id"],
        AgentEvent("plan", {"plan": plan.to_dict()}, status="completed"),
        user_id=9001,
    )

    history = _events_before_plan(
        store,
        session["id"],
        9001,
        stored_plan["sequence_no"],
    )

    assert len(history) == 5002
    assert history[0]["type"] == "role_result"
    assert history[-1]["type"] == "plan"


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
