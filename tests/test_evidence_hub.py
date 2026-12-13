# -*- coding: utf-8 -*-
"""EvidenceHub 单测：证据包脱敏、分析回传校验、GC 事实落库、主动预检委托。

全部使用 conformant_database（临时 SQLite）与内存中的会话事件，不依赖真实集群。
"""

import json
from types import SimpleNamespace

import pytest

from models.db import db
from services.agent_harness.contracts import AgentEvent, DiagnosisScope
from services.agent_harness.evidence_hub import EvidenceHub
from services.agent_harness.proactive_access import ensure_proactive_system_user
from services.agent_harness.session_store import AgentSessionStore

pytestmark = pytest.mark.usefixtures("conformant_database")

USER_ID = 11


def _scope():
    return DiagnosisScope(
        scope_type="pod",
        cluster_name="prod",
        namespace="orders",
        pod_name="orders-1",
    )


@pytest.fixture
def store():
    db.execute(
        "INSERT OR IGNORE INTO users (id, username, password_hash, role) VALUES (?, ?, ?, ?)",
        (USER_ID, "pytest-user", "x", "admin"),
    )
    return AgentSessionStore(database=db)


@pytest.fixture
def hub(store):
    return EvidenceHub(session_store=store, database=db)


def _new_session(store):
    return store.create_session(USER_ID, "diagnosis", _scope(), "CPU high")


def _append_evidence(store, session_id, items, run_id="run-1"):
    store.append_event(
        session_id,
        AgentEvent(
            "evidence",
            {"evidence_items": items, "run_id": run_id, "status": "success"},
            status="completed",
            run_id=run_id,
        ),
        user_id=USER_ID,
    )


def test_get_evidence_bundle_strips_sensitive_fields(store, hub):
    session = _new_session(store)
    _append_evidence(store, session["id"], [{
        "evidence_id": "ev-1",
        "evidence_type": "mcp_result",
        "summary": "collected",
        "attributes": {
            "connection_id": "conn-1",
            "token": "tok",
            "password": "pw",
            "api_key": "key",
            "nested": {"secret": "s", "safe": "keep"},
        },
    }])

    bundle = hub.get_evidence_bundle(session["id"], USER_ID)

    assert bundle["session_id"] == session["id"]
    assert bundle["evidence_count"] == 1
    assert bundle["evidence_ids"] == ["ev-1"]
    attributes = bundle["evidence_items"][0]["attributes"]
    assert set(attributes) == {"nested"}
    assert attributes["nested"] == {"safe": "keep"}


def test_hub_without_explicit_database_resolves_proactive_visibility(store):
    system_id = ensure_proactive_system_user(database=db)
    user_id = db.insert("users", {
        "username": "mcp-visible-user", "password_hash": "unused-test-hash",
        "role": "user", "status": "active", "auth_source": "local",
    })
    db.insert("user_clusters", {"user_id": user_id, "cluster_id": "prod"})
    db.insert("user_namespaces", {"user_id": user_id, "cluster_id": "prod", "namespace": "orders"})
    session = store.get_or_create_session(
        system_id, "anomaly_auto", _scope(), "CPU high", session_id="proactive-visible",
    )[0]
    mcp_hub = EvidenceHub(session_store=store)

    bundle = mcp_hub.get_evidence_bundle(session["id"], user_id)

    assert bundle["session_id"] == session["id"]
    assert [item["session_id"] for item in mcp_hub.list_sessions_summary(user_id)] == [session["id"]]


def test_get_evidence_bundle_rejects_other_owner(store, hub):
    session = _new_session(store)

    with pytest.raises(LookupError):
        hub.get_evidence_bundle(session["id"], USER_ID + 1)


def test_ingest_feedback_verifies_evidence_ids_and_drops_dangerous_actions(store, hub):
    session = _new_session(store)
    _append_evidence(store, session["id"], [{
        "evidence_id": "ev-known",
        "evidence_type": "gc_log_facts",
    }])

    result = hub.ingest_analysis_feedback(session["id"], USER_ID, {
        "summary": "GC pause spike",
        "root_cause": "old gen pressure",
        "supporting_evidence_ids": ["ev-known", "ev-ghost"],
        "suggested_actions": [
            {"execution_source": "mcp_tool", "source_id": "thread_top", "params": {"command": "rm -rf /"}},
            {"execution_source": "mcp_tool", "source_id": "thread_top", "params": {"count": 5}},
            {"source": "mcp_tool", "source_id": "profiler_cpu", "params": {"token": "x", "duration": 10}},
        ],
    })

    assert result["ok"] is True
    assert result["verified_evidence_ids"] == ["ev-known"]
    assert result["unverified_evidence_ids"] == ["ev-ghost"]
    assert result["suggested_actions_count"] == 2

    events = store.list_events(session["id"], user_id=USER_ID)
    stored = next(e for e in events if (e.get("type") or e.get("event_type")) == "external_analysis")
    payload = stored["payload"]
    assert payload["supporting_evidence_ids"] == ["ev-known"]
    assert payload["unverified_evidence_ids"] == ["ev-ghost"]
    assert payload["requires_human_decision"] is True
    serialized = json.dumps(payload, ensure_ascii=False)
    assert "rm -rf" not in serialized
    assert all(action.get("requires_human_confirmation") for action in payload["suggested_actions"])


def test_record_gc_facts_writes_governed_evidence(store, hub):
    session = _new_session(store)
    facts = {
        "log_format": "jdk8",
        "pause_count": 12,
        "full_gc_count": 2,
        "pause_ms_p95": 180.5,
        "pause_ms_max": 420.0,
        "throughput_percent": 97.2,
        "top_cause": "Allocation Failure",
    }

    recorded = hub.record_gc_facts(session["id"], USER_ID, facts, log_path="/tmp/gc.log")

    assert recorded["evidence_id"].startswith("ev-")
    bundle = hub.get_evidence_bundle(session["id"], USER_ID)
    assert recorded["evidence_id"] in bundle["evidence_ids"]
    item = next(i for i in bundle["evidence_items"] if i["evidence_id"] == recorded["evidence_id"])
    assert item["evidence_type"] == "gc_log_facts"
    assert item["run_id"] == recorded["run_id"]
    assert item["attributes"]["headline_pause_count"] == 12
    assert item["attributes"]["headline_full_gc_count"] == 2
    assert item["attributes"]["headline_top_cause"] == "Allocation Failure"
    assert item["governed"] is False
    assert recorded["run_id"] not in {run["id"] for run in db.fetch_all("SELECT id FROM task_logs")}


def test_record_gc_facts_marks_authoritative_run_as_governed(store, hub):
    session = _new_session(store)
    _insert_governed_run("run-gc-1")
    recorded = hub.record_gc_facts(
        session["id"], USER_ID, {"log_format": "jdk8", "pause_count": 1}, run_id="run-gc-1",
    )
    item = hub.get_evidence_bundle(session["id"], USER_ID)["evidence_items"][0]
    assert item["run_id"] == "run-gc-1"
    assert item["governed"] is True
    assert recorded["run_id"] == "run-gc-1"
    assert recorded["governed"] is True


def test_record_gc_facts_rejects_unrelated_governed_run(store, hub):
    session = _new_session(store)
    _insert_governed_run("run-unrelated", execution_type="script", capability_id="", target=_scope().to_dict())
    recorded = hub.record_gc_facts(
        session["id"], USER_ID, {"log_format": "jdk8", "pause_count": 1}, run_id="run-unrelated",
    )
    item = hub.get_evidence_bundle(session["id"], USER_ID)["evidence_items"][0]
    assert item["governed"] is False
    assert recorded["governed"] is False

    _insert_governed_run("run-wrong-scope", target={**_scope().to_dict(), "namespace": "other"})
    recorded = hub.record_gc_facts(
        session["id"], USER_ID, {"log_format": "jdk8", "pause_count": 1}, run_id="run-wrong-scope",
    )
    item = hub.get_evidence_bundle(session["id"], USER_ID)["evidence_items"][0]
    assert item["governed"] is False
    assert recorded["governed"] is False


def test_collect_k8s_context_marks_retained_snapshots_ungoverned(store, hub, monkeypatch):
    session = _new_session(store)
    monkeypatch.setattr("backend.app_context.load_clusters", lambda: [{"name": "prod"}])

    class FakeRunner:
        def __init__(self, **kwargs):
            pass

        def _run(self, args, timeout):
            if "events" in args:
                return 0, json.dumps({"items": [{"type": "Warning", "reason": "BackOff", "message": "backoff"}]}), ""
            return 0, "ERROR example", ""

    monkeypatch.setattr("backend.KubectlExecutor", FakeRunner)
    result = hub.collect_k8s_context_evidence(
        session["id"], USER_ID, cluster="prod", namespace="orders", pod="orders-1",
    )
    items = hub.get_evidence_bundle(session["id"], USER_ID)["evidence_items"]
    assert result["evidence_count"] == 2
    assert all(item["governed"] is False for item in items)
    assert all(item["run_id"] == result["run_id"] for item in items)


def _insert_governed_run(
    run_id="run-k8s-1",
    *,
    user_id=USER_ID,
    status="success",
    execution_type="diagnosis_capability",
    capability_id="gc_log_analyze",
    target=None,
):
    db.execute(
        "INSERT INTO task_logs (id, user_id, status, execution_type, capability_id, target_json, params_json, "
        "started_at, finished_at) VALUES (?, ?, ?, ?, ?, ?, '{}', "
        "'2026-11-28T00:00:00', '2026-11-28T00:00:01')",
        (
            run_id,
            user_id,
            status,
            execution_type,
            capability_id,
            json.dumps(target if target is not None else _scope().to_dict()),
        ),
    )


def test_record_governed_k8s_evidence_preserves_independent_signal_facts(store, hub):
    session = _new_session(store)
    _insert_governed_run()

    event = hub.record_governed_k8s_evidence(session["id"], "run-k8s-1", "kubernetes_event", {
        "source_uid": "event-uid-1",
        "reason": "BackOff",
        "message": "Back-off restarting failed container",
        "count": 3,
    })
    status = hub.record_governed_k8s_evidence(session["id"], "run-k8s-1", "pod_snapshot", {
        "source_uid": "pod-uid-1",
        "signals": ["OOMKilled"],
        "restart_count": 4,
    })

    assert event["evidence_id"] != status["evidence_id"]
    assert event["governed"] is True
    assert event["run_id"] == "run-k8s-1"
    bundle = hub.get_evidence_bundle(session["id"], USER_ID)
    items = {item["evidence_type"]: item for item in bundle["evidence_items"]}
    assert items["kubernetes_event"]["attributes"]["source_uid"] == "event-uid-1"
    assert items["kubernetes_event"]["attributes"]["message"] == "Back-off restarting failed container"
    assert items["pod_snapshot"]["attributes"]["signals"] == ["OOMKilled"]
    assert items["pod_snapshot"]["attributes"]["restart_count"] == 4


def test_record_governed_k8s_evidence_preserves_failed_run_status(store, hub):
    session = _new_session(store)
    _insert_governed_run(status="failed")

    hub.record_governed_k8s_evidence(session["id"], "run-k8s-1", "pod_snapshot", {
        "source_uid": "pod-uid-1",
        "status": {"phase": "Failed"},
    })

    items = hub.get_evidence_bundle(session["id"], USER_ID)["evidence_items"]
    assert len(items) == 1
    assert items[0]["governed"] is True
    assert items[0]["status"] == "failed"


def test_record_governed_k8s_evidence_preserves_timeout_run_status(store, hub):
    session = _new_session(store)
    _insert_governed_run(status="timeout")

    hub.record_governed_k8s_evidence(session["id"], "run-k8s-1", "pod_snapshot", {
        "source_uid": "pod-uid-1",
        "status": {"phase": "Failed"},
    })

    items = hub.get_evidence_bundle(session["id"], USER_ID)["evidence_items"]
    assert len(items) == 1
    assert items[0]["governed"] is True
    assert items[0]["status"] == "timeout"


def test_record_governed_k8s_evidence_is_idempotent(store, hub):
    session = _new_session(store)
    _insert_governed_run()
    facts = {"source_uid": "event-uid-1", "reason": "BackOff"}

    first = hub.record_governed_k8s_evidence(session["id"], "run-k8s-1", "kubernetes_event", facts)
    second = hub.record_governed_k8s_evidence(session["id"], "run-k8s-1", "kubernetes_event", facts)

    assert first == second
    events = store.list_events(session["id"], user_id=USER_ID)
    assert len([event for event in events if (event.get("type") or event.get("event_type")) == "evidence"]) == 1


def test_record_governed_k8s_evidence_rejects_fabricated_or_nonterminal_run(store, hub):
    session = _new_session(store)
    _insert_governed_run(status="running")
    for run_id in ("", "gc-fabricated", "run-k8s-1"):
        with pytest.raises((ValueError, LookupError)):
            hub.record_governed_k8s_evidence(
                session["id"], run_id, "kubernetes_event", {"source_uid": "uid-1"},
            )


def test_record_governed_k8s_evidence_rejects_missing_source_uid_and_wrong_type(store, hub):
    session = _new_session(store)
    _insert_governed_run()
    with pytest.raises(ValueError, match="source_uid"):
        hub.record_governed_k8s_evidence(session["id"], "run-k8s-1", "kubernetes_event", {})
    with pytest.raises(ValueError, match="unsupported"):
        hub.record_governed_k8s_evidence(
            session["id"], "run-k8s-1", "command_output", {"source_uid": "uid-1"},
        )


def _fake_proactive_orchestrator(monkeypatch):
    captured = {}

    class _FakeOrchestrator:
        def __init__(self, **kwargs):
            captured["orchestrator_kwargs"] = sorted(kwargs)
            captured["planning_service"] = kwargs["planning_service"]
            captured["action_executor"] = kwargs["action_executor"]
            self.session_store = kwargs["session_store"]

        def advance(self, session_id, user_id, trigger, **kwargs):
            from services.agent_harness.proactive_access import (
                authorize_proactive_scope,
                current_proactive_authority,
            )

            session = self.session_store.get_session(session_id, user_id=user_id)
            captured["authority_session"] = current_proactive_authority().session_id
            captured["scope_authorized"] = authorize_proactive_scope(
                session_id,
                DiagnosisScope.from_dict(session["scope"]),
                user_id,
            )
            captured["advance"] = (session_id, user_id, trigger)
            captured.setdefault("advances", []).append((session_id, user_id, trigger))
            self.session_store.append_event(
                session_id, AgentEvent("plan", {}, status="completed"), user_id=user_id,
            )
            return SimpleNamespace(
                state="need_confirmation",
                required_action={"type": "confirm"},
                report_id=None,
            )

    monkeypatch.setattr(
        "services.agent_harness.diagnosis_run_orchestrator.DiagnosisRunOrchestrator",
        _FakeOrchestrator,
    )
    monkeypatch.setattr(
        EvidenceHub,
        "notify_external_webhooks",
        staticmethod(lambda *args, **kwargs: None),
    )
    return captured


def test_trigger_proactive_triage_creates_session_and_brief(store, hub, monkeypatch):
    captured = _fake_proactive_orchestrator(monkeypatch)
    system_user_id = ensure_proactive_system_user()

    brief = hub.trigger_proactive_triage(
        event_id=7,
        cluster="prod",
        namespace="orders",
        pod="orders-1",
        rule_name="cpu_high",
        severity="warning",
        message="cpu > 90%",
        signal_type="event",
        signal_id="event-uid-7",
    )

    assert brief["type"] == "proactive_diagnosis_brief"
    assert brief["event_id"] == 7
    assert brief["reused"] is False
    assert brief["state"] == "need_confirmation"
    assert captured["advance"][0] == brief["session_id"]
    assert captured["advance"][1] == system_user_id
    assert captured["advance"][2] == "start"
    assert captured["authority_session"] == brief["session_id"]
    assert captured["scope_authorized"] is True
    from services.agent_harness.proactive_access import current_proactive_authority

    assert current_proactive_authority() is None
    session = store.get_session(brief["session_id"], user_id=system_user_id)
    assert session["scope"]["pod_name"] == "orders-1"
    assert "[主动异常预检]" in session["problem"]


def test_proactive_triage_uses_real_governed_agent_runtime(store, hub, monkeypatch):
    captured = _fake_proactive_orchestrator(monkeypatch)

    hub.trigger_proactive_triage(
        event_id=1,
        cluster="prod",
        namespace="orders",
        pod="orders-1",
        rule_name="cpu_high",
        severity="warning",
        message="cpu high",
        signal_type="event",
        signal_id="runtime-factory-1",
    )

    planning = captured["planning_service"]
    executor = captured["action_executor"]
    assert callable(planning._scope_resolver._k8s_resolver)
    assert callable(executor._bridge._preflight_runner)
    assert callable(executor._bridge._execution_runner)
    assert executor._safety_gate is not None


def test_same_event_uid_reuses_system_owned_session(store, hub, monkeypatch):
    captured = _fake_proactive_orchestrator(monkeypatch)
    kwargs = dict(
        cluster="prod", namespace="orders", pod="orders-1",
        rule_name="OOMKilled", severity="warning", message="oom",
        signal_type="event", signal_id="uid-1",
    )
    first = hub.trigger_proactive_triage(event_id=1, **kwargs)
    second = hub.trigger_proactive_triage(event_id=2, **kwargs)

    system_user_id = ensure_proactive_system_user()
    session = store.get_session(first["session_id"])
    assert first["session_id"] == second["session_id"]
    assert second["reused"] is True
    assert session["user_id"] == system_user_id
    assert session["scene"] == "anomaly_auto"
    assert session["scope"]["metadata"]["trigger_source"] == "anomaly_auto"
    assert session["scope"]["metadata"]["idempotency_key"].endswith(":event:uid-1")
    assert captured["advance"] == (first["session_id"], system_user_id, "start")


def test_reused_session_recovers_advance_after_signal_evidence_crash(store, hub, monkeypatch):
    captured = _fake_proactive_orchestrator(monkeypatch)
    kwargs = dict(
        cluster="prod", namespace="orders", pod="orders-1", rule_name="cpu_high",
        severity="warning", message="cpu high", signal_type="event", signal_id="uid-recover",
    )
    first = hub.trigger_proactive_triage(event_id=1, **kwargs)
    store.update_session(first["session_id"], ensure_proactive_system_user(), status="active")
    store._db.execute("DELETE FROM agent_events WHERE session_id = ? AND event_type = 'plan'", (first["session_id"],))

    hub.trigger_proactive_triage(event_id=2, **kwargs)

    assert len(captured["advances"]) == 2


def test_cooldown_supplement_appends_targets_and_distinct_evidence(store, hub, monkeypatch):
    _fake_proactive_orchestrator(monkeypatch)
    workload = {"workload_kind": "Deployment", "workload_name": "orders", "pods": [{"pod_name": "orders-1", "pod_uid": "uid-1"}]}
    first = hub.trigger_proactive_triage(
        event_id=1, cluster="prod", namespace="orders", pod="orders-1", workload=workload,
        rule_name="OOMKilled", rule_id=7, severity="warning", message="oom",
        signal_type="event", signal_id="event-1",
        signal_facts=[{"signal_type": "event", "evidence_type": "kubernetes_event", "source_uid": "event-1", "event": {"reason": "OOMKilled"}}],
    )
    result = hub.supplement_proactive_evidence(
        first["session_id"],
        [
            {"signal_type": "event", "evidence_type": "kubernetes_event", "source_uid": "event-2", "event": {"reason": "BackOff"}},
            {"signal_type": "status", "evidence_type": "pod_snapshot", "source_uid": "uid-2", "status_fingerprint": "state-1", "facts": {"phase": "Running"}},
        ],
        {"workload_kind": "Deployment", "workload_name": "orders", "pods": [{"pod_name": "orders-1", "pod_uid": "uid-2", "containers": [{"name": "app"}]}]},
    )
    assert result["evidence_ids"]
    session = store.get_session(first["session_id"])
    assert {pod["pod_uid"] for pod in session["scope"]["metadata"]["targets"]} == {"uid-1", "uid-2"}
    hub.supplement_proactive_evidence(
        first["session_id"], [],
        {"workload_kind": "Deployment", "workload_name": "orders", "pods": [{"pod_name": "orders-1", "pod_uid": "uid-2", "containers": [{"name": "app"}]}]},
    )
    refreshed = store.get_session(first["session_id"])
    assert [
        container
        for pod in refreshed["scope"]["metadata"]["targets"]
        for container in pod.get("containers", [])
    ] == [{"name": "app"}]
    assert len([event for event in store.list_events(first["session_id"], user_id=session["user_id"]) if event["type"] == "evidence"]) == 3


def test_status_fingerprint_is_part_of_idempotency_key(store, hub, monkeypatch):
    _fake_proactive_orchestrator(monkeypatch)
    kwargs = dict(
        cluster="prod", namespace="orders", pod="orders-1",
        rule_name="OOMKilled", severity="warning", message="oom",
        signal_type="status", signal_id="pod-uid",
    )
    first = hub.trigger_proactive_triage(
        event_id=1, status_fingerprint="restart-3", **kwargs,
    )
    same = hub.trigger_proactive_triage(
        event_id=2, status_fingerprint="restart-3", **kwargs,
    )
    changed = hub.trigger_proactive_triage(
        event_id=3, status_fingerprint="restart-4", **kwargs,
    )

    assert same["session_id"] == first["session_id"]
    assert changed["session_id"] != first["session_id"]


def test_proactive_idempotency_uses_stable_rule_id(store, hub, monkeypatch):
    _fake_proactive_orchestrator(monkeypatch)
    kwargs = dict(
        event_id=1, cluster="prod", namespace="orders", pod="orders-1",
        rule_name="cpu_high", severity="warning", message="cpu high",
        signal_type="status", signal_id="pod-uid", status_fingerprint="cpu-90",
    )
    first = hub.trigger_proactive_triage(rule_id=7, **kwargs)
    same = hub.trigger_proactive_triage(rule_id="7", **kwargs)
    other_rule = hub.trigger_proactive_triage(rule_id=8, **kwargs)

    assert same["session_id"] == first["session_id"]
    assert other_rule["session_id"] != first["session_id"]
    session = store.get_session(first["session_id"])
    assert ":7:status:" in session["scope"]["metadata"]["idempotency_key"]


def test_restart_idempotency_includes_previous_baseline(store, hub, monkeypatch):
    _fake_proactive_orchestrator(monkeypatch)
    kwargs = dict(
        event_id=1, cluster="prod", namespace="orders", pod="orders-1",
        rule_name="restart_count_high", severity="warning", message="restart",
        signal_type="status", signal_id="pod-uid", status_fingerprint="restart-2",
    )

    def facts(previous):
        return [{
            "signal_type": "status", "source_uid": "pod-uid",
            "evidence_type": "pod_snapshot",
            "facts": {"restart_growth": {"app": {"previous": previous, "current": 2}}},
        }]

    first = hub.trigger_proactive_triage(signal_facts=facts(0), **kwargs)
    changed_baseline = hub.trigger_proactive_triage(signal_facts=facts(1), **kwargs)
    assert first["session_id"] != changed_baseline["session_id"]


def test_proactive_triage_rejects_malformed_restart_facts(store, hub):
    with pytest.raises(ValueError, match="restart_growth"):
        hub.trigger_proactive_triage(
            event_id=1, cluster="prod", namespace="orders", pod="orders-1",
            rule_name="restart_count_high", severity="warning", message="restart",
            signal_type="status", signal_id="pod-uid", status_fingerprint="restart-2",
            signal_facts=[{
                "signal_type": "status", "source_uid": "pod-uid",
                "evidence_type": "pod_snapshot",
                "facts": {"restart_growth": ["invalid"]},
            }],
        )


def test_proactive_scope_retains_independent_signal_facts_without_governance_claim(store, hub, monkeypatch):
    _fake_proactive_orchestrator(monkeypatch)
    brief = hub.trigger_proactive_triage(
        event_id=8, cluster="prod", namespace="orders", pod="orders-1",
        rule_name="OOMKilled", severity="warning", message="OOMKilled",
        signal_type="event", signal_id="event-8",
        workload={
            "workload_kind": "Deployment", "workload_name": "orders",
            "pods": [{"pod_name": "orders-1", "pod_uid": "uid-1"}],
        },
        signal_facts=[
            {"signal_type": "event", "source_uid": "event-8", "evidence_type": "kubernetes_event",
             "event": {"message": "OOMKilled in container", "type": "Warning", "reason": "BackOff",
                       "token": "secret"}},
            {"signal_type": "status", "source_uid": "uid-1", "evidence_type": "pod_snapshot",
             "facts": {"pod_uid": "uid-1", "status": {"reason": "OOMKilled", "token": "secret"}}},
        ],
    )

    session = store.get_session(brief["session_id"])
    facts = session["scope"]["metadata"]["signal_facts"]
    assert [item["signal_type"] for item in facts] == ["event", "status"]
    assert facts[0]["event"] == {"message": "OOMKilled in container", "type": "Warning", "reason": "BackOff"}
    assert facts[1]["facts"]["status"] == {"reason": "OOMKilled"}
    assert "secret" not in json.dumps(session)
    bundle = hub.get_evidence_bundle(brief["session_id"], USER_ID)
    assert len(bundle["evidence_ids"]) == 2
    items = {item["evidence_type"]: item for item in bundle["evidence_items"]}
    assert items["kubernetes_event"]["attributes"]["message"] == "OOMKilled in container"
    assert items["pod_snapshot"]["attributes"]["status"]["reason"] == "OOMKilled"
    assert all(item["governed"] is False for item in items.values())
    assert all(item["run_id"] == "" for item in items.values())
    assert "secret" not in json.dumps(bundle)

    replay_kwargs = dict(
        event_id=9, cluster="prod", namespace="orders", pod="orders-1",
        rule_name="OOMKilled", severity="warning", message="OOMKilled",
        signal_type="event", signal_id="event-8",
        workload={
            "workload_kind": "Deployment", "workload_name": "orders",
            "pods": [{"pod_name": "orders-1", "pod_uid": "uid-1"}],
        },
        signal_facts=[
            {"signal_type": "event", "source_uid": "event-8", "evidence_type": "kubernetes_event",
             "event": {"message": "OOMKilled in container", "type": "Warning", "reason": "BackOff",
                       "token": "secret"}},
            {"signal_type": "status", "source_uid": "uid-1", "evidence_type": "pod_snapshot",
             "facts": {"pod_uid": "uid-1", "status": {"reason": "OOMKilled", "token": "secret"}}},
        ],
    )
    hub.trigger_proactive_triage(**replay_kwargs)
    replay = hub.get_evidence_bundle(brief["session_id"], USER_ID)
    assert replay["evidence_ids"] == bundle["evidence_ids"]
    assert replay["evidence_items"] == bundle["evidence_items"]

    replay_kwargs["signal_facts"].append({
        "signal_type": "status", "source_uid": "uid-2", "evidence_type": "pod_snapshot",
        "facts": {"pod_uid": "uid-2", "status": {"reason": "CrashLoopBackOff"}},
    })
    replay_kwargs["workload"]["pods"].append({"pod_name": "orders-2", "pod_uid": "uid-2"})
    supplemented = hub.trigger_proactive_triage(**replay_kwargs)
    assert supplemented["reused"] is True
    bundle = hub.get_evidence_bundle(brief["session_id"], USER_ID)
    assert len(bundle["evidence_ids"]) == 3
    assert len(set(bundle["evidence_ids"])) == 3
    assert bundle["evidence_ids"][:2] == replay["evidence_ids"]


def test_proactive_session_visibility_is_shared_across_hub_reads(store, hub, monkeypatch):
    _fake_proactive_orchestrator(monkeypatch)
    brief = hub.trigger_proactive_triage(
        event_id=1, cluster="prod", namespace="orders", pod="orders-1",
        rule_name="OOMKilled", severity="warning", message="oom",
        signal_type="event", signal_id="uid-1",
    )

    assert brief["session_id"] in {
        item["session_id"] for item in hub.list_sessions_summary(USER_ID)
    }
    assert hub.get_evidence_bundle(brief["session_id"], USER_ID)["session_id"] == brief["session_id"]
    result = hub.ingest_analysis_feedback(brief["session_id"], USER_ID, {"summary": "confirmed by operator"})
    assert result["ok"] is True
    unauthorized_id = db.insert(
        "users",
        {"username": "pytest-unauthorized", "password_hash": "x", "role": "user"},
    )
    with pytest.raises(LookupError):
        hub.get_evidence_bundle(brief["session_id"], unauthorized_id)
    with pytest.raises(LookupError):
        hub.ingest_analysis_feedback(brief["session_id"], unauthorized_id, {"summary": "forged"})
