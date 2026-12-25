import json
import re

import pytest

from backend.agent.diagnosis_role_contracts import DiagnosisRoleResult
from services.agent_harness.capability_registry import CapabilityOption
from services.agent_harness.contracts import ContextBundle, DiagnosisPlan, PlanStep
from services.agent_harness.diagnosis_planner import DiagnosisPlanner


def _context():
    return ContextBundle(
        session_id="session-1",
        user_id=7,
        scope={"scope_type": "service", "cluster_name": "prod", "namespace": "orders", "service_name": "orders-service"},
        runtime_target={"status": "resolved", "pod_name": "orders-1"},
        scope_key="service:prod:orders:orders-service",
        problem="CPU is high",
        scene="diagnosis",
        problem_analysis={
            "hypotheses": [
                {"hypothesis_id": "h1", "title": "CPU pressure", "confidence": 90, "required_evidence": ["snapshot"]},
                {"hypothesis_id": "h2", "title": "Latency amplification", "confidence": 50, "required_evidence": ["trace"]},
            ]
        },
    )


def _cpu_high_context():
    return ContextBundle(
        session_id="cpu-session",
        user_id=7,
        scope={"scope_type": "service", "cluster_name": "prod", "namespace": "orders", "service_name": "orders-service"},
        runtime_target={"status": "resolved", "pod_name": "orders-1"},
        scope_key="service:prod:orders:orders-service",
        problem="CPU is high",
        scene="diagnosis",
        problem_analysis={
            "symptom": {"type": "cpu_high"},
            "hypotheses": [
                {
                    "hypothesis_id": "business_thread_hotspot",
                    "title": "CPU hotspot",
                    "confidence": 90,
                }
            ],
        },
    )


def _option(source_id, *, source="tool_package", risk="low", schema=None, name=None, role_key="cpu-role"):
    return CapabilityOption(
        source=source,
        source_id=source_id,
        name=name or source_id,
        role_key=role_key,
        risk_level=risk,
        available=True,
        parameters_schema=schema or {"type": "object", "properties": {"top_n": {"type": "integer"}}, "additionalProperties": False},
        evidence_expectation=["snapshot"],
        source_snapshot={"name": name or source_id},
        source_revision_digest="a" * 64,
    )


def _result(requests, *, role_key="cpu-role", status="completed"):
    return DiagnosisRoleResult(
        role_key=role_key,
        role_version="1.0.0",
        status=status,
        hypotheses=[{"title": "CPU pressure", "confidence": 90, "required_evidence": ["snapshot"]}],
        capability_requests=requests,
        confidence=90,
        model_metadata={"api_key": "must-not-be-used"},
    )


def _untrusted_result(requests):
    result = _result([])
    object.__setattr__(result, "capability_requests", requests)
    return result


def _cpu_option(reference_id, *, registration_id="registration-1", risk="low", available=True, scope_allowed=True, role_key="cpu-performance-role"):
    return CapabilityOption(
        source="mcp_tool",
        source_id=f"{registration_id}:{reference_id}",
        name=reference_id,
        role_key=role_key,
        reference_type="mcp_tool",
        reference_id=reference_id,
        risk_level=risk,
        available=available,
        scope_allowed=scope_allowed,
        parameters_schema={
            "type": "object",
            "properties": {
                "connection_id": {"type": "string"},
                "refresh_count": {"type": "integer"},
                "count": {"type": "integer"},
                "duration": {"type": "integer"},
                "event": {"type": "string"},
            },
            "required": ["connection_id"],
            "additionalProperties": False,
        },
        evidence_expectation=["untrusted"],
        source_snapshot={"name": reference_id},
        source_revision_digest="a" * 64,
    )


def test_plan_uses_authoritative_option_and_exposes_no_executable_fields():
    request = {"source": "tool_package", "source_id": "12", "params": {"top_n": 10}, "evidence_expectation": "spoofed"}
    plan = DiagnosisPlanner().build_plan(_context(), [_result([request])], [_option("12", risk="high")])

    step = plan.steps[0]
    assert step.execution_source == "tool_package"
    assert step.source_id == "12"
    assert step.risk_level == "high"
    assert step.requires_confirmation is True
    assert step.evidence_expectation == ("snapshot",)
    assert all(not hasattr(step, field) for field in ("command", "script", "shell", "task_definition_draft", "executor", "tool_result"))
    serialized = json.dumps(plan.to_dict())
    assert "must-not-be-used" not in serialized
    assert "spoofed" not in serialized


def test_plan_binds_role_namespace_qualified_reference_to_authoritative_source():
    option = _option("12", name="jvm.gc_snapshot")
    request = {"source": "tool", "source_id": "tool_package:12", "params": {"top_n": 1}}

    plan = DiagnosisPlanner().build_plan(_context(), [_result([request])], [option])

    assert "unbound_capability_requests" not in plan.metadata
    assert len(plan.steps) == 1
    assert plan.steps[0].execution_source == "tool_package"
    assert plan.steps[0].source_id == "12"


def test_plan_ignores_unknown_cross_source_unavailable_and_duplicate_requests():
    requests = [
        {"source": "tool_package", "source_id": "12", "params": {"top_n": 10}, "evidence_expectation": "snapshot"},
        {"source": "tool_package", "source_id": "12", "params": {"top_n": 10}, "evidence_expectation": "snapshot"},
        {"source": "diagnosis_capability", "source_id": "12", "params": {}, "evidence_expectation": "wrong source"},
        {"source": "tool_package", "source_id": "unknown", "params": {}, "evidence_expectation": "unknown"},
    ]
    plan = DiagnosisPlanner().build_plan(_context(), [_result(requests)], [_option("12")])

    assert len(plan.steps) == 1
    assert plan.steps[0].action_id.startswith("act-")


def test_plan_rejects_free_command_keys_and_schema_violations():
    with pytest.raises(ValueError, match="command"):
        DiagnosisPlanner().build_plan(
            _context(),
            [_untrusted_result([{"source": "tool_package", "source_id": "12", "params": {"command": "rm -rf /"}, "evidence_expectation": "x"}])],
            [_option("12")],
        )

    with pytest.raises(ValueError, match="unexpected"):
        DiagnosisPlanner().build_plan(
            _context(),
            [_result([{"source": "tool_package", "source_id": "12", "params": {"unexpected": 1}, "evidence_expectation": "x"}])],
            [_option("12")],
        )


def test_plan_enforces_bounds_and_deterministic_action_identity():
    requests = [
        {"source": "tool_package", "source_id": "12", "params": {"top_n": 10}, "evidence_expectation": "x"},
        {"source": "tool_package", "source_id": "13", "params": {"top_n": 10}, "evidence_expectation": "x"},
    ]
    first = DiagnosisPlanner(max_steps=1).build_plan(_context(), [_result(requests)], [_option("12"), _option("13")])
    second = DiagnosisPlanner(max_steps=1).build_plan(_context(), [_result(requests)], [_option("12"), _option("13")])

    assert len(first.steps) == 1
    assert first.steps[0].action_id == second.steps[0].action_id
    assert first.steps[0].timeout_seconds <= 900


def test_cpu_high_plan_uses_fixed_mcp_sequence_and_authoritative_sources():
    capabilities = [
        _cpu_option("profiler_cpu", registration_id="registration-5", risk="medium"),
        _cpu_option("jvm_info", registration_id="registration-4"),
        _cpu_option("thread_stack", registration_id="registration-3"),
        _cpu_option("thread_top", registration_id="registration-2"),
        _cpu_option("jvm_dashboard", registration_id="registration-1"),
        _option("fallback", source="tool_package", role_key="cpu-performance-role"),
        _cpu_option("thread_top", registration_id="other-role", role_key="other-role"),
    ]

    plan = DiagnosisPlanner().build_plan(_cpu_high_context(), [], capabilities)

    assert [step.plan_step_id for step in plan.steps] == [
        "cpu.jvm_overview",
        "cpu.thread_top",
        "cpu.thread_stack",
        "cpu.jvm_info",
        "cpu.profiler",
    ]
    assert [step.source_id for step in plan.steps] == [
        "registration-1:jvm_dashboard",
        "registration-2:thread_top",
        "registration-3:thread_stack",
        "registration-4:jvm_info",
        "registration-5:profiler_cpu",
    ]
    assert [step.execution_source for step in plan.steps] == ["mcp_tool"] * 5
    assert [step.evidence_expectation for step in plan.steps] == [
        ("jvm_overview",),
        ("top_cpu_threads",),
        ("thread_stacks",),
        ("gc_summary",),
        ("cpu_profile",),
    ]
    assert [step.params for step in plan.steps] == [
        {"refresh_count": 1},
        {"count": 10},
        {"count": 10},
        {},
        {"duration": 30, "event": "cpu"},
    ]
    assert [(step.risk_level, step.requires_confirmation) for step in plan.steps] == [
        ("low", False),
        ("low", False),
        ("low", False),
        ("low", False),
        ("medium", True),
    ]
    assert [(step.execution_state, step.blocking_reason_code) for step in plan.steps] == [
        ("ready", ""),
        ("ready", ""),
        ("ready", ""),
        ("ready", ""),
        ("ready", ""),
    ]
    assert "connection_id" not in json.dumps(plan.to_dict())
    assert plan.to_dict()["metadata"]["need_actions"] == []


def test_cpu_high_plan_records_missing_and_risk_conflicted_mcp_capabilities_without_fallbacks():
    plan = DiagnosisPlanner().build_plan(
        _cpu_high_context(),
        [],
        [
            _cpu_option("jvm_dashboard"),
            _cpu_option("thread_top", scope_allowed=False),
            _cpu_option("thread_stack"),
            _cpu_option("jvm_info", risk="medium"),
            _cpu_option("profiler_cpu", risk="forbidden"),
        ],
    )

    assert [step.plan_step_id for step in plan.steps] == [
        "cpu.jvm_overview",
        "cpu.thread_top",
        "cpu.thread_stack",
        "cpu.jvm_info",
        "cpu.profiler",
    ]
    assert [step.source_id for step in plan.steps] == [
        "registration-1:jvm_dashboard",
        "registration-1:thread_top",
        "registration-1:thread_stack",
        "registration-1:jvm_info",
        "registration-1:profiler_cpu",
    ]
    assert [(step.risk_level, step.requires_confirmation) for step in plan.steps] == [
        ("low", False),
        ("low", False),
        ("low", False),
        ("low", False),
        ("medium", True),
    ]
    assert [(step.execution_state, step.blocking_reason_code) for step in plan.steps] == [
        ("ready", ""),
        ("blocked", "scope_not_supported"),
        ("ready", ""),
        ("blocked", "risk_policy_conflict"),
        ("blocked", "capability_forbidden"),
    ]
    assert all("availability" not in step.display and "reason_code" not in step.display for step in plan.steps)
    assert plan.to_dict()["metadata"]["need_actions"] == [
        {"capability_id": "thread_top", "reason_code": "scope_not_supported"},
        {"capability_id": "jvm_info", "reason_code": "risk_policy_conflict"},
        {"capability_id": "profiler_cpu", "reason_code": "capability_forbidden"},
    ]


def test_plan_step_execution_state_round_trips_without_display_inference():
    step = PlanStep(
        action_id="action-blocked",
        plan_step_id="cpu.thread_top",
        hypothesis_id="hypothesis-cpu",
        role_key="cpu-performance-role",
        execution_source="mcp_tool",
        source_id="registration-2:thread_top",
        execution_state="blocked",
        blocking_reason_code="capability_unavailable",
        display={"availability": "available", "reason_code": "misleading"},
    )

    restored = PlanStep.from_dict(step.to_dict())

    assert restored.execution_state == "blocked"
    assert restored.blocking_reason_code == "capability_unavailable"
    assert restored.display == {"availability": "available", "reason_code": "misleading"}


def _rich_parameter_schema():
    return {
        "type": "object",
        "properties": {
            "count": {"type": "integer", "minimum": 2, "maximum": 5},
            "strict_count": {
                "type": "integer",
                "minimum": 0,
                "exclusiveMinimum": True,
                "maximum": 10,
                "exclusiveMaximum": True,
            },
            "ratio": {
                "type": "number",
                "exclusiveMinimum": 0.0,
                "exclusiveMaximum": 1.0,
                "multipleOf": 0.25,
            },
            "name": {
                "type": "string",
                "minLength": 3,
                "maxLength": 5,
                "pattern": "^[a-z]+$",
            },
            "items": {
                "type": "array",
                "items": {"type": "string", "enum": ["cpu", "mem"]},
                "minItems": 1,
                "maxItems": 2,
                "uniqueItems": True,
            },
            "mode": {"enum": ["safe", "fast"]},
            "constant": {"const": "fixed"},
            "nested": {
                "type": "object",
                "properties": {
                    "enabled": {"type": "boolean"},
                    "tags": {"type": "array", "items": {"type": "integer"}},
                },
                "required": ["enabled"],
                "additionalProperties": False,
            },
        },
        "required": [
            "count",
            "strict_count",
            "ratio",
            "name",
            "items",
            "mode",
            "constant",
            "nested",
        ],
        "additionalProperties": False,
    }


def _rich_params():
    return {
        "count": 3,
        "strict_count": 1,
        "ratio": 0.5,
        "name": "cpu",
        "items": ["cpu", "mem"],
        "mode": "safe",
        "constant": "fixed",
        "nested": {"enabled": True, "tags": [1, 2]},
    }


def test_plan_validates_recursive_schema_constraints_with_precise_paths():
    schema = _rich_parameter_schema()
    valid = {"source": "tool_package", "source_id": "rich", "params": _rich_params(), "evidence_expectation": "snapshot"}
    plan = DiagnosisPlanner().build_plan(_context(), [_result([valid])], [_option("rich", schema=schema)])
    assert plan.steps[0].params["nested"]["tags"] == (1, 2)

    invalid_cases = [
        ({**_rich_params(), "count": 1}, "params.count"),
        ({**_rich_params(), "count": 6}, "params.count"),
        ({**_rich_params(), "strict_count": 0}, "params.strict_count"),
        ({**_rich_params(), "strict_count": 10}, "params.strict_count"),
        ({**_rich_params(), "ratio": 0.3}, "params.ratio"),
        ({**_rich_params(), "name": "ab"}, "params.name"),
        ({**_rich_params(), "name": "abcdef"}, "params.name"),
        ({**_rich_params(), "name": "CPU"}, "params.name"),
        ({**_rich_params(), "items": []}, "params.items"),
        ({**_rich_params(), "items": ["cpu", "mem", "cpu"]}, "params.items"),
        ({**_rich_params(), "items": ["cpu", "cpu"]}, "params.items"),
        ({**_rich_params(), "items": ["disk"]}, "params.items[0]"),
        ({**_rich_params(), "mode": "turbo"}, "params.mode"),
        ({**_rich_params(), "constant": "other"}, "params.constant"),
        ({**_rich_params(), "nested": {}}, "params.nested.enabled"),
        ({**_rich_params(), "nested": {"enabled": True, "extra": 1}}, "params.nested.extra"),
        ({**_rich_params(), "nested": {"enabled": True, "tags": [1, "bad"]}}, "params.nested.tags[1]"),
        ({**_rich_params(), "extra": True}, "params.extra"),
    ]
    for params, path in invalid_cases:
        request = {"source": "tool_package", "source_id": "rich", "params": params, "evidence_expectation": "snapshot"}
        with pytest.raises(ValueError, match=re.escape(path)):
            DiagnosisPlanner().build_plan(_context(), [_result([request])], [_option("rich", schema=schema)])


def test_plan_validates_schema_for_additional_properties_recursively():
    schema = {
        "type": "object",
        "properties": {
            "labels": {
                "type": "object",
                "additionalProperties": {"type": "string"},
            }
        },
        "required": ["labels"],
        "additionalProperties": False,
    }
    request = {
        "source": "tool_package",
        "source_id": "labels",
        "params": {"labels": {"region": "cn"}},
        "evidence_expectation": "snapshot",
    }
    plan = DiagnosisPlanner().build_plan(_context(), [_result([request])], [_option("labels", schema=schema)])
    assert plan.steps[0].params["labels"] == {"region": "cn"}

    invalid = dict(request)
    invalid["params"] = {"labels": {"region": 1}}
    with pytest.raises(ValueError, match=r"params\.labels\.region"):
        DiagnosisPlanner().build_plan(_context(), [_result([invalid])], [_option("labels", schema=schema)])


def test_plan_contract_rejects_nested_unsafe_persisted_fields_without_sanitizing():
    plan = DiagnosisPlanner().build_plan(
        _context(),
        [_result([{"source": "tool_package", "source_id": "12", "params": {"top_n": 10}, "evidence_expectation": "snapshot"}])],
        [_option("12")],
    ).to_dict()
    unsafe_payloads = [
        {"params": {"nested": {"command": "rm -rf /"}}},
        {"display": {"nested": {"result": {"executor": "live"}}}},
        {"metadata": {"secret": "credential"}},
    ]
    for update in unsafe_payloads:
        payload = json.loads(json.dumps(plan))
        if "metadata" in update:
            payload["metadata"].update(update["metadata"])
        elif "display" in update:
            payload["steps"][0]["display"].update(update["display"])
        else:
            payload["steps"][0]["params"].update(update["params"])
        with pytest.raises(ValueError, match="unsafe"):
            DiagnosisPlan.from_dict(payload)

    with pytest.raises(ValueError, match="unsafe|unsupported"):
        PlanStep(
            action_id="act-live",
            plan_step_id="step-live",
            hypothesis_id="h1",
            role_key="cpu-role",
            execution_source="tool_package",
            source_id="12",
            params={"live_value": object()},
        )


@pytest.mark.parametrize(
    "unsafe_key",
    [
        "shell_command",
        "shell-command",
        "shell.command",
        "shell command",
        "shellCommand",
        "ShellCommand",
        "taskDefinitionDraft",
        "apiKey",
        "accessToken",
    ],
)
def test_plan_contract_rejects_all_security_key_aliases(unsafe_key):
    plan = DiagnosisPlanner().build_plan(
        _context(),
        [_result([{"source": "tool_package", "source_id": "12", "params": {"top_n": 10}}])],
        [_option("12")],
    ).to_dict()
    plan["steps"][0]["params"] = {unsafe_key: "untrusted"}

    with pytest.raises(ValueError, match="unsafe"):
        DiagnosisPlan.from_dict(plan)


# ── C1 能力契约绑定回归 ────────────────────────────────────────────────────────
# 角色以自身词汇（skill / mcp_tool / tool）声明能力，注册表以网关 source 与带注册
# 前缀的 source_id 提供能力。以下测试锁定二者绑定契约：任何一条退化回「静默丢弃、
# 空计划且无说明」都必须失败。params 刻意不含 connection_id 等被禁止的声明键。


def _request(source, source_id, params=None):
    return {
        "source": source,
        "source_id": source_id,
        "params": params if params is not None else {"count": 10},
        "evidence_expectation": "snapshot",
    }


def _bind_option(source, reference_id, role_key, registration_id="registration-1"):
    return CapabilityOption(
        source=source,
        source_id=(
            f"{registration_id}:{reference_id}" if source == "mcp_tool" else reference_id
        ),
        name=reference_id,
        role_key=role_key,
        reference_type={"mcp_tool": "mcp_tool", "diagnosis_capability": "skill"}.get(source, "tool"),
        reference_id=reference_id,
        risk_level="low",
        available=True,
        parameters_schema={
            "type": "object",
            "properties": {"count": {"type": "integer"}},
            "additionalProperties": False,
        },
        evidence_expectation=["snapshot"],
        source_snapshot={"name": reference_id},
        source_revision_digest="a" * 64,
    )


def test_role_mcp_tool_vocabulary_binds_via_reference_id():
    plan = DiagnosisPlanner().build_plan(
        _context(),
        [_result([_request("mcp_tool", "jvm_dashboard")])],
        [_bind_option("mcp_tool", "jvm_dashboard", "cpu-role")],
    )

    assert len(plan.steps) == 1
    step = plan.steps[0]
    assert step.execution_source == "mcp_tool"
    assert step.source_id == "registration-1:jvm_dashboard"
    assert "unbound_capability_requests" not in plan.metadata


def test_role_skill_vocabulary_binds_to_diagnosis_capability():
    plan = DiagnosisPlanner().build_plan(
        _context(),
        [_result([_request("skill", "cpu-hotspot-analysis")])],
        [_bind_option("diagnosis_capability", "cpu-hotspot-analysis", "cpu-role")],
    )

    assert len(plan.steps) == 1
    assert plan.steps[0].execution_source == "diagnosis_capability"
    assert "unbound_capability_requests" not in plan.metadata


def test_role_tool_vocabulary_binds_to_platform_tool():
    plan = DiagnosisPlanner().build_plan(
        _context(),
        [_result([_request("tool", "jvm.gc_snapshot")], role_key="gc-role")],
        [_bind_option("platform_tool", "jvm.gc_snapshot", "gc-role")],
    )

    assert len(plan.steps) == 1
    assert plan.steps[0].execution_source == "platform_tool"


def test_gateway_native_exact_reference_still_binds():
    option = _option("tool_package:pkg-1", source="tool_package", role_key="cpu-role")
    plan = DiagnosisPlanner().build_plan(
        _context(),
        [_result([_request("tool_package", "tool_package:pkg-1", {"top_n": 3})])],
        [option],
    )

    assert len(plan.steps) == 1


def test_unoffered_capability_is_reported_not_silently_dropped():
    plan = DiagnosisPlanner().build_plan(
        _context(), [_result([_request("mcp_tool", "jvm_dashboard")])], []
    )

    assert plan.steps == ()
    # DiagnosisPlan freezes metadata: lists become tuples, dicts mappingproxies.
    unbound = [dict(item) for item in plan.metadata["unbound_capability_requests"]]
    assert unbound == [
        {
            "role_key": "cpu-role",
            "source": "mcp_tool",
            "source_id": "jvm_dashboard",
            "reason": "capability_not_offered_to_role",
        }
    ]


def test_unknown_source_namespace_is_reported_with_reason():
    plan = DiagnosisPlanner().build_plan(
        _context(),
        [_result([_request("shell", "noop")])],
        [_bind_option("mcp_tool", "jvm_dashboard", "cpu-role")],
    )

    assert plan.steps == ()
    assert plan.metadata["unbound_capability_requests"][0]["reason"] == "unknown_source_namespace"


def test_reference_offered_under_another_namespace_names_the_actual_sources():
    plan = DiagnosisPlanner().build_plan(
        _context(),
        [_result([_request("skill", "jvm_dashboard")])],
        [_bind_option("mcp_tool", "jvm_dashboard", "cpu-role")],
    )

    assert plan.steps == ()
    reason = plan.metadata["unbound_capability_requests"][0]["reason"]
    assert reason == "source_namespace_mismatch:mcp_tool"
