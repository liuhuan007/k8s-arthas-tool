from services.agent_harness.problem_analyzer import ProblemAnalyzer


def test_analyze_cpu_high_problem_with_explicit_service():
    result = ProblemAnalyzer().analyze(
        "order-service CPU 又高了，帮我定位",
        {"cluster_name": "prod", "namespace": "order"},
    )
    assert result["problem"]["service_key"]["service_name"] == "order-service"
    assert result["symptom"]["type"] == "cpu_high"
    assert result["intent"]["type"] == "root_cause_analysis"
    assert result["hypotheses"][0]["required_evidence"] == ["jvm.dashboard", "thread.top"]


def test_analyze_uses_context_service_when_message_has_no_service():
    result = ProblemAnalyzer().analyze(
        "接口响应慢，帮我看看",
        {"service_name": "payment-service", "cluster_name": "prod", "namespace": "pay"},
    )
    assert result["problem"]["service_key"]["service_name"] == "payment-service"
    assert result["symptom"]["type"] == "slow_request"


def test_analyze_unknown_symptom_stays_low_risk_snapshot_first():
    result = ProblemAnalyzer().analyze(
        "线上行为不太对",
        {"service_name": "user-service", "cluster_name": "prod", "namespace": "user"},
    )
    assert result["symptom"]["type"] == "unknown"
    assert result["hypotheses"][0]["title"] == "未知症状，需要先采集低风险快照"
