import importlib
import sys
import threading
from pathlib import Path

import pytest


def test_import_server_does_not_initialize_runtime_services(monkeypatch):
    from api import ai_chat, mcp_proxy, task_center
    from backend import Config
    from backend import app_context
    from models import db
    from services import model_gateway
    from services.connection_recovery_service import ConnectionRecoveryService

    def fail(name):
        def _fail(*args, **kwargs):
            raise AssertionError(f'{name} ran while importing server')
        return _fail

    monkeypatch.setattr(db, 'initialize', fail('Database.initialize'))
    monkeypatch.setattr(model_gateway, 'initialize_model_gateway', fail('initialize_model_gateway'))
    monkeypatch.setattr(mcp_proxy, 'init_mcp_tables', fail('init_mcp_tables'))
    monkeypatch.setattr(ai_chat, 'init_ai_tables', fail('init_ai_tables'))
    monkeypatch.setattr(task_center, 'start_task_scheduler', fail('start_task_scheduler'))
    monkeypatch.setattr(ConnectionRecoveryService, 'recover_on_startup', fail('connection recovery'))
    monkeypatch.setattr(threading.Thread, 'start', fail('thread start'))

    output_dir = Path(Config.OUTPUT_DIR)
    original_mkdir = Path.mkdir

    def guarded_mkdir(path, *args, **kwargs):
        if path == output_dir:
            raise AssertionError('output directory created while importing server')
        return original_mkdir(path, *args, **kwargs)

    monkeypatch.setattr(Path, 'mkdir', guarded_mkdir)
    monkeypatch.setattr(app_context, '_state_manager', None)
    monkeypatch.setattr(app_context, 'connection_pool', None)
    sys.modules.pop('server', None)

    server = importlib.import_module('server')

    assert server.app is not None
    assert app_context._state_manager is None
    assert app_context.get_connection_pool() is None


def test_initialize_runtime_services_runs_preflight_first_and_only_once(monkeypatch):
    import server
    from api import ai_chat, mcp_proxy, task_center
    from services import model_gateway
    from services.agent_harness import evidence_delivery
    from services.startup_preflight import StartupSnapshot, StartupStatus

    calls = []
    checks = {
        'python': {'ok': True, 'version': '3.11.0'},
        'runtime': {'ok': True, 'name': 'builtin'},
        'paths_and_secrets': {'ok': True},
        'database': {'ok': True, 'state': 'CURRENT'},
    }

    class FakePreflight:
        def __init__(self, database):
            calls.append(('preflight_construct', database))

        def run(self, *, initialize_database):
            calls.append(('preflight_run', initialize_database))
            return StartupSnapshot(StartupStatus.READY, checks=checks)

    monkeypatch.setattr(server, '_runtime_services_initialized', False)
    monkeypatch.setattr(server, '_startup_state', server.StartupState())
    monkeypatch.setattr(server, 'StartupPreflight', FakePreflight)
    monkeypatch.setattr(
        model_gateway,
        'initialize_model_gateway',
        lambda database: calls.append(('model_gateway', database)),
    )
    monkeypatch.setattr(mcp_proxy, 'init_mcp_tables', lambda: calls.append('mcp'))
    monkeypatch.setattr(ai_chat, 'init_ai_tables', lambda: calls.append('ai'))
    monkeypatch.setattr(task_center, 'start_task_scheduler', lambda: calls.append('task_scheduler'))
    monkeypatch.setattr(
        evidence_delivery,
        'get_evidence_delivery_service',
        lambda database: calls.append(('evidence_delivery', database)),
    )
    monkeypatch.setattr(server, '_sync_clusters_to_db', lambda: calls.append('cluster_seed'))
    monkeypatch.setattr(server, '_start_cleanup_scheduler', lambda: calls.append('cleanup'))
    monkeypatch.setattr(server, '_start_anomaly_detector', lambda: calls.append('anomaly'))
    monkeypatch.setattr(server, '_initialize_connection_runtime', lambda: calls.append('connections'))
    monkeypatch.setattr(server, '_recover_connections_on_startup', lambda: calls.append('recovery'))
    monkeypatch.setattr(
        Path,
        'mkdir',
        lambda path, **kwargs: calls.append('output_dir') if path == server.OUTPUT_DIR else None,
    )

    first = server.initialize_runtime_services()
    second = server.initialize_runtime_services()

    assert first.status == StartupStatus.READY
    assert second == first
    assert calls == [
        ('preflight_construct', server.db()),
        ('preflight_run', True),
        ('model_gateway', server.db),
        'mcp',
        'ai',
        'output_dir',
        'cluster_seed',
        'task_scheduler',
        ('evidence_delivery', server.db()),
        'cleanup',
        'anomaly',
        'connections',
        'recovery',
    ]


def test_preflight_failure_starts_no_background_services(monkeypatch):
    import server
    from api import ai_chat, mcp_proxy, task_center
    from services import model_gateway
    from services.agent_harness import evidence_delivery
    from services.startup_preflight import StartupContractError, StartupStatus

    calls = []

    class FailingPreflight:
        def __init__(self, database):
            calls.append('preflight')

        def run(self, *, initialize_database):
            raise StartupContractError(
                'database_incompatible',
                {'database': {'ok': False, 'reason_code': 'database_incompatible'}},
            )

    monkeypatch.setattr(server, '_runtime_services_initialized', False)
    monkeypatch.setattr(server, '_startup_state', server.StartupState())
    monkeypatch.setattr(server, 'StartupPreflight', FailingPreflight)
    monkeypatch.setattr(model_gateway, 'initialize_model_gateway', lambda database: calls.append('model'))
    monkeypatch.setattr(mcp_proxy, 'init_mcp_tables', lambda: calls.append('mcp'))
    monkeypatch.setattr(ai_chat, 'init_ai_tables', lambda: calls.append('ai'))
    monkeypatch.setattr(task_center, 'start_task_scheduler', lambda: calls.append('scheduler'))
    monkeypatch.setattr(
        evidence_delivery,
        'get_evidence_delivery_service',
        lambda database: calls.append('evidence_delivery'),
    )
    monkeypatch.setattr(server, '_start_cleanup_scheduler', lambda: calls.append('cleanup'))
    monkeypatch.setattr(server, '_start_anomaly_detector', lambda: calls.append('anomaly'))
    monkeypatch.setattr(server, '_initialize_connection_runtime', lambda: calls.append('connections'))
    monkeypatch.setattr(server, '_recover_connections_on_startup', lambda: calls.append('recovery'))

    with pytest.raises(StartupContractError, match='database_incompatible'):
        server.initialize_runtime_services()

    snapshot = server._startup_state.snapshot()
    assert snapshot.status == StartupStatus.FAILED
    assert snapshot.safe_reason_code == 'database_incompatible'
    assert calls == ['preflight']


def test_health_reflects_initializing_ready_and_failed_states(monkeypatch):
    import server
    from services.startup_preflight import StartupState

    state = StartupState()
    monkeypatch.setattr(server, '_startup_state', state)
    client = server.app.test_client()

    initializing = client.get('/api/health')
    assert initializing.status_code == 503
    assert initializing.get_json() == {
        'ok': False,
        'status': 'initializing',
        'reason_code': 'startup_not_ready',
    }

    state.begin()
    state.ready({
        'runtime': {'name': 'builtin'},
        'database': {'state': 'CURRENT'},
    })
    monkeypatch.setattr(server._runtime_health, 'snapshot', lambda: {'issues': []})
    ready = client.get('/api/health')
    assert ready.status_code == 200
    assert ready.get_json() == {
        'ok': True,
        'status': 'ready',
        'version': 'release',
        'runtime': 'builtin',
        'database': 'current',
    }

    state.fail('database_incompatible')
    failed = client.get('/api/health')
    assert failed.status_code == 503
    assert failed.get_json() == {
        'ok': False,
        'status': 'failed',
        'reason_code': 'database_incompatible',
    }


def test_main_uses_the_explicit_runtime_initializer_without_duplicate_database_init():
    source = Path('server.py').read_text(encoding='utf-8')
    main_block = source.rsplit('if __name__ == "__main__":', 1)[1]

    assert main_block.count('initialize_runtime_services()') == 1
    assert 'db.initialize()' not in main_block


def test_runtime_cleanup_stops_evidence_delivery_even_if_connections_fail(monkeypatch):
    import server
    from services.agent_harness import evidence_delivery

    calls = []

    class BrokenConnection:
        def disconnect(self):
            raise RuntimeError('connection cleanup failed')

    monkeypatch.setattr(server, '_connections', {'broken': {'conn': BrokenConnection()}})
    monkeypatch.setattr(server, '_connections_lock', threading.Lock())
    monkeypatch.setattr(server, '_anomaly_detector', None, raising=False)
    monkeypatch.setattr(
        evidence_delivery,
        'stop_evidence_delivery_service',
        lambda database: calls.append(('evidence_delivery', database)) or True,
    )
    from backend import app_context
    monkeypatch.setattr(app_context, 'get_connection_pool', lambda: None)

    server._cleanup_runtime_services()

    assert calls == [('evidence_delivery', server.db())]


def test_start_anomaly_detector_retains_started_instance(monkeypatch):
    import server
    from services import anomaly_detector

    calls = []

    class FakeDetector:
        def start(self, *, interval_seconds):
            calls.append(("start", interval_seconds))

    detector = FakeDetector()
    monkeypatch.setattr(anomaly_detector, "get_anomaly_detector", lambda db: detector)
    monkeypatch.setattr(server, "_anomaly_detector", None, raising=False)

    server._start_anomaly_detector()

    assert server._anomaly_detector is detector
    assert calls == [("start", 60)]


def test_runtime_cleanup_stops_anomaly_detector_even_if_other_cleanup_fails(monkeypatch):
    import server
    from services.agent_harness import evidence_delivery

    calls = []

    class FakeDetector:
        def stop(self):
            calls.append("anomaly_stop")

    class BrokenConnection:
        def disconnect(self):
            raise RuntimeError("connection cleanup failed")

    monkeypatch.setattr(server, "_anomaly_detector", FakeDetector(), raising=False)
    monkeypatch.setattr(server, "_connections", {"broken": {"conn": BrokenConnection()}})
    monkeypatch.setattr(server, "_connections_lock", threading.Lock())
    monkeypatch.setattr(
        evidence_delivery,
        "stop_evidence_delivery_service",
        lambda database: (_ for _ in ()).throw(RuntimeError("evidence cleanup failed")),
    )
    from backend import app_context, pod_monitor
    monkeypatch.setattr(pod_monitor, "stop_all_metrics_polling", lambda: None)
    monkeypatch.setattr(app_context, "get_connection_pool", lambda: None)

    server._cleanup_runtime_services()

    assert calls == ["anomaly_stop"]
    assert server._anomaly_detector is None
