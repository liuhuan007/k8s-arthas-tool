#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""角色 → 计划 的真实链路集成测试（C1 验收）。

用真实 DiagnosisRoleRegistry（13 个 published 角色）、真实 router、真实 builtin
role runtime 与真实 DiagnosisPlanner，仅把模型网关替换为确定性 stub。证明 C1
之前断裂的那一环已经接通：角色以自身词汇提出的 capability_requests 能绑定到
注册表选项并产出非空计划，而不是静默得到空计划。

刻意不使用 cpu_high 症状：cpu_high 走确定性固定序列，会绕过角色请求绑定路径，
从而测不到 C1。
"""
from __future__ import annotations

from backend.agent.diagnosis_role_contracts import DiagnosisRoleResult
from services.agent_harness.capability_registry import CapabilityOption
from services.agent_harness.agent_coordinator import AgentCoordinator
from services.agent_harness.contracts import ContextBundle
from services.agent_harness.diagnosis_planner import DiagnosisPlanner


ROLE_OUTPUT = {
    "hypotheses": [
        {"hypothesis_id": "h1", "title": "Downstream latency", "confidence": 70,
         "required_evidence": ["trace"]},
    ],
    "observations": ["p95 latency elevated"],
    "inferences": ["latency likely concentrates in one dependency"],
    "capability_requests": [
        {
            "source": "mcp_tool",
            "source_id": "jvm_dashboard",
            "params": {"refresh_count": 1},
            "evidence_expectation": "jvm_overview",
        },
        {
            "source": "mcp_tool",
            "source_id": "thread_top",
            "params": {"count": 10},
            "evidence_expectation": "top_cpu_threads",
        },
    ],
    "unresolved_items": [],
    "confidence": 70,
}


class _StubGateway:
    def __init__(self):
        self.calls = 0

    def __call__(self, request):
        self.calls += 1
        return dict(ROLE_OUTPUT)


def _context(symptom="application_slow"):
    return ContextBundle(
        session_id="session-c1",
        user_id=7,
        scope={
            "scope_type": "service",
            "cluster_name": "prod",
            "namespace": "orders",
            "service_name": "orders-service",
        },
        runtime_target={"status": "resolved", "pod_name": "orders-1"},
        scope_key="service:prod:orders:orders-service",
        problem="接口响应变慢，怀疑某个依赖拖慢",
        scene="diagnosis",
        problem_analysis={
            "symptom": {"type": symptom},
            "hypotheses": [
                {"hypothesis_id": "h1", "title": "Downstream latency", "confidence": 70,
                 "required_evidence": ["trace"]},
            ],
        },
    )


def _option(reference_id, role_key):
    return CapabilityOption(
        source="mcp_tool",
        source_id=f"registration-1:{reference_id}",
        name=reference_id,
        role_key=role_key,
        reference_type="mcp_tool",
        reference_id=reference_id,
        risk_level="low",
        available=True,
        parameters_schema={
            "type": "object",
            "properties": {
                "refresh_count": {"type": "integer"},
                "count": {"type": "integer"},
            },
            "additionalProperties": False,
        },
        evidence_expectation=["jvm_overview"],
        source_snapshot={"name": reference_id},
        source_revision_digest="a" * 64,
    )


def test_role_capability_requests_bind_through_the_real_chain():
    gateway = _StubGateway()
    coordinator = AgentCoordinator(
        model_gateway=gateway,
        runtime_name="builtin",
        session_store=None,
        database=None,
    )
    context = _context()

    tasks = coordinator.coordinate(context, selected_role_key="cpu-performance-role")
    assert tasks, "router should delegate to the selected role"

    results = coordinator.run(context, tasks)
    assert gateway.calls >= 1, "builtin role runtime must consult the model gateway"
    completed = [r for r in results if r.status == "completed"]
    assert completed, f"role run should complete, got {[r.status for r in results]}"

    role_key = completed[0].role_key
    options = [_option("jvm_dashboard", role_key), _option("thread_top", role_key)]
    plan = DiagnosisPlanner().build_plan(context, list(results), options)

    assert len(plan.steps) == 2, (
        f"C1 regression: role requests did not bind, plan metadata={plan.metadata}"
    )
    assert {step.source_id for step in plan.steps} == {
        "registration-1:jvm_dashboard",
        "registration-1:thread_top",
    }
    assert all(step.execution_source == "mcp_tool" for step in plan.steps)
    assert "unbound_capability_requests" not in plan.metadata


def test_unoffered_capability_is_reported_through_the_real_chain():
    gateway = _StubGateway()
    coordinator = AgentCoordinator(
        model_gateway=gateway,
        runtime_name="builtin",
        session_store=None,
        database=None,
    )
    context = _context()

    tasks = coordinator.coordinate(context, selected_role_key="cpu-performance-role")
    results = coordinator.run(context, tasks)

    plan = DiagnosisPlanner().build_plan(context, list(results), [])

    assert plan.steps == ()
    unbound = [dict(item) for item in plan.metadata["unbound_capability_requests"]]
    assert {item["source_id"] for item in unbound} == {"jvm_dashboard", "thread_top"}
    assert all(item["reason"] == "capability_not_offered_to_role" for item in unbound)


def _role_result(role_key, requests):
    return DiagnosisRoleResult(
        role_key=role_key,
        role_version="1.0.0",
        hypotheses=[{"hypothesis_id": "h1", "title": "Runtime health"}],
        capability_requests=requests,
    )


def test_duplicate_bare_capability_reference_is_blocked_as_ambiguous():
    context = _context()
    role_key = "cpu-performance-role"
    result = _role_result(role_key, [{
        "source": "mcp_tool",
        "source_id": "jvm_dashboard",
        "params": {"refresh_count": 1},
    }])
    options = [
        _option("jvm_dashboard", role_key),
        CapabilityOption(
            source="mcp_tool",
            source_id="registration-2:jvm_dashboard",
            name="jvm_dashboard",
            role_key=role_key,
            reference_type="mcp_tool",
            reference_id="jvm_dashboard",
            parameters_schema=_option("jvm_dashboard", role_key).parameters_schema,
        ),
    ]

    plan = DiagnosisPlanner().build_plan(context, [result], options)

    assert plan.steps == ()
    assert plan.metadata["unbound_capability_requests"] == ({
        "role_key": role_key,
        "source": "mcp_tool",
        "source_id": "jvm_dashboard",
        "reason": "ambiguous_capability_reference",
    },)


def test_unavailable_candidate_keeps_its_authoritative_reason():
    context = _context()
    role_key = "cpu-performance-role"
    result = _role_result(role_key, [
        {"source": "mcp_tool", "source_id": "jvm_dashboard", "params": {"refresh_count": 1}},
        {"source": "mcp_tool", "source_id": "thread_top", "params": {"count": 10}},
    ])
    unavailable = CapabilityOption(
        source="mcp_tool",
        source_id="registration-1:jvm_dashboard",
        name="jvm_dashboard",
        role_key=role_key,
        reference_type="mcp_tool",
        reference_id="jvm_dashboard",
        available=False,
        unavailable_reason={"code": "target_unresolved", "message": "target unavailable"},
        parameters_schema=_option("jvm_dashboard", role_key).parameters_schema,
    )

    plan = DiagnosisPlanner().build_plan(
        context,
        [result],
        [unavailable, _option("thread_top", role_key)],
    )

    assert [step.source_id for step in plan.steps] == ["registration-1:thread_top"]
    assert plan.metadata["unbound_capability_requests"] == ({
        "role_key": role_key,
        "source": "mcp_tool",
        "source_id": "jvm_dashboard",
        "reason": "target_unresolved",
    },)


def test_cpu_plan_blocks_duplicate_reference_instead_of_selecting_first():
    context = _context("cpu_high")
    role_key = "cpu-performance-role"
    options = [
        _option(reference, role_key)
        for reference in ("jvm_dashboard", "thread_top", "thread_stack", "jvm_info", "profiler_cpu")
    ]
    duplicate = CapabilityOption(
        source="mcp_tool",
        source_id="registration-2:jvm_dashboard",
        name="jvm_dashboard",
        role_key=role_key,
        reference_type="mcp_tool",
        reference_id="jvm_dashboard",
        parameters_schema=options[0].parameters_schema,
    )
    options.append(duplicate)

    plan = DiagnosisPlanner().build_plan(context, [], options)

    blocked = next(step for step in plan.steps if step.plan_step_id == "cpu.jvm_overview")
    assert blocked.execution_state == "blocked"
    assert blocked.blocking_reason_code == "ambiguous_capability_reference"
    assert {"capability_id": "jvm_dashboard", "reason_code": "ambiguous_capability_reference"} in plan.metadata["need_actions"]


def test_cpu_plan_preserves_unavailable_capability_reason():
    context = _context("cpu_high")
    role_key = "cpu-performance-role"
    options = [
        _option(reference, role_key)
        for reference in ("thread_top", "thread_stack", "jvm_info", "profiler_cpu")
    ]
    options.append(CapabilityOption(
        source="mcp_tool",
        source_id="registration-1:jvm_dashboard",
        name="jvm_dashboard",
        role_key=role_key,
        reference_type="mcp_tool",
        reference_id="jvm_dashboard",
        available=False,
        unavailable_reason={"code": "target_unresolved", "message": "target unavailable"},
        parameters_schema=_option("jvm_dashboard", role_key).parameters_schema,
    ))

    plan = DiagnosisPlanner().build_plan(context, [], options)

    blocked = next(step for step in plan.steps if step.plan_step_id == "cpu.jvm_overview")
    assert blocked.execution_state == "blocked"
    assert blocked.blocking_reason_code == "target_unresolved"
    assert {"capability_id": "jvm_dashboard", "reason_code": "target_unresolved"} in plan.metadata["need_actions"]
