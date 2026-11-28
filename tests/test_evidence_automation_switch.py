import json
from types import SimpleNamespace

import pytest

import services.anomaly_detector as detector_module
from services.agent_harness.evidence_delivery import EvidenceDeliveryService
from services.anomaly_detector import AnomalyDetector


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (None, True),
        ("1", True),
        ("true", True),
        ("YES", True),
        ("on", True),
        ("0", False),
        ("false", False),
        ("no", False),
        ("off", False),
        ("invalid", False),
        ("", False),
    ],
)
def test_evidence_automation_switch_parses_fail_closed(monkeypatch, value, expected):
    from services.agent_harness.runtime_config import evidence_automation_enabled

    if value is None:
        monkeypatch.delenv("EVIDENCE_AUTOMATION_ENABLED", raising=False)
    else:
        monkeypatch.setenv("EVIDENCE_AUTOMATION_ENABLED", value)

    assert evidence_automation_enabled() is expected


def test_disabled_switch_does_not_queue_ordinary_task_evidence(monkeypatch):
    from api.task_center import _prepare_evidence_delivery

    monkeypatch.setenv("EVIDENCE_AUTOMATION_ENABLED", "0")
    payload = {"summary": {"stdout": "done"}}

    assert _prepare_evidence_delivery(payload) == {"summary": {"stdout": "done"}}


def test_disabled_switch_preserves_governed_evidence_marker(monkeypatch):
    from api.task_center import _prepare_evidence_delivery, governed_agent_execution

    monkeypatch.setenv("EVIDENCE_AUTOMATION_ENABLED", "0")
    payload = {"summary": {"stdout": "done"}}

    with governed_agent_execution():
        prepared = _prepare_evidence_delivery(payload)

    assert prepared["_evidence_delivery"] == "governed"
    assert prepared["delivery_state"] == "governed"


def test_disabled_switch_does_not_schedule_proactive_triage(monkeypatch):
    monkeypatch.setenv("EVIDENCE_AUTOMATION_ENABLED", "0")
    monkeypatch.setattr(
        detector_module.threading,
        "Thread",
        lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("thread started")),
    )
    detector = AnomalyDetector(db=SimpleNamespace())

    detector._schedule_proactive_triage(
        event_id=1,
        cluster="prod",
        namespace="orders",
        pod="orders-1",
        rule_name="cpu_high",
        severity="warning",
        message="cpu > 90%",
        metrics_json={
            "events": [{"uid": "event-1", "type": "Warning", "reason": "BackOff"}],
        },
    )

    assert detector._auto_triage_pending == {}
    assert detector._auto_triage_history == {}


def test_disabled_switch_stops_automatic_worker_iteration(monkeypatch):
    monkeypatch.setenv("EVIDENCE_AUTOMATION_ENABLED", "0")
    calls = []

    class UnavailableDatabase:
        def fetch_all(self, *args, **kwargs):
            calls.append("fetch_all")
            return []

    service = EvidenceDeliveryService(UnavailableDatabase(), hub_factory=lambda database: None)

    service._run_once()

    assert calls == []


def test_reenabled_switch_starts_existing_unstarted_delivery_singleton(monkeypatch, tmp_path):
    from models.db import Database
    from services.agent_harness.evidence_delivery import (
        get_evidence_delivery_service,
        stop_evidence_delivery_service,
    )

    database = Database.for_path(tmp_path / "switch.db")
    monkeypatch.setenv("EVIDENCE_AUTOMATION_ENABLED", "0")
    service = get_evidence_delivery_service(database)
    try:
        assert service._thread is None
        monkeypatch.setenv("EVIDENCE_AUTOMATION_ENABLED", "1")
        assert get_evidence_delivery_service(database) is service
        assert service._thread.is_alive()
    finally:
        stop_evidence_delivery_service(database)


def test_disabled_switch_rejects_direct_proactive_hub_call(monkeypatch):
    from services.agent_harness.evidence_hub import EvidenceHub

    monkeypatch.setenv("EVIDENCE_AUTOMATION_ENABLED", "0")
    hub = EvidenceHub.__new__(EvidenceHub)

    with pytest.raises(RuntimeError, match="disabled"):
        hub.trigger_proactive_triage(
            event_id=1,
            cluster="prod",
            namespace="orders",
            pod="orders-1",
            rule_name="cpu_high",
            severity="warning",
            message="cpu > 90%",
            signal_type="event",
            signal_id="event-1",
        )


def test_disabled_switch_keeps_pending_batch_without_cooldown(monkeypatch):
    from services.agent_harness import evidence_hub
    from services.anomaly_detector import AnomalyDetector

    monkeypatch.delenv("EVIDENCE_AUTOMATION_ENABLED", raising=False)
    targets = []
    monkeypatch.setattr(
        detector_module.threading,
        "Thread",
        lambda *, target, daemon, name: targets.append(target) or SimpleNamespace(start=lambda: None),
    )
    calls = []

    def unavailable_database():
        calls.append("database")
        raise AssertionError("disabled automation accessed the database")

    def unavailable_hub(*, database):
        calls.append("hub")
        raise AssertionError("disabled automation accessed EvidenceHub")

    monkeypatch.setattr(evidence_hub, "get_evidence_hub", unavailable_hub)
    detector = AnomalyDetector(db=SimpleNamespace())
    monkeypatch.setattr(detector, "_get_db", unavailable_database)
    detector._schedule_proactive_triage(
        event_id=1,
        cluster="prod",
        namespace="orders",
        pod="orders-1",
        rule_name="cpu_high",
        severity="warning",
        message="cpu > 90%",
        metrics_json={"events": [{"uid": "event-1", "type": "Warning", "reason": "BackOff"}]},
    )
    assert len(detector._auto_triage_pending) == 1

    monkeypatch.setenv("EVIDENCE_AUTOMATION_ENABLED", "0")
    targets[0]()

    batch = next(iter(detector._auto_triage_pending.values()))
    assert batch["worker_running"] is False
    assert detector._auto_triage_history == {}
    assert detector._auto_triage_sessions == {}
    assert calls == []


def test_disabled_switch_does_not_start_delivery_worker(monkeypatch, tmp_path):
    from models.db import Database
    from services.agent_harness.evidence_delivery import (
        get_evidence_delivery_service,
        stop_evidence_delivery_service,
    )

    monkeypatch.setenv("EVIDENCE_AUTOMATION_ENABLED", "0")
    database = Database.for_path(tmp_path / "switch.db")

    service = get_evidence_delivery_service(database)
    try:
        assert service._thread is None
    finally:
        stop_evidence_delivery_service(database)


def test_disabled_switch_preserves_database_evidence_and_delivery_rows(monkeypatch, tmp_path):
    from models.db import Database
    from services.agent_harness.contracts import AgentEvent, DiagnosisScope
    from services.agent_harness.evidence_hub import EvidenceHub
    from services.agent_harness.session_store import AgentSessionStore

    monkeypatch.setenv("ADMIN_PASSWORD", "phase1-test-password")
    database = Database.for_path(tmp_path / "disabled-side-effects.db")
    database.initialize()
    database.execute(
        "INSERT INTO users (id, username, password_hash, role, status) VALUES (?, ?, ?, ?, ?)",
        (7101, "phase1-existing-user", "not-a-real-hash", "admin", "active"),
    )
    store = AgentSessionStore(database=database)
    session = store.create_session(
        7101,
        "diagnosis",
        DiagnosisScope(
            scope_type="pod",
            cluster_name="prod",
            namespace="orders",
            pod_name="orders-1",
        ),
        "existing evidence",
        session_id="existing-session",
    )
    store.append_event(
        session["id"],
        AgentEvent(
            "evidence",
            {
                "evidence_items": [
                    {"evidence_id": "existing-evidence", "evidence_type": "pod_snapshot", "summary": "keep"}
                ],
                "run_id": "existing-governed-run",
                "status": "success",
            },
            status="completed",
            run_id="existing-governed-run",
        ),
        user_id=7101,
    )
    for run_id, state in (("pending-run", "pending"), ("governed-run", "governed")):
        database.execute(
            "INSERT INTO task_logs (id, user_id, status, execution_mode, execution_type, result_json) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (run_id, 7101, "success", "manual", "script", json.dumps({
                "_evidence_delivery": state,
                "delivery_state": state,
            })),
        )

    def snapshot():
        with database.connection() as connection:
            return {
                "users": [dict(row) for row in connection.execute(
                    "SELECT * FROM users ORDER BY id"
                ).fetchall()],
                "sessions": [dict(row) for row in connection.execute(
                    "SELECT * FROM agent_sessions ORDER BY id"
                ).fetchall()],
                "events": [dict(row) for row in connection.execute(
                    "SELECT * FROM agent_events ORDER BY id"
                ).fetchall()],
                "runs": [dict(row) for row in connection.execute(
                    "SELECT id, status, result_json FROM task_logs ORDER BY id"
                ).fetchall()],
            }

    before = snapshot()
    monkeypatch.setenv("EVIDENCE_AUTOMATION_ENABLED", "off")
    hub = EvidenceHub(database=database, session_store=store)

    with pytest.raises(RuntimeError, match="disabled"):
        hub.trigger_proactive_triage(
            event_id=1,
            cluster="prod",
            namespace="orders",
            pod="orders-1",
            rule_name="cpu_high",
            severity="warning",
            message="cpu > 90%",
            signal_type="event",
            signal_id="disabled-event",
        )

    assert snapshot() == before
    assert not database.exists("users", "username = ?", ("system:proactive-diagnosis",))
    bundle = hub.get_evidence_bundle("existing-session", 7101)
    assert bundle["evidence_ids"] == ["existing-evidence"]
