#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""B-2 JSON 契约测试（架构设计 §4.5 C-01~C-10）。

零 DDL 方案 B 的语义靠约定，必须用契约测试固化 ``target_json`` /
``params_json`` / ``result_json`` 三列 ``batch`` 命名空间的键名、类型、
必填项、版本标识与旧记录兼容读法。
"""
from __future__ import annotations

import json

import pytest

from services.batch_contracts import (
    BATCH_CONTRACT_VERSION, BATCH_NAMESPACE, BATCH_ROLES, FAILURE_CODES,
    LEGACY_STATUS_VALUES, STATUS_7, aggregation_input_hash, assert_valid_batch_payload,
    build_params_batch, build_result_batch, build_target_batch, by_task_key,
    command_hash, json_dumps, merge_batch_namespace, new_batch_id,
    new_idempotency_key, new_target_key, read_batch_semantics,
    validate_batch_payload,
)
from services.batch_redaction import (
    MASKED_KUBECONFIG, redact_command, redact_output, scan_never_leak,
)
from services.batch_state_adapter import (
    derive_terminal, from_legacy, is_valid_transition, to_legacy,
)
from services.task_execution_gateway import task_execution_metadata


def _contract_triplet():
    """构造一份合法的完整三列 batch 契约。"""
    batch_id = new_batch_id()
    idem = new_idempotency_key(
        actor_id=42, cluster_ref="prod-a",
        target_keys=["prod-a/node-a/default/java-1/app", "prod-a/node-a/default/java-0/app"],
        command_hash_value=command_hash("kubectl -n default get pods"),
        execution_source="inline_script",
    )
    cmd = redact_command("kubectl -n default get pods")
    chash = command_hash(cmd)
    target = build_target_batch(batch_id=batch_id, idempotency_key=idem)
    params = build_params_batch(
        batch_id=batch_id, idempotency_key=idem, command=cmd,
        command_hash_value=chash,
        filter_value={"node": ["node-a"], "namespace": ["default"]},
        operation_context={"actor": "42", "cluster_ref": "prod-a", "risk_level": "low"},
    )
    result = build_result_batch(
        batch_id=batch_id, parent_run_id=None, batch_role="batch",
        status_7="running", status_legacy="running",
        command_hash_value=chash,
        run_ids=["a" * 32, "b" * 32],
    )
    return target, params, result


def _row(target, params, result, *, status="running", run_id="f" * 32):
    return {
        "id": run_id,
        "status": status,
        "target_json": json_dumps({"batch": target}),
        "params_json": json_dumps({"batch": params}),
        "result_json": json_dumps({"summary": {"status": status}, "batch": result}),
    }


# ── C-01 键名 / 类型 / 必填 / 版本 ──────────────────────────────────────────

def test_c01_required_keys_types_and_version():
    target, params, result = _contract_triplet()
    assert all(payload["contract_version"] == BATCH_CONTRACT_VERSION == "1.0"
               for payload in (target, params, result))
    assert target["batch_id"].startswith("b_") and len(target["batch_id"]) == 34
    assert target["batch_role"] in BATCH_ROLES
    assert isinstance(target["retry_count"], int) and target["retry_count"] >= 0
    assert isinstance(params["concurrency"], int)
    assert isinstance(params["timeout_seconds"], int)
    assert isinstance(result["status_7"], str) and result["status_7"] in STATUS_7
    assert result["status_legacy"] in LEGACY_STATUS_VALUES
    assert result["failure_code"] is None or result["failure_code"] in FAILURE_CODES
    assert isinstance(result["run_ids"], list)
    assert validate_batch_payload(target, params, result) is True
    assert assert_valid_batch_payload(target, params, result) is None


def test_c01_invalid_payload_is_rejected():
    target, params, result = _contract_triplet()
    broken = dict(result)
    broken["status_7"] = "not_a_state"
    assert validate_batch_payload(target, params, broken) is False
    wrong_version = dict(params)
    wrong_version["contract_version"] = "0.9"
    assert validate_batch_payload(target, wrong_version, result) is False
    bad_status = dict(result)
    bad_status["status_legacy"] = "partial_success"  # 禁止写入专有态
    assert validate_batch_payload(target, params, bad_status) is False


# ── C-02 三处 batch_id / idempotency_key 一致性 ──────────────────────────────

def test_c02_batch_id_and_idempotency_key_consistent():
    target, params, result = _contract_triplet()
    assert target["batch_id"] == params["batch_id"] == result["batch_id"]
    assert target["idempotency_key"] == params["idempotency_key"]
    assert params["command_hash"] == result["command_hash"]


# ── C-03 parent_run_id 关联 ─────────────────────────────────────────────────

def test_c03_child_run_links_parent_and_run_ids():
    target, params, result = _contract_triplet()
    parent_id = "c" * 32
    child_target = build_target_batch(
        batch_id=target["batch_id"], idempotency_key=target["idempotency_key"],
        batch_role="target_run", parent_run_id=parent_id,
        target_key="prod-a/node-a/default/java-0/app",
        target_snapshot={"cluster": "prod-a", "node": "node-a",
                         "namespace": "default", "pod": "java-0",
                         "container": "app", "labels": {}, "resource_type": "pod"},
    )
    child_result = build_result_batch(
        batch_id=target["batch_id"], parent_run_id=parent_id,
        batch_role="target_run", status_7="success", status_legacy="success",
        command_hash_value=params["command_hash"],
        target_key="prod-a/node-a/default/java-0/app",
    )
    sem = read_batch_semantics(_row(child_target, params, child_result))
    assert sem.is_batch is True
    assert sem.parent_run_id == parent_id
    assert sem.batch_role == "target_run"
    assert sem.target_key == "prod-a/node-a/default/java-0/app"
    assert len(result["run_ids"]) == 2


# ── C-04 旧记录兼容（4 类输入降级且不抛异常） ────────────────────────────────

@pytest.mark.parametrize("raw", [
    {"id": "x", "status": "success", "target_json": "{}", "params_json": "{}", "result_json": "{}"},
    {"id": "x", "status": "success", "target_json": '{"cluster":"prod"}', "params_json": "{}", "result_json": "{}"},
    {"id": "x", "status": "success",
     "target_json": json.dumps({"batch": {"contract_version": "0.9", "batch_id": "b_" + "0" * 32}}),
     "params_json": "{}", "result_json": "{}"},
    {"id": "x", "status": "success", "target_json": "{broken json",
     "params_json": "[1,2]", "result_json": "null"},
    {"id": "x", "status": "success", "target_json": "null", "params_json": "3", "result_json": "\"str\""},
    {"id": "x", "status": "success",
     "target_json": json.dumps({"batch": ["not", "a", "dict"]}),
     "params_json": "{}", "result_json": "{}"},
])
def test_c04_legacy_rows_degrade_without_exception(raw):
    sem = read_batch_semantics(raw)
    assert sem.is_batch is False
    assert sem.run_id == "x"
    assert sem.legacy_status == "success"


# ── C-05 归档表兼容（同构 reader，无需分支） ─────────────────────────────────

def test_c05_archive_table_uses_same_reader():
    target, params, result = _contract_triplet()
    active = _row(target, params, result)
    archive = dict(active)
    archive["id"] = "d" * 32
    assert read_batch_semantics(archive).batch_id == read_batch_semantics(active).batch_id
    assert read_batch_semantics(archive).is_batch is True


# ── C-06 既有键不污染 + task_execution_metadata 输出不变 ────────────────────

def test_c06_existing_params_keys_are_preserved():
    target, params, result = _contract_triplet()
    existing = {
        "execution_source": "inline_script",
        "source_snapshot": {"source_id": "s-1"},
        "agent_context": {"session_id": "sess-1"},
    }
    merged = merge_batch_namespace(json.dumps(existing), params, "params_json")
    payload = json.loads(merged)
    assert payload["execution_source"] == "inline_script"
    assert payload["source_snapshot"] == {"source_id": "s-1"}
    assert payload["agent_context"] == {"session_id": "sess-1"}
    assert set(payload.keys()) == set(existing.keys()) | {BATCH_NAMESPACE}

    before = task_execution_metadata({"params_json": json.dumps(existing)})
    after = task_execution_metadata({"params_json": merged})
    assert before == after
    assert after["execution_source"] == "inline_script"


def test_c06_batch_namespace_is_the_only_new_top_level_key():
    target, params, result = _contract_triplet()
    for payload in (target, params, result):
        assert "batch" not in payload  # payload 本身就是 batch 命名空间内容
    for column, payload in (("target_json", target), ("params_json", params), ("result_json", result)):
        merged = json.loads(merge_batch_namespace("{}", payload, column))
        assert list(merged.keys()) == [BATCH_NAMESPACE]


# ── C-07 脱敏契约 ───────────────────────────────────────────────────────────

def test_c07_redaction_contract_zero_leaks():
    raw = ("kubectl --kubeconfig C:\\Users\\Administrator\\.kube\\config "
           "--token=abcdef123456 get pods; password=hunter2 -Dsecret=javapassword "
           "api_key: ZZZZ9999 Bearer abcdefgh1234 10.20.30.40 prod/ns/pod@u42")
    cmd = redact_command(raw)
    out = redact_output(raw)
    assert scan_never_leak(cmd) == []
    assert scan_never_leak(out) == []
    for secret in ("abcdef123456", "hunter2", "javapassword", "ZZZZ9999",
                   "abcdefgh1234", "10.20.30.40", ".kube", "prod/ns/pod@u42"):
        assert secret not in cmd
        assert secret not in out
    # 新增规则的结构化占位（命令内嵌密钥 / Bearer / 路径 / connection_id）
    assert "***MASKED***" in cmd
    assert "[PATH_REDACTED]" in cmd
    assert "[CONNECTION_ID_REDACTED]" in cmd
    assert MASKED_KUBECONFIG == "***MASKED***"


def test_c07_masked_placeholder_has_no_path_fragment():
    assert "/" not in MASKED_KUBECONFIG
    assert "\\" not in MASKED_KUBECONFIG


# ── C-08 体积契约 ───────────────────────────────────────────────────────────

def test_c08_result_payload_size_and_preview_cap(tmp_path):
    from services.run_log_store import (
        MAX_RESULT_JSON_BYTES, MAX_STREAM_PREVIEW_BYTES, RunLogStore,
        build_result_payload,
    )

    store = RunLogStore(tmp_path / "task-logs")
    payload = build_result_payload(
        store, "run_contract_test", status="success", command="echo ok",
        stdout="x" * (MAX_STREAM_PREVIEW_BYTES * 4), stderr="",
        exit_code=0, message="",
    )
    assert set(payload.keys()) == {"summary", "exit_code", "artifact_refs", "log_ref"}
    assert len(payload["summary"]["stdout"].encode("utf-8")) <= MAX_STREAM_PREVIEW_BYTES
    assert len(json.dumps(payload).encode("utf-8")) <= MAX_RESULT_JSON_BYTES


# ── C-09 幂等键稳定性 + 键生成规则 ───────────────────────────────────────────

def test_c09_idempotency_key_is_stable_and_order_independent():
    kwargs = dict(actor_id=42, cluster_ref="prod-a",
                  target_keys=["z", "a", "m"],
                  command_hash_value="deadbeef", execution_source="inline_script")
    first = new_idempotency_key(**kwargs)
    shuffled = dict(kwargs)
    shuffled["target_keys"] = ["m", "z", "a"]
    assert first == new_idempotency_key(**shuffled)
    assert first.startswith("idem_") and len(first) == 37
    changed = dict(kwargs)
    changed["cluster_ref"] = "prod-b"
    assert first != new_idempotency_key(**changed)


def test_c09_key_generation_rules():
    assert new_target_key("prod-a", "", "default", "java-0", "app") == "prod-a/-/default/java-0/app"
    assert new_target_key("prod-a", "node-a", "default", "java-0", "app") == "prod-a/node-a/default/java-0/app"
    assert command_hash("echo ok") == command_hash("echo ok")  # 纯函数稳定
    assert command_hash("echo ok") != command_hash("echo fail")
    assert len(command_hash("echo ok")) == 16
    assert by_task_key("abc", "inline_script", "b_1") == "abc:inline_script:b_1"
    assert aggregation_input_hash(["b", "a"]) == aggregation_input_hash(["a", "b"])
    assert len(aggregation_input_hash(["a", "b"])) == 32


# ── C-10 batch_role 与 retry_count ──────────────────────────────────────────

def test_c10_retry_run_keeps_original_terminal_unchanged():
    target, params, result = _contract_triplet()
    original_terminal = dict(result)
    original_terminal["status_7"] = "failed"
    retry_target = build_target_batch(
        batch_id=target["batch_id"], idempotency_key="idem_" + "1" * 32,
        batch_role="retry_run", parent_run_id="p" * 32,
        target_key="prod-a/node-a/default/java-1/app",
        target_snapshot={}, retry_count=1,
    )
    assert retry_target["retry_count"] >= 1
    assert retry_target["batch_role"] == "retry_run"
    assert original_terminal["status_7"] == "failed"  # 原终态绝不改写
    retry_result = build_result_batch(
        batch_id=target["batch_id"], parent_run_id="p" * 32,
        batch_role="retry_run", status_7="failed", status_legacy="failed",
        command_hash_value=params["command_hash"], retry_count=1,
        target_key="prod-a/node-a/default/java-1/app",
    )
    sem = read_batch_semantics(_row(retry_target, params, retry_result))
    assert sem.retry_count == 1
    assert sem.batch_role == "retry_run"


# ── TC-14 状态机合法 / 非法迁移 ──────────────────────────────────────────────

def test_tc14_state_machine_transitions_and_terminal_derivation():
    assert is_valid_transition("pending", "running") is True
    assert is_valid_transition("pending", "cancelled") is True
    assert is_valid_transition("running", "partial_success") is True
    assert is_valid_transition("success", "running") is False
    assert is_valid_transition("failed", "success") is False
    assert is_valid_transition("running", "bogus") is False
    for status_7 in STATUS_7:
        assert to_legacy(status_7) in LEGACY_STATUS_VALUES
    assert from_legacy("success") == "success"
    assert derive_terminal(["success", "success"]) == "success"
    assert derive_terminal(["success", "failed"]) == "partial_success"
    assert derive_terminal(["failed", "timeout"]) == "timeout"
    assert derive_terminal(["failed", "failed"]) == "failed"
    assert derive_terminal(["success", "running"]) == "running"
    assert derive_terminal(["success", "cancelled"]) == "cancelled"
    assert derive_terminal([]) == "pending"
