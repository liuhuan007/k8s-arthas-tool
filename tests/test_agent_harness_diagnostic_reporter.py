from services.agent_harness.diagnostic_reporter import DeterministicDiagnosisReporter
from services.agent_harness.problem_analyzer import ProblemAnalyzer


def test_cpu_high_report_contains_usable_arthas_steps():
    analysis = ProblemAnalyzer().analyze(
        "order-service CPU 又高了，帮我定位",
        {"service_name": "order-service", "cluster_name": "prod", "namespace": "order"},
    )
    content = DeterministicDiagnosisReporter().build_content(
        analysis,
        reason="未配置 AI 模型，已使用本地规则生成诊断建议。",
    )
    assert "智能诊断结果" in content
    assert "order-service" in content
    assert "CPU 飙高" in content
    assert "dashboard" in content
    assert "thread -n 5" in content


def test_unknown_report_starts_with_low_risk_snapshot():
    analysis = ProblemAnalyzer().analyze(
        "线上行为不太对",
        {"service_name": "user-service", "cluster_name": "prod", "namespace": "user"},
    )
    content = DeterministicDiagnosisReporter().build_content(analysis)
    assert "低风险快照" in content
    assert "dashboard" in content
    assert "pod.metrics" in content
