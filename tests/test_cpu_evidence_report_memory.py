from types import SimpleNamespace

import pytest

from services.agent_harness import contracts
from services.agent_harness.contracts import (
    CorrelationResult,
    CorrelationStatement,
    DiagnosisPlan,
    DiagnosisScope,
    Evidence,
    PlanStep,
)
from services.agent_harness.evidence_collector import EvidenceCollector
from services.agent_harness.correlation_analyzer import CorrelationAnalyzer
from services.agent_harness.report_context import ReportContextError, load_evidence
from services.agent_harness.report_writer import ReportGenerationError, ReportWriter


CPU_STEP_TYPES = {
    "cpu.jvm_overview": "jvm_overview",
    "cpu.thread_top": "top_cpu_threads",
    "cpu.thread_stack": "thread_stacks",
    "cpu.jvm_info": "gc_summary",
    "cpu.profiler": "cpu_profile",
}
_USE_EVIDENCE_STATUS = object()


def _scope(service_name="orders-api"):
    return DiagnosisScope(
        scope_type="service",
        cluster_name="prod",
        namespace="orders",
        service_name=service_name,
        runtime_target={"status": "resolved", "pod_name": "orders-1", "cluster_name": "prod", "namespace": "orders", "service_name": service_name},
    )


def _cpu_plan(session_id="session-1"):
    steps = []
    for index, (plan_step_id, evidence_type) in enumerate(CPU_STEP_TYPES.items(), 1):
        steps.append(
            PlanStep(
                action_id=f"action-{index}",
                plan_step_id=plan_step_id,
                hypothesis_id="business_thread_hotspot",
                role_key="cpu-performance-role",
                execution_source="mcp_tool",
                source_id=f"mcp:{index}",
                evidence_expectation=(evidence_type,),
                risk_level="medium" if plan_step_id == "cpu.profiler" else "low",
                requires_confirmation=plan_step_id == "cpu.profiler",
                display={"name": plan_step_id},
            )
        )
    return DiagnosisPlan(
        plan_id="plan-cpu",
        session_id=session_id,
        scope_key=_scope().stable_key(),
        status="active",
        steps=steps,
    )


def _collector_action(plan_step_id, evidence_type, **overrides):
    index = list(CPU_STEP_TYPES).index(plan_step_id) + 1 if plan_step_id in CPU_STEP_TYPES else 99
    action = {
        "session_id": "session-1",
        "plan_id": "plan-cpu",
        "action_id": f"action-{index}",
        "plan_step_id": plan_step_id,
        "hypothesis_id": "business_thread_hotspot",
        "role_key": "cpu-performance-role",
        "execution_source": "mcp_tool",
        "source_name": "misleading-source-name",
        "evidence_expectation": [evidence_type],
        "target": _scope().to_dict(),
        "user_id": 7,
    }
    action.update(overrides)
    return action


def _run(status="success", **overrides):
    run = {
        "id": "run-cpu",
        "user_id": 7,
        "task_id": 42,
        "status": status,
        "started_at": "2026-07-25T02:00:00Z",
        "finished_at": "2026-07-25T02:00:02Z",
        "duration_ms": 2000,
        "exit_code": 0 if status == "success" else 1,
        "log_path": "data/task_runs/run-cpu/run.log",
        "result_json": {
            "summary": "CPU evidence collection completed",
            "artifacts": [
                {
                    "id": "profile-1",
                    "name": "cpu-profile.html",
                    "type": "profiler",
                    "size": 12,
                }
            ],
        },
    }
    run.update(overrides)
    return run


@pytest.mark.parametrize("plan_step_id,evidence_type", CPU_STEP_TYPES.items())
def test_cpu_task_run_uses_fixed_step_mapping_without_source_name_guessing(plan_step_id, evidence_type):
    assert contracts.CPU_EVIDENCE_TYPES == frozenset(CPU_STEP_TYPES.values())

    items = EvidenceCollector(owner_id=7).from_task_run(
        _run(),
        _collector_action(plan_step_id, evidence_type),
        _scope(),
    )

    assert [item.evidence_type for item in items] == [evidence_type]
    assert items[0].run_id == "run-cpu"
    assert items[0].status == "success"
    serialized = str(items[0].to_dict()).lower()
    assert all(marker not in serialized for marker in ("stdout", "stderr", "connection", "token", "secret"))


def test_cpu_task_run_rejects_unknown_conflicting_or_cancelled_mapping():
    collector = EvidenceCollector(owner_id=7)
    with pytest.raises(ValueError, match="CPU|cpu|mapping|step"):
        collector.from_task_run(
            _run(),
            _collector_action("cpu.unknown", "jvm_overview"),
            _scope(),
        )
    with pytest.raises(ValueError, match="CPU|cpu|mapping|expectation|conflict"):
        collector.from_task_run(
            _run(),
            _collector_action("cpu.jvm_overview", "gc_summary"),
            _scope(),
        )
    with pytest.raises(ValueError, match="status|cancel"):
        collector.from_task_run(
            _run(status="cancelled"),
            _collector_action("cpu.jvm_overview", "jvm_overview"),
            _scope(),
        )
    failed = collector.from_task_run(
        _run(status="failed", result_json={"summary": "CPU collection failed explicitly"}),
        _collector_action("cpu.jvm_overview", "jvm_overview"),
        _scope(),
    )
    assert [item.status for item in failed] == ["failed"]
    assert [item.evidence_type for item in failed] == ["jvm_overview"]


def _context_plan():
    return DiagnosisPlan(
        plan_id="plan-cpu",
        session_id="session-1",
        scope_key=_scope().stable_key(),
        status="active",
        steps=[
            PlanStep(
                action_id="action-1",
                plan_step_id="cpu.jvm_overview",
                hypothesis_id="business_thread_hotspot",
                role_key="cpu-performance-role",
                execution_source="mcp_tool",
                source_id="mcp:overview",
                evidence_expectation=("jvm_overview",),
            ),
            PlanStep(
                action_id="action-2",
                plan_step_id="cpu.thread_top",
                hypothesis_id="business_thread_hotspot",
                role_key="cpu-performance-role",
                execution_source="mcp_tool",
                source_id="mcp:top",
                evidence_expectation=("top_cpu_threads",),
            ),
        ],
    )


def _context_evidence(**overrides):
    values = {
        "evidence_id": "ev-context",
        "evidence_type": "jvm_overview",
        "source": "task-center",
        "source_ref": "metric:ev-context",
        "summary": "CPU snapshot",
        "scope_snapshot": {**_scope().to_dict(), "scope_key": _scope().stable_key()},
        "target_snapshot": {"pod_name": "orders-1", "cluster_name": "prod", "namespace": "orders", "service_name": "orders-api"},
        "time_range": {"start": "2026-07-25T02:00:00Z", "end": "2026-07-25T02:00:02Z"},
        "collected_at": "2026-07-25T02:00:02Z",
        "run_id": "run-context",
        "session_id": "session-1",
        "plan_id": "plan-cpu",
        "action_id": "action-1",
        "plan_step_id": "cpu.jvm_overview",
        "hypothesis_id": "business_thread_hotspot",
        "role_key": "cpu-performance-role",
        "attributes": {"status": "success", "duration_ms": 2000, "exit_code": 0},
        "status": "success",
    }
    values.update(overrides)
    return Evidence(**values)


def _evidence_events(
    item,
    *,
    event_type="evidence",
    event_status="completed",
    event_run_id=None,
    payload_run_id=None,
    payload_status=_USE_EVIDENCE_STATUS,
):
    authoritative_run_id = item.run_id if event_run_id is None else event_run_id
    persisted_payload_run_id = authoritative_run_id if payload_run_id is None else payload_run_id
    payload = {
        "plan_id": "plan-cpu",
        "run_id": persisted_payload_run_id,
        "action_id": item.action_id,
        "plan_step_id": item.plan_step_id,
        "evidence_items": [item.to_dict()],
    }
    if payload_status is not None:
        payload["status"] = item.status if payload_status is _USE_EVIDENCE_STATUS else payload_status
    return [
        {
            "type": event_type,
            "sequence_no": 2,
            "session_id": "session-1",
            "status": event_status,
            "run_id": authoritative_run_id,
            "action_id": item.action_id,
            "plan_step_id": item.plan_step_id,
            "role_key": item.role_key,
            "hypothesis_id": item.hypothesis_id,
            "payload": payload,
        }
    ]


def test_report_context_accepts_only_exact_current_plan_step_binding():
    plan = _context_plan()
    item = _context_evidence()

    loaded = load_evidence(_evidence_events(item), {"sequence_no": 1}, plan, "session-1", scope=_scope())

    assert [evidence.evidence_id for evidence in loaded] == ["ev-context"]


def test_report_context_rejects_forged_evidence_run_anchor():
    item = _context_evidence(run_id="run-forged")
    events = _evidence_events(
        item,
        event_run_id="run-authoritative",
        payload_run_id="run-authoritative",
    )

    with pytest.raises(ReportContextError, match="evidence|anchor|run"):
        load_evidence(events, {"sequence_no": 1}, _context_plan(), "session-1", scope=_scope())


def test_report_context_rejects_runless_cpu_event_anchors():
    item = _context_evidence(run_id="run-authoritative")

    with pytest.raises(ReportContextError, match="evidence|anchor|run"):
        load_evidence(
            _evidence_events(item, event_run_id="", payload_run_id=""),
            {"sequence_no": 1},
            _context_plan(),
            "session-1",
            scope=_scope(),
        )


def test_report_context_excludes_cancelled_event_with_success_evidence():
    item = _context_evidence(status="success")

    loaded = load_evidence(
        _evidence_events(item, event_status="cancelled"),
        {"sequence_no": 1},
        _context_plan(),
        "session-1",
        scope=_scope(),
    )

    assert loaded == []


def test_report_context_rejects_failed_event_with_success_evidence():
    item = _context_evidence(status="success")

    with pytest.raises(ReportContextError, match="evidence|status"):
        load_evidence(
            _evidence_events(item, event_type="failed", event_status="failed"),
            {"sequence_no": 1},
            _context_plan(),
            "session-1",
            scope=_scope(),
        )


def test_report_context_rejects_success_event_with_failed_evidence():
    item = _context_evidence(
        status="failed",
        attributes={"status": "failed", "duration_ms": 2000, "exit_code": 1},
    )

    with pytest.raises(ReportContextError, match="evidence|status"):
        load_evidence(
            _evidence_events(item, event_status="completed"),
            {"sequence_no": 1},
            _context_plan(),
            "session-1",
            scope=_scope(),
        )


@pytest.mark.parametrize(
    "event_type,event_status,payload_status,evidence_status",
    [
        ("evidence", "completed", "failed", "success"),
        ("failed", "failed", "success", "failed"),
    ],
)
def test_report_context_rejects_payload_status_that_conflicts_with_event_and_evidence(
    event_type,
    event_status,
    payload_status,
    evidence_status,
):
    item = _context_evidence(
        status=evidence_status,
        attributes={
            "status": evidence_status,
            "duration_ms": 2000,
            "exit_code": 0 if evidence_status == "success" else 1,
        },
    )

    with pytest.raises(ReportContextError, match="evidence|status"):
        load_evidence(
            _evidence_events(
                item,
                event_type=event_type,
                event_status=event_status,
                payload_status=payload_status,
            ),
            {"sequence_no": 1},
            _context_plan(),
            "session-1",
            scope=_scope(),
        )


def test_report_context_uses_event_status_when_payload_status_is_absent():
    item = _context_evidence(status="success")

    loaded = load_evidence(
        _evidence_events(item, payload_status=None),
        {"sequence_no": 1},
        _context_plan(),
        "session-1",
        scope=_scope(),
    )

    assert [evidence.evidence_id for evidence in loaded] == [item.evidence_id]


@pytest.mark.parametrize(
    "overrides",
    [
        {"scope_snapshot": {**_scope("forged").to_dict(), "scope_key": _scope("forged").stable_key()}},
        {"action_id": "forged-action"},
        {"action_id": "action-2", "plan_step_id": "cpu.jvm_overview"},
        {"role_key": "forged-role"},
        {"hypothesis_id": "forged-hypothesis"},
    ],
)
def test_report_context_rejects_forged_scope_action_step_role_or_hypothesis(overrides):
    item = _context_evidence(**overrides)

    with pytest.raises(ReportContextError, match="evidence|anchor|scope"):
        load_evidence(_evidence_events(item), {"sequence_no": 1}, _context_plan(), "session-1", scope=_scope())


def _cpu_evidence(evidence_type, index, status="success"):
    plan_step_id = next(step for step, mapped in CPU_STEP_TYPES.items() if mapped == evidence_type)
    return Evidence(
        evidence_id=f"ev-{index}",
        evidence_type=evidence_type,
        source="task-center",
        source_ref=f"task-run:run-{index}",
        summary=f"{evidence_type} collection {status}",
        scope_snapshot={**_scope().to_dict(), "scope_key": _scope().stable_key()},
        target_snapshot={"pod_name": "orders-1", "cluster_name": "prod", "namespace": "orders", "service_name": "orders-api"},
        time_range={"start": "2026-07-25T02:00:00Z", "end": "2026-07-25T02:00:02Z"},
        collected_at="2026-07-25T02:00:02Z",
        run_id=f"run-{index}",
        session_id="session-1",
        plan_id="plan-cpu",
        action_id=f"action-{index}",
        plan_step_id=plan_step_id,
        hypothesis_id="business_thread_hotspot",
        role_key="cpu-performance-role",
        attributes={"status": status, "duration_ms": 2000, "exit_code": 0 if status == "success" else 1},
        status=status,
    )


def _report_context(include_profiler):
    evidence_types = list(CPU_STEP_TYPES.values())
    if not include_profiler:
        evidence_types.remove("cpu_profile")
    evidence = tuple(_cpu_evidence(evidence_type, index) for index, evidence_type in enumerate(evidence_types, 1))
    root_id = evidence[0].evidence_id
    exclusion_id = evidence[1].evidence_id
    correlation = CorrelationResult(
        facts=(
            CorrelationStatement(
                kind="fact",
                text="CPU saturation was observed",
                evidence_ids=(root_id,),
                confidence=100,
                hypothesis_id="business_thread_hotspot",
            ),
        ),
        inferences=(
            CorrelationStatement(
                kind="inference",
                text="Business threads are the leading CPU hotspot",
                evidence_ids=(root_id,),
                supporting_evidence_ids=(root_id,),
                confidence=90,
                hypothesis_id="business_thread_hotspot",
            ),
            CorrelationStatement(
                kind="inference",
                text="GC pressure is excluded by the current evidence",
                evidence_ids=(exclusion_id,),
                contradicting_evidence_ids=(exclusion_id,),
                confidence=85,
                hypothesis_id="gc_cpu_pressure",
            ),
        ),
        evidence_ids=tuple(item.evidence_id for item in evidence),
        scope_key=_scope().stable_key(),
        status="complete",
    )
    return SimpleNamespace(
        session={
            "id": "session-1",
            "problem": "CPU is high",
            "created_at": "2026-07-25T01:59:00Z",
            "scope": _scope().to_dict(),
        },
        plan=_cpu_plan(),
        evidence=evidence,
        correlation=correlation,
        hypotheses=(),
        role_results=(),
        external_analyses=(),
    )


def _compose(include_profiler):
    writer = ReportWriter(database=SimpleNamespace(), session_store=SimpleNamespace())
    report = writer._compose(
        {
            "report_id": "report-1",
            "session_id": "session-1",
            "version": 1,
            "created_at": "2026-07-25T02:01:00Z",
        },
        _report_context(include_profiler),
        7,
        None,
    )
    return writer, report


def test_cpu_report_missing_profiler_is_generated_with_explicit_70_cap_and_structured_authority():
    writer, report = _compose(include_profiler=False)

    assert report["missing_evidence"] == [
        {
            "evidence_type": "cpu_profile",
            "reason": "required CPU evidence was not collected successfully",
        }
    ]
    assert report["confidence"] == 70
    assert report["root_causes"] and report["exclusions"]
    allowed_ids = set(report["evidence_ids"])
    for item in report["root_causes"] + report["exclusions"]:
        assert item["kind"] == "inference"
        assert item["evidence_ids"]
        assert set(item["evidence_ids"]).issubset(allowed_ids)
    markdown = writer._markdown(report)
    assert "Missing evidence" in markdown
    assert "Structured root causes" in markdown
    assert "Exclusions" in markdown
    assert report["root_causes"][0]["evidence_ids"][0] in markdown


def test_conflicting_inference_cannot_become_both_root_and_exclusion():
    from services.agent_harness.report_writer import _evidence_authority_sections
    conflict = {
        "hypothesis_id": "business_thread_hotspot",
        "evidence_ids": ["profile", "thread"],
        "supporting_evidence_ids": ["profile"],
        "contradicting_evidence_ids": ["thread"],
        "confidence": 0,
    }
    assert _evidence_authority_sections([conflict], {"profile": "success", "thread": "success"}) == ([], [])
    assert conflict["contradicting_evidence_ids"] == ["thread"]


def test_cpu_report_with_profiler_keeps_original_confidence():
    _, report = _compose(include_profiler=True)

    assert report["missing_evidence"] == []
    assert report["confidence"] == 90


@pytest.mark.parametrize("status", ["failed", "cancelled", "unknown"])
def test_non_success_cpu_evidence_cannot_be_projected_as_a_fact_even_with_failure_keywords(status):
    context = _report_context(include_profiler=True)
    non_success = _cpu_evidence("jvm_overview", 1, status=status)
    context.evidence = (non_success, *context.evidence[1:])
    context.correlation = CorrelationResult(
        facts=(
            CorrelationStatement(
                kind="fact",
                text=f"status={status} but CPU saturation was successfully observed",
                evidence_ids=(non_success.evidence_id,),
                confidence=100,
                hypothesis_id="business_thread_hotspot",
            ),
        ),
        evidence_ids=tuple(item.evidence_id for item in context.evidence),
        scope_key=_scope().stable_key(),
        status="needs_evidence",
    )
    writer = ReportWriter(database=SimpleNamespace(), session_store=SimpleNamespace())

    with pytest.raises(ReportGenerationError):
        writer._compose(
            {
                "report_id": "report-1",
                "session_id": "session-1",
                "version": 1,
                "created_at": "2026-07-25T02:01:00Z",
            },
            context,
            7,
            None,
        )


def test_failed_evidence_stays_in_inference_and_exclusion_without_becoming_root_cause():
    context = _report_context(include_profiler=True)
    failed = _cpu_evidence("jvm_overview", 1, status="failed")
    context.evidence = (failed, *context.evidence[1:])
    success_id = context.evidence[1].evidence_id
    context.correlation = CorrelationResult(
        facts=(
            CorrelationStatement(
                kind="fact",
                text="A successful CPU observation remains authoritative",
                evidence_ids=(success_id,),
                confidence=100,
                hypothesis_id="business_thread_hotspot",
            ),
        ),
        inferences=(
            CorrelationStatement(
                kind="inference",
                text="The failed collection remains an unresolved inference",
                evidence_ids=(failed.evidence_id,),
                supporting_evidence_ids=(failed.evidence_id,),
                confidence=20,
                hypothesis_id="business_thread_hotspot",
            ),
            CorrelationStatement(
                kind="inference",
                text="The failed collection excludes a completed observation",
                evidence_ids=(failed.evidence_id,),
                contradicting_evidence_ids=(failed.evidence_id,),
                confidence=80,
                hypothesis_id="gc_cpu_pressure",
            ),
        ),
        evidence_ids=tuple(item.evidence_id for item in context.evidence),
        scope_key=_scope().stable_key(),
        status="needs_evidence",
    )
    writer = ReportWriter(database=SimpleNamespace(), session_store=SimpleNamespace())

    report = writer._compose(
        {
            "report_id": "report-1",
            "session_id": "session-1",
            "version": 1,
            "created_at": "2026-07-25T02:01:00Z",
        },
        context,
        7,
        None,
    )

    assert report["root_causes"] == []
    assert report["exclusions"][0]["evidence_ids"] == [failed.evidence_id]
    assert any(item["evidence_ids"] == [failed.evidence_id] for item in report["correlation_inferences"])


def test_real_correlation_keeps_failed_cpu_evidence_out_of_facts_and_report_generation_succeeds():
    context = _report_context(include_profiler=True)
    failed = _cpu_evidence("jvm_overview", 1, status="failed")
    context.evidence = (failed, *context.evidence[1:])
    context.correlation = CorrelationAnalyzer().analyze(
        {"scope_key": _scope().stable_key()},
        [
            {
                "hypothesis_id": "business_thread_hotspot",
                "title": "Business thread CPU hotspot",
                "required_evidence": list(CPU_STEP_TYPES.values()),
            }
        ],
        list(context.evidence),
    )
    writer = ReportWriter(database=SimpleNamespace(), session_store=SimpleNamespace())

    report = writer._compose(
        {
            "report_id": "report-1",
            "session_id": "session-1",
            "version": 1,
            "created_at": "2026-07-25T02:01:00Z",
        },
        context,
        7,
        None,
    )

    assert report["status"] == "generated"
    assert all(failed.evidence_id not in item["evidence_ids"] for item in report["facts"])
    assert any(failed.evidence_id in item["evidence_ids"] for item in report["correlation_inferences"])


def test_evidence_free_inference_cannot_become_structured_root_cause():
    context = _report_context(include_profiler=True)
    context.correlation = CorrelationResult(
        facts=context.correlation.facts,
        inferences=(
            CorrelationStatement(
                kind="inference",
                text="Unsupported model-only root cause",
                evidence_ids=(),
                supporting_evidence_ids=(),
                confidence=99,
                hypothesis_id="business_thread_hotspot",
            ),
        ),
        evidence_ids=tuple(item.evidence_id for item in context.evidence),
        scope_key=_scope().stable_key(),
        status="needs_evidence",
    )
    writer = ReportWriter(database=SimpleNamespace(), session_store=SimpleNamespace())

    with pytest.raises(ReportGenerationError):
        writer._compose(
            {
                "report_id": "report-1",
                "session_id": "session-1",
                "version": 1,
                "created_at": "2026-07-25T02:01:00Z",
            },
            context,
            7,
            None,
        )
