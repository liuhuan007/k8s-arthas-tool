# K8s Arthas 智能诊断平台 — 主动式诊断架构设计与开发任务书

> 历史记录，保留当时的判断和验收依据。当前功能见[文档导航](../README.md)，最新实测见[验收记录](../plans/2026-12-28-arthas-reliability-verification.md)。

> **文档定位**：承接 `plain-vault-lamprey.md` 的基础盘点，结合当前代码库已落地的工件理解层（`services/evidence_parsers/`）与单编排器治理链（`services/agent_harness/`），从顶层重构“感知 → 采集 → 诊断 → 定位 → 建议 → 知识沉淀”的端到端架构，明确 **Agent（确定性系统） / 大模型（LLM） / 人工确认（HITL）** 三者边界，实现从“人去机械找答案”到“系统主动发现问题并给出建议”的范式转变。
> **范围约束**：本文仅完成顶层架构设计与开发任务拆解，**暂不生成测试代码**。

---

## 1. 现状对齐：已具备的底座与当前核心断点

### 1.1 已落地的底座（直接复用，不重复造轮子）
1. **工件理解层已就绪**：`services/evidence_parsers/` 已实现 `cpu_profile.py`（collapsed 栈 top-N 热点）、`gc_log.py`（JDK 8 / JDK 9+ 统一日志停顿与吞吐）、`thread_dump.py`（真实死锁环与锁竞争排名）、`heap_dump.py`（HPROF 浅层与支配树 retained size），且 [`services/agent_harness/contracts.py`](../../services/agent_harness/contracts.py) 已注册对应 `*_facts` 证据类型。
2. **能力契约与 MCP 结构化已打通**：[`services/agent_harness/diagnosis_planner.py`](../../services/agent_harness/diagnosis_planner.py) 已实现 `_ROLE_SOURCE_TO_REGISTRY` 映射与 `unbound_capability_requests` 可观测性；[`services/mcp_server.py`](../../services/mcp_server.py) 的 `profiler_cpu` 默认 `output_format="collapsed"` 返回结构化热点事实并受 `confirmed` 门控。
3. **受治理执行链已成型**：`CapabilityRegistry → SafetyGate → ActionExecutor → Task Center → task_logs.id (run_id) → Evidence → ReportWriter → MemoryCandidateExtractor` 状态机（`diagnosis_run_orchestrator.py`）已存在。

### 1.2 为什么现在还是“人去机械找答案”？（四大断点）
1. **发现与诊断断层**：[`services/anomaly_detector.py`](../../services/anomaly_detector.py) 每 60 秒做阈值检测并推送 WS 告警，但**不会自动创建 `DiagnosisSession` 或启动预检**，告警后仍需人手动去诊断中心建会话、选 Pod、点工具。
2. **采集治理存在旁路**：如 [`llms.txt`](../../llms.txt) 指出的 `/api/gc/analyze`（位于 [`server.py`](../../server.py)）直接返回事实但不写入 `Evidence`、不产生 `run_id`；K8s Event 与容器日志尚未作为标准 Evidence 接入 `evidence_adapter_registry.py`。
3. **前端大模型与 Harness 衔接不完整**：`agent_coordinator_factory.py` 构建 `AgentCoordinator` 时未默认注入 `ModelGateway`（builtin 模式下 `model_gateway=None` 会直接 fail-closed）；前端 [`static/js/components/agent-chat.js`](../../static/js/components/agent-chat.js) 缺少“主动告警收件箱 + 一键确认采样 + 事实/推理对照”的主动式交互流。
4. **知识沉淀未形成飞轮**：`MemoryCandidateExtractor` 产出的 `pending_review` 候选停留在 `data/memory/services/`，缺少前端一键审核晋升为 `MEMORY.md` / `PLAYBOOKS.md` / `diagnosis_cases` 的闭环，也未在下次同类异常时自动高亮历史推荐路径。

---

## 2. 顶层架构设计（参考开源最佳实践）

借鉴云原生可观测与 AIOps 开源项目的核心设计范式：
- **HolmesGPT（CNCF Sandbox）**：以 Alert / Incident 为起点自动触发多源取证（Auto-Triage），再由 LLM 归纳根因与行动建议，而非等待人工输入命令。
- **K8sGPT**：先由确定性 Analyzer 对 K8s 资源、Events、指标做结构化降噪与脱敏提取，再交由 LLM 做语义解释与修复建议。
- **Alibaba Arthas + async-profiler**：零侵入挂载目标 JVM，通过低开销采样与字节码观测产出确定性运行时证据。

### 2.1 五层主动式诊断闭环架构

```text
┌─────────────────────────────────────────────────────────────────────────────┐
│ 1. 感知与主动发现层 (Proactive Detection)                                    │
│    AnomalyDetector (60s 指标/GC/线程规则) + K8s Events + 定时巡检            │
│    ──▶ 触发 Auto-Triage：自动创建 DiagnosisSession + 绑定 DiagnosisScope      │
└─────────────────────────────────────────────────────────────────────────────┘
                                      │
                                      ▼
┌─────────────────────────────────────────────────────────────────────────────┐
│ 2. 受治理采集与工件理解层 (Governed Collection & Parsers)                    │
│    CapabilityRegistry → SafetyGate → ActionExecutor → Task Center (run_id)   │
│    • 低风险自动采集：jvm_dashboard / thread_top / thread_stack / jvm_info /  │
│      pod_status / pod_metrics / gc_analyze / k8s_events / container_logs     │
│    • 工件解析器 (evidence_parsers)：产出结构化 *_facts，失败则标记 corrupt   │
└─────────────────────────────────────────────────────────────────────────────┘
                                      │
                                      ▼
┌─────────────────────────────────────────────────────────────────────────────┐
│ 3. 确定性关联与编排层 (Agent Harness)                                        │
│    ProblemAnalyzer → ContextAssembler (含历史 MEMORY/PLAYBOOKS) →           │
│    DiagnosisPlanner → CorrelationAnalyzer (跨事实关联/冲突/缺口检测) →       │
│    DiagnosisRunOrchestrator (状态机：自动推进至 need_confirmation/completed) │
└─────────────────────────────────────────────────────────────────────────────┘
                                      │
                                      ▼
┌─────────────────────────────────────────────────────────────────────────────┐
│ 4. 受控大模型与多源 Agent 协同层 (Builtin LLM & External Agent Hub)           │
│    • 内置路径：DiagnosisRoleRuntime + ReportWriter (via Model Gateway)       │
│    • 外部路径：MCP Server / Proxy 暴露 EvidenceBundle + ScopeContext 资源；  │
│      外部 Agent 拉取证据分析后，经统一 Feedback Contract 回传结论与建议       │
│    • 通信模式：Pull (MCP Tools/Resources + REST) + Push (SSE / Webhook)      │
│    • 安全边界：仅暴露脱敏后 *_facts 与上下文；回传结论须校验 evidence_ids    │
└─────────────────────────────────────────────────────────────────────────────┘
                                      │
                                      ▼
┌─────────────────────────────────────────────────────────────────────────────┐
│ 5. 人机协同与知识沉淀层 (HITL Workbench & Knowledge Flywheel)                │
│    前端工作台 (agent-chat.js / diagnosis-center.html)：                      │
│    • 推送“主动诊断简报” + “中/高危采样确认卡” + “记忆候选审核卡”           │
│    • 人确认后：执行 profiler_cpu/heapdump/hotfix 或晋升至 MEMORY/PLAYBOOKS   │
└─────────────────────────────────────────────────────────────────────────────┘
```

---

### 2.2 Agent 间通信与 MCP 上下文开放架构（内置 Agent & 外部 Agent 共用底座）

为支持“**本系统负责采集与治理，内置或外部 Agent 负责分析并回传结果**”的解耦模式，平台作为 **Evidence & Governance Hub**，通过统一协议向两类消费者开放：

1. **资料与证据供给（系统 → Agent）**：
   - **MCP 协议层（面向外部 Agent，如 Cursor / Claude / HolmesGPT / 企业 Bot）**：在 [`services/mcp_server.py`](../../services/mcp_server.py) 与 [`api/mcp_proxy.py`](../../api/mcp_proxy.py) 中，除现有的 17 个底层采集工具外，新增**上下文与证据读取能力**（`diagnosis_list_sessions`、`diagnosis_get_evidence_bundle`、`diagnosis_get_scope_context`）及 MCP `resources/read`（如 `diagnosis://sessions/{session_id}/evidence-bundle`、`diagnosis://scopes/{scope_key}/memory`），返回脱敏后的 `*_facts`、`CorrelationResult`、`unresolved_items` 与历史 `MEMORY.md` / `PLAYBOOKS.md`。
   - **主动推送（Push）**：`AnomalyDetector` 自动完成低风险预检后，除通过 WebSocket 通知前端外，支持通过事件流（SSE）或可配置的 Webhook 推送 `session_id` 与 `evidence_bundle_ready` 事件，触发外部 Agent 领单分析。
2. **分析结果回传与校验（Agent → 系统）**：
   - **统一 Feedback 契约**：无论是内置 `DiagnosisRoleRuntime` 还是外部 Agent（调用新增 MCP 工具 `diagnosis_submit_analysis` 或 REST `POST /api/agent/sessions/<session_id>/feedback`），回传载荷统一包含：`agent_source`（`builtin` / `external_mcp`）、`hypotheses`、`root_cause`、`inferences`、`recommendations`、`supporting_evidence_ids`、`suggested_actions`（仅声明能力 ID 与参数，不可含自由命令）。
   - **系统侧确定性把关**：Harness 收到回传后，自动校验 `supporting_evidence_ids` 是否真实存在于当前 Session、经 `sanitize_model_analysis` 与 `SafetyGate` 过滤，再写入 `agent_events` 与版本化 `DiagnosisReport`，最终在前端展示给人工确认。

---

## 3. 核心边界划分：Agent vs 大模型 vs 人工确认

为保证生产安全（fail-closed）、可审计性与结论可信度，系统严格划分三类主体的职责：

| 诊断阶段 | Agent / 确定性系统负责（代码与规则） | 大模型负责（LLM via Model Gateway） | 人需要确认（Human-in-the-Loop） |
|---|---|---|---|
| **1. 问题发现与定界** | • `AnomalyDetector` 阈值/持续时间检测与去重<br>• `ScopeResolver` 将 Service/Workload 解析为当前 Ready Pods<br>• `KnowledgeContextLoader` 加载历史 `MEMORY.md` / `PLAYBOOKS.md` | • 结合自然语言、异常事件与历史案例，做**语义意图归类**与**初始根因假设排序** | • 跨多服务/多 Pod 范围不明确时的**目标 Scope 确认** |
| **2. 快速采集与解析** | • **自动执行低风险只读采集**（`jvm_dashboard`、`thread_top`、`thread_stack`、`jvm_info`、`pod_status`、`pod_metrics`、`gc_analyze`）<br>• `evidence_parsers` 解析 collapsed/GC/Thread/HPROF 为确定性 `*_facts` | • **严禁直接下发命令**<br>• 根据当前 `facts` 缺口与 `unresolved_items`，**推荐下一步高价值动作**（如建议对某热点类执行 `trace_method` 或触发 `profiler_cpu`） | • **中/高风险动作显式确认**（经 `SafetyGate` 确认卡）：`profiler_cpu`、`heapdump`、`trace_method` / `watch_method` 高频观测、`hotfix` |
| **3. 诊断定位与归因** | • `CorrelationAnalyzer` 确定性关联多份 Evidence，识别跨证据冲突与未决项<br>• 强制隔离 `facts` 与 `inferences`，脱敏过滤敏感字段 | • 基于结构化 `facts` + 历史 Playbook，**归纳根因、解释“为什么”、排除无关因素、生成分优先级建议**（每条必须绑定 `evidence_id`） | • **业务语义与因果裁决**（如判断某大对象增长是正常大促缓存还是内存泄漏）<br>• **线上止损/变更执行批准**（重启、扩缩容、热修复） |
| **4. 知识沉淀与复用** | • `MemoryCandidateExtractor` 从报告提取 `pending_review` 候选<br>• `CasePromoter` 生成结构化案例草稿 | • 将本次排障路径、关键指标特征与有效参数提炼为**可读的 Playbook 摘要与复盘建议** | • **记忆晋升审核**（确认将 `pending_review` 写入稳定 `MEMORY.md` / `PLAYBOOKS.md` 或发布 `diagnosis_cases`） |

---

## 4. 开发任务拆解（按依赖顺序，暂不含测试代码）

### Milestone 1：打通“主动发现 → 自动预检”链路（消除人肉触发）
| 任务编号 | 任务名称 | 核心改动文件 | 设计要点与完成标准 |
|---|---|---|---|
| **T1.1** | 异常检测联动自动预检（Auto-Triage） | [`services/anomaly_detector.py`](../../services/anomaly_detector.py)<br>[`services/agent_harness/diagnosis_run_orchestrator.py`](../../services/agent_harness/diagnosis_run_orchestrator.py)<br>[`api/anomaly.py`](../../api/anomaly.py) | 1. 在 `AnomalyDetector` 触发新异常事件（severity ≥ `warning` 且非去重重复事件）时，构造 `DiagnosisScope` 并幂等创建 `DiagnosisSession`（标记 `trigger_source="anomaly_auto"`）。<br>2. 自动调用 `DiagnosisRunOrchestrator.advance(..., trigger="start")`，完成问题分析、低风险只读取证与初步关联，遇到 `need_confirmation` 时挂起等待。<br>3. 通过 WebSocket 向前端推送含 `session_id`、`preliminary_summary` 与待确认动作的“主动诊断简报”。 |
| **T1.2** | GC 采集分析纳入统一治理链 | [`server.py`](../../server.py)<br>[`services/agent_harness/capability_registry.py`](../../services/agent_harness/capability_registry.py)<br>[`services/agent_harness/action_executor.py`](../../services/agent_harness/action_executor.py) | 1. 保留 `/api/gc/analyze` 兼容响应，同时注册受治理的 `gc_log_analyze` 能力到 `CapabilityRegistry`（风险等级 `low`）。<br>2. 执行经 `SafetyGate → ActionExecutor → Task Center` 产生 `run_id`，并将 `gc_log.py` 解析结果作为 `gc_log_facts` 写入 `Evidence`。 |
| **T1.3** | 补充 K8s Event 与容器日志轻量 Evidence 适配 | [`services/agent_harness/evidence_adapter_registry.py`](../../services/agent_harness/evidence_adapter_registry.py)<br>[`backend/pod_monitor.py`](../../backend/pod_monitor.py) | 1. 为 `kubernetes_event` 与 `container_log` 补充结构化摘要适配器（提取 Warning Event 原因、OOMKilled/Restart 次数、ERROR 日志 Top 模式），写入 `Evidence` 供 `CorrelationAnalyzer` 关联。 |
| **T1.4** | 工具分发能力完善与 Agent 联动闭环 | [`services/tool_distribution_gateway.py`](../../services/tool_distribution_gateway.py)<br>[`services/agent_harness/diagnosis_run_orchestrator.py`](../../services/agent_harness/diagnosis_run_orchestrator.py)<br>[`services/agent_harness/action_executor.py`](../../services/agent_harness/action_executor.py)<br>[`api/toolbox.py`](../../api/toolbox.py)<br>[`static/js/components/toolbox.js`](../../static/js/components/toolbox.js) | 1. **环境自感知选包**：`resolve_artifact` 前先轻量探测目标 Pod 架构（`uname -m`：`x86_64`/`aarch64`）与 libc（`glibc`/`musl` Alpine），自动匹配 `linux-x64` / `linux-arm64` / `musl` 制品，避免跨架构/Alpine 容器分发后不可用。<br>2. **Pod 侧真实校验与解包就绪**：`inspect` 增加 Pod 侧真实文件/可执行性与 `/tmp` 磁盘余量校验（解决 Pod 重启导致 DB 记录与实际 `/tmp` 漂移问题）；支持 `.tar.gz`/`.zip` 原子解压、`chmod +x` 及 `auto_repair` 覆盖升级。<br>3. **打通 `distribution_required` 闭环**：当 `SafetyGate` 因缺少工具返回 `need_action(toolbox_distribution)` 时，前端生成“一键分发并继续诊断”动作卡，经 Task Center (`run_id`) 调用 `ToolDistributionGateway` 完成后自动 `resume` 诊断编排器。<br>4. **批量分发与清理视图**：完善 `toolbox.js` 按 `namespace` / `selector` 批量分发进度、失败重试与过期制品清理。 |

### Milestone 2：打通前端大模型与 Harness 推理闭环
| 任务编号 | 任务名称 | 核心改动文件 | 设计要点与完成标准 |
|---|---|---|---|
| **T2.1** | 修复 `AgentCoordinator` 模型网关默认注入 | [`services/agent_harness/agent_coordinator_factory.py`](../../services/agent_harness/agent_coordinator_factory.py)<br>[`services/agent_harness/diagnosis_planning_service.py`](../../services/agent_harness/diagnosis_planning_service.py) | 1. 在 `build_agent_coordinator` 中默认通过 `get_model_gateway()` 注入网关实例（仅当用户未配置任何模型时保持 `None` 并返回明确的配置引导提示，不静默伪造结果）。 |
| **T2.2** | 强化“事实-推理-建议”强引用契约 | [`backend/agent/diagnosis_role_runtime.py`](../../backend/agent/diagnosis_role_runtime.py)<br>[`services/agent_harness/report_writer.py`](../../services/agent_harness/report_writer.py) | 1. 在 Role Runtime 与 ReportWriter 的 `response_schema` 及提示词中，要求大模型输出的每条 `inference` 和 `recommendation` 必须附带 `supporting_evidence_ids` 与 `requires_human_decision` 标记。<br>2. 明确区分“系统已证实的运行时事实”与“需人工结合业务确认的假设”。 |
| **T2.3** | 升级前端主动式 AI 诊断工作台 | [`static/js/components/agent-chat.js`](../../static/js/components/agent-chat.js)<br>[`static/diagnosis-center.html`](../../static/diagnosis-center.html)<br>[`static/js/components/diagnosis-report.js`](../../static/js/components/diagnosis-report.js) | 1. 顶部/侧栏增加“系统主动发现的异常诊断”入口，点击直接加载已自动完成低风险预检的 Session。<br>2. 优化确认卡展示（明确展示风险、目标 Pod、采样参数与预期收益），支持一键确认继续推进。<br>3. 报告区实现“事实证据（Facts） ↔ 大模型推理与建议（Inferences & Recommendations）”双向高亮联动，并标注结论来源（内置大模型 / 外部 MCP Agent）。 |

### Milestone 2.5：Agent 间通信、MCP 上下文开放与分析回传闭环
| 任务编号 | 任务名称 | 核心改动文件 | 设计要点与完成标准 |
|---|---|---|---|
| **T2.4** | MCP 开放证据包与 Scope 上下文 | [`services/mcp_server.py`](../../services/mcp_server.py)<br>[`api/mcp_proxy.py`](../../api/mcp_proxy.py)<br>[`api/mcp_standard.py`](../../api/mcp_standard.py) | 1. 新增高阶只读 MCP 工具：`diagnosis_list_sessions`、`diagnosis_get_evidence_bundle`、`diagnosis_get_scope_context`（受现有 Token Scope 与脱敏策略约束）。<br>2. 在 `mcp_proxy.py` 补充 `resources/list` 与 `resources/read` 路由，支持外部系统按 URI 拉取结构化 `*_facts`、历史 `MEMORY.md`/`PLAYBOOKS.md` 与 `unresolved_items`。 |
| **T2.5** | 外部/内置 Agent 统一分析回传契约 | [`api/agent.py`](../../api/agent.py)<br>[`services/mcp_server.py`](../../services/mcp_server.py)<br>[`services/agent_harness/report_writer.py`](../../services/agent_harness/report_writer.py) | 1. 新增 `diagnosis_submit_analysis` MCP 工具与 `POST /api/agent/sessions/<session_id>/feedback` 接口，接收外部 Agent 的结构化根因、假设、建议与 `suggested_actions`。<br>2. 服务端校验 `supporting_evidence_ids` 存在性并经 `SafetyGate` 过滤 `suggested_actions`，合法后写入 `agent_events`（标记 `agent_source`）并触发 `ReportWriter` 更新报告版本。 |
| **T2.6** | 主动诊断事件通知（Webhook / SSE） | [`services/agent_harness/diagnosis_run_orchestrator.py`](../../services/agent_harness/diagnosis_run_orchestrator.py)<br>[`services/anomaly_detector.py`](../../services/anomaly_detector.py) | 1. 在自动预检产出 `EvidenceBundle`（进入 `need_confirmation` 或 `completed`）时，支持向已注册的外部 Agent Webhook 推送事件通知（含 `session_id` 与脱敏摘要），实现“系统发现 → 外部 Agent 领单分析 → 回传结果”全自动协同。 |

### Milestone 3：知识沉淀飞轮（从“写候选”到“主动推荐”）
| 任务编号 | 任务名称 | 核心改动文件 | 设计要点与完成标准 |
|---|---|---|---|
| **T3.1** | 记忆候选审核与一键晋升 | [`api/knowledge.py`](../../api/knowledge.py)<br>[`services/agent_harness/memory_candidate_extractor.py`](../../services/agent_harness/memory_candidate_extractor.py)<br>[`services/agent_harness/case_promoter.py`](../../services/agent_harness/case_promoter.py) | 1. 提供候选记忆列表查询、人工编辑确认、一键晋升接口：将确认后的条目追加写入 `data/memory/services/<cluster>/<ns>/<service>/MEMORY.md` 或 `PLAYBOOKS.md`（或转为已发布 `diagnosis_cases`）。<br>2. 晋升时记录审核人与来源 `report_id` / `run_id`，保证可追溯。 |
| **T3.2** | 历史 Playbook 与案例主动匹配推荐 | [`services/agent_harness/knowledge_context_loader.py`](../../services/agent_harness/knowledge_context_loader.py)<br>[`services/agent_harness/diagnosis_planner.py`](../../services/agent_harness/diagnosis_planner.py) | 1. `DiagnosisPlanner` 在生成计划前检索当前 Scope 的 `PLAYBOOKS.md` 与高置信 `episodic_cases`。<br>2. 若命中相似症状与指标特征，在计划步骤与前端简报中标注“命中历史同类故障模式”并优先推荐已验证的排查动作。 |

### Milestone 4：角色收敛与权威文档同步
| 任务编号 | 任务名称 | 核心改动文件 | 设计要点与完成标准 |
|---|---|---|---|
| **T4.1** | 诊断角色发布状态收敛 | `data/config/agents/diagnosis/roles/*.yaml` | 1. 依据真实可用能力与解析器支撑情况，将暂无完整工件解析支撑的角色从 `published` 降级为 `draft`，避免空计划或误导性路由。 |
| **T4.2** | 同步权威索引与架构文档 | [`llms.txt`](../../llms.txt)<br>[`docs/MVP_ARCHITECTURE.md`](../MVP_ARCHITECTURE.md) | 1. 更新 [`llms.txt`](../../llms.txt) 中关于 `/api/gc/analyze` 治理状态、主动告警触发诊断会话入口及新能力的契约说明。 |

---

## 5. 实施前需用户确认的决策点

1. **自动预检触发阈值（T1.1）**：当 `AnomalyDetector` 发现异常时，是针对 `critical`/`emergency` 级别自动创建并运行低风险诊断，还是包含 `warning` 级别？同时为防止告警风暴，单服务自动预检冷却窗口建议设为 `15 分钟`（可配置）。
2. **GC 采集权限边界（T1.2）**：`gc_log_analyze` 设为 `low` 风险自动执行（仅读取 Pod 内 GC 日志文件尾部/指定大小），是否符合当前生产环境安全要求？
