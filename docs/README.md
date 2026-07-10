# docs/ 目录维护说明

本文档说明当前设计文档的权威关系。仓库中仍保留部分历史设计、评审和 demo，用于追溯；新实现应优先读取“当前权威文档”。

---

## 1. 当前系统定位

系统定位为：

> 面向 Java 服务的 Kubernetes 在线 JVM 诊断平台，通过 Arthas 能力、诊断 Skill、MCP 工具边界和专家 Agent，完成从问题描述到诊断报告的闭环。

这意味着文档整理的核心原则是：**Agent、Skill、MCP、记忆、配置包和前端工作台都服务于 Arthas/JVM 诊断，不扩散成泛智能体平台。**

---

## 2. 当前权威文档

| 文档 | 权威范围 | 使用说明 |
|---|---|---|
| `docs/specs/01-system-overview.md` | 系统总览、目标用户、模块边界 | 作为理解全局背景的入口 |
| `docs/specs/15-jvm-diagnosis-agent-platform.md` | JVM 诊断 Agent 平台、服务级记忆、Skill/MCP/CLI 工作台、本体驱动诊断闭环 | 当前 Agent/Skill/MCP/Memory/AI 助手方向的最高优先级文档 |
| `docs/specs/06-data-model.md` | 数据模型、表设计、字段清理原则 | 数据库变更以此为准；记忆 P0 采用文件优先 |
| `docs/specs/07-api-design.md` | REST API、错误码、兼容边界 | 新的服务级 Agent API 先以 15 号文档为准，后续同步回本文 |
| `docs/specs/08-frontend-design.md` | 前端整体交互原则 | 新的 Agent 工作台交互先以 15 号文档第 9 节为准 |
| `docs/specs/09-security-audit.md` | 权限、安全、审计和高风险操作约束 | Agent / MCP / Arthas 工具执行必须遵守 |
| `docs/specs/13-maintainability-design.md` | 编码规范、日志、配置、可维护性 | 作为开发质量约束 |
| `docs/specs/14-performance-design.md` | 性能目标、压测、优化策略 | 作为非功能约束 |
| `docs/plans/11-agent-integration-plan.md` | AI 助手与 Agent Harness 实施计划 | 当前 Agent 工作台落地路线 |

---

## 3. 重叠内容归属

| 主题 | 当前归属 | 被覆盖的旧口径 |
|---|---|---|
| AI 助手 / Agent 形态 | `15-jvm-diagnosis-agent-platform.md` | `11-agent-integration-architecture.md` 中泛 Agent SDK 入口口径 |
| Skill / Workflow / Tool Gateway | `15-jvm-diagnosis-agent-platform.md` + `12-skill-registry-workflow-engine-gateway.md` | 泛 Skill 市场和工具箱化表述 |
| MCP 能力 | `15-jvm-diagnosis-agent-platform.md` 第 6 节 | 仅基于 Pod / connection 的长期绑定口径 |
| 服务记忆 | `15-jvm-diagnosis-agent-platform.md` 第 4 节 | 新增 `service_memory_items` 复杂表模型 |
| 诊断案例 | `06-data-model.md` + `15-jvm-diagnosis-agent-platform.md` | 案例直接绑定具体服务的口径；P0 保持通用案例，服务差异进入文件记忆 |
| 前端 AI 工作台 | `15-jvm-diagnosis-agent-platform.md` 第 9 节 | 让用户手动选择 Arthas / K8s / MCP 分组的 AI 助手口径 |
| 表设计清理 | `06-data-model.md` | 各模块旧文档中重复、过时的字段说明 |

---

## 4. 归档与压缩规则

1. `docs/specs/15-jvm-diagnosis-agent-platform.md` 是当前新增理念的承载文档，不再为同一方向新增碎片化设计文档。
2. 历史模块设计如仍有细节价值，先抽取到当前权威文档，再移入 `docs/archive/`。
3. `docs/archive/` 只用于追溯，不作为实现依据。
4. `docs/compose/`、`docs/review/`、旧 `docs/references/phase*`、旧模块级计划优先作为归档候选。
5. 物理删除前必须确认内容已经进入权威文档或 `docs/archive/`，避免丢失历史信息。

详细压缩记录和可删除候选见 `docs/DOCS_COMPRESSION.md`。

---

## 5. 阅读顺序

新需求或实现前建议按以下顺序阅读：

1. `docs/specs/01-system-overview.md`
2. `docs/specs/15-jvm-diagnosis-agent-platform.md`
3. `docs/specs/06-data-model.md`
4. `docs/specs/07-api-design.md`
5. `docs/specs/09-security-audit.md`
6. `docs/plans/11-agent-integration-plan.md`
7. 需要前端时再读 `docs/specs/08-frontend-design.md`

如果文档之间冲突，以编号更新、定位更聚焦的权威文档为准；当前 Agent/Skill/MCP/Memory 相关冲突均以 15 号文档为准。
