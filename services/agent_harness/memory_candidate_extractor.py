"""File-backed service memory candidates with review-only semantics."""

from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from .contracts import MemoryCandidate
from .report_writer import _contains_unsafe_model_text


PROJECT_ROOT = Path(__file__).resolve().parents[2]
MEMORY_ROOT = PROJECT_ROOT / "data" / "memory" / "services"
_WINDOWS_RESERVED_NAMES = {
    "con",
    "prn",
    "aux",
    "nul",
    *(f"com{index}" for index in range(1, 10)),
    *(f"lpt{index}" for index in range(1, 10)),
}
_CANDIDATE_REF_KEYS = {
    "evidence_id",
    "evidence_type",
    "run_id",
    "artifact_id",
    "external_ref",
    "source",
    "source_ref",
    "status",
}
_UNSAFE_TEXT_MARKERS = {
    "stdout",
    "stderr",
    "prompt",
    "secret",
    "password",
    "authorization",
    "api_key",
    "reasoning",
    "token",
}


class MemoryCandidateError(ValueError):
    """The report cannot become a stable service memory candidate."""


def _safe_segment(value: Any, fallback: str) -> str:
    text = re.sub(r"[^A-Za-z0-9._-]+", "-", str(value or "").strip()).strip(".-_")
    text = text[:96] or fallback
    basename = text.rstrip(" .").split(".", 1)[0].casefold()
    if basename in _WINDOWS_RESERVED_NAMES:
        digest = hashlib.sha256(text.encode("utf-8")).hexdigest()[:10]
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
            raise MemoryCandidateError("memory path is not safe")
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
        raise MemoryCandidateError("memory path is not safe")
    lexical_root.mkdir(parents=True, exist_ok=True)
    _assert_no_reparse_ancestors(lexical_root)
    if not lexical_root.is_dir() or _is_reparse_point(lexical_root):
        raise MemoryCandidateError("memory path is not safe")
    real_root = Path(os.path.realpath(lexical_root))
    if not _path_is_within(real_root, lexical_root) or not _path_is_within(lexical_root, real_root):
        raise MemoryCandidateError("memory path is not safe")
    return lexical_root, real_root


def _prepare_lock_root(configured_root: Any) -> tuple[Path, Path]:
    memory_root = _lexical_path(configured_root)
    lock_root = memory_root.parent.parent
    _assert_no_reparse_ancestors(lock_root)
    if not os.path.lexists(lock_root) or not lock_root.is_dir() or _is_reparse_point(lock_root):
        raise MemoryCandidateError("memory path is not safe")
    real_root = Path(os.path.realpath(lock_root))
    if not _path_is_within(real_root, lock_root) or not _path_is_within(lock_root, real_root):
        raise MemoryCandidateError("memory path is not safe")
    return lock_root, real_root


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
        raise MemoryCandidateError("memory path is not safe")
    _assert_no_reparse_ancestors(lexical_path)
    if os.path.lexists(lexical_path) and reject_final_reparse and _is_reparse_point(lexical_path):
        raise MemoryCandidateError("memory path is not safe")
    if not allow_missing and not os.path.lexists(lexical_path):
        raise MemoryCandidateError("memory path is not safe")
    real_path = Path(os.path.realpath(lexical_path))
    if not _path_is_within(real_path, real_root):
        raise MemoryCandidateError("memory path is not safe")
    if Path(os.path.realpath(lexical_root)) != real_root or _is_reparse_point(lexical_root):
        raise MemoryCandidateError("memory path is not safe")
    return lexical_path


def _confined_replace(source: Path, destination: Path, lexical_root: Path, real_root: Path) -> None:
    _validate_confined_path(source, lexical_root, real_root, allow_missing=False)
    _validate_confined_path(destination, lexical_root, real_root)
    os.replace(source, destination)
    _validate_confined_path(destination, lexical_root, real_root, allow_missing=False)


def _confined_unlink(path: Path, lexical_root: Path, real_root: Path) -> None:
    _validate_confined_path(path, lexical_root, real_root)
    if os.path.lexists(path):
        if _is_reparse_point(path):
            raise MemoryCandidateError("memory path is not safe")
        path.unlink()


def _text(value: Any, limit: int) -> str:
    return " ".join(str(value or "").split())[:limit]


def _safe_text(value: Any, limit: int, *, required: bool = False) -> str:
    if not isinstance(value, str) or len(value) > limit:
        raise MemoryCandidateError("report text is unsafe")
    text = _text(value, limit)
    if required and not text:
        raise MemoryCandidateError("report text is unsafe")
    if not text:
        return ""
    lowered = text.casefold()
    if any(marker in lowered for marker in _UNSAFE_TEXT_MARKERS) or _contains_unsafe_model_text(text):
        raise MemoryCandidateError("report text is unsafe")
    return text


def _unique(values: Any, limit: int = 200) -> list[str]:
    if not isinstance(values, (list, tuple, set)):
        return []
    result = []
    for value in values:
        text = str(value or "").strip()
        if text and text.casefold() not in {"unknown", "none", "null", "n/a"} and text not in result:
            result.append(text[:500])
    return result[:limit]


class MemoryCandidateExtractor:
    _thread_lock = threading.RLock()

    def __init__(self, memory_root=None, report_writer=None):
        root = Path(memory_root or MEMORY_ROOT)
        root = root if root.name.casefold() == "services" else root / "services"
        self.memory_root = _lexical_path(root)
        self.report_writer = report_writer

    def extract(self, report: dict[str, Any]) -> list[MemoryCandidate]:
        try:
            payload = self._validated_payload(report)
            return self._extract_payload(payload)
        except MemoryCandidateError:
            return []

    def _validated_payload(self, report: dict[str, Any], user_id: int | None = None) -> dict[str, Any]:
        if self.report_writer is not None and user_id is not None:
            payload = self._owner_payload(report, user_id)
        else:
            if self.report_writer is None and isinstance(report, dict) and isinstance(report.get("report_json"), dict):
                raise MemoryCandidateError("server-validated report is required")
            payload = self._payload(report)
        return self._validate_basic_projection(payload)

    def _owner_payload(self, report: dict[str, Any], user_id: int) -> dict[str, Any]:
        supplied = self._payload(report)
        report_id = supplied.get("report_id")
        if not isinstance(report_id, str) or not report_id.strip():
            raise MemoryCandidateError("report identity is invalid")
        try:
            authoritative = self.report_writer.get_report(report_id, user_id)
        except Exception as exc:
            raise MemoryCandidateError("report is not owner-visible") from exc
        if authoritative.get("status") != "generated" or authoritative.get("report_id") != report_id:
            raise MemoryCandidateError("report is not generated")
        payload = authoritative.get("report_json")
        if not isinstance(payload, dict) or supplied != payload:
            raise MemoryCandidateError("report is not server validated")
        try:
            from .report_writer import _validate_report_projection

            payload = _validate_report_projection(
                payload,
                expected_report_id=authoritative.get("report_id"),
                expected_session_id=authoritative.get("session_id"),
                expected_report_path=authoritative.get("report_path"),
            )
        except Exception as exc:
            raise MemoryCandidateError("report is not server validated") from exc
        loader = getattr(self.report_writer, "context_loader", None)
        if loader is None or not hasattr(loader, "load"):
            raise MemoryCandidateError("authoritative report context is unavailable")
        try:
            context = loader.load(authoritative["session_id"], user_id)
        except Exception as exc:
            raise MemoryCandidateError("authoritative report context is unavailable") from exc
        expected_refs = self._context_evidence_refs(context)
        expected_ids = [item["evidence_id"] for item in expected_refs]
        expected_runs = list(dict.fromkeys(item["run_id"] for item in expected_refs if item["run_id"]))
        if (
            context.plan.plan_id != payload.get("plan_id")
            or context.plan.scope_key != payload.get("scope_key")
            or payload.get("evidence_refs") != expected_refs
            or payload.get("evidence_ids") != expected_ids
            or payload.get("evidence_run_ids") != expected_runs
        ):
            raise MemoryCandidateError("report evidence is not authoritative")
        return payload

    @staticmethod
    def _context_evidence_refs(context) -> list[dict[str, str]]:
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

    @classmethod
    def _validate_basic_projection(cls, payload: Any) -> dict[str, Any]:
        if not isinstance(payload, dict) or payload.get("status") != "generated":
            raise MemoryCandidateError("report cannot create a service memory candidate")
        report_id = payload.get("report_id")
        session_id = payload.get("session_id")
        if not isinstance(report_id, str) or not report_id.strip() or not isinstance(session_id, str) or not session_id.strip():
            raise MemoryCandidateError("report identity is invalid")
        scope = payload.get("scope")
        if not isinstance(scope, dict) or scope.get("scope_type") != "service":
            raise MemoryCandidateError("report scope is not service-scoped")
        for key in ("cluster_name", "namespace", "service_name"):
            if not isinstance(scope.get(key), str) or not scope[key].strip():
                raise MemoryCandidateError("report scope is invalid")

        refs = payload.get("evidence_refs")
        if not isinstance(refs, list) or len(refs) > 200:
            raise MemoryCandidateError("report evidence is invalid")
        normalized_refs = []
        seen_ids = set()
        for item in refs:
            if not isinstance(item, dict) or set(item) != _CANDIDATE_REF_KEYS:
                raise MemoryCandidateError("report evidence is invalid")
            normalized = {}
            for key in _CANDIDATE_REF_KEYS:
                value = item.get(key)
                if not isinstance(value, str) or len(value) > 500:
                    raise MemoryCandidateError("report evidence is invalid")
                normalized[key] = value
            if not normalized["evidence_id"] or normalized["evidence_id"] in seen_ids:
                raise MemoryCandidateError("report evidence is invalid")
            if not normalized["evidence_type"] or not normalized["source"] or not normalized["source_ref"]:
                raise MemoryCandidateError("report evidence is invalid")
            seen_ids.add(normalized["evidence_id"])
            normalized_refs.append(normalized)
        expected_ids = [item["evidence_id"] for item in normalized_refs]
        expected_runs = list(dict.fromkeys(item["run_id"] for item in normalized_refs if item["run_id"]))
        if payload.get("evidence_ids") != expected_ids or payload.get("evidence_run_ids") != expected_runs:
            raise MemoryCandidateError("report evidence is not exact")

        facts = payload.get("facts")
        if not isinstance(facts, list):
            raise MemoryCandidateError("report facts are invalid")
        evidence_id_set = set(expected_ids)
        for item in facts:
            if not isinstance(item, dict) or not set(item).issubset(
                {"kind", "text", "evidence_ids", "supporting_evidence_ids", "contradicting_evidence_ids", "confidence", "hypothesis_id"}
            ):
                raise MemoryCandidateError("report facts are invalid")
            if item.get("kind") != "fact":
                raise MemoryCandidateError("report facts are invalid")
            cls._safe_copy_text(item.get("text"), 1000, required=True)
            for key in ("evidence_ids", "supporting_evidence_ids", "contradicting_evidence_ids"):
                if key in item:
                    cls._exact_ids(item[key], evidence_id_set, allow_empty=key != "evidence_ids")

        for key in ("inferences", "recommendations", "next_actions"):
            values = payload.get(key)
            if not isinstance(values, list) or len(values) > 50:
                raise MemoryCandidateError("report narrative is invalid")
            for value in values:
                cls._safe_copy_text(value, 600, required=True)
        for key in ("root_causes", "exclusions"):
            statements = payload.get(key)
            if statements is None:
                continue
            if not isinstance(statements, list) or len(statements) > 50:
                raise MemoryCandidateError("report evidence authority is invalid")
            for item in statements:
                if not isinstance(item, dict) or not set(item).issubset(
                    {"kind", "text", "evidence_ids", "supporting_evidence_ids", "contradicting_evidence_ids", "confidence", "hypothesis_id"}
                ):
                    raise MemoryCandidateError("report evidence authority is invalid")
                if item.get("kind") != "inference":
                    raise MemoryCandidateError("report evidence authority is invalid")
                cls._safe_copy_text(item.get("text"), 1000, required=True)
                cls._exact_ids(item.get("evidence_ids"), evidence_id_set, allow_empty=False)
                for id_key in ("supporting_evidence_ids", "contradicting_evidence_ids"):
                    if id_key in item:
                        cls._exact_ids(item[id_key], evidence_id_set)
                confidence = item.get("confidence", 0)
                if type(confidence) is not int or not 0 <= confidence <= 100:
                    raise MemoryCandidateError("report evidence authority is invalid")
                if "hypothesis_id" in item:
                    cls._safe_copy_text(item["hypothesis_id"], 300)
        missing_evidence = payload.get("missing_evidence")
        if missing_evidence is not None:
            if not isinstance(missing_evidence, list) or len(missing_evidence) > 20:
                raise MemoryCandidateError("report missing evidence is invalid")
            seen_missing = set()
            for item in missing_evidence:
                if not isinstance(item, dict) or set(item) != {"evidence_type", "reason"}:
                    raise MemoryCandidateError("report missing evidence is invalid")
                evidence_type = cls._safe_copy_text(item.get("evidence_type"), 120, required=True)
                cls._safe_copy_text(item.get("reason"), 300, required=True)
                if evidence_type in seen_missing:
                    raise MemoryCandidateError("report missing evidence is invalid")
                seen_missing.add(evidence_type)
        unresolved = payload.get("unresolved_items")
        if not isinstance(unresolved, list) or len(unresolved) > 50:
            raise MemoryCandidateError("report unresolved items are invalid")
        for item in unresolved:
            if not isinstance(item, dict) or not set(item).issubset({"code", "hypothesis_id", "required_evidence", "evidence_ids", "field"}):
                raise MemoryCandidateError("report unresolved items are invalid")
            for key, value in item.items():
                if key == "evidence_ids":
                    cls._exact_ids(value, evidence_id_set)
                elif key == "required_evidence":
                    if not isinstance(value, list) or any(not isinstance(entry, str) for entry in value):
                        raise MemoryCandidateError("report unresolved items are invalid")
                    for entry in value:
                        cls._safe_copy_text(entry, 300, required=True)
                else:
                    cls._safe_copy_text(value, 300, required=True)

        cls._safe_copy_text(payload.get("summary"), 1200, required=True)
        cls._safe_copy_text(payload.get("root_cause") or payload.get("summary"), 1200, required=True)
        confidence = payload.get("confidence")
        if type(confidence) is not int or not 0 <= confidence <= 100:
            raise MemoryCandidateError("report confidence is invalid")
        tags = payload.get("tags", ["agent-report", "service"])
        if not isinstance(tags, list) or len(tags) > 20:
            raise MemoryCandidateError("report tags are invalid")
        for tag in tags:
            cls._safe_copy_text(tag, 120, required=True)
        if isinstance(payload.get("evidence_case_ids_json"), list):
            cls._case_ids(payload.get("evidence_case_ids_json"))
        return dict(payload)

    @staticmethod
    def _exact_ids(value: Any, allowed: set[str], *, allow_empty: bool = True) -> list[str]:
        if not isinstance(value, list) or (not allow_empty and not value) or len(value) > 200:
            raise MemoryCandidateError("report evidence IDs are invalid")
        if any(not isinstance(item, str) or not item.strip() for item in value):
            raise MemoryCandidateError("report evidence IDs are invalid")
        result = [item.strip() for item in value]
        if len(set(result)) != len(result) or not set(result).issubset(allowed):
            raise MemoryCandidateError("report evidence IDs are invalid")
        return result

    @staticmethod
    def _case_ids(value: Any) -> list[str]:
        if not isinstance(value, list) or any(type(item) not in {int, str} for item in value):
            raise MemoryCandidateError("report case IDs are invalid")
        result = []
        for item in value:
            text = str(item).strip()
            if not text.isdigit() or int(text) < 1 or text in result:
                raise MemoryCandidateError("report case IDs are invalid")
            result.append(text)
        return result

    @staticmethod
    def _safe_copy_text(value: Any, limit: int, *, required: bool = False) -> str:
        if not isinstance(value, str) or len(value) > limit:
            raise MemoryCandidateError("report text is unsafe")
        text = _text(value, limit)
        if required and not text:
            raise MemoryCandidateError("report text is unsafe")
        if text and (any(marker in text.casefold() for marker in _UNSAFE_TEXT_MARKERS) or _contains_unsafe_model_text(text)):
            raise MemoryCandidateError("report text is unsafe")
        return text

    def _extract_payload(self, payload: dict[str, Any]) -> list[MemoryCandidate]:
        if str(payload.get("status") or "") != "generated":
            return []
        scope = payload.get("scope") if isinstance(payload.get("scope"), dict) else {}
        if (
            scope.get("scope_type") != "service"
            or not str(scope.get("cluster_name") or "").strip()
            or not str(scope.get("namespace") or "").strip()
            or not str(scope.get("service_name") or "").strip()
        ):
            return []
        facts = payload.get("facts")
        unresolved = payload.get("unresolved_items")
        if not isinstance(facts, list) or not facts:
            return []
        evidence_refs = payload.get("evidence_refs")
        if not isinstance(evidence_refs, list):
            return []
        evidence_ids = list(payload.get("evidence_ids") or [])
        run_ids = list(payload.get("evidence_run_ids") or [])
        if not evidence_ids or not run_ids:
            return []
        report_id = _text(payload.get("report_id"), 200)
        session_id = _text(payload.get("session_id"), 200)
        if not report_id or not session_id:
            return []
        structured_root_causes = payload.get("root_causes")
        if isinstance(structured_root_causes, list):
            if not structured_root_causes:
                return []
            root_cause = "; ".join(
                self._safe_copy_text(item.get("text"), 1000, required=True)
                for item in structured_root_causes[:6]
            )[:1000]
        else:
            root_cause = self._safe_copy_text(payload.get("root_cause") or payload.get("summary"), 1000, required=True)
        recommendations = payload.get("recommendations") if isinstance(payload.get("recommendations"), list) else []
        recommendations = [self._safe_copy_text(item, 350, required=True) for item in recommendations]
        content_lines = [f"Root cause: {root_cause}"]
        if recommendations:
            content_lines.append("Recommendations: " + "; ".join(recommendations[:6]))
        if isinstance(unresolved, list) and unresolved:
            unresolved_codes = [
                self._safe_copy_text(item.get("code"), 120, required=True)
                for item in unresolved
                if isinstance(item, dict) and item.get("code")
            ]
            content_lines.append("Unresolved: " + ", ".join(dict.fromkeys(unresolved_codes)))
        missing_evidence = payload.get("missing_evidence")
        if isinstance(missing_evidence, list) and missing_evidence:
            missing_types = [
                self._safe_copy_text(item.get("evidence_type"), 120, required=True)
                for item in missing_evidence
                if isinstance(item, dict)
            ]
            content_lines.append("Missing evidence: " + ", ".join(dict.fromkeys(missing_types)))
        content_lines.append("This candidate is grounded in the persisted evidence references listed below.")
        content = "\n".join(content_lines)[:2200]
        normalized_content = " ".join(content.split())
        scope_key = _text(payload.get("scope_key"), 300) or ":".join(
            ["service", str(scope.get("cluster_name")), str(scope.get("namespace")), str(scope.get("service_name"))]
        )
        candidate_id = "mc-" + hashlib.sha256(f"{scope_key}|{report_id}|{normalized_content}".encode("utf-8")).hexdigest()[:24]
        confidence = payload.get("confidence", 0)
        confidence = int(confidence) if type(confidence) is int else 0
        confidence = max(0, min(100, confidence))
        tags = [_text(item, 120) for item in payload.get("tags", []) if isinstance(item, str) and _text(item, 120)] or ["agent-report", "service"]
        evidence_case_ids = self._case_ids(payload.get("evidence_case_ids_json", [])) if "evidence_case_ids_json" in payload else []
        candidate = MemoryCandidate(
            memory_type="diagnosis",
            title=self._safe_copy_text(payload.get("summary") or root_cause, 180, required=True),
            content=content,
            confidence=confidence,
            evidence_run_ids=list(run_ids),
            candidate_id=candidate_id,
            status="pending_review",
            source_report_id=report_id,
            session_id=session_id,
            evidence_ids=list(evidence_ids),
            evidence_run_ids_json=list(run_ids),
            evidence_case_ids_json=list(evidence_case_ids),
            tags=tags,
        )
        return [candidate]

    def append(self, report: dict[str, Any], user_id: int, evidence_case_ids: list[int] | None = None) -> dict[str, Any]:
        payload = self._validated_payload(report, user_id)
        candidates = self._extract_payload(payload)
        if not candidates:
            raise MemoryCandidateError("report cannot create a service memory candidate")
        if evidence_case_ids is not None:
            normalized_case_ids = self._case_ids(evidence_case_ids)
            for candidate in candidates:
                candidate.evidence_case_ids_json = normalized_case_ids
        candidate = candidates[0]
        scope = payload.get("scope") or {}
        lock_root, lock_real_root = _prepare_lock_root(self.memory_root)
        lock_path = lock_root / ".memory-services.lock"
        with self._file_lock(lock_path, lock_root, lock_real_root):
            root, real_root = _prepare_safe_root(self.memory_root)
            directory = root / _safe_segment(scope.get("cluster_name"), "cluster") / _safe_segment(scope.get("namespace"), "namespace") / _safe_segment(scope.get("service_name"), "service")
            _validate_confined_path(directory, root, real_root)
            directory.mkdir(parents=True, exist_ok=True)
            _validate_confined_path(directory, root, real_root, allow_missing=False)
            path = directory / "CANDIDATES.md"
            _validate_confined_path(path, root, real_root)
            if os.path.lexists(path):
                _validate_confined_path(path, root, real_root, allow_missing=False)
                existing = path.read_text(encoding="utf-8")
            else:
                existing = ""
            marker = f"- candidate_id: {candidate.candidate_id}"
            if marker not in existing:
                if not existing:
                    existing = "# 候选记忆\n\n> 仅追加，需人工审核后再合入长期记忆。\n"
                entry = self._entry(candidate)
                self._atomic_replace(path, existing.rstrip() + "\n\n" + entry + "\n", root, real_root)
                appended = True
            else:
                appended = False
            # Machine-readable index consumed by list_candidates/promote_candidate.
            json_path = directory / "candidates.json"
            _validate_confined_path(json_path, root, real_root)
            stored: Any = {}
            if os.path.lexists(json_path):
                _validate_confined_path(json_path, root, real_root, allow_missing=False)
                try:
                    stored = json.loads(json_path.read_text(encoding="utf-8"))
                except (ValueError, OSError):
                    stored = {}
            stored_items = stored.get("candidates") if isinstance(stored, dict) else None
            if not isinstance(stored_items, list):
                stored_items = []
            if not any(
                isinstance(item, dict) and item.get("candidate_id") == candidate.candidate_id
                for item in stored_items
            ):
                record = candidate.to_dict()
                record["scope"] = {
                    "cluster_name": str(scope.get("cluster_name") or ""),
                    "namespace": str(scope.get("namespace") or ""),
                    "service_name": str(scope.get("service_name") or ""),
                }
                stored_items.append(record)
                self._atomic_replace(
                    json_path,
                    json.dumps({"candidates": stored_items}, ensure_ascii=False, indent=2),
                    root,
                    real_root,
                )
        try:
            public_path = path.relative_to(PROJECT_ROOT).as_posix()
        except ValueError:
            public_path = path.relative_to(root).as_posix()
        return {
            "path": public_path,
            "candidate_ids": [candidate.candidate_id],
            "candidates": [candidate.to_dict()],
            "appended": appended,
        }

    @staticmethod
    def _payload(report: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(report, dict):
            return {}
        nested = report.get("report_json")
        return dict(nested) if isinstance(nested, dict) else dict(report)

    @staticmethod
    def _entry(candidate: MemoryCandidate) -> str:
        lines = [
            f"## {candidate.title}",
            "",
            f"- candidate_id: {candidate.candidate_id}",
            f"- status: {candidate.status}",
            f"- source_report_id: {candidate.source_report_id}",
            f"- session_id: {candidate.session_id}",
            f"- evidence_ids: {json.dumps(candidate.evidence_ids, ensure_ascii=False)}",
            f"- evidence_run_ids_json: {json.dumps(candidate.evidence_run_ids_json, ensure_ascii=False)}",
            f"- evidence_case_ids_json: {json.dumps(candidate.evidence_case_ids_json, ensure_ascii=False)}",
            f"- confidence: {candidate.confidence}",
            f"- tags: {json.dumps(candidate.tags, ensure_ascii=False)}",
            "",
            "### 候选内容",
            "",
            candidate.content,
        ]
        return "\n".join(lines)

    @staticmethod
    def _atomic_replace(path: Path, content: str, lexical_root: Path, real_root: Path) -> None:
        temporary = None
        try:
            with tempfile.NamedTemporaryFile("w", encoding="utf-8", newline="\n", dir=path.parent, prefix=".candidates.", suffix=".tmp", delete=False) as handle:
                temporary = Path(handle.name)
                handle.write(content)
                handle.flush()
                os.fsync(handle.fileno())
            _confined_replace(temporary, path, lexical_root, real_root)
        except Exception as exc:
            cleanup_error = None
            if temporary:
                try:
                    _confined_unlink(temporary, lexical_root, real_root)
                except Exception as cleanup_exc:
                    cleanup_error = cleanup_exc
            if cleanup_error is not None:
                raise MemoryCandidateError("memory candidate cleanup failed") from cleanup_error
            raise MemoryCandidateError("memory candidate write failed") from exc

    @classmethod
    @contextmanager
    def _file_lock(cls, lock_path: Path, lexical_root: Path, real_root: Path):
        with cls._thread_lock:
            descriptor = None
            try:
                _validate_confined_path(lock_path, lexical_root, real_root)
                deadline = time.monotonic() + 10
                while descriptor is None:
                    try:
                        descriptor = os.open(str(lock_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                    except FileExistsError:
                        _validate_confined_path(lock_path, lexical_root, real_root, allow_missing=False)
                        if time.monotonic() >= deadline:
                            raise MemoryCandidateError("memory candidate lock unavailable")
                        time.sleep(0.01)
                os.write(descriptor, b"lock")
                yield
            finally:
                if descriptor is not None:
                    os.close(descriptor)
                    if os.path.lexists(lock_path):
                        _confined_unlink(lock_path, lexical_root, real_root)

    def list_candidates(
        self,
        *,
        cluster_name: str = "",
        namespace: str = "",
        service_name: str = "",
        status: str = "pending_review",
    ) -> list[dict[str, Any]]:
        """列出服务记忆候选（支持按 Scope 与状态过滤）。"""
        lexical_root, real_root = _prepare_safe_root(self.memory_root)
        results: list[dict[str, Any]] = []
        pattern = "candidates.json"
        for json_path in lexical_root.rglob(pattern):
            try:
                _validate_confined_path(json_path, lexical_root, real_root, allow_missing=False)
                raw = json.loads(json_path.read_text(encoding="utf-8"))
            except Exception:
                continue
            items = raw.get("candidates") if isinstance(raw, dict) else (raw if isinstance(raw, list) else [])
            for item in items or []:
                if not isinstance(item, dict):
                    continue
                if status and str(item.get("status") or "") != status:
                    continue
                scope = item.get("scope") if isinstance(item.get("scope"), dict) else {}
                if cluster_name and scope.get("cluster_name") != cluster_name:
                    continue
                if namespace and scope.get("namespace") != namespace:
                    continue
                if service_name and scope.get("service_name") != service_name:
                    continue
                results.append(item)
        return results

    def promote_candidate(
        self,
        candidate_id: str,
        *,
        target_doc: str = "MEMORY.md",
        reviewer: str = "",
        edited_content: str = "",
    ) -> dict[str, Any]:
        """人工审核后将 pending_review 候选晋升写入稳定 MEMORY.md 或 PLAYBOOKS.md。"""
        doc_name = "PLAYBOOKS.md" if str(target_doc).upper().startswith("PLAYBOOK") else "MEMORY.md"
        lexical_root, real_root = _prepare_safe_root(self.memory_root)
        lock_root, lock_real = _prepare_lock_root(self.memory_root)
        for json_path in lexical_root.rglob("candidates.json"):
            try:
                _validate_confined_path(json_path, lexical_root, real_root, allow_missing=False)
                raw = json.loads(json_path.read_text(encoding="utf-8"))
            except Exception:
                continue
            items = raw.get("candidates") if isinstance(raw, dict) else (raw if isinstance(raw, list) else [])
            target = next((c for c in (items or []) if isinstance(c, dict) and c.get("candidate_id") == candidate_id), None)
            if target is None:
                continue
            if str(target.get("status") or "") != "pending_review":
                raise MemoryCandidateError("memory candidate is not pending review")
            service_dir = json_path.parent
            lock_path = lock_root / f".promote-{_safe_segment(candidate_id, 'cand')}.lock"
            with self._file_lock(lock_path, lock_root, lock_real):
                content_text = edited_content.strip() if edited_content.strip() else str(target.get("content") or "")
                safe_text = _safe_text(content_text, 4000, required=True)
                doc_path = service_dir / doc_name
                _validate_confined_path(doc_path, lexical_root, real_root)
                existing = doc_path.read_text(encoding="utf-8") if doc_path.exists() else f"# {doc_name[:-3]}\n"
                entry = (
                    f"\n\n## [{target.get('title') or candidate_id}] ({target.get('symptom_type') or target.get('memory_type') or 'general'})\n"
                    f"- 来源报告: `{target.get('source_report_id') or ''}` | 审核人: `{reviewer or 'admin'}`\n\n"
                    f"{safe_text}\n"
                )
                self._atomic_replace(doc_path, existing.rstrip() + entry, lexical_root, real_root)
                target["status"] = "promoted"
                target["promoted_to"] = doc_name
                target["reviewed_by"] = reviewer or "admin"
                serialized = json.dumps(raw, ensure_ascii=False, indent=2)
                self._atomic_replace(json_path, serialized, lexical_root, real_root)
                return {"ok": True, "candidate_id": candidate_id, "promoted_to": doc_name}
        raise MemoryCandidateError("memory candidate not found")
