# 单实例发布要求与门禁

适用环境为 Python 3.11+、Flask、SQLite、原生 JavaScript、Kubernetes 和 Arthas。默认使用 `builtin`，可选 `agentscope==2.0.4.post1`。

按[发布手册](../release/release-runbook.md)执行，在[验收记录](../plans/2026-12-28-arthas-reliability-verification.md)查证据。每项门禁需要独立通过。真实 CPU 路径未完成时不能放行。

## 1. 交付边界

1. **数据库仅支持空库重建**：不承诺、不测试、不提供旧库原位升级或数据迁移。
2. **仅支持单实例交付**：不支持多副本、HA、跨实例调度或共享 SQLite。
3. **运行时默认 builtin**：`AGENT_ROLE_RUNTIME=builtin` 为默认生产路径。
4. **AgentScope 为同进程可选项**：显式启用时使用受信任、精确锁版的单诊断角色 adapter；本阶段不建设隔离 Worker。
5. **正式运行基线**：Python 3.11+，AgentScope 精确版本为 `agentscope==2.0.4.post1`。
6. Agent 发起的真实动作统一经过以下执行链。

```text
CapabilityRegistry
  -> SafetyGate
  -> ActionExecutor
  -> Task Center
  -> task_logs.id（对外 run_id）
  -> Evidence
```

## 2. 阅读顺序

| 目的 | 入口 |
|---|---|
| 核对部署与运行时 | [当前架构](../MVP_ARCHITECTURE.md) · [部署指南](../references/deployment-guide.md) |
| 确认功能优先级与退出条件 | [生产试点计划](../plans/2026-12-28-arthas-production-pilot.md) |
| 验证操作路径 | [前端交互](08-frontend-design.md) · [执行检查](../references/diagnostic-execution-checks.md) |
| 准备放行材料 | [证据包结构](../release/evidence-bundle-schema.md) · [CPU 验收运行手册](../release/cpu-e2e-runbook.md) |

## 3. 发布门禁

所有 P0 门禁均为阻断项。

### G0 — 交付边界门禁

- 发布说明明确：只支持空库、单实例、Python 3.11+、builtin 默认、AgentScope 同进程可选。
- 不得出现旧库原位升级、HA、多副本、隔离 Worker、AgentScope 多 Agent 已完成等误导性承诺。

### G1 — 数据库门禁

必须自动验证以下两条路径：

1. **全新路径**：删除/不存在数据库文件 → 启动 → 完整建表与 seed → 重启 → 数据结构稳定、服务正常。
2. **旧库路径**：准备一个旧版或非空不兼容库 → 启动必须拒绝继续，不能 `ALTER TABLE` 补列，不能部分启动；错误信息包含备份与空库重建指引。

通过标准：两条路径结果确定、无数据静默修改、无半初始化数据库。

### G2 — 自动化测试门禁

- 主测试矩阵必须在 Python 3.11+ 上 **0 failed**。
- 当前 6 个文档架构契约失败必须修复或按当前归档事实更新测试，不能忽略。
- [`pytest.ini`](../../pytest.ini) 的 `asyncio_mode` 警告必须通过安装匹配插件或移除无效配置消除。
- builtin lane：不安装 AgentScope，核心测试全绿；AgentScope 专属测试仅可因“可选依赖未安装”而明确 skip。
- AgentScope lane：安装精确 pin 后，版本契约、真实单角色 `Agent.reply()`、超时容量恢复、严格输出归一化测试不得 skip 且必须通过。

### G3 — 构建与启动门禁

- 默认 Docker 镜像 build、import smoke、启动和 `/api/health` 必须通过。
- `INSTALL_AGENTSCOPE=true` 镜像 build、版本校验、启动和 runtime smoke 必须通过。
- Docker 构建在发布流水线中必须为 blocking，不得 `continue-on-error`。
- 容器内 `python --version` 必须为 3.11+。

### G4 — 安全治理门禁

- 所有执行均从持久化 plan/action 重新读取；拒绝客户端覆写 target、duration、event、token、tool、registration 或 connection。
- 高风险/禁止能力不得进入 CPU 自动链。
- 日志与 API 脱敏测试通过；模型文本不得成为 Evidence。
- 重复确认、并发提交、进程间竞争最多创建一个 run。

### G5 — 真实 CPU 纵向门禁

按[第 4 节](#4-cpu-高真实纵向验收)完成一次无 mock 的可复核验收；缺少真实 Kubernetes Java Pod、Arthas、Task Center run 或真实 Profiler 产物时不得通过。

### G6 — 文档与仓库门禁

- [`tools/check_docs_integrity.py`](../../tools/check_docs_integrity.py)：0 broken relative link、0 active/archive exact duplicate。
- 权威文档、路线图、运行时 pin、Docker/CI 与发布说明口径一致。
- `git diff --check` 退出 0。
- 发布候选提交不得包含临时数据库、密钥、运行日志、Profiler 私有产物或无关工作区改动。

## 4. CPU 高真实纵向验收

### 4.1 验收环境

- 1 个 本版本 平台实例，使用全新空 SQLite 库。
- 1 个可访问的 Kubernetes 集群。
- 1 个单副本 Java 测试 workload，容器内存在可持续制造 CPU 热点的方法，并可建立真实 Arthas 连接。
- 默认先用 builtin runtime 完成强制验收；若交付 AgentScope 可选镜像，再用 AgentScope lane 复跑“分析与计划”阶段，真实执行链保持不变。

### 4.2 验收步骤

1. 用户在 Agent Workbench 选择/解析目标 service scope，输入“该服务 CPU 持续过高，请定位热点线程和方法”。
2. 系统识别 `symptom=cpu_high`，创建真实 session、analysis、角色结果和持久化 plan。
3. 计划严格包含并按序执行：
   - `cpu.jvm_overview` / `jvm_dashboard`
   - `cpu.thread_top` / `thread_top`
   - `cpu.thread_stack` / `thread_stack`
   - `cpu.jvm_info` / `jvm_info`
   - `cpu.profiler` / `profiler_cpu`
4. 前四步自动执行，每步均创建唯一 `task_logs.id/run_id` 和成功或失败 Evidence，不以模拟返回替代。
5. `profiler_cpu` 停在 `needs_confirmation`，页面展示实际 Pod/容器、30 秒、CPU event、风险和预期产物。
6. 用户确认后，服务端只凭 persisted `action_id` 重新校验 scope、capability revision、权限与参数，再执行真实 Profiler。
7. 生成可下载的真实 collapsed 折叠栈产物，由 Task Center 结果与 Evidence 引用。公共响应不包含敏感原始输出。
8. 生成不可变版本化报告，至少包含：
   - JVM/CPU 概览事实；
   - Top CPU 线程；
   - 对应线程栈/热点方法；
   - JVM/GC 上下文；
   - Profiler 产物引用；
   - 根因推理、置信度、未决项和建议。
9. 若 scope 有稳定 `service_name`，生成待审核 memory candidate；不得自动写入 confirmed memory。

### 4.3 通过标准

- 五步顺序、风险策略和参数符合固定契约。
- 至少四个低风险动作产生真实 run；Profiler 确认后产生独立真实 run 和 collapsed 产物。
- 每条事实均可追溯到 Evidence/source ref/run；报告中不存在无引用的确定根因。
- 实际热点线程和测试负载的热点方法能够在 thread stack 或 profiler 证据中命中。
- 重复刷新页面或重复提交确认不会产生第二个 Profiler run。
- 全链公共数据不泄露 token、secret、connection id 或原始敏感日志。

## 5. 失败恢复场景

| 场景 | 必须行为 | 禁止行为 | 验收点 |
|---|---|---|---|
| 平台进程在计划后重启 | 从 SQLite 恢复 session、plan、events 和终态；前端用 `after_sequence` 继续拉取 | 丢失计划、重建同名动作 | 重启后事件顺序连续，已完成 run 不重跑 |
| 低风险步骤执行失败 | 记录 `failed/partial` Evidence 或结构化失败事件；保留已成功事实；按既定 CPU 策略决定是否继续后续独立低风险步骤 | 把失败包装为成功、生成伪事实 | 报告列出失败步骤与缺失证据 |
| 已有未完成 `tool_start` 后重试 | 返回当前 running/unknown 状态并要求人工核对或 Task Center reconcile | 自动新建第二个 run | 同 action 的 run 数不增加 |
| Pod 在步骤间重建 | 在同一稳定 scope 与权限内重新解析当前 Pod；每个 Evidence 记录各自 target snapshot | 使用失效连接、跨 scope 漂移、混合实例不标识 | 新步骤命中新 Pod，旧证据仍保留旧 Pod 来源 |
| Capability 缺失或 revision 改变 | 返回 `need_action` 或拒绝执行，并要求重新生成计划/修复注册 | 任意 shell fallback、继续使用过期 plan | 不创建假失败 run |
| Profiler 拒绝、超时或确认过期 | 不执行 Profiler；允许用已有 Evidence 生成部分报告或重新发起新确认 | 复用过期 token、静默采样 | 报告标记 `cpu_profile` 缺失 |
| 重复确认或并发执行 | 原子 claim；一个请求执行，其余返回 running 或既有终态 | 创建多个 task_logs/artifact | 同 action 最多 1 个 run |
| Model Gateway 不可用 | builtin 保留确定性分析/计划或给出结构化不可用；不得伪造模型结论 | 把错误文本写入 Evidence | 已有执行事实仍可查看和报告 |
| 显式 AgentScope 缺失/错版/超时 | fail closed，记录安全的失败类别；用户可由管理员切回 builtin 后新建/重规划 | 同请求静默回退 builtin、泄漏 provider 错误 | AgentScope 未产生任何真实执行权限 |
| 数据库不是空库或初始化中断 | 启动失败并提示备份、清理、空库重建；中断后再次以空库重建 | 原位补列、半成品继续服务 | 健康检查不通过，数据库无静默修改 |
| Profiler 产物缺失或损坏 | Evidence 标记 artifact unavailable，报告列入 unresolved item | 返回可下载成功或伪造路径 | API 不提供失效下载链接 |

## 6. 非目标

本版本 明确不包含：

- 旧数据库升级、迁移脚本、数据兼容或回滚迁移。
- 多实例、HA、多副本 Web 服务、共享 SQLite、分布式锁或跨实例任务接管。
- AgentScope 隔离 Worker、沙箱、第三方 Python runtime driver。
- AgentScope 多 Agent 团队协作（`SubAgentTemplate + TeamCreate + AgentCreate + TeamSay`）。
- live MCP client、执行器或凭据进入 AgentScope Toolkit。
- 完整 Skill 包导入、SkillViewer、LocalWorkspace、全目录 digest 的正式交付。
- 任意 shell、自主高风险操作、heapdump、Pod 重启、JVM 参数修改或在线修复。
- 新诊断域、大规模 UI 重构、WebSocket 改造、能力市场或拖拽编排。
- 自动把候选记忆提升为 confirmed memory。

## 7. 总体验收标准

本版本 仅在以下条件全部满足时可标记发布：

- [ ] 空数据库可重复初始化并成功启动；非空旧库被明确拒绝，未执行原位升级。
- [ ] 单实例部署和重启恢复通过；发布材料未暗示 HA 或多副本支持。
- [ ] Python 3.11+ 在 CI、Docker、运行校验和说明中完全一致。
- [ ] 默认 builtin 无 AgentScope 依赖即可完成核心链路。
- [ ] 可选 AgentScope 精确为 `2.0.4.post1`，同进程单角色、纯数据边界、显式失败关闭通过。
- [ ] CI 全量测试 0 failed、无无效 pytest 配置警告；当前文档架构契约失败已清零。
- [ ] 默认镜像与 AgentScope 可选镜像均完成 blocking build 和 smoke test。
- [ ] CPU 高真实纵向验收满足[第 4 节](#4-cpu-高真实纵向验收)全部通过标准。
- [ ] session/plan/action/run/Evidence/report 链路可回放，`task_logs.id == run_id`。
- [ ] 进程重启、Pod 变化、步骤失败、重复确认、过期确认和运行时失败恢复符合[第 5 节](#5-失败恢复场景)。
- [ ] facts、inferences、unresolved_items 分层正确，模型输出不作为独立 Evidence。
- [ ] 公共 API、事件、Evidence、报告和日志通过敏感信息泄漏测试。
- [ ] 文档完整性扫描、架构契约测试和 `git diff --check` 全绿。
- [ ] 发布证据能够定位到镜像、配置、测试结果和真实 CPU 验收 run/artifact/report。
