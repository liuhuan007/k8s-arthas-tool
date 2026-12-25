import os
import sqlite3
from pathlib import Path

import pytest

from models.schema import CURRENT_SCHEMA_CONTRACT, SCHEMA_VERSION


def _project_root(tmp_path):
    root = tmp_path / "project"
    (root / "data" / "db").mkdir(parents=True)
    return root


def _create_database(path, table_name="sentinel"):
    connection = sqlite3.connect(path)
    connection.execute(f"CREATE TABLE {table_name} (id INTEGER PRIMARY KEY)")
    connection.commit()
    connection.close()


def _tables(path):
    connection = sqlite3.connect(path)
    try:
        return {
            row[0]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            ).fetchall()
        }
    finally:
        connection.close()


def test_reset_database_defaults_to_dry_run(tmp_path):
    from tools.reset_database import reset_database

    project_root = _project_root(tmp_path)
    database_path = project_root / "data" / "db" / "dry-run.db"
    _create_database(database_path)

    result = reset_database(database_path, project_root=project_root)

    assert result["dry_run"] is True
    assert database_path.exists()
    assert "sentinel" in _tables(database_path)


@pytest.mark.parametrize("suffix", ["", ".txt", ".json"])
def test_reset_database_rejects_non_sqlite_paths(tmp_path, suffix):
    from tools.reset_database import reset_database

    project_root = _project_root(tmp_path)
    path = project_root / "data" / "db" / ("invalid" + suffix)
    if not suffix:
        path.mkdir()
    else:
        path.write_text("not sqlite", encoding="utf-8")

    with pytest.raises(ValueError):
        reset_database(path, confirm=True, project_root=project_root)


def test_reset_database_rejects_paths_outside_data_db(tmp_path):
    from tools.reset_database import reset_database

    project_root = _project_root(tmp_path)
    outside_path = tmp_path / "outside.db"
    _create_database(outside_path)

    with pytest.raises(ValueError, match="data/db"):
        reset_database(outside_path, confirm=True, project_root=project_root)

    assert "sentinel" in _tables(outside_path)


def test_reset_database_rejects_symlink_escape(tmp_path):
    from tools.reset_database import reset_database

    project_root = _project_root(tmp_path)
    outside_path = tmp_path / "outside.db"
    _create_database(outside_path)
    link_path = project_root / "data" / "db" / "linked.db"
    try:
        os.symlink(outside_path, link_path)
    except (OSError, NotImplementedError):
        pytest.skip("symbolic links are not available")

    with pytest.raises(ValueError, match="symbolic link|data/db"):
        reset_database(link_path, confirm=True, project_root=project_root)

    assert "sentinel" in _tables(outside_path)


def test_confirmed_reset_can_backup_and_rebuild(tmp_path, monkeypatch):
    from tools.reset_database import reset_database

    monkeypatch.setenv("ADMIN_PASSWORD", "phase65-reset-admin-password")

    project_root = _project_root(tmp_path)
    database_path = project_root / "data" / "db" / "reset.db"
    _create_database(database_path)

    result = reset_database(
        database_path,
        confirm=True,
        backup=True,
        project_root=project_root,
    )

    backup_path = Path(result["backup_path"])
    assert result["dry_run"] is False
    assert database_path.exists()
    assert backup_path.exists()
    assert "sentinel" not in _tables(database_path)
    assert "agent_delegation_tasks" in _tables(database_path)
    assert "sentinel" in _tables(backup_path)

    connection = sqlite3.connect(database_path)
    try:
        marker = connection.execute(
            "SELECT schema_version, schema_fingerprint FROM schema_metadata"
        ).fetchone()
    finally:
        connection.close()
    assert marker == (SCHEMA_VERSION, CURRENT_SCHEMA_CONTRACT.fingerprint)


def test_confirmed_reset_rejects_active_sidecars(tmp_path, monkeypatch):
    from tools.reset_database import reset_database

    monkeypatch.setenv("ADMIN_PASSWORD", "phase65-reset-admin-password")
    project_root = _project_root(tmp_path)
    database_path = project_root / "data" / "db" / "active.db"
    _create_database(database_path)
    Path(f"{database_path}-wal").write_bytes(b"active")

    with pytest.raises(ValueError, match="sidecar"):
        reset_database(
            database_path,
            confirm=True,
            backup=True,
            project_root=project_root,
        )

    assert "sentinel" in _tables(database_path)


def test_confirmed_reset_requires_explicit_admin_secret_and_restores_backup(
    tmp_path,
    monkeypatch,
):
    from tools.reset_database import reset_database

    monkeypatch.delenv("ADMIN_PASSWORD", raising=False)
    project_root = _project_root(tmp_path)
    database_path = project_root / "data" / "db" / "restore.db"
    _create_database(database_path)

    with pytest.raises(ValueError, match="ADMIN_PASSWORD"):
        reset_database(
            database_path,
            confirm=True,
            backup=True,
            project_root=project_root,
        )

    assert database_path.exists()
    assert "sentinel" in _tables(database_path)
