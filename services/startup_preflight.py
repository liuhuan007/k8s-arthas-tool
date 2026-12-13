"""Application startup state and Phase 6.5 release preflight checks."""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from enum import Enum
import importlib.metadata
import os
from pathlib import Path
import shutil
import sys
import threading
from typing import Any, Iterator, Mapping

from models.db import Database, DatabaseContractError, DatabaseState
from models.schema import CURRENT_SCHEMA_CONTRACT
from services.agent_harness.agent_runtime_settings import AgentRuntimeSettings


# Only these explicitly marked environments may use development conveniences.
# An unset/unknown value is treated as non-development (fail closed).
DEVELOPMENT_ENVIRONMENTS = frozenset({"development", "dev", "local"})

# Stable reason code emitted when a non-development environment tries to enable
# the legacy schema-tolerance bypass.
SCHEMA_TOLERANT_DISALLOWED = "schema_tolerant_not_allowed"


class StartupStatus(str, Enum):
    """Application startup states."""

    NOT_STARTED = "NOT_STARTED"
    INITIALIZING = "INITIALIZING"
    READY = "READY"
    FAILED = "FAILED"


@dataclass(frozen=True)
class StartupSnapshot:
    """Public-safe startup snapshot."""

    status: StartupStatus
    safe_reason_code: str = ""
    checks: dict[str, Any] = field(default_factory=dict)
    started_at: str = ""
    ready_at: str = ""

    def to_dict(self) -> dict[str, Any]:
        value = asdict(self)
        value["status"] = self.status.value
        return value


class StartupContractError(RuntimeError):
    """Raised when a release startup contract fails."""

    def __init__(self, reason_code: str, checks: dict[str, Any] | None = None) -> None:
        self.reason_code = reason_code
        self.checks = dict(checks or {})
        super().__init__(reason_code)


class StartupState:
    """Thread-safe process-local startup state machine."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._snapshot = StartupSnapshot(StartupStatus.NOT_STARTED)

    def begin(self) -> StartupSnapshot:
        """Transition to initializing."""
        with self._lock:
            if self._snapshot.status == StartupStatus.READY:
                return self._snapshot
            self._snapshot = StartupSnapshot(
                StartupStatus.INITIALIZING,
                started_at=_utc_now(),
            )
            return self._snapshot

    def ready(self, checks: dict[str, Any]) -> StartupSnapshot:
        """Transition to ready."""
        with self._lock:
            self._snapshot = StartupSnapshot(
                StartupStatus.READY,
                checks=dict(checks),
                started_at=self._snapshot.started_at or _utc_now(),
                ready_at=_utc_now(),
            )
            return self._snapshot

    def fail(self, reason_code: str, checks: dict[str, Any] | None = None) -> StartupSnapshot:
        """Transition to failed with a stable reason code."""
        with self._lock:
            self._snapshot = StartupSnapshot(
                StartupStatus.FAILED,
                safe_reason_code=reason_code,
                checks=dict(checks or {}),
                started_at=self._snapshot.started_at or _utc_now(),
            )
            return self._snapshot

    def snapshot(self) -> StartupSnapshot:
        """Return the latest immutable snapshot."""
        with self._lock:
            return self._snapshot


class StartupPreflight:
    """Validate Python, database, runtime, paths, and trusted release secrets."""

    def __init__(
        self,
        database: Database,
        environ: Mapping[str, str] | None = None,
    ) -> None:
        self.database = database
        self.environ = os.environ if environ is None else environ

    def is_development(self) -> bool:
        """True only when APP_ENV explicitly opts into a development mode.

        ``APP_ENV`` is an explicit environment marker adopted by this startup
        preflight check; it is not an environment selector the repository had
        before. Any other value (including unset, ``production``, ``staging``
        and ``test``) is treated as non-development so release contracts fail
        closed by default.
        """
        value = str(self.environ.get("APP_ENV", "")).strip().lower()
        return value in DEVELOPMENT_ENVIRONMENTS

    def _schema_tolerant_requested(self) -> bool:
        """Mirror DatabaseInspector's interpretation of SCHEMA_TOLERANT."""
        return str(self.environ.get("SCHEMA_TOLERANT", "")).strip() == "1"

    def _publish_development_value(self, key: str, value: str) -> None:
        """Publish a generated development value where downstream code reads it.

        ``Database.initialize`` and ``Config`` read ``os.environ`` directly, so
        a custom preflight mapping alone would not be enough when dev opts in.
        """
        os.environ[key] = value
        if self.environ is not os.environ:
            try:
                self.environ[key] = value
            except TypeError:
                # Immutable custom mappings are still honoured via os.environ.
                pass

    @contextmanager
    def _schema_validation_scope(self, development: bool) -> Iterator[None]:
        """Make the inspector (which reads os.environ) follow our env decision.

        ``DatabaseInspector`` deliberately reads ``os.environ`` directly rather
        than accepting a mapping. Scope the process-level flag to the
        inspection/initialisation window and always restore it afterwards, so a
        non-development run cannot silently inherit a tolerant fingerprint
        check from the surrounding process.
        """
        previous = os.environ.get("SCHEMA_TOLERANT")
        if development:
            os.environ["SCHEMA_TOLERANT"] = "1"
        else:
            os.environ.pop("SCHEMA_TOLERANT", None)
        try:
            yield
        finally:
            if previous is None:
                os.environ.pop("SCHEMA_TOLERANT", None)
            else:
                os.environ["SCHEMA_TOLERANT"] = previous

    def run(self, *, initialize_database: bool = True) -> StartupSnapshot:
        """Run all checks and optionally install a fresh database."""
        checks: dict[str, Any] = {}
        for name, checker in (
            ("python", self.check_python),
            ("runtime", self.check_runtime),
            ("paths_and_secrets", self.check_paths_and_secrets),
            ("database", lambda: self.check_database(initialize=initialize_database)),
        ):
            try:
                checks[name] = checker()
            except StartupContractError as error:
                checks[name] = {"ok": False, "reason_code": error.reason_code}
                raise StartupContractError(error.reason_code, checks) from error
        return StartupSnapshot(
            StartupStatus.READY,
            checks=checks,
            started_at=_utc_now(),
            ready_at=_utc_now(),
        )

    def check_python(self) -> dict[str, Any]:
        """Require Python 3.11 or newer."""
        version = f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}"
        if sys.version_info[:2] < (3, 11):
            raise StartupContractError("python_version_unsupported")
        return {"ok": True, "version": version, "minimum": "3.11"}

    def check_database(self, *, initialize: bool) -> dict[str, Any]:
        """Classify and optionally initialize only an absent or empty database.

        Development conveniences (auto-enabling ``SCHEMA_TOLERANT`` for legacy
        drift) require an explicit ``APP_ENV`` opt-in. Every other environment
        keeps the strict contract: the schema fingerprint is always checked and
        an explicit ``SCHEMA_TOLERANT`` flag is rejected outright.
        """
        import warnings as _warnings

        development = self.is_development()

        if not development and self._schema_tolerant_requested():
            raise StartupContractError(SCHEMA_TOLERANT_DISALLOWED)

        if development and not self._schema_tolerant_requested():
            self._publish_development_value("SCHEMA_TOLERANT", "1")
            _warnings.warn(
                "⚠ SCHEMA_TOLERANT 未设置，开发模式（APP_ENV）已自动启用"
                "（容忍历史数据库结构漂移）。生产/发布环境请保证数据库与契约严格一致。",
                stacklevel=2,
            )

        with self._schema_validation_scope(development):
            inspection = self.database.inspect_state()
            if inspection.state in {DatabaseState.INCOMPATIBLE, DatabaseState.CORRUPT}:
                raise StartupContractError(inspection.safe_reason_code)
            if initialize:
                try:
                    inspection = self.database.initialize()
                except DatabaseContractError as error:
                    raise StartupContractError(error.inspection.safe_reason_code) from error

        # Defense in depth: never let a tolerant inspection result satisfy a
        # non-development contract even if os.environ was tampered with or the
        # inspector's view was bypassed.
        if not development and inspection.state == DatabaseState.CURRENT:
            if inspection.schema_fingerprint != CURRENT_SCHEMA_CONTRACT.fingerprint:
                raise StartupContractError("schema_fingerprint_mismatch")

        if inspection.state not in {
            DatabaseState.ABSENT,
            DatabaseState.EMPTY,
            DatabaseState.CURRENT,
        }:
            raise StartupContractError("database_not_ready")
        return {
            "ok": True,
            "state": inspection.state.value,
            "reason_code": inspection.safe_reason_code,
            "schema_version": inspection.schema_version,
            "schema_fingerprint": inspection.schema_fingerprint,
        }

    def check_runtime(self) -> dict[str, Any]:
        """Validate builtin default or exact AgentScope optional runtime."""
        try:
            settings = AgentRuntimeSettings.from_env(self.environ)
        except ValueError as error:
            raise StartupContractError("runtime_configuration_invalid") from error
        result: dict[str, Any] = {
            "ok": True,
            "name": settings.runtime_name,
            "timeout_seconds": settings.timeout_seconds,
        }
        if settings.runtime_name == "agentscope":
            try:
                version = importlib.metadata.version("agentscope")
            except importlib.metadata.PackageNotFoundError as error:
                raise StartupContractError("agentscope_not_installed") from error
            if version != "2.0.4.post1":
                raise StartupContractError("agentscope_version_mismatch")
            result["version"] = version
        return result

    def check_paths_and_secrets(self) -> dict[str, Any]:
        """Validate stable release secrets and writable single-instance paths.

        Missing or too-short secrets are auto-generated only when ``APP_ENV``
        explicitly opts into development; the default ``server.py`` path (and
        any production/staging/test environment) fails closed instead.
        """
        import secrets as _secrets
        import warnings as _warnings

        development = self.is_development()
        secret_key = str(self.environ.get("SECRET_KEY", ""))
        admin_password = str(self.environ.get("ADMIN_PASSWORD", ""))

        if len(secret_key) < 16:
            if development:
                secret_key = _secrets.token_hex(32)
                self._publish_development_value("SECRET_KEY", secret_key)
                _warnings.warn(
                    "⚠ SECRET_KEY 未设置或长度不足，开发模式（APP_ENV）已自动生成随机值"
                    "（重启后会话失效）。生产环境请显式设置 SECRET_KEY 环境变量。",
                    stacklevel=2,
                )
            else:
                raise StartupContractError("secret_key_required")

        if len(admin_password) < 8:
            if development:
                admin_password = _secrets.token_hex(8)
                self._publish_development_value("ADMIN_PASSWORD", admin_password)
                _warnings.warn(
                    "⚠ ADMIN_PASSWORD 未设置或长度不足，开发模式（APP_ENV）已自动生成随机值。"
                    "生产环境请显式设置 ADMIN_PASSWORD 环境变量。",
                    stacklevel=2,
                )
            else:
                raise StartupContractError("admin_password_required")
        output_dir = Path(str(self.environ.get("OUTPUT_DIR", "data/profiler")))
        config_dir = Path(
            str(
                self.environ.get(
                    "CONFIG_DIR",
                    Path(__file__).resolve().parents[1] / "data" / "config",
                )
            )
        )
        for path in (output_dir, config_dir, self.database.path.parent):
            path.mkdir(parents=True, exist_ok=True)
            if not os.access(path, os.W_OK):
                raise StartupContractError("required_path_not_writable")
        return {
            "ok": True,
            "output_writable": True,
            "config_exists": config_dir.is_dir(),
            "database_parent_writable": True,
            "kubectl_available": shutil.which("kubectl") is not None,
            "single_instance": True,
        }


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()
