import json

from api.agent import _iter_fallback_diagnosis_events
from services.agent_harness.diagnostic_reporter import DeterministicDiagnosisReporter
from services.agent_harness.problem_analyzer import ProblemAnalyzer


def _sse_payloads(chunks):
    payloads = []
    for chunk in chunks:
        for line in chunk.splitlines():
            if line.startswith("data: "):
                payloads.append(json.loads(line[len("data: "):]))
    return payloads


def test_fallback_stream_emits_analysis_content_and_done():
    session = {"messages": []}
    analysis = ProblemAnalyzer().analyze(
        "order-service CPU 又高了",
        {"service_name": "order-service", "cluster_name": "prod", "namespace": "order"},
    )
    content = DeterministicDiagnosisReporter().build_content(analysis, reason="无 AI 配置")

    events = _sse_payloads(_iter_fallback_diagnosis_events(session, analysis, content))

    assert [event["type"] for event in events] == ["analysis", "content", "done"]
    assert events[0]["payload"]["symptom"]["type"] == "cpu_high"
    assert "thread -n 5" in events[1]["content"]
    assert session["messages"][0]["role"] == "assistant"
    assert "智能诊断结果" in session["messages"][0]["content"]


def test_fallback_stream_preserves_anomaly_events_first():
    session = {"messages": []}
    analysis = ProblemAnalyzer().analyze("接口响应慢", {"service_name": "pay-service"})
    content = DeterministicDiagnosisReporter().build_content(analysis)

    events = _sse_payloads(_iter_fallback_diagnosis_events(
        session,
        analysis,
        content,
        anomaly_events=[{"id": 1, "severity": "high"}],
    ))

    assert events[0]["type"] == "anomaly_events"
    assert events[1]["type"] == "analysis"
