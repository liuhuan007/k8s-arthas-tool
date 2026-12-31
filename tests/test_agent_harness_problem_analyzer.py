from services.agent_harness.contracts import DiagnosisScope
from services.agent_harness.problem_analyzer import ProblemAnalyzer


def test_analyze_cpu_high_problem_with_explicit_service():
    result = ProblemAnalyzer().analyze(
        "order-service CPU is high",
        {"cluster_name": "prod", "namespace": "order"},
    )

    assert result["problem"]["service_key"]["service_name"] == "order-service"
    assert result["problem"]["scope"]["scope_type"] == "service"
    assert result["symptom"]["type"] == "cpu_high"
    assert result["intent"]["type"] == "root_cause_analysis"
    assert [hypothesis["hypothesis_id"] for hypothesis in result["hypotheses"]] == [
        "business_thread_hotspot",
        "lock_spin_or_contention",
        "gc_cpu_pressure",
        "traffic_or_queue_growth",
    ]
    assert result["required_evidence"] == [
        "jvm_overview",
        "top_cpu_threads",
        "thread_stacks",
        "gc_summary",
        "cpu_profile",
    ]


def test_analyze_uses_context_service_when_message_has_no_service():
    result = ProblemAnalyzer().analyze(
        "the request is slow",
        {"service_name": "payment-service", "cluster_name": "prod", "namespace": "pay"},
    )

    assert result["problem"]["service_key"]["service_name"] == "payment-service"
    assert result["symptom"]["type"] == "application_slow"


def test_analyze_unknown_symptom_stays_low_risk_snapshot_first():
    result = ProblemAnalyzer().analyze(
        "production behavior is unusual",
        {"service_name": "user-service", "cluster_name": "prod", "namespace": "user"},
    )

    assert result["symptom"]["type"] == "unknown"
    assert result["hypotheses"][0]["required_evidence"] == ["jvm.dashboard", "pod.metrics"]


def test_analyze_node_scope_does_not_require_service_context():
    result = ProblemAnalyzer().analyze(
        "node-a system load and disk pressure are high",
        scope=DiagnosisScope(scope_type="node", cluster_name="prod", node_name="node-a"),
    )

    assert result["problem"]["scope"]["scope_type"] == "node"
    assert result["symptom"]["type"] == "node_resource"
    assert "service_name" not in result["missing_context"]


def test_analyze_cluster_inspection_scope():
    result = ProblemAnalyzer().analyze(
        "inspect cluster health and Kubernetes errors",
        scope=DiagnosisScope(scope_type="cluster", cluster_name="prod"),
    )

    assert result["symptom"]["type"] == "inspection"
    assert result["missing_context"] == []


def test_analyze_logs_and_pod_symptoms():
    pod_scope = DiagnosisScope(
        scope_type="pod",
        cluster_name="prod",
        namespace="order",
        pod_name="order-api-7f8d9",
    )

    logs = ProblemAnalyzer().analyze("application logs show repeated errors", scope=pod_scope)
    pod = ProblemAnalyzer().analyze("pod is CrashLoopBackOff", scope=pod_scope)

    assert logs["symptom"]["type"] == "log_error"
    assert pod["symptom"]["type"] == "workload_unhealthy"


def test_workbench_scenario_prompts_match_pod_symptoms():
    import re
    from pathlib import Path

    source = (Path(__file__).resolve().parents[1] / "static/js/components/agent-chat.js").read_text("utf-8")
    prompts = re.findall(r"id:'([a-z]+)', label:.*?prompt:'([^']+)'", source)
    scope = DiagnosisScope(scope_type="pod", cluster_name="qa", namespace="orders", pod_name="api-1")
    analyzer = ProblemAnalyzer()
    assert {key: analyzer.analyze(prompt, scope=scope)["symptom"]["type"] for key, prompt in prompts} == {
        "cpu": "cpu_high", "memory": "memory_oom", "gc": "gc_pressure",
        "threads": "thread_deadlock", "latency": "application_slow",
    }
