# docs/ 目录维护说明

本文说明当前设计文档的权威关系、阅读顺序与冲突处理。历史设计、评审和 demo 可用于追溯，但不能覆盖当前权威文档。

---

## 1. 当前平台定位

> 面向 Kubernetes 的全链路智能诊断与运维分析平台，通过 Diagnosis Agent Harness、Diagnosis Role Framework、Model Gateway、诊断 Skill、MCP 与受控平台工具，完成从问题描述、上下文解析、诊断计划、安全执行、Evidence 归集到版本化报告和知识候选的闭环；Java/JVM 与 Arthas 是平台的差异化核心能力，但不是唯一诊断域。

平台显式覆盖 Java/JVM、日志、Kubernetes 资源与事件、系统资源、应用性能和巡检/运维分析。任何 Agent、Skill、MCP、任务或前端入口都必须落到明确诊断域、权限、安全执行和 Evidence 链路中。

---

## 2. 四份架构权威

| 阅读顺序 | 文档 | 唯一权威范围 | 明确不负责 |
|---:|---|---|---|
| 1 | `docs/specs/01-system-overview.md` | 平台定位、目标用户、总体架构、产品/模块边界、菜单/工作台关系、阶段范围、非功能通信策略 | DiagnosisScope、诊断角色路由、Evidence Schema、报告版本、Skill DSL |
| 2 | `docs/specs/15-intelligent-diagnosis-agent-platform.md` | 唯一产品级 Agent 平台权威：DiagnosisScope、Harness、Diagnosis Role Framework、Model Gateway、问题理解、上下文组装、诊断角色路由、计划/动作、Evidence、版本化报告、案例、文件记忆候选 | Skill 导入发布细节、人工工具工作台细节 |
| 3 | `docs/specs/03-diagnosis-center.md` | 高级人工诊断工作台与 Agent 失败回退：快速诊断、场景执行、诊断角色工具、结果、产物、报告展示、执行历史 | 第二套产品 Agent 主线、Skill Registry、Workflow/DSL、知识循环 |
| 4 | `docs/specs/12-skill-registry-workflow-engine-gateway.md` | Skill 导入/校验/发布、Workflow/DSL、能力注册、Capability Gateway、MCP/平台工具暴露、授权/可用性过滤、SafetyGate、审计、Task Center 执行交接 | 产品 Agent 会话、诊断角色协调、问题理解、报告、记忆 |

四份文档共同形成无重叠架构契约：01 讲全局，15 讲产品 Agent，03 讲高级人工工作台，12 讲能力治理与执行交接。

---

## 3. 相关专项权威

| 文档 | 权威范围 |
|---|---|
| `docs/specs/06-data-model.md` | 数据模型、表设计、字段清理与迁移原则 |
| `docs/specs/07-api-design.md` | REST API、错误码和兼容边界；产品 Agent 方向须与 15 同步 |
| `docs/specs/08-frontend-design.md` | 前端整体交互原则；Agent 工作台和诊断中心职责须遵守 15/03 |
| `docs/specs/09-security-audit.md` | 权限、安全、审计和高风险操作约束 |
| `docs/specs/13-maintainability-design.md` | 编码、日志、配置和可维护性约束 |
| `docs/specs/14-performance-design.md` | 性能目标、压测和优化策略 |
| `docs/plans/11-intelligent-diagnosis-platform-roadmap.md` | Agent Harness、AgentScope 可选运行时与能力治理实施路线，不改变 15 的产品契约 |

---

## 4. 阅读顺序

新需求、架构评审或实现前按以下顺序阅读：

1. `docs/specs/01-system-overview.md`：确认平台边界与阶段范围。
2. `docs/specs/15-intelligent-diagnosis-agent-platform.md`：确认产品 Agent、诊断域、Evidence、报告和记忆契约。
3. `docs/specs/03-diagnosis-center.md`：涉及人工深诊断、结果、产物或历史时阅读。
4. `docs/specs/12-skill-registry-workflow-engine-gateway.md`：涉及 Skill、Workflow、MCP、能力注册或执行交接时阅读。
5. 再按变更类型阅读 06/07/08/09/13/14 与相应实施计划。

发生冲突时，先按“唯一权威范围”判断归属，不以编号大小或文档更新时间代替职责边界。

---

## 5. 归档与压缩规则

1. `docs/archive/` 只用于追溯，不作为当前实现依据。
2. 历史模块文档的独有细节必须先进入对应权威文档，再考虑归档。
3. 物理删除前必须确认内容已保留、引用已修复并通过文档完整性扫描。
4. Task 2 只完成权威重命名和职责收敛，不删除或归档任何文档。
5. 详细压缩决策和后续候选见 `docs/DOCS_COMPRESSION.md`。

---

## 6. 2026-07-20 最终审计状态

- 当前文档集：104 个 Markdown 文件，其中 active 55 个、archive 49 个。
- 当前权威入口使用 `docs/plans/11-intelligent-diagnosis-platform-roadmap.md` 与 `docs/specs/15-intelligent-diagnosis-agent-platform.md`；旧 `11-agent-integration-plan.md`、`12-skill-registry-plan.md`、`11-agent-integration-architecture.md` 和 Phase 0 plan 不再是 active 文件。
- 文档完整性扫描：0 个 active/archive exact duplicate group、0 个 broken relative link；保留 1 条 `docs/archive/review/data-model-review.md` 中的历史旧文件名事实记录。
- 最终实施审计与验证证据见 `.superpowers/sdd/task-13-report.md` 和 `docs/archive/plans/2026-07-18-intelligent-diagnosis-platform-and-docs-consolidation-plan.md`。
- `agentscope-ai/skills` 是编码助手知识包仓库，不是 AgentScope Python 运行时或本项目 Marketplace。当前权威文档锁定 `agentscope==2.0.4.post1` / Python 3.11+；完整 Skill 导入和真实 MCP 隔离执行仍是后续路线，不能写成已完成。
- P0 只允许受控单角色 adapter 和纯数据 capability descriptors/proposals；不向 AgentScope 暴露 live MCP client、执行器、凭据、数据库或 Evidence writer。真实动作仍经过 `CapabilityRegistry -> SafetyGate -> ActionExecutor -> Task Center -> task_logs.id（对外 run_id） -> Evidence`。

---

## 7. AgentScope 2.x 契约

当前 wheel 事实：`agentscope==2.0.4.post1` 需要 `Python 3.11` 或更高，可信工厂使用 `agentscope.agent.Agent + ChatModelBase + Toolkit + AgentState + ContextConfig + ReActConfig`，且 `Agent.__init__` 不接收独立 `formatter` 参数。Toolkit 以 `Toolkit(tools=..., skills_or_loaders=..., mcps=..., tool_groups=...)` 装配。

可重复执行的精确 pin、公开 API、构造签名和 `SkillViewer` 行为验证见 [AgentScope 2.0.4.post1 runtime contract](references/agentscope-2.0.4.post1-runtime-contract.md)。

`agentscope.skill.LocalSkillLoader` 解析 `SKILL.md` frontmatter 并保存 `Skill.markdown`。`agentscope.tool._builtin.SkillViewer` 是只读、非 MCP 内部工具，只返回目标正文，不自动执行 `scripts/` 或读取全部资源。`agentscope.workspace.LocalWorkspace` 复制完整 Skill 目录并持久化 `.mcp`、`skills/`、`sessions/`；其 SHA-256 去重只覆盖 `SKILL.md`，平台 provenance/version 的**全目录 digest**必须覆盖整个 Skill 包。

`AgentEvent`、`RequireUserConfirmEvent`、`RequireExternalExecutionEvent` 仅映射分析、确认和外部执行事件，不能替代 SafetyGate、Task Center 或 Evidence。P0 保留 `AgentCoordinator` 确定性协调；P1 才评估 `SubAgentTemplate + TeamCreate + AgentCreate + TeamSay`。当前 Marketplace/Registry 仍只保存 frontmatter，正文和目录资源完整导入尚未实现。
