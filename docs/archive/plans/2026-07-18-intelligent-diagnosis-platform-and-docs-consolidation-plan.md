# 全链路智能诊断平台架构收敛与文档治理 Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use `superpowers:subagent-driven-development`（推荐）或 `superpowers:executing-plans` 按任务执行；所有任务使用复选框跟踪。未经用户明确要求不得执行 `git commit`。

**Goal:** 把现有多套 AI/Agent 通路收敛为面向 Kubernetes 全链路诊断的 Diagnosis Agent Harness、Diagnosis Role Framework 与 Model Gateway，并同步完成数据模型、统一 UI 和文档去重。

**Architecture:** `/api/agent/*` 和 `services/agent_harness/` 承载产品诊断主链；`backend/agent/` 只承载内部诊断角色运行时；`services/model_gateway/` 只承载模型 Provider 与推理。Skill、MCP、工具包和脚本统一经 Capability Registry、SafetyGate 和任务中心执行，正式结果以 `task_logs.id`（对外 `run_id`）为 Evidence 锚点。

**Tech Stack:** Python 3.11+、Flask、SQLite、原生 JavaScript、CSS、pytest、kubectl、Arthas、OpenAI-Compatible API、Ollama、YAML/Markdown 配置。

**日期**：2026-07-18  
**状态**：最终审计完成，未提交（`DONE_WITH_CONCERNS`）  
**实施前提**：本计划先完成架构、数据和文档决策；用户确认后再分阶段改代码、改表和删除文档。  
**目标权威规格**：`docs/specs/15-intelligent-diagnosis-agent-platform.md`

---

## Global Constraints

- 系统定位必须覆盖 JVM、日志、K8s、容器、Node、系统资源、应用性能和巡检分析；Arthas/JVM 是差异化核心而不是唯一范围。
- 不建立第四套 Agent 会话、工具注册或报告体系。
- Model Gateway 不得执行 Arthas、kubectl、shell、Skill 或 MCP Tool。
- Diagnosis Role Framework 不得直接访问数据库、Pod、Arthas 或 MCP Server。
- 所有正式执行必须经过权限、Scope、参数、风险和预检，并产生 `task_logs.id`，对外使用同一值作为 `run_id`。
- 中高风险动作必须显式确认；禁止任意 shell 和未注册工具。
- 长期服务知识仍以 `data/memory/` 文件为权威；Agent 只能自动写候选记忆。
- 当前为新开发系统，不编写历史数据迁移；直接实现最终 Schema，并删除旧读写路径。
- 不覆盖工作区现有未提交修改；每个任务开始和结束都检查目标文件 Git diff。
- 不推送远程；未经用户明确要求不执行 Git commit。
- 删除文档或代码前必须完成内容迁移、引用检查和删除证明。

---

## 1. Summary

将系统从“JVM 诊断 Agent”提升为：

> 面向 Kubernetes 运行环境的全链路智能诊断与运维分析平台，以 Java/JVM 与 Arthas 深度诊断为差异化核心，整合系统资源、K8s、日志、应用性能、巡检任务、Skill、MCP、工具执行和诊断角色 Agent，完成从问题描述、证据采集、关联分析到诊断报告、案例与知识沉淀的闭环。

代码架构收敛为三层：

```text
Diagnosis Agent Harness
  → Diagnosis Role Framework
  → Model Gateway
  → Model Provider

Diagnosis Agent Harness
  → Capability Registry / SafetyGate
  → Task Center / Tool Gateway / MCP Gateway
  → task_logs.id（对外 run_id）
  → Evidence / Diagnosis Report / Knowledge Candidate
```

核心决策：

- `/api/agent/*` 是唯一产品级智能诊断主接口。
- `Agent Framework` 负责内部诊断角色定义、注册、路由和协作，不直接执行工具。
- 现有 `AI Chat` 重构为 `Model Gateway`，只负责模型配置、Provider 适配、推理和结构化输出。
- 旧 Agent SDK 适配层下沉为 Model Gateway Provider 兼容实现，不再维护独立会话和工具体系。
- Skill、MCP、Arthas、K8s、脚本和工具包统一通过 Capability Registry 暴露，通过 SafetyGate 和任务中心执行。
- 所有正式执行结果必须生成 `task_logs.id`，并以同一值作为 `run_id`；报告只引用 Evidence，不把模型文本当执行事实。
- 长期服务知识继续存放在 `data/memory/`；会话、事件、角色委派任务和报告版本使用轻量数据库表。
- 文档每个主题只保留一份权威规格；旧设计先合并、再归档、最后删除重复 active 副本。

---

## 2. 当前状态审计

### 2.1 代码通路

| 通路 | 当前实现 | 已有能力 | 主要问题 | 最终处理 |
|---|---|---|---|---|
| 旧 AI Chat | `api/ai_chat.py`、`static/js/ai-chat.js` | 模型配置、Provider 列表、Ollama、流式响应、Function Calling、聊天历史 | 模型可直接执行 Arthas/K8s 工具；以 `connection_id` 为中心；模型、会话、工具混在单文件 | 提取为 Model Gateway；删除直接工具职责；旧 API 仅保留兼容适配期 |
| 旧 Agent Framework（迁移来源） | `backend/agent/`、`api/agent_framework.py`、`static/js/components/agent-panel.js` | `AgentRegistry`、关键词路由、Arthas/K8s/Ops 诊断角色、简单 Tool 模型 | 诊断角色静态注册；启动时未注入真实连接；部分工具是占位实现；用户需手选诊断角色；风险控制不足 | 改造成内部 Diagnosis Role Framework；不再作为独立聊天入口 |
| Agent Harness | `services/agent_harness/`、`api/agent.py`、`static/js/components/agent-chat.js` | 服务级问题分析、类型化事件、内存会话、任务中心预检、`run_id` Evidence | 仍以 `ServiceKey` 为主，缺少 Node/Cluster/Incident；缺 ContextAssembler、Planner、AgentCoordinator、Report API；`send_message` 仍包装旧 AI Chat | 作为唯一诊断主链继续扩展 |
| 旧 Agent SDK | `services/agent_interface.py`、`services/agent_factory.py`、`services/agents/`、`services/session_manager.py` | CodeBuddy/Fallback Provider 适配、自动降级、旧会话抽象 | 未接入当前产品主链；文档仍把它描述为 Agent 核心；`agent_sessions` 代码存在但没有权威 Schema | 保留 Provider 适配价值，迁入 Model Gateway；删除独立会话和 Agent 工厂语义 |

### 2.2 已有可复用执行背板

- `services/task_execution_gateway.py` 已统一任务执行元数据。
- `services/agent_harness/task_center_bridge.py` 已支持 Agent 动作构建、预检、执行和 Evidence 转换。
- `/api/tasks/tool-options` 已能提供任务中心可执行来源。
- `task_logs` 已作为运行事实和产物索引的权威来源。
- `services/agent_tool_gateway.py` 已有部分权限、审计和工具白名单逻辑，可拆分复用到 Capability Registry 与 SafetyGate。
- Skill Registry、Workflow Engine、MCP Handler 和工具箱已有独立实现，不应重建第二套注册表。

### 2.3 当前前端重复入口

- `static/js/ai-chat.js` 调用 `/api/ai/chat`。
- `static/js/components/agent-panel.js` 调用 `/api/agent-fw/chat`。
- `static/js/components/agent-chat.js` 调用 `/api/agent/send_message` 和 Agent Session API。
- `static/js/components/page-shell.js` 当前加载旧 `agent-panel.js` 抽屉。
- 诊断中心内另有 Phase 0.5 Agent 工作台预览。

最终只保留 `agent-chat.js` 对应的统一智能诊断工作台；其余入口在兼容期转发，完成验收后删除。

### 2.4 文档现状

- `docs/` 当前有 113 个 Markdown 文件，其中 `docs/archive/` 51 个、active 62 个。
- `docs/README.md` 和 `docs/DOCS_COMPRESSION.md` 已完成一轮整理，但仍把“JVM 诊断 Agent”作为最高定位，与本计划的新全链路定位冲突。
- `03-diagnosis-center.md`、`11-agent-integration-architecture.md`、`12-skill-registry-workflow-engine-gateway.md`、`15-jvm-diagnosis-agent-platform.md` 大量重复描述 Agent、Skill、Gateway、RCA 和前端。
- active 与 archive 之间已发现 8 组 SHA256 完全相同文件，可在引用检查通过后安全删除 active 副本。
- `docs/archive/plans/、docs/archive/specs/、docs/archive/demos/`、`docs/archive/review/`、旧 phase references 和旧模块 plans 仍会干扰当前实现决策。

---

## 3. 目标架构

### 3.1 Diagnosis Agent Harness

目录：`services/agent_harness/`

新增或收敛组件：

| 组件 | 职责 | 不负责 |
|---|---|---|
| `ScopeResolver` | 解析 service/workload/pod/node/cluster/incident 稳定范围和运行时目标 | 执行 kubectl 或 Arthas |
| `ProblemAnalyzer` | 识别症状、意图、影响面和缺失上下文 | 直接选择自由命令 |
| `ContextAssembler` | 汇总范围、连接、指标、日志源、Skill、MCP、历史 Evidence 和记忆 | 长期保存模型输出 |
| `CapabilityRegistry` | 从现有注册表生成当前范围可用能力视图 | 维护第二套 Skill/MCP 数据 |
| `AgentCoordinator` | 路由一个或多个内部诊断角色，维护角色委派任务顺序和合议结果 | 直接执行工具 |
| `DiagnosisPlanner` | 生成假设、计划步骤、风险和 Evidence 预期 | 绕过 SafetyGate |
| `SafetyGate` | 权限、目标、参数、风险、超时、分发状态和确认校验 | 执行任务 |
| `ActionExecutor` | 调用任务中心、Tool Gateway 或受控 MCP Gateway | 拼接任意 shell |
| `EvidenceCollector` | 把 run、日志、指标、事件和产物归一为 Evidence | 把 AI 文本伪装为事实 |
| `CorrelationAnalyzer` | 关联 JVM、日志、K8s、系统和时间范围证据 | 无证据输出高置信结论 |
| `ReportWriter` | 创建报告版本、状态和导出物 | 修改正式记忆 |
| `CasePromoter` | 把已确认报告提升为诊断案例 | 自动发布案例 |
| `MemoryCandidateExtractor` | 生成候选记忆并写入 `CANDIDATES.md` | 直接覆盖 `MEMORY.md` |

### 3.2 Diagnosis Role Framework

目录：`backend/agent/`

目标类型：

- `DiagnosisRoleDefinition`
- `DiagnosisRoleRegistry`
- `DiagnosisRoleRouter`
- `DiagnosisRoleRuntime`
- `AgentDelegationTask`
- `DiagnosisRoleResult`
- `RoleCollaborationEvent`

运行时只由可信服务端配置 `AGENT_ROLE_RUNTIME=builtin|agentscope` 选择；默认 `builtin`。`AgentCoordinator` 通过 `DiagnosisRoleRuntimeAdapter` 调用单个诊断角色，`AgentDelegationTask.id` 是角色委派任务的权威标识。

诊断角色配置放在：

```text
config/agents/
  platform/
    BOOT.md
    TOOLS.md
    SAFETY.md
    EVIDENCE.md
  diagnosis/
    IDENTITY.md
    SOUL.md
    BOOTSTRAP.md
    roles/
      diagnosis-orchestrator.yaml
      jvm-diagnosis.yaml
      cpu-performance.yaml
      memory-oom.yaml
      gc.yaml
      thread-concurrency.yaml
      application-performance.yaml
      log-analysis.yaml
      k8s-workload.yaml
      system-resource.yaml
      inspection.yaml
      report-correlation.yaml
      knowledge-memory.yaml
```

诊断角色只能声明 `skill_refs`、`mcp_tool_refs` 和 `tool_refs`；运行时必须由 Capability Registry 重新过滤权限和可用状态。

诊断角色路由顺序固定为：

1. `supported_scope_types` 硬过滤。
2. `symptom_types` 和 `scene` 确定性匹配。
3. 服务画像、可用能力和风险策略重排。
4. 无法确定时才调用 Model Gateway 分类。
5. 总控诊断角色生成最终计划，专项诊断角色不能直接触发执行。

### 3.3 Model Gateway

目标目录：

```text
services/model_gateway/
  __init__.py
  contracts.py
  gateway.py
  model_client.py
  provider_registry.py
  config_repository.py
  streaming.py
  structured_output.py
  usage_tracker.py
  providers/
    openai_compatible.py
    ollama.py
    codebuddy.py
```

职责：

- OpenAI Compatible、Ollama、CodeBuddy 等 Provider 适配。
- 模型配置、默认模型选择和可用性测试。
- 同步、异步和流式推理。
- JSON Schema 结构化输出。
- 超时、重试、错误归一和使用量统计。

明确禁止：

- 注册 Arthas、kubectl、shell 或 MCP 工具。
- 保存产品级会话。
- 选择诊断角色。
- 执行 DiagnosisPlan。
- 创建正式 Evidence 或正式报告。

`api/ai_chat.py` 中可复用的 Provider、配置和流式代码迁入本层；直接工具执行代码迁入受控能力层或删除。

---

## 4. 核心公共契约

### 4.1 `DiagnosisScope`

```json
{
  "scope_type": "service",
  "cluster_name": "prod-k8s",
  "namespace": "order",
  "service_name": "order-service",
  "workload_kind": "Deployment",
  "workload_name": "order-service",
  "node_name": "",
  "incident_id": "",
  "time_range": {
    "start": "2026-07-18T09:00:00+08:00",
    "end": "2026-07-18T10:00:00+08:00"
  },
  "runtime_target": {
    "pod_name": "order-service-xxx",
    "pod_uid": "...",
    "container": "app",
    "connection_id": "...",
    "java_pid": "1"
  }
}
```

规则：

- `scope_type` 只允许 `service/workload/pod/node/cluster/incident`。
- service 优先使用 `cluster_name + namespace + service_name` 作为稳定键。
- `runtime_target` 每次执行前重新解析并写入运行快照，不能作为长期身份。
- Node、Cluster 和 Incident 诊断允许没有 `service_name`。
- 时间范围不是身份字段，但日志、指标和事件 Evidence 必须携带。

### 4.2 `DiagnosisRoleDefinition`

必需字段：

- `role_key`
- `name`
- `domain`
- `version`
- `status`
- `supported_scope_types`
- `symptom_types`
- `routing_priority`
- `prompt_files`
- `skill_refs`
- `mcp_tool_refs`
- `tool_refs`
- `risk_policy`
- `input_schema`
- `output_schema`

`status` 只允许 `draft/published/disabled`；只有 `published` 诊断角色可被正式会话调用。

### 4.3 `CapabilityOption`

统一表达 Skill、MCP、诊断能力、工具包和脚本模板：

```json
{
  "capability_key": "diagnosis_capability:12",
  "source": "diagnosis_capability",
  "source_id": 12,
  "name": "CPU 热点线程诊断",
  "domains": ["jvm", "cpu"],
  "supported_scope_types": ["service", "pod"],
  "parameters_schema": {},
  "evidence_schema": ["jvm.dashboard", "thread.top"],
  "risk_level": "low",
  "requires_confirmation": false,
  "availability": "ready",
  "unavailable_reason": ""
}
```

来源只允许：

- `diagnosis_capability`
- `tool_package`
- `script_template`
- `mcp_tool`
- `platform_tool`

新 Agent 计划不得使用自由 `inline_script`；自然语言生成脚本必须先保存为草稿模板并通过风险审查。

### 4.4 `AgentEvent`

统一字段：

- `event_id`
- `session_id`
- `sequence_no`
- `round_index`
- `scene`
- `role_key`
- `event_type`
- `status`
- `hypothesis_id`
- `plan_step_id`
- `action_id`
- `run_id`
- `payload`
- `created_at`

事件类型固定为：

- `input`
- `scope_resolved`
- `analysis`
- `role_start`
- `role_result`
- `hypothesis`
- `plan`
- `need_action`
- `tool_start`
- `tool_progress`
- `evidence`
- `report_status`
- `report`
- `memory_candidate`
- `error`
- `done`

### 4.5 `Evidence`

```json
{
  "evidence_id": "ev-...",
  "evidence_type": "task_run",
  "scope_snapshot": {},
  "time_range": {},
  "run_id": "run-...",
  "step_id": "step-1",
  "hypothesis_id": "h1",
  "source_type": "diagnosis_capability",
  "source_id": "12",
  "summary": "热点线程持续占用 83% CPU",
  "artifact_refs": [],
  "log_path": "",
  "confidence": 100,
  "created_at": "..."
}
```

正式 Evidence 类型至少支持：

- `task_run`
- `arthas_output`
- `profiler_artifact`
- `jfr`
- `heapdump`
- `thread_dump`
- `application_log`
- `container_log`
- `kubernetes_event`
- `pod_snapshot`
- `node_snapshot`
- `metric_snapshot`
- `file_artifact`
- `diagnosis_case`
- `service_memory`

模型推断只能写入 Hypothesis 或 Report，不能创建 `confidence=100` 的事实 Evidence。

### 4.6 `DiagnosisReport`

报告状态固定为：

- `not_generated`
- `generating`
- `generated`
- `failed`

报告必须包含：

- DiagnosisScope 快照
- 问题和时间范围
- 参与诊断角色
- Evidence 引用
- 事实摘要
- 诊断假设及验证结果
- 根因判断与置信度
- 影响范围
- 临时处置建议
- 根因修复建议
- 验证步骤
- 未确认事项
- 模型和 Prompt 版本信息

重新生成报告必须创建新版本，不能覆盖旧版本。

---

## 5. 最终数据模型与字段清理

当前系统仍处于新开发阶段，不设计历史数据迁移 SQL；实现时直接按最终 Schema 创建测试数据库。但删除字段前必须先删除旧代码读写路径和兼容 API 依赖。

### 5.1 `model_configs`

替代 `ai_config`：

| 字段 | 说明 |
|---|---|
| `id` | 主键 |
| `user_id` | 所属用户 |
| `config_name` | 用户可识别名称 |
| `provider_key` | openai-compatible/ollama/codebuddy 等 |
| `base_url` | Provider 地址 |
| `model_name` | 模型名 |
| `api_key_ciphertext` | 加密或受保护的凭证内容 |
| `options_json` | temperature、timeout、max_tokens 等模型选项 |
| `is_default` | 当前用户默认配置 |
| `is_enabled` | 是否可用 |
| `created_at/updated_at` | 时间戳 |

约束：

- `UNIQUE(user_id, config_name)`。
- 每个用户最多一个 `is_default=1`。
- 不保留 `system_prompt`；Prompt 属于平台、诊断角色和工作区配置。

### 5.2 `agent_sessions`

| 字段 | 说明 |
|---|---|
| `id` | UUID 主键 |
| `user_id` | 所属用户 |
| `scene` | 智能诊断、日志分析、JVM、K8s、系统、巡检、报告 |
| `scope_type` | DiagnosisScope 类型 |
| `scope_json` | 稳定范围与当前解析快照 |
| `problem_text` | 原始问题 |
| `status` | active/waiting_action/running/completed/failed/cancelled |
| `current_stage` | analysis/plan/execution/report/memory |
| `latest_report_id` | 当前展示报告，可空 |
| `created_at/updated_at/closed_at` | 时间戳 |

不增加：

- `connection_id` 独立字段：连接属于 `scope_json.runtime_target` 快照。
- `capability_id`：一次会话可能调用多个能力。
- `messages_json`：事件单独进入 `agent_events`。
- `agent_type`：角色委派任务进入 `agent_delegation_tasks`。

### 5.3 `agent_events`

| 字段 | 说明 |
|---|---|
| `id` | UUID 主键 |
| `session_id` | 会话外键 |
| `sequence_no` | 会话内严格递增序号 |
| `round_index` | 对话轮次 |
| `event_type` | AgentEvent 类型 |
| `role_key` | 产生事件的诊断角色，可空 |
| `status` | pending/running/success/failed/waiting_action |
| `run_id` | 关联 task_logs，可空 |
| `hypothesis_id/plan_step_id/action_id` | 本体关联键 |
| `payload_json` | 事件结构化内容 |
| `created_at` | 时间戳 |

约束：`UNIQUE(session_id, sequence_no)`。

### 5.4 `agent_delegation_tasks`

| 字段 | 说明 |
|---|---|
| `id` | UUID 主键 |
| `session_id` | 会话外键 |
| `parent_task_id` | 诊断角色子任务关系，可空 |
| `role_key` | 诊断角色配置键 |
| `status` | pending/running/success/failed/cancelled |
| `input_json` | 诊断角色输入快照 |
| `output_json` | 诊断角色结构化输出 |
| `error_message` | 错误摘要 |
| `started_at/finished_at/created_at` | 时间戳 |

不保存 Skill、MCP 或模型配置副本；调用来源通过事件和运行快照追踪。

### 5.5 `diagnosis_reports`

| 字段 | 说明 |
|---|---|
| `id` | UUID 主键 |
| `session_id` | Agent 会话外键 |
| `version` | 会话内报告版本 |
| `status` | not_generated/generating/generated/failed |
| `report_json` | 结构化报告摘要 |
| `report_path` | 大文本 Markdown/PDF 路径 |
| `evidence_refs_json` | Evidence ID 与 run_id 引用 |
| `model_config_id` | 使用的模型配置，可空 |
| `prompt_revision` | Prompt 配置版本 |
| `error_message` | 生成失败原因 |
| `created_at/finished_at` | 时间戳 |

约束：`UNIQUE(session_id, version)`。

### 5.6 `mcp_tokens` 最终调整

删除 `connection_id`，改为：

- `scope_type`
- `scope_json`
- `allowed_tools_json`
- `expires_at`

服务级 MCP 每次调用前重新解析 Ready Pod 和连接；Pod 级临时 Token 使用 `scope_type='pod'`。

### 5.7 拟删除或弃用说明

| 对象 | 处理 | 理由与替代 |
|---|---|---|
| `ai_chat_history` | 删除 | 粗粒度 role/content 无法表达诊断角色、计划、Evidence 和报告；由 `agent_sessions + agent_events` 替代 |
| `ai_config` | 删除并由 `model_configs` 替代 | 名称和字段仍以聊天为中心；`system_prompt` 归属错误；不支持多配置和诊断角色模型选择 |
| `ai_config.system_prompt` | 删除 | Prompt 进入 `config/agents/`，模型配置不控制诊断角色行为 |
| `mcp_tokens.connection_id` | 删除 | Pod/连接会变化；使用 `scope_type + scope_json` 动态解析 |
| `task_logs.ai_analysis_result` | 删除 | AI 分析统一进入 `result_json.ai_analysis`，正式报告进入 `diagnosis_reports` |
| `services/session_manager.py` 的 `messages_json` 模型 | 弃用 | 会话事件归一到 `agent_events` |
| `service_memory_items` | 不创建 | 长期知识继续使用 `data/memory/` 文件 |
| `config_ai_expert/config_ai_tool/config_ai_skill` 类表 | 不创建 | 专家用配置文件；Skill、MCP 和工具复用现有权威注册表 |
| Expert 表中的 Skill/MCP 复制字段 | 不创建 | 专家只保存引用，运行时从 Capability Registry 获取发布态和权限态 |

---

## 6. API 收敛

### 6.1 产品主接口

| 方法 | 接口 | 用途 |
|---|---|---|
| POST | `/api/agent/sessions` | 创建会话并解析 DiagnosisScope |
| GET | `/api/agent/sessions` | 列出当前用户会话 |
| GET | `/api/agent/sessions/{id}` | 获取会话、当前状态和最新报告 |
| DELETE | `/api/agent/sessions/{id}` | 取消或删除会话 |
| POST | `/api/agent/sessions/{id}/analyze` | 重新分析问题和上下文 |
| POST | `/api/agent/sessions/{id}/plan` | 生成或刷新 DiagnosisPlan |
| POST | `/api/agent/sessions/{id}/execute` | 执行已确认计划动作 |
| POST | `/api/agent/sessions/{id}/actions/{action_id}/confirm` | 确认中高风险动作 |
| GET | `/api/agent/sessions/{id}/events` | SSE 事件流和断点续传 |
| POST | `/api/agent/sessions/{id}/report` | 首次生成报告 |
| POST | `/api/agent/sessions/{id}/report/regenerate` | 新建报告版本 |
| GET | `/api/agent/sessions/{id}/reports` | 报告版本列表 |
| GET | `/api/agent/sessions/{id}/reports/{report_id}` | 报告详情和 Evidence 引用 |
| POST | `/api/agent/sessions/{id}/promote-case` | 报告转案例草稿 |
| POST | `/api/agent/sessions/{id}/memory-candidates` | 写入候选记忆 |

### 6.2 Model Gateway 管理接口

| 方法 | 接口 | 用途 |
|---|---|---|
| GET | `/api/models/providers` | Provider 列表和能力 |
| GET/POST | `/api/models/configs` | 模型配置列表和创建 |
| PATCH/DELETE | `/api/models/configs/{id}` | 更新或删除配置 |
| POST | `/api/models/configs/{id}/test` | 连通性测试 |
| GET | `/api/models/configs/{id}/models` | Provider 模型发现 |

推理调用只作为内部 Python 接口提供，不新增公开 `/api/models/chat` 产品入口。

### 6.3 兼容接口处理

| 旧接口 | 兼容期处理 | 最终状态 |
|---|---|---|
| `/api/agent/send_message` | 创建或复用 Session，并把旧 SSE 事件映射到 AgentEvent | 删除或只保留 410 提示 |
| `/api/ai/chat` | 适配为临时 Session，不再允许直接工具调用 | 删除 |
| `/api/ai/config*` | 转发到 `/api/models/configs*` | 删除 |
| `/api/agent-fw/chat`、`/stream` | 只供内部测试；产品 UI 不再调用 | 删除公开路由 |
| `/api/ai/diagnose_performance/report` | 转发到 Session Report API | 删除独立报告实现 |

兼容接口必须增加弃用响应头和日志；新代码不得继续调用旧接口。

---

## 7. 前端产品收敛

### 7.1 唯一入口

统一命名为“智能诊断 Agent”，入口包括：

- 全局右上角常驻按钮。
- 当前页面上下文跟随的右侧抽屉。
- 诊断工作台完整页面。
- 任务运行详情中的“继续分析”。

用户选择诊断场景，不选择底层诊断角色：

- 智能诊断
- JVM 深度诊断
- 日志分析
- K8s 与容器分析
- 系统资源分析
- 应用性能分析
- 巡检分析
- 报告与复盘

### 7.2 工作台布局

- 顶部：DiagnosisScope、时间范围、目标解析状态、能力就绪状态。
- 左侧主区：对话和诊断时间线。
- 右侧结果面板：问题理解、诊断角色选择、假设、计划、Evidence、报告和记忆候选。
- 报告区域必须独立醒目，不在消息末尾追加大段 Markdown。
- 高风险动作使用明确确认卡片，不通过聊天文字确认。

### 7.3 文件处理

- `static/js/components/agent-chat.js` 升级为唯一 Agent UI 控制器。
- `static/js/components/page-shell.js` 改为渲染统一 Agent 工作台。
- `static/js/components/agent-panel.js` 完成兼容迁移后删除。
- `static/js/ai-chat.js` 中模型配置 UI 拆到模型管理组件；聊天 UI 删除。
- 诊断中心的 quick/scenario/history 保留为高级人工工作台；Agent 成为默认入口，不立即删除人工能力。

---

## 8. 文档权威体系与合并映射

### 8.1 最终 active 文档职责

| 文档 | 最终职责 |
|---|---|
| `docs/README.md` | 文档地图、权威关系、阅读顺序和状态规则 |
| `docs/specs/01-system-overview.md` | 全链路平台定位、用户、模块边界和总体架构 |
| `docs/specs/02-connection-center.md` | 连接池、服务/工作负载目标解析和运行时连接管理 |
| `docs/specs/03-diagnosis-center.md` | 人工诊断能力、场景执行、结果展示和历史入口 |
| `docs/specs/04-task-center.md` | 任务定义、执行、调度、运行日志和产物 |
| `docs/specs/05-toolbox.md` | 工具包来源、制品、分发和工具管理；删除重复 active 副本前先确定保留位置 |
| `docs/specs/06-data-model.md` | 最终 Schema、字段清理和表关系 |
| `docs/specs/07-api-design.md` | 对外 API 契约和兼容策略 |
| `docs/specs/08-frontend-design.md` | 整体导航、工作台和响应式交互原则 |
| `docs/specs/09-security-audit.md` | 用户权限、Scope 授权、SafetyGate、MCP 和审计 |
| `docs/specs/12-skill-registry-workflow-engine-gateway.md` | Skill 生命周期、DSL、Workflow 和能力网关 |
| `docs/specs/15-intelligent-diagnosis-agent-platform.md` | DiagnosisScope、Harness、诊断角色体系、Model Gateway、Evidence、报告、记忆和全链路闭环 |
| `docs/plans/11-intelligent-diagnosis-platform-roadmap.md` | 高层阶段路线，不重复实现细节 |
| `docs/archive/plans/2026-07-18-intelligent-diagnosis-platform-and-docs-consolidation-plan.md` | 本轮可执行实施计划 |

### 8.2 核心合并动作

| 当前文档 | 动作 | 内容归属 |
|---|---|---|
| `15-jvm-diagnosis-agent-platform.md` | 重命名并重写定位 | `15-intelligent-diagnosis-agent-platform.md` |
| `01-system-overview.md` | 更新 | 替换 JVM 单域定位、模块图、菜单和 AI 助手名称 |
| `03-diagnosis-center.md` | 压缩 | Skill DSL 移到 12；Agent/RCA/报告闭环移到 15；保留人工诊断能力与结果展示 |
| `11-agent-integration-architecture.md` | 合并后归档 | Provider/SDK 有效内容进入 15 的 Model Gateway；旧 Session/Agent Factory 口径废弃 |
| `12-skill-registry-workflow-engine-gateway.md` | 保留并聚焦 | 删除重复 Agent SDK 和产品 UI；保留 Skill、Workflow、Gateway |
| `11-agent-integration-plan.md` | 重命名并压缩 | 变成 `11-intelligent-diagnosis-platform-roadmap.md`，当前已修改内容不得丢失 |
| `12-skill-registry-plan.md` | 有效任务合并后归档 | 当前实施状态回写 12 号 spec 或主路线图 |
| `2026-07-09-agent-harness-phase0-contract-plan.md` | Phase 0 验收后归档 | 不再作为当前主计划 |
| `DOCS_COMPRESSION.md` | 更新 | 记录新权威文件、归档批次和删除证明 |

### 8.3 可安全删除的完全重复 active 副本

引用检查和 Git diff 通过后删除：

- `docs/specs/05-toolbox.md`，archive 已有完全相同副本；若 05 仍需 active，则反向保留 active、删除 archive 副本，禁止两份并存。
- `docs/specs/16b-tunnel-portforward-conflict-resolution.md`
- `docs/plans/13-maintainability-plan.md`
- `docs/archive/review/architecture-review.md`
- `docs/archive/review/review-sync-status.md`
- `docs/references/phase7-architecture.md`
- `docs/references/system_design.md`
- `docs/archive/plans/2026-06-19-connection-pool.md`

其中 `05-toolbox.md` 是当前模块规格，最终选择保留 active 版本并删除 archive 重复副本；其余优先保留 archive 版本、删除 active 副本。

### 8.4 需合并后归档的目录

- `docs/archive/plans/**、docs/archive/specs/**、docs/archive/demos/**`：当前有未提交修改的文件先抽取有效内容，再整体归档。
- `docs/archive/review/**`：评审结论写入权威 spec 后，仅保留 archive。
- `docs/references/03-diagnosis-center-agent-sdk.md`
- `docs/references/15-phase2-architecture-design.md`
- `docs/references/16-phase3-architecture-design.md`
- `docs/references/17-phase4-frontend-design.md`
- 旧模块实施计划 `01-10`、`12-14`：已完成内容回写 spec，未完成内容并入 roadmap，再归档。

### 8.5 文档删除证明

每个删除文件必须记录：

- 原路径。
- 内容主题。
- 合并目标。
- 独有内容迁移位置。
- 引用修复结果。
- 是否存在 archive 副本。
- 删除后 Markdown 链接检查结果。

---

## 9. 分阶段实施

### Phase 0：字符化测试与权威文档收敛

实施：

1. 为当前 `/api/ai/chat`、`/api/agent-fw/*`、`/api/agent/*` 和三个前端入口补字符化测试。
2. 重命名 15 号权威规格并更新平台定位。
3. 更新 `docs/README.md`、`DOCS_COMPRESSION.md` 和所有核心引用。
4. 在 `06-data-model.md` 写入最终 Agent/Model/Report 表设计和删除说明。
5. 暂不删除旧代码和文档。

验收：

- 权威文档不再使用“只能服务 JVM 诊断”的排他表述。
- JVM/Arthas 被明确描述为差异化核心，而不是唯一能力边界。
- 所有代码通路的当前行为有测试保护。

### Phase 1：Model Gateway 抽离

实施：

1. 建立 `services/model_gateway/`。
2. 抽取 Provider、模型配置、流式协议和结构化输出。
3. 将 CodeBuddy/Fallback 适配转为 Provider。
4. 新建 `/api/models/*` 管理接口。
5. `/api/ai/config*` 做兼容转发。
6. 禁止 Model Gateway 注册或执行工具。

验收：

- Agent Harness 和 Diagnosis Role Framework 通过同一 Model Gateway 调用模型。
- Model Gateway 单元测试证明传入 tools 会被拒绝或忽略。
- Provider 错误、超时和流式输出格式统一。

### Phase 2：DiagnosisScope 与持久化会话

实施：

1. 扩展 contracts，新增 DiagnosisScope。
2. 实现 ScopeResolver，覆盖 service/workload/pod/node/cluster/incident。
3. 创建 `model_configs`、`agent_sessions`、`agent_events`、`agent_delegation_tasks`、`diagnosis_reports` 最终表。
4. 用数据库 SessionStore 替换内存 Store；测试可使用内存适配器。
5. 删除 `services/session_manager.py` 的独立会话职责。

验收：

- 浏览器刷新后可恢复会话和事件。
- Pod 变化后 service/workload Scope 可重新解析。
- Node/Cluster 问题不要求 service_name。

### Phase 3：配置化 Diagnosis Role Framework

实施：

1. 将旧 `Agent`/`AgentRouter`（迁移来源）替换为 `DiagnosisRoleDefinition`/`DiagnosisRoleRouter`。
2. 实现 YAML 配置加载、Schema 校验、版本和发布状态。
3. 创建预制诊断角色配置。
4. 先确定性路由，模型只做歧义分类。
5. `api/agent-fw/*` 停止作为产品入口。

验收：

- JVM、日志、K8s、系统和巡检问题选择正确诊断角色。
- disabled/draft 诊断角色不会进入正式会话。
- 诊断角色不能直接调用底层 executor。

### Phase 4：Capability Registry 与 SafetyGate

实施：

1. 从 Skill Registry、diagnosis_capabilities、MCP、tool_packages、script_templates 生成统一 CapabilityOption。
2. 接入用户、集群、namespace、Scope、风险、参数和分发状态过滤。
3. Agent 计划只引用 `source + source_id`。
4. 中高风险统一返回 `need_action`。
5. MCP Token 升级为 Scope 绑定。

验收：

- 未发布 Skill、未授权 MCP、未分发工具不会被执行。
- 预检失败不创建假失败 run。
- 模型不能提交自由 shell 或自由 Arthas 命令。

### Phase 5：统一计划、执行、Evidence 和报告

实施：

1. 新增 plan、confirm、report、regenerate API。
2. 所有真实动作通过 TaskExecutionGateway 或受控 Gateway 创建 run。
3. EvidenceCollector 归一运行、日志、K8s、指标和产物。
4. ReportWriter 基于 Evidence 创建版本化报告。
5. 报告转案例和候选记忆。

验收：

- 报告支持四态和多版本。
- 每条结论可展开查看 Evidence。
- 重新生成不会覆盖旧版本。
- 无 Evidence 时报告只能标记为待验证或低置信度。

### Phase 6：统一前端工作台

实施：

1. PageShell 加载统一 Agent UI。
2. 合并旧 AI Chat 配置入口与 Agent Panel。
3. 增加 DiagnosisScope、场景、诊断协作组、计划、Evidence 和报告面板。
4. 快捷诊断和场景结果也使用同一右侧结果面板。
5. 运行详情支持继续诊断。

验收：

- 用户不再手选 Arthas/K8s/Ops Agent。
- 报告状态和重新生成操作清晰可见。
- 诊断中心高级人工入口仍可使用。

### Phase 7：兼容层和文档清理

实施：

1. 前端停止调用 `/api/ai/chat` 和 `/api/agent-fw/*`。
2. 删除旧 Chat 工具执行、旧 Agent Panel 和旧会话实现。
3. 更新所有 API 文档、Schema 和测试。
4. 执行文档合并、归档和重复 active 文件删除。
5. 生成最终删除清单和引用检查报告。

验收：

- 仓库中不存在第四套 Agent 会话或工具体系。
- active docs 每个主题只有一份权威文档。
- Markdown 本地链接无断链。
- Git diff 不包含未计划的文件删除。

---

## 10. 可执行任务清单

### Task 1：锁定现有通路行为与文档基线

**Files:**

- Create: `tests/test_agent_convergence_baseline.py`
- Create: `tools/check_docs_integrity.py`
- Test: `tests/test_agent_convergence_baseline.py`

**Interfaces:**

- Produces: `tools.check_docs_integrity.scan_docs(root: Path) -> dict`
- Produces: 当前 `/api/ai/chat`、`/api/agent-fw/*`、`/api/agent/*`、三个前端入口的字符化测试。
- Consumes: 当前 Flask app fixture、仓库 Markdown 文件和现有静态资源。

- [x] **Step 1: 写当前通路字符化测试**

```python
def test_current_agent_entrypoints_are_explicitly_characterized(client):
    assert client.post('/api/ai/chat', json={}).status_code in {400, 401}
    assert client.post('/api/agent-fw/chat', json={}).status_code in {400, 401, 500}
    assert client.post('/api/agent/send_message', json={}).status_code in {400, 401}
```

- [x] **Step 2: 写文档扫描器测试**

```python
def test_scan_docs_reports_active_archive_duplicates(tmp_path):
    result = scan_docs(tmp_path)
    assert set(result) == {'documents', 'exact_duplicates', 'references'}
```

- [x] **Step 3: 运行基线测试**

Run: `python -m pytest tests/test_agent_convergence_baseline.py -v`  
Expected: PASS；如果当前路由返回值与测试不同，先按真实行为修正字符化断言，不改生产代码。

- [x] **Step 4: 生成只读文档审计输出**

Run: `python tools/check_docs_integrity.py --root docs --format text`  
Expected: 输出文档数量、active/archive 精确重复组、相对链接和旧文件名引用；命令不写文件。

- [x] **Step 5: 检查变更范围**

Run: `git diff -- tests/test_agent_convergence_baseline.py tools/check_docs_integrity.py`  
Expected: 只包含测试和只读检查器。

### Task 2：更新权威定位并重命名核心规格

**Files:**

- Rename: `docs/specs/15-jvm-diagnosis-agent-platform.md` → `docs/specs/15-intelligent-diagnosis-agent-platform.md`
- Modify: `docs/README.md`
- Modify: `docs/DOCS_COMPRESSION.md`
- Modify: `docs/specs/01-system-overview.md`
- Modify: `docs/specs/03-diagnosis-center.md`
- Modify: `docs/specs/12-skill-registry-workflow-engine-gateway.md`
- Modify: `docs/specs/15-intelligent-diagnosis-agent-platform.md`
- Create: `tests/test_docs_architecture_contract.py`

**Interfaces:**

- Produces: 全链路平台唯一权威定位。
- Produces: 01/03/12/15 四份规格的无重叠职责边界。
- Consumes: Task 1 的文档扫描器。

- [x] **Step 1: 写权威文档契约测试**

```python
def test_intelligent_diagnosis_spec_is_the_only_agent_platform_authority():
    assert Path('docs/specs/15-intelligent-diagnosis-agent-platform.md').exists()
    assert not Path('docs/specs/15-jvm-diagnosis-agent-platform.md').exists()
    content = Path('docs/specs/15-intelligent-diagnosis-agent-platform.md').read_text(encoding='utf-8')
    assert '全链路智能诊断与运维' in content
    assert 'Model Gateway' in content
    assert 'DiagnosisScope' in content
```

- [x] **Step 2: 运行测试确认旧结构失败**

Run: `python -m pytest tests/test_docs_architecture_contract.py -v`  
Expected: FAIL，因为新文件尚不存在且旧引用仍存在。

- [x] **Step 3: 完成文件重命名和内容归属调整**

实施规则：

- 01 只保留系统定位、总体架构和模块边界。
- 03 只保留人工诊断能力、场景执行、结果和历史。
- 12 只保留 Skill Registry、Workflow Engine 和能力网关。
- 15 承载 DiagnosisScope、Harness、诊断角色、Model Gateway、Evidence、报告和知识闭环。

- [x] **Step 4: 修复仓库全部生效旧文件名引用**

当前实施计划中的重命名记录和契约测试中的旧路径不存在断言可保留；除此之外不得继续引用旧文件名。  
Run: `rg -n "15-jvm-diagnosis-agent-platform" docs tests static api backend services -g '!superpowers/plans/2026-07-18-intelligent-diagnosis-platform-and-docs-consolidation-plan.md' -g '!test_docs_architecture_contract.py'`  
Expected: 无输出。

- [x] **Step 5: 运行文档契约和完整性检查**

Run: `python -m pytest tests/test_docs_architecture_contract.py -v`  
Expected: PASS。  
Run: `python tools/check_docs_integrity.py --root docs --fail-on-broken-links`  
Expected: exit 0。

### Task 3：实现最终模型、会话、事件和报告 Schema

**Files:**

- Modify: `models/db.py`
- Modify: `api/ai_chat.py`
- Modify: `api/mcp_proxy.py`
- Modify: `docs/specs/06-data-model.md`
- Modify: `docs/references/database-schema.md`
- Create: `tests/test_intelligent_diagnosis_schema.py`

**Interfaces:**

- Produces tables: `model_configs`、`agent_sessions`、`agent_events`、`agent_delegation_tasks`、`diagnosis_reports`。
- Modifies: `mcp_tokens` 使用 `scope_type/scope_json/allowed_tools_json/expires_at`。
- Removes: `ai_config`、`ai_chat_history`、`mcp_tokens.connection_id`、`task_logs.ai_analysis_result` 的最终 Schema 和初始化逻辑。

- [x] **Step 1: 写最终 Schema 测试**

```python
def test_final_agent_schema_has_no_chat_or_connection_bound_fields(db):
    assert table_columns(db, 'agent_sessions') >= {'id', 'user_id', 'scene', 'scope_type', 'scope_json', 'status'}
    assert 'messages_json' not in table_columns(db, 'agent_sessions')
    assert 'connection_id' not in table_columns(db, 'mcp_tokens')
    assert table_columns(db, 'diagnosis_reports') >= {'id', 'session_id', 'version', 'status', 'evidence_refs_json'}
    assert not table_exists(db, 'ai_chat_history')
```

- [x] **Step 2: 运行测试确认失败**

Run: `python -m pytest tests/test_intelligent_diagnosis_schema.py -v`  
Expected: FAIL，缺少最终表且旧表仍存在。

- [x] **Step 3: 在统一数据库初始化入口创建最终表**

实现约束：所有正式表由 `models/db.py::Database.initialize()` 创建；`api/ai_chat.py` 和 `api/mcp_proxy.py` 不再自行拥有独立 Schema。

- [x] **Step 4: 删除旧表和旧字段读写路径**

Run: `rg -n "ai_chat_history|ai_analysis_result|mcp_tokens.*connection_id|INSERT INTO ai_config|FROM ai_config" api models services tests`  
Expected: 只剩显式兼容适配测试或删除说明。

- [x] **Step 5: 运行 Schema 与现有数据库测试**

Run: `python -m pytest tests/test_intelligent_diagnosis_schema.py tests/test_page_init_from_database.py tests/test_toolbox.py -v`  
Expected: PASS。

### Task 4：抽离 Model Gateway

**Files:**

- Create: `services/model_gateway/__init__.py`
- Create: `services/model_gateway/contracts.py`
- Create: `services/model_gateway/gateway.py`
- Create: `services/model_gateway/model_client.py`
- Create: `services/model_gateway/provider_registry.py`
- Create: `services/model_gateway/config_repository.py`
- Create: `services/model_gateway/streaming.py`
- Create: `services/model_gateway/structured_output.py`
- Create: `services/model_gateway/usage_tracker.py`
- Create: `services/model_gateway/providers/openai_compatible.py`
- Create: `services/model_gateway/providers/ollama.py`
- Create: `services/model_gateway/providers/codebuddy.py`
- Create: `api/model_gateway.py`
- Modify: `api/__init__.py`
- Modify: `server.py`
- Modify: `api/ai_chat.py`
- Modify: `backend/agent/llm_client.py`
- Modify: `services/agent_factory.py`
- Modify: `services/agents/codebuddy_agent.py`
- Modify: `services/agents/fallback_agent.py`
- Create: `tests/test_model_gateway.py`
- Create: `tests/test_model_gateway_api.py`

**Interfaces:**

- Produces: `ModelGateway.complete(request: ModelRequest, user_id: int) -> ModelResponse`
- Produces: `ModelGateway.stream(request: ModelRequest, user_id: int) -> Iterator[ModelStreamEvent]`
- Produces: `ProviderRegistry.register(provider: ModelProvider) -> None`
- Produces: `/api/models/providers`、`/api/models/configs`、`/api/models/configs/{id}/test`。
- Rejects: ModelRequest 中的工具执行字段。

- [x] **Step 1: 写 Model Gateway 边界测试**

```python
def test_model_gateway_rejects_tool_execution_fields(gateway):
    request = ModelRequest(messages=[{'role': 'user', 'content': 'test'}], tools=[{'name': 'shell'}])
    with pytest.raises(ValueError, match='Model Gateway does not execute tools'):
        gateway.complete(request, user_id=1)
```

- [x] **Step 2: 运行测试确认失败**

Run: `python -m pytest tests/test_model_gateway.py tests/test_model_gateway_api.py -v`  
Expected: FAIL，目标模块和接口尚不存在。

- [x] **Step 3: 实现稳定模型契约**

```python
@dataclass
class ModelRequest:
    messages: list[dict]
    config_id: int | None = None
    response_schema: dict | None = None
    stream: bool = False
    tools: list[dict] | None = None
```

`tools` 仅用于检测并拒绝旧调用，不传递给 Provider。

- [x] **Step 4: 迁移 Provider 与配置逻辑**

将 `api/ai_chat.py`、`backend/agent/llm_client.py` 和旧 Agent SDK 中的模型调用收敛到 Provider；保留旧模块薄适配，不保留独立重试和流式解析。

- [x] **Step 5: 运行 Model Gateway 和旧配置兼容测试**

Run: `python -m pytest tests/test_model_gateway.py tests/test_model_gateway_api.py tests/test_agent_sdk_integration.py -v`  
Expected: PASS。

### Task 5：实现 DiagnosisScope 与持久化 Agent Session

**Files:**

- Modify: `services/agent_harness/contracts.py`
- Create: `services/agent_harness/scope_resolver.py`
- Rewrite: `services/agent_harness/session_store.py`
- Modify: `services/agent_harness/problem_analyzer.py`
- Modify: `services/agent_harness/__init__.py`
- Modify: `api/agent.py`
- Create: `tests/test_diagnosis_scope.py`
- Create: `tests/test_agent_session_persistence.py`

**Interfaces:**

- Produces: `DiagnosisScope.stable_key() -> str`
- Produces: `ScopeResolver.resolve(scope: DiagnosisScope, user_id: int) -> DiagnosisScope`
- Produces: `AgentSessionStore.create_session(...)`、`get_session(...)`、`append_event(...)`、`list_events(..., after_sequence=0)`。
- Consumes: Task 3 最终表。

- [x] **Step 1: 写 Scope 与恢复测试**

```python
def test_node_scope_does_not_require_service_name():
    scope = DiagnosisScope(scope_type='node', cluster_name='prod', node_name='node-1')
    assert scope.stable_key() == 'node:prod:node-1'

def test_session_events_survive_store_recreation(db):
    first = AgentSessionStore(db)
    session = first.create_session(user_id=1, scene='log_analysis', scope=scope, problem='查 ERROR')
    first.append_event(session['id'], AgentEvent(event_type='analysis', payload={'ok': True}))
    second = AgentSessionStore(db)
    assert second.list_events(session['id'])[0]['type'] == 'analysis'
```

- [x] **Step 2: 运行测试确认失败**

Run: `python -m pytest tests/test_diagnosis_scope.py tests/test_agent_session_persistence.py -v`  
Expected: FAIL，当前只有 ServiceKey 和内存 Store。

- [x] **Step 3: 实现 DiagnosisScope 和 ScopeResolver**

ScopeResolver 必须在每次执行前刷新 `runtime_target`，并保留稳定 Scope 字段不变。

- [x] **Step 4: 用数据库 Store 替换内存 Store**

删除 `api/agent.py` 自有 `_sessions` 字典；所有 Session API 只通过 `get_agent_session_store()`。

- [x] **Step 5: 运行 Harness 契约回归**

Run: `python -m pytest tests/test_diagnosis_scope.py tests/test_agent_session_persistence.py tests/test_agent_harness_contracts.py tests/test_agent_harness_problem_analyzer.py tests/test_agent_harness_api_contract.py -v`  
Expected: PASS。

### Task 6：配置化 Diagnosis Role Framework

**Files:**

- Create: `backend/agent/diagnosis_role_contracts.py`
- Create: `backend/agent/diagnosis_role_registry.py`
- Create: `backend/agent/diagnosis_role_router.py`
- Create: `backend/agent/diagnosis_role_runtime.py`
- Modify: `backend/agent/base.py`
- Modify: `backend/agent/router.py`
- Modify: `backend/agent/agents.py`
- Modify: `api/agent_framework.py`
- Create: `config/agents/platform/BOOT.md`
- Create: `config/agents/platform/TOOLS.md`
- Create: `config/agents/platform/SAFETY.md`
- Create: `config/agents/platform/EVIDENCE.md`
- Create: `config/agents/diagnosis/IDENTITY.md`
- Create: `config/agents/diagnosis/SOUL.md`
- Create: `config/agents/diagnosis/BOOTSTRAP.md`
- Create: `config/agents/diagnosis/roles/*.yaml`
- Create: `tests/test_diagnosis_role_framework.py`
- Create: `tests/test_diagnosis_role_configs.py`

**Interfaces:**

- Produces: `DiagnosisRoleRegistry.load_directory(path: Path) -> None`
- Produces: `DiagnosisRoleRegistry.get_published(role_key: str) -> DiagnosisRoleDefinition | None`
- Produces: `DiagnosisRoleRouter.route(problem, scope, symptom, scene, capabilities) -> list[DiagnosisRoleDefinition]`
- Produces: `DiagnosisRoleRuntime.run(role, context, model_gateway) -> DiagnosisRoleResult`

- [x] **Step 1: 写诊断角色配置与路由测试**

```python
def test_log_problem_routes_to_log_role(registry, router):
    roles = router.route(problem='payment-service 最近大量 ERROR', scope=service_scope, symptom='log_error', scene='log_analysis', capabilities=[])
    assert roles[0].role_key == 'log-analysis-role'

def test_draft_role_is_not_routable(registry):
    assert registry.get_published('draft-role') is None
```

- [x] **Step 2: 运行测试确认失败**

Run: `python -m pytest tests/test_diagnosis_role_framework.py tests/test_diagnosis_role_configs.py -v`  
Expected: FAIL，目标 Diagnosis Role 类型和配置不存在。

- [x] **Step 3: 实现配置 Schema 与加载器**

配置缺少必需字段、引用不存在的 Prompt 文件或使用非法状态时启动失败，并输出具体文件路径。

- [x] **Step 4: 实现确定性优先路由**

Model Gateway 只在确定性匹配出现并列或未知症状时参与分类；不得直接返回工具调用。

- [x] **Step 5: 运行诊断角色与旧 Agent Framework（迁移来源）兼容回归**

Run: `python -m pytest tests/test_diagnosis_role_framework.py tests/test_diagnosis_role_configs.py tests/test_agent_harness_api_contract.py -v`  
Expected: PASS；旧 Framework API 只验证兼容响应。

### Task 7：统一 Capability Registry 与 SafetyGate

**Files:**

- Create: `services/agent_harness/capability_registry.py`
- Create: `services/agent_harness/safety_gate.py`
- Modify: `services/agent_tool_gateway.py`
- Modify: `services/agent_harness/task_center_bridge.py`
- Modify: `api/task_center.py`
- Modify: `api/mcp_proxy.py`
- Modify: `api/mcp_standard.py`
- Create: `tests/test_capability_registry.py`
- Create: `tests/test_agent_safety_gate.py`
- Create: `tests/test_service_scoped_mcp.py`

**Interfaces:**

- Produces: `CapabilityRegistry.list_available(scope, role, user_id) -> list[CapabilityOption]`
- Produces: `SafetyGate.evaluate(action, scope, user_id) -> SafetyDecision`
- Produces: `SafetyDecision.status` 为 `allow/need_confirmation/deny/need_action`。
- Consumes: `/api/tasks/tool-options`、Skill Registry、MCP 注册、用户授权和分发状态。

- [x] **Step 1: 写能力过滤和风险测试**

```python
def test_unpublished_skill_and_unscoped_mcp_are_filtered(registry):
    options = registry.list_available(scope=service_scope, role=log_role, user_id=2)
    assert all(option.status == 'published' for option in options if option.source == 'diagnosis_capability')
    assert all(option.scope_allowed for option in options if option.source == 'mcp_tool')

def test_high_risk_action_requires_confirmation(safety_gate):
    decision = safety_gate.evaluate(heapdump_action, service_scope, user_id=1)
    assert decision.status == 'need_confirmation'
```

- [x] **Step 2: 运行测试确认失败**

Run: `python -m pytest tests/test_capability_registry.py tests/test_agent_safety_gate.py tests/test_service_scoped_mcp.py -v`  
Expected: FAIL，统一 Registry、SafetyDecision 和 Scope MCP 不存在。

- [x] **Step 3: 实现统一能力视图**

Registry 不复制底层定义；返回项必须包含来源、ID、Schema、Evidence 预期、风险、可用状态和不可用原因。

- [x] **Step 4: 实现安全决策和 MCP Scope 解析**

禁止项直接 deny；中高风险返回确认；工具未分发或目标不可解析返回 need_action；低风险且预检通过才 allow。

- [x] **Step 5: 运行能力、安全、MCP 和任务预检测试**

Run: `python -m pytest tests/test_capability_registry.py tests/test_agent_safety_gate.py tests/test_service_scoped_mcp.py tests/test_agent_tool_gateway.py tests/test_task_center_toolchain.py -v`  
Expected: PASS。

### Task 8：实现诊断角色协调、诊断计划与受控执行

**Files:**

- Create: `services/agent_harness/context_assembler.py`
- Create: `services/agent_harness/agent_coordinator.py`
- Create: `services/agent_harness/diagnosis_planner.py`
- Create: `services/agent_harness/action_executor.py`
- Modify: `services/agent_harness/contracts.py`
- Modify: `api/agent.py`
- Create: `tests/test_context_assembler.py`
- Create: `tests/test_agent_coordinator.py`
- Create: `tests/test_diagnosis_planner.py`
- Create: `tests/test_agent_plan_api.py`

**Interfaces:**

- Produces: `ContextAssembler.assemble(scope, problem, user_id) -> ContextBundle`
- Produces: `AgentCoordinator.coordinate(context) -> list[AgentDelegationTask]`
- Produces: `DiagnosisPlanner.build_plan(context, role_results, capabilities) -> DiagnosisPlan`
- Produces: `ActionExecutor.execute(session_id, action_id, confirmed, user_id) -> AgentEvent`

- [x] **Step 1: 写计划不能携带自由命令的测试**

```python
def test_plan_steps_reference_registered_sources_only(planner):
    plan = planner.build_plan(context, role_results, capabilities)
    assert all(step.execution_source in {'diagnosis_capability', 'tool_package', 'script_template', 'mcp_tool', 'platform_tool'} for step in plan.steps)
    assert all(not hasattr(step, 'command') for step in plan.steps)
```

- [x] **Step 2: 运行测试确认失败**

Run: `python -m pytest tests/test_context_assembler.py tests/test_agent_coordinator.py tests/test_diagnosis_planner.py tests/test_agent_plan_api.py -v`  
Expected: FAIL，组件和 `/plan` API 尚不存在。

- [x] **Step 3: 实现 Context、协调和计划对象**

每个 PlanStep 必须包含 `hypothesis_id/source/source_id/params/risk_level/requires_confirmation/evidence_expectation/timeout_seconds`。

- [x] **Step 4: 增加 Session plan 和 confirm API**

新增 `/api/agent/sessions/{id}/plan` 和 `/actions/{action_id}/confirm`；确认只能针对当前 Session 中等待确认的 action_id。

- [x] **Step 5: 运行计划和现有任务桥接测试**

Run: `python -m pytest tests/test_context_assembler.py tests/test_agent_coordinator.py tests/test_diagnosis_planner.py tests/test_agent_plan_api.py tests/test_agent_task_center_bridge.py tests/test_agent_task_center_api.py -v`  
Expected: PASS。

### Task 9：归一 Evidence 与跨域关联分析

**Files:**

- Create: `services/agent_harness/evidence_collector.py`
- Create: `services/agent_harness/correlation_analyzer.py`
- Modify: `services/agent_harness/task_center_bridge.py`
- Modify: `services/agent_harness/contracts.py`
- Modify: `api/agent.py`
- Create: `tests/test_evidence_collector.py`
- Create: `tests/test_correlation_analyzer.py`
- Create: `tests/test_agent_evidence_api.py`

**Interfaces:**

- Produces: `EvidenceCollector.from_task_run(run_record, action, scope) -> list[Evidence]`
- Produces: `EvidenceCollector.from_log_result(...)`、`from_metric_snapshot(...)`、`from_k8s_event(...)`。
- Produces: `CorrelationAnalyzer.analyze(problem, hypotheses, evidence) -> CorrelationResult`。

- [x] **Step 1: 写 Evidence 锚点与事实/推断测试**

```python
def test_task_evidence_requires_run_id(collector):
    with pytest.raises(ValueError, match='run_id'):
        collector.from_task_run({'status': 'success'}, action, scope)

def test_correlation_separates_facts_from_inferences(analyzer):
    result = analyzer.analyze(problem, hypotheses, evidence)
    assert result.facts
    assert result.inferences
    assert set(result.facts).isdisjoint(result.inferences)
```

- [x] **Step 2: 运行测试确认失败**

Run: `python -m pytest tests/test_evidence_collector.py tests/test_correlation_analyzer.py tests/test_agent_evidence_api.py -v`  
Expected: FAIL。

- [x] **Step 3: 实现 Evidence 转换器**

所有 Evidence 写入 Scope 快照、时间范围、来源、run_id/外部引用、摘要、产物和假设关联。

- [x] **Step 4: 实现 CorrelationAnalyzer**

只有运行事实和外部快照进入 facts；模型输出进入 inferences；缺失证据进入 unresolved_items。

- [x] **Step 5: 运行 Evidence 和跨域场景测试**

Run: `python -m pytest tests/test_evidence_collector.py tests/test_correlation_analyzer.py tests/test_agent_evidence_api.py tests/test_agent_task_center_bridge.py -v`  
Expected: PASS。

### Task 9.5：抽象诊断角色运行时并建立 AgentScope 可选适配边界

**Files:**

- Create: `backend/agent/diagnosis_role_runtime_adapter.py`
- Create: `backend/agent/agentscope_runtime_adapter.py`
- Modify: `backend/agent/diagnosis_role_runtime.py`
- Modify: `backend/agent/__init__.py`
- Modify: `services/agent_harness/agent_coordinator.py`
- Modify: `docs/specs/15-intelligent-diagnosis-agent-platform.md`
- Create: `tests/test_diagnosis_role_runtime_adapter.py`
- Modify: `tests/test_agent_coordinator.py`

**Interfaces:**

- Produces: `DiagnosisRoleRuntimeAdapter.analyze(role, context, capabilities) -> DiagnosisRoleResult`
- Produces: `BuiltinDiagnosisRoleRuntimeAdapter`，封装现有 `DiagnosisRoleRuntime`，作为默认实现。
- Produces: `AgentScopeRuntimeAdapter`，仅承载诊断角色分析与可选团队编排，不承载真实工具执行。

- [x] **Step 1: 写运行时适配与安全边界测试**

覆盖默认内置运行时、显式选择 AgentScope、依赖缺失 fail closed、模型输出归一化、能力仅以声明式 schema 传入，以及 AgentScope 不能获得 MCP/Skill/Arthas/kubectl 执行回调。

- [x] **Step 2: 运行测试确认失败**

Run: `python -m pytest tests/test_diagnosis_role_runtime_adapter.py tests/test_agent_coordinator.py tests/test_diagnosis_role_framework.py -v`  
Expected: FAIL。

- [x] **Step 3: 抽象 DiagnosisRoleRuntimeAdapter**

把当前 `DiagnosisRoleRuntime.run(...)` 包装为默认适配器；`AgentCoordinator` 只依赖适配协议，不再直接依赖具体运行时。保留现有配置、Prompt、安全清洗、结构化输出和 Model Gateway 契约。

- [x] **Step 4: 建立 AgentScope 可选适配边界**

AgentScope 只允许执行分析和诊断协作组；框架及适配器是版本锁定、管理员安装、代码评审通过的可信平台依赖，用户导入的 Skill/MCP/Prompt/工具不能注册 Python runtime driver。模型调用仍经平台 Model Gateway；driver 只交换纯数据，不被传入 live gateway、facade、callable 或执行对象。未来若允许第三方 runtime，再采用隔离 worker + 固定身份、严格 Schema、限额 RPC broker。Capability 只作为不可执行的声明式视图输入；真实 Skill、MCP、Arthas、kubectl、脚本和工具包仍必须由 `DiagnosisPlan -> CapabilityRegistry -> SafetyGate -> ActionExecutor -> Task Center` 执行。默认继续使用内置运行时；显式选择 AgentScope 但依赖或兼容版本不可用时必须 fail closed，不得静默降级或绕过安全链。

- [x] **Step 5: 运行适配与前序回归测试**

Run: `python -m pytest tests/test_diagnosis_role_runtime_adapter.py tests/test_agent_coordinator.py tests/test_diagnosis_role_framework.py tests/test_context_assembler.py tests/test_diagnosis_planner.py tests/test_agent_plan_api.py -v`  
Expected: PASS。

### Task 10：实现版本化诊断报告与知识候选

**Files:**

- Create: `services/agent_harness/report_writer.py`
- Create: `services/agent_harness/case_promoter.py`
- Create: `services/agent_harness/memory_candidate_extractor.py`
- Modify: `services/agent_harness/diagnostic_reporter.py`
- Modify: `api/agent.py`
- Modify: `api/performance_diagnose.py`
- Create: `tests/test_diagnosis_report_versions.py`
- Create: `tests/test_agent_report_api.py`
- Create: `tests/test_memory_candidate_extractor.py`

**Interfaces:**

- Produces: `ReportWriter.generate(session_id, user_id) -> DiagnosisReport`
- Produces: `ReportWriter.regenerate(session_id, user_id) -> DiagnosisReport`
- Produces: `CasePromoter.promote(report_id, user_id) -> dict`
- Produces: `MemoryCandidateExtractor.extract(report) -> list[MemoryCandidate]`

- [x] **Step 1: 写报告状态和版本测试**

```python
def test_regenerate_creates_new_report_version(report_writer):
    first = report_writer.generate(session_id='s1', user_id=1)
    second = report_writer.regenerate(session_id='s1', user_id=1)
    assert first.version == 1
    assert second.version == 2
    assert first.id != second.id
```

- [x] **Step 2: 运行测试确认失败**

Run: `python -m pytest tests/test_diagnosis_report_versions.py tests/test_agent_report_api.py tests/test_memory_candidate_extractor.py -v`  
Expected: FAIL。

- [x] **Step 3: 实现报告四态和版本写入**

生成前写 `generating`；成功写 `generated`；异常写 `failed + error_message`；首次未生成由 Session API 返回 `not_generated` 虚拟状态。

- [x] **Step 4: 实现兼容报告转发和候选写入**

`/api/ai/diagnose_performance/report` 只转发到新 ReportWriter；候选只能追加到 `CANDIDATES.md`。

- [x] **Step 5: 运行报告、案例和记忆测试**

Run: `python -m pytest tests/test_diagnosis_report_versions.py tests/test_agent_report_api.py tests/test_memory_candidate_extractor.py tests/test_agent_harness_diagnostic_reporter.py -v`  
Expected: PASS。

### Task 11：统一智能诊断工作台 UI

**Files:**

- Modify: `static/js/components/agent-chat.js`
- Modify: `static/js/components/page-shell.js`
- Modify: `static/diagnosis-center.html`
- Modify: `static/index.html`
- Modify: `static/js/app-ui.js`
- Modify: `static/js/components/diagnosis-center.js`
- Modify: `static/js/components/diagnosis-report.js`
- Modify: `static/css/app.css`
- Modify: `static/css/components/diagnosis.css`
- Modify: `tests/test_diagnosis_frontend.py`
- Create: `tests/test_intelligent_diagnosis_workbench.py`

**Interfaces:**

- Produces: `openDiagnosisAgent(context)` 全局入口。
- Produces: 一个 Session 控制器同时服务抽屉、完整工作台和运行详情继续分析。
- Consumes: Agent Session、Events、Plan、Execute、Report API。

- [x] **Step 1: 写统一入口和报告面板静态测试**

```python
def test_page_shell_loads_unified_agent_chat_only():
    shell = Path('static/js/components/page-shell.js').read_text(encoding='utf-8')
    assert 'openDiagnosisAgent' in shell
    assert 'renderAgentPanel' not in shell

def test_report_panel_has_status_and_regenerate_action():
    content = Path('static/js/components/diagnosis-report.js').read_text(encoding='utf-8')
    assert 'generated' in content
    assert 'regenerate' in content
```

- [x] **Step 2: 运行前端测试确认失败**

Run: `python -m pytest tests/test_intelligent_diagnosis_workbench.py tests/test_diagnosis_frontend.py -v`  
Expected: FAIL，PageShell 仍加载旧 Agent Panel。

- [x] **Step 3: 统一 Session 和事件渲染**

工作台必须展示 Scope、问题理解、诊断角色、假设、计划、确认、执行、Evidence、报告和记忆候选；场景只影响初始 intent。

- [x] **Step 4: 替换右侧结果区域**

快速诊断、场景方案和 Agent 执行统一进入独立结果面板；报告不再追加到内容末尾。

- [x] **Step 5: 运行前端回归**

Run: `python -m pytest tests/test_intelligent_diagnosis_workbench.py tests/test_diagnosis_frontend.py tests/test_task_center_frontend.py -v`  
Expected: PASS。

### Task 12：移除旧产品通路并完成文档压缩

**Files:**

- Delete after compatibility verification: `static/js/components/agent-panel.js`
- Delete after compatibility verification: `static/js/ai-chat.js`
- Delete or reduce to provider adapters: `services/agent_interface.py`
- Delete or reduce to provider adapters: `services/agent_factory.py`
- Delete: `services/session_manager.py`
- Modify: `api/agent_framework.py`
- Modify: `api/ai_chat.py`
- Modify: `api/__init__.py`
- Modify: `server.py`
- Rename: `docs/plans/11-agent-integration-plan.md` → `docs/plans/11-intelligent-diagnosis-platform-roadmap.md`
- Archive: `docs/specs/11-agent-integration-architecture.md`
- Archive after verification: `docs/plans/12-skill-registry-plan.md`
- Archive after verification: `docs/archive/plans/2026-07-09-agent-harness-phase0-contract-plan.md`
- Modify: `docs/README.md`
- Modify: `docs/DOCS_COMPRESSION.md`
- Modify: `tools/check_docs_integrity.py`
- Create: `tests/test_agent_legacy_cleanup.py`

**Interfaces:**

- Produces: 旧 API 的明确弃用响应或删除状态。
- Produces: active 文档唯一权威映射和机器可检查的无断链状态。
- Consumes: Tasks 1-11 全部通过的测试结果。

- [x] **Step 1: 写旧入口清理测试**

```python
def test_main_pages_do_not_load_legacy_agent_scripts():
    index = Path('static/index.html').read_text(encoding='utf-8')
    assert 'agent-panel.js' not in index
    assert 'ai-chat.js' not in index

def test_active_docs_have_no_exact_archive_duplicates():
    result = scan_docs(Path('docs'))
    assert result['exact_duplicates'] == []
```

- [x] **Step 2: 运行测试确认失败**

Run: `python -m pytest tests/test_agent_legacy_cleanup.py tests/test_docs_architecture_contract.py -v`  
Expected: FAIL，旧脚本、旧路由和重复文档仍存在。

- [x] **Step 3: 删除已无调用的旧代码**

删除前执行：

Run: `rg -n "agent-panel.js|ai-chat.js|/api/agent-fw|/api/ai/chat|AgentFactory|SessionManager" static api backend services tests`  
Expected: 仅剩兼容测试和删除说明；否则不得删除对应文件。

- [x] **Step 4: 合并、归档和删除文档**

每个文件先登记合并目标和独有内容位置；`docs/archive/plans/、docs/archive/specs/、docs/archive/demos/` 中当前有未提交修改的文件必须先抽取内容，禁止直接覆盖或删除。

- [x] **Step 5: 运行全量验收**

Run: `python -m pytest -q --tb=no`  
Expected: 与实施前基线 `1533 passed / 154 failed / 14 errors / 1 xfailed` 对比，不得新增失败；本计划涉及的测试必须全部 PASS。既有无关失败单独列出，不为追求全量绿色修改无关模块。  
Run: `python tools/check_docs_integrity.py --root docs --fail-on-broken-links --fail-on-active-duplicates`  
Expected: exit 0。  
Run: `git diff --check`  
Expected: exit 0。

### Task 13：完成状态审计与交付证明

**Files:**

- Modify: `docs/DOCS_COMPRESSION.md`
- Modify: `docs/README.md`
- Modify: `docs/archive/plans/2026-07-18-intelligent-diagnosis-platform-and-docs-consolidation-plan.md`

**Interfaces:**

- Produces: 需求逐项完成矩阵、测试证据、删除证明和未完成项清单。
- Consumes: 全量测试、文档检查、Git diff 和运行时截图/接口响应。

- [x] **Step 1: 对照本计划完成标准逐项收集证据**

每项必须记录代码路径、测试名称或运行时结果；不能以“未发现问题”代替完成证明。

- [x] **Step 2: 检查所有复选框状态**

Run: `rg -n "^- \[ \]" docs/archive/plans/2026-07-18-intelligent-diagnosis-platform-and-docs-consolidation-plan.md`  
Expected: 无输出后才能声明整体完成。

- [x] **Step 3: 记录最终保留、下沉、合并、废弃和删除清单**

分类必须同时覆盖代码、API、表、字段、前端入口和文档。

- [x] **Step 4: 执行最终验证**

Run: `python -m pytest -q --tb=no`  
Expected: 不得出现新的失败节点；本计划新增和受影响测试全部 PASS。既有无关失败保留基线对比证据。  
Run: `python tools/check_docs_integrity.py --root docs --fail-on-broken-links --fail-on-active-duplicates`  
Expected: exit 0。  
Run: `git diff --check`  
Expected: exit 0。

- [x] **Step 5: 等待用户明确要求后再提交 Git**

默认不执行 `git add`、`git commit` 或 `git push`；用户确认提交时再单独生成提交范围和提交信息。

---

## 11. 需求追踪矩阵

| 目标要求 | 实施任务 | 当前代码 / 文档 / 测试 / 报告证据 |
|---|---|---|
| 平台从 JVM 单域提升为全链路智能诊断与运维分析 | Task 2、Task 11 | `docs/specs/01-system-overview.md`、`docs/specs/15-intelligent-diagnosis-agent-platform.md`、`tests/test_docs_architecture_contract.py`、`.superpowers/sdd/task-2-review.md`、`.superpowers/sdd/task-11-review.md` |
| 保留 Java/JVM 与 Arthas 的差异化核心 | Task 2、Task 6、Task 7 | `config/agents/diagnosis/roles/jvm-diagnosis.md`、`config/agents/diagnosis/roles/cpu-performance.md`、`services/agent_harness/capability_registry.py`、`tests/test_diagnosis_role_configs.py`、`tests/test_capability_registry.py` |
| Diagnosis Agent Harness 成为唯一产品主链 | Task 5、Task 8、Task 12 | `api/agent.py`、`services/agent_harness/session_store.py`、`services/agent_harness/action_executor.py`、`tests/test_agent_plan_api.py`、`tests/test_agent_legacy_cleanup.py`、`.superpowers/sdd/task-12-review.md` |
| Diagnosis Role Framework 支持预制和受控诊断角色 | Task 6 | `backend/agent/diagnosis_role_contracts.py`、`backend/agent/diagnosis_role_registry.py`、`backend/agent/diagnosis_role_router.py`、`config/agents/diagnosis/roles/`、`tests/test_diagnosis_role_framework.py`、`.superpowers/sdd/task-6-review-final.md` |
| 诊断角色可声明多个 Skill/MCP/Tool，但不能直接执行 | Task 6、Task 7 | `backend/agent/diagnosis_role_contracts.py`、`services/agent_harness/capability_registry.py`、`services/agent_harness/safety_gate.py`、`tests/test_diagnosis_role_runtime_adapter.py`、`tests/test_agent_safety_gate.py` |
| AI Chat 重构为 Model Gateway | Task 3、Task 4、Task 12 | `services/model_gateway/`、`api/model_gateway.py`、`services/model_config_compat.py`、`tests/test_model_gateway.py`、`tests/test_model_gateway_api.py`、`.superpowers/sdd/task-4-review.md` |
| Model Gateway 不承担会话、诊断角色、工具和报告职责 | Task 4 | `services/model_gateway/contracts.py`、`services/model_gateway/gateway.py`、`tests/test_model_gateway.py::test_model_gateway_rejects_tool_execution_fields`、`.superpowers/sdd/task-4-review.md` |
| 支持 service/workload/pod/node/cluster/incident | Task 5 | `services/agent_harness/contracts.py`、`services/agent_harness/scope_resolver.py`、`tests/test_diagnosis_scope.py`、`.superpowers/sdd/task-5-review.md` |
| Pod 重启后按稳定 Scope 重新解析 | Task 5、Task 7 | `services/agent_harness/scope_resolver.py`、`api/mcp_proxy.py`、`tests/test_service_scoped_mcp.py`、`tests/test_diagnosis_scope.py` |
| 整合 JVM、日志、K8s、系统、应用性能和巡检诊断角色 | Task 6、Task 8 | `config/agents/diagnosis/roles/` 的 13 个 published role、`services/agent_harness/agent_coordinator.py`、`tests/test_diagnosis_role_configs.py`、`tests/test_agent_coordinator.py` |
| Skill、MCP 和工具统一注册与权限过滤 | Task 7 | `services/agent_harness/capability_registry.py`、`services/agent_harness/safety_gate.py`、`tests/test_capability_registry.py`、`tests/test_service_scoped_mcp.py`、`.superpowers/sdd/task-7-review-final.md` |
| 中高风险操作必须确认 | Task 7、Task 8 | `services/agent_harness/safety_gate.py`、`services/agent_harness/action_executor.py`、`tests/test_agent_safety_gate.py`、`tests/test_agent_plan_api.py` |
| 正式执行必须产生 `task_logs.id`（对外 `run_id`） | Task 7、Task 8、Task 9 | `services/agent_harness/task_center_bridge.py`、`services/agent_harness/evidence_collector.py`、`tests/test_agent_task_center_api.py`、`tests/test_evidence_collector.py` |
| Evidence 支持运行、日志、指标、K8s 和产物来源 | Task 9 | `services/agent_harness/evidence_collector.py`、`services/agent_harness/contracts.py`、`tests/test_evidence_collector.py`、`.superpowers/sdd/task-9-review-final.md` |
| 诊断结论区分事实、推断和待验证项 | Task 9、Task 10 | `services/agent_harness/correlation_analyzer.py`、`services/agent_harness/report_context.py`、`tests/test_correlation_analyzer.py`、`tests/test_diagnosis_report_versions.py` |
| 报告支持四态、重新生成和历史版本 | Task 3、Task 10、Task 11 | `models/db.py` 的 `diagnosis_reports`、`services/agent_harness/report_writer.py`、`static/js/components/diagnosis-report.js`、`tests/test_diagnosis_report_versions.py`、`.superpowers/sdd/task-10-review-final.md` |
| 报告可转案例和候选记忆 | Task 10 | `services/agent_harness/case_promoter.py`、`services/agent_harness/memory_candidate_extractor.py`、`tests/test_agent_report_api.py`、`tests/test_memory_candidate_extractor.py` |
| 统一全局抽屉、工作台和运行详情入口 | Task 11 | `static/js/components/agent-chat.js`、`static/js/components/page-shell.js`、`static/diagnosis-center.html`、`tests/test_intelligent_diagnosis_workbench.py`、`.superpowers/sdd/task-11-review.md` |
| 诊断中心保留高级人工兜底 | Task 11 | `static/js/components/diagnosis-center.js`、`static/diagnosis-center.html`、`tests/test_diagnosis_frontend.py` |
| 数据模型清晰且无历史迁移 | Task 3 | `models/db.py`、`docs/specs/06-data-model.md`、`docs/references/database-schema.md`、`tests/test_intelligent_diagnosis_schema.py`、`.superpowers/sdd/task-3-review.md` |
| 删除 `ai_chat_history`、替换 `ai_config`、清理 MCP 连接绑定 | Task 3、Task 7 | `models/db.py` 的 `model_configs`/scope-bound `mcp_tokens`、`services/model_config_compat.py`、`tests/test_intelligent_diagnosis_schema.py`、`tests/test_service_scoped_mcp.py` |
| 文档精简、去重且内容不丢失 | Task 1、Task 2、Task 12 | `tools/check_docs_integrity.py`、`docs/DOCS_COMPRESSION.md`、`tests/test_docs_architecture_contract.py`、`.superpowers/sdd/task-12-report.md`；最终扫描为 104 documents、0 duplicate、0 broken link |
| 删除前列出合并目标与删除理由 | Task 12、Task 13 | `docs/DOCS_COMPRESSION.md` 第 7/8 节、`.superpowers/sdd/task-12-report.md`、`.superpowers/sdd/task-13-report.md` |
| 不覆盖已有未提交修改、不远程提交 | 所有任务、Task 13 | 所有 task report 的 scope guard、最终 `git diff --check`、`git status --short --branch`、HEAD `a47cd9137ad9ce23f4466970fff3cfeaaedd3559`、无 staged 文件且无 upstream |

### 11.1 Final Disposition

#### Code

- **Retained product path:** `api/agent.py`、`services/agent_harness/`、`backend/agent/` 内部 Diagnosis Role Framework、`services/model_gateway/`。
- **Retained compatibility adapters:** `services/agent_interface.py`、`services/agent_factory.py`、`services/agents/codebuddy_agent.py`、`services/agents/fallback_agent.py`；均为无状态、text-only Provider compatibility，不拥有产品 Session 或工具执行。
- **Removed:** `static/js/components/agent-panel.js`、`static/js/ai-chat.js`、`services/session_manager.py`。
- **Deferred, not implemented:** 隔离 worker、P1 SubAgentTemplate + TeamCreate + AgentCreate + TeamSay 受控团队 API、P2 runtime；真实单诊断角色 `AgentScopeAgentFactory` 和 Model Gateway-backed ChatModel 已由 `AGENT_ROLE_RUNTIME=agentscope` 提供。
- **Superseded historical context:** 旧 `worker-as-tool` / `MsgHub` 仅是已被 2.x 方案取代的历史描述，不是目标 API。

#### API

- **Active:** `/api/agent/sessions*`、analyze/plan/execute/confirm/events/reports/promote-case/memory-candidates 与 `/api/models/*`。
- **Owned compatibility:** `/api/agent/send_message`，由 Harness 持久化 owned Session/Event；active frontend 不调用。
- **Model configuration compatibility:** `/api/ai/config`、`/api/ai/config/test`、`/api/ai/providers`、`/api/ai/ollama/models`。
- **Gone (`410 endpoint_gone`):** `/api/agent-fw/list|chat|stream` 与 `/api/ai/chat|explain|summarize|suggest|chat/history|cases`。

#### Tables and Fields

- **Retained final tables:** `model_configs`、`agent_sessions`、`agent_events`、`agent_delegation_tasks`、`diagnosis_reports`、scope-bound `mcp_tokens`。
- **Removed/not created:** `ai_chat_history`、`ai_config`、`service_memory_items`、`config_ai_expert/config_ai_tool/config_ai_skill` 类复制表。
- **Removed/not present in final schema:** `mcp_tokens.connection_id`、`task_logs.ai_analysis_result`、`agent_sessions.messages_json`、模型配置中的 `system_prompt`。
- **No migration added:** 当前新开发系统直接初始化最终 Schema；本轮未改 Schema。

#### Frontend

- **Retained:** `static/js/components/agent-chat.js` 共享 Session 控制器、`page-shell.js` 全局抽屉、Diagnosis Center `agent` 主入口、quick/scenario/history 人工兜底。
- **Alias:** `ai` 仅导航到 `agent`，不恢复 AI Chat 产品通路。
- **Removed:** `agent-panel.js`、`ai-chat.js` 及 active 页面加载引用；active frontend 不调用 `/api/agent-fw`、`/api/ai/chat` 或 `/api/agent/send_message`。

#### Documents

- **Renamed:** `docs/plans/11-agent-integration-plan.md` → `docs/plans/11-intelligent-diagnosis-platform-roadmap.md`；`docs/specs/15-jvm-diagnosis-agent-platform.md` → `docs/specs/15-intelligent-diagnosis-agent-platform.md`。
- **Archived/removed from active:** `docs/specs/11-agent-integration-architecture.md`、`docs/plans/12-skill-registry-plan.md`、`docs/archive/plans/2026-07-09-agent-harness-phase0-contract-plan.md`，保留对应 archive 版本。
- **Exact duplicates disposed:** 五组删除 active/保留 archive，三组保留 active/删除 archive；详见 `docs/DOCS_COMPRESSION.md`。
- **Final docs state:** 104 Markdown documents（55 active、49 archive），0 exact duplicate groups，0 broken relative links；1 条历史 old-filename observation 被保留为 review 事实。

#### Deferred Roadmap

- AgentScope 精确版本、真实 API 与组件签名锁定。
- 单诊断角色运行时之外的 P1 团队 API 与 P2 隔离运行时。
- 保留 `SKILL.md` Markdown 正文、provenance/version/digest 的 `SkillArtifactNormalizer` 与经真实版本验证的 loader。
- 当前标记 `execution_adapter_missing` 的 diagnosis capability、MCP、platform tool 等执行适配器。
- P1 SubAgentTemplate + TeamCreate + AgentCreate + TeamSay 受控团队协作评估，以及 P2 隔离 runtime、评估和可观测性。
- **Superseded historical context:** 旧 `worker-as-tool` / `MsgHub` 仅是已被 2.x 方案取代的历史描述，不是目标 API。

### 11.2 Final Verification Summary

- Planned/affected aggregate final rerun: `458 passed, 2 warnings in 40.39s`，exit `0`。
- Full suite: `1940 passed, 59 failed, 9 errors, 3 warnings in 134.90s`，exit `1`；本计划聚合测试全部通过，未修复无关历史失败。
- Historical baseline: `1533 passed / 154 failed / 14 errors / 1 xfailed`；当前聚合差异为 `+407 passed / -95 failed / -5 errors / -1 xfailed`，且测试总量增加。
- Docs scanner: 104 documents、0 exact duplicates、0 broken links、1 intentional historical old-filename observation，exit `0`。
- `git diff --check`: exit `0`；主计划 unchecked scan 在回填后要求无输出；Git 保持未 staged、未 commit、未 push。

---

## 12. Test Plan

### 10.1 后端单元测试

- DiagnosisScope 各类型校验、稳定键和运行时解析。
- ProblemAnalyzer 对 JVM、日志、K8s、系统资源和巡检症状分类。
- Diagnosis Role 配置加载、版本、状态和确定性路由。
- Model Gateway Provider、流式、超时、重试和结构化输出。
- Capability Registry 的权限、发布态、Scope 和可用性过滤。
- SafetyGate 低/中/高/禁止风险路径。
- AgentEvent 顺序和持久化恢复。
- Evidence 与 run_id、artifact、log_path、时间范围关联。
- 报告四态、版本递增、失败重试和 Evidence 引用。

### 10.2 API 测试

- Session create/get/list/delete。
- analyze/plan/execute/confirm 完整状态机。
- SSE 重连按 sequence_no 续传。
- report/regenerate/version list。
- 旧 API 兼容转发和弃用响应头。
- 用户、集群和 namespace 数据隔离。

### 10.3 集成测试

- 服务 CPU 高：JVM + K8s 指标 + profiler Evidence → 报告。
- 应用 ERROR：日志诊断角色 + Pod 事件 + JVM 状态关联。
- Pod 重启：K8s 诊断角色解析新 Pod，不重建会话。
- Node 资源异常：无 service_name 也可完成系统分析。
- 工具包未分发：返回 need_action，完成分发后同一步重试。
- MCP 服务级 Token：Pod 切换后自动解析新连接。

### 10.4 前端测试

- 全局入口、工作台入口和运行详情入口使用同一会话组件。
- 场景切换不暴露内部诊断角色选择。
- 计划确认、执行进度、Evidence、产物和报告面板。
- 报告已生成状态与重新生成按钮。
- 旧 Agent Panel 和 AI Chat 不再被主页面加载。

### 10.5 文档测试

- 扫描 active Markdown 相对链接。
- 检查所有旧 15 号文件名引用已更新。
- 检查 active 与 archive 的精确重复。
- 检查 `docs/README.md` 的权威列表与实际文件一致。
- 每个删除候选存在合并证明。

---

## 13. 完成标准

- 平台定位覆盖 JVM、日志、K8s、系统资源、应用性能和巡检分析。
- Agent Harness 是唯一产品主链。
- Diagnosis Role Framework 支持配置化预制诊断角色和受控自定义诊断角色。
- Model Gateway 不含工具执行和产品会话职责。
- Skill、MCP 和工具统一通过 Capability Registry 与 SafetyGate。
- 每次正式执行可追溯到 `task_logs.id` 对应的 `run_id`。
- Agent 会话、事件、角色委派任务和报告可恢复、可回放。
- 报告具备状态、Evidence 引用和版本历史。
- 服务记忆仍为文件权威，Agent 只能生成候选。
- active 文档无重复权威口径，旧内容完成合并、归档或删除。
- 所有目标测试通过，且没有覆盖工作区现有无关改动。

---

## 14. Assumptions

- 当前是新开发系统，不执行历史数据迁移；Schema 以最终设计直接创建。
- 本计划不要求立即删除旧 API，兼容层只保留到新前端和集成测试全部通过。
- 诊断角色 P0 使用配置文件；自定义诊断角色由管理员从模板创建，不能绕过平台安全规则。
- 长期知识使用 `data/memory/`；数据库只保存运行事实、会话索引、事件和报告元数据。
- 诊断中心不立即消失，而是从多菜单默认入口降级为高级人工诊断工作台。
- 不执行远程提交；Git commit 仅在用户明确要求后进行。
