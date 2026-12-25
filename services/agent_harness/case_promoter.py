"""Promote generated reports into draft, cross-service diagnosis cases."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Any

from models.db import db

from .contracts import DiagnosisScope
from .report_context import stable_scope_snapshot
from .report_writer import ReportNotFoundError, ReportWriter


class CasePromotionError(ValueError):
    """The report cannot be promoted safely."""


class CasePromoter:
    def __init__(self, database=None, report_writer=None):
        self.database = database or db
        self.report_writer = report_writer or ReportWriter(database=self.database)

    def promote(self, report_id: str, user_id: int) -> dict[str, Any]:
        try:
            report = self.report_writer.get_report(report_id, user_id)
        except ReportNotFoundError:
            raise
        except Exception as exc:
            raise CasePromotionError("report cannot be promoted") from exc
        server_report_id = report.get("report_id")
        server_session_id = report.get("session_id")
        payload = report.get("report_json")
        if not isinstance(payload, dict) or server_report_id != report_id or payload.get("report_id") != server_report_id:
            raise CasePromotionError("report data is corrupt")
        if payload.get("session_id") != server_session_id:
            raise CasePromotionError("report data is corrupt")
        if str(payload.get("status") or report.get("status") or "") != "generated":
            raise CasePromotionError("only generated reports can be promoted")
        context = self._authoritative_context(server_session_id, user_id)
        evidence_refs = self._authoritative_evidence_refs(context)
        report_refs = payload.get("evidence_refs")
        evidence_ids = [item["evidence_id"] for item in evidence_refs]
        evidence_ids_by_run: dict[str, list[str]] = {}
        for evidence_ref in evidence_refs:
            run_id = evidence_ref["run_id"]
            if run_id and evidence_ref["evidence_id"] not in evidence_ids_by_run.setdefault(run_id, []):
                evidence_ids_by_run[run_id].append(evidence_ref["evidence_id"])
        run_ids = list(evidence_ids_by_run)
        expected_run_ids = list(payload.get("evidence_run_ids") or [])
        if not evidence_refs or not run_ids:
            raise CasePromotionError("promotion requires evidence IDs and real run IDs")
        if report_refs != evidence_refs or payload.get("evidence_ids") != evidence_ids or expected_run_ids != run_ids:
            raise CasePromotionError("report evidence is not authoritative")
        scope = stable_scope_snapshot(context.session.get("scope") or {})
        scope_type = str(scope.get("scope_type") or "")
        scope_key = DiagnosisScope.from_dict(scope).stable_key()
        symptoms = {
            "report_id": server_report_id,
            "session_id": server_session_id,
            "scope": scope,
            "evidence_ids": evidence_ids,
            "evidence_run_ids_json": run_ids,
            "evidence_case_ids_json": [],
        }
        title = self._text(payload.get("summary") or payload.get("root_cause") or "Diagnosis case", 200)
        root_cause = self._text(payload.get("root_cause") or payload.get("summary"), 2000)
        recommendations = payload.get("recommendations") if isinstance(payload.get("recommendations"), list) else []
        solution = "\n".join(self._text(item, 500) for item in recommendations if isinstance(item, str))[:3000]
        tags = self._tags(payload.get("tags"), scope)
        severity = str(payload.get("severity") or "medium").lower()
        if severity not in {"low", "medium", "high", "critical"}:
            severity = "medium"
        now = datetime.now(timezone.utc).isoformat()

        with self.database.connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            existing = connection.execute(
                """SELECT id, title, status, symptoms, root_cause, solution, severity, tags, created_at, updated_at
                   FROM diagnosis_cases WHERE created_by = ? AND source_report_id = ? LIMIT 1""",
                (user_id, server_report_id),
            ).fetchone()
            if existing:
                return self._result_from_row(existing, symptoms, created=False)
            cursor = connection.execute(
                """INSERT INTO diagnosis_cases
                   (title, description, symptoms, root_cause, solution, capability_id, tags, severity, status, match_count,
                    scope_type, scope_key, scope_json, source_session_id, source_report_id, evidence_run_ids_json, applicability,
                    created_by, created_at, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'draft', ?, ?, ?, ?, ?, ?, ?, 'scope_only', ?, ?, ?)""",
                (
                    title or "Diagnosis case",
                    self._text(payload.get("problem") or "Generated from an evidence-backed diagnosis report", 1500),
                    json.dumps(symptoms, ensure_ascii=False, sort_keys=True),
                    root_cause,
                    solution,
                    "",
                    json.dumps(tags, ensure_ascii=False),
                    severity,
                    len(run_ids),
                    scope_type,
                    scope_key,
                    json.dumps(scope, ensure_ascii=False, sort_keys=True),
                    server_session_id,
                    server_report_id,
                    json.dumps(run_ids, ensure_ascii=False),
                    user_id,
                    now,
                    now,
                ),
            )
            case_id = int(cursor.lastrowid)
            for run_id in run_ids:
                connection.execute(
                    """INSERT INTO case_matches
                       (case_id, session_id, report_id, match_score, match_reason_json, status, matched_at)
                       VALUES (?, ?, ?, ?, ?, 'matched', ?)""",
                    (
                        case_id,
                        server_session_id,
                        server_report_id,
                        max(0.0, min(1.0, float(payload.get("confidence") or 0) / 100.0)),
                        json.dumps(
                            {"run_id": run_id, "evidence_ids": evidence_ids_by_run[run_id]},
                            ensure_ascii=False,
                            sort_keys=True,
                        ),
                        now,
                    ),
                )
            row = connection.execute(
                "SELECT id, title, status, symptoms, root_cause, solution, severity, tags, created_at, updated_at FROM diagnosis_cases WHERE id = ?",
                (case_id,),
            ).fetchone()
            return self._result_from_row(row, symptoms, created=True)

    def _authoritative_context(self, session_id: str, user_id: int):
        loader = getattr(self.report_writer, "context_loader", None)
        if loader is None or not hasattr(loader, "load"):
            raise CasePromotionError("authoritative report context is unavailable")
        try:
            context = loader.load(session_id, user_id)
        except Exception as exc:
            raise CasePromotionError("authoritative report context is unavailable") from exc
        if context.session.get("id") != session_id or context.plan.session_id != session_id:
            raise CasePromotionError("authoritative report context is invalid")
        return context

    @staticmethod
    def _authoritative_evidence_refs(context) -> list[dict[str, str]]:
        refs = []
        for item in context.evidence:
            refs.append(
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
            )
        return refs

    @staticmethod
    def _unique_text(values: Any) -> list[str]:
        if not isinstance(values, (list, tuple, set)):
            return []
        result = []
        for value in values:
            text = str(value or "").strip()
            if text and text.casefold() not in {"unknown", "none", "null", "n/a"} and text not in result:
                result.append(text[:500])
        return result[:200]

    @staticmethod
    def _text(value: Any, limit: int) -> str:
        return " ".join(str(value or "").split())[:limit]

    @staticmethod
    def _stable_scope(scope: dict[str, Any]) -> dict[str, str]:
        fields = (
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
        )
        return {field: str(scope.get(field) or "") for field in fields if scope.get(field) not in (None, "")}

    def _tags(self, values: Any, scope: dict[str, Any]) -> list[str]:
        tags = self._unique_text(values)
        if not tags:
            tags = ["agent-report"]
            if scope.get("scope_type"):
                tags.append(str(scope["scope_type"])[:40])
        return tags[:12]

    @staticmethod
    def _result_from_row(row, symptoms: dict[str, Any], created: bool) -> dict[str, Any]:
        case_id = int(row["id"])
        return {
            "case_id": case_id,
            "diagnosis_case_id": case_id,
            "title": row["title"],
            "status": "draft",
            "report_id": symptoms["report_id"],
            "session_id": symptoms["session_id"],
            "evidence_ids": list(symptoms["evidence_ids"]),
            "evidence_run_ids_json": list(symptoms["evidence_run_ids_json"]),
            "evidence_case_ids_json": list(symptoms["evidence_case_ids_json"]),
            "created": created,
        }
