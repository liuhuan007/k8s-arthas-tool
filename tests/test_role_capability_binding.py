from __future__ import annotations

import json

from backend.agent.diagnosis_role_contracts import DiagnosisRoleResult
from backend.agent.diagnosis_role_registry import (
    DEFAULT_AGENT_CONFIG_ROOT,
    DEFAULT_DIAGNOSIS_ROLE_CONFIG_ROOT,
    DiagnosisRoleRegistry,
)
from services.agent_harness.capability_registry import CapabilityRegistry
from services.agent_harness.contracts import ContextBundle, DiagnosisScope
from services.agent_harness.diagnosis_planner import DiagnosisPlanner


USER_ID = 7
REVISION_DIGEST = "a" * 64
ROLE_CAPABILITIES = {
    "application-performance-role": {
        "skill": ("application-latency-analysis",),
        "mcp_tool": ("trace_method", "watch_method", "profiler_cpu"),
        "tool": (),
    },
    "cpu-performance-role": {
        "skill": ("cpu-hotspot-analysis",),
        "mcp_tool": (
            "jvm_dashboard",
            "thread_top",
            "thread_stack",
            "jvm_info",
            "profiler_cpu",
        ),
        "tool": (),
    },
    "diagnosis-orchestrator-role": {
        "skill": (),
        "mcp_tool": (),
        "tool": (),
    },
    "gc-role": {
        "skill": ("gc-log-analysis",),
        "mcp_tool": (),
        "tool": ("jvm.gc_snapshot", "jvm.runtime_snapshot", "artifact.gc_log"),
    },
    "inspection-role": {
        "skill": ("routine-inspection-analysis",),
        "mcp_tool": (),
        "tool": ("inspection.snapshot",),
    },
    "jvm-diagnosis-role": {
        "skill": ("jvm-runtime-diagnosis",),
        "mcp_tool": ("jvm_info", "jvm_dashboard", "memory_info"),
        "tool": (
            "jvm.runtime_snapshot",
            "jvm.thread_snapshot",
            "jvm.classloader_snapshot",
        ),
    },
    "k8s-workload-role": {
        "skill": ("workload-health-analysis",),
        "mcp_tool": ("pod_status", "pod_metrics"),
        "tool": (
            "workload.status_snapshot",
            "workload.event_snapshot",
            "workload.resource_snapshot",
        ),
    },
    "knowledge-memory-role": {
        "skill": ("knowledge-candidate-analysis",),
        "mcp_tool": (),
        "tool": (),
    },
    "log-analysis-role": {
        "skill": ("log-pattern-analysis",),
        "mcp_tool": (),
        "tool": ("log.snapshot", "workload.event_snapshot"),
    },
    "memory-oom-role": {
        "skill": ("memory-leak-analysis",),
        "mcp_tool": ("memory_info", "jvm_info", "jvm_dashboard"),
        "tool": (
            "jvm.memory_snapshot",
            "profiler.allocation_profile",
            "workload.memory_snapshot",
        ),
    },
    "report-correlation-role": {
        "skill": ("report-correlation-analysis",),
        "mcp_tool": (),
        "tool": (),
    },
    "system-resource-role": {
        "skill": ("system-resource-analysis",),
        "mcp_tool": (),
        "tool": (
            "system.cpu_snapshot",
            "system.memory_snapshot",
            "system.disk_snapshot",
            "system.network_snapshot",
        ),
    },
    "thread-concurrency-role": {
        "skill": ("thread-concurrency-analysis",),
        "mcp_tool": ("deadlock_detect", "thread_stack", "thread_dump"),
        "tool": ("jvm.thread_snapshot", "profiler.lock_profile"),
    },
}


class StaticScopeResolver:
    def resolve(self, scope: DiagnosisScope, user_id: int) -> DiagnosisScope:
        resolved = DiagnosisScope.from_dict(scope.to_dict())
        if resolved.scope_type in {"service", "workload", "pod"}:
            resolved.runtime_target = {"status": "resolved"}
        return resolved


def _role_registry() -> DiagnosisRoleRegistry:
    registry = DiagnosisRoleRegistry(prompt_root=DEFAULT_AGENT_CONFIG_ROOT)
    registry.load_directory(DEFAULT_DIAGNOSIS_ROLE_CONFIG_ROOT)
    return registry


def _catalog_rows():
    skill_refs = sorted({
        reference
        for capabilities in ROLE_CAPABILITIES.values()
        for reference in capabilities["skill"]
    })
    tool_refs = sorted({
        reference
        for capabilities in ROLE_CAPABILITIES.values()
        for reference in capabilities["tool"]
    })
    mcp_refs = sorted({
        reference
        for capabilities in ROLE_CAPABILITIES.values()
        for reference in capabilities["mcp_tool"]
    })
    skills = [
        {
            "id": str(index),
            "capability_id": str(index),
            "name": reference,
            "status": "published",
            "source_revision_digest": REVISION_DIGEST,
            "evidence_expectation": ["arthas_output"],
            "parameters_schema": {"type": "object", "additionalProperties": False},
        }
        for index, reference in enumerate(skill_refs, 1)
    ]
    tools = [
        {
            "id": str(index),
            "source": "tool_package",
            "name": reference,
            "status": "active",
            "source_revision_digest": REVISION_DIGEST,
            "evidence_expectation": ["task_run"],
            "parameters_schema": {"type": "object", "additionalProperties": False},
        }
        for index, reference in enumerate(tool_refs, 1)
    ]
    service_scope = {
        "scope_type": "service",
        "cluster_name": "cluster-cn",
        "namespace": "namespace-cn",
        "service_name": "service-cn",
    }
    mcp_registration = {
        "id": "registration-contract",
        "user_id": USER_ID,
        "is_active": True,
        "connected": True,
        "expires_at": "2999-01-01T00:00:00+00:00",
        "scope_type": "service",
        "scope_json": service_scope,
        "allowed_tools_json": json.dumps(mcp_refs),
        "tools": [
            {
                "name": reference,
                "inputSchema": {"type": "object", "additionalProperties": False},
                "source_revision_digest": REVISION_DIGEST,
            }
            for reference in mcp_refs
        ],
    }
    return skills, tools, [mcp_registration]


def _registry() -> CapabilityRegistry:
    skills, tools, registrations = _catalog_rows()
    return CapabilityRegistry(
        role_registry=_role_registry(),
        scope_resolver=StaticScopeResolver(),
        authorization_checker=lambda scope, user_id: True,
        task_center_provider=lambda **_: tools,
        skill_provider=lambda **_: skills,
        mcp_registration_provider=lambda **_: registrations,
        platform_tool_provider=lambda **_: [],
    )


def _scope(role) -> DiagnosisScope:
    if "service" in role.supported_scope_types:
        return DiagnosisScope(
            scope_type="service",
            cluster_name="cluster-cn",
            namespace="namespace-cn",
            service_name="service-cn",
        )
    return DiagnosisScope(
        scope_type="node",
        cluster_name="cluster-cn",
        node_name="node-cn",
    )


def _requests(capabilities: dict[str, tuple[str, ...]]) -> list[dict[str, str]]:
    return [
        {"source": source, "source_id": reference, "params": {}}
        for source in ("skill", "mcp_tool", "tool")
        for reference in capabilities[source]
    ]


def test_every_published_role_declaration_binds_to_an_available_candidate():
    registry = _registry()
    published = registry._role_registry.list_published()
    assert {role.role_key for role in published} == set(ROLE_CAPABILITIES)

    for role in published:
        expected = ROLE_CAPABILITIES[role.role_key]
        assert tuple(role.skill_refs) == expected["skill"]
        assert tuple(role.mcp_tool_refs) == expected["mcp_tool"]
        assert tuple(role.tool_refs) == expected["tool"]
        candidates = registry.list_candidates(_scope(role), role, USER_ID)
        for source in ("skill", "mcp_tool", "tool"):
            for reference in expected[source]:
                matches = [
                    option
                    for option in candidates
                    if option.reference_type == source
                    and option.reference_id == reference
                ]
                assert len(matches) == 1, (
                    role.role_key,
                    source,
                    reference,
                    [option.to_dict() for option in matches],
                )
                assert matches[0].available, (
                    role.role_key,
                    source,
                    reference,
                    matches[0].unavailable_reason,
                )


def test_every_published_role_declaration_binds_through_the_planner():
    registry = _registry()
    planner = DiagnosisPlanner(max_steps=100)
    for role_key, capabilities in ROLE_CAPABILITIES.items():
        requests = _requests(capabilities)
        if not requests:
            continue
        role = registry.get_role(role_key)
        assert role is not None
        scope = _scope(role)
        context = ContextBundle(
            session_id=f"session-{role_key}",
            user_id=USER_ID,
            scope=scope.to_dict(),
            runtime_target={"status": "resolved"},
            scope_key=scope.stable_key(),
            problem="Check runtime health",
            problem_analysis={"symptom": {"type": "latency"}},
        )
        result = DiagnosisRoleResult(
            role_key=role.role_key,
            role_version=role.version,
            hypotheses=[{"hypothesis_id": "h1", "title": "Runtime health"}],
            capability_requests=requests,
        )
        plan = planner.build_plan(
            context,
            [result],
            registry.list_available(scope, role, USER_ID),
        )

        assert "unbound_capability_requests" not in plan.metadata, (
            role_key,
            plan.metadata,
        )
        assert sorted(step.display["name"] for step in plan.steps) == sorted(
            request["source_id"] for request in requests
        ), (role_key, plan.to_dict())


def test_missing_role_capability_reports_a_precise_unbound_reason():
    registry = _registry()
    role = registry.get_role("cpu-performance-role")
    assert role is not None
    scope = _scope(role)
    context = ContextBundle(
        session_id="session-missing-capability",
        user_id=USER_ID,
        scope=scope.to_dict(),
        runtime_target={"status": "resolved"},
        scope_key=scope.stable_key(),
        problem="Check runtime health",
        problem_analysis={"symptom": {"type": "latency"}},
    )
    result = DiagnosisRoleResult(
        role_key=role.role_key,
        role_version=role.version,
        hypotheses=[{"hypothesis_id": "h1", "title": "Runtime health"}],
        capability_requests=[
            {
                "source": "mcp_tool",
                "source_id": "not_a_registered_capability",
                "params": {},
            }
        ],
    )

    plan = DiagnosisPlanner().build_plan(
        context,
        [result],
        registry.list_available(scope, role, USER_ID),
    )

    assert plan.metadata["unbound_capability_requests"] == ({
        "role_key": role.role_key,
        "source": "mcp_tool",
        "source_id": "not_a_registered_capability",
        "reason": "capability_not_offered_to_role",
    },)
