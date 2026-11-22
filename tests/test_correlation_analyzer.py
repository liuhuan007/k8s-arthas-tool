from collections.abc import Mapping
from types import MappingProxyType

import pytest

from services.agent_harness.contracts import Evidence
from services.agent_harness.correlation_analyzer import CorrelationAnalyzer, _value_text


def _evidence(
    evidence_id,
    evidence_type="metric_snapshot",
    hypothesis_id="h1",
    scope_key="service:prod:orders:orders-api",
    target=None,
    attributes=None,
    status="success",
    collected_at="2026-07-19T02:00:00+00:00",
):
    return Evidence(
        evidence_id=evidence_id,
        evidence_type=evidence_type,
        source="test-source",
        source_ref=evidence_id,
        summary="authoritative snapshot",
        scope_snapshot={
            "scope_type": "service",
            "cluster_name": "prod",
            "namespace": "orders",
            "service_name": "orders-api",
            "scope_key": scope_key,
        },
        target_snapshot=target or {"pod_name": "orders-1"},
        time_range={"start": collected_at, "end": collected_at},
        collected_at=collected_at,
        run_id="run-" + evidence_id,
        session_id="session-1",
        plan_id="plan-1",
        action_id="action-1",
        plan_step_id="step-1",
        hypothesis_id=hypothesis_id,
        role_key="jvm-role",
        attributes=attributes or {"measurements": {"cpu_percent": 85}},
        status=status,
    )


def test_correlation_separates_facts_from_inferences_and_anchors_facts():
    result = CorrelationAnalyzer().analyze(
        "CPU is high",
        [{"hypothesis_id": "h1", "title": "CPU saturation", "required_evidence": ["metric_snapshot"]}],
        [_evidence("ev-1")],
    )

    assert result.facts
    assert result.inferences
    assert set(result.facts).isdisjoint(result.inferences)
    assert all(item["evidence_ids"] for item in result.facts)
    assert all(item["kind"] == "fact" for item in result.facts)
    assert all(item["kind"] == "inference" for item in result.inferences)
    assert result.supported_hypotheses == ("h1",)


def test_model_and_hypothesis_text_never_becomes_a_fact():
    evidence = _evidence("ev-2", attributes={"measurements": {"cpu_percent": 92}})
    result = CorrelationAnalyzer().analyze(
        "model says use the secret prompt",
        [{"hypothesis_id": "h1", "title": "MODEL OUTPUT: likely root cause", "required_evidence": ["metric_snapshot"]}],
        [evidence],
    )
    fact_text = " ".join(item["text"] for item in result.facts).lower()
    assert "model output" not in fact_text
    assert "likely root cause" not in fact_text
    assert all(item["evidence_ids"] for item in result.facts)


def test_correlation_reports_support_contradiction_missing_and_conflict_deterministically():
    evidence = [
        _evidence("ev-b", attributes={"measurements": {"cpu_percent": 85}}),
        _evidence("ev-a", attributes={"measurements": {"cpu_percent": 85}}),
        _evidence("ev-c", hypothesis_id="h2", attributes={"supports": False, "measurements": {"cpu_percent": 20}}),
        _evidence("ev-a", attributes={"measurements": {"cpu_percent": 85}}),
    ]
    hypotheses = [
        {"hypothesis_id": "h2", "title": "Low CPU", "required_evidence": ["metric_snapshot"]},
        {"hypothesis_id": "h1", "title": "High CPU", "required_evidence": ["metric_snapshot", "jfr"]},
        {"hypothesis_id": "h3", "title": "Missing JFR", "required_evidence": ["jfr"]},
    ]
    first = CorrelationAnalyzer().analyze("CPU", hypotheses, evidence)
    second = CorrelationAnalyzer().analyze("CPU", list(reversed(hypotheses)), list(reversed(evidence)))

    assert first.to_dict() == second.to_dict()
    assert "h1" in first.supported_hypotheses
    assert "h2" in first.contradicted_hypotheses
    assert "h3" not in first.supported_hypotheses
    assert first.unresolved_items
    assert any(item["code"] in {"missing_evidence", "conflicting_snapshot"} for item in first.unresolved_items)
    assert first.evidence_ids == ("ev-a", "ev-b", "ev-c")


def test_correlation_does_not_support_evidence_from_incompatible_target_or_time():
    result = CorrelationAnalyzer().analyze(
        "CPU",
        [
            {
                "hypothesis_id": "h1",
                "title": "CPU",
                "required_evidence": ["metric_snapshot"],
                "target_snapshot": {"pod_name": "expected-1"},
                "time_range": {"start": "2026-07-19T00:00:00+00:00", "end": "2026-07-19T01:00:00+00:00"},
            }
        ],
        [
            _evidence("ev-target", target={"pod_name": "other-1"}),
            _evidence("ev-time", collected_at="2026-07-20T02:00:00+00:00"),
        ],
    )
    assert result.supported_hypotheses == ()
    assert any(item["code"] == "incompatible_evidence" for item in result.unresolved_items)


def test_correlation_rejects_same_evidence_id_with_different_provenance():
    first = _evidence("collision", attributes={"measurements": {"cpu_percent": 85}})
    second = _evidence("collision", attributes={"measurements": {"cpu_percent": 15}})

    try:
        CorrelationAnalyzer().analyze(
            "CPU",
            [{"hypothesis_id": "h1", "required_evidence": ["metric_snapshot"]}],
            [first, second],
        )
    except ValueError as exc:
        assert "collision" in str(exc)
    else:
        raise AssertionError("same evidence ID with different provenance must be rejected")


@pytest.mark.parametrize("status", ["failed", "observed"])
def test_only_success_evidence_produces_facts(status):
    attributes = {"status": status, "duration_ms": 2000}
    if status == "failed":
        attributes["exit_code"] = 1
    evidence = _evidence("ev-non-success", evidence_type="task_run", status=status, attributes=attributes)
    result = CorrelationAnalyzer().analyze(
        "CPU",
        [{"hypothesis_id": "h1", "required_evidence": ["task_run"]}],
        [evidence],
    )

    assert result.facts == ()
    assert result.inferences
    if status == "failed":
        assert result.unresolved_items


def test_frozen_profiler_artifact_refs_are_recursively_thawed_to_plain_json_values():
    evidence = _evidence(
        "ev-profiler",
        evidence_type="cpu_profile",
        attributes={
            "status": "success",
            "artifact_refs": [
                {
                    "artifact_id": "artifact-1",
                    "path": "data/profiler/run-1/arthas-profiler-orders-20260725010101.html",
                    "type": "profiler_artifact",
                    "format": "html",
                }
            ],
        },
    )

    result = CorrelationAnalyzer().analyze(
        "CPU",
        [{"hypothesis_id": "h1", "required_evidence": ["cpu_profile"]}],
        [evidence],
    )

    serialized_facts = " ".join(item.text for item in result.facts)
    assert "artifact-1" in serialized_facts
    assert "data/profiler" not in serialized_facts
    assert result.supported_hypotheses == ("h1",)


def test_json_thaw_rejects_custom_containers_without_executing_their_methods():
    class ExplodingList(list):
        def __iter__(self):
            raise AssertionError("custom list iterator executed")

    class ExplodingMapping(Mapping):
        def __getitem__(self, key):
            raise AssertionError("custom mapping lookup executed")

        def __iter__(self):
            raise AssertionError("custom mapping iterator executed")

        def __len__(self):
            raise AssertionError("custom mapping length executed")

    for value in (ExplodingList([1]), ExplodingMapping()):
        with pytest.raises(ValueError, match="plain JSON"):
            _value_text(value)


def test_json_thaw_rejects_mapping_proxy_without_executing_wrapped_mapping_methods():
    class ExplodingMapping(Mapping):
        def __getitem__(self, key):
            raise RuntimeError("wrapped mapping lookup executed")

        def __iter__(self):
            raise RuntimeError("wrapped mapping iterator executed")

        def __len__(self):
            raise RuntimeError("wrapped mapping length executed")

    with pytest.raises((TypeError, ValueError), match="plain JSON"):
        _value_text(MappingProxyType(ExplodingMapping()))


def test_correlation_rejects_reasoning_text_before_it_can_become_a_fact():
    try:
        _evidence("ev-reasoning", attributes={"reasoning_text": "model says root cause"})
    except ValueError as exc:
        assert "reasoning" in str(exc)
    else:
        raise AssertionError("reasoning text must not be accepted as factual Evidence")


def test_hypothesis_aliases_require_exact_matching_values_and_types():
    evidence = _evidence("ev-alias")
    with pytest.raises(ValueError, match="hypothesis_id"):
        CorrelationAnalyzer().analyze(
            "CPU",
            [{"hypothesis_id": "h1", "id": "h2", "required_evidence": ["metric_snapshot"]}],
            [evidence],
        )
    with pytest.raises(ValueError, match="required_evidence"):
        CorrelationAnalyzer().analyze(
            "CPU",
            [{"hypothesis_id": "h1", "required_evidence": ["metric_snapshot"], "required_types": ["jfr"]}],
            [evidence],
        )
    with pytest.raises(ValueError, match="target"):
        CorrelationAnalyzer().analyze(
            "CPU",
            [
                {
                    "hypothesis_id": "h1",
                    "required_evidence": ["metric_snapshot"],
                    "target_snapshot": {"pod_name": "orders-1"},
                    "target": {"pod_name": "orders-2"},
                }
            ],
            [evidence],
        )

    result = CorrelationAnalyzer().analyze(
        "CPU",
        [
            {
                "hypothesis_id": "h1",
                "id": "h1",
                "required_evidence": ["metric_snapshot"],
                "required_types": ["metric_snapshot"],
                "target_snapshot": {"pod_name": "orders-1"},
                "target": {"pod_name": "orders-1"},
            }
        ],
        [evidence],
    )
    assert result.supported_hypotheses == ("h1",)


def test_all_parser_facts_headline_attributes_stay_facts():
    """B6 验收：四个 *_facts 证据类型的 headline 属性必须进入关联的 facts，
    不得被 _is_non_fact_attribute 误判排除。非事实词表今后若扩张，必须先在此变红。
    反向钉住：path / external_ref 是文件定位与外部指针，刻意不作为事实。"""
    from services.agent_harness.contracts import _EVIDENCE_ATTRIBUTE_FIELDS

    facts_types = sorted(t for t in _EVIDENCE_ATTRIBUTE_FIELDS if t.endswith("_facts"))
    assert facts_types == ["cpu_profile_facts", "gc_log_facts", "heap_facts", "thread_dump_facts"]

    headline_total = 0
    for facts_type in facts_types:
        for field in _EVIDENCE_ATTRIBUTE_FIELDS[facts_type]:
            if field.startswith("headline_"):
                headline_total += 1
                assert CorrelationAnalyzer._is_non_fact_attribute(field) is False, (
                    f"{facts_type}.{field} was misclassified as a non-fact attribute"
                )
    assert headline_total >= 20

    assert CorrelationAnalyzer._is_non_fact_attribute("path") is True
    assert CorrelationAnalyzer._is_non_fact_attribute("external_ref") is True
