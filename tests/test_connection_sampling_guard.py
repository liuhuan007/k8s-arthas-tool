"""Connection lifecycle must not release a Pod while sampling is in flight."""
from types import SimpleNamespace
from unittest.mock import Mock

import pytest


@pytest.fixture
def case(conformant_database, monkeypatch):
    import server
    from api import arthas_routes, connection_detail, pool_apis
    from models.db import Database

    db = Database.for_path(conformant_database)
    for name in ("source", "target"):
        db.insert("connections", dict(id=name, cluster_name="prod", namespace="orders",
                                      pod_name=name, owner_user_id=1, status="stale"))
    db.insert("profiler_tasks", dict(id="job", connection_id="source", type="cpu", mode="cpu",
                                     status="running", cluster_name="prod", namespace="orders",
                                     pod_name="source", user_id=1))
    unregister = Mock()
    for module in (server, arthas_routes, connection_detail, pool_apis):
        monkeypatch.setattr(module, "current_user", SimpleNamespace(is_admin=True, id=1))
        monkeypatch.setattr(module, "_db" if module is pool_apis else "db", db)
    for module, prefix in ((server, "_"), (arthas_routes, "")):
        monkeypatch.setattr(module, prefix + "get_connection_entry", lambda _: {"owner_user_id": 1})
        monkeypatch.setattr(module, prefix + "check_conn_owner", lambda _: True)
        monkeypatch.setattr(module, prefix + "unregister_connection", unregister)
    monkeypatch.setattr(pool_apis, "_check_conn_owner", lambda _: True)
    monkeypatch.setattr(pool_apis, "unregister_connection", unregister)
    monkeypatch.setattr("backend.app_context.unregister_connection", unregister)

    def call(handler, *args, **payload):
        with server.app.test_request_context("/", method="POST", json=payload):
            return server.app.make_response(handler.__wrapped__(*args))

    return SimpleNamespace(db=db, server=server, pool=pool_apis, detail=connection_detail,
                           routes=arthas_routes, call=call, unregister=unregister)


@pytest.mark.parametrize("path", ["disconnect", "blueprint", "pool", "detail", "cleanup", "service"])
@pytest.mark.parametrize("status", ["starting", "running"])
def test_removal_never_cascades_active_sampling(case, path, status):
    from services.connection_recovery_service import ConnectionRecoveryService

    case.db.update("profiler_tasks", {"status": status}, "id=?", ("job",))
    if path == "service":
        result = ConnectionRecoveryService(case.db).cleanup_stale()
        assert result["cleaned"] == ["target"]
    elif path == "cleanup":
        result = case.call(case.server.cleanup_stale_connections, connection_ids=["source"]).json
        assert not result["cleaned"] and result["busy"] == ["source"]
    else:
        if path == "pool":
            response = case.call(case.pool.pool_remove, "source")
        elif path == "detail":
            response = case.call(case.detail.delete_connection, "source")
        else:
            module = case.routes if path == "blueprint" else case.server
            response = case.call(module.arthas_disconnect, conn_id="source")
        assert response.status_code == 409
    case.unregister.assert_not_called()
    assert case.db.exists("connections", "id=?", ("source",))
    assert case.db.exists("profiler_tasks", "id=? AND status=?", ("job", status))


def test_switch_cannot_cancel_orphaned_sampling(case):
    response = case.call(case.detail.switch_connection, "source", target_connection_id="target",
                         cancel_tasks=True)
    assert response.status_code == 409
    assert case.db.exists("profiler_tasks", "id=? AND status='running'", ("job",))


def test_switch_waits_for_worker_before_connection_removal(case, monkeypatch, tmp_path):
    from threading import Event
    from services import profiler_service

    service = profiler_service.ProfilerService()
    service.db = case.db
    service.output_root = tmp_path
    service._write_to_diagnosis_history = Mock()
    monkeypatch.setattr(profiler_service, "get_profiler_service", lambda: service)
    entered, release = Event(), Event()

    def sample(**kwargs):
        entered.set()
        assert release.wait(10)
        return {"status": "failed"}

    workflow = Mock(logs=[], remote_sampling_pending=False)
    workflow.run.side_effect = sample
    service.workflow_factory = Mock(return_value=workflow)
    conn = SimpleNamespace(target=SimpleNamespace(cluster_name="prod", namespace="orders", pod_name="source"))
    case.db.update("profiler_tasks", {"status": "pending"}, "id=?", ("job",))
    assert service.start_task("job", conn)["success"]
    try:
        assert entered.wait(5)
        switch = case.call(case.detail.switch_connection, "source", target_connection_id="target",
                           cancel_tasks=True)
        assert switch.status_code == 200
        assert switch.json["data"]["stop_requested"] == ["job"]
        assert switch.json["data"]["cancelled_tasks"] == []
        workflow.cancel.assert_called_once()
        assert case.call(case.pool.pool_remove, "source").status_code == 409
        assert case.db.exists("profiler_tasks", "id=? AND status='running'", ("job",))
    finally:
        release.set()
        assert service.wait_for_task("job", 5)
    assert case.db.exists("profiler_tasks", "id=? AND status='stopped'", ("job",))
    assert case.call(case.pool.pool_remove, "source").status_code == 200
    case.unregister.assert_called_once_with("source")


def test_cleanup_skips_busy_connection_and_reports_partial_result(case):
    response = case.call(case.server.cleanup_stale_connections, connection_ids=["source", "target"])
    assert response.status_code == 409
    assert response.json["cleaned"] == ["target"] and response.json["busy"] == ["source"]
    case.unregister.assert_called_once_with("target")
    assert case.db.exists("profiler_tasks", "id=?", ("job",))


def test_switch_requires_task_permission_even_for_connection_owner(case, monkeypatch):
    monkeypatch.setattr(case.detail, "current_user", SimpleNamespace(is_admin=False, id=1))
    case.db.update("profiler_tasks", {"user_id": None}, "id=?", ("job",))
    stop = Mock()
    monkeypatch.setattr("services.profiler_service.get_profiler_service", stop)
    response = case.call(case.detail.switch_connection, "source", target_connection_id="target",
                         cancel_tasks=True)
    assert response.status_code == 403
    stop.assert_not_called()
    assert case.call(case.detail.switch_connection, "source", target_connection_id="target",
                     cancel_tasks="false").status_code == 400
    assert case.call(case.detail.switch_connection, "source", target_connection_id="target",
                     cancel_tasks=False).status_code == 200
    stop.assert_not_called()


@pytest.mark.parametrize("parent", [False, True])
def test_reservation_between_lookup_and_delete_is_preserved(case, monkeypatch, parent):
    from services.profiler_service import ProfilerService

    service = ProfilerService()
    service.db = case.db
    case.db.update("profiler_tasks", {"status": "pending"}, "id=?", ("job",))
    delete = case.db.delete

    def reserve_before_delete(*args):
        case.db.update("profiler_tasks", {"status": "starting"}, "id=?", ("job",))
        return delete(*args)

    monkeypatch.setattr(case.db, "delete", reserve_before_delete)
    if parent:
        assert case.call(case.detail.delete_connection, "source").status_code == 409
        case.unregister.assert_not_called()
    else:
        assert not service.delete_task("job")["success"]
    assert case.db.exists("profiler_tasks", "id=? AND status='starting'", ("job",))
