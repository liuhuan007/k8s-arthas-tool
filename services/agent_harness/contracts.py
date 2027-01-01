import json
import hashlib
import math
import re
import unicodedata
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import PurePosixPath
from types import MappingProxyType
from typing import Any, Dict, List, Mapping, Optional


SUPPORTED_SCOPE_TYPES = {
    "service",
    "workload",
    "pod",
    "node",
    "cluster",
    "incident",
}
MAX_INCIDENT_DEPTH = 8
MAX_RELATED_SCOPES = 100
_IDENTIFIER_FIELDS = (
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
_CONTEXT_UNSAFE_MARKERS = frozenset(
    {
        "command",
        "commands",
        "cmd",
        "shell",
        "script",
        "sql",
        "token",
        "secret",
        "password",
        "credential",
        "authorization",
        "cookie",
        "connection",
        "executor",
        "prompt",
        "result",
        "stdout",
        "stderr",
        "draft",
    }
)
_PLAN_EXECUTION_SOURCES = frozenset(
    {
        "diagnosis_capability",
        "tool_package",
        "script_template",
        "mcp_tool",
        "platform_tool",
    }
)
_PLAN_RISK_LEVELS = frozenset({"low", "medium", "high", "forbidden"})
_PLAN_MAX_TIMEOUT_SECONDS = 900
_PROBLEM_TEXT_KEYS = frozenset({"problem", "problem_text", "raw_text"})
_PLAN_UNSAFE_KEY_MARKERS = frozenset(
    {
        "command",
        "commands",
        "cmd",
        "shell",
        "script",
        "sql",
        "draft",
        "executor",
        "result",
        "results",
        "stdout",
        "stderr",
        "token",
        "secret",
        "password",
        "passwd",
        "credential",
        "authorization",
        "cookie",
        "private_key",
        "access_key",
        "connection",
        "client",
        "runner",
        "callable",
        "live",
    }
)
_MODEL_UNSAFE_KEY_MARKERS = frozenset(
    set(_PLAN_UNSAFE_KEY_MARKERS)
    | {
        "api",
        "arthas",
        "kubectl",
        "prompt",
        "metadata",
    }
)
_DECLARATIVE_UNSAFE_KEY_MARKERS = frozenset(_PLAN_UNSAFE_KEY_MARKERS)
_MODEL_RAW_KEYS = frozenset(
    {
        "metadata",
        "model_metadata",
        "raw_metadata",
        "prompt",
        "raw_prompt",
        "raw_response",
        "response",
    }
)
CPU_STEP_EVIDENCE_TYPES = MappingProxyType(
    {
        "cpu.jvm_overview": "jvm_overview",
        "cpu.thread_top": "top_cpu_threads",
        "cpu.thread_stack": "thread_stacks",
        "cpu.jvm_info": "gc_summary",
        "cpu.profiler": "cpu_profile",
    }
)
CPU_EVIDENCE_TYPES = frozenset(CPU_STEP_EVIDENCE_TYPES.values())
JVM_STEP_EVIDENCE_TYPES = MappingProxyType({
    **CPU_STEP_EVIDENCE_TYPES,
    "memory.jvm_overview": "jvm_overview",
    "memory.jvm_info": "gc_summary",
    "gc.jvm_overview": "jvm_overview",
    "gc.jvm_info": "gc_summary",
})
EVIDENCE_TYPES = frozenset(
    {
        "task_run",
        "arthas_output",
        "mcp_result",
        "profiler_artifact",
        "cpu_profile_facts",
        "gc_log_facts",
        "heap_facts",
        "thread_dump_facts",
        "jfr",
        "heapdump",
        "thread_dump",
        "application_log",
        "container_log",
        "kubernetes_event",
        "pod_snapshot",
        "node_snapshot",
        "metric_snapshot",
        "file_artifact",
        "diagnosis_case",
        "service_memory",
    }
) | CPU_EVIDENCE_TYPES
EVIDENCE_STATUSES = frozenset(
    {"success", "failed", "cancelled", "timeout", "observed", "partial", "unavailable", "corrupt", "unknown"}
)
_CPU_PROFILE_HEADLINE_FIELDS = frozenset({
    "headline_total_samples",
    "headline_stack_count",
    "headline_top_self_method",
    "headline_top_self_percent",
    "headline_top_self_samples",
    "headline_unresolved_percent",
})
_TOP_CPU_THREADS_HEADLINE_FIELDS = frozenset({
    "headline_thread_count",
    "headline_app_thread_count",
    "headline_top_thread_name",
    "headline_top_thread_cpu_percent",
    "headline_top_frame",
})
_JVM_OVERVIEW_HEADLINE_FIELDS = frozenset({
    "headline_heap_used_bytes",
    "headline_heap_max_bytes",
    "headline_heap_used_percent",
    "headline_gc_count",
    "headline_gc_total_ms",
    "headline_thread_count",
    "headline_system_load_average",
})
_GC_SUMMARY_HEADLINE_FIELDS = frozenset({
    "headline_jvm_start_time",
    "headline_vm_name",
    "headline_java_version",
    "headline_gc_collector",
    "headline_gc_count",
    "headline_gc_total_ms",
    "headline_system_load_average",
    "headline_processor_count",
    "headline_thread_count",
    "headline_deadlock_count",
})
_CPU_RUN_ATTRIBUTE_FIELDS = frozenset(
    {
        "task_id",
        "execution_source",
        "execution_mode",
        "execution_type",
        "status",
        "duration_ms",
        "exit_code",
        "log_path",
        "artifact_refs",
        "error_code",
        "error_type",
        "failure_code",
    }
) | _CPU_PROFILE_HEADLINE_FIELDS
_EVIDENCE_ATTRIBUTE_FIELDS = {
    **{evidence_type: _CPU_RUN_ATTRIBUTE_FIELDS for evidence_type in CPU_EVIDENCE_TYPES},
    "top_cpu_threads": _CPU_RUN_ATTRIBUTE_FIELDS | _TOP_CPU_THREADS_HEADLINE_FIELDS,
    "thread_stacks": _CPU_RUN_ATTRIBUTE_FIELDS | _TOP_CPU_THREADS_HEADLINE_FIELDS,
    "jvm_overview": _CPU_RUN_ATTRIBUTE_FIELDS | _JVM_OVERVIEW_HEADLINE_FIELDS,
    "gc_summary": _CPU_RUN_ATTRIBUTE_FIELDS | _GC_SUMMARY_HEADLINE_FIELDS,
    "task_run": frozenset(
        {
            "task_id",
            "execution_source",
            "execution_mode",
            "execution_type",
            "status",
            "duration_ms",
            "exit_code",
            "log_path",
            "error_code",
            "error_type",
            "failure_code",
        }
    ),
    "mcp_result": _CPU_RUN_ATTRIBUTE_FIELDS,
    "profiler_artifact": frozenset(
        {"name", "path", "type", "format", "mime_type", "size", "sha256", "available", "status", "external_ref"}
    ),
    # Sidecar holding parsed collapsed-stack facts. Artifact fields describe the
    # file; the headline_* fields are the parsed numbers, deliberately kept as
    # attributes so the deterministic correlation analyzer can treat them as
    # facts without reading the file. None of their underscore parts collide
    # with _NON_FACT_ATTRIBUTE_KEYS, so they are not misjudged as prose.
    "cpu_profile_facts": frozenset(
        {
            "name", "path", "type", "format", "mime_type", "size", "sha256",
            "available", "status", "external_ref",
        }
    ) | _CPU_PROFILE_HEADLINE_FIELDS,
    "gc_log_facts": frozenset(
        {
            "name", "path", "type", "format", "mime_type", "size", "sha256",
            "available", "status", "external_ref",
            "headline_log_format", "headline_pause_count", "headline_full_gc_count",
            "headline_pause_ms_p95", "headline_pause_ms_max",
            "headline_throughput_percent", "headline_top_cause",
        }
    ),
    "heap_facts": frozenset(
        {
            "name", "path", "type", "format", "mime_type", "size", "sha256",
            "available", "status", "external_ref",
            "headline_object_count", "headline_total_shallow_bytes",
            "headline_top_class", "headline_top_class_percent",
            "headline_top_retained_class",
        }
    ),
    "thread_dump_facts": frozenset(
        {
            "name", "path", "type", "format", "mime_type", "size", "sha256",
            "available", "status", "external_ref",
            "headline_thread_count", "headline_blocked_count",
            "headline_deadlock_count", "headline_top_blocked_lock",
        }
    ),
    "jfr": frozenset(
        {"name", "path", "type", "format", "mime_type", "size", "sha256", "available", "status", "external_ref"}
    ),
    "heapdump": frozenset(
        {"name", "path", "type", "format", "mime_type", "size", "sha256", "available", "status", "external_ref"}
    ),
    "thread_dump": frozenset(
        {"name", "path", "type", "format", "mime_type", "size", "sha256", "available", "status", "external_ref"}
    ),
    "file_artifact": frozenset(
        {"name", "path", "type", "format", "mime_type", "size", "sha256", "available", "status", "external_ref"}
    ),
    "application_log": frozenset({"level", "count", "format"}),
    "container_log": frozenset({"level", "count", "format"}),
    "metric_snapshot": frozenset({"measurements", "units", "labels"}),
    "pod_snapshot": frozenset({"measurements", "units", "labels"}),
    "node_snapshot": frozenset({"measurements", "units", "labels"}),
    "kubernetes_event": frozenset(
        {"reason", "event_type", "count", "first_observed_at", "last_observed_at"}
    ),
    "arthas_output": _CPU_RUN_ATTRIBUTE_FIELDS
    | frozenset({"class_name", "method_name", "event_type", "duration_ms", "count"}),
    "diagnosis_case": frozenset(),
    "service_memory": frozenset(),
}
_COMMON_EVIDENCE_ATTRIBUTE_FIELDS = frozenset({"supports", "contradicts", "contradicts_hypotheses"})
_NON_FACT_EVIDENCE_ATTRIBUTE_FIELDS = frozenset(
    {
        "analysis",
        "description",
        "hypothesis",
        "hypothesis_text",
        "inference",
        "inference_text",
        "message",
        "metadata",
        "model",
        "model_output",
        "note",
        "reasoning",
        "reasoning_text",
        "summary",
        "text",
        "title",
    }
)
_EVIDENCE_UNSAFE_MARKERS = frozenset(
    {
        "command",
        "commands",
        "cmd",
        "shell",
        "script",
        "sql",
        "token",
        "secret",
        "password",
        "passwd",
        "credential",
        "authorization",
        "cookie",
        "private_key",
        "access_key",
        "connection",
        "executor",
        "runner",
        "client",
        "prompt",
        "response",
        "model",
        "analysis",
        "inference",
        "hypothesis",
        "metadata",
        "result",
        "results",
        "output",
        "stdout",
        "stderr",
        "raw",
        "row",
        "rows",
        "live",
        "callable",
        "reasoning",
    }
)
_EVIDENCE_MAX_DEPTH = 8
_EVIDENCE_MAX_ITEMS = 100
_EVIDENCE_MAX_STRING = 2000
_EVIDENCE_MAX_SUMMARY = 1000
_PROBLEM_SECRET_RE = re.compile(
    r"(?ix)(?<![\w-])(?:access[\s._-]*token|token|password|passwd|secret|credential|"
    r"api[\s._-]*key|authorization|cookie|private[\s._-]*key|access[\s._-]*key)"
    r"\s*(?::\s*|=\s*|\bis\s+|\s+)(?:\"[^\"]*\"|'[^']*'|`[^`]*`|[^\s,;|]+)"
)
_PROBLEM_PEM_RE = re.compile(
    r"(?is)-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----.*?-----END [A-Z0-9 ]*PRIVATE KEY-----"
)
_PROBLEM_COMMAND_RE = re.compile(
    r"(?ix)(?:\b(?:kubectl|arthas|jcmd|jstack|jmap|jps|curl|wget|ssh|nc)\b|"
    r"\b(?:shell|command|script)\s*:\s*|"
    r"\b(?:sh|bash|zsh|powershell|cmd(?:\.exe)?)\s+-c\b|"
    r"\b(?:rm\s+-rf|chmod\s+|chown\s+|kill\s+-|java\s+-jar)\b)"
    r"[^\r\n.!?]*"
)
_PROBLEM_SQL_RE = re.compile(
    r"(?ix)\b(?:select|insert|update|delete|drop|alter|truncate|create)\b"
    r"[^\r\n.!?;]*(?:;|(?=\s*$))"
)


def sanitize_problem_text(value: Any) -> str:
    if isinstance(value, ProblemStatement):
        value = value.raw_text
    elif isinstance(value, Mapping):
        for key in ("message", "problem", "raw_text"):
            if isinstance(value.get(key), str):
                value = value[key]
                break
    text = str(value or "").replace("\r\n", "\n").replace("\r", "\n")
    text = _PROBLEM_PEM_RE.sub(" ", text)
    text = re.sub(r"(?is)```.*?```", " ", text)
    text = _PROBLEM_SECRET_RE.sub(" ", text)
    text = re.sub(r"(?i)\b(?:bearer|basic)\s+[A-Za-z0-9._~+/=-]+", " ", text)
    text = re.sub(
        r"(?im)^\s*(?:[$#>]\s*)?(?:kubectl|arthas|jcmd|jstack|jmap|jps|curl|wget|ssh|nc|"
        r"sh|bash|zsh|powershell|cmd(?:\.exe)?|shell|command|script|select|insert|update|delete|drop|alter|truncate|create)\b[^\n]*",
        " ",
        text,
    )
    text = _PROBLEM_COMMAND_RE.sub(" ", text)
    text = _PROBLEM_SQL_RE.sub(" ", text)
    text = re.sub(
        r"(?is)`[^`]*(?:kubectl|arthas|jcmd|jstack|jmap|jps|curl|wget|ssh|nc|"
        r"rm\s+-rf|select\s+|insert\s+|update\s+|delete\s+|drop\s+)[^`]*`",
        " ",
        text,
    )
    text = "".join(
        character
        for character in text
        if character in "\n\t" or not unicodedata.category(character).startswith("C")
    )
    text = re.sub(r"\s+", " ", text).strip()
    return text[:4000]


def normalize_security_key(value: Any) -> str:
    if not isinstance(value, str):
        return ""
    normalized = unicodedata.normalize("NFKC", value).strip()
    normalized = re.sub(r"([A-Z]+)([A-Z][a-z])", r"\1_\2", normalized)
    normalized = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", normalized)
    normalized = re.sub(r"[^\w]+", "_", normalized, flags=re.UNICODE)
    normalized = re.sub(r"_+", "_", normalized).strip("_")
    return normalized.lower()


def is_unsafe_model_key(key: Any) -> bool:
    normalized = normalize_security_key(key)
    if not normalized or normalized in _MODEL_RAW_KEYS:
        return True
    if any(marker in normalized for marker in ("api_key", "private_key", "access_key")):
        return True
    return bool(set(normalized.split("_")) & _MODEL_UNSAFE_KEY_MARKERS)


def is_unsafe_declarative_key(key: Any) -> bool:
    normalized = normalize_security_key(key)
    if not normalized:
        return True
    if any(marker in normalized for marker in ("api_key", "private_key", "access_key")):
        return True
    return bool(set(normalized.split("_")) & _DECLARATIVE_UNSAFE_KEY_MARKERS)


_MODEL_OMIT = object()


def _sanitize_model_value(value: Any, key: str = "") -> Any:
    if key and is_unsafe_model_key(key):
        return _MODEL_OMIT
    if callable(value):
        return _MODEL_OMIT
    if value is None or isinstance(value, (str, int, bool)):
        return sanitize_problem_text(value) if isinstance(value, str) else value
    if isinstance(value, float):
        return value if math.isfinite(value) else _MODEL_OMIT
    if type(value) is dict:
        result = {}
        for child_key, child_value in value.items():
            if not isinstance(child_key, str):
                continue
            safe_child = _sanitize_model_value(child_value, child_key)
            if safe_child is not _MODEL_OMIT:
                result[child_key] = safe_child
        return result
    if type(value) in {list, tuple, set}:
        result = []
        for child_value in value:
            safe_child = _sanitize_model_value(child_value, key)
            if safe_child is not _MODEL_OMIT:
                result.append(safe_child)
        return result
    return _MODEL_OMIT


def sanitize_model_analysis(value: Any) -> Any:
    sanitized = _sanitize_model_value(value, "")
    return {} if sanitized is _MODEL_OMIT else sanitized


def _unsafe_plan_key(key: Any) -> bool:
    if not isinstance(key, str):
        return True
    normalized = normalize_security_key(key)
    if not normalized:
        return True
    if normalized in (_MODEL_RAW_KEYS - {"metadata"}):
        return True
    if normalized != "metadata" and is_unsafe_model_key(key):
        return True
    if any(marker in normalized for marker in ("api_key", "private_key", "access_key")):
        return True
    return bool(set(normalized.split("_")) & _PLAN_UNSAFE_KEY_MARKERS)


def _validate_strict_declarative(value: Any, path: str) -> None:
    if callable(value):
        raise ValueError(f"{path} contains an unsupported live object")
    if value is None or isinstance(value, (str, int, bool)):
        return
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError(f"{path} contains a non-finite value")
        return
    if type(value) is dict:
        for key, child in value.items():
            if _unsafe_plan_key(key):
                raise ValueError(f"{path}.{key} contains an unsafe plan field")
            _validate_strict_declarative(child, f"{path}.{key}")
        return
    if type(value) in {list, tuple}:
        for index, child in enumerate(value):
            _validate_strict_declarative(child, f"{path}[{index}]")
        return
    raise ValueError(f"{path} contains an unsupported live object")


def _unsafe_context_key(key: Any) -> bool:
    if not isinstance(key, str):
        return True
    normalized = normalize_security_key(key)
    if not normalized:
        return True
    if any(marker in normalized for marker in ("api_key", "private_key", "access_key")):
        return True
    return bool(set(normalized.split("_")) & _CONTEXT_UNSAFE_MARKERS)


def _safe_context_value(value: Any, key: str = "") -> Any:
    if value is None or isinstance(value, (int, bool)):
        return value
    if isinstance(value, str):
        return sanitize_problem_text(value)
    if isinstance(value, float):
        return value if math.isfinite(value) else str(value)
    if isinstance(value, DiagnosisScope):
        return _safe_context_value(value.to_dict())
    if type(value) is dict:
        result = {}
        for key, child in value.items():
            if _unsafe_context_key(key):
                continue
            safe_child = _safe_context_value(child, key=str(key))
            if safe_child is not _OMIT:
                result[key] = safe_child
        return result
    if type(value) in {list, tuple, set}:
        result = []
        for child in value:
            safe_child = _safe_context_value(child, key=key)
            if safe_child is not _OMIT:
                result.append(safe_child)
        return result
    return _OMIT


_OMIT = object()


def _freeze_context_value(value: Any) -> Any:
    if type(value) is dict:
        return MappingProxyType(
            {key: _freeze_context_value(child) for key, child in value.items()}
        )
    if type(value) is list:
        return tuple(_freeze_context_value(child) for child in value)
    return value


def _thaw_context_value(value: Any) -> Any:
    if isinstance(value, MappingProxyType):
        return {key: _thaw_context_value(child) for key, child in value.items()}
    if type(value) is tuple:
        return [_thaw_context_value(child) for child in value]
    return value


def _stable_key_from_payload(scope: Mapping[str, Any]) -> str:
    scope_type = str(scope.get("scope_type") or "").strip().lower()
    if scope_type == "service":
        return f"service:{scope.get('cluster_name', '')}:{scope.get('namespace', '')}:{scope.get('service_name', '')}"
    if scope_type == "workload":
        return (
            f"workload:{scope.get('cluster_name', '')}:{scope.get('namespace', '')}:"
            f"{scope.get('workload_kind', '')}:{scope.get('workload_name', '')}"
        )
    if scope_type == "pod":
        return f"pod:{scope.get('cluster_name', '')}:{scope.get('namespace', '')}:{scope.get('pod_name', '')}"
    if scope_type == "node":
        return f"node:{scope.get('cluster_name', '')}:{scope.get('node_name', '')}"
    if scope_type == "cluster":
        return f"cluster:{scope.get('cluster_name', '')}"
    return f"incident:{scope.get('incident_id', '')}"


@dataclass
class DiagnosisScope:
    scope_type: str
    cluster_name: str = ""
    namespace: str = ""
    runtime_target: Dict[str, Any] = field(default_factory=dict)
    metadata: Dict[str, Any] = field(default_factory=dict)
    service_name: str = ""
    workload_kind: str = ""
    workload_name: str = ""
    pod_name: str = ""
    pod_uid: Optional[str] = None
    container_name: str = ""
    node_name: str = ""
    incident_id: str = ""
    related_scopes: List["DiagnosisScope"] = field(default_factory=list)

    def __post_init__(self) -> None:
        if not isinstance(self.scope_type, str):
            raise ValueError("scope_type must be a string")
        self.scope_type = self.scope_type.strip().lower()
        if self.scope_type not in SUPPORTED_SCOPE_TYPES:
            raise ValueError(f"unsupported scope_type: {self.scope_type or '<empty>'}")

        for field_name in _IDENTIFIER_FIELDS:
            value = getattr(self, field_name)
            allow_none = field_name == "pod_uid"
            setattr(
                self,
                field_name,
                self._normalize_identifier(field_name, value, allow_none=allow_none),
            )

        if not isinstance(self.runtime_target, dict):
            raise ValueError("runtime_target must be an object")
        if not isinstance(self.metadata, dict):
            raise ValueError("metadata must be an object")
        if not isinstance(self.related_scopes, list):
            raise ValueError("related_scopes must be an array")
        self.runtime_target = dict(self.runtime_target)
        self.metadata = dict(self.metadata)
        self.related_scopes = [
            item if isinstance(item, DiagnosisScope) else DiagnosisScope.from_dict(item)
            for item in self.related_scopes
        ]
        if self.scope_type != "incident" and self.related_scopes:
            raise ValueError("related_scopes are only valid for incident scope")

        required_fields = {
            "service": ("cluster_name", "namespace", "service_name"),
            "workload": (
                "cluster_name",
                "namespace",
                "workload_kind",
                "workload_name",
            ),
            "pod": ("cluster_name", "namespace", "pod_name"),
            "node": ("cluster_name", "node_name"),
            "cluster": ("cluster_name",),
            "incident": ("incident_id",),
        }[self.scope_type]
        missing = [field_name for field_name in required_fields if not getattr(self, field_name)]
        if missing:
            raise ValueError(
                f"{self.scope_type} scope requires stable identifier field(s): {', '.join(missing)}"
            )
        self._validate_related_graph()

    def stable_key(self) -> str:
        if self.scope_type == "service":
            return f"service:{self.cluster_name}:{self.namespace}:{self.service_name}"
        if self.scope_type == "workload":
            return (
                f"workload:{self.cluster_name}:{self.namespace}:"
                f"{self.workload_kind}:{self.workload_name}"
            )
        if self.scope_type == "pod":
            return f"pod:{self.cluster_name}:{self.namespace}:{self.pod_name}"
        if self.scope_type == "node":
            return f"node:{self.cluster_name}:{self.node_name}"
        if self.scope_type == "cluster":
            return f"cluster:{self.cluster_name}"
        return f"incident:{self.incident_id}"

    def to_dict(self) -> Dict[str, Any]:
        return self._to_dict(depth=0, path=set(), counter=[0])

    def _to_dict(self, depth: int, path: set, counter: List[int]) -> Dict[str, Any]:
        if depth > MAX_INCIDENT_DEPTH:
            raise ValueError(f"incident scope exceeds maximum depth {MAX_INCIDENT_DEPTH}")
        object_id = id(self)
        if object_id in path:
            raise ValueError("incident related scopes contain a cycle")
        path.add(object_id)
        related_scopes = []
        for scope in self.related_scopes:
            counter[0] += 1
            if counter[0] > MAX_RELATED_SCOPES:
                raise ValueError(
                    f"incident scope exceeds maximum related scopes {MAX_RELATED_SCOPES}"
                )
            related_scopes.append(scope._to_dict(depth + 1, path, counter))
        path.remove(object_id)
        return {
            "scope_type": self.scope_type,
            "cluster_name": self.cluster_name,
            "namespace": self.namespace,
            "runtime_target": dict(self.runtime_target),
            "metadata": dict(self.metadata),
            "service_name": self.service_name,
            "workload_kind": self.workload_kind,
            "workload_name": self.workload_name,
            "pod_name": self.pod_name,
            "pod_uid": self.pod_uid,
            "container_name": self.container_name,
            "node_name": self.node_name,
            "incident_id": self.incident_id,
            "related_scopes": related_scopes,
        }

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "DiagnosisScope":
        return cls._from_dict(data, depth=0, path=set(), counter=[0])

    @classmethod
    def _from_dict(
        cls,
        data: Dict[str, Any],
        depth: int,
        path: set,
        counter: List[int],
    ) -> "DiagnosisScope":
        if not isinstance(data, dict):
            raise ValueError("scope must be an object")
        if depth > MAX_INCIDENT_DEPTH:
            raise ValueError(f"incident scope exceeds maximum depth {MAX_INCIDENT_DEPTH}")
        object_id = id(data)
        if object_id in path:
            raise ValueError("incident related scopes contain a cycle")
        path.add(object_id)
        related_data = data.get("related_scopes") or []
        if not isinstance(related_data, list):
            raise ValueError("related_scopes must be an array")
        related_scopes = []
        for item in related_data:
            counter[0] += 1
            if counter[0] > MAX_RELATED_SCOPES:
                raise ValueError(
                    f"incident scope exceeds maximum related scopes {MAX_RELATED_SCOPES}"
                )
            if isinstance(item, DiagnosisScope):
                related_scopes.append(item)
            else:
                related_scopes.append(
                    cls._from_dict(item, depth + 1, path, counter)
                )
        path.remove(object_id)
        return cls(
            scope_type=data.get("scope_type", ""),
            cluster_name=data.get("cluster_name", ""),
            namespace=data.get("namespace", ""),
            runtime_target=data.get("runtime_target") or {},
            metadata=data.get("metadata") or {},
            service_name=data.get("service_name", ""),
            workload_kind=data.get("workload_kind", ""),
            workload_name=data.get("workload_name", ""),
            pod_name=data.get("pod_name", ""),
            pod_uid=data.get("pod_uid"),
            container_name=data.get("container_name", ""),
            node_name=data.get("node_name", ""),
            incident_id=data.get("incident_id", ""),
            related_scopes=related_scopes,
        )

    def _validate_related_graph(self) -> None:
        counter = [0]

        def visit(scope: "DiagnosisScope", depth: int, path: set) -> None:
            if depth > MAX_INCIDENT_DEPTH:
                raise ValueError(f"incident scope exceeds maximum depth {MAX_INCIDENT_DEPTH}")
            object_id = id(scope)
            if object_id in path:
                raise ValueError("incident related scopes contain a cycle")
            path.add(object_id)
            for related_scope in scope.related_scopes:
                counter[0] += 1
                if counter[0] > MAX_RELATED_SCOPES:
                    raise ValueError(
                        f"incident scope exceeds maximum related scopes {MAX_RELATED_SCOPES}"
                    )
                visit(related_scope, depth + 1, path)
            path.remove(object_id)

        visit(self, 0, set())

    def _normalize_identifier(
        self,
        field_name: str,
        value: Any,
        allow_none: bool = False,
    ):
        if value is None and allow_none:
            return None
        if not isinstance(value, str):
            raise ValueError(f"{field_name} must be a string")
        normalized = value.strip()
        if ":" in normalized:
            raise ValueError(f"{field_name} must not contain ':'")
        if any(unicodedata.category(character).startswith("C") for character in normalized):
            raise ValueError(f"{field_name} must not contain control characters")
        return normalized


@dataclass(frozen=True)
class ServiceKey:
    """Deprecated compatibility adapter for service DiagnosisScope."""

    service_name: str
    cluster_name: str = ""
    namespace: str = ""

    @property
    def stable_id(self) -> str:
        return f"{self.cluster_name}/{self.namespace}/{self.service_name}".strip("/")

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    def to_scope(self, runtime_target: Optional[Dict[str, Any]] = None) -> DiagnosisScope:
        return DiagnosisScope(
            scope_type="service",
            cluster_name=self.cluster_name,
            namespace=self.namespace,
            service_name=self.service_name,
            runtime_target=runtime_target or {},
        )

    @classmethod
    def from_scope(cls, scope: DiagnosisScope) -> "ServiceKey":
        if scope.scope_type != "service":
            raise ValueError("ServiceKey can only adapt a service DiagnosisScope")
        return cls(
            service_name=scope.service_name,
            cluster_name=scope.cluster_name,
            namespace=scope.namespace,
        )


@dataclass(init=False)
class ProblemStatement:
    raw_text: str
    scope: DiagnosisScope
    created_at: str
    updated_at: str

    def __init__(
        self,
        raw_text: str,
        scope: Optional[DiagnosisScope] = None,
        created_at: Optional[str] = None,
        updated_at: Optional[str] = None,
        service_key: Optional[ServiceKey] = None,
        connection_id: str = "",
        preferred_pod_name: str = "",
    ) -> None:
        if isinstance(scope, ServiceKey):
            service_key = scope
            scope = None
        if scope is None and service_key is not None:
            runtime_target = {
                key: value
                for key, value in {
                    "connection_id": connection_id,
                    "pod_name": preferred_pod_name,
                }.items()
                if value
            }
            scope = service_key.to_scope(runtime_target=runtime_target)
        if not isinstance(scope, DiagnosisScope):
            raise ValueError("ProblemStatement requires a DiagnosisScope")

        now = datetime.now().isoformat()
        self.raw_text = raw_text
        self.scope = scope
        self.created_at = created_at or now
        self.updated_at = updated_at or self.created_at

    @property
    def service_key(self) -> Optional[ServiceKey]:
        if self.scope.scope_type != "service":
            return None
        return ServiceKey.from_scope(self.scope)

    @property
    def connection_id(self) -> str:
        return str(self.scope.runtime_target.get("connection_id") or "")

    @property
    def preferred_pod_name(self) -> str:
        return str(
            self.scope.runtime_target.get("preferred_pod_name")
            or self.scope.runtime_target.get("pod_name")
            or ""
        )

    def to_dict(self) -> Dict[str, Any]:
        data = {
            "raw_text": self.raw_text,
            "scope": self.scope.to_dict(),
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "connection_id": self.connection_id,
            "preferred_pod_name": self.preferred_pod_name,
        }
        if self.service_key is not None:
            data["service_key"] = self.service_key.to_dict()
        return data


@dataclass
class Symptom:
    type: str
    confidence: int
    signals: List[str] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class DiagnosisIntent:
    type: str
    confidence: int = 80

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class Hypothesis:
    hypothesis_id: str
    title: str
    confidence: int
    required_evidence: List[str] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class ContextBundle:
    session_id: str
    user_id: int
    scope: Mapping[str, Any]
    runtime_target: Mapping[str, Any]
    scope_key: str
    problem: str
    scene: str = "diagnosis"
    problem_analysis: Mapping[str, Any] = field(default_factory=dict)
    event_summaries: tuple[Mapping[str, Any], ...] = ()
    previous_hypotheses: tuple[Mapping[str, Any], ...] = ()
    previous_plan_summaries: tuple[Mapping[str, Any], ...] = ()
    created_at: str = field(default_factory=lambda: datetime.now().isoformat())
    metadata: Mapping[str, Any] = field(default_factory=dict)
    retrieved_context: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        raw_scope = _safe_context_value(dict(self.scope or {}))
        if not isinstance(raw_scope, dict):
            raise ValueError("scope must be a safe object")
        raw_scope["runtime_target"] = {}
        scope_key = str(self.scope_key or _stable_key_from_payload(raw_scope))
        runtime_target = _safe_context_value(dict(self.runtime_target or {}))
        analysis = _safe_context_value(dict(self.problem_analysis or {}))
        retrieved_context = _safe_context_value(dict(self.retrieved_context or {}))
        metadata = _safe_context_value(dict(self.metadata or {}))
        if not all(isinstance(item, dict) for item in (runtime_target, analysis, retrieved_context, metadata)):
            raise ValueError("ContextBundle fields must contain safe objects")

        def freeze_summaries(value):
            normalized = []
            for item in value or ():
                safe_item = _safe_context_value(dict(item or {}))
                if isinstance(safe_item, dict):
                    normalized.append(_freeze_context_value(safe_item))
            return tuple(normalized)

        object.__setattr__(self, "session_id", str(self.session_id or ""))
        object.__setattr__(self, "user_id", int(self.user_id))
        object.__setattr__(self, "scope", _freeze_context_value(raw_scope))
        object.__setattr__(self, "runtime_target", _freeze_context_value(runtime_target))
        object.__setattr__(self, "scope_key", scope_key)
        object.__setattr__(self, "problem", sanitize_problem_text(self.problem))
        object.__setattr__(self, "scene", str(self.scene or "diagnosis"))
        object.__setattr__(self, "problem_analysis", _freeze_context_value(analysis))
        object.__setattr__(self, "event_summaries", freeze_summaries(self.event_summaries))
        object.__setattr__(self, "previous_hypotheses", freeze_summaries(self.previous_hypotheses))
        object.__setattr__(self, "previous_plan_summaries", freeze_summaries(self.previous_plan_summaries))
        object.__setattr__(self, "retrieved_context", _freeze_context_value(retrieved_context))
        object.__setattr__(self, "metadata", _freeze_context_value(metadata))

    @staticmethod
    def _problem_text(value: Any) -> str:
        return sanitize_problem_text(value)

    @property
    def stable_scope(self) -> Mapping[str, Any]:
        return self.scope

    def to_dict(self) -> Dict[str, Any]:
        return {
            "session_id": self.session_id,
            "user_id": self.user_id,
            "scope": _thaw_context_value(self.scope),
            "stable_scope": _thaw_context_value(self.scope),
            "runtime_target": _thaw_context_value(self.runtime_target),
            "scope_key": self.scope_key,
            "problem": self.problem,
            "scene": self.scene,
            "problem_analysis": _thaw_context_value(self.problem_analysis),
            "event_summaries": _thaw_context_value(self.event_summaries),
            "previous_hypotheses": _thaw_context_value(self.previous_hypotheses),
            "previous_plan_summaries": _thaw_context_value(self.previous_plan_summaries),
            "retrieved_context": _thaw_context_value(self.retrieved_context),
            "created_at": self.created_at,
            "metadata": _thaw_context_value(self.metadata),
        }


@dataclass(frozen=True)
class PlanStep:
    action_id: str
    plan_step_id: str
    hypothesis_id: str
    role_key: str
    execution_source: str
    source_id: str
    params: Mapping[str, Any] = field(default_factory=dict)
    risk_level: str = "low"
    requires_confirmation: bool = False
    evidence_expectation: tuple[str, ...] = ()
    timeout_seconds: int = 60
    execution_state: str = "ready"
    blocking_reason_code: str = ""
    display: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        execution_source = str(self.execution_source or "").strip().lower()
        if execution_source not in _PLAN_EXECUTION_SOURCES:
            raise ValueError("execution_source must reference a registered capability")
        risk_level = str(self.risk_level or "").strip().lower()
        if risk_level not in _PLAN_RISK_LEVELS:
            raise ValueError("unsupported plan risk level")
        timeout = int(self.timeout_seconds)
        if timeout < 1 or timeout > _PLAN_MAX_TIMEOUT_SECONDS:
            raise ValueError("timeout_seconds is outside the allowed range")
        execution_state = str(self.execution_state or "").strip().lower()
        blocking_reason_code = str(self.blocking_reason_code or "").strip()
        if execution_state not in {"ready", "blocked"}:
            raise ValueError("execution_state must be ready or blocked")
        if execution_state == "ready" and blocking_reason_code:
            raise ValueError("blocking_reason_code must be empty when execution_state is ready")
        if execution_state == "blocked" and not blocking_reason_code:
            raise ValueError("blocking_reason_code is required when execution_state is blocked")
        if not isinstance(self.params, Mapping) or not isinstance(self.display, Mapping):
            raise ValueError("PlanStep fields must be safe declarative objects")
        safe_params = dict(self.params)
        safe_display = dict(self.display)
        _validate_strict_declarative(safe_params, "plan_step.params")
        _validate_strict_declarative(safe_display, "plan_step.display")
        expectations = self.evidence_expectation
        if isinstance(expectations, str):
            expectations = (expectations,)
        expectations = tuple(
            str(item).strip() for item in (expectations or ()) if str(item).strip()
        )
        for name in ("action_id", "plan_step_id", "hypothesis_id", "role_key", "source_id"):
            if not str(getattr(self, name) or "").strip():
                raise ValueError(f"{name} is required")
        object.__setattr__(self, "action_id", str(self.action_id).strip())
        object.__setattr__(self, "plan_step_id", str(self.plan_step_id).strip())
        object.__setattr__(self, "hypothesis_id", str(self.hypothesis_id).strip())
        object.__setattr__(self, "role_key", str(self.role_key).strip())
        object.__setattr__(self, "execution_source", execution_source)
        object.__setattr__(self, "source_id", str(self.source_id).strip())
        object.__setattr__(self, "params", _freeze_context_value(safe_params))
        object.__setattr__(self, "risk_level", risk_level)
        object.__setattr__(self, "requires_confirmation", bool(self.requires_confirmation))
        object.__setattr__(self, "evidence_expectation", expectations)
        object.__setattr__(self, "timeout_seconds", timeout)
        object.__setattr__(self, "execution_state", execution_state)
        object.__setattr__(self, "blocking_reason_code", blocking_reason_code)
        object.__setattr__(self, "display", _freeze_context_value(safe_display))

    @property
    def step_id(self) -> str:
        return self.plan_step_id

    @property
    def source(self) -> str:
        return self.execution_source

    @property
    def capability_type(self) -> str:
        return self.execution_source

    @property
    def capability_name(self) -> str:
        return str(self.display.get("name") or self.source_id)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "action_id": self.action_id,
            "plan_step_id": self.plan_step_id,
            "hypothesis_id": self.hypothesis_id,
            "role_key": self.role_key,
            "execution_source": self.execution_source,
            "source": self.execution_source,
            "source_id": self.source_id,
            "params": _thaw_context_value(self.params),
            "risk_level": self.risk_level,
            "requires_confirmation": self.requires_confirmation,
            "evidence_expectation": list(self.evidence_expectation),
            "timeout_seconds": self.timeout_seconds,
            "execution_state": self.execution_state,
            "blocking_reason_code": self.blocking_reason_code,
            "display": _thaw_context_value(self.display),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "PlanStep":
        if not isinstance(data, Mapping):
            raise ValueError("plan step must be an object")
        _validate_strict_declarative(dict(data), "plan_step")
        allowed_fields = {
            "action_id",
            "plan_step_id",
            "step_id",
            "hypothesis_id",
            "role_key",
            "execution_source",
            "source",
            "source_id",
            "params",
            "risk_level",
            "requires_confirmation",
            "evidence_expectation",
            "timeout_seconds",
            "execution_state",
            "blocking_reason_code",
            "display",
        }
        unknown_fields = sorted(set(data) - allowed_fields)
        if unknown_fields:
            raise ValueError(
                "plan step contains unknown field(s): " + ", ".join(unknown_fields)
            )
        return cls(
            action_id=data.get("action_id", ""),
            plan_step_id=data.get("plan_step_id") or data.get("step_id", ""),
            hypothesis_id=data.get("hypothesis_id", ""),
            role_key=data.get("role_key", ""),
            execution_source=data.get("execution_source") or data.get("source", ""),
            source_id=data.get("source_id", ""),
            params=data.get("params") or {},
            risk_level=data.get("risk_level", "low"),
            requires_confirmation=bool(data.get("requires_confirmation", False)),
            evidence_expectation=data.get("evidence_expectation") or (),
            timeout_seconds=data.get("timeout_seconds", 60),
            execution_state=data.get("execution_state", "ready"),
            blocking_reason_code=data.get("blocking_reason_code", ""),
            display=data.get("display") or {},
        )


@dataclass
class DiagnosisStep:
    step_id: str
    hypothesis_id: str
    capability_type: str
    capability_name: str
    risk_level: str
    requires_confirmation: bool
    params: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class DiagnosisPlan:
    plan_id: str
    steps: List[Any]
    session_id: str = ""
    scope_key: str = ""
    version: int = 1
    status: str = "active"
    created_at: str = field(default_factory=lambda: datetime.now().isoformat())
    metadata: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not str(self.plan_id or "").strip():
            raise ValueError("plan_id is required")
        if not str(self.session_id or "").strip():
            raise ValueError("session_id is required")
        if not str(self.scope_key or "").strip():
            raise ValueError("scope_key is required")
        if int(self.version) < 1:
            raise ValueError("plan version must be positive")
        if self.status not in {"draft", "pending", "planned", "active", "completed", "failed", "cancelled"}:
            raise ValueError("unsupported plan status")
        if not isinstance(self.steps, (list, tuple)):
            raise ValueError("plan steps must be an array")
        normalized_steps = []
        for step in self.steps:
            if isinstance(step, Mapping):
                step = PlanStep.from_dict(step)
            if not isinstance(step, (PlanStep, DiagnosisStep)):
                raise ValueError("plan steps must be typed plan contracts")
            _validate_strict_declarative(step.to_dict(), "plan.steps")
            normalized_steps.append(step)
        if not isinstance(self.metadata, Mapping):
            raise ValueError("plan metadata must be safe")
        safe_metadata = dict(self.metadata)
        _validate_strict_declarative(safe_metadata, "plan.metadata")
        self.steps = tuple(normalized_steps)
        self.metadata = _freeze_context_value(safe_metadata)
        self.session_id = str(self.session_id or "")
        self.scope_key = str(self.scope_key or "")
        self.version = int(self.version)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "plan_id": self.plan_id,
            "session_id": self.session_id,
            "scope_key": self.scope_key,
            "version": self.version,
            "status": self.status,
            "created_at": self.created_at,
            "steps": [step.to_dict() for step in self.steps],
            "metadata": _thaw_context_value(self.metadata),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "DiagnosisPlan":
        if not isinstance(data, Mapping):
            raise ValueError("diagnosis plan must be an object")
        _validate_strict_declarative(dict(data), "plan")
        if not isinstance(data.get("steps"), (list, tuple)):
            raise ValueError("plan steps must be an array")
        return cls(
            plan_id=data.get("plan_id", ""),
            session_id=data.get("session_id", ""),
            scope_key=data.get("scope_key", ""),
            version=data.get("version", 1),
            status=data.get("status", "active"),
            created_at=data.get("created_at") or datetime.now().isoformat(),
            steps=[PlanStep.from_dict(item) for item in data["steps"]],
            metadata=data.get("metadata") or {},
        )


def _normalize_evidence_timestamp(value: Any, path: str) -> str:
    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, str) and value.strip():
        text = value.strip().replace("Z", "+00:00")
        try:
            parsed = datetime.fromisoformat(text)
        except ValueError as exc:
            raise ValueError(f"{path} must be a valid timestamp") from exc
    else:
        raise ValueError(f"{path} must be a valid timestamp")
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc).isoformat()


def _evidence_text(value: Any, path: str, limit: int = _EVIDENCE_MAX_STRING) -> str:
    if not isinstance(value, str):
        raise ValueError(f"{path} must be text")
    text = value.strip()
    if not text:
        return ""
    if len(text) > limit:
        raise ValueError(f"{path} exceeds the allowed size")
    if any(unicodedata.category(character).startswith("C") for character in text):
        raise ValueError(f"{path} contains unsupported control characters")
    if (
        _PROBLEM_SECRET_RE.search(text)
        or _PROBLEM_PEM_RE.search(text)
        or _PROBLEM_COMMAND_RE.search(text)
        or re.search(r"(?i)\b(?:raw\s+output|stdout|stderr|model\s+output|prompt|response)\b", text)
    ):
        raise ValueError(f"{path} contains forbidden raw or secret text")
    return text


def _evidence_artifact_path(value: Any, path: str) -> str:
    if not isinstance(value, str):
        raise ValueError(f"{path} must be text")
    text = value.strip()
    if not text:
        return ""
    if len(text) > _EVIDENCE_MAX_STRING:
        raise ValueError(f"{path} exceeds the allowed size")
    if any(unicodedata.category(character).startswith("C") for character in text):
        raise ValueError(f"{path} contains unsupported control characters")
    if "\\" in text or ":" in text or "?" in text or "#" in text:
        raise ValueError(f"{path} must be a controlled relative data path")
    segments = text.split("/")
    if not segments or segments[0] != "data" or any(segment in {"", ".", ".."} for segment in segments):
        raise ValueError(f"{path} must be a controlled relative data path")
    parsed = PurePosixPath(text)
    if parsed.is_absolute():
        raise ValueError(f"{path} must be a controlled relative data path")
    return text


def _evidence_key_is_unsafe(key: Any) -> bool:
    if not isinstance(key, str):
        return True
    normalized = normalize_security_key(key)
    if not normalized:
        return True
    if normalized == "connection_id":
        return False
    if any(marker in normalized for marker in ("api_key", "private_key", "access_key")):
        return True
    return bool(set(normalized.split("_")) & _EVIDENCE_UNSAFE_MARKERS)


def _validate_evidence_value(value: Any, path: str, depth: int = 0) -> None:
    if depth > _EVIDENCE_MAX_DEPTH:
        raise ValueError(f"{path} exceeds the maximum depth")
    if value is None or type(value) in {bool, int}:
        return
    if type(value) is str:
        _evidence_text(value, path)
        return
    if type(value) is float:
        if not math.isfinite(value):
            raise ValueError(f"{path} must contain finite numbers")
        return
    if type(value) is dict:
        if len(value) > _EVIDENCE_MAX_ITEMS:
            raise ValueError(f"{path} exceeds the maximum item count")
        for key, child in value.items():
            if type(key) is not str:
                raise ValueError(f"{path} contains a non-text key")
            if _evidence_key_is_unsafe(key):
                raise ValueError(f"{path}.{key} contains a forbidden evidence field")
            child_path = f"{path}.{key}"
            if normalize_security_key(key) in {"path", "file_path"}:
                _evidence_artifact_path(child, child_path)
            else:
                _validate_evidence_value(child, child_path, depth + 1)
        return
    if type(value) in {list, tuple}:
        if len(value) > _EVIDENCE_MAX_ITEMS:
            raise ValueError(f"{path} exceeds the maximum item count")
        for index, child in enumerate(value):
            _validate_evidence_value(child, f"{path}[{index}]", depth + 1)
        return
    raise ValueError(f"{path} contains an unsupported live object")


def _freeze_evidence_value(value: Any) -> Any:
    if type(value) is dict:
        return MappingProxyType({key: _freeze_evidence_value(child) for key, child in value.items()})
    if type(value) in {list, tuple}:
        return tuple(_freeze_evidence_value(child) for child in value)
    return value


def _thaw_evidence_value(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {key: _thaw_evidence_value(child) for key, child in value.items()}
    if type(value) is tuple:
        return [_thaw_evidence_value(child) for child in value]
    return value


def _canonical_evidence_payload(data: Mapping[str, Any]) -> str:
    return json.dumps(
        _thaw_evidence_value(data),
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )


def _evidence_string(value: Any, path: str, limit: int = 300, required: bool = False) -> str:
    if type(value) is not str:
        raise ValueError(f"{path} must be text")
    text = _evidence_text(value, path, limit)
    if required and not text:
        raise ValueError(f"{path} is required")
    return text


def _validate_evidence_attributes(evidence_type: str, attributes: Mapping[str, Any]) -> None:
    allowed = _EVIDENCE_ATTRIBUTE_FIELDS.get(evidence_type, frozenset()) | _COMMON_EVIDENCE_ATTRIBUTE_FIELDS
    normalized_allowed = {normalize_security_key(key) for key in allowed}
    for key in attributes:
        if type(key) is not str:
            raise ValueError("evidence attributes must use text keys")
        normalized = normalize_security_key(key)
        if normalized in _NON_FACT_EVIDENCE_ATTRIBUTE_FIELDS:
            raise ValueError(f"evidence.attributes.{key} is not a factual attribute")
        if normalized not in normalized_allowed:
            raise ValueError(f"unsupported factual attribute: {key}")


def _validate_evidence_type_anchors(
    evidence_type: str,
    run_id: str,
    artifact_id: str,
    external_ref: str,
    log_source: str,
    source_ref: str,
    target_snapshot: Mapping[str, Any],
) -> None:
    artifact_types = {"profiler_artifact", "cpu_profile_facts", "gc_log_facts", "heap_facts", "thread_dump_facts", "jfr", "heapdump", "thread_dump", "file_artifact"}
    snapshot_types = {"metric_snapshot", "pod_snapshot", "node_snapshot"}
    if evidence_type == "task_run" and not run_id:
        raise ValueError("task_run evidence requires run_id anchor")
    if evidence_type in CPU_EVIDENCE_TYPES and not run_id:
        raise ValueError(f"{evidence_type} evidence requires run_id anchor")
    if evidence_type in artifact_types and not (artifact_id or external_ref):
        raise ValueError(f"{evidence_type} evidence requires artifact anchor")
    if evidence_type in {"application_log", "container_log"} and not (log_source and external_ref):
        raise ValueError("log evidence requires log_source and external_ref anchors")
    if evidence_type in snapshot_types and not (external_ref or source_ref):
        raise ValueError(f"{evidence_type} evidence requires source anchor")
    if evidence_type == "kubernetes_event":
        required_target = ("cluster_name", "namespace", "object_kind", "object_name", "event_uid")
        if not external_ref or not all(
            type(target_snapshot.get(key)) is str and target_snapshot.get(key).strip()
            for key in required_target
        ):
            raise ValueError("kubernetes_event evidence requires event identity anchors")
    if evidence_type in {"arthas_output", "diagnosis_case", "service_memory"}:
        if not any((run_id, artifact_id, external_ref, log_source)):
            raise ValueError(f"{evidence_type} evidence requires a stable source anchor")


_EVIDENCE_OMITTED = object()


@dataclass(frozen=True, init=False)
class Evidence:
    evidence_id: str
    evidence_type: str
    source: str
    source_ref: str
    summary: str
    scope_snapshot: Mapping[str, Any]
    target_snapshot: Mapping[str, Any]
    time_range: Mapping[str, str]
    collected_at: str
    run_id: str
    artifact_id: str
    external_ref: str
    log_source: str
    session_id: str
    plan_id: str
    action_id: str
    plan_step_id: str
    hypothesis_id: str
    role_key: str
    attributes: Mapping[str, Any]
    provenance_hash: str
    status: str
    integrity: Mapping[str, Any]
    availability: Mapping[str, Any]

    def __init__(
        self,
        source: str = "",
        content: Optional[str] = None,
        run_id: str = "",
        step_id: str = "",
        hypothesis_id: str = "",
        *,
        evidence_id: str = "",
        evidence_type: str = "task_run",
        source_ref: str = "",
        summary: Optional[str] = None,
        scope_snapshot: Optional[Mapping[str, Any]] = None,
        target_snapshot: Optional[Mapping[str, Any]] = None,
        time_range: Optional[Mapping[str, Any]] = None,
        collected_at: str = "",
        artifact_id: str = "",
        external_ref: str = "",
        log_source: str = "",
        session_id: str = "",
        plan_id: str = "",
        action_id: str = "",
        plan_step_id: str = "",
        role_key: str = "",
        attributes: Optional[Mapping[str, Any]] = None,
        provenance_hash: Any = _EVIDENCE_OMITTED,
        status: str = "observed",
        integrity: Optional[Mapping[str, Any]] = None,
        availability: Optional[Mapping[str, Any]] = None,
    ) -> None:
        evidence_type = _evidence_string(evidence_type, "evidence_type", 80, required=True).lower()
        if evidence_type not in EVIDENCE_TYPES:
            raise ValueError("unsupported evidence_type")
        status = _evidence_string(status, "status", 40, required=True).lower()
        if status not in EVIDENCE_STATUSES:
            raise ValueError("unsupported evidence status")

        if content is not None and type(content) is not str:
            raise ValueError("content must be text")
        if summary is not None and type(summary) is not str:
            raise ValueError("summary must be text")
        if summary is not None and content is not None:
            if _evidence_text(summary, "summary", _EVIDENCE_MAX_SUMMARY) != _evidence_text(
                content, "content", _EVIDENCE_MAX_SUMMARY
            ):
                raise ValueError("summary and content aliases must match")
        summary_value = summary if summary is not None else content
        if summary_value is None:
            raise ValueError("summary is required")
        source = _evidence_string(source, "source", 200, required=True)
        summary = _evidence_string(summary_value, "summary", _EVIDENCE_MAX_SUMMARY, required=True)

        run_id = _evidence_string(run_id, "run_id")
        artifact_id = _evidence_string(artifact_id, "artifact_id")
        external_ref = _evidence_string(external_ref, "external_ref")
        log_source = _evidence_string(log_source, "log_source")
        session_id = _evidence_string(session_id, "session_id")
        plan_id = _evidence_string(plan_id, "plan_id")
        action_id = _evidence_string(action_id, "action_id")
        step_id = _evidence_string(step_id, "step_id")
        plan_step_id = _evidence_string(plan_step_id, "plan_step_id")
        if step_id and plan_step_id and step_id != plan_step_id:
            raise ValueError("plan_step_id and step_id aliases must match")
        plan_step_id = plan_step_id or step_id
        hypothesis_id = _evidence_string(hypothesis_id, "hypothesis_id")
        role_key = _evidence_string(role_key, "role_key")
        evidence_id = _evidence_string(evidence_id, "evidence_id")
        if provenance_hash is _EVIDENCE_OMITTED:
            supplied_provenance_hash = ""
        else:
            supplied_provenance_hash = _evidence_string(provenance_hash, "provenance_hash", 128, required=True)
            if not re.fullmatch(r"[0-9a-f]{64}", supplied_provenance_hash):
                raise ValueError("provenance_hash must be a SHA-256 digest")

        scope_snapshot = scope_snapshot.to_dict() if isinstance(scope_snapshot, DiagnosisScope) else scope_snapshot
        if type(scope_snapshot) is not dict or not scope_snapshot:
            raise ValueError("scope_snapshot is required")
        if type(target_snapshot) is not dict or not target_snapshot:
            raise ValueError("target_snapshot is required")
        scope_snapshot = dict(scope_snapshot)
        target_snapshot = dict(target_snapshot)
        for snapshot_name, snapshot in (("scope_snapshot", scope_snapshot), ("target_snapshot", target_snapshot)):
            if "metadata" in snapshot:
                metadata = snapshot["metadata"]
                if type(metadata) is not dict or metadata:
                    raise ValueError(f"{snapshot_name}.metadata is not supported")
                snapshot.pop("metadata")
        if type(scope_snapshot.get("scope_type")) is not str or not scope_snapshot.get("scope_type").strip():
            raise ValueError("scope_snapshot.scope_type is required")

        if type(collected_at) is not str or not collected_at.strip():
            raise ValueError("collected_at is required")
        collected_at = _normalize_evidence_timestamp(collected_at, "collected_at")
        if type(time_range) is not dict:
            raise ValueError("time_range is required")
        time_range = dict(time_range)
        if set(time_range) != {"start", "end"}:
            raise ValueError("time_range must contain only start and end")
        start = _normalize_evidence_timestamp(time_range.get("start"), "time_range.start")
        end = _normalize_evidence_timestamp(time_range.get("end"), "time_range.end")
        if start > end:
            raise ValueError("time_range must not be inverted")
        time_range = {"start": start, "end": end}

        source_ref = _evidence_string(source_ref, "source_ref", 500)
        if not source_ref:
            raise ValueError("source_ref anchor is required")
        _validate_evidence_type_anchors(
            evidence_type,
            run_id,
            artifact_id,
            external_ref,
            log_source,
            source_ref,
            target_snapshot,
        )
        if evidence_type in CPU_EVIDENCE_TYPES and not all(
            (session_id, plan_id, action_id, plan_step_id, hypothesis_id, role_key)
        ):
            raise ValueError(f"{evidence_type} evidence requires complete run and plan anchors")

        if attributes is None:
            attributes = {}
        if integrity is None:
            integrity = {}
        if availability is None:
            availability = {}
        if type(attributes) is not dict or type(integrity) is not dict or type(availability) is not dict:
            raise ValueError("evidence structured fields must be plain objects")
        attributes = dict(attributes)
        integrity = dict(integrity)
        availability = dict(availability)
        for name, value in (
            ("scope_snapshot", scope_snapshot),
            ("target_snapshot", target_snapshot),
            ("time_range", time_range),
            ("attributes", attributes),
            ("integrity", integrity),
            ("availability", availability),
        ):
            _validate_evidence_value(value, name)
        _validate_evidence_attributes(evidence_type, attributes)

        anchor_fields = {
            "evidence_type": evidence_type,
            "source": source,
            "source_ref": source_ref,
            "summary": summary,
            "scope_snapshot": scope_snapshot,
            "target_snapshot": target_snapshot,
            "time_range": time_range,
            "collected_at": collected_at,
            "run_id": run_id,
            "artifact_id": artifact_id,
            "external_ref": external_ref,
            "log_source": log_source,
            "session_id": session_id,
            "plan_id": plan_id,
            "action_id": action_id,
            "plan_step_id": plan_step_id,
            "hypothesis_id": hypothesis_id,
            "role_key": role_key,
            "attributes": attributes,
            "status": status,
            "integrity": integrity,
            "availability": availability,
        }
        identity_hash = hashlib.sha256(_canonical_evidence_payload(anchor_fields).encode("utf-8")).hexdigest()
        if not evidence_id:
            evidence_id = f"ev-{identity_hash[:24]}"
        evidence_id = _evidence_string(evidence_id, "evidence_id", 300, required=True)
        provenance_fields = {"evidence_id": evidence_id, **anchor_fields}
        calculated_hash = hashlib.sha256(_canonical_evidence_payload(provenance_fields).encode("utf-8")).hexdigest()
        if supplied_provenance_hash and supplied_provenance_hash != calculated_hash:
            raise ValueError("provenance_hash does not match evidence metadata")

        object.__setattr__(self, "evidence_id", evidence_id)
        object.__setattr__(self, "evidence_type", evidence_type)
        object.__setattr__(self, "source", source)
        object.__setattr__(self, "source_ref", source_ref)
        object.__setattr__(self, "summary", summary)
        object.__setattr__(self, "scope_snapshot", _freeze_evidence_value(scope_snapshot))
        object.__setattr__(self, "target_snapshot", _freeze_evidence_value(target_snapshot))
        object.__setattr__(self, "time_range", _freeze_evidence_value(time_range))
        object.__setattr__(self, "collected_at", collected_at)
        object.__setattr__(self, "run_id", run_id)
        object.__setattr__(self, "artifact_id", artifact_id)
        object.__setattr__(self, "external_ref", external_ref)
        object.__setattr__(self, "log_source", log_source)
        object.__setattr__(self, "session_id", anchor_fields["session_id"])
        object.__setattr__(self, "plan_id", anchor_fields["plan_id"])
        object.__setattr__(self, "action_id", anchor_fields["action_id"])
        object.__setattr__(self, "plan_step_id", anchor_fields["plan_step_id"])
        object.__setattr__(self, "hypothesis_id", anchor_fields["hypothesis_id"])
        object.__setattr__(self, "role_key", anchor_fields["role_key"])
        object.__setattr__(self, "attributes", _freeze_evidence_value(attributes))
        object.__setattr__(self, "provenance_hash", calculated_hash)
        object.__setattr__(self, "status", status)
        object.__setattr__(self, "integrity", _freeze_evidence_value(integrity))
        object.__setattr__(self, "availability", _freeze_evidence_value(availability))

    @property
    def content(self) -> str:
        return self.summary

    @property
    def step_id(self) -> str:
        return self.plan_step_id

    def to_dict(self) -> Dict[str, Any]:
        data = {
            "evidence_id": self.evidence_id,
            "evidence_type": self.evidence_type,
            "source": self.source,
            "source_ref": self.source_ref,
            "summary": self.summary,
            "scope_snapshot": _thaw_evidence_value(self.scope_snapshot),
            "target_snapshot": _thaw_evidence_value(self.target_snapshot),
            "time_range": _thaw_evidence_value(self.time_range),
            "collected_at": self.collected_at,
            "run_id": self.run_id,
            "artifact_id": self.artifact_id,
            "external_ref": self.external_ref,
            "log_source": self.log_source,
            "session_id": self.session_id,
            "plan_id": self.plan_id,
            "action_id": self.action_id,
            "plan_step_id": self.plan_step_id,
            "hypothesis_id": self.hypothesis_id,
            "role_key": self.role_key,
            "attributes": _thaw_evidence_value(self.attributes),
            "provenance_hash": self.provenance_hash,
            "status": self.status,
            "integrity": _thaw_evidence_value(self.integrity),
            "availability": _thaw_evidence_value(self.availability),
            "content": self.summary,
            "step_id": self.plan_step_id,
        }
        return data

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "Evidence":
        if type(data) is not dict:
            raise ValueError("evidence must be an object")
        allowed = {
            "evidence_id",
            "evidence_type",
            "source",
            "source_ref",
            "summary",
            "content",
            "scope_snapshot",
            "target_snapshot",
            "time_range",
            "collected_at",
            "run_id",
            "artifact_id",
            "external_ref",
            "log_source",
            "session_id",
            "plan_id",
            "action_id",
            "plan_step_id",
            "step_id",
            "hypothesis_id",
            "role_key",
            "attributes",
            "provenance_hash",
            "status",
            "integrity",
            "availability",
        }
        scalar_fields = {
            "evidence_id",
            "evidence_type",
            "source",
            "source_ref",
            "summary",
            "content",
            "collected_at",
            "run_id",
            "artifact_id",
            "external_ref",
            "log_source",
            "session_id",
            "plan_id",
            "action_id",
            "plan_step_id",
            "step_id",
            "hypothesis_id",
            "role_key",
            "provenance_hash",
            "status",
        }
        structured_fields = {"scope_snapshot", "target_snapshot", "time_range", "attributes", "integrity", "availability"}
        for key, value in data.items():
            if key not in allowed:
                if _evidence_key_is_unsafe(key):
                    raise ValueError(f"evidence.{key} contains a forbidden evidence field")
                raise ValueError(f"unsupported evidence field: {key}")
            if key in scalar_fields and type(value) is not str:
                raise ValueError(f"evidence.{key} must be text")
            if key in structured_fields and type(value) is not dict:
                raise ValueError(f"evidence.{key} must be a plain object")
        if "summary" in data:
            _evidence_text(data["summary"], "evidence.summary", _EVIDENCE_MAX_SUMMARY)
        if "content" in data:
            _evidence_text(data["content"], "evidence.content", _EVIDENCE_MAX_SUMMARY)
        if "summary" in data and "content" in data and data["summary"] != data["content"]:
            raise ValueError("evidence.summary and evidence.content aliases must match")
        if "plan_step_id" in data and "step_id" in data and data["plan_step_id"] != data["step_id"]:
            raise ValueError("evidence.plan_step_id and evidence.step_id aliases must match")
        constructor_values = dict(
            source=data.get("source", ""),
            content=data.get("content"),
            run_id=data.get("run_id", ""),
            step_id=data.get("step_id", ""),
            hypothesis_id=data.get("hypothesis_id", ""),
            evidence_id=data.get("evidence_id", ""),
            evidence_type=data.get("evidence_type", "task_run"),
            source_ref=data.get("source_ref", ""),
            summary=data.get("summary"),
            scope_snapshot=data.get("scope_snapshot"),
            target_snapshot=data.get("target_snapshot"),
            time_range=data.get("time_range"),
            collected_at=data.get("collected_at", ""),
            artifact_id=data.get("artifact_id", ""),
            external_ref=data.get("external_ref", ""),
            log_source=data.get("log_source", ""),
            session_id=data.get("session_id", ""),
            plan_id=data.get("plan_id", ""),
            action_id=data.get("action_id", ""),
            plan_step_id=data.get("plan_step_id", ""),
            role_key=data.get("role_key", ""),
            attributes=data.get("attributes") or {},
            status=data.get("status", "observed"),
            integrity=data.get("integrity") or {},
            availability=data.get("availability") or {},
        )
        if "provenance_hash" in data:
            constructor_values["provenance_hash"] = data["provenance_hash"]
        return cls(**constructor_values)


@dataclass(frozen=True)
class CorrelationStatement:
    kind: str
    text: str
    evidence_ids: tuple[str, ...] = ()
    supporting_evidence_ids: tuple[str, ...] = ()
    contradicting_evidence_ids: tuple[str, ...] = ()
    confidence: int = 0
    hypothesis_id: str = ""

    def __getitem__(self, key: str) -> Any:
        return self.to_dict()[key]

    def get(self, key: str, default: Any = None) -> Any:
        return self.to_dict().get(key, default)

    def __iter__(self):
        return iter(self.to_dict())

    def __len__(self) -> int:
        return len(self.to_dict())

    def to_dict(self) -> Dict[str, Any]:
        return {
            "kind": self.kind,
            "text": self.text,
            "evidence_ids": list(self.evidence_ids),
            "supporting_evidence_ids": list(self.supporting_evidence_ids),
            "contradicting_evidence_ids": list(self.contradicting_evidence_ids),
            "confidence": self.confidence,
            "hypothesis_id": self.hypothesis_id,
        }


@dataclass(frozen=True)
class CorrelationResult:
    facts: tuple[CorrelationStatement, ...] = ()
    inferences: tuple[CorrelationStatement, ...] = ()
    unresolved_items: tuple[Mapping[str, Any], ...] = ()
    supported_hypotheses: tuple[str, ...] = ()
    contradicted_hypotheses: tuple[str, ...] = ()
    evidence_ids: tuple[str, ...] = ()
    scope_key: str = ""
    status: str = "empty"

    def __post_init__(self) -> None:
        object.__setattr__(self, "facts", tuple(self.facts or ()))
        object.__setattr__(self, "inferences", tuple(self.inferences or ()))
        object.__setattr__(self, "unresolved_items", tuple(_freeze_evidence_value(dict(item)) for item in (self.unresolved_items or ())))
        object.__setattr__(self, "supported_hypotheses", tuple(sorted(set(self.supported_hypotheses or ()))))
        object.__setattr__(self, "contradicted_hypotheses", tuple(sorted(set(self.contradicted_hypotheses or ()))))
        object.__setattr__(self, "evidence_ids", tuple(sorted(set(self.evidence_ids or ()))))

    def to_dict(self) -> Dict[str, Any]:
        return {
            "facts": [item.to_dict() for item in self.facts],
            "inferences": [item.to_dict() for item in self.inferences],
            "unresolved_items": [_thaw_evidence_value(item) for item in self.unresolved_items],
            "supported_hypotheses": list(self.supported_hypotheses),
            "contradicted_hypotheses": list(self.contradicted_hypotheses),
            "evidence_ids": list(self.evidence_ids),
            "scope_key": self.scope_key,
            "status": self.status,
        }


@dataclass
class DiagnosisReport:
    summary: str
    root_cause: str = ""
    confidence: int = 0
    evidence: List[Evidence] = field(default_factory=list)
    recommendations: List[str] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        data = asdict(self)
        data["evidence"] = [item.to_dict() for item in self.evidence]
        return data


@dataclass
class MemoryCandidate:
    memory_type: str
    title: str
    content: str
    confidence: int
    evidence_run_ids: List[str] = field(default_factory=list)
    candidate_id: str = ""
    status: str = "pending_review"
    source_report_id: str = ""
    session_id: str = ""
    evidence_ids: List[str] = field(default_factory=list)
    evidence_run_ids_json: List[str] = field(default_factory=list)
    evidence_case_ids_json: List[str] = field(default_factory=list)
    tags: List[str] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class AgentEvent:
    event_type: str
    payload: Dict[str, Any] = field(default_factory=dict)
    session_id: str = ""
    status: str = "pending"
    role_key: str = ""
    run_id: str = ""
    hypothesis_id: str = ""
    plan_step_id: str = ""
    action_id: str = ""
    round_index: int = 0
    sequence_no: int = 0
    created_at: str = field(default_factory=lambda: datetime.now().isoformat())

    def __post_init__(self) -> None:
        if self.event_type in {"analysis", "role_result"}:
            payload = sanitize_model_analysis(self.payload or {})
            self.payload = payload if isinstance(payload, dict) else {}

    def to_dict(self) -> Dict[str, Any]:
        payload = dict(self.payload or {})
        if self.event_type in {"analysis", "role_result"}:
            safe_payload = sanitize_model_analysis(payload)
            payload = safe_payload if isinstance(safe_payload, dict) else {}
        return {
            "type": self.event_type,
            "event_type": self.event_type,
            "session_id": self.session_id,
            "sequence_no": self.sequence_no,
            "round_index": self.round_index,
            "status": self.status,
            "role_key": self.role_key,
            "run_id": self.run_id,
            "hypothesis_id": self.hypothesis_id,
            "plan_step_id": self.plan_step_id,
            "action_id": self.action_id,
            "created_at": self.created_at,
            "payload": payload,
        }


def event_to_sse_payload(event: AgentEvent) -> str:
    return "data: " + json.dumps(event.to_dict(), ensure_ascii=False) + "\n\n"
