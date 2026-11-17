import re
from pathlib import Path


SOURCE = Path("api/agent.py").read_text(encoding="utf-8")
API_SPEC = Path("docs/specs/07-api-design.md").read_text(encoding="utf-8")


def test_phase0_agent_session_routes_exist():
    assert "'/api/agent/sessions'" in SOURCE
    assert "'/api/agent/sessions/<session_id>/analyze'" in SOURCE
    assert "'/api/agent/sessions/<session_id>/events'" in SOURCE


def test_phase0_routes_use_problem_analyzer_session_store_and_scope_resolver():
    assert "ProblemAnalyzer" in SOURCE
    assert "get_agent_session_store" in SOURCE
    assert "ScopeResolver" in SOURCE
    assert "AgentEvent" in SOURCE


def test_phase0_agent_api_has_no_sql_schema_changes():
    forbidden = ["CREATE TABLE", "ALTER TABLE", "DROP TABLE", "service_memory_items"]
    upper_source = SOURCE.upper()
    for token in forbidden[:3]:
        assert token not in upper_source
    assert "service_memory_items" not in SOURCE


def test_send_message_emits_analysis_before_llm_stream():
    assert "ProblemAnalyzer().analyze" in SOURCE
    assert "'type': 'analysis'" in SOURCE or '"type": "analysis"' in SOURCE


def test_send_message_has_deterministic_fallback_when_ai_unavailable():
    assert "DeterministicDiagnosisReporter" in SOURCE
    assert "_fallback_diagnosis_response" in SOURCE
    assert "_iter_fallback_diagnosis_events" in SOURCE
    assert "deterministic_fallback" in SOURCE


def test_agent_api_has_no_memory_session_store_path():
    assert re.search(r"(?m)^_sessions\s*[:=]", SOURCE) is None
    assert re.search(r"(?m)^_sessions_lock\s*=", SOURCE) is None
    assert "with _sessions_lock" not in SOURCE
    assert "_get_or_create_session" not in SOURCE
    assert "session['messages']" not in SOURCE


def test_send_message_persists_message_events_and_rebuilds_bounded_context():
    assert 'AgentEvent("message"' in SOURCE
    assert '"role": "user"' in SOURCE
    assert '"role": "assistant"' in SOURCE
    assert '"role": "system"' in SOURCE
    assert "list_recent_events" in SOURCE


def test_event_stream_supports_after_sequence_resume():
    assert "after_sequence" in SOURCE


def test_task8_api_wires_coordinator_and_capabilities_to_one_default_role_registry():
    assert "get_default_diagnosis_role_registry" in SOURCE
    assert "def _agent_planning_service" in SOURCE
    assert "role_registry=get_default_diagnosis_role_registry()" in SOURCE
    assert "capability_registry_factory=get_default_capability_registry" in SOURCE


def test_agent_routes_share_the_service_aware_runtime_scope_resolver():
    assert "def _agent_scope_resolver" in SOURCE
    assert "k8s_resolver=_resolve_agent_runtime_scope_target" in SOURCE
    assert "context_assembler_factory=ContextAssembler" in SOURCE
    assert "scope_resolver=_agent_scope_resolver()" in SOURCE
    assert SOURCE.count("_agent_scope_resolver().resolve(") >= 3


def test_agent_sse_event_names_match_runtime_contract():
    assert "| `need_confirmation` |" in API_SPEC
    assert "| `tool_start` |" in API_SPEC
    assert "| `need_confirm` |" not in API_SPEC
    assert "| `run_status` |" not in API_SPEC
