# 主动式诊断 — 任务对账与增量任务

> 历史记录，保留当时的判断和验收依据。当前功能见[文档导航](../README.md)，最新实测见[验收记录](../plans/2026-12-28-arthas-reliability-verification.md)。

> **文档定位**：本文**不替代** [`docs/plans/2026-11-22-proactive-diagnosis-architecture-and-tasks.md`](2026-11-22-proactive-diagnosis-architecture-and-tasks.md)（下称“11-22 任务书”），而是在它之上做两件事：① 对照当前代码逐项核对任务完成状态；② 补充它尚未覆盖的增量任务。五层架构与 Agent / 大模型 / 人工确认职责表以 11-22 任务书为准，本文只追加约束。
> **范围**：方案 A（任务全部落在 [`docs/MVP_ARCHITECTURE.md`](../MVP_ARCHITECTURE.md) 非目标线以内）。主干为“收口现有链路”；大模型取证提议仅二期借用有界的一小块；常驻轻量采样与其余非目标进入后续门禁清单（[§5](2026-11-23-proactive-diagnosis-status-and-delta.md#5-门禁与边界依据-agentsmd-与-mvp-非目标)）。
> **本文只做设计与任务拆解，不改运行时代码，不生成测试代码。**
> **核对基线**：分支 `codex/intelligent-diagnosis-platform`，HEAD `7eaa9f3` + 工作区未提交变更（2026-11-23）。
> **核对方法与置信度**：用 `git grep` 核对符号是否存在，并精读了 `anomaly_detector.py` 触发逻辑、`evidence_hub.py` 主动预检/GC 入链、`diagnosis_planner.py` 角色映射。**“符号存在”不等于“验收标准达成”**，凡未精读验收细节的一律标“未核实”。

---

## 1. 11-22 任务书对账

| 任务 | 现状 | 证据 | 剩余 / 未核实 |
|---|---|---|---|
| T1.1 异常联动自动预检 | **已落地** | [`services/anomaly_detector.py:686-730`](../../services/anomaly_detector.py#L686-L730)：severity ≥ warning、cluster/namespace/pod 必填、按 pod+规则 15 分钟冷却、线程异步；`evidence_hub.py:307 trigger_proactive_triage` 自动建会话并 `advance`，随后 WS 推送简报与 webhook | 任务书要求的 `trigger_source="anomaly_auto"` 标记与幂等会话**未做**（现按 uuid 新建，靠冷却去重）；冷却状态在进程内存，重启即失；会话以首个 admin 身份创建 |
| T1.2 GC 纳入治理链 | **部分** | [`server.py:2309`](../../server.py#L2309) 调用 `evidence_hub.py:383 record_gc_facts`，将解析结果写入 Evidence 事件流 | `run_id` 缺省为 hub 自生成的 `gc-<hex>`，**未核实**是否注册 `gc_log_analyze` 能力并经 SafetyGate → ActionExecutor → Task Center 产生 run_id |
| T1.3 K8s Event / 容器日志适配 | **部分** | `contracts.py:146-147` 已注册 `container_log`、`kubernetes_event` 证据类型 | `evidence_adapter_registry.py` 只看到通用注册类，**未核实**Warning 原因、OOMKilled/重启次数、ERROR 日志 Top 模式的摘要适配 |
| T1.4 工具分发 | **部分** | `tool_distribution_gateway.py:191-206` 已有 `uname -m` 与 musl 探测 | Pod 侧真实文件/磁盘校验、`distribution_required` 一键分发并续跑、批量视图均未核实 |
| T2.1 模型网关默认注入 | **已落地** | `agent_coordinator_factory.py:22-24` | — |
| T2.2 事实—推理强引用 | **大部分** | `contracts.py:1790 supporting_evidence_ids`；Hub 回写校验引用的 evidence_id，并拒绝 command/shell/script/sql 字段 | `requires_human_decision` 未单独核实 |
| T2.3 前端主动式工作台 | **进行中（未提交）** | `agent-chat.js:104-107` 的 `proactiveBriefs` / `handleProactiveBrief`；`toolbox.js`、`websocket-client.js`、`index.html` 已改；[`tests/test_frontend_proactive_bridge.py`](../../tests/test_frontend_proactive_bridge.py) 未跟踪 | 事实 ↔ 推理双向高亮、确认卡信息完整度未核实 |
| T2.4 MCP 开放证据包 | **大部分** | `mcp_server.py:249`、`:260` 定义 `diagnosis_list_sessions`、`diagnosis_get_evidence_bundle` | `diagnosis_get_scope_context` 与 `resources/list/read` 未逐项核实 |
| T2.5 统一分析回传 | **已落地** | `api/agent.py:1530 POST /api/agent/sessions/<id>/feedback`；`services/mcp_server.py:429 diagnosis_submit_analysis`；`evidence_hub.py:270 _refresh_report` 触发 `ReportWriter.regenerate`，REST/MCP 返回 `report_status` / `report_id` / `report_version` | 外部结论仅以带来源和当前计划证据引用的 `inference` 投影，不改 `facts` 或确定性 `correlation_inferences`；无有效引用进 `unresolved_items`。真实 HolmesGPT + 模型诊断质量与 C3 仍未验收 |
| T2.6 主动事件通知 | **部分** | `evidence_hub.py:278 notify_external_webhooks`、`:372` 推送 `evidence_bundle_ready` | SSE 未核实 |
| T3.1 记忆候选晋升 | **后端已落地** | `api/knowledge.py:327 POST /memory-candidates/<id>/promote` | 前端一键审核卡未核实；`memory_candidate_extractor.py` 有未提交修改 |
| T3.2 Playbook / 案例主动匹配 | **部分** | `diagnosis_planner.py:212-213` 已读取 `playbooks` 与 `episodic_cases` | “命中历史同类故障模式”标注与优先推荐未核实 |
| T4.1 角色发布状态收敛 | **未做** | 13 个角色全部为 `published`（`data/config/agents/diagnosis/roles/*.yaml:18`） | 见 D7/D8：先对账再决定，不盲目降级 |
| T4.2 权威文档同步 | **进行中** | [`llms.txt`](../../llms.txt) 有未提交修改 | 见 [§2](2026-11-23-proactive-diagnosis-status-and-delta.md#2-11-22-任务书-12-需订正的断点) |

## 2. 11-22 任务书 [§1.2](2026-11-22-proactive-diagnosis-architecture-and-tasks.md#12-为什么现在还是人去机械找答案四大断点) 需订正的断点

- **断点 1（发现与诊断断层）已关闭**：检测器现在会自动建会话并推进低风险预检，不再需要人手动建会话。
- **断点 2（采集旁路）部分关闭**：GC 结果已写入受治理 Evidence，但 run_id 是否来自 Task Center 未核实；K8s Event / 容器日志的摘要适配仍待确认。
- **断点 3（前端大模型衔接）后端已关闭**：模型网关默认注入、Hub 回传契约都在，前端交互仍在进行中。
- **断点 4（知识飞轮）后端接口在，前端闭环与“同类命中提示”待做**。

真正还没解决的缺口集中在三处：**触发源只有指标阈值**、**只有 `cpu_high` 有专用确定性路径**、**告警按 Pod 线性放大**。下面的增量任务围绕这三处。

## 3. 增量任务（均在 MVP 非目标线以内）

### Milestone A：触发源与去噪 —— 让“发现”不只靠指标阈值

核对结果：`anomaly_detector.py` 对 OOM、重启、CrashLoop、`kubernetes_event`、baseline、trend 的匹配为零，即触发源确实只有指标快照阈值。

| 编号 | 任务 | 改动范围 | 完成标准 |
|---|---|---|---|
| D1 | K8s Warning Event 与容器/Pod 状态作为触发源（OOMKilled、CrashLoopBackOff、BackOff、探针失败、Evicted、FailedScheduling） | [`services/anomaly_detector.py`](../../services/anomaly_detector.py)（新增事件与状态规则类型，复用既有去重 + 冷却 + triage 链）；Event 与状态采集复用现有 Pod 监控 | Warning Event 至少覆盖 `BackOff`、`Unhealthy`/探针失败、`FailedScheduling`；状态信号至少覆盖 `OOMKilled`、`CrashLoopBackOff`、`Evicted`。同一 Pod 的同类信号在冷却窗口内只触发一次预检；Event 原文进入 `kubernetes_event` Evidence，状态快照进入 `pod_snapshot` Evidence，不把状态伪造成 Event；没有 Warning Event 时也必须能仅凭容器/Pod 状态触发 |
| D2 | 容器重启次数增量触发 | [`services/anomaly_detector.py`](../../services/anomaly_detector.py)（复用 D1 的状态采集、去重 + 冷却 + triage 链） | 重启计数较上次采样增加即视为异常信号；首次观测不触发 |
| D3 | 进程内滚动基线偏离触发（CPU、堆、GC 停顿） | [`services/anomaly_detector.py`](../../services/anomaly_detector.py) | 默认保留近 20 个采样，至少 10 个样本才启用；当前值 > 中位数 + 3 × 1.4826 × MAD 时判定上偏，MAD = 0 时不产生基线偏离，固定阈值规则不受影响；**窗口只在内存、不落库、不新增表**，重启丢失并在文档注明 |
| D4 | 变更关联：预检附带该 Workload 最近 30 分钟的发布/配置变更 | [`services/agent_harness/evidence_collector.py`](../../services/agent_harness/evidence_collector.py)、`evidence_adapter_registry.py` | “刚发布过”作为一等事实出现在 EvidenceBundle，可被 `CorrelationAnalyzer` 引用 |
| D5 | 告警风暴合并：同 Workload 多 Pod、同规则同时触发时只建一个 Workload 级会话 | [`services/anomaly_detector.py`](../../services/anomaly_detector.py)、`scope_resolver.py` | 现冷却键是 `cluster/ns/pod:rule`，会随 Pod 数线性放大；合并后每个 Workload + 规则在冷却窗口内最多一次预检 |
| D6 | 补齐 T1.1 遗留：会话 `trigger_source` 标记、幂等创建、会话归属与可见性 | `evidence_hub.py`、[`services/agent_harness/session_store.py`](../../services/agent_harness/session_store.py)、REST/MCP 会话读取入口 | 主动会话由无登录权限的系统服务账户持有，可与人工会话区分；同一事件重复触发不产生重复会话；按集群/Namespace 授权判断可见性，REST/MCP 共用同一判断，owner 不再个人化；不预设新增表 |

### Milestone B：场景覆盖 —— 从 `cpu_high` 一条路径到多场景，以数据驱动

核对结果：`diagnosis_planner.py` 的 `_ROLE_SOURCE_TO_REGISTRY` 已把角色声明的能力来源映射到网关来源，且有 `unbound_capability_requests` 可观测；但规划器对 `cpu_high` 走专用确定性路径，其他场景走通用角色路径，**实际绑定率没有数据**。

| 编号 | 任务 | 改动范围 | 完成标准 |
|---|---|---|---|
| D7 | 角色—能力绑定对账 | [`services/agent_harness/diagnosis_planner.py`](../../services/agent_harness/diagnosis_planner.py) 旁新增只读诊断入口 | 对 13 个 published 角色，输出“每条能力请求 → 是否解析到已注册能力（reference_id）”的报告；这是诊断命令，不是测试代码 |
| D8 | 按对账结果落地 | `data/config/agents/diagnosis/roles/*`、`capability_registry.py` | 可绑定的角色保持 `published` 并补确定性路径，严格按 `memory-oom` → `gc` → `thread-concurrency` 顺序落地（已有 heap/gc/thread 解析器支撑）；确实无法绑定的降为 `draft`。GC 场景必须先完成 T1.2，使用 Task Center 产生的 `run_id`，不得把 Hub 自生成的 `gc-<hex>` 视为治理链闭环。**取代 T4.1“凭感觉降级”** |
| D9 | 把 `_build_cpu_high_plan` 抽成“症状 → 必采证据 → 解析器 → 关联规则”的声明式模板 | `diagnosis_planner.py` | `memory-oom`、`gc`、`thread-concurrency` 复用同一模板，不再每个场景手写 planner 分支；仍遵守单编排器 |

### Milestone C：有界的大模型取证提议（二期，借用方案 2 的一小块）

| 编号 | 任务 | 改动范围 | 完成标准 |
|---|---|---|---|
| D10 | 有界提议循环：大模型提议下一步取证 → 校验 → 执行 → 新证据 → 再提议 | `evidence_hub.py`、`diagnosis_run_orchestrator.py`、`safety_gate.py` | 循环与预算由单编排器持有，模型不自主调用工具；提议只能引用 playbook 白名单内的 `capability_id` + 参数（沿用 Hub 对自由命令字段的拒绝）；默认每会话最多 3 轮、每轮最多 1 个低风险动作，超限转人工；中/高风险仍出确认卡 |

### Milestone D：知识沉淀收口（无向量检索，人工确认晋升）

| 编号 | 任务 | 改动范围 | 完成标准 |
|---|---|---|---|
| D12 | 确定性症状指纹匹配历史 | `knowledge_context_loader.py`、`diagnosis_planner.py` | 以“规则名 + 证据类型 + 热点类”三元组匹配同 Scope 的 PLAYBOOKS 与案例；简报标注“曾发生”；即完成 T3.2 |
| D13 | 记忆候选前端审核卡 + 晋升后采纳统计 | `static/js/components/*`、[`api/knowledge.py`](../../api/knowledge.py) | 前端可编辑确认并一键晋升；晋升记录审核人与来源 `report_id` / `run_id`；按 Scope + 规则统计晋升后来源建议的采纳/驳回次数，反馈来自 D14，不新增统计表 |
| D14 | 人对结论的采纳 / 驳回反馈 | [`api/agent.py`](../../api/agent.py)、`memory_candidate_extractor.py` | 反馈回写来源候选的置信度标记与采纳/驳回计数；已晋升条目只累计反馈，**不自动晋升或撤销晋升**（自动晋升是非目标） |

> 编号 D11 预留，未使用。

## 4. 对 11-22 职责表的追加约束

- **确定性代码独占**：触发判定、去重/冷却/合并、Scope 解析、采集执行、工件解析、证据关联、evidence_id 生成与校验、风险分级。
- **大模型独占**：假设排序、因果解释、白名单内的下一步取证提议、Playbook 摘要。大模型**不得**下发命令、提供事实、直接晋升知识或决定风险等级。
- **人独占**：中/高风险动作批准、业务语义裁决（如缓存增长是正常还是泄漏）、知识晋升、Scope 歧义确认。
- **三条判定规则**：① 能用阈值、规则、解析器确定的，不交给大模型；② 只有能被 evidence_id 验证的才算“结论”；③ 影响线上状态或沉淀为长期知识的，必须经人。
- **有界提议不是自由探索**：D10 的循环、轮次和动作预算由确定性编排器持有；模型只根据当前 EvidenceBundle 提议下一步，不能自主调用工具、扩大 Scope 或绕过 SafetyGate。

## 5. 门禁与边界（依据 AGENTS.md 与 MVP 非目标）

**本文未触碰的方向性决策**：Python 最低版本、同进程/隔离部署、数据库权威、旧库兼容迁移。D3 刻意用进程内窗口，就是为了不新增表、不触发“旧库原位升级”（MVP 非目标）。

**本轮明确不做的非目标**：RAG / 向量检索知识库、记忆自动晋升后台任务、多智能体并行委派、Model Gateway 多模型路由、多实例 / 分布式锁、live 外部 MCP 默认启用。

**后续门禁清单（每项需用户逐项拍板，不在本文决定）**：

| 编号 | 事项 | 为什么是门禁 |
|---|---|---|
| G-1 | 常驻轻量采样（事发前证据与前后 diff） | 给生产 Pod 增加开销；涉及数据保留与库权威 |
| G-2 | 记忆自动晋升 | MVP 非目标 |
| G-3 | 知识向量检索 | MVP 非目标 |
| G-4 | 多 Agent 并行委派 | MVP 非目标 |
| G-5 | 冷却 / 基线状态持久化 | 涉及新增表与旧库兼容迁移；多实例一致性 |

## 6. 决策状态

**已确认**：
- 演进主线为“先身份与去重，再扩触发源；先确定性场景，再有界模型提议”。
- D5 按 Workload + 规则合并，同 Workload 多 Pod 的同规则异常在冷却窗口内只建一个 Workload 级会话。
- D6 使用无登录权限的系统服务账户作为主动会话 owner，按集群/Namespace 授权控制可见性，不依附个人管理员，不预设新增表。
- D1 保留上述六类信号，按真实来源拆为 Warning Event 与容器/Pod 状态两类；`OOMKilled`、`CrashLoopBackOff` 等不得只从 Event 文本判定，状态快照与 Event 分别落入对应 Evidence 类型。
- D8 确定性场景按 `memory-oom`（堆/OOMKilled）→ `gc`（频繁或长停顿）→ `thread-concurrency`（死锁/锁竞争/线程暴涨）顺序落地，复用现有 heap/gc/thread 解析器。
- 主动预检保持 severity ≥ `warning` 即触发；先由 D5/D6 完成去重、合并与可见性约束，再扩触发源。
- `gc_log_analyze` 允许作为 `low` 风险能力自动执行，但仅限有界只读 GC 日志分析，必须经 CapabilityRegistry → SafetyGate → ActionExecutor → Task Center 产生 `run_id`，禁止自由命令与任意文件读取。
- 方案 3 常驻采样仅保留为 G-1 门禁项，不在本轮设计或实施。

**待确认**：无。后续若触及 [§5](2026-11-23-proactive-diagnosis-status-and-delta.md#5-门禁与边界依据-agentsmd-与-mvp-非目标) 门禁项，需另行逐项确认。

## 7. 建议顺序与依赖

`D6 → D5 → D1 / D2 → D7 → D8 / D9 → D3 / D4 → D10 → D12 → D14 → D13`

先补会话身份、幂等与可见性（D6），再做 Workload 级去噪（D5），随后扩事件和重启触发源（D1、D2），否则新触发源会放大重复会话与告警风暴；先对账（D7）再决定每个角色是补路径还是降级（D8），并用声明式模板复用确定性路径（D9）；D8 的 GC 场景另受 T1.2 治理链闭环前置约束，未产生 Task Center `run_id` 前不得验收；基线偏离与变更关联（D3、D4）在主干稳定后接入；D10 依赖 D8/D9 的确定性路径稳定后再开；先打通人的采纳/驳回反馈（D14），再交付依赖该反馈的晋升后采纳统计（D13）。

## 8. 评审通过后的下一步

评审通过后，按 [§7](2026-11-23-proactive-diagnosis-status-and-delta.md#7-建议顺序与依赖) 顺序拆出带验收标准的实施计划，再进入开发。测试代码按你的要求推迟到架构与任务确认之后。
