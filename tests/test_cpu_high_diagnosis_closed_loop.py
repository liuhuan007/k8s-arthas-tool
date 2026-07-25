import pytest

from backend.agent.diagnosis_role_registry import create_default_diagnosis_role_registry
from services.agent_harness.contracts import DiagnosisScope
from services.agent_harness.problem_analyzer import ProblemAnalyzer


CPU_HIGH_HYPOTHESES = [
    "business_thread_hotspot",
    "lock_spin_or_contention",
    "gc_cpu_pressure",
    "traffic_or_queue_growth",
]
CPU_HIGH_REQUIRED_EVIDENCE = [
    "jvm_overview",
    "top_cpu_threads",
    "thread_stacks",
    "gc_summary",
    "cpu_profile",
]


@pytest.mark.parametrize(
    "scope",
    [
        DiagnosisScope(
            scope_type="service",
            cluster_name="prod",
            namespace="orders",
            service_name="orders-service",
        ),
        DiagnosisScope(
            scope_type="pod",
            cluster_name="prod",
            namespace="orders",
            pod_name="orders-service-6d4f7b8d9c-abcde",
        ),
    ],
)
def test_cpu_high_problem_produces_structured_closed_loop_contract(scope):
    result = ProblemAnalyzer().analyze(
        "orders-service CPU 持续超过 80%，定位热点线程和方法",
        scope=scope,
    )

    assert isinstance(result, dict)
    assert result["symptom"]["type"] == "cpu_high"
    assert [hypothesis["hypothesis_id"] for hypothesis in result["hypotheses"]] == CPU_HIGH_HYPOTHESES
    assert result["required_evidence"] == CPU_HIGH_REQUIRED_EVIDENCE


def test_cpu_performance_role_requires_evidence_first_and_profiler_confirmation():
    role = create_default_diagnosis_role_registry().get_published("cpu-performance-role")
    prompt = dict(create_default_diagnosis_role_registry().read_prompt_files(role))["diagnosis/roles/cpu-performance.md"]

    assert role.domain == "cpu_performance"
    assert role.tool_refs == (
        "jvm_dashboard",
        "thread_top",
        "thread_stack",
        "jvm_info",
        "profiler_cpu",
    )
    assert role.status == "published"
    assert role.risk_policy["direct_execution"] == "forbidden"
    assert role.risk_policy["requires_safety_gate"] is True
    assert "证据优先" in prompt
    assert all(hypothesis_id in prompt for hypothesis_id in CPU_HIGH_HYPOTHESES)
    assert "Profiler" in prompt
    assert "确认" in prompt
    assert "不得直接执行" in prompt
