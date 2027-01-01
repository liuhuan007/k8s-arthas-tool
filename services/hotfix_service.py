#!/usr/bin/env python3
"""热更新服务 — jad → 编辑/上传 → mc → redefine → 验证完整链路"""
import hashlib
import hmac
import logging
import os
import re
import shlex
import stat
import tempfile
import unicodedata
import uuid
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Optional, Tuple, Dict, Any

from backend.core.arthas_client import command_result

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class BoundClassArtifact:
    """Immutable bytes approved for one in-process governed execution."""

    artifact_id: str
    class_file_path: Path
    connection_id: str
    sha256: str
    content: bytes
    device: int
    inode: int


_bound_class_artifact: ContextVar[Optional[BoundClassArtifact]] = ContextVar(
    "hotfix_bound_class_artifact", default=None,
)


class HotfixService:
    """热更新服务 — 管理 jad/mc/redefine 完整生命周期"""

    MAX_ARTIFACT_BYTES = 16 * 1024 * 1024
    MAX_PATH_SEGMENT_BYTES = 255
    CLASS_MAGIC = b"\xca\xfe\xba\xbe"

    # redefine 8 项技术限制
    REDEFINE_LIMITATIONS = [
        {
            "id": "method_signature",
            "title": "方法签名修改",
            "description": "不能增减参数、修改返回值类型",
            "action": "redefine 前检查 class 字节码,拒绝不兼容变更"
        },
        {
            "id": "field_change",
            "title": "字段变更",
            "description": "不能增加、删除或修改字段",
            "action": "检查 class 字段列表,拒绝变更"
        },
        {
            "id": "parent_interface",
            "title": "父类/接口修改",
            "description": "不能修改父类或实现的接口",
            "action": "检查 class 继承关系,拒绝变更"
        },
        {
            "id": "annotation_change",
            "title": "注解修改",
            "description": "不能增加、删除或修改注解",
            "action": "检查 class 注解,拒绝变更"
        },
        {
            "id": "spring_bean",
            "title": "Spring Bean",
            "description": "redefine 不更新 Spring AOP 代理和依赖注入",
            "action": "提示'需重启 Pod 生效'"
        },
        {
            "id": "jdk_version",
            "title": "JDK 版本",
            "description": "JDK 8 支持较好,JDK 17+ 可能受限",
            "action": "连接建立时检测 JDK 版本,展示兼容性提示"
        },
        {
            "id": "custom_classloader",
            "title": "自定义类加载器",
            "description": "某些自定义类加载器可能不支持 redefine",
            "action": "提示'可能失败,请准备回滚方案'"
        },
        {
            "id": "static_init",
            "title": "静态初始化",
            "description": "不能重新执行静态初始化块",
            "action": "提示'静态代码不会重新执行'"
        }
    ]

    def __init__(self, output_base: str = "data/hotfix"):
        self.output_base = Path(output_base)
        self.output_base.mkdir(parents=True, exist_ok=True)

    @staticmethod
    def _contains_control_characters(value: str) -> bool:
        return any(unicodedata.category(char) == "Cc" for char in value)

    @classmethod
    def _validate_path_segment(cls, value: Any) -> bool:
        if not isinstance(value, str) or not value or value in {".", ".."}:
            return False
        # ".. " and ". " are distinct from ".." on POSIX but are normalised to
        # traversal by Windows and by some tooling. Reject by stripped value so
        # the rule does not depend on the host filesystem.
        if value.strip() in {".", ".."}:
            return False
        if any(char in value for char in ("/", "\\", ":")):
            return False
        if cls._contains_control_characters(value):
            return False
        try:
            if len(value.encode("utf-8")) > cls.MAX_PATH_SEGMENT_BYTES:
                return False
        except UnicodeEncodeError:
            return False
        return True

    @classmethod
    def _validate_connection_id(cls, connection_id: Any) -> bool:
        if not isinstance(connection_id, str) or not connection_id:
            return False
        return all(
            cls._validate_path_segment(segment)
            for segment in connection_id.split("/")
        )

    @classmethod
    def _validate_filename(cls, filename: Any, extensions: Tuple[str, ...]) -> bool:
        return (
            cls._validate_path_segment(filename)
            and ".." not in filename
            and filename.endswith(extensions)
        )

    @staticmethod
    def _is_reparse_point(file_stat) -> bool:
        attributes = getattr(file_stat, "st_file_attributes", 0)
        reparse_flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)
        return stat.S_ISLNK(file_stat.st_mode) or bool(attributes & reparse_flag)

    @staticmethod
    def _absolute_path(path) -> Path:
        return Path(os.path.abspath(os.fspath(path)))

    @staticmethod
    def _windows_path_key(path) -> str:
        text = os.fspath(path)
        if text.startswith("\\\\?\\UNC\\"):
            text = "\\\\" + text[8:]
        elif text.startswith("\\\\?\\"):
            text = text[4:]
        return os.path.normcase(os.path.normpath(text))

    def _open_windows_class_artifact(self, artifact: Path) -> int:
        """Open without following the final reparse point and verify resolution."""
        import ctypes
        import msvcrt
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        create_file = kernel32.CreateFileW
        create_file.argtypes = (
            wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
            wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE,
        )
        create_file.restype = wintypes.HANDLE
        get_final_path = kernel32.GetFinalPathNameByHandleW
        get_final_path.argtypes = (
            wintypes.HANDLE, wintypes.LPWSTR, wintypes.DWORD, wintypes.DWORD,
        )
        get_final_path.restype = wintypes.DWORD
        close_handle = kernel32.CloseHandle
        close_handle.argtypes = (wintypes.HANDLE,)
        close_handle.restype = wintypes.BOOL

        invalid_handle = ctypes.c_void_p(-1).value
        handle = create_file(
            os.fspath(artifact),
            0x80000000,  # GENERIC_READ
            0x00000001,  # FILE_SHARE_READ; do not share write or delete
            None,
            3,          # OPEN_EXISTING
            0x00200000,  # FILE_FLAG_OPEN_REPARSE_POINT
            None,
        )
        if handle == invalid_handle:
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            required = get_final_path(handle, None, 0, 0)
            if not required:
                raise ctypes.WinError(ctypes.get_last_error())
            buffer = ctypes.create_unicode_buffer(required + 1)
            written = get_final_path(
                handle, buffer, len(buffer), 0,  # VOLUME_NAME_DOS
            )
            if not written or written >= len(buffer):
                raise ctypes.WinError(ctypes.get_last_error())
            if self._windows_path_key(buffer.value) != self._windows_path_key(artifact):
                raise OSError("resolved artifact path does not match its managed path")
            descriptor = msvcrt.open_osfhandle(
                handle, os.O_RDONLY | getattr(os, "O_BINARY", 0),
            )
            handle = None
            return descriptor
        finally:
            if handle is not None:
                close_handle(handle)

    def _open_class_artifact(self, artifact: Path) -> int:
        """Open the validated object without a path-check/path-open race."""
        if os.name == "nt":
            return self._open_windows_class_artifact(artifact)

        root = self._absolute_path(self.output_base)
        try:
            relative = artifact.relative_to(root)
        except ValueError as exc:
            raise OSError("artifact is outside the managed root") from exc
        directory_flags = (
            os.O_RDONLY
            | getattr(os, "O_DIRECTORY", 0)
            | getattr(os, "O_NOFOLLOW", 0)
            | getattr(os, "O_CLOEXEC", 0)
        )
        directory_descriptor = os.open(root, directory_flags)
        try:
            for part in relative.parts[:-1]:
                next_descriptor = os.open(
                    part, directory_flags, dir_fd=directory_descriptor,
                )
                os.close(directory_descriptor)
                directory_descriptor = next_descriptor
            return os.open(
                relative.name,
                os.O_RDONLY
                | getattr(os, "O_NOFOLLOW", 0)
                | getattr(os, "O_CLOEXEC", 0),
                dir_fd=directory_descriptor,
            )
        finally:
            os.close(directory_descriptor)

    def _validate_no_reparse_components(self, root: Path, relative: Path) -> bool:
        current = root
        try:
            if self._is_reparse_point(root.lstat()):
                return False
            for part in relative.parts:
                current = current / part
                if self._is_reparse_point(current.lstat()):
                    return False
        except OSError:
            return False
        return True

    def validate_class_artifact(self, class_file_path, connection_id, timestamp=None):
        return self._validate_managed_file(class_file_path, connection_id, timestamp, ".class")

    def _validate_managed_file(self, class_file_path, connection_id, timestamp, extension):
        """Validate a regular file in this connection's artifact directory without following links."""
        if not self._validate_connection_id(connection_id):
            return None, "unsafe_artifact_path"
        if timestamp is not None and not self._validate_path_segment(timestamp):
            return None, "unsafe_artifact_path"
        if (
            not isinstance(class_file_path, str)
            or not class_file_path
            or "\\" in class_file_path
            or self._contains_control_characters(class_file_path)
            or any(part == ".." for part in class_file_path.split("/"))
        ):
            return None, "unsafe_artifact_path"

        try:
            candidate = Path(class_file_path)
            if candidate.drive and not candidate.is_absolute():
                return None, "unsafe_artifact_path"
            root = self._absolute_path(self.output_base)
            candidate = self._absolute_path(candidate)
            relative = candidate.relative_to(root)
        except (OSError, TypeError, ValueError):
            return None, "unsafe_artifact_path"

        connection_parts = tuple(connection_id.split("/"))
        if len(relative.parts) != len(connection_parts) + 2:
            return None, "unsafe_artifact_path"
        if relative.parts[:len(connection_parts)] != connection_parts:
            return None, "unsafe_artifact_path"
        artifact_timestamp = relative.parts[len(connection_parts)]
        if not self._validate_path_segment(artifact_timestamp):
            return None, "unsafe_artifact_path"
        if timestamp is not None and artifact_timestamp != timestamp:
            return None, "unsafe_artifact_path"
        if not self._validate_filename(relative.name, (extension,)):
            return None, "invalid_class_artifact"
        if not self._validate_no_reparse_components(root, relative):
            return None, "unsafe_artifact_path"

        try:
            file_stat = candidate.lstat()
            if not stat.S_ISREG(file_stat.st_mode):
                return None, "unsafe_artifact_path"
            if file_stat.st_size > self.MAX_ARTIFACT_BYTES:
                return None, "artifact_too_large"
            descriptor = self._open_class_artifact(candidate)
            try:
                opened_stat = os.fstat(descriptor)
                if (
                    not stat.S_ISREG(opened_stat.st_mode)
                    or self._is_reparse_point(opened_stat)
                    or opened_stat.st_size > self.MAX_ARTIFACT_BYTES
                ):
                    return None, "unsafe_artifact_path"
                if extension == ".class" and os.read(descriptor, len(self.CLASS_MAGIC)) != self.CLASS_MAGIC:
                    return None, "invalid_class_artifact"
            finally:
                os.close(descriptor)
        except OSError:
            return None, "unsafe_artifact_path"
        return candidate, None

    @contextmanager
    def bind_class_artifact(self, artifact: BoundClassArtifact):
        """Bind approved bytes to the current synchronous governance call."""
        if not isinstance(artifact, BoundClassArtifact):
            raise ValueError("a bound class artifact is required")
        token = _bound_class_artifact.set(artifact)
        try:
            yield
        finally:
            _bound_class_artifact.reset(token)

    def _snapshot_class_artifact(
        self, artifact: Path,
    ) -> Tuple[Optional[BoundClassArtifact], Optional[str]]:
        root = self._absolute_path(self.output_base)
        try:
            relative = artifact.relative_to(root)
        except ValueError:
            return None, "unsafe_artifact_path"
        if not self._validate_no_reparse_components(root, relative):
            return None, "unsafe_artifact_path"

        descriptor = None
        try:
            descriptor = self._open_class_artifact(artifact)
            opened_stat = os.fstat(descriptor)
            if (
                not stat.S_ISREG(opened_stat.st_mode)
                or self._is_reparse_point(opened_stat)
                or opened_stat.st_size > self.MAX_ARTIFACT_BYTES
            ):
                return None, "unsafe_artifact_path"
            with os.fdopen(descriptor, "rb") as stream:
                descriptor = None
                content = stream.read(self.MAX_ARTIFACT_BYTES + 1)
                final_stat = os.fstat(stream.fileno())
            if len(content) > self.MAX_ARTIFACT_BYTES:
                return None, "artifact_too_large"
            if not content.startswith(self.CLASS_MAGIC):
                return None, "invalid_class_artifact"
        except OSError:
            return None, "unsafe_artifact_path"
        finally:
            if descriptor is not None:
                os.close(descriptor)

        # Compare descriptor identities, never a later path lookup.
        if (
            final_stat.st_dev != opened_stat.st_dev
            or final_stat.st_ino != opened_stat.st_ino
            or final_stat.st_size != len(content)
        ):
            return None, "hotfix_artifact_mismatch"
        return BoundClassArtifact(
            artifact_id=relative.as_posix(),
            class_file_path=artifact,
            connection_id="",
            sha256=hashlib.sha256(content).hexdigest(),
            content=content,
            device=opened_stat.st_dev,
            inode=opened_stat.st_ino,
        ), None

    def prepare_class_artifact(
        self,
        class_file_path: str,
        connection_id: str,
        artifact_id: Optional[str] = None,
        artifact_sha256: Optional[str] = None,
    ) -> Tuple[Optional[BoundClassArtifact], Optional[str]]:
        """Validate a managed class and lock its exact approved bytes."""
        managed_path, reason_code = self.validate_class_artifact(
            class_file_path, connection_id,
        )
        if managed_path is None:
            return None, reason_code
        try:
            root = self._absolute_path(self.output_base)
            expected_id = managed_path.relative_to(root).as_posix()
        except (OSError, TypeError, ValueError):
            return None, "unsafe_artifact_path"
        if artifact_id is not None and artifact_id != expected_id:
            return None, "hotfix_artifact_mismatch"

        snapshot, reason_code = self._snapshot_class_artifact(managed_path)
        if snapshot is None:
            return None, reason_code
        if artifact_sha256 is not None and not hmac.compare_digest(
            artifact_sha256, snapshot.sha256,
        ):
            return None, "hotfix_artifact_mismatch"
        return BoundClassArtifact(
            artifact_id=snapshot.artifact_id,
            class_file_path=snapshot.class_file_path,
            connection_id=connection_id,
            sha256=snapshot.sha256,
            content=snapshot.content,
            device=snapshot.device,
            inode=snapshot.inode,
        ), None

    def _consume_class_artifact(
        self, class_file_path: str, connection_id: str,
    ) -> Tuple[Optional[BoundClassArtifact], Optional[str]]:
        bound = _bound_class_artifact.get()
        if bound is None:
            _, reason_code = self.validate_class_artifact(
                class_file_path, connection_id,
            )
            if reason_code is not None:
                return None, reason_code
            return None, "hotfix_artifact_unbound"
        try:
            requested_path = self._absolute_path(class_file_path)
        except (OSError, TypeError, ValueError):
            return None, "hotfix_artifact_mismatch"
        try:
            requested_id = requested_path.relative_to(
                self._absolute_path(self.output_base),
            ).as_posix()
        except ValueError:
            return None, "hotfix_artifact_mismatch"
        if (
            bound.connection_id != connection_id
            or bound.class_file_path != requested_path
            or bound.artifact_id != requested_id
        ):
            return None, "hotfix_artifact_mismatch"

        # The request identity is checked above, but execution consumes only the
        # immutable snapshot captured before governance. Reopening this path
        # would reintroduce a local replacement race and is not evidence that
        # the approved bytes are still present.
        return bound, None

    def _ensure_safe_artifact_dir(
        self, connection_id: str, timestamp: str,
    ) -> Tuple[Optional[Path], Optional[str]]:
        if not self._validate_connection_id(connection_id):
            return None, "unsafe_artifact_path"
        if not self._validate_path_segment(timestamp):
            return None, "unsafe_artifact_path"
        try:
            root = self._absolute_path(self.output_base)
            root.mkdir(parents=True, exist_ok=True)
            current = root
            if self._is_reparse_point(current.lstat()):
                return None, "unsafe_artifact_path"
            for segment in (*connection_id.split("/"), timestamp):
                current = current / segment
                try:
                    directory_stat = current.lstat()
                except FileNotFoundError:
                    current.mkdir()
                    directory_stat = current.lstat()
                if not stat.S_ISDIR(directory_stat.st_mode) or self._is_reparse_point(directory_stat):
                    return None, "unsafe_artifact_path"
            return current, None
        except OSError:
            return None, "unsafe_artifact_path"

    def _get_artifact_dir(self, connection_id: str, timestamp: Optional[str] = None) -> Path:
        """获取产物目录: data/hotfix/{connection_id}/{timestamp}/"""
        if not timestamp:
            timestamp = datetime.now().strftime('%Y%m%d%H%M%S')
        artifact_dir = self.output_base / connection_id / timestamp
        artifact_dir.mkdir(parents=True, exist_ok=True)
        return artifact_dir

    def _calculate_sha256(self, file_path: Path) -> str:
        """计算文件 SHA256"""
        sha256 = hashlib.sha256()
        with open(file_path, 'rb') as f:
            for chunk in iter(lambda: f.read(8192), b''):
                sha256.update(chunk)
        return sha256.hexdigest()

    # ── jad: 查看源码 ───────────────────────────────────────────────────────

    def execute_jad(
        self,
        connection,
        class_name: str,
        connection_id: str,
        user_id: int
    ) -> Dict[str, Any]:
        """一键查看目标类源码

        Args:
            connection: ArthasConnection 实例
            class_name: 完整类名 (如 com.example.UserService)
            connection_id: 连接 ID
            user_id: 用户 ID

        Returns:
            {
                "ok": bool,
                "source_code": str,
                "artifact_path": str,
                "timestamp": str,
                "error": str (可选)
            }
        """
        if not isinstance(class_name, str) or not re.fullmatch(r"[A-Za-z_$][\w$]*(?:\.[A-Za-z_$][\w$]*)*", class_name):
            return {"ok": False, "error": "请输入单个完整 Java 类名"}
        try:
            result = command_result(connection.http_client.exec_once(f"jad --source-only {class_name}"))
            if result.get('state') != "SUCCEEDED":
                return {"ok": False, "error": result.get("message") or "反编译失败"}
            body = result.get('body', {})
            rows = body.get('results', []) if isinstance(body, dict) else []
            sources = [item.get("source") or item.get("java_class") or item.get("sourceCode")
                       for item in rows if isinstance(item, dict)]
            sources = [text for text in sources if isinstance(text, str) and text.strip()]
            if isinstance(body, str) and body.strip():
                sources = [body]
            if len(sources) != 1:
                return {"ok": False, "error": "未获得唯一源码，请检查类名和类加载器"}
            stored = self.upload_file(connection_id, sources[0].encode("utf-8"),
                                      class_name.split(".")[-1] + ".java", user_id)
            if stored["ok"]:
                stored.update(source_code=sources[0], class_name=class_name)
            return stored
        except Exception:
            log.exception("Hotfix jad failed")
            return {"ok": False, "error": "反编译失败，请核对连接和类名"}

    # ── upload: 上传文件 ────────────────────────────────────────────────────

    @staticmethod
    def _revision_id():
        return datetime.now().strftime('%Y%m%d%H%M%S%f') + "-" + uuid.uuid4().hex[:8]

    def upload_file(
        self,
        connection_id: str,
        file_content: bytes,
        filename: str,
        user_id: int
    ) -> Dict[str, Any]:
        """上传 .java 或 .class 文件到受控目录

        Args:
            connection_id: 连接 ID
            file_content: 文件内容
            filename: 文件名 (必须为 .java 或 .class)
            user_id: 用户 ID

        Returns:
            {
                "ok": bool,
                "file_path": str,
                "file_type": str,
                "sha256": str,
                "timestamp": str,
                "error": str (可选)
            }
        """
        if not self._validate_filename(filename, (".java", ".class")):
            return {
                "ok": False,
                "reason_code": "invalid_filename",
                "error": "A safe .java or .class basename is required",
            }
        if not isinstance(file_content, bytes):
            return {
                "ok": False,
                "reason_code": "invalid_file_content",
                "error": "File content must be bytes",
            }
        if len(file_content) > self.MAX_ARTIFACT_BYTES:
            return {
                "ok": False,
                "reason_code": "artifact_too_large",
                "error": "Artifact exceeds the 16 MiB limit",
            }
        if filename.endswith(".class") and not file_content.startswith(self.CLASS_MAGIC):
            return {
                "ok": False,
                "reason_code": "invalid_class_artifact",
                "error": "Class artifact has an invalid magic header",
            }

        timestamp = self._revision_id()
        artifact_dir, reason_code = self._ensure_safe_artifact_dir(connection_id, timestamp)
        if artifact_dir is None:
            return {
                "ok": False,
                "reason_code": reason_code,
                "error": "Unsafe artifact directory",
            }
        file_path = artifact_dir / filename

        try:
            if os.path.lexists(file_path):
                target_stat = file_path.lstat()
                if not stat.S_ISREG(target_stat.st_mode) or self._is_reparse_point(target_stat):
                    return {
                        "ok": False,
                        "reason_code": "unsafe_artifact_path",
                        "error": "Artifact target is not a safe regular file",
                    }

            descriptor, temporary_name = tempfile.mkstemp(prefix=".hotfix-upload-", dir=artifact_dir)
            try:
                with os.fdopen(descriptor, "wb") as stream:
                    stream.write(file_content)
                os.replace(temporary_name, file_path)
            finally:
                if os.path.exists(temporary_name):
                    os.unlink(temporary_name)

            sha256 = self._calculate_sha256(file_path)
            file_type = 'java' if filename.endswith('.java') else 'class'
            file_size = len(file_content)

            log.info("upload success: %s -> %s (sha256: %s)", filename, file_path, sha256[:16])
            return {
                "ok": True,
                "file_name": filename,  # ✅ 前端需要
                "file_size": file_size,  # ✅ 前端需要
                "file_path": file_path.as_posix(),
                "artifact_path": file_path.as_posix(),  # ✅ 前端需要
                "file_type": file_type,
                "sha256": sha256,
                "timestamp": timestamp
            }

        except Exception as e:
            log.error("upload exception: %s - %s", filename, str(e))
            return {
                "ok": False,
                "reason_code": "artifact_write_failed",
                "error": "Unable to store the managed artifact",
                "timestamp": timestamp
            }

    # ── save-edit: 保存在线编辑内容 ─────────────────────────────────────────

    def save_edit_content(
        self,
        connection,
        file_path: str,
        content: str,
        connection_id: str,
        user_id: int
    ) -> Dict[str, Any]:
        """保存在线编辑的 Java 源码到文件

        Args:
            connection: ArthasConnection 实例
            file_path: 目标文件路径
            content: Java 源码内容
            connection_id: 连接 ID
            user_id: 用户 ID

        Returns:
            {
                "ok": bool,
                "file_path": str,
                "file_size": int,
                "sha256": str,
                "error": str (可选)
            }
        """
        path, reason = self._validate_managed_file(file_path, connection_id, None, ".java")
        if not path or not isinstance(content, str) or not content.strip():
            return {"ok": False, "reason_code": reason or "empty_source", "error": "请重新选择当前连接的 Java 源码"}
        # Preserve the original and bind subsequent compilation to the newly saved revision.
        return self.upload_file(connection_id, content.encode("utf-8"), path.name, user_id)

    # ── compile: mc 编译 ────────────────────────────────────────────────────

    def execute_mc(
        self,
        connection,
        java_file_path: str,
        connection_id: str,
        user_id: int,
        *,
        source_sha256: Optional[str] = None,
        expected_class_name: Optional[str] = None,
    ) -> Dict[str, Any]:
        """对 .java 执行 Arthas mc 编译

        Args:
            connection: ArthasConnection 实例
            java_file_path: .java 文件路径
            connection_id: 连接 ID
            user_id: 用户 ID

        Returns:
            {
                "ok": bool,
                "class_file_path": str,
                "output": str,
                "timestamp": str,
                "error": str (可选)
            }
        """
        source, reason = self._validate_managed_file(java_file_path, connection_id, None, ".java")
        if not source or not re.fullmatch(r"[A-Za-z_][A-Za-z_0-9]*", source.stem):
            return {"ok": False, "error": "请选择当前连接的顶层 Java 源文件", "reason_code": reason or "invalid_source"}
        try:
            with os.fdopen(self._open_class_artifact(source), "rb") as stream:
                content = stream.read(self.MAX_ARTIFACT_BYTES + 1)
            if not content or len(content) > self.MAX_ARTIFACT_BYTES:
                raise ValueError("源码为空或超过大小限制")
            digest = hashlib.sha256(content).hexdigest()
            if source_sha256 is None or source_sha256 != digest:
                raise ValueError("源码版本摘要缺失或已变化，请重新查看或保存源码")
            text = content.decode("utf-8-sig")
            package = re.match(r"(?:\s|//[^\n]*(?:\n|$)|/\*.*?\*/)*package\s+([A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*)\s*;",
                               text, re.S)
            name = (package[1] + "." if package else "") + source.stem
            if expected_class_name is not None and name != expected_class_name:
                raise ValueError("源码包名或文件名与所选类不一致，请重新选择目标类")
            identity = connection.profiler_identity()
            if not identity or not connection.matches_profiler_identity(identity):
                raise ValueError("JVM 身份未确认，请重新连接 Arthas")
            client = connection.http_client
            loader = self.unique_loader(client, name)
            compiled = self._receive_class(connection, client, identity, name, loader, source.name, content)
            from services.hotfix_structure import inspect_class

            if inspect_class(compiled).name != name.replace(".", "/"):
                raise ValueError("编译产物内部类名与所选类不一致，未保存候选")
            if (connection.http_client is not client or self.unique_loader(client, name) != loader
                    or not connection.matches_profiler_identity(identity)):
                raise ValueError("编译期间类加载器或 JVM 已变化，未保存候选")
            stored = self.upload_file(connection_id, compiled, source.stem + ".class", user_id)
            if stored["ok"]:
                stored.update(class_file=stored["file_path"], class_file_path=stored["file_path"],
                              class_name=name, class_loader=loader, java_file_path=java_file_path,
                              source_sha256=digest, output=f"已编译 {name}，尚未执行热更新")
            return stored
        except ValueError as exc:
            return {"ok": False, "error": str(exc)}
        except Exception:
            log.exception("Hotfix compile failed")
            return {"ok": False, "error": "编译中断，请检查 JVM 连接和文件传输权限"}

    @staticmethod
    def unique_loader(client, name):
        if not re.fullmatch(r"[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*", name):
            raise ValueError("仅支持单个顶层业务类")
        result = command_result(client.exec_once(f"sc -d {name}", timeout_ms=10000))
        if result.get('state') != "SUCCEEDED":
            raise ValueError("目标类查询失败，请检查当前连接")
        body = result.get("body")
        rows = body.get("results") if isinstance(body, dict) else None
        if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
            raise ValueError("目标类查询结果不完整")
        counts = [row.get("rowCount") for row in rows if row.get("type") == "row_affect"]
        if counts and (len(counts) != 1 or type(counts[0]) is not int or counts[0] != 1):
            raise ValueError("目标类匹配数量异常，请核对类加载器")
        classes = [row.get("classInfo") for row in rows if row.get("type") == "sc" or "classInfo" in row]
        if any(not isinstance(info, dict) for info in classes):
            raise ValueError("目标类详情缺失")
        if len(classes) != 1 or (classes[0].get("name") or classes[0].get("className")) != name:
            raise ValueError("未找到唯一已加载的目标类，请核对包名、文件名和类加载器")
        loader = classes[0].get("classLoaderHash")
        if not isinstance(loader, str) or not re.fullmatch("[0-9a-fA-F]{1,8}", loader):
            raise ValueError("无法确认目标类加载器")
        return loader

    def backup_class(self, connection, identity, name):
        from services.hotfix_structure import inspect_class

        client = connection.http_client
        if not connection.matches_profiler_identity(identity):
            raise ValueError("备份前目标 JVM 已变化")
        loader = self.unique_loader(client, name)
        data = self._receive_class(connection, client, identity, name, loader)
        if inspect_class(data).name != name.replace(".", "/"):
            raise ValueError("导出的类名不匹配，未保存备份")
        if self.unique_loader(client, name) != loader or not connection.matches_profiler_identity(identity):
            raise ValueError("导出期间类加载器或 JVM 已变化")
        return data, loader

    def _receive_class(self, connection, client, identity, name, loader, filename=None, content=None):
        """Compile source or export a loaded class, receiving exactly one verified file."""
        executor = connection.executor
        target = connection.target
        pod = target.namespace, target.pod_name, target.container
        compiling = content is not None
        remote = ("/tmp/arthas-mc-" if compiling else "/tmp/arthas-backup-") + uuid.uuid4().hex
        filename = filename or name.split(".")[-1] + ".class"
        java = remote + "/" + filename
        expected = remote + "/" + name.replace(".", "/") + ".class"

        def check_target():
            if connection.http_client is not client or not connection.matches_profiler_identity(identity):
                raise ValueError("目标 JVM 已变化，已取消本次结果")

        def remote_hash(path):
            rc, output, _ = executor.exec_pod(*pod, f"sha256sum < {path}")
            digest = output.split()[0] if output.strip() else ""
            if rc or not re.fullmatch("[0-9a-f]{64}", digest):
                raise ValueError("无法校验传输，请检查容器中的 sha256sum")
            return digest

        check_target()
        if executor.exec_pod(*pod, f"mkdir -m 700 {remote}")[0]:
            raise ValueError("无法创建独立的临时目录")
        try:
            with tempfile.TemporaryDirectory(dir=self.output_base) as directory:
                local = Path(directory) / filename
                if compiling:
                    local.write_bytes(content)
                    upload = os.path.relpath(local) if os.name == "nt" else str(local)
                    if executor.cp_to_pod(*pod, upload, java)[0]:
                        raise ValueError("源码传输失败，请检查 Pod 的 tar 支持和访问权限")
                    if remote_hash(java) != hashlib.sha256(content).hexdigest():
                        raise ValueError("源码传输校验失败，已停止编译")
                    command = f"mc -c {loader} -d {remote} {java}"
                else:
                    command = f"dump -c {loader} -d {remote} -l 1 {name}"
                check_target()
                result = command_result(client.exec_once(command, timeout_ms=60000))
                if result.get('state') != "SUCCEEDED":
                    raise ValueError(str(result.get("message") or "类文件生成失败")[:1200])
                check_target()
                rc, paths, _ = executor.exec_pod(*pod, f"find {remote} -type f -name '*.class'")
                if not compiling and not rc and len(paths.splitlines()) == 1:
                    # Some Arthas versions add a loader-specific directory under -d.
                    found = paths.splitlines()[0]
                    suffix = "/" + name.replace(".", "/") + ".class"
                    prefix = found.removesuffix(suffix)
                    if (found.endswith(suffix) and prefix.startswith(remote + "/")
                            and re.fullmatch(r"[\w$.-]+", prefix[len(remote) + 1:])
                            and prefix.split("/")[-1] not in (".", "..")):
                        expected = found
                if rc or paths.splitlines() != [expected]:
                    raise ValueError("未生成唯一匹配的主类文件。涉及内部类或多个类时请改用正式发布")
                rc, size, _ = executor.exec_pod(*pod, f"wc -c < {shlex.quote(expected)}")
                if rc or not size.strip().isdigit() or not 4 < int(size) <= self.MAX_ARTIFACT_BYTES:
                    raise ValueError("无法确认类文件大小")
                digest = remote_hash(shlex.quote(expected))
                output = local.with_suffix(".class")
                if executor.cp_from_pod(*pod, expected, str(output))[0] or output.stat().st_size != int(size):
                    raise ValueError("类文件回传不完整")
                compiled = output.read_bytes()
                if hashlib.sha256(compiled).hexdigest() != digest:
                    raise ValueError("类文件回传校验失败，未保存")
                check_target()
                return compiled
        finally:
            # Only the randomly named workspace created above belongs to this request.
            try:
                if connection.matches_profiler_identity(identity):
                    if executor.exec_pod(*pod, f"rm -rf -- {remote}", timeout=10)[0]:
                        log.warning("Temporary compilation directory not removed: %s", remote)
            except Exception:
                log.warning("Could not verify temporary compilation cleanup", exc_info=True)

    def _execute_reviewed_class(self, connection, artifact, identity, loader, class_name, authorization_check):
        """Write only the approved snapshot to a uniquely scoped, pinned JVM."""
        from services.hotfix_structure import inspect_class

        if (not re.fullmatch(r"[0-9a-fA-F]{1,8}", loader or "")
                or inspect_class(artifact.content).name != class_name.replace(".", "/")):
            raise ValueError("已审核类名或加载器不匹配")
        client = connection.http_client
        executor, target = connection.executor, connection.target
        pod = target.namespace, target.pod_name, target.container
        remote = "/tmp/arthas-redefine-" + uuid.uuid4().hex
        remote_file = remote + "/candidate.class"
        created = False
        with connection.pinned_sampling_transport(client, identity):
            def check_target():
                if (not authorization_check() or connection.http_client is not client
                        or not connection.matches_profiler_identity(identity)
                        or self.unique_loader(client, class_name) != loader):
                    raise ValueError("JVM 或类加载器已变化，取消热更新")

            try:
                check_target()
                if executor.exec_pod(*pod, f"mkdir -m 700 {remote}")[0]:
                    raise ValueError("无法创建热更新临时目录")
                created = True
                with tempfile.TemporaryDirectory(dir=self.output_base) as directory:
                    local = Path(directory) / "candidate.class"
                    local.write_bytes(artifact.content)
                    upload = os.path.relpath(local) if os.name == "nt" else str(local)
                    if executor.cp_to_pod(*pod, upload, remote_file)[0]:
                        raise ValueError("候选字节码上传失败")
                rc, output, _ = executor.exec_pod(*pod, f"sha256sum < {remote_file}")
                if rc or not output.strip() or output.split()[0] != artifact.sha256:
                    raise ValueError("目标文件摘要不匹配，取消热更新")
                check_target()
                result = command_result(client.exec_once(
                    f"redefine -c {loader} {remote_file}", timeout_ms=30000))
                rows = (result.get("body") or {}).get("results", [])
                # A transport SUCCEEDED envelope alone does not establish JVM success.
                statuses = [row.get("statusCode") for row in rows
                            if isinstance(row, dict) and row.get("type") == "status"]
                affected = [row for row in rows if isinstance(row, dict) and row.get("type") == "redefine"]
                if (result.get("state") != "SUCCEEDED" or not statuses
                        or any(code not in (0, "0") or isinstance(code, bool) for code in statuses)
                        or len(affected) != 1 or type(affected[0].get("redefinitionCount")) is not int
                        or affected[0]["redefinitionCount"] != 1 or affected[0].get("redefinedClasses") != [class_name]):
                    raise ValueError(str(result.get("message") or "Arthas 未确认 redefine 成功")[:1200])
                if not connection.matches_profiler_identity(identity):
                    raise ValueError("执行后 JVM 身份无法确认，请勿重复执行")
                return {"ok": True, "sha256": artifact.sha256,
                        "output": "Arthas redefine 成功；请复测同一业务请求，确认代码实际行为"}
            finally:
                if created and connection.matches_profiler_identity(identity):
                    try:
                        executor.exec_pod(*pod, f"rm -rf {remote}")
                    except Exception:
                        log.warning("清理热修复临时目录失败", exc_info=True)

    # ── redefine: 热更新 ────────────────────────────────────────────────────

    def execute_redefine(
        self,
        connection,
        class_file_path: str,
        connection_id: str,
        user_id: int,
        *, identity=None, loader=None, class_name=None, authorization_check=None
    ) -> Dict[str, Any]:
        """对 .class 执行 Arthas redefine

        Args:
            connection: ArthasConnection 实例
            class_file_path: .class 文件路径
            connection_id: 连接 ID
            user_id: 用户 ID

        Returns:
            {
                "ok": bool,
                "output": str,
                "sha256": str,
                "timestamp": str,
                "error": str (可选)
            }
        """
        timestamp = datetime.now().strftime('%Y%m%d%H%M%S')
        artifact, reason_code = self._consume_class_artifact(
            class_file_path, connection_id,
        )
        if artifact is None:
            return {
                "ok": False,
                "reason_code": reason_code,
                "error": "Class artifact is not a safe managed file",
                "timestamp": timestamp,
            }

        if identity is not None:
            try:
                return self._execute_reviewed_class(connection, artifact, identity, loader, class_name, authorization_check)
            except Exception as exc:
                log.warning("已审核热更新未确认: %s", exc)
                return {"ok": False, "sha256": artifact.sha256, "error": str(exc)[:1200]}

        try:
            # Report the digest of the immutable bytes that are actually uploaded.
            sha256 = artifact.sha256
            
            # ✅ 关键修复: 先上传到 Pod,再执行 redefine
            import subprocess
            from pathlib import Path as PathLib
            
            # 获取 kubectl 配置
            cluster_name = connection.target.cluster_name
            namespace = connection.target.namespace
            pod_name = connection.target.pod_name
            container = getattr(connection.target, 'container_name', '')
            
            # 读取集群配置
            kubeconfig_path = None
            context_name = None
            try:
                import json
                clusters_file = PathLib(__file__).parent.parent / 'data' / 'config' / 'clusters.json'
                if clusters_file.exists():
                    with open(clusters_file, 'r', encoding='utf-8') as f:
                        clusters_data = json.load(f)
                    for cluster in clusters_data:
                        if cluster.get('name') == cluster_name:
                            context_name = cluster.get('context', cluster_name)
                            kubeconfig_path = cluster.get('kubeconfig')
                            log.info("[Redefine] 找到集群配置: name=%s, context=%s", cluster_name, context_name)
                            break
            except Exception as e:
                log.warning("[Redefine] 读取 clusters.json 失败: %s", e)
            
            # 上传到 Pod
            pod_tmp_dir = f"/tmp/arthas-hotfix/{timestamp}"
            class_file_name = artifact.class_file_path.name
            pod_class_file = f"{pod_tmp_dir}/{class_file_name}"
            
            # ✅ 先在 Pod 内创建目录
            log.info("[Redefine] 在 Pod 内创建目录: %s", pod_tmp_dir)
            mkdir_cmd = ['kubectl', 'exec']
            if kubeconfig_path:
                mkdir_cmd.extend(['--kubeconfig', kubeconfig_path])
            if context_name:
                mkdir_cmd.extend(['--context', context_name])
            mkdir_cmd.extend(['-n', namespace, pod_name])
            if container:
                mkdir_cmd.extend(['-c', container])
            mkdir_cmd.extend(['--', 'sh', '-c', f"mkdir -p {pod_tmp_dir}"])
            
            mkdir_result = subprocess.run(
                mkdir_cmd,
                capture_output=True,
                text=True,
                encoding='utf-8',
                timeout=10
            )
            
            if mkdir_result.returncode != 0:
                log.error("[Redefine] 创建目录失败: %s", mkdir_result.stderr)
                return {
                    "ok": False,
                    "error": f"创建目录失败: {mkdir_result.stderr}",
                    "sha256": sha256,
                    "timestamp": timestamp
                }
            
            log.info("[Redefine] 目录创建成功: %s", pod_tmp_dir)
            
            # Stream only the immutable approved bytes.  The managed source path
            # is never reopened or handed to a path-reading upload command.
            log.info("[Redefine] 上传已绑定工件到 Pod: %s", pod_class_file)

            upload_cmd = ['kubectl', 'exec', '-i']
            if kubeconfig_path:
                upload_cmd.extend(['--kubeconfig', kubeconfig_path])
            if context_name:
                upload_cmd.extend(['--context', context_name])
            upload_cmd.extend(['-n', namespace, pod_name])
            if container:
                upload_cmd.extend(['-c', container])
            upload_cmd.extend([
                '--', 'sh', '-c', f"cat > {shlex.quote(pod_class_file)}",
            ])

            cp_result = subprocess.run(
                upload_cmd,
                input=artifact.content,
                capture_output=True,
                timeout=30
            )

            if cp_result.returncode != 0:
                stderr = cp_result.stderr.decode('utf-8', errors='replace')
                log.error("[Redefine] 上传失败: %s", stderr)
                return {
                    "ok": False,
                    "error": f"上传文件到 Pod 失败: {stderr}",
                    "sha256": sha256,
                    "timestamp": timestamp
                }
            
            log.info("[Redefine] 文件上传成功: %s", pod_class_file)

            # ✅ 通过 Arthas HTTP API 执行 redefine (使用 Pod 内路径)
            redefine_cmd = f"redefine {pod_class_file}"
            log.info("[Redefine] 执行 Arthas 命令: %s", redefine_cmd)
            
            result = connection.http_client.exec_once(redefine_cmd, timeout_ms=30000)
            
            # ✅ 关键修复: 检查 body.results[0].statusCode
            body = result.get('body', {})
            if isinstance(body, dict):
                results = body.get('results', [])
                if results and len(results) > 0:
                    first_result = results[0]
                    if isinstance(first_result, dict):
                        status_code = first_result.get('statusCode', 0)
                        message = first_result.get('message', '')
                        
                        # statusCode < 0 表示失败
                        if status_code < 0:
                            log.error("[Redefine] 实际失败: statusCode=%d, message=%s", status_code, message)
                            return {
                                "ok": False,
                                "error": message or 'redefine command failed',
                                "sha256": sha256,
                                "timestamp": timestamp
                            }
            
            if result.get('state') in ('SUCCEEDED', 'succeeded'):
                output = result.get('message', '')
                log.info("redefine success: %s (sha256: %s)", pod_class_file, sha256[:16])
                return {
                    "ok": True,
                    "output": output,
                    "sha256": sha256,
                    "timestamp": timestamp
                }
            else:
                error_msg = result.get('message', '') or result.get('error', 'redefine command failed')
                log.error("redefine failed: %s - %s", pod_class_file, error_msg)
                return {
                    "ok": False,
                    "error": error_msg,
                    "sha256": sha256,
                    "timestamp": timestamp
                }

        except Exception as e:
            log.error("redefine exception: %s - %s", class_file_path, str(e))
            return {
                "ok": False,
                "reason_code": "hotfix_execution_failed",
                "error": "Unable to execute the managed hotfix artifact",
                "timestamp": timestamp
            }

    # ── artifacts: 查询产物 ─────────────────────────────────────────────────

    def list_artifacts(
        self,
        connection_id: str,
        limit: int = 20
    ) -> Dict[str, Any]:
        """查看当前连接最近的源码、class、编译输出和 redefine 输出文件

        Args:
            connection_id: 连接 ID
            limit: 返回数量限制

        Returns:
            {
                "ok": bool,
                "artifacts": [
                    {
                        "timestamp": str,
                        "dir_path": str,
                        "files": [
                            {"name": str, "size": int, "type": str}
                        ]
                    }
                ]
            }
        """
        connection_dir = self.output_base / connection_id

        if not connection_dir.exists():
            return {
                "ok": True,
                "artifacts": []
            }

        artifacts = []
        # 按时间倒序排列
        timestamp_dirs = sorted(
            [d for d in connection_dir.iterdir() if d.is_dir()],
            key=lambda x: x.name,
            reverse=True
        )[:limit]

        for ts_dir in timestamp_dirs:
            files = []
            for f in ts_dir.iterdir():
                if f.is_file():
                    file_type = 'java' if f.suffix == '.java' else \
                               'class' if f.suffix == '.class' else \
                               'report' if f.suffix == '.md' else 'other'
                    files.append({
                        "name": f.name,
                        "size": f.stat().st_size,
                        "type": file_type
                    })

            artifacts.append({
                "timestamp": ts_dir.name,
                "dir_path": str(ts_dir),
                "files": files
            })

        return {
            "ok": True,
            "artifacts": artifacts
        }

    # ── verification: 生成验证报告 ──────────────────────────────────────────

    def generate_verification_report(
        self,
        connection_id: str,
        timestamp: str,
        class_name: str,
        old_source: str,
        new_source: str,
        redefine_output: str
    ) -> Dict[str, Any]:
        """生成验证报告 Markdown

        Args:
            connection_id: 连接 ID
            timestamp: 时间戳
            class_name: 类名
            old_source: 修改前源码
            new_source: 修改后源码
            redefine_output: redefine 输出

        Returns:
            {
                "ok": bool,
                "report_path": str,
                "report_content": str
            }
        """
        artifact_dir, reason = self._ensure_safe_artifact_dir(connection_id, self._revision_id())
        if not artifact_dir:
            return {"ok": False, "reason_code": reason, "error": "无法创建验证记录目录"}
        report_file = artifact_dir / "verification-report.md"

        try:
            # 生成 Markdown 报告
            report_content = f"""# 热更新人工验证记录（待核实）

以下内容由调用方提供，未核对执行记录和业务结果。

## 基本信息
- **类名**: {class_name}
- **时间**: {timestamp}
- **连接 ID**: {connection_id}

## redefine 结果
```
{redefine_output}
```

## 修改对比
### 修改前
```java
{old_source[:500]}...
```

### 修改后
```java
{new_source[:500]}...
```

## 验证步骤
- [ ] 执行 `jad {class_name}` 确认源码已更新
- [ ] 执行 `trace {class_name}` 验证方法调用链
- [ ] 执行 `watch {class_name}` 验证输入输出
- [ ] 执行业务验证命令

## 回滚指引
如需回滚:
1. 上传旧版本 `.class` 文件
2. 核对原始字节码、目标 JVM 和审批记录，重新申请回滚确认
3. 重新验证功能

## redefine 技术限制
以下修改**不支持** redefine:
- 方法签名修改(增减参数、修改返回值)
- 字段变更(增加、删除、修改)
- 父类/接口修改
- 注解修改
- Spring Bean(AOP 代理不会更新)
- JDK 版本差异(JDK 17+ 可能受限)
- 自定义类加载器(可能不支持)
- 静态初始化(不会重新执行)
"""

            with report_file.open('x', encoding='utf-8') as stream:
                stream.write(report_content)
            log.info("verification report generated: %s", report_file)

            return {
                "ok": True,
                "report_path": str(report_file),
                "report_content": report_content
            }

        except Exception as e:
            log.error("generate report exception: %s", str(e))
            return {
                "ok": False,
                "error": str(e)
            }

    # ── 工具方法 ────────────────────────────────────────────────────────────

    def get_redefine_limitations(self) -> list:
        """获取 redefine 8 项技术限制"""
        return self.REDEFINE_LIMITATIONS
