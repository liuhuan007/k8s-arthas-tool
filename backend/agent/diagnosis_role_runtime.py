"""Text-only model runtime for internal role analysis."""

from __future__ import annotations

import asyncio
import inspect
import json
import math
from pathlib import Path
from typing import Any

from services.model_gateway import ModelRequest, ModelResponse
from services.model_gateway.structured_output import validate_structured_output
from services.agent_harness.contracts import (
    DiagnosisScope,
    is_unsafe_model_key,
    sanitize_model_analysis,
    sanitize_problem_text,
)

from .diagnosis_role_contracts import DiagnosisRoleDefinition, DiagnosisRoleResult


_BASE_PROMPT_FILES = (
    "platform/BOOT.md",
    "platform/TOOLS.md",
    "platform/SAFETY.md",
    "platform/EVIDENCE.md",
    "diagnosis/IDENTITY.md",
    "diagnosis/SOUL.md",
    "diagnosis/BOOTSTRAP.md",
)
_SECRET_KEYS = (
    "token",
    "password",
    "passwd",
    "secret",
    "credential",
    "api_key",
    "apikey",
    "authorization",
    "cookie",
    "private_key",
    "access_key",
)
_COMMAND_KEYS = (
    "command",
    "commands",
    "cmd",
    "shell",
    "script",
    "sql",
)
_RESULT_KEYS = frozenset(
    {
        "result",
        "results",
        "tool_result",
        "tool_results",
        "toolresult",
        "toolresults",
        "execution_result",
        "execution_results",
        "executionresult",
        "executionresults",
    }
)
_OMIT = object()


class DiagnosisRoleRuntime:
    def __init__(self, config_root: Path):
        self.config_root = Path(config_root).resolve()

    def run(self, role, context, model_gateway) -> DiagnosisRoleResult:
        if not isinstance(role, DiagnosisRoleDefinition):
            return DiagnosisRoleResult.failed(None, "Diagnosis Role definition is required")
        if role.status != "published":
            return DiagnosisRoleResult.failed(role, "Only published roles may run")
        if model_gateway is None:
            return DiagnosisRoleResult.failed(role, "Model Gateway is not configured")

        try:
            sanitized_context = self.sanitize_context(context)
            request = ModelRequest(
                messages=[
                    {"role": "system", "content": self._build_prompt(role)},
                    {
                        "role": "user",
                        "content": json.dumps(sanitized_context, ensure_ascii=False, sort_keys=True),
                    },
                ],
                response_schema=role.output_schema,
                metadata={
                    "purpose": "diagnosis-role-analysis",
                    "role_key": role.role_key,
                    "role_version": role.version,
                },
            )
            response = self._invoke_model(model_gateway, request, sanitized_context)
            return self.normalize_external_output(role, response, response=response)
        except Exception as exc:
            return DiagnosisRoleResult.failed(role, str(exc))

    def build_prompt(self, role: DiagnosisRoleDefinition) -> str:
        return self._build_prompt(role)

    def render_prompt(self, role: DiagnosisRoleDefinition) -> str:
        return self.build_prompt(role)

    def normalize_external_output(
        self,
        role: DiagnosisRoleDefinition,
        output,
        response=None,
    ) -> DiagnosisRoleResult:
        structured = self._structured_output(output, role.output_schema)
        self._assert_safe_external_value(structured)
        return self._normalize_result(role, structured, response)

    def normalize_analysis_output(
        self,
        role: DiagnosisRoleDefinition,
        output,
        response=None,
    ) -> DiagnosisRoleResult:
        return self.normalize_external_output(role, output, response=response)

    @classmethod
    def sanitize_context(cls, context) -> Any:
        sanitized = cls._sanitize_value(context, key="context")
        return {} if sanitized is _OMIT else sanitized

    @classmethod
    def _sanitize_value(cls, value, key: str):
        if key and cls._is_unsafe_key(key):
            return _OMIT
        if callable(value):
            return _OMIT
        if value is None or isinstance(value, (str, int, bool)):
            if isinstance(value, str) and key.strip().lower() in {"problem", "problem_text", "raw_text"}:
                return sanitize_problem_text(value)
            return value
        if isinstance(value, float):
            return value if math.isfinite(value) else str(value)
        if type(value) is dict:
            result = {}
            for child_key, child_value in value.items():
                if not isinstance(child_key, str):
                    continue
                sanitized = cls._sanitize_value(child_value, child_key)
                if sanitized is not _OMIT:
                    result[child_key] = sanitized
            return result
        if type(value) in (list, tuple, set):
            result = []
            for item in value:
                sanitized = cls._sanitize_value(item, key)
                if sanitized is not _OMIT:
                    result.append(sanitized)
            return result
        if type(value) is DiagnosisScope:
            return cls._sanitize_value(value.to_dict(), key)
        return _OMIT

    def _build_prompt(self, role: DiagnosisRoleDefinition) -> str:
        prompt_paths = _BASE_PROMPT_FILES + role.prompt_files
        sections = []
        for relative_path in prompt_paths:
            path = self._safe_prompt_path(relative_path)
            sections.append(path.read_text(encoding="utf-8").strip())
        sections.append(
            "## Evidence Grounding & Human Decision Rule\n"
            "- Every inference, hypothesis, and recommendation must cite concrete `evidence_ids` from context when available.\n"
            "- Explicitly separate deterministic runtime facts from business-level hypotheses that require human confirmation."
        )
        sections.append(self._output_contract_section(role))
        return "\n\n---\n\n".join(section for section in sections if section)

    @staticmethod
    def _output_contract_section(role: DiagnosisRoleDefinition) -> str:
        schema = role.output_schema or {}
        allowed = {
            source: sorted(ids)
            for source, ids in (role.capability_refs or {}).items()
        }
        return (
            "## Output Contract (strict JSON, no markdown fences, no extra keys)\n"
            "Return exactly one JSON object matching this schema; every listed key is required, "
            "use `[]` or `0` when you have nothing for a key.\n"
            f"schema: {json.dumps(schema, ensure_ascii=False, sort_keys=True)}\n"
            "- hypotheses: array of {\"title\": string, \"confidence\": number 0-100, \"required_evidence\": string[]}\n"
            "- observations, inferences, unresolved_items: arrays of strings\n"
            "- confidence: number 0-100\n"
            "- capability_requests: array of {\"source\", \"source_id\", \"params\": object, \"evidence_expectation\": string}. "
            "source/source_id MUST be one of the identifiers this role is allowed to request, params MUST be `{}` "
            "unless the capability documents parameters.\n"
            f"allowed capability identifiers: {json.dumps(allowed, ensure_ascii=False, sort_keys=True)}"
        )

    def _safe_prompt_path(self, relative_path: str) -> Path:
        raw_path = Path(relative_path)
        if raw_path.is_absolute():
            raise ValueError(f"Prompt path must be relative: {relative_path}")
        if ".." in raw_path.parts:
            raise ValueError(f"Prompt path must not contain '..' components: {relative_path}")
        try:
            resolved = (self.config_root / raw_path).resolve(strict=True)
            resolved.relative_to(self.config_root)
        except (OSError, ValueError) as exc:
            raise ValueError(f"Unsafe or missing prompt path: {relative_path}") from exc
        if not resolved.is_file():
            raise ValueError(f"Prompt path must be a regular file: {relative_path}")
        return resolved

    def _invoke_model(self, model_gateway, request: ModelRequest, context: dict):
        complete = getattr(model_gateway, "complete", None)
        if complete is not None:
            parameters = inspect.signature(complete).parameters
            if "messages" in parameters:
                result = complete(
                    messages=request.messages,
                    response_schema=request.response_schema,
                    metadata=request.metadata,
                )
            elif "user_id" in parameters:
                result = complete(request, user_id=int(context.get("user_id") or 0))
            else:
                result = complete(request)
            return self._resolve_awaitable(result)

        chat = getattr(model_gateway, "chat", None)
        if chat is not None:
            result = chat(messages=request.messages)
            return self._resolve_awaitable(result)
        if callable(model_gateway):
            return self._resolve_awaitable(model_gateway(request))
        raise ValueError("Model Gateway does not expose a text completion interface")

    @staticmethod
    def _resolve_awaitable(result):
        if not inspect.isawaitable(result):
            return result
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return asyncio.run(result)
        raise RuntimeError("Async model completion cannot run inside an active event loop")

    @staticmethod
    def _structured_output(response, schema: dict) -> dict[str, Any]:
        if isinstance(response, ModelResponse):
            structured = (response.raw_metadata or {}).get("structured")
            if structured is None:
                structured = validate_structured_output(response.content, schema)
        elif isinstance(response, dict) and "content" in response:
            structured = validate_structured_output(str(response.get("content") or ""), schema)
        elif isinstance(response, str):
            structured = validate_structured_output(response, schema)
        elif isinstance(response, dict):
            structured = response
        else:
            raise ValueError("Model Gateway returned an unsupported response")
        validated = validate_structured_output(
            json.dumps(structured, ensure_ascii=False),
            schema,
        )
        if not isinstance(validated, dict):
            raise ValueError("Diagnosis Role output must be an object")
        return validated

    def _normalize_result(
        self,
        role: DiagnosisRoleDefinition,
        output: dict[str, Any],
        response,
    ) -> DiagnosisRoleResult:
        output = sanitize_model_analysis(output)
        if not isinstance(output, dict):
            raise ValueError("Diagnosis Role output must be an object")
        hypotheses = self._normalize_hypotheses(output.get("hypotheses"))
        observations = self._string_list(output.get("observations"), "observations")
        inferences = self._string_list(output.get("inferences"), "inferences")
        unresolved_items = self._string_list(
            output.get("unresolved_items"), "unresolved_items"
        )
        capability_requests, rejected_requests = self._normalize_capability_requests(
            role,
            output.get("capability_requests"),
        )
        unresolved_items = unresolved_items + rejected_requests
        confidence = output.get("confidence")
        if isinstance(confidence, bool) or not isinstance(confidence, (int, float)):
            raise ValueError("Diagnosis Role output confidence must be numeric")
        if not 0 <= float(confidence) <= 100:
            raise ValueError("Diagnosis Role output confidence must be between 0 and 100")
        return DiagnosisRoleResult(
            role_key=role.role_key,
            role_version=role.version,
            hypotheses=hypotheses,
            observations=observations,
            inferences=inferences,
            capability_requests=capability_requests,
            unresolved_items=unresolved_items,
            confidence=float(confidence),
            status="completed",
            model_metadata=self._model_metadata(response),
        )

    @classmethod
    def _assert_safe_external_value(cls, value, path: str = "output") -> None:
        if callable(value):
            raise ValueError(f"{path} contains an unsupported callable")
        if value is None or isinstance(value, (str, int, bool)):
            return
        if isinstance(value, float):
            if not math.isfinite(value):
                raise ValueError(f"{path} contains a non-finite value")
            return
        if type(value) is dict:
            for key, child in value.items():
                if not isinstance(key, str):
                    raise ValueError(f"{path} contains a non-string key")
                if cls._is_unsafe_key(key):
                    raise ValueError(f"{path}.{key} contains an unsafe field")
                cls._assert_safe_external_value(child, f"{path}.{key}")
            return
        if type(value) in (list, tuple, set):
            for index, child in enumerate(value):
                cls._assert_safe_external_value(child, f"{path}[{index}]")
            return
        raise ValueError(f"{path} contains an unsupported live object")

    @staticmethod
    def _normalize_hypotheses(value) -> list[dict[str, Any]]:
        if not isinstance(value, list):
            raise ValueError("Diagnosis Role output hypotheses must be an array")
        normalized = []
        for item in value:
            if not isinstance(item, dict):
                raise ValueError("Each hypothesis must be an object")
            title = item.get("title")
            confidence = item.get("confidence")
            required_evidence = item.get("required_evidence")
            title = sanitize_problem_text(title) if isinstance(title, str) else ""
            if not title.strip():
                continue
            if isinstance(confidence, bool) or not isinstance(confidence, (int, float)):
                raise ValueError("Each hypothesis requires numeric confidence")
            if not 0 <= float(confidence) <= 100:
                raise ValueError("Hypothesis confidence must be between 0 and 100")
            if not isinstance(required_evidence, list) or any(
                not isinstance(entry, str) for entry in required_evidence
            ):
                raise ValueError("Each hypothesis requires a string required_evidence array")
            safe_evidence = [
                sanitize_problem_text(entry)
                for entry in required_evidence
                if sanitize_problem_text(entry)
            ]
            normalized.append(
                {
                    "title": title.strip(),
                    "confidence": float(confidence),
                    "required_evidence": safe_evidence,
                }
            )
        return normalized

    def _normalize_capability_requests(
        self,
        role: DiagnosisRoleDefinition,
        value,
    ) -> tuple[list[dict[str, Any]], list[str]]:
        if not isinstance(value, list):
            raise ValueError("Diagnosis Role output capability_requests must be an array")
        declared = role.capability_refs
        normalized = []
        rejected = []
        for item in value:
            if not isinstance(item, dict):
                raise ValueError("Each capability request must be an object")
            if set(item) != {"source", "source_id", "params", "evidence_expectation"}:
                raise ValueError("Capability request has unsupported execution or result fields")
            source = item.get("source")
            source_id = item.get("source_id")
            params = item.get("params")
            expectation = item.get("evidence_expectation")
            if source not in declared or not isinstance(source_id, str) or source_id not in declared[source]:
                rejected.append(
                    f"Capability request {source}:{source_id} was rejected: not declared by role {role.role_key}"
                )
                continue
            if not isinstance(params, dict):
                raise ValueError("Capability request params must be an object")
            if self._has_forbidden_keys(params):
                raise ValueError("Capability request params contain raw commands or secrets")
            if not isinstance(expectation, str) or not expectation.strip():
                raise ValueError("Capability request requires evidence_expectation")
            sanitized_params = self.sanitize_context(params)
            if not isinstance(sanitized_params, dict) or sanitized_params != params:
                raise ValueError("Capability request params are not declarative-safe")
            normalized.append(
                {
                    "source": source,
                    "source_id": source_id,
                    "params": sanitized_params,
                    "evidence_expectation": expectation.strip(),
                }
            )
        return normalized, rejected

    @classmethod
    def _has_forbidden_keys(cls, value) -> bool:
        if type(value) is dict:
            for key, child in value.items():
                if cls._is_unsafe_key(key):
                    return True
                if cls._has_forbidden_keys(child):
                    return True
        elif type(value) in {list, tuple}:
            return any(cls._has_forbidden_keys(item) for item in value)
        return False

    @staticmethod
    def _is_unsafe_key(key) -> bool:
        return is_unsafe_model_key(key)

    @staticmethod
    def _string_list(value, field_name: str) -> list[str]:
        if not isinstance(value, list) or any(not isinstance(item, str) for item in value):
            raise ValueError(f"Diagnosis Role output {field_name} must be an array of strings")
        return [
            safe_item
            for item in value
            if (safe_item := sanitize_problem_text(item))
        ]

    @staticmethod
    def _model_metadata(response) -> dict[str, Any]:
        if isinstance(response, ModelResponse):
            metadata = {
                "provider_key": response.provider_key,
                "model_name": response.model_name,
                "finish_reason": response.finish_reason,
                "usage": dict(response.usage or {}),
            }
        elif isinstance(response, dict):
            metadata = {
                key: response[key]
                for key in ("provider_key", "model_name", "finish_reason", "usage")
                if key in response
            }
        else:
            metadata = {}
        sanitized = sanitize_model_analysis(metadata)
        return sanitized if isinstance(sanitized, dict) else {}
