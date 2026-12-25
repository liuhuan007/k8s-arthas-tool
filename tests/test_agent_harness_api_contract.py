import re
from pathlib import Path


SOURCE = Path("api/agent.py").read_text(encoding="utf-8")
RUNTIME_SOURCE = Path("services/agent_harness/agent_runtime.py").read_text(encoding="utf-8")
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
    assert "from services.agent_harness import agent_runtime" in SOURCE
    assert "def _agent_planning_service" in SOURCE
    assert "agent_runtime.build_agent_planning_service" in SOURCE
    assert "preflight_runner=_agent_task_preflight_runner" in SOURCE
    assert "execution_runner=_agent_task_execution_runner" in SOURCE
    assert "role_registry=get_default_diagnosis_role_registry()" in RUNTIME_SOURCE
    assert "capability_registry_factory=get_default_capability_registry" in RUNTIME_SOURCE
    assert "coordinator_factory=build_agent_coordinator" in RUNTIME_SOURCE
    assert "planner_factory=DiagnosisPlanner" in RUNTIME_SOURCE


def test_agent_routes_share_the_service_aware_runtime_scope_resolver():
    assert "def _agent_scope_resolver" in SOURCE
    assert "agent_runtime.build_agent_scope_resolver(db)" in SOURCE
    assert "agent_runtime.resolve_runtime_scope_target(scope, user_id)" in SOURCE
    assert "k8s_resolver=resolve_runtime_scope_target" in RUNTIME_SOURCE
    assert "context_assembler_factory=ContextAssembler" in RUNTIME_SOURCE
    assert "scope_resolver=_agent_scope_resolver()" in SOURCE
    assert SOURCE.count("_agent_scope_resolver().resolve(") >= 3


def test_shared_runtime_reuses_safety_gate_and_real_task_center_runners(tmp_path):
    from types import SimpleNamespace

    from services.agent_harness import agent_runtime

    store = SimpleNamespace(_db=SimpleNamespace(path=tmp_path / "agent.db"))
    resolver = agent_runtime.build_agent_scope_resolver()
    planning = agent_runtime.build_agent_planning_service(store, scope_resolver=resolver)
    executor = agent_runtime.build_agent_action_executor(store, scope_resolver=resolver)

    assert planning._scope_resolver is resolver
    assert callable(resolver._k8s_resolver)
    assert executor._scope_resolver is resolver
    assert executor._registry is executor._bridge._capability_registry
    assert executor._safety_gate is executor._bridge._safety_gate
    assert callable(executor._bridge._preflight_runner)
    assert callable(executor._bridge._execution_runner)


def test_shared_runtime_preserves_complete_task_draft_mapping(monkeypatch):
    from api import task_center
    from services.agent_harness import agent_runtime

    captured = {}
    monkeypatch.setattr(
        task_center,
        "_build_task_definition_payload",
        lambda payload, user_id: (captured.update(payload=payload, user_id=user_id) or payload, None),
    )
    draft = {
        "name": "采集 JVM 指标",
        "target_json": '{"cluster_name":"prod","namespace":"mall"}',
        "target": {"pod_name": "order-1"},
        "params_json": '{"template_id":"tpl-1","source_snapshot":{"revision":"r1"}}',
        "tool_params": {"duration": 10},
        "source_revision_digest": "sha256:abc",
        "timeout_seconds": 30,
    }

    task = agent_runtime.build_task_center_task_from_agent_draft(draft, user_id=7)

    assert captured["user_id"] == 7
    assert task["execution_mode"] == "pod"
    assert task["target"] == {
        "cluster_name": "prod", "namespace": "mall", "pod_name": "order-1",
    }
    assert task["template_id"] == "tpl-1"
    assert task["source_snapshot"] == {"revision": "r1"}
    assert task["source_revision_digest"] == "sha256:abc"
    assert task["tool_params"] == {"duration": 10}
    assert task["timeout_seconds"] == 30


def test_agent_sse_event_names_match_runtime_contract():
    assert "| `need_confirmation` |" in API_SPEC
    assert "| `tool_start` |" in API_SPEC
    assert "| `need_confirm` |" not in API_SPEC
    assert "| `run_status` |" not in API_SPEC
