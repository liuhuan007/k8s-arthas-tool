import json

from services.agent_harness.contracts import (
    AgentEvent,
    DiagnosisIntent,
    DiagnosisPlan,
    DiagnosisStep,
    Hypothesis,
    ProblemStatement,
    ServiceKey,
    Symptom,
    event_to_sse_payload,
)


def test_service_key_has_stable_id():
    key = ServiceKey(service_name="order-service", cluster_name="prod", namespace="order")
    assert key.stable_id == "prod/order/order-service"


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
