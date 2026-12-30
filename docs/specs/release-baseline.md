# [Phase 6.5](release-baseline.md) 可交付基线收口 — 增量 PRD

**文档状态**：待实施 / 发布门禁权威  
**目标发布日期**：2026-08-01  
**Project Name**：`k8s_arthas_release_baseline`<br>
**Language**：中文  
**Programming Language / Stack**：Python 3.11+、Flask、SQLite、原生 JavaScript、Kubernetes、Arthas；可选 `agentscope==2.0.4.post1`  

## 1. 原始需求与已锁定决策

Phase 6.5 不扩展新的诊断域，目标是把现有 Diagnosis Agent Harness、Diagnosis Role Framework、Capability Gateway、SafetyGate、Task Center、Evidence 与版本化报告能力收口为可安装、可验证、可失败恢复的单实例发布基线。

以下决策为本阶段不可变更约束：

1. **数据库仅支持空库重建**：不承诺、不测试、不提供旧库原位升级或数据迁移。
2. **仅支持单实例交付**：不支持多副本、HA、跨实例调度或共享 SQLite。
3. **运行时默认 builtin**：`AGENT_ROLE_RUNTIME=builtin` 为默认生产路径。
4. **AgentScope 为同进程可选项**：显式启用时使用受信任、精确锁版的单诊断角色 adapter；本阶段不建设隔离 Worker。
5. **正式运行基线**：Python 3.11+，AgentScope 精确版本为 `agentscope==2.0.4.post1`。
6. 所有真实动作仍唯一经过：

```text
CapabilityRegistry
  -> SafetyGate
  -> ActionExecutor
  -> Task Center
  -> task_logs.id（对外 run_id）
  -> Evidence
```

## 2. 当前基线与主要差距

截至本文编写时，当前仓库状态表明核心纵向能力已具备，但尚不满足正式发布门禁：

- `Dockerfile` 已使用 `python:3.11`，并通过 `INSTALL_AGENTSCOPE=true` 可选安装 [`requirements-agentscope.txt`](../../requirements-agentscope.txt)。
- [`requirements-agentscope.txt`](../../requirements-agentscope.txt) 已精确锁定 `agentscope==2.0.4.post1`；默认镜像不强制安装 AgentScope。
- builtin 核心、CPU 自动执行、真实 MCP/Task Center 纵向与主链收敛测试抽样结果为 **14 passed**；存在 `asyncio_mode` 未识别警告，测试环境依赖仍需收口。
- 当前文档完整性扫描结果为 **74 documents、0 exact duplicate、0 broken relative link、0 old filename reference**。
- 架构契约聚合抽样为 **30 passed / 6 failed**；失败集中于压缩后文档路径和归档引用仍被旧测试断言，不属于业务执行链失败，但仍阻断发布。
- CI 工作流仍使用 Python 3.10，与 Python 3.11+ 正式基线冲突；Docker job 仍为 non-blocking，不能作为发布证明。
- 当前 Schema 安装逻辑仍包含旧库缺列补齐和原位 `ALTER TABLE` reconcile 语义，与“只支持空库重建”决策冲突，必须在发布前收口为明确的空库契约。

## 3. 产品目标

1. **形成可重复交付基线**：在全新环境、空 SQLite 数据库和单实例部署条件下，安装、启动、健康检查与核心诊断流程可重复通过。
2. **证明真实诊断闭环**：以 Java 服务 CPU 高为纵向验收场景，真实完成问题理解、计划、低风险执行、Profiler 确认、Evidence、报告和候选记忆链路。
3. **确保失败可控且可恢复**：进程重启、目标 Pod 变化、步骤失败、重复请求、AgentScope 不可用等情况下，不重复执行危险动作、不产生伪 Evidence，并向用户提供明确恢复路径。

## 4. 用户故事

1. **As a SRE, I want** 在全新单实例环境中用空库启动平台，**so that** 我可以获得可预测、无需历史迁移的部署结果。
2. **As a Java developer, I want** 用自然语言发起 CPU 高诊断并自动完成低风险采集，**so that** 我能快速得到热点线程、堆栈和 JVM 上下文。
3. **As an operator, I want** 在 CPU Profiler 执行前看到风险、目标和时长并显式确认，**so that** 中风险采样不会被 Agent 自主执行。
4. **As an auditor, I want** 每个真实动作都有唯一 `run_id`、目标快照、Evidence 和报告引用，**so that** 诊断结论可追溯、可复核。
5. **As an administrator, I want** builtin 默认可用且 AgentScope 可选启用、失败关闭，**so that** 可选运行时故障不会改变默认部署语义或绕过安全边界。

## 5. 需求池

### 5.1 P0 — Must Have

| ID | 需求 | 可度量要求 |
|---|---|---|
| P0-01 | Python 正式基线统一 | 本地校验、CI、Docker 和发布说明均使用 Python 3.11+；不得再以 Python 3.10 作为通过证据。 |
| P0-02 | 空库重建契约 | 数据库文件不存在或确认为空时可一次性建表和 seed；检测到旧库/非空非当前库时必须 fail closed，并返回备份、删除旧库、重建的操作说明；不得执行或宣称支持原位升级。 |
| P0-03 | 单实例部署契约 | 发布清单只启动 1 个应用实例；SQLite、任务调度、确认令牌和事件消费均按单实例承诺；健康检查通过后才可对外服务。 |
| P0-04 | builtin 默认运行时 | 未配置 `AGENT_ROLE_RUNTIME` 时必须选择 builtin；默认镜像不依赖 AgentScope 即可启动并完成 CPU 主链。 |
| P0-05 | AgentScope 可选同进程运行时 | 仅服务端可信配置可选择 AgentScope；必须精确校验 `2.0.4.post1`，使用 Python 3.11+；缺失、错版、超时或输出不合规时 fail closed，显式选择时不得静默回退 builtin。 |
| P0-06 | AgentScope 权限边界 | AgentScope 只接收清洗后的纯数据、角色定义与 capability descriptors/proposals；不得获得 live MCP client、Skill handler、shell/kubectl/Arthas executor、Task Center runner、凭据、数据库或 Evidence writer。 |
| P0-07 | CPU 高确定性计划 | `cpu_high` 必须形成固定顺序：`jvm_dashboard -> thread_top -> thread_stack -> jvm_info -> profiler_cpu`；前四步为低风险自动执行，Profiler 为中风险且必须确认。 |
| P0-08 | 真实执行与 Evidence | 每个已执行步骤必须创建真实 `task_logs.id`，API 对外以同值作为 `run_id`；Evidence 必须记录 session、plan、action、scope/target snapshot、状态和 source reference。 |
| P0-09 | 报告事实分层 | 报告必须区分 `facts`、`inferences`、`unresolved_items`；模型或角色文本只能作为 inference，不能独立成为事实。 |
| P0-10 | 幂等与重复提交保护 | 同一 persisted `action_id` 的并发、重复确认或页面重试最多创建一个真实 run；已完成请求重放返回原终态，不再次执行。 |
| P0-11 | 安全与隐私 | 公共 API、AgentEvent、Evidence 和报告不得泄露 MCP token、模型密钥、`connection_id`、原始敏感命令输出或 provider 错误详情。 |
| P0-12 | 发布测试收口 | 全量自动化测试、文档契约、文档完整性、Docker build/smoke、CPU 真实纵向验收和 `git diff --check` 全部通过；不得以“历史失败”方式放行未登记失败。 |

### 5.2 P1 — Should Have

| ID | 需求 | 可度量要求 |
|---|---|---|
| P1-01 | 发布前置检查命令 | 提供单一 preflight 输出 Python、数据库状态、运行时选择、AgentScope 精确版本、kubectl、配置目录和写权限，任一 P0 条件不满足时退出非 0。 |
| P1-02 | 诊断恢复操作 | 工作台对 `partial / failed / need_action / needs_confirmation / running` 提供明确的“继续安全步骤、重新解析目标、重新生成计划、转人工诊断”动作。 |
| P1-03 | 发布证据包 | 保存测试摘要、镜像 digest、配置摘要、CPU 验收的 session/plan/run/report/artifact 标识及脱敏日志，便于复核。 |
| P1-04 | 报告降级 | Profiler 被拒绝或不可用时仍可生成部分报告，但必须标记 `cpu_profile` 缺失、降低置信度并列出下一步。 |

### 5.3 P2 — Nice to Have / 后续阶段

- 自动生成发布检查报告页面。
- 更完善的跨 scope 故障回放和诊断效果指标。
- AgentScope 团队 API、多诊断角色并行协作。
- 完整 Skill 包、SkillViewer、LocalWorkspace 与全目录 digest 集成。
- 隔离 Worker、真实 MCP 直连或第三方运行时隔离。

## 6. UI Design Draft

Phase 6.5 不重做页面，沿用 Session-backed Agent Workbench，重点补齐状态可见性：

1. **Scope Context Bar**：展示稳定 scope、当前实际 Pod/容器快照、能力就绪状态；不得公开内部 connection id。
2. **Diagnosis Timeline**：按“问题分析 → 角色分析 → 计划 → 自动执行 → 待确认 → Evidence → 报告”排序。
3. **Profiler 确认卡**：必须显示 `action_id` 对应的能力名称、目标 Pod/容器、`duration=30`、`event=cpu`、风险说明和预期产物（`collapsed` 采样文件及其结构化事实 sidecar）；客户端只提交确认，不得改写参数或目标。MCP `profiler_cpu` 复用同一受治理链且只接受 collapsed，不能以 `output_format=html` 覆盖；可视化火焰图仍走既有诊断/任务中心路径。
4. **失败恢复卡**：显示失败步骤、已完成 Evidence、未执行步骤、原因码和允许的恢复动作；禁止用普通“重试”按钮无条件重复真实动作。
5. **报告区域**：展示报告版本、事实、推理、未决项、缺失证据、run 引用和产物下载入口。

## 7. 发布门禁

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

按[第 8 节](#8-cpu-高真实纵向验收)完成一次无 mock 的可复核验收；缺少真实 Kubernetes Java Pod、Arthas、Task Center run 或真实 Profiler 产物时不得通过。

### G6 — 文档与仓库门禁

- [`tools/check_docs_integrity.py`](../../tools/check_docs_integrity.py)：0 broken relative link、0 active/archive exact duplicate。
- 权威文档、路线图、运行时 pin、Docker/CI 与发布说明口径一致。
- `git diff --check` 退出 0。
- 发布候选提交不得包含临时数据库、密钥、运行日志、Profiler 私有产物或无关工作区改动。

## 8. CPU 高真实纵向验收

### 8.1 验收环境

- 1 个 Phase 6.5 平台实例，使用全新空 SQLite 库。
- 1 个可访问的 Kubernetes 集群。
- 1 个单副本 Java 测试 workload，容器内存在可持续制造 CPU 热点的方法，并可建立真实 Arthas 连接。
- 默认先用 builtin runtime 完成强制验收；若交付 AgentScope 可选镜像，再用 AgentScope lane 复跑“分析与计划”阶段，真实执行链保持不变。

### 8.2 验收步骤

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

### 8.3 通过标准

- 五步顺序、风险策略和参数符合固定契约。
- 至少四个低风险动作产生真实 run；Profiler 确认后产生独立真实 run 和 collapsed 产物。
- 每条事实均可追溯到 Evidence/source ref/run；报告中不存在无引用的确定根因。
- 实际热点线程和测试负载的热点方法能够在 thread stack 或 profiler 证据中命中。
- 重复刷新页面或重复提交确认不会产生第二个 Profiler run。
- 全链公共数据不泄露 token、secret、connection id 或原始敏感日志。

## 9. 失败恢复场景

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

## 10. 非目标

Phase 6.5 明确不包含：

- 旧数据库升级、迁移脚本、数据兼容或回滚迁移。
- 多实例、HA、多副本 Web 服务、共享 SQLite、分布式锁或跨实例任务接管。
- AgentScope 隔离 Worker、沙箱、第三方 Python runtime driver。
- AgentScope 多 Agent 团队协作（`SubAgentTemplate + TeamCreate + AgentCreate + TeamSay`）。
- live MCP client、执行器或凭据进入 AgentScope Toolkit。
- 完整 Skill 包导入、SkillViewer、LocalWorkspace、全目录 digest 的正式交付。
- 任意 shell、自主高风险操作、heapdump、Pod 重启、JVM 参数修改或在线修复。
- 新诊断域、大规模 UI 重构、WebSocket 改造、能力市场或拖拽编排。
- 自动把候选记忆提升为 confirmed memory。

## 11. 总体验收标准

Phase 6.5 仅在以下条件全部满足时可标记发布：

- [ ] 空数据库可重复初始化并成功启动；非空旧库被明确拒绝，未执行原位升级。
- [ ] 单实例部署和重启恢复通过；发布材料未暗示 HA 或多副本支持。
- [ ] Python 3.11+ 在 CI、Docker、运行校验和说明中完全一致。
- [ ] 默认 builtin 无 AgentScope 依赖即可完成核心链路。
- [ ] 可选 AgentScope 精确为 `2.0.4.post1`，同进程单角色、纯数据边界、显式失败关闭通过。
- [ ] CI 全量测试 0 failed、无无效 pytest 配置警告；当前文档架构契约失败已清零。
- [ ] 默认镜像与 AgentScope 可选镜像均完成 blocking build 和 smoke test。
- [ ] CPU 高真实纵向验收满足[第 8 节](#8-cpu-高真实纵向验收)全部通过标准。
- [ ] session/plan/action/run/Evidence/report 链路可回放，`task_logs.id == run_id`。
- [ ] 进程重启、Pod 变化、步骤失败、重复确认、过期确认和运行时失败恢复符合[第 9 节](#9-失败恢复场景)。
- [ ] facts、inferences、unresolved_items 分层正确，模型输出不作为独立 Evidence。
- [ ] 公共 API、事件、Evidence、报告和日志通过敏感信息泄漏测试。
- [ ] 文档完整性扫描、架构契约测试和 `git diff --check` 全绿。
- [ ] 发布证据能够定位到镜像、配置、测试结果和真实 CPU 验收 run/artifact/report。

## 12. 待确认事项

无。当前发布边界、数据库策略、部署形态、运行时选择、Python/AgentScope 版本和 CPU 纵向验收口径均已明确。
