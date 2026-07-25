import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from services.agent_harness.capability_registry import CapabilityOption, CapabilityRegistry
from services.agent_harness.contracts import DiagnosisScope
from services.agent_harness.safety_gate import InMemoryConfirmationStore, SafetyGate
from services.agent_harness.task_center_bridge import AgentTaskCenterBridge


ROOT = Path(__file__).resolve().parents[1]
REVISION_A = "a" * 64
REVISION_B = "b" * 64


class StaticScopeResolver:
    def __init__(self, status="resolved"):
        self.status = status

    def resolve(self, scope, user_id):
        refreshed = DiagnosisScope.from_dict(scope.to_dict())
        refreshed.runtime_target = {
            "status": self.status,
            "pod_name": "order-abc",
            "connection_id": "conn-order",
        }
        return refreshed


def _scope():
    return DiagnosisScope(
        scope_type="service",
        cluster_name="prod",
        namespace="order",
        service_name="order-service",
    )


def _expert(
    tool_ref="script_template:1",
    *,
    role_key="safety-role",
    status="published",
):
    return SimpleNamespace(
        role_key=role_key,
        status=status,
        skill_refs=(),
        mcp_tool_refs=(),
        tool_refs=(tool_ref,),
        supported_scope_types=("service",),
        supports_scope=lambda scope_type: scope_type == "service",
    )


def _registry(
    raw_option,
    *,
    resolver=None,
    authorized=True,
    role=None,
    role_registry=None,
):
    authoritative_role = role or _expert()
    return CapabilityRegistry(
        scope_resolver=resolver or StaticScopeResolver(),
        authorization_checker=lambda scope, user_id: (
            authorized,
            "namespace denied" if not authorized else "",
        ),
        task_center_provider=lambda user_id: [raw_option],
        skill_provider=lambda user_id: [],
        mcp_registration_provider=lambda user_id: [],
        platform_tool_provider=lambda user_id: [],
        role_registry=role_registry
        or SimpleNamespace(
            get_published=lambda role_key: authoritative_role
            if role_key == authoritative_role.role_key
            else None,
        ),
    )


def _raw_option(**overrides):
    option = {
        "source": "script_template",
        "id": 1,
        "name": "safe-capability",
        "reference_id": "cap.safe",
        "description": "Safe diagnostic read",
        "category": "jvm",
        "version": "1",
        "status": "published",
        "publication_status": "published",
        "created_by": 7,
        "risk_level": "low",
        "parameters_schema": {"type": "object"},
        "evidence_expectation": ["text"],
        "source_revision_digest": REVISION_A,
    }
    option.update(overrides)
    return option


def _action(**overrides):
    action = {
        "source": "script_template",
        "source_id": "1",
        "role_key": "safety-role",
        "session_id": "session-1",
        "action_id": "action-1",
        "params": {"count": 1},
        "risk_level": "low",
        "requires_confirmation": False,
        "available": True,
        "parameters_schema": {"type": "object", "additionalProperties": True},
    }
    action.update(overrides)
    return action


def test_spoofed_client_metadata_cannot_downgrade_authoritative_risk():
    gate = SafetyGate(_registry(_raw_option(risk_level="high")))

    decision = gate.evaluate(_action(), _scope(), user_id=7)

    assert decision.status == "need_confirmation"
    assert decision.risk_level == "high"
    assert decision.reason_code == "confirmation_required"


@pytest.mark.parametrize(
    ("action", "reason_code"),
    [
        ({"source": "inline_script", "source_id": "inline", "params": {}}, "inline_script_forbidden"),
        ({"source": "platform_tool", "source_id": "free", "params": {"command": "rm -rf /"}}, "free_command_forbidden"),
        ({"source": "platform_tool", "source_id": "free", "params": {"shell_command": "whoami"}}, "free_command_forbidden"),
        ({"source": "unknown", "source_id": "x", "params": {}}, "invalid_source"),
    ],
)
def test_invalid_free_command_and_inline_script_actions_are_denied(action, reason_code):
    decision = SafetyGate(_registry(_raw_option())).evaluate(action, _scope(), user_id=7)

    assert decision.status == "deny"
    assert decision.reason_code == reason_code


@pytest.mark.parametrize(
    "unsafe_key",
    [
        "shell_command",
        "shell-command",
        "shell.command",
        "shell command",
        "shellCommand",
        "ShellCommand",
        "launchCommand",
        "taskDefinitionDraft",
    ],
)
def test_safety_gate_rejects_all_free_command_key_aliases(unsafe_key):
    action = _action(params={"nested": {unsafe_key: "whoami"}})

    decision = SafetyGate(_registry(_raw_option())).evaluate(action, _scope(), user_id=7)

    assert decision.status == "deny"
    assert decision.reason_code == "free_command_forbidden"


def test_forbidden_missing_and_undeclared_options_are_denied():
    expert = _expert("script_template:different")
    forbidden_gate = SafetyGate(_registry(_raw_option(risk_level="forbidden")))
    missing_gate = SafetyGate(_registry(_raw_option(), role=expert))

    forbidden = forbidden_gate.evaluate(_action(), _scope(), user_id=7)
    undeclared = missing_gate.evaluate(_action(), _scope(), user_id=7)
    missing = missing_gate.evaluate(
        _action(source_id="missing"),
        _scope(),
        user_id=7,
    )

    assert (forbidden.status, forbidden.reason_code) == ("deny", "forbidden_capability")
    assert (undeclared.status, undeclared.reason_code) == ("deny", "role_not_declared")
    assert (missing.status, missing.reason_code) == ("deny", "option_missing")


def test_unresolved_target_and_missing_distribution_require_action():
    unresolved = SafetyGate(
        _registry(_raw_option(), resolver=StaticScopeResolver(status="unresolved"))
    ).evaluate(_action(), _scope(), user_id=7)
    package_expert = _expert("tool_package:2")
    distribution = SafetyGate(
        _registry(
            _raw_option(
                source="tool_package",
                id=2,
                reference_id="cap.safe",
                requires_distribution=True,
                distributed=False,
            ),
            role=package_expert,
        )
    ).evaluate(
        _action(source="tool_package", source_id="2"),
        _scope(),
        user_id=7,
    )

    assert (unresolved.status, unresolved.reason_code) == ("need_action", "target_unresolved")
    assert distribution.status == "need_action"
    assert distribution.reason_code == "distribution_required"
    assert distribution.required_action["type"] == "toolbox_distribution"


def test_low_risk_allows_only_after_authorization_availability_and_preflight():
    preflight_calls = []
    gate = SafetyGate(
        _registry(_raw_option()),
        preflight_runner=lambda option, action, scope, user_id: preflight_calls.append(
            (option.source_id, scope.stable_key(), user_id)
        )
        or {"can_run": True, "status": "ready"},
    )

    decision = gate.evaluate(_action(), _scope(), user_id=7)

    assert decision.status == "allow"
    assert decision.reason_code == "authorized"
    assert preflight_calls == [("1", "service:prod:order:order-service", 7)]

    blocked = SafetyGate(
        _registry(_raw_option()),
        preflight_runner=lambda option, action, scope, user_id: {
            "can_run": False,
            "status": "missing_dependency",
            "message": "install helper first",
        },
    ).evaluate(_action(), _scope(), user_id=7)
    assert (blocked.status, blocked.reason_code) == ("need_action", "preflight_required")
    assert blocked.preflight["status"] == "missing_dependency"


def test_confirmation_tokens_are_opaque_atomic_single_use_and_context_bound():
    gate = SafetyGate(_registry(_raw_option(risk_level="medium")))
    action = _action()

    first = gate.evaluate(action, _scope(), user_id=7)
    second = gate.evaluate({**action, "action_id": "action-2"}, _scope(), user_id=7)
    boolean_only = gate.evaluate({**action, "confirmed": True}, _scope(), user_id=7)
    confirmed = gate.evaluate(
        {**action, "confirmation": {"token": first.confirmation["token"]}},
        _scope(),
        user_id=7,
    )
    replayed = gate.evaluate(
        {**action, "confirmation": {"token": first.confirmation["token"]}},
        _scope(),
        user_id=7,
    )
    cross_session = gate.evaluate(
        {
            **action,
            "session_id": "session-2",
            "confirmation": {"token": second.confirmation["token"]},
        },
        _scope(),
        user_id=7,
    )

    assert first.status == "need_confirmation"
    assert second.status == "need_confirmation"
    assert first.confirmation["token"] != second.confirmation["token"]
    assert len(first.confirmation["token"]) >= 32
    assert "fingerprint" not in first.confirmation
    assert boolean_only.status == "need_confirmation"
    assert confirmed.status == "allow"
    assert replayed.status == "need_confirmation"
    assert replayed.reason_code == "confirmation_mismatch"
    assert cross_session.status == "need_confirmation"
    assert cross_session.reason_code == "confirmation_mismatch"


def test_confirmation_rejects_expiry_cross_context_and_authoritative_draft_change():
    now = [datetime(2026, 7, 18, 12, 0, tzinfo=timezone.utc)]
    store = InMemoryConfirmationStore(
        ttl_seconds=30,
        clock=lambda: now[0],
        token_factory=lambda: f"opaque-{len(store._records) + 1}",
    )
    raw_option = _raw_option(risk_level="high", runtime="arthas")
    gate = SafetyGate(_registry(raw_option), confirmation_store=store)
    action = _action()

    issued = gate.evaluate(action, _scope(), user_id=7)
    token = issued.confirmation["token"]
    cross_user = gate.evaluate(
        {**action, "confirmation": {"token": token}},
        _scope(),
        user_id=8,
    )
    cross_action = gate.evaluate(
        {**action, "action_id": "other", "confirmation": {"token": token}},
        _scope(),
        user_id=7,
    )
    cross_params = gate.evaluate(
        {**action, "params": {"count": 2}, "confirmation": {"token": token}},
        _scope(),
        user_id=7,
    )
    changed_scope = DiagnosisScope(
        scope_type="service",
        cluster_name="prod",
        namespace="order",
        service_name="billing-service",
    )
    cross_scope = gate.evaluate(
        {**action, "confirmation": {"token": token}},
        changed_scope,
        user_id=7,
    )

    assert cross_user.reason_code == "foreign_owner"
    assert cross_action.reason_code == "confirmation_mismatch"
    assert cross_params.reason_code == "confirmation_mismatch"
    assert cross_scope.status == "need_confirmation"
    assert cross_scope.reason_code == "confirmation_mismatch"

    raw_option["runtime"] = "shell"
    changed_draft = gate.evaluate(
        {**action, "confirmation": {"token": token}},
        _scope(),
        user_id=7,
    )
    assert changed_draft.reason_code == "confirmation_mismatch"

    fresh = gate.evaluate(action, _scope(), user_id=7)
    now[0] += timedelta(seconds=31)
    expired = gate.evaluate(
        {**action, "confirmation": {"token": fresh.confirmation["token"]}},
        _scope(),
        user_id=7,
    )
    assert expired.status == "need_confirmation"
    assert expired.reason_code == "confirmation_expired"


def test_confirmation_is_bound_to_authoritative_source_revision_digest():
    raw_option = _raw_option(
        risk_level="medium",
        source_revision_digest=REVISION_A,
    )
    gate = SafetyGate(_registry(raw_option))
    action = _action()

    issued = gate.evaluate(action, _scope(), user_id=7)
    raw_option["source_revision_digest"] = REVISION_B
    changed = gate.evaluate(
        {**action, "confirmation": {"token": issued.confirmation["token"]}},
        _scope(),
        user_id=7,
    )

    assert issued.status == "need_confirmation"
    assert changed.status == "need_confirmation"
    assert changed.reason_code == "confirmation_mismatch"
    changed_params = __import__("json").loads(changed.canonical_draft["params_json"])
    assert changed_params["source_revision_digest"] == REVISION_B
    public = changed.to_dict()
    assert "canonical_draft" not in public
    assert "script_body" not in str(public)


def test_safety_gate_ignores_forged_role_and_reloads_published_authority_each_time():
    authoritative = [
        _expert("script_template:different", role_key="authority-role")
    ]
    registry_calls = []

    def get_published(role_key):
        registry_calls.append(role_key)
        return authoritative[0]

    registry = _registry(
        _raw_option(),
        role=authoritative[0],
        role_registry=SimpleNamespace(get_published=get_published),
    )
    forged = _expert(
        "script_template:1",
        role_key="authority-role",
    )
    registry.list_candidates(_scope(), forged, user_id=7)
    gate = SafetyGate(registry)
    action = _action(role_key="authority-role", role=forged)

    denied = gate.evaluate(action, _scope(), user_id=7)
    authoritative[0] = _expert(
        "script_template:1",
        role_key="authority-role",
        status="draft",
    )
    draft = gate.evaluate(action, _scope(), user_id=7)
    authoritative[0] = _expert(
        "script_template:1",
        role_key="authority-role",
        status="disabled",
    )
    disabled = gate.evaluate(action, _scope(), user_id=7)

    assert (denied.status, denied.reason_code) == ("deny", "role_not_declared")
    assert (draft.status, draft.reason_code) == ("deny", "role_not_declared")
    assert (disabled.status, disabled.reason_code) == ("deny", "role_not_declared")
    assert registry_calls == ["authority-role", "authority-role", "authority-role"]


def test_task_center_bridge_does_not_run_until_safety_gate_allows_and_requires_run_id():
    expert = _expert()
    high_registry = _registry(_raw_option(risk_level="high"))
    high_option = high_registry.list_available(_scope(), expert, user_id=7)[0]
    execution_calls = []
    high_bridge = AgentTaskCenterBridge(
        capability_registry=high_registry,
        safety_gate=SafetyGate(high_registry),
        execution_runner=lambda draft, user_id, mode: execution_calls.append(
            (draft, user_id, mode)
        ),
    )
    action = high_bridge.build_task_action(
        {
            "step_id": "s1",
            "plan_step_id": "s1",
            "action_id": "a1",
            "session_id": "session-1",
            "plan_id": "plan-1",
            "hypothesis_id": "h1",
            "role_key": expert.role_key,
            "params": {"count": 1},
        },
        high_option,
        _scope().to_dict(),
    )

    event = high_bridge.execute_task_action(action, user_id=7)

    assert event.event_type == "need_confirmation"
    assert execution_calls == []

    low_registry = _registry(_raw_option())
    low_option = low_registry.list_available(_scope(), expert, user_id=7)[0]
    low_bridge = AgentTaskCenterBridge(
        capability_registry=low_registry,
        safety_gate=SafetyGate(low_registry),
        execution_runner=lambda draft, user_id, mode: {
            "id": "run-7",
            "user_id": user_id,
            "status": "success",
            "started_at": "2026-07-19T02:00:00Z",
            "finished_at": "2026-07-19T02:00:02Z",
            "result_json": {"summary": "done"},
        },
    )
    low_action = low_bridge.build_task_action(
        {
            "step_id": "s2",
            "plan_step_id": "s2",
            "action_id": "a2",
            "session_id": "session-1",
            "plan_id": "plan-1",
            "hypothesis_id": "h1",
            "role_key": expert.role_key,
            "params": {},
        },
        low_option,
        _scope().to_dict(),
    )
    evidence = low_bridge.execute_task_action(low_action, user_id=7)
    assert evidence.event_type == "evidence"
    assert evidence.payload["run_id"] == "run-7"

    no_run_id_bridge = AgentTaskCenterBridge(
        capability_registry=low_registry,
        safety_gate=SafetyGate(low_registry),
        execution_runner=lambda draft, user_id, mode: {"status": "success"},
    )
    with pytest.raises(ValueError, match="run_id"):
        no_run_id_bridge.execute_task_action(low_action, user_id=7)


@pytest.mark.parametrize(
    ("source", "source_id", "reference_type", "reference_id"),
    [
        ("diagnosis_capability", "1", "tool", "1"),
        ("diagnosis_capability", "skill:40", "skill", "unmapped-skill"),
        ("platform_tool", "platform.read", "tool", "platform.read"),
    ],
)
def test_missing_execution_adapters_never_enter_task_center_runner(
    source,
    source_id,
    reference_type,
    reference_id,
):
    expert = SimpleNamespace(
        role_key="adapter-role",
        status="published",
        skill_refs=("unmapped-skill",),
        mcp_tool_refs=("jvm_dashboard",),
        tool_refs=("diagnosis_capability:1", "platform_tool:platform.read"),
        supported_scope_types=("service",),
        supports_scope=lambda scope_type: scope_type == "service",
    )
    service_scope = _scope()
    registry = CapabilityRegistry(
        scope_resolver=StaticScopeResolver(),
        authorization_checker=lambda scope, user_id: (True, ""),
        task_center_provider=lambda user_id: [{
            "source": "diagnosis_capability",
            "id": 1,
            "name": "diagnosis-without-adapter",
            "status": "active",
            "risk_level": "low",
            "source_revision_digest": REVISION_A,
        }],
        skill_provider=lambda user_id: [{
            "id": 40,
            "name": "unmapped-skill",
            "status": "published",
            "risk_level": "low",
        }],
        mcp_registration_provider=lambda user_id: [{
            "id": 50,
            "name": "service-mcp",
            "user_id": 7,
            "is_active": 1,
            "expires_at": (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat(),
            "scope_type": "service",
            "scope_json": service_scope.to_dict(),
            "allowed_tools_json": ["jvm_dashboard"],
            "connected": True,
            "tools": [{"name": "jvm_dashboard"}],
        }],
        platform_tool_provider=lambda user_id: [{
            "id": "platform.read",
            "name": "platform.read",
            "status": "available",
            "risk_level": "low",
        }],
        role_registry=SimpleNamespace(
            get_published=lambda role_key: expert if role_key == expert.role_key else None,
        ),
    )
    execution_calls = []
    bridge = AgentTaskCenterBridge(
        capability_registry=registry,
        safety_gate=SafetyGate(registry),
        execution_runner=lambda *args: execution_calls.append(args),
    )
    action = {
        "source": source,
        "source_id": source_id,
        "role_key": expert.role_key,
        "session_id": "session-adapter",
        "action_id": f"action-{source}",
        "params": {},
        "scope": service_scope.to_dict(),
        "target": service_scope.to_dict(),
    }

    event = bridge.execute_task_action(action, user_id=7)

    assert event.event_type == "need_action"
    assert event.payload["reason_code"] == "execution_adapter_missing"
    assert execution_calls == []


def test_agent_harness_sources_do_not_call_direct_agent_tool_gateway_execution_methods():
    guarded_files = [
        ROOT / "services" / "agent_harness" / "capability_registry.py",
        ROOT / "services" / "agent_harness" / "safety_gate.py",
        ROOT / "backend" / "agent" / "diagnosis_role_contracts.py",
        ROOT / "backend" / "agent" / "diagnosis_role_runtime.py",
    ]
    forbidden = (
        ".execute_tool(",
        "._execute_arthas_command(",
        "._start_profiler(",
        "._execute_capability(",
    )

    for path in guarded_files:
        source = path.read_text(encoding="utf-8")
        for marker in forbidden:
            assert marker not in source, f"{path} bypasses Task Center with {marker}"


CPU_ROLE_KEY = "cpu-performance-role"
CPU_CONFIRMATION_REASON = "CPU sampling consumes target resources and creates an artifact"


class _AuthoritativeOptionRegistry:
    def __init__(self, option):
        self.option = option
        self.role = SimpleNamespace(
            role_key=CPU_ROLE_KEY,
            status="published",
            supported_scope_types=("service",),
            supports_scope=lambda scope_type: scope_type == "service",
        )

    def get_role(self, role_key):
        return self.role if role_key == CPU_ROLE_KEY else None

    def find_candidate(self, source, source_id, scope, role, user_id):
        if source == self.option.source and str(source_id) == self.option.source_id:
            return self.option
        return None


def _cpu_option(capability, *, risk_level="low", source_id=None):
    return CapabilityOption(
        source="mcp_tool",
        source_id=source_id or f"registration-cpu:{capability}",
        name=capability,
        risk_level=risk_level,
        available=True,
        scope_allowed=True,
        role_key=CPU_ROLE_KEY,
        reference_type="mcp_tool",
        reference_id=capability,
        source_snapshot={
            "source": "mcp_tool",
            "source_id": source_id or f"registration-cpu:{capability}",
            "name": capability,
            "connection_id": "must-not-survive",
        },
        source_revision_digest=REVISION_A,
    )


def _cpu_action(option, **overrides):
    action = {
        "source": "mcp_tool",
        "source_id": option.source_id,
        "role_key": CPU_ROLE_KEY,
        "session_id": "session-cpu",
        "plan_id": "plan-cpu",
        "action_id": f"action-{option.reference_id}",
        "params": {},
    }
    action.update(overrides)
    return action


@pytest.mark.parametrize(
    "capability",
    ["jvm_dashboard", "thread_top", "thread_stack", "jvm_info"],
)
def test_cpu_safety_gate_allows_only_the_four_low_risk_auto_capabilities(capability):
    option = _cpu_option(capability, risk_level="low")

    decision = SafetyGate(_AuthoritativeOptionRegistry(option)).evaluate(
        _cpu_action(option),
        _scope(),
        user_id=7,
    )

    assert decision.status == "allow"
    assert decision.risk_level == "low"
    assert decision.confirmation == {}


def test_cpu_safety_gate_forces_profiler_to_medium_confirmation_when_upstream_is_low():
    option = _cpu_option("profiler_cpu", risk_level="low")

    decision = SafetyGate(_AuthoritativeOptionRegistry(option)).evaluate(
        _cpu_action(option),
        _scope(),
        user_id=7,
    )

    assert decision.status == "need_confirmation"
    assert decision.risk_level == "medium"
    assert decision.reason_code == "confirmation_required"
    assert decision.message == CPU_CONFIRMATION_REASON


def test_profiler_confirmation_precedes_missing_adapter_and_token_is_consumed_only_when_ready():
    option = _cpu_option("profiler_cpu", risk_level="low")
    preflight_state = {"ready": False}
    preflight_calls = []

    def preflight_runner(**kwargs):
        preflight_calls.append(kwargs["canonical_draft"])
        if preflight_state["ready"]:
            return {"can_run": True, "status": "ready"}
        return {
            "can_run": False,
            "status": "need_action",
            "reason_code": "execution_adapter_missing",
            "message": "Task 5 profiler adapter is not connected",
        }

    gate = SafetyGate(
        _AuthoritativeOptionRegistry(option),
        preflight_runner=preflight_runner,
        confirmation_store=InMemoryConfirmationStore(
            token_factory=iter(("profiler-token-1", "profiler-token-2")).__next__,
        ),
    )

    issued = gate.evaluate(_cpu_action(option), _scope(), user_id=7)

    assert issued.status == "need_confirmation"
    assert issued.reason_code == "confirmation_required"
    assert preflight_calls == []
    token = issued.confirmation["token"]

    blocked = gate.evaluate(
        _cpu_action(option, confirmation={"token": token}),
        _scope(),
        user_id=7,
    )

    assert blocked.status == "need_action"
    assert blocked.reason_code == "execution_adapter_missing"
    assert len(preflight_calls) == 1

    preflight_state["ready"] = True
    allowed = gate.evaluate(
        _cpu_action(option, confirmation={"token": token}),
        _scope(),
        user_id=7,
    )

    assert allowed.status == "allow"
    assert allowed.reason_code == "confirmed"
    assert len(preflight_calls) == 2


@pytest.mark.parametrize("capability", ["heapdump", "vmoption", "shell", "pod_restart"])
def test_cpu_safety_gate_unconditionally_denies_dangerous_capabilities(capability):
    option = _cpu_option(capability, risk_level="low")

    decision = SafetyGate(_AuthoritativeOptionRegistry(option)).evaluate(
        _cpu_action(option),
        _scope(),
        user_id=7,
    )

    assert decision.status == "deny"
    assert decision.reason_code == "cpu_capability_denied"
    assert decision.risk_level == "forbidden"


def test_canonical_mcp_draft_uses_authoritative_source_binding_without_connection_id():
    option = _cpu_option("jvm_dashboard")
    scope = DiagnosisScope(
        scope_type="service",
        cluster_name="prod",
        namespace="order",
        service_name="order-service",
        container_name="app",
    )
    action = _cpu_action(
        option,
        params={
            "refresh_count": 1,
            "connection_id": "client-forged",
            "nested": {"connection_id": "client-forged-nested"},
        },
    )

    decision = SafetyGate(_AuthoritativeOptionRegistry(option)).evaluate(
        action,
        scope,
        user_id=7,
    )

    assert decision.status == "allow"
    serialized = json.dumps(dict(decision.canonical_draft), ensure_ascii=False)
    assert "connection_id" not in serialized
    params = json.loads(decision.canonical_draft["params_json"])
    target = json.loads(decision.canonical_draft["target_json"])
    assert params["execution_source"] == "mcp_tool"
    assert params["source_id"] == "registration-cpu:jvm_dashboard"
    assert params["registration_id"] == "registration-cpu"
    assert params["tool_name"] == "jvm_dashboard"
    assert params["tool_params"] == {"refresh_count": 1, "nested": {}}
    assert params["source_snapshot"]["source_id"] == "registration-cpu:jvm_dashboard"
    assert params["source_snapshot"]["registration_id"] == "registration-cpu"
    assert params["source_snapshot"]["tool_name"] == "jvm_dashboard"
    assert target["container_name"] == "app"
    assert "container" not in target


@pytest.mark.parametrize("source_id", [":jvm_dashboard", "registration-cpu:", "registration-cpu"])
def test_canonical_mcp_draft_rejects_malformed_authoritative_source_id(source_id):
    option = _cpu_option("jvm_dashboard", source_id=source_id)

    decision = SafetyGate(_AuthoritativeOptionRegistry(option)).evaluate(
        _cpu_action(option),
        _scope(),
        user_id=7,
    )

    assert decision.status == "deny"
    assert decision.reason_code == "invalid_action"
