from __future__ import annotations

from typing import Any, Iterable

from .contracts import EVIDENCE_TYPES


class EvidenceAdapterRegistry:
    """Resolve a Task Center run into one authoritative base Evidence type."""

    _SOURCE_DEFAULTS = {
        "diagnosis_capability": "arthas_output",
        "mcp_tool": "mcp_result",
    }

    _STRUCTURED_FACTS_TYPES = frozenset({
        "cpu_profile_facts",
        "gc_log_facts",
        "heap_facts",
        "thread_dump_facts",
        "kubernetes_event",
        "container_log",
        "metric_snapshot",
    })

    _SOURCE_ALLOWED = {
        "diagnosis_capability": frozenset({"arthas_output"}) | _STRUCTURED_FACTS_TYPES,
        "mcp_tool": frozenset({"mcp_result"}) | _STRUCTURED_FACTS_TYPES,
        "platform_tool": frozenset({"task_run"}) | _STRUCTURED_FACTS_TYPES,
    }

    def resolve_base_type(self, execution_source: Any, expectations: Any) -> str:
        source = str(execution_source or "").strip().lower()
        default_type = self._SOURCE_DEFAULTS.get(source, "task_run")
        allowed = self._SOURCE_ALLOWED.get(source)
        if allowed is None:
            return default_type
        normalized = self._normalize(expectations)
        if not normalized:
            return default_type
        selected = next((item for item in normalized if item in allowed), "")
        if not selected:
            raise ValueError(f"evidence expectation does not match {source} adapter")
        return selected

    @staticmethod
    def _normalize(expectations: Any) -> tuple[str, ...]:
        if expectations is None or expectations == "":
            return ()
        if isinstance(expectations, str):
            values: Iterable[Any] = (expectations,)
        elif type(expectations) in {list, tuple}:
            values = expectations
        else:
            raise ValueError("evidence expectation must be an array of registered types")
        normalized = []
        for item in values:
            if not isinstance(item, str) or not item.strip():
                raise ValueError("evidence expectation must contain registered types")
            evidence_type = item.strip()
            if evidence_type not in EVIDENCE_TYPES:
                raise ValueError(f"evidence expectation is not registered: {evidence_type}")
            if evidence_type not in normalized:
                normalized.append(evidence_type)
        return tuple(normalized)
