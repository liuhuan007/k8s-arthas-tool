from __future__ import annotations

from dataclasses import dataclass, replace
import hashlib
import json
import time
import uuid
from typing import Any, Callable, Mapping, Optional

from .contracts import (
    AgentEvent,
    ContextBundle,
    DiagnosisPlan,
    DiagnosisScope,
    Evidence,
    sanitize_model_analysis,
)
from .report_context import ReportContextError, load_current_plan
from .scope_resolver import ScopeResolver


@dataclass(frozen=True)
class DiagnosisPlanningResult:
    plan: DiagnosisPlan
    runtime_scope: DiagnosisScope
    context: Optional[ContextBundle] = None
    tasks: tuple[Any, ...] = ()
    role_results: tuple[Any, ...] = ()
    created: bool = False


class PlanGenerationInProgress(RuntimeError):
    pass


class DiagnosisPlanningService:
    def __init__(
        self,
        *,
        session_store: Any,
        scope_resolver: Optional[ScopeResolver] = None,
        role_registry: Any = None,
        context_assembler_factory: Optional[Callable[..., Any]] = None,
        coordinator_factory: Optional[Callable[..., Any]] = None,
        capability_registry_factory: Optional[Callable[..., Any]] = None,
        planner_factory: Optional[Callable[..., Any]] = None,
    ) -> None:
        from backend.agent.diagnosis_role_registry import get_default_diagnosis_role_registry
        from .agent_coordinator_factory import build_agent_coordinator
        from .capability_registry import get_default_capability_registry
        from .context_assembler import ContextAssembler
        from .diagnosis_planner import DiagnosisPlanner

        self._session_store = session_store
        self._scope_resolver = scope_resolver or ScopeResolver()
        self._role_registry = role_registry or get_default_diagnosis_role_registry()
        self._context_assembler_factory = context_assembler_factory or ContextAssembler
        self._coordinator_factory = coordinator_factory or build_agent_coordinator
        self._capability_registry_factory = capability_registry_factory or get_default_capability_registry
        self._planner_factory = planner_factory or DiagnosisPlanner

    def ensure_plan(
        self,
        session_id: str,
        user_id: int,
        *,
        selected_role_key: Optional[str] = None,
        replan_evidence_ids: tuple[str, ...] = (),
    ) -> DiagnosisPlanningResult:
        cleaned_evidence_ids = [str(item).strip() for item in replan_evidence_ids if str(item).strip()]
        if len(cleaned_evidence_ids) != len(set(cleaned_evidence_ids)):
            raise ValueError("duplicate replan evidence ids")
        normalized_evidence_ids = tuple(sorted(cleaned_evidence_ids))
        replan_key = ""
        base_version = 0
        base_plan_id = ""
        if normalized_evidence_ids:
            replan_key = hashlib.sha256(
                json.dumps(normalized_evidence_ids, separators=(",", ":")).encode("utf-8")
            ).hexdigest()
        try:
            session, _, plan_event, plan = load_current_plan(
                self._session_store,
                session_id,
                int(user_id),
            )
        except ReportContextError as exc:
            if str(exc) != "current_plan_missing":
                raise
            session = self._session_store.get_session(session_id, user_id=int(user_id))
            if not session:
                raise PermissionError("session not found or not owned by user")
            plan = None
            plan_event = {}
        if normalized_evidence_ids:
            self._validate_replan_evidence(session, plan, plan_event, normalized_evidence_ids)
        if plan is not None:
            if not replan_key:
                if selected_role_key and selected_role_key not in {step.role_key for step in plan.steps}:
                    raise ReportContextError("current_plan_role_mismatch")
                scope = DiagnosisScope.from_dict(session["scope"])
                runtime_scope = self._scope_resolver.resolve(scope, int(user_id))
                return DiagnosisPlanningResult(
                    plan=plan,
                    runtime_scope=runtime_scope,
                    created=False,
                )
            metadata = plan.metadata if isinstance(plan.metadata, Mapping) else {}
            base_version = int(plan.version)
            base_plan_id = plan.plan_id
            if metadata.get("replan_key") == replan_key:
                scope = DiagnosisScope.from_dict(session["scope"])
                runtime_scope = self._scope_resolver.resolve(scope, int(user_id))
                return DiagnosisPlanningResult(plan=plan, runtime_scope=runtime_scope, created=False)

        claim_method = getattr(self._session_store, "claim_plan_generation", None)
        if callable(claim_method):
            claim = claim_method(
                session_id,
                int(user_id),
                AgentEvent(
                    "plan_start",
                    {
                        "selected_role_key": str(selected_role_key or ""),
                        "replan_key": replan_key,
                        "replan_evidence_ids": list(normalized_evidence_ids),
                    },
                    status="running",
                ),
            )
            claim_status = str(claim.get("status") or "")
            if claim_status == "existing_plan":
                return self._wait_for_plan(
                    session_id, int(user_id), selected_role_key,
                    timeout_seconds=0, replan_key=replan_key,
                )
            if claim_status == "in_progress":
                return self._wait_for_plan(
                    session_id, int(user_id), selected_role_key,
                    replan_key=replan_key,
                )
            if claim_status != "claimed":
                raise PermissionError("session cannot claim diagnosis planning")

        session = self._session_store.get_session(session_id, user_id=int(user_id))
        if not session:
            raise PermissionError("session not found or not owned by user")
        if session.get("scope_corrupt"):
            raise ReportContextError("corrupt_session_scope")
        if str(session.get("status") or "active").lower() == "closed":
            raise ReportContextError("session_closed")
        try:
            persisted_scope = DiagnosisScope.from_dict(session["scope"])
            problem = str(session.get("problem") or "").strip()
            context = self._context_assembler_factory(
                session_store=self._session_store,
                scope_resolver=self._scope_resolver,
            ).assemble(
                persisted_scope,
                problem,
                int(user_id),
                session_id=session_id,
            )
            coordinator = self._coordinator_factory(
                role_registry=self._role_registry,
                session_store=self._session_store,
            )
            tasks = coordinator.coordinate(context, selected_role_key=selected_role_key)
            for task in tasks:
                self._session_store.append_event(
                    session_id,
                    AgentEvent(
                        "role_start",
                        {"task_id": task.id, "role_key": task.role_key, "status": "running"},
                        status="running",
                        role_key=task.role_key,
                        round_index=0,
                    ),
                    user_id=int(user_id),
                )
            role_results = coordinator.run(context, tasks)
            for result in role_results:
                payload = sanitize_model_analysis(result.to_dict())
                payload = payload if isinstance(payload, dict) else {}
                payload.pop("model_metadata", None)
                if result.status == "failed":
                    payload["error"] = "Diagnosis role analysis failed"
                self._session_store.append_event(
                    session_id,
                    AgentEvent(
                        "role_result",
                        payload,
                        status=result.status,
                        role_key=result.role_key,
                        round_index=0,
                    ),
                    user_id=int(user_id),
                )

            registry = self._capability_registry_factory(role_registry=self._role_registry)
            runtime_scope = DiagnosisScope.from_dict(persisted_scope.to_dict())
            runtime_scope.runtime_target = dict(context.runtime_target)
            capabilities = []
            for task in tasks:
                role = registry.get_role(task.role_key)
                if role is not None:
                    capabilities.extend(registry.list_candidates(runtime_scope, role, int(user_id)))
            plan = self._planner_factory().build_plan(context, list(role_results), capabilities)
            if replan_key:
                metadata = dict(plan.metadata) if isinstance(plan.metadata, dict) else {}
                metadata.update({
                    "replan_key": replan_key,
                    "replan_evidence_ids": list(normalized_evidence_ids),
                    "base_plan_id": base_plan_id or plan.plan_id,
                    "base_plan_version": base_version,
                })
                plan = replace(
                    plan,
                    plan_id=f"plan-{uuid.uuid4().hex}",
                    version=base_version + 1,
                    metadata=metadata,
                )
            self._session_store.append_event(
                session_id,
                AgentEvent("plan", {"plan": plan.to_dict()}, status="completed", round_index=0),
                user_id=int(user_id),
            )
            return DiagnosisPlanningResult(
                plan=plan,
                runtime_scope=runtime_scope,
                context=context,
                tasks=tuple(tasks),
                role_results=tuple(role_results),
                created=True,
            )
        except Exception:
            self._session_store.append_event(
                session_id,
                AgentEvent(
                    "plan_failed",
                    {"reason_code": "planning_failed", "replan_key": replan_key},
                    status="failed",
                ),
                user_id=int(user_id),
            )
            raise

    def _validate_replan_evidence(
        self,
        session: Mapping[str, Any],
        plan: Optional[DiagnosisPlan],
        plan_event: Mapping[str, Any],
        evidence_ids: tuple[str, ...],
    ) -> None:
        scope = DiagnosisScope.from_dict(session["scope"])
        events = []
        cursor = 0
        while True:
            batch = self._session_store.list_events(
                str(session["id"]), user_id=int(session["user_id"]),
                after_sequence=cursor, limit=5000,
            )
            events.extend(batch)
            if len(batch) < 5000:
                break
            cursor = int(batch[-1].get("sequence_no") or cursor)
        persisted: dict[str, list[tuple[int, Evidence]]] = {}
        for event in events:
            if event.get("type") not in {"evidence", "failed", "error"}:
                continue
            payload = event.get("payload")
            items = payload.get("evidence_items") if isinstance(payload, Mapping) else None
            for raw in items if isinstance(items, list) else []:
                if not isinstance(raw, Mapping):
                    continue
                try:
                    item = Evidence.from_dict(dict(raw))
                except (TypeError, ValueError):
                    continue
                if item.session_id != session["id"]:
                    continue
                snapshot = dict(item.scope_snapshot)
                if any(
                    snapshot.get(key) != value
                    for key, value in scope.to_dict().items()
                    if key in {
                        "scope_type", "cluster_name", "namespace", "service_name",
                        "workload_kind", "workload_name", "pod_name", "pod_uid",
                        "container_name", "node_name", "incident_id",
                    } and value not in (None, "")
                ):
                    continue
                persisted.setdefault(item.evidence_id, []).append((int(event.get("sequence_no") or 0), item))
        missing = [item for item in evidence_ids if item not in persisted]
        if missing:
            raise ValueError("replan evidence does not exist in the current session")
        if plan is None:
            return
        metadata = plan.metadata if isinstance(plan.metadata, Mapping) else {}
        consumed = {str(item) for item in metadata.get("replan_evidence_ids") or []}
        if any(item in consumed for item in evidence_ids):
            if set(evidence_ids) == consumed:
                return
            raise ValueError("replan evidence was already consumed by the current plan")
        plan_sequence = int(plan_event.get("sequence_no") or 0)
        if any(sequence <= plan_sequence for item in evidence_ids for sequence, _ in persisted[item]):
            raise ValueError("replan requires newly added evidence")

    def _wait_for_plan(
        self,
        session_id: str,
        user_id: int,
        selected_role_key: Optional[str],
        timeout_seconds: float = 5.0,
        replan_key: str = "",
    ) -> DiagnosisPlanningResult:
        deadline = time.monotonic() + max(0.0, float(timeout_seconds))
        while True:
            try:
                session, _, _, plan = load_current_plan(
                    self._session_store,
                    session_id,
                    user_id,
                )
                if replan_key and (
                    not isinstance(plan.metadata, Mapping)
                    or plan.metadata.get("replan_key") != replan_key
                ):
                    raise ReportContextError("current_plan_missing")
                if selected_role_key and selected_role_key not in {step.role_key for step in plan.steps}:
                    raise ReportContextError("current_plan_role_mismatch")
                scope = DiagnosisScope.from_dict(session["scope"])
                runtime_scope = self._scope_resolver.resolve(scope, user_id)
                return DiagnosisPlanningResult(plan=plan, runtime_scope=runtime_scope, created=False)
            except ReportContextError as exc:
                if str(exc) != "current_plan_missing":
                    raise
            if time.monotonic() >= deadline:
                raise PlanGenerationInProgress("diagnosis plan generation is in progress")
            time.sleep(0.02)
