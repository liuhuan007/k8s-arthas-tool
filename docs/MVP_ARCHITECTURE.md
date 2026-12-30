# 当前架构与交付边界

系统以 Kubernetes 中的 Java 服务为主要诊断对象。值班人员可以从告警接手，也可以在工作台主动排查。两条路径都要能回答三个问题：数据来自哪个实例，哪些证据支持判断，处置后是否真的恢复。

## 1. 运行边界

| 项目 | 当前选择 | 对使用者的影响 |
|---|---|---|
| 部署 | 一个应用进程、一个实例、SQLite | 连接、轮询和调度含进程内状态。发布前排查在途任务，不以增加 worker 扩容 |
| 数据 | 空库按当前模型建立，已有库执行结构校验 | 结构不兼容时停止启动，先保留原库及旁文件，按[数据库指南](references/database-migration-guide.md)处置 |
| 连接 | kubectl 访问 Pod，Arthas 通过端口转发访问 JVM | Pod 监控可独立使用。挂载、采样前另行确认目标和开销 |
| 分析 | 单编排器，默认 `builtin`，可选同进程单角色 AgentScope | 运行时负责分析。授权、真实执行、证据归档仍由平台负责 |

## 2. 用户路径

**主动排查**　[选定目标](specs/02-connection-center.md) → 读现有监控或日志 → [选择能区分假设的诊断动作](specs/03-diagnosis-center.md) → [查看任务与原始工件](specs/04-task-center.md)。

**告警调查**　接入告警并提交预检 → [接手调查](references/incident-review.md) → 对比故障前后窗口 → 选择建议 → 在外部变更流程实施 → 登记变更单 → [复测与案例复核](references/service-review.md)。

没有原始告警的手工采样保留自己的任务来源。采样完成只能说明执行结束。确认热点还需要有效样本和独立证据，确认处置有效还需要可比流量下的复测。

## 3. 执行责任

| 责任 | 输入与输出 | 关键约束 |
|---|---|---|
| [系统与工作区](specs/01-system-overview.md) | 用户、连接、当前调查 → 明确目标 | 切换焦点不修改在途任务 |
| [诊断编排](specs/15-intelligent-diagnosis-agent-platform.md) | 问题与范围 → 假设、计划、报告 | 保留反证、未知项与证据引用 |
| [能力治理](specs/12-skill-registry-workflow-engine-gateway.md) | 候选动作 → 可执行能力、风险与确认要求 | 工具可见、Skill 已发布、模型提议均不能代替执行授权 |
| [任务与证据](specs/04-task-center.md) | 已授权动作 → 运行记录、日志、工件 | 失败、取消、身份不符与损坏工件不进入成功证据 |

Agent 的受控动作沿 `CapabilityRegistry → SafetyGate → ActionExecutor → Task Center` 执行。人工工作台还保留直接调用监控、日志、采样的接口，分别检查目标和权限。排查时按实际入口追踪调用，不假定所有请求都有 Agent 会话。

## 4. 失败时保留什么

- **身份不确定**　不重放旧命令。核实 Pod UID、容器 ID 和 JVM 进程身份后重新选择。
- **采样结束状态未知**　保留任务与占用，先核实远端状态，见[采样恢复](plans/2026-12-28-arthas-reliability-verification.md)。
- **分析不可用**　保留已获得的日志、工件与已有报告，允许人工继续。不能把缺失的证据自动补成结论。
- **复测不充分**　保留变更引用和证据缺口。服务恢复与单个 JVM 的状态分别判断。

## 5. 发布判断

[实施计划](plans/2026-12-28-arthas-production-pilot.md)规定交付顺序。[发布手册](release/release-runbook.md)规定检查命令与通过条件。[验收记录](plans/2026-12-28-arthas-reliability-verification.md)记录实际环境和未验证项。单元测试、浏览器模拟、真实集群演练三类结果分别记录。

## 6. 后续暂不实施的能力（非目标）

不承诺多副本高可用、共享 SQLite、原位旧库升级、多 Agent 团队自主执行或无人值守生产变更。外部 MCP 需显式接入和授权。工具分发中的 Tunnel Server 包不改变工作台默认连接方式。
