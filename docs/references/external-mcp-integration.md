# 外部 MCP 接入设计（External MCP Integration）

> 本文定义平台如何接入**外部 MCP Server**（如 Grafana MCP）以获取监控/可观测性数据，作为智能诊断的依据。
> 定位：MCP 是**工具协议层**，不是能力中心。所有接入必须走既有治理链，不引入独立执行通道。

**文档版本**: v1.0
**创建日期**: 2026-07-25
**状态**: 设计（预留接入点，[Phase 6.5](../specs/release-baseline.md) 不默认启用 live MCP）

**权威关联**：
- 能力治理与白名单：[`specs/12-skill-registry-workflow-engine-gateway.md`](../specs/12-skill-registry-workflow-engine-gateway.md)
- Agent 主线/上下文组装：[`specs/15-intelligent-diagnosis-agent-platform.md`](../specs/15-intelligent-diagnosis-agent-platform.md)
- AgentScope 契约：[`references/agentscope-2.0.4.post1-runtime-contract.md`](agentscope-2.0.4.post1-runtime-contract.md)
- MVP 总入口与范围：[`MVP_ARCHITECTURE.md`](../MVP_ARCHITECTURE.md)

---

## 0. 设计原则

| 原则 | 说明 |
|---|---|
| 协议层，非能力中心 | MCP 只提供“可调用工具”，能力语义、授权、审计由 `12` 号文档统一定义 |
| 统一契约 | 外部 MCP 工具与内置 Arthas/K8s 工具走同一 `DiagnosisAction` / capability view 契约 |
| fail closed | 未注册、未授权、白名单外的 MCP 工具一律不可见、不可调用 |
| 证据可追溯 | MCP 返回数据必须形成 `Evidence`，引用 `task_logs.id`（对外 `run_id`） |
| 不默认启用 | [Phase 6.5](../specs/release-baseline.md) **不默认启用 live MCP**；仅预留接入点与配置骨架 |

---

## 1. 接入架构

平台必须区分两种方向，避免把“平台提供 MCP”和“平台消费 MCP”混成一个运行时：

| 方向 | 定位 | 权威边界 |
|---|---|---|
| Northbound MCP | 平台把已治理诊断能力暴露给外部 Agent/IDE | 只暴露 Capability Gateway 的只读目录与受控执行交接，不暴露内部 handler、凭据或数据库 |
| Southbound MCP | 平台消费 Grafana、日志、APM、CMDB 等外部 MCP Server | 由平台 MCP Adapter 管理连接、发现、Schema、授权、调用和 Evidence 转换 |

本文后续章节默认讨论 **Southbound MCP**；Northbound MCP 复用相同 capability descriptor、安全门与 `run_id` 审计链，但使用独立凭据和入口策略。

```text
┌─────────────────────────────────────────────────────────────┐
│  Diagnosis Agent Harness（单编排器）                           │
│  问题识别 → 意图识别 → 计划 → SafetyGate → 执行 → 证据 → 报告 │
└─────────────────────────────────────────────────────────────┘
                          │ 消费 capability view
                          ▼
┌─────────────────────────────────────────────────────────────┐
│  Capability Gateway（12 号文档）                              │
│  注册 / 授权过滤 / SafetyGate / Task Center 交接              │
└─────────────────────────────────────────────────────────────┘
                          │
        ┌─────────────────┼──────────────────┐
        ▼                 ▼                  ▼
   Arthas / K8s      内置诊断 Skill      【外部 MCP Server】
   能力（受控）        （受控）            Grafana MCP 等
                                       （本文新增接入）
```

外部 MCP Server 在网关侧表现为一个**受治理的能力来源**，与内置工具同视、同审、同闭环。

---

## 2. 通用 MCP 接入契约

### 2.1 注册元信息（MCP Server 级）

每个外部 MCP Server 在 `CapabilityRegistry` 登记：

| 字段 | 说明 |
|---|---|
| `mcp_server_id` | 唯一标识（如 `grafana-prod`） |
| `endpoint` / `auth` | 连接地址与凭证来源（KMS/密钥分级，不落库明文） |
| `tool_allowlist` | 该 Server 允许暴露的工具白名单 |
| `scope_types` / `diagnosis_domains` | 适用诊断域（如 `service` / `pod` / 监控） |
| `risk_level` | 整体风险（外部只读查询通常 `low`/`medium`） |
| `enabled` | 开关；[Phase 6.5](../specs/release-baseline.md) 默认 `false` |
| `direction` | `southbound` 或 `northbound`；同一注册不能双向复用凭据 |
| `transport` | `stdio` / `streamable_http` / 平台已验证的其他 transport |
| `protocol_version` | 已验证的 MCP 协议版本；协商失败必须 fail closed |
| `connect_timeout_seconds` / `call_timeout_seconds` | 初始化和单次调用超时 |
| `max_response_bytes` | 单次响应上限，超限转受控 artifact 或失败 |
| `schema_revision` | 工具发现结果的规范化摘要；变化后重新审核 |
| `health_state` | `unknown/connecting/ready/degraded/unavailable/disabled` |
| `backoff_policy` | 重连退避、最大失败次数和熔断窗口 |

### 2.2 工具级 capability view

MCP 工具对 Agent / 任务中心暴露为与内置工具同构的 capability：

| 字段 | 说明 |
|---|---|
| `capability_id` / `version` | 能力标识与版本 |
| `source` | 固定为 `mcp:<mcp_server_id>`，区别于 `tool_package` / `diagnosis_capability` / `script_template` / `inline_script` |
| `parameters_schema` | 参数契约（如 datasource / query / time_range） |
| `evidence_expectations` | 预期返回（时间序列 / 面板快照 / 日志） |
| `risk_level` / `availability` | 风险与目标环境前置条件 |
| `scope_types` / `diagnosis_domains` / `symptom_types` | 与诊断本体对齐的适用范围 |
| `reference_type` / `reference_id` | 固定为 `mcp_tool` 与稳定工具引用 |
| `revision_digest` | Server 元数据、工具 schema 和 allowlist 的 SHA-256 摘要 |
| `handoff` | 固定为 `task_center`，禁止 AgentScope 直接持有 live MCP client |

### 2.3 执行闭环

外部 MCP 调用**不允许** Agent 直接发 HTTP 到 MCP Server；必须经网关：

```text
Agent 生成 DiagnosisPlan（含 mcp 来源 Action）
  → SafetyGate（权限 / 风险 / 参数）
  → Capability Gateway 调起 MCP Client
  → MCP Server 返回数据
  → 写入 task_logs（run_id）+ Evidence（引用 run_id）
  → 回到 Agent 事件流（evidence 事件）
```

约束：

- 不向 AgentScope / Agent 暴露 MCP endpoint、凭证、DB、执行器。
- 调用失败只返回 `need_action` 或 `409`，不伪造成功结果。
- 返回数据只作为 `facts` 或 `inferences` 的输入；模型不得把 MCP 文本直接当 `facts`。

### 2.4 初始化、Schema 漂移与连接恢复

```text
读取管理员注册
  → 建立 transport
  → initialize / capability negotiation
  → tools/list
  → 规范化 tool schema + allowlist
  → 计算 schema_revision
  → 与审核版本比对
  → ready 或 schema_review_required
```

- 工具新增、删除、参数类型变化、风险元数据变化都视为 Schema 漂移；漂移后旧 capability view 进入 `unavailable`，不得静默放行新工具。
- MCP 连接绑定稳定 `DiagnosisScope`，每次调用前重新解析当前 runtime target；Pod 重启只触发 target refresh，不要求用户重新创建服务级 MCP 配置。
- 网络错误、认证错误、协议错误、Schema 错误、上游业务错误、超时、取消、响应超限必须使用不同错误码，便于 Planner 决定重试、切换能力或请求人工处理。
- 重试只允许发生在声明为幂等的只读调用；达到阈值后熔断，返回 `need_action(mcp_unavailable)`，不能用语义不同的数据源伪装等价结果。

### 2.5 响应归一化与 Evidence

- MCP 原始响应先经过大小限制、类型校验、敏感字段清洗和 Prompt Injection 标记，再转成受控 `attributes`/artifact。
- 大响应写入 `data/task-logs/{run_id}/` 或正式 artifact 目录；事件和报告只保存摘要、hash、大小、MIME 与下载引用。
- MCP 返回的自然语言说明默认是外部内容，不直接成为事实；只有结构化指标、日志记录、资源状态和可验证 artifact 才能生成 `Evidence.fact`。
- Evidence 必须保存 `mcp_server_id`、tool name、schema revision、time range、scope snapshot、actual target snapshot 和 `run_id`。

---

## 3. Grafana MCP 示例（监控数据接入）

### 3.1 目标

将 Grafana 中的监控指标（CPU / 内存 / 请求延迟 / 错误率 / Pod 状态 / 面板快照）拉取为诊断 Evidence，支撑**问题识别**与**上下文组装**。

### 3.2 工具白名单（建议）

| 工具 | 用途 | 风险 | 典型参数 |
|---|---|---|---|
| `grafana.query_metrics` | 按 PromQL 查询时间序列 | low | `datasource`, `expr`, `start`, `end`, `step` |
| `grafana.get_dashboard` | 获取面板定义 | low | `uid` |
| `grafana.get_panel` | 获取单面板数据/快照 | low | `dashboard_uid`, `panel_id`, `time_range` |
| `grafana.get_alerts` | 获取当前告警状态 | low | `labels`, `state` |

> 仅暴露**只读查询**工具；不暴露写操作（如 silience、annotation 写入）除非明确授权。

### 3.3 与核心闭环的映射

| 闭环阶段 | Grafana MCP 的作用 |
|---|---|
| 问题识别 | 从 `query_metrics` / `get_alerts` 获取异常信号，辅助生成 `Symptom` |
| 意图识别 | 作为 `ContextAssembler` 的实时 context，支撑 `DiagnosisPlan` 假设 |
| 诊断执行 | 作为 `DiagnosisAction(source=mcp:grafana-prod)` 经网关执行 |
| 结果汇总 | 时间序列/面板快照作为 `Evidence`，引用 `run_id` 进入报告 |

### 3.4 示例 Action

```json
{
  "plan_step_id": "step-grafana-cpu",
  "execution_source": "mcp:grafana-prod",
  "source_id": "grafana.query_metrics",
  "target": { "cluster_name": "prod", "namespace": "order", "service_name": "order-service" },
  "params": {
    "datasource": "prometheus-prod",
    "expr": "rate(container_cpu_usage_seconds_total{namespace=\"order\",pod=~\"order-service-.*\"}[5m])",
    "start": "-30m", "end": "now", "step": "60s"
  },
  "risk_level": "low",
  "evidence_expectation": ["time_series_json"]
}
```

执行返回写入 `task_logs`，并生成 `evidence/{run_id}.json`，被 `15` 的 ReportWriter 引用为 `facts`。

---

## 4. 安全与运维约束

| 约束 | 说明 |
|---|---|
| 凭证管理 | MCP Server 凭证由 KMS / 密钥分级提供，不落库明文；轮换策略同 [`09-security-audit.md`](../specs/09-security-audit.md) |
| 网络隔离 | MCP Server 仅平台控制面可访问；不与 Pod / Agent 直连 |
| 白名单强制 | 未在 `tool_allowlist` 的工具不可见、不可调用 |
| 只读优先 | 默认只开放只读查询；写操作需显式授权与高风险确认 |
| 超时/取消 | MCP 调用受统一超时与取消策略约束，失败不伪造成功 |
| 审计 | 每次 MCP 调用记录来源、参数、返回大小、耗时与 `run_id` |
| 并发与限流 | Server 级并发、用户级速率和单 scope 预算独立限制，避免诊断风暴 |
| 熔断与重连 | 指数退避 + 抖动；熔断期间 capability 标记不可用，不持续重试 |
| Schema 审核 | `schema_revision` 变化后重新审核 allowlist、风险和 Evidence 映射 |
| 内容安全 | 外部文本视为不可信输入，执行 Prompt Injection 检测与上下文预算裁剪 |

---

## 5. [Phase 6.5](../specs/release-baseline.md) 落地状态

- [x] 接入架构与统一契约已定义（本文）
- [x] 与 `12` 号文档 capability view、`15` 号文档上下文组装的接口已对齐
- [ ] 配置骨架（mcp_servers 注册表、开关、凭证来源）预留但未默认启用
- [ ] Grafana MCP 真实联调留待 live MCP 纳入实施阶段（P1+）

> [Phase 6.5](../specs/release-baseline.md) 非目标含“live MCP 默认启用”；本文为后续接入提供确定性与治理一致的起点。
