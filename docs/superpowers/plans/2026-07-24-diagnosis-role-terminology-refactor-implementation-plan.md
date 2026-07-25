# Diagnosis Role Terminology Refactor Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 将内部 Diagnosis Role Framework 全量规范为目标术语，并将角色委派任务表重建为 `agent_delegation_tasks`，不保留旧名称兼容层。

**Architecture:** 产品继续只有一套 `/api/agent/*` 会话链。`DiagnosisRoleDefinition` 描述 JVM、CPU、线程、日志等内部职责，`AgentCoordinator` 负责确定性路由，`AgentDelegationTask` 记录角色委派生命周期；所有真实执行仍经过 `CapabilityRegistry -> SafetyGate -> ActionExecutor -> Task Center`。

**Tech Stack:** Python 3.11+、Flask、SQLite、AgentScope 2.0.4.post1、pytest、YAML/Markdown 配置。

---

## Global Constraints

- 不保留 `Expert*` 类型别名、旧 import wrapper、旧请求字段或旧数据库表。
- 不新增第二套 Agent、Session、Event、Planner 或执行链。
- API 只接受 `role_key` / `selected_role_key`，拒绝所有旧字段。
- Agent 事件使用 `role_start` / `role_result`，不再写 `expert_start` / `expert_result`。
- 配置目录改为 `config/agents/diagnosis/roles/`。
- 环境变量改为 `AGENT_ROLE_RUNTIME`；旧变量不再读取。
- 工作区已有大量未提交变更，不自动 stage、commit、reset、checkout 或 clean。
- 本计划中出现的旧标识符仅限待删除对象、迁移来源或禁词测试清单；它们不是目标架构、兼容层或运行时名称。
- 执行顺序固定为：本计划 Tasks 1–6 的术语契约与代码重命名 → 数据库权威计划 Task 3 的 Schema 安装 → 本计划 Task 7 的角色任务持久化 → CPU 高闭环计划。

### 测试文件重命名清单

下列旧路径均为待删除测试来源；重命名后只保留右侧的新路径：

| 待删除测试来源 | 新测试路径 |
|---|---|
| `tests/test_expert_framework.py` | `tests/test_diagnosis_role_framework.py` |
| `tests/test_expert_coordinator.py` | `tests/test_agent_coordinator.py` |
| `tests/test_expert_configs.py` | `tests/test_diagnosis_role_configs.py` |
| `tests/test_agentscope_single_expert_runtime.py` | `tests/test_agentscope_single_role_runtime.py` |

### Task 1: 建立目标术语契约测试

**Files:**
- Create: `tests/test_diagnosis_role_terminology.py`
- Modify: `tests/test_docs_architecture_contract.py`

- [ ] **Step 1: 编写失败测试**

新增测试，断言目标模块和类型可以导入：

```python
from backend.agent.diagnosis_role_contracts import (
    AgentDelegationTask,
    DiagnosisRoleDefinition,
    DiagnosisRoleResult,
)
from backend.agent.diagnosis_role_registry import DiagnosisRoleRegistry
from backend.agent.diagnosis_role_router import DiagnosisRoleRouter
from services.agent_harness.agent_coordinator import AgentCoordinator


def test_diagnosis_role_contract_names_are_authoritative():
    assert DiagnosisRoleDefinition.__name__ == "DiagnosisRoleDefinition"
    assert AgentDelegationTask.__name__ == "AgentDelegationTask"
    assert DiagnosisRoleResult.__name__ == "DiagnosisRoleResult"
    assert DiagnosisRoleRegistry.__name__ == "DiagnosisRoleRegistry"
    assert DiagnosisRoleRouter.__name__ == "DiagnosisRoleRouter"
    assert AgentCoordinator.__name__ == "AgentCoordinator"
```

增加源码扫描测试，排除归档文档后禁止活动代码出现旧标识符：

```python
FORBIDDEN_ACTIVE_TOKENS = (
    "ExpertDefinition",
    "ExpertTask",
    "ExpertResult",
    "ExpertRegistry",
    "ExpertRouter",
    "ExpertCoordinator",
    "expert_key",
    "agent_expert_tasks",
    "AGENT_EXPERT_RUNTIME",
)
```

- [ ] **Step 2: 运行测试确认失败**

Run:

```powershell
pytest tests/test_diagnosis_role_terminology.py -q
```

Expected: FAIL，目标模块尚不存在且活动代码仍包含旧术语。

### Task 2: 重命名领域契约

**Files:**
- Create: `backend/agent/diagnosis_role_contracts.py`
- Modify: `backend/agent/__init__.py`
- Delete: `backend/agent/expert_contracts.py`
- Test: `tests/test_diagnosis_role_terminology.py`
- Rename tests logically: `tests/test_expert_framework.py` → `tests/test_diagnosis_role_framework.py`

- [ ] **Step 1: 创建目标 dataclass**

保持原安全校验，只替换领域名称：

```python
@dataclass(frozen=True)
class DiagnosisRoleDefinition:
    role_key: str
    name: str
    description: str
    domain: str
    version: str
    status: str
    routing_priority: int = 0
    supported_scope_types: tuple[str, ...] = ()
    symptom_types: tuple[str, ...] = ()
    skill_refs: tuple[str, ...] = ()
    mcp_tool_refs: tuple[str, ...] = ()
    tool_refs: tuple[str, ...] = ()
    output_schema: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class AgentDelegationTask:
    id: str
    session_id: str
    role_key: str
    status: str = "pending"
    parent_task_id: str | None = None
    input_payload: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class DiagnosisRoleResult:
    role_key: str
    role_version: str
    status: str
    hypotheses: tuple[str, ...] = ()
    capability_requests: tuple[Mapping[str, Any], ...] = ()
    analysis: Mapping[str, Any] = field(default_factory=dict)
    error: str = ""
```

将 `ExpertCollaborationEvent` 重命名为 `RoleCollaborationEvent`，字段使用 `role_key`。

- [ ] **Step 2: 更新包导出**

`backend/agent/__init__.py` 只导出新类型，不创建旧别名：

```python
from .diagnosis_role_contracts import (
    AgentDelegationTask,
    DiagnosisRoleDefinition,
    DiagnosisRoleResult,
    RoleCollaborationEvent,
)
```

- [ ] **Step 3: 运行领域契约测试**

Run:

```powershell
pytest tests/test_diagnosis_role_terminology.py tests/test_diagnosis_role_framework.py -q
```

Expected: contracts 相关测试通过；其余旧 import 继续失败。

### Task 3: 重命名 Registry、Router 与 Runtime

**Files:**
- Create: `backend/agent/diagnosis_role_registry.py`
- Create: `backend/agent/diagnosis_role_router.py`
- Create: `backend/agent/diagnosis_role_runtime.py`
- Create: `backend/agent/diagnosis_role_runtime_adapter.py`
- Modify: `backend/agent/agentscope_agent_factory.py`
- Modify: `backend/agent/agentscope_runtime_adapter.py`
- Delete: `backend/agent/expert_registry.py`
- Delete: `backend/agent/expert_router.py`
- Delete: `backend/agent/expert_runtime.py`
- Delete: `backend/agent/expert_runtime_adapter.py`

- [ ] **Step 1: 重命名 Registry 契约**

公开接口统一为：

```python
class DiagnosisRoleRegistry:
    def load_directory(self, path: Path) -> None: ...
    def get(self, role_key: str) -> DiagnosisRoleDefinition | None: ...
    def get_published(self, role_key: str) -> DiagnosisRoleDefinition | None: ...
    def list_all(self) -> list[DiagnosisRoleDefinition]: ...
    def list_published(self) -> list[DiagnosisRoleDefinition]: ...
```

配置必填字段统一为 `role_key`，错误类型改为 `DiagnosisRoleConfigError`。

- [ ] **Step 2: 重命名 Router 输出**

```python
class DiagnosisRoleRouter:
    def route(
        self,
        problem_text: str,
        scope: DiagnosisScope,
        capability_refs: set[tuple[str, str]] | None = None,
    ) -> list[DiagnosisRoleDefinition]:
        ...
```

模型分类 schema 只使用 `role_keys`，拒绝所有旧字段别名。

- [ ] **Step 3: 重命名 Runtime 与 Adapter**

目标类型：

```python
class DiagnosisRoleRuntime: ...
class DiagnosisRoleRuntimeAdapter(Protocol): ...
class BuiltinDiagnosisRoleRuntimeAdapter: ...
class DiagnosisRoleRuntimeAdapterError(RuntimeError): ...
class DiagnosisRoleRuntimeUnavailableError(DiagnosisRoleRuntimeAdapterError): ...
```

AgentScope metadata 使用：

```python
{"purpose": "diagnosis-role-analysis", "role_key": role.role_key}
```

- [ ] **Step 4: 运行 Runtime 测试**

Run:

```powershell
pytest tests/test_diagnosis_role_framework.py tests/test_diagnosis_role_runtime_adapter.py tests/test_agentscope_single_role_runtime.py -q
```

Expected: PASS。

### Task 4: 重命名 Coordinator 与可信工厂

**Files:**
- Create: `services/agent_harness/agent_coordinator.py`
- Create: `services/agent_harness/agent_coordinator_factory.py`
- Modify: `services/agent_harness/agent_runtime_settings.py`
- Modify: `services/agent_harness/__init__.py`
- Delete: `services/agent_harness/expert_coordinator.py`
- Delete: `services/agent_harness/expert_coordinator_factory.py`
- Rename test: `tests/test_expert_coordinator.py` → `tests/test_agent_coordinator.py`

- [ ] **Step 1: 定义 Coordinator 接口**

```python
class AgentCoordinator:
    def coordinate(
        self,
        context: ContextBundle,
        selected_role_key: str | None = None,
    ) -> list[AgentDelegationTask]:
        ...

    def run(
        self,
        context: ContextBundle,
        tasks: list[AgentDelegationTask] | None = None,
    ) -> list[DiagnosisRoleResult]:
        ...
```

持久化写入 `agent_delegation_tasks.role_key`。

- [ ] **Step 2: 修改可信运行时设置**

```python
runtime_name = str(values.get("AGENT_ROLE_RUNTIME", "builtin")).strip().lower()
if runtime_name not in {"builtin", "agentscope"}:
    raise ValueError("Unsupported diagnosis role runtime")
```

不读取任何旧运行时环境变量。

- [ ] **Step 3: 定义工厂**

```python
def build_agent_coordinator(
    *,
    role_registry=None,
    session_store=None,
    database=None,
    settings=None,
    agentscope_agent_factory=None,
) -> AgentCoordinator:
    ...
```

- [ ] **Step 4: 运行 Coordinator 测试**

Run:

```powershell
pytest tests/test_agent_runtime_settings.py tests/test_agent_coordinator.py -q
```

Expected: PASS。

### Task 5: 更新 Harness、API 与事件字段

**Files:**
- Modify: `api/agent.py`
- Modify: `api/agent_framework.py`
- Modify: `services/agent_harness/capability_registry.py`
- Modify: `services/agent_harness/action_executor.py`
- Modify: `services/agent_harness/diagnosis_planner.py`
- Modify: `services/agent_harness/evidence_collector.py`
- Modify: `services/agent_harness/report_writer.py`
- Modify: `services/agent_harness/session_store.py`
- Modify: related tests under `tests/test_agent_*`, `tests/test_capability_registry.py`, `tests/test_diagnosis_planner.py`

- [ ] **Step 1: 更新 API 输入输出**

`api/agent.py`：

```python
selected_role_key = data.get("role_key") or data.get("selected_role_key")
tasks = coordinator.coordinate(context, selected_role_key=selected_role_key)
```

响应和事件只返回 `role_key`。请求出现任何旧字段时返回 400，不静默兼容。

- [ ] **Step 2: 更新计划和能力引用**

`CapabilityOption`、`DiagnosisPlanStep`、SafetyGate payload、Evidence anchor 和 Report context 全部改为 `role_key`。

- [ ] **Step 3: 更新事件类型**

Session Store 只接受：

```python
ROLE_EVENT_TYPES = {"role_start", "role_result"}
```

数据库字段改为 `role_key`。

- [ ] **Step 4: 运行 Harness 聚合测试**

Run:

```powershell
pytest tests/test_agent_* tests/test_capability_registry.py tests/test_diagnosis_planner.py tests/test_evidence_collector.py tests/test_diagnosis_report_versions.py -q
```

Expected: PASS。

### Task 6: 重命名配置目录和配置键

**Files:**
- Create: `config/agents/diagnosis/roles/*.yaml`
- Create: `config/agents/diagnosis/roles/*.md`
- Delete: `config/agents/diagnosis/experts/`
- Modify: `tests/test_expert_configs.py` → `tests/test_diagnosis_role_configs.py`

- [ ] **Step 1: 重命名目录与稳定键**

示例：

```yaml
role_key: cpu-performance-role
name: CPU Performance Role
description: Analyze JVM and process CPU pressure using governed evidence.
domain: cpu_performance
version: 1.0.0
status: published
```

所有 `*-expert` 稳定键改为 `*-role`。Markdown 标题使用 `Diagnosis Role`，不再使用 Expert。

- [ ] **Step 2: 更新配置加载根目录**

默认目录：

```python
DEFAULT_DIAGNOSIS_ROLE_CONFIG_ROOT = Path("config/agents/diagnosis/roles")
```

- [ ] **Step 3: 运行配置测试**

Run:

```powershell
pytest tests/test_diagnosis_role_configs.py tests/test_diagnosis_role_framework.py -q
```

Expected: PASS。

### Task 7: 消费角色委派任务持久化契约

**Files:**
- Modify: `services/agent_harness/agent_coordinator.py`
- Modify: `services/agent_harness/session_store.py`
- Test: `tests/test_intelligent_diagnosis_schema.py`
- Test: `tests/test_agent_session_persistence.py`

- [ ] **Step 1: 更新消费契约测试**

前置条件：数据库权威计划 Task 3 已在 `models/schema.py` 安装 `agent_delegation_tasks`。本任务不定义 DDL，不修改 `models/db.py`，只消费该权威表并验证应用契约。

```python
def test_delegation_task_contract_uses_authoritative_schema(database):
    task = AgentDelegationTask(
        id="delegation-1",
        session_id="session-1",
        role_key="cpu-performance-role",
    )
    assert task.id == "delegation-1"

    tables = database.fetch_all(
        "SELECT name FROM sqlite_master WHERE type = 'table'"
    )
    names = {row["name"] for row in tables}
    assert "agent_delegation_tasks" in names
    assert "agent_expert_tasks" not in names

    columns = {
        row["name"]
        for row in database.fetch_all("PRAGMA table_info(agent_delegation_tasks)")
    }
    assert "id" in columns
    assert "role_key" in columns
    assert "expert_key" not in columns
```

- [ ] **Step 2: 更新持久化 SQL**

Coordinator 只读写数据库权威表 `agent_delegation_tasks` 和 `role_key`，无 ALTER/RENAME 兼容分支。应用对象 `AgentDelegationTask.id` 与数据库 `agent_delegation_tasks.id` 是同一稳定标识，不再引入第二个任务标识：

```sql
INSERT INTO agent_delegation_tasks (
    id, session_id, parent_task_id, role_key, status, input_json
) VALUES (?, ?, ?, ?, ?, ?)
```

- [ ] **Step 3: 运行数据库与持久化测试**

Run:

```powershell
pytest tests/test_intelligent_diagnosis_schema.py tests/test_agent_session_persistence.py tests/test_agent_coordinator.py -q
```

Expected: PASS。

### Task 8: 文档、禁止词扫描和聚合回归

**Files:**
- Modify: `docs/specs/15-intelligent-diagnosis-agent-platform.md`
- Modify: `docs/plans/11-intelligent-diagnosis-platform-roadmap.md`
- Modify: active `docs/superpowers/specs/` and `docs/superpowers/plans/` documents, excluding this terminology-refactor plan
- Modify: `docs/references/database-schema.md`
- Modify: `tests/test_docs_architecture_contract.py`

- [ ] **Step 1: 更新活动文档术语**

统一为：

```text
Diagnosis Role Framework
DiagnosisRoleDefinition
DiagnosisRoleRegistry
AgentCoordinator
AgentDelegationTask
DiagnosisRoleResult
role_key
agent_delegation_tasks
诊断角色
角色委派任务
诊断协作组
```

归档文档可以保留历史名称，但必须在文档头标明“历史实现术语，非当前权威”。

- [ ] **Step 2: 运行禁止词扫描**

扫描范围只包含不承载旧标识符白名单的实施代码目录和权威文档；明确排除本计划（它承载禁词清单和待删除对象）、`tests/test_diagnosis_role_terminology.py`（它承载禁词断言）、待删除测试来源、archive 文档，以及包含“待删除对象 / 迁移来源”映射表的规格文件。对这些排除项单独人工确认其旧标识符只处于允许上下文。

Run:

```powershell
$forbidden = "ExpertDefinition|ExpertTask|ExpertResult|ExpertRegistry|ExpertRouter|ExpertCoordinator|expert_key|agent_expert_tasks|AGENT_EXPERT_RUNTIME"
$scanScope = @(
  "backend", "services", "api", "config", "models",
  "docs/plans/11-intelligent-diagnosis-platform-roadmap.md",
  "docs/superpowers/plans/2026-07-24-cpu-high-real-diagnosis-closed-loop-implementation-plan.md"
)
$matches = & rg -n $forbidden @scanScope
if ($LASTEXITCODE -eq 0) {
  $matches
  throw "Forbidden terminology found outside excluded migration, deletion, or test contexts."
}
if ($LASTEXITCODE -gt 1) {
  throw "rg failed with exit code $LASTEXITCODE."
}
Write-Output "PASS: no forbidden terminology in scoped implementation paths."
```

Expected: PowerShell 反向断言通过；扫描范围内无匹配。

- [ ] **Step 3: 运行聚合测试**

Run:

```powershell
pytest tests/test_diagnosis_role_* tests/test_agent_* tests/test_agentscope_* tests/test_capability_registry.py tests/test_diagnosis_planner.py tests/test_evidence_collector.py tests/test_diagnosis_report_versions.py tests/test_docs_architecture_contract.py -q
```

Expected: PASS。

- [ ] **Step 4: 差异检查**

Run:

```powershell
git diff --check
git diff --cached --name-only
```

Expected: diff check 通过，cached 为空。
