"""Authoritative report context loading for persisted agent sessions."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Any, Mapping

from .contracts import (
    AgentEvent,
    CPU_EVIDENCE_TYPES,
    JVM_STEP_EVIDENCE_TYPES,
    CorrelationResult,
    CorrelationStatement,
    DiagnosisPlan,
    DiagnosisScope,
    Evidence,
)
from .correlation_analyzer import (
    CorrelationAnalyzer, enough_cpu_samples, unresolved_cpu_top_frame, unverified_cpu_hotspot_share,
)
from .evidence_collector import EvidenceCollector
from .session_store import AgentSessionStore, get_agent_session_store
from .scope_resolver import runtime_target_bound_to_scope


_CORRELATION_STATEMENT_KEYS = {
    "kind",
    "text",
    "evidence_ids",
    "supporting_evidence_ids",
    "contradicting_evidence_ids",
    "confidence",
    "hypothesis_id",
}
_CORRELATION_KEYS = {
    "plan_id",
    "scope_key",
    "facts",
    "inferences",
    "unresolved_items",
    "supported_hypotheses",
    "contradicted_hypotheses",
    "evidence_ids",
    "status",
}
_UNRESOLVED_KEYS = {"code", "hypothesis_id", "required_evidence", "evidence_ids", "field"}
_EXTERNAL_ANALYSIS_KEYS = {
    "agent_source",
    "agent_name",
    "summary",
    "root_cause",
    "hypotheses",
    "inferences",
    "recommendations",
    "supporting_evidence_ids",
    "unverified_evidence_ids",
    "requires_human_decision",
    "suggested_actions",
    "received_at",
}
_REPORTABLE_EVIDENCE_EVENT_TYPES = {"evidence", "failed", "error"}
_SUCCESS_EVENT_STATUSES = {"success", "completed"}
_FAILED_EVENT_STATUSES = {"failed", "error", "timeout", "unavailable", "partial"}
_NON_REPORTABLE_EVENT_STATUSES = {"cancelled", "running", "pending", "unknown"}
_FORBIDDEN_TEXT_MARKERS = (
    "stdout",
    "stderr",
    "prompt",
    "secret",
    "password",
    "authorization",
    "api_key",
    "reasoning",
    "token",
)


class ReportContextNotFound(LookupError):
    """The requested session is not visible to the owner."""


class ReportContextError(ValueError):
    """Persisted report context is missing, stale, or corrupt."""


def _canonical_evidence_status(value: Any, *, allow_observed: bool = False) -> str:
    if type(value) is not str:
        return ""
    status = value.strip().lower()
    if status in _SUCCESS_EVENT_STATUSES:
        return "success"
    if status in _FAILED_EVENT_STATUSES:
        return "failed"
    if allow_observed and status == "observed":
        return "success"
    return ""


@dataclass(frozen=True)
class ReportContext:
    session: dict[str, Any]
    events: tuple[dict[str, Any], ...]
    plan_event: dict[str, Any]
    plan: DiagnosisPlan
    hypotheses: tuple[dict[str, Any], ...]
    evidence: tuple[Evidence, ...]
    role_results: tuple[dict[str, Any], ...]
    external_analyses: tuple[dict[str, Any], ...]
    correlation: CorrelationResult


def _payload(event: Mapping[str, Any], error: str) -> dict[str, Any]:
    if event.get("payload_corrupt") or event.get("status") == "corrupt":
        raise ReportContextError(error)
    value = event.get("payload")
    if not isinstance(value, dict):
        raise ReportContextError(error)
    return value


def _safe_correlation_text(value: Any, limit: int = 1000) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > limit:
        raise ReportContextError("corrupt_correlation_payload")
    text = value.strip()
    lowered = text.casefold()
    if any(marker in lowered for marker in _FORBIDDEN_TEXT_MARKERS):
        raise ReportContextError("corrupt_correlation_payload")
    if re.search(r"(?i)\b(?:run|evidence)(?:[\s_-]?(?:id|ids))\b", text):
        raise ReportContextError("corrupt_correlation_payload")
    if re.search(r"(?i)\b(?:run|evidence)(?:[\s_-]?(?:id|ids))\s*[:=]", text):
        raise ReportContextError("corrupt_correlation_payload")
    if re.search(r"(?i)\b(?:run|evidence)[-_][a-z0-9][a-z0-9._-]*\b", text):
        raise ReportContextError("corrupt_correlation_payload")
    if re.search(r"(?i)(?:[a-z]:[\\/]|\\\\[^\\\s]+|(?:file|https?|ftp)://|(?<![a-z0-9._/-])/+([^\s/]+/+)+[^\s/]*)", text):
        raise ReportContextError("corrupt_correlation_payload")
    if re.search(r"(?i)\b(?:sk|ak|ghp|xox[baprs])-[a-z0-9_-]{8,}\b", text):
        raise ReportContextError("corrupt_correlation_payload")
    if "\x00" in text or any(ord(character) < 32 and character not in "\n\t" for character in text):
        raise ReportContextError("corrupt_correlation_payload")
    return text


def _bounded_anchor_ids(value: Any, evidence_ids: set[str], *, allow_empty: bool = True) -> list[str]:
    if not isinstance(value, list) or len(value) > 200:
        raise ReportContextError("corrupt_correlation_payload")
    result = []
    for item in value:
        if not isinstance(item, str) or not item.strip() or len(item) > 500 or item in result:
            raise ReportContextError("corrupt_correlation_payload")
        result.append(item.strip())
    if not allow_empty and not result:
        raise ReportContextError("corrupt_correlation_payload")
    if not set(result).issubset(evidence_ids):
        raise ReportContextError("corrupt_correlation_anchor")
    return result


def _plan_from_event(event: Mapping[str, Any], session_id: str, scope_key: str) -> DiagnosisPlan:
    payload = _payload(event, "corrupt_plan_payload")
    raw_plan = payload.get("plan") if isinstance(payload.get("plan"), dict) else payload
    try:
        plan = DiagnosisPlan.from_dict(raw_plan)
    except (TypeError, ValueError) as exc:
        raise ReportContextError("corrupt_plan_payload") from exc
    if plan.session_id != session_id or plan.status != "active":
        raise ReportContextError("current_plan_invalid")
    if plan.scope_key != scope_key:
        raise ReportContextError("current_plan_scope_mismatch")
    return plan


def load_current_plan(
    store: AgentSessionStore,
    session_id: str,
    user_id: int,
) -> tuple[dict[str, Any], list[dict[str, Any]], dict[str, Any], DiagnosisPlan]:
    session = store.get_session(session_id, user_id=user_id)
    if not session:
        raise ReportContextNotFound("session not found")
    if session.get("scope_corrupt"):
        raise ReportContextError("corrupt_session_scope")
    try:
        persisted_scope = DiagnosisScope.from_dict(session["scope"])
    except (TypeError, ValueError) as exc:
        raise ReportContextError("corrupt_session_scope") from exc
    current_plan_events = getattr(store, "list_current_plan_events", None)
    if callable(current_plan_events):
        events = current_plan_events(session_id, user_id=user_id)
        plan_event = next(
            (event for event in events if event.get("type") == "plan"),
            None,
        )
        if plan_event is None:
            raise ReportContextError("current_plan_missing")
        plan = _plan_from_event(plan_event, session_id, persisted_scope.stable_key())
        return session, events, plan_event, plan
    database = getattr(store, "_db", None)
    plan_event = None
    if database is not None and hasattr(database, "fetch_one"):
        row = database.fetch_one(
            """SELECT e.* FROM agent_events e
               JOIN agent_sessions s ON s.id = e.session_id
               WHERE e.session_id = ? AND s.user_id = ? AND e.event_type = 'plan'
               ORDER BY e.sequence_no DESC LIMIT 1""",
            (session_id, user_id),
        )
        if row:
            plan_event = store._event_from_row(row)
    if plan_event is None:
        events = _list_all_events(store, session_id, user_id)
        plan_event = next((event for event in reversed(events) if event.get("type") == "plan"), None)
    if plan_event is None:
        raise ReportContextError("current_plan_missing")
    plan = _plan_from_event(plan_event, session_id, persisted_scope.stable_key())
    plan_sequence = int(plan_event.get("sequence_no") or 0)
    events = [plan_event]
    events.extend(
        _list_all_events(
            store,
            session_id,
            user_id,
            after_sequence=plan_sequence,
        )
    )
    return session, events, plan_event, plan


def _list_all_events(
    store: AgentSessionStore,
    session_id: str,
    user_id: int,
    *,
    after_sequence: int = 0,
    page_size: int = 5000,
) -> list[dict[str, Any]]:
    events = []
    cursor = max(0, int(after_sequence))
    while True:
        batch = store.list_events(
            session_id,
            user_id=user_id,
            after_sequence=cursor,
            limit=page_size,
        )
        if not batch:
            return events
        events.extend(batch)
        next_cursor = int(batch[-1].get("sequence_no") or cursor)
        if next_cursor <= cursor or len(batch) < page_size:
            return events
        cursor = next_cursor


def _events_before_plan(store: AgentSessionStore, session_id: str, user_id: int, plan_sequence: int) -> list[dict[str, Any]]:
    database = getattr(store, "_db", None)
    if database is not None and hasattr(database, "fetch_all"):
        rows = database.fetch_all(
            """SELECT e.* FROM agent_events e
               JOIN agent_sessions s ON s.id = e.session_id
               WHERE e.session_id = ? AND s.user_id = ? AND e.sequence_no <= ?
               ORDER BY e.sequence_no ASC""",
            (session_id, user_id, plan_sequence),
        )
        return [store._event_from_row(row) for row in rows]
    return [
        event
        for event in _list_all_events(store, session_id, user_id)
        if int(event.get("sequence_no") or 0) <= plan_sequence
    ]


def load_hypotheses(plan_event: Mapping[str, Any], plan: DiagnosisPlan) -> list[dict[str, Any]]:
    payload = _payload(plan_event, "corrupt_plan_payload")
    explicit = payload.get("hypotheses")
    if isinstance(explicit, list):
        result = []
        for item in explicit:
            if not isinstance(item, dict):
                raise ReportContextError("corrupt_plan_hypotheses")
            result.append(dict(item))
        return result
    hypotheses: dict[str, dict[str, Any]] = {}
    for step in plan.steps:
        hypothesis_id = str(getattr(step, "hypothesis_id", "") or "").strip()
        if not hypothesis_id:
            continue
        entry = hypotheses.setdefault(
            hypothesis_id,
            {"hypothesis_id": hypothesis_id, "title": hypothesis_id, "required_evidence": []},
        )
        # Several plan steps may serve one hypothesis; the analyzer treats required_evidence
        # as a closed set, so it must list every type the plan set out to collect.
        for expected in getattr(step, "evidence_expectation", ()) or ():
            if expected not in entry["required_evidence"]:
                entry["required_evidence"].append(expected)
    return [hypotheses[key] for key in sorted(hypotheses)]


def load_evidence(
    events: list[dict[str, Any]],
    plan_event: Mapping[str, Any],
    plan: DiagnosisPlan,
    session_id: str,
    *,
    scope: DiagnosisScope,
) -> list[Evidence]:
    plan_sequence = int(plan_event.get("sequence_no") or 0)
    steps_by_pair = {}
    for step in plan.steps:
        pair = (str(step.action_id), str(step.plan_step_id))
        if pair in steps_by_pair:
            raise ReportContextError("current_plan_invalid")
        steps_by_pair[pair] = step
    action_ids = {pair[0] for pair in steps_by_pair}
    evidence: list[Evidence] = []
    for event in events:
        if int(event.get("sequence_no") or 0) <= plan_sequence:
            continue
        event_type = str(event.get("type") or event.get("event_type") or "").strip().lower()
        if event_type not in _REPORTABLE_EVIDENCE_EVENT_TYPES:
            continue
        if event.get("session_id") != session_id:
            raise ReportContextError("corrupt_evidence_anchor")
        payload = _payload(event, "corrupt_evidence_payload")
        event_status = str(event.get("status") or "unknown").strip().lower()
        if event_status in _NON_REPORTABLE_EVENT_STATUSES:
            continue
        if event_status in _SUCCESS_EVENT_STATUSES:
            expected_evidence_status = "success"
        elif event_status in _FAILED_EVENT_STATUSES:
            expected_evidence_status = "failed"
        else:
            continue
        if event_type in {"failed", "error"} and expected_evidence_status != "failed":
            raise ReportContextError("corrupt_evidence_status")
        if event_type in {"failed", "error"} and "evidence_items" not in payload:
            continue
        payload_status_present = "status" in payload
        payload_status = payload.get("status")
        event_plan_id = str(payload.get("plan_id") or "").strip()
        if event_plan_id != plan.plan_id:
            continue
        event_run_id = str(event.get("run_id") or "").strip()
        payload_run_id = str(payload.get("run_id") or "").strip()
        event_action_id = str(event.get("action_id") or payload.get("action_id") or "").strip()
        if event_action_id not in action_ids:
            raise ReportContextError("corrupt_evidence_anchor")
        event_plan_step_id = str(event.get("plan_step_id") or payload.get("plan_step_id") or "").strip()
        event_step = steps_by_pair.get((event_action_id, event_plan_step_id))
        if event_step is None:
            raise ReportContextError("corrupt_evidence_anchor")
        event_role_key = str(event.get("role_key") or payload.get("role_key") or "").strip()
        event_hypothesis_id = str(event.get("hypothesis_id") or payload.get("hypothesis_id") or "").strip()
        if event_role_key and event_role_key != str(event_step.role_key):
            raise ReportContextError("corrupt_evidence_anchor")
        if event_hypothesis_id and event_hypothesis_id != str(event_step.hypothesis_id):
            raise ReportContextError("corrupt_evidence_anchor")
        raw_items = payload.get("evidence_items")
        if not isinstance(raw_items, list):
            raise ReportContextError("corrupt_evidence_payload")
        for raw_item in raw_items:
            try:
                item = Evidence.from_dict(raw_item)
            except (TypeError, ValueError) as exc:
                raise ReportContextError("corrupt_evidence_payload") from exc
            if item.session_id != session_id or item.plan_id != plan.plan_id:
                raise ReportContextError("corrupt_evidence_anchor")
            run_ids = {run_id for run_id in (item.run_id, event_run_id, payload_run_id) if run_id}
            if item.evidence_type in CPU_EVIDENCE_TYPES and not (
                item.run_id and item.run_id == event_run_id == payload_run_id
            ):
                raise ReportContextError("corrupt_evidence_run_anchor")
            if len(run_ids) > 1:
                raise ReportContextError("corrupt_evidence_run_anchor")
            compatible_observation = (
                expected_evidence_status == "success"
                and item.status == "observed"
                and item.evidence_type not in CPU_EVIDENCE_TYPES
            )
            compatible_failure = (
                expected_evidence_status == "failed"
                and item.status in _FAILED_EVENT_STATUSES
            )
            if item.status != expected_evidence_status and not compatible_observation and not compatible_failure:
                raise ReportContextError("corrupt_evidence_status")
            if payload_status_present:
                canonical_payload_status = _canonical_evidence_status(
                    payload_status,
                    allow_observed=item.evidence_type not in CPU_EVIDENCE_TYPES,
                )
                canonical_item_status = _canonical_evidence_status(
                    item.status,
                    allow_observed=item.evidence_type not in CPU_EVIDENCE_TYPES,
                )
                if not canonical_payload_status or not (
                    canonical_payload_status == expected_evidence_status == canonical_item_status
                ):
                    raise ReportContextError("corrupt_evidence_status")
            step = steps_by_pair.get((item.action_id, item.plan_step_id))
            if step is None or item.action_id != event_action_id or item.plan_step_id != event_plan_step_id:
                raise ReportContextError("corrupt_evidence_anchor")
            if item.scope_snapshot.get("scope_key") != plan.scope_key:
                raise ReportContextError("corrupt_evidence_scope")
            if not runtime_target_bound_to_scope(scope, item.target_snapshot):
                raise ReportContextError("corrupt_evidence_scope")
            if item.role_key != str(step.role_key) or item.hypothesis_id != str(step.hypothesis_id):
                raise ReportContextError("corrupt_evidence_anchor")
            expected_cpu_type = JVM_STEP_EVIDENCE_TYPES.get(item.plan_step_id)
            if expected_cpu_type and item.evidence_type != expected_cpu_type:
                raise ReportContextError("corrupt_evidence_anchor")
            evidence.append(item)
    try:
        normalized = EvidenceCollector.dedupe(evidence)
    except (TypeError, ValueError) as exc:
        raise ReportContextError("corrupt_evidence_payload") from exc
    normalized.sort(key=lambda item: (item.evidence_id, item.provenance_hash))
    return normalized


def load_role_results(events: list[dict[str, Any]], plan_event: Mapping[str, Any]) -> list[dict[str, Any]]:
    plan_sequence = int(plan_event.get("sequence_no") or 0)
    results = []
    for event in events:
        if int(event.get("sequence_no") or 0) > plan_sequence or event.get("type") != "role_result":
            continue
        payload = _payload(event, "corrupt_role_result")
        results.append(
            {
                "role_key": str(event.get("role_key") or payload.get("role_key") or "")[:120],
                "status": str(event.get("status") or "")[:40],
                "hypotheses": payload.get("hypotheses") if isinstance(payload.get("hypotheses"), list) else [],
            }
        )
    return results


def _external_analysis_ids(value: Any) -> list[str]:
    if not isinstance(value, list) or len(value) > 200:
        raise ReportContextError("corrupt_external_analysis")
    result = []
    for item in value:
        if not isinstance(item, str) or not item.strip() or len(item) > 500 or item in result:
            raise ReportContextError("corrupt_external_analysis")
        result.append(item.strip())
    return result


def load_external_analyses(
    events: list[dict[str, Any]],
    plan_event: Mapping[str, Any],
    evidence: list[Evidence],
) -> list[dict[str, Any]]:
    plan_sequence = int(plan_event.get("sequence_no") or 0)
    evidence_ids = {item.evidence_id for item in evidence}
    analyses = []
    for event in events:
        if int(event.get("sequence_no") or 0) <= plan_sequence or event.get("type") != "external_analysis":
            continue
        if event.get("status") != "completed":
            raise ReportContextError("corrupt_external_analysis")
        payload = _payload(event, "corrupt_external_analysis")
        if set(payload) != _EXTERNAL_ANALYSIS_KEYS:
            raise ReportContextError("corrupt_external_analysis")
        source = payload.get("agent_source")
        if source not in {"builtin", "external_mcp", "frontend_llm"}:
            raise ReportContextError("corrupt_external_analysis")
        agent_name = _safe_correlation_text(payload.get("agent_name"), 120)
        summary = payload.get("summary")
        root_cause = payload.get("root_cause")
        if summary:
            summary = _safe_correlation_text(summary, 2000)
        if root_cause:
            root_cause = _safe_correlation_text(root_cause, 1000)
        cited_ids = _external_analysis_ids(payload.get("supporting_evidence_ids"))
        unverified_ids = _external_analysis_ids(payload.get("unverified_evidence_ids"))
        verified_ids = [item for item in cited_ids if item in evidence_ids]
        unverified_ids.extend(item for item in cited_ids if item not in evidence_ids and item not in unverified_ids)
        received_at = payload.get("received_at")
        if not isinstance(received_at, str) or len(received_at) > 100:
            raise ReportContextError("corrupt_external_analysis")
        if type(payload.get("requires_human_decision")) is not bool:
            raise ReportContextError("corrupt_external_analysis")
        analyses.append({
            "event_id": str(event.get("id") or "")[:200],
            "agent_source": source,
            "agent_name": agent_name,
            "summary": summary or "",
            "root_cause": root_cause or "",
            "hypotheses": payload.get("hypotheses") if isinstance(payload.get("hypotheses"), list) else [],
            "inferences": payload.get("inferences") if isinstance(payload.get("inferences"), list) else [],
            "supporting_evidence_ids": verified_ids,
            "unverified_evidence_ids": unverified_ids,
            "requires_human_decision": payload["requires_human_decision"],
            "received_at": received_at,
        })
    return analyses


def _statement(value: Any, expected_kind: str, evidence_ids: set[str]) -> CorrelationStatement:
    if not isinstance(value, dict) or set(value) != _CORRELATION_STATEMENT_KEYS:
        raise ReportContextError("corrupt_correlation_payload")
    text = value.get("text")
    ids = value.get("evidence_ids")
    if not isinstance(text, str) or not text.strip() or not isinstance(ids, list):
        raise ReportContextError("corrupt_correlation_payload")
    normalized_ids = tuple(_bounded_anchor_ids(ids, evidence_ids, allow_empty=False))
    if not normalized_ids:
        raise ReportContextError("corrupt_correlation_anchor")
    confidence = value.get("confidence", 0)
    if type(confidence) is not int or confidence < 0 or confidence > 100:
        raise ReportContextError("corrupt_correlation_payload")
    kind = value.get("kind")
    if kind != expected_kind:
        raise ReportContextError("corrupt_correlation_payload")
    hypothesis_id = value.get("hypothesis_id")
    if not isinstance(hypothesis_id, str) or len(hypothesis_id) > 120 or any(ord(character) < 32 for character in hypothesis_id):
        raise ReportContextError("corrupt_correlation_payload")
    supporting_ids = tuple(_bounded_anchor_ids(value["supporting_evidence_ids"], evidence_ids))
    contradicting_ids = tuple(_bounded_anchor_ids(value["contradicting_evidence_ids"], evidence_ids))
    return CorrelationStatement(
        kind=expected_kind,
        text=_safe_correlation_text(text),
        evidence_ids=normalized_ids,
        supporting_evidence_ids=supporting_ids,
        contradicting_evidence_ids=contradicting_ids,
        confidence=confidence,
        hypothesis_id=hypothesis_id,
    )


def _hypothesis_ids(value: Any, hypothesis_ids: set[str]) -> tuple[str, ...]:
    if not isinstance(value, list) or len(value) > 100:
        raise ReportContextError("corrupt_correlation_payload")
    if any(not isinstance(item, str) or not item.strip() for item in value):
        raise ReportContextError("corrupt_correlation_payload")
    normalized = [item.strip() for item in value]
    if len(set(normalized)) != len(normalized) or not set(normalized).issubset(hypothesis_ids):
        raise ReportContextError("corrupt_correlation_anchor")
    return tuple(normalized)


def _unresolved_item(value: Any, evidence_ids: set[str]) -> dict[str, Any]:
    if not isinstance(value, dict) or not set(value).issubset(_UNRESOLVED_KEYS) or "code" not in value:
        raise ReportContextError("corrupt_correlation_payload")
    normalized: dict[str, Any] = {}
    for key, field in value.items():
        if key == "evidence_ids":
            normalized[key] = _bounded_anchor_ids(field, evidence_ids)
        elif key == "required_evidence":
            if not isinstance(field, list) or len(field) > 100 or any(not isinstance(item, str) or not item.strip() for item in field):
                raise ReportContextError("corrupt_correlation_payload")
            normalized[key] = tuple(_safe_correlation_text(item, 300) for item in field)
        elif not isinstance(field, str) or not field.strip() or len(field) > 300:
            raise ReportContextError("corrupt_correlation_payload")
        else:
            normalized[key] = _safe_correlation_text(field, 300)
    return normalized


def _persisted_correlation(
    events: list[dict[str, Any]],
    plan_event: Mapping[str, Any],
    plan: DiagnosisPlan,
    evidence: list[Evidence],
    hypotheses: list[dict[str, Any]],
    *,
    scope: DiagnosisScope,
) -> CorrelationResult | None:
    plan_sequence = int(plan_event.get("sequence_no") or 0)
    evidence_ids = {item.evidence_id for item in evidence}
    for event in reversed(events):
        if int(event.get("sequence_no") or 0) <= plan_sequence or event.get("type") != "correlation":
            continue
        payload = _payload(event, "corrupt_correlation_payload")
        if set(payload) != _CORRELATION_KEYS:
            raise ReportContextError("corrupt_correlation_payload")
        if str(payload.get("plan_id") or "").strip() != plan.plan_id:
            continue
        if event.get("session_id") != plan.session_id:
            raise ReportContextError("corrupt_correlation_anchor")
        if str(payload.get("scope_key") or "").strip() != plan.scope_key:
            raise ReportContextError("corrupt_correlation_anchor")
        persisted_ids = payload.get("evidence_ids")
        if not isinstance(persisted_ids, list):
            raise ReportContextError("corrupt_correlation_anchor")
        if persisted_ids != sorted(evidence_ids):
            correlation_sequence = int(event.get("sequence_no") or 0)
            prior_events = [
                item for item in events
                if int(item.get("sequence_no") or 0) < correlation_sequence
            ]
            prior_evidence = load_evidence(prior_events, plan_event, plan, plan.session_id, scope=scope)
            if persisted_ids != sorted(item.evidence_id for item in prior_evidence):
                raise ReportContextError("corrupt_correlation_anchor")
            # New evidence legitimately makes an otherwise valid persisted correlation stale.
            return None
        hypothesis_ids = {str(item.get("hypothesis_id") or "") for item in hypotheses if isinstance(item, dict)}
        facts_payload = payload.get("facts")
        inferences_payload = payload.get("inferences")
        if not isinstance(facts_payload, list) or not isinstance(inferences_payload, list):
            raise ReportContextError("corrupt_correlation_payload")
        facts = tuple(_statement(item, "fact", evidence_ids) for item in facts_payload)
        inferences = tuple(_statement(item, "inference", evidence_ids) for item in inferences_payload)
        unresolved = payload.get("unresolved_items", [])
        if not isinstance(unresolved, list):
            raise ReportContextError("corrupt_correlation_payload")
        normalized_unresolved = [_unresolved_item(item, evidence_ids) for item in unresolved]
        supported = payload.get("supported_hypotheses", [])
        contradicted = payload.get("contradicted_hypotheses", [])
        supported_ids = _hypothesis_ids(supported, hypothesis_ids)
        contradicted_ids = _hypothesis_ids(contradicted, hypothesis_ids)
        status = payload.get("status")
        if status not in {"empty", "complete", "needs_evidence", "conflict"}:
            raise ReportContextError("corrupt_correlation_payload")
        if event.get("status") != status:
            raise ReportContextError("corrupt_correlation_anchor")
        return CorrelationResult(
            facts=facts,
            inferences=inferences,
            unresolved_items=tuple(normalized_unresolved),
            supported_hypotheses=supported_ids,
            contradicted_hypotheses=contradicted_ids,
            evidence_ids=tuple(sorted(evidence_ids)),
            scope_key=str(payload.get("scope_key") or plan.scope_key),
            status=status,
        )
    return None


class ReportContextLoader:
    def __init__(self, session_store=None, correlation_analyzer=None):
        self.session_store = session_store or get_agent_session_store()
        self.correlation_analyzer = correlation_analyzer or CorrelationAnalyzer()

    def load(self, session_id: str, user_id: int) -> ReportContext:
        session, events, plan_event, plan = load_current_plan(self.session_store, session_id, user_id)
        current_scope = DiagnosisScope.from_dict(session["scope"])
        hypotheses = load_hypotheses(plan_event, plan)
        evidence = load_evidence(events, plan_event, plan, session_id, scope=DiagnosisScope.from_dict(session["scope"]))
        history_events = _events_before_plan(self.session_store, session_id, user_id, int(plan_event.get("sequence_no") or 0))
        role_results = load_role_results(history_events + [plan_event], plan_event)
        external_analyses = load_external_analyses(events, plan_event, evidence)
        correlation = _persisted_correlation(events, plan_event, plan, evidence, hypotheses, scope=current_scope)
        # Persisted analyses may predate the sample-count or symbol-availability gate.
        # Re-evaluate limited profiles without changing historical reports or duplicating identical events.
        limited = any(item.evidence_type == "cpu_profile" and item.status in {"success", "observed"}
                      and (not enough_cpu_samples(item) or unresolved_cpu_top_frame(item)
                           or unverified_cpu_hotspot_share(item))
                      for item in evidence)
        previous = correlation
        if correlation is None or limited:
            correlation = self.correlation_analyzer.analyze(
                {"scope_key": plan.scope_key},
                hypotheses,
                evidence,
            )
        if previous is None or correlation.to_dict() != previous.to_dict():
            self.session_store.append_event(
                session_id,
                AgentEvent(
                    "correlation",
                    {"plan_id": plan.plan_id, "scope_key": plan.scope_key, **correlation.to_dict()},
                    session_id=session_id,
                    status=correlation.status,
                ),
                user_id=user_id,
            )
        return ReportContext(
            session=session,
            events=tuple(events),
            plan_event=plan_event,
            plan=plan,
            hypotheses=tuple(hypotheses),
            evidence=tuple(evidence),
            role_results=tuple(role_results),
            external_analyses=tuple(external_analyses),
            correlation=correlation,
        )


def stable_scope_snapshot(scope: Mapping[str, Any]) -> dict[str, Any]:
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
