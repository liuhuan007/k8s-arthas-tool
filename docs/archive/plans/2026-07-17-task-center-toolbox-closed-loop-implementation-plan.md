# 任务中心 × 工具箱执行闭环 Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 让任务中心能够从工具箱选择 `tool_package / script_template / diagnosis_capability / inline_script`，完成来源选择、参数校验、目标解析、预检、后台执行、运行记录、日志产物、下载和证据提升的真实闭环。

**Architecture:** 使用 `TaskSourceRegistry` 统一四类来源目录，使用 `ToolDistributionGateway` 管理工具包分发，使用 `TaskExecutionGateway + TaskRunExecutor` 统一手动、定时、Agent 和一次性执行。`task_logs` 是唯一运行事实；工具箱只维护来源，不维护第二套运行记录。

**Tech Stack:** Python 3.10+, Flask, SQLite, vanilla JavaScript, pytest, Kubernetes/kubectl, Arthas

## Global Constraints

- 当前是新开发系统，直接创建最终 Schema，不编写数据迁移、兼容视图、旧表读取或双写逻辑。
- 执行来源只允许 `tool_package / script_template / diagnosis_capability / inline_script`。
- 最终 Schema 不创建 `script_tools / quick_actions / tool_distributions / task_runs`。
- `task_logs.id == run_id == execution_id`，所有页面、Agent、产物和证据只引用该 ID。
- `task_definitions.target_type` 只表示 node/service/pod/connection；`task_logs.execution_mode` 只表示 manual/scheduled/immediate/agent。
- 预检失败不得创建 run；只有通过预检并进入真实执行后才能创建 `task_logs`。
- 浏览器定时器、Toast、模拟进度和 `echo` 占位脚本不得作为执行成功证据。
- 工具包必须校验本地 `sha256`、Pod 端 `sha256` 和分发目标；压缩包不能直接作为 `launch_command`。
- 工具版本与制品分表：任务固定 `tool_package_id + tool_artifact_id`，不得从同版本其他 artifact 静默回退。
- 目标平台来自 Node 标准标签，RBAC 只增加 `nodes/get`。
- `parameters_schema` 只保存根节点为 `type='object'` 的 JSON Schema；说明性元数据进入 `metadata_json`。
- 大文本写入 `log_path`，主表 `result_json` 只保存摘要、退出码、步骤索引、产物索引和 AI 分析。
- 前端继续使用原生 JavaScript、暗色主题和现有 `static/` 结构。
- 未经用户明确要求，不执行 Git commit 或 push。

---

## 1. 当前状态与差异

| 当前实现 | 证据 | 必须纠偏 |
|---|---|---|
| 工具候选聚合已有三类来源 | `api/task_center.py::list_tool_options()` | 增加合成 `inline_script`、`execution_ready`、`execution_policy` 和来源统一校验 |
| 来源仍塞在 `params_json` | `api/task_center.py::_build_task_definition_payload()` | 改为 `task_definitions` 物理字段和数据库约束 |
| 诊断能力任务生成占位 `echo` | `api/task_center.py:4592` | 绑定真实诊断执行服务，不生成脚本替身 |
| 执行网关仍返回 `run_type` | `services/task_execution_gateway.py` | 删除重复类型，只保留 `execution_source + execution_type` |
| 手动任务请求同步执行 | `api/task_center.py::run_definition()` | 预检后提交后台运行，立即返回 `202 + run_id` |
| 脚本工具仍读写 `script_tools` | `/api/tasks/script-tools` | 删除接口，统一使用 `/api/tasks/templates` |
| 快捷操作仍读写 `quick_actions` | `/api/tasks/quick-actions` | 删除接口，统一使用 `diagnosis_capabilities(category='quick')` |
| 分发列表读新表，详情/重试读旧表 | `list_distributions()` 与 `get_distribution_detail()` | 全部收敛到 `tool_package_distributions` 和分发网关 |
| `tool_packages` 同时保存版本、文件字段和 `artifacts_json` | `models/db.py`、工具同步逻辑 | 拆为逻辑版本主表与不可变 `tool_package_artifacts`，任务和分发固定 artifact_id |
| 工具箱脚本执行使用前端模拟 | `static/js/components/toolbox.js::executeScript()` | 改为创建 one-shot run 或打开预选任务向导 |
| `toolboxExecuteQuick()` 按钮存在但没有真实定义 | `static/js/components/toolbox.js` | 调用统一 one-shot 诊断执行入口 |
| 模板种子包含重复 Arthas 命令和 `echo` 说明 | `api/task_center.py::_seed_builtin_data()` | 脚本、诊断能力和工具包按权威来源重新分流 |

---

## 2. 最终接口契约

### 2.1 ToolOption

```json
{
  "source": "tool_package",
  "id": 12,
  "name": "k8s_scan",
  "version": "2.0.3",
  "description": "Kubernetes 只读巡检工具",
  "risk_level": "medium",
  "parameters_schema": {
    "type": "object",
    "properties": {}
  },
  "target_schema": {
    "allowed_types": ["service", "pod"]
  },
  "artifacts": [
    {
      "id": 1201,
      "artifact_key": "linux-x64",
      "os": "linux",
      "arch": "amd64",
      "sha256": "abc",
      "status": "active"
    }
  ],
  "requires_distribution": true,
  "execution_ready": {
    "ready": true,
    "status": "preflight_required",
    "reasons": [],
    "next_action": null
  },
  "execution_policy": {
    "manual": true,
    "scheduled": true,
    "agent": true,
    "requires_confirmation": true,
    "default_timeout_seconds": 300
  },
  "source_snapshot": {}
}
```

`execution_ready.ready` 表示来源是否允许进入任务草稿；`status='preflight_required'` 表示仍需结合目标执行预检。目标 Pod 是否已经分发工具只能由 preflight 决定，不能缓存到来源表。

### 2.2 PreflightResult

```json
{
  "can_run": false,
  "status": "missing_distribution",
  "stage": "distribution",
  "message": "工具包尚未分发到当前 Pod",
  "execution_source": "tool_package",
  "source_id": 12,
  "resolved_target": {
    "target_type": "service",
    "cluster_name": "prod",
    "namespace": "order",
    "service_name": "order-service",
    "service_uid": "svc-uid-1",
    "label_selector": "app=order",
    "pod_name": "order-service-7d9f",
    "pod_uid": "pod-uid-1",
    "pod_resource_version": "81234",
    "node_name": "worker-01",
    "node_uid": "node-uid-1",
    "node_os": "linux",
    "node_arch": "amd64",
    "selection_policy": "oldest_ready_running",
    "selected_at": "2026-07-17T10:00:00Z"
  },
  "checks": [
    {"code": "target_resolved", "status": "passed", "message": "已解析当前 Ready Pod"},
    {"code": "distribution_ready", "status": "failed", "message": "未找到匹配 sha256 的分发记录"}
  ],
  "actions": [
    {
      "type": "distribute_tool_package",
      "label": "去工具箱分发",
      "payload": {"package_id": 12, "artifact_id": 1201, "pod_name": "order-service-7d9f"}
    }
  ]
}
```

`status` 固定为：`ready / source_invalid / artifact_incompatible / target_unavailable / target_churn / missing_distribution / sha256_mismatch / confirmation_required / connection_required / permission_denied`。`actions[].type` 固定为：`select_source / select_artifact / select_target / distribute_tool_package / repair_distribution / confirm_risk / connect_service / upgrade_source`。

HTTP 语义：草稿和任务预检始终返回 `200 + PreflightResult`；执行入口预检未就绪返回 `409 + PreflightResult`；权限失败返回 `403`；任务或来源不存在返回 `404`。首次后台提交返回 `202`；幂等命中 pending/running run 返回 `202 + replayed=true`，命中最终态 run 返回 `200 + replayed=true`。

### 2.3 OneShotRunRequest

```json
{
  "execution_source": "script_template",
  "source_id": 7,
  "artifact_id": null,
  "execution_mode": "manual",
  "target": {
    "target_type": "service",
    "cluster_name": "prod",
    "namespace": "order",
    "service_name": "order-service",
    "container": "app"
  },
  "params": {
    "top_n": 10
  }
}
```

当 `execution_source='tool_package'` 时，`artifact_id` 必填且必须属于 `source_id` 指向的 package；其他来源必须为 null。

`POST /api/tasks/runs` 成功提交返回 `202`：

```json
{
  "ok": true,
  "replayed": false,
  "run": {
    "run_id": "6b4a20db4f6f4c72a72cbcd7e233a111",
    "status": "running",
    "execution_source": "script_template",
    "source_id": 7
  }
}
```

### 2.4 来源与目标矩阵

| 来源 | 允许目标 | 手动 | 定时 | Agent | 额外预检 |
|---|---|---:|---:|---:|---|
| `tool_package` | service / pod | 是 | 是 | 是 | 制品、分发记录、Pod sha256、入口命令 |
| `script_template` | node / service / pod | 是 | 是 | 是 | 模板状态、Schema、运行时、权限 |
| `diagnosis_capability` | service / connection | 是 | 否 | 是 | 能力状态、风险、连接级别、Arthas Ready |
| `inline_script` | node / service / pod | 是 | 是 | 是 | 脚本扫描、运行时、风险确认、权限 |

P0 不允许 `diagnosis_capability` 定时执行，避免依赖短生命周期 port-forward。服务级自动建立 Arthas 连接单独由连接中心提供；本计划只允许复用已有可用连接，缺失时返回 `need_action/connect_service`。

---

## 3. 文件职责

| 文件 | 责任 |
|---|---|
| `models/db.py` | 最终 Schema；不包含旧表重命名或逐列迁移 |
| `services/task_source_registry.py` | 四类来源查询、标准化、权限和来源级 readiness |
| `services/task_target_resolver.py` | service/pod/node/connection 目标解析、Ready Pod 稳定选择和启动前复验 |
| `services/tool_distribution_gateway.py` | 工具包分发检查、复制、Pod sha256 复验、历史和幂等 |
| `services/tool_package_service.py` | 工具逻辑版本与不可变 artifact 创建、元数据更新、撤销和覆盖保护 |
| `services/task_execution_gateway.py` | 预检后创建 run，按来源调用真实执行器，统一完成 run |
| `services/task_run_executor.py` | 后台线程池、运行状态、取消令牌和执行完成回调 |
| `services/task_run_finalizer.py` | 日志落盘、产物拉取与校验、索引持久化和 Pod 临时目录清理 |
| `services/task_run_recovery.py` | 控制面启动时收口遗留 pending/running run |
| `services/diagnosis_execution_service.py` | 复用现有 Arthas/场景/AI 执行，不重复创建 run |
| `api/task_center.py` | 薄 API、请求校验、权限、序列化和服务装配 |
| `static/js/components/scheduler-wizard.js` | 来源选择、参数表单、目标表单、预检和保存任务 |
| `static/js/components/toolbox.js` | 来源管理、预选创建任务、one-shot 运行和分发入口 |
| `static/js/components/task-center.js` | run 轮询、运行详情、日志、产物和证据提升 |

---

### Task 1: 建立最终新库 Schema

**Files:**
- Modify: `models/db.py`
- Modify: `api/task_center.py`
- Create: `tests/test_task_center_source_schema.py`

**Interfaces:**
- Produces: `task_definitions.execution_source/tool_package_id/tool_artifact_id/template_id/capability_id/source_snapshot_json/target_type`
- Produces: `task_logs.execution_source/source_id/tool_artifact_id/source_snapshot_json/execution_type/execution_mode/idempotency_key/retry_of_run_id/heartbeat_at/log_path/result_json`
- Produces: canonical `script_templates` and `tool_package_distributions`

- [ ] **Step 1: 写新库表结构失败测试**

```python
import sqlite3

import pytest

from backend.config import Config
from models.db import Database


@pytest.fixture
def fresh_db(tmp_path, monkeypatch):
    Database._instance = None
    monkeypatch.setattr(Config, "DB_FILE", str(tmp_path / "arthas.db"))
    database = Database()
    database.initialize()
    yield database
    Database._instance = None


def _tables(database):
    return {
        row["name"]
        for row in database.fetch_all(
            "SELECT name FROM sqlite_master WHERE type='table'"
        )
    }


def _columns(database, table):
    return {row["name"] for row in database.fetch_all(f"PRAGMA table_info({table})")}


def _unique_indexes(database, table):
    indexes = set()
    for index in database.fetch_all(f"PRAGMA index_list({table})"):
        if index["unique"]:
            columns = tuple(
                row["name"]
                for row in database.fetch_all(f"PRAGMA index_info({index['name']})")
            )
            indexes.add(columns)
    return indexes


def test_fresh_schema_has_only_canonical_task_source_tables(fresh_db):
    tables = _tables(fresh_db)
    assert {"tool_packages", "tool_package_artifacts", "script_templates", "diagnosis_capabilities"} <= tables
    assert {"task_definitions", "task_schedules", "task_logs"} <= tables
    assert "tool_package_distributions" in tables
    assert {"script_tools", "quick_actions", "tool_distributions", "task_runs"}.isdisjoint(tables)


def test_task_definition_source_columns_are_physical(fresh_db):
    columns = _columns(fresh_db, "task_definitions")
    assert {
        "execution_source",
        "tool_package_id",
        "tool_artifact_id",
        "template_id",
        "capability_id",
        "source_snapshot_json",
        "target_type",
        "inline_runtime",
        "inline_script_body",
        "timeout_seconds",
    } <= columns
    assert {"execution_mode", "runtime", "script_body"}.isdisjoint(columns)


def test_source_versions_are_explicit_and_tool_version_is_unique(fresh_db):
    assert ("tool_key", "version") in _unique_indexes(fresh_db, "tool_packages")
    assert ("package_id", "artifact_key") in _unique_indexes(fresh_db, "tool_package_artifacts")
    assert {
        "file_path",
        "file_name",
        "file_size",
        "sha256",
        "install_path",
        "artifacts_json",
        "supported_systems_json",
        "launch_command",
    }.isdisjoint(_columns(fresh_db, "tool_packages"))
    assert {
        "package_id",
        "artifact_key",
        "os",
        "arch",
        "file_path",
        "sha256",
        "install_path",
        "launch_command",
    } <= _columns(fresh_db, "tool_package_artifacts")
    assert "revision" in _columns(fresh_db, "script_templates")
    capability_columns = _columns(fresh_db, "diagnosis_capabilities")
    assert {"revision", "handler_key", "metadata_json", "status"} <= capability_columns
    assert {"handler", "github_issue", "visibility", "version"}.isdisjoint(capability_columns)


def test_schedule_records_real_run_or_preflight_skip_state(fresh_db):
    columns = _columns(fresh_db, "task_schedules")
    assert {
        "last_triggered_at",
        "last_run_id",
        "last_warning_code",
        "last_warning_message",
        "last_resolved_target_json",
        "consecutive_skip_count",
    } <= columns
    assert ("task_id",) in _unique_indexes(fresh_db, "task_schedules")


def test_distribution_references_exact_artifact(fresh_db):
    columns = _columns(fresh_db, "tool_package_distributions")
    assert "artifact_id" in columns
    assert "package_id" not in columns


def test_task_logs_uses_single_source_and_log_contract(fresh_db):
    columns = _columns(fresh_db, "task_logs")
    assert {
        "execution_source",
        "source_id",
        "tool_artifact_id",
        "source_snapshot_json",
        "execution_type",
        "execution_mode",
        "idempotency_key",
        "retry_of_run_id",
        "heartbeat_at",
        "log_path",
        "result_json",
    } <= columns
    assert {
        "run_type",
        "capability_snapshot_json",
        "ai_analysis_result",
        "stdout",
        "stderr",
        "work_dir",
        "retention_days",
        "is_archived",
    }.isdisjoint(columns)


def test_task_logs_rejects_mismatched_source_and_execution_type(fresh_db):
    with pytest.raises(sqlite3.IntegrityError):
        fresh_db.insert("task_logs", {
            "id": "run-invalid-source-type",
            "idempotency_key": "manual:invalid-source-type",
            "execution_source": "script_template",
            "source_id": 7,
            "tool_artifact_id": None,
            "source_snapshot_json": "{}",
            "execution_type": "diagnosis",
            "execution_mode": "manual",
            "target_json": "{}",
            "params_json": "{}",
            "status": "pending",
        })
```

- [ ] **Step 2: 运行测试并确认失败**

Run: `python -m pytest tests/test_task_center_source_schema.py -q`

Expected: FAIL，旧表仍存在且物理来源字段缺失。

- [ ] **Step 3: 把任务中心表统一移入 `Database.initialize()`**

实施要求：

- 使用 `docs/specs/06-data-model.md` 中的最终 DDL 直接创建 `tool_packages`、`tool_package_artifacts`、`script_templates`、`diagnosis_capabilities`、`task_definitions`、`task_schedules`、`task_logs`、`tool_package_distributions`。
- 建表顺序固定为基础表 → skill_registry → 来源表/artifact → task_definitions → task_logs → task_schedules → distributions/step_logs。
- 直接建立 `tool_packages(tool_key, version)` 唯一约束、来源 `revision` 和 run 幂等/重试/心跳字段。
- 删除 `ALTER TABLE task_runs RENAME TO task_logs`、`run_type`、逐列 `ALTER TABLE` 和旧四表创建语句。
- `api/task_center.py::init_task_tables()` 只负责调用能力/Skill 初始化和幂等种子，不再创建表或迁移列。
- `task_definitions` 使用数据库 `CHECK` 保证来源引用互斥；`tool_package` 同时要求 package + artifact，`inline_script` 的所有来源 ID 全为空。

- [ ] **Step 4: 运行 Schema 测试**

Run: `python -m pytest tests/test_task_center_source_schema.py -q`

Expected: PASS。

---

### Task 2: 建立统一 TaskSourceRegistry

**Files:**
- Create: `services/task_source_registry.py`
- Create: `tests/test_task_source_registry.py`
- Modify: `api/task_center.py`

**Interfaces:**
- Produces: `TaskSourceRegistry.list_options(user, source_filter="all") -> list[dict]`
- Produces: `TaskSourceRegistry.get_option(user, source, source_id, artifact_id=None) -> dict`
- Produces: `api.task_center._get_task_source_option(user, source, source_id, artifact_id=None)` as a thin registry adapter
- Produces: `GET /api/tasks/tool-options`

- [ ] **Step 1: 写来源契约测试**

```python
from types import SimpleNamespace
from unittest.mock import MagicMock

from services.task_source_registry import TaskSourceRegistry


def _registry():
    database = MagicMock()
    database.fetch_all.side_effect = [
        [{
            "id": 12,
            "tool_key": "k8s_scan",
            "name": "k8s_scan",
            "version": "2.0.3",
            "status": "active",
            "source_manifest_json": '{"parameters_schema":{"type":"object","properties":{}}}',
        }],
        [{
            "id": 1201,
            "package_id": 12,
            "artifact_key": "linux-x64",
            "os": "linux",
            "arch": "amd64",
            "file_path": "tools/tool-packages/k8s_scan.tar.gz",
            "sha256": "abc",
            "install_path": "/tmp/diagnostic-tools/k8s_scan.tar.gz",
            "launch_command": "./k8s_scan",
            "status": "active",
        }],
        [{
            "id": 7,
            "name": "Thread Snapshot",
            "status": "active",
            "runtime": "shell",
            "script_body": "ps -ef",
            "parameters_schema": '{"type":"object","properties":{}}',
            "risk_level": "low",
        }],
        [{
            "id": 3,
            "name": "JVM Dashboard",
            "status": "active",
            "category": "quick",
            "parameters_schema": '{"type":"object","properties":{}}',
            "risk_level": "low",
        }],
    ]
    user = SimpleNamespace(id=1, role="admin", is_admin=True)
    return TaskSourceRegistry(database), user


def test_registry_returns_only_four_execution_sources():
    registry, user = _registry()
    options = registry.list_options(user)
    assert {option["source"] for option in options} == {
        "tool_package",
        "script_template",
        "diagnosis_capability",
        "inline_script",
    }


def test_every_option_has_readiness_policy_and_snapshot():
    registry, user = _registry()
    for option in registry.list_options(user):
        assert set(option["execution_ready"]) >= {"ready", "status", "reasons", "next_action"}
        assert set(option["execution_policy"]) >= {
            "manual",
            "scheduled",
            "agent",
            "requires_confirmation",
            "default_timeout_seconds",
        }
        assert isinstance(option["parameters_schema"], dict)
        assert option["parameters_schema"].get("type") == "object"
        assert isinstance(option["source_snapshot"], dict)


def test_tool_package_option_exposes_explicit_artifacts():
    registry, user = _registry()
    option = next(item for item in registry.list_options(user) if item["source"] == "tool_package")
    assert option["id"] == 12
    assert option["artifacts"] == [{
        "id": 1201,
        "artifact_key": "linux-x64",
        "os": "linux",
        "arch": "amd64",
        "sha256": "abc",
        "status": "active",
    }]
```

- [ ] **Step 2: 运行测试并确认失败**

Run: `python -m pytest tests/test_task_source_registry.py -q`

Expected: FAIL，`TaskSourceRegistry` 尚不存在。

- [ ] **Step 3: 实现标准化来源对象**

```python
TASK_EXECUTION_SOURCES = {
    "tool_package",
    "script_template",
    "diagnosis_capability",
    "inline_script",
}


def source_option(
    *, source, source_id, name, description, risk_level,
    parameters_schema, target_schema, requires_distribution,
    execution_ready, execution_policy, source_snapshot, artifacts=None,
):
    return {
        "source": source,
        "id": source_id,
        "name": name,
        "description": description or "",
        "risk_level": risk_level,
        "parameters_schema": parameters_schema,
        "target_schema": target_schema,
        "requires_distribution": requires_distribution,
        "execution_ready": execution_ready,
        "execution_policy": execution_policy,
        "source_snapshot": source_snapshot,
        "artifacts": artifacts or [],
    }
```

实现规则：

- `tool_package` 列表项聚合 active artifacts；至少存在一个合法 artifact 时 `ready=true`，状态为 `preflight_required`。
- `get_option(..., source='tool_package', artifact_id=...)` 必须校验 artifact 属于 package 且 active，并用该 artifact 生成最终 `source_snapshot`；未给 artifact_id 时不能保存任务或运行。
- `script_template` 只有 `status='active'`、运行时合法、脚本非空、Schema 合法时可选择。
- `diagnosis_capability` 复用现有权限过滤；`category='quick'` 只是筛选条件，不生成第二份命令。
- `inline_script` 返回一条合成 option，`id=null`，状态为 `draft_required`。
- `list_tool_options()` 改为薄路由，不再在 API 文件中拼接三套 option。

- [ ] **Step 4: 运行来源测试和现有候选接口测试**

Run: `python -m pytest tests/test_task_source_registry.py tests/test_task_center_toolchain.py -q`

Expected: PASS。

---

### Task 3: 清理脚本模板和快捷能力双轨

**Files:**
- Modify: `api/task_center.py`
- Modify: `backend/core/diagnosis_capabilities.py`
- Modify: `static/js/components/toolbox.js`
- Modify: `tests/test_toolbox.py`
- Modify: `tests/test_task_center_toolchain.py`

**Interfaces:**
- Produces: `/api/tasks/templates` CRUD for `script_templates`
- Produces: `/api/tasks/capabilities?category=quick` for quick actions
- Removes: `/api/tasks/script-tools*` and `/api/tasks/quick-actions*`

- [ ] **Step 1: 把旧接口测试改成权威接口测试**

```python
class TestCanonicalToolboxSourceAPI(ToolboxTestBase):
    def test_script_template_crud_uses_templates_api(self):
        created = self.client.post("/api/tasks/templates", json={
            "name": "Thread Snapshot",
            "runtime": "shell",
            "script_body": "ps -ef",
            "parameters_schema": {"type": "object", "properties": {}},
            "risk_level": "low",
        })
        self.assertEqual(created.status_code, 201)
        template_id = created.get_json()["id"]
        self.assertEqual(
            self.client.put(f"/api/tasks/templates/{template_id}", json={"status": "inactive"}).status_code,
            200,
        )
        self.assertEqual(self.client.delete(f"/api/tasks/templates/{template_id}").status_code, 200)

    def test_quick_actions_are_diagnosis_capabilities(self):
        response = self.client.get("/api/tasks/capabilities?category=quick")
        self.assertEqual(response.status_code, 200)
        self.assertTrue(all(
            item["category"] == "quick"
            for item in response.get_json()["capabilities"]
        ))

    def test_legacy_toolbox_source_routes_do_not_exist(self):
        self.assertEqual(self.client.get("/api/tasks/script-tools").status_code, 404)
        self.assertEqual(self.client.get("/api/tasks/quick-actions").status_code, 404)
```

- [ ] **Step 2: 运行测试并确认失败**

Run: `python -m pytest tests/test_toolbox.py -q`

Expected: FAIL，旧路由仍存在且模板缺少更新/删除接口。

- [ ] **Step 3: 完成模板 CRUD 和权限规则**

规则：

- `GET /templates` 默认只返回 `status='active'`；管理员可传 `status=all`。
- `GET /capabilities` 支持 `category=quick` 查询，仍复用能力权限过滤。
- `POST /templates` 校验 runtime、risk、JSON Schema 和脚本非空。
- `PUT /templates/{id}` 只允许创建者或管理员更新；内置模板只允许管理员更新状态和元数据。
- `DELETE /templates/{id}` 对已被任务引用或内置模板返回 `409`，提示改为 inactive；未引用自定义模板允许删除。
- 删除旧 `/script-tools*`、`/quick-actions*` 路由和数据库调用。

- [ ] **Step 4: 重写内置种子分流**

保留为 `script_templates`：

- `Node 本机环境检查`
- `Pod 内 Arthas JAR 检查`
- `Pod Python 文件下载服务`，但默认 `status='inactive'`、`risk_level='high'`

移入 `diagnosis_capabilities`：

- CPU 高负载、Trace、Watch、Jad、线程、Heapdump、VMOption 等 Arthas 命令和场景。

不再初始化：

- 仅输出步骤说明的 `Arthas jad/retransform 热更新工作流`
- 仅输出步骤说明的 `Arthas 上传源码覆盖并 retransform`

所有内置模板使用唯一索引和 SQLite `ON CONFLICT DO UPDATE` upsert，重复初始化后数量不变。

- [ ] **Step 5: 运行模板、能力和种子测试**

Run: `python -m pytest tests/test_toolbox.py tests/test_task_center_toolchain.py -q`

Expected: PASS。

---

### Task 4: 统一 ToolDistributionGateway

**Files:**
- Create: `services/tool_distribution_gateway.py`
- Create: `tests/test_tool_distribution_gateway.py`
- Modify: `api/task_center.py`
- Modify: `static/js/components/toolbox.js`

**Interfaces:**
- Produces: `ToolDistributionGateway(database, artifact_loader, pod_client_factory, permission_checker)`
- Produces: `inspect(artifact_id, target, user_id) -> DistributionEnsureResult`
- Produces: `ensure(artifact_id, target, user_id, policy_mode, max_attempts=1) -> DistributionEnsureResult`
- Produces: `api.task_center._inspect_tool_distribution(**kwargs)` as a thin gateway adapter
- Produces: canonical distribution detail/retry APIs

- [ ] **Step 1: 写分发网关失败测试**

```python
from unittest.mock import MagicMock

from services.tool_distribution_gateway import ToolDistributionGateway


class FakePodClient:
    def __init__(self, pod_sha256=""):
        self.pod_sha256 = pod_sha256
        self.copy_calls = 0

    def copy_file(self, local_path, target, install_path):
        self.copy_calls += 1

    def sha256(self, target, install_path):
        return self.pod_sha256

    def file_size(self, target, install_path):
        return 128


def _gateway(pod_sha256=""):
    database = MagicMock()
    database.fetch_one.return_value = None
    database.insert.return_value = 41
    pod_client = FakePodClient(pod_sha256)
    gateway = ToolDistributionGateway(
        database=database,
        artifact_loader=lambda artifact_id: {
            "id": artifact_id,
            "package_id": 12,
            "file_path": "tools/tool-packages/k8s_scan.tar.gz",
            "sha256": "abc",
            "install_path": "/tmp/diagnostic-tools/k8s_scan.tar.gz",
            "status": "active",
        },
        pod_client_factory=lambda target: pod_client,
        permission_checker=lambda user_id, target: None,
    )
    return gateway, pod_client


def test_distribution_success_requires_pod_sha_match():
    gateway, pod_client = _gateway("different")
    result = gateway.ensure(
        artifact_id=1201,
        target={"cluster_name": "prod", "namespace": "default", "pod_name": "app-1", "container": "app"},
        user_id=1,
        policy_mode="auto_repair",
    )
    assert result.ready is False
    assert result.status == "sha256_mismatch"
    assert pod_client.copy_calls == 1


def test_manual_policy_never_copies():
    gateway, pod_client = _gateway("")
    result = gateway.ensure(
        artifact_id=1201,
        target={"cluster_name": "prod", "namespace": "default", "pod_name": "app-1", "container": "app"},
        user_id=1,
        policy_mode="manual",
    )
    assert result.action == "need_action"
    assert pod_client.copy_calls == 0
```

- [ ] **Step 2: 实现结果类型和网关**

```python
@dataclass(frozen=True)
class DistributionEnsureResult:
    ready: bool
    status: str
    message: str
    distribution_id: int | None
    artifact_id: int
    target: dict[str, str]
    local_sha256: str
    pod_sha256: str
    action: str
```

网关必须：

- 显式接收 `user_id`，不读取 Flask `current_user`。
- 只从 `tool_package_artifacts` 读取文件、sha256、安装路径和入口，写入 `tool_package_distributions.artifact_id`。
- 复制后再次读取 Pod sha256，只有一致时写 `status='success'`。
- 以 `artifact_id + target + install_path + sha256` 做进程内幂等锁。
- `manual` 不复制；`auto_on_missing` 不覆盖 mismatch；`auto_repair` 需要显式授权。

- [ ] **Step 3: 收敛分发 API**

保留并统一：

- `POST /api/tasks/tool-packages/{package_id}/artifacts/{artifact_id}/distribute`
- `GET /api/tasks/tool-packages/{package_id}/artifacts/{artifact_id}/distribution-status`
- `GET /api/tasks/tool-packages/distributions`
- `GET /api/tasks/tool-packages/distributions/{distribution_id}`
- `POST /api/tasks/tool-packages/distributions/{distribution_id}/retry`
- `POST /api/tasks/tool-packages/distributions/batch-retry`

删除读取 `tool_distributions` 的 `/distributions/{id}`、`/distributions/retry` 和 `/distributions/batch-retry` 实现。

- [ ] **Step 4: 运行分发测试**

Run: `python -m pytest tests/test_tool_distribution_gateway.py tests/test_task_center_toolchain.py tests/test_toolbox.py -q`

Expected: PASS。

---

### Task 5: 物理来源字段与统一 Preflight

**Files:**
- Create: `services/task_target_resolver.py`
- Create: `tests/test_task_target_resolver.py`
- Modify: `deploy/rbac.yaml`
- Modify: `services/task_execution_gateway.py`
- Modify: `api/task_center.py`
- Modify: `tests/test_task_center_toolchain.py`

**Interfaces:**
- Consumes: `TaskSourceRegistry.get_option()`
- Consumes: `ToolDistributionGateway.inspect()`
- Produces: `ResolvedTarget` immutable dataclass
- Produces: `TaskTargetResolver.resolve(target, user_id) -> ResolvedTarget`
- Produces: `TaskTargetResolver.revalidate(resolved, user_id) -> ResolvedTarget`
- Produces: `preflight_task(draft_or_task, user_id) -> PreflightResult`

- [ ] **Step 1: 写物理来源和预检契约测试**

```python
import json

import pytest

from api import task_center
from services.task_target_resolver import TaskTargetResolver


def test_definition_payload_persists_physical_source_columns(monkeypatch):
    class AdminUser:
        id = 1
        role = "admin"
        is_admin = True

    option = {
        "source": "tool_package",
        "id": 12,
        "artifact_id": 1201,
        "parameters_schema": {"type": "object", "properties": {}},
        "source_snapshot": {
            "tool_package_id": 12,
            "tool_artifact_id": 1201,
            "artifact_key": "linux-x64",
            "sha256": "abc",
        },
    }
    monkeypatch.setattr(task_center, "current_user", AdminUser())
    monkeypatch.setattr(
        task_center,
        "_get_task_source_option",
        lambda user, source, source_id, artifact_id=None: option,
    )
    monkeypatch.setattr(
        task_center.AuthorizationService,
        "require_namespace_access",
        lambda user, cluster, namespace: (None, 200),
    )

    payload, error = task_center._build_task_definition_payload({
        "name": "order k8s scan",
        "execution_source": "tool_package",
        "source_id": 12,
        "tool_artifact_id": 1201,
        "artifact_id": 1201,
        "target_type": "service",
        "target": {
            "cluster_name": "prod",
            "namespace": "order",
            "service_name": "order-service"
        },
        "params": {}
    })
    assert error is None
    assert payload["execution_source"] == "tool_package"
    assert payload["tool_package_id"] == 12
    assert payload["tool_artifact_id"] == 1201
    assert payload["template_id"] is None
    assert payload["capability_id"] is None
    assert json.loads(payload["source_snapshot_json"])["sha256"] == "abc"


def test_preflight_returns_recoverable_distribution_action(monkeypatch):
    monkeypatch.setattr(
        task_center,
        "_resolve_pod_target_for_user",
        lambda target, user_id: {**target, "pod_name": "order-service-7d9f"},
    )
    monkeypatch.setattr(
        task_center,
        "_inspect_tool_distribution",
        lambda **kwargs: {
            "ready": False,
            "status": "missing_distribution",
            "message": "工具包尚未分发到当前 Pod",
        },
    )
    result = task_center._preflight_task_definition({
        "execution_source": "tool_package",
        "tool_package_id": 12,
        "tool_artifact_id": 1201,
        "target_type": "service",
        "target_json": json.dumps({
            "cluster_name": "prod",
            "namespace": "order",
            "service_name": "order-service",
        }),
        "source_snapshot_json": json.dumps({
            "tool_package_id": 12,
            "tool_artifact_id": 1201,
            "artifact_key": "linux-x64",
            "sha256": "abc",
        }),
        "params_json": "{}",
    }, user_id=1)
    assert result["can_run"] is False
    assert result["status"] == "missing_distribution"
    assert result["actions"][0]["type"] == "distribute_tool_package"


def _service_runner(items, service_ok=True, selector=None):
    class Runner:
        def _run(self, args, timeout=30):
            if "svc" in args:
                if not service_ok:
                    return 1, "", "not found"
                return 0, json.dumps({
                    "metadata": {"uid": "svc-uid-1"},
                    "spec": {"selector": selector if selector is not None else {"app": "order"}},
                }), ""
            if "pods" in args:
                return 0, json.dumps({"items": items}), ""
            return 1, "", "unsupported"
    return Runner()


def _pod(name, created_at, ready=True, phase="Running", deleting=False):
    metadata = {
        "name": name,
        "uid": f"uid-{name}",
        "resourceVersion": f"rv-{name}",
        "creationTimestamp": created_at,
    }
    if deleting:
        metadata["deletionTimestamp"] = "2026-07-17T10:00:00Z"
    return {
        "metadata": metadata,
        "status": {
            "phase": phase,
            "conditions": [{"type": "Ready", "status": "True" if ready else "False"}],
        },
    }


def test_service_target_selects_oldest_ready_running_pod():
    resolver = TaskTargetResolver(
        runner_factory=lambda target: _service_runner([
            _pod("order-new", "2026-07-17T09:00:00Z"),
            _pod("order-not-ready", "2026-07-15T09:00:00Z", ready=False),
            _pod("order-old", "2026-07-16T09:00:00Z"),
        ]),
        authorize=lambda user_id, cluster, namespace: None,
    )
    resolved = resolver.resolve({
        "target_type": "service",
        "cluster_name": "prod",
        "namespace": "order",
        "service_name": "order-service",
        "container": "app",
    }, user_id=1)
    assert resolved.pod_name == "order-old"
    assert resolved.pod_uid == "uid-order-old"
    assert resolved.selection_policy == "oldest_ready_running"


def test_service_target_rejects_when_no_ready_running_pod():
    resolver = TaskTargetResolver(
        runner_factory=lambda target: _service_runner([
            _pod("order-not-ready", "2026-07-16T09:00:00Z", ready=False),
            _pod("order-terminating", "2026-07-15T09:00:00Z", deleting=True),
        ]),
        authorize=lambda user_id, cluster, namespace: None,
    )
    with pytest.raises(ValueError, match="target_unavailable"):
        resolver.resolve({
            "target_type": "service",
            "cluster_name": "prod",
            "namespace": "order",
            "service_name": "order-service",
        }, user_id=1)


def test_service_target_never_falls_back_to_guessed_labels():
    resolver = TaskTargetResolver(
        runner_factory=lambda target: _service_runner([
            _pod("guessed-label-pod", "2026-07-16T09:00:00Z"),
        ], service_ok=False),
        authorize=lambda user_id, cluster, namespace: None,
    )
    with pytest.raises(ValueError, match="target_unavailable"):
        resolver.resolve({
            "target_type": "service",
            "cluster_name": "prod",
            "namespace": "order",
            "service_name": "order-service",
        }, user_id=1)


def test_revalidate_exposes_pod_uid_change_for_gateway_repreflight():
    runners = iter([
        _service_runner([_pod("order-old", "2026-07-16T09:00:00Z")]),
        _service_runner([_pod("order-new", "2026-07-17T09:00:00Z")]),
    ])
    resolver = TaskTargetResolver(
        runner_factory=lambda target: next(runners),
        authorize=lambda user_id, cluster, namespace: None,
    )
    target = {
        "target_type": "service",
        "cluster_name": "prod",
        "namespace": "order",
        "service_name": "order-service",
    }
    first = resolver.resolve(target, user_id=1)
    second = resolver.revalidate(first, user_id=1)
    assert first.pod_uid == "uid-order-old"
    assert second.pod_uid == "uid-order-new"
    assert second.pod_uid != first.pod_uid
```

- [ ] **Step 2: 实现独立目标解析器**

```python
from dataclasses import asdict, dataclass


@dataclass(frozen=True)
class ResolvedTarget:
    target_type: str
    cluster_name: str
    namespace: str
    service_name: str = ""
    service_uid: str = ""
    label_selector: str = ""
    pod_name: str = ""
    pod_uid: str = ""
    pod_resource_version: str = ""
    node_name: str = ""
    node_uid: str = ""
    node_os: str = ""
    node_arch: str = ""
    container: str = ""
    connection_id: str = ""
    selection_policy: str = "explicit"
    selected_at: str = ""

    def to_dict(self) -> dict[str, str]:
        return asdict(self)
```

`TaskTargetResolver` 必须：

- 在服务层执行 Namespace 授权，不依赖 Flask `current_user`。
- `service` 目标只查询真实 Service selector；Service 不存在或 selector 为空返回 `target_unavailable`。
- 过滤非 Running、非 Ready、已设置 `deletionTimestamp` 的 Pod。
- 按 `creationTimestamp ASC, pod_name ASC` 选择一个 Pod，写 `selection_policy='oldest_ready_running'`。
- 读取 Pod `spec.nodeName` 和 Node 标准标签，写入 `node_name/node_uid/node_os/node_arch`；只接受规范化平台值。
- `deploy/rbac.yaml` 增加 cluster-scoped `nodes` 的 `get` 权限，不增加 create/update/delete。
- `revalidate()` 重新读取 Service 和 Pod，返回最新 `ResolvedTarget`，由 gateway 比较 Service UID、selector 和 Pod UID。

- [ ] **Step 3: 改写任务定义序列化**

`_build_task_definition_payload()` 必须：

- 接收 `execution_source + source_id + artifact_id`，使用 registry 获取权威 option；非工具包来源 artifact_id 必须为空。
- 将 `source_id` 映射到一个物理外键列，其他来源列置空。
- 工具包来源同时写入 `tool_package_id + tool_artifact_id`，并校验复合外键关系。
- 把 option 的 `source_snapshot` 写入 `source_snapshot_json`。
- `params_json` 只保存用户参数、分发策略和执行策略。
- `_row_to_task()` 直接读取物理字段，不再从 `params_json` 推断来源。

- [ ] **Step 4: 实现统一预检检查序列**

固定顺序：

1. 用户与 Namespace 权限。
2. 来源存在、状态、风险和参数 Schema。
3. 目标类型是否被来源允许。
4. service 读取真实 Service selector，筛选 Ready + Running 且未删除的 Pod，按创建时间升序稳定选择一个。
5. 读取目标 Node 的标准 os/arch；工具包固定 artifact 必须与平台匹配，否则返回 `artifact_incompatible/select_artifact`。
6. 工具包分发和 sha256，或诊断能力连接级别检查。
7. 生成 `checks[]` 和可恢复 `actions[]`。

`resolved_target` 必须包含 Service UID、selector、Pod UID、resourceVersion、`selection_policy` 和 `selected_at`。任何失败返回结构化 preflight，不创建 `task_logs`，不调用执行器；不得使用猜测标签或非 Ready Pod 回退。

- [ ] **Step 5: 运行预检测试**

Run: `python -m pytest tests/test_task_target_resolver.py tests/test_task_center_toolchain.py -q`

Expected: PASS。

---

### Task 6: 实现真实后台 TaskRunExecutor

**Files:**
- Create: `services/task_run_executor.py`
- Create: `tests/test_task_run_executor.py`
- Modify: `services/task_execution_gateway.py`
- Modify: `api/task_center.py`

**Interfaces:**
- Produces: `TaskRunExecutor.submit(run_id, execute(cancel_event)) -> None`
- Produces: `TaskRunExecutor.cancel(run_id) -> bool`
- Produces: `TaskExecutionGateway.start_definition(task, user_id, execution_mode) -> dict`
- Produces: `TaskExecutionGateway.start_one_shot(request, user_id) -> dict`

- [ ] **Step 1: 写后台执行测试**

```python
from threading import Event
from unittest.mock import MagicMock

from services.task_execution_gateway import ExecutionResult
from services.task_run_executor import TaskRunExecutor


def test_submit_returns_while_worker_is_blocked():
    started = Event()
    release = Event()
    successes = []
    failures = []
    executor = TaskRunExecutor(
        on_success=lambda run_id, result: successes.append((run_id, result.status)),
        on_failure=lambda run_id, error: failures.append((run_id, str(error))),
        max_workers=1,
    )

    def execute(cancel_event):
        started.set()
        release.wait(timeout=2)
        return ExecutionResult(
            status="success",
            exit_code=0,
            summary="done",
            log_path="data/task_runs/run-1/run.log",
            result={},
            artifacts=[],
        )

    executor.submit("run-1", execute)
    assert started.wait(timeout=1)
    assert successes == []
    release.set()
    executor.wait("run-1", timeout=2)
    assert successes == [("run-1", "success")]
    assert failures == []


def test_worker_failure_reports_same_run_id():
    failure_callback = MagicMock()
    executor = TaskRunExecutor(
        on_success=MagicMock(),
        on_failure=failure_callback,
        max_workers=1,
    )

    def execute(cancel_event):
        raise RuntimeError("boom")

    executor.submit("run-failure", execute)
    executor.wait("run-failure", timeout=2)
    assert failure_callback.call_args.args[0] == "run-failure"
    assert str(failure_callback.call_args.args[1]) == "boom"
```

- [ ] **Step 2: 实现运行池和取消令牌**

```python
from concurrent.futures import Future, ThreadPoolExecutor
from threading import Event, Lock
from typing import Callable


class TaskRunExecutor:
    def __init__(self, on_success, on_failure, max_workers: int = 4):
        self._pool = ThreadPoolExecutor(max_workers=max_workers, thread_name_prefix="task-run")
        self._on_success = on_success
        self._on_failure = on_failure
        self._lock = Lock()
        self._futures: dict[str, Future] = {}
        self._cancel_events: dict[str, Event] = {}

    def submit(self, run_id: str, execute: Callable[[Event], object]) -> None:
        cancel_event = Event()

        def worker():
            try:
                result = execute(cancel_event)
                self._on_success(run_id, result)
            except Exception as exc:
                self._on_failure(run_id, exc)

        with self._lock:
            self._cancel_events[run_id] = cancel_event
            self._futures[run_id] = self._pool.submit(worker)

    def cancel(self, run_id: str) -> bool:
        with self._lock:
            cancel_event = self._cancel_events.get(run_id)
        if cancel_event is None:
            return False
        cancel_event.set()
        return True

    def wait(self, run_id: str, timeout: float) -> None:
        with self._lock:
            future = self._futures[run_id]
        future.result(timeout=timeout)
```

约束：

- 使用单进程 `ThreadPoolExecutor`，默认 worker 数从系统配置读取。
- `submit()` 前 run 由 gateway 创建为 `pending`；worker 真正开始时更新为 `running`。
- worker 完成后调用同一 `finish_run_record()`；异常更新同一 run 为 failed。
- 取消先写 `cancelled` 并设置事件；worker 完成不得覆盖 cancelled。
- 如果线程池提交本身失败，更新同一 run 为 `failed`，并写 `result.failure_type='dispatch_failed'`；不得删除 run 或再创建补偿 run。

- [ ] **Step 3: 收敛 ExecutionResult**

```python
@dataclass
class ExecutionResult:
    status: str
    exit_code: int | None
    summary: str
    log_path: str
    result: dict
    artifacts: list[dict]
    error_message: str = ""
```

执行器可以临时采集 stdout/stderr，但完成 run 前必须写入日志文件；`task_logs` 不再存 stdout/stderr/work_dir。

`ExecutionResult.status` 只允许 `success / failed / cancelled`。超时统一写 `status='failed'`，并在 `result.failure_type='timeout'`、`error_message` 和日志中记录超时事实，避免引入数据库状态枚举之外的 `timeout`。

- [ ] **Step 4: 修改运行接口为 202 后台提交**

- `POST /definitions/{id}/run`：预检 → service 目标复验 Pod UID → 目标漂移时重跑一次目标相关预检 → 创建 run → 提交 worker → 返回 `202`。
- `POST /runs`：构建 one-shot draft → 预检 → service 目标复验 Pod UID → 创建 `task_id=NULL` run → 提交 worker → 返回 `202`。
- `GET /runs`：支持 `scope=all|task|one_shot`，默认 `all`。
- `POST /runs/{run_id}/cancel`：调用统一取消入口。

网关固定规则：

1. 首次预检失败不创建 run。
2. `TaskTargetResolver.revalidate()` 返回相同 Pod UID 且仍 Ready 时继续。
3. Pod UID、Service UID 或 selector 变化时，使用新目标重新检查权限、分发和 sha256，最多一次。
4. 第二次仍漂移返回 `409 target_churn`；定时任务只记录 warning 并推进 `next_run_at`。
5. 目标稳定后才插入 `task_logs`，`target_json` 保存 Service UID、selector、Pod UID、resourceVersion、选择策略和选择时间。
6. 工具包 run 写 `source_id=tool_package_id` 和 `tool_artifact_id`，并把 artifact 平台、sha256 与入口复制到 `source_snapshot_json`。
7. worker 运行期间目标消失时结束当前 run，写 `result.failure_type='target_lost'`，不得切换到其他 Pod。

- [ ] **Step 5: 运行后台执行和运行 API 测试**

Run: `python -m pytest tests/test_task_run_executor.py tests/test_task_center_toolchain.py tests/test_scheduler_api_compat.py -q`

Expected: PASS。

---

### Task 7: 绑定真实诊断能力执行服务

**Files:**
- Create: `services/diagnosis_execution_service.py`
- Create: `tests/test_diagnosis_execution_service.py`
- Modify: `services/task_execution_gateway.py`
- Modify: `api/task_center.py`
- Modify: `tests/test_agent_task_center_api.py`

**Interfaces:**
- Produces: `DiagnosisExecutionService(capability_loader, permission_checker, connection_resolver, parameter_validator, command_executor, scenario_executor, ai_executor, mcp_executor)`
- Produces: `DiagnosisExecutionService.preflight_target(capability_id, target, user_id) -> dict`
- Produces: `DiagnosisExecutionService.execute(run_id, capability_id, target, params, user_id, cancel_event) -> ExecutionResult`
- Consumes: existing Arthas connection, scenario, AI and MCP execution functions

- [ ] **Step 1: 写“不得生成 echo 替身”测试**

```python
from threading import Event
from unittest.mock import MagicMock

from services.diagnosis_execution_service import DiagnosisExecutionService


def _service(connection_resolver):
    command_executor = MagicMock(return_value={"summary": "dashboard ok", "result": {"rows": 10}})
    service = DiagnosisExecutionService(
        capability_loader=lambda capability_id: {
            "id": capability_id,
            "category": "quick",
            "status": "active",
            "parameters_schema": '{"type":"object","properties":{"top_n":{"type":"integer"}}}',
        },
        permission_checker=lambda user_id, capability: None,
        connection_resolver=connection_resolver,
        parameter_validator=lambda schema, params: None,
        command_executor=command_executor,
        scenario_executor=MagicMock(),
        ai_executor=MagicMock(),
        mcp_executor=MagicMock(),
    )
    return service, command_executor


def test_diagnosis_capability_calls_real_command_executor():
    service, command_executor = _service(
        lambda target, user_id, capability: {"id": "conn-1", "level": "arthas", "status": "ready"}
    )
    result = service.execute(
        run_id="run-diagnosis",
        capability_id=3,
        target={"target_type": "connection", "connection_id": "conn-1"},
        params={"top_n": 5},
        user_id=1,
        cancel_event=Event(),
    )
    assert result.status == "success"
    assert command_executor.call_count == 1


def test_missing_service_connection_returns_connect_service_action():
    service, _ = _service(lambda target, user_id, capability: None)
    preflight = service.preflight_target(
        capability_id=3,
        target={
            "target_type": "service",
            "cluster_name": "prod",
            "namespace": "order",
            "service_name": "order-service",
        },
        user_id=1,
    )
    assert preflight["ready"] is False
    assert preflight["actions"][0]["type"] == "connect_service"
```

- [ ] **Step 2: 抽取诊断服务**

把以下逻辑从路由中移入 `DiagnosisExecutionService`：

- 能力查询和权限。
- ParameterValidator。
- connection/service 目标解析。
- Arthas Ready 校验。
- quick/tool、scenario、ai、mcp 的真实执行分发。
- cancel_event 和日志/结果转换。

服务接收已有 `run_id`，不得调用 `_create_task_log_for_diagnosis()` 创建第二条运行记录。

- [ ] **Step 3: 让即时诊断路由复用 one-shot gateway**

`POST /api/tasks/diagnosis/execute` 保留现有请求格式，但内部转换为：

```python
gateway.start_one_shot({
    "execution_source": "diagnosis_capability",
    "source_id": capability_id,
    "target": {"target_type": "connection", "connection_id": connection_id},
    "params": params,
}, user_id=current_user.id)
```

返回统一 `202 + run_id`；前端继续通过 run 状态接口轮询。

- [ ] **Step 4: 运行诊断、Agent 和取消测试**

Run: `python -m pytest tests/test_diagnosis_execution_service.py tests/test_agent_task_center_api.py tests/test_agent_task_center_bridge.py tests/test_diagnosis_frontend.py -q`

Expected: PASS。

---

### Task 8: 工具箱和任务向导接入统一闭环

**Files:**
- Modify: `static/js/components/toolbox.js`
- Modify: `static/js/components/scheduler-wizard.js`
- Modify: `static/js/components/task-center.js`
- Modify: `static/tasks.html`
- Modify: `tests/test_task_center_frontend.py`
- Modify: `tests/test_tool_management_no_autofill.py`

**Interfaces:**
- Consumes: `/api/tasks/tool-options`
- Consumes: `/api/tasks/definitions/preflight`
- Consumes: `/api/tasks/definitions`
- Consumes: `POST /api/tasks/runs`
- Consumes: run detail/artifact APIs

- [ ] **Step 1: 写前端契约测试**

```python
def test_toolbox_uses_canonical_source_apis():
    assert "/tasks/tool-options?source=script_template" in TOOLBOX
    assert "/tasks/tool-options?source=diagnosis_capability" in TOOLBOX
    assert "/tasks/script-tools" not in TOOLBOX
    assert "/tasks/quick-actions" not in TOOLBOX


def test_toolbox_actions_open_task_or_one_shot_flow():
    assert "openTaskWizardWithSource" in TOOLBOX
    assert "runToolboxSourceOnce" in TOOLBOX
    assert "setTimeout(() => toast('执行成功'" not in TOOLBOX


def test_task_center_polls_real_run_after_submit():
    assert "response.status === 202" in TASK_CENTER_V2
    assert "pollTaskRun" in TASK_CENTER_V2
    assert "/tasks/runs/" in TASK_CENTER_V2
```

- [ ] **Step 2: 改写工具箱来源加载**

- 脚本页读取 `tool-options?source=script_template`。
- 快捷诊断页读取 `tool-options?source=diagnosis_capability` 并过滤 `category='quick'`。
- 工具包页继续维护 `tool_packages`，但任务动作只使用 option 快照。
- 删除对旧三表 API 的调用和字段名 `command_template/capability_id` 拼接。

- [ ] **Step 3: 为每张来源卡片提供两个真实动作**

- `创建任务`：调用 `openTaskWizardWithSource(option)`，向导预选来源并要求填写目标和参数。
- `立即运行`：打开精简目标/参数/风险确认弹窗，提交 `POST /api/tasks/runs`。
- `tool_package` 在目标解析后展示兼容 artifact；用户必须确认 artifact_id，不能只提交“linux”或依赖列表第一项。
- 快捷诊断使用 `立即诊断` 文案；高风险能力必须二次确认。
- 提交成功后打开统一运行详情，不在工具箱本地模拟完成。

- [ ] **Step 4: 统一向导和运行详情状态**

- 来源选择后展示 `execution_ready/execution_policy`。
- 保存或运行前展示结构化 preflight checks/actions。
- `missing_distribution` 主动作打开工具箱分发弹窗，分发成功后重试同一草稿。
- `artifact_incompatible/target_unavailable/target_churn/confirmation_required/connection_required` 只根据稳定 status 和 `actions[].type` 渲染，不解析 message 文本。
- `replayed=true` 时直接打开原 run；不得再次显示“已创建新任务”或重复提交。
- 运行详情轮询真实 run，展示来源、目标、步骤、日志、产物和证据提升。

- [ ] **Step 5: 运行前端契约测试**

Run: `python -m pytest tests/test_task_center_frontend.py tests/test_tool_management_no_autofill.py tests/test_diagnosis_frontend.py -q`

Expected: PASS。

---

### Task 9: 定时任务和 Agent 复用同一执行入口

**Files:**
- Modify: `api/scheduler_routes.py`
- Modify: `api/task_center.py`
- Modify: `services/agent_harness/task_center_bridge.py`
- Modify: `tests/test_scheduler_api_compat.py`
- Modify: `tests/test_agent_task_center_bridge.py`
- Modify: `tests/test_agent_task_center_api.py`

**Interfaces:**
- Consumes: `TaskExecutionGateway.start_definition()`
- Produces: scheduled and agent runs with the same `task_logs` contract

- [ ] **Step 1: 写同入口测试**

```python
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


def test_manual_scheduled_and_agent_reference_same_gateway_contract():
    task_center_source = (ROOT / "api" / "task_center.py").read_text(encoding="utf-8")
    scheduler_source = (ROOT / "api" / "scheduler_routes.py").read_text(encoding="utf-8")
    bridge_source = (ROOT / "services" / "agent_harness" / "task_center_bridge.py").read_text(encoding="utf-8")
    assert "start_definition" in task_center_source
    assert "execution_mode='scheduled'" in task_center_source or 'execution_mode="scheduled"' in scheduler_source
    assert "execution_mode=\"agent\"" in bridge_source or "execution_mode='agent'" in bridge_source
```

- [ ] **Step 2: 收敛调用方**

- 手动、定时、Agent 不得直接调用 `_execute_task()`、kubectl 或诊断执行函数。
- 定时任务每次重新解析 service 当前 Pod，并在创建 run 前预检。
- 定时预检失败更新 `last_triggered_at/next_run_at/last_warning_code/last_warning_message/last_resolved_target_json/consecutive_skip_count`，不创建 run，也不写 `last_run_id`。
- 定时成功创建 run 后写 `last_run_id`、清空 warning 并把 `consecutive_skip_count` 归零。
- Agent 只提交 registry option 的 `source/source_id/artifact_id/target/params`；工具包 artifact_id 必填，不得携带自由命令。
- 所有成功 Evidence 引用真实 `task_logs.id` 和 artifacts。

- [ ] **Step 3: 运行调度和 Agent 测试**

Run: `python -m pytest tests/test_scheduler_api_compat.py tests/test_agent_task_center_bridge.py tests/test_agent_task_center_api.py -q`

Expected: PASS。

---

### Task 10: 固定来源版本、触发幂等、重试与产物收口

**Files:**
- Create: `services/tool_package_service.py`
- Create: `services/task_run_finalizer.py`
- Create: `services/task_run_recovery.py`
- Create: `tests/test_tool_package_versioning.py`
- Create: `tests/test_task_run_idempotency.py`
- Create: `tests/test_task_run_finalization.py`
- Modify: `models/db.py`
- Modify: `services/task_execution_gateway.py`
- Modify: `services/task_run_executor.py`
- Modify: `api/task_center.py`
- Modify: `static/js/components/task-center.js`
- Modify: `static/js/components/scheduler-wizard.js`

**Interfaces:**
- Produces: `ToolPackageService.create_version(tool_key, version, metadata, artifacts, user_id) -> dict`
- Produces: `ToolPackageService.add_artifact(package_id, artifact, user_id) -> dict`
- Produces: `ToolPackageService.update_metadata(package_id, changes, user_id) -> dict`
- Produces: `ToolPackageService.revoke_package(package_id, user_id) -> dict`
- Produces: `ToolPackageService.revoke_artifact(artifact_id, user_id) -> dict`
- Produces: `TaskExecutionGateway.start_definition(task, user_id, execution_mode, idempotency_key, retry_of_run_id=None) -> dict`
- Produces: `build_retry_run_payload(original_run, idempotency_key) -> dict`
- Produces: `build_output_id(relative_posix_path) -> str`
- Produces: `TaskRunFinalizer.finalize(run_id, execution_result, source_snapshot) -> dict`
- Produces: `TaskRunRecovery.reconcile_on_startup(now) -> int`

- [ ] **Step 1: 写工具版本不可变测试**

```python
from unittest.mock import MagicMock

import pytest

from services.tool_package_service import ToolPackageService


def test_create_new_tool_version_inserts_new_row():
    database = MagicMock()
    database.fetch_one.return_value = None
    database.insert.side_effect = [22, 1201]
    service = ToolPackageService(database)
    result = service.create_version(
        tool_key="k8s_scan",
        version="2.0.4",
        metadata={
            "name": "K8s Scan",
            "description": "Kubernetes scan tool",
        },
        artifacts=[{
            "artifact_key": "linux-x64",
            "os": "linux",
            "arch": "amd64",
            "file_path": "tools/tool-packages/k8s_scan-2.0.4.tar.gz",
            "file_name": "k8s_scan-2.0.4.tar.gz",
            "file_size": 128,
            "sha256": "abc",
            "install_path": "/tmp/diagnostic-tools/k8s_scan-2.0.4.tar.gz",
            "archive_type": "tar.gz",
            "extract_dir": "/tmp/diagnostic-tools/k8s_scan/current",
            "executable_path": "/tmp/diagnostic-tools/k8s_scan/current/k8s_scan",
            "launch_command": "./k8s_scan",
        }],
        user_id=1,
    )
    assert result["id"] == 22
    assert result["artifacts"][0]["id"] == 1201
    assert [call.args[0] for call in database.insert.call_args_list] == [
        "tool_packages",
        "tool_package_artifacts",
    ]
    assert database.update.call_count == 0


def test_existing_artifact_key_cannot_be_overwritten():
    database = MagicMock()
    database.fetch_one.return_value = {"id": 1201, "sha256": "abc"}
    service = ToolPackageService(database)
    with pytest.raises(ValueError, match="immutable"):
        service.add_artifact(22, {
            "artifact_key": "linux-x64",
            "sha256": "changed",
        }, user_id=1)
```

- [ ] **Step 2: 实现工具版本服务和 API**

实现规则：

- `POST /api/tasks/tool-packages/{package_id}/versions` 复用原工具的 `tool_key`，创建新版本行。
- `POST /api/tasks/tool-packages/{package_id}/artifacts` 只允许新增不存在的 `artifact_key`；已存在 key 返回 `409 immutable_artifact`。
- 上传接口按 `tool_key + version` 查找；相同版本允许新增不同系统 artifact，但不能覆盖已有 artifact。
- `PUT /tool-packages/{id}` 只允许 `name/description/status/usage_markdown/source_url`。
- `POST /tool-packages/{id}/revoke` 撤销整个版本；`POST /tool-artifacts/{id}/revoke` 只撤销单个 artifact，均不删除文件和历史。
- 任务向导发现相同 `tool_key` 有更高版本时展示提示，不自动修改任务。

- [ ] **Step 3: 写幂等与重试测试**

```python
import sqlite3

import pytest

from backend.config import Config
from models.db import Database
from services.task_execution_gateway import build_retry_run_payload


def test_task_logs_idempotency_key_is_unique(tmp_path, monkeypatch):
    Database._instance = None
    monkeypatch.setattr(Config, "DB_FILE", str(tmp_path / "arthas.db"))
    database = Database()
    database.initialize()
    payload = {
        "id": "run-1",
        "idempotency_key": "manual:5:abc",
        "execution_source": "inline_script",
        "source_id": None,
        "execution_type": "script",
        "execution_mode": "manual",
        "target_json": "{}",
        "params_json": "{}",
        "source_snapshot_json": "{}",
        "status": "pending",
    }
    database.insert("task_logs", payload)
    with pytest.raises(sqlite3.IntegrityError):
        database.insert("task_logs", {**payload, "id": "run-2"})
    Database._instance = None


def test_retry_payload_links_original_and_keeps_snapshot():
    original = {
        "id": "run-old",
        "task_id": 5,
        "execution_source": "tool_package",
        "source_id": 12,
        "target_json": '{"pod_name":"app-1"}',
        "params_json": '{"top_n":10}',
        "source_snapshot_json": '{"sha256":"abc"}',
    }
    payload = build_retry_run_payload(original, "retry:run-old:1")
    assert payload["retry_of_run_id"] == "run-old"
    assert payload["idempotency_key"] == "retry:run-old:1"
    assert payload["tool_artifact_id"] == original["tool_artifact_id"]
    assert payload["source_snapshot_json"] == original["source_snapshot_json"]
```

- [ ] **Step 4: 实现触发 key 和重试 API**

生成规则：

- 手动：前端生成 UUID，格式 `manual:{task_id}:{uuid}`。
- one-shot：格式 `oneshot:{user_id}:{uuid}`。
- 调度：格式 `schedule:{schedule_id}:{scheduled_at_iso}`。
- Agent：格式 `agent:{session_id}:{plan_step_id}:{attempt}`。
- 重试：格式 `retry:{original_run_id}:{uuid}`。

`TaskExecutionGateway` 创建 run 前先按 `idempotency_key` 查询；存在时直接返回原 run，不重复预检后的副作用和后台提交。

新增 `POST /api/tasks/runs/{run_id}/retry`：

- 读取原 run 的来源、目标、参数和快照。
- 对当前来源状态、权限、目标和分发重新预检。
- 创建新 run，写 `retry_of_run_id=原 run_id`。
- 原 run 永远不改回 pending/running。

- [ ] **Step 5: 写产物最终化测试**

```python
from unittest.mock import MagicMock

from services.task_execution_gateway import ExecutionResult
from services.task_run_finalizer import TaskRunFinalizer, build_output_id
from services.task_run_recovery import TaskRunRecovery


def test_required_artifact_failure_marks_run_failed():
    database = MagicMock()
    finalizer = TaskRunFinalizer(
        database=database,
        log_writer=lambda run_id, result: f"{run_id}/execution.log",
        artifact_collector=lambda run_id, result: [],
        pod_cleaner=MagicMock(),
    )
    finalized = finalizer.finalize(
        "run-1",
        ExecutionResult(
            status="success",
            exit_code=0,
            summary="command completed",
            log_path="",
            result={},
            artifacts=[],
        ),
        source_snapshot={
            "evidence_schema": {
                "artifacts": [{"name": "report.json", "required": True}]
            }
        },
    )
    assert finalized["status"] == "failed"
    assert finalized["result"]["failure_type"] == "artifact_collection_failed"


def test_output_id_is_stable_and_not_a_tool_artifact_id():
    assert build_output_id("reports/summary.json") == build_output_id("reports/summary.json")
    assert len(build_output_id("reports/summary.json")) == 24
    assert build_output_id("reports/summary.json") != "1201"


def test_cleanup_failure_keeps_success_with_warning():
    cleaner = MagicMock(side_effect=RuntimeError("cleanup denied"))
    finalizer = TaskRunFinalizer(
        database=MagicMock(),
        log_writer=lambda run_id, result: f"{run_id}/execution.log",
        artifact_collector=lambda run_id, result: [{"name": "report.json", "sha256": "abc"}],
        pod_cleaner=cleaner,
    )
    finalized = finalizer.finalize(
        "run-2",
        ExecutionResult(
            status="success",
            exit_code=0,
            summary="command completed",
            log_path="",
            result={},
            artifacts=[],
        ),
        source_snapshot={
            "evidence_schema": {
                "artifacts": [{"name": "report.json", "required": True}]
            }
        },
    )
    assert finalized["status"] == "success"
    assert finalized["artifacts"][0]["output_id"]
    assert finalized["result"]["cleanup"]["status"] == "pending"


def test_startup_recovery_marks_orphaned_runs_failed():
    database = MagicMock()
    database.fetch_all.return_value = [{"id": "run-orphan"}]
    recovery = TaskRunRecovery(database)
    assert recovery.reconcile_on_startup("2026-07-17 10:00:00") == 1
    updates = database.update.call_args.args[1]
    assert updates["status"] == "failed"
    assert "controller_restarted" in updates["result_json"]
```

- [ ] **Step 6: 实现最终化和本地保留策略**

固定顺序：

1. 通过 `RunLogStore` 写完整运行日志到 `data/task-logs/{run_id}/execution.log`，数据库只保存相对 `log_path={run_id}/execution.log`。
2. 拉取并索引产物，计算本地 sha256。
3. 生成 `output_id=sha256(relative_posix_path)[:24]`，写入 `result_json.artifacts[]`；同一 run 冲突时失败，下载只按 run_id + output_id 查索引。
4. 按 `source_snapshot.evidence_schema` 检查必需产物。
5. 持久化 `log_path/result_json/artifacts`。
6. 必需证据完整时清理 Pod `/tmp/task-center-runs/{run_id}`。
7. 写最终 success/failed；清理失败只写 `result.cleanup.status='pending'`。

系统配置使用：

- `task_center.local_retention_days`：默认 30。
- `task_center.failed_pod_cleanup_delay_hours`：默认 24。

本地文件过期后保留 `task_logs`，把 artifact 的 `availability` 更新为 `expired`，不再使用主表 `is_archived/retention_days`。

- [ ] **Step 7: 实现控制面重启收口**

`TaskRunRecovery.reconcile_on_startup(now)`：

- 查询 `status IN ('pending','running')` 且 `heartbeat_at` 早于启动时间的 run。
- 更新为 `failed`，写 `result.failure_type='controller_restarted'` 和 `finished_at`。
- 不自动重新执行；用户可通过 retry API 创建新 run。
- 后台 worker 每 15 秒更新 `heartbeat_at`，完成或取消后停止。

- [ ] **Step 8: 运行版本、幂等和最终化测试**

Run: `python -m pytest tests/test_tool_package_versioning.py tests/test_task_run_idempotency.py tests/test_task_run_finalization.py tests/test_task_center_source_schema.py -q`

Expected: PASS。

---

### Task 11: 自动化、真实 Kubernetes 和文档验收

**Files:**
- Modify: `docs/specs/04-task-center.md`
- Modify: `docs/tool-management.md`
- Modify: `docs/plans/03-task-center-plan.md`
- Create: `docs/evidence/task-center-toolbox-closed-loop/README.md`

**Interfaces:**
- Produces: automated test evidence
- Produces: real Kubernetes evidence package

- [ ] **Step 1: 运行完整自动化测试**

Run:

```powershell
python -m pytest `
  tests/test_task_center_source_schema.py `
  tests/test_task_source_registry.py `
  tests/test_task_target_resolver.py `
  tests/test_toolbox.py `
  tests/test_tool_distribution_gateway.py `
  tests/test_task_run_executor.py `
  tests/test_diagnosis_execution_service.py `
  tests/test_tool_package_versioning.py `
  tests/test_task_run_idempotency.py `
  tests/test_task_run_finalization.py `
  tests/test_task_center_toolchain.py `
  tests/test_task_center_frontend.py `
  tests/test_scheduler_api_compat.py `
  tests/test_agent_task_center_bridge.py `
  tests/test_agent_task_center_api.py `
  -q
```

Expected: PASS。

- [ ] **Step 2: 验证源码中无旧表运行依赖**

Run:

```powershell
rg -n "script_tools|quick_actions|tool_distributions|run_type|FROM\s+task_runs|INTO\s+task_runs|UPDATE\s+task_runs|TABLE(?:\s+IF\s+NOT\s+EXISTS)?\s+task_runs|ALTER\s+TABLE\s+task_runs" models api services static tests
```

Expected: 无运行时代码命中；允许文档中的删除说明命中。

- [ ] **Step 3: 验证新数据库结构**

Run:

```powershell
python -c "from models.db import Database; Database().initialize(); print('schema initialized')"
```

Expected: 输出 `schema initialized`，SQLite 中不存在四张旧表。

- [ ] **Step 4: 运行真实 Kubernetes 九场景**

1. `tool_package`：登记 `k8s_scan` → 分发 → 创建服务任务 → 预检 → 后台运行 → 下载产物。
2. 服务滚动：Pod A 成功运行后滚动为 Pod B，第二次运行重新解析 B，未分发时返回 need_action，不创建假失败 run。
3. 多副本稳定性：同一 Service 同时存在两个 Ready 副本，连续预检始终选择最早创建实例；删除该实例后选择剩余实例；全部副本非 Ready 时返回 `target_unavailable`。
4. `script_template`：选择只读脚本 → 创建任务 → 固定间隔运行 → 两次 run 使用不同 `run_id`。
5. `diagnosis_capability`：选择 quick 能力 → 复用 Arthas Ready 连接 → 产生真实 run 和日志，不执行 echo 替身。
6. Agent：从同一 option 生成计划 → preflight → 执行 → Evidence 打开运行详情和产物。
7. 版本固定：任务固定 `k8s_scan 2.0.3` 后登记 2.0.4，原任务继续显示并使用 2.0.3；人工升级后重新预检和分发 2.0.4。
8. 幂等与重试：相同 idempotency key 连续提交两次只产生一个 run；失败 run 点击重试产生新 run，并通过 `retry_of_run_id` 引用原 run。
9. artifact 隔离：同一 package 登记 linux-x64 与 linux-arm64；目标 amd64 只允许选择和复用 x64 分发，切到 arm64 Node 后返回 `artifact_incompatible`，人工切换 artifact 后重新分发并成功运行。

证据目录必须包含：

```text
docs/evidence/task-center-toolbox-closed-loop/
├── README.md
├── tool-option.json
├── task-definition.json
├── preflight.json
├── run.json
├── artifacts.json
├── distribution.json
├── service-rollout.json
├── target-selection.json
├── artifact-selection.json
├── source-upgrade.json
├── retry-chain.json
└── agent-evidence.json
```

- [ ] **Step 5: 更新权威文档完成状态**

只有自动化测试和真实 Kubernetes 九场景都有证据后，才能把 F11、F12、F13、F14 和本计划标记完成。

---

## Self-Review Checklist

- [ ] 四类来源都存在权威表或明确的 one-shot 语义。
- [ ] 工具箱、任务中心、定时任务和 Agent 没有第二套执行入口。
- [ ] 所有预检失败路径均证明不创建 run。
- [ ] 所有成功路径均产生真实 `task_logs.id`。
- [ ] tool package、script template、diagnosis capability 均有真实执行测试。
- [ ] 工具包分发成功必须有 Pod sha256 证据。
- [ ] 页面成功态来自后端 run，不来自本地模拟。
- [ ] 文档、字段、枚举、API 路径和测试名称一致。
- [ ] 占位词扫描通过，所有步骤都给出精确文件、接口、命令和预期结果。
