import json
from concurrent.futures import ThreadPoolExecutor

import pytest

from services.agent_harness.memory_candidate_extractor import (
    MemoryCandidateError,
    MemoryCandidateExtractor,
)


def _report(scope_type="service", evidence=True, unresolved=False):
    refs = [{
        "evidence_id": "ev-1",
        "evidence_type": "metric_snapshot",
        "run_id": "run-1",
        "artifact_id": "",
        "external_ref": "",
        "source": "kubelet",
        "source_ref": "metric:ev-1",
        "status": "observed",
    }] if evidence else []
    return {
        "report_id": "report-1",
        "session_id": "session-1",
        "status": "generated",
        "scope": {
            "scope_type": scope_type,
            "cluster_name": "prod" if scope_type == "service" else "",
            "namespace": "orders" if scope_type == "service" else "",
            "service_name": "orders-api" if scope_type == "service" else "",
        },
        "scope_key": "service:prod:orders:orders-api" if scope_type == "service" else "pod:prod:orders:orders-1",
        "problem": "CPU is high",
        "facts": [{"kind": "fact", "text": "Evidence ev-1 records attribute.measurements.cpu_percent=88", "evidence_ids": ["ev-1"]}] if evidence else [],
        "inferences": [] if unresolved else ["CPU saturation is supported"],
        "unresolved_items": [{"code": "missing_evidence"}] if unresolved else [],
        "missing_evidence": ([{"evidence_type": "cpu_profile", "reason": "required CPU evidence was not collected successfully"}] if unresolved else []),
        "root_causes": ([{
            "kind": "inference",
            "text": "CPU saturation is supported by evidence",
            "evidence_ids": ["ev-1"],
            "supporting_evidence_ids": ["ev-1"],
            "contradicting_evidence_ids": [],
            "confidence": 82,
            "hypothesis_id": "h-cpu",
        }] if evidence else []),
        "exclusions": [],
        "root_cause": "CPU saturation is supported by evidence",
        "summary": "Observed CPU saturation",
        "confidence": 82,
        "recommendations": ["Collect a bounded profile"],
        "next_actions": ["Review the next evidence window"],
        "evidence_refs": refs,
        "evidence_ids": [item["evidence_id"] for item in refs],
        "evidence_run_ids": [item["run_id"] for item in refs if item["run_id"]],
        "tags": ["cpu", "agent-report"],
    }


def test_service_candidate_has_deterministic_id_and_exact_metadata(tmp_path):
    extractor = MemoryCandidateExtractor(memory_root=tmp_path)
    first = extractor.extract(_report())
    second = extractor.extract(_report())

    assert len(first) == 1
    assert first[0].candidate_id == second[0].candidate_id
    assert first[0].status == "pending_review"
    assert first[0].source_report_id == "report-1"
    assert first[0].evidence_ids == ["ev-1"]
    assert first[0].evidence_run_ids_json == ["run-1"]
    assert first[0].evidence_case_ids_json == []
    assert first[0].tags == ["cpu", "agent-report"]


def test_append_is_idempotent_atomic_and_never_creates_memory_md(tmp_path):
    extractor = MemoryCandidateExtractor(memory_root=tmp_path)
    first = extractor.append(_report(), user_id=1001)
    second = extractor.append(_report(), user_id=1001)

    assert first["path"].endswith("CANDIDATES.md")
    assert first["path"] == second["path"]
    content = (tmp_path / "services" / "prod" / "orders" / "orders-api" / "CANDIDATES.md").read_text(encoding="utf-8")
    assert content.count("candidate_id:") == 1
    assert "status: pending_review" in content
    assert 'evidence_run_ids_json: ["run-1"]' in content
    assert not (tmp_path / "services" / "prod" / "orders" / "orders-api" / "MEMORY.md").exists()


def test_concurrent_append_keeps_one_candidate_entry(tmp_path):
    extractor = MemoryCandidateExtractor(memory_root=tmp_path)
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: extractor.append(_report(), user_id=1001), range(2)))
    assert results[0]["candidate_ids"] == results[1]["candidate_ids"]
    content = (tmp_path / "services" / "prod" / "orders" / "orders-api" / "CANDIDATES.md").read_text(encoding="utf-8")
    assert content.count("candidate_id:") == 1


@pytest.mark.parametrize("report", [_report(scope_type="pod"), _report(evidence=False)])
def test_non_service_or_unsupported_report_is_rejected(report, tmp_path):
    extractor = MemoryCandidateExtractor(memory_root=tmp_path)
    assert extractor.extract(report) == []
    with pytest.raises(MemoryCandidateError):
        extractor.append(report, user_id=1001)


def test_service_candidate_requires_service_name(tmp_path):
    report = _report()
    report["scope"]["service_name"] = ""
    extractor = MemoryCandidateExtractor(memory_root=tmp_path)

    assert extractor.extract(report) == []
    with pytest.raises(MemoryCandidateError):
        extractor.append(report, user_id=1001)


def test_unresolved_missing_profiler_candidate_preserves_markers_and_is_idempotent(tmp_path):
    extractor = MemoryCandidateExtractor(memory_root=tmp_path)
    report = _report(unresolved=True)

    first = extractor.append(report, user_id=1001, evidence_case_ids=[12])
    second = extractor.append(report, user_id=1001, evidence_case_ids=[12])

    path = tmp_path / "services" / "prod" / "orders" / "orders-api" / "CANDIDATES.md"
    content = path.read_text(encoding="utf-8")
    assert first["appended"] is True
    assert second["appended"] is False
    assert content.count("candidate_id:") == 1
    assert "status: pending_review" in content
    assert "source_report_id: report-1" in content
    assert 'evidence_run_ids_json: ["run-1"]' in content
    assert 'evidence_case_ids_json: ["12"]' in content
    assert "Unresolved:" in content
    assert "Missing evidence: cpu_profile" in content


def test_candidate_content_does_not_copy_raw_evidence_or_model_only_fields(tmp_path):
    report = _report()
    report["stdout"] = "raw output must not be copied"
    report["prompt"] = "secret prompt"
    candidate = MemoryCandidateExtractor(memory_root=tmp_path).extract(report)[0]
    serialized = json.dumps(candidate.to_dict(), ensure_ascii=False)
    assert "stdout" not in serialized
    assert "prompt" not in serialized
    assert "raw output" not in serialized


def test_list_candidates_reads_scope_index_and_promotes_to_memory(tmp_path):
    extractor = MemoryCandidateExtractor(memory_root=tmp_path)
    result = extractor.append(_report(), user_id=1001)
    candidate_id = result["candidate_ids"][0]

    listed = extractor.list_candidates(
        cluster_name="prod", namespace="orders", service_name="orders-api",
    )
    assert [item["candidate_id"] for item in listed] == [candidate_id]
    assert listed[0]["scope"] == {
        "cluster_name": "prod",
        "namespace": "orders",
        "service_name": "orders-api",
    }

    promoted = extractor.promote_candidate(candidate_id, target_doc="MEMORY.md", reviewer="alice")

    assert promoted == {"ok": True, "candidate_id": candidate_id, "promoted_to": "MEMORY.md"}
    doc = tmp_path / "services" / "prod" / "orders" / "orders-api" / "MEMORY.md"
    content = doc.read_text(encoding="utf-8")
    assert "Root cause: CPU saturation" in content
    assert "审核人: `alice`" in content
    assert extractor.list_candidates(status="pending_review") == []
    assert [item["candidate_id"] for item in extractor.list_candidates(status="promoted")] == [candidate_id]

    with pytest.raises(MemoryCandidateError):
        extractor.promote_candidate(candidate_id)


def test_promote_candidate_writes_playbooks_with_reviewed_content(tmp_path):
    extractor = MemoryCandidateExtractor(memory_root=tmp_path)
    report = _report()
    report["summary"] = "Threads blocked on one lock"
    report["root_cause"] = "Lock contention"
    candidate_id = extractor.append(report, user_id=1001)["candidate_ids"][0]

    result = extractor.promote_candidate(
        candidate_id,
        target_doc="PLAYBOOKS.md",
        reviewer="bob",
        edited_content="人工修订后的处置步骤",
    )

    assert result["promoted_to"] == "PLAYBOOKS.md"
    doc = tmp_path / "services" / "prod" / "orders" / "orders-api" / "PLAYBOOKS.md"
    content = doc.read_text(encoding="utf-8")
    assert "人工修订后的处置步骤" in content
    assert "审核人: `bob`" in content
