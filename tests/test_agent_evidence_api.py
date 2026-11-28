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


def _response(response):
    return response[0] if isinstance(response, tuple) else response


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


def test_session_list_uses_shared_proactive_visibility(tmp_path, monkeypatch):
    from services.agent_harness.evidence_hub import EvidenceHub
    from services.agent_harness.proactive_access import ensure_proactive_system_user

    original_db_file, database, store, _ = _setup_store(tmp_path)
    system_id = ensure_proactive_system_user(database=database)
    proactive = store.create_session(
        system_id,
        "anomaly_auto",
        _scope(),
        "[主动异常预检] CPU high",
        session_id="proactive-shared",
    )
    database.insert("user_clusters", {"user_id": 9102, "cluster_id": "prod"})
    database.insert("user_namespaces", {"user_id": 9102, "cluster_id": "prod", "namespace": "orders"})
    hub = EvidenceHub(session_store=store, database=database)
    monkeypatch.setattr("services.agent_harness.evidence_hub.get_evidence_hub", lambda **kwargs: hub)
    monkeypatch.setattr(agent_module, "current_user", SimpleNamespace(id=9102))
    app = Flask(__name__)
    try:
        with app.test_request_context("/api/agent/sessions"):
            response = agent_module.list_sessions.__wrapped__()
        assert response.status_code == 200
        assert [item["session_id"] for item in response.get_json()["sessions"]] == [proactive["id"]]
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


def _setup_shared_proactive_session(tmp_path, *, authorized=True):
    from services.agent_harness.proactive_access import ensure_proactive_system_user
    from services.agent_harness.report_writer import ReportWriter
    from services.agent_harness import report_writer as report_writer_module

    original_db_file, database, store, _ = _setup_store(tmp_path)
    system_id = ensure_proactive_system_user(database=database)
    proactive = store.create_session(
        system_id,
        "anomaly_auto",
        _scope(),
        "[主动异常预检] CPU high",
        session_id="proactive-shared",
    )
    store.append_event(
        proactive["id"],
        AgentEvent("plan", {"plan": _plan(proactive["id"], "plan-1").to_dict()}, status="completed"),
        user_id=system_id,
    )
    store.append_event(
        proactive["id"],
        AgentEvent(
            "evidence",
            {"plan_id": "plan-1", "evidence_items": [_evidence("plan-1", "ev-shared", session_id=proactive["id"]).to_dict()]},
            session_id=proactive["id"],
            status="completed",
            run_id="run-ev-shared",
            hypothesis_id="h1",
            plan_step_id="step-1",
            action_id="action-1",
        ),
        user_id=system_id,
    )
    if authorized:
        database.insert("user_clusters", {"user_id": 9102, "cluster_id": "prod"})
        database.insert("user_namespaces", {"user_id": 9102, "cluster_id": "prod", "namespace": "orders"})

    report_root = tmp_path / "reports"
    original_report_root = report_writer_module.REPORT_ROOT
    report_writer_module.REPORT_ROOT = report_root
    try:
        report = ReportWriter(database=database, session_store=store).generate(proactive["id"], system_id)
    finally:
        report_writer_module.REPORT_ROOT = original_report_root
    return original_db_file, database, store, proactive, report


def _read_only_endpoint_calls(session_id, report_id):
    return (
        ("evidence", agent_module.list_agent_session_evidence, (session_id,), f"/api/agent/sessions/{session_id}/evidence"),
        ("events", agent_module.stream_agent_session_events, (session_id,), f"/api/agent/sessions/{session_id}/events"),
        ("reports", agent_module.list_agent_reports, (session_id,), f"/api/agent/sessions/{session_id}/reports"),
        ("report_detail", agent_module.get_agent_report, (session_id, report_id), f"/api/agent/sessions/{session_id}/reports/{report_id}"),
    )


def test_shared_proactive_session_is_readable_by_authorized_user(tmp_path, monkeypatch):
    from services.agent_harness import report_writer as report_writer_module

    original_db_file, database, store, session, report = _setup_shared_proactive_session(tmp_path)
    monkeypatch.setattr(report_writer_module, "REPORT_ROOT", tmp_path / "reports")
    monkeypatch.setattr(agent_module, "get_agent_session_store", lambda **kwargs: store)
    monkeypatch.setattr(agent_module, "current_user", SimpleNamespace(id=9102))
    app = Flask(__name__)
    try:
        with app.test_request_context(f"/api/agent/sessions/{session['id']}/evidence"):
            raw_response = agent_module.list_agent_session_evidence.__wrapped__(session["id"])
        assert _status(raw_response) == 200
        assert [item["evidence_id"] for item in _response(raw_response).get_json()["evidence_items"]] == ["ev-shared"]

        with app.test_request_context(f"/api/agent/sessions/{session['id']}/events"):
            raw_response = agent_module.stream_agent_session_events.__wrapped__(session["id"])
        assert _status(raw_response) == 200
        response = _response(raw_response)
        assert response.mimetype == "text/event-stream"
        assert "ev-shared" in response.get_data(as_text=True)

        with app.test_request_context(f"/api/agent/sessions/{session['id']}/reports"):
            raw_response = agent_module.list_agent_reports.__wrapped__(session["id"])
        assert _status(raw_response) == 200
        assert [item["report_id"] for item in _response(raw_response).get_json()["reports"]] == [report["report_id"]]

        with app.test_request_context(f"/api/agent/sessions/{session['id']}/reports/{report['report_id']}"):
            raw_response = agent_module.get_agent_report.__wrapped__(session["id"], report["report_id"])
        assert _status(raw_response) == 200
        assert _response(raw_response).get_json()["report"]["report_id"] == report["report_id"]
    finally:
        Database._instance = None
        db_module._db_instance = None
        Config.DB_FILE = original_db_file


def test_shared_proactive_session_read_endpoints_return_404_without_grants(tmp_path, monkeypatch):
    original_db_file, database, store, session, report = _setup_shared_proactive_session(tmp_path, authorized=False)
    monkeypatch.setattr(agent_module, "get_agent_session_store", lambda **kwargs: store)
    monkeypatch.setattr(agent_module, "current_user", SimpleNamespace(id=9102))
    app = Flask(__name__)
    try:
        for _, endpoint, args, path in _read_only_endpoint_calls(session["id"], report["report_id"]):
            with app.test_request_context(path):
                response = endpoint.__wrapped__(*args)
            assert _status(response) == 404, path
    finally:
        Database._instance = None
        db_module._db_instance = None
        Config.DB_FILE = original_db_file


def test_shared_proactive_session_read_endpoints_fail_closed_for_corrupt_scope(tmp_path, monkeypatch):
    original_db_file, database, store, session, report = _setup_shared_proactive_session(tmp_path)
    database.execute(
        "UPDATE agent_sessions SET scope_json = ? WHERE id = ?",
        ("{not-json", session["id"]),
    )
    monkeypatch.setattr(agent_module, "get_agent_session_store", lambda **kwargs: store)
    monkeypatch.setattr(agent_module, "current_user", SimpleNamespace(id=9102))
    app = Flask(__name__)
    try:
        for _, endpoint, args, path in _read_only_endpoint_calls(session["id"], report["report_id"]):
            with app.test_request_context(path):
                response = endpoint.__wrapped__(*args)
            assert _status(response) == 404, path
    finally:
        Database._instance = None
        db_module._db_instance = None
        Config.DB_FILE = original_db_file


def test_rest_cannot_forge_system_owned_proactive_session(tmp_path, monkeypatch):
    original_db_file, database, store, existing_session = _setup_store(tmp_path)
    original_events = store.list_events(existing_session["id"], user_id=9101)
    monkeypatch.setattr(agent_module, "get_agent_session_store", lambda **kwargs: store)
    monkeypatch.setattr(agent_module, "current_user", SimpleNamespace(id=9102))
    monkeypatch.setattr(agent_module, "_agent_scope_resolver", lambda: SimpleNamespace(resolve=lambda scope, uid: scope))
    monkeypatch.setattr(agent_module.ProblemAnalyzer, "analyze", lambda self, problem, scope=None: {})
    app = Flask(__name__)
    try:
        with app.test_request_context(
            "/api/agent/sessions", method="POST",
            json={"scene": "anomaly_auto", "problem": "forged proactive session"},
        ):
            response = agent_module.create_agent_session.__wrapped__()
        assert _status(response) == 400
        stored = store.get_session("session-1")
        assert {key: value for key, value in stored.items() if key != "updated_at"} == {
            key: value for key, value in existing_session.items() if key != "updated_at"
        }
        assert store.list_events("session-1", user_id=9101) == original_events
        assert database.count("agent_sessions") == 1
    finally:
        Database._instance = None
        db_module._db_instance = None
        Config.DB_FILE = original_db_file


def test_shared_proactive_feedback_requires_visibility_and_cannot_execute(tmp_path, monkeypatch):
    from services.agent_harness.evidence_hub import EvidenceHub

    original_db_file, database, store, session, _ = _setup_shared_proactive_session(tmp_path)
    monkeypatch.setattr(agent_module, "get_agent_session_store", lambda **kwargs: store)
    monkeypatch.setattr(agent_module, "current_user", SimpleNamespace(id=9102))
    hub = EvidenceHub(database=database, session_store=store)
    monkeypatch.setattr("services.agent_harness.evidence_hub.get_evidence_hub", lambda **kwargs: hub)
    app = Flask(__name__)
    payload = {"summary": "authorized external analysis", "supporting_evidence_ids": ["ev-shared"]}
    try:
        with app.test_request_context(
            f"/api/agent/sessions/{session['id']}/feedback", method="POST", json=payload,
        ):
            response = agent_module.submit_session_analysis_feedback.__wrapped__(session["id"])
        assert _status(response) == 200
        assert _response(response).get_json()["verified_evidence_ids"] == ["ev-shared"]
        assert database.fetch_one(
            "SELECT COUNT(*) AS count FROM task_logs WHERE id = ?", ("run-ev-shared",),
        )["count"] == 0

        database.execute("DELETE FROM user_namespaces WHERE user_id = 9102")
        with app.test_request_context(
            f"/api/agent/sessions/{session['id']}/feedback", method="POST", json=payload,
        ):
            response = agent_module.submit_session_analysis_feedback.__wrapped__(session["id"])
        assert _status(response) == 404
    finally:
        Database._instance = None
        db_module._db_instance = None
        Config.DB_FILE = original_db_file


def test_shared_proactive_session_write_endpoints_remain_owner_only(tmp_path, monkeypatch):
    original_db_file, database, store, session, report = _setup_shared_proactive_session(tmp_path)
    monkeypatch.setattr(agent_module, "get_agent_session_store", lambda **kwargs: store)
    monkeypatch.setattr(agent_module, "current_user", SimpleNamespace(id=9102))
    app = Flask(__name__)
    write_calls = (
        ("correlate", agent_module.correlate_agent_session, (session["id"],), f"/api/agent/sessions/{session['id']}/correlate"),
        ("report", agent_module.create_agent_report, (session["id"],), f"/api/agent/sessions/{session['id']}/report"),
        ("regenerate", agent_module.regenerate_agent_report, (session["id"],), f"/api/agent/sessions/{session['id']}/report/regenerate"),
        ("promote", agent_module.promote_agent_case, (session["id"],), f"/api/agent/sessions/{session['id']}/promote-case"),
        ("memory", agent_module.append_agent_memory_candidates, (session["id"],), f"/api/agent/sessions/{session['id']}/memory-candidates"),
    )
    try:
        for name, endpoint, args, path in write_calls:
            with app.test_request_context(path, method="POST", json={}):
                response = endpoint.__wrapped__(*args)
            assert _status(response) == 404, f"{name}: {path}"
        assert database.fetch_one(
            "SELECT COUNT(*) AS count FROM diagnosis_reports WHERE session_id = ?",
            (session["id"],),
        )["count"] == 1
    finally:
        Database._instance = None
        db_module._db_instance = None
        Config.DB_FILE = original_db_file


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
