from services.agent_harness.context_assembler import ContextAssembler
from services.agent_harness.contracts import DiagnosisScope
from services.agent_harness.ontology_graph import OntologyGraphBuilder


def _scope():
    return DiagnosisScope(
        scope_type="service",
        cluster_name="prod",
        namespace="orders",
        service_name="order-service",
    )


def test_ontology_graph_builds_bounded_entities_and_relations_from_context():
    graph = OntologyGraphBuilder().build(
        problem="order-service latency is high",
        scope=_scope(),
        problem_analysis={
            "symptom": {"type": "application_slow", "confidence": 80},
            "intent": {"type": "root_cause_analysis", "confidence": 85},
            "hypotheses": [
                {"hypothesis_id": "latency", "title": "Dependency latency", "confidence": 70}
            ],
            "required_evidence": ["trace"],
            "capability_refs": [
                {"source": "mcp_tool", "reference_id": "trace_method", "risk_level": "medium"}
            ],
        },
        retrieved_context={
            "skill_refs": ["application-latency-analysis"],
            "semantic_memory": "confirmed latency baseline",
            "sources": ["data/memory/services/prod/orders/order-service/MEMORY.md"],
            "episodic_cases": [{"case_id": 9, "title": "Known latency case", "relation": "similar_to"}],
        },
        event_summaries=[
            {"sequence_no": 3, "type": "analysis", "symptom": "application_slow"},
            {"sequence_no": 4, "type": "plan", "step_count": 2},
        ],
    )

    node_types = {node["type"] for node in graph["nodes"]}
    relations = {edge["relation"] for edge in graph["edges"]}
    assert {"scope", "problem_statement", "symptom", "intent", "hypothesis", "capability", "skill_asset", "diagnosis_case", "semantic_memory", "short_term_memory"} <= node_types
    assert {"observed_on", "requests", "indicates", "requires_evidence", "can_use", "provided_by", "similar_to", "applies_to"} <= relations
    assert any(
        edge["source"].startswith("problem:")
        and edge["relation"] == "similar_to"
        and edge["target"] == "diagnosis_case:9"
        for edge in graph["edges"]
    )
    assert "order-service latency is high" not in str(graph)
    assert "confirmed latency baseline" not in str(graph)


def test_context_assembler_exposes_ontology_graph_as_retrieval_context(tmp_path):
    scope = _scope()
    assembler = ContextAssembler(
        scope_resolver=type("Resolver", (), {"resolve": lambda self, value, user_id: value})(),
        memory_root=tmp_path,
    )

    context = assembler.assemble(scope, "order-service latency is high", user_id=7)

    graph = context.retrieved_context["ontology_graph"]
    assert graph["schema_version"] == "1.0"
    assert any(node["type"] == "symptom" for node in graph["nodes"])
    assert any(edge["relation"] == "can_use" for edge in graph["edges"])
