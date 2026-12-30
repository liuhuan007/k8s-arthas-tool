import ast
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from models.db import Database
from services import task_logs_cleanup_service as cleanup_module


TASK_LOG_COLUMNS = {
    'id', 'task_id', 'capability_id', 'user_id', 'session_id', 'plan_step_id',
    'action_id', 'status', 'execution_mode', 'execution_type', 'target_json',
    'params_json', 'result_json', 'exit_code', 'duration_ms', 'started_at',
    'finished_at', 'error_message', 'log_path', 'connection_snapshot_json',
    'capability_snapshot_json', 'created_at',
}
REMOVED_TASK_LOG_COLUMNS = {
    'run_type', 'stdout', 'stderr', 'work_dir', 'is_archived', 'retention_days',
}
PRODUCTION_FILES = (
    'api/task_center.py',
    'services/task_execution_gateway.py',
    'services/workflow_engine.py',
    'services/agent_tool_gateway.py',
    'services/task_logs_cleanup_service.py',
    'services/profiler_service.py',
)


@pytest.fixture
def cleanup_database(tmp_path, monkeypatch):
    database = Database.for_path(tmp_path / 'cleanup.db')
    database.initialize()
    monkeypatch.setattr(cleanup_module, 'db', database)
    return database


def _timestamp(days_ago):
    return (datetime.now() - timedelta(days=days_ago)).strftime('%Y-%m-%d %H:%M:%S')


def _insert_task_log(database, run_id, status, finished_at):
    database.insert('task_logs', {
        'id': run_id,
        'user_id': 1,
        'status': status,
        'execution_mode': 'manual',
        'execution_type': 'script',
        'finished_at': finished_at,
    })


@pytest.mark.parametrize("status", ["starting", "running"])
def test_archive_must_not_cascade_an_unresolved_sampling(cleanup_database, status):
    db = cleanup_database
    db.insert("connections", dict(id="conn", cluster_name="qa", namespace="orders", pod_name="app"))
    _insert_task_log(db, "run-interrupted", "failed", _timestamp(40))
    _insert_task_log(db, "run-finished", "success", _timestamp(40))
    db.insert("profiler_tasks", dict(id="job", run_id="run-interrupted", connection_id="conn",
                                     type="cpu", status=status))
    cleanup_module.TaskLogsCleanupService().cleanup_expired_logs()
    assert db.exists("profiler_tasks", "id=? AND status=?", ("job", status))
    assert db.exists("task_logs", "id=?", ("run-interrupted",))
    assert db.fetch_all("SELECT id FROM task_logs_archive") == [{"id": "run-finished"}]
    db.update("profiler_tasks", {"status": "failed"}, "id=?", ("job",))
    cleanup_module.TaskLogsCleanupService().cleanup_expired_logs()
    assert db.exists("task_logs_archive", "id=?", ("run-interrupted",))


def test_cleanup_archives_expired_finished_rows_then_deletes_active_copy(cleanup_database):
    cleanup_database.update(
        'system_configs', {'value': '30'}, 'key = ?', ('task_logs.retention_days',),
    )
    _insert_task_log(cleanup_database, 'run-old-success', 'success', _timestamp(40))
    _insert_task_log(cleanup_database, 'run-old-failed', 'failed', _timestamp(40))
    _insert_task_log(cleanup_database, 'run-old-running', 'running', None)
    _insert_task_log(cleanup_database, 'run-new-success', 'success', _timestamp(2))

    cleanup_module.TaskLogsCleanupService().cleanup_expired_logs()

    active_ids = {
        row['id'] for row in cleanup_database.fetch_all('SELECT id FROM task_logs ORDER BY id')
    }
    archive_rows = cleanup_database.fetch_all(
        'SELECT id, execution_type, archived_at FROM task_logs_archive ORDER BY id'
    )
    assert active_ids == {'run-new-success', 'run-old-running'}
    assert [row['id'] for row in archive_rows] == ['run-old-failed', 'run-old-success']
    assert all(row['execution_type'] == 'script' for row in archive_rows)
    assert all(row['archived_at'] for row in archive_rows)


def test_cleanup_replaces_stale_archive_before_deleting_active_copy(cleanup_database):
    cleanup_database.update(
        'system_configs', {'value': '30'}, 'key = ?', ('task_logs.retention_days',),
    )
    _insert_task_log(cleanup_database, 'run-duplicate', 'success', _timestamp(40))
    cleanup_database.update(
        'task_logs', {'result_json': '{"summary":{"message":"current"}}'},
        'id = ?', ('run-duplicate',),
    )
    cleanup_database.insert('task_logs_archive', {
        'id': 'run-duplicate',
        'user_id': 1,
        'status': 'success',
        'execution_mode': 'manual',
        'execution_type': 'script',
        'result_json': '{"summary":{"message":"stale"}}',
        'created_at': _timestamp(60),
        'finished_at': _timestamp(60),
        'archived_at': _timestamp(60),
    })

    cleanup_module.TaskLogsCleanupService().cleanup_expired_logs()

    assert cleanup_database.fetch_one(
        'SELECT id FROM task_logs WHERE id = ?', ('run-duplicate',),
    ) is None
    archived = cleanup_database.fetch_one(
        'SELECT result_json FROM task_logs_archive WHERE id = ?', ('run-duplicate',),
    )
    assert archived['result_json'] == '{"summary":{"message":"current"}}'


def test_cleanup_rolls_back_archive_when_source_delete_fails(cleanup_database):
    cleanup_database.update(
        'system_configs', {'value': '30'}, 'key = ?', ('task_logs.retention_days',),
    )
    _insert_task_log(cleanup_database, 'run-delete-fails', 'success', _timestamp(40))
    cleanup_database.execute('''
        CREATE TRIGGER reject_task_log_delete
        BEFORE DELETE ON task_logs
        BEGIN
            SELECT RAISE(ABORT, 'delete rejected');
        END
    ''')

    cleanup_module.TaskLogsCleanupService().cleanup_expired_logs()

    assert cleanup_database.fetch_one(
        'SELECT id FROM task_logs WHERE id = ?', ('run-delete-fails',),
    ) == {'id': 'run-delete-fails'}
    assert cleanup_database.fetch_one(
        'SELECT id FROM task_logs_archive WHERE id = ?', ('run-delete-fails',),
    ) is None


def test_cleanup_old_archives_uses_global_archive_retention(cleanup_database):
    cleanup_database.update(
        'system_configs', {'value': '30'}, 'key = ?', ('task_logs_archive.retention_days',),
    )
    for run_id, archived_at in (
        ('archive-old', _timestamp(60)),
        ('archive-new', _timestamp(2)),
    ):
        cleanup_database.insert('task_logs_archive', {
            'id': run_id,
            'user_id': 1,
            'status': 'success',
            'execution_mode': 'manual',
            'execution_type': 'script',
            'created_at': archived_at,
            'finished_at': archived_at,
            'archived_at': archived_at,
        })

    cleanup_module.TaskLogsCleanupService().cleanup_old_archives()

    rows = cleanup_database.fetch_all('SELECT id FROM task_logs_archive ORDER BY id')
    assert rows == [{'id': 'archive-new'}]


def test_cleanup_stats_counts_active_and_archive_tables(cleanup_database):
    _insert_task_log(cleanup_database, 'run-active', 'running', None)
    cleanup_database.insert('task_logs_archive', {
        'id': 'run-archived',
        'user_id': 1,
        'status': 'success',
        'execution_mode': 'manual',
        'execution_type': 'script',
        'created_at': _timestamp(40),
        'finished_at': _timestamp(40),
        'archived_at': _timestamp(2),
    })

    stats = cleanup_module.TaskLogsCleanupService().get_cleanup_stats()

    assert stats['active_logs'] == 1
    assert stats['archived_logs'] == 1


def test_task_log_production_writes_use_only_authoritative_schema_fields():
    root = Path(__file__).resolve().parents[1]
    for relative_path in PRODUCTION_FILES:
        tree = ast.parse((root / relative_path).read_text(encoding='utf-8'))
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call) or len(node.args) < 2:
                continue
            function = node.func
            if not isinstance(function, ast.Attribute) or function.attr not in {'insert', 'update'}:
                continue
            table = node.args[0]
            values = node.args[1]
            if not isinstance(table, ast.Constant) or table.value != 'task_logs':
                continue
            if not isinstance(values, ast.Dict):
                continue
            keys = {
                key.value for key in values.keys
                if isinstance(key, ast.Constant) and isinstance(key.value, str)
            }
            assert keys <= TASK_LOG_COLUMNS, f'{relative_path}: {sorted(keys - TASK_LOG_COLUMNS)}'
            assert not (keys & REMOVED_TASK_LOG_COLUMNS)


def test_removed_task_log_and_checksum_authorities_have_no_production_references():
    root = Path(__file__).resolve().parents[1]
    task_center_source = (root / 'api/task_center.py').read_text(encoding='utf-8')
    cleanup_source = (root / 'services/task_logs_cleanup_service.py').read_text(encoding='utf-8')
    gateway_source = (root / 'services/task_execution_gateway.py').read_text(encoding='utf-8')

    assert 'checksum' not in task_center_source
    assert 'run_type' not in task_center_source
    assert 'run_type' not in gateway_source
    assert 'is_archived' not in cleanup_source
