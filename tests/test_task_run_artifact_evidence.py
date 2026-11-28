"""Ordinary Task Center artifact parsing: no cluster, database, or arbitrary I/O."""

import hashlib
import struct
from pathlib import Path

import pytest

from services.agent_harness.contracts import DiagnosisScope, Evidence
from services.agent_harness.evidence_collector import EvidenceCollector


OWNER = 11
SCOPE = DiagnosisScope(
    scope_type="pod",
    cluster_name="test-cluster",
    namespace="orders",
    pod_name="orders-1",
    runtime_target={"pod_name": "orders-1", "pod_uid": "uid-1"},
)


def _artifact(tmp_path, name, content, *, run_id="run-1", relative_path=None):
    relative_path = relative_path or name
    path = tmp_path / "data" / "task_runs" / run_id / "artifacts" / relative_path
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)
    return {
        "id": "artifact-" + hashlib.sha1(relative_path.encode()).hexdigest()[:12],
        "name": relative_path,
        "relative_path": relative_path,
        "local_path": str(path),
        "size": len(content),
        "sha256": hashlib.sha256(content).hexdigest(),
        "content_type": "application/octet-stream",
    }


def _collect(tmp_path, artifacts, *, run_id="run-1", result_json=None):
    return EvidenceCollector(owner_id=OWNER).from_task_run(
        {
            "id": run_id,
            "user_id": OWNER,
            "status": "success",
            "exit_code": 0,
            "started_at": "2026-11-28T00:00:00",
            "finished_at": "2026-11-28T00:00:01",
            "result_json": result_json if result_json is not None else {"artifacts": artifacts},
        },
        {"user_id": OWNER, "execution_source": "task_center"},
        SCOPE,
        owner_id=OWNER,
        require_plan_anchors=False,
    )


def _valid_hprof():
    # One reachable primitive byte array, enough for the real HPROF parser.
    segment = (
        b"\xff" + struct.pack(">I", 0x1000)
        + b"\x23" + struct.pack(">I", 0x1000) + struct.pack(">I", 0)
        + struct.pack(">I", 1) + b"\x08a"
    )
    return (
        b"JAVA PROFILE 1.0.2\x00"
        + struct.pack(">I", 4)
        + struct.pack(">Q", 0)
        + b"\x0c" + struct.pack(">I", 0) + struct.pack(">I", len(segment)) + segment
    )


VALID_ARTIFACTS = [
    ("cpu.txt", b"com/example/Hot.spin 7\ncom/example/Worker.run 3\n", "cpu_profile_facts", "headline_total_samples", 10),
    ("gc.log", b"[0.1s] GC(1) Pause Young (Allocation Failure) 10M->2M(20M) 3.0ms\n", "gc_log_facts", "headline_pause_count", 1),
    ("threads.txt", b'"main" #1 prio=5 runnable\n java.lang.Thread.State: RUNNABLE\n at com/example/Main.run(Main.java:1)\n', "thread_dump_facts", "headline_thread_count", 1),
    ("heap.hprof", _valid_hprof(), "heap_facts", "headline_object_count", 1),
]


@pytest.mark.parametrize("name,content,evidence_type,headline,value", VALID_ARTIFACTS)
def test_supported_artifact_produces_independent_factual_evidence(tmp_path, monkeypatch, name, content, evidence_type, headline, value):
    monkeypatch.chdir(tmp_path)
    artifact = _artifact(tmp_path, name, content)
    items = _collect(tmp_path, [artifact])

    assert [item.evidence_type for item in items] == ["task_run", evidence_type]
    item = items[1]
    assert item.status == "success"
    assert item.artifact_id == artifact["id"]
    assert item.run_id == "run-1"
    assert item.attributes["sha256"] == artifact["sha256"]
    assert item.attributes[headline] == value
    assert item.integrity["original_run_id"] == "run-1"
    assert item.integrity["artifact_type"]
    assert item.integrity["parser_version"]
    assert item.integrity["parser_facts"]


def test_task_center_persisted_artifact_refs_and_output_are_ingested(tmp_path, monkeypatch):
    from services.run_log_store import RunLogStore, build_result_payload

    monkeypatch.chdir(tmp_path)
    artifact = _artifact(tmp_path, "cpu.txt", VALID_ARTIFACTS[0][1])
    result = build_result_payload(
        RunLogStore(tmp_path / "task-logs"), "run-1", status="success",
        command="read-only collector", stdout="CPU samples collected",
        stderr="benign diagnostic warning", exit_code=0, artifacts=[artifact],
    )
    assert "artifact_refs" in result and "artifacts" not in result
    assert result["summary"]["stdout"]

    items = _collect(tmp_path, [], result_json=result)

    assert [item.evidence_type for item in items] == ["task_run", "cpu_profile_facts"]
    assert items[1].status == "success"
    assert items[1].artifact_id == artifact["id"]


def test_run_directory_name_does_not_select_artifact_parser(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    artifact = _artifact(tmp_path, "gc.log", VALID_ARTIFACTS[1][1], run_id="cpu-run-1")
    artifact["local_path"] = artifact["local_path"].replace("\\", "/")
    item = _collect(tmp_path, [artifact], run_id="cpu-run-1")[1]
    assert item.evidence_type == "gc_log_facts"
    assert item.status == "success"


@pytest.mark.parametrize("name,content,evidence_type,headline,value", VALID_ARTIFACTS)
def test_malformed_supported_artifact_never_becomes_parsed_success(tmp_path, monkeypatch, name, content, evidence_type, headline, value):
    monkeypatch.chdir(tmp_path)
    artifact = _artifact(tmp_path, name, b"not a valid diagnostic artifact")
    items = _collect(tmp_path, [artifact])

    item = items[1]
    assert item.evidence_type == evidence_type
    assert item.status == "failed"
    assert item.integrity["error_category"] == "artifact_parse_failed"
    assert item.artifact_id == artifact["id"]
    assert item.attributes["sha256"] == artifact["sha256"]
    assert "parser_facts" not in item.integrity
    assert not any(key.startswith("headline_") for key in item.attributes)


def test_oversized_artifact_fails_without_loading_its_contents(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    artifact = _artifact(tmp_path, "cpu.txt", b"")
    artifact.pop("size", None)
    artifact.pop("sha256", None)
    with Path(artifact["local_path"]).open("r+b") as stream:
        stream.truncate(256 * 1024 * 1024 + 1)

    item = _collect(tmp_path, [artifact])[1]

    assert item.status == "failed"
    assert item.integrity["error_category"] == "artifact_too_large"
    assert "parser_facts" not in item.integrity


def test_each_artifact_is_independent_and_unsupported_artifact_fails(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    valid = _artifact(tmp_path, "cpu.txt", VALID_ARTIFACTS[0][1])
    unsupported = _artifact(tmp_path, "flame.html", b"<html>flame graph</html>")
    missing = _artifact(tmp_path, "missing-cpu.txt", b"gone")
    Path(missing["local_path"]).unlink()

    items = _collect(tmp_path, [valid, unsupported, missing])
    assert len(items) == 4
    assert [item.artifact_id for item in items[1:]] == [valid["id"], unsupported["id"], missing["id"]]
    assert items[1].status == "success"
    assert items[2].status == items[3].status == "failed"
    assert items[2].integrity["error_category"] == "artifact_unsupported"
    assert items[3].integrity["error_category"] == "artifact_missing"


@pytest.mark.parametrize("mismatch,category", [("sha256", "artifact_sha256_mismatch"), ("size", "artifact_size_mismatch")])
def test_artifact_digest_or_size_mismatch_is_not_parsed(tmp_path, monkeypatch, mismatch, category):
    monkeypatch.chdir(tmp_path)
    artifact = _artifact(tmp_path, "cpu.txt", VALID_ARTIFACTS[0][1])
    artifact[mismatch] = "0" * 64 if mismatch == "sha256" else 999
    item = _collect(tmp_path, [artifact])[1]

    assert item.status == "failed"
    assert item.integrity["error_category"] == category
    assert "parser_facts" not in item.integrity
    assert not any(key.startswith("headline_") for key in item.attributes)


def test_missing_digest_is_computed_and_preserved(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    artifact = _artifact(tmp_path, "cpu.txt", VALID_ARTIFACTS[0][1])
    expected = artifact.pop("sha256")
    item = _collect(tmp_path, [artifact])[1]
    assert item.status == "success"
    assert item.attributes["sha256"] == expected


def test_arbitrary_file_outside_run_directories_is_rejected(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    secret = tmp_path / "private.txt"
    secret.write_bytes(VALID_ARTIFACTS[0][1])
    artifact = _artifact(tmp_path, "cpu.txt", b"")
    artifact.update(local_path=str(secret), relative_path="cpu.txt")
    item = _collect(tmp_path, [artifact])[1]
    assert item.status == "failed"
    assert item.integrity["error_category"] == "artifact_path_rejected"


@pytest.mark.parametrize("relative_path", ["../private/cpu.txt", "nested/../../private/cpu.txt", "/etc/passwd", "C:\\private\\cpu.txt"])
def test_artifact_path_traversal_is_rejected(tmp_path, monkeypatch, relative_path):
    monkeypatch.chdir(tmp_path)
    artifact = _artifact(tmp_path, "safe.txt", b"safe")
    artifact["relative_path"] = relative_path
    item = _collect(tmp_path, [artifact])[1]
    assert item.status == "failed"
    assert item.integrity["error_category"] == "artifact_path_rejected"


def test_symlink_artifact_is_rejected(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    artifact = _artifact(tmp_path, "cpu.txt", VALID_ARTIFACTS[0][1])
    path = Path(artifact["local_path"])
    real_is_symlink = Path.is_symlink
    # Simulate a link without requiring Windows symlink privileges.
    monkeypatch.setattr(
        Path,
        "is_symlink",
        lambda self: self == path or real_is_symlink(self),
    )
    item = _collect(tmp_path, [artifact])[1]
    assert item.status == "failed"
    assert item.integrity["error_category"] == "artifact_path_rejected"


def test_artifact_identity_is_run_type_id_and_parser_version(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    artifact = _artifact(tmp_path, "cpu.txt", VALID_ARTIFACTS[0][1])
    first = _collect(tmp_path, [artifact])[1]
    replay = _collect(tmp_path, [artifact])[1]
    other_run = _collect(tmp_path, [artifact], run_id="run-2")[1]

    assert EvidenceCollector.dedupe([first, replay]) == [first]
    assert EvidenceCollector.dedupe([first, other_run]) == [first, other_run]

    variants = []
    for key, value in (("evidence_type", "profiler_artifact"), ("artifact_id", "artifact-other")):
        payload = first.to_dict()
        payload[key] = value
        payload.pop("evidence_id")
        payload.pop("provenance_hash")
        payload["attributes"] = {}
        variants.append(Evidence.from_dict(payload))
    payload = first.to_dict()
    payload["integrity"]["parser_version"] = "cpu-collapsed-v2"
    payload.pop("evidence_id")
    payload.pop("provenance_hash")
    variants.append(Evidence.from_dict(payload))

    assert len(EvidenceCollector.dedupe([first, *variants])) == 4
