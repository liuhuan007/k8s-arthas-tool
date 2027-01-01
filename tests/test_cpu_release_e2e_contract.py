"""Contract tests for the CPU release harness.

These tests use fake transports only to validate the harness state machine and
bundle handling. They are not evidence that the protected real G5 gate passed.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
import subprocess
from typing import Any

import pytest

from tools.collect_release_evidence import EvidenceBundleWriter, Redactor, verify_manifest
from tools.run_cpu_release_e2e import (
    BLOCKED,
    FAIL,
    PASS,
    CpuReleaseHarness,
    HarnessConfig,
)

from tools.run_cpu_release_e2e import _has_enabled_model_config


PROFILE = b"java/lang/Thread.run;com/example/HotCpuApplication.spinCpu 100\n"


TARGET = {
    "pod_name": "cpu-hotspot-0",
    "cluster_name": "platform-cluster",
    "namespace": "e2e",
    "container_name": "cpu-hotspot",
}


class FakeApi:
    """Deterministic public-API transport for harness contract tests."""

    def __init__(
        self,
        *,
        plan_order: tuple[str, ...] | None = None,
        model_configs: list[dict] | None = None,
        generation_mode: str = "model_gateway",
        report_version: int = 1,
        report_fact_text: str = "com.example.HotCpuApplication.spinCpu is hot",
    ) -> None:
        self.model_configs = (
            [{"id": 1, "is_enabled": 1}] if model_configs is None else model_configs
        )
        self.generation_mode = generation_mode
        self.report_version = report_version
        self.report_fact_text = report_fact_text
        names = plan_order or (
            "jvm_dashboard",
            "thread_top",
            "thread_stack",
            "jvm_info",
            "profiler_cpu",
        )
        self.actions = [
            {
                "action_id": f"action-{index}",
                "source_id": name,
                "params": {"duration": 30, "event": "cpu"} if name == "profiler_cpu" else {},
                "risk_level": "medium" if name == "profiler_cpu" else "low",
                "requires_confirmation": name == "profiler_cpu",
            }
            for index, name in enumerate(names, start=1)
        ]
        self.requests: list[tuple[str, str, dict | None]] = []

    def request(self, method: str, path: str, payload: dict | None = None) -> Any:
        self.requests.append((method, path, payload))
        if path == "/api/health":
            return {"ok": True, "status": "ready"}
        if path == "/api/auth/login":
            return {"success": True}
        if path == "/api/models/configs":
            return {"configs": self.model_configs}
        if path == "/api/agent/sessions":
            return {"success": True, "session": {"session_id": "session-1"}}
        if path.endswith("/analyze"):
            return {"success": True, "analysis": {"problem_type": "cpu_high"}}
        if path.endswith("/plan"):
            return {
                "success": True,
                "scope": {"runtime_target": dict(TARGET)},
                "plan": {"plan_id": "plan-1", "steps": self.actions},
                "pending_confirmation": {
                    "status": "needs_confirmation",
                    "action_id": self.actions[-1]["action_id"],
                },
            }
        if "/events?" in path:
            return [
                {
                    "type": "evidence",
                    "status": "completed",
                    "action_id": action["action_id"],
                    "run_id": f"run-{index}",
                    "payload": {"run_id": f"run-{index}"},
                }
                for index, action in enumerate(self.actions[:4], start=1)
            ]
        if path.endswith("/evidence"):
            return {
                "success": True,
                "evidence_items": [
                    *[
                        {
                            "evidence_id": f"evidence-{index}",
                            "run_id": f"run-{index}",
                            "source_ref": f"task-run:run-{index}",
                            "summary": "low-risk evidence completed",
                        }
                        for index in range(1, 5)
                    ],
                    {
                        "evidence_id": "evidence-profiler",
                        "target_snapshot": dict(TARGET),
                        "run_id": "run-profiler",
                        "source_ref": "task-run:run-profiler",
                        "status": "success",
                        "attributes": {
                            "headline_total_samples": 100,
                            "headline_stack_count": 1,
                            "headline_top_self_method": "com/example/HotCpuApplication.spinCpu",
                            "headline_top_self_percent": 100.0,
                            "headline_top_self_samples": 100,
                            "headline_unresolved_percent": 0.0,
                            "artifact_refs": [
                                {
                                    "artifact_id": "artifact-1",
                                    "sha256": hashlib.sha256(PROFILE).hexdigest(),
                                    "size": len(PROFILE),
                                    "type": "profiler_artifact",
                                    "format": "collapsed",
                                    "path": "data/profiler/run-profiler/cpu-profile.collapsed",
                                }
                            ]
                        },
                        "summary": "com.example.HotCpuApplication.spinCpu is hot",
                    },
                ],
            }
        if path.endswith("/actions/action-5/confirm"):
            assert payload == {}
            return {
                "success": True,
                "run_id": "run-profiler",
                "profiler_task_id": "profiler-task-1",
                "status": "running",
                "event": {
                    "type": "tool_start",
                    "payload": {
                        "run_id": "run-profiler",
                        "profiler_task_id": "profiler-task-1",
                    },
                },
            }
        if path.endswith("/report"):
            report_json = {
                "report_id": "report-1",
                "version": self.report_version,
                "generation_mode": self.generation_mode,
                "facts": [
                    {
                        "text": self.report_fact_text,
                        "evidence_ids": ["evidence-profiler"],
                    }
                ],
                "inferences": [
                    "CPU dominated by the predictable workload"
                ],
                "unresolved_items": [],
                "supported_hypotheses": ["business_thread_hotspot"],
                "root_causes": [{
                    "hypothesis_id": "business_thread_hotspot", "confidence": 90,
                    "evidence_ids": ["evidence-profiler"], "supporting_evidence_ids": ["evidence-profiler"],
                    "contradicting_evidence_ids": [],
                }],
                "evidence_run_ids": [
                    "run-1",
                    "run-2",
                    "run-3",
                    "run-4",
                    "run-profiler",
                ],
            }
            return {
                "success": True,
                "report": {
                    "report_id": "report-1",
                    "version": self.report_version,
                    "generation_mode": self.generation_mode,
                    "status": "generated",
                    "report_json": report_json,
                },
            }
        if path.endswith("/memory-candidates"):
            assert payload == {"report_id": "report-1"}
            call_count = sum(
                request_path.endswith("/memory-candidates")
                for _, request_path, _ in self.requests
            )
            return {
                "success": True,
                "candidates": {
                    "path": "data/memory/services/candidates.md",
                    "candidate_ids": ["memory-candidate-1"],
                    "candidates": [
                        {
                            "candidate_id": "memory-candidate-1",
                            "status": "pending_review",
                            "source_report_id": "report-1",
                        }
                    ],
                    "appended": call_count == 1,
                },
            }
        raise AssertionError(f"unexpected API request: {method} {path}")

    def download(self, path: str, destination: Path) -> None:
        assert path == "/api/profile/profiler-task-1/download"
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes(PROFILE)


@pytest.mark.parametrize(("count", "share", "leading", "passes"), [
    (19, 100, True, False), (100, 19, True, False), (100, 20, True, True), (200, 35, False, False),
])
def test_release_requires_a_supported_leading_hotspot(count, share, leading, passes):
    from tools.run_cpu_release_e2e import _hot_method_in_facts
    ranking = [{"method": "orders/Service.spin", "percent": share, "samples": count * share // 100}]
    if not leading:
        ranking.insert(0, {"method": "orders/Service.other", "percent": 60, "samples": count * 60 // 100})
    facts = {"total_samples": count, "top_self_methods": ranking}
    assert _hot_method_in_facts(facts, r"orders[.]Service[.]spin") is passes


class FakeKubectl:
    """Minimal kubectl adapter reporting one ready Java workload pod."""

    def run(self, arguments: tuple[str, ...]) -> subprocess.CompletedProcess[str]:
        if "get" in arguments and "pods" in arguments:
            payload = {
                "items": [
                    {
                        "metadata": {"name": TARGET["pod_name"], "uid": "uid-1", "namespace": TARGET["namespace"]},
                        "spec": {"containers": [{"name": "cpu-hotspot", "image": "registry.invalid/hot:1"}]},
                        "status": {
                            "phase": "Running",
                            "conditions": [{"type": "Ready", "status": "True"}],
                            "containerStatuses": [
                                {"name": "cpu-hotspot", "containerID": "container-1", "ready": True}
                            ],
                        },
                    }
                ]
            }
            return subprocess.CompletedProcess(arguments, 0, json.dumps(payload), "")
        if "exec" in arguments:
            return subprocess.CompletedProcess(arguments, 0, "11 2906890263\n", "")
        return subprocess.CompletedProcess(arguments, 1, "", "unsupported")


def _config(tmp_path: Path, **overrides: Any) -> HarnessConfig:
    values: dict[str, Any] = {
        "base_url": "https://example.invalid",
        "username": "release-operator",
        "password": "protected-value",
        "kube_context": "release-context",
        "workload_image": "registry.invalid/hot:1",
        "cluster_name": "platform-cluster",
        "namespace": "e2e",
        "service_name": "cpu-hotspot",
        "container_name": "cpu-hotspot",
        "evidence_dir": tmp_path / "evidence",
        "timeout_seconds": 1,
    }
    values.update(overrides)
    return HarnessConfig(**values)


@pytest.mark.parametrize("value", ["", ".*", "["])
def test_invalid_hotspot_expression_blocks_before_any_call(tmp_path, value):
    api = FakeApi()
    result = CpuReleaseHarness(_config(tmp_path, expected_hot_method_regex=value), api, FakeKubectl()).run()
    assert result.status == BLOCKED
    assert not api.requests


@pytest.mark.parametrize("value", ["", " "])
def test_missing_cluster_context_never_uses_kubectl_default(tmp_path, value):
    api = FakeApi()
    result = CpuReleaseHarness(_config(tmp_path, kube_context=value), api, FakeKubectl()).run()
    assert result.status == BLOCKED and "kube_context" in result.missing_prerequisites
    assert not api.requests


@pytest.mark.parametrize(("call", "output"), [
    (1, "java -jar unrelated.jar"), (1, "1 2\n3 4"), (1, "0 1"), (1, "1 0"),
    (2, "11 2906890264"), (2, "12 2906890263"), (3, "11 2906890264"),
])
def test_jvm_identity_checked_at_each_boundary(tmp_path, call, output):
    class Replaced(FakeKubectl):
        probes = 0

        def run(self, arguments):
            result = super().run(arguments)
            if "exec" in arguments:
                self.probes += 1
                if self.probes == call:
                    result.stdout = output
            return result

    api = FakeApi()
    result = CpuReleaseHarness(_config(tmp_path), api, Replaced()).run()
    assert result.status == (BLOCKED if call == 1 else FAIL)
    assert sum(path.endswith("/confirm") for _, path, _ in api.requests) == (2 if call == 3 else 0)
    assert not any(path.endswith("/report") for _, path, _ in api.requests)


@pytest.mark.parametrize("image", ["", "registry.invalid/not-authorized:2"])
def test_wrong_or_missing_image_stops_before_exec(tmp_path, image):
    class NoExec(FakeKubectl):
        def run(self, arguments):
            assert "exec" not in arguments
            return super().run(arguments)

    api = FakeApi()
    result = CpuReleaseHarness(_config(tmp_path, workload_image=image), api, NoExec()).run()
    assert result.status == BLOCKED
    assert not any(method == "POST" for method, _, _ in api.requests)


@pytest.mark.parametrize("reason", ["hotspot_class_mismatch", "java_process_missing",
                                    "java_process_not_unique", "probe_tool_missing", "java_identity_changed",
                                    "java_identity_unreadable", "private application output"])
def test_target_probe_only_returns_public_diagnostics(tmp_path, reason):
    class Rejected(FakeKubectl):
        def run(self, arguments):
            if "exec" in arguments:
                return subprocess.CompletedProcess(arguments, 0, reason, "private error output")
            return super().run(arguments)

    api = FakeApi()
    result = CpuReleaseHarness(_config(tmp_path), api, Rejected()).run()
    assert result.status == BLOCKED
    assert result.reason_code == ("java_process_unavailable" if "private" in reason else reason)
    assert "private" not in Path(result.manifest_path).read_text(encoding="utf-8")
    assert not any(method == "POST" for method, _, _ in api.requests)


def test_empty_ci_expression_defaults_to_real_method():
    config = HarnessConfig.from_env({"E2E_EXPECTED_HOT_METHOD_REGEX": "", "CPU_E2E_WORKLOAD_IMAGE": "image:1"})
    assert config.expected_hot_method_regex == HarnessConfig().expected_hot_method_regex
    assert config.workload_image == "image:1"


def test_check_target_never_starts_platform_or_issues_release_manifest(tmp_path, monkeypatch, capsys):
    from tools import run_cpu_release_e2e as harness

    config = _config(tmp_path, username="", password="", base_url="")
    monkeypatch.setattr(harness.HarnessConfig, "from_env", lambda: config)
    monkeypatch.setattr(harness.RealKubectl, "run", FakeKubectl.run)
    monkeypatch.setattr(harness.shutil, "which", lambda name: name)
    monkeypatch.setattr(harness, "ReleaseApiClient", lambda *args: pytest.fail("unexpected platform access"))
    assert harness.main(["--check-target"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["status"] == "TARGET_READY"
    assert result["identifiers"]["java_pid"] == "11"
    assert result["identifiers"]["start_ticks"] == "2906890263"
    assert not result["manifest_path"] and not config.evidence_dir.exists()


def test_config_reads_independent_cluster_name() -> None:
    config = HarnessConfig.from_env(
        {
            "E2E_KUBE_CONTEXT": "kubectl-context",
            "E2E_CLUSTER_NAME": "platform-cluster",
        }
    )

    assert config.kube_context == "kubectl-context"
    assert config.cluster_name == "platform-cluster"


def test_missing_real_prerequisite_is_blocked_and_exit_two(tmp_path: Path) -> None:
    result = CpuReleaseHarness(
        _config(tmp_path, base_url=""),
        api_client=FakeApi(),
        kubectl=FakeKubectl(),
    ).run()

    assert result.status == BLOCKED
    assert result.exit_code == 2
    assert "base_url" in result.missing_prerequisites
    manifest = json.loads(Path(result.manifest_path).read_text(encoding="utf-8"))
    assert manifest["status"] == BLOCKED
    assert verify_manifest(Path(result.manifest_path))


def test_contract_violation_is_fail_not_blocked(tmp_path: Path) -> None:
    api = FakeApi(plan_order=("thread_top", "jvm_dashboard", "thread_stack", "jvm_info", "profiler_cpu"))
    result = CpuReleaseHarness(_config(tmp_path), api_client=api, kubectl=FakeKubectl()).run()

    assert result.status == FAIL
    assert result.exit_code == 1
    assert result.reason_code == "cpu_plan_contract_failed"
    assert result.failed_invariants == ["five_step_order"]


def test_complete_fake_flow_validates_state_machine_without_claiming_real_g5(tmp_path: Path) -> None:
    api = FakeApi()
    result = CpuReleaseHarness(_config(tmp_path), api_client=api, kubectl=FakeKubectl()).run()

    assert result.status == PASS
    assert result.exit_code == 0
    assert result.identifiers["profiler_run_id"] == "run-profiler"
    assert result.identifiers["profiler_task_id"] == "profiler-task-1"
    assert result.identifiers["report_id"] == "report-1"
    assert result.identifiers["memory_candidate_ids"] == ["memory-candidate-1"]
    assert result.identifiers["run_ids"] == ["run-1", "run-2", "run-3", "run-4", "run-profiler"]
    session_request = next(
        payload
        for method, path, payload in api.requests
        if method == "POST" and path == "/api/agent/sessions"
    )
    assert session_request["cluster_name"] == "platform-cluster"
    assert session_request["cluster_name"] != _config(tmp_path).kube_context
    assert sum(path.endswith("/actions/action-5/confirm") for _, path, _ in api.requests) == 2
    assert sum(path.endswith("/memory-candidates") for _, path, _ in api.requests) == 2
    manifest_path = Path(result.manifest_path)
    assert verify_manifest(manifest_path)
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    artifact_entry = next(item for item in manifest["files"] if item["path"].endswith("cpu-profile.collapsed"))
    assert artifact_entry["size"] > 0
    assert len(artifact_entry["sha256"]) == 64


@pytest.mark.parametrize(
    ("generation_mode", "report_version", "reason_code", "failed_invariant"),
    [
        (
            "deterministic_fallback",
            1,
            "report_not_model_generated",
            "report_generation_mode",
        ),
        ("model_gateway", 2, "report_version_not_initial", "report_version"),
    ],
)
def test_release_requires_first_model_generated_report(
    tmp_path: Path,
    generation_mode: str,
    report_version: int,
    reason_code: str,
    failed_invariant: str,
) -> None:
    api = FakeApi(
        generation_mode=generation_mode,
        report_version=report_version,
    )

    result = CpuReleaseHarness(_config(tmp_path), api_client=api, kubectl=FakeKubectl()).run()

    assert result.status == FAIL
    assert result.exit_code == 1
    assert result.reason_code == reason_code
    assert result.failed_invariants == [failed_invariant]


def test_report_hotspot_must_be_present_in_facts(tmp_path: Path) -> None:
    result = CpuReleaseHarness(
        _config(tmp_path),
        api_client=FakeApi(report_fact_text="hot method confirmed"),
        kubectl=FakeKubectl(),
    ).run()

    assert result.status == FAIL
    assert result.reason_code == "report_hotspot_facts_missing"
    assert result.failed_invariants == ["report_hotspot_facts"]


@pytest.mark.parametrize(("change", "reason"), [
    ("not_pending", "profiler_confirmation_missing"),
    ("samples", "profiler_facts_mismatch"),
    ("checksum", "profiler_artifact_mismatch"),
    ("run_path", "profiler_artifact_mismatch"),
    ("duplicate", "profiler_artifact_mismatch"),
    ("unknown_source", "report_fact_evidence_missing"),
    ("wrong_source", "report_hotspot_facts_missing"),
    ("metadata_only", "report_hotspot_facts_missing"),
    ("no_diagnosis", "report_hotspot_unsupported"),
    ("no_profile_support", "report_hotspot_unsupported"),
    ("contradiction", "report_hotspot_unsupported"),
    ("not_supported", "report_hotspot_unsupported"),
    ("missing_low_risk_run", "report_run_binding_invalid"),
])
def test_release_rejects_unrelated_profile_or_citation(tmp_path, change, reason):
    class MismatchedApi(FakeApi):
        def request(self, method, path, payload=None):
            response = super().request(method, path, payload)
            if change == "not_pending":
                assert not path.endswith("/confirm")
                if path.endswith("/plan"):
                    response["pending_confirmation"] = None
            if path.endswith("/evidence"):
                if change == "samples":
                    response["evidence_items"][-1]["attributes"]["headline_total_samples"] = 999
                refs = response["evidence_items"][-1]["attributes"]["artifact_refs"]
                if change == "checksum":
                    refs[0]["sha256"] = "0" * 64
                elif change == "run_path":
                    refs[0]["path"] = "data/profiler/another-run/cpu-profile.collapsed"
                elif change == "duplicate":
                    refs.append(dict(refs[0]))
            if path.endswith("/report"):
                report = response["report"]["report_json"]
                fact = report["facts"][0]
                root = report["root_causes"][0]
                if change == "no_diagnosis":
                    report["root_causes"] = []
                elif change == "no_profile_support":
                    root["evidence_ids"] = root["supporting_evidence_ids"] = ["evidence-1"]
                elif change == "contradiction":
                    root["contradicting_evidence_ids"] = ["evidence-2"]
                elif change == "not_supported":
                    report["supported_hypotheses"] = []
                elif change == "missing_low_risk_run":
                    report["evidence_run_ids"].remove("run-2")
                if change == "wrong_source":
                    fact["evidence_ids"] = ["evidence-1"]
                elif change == "unknown_source":
                    fact["evidence_ids"].append("missing")
                elif change == "metadata_only":
                    fact["metadata"] = fact.pop("text")
            assert not path.endswith("/memory-candidates")
            return response

    result = CpuReleaseHarness(_config(tmp_path), api_client=MismatchedApi(), kubectl=FakeKubectl()).run()
    assert result.status == FAIL
    assert result.reason_code == reason


@pytest.mark.parametrize(("call", "field"), [(2, "uid"), (2, "containerID"), (3, "uid")])
def test_pod_replaced_or_container_restarted(tmp_path, call, field):
    class Replaced(FakeKubectl):
        queries = 0

        def run(self, arguments):
            result = super().run(arguments)
            if "get" in arguments:
                self.queries += 1
                if self.queries == call:
                    data = json.loads(result.stdout)
                    pod = data["items"][0]
                    entry = pod["metadata"] if field == "uid" else pod["status"]["containerStatuses"][0]
                    entry[field] = "changed"
                    result.stdout = json.dumps(data)
            return result

    api = FakeApi()
    result = CpuReleaseHarness(_config(tmp_path), api_client=api, kubectl=Replaced()).run()
    assert result.reason_code == "sampling_target_changed"
    assert sum(path.endswith("/confirm") for _, path, _ in api.requests) == (0 if call == 2 else 2)
    assert not any(path.endswith("/report") for _, path, _ in api.requests)


def test_release_accepts_jvm_internal_method_spelling(tmp_path):
    api = FakeApi(report_fact_text="com/example/HotCpuApplication.spinCpu")
    result = CpuReleaseHarness(_config(tmp_path), api_client=api, kubectl=FakeKubectl()).run()
    assert result.status == PASS


def test_evidence_writer_can_record_file_already_in_bundle(tmp_path: Path) -> None:
    writer = EvidenceBundleWriter(tmp_path / "bundle")
    artifact = writer.root / "artifacts" / "cpu-profile.collapsed"
    artifact.parent.mkdir(parents=True, exist_ok=True)
    artifact.write_text("java/lang/Thread.run;com/example/Hot.spinCpu 100\n", encoding="utf-8")

    destination = writer.add_file("artifacts/cpu-profile.collapsed", artifact, "public-api-artifact")
    manifest = writer.write_manifest({"status": PASS})

    assert destination == artifact
    assert verify_manifest(manifest)


def test_redactor_removes_secret_keys_and_bearer_values() -> None:
    redacted = Redactor().redact(
        {
            "password": "do-not-store",
            "nested": {"authorization": "Bearer abc.def", "message": "Bearer xyz"},
        }
    )

    assert redacted["password"] == "[REDACTED]"
    assert redacted["nested"]["authorization"] == "[REDACTED]"
    assert redacted["nested"]["message"] == "[REDACTED]"


@pytest.mark.parametrize("runtime", ["unexpected", "", "AGENTSCOPE"])
def test_invalid_runtime_is_blocked(tmp_path: Path, runtime: str) -> None:
    result = CpuReleaseHarness(
        _config(tmp_path, runtime=runtime),
        api_client=FakeApi(),
        kubectl=FakeKubectl(),
    ).preflight()

    assert result.status == BLOCKED
    assert result.exit_code == 2
    assert "runtime" in result.missing_prerequisites


def test_missing_model_config_is_blocked_before_any_session_is_created(tmp_path: Path) -> None:
    """没有可用模型配置时必须 fail fast，而不是建会话后静默卡在 analysis。"""
    api = FakeApi(model_configs=[])

    result = CpuReleaseHarness(_config(tmp_path), api_client=api, kubectl=FakeKubectl()).run()

    assert result.status == BLOCKED
    assert result.reason_code == "model_gateway_not_configured"
    assert "model_configs" in result.missing_prerequisites
    assert not any(
        path == "/api/agent/sessions" for _, path, _ in api.requests
    ), "must not create a diagnosis session without a usable model"


def test_disabled_model_config_does_not_satisfy_the_probe(tmp_path: Path) -> None:
    api = FakeApi(model_configs=[{"id": 1, "is_enabled": 0}])

    result = CpuReleaseHarness(_config(tmp_path), api_client=api, kubectl=FakeKubectl()).run()

    assert result.status == BLOCKED
    assert result.reason_code == "model_gateway_not_configured"


def test_has_enabled_model_config_helper_shapes() -> None:
    assert _has_enabled_model_config({"configs": [{"id": 1}]}) is True
    assert _has_enabled_model_config({"configs": [{"id": 1, "is_enabled": 1}]}) is True
    assert _has_enabled_model_config({"configs": []}) is False
    assert _has_enabled_model_config({"configs": [{"id": 1, "is_enabled": False}]}) is False
    assert _has_enabled_model_config({"configs": "not-a-list"}) is False
    assert _has_enabled_model_config({}) is False
    assert _has_enabled_model_config(None) is False


@pytest.mark.parametrize("count, expected", [(19999, False), (20000, True), (None, False)])
def test_release_hotspot_rejects_rounded_or_missing_raw_sample_count(count, expected):
    from tools.run_cpu_release_e2e import _hot_method_in_facts
    top = {"method": "orders/Service.spin", "percent": 20.0}
    if count is not None:
        top["samples"] = count
    assert _hot_method_in_facts({"total_samples": 100000, "top_self_methods": [top]},
                                r"orders[.]Service[.]spin") is expected
