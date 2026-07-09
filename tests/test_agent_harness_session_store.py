from services.agent_harness.contracts import AgentEvent, ServiceKey
from services.agent_harness.session_store import AgentSessionStore


def test_create_session_is_in_memory_and_service_keyed():
    store = AgentSessionStore()
    session = store.create_session(
        user_id=7,
        service_key=ServiceKey("order-service", "prod", "order"),
        problem="CPU 高",
        context={"connection_id": "prod/order/pod-a"},
    )
    assert session["service_key"]["service_name"] == "order-service"
    assert session["context"]["connection_id"] == "prod/order/pod-a"
    assert session["status"] == "created"


def test_append_and_list_events():
    store = AgentSessionStore()
    session = store.create_session(7, ServiceKey("order-service", "prod", "order"), "CPU 高", {})
    store.append_event(session["session_id"], AgentEvent("analysis", {"ok": True}))
    events = store.list_events(session["session_id"])
    assert len(events) == 1
    assert events[0]["type"] == "analysis"
