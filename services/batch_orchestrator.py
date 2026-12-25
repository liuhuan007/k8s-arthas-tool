#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""K8s 远程批量操作：批次编排器（架构设计 §5.3 / §6）。

三级模型：批次（父 ``task_logs`` 行）→ 目标 → 子任务（子 ``task_logs`` 行，
``id`` 即 ``run_id``，C7）。

并发（Q-02 / H-07）：并发度确定值 **8**，唯一闸门是
``backend/core/kubectl.py`` 内 ``KubectlExecutor._run`` 使用的全局信号量
（由 ``K8S_ARTHAS_KUBECTL_MAX_PARALLEL`` 决定，默认 8）。本模块用
``ThreadPoolExecutor`` **只作线程载体**，``max_workers`` 仅用于避免线程堆积，
**绝不作为限流配额**，也不自建任何独立并发闸门。

写竞争（§6.6 / A13）：父记录 ``progress`` / ``run_ids[]`` / 聚合结果由
**单一写入者**（协调线程 + ``single_writer_lock``）串行更新；子线程只写自己
的子 run 行。工具分发写入不并发化，由单一写入者串行调用。
"""
from __future__ import annotations

import json
import logging
import threading
import time
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from typing import Any, Callable, Dict, List, Mapping, Optional, Tuple

import backend.core.kubectl as kubectl_core
from services.batch_aggregation_service import BatchAggregationService
from services.batch_contracts import (
    DEFAULT_BATCH_TOTAL_TIMEOUT_SECONDS, DEFAULT_CONCURRENCY,
    DEFAULT_TIMEOUT_SECONDS, RUN_IDS_CAP, TASK_TYPES,
    aggregation_input_hash, build_params_batch, build_result_batch,
    build_target_batch, command_hash, json_dumps, json_loads, new_batch_id,
    new_idempotency_key, read_batch_semantics,
)
from services.batch_failure import (
    Failure, classify_kubectl, credential_invalid, unknown, UNSUPPORTED_MESSAGE,
)
from services.batch_redaction import (
    assert_no_leaks, redact_command, redact_for_audit, redact_output,
)
from services.batch_state_adapter import derive_terminal, to_legacy
from services.batch_target_resolver import BatchTargetResolver

log = logging.getLogger(__name__)

# 只读 kubectl 模块的并发确定值（编排器不定义独立并发常量）
_MAX_PARALLEL: int = int(getattr(kubectl_core, "_KUBECTL_MAX_PARALLEL", DEFAULT_CONCURRENCY))


class BatchConfirmRequired(ValueError):
    """``-A`` 跨 namespace 或命中数量超上限，需显式确认（409）。"""


class BatchCredentialError(RuntimeError):
    """``make_runner`` 返回 err → 整批快速失败（S11）。"""


class BatchNotRunning(RuntimeError):
    """批次仍在 running，禁止重试（409）。"""


class TaskCenterRunAdapter:
    """R-05/R-06 适配层：组合复用既有 run 记录链，**三个函数一行不改**。"""

    def __init__(self, database: Any = None):
        self._database = database

    @property
    def database(self) -> Any:
        if self._database is None:
            from models.db import db
            self._database = db
        return self._database

    def create_run(self, task: Dict[str, Any], user_id: int,
                   execution_mode: str = "manual") -> str:
        """``_create_run_record``：原样透传 ``target_json`` / ``params_json``。"""
        from api.task_center import _create_run_record
        return _create_run_record(task, user_id, execution_mode)

    def finish_run(self, run_id: str, result: Dict[str, Any]) -> Dict[str, Any]:
        """``_finish_run_record`` → ``build_result_payload``（调用侧已脱敏）。"""
        from api.task_center import _finish_run_record
        return _finish_run_record(run_id, result) or {}

    def fetch_run(self, run_id: str) -> Optional[Dict[str, Any]]:
        rows = self.database.fetch_one(
            "SELECT * FROM task_logs WHERE id = ?", (run_id,))
        return dict(rows) if rows else None

    def update_result_json(self, run_id: str, payload: Dict[str, Any]) -> None:
        self.database.update(
            "task_logs", {"result_json": json_dumps(payload)},
            "id = ?", (run_id,))

    def update_parent(self, run_id: str, fields: Dict[str, Any]) -> None:
        self.database.update("task_logs", fields, "id = ?", (run_id,))

    def execute(self, task: Dict[str, Any], user_id: int,
                execution_fn: Callable[[str, Dict[str, Any], int], Dict[str, Any]]
                ) -> Dict[str, Any]:
        """经 ``TaskExecutionGateway.execute_definition`` 下发真实动作。"""
        from services.task_execution_gateway import TaskExecutionGateway

        gateway = TaskExecutionGateway(
            create_run_record=self.create_run,
            execute_task=execution_fn,
            finish_run_record=self.finish_run,
        )
        record = gateway.execute_definition(task, user_id, "manual")
        return {"run_id": str(record.get("id") or ""), "record": record}


class BatchOrchestrator:
    """进程内批次编排器（单机单实例，无队列 / 多 Worker / 分布式锁）。"""

    # 进程内幂等索引（临界区由 _idempotency_lock 保护）
    _idempotency_index: Dict[str, str] = {}
    _idempotency_lock: threading.Lock = threading.Lock()

    def __init__(
        self,
        *,
        user_id: int,
        actor: Any = None,
        resolver: Optional[BatchTargetResolver] = None,
        aggregation_service: Optional[BatchAggregationService] = None,
        run_adapter: Optional[TaskCenterRunAdapter] = None,
        runner_factory: Optional[Callable[[str], Tuple[Any, Optional[str]]]] = None,
        audit_callback: Optional[Callable[[Any, str, str, str, str], None]] = None,
        distribution_gateway: Any = None,
        clock: Callable[[], float] = time.monotonic,
    ):
        self.user_id = int(user_id)
        self.actor = actor
        self.resolver = resolver or BatchTargetResolver()
        self.aggregation_service = aggregation_service or BatchAggregationService()
        self.run_adapter = run_adapter or TaskCenterRunAdapter()
        self.runner_factory = runner_factory
        self.audit_callback = audit_callback
        self.distribution_gateway = distribution_gateway
        self.clock = clock

        self.batch_id: str = ""
        self.parent_run_id: str = ""
        self._cancel_event = threading.Event()
        # 单一写入者：父记录 progress / run_ids[] / 聚合结果只能由协调线程写
        self.single_writer_lock = threading.Lock()
        self._states: Dict[str, str] = {}
        self._run_ids: List[str] = []
        self._targets: List[Dict[str, Any]] = []
        self._progress: Dict[str, Any] = {
            "done": 0, "total": 0, "percent": 0,
            "current_target": "", "retry_count": 0,
        }
        self._terminal: str = "pending"
        self._request: Dict[str, Any] = {}
        self._command: str = ""
        self._command_hash: str = ""
        self._filter: Dict[str, Any] = {}
        self._params_batch: Dict[str, Any] = {}
        self._target_batch: Dict[str, Any] = {}
        self._idempotency_key: str = ""
        self._runner: Any = None
        self._started_monotonic: float = 0.0
        self._creation_payload: Dict[str, Any] = {}

    # ── 幂等索引 ─────────────────────────────────────────────────────────────

    @classmethod
    def reset_idempotency_index(cls) -> None:
        """仅供测试隔离使用（清空进程内幂等索引）。"""
        with cls._idempotency_lock:
            cls._idempotency_index.clear()

    def _lookup_idempotent(self, key: str) -> Optional[str]:
        with type(self)._idempotency_lock:
            batch_id = type(self)._idempotency_index.get(key)
        if batch_id:
            return batch_id
        # 进程重启：按时间窗从 DB 查既有终态（B-1）
        row = self.aggregation_service.find_by_idempotency_key(key)
        if row is not None:
            sem = read_batch_semantics(row)
            if sem.batch_id:
                with type(self)._idempotency_lock:
                    type(self)._idempotency_index[key] = sem.batch_id
                return sem.batch_id
        return None

    def _register_idempotent(self, key: str, batch_id: str) -> None:
        with type(self)._idempotency_lock:
            type(self)._idempotency_index[key] = batch_id

    # ── E-02 创建批次 ────────────────────────────────────────────────────────

    def _normalize_request(self, req: Mapping[str, Any]) -> Dict[str, Any]:
        request = dict(req or {})
        cluster = str(request.get("cluster") or "").strip()
        if not cluster:
            raise ValueError("cluster 必填")
        task_type = str(request.get("task_type") or "remote_command").strip()
        if task_type not in TASK_TYPES:
            raise ValueError("task_type 非法")
        timeout_seconds = int(request.get("timeout_seconds") or DEFAULT_TIMEOUT_SECONDS)
        if timeout_seconds < 1:
            raise ValueError("timeout_seconds 必须 >= 1")
        total_timeout = int(request.get("batch_total_timeout_seconds")
                            or DEFAULT_BATCH_TOTAL_TIMEOUT_SECONDS)
        if total_timeout < timeout_seconds:
            raise ValueError("batch_total_timeout_seconds 不得小于单目标超时")
        raw_command = str(request.get("command") or "")
        if task_type == "remote_command" and not raw_command.strip():
            raise ValueError("command 必填")
        command = redact_command(raw_command)  # 提交前第一次脱敏
        filter_value = self.resolver.normalize_filter(request.get("filter") or {})
        return {
            "cluster": cluster,
            "task_type": task_type,
            "command": command,
            "cwd": str(request.get("cwd") or ""),
            "container": str(request.get("container") or ""),
            "timeout_seconds": timeout_seconds,
            "batch_total_timeout_seconds": total_timeout,
            "filter": filter_value,
            "confirmed": bool(request.get("confirmed", False)),
            "target_keys": [str(item) for item in (request.get("target_keys") or [])],
            "tool_ids": [int(item) for item in (request.get("tool_ids") or [])],
        }

    def _resolve_runner(self, cluster: str) -> Any:
        """批次创建时**一次**解析凭据（S11 快速失败前提），目标级复用同一实例。"""
        if self._runner is not None:
            return self._runner
        factory = self.runner_factory
        if factory is None:
            from backend.app_context import make_runner
            factory = make_runner
        runner, err = factory(cluster)
        if err or runner is None:
            raise BatchCredentialError(redact_for_audit(str(err or "集群凭据解析失败")))
        self._runner = runner
        return runner

    def create_batch(self, req: Mapping[str, Any], *,
                     auto_start: bool = True) -> str:
        """创建批次并返回 ``batch_id``（幂等键命中时返回既有 batch_id，不新建 run）。"""
        request = self._normalize_request(req)
        self._request = request
        cluster = request["cluster"]

        # Q-08：node 直连执行仅预留 → BatchUnsupportedError（API 层转 400）
        if request["filter"].get("resource_type") == "node":
            from services.batch_target_resolver import BatchUnsupportedError
            raise BatchUnsupportedError()

        # 凭据一次解析（S11：err 非空 → credential_invalid 整批快速失败）
        runner = self._resolve_runner(cluster)
        self.resolver.set_runner(runner)

        preview = self.resolver.preview(request["filter"], cluster, self.actor)
        self._targets = [dict(item) for item in preview["targets"]]
        if request["target_keys"]:
            allowed = set(request["target_keys"])
            self._targets = [item for item in self._targets
                             if item.get("target_key") in allowed]
        if preview["requires_confirm"] and not request["confirmed"]:
            raise BatchConfirmRequired("跨 namespace 或命中数量超上限，需显式确认")

        self._command = request["command"]
        self._command_hash = command_hash(self._command)
        self._filter = request["filter"]
        target_keys = [str(item["target_key"]) for item in self._targets]
        self._idempotency_key = new_idempotency_key(
            actor_id=self.user_id, cluster_ref=cluster,
            target_keys=target_keys, command_hash_value=self._command_hash,
            execution_source="inline_script" if request["task_type"] == "remote_command"
            else "tool_package",
        )

        existing = self._lookup_idempotent(self._idempotency_key)
        if existing:
            self.batch_id = existing
            row = self.aggregation_service.find_parent_row(existing)
            sem = read_batch_semantics(row) if row else None
            self._terminal = sem.status_7 if sem else "pending"
            self._creation_payload = {
                "batch_id": existing,
                "parent_run_id": sem.run_id if sem else "",
                "total": len(self._targets),
                "status_7": self._terminal,
                "deduplicated": preview["deduplicated"],
                "requires_confirm": preview["requires_confirm"],
                "idempotent_hit": True,
            }
            return existing  # 幂等命中：不新建 run

        self.batch_id = new_batch_id()
        self._target_batch = build_target_batch(
            batch_id=self.batch_id, idempotency_key=self._idempotency_key)
        self._params_batch = build_params_batch(
            batch_id=self.batch_id, idempotency_key=self._idempotency_key,
            command=self._command, command_hash_value=self._command_hash,
            filter_value=self._filter,
            operation_context={
                "actor": str(self.user_id), "cluster_ref": cluster,
                "connection_snapshot_ref": f"ref:{cluster}",
                "capability_snapshot_ref": f"ref:{request['task_type']}",
                "audit_ref": f"audit:{self.batch_id}",
                "risk_level": "low",
            },
            timeout_seconds=request["timeout_seconds"],
            batch_total_timeout_seconds=request["batch_total_timeout_seconds"],
            concurrency=DEFAULT_CONCURRENCY,
            cwd=request["cwd"], container=request["container"],
            requires_confirm=preview["requires_confirm"],
            progress={"done": 0, "total": len(self._targets), "percent": 0,
                      "current_target": "", "retry_count": 0},
        )
        self._progress = dict(self._params_batch["progress"])

        # 父记录：构造内存 task dict 透传批次契约 JSON（既有函数零改动）
        memory_task = {
            "id": None,
            "target_json": json_dumps({"batch": self._target_batch}),
            "params_json": json_dumps({"batch": self._params_batch}),
        }
        self.parent_run_id = self.run_adapter.create_run(memory_task, self.user_id)
        self._target_batch = build_target_batch(
            batch_id=self.batch_id, idempotency_key=self._idempotency_key,
            parent_run_id=self.parent_run_id)
        initial_result = build_result_batch(
            batch_id=self.batch_id, parent_run_id=self.parent_run_id,
            batch_role="batch", status_7="pending", status_legacy="running",
            command_hash_value=self._command_hash,
            run_ids=[],
        )
        self._write_parent(initial_result, status_legacy="running")
        self._audit("batch_created", self.batch_id,
                    f"targets={len(self._targets)} task_type={request['task_type']}")
        self._register_idempotent(self._idempotency_key, self.batch_id)

        self._terminal = "pending"
        self._creation_payload = {
            "batch_id": self.batch_id,
            "parent_run_id": self.parent_run_id,
            "total": len(self._targets),
            "status_7": "pending",
            "deduplicated": preview["deduplicated"],
            "requires_confirm": preview["requires_confirm"],
            "idempotent_hit": False,
        }
        if auto_start:
            thread = threading.Thread(target=self.run, name=f"batch-{self.batch_id}",
                                      daemon=True)
            thread.start()
        return self.batch_id

    def describe_creation(self) -> Dict[str, Any]:
        """E-02 响应体 ``data``。"""
        return dict(self._creation_payload)

    # ── 单一写入者：父记录写入 ────────────────────────────────────────────────

    def _write_parent(self, result_batch: Dict[str, Any], *,
                      status_legacy: Optional[str] = None) -> None:
        """串行更新父记录 ``result_json.batch``（progress / run_ids / 终态 / 聚合）。"""
        with self.single_writer_lock:
            merged = dict(result_batch)
            merged["run_ids"] = list(self._run_ids[-RUN_IDS_CAP:])
            merged["progress"] = dict(self._progress)
            merged["aggregation_input_hash"] = aggregation_input_hash(self._run_ids)
            row = self.run_adapter.fetch_run(self.parent_run_id)
            existing = json_loads(row.get("result_json")) if row else {}
            if not isinstance(existing, dict):
                existing = {}
            existing["batch"] = merged
            fields: Dict[str, Any] = {"result_json": json_dumps(existing)}
            if status_legacy is not None:
                fields["status"] = status_legacy
            self.run_adapter.update_parent(self.parent_run_id, fields)

    def _audit(self, action: str, resource_id: str, detail: str) -> None:
        if self.audit_callback is None:
            return
        self.audit_callback(self.user_id, action, "batch", resource_id,
                            redact_for_audit(detail))

    # ── 真实动作执行（R-01 / R-05） ──────────────────────────────────────────

    def _execute_remote_command(self, run_id: str, task: Dict[str, Any],
                                user_id: int, target: Dict[str, Any]
                                ) -> Dict[str, Any]:
        """子任务真实动作：经 ``KubectlExecutor.exec_pod``（全局信号量是唯一闸门）。"""
        started = self.clock()
        if self._cancel_event.is_set():
            return self._build_result_dict("cancelled", -1, "", "", 0, started, None)
        try:
            runner = self._resolve_runner(self._request["cluster"])
            container = target.get("container") or self._request.get("container") or ""
            rc, stdout, stderr = runner.exec_pod(
                target["namespace"], target["pod"], container,
                self._command, timeout=self._request["timeout_seconds"])
            duration_ms = max(0, int((self.clock() - started) * 1000))
            if rc == 0:
                status_7, failure = "success", None
            else:
                timeout_msg = stderr if rc == -1 else ""
                failure = classify_kubectl(stderr or "", rc, timeout_msg)
                status_7 = "timeout" if failure.failure_code == "timeout" else "failed"
            return self._build_result_dict(status_7, rc, stdout, stderr,
                                           duration_ms, started, failure)
        except Exception as exc:  # 异常统一兜底 failed，绝不透传原始错误文本
            duration_ms = max(0, int((self.clock() - started) * 1000))
            failure = unknown(redact_output(str(exc)))
            return self._build_result_dict("failed", -1, "", "", duration_ms,
                                           started, failure)

    def _build_result_dict(self, status_7: str, rc: int, stdout: str,
                           stderr: str, duration_ms: int, started: float,
                           failure: Optional[Failure]) -> Dict[str, Any]:
        """构造交给 ``_finish_run_record`` 的 result（**落库前第二次脱敏**）。"""
        # redact_command / redact_output 在 build_result_payload 之前完成 →
        # preview 与 log_ref 文件同时脱敏（不改 run_log_store.py）
        safe_stdout = redact_output(stdout)
        safe_stderr = redact_output(stderr)
        message = failure.failure_message if failure else ""
        safe_message = redact_output(message)
        result = {
            "status": to_legacy(status_7),
            "command": redact_command(self._command),
            # 非空占位避免 _task_result_payload 回退为整个 result 的 JSON dump
            "stdout": safe_stdout or "(no output)",
            "stderr": safe_stderr,
            "exit_code": int(rc),
            "duration_ms": int(duration_ms),
            "error_message": safe_message,
            "message": safe_message,
            "work_dir": "",
        }
        assert_no_leaks(result, context="batch_result_payload")
        result["_batch_status_7"] = status_7
        result["_batch_failure"] = failure
        result["_batch_started_at"] = started
        return result

    def _persist_one(self, run_id: str, target: Dict[str, Any],
                     result: Dict[str, Any], *, retry_count: int = 0) -> Dict[str, Any]:
        """把 ``batch`` 命名空间合并进子 run 的 ``result_json``（只写自己的行）。"""
        status_7 = str(result.pop("_batch_status_7", "failed"))
        failure: Optional[Failure] = result.pop("_batch_failure", None)
        started_monotonic = float(result.pop("_batch_started_at", self.clock()))
        role = "retry_run" if retry_count > 0 else "target_run"
        target_batch = build_target_batch(
            batch_id=self.batch_id,
            idempotency_key=(f"idem_retry_{self.batch_id}_{target['target_key']}"
                             if retry_count > 0 else self._idempotency_key),
            batch_role=role, parent_run_id=self.parent_run_id,
            target_key=target["target_key"],
            target_snapshot={
                "cluster": target["cluster"], "node": target["node"],
                "namespace": target["namespace"], "pod": target["pod"],
                "container": target["container"], "labels": target.get("labels", {}),
                "resource_type": target.get("resource_type", "pod"),
            },
            retry_count=retry_count,
        )
        result_batch = build_result_batch(
            batch_id=self.batch_id, parent_run_id=self.parent_run_id,
            batch_role=role, status_7=status_7, status_legacy=to_legacy(status_7),
            command_hash_value=self._command_hash,
            failure_code=failure.failure_code if failure else None,
            failure_message=failure.failure_message if failure else "",
            retryable=bool(failure.retryable) if failure else False,
            retry_count=retry_count, duration_ms=int(result.get("duration_ms", 0)),
            started_at=self._iso_from_monotonic(started_monotonic),
            finished_at=self._now_iso(),
            target_key=target["target_key"],
        )
        row = self.run_adapter.fetch_run(run_id)
        payload = json_loads(row.get("result_json")) if row else {}
        if not isinstance(payload, dict):
            payload = {}
        payload["batch"] = result_batch
        self.run_adapter.update_result_json(run_id, payload)
        return {
            "run_id": run_id,
            "target_key": target["target_key"],
            "status_7": status_7,
            "failure_code": failure.failure_code if failure else None,
            "retryable": bool(failure.retryable) if failure else False,
            "retry_count": retry_count,
            "duration_ms": int(result.get("duration_ms", 0)),
        }

    def _iso_from_monotonic(self, _monotonic_value: float) -> str:
        return self._now_iso()

    @staticmethod
    def _now_iso() -> str:
        from services.batch_contracts import utc_now_iso
        return utc_now_iso()

    def _execute_one(self, target: Dict[str, Any],
                     *, retry_count: int = 0) -> Dict[str, Any]:
        """一个目标的子 run：创建 → 真实动作 → 落库（子线程只写自己的行）。

        执行结果通过**调用栈内的局部 holder**回传，不使用跨批次共享状态，
        从源头消除进程内锁临界区与 SQLite 写竞争（§6.6 / A13）。
        """
        target_batch = build_target_batch(
            batch_id=self.batch_id,
            idempotency_key=(f"idem_retry_{self.batch_id}_{target['target_key']}"
                             if retry_count > 0 else self._idempotency_key),
            batch_role="retry_run" if retry_count else "target_run",
            parent_run_id=self.parent_run_id,
            target_key=target["target_key"],
            target_snapshot={
                "cluster": target["cluster"], "node": target["node"],
                "namespace": target["namespace"], "pod": target["pod"],
                "container": target["container"], "labels": target.get("labels", {}),
                "resource_type": target.get("resource_type", "pod"),
            },
            retry_count=retry_count,
        )
        memory_task = {
            "id": None,
            "target_json": json_dumps({"batch": target_batch}),
            # 既有 params_json 顶层键保持原样；batch 是唯一新增顶层键
            "params_json": json_dumps({"execution_source": (
                "inline_script" if self._request["task_type"] == "remote_command"
                else "tool_package"), "batch": self._params_batch}),
        }
        holder: Dict[str, Any] = {"run_id": "", "result": {}}

        def execution_fn(run_id: str, task: Dict[str, Any],
                         user_id: int) -> Dict[str, Any]:
            holder["run_id"] = run_id
            if self._request["task_type"] == "tool_distribute":
                result = self._execute_tool_distribute(run_id, task, user_id, target)
            else:
                result = self._execute_remote_command(run_id, task, user_id, target)
            holder["result"] = result
            return result

        outcome = self.run_adapter.execute(memory_task, self.user_id, execution_fn)
        run_id = str(outcome.get("run_id") or holder["run_id"] or "")
        raw = dict(holder.get("result") or {})
        return self._persist_one(run_id, target, {
            "_batch_status_7": raw.get("_batch_status_7", "failed"),
            "_batch_failure": raw.get("_batch_failure"),
            "_batch_started_at": raw.get("_batch_started_at", self.clock()),
            "duration_ms": raw.get("duration_ms", 0),
        }, retry_count=retry_count)

    def _execute_tool_distribute(self, run_id: str, task: Dict[str, Any],
                                 user_id: int, target: Dict[str, Any]) -> Dict[str, Any]:
        """P0-16：复用 ``ToolDistributionGateway`` 的 sha256 幂等分发。

        **写入由单一写入者串行执行**，不放进多个并发子线程（§6.6）。
        """
        started = self.clock()
        try:
            if self.distribution_gateway is None:
                from services.tool_distribution_gateway import tool_distribution_gateway
                gateway = tool_distribution_gateway
            else:
                gateway = self.distribution_gateway
            with self.single_writer_lock:
                results = gateway.distribute(
                    tool_rows=self._tool_rows(),
                    targets=[{
                        "cluster_name": target["cluster"],
                        "namespace": target["namespace"],
                        "pod_name": target["pod"],
                        "container_name": target["container"],
                    }],
                    strategy="auto_on_missing",
                    actor=self.actor,
                )
            ok = bool(results) and all(
                str(item.get("status")) in ("success", "skipped", "distributed")
                for item in results)
            duration_ms = max(0, int((self.clock() - started) * 1000))
            status_7 = "success" if ok else "failed"
            failure = None if ok else unknown("工具分发未全部成功")
            return self._build_result_dict(
                status_7, 0 if ok else -1,
                redact_output(json.dumps(results, ensure_ascii=False)), "",
                duration_ms, started, failure)
        except Exception as exc:
            duration_ms = max(0, int((self.clock() - started) * 1000))
            return self._build_result_dict("failed", -1, "", "", duration_ms,
                                           started, unknown(redact_output(str(exc))))

    def _tool_rows(self) -> Dict[int, Dict[str, Any]]:
        from models.db import db
        rows: Dict[int, Dict[str, Any]] = {}
        for tool_id in self._request.get("tool_ids", []):
            row = db.fetch_one("SELECT * FROM tool_packages WHERE id = ?", (tool_id,))
            if row:
                rows[int(tool_id)] = dict(row)
        return rows

    # ── run：线程载体 + 单一写入者 + 超时预算 + 取消传播 ──────────────────────

    def run(self) -> None:
        """执行批次（协调线程 = 父记录唯一写入者）。"""
        if self._cancel_event.is_set():
            self._finish_terminal("cancelled")
            return
        self._started_monotonic = self.clock()
        self._terminal = "running"
        total = len(self._targets)
        self._progress.update({"done": 0, "total": total, "percent": 0,
                               "current_target": "", "retry_count": 0})
        running_result = build_result_batch(
            batch_id=self.batch_id, parent_run_id=self.parent_run_id,
            batch_role="batch", status_7="running", status_legacy="running",
            command_hash_value=self._command_hash)
        self._write_parent(running_result, status_legacy="running")
        self._audit("batch_started", self.batch_id, f"total={total}")

        # ThreadPoolExecutor 只作线程载体；max_workers 仅避免线程堆积，
        # **不是**限流配额。真实并发峰值由 kubectl._run 的全局闸门决定。
        carrier_size = min(max(1, total), max(2, _MAX_PARALLEL * 2))
        futures: Dict[Any, Dict[str, Any]] = {}
        pool = ThreadPoolExecutor(max_workers=carrier_size,
                                  thread_name_prefix="batch-target")
        timed_out = False
        try:
            for index, target in enumerate(self._targets):
                if self._cancel_event.is_set():
                    break  # 取消传播：未提交的目标不再提交，不产生 run
                future = pool.submit(self._run_target_safe, index, target)
                futures[future] = target

            deadline = (self._started_monotonic
                        + float(self._request["batch_total_timeout_seconds"]))
            pending = set(futures)
            while pending:
                remaining = deadline - self.clock()
                if remaining <= 0:
                    timed_out = True
                    self._cancel_event.set()
                    break
                # FIRST_COMPLETED 短轮询：已完成的 future 立刻交给单一写入者处理，
                # 同时保证批次总超时预算可被检查（Q-03）。
                done, pending = wait(pending, timeout=min(remaining, 0.5),
                                     return_when=FIRST_COMPLETED)
                for future in done:
                    target = futures[future]
                    try:
                        outcome = future.result()
                    except Exception as exc:
                        log.warning("%s 目标执行异常: %s", "[batch]", redact_output(str(exc)))
                        outcome = {
                            "run_id": "", "target_key": target["target_key"],
                            "status_7": "failed", "retryable": False,
                            "retry_count": 0, "duration_ms": 0,
                        }
                    self._on_target_done(target, outcome)

            if timed_out:
                for future, target in futures.items():
                    if future in pending or not future.done():
                        self._states[target["target_key"]] = "timeout"
                self._audit("batch_timeout", self.batch_id,
                            f"elapsed>={self._request['batch_total_timeout_seconds']}s")
        finally:
            # 超时/取消时不阻塞等待剩余载体线程；未提交目标已在上面跳过
            pool.shutdown(wait=not timed_out, cancel_futures=timed_out)

        terminal = self._derive_batch_terminal()
        self._finish_terminal(terminal)

    def _run_target_safe(self, index: int, target: Dict[str, Any],
                         *, retry_count: int = 0) -> Dict[str, Any]:
        """子线程入口：委托 :meth:`_execute_one`，只写自己的子 run 行。"""
        del index  # 保留参数以便未来按序调度，当前不改变语义
        return self._execute_one(target, retry_count=retry_count)

    def _on_target_done(self, target: Dict[str, Any],
                        outcome: Dict[str, Any]) -> None:
        """单一写入者：串行更新父记录 progress / run_ids[] / 状态字典。"""
        with self.single_writer_lock:
            key = str(target["target_key"])
            self._states[key] = str(outcome.get("status_7", "failed"))
            run_id = str(outcome.get("run_id") or "")
            if run_id and run_id not in self._run_ids:
                self._run_ids.append(run_id)
            done = int(self._progress.get("done", 0)) + 1
            total = max(1, int(self._progress.get("total", 1)))
            self._progress.update({
                "done": done,
                "total": int(self._progress.get("total", 0)),
                "percent": min(100, int(done / total * 100)),
                "current_target": key,
                "retry_count": int(self._progress.get("retry_count", 0))
                + int(outcome.get("retry_count", 0)),
            })
            interim = build_result_batch(
                batch_id=self.batch_id, parent_run_id=self.parent_run_id,
                batch_role="batch", status_7="running", status_legacy="running",
                command_hash_value=self._command_hash,
                run_ids=list(self._run_ids))
            row = self.run_adapter.fetch_run(self.parent_run_id)
            existing = json_loads(row.get("result_json")) if row else {}
            if not isinstance(existing, dict):
                existing = {}
            existing["batch"] = {**interim, "progress": dict(self._progress)}
            self.run_adapter.update_parent(
                self.parent_run_id, {"result_json": json_dumps(existing)})
        self._audit("target_finished", key,
                    f"run_id={run_id} status={outcome.get('status_7')}")

    def _derive_batch_terminal(self) -> str:
        """复用纯函数终态推导；取消 / 中断最高优先级。"""
        return derive_terminal(self._states.values())

    def _finish_terminal(self, terminal: str) -> None:
        """写父记录终态 + 双维聚合（单一写入者），并写批次终态审计。"""
        self._terminal = terminal
        if self._cancel_event.is_set() and terminal not in ("timeout", "interrupted"):
            terminal = "cancelled"
            self._terminal = terminal
        status_legacy = to_legacy(terminal)
        final_result = build_result_batch(
            batch_id=self.batch_id, parent_run_id=self.parent_run_id,
            batch_role="batch", status_7=terminal, status_legacy=status_legacy,
            command_hash_value=self._command_hash,
            finished_at=self._now_iso(),
            run_ids=list(self._run_ids))
        with self.single_writer_lock:
            row = self.run_adapter.fetch_run(self.parent_run_id)
            existing = json_loads(row.get("result_json")) if row else {}
            if not isinstance(existing, dict):
                existing = {}
            merged = dict(final_result)
            merged["progress"] = dict(self._progress)
            merged["aggregation_input_hash"] = aggregation_input_hash(self._run_ids)
            existing["batch"] = merged
            self.run_adapter.update_parent(
                self.parent_run_id,
                {"status": status_legacy, "result_json": json_dumps(existing),
                 "finished_at": self._now_iso()})
        # B-3 聚合重算：writer 由单一写入者注入，不新增 run、不改原终态
        def writer(parent_run_id: str, aggregation_fields: Dict[str, Any]) -> None:
            with self.single_writer_lock:
                parent = self.run_adapter.fetch_run(parent_run_id)
                payload = json_loads(parent.get("result_json")) if parent else {}
                if not isinstance(payload, dict):
                    payload = {}
                batch_payload = dict(payload.get("batch") or {})
                batch_payload.update(aggregation_fields)
                payload["batch"] = batch_payload
                self.run_adapter.update_parent(
                    parent_run_id, {"result_json": json_dumps(payload)})

        recomputed = self.aggregation_service.recompute(self.batch_id, writer=writer)
        if recomputed:
            self._audit("batch_finished", self.batch_id,
                        f"terminal={terminal} runs={len(self._run_ids)} "
                        f"aggregate_hash={recomputed['aggregation_input_hash']}")

    # ── E-07 取消 / E-08 重试 / 恢复 ─────────────────────────────────────────

    def cancel(self) -> Dict[str, Any]:
        """取消传播 + 幂等（重复取消返回同一终态）。"""
        if self._terminal in ("cancelled", "interrupted"):
            return {"batch_id": self.batch_id, "status_7": self._terminal,
                    "cancelled_runs": 0, "orphan_runs": 0}
        self._cancel_event.set()
        cancelled_runs = 0
        with self.single_writer_lock:
            for key, state in list(self._states.items()):
                if state in ("running", "pending"):
                    self._states[key] = "cancelled"
                    cancelled_runs += 1
        self._progress["current_target"] = ""
        self._finish_terminal("cancelled")
        self._audit("batch_cancelled", self.batch_id,
                    f"cancelled_runs={cancelled_runs}")
        return {"batch_id": self.batch_id, "status_7": "cancelled",
                "cancelled_runs": cancelled_runs, "orphan_runs": 0}

    def retry_only_failed(self, target_keys: Optional[List[str]] = None
                          ) -> Dict[str, Any]:
        """仅失败目标重试：**新建子 run**，原 ``target_run`` 终态绝不改写。"""
        if self._terminal in ("pending", "running"):
            raise BatchNotRunning("批次仍在 running，禁止重试")
        failed_keys = [key for key, state in self._states.items()
                       if state in ("failed", "timeout", "interrupted")]
        if target_keys:
            allowed = set(str(item) for item in target_keys)
            failed_keys = [key for key in failed_keys if key in allowed]
        selected_targets = [target for target in self._targets
                            if target["target_key"] in set(failed_keys)]
        skipped_success = [target["target_key"] for target in self._targets
                           if self._states.get(target["target_key"]) == "success"]

        new_run_ids: List[str] = []
        for target in selected_targets:
            # 重试 = 新建 batch_role='retry_run' 子 run，原终态绝不改写
            outcome = self._run_target_safe(-1, target, retry_count=1)
            # 标记 retry_run 语义与 retry_count
            with self.single_writer_lock:
                if outcome["run_id"] and outcome["run_id"] not in self._run_ids:
                    self._run_ids.append(outcome["run_id"])
                key = target["target_key"]
                self._states[key] = str(outcome.get("status_7", "failed"))
            new_run_ids.append(outcome["run_id"])
        self._audit("batch_retried", self.batch_id,
                    f"new_runs={len(new_run_ids)}")
        return {
            "batch_id": self.batch_id,
            "new_run_ids": new_run_ids,
            "skipped_success_targets": skipped_success,
            "original_terminal_unchanged": True,
        }

    def _progress_snapshot(self) -> Dict[str, Any]:
        return {
            "done": int(self._progress.get("done", 0)),
            "total": int(self._progress.get("total", 0)),
            "percent": int(self._progress.get("percent", 0)),
            "current_target": str(self._progress.get("current_target", "")),
            "retry_count": int(self._progress.get("retry_count", 0)),
            "status_7": self._terminal,
            "finished": self._terminal in {
                "success", "partial_success", "failed", "timeout",
                "cancelled", "interrupted",
            },
        }

    def resume_from_db(self, batch_id: str) -> bool:
        """P0-14：进程重启后从 ``task_logs`` 恢复；未终态置 interrupted，
        绝不重跑已成功目标。"""
        parent = self.aggregation_service.find_parent_row(batch_id)
        if parent is None:
            return False
        sem = read_batch_semantics(parent)
        self.batch_id = batch_id
        self.parent_run_id = sem.run_id
        self._run_ids = list(sem.run_ids)
        self._progress = dict(sem.progress)
        self._command_hash = sem.command_hash
        self._command = sem.command
        self._params_batch = {"command": sem.command,
                              "command_hash": sem.command_hash}
        rows = self.aggregation_service.load_by_ids(sem.run_ids)
        recovered = False
        for row in rows:
            child = read_batch_semantics(row)
            if not child.is_batch or child.batch_role == "batch":
                continue
            key = child.target_key or child.run_id
            if child.status_7 in ("pending", "running"):
                self._states[key] = "interrupted"
                recovered = True
            else:
                self._states[key] = child.status_7
        if sem.status_7 in ("pending", "running"):
            self._states.setdefault(f"{batch_id}:pending", "interrupted")
            recovered = True
        terminal = self._derive_batch_terminal()
        if recovered or terminal != sem.status_7:
            self._finish_terminal(terminal if terminal != "running" else "interrupted")
        else:
            self._terminal = sem.status_7
        return True


# ── 进程内批次注册表（单机单实例；重启后由 resume_from_db 恢复） ──────────────

class BatchRegistry:
    """按 ``batch_id`` 索引活跃编排器（进程内 ``dict`` + 锁，无分布式组件）。"""

    def __init__(self) -> None:
        self._items: Dict[str, BatchOrchestrator] = {}
        self._lock = threading.Lock()

    def register(self, orchestrator: BatchOrchestrator) -> None:
        with self._lock:
            self._items[orchestrator.batch_id] = orchestrator

    def get(self, batch_id: str) -> Optional[BatchOrchestrator]:
        with self._lock:
            return self._items.get(batch_id)

    def remove(self, batch_id: str) -> None:
        with self._lock:
            self._items.pop(batch_id, None)

    def clear(self) -> None:
        with self._lock:
            self._items.clear()
        BatchOrchestrator.reset_idempotency_index()


batch_registry = BatchRegistry()


__all__ = [
    "BatchOrchestrator", "BatchRegistry", "batch_registry",
    "TaskCenterRunAdapter", "BatchConfirmRequired", "BatchCredentialError",
    "BatchNotRunning", "UNSUPPORTED_MESSAGE",
]
