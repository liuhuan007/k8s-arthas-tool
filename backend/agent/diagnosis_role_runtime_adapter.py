"""Analysis-only adapters for role runtimes."""

from __future__ import annotations

from typing import Any, Protocol, runtime_checkable

from services.agent_harness.contracts import sanitize_problem_text

from .diagnosis_role_contracts import DiagnosisRoleDefinition, DiagnosisRoleResult
from .diagnosis_role_runtime import DiagnosisRoleRuntime
from .diagnosis_role_registry import DEFAULT_AGENT_CONFIG_ROOT


class DiagnosisRoleRuntimeAdapterError(RuntimeError):
    """Base error for role runtime adapter failures."""


class DiagnosisRoleRuntimeUnavailableError(DiagnosisRoleRuntimeAdapterError):
    """Raised when an explicitly selected runtime cannot be used."""


@runtime_checkable
class DiagnosisRoleRuntimeAdapter(Protocol):
    def analyze(
        self,
        role: DiagnosisRoleDefinition,
        context: dict[str, Any],
        capabilities: list[dict[str, Any]],
    ) -> DiagnosisRoleResult:
        ...


class BuiltinDiagnosisRoleRuntimeAdapter:
    def __init__(
        self,
        runtime: Any = None,
        *,
        config_root=None,
        model_gateway: Any = None,
    ) -> None:
        self._runtime = (
            runtime
            if runtime is not None
            else DiagnosisRoleRuntime(config_root or DEFAULT_AGENT_CONFIG_ROOT)
        )
        self._model_gateway = (
            model_gateway
            if model_gateway is not None
            else _get_default_model_gateway()
        )

    def analyze(
        self,
        role: DiagnosisRoleDefinition,
        context: dict[str, Any],
        capabilities: list[dict[str, Any]],
    ) -> DiagnosisRoleResult:
        run = getattr(self._runtime, "run", None)
        if not callable(run):
            return DiagnosisRoleResult.failed(role, "Builtin Diagnosis Role Runtime is unavailable")
        try:
            result = run(role, context, self._model_gateway)
        except Exception as exc:
            return DiagnosisRoleResult.failed(role, _safe_error(exc, "Builtin role analysis failed"))
        if not isinstance(result, DiagnosisRoleResult):
            return DiagnosisRoleResult.failed(
                role,
                "Builtin Diagnosis Role Runtime returned an invalid result",
            )
        return result


def build_capability_descriptors(role: DiagnosisRoleDefinition) -> list[dict[str, Any]]:
    if not isinstance(role, DiagnosisRoleDefinition):
        raise ValueError("Diagnosis Role definition is required")
    descriptors = []
    for source, references in role.capability_refs.items():
        for source_id in references:
            if type(source_id) is not str or not source_id.strip():
                raise ValueError("Diagnosis Role capability references must be non-empty strings")
            descriptors.append(
                {
                    "source": source,
                    "source_id": source_id,
                }
            )
    return descriptors


def build_diagnosis_role_capabilities(role: DiagnosisRoleDefinition) -> list[dict[str, Any]]:
    return build_capability_descriptors(role)


def _safe_error(error: Exception, fallback: str) -> str:
    sanitized = sanitize_problem_text(str(error))
    return sanitized or fallback


def _get_default_model_gateway():
    from services.model_gateway import get_model_gateway

    return get_model_gateway()
