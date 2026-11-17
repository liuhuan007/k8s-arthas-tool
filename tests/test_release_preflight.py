import importlib.metadata
import json
from collections import namedtuple
from pathlib import Path

import pytest

from models.db import Database, DatabaseState
from services.startup_preflight import StartupContractError, StartupPreflight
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
