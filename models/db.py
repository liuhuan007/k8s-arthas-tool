#!/usr/bin/env python3
"""Fail-closed SQLite database authority for the Phase 6.5 release baseline."""

from __future__ import annotations

import logging
import os
import sqlite3
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from enum import Enum
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional
from urllib.parse import quote

from .schema import (
    BootstrapConfig,
    CURRENT_SCHEMA_CONTRACT,
    SchemaInstaller,
    SchemaMetadata,
)


log = logging.getLogger(__name__)


class DatabaseState(str, Enum):
    """Supported database classifications."""

    ABSENT = "ABSENT"
    EMPTY = "EMPTY"
    CURRENT = "CURRENT"
    INCOMPATIBLE = "INCOMPATIBLE"
    CORRUPT = "CORRUPT"


@dataclass(frozen=True)
class DatabaseInspection:
    """Safe database inspection result for startup and release tools."""

    state: DatabaseState
    safe_reason_code: str
    schema_version: str = ""
    schema_fingerprint: str = ""
    mismatches: list[str] = field(default_factory=list)
    may_install: bool = False

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-safe representation."""
        value = asdict(self)
        value["state"] = self.state.value
        return value


class DatabaseContractError(RuntimeError):
    """Raised when a database cannot be proven fresh or current."""

    def __init__(self, inspection: DatabaseInspection) -> None:
        self.inspection = inspection
        super().__init__(inspection.safe_reason_code)


class DatabaseInspector:
    """Inspect a database without creating files, WAL, or sidecars."""

    def __init__(self, path: Path, contract=CURRENT_SCHEMA_CONTRACT) -> None:
        self.path = path
        self.contract = contract

    def inspect_without_creation(self) -> DatabaseInspection:
        """Classify the configured path without any write side effect."""
        if self.path.is_symlink() or self.path.is_dir():
            return DatabaseInspection(
                DatabaseState.INCOMPATIBLE,
                "database_path_unsafe",
            )
        if not self.path.exists():
            return DatabaseInspection(
                DatabaseState.ABSENT,
                "database_absent",
                may_install=True,
            )
        try:
            if self.path.stat().st_size == 0:
                return DatabaseInspection(
                    DatabaseState.EMPTY,
                    "database_zero_byte",
                    may_install=True,
                )
        except OSError:
            return DatabaseInspection(DatabaseState.CORRUPT, "database_unreadable")
        return self.inspect_existing_readonly()

    def inspect_existing_readonly(self) -> DatabaseInspection:
        """Validate an existing database through a read-only URI connection."""
        uri = f"file:{quote(self.path.resolve().as_posix(), safe='/:')}?mode=ro"
        try:
            connection = sqlite3.connect(uri, uri=True, timeout=5)
            try:
                connection.row_factory = sqlite3.Row
                quick_check = connection.execute("PRAGMA quick_check").fetchone()
                if not quick_check or str(quick_check[0]).lower() != "ok":
                    return DatabaseInspection(
                        DatabaseState.CORRUPT,
                        "database_quick_check_failed",
                    )
                objects = self._list_user_objects(connection)
                if not objects:
                    return DatabaseInspection(
                        DatabaseState.EMPTY,
                        "database_no_user_objects",
                        may_install=True,
                    )
                try:
                    metadata_rows = connection.execute(
                        """SELECT singleton_id, schema_version, schema_fingerprint,
                                  installed_at, installer_version
                           FROM schema_metadata"""
                    ).fetchall()
                except sqlite3.OperationalError as error:
                    message = str(error).lower()
                    if "no such table" in message:
                        return DatabaseInspection(
                            DatabaseState.INCOMPATIBLE,
                            "schema_metadata_missing",
                        )
                    if "no such column" in message:
                        return DatabaseInspection(
                            DatabaseState.INCOMPATIBLE,
                            "schema_metadata_invalid",
                        )
                    raise
                if len(metadata_rows) != 1 or int(metadata_rows[0][0]) != 1:
                    return DatabaseInspection(
                        DatabaseState.INCOMPATIBLE,
                        "schema_metadata_invalid",
                    )
                metadata = SchemaMetadata.from_row(metadata_rows[0])
                if metadata.schema_version != self.contract.version:
                    return DatabaseInspection(
                        DatabaseState.INCOMPATIBLE,
                        "schema_version_mismatch",
                        schema_version=metadata.schema_version,
                        schema_fingerprint=metadata.schema_fingerprint,
                    )
                # Tolerant mode is opt-in via SCHEMA_TOLERANT and is intended
                # for legacy development databases that carry harmless drift
                # (extra columns/indexes/FKs or cosmetic differences). In this
                # mode we accept the recorded version, skip the strict
                # fingerprint comparison, and validate with relaxed rules.
                tolerant = os.environ.get("SCHEMA_TOLERANT", "").strip() == "1"
                if not tolerant:
                    if metadata.schema_fingerprint != self.contract.fingerprint:
                        return DatabaseInspection(
                            DatabaseState.INCOMPATIBLE,
                            "schema_fingerprint_mismatch",
                            schema_version=metadata.schema_version,
                            schema_fingerprint=metadata.schema_fingerprint,
                        )
                    mismatches = self.contract.validate(connection)
                else:
                    mismatches = self.contract.validate(connection, tolerant=True)
                if mismatches:
                    return DatabaseInspection(
                        DatabaseState.INCOMPATIBLE,
                        "schema_contract_mismatch",
                        schema_version=metadata.schema_version,
                        schema_fingerprint=metadata.schema_fingerprint,
                        mismatches=mismatches,
                    )
                return DatabaseInspection(
                    DatabaseState.CURRENT,
                    "database_current",
                    schema_version=metadata.schema_version,
                    schema_fingerprint=metadata.schema_fingerprint,
                )
            finally:
                connection.close()
        except sqlite3.DatabaseError:
            return DatabaseInspection(DatabaseState.CORRUPT, "database_unreadable")
        except OSError:
            return DatabaseInspection(DatabaseState.CORRUPT, "database_unreadable")

    @staticmethod
    def _list_user_objects(connection: sqlite3.Connection) -> list[tuple[str, str]]:
        rows = connection.execute(
            """SELECT type, name FROM sqlite_master
               WHERE name NOT LIKE 'sqlite_%'
               ORDER BY type, name"""
        ).fetchall()
        return [(str(row[0]), str(row[1])) for row in rows]


class Database:
    """Database gateway with explicit fresh-install/current-validate semantics."""

    _instance: Optional["Database"] = None

    def __new__(cls):
        if cls._instance is None:
            instance = super().__new__(cls)
            from backend.config import Config

            instance._db_file = os.fspath(Config.DB_FILE)
            cls._instance = instance
        return cls._instance

    @classmethod
    def for_path(cls, db_file: os.PathLike[str] | str) -> "Database":
        """Create an independent database gateway for a specific file."""
        instance = super().__new__(cls)
        instance._db_file = os.fspath(Path(db_file))
        return instance

    @property
    def path(self) -> Path:
        """Return the configured path without creating it."""
        return Path(self._db_file)

    def probe_runtime(self) -> str | None:
        """Check metadata and write-lock availability without installing or repairing."""
        try:
            uri = self.path.resolve().as_uri() + "?mode=rw"
            conn = sqlite3.connect(uri, uri=True, timeout=0.1)
            try:
                conn.execute("BEGIN IMMEDIATE")
                row = conn.execute(
                    "SELECT schema_version, schema_fingerprint FROM schema_metadata WHERE singleton_id=1"
                ).fetchone()
                if not row or row[0] != CURRENT_SCHEMA_CONTRACT.version or (
                    os.environ.get("SCHEMA_TOLERANT", "").strip() != "1"
                    and row[1] != CURRENT_SCHEMA_CONTRACT.fingerprint
                ):
                    return "database_incompatible"
                conn.execute("SELECT 1 FROM users LIMIT 1").fetchone()
            finally:
                conn.close()  # Rolls back the empty transaction even on failure.
        except sqlite3.Error as exc:
            code = getattr(exc, "sqlite_errorcode", 0) & 255
            if code in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
                return "database_busy"
            if code == sqlite3.SQLITE_READONLY:
                return "database_readonly"
            if code == sqlite3.SQLITE_FULL:
                return "database_disk_low"
            return "database_unreadable"
        except OSError:
            return "database_unreadable"
        return None

    def inspect_state(self) -> DatabaseInspection:
        """Inspect configured database state without modifying it."""
        return DatabaseInspector(self.path).inspect_without_creation()

    def initialize(self) -> DatabaseInspection:
        """Install only an absent/empty DB, or validate a current DB read-only."""
        first = self.inspect_state()
        if first.state == DatabaseState.CURRENT:
            return first
        if first.state in {DatabaseState.INCOMPATIBLE, DatabaseState.CORRUPT}:
            raise DatabaseContractError(first)

        parent = self.path.resolve(strict=False).parent
        parent.mkdir(parents=True, exist_ok=True)
        password = os.environ.get("ADMIN_PASSWORD", "")
        if not password:
            raise DatabaseContractError(
                DatabaseInspection(
                    DatabaseState.INCOMPATIBLE,
                    "admin_password_required",
                )
            )
        connection = sqlite3.connect(self._db_file, timeout=10)
        try:
            connection.row_factory = sqlite3.Row
            current_objects = DatabaseInspector._list_user_objects(connection)
            if current_objects:
                raise DatabaseContractError(
                    DatabaseInspection(
                        DatabaseState.INCOMPATIBLE,
                        "database_changed_during_install",
                    )
                )
            SchemaInstaller().install_fresh(connection, BootstrapConfig(password))
        except Exception:
            connection.close()
            raise
        finally:
            try:
                connection.close()
            except Exception:
                pass

        final = self.inspect_state()
        if final.state != DatabaseState.CURRENT:
            raise DatabaseContractError(
                DatabaseInspection(
                    final.state,
                    "post_install_validation_failed",
                    schema_version=final.schema_version,
                    schema_fingerprint=final.schema_fingerprint,
                    mismatches=final.mismatches,
                )
            )
        return final

    @contextmanager
    def connection(self) -> Iterator[sqlite3.Connection]:
        """Open a normal business connection after the DB is current."""
        inspection = self.inspect_state()
        if inspection.state != DatabaseState.CURRENT:
            raise DatabaseContractError(inspection)
        conn = sqlite3.connect(self._db_file, timeout=10)
        try:
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA busy_timeout = 5000;")
            conn.execute("PRAGMA journal_mode = WAL;")
            conn.execute("PRAGMA foreign_keys = ON;")
            conn.execute("PRAGMA synchronous = NORMAL;")
            conn.execute("PRAGMA cache_size = -64000;")
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def execute(self, sql: str, params: tuple = ()) -> sqlite3.Cursor:
        with self.connection() as conn:
            return conn.execute(sql, params)

    def fetch_one(self, sql: str, params: tuple = ()) -> Optional[Dict]:
        with self.connection() as conn:
            row = conn.execute(sql, params).fetchone()
            return dict(row) if row else None

    def fetch_all(self, sql: str, params: tuple = ()) -> List[Dict]:
        with self.connection() as conn:
            return [dict(row) for row in conn.execute(sql, params).fetchall()]

    def insert(self, table: str, data: Dict[str, Any]) -> int:
        cols = ", ".join(data.keys())
        placeholders = ", ".join(["?"] * len(data))
        sql = f"INSERT INTO {table} ({cols}) VALUES ({placeholders})"
        with self.connection() as conn:
            cursor = conn.execute(sql, tuple(data.values()))
            return int(cursor.lastrowid or 0)

    def update(
        self,
        table: str,
        data: Dict[str, Any],
        where: str,
        where_params: tuple,
    ) -> int:
        set_clause = ", ".join([f"{key} = ?" for key in data.keys()])
        sql = f"UPDATE {table} SET {set_clause} WHERE {where}"
        with self.connection() as conn:
            return conn.execute(sql, tuple(data.values()) + where_params).rowcount

    def delete(self, table: str, where: str, where_params: tuple) -> int:
        sql = f"DELETE FROM {table} WHERE {where}"
        with self.connection() as conn:
            return conn.execute(sql, where_params).rowcount

    def exists(self, table: str, where: str, where_params: tuple) -> bool:
        sql = f"SELECT 1 FROM {table} WHERE {where} LIMIT 1"
        return self.fetch_one(sql, where_params) is not None

    def count(
        self,
        table: str,
        where: str = "1=1",
        where_params: tuple = (),
    ) -> int:
        sql = f"SELECT COUNT(*) as cnt FROM {table} WHERE {where}"
        result = self.fetch_one(sql, where_params)
        return int(result["cnt"]) if result else 0


_db_instance: Optional[Database] = None


def get_db() -> Database:
    """Return the process-local database singleton."""
    global _db_instance
    if _db_instance is None:
        _db_instance = Database()
    return _db_instance


class _DbProxy:
    def __getattr__(self, name: str):
        return getattr(get_db(), name)

    def __call__(self):
        return get_db()


db = _DbProxy()
