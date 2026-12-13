import json
from types import SimpleNamespace

import pytest
from flask import Flask, Response, jsonify

from api import agent as agent_module
from backend.config import Config
from models.db import Database
from services.agent_harness.contracts import DiagnosisScope
from services.agent_harness.session_store import AgentSessionStore
from tests.db_singletons import reset_db_singletons


@pytest.fixture
def api_store(tmp_path, monkeypatch):
    original_db_file = Config.DB_FILE
    Config.DB_FILE = str(tmp_path / "agent-api.db")
    reset_db_singletons()
    database = Database()
    database.initialize()
    for user_id in (7001, 7002, 7003, 7004):
        database.execute(
            "INSERT INTO users (id, username, password_hash, role, status) VALUES (?, ?, ?, ?, ?)",
            (user_id, f"agent-user-{user_id}", "hash", "user", "active"),
        )
    store = AgentSessionStore(database=database)
    monkeypatch.setattr(agent_module, "db", database)
    monkeypatch.setattr(agent_module, "get_agent_session_store", lambda database=None: store)
    monkeypatch.setattr(agent_module, "_fetch_anomaly_context", lambda connection_id: "")
    monkeypatch.setattr(agent_module, "_fetch_anomaly_events_list", lambda connection_id: [])
    yield store
    reset_db_singletons()
    Config.DB_FILE = original_db_file


def test_send_message_stream_falls_back_without_ai_config(monkeypatch, api_store):
    app = Flask(__name__)
    monkeypatch.setattr(agent_module, "current_user", SimpleNamespace(id=7001))

    with app.test_request_context(
        "/api/agent/send_message",
        method="POST",
        json={
            "message": "order-service CPU is high",
            "service_name": "order-service",
            "cluster_name": "prod",
            "namespace": "order",
            "stream": True,
        },
    ):
        response = agent_module.send_message.__wrapped__()
        body = "".join(
            chunk.decode("utf-8") if isinstance(chunk, bytes) else chunk
            for chunk in response.response
        )

    assert response.status_code == 200
    assert response.content_type.startswith("text/event-stream")
    assert '"type": "analysis"' in body
    assert '"type": "content"' in body
    assert '"type": "done"' in body
    assert "thread -n 5" in body

    sessions = api_store.list_sessions(7001)
    events = api_store.list_events(sessions[0]["id"], user_id=7001)
    roles = [event["payload"].get("role") for event in events if event["type"] == "message"]
    assert roles == ["system", "user", "assistant"]
    assert any(event["type"] == "analysis" for event in events)


def test_send_message_persists_bounded_scope_context_in_owned_history(monkeypatch, api_store):
    app = Flask(__name__)
    monkeypatch.setattr(agent_module, "current_user", SimpleNamespace(id=7001))

    with app.test_request_context(
        "/api/agent/send_message",
        method="POST",
        json={
            "message": "order-service CPU is high",
            "service_name": "order-service",
            "cluster_name": "prod",
            "namespace": "order",
            "stream": False,
        },
    ):
        response = agent_module.send_message.__wrapped__()

    assert response.status_code == 200
    session = api_store.list_sessions(7001)[0]
    events = api_store.list_events(session["id"], user_id=7001)
    system_event = events[0]
    scope = DiagnosisScope.from_dict(session["scope"])
    expected_system_message = {
        "role": "system",
        "content": agent_module._scope_context_text(scope),
    }
    assert system_event["payload"] == expected_system_message
    assert len(system_event["payload"]["content"]) <= 2048

    reconstructed = agent_module._recent_model_messages(
        api_store,
        session["id"],
        user_id=7001,
    )
    assert reconstructed[0] == expected_system_message
    assert [message["role"] for message in reconstructed] == [
        "system",
        "user",
        "assistant",
    ]


def test_send_message_non_stream_returns_fallback_json_without_ai_config(monkeypatch, api_store):
    app = Flask(__name__)
    monkeypatch.setattr(agent_module, "current_user", SimpleNamespace(id=7002))

    with app.test_request_context(
        "/api/agent/send_message",
        method="POST",
        json={
            "message": "the request is slow",
            "service_name": "payment-service",
            "cluster_name": "prod",
            "namespace": "pay",
            "stream": False,
        },
    ):
        response = agent_module.send_message.__wrapped__()
        data = response.get_json()

    assert response.status_code == 200
    assert data["success"] is True
    assert data["mode"] == "deterministic_fallback"
    assert data["analysis"]["symptom"]["type"] == "application_slow"

    session = api_store.list_sessions(7002)[0]
    events = api_store.list_events(session["id"], user_id=7002)
    assert events[-1]["payload"]["role"] == "assistant"


def _response_and_status(result):
    if isinstance(result, tuple):
        return result[0], result[1]
    return result, result.status_code


def test_supplied_session_ids_do_not_reveal_whether_another_user_owns_them(monkeypatch, api_store):
    app = Flask(__name__)
    victim_session = api_store.create_session(
        7004,
        "diagnosis",
        DiagnosisScope(
            scope_type="service",
            cluster_name="prod",
            namespace="order",
            service_name="order-service",
        ),
        "CPU high",
        session_id="occupied-session",
    )
    monkeypatch.setattr(agent_module, "current_user", SimpleNamespace(id=7003))

    results = []
    for supplied_id in (victim_session["id"], "missing-session"):
        with app.test_request_context(
            "/api/agent/send_message",
            method="POST",
            json={
                "message": "show me more",
                "session_id": supplied_id,
                "stream": False,
            },
        ):
            results.append(_response_and_status(agent_module.send_message.__wrapped__()))

    response_shapes = []
    for response, status in results:
        data = response.get_json()
        response_shapes.append((status, data["success"], data["mode"]))
        assert data["session_id"] not in {victim_session["id"], "missing-session"}

    assert response_shapes[0] == response_shapes[1] == (200, True, "deterministic_fallback")
    assert api_store.list_events(victim_session["id"], user_id=7004) == []
    assert len(api_store.list_sessions(7003)) == 2


def test_send_message_rejects_cross_user_raw_connection_before_context_lookup(monkeypatch, api_store):
    app = Flask(__name__)
    connection_id = "secret-cluster/secret-ns/secret-pod@u7004"
    api_store._db.execute(
        """INSERT INTO connections
           (id, cluster_name, namespace, pod_name, container_name, level, local_port,
            owner_user_id, java_pid, status, updated_at)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP)""",
        (
            connection_id,
            "secret-cluster",
            "secret-ns",
            "secret-pod",
            "secret-container",
            "arthas",
            18563,
            7004,
            4242,
            "ready",
        ),
    )
    anomaly_calls = []
    monkeypatch.setattr(agent_module, "current_user", SimpleNamespace(id=7001))
    monkeypatch.setattr(
        agent_module,
        "_fetch_anomaly_context",
        lambda requested_id: anomaly_calls.append(requested_id) or "SECRET ANOMALY",
    )
    monkeypatch.setattr(
        agent_module,
        "_fetch_anomaly_events_list",
        lambda requested_id: anomaly_calls.append(requested_id) or [{"secret": True}],
    )

    with app.test_request_context(
        "/api/agent/send_message",
        method="POST",
        json={
            "message": "inspect this pod",
            "connection_id": connection_id,
            "stream": False,
        },
    ):
        response, status = _response_and_status(agent_module.send_message.__wrapped__())

    data = response.get_json()
    assert status == 403
    assert data == {
        "success": False,
        "status": "runtime_target_unavailable",
        "error": "runtime target is unavailable",
    }
    assert anomaly_calls == []
    assert api_store.list_sessions(7001) == []


def test_analyze_rejects_replacement_stable_scope(monkeypatch, api_store):
    app = Flask(__name__)
    session = api_store.create_session(
        7001,
        "diagnosis",
        DiagnosisScope(
            scope_type="service",
            cluster_name="prod",
            namespace="order",
            service_name="order-service",
        ),
        "CPU high",
    )
    monkeypatch.setattr(agent_module, "current_user", SimpleNamespace(id=7001))

    with app.test_request_context(
        f"/api/agent/sessions/{session['id']}/analyze",
        method="POST",
        json={
            "scope": {"scope_type": "cluster", "cluster_name": "other"},
            "problem": "inspect cluster",
        },
    ):
        response, status = _response_and_status(
            agent_module.analyze_agent_session.__wrapped__(session["id"])
        )

    assert status == 409
    assert response.get_json()["status"] == "stable_scope_mismatch"
    restored = api_store.get_session(session["id"], user_id=7001)
    assert DiagnosisScope.from_dict(restored["scope"]).stable_key() == (
        "service:prod:order:order-service"
    )


def test_analyze_returns_refreshed_service_runtime_target(monkeypatch, api_store):
    app = Flask(__name__)
    session = api_store.create_session(
        7001,
        "diagnosis",
        DiagnosisScope(
            scope_type="service",
            cluster_name="prod",
            namespace="order",
            service_name="order-service",
        ),
        "CPU high",
    )
    monkeypatch.setattr(agent_module, "current_user", SimpleNamespace(id=7001))
    monkeypatch.setattr(
        agent_module.agent_runtime,
        "resolve_runtime_scope_target",
        lambda scope, user_id: {
            "status": "resolved",
            "cluster_name": scope.cluster_name,
            "namespace": scope.namespace,
            "service_name": scope.service_name,
            "pod_name": "order-service-replacement-pod",
            "container_name": "app",
            "label_selector": "app=order-service",
            "resolved_from_service": True,
            "resolved_service_name": scope.service_name,
        },
    )

    with app.test_request_context(
        f"/api/agent/sessions/{session['id']}/analyze",
        method="POST",
        json={"problem": "CPU still high"},
    ):
        response, status = _response_and_status(
            agent_module.analyze_agent_session.__wrapped__(session["id"])
        )

    data = response.get_json()
    assert status == 200
    assert data["scope"]["service_name"] == "order-service"
    assert data["scope"]["runtime_target"]["status"] == "resolved"
    assert data["scope"]["runtime_target"]["pod_name"] == "order-service-replacement-pod"


def test_corrupt_session_scope_returns_safe_api_status(monkeypatch, api_store):
    app = Flask(__name__)
    session = api_store.create_session(
        7001,
        "diagnosis",
        DiagnosisScope(scope_type="cluster", cluster_name="prod"),
        "inspect cluster",
    )
    api_store._db.execute(
        "UPDATE agent_sessions SET scope_json = ? WHERE id = ?",
        ("{secret-broken-json", session["id"]),
    )
    monkeypatch.setattr(agent_module, "current_user", SimpleNamespace(id=7001))

    with app.test_request_context(
        "/api/agent/send_message",
        method="POST",
        json={"message": "continue", "session_id": session["id"], "stream": False},
    ):
        response, status = _response_and_status(agent_module.send_message.__wrapped__())

    data = response.get_json()
    assert status == 409
    assert data == {
        "success": False,
        "status": "corrupt_session_scope",
        "error": "session scope is corrupt",
    }
    assert "secret-broken-json" not in response.get_data(as_text=True)


def test_corrupt_event_payload_is_marked_in_sse_without_raw_json(monkeypatch, api_store):
    app = Flask(__name__)
    session = api_store.create_session(
        7001,
        "diagnosis",
        DiagnosisScope(scope_type="cluster", cluster_name="prod"),
        "inspect cluster",
    )
    event = api_store.append_event(
        session["id"],
        agent_module.AgentEvent("message", {"role": "user", "content": "hello"}),
        user_id=7001,
    )
    api_store._db.execute(
        "UPDATE agent_events SET payload_json = ? WHERE id = ?",
        ("{secret-event-json", event["id"]),
    )
    monkeypatch.setattr(agent_module, "current_user", SimpleNamespace(id=7001))

    with app.test_request_context(
        f"/api/agent/sessions/{session['id']}/events",
        method="GET",
    ):
        response = agent_module.stream_agent_session_events.__wrapped__(session["id"])
        body = "".join(
            chunk.decode("utf-8") if isinstance(chunk, bytes) else chunk
            for chunk in response.response
        )

    payload = json.loads(body.removeprefix("data: ").strip())
    assert payload["status"] == "corrupt"
    assert payload["payload"] == {"corrupt": True, "status": "corrupt_payload"}
    assert "secret-event-json" not in body


def test_legacy_scope_fields_do_not_stringify_invalid_identifier_types(monkeypatch, api_store):
    app = Flask(__name__)
    monkeypatch.setattr(agent_module, "current_user", SimpleNamespace(id=7001))

    with app.test_request_context(
        "/api/agent/send_message",
        method="POST",
        json={
            "message": "inspect service",
            "cluster_name": 123,
            "namespace": "order",
            "service_name": "order-service",
            "stream": False,
        },
    ):
        response, status = _response_and_status(agent_module.send_message.__wrapped__())

    assert status == 400
    assert "cluster_name must be a string" in response.get_json()["error"]
    assert api_store.list_sessions(7001) == []


def test_unresolved_scope_never_auto_selects_unrelated_connection_context(monkeypatch, api_store):
    app = Flask(__name__)
    monkeypatch.setattr(agent_module, "current_user", SimpleNamespace(id=7001))

    with app.test_request_context(
        "/api/agent/send_message",
        method="POST",
        json={
            "message": "order-service CPU is high",
            "service_name": "order-service",
            "cluster_name": "prod",
            "namespace": "order",
            "stream": False,
        },
    ):
        response = agent_module.send_message.__wrapped__()

    assert response.status_code == 200
    session = api_store.list_sessions(7001)[0]
    events = api_store.list_events(session["id"], user_id=7001)
    assert all("UNRELATED" not in json.dumps(event) for event in events)
    assert all("other-pod" not in json.dumps(event) for event in events)


def test_session_list_exposes_only_safe_scope_corruption_marker(monkeypatch, api_store):
    app = Flask(__name__)
    session = api_store.create_session(
        7001,
        "diagnosis",
        DiagnosisScope(scope_type="cluster", cluster_name="prod"),
        "inspect cluster",
    )
    api_store._db.execute(
        "UPDATE agent_sessions SET scope_json = ? WHERE id = ?",
        ("{secret-list-json", session["id"]),
    )
    monkeypatch.setattr(agent_module, "current_user", SimpleNamespace(id=7001))

    with app.test_request_context("/api/agent/sessions", method="GET"):
        response = agent_module.list_sessions.__wrapped__()

    listed = response.get_json()["sessions"][0]
    assert listed["scope_corrupt"] is True
    assert listed["corruption"] == {"field": "scope", "status": "corrupt"}
    assert "scope_json" not in listed
    assert "secret-list-json" not in response.get_data(as_text=True)


def test_empty_event_payload_is_marked_corrupt_in_sse(monkeypatch, api_store):
    app = Flask(__name__)
    session = api_store.create_session(
        7001,
        "diagnosis",
        DiagnosisScope(scope_type="cluster", cluster_name="prod"),
        "inspect cluster",
    )
    event = api_store.append_event(
        session["id"],
        agent_module.AgentEvent("message", {"role": "user", "content": "hello"}),
        user_id=7001,
    )
    api_store._db.execute(
        "UPDATE agent_events SET payload_json = '' WHERE id = ?",
        (event["id"],),
    )
    monkeypatch.setattr(agent_module, "current_user", SimpleNamespace(id=7001))

    with app.test_request_context(
        f"/api/agent/sessions/{session['id']}/events",
        method="GET",
    ):
        response = agent_module.stream_agent_session_events.__wrapped__(session["id"])
        body = "".join(
            chunk.decode("utf-8") if isinstance(chunk, bytes) else chunk
            for chunk in response.response
        )

    payload = json.loads(body.removeprefix("data: ").strip())
    assert payload["status"] == "corrupt"
    assert payload["payload"] == {"corrupt": True, "status": "corrupt_payload"}


def test_deterministic_sync_response_includes_generated_session_id(monkeypatch, api_store):
    app = Flask(__name__)
    monkeypatch.setattr(agent_module, "current_user", SimpleNamespace(id=7001))

    with app.test_request_context(
        "/api/agent/send_message",
        method="POST",
        json={
            "message": "order-service CPU is high",
            "session_id": "client-supplied-missing",
            "service_name": "order-service",
            "cluster_name": "prod",
            "namespace": "order",
            "stream": False,
        },
    ):
        response = agent_module.send_message.__wrapped__()

    data = response.get_json()
    persisted_session = api_store.list_sessions(7001)[0]
    assert data["mode"] == "deterministic_fallback"
    assert data["session_id"] == persisted_session["id"]
    assert data["session_id"] != "client-supplied-missing"


def test_deterministic_stream_done_event_includes_generated_session_id(monkeypatch, api_store):
    app = Flask(__name__)
    monkeypatch.setattr(agent_module, "current_user", SimpleNamespace(id=7001))

    with app.test_request_context(
        "/api/agent/send_message",
        method="POST",
        json={
            "message": "order-service CPU is high",
            "session_id": "client-stream-missing",
            "service_name": "order-service",
            "cluster_name": "prod",
            "namespace": "order",
            "stream": True,
        },
    ):
        response = agent_module.send_message.__wrapped__()
        body = "".join(
            chunk.decode("utf-8") if isinstance(chunk, bytes) else chunk
            for chunk in response.response
        )

    events = [
        json.loads(line[6:])
        for line in body.splitlines()
        if line.startswith("data: ")
    ]
    persisted_session = api_store.list_sessions(7001)[0]
    done_event = next(event for event in events if event.get("type") == "done")
    assert done_event["session_id"] == persisted_session["id"]
    assert done_event["session_id"] != "client-stream-missing"
