# AgentScope 2.x 与 Python 3.11 对齐实施计划

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 将平台 Python 最低版本升级到 3.11，精确锁定并核验 AgentScope 2.0.4.post1，按 2.x 的 `Agent + Toolkit + SkillLoader + Workspace + AgentState` 模型修正 Skill、MCP、诊断角色与多 Agent 设计。

**Architecture:** AgentScope 2.x 是管理员安装、版本锁定的可选推理与诊断协作组运行时；现有 `DiagnosisRoleRuntimeAdapter` 仍是平台边界。AgentScope 可消费清洗后的上下文、Skill 指令资产和声明式 capability proposal，但真实执行继续唯一经过 `CapabilityRegistry -> SafetyGate -> ActionExecutor -> Task Center -> task_logs.id（对外 run_id） -> Evidence`。AgentScope 2.x 自带 `SkillViewer`、`LocalSkillLoader`、`MCPClient`、`LocalWorkspace` 与 App team 能力，但 P0 不直接把 live MCP、任意文件系统、凭据、数据库或执行器交给框架。

**Tech Stack:** Python 3.11+、AgentScope 2.0.4.post1、Flask、pytest、Markdown 架构契约测试、标准库 `importlib`/`inspect`/`json`。

## Global Constraints

- 平台最低 Python 版本升级为 3.11；`deploy.sh`、Docker、开发说明与部署文档必须一致。
- AgentScope 精确锁定为 `agentscope==2.0.4.post1`，不得使用范围版本或回退到 1.x。
- `requirements.txt` 继续承载基础平台依赖；AgentScope 放入独立 `requirements-agentscope.txt`，保持可选安装与 fail-closed 行为。
- 2.x 构建模型使用 `Agent + ChatModelBase + Toolkit + AgentState + ContextConfig + ReActConfig`，不得继续把 `ReActAgent`、`InMemoryMemory`、`MsgHub` 写成当前 P0 API。
- 标准 Skill 是完整目录资产：`SKILL.md` frontmatter + Markdown 正文 + `references/` + `scripts/` + resources。
- 2.x `Toolkit` 可接收 `skills_or_loaders` 与 `mcps`，并内建 `SkillViewer`；生产集成仍不得把平台 live MCP client 或任意文件读取直接交给 AgentScope。
- 2.x `LocalWorkspace`、`LocalSkillLoader` 与 App team 能力先作为受控适配参考；产品 Session/Event、Task Center、Evidence 与 `data/memory` 权威不迁移。
- `agentscope-ai/skills` 是面向编码助手的知识包仓库，其 `agentscope-skill` 示例主要反映 1.x API，不能作为 2.x 运行时签名依据。
- 涉及框架大版本、Python 最低版本、同进程/隔离部署、数据库权威或兼容策略等方向性决策，Codex 必须先询问用户，不能自主定案。
- 本计划不创建提交、不推送远程，不清理或覆盖现有未提交修改。

---

### Task 1: 升级 Python 3.11 基线并记录方向决策门禁

**Files:**
- Modify: `deploy.sh`
- Modify: `Dockerfile`
- Modify: `AGENTS.md`
- Modify: `CLAUDE.md`
- Modify: `CODEBUDDY.md`
- Modify: `docs/references/deployment-guide.md`
- Modify: `docs/plans/05-milestones.md`
- Modify: `docs/superpowers/plans/2026-07-18-intelligent-diagnosis-platform-and-docs-consolidation-plan.md`
- Create: `tests/test_python_runtime_baseline.py`

**Interfaces:**
- Consumes: 用户确认的 Python 3.11+ 升级决策。
- Produces: 运行、部署与开发说明一致的 Python 3.11 最低版本。

- [x] **Step 1: 写入失败的基线测试**

创建 `tests/test_python_runtime_baseline.py`，断言：

```python
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


def read(path: str) -> str:
    return (ROOT / path).read_text(encoding="utf-8")


def test_python_311_is_the_active_runtime_floor():
    assert "sys.version_info >= (3,11)" in read("deploy.sh")
    assert "需要 >= 3.11" in read("deploy.sh")
    assert read("Dockerfile").startswith("FROM python:3.11")
    for path in (
        "AGENTS.md",
        "CLAUDE.md",
        "CODEBUDDY.md",
        "docs/references/deployment-guide.md",
        "docs/plans/05-milestones.md",
    ):
        assert "Python 3.11+" in read(path)


def test_directional_architecture_choices_require_user_confirmation():
    for path in ("AGENTS.md", "CLAUDE.md", "CODEBUDDY.md"):
        content = read(path)
        assert "方向性架构决策" in content
        assert "必须先询问用户" in content
```

- [x] **Step 2: 运行测试确认失败**

Run: `pytest tests/test_python_runtime_baseline.py -q`

Expected: FAIL，现有 `deploy.sh` 与文档仍是 Python 3.10。

- [x] **Step 3: 修改真实运行与部署入口**

- `deploy.sh` 将未安装提示、版本比较和错误文案全部改为 Python 3.11。
- `Dockerfile` 保持 `FROM python:3.11`，增加可选 AgentScope 构建参数：

```dockerfile
ARG INSTALL_AGENTSCOPE=false
COPY requirements.txt requirements-agentscope.txt ./
RUN pip install --no-cache-dir -r requirements.txt && \
    if [ "$INSTALL_AGENTSCOPE" = "true" ]; then \
      pip install --no-cache-dir -r requirements-agentscope.txt; \
    fi
```

- [x] **Step 4: 同步开发说明与决策门禁**

`AGENTS.md`、`CLAUDE.md`、`CODEBUDDY.md` 的依赖基线改为 Python 3.11+，并新增：

```text
## 方向性架构决策门禁

涉及框架大版本、Python 最低版本、同进程/隔离部署、数据库权威、兼容与迁移策略时，Codex 必须先询问用户并获得确认，再写入设计或实施。
```

- [x] **Step 5: 运行基线测试**

Run: `pytest tests/test_python_runtime_baseline.py -q`

Expected: PASS。

---

### Task 2: 将权威文档迁移到 AgentScope 2.x 模型

**Files:**
- Modify: `docs/specs/15-intelligent-diagnosis-agent-platform.md`
- Modify: `docs/specs/12-skill-registry-workflow-engine-gateway.md`
- Modify: `docs/plans/11-intelligent-diagnosis-platform-roadmap.md`
- Modify: `docs/DOCS_COMPRESSION.md`
- Modify: `docs/README.md`
- Modify: `tests/test_docs_architecture_contract.py`

**Interfaces:**
- Consumes: AgentScope 2.0.4.post1 wheel 源码与 metadata。
- Produces: 2.x Skill、MCP、状态、Workspace 和多 Agent 的当前产品映射。

- [x] **Step 1: 更新失败的文档契约测试**

文档测试必须逐份断言当前权威文档包含：

```text
agentscope==2.0.4.post1
Python 3.11
agentscope.agent.Agent
ContextConfig
ReActConfig
AgentState
Toolkit(skills_or_loaders=..., mcps=...)
agentscope.skill.LocalSkillLoader
agentscope.tool._builtin.SkillViewer
agentscope.workspace.LocalWorkspace
AgentCreate
TeamSay
```

并断言当前 P0 章节不再出现：

```text
agentscope==1.0.21
ReActAgent + ChatModel
InMemoryMemory
MsgHub
```

- [x] **Step 2: 修正 2.x 构建模型**

权威文档统一采用：

```text
Agent
  + Model Gateway-backed ChatModelBase
  + Toolkit
  + AgentState
  + ContextConfig
  + ReActConfig
  + bounded platform adapter
```

`FormatterBase` 仍由模型适配需要决定，但不再把独立 Formatter 参数写入 `Agent.__init__`。

- [x] **Step 3: 修正 Skill、MCP 与 Workspace 语义**

- `Toolkit(skills_or_loaders=[LocalSkillLoader(...)], mcps=[...])` 可聚合 Skill 与 MCP。
- `SkillViewer` 是 Toolkit 内建工具；Skill 不是工具，Agent 必须先读取完整指令，再按指令提出 capability proposal。
- `LocalWorkspace` 可以持久化 `.mcp`、`skills/`、`sessions/`，但本项目只借鉴其目录和恢复机制；不得替代稳定 `DiagnosisScope`、平台 MCP resolver、Session/Event 或 `data/memory`。
- 外部 Skill 的 `scripts/` 不能因 SkillViewer 可见就自动获得执行权。

- [x] **Step 4: 修正多 Agent 路线**

- P0：现有 `AgentCoordinator` 保持确定性协调，只使用单个 2.x `Agent` 运行诊断角色分析。
- P1：评估 `SubAgentTemplate + TeamCreate + AgentCreate + TeamSay`，限制诊断角色模板、并发、轮次、工具组、权限和消息持久化。
- 删除当前路线中的 1.x `worker-as-tool/MsgHub` 作为目标 API；可保留为历史对比，但不能写成 2.x 实施方案。

- [x] **Step 5: 运行文档测试**

Run: `pytest tests/test_docs_architecture_contract.py tests/test_python_runtime_baseline.py -q`

Expected: PASS。

---

### Task 3: 锁定并真实核验 AgentScope 2.0.4.post1

**Files:**
- Create: `requirements-agentscope.txt`
- Create: `tools/verify_agentscope_contract.py`
- Create: `tests/test_agentscope_runtime_contract.py`
- Create: `docs/references/agentscope-2.0.4.post1-runtime-contract.md`
- Modify: `docs/README.md`
- Modify: `docs/plans/11-intelligent-diagnosis-platform-roadmap.md`

**Interfaces:**
- Consumes: Python 3.11+ 环境和 AgentScope 2.0.4.post1 公共 API。
- Produces: 可重复安装入口、机器可读契约报告和真实依赖验证证据。

- [x] **Step 1: 创建精确可选依赖**

`requirements-agentscope.txt`：

```text
# Optional AgentScope 2.x analysis runtime. Requires Python 3.11+.
agentscope==2.0.4.post1
```

- [x] **Step 2: 创建 2.x 契约校验器**

`tools/verify_agentscope_contract.py` 固定：

```python
EXPECTED_VERSION = "2.0.4.post1"

REQUIRED_SYMBOLS = {
    "agentscope.agent": ("Agent", "ContextConfig", "ModelConfig", "ReActConfig"),
    "agentscope.model": ("ChatModelBase",),
    "agentscope.formatter": ("FormatterBase",),
    "agentscope.state": ("AgentState", "TaskContext"),
    "agentscope.tool": ("Toolkit", "ToolResponse", "ToolBase"),
    "agentscope.skill": ("Skill", "SkillLoaderBase", "LocalSkillLoader"),
    "agentscope.mcp": ("MCPClient", "StdioMCPConfig", "HttpMCPConfig"),
    "agentscope.workspace": ("WorkspaceBase", "LocalWorkspace"),
    "agentscope.event": (
        "AgentEvent", "RequireUserConfirmEvent", "RequireExternalExecutionEvent",
        "ExternalExecutionResultEvent",
    ),
}

REQUIRED_PARAMETERS = {
    "agentscope.agent.Agent.__init__": {
        "name", "system_prompt", "model", "toolkit", "middlewares", "state",
        "offloader", "model_config", "context_config", "react_config",
    },
    "agentscope.tool.Toolkit.__init__": {
        "tools", "skills_or_loaders", "mcps", "tool_groups",
        "skill_instruction_template",
    },
    "agentscope.skill.LocalSkillLoader.__init__": {"directory", "scan_subdir"},
    "agentscope.tool.Toolkit.get_skill_instructions": {"activated_groups"},
    "agentscope.tool.Toolkit.call_tool": {"tool_call", "state"},
    "agentscope.workspace.LocalWorkspace.__init__": {
        "workdir", "workspace_id", "default_mcps", "skill_paths", "instructions",
    },
}
```

校验器还必须确认：

- `sys.version_info >= (3, 11)`；
- `Toolkit` 实例具有 `builtin_skill_viewer`；
- 1.x 符号 `agentscope.agent.ReActAgent`、`agentscope.memory.InMemoryMemory`、`agentscope.pipeline.MsgHub` 不作为当前契约依赖。

- [x] **Step 3: 创建测试**

测试覆盖：精确 pin、不进入基础 `requirements.txt`、缺失依赖可跳过、真实依赖存在时版本和签名全部兼容、Python 低于 3.11 时 fail closed。

- [x] **Step 4: 安装到隔离运行目录并验证**

Run:

```powershell
$target = 'E:\tmp\k8s-arthas-tool\.superpowers\runtime\agentscope-2.0.4.post1'
python -m pip install --upgrade --target $target -r requirements-agentscope.txt
$env:PYTHONPATH = "$target;E:\tmp\k8s-arthas-tool\.superpowers\runtime\pytest"
python tools/verify_agentscope_contract.py
python -m pytest tests/test_agentscope_runtime_contract.py tests/test_expert_runtime_adapter.py tests/test_expert_coordinator.py -q
```

Expected: JSON 返回 `status=compatible`、`version=2.0.4.post1`，测试 PASS。

- [x] **Step 5: 写入真实契约证据**

`docs/references/agentscope-2.0.4.post1-runtime-contract.md` 记录：

- `Requires-Python >=3.11`；
- wheel SHA-256：`ec4fe650e0e666687bf44343cead524ac8a1b1d871061bb3bf06d148f463ecf8`；
- 已核验公开符号、方法签名和 SkillViewer 行为；
- `agentscope-ai/skills/agentscope-skill` 的 1.x 示例与 2.x API 差异；
- MCP、Workspace、SkillViewer 与 App team 能力只能经平台适配，不替代安全内核。

- [x] **Step 6: 更新路线图验收状态**

只标记以下完成：Python 3.11 基线、2.0.4.post1 pin、公开 API 契约验证。不得把真实 Model Gateway ChatModel adapter、`AgentScopeAgentFactory`、完整 Skill 目录导入或 P1 team runtime 写成完成。

---

## Completion Audit

- [x] 平台运行、Docker、开发说明和部署文档统一要求 Python 3.11+。
- [x] `deploy.sh` 会拒绝 Python 3.10。
- [x] AgentScope 精确锁定为 `2.0.4.post1`，基础环境仍可不安装。
- [x] 权威文档不再把 1.x `ReActAgent/InMemoryMemory/MsgHub` 当作当前方案。
- [x] SkillViewer、LocalSkillLoader、MCPClient、LocalWorkspace 与 App team 能力的边界准确。
- [x] 真实 2.0.4.post1 已在隔离目录安装并通过契约校验。
- [x] 所有真实动作仍唯一经过 Task Center 与 Evidence 链。
- [x] “方向性架构决策必须先询问用户”已写入项目 Agent 指令。
- [x] 未提交、未推送、未清理用户工作区。
