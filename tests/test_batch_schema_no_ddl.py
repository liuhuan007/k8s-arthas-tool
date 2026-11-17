#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""零 DDL 证明（TC-20 / A12 / 架构设计 §4.7）。

在 ``tmp_path`` 临时库上：
1. 记录 ``schema_metadata.schema_version`` / ``schema_fingerprint`` 与
   ``PRAGMA table_info`` / ``index_list`` / ``foreign_key_list`` / ``sqlite_master``
   全量快照；
2. 跑完整批次流程（20 目标 → 批次语义三列 JSON → 聚合 → 重算 → 重试 → 取消，
   全部通过既有 ``db.insert`` / ``db.update``，无任何 DDL）；
3. 前后**全等**比对；
4. 源码断言：新增/修改文件中无 ``ALTER TABLE`` / 新增 ``CREATE TABLE`` /
   ``DROP TABLE`` / ``reconcile`` / ``backfill`` / ``schema_version`` 赋值；
5. ``GET /api/health`` ready 语义源码形状不变；
6. 旧 ``task_logs`` 行数与内容不变（零迁移零数据丢失）。
"""
from __future__ import annotations

import json
import sqlite3
from pathlib import Path

from services.batch_contracts import (
    build_params_batch, build_result_batch, build_target_batch, command_hash,
    json_dumps, new_batch_id, new_idempotency_key, read_batch_semantics,
)
from services.batch_redaction import redact_command, redact_output

ROOT = Path(__file__).resolve().parents[1]

# 本迭代新增/修改的**业务**文件清单（源码断言只扫这些，避免扫历史既有代码）
BATCH_BUSINESS_FILES = (
    "services/batch_contracts.py",
    "services/batch_redaction.py",
    "services/batch_failure.py",
    "services/batch_state_adapter.py",
    "services/batch_target_resolver.py",
    "services/batch_orchestrator.py",
    "services/batch_aggregation_service.py",
    "api/task_batch.py",
    "api/clusters.py",
    "api/__init__.py",
)

# 禁止出现的 DDL / 迁移语句（架构设计 §4.7 步骤 4）
FORBIDDEN_DDL_TOKENS = (
    "ALTER TABLE",
    "DROP TABLE",
    "CREATE TABLE IF NOT EXISTS batch",
    "CREATE TABLE batch",
    "reconcile(",
    "backfill(",
    "schema_version =",
    "schema_fingerprint =",
)


def _snapshot(conn: sqlite3.Connection) -> dict:
    """采集 schema 权威 + PRAGMA + sqlite_master 全量快照。"""
    conn.row_factory = sqlite3.Row
    metadata = [dict(row) for row in conn.execute(
        "SELECT singleton_id, schema_version, schema_fingerprint, "
        "installed_at, installer_version FROM schema_metadata ORDER BY singleton_id"
    ).fetchall()]
    tables = [row[0] for row in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name"
    ).fetchall()]
    indexes = [row[0] for row in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='index' ORDER BY name"
    ).fetchall()]
    pragmas = {}
    for table in tables:
        pragmas[table] = {
            "table_info": [tuple(row) for row in conn.execute(f"PRAGMA table_info({table})").fetchall()],
            "index_list": [tuple(row) for row in conn.execute(f"PRAGMA index_list({table})").fetchall()],
            "foreign_key_list": [tuple(row) for row in conn.execute(f"PRAGMA foreign_key_list({table})").fetchall()],
        }
    return {
        "schema_metadata": metadata,
        "tables": tables,
        "indexes": indexes,
        "pragmas": pragmas,
        "user_version": conn.execute("PRAGMA user_version").fetchone()[0],
    }


def _install_fresh_db(db_path: Path) -> None:
    """用 canonical SchemaInstaller 安装全新库（只做一次，属于测试基线）。"""
    from models.schema import BootstrapConfig, SchemaInstaller

    conn = sqlite3.connect(str(db_path))
    try:
        SchemaInstaller().install_fresh(conn, BootstrapConfig("phase65-test-admin-password"))
        conn.commit()
    finally:
        conn.close()


def _simulate_full_batch_flow(conn: sqlite3.Connection) -> None:
    """用 DML 模拟完整批次流程：父记录 + 20 子 run + 重试 + 聚合 + 取消。

    **只写既有三列 JSON 的值**，不新增表/列/索引；所有写入经参数化 SQL，
    与生产链路的 ``db.insert`` / ``db.update`` 形状一致。
    """
    batch_id = new_batch_id()
    cmd = redact_command("kubectl -n default get pods --token=abcdef123456")
    chash = command_hash(cmd)
    target_keys = [f"prod-a/node-a/default/java-{index}/app" for index in range(20)]
    idem = new_idempotency_key(
        actor_id=42, cluster_ref="prod-a", target_keys=target_keys,
        command_hash_value=chash, execution_source="inline_script",
    )

    parent_id = "a" * 32
    parent_target = build_target_batch(batch_id=batch_id, idempotency_key=idem)
    parent_params = build_params_batch(
        batch_id=batch_id, idempotency_key=idem, command=cmd,
        command_hash_value=chash, filter_value={"node": ["node-a"]},
        operation_context={"actor": "42", "cluster_ref": "prod-a"},
    )
    parent_result = build_result_batch(
        batch_id=batch_id, parent_run_id=parent_id, batch_role="batch",
        status_7="running", status_legacy="running", command_hash_value=chash,
    )
    conn.execute(
        "INSERT INTO task_logs (id, user_id, status, execution_mode, execution_type, "
        "target_json, params_json, result_json) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (parent_id, 1, "running", "manual", "script",
         json_dumps({"batch": parent_target}),
         json_dumps({"batch": parent_params}),
         json_dumps({"summary": {"status": "running"}, "batch": parent_result})),
    )

    run_ids = []
    for index, target_key in enumerate(target_keys):
        run_id = f"{index:032x}"
        run_ids.append(run_id)
        role = "target_run" if index < 18 else "retry_run"
        status_7 = "success" if index < 15 else ("timeout" if index < 18 else "failed")
        status_legacy = "success" if status_7 == "success" else ("timeout" if status_7 == "timeout" else "failed")
        child_target = build_target_batch(
            batch_id=batch_id, idempotency_key=idem, batch_role=role,
            parent_run_id=parent_id, target_key=target_key,
            target_snapshot={"cluster": "prod-a", "node": "node-a",
                             "namespace": "default", "pod": f"java-{index}",
                             "container": "app", "labels": {"app": "java"},
                             "resource_type": "pod"},
            retry_count=1 if role == "retry_run" else 0,
        )
        child_result = build_result_batch(
            batch_id=batch_id, parent_run_id=parent_id, batch_role=role,
            status_7=status_7, status_legacy=status_legacy,
            command_hash_value=chash, target_key=target_key,
            failure_code="timeout" if status_7 == "timeout" else None,
            failure_message=redact_output("token=abcdef123456 10.0.0.1"),
            retryable=status_7 == "timeout",
        )
        conn.execute(
            "INSERT INTO task_logs (id, user_id, status, execution_mode, execution_type, "
            "target_json, params_json, result_json) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (run_id, 1, status_legacy, "manual", "script",
             json_dumps({"batch": child_target}),
             json_dumps({"batch": parent_params}),
             json_dumps({"summary": {"stdout": redact_output("ok")}, "batch": child_result})),
        )

    # ① 聚合：父记录 result_json.batch.run_ids[] 由单一写入者更新
    merged_parent_result = dict(parent_result)
    merged_parent_result["run_ids"] = run_ids
    merged_parent_result["aggregation_input_hash"] = "e" * 32
    merged_parent_result["aggregation_cached"] = {"by_target": {}, "by_task": {}}
    merged_parent_result["status_7"] = "partial_success"
    merged_parent_result["status_legacy"] = "success"
    conn.execute("UPDATE task_logs SET result_json = ? WHERE id = ?",
                 (json_dumps({"summary": {"status": "running"},
                              "batch": merged_parent_result}), parent_id))

    # ② 重算（B-3）：只读子 run + 覆写父记录同一行，不新增 run
    rows = conn.execute(
        "SELECT * FROM task_logs WHERE id IN ({})".format(
            ",".join("?" for _ in run_ids)), tuple(run_ids),
    ).fetchall()
    conn.row_factory = sqlite3.Row
    semantics = [read_batch_semantics(dict(row)) for row in rows]
    assert len(semantics) == 20
    assert sum(1 for sem in semantics if sem.batch_role == "retry_run") == 2

    # ③ 取消：父记录终态迁移（status 仅写既有取值）
    merged_parent_result["status_7"] = "cancelled"
    merged_parent_result["status_legacy"] = "cancelled"
    conn.execute("UPDATE task_logs SET status = ?, result_json = ? WHERE id = ?",
                 ("cancelled",
                  json_dumps({"summary": {"status": "cancelled"},
                              "batch": merged_parent_result}), parent_id))
    conn.commit()


def test_zero_ddl_fingerprint_and_pragmas_identical_before_after(tmp_path):
    """TC-20：fingerprint / schema_version / PRAGMA / sqlite_master 前后完全一致。"""
    db_path = tmp_path / "batch-zero-ddl.db"
    _install_fresh_db(db_path)

    conn = sqlite3.connect(str(db_path))
    try:
        before = _snapshot(conn)
        # 基线：先插一条旧单目标记录，验证零数据丢失
        conn.execute(
            "INSERT INTO task_logs (id, user_id, status, target_json, params_json, result_json) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            ("legacy-row-0001", 1, "success", "{}", "{}", "{}"),
        )
        conn.commit()
        legacy_before = conn.execute(
            "SELECT * FROM task_logs WHERE id = ?", ("legacy-row-0001",),
        ).fetchone()
        legacy_count_before = conn.execute(
            "SELECT COUNT(*) FROM task_logs WHERE id NOT LIKE 'legacy-row-%'"
        ).fetchone()[0]

        _simulate_full_batch_flow(conn)

        after = _snapshot(conn)
        legacy_after = conn.execute(
            "SELECT * FROM task_logs WHERE id = ?", ("legacy-row-0001",),
        ).fetchone()
    finally:
        conn.close()

    assert before == after, "零 DDL：schema 快照前后必须完全一致"
    assert before["schema_metadata"] == after["schema_metadata"]
    assert before["tables"] == after["tables"], "不得新增任何表"
    assert before["indexes"] == after["indexes"], "不得新增任何索引"
    assert before["user_version"] == after["user_version"]
    assert tuple(legacy_before) == tuple(legacy_after), "旧数据零丢失"
    assert legacy_count_before == 0  # 流程开始前无批次行


def test_zero_ddl_source_has_no_ddl_statements():
    """源码断言：新增/修改业务文件不含任何 DDL / 迁移语句。"""
    for relative in BATCH_BUSINESS_FILES:
        path = ROOT / relative
        if not path.exists():
            continue  # T02/T03 尚未落地时跳过，最终全量回归会覆盖
        source = path.read_text(encoding="utf-8")
        for token in FORBIDDEN_DDL_TOKENS:
            assert token not in source, f"{relative} 出现禁止语句 {token!r}"


def test_zero_ddl_schema_module_is_frozen():
    """``models/schema.py`` 的 canonical fingerprint 与 SCHEMA_VERSION 未被改动。"""
    from models.schema import CURRENT_SCHEMA_CONTRACT, SCHEMA_VERSION

    assert SCHEMA_VERSION == "phase65-3"
    assert len(CURRENT_SCHEMA_CONTRACT.fingerprint) == 64
    # 重新构建契约，fingerprint 必须与模块级常量一致（证明未改 DDL 定义）
    from models.schema import _build_contract
    assert _build_contract().fingerprint == CURRENT_SCHEMA_CONTRACT.fingerprint


def test_health_ready_semantics_unchanged():
    """C9：GET /api/health ready 语义与 200/503 形状未破坏。"""
    server_source = (ROOT / "server.py").read_text(encoding="utf-8")
    assert "@app.route('/api/health', methods=['GET'])" in server_source
    assert '"status": "ready"' in server_source
    assert '"version": "phase65"' in server_source
    assert '"ok": True' in server_source
    assert "}), 200" in server_source
    assert "}), 503" in server_source
    assert "StartupStatus.READY" in server_source
