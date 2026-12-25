"""Contract tests for tools/configure_model.py (local model_configs bootstrap)."""

import json
import sqlite3
from pathlib import Path

import pytest

from models.db import Database
from models.schema import install_schema
from services.model_gateway.config_repository import ConfigRepository
from tools import configure_model


@pytest.fixture()
def database_path(tmp_path: Path) -> Path:
    path = tmp_path / "model-configs.db"
    connection = sqlite3.connect(path)
    try:
        install_schema(connection)
        connection.commit()
    finally:
        connection.close()
    return path


@pytest.fixture(autouse=True)
def encryption_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MODEL_CONFIG_ENCRYPTION_KEY", "unit-test-encryption-secret")
    monkeypatch.delenv("SECRET_KEY", raising=False)
    monkeypatch.delenv("MODEL_API_KEY", raising=False)


@pytest.fixture()
def key_file(tmp_path: Path) -> Path:
    path = tmp_path / "api-key.txt"
    path.write_text("sk-unit-test-secret-value\n", encoding="utf-8")
    return path


def _payload(capsys: pytest.CaptureFixture) -> dict:
    return json.loads(capsys.readouterr().out)


def _run(argv: list[str]) -> int:
    return configure_model.main(argv)


def _rows(database_path: Path) -> list[sqlite3.Row]:
    connection = sqlite3.connect(database_path)
    connection.row_factory = sqlite3.Row
    try:
        return connection.execute("SELECT * FROM model_configs ORDER BY id").fetchall()
    finally:
        connection.close()


def test_create_stores_encrypted_key_and_roundtrips(
    database_path, key_file, capsys, monkeypatch
):
    monkeypatch.setenv("MODEL_GATEWAY_ALLOWED_HOSTS", "model.example.internal")

    code = _run(
        [
            "--db", str(database_path),
            "--model-name", "unit-model",
            "--provider-key", "qwen",
            "--base-url", "https://model.example.internal/v1",
            "--api-key-file", str(key_file),
            "--temperature", "0.3",
        ]
    )

    assert code == configure_model.EXIT_OK
    report = _payload(capsys)
    assert report["status"] == "created"
    assert report["config"]["has_api_key"] is True
    assert report["config"]["is_default"] is True
    assert "api_key" not in report["config"]

    row = _rows(database_path)[0]
    assert row["api_key_ciphertext"].startswith("fernet:")
    assert "sk-unit-test-secret-value" not in row["api_key_ciphertext"]
    assert json.loads(row["options_json"]) == {"temperature": 0.3}

    runtime = ConfigRepository(Database.for_path(database_path)).resolve_runtime(1, row["id"])
    assert runtime["api_key"] == "sk-unit-test-secret-value"


def test_disabled_default_is_rejected_before_any_write(database_path, key_file, capsys):
    code = _run(
        [
            "--db", str(database_path),
            "--model-name", "unit-model",
            "--api-key-file", str(key_file),
            "--disabled",
        ]
    )

    assert code == configure_model.EXIT_USAGE
    report = _payload(capsys)
    assert report["reason"] == "default_must_be_enabled"
    assert _rows(database_path) == []


def test_unknown_provider_is_rejected_with_accepted_aliases(database_path, key_file, capsys):
    code = _run(
        [
            "--db", str(database_path),
            "--model-name", "unit-model",
            "--provider-key", "not-a-provider",
            "--api-key-file", str(key_file),
        ]
    )

    assert code == configure_model.EXIT_USAGE
    report = _payload(capsys)
    assert report["reason"] == "provider_key_unsupported"
    assert "qwen" in report["detail"]
    assert _rows(database_path) == []


def test_missing_encryption_secret_fails_closed(
    database_path, key_file, capsys, monkeypatch
):
    monkeypatch.delenv("MODEL_CONFIG_ENCRYPTION_KEY", raising=False)

    code = _run(
        [
            "--db", str(database_path),
            "--model-name", "unit-model",
            "--api-key-file", str(key_file),
        ]
    )

    assert code == configure_model.EXIT_SECURITY
    assert _payload(capsys)["reason"] == "encryption_secret_required"
    assert _rows(database_path) == []


def test_private_base_url_is_rejected_with_actionable_hint(database_path, key_file, capsys):
    code = _run(
        [
            "--db", str(database_path),
            "--model-name", "unit-model",
            "--base-url", "http://10.1.2.3:8000/v1",
            "--api-key-file", str(key_file),
        ]
    )

    assert code == configure_model.EXIT_USAGE
    report = _payload(capsys)
    assert report["reason"] == "base_url_rejected"
    assert "MODEL_GATEWAY_ALLOWED_HOSTS" in report["detail"]
    assert _rows(database_path) == []


def test_keyless_provider_does_not_require_a_key(database_path, capsys, monkeypatch):
    monkeypatch.setenv("MODEL_GATEWAY_ALLOW_LOCAL_OLLAMA", "1")

    code = _run(
        [
            "--db", str(database_path),
            "--model-name", "qwen2.5:7b",
            "--provider-key", "ollama",
            "--base-url", "http://127.0.0.1:11434/v1",
        ]
    )

    assert code == configure_model.EXIT_OK
    assert _payload(capsys)["config"]["has_api_key"] is False
    assert _rows(database_path)[0]["api_key_ciphertext"] == ""


def test_list_output_never_exposes_credentials(database_path, key_file, capsys):
    _run(["--db", str(database_path), "--model-name", "unit-model",
          "--api-key-file", str(key_file)])
    capsys.readouterr()

    code = _run(["--db", str(database_path), "--list"])

    assert code == configure_model.EXIT_OK
    report = _payload(capsys)
    assert report["count"] == 1
    assert "sk-unit-test-secret-value" not in json.dumps(report)
    assert all("api_key" not in entry for entry in report["configs"])


def test_missing_database_fails_closed(database_path, key_file, capsys):
    code = _run(
        [
            "--db", str(database_path.parent / "absent.db"),
            "--model-name", "unit-model",
            "--api-key-file", str(key_file),
        ]
    )

    assert code == configure_model.EXIT_STATE
    assert _payload(capsys)["reason"] == "database_unavailable"


def test_drifted_database_is_refused_without_a_traceback(tmp_path, key_file, capsys):
    drifted = tmp_path / "drifted.db"
    connection = sqlite3.connect(drifted)
    try:
        connection.execute("CREATE TABLE model_configs (id INTEGER PRIMARY KEY)")
        connection.commit()
    finally:
        connection.close()

    code = _run(["--db", str(drifted), "--model-name", "unit-model",
                 "--api-key-file", str(key_file)])

    assert code == configure_model.EXIT_STATE
    report = _payload(capsys)
    assert report["reason"] == "database_contract_refused"
    assert "empty database only" in report["detail"]


def test_model_name_is_required_outside_list_mode(capsys):
    assert _run([]) == configure_model.EXIT_USAGE
    assert _payload(capsys)["reason"] == "model_name_required"
