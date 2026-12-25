import json
from types import SimpleNamespace

import pytest
from flask import Flask

from services.agent_harness.evidence_hub import EvidenceHub
from services.agent_harness.session_store import AgentSessionStore
from models.db import db

pytestmark = pytest.mark.usefixtures("conformant_database")

USER_ID = 11


def _run(**overrides):
    value = {
        "id": "run-1",
        "user_id": USER_ID,
        "status": "success",
        "target_json": '{"cluster_name":"prod","namespace":"orders","pod_name":"orders-1"}',
        "result_json": '{"artifacts":[]}',
        "execution_type": "script",
        "exit_code": 0,
        "started_at": "2026-11-28T00:00:00",
        "finished_at": "2026-11-28T00:00:01",
    }
    value.update(overrides)
    return value


@pytest.fixture
def store():
    db.execute(
        "INSERT OR IGNORE INTO users (id, username, password_hash, role) VALUES (?, ?, ?, ?)",
        (USER_ID, "pytest-user", "x", "user"),
    )
    return AgentSessionStore(database=db)


def test_ingest_task_run_creates_task_run_evidence(store):
    hub = EvidenceHub(session_store=store, database=db)
    result = hub.ingest_task_run(_run())
    assert result["delivery_status"] == "delivered"
    assert result["primary_evidence_id"].startswith("ev-")
    assert result["evidence_ids"] == [result["primary_evidence_id"]]
    bundle = hub.get_evidence_bundle(result["session_id"], USER_ID)
    item = bundle["evidence_items"][0]
    assert item["evidence_type"] == "task_run"
    assert item["run_id"] == "run-1"
    assert item["plan_id"] == item["action_id"] == ""
    assert bundle["scope"]["pod_name"] == "orders-1"


def test_ingest_real_task_result_payload_delivers_without_reading_streams(store, tmp_path, monkeypatch):
    from services.run_log_store import RunLogStore, build_result_payload

    monkeypatch.chdir(tmp_path)
    result = build_result_payload(
        RunLogStore(tmp_path / "task-logs"), "run-1", status="success",
        stdout="CPU samples collected", stderr="warning: partial cache", exit_code=0,
    )
    hub = EvidenceHub(session_store=store, database=db)
    delivered = hub.ingest_task_run(_run(result_json=json.dumps(result)))

    assert delivered["delivery_status"] == "delivered"
    bundle = hub.get_evidence_bundle(delivered["session_id"], USER_ID)
    assert bundle["evidence_items"][0]["evidence_type"] == "task_run"
    assert "CPU samples collected" not in json.dumps(bundle)
    assert "partial cache" not in json.dumps(bundle)


def test_ingest_timeout_task_run_delivers_terminal_evidence(store):
    hub = EvidenceHub(session_store=store, database=db)
    delivered = hub.ingest_task_run(_run(status="timeout"))

    assert delivered["delivery_status"] == "delivered"
    bundle = hub.get_evidence_bundle(delivered["session_id"], USER_ID)
    assert bundle["evidence_items"][0]["status"] == "timeout"


@pytest.mark.parametrize("status", ["succeeded", "completed", "error"])
def test_ingest_supported_terminal_statuses_normalizes_evidence_status(store, status):
    hub = EvidenceHub(session_store=store, database=db)
    delivered = hub.ingest_task_run(_run(status=status))

    assert delivered["delivery_status"] == "delivered"
    bundle = hub.get_evidence_bundle(delivered["session_id"], USER_ID)
    expected = "success" if status in {"succeeded", "completed"} else "failed"
    assert bundle["evidence_items"][0]["status"] == expected


def test_ingest_task_run_is_idempotent(store):
    hub = EvidenceHub(session_store=store, database=db)
    first = hub.ingest_task_run(_run())
    second = hub.ingest_task_run(_run())
    assert first == second
    events = store.list_events(first["session_id"], user_id=USER_ID)
    assert len([event for event in events if event.get("run_id") == "run-1"]) == 1


def test_ingest_task_run_rejects_nonterminal_status(store):
    hub = EvidenceHub(session_store=store, database=db)
    with pytest.raises(ValueError, match="terminal"):
        hub.ingest_task_run(_run(status="running"))


def test_ingest_task_run_requires_authoritative_id(store):
    hub = EvidenceHub(session_store=store, database=db)
    with pytest.raises(ValueError, match="run_id"):
        hub.ingest_task_run(_run(id=""))


def _insert_run(run_id="run-1"):
    db.execute(
        "INSERT INTO task_logs (id, user_id, status, execution_type, target_json, params_json, "
        "started_at, finished_at) VALUES (?, ?, 'running', 'script', ?, '{}', "
        "'2026-11-28T00:00:00', '2026-11-28T00:00:01')",
        (run_id, USER_ID, _run()["target_json"]),
    )


def _finish_result():
    return {
        "status": "success",
        "exit_code": 0,
        "duration_ms": 5,
        "error_message": "",
        "stdout": "",
        "stderr": "",
        "artifacts": [],
    }


@pytest.fixture
def finish_hook(monkeypatch):
    from api import task_center

    monkeypatch.setattr(
        task_center,
        "_task_result_payload",
        lambda *args, **kwargs: {"artifacts": [], "log_ref": {"path": ""}},
    )
    monkeypatch.setattr(
        "services.agent_harness.evidence_hub.get_evidence_hub",
        lambda **kwargs: EvidenceHub(session_store=AgentSessionStore(database=db), database=db),
    )
    return task_center


def test_concurrent_terminal_commit_updates_status_and_delivery_marker_atomically():
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    from api import task_center

    _insert_run("run-race")
    barrier = Barrier(6)
    statuses = ["success", "failed", "error", "cancelled", "timeout", "completed"]

    def finish(status):
        barrier.wait(timeout=5)
        return task_center._commit_terminal_task_log(
            "run-race",
            {"status": status},
            {"artifacts": [], "summary": {"status": status}},
        )

    with ThreadPoolExecutor(max_workers=len(statuses)) as pool:
        results = list(pool.map(finish, statuses))

    assert sum(changed for _, changed in results) == 1
    row = db.fetch_one("SELECT * FROM task_logs WHERE id = 'run-race'")
    assert row["status"] in statuses
    payload = json.loads(row["result_json"])
    assert payload["summary"]["status"] == row["status"]
    assert payload["_evidence_delivery"] == "pending"
    assert payload["delivery_state"] == "pending"
    assert payload["delivery_attempt_count"] == 0
    assert all(record["status"] == row["status"] for record, _ in results)


def test_finish_run_marks_evidence_delivered(store, finish_hook):
    _insert_run()
    row = finish_hook._finish_run_record("run-1", _finish_result())
    delivery = row["result_json"]
    assert "delivered" in delivery
    result = store.get_session(
        db.fetch_one("SELECT session_id FROM agent_events WHERE run_id = 'run-1'")["session_id"],
        user_id=USER_ID,
    )
    assert result["id"]


def test_finish_run_keeps_pending_when_evidence_delivery_fails(store, finish_hook, monkeypatch):
    _insert_run()

    class BrokenHub:
        def ingest_task_run(self, run_record):
            raise RuntimeError("delivery unavailable")

    monkeypatch.setattr(
        "services.agent_harness.evidence_hub.get_evidence_hub", lambda **kwargs: BrokenHub()
    )
    row = finish_hook._finish_run_record("run-1", _finish_result())
    assert row["status"] == "success"
    assert '"pending"' in row["result_json"]


def test_create_failed_task_log_delivers_failed_task_run_evidence(store, finish_hook):
    run_id = finish_hook._create_failed_task_log(None, USER_ID, "manual", "preflight denied")

    row = db.fetch_one("SELECT * FROM task_logs WHERE id = ?", (run_id,))
    assert run_id
    assert row["status"] == "failed"
    assert row["error_message"] == "preflight denied"
    assert '"delivered"' in row["result_json"]
    event = db.fetch_one("SELECT session_id FROM agent_events WHERE run_id = ?", (run_id,))
    assert event
    bundle = EvidenceHub(session_store=store, database=db).get_evidence_bundle(
        event["session_id"], USER_ID
    )
    item = bundle["evidence_items"][0]
    assert item["evidence_type"] == "task_run"
    assert item["run_id"] == run_id
    assert item["status"] == "failed"
    assert bundle["scope"]["scope_type"] == "incident"
    assert bundle["scope"]["incident_id"]


def test_create_failed_task_log_keeps_failed_when_evidence_delivery_raises(
    store, finish_hook, monkeypatch
):
    class BrokenHub:
        def ingest_task_run(self, run_record):
            raise RuntimeError("delivery unavailable")

    monkeypatch.setattr(
        "services.agent_harness.evidence_hub.get_evidence_hub", lambda **kwargs: BrokenHub()
    )
    run_id = finish_hook._create_failed_task_log(None, USER_ID, "manual", "preflight denied")

    row = db.fetch_one("SELECT * FROM task_logs WHERE id = ?", (run_id,))
    assert row["status"] == "failed"
    assert row["error_message"] == "preflight denied"
    assert '"pending"' in row["result_json"]
    assert not db.fetch_one("SELECT id FROM agent_events WHERE run_id = ?", (run_id,))


def test_finish_run_skips_duplicate_governed_agent_evidence(store, finish_hook, monkeypatch):
    _insert_run()

    class UnexpectedHub:
        def ingest_task_run(self, run_record):
            raise AssertionError("governed agent evidence must not be ingested twice")

    monkeypatch.setattr(
        "services.agent_harness.evidence_hub.get_evidence_hub", lambda **kwargs: UnexpectedHub()
    )
    with finish_hook.governed_agent_execution():
        row = finish_hook._finish_run_record("run-1", _finish_result())
    assert row["status"] == "success"


def _insert_diagnosis_run(run_id="diagnosis-1"):
    db.execute(
        "INSERT INTO task_logs (id, user_id, status, execution_type, target_json, params_json, "
        "result_json, started_at) VALUES (?, ?, 'running', 'diagnosis', ?, '{}', '{}', ?)",
        (run_id, USER_ID, _run()["target_json"], "2026-11-28T00:00:00"),
    )


def test_immediate_diagnosis_success_delivers_terminal_evidence(store, finish_hook):
    _insert_diagnosis_run()
    row = finish_hook._update_task_log_success(
        "diagnosis-1", {**_finish_result(), "summary": {"stdout": "done"}}
    )
    assert row["status"] == "success"
    assert db.fetch_one("SELECT session_id FROM agent_events WHERE run_id = 'diagnosis-1'")


def test_immediate_diagnosis_failure_delivers_terminal_evidence(store, finish_hook):
    _insert_diagnosis_run()
    row = finish_hook._update_task_log_failed("diagnosis-1", RuntimeError("boom"))
    assert row["status"] == "failed"
    event = db.fetch_one("SELECT session_id FROM agent_events WHERE run_id = 'diagnosis-1'")
    assert event
    bundle = EvidenceHub(session_store=store, database=db).get_evidence_bundle(
        event["session_id"], USER_ID
    )
    assert bundle["evidence_items"][0]["status"] == "failed"


def test_cancelled_run_delivers_terminal_evidence(store, finish_hook, monkeypatch):
    from api import task_center

    _insert_diagnosis_run()
    app = Flask(__name__)
    app.config.update(TESTING=True, LOGIN_DISABLED=True)
    app.register_blueprint(task_center.task_bp)
    monkeypatch.setattr(task_center, "current_user", SimpleNamespace(id=USER_ID, is_admin=False))
    monkeypatch.setattr(
        "backend.core.diagnosis_executor_pool.get_diagnosis_executor_pool",
        lambda: SimpleNamespace(cancel_execution=lambda run_id: None),
    )

    response = app.test_client().post("/api/tasks/runs/diagnosis-1/cancel")

    assert response.status_code == 200
    event = db.fetch_one("SELECT session_id FROM agent_events WHERE run_id = 'diagnosis-1'")
    assert event
    bundle = EvidenceHub(session_store=store, database=db).get_evidence_bundle(
        event["session_id"], USER_ID
    )
    assert bundle["evidence_items"][0]["status"] == "cancelled"

