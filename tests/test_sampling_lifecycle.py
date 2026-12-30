from concurrent.futures import ThreadPoolExecutor
from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from backend.core.connection import ArthasConnection
from services.profiler_service import ProfilerService


def target(pod="pod"):
    return SimpleNamespace(cluster_name="prod", namespace="orders", pod_name=pod,
                           container="app", arthas_http_port=8563, arthas_jar="arthas.jar")


@pytest.fixture
def bound(monkeypatch):
    conn = ArthasConnection(Mock(), target())
    conn.java_pid = 7
    conn._bound_jvm = ("u", 7, 321)
    conn.executor.get_pod_json.return_value = {
        "metadata": {"name": "pod", "namespace": "orders", "uid": "u"},
        "status": {"phase": "Running"},
    }
    stat = "7 (java worker) S " + "0 " * 18 + "321"
    conn.agent_mgr._exec = Mock(return_value=(0, stat, ""))
    conn.agent_mgr.ensure_agent_running = Mock()
    conn._release_port = Mock()

    def forward():
        conn.local_port = 12000
        conn._pf_proc = Mock()
        conn._pf_proc.poll.return_value = None
        return True, ""

    conn._start_port_forward = Mock(side_effect=forward)
    monkeypatch.setattr("backend.core.arthas_client.ArthasHttpClient", Mock())
    return conn


@pytest.mark.parametrize("fault", ["changed_uid", "changed_ticks", "changed_owner", "dead_forward"])
def test_pinned_command_revalidates_live_target(bound, fault):
    assert bound.ensure_jvm_transport()
    identity = bound.profiler_identity()
    client = bound.client
    if fault == "changed_uid":
        bound.executor.get_pod_json.return_value["metadata"]["uid"] = "replacement"
    elif fault == "changed_ticks":
        bound._jvm_identity = Mock(return_value=("u", 7, 322))
    elif fault == "changed_owner":
        bound.agent_mgr.http_owner_identity = Mock(return_value=(8, 321))
    else:
        bound._pf_proc.poll.return_value = 1
    with pytest.raises(RuntimeError, match="sampling_transport_changed"):
        with bound.pinned_sampling_transport(client, identity):
            client.exec_once("profiler start")
    client.exec_once.assert_not_called()
    bound._start_port_forward.assert_called_once()


def test_initial_connection_rejects_jvm_replaced_during_forward(bound):
    bound._bound_jvm = None
    bound._pod_connected = True
    bound.agent_mgr.ensure_agent_running.return_value = (True, "ready")
    bound.agent_mgr._pid = 7
    bound._jvm_identity = Mock(side_effect=[("u", 7, 321), ("u", 7, 322)])
    assert not bound.connect_arthas()[0]
    assert bound._bound_jvm is bound.client is bound._pf_proc is None
    bound._release_port.assert_called_once_with(12000)


def test_single_exec_reads_exact_listener_and_start_ticks(bound):
    stat = "7 (java worker) with ) spaces) S " + "0 " * 18 + "321"
    probe = bound.agent_mgr._exec
    probe.return_value = (0, stat + "\n" + stat, "")
    assert bound._jvm_identity() == ("u", 7, 321)
    probe.assert_called_once()
    assert 'cat "$p/stat"' in probe.call_args.args[0]
    for invalid in [stat.replace("321", "0"), stat + "\n" + stat.replace("321", "322"),
                    stat + "\n" + stat.replace("7 (", "8 ("), stat + "\ntruncated", "7"]:
        probe.return_value = (0, invalid, "")
        assert bound._jvm_identity() is None
    probe.return_value = (1, stat, "")
    assert bound._jvm_identity() is None


def test_concurrent_recovery_rebuilds_only_one_tunnel(bound):
    with ThreadPoolExecutor(max_workers=4) as pool:
        assert all(pool.map(lambda _: bound.is_alive(), range(8)))
    bound._start_port_forward.assert_called_once()
    bound.agent_mgr.ensure_agent_running.assert_not_called()
    assert bound.client is bound.http_client
    bound.client.exec_once.assert_not_called()


@pytest.mark.parametrize("change", ["uid", "pid_reuse", "listener", "ambiguous", "missing", "during_forward"])
def test_changed_identity_fails_closed(bound, change):
    if change == "uid":
        bound.executor.get_pod_json.return_value["metadata"]["uid"] = "replacement"
    elif change == "pid_reuse":
        bound._bound_jvm = ("u", 7, 320)
    elif change == "during_forward":
        bound.agent_mgr.http_owner_identity = Mock(side_effect=[(7, 321), (8, 321)])
    else:
        bound.agent_mgr._exec = Mock(return_value=(0, {"listener": "8", "ambiguous": "7 8", "missing": ""}[change], ""))
    assert not bound.ensure_jvm_transport()
    assert bound.client is bound.http_client is None
    if change == "during_forward":
        bound._release_port.assert_called_once_with(12000)
    else:
        bound._start_port_forward.assert_not_called()


@pytest.mark.parametrize("timeout", [False, True])
def test_sampling_keeps_slot_until_worker_exits(conformant_database, tmp_path, timeout, monkeypatch):
    service = ProfilerService()
    service.output_root = tmp_path
    service._write_to_diagnosis_history = Mock()
    started, release = Event(), Event()

    def sample(**kwargs):
        started.set()
        assert release.wait(10)
        artifact = tmp_path / "sample.html"
        artifact.write_text("sample", encoding="utf-8")
        return {"status": "completed", "local_file": str(artifact)}

    workflow = Mock(logs=[])
    workflow.run.side_effect = sample
    service.workflow_factory = Mock(return_value=workflow)

    def create(key, pod="pod"):
        conn = SimpleNamespace(target=target(pod))
        service.db.insert("connections", dict(id=key, cluster_name="prod", namespace="orders",
                          pod_name=pod, container_name="app", level="arthas", status="connected",
                          owner_user_id=1))
        if key == "two":
            monkeypatch.setattr("api.get_connection_by_id", lambda _: conn)
            task = service.create_task(key)
            return task, service.start_task(task)
        task = service.create_task(key, connection=conn)
        return task, service.start_task(task, conn)

    first, result = create("one")
    try:
        assert result["success"] and started.wait(3)
        assert create("two")[1]["message"] == "sampling_busy"
        if timeout:
            assert service._request_stop(first, service._active_tasks[first], True)
        else:
            assert service.stop_task(first)["success"]
        workflow.cancel.assert_called_once()
        assert create("three")[1]["message"] == "sampling_busy"
        other, result = create("four", "other")
        assert result["success"]
    finally:
        release.set()
        service.wait_for_task(first, 5)
    service.wait_for_task(other, 5)
    row = service.db.fetch_one("SELECT * FROM profiler_tasks WHERE id = ?", (first,))
    assert row["status"] == ("failed" if timeout else "stopped")
    assert not row["output_path"]
    last, result = create("five")
    assert result["success"]
    assert service.wait_for_task(last, 5)
    assert not service._active_tasks


@pytest.mark.parametrize("fault", ["target", "status", "write", "audit"])
def test_reservation_rechecks_snapshot_and_commits_audit_atomically(
        conformant_database, tmp_path, monkeypatch, bound, fault):
    import sqlite3

    service = ProfilerService()
    service.output_root = tmp_path
    db = service.db
    db.insert("connections", dict(id="opaque", cluster_name="prod", namespace="orders",
                                  pod_name="pod", owner_user_id=1))
    task_id = service.create_task("opaque", connection=bound, user_id=1)
    worker = Mock()
    monkeypatch.setattr("services.profiler_service.threading.Thread", worker)

    def after_initial_read(*args):
        if fault == "audit":
            db.execute("""CREATE TRIGGER ignore_audit BEFORE INSERT ON audit_logs
                          WHEN NEW.action='sampling_reserved' BEGIN SELECT RAISE(IGNORE); END""")
        elif fault == "write":
            db.execute("""CREATE TRIGGER reject_running BEFORE UPDATE ON profiler_tasks
                          WHEN NEW.status IN ('starting','running') BEGIN SELECT RAISE(ABORT, 'write refused'); END""")
        else:
            change = {"pod_name": "replacement"} if fault == "target" else {"status": "completed"}
            db.update("profiler_tasks", change, "id=?", (task_id,))

    monkeypatch.setattr("services.runtime_health.storage_problem", after_initial_read)
    try:
        if fault == "audit":
            with pytest.raises(RuntimeError, match="sampling_reservation_audit_failed"):
                service.start_task(task_id, bound)
        elif fault == "write":
            with pytest.raises(sqlite3.IntegrityError, match="write refused"):
                service.start_task(task_id, bound)
        else:
            assert not service.start_task(task_id, bound)["success"]
        worker.assert_not_called()
        assert not db.exists("audit_logs", "resource_id=? AND action='sampling_reserved'", (task_id,))
        row = db.fetch_one("SELECT * FROM profiler_tasks WHERE id=?", (task_id,))
        assert row["status"] == ("completed" if fault == "status" else "pending")
        assert not service._active_tasks
    finally:
        if task_id in service._active_tasks:
            service._release_slot(service._active_tasks[task_id])


@pytest.mark.parametrize("stage", ["construct", "start"])
def test_worker_start_failure_releases_both_reservations(
        conformant_database, tmp_path, monkeypatch, bound, stage):
    service = ProfilerService()
    service.output_root = tmp_path
    db = service.db
    db.insert("connections", dict(id="opaque", cluster_name="prod", namespace="orders",
                                  pod_name="pod", owner_user_id=1))
    task_id = service.create_task("opaque", connection=bound, user_id=1)
    thread = Mock()
    failing = thread if stage == "construct" else thread.return_value.start
    failing.side_effect = RuntimeError("cannot start")
    monkeypatch.setattr("services.profiler_service.threading.Thread", thread)
    for _ in range(2):
        assert service.start_task(task_id, bound)["message"] == "CPU profiler worker failed to start"
        assert db.exists("profiler_tasks", "id=? AND status='failed'", (task_id,))
        assert not service._active_tasks and not service._running_threads
    assert failing.call_count == 2


def _compete_for_pod(path, task_id, barrier, results):
    from backend.config import Config
    from models.db import Database
    from services import profiler_service

    Config.DB_FILE = str(path)
    service = ProfilerService()
    service.db = Database.for_path(path)
    service.output_root = path.parent
    reserve = profiler_service.reserve_attempt

    def simultaneous_claim(*args):
        barrier.wait(timeout=20)
        return reserve(*args)

    profiler_service.reserve_attempt = simultaneous_claim
    # Exit after worker entry, leaving an interrupted reservation, without contacting a JVM.
    entered = Event()
    service._run_task = lambda *args: entered.set()
    result = service.start_task(task_id, SimpleNamespace(target=target()))
    if result["success"]:
        assert entered.wait(5)
    results.put((task_id, result["success"], result.get("message"), entered.is_set()))


def test_two_processes_only_start_one_worker_for_same_pod(conformant_database, tmp_path):
    import multiprocessing

    service = ProfilerService()
    service.output_root = tmp_path
    db = service.db
    db.insert("connections", dict(id="shared", cluster_name="prod", namespace="orders",
                                  pod_name="pod", owner_user_id=1))
    conn = SimpleNamespace(target=target())
    ids = [service.create_task("shared", connection=conn, user_id=1) for _ in range(2)]
    ctx = multiprocessing.get_context("spawn")
    barrier, results = ctx.Barrier(2), ctx.Queue()
    children = [ctx.Process(target=_compete_for_pod, args=(conformant_database, i, barrier, results))
                for i in ids]
    for child in children:
        child.start()
    try:
        for child in children:
            child.join(35)
            assert child.exitcode == 0
        loser, winner = sorted((results.get(timeout=3) for _ in ids), key=lambda row: row[1])
    finally:
        for child in children:
            if child.is_alive():
                child.terminate()
                child.join(5)
        results.close()
    assert loser[1:] == (False, "sampling_recovery_required", False)
    assert winner[1] and winner[3]
    assert db.fetch_all("SELECT resource_id FROM audit_logs WHERE action='sampling_reserved'") == [
        {"resource_id": winner[0]}]
    assert db.fetch_all("SELECT id FROM profiler_tasks WHERE status='starting'") == [{"id": winner[0]}]
    another = service.create_task("shared", connection=conn, user_id=1)
    assert service.start_task(another, conn)["message"] == "sampling_recovery_required"

    from services.profiler_recovery import recover_unsubmitted
    assert recover_unsubmitted(db) == 1
    assert recover_unsubmitted(db) == 0
    assert db.exists("profiler_tasks", "id=? AND status='failed'", (winner[0],))
    assert db.exists("audit_logs", "resource_id=? AND action='sampling_not_submitted'", (winner[0],))


def _exit_during_sampling(path, task_id, phase):
    import os
    from contextlib import nullcontext
    from backend.config import Config
    from models.db import Database

    Config.DB_FILE = str(path)
    service = ProfilerService()
    service.db = Database.for_path(path)
    service.output_root = path.parent
    conn = Mock(target=target())
    conn.executor.get_pod_json.return_value = {}
    conn.executor.get_pod_phase.return_value = "Running"
    conn.connect.return_value = (True, "ready")
    conn.profiler_identity.return_value = {"pid": 7}
    conn.pinned_sampling_transport.return_value = nullcontext()

    def execute(command, **kwargs):
        with (path.parent / "commands.txt").open("a", encoding="utf-8") as stream:
            print(command, file=stream)
        if command == "profiler status" and phase == "sent":
            return {"state": "SUCCEEDED", "message": "Profiler is not active"}
        os._exit(78)  # Simulate abrupt interpreter loss, skipping all cleanup.

    conn.client.exec_once.side_effect = execute
    assert service.start_task(task_id, conn)["success"]
    service.wait_for_task(task_id, 10)
    raise AssertionError("Expected process exit in transport")


@pytest.mark.parametrize("phase", ["preflight", "sent"])
def test_abrupt_process_exit_only_releases_preflight(conformant_database, tmp_path, phase):
    import multiprocessing
    from services.profiler_recovery import recover_unsubmitted

    service = ProfilerService()
    service.output_root = tmp_path
    db = service.db
    db.insert("connections", dict(id="shared", cluster_name="prod", namespace="orders",
                                  pod_name="pod", owner_user_id=1))
    conn = SimpleNamespace(target=target())
    task_id = service.create_task("shared", connection=conn, user_id=1)
    child = multiprocessing.get_context("spawn").Process(
        target=_exit_during_sampling, args=(conformant_database, task_id, phase))
    child.start()
    try:
        child.join(25)
        assert child.exitcode == 78
    finally:
        if child.is_alive():
            child.terminate()
            child.join(5)
    commands = (tmp_path / "commands.txt").read_text(encoding="utf-8").splitlines()
    assert recover_unsubmitted(db) == int(phase == "preflight")
    assert recover_unsubmitted(db) == 0
    if phase == "sent":
        assert commands == ["profiler status", "profiler start --event cpu"]
        assert db.exists("profiler_tasks", "id=? AND status='running'", (task_id,))
        retry = service.create_task("shared", connection=conn, user_id=1)
        assert service.start_task(retry, conn)["message"] == "sampling_recovery_required"
    else:
        assert commands == ["profiler status"]
        assert db.exists("profiler_tasks", "id=? AND status='failed'", (task_id,))


def test_external_profiler_is_never_stopped(tmp_path):
    from backend.core.profiler import ProfilerWorkflow

    client = Mock()
    client.exec_once.return_value = {"state": "SUCCEEDED", "message": "Profiling is running"}
    flow = ProfilerWorkflow(Mock())
    result = flow._run_profiler(None, target(), client, tmp_path, "ts", 1, "collapsed", "cpu")
    assert result["status"] == "failed"
    client.exec_once.assert_called_once_with("profiler status", timeout_ms=5000)
    assert not flow._profiler_is_running({"message": "Profiler is not running"})


@pytest.mark.parametrize("outputs,same_jvm,expect_stop", [
    (["Started recording 42."], True, True),
    (["Started recording 42."], False, False),
    ([""], True, False),
    (["Recording 9 scheduled to start in 2s"], True, False),
    (["Started recording 42.", "Started recording 43."], True, False),
])
def test_cancel_jfr_only_stops_own_recording(tmp_path, outputs, same_jvm, expect_stop):
    from backend.core.profiler import ProfilerWorkflow

    conn = Mock()
    conn.matches_profiler_identity.return_value = same_jvm
    flow = ProfilerWorkflow(conn)
    flow._sampling_identity = object()

    def execute(command, **kwargs):
        flow.cancel()
        return {"state": "SUCCEEDED", "body": {"results": [
            {"jobId": 77, "jfrOutput": output} for output in outputs]}}

    conn.client.exec_once.side_effect = execute
    result = flow._run_jfr(None, target(), conn.client, tmp_path, "ts", 10,
                           "shared", "default", "/tmp/own.jfr")
    assert result["status"] == "failed"
    calls = [call.args[0] for call in conn.client.exec_once.call_args_list]
    assert calls[0].startswith("jfr start ")
    assert calls[1:] == (["jfr stop -r 42 -f /tmp/own.jfr"] if expect_stop else [])


def test_legacy_start_cannot_restart_governed_task():
    service = ProfilerService.__new__(ProfilerService)
    service.db = Mock()
    service.db.fetch_one.return_value = {"run_id": "a" * 32, "status": "failed"}
    assert service.start_task("bound")["message"] == "governed_execution_required"
    service.db.update.assert_not_called()


def test_thread_dump_inner_error_never_becomes_evidence(tmp_path):
    from backend.core.profiler import ProfilerWorkflow

    client = Mock()
    client.exec_once.return_value = {"state": "SUCCEEDED", "body": {"results": [
        {"threads": [{"name": "partial"}]}, {"type": "status", "statusCode": 1},
    ]}}
    result = ProfilerWorkflow(Mock())._run_threaddump(None, target(), client, tmp_path, "ts")
    assert result["status"] == "failed"
    assert not list(tmp_path.iterdir())
    client.exec_once.assert_called_once_with("thread -n 9999", timeout_ms=60000)


@pytest.fixture
def interrupted(bound, conformant_database, monkeypatch):
    from api import profiler
    from models.db import Database
    from services import profiler_recovery as recovery
    import server

    database = Database.for_path(conformant_database)
    svc = ProfilerService()
    svc.db = database
    database.insert("connections", dict(id="opaque", cluster_name="prod", namespace="orders",
                                        pod_name="pod", owner_user_id=1))
    task_id = svc.create_task("opaque", connection=bound, user_id=1)
    database.update("profiler_tasks", {"status": "running"}, "id=?", (task_id,))
    task = database.fetch_one("SELECT * FROM profiler_tasks WHERE id=?", (task_id,))
    with monkeypatch.context() as old:
        old.setattr(recovery, "_PROCESS", "lost-process")
        recovery.record_attempt(database, task)
        recovery.record_attempt(database, task, bound.profiler_identity())
    bound._transport_ready = Mock(return_value=True)
    bound._pf_proc = Mock()
    bound._pf_proc.poll.return_value = None
    bound.client = Mock()
    bound.client.exec_once.return_value = {"state": "SUCCEEDED", "message": "Profiling is not active"}
    actor = SimpleNamespace(id=1, is_admin=True)
    monkeypatch.setattr(profiler, "current_user", actor)
    monkeypatch.setattr(profiler, "get_connection_entry", lambda key: {"conn": bound})
    monkeypatch.setattr(profiler, "get_profiler_service", lambda: svc)
    monkeypatch.setattr(profiler, "db", database)

    def send(action="inspect", receipt=None):
        with server.app.test_request_context("/", method="POST", json=dict(action=action, receipt=receipt)):
            response = server.app.make_response(profiler.recover_sampling.__wrapped__(task_id))
            return response.status_code, response.json

    return SimpleNamespace(db=database, send=send, task=task, conn=bound, actor=actor, svc=svc)


@pytest.mark.parametrize("fault", ["start_rejected", "start_timeout", "verification_timeout", "lost_stop", "expired_stop",
                                   "tunnel_changed", "still_running", "download_failed",
                                   "replaced_before_start", "replaced_before_stop"])
def test_uncertain_remote_sampling_retains_pod_until_reconciled(interrupted, tmp_path, fault, monkeypatch):
    case = interrupted
    service, conn = case.svc, case.conn
    service.output_root = tmp_path
    service._write_to_diagnosis_history = Mock()
    case.db.update("profiler_tasks", {"status": "pending"}, "id=?", (case.task["id"],))
    conn.connect = Mock(return_value=(True, "ready"))
    conn._pf_proc = Mock()
    conn._pf_proc.poll.return_value = None
    conn.executor.get_pod_phase.return_value = "Running"
    commands = []
    idle = {"state": "SUCCEEDED", "message": "Profiler is not active"}
    running = {"state": "SUCCEEDED", "message": "Profiling is running"}
    client = conn.client

    def execute(command, **kwargs):
        commands.append(command)
        if len(commands) == 1:
            if fault == "replaced_before_start":
                conn.executor.get_pod_json.return_value["metadata"]["uid"] = "replacement"
            return idle
        if command.startswith("profiler start"):
            if fault == "start_timeout":
                raise TimeoutError()
            if fault == "start_rejected":
                return {"state": "SUCCEEDED", "body": {"jobStatus": "TERMINATED",
                        "results": [{"type": "status", "statusCode": 1}]}}
            return {"state": "SUCCEEDED", "body": {"jobStatus": "TERMINATED"}}
        if len(commands) == 3:
            if fault == "start_rejected":
                return idle
            if fault == "verification_timeout":
                raise TimeoutError()
            if fault == "tunnel_changed":
                conn.client = Mock()
            if fault == "replaced_before_stop":
                conn.executor.get_pod_json.return_value["metadata"]["uid"] = "replacement"
            return running
        if command.startswith("profiler stop"):
            if fault == "lost_stop":
                raise TimeoutError()
            return {"state": "SUCCEEDED", "body": {"timeExpired": fault == "expired_stop"}}
        return running if fault == "still_running" else idle

    client.exec_once.side_effect = execute
    from backend.core.profiler import ProfilerWorkflow
    flow = ProfilerWorkflow(conn)

    def workflow_factory(connection, progress_callback):
        assert connection is conn
        flow.progress_callback = progress_callback
        return flow

    service.workflow_factory = workflow_factory
    monkeypatch.setattr(ProfilerWorkflow, "_verify_and_download", Mock(return_value={"status": "failed"}))
    task_id = case.task["id"]
    case.db.update("profiler_tasks", {"duration": 1}, "id=?", (task_id,))
    callback = Mock()
    assert service.start_task(task_id, conn, completion_callback=callback)["success"]
    service.wait_for_task(task_id, 6)
    assert not service._active_tasks
    row = case.db.fetch_one("SELECT * FROM profiler_tasks WHERE id=?", (task_id,))
    assert not row["output_path"]
    timing = flow.result.get("sampling_timing", {})
    if fault == "download_failed":
        assert timing["requested_ms"] == 1000
        assert timing["stop_submit_ms"] >= 1000
        assert timing["idle_confirmed_ms"] >= timing["stop_submit_ms"] >= timing["stop_check_ms"]
        assert 0 <= timing["start_ack_ms"] <= timing["stop_submit_ms"]
    else:
        assert "idle_confirmed_ms" not in timing
    if fault == "replaced_before_start":
        assert not timing
        assert commands == ["profiler status"]
        assert row["status"] == "failed"
        return
    assert sum(c.startswith("profiler start") for c in commands) == 1
    if fault in ("download_failed", "start_rejected"):
        assert row["status"] == "failed"
        if fault == "start_rejected":
            assert commands[-1] == "profiler status" and len(commands) == 3
        return
    assert row["status"] == "running"
    assert service.get_task_status(task_id)["task"]["recovery_required"]
    callback.assert_not_called()
    another = service.create_task("opaque", connection=conn, user_id=1)
    assert service.start_task(another, conn)["message"] == "sampling_recovery_required"
    if fault == "replaced_before_stop":
        assert "stop_submit_ms" not in timing
        assert not any(c.startswith("profiler stop") for c in commands)
        assert case.send()[0] == 409
        assert case.db.fetch_one("SELECT status FROM profiler_tasks WHERE id=?", (task_id,))["status"] == "running"
        return
    if fault == "tunnel_changed":
        assert not any(c.startswith("profiler stop") for c in commands)
        conn.client.exec_once.assert_not_called()
    conn.client = client
    client.exec_once.side_effect = None
    if fault == "start_timeout":
        assert case.send()[0] == 409  # a late start cannot be ruled out
        return
    status, data = case.send()
    assert status == 200
    assert case.send("close", data["receipt"])[0] == 200


@pytest.mark.parametrize("fault", ["uid", "pid", "ticks", "container", "pod", "late_change",
                                   "inactive_response_error", "timeout", "ambiguous", "running", "tunnel_exit"])
def test_recovery_rechecks_before_close(interrupted, fault):
    case = interrupted
    code, inspection = case.send()
    assert code == 200 and inspection["state"] == "idle"
    conn = case.conn
    if fault == "uid":
        conn.executor.get_pod_json.return_value["metadata"]["uid"] = "new"
    elif fault == "pid":
        conn.java_pid = 8
    elif fault == "ticks":
        conn._bound_jvm = ("u", 7, 999)
    elif fault == "container":
        conn.target.container = "sidecar"
    elif fault == "pod":
        conn.target.pod_name = "different"
    elif fault == "late_change":
        conn._jvm_identity = Mock(side_effect=[conn._bound_jvm, None])
    elif fault == "tunnel_exit":
        conn._pf_proc.poll.return_value = 1
    elif fault == "inactive_response_error":
        conn.client.exec_once.return_value["body"] = {"results": [{"type": "status", "statusCode": 1}]}
    elif fault == "timeout":
        conn.client.exec_once.side_effect = TimeoutError()
    elif fault == "ambiguous":
        conn.client.exec_once.return_value["body"] = {"results": [{"output": "Profiling is running"}]}
    else:
        conn.client.exec_once.return_value["message"] = "Profiling is running for 15 seconds"
    assert case.send("close", inspection["receipt"])[0] == 409
    assert case.db.fetch_one("SELECT status FROM profiler_tasks")["status"] == "running"
    assert not case.db.fetch_all("SELECT * FROM audit_logs WHERE action='sampling_interrupted'")


@pytest.mark.parametrize("fault", ["new_attempt", "dispatch_write", "late_start"])
def test_dispatch_barrier_protects_late_commands_and_retries(interrupted, tmp_path, fault, monkeypatch):
    from services import profiler_recovery as recovery

    case = interrupted
    service, conn, db = case.svc, case.conn, case.db
    service.output_root = tmp_path
    service._write_to_diagnosis_history = Mock()
    task_id = case.task["id"]
    db.update("profiler_tasks", {"status": "pending"}, "id=?", (task_id,))
    conn.connect = Mock(return_value=(True, "ready"))
    conn.executor.get_pod_phase.return_value = "Running"
    checked, resume = Event(), Event()
    commands = []

    def execute(command, **kwargs):
        commands.append(command)
        if command == "profiler status":
            checked.set()
            assert resume.wait(10)
            return {"state": "SUCCEEDED", "message": "Profiler is not active"}
        raise TimeoutError("late start")

    conn.client.exec_once.side_effect = execute
    callback = Mock()
    assert service.start_task(task_id, conn, completion_callback=callback)["success"]
    try:
        assert checked.wait(5)
        assert db.exists("profiler_tasks", "id=? AND status='starting'", (task_id,))
        assert service.get_task_status(task_id)["task"]["status"] == "running"
        if fault == "new_attempt":
            with monkeypatch.context() as other:
                other.setattr(recovery, "_PROCESS", "restarted")
                other.setattr(recovery, "_pid_exited", lambda pid: True)
                assert recovery.recover_unsubmitted(db) == 1
                retry = db.fetch_one("SELECT * FROM profiler_tasks WHERE id=?", (task_id,))
                assert recovery.reserve_attempt(db, retry, ("prod", "orders", "pod"), service._now_text()) is None
                snapshot = db.fetch_one("SELECT * FROM profiler_tasks WHERE id=?", (task_id,))
        elif fault == "dispatch_write":
            db.execute("""CREATE TRIGGER refuse_dispatch BEFORE UPDATE ON profiler_tasks
                          WHEN NEW.status='running' BEGIN SELECT RAISE(ABORT, 'refused'); END""")
    finally:
        resume.set()
        service.wait_for_task(task_id, 5)
    row = db.fetch_one("SELECT * FROM profiler_tasks WHERE id=?", (task_id,))
    assert not service._active_tasks
    if fault == "new_attempt":
        assert row == snapshot
        callback.assert_not_called()
    if fault == "late_start":
        assert row["status"] == "running"
        assert len(commands) == 2 and commands[1].startswith("profiler start")
        monkeypatch.setattr(recovery, "_PROCESS", "restarted")
        monkeypatch.setattr(recovery, "_pid_exited", lambda pid: True)
        assert recovery.recover_unsubmitted(db) == 0
        assert case.send()[0] == 409
    else:
        assert commands == ["profiler status"]
        if fault == "dispatch_write":
            assert row["status"] == "failed"


@pytest.mark.parametrize("fault", ["rollback", "missing", "legacy", "other_host", "changed", "invalid_pid", "live"])
def test_unsubmitted_recovery_requires_positive_proof(interrupted, fault, monkeypatch):
    import json
    import sqlite3
    from services import profiler_recovery as recovery

    db, task_id = interrupted.db, interrupted.task["id"]
    db.update("profiler_tasks", {"status": "pending"}, "id=?", (task_id,))
    task = db.fetch_one("SELECT * FROM profiler_tasks WHERE id=?", (task_id,))
    assert recovery.reserve_attempt(db, task, ("prod", "orders", "pod"), interrupted.svc._now_text()) is None
    key = (task["_reservation"],)
    row = db.fetch_one("SELECT details FROM audit_logs WHERE id=?", key)
    details = json.loads(row["details"])
    monkeypatch.setattr(recovery, "_PROCESS", "restarted")
    if fault not in ("invalid_pid", "live"):
        monkeypatch.setattr(recovery, "_pid_exited", lambda pid: True)
    if fault == "rollback":
        db.execute("""CREATE TRIGGER refuse_recovery BEFORE INSERT ON audit_logs
                      WHEN NEW.action='sampling_not_submitted' BEGIN SELECT RAISE(ABORT, 'refused'); END""")
        with pytest.raises(sqlite3.IntegrityError):
            recovery.recover_unsubmitted(db)
    else:
        if fault == "legacy":
            details.pop("dispatch")
        elif fault == "other_host":
            details["host"] = "unrelated"
        elif fault == "changed":
            db.update("profiler_tasks", {"pod_name": "replacement"}, "id=?", (task_id,))
        elif fault == "invalid_pid":
            details["pid"] = -1
        db.update("audit_logs", {"details": json.dumps(details)}, "id=?", key)
        if fault == "missing":
            db.delete("audit_logs", "id=?", key)
        assert recovery.recover_unsubmitted(db) == 0
    assert db.exists("profiler_tasks", "id=? AND status='starting'", (task_id,))
    assert not db.exists("audit_logs", "resource_id=? AND action='sampling_not_submitted'", (task_id,))


def test_recovery_receipt_superseded_and_local_thread_protected(interrupted):
    from services import profiler_recovery as recovery
    case = interrupted
    case.actor.is_admin = False
    assert case.send()[0] == 403
    case.actor.is_admin = True
    case.svc._active_tasks[case.task["id"]] = case.task
    assert case.send()[0] == 409
    case.svc._active_tasks.clear()
    assert case.send("close", -1)[0] == 409
    recovery.record_attempt(case.db, case.task)
    assert case.send()[0] == 409
    case.conn.client.exec_once.assert_not_called()


@pytest.mark.parametrize("problem", ["attempt_only", "other_admin", "expired", "replaced", "overflow", "boolean"])
def test_close_requires_own_recent_inspection(interrupted, problem):
    case = interrupted
    if problem == "attempt_only":
        receipt = case.db.fetch_one("SELECT id FROM audit_logs WHERE action='sampling_verified'")["id"]
    else:
        receipt = case.send()[1]["receipt"]
    if problem == "other_admin":
        case.actor.id = case.db.insert("users", dict(username="second", role="admin", password_hash="unused"))
    elif problem == "expired":
        case.db.execute("UPDATE audit_logs SET timestamp=datetime('now','-301 seconds') WHERE id=?", (receipt,))
    elif problem == "replaced":
        from services.profiler_recovery import record_attempt
        record_attempt(case.db, case.task, case.conn.profiler_identity(), unresolved=True)
    elif problem == "overflow":
        receipt = 2**64
    elif problem == "boolean":
        receipt = True
    case.conn.client.exec_once.reset_mock()
    assert case.send("close", receipt)[0] == 409
    case.conn.client.exec_once.assert_not_called()
    assert case.db.fetch_one("SELECT status FROM profiler_tasks")["status"] == "running"


@pytest.mark.parametrize("action", ["inspect", "close"])
@pytest.mark.parametrize("change", ["role='user'", "status='disabled'"])
def test_recovery_rechecks_operator_during_probe(interrupted, action, change):
    case = interrupted
    receipt = case.send()[1]["receipt"] if action == "close" else None

    def revoke(*args, **kwargs):
        case.db.execute("UPDATE users SET " + change + " WHERE id=1")
        return {"state": "SUCCEEDED", "message": "Profiling is not active"}

    case.conn.client.exec_once.side_effect = revoke
    assert case.send(action, receipt)[0] == 409
    assert case.send()[0] == 403
    assert case.db.fetch_one("SELECT status FROM profiler_tasks")["status"] == "running"
    assert not case.db.fetch_all("SELECT id FROM audit_logs WHERE action='sampling_interrupted'")
    assert len(case.db.fetch_all("SELECT id FROM audit_logs WHERE action='sampling_inspected'")) == int(bool(receipt))


@pytest.mark.parametrize("failure", ["running", "unknown", "identity_unverified", "target_changed"])
def test_blocked_probe_invalidates_older_idle_receipt(interrupted, monkeypatch, failure):
    import json
    from api import profiler
    case = interrupted
    receipt = case.send()[1]["receipt"]
    probe = Mock(side_effect=[failure, "idle", "idle"])
    monkeypatch.setattr(profiler, "inspect_remote", probe)
    code, result = case.send("close", receipt)
    assert code == 409 and result["state"] == failure and "receipt" not in result
    row = case.db.fetch_one("SELECT * FROM audit_logs WHERE action='sampling_probe_blocked'")
    assert row["user_id"] == case.actor.id
    assert row["resource_id"] == case.task["id"]
    assert json.loads(row["details"])["remote"] == failure
    assert case.send("close", receipt)[0] == 409
    assert probe.call_count == 1
    assert case.db.fetch_one("SELECT message FROM profiler_tasks")["message"] == result["error"]
    new = case.send()[1]["receipt"]
    assert new > receipt and case.send("close", new)[0] == 200


def test_inspection_expires_while_status_in_flight(interrupted):
    case = interrupted
    receipt = case.send()[1]["receipt"]

    def expire(*args, **kwargs):
        case.db.execute("UPDATE audit_logs SET timestamp=datetime('now','-301 seconds') WHERE id=?", (receipt,))
        return {"state": "SUCCEEDED", "message": "Profiling is not active"}

    case.conn.client.exec_once.side_effect = expire
    assert case.send("close", receipt)[0] == 409
    assert case.db.fetch_one("SELECT status FROM profiler_tasks")["status"] == "running"
    assert case.conn.client.exec_once.call_count == 2


def test_concurrent_inspected_closures_commit_once(interrupted, monkeypatch):
    from threading import Barrier
    from api import profiler

    case = interrupted
    receipts = [case.send()[1]["receipt"] for _ in range(2)]
    assert receipts[0] != receipts[1]
    ready = Barrier(2, timeout=10)
    original = profiler.close_interrupted

    def synchronized_close(*args):
        ready.wait()
        return original(*args)

    monkeypatch.setattr(profiler, "close_interrupted", synchronized_close)
    with ThreadPoolExecutor(max_workers=2) as pool:
        replies = list(pool.map(lambda receipt: case.send("close", receipt)[0], receipts))
    assert sorted(replies) == [200, 409]
    assert len(case.db.fetch_all("SELECT id FROM audit_logs WHERE action='sampling_interrupted'")) == 1


def test_recovery_audit_atomic_and_idempotent(interrupted):
    import sqlite3
    case = interrupted
    receipt = case.send()[1]["receipt"]
    case.db.execute("""CREATE TRIGGER fail_close BEFORE INSERT ON audit_logs
                       WHEN NEW.action='sampling_interrupted'
                       BEGIN SELECT RAISE(ABORT, 'audit failure'); END""")
    with pytest.raises(sqlite3.IntegrityError, match="audit failure"):
        case.send("close", receipt)
    assert case.db.fetch_one("SELECT status FROM profiler_tasks")["status"] == "running"
    case.db.execute("DROP TRIGGER fail_close")
    assert case.send("close", receipt)[0] == 200
    assert case.send("close", receipt)[0] == 409
    assert len(case.db.fetch_all("SELECT * FROM audit_logs WHERE action='sampling_interrupted'")) == 1
    row = case.db.fetch_one("SELECT * FROM profiler_tasks")
    assert row["status"] == "failed" and not row["output_path"]
    assert all(call.args[0] == "profiler status" for call in case.conn.client.exec_once.call_args_list)


@pytest.mark.parametrize("failure", ["missing", "partial", "changed", "foreign_jvm", "same_length",
                                     "no_digest", "success"])
def test_sampling_publishes_only_exact_stable_file(tmp_path, failure):
    import hashlib
    from pathlib import Path
    from backend.core.profiler import ProfilerWorkflow

    ex = Mock()
    conn = Mock()
    flow = ProfilerWorkflow(conn)
    flow._sampling_identity = {"pod_uid": "u"}
    conn.matches_profiler_identity.return_value = failure != "foreign_jvm"
    path = "/tmp/expected.collapsed"
    first = (1, "", "") if failure == "missing" else (0, "6:224:100", "")
    digest = hashlib.sha256(b"abcdef").hexdigest()

    def probe(ns, pod, container, command, **kwargs):
        if ex.exec_pod.call_count == 1:
            return first
        stamp = "6:225:100" if failure == "changed" else "6:224:100"
        if "sha256sum" in command and failure != "no_digest":
            stamp += "\n" + digest + "  -"
        return 0, stamp, ""

    ex.exec_pod.side_effect = probe

    def copy(ns, pod, container, remote, local):
        assert remote == path
        Path(local).write_bytes({"partial": b"cut", "same_length": b"ABCDEF"}.get(failure, b"abcdef"))
        return 0, "", ""

    ex.cp_from_pod.side_effect = copy
    result = flow._verify_and_download(ex, target(), tmp_path, "now", path, "collapsed")
    if failure == "success":
        assert result["status"] == "completed"
        assert Path(result["local_file"]).read_bytes() == b"abcdef"
    else:
        assert result["status"] == "failed"
        assert not list(tmp_path.iterdir())
    if failure == "missing":
        ex.cp_from_pod.assert_not_called()
        assert ex.exec_pod.call_count == 1


def test_arthas_status_contract():
    from backend.core.profiler import profiler_state

    def status(text, **kwargs):
        return {"state": "SUCCEEDED", "body": {"results": [
            {"action": "status", "executeResult": text, "type": "profiler"},
            {"statusCode": 0, "type": "status"}], **kwargs}}
    assert profiler_state(status("Profiler is not active\n")) == "idle"
    assert profiler_state(status("Profiling is running for 2 seconds\n")) == "running"
    assert profiler_state(status("Profiler is not active", timeExpired=True)) == "unknown"
    assert profiler_state(status("Profiler is not active", jobStatus="RUNNING")) == "unknown"
    assert profiler_state(status("")) == "unknown"


def test_agent_never_retargets_or_kills_another_launcher():
    from backend.core.arthas_agent import ArthasAgentManager
    agent = ArthasAgentManager(Mock(), target())
    agent._pid = 11
    agent._exec = Mock(return_value=(1, "", "gone"))
    assert agent.find_java_pid() is None
    agent._exec.assert_called_once()
    agent._http_reachable = Mock(return_value=True)
    agent.http_owner_pid = Mock(return_value=12)
    assert not agent.ensure_agent_running()[0]
    assert agent._pid == 11
    agent._http_reachable.return_value = False
    agent.http_owner_pid.return_value = None
    agent._attach_in_progress = Mock(return_value=True)
    assert not agent.ensure_agent_running()[0]
    agent._exec.assert_called_once()


def test_agent_multi_jvm_requires_selection():
    from backend.core.arthas_agent import ArthasAgentManager
    agent = ArthasAgentManager(Mock(), target())
    agent._exec = Mock(return_value=(0, "1 app-one\n2 app-two\n3 Jps", ""))
    assert agent.find_java_pid() is None


@pytest.mark.parametrize("result, reason", [
    ((-1, "", "kubectl 超时 (10s)"), "disk_probe_timeout"),
    ((1, "", "permission denied"), "disk_probe_failed"),
    ((0, "", ""), "disk_probe_invalid"),
    ((0, "overlay 104806400 87433032 10 99% /", ""), "disk_low"),
])
def test_pilot_distinguishes_failed_disk_probe_from_low_space(result, reason):
    from tests.smoke_k8s_sampling import probe_disk
    agent = Mock()
    agent._exec.return_value = result
    with pytest.raises(RuntimeError, match=reason):
        probe_disk(agent)
