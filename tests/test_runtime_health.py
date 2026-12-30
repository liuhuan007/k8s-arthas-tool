import sqlite3
from types import SimpleNamespace
from unittest.mock import Mock

from models.db import Database
from services import runtime_health
from services.runtime_health import RuntimeHealth


def test_runtime_faults_and_recovery(conformant_database, tmp_path, monkeypatch, caplog):
    import server
    from services.startup_preflight import StartupState

    state = StartupState()
    state.begin()
    state.ready({})
    monkeypatch.setattr(server, "_startup_state", state)
    now = [0]
    scheduler = Mock(return_value=None)
    output = tmp_path / "output"
    output.mkdir()
    db = Database.for_path(conformant_database)
    monitor = RuntimeHealth(lambda: db, output, scheduler, lambda: now[0])
    monkeypatch.setattr(server, "_runtime_health", monitor)
    client = server.app.test_client()

    def probe(reason=None):
        now[0] += 5
        response = client.get("/api/health?details=1")
        assert response.status_code == (503 if reason else 200)
        assert response.json["issues"] == ([reason] if reason else [])
        assert str(tmp_path) not in response.get_data(as_text=True)
        if reason:
            assert response.json["status"] == "degraded"
            assert response.json["reason_code"] == reason
            assert client.get("/api/live").json["status"] == "alive"
        return response.json

    last = probe()["last_success_at"]
    assert last
    conn = sqlite3.connect(conformant_database)
    try:
        conn.execute("BEGIN IMMEDIATE")
        assert client.get("/api/health").status_code == 200
        scheduler.assert_called_once()
        assert probe("database_busy")["last_success_at"] == last
        probe("database_busy")
        assert caplog.text.count("database_busy") == 1
    finally:
        conn.close()
    probe()
    backup = conformant_database.rename(tmp_path / "backup")
    probe("database_unreadable")
    assert not conformant_database.exists()
    conformant_database.write_bytes(b"broken sqlite file" * 100)
    probe("database_unreadable")
    backup.replace(conformant_database)
    probe()
    with monkeypatch.context() as patch:
        real = runtime_health.shutil.disk_usage
        patch.setattr(runtime_health.shutil, "disk_usage",
                      lambda p: SimpleNamespace(free=1) if p == output else real(p))
        probe("output_disk_low")
    output.rmdir()
    probe("output_unwritable")
    output.mkdir()
    scheduler.return_value = "scheduler_stopped"
    probe("scheduler_stopped")
    scheduler.return_value = None
    probe()


def test_scheduler_stall_and_stop(monkeypatch):
    from api import task_center as tc
    thread = Mock()
    monkeypatch.setattr(tc, "_scheduler_thread", thread)
    monkeypatch.setattr(tc, "_scheduler_last_success", tc.time.monotonic() - 60)
    assert tc.scheduler_problem() == "scheduler_stalled"
    monkeypatch.setattr(tc, "_scheduler_last_success", tc.time.monotonic())
    assert tc.scheduler_problem() is None
    thread.is_alive.return_value = False
    assert tc.scheduler_problem() == "scheduler_stopped"


def test_no_worker_on_low_disk(tmp_path, monkeypatch):
    from services.profiler_service import ProfilerService
    service = ProfilerService()
    service.db = Mock()
    service.db.fetch_one.return_value = dict(status="pending", cluster_name="c", namespace="n", pod_name="p")
    service.output_root = tmp_path
    service._start_reserved = Mock()
    monkeypatch.setattr(runtime_health.shutil, "disk_usage", lambda p: SimpleNamespace(free=1))
    assert service.start_task("sample", object())["message"] == "output_disk_low"
    service._start_reserved.assert_not_called()
    assert service.db.update.call_args.args[1]["status"] == "failed"


def test_startup_recovery_retries_and_reports_persistent_failure(monkeypatch):
    from api import task_center as tc
    monkeypatch.setattr(tc, "_recovery_problem", None)
    monkeypatch.setattr(tc, "_recovery_finished", __import__("threading").Event())
    monkeypatch.setattr(tc.time, "sleep", Mock())
    attempt = Mock(side_effect=[sqlite3.OperationalError("busy"), {"failed": 0}])
    monkeypatch.setattr(tc, "reconcile_profiler_runs", attempt)
    tc._reconcile_profiler_runs_on_startup()
    assert attempt.call_count == 2 and tc._recovery_problem is None
    assert tc._recovery_finished.is_set()
    attempt.side_effect = sqlite3.OperationalError("unavailable")
    tc._recovery_finished.clear()
    tc._reconcile_profiler_runs_on_startup()
    assert attempt.call_count == 5 and tc._recovery_problem == "sampling_recovery_failed"
    assert tc._recovery_finished.is_set()
