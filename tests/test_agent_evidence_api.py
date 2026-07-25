import json
from types import SimpleNamespace

from flask import Flask

from api import agent as agent_module
from backend.config import Config
from models import db as db_module
from models.db import Database
from services.agent_harness.contracts import AgentEvent, DiagnosisPlan, DiagnosisScope, Evidence, PlanStep
from services.agent_harness.session_store import AgentSessionStore


def _scope():
    return DiagnosisScope(
        scope_type="service",
        cluster_name="prod",
        namespace="orders",
        service_name="orders-api",
        runtime_target={"status": "resolved", "pod_name": "orders-1"},
    )


def _plan(session_id, plan_id):
    return DiagnosisPlan(
        plan_id=plan_id,
        session_id=session_id,
        scope_key=_scope().stable_key(),
        status="active",
        steps=[
            PlanStep(
                action_id="action-1",
                plan_step_id="step-1",
                hypothesis_id="h1",
                role_key="jvm-role",
                execution_source="tool_package",
                source_id="pkg-1",
                params={},
                evidence_expectation=("metric_snapshot",),
                display={"name": "CPU snapshot"},
            )
        ],
    )


def _evidence(plan_id, evidence_id, run_id=None, session_id="session-1"):
    return Evidence(
        evidence_id=evidence_id,
        evidence_type="metric_snapshot",
        source="kubelet",
        source_ref=evidence_id,
        summary="metric snapshot",
        scope_snapshot={**_scope().to_dict(), "scope_key": _scope().stable_key()},
        target_snapshot={"pod_name": "orders-1"},
        time_range={"start": "2026-07-19T02:00:00+00:00", "end": "2026-07-19T02:00:00+00:00"},
        collected_at="2026-07-19T02:00:00+00:00",
        run_id="run-" + evidence_id if run_id is None else run_id,
        session_id=session_id,
        plan_id=plan_id,
        action_id="action-1",
        plan_step_id="step-1",
        hypothesis_id="h1",
        role_key="jvm-role",
        attributes={"measurements": {"cpu_percent": 88}},
    )


def _status(response):
    return response[1] if isinstance(response, tuple) else response.status_code


def _setup_store(tmp_path):
    original_db_file = Config.DB_FILE
    Config.DB_FILE = str(tmp_path / "task9-agent.db")
    Database._instance = None
    db_module._db_instance = None
    database = Database()
    database.initialize()
    for user_id in (9101, 9102):
        database.execute(
            "INSERT INTO users (id, username, password_hash, role, status) VALUES (?, ?, ?, ?, ?)",
            (user_id, f"task9-user-{user_id}", "hash", "user", "active"),
        )
    store = AgentSessionStore(database=database)
    session = store.create_session(9101, "diagnosis", _scope(), "CPU is high", session_id="session-1")
    store.append_event(
        session["id"],
        AgentEvent("plan", {"plan": _plan(session["id"], "plan-1").to_dict()}, status="completed"),
        user_id=9101,
    )
    store.append_event(
        session["id"],
        AgentEvent(
            "evidence",
            {"plan_id": "plan-1", "evidence_items": [_evidence("plan-1", "ev-current").to_dict()]},
            session_id=session["id"],
            status="completed",
            run_id="run-ev-current",
            hypothesis_id="h1",
            plan_step_id="step-1",
            action_id="action-1",
        ),
        user_id=9101,
    )
    store.append_event(
        session["id"],
        AgentEvent(
            "evidence",
            {"plan_id": "plan-old", "evidence_items": [_evidence("plan-old", "ev-stale").to_dict()]},
            session_id=session["id"],
            status="completed",
            run_id="run-ev-stale",
            hypothesis_id="h1",
            plan_step_id="step-1",
            action_id="action-1",
        ),
        user_id=9101,
    )
    return original_db_file, database, store, session


def test_evidence_api_is_owner_filtered_and_current_plan_only(tmp_path, monkeypatch):
    original_db_file, database, store, session = _setup_store(tmp_path)
    monkeypatch.setattr(agent_module, "get_agent_session_store", lambda **kwargs: store)
    monkeypatch.setattr(agent_module, "current_user", SimpleNamespace(id=9101))
    app = Flask(__name__)
    try:
        with app.test_request_context(f"/api/agent/sessions/{session['id']}/evidence"):
            response = agent_module.list_agent_session_evidence.__wrapped__(session["id"])
        data = response.get_json()
        assert response.status_code == 200
        assert [item["evidence_id"] for item in data["evidence_items"]] == ["ev-current"]
        serialized = json.dumps(data)
        assert "stdout" not in serialized
        assert "model_metadata" not in serialized

        monkeypatch.setattr(agent_module, "current_user", SimpleNamespace(id=9102))
        with app.test_request_context(f"/api/agent/sessions/{session['id']}/evidence"):
            response = agent_module.list_agent_session_evidence.__wrapped__(session["id"])
        assert _status(response) == 404
    finally:
        Database._instance = None
        db_module._db_instance = None
        Config.DB_FILE = original_db_file


def test_correlate_rejects_client_evidence_and_persists_typed_current_plan_event(tmp_path, monkeypatch):
    original_db_file, database, store, session = _setup_store(tmp_path)
    monkeypatch.setattr(agent_module, "get_agent_session_store", lambda **kwargs: store)
    monkeypatch.setattr(agent_module, "current_user", SimpleNamespace(id=9101))
    app = Flask(__name__)
    try:
        with app.test_request_context(
            f"/api/agent/sessions/{session['id']}/correlate",
            method="POST",
            json={"evidence_items": [_evidence("plan-1", "forged").to_dict()]},
        ):
            response = agent_module.correlate_agent_session.__wrapped__(session["id"])
        assert _status(response) == 400

        with app.test_request_context(
            f"/api/agent/sessions/{session['id']}/correlate",
            method="POST",
            json={},
        ):
            response = agent_module.correlate_agent_session.__wrapped__(session["id"])
        data = response.get_json()
        assert response.status_code == 200
        assert set(data["correlation"]) >= {"facts", "inferences", "unresolved_items"}
        assert "forged" not in json.dumps(data)
        assert any(event["type"] == "correlation" for event in store.list_events(session["id"], user_id=9101))
    finally:
        Database._instance = None
        db_module._db_instance = None
        Config.DB_FILE = original_db_file


def test_evidence_api_rejects_corrupt_payload_and_closed_session(tmp_path, monkeypatch):
    original_db_file, database, store, session = _setup_store(tmp_path)
    monkeypatch.setattr(agent_module, "get_agent_session_store", lambda **kwargs: store)
    monkeypatch.setattr(agent_module, "current_user", SimpleNamespace(id=9101))
    database.execute("UPDATE agent_events SET payload_json = ? WHERE event_type = 'evidence'", ("not-json",))
    app = Flask(__name__)
    try:
        with app.test_request_context(f"/api/agent/sessions/{session['id']}/evidence"):
            response = agent_module.list_agent_session_evidence.__wrapped__(session["id"])
        assert _status(response) == 409

        store.update_session(session["id"], 9101, status="closed")
        with app.test_request_context(f"/api/agent/sessions/{session['id']}/evidence"):
            response = agent_module.list_agent_session_evidence.__wrapped__(session["id"])
        assert _status(response) == 409
    finally:
        Database._instance = None
        db_module._db_instance = None
        Config.DB_FILE = original_db_file


def test_evidence_api_accepts_runless_external_evidence_with_type_anchor(tmp_path, monkeypatch):
    original_db_file, database, store, session = _setup_store(tmp_path)
    monkeypatch.setattr(agent_module, "get_agent_session_store", lambda **kwargs: store)
    monkeypatch.setattr(agent_module, "current_user", SimpleNamespace(id=9101))
    store.append_event(
        session["id"],
        AgentEvent(
            "evidence",
            {
                "plan_id": "plan-1",
                "evidence_items": [_evidence("plan-1", "ev-external", run_id="").to_dict()],
            },
            session_id=session["id"],
            status="completed",
            plan_step_id="step-1",
            action_id="action-1",
        ),
        user_id=9101,
    )
    app = Flask(__name__)
    try:
        with app.test_request_context(f"/api/agent/sessions/{session['id']}/evidence"):
            response = agent_module.list_agent_session_evidence.__wrapped__(session["id"])
        assert response.status_code == 200
        assert "ev-external" in {item["evidence_id"] for item in response.get_json()["evidence_items"]}
    finally:
        Database._instance = None
        db_module._db_instance = None
        Config.DB_FILE = original_db_file


def test_evidence_api_rejects_empty_persisted_session_anchor(tmp_path, monkeypatch):
    original_db_file, database, store, session = _setup_store(tmp_path)
    monkeypatch.setattr(agent_module, "get_agent_session_store", lambda **kwargs: store)
    monkeypatch.setattr(agent_module, "current_user", SimpleNamespace(id=9101))
    store.append_event(
        session["id"],
        AgentEvent(
            "evidence",
            {
                "plan_id": "plan-1",
                "evidence_items": [_evidence("plan-1", "ev-empty-session", session_id="").to_dict()],
            },
            session_id=session["id"],
            status="completed",
            plan_step_id="step-1",
            action_id="action-1",
        ),
        user_id=9101,
    )
    app = Flask(__name__)
    try:
        with app.test_request_context(f"/api/agent/sessions/{session['id']}/evidence"):
            response = agent_module.list_agent_session_evidence.__wrapped__(session["id"])
        assert _status(response) == 409
    finally:
        Database._instance = None
        db_module._db_instance = None
        Config.DB_FILE = original_db_file


def test_evidence_ids_selector_filters_without_time_selector(tmp_path, monkeypatch):
    original_db_file, database, store, session = _setup_store(tmp_path)
    monkeypatch.setattr(agent_module, "get_agent_session_store", lambda **kwargs: store)
    monkeypatch.setattr(agent_module, "current_user", SimpleNamespace(id=9101))
    store.append_event(
        session["id"],
        AgentEvent(
            "evidence",
            {
                "plan_id": "plan-1",
                "evidence_items": [_evidence("plan-1", "ev-second").to_dict()],
            },
            session_id=session["id"],
            status="completed",
            plan_step_id="step-1",
            action_id="action-1",
        ),
        user_id=9101,
    )
    app = Flask(__name__)
    try:
        with app.test_request_context(
            f"/api/agent/sessions/{session['id']}/evidence?evidence_ids=ev-current"
        ):
            response = agent_module.list_agent_session_evidence.__wrapped__(session["id"])
        assert response.status_code == 200
        assert [item["evidence_id"] for item in response.get_json()["evidence_items"]] == ["ev-current"]
    finally:
        Database._instance = None
        db_module._db_instance = None
        Config.DB_FILE = original_db_file


def test_failed_evidence_has_failed_http_semantics():
    event = AgentEvent(
        "evidence",
        {
            "run_id": "run-failed",
            "evidence_items": [{"status": "failed"}],
        },
        status="failed",
    )
    app = Flask(__name__)

    with app.test_request_context("/api/agent/sessions/session-1/execute"):
        response = agent_module._agent_action_response(event)

    assert response.status_code == 409
    assert response.get_json()["success"] is False


def test_empty_failed_evidence_items_have_failed_http_semantics():
    event = AgentEvent(
        "evidence",
        {"run_id": "run-failed-empty", "evidence_items": []},
        status="failed",
    )
    app = Flask(__name__)

    with app.test_request_context("/api/agent/sessions/session-1/execute"):
        response = agent_module._agent_action_response(event)

    assert response.status_code == 409
    assert response.get_json()["success"] is False


def test_evidence_api_returns_plan_required_when_session_has_no_plan(tmp_path, monkeypatch):
    """会话尚未生成 Plan 事件时，evidence 端点应返回 200 + plan_required + 空证据，
    避免将正常中间态误报为 409 污染其他页面。"""
    original_db_file = Config.DB_FILE
    Config.DB_FILE = str(tmp_path / "task9-agent-np.db")
    Database._instance = None
    db_module._db_instance = None
    database = Database()
    database.initialize()
    database.execute(
        "INSERT INTO users (id, username, password_hash, role, status) VALUES (?, ?, ?, ?, ?)",
        (9101, "task9-user-9101", "hash", "user", "active"),
    )
    store = AgentSessionStore(database=database)
    session = store.create_session(9101, "diagnosis", _scope(), "CPU is high", session_id="session-np")
    monkeypatch.setattr(agent_module, "get_agent_session_store", lambda **kwargs: store)
    monkeypatch.setattr(agent_module, "current_user", SimpleNamespace(id=9101))
    app = Flask(__name__)
    try:
        with app.test_request_context(f"/api/agent/sessions/{session['id']}/evidence"):
            response = agent_module.list_agent_session_evidence.__wrapped__(session["id"])
        resp_obj = response[0] if isinstance(response, tuple) else response
        status = response[1] if isinstance(response, tuple) else response.status_code
        assert status == 200
        data = resp_obj.get_json()
        assert data["status"] == "plan_required"
        assert data["evidence_items"] == []
    finally:
        Database._instance = None
        db_module._db_instance = None
        Config.DB_FILE = original_db_file
