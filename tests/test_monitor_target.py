"""Exercise the authenticated monitor handlers with real SQLite grants and a controlled Pod."""
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

import server
from backend import pod_monitor
from backend.core.kubectl import KubectlExecutor
from models.db import Database
from services import authorization_service


def pod(uid="uid-a", cid="ctr-a"):
    return {
        "metadata": {"uid": uid, "name": "orders-0", "namespace": "orders"},
        "spec": {"containers": [{"name": "app", "image": "test", "env": [{"name": "PASSWORD", "value": "private"}]}]},
        "status": {"phase": "Running", "containerStatuses": [
            {"name": "app", "containerID": cid, "restartCount": 0, "state": {"running": {}}}
        ]},
    }


@pytest.fixture
def monitor(conformant_database, monkeypatch):
    db = Database.for_path(conformant_database)
    db.insert("user_clusters", dict(user_id=1, cluster_id="qa"))
    db.insert("user_namespaces", dict(user_id=1, cluster_id="qa", namespace="orders"))
    db.insert("connections", dict(id="c", owner_user_id=1, cluster_name="qa", namespace="orders",
                                  pod_name="orders-0", container_name="app"))
    monkeypatch.setattr(server, "db", db)
    monkeypatch.setattr(authorization_service, "db", db)
    monkeypatch.setattr(server, "current_user", SimpleNamespace(id=1, is_admin=False))
    runner = KubectlExecutor("")
    runner.get_pod_json = Mock(return_value=pod())
    runner.get_pod_metrics = Mock(return_value=None)
    runner.get_pod_events = Mock(return_value=[])
    runner._run = Mock(return_value=(0, "only log line", ""))
    factory = Mock(return_value=(runner, None))
    monkeypatch.setattr(server, "_make_runner", factory)
    monkeypatch.setattr(server, "_monitor_snapshot_cache", {})
    monkeypatch.setattr(pod_monitor, "collect_container_metrics", Mock(return_value={"cpu": 10}))
    monkeypatch.setattr(server, "stop_metrics_polling", Mock())
    monkeypatch.setattr(server, "start_metrics_polling", Mock(return_value=True))

    def call(view, **extra):
        data = dict(cluster_name="qa", namespace="orders", pod_name="orders-0", container="app")
        data.update(extra)
        params = (dict(query_string={"cluster": "qa", "namespace": "orders", "pod": "orders-0"})
                  if view == server.get_metrics else dict(method="POST", json=data))
        with server.app.test_request_context("/", **params):
            return server.app.make_response(view.__wrapped__())

    return SimpleNamespace(db=db, runner=runner, factory=factory, call=call)


@pytest.mark.parametrize("table", ["user_namespaces", "user_clusters"])
@pytest.mark.parametrize("view", [server.get_metrics, server.monitor_history, server.monitor_events,
                                  server.stop_polling, server.start_polling, server.monitor_pod,
                                  server.pod_snapshot, server.get_pod_logs, server.download_container_logs])
def test_denied_before_runner_and_polling(monitor, table, view):
    monitor.db.delete(table, "user_id=?", (1,))
    with monitor.call(view) as result:
        assert result.status_code == 403
    monitor.factory.assert_not_called()
    server.start_metrics_polling.assert_not_called()
    server.stop_metrics_polling.assert_not_called()


@pytest.mark.parametrize("change", [pod("uid-b"), pod(cid="ctr-b")])
def test_cache_requires_same_live_pod_and_container(monitor, change):
    first = monitor.call(server.pod_snapshot)
    assert first.status_code == 200
    assert monitor.call(server.pod_snapshot).status_code == 200
    assert monitor.runner.get_pod_metrics.call_count == 1
    monitor.runner.get_pod_json.return_value = change
    second = monitor.call(server.pod_snapshot)
    assert second.status_code == 200
    assert monitor.runner.get_pod_metrics.call_count == 2
    assert second.json["pod_uid"] == change["metadata"]["uid"]
    assert "private" not in second.get_data(as_text=True)


@pytest.mark.parametrize("view", [server.pod_snapshot, server.get_pod_logs, server.download_container_logs])
def test_replacement_during_collection_discards_response(monitor, view):
    monitor.runner.get_pod_json.side_effect = [pod(), pod("uid-b")]
    with monitor.call(view) as result:
        assert result.status_code == 409
    assert not server._monitor_snapshot_cache


@pytest.mark.parametrize("view", [server.get_pod_logs, server.download_container_logs])
def test_failed_kubectl_logs_are_never_downloadable(monitor, view):
    monitor.runner._run.return_value = (1, "", "private kubectl error")
    with monitor.call(view) as response:
        assert response.status_code == 502
        assert "private" not in response.get_data(as_text=True)
        assert not response.headers.get("Content-Disposition")


def test_history_only_returns_current_instance(monitor, monkeypatch):
    points = [{"pod_info": {"uid": uid}, "cpu_m": n} for n, uid in enumerate(["uid-b", "", "uid-a"])]
    monkeypatch.setattr(pod_monitor, "_metrics_history", {"qa/orders/orders-0": points})
    assert [item["cpu_m"] for item in monitor.call(server.monitor_history).json] == [2]
    assert [item["cpu_m"] for item in monitor.call(server.get_metrics).json["metrics"]] == [2]


def test_pod_wide_reads_do_not_guess_container(monitor):
    monitor.runner.get_pod_json.return_value["spec"]["containers"].append({"name": "sidecar"})
    monitor.runner._run.return_value = (0, '{"items":[]}', "")
    for view in (server.monitor_events, server.monitor_history, server.get_metrics):
        assert monitor.call(view, container="").status_code == 200
    assert monitor.call(server.get_pod_logs, container="").status_code == 409


def test_stale_uid_and_connection_conflict(monitor):
    assert monitor.call(server.get_pod_logs, pod_uid="old").status_code == 409
    assert monitor.call(server.get_pod_logs, connection_id="c", pod_name="other").status_code == 409
    monitor.runner._run.assert_not_called()


def test_log_download_and_revoke_during_read(monitor):
    with monitor.call(server.download_container_logs, connection_id="c") as response:
        response.direct_passthrough = False
        assert response.get_data() == b"only log line"
        assert response.cache_control.no_store
        assert "attachment" in response.headers["Content-Disposition"]

    def revoke(*args, **kwargs):
        monitor.db.delete("user_namespaces", "user_id=?", (1,))
        return 0, "sensitive", ""

    monitor.runner._run.side_effect = revoke
    with monitor.call(server.download_container_logs) as response:
        assert response.status_code == 403
        assert b"sensitive" not in response.get_data()


def test_events_filter_before_limit_and_distinguish_failure(monitor):
    event = {"involvedObject": {"uid": "uid-a"}}
    monitor.runner.get_pod_events.return_value = [{"involvedObject": {"uid": "old"}}] * 22 + [event]
    assert monitor.call(server.pod_snapshot).json["events"] == [event]
    monitor.runner._run.return_value = (1, "", "unavailable")
    assert monitor.call(server.monitor_events).status_code == 502


def test_poll_guard_rechecks_grants(monitor):
    assert monitor.call(server.start_polling).status_code == 200
    guard = server.start_metrics_polling.call_args.kwargs["guard"]
    assert guard()["metadata"]["uid"] == "uid-a"
    monitor.db.delete("user_namespaces", "user_id=?", (1,))
    with pytest.raises(server.MonitorError) as exc:
        guard()
    assert exc.value.status == 403


def test_poll_replacement_drops_inflight_point(monitor, monkeypatch):
    from threading import Event

    entered, release = Event(), Event()
    history = {}
    monkeypatch.setattr(pod_monitor, "_metrics_history", history)

    def top(*args):
        entered.set()
        assert release.wait(3)
        return {"cpu_raw": "20m", "memory_raw": "4Mi"}

    monitor.runner.get_pod_metrics = top
    assert monitor.call(server.start_polling).status_code == 200
    args, kwargs = server.start_metrics_polling.call_args
    assert pod_monitor.start_metrics_polling(*args, **kwargs)
    try:
        assert entered.wait(3)
        worker = pod_monitor._poll_threads["qa/orders/orders-0"]
        assert not pod_monitor.start_metrics_polling(*args, **kwargs)
        monitor.runner.get_pod_json.return_value = pod("uid-b")
        release.set()
        worker.join(3)
        assert not worker.is_alive()
        assert not history
    finally:
        release.set()
        pod_monitor.stop_metrics_polling("qa", "orders", "orders-0")


@pytest.mark.parametrize("view", [server.monitor_history, server.get_pod_logs,
                                  server.download_container_logs, server.start_polling])
def test_bound_container_rejects_same_pod_restart(monitor, view):
    response = monitor.call(view, pod_uid="uid-a", container_id="expired")
    assert response.status_code == 409
    server.start_metrics_polling.assert_not_called()
    monitor.runner._run.assert_not_called()


def test_history_container_binding_ignores_prior_restarts(monitor, monkeypatch):
    points = [{"pod_info": {"uid": "uid-a", "containers": [{"containerID": cid}]}, "cpu_m": n}
              for n, cid in enumerate(["old", "ctr-a"])]
    monkeypatch.setattr(pod_monitor, "_metrics_history", {"qa/orders/orders-0": points})
    response = monitor.call(server.monitor_history, pod_uid="uid-a", container_id="ctr-a")
    assert [row["cpu_m"] for row in response.json] == [1]


def test_event_error_is_distinct_from_empty_snapshot(monitor):
    del monitor.runner.get_pod_events
    monitor.runner._run.return_value = (1, "", "sensitive kubectl error")
    response = monitor.call(server.pod_snapshot)
    assert response.status_code == 200 and response.json["events"] == []
    assert response.json["events_error"] and "sensitive" not in response.json["events_error"]
    assert response.json["container_metrics"]["cpu"] == 10


def test_late_stop_cannot_cancel_new_instance(monkeypatch):
    from threading import Event

    key = "qa/orders/orders-0"
    stop = Event()
    monkeypatch.setattr(pod_monitor, "_poll_stop", {key: stop})
    member = pod_monitor._Subscription(("uid-a", "app", "ctr-b", 1), None, float("inf"))
    monkeypatch.setattr(pod_monitor, "_poll_subscribers", {key: {None: member}})
    pod_monitor.stop_metrics_polling("qa", "orders", "orders-0", uid="uid-a", container_id="ctr-a")
    assert not stop.is_set()
    pod_monitor.stop_metrics_polling("qa", "orders", "orders-0", uid="uid-a", container_id="ctr-b")
    assert stop.is_set()


def test_shared_worker_retains_other_subscribers(monitor, monkeypatch):
    from threading import Event

    monkeypatch.setattr(server, "stop_metrics_polling", pod_monitor.stop_metrics_polling)
    entered, release, completed = Event(), Event(), Event()
    key = "qa/orders/orders-0"
    args = ("qa", "orders", "orders-0")
    identity = ("uid-a", "app", "ctr-a", 0)
    monkeypatch.setattr(pod_monitor, "_metrics_history", {})

    def top(*args):
        entered.set()
        release.wait(4)
        return {"cpu_raw": "1m", "memory_raw": "3Mi"}

    def second():
        completed.set()
        return pod()

    def start(owner, guard):
        return pod_monitor.start_metrics_polling(monitor.runner, *args, "app", guard=guard,
                                                 identity=identity, subscriber=owner)

    monitor.runner.get_pod_metrics = top
    assert start((1, "tab-a"), pod)
    try:
        assert entered.wait(3)
        original = pod_monitor._poll_threads[key]
        assert not start((1, "tab-b"), pod)
        assert not start((2, "tab-a"), second)
        assert monitor.call(server.stop_polling, poll_id="tab-a").status_code == 200
        assert not pod_monitor.renew_metrics_polling(*args, (1, "tab-a"))
        assert pod_monitor.renew_metrics_polling(*args, (1, "tab-b"))
        assert monitor.call(server.monitor_history, poll_id="tab-a").status_code == 410
        assert monitor.call(server.monitor_history, poll_id="tab-b").status_code == 200
        assert monitor.call(server.stop_polling, poll_id="tab-b").status_code == 200
        assert not pod_monitor._poll_stop[key].is_set()
        assert pod_monitor._poll_threads[key] is original
        release.set()
        assert completed.wait(3)
        pod_monitor.stop_metrics_polling(*args, subscriber=(2, "tab-a"))
        assert not original.is_alive()
        assert key not in pod_monitor._poll_subscribers
    finally:
        release.set()
        pod_monitor.stop_metrics_polling(*args)


def test_expired_monitor_drops_inflight_sample(monitor, monkeypatch):
    from threading import Event

    key = "qa/orders/orders-0"
    entered, release = Event(), Event()
    monkeypatch.setattr(pod_monitor, "_metrics_history", {})

    def top(*args):
        entered.set()
        release.wait(4)
        return {"cpu_raw": "1m", "memory_raw": "3Mi"}

    monitor.runner.get_pod_metrics = top
    monitor.call(server.start_polling, poll_id="tab-a")
    args, kwargs = server.start_metrics_polling.call_args
    assert pod_monitor.start_metrics_polling(*args, **kwargs)
    try:
        assert entered.wait(3)
        thread = pod_monitor._poll_threads[key]
        with pod_monitor._poll_lock:
            pod_monitor._poll_subscribers[key][(1, "tab-a")].expires = 0
        release.set()
        thread.join(3)
        assert not thread.is_alive()
        assert key not in pod_monitor._metrics_history
    finally:
        release.set()
        pod_monitor.stop_metrics_polling("qa", "orders", "orders-0")


def test_missing_pod_usage_never_substitutes_container_memory(monitor):
    monitor.runner.exec_pod = Mock(return_value=(0, "8192", ""))
    point = pod_monitor._poll_point(monitor.runner, "orders", "orders-0", "app")
    assert point["mem_bytes"] is None and point["cpu_m"] is None
    monitor.runner.exec_pod.assert_not_called()


def test_pod_budget_and_container_limit_are_distinct(monitor):
    obj = monitor.runner.get_pod_json.return_value
    obj["spec"]["containers"][0]["resources"] = {"limits": {"cpu": "250m", "memory": "256Mi"}}
    obj["spec"]["containers"].append({
        "name": "sidecar", "image": "test",
        "resources": {"limits": {"cpu": "750m", "memory": "768Mi"}},
    })
    monitor.runner.get_pod_metrics.return_value = {"cpu_raw": "600m", "memory_raw": "512Mi"}
    top = monitor.call(server.pod_snapshot).json["top_metrics"]
    assert top["cpu_percent"] == 60 and top["cpu_limit_millicores"] == 1000
    assert top["memory_percent"] == 50 and top["memory_limit_bytes"] == 1073741824


def test_sibling_containers_share_pod_worker_and_own_stops(monitor, monkeypatch):
    from threading import Event

    key = "qa/orders/orders-0"
    args = ("qa", "orders", "orders-0")
    entered, release, verified = Event(), Event(), Event()
    live = monitor.runner.get_pod_json.return_value
    live["spec"]["containers"].append({"name": "sidecar", "image": "test"})
    live["status"]["containerStatuses"].append({"name": "sidecar", "containerID": "ctr-b", "restartCount": 0})
    monkeypatch.setattr(pod_monitor, "_metrics_history", {})
    monkeypatch.setattr(server, "stop_metrics_polling", pod_monitor.stop_metrics_polling)

    def top(*args):
        entered.set()
        release.wait(5)
        return {"cpu_raw": "60m", "memory_raw": "1Mi"}

    def start(name, token):
        assert monitor.call(server.start_polling, container=name, poll_id=token).status_code == 200
        positional, kwargs = server.start_metrics_polling.call_args
        return pod_monitor.start_metrics_polling(*positional, **kwargs)

    monitor.runner.get_pod_metrics = Mock(side_effect=top)
    assert start("app", "alpha")
    try:
        assert entered.wait(3)
        worker = pod_monitor._poll_threads[key]
        assert not start("sidecar", "beta")
        assert worker is pod_monitor._poll_threads[key]
        assert monitor.call(server.stop_polling, poll_id="beta", container_id="ctr-a").status_code == 200
        assert not pod_monitor.renew_metrics_polling(*args, (1, "beta"), container_id="ctr-a")
        assert pod_monitor.renew_metrics_polling(*args, (1, "beta"), container_id="ctr-b")
        assert monitor.call(server.stop_polling, poll_id="alpha", container_id="ctr-a").status_code == 200
        assert not pod_monitor.renew_metrics_polling(*args, (1, "alpha"))
        assert worker.is_alive()
        monitor.runner.get_pod_json.side_effect = lambda *a: (verified.set(), live)[1]
        release.set()
        assert verified.wait(3)
        import time
        for _ in range(100):
            if pod_monitor.get_metrics_history(*args):
                break
            time.sleep(0.01)
        for cid in ("ctr-a", "ctr-b"):
            assert [p["cpu_m"] for p in pod_monitor.get_metrics_history(*args, container_id=cid)] == [60]
        monitor.runner.get_pod_metrics.assert_called_once()
        monitor.call(server.stop_polling, poll_id="beta", container_id="ctr-b")
        assert not worker.is_alive()
    finally:
        release.set()
        pod_monitor.stop_metrics_polling(*args)


def test_sibling_restart_mid_sample_skips_ambiguous_point(monitor, monkeypatch):
    from threading import Event

    key = "qa/orders/orders-0"
    args = ("qa", "orders", "orders-0")
    before, after = pod(), pod()
    for obj, cid in ((before, "b"), (after, "c")):
        obj["status"]["containerStatuses"].append({"name": "proxy", "containerID": cid})
    # The app never restarted. Only the proxy changed while top was in progress.
    next_cycle, release = Event(), Event()
    reads = iter([before, after])

    def guard():
        obj = next(reads, None)
        if obj is None:
            next_cycle.set()
            release.wait(3)
            raise RuntimeError("end observation")
        return obj

    monkeypatch.setattr(pod_monitor, "POLL_INTERVAL", 0.01)
    monkeypatch.setattr(pod_monitor, "_metrics_history", {})
    monitor.runner.get_pod_metrics.return_value = {"cpu_raw": "40m", "memory_raw": "512Mi"}
    assert pod_monitor.start_metrics_polling(monitor.runner, *args, guard=guard,
                                             identity=("uid-a", "app", "ctr-a", 0), subscriber=(1, "tab"))
    try:
        assert next_cycle.wait(3)
        assert key not in pod_monitor._metrics_history
        monitor.runner.get_pod_metrics.assert_called_once()
    finally:
        release.set()
        pod_monitor.stop_metrics_polling(*args)


def test_cached_monitor_snapshot_preserves_timezone_aware_collection_timestamp(monitor):
    from datetime import datetime
    first = monitor.call(server.pod_snapshot)
    assert first.status_code == 200
    stamp = first.json["timestamp"]
    assert datetime.fromisoformat(stamp).utcoffset() is not None
    second = monitor.call(server.pod_snapshot)
    assert second.status_code == 200 and second.json["timestamp"] == stamp
    assert monitor.runner.get_pod_metrics.call_count == 1


@pytest.mark.parametrize("view", [server.get_pod_logs, server.download_container_logs])
def test_explicit_connected_pod_sibling_log_scope(monitor, view):
    live = monitor.runner.get_pod_json.return_value
    live["spec"]["containers"].append({"name": "sidecar", "image": "test"})
    live["status"]["containerStatuses"].append({"name": "sidecar", "containerID": "ctr-b", "restartCount": 1})
    args = dict(connection_id="c", connection_container="app", pod_uid="uid-a",
                container="sidecar", container_id="ctr-b")
    with monitor.call(view, **args) as result:
        assert result.status_code == 200
        if view == server.get_pod_logs:
            assert result.json["connection_id"] == "c"
            assert result.json["container_id"] == "ctr-b"
            assert result.json["container"] == "sidecar"
        else:
            assert "sidecar" in result.headers["Content-Disposition"]
    assert "-c" in monitor.runner._run.call_args.args[0]
    assert "sidecar" in monitor.runner._run.call_args.args[0]
    assert monitor.call(view, **{**args, "connection_container": "other"}).status_code == 409
    assert monitor.call(view, **{**args, "pod_name": "other"}).status_code == 409
    assert monitor.call(view, **{**args, "container_id": "old"}).status_code == 409
    assert monitor.call(view, **{**args, "container_id": ""}).status_code == 400
    assert monitor.call(view, **{**args, "connection_id": ""}).status_code == 400
    # A sibling selection is an explicit log-only operation, not a change to monitoring scope.
    assert monitor.call(server.pod_snapshot, **args).status_code == 409


def test_log_response_includes_exact_instance_receipt(monitor):
    result = monitor.call(server.get_pod_logs, connection_id="c", connection_container="app")
    assert result.status_code == 200
    assert result.json["connection_id"] == "c"
    assert result.json["pod_uid"] == "uid-a"
    assert result.json["container_id"] == "ctr-a"


def test_log_connection_anchor_changed_during_read(monitor):
    def change(*args, **kwargs):
        monitor.db.update("connections", {"container_name": "sidecar"}, "id=?", ("c",))
        return 0, "old log", ""
    monitor.runner._run.side_effect = change
    response = monitor.call(server.get_pod_logs, connection_id="c", connection_container="app")
    assert response.status_code == 409
    assert "old log" not in response.get_data(as_text=True)


@pytest.mark.parametrize("table", ["user_namespaces", "user_clusters"])
def test_sibling_log_scope_does_not_bypass_permission(monitor, table):
    monitor.db.delete(table, "user_id=?", (1,))
    result = monitor.call(server.get_pod_logs, connection_id="c", connection_container="app",
                          container="sidecar", pod_uid="uid-a", container_id="ctr-b")
    assert result.status_code == 403
    monitor.factory.assert_not_called()


def test_sibling_log_scope_requires_owned_connection(monitor):
    monitor.db.insert("users", dict(id=999, username="fixture-other-owner", password_hash="unused"))
    monitor.db.update("connections", {"owner_user_id": 999}, "id=?", ("c",))
    result = monitor.call(server.get_pod_logs, connection_id="c", connection_container="app",
                          container="sidecar", pod_uid="uid-a", container_id="ctr-b")
    assert result.status_code == 403
    monitor.factory.assert_not_called()
