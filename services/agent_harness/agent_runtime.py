from __future__ import annotations

import json
from typing import Any, Callable, Optional

from models.db import db

from .action_executor import ActionExecutor
from .capability_registry import get_default_capability_registry
from .context_assembler import ContextAssembler
from .contracts import DiagnosisScope
from .diagnosis_planner import DiagnosisPlanner
from .diagnosis_planning_service import DiagnosisPlanningService
from .safety_gate import AgentEventConfirmationStore
from .scope_resolver import ScopeResolver
from .task_center_bridge import AgentTaskCenterBridge


def resolve_runtime_scope_target(scope: DiagnosisScope, user_id: int):
    from api.mcp_proxy import resolve_runtime_scope_target as resolve_target

    try:
        return resolve_target(scope, user_id)
    except PermissionError:
        raise
    except Exception as exc:
        return {
            "status": "unresolved",
            "reason": str(exc) or "runtime target cannot be resolved",
        }


def build_agent_scope_resolver(database: Any = None) -> ScopeResolver:
    return ScopeResolver(
        database=db if database is None else database,
        k8s_resolver=resolve_runtime_scope_target,
    )


def build_agent_planning_service(
    session_store: Any,
    *,
    database: Any = None,
    scope_resolver: Optional[ScopeResolver] = None,
) -> DiagnosisPlanningService:
    from backend.agent.diagnosis_role_registry import get_default_diagnosis_role_registry
    from .agent_coordinator_factory import build_agent_coordinator

    return DiagnosisPlanningService(
        session_store=session_store,
        scope_resolver=scope_resolver or build_agent_scope_resolver(database),
        role_registry=get_default_diagnosis_role_registry(),
        context_assembler_factory=ContextAssembler,
        coordinator_factory=build_agent_coordinator,
        capability_registry_factory=get_default_capability_registry,
        planner_factory=DiagnosisPlanner,
    )


def build_agent_action_executor(
    session_store: Any,
    *,
    database: Any = None,
    scope_resolver: Optional[ScopeResolver] = None,
    preflight_runner: Optional[Callable[[dict, int], dict]] = None,
    execution_runner: Optional[Callable[[dict, int, str], dict]] = None,
    capability_registry: Any = None,
) -> ActionExecutor:
    registry = capability_registry or get_default_capability_registry()
    bridge = AgentTaskCenterBridge(
        preflight_runner=preflight_runner or agent_task_preflight_runner,
        execution_runner=execution_runner or agent_task_execution_runner,
        capability_registry=registry,
        confirmation_store=AgentEventConfirmationStore(
            database=getattr(session_store, "_db", None),
        ),
    )
    return ActionExecutor(
        session_store=session_store,
        scope_resolver=scope_resolver or build_agent_scope_resolver(database),
        capability_registry=registry,
        safety_gate=getattr(bridge, "_safety_gate", None),
        bridge=bridge,
    )


def parse_json_object(value):
    if isinstance(value, dict):
        return dict(value)
    if not value:
        return {}
    try:
        parsed = json.loads(value)
    except (TypeError, json.JSONDecodeError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def task_center_error_message(error_response) -> str:
    response = error_response[0] if isinstance(error_response, tuple) else error_response
    if hasattr(response, "get_json"):
        payload = response.get_json(silent=True) or {}
        return payload.get("error") or payload.get("message") or "任务中心草稿无效"
    return "任务中心草稿无效"


def task_center_payload_from_agent_draft(draft: dict) -> dict:
    params = parse_json_object(draft.get("params_json"))
    target = parse_json_object(draft.get("target_json"))
    explicit_target = draft.get("target") if isinstance(draft.get("target"), dict) else {}
    if explicit_target:
        target.update(explicit_target)

    source_snapshot = draft.get("source_snapshot")
    if not isinstance(source_snapshot, dict):
        source_snapshot = params.get("source_snapshot") if isinstance(params.get("source_snapshot"), dict) else {}
    tool_params = draft.get("tool_params")
    if not isinstance(tool_params, dict):
        tool_params = params.get("tool_params") if isinstance(params.get("tool_params"), dict) else {}
    if not tool_params and isinstance(draft.get("params"), dict):
        tool_params = dict(draft["params"])

    execution_mode = draft.get("execution_mode") or (
        "pod" if any(target.get(key) for key in ("cluster_name", "namespace", "pod_name", "service_name")) else "node"
    )

    return {
        "name": draft.get("name") or "Agent task action",
        "execution_mode": execution_mode,
        "runtime": draft.get("runtime") or "shell",
        "script_body": draft.get("script_body") or "",
        "template_id": draft.get("template_id") or params.get("template_id"),
        "execution_source": draft.get("execution_source") or params.get("execution_source") or "inline_script",
        "tool_package_id": draft.get("tool_package_id") or params.get("tool_package_id"),
        "capability_id": draft.get("capability_id") or params.get("capability_id"),
        "source_snapshot": source_snapshot,
        "source_revision_digest": draft.get("source_revision_digest") or params.get("source_revision_digest"),
        "tool_params": tool_params,
        "params": params,
        "target": target,
        "timeout_seconds": draft.get("timeout_seconds") or params.get("timeout_seconds"),
    }


def build_task_center_task_from_agent_draft(
    draft: dict,
    user_id: int | None = None,
    *,
    draft_builder: Callable[[dict], dict] = task_center_payload_from_agent_draft,
) -> dict:
    from api import task_center

    task, error_response = task_center._build_task_definition_payload(
        draft_builder(draft),
        user_id=user_id,
    )
    if error_response:
        raise ValueError(task_center_error_message(error_response))
    return task


def agent_task_preflight_runner(
    draft: dict,
    user_id: int,
    *,
    draft_builder: Optional[Callable[[dict, int | None], dict]] = None,
) -> dict:
    from api import task_center

    with task_center.governed_agent_execution():
        try:
            task = (draft_builder or build_task_center_task_from_agent_draft)(
                draft,
                user_id=user_id,
            )
        except ValueError as exc:
            return {"can_run": False, "status": "invalid", "message": str(exc)}
        return task_center._preflight_task_definition(task, user_id)


def agent_task_execution_runner(
    draft: dict,
    user_id: int,
    execution_mode: str,
    *,
    draft_builder: Optional[Callable[[dict, int | None], dict]] = None,
) -> dict:
    from api import task_center

    with task_center.governed_agent_execution():
        task = (draft_builder or build_task_center_task_from_agent_draft)(
            draft,
            user_id=user_id,
        )
        return task_center._execute_task_definition(task, user_id, execution_mode)
