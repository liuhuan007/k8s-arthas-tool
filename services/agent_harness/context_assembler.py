from __future__ import annotations

import inspect
from copy import deepcopy
from typing import Any, Mapping, Optional

from .contracts import (
    ContextBundle,
    DiagnosisScope,
    sanitize_model_analysis,
    sanitize_problem_text,
)
from .problem_analyzer import ProblemAnalyzer
from .knowledge_context_loader import KnowledgeContextLoader
from .ontology_graph import OntologyGraphBuilder
from .scope_resolver import ScopeResolver
from .session_store import AgentSessionStore, get_agent_session_store


class ContextAssembler:
    def __init__(
        self,
        scope_resolver: Optional[ScopeResolver] = None,
        problem_analyzer: Optional[ProblemAnalyzer] = None,
        session_store: Optional[AgentSessionStore] = None,
        max_event_summaries: int = 20,
        memory_root: Any = None,
        database: Any = None,
        knowledge_loader: Optional[KnowledgeContextLoader] = None,
        ontology_graph_builder: Optional[OntologyGraphBuilder] = None,
    ) -> None:
        self._scope_resolver = scope_resolver or ScopeResolver()
        self._problem_analyzer = problem_analyzer or ProblemAnalyzer()
        self._session_store = session_store
        self._max_event_summaries = max(1, min(int(max_event_summaries), 100))
        resolved_database = database or getattr(session_store, "_db", None)
        self._knowledge_loader = knowledge_loader or KnowledgeContextLoader(
            memory_root=memory_root,
            database=resolved_database,
        )
        self._ontology_graph_builder = ontology_graph_builder or OntologyGraphBuilder()

    def assemble(
        self,
        scope: DiagnosisScope,
        problem: Any,
        user_id: int,
        session_id: Optional[str] = None,
    ) -> ContextBundle:
        stable_scope = self._validate_scope(scope)
        session = self._load_session(session_id, user_id)
        if session:
            if session.get("scope_corrupt"):
                raise ValueError("session scope is corrupt")
            persisted_scope = self._validate_scope(DiagnosisScope.from_dict(session["scope"]))
            if persisted_scope.stable_key() != stable_scope.stable_key():
                raise ValueError("stable scope cannot be replaced")
            if str(session.get("status") or "active").lower() == "closed":
                raise ValueError("session is closed")
            stable_scope = persisted_scope
            session_id = str(session.get("id") or session.get("session_id") or session_id or "")
            if not self._problem_text(problem):
                problem = session.get("problem") or session.get("problem_text") or ""

        refreshed_scope = self._scope_resolver.resolve(stable_scope, int(user_id))
        refreshed_scope = self._validate_scope(refreshed_scope)
        if refreshed_scope.stable_key() != stable_scope.stable_key():
            raise ValueError("scope resolver changed stable scope")

        problem_text = self._problem_text(problem)
        analysis = self._analyze(problem_text, refreshed_scope)
        events = self._recent_events(session_id, int(user_id)) if session_id else []
        event_summaries, previous_hypotheses, previous_plans = self._summarize_events(events)
        retrieved_context = dict(self._load_knowledge_context(stable_scope, int(user_id), analysis))
        retrieved_context["ontology_graph"] = self._ontology_graph_builder.build(
            problem=problem_text,
            scope=stable_scope,
            problem_analysis=analysis,
            retrieved_context=retrieved_context,
            event_summaries=event_summaries,
            previous_hypotheses=previous_hypotheses,
            previous_plan_summaries=previous_plans,
        )

        scope_payload = stable_scope.to_dict()
        scope_payload["runtime_target"] = {}
        runtime_target = deepcopy(refreshed_scope.runtime_target)
        return ContextBundle(
            session_id=str(session_id or ""),
            user_id=int(user_id),
            scope=scope_payload,
            runtime_target=runtime_target,
            scope_key=stable_scope.stable_key(),
            problem=problem_text,
            scene=str((session or {}).get("scene") or "diagnosis"),
            problem_analysis=analysis,
            event_summaries=tuple(event_summaries),
            previous_hypotheses=tuple(previous_hypotheses),
            previous_plan_summaries=tuple(previous_plans),
            retrieved_context=retrieved_context,
            metadata={"event_count": len(event_summaries)},
        )

    def _load_session(self, session_id: Optional[str], user_id: int) -> dict[str, Any]:
        if not session_id:
            return {}
        store = self._session_store or get_agent_session_store()
        session = store.get_session(str(session_id), user_id=int(user_id))
        if not session:
            raise PermissionError("session not found or not owned by user")
        return deepcopy(session)

    def _load_knowledge_context(
        self,
        scope: DiagnosisScope,
        user_id: int,
        problem_analysis: Mapping[str, Any],
    ) -> Mapping[str, Any]:
        load = getattr(self._knowledge_loader, "load", None)
        if load is None:
            raise ValueError("knowledge context loader is required")
        parameters = inspect.signature(load).parameters
        kwargs = {}
        if "problem_analysis" in parameters:
            kwargs["problem_analysis"] = problem_analysis
        result = load(scope, user_id, **kwargs)
        if not isinstance(result, Mapping):
            raise ValueError("knowledge context loader returned an invalid result")
        return result

    def _recent_events(self, session_id: str, user_id: int) -> list[dict[str, Any]]:
        store = self._session_store or get_agent_session_store()
        events = store.list_recent_events(
            session_id,
            user_id=user_id,
            limit=self._max_event_summaries,
        )
        return [deepcopy(event) for event in events[-self._max_event_summaries :]]

    def _analyze(self, problem: str, scope: DiagnosisScope) -> dict[str, Any]:
        analyzer = self._problem_analyzer
        analyze = getattr(analyzer, "analyze", None)
        if analyze is None:
            raise ValueError("problem analyzer is required")
        parameters = inspect.signature(analyze).parameters
        kwargs = {}
        if "scope" in parameters:
            kwargs["scope"] = scope
        if "context" in parameters:
            kwargs["context"] = {"scope": scope.to_dict()}
        result = analyze(problem, **kwargs)
        if not isinstance(result, Mapping):
            raise ValueError("problem analyzer returned an invalid result")
        sanitized = sanitize_model_analysis(dict(result))
        return deepcopy(sanitized if isinstance(sanitized, dict) else {})

    @staticmethod
    def _validate_scope(scope: DiagnosisScope) -> DiagnosisScope:
        if not isinstance(scope, DiagnosisScope):
            raise ValueError("scope must be a DiagnosisScope")
        return DiagnosisScope.from_dict(scope.to_dict())

    @staticmethod
    def _problem_text(problem: Any) -> str:
        return sanitize_problem_text(problem)

    def _summarize_events(self, events: list[dict[str, Any]]):
        summaries = []
        hypotheses = []
        plans = []
        for event in events:
            summary = self._event_summary(event)
            summaries.append(summary)
            payload = event.get("payload") if isinstance(event.get("payload"), dict) else {}
            event_type = str(event.get("type") or event.get("event_type") or "")
            if event_type == "analysis":
                for hypothesis in payload.get("hypotheses") or []:
                    if not isinstance(hypothesis, dict):
                        continue
                    item = {
                        "hypothesis_id": str(hypothesis.get("hypothesis_id") or ""),
                        "title": str(hypothesis.get("title") or "")[:240],
                        "confidence": hypothesis.get("confidence", 0),
                    }
                    if item["hypothesis_id"] or item["title"]:
                        hypotheses.append(item)
            if event_type == "plan":
                plan = payload.get("plan") if isinstance(payload.get("plan"), dict) else payload
                plan_summary = {
                    "plan_id": str(plan.get("plan_id") or ""),
                    "version": plan.get("version", 1),
                    "status": str(plan.get("status") or ""),
                    "action_ids": [
                        str(step.get("action_id") or "")
                        for step in (plan.get("steps") or [])
                        if isinstance(step, dict) and step.get("action_id")
                    ][:20],
                }
                if plan_summary["plan_id"]:
                    plans.append(plan_summary)
        return summaries[-self._max_event_summaries :], hypotheses[-20:], plans[-10:]

    @staticmethod
    def _event_summary(event: Mapping[str, Any]) -> dict[str, Any]:
        event_type = str(event.get("type") or event.get("event_type") or "unknown")
        if event.get("payload_corrupt") or event.get("status") == "corrupt":
            return {
                "sequence_no": int(event.get("sequence_no") or 0),
                "type": event_type,
                "status": "corrupt_payload",
            }
        summary = {
            "sequence_no": int(event.get("sequence_no") or 0),
            "type": event_type,
            "status": str(event.get("status") or ""),
        }
        for key in ("role_key", "hypothesis_id", "plan_step_id", "action_id"):
            value = event.get(key)
            if value:
                summary[key] = str(value)
        payload = event.get("payload") if isinstance(event.get("payload"), dict) else {}
        if event_type == "message" and payload.get("role") in {"user", "assistant"}:
            content = payload.get("content")
            if isinstance(content, str):
                summary["content_preview"] = sanitize_problem_text(content)[:240]
        elif event_type == "analysis":
            symptom = payload.get("symptom")
            if isinstance(symptom, dict) and symptom.get("type"):
                summary["symptom"] = str(symptom["type"])
            summary["hypothesis_count"] = len(
                [item for item in payload.get("hypotheses", []) if isinstance(item, dict)]
            )
        elif event_type == "plan":
            plan = payload.get("plan") if isinstance(payload.get("plan"), dict) else payload
            summary["plan_id"] = str(plan.get("plan_id") or "")
            summary["step_count"] = len(plan.get("steps") or [])
        return summary
