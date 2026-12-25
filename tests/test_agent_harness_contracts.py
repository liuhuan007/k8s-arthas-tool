import json

import pytest

from services.agent_harness.contracts import (
    AgentEvent,
    DiagnosisIntent,
    DiagnosisPlan,
    DiagnosisStep,
    Hypothesis,
    ProblemStatement,
    PlanStep,
    ServiceKey,
    Symptom,
    event_to_sse_payload,
)


def test_service_key_has_stable_id():
    key = ServiceKey(service_name="order-service", cluster_name="prod", namespace="order")
    assert key.stable_id == "prod/order/order-service"


def test_analysis_event_payload_is_sanitized_recursively_before_public_boundaries():
    event = AgentEvent(
        "analysis",
        {
            "hypotheses": [
                {
                    "title": "token=secret-token; kubectl get pods",
                    "nested": {"shellCommand": "rm -rf /"},
                }
            ],
            "observations": ["Arthas shell: jstack 1"],
            "inferences": ["password=hunter2"],
            "unresolved": {"sqlQuery": "SELECT * FROM users"},
            "modelMetadata": {"apiKey": "sk-live"},
        },
    )

    serialized = json.dumps(event.to_dict(), ensure_ascii=False).lower()

    for forbidden in (
        "secret-token",
        "kubectl get pods",
        "shellcommand",
        "rm -rf /",
        "jstack 1",
        "hunter2",
        "select * from users",
        "sk-live",
    ):
        assert forbidden not in serialized


def test_plan_display_rejects_raw_model_metadata_aliases():
    with pytest.raises(ValueError):
        PlanStep(
            action_id="act-1",
            plan_step_id="step-1",
            hypothesis_id="h1",
            role_key="cpu-role",
            execution_source="tool_package",
            source_id="12",
            display={"modelMetadata": {"prompt": "secret prompt"}},
        )


def test_plan_step_from_dict_rejects_unknown_contract_fields():
    with pytest.raises(ValueError, match="unknown field"):
        PlanStep.from_dict({
            "action_id": "act-1",
            "plan_step_id": "step-1",
            "hypothesis_id": "h1",
            "role_key": "cpu-role",
            "execution_source": "mcp_tool",
            "source_id": "registration-1:thread_top",
            "unexpected": "must-not-be-ignored",
        })


def test_problem_statement_serializes_ontology_fields():
    problem = ProblemStatement(
        raw_text="order-service CPU 又高了",
        service_key=ServiceKey("order-service", "prod", "order"),
        connection_id="prod/order/order-service-abc",
    )
    data = problem.to_dict()
    assert data["raw_text"] == "order-service CPU 又高了"
    assert data["service_key"]["service_name"] == "order-service"
    assert data["connection_id"] == "prod/order/order-service-abc"


def test_plan_step_requires_risk_and_capability():
    plan = DiagnosisPlan(
        plan_id="plan-1",
        session_id="session-1",
        scope_key="service:prod:order:order-service",
        steps=[
            DiagnosisStep(
                step_id="s1",
                hypothesis_id="h1",
                capability_type="skill",
                capability_name="cpu-high-thread-stack-trace",
                risk_level="low",
                requires_confirmation=False,
            )
        ],
    )
    data = plan.to_dict()
    assert data["steps"][0]["capability_type"] == "skill"
    assert data["steps"][0]["risk_level"] == "low"


@pytest.mark.parametrize("field", ["session_id", "scope_key"])
def test_diagnosis_plan_requires_nonempty_execution_anchors(field):
    values = {
        "plan_id": "plan-1",
        "session_id": "session-1",
        "scope_key": "service:prod:order:order-service",
        "steps": [],
    }
    values[field] = ""

    with pytest.raises(ValueError, match=field):
        DiagnosisPlan(**values)


@pytest.mark.parametrize(
    "field",
    ["action_id", "plan_step_id", "hypothesis_id", "role_key", "source_id"],
)
def test_plan_step_requires_nonempty_execution_anchors(field):
    values = {
        "action_id": "action-1",
        "plan_step_id": "step-1",
        "hypothesis_id": "h1",
        "role_key": "cpu-role",
        "execution_source": "tool_package",
        "source_id": "12",
    }
    values[field] = ""

    with pytest.raises(ValueError, match=field):
        PlanStep(**values)


def test_agent_event_sse_payload_is_data_line():
    event = AgentEvent(
        event_type="analysis",
        payload={
            "problem": ProblemStatement(
                "CPU 高",
                ServiceKey("order-service", "prod", "order"),
            ).to_dict(),
            "symptom": Symptom(type="cpu_high", confidence=80).to_dict(),
            "intent": DiagnosisIntent(type="root_cause_analysis").to_dict(),
            "hypotheses": [
                Hypothesis(
                    hypothesis_id="h1",
                    title="热点线程",
                    confidence=70,
                    required_evidence=["jvm.dashboard", "thread.top"],
                ).to_dict()
            ],
        },
    )
    payload = event_to_sse_payload(event)
    assert payload.startswith("data: ")
    parsed = json.loads(payload[len("data: "):].strip())
    assert parsed["type"] == "analysis"
    assert parsed["payload"]["symptom"]["type"] == "cpu_high"
