# AI 助手与 Agent Harness 实施计划

> 当前权威设计见 `docs/specs/15-jvm-diagnosis-agent-platform.md`。本文只规划实现路径，不改变平台定位。

**目标**：把现有 AI 助手从“聊天 + Function Calling”升级为面向 Java 服务的 JVM 诊断 Agent 工作台。Agent 必须先按诊断本体分析问题、搞清楚问题本质，再通过受控 Harness 调用 Skill、MCP、CLI、Arthas 和 K8s 能力，最终产出证据驱动的诊断报告与候选记忆。

**核心原则**：

1. 服务优先：长期上下文以 `service_name + cluster_name + namespace` 组织，不以 Pod/connection 作为记忆主键。
2. 本体优先：先形成 `ProblemStatement → Symptom → Hypothesis → DiagnosisPlan`，再执行工具。
3. 能力挂载：Skill、MCP、CLI、Prompt、Memory 都挂到 Java Service Diagnosis Workspace。
4. Harness 可控：所有动作经过权限、参数、风险、审计、证据记录和超时控制。
5. 自进化受控：Agent 只能生成候选记忆和配置修订建议，不能直接覆盖稳定记忆。

---

## 1. 当前实现基线

| 现有模块 | 已有能力 | 主要不足 |
|---|---|---|
| `api/ai_chat.py` | AI 配置、OpenAI-compatible 调用、Function Calling、部分 Arthas/K8s 工具 | 直接聊天式调用工具，缺少本体分析、计划、证据链和服务记忆 |
| `api/agent.py` | `/api/agent/send_message`、SSE 流、会话缓存、异常上下文注入 | 会话仍围绕 `connection_id`，没有服务工作台和诊断计划 |
| `api/agent_framework.py` | 简单 Agent 注册和路由 | 偏关键词路由，不是专家团/工作台编排 |
| `services/agent_tool_gateway.py` | 工具白名单、权限检查、审计、Arthas/JVM/Profiler 工具 | 工具结果未统一转成 Evidence，本体对象不可追溯 |
| `services/skill_registry.py` | Skill 导入、校验、发布、版本 | Skill 元数据还不足以表达症状、本体输入输出、证据类型 |
| `services/workflow_engine.py` | Skill DSL 执行、运行状态、步骤日志 | 执行层存在，但缺少计划层和报告层 |
| `static/js/components/agent-chat.js` | 聊天气泡、流式响应、工具事件、异常卡片 | UI 没有“问题理解 → 假设 → 计划 → 证据 → 报告 → 记忆审核”工作台形态 |

---

## 2. 目标架构

```text
诊断中心 / 服务工作台 UI
  ↓
Agent Session API
  ↓
Agent Harness
  ├── ProblemAnalyzer
  ├── ContextAssembler
  ├── OntologyClassifier
  ├── CapabilityRegistry
  ├── DiagnosisPlanner
  ├── SafetyGate
  ├── ExecutionHarness
  ├── EvidenceRecorder
  ├── ReportWriter
  └── MemoryCandidateExtractor
  ↓
Agent Tool Gateway
  ├── Skill / Workflow Engine
  ├── MCP Tools
  ├── CLI Adapters
  ├── Arthas Executor
  └── K8s / Pod Context
  ↓
task_logs / step_logs / data/memory
```

---

## 3. 数据与文件模型

P0 以文件保存长期上下文，数据库保存运行事实。

| 对象 | P0 存储 | 说明 |
|---|---|---|
| 服务画像 | `data/memory/services/{cluster}/{namespace}/{service}/PROFILE.yaml` | 服务级上下文权威 |
| 稳定记忆 | `MEMORY.md` | 用户确认后的服务记忆 |
| 候选记忆 | `CANDIDATES.md` | Agent 自动生成，默认不进入推荐 |
| Playbook | `PLAYBOOKS.md` | 服务验证过的诊断路径 |
| 诊断证据 | `task_logs`、`step_logs`、`evidence/{run_id}.json` | 运行事实与证据索引 |
| 通用案例 | `diagnosis_cases` | 跨服务通用案例，不直接替代服务记忆 |
| 工作台清单 | `WORKSPACE.yaml` | 服务绑定的 Agent、Skill、MCP、CLI、风险策略 |

P0 不新增 `service_memory_items`。如果后续需要搜索和统计，再增加 `memory_file_index` 这类可重建索引表。

---

## 4. API 实施计划

### 4.1 Agent Session API

| API | 用途 |
|---|---|
| `POST /api/agent/sessions` | 创建服务诊断会话，输入 `service_name`、`cluster_name`、`namespace`、`problem` |
| `POST /api/agent/sessions/{session_id}/analyze` | 只做问题理解和本体分析，不执行工具 |
| `POST /api/agent/sessions/{session_id}/plan` | 生成 `DiagnosisPlan` 和风险确认点 |
| `POST /api/agent/sessions/{session_id}/confirm-action` | 用户确认中高风险动作 |
| `POST /api/agent/sessions/{session_id}/execute` | 执行低风险或已确认动作 |
| `GET /api/agent/sessions/{session_id}/events` | SSE 输出 analysis、plan、tool_start、evidence、report、memory_candidate |
| `GET /api/agent/sessions/{session_id}/report` | 获取结构化诊断报告 |

### 4.2 Service Workspace API

| API | 用途 |
|---|---|
| `GET /api/services/{service_name}/workspace` | 获取服务工作台清单、能力状态和记忆摘要 |
| `PUT /api/services/{service_name}/workspace` | 更新挂载 Skill、MCP、CLI、Prompt 策略 |
| `POST /api/services/{service_name}/resolve-connection` | 基于服务画像解析当前 Ready Pod 并建立或复用连接 |
| `GET /api/services/{service_name}/memory/files` | 读取 `PROFILE.yaml`、`MEMORY.md`、`PLAYBOOKS.md` 等文件摘要 |
| `POST /api/services/{service_name}/memory/candidates/confirm` | 确认候选记忆并合并到 `MEMORY.md` |

### 4.3 兼容策略

- 保留 `/api/agent/send_message`，但内部逐步转发到新 Session API。
- 保留现有 `connection_id` 参数作为加速线索，不再作为长期上下文主键。
- 现有 Function Calling 工具保留，但只能由 `DiagnosisPlan` 驱动执行。

---

## 5. 前端实施计划

### 5.1 诊断中心入口

把当前 AI 抽屉升级为服务诊断工作台：

1. 顶部显示当前服务、namespace、cluster、当前解析 Pod、Arthas 连接状态。
2. 输入框只让用户描述问题，不要求选择 Arthas / K8s / MCP 分组。
3. 首屏输出“问题理解、症状归类、初始假设、缺失上下文”。
4. 用户确认计划后进入执行时间线。

### 5.2 诊断时间线

事件类型统一为：

| 事件 | 展示方式 |
|---|---|
| `analysis` | 问题本质、症状、意图、服务上下文 |
| `hypothesis` | 假设卡片，显示置信度和所需证据 |
| `plan` | 步骤列表，标注 Skill/MCP/CLI/Arthas、风险等级 |
| `need_confirm` | 中高风险确认卡片 |
| `tool_start` | 工具执行开始 |
| `evidence` | 证据卡片，引用 run/step/case |
| `report` | 诊断报告 |
| `memory_candidate` | 候选记忆审核卡片 |

### 5.3 能力面板

服务工作台右侧显示：

- 已挂载 Skill。
- 可用 MCP Tool。
- CLI Adapter 状态。
- 服务记忆摘要。
- 历史案例命中。
- 当前连接健康状态。

---

## 6. 后端实施阶段

### Phase 0：契约与兼容层

执行计划：`docs/superpowers/plans/2026-07-09-agent-harness-phase0-contract-plan.md`

- 定义 Agent 诊断会话 envelope。
- 定义 SSE 事件枚举。
- 定义 Evidence 结构。
- 为 `/api/agent/send_message` 增加兼容适配层。

### Phase 1：服务上下文与工作台

- 实现 `ServiceWorkspaceService`，读取/写入 `WORKSPACE.yaml`。
- 实现 `ServiceProfileResolver`，从连接、Pod labels、workload 推断 `service_name`。
- 实现 `ContextAssembler`，加载服务画像、记忆、Playbook、案例、能力状态。

### Phase 2：本体分析与计划

- 实现 `ProblemAnalyzer`。
- 实现 `OntologyClassifier`。
- 实现 `DiagnosisPlanner`。
- 输出 `analysis`、`hypothesis`、`plan` SSE 事件。

### Phase 3：能力注册与安全执行

- 实现 `CapabilityRegistry`，统一 Skill、MCP、CLI、Arthas 能力视图。
- 扩展 Skill 元数据：`symptom_types`、`risk_level`、`evidence_schema`、`memory_policy`。
- 扩展 Tool Gateway，所有工具结果统一返回 Evidence。
- 实现 `SafetyGate`，中高风险动作必须确认。

### Phase 4：报告与记忆闭环

- 实现 `ReportWriter`。
- 实现 `MemoryCandidateExtractor`。
- 写入 `CANDIDATES.md`，提供确认/拒绝 API。
- 将证据索引写入 `data/memory/.../evidence/{run_id}.json`。

### Phase 5：前端工作台

- 将 `agent-chat.js` 升级为诊断时间线组件。
- 新增服务工作台状态栏和能力面板。
- 增加风险确认、证据查看、报告查看、记忆审核交互。

---

## 7. 测试计划

| 测试 | 验证点 |
|---|---|
| 单元测试：ProblemAnalyzer | 能从用户问题中抽取服务、症状、意图 |
| 单元测试：ContextAssembler | 能加载服务画像、记忆、Playbook、能力状态 |
| 单元测试：DiagnosisPlanner | 未分析前不产生工具执行动作；中高风险步骤标注确认 |
| 单元测试：SafetyGate | 权限不足、参数非法、高风险未确认时拒绝执行 |
| 单元测试：EvidenceRecorder | 工具结果能关联 run、step、hypothesis、action |
| API 测试：Agent Session | analyze → plan → execute → report 链路完整 |
| 前端测试：诊断时间线 | 能渲染 analysis、plan、evidence、report、memory_candidate |
| 回归测试：旧入口 | `/api/agent/send_message` 仍可使用，并返回兼容流事件 |

---

## 8. 验收标准

- [ ] 用户只描述问题，系统先输出问题理解、症状、本体对象和诊断假设。
- [ ] Agent 在生成诊断计划前不直接执行中高风险工具。
- [ ] Skill、MCP、CLI、Arthas 能力都通过服务工作台挂载和 Tool Gateway 执行。
- [ ] 诊断会话以 `service_name + cluster_name + namespace` 作为长期上下文主键。
- [ ] Pod 重启后，服务级 MCP/连接能重新解析当前 Ready Pod。
- [ ] 每个工具执行结果都形成 Evidence，并能追溯到 hypothesis/action/step。
- [ ] 报告必须引用证据，包含根因、置信度、建议和下一步动作。
- [ ] 记忆只能先进入 `CANDIDATES.md`，用户确认后才能合并到 `MEMORY.md`。
- [ ] 前端不再要求用户手动选择 Arthas / K8s / MCP 分组。
- [ ] 旧 AI 助手入口仍兼容，不阻断现有使用。

---

## 9. 不做事项

- P0 不做泛 Agent 市场。
- P0 不允许任意 CLI/shell 执行。
- P0 不新增复杂记忆表 `service_memory_items`。
- P0 不让 Agent 自动覆盖稳定记忆、Prompt 或服务画像。
- P0 不把专家团暴露成多个聊天入口；专家角色只作为 Harness 内部编排策略。
