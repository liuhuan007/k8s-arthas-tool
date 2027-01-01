"""Versioned, evidence-owned diagnosis report generation."""

from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping

from models.db import db
from services.model_config_compat import load_default_model_config
from services.model_gateway import ModelRequest, get_model_gateway
from services.model_gateway.structured_output import validate_structured_output

from .contracts import AgentEvent, CPU_EVIDENCE_TYPES, CPU_STEP_EVIDENCE_TYPES
from .diagnostic_reporter import DeterministicDiagnosisReporter
from .report_context import (
    ReportContext,
    ReportContextError,
    ReportContextLoader,
    ReportContextNotFound,
    stable_scope_snapshot,
)
from .session_store import get_agent_session_store


PROJECT_ROOT = Path(__file__).resolve().parents[2]
REPORT_ROOT = PROJECT_ROOT / "data" / "reports" / "agent"
PROMPT_REVISION = "task-10-v5"
_WINDOWS_RESERVED_NAMES = {
    "con",
    "prn",
    "aux",
    "nul",
    *(f"com{index}" for index in range(1, 10)),
    *(f"lpt{index}" for index in range(1, 10)),
}
_REPORT_SCOPE_KEYS = {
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
}
_EVIDENCE_REF_KEYS = {
    "evidence_id",
    "evidence_type",
    "run_id",
    "artifact_id",
    "external_ref",
    "source",
    "source_ref",
    "status",
}
_STATEMENT_KEYS = {
    "kind",
    "text",
    "evidence_ids",
    "supporting_evidence_ids",
    "contradicting_evidence_ids",
    "confidence",
    "hypothesis_id",
}
_UNRESOLVED_KEYS = {"code", "hypothesis_id", "required_evidence", "evidence_ids", "field"}
_MISSING_EVIDENCE_KEYS = {"evidence_type", "reason"}
_REPORT_JSON_KEYS = {
    "report_id",
    "session_id",
    "version",
    "status",
    "generation_mode",
    "prompt_revision",
    "model_config_id",
    "scope",
    "scope_key",
    "problem",
    "problem_created_at",
    "report_created_at",
    "report_finished_at",
    "plan_id",
    "participating_roles",
    "facts",
    "inferences",
    "correlation_inferences",
    "unresolved_items",
    "missing_evidence",
    "supported_hypotheses",
    "contradicted_hypotheses",
    "summary",
    "root_cause",
    "root_cause_summary",
    "root_causes",
    "exclusions",
    "confidence",
    "severity",
    "recommendations",
    "next_actions",
    "evidence_refs",
    "evidence_ids",
    "evidence_run_ids",
    "tags",
    "context_fingerprint",
    "report_path",
}


class ReportError(RuntimeError):
    status_code = 500


class ReportNotFoundError(ReportError):
    status_code = 404


class ReportConflictError(ReportError):
    status_code = 409


class ReportDataCorruptError(ReportError):
    status_code = 500


class ReportGenerationError(ReportError):
    status_code = 500


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _safe_segment(value: Any, fallback: str) -> str:
    text = re.sub(r"[^A-Za-z0-9._-]+", "-", str(value or "").strip()).strip(".-_")
    text = text[:96] or fallback
    basename = text.rstrip(" .").split(".", 1)[0].casefold()
    if basename in _WINDOWS_RESERVED_NAMES:
        digest = uuid.uuid5(uuid.NAMESPACE_URL, text).hex[:10]
        return f"{fallback}-{digest}"
    return text


def _lexical_path(path: Any) -> Path:
    candidate = Path(path)
    if not candidate.is_absolute():
        candidate = PROJECT_ROOT / candidate
    return Path(os.path.abspath(os.fspath(candidate)))


def _is_reparse_point(path: Path) -> bool:
    try:
        if path.is_symlink():
            return True
        attributes = int(getattr(os.lstat(path), "st_file_attributes", 0) or 0)
        return bool(attributes & 0x400)
    except (FileNotFoundError, OSError):
        return False


def _assert_no_reparse_ancestors(path: Path) -> None:
    current = _lexical_path(path)
    while True:
        if os.path.lexists(current) and _is_reparse_point(current):
            raise ReportGenerationError("report path is not safe")
        if current.parent == current:
            return
        current = current.parent


def _path_is_within(path: Path, root: Path) -> bool:
    try:
        common = os.path.commonpath([os.path.abspath(os.fspath(path)), os.path.abspath(os.fspath(root))])
    except ValueError:
        return False
    return os.path.normcase(common) == os.path.normcase(os.path.abspath(os.fspath(root)))


def _prepare_safe_root(configured_root: Any) -> tuple[Path, Path]:
    lexical_root = _lexical_path(configured_root)
    _assert_no_reparse_ancestors(lexical_root)
    if os.path.lexists(lexical_root) and _is_reparse_point(lexical_root):
        raise ReportGenerationError("report path is not safe")
    lexical_root.mkdir(parents=True, exist_ok=True)
    _assert_no_reparse_ancestors(lexical_root)
    if not lexical_root.is_dir() or _is_reparse_point(lexical_root):
        raise ReportGenerationError("report path is not safe")
    return lexical_root, Path(os.path.realpath(lexical_root))


def _validate_confined_path(
    path: Any,
    lexical_root: Path,
    real_root: Path,
    *,
    allow_missing: bool = True,
    reject_final_reparse: bool = True,
) -> Path:
    lexical_path = _lexical_path(path)
    if not _path_is_within(lexical_path, lexical_root):
        raise ReportGenerationError("report path is not safe")
    _assert_no_reparse_ancestors(lexical_path)
    if os.path.lexists(lexical_path) and reject_final_reparse and _is_reparse_point(lexical_path):
        raise ReportGenerationError("report path is not safe")
    if not allow_missing and not os.path.lexists(lexical_path):
        raise ReportGenerationError("report path is not safe")
    real_path = Path(os.path.realpath(lexical_path))
    if not _path_is_within(real_path, real_root):
        raise ReportGenerationError("report path is not safe")
    if Path(os.path.realpath(lexical_root)) != real_root or _is_reparse_point(lexical_root):
        raise ReportGenerationError("report path is not safe")
    return lexical_path


def _confined_replace(source: Path, destination: Path, lexical_root: Path, real_root: Path) -> None:
    _validate_confined_path(source, lexical_root, real_root, allow_missing=False)
    _validate_confined_path(destination, lexical_root, real_root)
    os.replace(source, destination)
    _validate_confined_path(destination, lexical_root, real_root, allow_missing=False)


def _confined_unlink(path: Path, lexical_root: Path, real_root: Path) -> None:
    _validate_confined_path(path, lexical_root, real_root, allow_missing=True)
    if os.path.lexists(path):
        if _is_reparse_point(path):
            raise ReportGenerationError("report path is not safe")
        path.unlink()


def _validate_narrative_text(value: Any, limit: int = 1200) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > limit:
        raise ReportDataCorruptError("report data is corrupt")
    text = value.strip()
    lowered = text.casefold()
    if _contains_unsafe_model_text(text):
        raise ReportDataCorruptError("report data is corrupt")
    if re.search(r"(?i)\b(?:run|evidence)(?:[\s_-]?(?:id|ids))\s*[:=]", text):
        raise ReportDataCorruptError("report data is corrupt")
    if re.search(r"(?i)\brun[-_][a-z0-9][a-z0-9._-]*\b", text) or re.search(r"(?i)\bevidence[-_][a-z0-9][a-z0-9._-]*\b", text):
        raise ReportDataCorruptError("report data is corrupt")
    if re.search(r"(?i)(?:[a-z]:[\\/]|\\\\[^\\\s]+|(?:file|https?|ftp)://|(?<![a-z0-9._/-])/+([^\s/]+/+)+[^\s/]*)", text):
        raise ReportDataCorruptError("report data is corrupt")
    if re.search(r"(?i)(?:^|[\s(])/[a-z0-9_.-]+(?:[\s),.;]|$)", text):
        raise ReportDataCorruptError("report data is corrupt")
    if "\x00" in text or any(ord(character) < 32 and character not in "\n\t" for character in text):
        raise ReportDataCorruptError("report data is corrupt")
    return text


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _bounded_text(value: Any, limit: int = 1200) -> str:
    return str(value or "").strip()[:limit]


def _bounded_list(value: Any, limit: int = 20, item_limit: int = 600) -> list[str]:
    if not isinstance(value, list):
        raise ValueError("model list field must be an array")
    result = []
    for item in value[:limit]:
        if not isinstance(item, str):
            raise ValueError("model list entries must be text")
        text = item.strip()
        if text:
            result.append(text[:item_limit])
    return result


def _real_ids(values: Any) -> list[str]:
    if not isinstance(values, list):
        return []
    result = []
    for value in values:
        text = str(value or "").strip()
        if text and text.casefold() not in {"unknown", "none", "null", "n/a"} and text not in result:
            result.append(text[:300])
    return result


def _bounded_ids(values: Any, *, allow_empty: bool = True) -> list[str]:
    if not isinstance(values, list) or len(values) > 200:
        raise ReportDataCorruptError("report data is corrupt")
    result = []
    for value in values:
        if not isinstance(value, str) or not value.strip() or len(value) > 500:
            raise ReportDataCorruptError("report data is corrupt")
        text = value.strip()
        if text in result:
            raise ReportDataCorruptError("report data is corrupt")
        result.append(text)
    if not allow_empty and not result:
        raise ReportDataCorruptError("report data is corrupt")
    return result


def _validate_evidence_refs(value: Any) -> list[dict[str, str]]:
    if not isinstance(value, list) or len(value) > 200:
        raise ReportDataCorruptError("report data is corrupt")
    result = []
    for item in value:
        if not isinstance(item, dict) or set(item) != _EVIDENCE_REF_KEYS:
            raise ReportDataCorruptError("report data is corrupt")
        normalized = {}
        for key in _EVIDENCE_REF_KEYS:
            field = item.get(key)
            if not isinstance(field, str) or len(field) > 500:
                raise ReportDataCorruptError("report data is corrupt")
            lowered = field.casefold()
            if any(marker in lowered for marker in ("stdout", "stderr", "prompt", "secret", "password", "authorization", "api_key", "reasoning", "token")):
                raise ReportDataCorruptError("report data is corrupt")
            if re.search(r"(?i)(?:[a-z]:[\\/]|\\\\[^\\\s]+|(?:file|https?|ftp)://|(?:^|[\s(])/[a-z0-9_.-]+(?:[\s),.;]|$))", field):
                raise ReportDataCorruptError("report data is corrupt")
            normalized[key] = field
        if not normalized["evidence_id"] or not normalized["evidence_type"] or not normalized["source"] or not normalized["source_ref"]:
            raise ReportDataCorruptError("report data is corrupt")
        if normalized["evidence_id"] in {entry["evidence_id"] for entry in result}:
            raise ReportDataCorruptError("report data is corrupt")
        result.append(normalized)
    return result


def _validate_statement(value: Any, expected_kind: str, evidence_ids: set[str]) -> dict[str, Any]:
    if not isinstance(value, dict) or set(value) != _STATEMENT_KEYS or value.get("kind") != expected_kind:
        raise ReportDataCorruptError("report data is corrupt")
    text = _validate_narrative_text(value.get("text"), 1000)
    statement_ids = _bounded_ids(value.get("evidence_ids"), allow_empty=False)
    supporting_ids = _bounded_ids(value.get("supporting_evidence_ids"))
    contradicting_ids = _bounded_ids(value.get("contradicting_evidence_ids"))
    if not set(statement_ids + supporting_ids + contradicting_ids).issubset(evidence_ids):
        raise ReportDataCorruptError("report data is corrupt")
    confidence = value.get("confidence")
    if type(confidence) is not int or not 0 <= confidence <= 100:
        raise ReportDataCorruptError("report data is corrupt")
    hypothesis_id = value.get("hypothesis_id")
    if not isinstance(hypothesis_id, str) or len(hypothesis_id) > 200:
        raise ReportDataCorruptError("report data is corrupt")
    return {
        "kind": expected_kind,
        "text": text,
        "evidence_ids": statement_ids,
        "supporting_evidence_ids": supporting_ids,
        "contradicting_evidence_ids": contradicting_ids,
        "confidence": confidence,
        "hypothesis_id": hypothesis_id,
    }


def _validate_unresolved(value: Any, evidence_ids: set[str]) -> dict[str, Any]:
    if not isinstance(value, dict) or not set(value).issubset(_UNRESOLVED_KEYS):
        raise ReportDataCorruptError("report data is corrupt")
    normalized = {}
    for key, field in value.items():
        if key in {"required_evidence", "evidence_ids"}:
            normalized[key] = _bounded_ids(field)
            if key == "evidence_ids" and not set(normalized[key]).issubset(evidence_ids):
                raise ReportDataCorruptError("report data is corrupt")
        elif not isinstance(field, str) or len(field) > 300:
            raise ReportDataCorruptError("report data is corrupt")
        else:
            normalized[key] = _validate_narrative_text(field, 300)
    return normalized


def _validate_missing_evidence(value: Any) -> list[dict[str, str]]:
    if not isinstance(value, list) or len(value) > len(CPU_EVIDENCE_TYPES):
        raise ReportDataCorruptError("report data is corrupt")
    normalized = []
    seen = set()
    for item in value:
        if not isinstance(item, dict) or set(item) != _MISSING_EVIDENCE_KEYS:
            raise ReportDataCorruptError("report data is corrupt")
        evidence_type = item.get("evidence_type")
        if evidence_type not in CPU_EVIDENCE_TYPES or evidence_type in seen:
            raise ReportDataCorruptError("report data is corrupt")
        seen.add(evidence_type)
        normalized.append(
            {
                "evidence_type": evidence_type,
                "reason": _validate_narrative_text(item.get("reason"), 300),
            }
        )
    return normalized


def _validate_report_projection(
    payload: Any,
    *,
    expected_report_id: str | None = None,
    expected_session_id: str | None = None,
    expected_report_path: str | None = None,
) -> dict[str, Any]:
    if not isinstance(payload, dict) or set(payload) != _REPORT_JSON_KEYS:
        raise ReportDataCorruptError("report data is corrupt")
    if payload.get("status") != "generated":
        raise ReportDataCorruptError("report data is corrupt")
    report_id = payload.get("report_id")
    session_id = payload.get("session_id")
    if not isinstance(report_id, str) or not report_id or not isinstance(session_id, str) or not session_id:
        raise ReportDataCorruptError("report data is corrupt")
    if expected_report_id is not None and report_id != expected_report_id:
        raise ReportDataCorruptError("report data is corrupt")
    if expected_session_id is not None and session_id != expected_session_id:
        raise ReportDataCorruptError("report data is corrupt")
    if type(payload.get("version")) is not int or payload["version"] < 1:
        raise ReportDataCorruptError("report data is corrupt")
    if payload.get("generation_mode") not in {"deterministic_fallback", "model_gateway"}:
        raise ReportDataCorruptError("report data is corrupt")
    if payload.get("prompt_revision") != PROMPT_REVISION:
        raise ReportDataCorruptError("report data is corrupt")
    model_config_id = payload.get("model_config_id")
    if model_config_id is not None and (type(model_config_id) is not int or model_config_id < 1):
        raise ReportDataCorruptError("report data is corrupt")
    scope = payload.get("scope")
    if not isinstance(scope, dict) or not set(scope).issubset(_REPORT_SCOPE_KEYS):
        raise ReportDataCorruptError("report data is corrupt")
    normalized_scope = {}
    for key, value in scope.items():
        if not isinstance(value, str) or len(value) > 300:
            raise ReportDataCorruptError("report data is corrupt")
        normalized_scope[key] = value
    if not isinstance(payload.get("scope_key"), str) or not payload["scope_key"] or len(payload["scope_key"] ) > 500:
        raise ReportDataCorruptError("report data is corrupt")
    evidence_refs = _validate_evidence_refs(payload.get("evidence_refs"))
    evidence_ids = _bounded_ids(payload.get("evidence_ids"))
    expected_evidence_ids = [item["evidence_id"] for item in evidence_refs]
    if evidence_ids != expected_evidence_ids:
        raise ReportDataCorruptError("report data is corrupt")
    evidence_run_ids = _bounded_ids(payload.get("evidence_run_ids"))
    expected_run_ids = list(dict.fromkeys(item["run_id"] for item in evidence_refs if item["run_id"]))
    if evidence_run_ids != expected_run_ids:
        raise ReportDataCorruptError("report data is corrupt")
    facts = [_validate_statement(item, "fact", set(evidence_ids)) for item in payload.get("facts", [])]
    correlation_inferences = [_validate_statement(item, "inference", set(evidence_ids)) for item in payload.get("correlation_inferences", [])]
    unresolved = [_validate_unresolved(item, set(evidence_ids)) for item in payload.get("unresolved_items", [])]
    missing_evidence = _validate_missing_evidence(payload.get("missing_evidence"))
    root_causes = [_validate_statement(item, "inference", set(evidence_ids)) for item in payload.get("root_causes", [])]
    exclusions = [_validate_statement(item, "inference", set(evidence_ids)) for item in payload.get("exclusions", [])]
    status_by_id = _evidence_status_map(evidence_refs)
    if not _statements_use_only_success_evidence(facts, status_by_id):
        raise ReportDataCorruptError("report data is corrupt")
    if root_causes and not _statements_use_only_success_evidence(root_causes, status_by_id):
        raise ReportDataCorruptError("report data is corrupt")
    if not isinstance(payload.get("inferences"), list) or len(payload["inferences"]) > 20:
        raise ReportDataCorruptError("report data is corrupt")
    inferences = [_validate_narrative_text(item, 600) for item in payload["inferences"]]
    recommendations = [_validate_narrative_text(item, 600) for item in payload.get("recommendations", [])]
    next_actions = [_validate_narrative_text(item, 600) for item in payload.get("next_actions", [])]
    if not isinstance(payload.get("recommendations"), list) or not isinstance(payload.get("next_actions"), list):
        raise ReportDataCorruptError("report data is corrupt")
    supported = _bounded_ids(payload.get("supported_hypotheses"))
    contradicted = _bounded_ids(payload.get("contradicted_hypotheses"))
    if type(payload.get("confidence")) is not int or not 0 <= payload["confidence"] <= 100:
        raise ReportDataCorruptError("report data is corrupt")
    severity = payload.get("severity")
    if severity not in {"low", "medium", "high", "critical"}:
        raise ReportDataCorruptError("report data is corrupt")
    tags = _bounded_ids(payload.get("tags"), allow_empty=False)
    roles = payload.get("participating_roles")
    if not isinstance(roles, list) or len(roles) > 50:
        raise ReportDataCorruptError("report data is corrupt")
    normalized_roles = []
    for role in roles:
        if not isinstance(role, dict) or set(role) != {"role_key", "status"}:
            raise ReportDataCorruptError("report data is corrupt")
        normalized_roles.append({"role_key": _validate_narrative_text(role["role_key"], 120), "status": _validate_narrative_text(role["status"], 40)})
    summary = _validate_narrative_text(payload.get("summary"))
    root_cause = _validate_narrative_text(payload.get("root_cause"))
    root_cause_summary = _validate_narrative_text(payload.get("root_cause_summary"))
    problem = payload.get("problem")
    if not isinstance(problem, str) or len(problem) > 1000:
        raise ReportDataCorruptError("report data is corrupt")
    for timestamp_key in ("problem_created_at", "report_created_at", "report_finished_at"):
        if not isinstance(payload.get(timestamp_key), str) or not payload[timestamp_key]:
            raise ReportDataCorruptError("report data is corrupt")
    plan_id = payload.get("plan_id")
    if not isinstance(plan_id, str) or not plan_id or len(plan_id) > 300:
        raise ReportDataCorruptError("report data is corrupt")
    report_path = payload.get("report_path")
    if expected_report_path is not None and report_path != expected_report_path:
        raise ReportDataCorruptError("report data is corrupt")
    if not isinstance(report_path, str) or not report_path:
        raise ReportDataCorruptError("report data is corrupt")
    if expected_report_path is None and Path(report_path).is_absolute():
        raise ReportDataCorruptError("report data is corrupt")
    fingerprint = payload.get("context_fingerprint")
    if (
        not isinstance(fingerprint, str)
        or len(fingerprint) != 64
        or any(character not in "0123456789abcdef" for character in fingerprint)
    ):
        raise ReportDataCorruptError("report data is corrupt")
    return {
        "report_id": report_id,
        "session_id": session_id,
        "version": payload["version"],
        "status": "generated",
        "generation_mode": payload["generation_mode"],
        "prompt_revision": PROMPT_REVISION,
        "model_config_id": model_config_id,
        "scope": normalized_scope,
        "scope_key": payload["scope_key"],
        "problem": problem,
        "problem_created_at": payload["problem_created_at"],
        "report_created_at": payload["report_created_at"],
        "report_finished_at": payload["report_finished_at"],
        "plan_id": plan_id,
        "participating_roles": normalized_roles,
        "facts": facts,
        "inferences": inferences,
        "correlation_inferences": correlation_inferences,
        "unresolved_items": unresolved,
        "missing_evidence": missing_evidence,
        "supported_hypotheses": supported,
        "contradicted_hypotheses": contradicted,
        "summary": summary,
        "root_cause": root_cause,
        "root_cause_summary": root_cause_summary,
        "root_causes": root_causes,
        "exclusions": exclusions,
        "confidence": payload["confidence"],
        "severity": severity,
        "recommendations": recommendations,
        "next_actions": next_actions,
        "evidence_refs": evidence_refs,
        "evidence_ids": evidence_ids,
        "evidence_run_ids": evidence_run_ids,
        "tags": tags,
        "context_fingerprint": fingerprint,
        "report_path": report_path,
    }


def _context_fingerprint(context: ReportContext) -> str:
    """Hash semantic authoritative inputs, excluding report bookkeeping events."""
    payload = {
        "prompt_revision": PROMPT_REVISION,
        "session": {
            "session_id": context.session.get("id") or context.session.get("session_id"),
            "problem": context.session.get("problem") or context.session.get("problem_text"),
            "problem_created_at": context.session.get("created_at"),
            "scope": context.session.get("scope"),
        },
        "plan": context.plan.to_dict(),
        "hypotheses": list(context.hypotheses),
        "evidence": [item.to_dict() for item in context.evidence],
        "role_results": list(context.role_results),
        "external_analyses": list(context.external_analyses),
        "correlation": context.correlation.to_dict(),
    }
    if any(_sparse_cpu_issue(issue) for issue in context.correlation.unresolved_items):
        payload["cpu_sample_policy"] = "sparse-report-v1"
    return hashlib.sha256(_json(payload).encode("utf-8")).hexdigest()


def _evidence_refs(context: ReportContext) -> list[dict[str, str]]:
    return [
        {
            "evidence_id": item.evidence_id[:300],
            "evidence_type": item.evidence_type[:80],
            "run_id": item.run_id[:300],
            "artifact_id": item.artifact_id[:300],
            "external_ref": item.external_ref[:500],
            "source": item.source[:200],
            "source_ref": item.source_ref[:500],
            "status": item.status[:40],
        }
        for item in context.evidence
    ]


def _safe_unresolved(items: Any, evidence_ids: set[str]) -> list[dict[str, Any]]:
    if not isinstance(items, (list, tuple)) or len(items) > 50:
        raise ReportGenerationError("report generation failed")
    result = []
    for item in items:
        try:
            result.append(_validate_unresolved(item, evidence_ids))
        except ReportDataCorruptError as exc:
            raise ReportGenerationError("report generation failed") from exc
    return result


def _cpu_missing_evidence(context: ReportContext) -> list[dict[str, str]]:
    if not any(str(getattr(step, "plan_step_id", "")) in CPU_STEP_EVIDENCE_TYPES for step in context.plan.steps):
        return []
    collected = {
        item.evidence_type
        for item in context.evidence
        if item.evidence_type in CPU_EVIDENCE_TYPES and item.status == "success"
    }
    return [
        {
            "evidence_type": evidence_type,
            "reason": "required CPU evidence was not collected successfully",
        }
        for evidence_type in CPU_STEP_EVIDENCE_TYPES.values()
        if evidence_type not in collected
    ]


def _sparse_cpu_issue(issue: Mapping[str, Any]) -> bool:
    return issue.get("code") == "claim_not_observed" and issue.get("field") == "headline_total_samples"


def _unresolved_cpu_symbol_issue(issue: Mapping[str, Any]) -> bool:
    return issue.get("code") == "claim_not_observed" and issue.get("field") == "headline_top_self_method"


def _unverified_cpu_share_issue(issue: Mapping[str, Any]) -> bool:
    return issue.get("code") == "claim_not_observed" and issue.get("field") == "headline_top_self_samples"


def _apply_cpu_sample_limit(sections, context, unresolved, *, model):
    anchors = {key for issue in unresolved if _sparse_cpu_issue(issue) for key in issue.get("evidence_ids", [])}
    symbols = any(_unresolved_cpu_symbol_issue(issue) for issue in unresolved)
    share = any(_unverified_cpu_share_issue(issue) for issue in unresolved)
    if not anchors and not symbols and not share:
        return sections
    summary = ""
    if anchors:
        counts = [item.attributes.get("headline_total_samples") for item in context.evidence
                  if item.evidence_type == "cpu_profile" and item.evidence_id in anchors]
        if len(counts) == 1 and type(counts[0]) is int and counts[0] >= 0:
            summary = f"本次 CPU 采样仅有 {counts[0]} 个样本。"
        else:
            summary = "相关 CPU 采样的样本量不足或总数未知。"
    if symbols:
        summary += "CPU 采样首位栈帧未解析，无法定位业务方法。"
    if share:
        summary += "显示占比可能受四舍五入影响，原始样本数未达到或无法证实热点阈值。"
    reason = "方法占比仅供参考，不能据此确认或排除热点。"
    if context.correlation.supported_hypotheses:
        # Other observations, e.g. top threads, may independently support a hypothesis.
        return {**sections, "summary": _bounded_text(summary + reason + sections["summary"])}
    return {
        "summary": summary + reason,
        "root_cause": "现有证据不能确认根因。",
        "confidence": 0,
        "inferences": [reason],
        "recommendations": ["先核对告警时间、目标实例与采样窗口是否一致，避免据此调整服务配置。"],
        "next_actions": (sections["next_actions"] if model else []) or [
            "对照同一时段的请求量、进程 CPU 和线程栈，检查采样是否覆盖异常。"
        ],
    }


# Give the model explicit instructions so already collected evidence is not called missing.
def _unresolved_explanations(unresolved_items: list[dict[str, Any]]) -> list[str]:
    explanations: list[str] = []
    for item in unresolved_items:
        code = str(item.get("code") or "")
        evidence_types = [str(value) for value in (item.get("required_evidence") or [])]
        subject = ", ".join(evidence_types) if evidence_types else "the required evidence"
        has_ids = bool(item.get("evidence_ids"))
        if _sparse_cpu_issue(item):
            explanations.append(
                f"{subject} was collected, but the sample count is too small or unavailable. "
                "Describe the observed shares as preliminary. Do not infer a hotspot or rule one out. "
                "Do not request automatic resampling."
            )
        elif _unresolved_cpu_symbol_issue(item):
            explanations.append(
                f"{subject} was collected but its leading frame has an unresolved symbol. "
                "Treat the sample share as a fact, not a named business method. "
                "Do not confirm or exclude a hotspot, or request automatic resampling."
            )
        elif _unverified_cpu_share_issue(item):
            explanations.append(
                f"{subject} has a rounded or inconsistent leading share. "
                "The original sample counts do not establish the configured hotspot threshold. "
                "Do not infer a hotspot or rule one out from the displayed percentage alone."
            )
        elif code == "claim_not_observed":
            explanations.append(
                f"{subject} was collected successfully but did not show the claimed condition; "
                f"it is evidence that does not support the hypothesis, not missing data - describe it that "
                f"way and do not request it again in next_actions."
            )
        elif code == "missing_evidence":
            explanations.append(
                f"{subject} was not collected; describe it as missing and list it in next_actions."
            )
        elif code == "conflicting_snapshot":
            explanations.append(
                f"{subject}: the collected snapshots disagree with each other; describe the conflict."
            )
        elif code == "incompatible_evidence":
            explanations.append(
                f"some evidence for this hypothesis does not fit its scope, target or time window "
                f"and was excluded; it is not missing data."
            )
        elif code == "external_analysis_unverified":
            explanations.append(
                "an external analysis was provided but could not be verified against the collected "
                "evidence; treat it as unverified, not as fact."
            )
        else:
            explanations.append(
                f"{subject} is unresolved ({code or 'unspecified reason'}"
                f"{'; evidence was collected' if has_ids else '; evidence was not collected'})."
            )
    return explanations


# Lower-case phrases a model uses to ask for an evidence type again. Prompt wording alone did not
# hold across real samples: the same v5 prompt dropped the request once and kept it the next time.
_RECOLLECTION_PHRASES: dict[str, tuple[str, ...]] = {
    "thread_stacks": ("thread stack", "stack trace", "thread dump", "线程栈", "线程堆栈", "堆栈"),
    "cpu_profile": ("cpu profil", "cpu sampl", "flame graph", "async-profiler", "CPU 采样", "火焰图"),
    "top_cpu_threads": ("top cpu thread", "cpu-consuming thread", "thread_top", "cpu thread"),
    "gc_summary": ("gc log", "gc summary", "garbage collection", "GC 日志"),
    "jvm_overview": ("jvm overview", "jvm dashboard", "jvm_info"),
}


def _drop_recollection_of_collected_evidence(next_actions: list[str], unresolved_items: list[dict[str, Any]]) -> list[str]:
    covered: set[str] = set()
    for item in unresolved_items:
        if item.get("code") == "claim_not_observed":
            covered.update(str(value) for value in (item.get("required_evidence") or []))
    phrases: tuple[str, ...] = tuple(
        phrase for evidence_type in covered for phrase in _RECOLLECTION_PHRASES.get(evidence_type, ())
    )
    if not phrases:
        return next_actions
    return [action for action in next_actions if not any(phrase in action.lower() for phrase in phrases)]


def _external_source_label(analysis: dict[str, Any]) -> str:
    source = str(analysis.get("agent_source") or "external_mcp")
    name = str(analysis.get("agent_name") or source)
    return source if name == source else f"{source}:{name}"


def _external_report_sections(
    context: ReportContext,
    evidence_ids: set[str],
) -> tuple[list[str], list[dict[str, Any]]]:
    inferences: list[str] = []
    unresolved: list[dict[str, Any]] = []
    for analysis_index, analysis in enumerate(context.external_analyses):
        source = _validate_narrative_text(_external_source_label(analysis), 120)
        supporting_ids = list(analysis.get("supporting_evidence_ids") or [])
        if not supporting_ids or not set(supporting_ids).issubset(evidence_ids):
            unresolved.append({
                "code": "external_analysis_unverified",
                "hypothesis_id": source,
                "evidence_ids": [],
            })
            continue
        support_text = ", ".join(supporting_ids)
        if len(support_text) > 240:
            displayed_ids = []
            for index, evidence_id in enumerate(supporting_ids):
                remaining = len(supporting_ids) - index
                suffix = f"+{remaining} more"
                candidate = ", ".join(displayed_ids + [evidence_id])
                separator = ", " if displayed_ids else ""
                if len(candidate + separator + suffix) > 240:
                    break
                displayed_ids.append(evidence_id)
            omitted = len(supporting_ids) - len(displayed_ids)
            support_text = ", ".join(displayed_ids)
            if omitted:
                support_text += (", " if support_text else "") + f"+{omitted} more"
        prefix = f"{source} (support: {support_text}): "
        texts = []
        for field in ("root_cause", "summary"):
            value = analysis.get(field)
            if isinstance(value, str) and value.strip():
                texts.append(value.strip())
        for collection in ("inferences", "hypotheses"):
            values = analysis.get(collection)
            if not isinstance(values, list):
                continue
            for value in values:
                if isinstance(value, str):
                    text = value
                elif isinstance(value, dict):
                    text = value.get("text") or value.get("title") or value.get("statement")
                else:
                    continue
                if isinstance(text, str) and text.strip():
                    texts.append(text.strip())
        projected = 0
        for text in dict.fromkeys(texts):
            if len(inferences) >= 20:
                unresolved.append({
                    "code": "external_analysis_projection_limit",
                    "hypothesis_id": source,
                    "field": f"count={len(context.external_analyses) - analysis_index}",
                })
                return inferences, unresolved
            bounded = _validate_narrative_text(text[:1000], 1000)
            available = 600 - len(prefix)
            if len(bounded) > available:
                bounded = bounded[:available - 3].rstrip() + "..."
            rendered = _validate_narrative_text(prefix + bounded, 600)
            if rendered not in inferences:
                inferences.append(rendered)
                projected += 1
        if not projected:
            unresolved.append({
                "code": "external_analysis_not_projected",
                "hypothesis_id": source,
                "evidence_ids": supporting_ids,
            })
    return inferences, unresolved


def _evidence_authority_sections(
    inferences: list[dict[str, Any]],
    status_by_id: dict[str, str],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    root_causes = []
    exclusions = []
    for inference in inferences:
        supporting_ids = list(inference.get("supporting_evidence_ids") or [])
        contradicting_ids = list(inference.get("contradicting_evidence_ids") or [])
        if supporting_ids and contradicting_ids:
            # Keep both sides in correlation_inferences, never split a conflict into two conclusions.
            continue
        if supporting_ids and all(status_by_id.get(evidence_id) == "success" for evidence_id in supporting_ids):
            root = dict(inference)
            root["evidence_ids"] = supporting_ids
            root["supporting_evidence_ids"] = supporting_ids
            root["contradicting_evidence_ids"] = []
            root_causes.append(root)
        if contradicting_ids:
            exclusion = dict(inference)
            exclusion["evidence_ids"] = contradicting_ids
            exclusion["supporting_evidence_ids"] = []
            exclusion["contradicting_evidence_ids"] = contradicting_ids
            exclusions.append(exclusion)
    return root_causes, exclusions


def _evidence_status_map(evidence_refs: list[dict[str, str]]) -> dict[str, str]:
    return {item["evidence_id"]: item["status"].strip().lower() for item in evidence_refs}


def _statements_use_only_success_evidence(
    statements: list[dict[str, Any]],
    status_by_id: dict[str, str],
) -> bool:
    return all(
        statement.get("evidence_ids")
        and all(status_by_id.get(evidence_id) == "success" for evidence_id in statement["evidence_ids"])
        for statement in statements
    )


def _contains_unsafe_model_text(value: str, api_key: str = "") -> bool:
    lowered = value.casefold()
    markers = ("stdout", "stderr", "secret", "password", "authorization", "api_key", "prompt", "reasoning", "run_id", "evidence_id", "token", "bearer ")
    if any(marker in lowered for marker in markers):
        return True
    if re.search(r"(?i)\b(?:run|evidence)(?:[\s_-]?(?:id|ids))\b", value):
        return True
    if re.search(r"(?i)\b(?:run|evidence)(?:[\s_-]?(?:id|ids))\s*[:=]", value):
        return True
    if re.search(r"(?i)\brun[-_][a-z0-9][a-z0-9._-]*\b", value) or re.search(r"(?i)\bevidence[-_][a-z0-9][a-z0-9._-]*\b", value):
        return True
    if re.search(r"(?i)(?:[a-z]:[\\/]|\\\\[^\\\s]+|(?:file|https?|ftp)://|(?<![a-z0-9._/-])/+([^\s/]+/+)+[^\s/]*)", value):
        return True
    if re.search(r"(?i)(?:^|[\s(])/[a-z0-9_.-]+(?:[\s),.;]|$)", value):
        return True
    if re.search(r"(?i)\b(?:sk|ak|ghp|xox[baprs])-[a-z0-9_-]{8,}\b", value):
        return True
    return bool(api_key and api_key in value)


MODEL_SCHEMA = {
    "type": "object",
    "required": ["summary", "root_cause", "confidence", "inferences", "recommendations", "next_actions"],
    "additionalProperties": False,
    "properties": {
        "summary": {"type": "string"},
        "root_cause": {"type": "string"},
        "confidence": {"type": "integer"},
        "inferences": {"type": "array"},
        "recommendations": {"type": "array"},
        "next_actions": {"type": "array"},
    },
}

_MODEL_SYSTEM_PROMPT = (
    "You write the interpretation section of a Java performance diagnosis report. "
    "The user message is a JSON object whose `output_schema` is the exact contract for your reply and whose "
    "`required_keys` lists every key you must include. Reply with ONE JSON object and nothing else: no Markdown "
    "fences, no commentary, no keys outside the schema (additionalProperties is false). "
    "Field semantics: summary (string, <=300 chars, what was observed in plain language); root_cause (string, "
    "<=500 chars, the most supported explanation; when it is not supported, describe what the collected data "
    "shows instead of the claim - never that data is lacking when `facts` contains it); confidence (integer "
    "0-100, how well the facts support root_cause; keep it low when evidence is thin or conflicting); "
    "inferences (array of strings, each a conclusion drawn from facts, never a restatement of raw values); "
    "recommendations (array of strings, concrete and safe diagnostic or remediation steps); next_actions "
    "(array of strings, the next evidence to collect, ordered by value; never ask for an evidence type that a "
    "claim_not_observed item already covers, because it was collected). "
    "Hard rules: do NOT copy evidence identifiers, run identifiers, thread dump ids, file paths, URLs, commands, "
    "prompts, secrets or reasoning traces into any field; refer to evidence only by description (for example "
    "'the thread sampling captured 8 threads'). Do NOT invent numbers or facts that are absent from `facts`. "
    "`unresolved_items[].code` tells you why a claim is unresolved and you must describe it accurately: "
    "missing_evidence means the evidence was never collected (say it is missing and put it in next_actions); "
    "claim_not_observed means the evidence WAS collected (it is in `facts`) but the claimed condition was "
    "not observed in it (say the data was collected and does not support the claim, and never describe it as "
    "missing or unavailable); conflicting_snapshot / incompatible_evidence / external_analysis_unverified mean the "
    "evidence disagrees, does not fit, or is unverified. `unresolved_explanations` states each of these in plain "
    "words - follow it exactly. When `unresolved_items` is non-empty or "
    "`supported_hypotheses` is empty, say so in summary and lower confidence. Write in the same language as "
    "`problem`."
)


class ReportWriter:
    def __init__(self, database=None, session_store=None, model_gateway=None, context_loader=None):
        self.database = database or db
        self.session_store = session_store or get_agent_session_store()
        self.model_gateway = model_gateway
        self.context_loader = context_loader or ReportContextLoader(session_store=self.session_store)

    def generate(self, session_id: str, user_id: int) -> dict[str, Any]:
        allocation = self._allocate(session_id, user_id, first=True)
        return self._run_generation(allocation, user_id)

    def regenerate(self, session_id: str, user_id: int) -> dict[str, Any]:
        allocation = self._allocate(session_id, user_id, first=False)
        return self._run_generation(allocation, user_id)

    def recover_stale_generation(
        self,
        session_id: str,
        user_id: int,
        stale_after_seconds: int = 300,
    ) -> dict[str, Any]:
        now = datetime.now(timezone.utc)
        with self.database.connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                """SELECT r.id, r.created_at, r.status FROM diagnosis_reports r
                   JOIN agent_sessions s ON s.id = r.session_id
                   WHERE r.session_id = ? AND s.user_id = ?
                   ORDER BY r.version DESC LIMIT 1""",
                (session_id, user_id),
            ).fetchone()
            if not row or row["status"] != "generating":
                raise ReportConflictError("no stale report generation exists")
            try:
                created_at = datetime.fromisoformat(str(row["created_at"] or ""))
            except (TypeError, ValueError) as exc:
                raise ReportConflictError("report generation timestamp is invalid") from exc
            if created_at.tzinfo is None or created_at.utcoffset() is None:
                created_at = created_at.replace(tzinfo=timezone.utc)
            else:
                created_at = created_at.astimezone(timezone.utc)
            if (now - created_at).total_seconds() < max(1, int(stale_after_seconds)):
                raise ReportConflictError("report generation is still in progress")
            connection.execute(
                """UPDATE diagnosis_reports
                   SET status = 'failed', error_message = ?, finished_at = ?
                   WHERE id = ? AND status = 'generating'""",
                ("stale report generation recovered", now.isoformat(), row["id"]),
            )
        return self.regenerate(session_id, user_id)

    def list_reports(self, session_id: str, user_id: int) -> list[dict[str, Any]]:
        rows = self.database.fetch_all(
            """SELECT r.* FROM diagnosis_reports r
               JOIN agent_sessions s ON s.id = r.session_id
               WHERE r.session_id = ? AND s.user_id = ?
               ORDER BY r.version ASC""",
            (session_id, user_id),
        )
        result = []
        for row in rows:
            try:
                result.append(self._row_to_report(row, raise_corrupt=False))
            except ReportDataCorruptError:
                result.append(self._corrupt_projection(row))
        return result

    def get_report(self, report_id: str, user_id: int) -> dict[str, Any]:
        row = self.database.fetch_one(
            """SELECT r.* FROM diagnosis_reports r
               JOIN agent_sessions s ON s.id = r.session_id
               WHERE r.id = ? AND s.user_id = ?""",
            (report_id, user_id),
        )
        if not row:
            raise ReportNotFoundError("report not found")
        return self._row_to_report(row, raise_corrupt=True)

    def get_latest_generated(self, session_id: str, user_id: int) -> dict[str, Any] | None:
        row = self.database.fetch_one(
            """SELECT r.* FROM diagnosis_reports r
               JOIN agent_sessions s ON s.id = r.session_id
               WHERE r.session_id = ? AND s.user_id = ? AND r.status = 'generated'
               ORDER BY r.version DESC LIMIT 1""",
            (session_id, user_id),
        )
        return self._row_to_report(row, raise_corrupt=True) if row else None

    def get_status(self, session_id: str, user_id: int) -> dict[str, Any]:
        row = self.database.fetch_one(
            """SELECT r.* FROM diagnosis_reports r
               JOIN agent_sessions s ON s.id = r.session_id
               WHERE r.session_id = ? AND s.user_id = ?
               ORDER BY r.version DESC LIMIT 1""",
            (session_id, user_id),
        )
        if not row:
            return {
                "session_id": session_id,
                "report_id": None,
                "version": 0,
                "status": "not_generated",
            }
        try:
            projection = self._row_to_report(row, raise_corrupt=True)
        except ReportDataCorruptError:
            return {
                "session_id": session_id,
                "report_id": row.get("id"),
                "version": int(row.get("version") or 0),
                "status": "corrupt",
                "finished_at": row.get("finished_at"),
                "error_message": "report data is corrupt",
            }
        return {
            "session_id": session_id,
            "report_id": projection["report_id"],
            "version": projection["version"],
            "status": projection["status"],
            "finished_at": projection["finished_at"],
            "error_message": projection["error_message"],
            "created_at": projection["created_at"],
        }

    def is_current(self, session_id: str, user_id: int, report: dict[str, Any]) -> bool:
        payload = report.get("report_json") if isinstance(report, dict) else None
        if not isinstance(payload, dict):
            raise ReportDataCorruptError("report data is corrupt")
        if (
            report.get("status") != "generated"
            or payload.get("status") != "generated"
            or report.get("session_id") != session_id
            or payload.get("session_id") != session_id
        ):
            return False
        try:
            context = self.context_loader.load(session_id, user_id)
        except ReportContextError as exc:
            raise ReportGenerationError("report freshness check failed") from exc
        if payload.get("plan_id") != context.plan.plan_id:
            return False
        if payload.get("context_fingerprint") != _context_fingerprint(context):
            return False
        reported_refs = _validate_evidence_refs(payload.get("evidence_refs"))
        current_refs = _evidence_refs(context)
        return sorted(_json(item) for item in reported_refs) == sorted(
            _json(item) for item in current_refs
        )

    def _allocate(self, session_id: str, user_id: int, first: bool) -> dict[str, Any]:
        with self.database.connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            session = connection.execute(
                "SELECT id, user_id FROM agent_sessions WHERE id = ? AND user_id = ?",
                (session_id, user_id),
            ).fetchone()
            if not session:
                raise ReportNotFoundError("session not found")
            count = connection.execute(
                "SELECT COUNT(*) FROM diagnosis_reports WHERE session_id = ?",
                (session_id,),
            ).fetchone()[0]
            if first and count:
                raise ReportConflictError("report already exists; use regenerate")
            if not first and not count:
                raise ReportConflictError("report does not exist; use generate")
            version = connection.execute(
                "SELECT COALESCE(MAX(version), 0) + 1 FROM diagnosis_reports WHERE session_id = ?",
                (session_id,),
            ).fetchone()[0]
            report_id = uuid.uuid4().hex
            created_at = _now()
            connection.execute(
                """INSERT INTO diagnosis_reports
                   (id, session_id, version, status, report_json, evidence_refs_json, prompt_revision, created_at)
                   VALUES (?, ?, ?, 'generating', NULL, '[]', ?, ?)""",
                (report_id, session_id, int(version), PROMPT_REVISION, created_at),
            )
        return {
            "report_id": report_id,
            "session_id": session_id,
            "version": int(version),
            "created_at": created_at,
        }

    def _run_generation(self, allocation: dict[str, Any], user_id: int) -> dict[str, Any]:
        report_path = None
        try:
            context = self.context_loader.load(allocation["session_id"], user_id)
            config = load_default_model_config(user_id, database=self.database)
            report = self._compose(allocation, context, user_id, config)
            markdown = self._markdown(report)
            report_path = self._write_markdown(allocation["session_id"], allocation["report_id"], markdown)
            report["report_path"] = report_path
            self._finish_success(allocation, report, config, user_id)
        except Exception as exc:
            self._compensate_failed(
                allocation,
                user_id,
                report_path,
                "report generation failed",
                eligible_statuses=("generating", "generated"),
                append_event=True,
            )
            raise ReportGenerationError("report generation failed") from exc
        try:
            self._append_report_event(report, user_id)
        except Exception as exc:
            self._compensate_failed(
                allocation,
                user_id,
                report_path,
                "report event append failed; repair required",
                eligible_statuses=("generated",),
                append_event=False,
            )
            raise ReportGenerationError("report generation failed") from exc
        return self.get_report(allocation["report_id"], user_id)

    def _compose(self, allocation: dict[str, Any], context: ReportContext, user_id: int, config: dict[str, Any] | None) -> dict[str, Any]:
        evidence_refs = _evidence_refs(context)
        status_by_id = _evidence_status_map(evidence_refs)
        evidence_ids = [item["evidence_id"] for item in evidence_refs]
        evidence_run_ids = _real_ids([item["run_id"] for item in evidence_refs])
        correlation_payload = context.correlation.to_dict()
        try:
            facts = [_validate_statement(item, "fact", set(evidence_ids)) for item in correlation_payload.get("facts", [])]
            correlation_inferences = [
                _validate_statement(item, "inference", set(evidence_ids))
                for item in correlation_payload.get("inferences", [])
            ]
        except ReportDataCorruptError as exc:
            raise ReportGenerationError("report generation failed") from exc
        if not _statements_use_only_success_evidence(facts, status_by_id):
            raise ReportGenerationError("report generation failed")
        unresolved = _safe_unresolved(correlation_payload.get("unresolved_items", []), set(evidence_ids))
        try:
            external_inferences, external_unresolved = _external_report_sections(context, set(evidence_ids))
        except ReportDataCorruptError as exc:
            raise ReportGenerationError("report generation failed") from exc
        unresolved.extend(external_unresolved)
        missing_evidence = _cpu_missing_evidence(context)
        for item in missing_evidence:
            if not any(
                unresolved_item.get("code") == "missing_evidence"
                and item["evidence_type"] in unresolved_item.get("required_evidence", [])
                for unresolved_item in unresolved
            ):
                unresolved.append(
                    {
                        "code": "missing_evidence",
                        "required_evidence": [item["evidence_type"]],
                        "evidence_ids": [],
                    }
                )
        if config:
            sections = self._model_sections(context, correlation_payload, config, user_id, unresolved)
            generation_mode = "model_gateway"
            model_config_id = config.get("id")
        else:
            sections = DeterministicDiagnosisReporter().build_evidence_sections(
                correlation_payload,
                scope=stable_scope_snapshot(context.session.get("scope") or {}),
            )
            generation_mode = "deterministic_fallback"
            model_config_id = None
        sections = _apply_cpu_sample_limit(sections, context, unresolved, model=bool(config))
        confidence = max(0, min(100, int(sections["confidence"])))
        if any(item["evidence_type"] == "cpu_profile" for item in missing_evidence):
            confidence = min(confidence, 70)
        root_causes, exclusions = _evidence_authority_sections(correlation_inferences, status_by_id)
        report_inferences = external_inferences + sections["inferences"]
        if len(report_inferences) > 20:
            unresolved.append({
                "code": "report_inference_projection_limit",
                "hypothesis_id": generation_mode,
                "field": f"count={len(report_inferences) - 20}",
            })
        scope = stable_scope_snapshot(context.session.get("scope") or {})
        report = {
            "report_id": allocation["report_id"],
            "session_id": allocation["session_id"],
            "version": allocation["version"],
            "status": "generated",
            "generation_mode": generation_mode,
            "prompt_revision": PROMPT_REVISION,
            "model_config_id": model_config_id,
            "scope": scope,
            "scope_key": context.plan.scope_key,
            "problem": _bounded_text(context.session.get("problem") or context.session.get("problem_text"), 1000),
            "problem_created_at": context.session.get("created_at"),
            "report_created_at": allocation["created_at"],
            "report_finished_at": None,
            "plan_id": context.plan.plan_id,
            "context_fingerprint": _context_fingerprint(context),
            "participating_roles": self._participating_roles(context),
            "facts": facts,
            "inferences": report_inferences[:20],
            "correlation_inferences": correlation_inferences,
            "unresolved_items": unresolved,
            "missing_evidence": missing_evidence,
            "supported_hypotheses": list(context.correlation.supported_hypotheses),
            "contradicted_hypotheses": list(context.correlation.contradicted_hypotheses),
            "summary": sections["summary"],
            "root_cause": sections["root_cause"],
            "root_cause_summary": sections["root_cause"],
            "root_causes": root_causes,
            "exclusions": exclusions,
            "confidence": confidence,
            "severity": "high" if confidence >= 80 else ("medium" if confidence >= 50 else "low"),
            "recommendations": sections["recommendations"],
            "next_actions": sections["next_actions"],
            "evidence_refs": evidence_refs,
            "evidence_ids": evidence_ids,
            "evidence_run_ids": evidence_run_ids,
            "tags": ["agent-report", context.plan.scope_key.split(":", 1)[0]],
        }
        return report

    def _model_sections(
        self,
        context: ReportContext,
        correlation: dict[str, Any],
        config: dict[str, Any],
        user_id: int,
        unresolved_items: list[dict[str, Any]],
    ) -> dict[str, Any]:
        prompt_payload = {
            "problem": _bounded_text(context.session.get("problem") or context.session.get("problem_text"), 1000),
            "scope_key": context.plan.scope_key,
            "required_keys": list(MODEL_SCHEMA["required"]),
            "output_schema": MODEL_SCHEMA,
            "facts": correlation.get("facts", []),
            "authoritative_inferences": correlation.get("inferences", []),
            "unresolved_items": unresolved_items,
            "unresolved_explanations": _unresolved_explanations(unresolved_items),
            "supported_hypotheses": correlation.get("supported_hypotheses", []),
            "contradicted_hypotheses": correlation.get("contradicted_hypotheses", []),
        }
        request = ModelRequest(
            messages=[
                {"role": "system", "content": _MODEL_SYSTEM_PROMPT},
                {"role": "user", "content": _json(prompt_payload)},
            ],
            config_id=int(config["id"]) if config.get("id") is not None else None,
            response_schema=MODEL_SCHEMA,
            metadata={"purpose": "diagnosis_report", "prompt_revision": PROMPT_REVISION},
        )
        gateway = self.model_gateway or get_model_gateway()
        try:
            response = gateway.complete(request, user_id)
            content = response.content if hasattr(response, "content") else ""
            parsed = validate_structured_output(content, MODEL_SCHEMA)
        except Exception as exc:
            raise ReportGenerationError("report generation failed") from exc
        if not isinstance(parsed, dict):
            raise ReportGenerationError("report generation failed")
        for key in ("summary", "root_cause"):
            if not isinstance(parsed.get(key), str) or not parsed[key].strip() or _contains_unsafe_model_text(parsed[key], str(config.get("api_key") or "")):
                raise ReportGenerationError("report generation failed")
        confidence = parsed.get("confidence")
        if type(confidence) is not int or not 0 <= confidence <= 100:
            raise ReportGenerationError("report generation failed")
        try:
            inferences = _bounded_list(parsed.get("inferences"))
            recommendations = _bounded_list(parsed.get("recommendations"))
            next_actions = _bounded_list(parsed.get("next_actions"))
        except ValueError as exc:
            raise ReportGenerationError("report generation failed") from exc
        if any(_contains_unsafe_model_text(item, str(config.get("api_key") or "")) for item in inferences + recommendations + next_actions):
            raise ReportGenerationError("report generation failed")
        next_actions = _drop_recollection_of_collected_evidence(next_actions, unresolved_items)
        return {
            "summary": parsed["summary"].strip()[:1200],
            "root_cause": parsed["root_cause"].strip()[:1200],
            "confidence": confidence,
            "inferences": inferences,
            "recommendations": recommendations,
            "next_actions": next_actions,
        }

    @staticmethod
    def _participating_roles(context: ReportContext) -> list[dict[str, Any]]:
        keys = {str(getattr(step, "role_key", "") or "") for step in context.plan.steps}
        result = []
        for item in context.role_results:
            key = item.get("role_key") or ""
            if key:
                keys.add(key)
        for key in sorted(item for item in keys if item):
            matched = next((item for item in context.role_results if item.get("role_key") == key), {})
            result.append({"role_key": key[:120], "status": str(matched.get("status") or "persisted")[:40]})
        return result

    def _markdown(self, report: dict[str, Any]) -> str:
        lines = [
            "# Diagnosis report",
            "",
            f"- Report ID: `{report['report_id']}`",
            f"- Session ID: `{report['session_id']}`",
            f"- Version: `{report['version']}`",
            f"- Scope: `{report['scope_key']}`",
            f"- Plan ID: `{report['plan_id']}`",
            "",
            "## Summary",
            "",
            report.get("summary", ""),
            "",
            "## Facts",
            "",
        ]
        lines.extend(f"- {item.get('text', '')} (evidence: {', '.join(item.get('evidence_ids', []))})" for item in report.get("facts", []))
        if not report.get("facts"):
            lines.append("- No authoritative facts were available.")
        lines.extend(["", "## Inferences", ""])
        lines.extend(f"- {item}" for item in report.get("inferences", []))
        if not report.get("inferences"):
            lines.append("- No additional inference was generated.")
        lines.extend(["", "## Unresolved items", ""])
        for item in report.get("unresolved_items", []):
            if _sparse_cpu_issue(item):
                lines.append("- CPU 样本量不足或总数未知，方法占比仅供参考，无法据此确认或排除热点。")
            lines.append(f"- `{_json(item)}`")
        if not report.get("unresolved_items"):
            lines.append("- None recorded.")
        lines.extend(["", "## Missing evidence", ""])
        lines.extend(
            f"- `{item['evidence_type']}`: {item['reason']}"
            for item in report.get("missing_evidence", [])
        )
        if not report.get("missing_evidence"):
            lines.append("- None recorded.")
        lines.extend(["", "## Supported hypotheses", ""])
        lines.extend(f"- `{item}`" for item in report.get("supported_hypotheses", []))
        lines.extend(["", "## Contradicted hypotheses", ""])
        lines.extend(f"- `{item}`" for item in report.get("contradicted_hypotheses", []))
        lines.extend(["", "## Root cause", "", report.get("root_cause", "")])
        lines.extend(["", "## Structured root causes", ""])
        lines.extend(
            f"- {item['text']} (evidence: {', '.join(item['evidence_ids'])})"
            for item in report.get("root_causes", [])
        )
        if not report.get("root_causes"):
            lines.append("- None established.")
        lines.extend(["", "## Exclusions", ""])
        lines.extend(
            f"- {item['text']} (evidence: {', '.join(item['evidence_ids'])})"
            for item in report.get("exclusions", [])
        )
        if not report.get("exclusions"):
            lines.append("- None established.")
        lines.extend(["", "## Evidence references", ""])
        for item in report.get("evidence_refs", []):
            lines.append(f"- `{item['evidence_id']}` type=`{item['evidence_type']}` run=`{item['run_id']}` source=`{item['source']}` ref=`{item['source_ref']}` status=`{item['status']}`")
        if not report.get("evidence_refs"):
            lines.append("- None recorded.")
        lines.extend(["", "## Evidence run IDs", ""])
        lines.extend(f"- `{item}`" for item in report.get("evidence_run_ids", []))
        if not report.get("evidence_run_ids"):
            lines.append("- None recorded.")
        lines.extend(["", "## Recommendations", ""])
        lines.extend(f"- {item}" for item in report.get("recommendations", []))
        lines.extend(["", "## Next actions", ""])
        lines.extend(f"- {item}" for item in report.get("next_actions", []))
        return "\n".join(lines) + "\n"

    def _write_markdown(self, session_id: str, report_id: str, content: str) -> str:
        safe_session = _safe_segment(session_id, "session")
        safe_report = _safe_segment(report_id, "report")
        root, real_root = _prepare_safe_root(REPORT_ROOT)
        directory = root / safe_session
        _validate_confined_path(directory, root, real_root)
        directory.mkdir(parents=True, exist_ok=True)
        _validate_confined_path(directory, root, real_root, allow_missing=False)
        path = directory / f"{safe_report}.md"
        _validate_confined_path(path, root, real_root)
        temporary = None
        try:
            with tempfile.NamedTemporaryFile("w", encoding="utf-8", newline="\n", dir=directory, prefix=f".{safe_report}.", suffix=".tmp", delete=False) as handle:
                temporary = Path(handle.name)
                handle.write(content)
                handle.flush()
                os.fsync(handle.fileno())
            _confined_replace(temporary, path, root, real_root)
        except Exception as exc:
            cleanup_error = None
            if temporary:
                try:
                    _confined_unlink(temporary, root, real_root)
                except Exception as cleanup_exc:
                    cleanup_error = cleanup_exc
            if cleanup_error is not None:
                raise ReportGenerationError("report path cleanup failed") from cleanup_error
            raise ReportGenerationError("report generation failed") from exc
        return self._public_report_path(path)

    @staticmethod
    def _public_report_path(path: Path) -> str:
        try:
            return path.relative_to(PROJECT_ROOT).as_posix()
        except ValueError:
            return path.as_posix()

    def _expected_report_path(self, session_id: str, report_id: str) -> str:
        safe_session = _safe_segment(session_id, "session")
        safe_report = _safe_segment(report_id, "report")
        try:
            root, real_root = _prepare_safe_root(REPORT_ROOT)
            path = root / safe_session / f"{safe_report}.md"
            _validate_confined_path(path, root, real_root)
        except ReportGenerationError as exc:
            raise ReportDataCorruptError("report data is corrupt") from exc
        return self._public_report_path(path)

    def _finish_success(self, allocation: dict[str, Any], report: dict[str, Any], config: dict[str, Any] | None, user_id: int) -> None:
        finished_at = _now()
        report["report_finished_at"] = finished_at
        validated = _validate_report_projection(
            report,
            expected_report_id=allocation["report_id"],
            expected_session_id=allocation["session_id"],
            expected_report_path=report.get("report_path"),
        )
        report.clear()
        report.update(validated)
        report_json = _json(validated)
        refs_json = _json(validated.get("evidence_refs", []))
        model_config_id = None
        if config and config.get("id") is not None:
            try:
                config_id = int(config["id"])
                if self.database.fetch_one(
                    "SELECT id FROM model_configs WHERE id = ? AND user_id = ?",
                    (config_id, user_id),
                ):
                    model_config_id = config_id
            except (TypeError, ValueError):
                model_config_id = None
        with self.database.connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            cursor = connection.execute(
                """UPDATE diagnosis_reports
                   SET status = 'generated', report_json = ?, report_path = ?, evidence_refs_json = ?,
                       model_config_id = ?, prompt_revision = ?, finished_at = ?, error_message = NULL
                   WHERE id = ? AND session_id = ? AND status = 'generating'""",
                (report_json, report.get("report_path"), refs_json, model_config_id, PROMPT_REVISION, finished_at, allocation["report_id"], allocation["session_id"]),
            )
            if cursor.rowcount != 1:
                raise ReportGenerationError("report state update failed")
            cursor = connection.execute(
                "UPDATE agent_sessions SET latest_report_id = ?, updated_at = ? WHERE id = ?",
                (allocation["report_id"], finished_at, allocation["session_id"]),
            )
            if cursor.rowcount != 1:
                raise ReportGenerationError("report state update failed")

    def _compensate_failed(
        self,
        allocation: dict[str, Any],
        user_id: int,
        report_path: str | None,
        error_message: str,
        *,
        eligible_statuses: tuple[str, ...],
        append_event: bool,
    ) -> None:
        failures = []
        if report_path:
            try:
                self._delete_report_file(report_path)
            except Exception as exc:
                failures.append(exc)
        persisted_error = error_message + ("; repair required" if failures and "repair" not in error_message.casefold() else "")
        try:
            self._finish_failed(
                allocation,
                user_id,
                persisted_error,
                eligible_statuses=eligible_statuses,
                append_event=append_event,
            )
        except Exception as exc:
            failures.append(exc)
        if failures:
            raise ReportGenerationError("report state repair failed") from failures[0]

    def _delete_report_file(self, report_path: str) -> None:
        root, real_root = _prepare_safe_root(REPORT_ROOT)
        path = _validate_confined_path(_lexical_path(report_path), root, real_root, allow_missing=True)
        _confined_unlink(path, root, real_root)

    def _finish_failed(
        self,
        allocation: dict[str, Any],
        user_id: int,
        error_message: str,
        *,
        eligible_statuses: tuple[str, ...],
        append_event: bool,
    ) -> None:
        finished_at = _now()
        placeholders = ", ".join("?" for _ in eligible_statuses)
        with self.database.connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            cursor = connection.execute(
                f"""UPDATE diagnosis_reports
                    SET status = 'failed', report_json = NULL, report_path = NULL,
                        evidence_refs_json = '[]', model_config_id = NULL,
                        error_message = ?, finished_at = ?, prompt_revision = ?
                    WHERE id = ? AND session_id = ? AND status IN ({placeholders})""",
                (error_message, finished_at, PROMPT_REVISION, allocation["report_id"], allocation["session_id"], *eligible_statuses),
            )
            if cursor.rowcount != 1:
                raise ReportGenerationError("report state repair failed")
            cursor = connection.execute(
                "UPDATE agent_sessions SET latest_report_id = ?, updated_at = ? WHERE id = ?",
                (allocation["report_id"], finished_at, allocation["session_id"]),
            )
            if cursor.rowcount != 1:
                raise ReportGenerationError("report state repair failed")
        if append_event:
            try:
                self._append_report_event(
                    {
                        **allocation,
                        "status": "failed",
                        "generation_mode": "failed",
                        "evidence_ids": [],
                        "evidence_run_ids": [],
                    },
                    user_id,
                )
            except Exception as exc:
                self._mark_repair_needed(allocation, "report event append failed; repair required")
                raise ReportGenerationError("report state repair failed") from exc

    def _mark_repair_needed(self, allocation: dict[str, Any], message: str) -> None:
        with self.database.connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            cursor = connection.execute(
                "UPDATE diagnosis_reports SET error_message = ? WHERE id = ? AND session_id = ? AND status = 'failed'",
                (message, allocation["report_id"], allocation["session_id"]),
            )
            if cursor.rowcount != 1:
                raise ReportGenerationError("report state repair failed")

    def _append_report_event(self, report: dict[str, Any], user_id: int) -> None:
        self.session_store.append_event(
            report["session_id"],
            AgentEvent(
                "report",
                {
                    "report_id": report["report_id"],
                    "version": report["version"],
                    "status": report.get("status"),
                    "generation_mode": report.get("generation_mode"),
                    "evidence_ids": list(report.get("evidence_ids", []))[:200],
                    "evidence_run_ids": list(report.get("evidence_run_ids", []))[:200],
                },
                session_id=report["session_id"],
                status=report.get("status") or "completed",
            ),
            user_id=user_id,
        )

    def _row_to_report(self, row: dict[str, Any], raise_corrupt: bool) -> dict[str, Any]:
        try:
            report_id = row.get("id")
            session_id = row.get("session_id")
            status = row.get("status")
            raw_report = row.get("report_json")
            raw_refs = row.get("evidence_refs_json") or "[]"
            evidence_refs = _validate_evidence_refs(json.loads(raw_refs))
            if status == "generated":
                report_json = json.loads(raw_report) if raw_report else None
                expected_path = self._expected_report_path(session_id, report_id)
                report_json = _validate_report_projection(
                    report_json,
                    expected_report_id=report_id,
                    expected_session_id=session_id,
                    expected_report_path=expected_path,
                )
                if evidence_refs != report_json["evidence_refs"]:
                    raise ReportDataCorruptError("report data is corrupt")
                report_path = row.get("report_path")
                if report_path != expected_path:
                    raise ReportDataCorruptError("report data is corrupt")
                if type(row.get("version")) is not int or row["version"] < 1:
                    raise ReportDataCorruptError("report data is corrupt")
                return {
                    "report_id": report_id,
                    "session_id": session_id,
                    "version": row["version"],
                    "status": "generated",
                    "report_json": report_json,
                    "report_path": expected_path,
                    "evidence_refs": evidence_refs,
                    "model_config_id": row.get("model_config_id"),
                    "prompt_revision": PROMPT_REVISION,
                    "error_message": None,
                    "created_at": row.get("created_at"),
                    "finished_at": row.get("finished_at"),
                    "generation_mode": report_json["generation_mode"],
                    "corrupt": False,
                }
            if status not in {"generating", "failed"}:
                raise ReportDataCorruptError("report data is corrupt")
            if raw_report not in (None, "", "null"):
                raise ReportDataCorruptError("report data is corrupt")
            if row.get("report_path") not in (None, ""):
                raise ReportDataCorruptError("report data is corrupt")
            if type(row.get("version")) is not int or row["version"] < 1:
                raise ReportDataCorruptError("report data is corrupt")
            return {
                "report_id": report_id,
                "session_id": session_id,
                "version": row["version"],
                "status": status,
                "report_json": None,
                "report_path": None,
                "evidence_refs": evidence_refs,
                "model_config_id": row.get("model_config_id"),
                "prompt_revision": row.get("prompt_revision") or PROMPT_REVISION,
                "error_message": "report generation failed" if status == "failed" else None,
                "created_at": row.get("created_at"),
                "finished_at": row.get("finished_at"),
                "generation_mode": None,
                "corrupt": False,
            }
        except (TypeError, ValueError, json.JSONDecodeError, KeyError, ReportDataCorruptError) as exc:
            raise ReportDataCorruptError("report data is corrupt") from exc

    @staticmethod
    def _corrupt_projection(row: dict[str, Any]) -> dict[str, Any]:
        return {
            "report_id": row.get("id"),
            "session_id": row.get("session_id"),
            "version": int(row.get("version") or 0),
            "status": "corrupt",
            "report_json": None,
            "report_path": None,
            "evidence_refs": [],
            "model_config_id": None,
            "prompt_revision": None,
            "error_message": "report data is corrupt",
            "created_at": row.get("created_at"),
            "finished_at": row.get("finished_at"),
            "generation_mode": None,
            "corrupt": True,
        }
