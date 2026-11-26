"""Shared Evidence & Analysis Feedback Hub for Builtin and External MCP Agents.

Provides a single, sanitized, governance-enforced contract for:
1. Exporting a session's collected EvidenceBundle + CorrelationResult + Scope Memory.
2. Exporting ScopeContext (PROFILE / MEMORY / PLAYBOOKS / episodic cases).
3. Ingesting structured analysis feedback from external or builtin Agents,
   verifying cited evidence_ids, sanitizing text, and persisting to AgentSessionStore.
4. Dispatching non-blocking webhook notifications when proactive evidence is ready.
"""

from __future__ import annotations

import json
import logging
import os
import threading
import urllib.request
from datetime import datetime, timezone
from typing import Any, Mapping, Optional

from .contracts import (
    AgentEvent,
    DiagnosisScope,
    normalize_security_key,
    sanitize_model_analysis,
)
from .knowledge_context_loader import KnowledgeContextLoader
from .report_context import (
    ReportContextError,
    ReportContextLoader,
    stable_scope_snapshot,
)
from .session_store import AgentSessionStore, get_agent_session_store

log = logging.getLogger(__name__)

_ALLOWED_AGENT_SOURCES = frozenset({"builtin", "external_mcp", "frontend_llm"})
_FORBIDDEN_ACTION_KEYS = frozenset(
    {"command", "commands", "cmd", "shell", "script", "inline_script", "sql", "draft"}
)
_EVIDENCE_EVENT_TYPES = frozenset({"evidence", "failed", "error"})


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

    def list_sessions_summary(self, user_id: int, *, limit: int = 20) -> list[dict[str, Any]]:
        rows = self._session_store.list_sessions(int(user_id), limit=max(1, min(int(limit), 100)))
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
        session = self._session_store.get_session(str(session_id), user_id=int(user_id))
        if not session:
            raise LookupError("session not found or not owned by user")
        if session.get("scope_corrupt"):
            raise ValueError("session scope is corrupt")

        scope_dict = session.get("scope") if isinstance(session.get("scope"), dict) else {}
        scope = DiagnosisScope.from_dict(scope_dict)
        events = self._session_store.list_events(str(session_id), user_id=int(user_id), limit=1000)

        evidence_list = _collected_evidence_items(events)
        evidence_payloads = [_strip_sensitive_fields(ev) for ev in evidence_list]
        evidence_ids = [str(ev.get("evidence_id") or "") for ev in evidence_list]

        correlation_dict: dict[str, Any] = {}
        try:
            ctx = ReportContextLoader(self._session_store).load(str(session_id), int(user_id))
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

        session = self._session_store.get_session(str(session_id), user_id=int(user_id))
        if not session:
            raise LookupError("session not found or not owned by user")

        events = self._session_store.list_events(str(session_id), user_id=int(user_id), limit=1000)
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
            user_id=int(user_id),
        )

        self._broadcast_ws_update(str(session_id), "external_analysis", sanitized)
        report_status = self._refresh_report(str(session_id), int(user_id))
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

    @staticmethod
    def _broadcast_ws_update(session_id: str, event_type: str, payload: Any) -> None:
        try:
            from backend.websocket_server import broadcast_to_all

            broadcast_to_all({
                "type": "agent_session_update",
                "session_id": session_id,
                "event_type": event_type,
                "payload": payload,
                "timestamp": datetime.now(timezone.utc).isoformat(),
            })
        except Exception:
            pass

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
        severity: str,
        message: str,
        user_id: int = 1,
    ) -> dict[str, Any]:
        """异常触发后自动创建 DiagnosisSession 并推进低风险预检，随后推送简报与 Webhook。"""
        import time
        import uuid
        from .action_executor import ActionExecutor
        from .diagnosis_planning_service import DiagnosisPlanningService
        from .diagnosis_run_orchestrator import DiagnosisRunOrchestrator
        from .memory_candidate_extractor import MemoryCandidateExtractor
        from .report_writer import ReportWriter

        scope = DiagnosisScope(
            scope_type="pod",
            cluster_name=cluster,
            namespace=namespace,
            pod_name=pod,
        )
        problem = f"[主动异常预检] {rule_name}: {message}"
        session = self._session_store.create_session(
            int(user_id),
            "diagnosis",
            scope,
            problem,
            session_id=uuid.uuid4().hex[:16],
        )
        session_id = session["id"]
        orchestrator = DiagnosisRunOrchestrator(
            session_store=self._session_store,
            planning_service=DiagnosisPlanningService(session_store=self._session_store),
            action_executor=ActionExecutor(session_store=self._session_store),
            report_writer=ReportWriter(session_store=self._session_store, database=self._database),
            memory_extractor=MemoryCandidateExtractor(),
        )
        run_state = orchestrator.advance(session_id, int(user_id), trigger="start")
        brief = {
            "type": "proactive_diagnosis_brief",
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
            from backend.websocket_server import broadcast_to_all
            broadcast_to_all(brief)
        except Exception:
            pass
        try:
            bundle = self.get_evidence_bundle(session_id, int(user_id))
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

    def record_gc_facts(
        self,
        session_id: str,
        user_id: int,
        facts: Mapping[str, Any],
        *,
        log_path: str = "",
        run_id: str = "",
    ) -> dict[str, Any]:
        """将 /api/gc/analyze 解析出的结构化 GC 事实写入受治理 Evidence 事件流。"""
        import hashlib
        import uuid

        session = self._session_store.get_session(str(session_id), user_id=int(user_id))
        if not session:
            raise LookupError("session not found or not owned by user")
        scope = session.get("scope") if isinstance(session.get("scope"), dict) else {}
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
