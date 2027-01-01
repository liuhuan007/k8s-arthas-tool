import json
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from backend.config import Config
from models.db import Database
from services.agent_harness.contracts import AgentEvent, DiagnosisPlan, DiagnosisScope, Evidence, PlanStep
from services.agent_harness.report_writer import (
    ReportConflictError,
    ReportDataCorruptError,
    ReportGenerationError,
    ReportWriter,
    _contains_unsafe_model_text,
    _external_report_sections,
    _validate_narrative_text,
)
from services.agent_harness.report_context import (
    ReportContextError,
    ReportContextLoader,
    _safe_correlation_text,
    load_hypotheses,
    load_evidence,
)
from services.agent_harness.case_promoter import CasePromotionError, CasePromoter
from services.agent_harness.session_store import AgentSessionStore
from services.agent_harness.evidence_hub import EvidenceHub
from services.agent_harness import report_writer as report_writer_module
from tests.db_singletons import reset_db_singletons


def _scope(service="orders-api"):
    return DiagnosisScope(
        scope_type="service",
        cluster_name="prod",
        namespace="orders",
        service_name=service,
        runtime_target={"status": "resolved", "pod_name": "orders-1", "cluster_name": "prod", "namespace": "orders", "service_name": service},
    )


def _plan(session_id, plan_id="plan-1", action_id="action-1"):
    return DiagnosisPlan(
        plan_id=plan_id,
        session_id=session_id,
        scope_key=_scope().stable_key(),
        status="active",
        steps=[
            PlanStep(
                action_id=action_id,
                plan_step_id="step-1",
                hypothesis_id="h1",
                role_key="jvm-role",
                execution_source="tool_package",
                source_id="pkg-1",
                evidence_expectation=("metric_snapshot",),
                display={"name": "CPU snapshot"},
            )
        ],
    )


def _evidence(session_id, plan_id, evidence_id="ev-1", run_id="run-1", **overrides):
    fields = dict(
        evidence_id=evidence_id,
        evidence_type="metric_snapshot",
        source="kubelet",
        source_ref=f"metric:{evidence_id}",
        summary="authoritative CPU snapshot",
        scope_snapshot={**_scope().to_dict(), "scope_key": _scope().stable_key()},
        target_snapshot={"pod_name": "orders-1", "cluster_name": "prod", "namespace": "orders", "service_name": "orders-api"},
        time_range={"start": "2026-07-19T02:00:00+00:00", "end": "2026-07-19T02:00:00+00:00"},
        collected_at="2026-07-19T02:00:00+00:00",
        run_id=run_id,
        session_id=session_id,
        plan_id=plan_id,
        action_id="action-1",
        plan_step_id="step-1",
        hypothesis_id="h1",
        role_key="jvm-role",
        attributes={"measurements": {"cpu_percent": 88}},
        status="success",
    )
    fields.update(overrides)
    return Evidence(**fields)


class _Gateway:
    def __init__(self, content=None, callback=None, error=None):
        self.content = content or {
            "summary": "CPU saturation is observed",
            "root_cause": "The CPU snapshot supports saturation",
            "confidence": 82,
            "inferences": ["CPU saturation is supported by the current snapshot"],
            "recommendations": ["Collect a short bounded profile"],
            "next_actions": ["Review the next evidence window"],
        }
        self.callback = callback
        self.error = error
        self.calls = 0
        self.requests = []

    def complete(self, request, user_id):
        self.calls += 1
        self.requests.append(request)
        if self.callback:
            self.callback()
        if self.error:
            raise self.error
        return SimpleNamespace(content=json.dumps(self.content, ensure_ascii=False), raw_metadata={})

def test_hypothesis_required_evidence_unions_every_plan_step_sharing_it():
    """A cpu_high plan binds five steps (each with its own evidence_expectation) to one
    hypothesis. required_evidence must be the union, otherwise the correlation analyzer
    marks the plan's own evidence as incompatible and never supports the hypothesis."""
    steps = [
        PlanStep(
            action_id=f"action-{index}",
            plan_step_id=step_id,
            hypothesis_id="business_thread_hotspot",
            role_key="cpu-performance-role",
            execution_source="mcp_tool",
            source_id=f"mcp-{index}",
            params={},
            risk_level="low",
            requires_confirmation=False,
            evidence_expectation=(expected,),
            timeout_seconds=60,
            execution_state="ready",
            blocking_reason_code="",
            display={"name": expected, "description": "", "category": "cpu_diagnosis", "version": ""},
        )
        for index, (step_id, expected) in enumerate(
            [
                ("cpu.jvm_overview", "jvm_overview"),
                ("cpu.thread_top", "top_cpu_threads"),
                ("cpu.thread_stack", "thread_stacks"),
                ("cpu.jvm_info", "gc_summary"),
                ("cpu.profiler", "cpu_profile"),
            ]
        )
    ]
    plan = DiagnosisPlan(
        plan_id="plan-cpu",
        session_id="session-1",
        scope_key=_scope().stable_key(),
        version=1,
        status="active",
        created_at=datetime.now(timezone.utc).isoformat(),
        steps=steps,
        metadata={},
    )
    second = PlanStep(
        action_id="action-heap",
        plan_step_id="mem.heap",
        hypothesis_id="heap_pressure",
        role_key="memory-role",
        execution_source="mcp_tool",
        source_id="mcp-heap",
        params={},
        risk_level="low",
        requires_confirmation=False,
        evidence_expectation=("heap_facts",),
        timeout_seconds=60,
        execution_state="ready",
        blocking_reason_code="",
        display={"name": "heap", "description": "", "category": "memory_diagnosis", "version": ""},
    )
    other = DiagnosisPlan(
        plan_id="plan-both",
        session_id="session-1",
        scope_key=_scope().stable_key(),
        version=1,
        status="active",
        created_at=datetime.now(timezone.utc).isoformat(),
        steps=steps + [second],
        metadata={},
    )

    hypotheses = load_hypotheses({"payload": {"plan": plan.to_dict()}}, plan)
    assert [item["hypothesis_id"] for item in hypotheses] == ["business_thread_hotspot"]
    assert hypotheses[0]["required_evidence"] == [
        "jvm_overview", "top_cpu_threads", "thread_stacks", "gc_summary", "cpu_profile",
    ]

    both = load_hypotheses({"payload": {"plan": other.to_dict()}}, other)
    assert {item["hypothesis_id"]: item["required_evidence"] for item in both} == {
        "business_thread_hotspot": ["jvm_overview", "top_cpu_threads", "thread_stacks", "gc_summary", "cpu_profile"],
        "heap_pressure": ["heap_facts"],
    }

    explicit = [{"hypothesis_id": "h1", "required_evidence": ["metric_snapshot"]}]
    assert load_hypotheses({"payload": {"plan": plan.to_dict(), "hypotheses": explicit}}, plan) == explicit


def test_report_prompt_states_the_json_contract_and_forbids_identifiers(report_env, monkeypatch):
    """D1: the model only sees messages, never response_schema. The contract must be in the prompt."""
    database, store, session = report_env
    monkeypatch.setattr(report_writer_module, "load_default_model_config", lambda user_id, database=None: {"id": 9})
    gateway = _Gateway()
    _writer(database, store, gateway).generate(session["id"], 1001)

    assert gateway.calls == 1
    request = gateway.requests[0]
    system = request.messages[0]["content"]
    user = json.loads(request.messages[1]["content"])
    assert request.messages[0]["role"] == "system"
    for key in ("summary", "root_cause", "confidence", "inferences", "recommendations", "next_actions"):
        assert key in system
    assert "additionalProperties" in system or "no additional" in system.lower()
    assert "evidence" in system and "identifier" in system.lower()
    assert user["problem"] == "CPU is high"
    assert sorted(user["required_keys"]) == sorted(report_writer_module.MODEL_SCHEMA["required"])
    assert user["output_schema"] == report_writer_module.MODEL_SCHEMA


def _seed_idle_cpu_run(store, session, profile_attributes=None):
    """Mirror a real idle-pod cpu_high run: five steps collected successfully, none reaches the
    hotspot thresholds, so the analyzer yields claim_not_observed (never missing)."""
    steps = [
        PlanStep(
            action_id=f"action-{index}",
            plan_step_id=step_id,
            hypothesis_id="business_thread_hotspot",
            role_key="cpu-performance-role",
            execution_source="mcp_tool",
            source_id=f"mcp-{index}",
            params={},
            risk_level="low",
            requires_confirmation=False,
            evidence_expectation=(expected,),
            timeout_seconds=60,
            execution_state="ready",
            blocking_reason_code="",
            display={"name": expected, "description": "", "category": "cpu_diagnosis", "version": ""},
        )
        for index, (step_id, expected) in enumerate(
            [
                ("cpu.jvm_overview", "jvm_overview"),
                ("cpu.thread_top", "top_cpu_threads"),
                ("cpu.thread_stack", "thread_stacks"),
                ("cpu.jvm_info", "gc_summary"),
                ("cpu.profiler", "cpu_profile"),
            ]
        )
    ]
    plan = DiagnosisPlan(
        plan_id="plan-d10",
        session_id=session["id"],
        scope_key=_scope().stable_key(),
        version=1,
        status="active",
        created_at=datetime.now(timezone.utc).isoformat(),
        steps=steps,
        metadata={},
    )
    store.append_event(
        session["id"],
        AgentEvent(
            "plan",
            {"plan": plan.to_dict(), "hypotheses": [{"hypothesis_id": "business_thread_hotspot", "title": "Business thread hotspot", "required_evidence": ["jvm_overview", "top_cpu_threads", "thread_stacks", "gc_summary", "cpu_profile"]}]},
            status="completed",
        ),
        user_id=1001,
    )
    for index, (step_id, evidence_type, attributes) in enumerate(
        [
            ("cpu.jvm_overview", "jvm_overview", {"headline_heap_used_percent": 41.2}),
            ("cpu.thread_top", "top_cpu_threads", {"headline_top_thread_cpu_percent": 0.32}),
            ("cpu.thread_stack", "thread_stacks", {"headline_top_thread_cpu_percent": 0.3}),
            ("cpu.jvm_info", "gc_summary", {"headline_gc_total_ms": 120.0}),
            ("cpu.profiler", "cpu_profile", profile_attributes or {"headline_top_self_percent": 17.9, "headline_top_self_method": "/lib/ld-musl-x86_64.so.1", "headline_total_samples": 39}),
        ]
    ):
        store.append_event(
            session["id"],
            AgentEvent(
                "evidence",
                {
                    "plan_id": plan.plan_id,
                    "run_id": f"run-{index}",
                    "status": "success",
                    "evidence_items": [
                        _evidence(
                            session["id"],
                            plan.plan_id,
                            f"ev-{index}",
                            f"run-{index}",
                            evidence_type=evidence_type,
                            hypothesis_id="business_thread_hotspot",
                            plan_step_id=step_id,
                            action_id=f"action-{index}",
                            role_key="cpu-performance-role",
                            attributes=attributes,
                        ).to_dict()
                    ],
                },
                status="completed",
                run_id=f"run-{index}",
                action_id=f"action-{index}",
                plan_step_id=step_id,
            ),
            user_id=1001,
        )
    return plan


def test_report_prompt_explains_that_collected_but_unobserved_evidence_is_not_missing(report_env, monkeypatch):
    """D10: a real cpu_high run collected thread stacks and a CPU profile successfully, yet the
    analyzer reported `claim_not_observed` for both (idle pod, no business hotspot). The prompt only
    said "say so when unresolved_items is non-empty", so the model wrote "no stack traces or CPU
    profiles are available" - a factual contradiction of `facts`. The prompt must define the codes."""
    database, store, session = report_env
    monkeypatch.setattr(report_writer_module, "load_default_model_config", lambda user_id, database=None: {"id": 9})
    gateway = _Gateway()
    _seed_idle_cpu_run(store, session)

    result = _writer(database, store, gateway).generate(session["id"], 1001)

    unresolved = result["report_json"]["unresolved_items"]
    assert {item["code"] for item in unresolved} == {"claim_not_observed"}
    assert sorted(item["required_evidence"][0] for item in unresolved) == ["cpu_profile", "thread_stacks", "top_cpu_threads"]
    assert not result["report_json"]["missing_evidence"]
    assert not result["report_json"]["supported_hypotheses"]
    request = gateway.requests[0]
    system = request.messages[0]["content"]
    user = json.loads(request.messages[1]["content"])
    assert user["unresolved_items"] and all(item["code"] == "claim_not_observed" for item in user["unresolved_items"])
    assert "claim_not_observed" in system
    assert "missing_evidence" in system
    assert "collected" in system and "not observed" in system.lower()
    assert "do not" in system.lower() and "missing" in system.lower()
    # The real model fixed its summary but still wrote "lacks thread_stacks and cpu_profile data" in
    # root_cause and asked to re-collect both in next_actions, because root_cause's field definition
    # said "or state that evidence is insufficient" and next_actions had no constraint at all.
    assert "never that data is lacking" in system
    assert "claim_not_observed item already covers" in system
    # Prompt wording alone did not hold: two real regenerations of the same facts flipped between an
    # accurate summary and "no thread stacks or CPU profiles were collected". The model must not have
    # to translate machine codes itself - the user content carries each unresolved item as a plain
    # instruction that names what was collected and how to describe it.
    explanations = user["unresolved_explanations"]
    assert len(explanations) == 3
    joined = " ".join(explanations)
    for evidence_type in ("thread_stacks", "cpu_profile", "top_cpu_threads"):
        assert evidence_type in joined
    assert "was collected" in joined and "did not show" in joined
    assert "not missing" in joined and "do not request" in joined


def test_sparse_profile_revalidates_prior_support_once(report_env):
    database, store, session = report_env
    _seed_idle_cpu_run(store, session)
    loader = ReportContextLoader(session_store=store)
    context = loader.load(session["id"], 1001)
    payload = {"plan_id": context.plan.plan_id, **context.correlation.to_dict()}
    stale = next(item for item in payload["unresolved_items"] if item.get("field") == "headline_total_samples")
    payload["unresolved_items"].remove(stale)
    payload["supported_hypotheses"] = [stale["hypothesis_id"]]
    inference = payload["inferences"][0]
    inference["supporting_evidence_ids"] = stale["evidence_ids"]
    inference["confidence"] = 95
    store.append_event(session["id"], AgentEvent("correlation", payload, status=payload["status"]), user_id=1001)
    for _ in range(2):
        current = loader.load(session["id"], 1001)
        assert not current.correlation.supported_hypotheses
        assert current.correlation.inferences[0].confidence == 0
    rows = database.fetch_all("SELECT id FROM agent_events WHERE session_id=? AND event_type='correlation'",
                              (session["id"],))
    assert len(rows) == 3


def test_sparse_cpu_report_rejects_unsubstantiated_model_diagnosis(report_env, monkeypatch):
    database, store, session = report_env
    monkeypatch.setattr(report_writer_module, "load_default_model_config", lambda *a, **kw: {"id": 9})
    gateway = _Gateway(content={
        "summary": "Confirmed service hotspot", "root_cause": "Confirmed service hotspot",
        "confidence": 99, "inferences": ["Confirmed service hotspot"],
        "recommendations": ["Immediately restart all instances"], "next_actions": ["Run another CPU profile"],
    })
    _seed_idle_cpu_run(store, session)
    report = _writer(database, store, gateway).generate(session["id"], 1001)["report_json"]
    assert report["confidence"] == 0
    assert "39" in report["summary"]
    assert "Confirmed service hotspot" not in json.dumps(report)
    assert "Immediately restart" not in json.dumps(report)
    assert report["next_actions"]
    assert not report["root_causes"]


def test_next_actions_never_recollect_evidence_that_claim_not_observed_covers(report_env, monkeypatch):
    """D12: on a second real idle-pod run the v5 prompt produced an accurate summary and root_cause,
    but still listed "Obtain extended thread stack traces over time" in next_actions although
    thread_stacks was a claim_not_observed item (collected, no hotspot). Prompt wording is not a
    reliable guard across samples; the writer must drop such entries deterministically."""
    database, store, session = report_env
    monkeypatch.setattr(report_writer_module, "load_default_model_config", lambda user_id, database=None: {"id": 9})
    gateway = _Gateway(content={
        "summary": "No thread-level hotspot was identified in the collected evidence.",
        "root_cause": "The top CPU thread was a Kafka consumer at 0.25% CPU.",
        "confidence": 40,
        "inferences": ["The Kafka consumer thread is not a significant CPU consumer."],
        "recommendations": ["Inspect Kafka consumer lag for potential backpressure."],
        "next_actions": [
            "Collect detailed GC logs to assess pause duration and frequency.",
            "Obtain extended thread stack traces over time to detect transient high-CPU spikes.",
            "Run another CPU profile over a longer window.",
            "Analyze application logs during peak load periods.",
        ],
    })
    _seed_idle_cpu_run(store, session)

    result = _writer(database, store, gateway).generate(session["id"], 1001)

    unresolved = result["report_json"]["unresolved_items"]
    assert {item["code"] for item in unresolved} == {"claim_not_observed"}
    assert result["report_json"]["next_actions"] == [
        "Collect detailed GC logs to assess pause duration and frequency.",
        "Analyze application logs during peak load periods.",
    ]


@pytest.fixture
def report_env(tmp_path, monkeypatch):
    original_db_file = Config.DB_FILE
    Config.DB_FILE = str(tmp_path / "task10-reports.db")
    reset_db_singletons()
    database = Database()
    database.initialize()
    for user_id in (1001, 1002):
        database.execute(
            "INSERT INTO users (id, username, password_hash, role, status) VALUES (?, ?, ?, ?, ?)",
            (user_id, f"task10-user-{user_id}", "hash", "user", "active"),
        )
    for config_id in (7, 9):
        database.execute(
            """INSERT INTO model_configs
               (id, user_id, config_name, provider_key, base_url, model_name, api_key_ciphertext, options_json, is_default, is_enabled)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0, 1)""",
            (config_id, 1001, f"task10-config-{config_id}", "openai-compatible", "http://127.0.0.1", "test-model", "", "{}"),
        )
    monkeypatch.setattr(report_writer_module, "REPORT_ROOT", tmp_path / "reports")
    store = AgentSessionStore(database=database)
    session = store.create_session(1001, "diagnosis", _scope(), "CPU is high", session_id="session-1")
    plan = _plan(session["id"])
    store.append_event(
        session["id"],
        AgentEvent(
            "role_result",
            {"hypotheses": [{"hypothesis_id": "h1", "title": "CPU saturation", "confidence": 90}]},
            status="completed",
            role_key="jvm-role",
        ),
        user_id=1001,
    )
    store.append_event(
        session["id"],
        AgentEvent(
            "plan",
            {
                "plan": plan.to_dict(),
                "hypotheses": [{"hypothesis_id": "h1", "title": "CPU saturation", "required_evidence": ["metric_snapshot"]}],
            },
            status="completed",
        ),
        user_id=1001,
    )
    store.append_event(
        session["id"],
        AgentEvent(
            "evidence",
            {
                "plan_id": plan.plan_id,
                "run_id": "run-1",
                "status": "success",
                "evidence_items": [_evidence(session["id"], plan.plan_id).to_dict()],
            },
            status="completed",
            run_id="run-1",
            action_id="action-1",
            plan_step_id="step-1",
        ),
        user_id=1001,
    )
    store.append_event(
        session["id"],
        AgentEvent(
            "evidence",
            {
                "plan_id": "old-plan",
                "run_id": "run-stale",
                "status": "success",
                "evidence_items": [_evidence(session["id"], "old-plan", "ev-stale", "run-stale").to_dict()],
            },
            status="completed",
            run_id="run-stale",
            action_id="action-1",
            plan_step_id="step-1",
        ),
        user_id=1001,
    )
    yield database, store, session
    reset_db_singletons()
    Config.DB_FILE = original_db_file


def _appended_evidence_event(session, context, target_snapshot, sequence_no=999):
    foreign = _evidence(
        session["id"],
        context.plan.plan_id,
        evidence_id="ev-unbound-target",
        run_id="",
        target_snapshot=target_snapshot,
    )
    return {
        "type": "evidence",
        "sequence_no": sequence_no,
        "session_id": session["id"],
        "status": "completed",
        "action_id": foreign.action_id,
        "plan_step_id": foreign.plan_step_id,
        "payload": {"plan_id": context.plan.plan_id, "status": "success", "evidence_items": [foreign.to_dict()]},
    }


@pytest.mark.parametrize(
    "target_snapshot",
    [
        {"pod_name": "unbound-pod", "cluster_name": "other-cluster", "namespace": "orders", "service_name": "orders-api"},
        {"pod_name": "unbound-pod", "cluster_name": "prod", "namespace": "other-ns", "service_name": "orders-api"},
        {"pod_name": "unbound-pod", "cluster_name": "prod", "namespace": "orders", "service_name": "other-service"},
        {"scope_type": "pod", "pod_name": "unbound-pod", "cluster_name": "prod", "namespace": "orders"},
    ],
)
def test_report_context_rejects_evidence_target_outside_persisted_scope(report_env, target_snapshot):
    _, store, session = report_env
    loader = ReportContextLoader(session_store=store)
    context = loader.load(session["id"], 1001)
    assert context.evidence

    events = store.list_events(session["id"], user_id=1001)
    plan_event = next(event for event in reversed(events) if event["type"] == "plan")
    events.append(_appended_evidence_event(session, context, target_snapshot))

    with pytest.raises(ReportContextError, match="corrupt_evidence_scope"):
        load_evidence(events, plan_event, context.plan, session["id"], scope=DiagnosisScope.from_dict(session["scope"]))


def test_report_context_accepts_evidence_for_another_pod_of_the_same_service(report_env):
    _, store, session = report_env
    loader = ReportContextLoader(session_store=store)
    context = loader.load(session["id"], 1001)

    events = store.list_events(session["id"], user_id=1001)
    plan_event = next(event for event in reversed(events) if event["type"] == "plan")
    events.append(
        _appended_evidence_event(
            session,
            context,
            {"pod_name": "orders-2", "cluster_name": "prod", "namespace": "orders", "service_name": "orders-api"},
        )
    )

    loaded = load_evidence(events, plan_event, context.plan, session["id"], scope=DiagnosisScope.from_dict(session["scope"]))
    assert "ev-unbound-target" in [item.evidence_id for item in loaded]


def _writer(database, store, gateway=None):
    return ReportWriter(database=database, session_store=store, model_gateway=gateway)


@pytest.mark.parametrize("text", ["//srv/share/profile.txt", "/srv//share/profile.txt"])
def test_report_text_guards_reject_repeated_slash_paths(text):
    with pytest.raises(ReportDataCorruptError):
        _validate_narrative_text(text)
    with pytest.raises(ReportContextError):
        _safe_correlation_text(text)


def test_report_text_guards_allow_java_method_paths():
    text = "com/example/Hot.spinCpu"
    assert _contains_unsafe_model_text(text) is False
    assert _safe_correlation_text(text) == text


def test_not_generated_is_virtual_and_owner_filtered(report_env):
    database, store, session = report_env
    writer = _writer(database, store)

    assert writer.get_status(session["id"], 1001)["status"] == "not_generated"
    assert writer.list_reports(session["id"], 1001) == []
    assert writer.list_reports(session["id"], 1002) == []
    assert writer.get_status(session["id"], 1002)["status"] == "not_generated"


def test_first_generate_and_regenerate_allocate_preserving_versions(report_env, monkeypatch):
    database, store, session = report_env
    monkeypatch.setattr(report_writer_module, "load_default_model_config", lambda user_id, database=None: None)
    writer = _writer(database, store)

    first = writer.generate(session["id"], 1001)
    with pytest.raises(ReportConflictError):
        writer.generate(session["id"], 1001)
    second = writer.regenerate(session["id"], 1001)

    assert first["version"] == 1
    assert second["version"] == 2
    assert first["report_id"] != second["report_id"]
    assert writer.get_report(first["report_id"], 1001)["status"] == "generated"
    assert writer.get_status(session["id"], 1001)["report_id"] == second["report_id"]


@pytest.mark.parametrize("status", ["timeout", "unavailable", "partial"])
def test_report_context_retains_failed_evidence_as_explicit_non_success(report_env, status):
    database, store, session = report_env
    item = _evidence(session["id"], "plan-1", f"ev-{status}", f"run-{status}", status=status)
    store.append_event(
        session["id"],
        AgentEvent("evidence", {"plan_id": "plan-1", "run_id": item.run_id, "status": status, "evidence_items": [item.to_dict()]}, status=status, run_id=item.run_id, action_id=item.action_id, plan_step_id=item.plan_step_id),
        user_id=1001,
    )

    context = ReportContextLoader(session_store=store).load(session["id"], 1001)
    loaded = {entry.evidence_id: entry for entry in context.evidence}

    assert loaded[item.evidence_id].status == status
    assert loaded[item.evidence_id].status != "success"
    assert loaded[item.evidence_id].summary == item.summary


@pytest.mark.parametrize("change", ["external_analysis", "role_result", "correlation", "problem"])
def test_report_freshness_includes_every_authoritative_context_section(report_env, monkeypatch, change):
    database, store, session = report_env
    monkeypatch.setattr(report_writer_module, "load_default_model_config", lambda user_id, database=None: None)
    gateway = _Gateway(content={
        "summary": "Current measurements require review",
        "root_cause": "The cause remains uncertain",
        "confidence": 45,
        "inferences": [],
        "recommendations": ["Collect another bounded measurement"],
        "next_actions": ["Review the updated context"],
    })
    writer = _writer(database, store, gateway)
    first = writer.generate(session["id"], 1001)
    assert writer.is_current(session["id"], 1001, first) is True

    if change == "external_analysis":
        store.append_event(
            session["id"],
            AgentEvent("external_analysis", {
                "agent_source": "external_mcp",
                "agent_name": "external-analyzer",
                "summary": "External analyzer now implicates allocation pressure",
                "root_cause": "Allocation pressure",
                "hypotheses": [],
                "inferences": [],
                "recommendations": [],
                "supporting_evidence_ids": ["ev-1"],
                "unverified_evidence_ids": [],
                "requires_human_decision": True,
                "suggested_actions": [],
                "received_at": "2026-11-30T00:00:00+00:00",
            }, status="completed"),
            user_id=1001,
        )
    elif change == "role_result":
        store.append_event(
            session["id"],
            AgentEvent("role_result", {
                "hypotheses": [{"hypothesis_id": "h1", "title": "Changed role conclusion", "confidence": 35}],
            }, status="completed", role_key="jvm-role"),
            user_id=1001,
        )
        plan = _plan(session["id"])
        store.append_event(
            session["id"],
            AgentEvent("plan", {
                "plan": plan.to_dict(),
                "hypotheses": [{"hypothesis_id": "h1", "title": "CPU saturation", "required_evidence": ["metric_snapshot"]}],
            }, status="completed"),
            user_id=1001,
        )
        item = _evidence(session["id"], plan.plan_id)
        store.append_event(
            session["id"],
            AgentEvent("evidence", {
                "plan_id": plan.plan_id, "run_id": item.run_id,
                "status": "success", "evidence_items": [item.to_dict()],
            }, status="completed", run_id=item.run_id, action_id=item.action_id, plan_step_id=item.plan_step_id),
            user_id=1001,
        )
    elif change == "correlation":
        row = database.fetch_one("SELECT payload_json FROM agent_events WHERE session_id = ? AND event_type = 'correlation' ORDER BY sequence_no DESC LIMIT 1", (session["id"],))
        payload = json.loads(row["payload_json"])
        assert payload["inferences"]
        payload["inferences"][0]["text"] = "CPU pressure remains the leading explanation"
        payload["inferences"][0]["confidence"] = 71
        store.append_event(session["id"], AgentEvent("correlation", payload, status=payload["status"]), user_id=1001)
    else:
        store.update_session(session["id"], 1001, problem="CPU is high after the traffic change")

    assert writer.is_current(session["id"], 1001, first) is False
    second = writer.regenerate(session["id"], 1001)
    assert second["version"] == 2
    assert writer.is_current(session["id"], 1001, second) is True


def test_unchanged_authoritative_context_does_not_allocate_duplicate_report(report_env, monkeypatch):
    database, store, session = report_env
    monkeypatch.setattr(report_writer_module, "load_default_model_config", lambda user_id, database=None: None)
    writer = _writer(database, store)
    first = writer.generate(session["id"], 1001)
    store.append_event(session["id"], AgentEvent("report_generation_start", {"attempt": 99}, status="running"), user_id=1001)

    assert writer.is_current(session["id"], 1001, first) is True
    assert writer.is_current(session["id"], 1001, first) is True
    assert [item["version"] for item in writer.list_reports(session["id"], 1001)] == [1]


def test_report_freshness_tracks_current_plan_evidence_without_extra_versions(report_env, monkeypatch):
    database, store, session = report_env
    monkeypatch.setattr(report_writer_module, "load_default_model_config", lambda user_id, database=None: None)
    writer = _writer(database, store)

    first = writer.generate(session["id"], 1001)
    assert writer.is_current(session["id"], 1001, first) is True

    store.append_event(
        session["id"],
        AgentEvent(
            "evidence",
            {
                "plan_id": "plan-1",
                "run_id": "run-2",
                "status": "success",
                "evidence_items": [_evidence(session["id"], "plan-1", "ev-2", "run-2").to_dict()],
            },
            status="completed",
            run_id="run-2",
            action_id="action-1",
            plan_step_id="step-1",
        ),
        user_id=1001,
    )

    assert writer.is_current(session["id"], 1001, first) is False
    second = writer.regenerate(session["id"], 1001)
    assert second["version"] == 2
    assert second["report_json"]["evidence_ids"] == ["ev-1", "ev-2"]
    assert writer.is_current(session["id"], 1001, second) is True
    assert writer.is_current(session["id"], 1001, second) is True
    assert [item["version"] for item in writer.list_reports(session["id"], 1001)] == [1, 2]

    store.append_event(
        session["id"],
        AgentEvent(
            "plan",
            {"plan": _plan(session["id"], plan_id="plan-2").to_dict()},
            status="completed",
        ),
        user_id=1001,
    )
    assert writer.is_current(session["id"], 1001, second) is False


def test_report_freshness_rejects_tampered_correlation_evidence_anchor(report_env, monkeypatch):
    database, store, session = report_env
    monkeypatch.setattr(report_writer_module, "load_default_model_config", lambda user_id, database=None: None)
    writer = _writer(database, store)
    report = writer.generate(session["id"], 1001)
    row = database.fetch_one(
        "SELECT id, payload_json FROM agent_events WHERE session_id = ? AND event_type = 'correlation'",
        (session["id"],),
    )
    payload = json.loads(row["payload_json"])
    payload["evidence_ids"] = ["ev-tampered"]
    database.execute(
        "UPDATE agent_events SET payload_json = ? WHERE id = ?",
        (json.dumps(payload), row["id"]),
    )

    with pytest.raises(ReportGenerationError, match="freshness check failed"):
        writer.is_current(session["id"], 1001, report)


def test_generating_is_observable_before_success_and_failed_versions_remain_traceable(report_env, monkeypatch):
    database, store, session = report_env
    monkeypatch.setattr(report_writer_module, "load_default_model_config", lambda user_id, database=None: {"id": 7})
    observed = []
    gateway = _Gateway(callback=lambda: observed.append(database.fetch_all("SELECT version, status FROM diagnosis_reports ORDER BY version")))
    writer = _writer(database, store, gateway)

    generated = writer.generate(session["id"], 1001)
    assert observed == [[{"version": 1, "status": "generating"}]]
    assert generated["status"] == "generated"

    failing = _Gateway(error=RuntimeError("provider secret should be hidden"))
    writer = _writer(database, store, failing)
    with pytest.raises(ReportGenerationError):
        writer.regenerate(session["id"], 1001)
    rows = database.fetch_all("SELECT version, status, error_message FROM diagnosis_reports ORDER BY version")
    assert [(row["version"], row["status"]) for row in rows] == [(1, "generated"), (2, "failed")]
    assert rows[-1]["error_message"] == "report generation failed"


def test_stale_generating_report_is_failed_before_recovery_version(report_env, monkeypatch):
    database, store, session = report_env
    monkeypatch.setattr(report_writer_module, "load_default_model_config", lambda user_id, database=None: None)
    stale_created_at = (datetime.now(timezone.utc) - timedelta(minutes=10)).isoformat()
    database.execute(
        """INSERT INTO diagnosis_reports
           (id, session_id, version, status, evidence_refs_json, prompt_revision, created_at)
           VALUES (?, ?, ?, 'generating', '[]', ?, ?)""",
        ("stale-report", session["id"], 1, "test", stale_created_at),
    )

    recovered = _writer(database, store).recover_stale_generation(
        session["id"],
        1001,
        stale_after_seconds=1,
    )

    rows = database.fetch_all(
        "SELECT version, status, error_message FROM diagnosis_reports ORDER BY version"
    )
    assert recovered["version"] == 2
    assert [(row["version"], row["status"]) for row in rows] == [
        (1, "failed"),
        (2, "generated"),
    ]
    assert rows[0]["error_message"] == "stale report generation recovered"


def test_concurrent_regeneration_allocates_unique_sequential_versions(report_env, monkeypatch):
    database, store, session = report_env
    monkeypatch.setattr(report_writer_module, "load_default_model_config", lambda user_id, database=None: None)
    writer = _writer(database, store)
    writer.generate(session["id"], 1001)

    def regenerate():
        return writer.regenerate(session["id"], 1001)["version"]

    with ThreadPoolExecutor(max_workers=2) as pool:
        versions = sorted(pool.map(lambda _: regenerate(), range(2)))
    assert versions == [2, 3]
    assert [row["version"] for row in database.fetch_all("SELECT version FROM diagnosis_reports ORDER BY version")] == [1, 2, 3]


def test_model_output_cannot_replace_server_facts_or_evidence_refs(report_env, monkeypatch):
    database, store, session = report_env
    monkeypatch.setattr(report_writer_module, "load_default_model_config", lambda user_id, database=None: {"id": 9})
    gateway = _Gateway()
    report = _writer(database, store, gateway).generate(session["id"], 1001)

    facts = report["report_json"]["facts"]
    refs = report["report_json"]["evidence_refs"]
    assert report["report_json"]["participating_roles"] == [
        {"role_key": "jvm-role", "status": "completed"}
    ]
    assert "participating_experts" not in report["report_json"]
    assert facts
    assert all("ev-1" in item["evidence_ids"] for item in facts)
    assert refs == [{
        "evidence_id": "ev-1",
        "evidence_type": "metric_snapshot",
        "run_id": "run-1",
        "artifact_id": "",
        "external_ref": "",
        "source": "kubelet",
        "source_ref": "metric:ev-1",
        "status": "success",
    }]
    assert "attributes" not in json.dumps(refs)


def test_unsafe_model_output_fails_the_new_version(monkeypatch, report_env):
    database, store, session = report_env
    monkeypatch.setattr(report_writer_module, "load_default_model_config", lambda user_id, database=None: {"id": 9})
    gateway = _Gateway(content={
        "summary": "leak secret-token",
        "root_cause": "unsafe",
        "confidence": 90,
        "inferences": [],
        "recommendations": [],
        "next_actions": [],
    })
    with pytest.raises(ReportGenerationError):
        _writer(database, store, gateway).generate(session["id"], 1001)
    row = database.fetch_one("SELECT status FROM diagnosis_reports WHERE version = 1")
    assert row["status"] == "failed"


def test_current_plan_only_evidence_and_corrupt_payload_fail_closed(report_env, monkeypatch):
    database, store, session = report_env
    monkeypatch.setattr(report_writer_module, "load_default_model_config", lambda user_id, database=None: None)
    report = _writer(database, store).generate(session["id"], 1001)
    assert report["report_json"]["evidence_run_ids"] == ["run-1"]
    assert "run-stale" not in json.dumps(report)

    store.append_event(
        session["id"],
        AgentEvent(
            "evidence",
            {
                "plan_id": "plan-1",
                "run_id": "run-1",
                "status": "success",
                "evidence_items": [_evidence(session["id"], "plan-1", "ev-mismatch").to_dict()],
            },
            status="completed",
            run_id="run-1",
            action_id="not-a-plan-action",
        ),
        user_id=1001,
    )
    database.execute(
        "UPDATE agent_events SET payload_json = ? WHERE event_type = 'evidence' AND payload_json LIKE '%ev-1%'",
        ("not-json",),
    )
    with pytest.raises(ReportGenerationError):
        _writer(database, store).regenerate(session["id"], 1001)


def test_markdown_is_confined_atomic_and_redacted(report_env, monkeypatch):
    database, store, session = report_env
    monkeypatch.setattr(report_writer_module, "load_default_model_config", lambda user_id, database=None: None)
    report = _writer(database, store).generate(session["id"], 1001)
    path = report_writer_module.REPORT_ROOT / "session-1" / "{}.md".format(report["report_id"])
    assert path.resolve().is_relative_to(report_writer_module.REPORT_ROOT.resolve())
    assert path.exists()
    content = path.read_text(encoding="utf-8")
    assert all(marker not in content.lower() for marker in ("stdout", "stderr", "prompt", "token", "secret"))
    assert "Facts" in content
    assert "Evidence references" in content
    assert "run-1" in content


def test_corrupt_json_is_handled_without_leaking_internal_data(report_env):
    database, store, session = report_env
    database.execute(
        "INSERT INTO diagnosis_reports (id, session_id, version, status, report_json) VALUES (?, ?, ?, ?, ?)",
        ("bad-report", session["id"], 1, "generated", "not-json"),
    )
    writer = _writer(database, store)
    listed = writer.list_reports(session["id"], 1001)
    assert listed[0]["corrupt"] is True
    with pytest.raises(ReportDataCorruptError):
        writer.get_report("bad-report", 1001)


def test_case_promotion_is_draft_idempotent_and_matches_unique_runs(report_env, monkeypatch):
    database, store, session = report_env
    monkeypatch.setattr(report_writer_module, "load_default_model_config", lambda user_id, database=None: None)
    writer = _writer(database, store)
    report = writer.generate(session["id"], 1001)
    promoter = CasePromoter(database=database, report_writer=writer)

    first = promoter.promote(report["report_id"], 1001)
    second = promoter.promote(report["report_id"], 1001)
    case = database.fetch_one(
        """SELECT status, symptoms, scope_type, scope_key, scope_json, source_session_id, source_report_id,
                  evidence_run_ids_json, applicability
           FROM diagnosis_cases WHERE id = ?""",
        (first["case_id"],),
    )
    matches = database.fetch_all(
        """SELECT session_id, report_id, match_reason_json, status
           FROM case_matches WHERE case_id = ?""",
        (first["case_id"],),
    )

    assert first["case_id"] == second["case_id"]
    assert case["status"] == "draft"
    assert json.loads(case["symptoms"])["report_id"] == report["report_id"]
    assert case["scope_type"] == "service"
    assert case["scope_key"] == _scope().stable_key()
    assert json.loads(case["scope_json"])["service_name"] == "orders-api"
    assert case["source_session_id"] == session["id"]
    assert case["source_report_id"] == report["report_id"]
    assert json.loads(case["evidence_run_ids_json"]) == ["run-1"]
    assert case["applicability"] == "scope_only"
    assert len(matches) == 1
    assert matches[0]["session_id"] == session["id"]
    assert matches[0]["report_id"] == report["report_id"]
    assert matches[0]["status"] == "matched"
    assert json.loads(matches[0]["match_reason_json"]) == {"evidence_ids": ["ev-1"], "run_id": "run-1"}


def test_case_promotion_requires_evidence_and_real_run_ids(report_env, monkeypatch):
    database, store, session = report_env
    monkeypatch.setattr(report_writer_module, "load_default_model_config", lambda user_id, database=None: None)
    writer = _writer(database, store)
    report = writer.generate(session["id"], 1001)
    payload = dict(report["report_json"])
    payload["evidence_refs"] = []
    payload["evidence_ids"] = []
    payload["evidence_run_ids"] = []
    database.execute("UPDATE diagnosis_reports SET report_json = ?, evidence_refs_json = '[]' WHERE id = ?", (json.dumps(payload), report["report_id"]))
    with pytest.raises(CasePromotionError):
        CasePromoter(database=database, report_writer=writer).promote(report["report_id"], 1001)


def test_holmes_feedback_regenerates_report_as_attributed_inference(report_env, monkeypatch):
    database, store, session = report_env
    monkeypatch.setattr(report_writer_module, "load_default_model_config", lambda user_id, database=None: None)
    writer = _writer(database, store)
    first = writer.generate(session["id"], 1001)

    result = EvidenceHub(database=database, session_store=store).ingest_analysis_feedback(
        session["id"],
        1001,
        {
            "agent_name": "HolmesGPT",
            "root_cause": "Allocation pressure is the likely cause of the CPU increase",
            "supporting_evidence_ids": ["ev-1", "ev-fabricated"],
        },
        agent_source="external_mcp",
    )

    assert result["report_status"] == "generated"
    assert result["report_version"] == 2
    second = writer.get_report(result["report_id"], 1001)
    assert second["version"] == 2
    assert second["report_json"]["facts"] == first["report_json"]["facts"]
    assert second["report_json"]["correlation_inferences"] == first["report_json"]["correlation_inferences"]
    assert any(
        "external_mcp:HolmesGPT" in item and "Allocation pressure" in item
        for item in second["report_json"]["inferences"]
    )
    assert "ev-fabricated" not in json.dumps(second)
    assert "ev-1" in json.dumps(second["report_json"]["inferences"])


def test_uncited_holmes_feedback_stays_unresolved_and_does_not_create_a_fact(report_env, monkeypatch):
    database, store, session = report_env
    monkeypatch.setattr(report_writer_module, "load_default_model_config", lambda user_id, database=None: None)
    writer = _writer(database, store)
    first = writer.generate(session["id"], 1001)

    result = EvidenceHub(database=database, session_store=store).ingest_analysis_feedback(
        session["id"],
        1001,
        {"agent_name": "HolmesGPT", "root_cause": "An uncited conclusion needs verification"},
    )

    second = writer.get_report(result["report_id"], 1001)
    assert second["report_json"]["facts"] == first["report_json"]["facts"]
    assert "An uncited conclusion" not in json.dumps(second["report_json"]["inferences"])
    assert any(item["code"] == "external_analysis_unverified" for item in second["report_json"]["unresolved_items"])


def test_feedback_refreshes_a_v1_report_without_marking_it_corrupt(report_env, monkeypatch):
    """A report written by the current prompt revision stays readable; a report written by a
    different revision fails closed (prompt changed => interpretation cannot be trusted as-is)."""
    database, store, session = report_env
    monkeypatch.setattr(report_writer_module, "load_default_model_config", lambda user_id, database=None: None)
    writer = _writer(database, store)
    first = writer.generate(session["id"], 1001)
    assert first["report_json"]["prompt_revision"] == report_writer_module.PROMPT_REVISION
    payload = dict(first["report_json"], prompt_revision="task-10-v0-stale")
    database.execute("UPDATE diagnosis_reports SET report_json = ? WHERE id = ?", (json.dumps(payload), first["report_id"]))

    with pytest.raises(ReportDataCorruptError):
        writer.get_report(first["report_id"], 1001)
    database.execute("UPDATE diagnosis_reports SET report_json = ? WHERE id = ?", (json.dumps(first["report_json"]), first["report_id"]))
    result = EvidenceHub(database=database, session_store=store).ingest_analysis_feedback(
        session["id"], 1001, {"root_cause": "A compatible follow-up conclusion", "supporting_evidence_ids": ["ev-1"]}
    )
    assert result["report_status"] == "generated"
    assert result["report_version"] == 2


def test_feedback_during_report_generation_allocates_a_follow_up_version(report_env, monkeypatch):
    database, store, session = report_env
    monkeypatch.setattr(report_writer_module, "load_default_model_config", lambda user_id, database=None: None)
    writer = _writer(database, store)
    writer.generate(session["id"], 1001)
    database.execute(
        "INSERT INTO diagnosis_reports (id, session_id, version, status, evidence_refs_json, prompt_revision) VALUES (?, ?, ?, 'generating', '[]', ?)",
        ("in-progress-report", session["id"], 2, report_writer_module.PROMPT_REVISION),
    )

    result = EvidenceHub(database=database, session_store=store).ingest_analysis_feedback(
        session["id"], 1001, {"root_cause": "Feedback arrived during generation", "supporting_evidence_ids": ["ev-1"]}
    )

    assert result["report_status"] == "generated"
    assert result["report_version"] == 3
    assert any("Feedback arrived during generation" in item for item in writer.get_report(result["report_id"], 1001)["report_json"]["inferences"])


def test_long_accepted_feedback_is_bounded_in_the_report(report_env, monkeypatch):
    database, store, session = report_env
    monkeypatch.setattr(report_writer_module, "load_default_model_config", lambda user_id, database=None: None)
    writer = _writer(database, store)
    writer.generate(session["id"], 1001)

    result = EvidenceHub(database=database, session_store=store).ingest_analysis_feedback(
        session["id"], 1001, {"root_cause": "x" * 900, "supporting_evidence_ids": ["ev-1"]}
    )

    assert result["report_status"] == "generated"
    external = next(item for item in writer.get_report(result["report_id"], 1001)["report_json"]["inferences"] if "external_mcp" in item)
    assert len(external) <= 600


def test_feedback_normalizes_duplicate_ids_and_blank_agent_name(report_env, monkeypatch):
    database, store, session = report_env
    monkeypatch.setattr(report_writer_module, "load_default_model_config", lambda user_id, database=None: None)
    writer = _writer(database, store)
    writer.generate(session["id"], 1001)

    result = EvidenceHub(database=database, session_store=store).ingest_analysis_feedback(
        session["id"], 1001,
        {"agent_name": "  ", "root_cause": "Normalized feedback", "supporting_evidence_ids": ["ev-1", "ev-1"]},
    )

    assert result["verified_evidence_ids"] == ["ev-1"]
    assert result["report_status"] == "generated"
    assert any("external_mcp" in item and "Normalized feedback" in item for item in writer.get_report(result["report_id"], 1001)["report_json"]["inferences"])


def test_stale_plan_citation_is_not_used_as_a_report_anchor(report_env, monkeypatch):
    database, store, session = report_env
    monkeypatch.setattr(report_writer_module, "load_default_model_config", lambda user_id, database=None: None)
    writer = _writer(database, store)
    writer.generate(session["id"], 1001)

    result = EvidenceHub(database=database, session_store=store).ingest_analysis_feedback(
        session["id"], 1001, {"root_cause": "Stale conclusion", "supporting_evidence_ids": ["ev-stale"]}
    )

    second = writer.get_report(result["report_id"], 1001)
    assert result["verified_evidence_ids"] == ["ev-stale"]
    assert "ev-stale" not in json.dumps(second)
    assert "Stale conclusion" not in json.dumps(second["report_json"]["inferences"])
    assert any(item["code"] == "external_analysis_unverified" for item in second["report_json"]["unresolved_items"])


def test_feedback_before_report_generation_does_not_create_a_partial_report(report_env, monkeypatch):
    database, store, session = report_env
    monkeypatch.setattr(report_writer_module, "load_default_model_config", lambda user_id, database=None: None)

    result = EvidenceHub(database=database, session_store=store).ingest_analysis_feedback(
        session["id"], 1001, {"root_cause": "Early feedback", "supporting_evidence_ids": ["ev-1"]}
    )

    assert result["report_status"] == "not_generated"
    assert database.fetch_one("SELECT COUNT(*) AS count FROM diagnosis_reports")["count"] == 0
    report = _writer(database, store).generate(session["id"], 1001)
    assert any("Early feedback" in item for item in report["report_json"]["inferences"])


def test_feedback_regeneration_failure_keeps_feedback_and_redacts_provider_error(report_env, monkeypatch):
    database, store, session = report_env
    monkeypatch.setattr(report_writer_module, "load_default_model_config", lambda user_id, database=None: None)
    writer = _writer(database, store)
    first = writer.generate(session["id"], 1001)
    sensitive_error = "provider rejected key sk-live-secret at 10.20.30.40"

    def fail_regenerate(*args, **kwargs):
        raise ReportGenerationError(sensitive_error)

    monkeypatch.setattr(ReportWriter, "regenerate", fail_regenerate)
    result = EvidenceHub(database=database, session_store=store).ingest_analysis_feedback(
        session["id"], 1001,
        {"root_cause": "Persisted despite refresh failure", "supporting_evidence_ids": ["ev-1"]},
    )

    assert result["ok"] is True
    assert result["report_id"] == first["report_id"]
    assert result["report_version"] == 1
    assert result["report_status"] == "generated"
    assert sensitive_error not in json.dumps(result)
    assert any(
        event["type"] == "external_analysis"
        and event["payload"]["root_cause"] == "Persisted despite refresh failure"
        for event in store.list_events(session["id"], user_id=1001)
    )


def test_feedback_beyond_inference_capacity_is_explicitly_marked(report_env, monkeypatch):
    database, store, session = report_env
    monkeypatch.setattr(report_writer_module, "load_default_model_config", lambda user_id, database=None: None)
    writer = _writer(database, store)
    first = writer.generate(session["id"], 1001)
    original_regenerate = ReportWriter.regenerate

    def skip_refresh(*args, **kwargs):
        return {"report_id": first["report_id"], "version": 1, "status": "generated"}

    monkeypatch.setattr(ReportWriter, "regenerate", skip_refresh)
    hub = EvidenceHub(database=database, session_store=store)
    for index in range(21):
        result = hub.ingest_analysis_feedback(
            session["id"], 1001,
            {
                "agent_name": f"Holmes-{index}",
                "root_cause": f"External conclusion {index}",
                "supporting_evidence_ids": ["ev-1"],
            },
        )
        assert result["ok"] is True
    monkeypatch.setattr(ReportWriter, "regenerate", original_regenerate)

    report = writer.regenerate(session["id"], 1001)
    external = [item for item in report["report_json"]["inferences"] if "external_mcp:Holmes-" in item]
    assert 0 < len(external) < 21
    assert any(
        item["code"] == "external_analysis_projection_limit" and item["field"].startswith("count=")
        for item in report["report_json"]["unresolved_items"]
    )


def test_single_external_analysis_does_not_silently_drop_eleventh_inference():
    context = SimpleNamespace(external_analyses=({
        "agent_source": "external_mcp",
        "agent_name": "HolmesGPT",
        "supporting_evidence_ids": ["ev-1"],
        "inferences": [f"Conclusion {index}" for index in range(11)],
    },))

    inferences, unresolved = _external_report_sections(context, {"ev-1"})

    assert len(inferences) == 11
    assert "Conclusion 10" in inferences[-1]
    assert unresolved == []


def test_external_support_labels_do_not_truncate_evidence_ids():
    first_id = "ev-" + "a" * 147
    second_id = "ev-" + "b" * 147
    context = SimpleNamespace(external_analyses=({
        "agent_source": "external_mcp",
        "agent_name": "HolmesGPT",
        "supporting_evidence_ids": [first_id, second_id],
        "inferences": ["Conclusion"],
    },))

    inferences, unresolved = _external_report_sections(context, {first_id, second_id})

    assert len(inferences) == 1
    assert first_id in inferences[0]
    assert second_id not in inferences[0]
    assert "+1 more" in inferences[0]
    assert "ev-bbb" not in inferences[0]
    assert unresolved == []


def test_deterministic_inference_overflow_is_explicitly_marked(report_env, monkeypatch):
    database, store, session = report_env
    monkeypatch.setattr(report_writer_module, "load_default_model_config", lambda user_id, database=None: None)
    writer = _writer(database, store)
    first = writer.generate(session["id"], 1001)
    monkeypatch.setattr(
        report_writer_module.DeterministicDiagnosisReporter,
        "build_evidence_sections",
        lambda self, correlation, scope: {
            "summary": "summary",
            "root_cause": "root cause",
            "confidence": 70,
            "inferences": [f"Deterministic conclusion {index}" for index in range(20)],
            "recommendations": [],
            "next_actions": [],
        },
    )
    original_regenerate = ReportWriter.regenerate
    monkeypatch.setattr(
        ReportWriter,
        "regenerate",
        lambda *args, **kwargs: {"report_id": first["report_id"], "version": 1, "status": "generated"},
    )
    EvidenceHub(database=database, session_store=store).ingest_analysis_feedback(
        session["id"], 1001,
        {"agent_name": "HolmesGPT", "root_cause": "External conclusion", "supporting_evidence_ids": ["ev-1"]},
    )
    monkeypatch.setattr(ReportWriter, "regenerate", original_regenerate)

    report = writer.regenerate(session["id"], 1001)

    assert len(report["report_json"]["inferences"]) == 20
    assert sum("external_mcp:HolmesGPT" in item for item in report["report_json"]["inferences"]) == 1
    assert sum("Deterministic conclusion" in item for item in report["report_json"]["inferences"]) == 19
    assert any(
        item["code"] == "report_inference_projection_limit" and item["field"] == "count=1"
        for item in report["report_json"]["unresolved_items"]
    )


def test_unresolved_cpu_frame_cannot_be_promoted_to_model_root_cause(report_env, monkeypatch):
    database, store, session = report_env
    monkeypatch.setattr(report_writer_module, "load_default_model_config", lambda *a, **kw: {"id": 9})
    gateway = _Gateway(content={
        "summary": "Confirmed service hotspot", "root_cause": "Confirmed service hotspot",
        "confidence": 99, "inferences": ["Confirmed service hotspot"],
        "recommendations": ["Immediately restart all instances"], "next_actions": ["Run another CPU profile"],
    })
    _seed_idle_cpu_run(store, session, {"headline_top_self_percent": 80.0,
                                        "headline_top_self_method": "[unknown_Java]",
                                        "headline_total_samples": 100, "headline_unresolved_percent": 80.0})
    report = _writer(database, store, gateway).generate(session["id"], 1001)["report_json"]
    assert report["confidence"] == 0
    assert "未解析" in report["summary"]
    assert "Confirmed service hotspot" not in json.dumps(report)
    assert "Immediately restart" not in json.dumps(report)
    assert not report["root_causes"] and not report["supported_hypotheses"]
    assert any(item.get("field") == "headline_top_self_method" for item in report["unresolved_items"])
    request = json.loads(gateway.requests[0].messages[1]["content"])
    assert any("unresolved" in explanation and "symbol" in explanation
               for explanation in request["unresolved_explanations"])


def test_unresolved_profile_revalidates_cached_support_without_duplicate_events(report_env):
    database, store, session = report_env
    _seed_idle_cpu_run(store, session, {"headline_top_self_percent": 80.0,
                                        "headline_top_self_method": "[unknown_Java]",
                                        "headline_total_samples": 100})
    loader = ReportContextLoader(session_store=store)
    context = loader.load(session["id"], 1001)
    payload = {"plan_id": context.plan.plan_id, **context.correlation.to_dict()}
    payload["unresolved_items"] = [item for item in payload["unresolved_items"]
                                   if item.get("required_evidence") != ["cpu_profile"]]
    payload["supported_hypotheses"] = ["business_thread_hotspot"]
    inference = payload["inferences"][0]
    inference["supporting_evidence_ids"] = ["ev-4"]
    inference["confidence"] = 95
    store.append_event(session["id"], AgentEvent("correlation", payload, status=payload["status"]), user_id=1001)
    for _ in range(2):
        current = loader.load(session["id"], 1001)
        assert not current.correlation.supported_hypotheses
        assert current.correlation.inferences[0].confidence == 0
    rows = database.fetch_all("SELECT id FROM agent_events WHERE session_id=? AND event_type='correlation'",
                              (session["id"],))
    assert len(rows) == 3


def test_rounded_cpu_threshold_cannot_produce_model_root_cause(report_env, monkeypatch):
    database, store, session = report_env
    monkeypatch.setattr(report_writer_module, "load_default_model_config", lambda *a, **kw: {"id": 9})
    gateway = _Gateway(content={
        "summary": "Confirmed service hotspot", "root_cause": "Confirmed service hotspot",
        "confidence": 99, "inferences": ["Confirmed service hotspot"],
        "recommendations": ["Immediately restart all instances"], "next_actions": ["Run another CPU profile"],
    })
    _seed_idle_cpu_run(store, session, {"headline_top_self_percent": 20.0,
                                        "headline_top_self_method": "app.Work.run",
                                        "headline_total_samples": 100000, "headline_top_self_samples": 19999})
    report = _writer(database, store, gateway).generate(session["id"], 1001)["report_json"]
    assert report["confidence"] == 0 and "原始样本数" in report["summary"]
    assert "Confirmed service hotspot" not in json.dumps(report)
    assert not report["root_causes"] and not report["supported_hypotheses"]
    assert any(item.get("field") == "headline_top_self_samples" for item in report["unresolved_items"])


def test_legacy_ambiguous_hotspot_boundary_revalidates_cached_correlation(report_env):
    database, store, session = report_env
    _seed_idle_cpu_run(store, session, {"headline_top_self_percent": 20.0,
                                        "headline_top_self_method": "app.Work.run",
                                        "headline_total_samples": 100000})
    loader = ReportContextLoader(session_store=store)
    context = loader.load(session["id"], 1001)
    payload = {"plan_id": context.plan.plan_id, **context.correlation.to_dict()}
    payload["unresolved_items"] = [item for item in payload["unresolved_items"]
                                   if item.get("required_evidence") != ["cpu_profile"]]
    payload["supported_hypotheses"] = ["business_thread_hotspot"]
    inference = payload["inferences"][0]
    inference["supporting_evidence_ids"] = ["ev-4"]
    inference["confidence"] = 95
    store.append_event(session["id"], AgentEvent("correlation", payload, status=payload["status"]), user_id=1001)
    for _ in range(2):
        current = loader.load(session["id"], 1001)
        assert not current.correlation.supported_hypotheses
        assert current.correlation.inferences[0].confidence == 0
    rows = database.fetch_all("SELECT id FROM agent_events WHERE session_id=? AND event_type='correlation'",
                              (session["id"],))
    assert len(rows) == 3
