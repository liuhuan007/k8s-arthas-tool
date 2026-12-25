import pytest

from backend.agent.diagnosis_role_contracts import (
    AgentDelegationTask,
    DiagnosisRoleDefinition,
    DiagnosisRoleResult,
    RoleCollaborationEvent,
)
from backend.agent.diagnosis_role_router import DiagnosisRoleRouter


def _role(**overrides):
    values = {
        "role_key": "cpu-performance-role",
        "name": "CPU Performance Role",
        "description": "Analyze CPU pressure.",
        "domain": "cpu",
        "symptom_types": ("cpu_high",),
        "supported_scope_types": ("pod",),
        "prompt_files": ("diagnosis/roles/cpu.md",),
        "skill_refs": (),
        "mcp_tool_refs": (),
        "tool_refs": (),
        "routing_priority": 1,
        "collaboration_policy": {},
        "risk_policy": {},
        "input_schema": {"type": "object"},
        "output_schema": {"type": "object"},
        "version": "1.0.0",
        "status": "published",
    }
    values.update(overrides)
    return DiagnosisRoleDefinition(**values)


def test_definition_exposes_role_key_and_declarative_capabilities():
    role = _role(skill_refs=("profile",))

    assert role.to_dict()["role_key"] == "cpu-performance-role"
    assert role.capability_refs == {"skill": ("profile",), "mcp_tool": (), "tool": ()}


def test_definition_rejects_executable_schema_values():
    with pytest.raises(ValueError, match="declarative"):
        _role(input_schema={"handler": lambda: None})


def test_delegation_task_enforces_lifecycle_and_serializes_role_key():
    task = AgentDelegationTask(
        id="delegation-1",
        session_id="session-1",
        role_key="cpu-performance-role",
        input_payload={"problem": "cpu high"},
    )

    assert task.to_dict()["role_key"] == "cpu-performance-role"
    assert task.to_dict() == {
        "id": "delegation-1", "session_id": "session-1",
        "role_key": "cpu-performance-role", "status": "pending",
        "parent_task_id": None, "input_payload": {"problem": "cpu high"},
    }
    with pytest.raises(ValueError, match="unsupported"):
        AgentDelegationTask("id", "session", "role", status="unknown")
    with pytest.raises(ValueError, match="declarative"):
        AgentDelegationTask("id", "session", "role", input_payload={"call": lambda: None})


def test_result_sanitizes_model_output_and_failed_result_is_fail_closed():
    role = _role()
    result = DiagnosisRoleResult(
        role_key=role.role_key,
        role_version=role.version,
        observations=["safe observation"],
        hypotheses=[{"title": "CPU pressure"}],
    )

    assert result.to_dict()["role_key"] == role.role_key
    assert DiagnosisRoleResult.failed(role, "failure").status == "failed"


def test_collaboration_event_uses_role_key():
    event = RoleCollaborationEvent("role_start", "task", "session", "cpu-performance-role", "running")

    assert event.to_dict()["role_key"] == "cpu-performance-role"


class _Registry:
    def __init__(self, roles): self.roles = {role.role_key: role for role in roles}
    def list_published(self): return [role for role in self.roles.values() if role.status == "published"]
    def get_published(self, role_key):
        role = self.roles.get(role_key)
        return role if role and role.status == "published" else None


def test_router_orders_by_priority_then_role_key_and_prefers_orchestrator_for_unknown():
    orchestrator = _role(role_key="diagnosis-orchestrator-role", domain="orchestrator", routing_priority=1)
    alpha = _role(role_key="alpha-role", domain="alpha", routing_priority=5)
    beta = _role(role_key="beta-role", domain="beta", routing_priority=5)
    router = DiagnosisRoleRouter(_Registry([beta, orchestrator, alpha]))

    assert [role.role_key for role in router.route("unknown", {"scope_type": "pod"})] == ["diagnosis-orchestrator-role", "alpha-role", "beta-role"]


def test_router_matches_scope_symptom_keyword_and_capability_before_priority():
    cpu = _role(skill_refs=("profile",), routing_priority=1)
    memory = _role(role_key="memory-oom-role", domain="memory", symptom_types=("oom",), routing_priority=100)
    router = DiagnosisRoleRouter(_Registry([memory, cpu]))

    result = router.route("cpu hotspot", {"scope_type": "pod"}, symptom="cpu_high", capabilities=[{"source": "skill", "source_id": "profile"}])
    assert result[0].role_key == "cpu-performance-role"


def test_router_classifier_only_accepts_role_keys_and_fails_closed():
    alpha = _role(role_key="alpha-role", domain="alpha")
    beta = _role(role_key="beta-role", domain="beta")
    requests = []
    def classifier(request, candidates):
        requests.append(request)
        return {"roles": ["beta-role"]}
    router = DiagnosisRoleRouter(_Registry([alpha, beta]), classifier=classifier)

    assert [role.role_key for role in router.route("unknown", {"scope_type": "pod"})] == ["alpha-role", "beta-role"]
    assert set(requests[0].response_schema["properties"]) == {"role_keys"}


def test_router_excludes_draft_disabled_and_scope_mismatches():
    published = _role(role_key="published-role")
    draft = _role(role_key="draft-role", status="draft")
    disabled = _role(role_key="disabled-role", status="disabled")
    node_only = _role(role_key="node-role", supported_scope_types=("node",))
    assert [role.role_key for role in DiagnosisRoleRouter(_Registry([published, draft, disabled, node_only])).route("unknown", {"scope_type": "pod"})] == ["published-role"]


def test_router_accepts_valid_classifier_keys_and_package_exports_no_legacy_symbols():
    first = _role(role_key="first-role", domain="first")
    second = _role(role_key="second-role", domain="second")
    router = DiagnosisRoleRouter(_Registry([first, second]), classifier=lambda _request, _keys: {"role_keys": ["second-role", "second-role"]})
    assert [role.role_key for role in router.route("unknown", {"scope_type": "pod"})][:2] == ["second-role", "first-role"]
    import backend.agent as package
    assert not any(name.startswith("Expert") for name in package.__all__)
