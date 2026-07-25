#!/usr/bin/env python3
"""数据库统一抽象层。"""

import logging
import os
import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Dict, List, Optional

from .schema import install_schema


log = logging.getLogger(__name__)


class Database:
    """数据库统一抽象层。"""

    _instance = None

    def __new__(cls):
        if cls._instance is None:
            cls._instance = super().__new__(cls)
            from backend.config import Config

            cls._instance._db_file = Config.DB_FILE
            cls._instance._ensure_db_dir()
        return cls._instance

    @classmethod
    def for_path(cls, db_file: os.PathLike[str] | str) -> "Database":
        instance = super().__new__(cls)
        instance._db_file = os.fspath(Path(db_file))
        instance._ensure_db_dir()
        return instance

    def _ensure_db_dir(self) -> None:
        db_path = os.path.abspath(self._db_file)
        db_dir = os.path.dirname(db_path)
        if db_dir and not os.path.exists(db_dir):
            os.makedirs(db_dir)

    @contextmanager
    def connection(self):
        conn = sqlite3.connect(self._db_file, timeout=10)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode = WAL;")
        conn.execute("PRAGMA busy_timeout = 5000;")
        conn.execute("PRAGMA foreign_keys = ON;")
        conn.execute("PRAGMA synchronous = NORMAL;")
        conn.execute("PRAGMA cache_size = -64000;")
        try:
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
            return cursor.lastrowid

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
        return result["cnt"] if result else 0

    def initialize(self) -> None:
        with self.connection() as conn:
            install_schema(conn)


_db_instance: Optional[Database] = None


def get_db() -> Database:
    global _db_instance
    if _db_instance is None:
        _db_instance = Database()
    return _db_instance


class _DbProxy:
    def __getattr__(self, name):
        return getattr(get_db(), name)

    def __call__(self):
        return get_db()


db = _DbProxy()
