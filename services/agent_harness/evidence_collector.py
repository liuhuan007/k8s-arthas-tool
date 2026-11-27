from __future__ import annotations

import json
import math
import re
from datetime import datetime, timezone
from typing import Any, Callable, Mapping, Optional

from .contracts import (
    CPU_STEP_EVIDENCE_TYPES,
    DiagnosisScope,
    Evidence,
    _EVIDENCE_ATTRIBUTE_FIELDS,
    normalize_security_key,
)
from .evidence_adapter_registry import EvidenceAdapterRegistry


_SUCCESS_STATUSES = {"success", "succeeded", "completed", "complete", "ok"}
_FAILED_STATUSES = {"failed", "failure", "error"}
_CANCELLED_STATUSES = {"cancelled", "canceled"}
_TASK_SUCCESS_STATUSES = {"success", "succeeded", "completed"}
_TASK_FAILURE_STATUSES = {"failed", "error"}
_TASK_CANCELLED_STATUSES = {"cancelled"}
_UNSAFE_INPUT_MARKERS = {
    "command",
    "commands",
    "cmd",
    "shell",
    "script",
    "sql",
    "token",
    "api_key",
    "secret",
    "password",
    "passwd",
    "credential",
    "authorization",
    "cookie",
    "private_key",
    "access_key",
    "executor",
    "runner",
    "client",
    "prompt",
    "response",
    "model",
    "result",
    "results",
    "output",
    "stdout",
    "stderr",
    "raw",
    "row",
    "rows",
    "live",
    "callable",
    "metadata",
    "reasoning",
}
_ARTIFACT_ALLOWED_FIELDS = {
    "id",
    "artifact_id",
    "external_ref",
    "name",
    "file_name",
    "path",
    "file_path",
    "type",
    "artifact_type",
    "format",
    "mime_type",
    "size",
    "sha256",
    "available",
    "status",
    "url",
}
_ARTIFACT_TYPE_MAP = {
    "profiler": "profiler_artifact",
    "profile": "profiler_artifact",
    "jfr": "jfr",
    "heap": "heapdump",
    "hprof": "heapdump",
    "heapdump": "heapdump",
    "thread": "thread_dump",
    "thread_dump": "thread_dump",
    "threaddump": "thread_dump",
}
_FACT_HEADLINE_FIELDS = frozenset(
    key
    for fields in _EVIDENCE_ATTRIBUTE_FIELDS.values()
    for key in fields
    if key.startswith("headline_")
)
_ALIAS_MISSING = object()


def _as_mapping(value: Any, name: str) -> dict[str, Any]:
    if type(value) is not dict:
        raise ValueError(f"{name} must be an object")
    return dict(value)


def _optional_text(value: Any, name: str) -> str:
    if value is None or (type(value) is str and value == ""):
        return ""
    if type(value) is not str:
        raise ValueError(f"{name} must be text")
    return value.strip()


def _resolve_alias(
    payload: dict[str, Any],
    names: tuple[str, ...],
    name: str,
    *,
    required: bool = False,
    allowed_types: tuple[type, ...] = (str,),
) -> Any:
    values = []
    for alias in names:
        if alias not in payload:
            continue
        value = payload[alias]
        if value is None:
            continue
        if type(value) not in allowed_types:
            raise ValueError(f"{name} must use an exact supported type")
        values.append(value)
    if not values:
        if required:
            raise ValueError(f"{name} is required")
        return "" if str in allowed_types else None
    first = values[0]
    if any(type(value) is not type(first) or value != first for value in values[1:]):
        raise ValueError(f"{name} aliases conflict")
    resolved = first.strip() if type(first) is str else first
    if required and (resolved is None or resolved == ""):
        raise ValueError(f"{name} is required")
    return resolved


def _reject_input_keys(value: Any, path: str = "payload", depth: int = 0) -> None:
    if depth > 8:
        raise ValueError(f"{path} exceeds the maximum depth")
    if type(value) is dict:
        for key, child in value.items():
            if type(key) is not str:
                raise ValueError(f"{path} contains a non-text key")
            normalized = normalize_security_key(key)
            unsafe = (
                not normalized
                or normalized in _UNSAFE_INPUT_MARKERS
                or any(marker in set(normalized.split("_")) for marker in _UNSAFE_INPUT_MARKERS)
            )
            if unsafe and not _is_empty_compatibility_value(child):
                raise ValueError(f"{path}.{key} contains a forbidden field")
            _reject_input_keys(child, f"{path}.{key}", depth + 1)
    elif type(value) in {list, tuple}:
        for index, child in enumerate(value):
            _reject_input_keys(child, f"{path}[{index}]", depth + 1)
    elif value is None or type(value) in {str, int, bool, datetime}:
        return
    elif type(value) is float:
        if not math.isfinite(value):
            raise ValueError(f"{path} contains a non-finite value")
    else:
        raise ValueError(f"{path} contains an unsupported live object")


def _is_empty_compatibility_value(value: Any) -> bool:
    if value is None or (type(value) is str and value == ""):
        return True
    if type(value) in {list, tuple, dict}:
        return len(value) == 0
    return False


def _parse_timestamp(value: Any, name: str) -> str:
    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, str) and value.strip():
        try:
            parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
        except ValueError as exc:
            raise ValueError(f"{name} must be a valid timestamp") from exc
    else:
        raise ValueError(f"{name} must be a valid timestamp")
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc).isoformat()


def _time_range(payload: Mapping[str, Any], *, required: bool = False) -> tuple[dict[str, str], str]:
    raw_range = payload.get("time_range", _ALIAS_MISSING)
    has_top_level_range = any(key in payload for key in ("start", "started_at", "end", "finished_at"))
    if raw_range is not _ALIAS_MISSING:
        if type(raw_range) is not dict:
            raise ValueError("time_range must be an object")
        start_value = _resolve_alias(
            raw_range, ("start",), "time_range.start", required=True, allowed_types=(str, datetime)
        )
        end_value = _resolve_alias(
            raw_range, ("end",), "time_range.end", required=True, allowed_types=(str, datetime)
        )
        if has_top_level_range:
            top_start = _resolve_alias(
                payload,
                ("start", "started_at"),
                "time_range.start",
                required=True,
                allowed_types=(str, datetime),
            )
            top_end = _resolve_alias(
                payload,
                ("end", "finished_at"),
                "time_range.end",
                required=True,
                allowed_types=(str, datetime),
            )
            if type(start_value) is not type(top_start) or start_value != top_start:
                raise ValueError("time_range aliases conflict")
            if type(end_value) is not type(top_end) or end_value != top_end:
                raise ValueError("time_range aliases conflict")
    else:
        start_value = _resolve_alias(
            payload, ("start", "started_at"), "time_range.start", allowed_types=(str, datetime)
        )
        end_value = _resolve_alias(
            payload, ("end", "finished_at"), "time_range.end", allowed_types=(str, datetime)
        )
    if start_value is None and end_value is None and not required:
        raise ValueError("time_range requires start and end")
    if start_value is None or end_value is None:
        raise ValueError("time_range requires start and end")
    start = _parse_timestamp(start_value, "time_range.start")
    end = _parse_timestamp(end_value, "time_range.end")
    if start > end:
        raise ValueError("time_range must not be inverted")
    collected_at = _parse_timestamp(payload.get("collected_at") or end, "collected_at")
    return {"start": start, "end": end}, collected_at


def _scope_snapshots(scope: Any) -> tuple[dict[str, Any], dict[str, Any]]:
    if isinstance(scope, DiagnosisScope):
        normalized = scope
    elif type(scope) is dict:
        normalized = DiagnosisScope.from_dict(dict(scope))
    else:
        raise ValueError("scope is required")
    scope_data = normalized.to_dict()
    runtime_target = dict(scope_data.get("runtime_target") or {})
    stable = {
        key: value
        for key, value in scope_data.items()
        if key not in {"runtime_target", "metadata"}
    }
    stable["scope_key"] = normalized.stable_key()
    target = {
        key: value
        for key, value in runtime_target.items()
        if key != "metadata"
    }
    for key in (
        "scope_type",
        "cluster_name",
        "namespace",
        "service_name",
        "workload_kind",
        "workload_name",
        "pod_name",
        "pod_uid",
        "container_name",
        "node_name",
        "incident_id",
    ):
        if scope_data.get(key) not in (None, ""):
            target.setdefault(key, scope_data[key])
    if not target:
        target = {"scope_key": normalized.stable_key()}
    return stable, target


def _target_snapshot(action: Optional[Mapping[str, Any]], scope_target: Mapping[str, Any]) -> dict[str, Any]:
    action = dict(action or {})
    raw_target = action.get("target", _ALIAS_MISSING)
    raw_scope = action.get("scope", _ALIAS_MISSING)
    if raw_target is not _ALIAS_MISSING and type(raw_target) is not dict:
        raise ValueError("action.target must be an object")
    if raw_scope is not _ALIAS_MISSING and type(raw_scope) is not dict:
        raise ValueError("action.scope must be an object")
    if raw_target is not _ALIAS_MISSING and raw_scope is not _ALIAS_MISSING:
        if raw_target != raw_scope:
            raise ValueError("action.target and action.scope aliases conflict")
        target = raw_target
    elif raw_target is not _ALIAS_MISSING:
        target = raw_target
    elif raw_scope is not _ALIAS_MISSING:
        target = raw_scope
    else:
        target = None
    merged = dict(scope_target)
    if target:
        merged.update(dict(target))
    merged.pop("metadata", None)
    if not merged:
        raise ValueError("target_snapshot is required")
    return merged


def _anchors(action: Optional[Mapping[str, Any]], *, required: bool = False) -> dict[str, str]:
    action = dict(action or {})
    plan_step_value = _resolve_alias(action, ("plan_step_id", "step_id"), "action.plan_step_id", required=required)
    values = {
        "session_id": action.get("session_id", ""),
        "plan_id": action.get("plan_id", ""),
        "action_id": action.get("action_id", ""),
        "plan_step_id": plan_step_value,
        "hypothesis_id": action.get("hypothesis_id", ""),
        "role_key": action.get("role_key", ""),
    }
    anchors = {}
    for name, value in values.items():
        if value is None:
            value = ""
        if type(value) is not str:
            raise ValueError(f"action.{name} must be text")
        normalized = value.strip()
        if required and not normalized:
            raise ValueError(f"action.{name} is required")
        anchors[name] = normalized
    return anchors


def _normalized_status(value: Any) -> str:
    if value in (None, ""):
        status = "unknown"
    elif type(value) is str:
        status = value.strip().lower()
    else:
        raise ValueError("status must be text")
    if status in _SUCCESS_STATUSES:
        return "success"
    if status in _FAILED_STATUSES:
        return "failed"
    if status in _CANCELLED_STATUSES:
        return "cancelled"
    if status in {"partial", "unavailable", "corrupt", "observed"}:
        return status
    return "unknown"


def _task_run_status(value: Any) -> str:
    if type(value) is not str or not value.strip():
        raise ValueError("task run status is required")
    status = value.strip().lower()
    if status in _TASK_SUCCESS_STATUSES:
        return "success"
    if status in _TASK_FAILURE_STATUSES:
        return "failed"
    if status in _TASK_CANCELLED_STATUSES:
        return "cancelled"
    raise ValueError("task run status must be a known terminal status")


def _cpu_evidence_type(action: Mapping[str, Any], plan_step_id: str) -> str:
    evidence_type = CPU_STEP_EVIDENCE_TYPES.get(plan_step_id)
    if not evidence_type:
        if plan_step_id.startswith("cpu."):
            raise ValueError("unknown CPU evidence plan step")
        return ""
    expectation = action.get("evidence_expectation")
    if expectation in (None, "", [], ()):
        return evidence_type
    if type(expectation) is str:
        normalized = [expectation.strip()]
    elif type(expectation) in {list, tuple} and all(type(item) is str for item in expectation):
        normalized = [item.strip() for item in expectation]
    else:
        raise ValueError("CPU evidence expectation must be text or an array")
    if normalized != [evidence_type]:
        raise ValueError("CPU evidence mapping conflicts with the plan expectation")
    return evidence_type


def _parse_result_json(run_record: Mapping[str, Any]) -> dict[str, Any]:
    if "result_json" not in run_record:
        raise ValueError("result_json is required")
    value = run_record["result_json"]
    if value is None or (type(value) is str and not value.strip()):
        raise ValueError("result_json must be an explicit object")
    if type(value) is str:
        try:
            value = json.loads(value)
        except json.JSONDecodeError as exc:
            raise ValueError("result_json is corrupt") from exc
    if type(value) is not dict:
        raise ValueError("result_json must be an object")
    return dict(value)


def _summary(run_id: str, status: str, run_record: Mapping[str, Any], result: Mapping[str, Any]) -> str:
    for value in (
        result.get("summary"),
        run_record.get("summary"),
    ):
        if value not in (None, ""):
            if isinstance(value, str):
                return value
    return f"Task Center run {run_id} finished with status {status}"


def _artifact_type(artifact: Mapping[str, Any]) -> str:
    descriptor = " ".join(
        str(artifact.get(key) or "").strip().lower()
        for key in ("type", "artifact_type", "name", "file_name", "path", "file_path", "format")
    )
    for marker, evidence_type in _ARTIFACT_TYPE_MAP.items():
        if marker in descriptor:
            return evidence_type
    return "file_artifact"


def _artifact_metadata(artifact: Mapping[str, Any]) -> dict[str, Any]:
    if type(artifact) is not dict:
        raise ValueError("artifact must be a plain object")
    raw = dict(artifact)
    artifact_type = raw.get("artifact_type") or raw.get("type") or ""
    allowed_fields = set(_ARTIFACT_ALLOWED_FIELDS)
    if artifact_type == "cpu_profile_facts":
        allowed_fields.update(_FACT_HEADLINE_FIELDS)
    normalized_allowed_fields = {
        normalize_security_key(item) for item in allowed_fields
    }
    for key in raw:
        normalized_key = normalize_security_key(key)
        if normalized_key not in normalized_allowed_fields:
            if _is_empty_compatibility_value(raw[key]) and any(
                marker == normalized_key or marker in set(normalized_key.split("_"))
                for marker in _UNSAFE_INPUT_MARKERS
            ):
                continue
            raise ValueError(f"artifact.{key} is not an allowed factual field")
    artifact_id = _resolve_alias(raw, ("id", "artifact_id"), "artifact.artifact_id")
    if not artifact_id:
        for key in ("external_ref", "url", "path", "file_path", "name", "file_name"):
            value = raw.get(key)
            if value is None or (type(value) is str and not value.strip()):
                continue
            if type(value) is not str:
                raise ValueError(f"artifact.{key} must be text")
            artifact_id = value.strip()
            if artifact_id:
                break
    if not artifact_id:
        raise ValueError("artifact requires a stable artifact_id or reference")
    metadata = {"artifact_id": artifact_id}
    aliases = {
        "name": (("name", "file_name"), (str,)),
        "path": (("path", "file_path"), (str,)),
        "type": (("type", "artifact_type"), (str,)),
        "format": (("format",), (str,)),
        "mime_type": (("mime_type",), (str,)),
        "size": (("size",), (int, float)),
        "sha256": (("sha256",), (str,)),
        "available": (("available",), (bool,)),
        "status": (("status",), (str,)),
        "external_ref": (("external_ref", "url"), (str,)),
    }
    for output_key, (input_keys, allowed_types) in aliases.items():
        value = _resolve_alias(raw, input_keys, f"artifact.{output_key}", allowed_types=allowed_types)
        if value in (None, ""):
            continue
        if output_key == "size" and not math.isfinite(value):
            raise ValueError("artifact.size must be finite")
        metadata[output_key] = value
    if artifact_type == "cpu_profile_facts":
        for key in _FACT_HEADLINE_FIELDS:
            allowed_types = (
                (str,)
                if key == "headline_top_self_method"
                else (int,)
                if key in {"headline_total_samples", "headline_stack_count"}
                else (int, float)
            )
            value = _resolve_alias(
                raw,
                (key,),
                f"artifact.{key}",
                allowed_types=allowed_types,
            )
            if value in (None, ""):
                continue
            if type(value) is float and not math.isfinite(value):
                raise ValueError(f"artifact.{key} must be finite")
            metadata[key] = value
    return metadata


class EvidenceCollector:
    def __init__(
        self,
        owner_id: Optional[int] = None,
        clock: Optional[Callable[[], datetime]] = None,
        adapter_registry: Optional[EvidenceAdapterRegistry] = None,
    ):
        self.owner_id = owner_id
        self._clock = clock
        self.adapter_registry = adapter_registry or EvidenceAdapterRegistry()

    def from_task_run(
        self,
        run_record: Mapping[str, Any],
        action: Mapping[str, Any],
        scope: Any,
        *,
        owner_id: Optional[int] = None,
    ) -> list[Evidence]:
        run = _as_mapping(run_record, "run_record")
        action_data = _as_mapping(action, "action")
        run_id = _resolve_alias(run, ("id", "run_id"), "run_id", required=True)
        run_owner = _resolve_alias(
            run,
            ("user_id", "owner_user_id"),
            "run owner",
            required=True,
            allowed_types=(int, str),
        )
        action_owner = _resolve_alias(
            action_data,
            ("user_id", "owner_user_id"),
            "action owner",
            required=True,
            allowed_types=(int, str),
        )
        expected_owner = owner_id if owner_id is not None else self.owner_id
        if expected_owner is None:
            raise ValueError("run and action owner are required")
        if self.owner_id is not None and expected_owner != self.owner_id:
            raise ValueError("collector owner does not match requested owner")
        if run_owner != expected_owner:
            raise ValueError("run owner does not match collector owner")
        if run_owner != action_owner:
            raise ValueError("run owner does not match action owner")

        result = _parse_result_json(run)
        _reject_input_keys({key: value for key, value in run.items() if key != "result_json"}, "run_record")
        _reject_input_keys(result, "run_record.result_json")
        _reject_input_keys(action_data, "action")
        artifacts = result.get("artifacts", run.get("artifacts", []))
        if artifacts is None or (type(artifacts) is str and artifacts == ""):
            artifacts = []
        if type(artifacts) is not list:
            raise ValueError("artifacts must be an array")
        stable_scope, scope_target = _scope_snapshots(scope)
        anchors = _anchors(action_data, required=True)
        cpu_evidence_type = _cpu_evidence_type(action_data, anchors["plan_step_id"])
        target = _target_snapshot(action_data, scope_target)
        status = _task_run_status(run.get("status"))
        if cpu_evidence_type and status == "cancelled":
            raise ValueError("cancelled CPU task runs do not produce evidence")
        time_payload = {
            "start": run.get("started_at"),
            "end": run.get("finished_at"),
            "collected_at": run.get("finished_at"),
        }
        if not time_payload["start"] or not time_payload["end"]:
            raise ValueError("task run requires complete time anchors")
        normalized_range, collected_at = _time_range(time_payload, required=True)
        run_log_path = _optional_text(run.get("log_path"), "log_path")
        result_log_path = _optional_text(result.get("log_path"), "result_json.log_path")
        if run_log_path and result_log_path and run_log_path != result_log_path:
            raise ValueError("log_path aliases conflict")
        log_path = run_log_path or result_log_path
        attributes = {
            "task_id": run.get("task_id"),
            "execution_source": action_data.get("execution_source") or run.get("execution_source"),
            "execution_mode": run.get("execution_mode"),
            "execution_type": run.get("execution_type"),
            "status": status,
            "duration_ms": run.get("duration_ms"),
            "exit_code": run.get("exit_code"),
        }
        attributes = {key: value for key, value in attributes.items() if value not in (None, "")}
        if log_path:
            attributes["log_path"] = log_path
        source = action_data.get("source_name") or action_data.get("execution_source") or "task_center"
        if type(source) is not str:
            raise ValueError("action source must be text")
        if cpu_evidence_type:
            artifact_refs = [_artifact_metadata(artifact) for artifact in artifacts]
            if artifact_refs:
                attributes["artifact_refs"] = artifact_refs
            for artifact in artifact_refs:
                if artifact.get("type") == "cpu_profile_facts":
                    for key in _FACT_HEADLINE_FIELDS:
                        if key in artifact:
                            attributes[key] = artifact[key]
            return self.dedupe(
                [
                    Evidence(
                        evidence_type=cpu_evidence_type,
                        source=source,
                        source_ref=f"task-run:{run_id}",
                        summary=_summary(run_id, status, run, result),
                        scope_snapshot=stable_scope,
                        target_snapshot=target,
                        time_range=normalized_range,
                        collected_at=collected_at,
                        run_id=run_id,
                        external_ref=run_id,
                        session_id=anchors["session_id"],
                        plan_id=anchors["plan_id"],
                        action_id=anchors["action_id"],
                        plan_step_id=anchors["plan_step_id"],
                        hypothesis_id=anchors["hypothesis_id"],
                        role_key=anchors["role_key"],
                        attributes=attributes,
                        status=status,
                    )
                ]
            )
        base_evidence_type = self.adapter_registry.resolve_base_type(
            action_data.get("execution_source"),
            action_data.get("evidence_expectation"),
        )
        base = Evidence(
            evidence_type=base_evidence_type,
            source=source,
            source_ref=f"task-run:{run_id}",
            summary=_summary(run_id, status, run, result),
            scope_snapshot=stable_scope,
            target_snapshot=target,
            time_range=normalized_range,
            collected_at=collected_at,
            run_id=run_id,
            external_ref=run_id,
            session_id=anchors["session_id"],
            plan_id=anchors["plan_id"],
            action_id=anchors["action_id"],
            plan_step_id=anchors["plan_step_id"],
            hypothesis_id=anchors["hypothesis_id"],
            role_key=anchors["role_key"],
            attributes=attributes,
            status=status,
        )
        items = [base]
        for artifact in artifacts:
            if not isinstance(artifact, Mapping):
                raise ValueError("artifact must be an object")
            metadata = _artifact_metadata(artifact)
            artifact_id = metadata.pop("artifact_id")
            artifact_name = metadata.get("name") or artifact_id
            if type(artifact_name) is not str:
                raise ValueError("artifact.name must be text")
            artifact_source = action_data.get("source_name") or action_data.get("execution_source") or "task_center"
            if type(artifact_source) is not str:
                raise ValueError("action source must be text")
            items.append(
                Evidence(
                    evidence_type=_artifact_type(artifact),
                    source=artifact_source,
                    source_ref=f"artifact:{run_id}:{artifact_id}",
                    summary=f"Artifact {artifact_name} was recorded for task run {run_id}",
                    scope_snapshot=stable_scope,
                    target_snapshot=target,
                    time_range=normalized_range,
                    collected_at=collected_at,
                    run_id=run_id,
                    artifact_id=artifact_id,
                    external_ref=metadata.get("external_ref") or "",
                    session_id=anchors["session_id"],
                    plan_id=anchors["plan_id"],
                    action_id=anchors["action_id"],
                    plan_step_id=anchors["plan_step_id"],
                    hypothesis_id=anchors["hypothesis_id"],
                    role_key=anchors["role_key"],
                    attributes=metadata,
                    status="observed" if status == "success" else status,
                )
            )
        return self.dedupe(items)

    def from_log_result(
        self,
        log_result: Mapping[str, Any],
        scope: Any,
        action: Optional[Mapping[str, Any]] = None,
    ) -> Evidence:
        payload = _as_mapping(log_result, "log_result")
        stable_scope, scope_target = _scope_snapshots(scope)
        _reject_input_keys(payload, "log_result")
        log_source = _optional_text(payload.get("log_source"), "log_source")
        if not log_source:
            log_source = _optional_text(payload.get("source"), "log_source")
        external_ref = _resolve_alias(
            payload,
            ("external_ref", "log_ref", "source_ref"),
            "external_ref",
            required=True,
        )
        if not log_source:
            raise ValueError("log_source is required")
        if not external_ref:
            raise ValueError("external_ref or source_ref is required")
        normalized_range, collected_at = _time_range(payload, required=True)
        anchors = _anchors(action)
        target = _target_snapshot(action, scope_target)
        log_kind = _optional_text(payload.get("log_type") or payload.get("kind") or log_source, "log_type").lower()
        evidence_type = "container_log" if "container" in log_kind else "application_log"
        raw_attributes = payload.get("attributes", {})
        if raw_attributes is None or (type(raw_attributes) is str and raw_attributes == ""):
            raw_attributes = {}
        if type(raw_attributes) is not dict:
            raise ValueError("log attributes must be a plain object")
        attributes = dict(raw_attributes)
        for key in ("level", "count", "format"):
            if key in payload and payload[key] is not None and not (type(payload[key]) is str and payload[key] == ""):
                attributes[key] = payload[key]
        if "count" in attributes:
            self._validate_count(attributes["count"])
        source = _optional_text(payload.get("source"), "source") or "log_collector"
        summary = payload.get("summary") or f"Log records were observed from {log_source}"
        if type(summary) is not str:
            raise ValueError("summary must be factual text")
        return Evidence(
            evidence_type=evidence_type,
            source=source,
            source_ref=external_ref,
            summary=summary,
            scope_snapshot=stable_scope,
            target_snapshot=target,
            time_range=normalized_range,
            collected_at=collected_at,
            external_ref=external_ref,
            log_source=log_source,
            session_id=anchors["session_id"],
            plan_id=anchors["plan_id"],
            action_id=anchors["action_id"],
            plan_step_id=anchors["plan_step_id"],
            hypothesis_id=anchors["hypothesis_id"],
            role_key=anchors["role_key"],
            attributes=attributes,
            status=_normalized_status(payload.get("status") or "observed"),
        )

    def from_metric_snapshot(
        self,
        snapshot: Mapping[str, Any],
        scope: Any,
        action: Optional[Mapping[str, Any]] = None,
        evidence_type: str = "metric_snapshot",
    ) -> Evidence:
        payload = _as_mapping(snapshot, "metric_snapshot")
        stable_scope, scope_target = _scope_snapshots(scope)
        _reject_input_keys(payload, "metric_snapshot")
        source = _optional_text(payload.get("source"), "source")
        source_ref = _resolve_alias(payload, ("source_ref", "external_ref"), "source_ref", required=True)
        if not source:
            raise ValueError("source is required")
        if not source_ref:
            raise ValueError("source_ref or external_ref is required")
        measurements = payload.get("measurements")
        if type(measurements) is not dict or not measurements:
            raise ValueError("measurements are required")
        self._validate_measurements(measurements)
        timestamp = _resolve_alias(
            payload,
            ("timestamp", "collected_at"),
            "timestamp",
            required=True,
            allowed_types=(str, datetime),
        )
        collected_at = _parse_timestamp(timestamp, "collected_at")
        if type(payload.get("time_range")) is dict or "start" in payload or "end" in payload:
            normalized_range, collected_at = _time_range({**payload, "collected_at": collected_at}, required=True)
        else:
            normalized_range = {"start": collected_at, "end": collected_at}
        anchors = _anchors(action)
        target = _target_snapshot(action, scope_target)
        units = payload.get("units", {})
        labels = payload.get("labels", {})
        if units is None:
            units = {}
        if labels is None:
            labels = {}
        if type(units) is not dict or type(labels) is not dict:
            raise ValueError("metric units and labels must be plain objects")
        self._validate_text_map(units, "units")
        self._validate_text_map(labels, "labels")
        attributes = {
            "measurements": dict(measurements),
            "units": dict(units),
            "labels": dict(labels),
        }
        attributes = {key: value for key, value in attributes.items() if value}
        summary = payload.get("summary") or f"Metric snapshot {source_ref} was collected"
        if type(summary) is not str:
            raise ValueError("summary must be factual text")
        return Evidence(
            evidence_type=evidence_type,
            source=source,
            source_ref=source_ref,
            summary=summary,
            scope_snapshot=stable_scope,
            target_snapshot=target,
            time_range=normalized_range,
            collected_at=collected_at,
            external_ref=_optional_text(payload.get("external_ref"), "external_ref"),
            session_id=anchors["session_id"],
            plan_id=anchors["plan_id"],
            action_id=anchors["action_id"],
            plan_step_id=anchors["plan_step_id"],
            hypothesis_id=anchors["hypothesis_id"],
            role_key=anchors["role_key"],
            attributes=attributes,
            status=_normalized_status(payload.get("status") or "observed"),
        )

    def from_pod_snapshot(self, snapshot: Mapping[str, Any], scope: Any, action: Optional[Mapping[str, Any]] = None) -> Evidence:
        return self.from_metric_snapshot(snapshot, scope, action, evidence_type="pod_snapshot")

    def from_node_snapshot(self, snapshot: Mapping[str, Any], scope: Any, action: Optional[Mapping[str, Any]] = None) -> Evidence:
        return self.from_metric_snapshot(snapshot, scope, action, evidence_type="node_snapshot")

    def from_k8s_event(
        self,
        event: Mapping[str, Any],
        scope: Any,
        action: Optional[Mapping[str, Any]] = None,
    ) -> Evidence:
        payload = _as_mapping(event, "kubernetes_event")
        stable_scope, scope_target = _scope_snapshots(scope)
        _reject_input_keys(payload, "kubernetes_event")
        cluster_name = _optional_text(payload.get("cluster_name") or stable_scope.get("cluster_name"), "cluster_name")
        namespace = _optional_text(payload.get("namespace") or stable_scope.get("namespace"), "namespace")
        object_kind = _resolve_alias(payload, ("object_kind", "involved_kind"), "object_kind")
        object_name = _resolve_alias(payload, ("object_name", "involved_name"), "object_name")
        external_ref = _resolve_alias(payload, ("uid", "event_uid", "external_ref"), "event_uid")
        if not all((cluster_name, namespace, object_kind, object_name)):
            raise ValueError("kubernetes event identity is required")
        if not external_ref:
            raise ValueError("kubernetes event identity anchor is required")
        first = _resolve_alias(
            payload,
            ("first_timestamp", "first_observed_at", "event_time"),
            "first_timestamp",
            required=True,
            allowed_types=(str, datetime),
        )
        last = _resolve_alias(
            payload,
            ("last_timestamp", "last_observed_at"),
            "last_timestamp",
            allowed_types=(str, datetime),
        ) or first
        normalized_range, collected_at = _time_range(
            {"start": first, "end": last, "collected_at": payload.get("collected_at") or last},
            required=True,
        )
        anchors = _anchors(action)
        target = {
            **scope_target,
            "cluster_name": cluster_name,
            "namespace": namespace,
            "object_kind": object_kind,
            "object_name": object_name,
            "event_uid": external_ref,
        }
        reason = _optional_text(payload.get("reason"), "reason") or "unknown"
        event_type = _optional_text(payload.get("type"), "type") or "unknown"
        count = payload.get("count", 1)
        self._validate_count(count)
        attributes = {
            "reason": reason,
            "event_type": event_type,
            "count": count,
            "first_observed_at": normalized_range["start"],
            "last_observed_at": normalized_range["end"],
        }
        return Evidence(
            evidence_type="kubernetes_event",
            source=_optional_text(payload.get("source") or "kubernetes", "source"),
            source_ref=f"kubernetes-event:{external_ref}",
            summary=f"Kubernetes event {attributes['reason']} was observed for {object_kind}/{object_name}",
            scope_snapshot=stable_scope,
            target_snapshot=target,
            time_range=normalized_range,
            collected_at=collected_at,
            external_ref=external_ref,
            session_id=anchors["session_id"],
            plan_id=anchors["plan_id"],
            action_id=anchors["action_id"],
            plan_step_id=anchors["plan_step_id"],
            hypothesis_id=anchors["hypothesis_id"],
            role_key=anchors["role_key"],
            attributes=attributes,
            status=_normalized_status(payload.get("status") or "observed"),
        )

    @staticmethod
    def _validate_measurements(value: Any, path: str = "measurements") -> None:
        if type(value) is dict:
            for key, child in value.items():
                if type(key) is not str:
                    raise ValueError(f"{path} must use text keys")
                EvidenceCollector._validate_measurements(child, f"{path}.{key}")
            return
        if type(value) not in {int, float} or not math.isfinite(value):
            raise ValueError(f"{path} must contain finite numeric measurements")

    @staticmethod
    def _validate_text_map(value: dict[str, Any], path: str) -> None:
        for key, child in value.items():
            if type(key) is not str or type(child) is not str:
                raise ValueError(f"{path} must contain text labels and units")

    @staticmethod
    def _validate_count(value: Any) -> None:
        if type(value) is not int or value < 1:
            raise ValueError("count must be an integer greater than or equal to 1")

    @staticmethod
    def public_artifacts_from_result(result: Mapping[str, Any]) -> list[dict[str, Any]]:
        if type(result) is not dict:
            raise ValueError("result must be an object")
        _reject_input_keys(result, "result")
        artifacts = result.get("artifacts", [])
        if artifacts is None or (type(artifacts) is str and artifacts == ""):
            return []
        if type(artifacts) is not list:
            raise ValueError("artifacts must be an array")
        public = []
        for artifact in artifacts:
            if type(artifact) is not dict:
                raise ValueError("artifact must be an object")
            metadata = _artifact_metadata(artifact)
            metadata["evidence_type"] = _artifact_type(artifact)
            public.append(metadata)
        return public

    @staticmethod
    def dedupe(items: list[Evidence]) -> list[Evidence]:
        seen_ids: dict[str, str] = {}
        seen_hashes: dict[str, str] = {}
        result = []
        for item in items:
            evidence = item if isinstance(item, Evidence) else Evidence.from_dict(item)
            existing_hash = seen_ids.get(evidence.evidence_id)
            if existing_hash is not None and existing_hash != evidence.provenance_hash:
                raise ValueError(f"evidence identity collision for {evidence.evidence_id}")
            existing_id = seen_hashes.get(evidence.provenance_hash)
            if existing_id is not None and existing_id != evidence.evidence_id:
                raise ValueError(f"evidence provenance collision for {evidence.provenance_hash}")
            if existing_hash is not None:
                continue
            seen_ids[evidence.evidence_id] = evidence.provenance_hash
            seen_hashes[evidence.provenance_hash] = evidence.evidence_id
            result.append(evidence)
        return result
