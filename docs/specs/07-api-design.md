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

### 管理员监控接入

- `GET /api/monitoring-setup` 仅返回正式历史库地址是否设置、集群 id、名称及各集群监控服务配置状态。管理员查询集群 Pod 列表时额外返回 uid。
- `POST /api/monitoring-setup` 只接受 `cluster`（登记名称）、`namespace`、`pod`、`uid`。使用服务端固定的地址和查询，按同一截止时间返回 `history` 与 `sources`，单侧不可用时分别返回 `history_error` 或 `source_error`。HTTP 200 表示检查完成，验收依据见[首次接入检查](../references/incident-review.md)。
- 目标参数不合法返回 400，集群不存在或名称不唯一、Pod 身份校验失败返回 409，管理员权限失效返回 403。响应禁止缓存。

## 4. 采样与工件

[工作台路由](../../server.py)提供 `POST /api/profile/start`、`GET /api/profile/<task_id>`、`POST /api/profile/<task_id>/cancel` 和 `GET /api/profile/<task_id>/download`。查询历史用 `GET /api/profile/tasks`，可按 `conn_id` 筛选。

`GET /api/profile/<task_id>/cpu-summary` 仅分析已完成且发布凭据校验通过的 CPU 折叠栈，返回目标、样本质量、未解析数量及前三个方法的自身占比。权限失效返回 403，未完成或凭据不符返回 409，超过在线预算（2 MiB、15 万个分号、3 万个换行控制字符）返回 413，格式不支持返回 415，无有效样本返回 422。响应禁止缓存。

追加 `?compare_with=<other_task_id>` 对比两条不同任务。两份文件分别校验发布凭据，返回前复核双方权限。按任务时间排序返回 `before`、`after`、`reasons` 和 `changes`。差值 `delta_pp` 按未舍入的自身占比计算，单位为百分点。质量不满足时 `changes` 为空。重复任务返回 400，对比任务不可访问返回 403，目标不一致、文件相同或任务时间无法区分返回 409。

预览通过下载路径附加 `?preview=1`，只支持指定文本格式。

[采样任务蓝图](../../api/profiler.py)以 `/api/profiler/tasks` 为前缀，分别处理创建、启动、停止、查询和 `POST /<task_id>/recovery`。两个前缀不可直接替换。恢复需检查回执，不能仅修改客户端状态。

## 5. 调查与执行

- `GET /api/agent/incidents` 列出可见调查。`POST /api/agent/sessions/<session_id>/takeover` 接手，随后以本人的会话调用 `GET|POST /api/agent/sessions/<session_id>/incident-review`。请求顺序和参数见[调查手册](../references/incident-review.md)。
- `GET /api/agent/sessions/<session_id>/evidence` 查询会话证据。报告列表使用 `GET /api/agent/sessions/<session_id>/reports`，单份记录使用 `GET /api/agent/sessions/<session_id>/reports/<report_id>`。
- `GET /api/agent/sessions/<session_id>/bundle` 返回证据包。本人会话可带 `bundle.recovery`。正常时 `state=history`，包含当前计划 `plan_id` 和事件序号 `sequence`。已关联的 `remediation`、`verification` 各含 `action_id`、`plan_step_id`、`run_id`。事件超过 1000 条、计划无效或执行关联无法核实时返回 `state=unavailable`。缺少关联字段不能推断业务恢复。此查询不推进计划。
- 最新对比的 `gaps` 列出 `pod|service.before|during.指标名` 及 `binding`、`release`、`peer`。向同一调查接口提交 `{"action":"recheck","comparison_id":"最新对比事件ID"}`，仅接受这两个字段。成功追加一条 `incident_comparison`，`recheck` 包含来源 `comparison_id`、已补齐的 `filled`、新增及移除的线索 `added`、`removed`。来源过期、身份或版本变化、丢失原有证据、无新增证据依次返回 409 和 `comparison_superseded`、`binding_changed`、`evidence_regressed`、`no_new_evidence`。写入前再次核对来源。
- 向 `POST /api/agent/sessions/<session_id>/incident-review` 提交 `{"action":"check_sources"}`。复用 JVM 现场的集群配置和 UID 校验，仅接受 action。返回 `sources.at` 和 `sources.families`，每套标签分别包含 `counts`、`raw_identity`、`rule_identity`、`matching_rules` 和 `http_status`。每套标签还提供 `mapping`（各指标的输入名与接入缺口）、`blocked_series`、`classic_buckets`。共同的 `sources.rule_draft` 是待替换抓取任务名的 YAML 模板，不含现场标签值。未配置或目标不匹配时返回 503，权限失效时返回 404。成功响应禁止缓存。
- 本人接手后，向 `POST /api/agent/sessions/<session_id>/incident-review` 提交 `{"action":"check_target"}`，服务端按会话范围读取 Pod 元数据并核对名称、命名空间、UID 和删除标记。成功返回 `pod_uid` 和 `checked_at`，不写入时间线。传入额外字段返回 400，失去权限返回 404，目标改变或不可读取返回 409。
- 历史对比的 `recommendations[].guidance` 保存变更前检查 `precheck`、外部变更风险 `change_risk` 和回退依据 `rollback`。验收条件来自同一条建议的 `verification`。检查操作的 `read_only` 不描述外部变更的风险等级。
- 本人接手的 Pod 会话可返回 `bundle.personal_review=true`。总览据此调用 `GET /api/agent/sessions/<session_id>/incident-review?view=summary`。服务端重新核对来源权限、接手关系和告警实例，返回 `session_id`、`source_session_id` 与 `review`。未处置时 `change_ref` 为空。已处置时可包含原建议 `advice`、最近的 `pod` 与 `service` 复测结论。缺少某一项表示该项待验证。省略查询参数仍返回调查时间线。
- 最新对比的 `service.cases` 和 `service.withdrawn_cases` 在读取时重新计算，分别返回同版本历史参考和后续复测异常的记录。每条有效案例的 `evidence` 包含信号分组（`shared`、`current_only`、`previous_only`、`uncertain`）、`pod_outcome` 和分开的 `pod`、`service` 指标行。`current` 与 `previous` 各按告警前、后排列，缺值为 null。Pod 末窗在 `last`，服务末窗取案例 `metrics` 中对应指标的 `after` 末项。匹配条件见[服务复盘](../references/service-review.md)。已处置反馈可带 `change_kind`，枚举见[调查手册](../references/incident-review.md)。
- `review.pod_windows` 与 `review.service_windows` 只读取已保存的对比和复测结果。各指标包含 `before`、`during` 与 `after`。前两项对应告警前后五分钟，最后一项为按时间排序的三个复测值。缺值为 `null`，尚无完整三窗记录时数组为空。`reasons` 列出评估原因，`signals` 保留原异常信号在各窗口的状态。未处置时使用最新对比，已处置时锁定该变更关联的对比。
- 同级的 `checks` 按时间顺序列出三个业务窗口的截止时间 `end`（Unix 秒）、判定 `state`、原因 `reasons` 和相对基线的流量比值 `traffic_ratio`。比值为 1 表示与基线相同，无法计算时为 `null`。未复测时数组为空。
- `/api/tasks` 下的定义、运行、证据重新投递与批次接口见[任务中心](04-task-center.md)。

## 6. 工具与 Skill

[Skill 注册表](../../api/skills.py)使用 `GET /api/skills/registry` 列表、`POST /api/skills/registry/import` 导入。单条记录的 `/viewer` 为只读，`/validate` 和 `/publish` 分别校验和发布。工具执行见[工具箱蓝图](../../api/toolbox.py)，热修复限制见 `GET /api/hotfix/limitations`。

`POST /api/hotfix/backup` 使用候选检查返回的 `identity`、原请求的连接与文件参数以及明确的 `confirmed: true`。服务端从已核对的候选字节码获取类名，拒绝客户端自定义类匹配表达式。返回 `backup_id`、`original`、类名与加载器。把 `backup_id` 和 `original` 一同传回候选检查接口以复核来源。仅传 `original` 时按用户提供的文件处理。备份确认不授予变更权限。

`GET /api/hotfix/changes?connection_id=…` 返回当前连接有权查看的最近 30 张单。操作列表由服务端返回。时间为 UTC。使用 `POST /api/hotfix/changes` 提交 `connection_id`、`backup_id` 和 `action`。提交审核（`submit`）附加 `reason` 和 `verification`，审核（`approve`、`reject`）或撤回（`withdraw`）附加 `comment`。恢复材料（`restore`）不接受额外字段。接口从备份记录重建两份文件引用，不接受前端指定文件、审核人或执行确认。核对结果（`sync`）只接收变更单引用和操作名，不接受运行编号。复测（`verify`、`regression`）、回滚申请与审核（`request_rollback`、`approve_rollback`、`reject_rollback`）及回滚复测（`verify_rollback`、`rollback_issue`）均需 `comment`。并发决定冲突返回 409，刷新后核实最终状态。

`GET /api/hotfix/changes` 对执行或回滚待核实的记录返回 `execution`，包含会话、动作、唯一可定位的任务编号（无唯一任务时为空）、提示及 `code`。状态包括 `missing_task`、`running`、`failed`、`missing_evidence`、`ambiguous`、`inconsistent` 和 `ready`。列表只读。提交 `sync` 时在事务中重查当前及归档任务和申请后的证据，仅 `ready` 可推进。

已审核变更单的 `POST /api/hotfix/prepare` 仅接收 `connection_id` 和 `backup_id`，复核原 JVM、加载器和两份字节码，从服务端记录生成固定持久化高风险动作和待确认引用，不执行热更新。申请人在 `/redefine` 明确确认后，SafetyGate 消费确认、ActionExecutor 持久化认领，才原子记录执行申请；专用执行适配器校验 Pod 内文件 SHA256、固定类加载器并调用 Arthas，产生真实 Task Center run 和 Evidence。普通 Agent/MCP/定时任务不提供此手动能力。兼容查询 `POST /api/hotfix/pending` 只接受 `connection_id` 与 `backup_id`，不生成动作或确认令牌。命中唯一待确认动作后，`POST /api/hotfix/redefine` 需携带相同连接、备份编号、已持久化会话与动作编号、匹配的文件路径和明确的布尔确认。已有备份关联的文件不能省略变更单引用。未关联备份的旧诊断动作仍使用原有确认流程，不会写入变更单状态。

热修复准备接口复用已连接的 Arthas 目标。保存源码后以响应的 `file_path` 发起编译，编译返回受管 `class_file` 和 `sha256`。上传字节码使用响应的 `file_path` 和 `sha256`。调用 `POST /api/hotfix/candidate` 时提交 `connection_id`、`class_file_path`、`artifact_sha256`。可追加 `original` 对象，包含同一连接下的原版 `class_file_path` 和 `artifact_sha256`。响应禁止缓存。结构检查返回 `structure.status` 和 `differences`。缺少原版为 `missing_original`，基础声明一致为 `declarations_match`，两者仅允许打开评估（`review_only`）。有差异或无需变更时顶层与结构状态均为 `blocked`，不打开诊断。无法解析或文件名不符返回 422。文件变化或 JVM 校验失败返回 409，授权失效返回 403。评估结果不具备执行权限。`/verification` 仅生成调用方提供的人工记录。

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

启动时可指定诊断角色。运行参数始终取自已持久化的计划。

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
| `retry_failed` | 按失败事件重试。提交状态不明的任务先完成人工对账 |
| `confirmation_granted` | action confirmation 成功后继续推进 |
| `task_run_updated` | Task Center run 状态变化后继续推进 |

工作台重试单个步骤时提交 `{"trigger":"retry_failed","retry_sequence":42}`。序号来自当前会话的失败事件，不能同时指定角色、对账结果或执行参数。服务端依据序号查找当前尝试，写入重试记录时再次核对。旧序号、任务运行中或已有成功证据等冲突返回 409。没有指定序号时，标准 CPU 五步计划只重试优先级最高的一项可重试失败。其他计划保留原有通用重试行为。

无筛选条件的 `GET /api/agent/sessions/{session_id}/evidence` 对标准 CPU 计划返回 `collection_review`。状态 `complete` 表示所需证据已收集，`needs_collection` 表示仍有待补项，`unknown` 表示实例冲突或剩余项暂不可判断。按优先级排列的 `pending` 提供动作、证据类型、选择原因和来源证据编号。实际重试以服务端重新核对的失败记录为准。事件 `action_retry` 的 `collection_decision` 保留当时的选择依据。

以下为运行状态响应示例。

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


### 受控 Pod 文件浏览（人工工作台）

`POST /api/pod-file-browser/roots` 仅接收当前自己的 `connection_id`，核对实时 Pod UID、明确的运行中容器和容器实例，返回允许根目录与 10 分钟有效的签名浏览引用。后续 `/list`、`/preview`、`/download` 只接受 `connection_id`、`token`、`path`。每次独立校验连接归属、集群与命名空间权限、实例身份与挂载/目录策略，结果交付前再次校验；签名失效或实例/策略不再匹配时返回 409 及 `reason_code=binding_changed`，权限拒绝返回 403，页面清除旧列表和预览。列表最多 200 项、文本预览最多 64 KiB（UTF-8，截断边界未完成的末尾字符不显示）、下载最多 16 MiB（attachment）。预览返回精确 `path`；下载返回 URL 编码的 `X-Pod-File-Path`、`Content-Length` 和 `X-Content-SHA256`，文件读取期间大小、inode、链接数或修改时间变化则拒绝交付。浏览器核对路径及长度，安全上下文下复算 SHA256，不支持时明确提示未复算；记录路径、操作者和结果，不在审计中写入文件内容。部署管理员通过环境变量 `POD_FILE_BROWSER_ROOTS` 配置逗号分隔的绝对根目录，默认 `/app/logs,/logs,/var/log`；空值禁用。系统目录、敏感名称、非受管挂载、软链接、读取硬链接和越界路径拒绝。目标容器需具备 sh、timeout、readlink、stat、head、base64，缺工具时失败关闭，不退回任意 Shell。旧 `/api/pod/files*` 与自由命令接口仍返回 410，Agent/MCP 不注册此人工文件能力。
