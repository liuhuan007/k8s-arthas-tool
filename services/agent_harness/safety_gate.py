from __future__ import annotations

import hashlib
import inspect
import json
import secrets
import sqlite3
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from threading import Lock
from types import MappingProxyType
from typing import Any, Callable, Mapping, Optional

from .capability_registry import (
    CAPABILITY_SOURCES,
    CapabilityOption,
    CapabilityRegistry,
    get_default_capability_registry,
)
from .contracts import DiagnosisScope, normalize_security_key


SAFETY_STATUSES = frozenset({"allow", "need_confirmation", "deny", "need_action"})
CPU_ROLE_KEY = "cpu-performance-role"
CPU_AUTO_CAPABILITIES = frozenset(
    {"jvm_dashboard", "thread_top", "thread_stack", "jvm_info"}
)
CPU_CONFIRM_CAPABILITIES = frozenset({"profiler_cpu"})
CPU_DENIED_CAPABILITIES = frozenset({"heapdump", "vmoption", "shell", "pod_restart"})
CPU_PROFILER_CONFIRMATION_REASON = (
    "CPU sampling consumes target resources and creates an artifact"
)
_DENY_UNAVAILABLE_CODES = frozenset(
    {
        "expired",
        "role_not_declared",
        "foreign_owner",
        "inactive",
        "invalid_allowlist",
        "invalid_scope",
        "scope_mismatch",
        "scope_not_supported",
        "unauthorized_scope",
        "unpublished",
    }
)
_NEED_ACTION_CODES = frozenset(
    {
        "distribution_required",
        "execution_adapter_missing",
        "mcp_disconnected",
        "preflight_required",
        "target_unresolved",
        "tool_definition_missing",
        "source_revision_missing",
    }
)
_FREE_COMMAND_KEYS = frozenset(
    {
        "command",
        "commands",
        "cmd",
        "inline_script",
        "launch_command",
        "rendered_command",
        "script",
        "script_body",
        "shell",
        "draft",
    }
)
_INVALID = object()


def _freeze(value: Any) -> Any:
    if type(value) is dict:
        return MappingProxyType({key: _freeze(child) for key, child in value.items()})
    if type(value) in {list, tuple}:
        return tuple(_freeze(item) for item in value)
    return value


def _thaw(value: Any) -> Any:
    if type(value) is MappingProxyType:
        return {key: _thaw(child) for key, child in value.items()}
    if type(value) is tuple:
        return [_thaw(item) for item in value]
    return value


def _safe_text(value: Any, default: str = "") -> str:
    if type(value) is str:
        return value
    if type(value) in {int, float, bool}:
        return str(value)
    return default


def _plain_json(value: Any) -> Any:
    if value is None or type(value) in {str, int, float, bool}:
        return value
    if type(value) is dict:
        copied = {}
        for key, child in value.items():
            if type(key) is not str:
                return _INVALID
            copied_child = _plain_json(child)
            if copied_child is _INVALID:
                return _INVALID
            copied[key] = copied_child
        return copied
    if type(value) in {list, tuple}:
        copied = []
        for child in value:
            copied_child = _plain_json(child)
            if copied_child is _INVALID:
                return _INVALID
            copied.append(copied_child)
        return copied
    return _INVALID


def _without_connection_id(value: Any) -> Any:
    if type(value) is dict:
        return {
            key: _without_connection_id(child)
            for key, child in value.items()
            if normalize_security_key(key) != "connection_id"
        }
    if type(value) in {list, tuple}:
        return [_without_connection_id(item) for item in value]
    return value


def _parse_mcp_source_id(source_id: Any) -> tuple[str, str]:
    value = _safe_text(source_id).strip()
    if value.count(":") != 1:
        raise ValueError("mcp source_id must use registration_id:tool_name")
    registration_id, tool_name = (part.strip() for part in value.split(":", 1))
    if not registration_id or not tool_name:
        raise ValueError("mcp source_id requires registration and tool name")
    return registration_id, tool_name


def _capability_name(option: CapabilityOption) -> str:
    reference_id = _safe_text(option.reference_id).strip()
    if reference_id:
        return reference_id
    if option.source == "mcp_tool":
        try:
            return _parse_mcp_source_id(option.source_id)[1]
        except ValueError:
            return ""
    return _safe_text(option.source_id).strip()


def _canonical_json(value: Any) -> str:
    return json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    )


def _canonical_hash(value: Any) -> str:
    return hashlib.sha256(_canonical_json(value).encode("utf-8")).hexdigest()


def _canonical_target(scope: DiagnosisScope) -> dict[str, Any]:
    target = {
        "scope_type": scope.scope_type,
        "cluster_name": scope.cluster_name,
        "namespace": scope.namespace,
        "service_name": scope.service_name,
        "workload_kind": scope.workload_kind,
        "workload_name": scope.workload_name,
        "pod_name": scope.pod_name,
        "container_name": scope.container_name,
        "node_name": scope.node_name,
        "incident_id": scope.incident_id,
    }
    return {key: value for key, value in target.items() if value not in (None, "")}


def build_canonical_task_draft(
    option: CapabilityOption,
    action: Mapping[str, Any],
    scope: DiagnosisScope,
) -> dict[str, Any]:
    if type(action) is not dict:
        raise ValueError("action must be a plain object")
    params = _plain_json(action.get("params", {}))
    if params is _INVALID or type(params) is not dict:
        raise ValueError("action params must contain plain JSON values")
    params = _without_connection_id(params)

    option_payload = option.to_dict()
    source = option.source
    source_id = option.source_id
    timeout_seconds = action.get("timeout_seconds")
    if type(timeout_seconds) is not int or timeout_seconds <= 0:
        timeout_seconds = None
    target = _canonical_target(scope)
    source_snapshot = _without_connection_id(option_payload["source_snapshot"])
    params_payload = {
        "execution_source": source,
        "tool_package_id": source_id if source == "tool_package" else None,
        "capability_id": source_id if source == "diagnosis_capability" else None,
        "template_id": source_id if source == "script_template" else None,
        "source_snapshot": source_snapshot,
        "tool_params": params,
        "evidence_expectation": option_payload["evidence_expectation"],
        "timeout_seconds": timeout_seconds,
        "source_revision_digest": option.source_revision_digest or None,
        "agent_context": {
            "session_id": _safe_text(action.get("session_id")).strip(),
            "plan_id": _safe_text(action.get("plan_id")).strip(),
            "action_id": _safe_text(action.get("action_id")).strip(),
            "plan_step_id": _safe_text(action.get("plan_step_id")).strip(),
            "hypothesis_id": _safe_text(action.get("hypothesis_id")).strip(),
            "role_key": _safe_text(action.get("role_key")).strip(),
            "source_name": option.name,
        },
    }
    if source == "mcp_tool":
        registration_id, tool_name = _parse_mcp_source_id(source_id)
        source_snapshot.update(
            {
                "source": "mcp_tool",
                "source_id": source_id,
                "registration_id": registration_id,
                "tool_name": tool_name,
            }
        )
        params_payload.update(
            {
                "source_id": source_id,
                "registration_id": registration_id,
                "tool_name": tool_name,
            }
        )
    params_payload = {
        key: value for key, value in params_payload.items() if value is not None
    }
    runtime = option.runtime or (
        "arthas" if source == "diagnosis_capability" else "shell"
    )
    draft = {
        "name": f"Agent capability {source}:{source_id}",
        "execution_mode": (
            "pod" if scope.scope_type in {"service", "workload", "pod"} else "node"
        ),
        "execution_source": source,
        "runtime": runtime,
        "params_json": _canonical_json(params_payload),
        "target_json": _canonical_json(target),
    }
    if timeout_seconds is not None:
        draft["timeout_seconds"] = timeout_seconds
    return draft


@dataclass(frozen=True)
class ConfirmationRecord:
    binding_hash: str
    expires_at: datetime


class InMemoryConfirmationStore:
    def __init__(
        self,
        *,
        ttl_seconds: int = 300,
        clock: Optional[Callable[[], datetime]] = None,
        token_factory: Optional[Callable[[], str]] = None,
    ) -> None:
        self._ttl_seconds = max(1, int(ttl_seconds))
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        self._token_factory = token_factory or (lambda: secrets.token_urlsafe(32))
        self._records: dict[str, ConfirmationRecord] = {}
        self._lock = Lock()

    def issue(self, binding: Mapping[str, Any]) -> dict[str, Any]:
        binding_hash = _canonical_hash(binding)
        now = self._now()
        expires_at = now + timedelta(seconds=self._ttl_seconds)
        with self._lock:
            expired_tokens = [
                token
                for token, record in self._records.items()
                if record.expires_at <= now
            ]
            for expired_token in expired_tokens:
                self._records.pop(expired_token, None)
            token = ""
            for _ in range(8):
                candidate = self._token_factory()
                if type(candidate) is str and len(candidate) >= 8 and candidate not in self._records:
                    token = candidate
                    break
            if not token:
                raise RuntimeError("unable to allocate confirmation token")
            self._records[token] = ConfirmationRecord(
                binding_hash=binding_hash,
                expires_at=expires_at,
            )
        return {
            "token": token,
            "expires_at": expires_at.isoformat(),
            "single_use": True,
        }

    def consume(self, token: Any, binding: Mapping[str, Any]) -> str:
        if type(token) is not str or not token:
            return "mismatch"
        binding_hash = _canonical_hash(binding)
        now = self._now()
        with self._lock:
            record = self._records.get(token)
            if record is None:
                return "mismatch"
            if record.expires_at <= now:
                self._records.pop(token, None)
                return "expired"
            if not secrets.compare_digest(record.binding_hash, binding_hash):
                return "mismatch"
            self._records.pop(token, None)
            return "accepted"

    def _now(self) -> datetime:
        now = self._clock()
        if not isinstance(now, datetime):
            raise RuntimeError("confirmation clock must return datetime")
        if now.tzinfo is None or now.utcoffset() is None:
            return now.replace(tzinfo=timezone.utc)
        return now.astimezone(timezone.utc)


class AgentEventConfirmationStore:
    def __init__(
        self,
        database=None,
        *,
        ttl_seconds: int = 300,
        clock: Optional[Callable[[], datetime]] = None,
        token_factory: Optional[Callable[[], str]] = None,
    ) -> None:
        if database is None:
            from models.db import db

            database = db
        self._database = database
        self._ttl_seconds = max(1, int(ttl_seconds))
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        self._token_factory = token_factory or (lambda: secrets.token_urlsafe(32))

    def issue(self, binding: Mapping[str, Any]) -> dict[str, Any]:
        session_id = _safe_text(binding.get("session_id")).strip()
        user_id = binding.get("user_id")
        if not session_id or type(user_id) is not int:
            raise ValueError("confirmation binding requires session ownership")
        binding_hash = _canonical_hash(binding)
        now = self._now()
        expires_at = now + timedelta(seconds=self._ttl_seconds)
        payload = {
            "binding_hash": binding_hash,
            "expires_at": expires_at.isoformat(),
            "confirmation_status": "issued",
        }
        with self._database.connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            owner = connection.execute(
                "SELECT id FROM agent_sessions WHERE id = ? AND user_id = ?",
                (session_id, user_id),
            ).fetchone()
            if not owner:
                raise ValueError("confirmation session is not owned by user")
            action_id = _safe_text(binding.get("action_id")) or None
            issued_rows = connection.execute(
                """SELECT id, payload_json FROM agent_events
                   WHERE session_id = ? AND event_type = 'confirmation'
                     AND status = 'issued'
                     AND ((action_id IS NULL AND ? IS NULL) OR action_id = ?)
                   ORDER BY sequence_no DESC""",
                (session_id, action_id, action_id),
            ).fetchall()
            for row in issued_rows:
                try:
                    existing_payload = json.loads(row[1])
                    existing_expires_at = datetime.fromisoformat(
                        str(existing_payload.get("expires_at") or "")
                    )
                except (TypeError, ValueError, json.JSONDecodeError):
                    continue
                if existing_expires_at.tzinfo is None or existing_expires_at.utcoffset() is None:
                    existing_expires_at = existing_expires_at.replace(tzinfo=timezone.utc)
                else:
                    existing_expires_at = existing_expires_at.astimezone(timezone.utc)
                if (
                    _safe_text(existing_payload.get("binding_hash")) == binding_hash
                    and existing_expires_at > now
                ):
                    return {
                        "token": row[0],
                        "expires_at": existing_expires_at.isoformat(),
                        "single_use": True,
                    }
            token = ""
            for _ in range(8):
                candidate = self._token_factory()
                if type(candidate) is not str or len(candidate) < 8:
                    continue
                try:
                    sequence_no = connection.execute(
                        "SELECT COALESCE(MAX(sequence_no), 0) + 1 FROM agent_events WHERE session_id = ?",
                        (session_id,),
                    ).fetchone()[0]
                    connection.execute(
                        """INSERT INTO agent_events
                           (id, session_id, sequence_no, round_index, event_type,
                            status, action_id, payload_json, created_at)
                           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                        (
                            candidate,
                            session_id,
                            sequence_no,
                            0,
                            "confirmation",
                            "issued",
                            action_id,
                            json.dumps(payload, ensure_ascii=False, sort_keys=True),
                            now.isoformat(),
                        ),
                    )
                    token = candidate
                    break
                except sqlite3.IntegrityError:
                    continue
            if not token:
                raise RuntimeError("unable to allocate confirmation token")
            connection.execute(
                "UPDATE agent_sessions SET updated_at = ? WHERE id = ?",
                (now.isoformat(), session_id),
            )
        return {
            "token": token,
            "expires_at": expires_at.isoformat(),
            "single_use": True,
        }

    def consume(self, token: Any, binding: Mapping[str, Any]) -> str:
        if type(token) is not str or not token:
            return "mismatch"
        session_id = _safe_text(binding.get("session_id")).strip()
        user_id = binding.get("user_id")
        if not session_id or type(user_id) is not int:
            return "mismatch"
        binding_hash = _canonical_hash(binding)
        now = self._now()
        with self._database.connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                """SELECT e.status, e.payload_json FROM agent_events e
                   JOIN agent_sessions s ON s.id = e.session_id
                   WHERE e.id = ? AND e.session_id = ? AND s.user_id = ?
                     AND e.event_type = 'confirmation'""",
                (token, session_id, user_id),
            ).fetchone()
            if not row or row[0] != "issued":
                return "mismatch"
            try:
                payload = json.loads(row[1])
            except (TypeError, ValueError):
                return "mismatch"
            if type(payload) is not dict:
                return "mismatch"
            try:
                expires_at = datetime.fromisoformat(str(payload.get("expires_at")))
            except (TypeError, ValueError):
                return "mismatch"
            if expires_at.tzinfo is None or expires_at.utcoffset() is None:
                expires_at = expires_at.replace(tzinfo=timezone.utc)
            else:
                expires_at = expires_at.astimezone(timezone.utc)
            if expires_at <= now:
                payload["confirmation_status"] = "expired"
                connection.execute(
                    "UPDATE agent_events SET status = ?, payload_json = ? WHERE id = ? AND status = 'issued'",
                    ("expired", json.dumps(payload, ensure_ascii=False, sort_keys=True), token),
                )
                return "expired"
            stored_hash = _safe_text(payload.get("binding_hash"))
            if not stored_hash or not secrets.compare_digest(stored_hash, binding_hash):
                return "mismatch"
            payload["confirmation_status"] = "consumed"
            updated = connection.execute(
                "UPDATE agent_events SET status = ?, payload_json = ? WHERE id = ? AND status = 'issued'",
                ("consumed", json.dumps(payload, ensure_ascii=False, sort_keys=True), token),
            )
            return "accepted" if updated.rowcount == 1 else "mismatch"

    def _now(self) -> datetime:
        now = self._clock()
        if not isinstance(now, datetime):
            raise RuntimeError("confirmation clock must return datetime")
        if now.tzinfo is None or now.utcoffset() is None:
            return now.replace(tzinfo=timezone.utc)
        return now.astimezone(timezone.utc)


@dataclass(frozen=True)
class SafetyDecision:
    status: str
    reason_code: str
    message: str
    risk_level: str
    required_action: Mapping[str, Any] = field(default_factory=dict)
    preflight: Mapping[str, Any] = field(default_factory=dict)
    confirmation: Mapping[str, Any] = field(default_factory=dict)
    canonical_draft: Mapping[str, Any] = field(default_factory=dict, repr=False, compare=False)
    canonical_draft_hash: str = field(default="", repr=False, compare=False)

    def __post_init__(self) -> None:
        status = _safe_text(self.status).strip().lower()
        if status not in SAFETY_STATUSES:
            raise ValueError(f"unsupported SafetyDecision status: {status or '<empty>'}")
        object.__setattr__(self, "status", status)
        object.__setattr__(self, "required_action", _freeze(_plain_mapping(self.required_action)))
        object.__setattr__(self, "preflight", _freeze(_plain_mapping(self.preflight)))
        object.__setattr__(self, "confirmation", _freeze(_plain_mapping(self.confirmation)))
        object.__setattr__(self, "canonical_draft", _freeze(_plain_mapping(self.canonical_draft)))
        object.__setattr__(self, "canonical_draft_hash", _safe_text(self.canonical_draft_hash))

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "reason_code": self.reason_code,
            "message": self.message,
            "risk_level": self.risk_level,
            "required_action": _thaw(self.required_action),
            "preflight": _thaw(self.preflight),
            "confirmation": _thaw(self.confirmation),
        }


def _plain_mapping(value: Any) -> dict[str, Any]:
    copied = _plain_json(value)
    return copied if type(copied) is dict else {}


class SafetyGate:
    def __init__(
        self,
        capability_registry: Optional[CapabilityRegistry] = None,
        preflight_runner: Optional[Callable[..., Mapping[str, Any]]] = None,
        confirmation_store: Optional[InMemoryConfirmationStore] = None,
        canonical_draft_builder: Optional[
            Callable[[CapabilityOption, Mapping[str, Any], DiagnosisScope], Mapping[str, Any]]
        ] = None,
    ) -> None:
        self._registry = capability_registry or get_default_capability_registry()
        self._preflight_runner = preflight_runner
        self._confirmation_store = confirmation_store or get_default_confirmation_store()
        self._canonical_draft_builder = canonical_draft_builder or build_canonical_task_draft

    def evaluate(
        self,
        action: Mapping[str, Any],
        scope: DiagnosisScope,
        user_id: int,
    ) -> SafetyDecision:
        if type(action) is not dict:
            return self._decision("deny", "invalid_action", "action must be a plain object", "forbidden")
        if "task_definition_draft" in action:
            return self._decision(
                "deny",
                "client_draft_forbidden",
                "Agent actions cannot carry a client-built Task Center draft",
                "forbidden",
            )
        source = _safe_text(
            action.get("source") if action.get("source") not in (None, "") else action.get("execution_source")
        ).strip().lower()
        if source == "inline_script":
            return self._decision(
                "deny",
                "inline_script_forbidden",
                "Agent actions cannot use inline_script",
                "forbidden",
            )
        if source not in CAPABILITY_SOURCES:
            return self._decision("deny", "invalid_source", "unsupported capability source", "forbidden")
        if self._contains_free_command(action):
            return self._decision(
                "deny",
                "free_command_forbidden",
                "Agent actions cannot contain free commands or generated scripts",
                "forbidden",
            )
        try:
            if isinstance(scope, DiagnosisScope):
                scope = DiagnosisScope.from_dict(scope.to_dict())
            elif type(scope) is dict:
                scope = DiagnosisScope.from_dict(scope)
            else:
                raise ValueError("invalid scope type")
        except (TypeError, ValueError):
            return self._decision("deny", "invalid_scope", "invalid diagnosis scope", "forbidden")

        role_key = _safe_text(action.get("role_key")).strip()
        try:
            role = self._registry.get_role(role_key)
        except Exception:
            role = None
        if role is None:
            return self._decision(
                "deny",
                "role_not_declared",
                "a published authoritative role declaration is required",
                "forbidden",
            )

        try:
            option = self._registry.find_candidate(
                source,
                action.get("source_id") if action.get("source_id") not in (None, "") else action.get("id"),
                scope,
                role,
                user_id,
            )
        except (TypeError, ValueError):
            option = None
        if option is None:
            return self._decision("deny", "option_missing", "registered capability option not found", "forbidden")
        capability_name = _capability_name(option)
        is_cpu_role = role_key == CPU_ROLE_KEY
        is_cpu_auto_capability = (
            is_cpu_role and capability_name in CPU_AUTO_CAPABILITIES
        )
        if is_cpu_role and capability_name in CPU_DENIED_CAPABILITIES:
            return self._decision(
                "deny",
                "cpu_capability_denied",
                "capability is denied for CPU diagnosis execution",
                "forbidden",
            )
        if option.risk_level == "forbidden":
            return self._decision(
                "deny",
                "forbidden_capability",
                "capability is forbidden for Agent execution",
                "forbidden",
            )
        effective_risk_level = option.risk_level
        is_dump = capability_name == "thread_dump" and option.source == "mcp_tool"
        if is_dump and role_key != "thread-concurrency-role":
            return self._decision("deny", "role_mismatch", "Thread dump requires the concurrency role", "forbidden")
        if (is_cpu_role and capability_name in CPU_CONFIRM_CAPABILITIES) or (is_dump and effective_risk_level == "low"):
            effective_risk_level = "medium"
        supplied = action.get("confirmation")
        token = supplied.get("token") if type(supplied) is dict else None
        requires_confirmation = (
            effective_risk_level in {"medium", "high"}
            or str(option.category).strip().lower() == "remediation"
        )
        task5_profiler_adapter_ready = bool(
            ((is_cpu_role and capability_name in CPU_CONFIRM_CAPABILITIES) or is_dump)
            and _safe_text(option.unavailable_reason.get("code"))
            == "execution_adapter_missing"
        )
        if not option.available and not task5_profiler_adapter_ready:
            reason_code = _safe_text(option.unavailable_reason.get("code"), "option_unavailable")
            message = _safe_text(
                option.unavailable_reason.get("message"),
                "capability option is unavailable",
            )
            confirmation_before_adapter = bool(
                requires_confirmation
                and not token
                and is_cpu_role
                and capability_name in CPU_CONFIRM_CAPABILITIES
                and reason_code == "execution_adapter_missing"
            )
            if not confirmation_before_adapter:
                if reason_code in _NEED_ACTION_CODES:
                    return self._decision(
                        "need_action",
                        reason_code,
                        message,
                        effective_risk_level,
                        required_action=self._required_action(reason_code, option),
                    )
                if reason_code in _DENY_UNAVAILABLE_CODES:
                    return self._decision("deny", reason_code, message, effective_risk_level)
                return self._decision("deny", reason_code, message, effective_risk_level)

        try:
            canonical_draft = _plain_mapping(
                self._canonical_draft_builder(option, action, scope)
            )
            if not canonical_draft:
                raise ValueError("empty canonical draft")
            canonical_draft_hash = _canonical_hash(canonical_draft)
        except (TypeError, ValueError):
            return self._decision(
                "deny",
                "invalid_action",
                "action cannot be converted to a canonical Task Center draft",
                "forbidden",
            )

        binding = None
        if requires_confirmation:
            binding = self._confirmation_binding(
                option,
                action,
                scope,
                user_id,
                canonical_draft_hash,
            )
            if not token:
                confirmation = self._confirmation_store.issue(binding)
                return self._decision(
                    "need_confirmation",
                    "confirmation_required",
                    (
                        CPU_PROFILER_CONFIRMATION_REASON
                        if is_cpu_role and capability_name in CPU_CONFIRM_CAPABILITIES
                        else "explicit confirmation is required for this bound action"
                    ),
                    effective_risk_level,
                    confirmation=confirmation,
                    canonical_draft=canonical_draft,
                    canonical_draft_hash=canonical_draft_hash,
                )

        preflight = self._run_preflight(option, action, scope, user_id, canonical_draft)
        if not preflight.get("can_run", False):
            status = _safe_text(preflight.get("status"), "preflight_required")
            reason_code = _safe_text(preflight.get("reason_code")).strip()
            message = _safe_text(
                preflight.get("message"),
                "Task Center preflight requires an action",
            )
            if status in {"unauthorized", "forbidden", "invalid"}:
                return self._decision(
                    "deny",
                    reason_code or "preflight_denied",
                    message,
                    effective_risk_level,
                    preflight=preflight,
                    canonical_draft=canonical_draft,
                    canonical_draft_hash=canonical_draft_hash,
                )
            return self._decision(
                "need_action",
                reason_code or "preflight_required",
                message,
                effective_risk_level,
                required_action=self._required_action(
                    reason_code or "preflight_required",
                    option,
                    preflight,
                ),
                preflight=preflight,
                canonical_draft=canonical_draft,
                canonical_draft_hash=canonical_draft_hash,
            )

        if requires_confirmation:
            consume_status = self._confirmation_store.consume(token, binding)
            if consume_status == "accepted":
                return self._decision(
                    "allow",
                    "confirmed",
                    "bound confirmation accepted",
                    effective_risk_level,
                    preflight=preflight,
                    canonical_draft=canonical_draft,
                    canonical_draft_hash=canonical_draft_hash,
                )
            reason_code = (
                "confirmation_expired"
                if consume_status == "expired"
                else "confirmation_mismatch"
            )
            confirmation = self._confirmation_store.issue(binding)
            return self._decision(
                "need_confirmation",
                reason_code,
                (
                    CPU_PROFILER_CONFIRMATION_REASON
                    if is_cpu_role and capability_name in CPU_CONFIRM_CAPABILITIES
                    else "explicit confirmation is required for this bound action"
                ),
                effective_risk_level,
                preflight=preflight,
                confirmation=confirmation,
                canonical_draft=canonical_draft,
                canonical_draft_hash=canonical_draft_hash,
            )

        return self._decision(
            "allow",
            "cpu_auto_authorized" if is_cpu_auto_capability else "authorized",
            (
                "low-risk CPU capability is authorized for automatic execution"
                if is_cpu_auto_capability
                else "capability is authorized and ready"
            ),
            effective_risk_level,
            preflight=preflight,
            canonical_draft=canonical_draft,
            canonical_draft_hash=canonical_draft_hash,
        )

    def _run_preflight(
        self,
        option: CapabilityOption,
        action: Mapping[str, Any],
        scope: DiagnosisScope,
        user_id: int,
        canonical_draft: Mapping[str, Any],
    ) -> dict[str, Any]:
        if self._preflight_runner is None:
            return {"can_run": True, "status": "ready"}
        runner = self._preflight_runner
        signature = inspect.signature(runner)
        kwargs = {
            "option": option,
            "action": action,
            "scope": scope,
            "user_id": user_id,
            "canonical_draft": _plain_mapping(canonical_draft),
        }
        if any(
            parameter.kind == inspect.Parameter.VAR_KEYWORD
            for parameter in signature.parameters.values()
        ):
            result = runner(**kwargs)
        else:
            result = runner(
                **{name: value for name, value in kwargs.items() if name in signature.parameters}
            )
        if type(result) is not dict:
            return {
                "can_run": False,
                "status": "failed",
                "message": "preflight runner returned an invalid result",
            }
        copied = _plain_mapping(result)
        return copied or {
            "can_run": False,
            "status": "failed",
            "message": "preflight runner returned an invalid result",
        }

    def _contains_free_command(self, value: Any) -> bool:
        if type(value) is dict:
            for key, child in value.items():
                if type(key) is not str:
                    return True
                normalized = normalize_security_key(key)
                if not normalized:
                    return True
                segments = set(normalized.split("_"))
                if normalized in _FREE_COMMAND_KEYS or segments & {
                    "command",
                    "commands",
                    "cmd",
                    "shell",
                    "script",
                    "draft",
                }:
                    return True
                if self._contains_free_command(child):
                    return True
        elif type(value) in {list, tuple}:
            return any(self._contains_free_command(item) for item in value)
        return False

    def _confirmation_binding(
        self,
        option: CapabilityOption,
        action: Mapping[str, Any],
        scope: DiagnosisScope,
        user_id: int,
        canonical_draft_hash: str,
    ) -> dict[str, Any]:
        params = _plain_json(action.get("params", {}))
        if params is _INVALID:
            params = {}
        return {
            "user_id": int(user_id),
            "session_id": _safe_text(action.get("session_id")),
            "plan_id": _safe_text(action.get("plan_id")),
            "action_id": _safe_text(action.get("action_id")),
            "role_key": option.role_key,
            "source": option.source,
            "source_id": option.source_id,
            "scope_key": scope.stable_key(),
            "params": params,
            "canonical_draft_hash": canonical_draft_hash,
            "source_revision_digest": option.source_revision_digest,
        }

    def _required_action(
        self,
        reason_code: str,
        option: CapabilityOption,
        preflight: Optional[Mapping[str, Any]] = None,
    ) -> dict[str, Any]:
        action_type = {
            "distribution_required": "toolbox_distribution",
            "execution_adapter_missing": "bind_execution_adapter",
            "mcp_disconnected": "reconnect_mcp",
            "target_unresolved": "resolve_runtime_target",
            "tool_definition_missing": "refresh_mcp_tools",
            "source_revision_missing": "refresh_capability_revision",
            "preflight_required": "task_center_preflight",
        }.get(reason_code, "manual_intervention")
        return {
            "type": action_type,
            "source": option.source,
            "source_id": option.source_id,
            "preflight_status": _safe_text((preflight or {}).get("status")),
        }

    def _decision(
        self,
        status: str,
        reason_code: str,
        message: str,
        risk_level: str,
        *,
        required_action: Optional[Mapping[str, Any]] = None,
        preflight: Optional[Mapping[str, Any]] = None,
        confirmation: Optional[Mapping[str, Any]] = None,
        canonical_draft: Optional[Mapping[str, Any]] = None,
        canonical_draft_hash: str = "",
    ) -> SafetyDecision:
        return SafetyDecision(
            status=status,
            reason_code=reason_code,
            message=message,
            risk_level=risk_level,
            required_action=required_action or {},
            preflight=preflight or {},
            confirmation=confirmation or {},
            canonical_draft=canonical_draft or {},
            canonical_draft_hash=canonical_draft_hash,
        )


_default_confirmation_store: Optional[InMemoryConfirmationStore] = None
_default_gate: Optional[SafetyGate] = None


def get_default_confirmation_store() -> InMemoryConfirmationStore:
    global _default_confirmation_store
    if _default_confirmation_store is None:
        _default_confirmation_store = InMemoryConfirmationStore()
    return _default_confirmation_store


def get_default_safety_gate() -> SafetyGate:
    global _default_gate
    if _default_gate is None:
        _default_gate = SafetyGate()
    return _default_gate
