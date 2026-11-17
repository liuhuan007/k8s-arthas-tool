#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""hotfix mc 编译的失败路径行为测试（A2-d 改写）。

取代原先对源码字符串的断言（timeout_ms=60000、"[MC]" 日志原文、前端
console.log 等）。那些断言锁的是一个从未合入的实现变体与生产调试日志，
不提供行为保障。这里锁定真正可依赖的契约：mc 响应非 SUCCEEDED 时
execute_mc 必须返回 ok=False 且带可读错误，不得抛异常、不得声称产出 .class。
"""
from __future__ import annotations

from services.hotfix_service import HotfixService


class _FailingClient:
    def __init__(self):
        self.calls = []

    def exec_once(self, command, timeout_ms=30000):
        self.calls.append(command)
        return {"state": "FAILED", "message": "mc exploded", "body": {}}


class _Conn:
    def __init__(self):
        self.http_client = _FailingClient()


def test_mc_failure_returns_error_without_raising(tmp_path):
    service = HotfixService()
    conn = _Conn()
    java_file = tmp_path / "OrderService.java"
    java_file.write_text("class OrderService {}\n", encoding="utf-8")

    result = service.execute_mc(
        conn,
        java_file_path=str(java_file),
        connection_id="prod/orders/orders-1",
        user_id=7,
    )

    assert result["ok"] is False
    assert result.get("error") or result.get("message")
    assert not result.get("class_file_path")


def test_mc_failure_does_not_claim_a_class_artifact(tmp_path):
    service = HotfixService()
    conn = _Conn()
    java_file = tmp_path / "OrderService.java"
    java_file.write_text("class OrderService {}\n", encoding="utf-8")

    result = service.execute_mc(
        conn,
        java_file_path=str(java_file),
        connection_id="prod/orders/orders-1",
        user_id=7,
    )

    assert result.get("class_file_path") in (None, "", False)
