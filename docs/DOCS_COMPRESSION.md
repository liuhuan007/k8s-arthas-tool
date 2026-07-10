# docs 文档压缩与删除候选清单

本文记录本轮文档整理结论：把当前理念收敛到少数权威文档，保留历史内容可追溯，并列出后续可以物理删除或移动到 archive 的候选。

---

## 1. 本轮已合并的核心口径

| 主题 | 合并后的权威位置 | 说明 |
|---|---|---|
| 平台定位 | `docs/specs/15-jvm-diagnosis-agent-platform.md` | 明确系统是 Arthas 驱动的 Java/JVM 在线诊断平台，不是泛 Agent 平台。 |
| Agent 诊断本体 | `docs/specs/15-jvm-diagnosis-agent-platform.md` 第 3 节 | 使用 `JavaService → ProblemStatement → Symptom → Hypothesis → Plan → Action → Evidence → Report → MemoryCandidate` 链路。 |
| WorkBuddy 式工作台 | `docs/specs/15-jvm-diagnosis-agent-platform.md` 第 7 节 | 项目形态收敛为 Java Service Diagnosis Workspace。 |
| Skill / MCP / CLI 关系 | `docs/specs/15-jvm-diagnosis-agent-platform.md` 第 5、6、7、8 节 | Skill、MCP、CLI 都是 Agent 工作台挂载能力，不再让用户先手动选择工具分组。 |
| 服务记忆 | `docs/specs/15-jvm-diagnosis-agent-platform.md` 第 4 节 | P0 使用 `data/memory/` 本地文件，暂不新增 `service_memory_items`。 |
| MCP 服务级绑定 | `docs/specs/15-jvm-diagnosis-agent-platform.md` 第 6 节 | 从 Pod/connection 绑定提升为 `service_name + cluster_name + namespace`，运行时解析当前 Pod。 |
| 当前 AI 助手差距 | `docs/specs/15-jvm-diagnosis-agent-platform.md` 第 8 节 | 对齐 `api/ai_chat.py`、`api/agent.py`、`api/agent_framework.py`、`agent-chat.js` 等现状。 |

---

## 2. 当前建议保留的 active 文档

| 文档 | 保留原因 |
|---|---|
| `docs/README.md` | 文档入口和权威关系。 |
| `docs/DOCS_COMPRESSION.md` | 文档压缩记录和删除候选。 |
| `docs/specs/01-system-overview.md` | 系统总览。 |
| `docs/specs/15-jvm-diagnosis-agent-platform.md` | 新定位下的 Agent/Skill/MCP/Memory 核心权威文档。 |
| `docs/specs/06-data-model.md` | 表结构和字段清理的权威文档。 |
| `docs/specs/07-api-design.md` | API 设计权威文档，后续需同步 15 号文档中的服务级 Agent API。 |
| `docs/specs/08-frontend-design.md` | 前端交互主文档，已同步 Agent 工作台入口和诊断时间线。 |
| `docs/specs/09-security-audit.md` | 权限、安全、审计和风险确认。 |
| `docs/specs/13-maintainability-design.md` | 可维护性约束。 |
| `docs/specs/14-performance-design.md` | 性能与非功能约束。 |
| `docs/plans/00-implementation-master-plan.md` | 总体实施计划入口。 |
| `docs/plans/11-agent-integration-plan.md` | AI 助手与 Agent Harness 的当前实施计划。 |
| `docs/references/database-schema.md` | 当前数据库结构参考。 |
| `docs/references/database-migration-guide.md` | 数据库迁移规范。 |
| `docs/references/arthas-commands.md` | Arthas 命令速查。 |
| `docs/references/deployment-guide.md` | 部署说明。 |

---

## 3. 可删除或归档候选

> 删除前必须先确认 `docs/archive/` 已有等价副本，或确认内容已经合并到第 2 节的 active 文档。

### 3.1 可以优先从 active 目录删除的重复文件

这些文件当前与 `docs/archive/` 中副本完全一致，适合优先物理删除 active 副本：

| active 文件 | archive 副本 |
|---|---|
| `docs/specs/05-toolbox.md` | `docs/archive/specs/05-toolbox.md` |
| `docs/specs/16b-tunnel-portforward-conflict-resolution.md` | `docs/archive/specs/16b-tunnel-portforward-conflict-resolution.md` |
| `docs/plans/13-maintainability-plan.md` | `docs/archive/plans/13-maintainability-plan.md` |
| `docs/review/architecture-review.md` | `docs/archive/review/architecture-review.md` |
| `docs/review/review-sync-status.md` | `docs/archive/review/review-sync-status.md` |
| `docs/references/phase7-architecture.md` | `docs/archive/references/phase7-architecture.md` |
| `docs/references/system_design.md` | `docs/archive/references/system_design.md` |
| `docs/compose/plans/2026-06-19-connection-pool.md` | `docs/archive/compose/plans/2026-06-19-connection-pool.md` |

### 3.2 建议归档但需先同步内容的文件

这些 active 文件与 archive 副本不完全一致，不能直接删除。应先把 active 最新内容同步到 archive，或抽取仍有价值的内容到权威文档。

| 类型 | 候选文件 | 处理建议 |
|---|---|---|
| 旧模块规格 | `docs/specs/02-connection-center.md`、`03-diagnosis-center.md`、`04-task-center.md`、`05-toolbox.md` | 保留必要模块细节；与 Agent/Skill/MCP 重叠部分以 15 号文档为准。 |
| 旧前端细节 | `docs/specs/08b-frontend-design-detail.md` | 保留 `08-frontend-design.md` 主文档；旧细节可归档，Agent 工作台以 15 号文档第 9 节为准。 |
| Agent/Skill 旧设计 | `docs/specs/11-agent-integration-architecture.md`、`12-skill-registry-workflow-engine-gateway.md` | 抽取仍有效的 SDK、Skill DSL、Gateway 细节；泛 Agent/泛 Skill 口径归档。 |
| 旧专项方案 | `docs/specs/2026-06-19-connection-pool-redesign.md` | 若已实现或被当前连接设计吸收，移入 archive。 |
| 旧计划 | `docs/plans/01-connection-center-plan.md` 到 `10-implementation-plan.md`、`12-skill-registry-plan.md` 到 `14-performance-plan.md` | 保留 `00-implementation-master-plan.md` 和已重写的 `11-agent-integration-plan.md`，其他模块级旧计划归档。 |
| 历史评审 | `docs/review/**` | 评审记录只保留 archive，不进入 active。 |
| 早期参考 | `docs/references/03-diagnosis-center-agent-sdk.md`、`15/16/17-phase*.md` | 移入 archive；当前 Agent 方向以 15 号文档为准。 |
| compose 草案 | `docs/compose/**` | 全部归档；active 不保留临时 mockup / compose 草案。 |
| demo 草案 | `docs/demos/**` | 如不是当前 `static/demo/` 可运行入口，移入 archive。 |
| superpowers 草案 | `docs/superpowers/**` | 如已沉淀到 specs/plans，移入 archive。 |

---

## 4. 后续压缩执行批次

### 批次 A：安全删除 active 重复副本

目标：删除第 3.1 节中“完全重复”的 active 文件。

预期效果：减少 active 文档噪声，不丢失内容。

### 批次 B：同步后归档旧模块文档

目标：把 02/03/04/08/11/12 中仍有效的细节抽取到 `15`、`06`、`07`、`08` 后，再移动到 archive。

预期效果：active specs 从“模块堆叠”压缩成“少数权威文档 + 必要参考”。

### 批次 C：清理 plans/review/references/compose

目标：active 只保留当前实施计划、迁移规范、部署说明和命令速查；历史评审、phase 方案、compose 草案全部移入 archive。

预期效果：新开发者不再被过期方案误导。

---

## 5. 删除前检查

每次物理删除前执行：

1. 确认删除文件在 `docs/archive/` 有副本，或内容已合并到权威文档。
2. 使用 `rg` 检查 active 文档是否还引用待删除文件。
3. 更新 `docs/README.md` 中的阅读入口。
4. 使用 `git diff -- docs` 检查只改文档，不误改代码。
