# CPU 高真实诊断闭环与数据库激进清理设计

**状态**：待实施计划

**日期**：2026-07-23

**目标**：以“Java 服务 CPU 持续过高”为第一个纵向场景，打通自然语言问题、诊断计划、受控执行、Evidence、版本化报告和服务记忆候选的真实闭环；同时删除已经失去产品职责的旧表、旧 API、旧 DDL 和兼容逻辑，重新初始化数据库，不保留历史数据迁移。

## 1. 已确认决策

1. 首个真实诊断场景只实现 Java 服务 CPU 持续过高，不并行铺开线程、内存和日志等其他场景。
2. 低风险只读动作自动执行；高成本、高资源消耗或高风险动作必须人工确认。
3. Agent 负责分析、计划和能力选择，不直接执行 shell、kubectl、Arthas 或 Profiler。
4. Task Center 是唯一真实执行入口，`task_logs.id` 是唯一 `run_id`。
5. Evidence 只能引用真实运行结果，不允许模型构造不存在的命令输出或诊断事实。
6. 数据库采用激进清理：允许重新初始化，不做数据迁移，不保留旧表双写或兼容读取。
7. 服务画像和长期记忆继续采用 `data/memory/` 文件权威，不新增记忆正文表。
8. 不再使用旧专家命名作为领域本体：内部专业单元统一建模为 `DiagnosisRole`，角色之间的任务记录统一称为 delegation task。

### 1.1 角色术语

| 待删除对象 / 迁移来源 | 新术语 |
|---|---|
| `ExpertDefinition` | `DiagnosisRoleDefinition` |
| `ExpertRegistry` | `DiagnosisRoleRegistry` |
| `ExpertRouter` | `DiagnosisRoleRouter` |
| `ExpertCoordinator` | `AgentCoordinator` |
| `ExpertTask` | `AgentDelegationTask` |
| `ExpertResult` | `DiagnosisRoleResult` |
| `expert_key` | `role_key` |
| `agent_expert_tasks` | `agent_delegation_tasks` |
| `AGENT_EXPERT_RUNTIME` | `AGENT_ROLE_RUNTIME` |
| 专家、专家角色 | 诊断角色 |
| 专家任务 | 角色委派任务 |
| 专家团 | 诊断协作组 |

`agent_delegation_tasks` 按真实职责命名：它保存 Coordinator 向某个 DiagnosisRole 委派分析任务的生命周期，不保存已废弃的身份本体或第二套产品 Agent 会话。

## 2. 范围

### 2.1 本阶段包含

- 连接工作区中的精确 Pod Scope 与运行连接锚点。
- CPU 高问题分析与诊断假设生成。
- CPU 高诊断计划生成。
- SafetyGate 自动执行、人工确认和拒绝决策。
- Arthas、Profiler 和 Kubernetes 只读能力的受控调用。
- Task Center 运行记录、步骤记录、日志和产物归属。
- Agent 事件、Evidence、版本化诊断报告。
- 报告重新生成。
- 服务记忆候选生成。
- 废弃表、旧 API、旧 DDL 和兼容代码删除。
- 数据库结构重新初始化及测试基线重建。

### 2.2 本阶段不包含

- 多个模型 Agent 并行运行。
- AgentScope Team API。
- 任意 Shell 执行。
- 自动 Heap Dump。
- 自动修改 JVM 状态。
- 未经确认的长时间 Profiler。
- 通用日志分析、内存泄漏、死锁和全链路故障场景。
- 数据迁移、旧数据库升级和回滚到旧表结构。
- `service_profiles`、`service_memory_items` 或其他记忆正文表。

## 3. 总体架构

```mermaid
flowchart LR
    U["用户描述 CPU 持续过高"] --> W["智能诊断工作台"]
    W --> S["Pod Scope + exact connection/container"]
    S --> H["Diagnosis Agent Harness"]
    H --> A["问题分析与诊断假设"]
    A --> P["DiagnosisPlan"]
    P --> G["SafetyGate"]
    G -->|"低风险自动执行"| T["Task Center"]
    G -->|"高成本动作"| C["用户确认"]
    G -->|"不允许"| X["拒绝并说明原因"]
    C --> T
    T --> K["Arthas / Profiler / Kubernetes"]
    K --> L["task_logs + step_logs + artifacts"]
    L --> E["Evidence Collector"]
    E --> R["Versioned Diagnosis Report"]
    R --> M["Service Memory Candidate"]
```

### 3.1 产品职责

| 组件 | 职责 | 禁止事项 |
|---|---|---|
| 智能诊断工作台 | 展示 Scope、计划、执行进度、Evidence 和报告 | 不直接执行命令 |
| Agent Harness | 分析问题、生成假设和计划、选择受控能力 | 不持有执行器和凭据 |
| Capability Registry | 提供 Skill、MCP 和平台能力的声明式描述 | 不返回任意 callable |
| SafetyGate | 决定自动执行、人工确认或拒绝 | 不绕过权限和风险规则 |
| Task Center | 唯一执行、日志、产物和 run_id 权威 | 不接受模型构造的伪结果 |
| Evidence Collector | 把真实 run、步骤和产物整理为证据 | 不调用模型生成证据 |
| Report Writer | 基于 Evidence 生成版本化报告 | 不把模型结论伪装成事实 |
| Memory Candidate Extractor | 从报告提取服务记忆候选 | 不直接修改稳定记忆 |

## 4. CPU 高诊断闭环

### 4.1 输入

工作台提交：

```json
{
  "scope": {
    "scope_type": "pod",
    "cluster_name": "prod",
    "namespace": "orders",
    "pod_name": "orders-7d8f9c",
    "container_name": "application",
    "runtime_target": {
      "connection_id": "prod/orders/orders-7d8f9c/application"
    },
    "metadata": {
      "service_name": "orders-service"
    }
  },
  "problem": "orders-service CPU 持续超过 80%，请定位热点线程和方法"
}
```

连接工作区始终使用 Pod Scope。`service_name` 只作为服务画像、案例和记忆归属元数据，不改变当前执行范围。

### 4.2 问题分析

问题分析必须输出结构化结果：

```json
{
  "scene": "cpu_high",
  "symptoms": ["cpu_high"],
  "hypotheses": [
    "业务线程计算热点",
    "锁竞争导致自旋",
    "频繁 GC",
    "异常流量或任务堆积"
  ],
  "required_evidence": [
    "jvm_overview",
    "top_cpu_threads",
    "thread_stacks",
    "gc_summary",
    "cpu_profile"
  ]
}
```

### 4.3 计划阶段

默认计划顺序：

1. 校验精确连接、容器和 Java PID。
2. 执行 JVM 总览和 CPU 快照。
3. 获取 CPU Top Thread。
4. 对热点线程采集线程栈。
5. 采集 GC 概要，排除 GC 型 CPU 高。
6. 判断已有证据是否足够。
7. 证据不足时提出 Profiler 采样确认。
8. 聚合 Evidence 并生成报告。

计划必须记录：

- `plan_step_id`
- `action_id`
- 能力引用
- 输入参数
- 风险级别
- 是否需要确认
- 期望 Evidence 类型
- 超时和失败策略

### 4.4 自动执行策略

允许自动执行：

- Arthas `dashboard`
- Arthas `thread`
- Arthas `jvm`
- CPU Top Thread
- 受限次数的线程栈采集
- Kubernetes Pod 状态、事件和资源快照
- 只读 GC 概要

必须人工确认：

- Async Profiler
- 超过默认时长的采样
- 预计产生较大产物的动作
- 需要向 Pod 分发工具包的动作

默认拒绝：

- 任意 Shell
- Heap Dump
- 修改类、方法或 JVM 参数
- 自动重启 Pod
- 未注册 Capability 或未发布 Skill
- 无法解析 exact connection/container 的动作

## 5. 执行、Evidence 与报告

### 5.1 Task Center 执行权威

每个真实动作必须创建一条 `task_logs`：

- `id` 即 `run_id`
- 关联 `session_id`
- 关联 `plan_step_id`
- 关联 `action_id`
- 保存稳定目标快照
- 保存能力版本快照
- 保存结构化结果、日志路径和产物引用

多步骤动作使用 `step_logs`。大文本输出和二进制产物不能直接堆积在主表中。

### 5.2 Evidence

Evidence 最少包含：

```json
{
  "evidence_id": "evidence_xxx",
  "session_id": "session_xxx",
  "run_id": "run_xxx",
  "plan_step_id": "cpu_thread_top",
  "evidence_type": "top_cpu_threads",
  "summary": "线程 pool-8-thread-3 CPU 占比最高",
  "artifact_refs": [],
  "captured_at": "2026-07-23T12:00:00+08:00"
}
```

模型结论必须区分：

- 已证实事实
- 推断
- 未决问题
- 建议的下一步动作

### 5.3 报告

报告包含：

- 问题摘要
- Scope 和运行目标
- 执行时间线
- 关键 Evidence
- 根因判断与置信度
- 排除项
- 风险和影响
- 修复建议
- 未决项
- 可继续执行的动作

重新生成报告创建新版本，不覆盖旧版本。

## 6. 服务记忆候选

当 `scope.metadata.service_name` 存在时，报告完成后可生成候选：

```text
data/memory/services/{cluster}/{namespace}/{service_name}/CANDIDATES.md
```

候选必须记录：

- 来源 `session_id`
- 来源报告版本
- `evidence_run_ids`
- 适用条件
- 结论摘要
- 用户审核状态

候选只有经过人工确认后才能合入 `MEMORY.md`。

## 7. 数据库权威模型

### 7.1 核心关系

```text
agent_sessions
 ├─ agent_events
 ├─ agent_delegation_tasks
 └─ diagnosis_reports
        └─ evidence_refs_json → task_logs.id

task_logs
 └─ step_logs

diagnosis_reports
 └─ diagnosis_cases
        └─ case_matches
```

### 7.2 保留表

#### 用户、权限与连接

- `users`
- `user_clusters`
- `user_namespaces`
- `clusters`
- `connections`
- `audit_logs`
- `health_check_logs`

#### Agent 与诊断闭环

- `agent_sessions`
- `agent_events`
- `agent_delegation_tasks`
- `diagnosis_reports`
- `diagnosis_cases`
- `case_matches`
- `task_logs`
- `step_logs`

#### 能力、Skill、工具与模型

- `diagnosis_capabilities`
- `skill_registry`
- `skill_marketplace`
- `tool_packages`
- `tool_package_distributions`
- `model_configs`
- `mcp_tokens`

#### 任务定义与调度

- `script_templates`
- `task_definitions`
- `task_schedules`
- `task_logs_archive`
- `system_configs`

#### 现有独立业务模块

- `anomaly_events`
- `alert_rules`
- `alert_notifications`
- `profiler_tasks`，作为现有采样兼容表暂时保留
- `arthas_command_logs`，作为人工控制台历史兼容表暂时保留

### 7.3 直接删除表

- `ai_chat_history`
- `ai_config`
- `scheduler_tasks`
- `scheduler_runs`
- `scheduler_schedules`
- `script_tools`
- `quick_actions`
- `capability_user_groups`
- `user_group_members`
- `tool_distributions`

### 7.4 删除旧代码

- 旧自由 AI Chat 历史接口和持久化逻辑。
- `backend.scheduler.SchedulerManager` 和旧 scheduler repository。
- `script_tools` CRUD API。
- `quick_actions` CRUD API。
- capability user group API 和 DDL。
- `tool_distributions` 查询、重试和批量重试 API。
- `arthas_commands` 建表、重命名和旧字段扩展兼容逻辑。
- 所有“旧表不存在则创建、存在则迁移”的兼容分支。

## 8. 表结构重建

### 8.1 `task_logs`

保留字段：

- `id`
- `task_id`
- `capability_id`
- `user_id`
- `session_id`
- `plan_step_id`
- `action_id`
- `status`
- `execution_mode`
- `execution_type`
- `target_json`
- `params_json`
- `result_json`
- `exit_code`
- `duration_ms`
- `started_at`
- `finished_at`
- `error_message`
- `log_path`
- `connection_snapshot_json`
- `capability_snapshot_json`
- `created_at`

删除字段：

- `run_type`
- `stdout`
- `stderr`
- `work_dir`
- `ai_analysis_result`
- `retention_days`
- `is_archived`
- `anomaly_event_id`

### 8.2 `task_logs_archive`

`task_logs_archive` 与精简后的 `task_logs` 保持同构，只额外增加 `archived_at`。归档表不保留 `stdout`、`stderr`、`work_dir`、`retention_days` 或 `is_archived` 等旧字段。

### 8.3 `step_logs`

字段收敛为：

- `id`
- `run_id`
- `step_number`
- `step_name`
- `step_type`
- `status`
- `result_json`
- `log_path`
- `duration_ms`
- `error_message`
- `created_at`

删除主表中的大文本 `command` 和 `output`。渲染后的命令进入受控审计快照，完整输出进入文件。

### 8.4 `diagnosis_cases`

保留案例内容字段，并增加：

- `scope_type`
- `scope_key`
- `scope_json`
- `source_session_id`
- `source_report_id`
- `evidence_run_ids_json`
- `applicability`

`applicability` 取值：

- `scope_only`：只适用于来源服务或 Scope。
- `generalized`：经过人工审核，可作为通用案例匹配。

服务产生的案例默认是 `scope_only`，禁止自动升级为通用案例。

### 8.5 `case_matches`

重建字段：

- `id`
- `case_id`
- `session_id`
- `report_id`
- `match_score`
- `match_reason_json`
- `matched_at`

删除含义不清晰的 `execution_id`。

### 8.6 现有字段清理

- `tool_packages.checksum` 删除，统一使用 `sha256`。
- `connections.user_id` 删除，统一使用 `owner_user_id`。
- `diagnosis_capabilities.handler` 删除，统一使用 `handler_key`。
- `diagnosis_capabilities.arthas_command` 删除，命令模板进入受控模板资产。
- `diagnosis_capabilities.steps_json` 删除，步骤由 Skill 或诊断计划表达。
- `diagnosis_capabilities.github_issue` 删除，非运行时信息进入元数据或文档。
- `task_logs_archive.is_archived` 删除，归档表天然表示已归档。
- `task_logs_archive.retention_days` 删除，保留策略使用 `system_configs`。

## 9. `script_templates` 重建

当前实际库中 `script_templates` 已有大量重复种子数据，且缺少唯一约束。重新初始化时：

1. 只保留一套权威种子。
2. 建立稳定唯一键，例如 `template_key`。
3. `template_key` 不使用展示名称，使用稳定机器标识。
4. 自然语言生成脚本保存为用户模板，必须记录生成来源、模型配置和审核状态。
5. 未审核的模型生成脚本不能自动执行。

## 10. API 收敛

### 10.1 保留入口

- `/api/agent/sessions`
- `/api/agent/sessions/{id}/analyze`
- `/api/agent/sessions/{id}/plan`
- `/api/agent/sessions/{id}/actions/{action_id}/execute`
- `/api/agent/sessions/{id}/actions/{action_id}/confirm`
- `/api/agent/sessions/{id}/events`
- `/api/agent/sessions/{id}/evidence`
- `/api/agent/sessions/{id}/reports`
- `/api/agent/sessions/{id}/reports/generate`
- `/api/agent/sessions/{id}/memory-candidates`

### 10.2 删除入口

- 旧自由聊天 API。
- 旧 scheduler task/run/schedule API。
- `script-tools` API。
- `quick-actions` API。
- capability user group API。
- 旧 `tool_distributions` 详情和重试 API。

兼容 URL 如仍需保留，只允许返回明确的 `410 Gone` 和替代入口，不允许继续读写旧表。

## 11. 失败处理

| 失败 | 行为 |
|---|---|
| exact connection 不可见、失效或不匹配 | Scope unresolved，禁止回退其他连接 |
| Java PID 不可用 | 只执行 Kubernetes/Pod 证据，JVM 动作标记不可执行 |
| 低风险动作失败 | 记录失败 Evidence，按计划决定继续或停止 |
| Profiler 未确认 | 保留已有 Evidence，报告标记证据不足 |
| 工具包未分发或 SHA256 不一致 | 返回 need_action，不创建伪失败 run |
| 模型不可用 | 保留已执行结果，允许人工查看 Evidence，不伪造报告 |
| 报告生成失败 | 创建失败版本，允许重新生成 |
| 记忆候选写入失败 | 不影响诊断报告，记录独立错误事件 |

## 12. 安全与审计

- 所有执行必须验证用户对集群、命名空间和连接的权限。
- 所有高成本动作必须绑定确认人和确认时间。
- 参数渲染后再次执行 allowlist 校验。
- 模型输入不包含 API Key、kubeconfig、Session Cookie 或完整敏感日志。
- 产物下载必须校验用户、Scope 和 run_id 归属。
- 每次执行、确认、报告生成、案例提升和记忆确认写入 `audit_logs`。

## 13. 测试策略

### 13.1 数据库结构测试

- 新数据库只创建保留表。
- 废弃表不存在。
- 废弃字段不存在。
- 核心外键和唯一索引存在。
- `script_templates.template_key` 唯一。

### 13.2 Agent 闭环测试

- CPU 高输入生成预期假设和计划。
- 低风险动作自动进入 Task Center。
- Profiler 动作必须等待确认。
- 拒绝任意 Shell 和未注册能力。
- exact connection 不可用时 fail closed。
- 每个真实动作生成唯一 run_id。
- Evidence 只能引用当前用户和当前 Session 的 run。
- 报告可以重新生成且版本递增。
- 记忆候选包含 session、报告和 run 来源。

### 13.3 回归测试

- 连接工作区、终端、文件、监控和人工 Arthas 控制台继续可用。
- 任务中心现有任务定义和新调度链继续可用。
- 工具包上传、校验、分发和运行前检查继续可用。
- 模型配置统一通过 Model Gateway。
- 删除旧 API 后前端不再发起对应请求。

## 14. 验收标准

本阶段完成时必须满足：

- [ ] 用户从当前连接进入智能诊断工作台。
- [ ] 输入 CPU 高问题后生成结构化问题分析。
- [ ] 生成包含 JVM、线程、GC 和可选 Profiler 的诊断计划。
- [ ] 低风险动作自动执行，高成本动作等待确认。
- [ ] 所有真实动作产生 `task_logs.id` 和步骤记录。
- [ ] 工作台实时显示执行状态、Evidence 和产物。
- [ ] 报告只引用真实 Evidence，并支持重新生成。
- [ ] 服务名存在时可以生成记忆候选。
- [ ] 废弃表、字段、API、DDL 和兼容代码已删除。
- [ ] 数据库可从空目录重新初始化。
- [ ] 不存在旧调度、旧 AI Chat 和工具分发双轨。
- [ ] 定向测试、数据库结构测试和相关聚合测试通过。

## 15. 实施拆分建议

1. 数据库权威结构与废弃表删除。
2. 旧 API、旧模块和前端请求清理。
3. Task Center 增加 Agent 运行关联字段。
4. CPU 高问题分析与计划模板。
5. SafetyGate 自动执行和人工确认策略。
6. 真实 Arthas/Profiler 纵向执行。
7. Evidence、报告和记忆候选闭环。
8. 工作台状态、进度和报告交互完善。
9. 全量回归与文档同步。
