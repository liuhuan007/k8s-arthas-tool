# Database Authority Reset and Cleanup Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 以空数据库重新初始化为唯一支持路径，删除旧表、旧字段、旧 API、旧 DDL 和兼容迁移逻辑，建立面向真实诊断闭环的单一数据库权威。

**Architecture:** `models/schema.py` 保存唯一 Schema，`models/db.py` 只负责数据库连接和执行，不再在启动时 ALTER 或 RENAME。`task_logs.id` 是唯一 run_id，调度、模型配置、角色委派和工具分发各保留一套权威表。

**Tech Stack:** SQLite、Python 3.11+、Flask、pytest。

---

## Global Constraints

- 数据库允许重新初始化，不实现旧库迁移。
- 不保留废弃表双写、兼容读取或启动探测。
- `agent_expert_tasks` 是明确删除目标；仅在空库初始化中创建 `agent_delegation_tasks`，不 ALTER、RENAME、迁移或兼容旧表。
- 暂时保留 `profiler_tasks` 和 `arthas_command_logs`，但 Agent 动作只能写 `task_logs`。
- 不新增服务记忆正文表。
- 不自动删除 `data/db/arthas.db`；最终重置必须显式执行并单独确认。
- 不自动 stage、commit、reset、checkout 或 clean。
- 实施顺序固定为：术语契约与代码重命名 → 本计划 Task 3 的数据库 Schema → 术语计划 Task 7 的角色任务持久化 → CPU 高闭环计划。

### Task 1: 建立数据库权威测试

**Files:**
- Create: `tests/test_database_authority_schema.py`
- Modify: `tests/test_intelligent_diagnosis_schema.py`

- [ ] **Step 1: 编写失败测试**

```python
DELETED_TABLES = {
    "ai_chat_history", "ai_config",
    "scheduler_tasks", "scheduler_runs", "scheduler_schedules",
    "script_tools", "quick_actions",
    "capability_user_groups", "user_group_members",
    "tool_distributions", "agent_expert_tasks",
}

REQUIRED_TABLES = {
    "agent_sessions", "agent_events", "agent_delegation_tasks",
    "diagnosis_reports", "task_logs", "step_logs",
    "diagnosis_cases", "case_matches", "model_configs",
    "task_definitions", "task_schedules",
    "tool_packages", "tool_package_distributions",
}

def test_fresh_database_uses_authoritative_tables(database):
    rows = database.fetch_all(
        "SELECT name FROM sqlite_master WHERE type = 'table'"
    )
    names = {row["name"] for row in rows}
    assert REQUIRED_TABLES <= names
    assert not (DELETED_TABLES & names)


def test_delegation_task_schema_has_role_contract(database):
    columns = {
        row["name"]
        for row in database.fetch_all("PRAGMA table_info(agent_delegation_tasks)")
    }
    assert {"id", "session_id", "parent_task_id", "role_key"} <= columns

    foreign_keys = database.fetch_all(
        "PRAGMA foreign_key_list(agent_delegation_tasks)"
    )
    assert any(
        row["from"] == "parent_task_id"
        and row["table"] == "agent_delegation_tasks"
        and row["to"] == "id"
        and row["on_delete"] == "SET NULL"
        for row in foreign_keys
    )

    indexes = database.fetch_all("PRAGMA index_list(agent_delegation_tasks)")
    assert "idx_agent_delegation_tasks_session_status_created" in {
        row["name"] for row in indexes
    }
```

- [ ] **Step 2: 运行测试确认失败**

Run: `pytest tests/test_database_authority_schema.py -q`

Expected: FAIL，当前 Schema 仍创建旧表。

### Task 2: 提取唯一 Schema 安装器

**Files:**
- Create: `models/schema.py`
- Modify: `models/db.py`

- [ ] **Step 1: 创建安装接口**

```python
def install_schema(connection: sqlite3.Connection) -> None:
    connection.execute("PRAGMA foreign_keys = ON")
    for statement in SCHEMA_STATEMENTS:
        connection.execute(statement)
    for statement in INDEX_STATEMENTS:
        connection.execute(statement)
```

- [ ] **Step 2: 简化初始化**

```python
def init_schema(self) -> None:
    with self.get_connection() as connection:
        install_schema(connection)
        seed_system_configs(connection)
        seed_default_admin(connection)
```

删除所有 `ALTER TABLE`、`RENAME TO`、逐字段 `SELECT ... LIMIT 1` 和旧表探测。

- [ ] **Step 3: 运行 Schema 测试**

Run: `pytest tests/test_database_authority_schema.py -q`

Expected: 基础表契约通过。

### Task 3: 重建运行记录表

**Files:**
- Modify: `models/schema.py`
- Modify: `services/agent_harness/task_center_bridge.py`
- Modify: `services/agent_tool_gateway.py`
- Modify: `services/workflow_engine.py`
- Modify: `api/task_center.py`
- Modify: `api/scheduler_routes.py`
- Modify: `services/task_logs_cleanup_service.py`

- [ ] **Step 1: 创建 `agent_delegation_tasks` 权威表**

执行依赖：先完成术语计划 Tasks 1–6 的类型与代码重命名，再由本任务在 `models/schema.py` 安装该表；术语计划 Task 7 只能在此表存在后实现角色任务持久化，CPU 高闭环计划随后才可消费其结果。`agent_sessions` 必须先于本表创建。

```sql
CREATE TABLE agent_delegation_tasks (
    id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL,
    parent_task_id TEXT,
    role_key TEXT NOT NULL,
    status TEXT NOT NULL,
    input_json TEXT NOT NULL DEFAULT '{}',
    output_json TEXT NOT NULL DEFAULT '{}',
    error_message TEXT,
    started_at TEXT,
    finished_at TEXT,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (session_id) REFERENCES agent_sessions(id) ON DELETE CASCADE,
    FOREIGN KEY (parent_task_id) REFERENCES agent_delegation_tasks(id) ON DELETE SET NULL
)
```

```sql
CREATE INDEX idx_agent_delegation_tasks_session_status_created
ON agent_delegation_tasks(session_id, status, created_at DESC)
```

`agent_expert_tasks` 只在 `DELETED_TABLES` 断言中作为删除目标出现；不得 ALTER、RENAME、迁移或兼容读取。`AgentDelegationTask.id` 与数据库主键 `agent_delegation_tasks.id` 一一对应，不创建第二个任务标识。

- [ ] **Step 2: 创建精简 `task_logs`**

```sql
CREATE TABLE task_logs (
    id TEXT PRIMARY KEY,
    task_id INTEGER,
    capability_id TEXT,
    user_id INTEGER NOT NULL,
    session_id TEXT,
    plan_step_id TEXT,
    action_id TEXT,
    status TEXT NOT NULL,
    execution_mode TEXT NOT NULL,
    execution_type TEXT NOT NULL,
    target_json TEXT NOT NULL DEFAULT '{}',
    params_json TEXT NOT NULL DEFAULT '{}',
    result_json TEXT NOT NULL DEFAULT '{}',
    exit_code INTEGER,
    duration_ms INTEGER,
    started_at TEXT,
    finished_at TEXT,
    error_message TEXT,
    log_path TEXT,
    connection_snapshot_json TEXT NOT NULL DEFAULT '{}',
    capability_snapshot_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (session_id) REFERENCES agent_sessions(id) ON DELETE SET NULL
)
```

- [ ] **Step 3: 创建同构归档表**

`task_logs_archive` 使用同一业务字段，只额外增加 `archived_at`。

- [ ] **Step 4: 重建 `step_logs`**

```sql
CREATE TABLE step_logs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT NOT NULL,
    step_number INTEGER NOT NULL,
    step_name TEXT,
    step_type TEXT,
    status TEXT NOT NULL DEFAULT 'pending',
    result_json TEXT NOT NULL DEFAULT '{}',
    log_path TEXT,
    duration_ms INTEGER,
    error_message TEXT,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (run_id) REFERENCES task_logs(id) ON DELETE CASCADE
)
```

- [ ] **Step 5: 更新写入契约**

所有 stdout/stderr 写入日志文件；`result_json` 只保存结构化摘要和 artifact refs。所有 Agent 动作必须带 `session_id`、`plan_step_id`、`action_id`。角色任务持久化由术语计划 Task 7 在本表安装后实现，并使用 `AgentDelegationTask.id` 作为写入 `id`。

- [ ] **Step 6: 运行测试**

Run: `pytest tests/test_task_center_toolchain.py tests/test_agent_task_center_bridge.py tests/test_agent_task_center_api.py -q`

Expected: PASS。

### Task 4: 重建案例表

**Files:**
- Modify: `models/schema.py`
- Modify: `services/agent_harness/case_promoter.py`
- Modify: `api/knowledge.py`
- Modify: `api/task_center.py`

- [ ] **Step 1: 创建 Scope 派生案例**

`diagnosis_cases` 必须包含：

```text
scope_type, scope_key, scope_json,
source_session_id, source_report_id,
evidence_run_ids_json, applicability
```

`applicability` 只允许 `scope_only` 或 `generalized`，默认 `scope_only`。

- [ ] **Step 2: 重建匹配表**

```sql
CREATE TABLE case_matches (
    id TEXT PRIMARY KEY,
    case_id TEXT NOT NULL,
    session_id TEXT NOT NULL,
    report_id TEXT,
    match_score REAL NOT NULL,
    match_reason_json TEXT NOT NULL DEFAULT '{}',
    matched_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
)
```

删除含义不清晰的 `execution_id`。

- [ ] **Step 3: 运行案例测试**

Run: `pytest tests/test_agent_convergence_baseline.py tests/test_agent_report_api.py tests/test_agent_evidence_api.py -q`

Expected: PASS。

### Task 5: 删除旧调度器

**Files:**
- Delete: `backend/scheduler/models.py`
- Modify: `api/scheduler_routes.py`
- Modify: `server.py`
- Modify: `api/__init__.py`

- [ ] **Step 1: 删除旧模块和旧表错误分支**

`/api/scheduler/*` 只允许读写：

```text
task_definitions
task_schedules
task_logs
```

旧资源 ID 统一返回 404，不再提示迁移。

- [ ] **Step 2: 运行调度测试**

Run: `pytest tests/test_scheduler_api_compat.py tests/test_task_center_frontend.py -q`

Expected: PASS。

### Task 6: 删除空壳 API 和能力用户组

**Files:**
- Modify: `api/task_center.py`
- Modify: `backend/core/diagnosis_capabilities.py`
- Modify: `models/schema.py`
- Modify: related frontend tests

- [ ] **Step 1: 删除路由**

删除：

```text
/script-tools
/script-tools/<id>
/quick-actions
/quick-actions/<id>
```

- [ ] **Step 2: 删除用户组能力**

删除 `capability_user_groups`、`user_group_members` DDL 和查询。P0 visibility 只允许 `public/private`。

- [ ] **Step 3: 运行能力测试**

Run: `pytest tests/test_task_center_toolchain.py tests/test_capability_registry.py tests/test_toolchain_frontend.py -q`

Expected: PASS。

### Task 7: 统一工具包分发表

**Files:**
- Modify: `api/task_center.py`
- Modify: `services/task_execution_gateway.py`
- Modify: `models/schema.py`

- [ ] **Step 1: 删除 `tool_distributions` API**

删除旧表详情、单条重试和批量重试实现。

- [ ] **Step 2: 在权威表上实现重试**

```python
def retry_tool_package_distribution(distribution_id: int, user_id: int) -> dict:
    previous = load_owned_distribution(distribution_id, user_id)
    package = load_package(previous["package_id"])
    return distribute_and_record(
        package,
        target_from_distribution(previous),
        previous["install_path"],
    )
```

每次重试追加新记录，不覆盖历史。

- [ ] **Step 3: 运行分发测试**

Run: `pytest tests/test_task_center_toolchain.py tests/test_tool_management_no_autofill.py -q`

Expected: PASS。

### Task 8: 删除重复字段

**Files:**
- Modify: `models/schema.py`
- Modify: `backend/app_context.py`
- Modify: `services/agent_harness/scope_resolver.py`
- Modify: `services/authorization_service.py`
- Modify: `api/task_center.py`
- Modify: `backend/core/diagnosis_capabilities.py`

- [ ] **Step 1: 连接归属统一**

删除 `connections.user_id`，所有普通用户查询统一使用 `owner_user_id`。

- [ ] **Step 2: 工具校验统一**

删除 `tool_packages.checksum`，调用方只读取：

```python
expected_sha = str(package.get("sha256") or "").strip()
```

- [ ] **Step 3: 能力 handler 统一**

删除 `diagnosis_capabilities.arthas_command`、`steps_json`、`handler`、`github_issue`，只保留 `handler_key` 和受控模板引用。

- [ ] **Step 4: 运行权限测试**

Run: `pytest tests/test_diagnosis_scope.py tests/test_capability_registry.py tests/test_agent_tool_gateway.py tests/test_tool_management_no_autofill.py -q`

Expected: PASS。

### Task 9: 重建模板唯一键

**Files:**
- Modify: `models/schema.py`
- Modify: `api/task_center.py`
- Modify: related template tests

- [ ] **Step 1: 增加字段和唯一键**

```sql
template_key TEXT NOT NULL UNIQUE,
source_type TEXT NOT NULL DEFAULT 'builtin',
review_status TEXT NOT NULL DEFAULT 'approved',
generated_by_model_config_id INTEGER
```

- [ ] **Step 2: 使用稳定 UPSERT**

```sql
INSERT INTO script_templates (...) VALUES (...)
ON CONFLICT(template_key) DO UPDATE SET
    name = excluded.name,
    script_body = excluded.script_body,
    updated_at = CURRENT_TIMESTAMP
```

模型生成脚本默认 `review_status='pending'`，审核前禁止执行。

- [ ] **Step 3: 运行模板测试**

Run: `pytest tests/test_task_center_toolchain.py tests/test_task_center_frontend.py -q`

Expected: 重复初始化后模板数量不增长。

### Task 10: 提供显式数据库重置工具

**Files:**
- Create: `tools/reset_database.py`
- Create: `tests/test_database_reset_tool.py`
- Modify: `docs/references/database-schema.md`
- Modify: `docs/references/database-migration-guide.md`

- [ ] **Step 1: 实现路径保护**

```python
def reset_database(path: Path, *, force: bool) -> None:
    resolved = path.resolve()
    expected_root = (PROJECT_ROOT / "data" / "db").resolve()
    if expected_root not in resolved.parents:
        raise ValueError("database path must stay inside data/db")
    if not force:
        raise ValueError("--force is required")
    if resolved.exists():
        resolved.unlink()
    Database(str(resolved)).init_schema()
```

- [ ] **Step 2: 测试重置保护**

覆盖路径越界、缺少 `--force`、空目录重建和废弃表不存在。

- [ ] **Step 3: 运行测试**

Run: `pytest tests/test_database_reset_tool.py tests/test_database_authority_schema.py -q`

Expected: PASS。

### Task 11: 聚合回归

**Files:**
- Verify only.

- [ ] **Step 1: 废弃 API 反向断言**

Run:

```powershell
$obsolete = "ai_chat_history|ai_config|scheduler_tasks|scheduler_runs|scheduler_schedules|script_tools|quick_actions|capability_user_groups|user_group_members|tool_distributions|arthas_commands"
$scanScope = @("models", "api", "backend", "services", "static")
$matches = & rg -n $obsolete @scanScope
if ($LASTEXITCODE -eq 0) {
  $matches
  throw "Obsolete API or schema identifier found in active implementation paths."
}
if ($LASTEXITCODE -gt 1) {
  throw "rg failed with exit code $LASTEXITCODE."
}
Write-Output "PASS: no obsolete API or schema identifiers in scoped implementation paths."
```

扫描明确排除本计划及 `tests/test_database_authority_schema.py` 等承载废弃标识符列表的测试文件；这些排除项只允许把旧标识符作为删除目标或断言样本。Expected: PowerShell 反向断言通过；无活动代码引用。

- [ ] **Step 2: 定向测试**

Run:

```powershell
pytest tests/test_database_authority_schema.py tests/test_database_reset_tool.py tests/test_intelligent_diagnosis_schema.py tests/test_scheduler_api_compat.py tests/test_task_center_toolchain.py tests/test_agent_task_center_bridge.py -q
```

Expected: PASS。

- [ ] **Step 3: 聚合测试**

Run:

```powershell
pytest tests/test_agent_* tests/test_diagnosis_* tests/test_task_center_frontend.py tests/test_toolchain_frontend.py -q
```

Expected: PASS；只排除已经登记且与本计划无关的历史失败。

- [ ] **Step 4: 差异检查**

Run: `git diff --check`

Expected: exit 0。
