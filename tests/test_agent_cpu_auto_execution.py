import json
from types import SimpleNamespace

import pytest
from flask import Flask

from api import agent as agent_module
from backend.agent.diagnosis_role_contracts import AgentDelegationTask, DiagnosisRoleResult
from backend.config import Config
from models.db import Database
from services.agent_harness.action_executor import ActionExecutor
from services.agent_harness.contracts import AgentEvent, DiagnosisPlan, DiagnosisScope, PlanStep
from services.agent_harness.safety_gate import SafetyDecision
from services.agent_harness.session_store import AgentSessionStore
from tests.db_singletons import reset_db_singletons


CPU_ROLE_KEY = "cpu-performance-role"
CPU_CONFIRMATION_REASON = "CPU sampling consumes target resources and creates an artifact"
CPU_STEPS = (
    ("cpu.jvm_overview", "jvm_dashboard", "low", False),
    ("cpu.thread_top", "thread_top", "low", False),
    ("cpu.thread_stack", "thread_stack", "low", False),
    ("cpu.jvm_info", "jvm_info", "low", False),
    ("cpu.profiler", "profiler_cpu", "medium", True),
)


@pytest.fixture
def cpu_database(tmp_path):
    original_db_file = Config.DB_FILE
    Config.DB_FILE = str(tmp_path / "cpu-auto-execution.db")
    reset_db_singletons()
    database = Database()
    database.initialize()
    database.execute(
        "INSERT INTO users (id, username, password_hash, role, status) VALUES (?, ?, ?, ?, ?)",
        (9301, "cpu-auto-user", "hash", "user", "active"),
    )
    yield database
    reset_db_singletons()
    Config.DB_FILE = original_db_file


def _scope():
    return DiagnosisScope(
        scope_type="service",
        cluster_name="prod",
        namespace="orders",
        service_name="orders-service",
        runtime_target={
            "status": "resolved",
            "pod_name": "orders-1",
            "connection_id": "server-runtime-only",
        },
    )


def _session(store):
    return store.create_session(9301, "diagnosis", _scope(), "CPU is high")


def _source_id(index, capability):
    return f"registration-{index}:{capability}"


def _plan(session_id, step_contracts=CPU_STEPS, blocked_reasons=None, display_availability=None):
    blocked_reasons = blocked_reasons or {}
    steps = []
    for index, (plan_step_id, capability, risk_level, requires_confirmation) in enumerate(
        step_contracts,
        start=1,
    ):
        params = {"count": 10} if capability in {"thread_top", "thread_stack"} else {}
        if capability == "jvm_dashboard":
            params = {"refresh_count": 1}
        if capability == "profiler_cpu":
            params = {"duration": 30, "event": "cpu"}
        steps.append(
            PlanStep(
                action_id=f"action-{capability}",
                plan_step_id=plan_step_id,
                hypothesis_id="hypothesis-cpu",
                role_key=CPU_ROLE_KEY,
                execution_source="mcp_tool",
                source_id=_source_id(index, capability),
                params=params,
                risk_level=risk_level,
                requires_confirmation=requires_confirmation,
                evidence_expectation=(capability,),
                timeout_seconds=60,
                execution_state="blocked" if capability in blocked_reasons else "ready",
                blocking_reason_code=blocked_reasons.get(capability, ""),
                display={
                    "name": capability,
                    "availability": (
                        display_availability.get(capability)
                        if display_availability and capability in display_availability
                        else "available"
                    ),
                    **(
                        {"reason_code": "display-only"}
                        if display_availability and capability in display_availability
                        else {}
                    ),
                },
            )
        )
    return DiagnosisPlan(
        plan_id="plan-cpu-auto",
        session_id=session_id,
        scope_key=_scope().stable_key(),
        version=1,
        status="active",
        steps=steps,
    )


class _ScopeResolver:
    def __init__(self, scope=None):
        self.scope = scope

    def resolve(self, scope, user_id):
        return DiagnosisScope.from_dict((self.scope or scope).to_dict())


class _CpuRegistry:
    def __init__(self):
        self.find_candidate_calls = []
        self.role_available = True
        self.missing_source_ids = set()

    def get_role(self, role_key):
        if role_key != CPU_ROLE_KEY or not self.role_available:
            return None
        return SimpleNamespace(
            role_key=CPU_ROLE_KEY,
            status="published",
            supported_scope_types=("service",),
            supports_scope=lambda scope_type: scope_type == "service",
        )

    def find_candidate(self, source, source_id, scope, role, user_id):
        self.find_candidate_calls.append(str(source_id))
        if str(source_id) in self.missing_source_ids:
            return None
        return SimpleNamespace(
            source=source,
            source_id=str(source_id),
            role_key=role.role_key,
            risk_level="low",
            available=True,
            source_revision_digest="a" * 64,
            parameters_schema={"type": "object", "additionalProperties": True},
        )


class _CpuGate:
    def evaluate(self, action, scope, user_id):
        capability = action["source_id"].split(":", 1)[1]
        if capability == "profiler_cpu":
            return SafetyDecision(
                status="need_confirmation",
                reason_code="confirmation_required",
                message=CPU_CONFIRMATION_REASON,
                risk_level="medium",
                confirmation={
                    "token": "server-side-profiler-token",
                    "expires_at": "2099-01-01T00:00:00+00:00",
                },
            )
        return SafetyDecision(
            status="allow",
            reason_code="authorized",
            message="authorized",
            risk_level="low",
            canonical_draft={
                "execution_source": "mcp_tool",
                "params_json": "{}",
                "target_json": "{}",
            },
            canonical_draft_hash="hash",
        )


class _CpuBridge:
    def __init__(self, fail_on=None):
        self.fail_on = fail_on
        self.calls = []

    def execute_authorized_action(self, action, user_id, decision):
        capability = action["source_id"].split(":", 1)[1]
        self.calls.append(capability)
        if capability == self.fail_on:
            raise RuntimeError("simulated Task Center failure")
        run_id = f"run-{capability}"
        return AgentEvent(
            "evidence",
            {"run_id": run_id, "task_id": f"task-{capability}"},
            run_id=run_id,
            status="completed",
        )


def _executor(store, *, fail_on=None):
    bridge = _CpuBridge(fail_on=fail_on)
    executor = ActionExecutor(
        session_store=store,
        scope_resolver=_ScopeResolver(),
        capability_registry=_CpuRegistry(),
        safety_gate=_CpuGate(),
        bridge=bridge,
    )
    return executor, bridge


def _persist_plan(store, session, plan=None):
    persisted = plan or _plan(session["id"])
    store.append_event(
        session["id"],
        AgentEvent("plan", {"plan": persisted.to_dict()}, status="completed"),
        user_id=9301,
    )
    return persisted


def test_cpu_auto_execution_runs_first_four_in_plan_order_and_stops_profiler_for_confirmation(cpu_database):
    store = AgentSessionStore(database=cpu_database)
    session = _session(store)
    _persist_plan(store, session)
    executor, bridge = _executor(store)

    events = executor.advance_current_cpu_plan(session["id"], user_id=9301)

    assert [event.event_type for event in events] == [
        "evidence",
        "evidence",
        "evidence",
        "evidence",
        "need_confirmation",
    ]
    assert [event.action_id for event in events] == [
        "action-jvm_dashboard",
        "action-thread_top",
        "action-thread_stack",
        "action-jvm_info",
        "action-profiler_cpu",
    ]
    assert bridge.calls == ["jvm_dashboard", "thread_top", "thread_stack", "jvm_info"]
    assert [event.run_id for event in events[:4]] == [
        "run-jvm_dashboard",
        "run-thread_top",
        "run-thread_stack",
        "run-jvm_info",
    ]
    pending = events[-1]
    assert pending.payload["risk_level"] == "medium"
    assert pending.payload["reason"] == CPU_CONFIRMATION_REASON


def test_cpu_auto_execution_stops_at_existing_tool_start_without_claiming_or_running_later_steps(cpu_database):
    store = AgentSessionStore(database=cpu_database)
    session = _session(store)
    plan = _persist_plan(store, session)
    first_step = plan.steps[0]
    claimed = store.claim_action(
        session["id"],
        9301,
        plan.plan_id,
        first_step.action_id,
        AgentEvent(
            "tool_start",
            {"action": {"action_id": first_step.action_id}},
            session_id=session["id"],
            status="running",
            role_key=first_step.role_key,
            hypothesis_id=first_step.hypothesis_id,
            plan_step_id=first_step.plan_step_id,
            action_id=first_step.action_id,
        ),
    )
    assert claimed["status"] == "claimed"
    persisted_count = len(store.list_events(session["id"], user_id=9301))
    executor, bridge = _executor(store)

    events = executor.advance_current_cpu_plan(session["id"], user_id=9301)
    retried = executor.execute(
        session["id"],
        first_step.action_id,
        confirmed=False,
        user_id=9301,
    )

    assert [(event.event_type, event.action_id, event.status) for event in events] == [
        ("tool_start", first_step.action_id, "running"),
    ]
    assert retried.event_type == "tool_start"
    assert retried.status == "running"
    assert bridge.calls == []
    assert len(store.list_events(session["id"], user_id=9301)) == persisted_count


def test_cpu_auto_execution_continues_after_failure_and_reuses_terminal_events(cpu_database):
    store = AgentSessionStore(database=cpu_database)
    session = _session(store)
    _persist_plan(store, session)
    executor, bridge = _executor(store, fail_on="thread_top")

    first = executor.advance_current_cpu_plan(session["id"], user_id=9301)
    persisted_count = len(store.list_events(session["id"], user_id=9301))
    replay = executor.advance_current_cpu_plan(session["id"], user_id=9301)

    assert [event.event_type for event in first] == [
        "evidence",
        "failed",
        "evidence",
        "evidence",
        "need_confirmation",
    ]
    assert first[2].run_id == "run-thread_stack"
    assert first[3].run_id == "run-jvm_info"
    assert [(event.event_type, event.action_id, event.run_id) for event in replay] == [
        (event.event_type, event.action_id, event.run_id) for event in first
    ]
    assert bridge.calls == ["jvm_dashboard", "thread_top", "thread_stack", "jvm_info"]
    assert len(store.list_events(session["id"], user_id=9301)) == persisted_count


@pytest.mark.parametrize(
    ("revocation", "reason_code"),
    [
        ("role", "role_unavailable"),
        ("option", "option_missing"),
        ("scope", "stable_scope_changed"),
    ],
)
def test_execute_replay_rechecks_current_authorization_after_success(
    cpu_database,
    revocation,
    reason_code,
):
    store = AgentSessionStore(database=cpu_database)
    session = _session(store)
    plan = _plan(session["id"], step_contracts=(CPU_STEPS[0],))
    _persist_plan(store, session, plan)
    executor, bridge = _executor(store)

    first = executor.execute(
        session["id"],
        plan.steps[0].action_id,
        confirmed=False,
        user_id=9301,
    )
    assert first.event_type == "evidence"
    persisted_count = len(store.list_events(session["id"], user_id=9301))

    if revocation == "role":
        executor._registry.role_available = False
    elif revocation == "option":
        executor._registry.missing_source_ids.add(plan.steps[0].source_id)
    else:
        changed_scope = _scope()
        changed_scope.namespace = "orders-reassigned"
        executor._scope_resolver.scope = changed_scope

    replay = executor.execute(
        session["id"],
        plan.steps[0].action_id,
        confirmed=False,
        user_id=9301,
    )

    assert (replay.event_type, replay.payload["reason_code"]) == ("deny", reason_code)
    assert replay.run_id == ""
    assert bridge.calls == ["jvm_dashboard"]
    persisted = store.list_events(session["id"], user_id=9301)
    assert len(persisted) == persisted_count + 1
    assert persisted[-1]["action_id"] == plan.steps[0].action_id
    assert (persisted[-1]["type"], persisted[-1]["payload"]["reason_code"]) == (
        "deny",
        reason_code,
    )


@pytest.mark.parametrize(
    ("revocation", "reason_code"),
    [
        ("role", "role_unavailable"),
        ("option", "option_missing"),
        ("scope", "stable_scope_changed"),
    ],
)
def test_cpu_plan_replay_stops_when_completed_action_authorization_is_revoked(
    cpu_database,
    revocation,
    reason_code,
):
    store = AgentSessionStore(database=cpu_database)
    session = _session(store)
    plan = _persist_plan(store, session)
    executor, bridge = _executor(store)
    first_step = plan.steps[0]

    first = executor.execute(
        session["id"],
        first_step.action_id,
        confirmed=False,
        user_id=9301,
    )
    assert first.event_type == "evidence"
    persisted_count = len(store.list_events(session["id"], user_id=9301))

    if revocation == "role":
        executor._registry.role_available = False
    elif revocation == "option":
        executor._registry.missing_source_ids.add(first_step.source_id)
    else:
        changed_scope = _scope()
        changed_scope.namespace = "orders-reassigned"
        executor._scope_resolver.scope = changed_scope

    replay = executor.advance_current_cpu_plan(session["id"], user_id=9301)

    assert [(event.event_type, event.action_id, event.payload.get("reason_code")) for event in replay] == [
        ("deny", first_step.action_id, reason_code),
    ]
    assert bridge.calls == ["jvm_dashboard"]
    persisted = store.list_events(session["id"], user_id=9301)
    assert len(persisted) == persisted_count + 1
    assert persisted[-1]["type"] == "deny"
    assert persisted[-1]["payload"]["reason_code"] == reason_code


def test_execute_running_replay_rechecks_current_authorization(cpu_database):
    store = AgentSessionStore(database=cpu_database)
    session = _session(store)
    plan = _plan(session["id"], step_contracts=(CPU_STEPS[0],))
    _persist_plan(store, session, plan)
    first_step = plan.steps[0]
    claimed = store.claim_action(
        session["id"],
        9301,
        plan.plan_id,
        first_step.action_id,
        AgentEvent(
            "tool_start",
            {"action": {"action_id": first_step.action_id}},
            session_id=session["id"],
            status="running",
            role_key=first_step.role_key,
            hypothesis_id=first_step.hypothesis_id,
            plan_step_id=first_step.plan_step_id,
            action_id=first_step.action_id,
        ),
    )
    assert claimed["status"] == "claimed"
    persisted_count = len(store.list_events(session["id"], user_id=9301))
    executor, bridge = _executor(store)
    executor._registry.role_available = False

    replay = executor.execute(
        session["id"],
        first_step.action_id,
        confirmed=False,
        user_id=9301,
    )

    assert (replay.event_type, replay.payload["reason_code"]) == (
        "deny",
        "role_unavailable",
    )
    assert bridge.calls == []
    persisted = store.list_events(session["id"], user_id=9301)
    assert len(persisted) == persisted_count + 1
    assert persisted[-1]["type"] == "deny"
    assert persisted[-1]["payload"]["reason_code"] == "role_unavailable"


def test_execute_waiting_replay_rechecks_current_authorization(cpu_database):
    store = AgentSessionStore(database=cpu_database)
    session = _session(store)
    plan = _plan(session["id"], step_contracts=(CPU_STEPS[4],))
    _persist_plan(store, session, plan)
    executor, bridge = _executor(store)
    waiting = executor.execute(
        session["id"],
        plan.steps[0].action_id,
        confirmed=False,
        user_id=9301,
    )
    assert waiting.event_type == "need_confirmation"
    persisted_count = len(store.list_events(session["id"], user_id=9301))
    executor._registry.missing_source_ids.add(plan.steps[0].source_id)

    replay = executor.execute(
        session["id"],
        plan.steps[0].action_id,
        confirmed=False,
        user_id=9301,
    )

    assert (replay.event_type, replay.payload["reason_code"]) == (
        "deny",
        "option_missing",
    )
    assert bridge.calls == []
    persisted = store.list_events(session["id"], user_id=9301)
    assert len(persisted) == persisted_count + 1
    assert persisted[-1]["type"] == "deny"
    assert persisted[-1]["payload"]["reason_code"] == "option_missing"


def test_execute_replay_keeps_valid_success_idempotent(cpu_database):
    store = AgentSessionStore(database=cpu_database)
    session = _session(store)
    plan = _plan(session["id"], step_contracts=(CPU_STEPS[0],))
    _persist_plan(store, session, plan)
    executor, bridge = _executor(store)

    first = executor.execute(
        session["id"],
        plan.steps[0].action_id,
        confirmed=False,
        user_id=9301,
    )
    persisted_count = len(store.list_events(session["id"], user_id=9301))
    replay = executor.execute(
        session["id"],
        plan.steps[0].action_id,
        confirmed=False,
        user_id=9301,
    )

    assert (replay.event_type, replay.run_id) == ("evidence", "run-jvm_dashboard")
    assert replay.sequence_no == first.sequence_no
    assert bridge.calls == ["jvm_dashboard"]
    assert len(store.list_events(session["id"], user_id=9301)) == persisted_count


def test_cpu_auto_execution_persists_explicit_skip_events_without_task_center_fallback(cpu_database):
    store = AgentSessionStore(database=cpu_database)
    session = _session(store)
    plan = _plan(
        session["id"],
        (
            ("cpu.jvm_overview", "jvm_dashboard", "high", False),
            ("cpu.unsupported", "arbitrary_shellish_probe", "low", False),
            ("cpu.profiler", "profiler_cpu", "medium", True),
        ),
    )
    _persist_plan(store, session, plan)
    executor, bridge = _executor(store)

    events = executor.advance_current_cpu_plan(session["id"], user_id=9301)

    assert [event.event_type for event in events] == ["deny", "need_action", "need_confirmation"]
    assert events[0].payload["reason_code"] == "cpu_auto_risk_denied"
    assert events[1].payload["reason_code"] == "cpu_auto_capability_not_allowed"
    assert bridge.calls == []


def test_cpu_auto_execution_skips_blocked_fixed_steps_without_registry_or_profiler_confirmation(cpu_database):
    store = AgentSessionStore(database=cpu_database)
    session = _session(store)
    plan = _plan(
        session["id"],
        blocked_reasons={
            "thread_top": "capability_unavailable",
            "jvm_info": "risk_policy_conflict",
            "profiler_cpu": "capability_unavailable",
        },
    )
    _persist_plan(store, session, plan)
    executor, bridge = _executor(store)

    events = executor.advance_current_cpu_plan(session["id"], user_id=9301)

    assert [event.event_type for event in events] == [
        "evidence",
        "need_action",
        "evidence",
        "need_action",
        "need_action",
    ]
    assert [event.payload.get("reason_code") for event in events] == [
        None,
        "capability_unavailable",
        None,
        "risk_policy_conflict",
        "capability_unavailable",
    ]
    assert bridge.calls == ["jvm_dashboard", "thread_stack"]
    assert executor._registry.find_candidate_calls == [
        "registration-1:jvm_dashboard",
        "registration-3:thread_stack",
    ]


def test_cpu_auto_execution_ignores_forged_blocked_display_for_ready_step(cpu_database):
    store = AgentSessionStore(database=cpu_database)
    session = _session(store)
    plan = _plan(
        session["id"],
        step_contracts=(CPU_STEPS[0],),
        display_availability={"jvm_dashboard": "blocked"},
    )
    _persist_plan(store, session, plan)
    executor, bridge = _executor(store)

    event = executor.execute(
        session["id"],
        "action-jvm_dashboard",
        confirmed=False,
        user_id=9301,
    )

    assert event.event_type == "evidence"
    assert bridge.calls == ["jvm_dashboard"]
    assert executor._registry.find_candidate_calls == ["registration-1:jvm_dashboard"]


class _Assembler:
    def __init__(self, **kwargs):
        pass

    def assemble(self, scope, problem, user_id, session_id=None):
        from services.agent_harness.contracts import ContextBundle

        return ContextBundle(
            session_id=session_id,
            user_id=user_id,
            scope=scope.to_dict(),
            runtime_target={
                "status": "resolved",
                "pod_name": "orders-2",
                "connection_id": "must-not-be-public",
            },
            scope_key=scope.stable_key(),
            problem=problem,
            scene="cpu_analysis",
            problem_analysis={
                "hypotheses": [
                    {"hypothesis_id": "hypothesis-cpu", "title": "CPU", "confidence": 90}
                ]
            },
        )


class _Coordinator:
    def coordinate(self, context, selected_role_key=None):
        return [
            AgentDelegationTask(
                id="task-cpu",
                session_id=context.session_id,
                role_key=CPU_ROLE_KEY,
                input_payload={
                    "context": context.to_dict(),
                    "expected_output_schema": {"type": "object"},
                },
            )
        ]

    def run(self, context, tasks):
        return [
            DiagnosisRoleResult(
                role_key=CPU_ROLE_KEY,
                role_version="1.0.0",
                hypotheses=[
                    {
                        "title": "CPU saturation",
                        "confidence": 90,
                        "required_evidence": ["jvm_overview"],
                    }
                ],
                capability_requests=[],
                confidence=90,
            )
        ]


class _Planner:
    def build_plan(self, context, role_results, capabilities):
        return _plan(context.session_id)


class _PlanRegistry:
    def get_role(self, role_key):
        if role_key != CPU_ROLE_KEY:
            return None
        return SimpleNamespace(role_key=CPU_ROLE_KEY)

    def list_candidates(self, scope, role, user_id):
        return []


class _PlanAdvanceExecutor:
    def __init__(self, store):
        self.store = store
        self.calls = []

    def advance_current_cpu_plan(self, session_id, user_id):
        self.calls.append((session_id, user_id))
        assert self.store.list_events(session_id, user_id=user_id)[-1]["type"] == "plan"
        events = [
            AgentEvent(
                "evidence",
                {"run_id": f"run-{name}"},
                run_id=f"run-{name}",
                action_id=f"action-{name}",
                status="completed",
            )
            for name in ("jvm_dashboard", "thread_top", "thread_stack", "jvm_info")
        ]
        events.append(
            AgentEvent(
                "need_confirmation",
                {
                    "risk_level": "medium",
                    "reason": CPU_CONFIRMATION_REASON,
                },
                action_id="action-profiler_cpu",
                status="pending",
            )
        )
        return events


def test_plan_api_returns_cpu_execution_events_and_profiler_pending_confirmation(
    cpu_database,
    monkeypatch,
):
    store = AgentSessionStore(database=cpu_database)
    session = _session(store)
    advance_executor = _PlanAdvanceExecutor(store)
    monkeypatch.setattr(agent_module, "get_agent_session_store", lambda database=None: store)
    monkeypatch.setattr(agent_module.agent_runtime, "ContextAssembler", _Assembler)
    monkeypatch.setattr(
        "services.agent_harness.agent_coordinator_factory.build_agent_coordinator",
        lambda **kwargs: _Coordinator(),
    )
    monkeypatch.setattr(agent_module.agent_runtime, "DiagnosisPlanner", _Planner)
    monkeypatch.setattr(
        "backend.agent.diagnosis_role_registry.get_default_diagnosis_role_registry",
        lambda: SimpleNamespace(),
    )
    monkeypatch.setattr(
        agent_module.agent_runtime,
        "get_default_capability_registry",
        lambda **kwargs: _PlanRegistry(),
    )
    monkeypatch.setattr(agent_module, "_task8_action_executor", lambda current_store: advance_executor)
    monkeypatch.setattr(agent_module, "current_user", SimpleNamespace(id=9301))

    app = Flask(__name__)
    with app.test_request_context(
        f"/api/agent/sessions/{session['id']}/plan",
        method="POST",
        json={},
    ):
        response = agent_module.plan_agent_session.__wrapped__(session["id"])

    data = response.get_json()
    assert response.status_code == 200
    assert advance_executor.calls == [(session["id"], 9301)]
    assert [event["type"] for event in data["execution_events"]] == [
        "evidence",
        "evidence",
        "evidence",
        "evidence",
        "need_confirmation",
    ]
    assert data["pending_confirmation"] == {
        "status": "needs_confirmation",
        "action_id": "action-profiler_cpu",
        "risk_level": "medium",
        "reason": CPU_CONFIRMATION_REASON,
    }
    assert "connection_id" not in json.dumps(data, ensure_ascii=False)
    persisted_plan = next(
        event for event in store.list_events(session["id"], user_id=9301) if event["type"] == "plan"
    )
    assert "connection_id" not in json.dumps(persisted_plan, ensure_ascii=False)


def test_execution_failure_logs_the_swallowed_bridge_exception(cpu_database, caplog):
    import logging

    store = AgentSessionStore(database=cpu_database)
    session = _session(store)
    _persist_plan(store, session)
    executor, _bridge = _executor(store, fail_on="thread_top")

    with caplog.at_level(logging.ERROR, logger="services.agent_harness.action_executor"):
        events = executor.advance_current_cpu_plan(session["id"], user_id=9301)

    failed = next(event for event in events if event.event_type == "failed")
    assert failed.payload["reason_code"] == "execution_failed"
    records = [record for record in caplog.records if record.levelno >= logging.ERROR]
    assert records, "execution_failed must leave a server-side traceback"
    record = records[-1]
    assert "thread_top" in record.getMessage() or "action-thread_top" in record.getMessage()
    assert record.exc_info is not None and record.exc_info[0] is RuntimeError
    assert "simulated Task Center failure" in str(record.exc_info[1])
