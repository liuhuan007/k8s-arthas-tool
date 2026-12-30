# docs 文档压缩、删除证明与最终处置

> 历史记录，保留当时的判断和验收依据。当前功能见[文档导航](README.md)，最新实测见[验收记录](plans/2026-12-28-arthas-reliability-verification.md)。

本文记录文档整理结论：把当前理念收敛到少数权威文档，保留历史内容可追溯，登记已完成处置，并列出仍需未来决策的候选。

---

## 0. 2026-08-02 归档清空处置（最终）

- **动作**：删除整个 `docs/archive/`（原 61 篇：output G0–G5 设计流 10、plans 31、specs 10、references 5、review 5）。`docs/` 现仅剩 **29 篇 active** Markdown。
- **内容保障**：归档每篇主题均已有对应 active 权威承载；唯 3 处独有证据已抢救并入 [`docs/specs/09-security-audit.md`](specs/09-security-audit.md) [§8](specs/09-security-audit.md#8-密钥与凭证管理分级-轮换-mcp-token-模型-key)（密钥分级/轮换/MCP Token 迁移轮换回滚/模型 Key 轮换/密钥红线）与 [`docs/references/deployment-guide.md`](references/deployment-guide.md) [§5](references/deployment-guide.md#5-附录cicd-流水线凭证清单与容量成本)（CI/CD 八阶段、凭证与密钥清单 CRED-01~08、容量与成本规划）。
- **可逆性**：46 篇原已 git 跟踪（经 git history 可恢复）；15 篇未跟踪文件已先打包为仓库根 `_docs_archive_backup_20260802.tar.gz`（约 523 KiB，不计入 docs 审查）。删除前完整性扫描：active 29 篇之间 0 exact duplicate、0 near-duplicate（≥0.30）。
- 此处置经用户确认（条件：删除前确保相关内容在 docs 其他地方有承载）。

---

## 1. Task 2 权威收敛决策

- 原 JVM 诊断 Agent 平台规格已重命名为 [`docs/specs/15-intelligent-diagnosis-agent-platform.md`](specs/15-intelligent-diagnosis-agent-platform.md)；旧文件名只保留在实施计划的重命名历史和契约测试中的旧路径不存在断言中。
- `01 / 03 / 12 / 15` 的职责拆分为：01 平台总览、15 产品级 Agent 平台、03 高级人工诊断工作台、12 能力治理与执行交接。
- 保留旧 15 文档中的全部独有内容和既有未提交扩展，并在新文件中提升平台定位、诊断域、Harness、诊断角色、Model Gateway、Evidence、报告和记忆契约。
- 03 保留人工诊断、统一执行字段、场景、快速诊断、结果、产物和历史细节；重复的 Skill/Workflow、通用 RCA/LLM 和知识循环改为引用 12 或 15。
- 12 保留 Skill 导入/校验/发布、Workflow/DSL、Capability Gateway、安全与审计细节，不拥有产品 Agent 会话、诊断角色、问题理解、报告或记忆。
- **Task 2 不物理删除或归档任何文档**；后续压缩批次必须重新确认内容、引用和完整性扫描结果。

---

## 2. 本轮已合并的核心口径

| 主题 | 合并后的权威位置 | 说明 |
|---|---|---|
| 平台定位 | [`docs/specs/15-intelligent-diagnosis-agent-platform.md`](specs/15-intelligent-diagnosis-agent-platform.md) | 面向 Kubernetes 的全链路智能诊断与运维分析；Arthas/JVM 是差异化核心但不是唯一诊断域。 |
| Agent 诊断本体 | [`docs/specs/15-intelligent-diagnosis-agent-platform.md`](specs/15-intelligent-diagnosis-agent-platform.md) 第 2、3 节 | 使用 `DiagnosisScope → ProblemStatement → Hypothesis → DiagnosisPlan → DiagnosisAction → Evidence → VersionedReport → MemoryCandidate` 链路。 |
| Agent 工作台 | [`docs/specs/15-intelligent-diagnosis-agent-platform.md`](specs/15-intelligent-diagnosis-agent-platform.md) 第 7、9 节 | 以 DiagnosisScope Workspace 组织问题、诊断角色、能力、Evidence 和报告。 |
| Skill / MCP / 平台工具关系 | [`docs/specs/12-skill-registry-workflow-engine-gateway.md`](specs/12-skill-registry-workflow-engine-gateway.md) + [`docs/specs/15-intelligent-diagnosis-agent-platform.md`](specs/15-intelligent-diagnosis-agent-platform.md) | 12 治理能力，15 决定产品 Agent 如何选择并消费能力。 |
| 服务记忆 | [`docs/specs/15-intelligent-diagnosis-agent-platform.md`](specs/15-intelligent-diagnosis-agent-platform.md) [第 4 节](#4-可删除或归档候选) | P0 使用 `data/memory/` 本地文件，Agent 只写候选。 |
| 稳定 scope 解析 | [`docs/specs/15-intelligent-diagnosis-agent-platform.md`](specs/15-intelligent-diagnosis-agent-platform.md) [第 2 节](#2-本轮已合并的核心口径) | service/workload 在正式执行时解析当前 Pods。 |
| 高级人工诊断 | [`docs/specs/03-diagnosis-center.md`](specs/03-diagnosis-center.md) | 快速诊断、场景执行、诊断角色工具回退、结果、产物、报告展示和执行历史。 |

---

## 3. 当前建议保留的 active 文档

| 文档 | 保留原因 |
|---|---|
| [`docs/README.md`](README.md) | 文档入口和权威关系。 |
| [`docs/DOCS_COMPRESSION.md`](DOCS_COMPRESSION.md) | 文档压缩记录和删除候选。 |
| [`docs/specs/01-system-overview.md`](specs/01-system-overview.md) | 系统总览。 |
| [`docs/specs/15-intelligent-diagnosis-agent-platform.md`](specs/15-intelligent-diagnosis-agent-platform.md) | 唯一产品级 Agent 平台权威文档。 |
| [`docs/specs/03-diagnosis-center.md`](specs/03-diagnosis-center.md) | 高级人工诊断、场景执行、诊断角色工具回退、结果/产物展示和执行历史权威。 |
| [`docs/specs/12-skill-registry-workflow-engine-gateway.md`](specs/12-skill-registry-workflow-engine-gateway.md) | Skill/Workflow/Capability Gateway 能力治理与 Task Center 执行交接权威。 |
| [`docs/specs/06-data-model.md`](specs/06-data-model.md) | 表结构和字段清理的权威文档。 |
| [`docs/specs/07-api-design.md`](specs/07-api-design.md) | API 设计权威文档，已同步 15 号文档中的 scope-centered Agent API。 |
| [`docs/specs/08-frontend-design.md`](specs/08-frontend-design.md) | 前端交互主文档，已同步 Agent 工作台入口和诊断时间线。 |
| [`docs/specs/09-security-audit.md`](specs/09-security-audit.md) | 权限、安全、审计和风险确认。 |
| [`docs/specs/13-maintainability-design.md`](specs/13-maintainability-design.md) | 可维护性约束。 |
| [`docs/specs/14-performance-design.md`](specs/14-performance-design.md) | 性能与非功能约束。 |
| （已清空）`docs/archive/plans/*`、`docs/archive/{output,specs,references,review}/*` | 已于 2026-08-02 整体清空，内容由 active 29 篇承载；备份见仓库根 `_docs_archive_backup_20260802.tar.gz`。 |
| [`docs/MVP_ARCHITECTURE.md`](MVP_ARCHITECTURE.md) | （新增）[可交付基线](specs/release-baseline.md) MVP 阶段总入口与决策权威。 |
| [`docs/references/external-mcp-integration.md`](references/external-mcp-integration.md) | （新增）外部 MCP 接入设计（Grafana 等），MVP 设计预留、不默认启用 live。 |
| [`docs/references/database-schema.md`](references/database-schema.md) | 当前数据库结构参考。 |
| [`docs/references/database-migration-guide.md`](references/database-migration-guide.md) | 数据库迁移规范。 |
| [`docs/references/arthas-commands.md`](references/arthas-commands.md) | Arthas 命令速查。 |
| [`docs/references/deployment-guide.md`](references/deployment-guide.md) | 部署说明。 |

---

## 4. 可删除或归档候选

> 删除前必须先确认 `docs/archive/` 已有等价副本，或确认内容已经合并到[第 3 节](#3-当前建议保留的-active-文档)的 active 文档。03 和 12 是当前权威，除非未来显式架构决策指定替代文档，否则不得列入删除或归档批次。

### 4.1 可以优先从 active 目录删除的重复文件

Task 12 已完成以下 8 组物理处置；保留本标题是为了维持文档契约，当前 scanner 报告 0 个 exact duplicate group：

| 重复组 | 最终保留 | 已删除 |
|---|---|---|
| Toolbox spec | [`docs/specs/05-toolbox.md`](specs/05-toolbox.md) | `docs/archive/specs/05-toolbox.md` |
| Port-forward conflict spec | [`docs/specs/portforward-vs-tunnel-decision.md`](specs/portforward-vs-tunnel-decision.md) | `docs/archive/specs/portforward-vs-tunnel-decision.md` |
| Maintainability plan | `docs/plans/13-maintainability-plan.md` | `docs/archive/plans/13-maintainability-plan.md` |
| Architecture review | `docs/archive/review/architecture-review.md` | `docs/archive/review/architecture-review.md` |
| Review sync status | `docs/archive/review/review-sync-status.md` | `docs/archive/review/review-sync-status.md` |
| Phase 7 architecture | `docs/archive/references/phase7-architecture.md` | `docs/references/phase7-architecture.md` |
| Historical system design | `docs/archive/references/system_design.md` | `docs/references/system_design.md` |
| Connection-pool compose plan | `docs/archive/plans/2026-06-19-connection-pool.md` | `docs/archive/plans/2026-06-19-connection-pool.md` |

### 4.2 建议归档但需先同步内容的文件

这些 active 文件与 archive 副本不完全一致，不能直接删除。应先把 active 最新内容同步到 archive，或抽取仍有价值的内容到权威文档。

| 类型 | 候选文件 | 处理建议 |
|---|---|---|
| 旧模块规格 | [`docs/specs/02-connection-center.md`](specs/02-connection-center.md)、[`docs/specs/04-task-center.md`](specs/04-task-center.md)、[`docs/specs/05-toolbox.md`](specs/05-toolbox.md) | 保留必要模块细节；不得把 03 当前人工诊断权威并入本候选。 |
| 旧前端细节 | `docs/specs/08b-frontend-design-detail.md` | **已处置（2026-07-25）**：内容合并入 [`08-frontend-design.md`](specs/08-frontend-design.md)（作为附录），原 08b 已删除。 |
| Agent 历史设计 | `docs/archive/specs/11-agent-integration-architecture.md` | 已归档；仍有效的 Provider 兼容边界已进入 roadmap 与 15，12 当前能力治理权威保持 active。 |
| 旧专项方案 | `docs/specs/2026-06-19-connection-pool-redesign.md` | 若已实现或被当前连接设计吸收，移入 archive。 |
| 旧计划 | `docs/plans/01-connection-center-plan.md` 到 `10-implementation-plan.md`、`docs/archive/plans/12-skill-registry-plan.md`、`docs/plans/13-maintainability-plan.md`、`docs/plans/14-performance-plan.md` | 保留 `00-implementation-master-plan.md`、当前 `11-intelligent-diagnosis-platform-roadmap.md` 和仍有效的 13/14 模块计划；退休 Skill plan 的归档目标明确为 `docs/archive/plans/12-skill-registry-plan.md`。 |
| 历史评审 | `docs/archive/review/**` | 评审记录只保留 archive，不进入 active。 |
| 早期参考（已处置） | `docs/references/03-diagnosis-center-agent-sdk.md`、`15/16/17-phase*.md` | 已于 2026-11-22 删除（archive 已整体清空，无可归档目标）；选型结论为早期 CodeBuddy Agent SDK 调研，与现行 AgentScope 2.0.4.post1 锁定冲突，Agent 方向以 15 号文档为准，运行时契约见 [`agentscope-2.0.4.post1-runtime-contract.md`](references/agentscope-2.0.4.post1-runtime-contract.md)。 |
| compose 草案 | `docs/archive/plans/**`、`docs/archive/specs/**`、`docs/archive/demos/**` | 全部归档并已解散 compose 命名空间；active 不保留临时 mockup / compose 草案。 |
| demo 草案 | `docs/demos/**` | 如不是当前 `static/demo/` 可运行入口，移入 archive。 |
| superpowers 草案 | `docs/archive/plans/**`、`docs/archive/specs/**` | 如已沉淀到 specs/plans，移入 archive，并已解散 superpowers 命名空间。 |

---

## 5. 后续压缩执行批次

### 批次 A：安全删除 active 重复副本

状态：已完成。实际保留方向以[第 4.1 节](#41-可以优先从-active-目录删除的重复文件)和[第 7 节](#7-task-12-文档处置与独有内容证明)为准；其中 3 组保留 active、5 组保留 archive。

### 批次 B：同步后归档旧模块文档

目标：把 02/04/08/11 中仍有效的历史细节抽取到对应权威文档后，再移动到 archive。03 与 12 保持 active，除非未来显式 replacement decision 完成新的职责迁移。

预期效果：active specs 从“模块堆叠”压缩成“少数权威文档 + 必要参考”。

### 批次 C：清理 plans/review/references/compose

目标：active 只保留当前实施计划、迁移规范、部署说明和命令速查；历史评审、phase 方案、compose 草案全部移入 archive。

预期效果：新开发者不再被过期方案误导。

---

## 6. 删除前检查

每次物理删除前执行：

1. 确认删除文件在 `docs/archive/` 有副本，或内容已合并到权威文档。
2. 使用 `rg` 检查 active 文档是否还引用待删除文件。
3. 更新 [`docs/README.md`](README.md) 中的阅读入口。
4. 使用 `git diff -- docs` 检查只改文档，不误改代码。

---

## 7. Task 12 文档处置与独有内容证明

下表是 Task 12 的删除前记录。所有处置均先确认 archive 完整副本、权威合并目标或 exact SHA256 重复，再执行移动/删除。

| 文档/重复组 | 处置 | 独有内容去向 | 处置理由 |
|---|---|---|---|
| `docs/plans/11-agent-integration-plan.md` | 重命名并压缩为 `docs/plans/11-intelligent-diagnosis-platform-roadmap.md` | Scope、Session、SafetyGate、Task Center、Evidence、前端与阶段路线保留在新 roadmap；AgentScope 映射补入 roadmap/12/15 | 旧名称继续暗示 AI 助手独立产品，需改为平台路线图 |
| `docs/specs/11-agent-integration-architecture.md` | 删除 active，保留 `docs/archive/specs/11-agent-integration-architecture.md` | archive 比 active 多 8 行状态头，其余正文逐行相同；Provider/配置/降级价值收敛到 roadmap 与 15，旧 Session/Tool 直连只保留历史 | 历史 Agent SDK 产品架构不再是 active 权威 |
| `docs/plans/12-skill-registry-plan.md` | 删除 active，保留 `docs/archive/plans/12-skill-registry-plan.md` | archive 比 active 多 8 行状态头，其余正文逐行相同；当前发布/执行状态与 SKILL.md 正文 gap 合并到 12 spec 和 roadmap | 旧实施计划已被 active 12 spec 与平台 roadmap 覆盖 |
| `docs/archive/plans/2026-07-09-agent-harness-phase0-contract-plan.md` | 原样移入 `docs/archive/plans/` | Phase 0 的 Session/Event/Evidence 契约已实现在 Harness，并在 15 与 roadmap 总结 | Phase 0 已完成，不再作为当前主计划 |
| `docs/archive/plans/2026-06-19-connection-pool.md` / archive | 删除 active，保留 archive | exact duplicate，无独有内容 | compose 草案属于历史材料 |
| `docs/plans/13-maintainability-plan.md` / archive | 保留 active，删除 archive | exact duplicate，无独有内容 | active 模块计划仍是当前维护入口，archive 副本冗余 |
| `docs/references/phase7-architecture.md` / archive | 删除 active，保留 archive | exact duplicate，无独有内容 | 早期 phase 参考仅保留历史追溯 |
| `docs/references/system_design.md` / archive | 删除 active，保留 archive | exact duplicate，无独有内容 | 旧系统设计已被 01/15 权威替代 |
| `docs/archive/review/architecture-review.md` / archive | 删除 active，保留 archive | exact duplicate，无独有内容 | review 记录不作为 active 决策入口 |
| `docs/archive/review/review-sync-status.md` / archive | 删除 active，保留 archive | exact duplicate，无独有内容 | review 同步状态只保留历史 |
| [`docs/specs/05-toolbox.md`](specs/05-toolbox.md) / archive | 保留 active，删除 archive | exact duplicate，无独有内容 | 05 仍是工具箱 active 规格 |
| [`docs/specs/portforward-vs-tunnel-decision.md`](specs/portforward-vs-tunnel-decision.md) / archive | 保留 active，删除 archive | exact duplicate，无独有内容 | 16b 仍是当前冲突处理规格 |

旧文件名在主实施计划、Task 报告和历史 review 中作为事实记录时允许保留；active authority、索引和当前交叉引用必须改用新 roadmap 或 archive 路径，不为 scanner 数字无意义改写历史事实。

---

## 8. Task 13 最终文档审计

### Final State

- Markdown documents: 104（active 55、archive 49）。
- Exact active/archive duplicate groups: 0。
- Broken relative Markdown links: 0。
- Old filename observations: 1；`docs/archive/review/data-model-review.md -> 06-data-model.md` 是历史 review 事实，不是 active authority 或加载引用。
- 当前 roadmap：`docs/plans/11-intelligent-diagnosis-platform-roadmap.md`。
- 当前 Agent authority：[`docs/specs/15-intelligent-diagnosis-agent-platform.md`](specs/15-intelligent-diagnosis-agent-platform.md)。

### Active / Archived / Deleted

- Renamed: `docs/plans/11-agent-integration-plan.md` → `docs/plans/11-intelligent-diagnosis-platform-roadmap.md`。
- Renamed: 旧 JVM 单域 15 号规格 → [`docs/specs/15-intelligent-diagnosis-agent-platform.md`](specs/15-intelligent-diagnosis-agent-platform.md)。
- Archived and removed from active: `docs/specs/11-agent-integration-architecture.md`、`docs/plans/12-skill-registry-plan.md`、`docs/archive/plans/2026-07-09-agent-harness-phase0-contract-plan.md`。
- Exact duplicate disposal: 8 groups completed as listed in 4.1 and 7。

### Deferred Documentation Work

- `agentscope-ai/skills` 是编码助手知识包仓库，不是 AgentScope Python 运行时或本项目 Marketplace；三份权威文档锁定 `agentscope==2.0.4.post1` / Python 3.11+ 同进程边界。
- P0 计划使用受控的单角色 2.x Agent adapter；真实 AgentScope adapter/factory 尚未实现。实现时不得向 AgentScope 暴露 live MCP client、执行器、凭据、数据库或 Evidence writer；真实动作仍经过 `CapabilityRegistry -> SafetyGate -> ActionExecutor -> Task Center -> task_logs.id（对外 run_id） -> Evidence`。
- 完整 Skill 导入、真实 MCP 隔离执行与 P1 团队 API 评估仍是 roadmap items。
- 完整 Skill 目录资产保留 `SKILL.md` Markdown 正文、`references/`、`scripts/` 和 resources；当前实现以 `data/skills/` 为文件权威，数据库保存 package 索引、manifest、全目录 digest 和发布映射。
- Capability sources still marked `execution_adapter_missing` remain unavailable until real Task Center adapters exist; documentation must not describe them as executable.

最终命令、测试摘要、Git 状态和 concerns 见 `.superpowers/sdd/task-13-report.md`。

---

## 9. AgentScope 2.x 契约

当前权威事实是 `agentscope==2.0.4.post1` 与 `Python 3.11` 或更高。可信工厂使用 `agentscope.agent.Agent + ChatModelBase + Toolkit + AgentState + ContextConfig + ReActConfig`，且 `Agent.__init__` 不接收独立 `formatter` 参数；Toolkit 使用 `Toolkit(tools=..., skills_or_loaders=..., mcps=..., tool_groups=...)` 装配。

`agentscope.skill.LocalSkillLoader` 解析 `SKILL.md` frontmatter 并保存 `Skill.markdown`。`agentscope.tool._builtin.SkillViewer` 是只读、非 MCP 内部工具，只返回目标正文，不自动执行 `scripts/` 或读取全部资源。`agentscope.workspace.LocalWorkspace` 复制完整 Skill 目录并持久化 `.mcp`、`skills/`、`sessions/`；其 SHA-256 重复检测只覆盖 `SKILL.md`，平台 provenance/version 的**全目录 digest**必须覆盖整个 Skill 包。

`AgentEvent`、`RequireUserConfirmEvent`、`RequireExternalExecutionEvent` 只能映射平台分析、确认和外部执行事件，不能替代 SafetyGate、Task Center 或 Evidence。P0 保留 `AgentCoordinator` 确定性协调；P1 才评估 `SubAgentTemplate + TeamCreate + AgentCreate + TeamSay`。当前 Registry 已以 `data/skills/` 保存完整目录资产、manifest 和全目录 digest，并提供受权限约束的只读 SkillViewer。

---

## 10. 2026-07-25 MVP 文档重构记录

目标：降低审核成本，使文档与 [可交付基线](specs/release-baseline.md) MVP 阶段一致，聚焦五步核心闭环（问题识别 → 意图识别 → 任务分发 → 诊断执行 → 结果汇总）。

### 10.1 执行动作

| 动作 | 文件 | 结果 |
|---|---|---|
| 合并 + 删除 | `08b-frontend-design-detail.md` → [`08-frontend-design.md`](specs/08-frontend-design.md) | 08b 内容并入 08 附录，原 08b 删除 |
| 归档 | `.workbuddy/output/*.md`（10 篇 G0–G5 设计流） | 移至 `docs/archive/output/` |
| 归档 | `docs/plans/*.md`（10 篇历史实施计划） | 移至 `docs/archive/plans/` |
| 新增 | [`docs/MVP_ARCHITECTURE.md`](MVP_ARCHITECTURE.md) | MVP 阶段总入口与决策权威 |
| 新增 | [`docs/references/external-mcp-integration.md`](references/external-mcp-integration.md) | 外部 MCP 接入设计（Grafana 等） |
| 聚焦 | [`01-system-overview.md`](specs/01-system-overview.md)、[`15-intelligent-diagnosis-agent-platform.md`](specs/15-intelligent-diagnosis-agent-platform.md) | 增加 MVP 范围约束横幅，标记非目标 |
| 强化 | [`12-skill-registry-workflow-engine-gateway.md`](specs/12-skill-registry-workflow-engine-gateway.md) | 增加“GitHub 开源 + 团队自研”技能来源说明 |

### 10.2 重构后计数

- Markdown 文档：90（active 29、archive 61）。
- 实现基线权威：[`docs/specs/release-baseline.md`](specs/release-baseline.md)。
- 阶段总入口：[`docs/MVP_ARCHITECTURE.md`](MVP_ARCHITECTURE.md)。
- 历史审计（Task 13，2026-07-20）见 [§8](DOCS_COMPRESSION.md#8-task-13-最终文档审计)，计数为当时快照（104 / active 55 / archive 49），已被本次重构改变。

### 10.3 待人工确认（未执行）

`docs/archive/*` 既有历史文档经评估无独有内容、可批量清空，但为降低风险保留为追溯；如需物理删除需显式确认。
