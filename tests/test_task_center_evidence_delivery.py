import json
import sqlite3
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone

import pytest

from models.db import db
from services.agent_harness.evidence_delivery import (
    EvidenceDeliveryService,
    get_evidence_delivery_service,
    stop_evidence_delivery_service,
)

pytestmark = pytest.mark.usefixtures("conformant_database")


def _payload(**values):
    payload = {"artifacts": [], "summary": {}}
    payload.update(values)
    return payload


def _insert_pending(run_id="run-1", status="success", **delivery):
    payload = _payload(_evidence_delivery="pending")
    payload.update(delivery)
    db.execute(
        "INSERT INTO task_logs (id, user_id, status, execution_type, target_json, params_json, "
        "result_json, started_at, finished_at) VALUES (?, 11, ?, 'script', ?, '{}', ?, "
        "'2026-11-28T00:00:00', '2026-11-28T00:00:01')",
        (run_id, status, '{"cluster_name":"prod","namespace":"orders","pod_name":"orders-1"}',
         json.dumps(payload)),
    )


def _state(run_id="run-1"):
    return json.loads(db.fetch_one("SELECT result_json FROM task_logs WHERE id = ?", (run_id,))["result_json"])


class _Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


class _Hub:
    def __init__(self):
        self.calls = []
        self.fail = True

    def ingest_task_run(self, record):
        self.calls.append(record["id"])
        if self.fail:
            raise RuntimeError("sensitive failure detail must not be persisted")
        return {"session_id": "s", "primary_evidence_id": "ev-1", "evidence_ids": ["ev-1"]}


def test_retry_delays_and_dead_letter_budget():
    _insert_pending()
    clock = _Clock()
    hub = _Hub()
    service = EvidenceDeliveryService(db, clock=clock, hub_factory=lambda database: hub)

    for attempt, delay in enumerate((5, 15, 45, 135, 405), start=1):
        assert service.deliver_once("run-1")["delivery_state"] == "pending"
        state = _state()
        assert state["delivery_attempt_count"] == attempt
        assert state["delivery_next_retry_at"] == clock.now + delay
        assert "sensitive" not in state.get("delivery_last_error", "")
        assert service.deliver_once("run-1")["delivery_state"] == "not_due"
        clock.now += delay

    assert service.deliver_once("run-1")["delivery_state"] == "dead_letter"
    assert len(hub.calls) == 6
    assert _state()["delivery_attempt_count"] == 6
    clock.now += 1000
    assert service.deliver_once("run-1")["delivery_state"] == "dead_letter"
    assert len(hub.calls) == 6


def test_unexpired_lease_prevents_concurrent_delivery():
    _insert_pending()
    clock = _Clock()
    service = EvidenceDeliveryService(db, clock=clock, hub_factory=lambda database: _Hub())
    service.claim("run-1")
    assert service.deliver_once("run-1")["delivery_state"] == "not_due"
    clock.now += 30
    assert service.deliver_once("run-1")["delivery_state"] == "pending"


def test_concurrent_claim_allows_only_one_real_delivery():
    _insert_pending()
    clock = _Clock()
    hub = _Hub()
    service = EvidenceDeliveryService(db, clock=clock, hub_factory=lambda database: hub)
    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(lambda _: service.deliver_once("run-1"), range(4)))
    assert len(hub.calls) == 1
    assert sum(item["delivery_state"] == "pending" for item in results) == 1


def test_singleton_shutdown_stops_worker_and_allows_clean_restart():
    service = get_evidence_delivery_service(db)
    assert service._thread.is_alive()
    assert get_evidence_delivery_service(db) is service

    assert stop_evidence_delivery_service(db) is True
    assert not service._thread.is_alive()
    assert stop_evidence_delivery_service(db) is False

    restarted = get_evidence_delivery_service(db)
    assert restarted is not service
    assert restarted._thread.is_alive()
    stop_evidence_delivery_service(db)


def test_worker_stop_joins_background_thread():
    service = EvidenceDeliveryService(db, clock=_Clock(), hub_factory=lambda database: _Hub())
    service.start()
    thread = service._thread
    assert thread.is_alive()
    service.stop()
    assert not thread.is_alive()
    assert service._stop_event.is_set()


def test_worker_stop_waits_for_in_flight_ingest_to_finish():
    release = threading.Event()
    entered = threading.Event()

    class SlowHub:
        def ingest_task_run(self, record):
            entered.set()
            release.wait(5.5)
            return {"session_id": "s", "primary_evidence_id": "ev-1", "evidence_ids": ["ev-1"]}

    _insert_pending()
    service = EvidenceDeliveryService(db, clock=_Clock(), hub_factory=lambda database: SlowHub())
    service._thread = threading.Thread(target=service._run_once, daemon=True)
    service._thread.start()
    assert entered.wait(2)

    try:
        service.stop()
        assert not service._thread.is_alive()
        assert _state()["delivery_state"] == "delivered"
    finally:
        release.set()
        service._thread.join(timeout=2)


def test_successful_redelivery_marks_delivered():
    _insert_pending(delivery_attempt_count=1, delivery_next_retry_at=0)
    hub = _Hub()
    hub.fail = False
    service = EvidenceDeliveryService(db, clock=_Clock(), hub_factory=lambda database: hub)
    assert service.deliver_once("run-1")["delivery_state"] == "delivered"
    state = _state()
    assert state["delivery_lease_owner"] == ""
    assert state["_evidence_delivery_result"]["primary_evidence_id"] == "ev-1"


def test_redrive_requires_reason_and_preserves_cycle_history():
    _insert_pending(
        delivery_state="dead_letter", delivery_cycle=1,
        delivery_attempt_count=6, delivery_next_retry_at=0,
    )
    service = EvidenceDeliveryService(db, clock=_Clock(), hub_factory=lambda database: _Hub())
    with pytest.raises(ValueError, match="reason"):
        service.redrive("run-1", operator_id=1, reason=" ")
    service.redrive("run-1", operator_id=1, reason="operator verified downstream")
    state = _state()
    assert state["delivery_state"] == "pending"
    assert state["delivery_cycle"] == 2
    assert state["delivery_attempt_count"] == 0
    assert state["redrive_history"][0]["reason"] == "operator verified downstream"
    assert state["delivery_cycles"][0]["attempt_count"] == 6
    assert state["delivery_cycles"][0]["state"] == "dead_letter"


def test_reconcile_only_recovers_stale_terminal_runs_without_resetting_budget():
    _insert_pending("stale", delivery_attempt_count=1, delivery_next_retry_at=2000)
    _insert_pending("fresh", delivery_attempt_count=1, delivery_next_retry_at=2000)
    db.execute(
        "UPDATE task_logs SET finished_at = ? WHERE id = 'fresh'",
        (datetime.now(timezone.utc).isoformat(),),
    )
    clock = _Clock()
    clock.now = datetime(2026, 11, 28, tzinfo=timezone.utc).timestamp()
    db.execute(
        "UPDATE task_logs SET finished_at = ? WHERE id = 'stale'",
        (datetime.fromtimestamp(clock.now - 301, timezone.utc).isoformat(),),
    )
    hub = _Hub()
    service = EvidenceDeliveryService(db, clock=clock, hub_factory=lambda database: hub)
    assert service.reconcile_stale() == 1
    assert hub.calls == ["stale"]
    assert hub.calls == ["stale"]
    assert _state("stale")["delivery_attempt_count"] == 2
    assert _state("fresh")["delivery_attempt_count"] == 1


def test_reconcile_respects_retry_backoff_and_sqlite_timestamp_format():
    _insert_pending("stale", delivery_attempt_count=1, delivery_next_retry_at=0)
    _insert_pending("backoff", delivery_attempt_count=1, delivery_next_retry_at=9999999999)
    clock = _Clock()
    clock.now = datetime(2026, 11, 28, 0, 5, tzinfo=timezone.utc).timestamp()
    db.execute(
        "UPDATE task_logs SET finished_at = '2026-11-28 00:00:00' WHERE id IN ('stale', 'backoff')"
    )
    hub = _Hub()
    service = EvidenceDeliveryService(db, clock=clock, hub_factory=lambda database: hub)

    assert service.reconcile_stale() == 1
    assert hub.calls == ["stale"]
    assert _state("backoff")["delivery_attempt_count"] == 1


def test_missing_run_returns_not_found_without_inspecting_payload():
    service = EvidenceDeliveryService(db, clock=_Clock(), hub_factory=lambda database: _Hub())
    assert service.deliver_once("does-not-exist")["delivery_state"] == "not_found"


def test_redrive_rejects_pending_without_mutation():
    _insert_pending(delivery_state=None)
    service = EvidenceDeliveryService(db, clock=_Clock(), hub_factory=lambda database: _Hub())

    with pytest.raises(ValueError, match="only dead-letter"):
        service.redrive("run-1", operator_id=1, reason="not dead letter")

    state = _state()
    assert state.get("delivery_cycle", 1) == 1
    assert state["delivery_state"] is None
    assert state["_evidence_delivery"] == "pending"
    assert "redrive_history" not in state


def test_redrive_accepts_legacy_dead_letter_marker():
    _insert_pending(delivery_state=None, _evidence_delivery="dead_letter")
    service = EvidenceDeliveryService(db, clock=_Clock(), hub_factory=lambda database: _Hub())

    assert service.redrive("run-1", operator_id=1, reason="legacy marker")["delivery_cycle"] == 2
    state = _state()
    assert state["delivery_state"] == "pending"
    assert state["redrive_history"][0]["from_cycle"] == 1


def test_singleton_is_isolated_by_database_path(tmp_path, monkeypatch):
    from models.db import Database
    from services.agent_harness import evidence_delivery

    monkeypatch.setattr(evidence_delivery, "_delivery_services", {})
    monkeypatch.setattr(evidence_delivery.EvidenceDeliveryService, "start", lambda self: None)
    first = Database.for_path(tmp_path / "first.db")
    second = Database.for_path(tmp_path / "second.db")

    assert evidence_delivery.get_evidence_delivery_service(first) is not evidence_delivery.get_evidence_delivery_service(second)


def test_reconcile_uses_injected_clock_for_cutoff():
    _insert_pending("stale", delivery_attempt_count=1, delivery_next_retry_at=2000)
    _insert_pending("fresh", delivery_attempt_count=1, delivery_next_retry_at=2000)
    clock = _Clock()
    clock.now = datetime(2026, 11, 28, tzinfo=timezone.utc).timestamp()
    db.execute(
        "UPDATE task_logs SET finished_at = ? WHERE id = 'stale'",
        (datetime.fromtimestamp(clock.now - 301, timezone.utc).isoformat(),),
    )
    db.execute(
        "UPDATE task_logs SET finished_at = ? WHERE id = 'fresh'",
        (datetime.fromtimestamp(clock.now - 299, timezone.utc).isoformat(),),
    )
    hub = _Hub()
    service = EvidenceDeliveryService(db, clock=clock, hub_factory=lambda database: hub)

    assert service.reconcile_stale() == 1
    assert hub.calls == ["stale"]
    assert _state("fresh")["delivery_attempt_count"] == 1


def test_worker_skips_old_terminal_rows_and_isolates_malformed_results():
    for number in range(105):
        _insert_pending(f"old-{number}")
        db.execute("UPDATE task_logs SET result_json = ? WHERE id = ?", ('{"delivery_state":"delivered"}', f"old-{number}"))
    _insert_pending("broken")
    db.execute("UPDATE task_logs SET result_json = '{bad-json' WHERE id = 'broken'")
    _insert_pending("new-pending")
    hub = _Hub()
    hub.fail = False
    service = EvidenceDeliveryService(db, clock=_Clock(), hub_factory=lambda database: hub)

    service._run_once()

    assert hub.calls == ["new-pending"]
    assert _state("new-pending")["delivery_state"] == "delivered"


def test_slow_ingestion_renews_lease_and_blocks_overlapping_delivery():
    _insert_pending()
    entered = threading.Event()
    release = threading.Event()

    class SlowHub(_Hub):
        def ingest_task_run(self, record):
            entered.set()
            assert release.wait(2)
            return super().ingest_task_run(record)

    clock = _Clock()
    hub = SlowHub()
    hub.fail = False
    service = EvidenceDeliveryService(
        db, clock=clock, hub_factory=lambda database: hub, lease_seconds=0.03,
    )
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(service.deliver_once, "run-1")
        assert entered.wait(1)
        clock.now += 0.04
        deadline = time.monotonic() + 1
        while time.monotonic() < deadline:
            payload = json.loads(db.fetch_one("SELECT result_json FROM task_logs WHERE id = 'run-1'")["result_json"])
            if payload["delivery_lease_until"] > clock.now:
                break
            time.sleep(0.005)
        else:
            pytest.fail("delivery lease was not renewed during ingestion")
        assert service.deliver_once("run-1")["delivery_state"] == "not_due"
        release.set()
        assert future.result()["delivery_state"] == "delivered"
    assert hub.calls == ["run-1"]


def test_timeout_terminal_run_is_delivered():
    _insert_pending(status="timeout")
    hub = _Hub()
    hub.fail = False
    service = EvidenceDeliveryService(db, clock=_Clock(), hub_factory=lambda database: hub)

    assert service.deliver_once("run-1")["delivery_state"] == "delivered"
    assert hub.calls == ["run-1"]


def test_null_result_rows_do_not_starve_pending_queue():
    connection = sqlite3.connect(":memory:")
    connection.row_factory = sqlite3.Row
    connection.execute(
        "CREATE TABLE task_logs (id TEXT PRIMARY KEY, status TEXT, result_json TEXT, "
        "finished_at TEXT, created_at TEXT)"
    )
    connection.executemany(
        "INSERT INTO task_logs (id, status, result_json, finished_at, created_at) "
        "VALUES (?, 'success', NULL, '2026-11-28T00:00:01', '2026-11-28T00:00:00')",
        [(f"null-{number}",) for number in range(105)],
    )
    connection.execute(
        "INSERT INTO task_logs (id, status, result_json, finished_at, created_at) "
        "VALUES ('zzz-new-pending', 'success', ?, '2026-11-28T00:00:01', '2026-11-28T00:00:00')",
        (json.dumps(_payload(_evidence_delivery="pending")),),
    )
    connection.commit()

    class QueueDatabase:
        def fetch_all(self, sql, params=()):
            return connection.execute(sql, params).fetchall()

    service = EvidenceDeliveryService(
        QueueDatabase(), clock=_Clock(), hub_factory=lambda database: _Hub(),
    )

    assert [row["id"] for row in service._pending_rows()] == ["zzz-new-pending"]
    connection.close()


def test_nonterminal_and_governed_runs_are_not_delivered():
    _insert_pending(status="running")
    service = EvidenceDeliveryService(db, clock=_Clock(), hub_factory=lambda database: _Hub())
    assert service.deliver_once("run-1")["delivery_state"] == "ineligible"
    assert not db.fetch_one("SELECT id FROM agent_events WHERE run_id = 'run-1'")


def test_unmarked_and_governed_terminal_runs_are_not_delivered():
    _insert_pending("legacy", _evidence_delivery=None)
    _insert_pending("governed", _evidence_delivery="governed")
    hub = _Hub()
    service = EvidenceDeliveryService(db, clock=_Clock(), hub_factory=lambda database: hub)

    assert service.deliver_once("legacy")["delivery_state"] == "ineligible"
    assert service.deliver_once("governed")["delivery_state"] == "ineligible"
    assert hub.calls == []
