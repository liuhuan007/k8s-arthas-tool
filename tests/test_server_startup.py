import importlib
import sys
import threading
from pathlib import Path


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


def test_initialize_runtime_services_runs_database_first_and_only_once(monkeypatch):
    import server
    from api import ai_chat, mcp_proxy, task_center
    from services import model_gateway

    calls = []
    monkeypatch.setattr(server, '_runtime_services_initialized', False)
    monkeypatch.setattr(server.db, 'initialize', lambda: calls.append('database'))
    monkeypatch.setattr(
        model_gateway,
        'initialize_model_gateway',
        lambda database: calls.append(('model_gateway', database)),
    )
    monkeypatch.setattr(mcp_proxy, 'init_mcp_tables', lambda: calls.append('mcp'))
    monkeypatch.setattr(ai_chat, 'init_ai_tables', lambda: calls.append('ai'))
    monkeypatch.setattr(task_center, 'start_task_scheduler', lambda: calls.append('task_scheduler'))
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

    server.initialize_runtime_services()
    server.initialize_runtime_services()

    assert calls == [
        'database',
        ('model_gateway', server.db),
        'mcp',
        'ai',
        'output_dir',
        'cluster_seed',
        'task_scheduler',
        'cleanup',
        'anomaly',
        'connections',
        'recovery',
    ]


def test_main_uses_the_explicit_runtime_initializer_without_duplicate_database_init():
    source = Path('server.py').read_text(encoding='utf-8')
    main_block = source.split('if __name__ == "__main__":', 1)[1]

    assert main_block.count('initialize_runtime_services()') == 1
    assert 'db.initialize()' not in main_block
