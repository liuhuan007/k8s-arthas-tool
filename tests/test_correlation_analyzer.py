from collections.abc import Mapping
from types import MappingProxyType

import pytest

from services.agent_harness.contracts import Evidence
from services.agent_harness.correlation_analyzer import CorrelationAnalyzer, _value_text


@pytest.mark.parametrize("count", [None, 0, -1, True, 1.5, "1"])
def test_blocked_threads_without_valid_wait_cycle_do_not_support_deadlock(count):
    evidence = _evidence("dump", "thread_dump_facts", hypothesis_id="thread_deadlock",
                         artifact_id="artifact-dump",
                         attributes={"headline_blocked_count": 42, "headline_deadlock_count": count,
                                     "supports": True})
    hypotheses = [{"hypothesis_id": "thread_deadlock", "required_evidence": ["thread_dump_facts"]}]
    result = CorrelationAnalyzer().analyze("many blocked threads", hypotheses, [evidence])
    assert "thread_deadlock" not in result.supported_hypotheses


def _evidence(
    evidence_id,
    evidence_type="metric_snapshot",
    hypothesis_id="h1",
    scope_key="service:prod:orders:orders-api",
    target=None,
    attributes=None,
    status="success",
    collected_at="2026-07-19T02:00:00+00:00",
    artifact_id="",
):
    return Evidence(
        evidence_id=evidence_id,
        evidence_type=evidence_type,
        source="test-source",
        source_ref=evidence_id,
        summary="authoritative snapshot",
        artifact_id=artifact_id,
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
        [_evidence("ev-1", attributes={"supports": True, "measurements": {"cpu_percent": 85}})],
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


def test_run_execution_metadata_is_never_a_conflict():
    """duration_ms / log_path describe the collection run, not the target system; every run
    differs by construction, so comparing them yields a permanent false conflict."""
    evidence = [
        _evidence("ev-a", evidence_type="top_cpu_threads", attributes={
            "duration_ms": 637, "log_path": "data/task-logs/run-a/execution.log", "headline_thread_count": 8,
        }),
        _evidence("ev-b", evidence_type="jvm_overview", attributes={
            "duration_ms": 5411, "log_path": "data/task-logs/run-b/execution.log", "headline_thread_count": 363,
        }),
    ]
    result = CorrelationAnalyzer().analyze(
        "CPU is high",
        [{"hypothesis_id": "h1", "required_evidence": ["top_cpu_threads", "jvm_overview"]}],
        evidence,
    )

    assert result.unresolved_items == ()
    assert result.status == "complete"
    assert not any("log_path" in f.text for f in result.facts)
    assert not any("duration_ms" in f.text for f in result.facts)


def test_same_named_headline_across_different_evidence_types_is_not_a_conflict():
    """thread_top reports the size of its top-N list (8); thread_dump reports the full thread
    count (363). Same attribute name, different semantics: must not be flagged as conflicting."""
    evidence = [
        _evidence("ev-top", evidence_type="top_cpu_threads", attributes={
            "headline_thread_count": 8, "headline_top_thread_name": "lettuce-epollEventLoop-4-2",
        }),
        _evidence("ev-dump", evidence_type="thread_dump_facts", attributes={
            "headline_thread_count": 363, "headline_top_blocked_lock": "",
        }, artifact_id="art-dump"),
    ]
    result = CorrelationAnalyzer().analyze("CPU is high", [{"hypothesis_id": "h1", "required_evidence": ["thread_dump_facts"]}], evidence)

    assert not any(item["code"] == "conflicting_snapshot" for item in result.unresolved_items)
    assert result.status != "conflict"
    assert any(f.text.startswith("Evidence ev-top records attribute.headline_thread_count=8") for f in result.facts)
    assert any(f.text.startswith("Evidence ev-dump records attribute.headline_thread_count=363") for f in result.facts)


def test_same_named_headline_within_one_evidence_type_still_conflicts():
    evidence = [
        _evidence("ev-a", evidence_type="top_cpu_threads", attributes={"headline_thread_count": 8}),
        _evidence("ev-b", evidence_type="top_cpu_threads", attributes={"headline_thread_count": 12}),
    ]
    result = CorrelationAnalyzer().analyze("CPU is high", [{"hypothesis_id": "h1", "required_evidence": ["top_cpu_threads"]}], evidence)

    assert any(
        item["code"] == "conflicting_snapshot" and item["field"] == "headline_thread_count"
        and list(item["evidence_ids"]) == ["ev-a", "ev-b"]
        for item in result.unresolved_items
    )
    assert result.status == "conflict"


def test_different_attribute_values_across_types_still_conflict():
    """Only headline_* is type-scoped; run-level attributes shared by two types
    remain comparable and must still conflict when they disagree."""
    evidence = [
        _evidence("ev-a", evidence_type="top_cpu_threads", attributes={"exit_code": 0}),
        _evidence("ev-b", evidence_type="jvm_overview", attributes={"exit_code": 1}),
    ]
    result = CorrelationAnalyzer().analyze("CPU is high", [{"hypothesis_id": "h1", "required_evidence": ["top_cpu_threads"]}], evidence)

    assert any(
        item["code"] == "conflicting_snapshot" and item["field"] == "exit_code"
        for item in result.unresolved_items
    )


HOTSPOT = "business_thread_hotspot"


def test_idle_thread_sampling_does_not_support_the_business_hotspot_hypothesis():
    """D4: a successful `thread -n` run whose hottest thread burns 0.37% CPU proves the
    command worked, not that business threads are a CPU hotspot. Collection success must
    not be read as semantic support."""
    evidence = [
        _evidence("ev-top", evidence_type="top_cpu_threads", hypothesis_id=HOTSPOT, attributes={
            "headline_thread_count": 8, "headline_app_thread_count": 8,
            "headline_top_thread_name": "Kafka-Consumer-TEST_CMD_MSG", "headline_top_thread_cpu_percent": 0.21,
        }),
        _evidence("ev-stacks", evidence_type="thread_stacks", hypothesis_id=HOTSPOT, attributes={
            "headline_thread_count": 8, "headline_app_thread_count": 8,
            "headline_top_thread_name": "lettuce-epollEventLoop-4-2", "headline_top_thread_cpu_percent": 0.37,
        }),
    ]
    result = CorrelationAnalyzer().analyze(
        "CPU is high",
        [{"hypothesis_id": HOTSPOT, "required_evidence": ["top_cpu_threads", "thread_stacks"]}],
        evidence,
    )

    assert result.supported_hypotheses == ()
    assert HOTSPOT not in result.contradicted_hypotheses
    inference = next(item for item in result.inferences if item["hypothesis_id"] == HOTSPOT)
    assert "remains unresolved" in inference["text"]
    # The observed values stay facts; only the support judgement changes.
    assert any("headline_top_thread_cpu_percent=0.37" in f.text for f in result.facts)
    assert any("headline_top_thread_cpu_percent=0.21" in f.text for f in result.facts)


def test_hot_thread_sampling_still_supports_the_business_hotspot_hypothesis():
    evidence = [
        _evidence("ev-top", evidence_type="top_cpu_threads", hypothesis_id=HOTSPOT, attributes={
            "headline_thread_count": 8, "headline_top_thread_cpu_percent": 96.4,
            "headline_top_thread_name": "http-nio-8080-exec-3",
        }),
    ]
    result = CorrelationAnalyzer().analyze(
        "CPU is high",
        [{"hypothesis_id": HOTSPOT, "required_evidence": ["top_cpu_threads"]}],
        evidence,
    )

    assert result.supported_hypotheses == (HOTSPOT,)
    assert result.unresolved_items == ()


def test_idle_thread_sampling_cannot_establish_gc_pressure():
    evidence = [
        _evidence("ev-top", evidence_type="top_cpu_threads", hypothesis_id="gc_cpu_pressure", attributes={
            "headline_thread_count": 8, "headline_top_thread_cpu_percent": 0.21,
        }),
        _evidence("ev-jvm", evidence_type="jvm_overview", hypothesis_id=HOTSPOT, attributes={
            "headline_thread_count": 363, "headline_system_load_average": 0.12,
        }),
    ]
    hypotheses = [
        {"hypothesis_id": "gc_cpu_pressure", "required_evidence": ["top_cpu_threads"]},
        {"hypothesis_id": HOTSPOT, "required_evidence": ["jvm_overview"]},
    ]
    result = CorrelationAnalyzer().analyze("CPU is high", hypotheses, evidence)

    assert result.supported_hypotheses == ()


def test_context_evidence_alone_does_not_support_the_business_hotspot_hypothesis():
    """Real-session shape: thread sampling was idle but JVM/GC context was collected.
    Context describes the runtime; it cannot observe a hot business thread, so it must not
    tip the hotspot hypothesis into `supported`."""
    evidence = [
        _evidence("ev-jvm", evidence_type="jvm_overview", hypothesis_id=HOTSPOT, attributes={
            "headline_thread_count": 363, "headline_system_load_average": 0.12, "headline_heap_used_percent": 41.5,
        }),
        _evidence("ev-gc", evidence_type="gc_summary", hypothesis_id=HOTSPOT, attributes={
            "headline_thread_count": 363, "headline_gc_count": 412, "headline_gc_total_ms": 9180,
        }),
        _evidence("ev-top", evidence_type="top_cpu_threads", hypothesis_id=HOTSPOT, attributes={
            "headline_thread_count": 8, "headline_top_thread_cpu_percent": 0.21,
        }),
    ]
    result = CorrelationAnalyzer().analyze("CPU is high", [{"hypothesis_id": HOTSPOT, "required_evidence": ["jvm_overview", "gc_summary", "top_cpu_threads"]}], evidence)

    assert result.supported_hypotheses == ()
    inference = next(item for item in result.inferences if item["hypothesis_id"] == HOTSPOT)
    assert "remains unresolved" in inference["text"]
    assert result.status == "needs_evidence"
    # top_cpu_threads was collected and merely did not show the claim; jvm_overview/gc_summary
    # are context that cannot observe it at all, so nothing here is "missing".
    assert not any(item["code"] == "missing_evidence" for item in result.unresolved_items)
    not_observed = next(item for item in result.unresolved_items if item["code"] == "claim_not_observed")
    assert not_observed["hypothesis_id"] == HOTSPOT
    assert list(not_observed["required_evidence"]) == ["top_cpu_threads"]
    assert list(not_observed["evidence_ids"]) == ["ev-top"]
    # Context facts are still facts.
    assert any("headline_system_load_average=0.12" in f.text for f in result.facts)
    assert any("headline_gc_count=412" in f.text for f in result.facts)


def test_claim_not_observed_is_not_reported_for_hypotheses_without_an_observation_rule():
    """Hypotheses outside _OBSERVATION_THRESHOLDS keep the old contract: any required type
    that has no supporting evidence is 'missing', and no claim_not_observed item appears."""
    evidence = [_evidence("ev-top", evidence_type="top_cpu_threads", hypothesis_id="gc_cpu_pressure", attributes={
        "headline_thread_count": 8, "headline_top_thread_cpu_percent": 0.21,
    })]
    result = CorrelationAnalyzer().analyze(
        "CPU is high",
        [{"hypothesis_id": "gc_cpu_pressure", "required_evidence": ["gc_summary", "top_cpu_threads"]}],
        evidence,
    )
    codes = [item["code"] for item in result.unresolved_items]
    assert "claim_not_observed" not in codes
    missing = next(item for item in result.unresolved_items if item["code"] == "missing_evidence")
    assert set(missing["required_evidence"]) == {"gc_summary"}


def test_flat_cpu_profile_is_reported_as_not_observed_not_missing():
    """Real-session shape: the profiler ran successfully on an idle pod. The report must say
    the claim was not observed, not that the CPU profile is missing."""
    evidence = [_evidence(
        "ev-profile", evidence_type="cpu_profile", hypothesis_id=HOTSPOT,
        attributes={"status": "success", "headline_total_samples": 35, "headline_top_self_percent": 8.57},
    )]
    result = CorrelationAnalyzer().analyze("CPU is high", [{"hypothesis_id": HOTSPOT, "required_evidence": ["cpu_profile"]}], evidence)

    codes = [item["code"] for item in result.unresolved_items]
    assert "missing_evidence" not in codes
    not_observed = next(item for item in result.unresolved_items if item["code"] == "claim_not_observed")
    assert list(not_observed["required_evidence"]) == ["cpu_profile"]
    assert list(not_observed["evidence_ids"]) == ["ev-profile"]


def test_native_linker_top_frame_does_not_support_the_business_hotspot_hypothesis():
    """D8 real-session shape: a 30-sample profile on an idle pod whose top self frame is the
    dynamic linker at 30%. The share passes the 20% gate, but a native linker frame is not a
    business method; the profile did not observe a business-thread hotspot."""
    evidence = [
        _evidence("ev-top", evidence_type="top_cpu_threads", hypothesis_id=HOTSPOT, attributes={
            "headline_thread_count": 8, "headline_top_thread_cpu_percent": 0.34,
        }),
        _evidence(
            "ev-profile", evidence_type="cpu_profile", hypothesis_id=HOTSPOT, attributes={
                "status": "success", "artifact_refs": [{"artifact_id": "artifact-1", "type": "cpu_profile_facts"}],
                "headline_total_samples": 30, "headline_top_self_percent": 30.0,
                "headline_top_self_method": "/lib/ld-musl-x86_64.so.1",
            },
        ),
    ]
    result = CorrelationAnalyzer().analyze("CPU is high", [{"hypothesis_id": HOTSPOT, "required_evidence": ["top_cpu_threads", "cpu_profile"]}], evidence)

    assert result.supported_hypotheses == ()
    inference = next(item for item in result.inferences if item["hypothesis_id"] == HOTSPOT)
    assert "remains unresolved" in inference["text"]
    # The 30% is still a fact; it is just not a business-method observation.
    assert any("headline_top_self_percent=30.0" in f.text for f in result.facts)
    not_observed = [item for item in result.unresolved_items if item["code"] == "claim_not_observed"]
    assert {list(item["required_evidence"])[0] for item in not_observed} == {"top_cpu_threads", "cpu_profile"}


def test_unresolved_inference_stays_anchored_to_the_evidence_it_evaluated():
    """D9 real-session shape: once no evidence supports or contradicts the hypothesis, the
    'remains unresolved' inference had an empty evidence_ids. The persisted-correlation
    loader rejects an inference without anchors (fail-closed), so the whole report failed.
    The inference must anchor to the candidate evidence it actually evaluated."""
    from services.agent_harness.report_context import _statement

    evidence = [
        _evidence("ev-top", evidence_type="top_cpu_threads", hypothesis_id=HOTSPOT, attributes={
            "headline_thread_count": 8, "headline_top_thread_cpu_percent": 0.34,
        }),
        _evidence(
            "ev-profile", evidence_type="cpu_profile", hypothesis_id=HOTSPOT, attributes={
                "status": "success", "headline_total_samples": 46, "headline_top_self_percent": 17.39,
                "headline_top_self_method": "/lib/ld-musl-x86_64.so.1",
            },
        ),
    ]
    result = CorrelationAnalyzer().analyze("CPU is high", [{"hypothesis_id": HOTSPOT, "required_evidence": ["top_cpu_threads", "cpu_profile"]}], evidence)

    assert result.supported_hypotheses == ()
    inference = next(item for item in result.inferences if item["hypothesis_id"] == HOTSPOT)
    assert sorted(inference["evidence_ids"]) == ["ev-profile", "ev-top"]
    assert inference["supporting_evidence_ids"] == []
    assert inference["contradicting_evidence_ids"] == []
    # The persisted payload shape must survive the loader's fail-closed validation.
    restored = _statement(inference.to_dict(), "inference", {"ev-top", "ev-profile"})
    assert sorted(restored.evidence_ids) == ["ev-profile", "ev-top"]


def test_unresolved_inference_with_no_candidate_evidence_is_omitted():
    """A hypothesis whose candidates were all filtered out (scope/time mismatch) has nothing
    to anchor to; such an inference cannot be persisted and must not be emitted at all."""
    result = CorrelationAnalyzer().analyze(
        "CPU",
        [{"hypothesis_id": "h1", "required_evidence": ["metric_snapshot"], "target_snapshot": {"pod_name": "expected-1"}}],
        [_evidence("ev-other", target={"pod_name": "other-1"})],
    )
    assert not any(item["hypothesis_id"] == "h1" for item in result.inferences)
    assert any(item["code"] == "incompatible_evidence" for item in result.unresolved_items)


@pytest.mark.parametrize("method,percent,expected", [
    ("orders.Service.execute", 30, True), ("orders.Service.execute", 4, False),
    ("GC Thread#0", 90, False), ("", 99, False), ("orders.Service.execute", 120, False),
])
def test_cpu_only_plan_requires_observed_application_hotspot(method, percent, expected):
    claim = "hypothesis-cpu"
    item = _evidence("profile", evidence_type="cpu_profile", hypothesis_id=claim, attributes={
        "headline_top_self_method": method, "headline_top_self_percent": percent,
        "headline_total_samples": 400,
    })
    result = CorrelationAnalyzer().analyze("CPU", [
        {"hypothesis_id": claim, "required_evidence": ["cpu_profile"]}], [item])
    assert bool(result.supported_hypotheses) is expected


@pytest.mark.parametrize("claim", ["hypothesis-cpu", HOTSPOT])
@pytest.mark.parametrize("count", [None, 1, 19, 99, 100])
def test_sparse_profile_preserves_facts_without_confirming_a_hotspot(claim, count):
    from services.agent_harness.report_writer import _unresolved_explanations
    attributes = {"headline_top_self_method": "orders.Service.execute", "headline_top_self_percent": 100.0}
    if count is not None:
        attributes["headline_total_samples"] = count
    profile = _evidence("profile", evidence_type="cpu_profile", hypothesis_id=claim, attributes=attributes)
    result = CorrelationAnalyzer().analyze("CPU", [
        {"hypothesis_id": claim, "required_evidence": ["cpu_profile"]}], [profile])
    assert any("orders.Service.execute" in fact.text for fact in result.facts)
    if count == 100:
        assert result.supported_hypotheses == (claim,)
        return
    assert not result.supported_hypotheses and not result.contradicted_hypotheses
    assert result.inferences[0]["confidence"] == 0
    issue, = result.unresolved_items
    assert issue["code"] == "claim_not_observed" and issue["field"] == "headline_total_samples"
    assert "sample count" in _unresolved_explanations([issue])[0]


def test_java_business_method_top_frame_still_supports_the_business_hotspot_hypothesis():
    """A Java frame that dominates the samples is the observation the hypothesis claims."""
    evidence = [_evidence(
        "ev-profile", evidence_type="cpu_profile", hypothesis_id=HOTSPOT, attributes={
            "status": "success", "headline_total_samples": 1840, "headline_top_self_percent": 31.2,
            "headline_top_self_method": "com.seeyon.ctp AffairManager.saveAffair",
        },
    )]
    result = CorrelationAnalyzer().analyze("CPU is high", [{"hypothesis_id": HOTSPOT, "required_evidence": ["cpu_profile"]}], evidence)
    assert result.supported_hypotheses == (HOTSPOT,)


def test_jvm_internal_top_frame_does_not_support_the_business_hotspot_hypothesis():
    """JVM runtime frames (GC threads, JIT, class loading) are hot for reasons unrelated to
    business code and must not count as a business-method observation either."""
    evidence = [_evidence(
        "ev-profile", evidence_type="cpu_profile", hypothesis_id=HOTSPOT, attributes={
            "status": "success", "headline_total_samples": 900, "headline_top_self_percent": 44.0,
            "headline_top_self_method": "GC Thread#0",
        },
    )]
    result = CorrelationAnalyzer().analyze("CPU is high", [{"hypothesis_id": HOTSPOT, "required_evidence": ["cpu_profile"]}], evidence)
    assert result.supported_hypotheses == ()


def test_collected_context_evidence_is_neither_missing_nor_not_observed():
    """D7 follow-up from the real session: jvm_overview and gc_summary were collected
    successfully. They cannot observe the hotspot claim (no rule), so they are not support,
    but listing them as 'missing_evidence' sends the reader to collect what already exists.
    Context types are simply facts."""
    evidence = [
        _evidence("ev-jvm", evidence_type="jvm_overview", hypothesis_id=HOTSPOT, attributes={
            "headline_thread_count": 363, "headline_heap_used_percent": 41.5,
        }),
        _evidence("ev-gc", evidence_type="gc_summary", hypothesis_id=HOTSPOT, attributes={
            "headline_gc_count": 412, "headline_gc_total_ms": 9180,
        }),
    ]
    result = CorrelationAnalyzer().analyze(
        "CPU is high",
        [{"hypothesis_id": HOTSPOT, "required_evidence": ["jvm_overview", "gc_summary", "cpu_profile"]}],
        evidence,
    )
    missing = [item for item in result.unresolved_items if item["code"] == "missing_evidence"]
    assert [list(item["required_evidence"]) for item in missing] == [["cpu_profile"]]
    # Context types with no observation rule never produce claim_not_observed either.
    for item in result.unresolved_items:
        if item["code"] == "claim_not_observed":
            assert not set(item["required_evidence"]) & {"jvm_overview", "gc_summary"}
    assert any("headline_heap_used_percent=41.5" in f.text for f in result.facts)


def test_cpu_profile_still_supports_the_business_hotspot_hypothesis_after_idle_sampling():
    """A parsed CPU profile attributes samples to methods; it is the strongest observation
    the plan collects and must not be silenced by the thread-CPU threshold."""
    evidence = [
        _evidence("ev-top", evidence_type="top_cpu_threads", hypothesis_id=HOTSPOT, attributes={
            "headline_thread_count": 8, "headline_top_thread_cpu_percent": 0.21,
        }),
        _evidence(
            "ev-profile", evidence_type="cpu_profile", hypothesis_id=HOTSPOT, attributes={
                "status": "success", "artifact_refs": [{"artifact_id": "artifact-1", "type": "cpu_profile_facts"}],
                "headline_total_samples": 1840, "headline_top_self_percent": 31.2,
                "headline_top_self_method": "com.seeyon.ctp AffairManager.saveAffair",
            },
        ),
    ]
    result = CorrelationAnalyzer().analyze("CPU is high", [{"hypothesis_id": HOTSPOT, "required_evidence": ["cpu_profile"]}], evidence)

    assert result.supported_hypotheses == (HOTSPOT,)
    inference = next(item for item in result.inferences if item["hypothesis_id"] == HOTSPOT)
    assert list(inference["supporting_evidence_ids"]) == ["ev-profile"]


def test_cpu_profile_without_a_method_name_cannot_support_the_business_hotspot_hypothesis():
    """The share gate needs the top method to be identifiable as application code; a profile
    that reports only a percentage proves nothing about business threads."""
    evidence = [_evidence(
        "ev-profile", evidence_type="cpu_profile", hypothesis_id=HOTSPOT, attributes={
            "status": "success", "headline_total_samples": 1840, "headline_top_self_percent": 31.2,
        },
    )]
    result = CorrelationAnalyzer().analyze("CPU is high", [{"hypothesis_id": HOTSPOT, "required_evidence": ["cpu_profile"]}], evidence)
    assert result.supported_hypotheses == ()


def test_flat_cpu_profile_does_not_support_the_business_hotspot_hypothesis():
    """Real-session shape: an idle pod yields ~35 samples whose top self frame is the
    dynamic linker at 8.57%. That is not a business-thread hotspot; a profile must show
    a method dominating the samples before it counts as support."""
    evidence = [
        _evidence(
            "ev-profile", evidence_type="cpu_profile", hypothesis_id=HOTSPOT, attributes={
                "status": "success", "artifact_refs": [{"artifact_id": "artifact-1", "type": "cpu_profile_facts"}],
                "headline_total_samples": 35, "headline_top_self_percent": 8.57,
                "headline_top_self_method": "/lib/ld-musl-x86_64.so.1",
            },
        ),
    ]
    result = CorrelationAnalyzer().analyze("CPU is high", [{"hypothesis_id": HOTSPOT, "required_evidence": ["cpu_profile"]}], evidence)

    assert result.supported_hypotheses == ()
    inference = next(item for item in result.inferences if item["hypothesis_id"] == HOTSPOT)
    assert "remains unresolved" in inference["text"]
    # The profile's numbers are still facts the report can cite.
    assert any("headline_top_self_percent=8.57" in f.text for f in result.facts)


def test_hotspot_method_facts_survive_the_persisted_text_filter():
    """D6: async-profiler frames use '/' (native '/lib/ld-musl-x86_64.so.1', JNI
    'java/lang/String.getBytes'). The persisted-correlation filter rejects anything that
    looks like a path, so a raw frame name made the whole report fail closed. The frame
    must reach the report as a dotted method signature instead."""
    from services.agent_harness.report_context import _safe_correlation_text

    evidence = _evidence(
        "ev-profile", evidence_type="cpu_profile", hypothesis_id=HOTSPOT,
        attributes={
            "status": "success",
            "headline_total_samples": 47,
            "headline_top_self_percent": 10.64,
            "headline_top_self_method": "/lib/ld-musl-x86_64.so.1",
        },
    )
    jni = _evidence(
        "ev-jni", evidence_type="cpu_profile", hypothesis_id=HOTSPOT,
        attributes={"status": "success", "headline_top_self_method": "java/lang/String.getBytes"},
    )
    result = CorrelationAnalyzer().analyze("CPU is high", [{"hypothesis_id": HOTSPOT, "required_evidence": ["cpu_profile"]}], [evidence, jni])

    texts = [item.text for item in result.facts]
    assert "Evidence ev-profile records attribute.headline_top_self_method=lib.ld-musl-x86_64.so.1" in texts
    assert "Evidence ev-jni records attribute.headline_top_self_method=java.lang.String.getBytes" in texts
    for text in texts:
        _safe_correlation_text(text)
    # Raw attribute values are untouched: conflict detection still compares the real frame.
    assert evidence.attributes["headline_top_self_method"] == "/lib/ld-musl-x86_64.so.1"


def test_correlation_reports_support_contradiction_missing_and_conflict_deterministically():
    evidence = [
        _evidence("ev-b", attributes={"supports": True, "measurements": {"cpu_percent": 85}}),
        _evidence("ev-a", attributes={"supports": True, "measurements": {"cpu_percent": 85}}),
        _evidence("ev-c", hypothesis_id="h2", attributes={"supports": False, "measurements": {"cpu_percent": 20}}),
        _evidence("ev-a", attributes={"supports": True, "measurements": {"cpu_percent": 85}}),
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
    assert result.supported_hypotheses == ()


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
    evidence = _evidence("ev-alias", attributes={"supports": True, "measurements": {"cpu_percent": 85}})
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


@pytest.mark.parametrize("status", ["success", "failed", "unavailable", "corrupt"])
def test_gc_collection_status_is_neither_support_nor_refutation(status):
    claim = "gc_cpu_pressure"
    evidence = _evidence("gc", "gc_summary", claim, status=status, attributes={
        "headline_gc_count": 0, "headline_gc_total_ms": 0,
    })
    result = CorrelationAnalyzer().analyze(
        "CPU high", [{"hypothesis_id": claim, "required_evidence": ["gc_summary"]}], [evidence],
    )
    assert not result.supported_hypotheses
    assert not result.contradicted_hypotheses
    assert result.inferences[0]["confidence"] == 0


@pytest.mark.parametrize("claim", ["hypothesis-cpu", HOTSPOT])
@pytest.mark.parametrize("frame", ["[unknown]", "[unknown_Java]", "[unknown_native]"])
def test_unresolved_cpu_leaf_is_fact_but_never_business_hotspot(claim, frame):
    from services.evidence_parsers.cpu_profile import cpu_summary_facts, cpu_profile_headline, parse_collapsed_stacks
    raw = f"root;{frame} 80\nroot;orders.Service.execute 20\n"
    assert cpu_summary_facts(raw.encode())["quality"] == "unresolved"
    evidence = _evidence("unknown-profile", evidence_type="cpu_profile", hypothesis_id=claim,
                         attributes=cpu_profile_headline(parse_collapsed_stacks(raw).to_dict()))
    result = CorrelationAnalyzer().analyze("CPU is high", [
        {"hypothesis_id": claim, "required_evidence": ["cpu_profile"]}], [evidence])
    assert not result.supported_hypotheses and not result.contradicted_hypotheses
    assert result.inferences[0]["confidence"] == 0
    assert any(frame in fact.text for fact in result.facts)
    issue, = result.unresolved_items
    assert issue["code"] == "claim_not_observed" and issue["field"] == "headline_top_self_method"
    assert list(issue["evidence_ids"]) == ["unknown-profile"]


@pytest.mark.parametrize("claim", ["hypothesis-cpu", HOTSPOT])
@pytest.mark.parametrize("top_count, expected", [(19999, False), (20000, True)])
def test_cpu_decision_uses_exact_sample_count_not_rounded_percent(claim, top_count, expected):
    from services.evidence_parsers.cpu_profile import cpu_profile_headline, cpu_summary_facts, parse_collapsed_stacks
    raw = f"a.Hot.run {top_count}\n" + "b 19999\nc 19999\nd 19999\ne 19999\n" + f"f {20004 - top_count}\n"
    summary = cpu_summary_facts(raw.encode())
    assert summary["methods"][0]["percent"] == 20.0
    assert (summary["quality"] == "candidate") is expected
    evidence = _evidence("boundary", evidence_type="cpu_profile", hypothesis_id=claim,
                         attributes=cpu_profile_headline(parse_collapsed_stacks(raw).to_dict()))
    result = CorrelationAnalyzer().analyze("CPU high", [
        {"hypothesis_id": claim, "required_evidence": ["cpu_profile"]}], [evidence])
    assert bool(result.supported_hypotheses) is expected
    assert evidence.attributes["headline_top_self_samples"] == top_count
    if not expected:
        assert any(i.get("field") == "headline_top_self_samples" for i in result.unresolved_items)


@pytest.mark.parametrize("total, expected", [(100, True), (100000, False)])
def test_legacy_rounded_boundary_is_only_accepted_when_unambiguous(total, expected):
    evidence = _evidence("legacy-boundary", evidence_type="cpu_profile", hypothesis_id=HOTSPOT,
                         attributes={"headline_total_samples": total, "headline_top_self_method": "app.Work.run",
                                     "headline_top_self_percent": 20.0})
    result = CorrelationAnalyzer().analyze("CPU high", [
        {"hypothesis_id": HOTSPOT, "required_evidence": ["cpu_profile"]}], [evidence])
    assert bool(result.supported_hypotheses) is expected
