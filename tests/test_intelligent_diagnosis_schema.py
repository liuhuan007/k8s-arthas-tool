import inspect
import json
import re
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest
from flask import Flask, jsonify, request

from backend.config import Config
from models.db import Database
from tests.db_singletons import reset_db_singletons


ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def fresh_db(tmp_path, monkeypatch):
    monkeypatch.setenv("MODEL_CONFIG_ENCRYPTION_KEY", "task-3-test-encryption-key")
    original_db_file = Config.DB_FILE
    Config.DB_FILE = str(tmp_path / "intelligent-diagnosis.db")
    reset_db_singletons()
    database = Database()
    database.initialize()
    yield database
    reset_db_singletons()
    Config.DB_FILE = original_db_file


def _columns(database, table):
    with database.connection() as conn:
        return [row[1] for row in conn.execute(f"PRAGMA table_info({table})").fetchall()]


def _table_info(database, table):
    with database.connection() as conn:
        return [dict(row) for row in conn.execute(f"PRAGMA table_info({table})")]


def _foreign_keys(database, table):
    with database.connection() as conn:
        return [dict(row) for row in conn.execute(f"PRAGMA foreign_key_list({table})")]


def _index_details(database, table):
    with database.connection() as conn:
        details = {}
        for row in conn.execute(f"PRAGMA index_list({table})"):
            columns = [
                item["name"]
                for item in conn.execute(f"PRAGMA index_xinfo({row['name']})")
                if item["key"] and item["name"] is not None
            ]
            sql_row = conn.execute(
                "SELECT sql FROM sqlite_master WHERE type = 'index' AND name = ?",
                (row["name"],),
            ).fetchone()
            details[row["name"]] = {
                "unique": row["unique"],
                "origin": row["origin"],
                "partial": row["partial"],
                "columns": columns,
                "sql": sql_row["sql"] if sql_row else None,
            }
        return details


def _tables(database):
    with database.connection() as conn:
        return {
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            ).fetchall()
        }


def _response_json(result):
    if isinstance(result, tuple):
        response, status = result[:2]
        return response.get_json(), status
    return result.get_json(), result.status_code


def test_fresh_database_has_exact_intelligent_diagnosis_tables(fresh_db):
    expected_columns = {
        "model_configs": [
            "id", "user_id", "config_name", "provider_key", "base_url",
            "model_name", "api_key_ciphertext", "options_json", "is_default",
            "is_enabled", "created_at", "updated_at",
        ],
        "agent_sessions": [
            "id", "user_id", "scene", "scope_type", "scope_json",
            "problem_text", "status", "current_stage", "latest_report_id",
            "created_at", "updated_at", "closed_at",
        ],
        "agent_events": [
            "id", "session_id", "sequence_no", "round_index", "event_type",
            "role_key", "status", "run_id", "hypothesis_id", "plan_step_id",
            "action_id", "payload_json", "created_at",
        ],
        "agent_delegation_tasks": [
            "id", "session_id", "parent_task_id", "role_key", "status",
            "input_json", "output_json", "error_message", "started_at",
            "finished_at", "created_at",
        ],
        "diagnosis_reports": [
            "id", "session_id", "version", "status", "report_json",
            "report_path", "evidence_refs_json", "model_config_id",
            "prompt_revision", "error_message", "created_at", "finished_at",
        ],
        "mcp_tokens": [
            "id", "token", "name", "user_id", "is_active", "created_at",
            "last_used_at", "scope_type", "scope_json", "allowed_tools_json",
            "expires_at",
        ],
    }

    tables = _tables(fresh_db)
    for table, columns in expected_columns.items():
        assert table in tables
        assert _columns(fresh_db, table) == columns

    assert "ai_config" not in tables
    assert "ai_chat_history" not in tables
    assert "system_prompt" not in _columns(fresh_db, "model_configs")
    assert "connection_id" not in _columns(fresh_db, "agent_sessions")
    assert "connection_id" not in _columns(fresh_db, "mcp_tokens")
    assert "ai_analysis_result" not in _columns(fresh_db, "task_logs")


def test_final_tables_have_exact_types_defaults_primary_keys_and_foreign_keys(fresh_db):
    expected = {
        "model_configs": [
            ("id", "INTEGER", 0, None, 1),
            ("user_id", "INTEGER", 1, None, 0),
            ("config_name", "TEXT", 1, None, 0),
            ("provider_key", "TEXT", 1, None, 0),
            ("base_url", "TEXT", 1, None, 0),
            ("model_name", "TEXT", 1, None, 0),
            ("api_key_ciphertext", "TEXT", 1, "''", 0),
            ("options_json", "TEXT", 1, "'{}'", 0),
            ("is_default", "INTEGER", 1, "0", 0),
            ("is_enabled", "INTEGER", 1, "1", 0),
            ("created_at", "TIMESTAMP", 0, "CURRENT_TIMESTAMP", 0),
            ("updated_at", "TIMESTAMP", 0, "CURRENT_TIMESTAMP", 0),
        ],
        "agent_sessions": [
            ("id", "TEXT", 0, None, 1),
            ("user_id", "INTEGER", 1, None, 0),
            ("scene", "TEXT", 1, None, 0),
            ("scope_type", "TEXT", 1, None, 0),
            ("scope_json", "TEXT", 1, "'{}'", 0),
            ("problem_text", "TEXT", 0, None, 0),
            ("status", "TEXT", 1, "'active'", 0),
            ("current_stage", "TEXT", 1, "'analysis'", 0),
            ("latest_report_id", "TEXT", 0, None, 0),
            ("created_at", "TIMESTAMP", 0, "CURRENT_TIMESTAMP", 0),
            ("updated_at", "TIMESTAMP", 0, "CURRENT_TIMESTAMP", 0),
            ("closed_at", "TIMESTAMP", 0, None, 0),
        ],
        "agent_events": [
            ("id", "TEXT", 0, None, 1),
            ("session_id", "TEXT", 1, None, 0),
            ("sequence_no", "INTEGER", 1, None, 0),
            ("round_index", "INTEGER", 1, "0", 0),
            ("event_type", "TEXT", 1, None, 0),
            ("role_key", "TEXT", 0, None, 0),
            ("status", "TEXT", 1, "'pending'", 0),
            ("run_id", "TEXT", 0, None, 0),
            ("hypothesis_id", "TEXT", 0, None, 0),
            ("plan_step_id", "TEXT", 0, None, 0),
            ("action_id", "TEXT", 0, None, 0),
            ("payload_json", "TEXT", 1, "'{}'", 0),
            ("created_at", "TIMESTAMP", 0, "CURRENT_TIMESTAMP", 0),
        ],
        "agent_delegation_tasks": [
            ("id", "TEXT", 0, None, 1),
            ("session_id", "TEXT", 1, None, 0),
            ("parent_task_id", "TEXT", 0, None, 0),
            ("role_key", "TEXT", 1, None, 0),
            ("status", "TEXT", 1, "'pending'", 0),
            ("input_json", "TEXT", 1, "'{}'", 0),
            ("output_json", "TEXT", 1, "'{}'", 0),
            ("error_message", "TEXT", 0, None, 0),
            ("started_at", "TEXT", 0, None, 0),
            ("finished_at", "TEXT", 0, None, 0),
            ("created_at", "TEXT", 1, "CURRENT_TIMESTAMP", 0),
        ],
        "diagnosis_reports": [
            ("id", "TEXT", 0, None, 1),
            ("session_id", "TEXT", 1, None, 0),
            ("version", "INTEGER", 1, None, 0),
            ("status", "TEXT", 1, "'not_generated'", 0),
            ("report_json", "TEXT", 0, None, 0),
            ("report_path", "TEXT", 0, None, 0),
            ("evidence_refs_json", "TEXT", 1, "'[]'", 0),
            ("model_config_id", "INTEGER", 0, None, 0),
            ("prompt_revision", "TEXT", 0, None, 0),
            ("error_message", "TEXT", 0, None, 0),
            ("created_at", "TIMESTAMP", 0, "CURRENT_TIMESTAMP", 0),
            ("finished_at", "TIMESTAMP", 0, None, 0),
        ],
        "mcp_tokens": [
            ("id", "INTEGER", 0, None, 1),
            ("token", "TEXT", 1, None, 0),
            ("name", "TEXT", 1, None, 0),
            ("user_id", "INTEGER", 1, None, 0),
            ("is_active", "INTEGER", 1, "1", 0),
            ("created_at", "TIMESTAMP", 0, "CURRENT_TIMESTAMP", 0),
            ("last_used_at", "TIMESTAMP", 0, None, 0),
            ("scope_type", "TEXT", 1, None, 0),
            ("scope_json", "TEXT", 1, "'{}'", 0),
            ("allowed_tools_json", "TEXT", 1, "'[]'", 0),
            ("expires_at", "TIMESTAMP", 0, None, 0),
        ],
    }

    for table, expected_rows in expected.items():
        actual = [
            (row["name"], row["type"], row["notnull"], row["dflt_value"], row["pk"])
            for row in _table_info(fresh_db, table)
        ]
        assert actual == expected_rows

    assert _foreign_keys(fresh_db, "model_configs") == [{
        "id": 0, "seq": 0, "table": "users", "from": "user_id", "to": "id",
        "on_update": "NO ACTION", "on_delete": "CASCADE", "match": "NONE",
    }]
    assert _foreign_keys(fresh_db, "agent_events")[0]["on_delete"] == "CASCADE"
    delegation_fks = {(row["from"], row["table"], row["on_delete"]) for row in _foreign_keys(fresh_db, "agent_delegation_tasks")}
    assert delegation_fks == {
        ("session_id", "agent_sessions", "CASCADE"),
        ("parent_task_id", "agent_delegation_tasks", "SET NULL"),
    }
    report_fks = {(row["from"], row["table"], row["on_delete"]) for row in _foreign_keys(fresh_db, "diagnosis_reports")}
    assert report_fks == {
        ("session_id", "agent_sessions", "CASCADE"),
        ("model_config_id", "model_configs", "SET NULL"),
    }
    assert _foreign_keys(fresh_db, "mcp_tokens")[0]["on_delete"] == "CASCADE"


def test_final_indexes_include_unique_columns_orders_and_partial_predicate(fresh_db):
    model_indexes = _index_details(fresh_db, "model_configs")
    assert model_indexes["uq_model_configs_user_default"]["unique"] == 1
    assert model_indexes["uq_model_configs_user_default"]["partial"] == 1
    assert model_indexes["uq_model_configs_user_default"]["columns"] == ["user_id"]
    assert "WHERE is_default = 1" in model_indexes["uq_model_configs_user_default"]["sql"]
    unique_name_index = next(
        details for details in model_indexes.values()
        if details["origin"] == "u" and details["columns"] == ["user_id", "config_name"]
    )
    assert unique_name_index["unique"] == 1
    assert model_indexes["idx_model_configs_user_enabled"]["columns"] == [
        "user_id", "is_enabled", "updated_at"
    ]

    event_indexes = _index_details(fresh_db, "agent_events")
    assert any(
        details["unique"] == 1 and details["columns"] == ["session_id", "sequence_no"]
        for details in event_indexes.values()
    )
    report_indexes = _index_details(fresh_db, "diagnosis_reports")
    assert any(
        details["unique"] == 1 and details["columns"] == ["session_id", "version"]
        for details in report_indexes.values()
    )
    assert _index_details(fresh_db, "mcp_tokens")["idx_mcp_tokens_scope"]["columns"] == [
        "scope_type", "is_active", "expires_at"
    ]


def test_intelligent_diagnosis_unique_constraints(fresh_db):
    user_id = fresh_db.fetch_one("SELECT id FROM users ORDER BY id LIMIT 1")["id"]
    fresh_db.execute(
        """INSERT INTO agent_sessions
           (id, user_id, scene, scope_type, scope_json)
           VALUES (?, ?, ?, ?, ?)""",
        ("session-1", user_id, "diagnosis", "pod", "{}"),
    )
    fresh_db.execute(
        """INSERT INTO agent_events
           (id, session_id, sequence_no, event_type)
           VALUES (?, ?, ?, ?)""",
        ("event-1", "session-1", 1, "message"),
    )
    with pytest.raises(sqlite3.IntegrityError):
        fresh_db.execute(
            """INSERT INTO agent_events
               (id, session_id, sequence_no, event_type)
               VALUES (?, ?, ?, ?)""",
            ("event-2", "session-1", 1, "message"),
        )

    fresh_db.execute(
        """INSERT INTO diagnosis_reports
           (id, session_id, version)
           VALUES (?, ?, ?)""",
        ("report-1", "session-1", 1),
    )
    with pytest.raises(sqlite3.IntegrityError):
        fresh_db.execute(
            """INSERT INTO diagnosis_reports
               (id, session_id, version)
               VALUES (?, ?, ?)""",
            ("report-2", "session-1", 1),
        )

    fresh_db.execute(
        """INSERT INTO model_configs
           (user_id, config_name, provider_key, base_url, model_name, is_default)
           VALUES (?, ?, ?, ?, ?, 1)""",
        (user_id, "primary", "openai", "https://one.example/v1", "model-one"),
    )
    with pytest.raises(sqlite3.IntegrityError):
        fresh_db.execute(
            """INSERT INTO model_configs
               (user_id, config_name, provider_key, base_url, model_name, is_default)
               VALUES (?, ?, ?, ?, ?, 1)""",
            (user_id, "secondary", "openai", "https://two.example/v1", "model-two"),
        )
    with pytest.raises(sqlite3.IntegrityError):
        fresh_db.execute(
            """INSERT INTO model_configs
               (user_id, config_name, provider_key, base_url, model_name)
               VALUES (?, ?, ?, ?, ?)""",
            (user_id, "primary", "openai", "https://three.example/v1", "model-three"),
        )


def test_compatibility_initializers_are_schema_noops(monkeypatch):
    import api.ai_chat as ai_chat
    import api.mcp_proxy as mcp_proxy

    class FailingDatabase:
        def connection(self):
            raise AssertionError("compatibility initializer must not access the database")

    monkeypatch.setattr(ai_chat, "db", FailingDatabase())
    monkeypatch.setattr(mcp_proxy, "db", FailingDatabase())

    assert ai_chat.init_ai_tables() is None
    assert mcp_proxy.init_mcp_tables() is None
    assert "CREATE TABLE" not in inspect.getsource(ai_chat.init_ai_tables)
    assert "CREATE TABLE" not in inspect.getsource(mcp_proxy.init_mcp_tables)


def test_legacy_ai_config_endpoints_map_to_default_model_config(
    fresh_db, monkeypatch
):
    import api.ai_chat as ai_chat
    from services.audit_service import AuditService

    app = Flask(__name__)
    user_id = fresh_db.fetch_one("SELECT id FROM users ORDER BY id LIMIT 1")["id"]
    monkeypatch.setattr(ai_chat, "db", fresh_db)
    monkeypatch.setattr(ai_chat, "current_user", SimpleNamespace(id=user_id))
    monkeypatch.setattr(AuditService, "_log_raw", lambda *args, **kwargs: None)

    with app.test_request_context(
        "/api/ai/config",
        method="POST",
        json={
            "provider": "deepseek",
            "base_url": "https://api.deepseek.com/v1/",
            "model": "deepseek-chat",
            "api_key": "secret-key",
            "system_prompt": "must never be persisted",
            "options": {"temperature": 0.2, "max_tokens": 2048},
        },
    ):
        payload, status = _response_json(ai_chat.save_ai_config.__wrapped__())
    assert status == 200
    assert payload == {"ok": True}

    row = fresh_db.fetch_one(
        "SELECT * FROM model_configs WHERE user_id = ? AND is_default = 1",
        (user_id,),
    )
    assert row["config_name"] == "legacy-default"
    assert row["provider_key"] == "deepseek"
    assert row["base_url"] == "https://api.deepseek.com/v1"
    assert row["model_name"] == "deepseek-chat"
    assert row["api_key_ciphertext"] != "secret-key"
    assert row["api_key_ciphertext"].startswith("fernet:v1:")
    from services.model_config_compat import load_default_model_config
    runtime_config = load_default_model_config(user_id, database=fresh_db)
    assert runtime_config["api_key"] == "secret-key"
    assert json.loads(row["options_json"]) == {
        "max_tokens": 2048,
        "temperature": 0.2,
    }
    assert "system_prompt" not in row

    with app.test_request_context("/api/ai/config", method="GET"):
        payload, status = _response_json(ai_chat.get_ai_config.__wrapped__())
    assert status == 200
    assert payload["config"]["provider"] == "deepseek"
    assert payload["config"]["model"] == "deepseek-chat"
    assert payload["config"]["base_url"] == "https://api.deepseek.com/v1"
    assert payload["config"]["api_key_masked"] == "***"
    assert payload["config"]["options"] == {
        "max_tokens": 2048,
        "temperature": 0.2,
    }
    assert payload["config"]["system_prompt"] == ""
    assert "api_key" not in payload["config"]

    fresh_db.update("model_configs", {"is_enabled": 0}, "id = ?", (row["id"],))
    with app.test_request_context(
        "/api/ai/config",
        method="POST",
        json={
            "provider": "deepseek",
            "base_url": "https://api.deepseek.com/v1",
            "model": "deepseek-reasoner",
        },
    ):
        payload, status = _response_json(ai_chat.save_ai_config.__wrapped__())
    assert status == 200
    updated = fresh_db.fetch_all(
        "SELECT * FROM model_configs WHERE user_id = ?",
        (user_id,),
    )
    assert len(updated) == 1
    assert updated[0]["id"] == row["id"]
    assert updated[0]["model_name"] == "deepseek-reasoner"
    assert updated[0]["api_key_ciphertext"] == row["api_key_ciphertext"]
    assert updated[0]["is_enabled"] == 1


def test_legacy_config_save_promotes_existing_named_row_without_collision(
    fresh_db, monkeypatch
):
    import api.ai_chat as ai_chat
    from services.audit_service import AuditService
    from services.model_config_compat import encrypt_api_key

    app = Flask(__name__)
    user_id = fresh_db.fetch_one("SELECT id FROM users ORDER BY id LIMIT 1")["id"]
    config_id = fresh_db.insert("model_configs", {
        "user_id": user_id,
        "config_name": "legacy-default",
        "provider_key": "openai",
        "base_url": "https://old.example/v1",
        "model_name": "old-model",
        "api_key_ciphertext": encrypt_api_key("old-secret"),
        "is_default": 0,
        "is_enabled": 0,
    })
    monkeypatch.setattr(ai_chat, "db", fresh_db)
    monkeypatch.setattr(ai_chat, "current_user", SimpleNamespace(id=user_id))
    monkeypatch.setattr(AuditService, "_log_raw", lambda *args, **kwargs: None)

    with app.test_request_context(
        "/api/ai/config",
        method="POST",
        json={
            "provider": "deepseek",
            "base_url": "https://api.deepseek.com/v1",
            "model": "deepseek-chat",
            "api_key": "new-secret",
        },
    ):
        payload, status = _response_json(ai_chat.save_ai_config.__wrapped__())

    assert status == 200
    assert payload == {"ok": True}
    rows = fresh_db.fetch_all("SELECT * FROM model_configs WHERE user_id = ?", (user_id,))
    assert len(rows) == 1
    assert rows[0]["id"] == config_id
    assert rows[0]["is_default"] == 1
    assert rows[0]["is_enabled"] == 1
    from services.model_config_compat import load_default_model_config
    assert load_default_model_config(user_id, database=fresh_db)["api_key"] == "new-secret"


def test_model_config_encryption_requires_stable_configured_secret(monkeypatch):
    from services.model_config_compat import (
        ModelConfigSecurityError,
        decrypt_api_key,
        encrypt_api_key,
    )

    monkeypatch.setenv("MODEL_CONFIG_ENCRYPTION_KEY", "stable-model-key")
    ciphertext = encrypt_api_key("runtime-secret")
    assert ciphertext.startswith("fernet:v1:")
    assert "runtime-secret" not in ciphertext
    assert decrypt_api_key(ciphertext) == "runtime-secret"

    monkeypatch.delenv("MODEL_CONFIG_ENCRYPTION_KEY")
    monkeypatch.setenv("SECRET_KEY", "explicit-stable-flask-secret")
    fallback_ciphertext = encrypt_api_key("fallback-secret")
    assert decrypt_api_key(fallback_ciphertext) == "fallback-secret"

    monkeypatch.delenv("SECRET_KEY")
    with pytest.raises(ModelConfigSecurityError):
        encrypt_api_key("must-not-store-plaintext")


def test_legacy_chat_history_routes_are_explicitly_deprecated(monkeypatch):
    import api.ai_chat as ai_chat

    app = Flask(__name__)
    monkeypatch.setattr(ai_chat, "current_user", SimpleNamespace(id=1))

    with app.test_request_context("/api/ai/chat/history", method="GET"):
        payload, status = _response_json(ai_chat.get_chat_history.__wrapped__())
    assert status == 410
    assert payload == {
        "deprecated": True,
        "error": "endpoint_gone",
        "replacement": "/api/agent/*",
    }

    with app.test_request_context("/api/ai/chat/history", method="DELETE"):
        payload, status = _response_json(ai_chat.clear_chat_history.__wrapped__())
    assert status == 410
    assert payload == {
        "deprecated": True,
        "error": "endpoint_gone",
        "replacement": "/api/agent/*",
    }


def test_mcp_connection_compatibility_is_stored_as_stable_pod_scope(
    fresh_db, monkeypatch
):
    import api.mcp_proxy as mcp_proxy
    from services.audit_service import AuditService

    app = Flask(__name__)
    user_id = fresh_db.fetch_one("SELECT id FROM users ORDER BY id LIMIT 1")["id"]
    user = SimpleNamespace(id=user_id, is_admin=False)
    monkeypatch.setattr(mcp_proxy, "db", fresh_db)
    monkeypatch.setattr(mcp_proxy, "current_user", user)
    monkeypatch.setattr(AuditService, "_log_raw", lambda *args, **kwargs: None)

    fresh_db.execute(
        """INSERT INTO connections
           (id, cluster_name, namespace, pod_name, container_name, level, owner_user_id, status)
           VALUES (?, ?, ?, ?, ?, 'arthas', ?, 'ready')""",
        ("conn-one", "cluster-a", "namespace-a", "pod-a", "app", user_id),
    )
    with app.test_request_context(
        "/api/mcp/tokens",
        method="POST",
        json={
            "name": "stable-pod",
            "connection_id": "conn-one",
            "allowed_tools": ["arthas_get_dashboard"],
            "expires_at": "2030-01-01T00:00:00Z",
        },
    ):
        payload, status = _response_json(mcp_proxy.create_mcp_token.__wrapped__())
    assert status == 200
    assert payload["scope_type"] == "pod"
    assert payload["scope"] == {
        "cluster_name": "cluster-a",
        "namespace": "namespace-a",
        "pod_name": "pod-a",
        "container_name": "app",
    }
    assert "connection_id" not in payload

    row = fresh_db.fetch_one("SELECT * FROM mcp_tokens WHERE token = ?", (payload["token"],))
    assert row["scope_type"] == "pod"
    assert json.loads(row["scope_json"]) == payload["scope"]
    assert json.loads(row["allowed_tools_json"]) == ["arthas_get_dashboard"]
    assert row["expires_at"] == "2030-01-01T00:00:00Z"
    assert "connection_id" not in row

    with app.test_request_context("/api/mcp/tokens", method="GET"):
        listed, status = _response_json(mcp_proxy.list_mcp_tokens.__wrapped__())
    assert status == 200
    assert listed["tokens"][0]["scope"] == payload["scope"]
    assert listed["tokens"][0]["allowed_tools"] == ["arthas_get_dashboard"]
    assert listed["tokens"][0]["is_expired"] is False


def test_mcp_bind_and_proxy_resolve_from_stable_pod_scope(fresh_db, monkeypatch):
    import api.mcp_proxy as mcp_proxy
    from backend.app_context import connections, connections_lock
    from services.audit_service import AuditService

    app = Flask(__name__)
    user_id = fresh_db.fetch_one("SELECT id FROM users ORDER BY id LIMIT 1")["id"]
    user = SimpleNamespace(id=user_id, is_admin=False)
    monkeypatch.setattr(mcp_proxy, "db", fresh_db)
    monkeypatch.setattr(mcp_proxy, "current_user", user)
    monkeypatch.setattr(AuditService, "_log_raw", lambda *args, **kwargs: None)

    fresh_db.execute(
        """INSERT INTO connections
           (id, cluster_name, namespace, pod_name, container_name, level, owner_user_id, status)
           VALUES (?, ?, ?, ?, ?, 'arthas', ?, 'ready')""",
        ("conn-two", "cluster-b", "namespace-b", "pod-b", "app", user_id),
    )
    token_id = fresh_db.insert(
        "mcp_tokens",
        {
            "token": "stable-token",
            "name": "stable-token",
            "user_id": user_id,
            "scope_type": "pod",
            "scope_json": json.dumps(
                {
                    "cluster_name": "cluster-a",
                    "namespace": "namespace-a",
                    "pod_name": "pod-a",
                    "container_name": "app",
                }
            ),
            "allowed_tools_json": json.dumps(["arthas_get_dashboard"]),
        },
    )

    with app.test_request_context(
        f"/api/mcp/tokens/{token_id}/bind",
        method="POST",
        json={"connection_id": "conn-two"},
    ):
        payload, status = _response_json(mcp_proxy.bind_mcp_token.__wrapped__(token_id))
    assert status == 200
    assert payload["scope"] == {
        "cluster_name": "cluster-b",
        "namespace": "namespace-b",
        "pod_name": "pod-b",
        "container_name": "app",
    }
    rebound = fresh_db.fetch_one("SELECT * FROM mcp_tokens WHERE id = ?", (token_id,))
    assert json.loads(rebound["scope_json"]) == payload["scope"]

    class FakeConnection:
        target = SimpleNamespace(
            cluster_name="cluster-b",
            namespace="namespace-b",
            pod_name="pod-b",
            container="app",
        )
        client = object()
        local_port = 45678

        def is_alive(self):
            return True

    live_connection = FakeConnection()
    with connections_lock:
        connections["runtime-conn"] = {"owner_user_id": user_id, "conn": live_connection}
    monkeypatch.setattr(
        mcp_proxy,
        "_proxy_get",
        lambda target_url, token_entry=None: jsonify({"target_url": target_url}),
    )
    try:
        with app.test_request_context("/mcp/stable-token", method="GET"):
            payload, status = _response_json(mcp_proxy.mcp_proxy("stable-token"))
        assert status == 200
        assert payload["target_url"] == "http://127.0.0.1:45678/mcp"
    finally:
        with connections_lock:
            connections.pop("runtime-conn", None)


def test_mcp_allowlist_defaults_safely_and_rejects_empty_or_malformed_inputs(
    fresh_db, monkeypatch
):
    import api.mcp_proxy as mcp_proxy
    from services.audit_service import AuditService

    app = Flask(__name__)
    user_id = fresh_db.fetch_one("SELECT id FROM users ORDER BY id LIMIT 1")["id"]
    monkeypatch.setattr(mcp_proxy, "db", fresh_db)
    monkeypatch.setattr(
        mcp_proxy, "current_user", SimpleNamespace(id=user_id, is_admin=False)
    )
    monkeypatch.setattr(AuditService, "_log_raw", lambda *args, **kwargs: None)
    fresh_db.execute(
        """INSERT INTO connections
           (id, cluster_name, namespace, pod_name, container_name, level, owner_user_id, status)
           VALUES (?, ?, ?, ?, ?, 'arthas', ?, 'ready')""",
        ("allowlist-conn", "cluster-safe", "default", "pod-safe", "app", user_id),
    )

    with app.test_request_context(
        "/api/mcp/tokens",
        method="POST",
        json={"name": "safe-default", "connection_id": "allowlist-conn"},
    ):
        payload, status = _response_json(mcp_proxy.create_mcp_token.__wrapped__())
    assert status == 200
    assert payload["allowed_tools"] == [
        "arthas_get_dashboard",
        "arthas_analyze_threads",
    ]

    for invalid_allowlist in ([], {}, "not-json", [""], [123]):
        with app.test_request_context(
            "/api/mcp/tokens",
            method="POST",
            json={
                "name": "invalid",
                "connection_id": "allowlist-conn",
                "allowed_tools": invalid_allowlist,
            },
        ):
            error, status = _response_json(mcp_proxy.create_mcp_token.__wrapped__())
        assert status == 400
        assert "allowed_tools" in error["error"]

    token_row = fresh_db.fetch_one(
        "SELECT id FROM mcp_tokens WHERE token = ?", (payload["token"],)
    )
    for invalid_allowlist in ([], {}, "not-json"):
        with app.test_request_context(
            f"/api/mcp/tokens/{token_row['id']}/bind",
            method="POST",
            json={
                "scope_type": "pod",
                "scope": {
                    "cluster_name": "cluster-safe",
                    "namespace": "default",
                    "pod_name": "pod-safe",
                    "container_name": "app",
                },
                "allowed_tools": invalid_allowlist,
            },
        ):
            error, status = _response_json(
                mcp_proxy.bind_mcp_token.__wrapped__(token_row["id"])
            )
        assert status == 400
        assert "allowed_tools" in error["error"]


def test_mcp_persisted_allowlists_fail_closed_and_tool_calls_require_membership():
    import api.mcp_proxy as mcp_proxy

    assert mcp_proxy._tool_is_allowed(
        {"allowed_tools_json": '["arthas_get_dashboard"]'},
        "arthas_get_dashboard",
    ) is True
    assert mcp_proxy._tool_is_allowed(
        {"allowed_tools_json": '["arthas_get_dashboard"]'},
        "arthas_trace_method",
    ) is False
    for persisted in ("[]", "{}", "not-json", None):
        assert mcp_proxy._tool_is_allowed(
            {"allowed_tools_json": persisted},
            "arthas_get_dashboard",
        ) is False


def _invoke_non_object_rpc_payload(monkeypatch, payload):
    import api.mcp_proxy as mcp_proxy

    class AuthorizationLookupMustNotRun:
        def fetch_one(self, *args, **kwargs):
            pytest.fail("non-object JSON-RPC payload must be rejected before authorization lookup")

    class DownstreamResponse:
        status = 200
        headers = {"Content-Type": "application/json"}

        def read(self):
            return b'{"jsonrpc":"2.0","result":{"forwarded":true},"id":null}'

        def close(self):
            return None

    downstream_calls = []

    def record_downstream_call(*args, **kwargs):
        downstream_calls.append((args, kwargs))
        return DownstreamResponse()

    app = Flask(__name__)
    monkeypatch.setattr(mcp_proxy, "db", AuthorizationLookupMustNotRun())
    monkeypatch.setattr(mcp_proxy.urllib.request, "urlopen", record_downstream_call)
    with app.test_request_context(
        "/mcp/batch-token",
        method="POST",
        data=json.dumps(payload),
        content_type="application/json",
    ):
        request.view_args = {"token": "batch-token"}
        response = mcp_proxy._proxy_post("http://127.0.0.1:1/mcp", request)
    return response, downstream_calls


def _assert_non_object_rpc_rejected(response, downstream_calls):
    assert downstream_calls == []
    assert response.status_code == 400
    assert response.get_json() == {
        "jsonrpc": "2.0",
        "error": {
            "code": -32600,
            "message": (
                "Invalid Request: top-level JSON-RPC payload must be an object; "
                "batch requests are not supported"
            ),
        },
        "id": None,
    }


def test_mcp_batch_tools_call_is_rejected_without_downstream_proxy(monkeypatch):
    response, downstream_calls = _invoke_non_object_rpc_payload(monkeypatch, [{
        "jsonrpc": "2.0",
        "method": "tools/call",
        "params": {"name": "unknown_native_tool", "arguments": {}},
        "id": 101,
    }])
    _assert_non_object_rpc_rejected(response, downstream_calls)


def test_mcp_batch_tools_list_is_rejected_without_downstream_proxy(monkeypatch):
    response, downstream_calls = _invoke_non_object_rpc_payload(monkeypatch, [{
        "jsonrpc": "2.0",
        "method": "tools/list",
        "params": {},
        "id": 102,
    }])
    _assert_non_object_rpc_rejected(response, downstream_calls)


def test_mcp_mixed_allowed_and_denied_batch_is_rejected_without_proxy(monkeypatch):
    response, downstream_calls = _invoke_non_object_rpc_payload(monkeypatch, [
        {
            "jsonrpc": "2.0",
            "method": "tools/call",
            "params": {"name": "arthas_get_dashboard", "arguments": {}},
            "id": 103,
        },
        {
            "jsonrpc": "2.0",
            "method": "tools/call",
            "params": {"name": "unknown_native_tool", "arguments": {}},
            "id": 104,
        },
    ])
    _assert_non_object_rpc_rejected(response, downstream_calls)


def test_mcp_batch_with_malformed_elements_is_rejected_without_proxy(monkeypatch):
    response, downstream_calls = _invoke_non_object_rpc_payload(monkeypatch, [
        {
            "jsonrpc": "2.0",
            "method": "tools/list",
            "params": {},
            "id": 105,
        },
        "malformed-element",
        None,
    ])
    _assert_non_object_rpc_rejected(response, downstream_calls)


@pytest.mark.parametrize("payload", ["scalar", 42, True, None])
def test_mcp_non_object_json_rpc_payload_is_rejected_without_proxy(
    monkeypatch, payload
):
    response, downstream_calls = _invoke_non_object_rpc_payload(monkeypatch, payload)
    _assert_non_object_rpc_rejected(response, downstream_calls)


def test_mcp_tools_list_filters_native_and_local_tools(fresh_db, monkeypatch):
    """tools/list never consults native upstream discovery.

    An allowlisted native name is not a licence to surface whatever the upstream
    returns; only local governed/performance definitions that match the token's
    allowlist are listed, and the upstream is not contacted at all.
    """
    import api.mcp_proxy as mcp_proxy

    app = Flask(__name__)
    user_id = fresh_db.fetch_one("SELECT id FROM users ORDER BY id LIMIT 1")["id"]
    fresh_db.insert("mcp_tokens", {
        "token": "filtered-token",
        "name": "filtered-token",
        "user_id": user_id,
        "scope_type": "pod",
        "scope_json": '{}',
        "allowed_tools_json": json.dumps([
            "native_allowed",
            "arthas_get_dashboard",
        ]),
    })
    monkeypatch.setattr(mcp_proxy, "db", fresh_db)

    upstream_calls = []

    class FakeResponse:
        status = 200

        def read(self):
            return json.dumps({
                "jsonrpc": "2.0",
                "result": {
                    "tools": [
                        {"name": "native_allowed"},
                        {"name": "native_denied"},
                    ]
                },
                "id": 1,
            }).encode("utf-8")

        def close(self):
            return None

    def _urlopen(*args, **kwargs):
        upstream_calls.append(args)
        return FakeResponse()

    monkeypatch.setattr(mcp_proxy.urllib.request, "urlopen", _urlopen)
    with app.test_request_context(
        "/mcp/filtered-token",
        method="POST",
        json={"jsonrpc": "2.0", "method": "tools/list", "params": {}, "id": 1},
    ):
        request.view_args = {"token": "filtered-token"}
        response = mcp_proxy._proxy_post("http://127.0.0.1:1/mcp", request)
    names = [tool["name"] for tool in response.get_json()["result"]["tools"]]
    assert names == ["arthas_get_dashboard"]
    assert upstream_calls == []


def test_mcp_unknown_tool_is_denied_even_if_persisted_allowlist_names_it(
    fresh_db, monkeypatch
):
    import api.mcp_proxy as mcp_proxy

    app = Flask(__name__)
    user_id = fresh_db.fetch_one("SELECT id FROM users ORDER BY id LIMIT 1")["id"]
    fresh_db.insert("mcp_tokens", {
        "token": "unknown-token",
        "name": "unknown-token",
        "user_id": user_id,
        "scope_type": "pod",
        "scope_json": '{}',
        "allowed_tools_json": '["unknown_tool"]',
    })
    monkeypatch.setattr(mcp_proxy, "db", fresh_db)

    class EmptyToolListResponse:
        status = 200

        def read(self):
            return b'{"jsonrpc":"2.0","result":{"tools":[]},"id":"authz"}'

        def close(self):
            return None

    monkeypatch.setattr(
        mcp_proxy.urllib.request,
        "urlopen",
        lambda *args, **kwargs: EmptyToolListResponse(),
    )
    with app.test_request_context(
        "/mcp/unknown-token",
        method="POST",
        json={
            "jsonrpc": "2.0",
            "method": "tools/call",
            "params": {"name": "unknown_tool", "arguments": {}},
            "id": 3,
        },
    ):
        request.view_args = {"token": "unknown-token"}
        response = mcp_proxy._proxy_post("http://127.0.0.1:1/mcp", request)
    assert response.status_code == 403
    assert response.get_json()["error"]["code"] == -32004


def test_mcp_tool_call_fails_closed_when_authorization_state_cannot_be_loaded(
    monkeypatch,
):
    import api.mcp_proxy as mcp_proxy

    class FailingDatabase:
        def fetch_one(self, *args, **kwargs):
            raise sqlite3.OperationalError("authorization state unavailable")

    app = Flask(__name__)
    monkeypatch.setattr(mcp_proxy, "db", FailingDatabase())
    monkeypatch.setattr(
        mcp_proxy.urllib.request,
        "urlopen",
        lambda *args, **kwargs: pytest.fail("unauthorized call must not be proxied"),
    )
    with app.test_request_context(
        "/mcp/unavailable-token",
        method="POST",
        json={
            "jsonrpc": "2.0",
            "method": "tools/call",
            "params": {"name": "arthas_get_dashboard", "arguments": {}},
            "id": 4,
        },
    ):
        request.view_args = {"token": "unavailable-token"}
        response = mcp_proxy._proxy_post("http://127.0.0.1:1/mcp", request)
    assert response.status_code == 403


def test_mcp_tools_list_fails_closed_when_authorization_state_cannot_be_loaded(
    monkeypatch,
):
    import api.mcp_proxy as mcp_proxy

    class FailingDatabase:
        def fetch_one(self, *args, **kwargs):
            raise sqlite3.OperationalError("authorization state unavailable")

    app = Flask(__name__)
    monkeypatch.setattr(mcp_proxy, "db", FailingDatabase())
    monkeypatch.setattr(
        mcp_proxy.urllib.request,
        "urlopen",
        lambda *args, **kwargs: pytest.fail("unfiltered tools must not be proxied"),
    )
    with app.test_request_context(
        "/mcp/unavailable-token",
        method="POST",
        json={"jsonrpc": "2.0", "method": "tools/list", "params": {}, "id": 5},
    ):
        request.view_args = {"token": "unavailable-token"}
        response = mcp_proxy._proxy_post("http://127.0.0.1:1/mcp", request)
    assert response.status_code == 200
    assert response.get_json()["result"]["tools"] == []


def test_mcp_expiry_validation_normalization_management_and_proxy_enforcement(
    fresh_db, monkeypatch
):
    import api.mcp_proxy as mcp_proxy
    from services.audit_service import AuditService

    app = Flask(__name__)
    user_id = fresh_db.fetch_one("SELECT id FROM users ORDER BY id LIMIT 1")["id"]
    monkeypatch.setattr(mcp_proxy, "db", fresh_db)
    monkeypatch.setattr(
        mcp_proxy, "current_user", SimpleNamespace(id=user_id, is_admin=False)
    )
    monkeypatch.setattr(AuditService, "_log_raw", lambda *args, **kwargs: None)
    fresh_db.execute(
        """INSERT INTO connections
           (id, cluster_name, namespace, pod_name, container_name, level, owner_user_id, status)
           VALUES (?, ?, ?, ?, ?, 'arthas', ?, 'ready')""",
        ("expiry-conn", "cluster-expiry", "default", "pod-expiry", "app", user_id),
    )

    future_utc = (datetime.now(timezone.utc) + timedelta(days=2)).replace(microsecond=0)
    future_z = future_utc.isoformat().replace("+00:00", "Z")
    future_offset = future_utc.astimezone(timezone(timedelta(hours=8))).isoformat()
    for submitted in (future_z, future_offset):
        with app.test_request_context(
            "/api/mcp/tokens",
            method="POST",
            json={
                "name": "future-token",
                "connection_id": "expiry-conn",
                "allowed_tools": ["arthas_get_dashboard"],
                "expires_at": submitted,
            },
        ):
            payload, status = _response_json(mcp_proxy.create_mcp_token.__wrapped__())
        assert status == 200
        assert payload["expires_at"] == future_z
        assert payload["is_expired"] is False

    invalid_values = [
        "not-a-date",
        "2030-01-01T00:00:00",
        (datetime.now(timezone.utc) - timedelta(minutes=1)).isoformat(),
    ]
    for submitted in invalid_values:
        with app.test_request_context(
            "/api/mcp/tokens",
            method="POST",
            json={
                "name": "bad-expiry",
                "connection_id": "expiry-conn",
                "allowed_tools": ["arthas_get_dashboard"],
                "expires_at": submitted,
            },
        ):
            error, status = _response_json(mcp_proxy.create_mcp_token.__wrapped__())
        assert status == 400
        assert "expires_at" in error["error"]

    expired_id = fresh_db.insert("mcp_tokens", {
        "token": "expired-token",
        "name": "expired-token",
        "user_id": user_id,
        "scope_type": "pod",
        "scope_json": json.dumps({
            "cluster_name": "cluster-expiry",
            "namespace": "default",
            "pod_name": "pod-expiry",
            "container_name": "app",
        }),
        "allowed_tools_json": '["arthas_get_dashboard"]',
        "expires_at": "2020-01-01T00:00:00Z",
    })
    with app.test_request_context(f"/api/mcp/config/{expired_id}", method="GET"):
        error, status = _response_json(
            mcp_proxy.get_mcp_client_config.__wrapped__(expired_id)
        )
    assert status == 410
    assert error["is_expired"] is True

    with app.test_request_context("/mcp/expired-token", method="GET"):
        error, status = _response_json(mcp_proxy.mcp_proxy("expired-token"))
    assert status == 401
    assert "expired" in error["error"]["message"].lower()

    with app.test_request_context(
        f"/api/mcp/tokens/{expired_id}/toggle",
        method="POST",
    ):
        toggled, status = _response_json(
            mcp_proxy.toggle_mcp_token.__wrapped__(expired_id)
        )
    assert status == 200
    assert toggled["expires_at"] == "2020-01-01T00:00:00Z"
    assert toggled["is_expired"] is True

    with app.test_request_context(
        f"/api/mcp/tokens/{expired_id}/bind",
        method="POST",
        json={
            "scope_type": "pod",
            "scope": {
                "cluster_name": "cluster-expiry",
                "namespace": "default",
                "pod_name": "pod-expiry",
                "container_name": "app",
            },
            "expires_at": future_z,
        },
    ):
        rebound, status = _response_json(
            mcp_proxy.bind_mcp_token.__wrapped__(expired_id)
        )
    assert status == 200
    assert rebound["expires_at"] == future_z
    assert rebound["is_expired"] is False


def test_all_production_sources_do_not_use_removed_schema_paths():
    pattern = re.compile(
        r"ai_chat_history|ai_analysis_result|agent_expert_tasks|expert_key|"
        r"mcp_tokens.*connection_id|"
        r"INSERT INTO ai_config|FROM ai_config|CREATE TABLE IF NOT EXISTS ai_config"
    )
    matches = []
    for directory in ("api", "models", "services"):
        for path in (ROOT / directory).rglob("*.py"):
            for line_number, line in enumerate(
                path.read_text(encoding="utf-8").splitlines(), start=1
            ):
                if pattern.search(line):
                    matches.append(f"{path.relative_to(ROOT)}:{line_number}:{line.strip()}")
    assert matches == []


def test_fresh_database_active_consumers_fail_cleanly_without_model_config(
    fresh_db, monkeypatch
):
    import api.agent as agent_module
    import api.performance_diagnose as performance_module
    import services.agent_sdk_config as sdk_module
    import services.ai_skill_handler as skill_module

    app = Flask(__name__)
    user_id = fresh_db.fetch_one("SELECT id FROM users ORDER BY id LIMIT 1")["id"]

    monkeypatch.setattr(agent_module, "db", fresh_db)
    monkeypatch.setattr(agent_module, "current_user", SimpleNamespace(id=user_id))
    monkeypatch.setattr(agent_module, "_fetch_anomaly_context", lambda connection_id: "")
    monkeypatch.setattr(agent_module, "_fetch_anomaly_events_list", lambda connection_id: [])
    with app.test_request_context(
        "/api/agent/send_message",
        method="POST",
        json={"message": "CPU high", "stream": False},
    ):
        response = agent_module.send_message.__wrapped__()
    assert response.status_code == 200
    assert response.get_json()["mode"] == "deterministic_fallback"

    monkeypatch.setattr(performance_module, "current_user", SimpleNamespace(id=user_id))
    with app.test_request_context(
        "/api/ai/diagnose_performance/report",
        method="POST",
        json={"diagnosis": {"severity": "low"}},
    ):
        result = performance_module.generate_diagnose_report.__wrapped__()
    payload, status = _response_json(result)
    assert status == 400
    assert payload["error"] == "only session_id and regenerate are accepted"

    monkeypatch.setattr(sdk_module, "db", fresh_db)
    assert sdk_module.AgentSDKConfig.get_config(user_id) == sdk_module.AgentSDKConfig.DEFAULT_CONFIG
    monkeypatch.setattr(skill_module, "db", fresh_db, raising=False)
    assert skill_module._load_ai_config(user_id) is None


def test_agent_database_test_seam_does_not_alias_shared_auth_proxy():
    import api.agent as agent_module
    import models.user as user_module

    assert agent_module.db is not user_module.db


def test_shared_model_config_is_used_by_all_active_consumers(fresh_db, monkeypatch):
    import services.agent_sdk_config as sdk_module
    import services.ai_skill_handler as skill_module
    from services.model_config_compat import encrypt_api_key, load_default_model_config

    user_id = fresh_db.fetch_one("SELECT id FROM users ORDER BY id LIMIT 1")["id"]
    fresh_db.insert("model_configs", {
        "user_id": user_id,
        "config_name": "shared",
        "provider_key": "openai",
        "base_url": "https://models.example/v1",
        "model_name": "shared-model",
        "api_key_ciphertext": encrypt_api_key("shared-secret"),
        "options_json": '{"temperature": 0.1}',
        "is_default": 1,
        "is_enabled": 1,
    })

    expected = load_default_model_config(user_id, database=fresh_db)
    assert expected["api_key"] == "shared-secret"
    assert expected["model"] == "shared-model"
    assert expected["options"] == {"temperature": 0.1}

    monkeypatch.setattr(sdk_module, "db", fresh_db)
    sdk_config = sdk_module.AgentSDKConfig.get_config(user_id)
    assert sdk_config["api_key"] == "shared-secret"
    assert sdk_config["model"] == "shared-model"

    monkeypatch.setattr(skill_module, "db", fresh_db, raising=False)
    skill_config = skill_module._load_ai_config(user_id)
    assert skill_config["api_key"] == "shared-secret"
    assert skill_config["model"] == "shared-model"


def test_data_model_documents_define_final_schema_and_removals():
    documents = [
        (ROOT / "docs" / "specs" / "06-data-model.md").read_text(encoding="utf-8"),
        (ROOT / "docs" / "references" / "database-schema.md").read_text(encoding="utf-8"),
    ]
    for document in documents:
        for table in (
            "model_configs",
            "agent_sessions",
            "agent_events",
            "agent_delegation_tasks",
            "diagnosis_reports",
            "mcp_tokens",
        ):
            assert table in document
        assert "scope_json" in document
        assert "ai_analysis_result" not in document
        assert "result_json.ai_analysis" in document
        assert "Fernet" in document
        assert "MODEL_CONFIG_ENCRYPTION_KEY" in document
        assert "arthas_get_dashboard" in document
        assert "arthas_analyze_threads" in document
        assert "is_expired" in document

    architecture = (
        ROOT / "docs" / "specs" / "15-intelligent-diagnosis-agent-platform.md"
    ).read_text(encoding="utf-8")
    assert "Task 3 已创建" in architecture
    assert "不再创建 `ai_chat_history`" in architecture
    assert "可继续作为旧 AI 聊天历史兼容" not in architecture
    assert "可新增轻量 `agent_sessions`" not in architecture
