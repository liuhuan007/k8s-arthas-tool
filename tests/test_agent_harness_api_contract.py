from pathlib import Path


SOURCE = Path("api/agent.py").read_text(encoding="utf-8")


def test_phase0_agent_session_routes_exist():
    assert "'/api/agent/sessions'" in SOURCE
    assert "'/api/agent/sessions/<session_id>/analyze'" in SOURCE
    assert "'/api/agent/sessions/<session_id>/events'" in SOURCE


def test_phase0_routes_use_problem_analyzer_and_session_store():
    assert "ProblemAnalyzer" in SOURCE
    assert "get_agent_session_store" in SOURCE
    assert "AgentEvent" in SOURCE


def test_phase0_agent_api_has_no_sql_schema_changes():
    forbidden = ["CREATE TABLE", "ALTER TABLE", "DROP TABLE", "service_memory_items"]
    upper_source = SOURCE.upper()
    for token in forbidden[:3]:
        assert token not in upper_source
    assert "service_memory_items" not in SOURCE


def test_send_message_emits_analysis_before_llm_stream():
    assert "analysis = ProblemAnalyzer().analyze" in SOURCE
    assert "'type': 'analysis'" in SOURCE or '"type": "analysis"' in SOURCE


def test_send_message_has_deterministic_fallback_when_ai_unavailable():
    assert "DeterministicDiagnosisReporter" in SOURCE
    assert "_fallback_diagnosis_response" in SOURCE
    assert "_iter_fallback_diagnosis_events" in SOURCE
    assert "deterministic_fallback" in SOURCE
    assert "未配置 AI 模型" in SOURCE
