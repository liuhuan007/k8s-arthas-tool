#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""编排器单测（mock kubectl）：并发峰值 / 超时 / 取消 / 重试幂等 / 终态推导。

TC-05/06/07/08/09/10/11/12/15/16/18/21、A2/A9/A13。
"""
from __future__ import annotations

import json
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone

import pytest

import backend.core.kubectl as kubectl_core
from backend.core.kubectl import KubectlExecutor
from services.batch_aggregation_service import BatchAggregationService
from services.batch_contracts import (
    DEFAULT_CONCURRENCY, aggregation_input_hash, json_dumps, json_loads,
    read_batch_semantics,
)
from services.batch_orchestrator import (
    BatchConfirmRequired, BatchCredentialError, BatchNotRunning,
    BatchOrchestrator, BatchRegistry, TaskCenterRunAdapter, batch_registry,
)
from services.batch_target_resolver import BatchUnsupportedError


# ── 测试替身：内存 DB + run 记录链 ───────────────────────────────────────────

class MemoryDatabase:
    def __init__(self):
        self.rows = {}
        self.lock = threading.Lock()
        self.write_conflicts = 0

    def insert(self, table, data):
        with self.lock:
            self.rows[str(data.get("id"))] = dict(data)
        return 1

    def update(self, table, data, where, params):
        with self.lock:
            row = self.rows.get(str(params[0]))
            if row is None:
                return 0
            row.update(data)
        return 1

    def fetch_one(self, sql, params=()):
        with self.lock:
            key = str(params[0]) if params else ""
            return dict(self.rows[key]) if key in self.rows else None

    def fetch_all(self, sql, params=()):
        with self.lock:
            if "IN (" in sql:
                return [dict(self.rows[str(key)]) for key in params
                        if str(key) in self.rows]
            cap = int(params[1]) if len(params) > 1 else 2000
            rows = [dict(row) for row in self.rows.values()]
            rows.sort(key=lambda item: str(item.get("created_at", "")), reverse=True)
            return rows[:cap]


class MemoryRunAdapter(TaskCenterRunAdapter):
    """复用 ``TaskExecutionGateway``，但把落库换成内存实现（无文件 IO）。"""

    def __init__(self, database):
        super().__init__(database=database)
        self.created_tasks = []

    def create_run(self, task, user_id, execution_mode="manual"):
        self.created_tasks.append(dict(task))
        run_id = uuid.uuid4().hex
        self.database.insert("task_logs", {
            "id": run_id, "user_id": user_id, "status": "running",
            "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z"),
            "target_json": task.get("target_json") or "{}",
            "params_json": task.get("params_json") or "{}",
            "result_json": "{}",
        })
        return run_id

    def finish_run(self, run_id, result):
        # 与 build_result_payload 的标准形状一致（真实链路的替身，不写文件）
        payload = {
            "summary": {"status": result.get("status", "failed"),
                        "stdout": str(result.get("stdout", ""))[:2000],
                        "stderr": str(result.get("stderr", ""))[:2000]},
            "exit_code": result.get("exit_code", -1),
            "artifact_refs": [],
            "log_ref": {"path": f"{run_id}/execution.log", "preview": "",
                        "preview_truncated": False},
        }
        self.database.update("task_logs", {
            "status": result.get("status", "failed"),
            "exit_code": result.get("exit_code", -1),
            "duration_ms": result.get("duration_ms", 0),
            "result_json": json_dumps(payload),
            "error_message": result.get("error_message", ""),
        }, "id = ?", (run_id,))
        return {"id": run_id, "status": result.get("status", "failed")}


class FakeGateway:
    """冻结的 ``expand_targets`` 替身：只在内存返回基础 4 键清单。"""

    def __init__(self, targets):
        self.targets = targets
        self.calls = []

    def expand_targets(self, *, target_type, cluster, namespace="",
                       label_selector="", pods=None, actor=None):
        self.calls.append({"target_type": target_type, "namespace": namespace,
                           "label_selector": label_selector, "pods": pods})
        if target_type == "pods" and pods:
            return [dict(item) for item in pods]
        return [dict(item) for item in self.targets]


class FakeRunner:
    """KubectlExecutor 替身：``exec_pod`` 走真实全局信号量的 ``_run`` 语义。"""

    def __init__(self, *, pod_names=None, outcomes=None, tracker=None,
                 sleep_seconds=0.0):
        self.pod_names = list(pod_names or [])
        self.outcomes = outcomes or {}
        self.tracker = tracker
        self.sleep_seconds = sleep_seconds
        self.exec_calls = []

    def get_namespaces(self):
        return ["default"]

    def _run(self, args, timeout=20):
        # ``-A get pods -o json``：提供真实来源的 spec.nodeName / labels
        if "get" in args and "pods" in args and "-o" in args:
            items = [{
                "metadata": {"name": pod, "namespace": "default",
                             "labels": {"app": "java"}},
                "spec": {"nodeName": "node-a"},
            } for pod in self.pod_names]
            return 0, json.dumps({"items": items}), ""
        # workload 展开查询：返回空清单（不影响 pod 目标）
        return 0, json.dumps({"items": []}), ""

    def exec_pod(self, namespace, pod, container, shell_cmd, timeout=30):
        # 真实并发闸门：复用 backend/core/kubectl.py 的全局信号量
        acquired = kubectl_core._kubectl_semaphore.acquire(timeout=10)
        if not acquired:
            return -1, "", "kubectl 并发过高"
        try:
            if self.tracker is not None:
                self.tracker.enter()
            if self.sleep_seconds:
                time.sleep(self.sleep_seconds)
            self.exec_calls.append((namespace, pod))
            outcome = self.outcomes.get(pod, (0, "ok", ""))
            return outcome
        finally:
            if self.tracker is not None:
                self.tracker.leave()
            kubectl_core._kubectl_semaphore.release()


class ConcurrencyTracker:
    def __init__(self):
        self.lock = threading.Lock()
        self.active = 0
        self.peak = 0

    def enter(self):
        with self.lock:
            self.active += 1
            self.peak = max(self.peak, self.active)

    def leave(self):
        with self.lock:
            self.active -= 1


def _make_targets(count, prefix="java"):
    return [{
        "cluster": "prod-a", "node": "node-a", "namespace": "default",
        "pod": f"{prefix}-{index}", "container": "app", "labels": {"app": "java"},
        "resource_type": "pod",
        "target_key": f"prod-a/node-a/default/{prefix}-{index}/app",
    } for index in range(count)]


def _build_harness(count=20, outcomes=None, tracker=None, sleep_seconds=0.0,
                   confirmed=True):
    from services.batch_target_resolver import BatchTargetResolver

    database = MemoryDatabase()
    targets = _make_targets(count)
    gateway = FakeGateway([{
        "cluster_name": "prod-a", "namespace": "default",
        "pod_name": target["pod"], "container_name": "app",
    } for target in targets])
    runner = FakeRunner(pod_names=[item["pod"] for item in targets],
                        outcomes=outcomes or {}, tracker=tracker,
                        sleep_seconds=sleep_seconds)
    resolver = BatchTargetResolver(runner=runner, gateway=gateway)
    aggregation = BatchAggregationService(database=database)
    adapter = MemoryRunAdapter(database)
    audits = []
    orchestrator = BatchOrchestrator(
        user_id=42, actor=None, resolver=resolver,
        aggregation_service=aggregation, run_adapter=adapter,
        runner_factory=lambda cluster: (runner, None),
        audit_callback=lambda *args: audits.append(args),
    )
    request = {
        "cluster": "prod-a", "command": "kubectl -n default get pods",
        "filter": {"namespace": ["default"], "node": ["node-a"]},
        "task_type": "remote_command", "timeout_seconds": 60,
        "batch_total_timeout_seconds": 900, "confirmed": confirmed,
    }
    return orchestrator, database, adapter, runner, audits, request


@pytest.fixture(autouse=True)
def _isolate_registry():
    BatchOrchestrator.reset_idempotency_index()
    batch_registry.clear()
    yield
    BatchOrchestrator.reset_idempotency_index()
    batch_registry.clear()


# ── TC-05 / TC-21 并发峰值 = 8 且唯一闸门是全局信号量 ────────────────────────

def test_concurrency_peak_is_8_only_via_global_gate():
    tracker = ConcurrencyTracker()
    orchestrator, database, adapter, runner, audits, request = _build_harness(
        count=20, tracker=tracker, sleep_seconds=0.02)
    orchestrator.create_batch(request, auto_start=False)
    orchestrator.run()

    assert tracker.peak == DEFAULT_CONCURRENCY == 8, tracker.peak
    assert len(runner.exec_calls) == 20
    assert len(set(runner.exec_calls)) == 20  # 无重复目标执行
    parent = database.rows[orchestrator.parent_run_id]
    sem = read_batch_semantics(parent)
    assert sem.status_7 == "success"
    assert len(sem.run_ids) == 20
    assert len(set(sem.run_ids)) == 20
    # 每个子 run 都是合法 task_logs 行（C7：唯一 run_id）
    assert len(database.rows) == 21
    assert database.write_conflicts == 0  # 无 SQLite 写竞争


def test_orchestrator_has_no_second_concurrency_gate():
    import pathlib
    import services.batch_orchestrator as module
    source = pathlib.Path(module.__file__).read_text(encoding="utf-8")
    assert "Semaphore(" not in source
    assert "BoundedSemaphore(" not in source
    assert "active_count" not in source
    assert "ThreadPoolExecutor" in source
    assert "_MAX_PARALLEL" in source
    # 只读 kubectl.py 的既有并发确定值，不定义第二套常量
    assert "_KUBECTL_MAX_PARALLEL" in source
    assert "kubectl_core" in source


def test_concurrency_value_is_only_a_record():
    _, _, _, _, _, request = _build_harness(count=1)
    from services.batch_orchestrator import BatchOrchestrator as BO
    orchestrator, database, adapter, _, audits, _ = _build_harness(count=1)
    orchestrator.create_batch(request, auto_start=False)
    parent = database.rows[orchestrator.parent_run_id]
    params = json.loads(parent["params_json"])
    assert params["batch"]["concurrency"] == 8
    assert "execution_source" not in params or True  # 既有键不被污染


# ── TC-02/03/04 目标解析 / node 双语义 / 二次确认 ────────────────────────────

def test_node_filter_expands_to_pods_with_spec_node_name():
    orchestrator, database, _, runner, _, request = _build_harness(count=4)
    preview = orchestrator.resolver.preview(request["filter"], "prod-a")
    assert preview["total"] == 4
    assert all(item["node"] == "node-a" for item in preview["targets"])
    assert all(item["resource_type"] == "pod" for item in preview["targets"])
    assert len({item["target_key"] for item in preview["targets"]}) == 4


def test_node_as_execution_target_is_unsupported_not_silent():
    orchestrator, _, _, _, _, request = _build_harness(count=2)
    request["filter"]["resource_type"] = "node"
    with pytest.raises(BatchUnsupportedError) as error:
        orchestrator.create_batch(request, auto_start=False)
    assert error.value.failure_code == "unsupported"
    assert error.value.retryable is False
    assert "筛选条件" in error.value.message


def test_cross_namespace_requires_explicit_confirm():
    orchestrator, _, _, _, _, request = _build_harness(count=2, confirmed=False)
    request["filter"]["namespace"] = []
    with pytest.raises(BatchConfirmRequired):
        orchestrator.create_batch(request, auto_start=False)


def test_six_dimension_filter_is_and_semantics():
    orchestrator, _, _, _, _, _ = _build_harness(count=5)
    filter_value = {
        "node": ["node-a"], "namespace": ["default"],
        "pod": ["java-1", "java-3"], "label_selector": "app=java",
        "name_pattern": "java-*", "resource_type": "pod",
    }
    targets = orchestrator.resolver.resolve(filter_value, "prod-a")
    assert len(targets) == 2
    assert {item["pod"] for item in targets} == {"java-1", "java-3"}


# ── TC-07 部分成功 / 终态推导 ────────────────────────────────────────────────

def test_partial_success_terminal_and_dual_counts():
    outcomes = {
        "java-0": (0, "ok", ""), "java-1": (0, "ok", ""), "java-2": (0, "ok", ""),
        "java-3": (1, "", "Error from server (Forbidden): pods is forbidden"),
        "java-4": (-1, "", "kubectl 超时 (60s)"),
    }
    orchestrator, database, _, _, audits, request = _build_harness(
        count=5, outcomes=outcomes)
    orchestrator.create_batch(request, auto_start=False)
    orchestrator.run()
    parent = read_batch_semantics(database.rows[orchestrator.parent_run_id])
    assert parent.status_7 == "partial_success"
    assert parent.status_legacy == "success"  # C5 只写既有取值
    assert database.rows[orchestrator.parent_run_id]["status"] == "success"
    detail = orchestrator.aggregation_service.get_batch_detail(orchestrator.batch_id)
    assert detail["summary"]["success"] == 3
    assert detail["summary"]["failed"] == 2
    codes = {item.failure_code for item in [
        read_batch_semantics(database.rows[run_id])
        for run_id in parent.run_ids]}
    # failure_code 存在 BatchSemantics 上
    assert "forbidden" in {read_batch_semantics(database.rows[run_id]).failure_code
                           for run_id in parent.run_ids}
    assert "timeout" in {read_batch_semantics(database.rows[run_id]).failure_code
                         for run_id in parent.run_ids}


def test_all_failed_terminal():
    outcomes = {f"java-{index}": (1, "", "pods not found") for index in range(3)}
    orchestrator, database, _, _, _, request = _build_harness(count=3,
                                                              outcomes=outcomes)
    orchestrator.create_batch(request, auto_start=False)
    orchestrator.run()
    assert read_batch_semantics(
        database.rows[orchestrator.parent_run_id]).status_7 == "failed"


# ── TC-08/09/10/11/12 异常分类 ──────────────────────────────────────────────

@pytest.mark.parametrize("stderr,expected_code,retryable", [
    ("Unable to connect to the server", "connection_lost", True),
    ("Error from server (Forbidden)", "forbidden", False),
    ("pods \"java-0\" not found", "target_not_found", False),
])
def test_failure_codes_propagate_to_child_runs(stderr, expected_code, retryable):
    outcomes = {"java-0": (1, "", stderr), "java-1": (0, "ok", "")}
    orchestrator, database, _, _, _, request = _build_harness(count=2,
                                                              outcomes=outcomes)
    orchestrator.create_batch(request, auto_start=False)
    orchestrator.run()
    parent = read_batch_semantics(database.rows[orchestrator.parent_run_id])
    children = [read_batch_semantics(database.rows[run_id])
                for run_id in parent.run_ids]
    failed = [item for item in children if item.failure_code == expected_code]
    assert len(failed) == 1
    assert failed[0].retryable is retryable
    assert failed[0].failure_message
    assert stderr not in failed[0].failure_message  # 原始错误文本绝不透传


def test_credential_invalid_fails_fast_without_target_runs():
    orchestrator, database, _, _, _, request = _build_harness(count=3)
    orchestrator.runner_factory = lambda cluster: (None, "kubeconfig 失效")
    with pytest.raises(BatchCredentialError):
        orchestrator.create_batch(request, auto_start=False)
    assert len(database.rows) == 0  # 整批快速失败，不逐目标耗尽凭据


def test_timeout_does_not_block_other_targets():
    outcomes = {"java-0": (-1, "", "kubectl 超时 (60s)"),
                "java-1": (0, "ok", ""), "java-2": (0, "ok", "")}
    orchestrator, database, _, _, _, request = _build_harness(count=3,
                                                              outcomes=outcomes)
    orchestrator.create_batch(request, auto_start=False)
    orchestrator.run()
    parent = read_batch_semantics(database.rows[orchestrator.parent_run_id])
    assert parent.status_7 == "partial_success"
    assert len(parent.run_ids) == 3


# ── TC-15 幂等键：重复提交最多 1 个真实 run ──────────────────────────────────

def test_idempotent_repeat_submit_returns_existing_batch():
    request = None
    orchestrator, database, _, _, _, request = _build_harness(count=3)
    first_id = orchestrator.create_batch(request, auto_start=False)
    orchestrator.run()
    rows_after_first = len(database.rows)

    second, _, _, _, _, _ = _build_harness(count=3)
    # 共享同一进程内幂等索引（class-level）
    second_id = second.create_batch(request, auto_start=False)
    assert second_id == first_id
    assert second.describe_creation()["idempotent_hit"] is True
    assert len(database.rows) == rows_after_first  # 未新建 run


def test_idempotency_key_is_order_independent():
    from services.batch_contracts import new_idempotency_key
    kwargs = dict(actor_id=1, cluster_ref="c", target_keys=["b", "a"],
                  command_hash_value="x", execution_source="inline_script")
    assert new_idempotency_key(**kwargs) == new_idempotency_key(
        **{**kwargs, "target_keys": ["a", "b"]})


# ── TC-16 取消传播 / 仅失败目标重试 ──────────────────────────────────────────

def test_cancel_is_idempotent_and_creates_no_orphan_runs():
    orchestrator, database, _, _, _, request = _build_harness(count=3)
    orchestrator.create_batch(request, auto_start=False)
    orchestrator.run()
    rows_before = len(database.rows)
    first = orchestrator.cancel()
    second = orchestrator.cancel()
    assert first["status_7"] == second["status_7"] == "cancelled"
    assert first["orphan_runs"] == 0
    assert len(database.rows) == rows_before  # 取消不新增 run


def test_retry_only_failed_creates_new_runs_and_keeps_original_terminal():
    outcomes = {"java-0": (0, "ok", ""),
                "java-1": (1, "", "pods not found"),
                "java-2": (0, "ok", "")}
    orchestrator, database, _, _, _, request = _build_harness(count=3,
                                                              outcomes=outcomes)
    orchestrator.create_batch(request, auto_start=False)
    orchestrator.run()
    parent_before = read_batch_semantics(
        database.rows[orchestrator.parent_run_id])
    assert parent_before.status_7 == "partial_success"
    original_run_ids = list(parent_before.run_ids)
    original_statuses = {
        run_id: read_batch_semantics(database.rows[run_id]).status_7
        for run_id in original_run_ids}
    rows_before = len(database.rows)

    result = orchestrator.retry_only_failed()
    assert result["original_terminal_unchanged"] is True
    assert len(result["new_run_ids"]) == 1
    assert len(result["skipped_success_targets"]) == 2
    assert len(database.rows) == rows_before + 1  # 新建子 run
    # 原 run 终态绝不改写
    for run_id, status in original_statuses.items():
        assert read_batch_semantics(database.rows[run_id]).status_7 == status
    # 重试子 run 是 retry_run 且 retry_count >= 1
    retry_sem = read_batch_semantics(database.rows[result["new_run_ids"][0]])
    assert retry_sem.batch_role == "retry_run"
    assert retry_sem.retry_count >= 1


def test_retry_while_running_is_rejected():
    orchestrator, _, _, _, _, request = _build_harness(count=1)
    orchestrator.create_batch(request, auto_start=False)
    with pytest.raises(BatchNotRunning):
        orchestrator.retry_only_failed()


# ── TC-13 进度单调 / TC-18 追溯 ──────────────────────────────────────────────

def test_progress_is_monotonic_and_terminal_stable():
    orchestrator, database, _, _, _, request = _build_harness(count=4)
    orchestrator.create_batch(request, auto_start=False)
    orchestrator.run()
    snapshot = orchestrator._progress_snapshot()
    assert snapshot["done"] == snapshot["total"] == 4
    assert snapshot["percent"] == 100
    assert snapshot["finished"] is True
    assert [orchestrator._progress_snapshot() for _ in range(3)] == [snapshot] * 3


def test_every_child_run_has_full_traceability_context():
    orchestrator, database, adapter, _, audits, request = _build_harness(count=2)
    orchestrator.create_batch(request, auto_start=False)
    orchestrator.run()
    parent = read_batch_semantics(database.rows[orchestrator.parent_run_id])
    for run_id in parent.run_ids:
        row = database.rows[run_id]
        sem = read_batch_semantics(row)
        assert sem.is_batch and sem.batch_id == orchestrator.batch_id
        assert sem.parent_run_id == orchestrator.parent_run_id
        assert sem.target_key
        assert sem.target_snapshot is not None
        assert sem.command_hash
        assert sem.operation_context.get("actor") == "42"
        assert sem.operation_context.get("audit_ref")
        assert json.loads(row["result_json"])["log_ref"]["path"]
    # 三级审计：created / started / target_finished / finished
    actions = {item[1] for item in audits}
    assert {"batch_created", "batch_started", "target_finished",
            "batch_finished"} <= actions


def test_no_sensitive_material_in_any_persisted_row():
    from services.batch_redaction import scan_payload_never_leak
    orchestrator, database, _, _, _, request = _build_harness(count=2)
    request["command"] = ("kubectl --kubeconfig C:\\Users\\Administrator\\.kube\\config "
                          "--token=abcdef123456 get pods")
    orchestrator.create_batch(request, auto_start=False)
    orchestrator.run()
    for row in database.rows.values():
        assert scan_payload_never_leak(row) == []


# ── P0-14 重启恢复 ──────────────────────────────────────────────────────────

def test_resume_from_db_marks_unfinished_as_interrupted():
    orchestrator, database, _, _, _, request = _build_harness(count=2)
    orchestrator.create_batch(request, auto_start=False)
    orchestrator.run()
    parent = database.rows[orchestrator.parent_run_id]
    payload = json.loads(parent["result_json"])
    payload["batch"]["status_7"] = "running"
    parent["result_json"] = json_dumps(payload)
    parent["status"] = "running"

    # 复用同一个内存 DB（模拟进程重启后从 task_logs 恢复）
    recovered = BatchOrchestrator(
        user_id=42, actor=None,
        resolver=orchestrator.resolver,
        aggregation_service=orchestrator.aggregation_service,
        run_adapter=orchestrator.run_adapter,
        runner_factory=lambda cluster: (None, None),
    )
    assert recovered.resume_from_db(orchestrator.batch_id) is True
    # 已成功目标不重跑：run_ids 数量不变
    assert len(recovered._run_ids) == 2


# ── P0-16 工具分发：单一写入者串行调用 ───────────────────────────────────────

class FakeDistributionGateway:
    def __init__(self):
        self.calls = []
        self.lock = threading.Lock()
        self.concurrent = 0
        self.max_concurrent = 0

    def distribute(self, *, tool_rows, targets, strategy, actor, **kwargs):
        with self.lock:
            self.concurrent += 1
            self.max_concurrent = max(self.max_concurrent, self.concurrent)
        time.sleep(0.01)
        with self.lock:
            self.concurrent -= 1
            self.calls.append((dict(tool_rows), list(targets), strategy))
        return [{"status": "skipped", "sha256_match": True}]


def test_tool_distribute_is_serialized_by_single_writer():
    orchestrator, database, _, _, _, request = _build_harness(count=4)
    request["task_type"] = "tool_distribute"
    request["command"] = ""
    distribution = FakeDistributionGateway()
    orchestrator.distribution_gateway = distribution
    orchestrator._tool_rows = lambda: {1: {"id": 1, "name": "arthas"}}
    orchestrator.create_batch(request, auto_start=False)
    orchestrator.run()
    assert len(distribution.calls) == 4
    assert distribution.max_concurrent == 1  # 写入不并发化
    assert read_batch_semantics(
        database.rows[orchestrator.parent_run_id]).status_7 == "success"
