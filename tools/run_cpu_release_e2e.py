#!/usr/bin/env python3
"""Real, no-mock CPU-high release harness."""

from __future__ import annotations

import argparse
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
import hashlib
import http.cookiejar
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import time
from typing import Any, Mapping, Optional, Protocol, Sequence
from urllib.error import HTTPError, URLError
from urllib.request import HTTPCookieProcessor, Request, build_opener


PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from tools.collect_release_evidence import EvidenceBundleWriter, verify_manifest


PASS = "PASS"
FAIL = "FAIL"
BLOCKED = "BLOCKED"
# The release image runs exactly one JVM by main class. Never return argv or environment.
_HOTSPOT_PROBE = r"""
set -eu
blocked() { printf '%s\n' "$1"; exit 0; }
for tool in awk tr; do command -v "$tool" >/dev/null || blocked probe_tool_missing; done
pid=
for comm in /proc/[0-9]*/comm; do
    [ -r "$comm" ] || continue
    read -r name < "$comm" || continue
    [ "$name" = java ] || continue
    [ -z "$pid" ] || blocked java_process_not_unique
    dir=${comm%/comm}
    pid=${dir##*/}
done
[ -n "$pid" ] || blocked java_process_missing
ticks() { awk '{print $22}' "/proc/$pid/stat"; }
before=$(ticks) || blocked java_identity_unreadable
[ -r "/proc/$pid/cmdline" ] || blocked java_identity_unreadable
tr '\000' '\n' < "/proc/$pid/cmdline" | awk '
    NR == 1 { next }
    seen { next }
    cp == 1 { if ($0 != "/app/cpu-hotspot.jar") exit 1; cp = 2; next }
    cp == 2 { if ($0 != "com.example.HotCpuApplication") exit 1; seen = 1; next }
    $0 == "-cp" { cp = 1; next }
    $0 !~ /^-/ || $0 == "-jar" { exit 1 }
    END { if (!seen) exit 1 }
' || blocked hotspot_class_mismatch
[ "$before" = "$(ticks)" ] || blocked java_identity_changed
printf '%s %s\n' "$pid" "$before"
"""
_PROBE_REASONS = {"probe_tool_missing", "java_process_missing", "java_process_not_unique",
                  "java_identity_unreadable", "hotspot_class_mismatch", "java_identity_changed"}
_FIXED_CAPABILITIES = (
    "jvm_dashboard",
    "thread_top",
    "thread_stack",
    "jvm_info",
    "profiler_cpu",
)


@dataclass(frozen=True)
class HarnessConfig:
    base_url: str = ""
    username: str = ""
    password: str = ""
    kube_context: str = ""
    cluster_name: str = ""
    namespace: str = ""
    service_name: str = ""
    container_name: str = ""
    workload_image: str = ""
    expected_hot_method_regex: str = r"com\.example\.HotCpuApplication\.spinCpu"
    evidence_dir: Path = Path("evidence")
    runtime: str = "builtin"
    timeout_seconds: int = 180

    @classmethod
    def from_env(cls, environ: Mapping[str, str] | None = None) -> "HarnessConfig":
        values = os.environ if environ is None else environ
        return cls(
            base_url=str(values.get("E2E_BASE_URL", "")).rstrip("/"),
            username=str(values.get("E2E_USERNAME", "")),
            password=str(values.get("E2E_PASSWORD", "")),
            kube_context=str(values.get("E2E_KUBE_CONTEXT", "")).strip(),
            workload_image=str(values.get("CPU_E2E_WORKLOAD_IMAGE", "")).strip(),
            cluster_name=str(values.get("E2E_CLUSTER_NAME", "")),
            namespace=str(values.get("E2E_NAMESPACE", "")),
            service_name=str(values.get("E2E_SERVICE_NAME", "")),
            container_name=str(values.get("E2E_CONTAINER_NAME", "")),
            expected_hot_method_regex=str(values.get("E2E_EXPECTED_HOT_METHOD_REGEX") or cls.expected_hot_method_regex),
            evidence_dir=Path(str(values.get("E2E_EVIDENCE_DIR", "evidence"))),
            runtime=str(values.get("E2E_RUNTIME", "builtin")).lower(),
            timeout_seconds=int(str(values.get("E2E_TIMEOUT_SECONDS", "180"))),
        )


@dataclass(frozen=True)
class HarnessResult:
    status: str
    exit_code: int
    reason_code: str = ""
    identifiers: dict[str, Any] = field(default_factory=dict)
    missing_prerequisites: list[str] = field(default_factory=list)
    failed_invariants: list[str] = field(default_factory=list)
    manifest_path: str = ""


class ApiTransport(Protocol):
    def request(self, method: str, path: str, payload: dict | None = None) -> Any:
        ...

    def download(self, path: str, destination: Path) -> None:
        ...


class KubectlTransport(Protocol):
    def run(self, arguments: Sequence[str]) -> subprocess.CompletedProcess[str]:
        ...


class ReleaseApiClient:
    """Cookie-authenticated public API client used by the real harness."""

    def __init__(self, config: HarnessConfig) -> None:
        self.config = config
        jar = http.cookiejar.CookieJar()
        self._opener = build_opener(HTTPCookieProcessor(jar))

    def request(self, method: str, path: str, payload: dict | None = None) -> Any:
        data = None
        headers = {"Accept": "application/json"}
        if payload is not None:
            data = json.dumps(payload).encode("utf-8")
            headers["Content-Type"] = "application/json"
        request = Request(
            f"{self.config.base_url}{path}",
            data=data,
            headers=headers,
            method=method,
        )
        with self._opener.open(request, timeout=20) as response:
            raw = response.read()
            return json.loads(raw.decode("utf-8")) if raw else {}

    def download(self, path: str, destination: Path) -> None:
        destination.parent.mkdir(parents=True, exist_ok=True)
        url = path if path.startswith(("http://", "https://")) else f"{self.config.base_url}/{path.lstrip('/')}"
        request = Request(url, method="GET")
        with self._opener.open(request, timeout=60) as response:
            with destination.open("wb") as output:
                shutil.copyfileobj(response, output)


class RealKubectl:
    def __init__(self, context: str) -> None:
        self.context = context

    def run(self, arguments: Sequence[str]) -> subprocess.CompletedProcess[str]:
        command = ["kubectl"]
        if self.context:
            command.extend(["--context", self.context])
        command.extend(arguments)
        return subprocess.run(command, encoding="utf-8", errors="replace", capture_output=True, timeout=30, check=False)


class TargetRejected(Exception):
    """Only predefined non-sensitive reasons may cross the target-check boundary."""


class ReleaseTargetProbe:
    """Read-only target checks shared by operators and the protected release job."""

    def __init__(self, config: HarnessConfig, kubectl: KubectlTransport | None = None):
        self.config = config
        self.kubectl = kubectl or RealKubectl(config.kube_context)

    def missing_config(self) -> list[str]:
        missing = []
        required = {
            "kube_context": self.config.kube_context,
            "workload_image": self.config.workload_image,
            "cluster_name": self.config.cluster_name,
            "namespace": self.config.namespace,
            "service_name": self.config.service_name,
            "container_name": self.config.container_name,
        }
        missing.extend(name for name, value in required.items() if not value.strip())
        try:
            pattern = self.config.expected_hot_method_regex
            if not pattern.strip() or re.search(pattern, ""):
                missing.append("expected_hot_method_regex")
        except re.error:
            missing.append("expected_hot_method_regex")
        if shutil.which("kubectl") is None and isinstance(self.kubectl, RealKubectl):
            missing.append("kubectl")
        return missing

    def _ready_target(self) -> dict[str, str]:
        result = self.kubectl.run((
            "-n", self.config.namespace, "get", "pods", "-l",
            f"app={self.config.service_name}", "-o", "json",
        ))
        if result.returncode != 0:
            raise OSError("Kubernetes Pod query failed")
        try:
            ready = [
                pod for pod in json.loads(result.stdout)["items"]
                if not pod["metadata"].get("deletionTimestamp")
                and any(condition.get("type") == "Ready" and condition.get("status") == "True"
                        for condition in pod["status"].get("conditions", []))
            ]
            if len(ready) != 1:
                return {}
            pod = ready[0]
            spec, = [entry for entry in pod["spec"]["containers"] if entry["name"] == self.config.container_name]
            if pod["metadata"]["namespace"] != self.config.namespace or pod["status"]["phase"] != "Running":
                return {}
            if spec["image"] != self.config.workload_image:
                raise TargetRejected("workload_image_mismatch")
            container, = [
                entry for entry in pod["status"]["containerStatuses"]
                if entry["name"] == self.config.container_name and entry.get("ready") is True
            ]
            target = {
                "pod_name": pod["metadata"]["name"],
                "pod_uid": pod["metadata"]["uid"],
                "container_name": container["name"],
                "container_id": container["containerID"],
                "namespace": self.config.namespace,
                "cluster_name": self.config.cluster_name,
            }
            if not all(isinstance(value, str) and value for value in target.values()):
                return {}
            return target
        except (AttributeError, TypeError, KeyError, ValueError):
            return {}

    def _jvm_identity(self, target: dict[str, str]) -> dict[str, str]:
        probe = self.kubectl.run((
            "-n", target["namespace"], "exec", target["pod_name"], "-c", target["container_name"],
            "--", "sh", "-c", _HOTSPOT_PROBE,
        ))
        if probe.returncode == 0 and probe.stdout.strip() in _PROBE_REASONS:
            raise TargetRejected(probe.stdout.strip())
        match = re.fullmatch(r"([1-9][0-9]{0,9}) ([1-9][0-9]{0,19})", probe.stdout.strip())
        if probe.returncode != 0 or not match:
            return {}
        return {"java_pid": match[1], "start_ticks": match[2]}

    def unchanged(self, expected: dict[str, str]) -> bool:
        try:
            target = self._ready_target()
            if not target or any(expected.get(k) != v for k, v in target.items()):
                return False
            return {**target, **self._jvm_identity(target)} == expected
        except TargetRejected:
            return False

    def check(self) -> HarnessResult:
        missing = self.missing_config()
        if missing:
            return HarnessResult(BLOCKED, 2, "prerequisites_missing", missing_prerequisites=missing)
        try:
            identity = self._ready_target()
        except TargetRejected as error:
            return HarnessResult(BLOCKED, 2, str(error), missing_prerequisites=["workload_image"])
        except (OSError, subprocess.TimeoutExpired):
            return HarnessResult(BLOCKED, 2, "kubernetes_unavailable", missing_prerequisites=["kubernetes"])
        if not identity:
            return HarnessResult(BLOCKED, 2, "ready_java_pod_not_unique", missing_prerequisites=["java_pod"])
        try:
            jvm = self._jvm_identity(identity)
        except TargetRejected as error:
            return HarnessResult(BLOCKED, 2, str(error), missing_prerequisites=["java_process"])
        except (OSError, subprocess.TimeoutExpired):
            jvm = {}
        if not jvm:
            return HarnessResult(BLOCKED, 2, "java_process_unavailable", missing_prerequisites=["java_process"])
        identity.update(jvm)
        return HarnessResult("TARGET_READY", 0, identifiers=identity)


class CpuReleaseHarness:
    """Validate the externally deployed product only through public API and kubectl."""

    def __init__(
        self,
        config: HarnessConfig,
        api_client: ApiTransport | None = None,
        kubectl: KubectlTransport | None = None,
    ) -> None:
        self.config = config
        self.api = api_client or ReleaseApiClient(config)
        self.target = ReleaseTargetProbe(config, kubectl)
        timestamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        self.bundle = EvidenceBundleWriter(config.evidence_dir / timestamp)

    def preflight(self) -> HarnessResult:
        missing = self.target.missing_config()
        missing.extend(name for name in ("base_url", "username", "password") if not getattr(self.config, name).strip())
        if self.config.runtime not in {"builtin", "agentscope"}:
            missing.append("runtime")
        if missing:
            return self._finish(BLOCKED, "prerequisites_missing", missing=missing)
        try:
            health = self.api.request("GET", "/api/health")
        except (HTTPError, URLError, TimeoutError, OSError, ValueError):
            return self._finish(BLOCKED, "platform_unreachable", missing=["platform_health"])
        if not isinstance(health, dict) or health.get("ok") is not True or health.get("status") != "ready":
            return self._finish(BLOCKED, "platform_not_ready", missing=["platform_health"])
        result = self.target.check()
        if result.status != "TARGET_READY":
            return self._finish(BLOCKED, result.reason_code, missing=result.missing_prerequisites)
        self.bundle.add_json("kubernetes/pod-snapshot.json", result.identifiers, "kubectl")
        return HarnessResult(PASS, 0, identifiers=result.identifiers)

    def run(self) -> HarnessResult:
        preflight = self.preflight()
        if preflight.status != PASS:
            return preflight
        pod_name = str(preflight.identifiers["pod_name"])
        try:
            self.api.request(
                "POST",
                "/api/auth/login",
                {"username": self.config.username, "password": self.config.password},
            )
            model_configs = self.api.request("GET", "/api/models/configs")
            if not _has_enabled_model_config(model_configs):
                return self._finish(
                    BLOCKED,
                    "model_gateway_not_configured",
                    missing=["model_configs"],
                )
            session = self.api.request(
                "POST",
                "/api/agent/sessions",
                {
                    "scene": "diagnosis",
                    "scope_type": "service",
                    "cluster_name": self.config.cluster_name,
                    "namespace": self.config.namespace,
                    "service_name": self.config.service_name,
                    "container_name": self.config.container_name,
                    "problem": "该服务 CPU 持续过高，请定位热点线程和方法",
                },
            )
            session_payload = session.get("session") if isinstance(session, dict) else None
            if not isinstance(session_payload, dict):
                session_payload = session if isinstance(session, dict) else {}
            session_id = str(
                session_payload.get("id")
                or session_payload.get("session_id")
                or session.get("session_id")
                or ""
            )
            if not session_id:
                return self._finish(FAIL, "session_creation_failed", failed=["session_id"])
            analysis = self.api.request("POST", f"/api/agent/sessions/{session_id}/analyze", {})
            plan = self.api.request("POST", f"/api/agent/sessions/{session_id}/plan", {})
            self.bundle.add_json("agent/session.json", session, "public-api")
            self.bundle.add_json("agent/analysis.json", analysis, "public-api")
            self.bundle.add_json("agent/plan.json", plan, "public-api")
            actions = _extract_actions(plan)
            names = tuple(_action_capability_name(action) for action in actions)
            if names != _FIXED_CAPABILITIES:
                return self._finish(FAIL, "cpu_plan_contract_failed", failed=["five_step_order"])
            pending_confirmation = plan.get("pending_confirmation") if isinstance(plan, dict) else None
            profiler = actions[-1]
            if not (
                profiler.get("requires_confirmation") is True
                and isinstance(pending_confirmation, dict)
                and pending_confirmation.get("status") == "needs_confirmation"
                and pending_confirmation.get("action_id") == (profiler.get("action_id") or profiler.get("id"))
            ):
                return self._finish(FAIL, "profiler_confirmation_missing", failed=["profiler_state"])
            action_id = str(profiler.get("action_id") or profiler.get("id") or "")
            if not action_id:
                return self._finish(FAIL, "profiler_action_id_missing", failed=["action_id"])
            params = profiler.get("params") or profiler.get("parameters") or {}
            if int(params.get("duration", 0)) != 30 or params.get("event") != "cpu":
                return self._finish(FAIL, "profiler_parameters_invalid", failed=["duration_event"])
            deadline = time.monotonic() + self.config.timeout_seconds
            while time.monotonic() < deadline:
                events = self.api.request(
                    "GET", f"/api/agent/sessions/{session_id}/events?after_sequence=0"
                )
                completed_low_risk_run_ids = _completed_low_risk_run_ids(events, actions[:4])
                if len(set(completed_low_risk_run_ids)) == 4:
                    break
                time.sleep(2)
            else:
                return self._finish(FAIL, "low_risk_runs_incomplete", failed=["four_low_risk_runs"])
            target = preflight.identifiers
            if not _same_target(plan.get("scope"), target) or not self.target.unchanged(target):
                return self._finish(FAIL, "sampling_target_changed", failed=["target_before_confirmation"])
            first_confirm = self.api.request(
                "POST",
                f"/api/agent/sessions/{session_id}/actions/{action_id}/confirm",
                {},
            )
            second_confirm = self.api.request(
                "POST",
                f"/api/agent/sessions/{session_id}/actions/{action_id}/confirm",
                {},
            )
            first_run_id = str(first_confirm.get("run_id") or "")
            second_run_id = str(second_confirm.get("run_id") or "")
            first_profiler_task_id = _profiler_task_id(first_confirm)
            second_profiler_task_id = _profiler_task_id(second_confirm)
            if not first_run_id or first_run_id != second_run_id or first_run_id in completed_low_risk_run_ids:
                return self._finish(FAIL, "profiler_confirmation_not_idempotent", failed=["unique_run"])
            if (
                not first_profiler_task_id
                or first_profiler_task_id != second_profiler_task_id
            ):
                return self._finish(
                    FAIL,
                    "profiler_task_binding_invalid",
                    failed=["profiler_task_id"],
                )
            profiler_download_ref = f"/api/profile/{first_profiler_task_id}/download"
            deadline = time.monotonic() + self.config.timeout_seconds
            evidence = {}
            profiler_evidence = {}
            while time.monotonic() < deadline:
                evidence = self.api.request(
                    "GET", f"/api/agent/sessions/{session_id}/evidence"
                )
                profiler_evidence = _find_run_evidence(evidence, first_run_id)
                if profiler_evidence:
                    break
                time.sleep(2)
            else:
                return self._finish(FAIL, "profiler_artifact_missing", failed=["collapsed_artifact"])
            if (not _same_target(profiler_evidence.get("target_snapshot"), target)
                    or not self.target.unchanged(target)):
                return self._finish(FAIL, "sampling_target_changed", failed=["target_after_sampling"])
            artifact = self.bundle.root / "artifacts" / "cpu-profile.collapsed"
            self.api.download(profiler_download_ref, artifact)
            if not _matches_profile(profiler_evidence, first_run_id, artifact):
                return self._finish(FAIL, "profiler_artifact_mismatch", failed=["artifact_binding"])
            facts = _parse_collapsed_artifact(artifact)
            if facts is None or artifact.stat().st_size == 0:
                return self._finish(FAIL, "profiler_artifact_invalid", failed=["collapsed_artifact"])
            if not _matches_headline(profiler_evidence, facts):
                return self._finish(FAIL, "profiler_facts_mismatch", failed=["profile_headline"])
            if not _hot_method_in_facts(facts, self.config.expected_hot_method_regex):
                return self._finish(FAIL, "expected_hot_method_not_found", failed=["hot_method"])
            self.bundle.add_json(
                "artifacts/cpu-profile-facts.json", facts, "public-api-artifact"
            )
            evidence_run_ids = _all_evidence_run_ids(evidence)
            expected_run_ids = {*completed_low_risk_run_ids, first_run_id}
            missing_evidence_run_ids = sorted(expected_run_ids - evidence_run_ids)
            if missing_evidence_run_ids:
                return self._finish(
                    FAIL,
                    "evidence_run_binding_invalid",
                    failed=["task_log_api_evidence_run_id"],
                )
            report_response = self.api.request("POST", f"/api/agent/sessions/{session_id}/report", {})
            report_projection = (
                report_response.get("report")
                if isinstance(report_response, dict)
                else None
            )
            if not isinstance(report_projection, dict):
                return self._finish(
                    FAIL,
                    "report_projection_invalid",
                    failed=["report_projection"],
                )
            report = report_projection.get("report_json")
            if not isinstance(report, dict):
                return self._finish(
                    FAIL,
                    "report_projection_invalid",
                    failed=["report_json"],
                )
            if not all(key in report for key in ("facts", "inferences", "unresolved_items")):
                return self._finish(FAIL, "report_layering_invalid", failed=["report_layers"])
            if (
                report_projection.get("generation_mode") != "model_gateway"
                or report.get("generation_mode") != "model_gateway"
            ):
                return self._finish(
                    FAIL,
                    "report_not_model_generated",
                    failed=["report_generation_mode"],
                )
            if (
                type(report_projection.get("version")) is not int
                or report_projection["version"] != 1
                or type(report.get("version")) is not int
                or report["version"] != 1
            ):
                return self._finish(
                    FAIL,
                    "report_version_not_initial",
                    failed=["report_version"],
                )
            evidence_ids = {
                item["evidence_id"] for item in _extract_runs(evidence)
                if isinstance(item.get("evidence_id"), str) and item["evidence_id"].strip()
                and _evidence_run_id(item) in expected_run_ids
            }
            report_facts = report.get("facts")
            if (
                not isinstance(report_facts, list)
                or not report_facts
                or not all(
                    isinstance(fact, dict)
                    and isinstance(fact.get("evidence_ids"), list)
                    and bool(fact["evidence_ids"])
                    and all(isinstance(ref, str) and ref in evidence_ids for ref in fact["evidence_ids"])
                    for fact in report_facts
                )
            ):
                return self._finish(
                    FAIL,
                    "report_fact_evidence_missing",
                    failed=["report_fact_evidence"],
                )
            if not any(
                profiler_evidence.get("evidence_id") in fact["evidence_ids"]
                and isinstance(fact.get("text"), str)
                and _matches_method(fact["text"], self.config.expected_hot_method_regex)
                for fact in report_facts
            ):
                return self._finish(
                    FAIL,
                    "report_hotspot_facts_missing",
                    failed=["report_hotspot_facts"],
                )
            report_runs = report.get("evidence_run_ids")
            if not isinstance(report_runs, list) or not all(run in report_runs for run in expected_run_ids):
                return self._finish(
                    FAIL,
                    "report_run_binding_invalid",
                    failed=["profiler_report_run_id"],
                )
            if not _supports_profile_hotspot(report, profiler_evidence["evidence_id"], evidence_ids):
                return self._finish(FAIL, "report_hotspot_unsupported", failed=["profile_root_cause"])
            report_id = str(
                report_projection.get("report_id")
                or report.get("report_id")
                or ""
            )
            if not report_id:
                return self._finish(
                    FAIL,
                    "report_projection_invalid",
                    failed=["report_id"],
                )
            memory_payload = {"report_id": report_id}
            first_memory = self.api.request(
                "POST",
                f"/api/agent/sessions/{session_id}/memory-candidates",
                memory_payload,
            )
            second_memory = self.api.request(
                "POST",
                f"/api/agent/sessions/{session_id}/memory-candidates",
                memory_payload,
            )
            first_memory_result = _memory_candidate_result(first_memory)
            second_memory_result = _memory_candidate_result(second_memory)
            candidates = first_memory_result.get("candidates")
            if (
                not isinstance(candidates, list)
                or not candidates
                or any(
                    not isinstance(candidate, dict)
                    or candidate.get("status") != "pending_review"
                    for candidate in candidates
                )
            ):
                return self._finish(
                    FAIL,
                    "memory_candidate_status_invalid",
                    failed=["pending_review"],
                )
            if first_memory_result.get("candidate_ids") != second_memory_result.get("candidate_ids"):
                return self._finish(
                    FAIL,
                    "memory_candidate_not_idempotent",
                    failed=["memory_candidate_id"],
                )
            if first_memory_result.get("appended") is not True or second_memory_result.get("appended") is not False:
                return self._finish(
                    FAIL,
                    "memory_candidate_not_idempotent",
                    failed=["memory_candidate_append"],
                )
            self.bundle.add_json("agent/events.json", events, "public-api")
            self.bundle.add_json("agent/evidence.json", evidence, "public-api")
            self.bundle.add_json("agent/report.json", report_projection, "public-api")
            self.bundle.add_json(
                "agent/memory-candidates.json",
                first_memory,
                "public-api",
            )
            self.bundle.add_file(
                "artifacts/cpu-profile.collapsed",
                artifact,
                "public-api-artifact",
            )
            return self._finish(
                PASS,
                "cpu_release_contract_verified",
                identifiers={
                    "session_id": session_id,
                    "action_ids": [str(action.get("action_id") or action.get("id")) for action in actions],
                    "run_ids": [*completed_low_risk_run_ids, first_run_id],
                    "profiler_run_id": first_run_id,
                    "profiler_task_id": first_profiler_task_id,
                    "report_id": report_id,
                    "memory_candidate_ids": first_memory_result.get("candidate_ids") or [],
                    "pod_name": pod_name,
                },
            )
        except (HTTPError, URLError, TimeoutError, OSError, ValueError, KeyError, subprocess.TimeoutExpired) as error:
            return self._finish(FAIL, f"harness_execution_{type(error).__name__.lower()}", failed=["public_flow"])

    def _finish(
        self,
        status: str,
        reason_code: str,
        *,
        missing: list[str] | None = None,
        failed: list[str] | None = None,
        identifiers: dict[str, Any] | None = None,
    ) -> HarnessResult:
        exit_code = {PASS: 0, FAIL: 1, BLOCKED: 2}[status]
        manifest = self.bundle.write_manifest(
            {
                "status": status,
                "reason_code": reason_code,
                "runtime": self.config.runtime,
                "identifiers": identifiers or {},
                "missing_prerequisites": missing or [],
                "failed_invariants": failed or [],
            }
        )
        if not verify_manifest(manifest):
            status = FAIL
            exit_code = 1
            reason_code = "evidence_manifest_invalid"
        return HarnessResult(
            status=status,
            exit_code=exit_code,
            reason_code=reason_code,
            identifiers=identifiers or {},
            missing_prerequisites=missing or [],
            failed_invariants=failed or [],
            manifest_path=str(manifest),
        )


def _extract_actions(plan: Any) -> list[dict[str, Any]]:
    if isinstance(plan, dict):
        for key in ("actions", "steps"):
            value = plan.get(key)
            if isinstance(value, list):
                return [item for item in value if isinstance(item, dict)]
        nested = plan.get("plan")
        if isinstance(nested, dict):
            return _extract_actions(nested)
    return []


def _action_capability_name(action: dict[str, Any]) -> str:
    display = action.get("display") if isinstance(action.get("display"), dict) else {}
    value = (
        action.get("capability")
        or action.get("capability_name")
        or action.get("name")
        or display.get("name")
        or action.get("source_id")
        or ""
    )
    return str(value).split(".")[-1]


def _event_items(events: Any) -> list[dict[str, Any]]:
    if isinstance(events, dict):
        for key in ("events", "items"):
            value = events.get(key)
            if isinstance(value, list):
                return [item for item in value if isinstance(item, dict)]
    if isinstance(events, list):
        return [item for item in events if isinstance(item, dict)]
    return []


def _completed_low_risk_run_ids(events: Any, actions: Sequence[dict[str, Any]]) -> list[str]:
    ordered_action_ids = [
        str(action.get("action_id") or action.get("id") or "")
        for action in actions
        if str(action.get("action_id") or action.get("id") or "")
    ]
    expected_action_ids = set(ordered_action_ids)
    completed: dict[str, str] = {}
    for event in _event_items(events):
        event_type = str(event.get("event_type") or event.get("type") or "")
        status = str(event.get("status") or "").lower()
        action_id = str(event.get("action_id") or "")
        payload = event.get("payload") if isinstance(event.get("payload"), dict) else {}
        run_id = str(event.get("run_id") or payload.get("run_id") or "")
        evidence_items = payload.get("evidence_items") if isinstance(payload.get("evidence_items"), list) else []
        if status not in {"completed", "success", "succeeded"} and evidence_items:
            status = str(evidence_items[0].get("status") or "").lower() if isinstance(evidence_items[0], dict) else status
        if (
            event_type == "evidence"
            and action_id in expected_action_ids
            and run_id
            and status in {"completed", "success", "succeeded"}
        ):
            completed[action_id] = run_id
    return [completed[action_id] for action_id in ordered_action_ids if action_id in completed]


def _extract_runs(evidence: Any) -> list[dict[str, Any]]:
    if isinstance(evidence, dict):
        for key in ("runs", "items", "evidence_items", "evidence"):
            value = evidence.get(key)
            if isinstance(value, list):
                return [item for item in value if isinstance(item, dict)]
    if isinstance(evidence, list):
        return [item for item in evidence if isinstance(item, dict)]
    return []


def _same_target(scope: Any, expected: dict[str, str]) -> bool:
    if not isinstance(scope, dict):
        return False
    runtime = scope.get("runtime_target", {})
    if not isinstance(runtime, dict):
        return False
    for key in ("cluster_name", "namespace", "pod_name", "container_name", "pod_uid"):
        values = [item.get(key) for item in (scope, runtime) if item.get(key) not in (None, "")]
        if not values and key != "pod_uid":
            return False
        if any(value != expected[key] for value in values):
            return False
    return True


def _evidence_run_id(item: dict[str, Any]) -> str:
    source = item.get("source")
    ref = item.get("source_ref")
    ids = [
        item.get("run_id"),
        source.get("run_id") if isinstance(source, dict) else None,
        ref.get("run_id") if isinstance(ref, dict) else None,
        ref[9:] if isinstance(ref, str) and ref.startswith("task-run:") else None,
    ]
    values = [value for value in ids if value is not None]
    if not values or not all(isinstance(value, str) and value == values[0] for value in values):
        return ""
    return values[0]


def _find_run_evidence(evidence: Any, run_id: str) -> dict[str, Any]:
    for item in _extract_runs(evidence):
        if _evidence_run_id(item) == run_id and _profile_refs(item):
            return item
    return {}


def _all_evidence_run_ids(evidence: Any) -> set[str]:
    return {_evidence_run_id(item) for item in _extract_runs(evidence)} - {""}


def _profiler_task_id(response: Any) -> str:
    """Return the public profiler task identifier from a confirm response."""
    if not isinstance(response, dict):
        return ""
    event = response.get("event") if isinstance(response.get("event"), dict) else {}
    payload = event.get("payload") if isinstance(event.get("payload"), dict) else {}
    return str(response.get("profiler_task_id") or payload.get("profiler_task_id") or "")


def _has_enabled_model_config(response: Any) -> bool:
    """True when at least one model config is present and not explicitly disabled.

    Without this the harness would create a session and stall at the analysis
    stage -- the historical failure mode, where the builtin role runtime fails
    closed with "Model Gateway is not configured" and produces no report.
    """
    configs = response.get("configs") if isinstance(response, dict) else None
    if not isinstance(configs, list):
        return False
    for item in configs:
        if not isinstance(item, dict):
            continue
        enabled = item.get("is_enabled", item.get("enabled", 1))
        if str(enabled).lower() in {"0", "false", "disabled", "inactive"}:
            continue
        return True
    return False


def _profile_refs(evidence: dict[str, Any]) -> list[dict[str, Any]]:
    attributes = evidence.get("attributes")
    refs = attributes.get("artifact_refs") if isinstance(attributes, dict) else None
    if not isinstance(refs, list):
        return []
    return [
        ref for ref in refs if isinstance(ref, dict)
        and ref.get("type") == "profiler_artifact" and ref.get("format") == "collapsed"
    ]


def _matches_profile(evidence: dict[str, Any], run_id: str, path: Path) -> bool:
    """Require the exact bytes published by the confirmed Task Center run."""
    refs = _profile_refs(evidence)
    if len(refs) != 1 or _evidence_run_id(evidence) != run_id:
        return False
    ref = refs[0]
    name = ref.get("path")
    if not isinstance(name, str) or not re.fullmatch(
        rf"data/profiler/{re.escape(run_id)}/[^/\\]+[.]collapsed", name
    ):
        return False
    with path.open("rb") as stream:
        return (ref.get("size") == os.fstat(stream.fileno()).st_size
                and ref.get("sha256") == hashlib.file_digest(stream, "sha256").hexdigest())


def _matches_headline(evidence: dict[str, Any], facts: dict[str, Any]) -> bool:
    from services.evidence_parsers.cpu_profile import cpu_profile_headline

    attributes = evidence.get("attributes")
    if not isinstance(attributes, dict) or evidence.get("status") != "success":
        return False
    expected = cpu_profile_headline(facts)
    if "headline_top_self_samples" in expected and type(attributes.get("headline_top_self_samples")) is not int:
        return False
    return all(
        not isinstance(attributes.get(key), bool) and attributes.get(key) == value
        for key, value in expected.items()
    )


def _matches_method(text: str, regex: str) -> bool:
    return any(re.search(regex, value) for value in (text, text.replace("/", ".")))


def _parse_collapsed_artifact(path: Any) -> Optional[dict[str, Any]]:
    """Parse a downloaded collapsed profile; None when unusable."""
    from services.evidence_parsers import CpuProfileParseError, parse_collapsed_file

    try:
        return parse_collapsed_file(path, event="cpu").to_dict()
    except (CpuProfileParseError, OSError):
        return None


def _hot_method_in_facts(facts: dict[str, Any], regex: str) -> bool:
    """Require the expected method to lead a sufficiently populated CPU recording."""
    from services.evidence_parsers.cpu_profile import MIN_HOTSPOT_SAMPLES, headline_hotspot_share, is_unresolved_frame

    count = facts.get("total_samples")
    ranked = facts.get("top_self_methods")
    if type(count) is not int or count < MIN_HOTSPOT_SAMPLES or not isinstance(ranked, list) or not ranked:
        return False
    top = ranked[0]
    if not isinstance(top, dict) or not isinstance(top.get("method"), str):
        return False
    # Release acceptance always has the raw parser output; no legacy rounded fallback.
    return ("samples" in top and not is_unresolved_frame(top["method"])
            and headline_hotspot_share({
                "headline_total_samples": count,
                "headline_top_self_samples": top["samples"],
                "headline_top_self_percent": top.get("percent"),
            }) and _matches_method(top["method"], regex))


def _supports_profile_hotspot(report, profile_id, evidence_ids):
    """A method in the fact list alone is not a supported diagnosis."""
    roots = report.get("root_causes")
    supported = report.get("supported_hypotheses")
    if not isinstance(roots, list) or not isinstance(supported, list):
        return False
    for root in roots:
        if not isinstance(root, dict):
            continue
        claim = root.get("hypothesis_id")
        refs = root.get("supporting_evidence_ids")
        confidence = root.get("confidence")
        if (claim in ("business_thread_hotspot", "hypothesis-cpu") and claim in supported
                and type(confidence) is int and 0 < confidence <= 100
                and root.get("contradicting_evidence_ids") == []
                and isinstance(refs, list) and profile_id in refs and root.get("evidence_ids") == refs
                and all(isinstance(ref, str) and ref in evidence_ids for ref in refs)):
            return True
    return False


def _memory_candidate_result(response: Any) -> dict[str, Any]:
    """Extract the public memory candidate result projection."""
    if not isinstance(response, dict):
        return {}
    result = response.get("candidates")
    return result if isinstance(result, dict) else {}


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Real CPU release E2E", allow_abbrev=False)
    parser.add_argument("--check-target", action="store_true",
                        help="Read only the Kubernetes target and JVM identity, without running the platform workflow")
    args = parser.parse_args(argv)
    config = HarnessConfig.from_env()
    result = ReleaseTargetProbe(config).check() if args.check_target else CpuReleaseHarness(config).run()
    print(json.dumps(asdict(result), ensure_ascii=False, sort_keys=True))
    return result.exit_code


if __name__ == "__main__":
    raise SystemExit(main())
