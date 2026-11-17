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


def test_evidence_report_turns_supported_cpu_hypothesis_into_optimization_advice():
    sections = DeterministicDiagnosisReporter().build_evidence_sections(
        {
            "facts": [{"text": "CPU snapshot", "evidence_ids": ["ev-1"]}],
            "inferences": [
                {
                    "text": "Business hotspot is supported",
                    "hypothesis_id": "business_thread_hotspot",
                    "confidence": 90,
                    "evidence_ids": ["ev-1"],
                }
            ],
            "unresolved_items": [],
        },
        {"scope_key": "service:prod/order/order-service"},
    )

    assert any("热点业务方法" in item for item in sections["recommendations"])


def test_evidence_report_does_not_recommend_optimization_for_contradicted_hypothesis():
    sections = DeterministicDiagnosisReporter().build_evidence_sections(
        {
            "facts": [],
            "inferences": [
                {
                    "text": "Business hotspot is contradicted",
                    "hypothesis_id": "business_thread_hotspot",
                    "confidence": 0,
                    "evidence_ids": ["ev-2"],
                    "contradicting_evidence_ids": ["ev-2"],
                }
            ],
            "unresolved_items": [],
        }
    )

    assert not any("热点业务方法" in item for item in sections["recommendations"])
