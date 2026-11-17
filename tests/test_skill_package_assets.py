import json
import sqlite3
import stat
import zipfile
from pathlib import Path

import pytest

from services.skill_registry import SkillRegistry


class _Database:
    def __init__(self, path: Path):
        self.conn = sqlite3.connect(path)
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript(
            """
            CREATE TABLE skill_registry (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                version TEXT NOT NULL,
                description TEXT,
                category TEXT,
                level INTEGER,
                risk_level TEXT,
                estimated_duration INTEGER,
                source TEXT DEFAULT 'custom',
                status TEXT DEFAULT 'draft',
                dsl TEXT,
                parameters_schema TEXT,
                llm_prompt TEXT,
                arthas_command TEXT,
                handler TEXT,
                handler_key TEXT,
                capability_id INTEGER,
                evidence_expectations_json TEXT NOT NULL DEFAULT '["arthas_output"]',
                package_path TEXT,
                entrypoint_path TEXT,
                package_manifest_json TEXT,
                package_digest TEXT,
                published_at TIMESTAMP,
                created_by INTEGER,
                marketplace_id INTEGER,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                UNIQUE(name, version)
            );
            CREATE TABLE audit_logs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER,
                action TEXT NOT NULL,
                resource_type TEXT,
                resource_id TEXT,
                details TEXT,
                timestamp TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );
            """
        )
        self.conn.commit()

    def execute(self, sql, params=()):
        cursor = self.conn.execute(sql, params)
        self.conn.commit()
        return cursor

    def fetch_one(self, sql, params=()):
        row = self.conn.execute(sql, params).fetchone()
        return dict(row) if row else None

    def fetch_all(self, sql, params=()):
        return [dict(row) for row in self.conn.execute(sql, params).fetchall()]

    def insert(self, table, data):
        columns = ", ".join(data)
        placeholders = ", ".join("?" for _ in data)
        cursor = self.conn.execute(
            f"INSERT INTO {table} ({columns}) VALUES ({placeholders})",
            tuple(data.values()),
        )
        self.conn.commit()
        return cursor.lastrowid


def _write_package(root: Path, *, body: str = "Inspect JVM threads safely.") -> Path:
    root.mkdir(parents=True)
    (root / "SKILL.md").write_text(
        "\n".join(
            (
                "---",
                "name: thread-analysis",
                "description: Analyze JVM thread evidence",
                "version: 1.2.3",
                "---",
                "# Thread Analysis",
                body,
            )
        ),
        encoding="utf-8",
    )
    (root / "references").mkdir()
    (root / "references" / "guide.md").write_text("Reference marker", encoding="utf-8")
    (root / "scripts").mkdir()
    (root / "scripts" / "marker.py").write_text(
        "raise RuntimeError('must never execute')",
        encoding="utf-8",
    )
    return root


@pytest.fixture
def registry(tmp_path):
    database = _Database(tmp_path / "skills.db")
    instance = SkillRegistry(database=database, skill_root=tmp_path / "managed-skills")
    instance._log_audit = lambda *args, **kwargs: None
    yield instance
    database.conn.close()


def test_complete_directory_import_preserves_assets_and_is_idempotent(registry, tmp_path):
    source = _write_package(tmp_path / "source")
    duplicate_source = _write_package(tmp_path / "duplicate-source")

    first_id = registry.import_package_directory(source, created_by=7)
    second_id = registry.import_package_directory(duplicate_source, created_by=7)

    assert second_id == first_id
    skill = registry.get_skill(first_id)
    package_dir = registry.resolve_package_directory(skill)
    assert package_dir == registry.skill_root / "thread-analysis" / "1.2.3"
    assert (package_dir / "SKILL.md").read_text(encoding="utf-8").endswith(
        "Inspect JVM threads safely."
    )
    assert (package_dir / "references" / "guide.md").read_text(encoding="utf-8") == "Reference marker"
    assert (package_dir / "scripts" / "marker.py").exists()
    assert skill["package_path"] == "thread-analysis/1.2.3"
    assert skill["entrypoint_path"] == "SKILL.md"
    manifest = json.loads(skill["package_manifest_json"])
    assert [entry["path"] for entry in manifest] == [
        "SKILL.md",
        "references/guide.md",
        "scripts/marker.py",
    ]
    assert len(skill["package_digest"]) == 64


def test_same_name_and_version_with_different_package_is_rejected(registry, tmp_path):
    registry.import_package_directory(_write_package(tmp_path / "first"), created_by=7)

    with pytest.raises(ValueError, match="different content"):
        registry.import_package_directory(
            _write_package(tmp_path / "second", body="Changed package body"),
            created_by=7,
        )


def test_zip_import_rejects_path_traversal_and_symlink_members(registry, tmp_path):
    traversal = tmp_path / "traversal.zip"
    with zipfile.ZipFile(traversal, "w") as archive:
        archive.writestr("SKILL.md", "---\nname: bad\ndescription: bad\n---\n")
        archive.writestr("../outside.txt", "escape")
    with pytest.raises(ValueError, match="unsafe ZIP member"):
        registry.import_package_zip(traversal, created_by=7)

    symlink_zip = tmp_path / "symlink.zip"
    with zipfile.ZipFile(symlink_zip, "w") as archive:
        archive.writestr("SKILL.md", "---\nname: bad-link\ndescription: bad\n---\n")
        link = zipfile.ZipInfo("scripts/link")
        link.create_system = 3
        link.external_attr = (stat.S_IFLNK | 0o777) << 16
        archive.writestr(link, "../outside")
    with pytest.raises(ValueError, match="link"):
        registry.import_package_zip(symlink_zip, created_by=7)


@pytest.mark.parametrize("member_name", ["references/log.txt:secret", "scripts/CON.py"])
def test_zip_import_rejects_windows_unsafe_member_names(
    registry,
    tmp_path,
    member_name,
):
    archive_path = tmp_path / "windows-unsafe.zip"
    with zipfile.ZipFile(archive_path, "w") as archive:
        archive.writestr(
            "SKILL.md",
            "---\nname: windows-safe\ndescription: safe metadata\n---\n# Safe\n",
        )
        archive.writestr(member_name, "unsafe")

    with pytest.raises(ValueError, match="unsafe ZIP member"):
        registry.import_package_zip(archive_path, created_by=7)


def test_zip_import_rejects_case_insensitive_path_collisions(registry, tmp_path):
    archive_path = tmp_path / "case-collision.zip"
    with zipfile.ZipFile(archive_path, "w") as archive:
        archive.writestr(
            "SKILL.md",
            "---\nname: collision\ndescription: collision\n---\n# Collision\n",
        )
        archive.writestr("skill.md", "case collision")

    with pytest.raises(ValueError, match="duplicate paths"):
        registry.import_package_zip(archive_path, created_by=7)


def test_package_limits_fail_closed_before_asset_install(registry, tmp_path, monkeypatch):
    source = _write_package(tmp_path / "large")
    monkeypatch.setattr(registry, "MAX_PACKAGE_FILES", 2)

    with pytest.raises(ValueError, match="too many files"):
        registry.import_package_directory(source, created_by=7)

    assert not registry.skill_root.exists() or not any(registry.skill_root.rglob("SKILL.md"))


def test_readonly_viewer_returns_markdown_body_without_paths_or_script_contents(registry, tmp_path):
    skill_id = registry.import_package_directory(_write_package(tmp_path / "viewer"), created_by=7)

    owner_view = registry.view_skill(skill_id, user_id=7, is_admin=False)
    admin_view = registry.view_skill(skill_id, user_id=99, is_admin=True)

    assert owner_view == admin_view
    assert owner_view["name"] == "thread-analysis"
    assert owner_view["version"] == "1.2.3"
    assert owner_view["markdown"].startswith("# Thread Analysis")
    assert "must never execute" not in json.dumps(owner_view)
    assert str(registry.skill_root) not in json.dumps(owner_view)
    assert "package_path" not in owner_view
    with pytest.raises(PermissionError):
        registry.view_skill(skill_id, user_id=8, is_admin=False)


def test_imported_package_cannot_forge_builtin_source(registry, tmp_path):
    source = _write_package(tmp_path / "forged-builtin")
    skill_md = source / "SKILL.md"
    skill_md.write_text(
        skill_md.read_text(encoding="utf-8").replace(
            "version: 1.2.3",
            "version: 1.2.3\nsource: builtin",
        ),
        encoding="utf-8",
    )

    skill_id = registry.import_package_directory(source, created_by=7)

    assert registry.get_skill(skill_id)["source"] == "custom"
    with pytest.raises(PermissionError):
        registry.view_skill(skill_id, user_id=8, is_admin=False)


def test_skill_management_requires_owner_or_admin_and_keeps_digest_immutable(
    registry,
    tmp_path,
):
    skill_id = registry.import_package_directory(_write_package(tmp_path / "owned"), created_by=7)
    original_digest = registry.get_skill(skill_id)["package_digest"]

    with pytest.raises(PermissionError):
        registry.validate_skill(skill_id, user_id=8, is_admin=False)
    with pytest.raises(PermissionError):
        registry.update_skill(
            skill_id,
            {"description": "forged"},
            user_id=8,
            is_admin=False,
        )
    assert registry.update_skill(
        skill_id,
        {"description": "admin update", "package_digest": "0" * 64},
        user_id=99,
        is_admin=True,
    )
    skill = registry.get_skill(skill_id)
    assert skill["description"] == "admin update"
    assert skill["package_digest"] == original_digest


def test_deleting_unpublished_package_removes_managed_assets(registry, tmp_path):
    skill_id = registry.import_package_directory(_write_package(tmp_path / "delete"), created_by=7)
    package_dir = registry.resolve_package_directory(registry.get_skill(skill_id))

    assert registry.delete_skill(skill_id, user_id=7, is_admin=False) is True
    assert registry.get_skill(skill_id) is None
    assert not package_dir.exists()


def test_managed_skill_root_reparse_point_is_rejected(registry, tmp_path, monkeypatch):
    source = _write_package(tmp_path / "reparse-source")
    original = registry._is_link_like

    def _is_link_like(path):
        if Path(path) == registry.skill_root:
            return True
        return original(Path(path))

    monkeypatch.setattr(registry, "_is_link_like", _is_link_like)

    with pytest.raises(ValueError, match="reparse point"):
        registry.import_package_directory(source, created_by=7)


def test_database_insert_failure_removes_newly_installed_package(
    registry,
    tmp_path,
    monkeypatch,
):
    source = _write_package(tmp_path / "db-failure")
    monkeypatch.setattr(
        registry.db,
        "insert",
        lambda *args, **kwargs: (_ for _ in ()).throw(sqlite3.IntegrityError("db failed")),
    )

    with pytest.raises(sqlite3.IntegrityError, match="db failed"):
        registry.import_package_directory(source, created_by=7)

    assert not (registry.skill_root / "thread-analysis" / "1.2.3").exists()
