#!/usr/bin/env python3
"""Skill Registry 服务 - 管理Skill的导入、校验、版本、发布"""
import json
import re
import logging
import hashlib
import os
import shutil
import stat
import tempfile
import unicodedata
import zipfile
from contextlib import contextmanager
from typing import Optional, List, Dict, Any, Tuple
from datetime import datetime
from pathlib import Path, PurePosixPath

log = logging.getLogger(__name__)

PROJECT_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_SKILL_ROOT = PROJECT_ROOT / "data" / "skills"


class SkillRegistry:
    """Skill注册中心 - 管理态核心"""

    # Arthas 命令白名单
    ALLOWED_COMMANDS_LOW_RISK = [
        "dashboard", "thread", "jvm", "sysprop", "sysenv",
        "vmoption", "memory", "heap", "gc", "logger",
        "sc", "sm", "jad", "classloader", "perfcounter", "ss"
    ]

    ALLOWED_COMMANDS_MEDIUM_RISK = [
        "trace", "watch", "stack", "monitor", "tt",
        "profiler", "heapdump", "vmtool"
    ]

    FORBIDDEN_COMMANDS = [
        "redefine", "retransform",  # 修改代码
        "ognl", "reset", "shutdown"  # 高风险操作
    ]

    MAX_PACKAGE_FILES = 256
    MAX_PACKAGE_FILE_BYTES = 2 * 1024 * 1024
    MAX_PACKAGE_BYTES = 20 * 1024 * 1024

    def __init__(self, database=None, skill_root: str | Path | None = None):
        if database is None:
            from models.db import get_db
            database = get_db()
        self.db = database
        self.skill_root = Path(skill_root or DEFAULT_SKILL_ROOT)

    def import_package_directory(self, dir_path: str | Path, created_by: int = None) -> int:
        source = Path(dir_path)
        if not source.exists() or not source.is_dir():
            raise ValueError(f"Skill package directory does not exist: {dir_path}")
        assets = self._collect_directory_assets(source)
        return self._install_package_assets(assets, created_by)

    def import_package_zip(self, file_path: str | Path, created_by: int = None) -> int:
        archive_path = Path(file_path)
        if not archive_path.exists() or not archive_path.is_file():
            raise FileNotFoundError(f"Skill package archive does not exist: {file_path}")
        try:
            with zipfile.ZipFile(archive_path) as archive:
                assets = self._collect_zip_assets(archive)
        except zipfile.BadZipFile as exc:
            raise ValueError("Invalid Skill package ZIP") from exc
        return self._install_package_assets(assets, created_by)

    def resolve_package_directory(self, skill: Dict[str, Any]) -> Path:
        package_dir, _ = self._verified_package_assets(skill)
        return package_dir

    def _verified_package_assets(
        self,
        skill: Dict[str, Any],
    ) -> Tuple[Path, List[Tuple[str, bytes]]]:
        relative = self._safe_relative_path(skill.get("package_path"), directory=True)
        package_dir = self.skill_root.joinpath(*relative.parts)
        self._assert_safe_managed_path(package_dir)
        if not package_dir.exists() or not package_dir.is_dir() or self._is_link_like(package_dir):
            raise ValueError("Skill package directory is missing or unsafe")
        assets = self._collect_directory_assets(package_dir)
        digest, _ = self._package_manifest(assets)
        if digest != str(skill.get("package_digest") or ""):
            raise ValueError("Skill package digest mismatch")
        return package_dir, assets

    def view_skill(self, skill_id: int, *, user_id: int, is_admin: bool = False) -> Dict[str, Any]:
        skill = self._get_skill(skill_id)
        if not skill:
            raise ValueError(f"Skill {skill_id} not found")
        if not is_admin and skill.get("created_by") != user_id and skill.get("source") != "builtin":
            raise PermissionError("Skill viewer access denied")
        package_dir, assets = self._verified_package_assets(skill)
        entrypoint = self._safe_relative_path(skill.get("entrypoint_path") or "SKILL.md")
        if entrypoint.as_posix() != "SKILL.md":
            raise ValueError("Skill entrypoint must be SKILL.md")
        content = dict(assets)["SKILL.md"].decode("utf-8")
        _, markdown = self._parse_standard_skill_markdown(content)
        return {
            "id": int(skill["id"]),
            "name": skill["name"],
            "version": skill["version"],
            "description": skill.get("description") or "",
            "markdown": markdown,
        }

    def resolve_published_skill_directories(
        self,
        skill_names: List[str] | Tuple[str, ...],
        *,
        user_id: int,
        is_admin: bool = False,
        expected_digests: Optional[Dict[str, str]] = None,
    ) -> List[Path]:
        directories = []
        seen = set()
        for raw_name in skill_names:
            name = self._normalize_package_name(raw_name)
            if name in seen:
                continue
            seen.add(name)
            if is_admin:
                skill = self.db.fetch_one(
                    "SELECT * FROM skill_registry WHERE name = ? AND status = 'published' "
                    "ORDER BY published_at DESC, id DESC LIMIT 1",
                    (name,),
                )
            else:
                skill = self.db.fetch_one(
                    "SELECT * FROM skill_registry WHERE name = ? AND status = 'published' "
                    "AND (created_by = ? OR source = 'builtin') "
                    "ORDER BY CASE WHEN created_by = ? THEN 0 ELSE 1 END, "
                    "published_at DESC, id DESC LIMIT 1",
                    (name, user_id, user_id),
                )
            if not skill:
                continue
            if not is_admin and skill.get("created_by") != user_id and skill.get("source") != "builtin":
                continue
            expected_digest = (expected_digests or {}).get(name)
            if expected_digest and skill.get("package_digest") != expected_digest:
                raise ValueError("Skill package digest does not match service profile snapshot")
            directories.append(self.resolve_package_directory(skill))
        return directories

    def is_admin_user(self, user_id: int) -> bool:
        try:
            row = self.db.fetch_one("SELECT role FROM users WHERE id = ?", (int(user_id),))
        except Exception:
            return False
        return bool(row and row.get("role") == "admin")

    @classmethod
    def verify_package_directory(
        cls,
        directory: str | Path,
        *,
        managed_root: str | Path,
        expected_digest: str,
    ) -> Path:
        path, _ = cls.load_verified_package_assets(
            directory,
            managed_root=managed_root,
            expected_digest=expected_digest,
        )
        return path

    @classmethod
    def load_verified_package_assets(
        cls,
        directory: str | Path,
        *,
        managed_root: str | Path,
        expected_digest: str,
    ) -> Tuple[Path, List[Tuple[str, bytes]]]:
        inspector = cls.__new__(cls)
        inspector.skill_root = Path(managed_root)
        path = Path(directory)
        inspector._assert_safe_managed_path(path)
        if not path.exists() or not path.is_dir():
            raise ValueError("Skill package directory is unavailable")
        assets = inspector._collect_directory_assets(path)
        digest, _ = inspector._package_manifest(assets)
        if digest != str(expected_digest or ""):
            raise ValueError("Skill package digest mismatch")
        return path.resolve(strict=True), assets

    def _collect_directory_assets(self, root: Path) -> List[Tuple[str, bytes]]:
        root = Path(os.path.abspath(os.fspath(root)))
        if self._is_link_like(root):
            raise ValueError("Skill package root must not be a link or reparse point")
        assets = []
        total_bytes = 0
        for current_root, directory_names, file_names in os.walk(root, topdown=True, followlinks=False):
            current = Path(current_root)
            for directory_name in list(directory_names):
                directory = current / directory_name
                if self._is_link_like(directory):
                    raise ValueError("Skill package must not contain links or reparse points")
            for file_name in file_names:
                path = current / file_name
                if self._is_link_like(path) or not path.is_file():
                    raise ValueError("Skill package must contain regular files only")
                try:
                    relative = path.relative_to(root).as_posix()
                except ValueError as exc:
                    raise ValueError("Skill package path escaped root") from exc
                safe_relative = self._safe_relative_path(relative).as_posix()
                size = path.stat().st_size
                if size > self.MAX_PACKAGE_FILE_BYTES:
                    raise ValueError(f"Skill package file is too large: {safe_relative}")
                data = path.read_bytes()
                if len(data) > self.MAX_PACKAGE_FILE_BYTES:
                    raise ValueError(f"Skill package file is too large: {safe_relative}")
                total_bytes += len(data)
                assets.append((safe_relative, data))
                self._enforce_package_limits(len(assets), total_bytes)
        return sorted(assets, key=lambda item: item[0])

    def _collect_zip_assets(self, archive: zipfile.ZipFile) -> List[Tuple[str, bytes]]:
        raw_assets = []
        total_bytes = 0
        for member in archive.infolist():
            normalized_name = str(member.filename or "").replace("\\", "/")
            if not normalized_name or normalized_name.endswith("/"):
                continue
            if self._zip_member_is_link(member):
                raise ValueError("Skill package ZIP contains a link member")
            relative = self._safe_relative_path(normalized_name).as_posix()
            if member.file_size > self.MAX_PACKAGE_FILE_BYTES:
                raise ValueError(f"Skill package file is too large: {relative}")
            data = archive.read(member)
            if len(data) > self.MAX_PACKAGE_FILE_BYTES:
                raise ValueError(f"Skill package file is too large: {relative}")
            total_bytes += len(data)
            raw_assets.append((relative, data))
            self._enforce_package_limits(len(raw_assets), total_bytes)
        return self._strip_zip_root(raw_assets)

    def _install_package_assets(self, assets: List[Tuple[str, bytes]], created_by: int) -> int:
        asset_map = dict(assets)
        portable_paths = [unicodedata.normalize("NFC", path).casefold() for path, _ in assets]
        if len(asset_map) != len(assets) or len(set(portable_paths)) != len(portable_paths):
            raise ValueError("Skill package contains duplicate paths")
        entrypoint = asset_map.get("SKILL.md")
        if entrypoint is None:
            raise ValueError("Skill package root must contain SKILL.md")
        try:
            content = entrypoint.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise ValueError("SKILL.md must be UTF-8") from exc
        metadata, _ = self._parse_standard_skill_markdown(content)
        name = self._normalize_package_name(metadata.get("name"))
        version = self._normalize_version(metadata.get("version") or "1.0.0")
        skill_data = dict(metadata)
        skill_data.update(
            {
                "name": name,
                "version": version,
                "description": str(metadata.get("description") or "").strip(),
                "category": metadata.get("category") or "ai",
                "level": self._normalize_level(metadata.get("level", 1)),
                "source": "custom",
            }
        )
        validated = self._validate_skill(skill_data)
        digest, manifest = self._package_manifest(assets)
        relative_package = PurePosixPath(name, version).as_posix()
        existing = self.get_skill_by_name_version(name, version)
        if existing:
            if existing.get("package_digest") != digest:
                raise ValueError("Skill package name/version already exists with different content")
            self._ensure_package_installed(relative_package, assets, expected_digest=digest)
            return int(existing["id"])

        validated.update(
            {
                "package_path": relative_package,
                "entrypoint_path": "SKILL.md",
                "package_manifest_json": json.dumps(manifest, ensure_ascii=False, separators=(",", ":")),
                "package_digest": digest,
            }
        )
        installed = self._ensure_package_installed(relative_package, assets, expected_digest=digest)
        try:
            skill_id = self._store_skill(validated, created_by)
        except Exception:
            if installed:
                shutil.rmtree(self.skill_root / Path(relative_package), ignore_errors=True)
            raise
        self._log_audit(
            "import_skill_package",
            skill_id,
            {"name": name, "version": version, "package_digest": digest},
            created_by,
        )
        return skill_id

    def _ensure_package_installed(
        self,
        relative_package: str,
        assets: List[Tuple[str, bytes]],
        *,
        expected_digest: str,
    ) -> bool:
        destination = self.skill_root / Path(relative_package)
        if self.skill_root.exists():
            self._assert_safe_managed_path(self.skill_root)
        if destination.exists():
            self._assert_safe_managed_path(destination)
            existing_assets = self._collect_directory_assets(destination)
            existing_digest, _ = self._package_manifest(existing_assets)
            if existing_digest != expected_digest:
                raise ValueError("Managed Skill package path already contains different content")
            return False
        self.skill_root.mkdir(parents=True, exist_ok=True)
        self._assert_safe_managed_path(self.skill_root)
        staging_root = self.skill_root / ".staging"
        staging_root.mkdir(exist_ok=True)
        self._assert_safe_managed_path(staging_root)
        temporary = Path(tempfile.mkdtemp(prefix="skill-", dir=staging_root))
        try:
            for relative, data in assets:
                target = temporary / Path(relative)
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(data)
            destination.parent.mkdir(parents=True, exist_ok=True)
            self._assert_safe_managed_path(destination.parent)
            os.replace(temporary, destination)
            self._assert_safe_managed_path(destination)
            installed_assets = self._collect_directory_assets(destination)
            installed_digest, _ = self._package_manifest(installed_assets)
            if installed_digest != expected_digest:
                shutil.rmtree(destination, ignore_errors=True)
                raise ValueError("Installed Skill package digest mismatch")
            return True
        finally:
            if temporary.exists():
                self._assert_safe_managed_path(temporary)
                shutil.rmtree(temporary, ignore_errors=True)

    def _package_manifest(self, assets: List[Tuple[str, bytes]]) -> Tuple[str, List[Dict[str, Any]]]:
        digest = hashlib.sha256()
        manifest = []
        for relative, data in sorted(assets, key=lambda item: item[0]):
            encoded_path = relative.encode("utf-8")
            digest.update(len(encoded_path).to_bytes(4, "big"))
            digest.update(encoded_path)
            digest.update(len(data).to_bytes(8, "big"))
            digest.update(data)
            manifest.append(
                {
                    "path": relative,
                    "size": len(data),
                    "sha256": hashlib.sha256(data).hexdigest(),
                }
            )
        return digest.hexdigest(), manifest

    def _parse_standard_skill_markdown(self, content: str) -> Tuple[Dict[str, Any], str]:
        lines = content.splitlines(keepends=True)
        if not lines or lines[0].strip() != "---":
            raise ValueError("SKILL.md must start with YAML frontmatter")
        end_index = next(
            (index for index, line in enumerate(lines[1:], start=1) if line.strip() == "---"),
            None,
        )
        if end_index is None:
            raise ValueError("SKILL.md frontmatter is not closed")
        metadata = self._parse_yaml("".join(lines[1:end_index]))
        if not isinstance(metadata, dict):
            raise ValueError("SKILL.md frontmatter must be an object")
        for field in ("name", "description"):
            if not isinstance(metadata.get(field), str) or not metadata[field].strip():
                raise ValueError(f"SKILL.md frontmatter requires {field}")
        return metadata, "".join(lines[end_index + 1 :]).lstrip("\r\n")

    @staticmethod
    def _normalize_package_name(value: Any) -> str:
        name = str(value or "").strip().lower().replace("_", "-").replace(" ", "-")
        name = re.sub(r"-+", "-", name)
        if not re.fullmatch(r"[a-z0-9][a-z0-9.-]{0,127}", name) or name in {".", ".."}:
            raise ValueError("Skill package name is invalid")
        return name

    @staticmethod
    def _normalize_version(value: Any) -> str:
        version = str(value or "").strip()
        if not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+(?:[-+][A-Za-z0-9.-]+)?", version):
            raise ValueError("Skill package version is invalid")
        return version

    @staticmethod
    def _normalize_level(value: Any) -> int:
        try:
            level = int(value)
        except (TypeError, ValueError) as exc:
            raise ValueError("Skill level is invalid") from exc
        return level

    @staticmethod
    def _safe_relative_path(value: Any, directory: bool = False) -> PurePosixPath:
        raw = str(value or "").strip().replace("\\", "/")
        path = PurePosixPath(raw)
        if (
            not raw
            or path.is_absolute()
            or any(part in {"", ".", ".."} for part in path.parts)
            or re.match(r"^[A-Za-z]:", raw)
        ):
            label = "package path" if directory else "ZIP member"
            raise ValueError(f"unsafe {label}: {value}")
        windows_reserved = {
            "con", "prn", "aux", "nul",
            *(f"com{index}" for index in range(1, 10)),
            *(f"lpt{index}" for index in range(1, 10)),
        }
        for part in path.parts:
            stem = part.split(".", 1)[0].casefold()
            if (
                ":" in part
                or part.endswith((" ", "."))
                or stem in windows_reserved
                or any(ord(character) < 32 for character in part)
            ):
                label = "package path" if directory else "ZIP member"
                raise ValueError(f"unsafe {label}: {value}")
        return path

    @staticmethod
    def _zip_member_is_link(member: zipfile.ZipInfo) -> bool:
        mode = member.external_attr >> 16
        return stat.S_IFMT(mode) == stat.S_IFLNK

    @classmethod
    def _is_link_like(cls, path: Path) -> bool:
        if path.is_symlink():
            return True
        try:
            attributes = getattr(path.lstat(), "st_file_attributes", 0)
        except OSError:
            return False
        reparse_flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
        return bool(attributes & reparse_flag)

    def _assert_safe_managed_path(self, path: Path) -> None:
        root = Path(os.path.abspath(os.fspath(self.skill_root)))
        candidate = Path(os.path.abspath(os.fspath(path)))
        try:
            if os.path.commonpath([str(root), str(candidate)]) != str(root):
                raise ValueError("Managed Skill path escaped root")
        except ValueError as exc:
            raise ValueError("Managed Skill path escaped root") from exc
        current = candidate
        while True:
            if os.path.lexists(current) and self._is_link_like(current):
                raise ValueError("Managed Skill path contains a link or reparse point")
            if current == root:
                break
            if current.parent == current:
                raise ValueError("Managed Skill path escaped root")
            current = current.parent
        if root.exists() and candidate.exists():
            root_real = Path(os.path.realpath(root))
            candidate_real = Path(os.path.realpath(candidate))
            try:
                if os.path.commonpath([str(root_real), str(candidate_real)]) != str(root_real):
                    raise ValueError("Managed Skill path escaped root")
            except ValueError as exc:
                raise ValueError("Managed Skill path escaped root") from exc

    def _enforce_package_limits(self, file_count: int, total_bytes: int) -> None:
        if file_count > self.MAX_PACKAGE_FILES:
            raise ValueError("Skill package contains too many files")
        if total_bytes > self.MAX_PACKAGE_BYTES:
            raise ValueError("Skill package is too large")

    def _strip_zip_root(self, assets: List[Tuple[str, bytes]]) -> List[Tuple[str, bytes]]:
        paths = [PurePosixPath(relative) for relative, _ in assets]
        if PurePosixPath("SKILL.md") in paths:
            return sorted(assets, key=lambda item: item[0])
        entrypoints = [path for path in paths if path.name == "SKILL.md"]
        if len(entrypoints) != 1:
            return sorted(assets, key=lambda item: item[0])
        prefix = entrypoints[0].parent
        if str(prefix) == "." or any(path.parts[: len(prefix.parts)] != prefix.parts for path in paths):
            return sorted(assets, key=lambda item: item[0])
        return sorted(
            ((PurePosixPath(*PurePosixPath(relative).parts[len(prefix.parts) :]).as_posix(), data) for relative, data in assets),
            key=lambda item: item[0],
        )

    def import_skill(self, skill_data: Dict[str, Any], created_by: int = None) -> int:
        """导入 Skill

        Args:
            skill_data: Skill数据字典
            created_by: 创建者ID

        Returns:
            int: Skill ID

        Raises:
            ValueError: 校验失败时抛出
        """
        # 1. 校验格式
        validated = self._validate_skill(skill_data)
        if created_by is not None and validated.get("source") == "builtin":
            validated = dict(validated)
            validated["source"] = "custom"

        # 2. 检查版本冲突
        existing = self._find_skill_by_name(validated['name'])
        if existing:
            # 自动递增版本号
            validated['version'] = self._increment_version(
                validated.get('version', '1.0.0'),
                existing.get('version', '1.0.0')
            )

        # 3. 存储到 skill_registry
        skill_id = self._store_skill(validated, created_by)

        # 4. 记录审计日志
        self._log_audit("import_skill", skill_id, skill_data, created_by)

        return skill_id

    def import_from_file(self, file_path: str, created_by: int = None) -> int:
        """从文件导入 Skill

        Args:
            file_path: 文件路径
            created_by: 创建者ID

        Returns:
            int: Skill ID
        """
        path = Path(file_path)
        if not path.exists():
            raise FileNotFoundError(f"文件不存在: {file_path}")

        content = path.read_text(encoding='utf-8')
        skill_data = self._parse_skill_file(content, path.suffix)

        return self.import_skill(skill_data, created_by)

    def import_from_directory(self, dir_path: str, created_by: int = None) -> List[int]:
        """从目录批量导入 Skills

        Args:
            dir_path: 目录路径
            created_by: 创建者ID

        Returns:
            List[int]: Skill ID列表
        """
        path = Path(dir_path)
        if not path.exists() or not path.is_dir():
            raise ValueError(f"目录不存在: {dir_path}")

        skill_ids = []
        for file in path.glob("*.*"):
            if file.suffix in ['.md', '.yaml', '.yml', '.json']:
                try:
                    skill_id = self.import_from_file(str(file), created_by)
                    skill_ids.append(skill_id)
                    log.info(f"导入Skill成功: {file.name} -> ID {skill_id}")
                except Exception as e:
                    log.error(f"导入Skill失败: {file.name}, 错误: {e}")

        return skill_ids

    def _parse_skill_file(self, content: str, suffix: str) -> Dict[str, Any]:
        """解析Skill文件

        Args:
            content: 文件内容
            suffix: 文件后缀

        Returns:
            Dict[str, Any]: Skill数据
        """
        if suffix in ['.yaml', '.yml']:
            return self._parse_yaml(content)
        elif suffix == '.json':
            return self._parse_json(content)
        elif suffix == '.md':
            return self._parse_markdown(content)
        else:
            raise ValueError(f"不支持的文件格式: {suffix}")

    def _parse_yaml(self, content: str) -> Dict[str, Any]:
        """解析YAML格式"""
        try:
            import yaml
            return yaml.safe_load(content)
        except ImportError:
            # 如果没有安装yaml库，使用简单的解析
            return self._parse_simple_yaml(content)

    def _parse_simple_yaml(self, content: str) -> Dict[str, Any]:
        """简单的YAML解析（不依赖yaml库）"""
        result = {}
        for line in content.split('\n'):
            line = line.strip()
            if ':' in line and not line.startswith('#'):
                key, _, value = line.partition(':')
                key = key.strip()
                value = value.strip().strip('"').strip("'")
                if value:
                    result[key] = value
        return result

    def _parse_json(self, content: str) -> Dict[str, Any]:
        """解析JSON格式"""
        return json.loads(content)

    def _parse_markdown(self, content: str) -> Dict[str, Any]:
        """解析Markdown格式（提取前置元数据）"""
        result = {}

        # 提取YAML前置元数据
        if content.startswith('---'):
            end_idx = content.find('---', 3)
            if end_idx > 0:
                yaml_content = content[3:end_idx].strip()
                result = self._parse_simple_yaml(yaml_content)
                return result

        # 如果没有前置元数据，尝试从内容中提取
        lines = content.split('\n')
        for line in lines[:20]:  # 只看前20行
            line = line.strip()
            if line.startswith('name:'):
                result['name'] = line.split(':', 1)[1].strip()
            elif line.startswith('version:'):
                result['version'] = line.split(':', 1)[1].strip()
            elif line.startswith('description:'):
                result['description'] = line.split(':', 1)[1].strip()
            elif line.startswith('category:'):
                result['category'] = line.split(':', 1)[1].strip()
            elif line.startswith('level:'):
                try:
                    result['level'] = int(line.split(':', 1)[1].strip())
                except ValueError:
                    pass

        # 如果没有找到name，使用第一个标题
        if 'name' not in result:
            for line in lines:
                if line.startswith('# '):
                    result['name'] = line[2:].strip().lower().replace(' ', '-')
                    break

        return result

    def _find_skill_by_name(self, name: str) -> Optional[Dict[str, Any]]:
        """根据名称查找Skill"""
        return self.db.fetch_one(
            "SELECT * FROM skill_registry WHERE name = ? ORDER BY version DESC LIMIT 1",
            (name,)
        )

    def _increment_version(self, new_version: str, existing_version: str) -> str:
        """递增版本号"""
        try:
            # 解析版本号
            new_parts = list(map(int, new_version.split('.')))
            existing_parts = list(map(int, existing_version.split('.')))

            # 如果新版本 <= 现有版本，自动递增
            if new_parts <= existing_parts:
                existing_parts[2] += 1  # 递增补丁版本
                return '.'.join(map(str, existing_parts))

            return new_version
        except (ValueError, IndexError):
            # 版本号格式错误，返回默认值
            return "1.0.0"

    def validate_skill(
        self,
        skill_id: int,
        user_id: int = None,
        is_admin: bool = False,
    ) -> Tuple[bool, List[str]]:
        """校验 Skill

        Returns:
            Tuple[bool, List[str]]: (是否通过, 错误信息列表)
        """
        skill = self._get_skill(skill_id)
        if not skill:
            raise ValueError(f"Skill {skill_id} not found")
        self._authorize_skill(skill, user_id, is_admin)

        errors = []

        # 1. 校验参数 schema
        valid, msg = self._validate_parameters_schema(skill)
        if not valid:
            errors.append(f"参数Schema校验失败: {msg}")

        # 2. 校验命令白名单
        valid, msg = self._validate_command_whitelist(skill)
        if not valid:
            errors.append(f"命令白名单校验失败: {msg}")

        # 3. 校验DSL格式（如果有）
        if skill.get('dsl'):
            valid, msg = self._validate_dsl_format(skill['dsl'])
            if not valid:
                errors.append(f"DSL格式校验失败: {msg}")

        # 如果没有错误，更新状态
        if not errors:
            self._update_skill_status(skill_id, "validated")

        return len(errors) == 0, errors

    def _validate_dsl_format(self, dsl: str) -> Tuple[bool, str]:
        """校验DSL格式

        Returns:
            Tuple[bool, str]: (是否合法, 错误信息)
        """
        try:
            dsl_data = json.loads(dsl)

            # 检查是否有steps字段
            if 'steps' not in dsl_data:
                return False, "DSL必须包含steps字段"

            steps = dsl_data['steps']
            if not isinstance(steps, list):
                return False, "steps必须是数组"

            # 检查每个step
            for i, step in enumerate(steps):
                if 'command' not in step and 'handler' not in step:
                    return False, f"步骤{i+1}必须包含command或handler字段"

            return True, ""
        except json.JSONDecodeError as e:
            return False, f"DSL格式错误: {e}"

    def publish_skill(
        self,
        skill_id: int,
        user_id: int = None,
        is_admin: bool = False,
    ) -> int:
        """发布 Skill 到 diagnosis_capabilities"""
        skill = self._get_skill(skill_id)
        if not skill:
            raise ValueError(f"Skill {skill_id} not found")
        self._authorize_skill(skill, user_id, is_admin)

        # 1. 检查状态
        if skill['status'] not in ['validated', 'testing']:
            raise ValueError(f"Skill status must be 'validated' or 'testing', got '{skill['status']}'")

        # 2-3. 在同一事务中创建能力并持久化发布映射
        with self._transaction() as connection:
            capability_id = self._insert_capability(connection, skill)
            connection.execute(
                """UPDATE skill_registry
                   SET status = 'published', capability_id = ?,
                       evidence_expectations_json = ?, published_at = CURRENT_TIMESTAMP,
                       updated_at = CURRENT_TIMESTAMP
                   WHERE id = ?""",
                (
                    capability_id,
                    self._evidence_expectations_json(skill),
                    skill_id,
                ),
            )

        # 4. 记录审计日志
        self._log_audit("publish_skill", skill_id, {"capability_id": capability_id}, user_id)

        return capability_id

    def get_skill(self, skill_id: int) -> Optional[Dict[str, Any]]:
        """获取单个 Skill"""
        return self._get_skill(skill_id)

    def list_skills(self, status: str = None, category: str = None, source: str = None) -> List[Dict[str, Any]]:
        """列出 Skills"""
        query = "SELECT * FROM skill_registry WHERE 1=1"
        params = []

        if status:
            query += " AND status = ?"
            params.append(status)
        if category:
            query += " AND category = ?"
            params.append(category)
        if source:
            query += " AND source = ?"
            params.append(source)

        query += " ORDER BY category, level, name"
        return self.db.fetch_all(query, tuple(params))

    def update_skill(
        self,
        skill_id: int,
        updates: Dict[str, Any],
        user_id: int = None,
        is_admin: bool = False,
    ) -> bool:
        """更新 Skill"""
        skill = self._get_skill(skill_id)
        if not skill:
            raise ValueError(f"Skill {skill_id} not found")
        self._authorize_skill(skill, user_id, is_admin)

        # 只允许更新草稿状态的Skill
        if skill['status'] not in ['draft', 'validated']:
            raise ValueError(f"Cannot update skill with status '{skill['status']}'")

        allowed_fields = ['description', 'category', 'level', 'risk_level', 'estimated_duration',
                         'dsl', 'parameters_schema', 'llm_prompt', 'arthas_command', 'handler',
                         'handler_key', 'evidence_expectations']
        filtered_updates = {k: v for k, v in updates.items() if k in allowed_fields}
        if 'evidence_expectations' in filtered_updates:
            filtered_updates['evidence_expectations_json'] = self._evidence_expectations_json(
                {'evidence_expectations': filtered_updates.pop('evidence_expectations')}
            )

        if not filtered_updates:
            return False

        set_clause = ', '.join([f"{k} = ?" for k in filtered_updates.keys()])
        query = f"UPDATE skill_registry SET {set_clause}, updated_at = CURRENT_TIMESTAMP WHERE id = ?"
        params = list(filtered_updates.values()) + [skill_id]

        self.db.execute(query, tuple(params))
        return True

    def delete_skill(
        self,
        skill_id: int,
        user_id: int = None,
        is_admin: bool = False,
    ) -> bool:
        """删除 Skill"""
        skill = self._get_skill(skill_id)
        if not skill:
            raise ValueError(f"Skill {skill_id} not found")
        self._authorize_skill(skill, user_id, is_admin)

        # 内置Skill不允许删除
        if skill['source'] == 'builtin':
            raise ValueError("Cannot delete builtin skill")

        if skill['status'] in {'published', 'archived'} or skill.get('capability_id'):
            raise ValueError("Published or archived Skill cannot be deleted")

        self.db.execute("DELETE FROM skill_registry WHERE id = ?", (skill_id,))
        if skill.get("package_path"):
            package_dir = self.skill_root / Path(skill["package_path"])
            if package_dir.exists():
                shutil.rmtree(self.resolve_package_directory(skill))
        return True

    @staticmethod
    def _authorize_skill(skill: Dict[str, Any], user_id: int, is_admin: bool) -> None:
        if user_id is None or is_admin:
            return
        if skill.get("source") == "builtin" or skill.get("created_by") != user_id:
            raise PermissionError("Skill management access denied")

    def _validate_skill(self, skill_data: Dict[str, Any]) -> Dict[str, Any]:
        """校验 Skill 格式"""
        required_fields = ["name", "version", "category", "level"]
        for field in required_fields:
            if field not in skill_data:
                raise ValueError(f"Missing required field: {field}")

        # 校验 category
        valid_categories = ["quick", "tool", "scenario", "ai"]
        if skill_data["category"] not in valid_categories:
            raise ValueError(f"Invalid category: {skill_data['category']}")

        # 校验 level
        if skill_data["level"] not in [1, 2, 3, 4]:
            raise ValueError(f"Invalid level: {skill_data['level']}")

        return skill_data

    def _validate_parameters_schema(self, skill: Dict[str, Any]) -> Tuple[bool, str]:
        """校验参数 Schema

        Returns:
            Tuple[bool, str]: (是否合法, 错误信息)
        """
        if not skill.get('parameters_schema'):
            return True, ""

        try:
            schema = json.loads(skill['parameters_schema'])

            # 校验 JSON Schema 格式
            if not isinstance(schema, (dict, list)):
                return False, "参数Schema必须是JSON对象或数组"

            # 空JSON对象是合法的
            if isinstance(schema, dict) and len(schema) == 0:
                return True, ""

            # 如果是对象且非空，检查是否有properties
            if isinstance(schema, dict) and len(schema) > 0:
                if 'properties' not in schema:
                    return False, "非空参数Schema对象必须包含properties字段"

            return True, ""
        except json.JSONDecodeError as e:
            return False, f"参数Schema格式错误: {e}"

    def _validate_command_whitelist(self, skill: Dict[str, Any]) -> Tuple[bool, str]:
        """校验命令白名单

        Returns:
            Tuple[bool, str]: (是否合法, 错误信息)
        """
        if not skill.get('arthas_command'):
            return True, ""

        # 提取命令名（第一个单词）
        command = skill['arthas_command'].split()[0]

        # 检查禁止的命令
        if command in self.FORBIDDEN_COMMANDS:
            return False, f"禁止的命令: {command}"

        # 检查低风险命令
        if command in self.ALLOWED_COMMANDS_LOW_RISK:
            return True, ""

        # 检查中风险命令
        if command in self.ALLOWED_COMMANDS_MEDIUM_RISK:
            # 中风险命令需要确认
            return True, f"中风险命令: {command}，需要二次确认"

        # 不在白名单中的命令
        return False, f"命令不在白名单中: {command}"

    def _store_skill(self, skill_data: Dict[str, Any], created_by: int = None) -> int:
        """存储 Skill"""
        return self.db.insert('skill_registry', {
            'name': skill_data['name'],
            'version': skill_data['version'],
            'description': skill_data.get('description', ''),
            'category': skill_data['category'],
            'level': skill_data['level'],
            'risk_level': skill_data.get('risk_level', 'low'),
            'estimated_duration': skill_data.get('estimated_duration', 10),
            'source': skill_data.get('source', 'custom'),
            'status': 'draft',
            'dsl': skill_data.get('dsl'),
            'parameters_schema': skill_data.get('parameters_schema', '{}'),
            'llm_prompt': skill_data.get('llm_prompt'),
            'arthas_command': skill_data.get('arthas_command'),
            'handler': skill_data.get('handler'),
            'handler_key': skill_data.get('handler_key') or skill_data.get('handler'),
            'evidence_expectations_json': self._evidence_expectations_json(skill_data),
            'package_path': skill_data.get('package_path'),
            'entrypoint_path': skill_data.get('entrypoint_path'),
            'package_manifest_json': skill_data.get('package_manifest_json'),
            'package_digest': skill_data.get('package_digest'),
            'created_by': created_by,
            'marketplace_id': skill_data.get('marketplace_id'),
        })

    def _get_skill(self, skill_id: int) -> Optional[Dict[str, Any]]:
        """获取 Skill"""
        return self.db.fetch_one("SELECT * FROM skill_registry WHERE id = ?", (skill_id,))

    def _update_skill_status(self, skill_id: int, status: str):
        """更新 Skill 状态"""
        self.db.execute(
            "UPDATE skill_registry SET status = ?, updated_at = CURRENT_TIMESTAMP WHERE id = ?",
            (status, skill_id)
        )

    def _create_capability(self, skill: Dict[str, Any]) -> int:
        """创建 diagnosis_capability"""
        return self.db.insert('diagnosis_capabilities', self._capability_payload(skill))

    def _capability_payload(self, skill: Dict[str, Any]) -> Dict[str, Any]:
        return {
            'name': skill['name'],
            'category': skill['category'],
            'level': skill.get('level', 1),
            'description': skill.get('description', ''),
            'arthas_command': skill.get('arthas_command'),
            'parameters_schema': skill.get('parameters_schema', '{}'),
            'risk_level': skill.get('risk_level', 'low'),
            'estimated_duration': skill.get('estimated_duration', 10),
            'handler': skill.get('handler'),
            'handler_key': skill.get('handler_key') or skill.get('handler'),
            'steps_json': skill.get('dsl'),
            'evidence_expectations_json': self._evidence_expectations_json(skill),
            'visibility': 'public',
            'created_by': skill.get('created_by'),
        }

    def _insert_capability(self, connection: Any, skill: Dict[str, Any]) -> int:
        payload = self._capability_payload(skill)
        columns = ', '.join(payload.keys())
        placeholders = ', '.join('?' for _ in payload)
        cursor = connection.execute(
            f'INSERT INTO diagnosis_capabilities ({columns}) VALUES ({placeholders})',
            tuple(payload.values()),
        )
        return int(cursor.lastrowid or 0)

    @contextmanager
    def _transaction(self):
        connection_factory = getattr(self.db, 'connection', None)
        if callable(connection_factory):
            with connection_factory() as connection:
                connection.execute('BEGIN IMMEDIATE')
                yield connection
            return

        connection = getattr(self.db, 'conn', None)
        if connection is None:
            raise RuntimeError('Skill Registry database does not support transactions')
        if getattr(connection, 'in_transaction', False):
            savepoint = 'skill_publish'
            try:
                connection.execute(f'SAVEPOINT {savepoint}')
                yield connection
                connection.execute(f'RELEASE SAVEPOINT {savepoint}')
            except Exception:
                connection.execute(f'ROLLBACK TO SAVEPOINT {savepoint}')
                connection.execute(f'RELEASE SAVEPOINT {savepoint}')
                raise
            return
        try:
            connection.execute('BEGIN IMMEDIATE')
            yield connection
            connection.commit()
        except Exception:
            connection.rollback()
            raise

    @staticmethod
    def _evidence_expectations_json(skill: Dict[str, Any]) -> str:
        value = skill.get('evidence_expectations')
        if value is None:
            value = skill.get('evidence_expectation')
        if value is None:
            raw = skill.get('evidence_expectations_json')
            if isinstance(raw, str) and raw.strip():
                try:
                    value = json.loads(raw)
                except json.JSONDecodeError:
                    value = None
        if isinstance(value, str):
            value = [value]
        if not isinstance(value, list) or not value:
            value = ['arthas_output']
        normalized = []
        for item in value:
            if isinstance(item, str) and item.strip() and item.strip() not in normalized:
                normalized.append(item.strip())
        return json.dumps(normalized or ['arthas_output'], ensure_ascii=False)

    def _log_audit(self, action: str, skill_id: int, details: Any, user_id: int = None):
        """记录审计日志"""
        from services.audit_service import AuditService
        AuditService.log_event(
            user_id=user_id or 0,
            action=action,
            resource_type="skill_registry",
            resource_id=str(skill_id),
            details=json.dumps(details) if isinstance(details, dict) else str(details)
        )

    def get_skill_stats(self) -> Dict[str, Any]:
        """获取Skill统计信息"""
        stats = {}

        # 总数
        stats['total'] = self.db.count('skill_registry')

        # 按来源统计
        stats['by_source'] = {}
        for source in ['builtin', 'custom', 'imported']:
            stats['by_source'][source] = self.db.count(
                'skill_registry', 'source = ?', (source,)
            )

        # 按状态统计
        stats['by_status'] = {}
        for status in ['draft', 'validated', 'testing', 'published', 'archived']:
            stats['by_status'][status] = self.db.count(
                'skill_registry', 'status = ?', (status,)
            )

        # 按分类统计
        stats['by_category'] = {}
        for category in ['quick', 'tool', 'scenario', 'ai']:
            stats['by_category'][category] = self.db.count(
                'skill_registry', 'category = ?', (category,)
            )

        return stats

    def archive_skill(
        self,
        skill_id: int,
        user_id: int = None,
        is_admin: bool = False,
    ) -> bool:
        """归档 Skill"""
        skill = self._get_skill(skill_id)
        if not skill:
            raise ValueError(f"Skill {skill_id} not found")
        self._authorize_skill(skill, user_id, is_admin)

        if skill['status'] != 'published':
            raise ValueError("只能归档已发布的Skill")

        self._update_skill_status(skill_id, "archived")
        if skill.get("capability_id"):
            self.db.execute(
                "UPDATE diagnosis_capabilities SET status = 'disabled', updated_at = CURRENT_TIMESTAMP WHERE id = ?",
                (skill["capability_id"],),
            )
        self._log_audit("archive_skill", skill_id, {}, user_id)
        return True

    def restore_skill(
        self,
        skill_id: int,
        user_id: int = None,
        is_admin: bool = False,
    ) -> bool:
        """恢复归档的 Skill"""
        skill = self._get_skill(skill_id)
        if not skill:
            raise ValueError(f"Skill {skill_id} not found")
        self._authorize_skill(skill, user_id, is_admin)

        if skill['status'] != 'archived':
            raise ValueError("只能恢复已归档的Skill")

        self._update_skill_status(skill_id, "published")
        if skill.get("capability_id"):
            self.db.execute(
                "UPDATE diagnosis_capabilities SET status = 'active', updated_at = CURRENT_TIMESTAMP WHERE id = ?",
                (skill["capability_id"],),
            )
        self._log_audit("restore_skill", skill_id, {}, user_id)
        return True

    def search_skills(self, keyword: str) -> List[Dict[str, Any]]:
        """搜索 Skills"""
        query = """
            SELECT * FROM skill_registry
            WHERE name LIKE ? OR description LIKE ?
            ORDER BY category, level, name
        """
        keyword_pattern = f"%{keyword}%"
        return self.db.fetch_all(query, (keyword_pattern, keyword_pattern))

    def get_skill_by_name_version(self, name: str, version: str) -> Optional[Dict[str, Any]]:
        """根据名称和版本获取 Skill"""
        return self.db.fetch_one(
            "SELECT * FROM skill_registry WHERE name = ? AND version = ?",
            (name, version)
        )


# 全局实例
_skill_registry: Optional[SkillRegistry] = None


def get_skill_registry() -> SkillRegistry:
    """获取 SkillRegistry 单例"""
    global _skill_registry
    if _skill_registry is None:
        _skill_registry = SkillRegistry()
    return _skill_registry
