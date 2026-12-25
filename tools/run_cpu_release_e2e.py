#!/usr/bin/env python3
"""Real, no-mock CPU-high Phase 6.5 release harness."""

from __future__ import annotations

import argparse
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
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
    expected_hot_method_regex: str = r"com\.example\.phase65\.HotCpuApplication\.spinCpu"
    evidence_dir: Path = Path("phase65-evidence")
    runtime: str = "builtin"
    timeout_seconds: int = 180

    @classmethod
    def from_env(cls, environ: Mapping[str, str] | None = None) -> "HarnessConfig":
        values = os.environ if environ is None else environ
        return cls(
            base_url=str(values.get("E2E_BASE_URL", "")).rstrip("/"),
            username=str(values.get("E2E_USERNAME", "")),
            password=str(values.get("E2E_PASSWORD", "")),
            kube_context=str(values.get("E2E_KUBE_CONTEXT", "")),
            cluster_name=str(values.get("E2E_CLUSTER_NAME", "")),
            namespace=str(values.get("E2E_NAMESPACE", "")),
            service_name=str(values.get("E2E_SERVICE_NAME", "")),
            container_name=str(values.get("E2E_CONTAINER_NAME", "")),
            expected_hot_method_regex=str(
                values.get(
                    "E2E_EXPECTED_HOT_METHOD_REGEX",
                    r"com\.example\.phase65\.HotCpuApplication\.spinCpu",
                )
            ),
            evidence_dir=Path(str(values.get("E2E_EVIDENCE_DIR", "phase65-evidence"))),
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
            destination.write_bytes(response.read())


class RealKubectl:
    def __init__(self, context: str) -> None:
        self.context = context

    def run(self, arguments: Sequence[str]) -> subprocess.CompletedProcess[str]:
        command = ["kubectl"]
        if self.context:
            command.extend(["--context", self.context])
        command.extend(arguments)
        return subprocess.run(command, text=True, capture_output=True, timeout=30, check=False)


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
        self.kubectl = kubectl or RealKubectl(config.kube_context)
        timestamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        self.bundle = EvidenceBundleWriter(config.evidence_dir / timestamp)

    def preflight(self) -> HarnessResult:
        missing = []
        required = {
            "base_url": self.config.base_url,
            "username": self.config.username,
            "password": self.config.password,
            "cluster_name": self.config.cluster_name,
            "namespace": self.config.namespace,
            "service_name": self.config.service_name,
            "container_name": self.config.container_name,
        }
        missing.extend(name for name, value in required.items() if not value)
        if shutil.which("kubectl") is None and isinstance(self.kubectl, RealKubectl):
            missing.append("kubectl")
        if self.config.runtime not in {"builtin", "agentscope"}:
            missing.append("runtime")
        if missing:
            return self._finish(BLOCKED, "prerequisites_missing", missing=missing)
        try:
            health = self.api.request("GET", "/api/health")
        except (HTTPError, URLError, TimeoutError, OSError, ValueError):
            return self._finish(BLOCKED, "platform_unreachable", missing=["platform_health"])
        if health.get("ok") is not True or health.get("status") != "ready":
            return self._finish(BLOCKED, "platform_not_ready", missing=["platform_health"])
        pod_result = self.kubectl.run(
            (
                "-n",
                self.config.namespace,
                "get",
                "pods",
                "-l",
                f"app={self.config.service_name}",
                "-o",
                "json",
            )
        )
        if pod_result.returncode != 0:
            return self._finish(BLOCKED, "kubernetes_unavailable", missing=["kubernetes"])
        try:
            pod_data = json.loads(pod_result.stdout)
            ready_pods = [
                item
                for item in pod_data.get("items", [])
                if any(
                    condition.get("type") == "Ready" and condition.get("status") == "True"
                    for condition in item.get("status", {}).get("conditions", [])
                )
            ]
        except (TypeError, ValueError):
            ready_pods = []
        if len(ready_pods) != 1:
            return self._finish(BLOCKED, "ready_java_pod_not_unique", missing=["java_pod"])
        pod_name = ready_pods[0]["metadata"]["name"]
        java = self.kubectl.run(
            (
                "-n",
                self.config.namespace,
                "exec",
                pod_name,
                "-c",
                self.config.container_name,
                "--",
                "sh",
                "-c",
                "ps -eo args | grep '[j]ava'",
            )
        )
        if java.returncode != 0 or "java" not in java.stdout.lower():
            return self._finish(BLOCKED, "java_process_unavailable", missing=["java_process"])
        self.bundle.add_json("kubernetes/pod-snapshot.json", ready_pods[0], "kubectl")
        return HarnessResult(PASS, 0, identifiers={"pod_name": pod_name})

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
            profiler_requires_confirmation = bool(profiler.get("requires_confirmation"))
            if isinstance(pending_confirmation, dict):
                profiler_requires_confirmation = (
                    profiler_requires_confirmation
                    and pending_confirmation.get("status") == "needs_confirmation"
                    and str(pending_confirmation.get("action_id") or "")
                    == str(profiler.get("action_id") or profiler.get("id") or "")
                )
            if not profiler_requires_confirmation:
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
                if len(completed_low_risk_run_ids) == 4:
                    break
                time.sleep(2)
            else:
                return self._finish(FAIL, "low_risk_runs_incomplete", failed=["four_low_risk_runs"])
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
            if not first_run_id or first_run_id != second_run_id:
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
                if _profiler_artifact_is_bound(profiler_evidence):
                    break
                time.sleep(2)
            else:
                return self._finish(FAIL, "profiler_artifact_missing", failed=["collapsed_artifact"])
            artifact = self.bundle.root / "artifacts" / "cpu-profile.collapsed"
            self.api.download(profiler_download_ref, artifact)
            facts = _parse_collapsed_artifact(artifact)
            if facts is None or artifact.stat().st_size == 0:
                return self._finish(FAIL, "profiler_artifact_invalid", failed=["collapsed_artifact"])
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
            report_facts = report.get("facts")
            if (
                not isinstance(report_facts, list)
                or not report_facts
                or not all(
                    isinstance(fact, dict)
                    and isinstance(fact.get("evidence_ids"), list)
                    and bool(fact["evidence_ids"])
                    for fact in report_facts
                )
            ):
                return self._finish(
                    FAIL,
                    "report_fact_evidence_missing",
                    failed=["report_fact_evidence"],
                )
            if not re.search(
                self.config.expected_hot_method_regex,
                json.dumps(report_facts, ensure_ascii=False),
            ):
                return self._finish(
                    FAIL,
                    "report_hotspot_facts_missing",
                    failed=["report_hotspot_facts"],
                )
            if first_run_id not in set(report.get("evidence_run_ids") or []):
                return self._finish(
                    FAIL,
                    "report_run_binding_invalid",
                    failed=["profiler_report_run_id"],
                )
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
            searchable = json.dumps(
                {
                    "evidence": evidence,
                    "report": report,
                    "memory_candidates": candidates,
                },
                ensure_ascii=False,
            )
            if not re.search(self.config.expected_hot_method_regex, searchable):
                return self._finish(FAIL, "expected_hot_method_not_found", failed=["hot_method"])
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
        except (HTTPError, URLError, TimeoutError, OSError, ValueError, KeyError) as error:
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


def _find_run_evidence(evidence: Any, run_id: str) -> dict[str, Any]:
    for item in _extract_runs(evidence):
        source = item.get("source") if isinstance(item.get("source"), dict) else {}
        source_ref = item.get("source_ref") if isinstance(item.get("source_ref"), dict) else {}
        item_run_id = str(
            item.get("run_id")
            or item.get("id")
            or source.get("run_id")
            or source_ref.get("run_id")
            or ""
        )
        if item_run_id == run_id:
            return item
    return {}


def _all_evidence_run_ids(evidence: Any) -> set[str]:
    run_ids: set[str] = set()
    for item in _extract_runs(evidence):
        source = item.get("source") if isinstance(item.get("source"), dict) else {}
        source_ref = item.get("source_ref")
        structured_source_ref = source_ref if isinstance(source_ref, dict) else {}
        run_id = str(
            item.get("run_id")
            or item.get("id")
            or source.get("run_id")
            or structured_source_ref.get("run_id")
            or ""
        )
        if not run_id and isinstance(source_ref, str) and source_ref.startswith("task-run:"):
            run_id = source_ref.removeprefix("task-run:")
        if run_id:
            run_ids.add(run_id)
    return run_ids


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


def _profiler_artifact_is_bound(evidence: dict[str, Any]) -> bool:
    """Verify that same-run Evidence records the collapsed profile or its facts sidecar."""
    if not evidence:
        return False
    artifacts = evidence.get("artifacts")
    if not isinstance(artifacts, list):
        attributes = evidence.get("attributes")
        if isinstance(attributes, dict):
            artifacts = attributes.get("artifact_refs")
    if not isinstance(artifacts, list):
        data = evidence.get("data") if isinstance(evidence.get("data"), dict) else {}
        artifacts = data.get("artifacts")
    if not isinstance(artifacts, list):
        return False
    for artifact in artifacts:
        if not isinstance(artifact, dict):
            continue
        artifact_type = str(
            artifact.get("artifact_type")
            or artifact.get("type")
            or artifact.get("evidence_type")
            or ""
        ).lower()
        artifact_format = str(artifact.get("format") or "").lower()
        artifact_path = str(
            artifact.get("path")
            or artifact.get("external_ref")
            or artifact.get("ref")
            or ""
        ).lower()
        collapsed_profile = "profiler" in artifact_type and (
            artifact_format == "collapsed" or artifact_path.endswith(".collapsed")
        )
        facts_sidecar = artifact_type == "cpu_profile_facts" and (
            artifact_format == "json" or artifact_path.endswith(".facts.json")
        )
        if collapsed_profile or facts_sidecar:
            return True
    return False


def _parse_collapsed_artifact(path: Any) -> Optional[dict[str, Any]]:
    """Parse a downloaded collapsed profile; None when unusable."""
    from services.evidence_parsers import CpuProfileParseError, parse_collapsed_file

    try:
        return parse_collapsed_file(path, event="cpu").to_dict()
    except (CpuProfileParseError, OSError):
        return None


def _hot_method_in_facts(facts: dict[str, Any], regex: str) -> bool:
    """Match the expected hot method against parsed self-time rankings.

    Collapsed frames use JVM internal form (com/example/Foo.bar) while the
    configured regex is usually dot form, so both spellings are tried. This is
    a presentation normalisation of an already-parsed frame, not invented data.
    """
    for item in facts.get("top_self_methods") or []:
        if not isinstance(item, dict):
            continue
        method = str(item.get("method") or "")
        candidates = {method, method.replace("/", ".")}
        if any(re.search(regex, candidate) for candidate in candidates):
            return True
    return False


def _memory_candidate_result(response: Any) -> dict[str, Any]:
    """Extract the public memory candidate result projection."""
    if not isinstance(response, dict):
        return {}
    result = response.get("candidates")
    return result if isinstance(result, dict) else {}


def main(argv: Sequence[str] | None = None) -> int:
    argparse.ArgumentParser(description="Phase 6.5 real CPU release E2E").parse_args(argv)
    result = CpuReleaseHarness(HarnessConfig.from_env()).run()
    print(json.dumps(asdict(result), ensure_ascii=False, sort_keys=True))
    return result.exit_code


if __name__ == "__main__":
    raise SystemExit(main())
