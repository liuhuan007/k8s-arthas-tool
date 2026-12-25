from services.agent_harness.capability_registry import CapabilityOption
from services.agent_harness.contracts import ContextBundle
from services.agent_harness.diagnosis_planner import DiagnosisPlanner
from services.agent_harness.ontology_classifier import OntologyClassifier


def _scope():
    from services.agent_harness.contracts import DiagnosisScope

    return DiagnosisScope(
        scope_type="service",
        cluster_name="prod",
        namespace="orders",
        service_name="order-service",
    )


def _option(*, source, source_id, reference_id, reference_type="mcp_tool", role_key="application-performance-role"):
    return CapabilityOption(
        source=source,
        source_id=source_id,
        name=reference_id,
        role_key=role_key,
        reference_type=reference_type,
        reference_id=reference_id,
        parameters_schema={
            "type": "object",
            "properties": {"duration": {"type": "integer"}},
            "additionalProperties": False,
        },
        evidence_expectation=["trace"],
        source_revision_digest="a" * 64,
    )


def test_ontology_classifier_exposes_declarative_capability_references():
    result = OntologyClassifier().classify("order-service 响应慢，帮我分析", _scope())

    assert result["symptom"]["type"] == "application_slow"
    assert result["intent"]["type"] == "root_cause_analysis"
    assert {
        (item["source"], item["reference_id"])
        for item in result["capability_refs"]
    } >= {("mcp_tool", "trace_method")}
    assert all(set(item) <= {"source", "reference_id", "evidence_expectation", "risk_level"} for item in result["capability_refs"])


def test_planner_uses_ontology_and_service_memory_when_role_does_not_emit_requests():
    context = ContextBundle(
        session_id="session-ontology",
        user_id=7,
        scope=_scope().to_dict(),
        runtime_target={"status": "resolved", "pod_name": "order-1"},
        scope_key=_scope().stable_key(),
        problem="request latency is high",
        scene="diagnosis",
        problem_analysis={
            "symptom": {"type": "application_slow"},
            "hypotheses": [
                {"hypothesis_id": "latency", "title": "Latency hotspot", "confidence": 80}
            ],
            "capability_refs": [
                {
                    "source": "mcp_tool",
                    "reference_id": "trace_method",
                    "evidence_expectation": "trace",
                    "risk_level": "medium",
                }
            ],
        },
        retrieved_context={
            "skill_refs": ["application-latency-analysis"],
            "skill_cards": [
                {"name": "application-latency-analysis", "version": "1.0.0"}
            ],
        },
    )
    options = [
        _option(
            source="mcp_tool",
            source_id="registration-1:trace_method",
            reference_id="trace_method",
        ),
        _option(
            source="diagnosis_capability",
            source_id="42",
            reference_id="application-latency-analysis",
            reference_type="skill",
        ),
    ]

    plan = DiagnosisPlanner().build_plan(context, [], options)

    assert len(plan.steps) == 2
    assert [step.source_id for step in plan.steps] == [
        "registration-1:trace_method",
        "42",
    ]
    assert tuple(plan.metadata["selection_sources"]) == ("ontology", "service_memory")


def test_planner_recovers_capability_hint_from_ontology_graph():
    context = ContextBundle(
        session_id="session-graph",
        user_id=7,
        scope=_scope().to_dict(),
        runtime_target={"status": "resolved", "pod_name": "order-1"},
        scope_key=_scope().stable_key(),
        problem="request latency is high",
        problem_analysis={
            "symptom": {"type": "application_slow"},
            "hypotheses": [{"hypothesis_id": "latency", "title": "Latency hotspot", "confidence": 80}],
        },
        retrieved_context={
            "ontology_graph": {
                "nodes": [
                    {
                        "id": "capability:mcp_tool:trace_method",
                        "type": "capability",
                        "attributes": {
                            "source": "mcp_tool",
                            "reference_id": "trace_method",
                            "risk_level": "medium",
                            "evidence_expectation": "trace",
                        },
                    }
                ],
                "edges": [
                    {
                        "source": "hypothesis:latency",
                        "relation": "can_use",
                        "target": "capability:mcp_tool:trace_method",
                    }
                ],
            }
        },
    )
    options = [
        _option(
            source="mcp_tool",
            source_id="registration-1:trace_method",
            reference_id="trace_method",
        )
    ]

    plan = DiagnosisPlanner().build_plan(context, [], options)

    assert [step.source_id for step in plan.steps] == ["registration-1:trace_method"]
    assert tuple(plan.metadata["selection_sources"]) == ("ontology_graph",)
