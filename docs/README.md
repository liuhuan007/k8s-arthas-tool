# docs/ 目录维护说明

近期实施顺序见 [Arthas Java 诊断工作台生产试点计划](plans/2026-12-28-arthas-production-pilot.md)，包含首批任务、统一交互规范、诊断场景和试点验收条件。

本文说明当前设计文档的权威关系、阅读顺序与冲突处理。历史设计、评审和 demo 可用于追溯，但不能覆盖当前权威文档。

> **当前阶段总入口**：[`docs/MVP_ARCHITECTURE.md`](MVP_ARCHITECTURE.md) 是 [Phase 6.5](specs/release-baseline.md) MVP 阶段的总入口与决策权威（核心闭环、单/多智能体决策、技能管理、外部 MCP、最小范围、删除合并清单、暂不实施能力）。本文其余内容描述长期平台目标视角，当前实现以 MVP 文档与 [`specs/release-baseline.md`](specs/release-baseline.md) 为权威。

---

## 1. 当前平台定位

> 面向 Kubernetes 的全链路智能诊断与运维分析平台，通过 Diagnosis Agent Harness、Diagnosis Role Framework、Model Gateway、诊断 Skill、MCP 与受控平台工具，完成从问题描述、上下文解析、诊断计划、安全执行、Evidence 归集到版本化报告和知识候选的闭环；Java/JVM 与 Arthas 是平台的差异化核心能力，但不是唯一诊断域。

平台显式覆盖 Java/JVM、日志、Kubernetes 资源与事件、系统资源、应用性能和巡检/运维分析。任何 Agent、Skill、MCP、任务或前端入口都必须落到明确诊断域、权限、安全执行和 Evidence 链路中。

---

## 2. 四份架构权威

| 阅读顺序 | 文档 | 唯一权威范围 | 明确不负责 |
|---:|---|---|---|
| 1 | [`docs/specs/01-system-overview.md`](specs/01-system-overview.md) | 平台定位、目标用户、总体架构、产品/模块边界、菜单/工作台关系、阶段范围、非功能通信策略 | DiagnosisScope、诊断角色路由、Evidence Schema、报告版本、Skill DSL |
| 2 | [`docs/specs/15-intelligent-diagnosis-agent-platform.md`](specs/15-intelligent-diagnosis-agent-platform.md) | 唯一产品级 Agent 平台权威：DiagnosisScope、Harness、Diagnosis Role Framework、Model Gateway、问题理解、上下文组装、诊断角色路由、计划/动作、Evidence、版本化报告、案例、文件记忆候选 | Skill 导入发布细节、人工工具工作台细节 |
| 3 | [`docs/specs/03-diagnosis-center.md`](specs/03-diagnosis-center.md) | 高级人工诊断工作台与 Agent 失败回退：快速诊断、场景执行、诊断角色工具、结果、产物、报告展示、执行历史 | 第二套产品 Agent 主线、Skill Registry、Workflow/DSL、知识循环 |
| 4 | [`docs/specs/12-skill-registry-workflow-engine-gateway.md`](specs/12-skill-registry-workflow-engine-gateway.md) | Skill 导入/校验/发布、Workflow/DSL、能力注册、Capability Gateway、MCP/平台工具暴露、授权/可用性过滤、SafetyGate、审计、Task Center 执行交接 | 产品 Agent 会话、诊断角色协调、问题理解、报告、记忆 |

四份文档共同形成无重叠架构契约：01 讲全局，15 讲产品 Agent，03 讲高级人工工作台，12 讲能力治理与执行交接。

---

## 3. 相关专项权威

| 文档 | 权威范围 |
|---|---|
| [`docs/specs/06-data-model.md`](specs/06-data-model.md) | 数据模型、表设计、字段清理与迁移原则 |
| [`docs/specs/07-api-design.md`](specs/07-api-design.md) | REST API、错误码和兼容边界；产品 Agent 方向须与 15 同步 |
| [`docs/specs/08-frontend-design.md`](specs/08-frontend-design.md) | 前端整体交互原则；Agent 工作台和诊断中心职责须遵守 15/03 |
| [`docs/specs/09-security-audit.md`](specs/09-security-audit.md) | 权限、安全、审计和高风险操作约束 |
| [`docs/specs/13-maintainability-design.md`](specs/13-maintainability-design.md) | 编码、日志、配置和可维护性约束 |
| [`docs/specs/14-performance-design.md`](specs/14-performance-design.md) | 性能目标、压测和优化策略 |
| [诊断执行验收](references/diagnostic-execution-checks.md) | Arthas 命令状态、采集产物完整性、工具分发和服务冒烟测试 |
| [服务级根因定位与恢复验证](references/service-review.md) | 健康副本、发布关联、服务入口指标、自动复测、复发通知与案例复核 |
| [故障调查工作台](references/incident-review.md) | [Alertmanager 接入](references/alertmanager-integration.md)、个人接手、指标对比和复测验收 |
| [`docs/references/external-mcp-integration.md`](references/external-mcp-integration.md) | 外部 MCP 接入设计（Grafana 等监控数据源），MVP 设计预留、不默认启用 live |
| （历史）`docs/archive/plans/11-intelligent-diagnosis-platform-roadmap.md` | 已于 2026-08-02 清空归档，内容由 [`specs/release-baseline.md`](specs/release-baseline.md) 与 `specs/15-*.md` 承载；备份见仓库根 `_docs_archive_backup_20260802.tar.gz` |

---

## 4. 阅读顺序

新需求、架构评审或实现前按以下顺序阅读：

0. [`docs/MVP_ARCHITECTURE.md`](MVP_ARCHITECTURE.md)：当前阶段（[Phase 6.5](specs/release-baseline.md) MVP）总入口与决策权威，先读。
1. [`docs/specs/01-system-overview.md`](specs/01-system-overview.md)：确认平台边界与阶段范围。
2. [`docs/specs/15-intelligent-diagnosis-agent-platform.md`](specs/15-intelligent-diagnosis-agent-platform.md)：确认产品 Agent、诊断域、Evidence、报告和记忆契约。
3. [`docs/specs/03-diagnosis-center.md`](specs/03-diagnosis-center.md)：涉及人工深诊断、结果、产物或历史时阅读。
4. [`docs/specs/12-skill-registry-workflow-engine-gateway.md`](specs/12-skill-registry-workflow-engine-gateway.md)：涉及 Skill、Workflow、MCP、能力注册或执行交接时阅读。
5. 再按变更类型阅读 06/07/08/09/13/14 与 [`references/external-mcp-integration.md`](references/external-mcp-integration.md)。

发生冲突时，先按“唯一权威范围”判断归属，不以编号大小或文档更新时间代替职责边界。

评审参考可阅读[从 JVM 诊断工具到生产可用的 AIOps 故障闭环](plans/2026-12-27-aiops-production-readiness-review.md)，其中包含代码核查、离线反例、试点指标和 90 天实施建议，不改变现行发布基线。

---

## 5. 归档与压缩规则

1. `docs/archive/` 已于 **2026-08-02 整体清空**（原 61 篇历史设计流/计划/旧规格/评审）。其主题已被 29 篇 active 权威完全覆盖；仅 3 处独有证据（密钥分级/轮换/MCP Token/模型 Key、CI/CD/凭证清单/容量成本）已抢救并入 [`09-security-audit.md`](specs/09-security-audit.md) [§8](specs/09-security-audit.md#8-密钥与凭证管理分级-轮换-mcp-token-模型-key) 与 [`deployment-guide.md`](references/deployment-guide.md) [§11](references/deployment-guide.md#11-附录cicd-流水线凭证清单与容量成本)。完整内容备份见仓库根 `_docs_archive_backup_20260802.tar.gz`（不计入 docs 审查）。
2. 历史模块文档的独有细节必须先进入对应权威文档，再考虑归档。
3. 物理删除前必须确认内容已保留、引用已修复并通过文档完整性扫描。
4. Task 2 只完成权威重命名和职责收敛，不删除或归档任何文档。
5. 详细压缩决策和后续候选见 [`docs/DOCS_COMPRESSION.md`](DOCS_COMPRESSION.md)。

---

## 6. 文档审计状态

### 6.1 2026-08-02 归档清空后状态

- 当前文档集：**29 个 active Markdown 文件，archive 0 个**（原 61 篇归档已于 2026-08-02 清空）。
- **当前阶段总入口**：[`docs/MVP_ARCHITECTURE.md`](MVP_ARCHITECTURE.md)（[Phase 6.5](specs/release-baseline.md) MVP 决策权威）；实现基线以 [`docs/specs/release-baseline.md`](specs/release-baseline.md) 为权威。
- 本次清空（2026-08-02）动作：删除整个 `docs/archive/`（output G0–G5 设计流 10 篇、plans 31 篇、specs 10 篇、references 5 篇、review 5 篇）；唯一独有证据已并入 [`09-security-audit.md`](specs/09-security-audit.md) [§8](specs/09-security-audit.md#8-密钥与凭证管理分级-轮换-mcp-token-模型-key)（密钥分级/轮换/MCP Token/模型 Key）与 [`deployment-guide.md`](references/deployment-guide.md) [§11](references/deployment-guide.md#11-附录cicd-流水线凭证清单与容量成本)（CI/CD/凭证清单/容量成本）；完整备份见仓库根 `_docs_archive_backup_20260802.tar.gz`。
- 文档完整性：active 29 篇之间 0 个 exact duplicate、0 个 near-duplicate（≥0.30），结构不重叠。

### 6.2 2026-07-25 MVP 重构状态（追溯）

- 当时文档集：90 个 Markdown 文件，其中 active 29 个、archive 61 个。后续于 2026-08-02 清空 archive。

### 6.3 2026-07-20 历史审计状态（追溯）

- 文档集：104 个 Markdown 文件，其中 active 55 个、archive 49 个。
- 旧权威入口使用 `docs/plans/11-intelligent-diagnosis-platform-roadmap.md`（现已随 archive 清空）与 [`docs/specs/15-intelligent-diagnosis-agent-platform.md`](specs/15-intelligent-diagnosis-agent-platform.md)；旧 `11-agent-integration-plan.md`、`12-skill-registry-plan.md`、`11-agent-integration-architecture.md` 和 Phase 0 plan 不再是 active 文件。
- （历史）文档完整性扫描：0 个 exact duplicate group、0 个 broken relative link。上述 `docs/archive/...` 引用文件已于 2026-08-02 清空归档，完整内容见仓库根 `_docs_archive_backup_20260802.tar.gz`。
- `agentscope-ai/skills` 是编码助手知识包仓库，不是 AgentScope Python 运行时或本项目 Marketplace。当前权威文档锁定 `agentscope==2.0.4.post1` / Python 3.11+；平台已按 `data/skills/` 完整目录、全目录 digest、只读 SkillViewer 和服务画像绑定接入，真实 MCP 隔离执行仍是后续路线。
- P0 只允许受控单角色 adapter 和纯数据 capability descriptors/proposals；不向 AgentScope 暴露 live MCP client、执行器、凭据、数据库或 Evidence writer。真实动作仍经过 `CapabilityRegistry -> SafetyGate -> ActionExecutor -> Task Center -> task_logs.id（对外 run_id） -> Evidence`。

---

## 7. AgentScope 2.x 契约

当前 wheel 事实：`agentscope==2.0.4.post1` 需要 `Python 3.11` 或更高，可信工厂使用 `agentscope.agent.Agent + ChatModelBase + Toolkit + AgentState + ContextConfig + ReActConfig`，且 `Agent.__init__` 不接收独立 `formatter` 参数。Toolkit 以 `Toolkit(tools=..., skills_or_loaders=..., mcps=..., tool_groups=...)` 装配。

可重复执行的精确 pin、公开 API、构造签名和 `SkillViewer` 行为验证见 [AgentScope 2.0.4.post1 runtime contract](references/agentscope-2.0.4.post1-runtime-contract.md)。

`agentscope.skill.LocalSkillLoader` 解析 `SKILL.md` frontmatter 并保存 `Skill.markdown`。`agentscope.tool._builtin.SkillViewer` 是只读、非 MCP 内部工具，只返回目标正文，不自动执行 `scripts/` 或读取全部资源。`agentscope.workspace.LocalWorkspace` 复制完整 Skill 目录并持久化 `.mcp`、`skills/`、`sessions/`；其 SHA-256 去重只覆盖 `SKILL.md`，平台 provenance/version 的**全目录 digest**必须覆盖整个 Skill 包。

`AgentEvent`、`RequireUserConfirmEvent`、`RequireExternalExecutionEvent` 仅映射分析、确认和外部执行事件，不能替代 SafetyGate、Task Center 或 Evidence。P0 保留 `AgentCoordinator` 确定性协调；P1 才评估 `SubAgentTemplate + TeamCreate + AgentCreate + TeamSay`。当前 Registry 已保存完整目录资产并提供只读 SkillViewer；Skill handler 和脚本仍不能绕过平台执行链。
