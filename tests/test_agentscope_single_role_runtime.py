import asyncio
import builtins
import enum
import inspect
import json
import threading
import time

import os

import pytest

_AGENTSCOPE_RUNTIME_DIR = os.environ.get("AGENTSCOPE_RUNTIME_DIR")
_AGENTSCOPE_WHEEL_PATH = os.environ.get("AGENTSCOPE_WHEEL_PATH")
_AGENTSCOPE_VERIFIED_RUNTIME_PROVIDED = bool(
    _AGENTSCOPE_RUNTIME_DIR and _AGENTSCOPE_WHEEL_PATH
)
# AgentScope is an OPTIONAL, DEFERRED runtime (see docs/plans/11-intelligent-diagnosis-platform-roadmap.md,
# "Deferred" section). The tests that drive the REAL AgentScope runtime require the verified wheel/runtime
# provided via AGENTSCOPE_RUNTIME_DIR / AGENTSCOPE_WHEEL_PATH. When absent, skipping them is EXPECTED and by
# design: a deferred feature gap, NOT a legacy bug.
_AGENTSCOPE_DEFERRED_REASON = (
    "AgentScope runtime is optional/deferred; the verified wheel/runtime was not provided "
    "(set AGENTSCOPE_RUNTIME_DIR and AGENTSCOPE_WHEEL_PATH). Skipped by design - not a legacy bug."
)

import backend.agent.agentscope_agent_factory as agent_factory_module
import backend.agent.agentscope_runtime_adapter as runtime_adapter_module
from backend.agent.agentscope_agent_factory import AgentScopeAgentFactory
from backend.agent.agentscope_runtime_adapter import AgentScopeRuntimeAdapter
from backend.agent.diagnosis_role_registry import get_default_diagnosis_role_registry
from backend.agent.diagnosis_role_runtime_adapter import DiagnosisRoleRuntimeUnavailableError
from services.model_gateway.contracts import ModelResponse


SAFE_CONTEXT_WITH_USER_ID = {
    "session_id": "session-1",
    "user_id": 42,
    "scope_key": "service:payments",
    "scope": {"scope_type": "service", "service_name": "payments"},
    "problem": "CPU is high",
}


def _published_role():
    role = get_default_diagnosis_role_registry().get_published("cpu-performance-role")
    assert role is not None
    return role


class _StructuredPort:
    def __init__(self):
        self.calls = []

    def complete(self, **payload):
        self.calls.append(payload)
        structured = {
            "hypotheses": [
                {
                    "title": "A hot thread may explain the CPU pressure.",
                    "confidence": 80,
                    "required_evidence": ["thread snapshot"],
                }
            ],
            "observations": ["CPU is elevated."],
            "inferences": ["Thread evidence is required."],
            "capability_requests": [],
            "unresolved_items": ["No thread snapshot is available."],
            "confidence": 80,
        }
        return ModelResponse(
            content=json.dumps(structured),
            provider_key="fake",
            model_name="fake-model",
            finish_reason="stop",
            usage={"input_tokens": 11, "output_tokens": 7},
            raw_metadata={"structured": structured},
        )


class _SlowStructuredPort(_StructuredPort):
    def __init__(self, delay_seconds):
        super().__init__()
        self.delay_seconds = delay_seconds
        self.started = 0
        self.finished = 0
        self._lock = threading.Lock()

    def complete(self, **payload):
        with self._lock:
            self.started += 1
        try:
            time.sleep(self.delay_seconds)
            return super().complete(**payload)
        finally:
            with self._lock:
                self.finished += 1


def _wait_for_finished(port, expected, timeout_seconds=2):
    deadline = time.monotonic() + timeout_seconds
    while time.monotonic() < deadline:
        with port._lock:
            if port.finished >= expected:
                return True
        time.sleep(0.01)
    return False


def _assert_agentscope_import_is_blocked(monkeypatch, version_lookup):
    imported_modules = []
    original_import = builtins.__import__

    def guarded_import(name, *args, **kwargs):
        if name == "agentscope" or name.startswith("agentscope."):
            imported_modules.append(name)
            raise AssertionError(f"unexpected AgentScope import: {name}")
        return original_import(name, *args, **kwargs)

    monkeypatch.setattr(agent_factory_module.importlib.metadata, "version", version_lookup)
    monkeypatch.setattr(builtins, "__import__", guarded_import)

    with pytest.raises(DiagnosisRoleRuntimeUnavailableError):
        agent_factory_module._load_agentscope_runtime()

    assert imported_modules == []


def _assert_allowlisted_runtime_graph(roots, allowed_application_types):
    forbidden_modules = ("api.", "models.", "services.")
    forbidden_type_fragments = (
        "actionexecutor",
        "database",
        "evidencewriter",
        "mcpclient",
        "providercredential",
        "repository",
    )
    forbidden_field_names = {
        "api_key",
        "apikey",
        "database",
        "evidence_writer",
        "executor",
        "mcp_client",
        "password",
        "provider_credential",
        "repository",
        "secret",
    }
    seen = set()
    pending = list(roots)

    while pending:
        value = pending.pop()
        if value is None or isinstance(value, (str, int, float, bool, bytes, enum.Enum)):
            continue
        if isinstance(value, type) or inspect.isroutine(value) or inspect.ismodule(value):
            module_name = getattr(value, "__module__", "")
            owner = getattr(value, "__self__", None)
            if not module_name and owner is not None:
                module_name = type(owner).__module__
            assert module_name.startswith("agentscope."), module_name
            continue

        value_id = id(value)
        if value_id in seen:
            continue
        seen.add(value_id)

        if type(value) is dict:
            for key, child in value.items():
                assert type(key) is str
                normalized_key = key.lower().strip("_").replace("-", "_")
                assert normalized_key not in forbidden_field_names, key
                pending.append(child)
            continue
        if type(value) in (list, tuple, set, frozenset):
            pending.extend(value)
            continue

        value_type = type(value)
        module_name = value_type.__module__
        qualified_name = f"{module_name}.{value_type.__qualname__}".lower()
        assert not module_name.startswith(forbidden_modules), qualified_name
        if value_type not in allowed_application_types:
            assert module_name.startswith(("agentscope.", "pydantic.")), qualified_name
        if value_type not in allowed_application_types:
            assert not any(
                fragment in qualified_name for fragment in forbidden_type_fragments
            ), qualified_name

        attributes = getattr(value, "__dict__", None)
        if not isinstance(attributes, dict):
            continue
        for name, child in attributes.items():
            normalized_name = name.lower().strip("_").replace("-", "_")
            if normalized_name == "credential":
                assert value_type.__name__ == "ModelGatewayChatModel"
                assert type(child).__name__ == "ModelGatewayCredential"
            else:
                assert normalized_name not in forbidden_field_names, (
                    qualified_name,
                    name,
                )
            pending.append(child)


def test_missing_agentscope_distribution_imports_no_agentscope_submodule(monkeypatch):
    def missing_version(distribution_name):
        assert distribution_name == "agentscope"
        raise agent_factory_module.importlib.metadata.PackageNotFoundError(
            distribution_name
        )

    _assert_agentscope_import_is_blocked(monkeypatch, missing_version)


def test_mismatched_agentscope_distribution_imports_no_agentscope_submodule(
    monkeypatch,
):
    def mismatched_version(distribution_name):
        assert distribution_name == "agentscope"
        return "9.9.9"

    _assert_agentscope_import_is_blocked(monkeypatch, mismatched_version)


@pytest.mark.skipif(not _AGENTSCOPE_VERIFIED_RUNTIME_PROVIDED, reason=_AGENTSCOPE_DEFERRED_REASON)
def test_exact_agentscope_version_loads_authenticated_runtime(
    verified_agentscope_runtime,
):
    runtime = agent_factory_module._load_agentscope_runtime()

    assert runtime.Agent.__module__.startswith("agentscope.agent")
    assert runtime.Toolkit.__module__.startswith("agentscope.tool")


@pytest.mark.skipif(not _AGENTSCOPE_VERIFIED_RUNTIME_PROVIDED, reason=_AGENTSCOPE_DEFERRED_REASON)
def test_factory_builds_real_single_turn_agent(verified_agentscope_runtime):
    role = _published_role()
    factory = AgentScopeAgentFactory(completion_port=_StructuredPort())
    session = factory.create_session(
        role=role,
        system_prompt="safe system prompt",
        user_id=42,
        config_id=7,
        session_id="session-1:task-1",
        output_schema=role.output_schema,
    )
    assert session.agent.__class__.__module__.startswith("agentscope.agent")
    assert session.agent.react_config.max_iters == 1
    assert session.agent.react_config.interruption_raise_cancelled_error is True
    assert session.agent.model_config.max_retries == 0
    assert session.agent.state.session_id == "session-1:task-1"
    assert asyncio.run(session.agent.toolkit.get_tool_schemas()) == []
    assert asyncio.run(session.agent.toolkit.get_skill_instructions()) is None


@pytest.mark.skipif(not _AGENTSCOPE_VERIFIED_RUNTIME_PROVIDED, reason=_AGENTSCOPE_DEFERRED_REASON)
def test_factory_builds_fresh_real_sessions_without_shared_task_state(
    verified_agentscope_runtime,
):
    from backend.agent.agentscope_chat_model import ModelGatewayChatModel
    from backend.agent.model_gateway_completion_port import (
        DefaultModelGatewayCompletionPort,
    )

    role = _published_role()
    factory = AgentScopeAgentFactory()
    first = factory.create_session(
        role=role,
        system_prompt="safe system prompt",
        user_id=42,
        config_id=7,
        session_id="session-1:task-1",
        output_schema=role.output_schema,
    )
    second = factory.create_session(
        role=role,
        system_prompt="safe system prompt",
        user_id=42,
        config_id=7,
        session_id="session-1:task-2",
        output_schema=role.output_schema,
    )

    assert isinstance(factory._completion_port, DefaultModelGatewayCompletionPort)
    assert isinstance(first.agent.model, ModelGatewayChatModel)
    assert isinstance(second.agent.model, ModelGatewayChatModel)
    for attribute in (
        "model",
        "toolkit",
        "state",
        "model_config",
        "context_config",
        "react_config",
    ):
        assert getattr(first.agent, attribute) is not getattr(second.agent, attribute)
    assert first.agent is not second.agent
    assert first.agent.state.session_id == "session-1:task-1"
    assert second.agent.state.session_id == "session-1:task-2"
    assert first.agent.react_config.max_iters == 1
    assert second.agent.react_config.max_iters == 1
    assert asyncio.run(first.agent.toolkit.get_tool_schemas()) == []
    assert asyncio.run(second.agent.toolkit.get_tool_schemas()) == []
    assert asyncio.run(first.agent.toolkit.get_skill_instructions()) is None
    assert asyncio.run(second.agent.toolkit.get_skill_instructions()) is None


@pytest.mark.skipif(not _AGENTSCOPE_VERIFIED_RUNTIME_PROVIDED, reason=_AGENTSCOPE_DEFERRED_REASON)
def test_default_factory_object_graph_has_only_bounded_analysis_authority(
    verified_agentscope_runtime,
):
    from backend.agent.agentscope_agent_factory import AgentScopeAgentSession
    from backend.agent.agentscope_chat_model import (
        ModelGatewayChatModel,
        ModelGatewayCredential,
    )
    from backend.agent.model_gateway_completion_port import (
        DefaultModelGatewayCompletionPort,
    )

    role = _published_role()
    factory = AgentScopeAgentFactory()
    sessions = [
        factory.create_session(
            role=role,
            system_prompt="safe system prompt",
            user_id=42,
            config_id=7,
            session_id=f"session-1:task-{index}",
            output_schema=role.output_schema,
        )
        for index in (1, 2)
    ]
    credential = sessions[0].agent.model.credential
    port = factory._completion_port

    assert type(port) is DefaultModelGatewayCompletionPort
    assert vars(port) == {}
    assert type(credential) is ModelGatewayCredential
    assert set(vars(credential)) == {"id", "name"}
    assert credential.name == "model-gateway"
    assert asyncio.run(sessions[0].agent.toolkit.get_tool_schemas()) == []
    assert asyncio.run(sessions[0].agent.toolkit.get_skill_instructions()) is None

    allowed_application_types = {
        AgentScopeAgentFactory,
        AgentScopeAgentSession,
        ModelGatewayChatModel,
        ModelGatewayChatModel.Parameters,
        ModelGatewayCredential,
        DefaultModelGatewayCompletionPort,
    }
    graph_roots = [factory, port]
    for session in sessions:
        graph_roots.extend(
            (
                session,
                session.agent,
                session.agent.model,
                session.agent.toolkit,
                session.agent.state,
                session.agent.model_config,
                session.agent.context_config,
                session.agent.react_config,
                session.agent.model.credential,
            )
        )

    _assert_allowlisted_runtime_graph(graph_roots, allowed_application_types)


@pytest.mark.skipif(not _AGENTSCOPE_VERIFIED_RUNTIME_PROVIDED, reason=_AGENTSCOPE_DEFERRED_REASON)
def test_real_agent_reply_returns_strict_role_result(verified_agentscope_runtime):
    role = _published_role()
    port = _StructuredPort()
    adapter = AgentScopeRuntimeAdapter(
        agent_factory=AgentScopeAgentFactory(completion_port=port),
        timeout_seconds=30,
    )
    result = adapter.analyze(
        role,
        SAFE_CONTEXT_WITH_USER_ID,
        [{"source": "tool", "source_id": "tool_package:12"}],
    )
    assert result.status == "completed"
    assert result.confidence == 80
    assert port.calls[0]["metadata"]["purpose"] == "diagnosis-role-analysis"


@pytest.mark.skipif(not _AGENTSCOPE_VERIFIED_RUNTIME_PROVIDED, reason=_AGENTSCOPE_DEFERRED_REASON)
def test_real_agent_timeout_is_reported_as_timeout_category(
    verified_agentscope_runtime,
    caplog,
):
    role = _published_role()
    port = _SlowStructuredPort(delay_seconds=1)
    caplog.set_level("INFO", logger="backend.agent.agentscope_runtime_adapter")
    adapter = AgentScopeRuntimeAdapter(
        agent_factory=AgentScopeAgentFactory(completion_port=port),
        timeout_seconds=10,
    )
    adapter._timeout_seconds = 0.05

    started_at = time.monotonic()
    result = adapter.analyze(
        role,
        SAFE_CONTEXT_WITH_USER_ID,
        [{"source": "tool", "source_id": "tool_package:12"}],
    )
    elapsed = time.monotonic() - started_at

    assert result.status == "failed"
    assert result.error == "AgentScope analysis timed out"
    assert elapsed < 0.25
    records = [
        record
        for record in caplog.records
        if record.name.endswith("agentscope_runtime_adapter")
    ]
    assert len(records) == 1
    assert records[0].status == "failed"
    assert records[0].failure_category == "timeout"
    assert _wait_for_finished(port, 1)


@pytest.mark.skipif(not _AGENTSCOPE_VERIFIED_RUNTIME_PROVIDED, reason=_AGENTSCOPE_DEFERRED_REASON)
def test_repeated_real_timeouts_are_capacity_bounded_and_recover(
    verified_agentscope_runtime,
):
    role = _published_role()
    port = _SlowStructuredPort(delay_seconds=1)
    adapter = AgentScopeRuntimeAdapter(
        agent_factory=AgentScopeAgentFactory(completion_port=port),
        timeout_seconds=10,
    )
    adapter._timeout_seconds = 0.05
    max_workers = getattr(runtime_adapter_module, "_MAX_SYNC_AGENT_WORKERS", 2)
    results = []

    for _ in range(max_workers + 1):
        started_at = time.monotonic()
        results.append(
            adapter.analyze(
                role,
                SAFE_CONTEXT_WITH_USER_ID,
                [{"source": "tool", "source_id": "tool_package:12"}],
            )
        )
        assert time.monotonic() - started_at < 0.25

    assert [result.error for result in results[:max_workers]] == [
        "AgentScope analysis timed out"
    ] * max_workers
    assert results[-1].error == "AgentScope analysis failed"
    assert port.started == max_workers
    assert _wait_for_finished(port, max_workers)

    recovery = AgentScopeRuntimeAdapter(
        agent_factory=AgentScopeAgentFactory(completion_port=_StructuredPort()),
        timeout_seconds=10,
    )
    recovery._timeout_seconds = 0.2
    recovered = recovery.analyze(
        role,
        SAFE_CONTEXT_WITH_USER_ID,
        [{"source": "tool", "source_id": "tool_package:12"}],
    )
    assert recovered.status == "completed"
