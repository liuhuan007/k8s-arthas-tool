#!/usr/bin/env python3
"""Task Center execution gateway.

This module owns the small source-to-run metadata contract for task definitions.
The actual low-level execution can still live in ``api.task_center`` while P0 is
being migrated; keeping this boundary explicit prevents task center, toolbox and
diagnosis execution records from drifting into separate semantics again.
"""
from __future__ import annotations

import json
from typing import Any, Callable, Dict, Optional


TASK_EXECUTION_SOURCES = {
    "inline_script",
    "script_template",
    "tool_package",
    "diagnosis_capability",
    "mcp_tool",
}


def _json_loads(text: Any) -> Dict[str, Any]:
    if isinstance(text, dict):
        return text
    if not text:
        return {}
    try:
        data = json.loads(text)
    except (TypeError, json.JSONDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def normalize_execution_source(value: Any) -> Optional[str]:
    source = (value or "").strip().lower()
    aliases = {
        "inline": "inline_script",
        "upload": "inline_script",
        "path": "inline_script",
        "template": "script_template",
        "capability": "diagnosis_capability",
    }
    source = aliases.get(source, source)
    return source if source in TASK_EXECUTION_SOURCES else None


def task_execution_metadata(task: Dict[str, Any]) -> Dict[str, Any]:
    params = _json_loads(task.get("params_json"))
    source_snapshot = params.get("source_snapshot") if isinstance(params.get("source_snapshot"), dict) else {}
    execution_source = normalize_execution_source(params.get("execution_source"))
    if (params.get("execution_source") == "platform_tool"
            and source_snapshot.get("source_id") == "hotfix_redefine"):
        execution_source = "platform_tool"
    if not execution_source:
        execution_source = "script_template" if task.get("template_id") else "inline_script"

    if execution_source == "tool_package":
        execution_type = "tool_package"
    elif execution_source == "diagnosis_capability":
        execution_type = "diagnosis_capability"
    elif execution_source == "mcp_tool":
        execution_type = "mcp_tool"
    elif execution_source == "platform_tool":
        execution_type = "hotfix"
    else:
        execution_type = "script"

    source_id = params.get("source_id") or source_snapshot.get("source_id") or ""
    registration_id = params.get("registration_id") or source_snapshot.get("registration_id")
    tool_name = params.get("tool_name") or source_snapshot.get("tool_name") or ""
    if execution_source == "mcp_tool" and source_id and (not registration_id or not tool_name):
        source_parts = str(source_id).split(":", 1)
        if len(source_parts) == 2:
            registration_id = registration_id or source_parts[0]
            tool_name = tool_name or source_parts[1]
    try:
        registration_id = int(registration_id) if registration_id not in (None, "") else None
    except (TypeError, ValueError):
        registration_id = None

    return {
        "execution_source": execution_source,
        "execution_type": execution_type,
        "tool_package_id": params.get("tool_package_id"),
        "capability_id": params.get("capability_id"),
        "template_id": params.get("template_id") or task.get("template_id"),
        "source_id": str(source_id or ""),
        "registration_id": registration_id,
        "tool_name": str(tool_name or ""),
        "source_snapshot": source_snapshot,
        "source_revision_digest": params.get("source_revision_digest") or "",
        "tool_params": params.get("tool_params") if isinstance(params.get("tool_params"), dict) else {},
        "rendered_tool_command": params.get("rendered_tool_command") or "",
        "target": _json_loads(task.get("target_json")),
    }


class TaskExecutionGateway:
    """Dispatch a task definition by execution source and return its task_log row."""

    def __init__(
        self,
        create_run_record: Callable[[Dict[str, Any], int, str], str],
        execute_task: Callable[[str, Dict[str, Any], int], Dict[str, Any]],
        finish_run_record: Callable[[str, Dict[str, Any]], Dict[str, Any]],
        audit_callback: Optional[Callable[[Dict[str, Any], Dict[str, Any], int, str], None]] = None,
        ensure_tool_package_ready: Optional[Callable[[Dict[str, Any], int], None]] = None,
        execute_diagnosis_capability: Optional[Callable[[str, Dict[str, Any], int], Dict[str, Any]]] = None,
        ensure_diagnosis_capability_ready: Optional[Callable[[Dict[str, Any], int], None]] = None,
        execute_mcp_tool: Optional[Callable[[str, Dict[str, Any], int], Dict[str, Any]]] = None,
        ensure_mcp_tool_ready: Optional[Callable[[Dict[str, Any], int], None]] = None,
        mark_run_running: Optional[Callable[[str, Dict[str, Any]], Dict[str, Any]]] = None,
    ) -> None:
        self._create_run_record = create_run_record
        self._execute_task = execute_task
        self._finish_run_record = finish_run_record
        self._audit_callback = audit_callback
        self._ensure_tool_package_ready = ensure_tool_package_ready
        self._execute_diagnosis_capability = execute_diagnosis_capability
        self._ensure_diagnosis_capability_ready = ensure_diagnosis_capability_ready
        self._execute_mcp_tool = execute_mcp_tool
        self._ensure_mcp_tool_ready = ensure_mcp_tool_ready
        self._mark_run_running = mark_run_running

    def execute_definition(
        self,
        task: Dict[str, Any],
        user_id: int,
        execution_mode: str = "manual",
    ) -> Dict[str, Any]:
        metadata = task_execution_metadata(task)
        if metadata["execution_source"] == "diagnosis_capability":
            if not self._execute_diagnosis_capability:
                raise ValueError(
                    "execution_adapter_missing: diagnosis capability executor is not connected"
                )
            if self._ensure_diagnosis_capability_ready:
                self._ensure_diagnosis_capability_ready(task, user_id)
        if metadata["execution_source"] == "tool_package" and self._ensure_tool_package_ready:
            self._ensure_tool_package_ready(task, user_id)
        if metadata["execution_source"] == "mcp_tool":
            if not self._execute_mcp_tool:
                raise ValueError("execution_adapter_missing: MCP tool executor is not connected")
            if self._ensure_mcp_tool_ready:
                self._ensure_mcp_tool_ready(task, user_id)

        run_id = self._create_run_record(task, user_id, execution_mode)

        try:
            if metadata["execution_source"] == "tool_package":
                result = self.execute_tool_package(run_id, task, user_id)
            elif metadata["execution_source"] == "mcp_tool":
                result = self.execute_mcp_tool(run_id, task, user_id)
            elif metadata["execution_source"] == "diagnosis_capability":
                result = self.execute_diagnosis_capability(run_id, task, user_id)
            else:
                result = self.execute_script(run_id, task, user_id)
        except Exception as exc:
            is_mcp = metadata["execution_source"] == "mcp_tool"
            result = {
                "status": "failed",
                "stdout": "",
                "stderr": str(exc) if is_mcp else "",
                "exit_code": -1,
                "duration_ms": 0,
                "error_message": "MCP tool execution failed" if is_mcp else str(exc),
                "message": "MCP tool execution failed" if is_mcp else str(exc),
                "work_dir": "",
            }

        if str(result.get("status") or "").lower() == "running":
            if self._mark_run_running:
                run_record = self._mark_run_running(run_id, result)
            else:
                run_record = {
                    "id": run_id,
                    "run_id": run_id,
                    "status": "running",
                    "profiler_task_id": result.get("profiler_task_id") or "",
                    "result_json": {
                        "status": "running",
                        "message": result.get("message") or "Task execution started",
                        "artifact_refs": [],
                        "log_ref": result.get("log_ref") or {},
                    },
                }
        else:
            run_record = self._finish_run_record(run_id, result)
        if self._audit_callback:
            self._audit_callback(run_record, task, user_id, execution_mode)
        return run_record

    def execute_tool_package(self, run_id: str, task: Dict[str, Any], user_id: int) -> Dict[str, Any]:
        return self._execute_task(run_id, task, user_id)

    def execute_diagnosis_capability(self, run_id: str, task: Dict[str, Any], user_id: int) -> Dict[str, Any]:
        if not self._execute_diagnosis_capability:
            raise ValueError(
                "execution_adapter_missing: diagnosis capability executor is not connected"
            )
        return self._execute_diagnosis_capability(run_id, task, user_id)

    def execute_mcp_tool(self, run_id: str, task: Dict[str, Any], user_id: int) -> Dict[str, Any]:
        if not self._execute_mcp_tool:
            raise ValueError("execution_adapter_missing: MCP tool executor is not connected")
        return self._execute_mcp_tool(run_id, task, user_id)

    def execute_script(self, run_id: str, task: Dict[str, Any], user_id: int) -> Dict[str, Any]:
        return self._execute_task(run_id, task, user_id)
