from datetime import datetime, timezone

import pytest

from services.agent_harness.contracts import DiagnosisScope, Evidence
from services.agent_harness.evidence_collector import EvidenceCollector


def _scope():
    return DiagnosisScope(
        scope_type="service",
        cluster_name="prod",
        namespace="orders",
        service_name="orders-api",
        runtime_target={"status": "resolved", "pod_name": "orders-1", "connection_id": "conn-1"},
    )


def _action(**overrides):
    action = {
        "session_id": "session-1",
        "plan_id": "plan-1",
        "action_id": "action-1",
        "plan_step_id": "step-1",
        "hypothesis_id": "h-cpu",
        "role_key": "jvm-role",
        "execution_source": "tool_package",
        "source_id": "pkg-1",
        "source_name": "cpu-snapshot",
        "target": _scope().to_dict(),
        "user_id": 7,
    }
    action.update(overrides)
    return action


def _run(**overrides):
    run = {
        "id": "run-1",
        "user_id": 7,
        "task_id": 42,
        "status": "success",
        "started_at": "2026-07-19T10:00:00+08:00",
        "finished_at": "2026-07-19T10:00:02+08:00",
        "duration_ms": 2000,
        "exit_code": 0,
        "log_path": "data/task_runs/run-1/run.log",
        "result_json": {
            "summary": "CPU snapshot completed",
            "artifacts": [
                {"id": "profile-1", "name": "cpu-profile.html", "type": "profiler", "size": 12},
                {"id": "jfr-1", "name": "recording.jfr", "type": "jfr", "size": 13},
                {"id": "heap-1", "name": "heap.hprof", "type": "heapdump", "size": 14},
                {"id": "thread-1", "name": "threads.txt", "type": "thread_dump", "size": 15},
            ],
        },
    }
    run.update(overrides)
    return run


def test_task_evidence_requires_run_id():
    with pytest.raises(ValueError, match="run_id"):
        EvidenceCollector().from_task_run({"status": "success"}, _action(), _scope())


def test_task_evidence_rejects_wrong_owner_and_preserves_failed_status_without_success_fact():
    collector = EvidenceCollector(owner_id=7)
    with pytest.raises(ValueError, match="owner"):
        collector.from_task_run(_run(user_id=8), _action(), _scope())

    items = collector.from_task_run(_run(status="failed", exit_code=1), _action(), _scope())
    assert items[0].status == "failed"
    assert items[0].run_id == "run-1"


def test_task_evidence_maps_artifacts_log_pointer_and_deduplicates():
    items = EvidenceCollector(owner_id=7).from_task_run(_run(), _action(), _scope())
    assert [item.evidence_type for item in items] == [
        "task_run",
        "profiler_artifact",
        "jfr",
        "heapdump",
        "thread_dump",
    ]
    assert all(item.session_id == "session-1" for item in items)
    assert all(item.plan_id == "plan-1" for item in items)
    assert all(item.action_id == "action-1" for item in items)
    assert items[0].attributes["log_path"].endswith("run.log")
    assert len(EvidenceCollector.dedupe(items + [items[1]])) == len(items)


def test_mcp_task_run_produces_mcp_result_evidence():
    items = EvidenceCollector(owner_id=7).from_task_run(
        _run(result_json={"summary": "MCP JVM dashboard completed", "artifacts": []}),
        _action(
            execution_source="mcp_tool",
            source_name="jvm_dashboard",
            evidence_expectation=["mcp_result"],
        ),
        _scope(),
    )

    assert [item.evidence_type for item in items] == ["mcp_result"]
    assert items[0].source == "jvm_dashboard"
    assert items[0].run_id == "run-1"


def test_diagnosis_capability_run_produces_declared_arthas_output():
    items = EvidenceCollector(owner_id=7).from_task_run(
        _run(result_json={"summary": "Thread snapshot completed", "artifacts": []}),
        _action(
            execution_source="diagnosis_capability",
            source_name="thread-analysis",
            evidence_expectation=["arthas_output"],
        ),
        _scope(),
    )

    assert [item.evidence_type for item in items] == ["arthas_output"]


def test_failed_arthas_run_uses_safe_factual_summary():
    items = EvidenceCollector(owner_id=7).from_task_run(
        _run(
            status="failed",
            exit_code=1,
            result_json={
                "status": "failed",
                "message": "Arthas connection is unavailable",
                "artifacts": [],
            },
        ),
        _action(
            execution_source="diagnosis_capability",
            source_name="thread-analysis",
            evidence_expectation=["arthas_output"],
        ),
        _scope(),
    )

    assert items[0].status == "failed"
    assert "Arthas" not in items[0].summary
    assert "status failed" in items[0].summary


def test_source_specific_evidence_expectation_mismatch_fails_closed():
    with pytest.raises(ValueError, match="evidence expectation"):
        EvidenceCollector(owner_id=7).from_task_run(
            _run(result_json={"summary": "MCP completed", "artifacts": []}),
            _action(
                execution_source="mcp_tool",
                evidence_expectation=["arthas_output"],
            ),
            _scope(),
        )


@pytest.mark.parametrize(
    "payload",
    [
        {"stdout": "secret output"},
        {"command": "kubectl get pods"},
        {"password": "top-secret"},
        {"result": {"raw": "payload"}},
        {"callback": lambda: None},
        {"value": float("nan")},
        {"summary": "x" * 5000},
    ],
)
def test_task_evidence_rejects_unsafe_or_unbounded_payloads(payload):
    run = _run(result_json={"summary": "safe", "artifacts": [dict({"id": "a1", "name": "a1"}, **payload)]})
    with pytest.raises(ValueError):
        EvidenceCollector(owner_id=7).from_task_run(run, _action(), _scope())


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("headline_total_samples", "900"),
        ("headline_total_samples", True),
        ("headline_stack_count", 3.5),
        ("headline_top_self_method", 99),
        ("headline_top_self_percent", "68.89"),
        ("headline_unresolved_percent", False),
        ("headline_top_self_percent", float("inf")),
        ("headline_unresolved_percent", float("nan")),
    ],
)
def test_cpu_profile_facts_reject_malformed_headline_types(field, value):
    run = _run(result_json={
        "summary": "CPU profile completed",
        "artifacts": [{
            "id": "facts-1",
            "artifact_type": "cpu_profile_facts",
            "path": "data/profiler/run-1/profile.facts.json",
            field: value,
        }],
    })

    with pytest.raises(ValueError, match=field):
        EvidenceCollector(owner_id=7).from_task_run(
            run,
            _action(
                execution_source="mcp_tool",
                source_name="profiler_cpu",
                plan_step_id="cpu.profiler",
                evidence_expectation=["cpu_profile"],
            ),
            _scope(),
        )


def test_log_converter_requires_anchor_source_and_valid_time_range():
    collector = EvidenceCollector()
    evidence = collector.from_log_result(
        {
            "source": "application",
            "log_source": "orders-api",
            "external_ref": "log-1",
            "start": "2026-07-19T02:00:00Z",
            "end": "2026-07-19T02:00:03Z",
            "collected_at": "2026-07-19T02:00:04Z",
            "summary": "Three application records were observed",
            "attributes": {"level": "ERROR", "count": 3},
        },
        _scope(),
        _action(),
    )
    assert evidence.evidence_type == "application_log"
    assert evidence.time_range["start"] == "2026-07-19T02:00:00+00:00"
    assert evidence.time_range["end"] == "2026-07-19T02:00:03+00:00"

    with pytest.raises(ValueError, match="external_ref"):
        collector.from_log_result(
            {"log_source": "application", "start": "2026-07-19T02:00:00Z", "end": "2026-07-19T02:00:03Z"},
            _scope(),
            _action(),
        )
    with pytest.raises(ValueError, match="time"):
        collector.from_log_result(
            {
                "log_source": "application",
                "external_ref": "log-2",
                "start": "2026-07-19T03:00:00Z",
                "end": "2026-07-19T02:00:00Z",
                "collected_at": "2026-07-19T03:00:01Z",
            },
            _scope(),
            _action(),
        )


def test_metric_and_k8s_converters_fail_closed_on_nonfinite_and_missing_identity():
    collector = EvidenceCollector()
    metric = collector.from_metric_snapshot(
        {
            "source": "kubelet",
            "source_ref": "metric-1",
            "timestamp": "2026-07-19T02:00:00Z",
            "measurements": {"cpu_percent": 81.5, "memory_bytes": 1024},
            "units": {"cpu_percent": "%", "memory_bytes": "bytes"},
        },
        _scope(),
        _action(),
    )
    assert metric.evidence_type == "metric_snapshot"
    assert metric.attributes["measurements"]["cpu_percent"] == 81.5

    with pytest.raises(ValueError, match="finite"):
        collector.from_metric_snapshot(
            {
                "source": "kubelet",
                "source_ref": "metric-2",
                "timestamp": "2026-07-19T02:00:00Z",
                "measurements": {"cpu_percent": float("inf")},
            },
            _scope(),
            _action(),
        )

    event = collector.from_k8s_event(
        {
            "source": "kubernetes",
            "cluster_name": "prod",
            "namespace": "orders",
            "object_kind": "Pod",
            "object_name": "orders-1",
            "uid": "uid-1",
            "reason": "BackOff",
            "type": "Warning",
            "count": 2,
            "first_timestamp": "2026-07-19T02:00:00Z",
            "last_timestamp": "2026-07-19T02:00:03Z",
            "collected_at": "2026-07-19T02:00:04Z",
        },
        _scope(),
        _action(),
    )
    assert event.evidence_type == "kubernetes_event"
    assert event.external_ref == "uid-1"
    assert event.attributes["reason"] == "BackOff"

    with pytest.raises(ValueError, match="identity"):
        collector.from_k8s_event(
            {"source": "kubernetes", "namespace": "orders", "object_kind": "Pod", "object_name": "orders-1"},
            _scope(),
            _action(),
        )


def test_evidence_is_immutable_and_defensively_copies_snapshots():
    source = {"cpu": {"value": 81}}
    evidence = EvidenceCollector().from_metric_snapshot(
        {
            "source": "kubelet",
            "source_ref": "metric-copy",
            "timestamp": datetime(2026, 7, 19, 2, tzinfo=timezone.utc),
            "measurements": source,
        },
        _scope(),
        _action(),
    )
    source["cpu"]["value"] = 1
    assert evidence.attributes["measurements"]["cpu"]["value"] == 81
    with pytest.raises(TypeError):
        evidence.attributes["new"] = 1


def test_task_evidence_requires_owner_real_times_and_all_action_anchors():
    collector = EvidenceCollector(owner_id=7)

    with pytest.raises(ValueError, match="owner"):
        collector.from_task_run(_run(user_id=None), _action(), _scope())

    with pytest.raises(ValueError, match="owner"):
        collector.from_task_run(_run(), _action(user_id=None), _scope())

    with pytest.raises(ValueError, match="time"):
        collector.from_task_run(_run(started_at=None, finished_at=None), _action(), _scope())

    for field in ("session_id", "plan_id", "action_id", "plan_step_id", "hypothesis_id", "role_key"):
        with pytest.raises(ValueError, match=field):
            collector.from_task_run(_run(), _action(**{field: ""}), _scope())


@pytest.mark.parametrize(
    ("run_update", "result_update", "action_update"),
    [
        ({"stdout": "raw output"}, {}, {}),
        ({"stderr": "raw error"}, {}, {}),
        ({}, {"rawOutput": "raw output"}, {}),
        ({}, {}, {"params": {"command": "kubectl get pods"}}),
        ({"secret": "credential"}, {}, {}),
    ],
)
def test_task_evidence_rejects_nonempty_recursive_raw_output_and_secret_fields(
    run_update, result_update, action_update
):
    run = _run(**run_update)
    result = dict(run["result_json"])
    result.update(result_update)
    run["result_json"] = result
    with pytest.raises(ValueError):
        EvidenceCollector(owner_id=7).from_task_run(run, _action(**action_update), _scope())


def test_empty_compatibility_raw_fields_are_ignored_without_leaking():
    run = _run(stdout="", stderr="", secret="")
    run["result_json"] = {"summary": "safe", "stdout": "", "rawOutput": ""}
    items = EvidenceCollector(owner_id=7).from_task_run(
        run,
        _action(params={"command": "", "secret": ""}),
        _scope(),
    )
    serialized = str([item.to_dict() for item in items])
    assert "stdout" not in serialized
    assert "rawOutput" not in serialized
    assert "secret" not in serialized
    assert "command" not in serialized


def test_evidence_from_dict_is_strict_about_types_unknown_fields_and_content_alias_safety():
    evidence = EvidenceCollector(owner_id=7).from_metric_snapshot(
        {
            "source": "kubelet",
            "source_ref": "metric-strict",
            "timestamp": "2026-07-19T02:00:00Z",
            "measurements": {"cpu_percent": 81.5},
        },
        _scope(),
        _action(),
    )

    unknown = evidence.to_dict()
    unknown["new_field"] = "must reject"
    with pytest.raises(ValueError, match="unsupported evidence field"):
        Evidence.from_dict(unknown)

    unsafe_content = evidence.to_dict()
    unsafe_content["content"] = "stdout: secret output"
    with pytest.raises(ValueError, match="raw|secret"):
        Evidence.from_dict(unsafe_content)

    wrong_type = evidence.to_dict()
    wrong_type["evidence_id"] = 123
    with pytest.raises(ValueError, match="evidence_id"):
        Evidence.from_dict(wrong_type)


def test_evidence_requires_type_specific_stable_anchors_without_synthetic_source_anchor():
    evidence = EvidenceCollector().from_metric_snapshot(
        {
            "source": "kubelet",
            "source_ref": "metric-anchor",
            "timestamp": "2026-07-19T02:00:00Z",
            "measurements": {"cpu_percent": 81.5},
        },
        _scope(),
        _action(),
    )
    payload = evidence.to_dict()
    payload["source_ref"] = ""
    payload["external_ref"] = ""
    payload.pop("provenance_hash")
    with pytest.raises(ValueError, match="anchor"):
        Evidence.from_dict(payload)


def test_provenance_binds_evidence_id_and_dedupe_reports_collisions():
    collector = EvidenceCollector()
    first = collector.from_metric_snapshot(
        {
            "source": "kubelet",
            "source_ref": "metric-collision",
            "timestamp": "2026-07-19T02:00:00Z",
            "measurements": {"cpu_percent": 81.5},
        },
        _scope(),
        _action(),
    )
    first_data = first.to_dict()
    first_data["evidence_id"] = "shared-id"
    first_data.pop("provenance_hash")
    first = Evidence.from_dict(first_data)

    second_data = first.to_dict()
    second_data["summary"] = "different authoritative summary"
    second_data["content"] = second_data["summary"]
    second_data.pop("provenance_hash")
    second = Evidence.from_dict(second_data)

    assert first.provenance_hash != second.provenance_hash
    with pytest.raises(ValueError, match="collision"):
        EvidenceCollector.dedupe([first, second])
    assert len(EvidenceCollector.dedupe([first, first])) == 1


def test_dedupe_keeps_distinct_target_time_artifact_and_run_evidence():
    collector = EvidenceCollector(owner_id=7)
    metric_one = collector.from_metric_snapshot(
        {
            "source": "kubelet",
            "source_ref": "metric-one",
            "timestamp": "2026-07-19T02:00:00Z",
            "measurements": {"cpu_percent": 81.5},
        },
        _scope(),
        _action(target={"pod_name": "orders-1"}),
    )
    metric_two = collector.from_metric_snapshot(
        {
            "source": "kubelet",
            "source_ref": "metric-two",
            "timestamp": "2026-07-19T02:00:01Z",
            "measurements": {"cpu_percent": 81.5},
        },
        _scope(),
        _action(target={"pod_name": "orders-2"}),
    )
    run_one = collector.from_task_run(_run(id="run-one"), _action(), _scope())
    run_two = collector.from_task_run(_run(id="run-two"), _action(), _scope())

    deduped = EvidenceCollector.dedupe([metric_one, metric_two, *run_one, *run_two])

    assert len(deduped) == 12
    assert len({item.evidence_id for item in deduped}) == 12


@pytest.mark.parametrize("status", [None, "", "running", "unknown", "partial", "observed"])
def test_task_run_requires_known_terminal_status(status):
    run = _run()
    if status is None:
        run.pop("status")
    else:
        run["status"] = status
    with pytest.raises(ValueError, match="status"):
        EvidenceCollector(owner_id=7).from_task_run(run, _action(), _scope())


@pytest.mark.parametrize("result_json", [None, "", "not-json", [], "[]"])
def test_task_run_requires_explicit_result_json_object(result_json):
    run = _run(result_json=result_json)
    with pytest.raises(ValueError, match="result_json"):
        EvidenceCollector(owner_id=7).from_task_run(run, _action(), _scope())


def test_task_run_missing_result_json_is_rejected():
    run = _run()
    run.pop("result_json")
    with pytest.raises(ValueError, match="result_json"):
        EvidenceCollector(owner_id=7).from_task_run(run, _action(), _scope())


@pytest.mark.parametrize("status", ["failed", "cancelled"])
def test_failed_or_cancelled_empty_result_still_creates_failure_evidence(status):
    items = EvidenceCollector(owner_id=7).from_task_run(
        _run(status=status, result_json={}),
        _action(),
        _scope(),
    )
    assert items
    assert items[0].status == status


def test_task_run_identity_aliases_must_match_without_coercion():
    with pytest.raises(ValueError, match="alias"):
        EvidenceCollector(owner_id=7).from_task_run(
            _run(run_id="run-2"),
            _action(),
            _scope(),
        )
    with pytest.raises(ValueError, match="owner"):
        EvidenceCollector(owner_id=7).from_task_run(
            _run(owner_user_id=8),
            _action(),
            _scope(),
        )
    with pytest.raises(ValueError, match="plan_step"):
        EvidenceCollector(owner_id=7).from_task_run(
            _run(),
            _action(step_id="step-2"),
            _scope(),
        )

    items = EvidenceCollector(owner_id=7).from_task_run(
        _run(run_id="run-1", owner_user_id=7),
        _action(step_id="step-1"),
        _scope(),
    )
    assert items[0].run_id == "run-1"


def test_provenance_hash_distinguishes_omitted_from_explicit_blank():
    evidence = EvidenceCollector().from_metric_snapshot(
        {
            "source": "kubelet",
            "source_ref": "metric-provenance",
            "timestamp": "2026-07-19T02:00:00Z",
            "measurements": {"cpu_percent": 81.5},
        },
        _scope(),
        _action(),
    )
    omitted = evidence.to_dict()
    omitted.pop("provenance_hash")
    rebuilt = Evidence.from_dict(omitted)
    assert rebuilt.provenance_hash == evidence.provenance_hash

    explicit_blank = evidence.to_dict()
    explicit_blank["provenance_hash"] = ""
    with pytest.raises(ValueError, match="provenance_hash"):
        Evidence.from_dict(explicit_blank)

    invalid_digest = evidence.to_dict()
    invalid_digest["provenance_hash"] = "0" * 64
    with pytest.raises(ValueError, match="provenance_hash"):
        Evidence.from_dict(invalid_digest)


def test_metric_refs_and_kubernetes_counts_keep_exact_factual_types():
    with pytest.raises(ValueError, match="external_ref|source_ref"):
        EvidenceCollector().from_metric_snapshot(
            {
                "source": "kubelet",
                "external_ref": 12,
                "timestamp": "2026-07-19T02:00:00Z",
                "measurements": {"cpu_percent": 81.5},
            },
            _scope(),
            _action(),
        )

    event = {
        "source": "kubernetes",
        "cluster_name": "prod",
        "namespace": "orders",
        "object_kind": "Pod",
        "object_name": "orders-1",
        "uid": "uid-count",
        "first_timestamp": "2026-07-19T02:00:00Z",
        "last_timestamp": "2026-07-19T02:00:03Z",
    }
    for count in (True, 0, -1, 1.0, "2"):
        with pytest.raises(ValueError, match="count"):
            EvidenceCollector().from_k8s_event(
                {**event, "count": count},
                _scope(),
                _action(),
            )


def test_nested_custom_containers_are_rejected_without_invoking_them():
    class CustomDict(dict):
        def items(self):
            raise AssertionError("custom mapping method must not be called")

    with pytest.raises(ValueError, match="live object|plain object"):
        EvidenceCollector().from_metric_snapshot(
            {
                "source": "kubelet",
                "source_ref": "metric-live",
                "timestamp": "2026-07-19T02:00:00Z",
                "measurements": CustomDict({"cpu_percent": 81.5}),
            },
            _scope(),
            _action(),
        )


@pytest.mark.parametrize("attribute_name", ["reasoning_text", "metadata"])
def test_evidence_rejects_non_factual_generic_attributes(attribute_name):
    with pytest.raises(ValueError, match="attribute|metadata|reasoning"):
        Evidence(
            evidence_id="ev-unsafe-attribute",
            evidence_type="metric_snapshot",
            source="kubelet",
            source_ref="metric-unsafe-attribute",
            summary="metric snapshot",
            scope_snapshot={"scope_type": "service", "scope_key": _scope().stable_key()},
            target_snapshot={"pod_name": "orders-1"},
            time_range={"start": "2026-07-19T02:00:00Z", "end": "2026-07-19T02:00:00Z"},
            collected_at="2026-07-19T02:00:00Z",
            attributes={attribute_name: "model reasoning"},
        )


def test_metric_rejects_conflicting_nested_and_top_level_time_ranges():
    with pytest.raises(ValueError, match="time_range"):
        EvidenceCollector().from_metric_snapshot(
            {
                "source": "kubelet",
                "source_ref": "metric-time-alias",
                "timestamp": "2026-07-19T02:00:00Z",
                "time_range": {
                    "start": "2026-07-19T02:00:00Z",
                    "end": "2026-07-19T02:01:00Z",
                },
                "start": "2026-07-19T03:00:00Z",
                "end": "2026-07-19T03:01:00Z",
                "measurements": {"cpu_percent": 81.5},
            },
            _scope(),
            _action(),
        )


def test_task_run_rejects_conflicting_target_and_scope_aliases():
    action = _action(
        scope={
            "scope_type": "service",
            "cluster_name": "prod",
            "namespace": "orders",
            "service_name": "different-service",
        }
    )
    with pytest.raises(ValueError, match="target|scope"):
        EvidenceCollector(owner_id=7).from_task_run(_run(), action, _scope())
