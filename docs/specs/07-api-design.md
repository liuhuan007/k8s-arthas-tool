# K8s Arthas 智能诊断平台 — API 设计


**文档版本**: v1.0
**创建日期**: 2026-05-23
**状态**: 设计完成

---

## 目录

1. [现有接口（保留）](#1-现有接口保留)
2. [诊断中心 API](#2-诊断中心-api)
3. [异常检测 API](#3-异常检测-api)
4. [知识库 API](#4-知识库-api)
5. [连接中心 API](#5-连接中心-api)
6. [工具箱 API](#6-工具箱-api)
   - 6.5 [外部链接 API](#65-外部链接-api)
7. [Skill Package API](#7-skill-package-api)
8. [Agent Session API（P0 目标契约）](#8-agent-session-apip0-目标契约)
9. [WebSocket 演进](#9-websocket-演进)
10. [统一错误码体系](#10-统一错误码体系)

---

## 1. 现有接口（保留）

| 域 | 典型接口 |
|----|---------|
| 健康检查 | `GET /api/health` |
| 集群 | `/api/clusters/*` |
| Arthas | `/api/arthas/connect`、`/api/arthas/exec` |
| 采样 | `/api/profile/start`、`/api/profile/<task_id>` |
| 监控 | `/api/monitor/*` |
| Pod | `/api/pod/exec`、`/api/pod/files*` |
| 管理 | `/api/auth/*`、`/api/users/*`、`/api/audit/*` |

---

## 2. 诊断中心 API

> **API命名统一**：面向产品统一叫"诊断能力"，API统一使用 `/api/diagnosis/capabilities`。

### 2.1 能力目录查询

```
GET /api/diagnosis/capabilities?type=arthas_command&category=tool&level=2
```

**响应示例**：
```json
{
  "capabilities": [
    {
      "id": 1,
      "name": "JVM Dashboard",
      "category": "quick",
      "level": 1,
      "description": "查看 JVM 运行概况",
      "risk_level": "low",
      "estimated_duration": 5
    }
  ]
}
```

### 2.2 即时执行诊断能力

```
POST /api/diagnosis/capabilities/{capability_id}/execute
```

**请求体**：
```json
{
  "connection_id": "cluster/default/pod/arthas",
  "params": {
    "class": "com.example.OrderService",
    "method": "createOrder"
  },
  "source": "manual|anomaly|ai-chat|mcp"
}
```

**响应示例**：
```json
{
  "ok": true,
  "run_id": "uuid-xxx",
  "execution_id": "exec-xxx"
}
```

### 2.3 查询运行状态（轮询）

```
GET /api/diagnosis/runs/{run_id}/status
```

**响应示例**：
```json
{
  "run_id": "uuid-xxx",
  "status": "running",
  "progress": 0.6,
  "current_step": 2,
  "total_steps": 5,
  "last_output": "..."
}
```

> **P0轮询策略**：前端每2秒轮询此接口获取执行状态。

### 2.4 取消运行

```
POST /api/diagnosis/runs/{run_id}/cancel
```

### 2.5 查询执行状态（前端轮询）

```
GET /api/diagnosis/executions/{execution_id}/status
```

**响应示例**：
```json
{
  "status": "running",
  "progress": 0.6,
  "current_step": 2,
  "total_steps": 4,
  "output": "..."
}
```

---

## 3. 异常检测 API

### 3.1 查询异常事件

```
GET /api/diagnosis/anomalies?pod_id=xxx&status=open
```

### 3.2 确认异常

```
POST /api/diagnosis/anomalies/{id}/acknowledge
```

### 3.3 忽略异常

```
POST /api/diagnosis/anomalies/{id}/ignore
```

### 3.4 触发诊断

```
POST /api/diagnosis/anomalies/{id}/diagnose
```

### 3.5 执行根因分析

```
POST /api/diagnosis/rca
```

### 3.6 查询分析结果

```
GET /api/diagnosis/rca/{diagnosis_id}
```

---

## 4. 知识库 API

### 4.1 查询相似案例

```
GET /api/diagnosis/cases/similar?symptoms=high_cpu,slow_api&top_k=5
```

### 4.2 创建案例

```
POST /api/diagnosis/cases
```

### 4.3 验证案例

```
POST /api/diagnosis/cases/{id}/verify
```

### 4.4 生成诊断报告

```
POST /api/diagnosis/reports/generate
```

### 4.5 下载报告

```
GET /api/diagnosis/reports/{id}/download
```

---

## 5. 连接中心 API

### 5.1 主动探活

```
POST /api/arthas/connections/{id}/ping
```

### 5.2 查询可用连接

```
GET /api/arthas/connections?status=ready&level=arthas
```

---

## 6. 工具箱 API

### 6.1 工具包管理

```
GET  /api/tools/packages                   # 工具包列表
GET  /api/tools/packages/{id}              # 工具包详情
POST /api/tools/packages/sync              # 同步官方源
```

### 6.2 Arthas JAR 分发

```
POST /api/tools/arthas/install             # 分发 JAR 到 Pod
POST /api/tools/arthas/bootstrap           # 兜底启动
```

### 6.3 Tunnel Server

```
POST /api/tools/tunnel-server/start        # 启动 Tunnel Server
GET  /api/tools/tunnel-server/status       # 查询状态
POST /api/tools/tunnel-server/stop         # 停止
```

### 6.4 在线修复

```
POST /api/hotfix/jad                       # 一键查看源码
POST /api/hotfix/upload                    # 上传 .java/.class
POST /api/hotfix/compile                   # mc 编译
POST /api/hotfix/redefine                  # redefine 生效
GET  /api/hotfix/artifacts                 # 查看产物
```

---

### 6.5 外部链接 API

```
GET  /api/external-menu/groups             # 查询启用的外部链接菜单
POST /api/admin/external-menu/links        # 管理员新增链接
PUT  /api/admin/external-menu/links/{id}   # 管理员编辑链接
DELETE /api/admin/external-menu/links/{id} # 管理员删除链接
POST /api/admin/external-menu/links/{id}/toggle  # 启停
```

---

## 7. Skill Package API

| API | 说明 |
|---|---|
| `POST /api/skills/registry/import` | 接受 JSON/单文件兼容导入，或上传包含根目录 `SKILL.md` 的完整 ZIP 包；完整包按安全规则复制到 `data/skills/`。 |
| `GET /api/skills/registry/{skill_id}` | 返回 Skill 索引元数据，不返回 Skill 包绝对路径。 |
| `GET /api/skills/registry/{skill_id}/viewer` | 只读返回当前用户拥有或管理员可访问的 `SKILL.md` Markdown 正文；不返回脚本内容，不执行包内文件。 |

Skill 校验、发布、修改和删除接口同样执行 owner/admin 授权；用户上传采用流式大小限制，超限内容在进入 Registry 前拒绝。

服务端受控目录导入复用同一完整包校验器，不接受客户端提交任意服务器路径。服务画像通过 `PROFILE.yaml.skill_refs` 绑定 Skill 名称，不新增可绕过 Skill Registry 权限的读取 API。

---

## 8. Agent Session API（P0 目标契约）

> 产品 Agent 语义以 [`docs/specs/15-intelligent-diagnosis-agent-platform.md`](15-intelligent-diagnosis-agent-platform.md) 为权威；本节是 07 的 canonical `/api/agent/*` REST 契约。Skill/MCP/Capability Gateway 治理以 12 号文档为准。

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

旧分段式“单独分析、单独计划、独立执行”接口不再是权威方向；兼容实现只能转发到 session message/action/run 契约，不得形成第二套 Agent API。

---


## 9. WebSocket 演进（P2 目标态）

> **注意**：WebSocket 作为 P2 目标态，P0 阶段统一使用 HTTP 轮询。

**P2 目标态设计**（后续迭代）：

```
/ws/arthas/session/{session_id}    Arthas 长命令输出
/ws/profile/tasks/{task_id}        采样任务日志
/ws/pod/terminal/{session_id}      Pod 终端交互
/ws/diagnosis/stream/{run_id}      诊断执行实时输出
```

**降级策略**：浏览器不支持 WebSocket 时回退到 HTTP 轮询。

**P0 轮询接口**：

| 场景 | 接口 | 间隔 |
|------|------|------|
| 诊断执行状态 | `GET /api/diagnosis/runs/{run_id}/status` | 2秒 |
| 任务执行状态 | `GET /api/tasks/{task_id}/status` | 3秒 |
| 连接健康检查 | `GET /api/arthas/connections/{id}/health` | 30秒 |

---

## 10. 统一错误码体系

### 10.1 错误码格式

```json
{
  "success": false,
  "error": {
    "code": 2001,
    "message": "诊断能力不存在",
    "detail": "capability_id=999 not found"
  }
}
```

### 10.2 错误码分类

| 范围 | 类别 | 说明 |
|------|------|------|
| 1xxx | 认证/授权错误 | 登录、权限、Token |
| 2xxx | 业务逻辑错误 | 数据不存在、状态冲突、参数校验 |
| 3xxx | 外部依赖错误 | K8s API、kubectl、Arthas |
| 4xxx | 系统内部错误 | 数据库、文件系统、网络 |

### 10.3 错误码明细

#### 1xxx 认证/授权

| 错误码 | HTTP | 说明 |
|--------|------|------|
| 1001 | 401 | 未登录或 Token 过期 |
| 1002 | 403 | 无权限访问该资源 |
| 1003 | 401 | 用户名或密码错误 |
| 1004 | 403 | 非管理员无权访问管理接口 |

#### 2xxx 业务逻辑

| 错误码 | HTTP | 说明 |
|--------|------|------|
| 2001 | 404 | 资源不存在（连接/能力/任务） |
| 2002 | 400 | 参数校验失败 |
| 2003 | 409 | 状态冲突（如连接未就绪时执行诊断） |
| 2004 | 400 | 重复操作（如连接已存在） |
| 2005 | 404 | Pod 不存在或不可达 |
| 2006 | 400 | Arthas 未启动或未就绪 |
| 2007 | 400 | 诊断能力参数错误 |
| 2008 | 409 | 任务正在执行中，无法重复提交 |

#### 3xxx 外部依赖

| 错误码 | HTTP | 说明 |
|--------|------|------|
| 3001 | 502 | K8s API 调用失败 |
| 3002 | 502 | kubectl 执行失败 |
| 3003 | 502 | Arthas HTTP 调用失败 |
| 3004 | 504 | 外部依赖超时 |
| 3005 | 502 | LLM API 调用失败 |

#### 4xxx 系统内部

| 错误码 | HTTP | 说明 |
|--------|------|------|
| 4001 | 500 | 数据库操作失败 |
| 4002 | 500 | 文件系统错误 |
| 4003 | 500 | 内部服务异常 |
| 4004 | 503 | 服务不可用（如正在维护） |

---

**文档结束**
