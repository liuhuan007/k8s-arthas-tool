# K8s Arthas 文档导航

**第一次使用**　按[部署指南](references/deployment-guide.md)启动服务，打开[工作台](specs/02-connection-center.md)选择 Pod。只看监控和日志时无需挂载 Arthas。需要定位 JVM 热点时，按[人工诊断](specs/03-diagnosis-center.md)核实进程和采样条件。

**试点状态**　[实施顺序](plans/2026-12-28-arthas-production-pilot.md)描述计划，[验收记录](plans/2026-12-28-arthas-reliability-verification.md)区分实测与模拟。发布前仍需按[发布手册](release/release-runbook.md)检查门禁。

## 1. 按任务查找

| 要做的事 | 操作入口 | 判断依据 |
|---|---|---|
| 处理告警 | [接入 Alertmanager](references/alertmanager-integration.md) → [故障调查](references/incident-review.md) | 比较故障窗口与基线，保留缺失指标 |
| 判断修复效果 | [服务复测](references/service-review.md) | 分开判断业务恢复、原信号消退和人工根因确认 |
| 定位 JVM 问题 | [Arthas 命令](references/arthas-commands.md) → [执行检查](references/diagnostic-execution-checks.md) | 核对 JVM、样本质量和工件归属 |
| 找到执行记录 | [任务中心](specs/04-task-center.md) | 从运行编号查日志、产物和失败原因 |
| 分发诊断工具 | [工具箱](specs/05-toolbox.md) → [工具管理](tool-management.md) | 校验来源、摘要和目标容器 |
| 设计页面 | [前端交互](specs/08-frontend-design.md) | 入口、状态切换、失败恢复和验收场景 |

## 2. 设计职责

从[当前架构](MVP_ARCHITECTURE.md)确认交付边界，再按下表找对应的设计。新增规则只在所属文档维护，其他页面链接引用。

| 文档 | 负责回答 |
|---|---|
| 系统总览 [`docs/specs/01-system-overview.md`](specs/01-system-overview.md) | 用户、模块和数据怎样协作 |
| 诊断 Agent [`docs/specs/15-intelligent-diagnosis-agent-platform.md`](specs/15-intelligent-diagnosis-agent-platform.md) | 问题如何转换为假设、证据、版本化报告和案例候选 |
| 人工诊断 [`docs/specs/03-diagnosis-center.md`](specs/03-diagnosis-center.md) | 如何手动排查、复核结果和接管失败的分析 |
| 能力治理 [`docs/specs/12-skill-registry-workflow-engine-gateway.md`](specs/12-skill-registry-workflow-engine-gateway.md) | Skill、Workflow、MCP 和执行授权如何衔接 |

## 3. 实现与集成

- 数据与接口　[数据模型](specs/06-data-model.md) · [数据库表](references/database-schema.md) · [接口设计](specs/07-api-design.md) · [安全审计](specs/09-security-audit.md)
- 工程质量　[维护规范](specs/13-maintainability-design.md) · [性能验证](specs/14-performance-design.md) · [连接方式选型](specs/portforward-vs-tunnel-decision.md)
- 外部能力　[外部 MCP](references/external-mcp-integration.md) · [HolmesGPT](references/holmesgpt-integration.md) · [Agent 访问入口](../llms.txt)

## 4. 部署与发布

运行基线为 Python 3.11+、Flask、单实例 SQLite。先读[数据库兼容边界](references/database-migration-guide.md)，再按[发布要求](specs/release-baseline.md)准备[真实 CPU 验收](release/cpu-e2e-runbook.md)和[证据包](release/evidence-bundle-schema.md)。

## 5. 设计沿革

以下记录解释决策来源，执行步骤以当前功能文档和发布手册为准。

- [生产评审](plans/2026-12-27-aiops-production-readiness-review.md) · [早期阶段验收](plans/2026-11-28-phase1-spec-and-acceptance.md) · [实施拆分](plans/2026-11-28-phase1-implementation-plan.md)
- [主动诊断设计](plans/2026-11-22-proactive-diagnosis-architecture-and-tasks.md) · [当时的差距](plans/2026-11-23-proactive-diagnosis-status-and-delta.md)
- [批量运维需求](specs/k8s-remote-operations-enhancement.md) · [实施方案](plans/2026-11-07-k8s-remote-operations-implementation-plan.md) · [文档迁移记录](DOCS_COMPRESSION.md)

## 6. 产品定位

> 面向 Kubernetes 的全链路智能诊断与运维分析平台，通过 Diagnosis Agent Harness、Diagnosis Role Framework、Model Gateway、诊断 Skill、MCP 与受控平台工具，完成从问题描述、上下文解析、诊断计划、安全执行、Evidence 归集到版本化报告和知识候选的闭环；Java/JVM 与 Arthas 是平台的差异化核心能力，但不是唯一诊断域。

## 7. AgentScope 2.x 契约

默认使用 `builtin`。启用单角色分析前核对[运行时契约](references/agentscope-2.0.4.post1-runtime-contract.md)和[验收证据](release/agentscope-single-role-completion-audit.md)。
