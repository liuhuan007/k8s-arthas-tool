import importlib
import inspect
import re
import sqlite3
from pathlib import Path
from types import SimpleNamespace

import pytest
from flask import Flask

from backend.config import Config
from models import db as db_module
from models.db import Database


REQUIRED_TABLES = {
    "users",
    "user_clusters",
    "user_namespaces",
    "clusters",
    "connections",
    "arthas_command_logs",
    "profiler_tasks",
    "audit_logs",
    "model_configs",
    "agent_sessions",
    "agent_events",
    "agent_delegation_tasks",
    "diagnosis_reports",
    "mcp_tokens",
    "task_logs",
    "step_logs",
    "task_logs_archive",
    "system_configs",
    "health_check_logs",
    "skill_registry",
    "skill_marketplace",
    "diagnosis_capabilities",
    "tool_packages",
    "script_templates",
    "task_definitions",
    "task_schedules",
    "tool_package_distributions",
    "diagnosis_cases",
    "case_matches",
    "anomaly_events",
    "alert_rules",
    "alert_notifications",
}

DELETED_TABLES = {
    "ai_chat_history",
    "ai_config",
    "arthas_commands",
    "scheduler_tasks",
    "scheduler_runs",
    "scheduler_schedules",
    "scheduled_tasks",
    "scheduler_executions",
    "task_runs",
    "task_artifacts",
    "script_tools",
    "quick_actions",
    "capability_user_groups",
    "user_group_members",
    "tool_distributions",
    "agent_expert_tasks",
}


@pytest.fixture
def authority_database(tmp_path):
    original_db_file = Config.DB_FILE
    Config.DB_FILE = str(tmp_path / "authority.db")
    Database._instance = None
    db_module._db_instance = None
    database = Database()
    database.initialize()
    yield database
    Database._instance = None
    db_module._db_instance = None
    Config.DB_FILE = original_db_file


def _columns(database, table):
    return [row["name"] for row in database.fetch_all(f"PRAGMA table_info({table})")]


def _table_names(database):
    rows = database.fetch_all("SELECT name FROM sqlite_master WHERE type = 'table'")
    return {row["name"] for row in rows}


def _index_columns(database, table):
    indexes = {}
    for index in database.fetch_all(f"PRAGMA index_list({table})"):
        indexes[index["name"]] = [
            row["name"]
            for row in database.fetch_all(f"PRAGMA index_info({index['name']})")
        ]
    return indexes


def test_fresh_database_installs_all_authoritative_tables(authority_database):
    tables = _table_names(authority_database)

    assert REQUIRED_TABLES <= tables
    assert not (DELETED_TABLES & tables)


def test_database_initialize_only_calls_schema_installer():
    database_module = importlib.import_module("models.db")
    source_path = Path(database_module.__file__)
    source = source_path.read_text(encoding="utf-8")

    assert "install_schema" in inspect.getsource(Database.initialize)
    assert re.search(r"CREATE TABLE|ALTER TABLE|RENAME TO", source) is None


def test_install_schema_rolls_back_the_whole_installation(tmp_path, monkeypatch):
    import models.schema as schema

    database_path = tmp_path / "rollback.db"
    connection = sqlite3.connect(database_path)
    monkeypatch.setattr(
        schema,
        "INDEX_STATEMENTS",
        schema.INDEX_STATEMENTS + ("CREATE INDEX broken_index ON missing_table(id)",),
    )

    with pytest.raises(sqlite3.OperationalError):
        schema.install_schema(connection)

    tables = {
        row[0]
        for row in connection.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'"
        ).fetchall()
    }
    connection.close()
    assert tables == set()


def test_agent_role_schema_uses_only_role_key(authority_database):
    assert _columns(authority_database, "agent_delegation_tasks") == [
        "id",
        "session_id",
        "parent_task_id",
        "role_key",
        "status",
        "input_json",
        "output_json",
        "error_message",
        "started_at",
        "finished_at",
        "created_at",
    ]
    assert "expert_key" not in _columns(authority_database, "agent_events")
    assert "role_key" in _columns(authority_database, "agent_events")

    foreign_keys = {
        (row["from"], row["table"], row["to"], row["on_delete"])
        for row in authority_database.fetch_all(
            "PRAGMA foreign_key_list(agent_delegation_tasks)"
        )
    }
    assert foreign_keys == {
        ("session_id", "agent_sessions", "id", "CASCADE"),
        ("parent_task_id", "agent_delegation_tasks", "id", "SET NULL"),
    }
    indexes = _index_columns(authority_database, "agent_delegation_tasks")
    assert indexes["idx_agent_delegation_tasks_session_status_created"] == [
        "session_id",
        "status",
        "created_at",
    ]
    assert indexes["idx_agent_delegation_tasks_parent"] == ["parent_task_id"]


def test_agent_events_persist_role_start_and_role_result(authority_database):
    user_id = authority_database.fetch_one(
        "SELECT id FROM users ORDER BY id LIMIT 1"
    )["id"]
    authority_database.execute(
        """INSERT INTO agent_sessions
           (id, user_id, scene, scope_type, scope_json)
           VALUES (?, ?, ?, ?, ?)""",
        ("session-role-events", user_id, "diagnosis", "service", "{}"),
    )

    for sequence_no, event_type, status in (
        (1, "role_start", "running"),
        (2, "role_result", "completed"),
    ):
        authority_database.execute(
            """INSERT INTO agent_events
               (id, session_id, sequence_no, event_type, role_key, status)
               VALUES (?, ?, ?, ?, ?, ?)""",
            (
                f"event-{sequence_no}",
                "session-role-events",
                sequence_no,
                event_type,
                "jvm-role",
                status,
            ),
        )

    rows = authority_database.fetch_all(
        "SELECT event_type, role_key, status FROM agent_events ORDER BY sequence_no"
    )
    assert rows == [
        {"event_type": "role_start", "role_key": "jvm-role", "status": "running"},
        {"event_type": "role_result", "role_key": "jvm-role", "status": "completed"},
    ]


def test_execution_tables_keep_only_closed_loop_fields(authority_database):
    task_columns = _columns(authority_database, "task_logs")
    assert task_columns == [
        "id",
        "task_id",
        "capability_id",
        "user_id",
        "session_id",
        "plan_step_id",
        "action_id",
        "status",
        "execution_mode",
        "execution_type",
        "target_json",
        "params_json",
        "result_json",
        "exit_code",
        "duration_ms",
        "started_at",
        "finished_at",
        "error_message",
        "log_path",
        "connection_snapshot_json",
        "capability_snapshot_json",
        "created_at",
    ]
    assert not {
        "run_type",
        "is_archived",
        "retention_days",
        "ai_analysis_result",
        "anomaly_event_id",
        "stdout",
        "stderr",
        "work_dir",
    } & set(task_columns)

    assert _columns(authority_database, "step_logs") == [
        "id",
        "run_id",
        "session_id",
        "plan_step_id",
        "action_id",
        "evidence_refs_json",
        "step_number",
        "step_name",
        "step_type",
        "status",
        "result_json",
        "log_path",
        "duration_ms",
        "error_message",
        "started_at",
        "finished_at",
        "created_at",
    ]
    step_foreign_keys = {
        (row["from"], row["table"], row["to"], row["on_delete"])
        for row in authority_database.fetch_all("PRAGMA foreign_key_list(step_logs)")
    }
    assert ("run_id", "task_logs", "id", "CASCADE") in step_foreign_keys

    archive_columns = _columns(authority_database, "task_logs_archive")
    assert archive_columns == task_columns + ["archived_at"]
    assert "is_archived" not in archive_columns


def test_case_connection_tool_and_template_authority(authority_database):
    connection_columns = _columns(authority_database, "connections")
    assert "owner_user_id" in connection_columns
    assert "user_id" not in connection_columns

    tool_columns = _columns(authority_database, "tool_packages")
    assert "sha256" in tool_columns
    assert "checksum" not in tool_columns

    case_columns = _columns(authority_database, "diagnosis_cases")
    assert {
        "scope_type",
        "scope_key",
        "scope_json",
        "source_session_id",
        "source_report_id",
        "evidence_run_ids_json",
        "applicability",
    } <= set(case_columns)
    match_columns = _columns(authority_database, "case_matches")
    assert {"session_id", "case_id", "report_id", "match_reason_json", "status"} <= set(
        match_columns
    )
    assert "execution_id" not in match_columns

    profiler_columns = _columns(authority_database, "profiler_tasks")
    assert profiler_columns == [
        "id",
        "run_id",
        "connection_id",
        "user_id",
        "type",
        "status",
        "cluster_name",
        "namespace",
        "pod_name",
        "mode",
        "event",
        "duration",
        "format",
        "output_path",
        "progress",
        "message",
        "created_at",
        "updated_at",
    ]
    profiler_foreign_keys = {
        (row["from"], row["table"], row["to"], row["on_delete"])
        for row in authority_database.fetch_all("PRAGMA foreign_key_list(profiler_tasks)")
    }
    assert ("run_id", "task_logs", "id", "CASCADE") in profiler_foreign_keys
    run_indexes = []
    for index in authority_database.fetch_all("PRAGMA index_list(profiler_tasks)"):
        columns = [
            column["name"]
            for column in authority_database.fetch_all(
                f"PRAGMA index_info({index['name']})"
            )
        ]
        if columns == ["run_id"]:
            run_indexes.append(index)
    assert run_indexes
    assert any(index["unique"] == 1 for index in run_indexes)

    template_info = {
        row["name"]: row
        for row in authority_database.fetch_all("PRAGMA table_info(script_templates)")
    }
    assert template_info["template_key"]["notnull"] == 1
    assert any(
        row["unique"] == 1
        for row in authority_database.fetch_all("PRAGMA index_list(script_templates)")
        if "template_key" in [
            column["name"]
            for column in authority_database.fetch_all(
                f"PRAGMA index_info({row['name']})"
            )
        ]
    )


def test_anomaly_center_schema_preserves_columns_indexes_and_defaults(
    authority_database,
):
    assert _columns(authority_database, "anomaly_events") == [
        "id",
        "cluster",
        "namespace",
        "pod",
        "rule_name",
        "severity",
        "message",
        "metrics_json",
        "created_at",
    ]
    assert _columns(authority_database, "alert_rules") == [
        "id",
        "name",
        "metric",
        "operator",
        "threshold",
        "duration",
        "severity",
        "enabled",
        "description",
        "created_by",
        "created_at",
    ]
    assert _columns(authority_database, "alert_notifications") == [
        "id",
        "user_id",
        "event_id",
        "title",
        "message",
        "cluster",
        "namespace",
        "pod",
        "severity",
        "is_read",
        "created_at",
    ]

    event_indexes = _index_columns(authority_database, "anomaly_events")
    assert event_indexes["idx_anomaly_events_cluster"] == ["cluster"]
    assert event_indexes["idx_anomaly_events_severity"] == ["severity"]
    assert event_indexes["idx_anomaly_events_created"] == ["created_at"]
    assert event_indexes["idx_anomaly_events_pod_rule"] == [
        "pod",
        "rule_name",
        "created_at",
    ]
    assert _index_columns(authority_database, "alert_rules")[
        "idx_alert_rules_enabled"
    ] == ["enabled"]
    notification_indexes = _index_columns(authority_database, "alert_notifications")
    assert notification_indexes["idx_alert_notif_user_read"] == [
        "user_id",
        "is_read",
    ]
    assert notification_indexes["idx_alert_notif_created"] == ["created_at"]

    foreign_keys = {
        (row["from"], row["table"], row["to"], row["on_delete"])
        for row in authority_database.fetch_all(
            "PRAGMA foreign_key_list(alert_notifications)"
        )
    }
    assert foreign_keys == {
        ("event_id", "anomaly_events", "id", "SET NULL"),
    }

    rules = authority_database.fetch_all(
        """SELECT name, metric, operator, threshold, duration, severity,
                  enabled, description, created_by
           FROM alert_rules ORDER BY id"""
    )
    assert [rule["name"] for rule in rules] == [
        "CPU使用率过高",
        "内存使用率过高",
        "GC暂停时间过长",
        "线程数过多",
        "堆内存使用率过高",
    ]
    assert all(rule["enabled"] == 1 for rule in rules)
    assert all(rule["created_by"] == "system" for rule in rules)
def test_owned_runtime_modules_contain_no_schema_ddl_or_startup_initializers():
    root = Path(__file__).resolve().parents[1]
    runtime_paths = (
        root / "api" / "task_center.py",
        root / "api" / "agent.py",
        root / "backend" / "core" / "diagnosis_capabilities.py",
        root / "services" / "anomaly_detector.py",
        root / "services" / "profiler_service.py",
        root / "services" / "profiler_skill_handler.py",
        root / "services" / "task_execution_gateway.py",
        root / "services" / "agent_harness" / "safety_gate.py",
        root / "services" / "agent_harness" / "action_executor.py",
        root / "services" / "agent_harness" / "task_center_bridge.py",
        root / "services" / "agent_harness" / "session_store.py",
        root / "server.py",
    )
    for path in runtime_paths:
        source = path.read_text(encoding="utf-8")
        assert re.search(r"CREATE TABLE|ALTER TABLE|RENAME TO", source) is None

    server_source = (root / "server.py").read_text(encoding="utf-8")
    assert "detector.init_tables()" not in server_source
    assert "init_task_tables" not in server_source

    diagnosis_source = (
        root / "backend" / "core" / "diagnosis_capabilities.py"
    ).read_text(encoding="utf-8")
    assert "def init_capabilities_table" not in diagnosis_source
    assert "def _seed_capabilities" not in diagnosis_source


def test_production_runtime_ddl_is_limited_to_legacy_scheduler_models():
    root = Path(__file__).resolve().parents[1]
    production_roots = (
        root / "api",
        root / "backend",
        root / "services",
    )
    ddl_paths = set()
    pattern = re.compile(r"CREATE\s+TABLE|ALTER\s+TABLE|RENAME\s+TO", re.I)

    for production_root in production_roots:
        for path in production_root.rglob("*.py"):
            if pattern.search(path.read_text(encoding="utf-8")):
                ddl_paths.add(path.relative_to(root).as_posix())

    server_path = root / "server.py"
    if pattern.search(server_path.read_text(encoding="utf-8")):
        ddl_paths.add("server.py")

    assert ddl_paths == set()


def test_schema_seed_is_idempotent(authority_database):
    initial_templates = authority_database.count("script_templates")
    initial_configs = authority_database.count("system_configs")
    initial_rules = authority_database.count("alert_rules")
    initial_capabilities = authority_database.count("diagnosis_capabilities")
    initial_skills = authority_database.count("skill_registry")
    initial_packages = authority_database.count("tool_packages")

    authority_database.initialize()

    assert initial_templates > 0
    assert initial_capabilities > 0
    assert authority_database.count("script_templates") == initial_templates
    assert authority_database.count("system_configs") == initial_configs
    assert authority_database.count("alert_rules") == initial_rules
    assert authority_database.count("diagnosis_capabilities") == initial_capabilities
    assert authority_database.count("skill_registry") == initial_skills
    assert authority_database.count("tool_packages") == initial_packages
