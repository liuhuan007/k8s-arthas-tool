"""Shared Evidence & Analysis Feedback Hub for Builtin and External MCP Agents.

Provides a single, sanitized, governance-enforced contract for:
1. Exporting a session's collected EvidenceBundle + CorrelationResult + Scope Memory.
2. Exporting ScopeContext (PROFILE / MEMORY / PLAYBOOKS / episodic cases).
3. Ingesting structured analysis feedback from external or builtin Agents,
   verifying cited evidence_ids, sanitizing text, and persisting to AgentSessionStore.
4. Dispatching non-blocking webhook notifications when proactive evidence is ready.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import threading
import urllib.request
from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Any, Mapping, Optional

from .contracts import (
    AgentEvent,
    DiagnosisScope,
    normalize_security_key,
    sanitize_model_analysis,
)
from .knowledge_context_loader import KnowledgeContextLoader
from .recovery_verification import recovery_snapshot
from .report_context import (
    ReportContextError,
    ReportContextLoader,
    stable_scope_snapshot,
    load_current_plan,
)
from .scope_resolver import runtime_target_matches_scope
from .session_store import AgentSessionStore, get_agent_session_store

log = logging.getLogger(__name__)

_ALLOWED_AGENT_SOURCES = frozenset({"builtin", "external_mcp", "frontend_llm"})
_FORBIDDEN_ACTION_KEYS = frozenset(
    {"command", "commands", "cmd", "shell", "script", "inline_script", "sql", "draft"}
)
_EVIDENCE_EVENT_TYPES = frozenset({"evidence", "failed", "error"})
_SUCCESS_STATUSES = frozenset({"success", "succeeded", "completed"})
_TERMINAL_STATUSES = _SUCCESS_STATUSES | frozenset({
    "failed", "error", "cancelled", "timeout", "partial", "unavailable",
})


def _aggregate_evidence_status(statuses: list[str]) -> str:
    """Keep degraded collection results explicit instead of wrapping them as success."""
    if statuses and all(status in _SUCCESS_STATUSES for status in statuses):
        return "success"
    successful = any(status in _SUCCESS_STATUSES for status in statuses)
    degraded = {status for status in statuses if status not in _SUCCESS_STATUSES}
    if successful:
        return "partial"
    if len(degraded) == 1:
        return next(iter(degraded))
    return "unavailable"


def _collected_evidence_items(events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Collect persisted evidence items session-wide (not plan-anchored).

    The hub serves cross-agent evidence export, so it must not depend on the
    versioned-report plan anchoring enforced by ``ReportContextLoader``.
    """
    items: list[dict[str, Any]] = []
    seen: set[str] = set()
    for event in events:
        event_type = str(event.get("type") or event.get("event_type") or "").strip().lower()
        if event_type not in _EVIDENCE_EVENT_TYPES:
            continue
        payload = event.get("payload")
        raw_items = payload.get("evidence_items") if isinstance(payload, Mapping) else None
        if not isinstance(raw_items, list):
            continue
        for raw in raw_items:
            if not isinstance(raw, Mapping):
                continue
            evidence_id = str(raw.get("evidence_id") or "").strip()
            if not evidence_id or evidence_id in seen:
                continue
            seen.add(evidence_id)
            items.append(dict(raw))
    return items


def _strip_sensitive_fields(value: Any) -> Any:
    if isinstance(value, dict):
        return {
            k: _strip_sensitive_fields(v)
            for k, v in value.items()
            if normalize_security_key(k) not in {"connection_id", "token", "secret", "password", "api_key"}
        }
    if isinstance(value, (list, tuple)):
        return [_strip_sensitive_fields(item) for item in value]
    return value


def _validate_suggested_actions(actions: Any) -> list[dict[str, Any]]:
    if not isinstance(actions, list):
        return []
    validated: list[dict[str, Any]] = []
    for item in actions[:10]:
        if not isinstance(item, Mapping):
            continue
        source = str(item.get("execution_source") or item.get("source") or "").strip().lower()
        source_id = str(item.get("source_id") or "").strip()
        if not source or not source_id:
            continue
        params = item.get("params") if isinstance(item.get("params"), dict) else {}
        if any(normalize_security_key(k) in _FORBIDDEN_ACTION_KEYS for k in params):
            continue
        validated.append({
            "execution_source": source,
            "source_id": source_id,
            "reason": str(item.get("reason") or "")[:300],
            "params": _strip_sensitive_fields(params),
            "requires_human_confirmation": True,
        })
    return validated


class EvidenceHub:
    """Single source of truth for Agent-to-Agent Evidence exchange and feedback."""

    def __init__(
        self,
        *,
        session_store: Optional[AgentSessionStore] = None,
        knowledge_loader: Optional[KnowledgeContextLoader] = None,
        database: Any = None,
    ) -> None:
        self._database = database
        self._session_store = session_store or get_agent_session_store(database=database)
        self._knowledge_loader = knowledge_loader or KnowledgeContextLoader(database=database)

    def ingest_task_run(
        self,
        run_record: Mapping[str, Any],
        *,
        session_id: str = "",
    ) -> dict[str, Any]:
        from .evidence_collector import EvidenceCollector

        if not isinstance(run_record, Mapping):
            raise ValueError("task run must be an object")
        run_id = str(run_record.get("id") or "").strip()
        if not run_id:
            raise ValueError("authoritative task_logs.id run_id is required")
        status = str(run_record.get("status") or "").strip().lower()
        if status not in _TERMINAL_STATUSES:
            raise ValueError("task run must have a terminal status")
        owner_id = int(run_record.get("user_id"))
        governed = str(run_record.get("execution_mode") or "") == "agent"
        if governed:
            session_id = str(session_id or run_record.get("session_id") or "").strip()
            if not session_id:
                raise ValueError("agent run requires a persisted session binding")
        database = self._database or self._session_store._db
        existing = database.fetch_one(
            "SELECT e.session_id, e.event_type, e.status FROM agent_events e "
            "JOIN agent_sessions s ON s.id = e.session_id "
            "WHERE e.run_id = ? AND s.user_id = ? "
            "AND e.event_type IN ('evidence', 'failed', 'error') "
            "AND e.status IN ('success', 'succeeded', 'completed', 'failed', 'error', "
            "'cancelled', 'timeout', 'partial', 'unavailable') "
            "ORDER BY e.sequence_no ASC LIMIT 1",
            (run_id, owner_id),
        )
        if existing:
            existing_session_id = str(existing["session_id"])
            if session_id and str(session_id) != existing_session_id:
                raise ValueError("task run is already bound to another session")
            session_id = existing_session_id
            events = self._session_store.list_events(existing_session_id, user_id=owner_id)
            completion_events = [
                event for event in events
                if event.get("run_id") == run_id
                and event.get("type") in _EVIDENCE_EVENT_TYPES
                and str(event.get("status") or "").lower() in _TERMINAL_STATUSES
            ]
            items = _collected_evidence_items(completion_events)
            if items or completion_events:
                evidence_ids = [str(item["evidence_id"]) for item in items]
                response = {
                    "session_id": existing_session_id,
                    "primary_evidence_id": evidence_ids[0] if evidence_ids else "",
                    "evidence_ids": evidence_ids,
                    "delivery_status": "delivered",
                }
                if status in _SUCCESS_STATUSES:
                    self._continue_governed_run(existing_session_id, owner_id)
                return response

        raw_target = run_record.get("target_json") or {}
        if isinstance(raw_target, str):
            try:
                raw_target = json.loads(raw_target)
            except json.JSONDecodeError as exc:
                raise ValueError("task run target_json is corrupt") from exc
        if not isinstance(raw_target, Mapping):
            raise ValueError("task run target_json must be an object")
        target = dict(raw_target)
        inferred_type = target.get("scope_type")
        if not inferred_type:
            if target.get("pod_name"):
                inferred_type = "pod"
            elif target.get("service_name"):
                inferred_type = "service"
            elif target.get("workload_name"):
                inferred_type = "workload"
            elif target.get("node_name"):
                inferred_type = "node"
            elif target.get("cluster_name"):
                inferred_type = "cluster"
            else:
                fallback_key = hashlib.sha256(run_id.encode("utf-8")).hexdigest()[:32]
                target = {"scope_type": "incident", "incident_id": f"collection-{fallback_key}"}
                inferred_type = "incident"
        target["scope_type"] = inferred_type
        scope = DiagnosisScope.from_dict(target)
        collection_key = hashlib.sha256(scope.stable_key().encode("utf-8")).hexdigest()[:32]
        scope.incident_id = f"collection-{collection_key}"
        if session_id:
            session = self._session_store.get_session(session_id, user_id=owner_id)
            if not session:
                raise LookupError("session not found or not owned by user")
            session_id = session["id"]
        else:
            for row in self._session_store.list_sessions(owner_id, limit=100):
                row_scope = row.get("scope") or {}
                if row_scope.get("incident_id") == scope.incident_id:
                    session_id = row["id"]
                    break
            if not session_id:
                session_id = self._session_store.create_session(
                    owner_id,
                    "diagnosis",
                    scope,
                    f"Task Center execution {run_id}",
                )["id"]

        agent_context: dict[str, Any] = {}
        if governed:
            raw_params = run_record.get("params_json")
            if isinstance(raw_params, str):
                try:
                    raw_params = json.loads(raw_params)
                except json.JSONDecodeError as exc:
                    raise ValueError("agent run params_json is corrupt") from exc
            if not isinstance(raw_params, Mapping):
                raise ValueError("agent run params_json must be an object")
            context = raw_params.get("agent_context")
            if not isinstance(context, Mapping):
                raise ValueError("agent run requires persisted agent_context")
            agent_context = dict(context)
            persisted_session, current_events, plan_event, plan = load_current_plan(
                self._session_store, session_id, owner_id,
            )
            scope = DiagnosisScope.from_dict(persisted_session["scope"])
            step = next((item for item in plan.steps if item.action_id == str(agent_context.get("action_id") or "")), None)
            if step is None:
                raise ValueError("agent run action is not in the current plan")
            expected_context = {
                "session_id": session_id,
                "plan_id": plan.plan_id,
                "action_id": step.action_id,
                "plan_step_id": step.plan_step_id,
                "hypothesis_id": step.hypothesis_id,
                "role_key": step.role_key,
            }
            if any(str(agent_context.get(key) or "") != value for key, value in expected_context.items()):
                raise ValueError("agent run current plan context binding conflict")
            source_id_field = {
                "diagnosis_capability": "capability_id",
                "tool_package": "tool_package_id",
                "script_template": "template_id",
                "mcp_tool": "source_id",
            }.get(step.execution_source)
            if (
                str(run_record.get("session_id") or "") != session_id
                or str(run_record.get("action_id") or "") != step.action_id
                or str(run_record.get("plan_step_id") or "") != step.plan_step_id
                or str(raw_params.get("execution_source") or "") != step.execution_source
                or (source_id_field and str(raw_params.get(source_id_field) or "") != step.source_id)
                or raw_params.get("tool_params") != dict(step.params)
            ):
                raise ValueError("agent run session and plan binding conflict")
            if not runtime_target_matches_scope(scope, target):
                raise ValueError("agent run target does not match the persisted stable scope")
            plan_sequence = int(plan_event.get("sequence_no") or 0)
            starts = [
                event for event in current_events
                if event.get("type") == "tool_start"
                and event.get("run_id") == run_id
                and event.get("action_id") == step.action_id
                and int(event.get("sequence_no") or 0) > plan_sequence
            ]
            if not starts:
                raise ValueError("agent run has no governed tool_start event chain")
            start = starts[-1]
            start_payload = start.get("payload") if isinstance(start.get("payload"), Mapping) else {}
            start_action = start_payload.get("action")
            if isinstance(start_action, Mapping):
                if any(
                    str(start_action.get(key) or "") != str(agent_context.get(key) or "")
                    for key in ("session_id", "plan_id", "action_id", "plan_step_id", "hypothesis_id", "role_key")
                ):
                    raise ValueError("agent run tool_start context binding conflict")
                if (
                    str(start_action.get("execution_source") or "") != step.execution_source
                    or str(start_action.get("source_id") or "") != step.source_id
                    or start_action.get("params") != dict(step.params)
                ):
                    raise ValueError("agent run tool_start action binding conflict")
        action = {
            "session_id": session_id,
            "user_id": owner_id,
            "target": target,
            "scope": target,
            "execution_source": run_record.get("execution_source") or "task_center",
            **agent_context,
        }
        items = EvidenceCollector().from_task_run(
            run_record,
            action,
            scope,
            owner_id=owner_id,
            require_plan_anchors=governed,
        )
        payloads = [item.to_dict() for item in items]
        event_status = "completed" if status in _SUCCESS_STATUSES else status
        append_once = getattr(self._session_store, "append_completion_event_once", None)
        event = AgentEvent(
            "evidence",
            {
                "evidence_items": payloads,
                "run_id": run_id,
                "status": "success" if status in _SUCCESS_STATUSES else status,
                **agent_context,
            },
            status=event_status,
            run_id=run_id,
            role_key=str(agent_context.get("role_key") or ""),
            hypothesis_id=str(agent_context.get("hypothesis_id") or ""),
            plan_step_id=str(agent_context.get("plan_step_id") or ""),
            action_id=str(agent_context.get("action_id") or ""),
        )
        if callable(append_once) and governed:
            stored = append_once(session_id, event, owner_id)
        else:
            stored = self._session_store.append_event(session_id, event, user_id=owner_id)
        evidence_ids = [
            str(item["evidence_id"])
            for item in _collected_evidence_items([stored])
        ] or [item.evidence_id for item in items]
        if status in _SUCCESS_STATUSES:
            self._continue_governed_run(session_id, owner_id)
        return {
            "session_id": session_id,
            "primary_evidence_id": items[0].evidence_id,
            "evidence_ids": [item.evidence_id for item in items],
            "delivery_status": "delivered",
        }

    def _continue_governed_run(self, session_id: str, user_id: int) -> None:
        """Resume an already-governed plan after asynchronous Task Center delivery."""
        from .runtime_config import evidence_automation_enabled

        if not evidence_automation_enabled():
            return
        events = self._session_store.list_events(session_id, user_id=user_id, limit=1000)
        if not any(event.get("type") == "plan" for event in events):
            return
        from .agent_runtime import build_agent_action_executor, build_agent_planning_service
        from .diagnosis_run_orchestrator import DiagnosisRunOrchestrator
        from .memory_candidate_extractor import MemoryCandidateExtractor
        from .report_writer import ReportWriter

        writer = ReportWriter(session_store=self._session_store, database=self._database)
        try:
            DiagnosisRunOrchestrator(
                session_store=self._session_store,
                planning_service=build_agent_planning_service(
                    self._session_store, database=self._database,
                ),
                action_executor=build_agent_action_executor(
                    self._session_store, database=self._database,
                ),
                report_writer=writer,
                memory_extractor=MemoryCandidateExtractor(report_writer=writer),
            ).advance(session_id, user_id, trigger="task_run_updated")
        except Exception:
            # Delivery is durable; a continuation failure must not lose the run
            # or invite a redrive to duplicate the already-persisted evidence.
            log.exception("Governed run continuation failed for session=%s", session_id)

    def _get_visible_session(self, session_id: str, user_id: int) -> dict[str, Any]:
        from models.user import User
        from .proactive_access import can_view_proactive_session

        session = self._session_store.get_session(str(session_id))
        if not session:
            return {}
        if int(session.get("user_id") or 0) == int(user_id):
            return session
        database = self._database or self._session_store._db
        row = database.fetch_one("SELECT * FROM users WHERE id = ?", (int(user_id),))
        if not row:
            return {}
        user = User.from_dict(dict(row))
        return session if can_view_proactive_session(user, session, database) else {}

    def _visible_session_rows(self, user_id: int) -> list[dict[str, Any]]:
        database = self._database or self._session_store._db
        candidates = database.fetch_all(
            "SELECT id FROM agent_sessions WHERE user_id = ? OR scene = 'anomaly_auto' "
            "ORDER BY updated_at DESC, created_at DESC",
            (int(user_id),),
        )
        by_id = {}
        for row in candidates:
            session = self._get_visible_session(str(row.get("id")), user_id)
            if session:
                by_id[str(session.get("id"))] = session
        return sorted(
            by_id.values(),
            key=lambda row: (str(row.get("updated_at") or ""), str(row.get("created_at") or "")),
            reverse=True,
        )

    def list_sessions_summary(self, user_id: int, *, limit: int = 20) -> list[dict[str, Any]]:
        rows = self._visible_session_rows(int(user_id))[:max(1, min(int(limit), 100))]
        summaries: list[dict[str, Any]] = []
        for row in rows:
            scope = row.get("scope") if isinstance(row.get("scope"), dict) else {}
            summaries.append({
                "session_id": row.get("id") or row.get("session_id") or "",
                "scene": row.get("scene") or "diagnosis",
                "status": row.get("status") or "active",
                "current_stage": row.get("current_stage") or "",
                "problem": str(row.get("problem") or "")[:300],
                "scope": stable_scope_snapshot(scope),
                "created_at": row.get("created_at") or "",
                "updated_at": row.get("updated_at") or "",
            })
            if row.get("scope_corrupt"):
                summaries[-1]["scope_corrupt"] = True
                summaries[-1]["corruption"] = {"field": "scope", "status": "corrupt"}
        return summaries

    def get_scope_context(self, scope_data: Mapping[str, Any], user_id: int) -> dict[str, Any]:
        scope = DiagnosisScope.from_dict(dict(scope_data))
        knowledge = self._knowledge_loader.load(scope, int(user_id))
        return {
            "scope": stable_scope_snapshot(scope.to_dict()),
            "scope_key": scope.stable_key(),
            "knowledge": _strip_sensitive_fields(knowledge),
        }

    def get_evidence_bundle(self, session_id: str, user_id: int) -> dict[str, Any]:
        session = self._get_visible_session(str(session_id), int(user_id))
        if not session:
            raise LookupError("session not found or not visible to user")
        if session.get("scope_corrupt"):
            raise ValueError("session scope is corrupt")

        owner_id = int(session.get("user_id"))
        scope_dict = session.get("scope") if isinstance(session.get("scope"), dict) else {}
        scope = DiagnosisScope.from_dict(scope_dict)
        events = self._session_store.list_events(str(session_id), user_id=owner_id, limit=1001)
        recovery = None
        personal_review = False
        if owner_id == int(user_id):
            from services.incident_review import takeover_id

            source = scope.metadata.get("source_session_id")
            if scope.scope_type == "pod" and scope.pod_uid and isinstance(source, str) and source:
                personal_review = takeover_id(owner_id, source, scope.pod_uid) == str(session_id)
            recovery = ({"state": "unavailable"} if len(events) > 1000
                        else recovery_snapshot(events, str(session_id), scope.stable_key()))
        events = events[:1000]

        evidence_list = _collected_evidence_items(events)
        evidence_payloads = [_strip_sensitive_fields(ev) for ev in evidence_list]
        evidence_ids = [str(ev.get("evidence_id") or "") for ev in evidence_list]

        correlation_dict: dict[str, Any] = {}
        try:
            ctx = ReportContextLoader(self._session_store).load(str(session_id), owner_id)
            correlation_dict = _strip_sensitive_fields(ctx.correlation.to_dict())
        except ReportContextError:
            correlation_dict = {"status": "not_ready", "evidence_ids": evidence_ids}

        pending_confirmations = [
            _strip_sensitive_fields({
                "action_id": ev.get("action_id") or "",
                "payload": ev.get("payload") or {},
            })
            for ev in events
            if ev.get("type") == "need_confirmation" and ev.get("status") in {"pending", "issued", "waiting"}
        ]

        knowledge = self._knowledge_loader.load(scope, int(user_id))

        return {
            "session_id": str(session_id),
            "status": session.get("status") or "active",
            "current_stage": session.get("current_stage") or "",
            "problem": str(session.get("problem") or ""),
            "scope": stable_scope_snapshot(scope_dict),
            "scope_key": scope.stable_key(),
            **({"recovery": recovery} if recovery else {}),
            **({"personal_review": True} if personal_review else {}),
            "evidence_count": len(evidence_payloads),
            "evidence_ids": evidence_ids,
            "evidence_items": evidence_payloads,
            "correlation": correlation_dict,
            "pending_confirmations": pending_confirmations,
            "knowledge_context": _strip_sensitive_fields(knowledge),
            "exported_at": datetime.now(timezone.utc).isoformat(),
        }

    def ingest_analysis_feedback(
        self,
        session_id: str,
        user_id: int,
        payload: Mapping[str, Any],
        *,
        agent_source: str = "external_mcp",
    ) -> dict[str, Any]:
        if not isinstance(payload, Mapping):
            raise ValueError("feedback payload must be a JSON object")
        source_name = str(agent_source or "external_mcp").strip().lower()
        if source_name not in _ALLOWED_AGENT_SOURCES:
            source_name = "external_mcp"

        session = self._get_visible_session(str(session_id), int(user_id))
        if not session:
            raise LookupError("session not found or not visible to user")
        owner_id = int(session.get("user_id"))

        events = self._session_store.list_events(str(session_id), user_id=owner_id, limit=1000)
        valid_evidence_ids = {
            str(item.get("evidence_id") or "")
            for item in _collected_evidence_items(events)
        }

        raw_cited = payload.get("supporting_evidence_ids") or []
        if not isinstance(raw_cited, list):
            raw_cited = []
        cited_ids = []
        for value in raw_cited:
            evidence_id = str(value).strip()
            if evidence_id and evidence_id not in cited_ids:
                cited_ids.append(evidence_id)
        verified_ids = [evidence_id for evidence_id in cited_ids if evidence_id in valid_evidence_ids]
        unverified_ids = [evidence_id for evidence_id in cited_ids if evidence_id not in valid_evidence_ids]
        agent_name = str(payload.get("agent_name") or "").strip()[:120] or source_name

        sanitized = sanitize_model_analysis({
            "agent_source": source_name,
            "agent_name": agent_name,
            "summary": str(payload.get("summary") or "")[:2000],
            "root_cause": str(payload.get("root_cause") or "")[:1000],
            "hypotheses": payload.get("hypotheses") if isinstance(payload.get("hypotheses"), list) else [],
            "inferences": payload.get("inferences") if isinstance(payload.get("inferences"), list) else [],
            "recommendations": payload.get("recommendations") if isinstance(payload.get("recommendations"), list) else [],
            "supporting_evidence_ids": verified_ids,
            "unverified_evidence_ids": unverified_ids,
            "requires_human_decision": bool(payload.get("requires_human_decision", True)),
            "suggested_actions": _validate_suggested_actions(payload.get("suggested_actions")),
            "received_at": datetime.now(timezone.utc).isoformat(),
        })

        stored = self._session_store.append_event(
            str(session_id),
            AgentEvent(
                "external_analysis",
                sanitized if isinstance(sanitized, dict) else {},
                status="completed",
            ),
            user_id=owner_id,
        )

        self._broadcast_ws_update(str(session_id), "external_analysis", sanitized)
        report_status = self._refresh_report(str(session_id), owner_id)
        return {
            "ok": True,
            "session_id": str(session_id),
            "event_id": stored.get("id") if isinstance(stored, dict) else "",
            "sequence_no": stored.get("sequence_no") if isinstance(stored, dict) else 0,
            "verified_evidence_ids": verified_ids,
            "unverified_evidence_ids": unverified_ids,
            "suggested_actions_count": len(sanitized.get("suggested_actions", [])) if isinstance(sanitized, dict) else 0,
            **report_status,
        }

    def _refresh_report(self, session_id: str, user_id: int) -> dict[str, Any]:
        from .report_writer import ReportConflictError, ReportGenerationError, ReportWriter

        writer = ReportWriter(database=self._database, session_store=self._session_store)
        status = writer.get_status(session_id, user_id)
        status_name = str(status.get("status") or "not_generated")
        if status_name == "not_generated":
            return {
                "report_id": status.get("report_id"),
                "report_version": int(status.get("version") or 0),
                "report_status": status_name,
            }
        try:
            report = writer.regenerate(session_id, user_id)
            return {
                "report_id": report["report_id"],
                "report_version": int(report["version"]),
                "report_status": report["status"],
            }
        except ReportConflictError:
            status = writer.get_status(session_id, user_id)
        except ReportGenerationError:
            status = writer.get_status(session_id, user_id)
            log.warning("External analysis was stored but report regeneration failed")
        return {
            "report_id": status.get("report_id"),
            "report_version": int(status.get("version") or 0),
            "report_status": str(status.get("status") or "failed"),
        }

    def _authorized_recipient_ids(self, session_id: str) -> list[int]:
        database = self._database or self._session_store._db
        rows = database.fetch_all("SELECT id FROM users WHERE status = 'active'")
        return [
            int(row["id"])
            for row in rows
            if self._get_visible_session(str(session_id), int(row["id"]))
        ]

    def _broadcast_ws_update(self, session_id: str, event_type: str, payload: Any) -> None:
        try:
            from backend.websocket_server import broadcast_to_users

            broadcast_to_users({
                "type": "agent_session_update",
                "session_id": session_id,
                "event_type": event_type,
                "payload": payload,
                "timestamp": datetime.now(timezone.utc).isoformat(),
            }, self._authorized_recipient_ids(session_id))
        except Exception:
            log.exception("Authorized session broadcast failed for %s", session_id)

    @staticmethod
    def notify_external_webhooks(event_name: str, payload: Mapping[str, Any]) -> None:
        raw_urls = os.environ.get("AGENT_WEBHOOK_URLS", "").strip()
        if not raw_urls:
            return
        urls = [u.strip() for u in raw_urls.split(",") if u.strip().startswith(("http://", "https://"))]
        if not urls:
            return
        body = json.dumps({
            "event": event_name,
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "data": _strip_sensitive_fields(dict(payload)),
        }, ensure_ascii=False).encode("utf-8")

        def _send() -> None:
            for url in urls[:5]:
                try:
                    req = urllib.request.Request(
                        url,
                        data=body,
                        headers={"Content-Type": "application/json"},
                        method="POST",
                    )
                    with urllib.request.urlopen(req, timeout=5):
                        pass
                except Exception as exc:
                    log.debug("Webhook 推送失败 (%s): %s", url, exc)

        threading.Thread(target=_send, daemon=True, name="agent-webhook-notify").start()

    def trigger_proactive_triage(
        self,
        *,
        event_id: int,
        cluster: str,
        namespace: str,
        pod: str,
        rule_name: str,
        rule_id: int | str | None = None,
        severity: str,
        message: str,
        signal_type: str,
        signal_id: str,
        status_fingerprint: str = "",
        workload: Mapping[str, Any] | None = None,
        signal_facts: list[Mapping[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """异常触发后自动创建 DiagnosisSession 并推进低风险预检，随后推送简报与 Webhook。"""
        import time
        from .runtime_config import evidence_automation_enabled
        from .agent_runtime import build_agent_action_executor, build_agent_planning_service
        from .diagnosis_run_orchestrator import DiagnosisRunOrchestrator
        from .memory_candidate_extractor import MemoryCandidateExtractor
        from .proactive_access import ensure_proactive_system_user, proactive_execution_authority
        from .report_writer import ReportWriter

        if not evidence_automation_enabled():
            raise RuntimeError("proactive evidence automation is disabled")
        if signal_type not in {"event", "status"}:
            raise ValueError("signal_type must be event or status")
        if not str(signal_id or "").strip():
            raise ValueError("signal_id is required")
        rule_key = str(rule_id if rule_id is not None and str(rule_id).strip() else rule_name).strip()
        if not rule_key or any(separator in rule_key for separator in (":", "/")):
            raise ValueError("rule identity must be non-empty and contain no ':' or '/'")
        restart_suffix = ""
        if signal_type == "event":
            idempotency_key = f"anomaly:{cluster}:{namespace}:{rule_key}:event:{signal_id}"
        else:
            if not str(status_fingerprint or "").strip():
                raise ValueError("status_fingerprint is required for status signals")
            idempotency_key = (
                f"anomaly:{cluster}:{namespace}:{rule_key}:status:"
                f"{signal_id}:{status_fingerprint}"
            )
        retained_signal_facts = []
        for fact in signal_facts or []:
            if not isinstance(fact, Mapping):
                raise ValueError("signal facts must be objects")
            source_uid = str(fact.get("source_uid") or "").strip()
            fact_type = fact.get("signal_type")
            expected_type = {"event": "kubernetes_event", "status": "pod_snapshot"}.get(fact_type)
            if not source_uid or fact.get("evidence_type") != expected_type:
                raise ValueError("invalid signal fact identity")
            raw_facts = fact.get("facts") if fact_type == "status" else None
            if fact_type == "status":
                if not isinstance(raw_facts, Mapping):
                    raise ValueError("status signal facts require facts data")
                restart_growth = raw_facts.get("restart_growth", {})
                if not isinstance(restart_growth, Mapping):
                    raise ValueError("restart_growth must be an object")
                for name, value in restart_growth.items():
                    if (
                        not str(name or "").strip()
                        or not isinstance(value, Mapping)
                        or any(
                            type(value.get(key)) is not int
                            for key in ("previous", "current")
                        )
                    ):
                        raise ValueError("invalid restart_growth fact")
            retained_signal_facts.append(_strip_sensitive_fields(dict(fact)))
        if signal_type == "status":
            restart_baselines = sorted(
                {
                    f"{fact['source_uid']}:{name}:{value['previous']}"
                    for fact in retained_signal_facts
                    if fact.get("signal_type") == "status"
                    for name, value in fact["facts"].get("restart_growth", {}).items()
                }
            )
            restart_suffix = f":restarts:{','.join(restart_baselines)}" if restart_baselines else ""
            idempotency_key += restart_suffix
        system_user_id = ensure_proactive_system_user(self._database)
        session_id = hashlib.sha256(idempotency_key.encode("utf-8")).hexdigest()[:16]
        metadata = {
            "trigger_source": "anomaly_auto",
            "idempotency_key": idempotency_key,
        }
        if retained_signal_facts:
            metadata["signal_facts"] = retained_signal_facts
        if workload:
            scope = DiagnosisScope(
                scope_type="workload",
                cluster_name=cluster,
                namespace=namespace,
                workload_kind=str(workload.get("workload_kind") or ""),
                workload_name=str(workload.get("workload_name") or ""),
                metadata={
                    **metadata,
                    "targets": workload.get("pods") or [],
                    "workload_unresolved": bool(workload.get("workload_unresolved")),
                },
            )
        else:
            scope = DiagnosisScope(
                scope_type="pod",
                cluster_name=cluster,
                namespace=namespace,
                pod_name=pod,
                metadata=metadata,
            )
        problem = f"[主动异常预检] {rule_name}: {message}"
        session, created = self._session_store.get_or_create_session(
            system_user_id,
            "anomaly_auto",
            scope,
            problem,
            session_id=session_id,
        )
        reused = not created
        writer = ReportWriter(session_store=self._session_store, database=self._database)
        orchestrator = DiagnosisRunOrchestrator(
            session_store=self._session_store,
            planning_service=build_agent_planning_service(
                self._session_store,
                database=self._database,
            ),
            action_executor=build_agent_action_executor(
                self._session_store,
                database=self._database,
            ),
            report_writer=writer,
            memory_extractor=MemoryCandidateExtractor(report_writer=writer),
        )
        if int(session.get("user_id") or 0) != system_user_id:
            raise LookupError("proactive session identity conflict")
        scope_key = DiagnosisScope.from_dict(session["scope"]).stable_key()
        signal_evidence_ids = self._record_signal_context_evidence(
            session_id, system_user_id, retained_signal_facts, scope_key
        )
        existing_events = (
            self._session_store.list_events(session_id, user_id=system_user_id, limit=1000)
            if reused else []
        )
        should_advance = (
            (session.get("status") or "active") == "active"
            and not any(event.get("type") == "plan" for event in existing_events)
        )
        if should_advance or (reused and signal_evidence_ids):
            with proactive_execution_authority(
                session_id,
                system_user_id,
                database=self._database,
            ):
                advance_kwargs = {}
                if not should_advance and signal_evidence_ids:
                    advance_kwargs["replan_evidence_ids"] = tuple(signal_evidence_ids)
                run_state = orchestrator.advance(
                    session_id,
                    system_user_id,
                    trigger="supplemental_evidence" if not should_advance else "start",
                    **advance_kwargs,
                )
        else:
            run_state = SimpleNamespace(
                state=session.get("status") or "active",
                required_action=None,
                report_id=session.get("latest_report_id"),
            )
        brief = {
            "type": "proactive_diagnosis_brief",
            "reused": reused,
            "event_id": event_id,
            "session_id": session_id,
            "cluster": cluster,
            "namespace": namespace,
            "pod": pod,
            "rule_name": rule_name,
            "severity": severity,
            "state": run_state.state,
            "required_action": run_state.required_action,
            "report_id": run_state.report_id,
            "timestamp": int(time.time()),
        }
        try:
            from backend.websocket_server import broadcast_to_users

            broadcast_to_users(brief, self._authorized_recipient_ids(session_id))
        except Exception:
            log.exception("Authorized proactive brief broadcast failed for %s", session_id)
        try:
            bundle = self.get_evidence_bundle(session_id, system_user_id)
            self.notify_external_webhooks("evidence_bundle_ready", {
                "session_id": session_id,
                "event_id": event_id,
                "state": run_state.state,
                "evidence_count": bundle.get("evidence_count", 0),
                "scope": bundle.get("scope", {}),
            })
        except Exception:
            pass
        return brief

    def supplement_proactive_evidence(
        self,
        session_id: str,
        signal_facts: list[Mapping[str, Any]],
        workload: Mapping[str, Any] | None,
    ) -> dict[str, Any]:
        from .runtime_config import evidence_automation_enabled
        from .proactive_access import ensure_proactive_system_user

        if not evidence_automation_enabled():
            raise RuntimeError("proactive evidence automation is disabled")
        owner_id = ensure_proactive_system_user(self._database)
        session = self._session_store.get_session(str(session_id), user_id=owner_id)
        if not session or session.get("scene") != "anomaly_auto" or session.get("scope_corrupt"):
            raise LookupError("proactive session not found")
        scope = DiagnosisScope.from_dict(session["scope"])
        metadata = dict(scope.metadata)
        targets = metadata.get("targets") if isinstance(metadata.get("targets"), list) else []
        if not workload:
            incoming = []
        else:
            if not isinstance(workload, Mapping):
                raise ValueError("workload must be an object")
            if scope.scope_type != "workload" or (
                scope.cluster_name != str(workload.get("cluster_name") or scope.cluster_name)
                or scope.namespace != str(workload.get("namespace") or scope.namespace)
                or scope.workload_kind != str(workload.get("workload_kind") or "")
                or scope.workload_name != str(workload.get("workload_name") or "")
            ):
                raise ValueError("workload does not match proactive session")
            incoming = workload.get("pods") or []
            if type(incoming) is not list or any(not isinstance(item, Mapping) for item in incoming):
                raise ValueError("workload pods must be objects")
        merged = []
        positions = {}
        for target in [*targets, *incoming]:
            clean = _strip_sensitive_fields(dict(target))
            name = str(clean.get("pod_name") or clean.get("name") or "")
            uid = str(clean.get("pod_uid") or "")
            if not name:
                raise ValueError("workload target requires pod name")
            key = (name, uid)
            if key not in positions:
                positions[key] = len(merged)
                merged.append(clean)
                continue
            previous = merged[positions[key]]
            containers = previous.get("containers") if isinstance(previous.get("containers"), list) else []
            additions = clean.get("containers") if isinstance(clean.get("containers"), list) else []
            container_positions = {}
            merged_containers = []
            for container in [*containers, *additions]:
                if not isinstance(container, Mapping):
                    raise ValueError("workload containers must be objects")
                identity = str(container.get("name") or "") or json.dumps(container, sort_keys=True, ensure_ascii=False, default=str)
                if identity not in container_positions:
                    container_positions[identity] = len(merged_containers)
                    merged_containers.append(container)
                else:
                    position = container_positions[identity]
                    merged_containers[position] = {**merged_containers[position], **container}
            merged[positions[key]] = {**previous, **clean, "containers": merged_containers}
        metadata["targets"] = merged
        scope.metadata = metadata
        self._session_store.update_session(str(session_id), owner_id, scope=scope)
        retained = []
        for fact in signal_facts:
            if not isinstance(fact, Mapping):
                raise ValueError("signal facts must be objects")
            source_uid = str(fact.get("source_uid") or "").strip()
            expected = {"event": "kubernetes_event", "status": "pod_snapshot"}.get(fact.get("signal_type"))
            if not source_uid or fact.get("evidence_type") != expected:
                raise ValueError("invalid signal fact identity")
            retained.append(_strip_sensitive_fields(dict(fact)))
        evidence_ids = self._record_signal_context_evidence(
            str(session_id), owner_id, retained, scope.stable_key(),
        )
        self._broadcast_ws_update(str(session_id), "scope_updated", {"targets": merged})
        if evidence_ids:
            from .agent_runtime import build_agent_action_executor, build_agent_planning_service
            from .diagnosis_run_orchestrator import DiagnosisRunOrchestrator
            from .memory_candidate_extractor import MemoryCandidateExtractor
            from .proactive_access import proactive_execution_authority
            from .report_writer import ReportWriter

            writer = ReportWriter(session_store=self._session_store, database=self._database)
            orchestrator = DiagnosisRunOrchestrator(
                session_store=self._session_store,
                planning_service=build_agent_planning_service(
                    self._session_store, database=self._database,
                ),
                action_executor=build_agent_action_executor(
                    self._session_store, database=self._database,
                ),
                report_writer=writer,
                memory_extractor=MemoryCandidateExtractor(report_writer=writer),
            )
            with proactive_execution_authority(
                str(session_id), owner_id, database=self._database,
            ):
                orchestrator.advance(
                    str(session_id),
                    owner_id,
                    trigger="supplemental_evidence",
                    replan_evidence_ids=tuple(evidence_ids),
                )
        return {"session_id": str(session_id), "evidence_ids": evidence_ids, "target_count": len(merged)}

    def _record_signal_context_evidence(
        self,
        session_id: str,
        owner_id: int,
        signal_facts: list[Mapping[str, Any]],
        scope_key: str,
    ) -> list[str]:
        events = self._session_store.list_events(session_id, user_id=owner_id, limit=1000)
        existing_ids = {
            str(item.get("evidence_id") or "")
            for event in events
            for item in _collected_evidence_items([event])
        }
        recorded_ids = []
        for fact in signal_facts:
            source_uid = str(fact["source_uid"])
            evidence_type = str(fact["evidence_type"])
            if evidence_type == "kubernetes_event":
                raw_attributes = fact.get("event")
                if not isinstance(raw_attributes, Mapping):
                    raise ValueError("event signal facts require event data")
                attributes = {
                    **_strip_sensitive_fields(dict(raw_attributes)),
                    "source_uid": source_uid,
                }
            else:
                raw_facts = fact.get("facts")
                if not isinstance(raw_facts, Mapping):
                    raise ValueError("status signal facts require facts data")
                attributes = {
                    **_strip_sensitive_fields(dict(raw_facts)),
                    "source_uid": source_uid,
                }
            content = json.dumps(attributes, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
            evidence_id = "ev-" + hashlib.sha256(
                f"{session_id}|{evidence_type}|{source_uid}|{content}".encode("utf-8")
            ).hexdigest()[:20]
            if evidence_id in existing_ids:
                continue
            evidence_item = {
                "evidence_id": evidence_id,
                "evidence_type": evidence_type,
                "source": "anomaly_detector",
                "source_ref": f"signal:{session_id}:{evidence_type}:{source_uid}",
                "run_id": "",
                "scope_key": scope_key,
                "attributes": attributes,
                "governed": False,
                "collected_at": datetime.now(timezone.utc).isoformat(),
            }
            self._session_store.append_event(
                session_id,
                AgentEvent(
                    "evidence",
                    {"evidence_items": [evidence_item], "run_id": "", "status": "completed"},
                    status="completed",
                ),
                user_id=owner_id,
            )
            existing_ids.add(evidence_id)
            recorded_ids.append(evidence_id)
            self._broadcast_ws_update(session_id, "evidence", {"evidence_items": [evidence_item]})
        return recorded_ids

    def record_governed_k8s_evidence(
        self,
        session_id: str,
        run_id: str,
        evidence_type: str,
        facts: Mapping[str, Any],
    ) -> dict[str, Any]:
        if not str(run_id or "").strip():
            raise ValueError("governed run_id is required")
        if evidence_type not in {"kubernetes_event", "pod_snapshot"}:
            raise ValueError("unsupported evidence type")
        if not isinstance(facts, Mapping) or not str(facts.get("source_uid") or "").strip():
            raise ValueError("source_uid is required")

        database = self._database or self._session_store._db
        session = self._session_store.get_session(str(session_id))
        if not session:
            raise LookupError("session not found")
        owner_id = int(session.get("user_id") or 0)
        run = database.fetch_one("SELECT * FROM task_logs WHERE id = ?", (run_id,))
        if not run or int(run.get("user_id") or 0) != owner_id:
            raise LookupError("governed task run not found")
        run_status = str(run.get("status") or "").strip().lower()
        if run_status not in _TERMINAL_STATUSES:
            raise ValueError("governed task run must have a terminal status")
        evidence_status = "success" if run_status in {"success", "succeeded", "completed"} else run_status
        raw_target = run.get("target_json") or {}
        if isinstance(raw_target, str):
            raw_target = json.loads(raw_target)
        scope = session.get("scope") if isinstance(session.get("scope"), dict) else {}
        if any(scope.get(key) != raw_target.get(key) for key in ("cluster_name", "namespace")):
            raise ValueError("task run target does not match session scope")
        if scope.get("pod_name") and scope.get("pod_name") != raw_target.get("pod_name"):
            raise ValueError("task run target does not match session pod")

        source_uid = str(facts["source_uid"]).strip()
        evidence_id = "ev-" + hashlib.sha256(
            f"{run_id}|{evidence_type}|{source_uid}".encode("utf-8")
        ).hexdigest()[:20]
        attributes = _strip_sensitive_fields(dict(facts))
        attributes["source_uid"] = source_uid
        evidence_item = {
            "evidence_id": evidence_id,
            "evidence_type": evidence_type,
            "source": "task_center",
            "source_ref": f"task_logs:{run_id}:{source_uid}",
            "run_id": run_id,
            "scope_key": str(scope.get("scope_key") or ""),
            "status": evidence_status,
            "governed": True,
            "summary": f"Governed {evidence_type} fact from task run {run_id}",
            "attributes": attributes,
            "collected_at": datetime.now(timezone.utc).isoformat(),
        }
        events = self._session_store.list_events(str(session_id), user_id=owner_id, limit=1000)
        for event in events:
            for item in _collected_evidence_items([event]):
                if item.get("evidence_id") == evidence_id:
                    return {
                        "evidence_id": evidence_id,
                        "run_id": run_id,
                        "governed": True,
                        "sequence_no": int(event.get("sequence_no") or 0),
                    }
        stored = self._session_store.append_event(
            str(session_id),
            AgentEvent(
                "evidence",
                {"evidence_items": [evidence_item], "run_id": run_id, "status": evidence_status},
                status="completed" if evidence_status in _SUCCESS_STATUSES else evidence_status,
                run_id=run_id,
            ),
            user_id=owner_id,
        )
        self._broadcast_ws_update(str(session_id), "evidence", {"evidence_items": [evidence_item]})
        return {
            "evidence_id": evidence_id,
            "run_id": run_id,
            "governed": True,
            "sequence_no": stored.get("sequence_no") if isinstance(stored, dict) else 0,
        }

    def record_gc_facts(
        self,
        session_id: str,
        user_id: int,
        facts: Mapping[str, Any],
        *,
        log_path: str = "",
        run_id: str = "",
    ) -> dict[str, Any]:
        """将 GC 解析事实写入证据流，并标明是否绑定权威治理执行。"""
        import hashlib
        import uuid

        session = self._session_store.get_session(str(session_id), user_id=int(user_id))
        if not session:
            raise LookupError("session not found or not owned by user")
        scope = session.get("scope") if isinstance(session.get("scope"), dict) else {}
        database = self._database or self._session_store._db
        governed = False
        if run_id:
            run = database.fetch_one("SELECT * FROM task_logs WHERE id = ?", (str(run_id),))
            raw_target = (run.get("target_json") or {}) if run else {}
            if isinstance(raw_target, str):
                try:
                    raw_target = json.loads(raw_target)
                except json.JSONDecodeError:
                    raw_target = {}
            governed = bool(
                run
                and int(run.get("user_id") or 0) == int(user_id)
                and str(run.get("status") or "").lower() in _TERMINAL_STATUSES
                and str(run.get("execution_type") or "") == "diagnosis_capability"
                and str(run.get("capability_id") or "") == "gc_log_analyze"
                and isinstance(raw_target, dict)
                and all(
                    scope.get(key) == raw_target.get(key)
                    for key in ("cluster_name", "namespace", "pod_name")
                )
            )
        effective_run_id = str(run_id or f"gc-{uuid.uuid4().hex[:12]}")
        evidence_id = "ev-" + hashlib.sha256(
            f"{session_id}|gc_log_facts|{effective_run_id}".encode("utf-8")
        ).hexdigest()[:20]
        attributes = {
            "path": str(log_path or ""),
            "format": str(facts.get("log_format") or ""),
            "status": "success",
            "headline_log_format": str(facts.get("log_format") or ""),
            "headline_pause_count": int(facts.get("pause_count") or 0),
            "headline_full_gc_count": int(facts.get("full_gc_count") or 0),
            "headline_pause_ms_p95": facts.get("pause_ms_p95"),
            "headline_pause_ms_max": facts.get("pause_ms_max"),
            "headline_throughput_percent": facts.get("throughput_percent"),
            "headline_top_cause": str(facts.get("top_cause") or ""),
        }
        evidence_item = {
            "evidence_id": evidence_id,
            "evidence_type": "gc_log_facts",
            "source": "platform_tool",
            "source_ref": effective_run_id,
            "run_id": effective_run_id,
            "governed": governed,
            "scope_key": str(scope.get("scope_key") or ""),
            "status": "success",
            "summary": f"GC 日志解析完成（格式 {attributes['headline_log_format']}，停顿 {attributes['headline_pause_count']} 次，max {attributes['headline_pause_ms_max']}ms）",
            "attributes": {k: v for k, v in attributes.items() if v is not None},
            "collected_at": datetime.now(timezone.utc).isoformat(),
        }
        stored = self._session_store.append_event(
            str(session_id),
            AgentEvent(
                "evidence",
                {"evidence_items": [evidence_item], "run_id": effective_run_id, "status": "success"},
                status="completed",
                run_id=effective_run_id,
            ),
            user_id=int(user_id),
        )
        self._broadcast_ws_update(str(session_id), "evidence", {"evidence_items": [evidence_item]})
        return {
            "evidence_id": evidence_id,
            "run_id": effective_run_id,
            "governed": governed,
            "sequence_no": stored.get("sequence_no") if isinstance(stored, dict) else 0,
        }

    def collect_k8s_context_evidence(
        self,
        session_id: str,
        user_id: int,
        *,
        cluster: str,
        namespace: str,
        pod: str,
        container: str = "",
    ) -> dict[str, Any]:
        """采集目标 Pod 的 K8s Warning 事件与容器错误日志摘要，写入受治理 Evidence。"""
        import hashlib
        import uuid
        from backend.app_context import load_clusters
        from backend import KubectlExecutor

        session = self._session_store.get_session(str(session_id), user_id=int(user_id))
        if not session:
            raise LookupError("session not found or not owned by user")
        clusters = load_clusters()
        cfg = next((c for c in clusters if c.get("name") == cluster), None)
        if not cfg:
            raise ValueError("cluster not found")
        runner = KubectlExecutor(kubeconfig=cfg.get("kubeconfig", ""), context=cfg.get("context", ""))

        rc_ev, out_ev, _ = runner._run(
            ["-n", namespace, "get", "events", "--field-selector", f"involvedObject.name={pod}", "-o", "json"],
            timeout=15,
        )
        warning_events = []
        if rc_ev == 0 and out_ev:
            try:
                for item in (json.loads(out_ev).get("items") or [])[-10:]:
                    if str(item.get("type") or "").lower() == "warning":
                        warning_events.append({
                            "reason": item.get("reason") or "",
                            "message": str(item.get("message") or "")[:200],
                            "count": item.get("count") or 1,
                        })
            except Exception:
                pass

        log_args = ["-n", namespace, "logs", pod, "--tail=200"]
        if container:
            log_args += ["-c", container]
        rc_log, out_log, _ = runner._run(log_args, timeout=15)
        error_lines = [
            line.strip()[:240]
            for line in (out_log or "").splitlines()
            if any(k in line.upper() for k in ("ERROR", "EXCEPTION", "OOM", "FATAL"))
        ][-15:]

        run_id = f"k8s-{uuid.uuid4().hex[:12]}"
        scope = session.get("scope") if isinstance(session.get("scope"), dict) else {}
        scope_key = str(scope.get("scope_key") or "")
        now_iso = datetime.now(timezone.utc).isoformat()
        items = [
            {
                "evidence_id": "ev-" + hashlib.sha256(f"{session_id}|k8s_ev|{run_id}".encode("utf-8")).hexdigest()[:20],
                "evidence_type": "kubernetes_event",
                "source": "platform_tool",
                "source_ref": run_id,
                "run_id": run_id,
                "governed": False,
                "scope_key": scope_key,
                "status": "success" if rc_ev == 0 else "unavailable",
                "summary": f"Pod Warning 事件 {len(warning_events)} 条",
                "attributes": {"warning_count": len(warning_events), "warnings": warning_events},
                "collected_at": now_iso,
            },
            {
                "evidence_id": "ev-" + hashlib.sha256(f"{session_id}|ctr_log|{run_id}".encode("utf-8")).hexdigest()[:20],
                "evidence_type": "container_log",
                "source": "platform_tool",
                "source_ref": run_id,
                "run_id": run_id,
                "governed": False,
                "scope_key": scope_key,
                "status": "success" if rc_log == 0 else "unavailable",
                "summary": f"容器近期错误/异常日志 {len(error_lines)} 行",
                "attributes": {"level": "ERROR", "count": len(error_lines), "samples": error_lines},
                "collected_at": now_iso,
            },
        ]
        self._session_store.append_event(
            str(session_id),
            AgentEvent("evidence", {"evidence_items": items, "run_id": run_id, "status": "success"}, status="completed", run_id=run_id),
            user_id=int(user_id),
        )
        self._broadcast_ws_update(str(session_id), "evidence", {"evidence_items": items})
        return {"run_id": run_id, "evidence_count": len(items), "warning_count": len(warning_events), "error_log_count": len(error_lines)}


_default_hub: Optional[EvidenceHub] = None


def get_evidence_hub(database: Any = None) -> EvidenceHub:
    global _default_hub
    if _default_hub is None or database is not None:
        hub = EvidenceHub(database=database)
        if database is None:
            _default_hub = hub
        return hub
    return _default_hub
