"""Analysis-only contracts for the internal Diagnosis Role Framework."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from typing import Any


DIAGNOSIS_ROLE_STATUSES = frozenset({"draft", "published", "disabled", "archived"})
DIAGNOSIS_ROLE_RESULT_STATUSES = frozenset({"completed", "failed"})
DIAGNOSIS_ROLE_TASK_STATUSES = frozenset({"pending", "running", "completed", "failed"})
def _is_unsafe_key(key: str) -> bool:
    from services.agent_harness.contracts import is_unsafe_declarative_key

    return is_unsafe_declarative_key(key)


def _sanitize_model_analysis(value: Any) -> Any:
    from services.agent_harness.contracts import sanitize_model_analysis

    return sanitize_model_analysis(value)


def _sanitize_problem_text(value: Any) -> str:
    from services.agent_harness.contracts import sanitize_problem_text

    return sanitize_problem_text(value)


def _is_safe_declarative(value: Any) -> bool:
    if callable(value):
        return False
    if value is None or isinstance(value, (str, int, float, bool)):
        return True
    if type(value) is dict:
        for key, child in value.items():
            if not isinstance(key, str):
                return False
            if _is_unsafe_key(key):
                return False
            if not _is_safe_declarative(child):
                return False
        return True
    if type(value) in {list, tuple}:
        return all(_is_safe_declarative(item) for item in value)
    return False


@dataclass(frozen=True)
class CapabilityReference:
    """Declarative compatibility replacement for the legacy executable Tool."""

    source: str
    source_id: str
    params_schema: dict[str, Any] = field(default_factory=dict)
    evidence_expectation: str = ""
    risk_level: str = "low"

    def __post_init__(self) -> None:
        if not _is_safe_declarative(self.params_schema):
            raise ValueError("params_schema must contain declarative non-command fields only")

    def to_dict(self) -> dict[str, Any]:
        return {
            "source": self.source,
            "source_id": self.source_id,
            "params_schema": dict(self.params_schema),
            "evidence_expectation": self.evidence_expectation,
            "risk_level": self.risk_level,
        }


@dataclass(frozen=True)
class DiagnosisRoleDefinition:
    role_key: str
    name: str
    description: str
    domain: str
    symptom_types: tuple[str, ...]
    supported_scope_types: tuple[str, ...]
    prompt_files: tuple[str, ...]
    skill_refs: tuple[str, ...]
    mcp_tool_refs: tuple[str, ...]
    tool_refs: tuple[str, ...]
    routing_priority: int
    collaboration_policy: dict[str, Any]
    risk_policy: dict[str, Any]
    input_schema: dict[str, Any]
    output_schema: dict[str, Any]
    version: str
    status: str
    scenes: tuple[str, ...] = ()
    tags: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if not isinstance(self.input_schema, dict) or not _is_safe_declarative(self.input_schema):
            raise ValueError("input_schema must be declarative and free of unsafe fields")
        if not isinstance(self.output_schema, dict) or not _is_safe_declarative(self.output_schema):
            raise ValueError("output_schema must be declarative and free of unsafe fields")

    @property
    def display_name(self) -> str:
        return self.name

    @property
    def capability_refs(self) -> dict[str, tuple[str, ...]]:
        return {
            "skill": self.skill_refs,
            "mcp_tool": self.mcp_tool_refs,
            "tool": self.tool_refs,
        }

    def supports_scope(self, scope_type: str) -> bool:
        return str(scope_type or "").strip().lower() in self.supported_scope_types

    def to_dict(self) -> dict[str, Any]:
        return {
            "role_key": self.role_key,
            "name": self.name,
            "description": self.description,
            "domain": self.domain,
            "symptom_types": list(self.symptom_types),
            "supported_scope_types": list(self.supported_scope_types),
            "prompt_files": list(self.prompt_files),
            "skill_refs": list(self.skill_refs),
            "mcp_tool_refs": list(self.mcp_tool_refs),
            "tool_refs": list(self.tool_refs),
            "routing_priority": self.routing_priority,
            "collaboration_policy": dict(self.collaboration_policy),
            "risk_policy": dict(self.risk_policy),
            "input_schema": dict(self.input_schema),
            "output_schema": dict(self.output_schema),
            "version": self.version,
            "status": self.status,
            "scenes": list(self.scenes),
            "tags": list(self.tags),
        }


@dataclass(frozen=True)
class AgentDelegationTask:
    id: str
    session_id: str
    role_key: str
    status: str = "pending"
    parent_task_id: str | None = None
    input_payload: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if self.status not in DIAGNOSIS_ROLE_TASK_STATUSES:
            raise ValueError(f"unsupported role task status: {self.status}")
        if not isinstance(self.input_payload, dict) or not _is_safe_declarative(
            self.input_payload
        ):
            raise ValueError("input_payload must contain sanitized declarative data")

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class DiagnosisRoleResult:
    role_key: str
    role_version: str
    hypotheses: list[dict[str, Any]] = field(default_factory=list)
    observations: list[str] = field(default_factory=list)
    inferences: list[str] = field(default_factory=list)
    capability_requests: list[dict[str, Any]] = field(default_factory=list)
    unresolved_items: list[str] = field(default_factory=list)
    confidence: float = 0.0
    status: str = "completed"
    error: str = ""
    model_metadata: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if self.status not in DIAGNOSIS_ROLE_RESULT_STATUSES:
            raise ValueError(f"unsupported role result status: {self.status}")
        if not isinstance(self.hypotheses, list) or not _is_safe_declarative(self.hypotheses):
            raise ValueError("hypotheses must contain safe declarative analysis")
        if not isinstance(self.capability_requests, list) or not _is_safe_declarative(
            self.capability_requests
        ):
            raise ValueError("capability_requests must contain declarative references only")
        for field_name in ("observations", "inferences", "unresolved_items"):
            values = getattr(self, field_name)
            if not isinstance(values, list) or any(not isinstance(item, str) for item in values):
                raise ValueError(f"{field_name} must contain strings")
        if not isinstance(self.model_metadata, dict):
            raise ValueError("model_metadata must be an object")
        object.__setattr__(
            self,
            "hypotheses",
            _sanitize_model_analysis(self.hypotheses),
        )
        object.__setattr__(
            self,
            "observations",
            [_sanitize_problem_text(item) for item in self.observations],
        )
        object.__setattr__(
            self,
            "inferences",
            [_sanitize_problem_text(item) for item in self.inferences],
        )
        object.__setattr__(
            self,
            "unresolved_items",
            [_sanitize_problem_text(item) for item in self.unresolved_items],
        )
        object.__setattr__(self, "error", _sanitize_problem_text(self.error))
        object.__setattr__(
            self,
            "model_metadata",
            _sanitize_model_analysis(self.model_metadata),
        )

    @property
    def answer(self) -> str:
        if self.status == "failed":
            return self.error
        if self.inferences:
            return self.inferences[0]
        if self.observations:
            return self.observations[0]
        if self.hypotheses:
            return str(self.hypotheses[0].get("title") or "")
        return ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "role_key": self.role_key,
            "role_version": self.role_version,
            "hypotheses": _sanitize_model_analysis(list(self.hypotheses)),
            "observations": [_sanitize_problem_text(item) for item in self.observations],
            "inferences": [_sanitize_problem_text(item) for item in self.inferences],
            "capability_requests": _sanitize_model_analysis(list(self.capability_requests)),
            "unresolved_items": [_sanitize_problem_text(item) for item in self.unresolved_items],
            "confidence": self.confidence,
            "status": self.status,
            "error": _sanitize_problem_text(self.error),
            "model_metadata": _sanitize_model_analysis(dict(self.model_metadata)),
        }

    @classmethod
    def failed(cls, role: DiagnosisRoleDefinition | None, error: str) -> "DiagnosisRoleResult":
        return cls(
            role_key=role.role_key if role else "",
            role_version=role.version if role else "",
            status="failed",
            error=str(error),
        )


@dataclass(frozen=True)
class RoleCollaborationEvent:
    event_type: str
    task_key: str
    session_key: str
    role_key: str
    status: str
    summary: str = ""
    created_at: str = field(
        default_factory=lambda: datetime.now(timezone.utc).isoformat()
    )

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)
