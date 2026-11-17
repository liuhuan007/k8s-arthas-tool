#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""K8s 远程批量操作：JSON 契约与常量基座（方案 B 零 DDL）。

本模块是批次语义的**唯一契约定义位置**（架构设计 §11 共享知识）。批次语义
只编码进 ``task_logs`` 既有三列 ``target_json`` / ``params_json`` /
``result_json`` 的独立命名空间 ``batch``；不新增表、不新增列、不执行任何
DDL、不 bump ``schema_version``。

约定：
- 三列既有顶层键（``source_snapshot`` / ``execution_source`` /
  ``agent_context`` / ``summary`` / ``exit_code`` / ``artifact_refs`` /
  ``log_ref``）一律保留原样；``batch`` 是**唯一新增顶层键**。
- 读侧严格校验 ``contract_version == "1.0"``；旧记录一律降级为单目标，
  不抛异常（兼容 ``task_logs_archive`` 同构表）。
"""
from __future__ import annotations

import hashlib
import json
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Dict, Iterable, List, Mapping, Optional

# ── 契约常量 ────────────────────────────────────────────────────────────────

BATCH_CONTRACT_VERSION: str = "1.0"
BATCH_NAMESPACE: str = "batch"
LOG_PREFIX: str = "[batch]"

BATCH_ROLES: tuple[str, ...] = ("batch", "target_run", "retry_run")
STATUS_7: tuple[str, ...] = (
    "pending", "running", "success", "partial_success",
    "failed", "timeout", "cancelled", "interrupted",
)
FAILURE_CODES: tuple[str, ...] = (
    "target_not_found", "forbidden", "connection_lost", "timeout",
    "credential_invalid", "cancelled", "unsupported", "unknown",
)
RESOURCE_TYPES: tuple[str, ...] = (
    "pod", "deployment", "statefulset", "daemonset", "node",
)
TASK_TYPES: tuple[str, ...] = ("remote_command", "tool_distribute")
FILTER_DIMENSIONS: tuple[str, ...] = (
    "node", "namespace", "pod", "label_selector", "name_pattern", "resource_type",
)

# ``task_logs.status`` 既有取值集合（只读复核：task_center.py 实际写入
# success/failed/timeout/cancelled/running/pending；绝不写入新枚举值）。
LEGACY_STATUS_VALUES: frozenset[str] = frozenset({
    "pending", "running", "success", "failed", "timeout", "cancelled",
})

# 运行期默认值（架构设计 §12 D-01 / PRD §5.1）
DEFAULT_TIMEOUT_SECONDS: int = 60
DEFAULT_BATCH_TOTAL_TIMEOUT_SECONDS: int = 900
DEFAULT_CONCURRENCY: int = 8  # 仅记录值，绝不作为限流配额
DEFAULT_WINDOW_DAYS: int = 7
DEFAULT_LIMIT: int = 50
MAX_LIMIT: int = 200
SCAN_CAP: int = 2000
RUN_IDS_CAP: int = 500
DEFAULT_TARGET_LIMIT: int = 200
MAX_TARGET_LIMIT: int = 500

# 批次数值字段的默认值（读侧缺键兜底）
_EMPTY_FILTER: Dict[str, Any] = {
    "node": [], "namespace": [], "pod": [], "label_selector": "",
    "name_pattern": "", "resource_type": "pod",
}
_EMPTY_OPERATION_CONTEXT: Dict[str, Any] = {
    "actor": "", "cluster_ref": "", "connection_snapshot_ref": "",
    "capability_snapshot_ref": "", "audit_ref": "", "risk_level": "low",
}
_EMPTY_PROGRESS: Dict[str, Any] = {
    "done": 0, "total": 0, "percent": 0, "current_target": "", "retry_count": 0,
}
_EMPTY_AGGREGATION: Dict[str, Any] = {"by_target_key": "", "by_task_key": ""}


# ── 通用工具 ────────────────────────────────────────────────────────────────

def utc_now_iso() -> str:
    """返回 ISO 8601 UTC 时间字符串（``...Z``）。"""
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def json_loads(value: Any, default: Any = None) -> Any:
    """容错 JSON 解析：损坏 / 非 dict / None 一律返回 default，绝不抛异常。"""
    if isinstance(value, (dict, list)):
        return value
    if value is None or value == "":
        return {} if default is None else default
    try:
        parsed = json.loads(value)
    except (TypeError, ValueError, json.JSONDecodeError):
        return {} if default is None else default
    return parsed


def json_dumps(value: Any) -> str:
    """稳定序列化（供三列 JSON 落库使用）。"""
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=True)


def _as_dict(value: Any) -> Dict[str, Any]:
    parsed = json_loads(value)
    return dict(parsed) if isinstance(parsed, dict) else {}


def _as_list(value: Any) -> List[Any]:
    parsed = json_loads(value)
    return list(parsed) if isinstance(parsed, list) else []


# ── 键生成规则（架构设计 §4.2.5，集中实现于此） ──────────────────────────────

def new_batch_id() -> str:
    """``"b_" + uuid4().hex``，全批次唯一。"""
    return "b_" + uuid.uuid4().hex


def command_hash(redacted_command: str) -> str:
    """``sha256(脱敏后 command 的 UTF-8)[:16]``。"""
    digest = hashlib.sha256((redacted_command or "").encode("utf-8")).hexdigest()
    return digest[:16]


def new_target_key(cluster: str, node: str, namespace: str,
                   pod: str, container: str) -> str:
    """``<cluster>/<node>/<namespace>/<pod>/<container>``，node 缺省为 ``-``。"""
    return "/".join((
        str(cluster or "-"), str(node or "-"), str(namespace or "-"),
        str(pod or "-"), str(container or "-"),
    ))


def new_idempotency_key(*, actor_id: Any, cluster_ref: str,
                        target_keys: Iterable[str], command_hash_value: str,
                        execution_source: str) -> str:
    """``"idem_" + sha256(actor|cluster|sorted(target_keys)|command_hash|source|version)[:32]``。

    ``target_keys`` 必须 ``sorted``，保证目标顺序无关（TC-15 / C-09）。
    """
    keys = sorted(str(key) for key in target_keys)
    material = "|".join((
        str(actor_id or ""), str(cluster_ref or ""), ",".join(keys),
        str(command_hash_value or ""), str(execution_source or ""),
        BATCH_CONTRACT_VERSION,
    ))
    return "idem_" + hashlib.sha256(material.encode("utf-8")).hexdigest()[:32]


def by_task_key(command_hash_value: str, execution_source: str, batch_id: str) -> str:
    """按任务维度的分组键。"""
    return f"{command_hash_value}:{execution_source}:{batch_id}"


def aggregation_input_hash(run_ids: Iterable[str]) -> str:
    """``sha256(",".join(sorted(run_ids)))[:32]``，B-3 幂等重算短路键。"""
    material = ",".join(sorted(str(run_id) for run_id in run_ids))
    return hashlib.sha256(material.encode("utf-8")).hexdigest()[:32]


# ── 兼容读模型 ──────────────────────────────────────────────────────────────

@dataclass
class BatchSemantics:
    """三列 ``batch`` 命名空间的合并视图（读侧容错模型）。

    旧单目标记录（无 ``batch`` / 版本不匹配 / JSON 损坏）一律返回
    ``is_batch=False``，聚合服务据此跳过，C5 ``/api/tasks/runs`` 零破坏。
    """
    is_batch: bool = False
    run_id: str = ""
    legacy_status: str = ""
    contract_version: str = ""
    batch_id: str = ""
    batch_role: str = ""
    parent_run_id: Optional[str] = None
    idempotency_key: str = ""
    target_key: Optional[str] = None
    target_snapshot: Optional[Dict[str, Any]] = None
    retry_count: int = 0
    # params_json.batch
    command: str = ""
    command_hash: str = ""
    cwd: str = ""
    container: str = ""
    timeout_seconds: int = DEFAULT_TIMEOUT_SECONDS
    batch_total_timeout_seconds: int = DEFAULT_BATCH_TOTAL_TIMEOUT_SECONDS
    concurrency: int = DEFAULT_CONCURRENCY
    filter: Dict[str, Any] = field(default_factory=lambda: dict(_EMPTY_FILTER))
    operation_context: Dict[str, Any] = field(default_factory=lambda: dict(_EMPTY_OPERATION_CONTEXT))
    requires_confirm: bool = False
    progress: Dict[str, Any] = field(default_factory=lambda: dict(_EMPTY_PROGRESS))
    # result_json.batch
    status_7: str = "pending"
    status_legacy: str = "pending"
    failure_code: Optional[str] = None
    failure_message: str = ""
    retryable: bool = False
    duration_ms: int = 0
    started_at: str = ""
    finished_at: str = ""
    execution_source: str = "inline_script"
    aggregation: Dict[str, Any] = field(default_factory=lambda: dict(_EMPTY_AGGREGATION))
    aggregation_input_hash: str = ""
    aggregation_cached: Optional[Dict[str, Any]] = None
    run_ids: List[str] = field(default_factory=list)


def read_batch_semantics(row: Mapping[str, Any]) -> BatchSemantics:
    """从一条 ``task_logs``（或同构 ``task_logs_archive``）行读批次语义。

    合并顺序：``target_json.batch`` → ``params_json.batch`` →
    ``result_json.batch``；缺键用默认值兜底，旧版记录平滑降级。
    """
    source = dict(row or {})
    run_id = str(source.get("id") or "")
    legacy_status = str(source.get("status") or "")

    target = _as_dict(source.get("target_json"))
    params = _as_dict(source.get("params_json"))
    result = _as_dict(source.get("result_json"))
    batch_target = target.get(BATCH_NAMESPACE)

    if (not isinstance(batch_target, dict)
            or batch_target.get("contract_version") != BATCH_CONTRACT_VERSION
            or not batch_target.get("batch_id")):
        return BatchSemantics(is_batch=False, run_id=run_id,
                              legacy_status=legacy_status)

    merged: Dict[str, Any] = dict(batch_target)
    params_batch = params.get(BATCH_NAMESPACE)
    if isinstance(params_batch, dict):
        merged.update(params_batch)
    result_batch = result.get(BATCH_NAMESPACE)
    if isinstance(result_batch, dict):
        merged.update(result_batch)

    def _str(key: str, default: str = "") -> str:
        value = merged.get(key, default)
        return str(value) if value is not None else default

    def _int(key: str, default: int = 0) -> int:
        try:
            return int(merged.get(key, default))
        except (TypeError, ValueError):
            return default

    def _optional_str(key: str) -> Optional[str]:
        value = merged.get(key)
        return str(value) if isinstance(value, str) and value else None

    def _dict(key: str, default: Dict[str, Any]) -> Dict[str, Any]:
        value = merged.get(key)
        if isinstance(value, dict):
            combined = dict(default)
            combined.update(value)
            return combined
        return dict(default)

    run_ids_raw = merged.get("run_ids")
    run_ids = [str(item) for item in run_ids_raw] if isinstance(run_ids_raw, list) else []
    cached = merged.get("aggregation_cached")

    return BatchSemantics(
        is_batch=True,
        run_id=run_id,
        legacy_status=legacy_status,
        contract_version=_str("contract_version", BATCH_CONTRACT_VERSION),
        batch_id=_str("batch_id"),
        batch_role=_str("batch_role"),
        parent_run_id=_optional_str("parent_run_id"),
        idempotency_key=_str("idempotency_key"),
        target_key=_optional_str("target_key"),
        target_snapshot=merged.get("target_snapshot") if isinstance(merged.get("target_snapshot"), dict) else None,
        retry_count=_int("retry_count", 0),
        command=_str("command"),
        command_hash=_str("command_hash"),
        cwd=_str("cwd"),
        container=_str("container"),
        timeout_seconds=_int("timeout_seconds", DEFAULT_TIMEOUT_SECONDS),
        batch_total_timeout_seconds=_int("batch_total_timeout_seconds", DEFAULT_BATCH_TOTAL_TIMEOUT_SECONDS),
        concurrency=_int("concurrency", DEFAULT_CONCURRENCY),
        filter=_dict("filter", _EMPTY_FILTER),
        operation_context=_dict("operation_context", _EMPTY_OPERATION_CONTEXT),
        requires_confirm=bool(merged.get("requires_confirm", False)),
        progress=_dict("progress", _EMPTY_PROGRESS),
        status_7=_str("status_7", "pending"),
        status_legacy=_str("status_legacy", legacy_status or "pending"),
        failure_code=_optional_str("failure_code"),
        failure_message=_str("failure_message"),
        retryable=bool(merged.get("retryable", False)),
        duration_ms=_int("duration_ms", 0),
        started_at=_str("started_at"),
        finished_at=_str("finished_at"),
        execution_source=_str("execution_source", "inline_script"),
        aggregation=_dict("aggregation", _EMPTY_AGGREGATION),
        aggregation_input_hash=_str("aggregation_input_hash"),
        aggregation_cached=dict(cached) if isinstance(cached, dict) else None,
        run_ids=run_ids,
    )


# ── 构造器（保证三处 batch 命名空间字段一致） ─────────────────────────────────

def build_target_batch(*, batch_id: str, idempotency_key: str,
                       batch_role: str = "batch",
                       parent_run_id: Optional[str] = None,
                       target_key: Optional[str] = None,
                       target_snapshot: Optional[Dict[str, Any]] = None,
                       retry_count: int = 0) -> Dict[str, Any]:
    """构造 ``target_json.batch`` 命名空间。"""
    return {
        "contract_version": BATCH_CONTRACT_VERSION,
        "batch_id": batch_id,
        "batch_role": batch_role,
        "parent_run_id": parent_run_id,
        "idempotency_key": idempotency_key,
        "target_key": target_key,
        "target_snapshot": target_snapshot,
        "retry_count": int(retry_count),
    }


def build_params_batch(*, batch_id: str, idempotency_key: str,
                       command: str, command_hash_value: str,
                       filter_value: Dict[str, Any],
                       operation_context: Dict[str, Any],
                       timeout_seconds: int = DEFAULT_TIMEOUT_SECONDS,
                       batch_total_timeout_seconds: int = DEFAULT_BATCH_TOTAL_TIMEOUT_SECONDS,
                       concurrency: int = DEFAULT_CONCURRENCY,
                       cwd: str = "", container: str = "",
                       requires_confirm: bool = False,
                       progress: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """构造 ``params_json.batch`` 命名空间（命令必须是**脱敏后**值）。"""
    merged_filter = dict(_EMPTY_FILTER)
    merged_filter.update(filter_value or {})
    merged_context = dict(_EMPTY_OPERATION_CONTEXT)
    merged_context.update(operation_context or {})
    merged_progress = dict(_EMPTY_PROGRESS)
    merged_progress.update(progress or {})
    return {
        "contract_version": BATCH_CONTRACT_VERSION,
        "batch_id": batch_id,
        "idempotency_key": idempotency_key,
        "command": command,
        "command_hash": command_hash_value,
        "cwd": cwd,
        "container": container,
        "timeout_seconds": int(timeout_seconds),
        "batch_total_timeout_seconds": int(batch_total_timeout_seconds),
        "concurrency": int(concurrency),
        "filter": merged_filter,
        "operation_context": merged_context,
        "requires_confirm": bool(requires_confirm),
        "progress": merged_progress,
    }


def build_result_batch(*, batch_id: str, parent_run_id: Optional[str],
                       batch_role: str, status_7: str, status_legacy: str,
                       execution_source: str = "inline_script",
                       command_hash_value: str = "",
                       failure_code: Optional[str] = None,
                       failure_message: str = "", retryable: bool = False,
                       retry_count: int = 0, duration_ms: int = 0,
                       started_at: str = "", finished_at: str = "",
                       target_key: Optional[str] = None,
                       run_ids: Optional[List[str]] = None,
                       aggregation_input_hash_value: str = "",
                       aggregation_cached: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """构造 ``result_json.batch`` 命名空间。

    ``build_result_payload`` 的既有顶层结构（``summary`` / ``exit_code`` /
    ``artifact_refs`` / ``log_ref``）完全不改；批次语义只追加在本命名空间。
    """
    merged_aggregation = dict(_EMPTY_AGGREGATION)
    merged_aggregation["by_target_key"] = target_key or ""
    merged_aggregation["by_task_key"] = by_task_key(
        command_hash_value, execution_source, batch_id)
    return {
        "contract_version": BATCH_CONTRACT_VERSION,
        "batch_id": batch_id,
        "parent_run_id": parent_run_id,
        "batch_role": batch_role,
        "status_7": status_7,
        "status_legacy": status_legacy,
        "failure_code": failure_code,
        "failure_message": failure_message,
        "retryable": bool(retryable),
        "retry_count": int(retry_count),
        "duration_ms": int(duration_ms),
        "started_at": started_at,
        "finished_at": finished_at,
        "command_hash": command_hash_value,
        "execution_source": execution_source,
        "aggregation": merged_aggregation,
        "aggregation_input_hash": aggregation_input_hash_value,
        "aggregation_cached": aggregation_cached,
        "run_ids": list(run_ids or []),
    }


def validate_batch_payload(target_batch: Mapping[str, Any],
                           params_batch: Mapping[str, Any],
                           result_batch: Mapping[str, Any]) -> bool:
    """校验三处 ``batch`` 命名空间的键名 / 类型 / 必填 / 版本 / 一致性。

    Returns:
        ``True`` 表示契约合法；``False`` 表示任一校验失败（不抛异常，便于
        读侧降级）。写侧调用 :func:`assert_valid_batch_payload` 获取详细原因。
    """
    try:
        assert_valid_batch_payload(target_batch, params_batch, result_batch)
    except (ValueError, TypeError, KeyError):
        return False
    return True


def assert_valid_batch_payload(target_batch: Mapping[str, Any],
                               params_batch: Mapping[str, Any],
                               result_batch: Mapping[str, Any]) -> None:
    """严格校验，失败抛 :class:`ValueError`（写侧使用）。"""
    required_target = (
        "contract_version", "batch_id", "batch_role", "parent_run_id",
        "idempotency_key", "target_key", "target_snapshot", "retry_count",
    )
    required_params = (
        "contract_version", "batch_id", "idempotency_key", "command",
        "command_hash", "timeout_seconds", "batch_total_timeout_seconds",
        "concurrency", "filter", "operation_context", "requires_confirm", "progress",
    )
    required_result = (
        "contract_version", "batch_id", "parent_run_id", "batch_role",
        "status_7", "status_legacy", "failure_code", "failure_message",
        "retryable", "retry_count", "duration_ms", "started_at", "finished_at",
        "command_hash", "execution_source", "aggregation",
    )
    for label, payload, keys in (
        ("target_json.batch", target_batch, required_target),
        ("params_json.batch", params_batch, required_params),
        ("result_json.batch", result_batch, required_result),
    ):
        if not isinstance(payload, Mapping):
            raise ValueError(f"{label} 必须是 dict")
        for key in keys:
            if key not in payload:
                raise ValueError(f"{label} 缺少必填键 {key}")
        if payload.get("contract_version") != BATCH_CONTRACT_VERSION:
            raise ValueError(f"{label} contract_version 必须为 {BATCH_CONTRACT_VERSION}")

    batch_id = target_batch["batch_id"]
    if not isinstance(batch_id, str) or not batch_id.startswith("b_") or len(batch_id) != 34:
        raise ValueError("batch_id 格式必须为 b_ + 32 位小写 hex")
    if target_batch["batch_role"] not in BATCH_ROLES:
        raise ValueError("batch_role 非法")
    if result_batch["status_7"] not in STATUS_7:
        raise ValueError("status_7 非法")
    if result_batch["status_legacy"] not in LEGACY_STATUS_VALUES:
        raise ValueError("status_legacy 必须是 task_logs.status 既有取值")
    failure_code = result_batch["failure_code"]
    if failure_code is not None and failure_code not in FAILURE_CODES:
        raise ValueError("failure_code 非法")
    if not isinstance(target_batch["retry_count"], int) or target_batch["retry_count"] < 0:
        raise ValueError("retry_count 必须是 int >= 0")
    if not isinstance(params_batch["concurrency"], int):
        raise ValueError("concurrency 必须是 int")
    if params_batch["timeout_seconds"] < 1:
        raise ValueError("timeout_seconds 必须 >= 1")
    if params_batch["batch_total_timeout_seconds"] < params_batch["timeout_seconds"]:
        raise ValueError("batch_total_timeout_seconds 不得小于单目标超时")
    if not isinstance(params_batch["command"], str):
        raise ValueError("command 必须是脱敏后的字符串")
    if not isinstance(params_batch["filter"], Mapping):
        raise ValueError("filter 必须是 dict")
    if not isinstance(params_batch["operation_context"], Mapping):
        raise ValueError("operation_context 必须是 dict")

    for other, label in ((params_batch, "params_json.batch"),
                         (result_batch, "result_json.batch")):
        if other["batch_id"] != batch_id:
            raise ValueError(f"{label}.batch_id 与 target_json.batch 不一致")
    if result_batch["parent_run_id"] != target_batch["parent_run_id"]:
        raise ValueError("result_json.batch.parent_run_id 与 target_json.batch 不一致")
    if result_batch["batch_role"] != target_batch["batch_role"]:
        raise ValueError("result_json.batch.batch_role 与 target_json.batch 不一致")
    if result_batch["retry_count"] != target_batch["retry_count"]:
        raise ValueError("result_json.batch.retry_count 与 target_json.batch 不一致")
    if params_batch["idempotency_key"] != target_batch["idempotency_key"]:
        raise ValueError("params_json.batch.idempotency_key 与 target_json.batch 不一致")
    if params_batch["command_hash"] != command_hash(params_batch["command"]):
        raise ValueError("command_hash 必须基于脱敏后 command")
    if result_batch["command_hash"] != params_batch["command_hash"]:
        raise ValueError("result_json.batch.command_hash 与 params_json.batch 不一致")


def merge_batch_namespace(existing_json: Any, batch_payload: Mapping[str, Any],
                          column: str) -> str:
    """把 ``batch`` 命名空间合并进既有 JSON 列，保留所有既有顶层键。

    用于对 ``_create_run_record`` 构造内存 task / 对 ``_finish_run_record``
    之前的 result 做「只加一个顶层键」的增量合并，绝不污染既有键。
    """
    payload = _as_dict(existing_json)
    payload[BATCH_NAMESPACE] = dict(batch_payload)
    return json_dumps(payload)


__all__ = [
    "BATCH_CONTRACT_VERSION", "BATCH_NAMESPACE", "LOG_PREFIX", "BATCH_ROLES",
    "STATUS_7", "FAILURE_CODES", "RESOURCE_TYPES", "TASK_TYPES",
    "FILTER_DIMENSIONS", "LEGACY_STATUS_VALUES", "DEFAULT_TIMEOUT_SECONDS",
    "DEFAULT_BATCH_TOTAL_TIMEOUT_SECONDS", "DEFAULT_CONCURRENCY",
    "DEFAULT_WINDOW_DAYS", "DEFAULT_LIMIT", "MAX_LIMIT", "SCAN_CAP",
    "RUN_IDS_CAP", "DEFAULT_TARGET_LIMIT", "MAX_TARGET_LIMIT",
    "BatchSemantics", "read_batch_semantics", "utc_now_iso", "json_loads",
    "json_dumps", "new_batch_id", "command_hash", "new_target_key",
    "new_idempotency_key", "by_task_key", "aggregation_input_hash",
    "build_target_batch", "build_params_batch", "build_result_batch",
    "validate_batch_payload", "assert_valid_batch_payload",
    "merge_batch_namespace",
]
