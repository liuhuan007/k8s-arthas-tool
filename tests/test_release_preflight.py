import importlib.metadata
import json
import os
import sqlite3
from collections import namedtuple
from pathlib import Path

import pytest

from models.db import Database, DatabaseState
from services.startup_preflight import (
    DEVELOPMENT_ENVIRONMENTS,
    StartupContractError,
    StartupPreflight,
)
from tools import release_preflight


def _release_environment(tmp_path: Path, **overrides: str) -> dict[str, str]:
    values = {
        "DB_FILE": str(tmp_path / "data" / "db" / "release.db"),
        "OUTPUT_DIR": str(tmp_path / "data" / "profiler"),
        "CONFIG_DIR": str(tmp_path / "data" / "config"),
        "SECRET_KEY": "phase65-release-secret-key",
        "ADMIN_PASSWORD": "phase65-release-admin-password",
        "AGENT_ROLE_RUNTIME": "builtin",
    }
    values.update(overrides)
    return values


def test_startup_preflight_accepts_builtin_and_installs_fresh_database(tmp_path):
    environ = _release_environment(tmp_path)
    database = Database.for_path(environ["DB_FILE"])

    snapshot = StartupPreflight(database, environ).run(initialize_database=True)

    assert snapshot.checks["python"]["ok"] is True
    assert snapshot.checks["runtime"] == {
        "ok": True,
        "name": "builtin",
        "timeout_seconds": 90,
    }
    assert snapshot.checks["database"]["state"] == DatabaseState.CURRENT.value
    assert database.inspect_state().state == DatabaseState.CURRENT


def test_startup_preflight_requires_release_secrets_before_database_creation(tmp_path):
    environ = _release_environment(tmp_path, SECRET_KEY="short")
    database = Database.for_path(environ["DB_FILE"])

    with pytest.raises(StartupContractError, match="secret_key_required") as error:
        StartupPreflight(database, environ).run(initialize_database=True)

    assert error.value.reason_code == "secret_key_required"
    assert database.inspect_state().state == DatabaseState.ABSENT


def test_startup_preflight_rejects_unsupported_python(monkeypatch, tmp_path):
    environ = _release_environment(tmp_path)
    preflight = StartupPreflight(Database.for_path(environ["DB_FILE"]), environ)
    VersionInfo = namedtuple("VersionInfo", "major minor micro releaselevel serial")
    monkeypatch.setattr(
        "services.startup_preflight.sys.version_info",
        VersionInfo(3, 10, 14, "final", 0),
    )

    with pytest.raises(StartupContractError, match="python_version_unsupported"):
        preflight.check_python()


def test_startup_preflight_rejects_unknown_runtime(tmp_path):
    environ = _release_environment(tmp_path, AGENT_ROLE_RUNTIME="external-worker")
    preflight = StartupPreflight(Database.for_path(environ["DB_FILE"]), environ)

    with pytest.raises(StartupContractError, match="runtime_configuration_invalid"):
        preflight.check_runtime()


def test_startup_preflight_requires_exact_agentscope_version(monkeypatch, tmp_path):
    environ = _release_environment(tmp_path, AGENT_ROLE_RUNTIME="agentscope")
    preflight = StartupPreflight(Database.for_path(environ["DB_FILE"]), environ)

    monkeypatch.setattr(importlib.metadata, "version", lambda name: "2.0.3")
    with pytest.raises(StartupContractError, match="agentscope_version_mismatch"):
        preflight.check_runtime()

    monkeypatch.setattr(importlib.metadata, "version", lambda name: "2.0.4.post1")
    assert preflight.check_runtime()["version"] == "2.0.4.post1"


def test_release_preflight_report_is_public_safe_and_reports_kubectl(monkeypatch, tmp_path):
    environ = _release_environment(tmp_path)
    monkeypatch.setattr(release_preflight.shutil, "which", lambda executable: None)

    report = release_preflight.build_report(
        database=Database.for_path(environ["DB_FILE"]),
        environ=environ,
        initialize_database=True,
    )

    serialized = json.dumps(report, ensure_ascii=False)
    assert report["status"] == "pass"
    assert report["kubectl"] == {"available": False}
    assert report["single_instance"] == {
        "ok": True,
        "replicas": 1,
        "strategy": "Recreate",
    }
    assert environ["SECRET_KEY"] not in serialized
    assert environ["ADMIN_PASSWORD"] not in serialized
    assert environ["DB_FILE"] not in serialized


def test_release_preflight_main_returns_nonzero_for_failed_contract(
    monkeypatch,
    capsys,
):
    monkeypatch.setattr(
        release_preflight,
        "build_report",
        lambda **kwargs: {
            "status": "failed",
            "reason_codes": ["database_incompatible"],
        },
    )

    exit_code = release_preflight.main(["--json", "--inspect-only"])

    assert exit_code == 1
    output = json.loads(capsys.readouterr().out)
    assert output["reason_codes"] == ["database_incompatible"]


# --- T2: explicit environment contract for startup preflight ----------------


def _fingerprint_drifted_database(tmp_path: Path, name: str) -> Database:
    """Install a fresh DB then tamper only with the recorded fingerprint."""
    database = Database.for_path(tmp_path / name)
    database.initialize()  # os.environ ADMIN_PASSWORD is set by conftest.
    connection = sqlite3.connect(database.path)
    try:
        connection.execute(
            "UPDATE schema_metadata SET schema_fingerprint = ? WHERE singleton_id = 1",
            ("0" * 64,),
        )
        connection.commit()
    finally:
        connection.close()
    return database


@pytest.mark.parametrize(
    "app_env,expected",
    [
        ("development", True),
        ("dev", True),
        ("local", True),
        ("DEV", True),
        ("production", False),
        ("staging", False),
        ("test", False),
        ("prod", False),
        ("", False),
    ],
)
def test_environment_recognition_is_explicit(tmp_path, app_env, expected):
    environ = _release_environment(tmp_path, APP_ENV=app_env)
    preflight = StartupPreflight(Database.for_path(environ["DB_FILE"]), environ)

    assert preflight.is_development() is expected
    assert (app_env.strip().lower() in DEVELOPMENT_ENVIRONMENTS) is expected


def test_default_environment_enforces_fingerprint_without_tolerant_bypass(
    monkeypatch, tmp_path
):
    monkeypatch.delenv("APP_ENV", raising=False)
    monkeypatch.delenv("SCHEMA_TOLERANT", raising=False)
    environ = _release_environment(tmp_path)
    environ.pop("APP_ENV", None)
    database = _fingerprint_drifted_database(tmp_path, "default-drifted.db")

    with pytest.raises(StartupContractError) as error:
        StartupPreflight(database, environ).run(initialize_database=False)

    assert error.value.reason_code == "schema_fingerprint_mismatch"
    assert "SCHEMA_TOLERANT" not in environ
    assert "SCHEMA_TOLERANT" not in os.environ


@pytest.mark.parametrize(
    "missing_key,reason_code",
    [
        ("SECRET_KEY", "secret_key_required"),
        ("ADMIN_PASSWORD", "admin_password_required"),
    ],
)
def test_production_rejects_missing_secrets_without_generation(
    monkeypatch, tmp_path, missing_key, reason_code
):
    monkeypatch.delenv("SCHEMA_TOLERANT", raising=False)
    environ = _release_environment(tmp_path, APP_ENV="production")
    environ.pop(missing_key)
    database = Database.for_path(environ["DB_FILE"])

    with pytest.raises(StartupContractError) as error:
        StartupPreflight(database, environ).run(initialize_database=True)

    assert error.value.reason_code == reason_code
    assert missing_key not in environ
    assert "SCHEMA_TOLERANT" not in os.environ
    assert database.inspect_state().state == DatabaseState.ABSENT


def test_production_rejects_explicit_schema_tolerant_flag(monkeypatch, tmp_path):
    environ = _release_environment(
        tmp_path, APP_ENV="production", SCHEMA_TOLERANT="1"
    )
    database = Database.for_path(environ["DB_FILE"])

    with pytest.raises(StartupContractError) as error:
        StartupPreflight(database, environ).run(initialize_database=False)

    assert error.value.reason_code == "schema_tolerant_not_allowed"
    assert database.inspect_state().state == DatabaseState.ABSENT


def test_fingerprint_check_cannot_be_bypassed_by_process_level_flag(
    monkeypatch, tmp_path
):
    # Leak the flag only into os.environ; the preflight mapping stays strict.
    monkeypatch.setenv("SCHEMA_TOLERANT", "1")
    environ = _release_environment(tmp_path, APP_ENV="production")
    database = _fingerprint_drifted_database(tmp_path, "leaked-flag-drifted.db")

    with pytest.raises(StartupContractError) as error:
        StartupPreflight(database, environ).run(initialize_database=False)

    assert error.value.reason_code == "schema_fingerprint_mismatch"
    # Scoped override must restore the caller's process-level flag.
    assert os.environ.get("SCHEMA_TOLERANT") == "1"


def test_development_allows_legacy_lenient_behavior(monkeypatch, tmp_path):
    monkeypatch.delenv("SCHEMA_TOLERANT", raising=False)
    environ = _release_environment(tmp_path, APP_ENV="development")
    environ.pop("SECRET_KEY")
    environ.pop("ADMIN_PASSWORD")
    database = _fingerprint_drifted_database(tmp_path, "dev-drifted.db")
    preflight = StartupPreflight(database, environ)

    with pytest.warns(UserWarning):
        snapshot = preflight.run(initialize_database=False)

    assert snapshot.checks["database"]["state"] == DatabaseState.CURRENT.value
    assert environ["SCHEMA_TOLERANT"] == "1"
    assert len(environ["SECRET_KEY"]) >= 16
    assert len(environ["ADMIN_PASSWORD"]) >= 8


def test_explicit_custom_environ_does_not_inherit_process_tolerant_flag(
    monkeypatch, tmp_path
):
    monkeypatch.setenv("SCHEMA_TOLERANT", "1")
    environ = _release_environment(tmp_path, APP_ENV="production")
    database = Database.for_path(environ["DB_FILE"])

    snapshot = StartupPreflight(database, environ).run(initialize_database=True)

    assert snapshot.checks["database"]["state"] == DatabaseState.CURRENT.value
    # Caller-supplied mapping remains authoritative and free of injected flags.
    assert "SCHEMA_TOLERANT" not in environ


# --- T2 continuation: the real server.py:2599 default entry -----------------
# server.py calls ``StartupPreflight(db())`` with NO environ argument, so the
# preflight falls back to ``os.environ``. The tests above all pass an explicit
# mapping; these two pin down that the no-argument path stays fail-closed.
# Environment is isolated with monkeypatch so the autouse conftest fixtures
# (which also set SECRET_KEY/ADMIN_PASSWORD) are restored automatically.


def test_default_entry_without_environ_strictly_rejects_drifted_fingerprint(
    monkeypatch, tmp_path
):
    # Mirror the process state of a real release start: no explicit dev opt-in,
    # no tolerant bypass, but trusted secrets present in the process env.
    monkeypatch.delenv("APP_ENV", raising=False)
    monkeypatch.delenv("SCHEMA_TOLERANT", raising=False)
    monkeypatch.setenv("SECRET_KEY", "default-entry-secret-key-value")
    monkeypatch.setenv("ADMIN_PASSWORD", "default-entry-admin-password")
    monkeypatch.setenv("CONFIG_DIR", str(tmp_path / "config"))
    database = _fingerprint_drifted_database(tmp_path, "default-entry-drifted.db")

    # No environ passed -> the preflight must bind to os.environ.
    preflight = StartupPreflight(database)
    assert preflight.environ is os.environ

    with pytest.raises(StartupContractError) as error:
        preflight.run(initialize_database=False)

    assert error.value.reason_code == "schema_fingerprint_mismatch"
    assert "APP_ENV" not in os.environ
    assert "SCHEMA_TOLERANT" not in os.environ


@pytest.mark.parametrize(
    "missing_key,present_key,valid_value,reason_code",
    [
        (
            "SECRET_KEY",
            "ADMIN_PASSWORD",
            "default-entry-admin-password",
            "secret_key_required",
        ),
        (
            "ADMIN_PASSWORD",
            "SECRET_KEY",
            "default-entry-secret-key-value",
            "admin_password_required",
        ),
    ],
)
def test_default_entry_without_environ_never_generates_missing_secrets(
    monkeypatch, tmp_path, missing_key, present_key, valid_value, reason_code
):
    monkeypatch.delenv("APP_ENV", raising=False)
    monkeypatch.delenv("SCHEMA_TOLERANT", raising=False)
    monkeypatch.delenv("SECRET_KEY", raising=False)
    monkeypatch.delenv("ADMIN_PASSWORD", raising=False)
    monkeypatch.setenv(present_key, valid_value)
    monkeypatch.setenv("CONFIG_DIR", str(tmp_path / "config"))
    database = Database.for_path(tmp_path / "default-entry-no-secrets.db")

    # No environ passed -> the preflight must bind to os.environ, which has no
    # development opt-in and therefore must fail closed instead of generating.
    preflight = StartupPreflight(database)
    assert preflight.environ is os.environ

    with pytest.raises(StartupContractError) as error:
        preflight.run(initialize_database=True)

    assert error.value.reason_code == reason_code
    # The missing secret was NOT auto-generated into the process env.
    assert missing_key not in os.environ
    assert os.environ.get(present_key) == valid_value
    # Failing the secret contract happens before any database is created.
    assert database.inspect_state().state == DatabaseState.ABSENT
