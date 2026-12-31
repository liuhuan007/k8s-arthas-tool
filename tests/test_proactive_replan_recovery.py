"""Deterministic proactive replanning and governed recovery verification.

All execution uses temporary SQLite and injected Task Center runners; no cluster,
model, worker thread, or workspace database is involved.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import replace
from types import SimpleNamespace

import pytest

from models.db import db
from services.agent_harness.action_executor import ActionExecutor
from services.agent_harness.capability_registry import CapabilityOption
from services.agent_harness.contracts import AgentEvent, DiagnosisPlan, DiagnosisScope, Evidence, PlanStep
from services.agent_harness.diagnosis_planning_service import DiagnosisPlanningService
from services.agent_harness.diagnosis_run_orchestrator import DiagnosisRunOrchestrator
from services.agent_harness.evidence_collector import EvidenceCollector
from services.agent_harness.evidence_hub import EvidenceHub
from services.agent_harness.proactive_access import ensure_proactive_system_user
from services.agent_harness.report_context import load_current_plan
from services.agent_harness.safety_gate import AgentEventConfirmationStore, CPU_ROLE_KEY
from services.agent_harness.session_store import AgentSessionStore
from services.agent_harness.task_center_bridge import AgentTaskCenterBridge


pytestmark = pytest.mark.usefixtures("conformant_database")
USER_ID = 5301


def _scope():
    return DiagnosisScope(
        scope_type="pod", cluster_name="prod", namespace="orders",
        pod_name="orders-1", container_name="app",
    )


def _step(action_id, *, intent="", risk="low"):
    return PlanStep(
        action_id=action_id,
        plan_step_id=f"step-{action_id}",
        hypothesis_id=f"hypothesis-{action_id}",
        role_key="recovery-role",
        execution_source="diagnosis_capability",
        source_id="101" if intent == "remediation" else "202",
        params={"reason": "bound recovery", "count": 1},
        risk_level=risk,
        requires_confirmation=risk in {"medium", "high"},
        evidence_expectation=("arthas_output",),
        timeout_seconds=60,
        display={"name": intent or "diagnose", "intent": intent} if intent else {"name": "diagnose"},
    )


def _plan(session_id, *, plan_id="plan-recovery", version=1, steps=None, metadata=None):
    return DiagnosisPlan(
        plan_id=plan_id,
        session_id=session_id,
        scope_key=_scope().stable_key(),
        version=version,
        status="active",
        steps=list(steps if steps is not None else [
            _step("remediate", intent="remediation", risk="high"),
            _step("verify", intent="recovery_verification"),
        ]),
        metadata=dict(metadata or {"recovery_verification_required": True}),
    )


@pytest.fixture
def store():
    db.execute(
        "INSERT INTO users (id, username, password_hash, role, status) VALUES (?, ?, ?, ?, ?)",
        (USER_ID, "task53-user", "unused", "admin", "active"),
    )
    return AgentSessionStore(database=db)


@pytest.fixture
def session(store):
    return store.create_session(USER_ID, "diagnosis", _scope(), "bound recovery", session_id="task53-session")


@pytest.fixture(autouse=True)
def automation_enabled(monkeypatch):
    monkeypatch.setenv("EVIDENCE_AUTOMATION_ENABLED", "1")
    monkeypatch.setattr(EvidenceHub, "notify_external_webhooks", staticmethod(lambda *args, **kwargs: None))
    monkeypatch.setattr(EvidenceHub, "_broadcast_ws_update", lambda *args, **kwargs: None)


class _ScopeResolver:
    def resolve(self, scope, user_id):
        refreshed = DiagnosisScope.from_dict(scope.to_dict())
        refreshed.runtime_target = {
            "status": "resolved", "cluster_name": "prod", "namespace": "orders",
            "pod_name": "orders-1", "container_name": "app",
        }
        return refreshed


class _Registry:
    def __init__(self, *, unavailable=""):
        self.unavailable = unavailable
        self.role = SimpleNamespace(
            role_key="recovery-role", status="published", supported_scope_types=("pod",),
            supports_scope=lambda scope_type: scope_type == "pod",
        )

    def get_role(self, role_key):
        return self.role if role_key == "recovery-role" else None

    def find_candidate(self, source, source_id, scope, role, user_id):
        if str(source_id) == self.unavailable:
            return None
        intent = "remediation" if str(source_id) == "101" else "recovery_verification"
        return CapabilityOption(
            source="diagnosis_capability", source_id=str(source_id), name=intent,
            category=intent, parameters_schema={
                "type": "object",
                "properties": {"reason": {"type": "string"}, "count": {"type": "integer"}},
                "required": ["reason", "count"], "additionalProperties": False,
            },
            evidence_expectation=("arthas_output",), risk_level="high" if intent == "remediation" else "low",
            available=True, role_key="recovery-role", reference_id=intent,
            source_revision_digest="a" * 64,
            source_snapshot={"source": "diagnosis_capability", "source_id": str(source_id), "name": intent},
        )


def _params(draft):
    return json.loads(draft["params_json"])


def _insert_run(run_id, draft, *, status="success", user_id=USER_ID, session_id="task53-session",
                action_id=None, plan_step_id=None, target=None, tool_params=None, plan_id=None):
    params = _params(draft)
    context = params["agent_context"]
    context.update({"session_id": session_id})
    action_id = action_id or context["action_id"]
    plan_step_id = plan_step_id or context["plan_step_id"]
    context.update({"action_id": action_id, "plan_step_id": plan_step_id})
    if plan_id is not None:
        context["plan_id"] = plan_id
    if tool_params is not None:
        params["tool_params"] = tool_params
    db.insert("task_logs", {
        "id": run_id, "user_id": user_id, "session_id": session_id,
        "plan_step_id": plan_step_id, "action_id": action_id, "status": status,
        "execution_mode": "agent", "execution_type": "diagnosis_capability",
        "capability_id": params["capability_id"],
        "target_json": target if target is not None else draft["target_json"],
        "params_json": json.dumps(params),
        "result_json": json.dumps({"status": status, "artifacts": []}),
        "exit_code": 0 if status == "success" else 1,
        "started_at": "2026-11-30T00:00:00", "finished_at": "2026-11-30T00:00:01",
    })
    return db.fetch_one("SELECT * FROM task_logs WHERE id = ?", (run_id,))


def _execution_env(store, session, plan, *, unavailable="", run_status="success"):
    store.append_event(
        session["id"], AgentEvent("plan", {"plan": plan.to_dict()}, status="completed"), user_id=USER_ID,
    )
    registry = _Registry(unavailable=unavailable)
    runs = []

    def execute(draft, user_id, mode):
        run_id = f"run-{len(runs) + 1}"
        runs.append(run_id)
        return _insert_run(run_id, draft, status=run_status, session_id=session["id"], plan_id=plan.plan_id)

    bridge = AgentTaskCenterBridge(
        capability_registry=registry,
        confirmation_store=AgentEventConfirmationStore(database=db),
        preflight_runner=lambda draft, user_id: {"can_run": True, "status": "ready"},
        execution_runner=execute,
    )
    executor = ActionExecutor(
        session_store=store, scope_resolver=_ScopeResolver(), capability_registry=registry,
        safety_gate=bridge._safety_gate, bridge=bridge,
    )
    return executor, runs, bridge


def _draft(session_id="task53-session", action_id="remediate"):
    step = _step(action_id, intent="remediation", risk="high")
    context = {
        "session_id": session_id, "plan_id": "plan-recovery", "action_id": action_id,
        "plan_step_id": step.plan_step_id, "hypothesis_id": step.hypothesis_id,
        "role_key": step.role_key, "source_name": "remediation",
    }
    return {
        "target_json": json.dumps({
            "scope_type": "pod", "cluster_name": "prod", "namespace": "orders",
            "pod_name": "orders-1", "container_name": "app",
        }),
        "params_json": json.dumps({
            "execution_source": "diagnosis_capability", "capability_id": "101",
            "source_snapshot": {"source": "diagnosis_capability", "source_id": "101", "name": "remediation"},
            "tool_params": {"reason": "bound recovery", "count": 1}, "agent_context": context,
        }),
    }


def _persist_remediation(store, session_id, run_id, *, authorized=True, event_status="success"):
    action = _step("remediate", intent="remediation", risk="high")
    common = dict(
        session_id=session_id, role_key=action.role_key, hypothesis_id=action.hypothesis_id,
        plan_step_id=action.plan_step_id, action_id=action.action_id,
    )
    if authorized:
        store.append_event(session_id, AgentEvent("need_confirmation", {"reason_code": "confirmation_required"}, status="pending", **common), user_id=USER_ID)
        store.append_event(session_id, AgentEvent("confirmation", {"attempt": 1}, status="completed", **common), user_id=USER_ID)
    store.append_event(session_id, AgentEvent("tool_start", {"run_id": run_id, "attempt": 1}, status="running", run_id=run_id, **common), user_id=USER_ID)
    store.append_event(session_id, AgentEvent("evidence", {
        "run_id": run_id, "status": event_status, "action_id": action.action_id,
        "plan_id": "plan-recovery", "plan_step_id": action.plan_step_id,
        "evidence_items": [{"evidence_id": f"ev-{run_id}", "evidence_type": "task_run", "run_id": run_id}],
    }, status="completed" if event_status == "success" else event_status, run_id=run_id, **common), user_id=USER_ID)


def _persist_complete_remediation(store, session, plan, run, *, scope):
    step = next(item for item in plan.steps if item.action_id == "remediate")
    target = json.loads(run["target_json"])
    params = _params(run)
    action = {
        "session_id": session["id"], "user_id": USER_ID,
        "execution_source": "diagnosis_capability", "source_id": step.source_id,
        "params": dict(step.params),
        "evidence_expectation": ["arthas_output"],
        "target": target, "scope": target, **params["agent_context"],
    }
    items = EvidenceCollector().from_task_run(run, action, scope, owner_id=USER_ID)
    common = dict(
        session_id=session["id"], role_key=step.role_key, hypothesis_id=step.hypothesis_id,
        plan_step_id=step.plan_step_id, action_id=step.action_id,
    )
    store.append_event(session["id"], AgentEvent("tool_start", {"run_id": run["id"], "attempt": 1, "action": action}, status="running", run_id=run["id"], **common), user_id=USER_ID)
    store.append_event(session["id"], AgentEvent("evidence", {
        "run_id": run["id"], "status": "success", "plan_id": plan.plan_id,
        "evidence_items": [item.to_dict() for item in items],
    }, status="completed", run_id=run["id"], **common), user_id=USER_ID)


def _persist_session_evidence(store, session, evidence_id, *, evidence_session_id=None):
    owner = session["user_id"]
    item = Evidence(
        evidence_id=evidence_id,
        evidence_type="metric_snapshot",
        source="kubelet",
        source_ref=f"metric:{evidence_id}",
        summary="authoritative new session signal",
        scope_snapshot={**_scope().to_dict(), "scope_key": _scope().stable_key()},
        target_snapshot={"scope_type": "pod", "cluster_name": "prod", "namespace": "orders", "pod_name": "orders-1"},
        time_range={"start": "2026-11-30T00:00:00+00:00", "end": "2026-11-30T00:00:01+00:00"},
        collected_at="2026-11-30T00:00:01+00:00",
        session_id=evidence_session_id or session["id"],
        attributes={"measurements": {"cpu_percent": 91}},
        status="success",
    )
    store.append_event(
        session["id"],
        AgentEvent("evidence", {"evidence_items": [item.to_dict()]}, status="completed"),
        user_id=owner,
    )
    return item


def _planning_service(store, replacement):
    class Planner:
        def build_plan(self, context, results, capabilities):
            return replacement

    return DiagnosisPlanningService(
        session_store=store,
        scope_resolver=_ScopeResolver(),
        context_assembler_factory=lambda **kwargs: SimpleNamespace(assemble=lambda *args, **kwargs: SimpleNamespace(runtime_target={})),
        coordinator_factory=lambda **kwargs: SimpleNamespace(coordinate=lambda *args, **kwargs: [], run=lambda *args: []),
        capability_registry_factory=lambda **kwargs: SimpleNamespace(list_candidates=lambda *args: []),
        planner_factory=Planner,
    )


def test_supplemental_evidence_replans_once_and_replay_is_noop(store, monkeypatch):
    calls = []

    class Orchestrator:
        def __init__(self, **kwargs):
            self.store = kwargs["session_store"]

        def advance(self, session_id, user_id, trigger, **kwargs):
            calls.append((trigger, tuple(kwargs.get("replan_evidence_ids") or ())))
            self.store.append_event(session_id, AgentEvent("plan", {"plan": {"plan_id": f"plan-{len(calls)}"}}, status="completed"), user_id=user_id)
            return SimpleNamespace(state="executing", required_action=None, report_id=None)

    monkeypatch.setattr("services.agent_harness.diagnosis_run_orchestrator.DiagnosisRunOrchestrator", Orchestrator)
    hub = EvidenceHub(session_store=store, database=db)
    brief = hub.trigger_proactive_triage(
        event_id=1, cluster="prod", namespace="orders", pod="orders-1",
        rule_name="OOMKilled", severity="warning", message="oom", signal_type="event", signal_id="event-1",
    )
    fact = [{"signal_type": "event", "evidence_type": "kubernetes_event", "source_uid": "event-2", "event": {"reason": "BackOff"}}]
    first = hub.supplement_proactive_evidence(brief["session_id"], fact, None)
    replay = hub.supplement_proactive_evidence(brief["session_id"], fact, None)

    assert first["evidence_ids"] and replay["evidence_ids"] == []
    assert [item[0] for item in calls] == ["start", "supplemental_evidence"]
    assert calls[1][1] == tuple(first["evidence_ids"])
    owner = ensure_proactive_system_user(db)
    events = store.list_events(brief["session_id"], user_id=owner)
    assert len([event for event in events if event["type"] == "plan"]) == 2
    assert all(not item.get("governed") and not item.get("plan_id") for event in events if event["type"] == "evidence" for item in event["payload"]["evidence_items"])


def test_disabled_automation_rejects_supplement_before_any_write(store, monkeypatch):
    monkeypatch.setenv("EVIDENCE_AUTOMATION_ENABLED", "0")
    owner = ensure_proactive_system_user(db)
    session = store.create_session(owner, "anomaly_auto", _scope(), "proactive", session_id="disabled-supplement")
    before = store.list_events(session["id"], user_id=owner)
    hub = EvidenceHub(session_store=store, database=db)
    with pytest.raises(RuntimeError, match="disabled"):
        hub.supplement_proactive_evidence(session["id"], [], None)
    assert store.list_events(session["id"], user_id=owner) == before


def test_planning_service_explicit_replan_is_durable_and_idempotent(store, session):
    initial = _plan(session["id"], plan_id="plan-initial", steps=[_step("diagnose")], metadata={})
    store.append_event(session["id"], AgentEvent("plan", {"plan": initial.to_dict()}, status="completed"), user_id=USER_ID)
    replacement = _plan(session["id"], plan_id="plan-generated", version=1, steps=[_step("verify", intent="recovery_verification")])

    class Planner:
        def build_plan(self, context, results, capabilities):
            return replacement

    first_evidence = _persist_session_evidence(store, session, "ev-new-a")
    second_evidence = _persist_session_evidence(store, session, "ev-new-b")
    service = _planning_service(store, replacement)
    evidence_ids = (second_evidence.evidence_id, first_evidence.evidence_id)
    first = service.ensure_plan(session["id"], USER_ID, replan_evidence_ids=evidence_ids)
    replay = service.ensure_plan(session["id"], USER_ID, replan_evidence_ids=tuple(reversed(evidence_ids)))

    assert first.created is True and first.plan.plan_id != initial.plan_id
    assert first.plan.version == 2
    assert replay.created is False and replay.plan.plan_id == first.plan.plan_id
    assert len([event for event in store.list_events(session["id"], user_id=USER_ID) if event["type"] == "plan"]) == 2


def test_replan_rejects_duplicate_evidence_ids_without_creating_plan(store, session):
    initial = _plan(session["id"], plan_id="plan-initial", steps=[_step("diagnose")], metadata={})
    store.append_event(session["id"], AgentEvent("plan", {"plan": initial.to_dict()}, status="completed"), user_id=USER_ID)
    evidence = _persist_session_evidence(store, session, "ev-duplicated")
    replacement = _plan(session["id"], plan_id="plan-generated", version=2, steps=[_step("verify", intent="recovery_verification")])

    with pytest.raises(ValueError, match="duplicate"):
        _planning_service(store, replacement).ensure_plan(
            session["id"], USER_ID,
            replan_evidence_ids=(evidence.evidence_id, evidence.evidence_id),
        )
    assert len([event for event in store.list_events(session["id"], user_id=USER_ID) if event["type"] == "plan"]) == 1


@pytest.mark.parametrize("case", ["missing", "cross_session"])
def test_replan_rejects_nonexistent_or_foreign_evidence(store, session, case):
    initial = _plan(session["id"], plan_id="plan-initial", steps=[_step("diagnose")], metadata={})
    store.append_event(session["id"], AgentEvent("plan", {"plan": initial.to_dict()}, status="completed"), user_id=USER_ID)
    if case == "cross_session":
        other = store.create_session(USER_ID, "diagnosis", _scope(), "other", session_id="other-evidence-owner")
        evidence = _persist_session_evidence(store, other, "ev-foreign")
    else:
        evidence = SimpleNamespace(evidence_id="ev-missing")
    replacement = _plan(session["id"], plan_id="plan-generated", version=2, steps=[_step("verify", intent="recovery_verification")])

    with pytest.raises(ValueError):
        _planning_service(store, replacement).ensure_plan(
            session["id"], USER_ID, replan_evidence_ids=(evidence.evidence_id,),
        )
    assert len([event for event in store.list_events(session["id"], user_id=USER_ID) if event["type"] == "plan"]) == 1


def test_replan_rejects_previously_consumed_evidence_for_a_new_plan(store, session):
    initial = _plan(session["id"], plan_id="plan-initial", steps=[_step("diagnose")], metadata={})
    store.append_event(session["id"], AgentEvent("plan", {"plan": initial.to_dict()}, status="completed"), user_id=USER_ID)
    consumed = _persist_session_evidence(store, session, "ev-consumed")
    replacement = _plan(session["id"], plan_id="plan-generated", version=2, steps=[_step("verify", intent="recovery_verification")])
    service = _planning_service(store, replacement)
    service.ensure_plan(session["id"], USER_ID, replan_evidence_ids=(consumed.evidence_id,))
    later = _persist_session_evidence(store, session, "ev-later")

    with pytest.raises(ValueError):
        service.ensure_plan(session["id"], USER_ID, replan_evidence_ids=(consumed.evidence_id, later.evidence_id))
    assert len([event for event in store.list_events(session["id"], user_id=USER_ID) if event["type"] == "plan"]) == 2


def test_successful_authorized_remediation_runs_verification_and_links_both_runs(store, session):
    plan = _plan(session["id"])
    executor, runs, _ = _execution_env(store, session, plan)
    pending = executor.execute(session["id"], "remediate", confirmed=False, user_id=USER_ID)
    assert pending.event_type == "need_confirmation" and runs == []

    remediation = executor.execute(session["id"], "remediate", confirmed=True, user_id=USER_ID)
    replay = executor.execute(session["id"], "remediate", confirmed=True, user_id=USER_ID)
    assert replay.event_type == "evidence" and replay.run_id == "run-1"
    assert runs == ["run-1"]
    ready, reason = executor._recovery_verification.ready(session["id"], USER_ID, plan)
    starts = [event for event in store.list_events(session["id"], user_id=USER_ID) if event["type"] == "tool_start"]
    assert len(starts) == 1
    start_event = starts[0]
    assert start_event["run_id"] == "run-1"
    start_action = start_event["payload"]["action"]
    for key, expected in {
        "session_id": session["id"], "plan_id": plan.plan_id,
        "action_id": "remediate", "plan_step_id": "step-remediate",
        "hypothesis_id": "hypothesis-remediate", "role_key": "recovery-role",
        "execution_source": "diagnosis_capability", "source_id": "101",
        "params": {"reason": "bound recovery", "count": 1},
    }.items():
        assert start_action.get(key) == expected, (key, start_action.get(key), expected)
    assert ready, reason
    events = executor.advance_current_plan(session["id"], USER_ID)
    assert remediation.event_type == "evidence"
    assert runs == ["run-1", "run-2"], (
        executor._recovery_verification.validate_remediation(session["id"], USER_ID, plan),
        [(event["type"], event.get("action_id"), event["payload"].get("reason_code"))
         for event in store.list_events(session["id"], user_id=USER_ID)],
    )
    assert [event.event_type for event in events] == ["evidence"]
    persisted = store.list_events(session["id"], user_id=USER_ID)
    remediation = next(event for event in persisted if event.get("run_id") == "run-1" and event["type"] == "evidence")
    verification = next(event for event in persisted if event.get("run_id") == "run-2" and event["type"] == "evidence")
    assert remediation["payload"]["remediation_run_id"] == "run-1"
    assert remediation["payload"]["verification_run_id"] == "run-2"
    assert verification["payload"]["remediation_run_id"] == "run-1"
    assert verification["payload"]["verification_run_id"] == "run-2"

    from services.agent_harness.evidence_hub import EvidenceHub
    from services.agent_harness.recovery_verification import recovery_snapshot
    hub = EvidenceHub(session_store=store, database=db)
    snapshot = hub.get_evidence_bundle(session["id"], USER_ID)["recovery"]
    assert snapshot["remediation"]["run_id"] == "run-1"
    assert snapshot["verification"] == dict(run_id="run-2", action_id="verify", plan_step_id="step-verify")
    assert "params" not in str(snapshot) and runs == ["run-1", "run-2"]
    verification["payload"]["remediation_run_id"] = "foreign"
    assert recovery_snapshot(persisted, session["id"], plan.scope_key)["state"] == "unavailable"
    new = _plan(session["id"], plan_id="replacement", version=2)
    store.append_event(session["id"], AgentEvent("plan", {"plan": new.to_dict()}, status="completed"), user_id=USER_ID)
    fresh = hub.get_evidence_bundle(session["id"], USER_ID)["recovery"]
    assert fresh["plan_id"] == "replacement" and "remediation" not in fresh


@pytest.mark.parametrize("status", ["running", "failed", "cancelled", "timeout"])
def test_non_successful_remediation_never_starts_verification(store, session, status):
    plan = _plan(session["id"])
    executor, runs, _ = _execution_env(store, session, plan)
    draft = _draft()
    _insert_run("run-remediation", draft, status=status)
    _persist_remediation(store, session["id"], "run-remediation", event_status="success")

    executor.advance_current_plan(session["id"], USER_ID)

    assert runs == []
    assert not any(row["action_id"] == "verify" for row in db.fetch_all("SELECT action_id FROM task_logs"))


@pytest.mark.parametrize("case", ["missing", "fabricated", "cross_session", "wrong_scope", "wrong_action", "wrong_step", "wrong_params", "unauthorized"])
def test_unbound_or_forged_remediation_never_starts_verification(store, session, case):
    plan = _plan(session["id"])
    executor, runs, _ = _execution_env(store, session, plan)
    run_id = "run-remediation"
    draft = _draft()
    kwargs = {}
    if case == "cross_session":
        store.create_session(
            USER_ID, "diagnosis", _scope(), "other session",
            session_id="other-session",
        )
        kwargs["session_id"] = "other-session"
    elif case == "wrong_scope":
        kwargs["target"] = json.dumps({**json.loads(draft["target_json"]), "pod_name": "orders-2"})
    elif case == "wrong_action":
        kwargs["action_id"] = "other-action"
    elif case == "wrong_step":
        kwargs["plan_step_id"] = "other-step"
    elif case == "wrong_params":
        kwargs["tool_params"] = {"reason": "tampered", "count": 2}
    if case != "fabricated":
        _insert_run(run_id, draft, **kwargs)
    _persist_remediation(store, session["id"], run_id, authorized=case != "unauthorized")

    executor.advance_current_plan(session["id"], USER_ID)

    assert runs == []
    assert not any(row["action_id"] == "verify" for row in db.fetch_all("SELECT action_id FROM task_logs"))


def test_missing_remediation_run_id_never_starts_verification(store, session):
    plan = _plan(session["id"])
    executor, runs, _ = _execution_env(store, session, plan)
    _persist_remediation(store, session["id"], "")
    executor.advance_current_plan(session["id"], USER_ID)
    assert runs == []


def test_asynchronous_task_start_redrive_appends_completion_once_and_resumes(store, session, monkeypatch):
    monkeypatch.setenv("EVIDENCE_AUTOMATION_ENABLED", "0")
    plan = _plan(session["id"], plan_id="plan-async", steps=[_step("diagnose", intent="remediation", risk="low")], metadata={})
    executor, runs, _ = _execution_env(store, session, plan, run_status="running")
    pending = executor.execute(session["id"], "diagnose", confirmed=False, user_id=USER_ID)
    assert pending.event_type == "need_confirmation" and runs == []
    started = executor.execute(session["id"], "diagnose", confirmed=True, user_id=USER_ID)
    assert started.event_type == "tool_start" and started.run_id == "run-1"

    class Planning:
        def ensure_plan(self, *args, **kwargs):
            return SimpleNamespace(plan=plan, created=False)

    class Writer:
        def __init__(self):
            self.report = None

        def get_latest_generated(self, *args):
            return self.report

        def generate(self, session_id, user_id):
            self.report = {"report_id": "report-async", "session_id": session_id, "status": "generated", "report_json": {"report_id": "report-async"}}
            return self.report

        def is_current(self, *args):
            return True

        def get_status(self, *args):
            return {
                "report_id": self.report and self.report["report_id"],
                "version": 1 if self.report else 0,
                "status": "generated" if self.report else "not_generated",
            }

    orchestrator = DiagnosisRunOrchestrator(
        session_store=store, planning_service=Planning(), action_executor=executor,
        report_writer=Writer(), memory_extractor=SimpleNamespace(append=lambda *args: None),
    )
    assert orchestrator.advance(session["id"], USER_ID).state == "waiting_run"
    db.execute(
        "UPDATE task_logs SET status = ?, result_json = ?, exit_code = ? WHERE id = ?",
        ("success", json.dumps({"status": "success", "artifacts": []}), 0, "run-1"),
    )
    run = db.fetch_one("SELECT * FROM task_logs WHERE id = ?", ("run-1",))
    hub = EvidenceHub(session_store=store, database=db)
    delivered = hub.ingest_task_run(run, session_id=session["id"])
    replay = hub.ingest_task_run(run, session_id=session["id"])
    events = store.list_events(session["id"], user_id=USER_ID)
    completion = [event for event in events if event["type"] == "evidence" and event.get("run_id") == "run-1"]

    assert delivered["evidence_ids"] and replay["evidence_ids"] == delivered["evidence_ids"]
    assert len(completion) == 1
    assert runs == ["run-1"]
    assert orchestrator.advance(session["id"], USER_ID).state == "completed"


@pytest.mark.parametrize("case", ["wrong_target", "wrong_plan", "wrong_hypothesis", "wrong_role", "wrong_action", "wrong_step"])
def test_governed_ingestion_rejects_run_not_bound_to_current_plan_context(store, session, case):
    plan = _plan(session["id"])
    store.append_event(session["id"], AgentEvent("plan", {"plan": plan.to_dict()}, status="completed"), user_id=USER_ID)
    draft = _draft()
    kwargs = {}
    if case == "wrong_target":
        kwargs["target"] = json.dumps({**json.loads(draft["target_json"]), "pod_name": "orders-2"})
    elif case == "wrong_action":
        kwargs["action_id"] = "other-action"
    elif case == "wrong_step":
        kwargs["plan_step_id"] = "other-step"
    run = _insert_run(f"run-{case}", draft, **kwargs)
    params = _params(draft)
    if case == "wrong_plan":
        params["agent_context"]["plan_id"] = "plan-other"
    elif case == "wrong_hypothesis":
        params["agent_context"]["hypothesis_id"] = "hypothesis-other"
    elif case == "wrong_role":
        params["agent_context"]["role_key"] = "other-role"
    elif case == "wrong_action":
        params["agent_context"]["action_id"] = "other-action"
    elif case == "wrong_step":
        params["agent_context"]["plan_step_id"] = "other-step"
    db.execute("UPDATE task_logs SET params_json = ? WHERE id = ?", (json.dumps(params), run["id"]))

    with pytest.raises(ValueError):
        EvidenceHub(session_store=store, database=db).ingest_task_run(run, session_id=session["id"])
    assert not any(event["type"] == "evidence" for event in store.list_events(session["id"], user_id=USER_ID))


def test_low_risk_remediation_still_requires_human_confirmation(store, session):
    remediation = _step("remediate", intent="remediation", risk="low")
    assert remediation.requires_confirmation is False
    plan = _plan(session["id"], steps=[remediation, _step("verify", intent="recovery_verification")])
    executor, runs, _ = _execution_env(store, session, plan)

    pending = executor.execute(session["id"], "remediate", confirmed=False, user_id=USER_ID)
    assert pending.event_type == "need_confirmation" and runs == []
    assert executor.execute(session["id"], "remediate", confirmed=True, user_id=USER_ID).event_type == "evidence"
    executor.advance_current_plan(session["id"], USER_ID)
    assert runs == ["run-1", "run-2"]


def test_recovery_verification_rejects_low_risk_remediation_without_consumed_confirmation(store, session):
    plan = _plan(session["id"], steps=[
        _step("remediate", intent="remediation", risk="low"),
        _step("verify", intent="recovery_verification"),
    ])
    executor, runs, _ = _execution_env(store, session, plan)
    run = _insert_run("run-low-risk", _draft())
    _persist_complete_remediation(store, session, plan, run, scope=_scope())

    ready, reason = executor._recovery_verification.ready(session["id"], USER_ID, plan)
    assert not ready and reason == "remediation_not_authorized"
    executor.advance_current_plan(session["id"], USER_ID)
    assert runs == []


def test_workload_remediation_cannot_inject_unbound_concrete_pod(store):
    scope = DiagnosisScope(scope_type="workload", cluster_name="prod", namespace="orders", workload_kind="Deployment", workload_name="orders")
    session = store.create_session(USER_ID, "diagnosis", scope, "bound recovery", session_id="workload-session")
    plan = DiagnosisPlan(
        plan_id="plan-workload", session_id=session["id"], scope_key=scope.stable_key(),
        status="active", steps=[
            _step("remediate", intent="remediation", risk="high"),
            _step("verify", intent="recovery_verification"),
        ], metadata={"recovery_verification_required": True},
    )
    store.append_event(session["id"], AgentEvent("plan", {"plan": plan.to_dict()}, status="completed"), user_id=USER_ID)

    class WorkloadResolver:
        def resolve(self, scope, user_id):
            refreshed = DiagnosisScope.from_dict(scope.to_dict())
            refreshed.runtime_target = {
                "status": "resolved", "cluster_name": "prod", "namespace": "orders",
                "workload_name": "orders", "pod_name": "orders-1",
                "resolved_from_workload": True, "label_selector": "app=orders",
            }
            return refreshed

    executor = ActionExecutor(
        session_store=store, scope_resolver=WorkloadResolver(), capability_registry=_Registry(),
        safety_gate=AgentTaskCenterBridge(capability_registry=_Registry(), confirmation_store=AgentEventConfirmationStore(database=db))._safety_gate,
    )
    draft = _draft(session_id=session["id"])
    params = _params(draft)
    params["agent_context"]["plan_id"] = plan.plan_id
    draft["params_json"] = json.dumps(params)
    target = scope.to_dict()
    target["pod_name"] = "injected-pod"
    run = _insert_run("run-workload", draft, session_id=session["id"], target=json.dumps(target))
    _persist_complete_remediation(store, session, plan, run, scope=scope)

    ready, reason = executor._recovery_verification.ready(session["id"], USER_ID, plan)
    assert not ready and reason == "remediation_scope_mismatch"
    assert db.fetch_all("SELECT id FROM task_logs WHERE action_id = 'verify'") == []


def test_missing_real_remediation_capability_returns_need_action(store, session):
    plan = _plan(session["id"], steps=[_step("verify", intent="recovery_verification")])
    store.append_event(session["id"], AgentEvent("plan", {"plan": plan.to_dict()}, status="completed"), user_id=USER_ID)

    class Planning:
        def ensure_plan(self, *args, **kwargs):
            return SimpleNamespace(plan=plan, created=False)

    class Executor:
        def __init__(self):
            self.calls = 0

        def advance_current_plan(self, *args, **kwargs):
            self.calls += 1
            return []

    class Writer:
        def generate(self, *args):
            raise AssertionError("report must not be generated")

    class Memory:
        def append(self, *args):
            raise AssertionError("memory must not be generated")

    executor = Executor()
    orchestrator = DiagnosisRunOrchestrator(
        session_store=store, planning_service=Planning(), action_executor=executor,
        report_writer=Writer(), memory_extractor=Memory(),
    )
    state = orchestrator.advance(session["id"], USER_ID)
    assert state.state == "need_action"
    assert state.reason_code == "remediation_capability_unavailable"
    assert executor.calls == 0


def test_cpu_recovery_gap_persists_need_action_without_starting_verification(store, session):
    verification = replace(
        _step("verify", intent="recovery_verification"),
        role_key=CPU_ROLE_KEY,
    )
    plan = _plan(session["id"], steps=[verification])
    executor, runs, _ = _execution_env(store, session, plan)
    executor._registry.role.role_key = CPU_ROLE_KEY

    events = executor.advance_current_cpu_plan(session["id"], USER_ID)

    assert [event.event_type for event in events] == ["need_action"]
    assert events[0].payload["reason_code"] == "remediation_capability_unavailable"
    assert runs == []
    assert db.fetch_all("SELECT id FROM task_logs") == []


def test_unavailable_registered_remediation_is_not_simulated(store, session):
    plan = _plan(session["id"])
    executor, runs, _ = _execution_env(store, session, plan, unavailable="101")
    event = executor.execute(session["id"], "remediate", confirmed=False, user_id=USER_ID)
    assert event.event_type == "need_action"
    assert event.payload["reason_code"] == "option_missing"
    assert runs == []
