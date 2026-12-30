from __future__ import annotations

import inspect
import json
from dataclasses import dataclass, field
from datetime import datetime, timezone
from math import isfinite
from pathlib import Path
from types import MappingProxyType, SimpleNamespace
from typing import TYPE_CHECKING, Any, Callable, Iterable, Mapping, Optional

from models.db import db
from services.authorization_service import AuthorizationService

from .contracts import DiagnosisScope, normalize_security_key
from .scope_resolver import ScopeResolver

if TYPE_CHECKING:
    from backend.agent.diagnosis_role_registry import DiagnosisRoleRegistry


def get_default_diagnosis_role_registry():
    from backend.agent.diagnosis_role_registry import get_default_diagnosis_role_registry as load_registry

    return load_registry()


CAPABILITY_SOURCES = frozenset(
    {
        "diagnosis_capability",
        "tool_package",
        "script_template",
        "mcp_tool",
        "platform_tool",
    }
)
RISK_LEVELS = frozenset({"low", "medium", "high", "forbidden"})
SOURCE_PRIORITY = {
    "diagnosis_capability": 0,
    "tool_package": 1,
    "script_template": 2,
    "mcp_tool": 3,
    "platform_tool": 4,
}
_UNSAFE_SNAPSHOT_KEYS = frozenset(
    {
        "arthas_command",
        "command",
        "commands",
        "cmd",
        "connection",
        "connection_id",
        "connection_object",
        "credential",
        "credentials",
        "dsl",
        "executor",
        "handler",
        "handler_key",
        "launch_command",
        "llm_prompt",
        "password",
        "rendered_command",
        "script",
        "script_body",
        "secret",
        "source_url",
        "token",
    }
)
_SENSITIVE_KEY_MARKERS = (
    "access_key",
    "api_key",
    "authorization",
    "cookie",
    "credential",
    "password",
    "private_key",
    "secret",
    "token",
)
_EXECUTABLE_KEY_SEGMENTS = frozenset(
    {
        "cmd",
        "command",
        "commands",
        "dsl",
        "executor",
        "handler",
        "prompt",
        "script",
        "shell",
        "sql",
    }
)
_SCHEMA_KEYS = frozenset(
    {
        "$defs",
        "$ref",
        "additionalProperties",
        "allOf",
        "anyOf",
        "const",
        "definitions",
        "description",
        "enum",
        "exclusiveMaximum",
        "exclusiveMinimum",
        "format",
        "items",
        "maxItems",
        "maxLength",
        "maximum",
        "minItems",
        "minLength",
        "multipleOf",
        "minimum",
        "not",
        "nullable",
        "oneOf",
        "pattern",
        "properties",
        "required",
        "title",
        "type",
        "uniqueItems",
    }
)
_SOURCE_SNAPSHOT_KEYS = frozenset(
    {
        "capability_id",
        "category",
        "id",
        "name",
        "reference_id",
        "reference_type",
        "registration_id",
        "requires_distribution",
        "risk_level",
        "runtime",
        "source",
        "source_id",
        "status",
        "template_id",
        "tool_name",
        "tool_package_id",
        "version",
    }
)


def _freeze(value: Any) -> Any:
    if type(value) is dict:
        return MappingProxyType({str(key): _freeze(child) for key, child in value.items()})
    if type(value) in {list, tuple}:
        return tuple(_freeze(item) for item in value)
    return value


def _thaw(value: Any) -> Any:
    if type(value) is MappingProxyType:
        return {str(key): _thaw(child) for key, child in value.items()}
    if type(value) is tuple:
        return [_thaw(item) for item in value]
    return value


def _safe_text(value: Any, default: str = "") -> str:
    if type(value) is str:
        return value
    if type(value) in {int, float, bool}:
        if type(value) is float and not isfinite(value):
            return default
        return str(value)
    return default


def _safe_bool(value: Any, default: bool = False) -> bool:
    if type(value) is bool:
        return value
    if type(value) is int and value in {0, 1}:
        return bool(value)
    return default


def _safe_scalar(value: Any) -> Any:
    if value is None or type(value) in {str, int, bool}:
        return value
    if type(value) is float and isfinite(value):
        return value
    return None


def _normalized_key(value: Any) -> str:
    return normalize_security_key(value)


def _unsafe_public_key(value: Any) -> bool:
    normalized = _normalized_key(value)
    if not normalized:
        return True
    if normalized in _UNSAFE_SNAPSHOT_KEYS:
        return True
    if any(marker in normalized for marker in _SENSITIVE_KEY_MARKERS):
        return True
    return bool(set(normalized.split("_")) & _EXECUTABLE_KEY_SEGMENTS)


def _json_object(value: Any) -> dict[str, Any]:
    if type(value) is dict:
        return value.copy()
    if type(value) is str:
        try:
            parsed = json.loads(value or "{}")
        except (TypeError, ValueError):
            return {}
        return parsed if type(parsed) is dict else {}
    return {}


def _json_list(value: Any) -> list[Any]:
    if type(value) is list:
        return list(value)
    if type(value) is tuple:
        return list(value)
    if type(value) is str:
        try:
            parsed = json.loads(value or "[]")
        except (TypeError, ValueError):
            return []
        return parsed if type(parsed) is list else []
    return []


def _normalize_risk(value: Any, default: str = "low") -> str:
    risk = _safe_text(value, default).strip().lower() or default
    aliases = {
        "critical": "forbidden",
        "deny": "forbidden",
        "blocked": "forbidden",
        "moderate": "medium",
    }
    risk = aliases.get(risk, risk)
    return risk if risk in RISK_LEVELS else "medium"


def _reason(code: str = "", message: str = "") -> dict[str, str]:
    if not code and not message:
        return {}
    return {"code": code, "message": message or code}


def _sanitize_snapshot_reason(value: Any) -> dict[str, str]:
    if type(value) is not dict:
        return {}
    code = _safe_text(value.get("code")).strip()
    message = _safe_text(value.get("message")).strip()
    return _reason(code, message) if code or message else {}


def _sanitize_snapshot(value: Any) -> Any:
    if type(value) is not dict:
        return {}
    sanitized = {}
    for key, child in value.items():
        if type(key) is not str or key not in _SOURCE_SNAPSHOT_KEYS or _unsafe_public_key(key):
            continue
        scalar = _safe_scalar(child)
        if scalar is not None:
            sanitized[key] = scalar
    return sanitized


def _sanitize_schema(value: Any) -> dict[str, Any]:
    if type(value) is not dict:
        return {}
    sanitized: dict[str, Any] = {}
    for key, child in value.items():
        if type(key) is not str or key not in _SCHEMA_KEYS or _unsafe_public_key(key):
            continue
        if key in {"default", "examples"}:
            continue
        if key == "properties":
            if type(child) is not dict:
                continue
            properties = {}
            for property_name, property_schema in child.items():
                if type(property_name) is not str or _unsafe_public_key(property_name):
                    continue
                if type(property_schema) is not dict:
                    continue
                properties[property_name] = _sanitize_schema(property_schema)
            sanitized[key] = properties
            continue
        if key in {"$defs", "definitions"}:
            if type(child) is not dict:
                continue
            definitions = {}
            for definition_name, definition_schema in child.items():
                if type(definition_name) is not str or _unsafe_public_key(definition_name):
                    continue
                if type(definition_schema) is not dict:
                    continue
                definitions[definition_name] = _sanitize_schema(definition_schema)
            sanitized[key] = definitions
            continue
        if key in {"allOf", "anyOf", "oneOf"}:
            if type(child) is not list:
                continue
            sanitized[key] = [
                _sanitize_schema(item)
                for item in child
                if type(item) is dict
            ]
            continue
        if key in {"items", "not", "additionalProperties"}:
            if type(child) is dict:
                sanitized[key] = _sanitize_schema(child)
            elif type(child) is bool and key == "additionalProperties":
                sanitized[key] = child
            continue
        if key == "required":
            if type(child) is not list:
                continue
            sanitized[key] = [
                item
                for item in child
                if type(item) is str and not _unsafe_public_key(item)
            ]
            continue
        if key == "enum":
            if type(child) is not list:
                continue
            sanitized[key] = [item for item in child if _safe_scalar(item) is not None]
            continue
        if key == "$ref":
            if type(child) is str and child.startswith("#"):
                sanitized[key] = child
            continue
        scalar = _safe_scalar(child)
        if scalar is not None:
            sanitized[key] = scalar
    properties = sanitized.get("properties")
    required = sanitized.get("required")
    if type(properties) is dict and type(required) is list:
        sanitized["required"] = [name for name in required if name in properties]
    return sanitized


def _sanitize_evidence(value: Any) -> Any:
    if type(value) is dict:
        return _sanitize_schema(value)
    if type(value) in {list, tuple}:
        sanitized = []
        for item in value:
            scalar = _safe_scalar(item)
            if scalar is not None:
                sanitized.append(scalar)
            elif type(item) is dict:
                sanitized.append(_sanitize_schema(item))
        return sanitized
    scalar = _safe_scalar(value)
    return scalar if scalar is not None else []


def _safe_rows(value: Any) -> tuple[dict[str, Any], ...]:
    if type(value) not in {list, tuple}:
        return ()
    return tuple(item for item in value if type(item) is dict)


def _first_plain_object(*values: Any) -> dict[str, Any]:
    for value in values:
        parsed = _json_object(value)
        if parsed:
            return parsed
    return {}


def _first_public_value(*values: Any, default: Any = None) -> Any:
    for value in values:
        if _safe_scalar(value) is not None:
            if value not in (None, ""):
                return value
        elif type(value) in {dict, list, tuple}:
            return value
    return default


@dataclass(frozen=True)
class CapabilityOption:
    source: str
    source_id: str
    name: str
    description: str = ""
    category: str = ""
    version: str = ""
    parameters_schema: Mapping[str, Any] = field(default_factory=dict)
    evidence_expectation: Any = field(default_factory=tuple)
    risk_level: str = "low"
    status: str = "available"
    scope_allowed: bool = True
    available: bool = True
    unavailable_reason: Mapping[str, str] = field(default_factory=dict)
    source_snapshot: Mapping[str, Any] = field(default_factory=dict)
    role_key: str = ""
    reference_type: str = "tool"
    reference_id: str = ""
    runtime: str = ""
    requires_distribution: bool = False
    source_revision_digest: str = ""

    def __post_init__(self) -> None:
        source = _safe_text(self.source).strip().lower()
        if source not in CAPABILITY_SOURCES:
            raise ValueError(f"unsupported capability source: {source or '<empty>'}")
        object.__setattr__(self, "source", source)
        source_id = _safe_text(self.source_id).strip()
        object.__setattr__(self, "source_id", source_id)
        object.__setattr__(self, "name", _safe_text(self.name, source_id).strip() or source_id)
        object.__setattr__(self, "description", _safe_text(self.description))
        object.__setattr__(self, "category", _safe_text(self.category))
        object.__setattr__(self, "version", _safe_text(self.version))
        object.__setattr__(self, "risk_level", _normalize_risk(self.risk_level))
        object.__setattr__(self, "status", _safe_text(self.status, "available").strip().lower())
        object.__setattr__(self, "parameters_schema", _freeze(_sanitize_schema(self.parameters_schema)))
        object.__setattr__(self, "evidence_expectation", _freeze(_sanitize_evidence(self.evidence_expectation)))
        object.__setattr__(self, "unavailable_reason", _freeze(_sanitize_snapshot_reason(self.unavailable_reason)))
        object.__setattr__(self, "source_snapshot", _freeze(_sanitize_snapshot(self.source_snapshot)))
        object.__setattr__(self, "role_key", _safe_text(self.role_key))
        object.__setattr__(self, "reference_type", _safe_text(self.reference_type, "tool"))
        object.__setattr__(self, "reference_id", _safe_text(self.reference_id, source_id))
        object.__setattr__(self, "runtime", _safe_text(self.runtime))
        object.__setattr__(self, "scope_allowed", _safe_bool(self.scope_allowed))
        object.__setattr__(self, "available", _safe_bool(self.available))
        object.__setattr__(self, "requires_distribution", _safe_bool(self.requires_distribution))
        revision_digest = _safe_text(self.source_revision_digest).strip().lower()
        if len(revision_digest) != 64 or any(
            character not in "0123456789abcdef" for character in revision_digest
        ):
            revision_digest = ""
        object.__setattr__(self, "source_revision_digest", revision_digest)

    def to_dict(self) -> dict[str, Any]:
        return {
            "capability_key": f"{self.source}:{self.source_id}",
            "source": self.source,
            "source_id": self.source_id,
            "name": self.name,
            "description": self.description,
            "category": self.category,
            "version": self.version,
            "parameters_schema": _thaw(self.parameters_schema),
            "evidence_expectation": _thaw(self.evidence_expectation),
            "risk_level": self.risk_level,
            "status": self.status,
            "scope_allowed": self.scope_allowed,
            "available": self.available,
            "unavailable_reason": _thaw(self.unavailable_reason),
            "source_snapshot": _thaw(self.source_snapshot),
            "role_key": self.role_key,
            "reference_type": self.reference_type,
            "reference_id": self.reference_id,
            "runtime": self.runtime,
            "requires_distribution": self.requires_distribution,
            "source_revision_digest": self.source_revision_digest,
        }


class CapabilityRegistry:
    def __init__(
        self,
        *,
        scope_resolver: Optional[ScopeResolver] = None,
        authorization_checker: Optional[Callable[[DiagnosisScope, int], Any]] = None,
        task_center_provider: Optional[Callable[..., Iterable[Mapping[str, Any]]]] = None,
        skill_provider: Optional[Callable[..., Iterable[Mapping[str, Any]]]] = None,
        mcp_registration_provider: Optional[Callable[..., Iterable[Mapping[str, Any]]]] = None,
        platform_tool_provider: Optional[Callable[..., Iterable[Mapping[str, Any]]]] = None,
        role_registry: Optional[DiagnosisRoleRegistry] = None,
    ) -> None:
        self._scope_resolver = scope_resolver or ScopeResolver(
            database=db,
            k8s_resolver=self._resolve_runtime_scope,
        )
        self._authorization_checker = authorization_checker or self._default_authorization
        self._task_center_provider = task_center_provider or self._default_task_center_provider
        self._skill_provider = skill_provider or self._default_skill_provider
        self._mcp_registration_provider = (
            mcp_registration_provider or self._default_mcp_registration_provider
        )
        self._platform_tool_provider = platform_tool_provider or self._default_platform_tool_provider
        self._role_registry = (
            role_registry
            if role_registry is not None
            else self._load_default_role_registry()
        )

    def list_available(
        self,
        scope: DiagnosisScope,
        role: Any,
        user_id: int,
    ) -> list[CapabilityOption]:
        return [
            option
            for option in self.list_candidates(scope, role, user_id)
            if option.available
        ]

    def list_candidates(
        self,
        scope: DiagnosisScope,
        role: Any,
        user_id: int,
    ) -> list[CapabilityOption]:
        scope = self._validate_scope(scope)
        role = self._validate_role(role)

        refreshed_scope = self._scope_resolver.resolve(scope, user_id)
        authorized, authorization_message = self._authorization(scope, user_id)
        candidates = []
        candidates.extend(
            self._normalize_task_center_rows(
                _safe_rows(self._call_provider(self._task_center_provider, user_id, refreshed_scope)),
                role,
                refreshed_scope,
                user_id,
                authorized,
                authorization_message,
            )
        )
        candidates.extend(
            self._normalize_skill_rows(
                _safe_rows(self._call_provider(self._skill_provider, user_id, refreshed_scope)),
                role,
                refreshed_scope,
                authorized,
                authorization_message,
            )
        )
        candidates.extend(
            self._normalize_mcp_rows(
                _safe_rows(self._call_provider(self._mcp_registration_provider, user_id, refreshed_scope)),
                role,
                refreshed_scope,
                user_id,
                authorized,
                authorization_message,
            )
        )
        candidates.extend(
            self._normalize_platform_rows(
                _safe_rows(self._call_provider(self._platform_tool_provider, user_id, refreshed_scope)),
                role,
                refreshed_scope,
                authorized,
                authorization_message,
            )
        )
        return sorted(candidates, key=self._sort_key)

    def find_candidate(
        self,
        source: str,
        source_id: Any,
        scope: DiagnosisScope,
        role: Any,
        user_id: int,
    ) -> Optional[CapabilityOption]:
        normalized_source = _safe_text(source).strip().lower()
        normalized_id = _safe_text(source_id).strip()
        for option in self.list_candidates(scope, role, user_id):
            if option.source == normalized_source and option.source_id == normalized_id:
                return option
        return None

    def get_role(self, role_key: str) -> Any:
        role_key = _safe_text(role_key).strip()
        if not role_key:
            return None
        role = self._role_registry.get_published(role_key)
        if role is None:
            return None
        if _safe_text(getattr(role, "role_key", "")).strip() != role_key:
            return None
        if _safe_text(getattr(role, "status", "")).strip().lower() != "published":
            return None
        return role

    def _normalize_task_center_rows(
        self,
        rows: Iterable[Mapping[str, Any]],
        role: Any,
        scope: DiagnosisScope,
        user_id: int,
        authorized: bool,
        authorization_message: str,
    ) -> list[CapabilityOption]:
        options = []
        for raw in rows or []:
            row = raw.copy()
            source = _safe_text(row.get("source")).strip().lower()
            if source not in {"diagnosis_capability", "tool_package", "script_template"}:
                continue
            source_id = self._source_id(row)
            if not source_id:
                continue
            reference_id = _safe_text(row.get("reference_id")).strip()
            if not reference_id:
                reference_id = (
                    _safe_text(row.get("name")).strip() or source_id
                    if source in {"tool_package", "script_template"}
                    else source_id
                )
            status = _safe_text(row.get("status"), "active").strip().lower()
            reason_code = ""
            reason_message = ""
            if source == "diagnosis_capability" and status not in {"active", "published"}:
                reason_code, reason_message = "unpublished", "diagnosis capability is not published"
            elif source == "tool_package" and status not in {
                "active",
                "available",
                "published",
            }:
                reason_code, reason_message = "inactive", f"{source} is not active"
            elif source == "script_template":
                publication_status = _safe_text(
                    row.get("publication_status"),
                    status or "draft",
                ).strip().lower()
                row["status"] = publication_status
                owner_user_id = row.get("owner_user_id")
                if owner_user_id in (None, ""):
                    owner_user_id = row.get("created_by")
                if owner_user_id != user_id:
                    reason_code, reason_message = (
                        "foreign_owner",
                        "script template belongs to another user",
                    )
                elif publication_status != "published":
                    reason_code, reason_message = (
                        "unpublished",
                        "script template is not published for Agent use",
                    )
                if not _safe_text(row.get("risk_level")).strip():
                    row["risk_level"] = "medium"
            elif source == "tool_package" and _safe_bool(
                row.get("requires_distribution")
            ) and not _safe_bool(row.get("distributed"), True):
                reason_code, reason_message = (
                    "distribution_required",
                    "tool package is not distributed to the current target",
                )
            if not reason_code and not self._task_center_adapter_id(source_id):
                reason_code, reason_message = (
                    "execution_adapter_missing",
                    "Task Center has no execution adapter for this source ID",
                )
            if not reason_code and not self._valid_revision_digest(
                row.get("source_revision_digest")
            ):
                reason_code, reason_message = (
                    "source_revision_missing",
                    "authoritative source revision digest is unavailable",
                )
            if not reason_code and source == "diagnosis_capability":
                reason_code, reason_message = self._evidence_adapter_reason(source, row)

            reference_type = (
                "skill" if _safe_text(row.get("reference_type")) == "skill" else "tool"
            )
            return_options = self._build_option(
                row,
                source=source,
                source_id=source_id,
                reference_type=reference_type,
                reference_id=reference_id,
                role=role,
                scope=scope,
                authorized=authorized,
                authorization_message=authorization_message,
                initial_reason=(reason_code, reason_message),
            )
            options.append(return_options)
        return options

    def _normalize_skill_rows(
        self,
        rows: Iterable[Mapping[str, Any]],
        role: Any,
        scope: DiagnosisScope,
        authorized: bool,
        authorization_message: str,
    ) -> list[CapabilityOption]:
        options = []
        for raw in rows or []:
            row = raw.copy()
            immutable_id = self._source_id(row)
            if not immutable_id:
                continue
            mapped_capability_id = _safe_text(row.get("capability_id")).strip()
            mapped = self._task_center_adapter_id(mapped_capability_id)
            source_id = mapped_capability_id if mapped else f"skill:{immutable_id}"
            status = _safe_text(row.get("status"), "draft").strip().lower()
            if status != "published":
                initial_reason = ("unpublished", "diagnostic skill is not published")
            elif not mapped:
                initial_reason = (
                    "execution_adapter_missing",
                    "Skill is not mapped to a Task Center diagnosis capability",
                )
            elif not self._valid_revision_digest(row.get("source_revision_digest")):
                initial_reason = (
                    "source_revision_missing",
                    "authoritative diagnosis capability revision is unavailable",
                )
            else:
                initial_reason = self._evidence_adapter_reason("diagnosis_capability", row)
            options.append(
                self._build_option(
                    row,
                    source="diagnosis_capability",
                    source_id=source_id,
                    reference_type="skill",
                    reference_id=_safe_text(row.get("name"), source_id),
                    role=role,
                    scope=scope,
                    authorized=authorized,
                    authorization_message=authorization_message,
                    initial_reason=initial_reason,
                )
            )
        return options

    def _normalize_mcp_rows(
        self,
        rows: Iterable[Mapping[str, Any]],
        role: Any,
        scope: DiagnosisScope,
        user_id: int,
        authorized: bool,
        authorization_message: str,
    ) -> list[CapabilityOption]:
        from api.mcp_proxy import mcp_source_revision_digest, mcp_tool_parameters_schema

        options = []
        for raw in rows or []:
            registration = raw.copy()
            registration_id = _safe_text(
                _first_public_value(registration.get("id"), registration.get("token_id"))
            )
            if not registration_id:
                continue
            tool_rows = registration.get("tools")
            if type(tool_rows) not in {list, tuple}:
                tool_rows = []
            tools = {
                _safe_text(tool.get("name")): tool.copy()
                for tool in tool_rows
                if type(tool) is dict and _safe_text(tool.get("name"))
            }
            allowlist = [
                item.strip()
                for item in _json_list(registration.get("allowed_tools_json"))
                if type(item) is str and item.strip()
            ]
            base_reason = self._mcp_registration_reason(registration, scope, user_id, allowlist)
            for tool_name in allowlist or [""]:
                tool = tools.get(tool_name, {})
                try:
                    revision_digest = _safe_text(
                        tool.get("source_revision_digest")
                        or mcp_source_revision_digest(registration, tool)
                    ).strip().lower()
                except (TypeError, ValueError):
                    revision_digest = ""
                row = {
                    "name": tool_name or _safe_text(registration.get("name"), "mcp-tool"),
                    "description": _safe_text(
                        tool.get("description"),
                        _safe_text(registration.get("description")),
                    ),
                    "category": _safe_text(tool.get("category"), "mcp"),
                    "version": _safe_text(
                        tool.get("version"),
                        _safe_text(registration.get("version")),
                    ),
                    "status": "active" if _safe_bool(registration.get("is_active")) else "inactive",
                    "risk_level": _first_public_value(
                        tool.get("risk_level"),
                        default=self._infer_tool_risk(tool_name),
                    ),
                    "parameters_schema": mcp_tool_parameters_schema(tool),
                    "evidence_expectation": _first_public_value(
                        tool.get("evidence_expectation"),
                        default=["mcp_result"],
                    ),
                    "registration_id": registration_id,
                    "tool_name": tool_name,
                    "scope_type": registration.get("scope_type"),
                    "scope_json": _json_object(registration.get("scope_json")),
                    "source_revision_digest": revision_digest,
                    "source_snapshot": {
                        "source": "mcp_tool",
                        "source_id": f"{registration_id}:{tool_name or 'invalid'}",
                        "registration_id": registration_id,
                        "tool_name": tool_name,
                        "status": "active" if _safe_bool(registration.get("is_active")) else "inactive",
                    },
                }
                reason = base_reason
                if not tool_name and not reason[0]:
                    reason = ("invalid_allowlist", "MCP registration has no usable tool allowlist")
                elif tool_name and not tool and not reason[0]:
                    reason = ("tool_definition_missing", "MCP tool definition is unavailable")
                elif tool_name and not self._valid_mcp_tool_definition(tool) and not reason[0]:
                    reason = ("tool_definition_invalid", "MCP tool definition is invalid")
                elif tool_name and not self._valid_revision_digest(revision_digest) and not reason[0]:
                    reason = (
                        "source_revision_missing",
                        "authoritative MCP source revision digest is unavailable",
                    )
                if not reason[0]:
                    reason = self._evidence_adapter_reason("mcp_tool", row)
                options.append(
                    self._build_option(
                        row,
                        source="mcp_tool",
                        source_id=f"{registration_id}:{tool_name or 'invalid'}",
                        reference_type="mcp_tool",
                        reference_id=tool_name,
                        role=role,
                        scope=scope,
                        authorized=authorized,
                        authorization_message=authorization_message,
                        initial_reason=reason,
                    )
                )
        return options

    def _normalize_platform_rows(
        self,
        rows: Iterable[Mapping[str, Any]],
        role: Any,
        scope: DiagnosisScope,
        authorized: bool,
        authorization_message: str,
    ) -> list[CapabilityOption]:
        options = []
        for raw in rows or []:
            row = raw.copy()
            source_id = self._source_id(row)
            if not source_id:
                continue
            status = _safe_text(row.get("status"), "available").strip().lower()
            initial_reason = (
                ("", "")
                if status in {"active", "available", "published"}
                else ("inactive", "platform tool is not available")
            )
            if not initial_reason[0]:
                initial_reason = (
                    "execution_adapter_missing",
                    "Task Center has no platform tool execution adapter",
                )
            options.append(
                self._build_option(
                    row,
                    source="platform_tool",
                    source_id=source_id,
                    reference_type="tool",
                    reference_id=_safe_text(
                        row.get("reference_id") or row.get("name"),
                        source_id,
                    ),
                    role=role,
                    scope=scope,
                    authorized=authorized,
                    authorization_message=authorization_message,
                    initial_reason=initial_reason,
                )
            )
        return options

    def _build_option(
        self,
        row: Mapping[str, Any],
        *,
        source: str,
        source_id: str,
        reference_type: str,
        reference_id: str,
        role: Any,
        scope: DiagnosisScope,
        authorized: bool,
        authorization_message: str,
        initial_reason: tuple[str, str],
    ) -> CapabilityOption:
        reason_code, reason_message = initial_reason
        declared = self._role_declares(
            role,
            source,
            reference_type,
            reference_id,
            source_id,
        )
        scope_allowed = self._role_supports_scope(role, scope.scope_type)
        if not authorized:
            reason_code, reason_message = (
                "unauthorized_scope",
                authorization_message or "user is not authorized for the diagnosis scope",
            )
        need_action_reasons = {
            "",
            "distribution_required",
            "execution_adapter_missing",
            "evidence_adapter_missing",
            "mcp_disconnected",
            "source_revision_missing",
            "target_unresolved",
            "tool_definition_missing",
        }
        if authorized and not declared and reason_code in need_action_reasons:
            reason_code, reason_message = "role_not_declared", "selected role did not declare this capability"
        if authorized and declared and not scope_allowed and reason_code in need_action_reasons:
            reason_code, reason_message = "scope_not_supported", "role does not support this scope type"
        if not reason_code and self._target_required(scope) and not self._target_resolved(scope):
            reason_code, reason_message = "target_unresolved", "current runtime target cannot be resolved"
        if not reason_code and source == "mcp_tool" and row.get("connected") is False:
            reason_code, reason_message = "mcp_disconnected", "MCP upstream is disconnected"

        snapshot_seed = {
            "source": source,
            "source_id": source_id,
            "name": _safe_text(row.get("name"), source_id),
            "category": _safe_text(row.get("category")),
            "version": _safe_text(row.get("version")),
            "status": _safe_text(row.get("status"), "available"),
            "risk_level": _normalize_risk(
                row.get("risk_level"),
                "medium" if source == "script_template" else "low",
            ),
            "requires_distribution": _safe_bool(row.get("requires_distribution")),
            "reference_type": reference_type,
            "reference_id": reference_id,
        }
        if source == "mcp_tool":
            snapshot_seed.update(
                {
                    "registration_id": row.get("registration_id"),
                    "tool_name": row.get("tool_name") or reference_id,
                }
            )
        for snapshot_key, snapshot_value in _json_object(row.get("source_snapshot")).items():
            if type(snapshot_key) is str and snapshot_key not in snapshot_seed:
                snapshot_seed[snapshot_key] = snapshot_value
        snapshot = _sanitize_snapshot(snapshot_seed)
        unavailable = _reason(reason_code, reason_message)
        return CapabilityOption(
            source=source,
            source_id=source_id,
            name=_safe_text(row.get("name"), source_id),
            description=_safe_text(row.get("description")),
            category=_safe_text(row.get("category")),
            version=_safe_text(row.get("version")),
            parameters_schema=_sanitize_schema(_first_plain_object(
                row.get("parameters_schema"),
                row.get("params_schema"),
                row.get("inputSchema"),
            )),
            evidence_expectation=_sanitize_evidence(
                _first_public_value(
                    row.get("evidence_expectation"),
                    _json_list(row.get("evidence_expectations_json")),
                    row.get("evidence_schema"),
                    default=[],
                )
            ),
            risk_level=_normalize_risk(
                row.get("risk_level"),
                "medium" if source == "script_template" else "low",
            ),
            status=_safe_text(row.get("status"), "available"),
            scope_allowed=bool(scope_allowed and authorized),
            available=not bool(reason_code),
            unavailable_reason=unavailable,
            source_snapshot=snapshot,
            role_key=_safe_text(getattr(role, "role_key", "")),
            reference_type=reference_type,
            reference_id=reference_id,
            runtime=_safe_text(row.get("runtime")),
            requires_distribution=_safe_bool(row.get("requires_distribution")),
            source_revision_digest=_safe_text(row.get("source_revision_digest")),
        )

    def _mcp_registration_reason(
        self,
        registration: Mapping[str, Any],
        scope: DiagnosisScope,
        user_id: int,
        allowlist: list[str],
    ) -> tuple[str, str]:
        if registration.get("user_id") != user_id:
            return "foreign_owner", "MCP registration belongs to another user"
        if not _safe_bool(registration.get("is_active")):
            return "inactive", "MCP registration is inactive"
        if self._expired(registration.get("expires_at")):
            return "expired", "MCP registration has expired"
        if not allowlist:
            return "invalid_allowlist", "MCP registration requires a non-empty tool allowlist"
        token_scope = self._scope_from_registration(registration)
        if token_scope is None:
            return "invalid_scope", "MCP registration has an invalid stable scope"
        from api.mcp_proxy import mcp_scopes_match

        if not mcp_scopes_match(token_scope, scope):
            return "scope_mismatch", "MCP registration does not match the requested stable scope"
        if registration.get("connected") is False:
            return "mcp_disconnected", "MCP upstream is disconnected"
        if registration.get("connected") is not True:
            connection_reason = self._resolve_mcp_connection_reason(registration, user_id)
            if connection_reason[0]:
                return connection_reason
        return "", ""

    def _resolve_mcp_connection_reason(
        self,
        registration: Mapping[str, Any],
        user_id: int,
    ) -> tuple[str, str]:
        registration_id = _safe_text(
            _first_public_value(registration.get("id"), registration.get("token_id"))
        ).strip()
        if not registration_id:
            return "mcp_disconnected", "MCP registration cannot resolve an active connection"
        try:
            from api.mcp_proxy import get_user_mcp_token, resolve_mcp_token_connection

            token_entry = get_user_mcp_token(user_id, registration_id)
            resolution, error = resolve_mcp_token_connection(token_entry)
        except Exception:
            return "mcp_disconnected", "MCP connection resolution failed closed"
        if resolution:
            return "", ""
        message = _safe_text(error, "MCP upstream is disconnected")
        if "target cannot be resolved" in message.lower():
            return "target_unresolved", message
        return "mcp_disconnected", message

    def _valid_mcp_tool_definition(self, tool: Mapping[str, Any]) -> bool:
        if type(tool) is not dict or not _safe_text(tool.get("name")).strip():
            return False
        schema = tool.get("inputSchema")
        if schema is None:
            schema = tool.get("parameters_schema")
        if type(schema) is not dict:
            return False
        schema_type = schema.get("type")
        return schema_type in (None, "object")

    def _authorization(self, scope: DiagnosisScope, user_id: int) -> tuple[bool, str]:
        result = self._authorization_checker(scope, user_id)
        if type(result) is tuple:
            return bool(result[0]), _safe_text(result[1] if len(result) > 1 else "")
        return bool(result), ""

    def _default_authorization(self, scope: DiagnosisScope, user_id: int) -> tuple[bool, str]:
        from .proactive_access import authorize_proactive_scope, current_proactive_authority

        authority = current_proactive_authority()
        if authority is not None:
            if authorize_proactive_scope(authority.session_id, scope, user_id):
                return True, ""
            return False, "proactive capability scope is not bound to the session"
        row = db.fetch_one("SELECT id, role, status FROM users WHERE id = ?", (user_id,))
        if not row or (row.get("status") or "active") != "active":
            return False, "user is missing or inactive"
        user = SimpleNamespace(
            id=row.get("id"),
            role=row.get("role") or "user",
            is_admin=(row.get("role") == "admin"),
        )
        if scope.scope_type == "incident":
            for related_scope in scope.related_scopes:
                allowed, message = self._default_authorization(related_scope, user_id)
                if not allowed:
                    return allowed, message
            return True, ""
        if scope.namespace:
            allowed = AuthorizationService.can_access_namespace(
                user,
                scope.cluster_name,
                scope.namespace,
            )
            return allowed, "" if allowed else "user is not authorized for the namespace"
        if scope.cluster_name:
            allowed = AuthorizationService.can_access_cluster(user, scope.cluster_name)
            return allowed, "" if allowed else "user is not authorized for the cluster"
        return True, ""

    def _default_task_center_provider(self, user_id: int, **_: Any) -> Iterable[Mapping[str, Any]]:
        from api.task_center import get_user_tool_options

        return get_user_tool_options(
            user_id=user_id,
            include_unavailable=True,
        )

    def _default_skill_provider(self, user_id: int, **_: Any) -> Iterable[Mapping[str, Any]]:
        from api.task_center import get_user_tool_options

        options = get_user_tool_options(
            user_id=user_id,
            source_filter="diagnosis_capability",
        )
        capabilities = {
            _safe_text(option.get("source_id") or option.get("capability_id") or option.get("id")): option
            for option in options
        }
        rows = []
        for skill in db.fetch_all("SELECT * FROM skill_registry ORDER BY name, version, id"):
            row = dict(skill)
            capability_id = _safe_text(row.get("capability_id")).strip()
            option = capabilities.get(capability_id)
            if option:
                row.update({
                    "category": option.get("category") or row.get("category"),
                    "risk_level": option.get("risk_level") or row.get("risk_level"),
                    "parameters_schema": option.get("parameters_schema") or row.get("parameters_schema"),
                    "source_revision_digest": option.get("source_revision_digest") or "",
                    "runtime": option.get("runtime") or "arthas",
                })
                if not row.get("evidence_expectations_json"):
                    row["evidence_expectation"] = option.get("evidence_expectation") or []
            rows.append(row)
        return rows

    def _default_mcp_registration_provider(
        self,
        user_id: int,
        **_: Any,
    ) -> Iterable[Mapping[str, Any]]:
        from api.mcp_proxy import list_user_mcp_registrations

        return list_user_mcp_registrations(user_id)

    def _default_platform_tool_provider(
        self,
        user_id: int,
        **_: Any,
    ) -> Iterable[Mapping[str, Any]]:
        from services.agent_tool_gateway import list_sanitized_agent_tool_metadata

        return list_sanitized_agent_tool_metadata(user_id=user_id)

    @staticmethod
    def _load_default_role_registry():
        return get_default_diagnosis_role_registry()

    def _resolve_runtime_scope(self, scope: DiagnosisScope, user_id: int) -> Mapping[str, Any]:
        try:
            from api.mcp_proxy import resolve_runtime_scope_target

            return resolve_runtime_scope_target(scope, user_id)
        except Exception as exc:
            return {"status": "unresolved", "reason": str(exc)}

    def _call_provider(
        self,
        provider: Callable[..., Iterable[Mapping[str, Any]]],
        user_id: int,
        scope: DiagnosisScope,
    ) -> Iterable[Mapping[str, Any]]:
        signature = inspect.signature(provider)
        parameters = signature.parameters
        kwargs = {}
        if "user_id" in parameters or any(
            parameter.kind == inspect.Parameter.VAR_KEYWORD
            for parameter in parameters.values()
        ):
            kwargs["user_id"] = user_id
        if "scope" in parameters or any(
            parameter.kind == inspect.Parameter.VAR_KEYWORD
            for parameter in parameters.values()
        ):
            kwargs["scope"] = scope
        if kwargs:
            return provider(**kwargs)
        return provider(user_id)

    def _validate_scope(self, scope: DiagnosisScope) -> DiagnosisScope:
        if not isinstance(scope, DiagnosisScope):
            raise ValueError("scope must be a DiagnosisScope")
        return DiagnosisScope.from_dict(scope.to_dict())

    def _validate_role(self, role: Any) -> Any:
        if role is None:
            raise ValueError("role is required")
        if _safe_text(getattr(role, "status", "")).strip().lower() != "published":
            raise ValueError("role must be published")
        if not _safe_text(getattr(role, "role_key", "")).strip():
            raise ValueError("role_key is required")
        return role

    def _role_supports_scope(self, role: Any, scope_type: str) -> bool:
        if hasattr(role, "supports_scope"):
            return bool(role.supports_scope(scope_type))
        return scope_type in tuple(getattr(role, "supported_scope_types", ()) or ())

    def _role_declares(
        self,
        role: Any,
        source: str,
        reference_type: str,
        reference_id: str,
        source_id: str,
    ) -> bool:
        if reference_type == "skill":
            declared = tuple(getattr(role, "skill_refs", ()) or ())
            return _safe_text(reference_id) in {
                _safe_text(item) for item in declared if _safe_text(item)
            }
        elif reference_type == "mcp_tool":
            declared = tuple(getattr(role, "mcp_tool_refs", ()) or ()) + tuple(
                getattr(role, "tool_refs", ()) or ()
            )
            normalized_reference = _safe_text(reference_id)
            return normalized_reference in {
                _safe_text(item) for item in declared if _safe_text(item)
            } or f"mcp_tool:{normalized_reference}" in {
                _safe_text(item) for item in declared if _safe_text(item)
            }
        declared = tuple(getattr(role, "tool_refs", ()) or ())
        declared_references = {
            _safe_text(item) for item in declared if _safe_text(item)
        }
        return any(
            reference in declared_references
            for reference in (
                f"{source}:{source_id}",
                _safe_text(reference_id),
            )
            if reference
        )

    def _scope_from_registration(self, registration: Mapping[str, Any]) -> Optional[DiagnosisScope]:
        scope_data = _json_object(registration.get("scope_json"))
        scope_data.setdefault("scope_type", registration.get("scope_type"))
        try:
            return DiagnosisScope.from_dict(scope_data)
        except ValueError:
            return None

    def _source_id(self, row: Mapping[str, Any]) -> str:
        value = row.get("source_id")
        if value in (None, ""):
            value = row.get("id")
        return _safe_text(value).strip()

    def _task_center_adapter_id(self, value: Any) -> bool:
        text = _safe_text(value).strip()
        return bool(text.isdigit() and int(text) > 0)

    def _valid_revision_digest(self, value: Any) -> bool:
        digest = _safe_text(value).strip().lower()
        return bool(
            len(digest) == 64
            and all(character in "0123456789abcdef" for character in digest)
        )

    @staticmethod
    def _evidence_adapter_reason(
        source: str,
        row: Mapping[str, Any],
    ) -> tuple[str, str]:
        from .evidence_adapter_registry import EvidenceAdapterRegistry

        expectation = row.get("evidence_expectation")
        if expectation in (None, ""):
            expectation = _json_list(row.get("evidence_expectations_json"))
        try:
            EvidenceAdapterRegistry().resolve_base_type(source, expectation)
        except ValueError as exc:
            return "evidence_adapter_missing", str(exc)
        return "", ""

    def _target_required(self, scope: DiagnosisScope) -> bool:
        return scope.scope_type in {"service", "workload", "pod"}

    def _target_resolved(self, scope: DiagnosisScope) -> bool:
        return _safe_text(scope.runtime_target.get("status")).lower() == "resolved"

    def _expired(self, value: Any) -> bool:
        if not value:
            return False
        if type(value) is not str:
            return True
        try:
            parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
        except ValueError:
            return True
        if parsed.tzinfo is None or parsed.utcoffset() is None:
            return True
        return parsed.astimezone(timezone.utc) <= datetime.now(timezone.utc)

    def _infer_tool_risk(self, tool_name: str) -> str:
        normalized = _safe_text(tool_name).lower()
        if any(marker in normalized for marker in ("heapdump", "heap_dump", "shutdown", "redefine")):
            return "high"
        if any(marker in normalized for marker in ("trace", "watch", "profile", "profiler", "thread_dump")):
            return "medium"
        return "low"

    def _sort_key(self, option: CapabilityOption) -> tuple[Any, ...]:
        return (
            SOURCE_PRIORITY[option.source],
            option.category.lower(),
            option.name.lower(),
            option.source_id,
        )


_default_registry: Optional[CapabilityRegistry] = None


def get_default_capability_registry(
    role_registry: Optional[DiagnosisRoleRegistry] = None,
) -> CapabilityRegistry:
    global _default_registry
    if _default_registry is None:
        _default_registry = CapabilityRegistry(role_registry=role_registry)
    elif (
        role_registry is not None
        and _default_registry._role_registry is not role_registry
    ):
        raise ValueError("default CapabilityRegistry is bound to another DiagnosisRoleRegistry")
    return _default_registry
