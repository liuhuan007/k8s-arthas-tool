"""Optional, analysis-only AgentScope compatibility boundary."""

from __future__ import annotations

import asyncio
import hashlib
import inspect
import logging
import math
from pathlib import Path
import queue
import threading
import time
from typing import Any

from services.agent_harness.contracts import DiagnosisScope, is_unsafe_declarative_key
from services.model_gateway.contracts import (
    ConfigAccessError,
    ModelGatewayError,
    StructuredOutputValidationError,
)

from .diagnosis_role_contracts import DiagnosisRoleDefinition, DiagnosisRoleResult
from .diagnosis_role_registry import DEFAULT_AGENT_CONFIG_ROOT
from .diagnosis_role_runtime import DiagnosisRoleRuntime
from .diagnosis_role_runtime_adapter import DiagnosisRoleRuntimeUnavailableError


AGENTSCOPE_VERSION = "2.0.4.post1"
_MAX_SYNC_AGENT_WORKERS = 2
_SYNC_AGENT_SCHEDULING_TOLERANCE_SECONDS = 0.1
_UNKNOWN_TASK_KEY = "task-unknown"
_sync_agent_worker_slots = threading.BoundedSemaphore(_MAX_SYNC_AGENT_WORKERS)
logger = logging.getLogger(__name__)


class AgentScopeRuntimeUnavailableError(DiagnosisRoleRuntimeUnavailableError):
    """Raised when the optional AgentScope boundary is not available."""


class AgentScopeRuntimeAdapter:
    def __init__(
        self,
        runtime: DiagnosisRoleRuntime | None = None,
        analysis_driver: Any = None,
        *,
        driver: Any = None,
        agent_factory: Any = None,
        timeout_seconds: int = 90,
        model_config_id: int | None = None,
        config_root: Path | None = None,
        skill_registry: Any = None,
        knowledge_loader: Any = None,
    ) -> None:
        if analysis_driver is not None and driver is not None and analysis_driver is not driver:
            raise ValueError("Only one AgentScope analysis driver may be configured")
        selected_driver = analysis_driver if analysis_driver is not None else driver
        if selected_driver is not None and agent_factory is not None:
            raise ValueError("Only one AgentScope execution mechanism may be configured")
        if selected_driver is not None and not _is_driver(selected_driver):
            raise AgentScopeRuntimeUnavailableError(
                "AgentScope runtime unavailable: analysis driver is incompatible"
            )
        if type(timeout_seconds) is not int or not 10 <= timeout_seconds <= 300:
            raise ValueError("AgentScope timeout must be between 10 and 300 seconds")
        if model_config_id is not None and (
            type(model_config_id) is not int or model_config_id <= 0
        ):
            raise ValueError("AgentScope model config id must be a positive integer")
        self._runtime = (
            runtime
            if runtime is not None
            else DiagnosisRoleRuntime(config_root or DEFAULT_AGENT_CONFIG_ROOT)
        )
        self._driver = selected_driver
        self._agent_factory = agent_factory
        self._timeout_seconds = timeout_seconds
        self._model_config_id = model_config_id
        self._skill_registry = skill_registry
        self._knowledge_loader = knowledge_loader

    def analyze(
        self,
        role: DiagnosisRoleDefinition,
        context: dict[str, Any],
        capabilities: list[dict[str, Any]],
    ) -> DiagnosisRoleResult:
        return self._analyze(
            role,
            context,
            capabilities,
            authoritative_task_key=None,
        )

    def _analyze_coordinator_task(
        self,
        role: DiagnosisRoleDefinition,
        context: dict[str, Any],
        capabilities: list[dict[str, Any]],
        *,
        task_key: str,
    ) -> DiagnosisRoleResult:
        return self._analyze(
            role,
            context,
            capabilities,
            authoritative_task_key=task_key,
        )

    def _analyze(
        self,
        role: DiagnosisRoleDefinition,
        context: dict[str, Any],
        capabilities: list[dict[str, Any]],
        *,
        authoritative_task_key: str | None,
    ) -> DiagnosisRoleResult:
        started_at = time.monotonic()
        log_session_id = _opaque_session_id(None)
        log_task_key = _bounded_task_key(authoritative_task_key)
        failure_category = None
        stage = "input"
        try:
            log_session_id = _opaque_session_id(context)
            if role.status != "published":
                raise ValueError("AgentScope requires a published role")
            sanitized_context = _copy_plain(
                self._runtime.sanitize_context(context),
                "context",
            )
            if type(sanitized_context) is not dict:
                raise ValueError("AgentScope context must be an object")
            sanitized_context.pop("task_key", None)
            prompt = self._render_prompt(role)
            safe_capabilities = _copy_capabilities(capabilities)
            output_schema = _copy_plain(role.output_schema, "output_schema")
            if self._driver is not None:
                raw_output = _invoke_driver(
                    self._driver,
                    prompt=prompt,
                    context=sanitized_context,
                    capabilities=safe_capabilities,
                    output_schema=output_schema,
                )
            else:
                user_id, platform_session_id = _factory_identity(sanitized_context)
                factory = self._get_agent_factory()
                scope_key = sanitized_context.get("scope_key")
                if not isinstance(scope_key, str):
                    scope_key = ""
                agent_session_id = ":".join(
                    (platform_session_id, role.role_key, scope_key.strip())
                )
                skill_binding = self._resolve_skill_binding(
                    role,
                    sanitized_context,
                    user_id,
                )
                session = factory.create_session(
                    role=role,
                    system_prompt=prompt,
                    user_id=user_id,
                    config_id=self._model_config_id,
                    session_id=agent_session_id,
                    output_schema=_copy_plain(output_schema, "output_schema"),
                    skill_directories=skill_binding["directories"],
                    skill_digests=skill_binding["digests"],
                    skill_root=skill_binding["root"],
                )
                payload = {
                    "problem": sanitized_context.get("problem", ""),
                    "context": _copy_plain(sanitized_context, "context"),
                    "available_capabilities": _copy_capabilities(safe_capabilities),
                    "required_output_schema": _copy_plain(
                        output_schema,
                        "output_schema",
                    ),
                }
                stage = "reply"
                raw_output = _resolve_factory_reply(
                    session,
                    payload,
                    self._timeout_seconds,
                )
            if self._driver is not None:
                raw_output = _resolve_awaitable(raw_output)
            stage = "output"
            result = self._runtime.normalize_external_output(
                role,
                raw_output,
                response=None,
            )
            if result.status == "failed":
                failure_category = "output"
            return result
        except Exception as exc:
            failure_category = _failure_category(exc, stage)
            return DiagnosisRoleResult.failed(role, _safe_error(failure_category))
        finally:
            duration_ms = int((time.monotonic() - started_at) * 1000)
            status = "failed" if failure_category is not None else "completed"
            _log_completion(
                runtime="agentscope",
                agentscope_version=AGENTSCOPE_VERSION,
                session_id=log_session_id,
                task_key=log_task_key,
                role_key=role.role_key,
                duration_ms=duration_ms,
                status=status,
                failure_category=failure_category,
            )

    def _render_prompt(self, role: DiagnosisRoleDefinition) -> str:
        render_prompt = getattr(self._runtime, "render_prompt", None)
        if callable(render_prompt):
            return render_prompt(role)
        build_prompt = getattr(self._runtime, "build_prompt", None)
        if callable(build_prompt):
            return build_prompt(role)
        raise ValueError("Diagnosis Role Runtime does not expose a prompt rendering boundary")

    def _get_agent_factory(self):
        if self._agent_factory is None:
            from .agentscope_agent_factory import AgentScopeAgentFactory

            self._agent_factory = AgentScopeAgentFactory()
        return self._agent_factory

    def _resolve_skill_binding(
        self,
        role: DiagnosisRoleDefinition,
        context: dict[str, Any],
        user_id: int,
    ) -> dict[str, Any]:
        empty = {"directories": [], "digests": {}, "root": None}
        scope_payload = context.get("scope")
        if not isinstance(scope_payload, dict):
            return empty
        try:
            scope = DiagnosisScope.from_dict(scope_payload)
        except (TypeError, ValueError):
            return empty
        if scope.scope_type != "service":
            return empty
        registry = self._skill_registry
        if registry is None:
            from services.skill_registry import get_skill_registry

            registry = get_skill_registry()
        loader = self._knowledge_loader
        if loader is None:
            from services.agent_harness.knowledge_context_loader import KnowledgeContextLoader

            loader = KnowledgeContextLoader(database=getattr(registry, "db", None))
        bindings = loader.load_skill_bindings(scope, user_id)
        cards = bindings.get("skill_cards") if isinstance(bindings, dict) else None
        if not isinstance(cards, list):
            return empty
        card_digests = {}
        for card in cards:
            if not isinstance(card, dict):
                continue
            name = card.get("name")
            digest = card.get("package_digest")
            if (
                isinstance(name, str)
                and isinstance(digest, str)
                and len(digest) == 64
                and all(character in "0123456789abcdef" for character in digest.lower())
            ):
                card_digests[name.strip().lower()] = digest.lower()
        names = [name for name in role.skill_refs if name in card_digests]
        if not names:
            return empty
        is_admin = bool(
            callable(getattr(registry, "is_admin_user", None))
            and registry.is_admin_user(user_id)
        )
        directories = list(
            registry.resolve_published_skill_directories(
                names,
                user_id=user_id,
                is_admin=is_admin,
                expected_digests={name: card_digests[name] for name in names},
            )
        )
        if len(directories) != len(names):
            raise ValueError("Service profile Skill binding is incomplete")
        return {
            "directories": directories,
            "digests": {
                str(directory): card_digests[name]
                for name, directory in zip(names, directories)
            },
            "root": getattr(registry, "skill_root", None),
        }


def _is_driver(driver: Any) -> bool:
    return callable(getattr(driver, "analyze", None)) or callable(driver)


def _invoke_driver(driver: Any, **payload):
    target = getattr(driver, "analyze", None)
    if not callable(target):
        target = driver
    try:
        parameters = inspect.signature(target).parameters
    except (TypeError, ValueError):
        return target(**payload)
    if any(parameter.kind == inspect.Parameter.VAR_KEYWORD for parameter in parameters.values()):
        return target(**payload)
    if all(name in parameters for name in payload):
        return target(**payload)
    positional_names = ("prompt", "context", "capabilities", "output_schema")
    aliases = {
        "prompt": ("prompt", "instructions", "rendered_prompt"),
        "context": ("context", "sanitized_context"),
        "capabilities": ("capabilities", "capability_descriptors"),
        "output_schema": ("output_schema", "role_output_schema"),
    }
    if len(parameters) >= len(positional_names):
        return target(*(payload[name] for name in positional_names))
    selected = {}
    for name, names in aliases.items():
        for alias in names:
            if alias in parameters:
                selected[alias] = payload[name]
                break
    if len(selected) != len(parameters):
        raise ValueError("AgentScope analysis driver has an incompatible interface")
    return target(**selected)


def _copy_capabilities(capabilities: Any) -> list[dict[str, Any]]:
    if type(capabilities) is not list:
        raise ValueError("capabilities must be a list")
    copied = _copy_plain(capabilities, "capabilities")
    for descriptor in copied:
        if type(descriptor) is not dict:
            raise ValueError("capabilities must contain objects")
        if "source" not in descriptor or "source_id" not in descriptor:
            raise ValueError("capability descriptors require source and source_id")
        if type(descriptor["source"]) is not str or not descriptor["source"].strip():
            raise ValueError("capability source must be a non-empty string")
        if type(descriptor["source_id"]) is not str or not descriptor["source_id"].strip():
            raise ValueError("capability source_id must be a non-empty string")
    return copied


def _copy_plain(value: Any, path: str):
    if value is None or type(value) in (str, int, bool):
        return value
    if type(value) is float:
        if not math.isfinite(value):
            raise ValueError(f"{path} contains a non-finite value")
        return value
    if type(value) is dict:
        copied = {}
        for key, child in value.items():
            if type(key) is not str:
                raise ValueError(f"{path} contains a non-string key")
            if is_unsafe_declarative_key(key):
                raise ValueError(f"{path}.{key} contains an unsafe field")
            copied[key] = _copy_plain(child, f"{path}.{key}")
        return copied
    if type(value) in (list, tuple, set):
        return [_copy_plain(child, f"{path}[{index}]") for index, child in enumerate(value)]
    raise ValueError(f"{path} contains an unsupported live object")


def _resolve_awaitable(value):
    if not inspect.isawaitable(value):
        return value
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(value)
    close = getattr(value, "close", None)
    if callable(close):
        close()
    raise RuntimeError("Async AgentScope analysis cannot run inside an active event loop")


def _resolve_factory_reply(session: Any, payload: dict, timeout_seconds: float):
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        pass
    else:
        raise RuntimeError(
            "Async AgentScope analysis cannot run inside an active event loop"
        )

    worker_slots = _sync_agent_worker_slots
    if not worker_slots.acquire(blocking=False):
        raise RuntimeError("AgentScope synchronous analysis capacity exhausted")

    try:
        release_lock = threading.Lock()
    except BaseException:
        worker_slots.release()
        raise
    released = False

    def release_once():
        nonlocal released
        with release_lock:
            if released:
                return
            released = True
        worker_slots.release()

    def run_reply():
        outcome = None
        try:
            reply = session.reply_text(payload, timeout_seconds)
            outcome = (True, _resolve_awaitable(reply))
        except BaseException as exc:
            outcome = (False, exc)
        finally:
            try:
                if outcome is not None:
                    results.put(outcome)
            finally:
                release_once()

    try:
        results = queue.Queue(maxsize=1)
        worker = threading.Thread(
            target=run_reply,
            name="agentscope-analysis",
            daemon=True,
        )
        worker.start()
    except BaseException as exc:
        release_once()
        if isinstance(exc, Exception):
            raise RuntimeError("AgentScope synchronous analysis could not start") from None
        raise

    try:
        succeeded, value = results.get(
            timeout=float(timeout_seconds) + _SYNC_AGENT_SCHEDULING_TOLERANCE_SECONDS
        )
    except queue.Empty as exc:
        raise asyncio.TimeoutError() from exc
    if succeeded:
        return value
    raise value


def _safe_error(failure_category: str) -> str:
    return {
        "dependency": "AgentScope runtime is unavailable",
        "config": "AgentScope model configuration is unavailable",
        "timeout": "AgentScope analysis timed out",
        "model": "AgentScope model request failed",
        "output": "AgentScope analysis output is invalid",
        "internal": "AgentScope analysis failed",
    }.get(failure_category, "AgentScope analysis failed")


def _factory_identity(context: Any) -> tuple[int, str]:
    if type(context) is not dict:
        raise ValueError("AgentScope context must be an object")
    user_id = context.get("user_id")
    if type(user_id) is not int or user_id <= 0:
        raise ValueError("AgentScope context requires a positive integer user_id")
    session_id = context.get("session_id")
    if not isinstance(session_id, str) or not session_id.strip():
        raise ValueError("AgentScope context requires a non-empty session_id")
    return user_id, session_id.strip()


def _opaque_session_id(context: Any) -> str:
    session_id = context.get("session_id") if type(context) is dict else ""
    if not isinstance(session_id, str):
        session_id = ""
    digest = hashlib.sha256(
        session_id.encode("utf-8", errors="surrogatepass")
    ).hexdigest()[:24]
    return f"sid-{digest}"


def _bounded_task_key(task_key: Any) -> str:
    if not isinstance(task_key, str) or len(task_key) != 29:
        return _UNKNOWN_TASK_KEY
    if not task_key.startswith("task-"):
        return _UNKNOWN_TASK_KEY
    if any(character not in "0123456789abcdef" for character in task_key[5:]):
        return _UNKNOWN_TASK_KEY
    return task_key


def _failure_category(error: Exception, stage: str) -> str:
    if isinstance(error, asyncio.TimeoutError):
        return "timeout"
    if isinstance(error, DiagnosisRoleRuntimeUnavailableError):
        return "dependency"
    if isinstance(error, ConfigAccessError):
        return "config"
    if isinstance(error, StructuredOutputValidationError):
        return "output"
    if isinstance(error, ModelGatewayError):
        return "model"
    if stage in {"reply", "output"} and isinstance(error, (TypeError, ValueError)):
        return "output"
    return "internal"


def _log_completion(**fields) -> None:
    log_method = logger.warning if fields["status"] == "failed" else logger.info
    log_method("AgentScope analysis completed", extra=fields)
