#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""hotfix 连接获取的行为契约测试（A2-d 改写）。

取代原先对源码字符串的断言（变量名 _connections、entry.get('user_id')、精确
log f-string、生产 JS 里的 console.log 等）。那些断言锁的是实现文本，且其中
``entry.get('user_id')`` 与真实字段 ``owner_user_id``（backend/app_context.py:28）
不符——照抄会直接破坏权限校验。这里改为对 _get_connection 的行为断言。
"""
from __future__ import annotations

import threading
from types import SimpleNamespace

import pytest

import api.hotfix as hotfix_module
import backend.app_context as app_context


class _Conn:
    def __init__(self, complete=True):
        self.http_client = object() if complete else None


class _User:
    def __init__(self, user_id, is_admin=False):
        self.id = user_id
        self.is_admin = is_admin


@pytest.fixture
def pool(monkeypatch):
    state = {
        "connections": {},
        "lock": threading.Lock(),
        "ensure_calls": [],
        "unregistered": [],
    }
    monkeypatch.setattr(app_context, "connections", state["connections"])
    monkeypatch.setattr(app_context, "connections_lock", state["lock"])

    def _ensure(conn_id, d):
        state["ensure_calls"].append((conn_id, dict(d)))
        if conn_id == "fail/rebuild/now":
            return None, "重建失败"
        conn = _Conn()
        state["connections"][conn_id] = {
            "conn": conn,
            "owner_user_id": 7,
        }
        return conn, None

    def _entry(conn_id):
        return state["connections"].get(conn_id)

    def _unregister(conn_id):
        state["unregistered"].append(conn_id)
        state["connections"].pop(conn_id, None)

    monkeypatch.setattr(app_context, "ensure_connection", _ensure)
    monkeypatch.setattr(app_context, "get_connection_entry", _entry)
    monkeypatch.setattr(app_context, "unregister_connection", _unregister)
    return state


@pytest.fixture
def as_user(monkeypatch):
    def _set(user):
        monkeypatch.setattr(hotfix_module, "current_user", user)
    return _set


def test_memory_hit_returns_connection_without_rebuild(pool, as_user):
    pool["connections"]["c/n/p"] = {"conn": _Conn(), "owner_user_id": 7}
    as_user(_User(7))

    conn, error = hotfix_module._get_connection("c/n/p")

    assert error is None
    assert conn is pool["connections"]["c/n/p"]["conn"]
    assert pool["ensure_calls"] == []


def test_memory_miss_rebuilds_via_ensure_connection(pool, as_user):
    as_user(_User(7))

    conn, error = hotfix_module._get_connection("prod/orders/orders-1")

    assert error is None
    assert conn is not None
    assert pool["ensure_calls"] == [(
        "prod/orders/orders-1",
        {"cluster_name": "prod", "namespace": "orders", "pod_name": "orders-1", "container": ""},
    )]


def test_malformed_conn_id_returns_friendly_error_without_rebuild(pool, as_user):
    as_user(_User(7))

    conn, error = hotfix_module._get_connection("not-a-conn-id")

    assert conn is None
    assert error and "not-a-conn-id" in error
    assert pool["ensure_calls"] == []


def test_incomplete_connection_is_unregistered_then_rebuilt(pool, as_user):
    pool["connections"]["c/n/p"] = {"conn": _Conn(complete=False), "owner_user_id": 7}
    as_user(_User(7))

    conn, error = hotfix_module._get_connection("c/n/p")

    assert pool["unregistered"] == ["c/n/p"]
    assert error is None
    assert conn is not None
    assert pool["ensure_calls"][0][0] == "c/n/p"


def test_owner_mismatch_is_denied(pool, as_user):
    pool["connections"]["c/n/p"] = {"conn": _Conn(), "owner_user_id": 7}
    as_user(_User(8))

    conn, error = hotfix_module._get_connection("c/n/p")

    assert conn is None
    assert error == "无权操作此连接"
    assert pool["ensure_calls"] == []


def test_admin_bypasses_owner_check(pool, as_user):
    pool["connections"]["c/n/p"] = {"conn": _Conn(), "owner_user_id": 7}
    as_user(_User(8, is_admin=True))

    conn, error = hotfix_module._get_connection("c/n/p")

    assert error is None
    assert conn is pool["connections"]["c/n/p"]["conn"]


def test_rebuild_failure_surfaces_the_error(pool, as_user):
    as_user(_User(7))

    conn, error = hotfix_module._get_connection("fail/rebuild/now")

    assert conn is None
    assert error


def test_connection_lookup_is_lock_protected(pool, as_user, monkeypatch):
    """连接键空间必须在 connections_lock 内快照，避免迭代中被并发修改。"""
    pool["connections"]["c/n/p"] = {"conn": _Conn(), "owner_user_id": 7}
    as_user(_User(7))
    acquired = []

    class _SpyLock:
        def __enter__(self):
            acquired.append(True)
            return self

        def __exit__(self, *exc):
            return False

    monkeypatch.setattr(app_context, "connections_lock", _SpyLock())

    conn, error = hotfix_module._get_connection("c/n/p")

    assert error is None
    assert acquired, "connections_lock must be taken when snapshotting the pool"


def test_frontend_sends_credentials_and_connection_id():
    """保留唯一有契约意义的源码断言：跨域会话必须带凭据且传 connection_id。"""
    from pathlib import Path

    js = (Path(__file__).resolve().parents[1] / "static" / "js" / "components" / "hotfix.js").read_text(encoding="utf-8")

    assert "credentials: 'include'" in js
    assert "connection_id" in js
