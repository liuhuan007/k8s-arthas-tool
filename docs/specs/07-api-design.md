# 接口导航与诊断会话契约

第 1 至 7 节按现有路由组织。第 8 节保留目标契约，接入前对照[实际 Agent 路由](../../api/agent.py)。路径中的尖括号表示变量。浏览器请求使用登录会话，MCP 的身份和令牌另见[接入说明](../../llms.txt)。

## 1. 就绪与身份

| 请求 | 用途 |
|---|---|
| `GET /api/live` | 判断进程存活 |
| `GET /api/health` | 检查服务是否可以接收请求 |
| `GET /api/health?details=1` | 按权限查看运行问题 |
| `GET /api/auth/current` | 核实当前会话身份 |

存活和就绪分开判断。连接中断时先确认服务状态，再查询原任务，避免重发有副作用的请求。

## 2. 连接与 JVM

[连接池](../../api/pool_apis.py)挂载在 `/api/pool`。使用 `POST /connect` 发起连接，`POST /<conn_id>/focus` 聚焦，`GET /<conn_id>/status` 读状态，`GET /<conn_id>/workspace` 读工作区。含路径分隔符的连接标识需要按调用端路由规则编码。

[工作台](../../server.py)另有 `POST /api/arthas/connect`、`POST /api/arthas/status` 和 `POST /api/arthas/exec`。执行前核对连接归属与 JVM 身份。

## 3. Pod 监控

路径前缀为 `/api/monitor`。请求目标使用 `cluster_name`、`namespace`、`pod_name` 和 `container`。有绑定身份时继续传 `pod_uid` 与 `container_id`。连接和显式目标矛盾时拒绝请求。

| POST 路径 | 响应与客户端责任 |
|---|---|
| `/snapshot` | 读取 Pod、容器和事件。检查 `events_error`，不能用空数组代替查询失败 |
| `/start-polling` | 传本次观察的 `poll_id`。`started=false` 可能复用已有线程 |
| `/history` | 返回历史点数组，同一观察使用同一标识续期。缺失值保留为空 |
| `/stop-polling` | 传原身份和订阅标识，只结束本次观察 |
| `/events` | 返回当前 UID 对应的事件 |
| `/logs`、`/logs/download` | 明确容器，`tail` 取 1 至 10000，`since` 可用 `5m`、`1h` 等时长 |

## 4. 采样与工件

[工作台路由](../../server.py)提供 `POST /api/profile/start`、`GET /api/profile/<task_id>`、`POST /api/profile/<task_id>/cancel` 和 `GET /api/profile/<task_id>/download`。查询历史用 `GET /api/profile/tasks`，可按 `conn_id` 筛选。

`GET /api/profile/<task_id>/cpu-summary` 仅分析已完成且发布凭据校验通过的 CPU 折叠栈，返回目标、样本质量、未解析数量及前三个方法的自身占比。权限失效返回 403，未完成或凭据不符返回 409，超过在线预算（2 MiB、15 万个分号、3 万个换行控制字符）返回 413，格式不支持返回 415，无有效样本返回 422。响应禁止缓存。

预览通过下载路径附加 `?preview=1`，只支持指定文本格式。

[采样任务蓝图](../../api/profiler.py)以 `/api/profiler/tasks` 为前缀，分别处理创建、启动、停止、查询和 `POST /<task_id>/recovery`。两个前缀不可直接替换。恢复需检查回执，不能仅修改客户端状态。

## 5. 调查与执行

- `GET /api/agent/incidents` 列出可见调查。`POST /api/agent/sessions/<session_id>/takeover` 接手，随后以本人的会话调用 `GET|POST /api/agent/sessions/<session_id>/incident-review`。请求顺序和参数见[调查手册](../references/incident-review.md)。
- `GET /api/agent/sessions/<session_id>/evidence` 查询会话证据。报告列表使用 `GET /api/agent/sessions/<session_id>/reports`，单份记录使用 `GET /api/agent/sessions/<session_id>/reports/<report_id>`。
- `/api/tasks` 下的定义、运行、证据重新投递与批次接口见[任务中心](04-task-center.md)。

## 6. 工具与 Skill

[Skill 注册表](../../api/skills.py)使用 `GET /api/skills/registry` 列表、`POST /api/skills/registry/import` 导入。单条记录的 `/viewer` 为只读，`/validate` 和 `/publish` 分别校验和发布。工具执行见[工具箱蓝图](../../api/toolbox.py)，热修复限制见 `GET /api/hotfix/limitations`。

## 7. 错误与恢复

| 情况 | 调用方处理 |
|---|---|
| 401 / 403 | 重新登录或检查授权，移除旧对象的操作入口 |
| 404 | 确认任务、工件是否存在及保留期限 |
| 409 | 按错误内容复核目标、工件完整性、占用或确认状态 |
| 监控历史 410 | 原订阅已失效。仅在仍观察同一目标时重新建立订阅 |
| 监控 502 | 目标核验或数据源读取失败，不渲染假零值 |
| 工件交付 507 | 临时空间不足，检查容量，不改走未校验文件路径 |

## 8. Agent Session API（P0 目标契约）

> 产品 Agent 语义以 [`docs/specs/15-intelligent-diagnosis-agent-platform.md`](15-intelligent-diagnosis-agent-platform.md) 为权威；本节描述 `/api/agent/*` 的目标接口，不能据此推断路由已经上线。Skill/MCP/Capability Gateway 治理以 12 号文档为准。

Agent 计划与运行入口只接受 `selected_role_key` 作为可选角色选择字段；
持久化事件、计划步骤和委派任务内部使用 `role_key`。不接受
`expert_key`、`selected_expert_key` 或请求级 `role_key` 别名。

### 8.1 创建 scope-centered session

`POST /api/agent/sessions`

请求体：

```json
{
  "scope_type": "service",
  "scope": {
    "cluster_name": "prod-k8s",
    "namespace": "order",
    "service_name": "order-service"
  },
  "problem": "CPU 又高了，帮我定位",
  "context_hints": {
    "connection_id": "optional-current-connection",
    "preferred_pod_name": "optional-current-pod"
  }
}
```

- `scope_type` 支持 `service/workload/pod/node/cluster/incident`。
- `scope` 是会话、计划、action、Evidence、reports 和 cases 的稳定 envelope。
- service/workload 在正式执行前解析当前 Pods；context hints 不是长期主键。

响应：

```json
{
  "session_id": "agent-session-xxx",
  "scope_type": "service",
  "scope_key": "prod-k8s/order/order-service",
  "workspace_status": {
    "profile": "ready",
    "runtime_context": "ready",
    "skills": "ready",
    "capabilities": "ready"
  }
}
```

### 8.2 发送消息并推进 Harness

`POST /api/agent/sessions/{session_id}/messages`

请求携带用户消息、可选 context update 和 client event cursor。Harness 通过事件流返回问题理解、hypotheses、DiagnosisPlan 和需要确认的 DiagnosisAction；消息接口本身不接受自由工具命令。

### 8.3 统一推进诊断闭环

`POST /api/agent/sessions/{session_id}/run`

请求体只允许携带推进触发器和可选的诊断角色选择，不能覆盖已持久化 Action 参数：

```json
{
  "trigger": "start",
  "selected_role_key": "cpu-performance-role"
}
```

`trigger` 仅支持：

| Trigger | 使用场景 |
|---|---|
| `start` | 首次生成计划并推进可自动执行的低风险步骤 |
| `resume` | 无外部状态变化时安全重放当前闭环 |
| `retry_failed` | 重试失败 Action；无 run_id 的 stale claim 必须同时提交持久化对账确认 |
| `confirmation_granted` | action confirmation 成功后继续推进 |
| `task_run_updated` | Task Center run 状态变化后继续推进 |

响应返回当前状态，而不是假定一次 HTTP 请求完成全部诊断：

```json
{
  "success": true,
  "run": {
    "session_id": "agent-session-xxx",
    "state": "need_confirmation",
    "plan_id": "plan-xxx",
    "last_sequence_no": 12,
    "current_action_id": "action-profiler",
    "run_id": "",
    "reason_code": "confirmation_required",
    "required_action": "confirm_action",
    "report_id": "",
    "memory_candidate_ids": [],
    "progressed": true,
    "retryable": true
  }
}
```

- 状态支持 `planning/executing/waiting_run/need_confirmation/need_action/reporting/completed/completed_with_gaps/invalidated/failed`。
- `agent_events.sequence_no` 是运行状态权威；接口不依赖新增状态表。
- 首次规划使用持久化 `plan_start` claim；服务候选记忆提取使用 `memory_candidate_start` claim。
- 报告生成使用持久化 `report_generation_start` claim；并发请求返回 `reporting`，stale 生成租约恢复为新报告版本。
- 重放不得重复创建 Task Center run、Evidence、报告或候选记忆；无新增事件时返回 `progressed=false`。
- `need_confirmation` 必须调用独立确认接口，客户端不能在本请求中提交 `confirmed` 或执行参数。
- stale action claim 的重试请求必须附带 `reconciliation={"action_id":"...","outcome":"not_started"}`；服务端先写入 `action_reconciliation_confirmed`，缺少确认时不得创建新 attempt。

### 8.4 action confirmation 与正式执行

`POST /api/agent/sessions/{session_id}/actions/{action_id}/confirm`

- `action_id` 必须来自当前 session 的 DiagnosisPlan。
- 低风险 action 可按策略自动 handoff；需要确认的 action 只有在该接口确认后才能执行。
- 正式链路固定为 Capability Gateway → SafetyGate → Task Center → TaskExecutionGateway。
- Task Center 必须创建一个 `task_logs.id`；API 以同一值返回 `run_id`，所有 step logs、Evidence refs、artifacts、events 和 report refs 关联该 run。
- 响应至少包含 `action_id`、`run_id`、status 和 event cursor，不允许只返回模型摘要。

### 8.5 事件流

`GET /api/agent/sessions/{session_id}/events`

P0 使用 SSE，事件至少包括：

| Event | Contract |
|---|---|
| `analysis` | scope、问题理解和缺失上下文 |
| `hypothesis` | 候选假设、置信度和所需 Evidence |
| `plan` | plan/action IDs、capability refs 和风险 |
| `need_confirmation` | action_id、影响和确认要求 |
| `tool_start` | action_id、`task_logs.id` 对应的 run_id 和 Task Center 运行状态 |
| `evidence` | facts/source refs/artifacts |
| `report` | report_id/version/Evidence refs |
| `memory_candidate` | candidate_id、scope 和审核状态 |
| `error` | 受控错误和可恢复建议 |

### 8.6 版本化报告

`GET /api/agent/sessions/{session_id}/reports`

返回 report_id、version、status、facts、inferences、unresolved_items、Evidence refs、关联 run IDs 和案例/记忆候选引用。获取单一版本可使用 `GET /api/agent/sessions/{session_id}/reports/{report_id}/versions/{version}`。

### 8.7 Scope Workspace 查询

`GET /api/agent/scopes/{scope_type}/workspace?scope_key={encoded_scope_key}`

响应包含 Scope Profile、runtime context、related scopes、`skill_refs`、已发布且可访问的 `skill_cards`、capability readiness、confirmed memory/candidates、reports、cases 和当前 target snapshots。service 旧工作台接口若保留，只能作为该契约的 compatibility adapter。

现有分步调用仍用于真实 CPU 演练。新客户端采用目标契约前，先核对部署版本已注册的路由。

---

接入时核对[会话实现](../../api/agent.py)与[会话契约测试](../../tests/test_agent_harness_api_contract.py)。分步调用示例见[真实 CPU 演练](../release/cpu-e2e-runbook.md)。
