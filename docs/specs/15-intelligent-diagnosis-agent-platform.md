# K8s Arthas 智能诊断平台 — 全链路智能诊断 Agent 平台设计

> 面向 Kubernetes 的全链路智能诊断与运维分析平台，通过 Diagnosis Agent Harness、诊断角色框架、Model Gateway、诊断 Skill、MCP 与受控平台工具，完成从问题描述、上下文解析、诊断计划、安全执行、Evidence 归集到版本化报告和知识候选的闭环；Java/JVM 与 Arthas 是平台的差异化核心能力，但不是唯一诊断域。

**文档版本**: v2.0
**创建日期**: 2026-06-26
**状态**: 当前权威
**优先级**: **P0/P1**
**权威位置**: [`docs/specs/15-intelligent-diagnosis-agent-platform.md`](15-intelligent-diagnosis-agent-platform.md)

---

> **MVP 阶段范围（2026-07-25）**：当前建设以 [`MVP_ARCHITECTURE.md`](../MVP_ARCHITECTURE.md) 与 [`specs/release-baseline.md`](release-baseline.md) 为权威。MVP 采用**单编排器**（确定性单 Agent / builtin runtime），不引入多智能体；Diagnosis Role 并行委派、协作组、incident 跨 scope 协作属 P1+ 非目标。本文 [§3.5](15-intelligent-diagnosis-agent-platform.md#35-diagnosis-role-framework-与-model-gateway) “P0 按确定性规则顺序路由，P1 再引入并行角色委派” 即此意。live MCP 默认启用、完整知识图谱、记忆自动晋升等均不在 MVP 范围，详见 [`MVP_ARCHITECTURE.md`](../MVP_ARCHITECTURE.md) [§2.3](15-intelligent-diagnosis-agent-platform.md#23-agent-facing-capability-reference) / [§6](15-intelligent-diagnosis-agent-platform.md#6-mcp-与平台能力消费边界)。

## 怎样复核一次诊断

| 问题 | 先查哪份记录 | 判断边界 |
|---|---|---|
| 诊断是否指向正确服务 | 会话范围、目标快照、版本和时间窗口 | 名称相同不能证明实例相同 |
| 哪些动作真的执行过 | 已确认动作、运行编号、执行终态、工件摘要 | 计划或模型消息不能代替运行记录 |
| 哪些结论可以采信 | 原始证据、相反信号、未决项与报告版本 | 样本不足时保留假设，不确认根因 |
| 处置是否有效 | 外部变更引用、[Pod 复测](../references/incident-review.md)、[服务复测](../references/service-review.md) | 服务恢复与 JVM 信号消退分别评估 |

当前交付边界见[单实例架构](../MVP_ARCHITECTURE.md)。下文包括目标态的能力消费、记忆、页面和接口设计。调用方以[已注册接口](07-api-design.md)为起点。角色运行时的实际验收见[单角色记录](../release/agentscope-single-role-completion-audit.md)。

## 术语决策：DiagnosisRole 与 Delegation Task

平台不再使用 Expert/专家作为领域本体，统一采用以下目标命名：

| 待删除对象 / 迁移来源 | 目标术语 |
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

`DiagnosisRole` 表达 JVM、CPU、线程、日志、Kubernetes 等内部专业诊断职责；`agent_delegation_tasks` 只记录 Coordinator 向角色委派分析任务的生命周期。表中的旧命名仅记录待删除对象与迁移来源，不提供兼容层，也不作为新设计依据。

---

## 0. 权威定位与职责边界

### 0.1 平台定位

本文是**唯一的产品级 Agent 平台权威**，定义产品 Agent 主线、诊断域契约、推理与证据边界、报告版本和知识候选闭环。

平台覆盖以下稳定诊断域：

| 诊断域 | 目标范围 | 差异化说明 |
|---|---|---|
| Java/JVM | 线程、内存、GC、类加载、运行时行为、JFR、Dump | Arthas 与 JVM 深诊断是平台差异化核心 |
| 日志 | Pod 日志、应用日志、错误统计、trace 关联 | 作为问题理解和 Evidence 来源 |
| Kubernetes 资源与事件 | workload、Pod、node、资源状态、events、发布与重启上下文 | 用于运行环境定位和影响面判断 |
| 系统资源 | CPU、内存、磁盘、网络、进程与 cgroup | 支撑节点和容器层分析 |
| 应用性能 | 慢请求、热点方法、依赖耗时、吞吐和采样产物 | 连接业务症状与运行时证据 |
| 巡检与运维分析 | 健康巡检、变更影响、故障复盘、运维检查 | 必须通过受控平台工具和审计链路执行 |

### 0.2 文档职责边界

- 本文负责 `DiagnosisScope`、Diagnosis Agent Harness、Diagnosis Role Framework、Model Gateway、问题理解、上下文组装、诊断角色路由、计划/动作契约、Evidence、报告、案例和文件记忆候选。
- [`01-system-overview.md`](01-system-overview.md) 只负责平台总览、用户、模块和阶段边界。
- [`03-diagnosis-center.md`](03-diagnosis-center.md) 只负责高级人工诊断工作台、场景执行、诊断工具回退、结果、产物、报告展示和执行历史。
- [`12-skill-registry-workflow-engine-gateway.md`](12-skill-registry-workflow-engine-gateway.md) 只负责 Skill、Workflow DSL、Capability Gateway、SafetyGate 集成和 Task Center 执行交接。
- [`06-data-model.md`](06-data-model.md)、[`07-api-design.md`](07-api-design.md)、[`09-security-audit.md`](09-security-audit.md) 分别承载数据库、通用 API 与安全审计约束；冲突时本文的产品 Agent 语义优先，后续再同步对应专项文档。

### 0.3 核心用户

| 用户 | 核心诉求 |
|---|---|
| Java 后端开发 | 定位慢接口、CPU 高、线程阻塞、类加载异常、线上行为差异 |
| SRE / 运维 | 快速判断 workload、Pod、node、JVM、日志、资源、网络和事件是否异常 |
| 性能工程师 | 复盘应用性能与系统资源问题，沉淀诊断路径和优化建议 |
| 团队负责人 | 将专业诊断经验沉淀为可复用 Skill 和服务级知识资产 |

### 0.4 不做什么

| 不做 | 原因 |
|---|---|
| 无边界的通用数字人平台 | 产品 Agent 必须服务于 Kubernetes 诊断与运维分析闭环 |
| 任意 MCP 工具市场 | 风险不可控；能力必须与受支持诊断域、授权和 Evidence 契约关联 |
| 任意命令自由执行 Agent | 容易绕过权限、审计和风险确认 |
| 通用低代码编排平台 | 当前价值不在编排复杂度，而在诊断经验、执行治理和证据闭环产品化 |

### 0.5 要做什么

| 要做 | 说明 |
|---|---|
| Diagnosis Agent Harness | 将问题理解、上下文组装、诊断角色路由、计划、安全执行、Evidence 和报告组织为白盒闭环 |
| Diagnosis Role Framework | 以诊断角色职责和能力白名单协作，不把角色实现暴露成多个产品入口 |
| Model Gateway | 统一模型选择、调用、降级和输出校验；模型只产生推理，不直接产生运行事实 |
| 诊断 Skill Library | 将 JVM、日志、Kubernetes、系统资源、应用性能和巡检分析经验沉淀为受治理 Skill |
| Capability Gateway | 只暴露受控平台工具，统一授权、可用性过滤、审计、超时和风险确认 |
| Service Memory | 以 `data/memory/` 文件沉淀服务画像、历史问题和有效路径，Agent 只写候选 |
| 版本化报告闭环 | 每次正式诊断记录过程、事实、推理、未决项、建议、案例和可沉淀记忆 |

---

## 1. 总体架构

### 1.1 架构图

```text
┌─────────────────────────────────────────────────────────────────────────────┐
│                              交互层                                          │
│  Agent 工作台 / 诊断中心 / Skill 管理 / MCP 管理 / 服务记忆 / 报告与案例      │
└─────────────────────────────────────────────────────────────────────────────┘
                                      │
                                      ▼
┌─────────────────────────────────────────────────────────────────────────────┐
│                Diagnosis Agent Harness + Diagnosis Role Framework           │
│  问题理解 │ 上下文组装 │ 诊断角色路由 │ 计划 │ Evidence │ 版本化报告 │ 记忆候选   │
└─────────────────────────────────────────────────────────────────────────────┘
                                      │
                                      ▼
┌─────────────────────────────────────────────────────────────────────────────┐
│                    Model Gateway + 诊断能力治理层                            │
│  Model Routing │ Skill Registry │ Workflow Engine │ Capability Gateway         │
└─────────────────────────────────────────────────────────────────────────────┘
                                      │
                                      ▼
┌─────────────────────────────────────────────────────────────────────────────┐
│                             工具执行层                                       │
│  Arthas │ Logs │ Kubernetes Resources/Events │ System │ APM │ Inspection Tools │
└─────────────────────────────────────────────────────────────────────────────┘
                                      │
                                      ▼
┌─────────────────────────────────────────────────────────────────────────────┐
│                              数据层                                          │
│  task_logs.id（对外 run_id）│ Evidence │ versioned reports │ cases │ data/memory │ config │
└─────────────────────────────────────────────────────────────────────────────┘
```

### 1.2 与现有系统关系

| 现有模块 | 在本设计中的角色 |
|---|---|
| 连接中心 | 提供集群、workload、Pod、容器、Arthas 连接和运行快照 |
| 诊断中心 | 提供高级人工诊断、Agent 失败回退、场景执行、结果与历史展示 |
| Skill Registry | 管理多诊断域 Skill 的导入、校验、发布和版本 |
| Workflow Engine | 执行诊断 Skill 步骤，记录步骤结果 |
| Capability Gateway | 提供能力注册、授权、可用性过滤、SafetyGate 和 Task Center 执行交接 |
| MCP Proxy / MCP Server | 暴露受控诊断工具，不暴露任意命令能力 |
| `task_logs` | 以 `run_id` 统一记录正式执行事实、过程、结果和产物索引 |

---

## 2. 核心抽象

### 2.1 DiagnosisScope

`DiagnosisScope` 是平台核心对象，也是一次会话、计划、执行、Evidence、报告和案例共同引用的稳定诊断范围，不等同于临时连接、Pod 或 Arthas 会话。

| `scope_type` | 稳定标识 | 运行时解析规则 |
|---|---|---|
| `service` | `cluster_name + namespace + service_name` | 每次正式执行前解析当前 Ready Pods；不得长期绑定旧 Pod |
| `workload` | `cluster_name + namespace + workload_kind + workload_name` | 每次正式执行前解析当前 Pods 和版本/副本状态 |
| `pod` | `cluster_name + namespace + pod_name` | 适合单实例问题；报告记录 Pod UID 和容器快照 |
| `node` | `cluster_name + node_name` | 解析节点资源、事件和关联 Pods |
| `cluster` | `cluster_name` | 用于集群级资源、事件和巡检分析 |
| `incident` | `incident_id + related_scopes[]` | 聚合多个 service/workload/pod/node/cluster 范围的故障上下文 |

稳定 scope 包括 `service`、`workload`、`pod`、`node`、`cluster` 和 `incident`。其中 `service` 与 `workload` 必须在运行时解析当前 Pods；Pod 重建、扩缩容或滚动发布不能使会话、报告或记忆绑定到失效实例。

#### 2.1.1 Scope Workspace Contract

每个 scope 都使用同一工作台契约：稳定标识、Scope Profile、实时 context、能力就绪状态、会话/计划、Evidence、报告和知识候选。不同 scope 只改变上下文解析器与可用能力，不改变产品 Agent 主线。

| Workspace | Profile / context contract | P0 能力基线 |
|---|---|---|
| `service` workspace | 服务标签、依赖、发布信息、当前 Pods、日志、应用性能；Java 服务追加 JDK/JVM/Arthas 画像 | baseline logs + app performance；Java/JVM 深诊断 |
| `workload` workspace | workload kind/spec、版本、副本、发布状态、当前 Pods、容器与运行时；支持 non-Java workload | baseline Kubernetes resources/events、logs、system/application context |
| `pod` workspace | Pod UID、容器、重启、资源、events、日志、进程/运行时快照；长期知识回挂稳定父 scope | baseline logs、resources/events、system resources |
| `node` workspace | node conditions、pressure、system resources、events、关联 workloads/Pods | baseline system resources、Kubernetes resources/events、inspection |
| `cluster` workspace | namespaces、workloads、nodes、资源/事件趋势、策略和能力可用性 | baseline Kubernetes resources/events、inspection/operations analysis |
| `incident` workspace | related scopes、时间线、影响面、变更、Evidence、报告版本和处置状态 | 跨 scope 关联分析与运维复盘 |

non-Java workload 不要求 Java PID 或 Arthas 连接；Harness 根据 runtime profile 选择日志、Kubernetes、系统资源、应用性能或巡检能力。Java/JVM 与 Arthas 是 P0 的 deepest Java/JVM and Arthas specialization，而不是所有 scope 的前置条件。

#### 2.1.2 Java Service：差异化 P0 专项

Java Service 是 `service` workspace 下的差异化 P0 专项对象，用于承载最深入的 JVM/Arthas 画像、Skill 偏好和服务记忆；它不替代 `DiagnosisScope` 的平台核心地位。

`service_name` 是诊断记忆和知识沉淀的主键，建议取值优先级：

1. 用户手动绑定的服务名。
2. Kubernetes `app` / `app.kubernetes.io/name` / `service` 标签。
3. Deployment / StatefulSet 名称。
4. Pod 名称裁剪后的工作负载名。

### 2.2 Scope Profile / Application Profile

Scope Profile 描述稳定范围的长期上下文；Application Profile 是 service/workload scope 的应用层扩展。P0 继续兼容现有 Java 服务文件结构，同时为其他 scope 保留同构 profile/context 接口。

| 类型 | 示例 |
|---|---|
| 基础标识 | `scope_type`、scope key、cluster、namespace、labels/UID |
| Kubernetes 上下文 | workload spec、Pod selectors、node、资源、events、版本/副本状态 |
| 通用运行时 | 容器、进程、启动参数、日志位置、健康检查、应用性能入口 |
| Java 专项 | JDK 版本、Spring Boot 版本、GC 类型、JVM 参数、Arthas 连接要求 |
| 代码结构 | 主包名前缀、核心 Controller、Service、DAO、Mapper |
| 关键组件 | 线程池名称、数据源、Redis、MQ、HTTP 客户端 |
| 业务入口 | 常见慢接口、核心任务、定时任务、消息消费入口 |
| 推荐能力 | 当前 scope 常用能力；service 的 `PROFILE.yaml.skill_refs` 按名称绑定 Skill Registry，Java 服务可追加 JVM Diagnosis Skill 集合 |

### 2.3 Agent-facing Capability Reference

Agent 通过 `skill_refs` / `skill_cards` / 只读 SkillViewer 消费授权 instruction asset，通过 12 号文档治理并发布的 capability reference 提交执行建议；它不拥有 Skill 导入、校验、发布、Workflow DSL 或 Gateway 实现。JVM Diagnosis Skill 是差异化能力，但与日志、Kubernetes、系统资源、应用性能和巡检能力使用同一执行消费契约。

每个 capability reference 至少包含：

| 字段 | 说明 |
|---|---|
| `capability_id` / `version` | 已发布能力和不可变版本 |
| `diagnosis_domains` / `scope_types` | 适用诊断域与 scope |
| `risk_level` | 风险等级 |
| `prerequisites` / `availability` | 目标环境、连接、运行时和分发前置条件 |
| `parameters_schema` | DiagnosisAction 参数契约 |
| `evidence_expectations` | 预期 facts、artifacts 和 source refs |
| `handoff` | Capability Gateway / SafetyGate / Task Center 交接元数据 |

### 2.4 MCP Capability Reference

MCP 在本系统中是工具协议层，不是能力中心。Agent 只消费 12 号文档提供的 MCP capability view，并将调用表达为 `DiagnosisAction`；注册、白名单、授权、可用性和审计由 12 号文档定义。

P0 只暴露与受支持诊断域相关的白名单工具：

| Tool | 说明 |
|---|---|
| `execute_arthas` | 执行白名单 Arthas 命令 |
| `jvm_dashboard` | 获取 JVM 运行概览 |
| `thread_top` / `thread_stack` | 获取 CPU 高线程和线程栈 |
| `trace_method` | trace 指定方法 |
| `watch_method` | watch 指定表达式 |
| `pod_metrics` | 获取 Pod CPU / 内存 / 进程快照 |
| `pod_status` | 获取 Kubernetes Pod 状态 |
| `logs.search` | 查询受控日志范围并返回可追踪结果 |
| `system.get_snapshot` | 获取节点或容器系统资源快照 |
| `diagnosis.run_skill` | 执行已发布 JVM Diagnosis Skill |

### 2.5 Scope Memory

Scope Memory 按稳定 `DiagnosisScope` 沉淀诊断知识。P0 保留 `service_name` 文件记忆作为成熟实现；workload/node/cluster/incident 先保存 profile、报告、案例和候选索引，后续按同一文件权威原则扩展 confirmed memory。Pod 只保存运行快照，稳定知识回挂 service/workload/node 或 incident。

记忆不是让 Agent 自由写入长期知识，而是分层受控进化：

| 层级 | 内容 | 写入方式 | 是否参与后续推荐 |
|---|---|---|---|
| 临时记忆 | 当前会话、当前诊断上下文 | 自动 | 仅当前会话 |
| 候选记忆 | Agent 从报告中提取的经验 | 自动生成 | 低权重，可展示待确认 |
| 稳定记忆 | 多次验证且经人工确认的知识 | 人工审核确认 | 高权重参与推荐 |

---

## 3. Diagnosis Agent Harness 与领域契约

### 3.1 标准流程

```text
用户描述问题
  ↓
解析 DiagnosisScope 和当前运行上下文
  ↓
加载 Scope Profile、实时 context 与可用记忆/案例
  ↓
Diagnosis Agent Harness 完成问题理解和上下文组装
  ↓
Diagnosis Role Framework 完成诊断角色路由并形成 DiagnosisPlan
  ↓
用户确认风险和参数
  ↓
通过 SafetyGate 和 Capability Gateway 交接 Task Center 执行 DiagnosisAction
  ↓
写入 task_logs.id（对外字段名为 run_id）、步骤事实、产物和 Evidence
  ↓
Model Gateway 参与推理，ReportWriter 生成版本化诊断报告
  ↓
提取 memory_candidates
  ↓
用户确认或后续多次命中后沉淀为稳定记忆
```

### 3.2 CPU 高示例

当用户输入：

```text
order-service CPU 又高了，帮我看下。
```

Agent 行为：

1. 识别 `service_name=order-service`。
2. 查询该服务历史 CPU 高记忆。
3. 发现历史上 `OrderCalculateService.calculate()` 多次造成 CPU 高。
4. 推荐优先执行 `cpu-high-thread-stack-trace` Skill。
5. 先执行 `dashboard` 和 `thread -n 5`。
6. 如果命中相同线程栈，再建议 trace 相关方法。
7. 生成报告，并产生候选记忆。

报告示例：

```json
{
  "service_name": "order-service",
  "symptom_type": "cpu_high",
  "root_cause": "CPU 主要消耗在 OrderCalculateService.calculate() 的规则循环中",
  "evidence": [
    "thread -n 5 显示 worker-17 CPU 占用 86%",
    "stack 显示热点方法为 com.example.order.OrderCalculateService.calculate",
    "历史记忆显示该方法曾在大促流量下出现相同问题"
  ],
  "recommendation": "优先检查规则数量和缓存命中率，必要时对 calculate() 增加短时 trace"
}
```

### 3.3 诊断本体模型

Agent 诊断必须先把用户自然语言问题落到稳定的诊断本体上，再决定调用 Skill、MCP、Arthas 或 K8s 工具。P0 不追求复杂知识图谱，先把诊断过程约束成可审计、可回放、可沉淀的对象链。

| 本体对象 | 说明 | P0 落地 |
|---|---|---|
| `DiagnosisScope` | 平台长期诊断对象，覆盖 service/workload/pod/node/cluster/incident。 | session/report/case scope envelope |
| `RuntimeProfile` | 当前 scope 的应用、运行时、Kubernetes、系统和能力上下文；Java Service 是深度专项。 | Scope Profile + runtime context |
| `ProblemStatement` | 用户原始问题，保留原文、时间、操作者和当前页面上下文。 | Agent session 输入 |
| `Symptom` | 问题表象，如 CPU 高、慢接口、GC 异常、线程阻塞、内存上涨。 | Agent 结构化分析结果 |
| `DiagnosisIntent` | 用户想达成的诊断目标，如定位根因、快速止血、采样证据、生成报告。 | 计划前置字段 |
| `Hypothesis` | Agent 对可能原因的候选判断，必须标注置信度和所需证据。 | 诊断计划中的假设列表 |
| `DiagnosisPlan` | 面向假设的执行计划，包含步骤、工具、风险、前置条件和回滚策略。 | Agent 返回并前端展示 |
| `DiagnosisAction` | 一次受控能力调用，包含来源、参数、目标、风险、预期 Evidence 和执行策略。 | `task_logs` / `step_logs` |
| `Evidence` | 由执行事实、采样文件、指标/日志/资源快照、案例命中和用户反馈形成的可追踪证据。 | `task_logs.id` + `evidence/{run_id}.json` |
| `DiagnosisReport` | 证据驱动、版本化的结论、置信度、建议、未决项和下一步动作。 | versioned JSON / Markdown |
| `MemoryCandidate` | 可沉淀的经验候选，不直接进入稳定记忆。 | `CANDIDATES.md` |

#### 3.3.1 本体 Schema：实体、属性与关系

P0 采用**轻量领域本体 + 进程内图索引**，不引入图数据库。权威定义保存在 [`data/config/agents/diagnosis/ontology.json`](../../data/config/agents/diagnosis/ontology.json)，运行时由 `OntologyClassifier` 只读加载；数据库继续保存运行事实、报告和案例，`data/memory/` 继续保存服务画像与确认记忆。

核心实体及其权威标识如下：

| 实体类型 | 权威标识 | 关键属性 | 说明 |
|---|---|---|---|
| `Scope` | `DiagnosisScope.stable_key()` | `scope_type`、cluster、namespace、service/workload/pod/node/incident 标识 | 所有诊断关系的稳定锚点 |
| `RuntimeTarget` | 本次解析快照摘要 | pod、container、java_pid、connection 状态 | 易变对象，只属于本次执行上下文 |
| `Symptom` | `symptom_type` | `confidence`、`signals`、`domain` | CPU 高、慢请求、GC、内存、线程、日志、K8s、节点、巡检等 |
| `Intent` | `intent_type` | `confidence`、`operation`、`requires_execution` | 根因定位、证据采集、状态查询、报告生成、优化建议 |
| `Constraint` | 会话内稳定摘要 | 时间范围、风险上限、只读要求、禁止重启、确认要求 | 约束 Planner 和 SafetyGate |
| `Hypothesis` | `hypothesis_id` | `title`、`confidence`、`required_evidence` | 可验证、可证伪的根因假设 |
| `Capability` | `source:source_id@revision` | source、risk、scope、parameters、evidence expectations | Skill、MCP、平台工具统一后的受控能力视图 |
| `SkillAsset` | `immutable_id@version` | package digest、instructions、resources、provenance | 标准 Skill 完整资产，不等同于可执行能力 |
| `McpTool` | `registration_id:tool_name@revision` | transport、scope binding、tool schema、health、allowlist | MCP 工具的受控注册视图 |
| `Evidence` | `evidence_id` | run_id、source_ref、scope snapshot、target snapshot、integrity | 诊断事实的唯一依据 |
| `DiagnosisCase` | `diagnosis_cases.id` | scope/applicability、症状、根因、方案、Evidence runs | 已审核的情景记忆 |
| `SemanticMemory` | 文件路径 + 内容摘要 | scope_key、status、tags、evidence refs、updated_at | `MEMORY.md` 中已确认的长期知识 |
| `DiagnosisReport` | `report_id@version` | facts、inferences、root causes、recommendations、unresolved | 本次诊断结论载体 |

关系必须使用固定类型，禁止让模型自由发明关系名：

| 关系 | 起点 → 终点 | 用途 |
|---|---|---|
| `observed_on` | `Symptom → Scope` | 表达问题发生在哪个稳定对象上 |
| `resolved_to` | `Scope → RuntimeTarget` | 记录本次动态解析到的 Pod/连接，不改变稳定 scope |
| `requests` | `ProblemStatement → Intent` | 表达用户想完成的操作目标 |
| `indicates` | `Symptom → Hypothesis` | 从症状生成待验证假设 |
| `requires_evidence` | `Hypothesis → EvidenceType` | 约束计划必须收集的证据 |
| `can_use` | `Hypothesis → Capability` | Planner 的候选能力集合 |
| `provided_by` | `Capability → SkillAsset/McpTool` | 追踪能力来源与版本 |
| `applies_to` | `SkillAsset/McpTool/DiagnosisCase/SemanticMemory → Scope/Symptom` | 过滤适用范围 |
| `supports` / `contradicts` | `Evidence → Hypothesis` | 形成可解释归因 |
| `derived_from` | `Report/Case/MemoryCandidate → Evidence/Report` | 保证知识可追溯 |
| `promoted_to` | `MemoryCandidate → SemanticMemory` | 表达审核后晋升，不允许自动覆盖长期记忆 |
| `similar_to` | `ProblemStatement → DiagnosisCase/SemanticMemory` | 表达检索命中，只作为上下文，不作为本次事实 |

#### 3.3.2 本体配置与运行时边界

`ontology.json` 只保存声明式定义：症状词表、意图词表、领域、默认假设、证据类型和推荐 capability references；不得保存命令、脚本、凭据、MCP client、数据库句柄或可执行回调。配置加载失败时必须 fail closed 到 `unknown` 症状、`root_cause_analysis` 意图和低风险快照建议。

运行时由 `OntologyGraphBuilder` 将本体分类、当前服务画像、短期会话摘要、已确认语义记忆和按当前症状过滤后的情景案例编译为有界图索引，挂载到 `ContextBundle.retrieved_context.ontology_graph`。图索引只保存实体 ID、受控属性、内容摘要和关系，不保存原始问题、记忆正文、命令、凭据或连接句柄，也不作为 Evidence 事实来源。

```json
{
  "schema_version": "1.0",
  "symptoms": [
    {
      "type": "cpu_high",
      "domain": "jvm_performance",
      "confidence": 85,
      "signals": ["cpu", "load"],
      "required_evidence": ["jvm_overview", "top_cpu_threads", "thread_stacks", "gc_summary", "cpu_profile"],
      "capability_refs": [
        {"source": "mcp_tool", "reference_id": "jvm_dashboard", "evidence_expectation": "jvm_overview", "risk_level": "low"}
      ]
    }
  ],
  "intents": [
    {"type": "root_cause_analysis", "operation": "diagnose", "requires_execution": true, "confidence": 85},
    {"type": "evidence_collection", "operation": "collect", "requires_execution": true, "confidence": 92},
    {"type": "status_query", "operation": "query", "requires_execution": false, "confidence": 90},
    {"type": "report_generation", "operation": "report", "requires_execution": false, "confidence": 90},
    {"type": "remediation_advice", "operation": "recommend", "requires_execution": false, "confidence": 88}
  ]
}
```

#### 3.3.3 自然语言意图识别流程

```text
用户消息 + 当前页面 scope + 会话短期记忆
  ↓ 安全清洗、服务名/时间范围/风险约束抽取
ProblemStatement
  ↓ OntologyClassifier：词典/规则优先，模型仅可补充 inference
Symptom + DiagnosisIntent + Constraint[] + matched_concepts + capability_refs
  ↓ KnowledgeContextLoader
服务画像 + confirmed MEMORY + 已审核 scope case + 历史会话摘要
  ↓ 关系扩展：indicates / requires_evidence / applies_to / similar_to
Hypothesis[] + ontology capability hints + service skill_refs + missing_context
  ↓ DiagnosisPlanner
DiagnosisPlan / need_action / need_confirmation
```

识别优先级为：显式操作词 > 当前页面动作 > 症状语义 > 默认根因分析。一个请求只能有一个主意图，可附带 `secondary_intents`；例如“分析 CPU 高并生成报告”的主意图是 `root_cause_analysis`，次意图是 `report_generation`。模型不得直接输出可执行命令，只能返回本体允许的枚举、约束和候选关系。

能力选择优先级固定为：诊断角色显式且合法的 `capability_requests` > `ontology.json.capability_refs` > `ontology_graph` 的 `can_use` 关系 > 当前服务 `PROFILE.yaml.skill_refs`。当角色没有提出能力请求时，Planner 才使用本体图与服务画像补全计划；所有引用仍必须由 `CapabilityRegistry` 解析为当前用户、当前 scope 下可用的 `CapabilityOption`，再经过参数 Schema、revision digest、风险确认、SafetyGate 和 Task Center。`capability_refs` 和图关系只是声明式提示，不能直接执行。

诊断角色配置必须区分协议工具和平台能力：`mcp_tool_refs` 只填写 [`services/mcp_server.py`](../../services/mcp_server.py) 已注册的真实 MCP tool name，例如 `trace_method`、`jvm_dashboard`、`pod_status`；`tool_refs` 只保留平台工具或 Task Center capability reference。两者不得用同一逻辑名称重复表达。

#### 3.3.4 记忆与诊断联动逻辑

| 记忆类型 | 权威来源 | 装载时机 | 推理权重 | 写入规则 |
|---|---|---|---|---|
| 短期记忆 | `agent_events` 最近事件摘要 | 每轮会话 | 中 | 自动、有界、可丢弃 |
| 情景记忆 | 已审核 `diagnosis_cases`，按 `scope_key/applicability` 过滤 | 计划前 | 中 | 报告人工晋升为案例 |
| 语义记忆 | `data/memory/.../MEMORY.md` 与已确认 `PROFILE.yaml` | 计划前 | 高 | 人工确认后写入 |
| 候选记忆 | `CANDIDATES.md` | 仅审核 UI | 不参与自动计划 | Agent 只能追加候选 |

联动规则：

1. `ContextAssembler` 先加载短期记忆，再由 `KnowledgeContextLoader` 加载当前 scope 的画像、语义记忆和情景记忆。
2. 案例或记忆命中只创建 `similar_to/applies_to` 关系，不能直接创建 `supports` Evidence 关系。
3. Planner 可用命中结果调整假设排序和推荐 Skill/MCP，但正式结论仍要求本次 `run_id` 对应 Evidence。
4. 报告生成后，`MemoryCandidateExtractor` 只能从有 Evidence 引用的 root cause/recommendation 提取候选；未决项、模型原始输出和大文本日志不能进入长期记忆。
5. 用户确认、否定或修正写入 `FEEDBACK.md`；否定记录作为反例，降低相同记忆或案例的后续排序。

情景案例装载至少经过 `owner + published + stable scope/applicability` 过滤，并继续按当前 Ontology `symptom.type` 过滤；没有症状标签的通用案例才允许作为弱关联上下文。短期事件只进入本轮 `ContextBundle` 和图索引，语义记忆正文仍由 `data/memory/` 文件权威保存，案例内容不能替代本次 Evidence。

#### 3.3.5 模块落点

| 模块 | 代码落点 | 职责 |
|---|---|---|
| 本体配置 | [`data/config/agents/diagnosis/ontology.json`](../../data/config/agents/diagnosis/ontology.json) | 实体/关系枚举、症状与意图词表、证据要求 |
| 本体分类 | [`services/agent_harness/ontology_classifier.py`](../../services/agent_harness/ontology_classifier.py) | 自然语言到 symptom/intent/constraints/matched concepts/capability refs |
| 问题理解 | [`services/agent_harness/problem_analyzer.py`](../../services/agent_harness/problem_analyzer.py) | scope 解析、调用本体分类器、生成初始假设 |
| 知识装载 | [`services/agent_harness/knowledge_context_loader.py`](../../services/agent_harness/knowledge_context_loader.py) | 文件画像/确认记忆/已审核案例的安全只读加载 |
| 本体图索引 | [`services/agent_harness/ontology_graph.py`](../../services/agent_harness/ontology_graph.py) | 编译实体、关系、记忆关联和能力提示；有界、可重建、不持久化运行事实 |
| 上下文组装 | [`services/agent_harness/context_assembler.py`](../../services/agent_harness/context_assembler.py) | 合并短期、情景、语义记忆与运行时目标 |
| 能力关联 | [`services/agent_harness/capability_registry.py`](../../services/agent_harness/capability_registry.py) | 把 Skill/MCP/平台工具映射为 Capability 实体 |
| 证据归因 | [`services/agent_harness/correlation_analyzer.py`](../../services/agent_harness/correlation_analyzer.py) | 生成 supports/contradicts 和未决项 |
| 知识沉淀 | [`services/agent_harness/memory_candidate_extractor.py`](../../services/agent_harness/memory_candidate_extractor.py) | Evidence 驱动候选记忆与审核引用 |

`Evidence` 的最小结构必须区分：

```json
{
  "run_id": "run_20260718_001",
  "facts": [],
  "inferences": [],
  "unresolved_items": [],
  "artifacts": [],
  "source_refs": []
}
```

- `facts` 只接收可回放执行结果、指标、日志、资源/事件快照、文件产物或明确用户反馈。
- `inferences` 保存规则、诊断角色或模型基于事实给出的解释，必须引用输入 Evidence。
- `unresolved_items` 保存证据不足、冲突事实和待补充上下文，不能伪装成结论。
- **模型输出只能作为 inference，不能单独成为 Evidence**；模型复述工具结果也不能替代原始事实引用。
- 每个正式执行都必须可追踪到 `task_logs.id`；API / Evidence 使用同一值作为 `run_id`。没有 `run_id` 的建议只能标记为未执行计划或静态分析。

### 3.4 Diagnosis Agent Harness 决策循环

Diagnosis Agent Harness 是产品级 Agent 主线的白盒编排器，不是“用户问一句就直接调工具”的聊天抽屉。它的最小决策循环如下：

```text
用户问题
  ↓
ProblemUnderstanding：抽取 DiagnosisScope / symptom / intent / constraints
  ↓
ContextAssembler：完成上下文组装，加载 PROFILE.yaml、MEMORY.md、PLAYBOOKS.md、历史案例、日志线索和当前资源状态
  ↓
Diagnosis Role Framework：按症状、范围和能力状态完成诊断角色路由，生成 Hypothesis
  ↓
DiagnosisPlanner：选择 Skill / MCP / 平台工具 / Arthas 能力，生成 DiagnosisPlan 与 DiagnosisAction[]
  ↓
SafetyGate：校验权限、风险等级、参数和用户确认
  ↓
ExecutionHarness：通过 Capability Gateway 向 Task Center 交接正式执行
  ↓
EvidenceRecorder：记录 step_logs、task_logs、evidence 文件
  ↓
Model Gateway：统一模型调用、结构校验和降级，只生成 inference
  ↓
ReportWriter：生成版本化 DiagnosisReport
  ↓
MemoryCandidateExtractor：提取候选记忆，等待审核
```

关键约束：

- 在完成问题理解、上下文组装、诊断角色路由和 `DiagnosisPlanner` 前，不允许直接执行中高风险工具。
- 每个 `Hypothesis` 都必须说明“需要什么证据验证”，避免 Agent 先入为主。
- 所有工具选择必须能追溯到 `Symptom`、`Hypothesis` 或 `Playbook`。
- 用户看到的第一层输出应是“问题理解、诊断假设、执行计划”，而不是马上刷工具日志。
- 如果 scope、实时 context、能力或权限缺失，Agent 先补齐上下文，不让用户手动在 Arthas / K8s / MCP 分组里猜入口。

#### 3.4.1 统一诊断运行编排器

`DiagnosisRunOrchestrator` 是 P0 自动闭环的统一推进器。它不创建第二套任务执行引擎，而是按当前 session 的持久化事件顺序依次调用计划生成、Action 执行、Task Center 状态等待、报告生成和候选记忆提取。所有真实动作仍固定经过 `SafetyGate → Task Center → Evidence`，编排器不能直接执行 Skill、MCP 工具或任意命令。

```text
POST /api/agent/sessions/{session_id}/run
  → DiagnosisPlanningService.ensure_plan()
  → ActionExecutor.advance_current_plan()
  → 等待确认或等待 Task Center run
  → ReportWriter.generate()
  → MemoryCandidateExtractor.append()
  → 返回当前 DiagnosisRunState
```

状态机只描述“下一步该做什么”，运行事实仍以 `agent_events.sequence_no` 为权威，不新增运行状态表：

| 状态 | 含义 | 调用方下一步 |
|---|---|---|
| `planning` | 其他 worker 正在生成当前计划 | 等待后以 `resume` 重放 |
| `executing` | 仍有可推进的计划步骤 | 继续调用 `/run` |
| `waiting_run` | Task Center 已接收任务且仍在运行 | 任务状态变化后以 `task_run_updated` 推进 |
| `need_confirmation` | 当前 Action 需要用户确认 | 调用 action confirm API，随后以 `confirmation_granted` 推进 |
| `need_action` | 能力、权限、Evidence 或候选记忆存在可恢复缺口 | 按 `required_action` 修复；失败 Action 使用 `retry_failed` 创建新 attempt |
| `reporting` | 报告已生成，候选记忆仍由其他 worker 处理 | 等待后重放 |
| `completed` | Evidence、报告和必要候选记忆均已完成 | 展示结果 |
| `completed_with_gaps` | 已形成报告，但存在明确未决项 | 展示报告并提示补充诊断 |
| `invalidated` | session、scope 或当前计划已失效 | 创建新会话或重新规划 |
| `failed` | 编排器发生受控失败 | 根据 `reason_code` 决定重试或人工回退 |

幂等与并发约束：

- 计划首次生成必须先持久化唯一 `plan_start` claim；失败追加 `plan_failed`，成功追加不可变 `plan` 事件。并发 worker 不得重复调用诊断角色和 Planner。
- Action 自动推进使用持久化 action claim；低风险步骤可连续执行，但遇到 `need_confirmation`、运行中的 `tool_start` 或可恢复缺口必须停止。
- 无 `run_id` 的 `tool_start` claim 超时后必须转换为 `action_claim_reconciliation_required`；只有 `/run` 的 `retry_failed` 请求携带 `reconciliation.action_id` 与 `outcome=not_started` 并持久化 `action_reconciliation_confirmed` 后，才允许创建新 attempt，禁止自动重复外部执行。
- 报告以版本化记录保证幂等；服务 scope 的候选记忆提取先持久化唯一 `memory_candidate_start` claim，失败追加 `memory_candidate_failed`。
- 报告生成先持久化唯一 `report_generation_start` claim；并发 worker 返回 `reporting`，stale lease 先追加配对的 `report_generation_failed`、把旧 `generating` 版本标记为失败，再创建恢复版本。
- 相同 trigger 的重放必须返回当前状态，不得重复创建 Task Center run、Evidence、报告或候选记忆；没有新增事件时 `progressed=false`。
- `/run` 只接受 `start`、`resume`、`retry_failed`、`confirmation_granted`、`task_run_updated` 五种 trigger，不接受客户端覆盖 action 参数或伪造确认结果。

### 3.5 Diagnosis Role Framework 与 Model Gateway

`Diagnosis Role Framework` 定义诊断角色职责、适用诊断域、路由条件、Skill 与工具白名单、风险偏好和合议规则。诊断角色是 Harness 内部协作者，不形成第二套产品 Agent 会话或 API。P0 可按确定性规则顺序路由，P1 再引入并行角色委派任务；任何角色动作仍必须形成 `DiagnosisPlan` / `DiagnosisAction` 并经过 SafetyGate。

`Model Gateway` 是所有模型调用的唯一逻辑边界，负责模型配置解析、路由、超时、重试、降级、结构化输出校验、成本与审计元数据。它不得直接执行平台工具，也不得把模型文本写成 `facts`。无模型可用时，Harness 应保留规则分析、人工工作台回退和 Evidence 报告能力。

### 3.6 版本化诊断报告、诊断案例与知识候选

- 每次报告发布形成不可变 `report_version`；补充 Evidence 或修改推理时创建新版本，不覆盖历史版本。
- 报告明确列出 `facts`、`inferences`、`unresolved_items`、Evidence 引用、建议和执行风险。
- 诊断案例来自已审核报告与 Evidence，可用于相似场景检索，但案例命中本身只作为上下文，不能替代本次执行事实。
- 服务记忆保持 `data/memory/` 文件权威；Agent 只能追加 `MemoryCandidate` 到 `CANDIDATES.md`，不能直接写入 confirmed knowledge。

---

## 4. 服务诊断记忆设计（文件优先简化版）

### 4.1 P0 决策：先用本地文件，不新增记忆表

服务记忆先参考 Claude / WorkBuddy 的本地上下文机制：用可读、可审查、可手工编辑的 Markdown/YAML 文件沉淀服务知识，而不是一开始就设计复杂的 `service_memory_items` 表。

P0 只做三件事：

1. 按 `service_name` 建立本地记忆目录。
2. Agent 诊断前加载该服务的画像、记忆和 Playbook。
3. 诊断结束后生成候选记忆文件，等待用户确认后再合并到稳定记忆。

不在 P0 新增：

- `service_memory_items` 表。
- 复杂置信度演化表。
- 记忆证据关系表。
- 自动晋升稳定记忆的后台任务。

`service_profiles` 也先不作为强制新增表。P0 可将服务画像写入文件；后续如果需要搜索、统计和多用户并发编辑，再把文件内容索引到数据库。

### 4.2 本地目录结构

记忆根目录统一放在 `data/memory/`。用户提到的 `memery` 按语义修正为 `memory`，避免把拼写错误固化到工程目录。

```text
data/
└── memory/
    ├── README.md
    ├── index.json
    ├── services/
    │   └── {cluster_name}/
    │       └── {namespace}/
    │           └── {service_name}/
    │               ├── SERVICE.md
    │               ├── PROFILE.yaml
    │               ├── MEMORY.md
    │               ├── PLAYBOOKS.md
    │               ├── CANDIDATES.md
    │               ├── FEEDBACK.md
    │               └── evidence/
    │                   └── {run_id}.json
    └── shared/
        ├── JVM-BASELINE.md
        └── COMMON-CASES.md
```

目录职责：

| 文件 | 作用 | 写入方式 |
|---|---|---|
| `SERVICE.md` | 服务说明、负责人、业务边界、常见入口 | 人工维护为主 |
| `PROFILE.yaml` | 可机器读取的服务画像，如 cluster、namespace、workload、labels、JDK、GC、包名前缀 | 探测生成草稿，人工确认 |
| `MEMORY.md` | 已确认的稳定服务记忆 | 用户确认后追加或编辑 |
| `PLAYBOOKS.md` | 该服务验证过的诊断路径和推荐 Skill | 人工维护 + Agent 建议 |
| `CANDIDATES.md` | Agent 从诊断报告中提取的候选记忆 | 自动追加，默认不参与推荐 |
| `FEEDBACK.md` | 用户确认、否定、修正记录 | UI 或人工追加 |
| `evidence/{run_id}.json` | 某次诊断的证据索引，引用 `task_logs.id`、案例、Skill、关键输出摘要 | 自动生成 |
| `shared/*.md` | 跨服务通用 JVM 知识和案例模板 | 团队维护 |

### 4.3 文件内容约定

`PROFILE.yaml` 示例：

```yaml
service_name: order-service
cluster_name: prod-k8s
namespace: order
workload_kind: deployment
workload_name: order-service
labels:
  app: order-service
package_prefixes:
  - com.example.order
runtime:
  jdk: "17"
  framework: "Spring Boot"
  gc: "G1"
source: detected
confidence: 70
updated_at: "2026-06-27T10:00:00+08:00"
```

`MEMORY.md` 只保存稳定记忆，格式尽量简单：

```markdown
# order-service Memory

## CPU 高：规则计算热点

- status: confirmed
- symptom_type: cpu_high
- evidence_runs: [run_20260626_001, run_20260618_004]
- evidence_cases: [case_cpu_rule_loop]
- related_skills: [cpu-high-thread-stack-trace]
- updated_at: 2026-06-27

历史上 CPU 高多次集中在 `OrderCalculateService.calculate()`。
优先执行 `thread -n 5`，再对相关方法做短时 `trace`。
```

`CANDIDATES.md` 保存待确认内容，不直接进入 Agent 高权重上下文：

```markdown
# Candidate Memory

## 2026-06-27 run_20260627_001

- symptom_type: slow_request
- confidence: 45
- evidence_runs: [run_20260627_001]
- suggested_action: confirm-or-reject

Agent 观察到慢请求可能与 `pricing-worker` 线程池排队有关，需要人工确认。
```

`evidence/{run_id}.json` 只保存索引和摘要，不保存大文本输出：

```json
{
  "run_id": "run_20260627_001",
  "task_log_id": "run_20260627_001",
  "service_name": "order-service",
  "pod_name": "order-service-7cc5",
  "skill_ids": ["cpu-high-thread-stack-trace"],
  "case_ids": ["case_cpu_rule_loop"],
  "summary": "thread -n 5 命中 order-worker CPU 热点",
  "artifact_paths": ["data/profiler/thread-order-service-202606271000.txt"]
}
```

### 4.4 读取与写入规则

Agent 每次诊断前按固定顺序加载：

1. `data/memory/services/{cluster}/{namespace}/{service}/PROFILE.yaml`
2. `data/memory/services/{cluster}/{namespace}/{service}/MEMORY.md`
3. `data/memory/services/{cluster}/{namespace}/{service}/PLAYBOOKS.md`
4. `data/memory/shared/JVM-BASELINE.md`
5. 与症状相关的 `diagnosis_cases` / `case_matches` 查询结果

写入规则：

| 场景 | 写入位置 | 是否参与下次推荐 |
|---|---|---|
| 服务画像探测 | `PROFILE.yaml` 草稿字段 | 低权重，需确认 |
| 诊断证据索引 | `evidence/{run_id}.json` | 只作为追溯证据 |
| Agent 提取经验 | `CANDIDATES.md` | 默认不参与或低权重参与 |
| 用户确认有效 | 合并到 `MEMORY.md` | 是 |
| 用户否定 | 写入 `FEEDBACK.md` | 作为反例，避免重复建议 |
| 多服务通用模式 | 提议进入 `diagnosis_cases` | 人工审核后生效 |

### 4.5 与现有表关系

| 现有对象 | P0 使用方式 |
|---|---|
| `task_logs` | 仍是诊断运行事实来源；文件中的 `evidence_runs` 引用它。 |
| `step_logs` | 仍记录每一步命令、输出摘要和状态。 |
| `diagnosis_cases` | 同时支持 `scope_only` 与 `generalized`：服务衍生案例保存 `scope_type/scope_key/scope_json`，只有审核后的通用模式才标记为 `generalized`。 |
| `case_matches` | 记录某次运行命中了哪个通用案例。 |
| `connections` | 只表示当前 Pod/Arthas 连接，不承载长期记忆。 |
| `skill_registry` / `diagnosis_capabilities` | 继续管理 Skill 定义和发布态能力。 |

P0 不新增 `service_memory_items`。如后续需要全文检索、多用户协作、批量审核和统计报表，再在 P1 引入轻量索引表，例如 `memory_file_index`，只保存文件路径、服务名、状态、更新时间和摘要，不重复存储完整记忆正文。

### 4.6 为什么这样更简单

- 文件天然可读，管理员可以直接审阅和修正。
- 文件天然可版本化，后续可以接 GitOps 或导入导出。
- Agent 上下文加载更直接，不需要复杂 ORM 和迁移。
- SQLite 只保留运行事实和审计，避免把长期知识和运行日志混在一起。
- 未来要做搜索和统计时，再把文件建立索引即可，不需要一开始把模型设计过满。

---

## 5. Agent-facing capability consumption contracts

### 5.1 Agent-facing capability requirements

15 号文档只定义 Agent 如何发现、选择和消费已治理能力。Skill 导入/校验/发布、Workflow DSL、MCP/平台工具注册、Capability Gateway 实现、授权/可用性过滤和 SafetyGate 规则统一由 [`12-skill-registry-workflow-engine-gateway.md`](12-skill-registry-workflow-engine-gateway.md) 定义。

Agent-facing capability requirements 至少包含：

| Requirement | Agent consumption contract |
|---|---|
| Identity | `capability_id + version + source_type`，报告可回溯 |
| Applicability | `diagnosis_domains + scope_types + symptom_types` |
| Availability | 当前 scope/target 的 runtime、分发、连接和依赖状态 |
| Parameters | 结构化参数 Schema；禁止自由命令 |
| Risk | 风险、确认要求、禁止项和超时/清理提示 |
| Evidence expectations | 预期 facts、source refs、artifacts 和完成判据 |
| Capability Gateway handoff | 执行来源、source_id、target、params 和审计上下文 |

P0 能力消费视图覆盖：

| 诊断域 | 基线能力 | 差异化深度 |
|---|---|---|
| Java/JVM | dashboard、thread、memory、GC、JFR/Dump | Arthas trace/watch/stack/profiler 等 deepest specialization |
| 日志 | Pod/application logs、错误统计、trace 关联 | 与 JVM/应用性能 Evidence 联动 |
| Kubernetes 资源与事件 | workload/Pod/node 状态、events、rollout/restart | service/workload 动态解析当前 Pods |
| 系统资源 | CPU、内存、磁盘、网络、进程/cgroup | node/container 上下文 |
| 应用性能 | 慢请求、热点、吞吐、依赖耗时、采样 | Java 方法级诊断最深 |
| 巡检与运维分析 | 健康巡检、变更影响、故障复盘 | 跨 scope 计划和报告 |

### 5.2 DiagnosisAction envelope

Harness 只能把能力选择转换为 DiagnosisAction envelope，不解析 Skill 内部 DSL，也不直接调用 MCP/Arthas handler：

```json
{
  "action_id": "act_001",
  "capability_id": "cpu-high-thread-stack-trace",
  "capability_version": "3",
  "scope_type": "service",
  "scope": {
    "cluster_name": "prod-k8s",
    "namespace": "order",
    "service_name": "order-service"
  },
  "target": {"resolution": "runtime"},
  "params": {"top_n": 5},
  "risk_level": "low",
  "evidence_expectations": ["jvm_snapshot", "thread_stack"],
  "execution_policy": "confirm_if_required"
}
```

- `action_id` 是确认、取消、事件和 Evidence 关联键。
- `target.resolution=runtime` 表示 service/workload 在执行前解析当前 Pods。
- Agent 不能把 Markdown 自由文本或模型生成命令写入 action。
- 能力内部步骤由 12 号文档的 Workflow Engine 在 Task Center run context 中执行。

### 5.3 Evidence expectations 与选择约束

- Agent 可根据 Hypothesis、scope context 和 capability metadata 选择能力，但不得改写发布版本、步骤或风险。
- Capability Gateway handoff 返回 `task_logs.id` 对应的 `run_id`、run status、Evidence refs 和 artifacts；这些结果再进入 Harness。
- 模型或诊断角色只能解释 Evidence，不能把 capability 描述、预期输出或模型文本当作运行事实。
- 能力不可用时返回 `unavailable / need_action / needs_confirmation`，Agent 可调整计划或回退 Diagnosis Center。
- 03 号文档负责高级人工参数调整、原始结果/产物展示和历史；15 不拥有该手工工作台。

---

## 6. MCP 与平台能力消费边界

### 6.1 Agent 消费原则

- Agent 不直接连接任意 MCP Server，也不维护 Tool 白名单、注册表或管理 UI。
- MCP、Arthas、日志、Kubernetes、系统资源、应用性能和巡检工具统一表现为已发布 capability reference。
- 所有参数、授权、availability、风险与审计策略来自 12 号文档；15 只构造 DiagnosisAction envelope。
- 任何正式调用都经过 Capability Gateway handoff，并由 Task Center 创建一个 `task_logs.id`，对外作为 `run_id`。

### 6.2 Capability Gateway handoff

```text
DiagnosisPlan / DiagnosisAction
  → Capability Gateway：authorization / availability
  → SafetyGate：allow / ask / deny
  → Task Center：one run + shared run_context
  → Workflow / MCP / platform adapter
  → task_logs.id（对外 run_id）+ Evidence refs + artifacts
  → Diagnosis Agent Harness
```

Harness 不定义 Gateway 实现，不直接选择 handler，也不逐步解释 Workflow DSL。12 号文档是能力治理和执行链的唯一权威。

### 6.3 稳定 scope 与运行时目标解析

长期能力绑定以 DiagnosisScope 为稳定对象：

| Scope | Agent-facing resolution |
|---|---|
| `service` | 按 service labels/workload/profile 解析当前 Ready Pods；Java 服务按需建立或复用 Arthas 连接 |
| `workload` | 按 workload UID/name 解析当前版本、副本和 Pods；支持 non-Java workload |
| `pod` | 使用明确 Pod UID/container 快照；Pod 消失后不得静默漂移 |
| `node` | 解析 node conditions、system resources、events 和关联 Pods |
| `cluster` | 使用集群授权范围内的资源、事件和巡检 adapter |
| `incident` | 对 related scopes 分别解析目标，Evidence 统一回挂 incident timeline |

现有 `connection_id` 仅可作为请求期的一次性 Pod-scope 转换提示，不进入 MCP Token、会话、报告或记忆的持久身份。Task 3 已创建 `scope_type/scope_json/allowed_tools_json/expires_at` 最终字段；service/workload 解析必须记录实际 Pod、container、connection 和版本快照，不能扩大用户权限或跨 scope 漂移。

MCP Token 对 `service/workload` 保存稳定 scope，而不是保存某个 Pod。每次列举工具和调用工具都重新解析当前 Ready Pod，并按 owner、container、allowlist 和 scope binding 选择现有连接；Pod 重启、滚动发布或副本切换后无需重新创建 Token。若当前目标未建立可用连接，则返回结构化 `need_action`，不能把 Token 静默改绑到其他服务或容器。

### 6.4 失败、重连与人工回退

- service/workload 当前目标失效时，Capability Gateway 可在同一稳定 scope 和权限内重新解析；高风险动作必须重新确认。
- 多副本目标必须记录选择策略和实际实例；Evidence 不得混合不同实例而不标识来源。
- availability 或连接恢复失败时返回结构化缺口，不创建伪失败 run，也不降级为直接 shell。
- 用户需要指定实例、修改高级参数或查看原始产物时，回退 [`03-diagnosis-center.md`](03-diagnosis-center.md)。

---

## 7. Agent 配置包与自进化机制

### 7.1 设计目标

参考 OpenOcta / Claw 这类产品中将 Agent 行为拆成多份配置文件的做法，本平台也应把 Diagnosis Agent Harness、诊断角色身份、启动流程、工具边界、记忆策略、用户偏好和自进化规则配置化。

但本平台必须保持定位收敛：配置文件服务于 Kubernetes 全链路诊断与运维分析，并让 **Arthas/JVM 诊断角色持续强化平台差异化能力**。

配置化目标：

- Agent 行为可解释：能看清它为什么这样诊断。
- Agent 能力可维护：工具、Skill、MCP、Prompt 都能版本化。
- Agent 记忆可进化：经验从候选到稳定，有审核、有证据、有回滚。
- Agent 安全可控：高风险 Arthas/MCP 操作不能绕过配置边界。
- Agent 可迁移：一套服务诊断配置可以导入/导出到其他环境。

### 7.2 配置包目录

建议新增 **Agent 配置包** 概念，按平台级、Agent 级、服务级三层组织。

```text
config/
└── agents/
    ├── platform/
    │   ├── BOOT.md
    │   ├── CONFIG.md
    │   ├── TOOLS.md
    │   └── MEMORY_POLICY.md
    ├── jvm-diagnosis/
    │   ├── IDENTITY.md
    │   ├── SOUL.md
    │   ├── BOOTSTRAP.md
    │   ├── SKILLS.md
    │   ├── MCP.md
    │   ├── HEARTBEAT.md
    │   └── USER.md
data/
└── memory/
    └── services/
        └── {cluster_name}/
            └── {namespace}/
                └── {service_name}/
                    ├── SERVICE.md
                    ├── PROFILE.yaml
                    ├── MEMORY.md
                    ├── PLAYBOOKS.md
                    ├── CANDIDATES.md
                    ├── FEEDBACK.md
                    └── evidence/
```

说明：

- `platform/` 是平台全局约束，所有 Agent 共享。
- `jvm-diagnosis/` 是 JVM 诊断角色 Agent 的行为配置。
- `data/memory/services/{cluster_name}/{namespace}/{service_name}/` 是服务级诊断画像和记忆配置的 P0 权威位置，可直接被 Agent 加载，也可作为 GitOps 配置导入。

### 7.3 配置文件职责

| 文件 | 层级 | 作用 |
|---|---|---|
| `BOOT.md` | 平台 | Agent 启动时必须加载的全局规则，如审计、权限、风险确认 |
| `CONFIG.md` | 平台 | 模型、超时、最大步骤数、工具调用限制、记忆阈值 |
| `TOOLS.md` | 平台 | 允许暴露给 Agent 的 Tool / MCP 白名单 |
| `MEMORY_POLICY.md` | 平台 | 候选记忆、稳定记忆、置信度、过期和回滚规则 |
| `IDENTITY.md` | Agent | JVM 诊断角色身份、边界和语气 |
| `SOUL.md` | Agent | 诊断理念：先证据、后结论；先低风险、后高风险 |
| `BOOTSTRAP.md` | Agent | 一次诊断会话的启动流程 |
| `SKILLS.md` | Agent | 可用 JVM Diagnosis Skill 分类与选择规则 |
| `MCP.md` | Agent | 可用 MCP 工具、风险等级、参数要求 |
| `HEARTBEAT.md` | Agent | 长诊断任务、定时观察、记忆复盘的周期策略 |
| `USER.md` | Agent | 用户偏好，如报告格式、语言、风险确认偏好 |
| `SERVICE.md` | 服务 | 服务说明、业务边界、负责人、常见场景 |
| `PROFILE.yaml` | 服务 | 可机器读取的服务画像，P0 直接落本地文件，P1 可建立索引表 |
| `MEMORY.md` | 服务 | 已确认的稳定服务记忆，P0 直接落本地文件 |
| `CANDIDATES.md` | 服务 | Agent 自动提取的候选记忆，需用户确认后才能合并到 `MEMORY.md` |
| `PLAYBOOKS.md` | 服务 | 针对该服务验证过的诊断路径 |
| `FEEDBACK.md` | 服务 | 用户确认、否定、修正记录 |

### 7.4 Agent 工作台与诊断协作组模型

可以参考 WorkBuddy 的“项目工作台”形态，但本平台以 **DiagnosisScope Workspace** 组织上下文、能力和诊断角色协同；服务工作台是 P0 主入口，workload、pod、node、cluster 和 incident 使用同一 scope 契约扩展。

| 工作台对象 | JVM 诊断平台含义 | P0 设计 |
|---|---|---|
| Project / Workspace | 一个 Java 服务的诊断工作台。 | `service_name + cluster_name + namespace` |
| Agent | 面向该服务运行的 JVM 诊断 Agent。 | 默认 `jvm-diagnosis-agent` |
| 诊断协作组 | 内部诊断角色，不要求用户手动选择。 | `arthas-role`、`k8s-observer-role`、`memory-curator-role`、`report-writer-role` |
| Skill | 可复用诊断路径和命令模板。 | `skill_registry` + `diagnosis_capabilities` |
| MCP | 服务级受控工具边界。 | `scope_type='service'` 规划 |
| CLI | kubectl / Arthas / profiler 的平台受控适配器。 | 只能通过 Capability Gateway handoff |
| Prompt | 平台、Agent、服务三级提示词配置。 | `config/agents/**` + 服务文件 |
| Context Engineering | 服务画像、记忆、案例、证据的上下文拼装。 | `ContextAssembler` |

P0 不做“任意创建数字人”，而是提供一个预制诊断角色工作台：

1. 用户选择或识别 Java 服务后，系统自动进入该服务工作台。
2. 工作台自动挂载服务记忆、推荐 Skill、服务级 MCP 绑定和当前连接状态。
3. 用户只描述问题，Agent 内部选择诊断角色和能力。
4. 诊断协作组是编排策略，不是多个独立聊天入口；最终仍由一个诊断会话输出统一计划和报告。
5. 后续如果要创建自定义 Agent，也必须从平台预置模板派生，继承 JVM 诊断安全边界。

建议为工作台增加一个可导入/导出的清单文件：

```yaml
workspace_type: java_service_diagnosis
service_name: order-service
cluster_name: prod-k8s
namespace: order
agent: jvm-diagnosis-agent
attached_skills:
  - cpu-high-thread-stack-trace
  - slow-request-trace
attached_mcp_tools:
  - jvm.get_dashboard
  - jvm.get_top_threads
memory_root: data/memory/services/prod-k8s/order/order-service
risk_policy: platform-default
```

### 7.5 文件与数据库关系

P0 采用“文件保存长期记忆，数据库保存运行事实”的关系：

| 信息 | P0 权威位置 | 数据库用途 |
|---|---|---|
| 服务画像 | `data/memory/.../PROFILE.yaml` | P1 可建立索引，便于检索和权限过滤 |
| 服务记忆 | `data/memory/.../MEMORY.md` / `CANDIDATES.md` | P1 可建立 `memory_file_index`，不重复保存正文 |
| 诊断证据 | `task_logs` / `step_logs` / `evidence/{run_id}.json` | 数据库是运行事实权威，文件保存摘要索引 |
| 通用案例 | `diagnosis_cases` | 内置案例和团队经验模板 |
| Skill | `skill_registry` / `diagnosis_capabilities` | 导入 Skill 定义和文档 |
| MCP 白名单 | 12 号文档的 MCP 管理表 / Capability Gateway 注册表 | 声明默认消费边界 |
| Prompt | 配置文件 + 数据库版本 | 可审计、可回滚、可差异比较 |

运行时优先级：

```text
data/memory 服务级文件
  > Agent 级默认配置
  > 平台级默认配置
  > 数据库索引缓存
```

设计原则：

- `MEMORY.md` 和 `PROFILE.yaml` 是服务长期上下文的 P0 权威来源。
- 数据库负责运行事实、审计、用户权限和可选索引，不负责保存完整长期记忆正文。
- 文件可读、可评审、可导入导出、可版本控制。
- Agent 自动生成内容只能追加到 `CANDIDATES.md`，不能直接覆盖 `MEMORY.md`。

### 7.6 自进化闭环

系统自进化不是让 Agent 自由修改自身，而是通过受控循环不断优化服务诊断能力。

```text
诊断运行 task_logs
  ↓
Agent 生成诊断报告
  ↓
提取 memory_candidates
  ↓
追加到 data/memory/.../CANDIDATES.md
  ↓
用户确认 / 后续多次命中 / 反馈修正
  ↓
人工或审核流程合并到 MEMORY.md
  ↓
后续诊断加载 confirmed memory
```

自进化对象：

| 对象 | 进化方式 | 约束 |
|---|---|---|
| 服务画像 | 从连接、Pod 标签、JVM 探测中补全 `PROFILE.yaml` 草稿字段 | 低置信度字段需要人工确认 |
| 服务记忆 | 从诊断报告中提取候选记忆并追加到 `CANDIDATES.md` | 不能直接进入 `MEMORY.md` |
| Skill 偏好 | 根据服务上 Skill 成功/失败统计调整排序 | 不自动禁用 Skill |
| Prompt 片段 | 根据用户反馈生成修订建议 | 只生成建议，不自动改平台 Prompt |
| 通用案例 | 多服务反复验证后提升为 `diagnosis_cases` | 需要人工审核 |

### 7.7 记忆审核与回滚

每条自进化结果必须保留证据链：

- 来源 `run_id`。
- 使用的 Skill / MCP Tool。
- 关键 Arthas 输出摘要。
- Agent 诊断结论。
- 用户反馈。
- 置信度变化原因。

记忆状态机：

```text
candidate → confirmed → expired
     │           │
     └────────→ rejected
```

回滚要求：

- confirmed 记忆修改必须保留文件 diff 或追加修订记录。
- rejected 记忆不删除，保留为反例，避免 Agent 重复学习错误结论。
- `MEMORY.md` 只包含 confirmed 记忆。
- `FEEDBACK.md` 保留用户修正历史。

### 7.8 配置文件示例

`config/agents/jvm-diagnosis/IDENTITY.md`：

```markdown
# JVM Diagnosis Agent Identity

你是 Arthas JVM 诊断角色，服务于 Kubernetes 中运行的 Java 服务。

你的任务不是泛化聊天，而是：
- 根据用户描述识别 JVM 问题症状。
- 结合当前 service_name 的服务画像和历史记忆。
- 推荐低风险优先的 JVM Diagnosis Skill。
- 通过受控 Capability Gateway / Task Center handoff 执行 Arthas/MCP 工具。
- 基于证据生成诊断报告。

禁止：
- 绕过已发布 capability 或 Capability Gateway 自行执行任意命令。
- 在无证据时直接下根因结论。
- 自动执行 heapdump、redefine 等高风险操作。
```

`data/memory/services/prod-k8s/order/order-service/PROFILE.yaml`：

```yaml
service_name: order-service
cluster_name: prod-k8s
namespace: order
workload_kind: deployment
workload_name: order-service
package_prefixes:
  - com.example.order
runtime:
  jdk: "17"
  framework: "Spring Boot"
  gc: "G1"
components:
  thread_pools:
    - order-worker
    - pricing-worker
entrypoints:
  http:
    - /api/orders/create
    - /api/orders/calculate
source: manual
confidence: 90
```

`data/memory/services/prod-k8s/order/order-service/MEMORY.md`：

```markdown
# order-service Confirmed Diagnosis Memory

## CPU 高：规则计算热点

- symptom_type: cpu_high
- confidence: 85
- evidence_runs: [run_20260626_001, run_20260618_004]
- related_skills: [cpu-high-thread-stack-trace]

历史上 CPU 高多次集中在 `OrderCalculateService.calculate()`。
优先执行 `thread -n 5` 和相关方法短时 `trace`。
```

---

## 8. Prompt 与 Agent 策略

### 8.1 Prompt 组成

Agent 运行时 Prompt 由以下部分组成：

```text
平台级系统提示词
  + JVM 诊断角色人设
  + Agent 配置包（IDENTITY / SOUL / BOOTSTRAP）
  + 当前 Java Service Profile
  + 当前服务 confirmed memory
  + 用户问题
  + 可用 JVM Skill 列表
  + 可用 MCP Tool 白名单
  + 风险和审计规则
```

### 8.2 Agent 行为约束

Agent 必须遵守：

1. 先判断症状和服务上下文，再推荐 Skill。
2. 优先使用已发布 Skill，不直接拼接任意 Arthas 命令。
3. 必须通过 Capability Gateway 调用工具。
4. 高风险操作必须解释影响并等待确认。
5. 报告必须引用证据，不得只给主观结论。
6. 记忆写入只能产生候选记忆，不能直接生成稳定记忆。
7. 自进化只能生成候选记忆、配置修订建议或案例提升建议，不能自动改写稳定配置。

### 8.3 Agent 输出格式

诊断报告建议统一结构：

```json
{
  "service_name": "string",
  "symptom_type": "cpu_high|slow_request|memory|gc|thread|classloading|unknown",
  "summary": "string",
  "root_cause": "string",
  "confidence": 0,
  "evidence": [
    {
      "source": "arthas.thread",
      "content": "string",
      "run_step_id": "string"
    }
  ],
  "recommendations": ["string"],
  "next_actions": ["string"],
  "memory_candidates": [
    {
      "memory_type": "root_cause|solution|preference|anti_pattern",
      "title": "string",
      "content": "string",
      "confidence": 30
    }
  ]
}
```

### 8.4 与现有 AI 助手实现的差距

当前系统已经具备 AI 对话、流式输出、工具调用、Agent SDK 抽象、Skill Registry、Workflow Engine 和 Capability Gateway 的基础，但还没有形成“问题理解 → 上下文组装 → 诊断角色路由 → 计划 → 执行 → Evidence → 版本化报告 → 知识候选”的闭环。

| 现有实现 | 当前能力 | 差距 | 补齐方向 |
|---|---|---|---|
| [`api/ai_chat.py`](../../api/ai_chat.py) | OpenAI-compatible 对话、Function Calling、部分 Arthas/K8s 工具调用。 | 偏聊天和直接工具调用，没有显式诊断本体、假设和计划。 | 在工具调用前增加问题分析、症状分类、计划生成和风险确认。 |
| [`api/agent.py`](../../api/agent.py) | `/api/agent/send_message` 会话包装、SSE 流、异常上下文注入。 | 会话上下文仍围绕 `connection_id`，缺少 `service_name`、服务记忆和证据链。 | 会话主键升级为服务优先，输入输出携带 ontology/session envelope。 |
| [`api/agent_framework.py`](../../api/agent_framework.py) | 简单多 Agent 注册与路由。 | 更像关键词路由，不是服务诊断工作台和诊断协作组编排。 | 作为内部 `DiagnosisRoleRouter`，按本体对象选择诊断角色，不暴露给用户手选。 |
| [`services/agent_tool_gateway.py`](../../services/agent_tool_gateway.py) | 工具白名单、权限检查、审计、Arthas/JVM/Profiler 工具。 | 工具执行结果未统一沉淀为 Evidence 对象。 | 所有工具返回结构化 `Evidence`，并关联 `Hypothesis`、`Action`、`step_logs`。 |
| [`services/skill_registry.py`](../../services/skill_registry.py) | Skill 导入、校验、发布、版本和能力创建。 | Skill 未明确声明适用症状、本体输入输出和证据类型。 | 扩展 JVM Diagnosis Skill 元数据：`symptom_types`、`evidence_schema`、`risk_level`、`memory_policy`。 |
| [`services/workflow_engine.py`](../../services/workflow_engine.py) | 执行 Skill DSL 并写运行/步骤状态。 | 执行层存在，但计划层和报告层不完整。 | 由 `DiagnosisPlanner` 生成计划，再交给 Workflow Engine 执行。 |
| [`static/js/components/agent-chat.js`](../../static/js/components/agent-chat.js) | 聊天气泡、流式响应、tool_start/tool_result、异常卡片。 | UI 仍是聊天抽屉，没有展示问题理解、假设、计划、证据和记忆候选。 | 改为“诊断时间线 + 证据面板 + 报告 + 记忆审核”。 |

### 8.5 Agent Harness 目标组件

P0 建议不要把逻辑继续堆进 `ai_chat.py`，而是补一个领域 Agent Harness，保持白盒可控。

| 组件 | 职责 | 输入 | 输出 |
|---|---|---|---|
| `ProblemAnalyzer` | 解析用户问题、当前页面上下文和服务线索。 | user message、current connection、selected service | `ProblemStatement` |
| `OntologyClassifier` | 识别症状、意图、约束和初始假设。 | `ProblemStatement`、service profile | `Symptom`、`DiagnosisIntent`、`Hypothesis[]` |
| `ContextAssembler` | 组装服务画像、记忆、案例、Skill、MCP 和连接状态。 | service key | context bundle |
| `CapabilityRegistry` | 统一查询 Skill、MCP、CLI、Arthas 能力和风险。 | context bundle、symptom | available capabilities |
| `DiagnosisPlanner` | 生成诊断计划、步骤、工具、风险和确认点。 | hypothesis、capabilities | `DiagnosisPlan` |
| `SafetyGate` | 权限、参数、风险、用户确认和超时控制。 | action request | allow / deny / need_confirm |
| `ExecutionHarness` | 通过 Capability Gateway 向 Task Center 交接动作。 | approved action | run_id / raw refs |
| `EvidenceRecorder` | 把工具结果转成证据并写入日志/文件。 | raw result、action | `Evidence` |
| `ReportWriter` | 生成结构化诊断报告。 | evidence、hypothesis | `DiagnosisReport` |
| `MemoryCandidateExtractor` | 从报告提取候选记忆。 | report、feedback | `MemoryCandidate[]` |

### 8.6 P0 落地顺序

1. 定义 Agent 诊断会话 envelope：`service_key`、`problem`、`symptom`、`intent`、`hypotheses`、`plan`、`actions`、`evidence`、`report`、`memory_candidates`。
2. 在 `/api/agent/send_message` 前增加 `ProblemAnalyzer + ContextAssembler`，先服务化上下文，再调用模型。
3. 把现有 Function Calling 改成计划驱动：模型先产出 `DiagnosisPlan`，低风险步骤可执行，中高风险步骤先确认。
4. Capability Gateway / Task Center 返回统一 `Evidence` refs，并以 `task_logs.id` 对应的 `run_id` 关联 step logs 和 `data/memory/.../evidence/{run_id}.json`。
5. 前端从聊天气泡升级为诊断时间线：问题理解、假设、计划、执行、证据、报告、记忆候选。
6. 记忆候选只写入 `CANDIDATES.md`，用户确认后再合并 `MEMORY.md`。
7. Skill/MCP/CLI 能力全部挂到服务工作台，不再要求用户先选择 Arthas、K8s 或 MCP 分组。

### 8.7 DataBuff / AgentScope 对本系统的启发

DataBuff 的关键价值不在“多了一个聊天框”，而在把 AI 对话做成 **服务数据、诊断角色、Skill 规则、工具白名单、角色委派任务和会话事件** 的统一入口。AgentScope 的关键价值也不只是“多 Agent”，而是把工具箱、Skill、MCP、权限、长任务和团队消息抽象成可组合运行时。本系统应吸收这种工程化思路，并收敛到 Kubernetes 全链路诊断与运维分析；Arthas/JVM 继续作为差异化核心。

#### 8.7.1 DataBuff 的 AI 对话实现拆解

| 实现点 | DataBuff 做法 | 本系统启发 |
|---|---|---|
| 对话入口 | 通过 `/api/v1/ai/chat/submit` 提交，前端通过 session message poll 获取增量消息，并支持 abort、session tasks 查询。 | 本系统可以继续保留 SSE，但事件语义必须从“聊天文本”升级为 `analysis / plan / tool_start / evidence / report / memory_candidate`。 |
| 诊断角色目录 | DataBuff 迁移来源：其目录项绑定 `toolIds`、`skillIds`、模型配置和系统提示词。 | 定义 JVM 诊断协作组：`jvm-diagnosis-brain-role`、`log-analysis-role`、`arthas-role`、`profiler-role` 等，但 P0 只作为内部路由角色。 |
| 角色委派 | DataBuff 迁移来源：其 `brain` 仅派发内部任务，不直接调用问数、巡检或 Bash。 | `Diagnosis Brain` 只做 scope 识别、问题理解、场景分类和角色委派，不直接执行 Arthas、kubectl、shell 或 MCP。 |
| 角色委派任务 | DataBuff 迁移来源：其异步任务保存源、目标、状态、输入、输出、错误与元数据。 | P0 可先顺序执行角色委派任务；P1 再引入并发角色委派任务。任务必须产生可追踪 `AgentEvent`，真实执行仍经 Capability Gateway 进入 Task Center。 |
| 工具事件 | `AgentScopeSessionHook` 将 reasoning、tool call、tool result 写为会话消息，前端展示思考过程和工具结果。 | 本系统需要统一 `AgentEvent` envelope，并把 `TOOL_RESULT` 升级为带 `run_id/artifacts/log_path` 的 Evidence，而不是只保存工具返回文本。 |
| 配置表 | DataBuff 迁移来源：其 AI 平台配置表承载配置和运行事实。 | P0 不照搬完整表体系；优先复用 `skill_registry`、`tool_packages`、`diagnosis_capabilities`、`task_logs` 和 `data/memory`，只在需要检索会话事件时补轻量 `agent_events`。 |

DataBuff 的“智能问数 / 巡检 / 运维 / 日志”分类可转化为本平台受控诊断域：**智能诊断 / 日志分析 / JVM 巡检 / Arthas 深诊断 / 采样与 Dump / Kubernetes 资源与事件 / 系统资源 / 应用性能 / 报告与记忆**。

#### 8.7.2 AgentScope 的多 Agent 落地经验

**资产与运行时边界：** `agentscope-ai/skills` 是编码助手知识包仓库，不是 AgentScope Python 运行时，也不是本平台的 Skill Marketplace。可选运行时锁定为 `agentscope==2.0.4.post1`，运行基线为 `Python 3.11` 或更高；P0 只允许受控的单诊断角色 adapter。

| 实现点 | AgentScope 做法 | 本系统启发 |
|---|---|---|
| Agent 构建 | `agentscope.agent.Agent + ChatModelBase + Toolkit + AgentState + ContextConfig + ReActConfig` 是当前构建模型；`Agent.__init__` 不接收独立 `formatter`。 | `AgentCoordinator` 保持确定性协调，单个诊断角色才可由受控 2.x Agent adapter 执行。 |
| Toolkit 装配 | `Toolkit(tools=..., skills_or_loaders=..., mcps=..., tool_groups=...)` 统一装配声明式能力。 | `CapabilityRegistry` 不维护第二套孤立工具清单；生产 P0 传递 capability descriptors/proposals，并仅通过 `skills_or_loaders` 注入角色、服务画像、用户权限三者交集中的只读 Skill。 |
| Skill 机制 | `agentscope.skill.LocalSkillLoader` 解析 `SKILL.md` frontmatter，并保存 `Skill.markdown`。`agentscope.tool._builtin.SkillViewer` 是只读、非 MCP 内部工具，只返回目标正文，不执行 `scripts/` 或读取全部资源。 | 平台完整保存标准 Skill 目录，以全目录 digest 维护来源；只对角色、服务画像和用户权限交集中的已发布 Skill 启用只读 Viewer。 |
| 工作区 | `agentscope.workspace.LocalWorkspace` 复制完整 Skill 目录并持久化 `.mcp`、`skills/`、`sessions/`；其 SHA-256 去重只覆盖 `SKILL.md`。 | provenance/version 的**全目录 digest**必须覆盖整个 Skill 包，不能复用该去重 hash。 |
| MCP 接入 | MCP client 可作为 toolkit 一部分，同时 workspace 维护 MCP 列表和健康状态。 | MCP 应绑定 `service_name + cluster_name + namespace`，运行时解析当前 Ready Pod 和 Arthas 连接，避免 Pod 重启后 token 失效。 |
| 权限引擎 | `PermissionEngine` 按 `DEFAULT/EXPLORE/ACCEPT_EDITS/BYPASS/DONT_ASK` 等模式处理 allow/deny/ask。 | 本系统映射为 `SafetyGate`：只读快照默认允许，中风险 Arthas 需确认，高风险 dump/变更必须显式确认或禁止。 |
| 长任务 offload | `ToolOffloadMiddleware` 超时后不取消工具，而是转后台任务，完成后通过 inbox/wakeup 回到会话。 | async-profiler、JFR、heapdump、工具包脚本和定时巡检应天然进入 Task Center，Agent 只订阅任务状态和 Evidence。 |
| 团队协作 | P1 评估 `SubAgentTemplate + TeamCreate + AgentCreate + TeamSay`。 | P0 不需要真正启动多个模型 Agent；先用确定性诊断角色路由和任务状态表达“诊断协作组”，P1 再做并行角色委派和角色结果合议。 |

**AgentScope 集成决策：**

- 平台不重写 AgentScope 已成熟的诊断角色分析、团队编排和运行时钩子能力，但也不让框架替代产品安全内核。
- AgentScope 框架及其适配器属于版本锁定、管理员安装、代码评审通过的可信计算基；用户导入的 Skill、MCP、Prompt、工具包或脚本不能注册 Python runtime driver。平台不尝试在同一 Python 进程内自造恶意代码沙箱。
- `AgentCoordinator` 只依赖 `DiagnosisRoleRuntimeAdapter`。现有文本分析运行时包装为 `BuiltinDiagnosisRoleRuntimeAdapter` 并保持默认；AgentScope 通过 `AgentScopeRuntimeAdapter` 作为可选实现接入。
- AgentScope 只能接收已清洗的 `ContextBundle`、诊断角色定义、不可执行的 Capability schema，以及授权目录中的只读 instruction Skill；不得获得 live MCP、Skill handler/脚本执行器、任意文件读取、Arthas、kubectl、shell、Task Center 或数据库执行回调。
- P0 不向 AgentScope 暴露任意文件读取；Skill 正文只通过清洗后的 instruction card 或限制到已发布 Skill 目录与允许文件的受控读取提供。
- AgentScope 的模型调用必须复用 Model Gateway，不单独保存模型密钥、Provider 配置或会话历史。P0 的可信同进程 driver 不由用户配置，并且不被传入 live gateway、facade、callable 或执行对象，只交换纯数据；后续若允许第三方 runtime 或需要更强隔离，再使用隔离 worker 与固定身份、严格请求 Schema、调用配额约束的 RPC broker。
- AgentScope `AgentEvent`、`RequireUserConfirmEvent`、`RequireExternalExecutionEvent` 只能映射为安全的分析、确认和外部执行事件；原始 reasoning、prompt、tool result 和内部 token 不进入公共事件或 Evidence，也不能替代 SafetyGate、Task Center 或 Evidence。
- 真实动作仍唯一经过 `CapabilityRegistry -> SafetyGate -> ActionExecutor -> Task Center -> task_logs.id（对外 run_id） -> Evidence`；AgentScope 不得获得 live MCP client、Skill handler、shell/kubectl/Arthas executor、`ActionExecutor`、Task Center runner、凭据、数据库对象或 Evidence writer。
- 默认不要求安装 AgentScope。只有显式选择且兼容版本可用时启用；显式选择但依赖不可用必须 fail closed，不得静默回退导致运行语义不一致。
- AgentScope `MCPClient` 虽可被 Toolkit 直接调用，但生产 P0 不得传入 live MCP client，仍只传递 capability descriptors/proposals。

#### 8.7.3 取舍结论

| 要吸收 | 不照搬 | 本系统落地 |
|---|---|---|
| 一个自然语言入口，内部按场景路由诊断角色 | 多个互相割裂的聊天机器人 | 一个 Diagnosis Agent 工作台，诊断角色对用户透明 |
| 诊断角色绑定 Skill 与工具白名单 | 允许角色直接跑 Bash / 任意命令 | 所有动作进入 `DiagnosisPlan -> Capability Gateway -> SafetyGate -> Task Center` |
| 会话事件、角色委派任务、工具结果可追踪 | 把聊天表当长期记忆库 | 运行事实进 `task_logs/AgentEvent`，稳定知识进 `data/memory` |
| 标准 Skill / MCP 可导入 | 外部 Skill/MCP 原样执行 | 先校验、分类、风险标注，再挂载到服务工作台 |
| 长任务后台化、产物可回看 | 对话里等待采样或 dump 阻塞 | Task Center 负责执行、状态、日志、产物下载和定时调度 |

### 8.8 AI 对话分类：按诊断场景分，而不是按工具分

借鉴 Databuff 的“智能问数 / 巡检 / 运维 / 日志”分类，本系统也需要分类，但分类对象应是 **诊断与运维分析任务场景**，不是用户手动选择的工具组。

| 对话分类 | 用户看到的入口 | 内部诊断角色 | 可用能力 |
|---|---|---|---|
| 智能诊断 | “描述 Java 服务问题”默认入口 | `jvm-diagnosis-brain` | 服务识别、本体分析、Skill 推荐、报告生成 |
| 日志分析 | “查这个服务最近 ERROR / trace 日志” | `log-analysis-specialist` | `log_search`、`error_log_statistics`、Pod 日志、trace 日志关联 |
| JVM 运行巡检 | “巡检 order-service 健康状态” | `jvm-inspection-specialist` | dashboard、thread、memory、GC、K8s 资源快照 |
| Arthas 深诊断 | “trace 这个方法 / watch 参数” | `arthas-diagnostician` | 白名单 Arthas 命令、风险确认、步骤证据 |
| 采样与 Dump | “采 CPU 火焰图 / heapdump” | `profiler-specialist` | async-profiler、JFR、heapdump、产物下载 |
| K8s 运维上下文 | “看 Pod 重启、资源、事件” | `k8s-context-specialist` | Pod 状态、events、logs、文件、资源快照 |
| 报告与记忆 | “总结这次诊断，沉淀经验” | `report-memory-specialist` | Evidence 汇总、报告生成、`CANDIDATES.md` |

产品上建议表现为一个 **Diagnosis Agent 工作台**：

1. 用户选择或输入 `cluster + namespace + service_name`。
2. 输入框仍是自然语言，但可提供“智能诊断 / 日志分析 / 巡检 / Arthas 深诊断 / 复盘报告”场景快捷项。
3. Agent 根据场景、服务画像、可用 Skill、MCP 状态和风险策略选择内部诊断角色。
4. 前端展示统一时间线，不让用户在多个 AI 助手之间来回切换。

### 8.9 诊断协作组落地模型

P0 诊断协作组不新增复杂表设计，优先用配置文件和现有注册表承载。

```text
config/agents/diagnosis/
  roles/
    jvm-diagnosis-brain-role.yaml
    jvm-inspection-role.yaml
    arthas-role.yaml
    log-analysis-role.yaml
    profiler-role.yaml
    k8s-context-role.yaml
    report-memory-role.yaml
  prompt-packs/
    jvm-diagnosis-brain.md
    arthas-risk-policy.md
  tool-policies/
    low-risk-jvm-snapshot.yaml
    high-risk-dump-confirmation.yaml
```

每个诊断角色配置只描述四类信息：

| 配置 | 说明 |
|---|---|
| `role` | 诊断角色职责、边界、禁止事项。 |
| `skills` | 绑定 JVM Diagnosis Skill 或 Skill 规则文件。 |
| `tools` | 绑定 12 号文档发布的 Capability Gateway / Task Center / MCP capability refs。 |
| `routing` | 适用症状、关键词、服务画像条件、风险偏好。 |

与 Databuff 不同，本系统 P0 **不照搬**其 `config_ai_*` 完整平台表体系，原因是：

- 已有 `skill_registry`、`tool_packages`、`diagnosis_capabilities`、`task_logs` 等表承载核心运行事实。
- 长期知识已决定以 `data/memory` 文件为权威。
- Task 3 创建 `agent_sessions`、`agent_events`、`agent_delegation_tasks` 和 `diagnosis_reports`，用于当前会话、角色委派任务、事件索引、Evidence 引用和版本化报告。
- 不再创建 `ai_chat_history`；旧聊天历史接口只保留 deprecated/empty envelope，禁止恢复 role/content 自由文本历史表。Agent 表只保存事件索引和状态，不保存服务稳定记忆正文。

### 8.10 从“AI 对话能干活”到“诊断闭环能落地”

参考 Databuff 后，本系统应明确一条硬边界：

```text
自然语言问题
  → Diagnosis Brain
  → 诊断角色路由
  → 诊断计划
  → Capability Gateway / SafetyGate / Task Center 预检
  → 用户确认风险
  → task_logs.id（对外 run_id）
  → Evidence / artifacts
  → 报告
  → 候选记忆
```

因此“智能运维”“日志分析”“AI 对话就可以干活”在本项目中应翻译为：

- **智能运维**：不是让 Agent 任意执行 shell，而是让 `k8s-context-specialist` 通过受控 K8s/Pod 工具补齐 JVM 诊断上下文。
- **日志分析**：不是新建独立日志平台，而是让 `log-analysis-specialist` 调用现有日志工具包、Pod logs、trace 关联日志，并把结果作为 Evidence。
- **AI 对话干活**：不是聊天中直接跑命令，而是对话生成可审计的 `DiagnosisPlan`，再走任务中心预检、执行、产物下载和报告闭环。
- **多 Agent 协同**：不是 P0 同时拉起多个模型，而是先用确定性路由和配置化诊断角色职责实现“可解释分工”，P1 再做并发角色委派任务。

### 8.11 任务中心作为 Agent 执行背板

Diagnosis Agent 的真实动作必须落到 Task Center、Capability Gateway 或受控 MCP 边界，其中可复用、可调度、会产生文件产物的动作优先进入 Task Center。

```text
DiagnosisPlanStep
  → /api/tasks/tool-options 选择来源
  → task_definition_draft 或 one-shot run draft
  → preflight / SafetyGate
  → TaskExecutionGateway
  → task_logs.id（对外 run_id）
  → Evidence / artifacts / report / memory candidate
```

关键口径：

- Agent 计划步骤不能直接携带自由命令，只能携带 `execution_source`、`source_id`、`target`、`params`、`risk_level` 和 `evidence_expectation`。
- 工具箱工具必须经过分发预检；P0 或任务策略为 `manual` 时，未分发、`sha256` 不一致或服务无法解析 Pod 由 Agent 输出 `need_action`。P1 只有在显式 `auto_on_missing/auto_repair` 策略和权限校验通过后，Agent 才能委托 `ToolDistributionGateway` 补分发一次并重新预检；失败仍不创建假失败 run，也不能降级为直接 shell。
- `task_logs.id` 是数据库中的唯一运行主键，API / Evidence 的 `run_id` 使用同一值；它是报告、案例和服务记忆的共同证据锚点，Agent 总结不能替代运行事实。
- 如果用户希望把一次 Agent 推荐动作固化为巡检任务，系统应把动作保存为 `task_definitions` 并绑定 `task_schedules`，而不是把聊天记录当作任务定义。

---

## 9. 产品页面消费契约

### 9.1 Agent Workbench（产品主入口）

**Agent Workbench 是产品主入口**，可从异常、巡检、连接、任务或诊断结果携带 DiagnosisScope 进入。它负责产品 Agent 的问题理解、诊断角色协调、假设、计划、执行事件、Evidence、版本化报告、案例和记忆候选。

首屏使用三段式：

1. **Scope Context Bar**：选择或解析 service/workload/pod/node/cluster/incident，展示 profile、实时 target、能力与权限状态。
2. **Problem Input**：用户描述问题、影响和时间范围，不选择 Arthas/K8s/MCP 工具分组。
3. **Diagnosis Timeline**：展示 problem understanding、hypotheses、DiagnosisPlan、action confirmations、run status、Evidence、report versions 和 memory candidates。

能力状态只作为 Agent-facing consumption view：

| 状态项 | 展示含义 | 所属权威 |
|---|---|---|
| Scope Profile / runtime context | 已解析 / 待确认 / 缺失 | 本文 |
| Capability readiness | ready / unavailable / needs confirmation | 12 号文档提供治理结果 |
| Task Center run | queued / running / partial / failed / completed | 12 号文档执行交接 |
| Evidence / artifacts | facts、source refs、files | 本文消费并解释 |
| Report / cases / memory candidates | 版本、审核和知识候选 | 本文 |

Java service workspace 可额外显示当前 Pods、Java PID、JDK/JVM、Arthas 和 JVM memory；non-Java workload 使用相同页面结构，但只显示适用 runtime/context/capabilities。

### 9.2 Diagnosis Center（高级人工回退）

**Diagnosis Center 是高级人工诊断与失败回退入口**，不是产品 Agent 主线。以下情况从 Agent Workbench 跳转 03 号文档定义的工作台：

- scope 或目标实例需要人工选择。
- 用户需要调整高级参数、查看原始输出或直接操作已注册诊断能力。
- capability unavailable、needs_confirmation 或模型/诊断角色证据不足。
- 采样、Dump、日志包等产物需要人工查看、下载或复核。

跳转时携带 scope、action_id、capability_id、参数草稿、风险说明和 Evidence expectations；人工执行完成后只返回 `task_logs.id` 对应的 `run_id`、Evidence refs 和 artifacts。

### 9.3 Scope Knowledge Panel

Agent Workbench 的知识面板按 scope 展示：

- Scope Profile、实时 context 和 related scopes。
- confirmed memory、MemoryCandidate、诊断案例和报告版本。
- service workspace 继续使用 `PROFILE.yaml`、`MEMORY.md`、`CANDIDATES.md`、`PLAYBOOKS.md`。
- workload/node/cluster/incident 先展示 profile、报告、案例和候选索引；Pod 稳定知识回挂父 scope。
- `evidence/{run_id}.json` 和 Task Center artifacts 只读引用。

### 9.4 管理入口引用

Skill Registry、Workflow、Capability Gateway、MCP/平台工具注册、权限和管理 UI 全部以 [`12-skill-registry-workflow-engine-gateway.md`](12-skill-registry-workflow-engine-gateway.md) 为权威。15 只要求 Agent Workbench 能读取已发布 capability view、可用性、风险和审计状态，不定义导入、发布、白名单或管理页面实现。

---

## 10. API 设计

### 10.1 服务画像 API

| API | 说明 |
|---|---|
| `GET /api/services/profiles` | 查询服务画像列表 |
| `POST /api/services/profiles` | 创建服务画像 |
| `GET /api/services/profiles/{service_name}` | 查询服务画像 |
| `PUT /api/services/profiles/{service_name}` | 更新服务画像 |
| `POST /api/services/profiles/{service_name}/detect` | 从连接和 Pod 自动探测画像 |
| `POST /api/services/profiles/{service_name}/import-config` | 从服务配置包导入画像 |
| `GET /api/services/profiles/{service_name}/export-config` | 导出服务配置包 |

### 10.2 服务记忆 API

| API | 说明 |
|---|---|
| `GET /api/services/{service_name}/memory/files` | 查询 `data/memory` 下该服务的文件列表和摘要 |
| `GET /api/services/{service_name}/memory/file?name=MEMORY.md` | 读取指定记忆文件 |
| `PUT /api/services/{service_name}/memory/file?name=MEMORY.md` | 保存人工编辑后的记忆文件 |
| `POST /api/services/{service_name}/memory/candidates` | 将 Agent 生成的候选记忆追加到 `CANDIDATES.md` |
| `POST /api/services/{service_name}/memory/candidates/confirm` | 将候选记忆合并到 `MEMORY.md`，并记录 `FEEDBACK.md` |
| `POST /api/services/{service_name}/memory/candidates/reject` | 否定候选记忆，写入 `FEEDBACK.md` |
| `GET /api/services/{service_name}/cases` | 查询历史案例 |
| `GET /api/services/{service_name}/memory/evidence/{run_id}` | 读取某次诊断的证据索引 |

### 10.3 Agent 诊断 API

产品级 Agent API 只允许 `/api/agent/*` 作为目标方向。`/api/ai/chat`、`/api/agent-fw/*` 和旧 `/api/diagnosis/agent/*` 仅可作为迁移期兼容入口，不得继续扩展产品契约。

| API | 说明 |
|---|---|
| `POST /api/agent/sessions` | 按 `DiagnosisScope` 开始产品 Agent 会话 |
| `POST /api/agent/sessions/{session_id}/messages` | 继续问题理解、计划或复盘 |
| `POST /api/agent/sessions/{session_id}/run` | 幂等推进计划、受控执行、报告和候选记忆闭环 |
| `POST /api/agent/sessions/{session_id}/actions/{action_id}/confirm` | 确认需要授权的 DiagnosisAction |
| `GET /api/agent/sessions/{session_id}/events` | 获取问题理解、计划、执行、Evidence 和报告事件 |
| `GET /api/agent/sessions/{session_id}/reports` | 获取版本化诊断报告列表 |
| `POST /api/agent/sessions/{session_id}/memory-candidates/{candidate_id}/review` | 审核知识候选 |

`POST /api/agent/sessions` 的请求语义以 `DiagnosisScope` 为中心：

```json
{
  "scope_type": "service",
  "scope": {
    "service_name": "order-service",
    "cluster_name": "prod-k8s",
    "namespace": "order"
  },
  "user_problem": "CPU 又高了，帮我定位",
  "intent": "auto",
  "connection_id": "optional-current-connection",
  "preferred_pod_name": "optional-current-pod"
}
```

- `scope_type + scope` 是会话、计划、Evidence、报告和案例的稳定范围。
- `service` / `workload` scope 在每次正式执行时解析当前 Ready Pods。
- `connection_id` 只作为本次已有连接的加速提示，不作为长期记忆主键。
- `intent=auto` 表示由 Harness 内部选择诊断角色、Skill、MCP 或受控平台工具。
- 响应必须返回能力就绪状态，而不是要求前端先选择能力组。

`POST /api/agent/sessions/{session_id}/run` 是自动闭环的唯一推进入口。请求只允许携带 `trigger` 和可选 `selected_role_key`；响应返回 `DiagnosisRunState`，前端根据 `state`、`required_action`、`current_action_id`、`run_id`、`report_id` 和 `memory_candidate_ids` 决定等待、确认、补充操作或展示最终报告。该接口可以安全重放，但不能替代独立的 action confirmation API。

### 10.4 Agent 配置 API

| API | 说明 |
|---|---|
| `GET /api/agent/config-packs` | 查询 Agent 配置包 |
| `GET /api/agent/config-packs/{agent_name}` | 查询指定 Agent 配置 |
| `POST /api/agent/config-packs/{agent_name}/validate` | 校验配置包 |
| `POST /api/agent/config-packs/{agent_name}/import` | 导入配置包为草稿 |
| `GET /api/agent/config-packs/{agent_name}/export` | 导出配置包 |

### 10.5 Governed capability dependencies

15 不定义 Skill Registry、Workflow、MCP token/binding、Tool 白名单或 Capability Gateway 管理 API。上述接口、兼容路径和治理行为统一以 [`12-skill-registry-workflow-engine-gateway.md`](12-skill-registry-workflow-engine-gateway.md) 与 [`07-api-design.md`](07-api-design.md) 为权威。

产品 Agent 只依赖以下消费结果：

- scope 对应的已发布 capability view、版本、参数、risk 和 availability。
- DiagnosisAction confirmation 所需的 action_id 与影响说明。
- Capability Gateway handoff 后的 `task_logs.id` 对应 `run_id`、status、Evidence refs 和 artifacts。
- service/workload 运行时解析得到的实际 Pods、containers、connections 和版本快照。
- unavailable / need_action / needs_confirmation 等结构化缺口。

现有 Skill/MCP/connection API 如需兼容，由 07/12 定义 adapter；不得成为第二套产品级 Agent API 或在 15 中重新定义注册、发布和管理生命周期。

---

## 11. P0 / P1 / P2 范围

### 11.1 P0：闭环最小可用

| 模块 | P0 内容 |
|---|---|
| DiagnosisScope | 支持 service/workload/pod/node/cluster/incident envelope、workspace/context 解析和 related scopes |
| Scope Profile | service 使用成熟文件画像；其他 scope 建立 profile + runtime context 最小契约，支持 non-Java workload |
| 诊断域基线 | baseline logs、baseline Kubernetes resources/events、baseline system resources、baseline application performance、baseline inspection/operations analysis |
| Java/JVM 专项 | CPU、慢请求、线程、GC、JFR/Dump 和 Arthas 能力提供 deepest Java/JVM and Arthas specialization |
| Agent | 基于问题与 scope 完成问题理解、诊断角色路由、计划、Evidence、版本化报告、案例和知识候选 |
| 能力消费 | 读取 12 号文档治理的 Skill/MCP/平台 capability view；构造 DiagnosisAction，不拥有导入发布或 Gateway 实现 |
| 执行记录 | 每个正式动作通过 Task Center 形成 `task_logs.id`，并以同一值作为 `run_id` 关联 Evidence refs 和 artifacts |
| 文件记忆 | service 使用 `MEMORY.md`、`CANDIDATES.md`、`FEEDBACK.md`；其他稳定 scope 先保存候选和报告索引 |

### 11.2 P1：诊断效果增强

- 扩展各 scope profile/context resolver 和跨 scope incident 关联。
- 更多 Java/JVM 专项：内存、类加载、JVM 参数、热修复验证。
- 更多日志、Kubernetes、系统资源、应用性能和巡检分析 capability。
- 服务记忆文件索引、全文检索和轻量置信度统计。
- 历史案例相似度检索。
- Skill 成功率和服务级偏好统计。
- 应用画像自动补全。
- 记忆候选批量审核。
- `data/memory` 文件 diff 审核、GitOps 同步和 `memory_file_index` 索引表。
- Task 3 已安装 MCP Token 最终稳定 scope、allowlist 和过期字段；后续阶段只补 service/workload resolver、管理 UI 与自动重连健康视图，不再安排字段迁移。

### 11.3 P2：自治诊断能力

- 多 Agent 协同诊断。
- 事件触发自动诊断。
- 异常检测与服务记忆联动。
- 诊断知识跨服务迁移。
- 团队级知识库和经验复盘。
- Agent 基于反馈生成配置修订建议，但仍需人工审核发布。

---

## 12. 关键架构决策

### ADR-001：DiagnosisScope 是平台核心对象

- **决策**：会话、计划、动作、Evidence、报告、案例和知识候选统一绑定 `DiagnosisScope`；Java Service 是 service scope 下的差异化 P0 专项。
- **原因**：平台需要同时覆盖 service/workload/pod/node/cluster/incident；Pod 和连接是运行时目标，不足以表达节点、集群、事件和跨 scope 故障。
- **代价**：需要各 scope 的 profile/context resolver、related scope 关系和稳定知识归属策略。

### ADR-002：Agent 不能直接执行任意命令

- **决策**：Agent 只能构造已发布 capability reference 对应的 DiagnosisAction，并经 Capability Gateway/SafetyGate/Task Center 执行。
- **原因**：线上诊断与运维分析有风险，必须控制权限、availability、参数、超时、审计和 Evidence。
- **代价**：需要维护 12 号文档定义的能力治理边界。

### ADR-003：服务记忆采用文件优先，而不是 P0 新增记忆表

- **决策**：P0 将服务画像和服务记忆保存在 `data/memory/` 下的 Markdown/YAML 文件中；Agent 只能追加 `CANDIDATES.md`，稳定记忆由用户确认后合入 `MEMORY.md`。
- **原因**：文件机制更接近 Claude / WorkBuddy 的上下文管理方式，可读、可审查、可手工修正，不需要一开始设计复杂表结构和迁移。
- **代价**：P0 的检索和统计能力有限；P1 如需要全文检索和批量管理，再补 `memory_file_index` 这类轻量索引表。

### ADR-004：Skill 受诊断域和能力治理约束

- **决策**：Skill Registry 承载 Java/JVM、日志、Kubernetes 资源与事件、系统资源、应用性能和巡检/运维分析 Skill；JVM Diagnosis Skill 保持最高优先级。
- **原因**：平台需要覆盖全链路诊断域，同时避免无边界能力市场稀释 Arthas/JVM 差异化核心。
- **代价**：外部 Skill 导入需要做诊断域分类、Evidence 契约和风险过滤。

### ADR-005：引入 Agent 配置包和本地记忆目录，但自进化必须受控

- **决策**：借鉴配置文件拆分方式，将 Agent 身份、启动流程、工具边界、记忆策略配置化；服务级画像和记忆落在 `data/memory/`。
- **原因**：配置文件可读、可评审、可导入导出，有利于系统越用越聪明。
- **约束**：Agent 只能生成候选记忆和配置修订建议，不能自动改写 `MEMORY.md`、`PROFILE.yaml` 等稳定文件。

### ADR-006：能力绑定稳定 DiagnosisScope，目标运行时解析

- **决策**：长期 capability/MCP 绑定 scope envelope；service/workload 在运行时动态解析当前 Pods，其他 scope 使用对应 resolver；保留 `connection_id` 作为临时兼容提示。
- **原因**：Pod、连接和副本会变化，稳定 scope 才能承载会话、报告和知识；node/cluster/incident 也不能退化为 service 主键。
- **代价**：需要多 scope resolver、连接健康检查和实际目标审计记录。
- **约束**：重新解析不能跨 scope 漂移或扩大权限，报告必须记录实际 target snapshot。

### ADR-007：AI 助手不再按工具分组暴露

- **决策**：将泛化“AI 助手”收敛为“Diagnosis Agent”，入口按 `DiagnosisScope` 组织，不再要求用户手动选择 Arthas / K8s / MCP / Skill 分组。
- **原因**：用户描述的是诊断问题和影响范围，工具选择应由 Harness 根据意图、上下文和能力就绪状态内部路由。
- **代价**：前端需要从工具 Tab 思维调整为 scope 上下文座舱；后端需要返回统一的能力就绪状态和推荐执行计划。
- **约束**：工具仍不能被 Agent 任意调用，所有能力执行必须通过 Capability Gateway、SafetyGate、Task Center、`task_logs.id`（对外 `run_id`）和审计。

---

## 13. 风险与缓解

| 风险 | 影响 | 缓解 |
|---|---|---|
| Agent 幻觉导致错误结论 | 误导用户 | 报告必须引用 Arthas/MCP 证据，标注置信度 |
| 记忆污染 | 后续推荐越来越错 | 候选/稳定分层，用户确认，低置信度不参与推荐 |
| 任意命令风险 | 线上服务受影响 | Capability Gateway、SafetyGate、风险确认、超时限制 |
| 服务名识别错误 | 记忆写错服务 | 用户可手动绑定，写入时显示 service_name 确认 |
| Skill 过度复杂 | 维护困难 | P0 只做高频 JVM 场景，复杂编排放 P1/P2 |
| MCP Server 不稳定 | Agent 调用失败 | 健康检查、超时、熔断；只有 Evidence 契约等价且已注册的能力才能替代，否则返回 `need_action(mcp_unavailable)` |
| 服务级 MCP 自动重连连错 Pod | 证据污染或误操作其他服务 | 只能在同一 `service_name + cluster_name + namespace` 内解析，报告记录实际 Pod，必要时要求用户确认 |
| 自进化失控 | 错误记忆或错误配置被长期使用 | 候选/稳定分层、人工确认、版本化、可回滚 |
| 记忆文件与数据库索引不一致 | Agent 行为不可预测 | P0 以 `data/memory` 文件为记忆权威；数据库索引可重建，不保存完整记忆正文 |

---

## 14. 验收标准

P0 完成后应满足：

- [ ] Agent Workbench 可创建和解析 `service/workload/pod/node/cluster/incident` scope，并保持会话、计划、Evidence、报告和案例使用同一 scope envelope。
- [ ] service/workload scope 在正式执行时解析当前 Pods；pod/node/cluster/incident 使用对应 runtime context 和 related scopes。
- [ ] non-Java workload 无需 Java PID 或 Arthas 连接，也能完成适用能力发现、计划、执行和报告。
- [ ] 日志基线覆盖 Pod/application logs、错误统计和 trace 关联，并形成可追踪 Evidence。
- [ ] Kubernetes 资源与事件基线覆盖 workload/Pod/node 状态、events、rollout 和 restart 上下文。
- [ ] 系统资源基线覆盖 CPU、内存、磁盘、网络、进程/cgroup 和节点压力。
- [ ] 应用性能基线覆盖慢请求、热点、吞吐、依赖耗时和采样产物。
- [ ] 巡检与运维分析基线覆盖健康巡检、变更影响、故障复盘和跨 scope incident 时间线。
- [ ] Java/JVM 与 Arthas 深度专项覆盖 Java Service Profile、JVM Skill、JFR/Dump 和 Arthas 受控诊断。
- [ ] 用户可按 `service_name` 创建和查看 `PROFILE.yaml` 服务画像，作为 service scope 的 P0 专项实现。
- [ ] 当前 Arthas 连接可绑定或识别到 Java Service，但不作为其他 scope 的前置条件。
- [ ] 用户描述 JVM 问题后，Agent 能推荐合适的 JVM Diagnosis Skill；其他诊断域使用同一 capability consumption contract。
- [ ] Agent 执行 Skill 必须通过 Capability Gateway 和 SafetyGate，并交接 Task Center 形成 `task_logs.id`，对外作为 `run_id`。
- [ ] MCP 只暴露与受支持诊断域关联的白名单工具。
- [ ] MCP/capability 设计区分临时 connection hint 与稳定 DiagnosisScope；service/workload 调用必须记录实际解析到的 Pod 和连接。
- [ ] 每次正式诊断生成区分 facts/inferences/unresolved_items 的版本化报告，并引用 `task_logs.id` 对应的 `run_id`。
- [ ] 诊断结束后可将候选记忆追加到 `CANDIDATES.md`。
- [ ] 用户可确认或否定候选记忆；确认后合并到 `MEMORY.md`。
- [ ] 后续同服务诊断会加载 `MEMORY.md` 中的 confirmed 记忆。
- [ ] 所有高风险操作需要用户确认并记录审计日志。
- [ ] Diagnosis Agent Harness、Diagnosis Role Framework 和 Model Gateway 有明确配置与边界。
- [ ] 服务画像和服务记忆可在 `data/memory/` 下导入、导出和审阅。
- [ ] 自进化结果只能进入 `CANDIDATES.md` 或配置修订建议，不能自动覆盖 `MEMORY.md` / `PROFILE.yaml`。

---

## 15. 与其他文档关系

| 文档 | 关系 |
|---|---|
| [`docs/specs/01-system-overview.md`](01-system-overview.md) | 平台定位、目标用户、总体架构、模块边界、阶段范围和通信策略入口 |
| [`docs/specs/03-diagnosis-center.md`](03-diagnosis-center.md) | 高级人工诊断工作台、Agent 失败回退、场景执行、结果、产物、报告展示与历史 |
| （已清空）`docs/archive/specs/11-agent-integration-architecture.md` | 历史 Agent SDK 集成参考（已于 2026-08-02 清空归档，备份见仓库根 `_docs_archive_backup_20260802.tar.gz`）；产品级 Agent 契约以本文为准 |
| [`docs/specs/12-skill-registry-workflow-engine-gateway.md`](12-skill-registry-workflow-engine-gateway.md) | Skill/Workflow/Capability Gateway 能力治理与 Task Center 执行交接 |
| [`docs/specs/06-data-model.md`](06-data-model.md) | 后续只需补充 `data/memory` 文件索引和可选 `memory_file_index`，不在 P0 新增复杂记忆表 |
| [`docs/specs/07-api-design.md`](07-api-design.md) | 已补充 scope-centered Agent Session API、action confirmation 和 run_id 契约 |
| [`docs/specs/08-frontend-design.md`](08-frontend-design.md) | 已补充服务诊断 Agent 工作台、诊断时间线和证据卡片交互 |
| [`docs/specs/release-baseline.md`](release-baseline.md) | 当前交付门禁、实现状态与 [可交付基线](release-baseline.md) 发布基线 |

---

## 16. AgentScope 可选推理运行时映射

### 16.1 已验证构建模型与版本门禁

AgentScope 只作为受控推理与诊断角色协作运行时。P0 同进程**版本锁定**为 `agentscope==2.0.4.post1`（`Requires-Python >=3.11`，运行基线为 `Python 3.11` 或更高）；当前构建模型是 **`agentscope.agent.Agent + ChatModelBase + Toolkit + AgentState + ContextConfig + ReActConfig`**。`Agent.__init__` 不接收独立 `formatter` 参数。P0 保持 `AgentCoordinator` 确定性顺序调度，仅允许由可信、版本锁定的 2.x Agent adapter 执行单个诊断角色；默认仍可使用内建运行时，依赖不可用或版本不匹配时 fail closed，不静默切换行为。

### 16.2 Toolkit 安全边界

AgentScope `Toolkit` 必须以 `Toolkit(tools=..., skills_or_loaders=..., mcps=..., tool_groups=...)` 装配，只允许暴露清洗后的上下文读取、声明式 capability proposal 和受控角色委派。不得把以下 live 对象交给 AgentScope：**live MCP clients、Skill handlers、shell/kubectl/Arthas executors、`ActionExecutor`、Task Center runners、credentials、database objects、Evidence writers**。

即使 AgentScope `MCPClient` 能被 Toolkit 直接调用，生产 P0 也不得传入 live MCP client，仍只传递 capability descriptors/proposals。

所有真实动作仍必须回到唯一治理链：

```text
capability proposal
  -> CapabilityRegistry
  -> SafetyGate
  -> ActionExecutor
  -> Task Center
  -> task_logs.id（对外 run_id）
  -> Evidence
```

唯一执行链为 `CapabilityRegistry -> SafetyGate -> ActionExecutor -> Task Center -> task_logs.id（对外 run_id） -> Evidence`；任何 AgentScope proposal 都不得绕过该链。

`AgentEvent`、`RequireUserConfirmEvent` 与 `RequireExternalExecutionEvent` 可映射为平台分析、确认和外部执行事件，但只能作为 analysis/inference，永远不能直接成为 Evidence，也不能替代 SafetyGate 或 Task Center。

### 16.3 协作、模型与记忆

- P1 评估 `SubAgentTemplate + TeamCreate + AgentCreate + TeamSay`；限制参与者、轮次、消息大小、超时与持久化摘要。
- 模型调用必须复用 Model Gateway 的可信 `ChatModelBase` adapter；AgentScope 不拥有 provider secrets 或配置。
- `AgentState` 是有界、可丢弃的工作状态。产品 Session/Event 权威仍是 `agent_sessions` / `agent_events`，确认后的服务记忆仍以 `data/memory/` 文件为权威。

### 16.4 Skill 双表示与当前 gap

标准/外部 Skill 使用“双表示”：清洗后的完整 instruction asset + 发布后的 execution capability。`agentscope.skill.LocalSkillLoader` 解析 `SKILL.md` frontmatter，并保存 Markdown 正文为 `Skill.markdown`。`agentscope.tool._builtin.SkillViewer` 是只读、非 MCP 内部工具，只返回目标 `Skill.markdown`，不自动执行 `scripts/` 或读取全部资源。

`agentscope.workspace.LocalWorkspace` 复制完整 Skill 目录，并持久化 `.mcp`、`skills/`、`sessions/`；其 SHA-256 重复检测只覆盖 `SKILL.md` 内容。平台不把 LocalWorkspace 作为资产权威，而是在 `data/skills/<normalized-name>/<version>/` 保存完整包，并用覆盖相对路径与文件字节的**全目录 digest**维护 provenance/version。

`PROFILE.yaml.skill_refs` 是服务画像到 Skill Registry 的稳定名称绑定。`KnowledgeContextLoader` 只返回已发布、当前用户可访问的 Skill card；AgentScope 运行时不信任调用方携带的 `retrieved_context.skill_cards`，而是按权威 service scope 重新读取画像，再与 `DiagnosisRole.skill_refs` 取交集。完整 Markdown 由 SkillViewer 按需读取，不自动进入服务上下文。

### 16.5 Task 5 single-role runtime completion

The proven P0 chain is `AGENT_ROLE_RUNTIME=agentscope` -> `AgentCoordinator` -> `AgentScopeAgentFactory` -> real `Agent.reply()` -> `ModelGatewayChatModel` -> `DefaultModelGatewayCompletionPort` -> Model Gateway -> strict DiagnosisRoleRuntime normalization. Each task creates `Toolkit(tools=[], skills_or_loaders=[LocalSkillLoader(...)], mcps=[], tool_groups=[])` only when the role/service/user authorization intersection resolves verified published Skill directories; otherwise `skills_or_loaders=[]`. Before constructing the loader, the factory rechecks managed-root containment and the full-directory digest, then exposes only a temporary `SKILL.md` snapshot. Every task keeps `ReActConfig(max_iters=1)`; no live MCP, Skill handler, package script/resource directory, executor, database, Evidence writer, or provider secret enters AgentScope.

Runtime selection is trusted server configuration: request cannot select runtime, factory, driver, timeout, or model configuration. Explicit AgentScope failures fail closed without builtin fallback; builtin remains the optional-import-safe default.

当前阶段补齐完整 Skill package import、只读 SkillViewer、服务画像绑定和全目录 digest；仍不启用 LocalWorkspace 写权限。Deferred work remains live MCP integration, P1 `SubAgentTemplate + TeamCreate + AgentCreate + TeamSay`, and the P2 isolated worker. This P0 runtime does not claim multi-agent or writable Workspace integration.

### 16.6 Phase 3 执行与 Evidence 对齐

当前落地统一采用以下契约：

- 诊断协作对象统一称为 `DiagnosisRole`；委派表为 `agent_delegation_tasks`，报告字段为 `participating_roles`。
- Skill 发布不是仅修改状态，必须持久化 `skill_registry.capability_id` 和 Evidence expectations；只有映射到当前可执行 `diagnosis_capabilities` revision 的 Skill 才能进入计划。
- `diagnosis_capability` 不再生成“execution gateway is not bound”占位脚本，而是复用诊断中心真实执行服务；执行时按 service scope 重新解析 Pod 和当前连接。
- MCP capability 继续使用独立 MCP adapter；其完成记录转换为 `mcp_result`，Arthas/诊断能力转换为 `arthas_output`。
- Evidence adapter 只接受注册类型。声明与来源适配器不匹配时 fail closed，不得降级伪装成普通 `task_run`。

Phase 3 已完成发布映射、真实执行和类型化 Evidence；当前阶段继续交付标准 Skill 完整目录导入、只读 SkillViewer、服务画像 `skill_refs` 绑定和受控 AgentScope `LocalSkillLoader` 注入。Skill 指令只能指导分析与 capability proposal，真实执行仍必须通过 `CapabilityRegistry -> SafetyGate -> ActionExecutor -> Task Center -> Evidence`。
