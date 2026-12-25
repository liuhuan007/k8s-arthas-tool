import json
from copy import deepcopy

import pytest

from services.agent_harness.context_assembler import ContextAssembler
from services.agent_harness.contracts import DiagnosisScope


def _scope(service_name="orders-service"):
    return DiagnosisScope(
        scope_type="service",
        cluster_name="prod",
        namespace="orders",
        service_name=service_name,
        runtime_target={"status": "unresolved"},
    )


class _Resolver:
    def __init__(self):
        self.calls = []

    def resolve(self, scope, user_id):
        self.calls.append((scope.stable_key(), user_id))
        refreshed = DiagnosisScope.from_dict(scope.to_dict())
        refreshed.runtime_target = {
            "status": "resolved",
            "pod_name": "orders-7f8d9",
            "connection_id": "private-connection-id",
        }
        return refreshed


class _Analyzer:
    def analyze(self, problem, scope=None, context=None):
        return {
            "symptom": {"type": "cpu_high", "confidence": 90},
            "hypotheses": [{"hypothesis_id": "h1", "title": "CPU pressure", "confidence": 80}],
            "problem": {"raw_text": problem, "scope": scope.to_dict()},
        }


class _RecordingAnalyzer(_Analyzer):
    def __init__(self):
        self.problems = []

    def analyze(self, problem, scope=None, context=None):
        self.problems.append(problem)
        return super().analyze(problem, scope=scope, context=context)


class _Store:
    def __init__(self, session):
        self.session = session
        self.events = []

    def get_session(self, session_id, user_id=None):
        if session_id != self.session["id"] or user_id != self.session["user_id"]:
            return {}
        return deepcopy(self.session)

    def list_recent_events(self, session_id, user_id=None, limit=20, event_type=None):
        if session_id != self.session["id"] or user_id != self.session["user_id"]:
            return []
        events = self.events[-limit:]
        if event_type:
            events = [event for event in events if event.get("type") == event_type]
        return deepcopy(events)


def test_assemble_refreshes_runtime_preserves_stable_scope_and_sanitizes_history():
    scope = _scope()
    resolver = _Resolver()
    store = _Store({"id": "session-1", "user_id": 7, "scope": scope.to_dict(), "status": "active"})
    store.events = [
        {"type": "message", "sequence_no": 1, "status": "completed", "payload": {"role": "user", "content": "CPU is high"}},
        {"type": "tool_start", "sequence_no": 2, "status": "completed", "payload": {"command": "rm -rf /", "token": "secret"}},
        {"type": "analysis", "sequence_no": 3, "status": "corrupt", "payload": {"corrupt": True, "status": "corrupt_payload"}, "payload_corrupt": True},
    ]

    context = ContextAssembler(
        scope_resolver=resolver,
        problem_analyzer=_Analyzer(),
        session_store=store,
        max_event_summaries=3,
    ).assemble(scope, "CPU is high", user_id=7, session_id="session-1")

    assert context.session_id == "session-1"
    assert context.user_id == 7
    assert context.scope_key == scope.stable_key()
    assert context.scope["runtime_target"] == {}
    assert context.runtime_target["status"] == "resolved"
    assert resolver.calls == [(scope.stable_key(), 7)]
    assert context.event_summaries[-1]["status"] == "corrupt_payload"
    assert "command" not in str(context.to_dict()).lower()
    assert "token" not in str(context.to_dict()).lower()
    assert "private-connection-id" not in str(context.to_dict())


def test_assemble_rejects_wrong_owner_and_stable_scope_replacement():
    scope = _scope()
    store = _Store({"id": "session-1", "user_id": 7, "scope": scope.to_dict(), "status": "active"})
    assembler = ContextAssembler(
        scope_resolver=_Resolver(),
        problem_analyzer=_Analyzer(),
        session_store=store,
    )

    with pytest.raises(PermissionError):
        assembler.assemble(scope, "CPU is high", user_id=8, session_id="session-1")

    with pytest.raises(ValueError, match="stable scope"):
        assembler.assemble(_scope("other-service"), "CPU is high", user_id=7, session_id="session-1")


def test_context_bundle_is_defensive_against_input_and_output_mutation():
    scope = _scope()
    resolver = _Resolver()
    analyzer = _RecordingAnalyzer()
    assembler = ContextAssembler(scope_resolver=resolver, problem_analyzer=analyzer)
    source_problem = {"message": "CPU is high"}
    context = assembler.assemble(scope, source_problem, user_id=7)

    scope.runtime_target["status"] = "changed"
    source_problem["message"] = "changed"
    output = context.to_dict()
    output["scope"]["service_name"] = "changed"
    output["runtime_target"]["status"] = "changed"

    assert context.scope["service_name"] == "orders-service"
    assert context.runtime_target["status"] == "resolved"
    assert context.problem == "CPU is high"
    with pytest.raises(TypeError):
        context.scope["service_name"] = "changed"


def test_problem_is_sanitized_before_analysis_context_and_expert_payloads():
    scope = _scope()
    analyzer = _RecordingAnalyzer()
    problem = (
        "订单服务 CPU 持续升高，延迟增加。 "
        "token=top-secret password: hunter2 api_key=sk-live cookie=session-cookie "
        "token top-secret password hunter2 apiKey sk-live accessToken session-token "
        "-----BEGIN PRIVATE KEY----- private-value -----END PRIVATE KEY----- "
        "```bash\nkubectl exec -n orders pod/orders-1 -- sh -c 'rm -rf /'\n``` "
        "shell: rm -rf / inline `arthas trace demo.Service run` and SELECT * FROM users"
    )

    context = ContextAssembler(
        scope_resolver=_Resolver(),
        problem_analyzer=analyzer,
    ).assemble(scope, problem, user_id=7)

    serialized = json.dumps(context.to_dict(), ensure_ascii=False).lower()
    assert "cpu" in context.problem.lower()
    assert "延迟增加" in context.problem
    assert analyzer.problems == [context.problem]
    assert context.problem == context.problem.strip()
    for forbidden in (
        "top-secret",
        "hunter2",
        "sk-live",
        "session-cookie",
        "session-token",
        "private-value",
        "kubectl",
        "arthas trace",
        "shell:",
        "rm -rf /",
        "select * from",
    ):
        assert forbidden not in serialized


def test_historical_hypothesis_and_analysis_text_is_sanitized_recursively():
    scope = _scope()
    store = _Store({"id": "session-1", "user_id": 7, "scope": scope.to_dict(), "status": "active"})
    store.events = [
        {
            "type": "analysis",
            "sequence_no": 1,
            "status": "completed",
            "payload": {
                "analysis": "password historical-secret",
                "hypotheses": [
                    {
                        "hypothesis_id": "h1",
                        "title": "token historical-title; kubectl get pods",
                        "confidence": 90,
                    }
                ],
            },
        }
    ]

    class _HistoricalAnalyzer(_Analyzer):
        def analyze(self, problem, scope=None, context=None):
            result = super().analyze(problem, scope=scope, context=context)
            result["analysis"] = "password current-secret"
            result["hypotheses"][0]["title"] = "apiKey current-key; arthas trace demo.Service"
            return result

    context = ContextAssembler(
        scope_resolver=_Resolver(),
        problem_analyzer=_HistoricalAnalyzer(),
        session_store=store,
    ).assemble(scope, "CPU is high", user_id=7, session_id="session-1")

    serialized = json.dumps(context.to_dict(), ensure_ascii=False).lower()
    for forbidden in (
        "historical-secret",
        "historical-title",
        "current-secret",
        "current-key",
        "kubectl get pods",
        "arthas trace",
    ):
        assert forbidden not in serialized
    assert "cpu_high" in serialized
