#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""K8s 远程批量操作：应用层双维聚合服务（架构设计 §4.4 / §4.6 / §5.1 E-09~E-11）。

方案 B 零 DDL：聚合**全部在应用层**完成，不新增表、不做新表 SQL ``GROUP BY``。

B-1 限流：父记录 ``result_json.batch.run_ids[]`` 是锚点 → 子 run 走主键
``WHERE id IN (...)``；批次列表走 ``created_at`` 时间窗 + 扫描上限 +
应用层过滤。**禁止**以 JSON 内字段的 SQL 提取函数作为无时间窗的主过滤条件。

B-3 幂等：重算是纯函数（输入有序、遍历稳定、输出不含时间戳/随机值），
以 ``aggregation_input_hash`` 短路；只读子 run + 覆写父记录同一行，
绝不新增 run、不改原终态、不写 ``task_logs.status``。
"""
from __future__ import annotations

import csv
import io
import json
import logging
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Tuple

from services.batch_contracts import (
    DEFAULT_LIMIT, DEFAULT_WINDOW_DAYS, MAX_LIMIT, SCAN_CAP,
    aggregation_input_hash, json_loads, read_batch_semantics,
)
from services.batch_redaction import (
    assert_no_leaks, redact_output, scan_payload_never_leak,
)

log = logging.getLogger(__name__)


def _p50(values: List[int]) -> int:
    return _percentile(values, 50)


def _p95(values: List[int]) -> int:
    return _percentile(values, 95)


def _percentile(values: List[int], percent: int) -> int:
    """确定性百分位（就近向上取整，纯函数、不依赖随机/当前时间）。"""
    if not values:
        return 0
    ordered = sorted(int(value) for value in values)
    if len(ordered) == 1:
        return ordered[0]
    rank = (percent / 100.0) * (len(ordered) - 1)
    lower = int(rank)
    upper = min(lower + 1, len(ordered) - 1)
    weight = rank - lower
    return int(round(ordered[lower] * (1 - weight) + ordered[upper] * weight))


def _window_start(window_days: int) -> str:
    days = max(1, min(int(window_days or DEFAULT_WINDOW_DAYS), 365))
    moment = datetime.now(timezone.utc) - timedelta(days=days)
    return moment.isoformat(timespec="seconds").replace("+00:00", "Z")


def _bounded_limit(limit: Any) -> int:
    try:
        value = int(limit)
    except (TypeError, ValueError):
        value = DEFAULT_LIMIT
    return max(1, min(value, MAX_LIMIT))


def _bounded_offset(offset: Any) -> int:
    try:
        return max(0, int(offset))
    except (TypeError, ValueError):
        return 0


class BatchAggregationService:
    """双维聚合 / B-1 限流查询 / B-3 幂等重算 / 分页 / 脱敏导出。"""

    def __init__(self, database: Any = None,
                 audit_callback: Optional[Callable[..., None]] = None):
        self._database = database
        self._audit_callback = audit_callback

    @property
    def database(self) -> Any:
        if self._database is None:
            from models.db import db
            self._database = db
        return self._database

    # ── B-1 限流查询 ─────────────────────────────────────────────────────────

    def load_by_ids(self, run_ids: Iterable[str]) -> List[Dict[str, Any]]:
        """主键 ``id IN (...)`` 命中，零全表扫描。"""
        ids = [str(item) for item in run_ids if item]
        if not ids:
            return []
        rows: List[Dict[str, Any]] = []
        # SQLite 变量上限保护：分批查询，每批 <= 400
        for start in range(0, len(ids), 400):
            chunk = ids[start:start + 400]
            placeholders = ",".join("?" for _ in chunk)
            sql = (f"SELECT * FROM task_logs WHERE id IN ({placeholders}) "
                   "ORDER BY created_at")
            rows.extend(self.database.fetch_all(sql, tuple(chunk)) or [])
        return [dict(row) for row in rows]

    def scan_recent(self, window_days: int = DEFAULT_WINDOW_DAYS,
                    scan_cap: int = SCAN_CAP) -> List[Dict[str, Any]]:
        """时间窗 + 扫描上限（唯一允许的全表近似形态，B-1）。"""
        cap = max(1, min(int(scan_cap or SCAN_CAP), SCAN_CAP))
        sql = ("SELECT * FROM task_logs WHERE created_at >= ? "
               "ORDER BY created_at DESC LIMIT ?")
        rows = self.database.fetch_all(sql, (_window_start(window_days), cap)) or []
        return [dict(row) for row in rows]

    def find_parent_row(self, batch_id: str,
                        window_days: int = DEFAULT_WINDOW_DAYS) -> Optional[Dict[str, Any]]:
        """按 ``batch_id`` 找父记录：时间窗扫描 + 应用层过滤（无专用索引）。"""
        for row in self.scan_recent(window_days):
            sem = read_batch_semantics(row)
            if sem.is_batch and sem.batch_role == "batch" and sem.batch_id == batch_id:
                return row
        return None

    def find_by_idempotency_key(self, idempotency_key: str,
                                window_days: int = DEFAULT_WINDOW_DAYS) -> Optional[Dict[str, Any]]:
        """进程重启后按幂等键从 DB 恢复既有终态（TC-15）。"""
        for row in self.scan_recent(window_days):
            sem = read_batch_semantics(row)
            if (sem.is_batch and sem.batch_role == "batch"
                    and sem.idempotency_key == idempotency_key):
                return row
        return None

    def list_batches(self, limit: Any = DEFAULT_LIMIT, offset: Any = 0,
                     window_days: int = DEFAULT_WINDOW_DAYS) -> Dict[str, Any]:
        """E-03 批次列表：``{batches,total,limit,offset}``（C5 分页形状）。"""
        bounded_limit = _bounded_limit(limit)
        bounded_offset = _bounded_offset(offset)
        parents = []
        for row in self.scan_recent(window_days):
            sem = read_batch_semantics(row)
            if sem.is_batch and sem.batch_role == "batch":
                parents.append({
                    "batch_id": sem.batch_id,
                    "parent_run_id": sem.run_id,
                    "status_7": sem.status_7,
                    "status_legacy": sem.legacy_status,
                    "total": int(sem.progress.get("total", 0)),
                    "done": int(sem.progress.get("done", 0)),
                    "created_at": str(row.get("created_at") or ""),
                    "finished_at": sem.finished_at,
                })
        total = len(parents)
        page = parents[bounded_offset:bounded_offset + bounded_limit]
        return {"batches": page, "total": total,
                "limit": bounded_limit, "offset": bounded_offset}

    # ── 批次详情 / 进度 / 逐目标结果 ──────────────────────────────────────────

    def get_batch_detail(self, batch_id: str) -> Optional[Dict[str, Any]]:
        """E-04 批次详情（含 ``summary`` / ``progress`` / 双维小计）。"""
        parent = self.find_parent_row(batch_id)
        if parent is None:
            return None
        sem = read_batch_semantics(parent)
        rows = self.load_by_ids(sem.run_ids)
        by_target, by_task = self._compute_dual(sem.run_ids, rows)
        summary = self._summary(sem.run_ids, rows)
        return {
            "batch_id": batch_id,
            "parent_run_id": sem.run_id,
            "status_7": sem.status_7,
            "summary": summary,
            "progress": dict(sem.progress),
            "by_target_summary": self._compact(by_target),
            "by_task_summary": self._compact(by_task),
            "created_at": str(parent.get("created_at") or ""),
            "finished_at": sem.finished_at,
        }

    def get_progress(self, batch_id: str) -> Optional[Dict[str, Any]]:
        """E-05 进度（2 秒轮询数据源；终态后值恒定）。"""
        parent = self.find_parent_row(batch_id)
        if parent is None:
            return None
        sem = read_batch_semantics(parent)
        progress = dict(sem.progress)
        return {
            "done": int(progress.get("done", 0)),
            "total": int(progress.get("total", 0)),
            "percent": int(progress.get("percent", 0)),
            "current_target": str(progress.get("current_target", "")),
            "retry_count": int(progress.get("retry_count", 0)),
            "status_7": sem.status_7,
            "finished": sem.status_7 in {
                "success", "partial_success", "failed", "timeout",
                "cancelled", "interrupted",
            },
        }

    def get_results(self, batch_id: str, limit: Any = DEFAULT_LIMIT,
                    offset: Any = 0, status: str = "",
                    failure_code: str = "") -> Optional[Dict[str, Any]]:
        """E-06 逐目标结果（**全部脱敏**）。"""
        parent = self.find_parent_row(batch_id)
        if parent is None:
            return None
        sem = read_batch_semantics(parent)
        rows = self.load_by_ids(sem.run_ids)
        items: List[Dict[str, Any]] = []
        for row in rows:
            item_sem = read_batch_semantics(row)
            if not item_sem.is_batch:
                continue
            if status and item_sem.status_7 != status:
                continue
            if failure_code and item_sem.failure_code != failure_code:
                continue
            payload = json_loads(row.get("result_json")) or {}
            summary = payload.get("summary") if isinstance(payload.get("summary"), dict) else {}
            log_ref = payload.get("log_ref") if isinstance(payload.get("log_ref"), dict) else {}
            items.append({
                "run_id": item_sem.run_id,
                "target_key": item_sem.target_key or "",
                "status_7": item_sem.status_7,
                "failure_code": item_sem.failure_code,
                "retryable": item_sem.retryable,
                "retry_count": item_sem.retry_count,
                "duration_ms": item_sem.duration_ms,
                "stdout_preview": redact_output(summary.get("stdout", "")),
                "stderr_preview": redact_output(summary.get("stderr", "")),
                "log_ref": redact_output(log_ref.get("path", "")),
                "audit_ref": redact_output(item_sem.operation_context.get("audit_ref", "")),
            })
        bounded_limit = _bounded_limit(limit)
        bounded_offset = _bounded_offset(offset)
        total = len(items)
        page = items[bounded_offset:bounded_offset + bounded_limit]
        return {"results": page, "total": total,
                "limit": bounded_limit, "offset": bounded_offset}

    # ── 双维聚合（纯函数核心） ────────────────────────────────────────────────

    def _compute_dual(self, run_ids: Iterable[str],
                      rows: List[Dict[str, Any]]) -> Tuple[Dict[str, Any], Dict[str, Any]]:
        """按目标 / 按任务双维聚合；重试子 run 只累加 retry_count 不计目标数。"""
        by_target: Dict[str, Any] = {}
        by_task: Dict[str, Any] = {}
        ordered_ids = sorted(str(item) for item in run_ids)
        index = {str(row.get("id")): row for row in rows}
        for run_id in ordered_ids:  # 排序稳定，输出不含时间戳/随机值 → 字节级幂等
            row = index.get(run_id)
            if row is None:
                continue
            sem = read_batch_semantics(row)
            if not sem.is_batch:
                continue  # 兼容旧记录：跳过，不参与批次双维计数
            if sem.batch_role == "retry_run":
                # 只累加 retry_count，绝不重复计入目标数
                for bucket in (by_target, by_task):
                    for value in bucket.values():
                        value["retry_count_total"] = int(value.get("retry_count_total", 0)) + sem.retry_count
                continue

            target_key = sem.aggregation.get("by_target_key") or sem.target_key or sem.run_id
            task_key = sem.aggregation.get("by_task_key") or "unknown"
            for bucket, key in ((by_target, target_key), (by_task, task_key)):
                group = bucket.setdefault(key, self._empty_group(key))
                self._accumulate(group, sem)

        for group in by_target.values():
            self._finalize(group)
        for group in by_task.values():
            self._finalize(group)
        # 按任务维度补齐语义字段
        for key, group in by_task.items():
            parts = str(key).split(":")
            group["command_hash"] = parts[0] if parts else ""
            group["execution_source"] = parts[1] if len(parts) > 1 else ""
            group["batch_id"] = parts[2] if len(parts) > 2 else ""
        return by_target, by_task

    @staticmethod
    def _empty_group(key: str) -> Dict[str, Any]:
        return {
            "group_key": key,
            "target_count": 0,
            "success_count": 0,
            "failed_count": 0,
            "timeout_count": 0,
            "cancelled_count": 0,
            "skipped_count": 0,
            "in_progress_count": 0,
            "partial_success_batches": 0,
            "retry_count_total": 0,
            "durations": [],
            "failure_code_distribution": {},
            "log_refs": [],
            "recent_runs": [],
            "last_status": "pending",
        }

    @staticmethod
    def _accumulate(group: Dict[str, Any], sem: Any) -> None:
        group["target_count"] = int(group["target_count"]) + 1
        status = sem.status_7
        counter = {
            "success": "success_count",
            "failed": "failed_count",
            "timeout": "timeout_count",
            "cancelled": "cancelled_count",
            "running": "in_progress_count",
            "pending": "in_progress_count",
            "interrupted": "failed_count",
            "partial_success": "partial_success_batches",
        }.get(status)
        if counter:
            group[counter] = int(group[counter]) + 1
        group["last_status"] = status
        group["retry_count_total"] = int(group["retry_count_total"]) + sem.retry_count
        group["durations"].append(int(sem.duration_ms))
        if sem.failure_code:
            dist = group["failure_code_distribution"]
            dist[sem.failure_code] = int(dist.get(sem.failure_code, 0)) + 1
        if sem.run_id:
            group["recent_runs"].append(sem.run_id)
            group["recent_runs"] = group["recent_runs"][-5:]
        if sem.legacy_status:
            group["log_refs"].append(f"run:{sem.run_id}")

    @staticmethod
    def _finalize(group: Dict[str, Any]) -> None:
        durations: List[int] = group.pop("durations")
        group["total_duration_ms"] = int(sum(durations))
        group["avg_duration_ms"] = int(sum(durations) / len(durations)) if durations else 0
        group["p50_duration_ms"] = _p50(durations)
        group["p95_duration_ms"] = _p95(durations)
        total = max(1, int(group["target_count"]))
        group["success_rate"] = round(int(group["success_count"]) / total, 4)

    @staticmethod
    def _summary(run_ids: Iterable[str], rows: List[Dict[str, Any]]) -> Dict[str, int]:
        counts = {"success": 0, "failed": 0, "skipped": 0, "in_progress": 0}
        index = {str(row.get("id")): row for row in rows}
        for run_id in sorted(str(item) for item in run_ids):
            row = index.get(run_id)
            if row is None:
                continue
            sem = read_batch_semantics(row)
            if not sem.is_batch or sem.batch_role == "retry_run":
                continue
            if sem.status_7 == "success":
                counts["success"] += 1
            elif sem.status_7 in ("failed", "timeout", "cancelled", "interrupted"):
                counts["failed"] += 1
            elif sem.status_7 == "partial_success":
                counts["skipped"] += 1
            else:
                counts["in_progress"] += 1
        return counts

    @staticmethod
    def _compact(groups: Mapping[str, Any]) -> List[Dict[str, Any]]:
        return [dict(value) for _, value in sorted(groups.items())]

    # ── E-09 聚合查询 ────────────────────────────────────────────────────────

    def aggregate(self, dimension: str, batch_id: str = "",
                  window_days: int = DEFAULT_WINDOW_DAYS,
                  limit: Any = DEFAULT_LIMIT, offset: Any = 0) -> Dict[str, Any]:
        """按目标 / 按任务双维查询，沿用 C5 ``{items,total,limit,offset}``。"""
        if dimension not in ("by_target", "by_task"):
            raise ValueError("dimension 非法，仅支持 by_target / by_task")
        bounded_limit = _bounded_limit(limit)
        bounded_offset = _bounded_offset(offset)

        if batch_id:
            parent = self.find_parent_row(batch_id)
            if parent is None:
                return {"items": [], "total": 0,
                        "limit": bounded_limit, "offset": bounded_offset}
            parents = [parent]
        else:
            parents = [row for row in self.scan_recent(window_days)
                       if read_batch_semantics(row).batch_role == "batch"]

        merged: Dict[str, Dict[str, Any]] = {}
        for parent in parents:
            sem = read_batch_semantics(parent)
            rows = self.load_by_ids(sem.run_ids)
            by_target, by_task = self._compute_dual(sem.run_ids, rows)
            source = by_target if dimension == "by_target" else by_task
            for key, group in source.items():
                target = merged.setdefault(key, self._empty_group(key))
                for field in ("target_count", "success_count", "failed_count",
                              "timeout_count", "cancelled_count", "skipped_count",
                              "in_progress_count", "partial_success_batches",
                              "retry_count_total"):
                    target[field] = int(target[field]) + int(group[field])
                target["durations"] = target["durations"] + group.get("durations", [])
                target["last_status"] = group["last_status"]
                target["log_refs"] = (target["log_refs"] + group["log_refs"])[-10:]
                target["recent_runs"] = (target["recent_runs"] + group["recent_runs"])[-5:]
                for code, count in group["failure_code_distribution"].items():
                    dist = target["failure_code_distribution"]
                    dist[code] = int(dist.get(code, 0)) + int(count)
        for group in merged.values():
            self._finalize(group)
        items = self._compact(merged)
        total = len(items)
        page = items[bounded_offset:bounded_offset + bounded_limit]
        return {"items": page, "total": total,
                "limit": bounded_limit, "offset": bounded_offset}

    # ── E-10 B-3 幂等重算 ───────────────────────────────────────────────────

    def recompute(self, batch_id: str,
                  writer: Optional[Callable[[str, Dict[str, Any]], None]] = None
                  ) -> Optional[Dict[str, Any]]:
        """纯函数重算 + ``aggregation_input_hash`` 短路（零写入）。

        ``writer`` 由编排器的**单一写入者**注入；重算只读子 run + 覆写父记录
        同一行的 ``result_json.batch.aggregation``，不新增 run、不改终态。
        """
        parent = self.find_parent_row(batch_id)
        if parent is None:
            return None
        sem = read_batch_semantics(parent)
        run_ids = sorted(sem.run_ids)
        input_hash = aggregation_input_hash(run_ids)
        if sem.aggregation_input_hash == input_hash and sem.aggregation_cached is not None:
            return {
                "batch_id": batch_id,
                "aggregation_input_hash": input_hash,
                "unchanged": True,
                "aggregation": sem.aggregation_cached,
            }
        rows = self.load_by_ids(run_ids)
        by_target, by_task = self._compute_dual(run_ids, rows)
        aggregation = {"by_target": by_target, "by_task": by_task}
        if writer is not None:
            writer(sem.run_id, {
                "aggregation": aggregation,
                "aggregation_input_hash": input_hash,
                "aggregation_cached": aggregation,
            })
        return {
            "batch_id": batch_id,
            "aggregation_input_hash": input_hash,
            "unchanged": False,
            "aggregation": aggregation,
        }

    # ── E-11 脱敏导出（二次脱敏 + 写审计） ────────────────────────────────────

    def export(self, dimension: str, fmt: str = "json", batch_id: str = "",
               actor_id: Any = None) -> Tuple[bytes, str, str]:
        """返回 ``(payload_bytes, mimetype, filename)``。"""
        if dimension not in ("by_target", "by_task"):
            raise ValueError("dimension 非法，仅支持 by_target / by_task")
        if fmt not in ("json", "csv"):
            raise ValueError("format 非法，仅支持 json / csv")
        result = self.aggregate(dimension, batch_id=batch_id,
                                limit=MAX_LIMIT, offset=0)
        items = result["items"]
        # 二次脱敏：导出前对全部字段再跑一遍，确保「绝不外泄」命中率 0
        safe_items = []
        for item in items:
            safe = {}
            for key, value in item.items():
                if isinstance(value, str):
                    safe[key] = redact_output(value)
                elif isinstance(value, (list, dict)):
                    safe[key] = json.loads(json.dumps(value, ensure_ascii=False))
                else:
                    safe[key] = value
            safe_items.append(safe)
        assert_no_leaks(safe_items, context="batch_export")

        if fmt == "json":
            body = json.dumps({"items": safe_items, "total": result["total"]},
                              ensure_ascii=False).encode("utf-8")
            mimetype = "application/json"
            extension = "json"
        else:
            buffer = io.StringIO()
            fieldnames = sorted({key for item in safe_items for key in item})
            writer = csv.DictWriter(buffer, fieldnames=fieldnames or ["group_key"])
            writer.writeheader()
            for item in safe_items:
                writer.writerow({key: json.dumps(value, ensure_ascii=False)
                                 if isinstance(value, (list, dict)) else value
                                 for key, value in item.items()})
            body = buffer.getvalue().encode("utf-8")
            mimetype = "text/csv"
            extension = "csv"
        if self._audit_callback is not None:
            self._audit_callback(actor_id, "batch_aggregation_export", "batch",
                                 batch_id or "all", redact_output(
                                     f"dimension={dimension} format={fmt} rows={len(safe_items)}"))
        return body, mimetype, f"batch-{dimension}.{extension}"


__all__ = ["BatchAggregationService", "_p50", "_p95", "_percentile"]
