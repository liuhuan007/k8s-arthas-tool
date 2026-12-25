import asyncio
import gc
import hashlib
import inspect
import json
import threading
import time

import pytest

import backend.agent.agentscope_runtime_adapter as runtime_adapter_module
from backend.agent import DiagnosisRoleDefinition, DiagnosisRoleResult, DiagnosisRoleRuntime
from backend.agent.agentscope_runtime_adapter import (
    AgentScopeRuntimeAdapter,
)
from backend.agent.diagnosis_role_registry import DEFAULT_AGENT_CONFIG_ROOT
from backend.agent.diagnosis_role_runtime_adapter import (
    BuiltinDiagnosisRoleRuntimeAdapter,
    DiagnosisRoleRuntimeAdapter,
    build_capability_descriptors,
)


def _role():
    return DiagnosisRoleDefinition(
        role_key="cpu-role",
        name="CPU Diagnosis Role",
        description="safe analysis role",
        domain="cpu",
        symptom_types=("cpu_high",),
        supported_scope_types=("service",),
        prompt_files=(),
        skill_refs=("diagnosis.snapshot",),
        mcp_tool_refs=("metrics.read",),
        tool_refs=("jvm.thread_snapshot",),
        routing_priority=10,
        collaboration_policy={"mode": "advisory"},
        risk_policy={"default_level": "low", "direct_execution": "forbidden"},
        input_schema={"type": "object"},
        output_schema={
            "type": "object",
            "properties": {
                "hypotheses": {"type": "array"},
                "observations": {"type": "array"},
                "inferences": {"type": "array"},
                "capability_requests": {"type": "array"},
                "unresolved_items": {"type": "array"},
                "confidence": {"type": "number"},
            },
            "required": [
                "hypotheses",
                "observations",
                "inferences",
                "capability_requests",
                "unresolved_items",
                "confidence",
            ],
            "additionalProperties": False,
        },
        version="1.0.0",
        status="published",
    )


def test_builtin_and_agentscope_adapters_default_to_agent_prompt_root():
    builtin = BuiltinDiagnosisRoleRuntimeAdapter(model_gateway=object())
    agentscope = AgentScopeRuntimeAdapter()

    assert builtin._runtime.config_root == DEFAULT_AGENT_CONFIG_ROOT.resolve()
    assert agentscope._runtime.config_root == DEFAULT_AGENT_CONFIG_ROOT.resolve()


class _RecordingGateway:
    def __init__(self, reply):
        self.requests = []
        self.reply = reply

    def complete(self, request):
        self.requests.append(request)
        return self.reply


def test_role_prompt_declares_output_schema_so_the_model_can_satisfy_validation(tmp_path):
    """Regression (C3 real qwen-flash): the output_schema was only used to validate the
    reply and never shown to the model, so the model invented its own shape
    (diagnosis_scope/next_steps/notes) and every role failed structured validation."""
    gateway = _RecordingGateway(reply=json.dumps(_valid_output()))
    runtime = DiagnosisRoleRuntime(_runtime_root(tmp_path))
    role = _role()

    runtime.run(role, {"problem": "cpu high"}, gateway)

    sent = gateway.requests[0]
    system_prompt = sent.messages[0]["content"]
    assert "capability_requests" in system_prompt
    for key in role.output_schema["required"]:
        assert key in system_prompt
    assert json.dumps(role.output_schema, ensure_ascii=False, sort_keys=True) in system_prompt


def test_undeclared_capability_request_is_dropped_but_role_analysis_survives(tmp_path):
    """Regression (C3 real qwen-flash): one out-of-scope capability request (e.g. a role asks
    for thread_top it does not own) used to raise and discard the whole role result, so four
    valid hypotheses vanished. Governance must reject the action, not the reasoning."""
    output = _valid_output()
    output["capability_requests"] = [
        {"source": "tool", "source_id": "jvm.thread_snapshot", "params": {}, "evidence_expectation": "thread states"},
        {"source": "mcp_tool", "source_id": "thread_top", "params": {}, "evidence_expectation": "top cpu threads"},
    ]
    gateway = _RecordingGateway(reply=json.dumps(output))
    runtime = DiagnosisRoleRuntime(_runtime_root(tmp_path))
    role = _role()  # declares tool jvm.thread_snapshot + mcp_tool metrics.read only

    result = runtime.run(role, {"problem": "cpu high"}, gateway)

    assert result.status == "completed"
    assert [h["title"] for h in result.hypotheses] == ["A hot thread may explain the CPU pressure."]
    assert [c["source_id"] for c in result.capability_requests] == ["jvm.thread_snapshot"]
    assert any("thread_top" in item and "not declared" in item for item in result.unresolved_items)


def _valid_output():
    return {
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


SAFE_CONTEXT_WITH_USER_ID = {
    "session_id": "session-1",
    "user_id": 42,
    "scope_key": "service:payments",
    "problem": "CPU is high",
}
SAFE_CAPABILITIES = [{"source": "tool", "source_id": "jvm.thread_snapshot"}]
SECRET_SESSION_ID = "password=hunter2\nforged_record=true"
MALFORMED_SESSION_ID = "\ud800secret\nforged_record=true"


def _all_agent_worker_slots_recovered(worker_slots, timeout_seconds=1):
    deadline = time.monotonic() + timeout_seconds
    while time.monotonic() < deadline:
        acquired = 0
        try:
            while acquired < runtime_adapter_module._MAX_SYNC_AGENT_WORKERS:
                if not worker_slots.acquire(blocking=False):
                    break
                acquired += 1
        finally:
            for _ in range(acquired):
                worker_slots.release()
        if acquired == runtime_adapter_module._MAX_SYNC_AGENT_WORKERS:
            return True
        time.sleep(0.01)
    return False


class _ReplySession:
    def __init__(self, output=None, error=None):
        self.output = output
        self.error = error
        self.calls = []

    async def reply_text(self, payload, timeout_seconds):
        self.calls.append((payload, timeout_seconds))
        if self.error is not None:
            raise self.error
        return self.output


class _FactoryReturningStrictJson:
    def __init__(self):
        self.calls = []
        self.sessions = []

    def create_session(self, **payload):
        self.calls.append(payload)
        session = _ReplySession(json.dumps(_valid_output()))
        self.sessions.append(session)
        return session


class _TimeoutFactory:
    def create_session(self, **payload):
        return _ReplySession(error=asyncio.TimeoutError())


class _LegacyDriver:
    def __init__(self):
        self.calls = []

    def analyze(self, **payload):
        self.calls.append(payload)
        return _valid_output()


class _LeakingLegacyDriver:
    def analyze(self, **payload):
        raise RuntimeError(
            "reasoning-marker provider-marker C:\\internal\\model.json "
            "password=hunter2"
        )


class _FailingFactory:
    def __init__(self, marker):
        self.marker = marker

    def create_session(self, **payload):
        return _ReplySession(error=RuntimeError(self.marker))


@pytest.mark.parametrize("timeout_seconds", [9, 301, True, 10.0])
def test_agentscope_rejects_invalid_timeout(timeout_seconds, tmp_path):
    with pytest.raises(ValueError, match="timeout"):
        AgentScopeRuntimeAdapter(
            agent_factory=_FactoryReturningStrictJson(),
            timeout_seconds=timeout_seconds,
            config_root=_runtime_root(tmp_path),
        )


@pytest.mark.parametrize("model_config_id", [0, -1, True, 7.0])
def test_agentscope_rejects_invalid_model_config_id(model_config_id, tmp_path):
    with pytest.raises(ValueError, match="model config id"):
        AgentScopeRuntimeAdapter(
            agent_factory=_FactoryReturningStrictJson(),
            model_config_id=model_config_id,
            config_root=_runtime_root(tmp_path),
        )


def _runtime_root(tmp_path):
    root = tmp_path / "agents"
    prompt_files = {
        "platform/BOOT.md": "Platform Boot",
        "platform/TOOLS.md": "Capability References",
        "platform/SAFETY.md": "Safety Boundary",
        "platform/EVIDENCE.md": "Evidence Rules",
        "diagnosis/IDENTITY.md": "Diagnosis Identity",
        "diagnosis/SOUL.md": "Diagnosis Soul",
        "diagnosis/BOOTSTRAP.md": "Diagnosis Bootstrap",
    }
    for relative_path, content in prompt_files.items():
        prompt_path = root / relative_path
        prompt_path.parent.mkdir(parents=True, exist_ok=True)
        prompt_path.write_text(content, encoding="utf-8")
    return root


class _SecretGateway:
    api_key = "gateway-secret"
    config_repository = {"password": "repository-secret"}

    def complete(self, request):
        raise AssertionError("the injected analysis driver should own this call")


class _LegacyRuntime:
    def __init__(self):
        self.calls = []

    def run(self, role, context, model_gateway):
        self.calls.append((role, context, model_gateway))
        return DiagnosisRoleResult(
            role_key=role.role_key,
            role_version=role.version,
            observations=["legacy analysis"],
            confidence=50,
        )


def _reaches_target(value, target):
    pending = [value]
    visited = set()
    while pending:
        current = pending.pop()
        if current is target:
            return True
        current_id = id(current)
        if current_id in visited:
            continue
        visited.add(current_id)
        if current is None or isinstance(current, (str, int, float, bool, bytes)):
            continue
        if type(current) is dict:
            pending.extend(current.keys())
            pending.extend(current.values())
            continue
        if type(current) in (list, tuple, set):
            pending.extend(current)
            continue
        pending.extend(gc.get_referents(current))
    return False


def _contains_model_completion_handle(value):
    pending = [value]
    visited = set()
    while pending:
        current = pending.pop()
        current_id = id(current)
        if current_id in visited:
            continue
        visited.add(current_id)
        if current is None or isinstance(current, (str, int, float, bool, bytes)):
            continue
        if callable(current) or callable(getattr(current, "complete", None)):
            return True
        if type(current) is dict:
            pending.extend(current.keys())
            pending.extend(current.values())
            continue
        if type(current) in (list, tuple, set):
            pending.extend(current)
            continue
        pending.extend(gc.get_referents(current))
    return False


def test_runtime_adapter_protocol_is_runtime_checkable_and_wraps_legacy_runtime():
    legacy = _LegacyRuntime()
    gateway = object()
    adapter = BuiltinDiagnosisRoleRuntimeAdapter(legacy, model_gateway=gateway)

    assert isinstance(adapter, DiagnosisRoleRuntimeAdapter)
    result = adapter.analyze(_role(), {"problem": "CPU is high"}, [])

    assert result.status == "completed"
    assert result.observations == ["legacy analysis"]
    assert len(legacy.calls) == 1
    assert legacy.calls[0][2] is gateway


def test_runtime_adapter_protocol_does_not_expose_model_gateway_parameter():
    for method in (
        DiagnosisRoleRuntimeAdapter.analyze,
        BuiltinDiagnosisRoleRuntimeAdapter.analyze,
        AgentScopeRuntimeAdapter.analyze,
    ):
        assert "model_gateway" not in inspect.signature(method).parameters


def test_builtin_adapter_rejects_invalid_legacy_results_fail_closed():
    class InvalidRuntime:
        def run(self, role, context, model_gateway):
            return {"status": "completed", "command": "must not execute"}

    result = BuiltinDiagnosisRoleRuntimeAdapter(
        InvalidRuntime(), model_gateway=object()
    ).analyze(
        _role(), {}, []
    )

    assert result.status == "failed"
    assert "invalid" in result.error.lower()
    assert "must not execute" not in json.dumps(result.to_dict())


def test_capability_descriptors_are_authoritative_and_inert():
    descriptors = build_capability_descriptors(_role())

    assert descriptors == [
        {"source": "skill", "source_id": "diagnosis.snapshot"},
        {"source": "mcp_tool", "source_id": "metrics.read"},
        {"source": "tool", "source_id": "jvm.thread_snapshot"},
    ]
    forbidden = {"command", "script", "token", "secret", "result", "executor"}
    for descriptor in descriptors:
        assert set(descriptor) == {"source", "source_id"}
        assert forbidden.isdisjoint(descriptor)
        assert all(not callable(value) for value in descriptor.values())


def test_agentscope_without_driver_is_import_safe(tmp_path):
    adapter = AgentScopeRuntimeAdapter(config_root=tmp_path)

    assert isinstance(adapter, AgentScopeRuntimeAdapter)


def test_agentscope_default_path_uses_factory_without_analysis_driver(tmp_path):
    role = _role()
    factory = _FactoryReturningStrictJson()
    adapter = AgentScopeRuntimeAdapter(
        agent_factory=factory,
        timeout_seconds=30,
        model_config_id=7,
        config_root=_runtime_root(tmp_path),
    )

    result = adapter.analyze(role, SAFE_CONTEXT_WITH_USER_ID, SAFE_CAPABILITIES)

    assert result.status == "completed"
    assert factory.calls[0]["user_id"] == 42
    assert factory.calls[0]["config_id"] == 7
    assert factory.calls[0]["session_id"] == (
        "session-1:cpu-role:service:payments"
    )
    reply_payload, timeout_seconds = factory.sessions[0].calls[0]
    assert reply_payload == {
        "problem": "CPU is high",
        "context": SAFE_CONTEXT_WITH_USER_ID,
        "available_capabilities": SAFE_CAPABILITIES,
        "required_output_schema": role.output_schema,
    }
    assert timeout_seconds == 30


def test_agentscope_factory_timeout_is_safe_failure(tmp_path):
    role = _role()
    adapter = AgentScopeRuntimeAdapter(
        agent_factory=_TimeoutFactory(),
        timeout_seconds=10,
        config_root=_runtime_root(tmp_path),
    )

    result = adapter.analyze(role, SAFE_CONTEXT_WITH_USER_ID, SAFE_CAPABILITIES)

    assert result.status == "failed"
    assert "secret" not in result.error.lower()


def test_agentscope_releases_slots_when_result_queue_allocation_fails(
    tmp_path, monkeypatch
):
    worker_slots = threading.BoundedSemaphore(
        runtime_adapter_module._MAX_SYNC_AGENT_WORKERS
    )
    monkeypatch.setattr(
        runtime_adapter_module,
        "_sync_agent_worker_slots",
        worker_slots,
    )

    def fail_queue_allocation(*args, **kwargs):
        raise MemoryError("queue allocation failed")

    adapter = AgentScopeRuntimeAdapter(
        agent_factory=_FactoryReturningStrictJson(),
        timeout_seconds=10,
        config_root=_runtime_root(tmp_path),
    )
    original_queue = runtime_adapter_module.queue.Queue
    monkeypatch.setattr(runtime_adapter_module.queue, "Queue", fail_queue_allocation)

    for _ in range(runtime_adapter_module._MAX_SYNC_AGENT_WORKERS):
        result = adapter.analyze(_role(), SAFE_CONTEXT_WITH_USER_ID, SAFE_CAPABILITIES)
        assert result.status == "failed"
        assert result.error == "AgentScope analysis failed"

    monkeypatch.setattr(runtime_adapter_module.queue, "Queue", original_queue)
    assert _all_agent_worker_slots_recovered(worker_slots)
    recovered = adapter.analyze(_role(), SAFE_CONTEXT_WITH_USER_ID, SAFE_CAPABILITIES)

    assert recovered.status == "completed"


def test_agentscope_releases_slots_when_result_publication_raises_base_exception(
    tmp_path, monkeypatch
):
    worker_slots = threading.BoundedSemaphore(
        runtime_adapter_module._MAX_SYNC_AGENT_WORKERS
    )
    monkeypatch.setattr(
        runtime_adapter_module,
        "_sync_agent_worker_slots",
        worker_slots,
    )
    publication_attempted = threading.Event()

    class PublicationFailureQueue:
        def __init__(self, *args, **kwargs):
            pass

        def put(self, outcome):
            publication_attempted.set()
            raise SystemExit("result publication failed")

        def get(self, timeout):
            assert publication_attempted.wait(timeout)
            raise runtime_adapter_module.queue.Empty

    adapter = AgentScopeRuntimeAdapter(
        agent_factory=_FactoryReturningStrictJson(),
        timeout_seconds=10,
        config_root=_runtime_root(tmp_path),
    )
    adapter._timeout_seconds = 0.01
    original_queue = runtime_adapter_module.queue.Queue
    monkeypatch.setattr(runtime_adapter_module.queue, "Queue", PublicationFailureQueue)
    monkeypatch.setattr(threading, "excepthook", lambda arguments: None)

    for _ in range(runtime_adapter_module._MAX_SYNC_AGENT_WORKERS):
        publication_attempted.clear()
        result = adapter.analyze(_role(), SAFE_CONTEXT_WITH_USER_ID, SAFE_CAPABILITIES)
        assert result.status == "failed"
        assert result.error == "AgentScope analysis timed out"
        assert publication_attempted.is_set()

    monkeypatch.setattr(runtime_adapter_module.queue, "Queue", original_queue)
    assert _all_agent_worker_slots_recovered(worker_slots)
    recovered = adapter.analyze(_role(), SAFE_CONTEXT_WITH_USER_ID, SAFE_CAPABILITIES)

    assert recovered.status == "completed"


def test_agentscope_releases_slots_when_thread_start_raises_base_exception(
    tmp_path, monkeypatch
):
    worker_slots = threading.BoundedSemaphore(
        runtime_adapter_module._MAX_SYNC_AGENT_WORKERS
    )
    monkeypatch.setattr(
        runtime_adapter_module,
        "_sync_agent_worker_slots",
        worker_slots,
    )

    class ThreadWithFailingStart:
        def __init__(self, *args, **kwargs):
            pass

        def start(self):
            raise SystemExit("thread start failed")

    adapter = AgentScopeRuntimeAdapter(
        agent_factory=_FactoryReturningStrictJson(),
        timeout_seconds=10,
        config_root=_runtime_root(tmp_path),
    )
    original_thread = runtime_adapter_module.threading.Thread
    monkeypatch.setattr(runtime_adapter_module.threading, "Thread", ThreadWithFailingStart)

    for _ in range(runtime_adapter_module._MAX_SYNC_AGENT_WORKERS):
        with pytest.raises(SystemExit, match="thread start failed"):
            adapter.analyze(_role(), SAFE_CONTEXT_WITH_USER_ID, SAFE_CAPABILITIES)

    monkeypatch.setattr(runtime_adapter_module.threading, "Thread", original_thread)
    assert _all_agent_worker_slots_recovered(worker_slots)
    recovered = adapter.analyze(_role(), SAFE_CONTEXT_WITH_USER_ID, SAFE_CAPABILITIES)

    assert recovered.status == "completed"


def test_agentscope_success_logging_has_one_safe_structured_record(tmp_path, caplog):
    role = _role()
    caplog.set_level("INFO", logger="backend.agent.agentscope_runtime_adapter")
    adapter = AgentScopeRuntimeAdapter(
        agent_factory=_FactoryReturningStrictJson(),
        timeout_seconds=10,
        config_root=_runtime_root(tmp_path),
    )

    result = adapter.analyze(role, SAFE_CONTEXT_WITH_USER_ID, SAFE_CAPABILITIES)

    assert result.status == "completed"
    records = [
        record
        for record in caplog.records
        if record.name.endswith("agentscope_runtime_adapter")
    ]
    assert len(records) == 1
    assert records[0].status == "completed"
    assert records[0].failure_category is None


def test_agentscope_success_log_uses_opaque_session_identifier(tmp_path, caplog):
    role = _role()
    context = dict(SAFE_CONTEXT_WITH_USER_ID, session_id=SECRET_SESSION_ID)
    caplog.set_level("INFO", logger="backend.agent.agentscope_runtime_adapter")
    adapter = AgentScopeRuntimeAdapter(
        agent_factory=_FactoryReturningStrictJson(),
        timeout_seconds=10,
        config_root=_runtime_root(tmp_path),
    )

    result = adapter.analyze(role, context, SAFE_CAPABILITIES)

    assert result.status == "completed"
    record = [
        item
        for item in caplog.records
        if item.name.endswith("agentscope_runtime_adapter")
    ][-1]
    assert record.session_id.startswith("sid-")
    assert len(record.session_id) == 28
    assert SECRET_SESSION_ID not in record.session_id
    assert "hunter2" not in record.session_id
    assert "\n" not in record.session_id


def test_explicit_legacy_driver_still_uses_compatibility_path(tmp_path):
    role = _role()
    driver = _LegacyDriver()
    adapter = AgentScopeRuntimeAdapter(
        analysis_driver=driver,
        config_root=_runtime_root(tmp_path),
    )

    result = adapter.analyze(role, SAFE_CONTEXT_WITH_USER_ID, SAFE_CAPABILITIES)

    assert result.status == "completed"
    assert driver.calls


def test_explicit_legacy_driver_failure_uses_safe_generic_error(tmp_path, caplog):
    role = _role()
    adapter = AgentScopeRuntimeAdapter(
        analysis_driver=_LeakingLegacyDriver(),
        config_root=_runtime_root(tmp_path),
    )

    result = adapter.analyze(role, SAFE_CONTEXT_WITH_USER_ID, SAFE_CAPABILITIES)

    assert result.status == "failed"
    assert result.error == "AgentScope analysis failed"
    public_text = json.dumps(result.to_dict(), ensure_ascii=False) + caplog.text
    assert "reasoning-marker" not in public_text
    assert "provider-marker" not in public_text
    assert "internal\\model.json" not in public_text
    assert "hunter2" not in public_text


def test_agentscope_rejects_factory_and_legacy_driver_together(tmp_path):
    with pytest.raises(ValueError, match="one.*execution mechanism"):
        AgentScopeRuntimeAdapter(
            analysis_driver=_LegacyDriver(),
            agent_factory=_FactoryReturningStrictJson(),
            config_root=_runtime_root(tmp_path),
        )


def test_agentscope_logging_is_structured_and_does_not_leak_model_errors(
    tmp_path,
    caplog,
):
    role = _role()
    adapter = AgentScopeRuntimeAdapter(
        agent_factory=_FailingFactory("api-key-marker"),
        timeout_seconds=10,
        config_root=_runtime_root(tmp_path),
    )

    result = adapter.analyze(role, SAFE_CONTEXT_WITH_USER_ID, SAFE_CAPABILITIES)

    assert result.status == "failed"
    records = [
        record
        for record in caplog.records
        if record.name.endswith("agentscope_runtime_adapter")
    ]
    assert records[-1].runtime == "agentscope"
    assert records[-1].role_key == role.role_key
    assert records[-1].status == "failed"
    assert records[-1].failure_category in {
        "dependency",
        "config",
        "timeout",
        "model",
        "output",
        "internal",
    }
    assert "api-key-marker" not in caplog.text


def test_agentscope_failure_log_uses_opaque_session_identifier(tmp_path, caplog):
    role = _role()
    context = dict(SAFE_CONTEXT_WITH_USER_ID, session_id=SECRET_SESSION_ID)
    adapter = AgentScopeRuntimeAdapter(
        agent_factory=_FailingFactory("provider-reasoning-marker"),
        timeout_seconds=10,
        config_root=_runtime_root(tmp_path),
    )

    result = adapter.analyze(role, context, SAFE_CAPABILITIES)

    assert result.status == "failed"
    record = [
        item
        for item in caplog.records
        if item.name.endswith("agentscope_runtime_adapter")
    ][-1]
    assert record.session_id.startswith("sid-")
    assert len(record.session_id) == 28
    assert SECRET_SESSION_ID not in record.session_id
    assert "hunter2" not in record.session_id
    assert "\n" not in record.session_id
    assert "provider-reasoning-marker" not in caplog.text


def test_agentscope_log_identifier_handles_lone_surrogate_fail_closed(tmp_path, caplog):
    role = _role()
    context = dict(SAFE_CONTEXT_WITH_USER_ID, session_id=MALFORMED_SESSION_ID)
    caplog.set_level("INFO", logger="backend.agent.agentscope_runtime_adapter")
    adapter = AgentScopeRuntimeAdapter(
        agent_factory=_FactoryReturningStrictJson(),
        timeout_seconds=10,
        config_root=_runtime_root(tmp_path),
    )

    result = adapter.analyze(role, context, SAFE_CAPABILITIES)

    assert result.status == "completed"
    record = [
        item
        for item in caplog.records
        if item.name.endswith("agentscope_runtime_adapter")
    ][-1]
    expected = "sid-" + hashlib.sha256(
        MALFORMED_SESSION_ID.encode("utf-8", errors="surrogatepass")
    ).hexdigest()[:24]
    assert record.session_id == expected
    assert MALFORMED_SESSION_ID not in record.session_id
    assert "secret" not in record.session_id
    assert "\n" not in record.session_id


def test_agentscope_driver_receives_only_sanitized_analysis_boundary(tmp_path):
    seen = {}

    def driver(**payload):
        seen.update(payload)
        return _valid_output()

    adapter = AgentScopeRuntimeAdapter(
        config_root=_runtime_root(tmp_path),
        analysis_driver=driver,
    )
    gateway = _SecretGateway()
    context = {
        "problem": "CPU is high; password=should-not-leak",
        "safe_metric": {"cpu_percent": 99},
        "command": "kubectl delete pod payments-1",
        "callback": lambda: "must not leak",
        "live_payload": object(),
    }

    result = adapter.analyze(
        _role(),
        context,
        build_capability_descriptors(_role()),
    )

    assert result.status == "completed"
    assert set(seen) == {"prompt", "context", "capabilities", "output_schema"}
    assert seen["context"]["problem"].startswith("CPU is high")
    assert "should-not-leak" not in seen["context"]["problem"]
    assert seen["context"]["safe_metric"] == {"cpu_percent": 99}
    assert seen["capabilities"] == build_capability_descriptors(_role())
    assert not _reaches_target(seen, gateway)
    assert not _contains_model_completion_handle(seen)
    json.dumps(seen, ensure_ascii=False)


def test_agentscope_driver_inputs_are_defensive_copies(tmp_path):
    role = _role()
    original_context = {"safe": {"value": 1}}
    original_capabilities = build_capability_descriptors(role)
    original_schema = json.loads(json.dumps(role.output_schema))

    def driver(**payload):
        payload["context"]["safe"]["value"] = 99
        payload["capabilities"].append({"source": "tool", "source_id": "forged"})
        payload["output_schema"]["type"] = "string"
        return _valid_output()

    result = AgentScopeRuntimeAdapter(
        config_root=_runtime_root(tmp_path),
        analysis_driver=driver,
    ).analyze(role, original_context, original_capabilities)

    assert result.status == "completed"
    assert original_context == {"safe": {"value": 1}}
    assert original_capabilities == build_capability_descriptors(role)
    assert role.output_schema == original_schema


class _StructuredGateway:
    def __init__(self, payload):
        self.payload = payload

    def complete(self, request):
        return {"content": json.dumps(self.payload, ensure_ascii=False)}


class _ExplosiveLiveOutput:
    def to_dict(self):
        raise AssertionError("external normalization must not call to_dict")


def _unsafe_external_payload(kind):
    payload = _valid_output()
    if kind == "result":
        payload["hypotheses"][0]["result"] = {"raw": "result-secret"}
    elif kind == "command":
        payload["hypotheses"][0]["command"] = "kubectl delete pod payments-1"
    elif kind == "secret":
        payload["hypotheses"][0]["secret"] = "password=hunter2"
    elif kind == "live":
        payload["observations"] = [_ExplosiveLiveOutput()]
    else:
        raise AssertionError(f"unsupported probe: {kind}")
    return payload


@pytest.mark.parametrize("kind", ["result", "command", "secret", "live"])
def test_builtin_and_agentscope_share_identical_strict_external_output_normalization(
    tmp_path, kind
):
    role = _role()
    role = type(role)(**{**role.__dict__, "output_schema": {"type": "object"}})
    payload = _unsafe_external_payload(kind)
    root = _runtime_root(tmp_path)

    builtin = BuiltinDiagnosisRoleRuntimeAdapter(
        DiagnosisRoleRuntime(root),
        model_gateway=_StructuredGateway(payload),
    ).analyze(role, {"problem": "CPU is high"}, [])
    agentscope = AgentScopeRuntimeAdapter(
        runtime=DiagnosisRoleRuntime(root),
        analysis_driver=lambda **driver_payload: payload,
    ).analyze(role, {"problem": "CPU is high"}, [])

    assert builtin.status == "failed"
    assert agentscope.status == "failed"
    assert agentscope.error == "AgentScope analysis output is invalid"
    serialized = json.dumps(
        {"builtin": builtin.to_dict(), "agentscope": agentscope.to_dict()},
        ensure_ascii=False,
    ).lower()
    assert "result-secret" not in serialized
    assert "kubectl delete pod" not in serialized
    assert "hunter2" not in serialized


def test_agentscope_output_uses_strict_schema_and_shared_result_normalization(tmp_path):
    def driver(**payload):
        output = _valid_output()
        output["observations"] = ["password=hunter2; safe observation remains"]
        return output

    result = AgentScopeRuntimeAdapter(
        config_root=_runtime_root(tmp_path),
        analysis_driver=driver,
    ).analyze(_role(), {"problem": "CPU is high"}, [])

    serialized = json.dumps(result.to_dict(), ensure_ascii=False).lower()
    assert result.status == "completed"
    assert "hunter2" not in serialized
    assert "safe observation remains" in serialized


@pytest.mark.parametrize(
    "bad_output",
    [
        {**_valid_output(), "command": "kubectl delete pod payments-1"},
        {**_valid_output(), "secret": "top-secret"},
        {**_valid_output(), "result": {"raw": "must not leak"}},
        {**_valid_output(), "confidence": "not-a-number"},
    ],
)
def test_agentscope_rejects_unsafe_or_invalid_driver_output_without_leakage(
    tmp_path, bad_output
):
    if bad_output.get("confidence") == "not-a-number":
        bad_output = dict(bad_output)
    driver_output = bad_output

    def driver(**payload):
        return driver_output

    result = AgentScopeRuntimeAdapter(
        config_root=_runtime_root(tmp_path),
        analysis_driver=driver,
    ).analyze(_role(), {"problem": "CPU is high"}, [])

    assert result.status == "failed"
    serialized = json.dumps(result.to_dict(), ensure_ascii=False).lower()
    assert "kubectl delete pod" not in serialized
    assert "top-secret" not in serialized
    assert "must not leak" not in serialized


def test_agentscope_rejects_live_driver_output_without_invoking_user_conversion(tmp_path):
    class ExplosiveLiveObject:
        def __init__(self):
            self.called = False

        def to_dict(self):
            self.called = True
            raise AssertionError("live output must not be converted")

    live = ExplosiveLiveObject()
    output = _valid_output()
    output["observations"] = [live]

    result = AgentScopeRuntimeAdapter(
        config_root=_runtime_root(tmp_path),
        analysis_driver=lambda **payload: output,
    ).analyze(_role(), {"problem": "CPU is high"}, [])

    assert result.status == "failed"
    assert live.called is False
