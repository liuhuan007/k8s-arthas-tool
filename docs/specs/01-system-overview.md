# 系统总览

> 面向 Kubernetes 的全链路智能诊断与运维分析平台，通过 Diagnosis Agent Harness、Diagnosis Role Framework、Model Gateway、诊断 Skill、MCP 与受控平台工具，完成从问题描述、上下文解析、诊断计划、安全执行、Evidence 归集到版本化报告和知识候选的闭环；Java/JVM 与 Arthas 是平台的差异化核心能力，但不是唯一诊断域。

本文覆盖平台定位、目标用户、总体架构、产品与模块边界、菜单/工作台关系、阶段范围和非功能通信策略。不定义 `DiagnosisScope`、诊断角色路由、Evidence Schema、报告版本或 Skill DSL。

## 1. 用户从哪里进入

| 使用者 | 入口 | 想得到的结果 |
|---|---|---|
| 值班人员 | 诊断中心 → 故障调查 | 哪个服务受影响、异常持续多久、下一项检查是什么 |
| Java 开发者 | 工作台 → 监控、采样或 Arthas | 当前进程的调用栈、线程、日志和可下载工件 |
| 性能分析人员 | 诊断中心 → 诊断历史，或连接内的历史 | 复核同一目标、版本和负载条件下的多次观察 |
| 管理员 | 系统管理、工具箱、任务 | 管理集群授权、可用工具、模型、调度和审计 |

工作台围绕一个连接组织操作。故障调查围绕一次告警保留上下文。一个调查可以使用多次执行的结果，一个连接也可以服务于不同调查。仅凭 Pod 名称不能把两份记录归为同一次故障。

## 2. 模块与数据交接

| 模块 | 负责内容 | 移交对象 |
|---|---|---|
| [连接中心](02-connection-center.md) | 选择集群、命名空间、Pod、容器、JVM，维护连接焦点 | 连接标识和经过核实的运行目标 |
| [人工诊断](03-diagnosis-center.md) | 人工快速诊断、场景执行、诊断角色工具回退、原始结果/产物展示和执行历史 | 原始输出、任务和工件引用 |
| [诊断 Agent](15-intelligent-diagnosis-agent-platform.md) | 问题理解、诊断角色协调、诊断假设、计划、版本化报告、案例和记忆候选 | 带证据引用的分析与待确认动作 |
| [能力治理](12-skill-registry-workflow-engine-gateway.md) | Skill、Workflow、MCP 与 Capability Gateway 管理入口 | 已解析的能力、适用目标、风险和权限 |
| [任务中心](04-task-center.md) | 提交、调度、取消、结果与追溯 | 运行编号、目标级状态、日志与工件 |
| [故障调查](../references/incident-review.md) | 接手、对比、记录反馈、登记外部变更 | 原对比、变更引用和复测结论 |

Agent Harness 与诊断域契约以 [`15-intelligent-diagnosis-agent-platform.md`](15-intelligent-diagnosis-agent-platform.md) 为权威。能力治理以 [`12-skill-registry-workflow-engine-gateway.md`](12-skill-registry-workflow-engine-gateway.md) 为权威。

## 3. 运行结构

- **浏览器**　[主页面](../../static/index.html)挂载工作区和独立功能页。[连接状态](../../static/js/core/connection-store.js)维护当前焦点，页面切换规则见[前端交互](08-frontend-design.md)。
- **HTTP 服务**　[Flask 入口](../../server.py)与 [Agent 蓝图](../../api/agent.py)接收请求。会话身份、资源归属和当前授权由服务端判定。
- **执行层**　[连接、kubectl 和 Arthas 客户端](../../backend/core/connection.py)负责目标交互。[Pod 监控](../../backend/pod_monitor.py)维护短期趋势，[异常检测](../../services/anomaly_detector.py)读取可用指标。
- **记录层**　[SQLite](06-data-model.md)保存用户、任务和诊断记录，文件系统保存工件。记录与内容都通过校验后才能下载或作为证据使用。

## 4. 状态同步

初次打开页面从服务端读取当前状态。WebSocket 用于推送变化，断线重连后按任务或会话重新读取。浏览器计时器只驱动显示和查询，超时、断线、关页都不能判定远端执行已停止。

进程重启可能丢失连接、监控缓冲和在途执行上下文。已保存的日志不证明远程进程仍存在。恢复时先看[任务状态与采样占用](04-task-center.md)，再决定是否重连。

## 5. 适用范围

[当前架构](../MVP_ARCHITECTURE.md)定义运行方式和暂缓能力。[试点计划](../plans/2026-12-28-arthas-production-pilot.md)区分已能运行的路径和待验收的目标。长期设计中的多角色协作或自动处置不得作为当前发布承诺。
