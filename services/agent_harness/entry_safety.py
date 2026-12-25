"""Shared fail-closed boundaries for externally reachable diagnostic entries."""
from __future__ import annotations

import os
from pathlib import Path, PureWindowsPath
from typing import Any, Iterable

from flask import jsonify


GOVERNED_ACTION_REQUIRED = "governed_action_required"
FREE_FORM_EXECUTION_FORBIDDEN = "free_form_execution_forbidden"
UNSUPPORTED_REMOTE_NODE_EXECUTION = "unsupported_remote_node_execution"
MANAGED_PATH_FORBIDDEN = "managed_path_forbidden"
_ALLOWED_TASK_SOURCES = frozenset({"tool_package", "diagnosis_capability"})
_MCP_OVERRIDE_FIELDS = frozenset({
    "token_id", "connection_id", "user_id", "registration_id",
    "command", "path",
})


class EntrySafetyDenied(ValueError):
    """A policy denial that must stop before execution or persistence."""

    def __init__(self, reason_code: str, message: str, status_code: int = 410):
        super().__init__(message)
        self.reason_code = reason_code
        self.status_code = status_code


def gone_response():
    return jsonify({
        "ok": False,
        "error": "Direct execution is retired; use the governed diagnosis action chain.",
        "reason_code": GOVERNED_ACTION_REQUIRED,
    }), 410


def managed_path_forbidden_response():
    return jsonify({
        "ok": False,
        "error": "File path is outside the managed download root.",
        "reason_code": MANAGED_PATH_FORBIDDEN,
    }), 403


def resolve_managed_path(
    root: str | os.PathLike[str],
    value: str | os.PathLike[str],
    *,
    allow_absolute: bool = False,
) -> Path:
    """Resolve a file below *root*, rejecting traversal and symlink escapes.

    ``Path.resolve`` follows existing symlinks; ``commonpath`` then checks the
    resolved file against the resolved root rather than trusting a lexical
    prefix (which would incorrectly accept sibling roots such as ``data2``).
    """
    if not isinstance(value, (str, os.PathLike)) or not str(value).strip():
        raise ValueError(MANAGED_PATH_FORBIDDEN)
    text = str(value)
    if "\x00" in text:
        raise ValueError(MANAGED_PATH_FORBIDDEN)
    supplied = Path(text)
    windows_absolute = PureWindowsPath(text).is_absolute()
    if ".." in supplied.parts or ".." in PureWindowsPath(text).parts:
        raise ValueError(MANAGED_PATH_FORBIDDEN)
    if supplied.is_absolute() or windows_absolute:
        if not allow_absolute:
            raise ValueError(MANAGED_PATH_FORBIDDEN)
        candidate = supplied
    else:
        candidate = Path(root) / supplied
    try:
        resolved_root = Path(root).resolve()
        resolved = candidate.resolve()
        if os.path.commonpath((str(resolved_root), str(resolved))) != str(resolved_root):
            raise ValueError(MANAGED_PATH_FORBIDDEN)
    except (OSError, RuntimeError, ValueError) as exc:
        if isinstance(exc, ValueError) and str(exc) == MANAGED_PATH_FORBIDDEN:
            raise
        raise ValueError(MANAGED_PATH_FORBIDDEN) from exc
    return resolved


def contains_mcp_execution_override(value: Any) -> bool:
    """Find identity/command/path overrides at any argument nesting depth."""
    if isinstance(value, dict):
        for key, nested in value.items():
            if isinstance(key, str) and key.strip().lower() in _MCP_OVERRIDE_FIELDS:
                return True
            if contains_mcp_execution_override(nested):
                return True
    elif isinstance(value, (list, tuple)):
        return any(contains_mcp_execution_override(item) for item in value)
    return False


def task_execution_denial(
    execution_mode: Any,
    execution_source: Any,
    *,
    trusted_agent_mcp: bool = False,
) -> dict[str, str] | None:
    """Return the Phase 1 task policy denial, if any.

    Node execution is never implemented remotely and must not silently fall
    back to Pod execution.  The only MCP exception is the process-local Agent
    action chain, identified by its ContextVar at the call site.
    """
    mode = str(execution_mode or "node").strip().lower()
    source = str(execution_source or "inline_script").strip().lower()
    if mode == "node":
        return {
            "reason_code": UNSUPPORTED_REMOTE_NODE_EXECUTION,
            "message": "Remote Node task execution is not supported; use a governed Pod capability.",
        }
    if source == "mcp_tool" and trusted_agent_mcp:
        return None
    if source not in _ALLOWED_TASK_SOURCES:
        return {
            "reason_code": FREE_FORM_EXECUTION_FORBIDDEN,
            "message": "Only tool_package and diagnosis_capability task sources are externally executable.",
        }
    return None


def require_allowed_task_execution(
    execution_mode: Any,
    execution_source: Any,
    *,
    trusted_agent_mcp: bool = False,
) -> None:
    denial = task_execution_denial(
        execution_mode,
        execution_source,
        trusted_agent_mcp=trusted_agent_mcp,
    )
    if denial:
        raise EntrySafetyDenied(**denial)
