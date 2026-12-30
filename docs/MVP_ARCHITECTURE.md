# K8s Arthas 智能诊断平台 — MVP 架构方案

> **本文是当前建设阶段（[Phase 6.5](specs/release-baseline.md) 基线）的总入口与决策权威。**\
> 目标：用最小可行产品快速验证智能诊断核心闭环，降低文档审核成本，使内容与当前阶段一致。  
> 当前真实建设阶段以 [`specs/release-baseline.md`](specs/release-baseline.md) 为唯一权威基线。

**文档版本**: v1.0  
**创建日期**: 2026-07-25  
**状态**: 当前权威（MVP 阶段）

---

## 0. 阅读指引

| 你想了解                 | 读哪里                                                  |
| -------------------- | ---------------------------------------------------- |
| 当前阶段能交付什么、不能交付什么     | 本文 [§3](MVP_ARCHITECTURE.md#3-最小范围mvp-phase-65) 最小范围 / [§6](MVP_ARCHITECTURE.md#6-后续暂不实施的能力非目标) 暂不实施                                 |
| 五步核心闭环怎么跑            | 本文 [§2](MVP_ARCHITECTURE.md#2-核心架构方案) 核心架构方案                                         |
| 为什么不用多智能体            | 本文 [§2.3](MVP_ARCHITECTURE.md#23-单智能体-vs-多智能体决策) 单 vs 多智能体                                    |
| 技能怎么来、怎么管            | [`specs/12-skill-registry-workflow-engine-gateway.md`](specs/12-skill-registry-workflow-engine-gateway.md) |
| 外部 MCP（Grafana 等）怎么接 | [`references/external-mcp-integration.md`](references/external-mcp-integration.md)             |
| 完整模块边界与约束            | [`specs/01-system-overview.md`](specs/01-system-overview.md) 及各专项 spec              |
| 交付门禁与真实验收            | [`specs/release-baseline.md`](specs/release-baseline.md)       |

---

## 1. 文档精简结论（与本次重构同步执行）

为对齐 MVP，本次对 `docs/` 与 `.workbuddy/output/` 做了如下处理（详见 [§5](MVP_ARCHITECTURE.md#5-删除-合并清单本次已执行) 清单）：

- **合并**：`08b-frontend-design-detail.md` → [`08-frontend-design.md`](specs/08-frontend-design.md)，删除 08b，消除“08/08b”分裂。
- **归档（移出活跃评审集，保留追溯）**：`.workbuddy/output/*`（G0–G5 设计流 10 篇）→ `docs/archive/output/`；`docs/plans/*`（历史实施计划 10 篇）→ `docs/archive/plans/`。
- **聚焦**：`01-system-overview`、`15-intelligent-diagnosis-agent-platform` 增加 MVP 范围约束横幅，标记非目标章节。
- **保留并强化**：`12-skill-registry-workflow-engine-gateway` 增加“GitHub 开源 + 团队自研”来源说明。
- **新增**：本文（MVP 总入口）+ [`references/external-mcp-integration.md`](references/external-mcp-integration.md)（外部 MCP 接入设计）。

`docs/archive/` 原仅作追溯、不再作为实现依据（与既有 `archive/specs`、`archive/plans`、`archive/references`、`archive/review` 一致）。**该归档目录已于 2026-08-02 经确认整体清空**：61 篇历史文档的主题均已有 active 权威承载，仅 3 处独有证据已抢救并入 [`09-security-audit.md`](specs/09-security-audit.md) [§8](specs/09-security-audit.md#8-密钥与凭证管理分级-轮换-mcp-token-模型-key) 与 [`deployment-guide.md`](references/deployment-guide.md) [§11](references/deployment-guide.md#11-附录cicd-流水线凭证清单与容量成本)；完整内容备份见仓库根 `_docs_archive_backup_20260802.tar.gz`。`docs/` 现仅 29 篇 active。

---

## 2. 核心架构方案

本方案遵循一条清晰的分层边界：**引擎负责思考，扩展层负责接地，诊断场景负责落地。** 引擎（builtin 运行时，或可选的 AgentScope）只负责推理、工具调用、任务编排及原生 MCP/Skill 能力，平台不重复实现一套更差的推理引擎；扩展层补齐引擎不提供或提供得不够的基础能力——知识接入、运维工具、业务 API、权限审批与管理入口；诊断场景则是这些能力在监控、日志、Kubernetes、CMDB 等真实故障现场的落地。

这条边界的价值不在省事，而在**可跟随**：引擎升级时只需验证扩展层是否受影响，而不必跟着重写。判断某项能力归谁的标准同样简单——引擎做得好的不重写，引擎没做或只做了开头的，才由扩展层补。这也是 [§2.3](MVP_ARCHITECTURE.md#23-单智能体-vs-多智能体决策) 选择单编排器、[§2.1](MVP_ARCHITECTURE.md#21-mvp-核心闭环) 收敛唯一治理链的共同依据（方法论来源与不确定项见 [§8](MVP_ARCHITECTURE.md#8-架构边界论述的来源与可信度)）。

### 2.1 MVP 核心闭环

MVP 只验证一条主链路，不追求完整平台化：

```text
问题识别 ──▶ 意图识别 ──▶ 任务分发 ──▶ 诊断执行 ──▶ 结果汇总
 (监控/异常/    (自然语言      (SafetyGate   (真实动作     (Evidence →
  人工入口)       → 诊断计划)     + Task Center)  落到 task_logs)  版本化报告)
```

| 阶段       | 负责模块                     | 输入                  | 输出                                                        | 当前阶段落点                                                                     |
| -------- | ------------------------ | ------------------- | --------------------------------------------------------- | -------------------------------------------------------------------------- |
| **问题识别** | 监控/异常信号 + 诊断中心快速诊断       | Pod/服务指标、日志、用户描述    | `Symptom` + 候选 `DiagnosisScope`                           | `03-diagnosis-center`（快速诊断）、`pod_monitor` 实时采集                             |
| **意图识别** | 智能诊断 Agent Harness（单编排器） | 用户自然语言 / 上下文        | `DiagnosisIntent` + `DiagnosisPlan` + `DiagnosisAction[]` | `15-intelligent-diagnosis-agent-platform` [§3.4](specs/15-intelligent-diagnosis-agent-platform.md#34-diagnosis-agent-harness-决策循环) 决策循环；模型只产出 inference        |
| **任务分发** | 能力网关 + 任务中心              | Plan/Action + 用户/权限 | `run_id` + 预检结果                                           | `12`（Capability Gateway / SafetyGate）→ `04-task-center` 创建 `task_logs`     |
| **诊断执行** | 任务执行网关 + 工具箱 + 连接中心      | 已确认 Action + 目标     | 运行事实 + 产物 + Evidence                                      | `04`（TaskExecutionGateway）→ `05-toolbox` / `02-connection-center` / Arthas |
| **结果汇总** | 报告与证据归集                  | Evidence + 事实       | 版本化 `DiagnosisReport` + 记忆候选                              | `15` ReportWriter；`task_logs.id` 对外 `run_id`                               |

**唯一真实动作链路（治理链）**：

```text
CapabilityRegistry → SafetyGate → ActionExecutor → Task Center → task_logs.id（对外 run_id）→ Evidence
```

任何入口（诊断中心页面、Agent 计划、MCP 受控调用）的真实执行都必须收敛到这条链路，不得另造不可追溯运行。

这条链是**硬约束而非提示词约定**：提示词是建议，不是约束，模型判断失误时不会主动拦下一次误操作。因此执行分级在治理层落地——只读动作（读指标、查日志）可按授权自动执行；变更动作（采样、执行诊断命令）必须经 `SafetyGate` 校验与显式确认，审批记录与工具调用日志绑定。请注意"具备沙箱"不等于"足够安全"：沙箱管的是进程边界，管不了"这个主体是否应对该目标执行此变更"，权限、审批、审计三件事仍由 [§2.1](MVP_ARCHITECTURE.md#21-mvp-核心闭环) 链路承担。

### 2.2 技能管理（保留并完善）

技能既可来源于 **GitHub 开源项目**，也可由 **团队自行开发**，二者走同一套受治理生命周期：

| 来源        | 示例                                            | 入库方式                                                       |
| --------- | --------------------------------------------- | ---------------------------------------------------------- |
| GitHub 开源 | async-profiler、社区 Arthas 诊断脚本/Playbook、开源巡检工具 | 作为 `tool_package` 或 `diagnosis_capability` 导入，固定版本与 sha256 |
| 团队自研      | 内部诊断经验沉淀的 Skill / Workflow DSL / 脚本模板         | 在 `12` 号文档的 Skill Registry 登记、校验、发布                        |

两项组织原则：**Skill 按故障场景切分，而非按工具切分**（例如 `cpu-high` 诊断沉淀的是排查路径，而非某个工具的参数拼接说明）；运维数据源**优先接现成 MCP，缺什么才补什么**——"接是配置工作，写才是开发工作"，直接决定 MVP 以配置接入为主、自研连接器为例外。

技能治理（权威见 [`specs/12-skill-registry-workflow-engine-gateway.md`](specs/12-skill-registry-workflow-engine-gateway.md)）：

- **Skill Registry**：导入 / 校验 / 发布 / 版本（不可变版本，禁止静默升级）。
- **Workflow Engine**：以 DSL 描述诊断步骤，诊断中心只渲染参数与进度。
- **Capability Gateway**：注册 / 授权过滤 / `SafetyGate` / 向 Task Center 交接。
- 每个 Skill 至少含：`capability_id` / `version` / `risk_level` / `parameters_schema` / `evidence_expectations` / 白名单工具。
- **MVP 不交付**：完整 Skill 包市场、自动发布流水线、社区评分/检索。

### 2.3 单智能体 vs 多智能体（决策）

**MVP 决策：采用单编排器（确定性单 Agent / builtin runtime），不引入多智能体。**

依据：

1. **基线已锁定单角色**：[Phase 6.5](specs/release-baseline.md) 明确“单角色 adapter、空 Toolkit、`max_iters=1`、模型 `max_retries=0`、fail closed”；`15` [§3.5](specs/15-intelligent-diagnosis-agent-platform.md#35-diagnosis-role-framework-与-model-gateway) 写明“P0 按确定性规则顺序路由，P1 再引入并行角色委派”。
2. **治理链是单实例单控制面**：真实动作唯一链路是单控制进程，多 Agent 并行会与 `task_logs`/`SafetyGate` 耦合产生竞态，破坏 fail-closed 可审计性。
3. **审核成本**：用户明确要求降低审核成本；多角色编排需要额外的协调/消息/状态管理与跨 Agent 一致性证明。

**简化方案（替代多智能体）**：把“识别 / 分发 / 分析 / 汇总”作为**同一编排器的顺序阶段**（对应 `15` 的 Harness 决策循环：ProblemUnderstanding → ContextAssembler → Role Routing → Planner → SafetyGate → Execution → Evidence → Report），用**确定性规则路由 + 领域能力白名单**替代多角色进程。

```text
✅ MVP：单编排器（顺序阶段 + 规则路由）
   用户问题 → 问题理解 → 上下文组装 → 规则路由选能力 → 计划 → SafetyGate → 执行 → 证据 → 报告

❌ 当前阶段不做：多个独立 Agent 分别承担识别/分发/分析/汇总
```

**后续评估（P1+）**：当并行 diagnosis 域分析、incident 跨 scope 协作成为真实瓶颈时，再按 `15` 的 DiagnosisRole Framework 引入“角色委派任务”，且任何角色动作仍必须形成 `DiagnosisPlan`/`DiagnosisAction` 并经 `SafetyGate`。

### 2.4 外部 MCP 接入（设计补充）

外部 MCP 作为**诊断依据的数据源**，而非能力中心。详见 [`references/external-mcp-integration.md`](references/external-mcp-integration.md)。

- **定位**：MCP 是工具协议层；Agent 只消费 `12` 号文档治理后的 MCP capability view；注册/白名单/授权/审计由 `12` 定义。
- **Grafana MCP 示例**：拉取监控指标（CPU/内存/请求延迟/错误率/Pod 状态/面板快照）作为问题识别与上下文组装的实时依据，结果形成 Evidence 引用 `run_id`。
- **接入顺序**：先接现成 MCP Server（Grafana / Prometheus / Loki 等），无现成Server 时再写薄适配连接器；接入以配置为主，避免为每个工具重写一层。
- **统一检索接口**：诊断依据的数据源（监控指标、日志、外部知识）对 Agent 收敛为同类"取上下文"动作，接口形状保持最小——`search(query, top_k)` 与 `get_document(doc_id)` 两个操作，并**保留来源与版本信息**；运维场景中"答案出自哪份文档/哪个版本"往往比答案本身更重要。不自建向量库、Embedding 服务或完整 RAG（见 [§6](MVP_ARCHITECTURE.md#6-后续暂不实施的能力非目标)）。
- **约束**：[Phase 6.5](specs/release-baseline.md) 不默认启用 live MCP（属非目标），但设计预留接入点与统一契约；MCP 调用表达为 `DiagnosisAction`，经 `SafetyGate`，不得绕过权限/审计。

---

## 3. 最小范围（MVP / [Phase 6.5](specs/release-baseline.md)）

以 [`specs/release-baseline.md`](specs/release-baseline.md) 为权威，MVP 交付：

| 项           | 范围                                                                                         |
| ----------- | ------------------------------------------------------------------------------------------ |
| 部署形态        | **单实例**、单控制进程；**空库重建**（不原位升级旧库）                                                            |
| 运行时         | **builtin 默认**；AgentScope 同进程可选（精确 `agentscope==2.0.4.post1`）                              |
| 核心闭环        | 问题识别 → 意图识别 → 任务分发 → 诊断执行 → 结果汇总（[§2.1](MVP_ARCHITECTURE.md#21-mvp-核心闭环)）                                                     |
| 真实动作链路      | `CapabilityRegistry → SafetyGate → ActionExecutor → Task Center → task_logs.id → Evidence` |
| 确定性诊断计划（示例） | CPU 高：`jvm_dashboard → thread_top → thread_stack → jvm_info → profiler_cpu`                |
| 技能          | GitHub 开源 + 团队自研，经 `12` 号文档治理（导入/校验/发布/版本）                                                 |
| 安全治理        | `SafetyGate` fail closed；用户 RBAC（admin/user）；全链路审计                                         |
| 外部 MCP      | 设计预留（Grafana 等），不默认启用 live                                                                 |

---

## 4. 精简后的文档结构

```text
docs/
├── README.md                              # 索引 + 阅读顺序 + 当前阶段(Phase 6.5 MVP)
├── MVP_ARCHITECTURE.md                    # 【本文件】MVP 总入口与决策权威
├── DOCS_COMPRESSION.md                    # 压缩与归档记录
├── tool-management.md                      # 工具箱分发与版本管理
├── specs/
│   ├── 01-system-overview.md              # 平台总览（已加 MVP 范围约束）
│   ├── 02-connection-center.md            # K8s 连接 / Arthas 连接
│   ├── 03-diagnosis-center.md             # 诊断中心（人工工作台 + Agent 回退）
│   ├── 04-task-center.md                  # 任务中心（治理链终点）
│   ├── 05-toolbox.md                      # 工具箱
│   ├── 06-data-model.md                   # 数据模型
│   ├── 07-api-design.md                   # API 设计
│   ├── 08-frontend-design.md              # 前端设计（已合并 08b 详细设计）
│   ├── 09-security-audit.md               # 安全审计
│   ├── 12-skill-registry-workflow-engine-gateway.md  # 技能管理（已强化开源+自研来源）
│   ├── 13-maintainability-design.md
│   ├── 14-performance-design.md
│   ├── 15-intelligent-diagnosis-agent-platform.md    # 智能诊断 Agent 平台（已加 MVP 范围约束）
│   ├── portforward-vs-tunnel-decision.md
│   └── release-baseline.md        # 【当前权威基线】Phase 6.5 交付基线
├── references/
│   ├── agentscope-2.0.4.post1-runtime-contract.md   # AgentScope 契约
│   ├── arthas-commands.md
│   ├── database-schema.md
│   ├── database-migration-guide.md
│   ├── deployment-guide.md
│   └── external-mcp-integration.md       # 【新】外部 MCP 接入（Grafana 等）
├── release/
│   ├── release-runbook.md
│   ├── cpu-e2e-runbook.md
│   └── evidence-bundle-schema.md
└── archive/                               # 2026-08-02 已清空；历史完整备份位于仓库根压缩包
```

**重构后活跃文档为 29 篇**（specs 15 / references 7 / release 3 / root 4），plans 已清空；`docs/archive/` 已于 2026-08-02 清空，历史完整备份位于仓库根 `_docs_archive_backup_20260802.tar.gz`。

---

## 5. 删除 / 合并清单（本次已执行）

| 动作             | 文件                                                                                                                                                       | 说明                                |
| -------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------- | --------------------------------- |
| **合并+删除**      | `08b-frontend-design-detail.md` → [`08-frontend-design.md`](specs/08-frontend-design.md)                                                                                                | 08b 为 08 的补充详细设计，合并为单一前端权威后删除 08b |
| **归档**         | `.workbuddy/output/*.md`（10 篇：material_digest / research_report / 高层架构设计 / UserStory / 系统设计 / G4审核概览 / 部署设计 / 安全设计 / k8s-arthas-next-roadmap / overview） | G0–G5 设计流，已被 specs 权威覆盖，移出活跃评审集   |
| **归档**         | `docs/plans/*.md`（10 篇：00/02/03/04/05/08/11/13/14/2026-08-01 实施计划）                                                                                       | 历史实施计划，被 [Phase 6.5](specs/release-baseline.md) 基线 spec 覆盖     |
| **已清空（2026-08-02）** | `docs/archive/*`（原 61 篇：output 10 / plans 31 / specs 10 / references 5 / review 5）                                                                | 经确认整体清空；主题已被 active 权威覆盖，3 处独有证据已并入 09 [§8](MVP_ARCHITECTURE.md#8-架构边界论述的来源与可信度) 与部署指南 [§11](references/deployment-guide.md#11-附录cicd-流水线凭证清单与容量成本)；完整备份见仓库根 `_docs_archive_backup_20260802.tar.gz` |

> 说明：归档为“移动至 `docs/archive/`”，可逆、不破坏历史；该归档目录已于 2026-08-02 经显式确认后整体清空（非目标删除已执行）。

---

## 6. 后续暂不实施的能力（非目标）

以下能力**不属于 MVP / [Phase 6.5](specs/release-baseline.md)**，待真实需求出现后再评估：

| 领域  | 暂不实施                               | 原因                                                 |
| --- | ---------------------------------- | -------------------------------------------------- |
| 智能体 | 多智能体 / DiagnosisRole 并行委派 / 协作组    | 增加编排与一致性复杂度，破坏 fail-closed 单链路                     |
| 知识  | RAG / 向量检索知识库 / 完整知识图谱             | MVP 用 `data/memory/` 文件记忆即可                        |
| 技能  | 完整 Skill 包市场、自动发布流水线、社区评分检索        | 当前只需受治理的导入/校验/发布                                   |
| 部署  | 旧库原地升级 / 多实例 / 多 worker 控制面 / 分布式锁 | [Phase 6.5](specs/release-baseline.md) 锁定单实例空库重建                                |
| MCP | live MCP 默认启用                      | 仅设计预留接入点，不默认开启                                     |
| 报告  | 版本化报告升级为复杂知识图谱                     | MVP 只需 facts/inferences/unresolved/recommendations |
| 诊断域 | 全副本巡检 / incident 跨 scope 协作        | P1+ 再立批量能力与协作                                      |
| 模型  | Model Gateway 多模型路由 / 复杂自动降级       | 模型只产出 inference，单模型即可                              |
| 记忆  | 记忆自动晋升稳定记忆后台任务                     | Agent 只写候选，人工确认后合并                                 |



---

## 7. 一句话总结

**MVP = 单编排器 + 五步核心闭环 + 受治理技能（开源/自研）+ 外部 MCP 设计预留；单实例、空库、fail closed；多智能体与平台化能力全部推迟到 P1+。**

---

## 8. 架构边界论述的来源与可信度

[§2](MVP_ARCHITECTURE.md#2-核心架构方案) 中"引擎/扩展层/应用三层分工""可跟随性""提示词非约束、执行分级落治理链""Skill 按场景切分""MCP 优先接入 + 最小检索接口"等表述，参考了外部文章《打算基于 DeepSeek Harness 做一个轻量 AIOps 平台》（"AIOps落地"公众号，2026-11-17）的架构方法论。这些方法论与本平台既有决策方向一致，故用于补强背景与边界说明，不改变本文目标、范围与结论；所有落地口径仍以 [`specs/release-baseline.md`](specs/release-baseline.md) 与各专项 spec 为准。

**不确定、需读者注意之处**：

- 原文的 DeepSeek Harness（DSH）及其"Everything is a Plugin"定位、原生 MCP/Skill/Sandbox 组件，均为作者陈述，本文未核验，也不据此引入任何新依赖或运行时。
- 原文接口示例（`search` / `get_document`、任务提交/查询/事件/取消四动作）是作者建议的接口形状，非任何官方标准；本文 [§2.4](MVP_ARCHITECTURE.md#24-外部-mcp-接入设计补充) 仅借用其"最小接口 + 保留来源"思想，实际契约以 [`specs/07-api-design.md`](specs/07-api-design.md) 与 [`references/external-mcp-integration.md`](references/external-mcp-integration.md) 为准。
- 原文将管理界面列为 P1、以官方 UI 顶上的取舍，属作者项目判断；本文 [§3](MVP_ARCHITECTURE.md#3-最小范围mvp-phase-65)/[§6](MVP_ARCHITECTURE.md#6-后续暂不实施的能力非目标) 的范围以 [Phase 6.5](specs/release-baseline.md) 基线为准，不因此调整。
- 原文一处提及 Codex CLI、另一处以 DSH 为引擎，二者关系文章未交代清楚，本文不予推断。
