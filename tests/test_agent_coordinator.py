import json
import logging
from dataclasses import replace

import pytest

import services.agent_harness.agent_coordinator as agent_coordinator_module
from backend.agent.diagnosis_role_contracts import (
    AgentDelegationTask,
    DiagnosisRoleDefinition,
    DiagnosisRoleResult,
)
from backend.agent.diagnosis_role_runtime_adapter import (
    BuiltinDiagnosisRoleRuntimeAdapter,
)
from backend.agent.diagnosis_role_registry import DEFAULT_AGENT_CONFIG_ROOT
from services.agent_harness.agent_coordinator import AgentCoordinator
from services.agent_harness.contracts import ContextBundle


def _role(key, priority=10):
    return DiagnosisRoleDefinition(
        role_key=key,
        name=key,
        description="safe role",
        domain="diagnosis",
        symptom_types=("cpu_high",),
        supported_scope_types=("service",),
        prompt_files=(),
        skill_refs=(),
        mcp_tool_refs=(),
        tool_refs=("tool_package:12",),
        routing_priority=priority,
        collaboration_policy={"mode": "advisory"},
        risk_policy={"default_level": "low", "direct_execution": "forbidden"},
        input_schema={"type": "object"},
        output_schema={"type": "object"},
        version="1.0.0",
        status="published",
    )


def _context():
    return ContextBundle(
        session_id="session-1",
        user_id=7,
        scope={
            "scope_type": "service",
            "cluster_name": "prod",
            "namespace": "orders",
            "service_name": "orders-service",
        },
        runtime_target={"status": "resolved", "pod_name": "orders-1"},
        scope_key="service:prod:orders:orders-service",
        problem="CPU is high",
        scene="diagnosis",
        problem_analysis={"symptom": {"type": "cpu_high"}},
    )


class _Registry:
    def __init__(self, roles):
        self.roles = {role.role_key: role for role in roles}

    def list_published(self):
        return [self.roles[key] for key in sorted(self.roles)]

    def get_published(self, key):
        role = self.roles.get(key)
        return role if role and role.status == "published" else None


class _MismatchedRegistry(_Registry):
    def get_published(self, key):
        return _role("different-role")


class _Router:
    def __init__(self, roles):
        self.roles = roles

    def route(self, **kwargs):
        return list(self.roles)


class _Runtime:
    def __init__(self):
        self.calls = []

    def run(self, role, context, model_gateway):
        self.calls.append((role, context, model_gateway))
        return DiagnosisRoleResult(
            role_key=role.role_key,
            role_version=role.version,
            hypotheses=[
                {
                    "title": "CPU pressure",
                    "confidence": 80,
                    "required_evidence": ["snapshot"],
                }
            ],
            observations=["bounded observation"],
            capability_requests=[],
            confidence=80,
        )


class _AgentFactory:
    def create_session(self, **payload):
        return type(
            "Session",
            (),
            {"reply_text": lambda self, payload, timeout_seconds: "{}"},
        )()


class _FailingAgentFactory:
    def create_session(self, **payload):
        raise RuntimeError("agentscope factory failed")


class _CapturingAgentSession:
    def __init__(self, factory):
        self._factory = factory

    async def reply_text(self, payload, timeout_seconds):
        self._factory.reply_payloads.append(payload)
        return json.dumps(
            {
                "hypotheses": [],
                "observations": ["bounded observation"],
                "inferences": [],
                "capability_requests": [],
                "unresolved_items": [],
                "confidence": 80,
            }
        )


class _CapturingAgentFactory:
    def __init__(self, error=None):
        self.error = error
        self.create_payloads = []
        self.reply_payloads = []

    def create_session(self, **payload):
        self.create_payloads.append(payload)
        if self.error is not None:
            raise RuntimeError(self.error)
        return _CapturingAgentSession(self)


class _Database:
    def __init__(self):
        self.rows = []

    def execute(self, sql, params=()):
        if sql.strip().startswith("INSERT INTO agent_delegation_tasks"):
            self.rows.append(
                {
                    "id": params[0],
                    "session_id": params[1],
                    "role_key": params[3],
                    "status": params[4],
                    "input_json": params[5],
                }
            )
        elif sql.strip().startswith("UPDATE agent_delegation_tasks"):
            task_id = params[-2]
            for row in self.rows:
                if row["id"] == task_id:
                    row["status"] = params[0]
                    if len(params) > 4:
                        row["output_json"] = params[1]
                        row["error_message"] = params[2]
        return type("Cursor", (), {"rowcount": 1})()

    def fetch_one(self, sql, params=()):
        return next(
            (row for row in self.rows if row["id"] == params[0]),
            None,
        )


class _GatewayWithSecret:
    def __init__(self):
        self.api_key = "review-api-key"
        self.password = "review-password"
        self.marker = "review-gateway-marker"


def test_coordinate_routes_published_roles_in_deterministic_bounded_order():
    roles = [_role("b-role", 1), _role("a-role", 2), _role("draft-role", 0)]
    roles[-1] = DiagnosisRoleDefinition(**{**roles[-1].__dict__, "status": "draft"})
    coordinator = AgentCoordinator(
        role_registry=_Registry(roles),
        role_router=_Router([roles[0], roles[1], roles[2]]),
        max_roles=2,
    )

    tasks = coordinator.coordinate(_context())

    assert [task.role_key for task in tasks] == ["b-role", "a-role"]
    assert all(type(task) is AgentDelegationTask for task in tasks)
    assert all(task.status == "pending" for task in tasks)
    assert all("command" not in json.dumps(task.to_dict()) for task in tasks)


def test_coordinator_default_uses_shared_authoritative_registry(monkeypatch):
    role = _role("published-role")
    shared_registry = _Registry([role])
    monkeypatch.setattr(
        agent_coordinator_module,
        "get_default_diagnosis_role_registry",
        lambda: shared_registry,
        raising=False,
    )

    coordinator = AgentCoordinator(
        role_router=_Router([role]),
        role_runtime=_Runtime(),
        model_gateway=object(),
    )

    assert coordinator._registry is shared_registry
    assert isinstance(coordinator._runtime_adapter, BuiltinDiagnosisRoleRuntimeAdapter)


def test_coordinator_uses_agent_prompt_root_instead_of_registry_config_root():
    role = _role("published-role")
    coordinator = AgentCoordinator(
        role_registry=_Registry([role]),
        role_router=_Router([role]),
        model_gateway=object(),
    )

    assert coordinator._runtime_adapter._runtime.config_root == DEFAULT_AGENT_CONFIG_ROOT.resolve()


def test_coordinator_default_registry_errors_are_not_swallowed(monkeypatch):
    def fail_fast():
        raise ValueError("invalid role configuration")

    monkeypatch.setattr(
        agent_coordinator_module,
        "get_default_diagnosis_role_registry",
        fail_fast,
        raising=False,
    )

    with pytest.raises(ValueError, match="invalid role configuration"):
        AgentCoordinator()


def test_coordinator_rejects_unknown_runtime_name_fail_closed():
    with pytest.raises(ValueError, match="unknown diagnosis role runtime"):
        AgentCoordinator(runtime_name="experimental")


def test_agentscope_coordinator_accepts_factory_not_raw_gateway():
    factory = _AgentFactory()
    coordinator = AgentCoordinator(
        runtime_name="agentscope",
        agentscope_agent_factory=factory,
        agentscope_timeout_seconds=60,
        agentscope_model_config_id=7,
    )

    assert coordinator._runtime_adapter._agent_factory is factory
    assert not hasattr(coordinator, "_model_gateway")


def test_agentscope_coordinator_rejects_raw_model_gateway():
    with pytest.raises(ValueError, match="model_gateway"):
        AgentCoordinator(
            runtime_name="agentscope",
            model_gateway=object(),
            agentscope_agent_factory=_AgentFactory(),
        )


def test_explicit_agentscope_failure_never_runs_builtin_runtime():
    builtin = _Runtime()
    role = _role("published-role")
    coordinator = AgentCoordinator(
        role_registry=_Registry([role]),
        role_router=_Router([role]),
        runtime_name="agentscope",
        role_runtime=builtin,
        agentscope_agent_factory=_FailingAgentFactory(),
    )

    result = coordinator.run(_context(), coordinator.coordinate(_context()))

    assert result[0].status == "failed"
    assert builtin.calls == []


def test_coordinate_rejects_unknown_selected_role_key():
    published = _role("published-role")
    coordinator = AgentCoordinator(
        role_registry=_Registry([published]),
        role_router=_Router([published]),
    )

    tasks = coordinator.coordinate(_context(), selected_role_key="forged-role")

    assert tasks == []


def test_coordinate_rejects_registry_role_key_mismatch():
    coordinator = AgentCoordinator(
        role_registry=_MismatchedRegistry([]),
        role_router=_Router([]),
    )

    tasks = coordinator.coordinate(_context(), selected_role_key="requested-role")

    assert tasks == []


def test_run_uses_text_only_runtime_and_persists_lifecycle_statuses():
    role = _role("published-role")
    runtime = _Runtime()
    database = _Database()
    gateway = object()
    coordinator = AgentCoordinator(
        role_registry=_Registry([role]),
        role_router=_Router([role]),
        role_runtime=runtime,
        model_gateway=gateway,
        database=database,
    )
    tasks = coordinator.coordinate(_context())

    results = coordinator.run(_context(), tasks)

    assert results[0].status == "completed"
    assert runtime.calls[0][2] is gateway
    assert not hasattr(coordinator, "_model_gateway")
    assert coordinator._runtime_adapter._model_gateway is gateway
    assert database.rows[0]["status"] == "completed"
    assert "prompt" not in database.rows[0]["input_json"].lower()


def test_agentscope_driver_preserves_safe_task_persistence_and_capabilities():
    role = _role("published-role")
    database = _Database()
    seen = {}

    def driver(**payload):
        seen.update(payload)
        return {
            "hypotheses": [
                {
                    "title": "CPU pressure",
                    "confidence": 80,
                    "required_evidence": ["snapshot"],
                }
            ],
            "observations": ["bounded observation"],
            "inferences": [],
            "capability_requests": [],
            "unresolved_items": [],
            "confidence": 80,
        }

    coordinator = AgentCoordinator(
        role_registry=_Registry([role]),
        role_router=_Router([role]),
        database=database,
        runtime_name="agentscope",
        agentscope_driver=driver,
    )
    tasks = coordinator.coordinate(_context())
    results = coordinator.run(_context(), tasks)

    assert results[0].status == "completed"
    assert seen["capabilities"] == [{"source": "tool", "source_id": "tool_package:12"}]
    assert database.rows[0]["status"] == "completed"
    assert "model_metadata" not in database.rows[0]["output_json"]


def test_agentscope_failure_persists_safe_failed_task_semantics():
    role = _role("published-role")
    database = _Database()
    coordinator = AgentCoordinator(
        role_registry=_Registry([role]),
        role_router=_Router([role]),
        database=database,
        runtime_name="agentscope",
        agentscope_driver=lambda **payload: {"command": "kubectl delete pod payments-1"},
    )

    results = coordinator.run(_context(), coordinator.coordinate(_context()))

    assert results[0].status == "failed"
    assert database.rows[0]["status"] == "failed"
    assert "kubectl delete pod" not in database.rows[0]["output_json"]
    assert database.rows[0]["error_message"] == "Diagnosis role analysis failed"


def test_runtime_exception_is_logged_with_task_id_not_swallowed(caplog):
    """Regression (C3 real model): every role reported the generic failed string with no log
    line, so the real cause (structured output missing 'observations') was invisible."""
    class _ExplodingAdapter:
        def analyze(self, role, context, capabilities):
            raise RuntimeError("Structured output is missing required key: observations")

    role = _role("published-role")
    caplog.set_level(logging.ERROR, logger="services.agent_harness.agent_coordinator")
    coordinator = AgentCoordinator(
        role_registry=_Registry([role]),
        role_router=_Router([role]),
        runtime_adapter=_ExplodingAdapter(),
    )
    context = _context()
    tasks = coordinator.coordinate(context)

    results = coordinator.run(context, tasks)

    assert results[0].status == "failed"
    records = [
        record for record in caplog.records
        if record.name == "services.agent_harness.agent_coordinator" and record.levelno == logging.ERROR
    ]
    assert len(records) == 1
    assert tasks[0].id in records[0].getMessage()
    assert "missing required key: observations" in records[0].getMessage()


def test_failed_role_result_error_is_logged_not_only_generic_string(caplog):
    """The builtin adapter catches internally and returns failed(result.error=...); that real
    reason must reach the log too, otherwise only the generic persisted string survives."""
    class _FailingAdapter:
        def analyze(self, role, context, capabilities):
            from backend.agent.diagnosis_role_contracts import DiagnosisRoleResult
            return DiagnosisRoleResult.failed(
                role, "Structured output is missing required key: observations"
            )

    role = _role("published-role")
    caplog.set_level(logging.ERROR, logger="services.agent_harness.agent_coordinator")
    coordinator = AgentCoordinator(
        role_registry=_Registry([role]),
        role_router=_Router([role]),
        runtime_adapter=_FailingAdapter(),
    )
    context = _context()
    tasks = coordinator.coordinate(context)

    results = coordinator.run(context, tasks)

    assert results[0].status == "failed"
    messages = [
        record.getMessage() for record in caplog.records
        if record.name == "services.agent_harness.agent_coordinator" and record.levelno == logging.ERROR
    ]
    assert len(messages) == 1
    assert tasks[0].id in messages[0]
    assert "missing required key: observations" in messages[0]


def test_agentscope_success_log_uses_coordinator_task_id_not_request_context(monkeypatch, caplog):
    role = _role("published-role")
    factory = _CapturingAgentFactory()
    original_to_dict = ContextBundle.to_dict

    def spoofed_to_dict(context):
        return {**original_to_dict(context), "task_key": "task-forged-request"}

    monkeypatch.setattr(ContextBundle, "to_dict", spoofed_to_dict)
    caplog.set_level(logging.INFO, logger="backend.agent.agentscope_runtime_adapter")
    coordinator = AgentCoordinator(
        role_registry=_Registry([role]),
        role_router=_Router([role]),
        runtime_name="agentscope",
        agentscope_agent_factory=factory,
    )
    context = _context()
    tasks = coordinator.coordinate(context)

    results = coordinator.run(context, tasks)

    records = [record for record in caplog.records if record.name.endswith("agentscope_runtime_adapter")]
    assert results[0].status == "completed"
    assert len(records) == 1
    assert records[0].task_key == tasks[0].id
    assert records[0].task_key.startswith("task-")
    assert len(records[0].task_key) == 29
    assert "task-forged-request" not in caplog.text
    assert "task_key" not in factory.create_payloads[0]
    assert tasks[0].id not in factory.create_payloads[0]["system_prompt"]
    assert tasks[0].id not in json.dumps(factory.reply_payloads)


def test_agentscope_failure_log_uses_same_task_id_not_request_context(monkeypatch, caplog):
    role = _role("published-role")
    factory = _CapturingAgentFactory(error="provider-secret-marker")
    original_to_dict = ContextBundle.to_dict

    def spoofed_to_dict(context):
        return {**original_to_dict(context), "task_key": "task-forged-request"}

    monkeypatch.setattr(ContextBundle, "to_dict", spoofed_to_dict)
    caplog.set_level(logging.INFO, logger="backend.agent.agentscope_runtime_adapter")
    coordinator = AgentCoordinator(
        role_registry=_Registry([role]),
        role_router=_Router([role]),
        runtime_name="agentscope",
        agentscope_agent_factory=factory,
    )
    context = _context()
    tasks = coordinator.coordinate(context)

    results = coordinator.run(context, tasks)

    records = [record for record in caplog.records if record.name.endswith("agentscope_runtime_adapter")]
    assert results[0].status == "failed"
    assert len(records) == 1
    assert records[0].task_key == tasks[0].id
    assert "task-forged-request" not in caplog.text
    assert "provider-secret-marker" not in caplog.text


def test_agentscope_rejects_explicit_model_gateway_before_driver_construction():
    driver_calls = []

    def driver(**payload):
        driver_calls.append(payload)
        return {}

    with pytest.raises(ValueError, match="model_gateway"):
        AgentCoordinator(
            role_registry=_Registry([_role("published-role")]),
            role_router=_Router([]),
            runtime_name="agentscope",
            model_gateway=_GatewayWithSecret(),
            agentscope_driver=driver,
        )

    assert driver_calls == []


@pytest.mark.parametrize(
    ("field_name", "replacement"),
    [
        ("id", "task-forged"),
        ("session_id", "other-session"),
        ("role_key", "forged-role"),
        ("input_payload", {"context": {"session_id": "other-session"}}),
        ("status", "running"),
    ],
)
def test_run_rejects_forged_delegation_task_before_runtime_or_persistence(field_name, replacement):
    role = _role("published-role")
    runtime = _Runtime()
    database = _Database()
    coordinator = AgentCoordinator(
        role_registry=_Registry([role]),
        role_router=_Router([role]),
        role_runtime=runtime,
        model_gateway=object(),
        database=database,
    )
    context = _context()
    task = coordinator.coordinate(context)[0]
    forged = replace(task, **{field_name: replacement})

    with pytest.raises(ValueError, match="authoritative|identity|pending|deterministic|published"):
        coordinator.run(context, [forged])

    assert runtime.calls == []
    assert len(database.rows) == 1
