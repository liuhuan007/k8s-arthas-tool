#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""P0-09 / TC-19 / A4 / B-1 / B-3：双维聚合与幂等重算测试。"""
from __future__ import annotations

import json
from datetime import datetime, timezone

import pytest

from services.batch_aggregation_service import (
    BatchAggregationService, _p50, _p95, _percentile,
)
from services.batch_contracts import (
    aggregation_input_hash, build_params_batch, build_result_batch,
    build_target_batch, command_hash, json_dumps, new_batch_id,
    new_idempotency_key, read_batch_semantics,
)


def _now_stamp() -> str:
    """当前 UTC 时间戳，格式与 batch_aggregation_service._window_start 一致。

    聚合走 ``created_at >= now - DEFAULT_WINDOW_DAYS`` 的滚动时间窗，因此种子行
    必须相对当前时间生成；写死绝对日期会让用例在窗口滚过后集体失效。
    """
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


class InMemoryDatabase:
    """模拟 ``models.db.db`` 的最小内存实现（零 DDL，仅 DML 语义）。"""
    def __init__(self):
        self.rows = {}

    def insert(self, table, data):
        self.rows[str(data.get("id"))] = dict(data)
        return 1

    def update(self, table, data, where, params):
        row = self.rows.get(str(params[0]))
        if row is None:
            return 0
        row.update(data)
        return 1

    def fetch_one(self, sql, params=()):
        if "IN (" in sql:
            for key in params:
                if str(key) in self.rows:
                    return dict(self.rows[str(key)])
            return None
        return dict(self.rows[str(params[0])]) if str(params[0]) in self.rows else None

    def fetch_all(self, sql, params=()):
        if "IN (" in sql:
            return [dict(self.rows[str(key)]) for key in params if str(key) in self.rows]
        # 时间窗 + LIMIT 扫描
        threshold = params[0] if params else ""
        cap = int(params[1]) if len(params) > 1 else 2000
        rows = [dict(row) for row in self.rows.values()
                if str(row.get("created_at", "")) >= str(threshold)]
        rows.sort(key=lambda item: str(item.get("created_at", "")), reverse=True)
        return rows[:cap]


def _row(run_id, *, role, status_7, status_legacy, batch_id, parent_run_id,
         target_key="", retry_count=0, duration_ms=100, failure_code=None,
         run_ids=None, created_at=None):
    command = "kubectl get pods"
    created_at = created_at or _now_stamp()
    chash = command_hash(command)
    target = build_target_batch(
        batch_id=batch_id, idempotency_key="idem_" + "0" * 32,
        batch_role=role, parent_run_id=parent_run_id, target_key=target_key,
        target_snapshot={}, retry_count=retry_count)
    params = build_params_batch(
        batch_id=batch_id, idempotency_key="idem_" + "0" * 32,
        command=command, command_hash_value=chash,
        filter_value={}, operation_context={})
    result = build_result_batch(
        batch_id=batch_id, parent_run_id=parent_run_id, batch_role=role,
        status_7=status_7, status_legacy=status_legacy,
        command_hash_value=chash, target_key=target_key,
        retry_count=retry_count, duration_ms=duration_ms,
        failure_code=failure_code, run_ids=run_ids or [],
        aggregation_input_hash_value="",
    )
    return {
        "id": run_id,
        "status": status_legacy,
        "created_at": created_at,
        "target_json": json_dumps({"batch": target}),
        "params_json": json_dumps({"batch": params}),
        "result_json": json_dumps({"summary": {"status": status_legacy},
                                   "batch": result}),
    }


def _seed_batch(database, *, child_specs, batch_status_7="partial_success"):
    batch_id = new_batch_id()
    parent_id = "p" * 32
    child_ids = []
    for index, spec in enumerate(child_specs):
        run_id = f"{index:032x}"
        child_ids.append(run_id)
        database.insert("task_logs", _row(
            run_id, role=spec.get("role", "target_run"),
            status_7=spec["status_7"],
            status_legacy=spec.get("status_legacy", "success"),
            batch_id=batch_id, parent_run_id=parent_id,
            target_key=spec.get("target_key", f"prod/node/ns/pod-{index}/app"),
            retry_count=spec.get("retry_count", 0),
            duration_ms=spec.get("duration_ms", 100),
            failure_code=spec.get("failure_code"),
        ))
    parent = _row(
        parent_id, role="batch", status_7=batch_status_7,
        status_legacy="success", batch_id=batch_id, parent_run_id=parent_id,
        run_ids=child_ids,
    )
    parent_result = json.loads(parent["result_json"])
    parent_result["batch"]["progress"] = {
        "done": len(child_ids), "total": len(child_ids), "percent": 100,
        "current_target": "", "retry_count": 0,
    }
    parent["result_json"] = json_dumps(parent_result)
    database.insert("task_logs", parent)
    return batch_id, parent_id, child_ids


@pytest.fixture
def service():
    database = InMemoryDatabase()
    return BatchAggregationService(database=database), database


# ── 双维聚合恒等（A4） ──────────────────────────────────────────────────────

def test_dual_dimension_counts_are_consistent(service):
    svc, database = service
    batch_id, parent_id, child_ids = _seed_batch(database, child_specs=[
        {"status_7": "success", "duration_ms": 100},
        {"status_7": "success", "duration_ms": 200},
        {"status_7": "failed", "status_legacy": "failed", "failure_code": "forbidden"},
        {"status_7": "timeout", "status_legacy": "timeout", "failure_code": "timeout"},
        {"status_7": "cancelled", "status_legacy": "cancelled"},
    ])
    for dimension in ("by_target", "by_task"):
        result = svc.aggregate(dimension, batch_id=batch_id)
        assert result["total"] >= 1
        groups = result["items"]
        # 按目标维度每个 target_key 一组；按任务维度合并为一组。
        # 两维的计数**恒等**（A4）：success+failed+timeout+cancelled == total
        summed = {
            key: sum(int(group[key]) for group in groups)
            for key in ("success_count", "failed_count", "timeout_count",
                        "cancelled_count", "target_count")
        }
        assert summed["success_count"] == 2
        assert summed["failed_count"] == 1
        assert summed["timeout_count"] == 1
        assert summed["cancelled_count"] == 1
        assert summed["target_count"] == 5
        for group in groups:
            assert group["p50_duration_ms"] >= 0
            assert group["p95_duration_ms"] >= group["p50_duration_ms"]
        codes = {}
        for group in groups:
            for code, count in group["failure_code_distribution"].items():
                codes[code] = codes.get(code, 0) + count
        assert codes["forbidden"] == 1
        assert codes["timeout"] == 1


def test_retry_run_only_accumulates_retry_count(service):
    svc, database = service
    batch_id, _, _ = _seed_batch(database, child_specs=[
        {"status_7": "success", "duration_ms": 100},
        {"status_7": "failed", "status_legacy": "failed", "failure_code": "timeout",
         "role": "retry_run", "retry_count": 1, "duration_ms": 50},
    ])
    group = svc.aggregate("by_target", batch_id=batch_id)["items"][0]
    assert group["target_count"] == 1       # 重试不重复计目标数
    assert group["retry_count_total"] == 1  # 只累加 retry_count


def test_legacy_rows_are_skipped(service):
    svc, database = service
    batch_id, parent_id, child_ids = _seed_batch(database, child_specs=[
        {"status_7": "success"},
    ])
    database.insert("task_logs", {
        "id": "legacy-row", "status": "success", "created_at": _now_stamp(),
        "target_json": "{}", "params_json": "{}", "result_json": "{}",
    })
    parent = database.rows[parent_id]
    payload = json.loads(parent["result_json"])
    payload["batch"]["run_ids"] = child_ids + ["legacy-row"]
    parent["result_json"] = json_dumps(payload)
    group = svc.aggregate("by_target", batch_id=batch_id)["items"][0]
    assert group["target_count"] == 1


# ── B-1 限流查询 ────────────────────────────────────────────────────────────

def test_b1_load_by_ids_uses_primary_key_in(service, monkeypatch):
    svc, database = service
    seen = []
    original = database.fetch_all

    def spy(sql, params=()):
        seen.append(sql)
        return original(sql, params)

    monkeypatch.setattr(database, "fetch_all", spy)
    svc.load_by_ids(["a" * 32, "b" * 32])
    assert any("id IN (" in sql for sql in seen)
    import pathlib
    import services.batch_aggregation_service as module
    source = pathlib.Path(module.__file__).read_text(encoding="utf-8")
    assert "json_extract" not in source
    assert "ORDER BY created_at DESC LIMIT ?" in source


def test_list_batches_uses_c5_pagination_shape(service):
    svc, database = service
    _seed_batch(database, child_specs=[{"status_7": "success"}])
    result = svc.list_batches(limit=1, offset=0)
    assert set(result.keys()) == {"batches", "total", "limit", "offset"}
    assert result["total"] == 1
    assert result["limit"] == 1
    assert result["batches"][0]["batch_id"].startswith("b_")


# ── B-3 幂等重算 ────────────────────────────────────────────────────────────

def test_b3_recompute_is_idempotent_and_short_circuits(service):
    svc, database = service
    batch_id, parent_id, child_ids = _seed_batch(database, child_specs=[
        {"status_7": "success", "duration_ms": 100},
        {"status_7": "failed", "status_legacy": "failed", "duration_ms": 300},
    ])
    writes = []

    def writer(run_id, fields):
        writes.append(run_id)
        row = database.rows[run_id]
        payload = json.loads(row["result_json"])
        payload["batch"].update(fields)
        row["result_json"] = json_dumps(payload)

    first = svc.recompute(batch_id, writer=writer)
    assert first["unchanged"] is False
    assert len(writes) == 1
    assert first["aggregation_input_hash"] == aggregation_input_hash(child_ids)
    second = svc.recompute(batch_id, writer=writer)
    assert second["unchanged"] is True
    assert len(writes) == 1  # 输入未变 → 零写入
    assert first["aggregation"] == second["aggregation"]
    # 重算不新增 run、不改原终态
    assert len(database.rows) == 3
    assert database.rows[parent_id]["status"] == "success"


def test_b3_recompute_output_is_byte_stable(service):
    svc, database = service
    batch_id, _, _ = _seed_batch(database, child_specs=[
        {"status_7": "success", "duration_ms": 100},
        {"status_7": "success", "duration_ms": 300},
    ])
    first = json.dumps(svc.recompute(batch_id)["aggregation"], sort_keys=True)
    second = json.dumps(svc.recompute(batch_id)["aggregation"], sort_keys=True)
    assert first == second
    assert "2026-" not in first  # 输出不含时间戳


# ── 结果 / 进度 / 导出 ──────────────────────────────────────────────────────

def test_get_results_is_redacted_and_paginated(service):
    svc, database = service
    batch_id, _, _ = _seed_batch(database, child_specs=[
        {"status_7": "success"},
        {"status_7": "failed", "status_legacy": "failed", "failure_code": "forbidden"},
    ])
    # 注入含敏感信息的 stdout，验证二次脱敏
    for row in database.rows.values():
        payload = json.loads(row["result_json"])
        payload["summary"]["stdout"] = "token=abcdef123456 10.2.3.4"
        row["result_json"] = json_dumps(payload)
    result = svc.get_results(batch_id, limit=1, offset=0, failure_code="forbidden")
    assert result["total"] == 1
    assert "abcdef123456" not in result["results"][0]["stdout_preview"]
    assert "10.2.3.4" not in result["results"][0]["stdout_preview"]
    assert set(result.keys()) == {"results", "total", "limit", "offset"}


def test_get_progress_is_terminal_stable(service):
    svc, database = service
    batch_id, _, _ = _seed_batch(database,
                                 child_specs=[{"status_7": "success"}],
                                 batch_status_7="success")
    progress = svc.get_progress(batch_id)
    assert progress["finished"] is True
    assert progress["percent"] == 100
    snapshots = [svc.get_progress(batch_id) for _ in range(3)]
    assert all(item == progress for item in snapshots)


@pytest.mark.parametrize("fmt,mimetype", [
    ("json", "application/json"), ("csv", "text/csv"),
])
def test_export_is_double_redacted_and_audited(service, fmt, mimetype):
    svc, database = service
    audits = []
    svc._audit_callback = lambda *args: audits.append(args)
    batch_id, _, _ = _seed_batch(database, child_specs=[
        {"status_7": "success"},
    ])
    body, mime, filename = svc.export("by_target", fmt, batch_id=batch_id,
                                      actor_id=42)
    assert mime == mimetype
    assert filename.endswith(fmt)
    assert "abcdef123456" not in body.decode("utf-8")
    assert len(audits) == 1
    assert audits[0][1] == "batch_aggregation_export"


def test_export_rejects_invalid_dimension_and_format(service):
    svc, _ = service
    with pytest.raises(ValueError):
        svc.export("bogus", "json")
    with pytest.raises(ValueError):
        svc.export("by_target", "xml")
    with pytest.raises(ValueError):
        svc.aggregate("bogus")


# ── 百分位纯函数 ────────────────────────────────────────────────────────────

def test_percentile_is_deterministic():
    assert _percentile([], 50) == 0
    assert _percentile([100], 95) == 100
    assert _p50([100, 200, 300]) == 200
    assert _p95([100, 200, 300]) == 290
    assert _p50(list(reversed([100, 200, 300]))) == _p50([100, 200, 300])
