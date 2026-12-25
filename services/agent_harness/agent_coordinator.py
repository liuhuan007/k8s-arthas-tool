from __future__ import annotations

import hashlib
import json
import logging
from datetime import datetime, timezone
from typing import Any, Optional

from backend.agent.agentscope_runtime_adapter import AgentScopeRuntimeAdapter
from backend.agent.diagnosis_role_contracts import (
    AgentDelegationTask,
    DiagnosisRoleResult,
)
from backend.agent.diagnosis_role_registry import (
    DEFAULT_AGENT_CONFIG_ROOT,
    DiagnosisRoleRegistry,
    get_default_diagnosis_role_registry,
)
from backend.agent.diagnosis_role_router import DiagnosisRoleRouter
from backend.agent.diagnosis_role_runtime_adapter import (
    BuiltinDiagnosisRoleRuntimeAdapter,
    DiagnosisRoleRuntimeAdapter,
    build_capability_descriptors,
)

from .contracts import ContextBundle, sanitize_model_analysis
from .session_store import AgentSessionStore

log = logging.getLogger(__name__)


# NOTE (Deferred, NOT a legacy bug): P1 AgentScope 2.x team APIs (SubAgentTemplate + TeamCreate +
# AgentCreate + TeamSay) are intentionally NOT wired into the coordinator yet. The coordinator performs
# deterministic single-role analysis only (P0). Team collaboration remains an evaluation item per
# docs/plans/11-intelligent-diagnosis-platform-roadmap.md ("Deferred" section). This is a planned feature
# gap, not a defect - do not "fix" it as a bug. Reserve the integration point here when P1 is adopted.
class AgentCoordinator:
    def __init__(
        self,
        role_registry: Optional[DiagnosisRoleRegistry] = None,
        role_router: Optional[DiagnosisRoleRouter] = None,
        role_runtime: Optional[Any] = None,
        model_gateway: Any = None,
        session_store: Optional[AgentSessionStore] = None,
        database: Any = None,
        max_roles: int = 6,
        max_rounds: int = 1,
        runtime_name: Optional[str] = None,
        runtime_adapter: Optional[DiagnosisRoleRuntimeAdapter] = None,
        agentscope_driver: Any = None,
        agentscope_agent_factory: Any = None,
        agentscope_timeout_seconds: int = 90,
        agentscope_model_config_id: int | None = None,
    ) -> None:
        self._registry = role_registry or get_default_diagnosis_role_registry()
        self._router = role_router or DiagnosisRoleRouter(self._registry)
        selected_runtime = self._select_runtime_name(runtime_name)
        if selected_runtime == "agentscope" and model_gateway is not None:
            raise ValueError("model_gateway is not supported for agentscope runtime")
        self._runtime_adapter = self._build_runtime_adapter(
            selected_runtime,
            prompt_root=DEFAULT_AGENT_CONFIG_ROOT,
            role_runtime=role_runtime,
            runtime_adapter=runtime_adapter,
            agentscope_driver=agentscope_driver,
            agentscope_agent_factory=agentscope_agent_factory,
            agentscope_timeout_seconds=agentscope_timeout_seconds,
            agentscope_model_config_id=agentscope_model_config_id,
            model_gateway=model_gateway,
        )
        self._runtime = self._runtime_adapter
        self._session_store = session_store
        self._database = database or getattr(session_store, "_db", None)
        self._max_roles = max(1, min(int(max_roles), 20))
        self._max_rounds = max(1, min(int(max_rounds), 2))

    def coordinate(
        self,
        context: ContextBundle,
        selected_role_key: Optional[str] = None,
    ) -> list[AgentDelegationTask]:
        if not isinstance(context, ContextBundle):
            raise ValueError("context must be a ContextBundle")
        scope_type = str(context.scope.get("scope_type") or "")
        if selected_role_key is not None:
            if not isinstance(selected_role_key, str):
                return []
            requested_key = selected_role_key.strip()
            selected = self._registry.get_published(requested_key)
            if not self._is_authoritative_role(selected, requested_key, scope_type):
                return []
            roles = [selected]
        else:
            routed = self._router.route(
                problem=context.problem,
                scope=dict(context.scope),
                symptom=context.problem_analysis.get("symptom", {}),
                scene=context.scene,
                capabilities=[],
            )
            roles = []
            seen = set()
            for candidate in routed or []:
                role_key = str(getattr(candidate, "role_key", "")).strip()
                if not role_key or role_key in seen:
                    continue
                authoritative = self._registry.get_published(role_key)
                if not self._is_authoritative_role(authoritative, role_key, scope_type):
                    continue
                roles.append(authoritative)
                seen.add(role_key)
                if len(roles) >= self._max_roles:
                    break

        tasks = []
        for role in roles[: self._max_roles]:
            task = AgentDelegationTask(
                id=self._task_id(context, role.role_key),
                session_id=context.session_id,
                role_key=role.role_key,
                input_payload={
                    "context": context.to_dict(),
                    "expected_output_schema": dict(role.output_schema),
                },
            )
            tasks.append(task)
            self._persist_task(task)
        return tasks

    def run(
        self,
        context: ContextBundle,
        tasks: Optional[list[AgentDelegationTask]] = None,
    ) -> list[DiagnosisRoleResult]:
        if not isinstance(context, ContextBundle):
            raise ValueError("context must be a ContextBundle")
        bounded_tasks = list(self.coordinate(context) if tasks is None else tasks)[: self._max_roles]
        validated_tasks = [(task, self._validate_task(context, task)) for task in bounded_tasks]
        results = []
        for task, role in validated_tasks:
            self._persist_running(task)
            try:
                capabilities = build_capability_descriptors(role)
                runtime_context = context.to_dict()
                if isinstance(self._runtime_adapter, AgentScopeRuntimeAdapter):
                    result = self._runtime_adapter._analyze_coordinator_task(
                        role,
                        runtime_context,
                        capabilities,
                        task_key=task.id,
                    )
                else:
                    result = self._runtime_adapter.analyze(role, runtime_context, capabilities)
                if not isinstance(result, DiagnosisRoleResult):
                    raise ValueError("Diagnosis Role Runtime returned an invalid result")
                if result.status == "failed":
                    log.error(
                        "Diagnosis role analysis failed for task %s (role=%s): %s",
                        task.id, task.role_key, result.error,
                    )
            except Exception as exc:
                log.error(
                    "Diagnosis role analysis raised for task %s (role=%s): %s: %s",
                    task.id, task.role_key, type(exc).__name__, exc,
                )
                result = DiagnosisRoleResult.failed(role, "Diagnosis role analysis failed")
            self._persist_result(task, result)
            results.append(result)
        return results

    def _validate_task(self, context: ContextBundle, task: AgentDelegationTask):
        if type(task) is not AgentDelegationTask:
            raise ValueError("delegation task identity is not authoritative")
        if task.status != "pending":
            raise ValueError("delegation task must be pending")
        if task.session_id != context.session_id:
            raise ValueError("delegation task session identity is not authoritative")
        role = self._registry.get_published(task.role_key)
        scope_type = str(context.scope.get("scope_type") or "")
        if not self._is_authoritative_role(role, task.role_key, scope_type):
            raise ValueError("delegation task role is not published or scope-compatible")
        if task.id != self._task_id(context, role.role_key):
            raise ValueError("delegation task id is not deterministic")
        payload = task.input_payload
        if payload.get("expected_output_schema") != dict(role.output_schema):
            raise ValueError("delegation task schema is not authoritative")
        if self._context_identity(payload.get("context")) != self._context_identity(context.to_dict()):
            raise ValueError("delegation task context is not authoritative")
        return role

    @staticmethod
    def _is_authoritative_role(role, requested_key: str, scope_type: str) -> bool:
        return bool(
            role is not None
            and str(getattr(role, "role_key", "")).strip() == requested_key
            and role.supports_scope(scope_type)
        )

    @staticmethod
    def _context_identity(snapshot: Any) -> dict[str, Any]:
        if not isinstance(snapshot, dict):
            return {}
        identity = dict(snapshot)
        identity.pop("created_at", None)
        return identity

    @staticmethod
    def _select_runtime_name(runtime_name: Optional[str]) -> str:
        normalized = "builtin" if runtime_name is None else str(runtime_name).strip().lower()
        if normalized not in {"builtin", "agentscope"}:
            raise ValueError(f"unknown diagnosis role runtime: {runtime_name}")
        return normalized

    @staticmethod
    def _build_runtime_adapter(
        runtime_name: str,
        *,
        prompt_root,
        role_runtime: Any,
        runtime_adapter: Optional[DiagnosisRoleRuntimeAdapter],
        agentscope_driver: Any,
        agentscope_agent_factory: Any,
        agentscope_timeout_seconds: int,
        agentscope_model_config_id: int | None,
        model_gateway: Any,
    ) -> DiagnosisRoleRuntimeAdapter:
        if runtime_adapter is not None:
            if not isinstance(runtime_adapter, DiagnosisRoleRuntimeAdapter):
                raise ValueError("Diagnosis role runtime adapter must implement analyze")
            return runtime_adapter
        if runtime_name == "builtin":
            return BuiltinDiagnosisRoleRuntimeAdapter(
                role_runtime,
                config_root=prompt_root,
                model_gateway=model_gateway,
            )
        return AgentScopeRuntimeAdapter(
            analysis_driver=agentscope_driver,
            agent_factory=agentscope_agent_factory,
            timeout_seconds=agentscope_timeout_seconds,
            model_config_id=agentscope_model_config_id,
            config_root=prompt_root,
        )

    def _persist_task(self, task: AgentDelegationTask) -> None:
        if self._database is None or not task.session_id:
            return
        now = self._now()
        try:
            self._database.execute(
                """INSERT INTO agent_delegation_tasks
                   (id, session_id, parent_task_id, role_key, status, input_json,
                    output_json, error_message, started_at, finished_at, created_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    task.id,
                    task.session_id,
                    task.parent_task_id,
                    task.role_key,
                    task.status,
                    json.dumps(task.input_payload, ensure_ascii=False, sort_keys=True),
                    "{}",
                    None,
                    None,
                    None,
                    now,
                ),
            )
        except Exception:
            existing = self._database.fetch_one(
                "SELECT id FROM agent_delegation_tasks WHERE id = ? AND session_id = ?",
                (task.id, task.session_id),
            )
            if not existing:
                raise

    def _persist_running(self, task: AgentDelegationTask) -> None:
        if self._database is not None and task.session_id:
            self._database.execute(
                "UPDATE agent_delegation_tasks SET status = ?, started_at = ? WHERE id = ? AND session_id = ?",
                ("running", self._now(), task.id, task.session_id),
            )

    def _persist_result(self, task: AgentDelegationTask, result: DiagnosisRoleResult) -> None:
        if self._database is None or not task.session_id:
            return
        safe_result = self._safe_result(result)
        self._database.execute(
            """UPDATE agent_delegation_tasks
               SET status = ?, output_json = ?, error_message = ?, finished_at = ?
               WHERE id = ? AND session_id = ?""",
            (
                result.status,
                json.dumps(safe_result, ensure_ascii=False, sort_keys=True),
                "Diagnosis role analysis failed" if result.status == "failed" else None,
                self._now(),
                task.id,
                task.session_id,
            ),
        )

    @staticmethod
    def _safe_result(result: DiagnosisRoleResult) -> dict[str, Any]:
        data = sanitize_model_analysis(result.to_dict())
        if not isinstance(data, dict):
            data = {}
        data.pop("model_metadata", None)
        if result.status == "failed":
            data["error"] = "Diagnosis role analysis failed"
        return data

    @staticmethod
    def _task_id(context: ContextBundle, role_key: str) -> str:
        value = f"{context.session_id}|{context.scope_key}|{role_key}|{context.problem}"
        return "task-" + hashlib.sha256(value.encode("utf-8")).hexdigest()[:24]

    @staticmethod
    def _now() -> str:
        return datetime.now(timezone.utc).isoformat()
