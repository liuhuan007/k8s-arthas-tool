"""Exercise task and artifact permissions with an isolated database and real files."""
import hashlib
import json
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

import server
from api import profiler
from models.db import Database
from services.profiler_access import artifact_path
from services.profiler_service import ProfilerService


@pytest.fixture
def sample(conformant_database, tmp_path, monkeypatch):
    from services import authorization_service, audit_service
    db = Database.for_path(conformant_database)
    for module in (server, profiler, authorization_service, audit_service):
        monkeypatch.setattr(module, "db", db)
    monkeypatch.setattr("services.profiler_service.get_db", lambda: db)
    root = tmp_path / "custom"
    root.mkdir()
    user = SimpleNamespace(id=1, is_admin=False)
    monkeypatch.setattr(server, "current_user", user)
    monkeypatch.setattr(profiler, "current_user", user)
    monkeypatch.setattr(server, "OUTPUT_DIR", root)
    db.insert("user_clusters", dict(user_id=1, cluster_id="qa"))
    db.insert("user_namespaces", dict(user_id=1, cluster_id="qa", namespace="orders"))
    db.insert("connections", dict(id="opaque", cluster_name="qa", namespace="orders",
                                  pod_name="demo", owner_user_id=1))
    task = ProfilerService().create_task("opaque", user_id=1)
    path = root / "owner" / "demo.html"
    path.parent.mkdir()
    path.write_bytes(b"ours")
    db.update("profiler_tasks", dict(status="completed", output_path=str(path)), "id=?", (task,))
    with server.app.test_request_context("/"):
        yield user, task, path, db


def test_exact_file_match_and_revocation(sample):
    user, task, path, db = sample
    sibling = path.parent.parent / path.name
    sibling.write_bytes(b"unrelated")
    download = server.download_local_file.__wrapped__
    result = server.download_profiler_result.__wrapped__
    assert download(path.name)[1] == 403
    for response in (download("owner/demo.html"), result(task)):
        with response:
            response.direct_passthrough = False
            assert response.get_data() == b"ours"
    assert server.list_local_files.__wrapped__().json[0]["name"] == "owner/demo.html"
    db.delete("user_namespaces", "user_id=?", (1,))
    assert download("owner/demo.html")[1] == 403
    assert result(task)[1] == 403
    assert not server.list_local_files.__wrapped__().json
    assert not server.list_profiler_tasks.__wrapped__().json
    assert server.get_profile_status.__wrapped__(task)[1] == 403


def _complete_manual(sample):
    _, task, path, database = sample
    database.update("profiler_tasks", dict(status="pending", output_path=None), "id=?", (task,))
    service = ProfilerService()
    service.db = database
    service.output_root = path.parent.parent
    service._write_to_diagnosis_history = Mock()
    conn = SimpleNamespace(target=SimpleNamespace(cluster_name="qa", namespace="orders", pod_name="demo"))
    flow = Mock(logs=[])
    flow.run.return_value = {"status": "completed", "local_file": str(path)}
    service.workflow_factory = Mock(return_value=flow)
    assert service.start_task(task, conn)["success"]
    assert service.wait_for_task(task, 5)
    return database.fetch_one("SELECT * FROM profiler_tasks WHERE id=?", (task,))


@pytest.mark.parametrize("change", ["bytes", "target", "missing_receipt"])
def test_manual_receipt_checked_on_both_routes(sample, change):
    _, task, path, db = sample
    assert _complete_manual(sample)["status"] == "completed"
    with server.app.test_request_context("/?preview=1"):
        assert server.download_profiler_result.__wrapped__(task).json["text"] == "ours"
    if change == "bytes":
        path.write_bytes(b"fake")
    elif change == "target":
        db.update("profiler_tasks", {"pod_name": "replacement"}, "id=?", (task,))
    else:
        db.delete("audit_logs", "resource_id=? AND action='profiler_artifact_published'", (task,))
    for url in ("/", "/?preview=1"):
        with server.app.test_request_context(url):
            assert server.download_profiler_result.__wrapped__(task)[1] == 409
    assert server.download_local_file.__wrapped__("owner/demo.html")[1] == 409


@pytest.mark.parametrize("endpoint", ["task", "local"])
def test_download_serves_verified_bytes_and_honors_range(sample, endpoint):
    _, task, path, _ = sample
    assert _complete_manual(sample)["status"] == "completed"
    with server.app.test_request_context("/", headers={"Range": "bytes=1-2"}):
        response = (server.download_local_file.__wrapped__("owner/demo.html") if endpoint == "local"
                    else server.download_profiler_result.__wrapped__(task))
        with response:
            assert response.status_code == 206
            assert response.content_length == 2
            assert response.headers["Content-Range"] == "bytes 1-2/4"
            path.write_bytes(b"fake")
            response.direct_passthrough = False
            assert response.get_data() == b"ur"


def test_small_range_only_stages_requested_bytes(sample, monkeypatch):
    import os
    import time
    import tracemalloc
    from services import profiler_artifacts

    _, task, path, _ = sample
    chunk = bytes(range(256)) * 4096
    with path.open("wb") as stream:
        for _ in range(32):
            stream.write(chunk)
    assert _complete_manual(sample)["status"] == "completed"
    temporary = Mock(wraps=profiler_artifacts.tempfile.TemporaryFile)
    snapshots = []
    capture = server.open_verified

    def observe(*args, **kwargs):
        result = capture(*args, **kwargs)
        snapshots.append(result)
        return result

    monkeypatch.setattr(server, "open_verified", observe)
    monkeypatch.setattr(profiler_artifacts.tempfile, "TemporaryFile", temporary)
    with server.app.test_request_context("/", headers={"Range": "bytes=-8192"}):
        tracemalloc.start()
        start = time.perf_counter()
        try:
            with server.download_profiler_result.__wrapped__(task) as response:
                assert response.status_code == 206
                assert response.headers["Content-Range"] == "bytes 33546240-33554431/33554432"
                staged = os.fstat(snapshots[0].fileno()).st_size if temporary.called else 0
                response.direct_passthrough = False
                assert response.get_data() == chunk[-8192:]
                print("staged_bytes=%d peak_bytes=%d seconds=%.3f" %
                      (staged, tracemalloc.get_traced_memory()[1], time.perf_counter() - start))
        finally:
            tracemalloc.stop()
    assert staged == 0
    with path.open("r+b") as stream:
        stream.write(b"X")
    with server.app.test_request_context("/", headers={"Range": "bytes=-8192"}):
        assert server.download_profiler_result.__wrapped__(task)[1] == 409


@pytest.mark.parametrize("route", ["download", "local", "preview"])
def test_revoked_during_verification_never_delivers(sample, monkeypatch, route):
    _, task, _, db = sample
    assert _complete_manual(sample)["status"] == "completed"
    capture = server.open_verified
    snapshots = []

    def revoke(*args, **kwargs):
        result = capture(*args, **kwargs)
        snapshots.append(result)
        db.delete("user_namespaces", "user_id=?", (1,))
        return result

    monkeypatch.setattr(server, "open_verified", revoke)
    with server.app.test_request_context("/?preview=1" if route == "preview" else "/"):
        result = (server.download_local_file.__wrapped__("owner/demo.html") if route == "local"
                  else server.download_profiler_result.__wrapped__(task))
        with server.app.make_response(result) as response:
            assert response.status_code == 403
            assert snapshots[0].closed
    assert not db.exists("audit_logs", "action IN ('profiler_preview','file_downloaded','profiler_download')", ())


def test_concurrent_copies_reserve_disk_and_release_on_failure(tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event
    import errno
    from services import profiler_artifacts as artifacts

    path = tmp_path / "large.collapsed"
    data = b"x" * (2 * 1024 * 1024)
    path.write_bytes(data)
    expected = [artifacts.content_ref(data)]
    budget = artifacts.MIN_FREE_BYTES + len(data)
    monkeypatch.setattr(artifacts.shutil, "disk_usage", lambda _: SimpleNamespace(free=budget))
    entered, release = Event(), Event()
    original = artifacts.fingerprint

    def copy():
        with path.open("rb") as stream, artifacts.verified_snapshot(stream, expected) as result:
            return result.read(2)

    def no_space(*args, **kwargs):
        entered.set()
        assert release.wait(8)
        raise OSError(errno.ENOSPC, "simulated storage exhaustion")

    with ThreadPoolExecutor(max_workers=1) as pool:
        monkeypatch.setattr(artifacts, "fingerprint", no_space)
        first = pool.submit(copy)
        try:
            assert entered.wait(4)
            with pytest.raises(artifacts.SnapshotUnavailable, match="insufficient temporary space"):
                copy()
        finally:
            release.set()
        with pytest.raises(artifacts.SnapshotUnavailable):
            first.result(timeout=5)
    monkeypatch.setattr(artifacts, "fingerprint", original)
    assert copy() == b"xx"


@pytest.mark.parametrize("header", ["bytes=1048573-1048580", "bytes=1048573-"])
def test_range_crosses_hash_chunks_without_requiring_full_disk(sample, monkeypatch, header):
    from services import profiler_artifacts

    _, task, path, _ = sample
    data = bytes(range(256)) * 4096 + b"last!"
    path.write_bytes(data)
    assert _complete_manual(sample)["status"] == "completed"
    monkeypatch.setattr(profiler_artifacts.shutil, "disk_usage", lambda _: SimpleNamespace(free=0))
    with server.app.test_request_context("/", headers={"Range": header}):
        with server.download_profiler_result.__wrapped__(task) as response:
            assert response.status_code == 206 and response.content_length == 8
            assert response.headers["Accept-Ranges"] == "bytes"
            response.direct_passthrough = False
            assert response.get_data() == data[-8:]


@pytest.mark.parametrize("invalid", ["bytes=4-9", "bytes=0-1,3-3", "bytes=invalid"])
def test_invalid_range_does_not_stage_or_record_download(sample, monkeypatch, invalid):
    _, task, _, db = sample
    monkeypatch.setattr(server, "open_verified", Mock(side_effect=AssertionError("unexpected snapshot")))
    with server.app.test_request_context("/", headers={"Range": invalid}):
        response = server.app.make_response(server.download_profiler_result.__wrapped__(task))
        assert response.status_code == 416
        assert response.headers["Content-Range"] == "bytes */4"
    assert not db.exists("audit_logs", "action='profiler_download'", ())


@pytest.mark.parametrize("change", ["disabled", "demoted", "task_moved", "deleted"])
def test_delivery_rechecks_account_and_task_after_snapshot(sample, monkeypatch, change):
    user, task, _, db = sample
    assert _complete_manual(sample)["status"] == "completed"
    user.is_admin = change == "demoted"
    capture = server.open_verified

    def alter(*args, **kwargs):
        stream = capture(*args, **kwargs)
        if change == "disabled":
            db.update("users", {"status": "disabled"}, "id=?", (user.id,))
        elif change == "demoted":
            db.update("users", {"role": "user"}, "id=?", (user.id,))
        elif change == "task_moved":
            db.update("profiler_tasks", {"pod_name": "replacement"}, "id=?", (task,))
        else:
            db.delete("profiler_tasks", "id=?", (task,))
        return stream

    monkeypatch.setattr(server, "open_verified", alter)
    assert server.download_profiler_result.__wrapped__(task)[1] == 403


def test_if_range_without_matching_validator_returns_full_body(sample):
    _, task, _, _ = sample
    assert _complete_manual(sample)["status"] == "completed"
    headers = {"Range": "bytes=1-2", "If-Range": '"stale"'}
    with server.app.test_request_context("/", headers=headers):
        with server.download_profiler_result.__wrapped__(task) as response:
            response.direct_passthrough = False
            assert response.status_code == 200
            assert response.get_data() == b"ours"


def test_disk_full_mid_copy_returns_507_and_retry_succeeds(sample, monkeypatch):
    import errno
    from services import profiler_artifacts as artifacts

    _, task, path, _ = sample
    path.write_bytes(b"A" * (1024 * 1024 + 3))
    assert _complete_manual(sample)["status"] == "completed"
    with monkeypatch.context() as patch:
        patch.setattr(artifacts.tempfile, "TemporaryFile", Mock(side_effect=OSError(errno.ENOSPC, "disk full")))
        assert server.download_profiler_result.__wrapped__(task)[1] == 507
    with server.download_profiler_result.__wrapped__(task) as response:
        assert response.status_code == 200 and response.content_length == path.stat().st_size


def test_large_download_and_preview_respect_temp_budget(sample, monkeypatch):
    from services import profiler_artifacts
    _, task, path, _ = sample
    original = b"x" * (1024 * 1024 + 100)
    path.write_bytes(original)
    assert _complete_manual(sample)["status"] == "completed"
    with server.download_profiler_result.__wrapped__(task) as response:
        assert response.content_length == len(original)
        response.direct_passthrough = False
        assert response.get_data() == original
    with monkeypatch.context() as patch:
        patch.setattr(profiler_artifacts.shutil, "disk_usage", lambda _: SimpleNamespace(free=0))
        assert server.download_profiler_result.__wrapped__(task)[1] == 507
        with server.app.test_request_context("/?preview=1"):
            preview = server.download_profiler_result.__wrapped__(task)
            assert preview.json == {"text": "x" * 8192, "truncated": True}
            path.write_bytes(original[:-1] + b"y")
            assert server.download_profiler_result.__wrapped__(task)[1] == 409


def test_manual_receipt_failure_rolls_back_completion(sample):
    _, task, _, db = sample
    with db.connection() as conn:
        conn.execute("""CREATE TRIGGER fail_artifact BEFORE INSERT ON audit_logs
                     WHEN NEW.action='profiler_artifact_published'
                     BEGIN SELECT RAISE(ABORT, 'unavailable'); END""")
    row = _complete_manual(sample)
    assert row["status"] == "failed" and not row["output_path"]


def test_no_guessed_file_or_database_rebinding(sample):
    _, task, path, db = sample
    path.unlink()
    (path.parent / f"demo-{task}.html").write_bytes(b"wrong")
    assert server.download_profiler_result.__wrapped__(task)[1] == 404
    assert db.fetch_one("SELECT output_path FROM profiler_tasks WHERE id=?", (task,))["output_path"] == str(path)
    path.touch()
    assert server.download_profiler_result.__wrapped__(task)[1] == 404


def test_cross_user_cannot_poll_stop_start_or_read_logs(sample):
    user, task, path, db = sample
    user.id = 2
    for view in (server.get_profile_status, server.cancel_profiler_task, server.get_profiler_task,
                 profiler.get_task_status, profiler.stop_task, profiler.start_task,
                 server.download_profiler_result):
        assert view.__wrapped__(task)[1] == 403
    assert server.get_profiler_logs.__wrapped__("opaque").json["count"] == 0


def test_bound_result_requires_success_owner_and_recorded_ref(tmp_path):
    path = tmp_path / "run-1" / "cpu.html"
    path.parent.mkdir()
    path.write_bytes(b"verified")
    logical = "data/profiler/run-1/cpu.html"
    refs = [{"artifact_type": "profiler_artifact", "path": logical,
             "size": 8, "sha256": hashlib.sha256(b"verified").hexdigest()}]
    row = dict(status="completed", user_id=1, run_owner=1, run_status="success",
               run_id="run-1", output_path=logical, run_result=json.dumps({"artifact_refs": refs}))
    assert artifact_path(tmp_path, row, verify=True) == path
    path.write_bytes(b"modified")
    assert artifact_path(tmp_path, row, verify=True) is None
    path.write_bytes(b"verified")
    for change in (dict(run_status="running"), dict(run_status="failed"), dict(run_owner=2),
                   dict(run_result="{}"), dict(run_id="run-2"), dict(status="stopped")):
        assert artifact_path(tmp_path, dict(row, **change)) is None


def test_changed_target_rejected_before_worker(sample):
    _, task, path, db = sample
    service = ProfilerService()
    service._start_reserved = Mock()
    other = SimpleNamespace(cluster_name="qa", namespace="orders", pod_name="other")
    db.update("profiler_tasks", dict(status="pending"), "id=?", (task,))
    assert service.start_task(task, SimpleNamespace(target=other))["message"] == "sampling_target_changed"
    service._start_reserved.assert_not_called()


def test_restart_cannot_preempt_unreconciled_remote_sampling(sample):
    _, task, path, db = sample
    db.update("profiler_tasks", dict(status="running"), "id=?", (task,))
    restarted = ProfilerService()
    restarted.output_root = path.parent
    restarted._start_reserved = Mock()
    new = restarted.create_task("opaque", user_id=1)
    target = SimpleNamespace(cluster_name="qa", namespace="orders", pod_name="demo")
    result = restarted.start_task(new, SimpleNamespace(target=target))
    assert result["message"] == "sampling_recovery_required"
    restarted._start_reserved.assert_not_called()


def test_logs_recheck_namespace_before_calling_runner(sample, monkeypatch):
    _, task, path, db = sample
    db.delete("user_namespaces", "user_id=?", (1,))
    runner = Mock()
    monkeypatch.setattr(server, "_make_runner", runner)
    for view in (server.get_pod_logs, server.download_container_logs):
        with server.app.test_request_context("/", method="POST", json=dict(
                cluster_name="qa", namespace="orders", pod_name="demo")):
            assert view.__wrapped__()[1] == 403
    runner.assert_not_called()


def test_sampling_never_rebuilds_stale_connection_or_uses_wrong_container(sample, monkeypatch):
    target = SimpleNamespace(cluster_name="qa", namespace="orders", pod_name="demo", container="app")
    entry = dict(owner_user_id=1, conn=SimpleNamespace(target=target))
    runner = Mock()
    monkeypatch.setattr(server, "_make_runner", runner)
    for active in (None, entry):
        monkeypatch.setattr(server, "_get_connection_entry", lambda key: active)
        with server.app.test_request_context("/", json=dict(conn_id="opaque", container="sidecar")):
            assert server.start_profiler.__wrapped__()[1] == 409
    runner.assert_not_called()
