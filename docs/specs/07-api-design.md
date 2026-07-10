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
7. [外部链接 API](#7-外部链接-api)
8. [Agent 工作台 API](#8-agent-工作台-api)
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

## 7. 外部链接 API

```
GET  /api/external-menu/groups             # 查询启用的外部链接菜单
POST /api/admin/external-menu/links        # 管理员新增链接
PUT  /api/admin/external-menu/links/{id}   # 管理员编辑链接
DELETE /api/admin/external-menu/links/{id} # 管理员删除链接
POST /api/admin/external-menu/links/{id}/toggle  # 启停
```

---

## 8. Agent 工作台 API

> Agent/Skill/MCP/Memory 相关接口以 `docs/specs/15-jvm-diagnosis-agent-platform.md` 为权威语义。本文补充 API 契约，确保前后端不再按 Arthas / K8s / MCP 分组暴露 AI 助手，而是以 Java Service Diagnosis Workspace 组织诊断。

### 8.1 创建服务诊断会话

```
POST /api/agent/sessions
```

**请求体**：

```json
{
  "service_name": "order-service",
  "cluster_name": "prod-k8s",
  "namespace": "order",
  "problem": "CPU 又高了，帮我定位",
  "connection_id": "optional-current-connection",
  "preferred_pod_name": "optional-current-pod"
}
```

**响应示例**：

```json
{
  "session_id": "agent-session-xxx",
  "service_key": "prod-k8s/order/order-service",
  "workspace_status": {
    "profile": "ready",
    "memory": "ready",
    "mcp": "service_scope_available",
    "arthas": "connected"
  }
}
```

### 8.2 问题分析与本体识别

```
POST /api/agent/sessions/{session_id}/analyze
```

此接口只做问题理解，不执行工具。

**响应示例**：

```json
{
  "problem": {
    "raw_text": "CPU 又高了，帮我定位",
    "service_name": "order-service"
  },
  "symptom": {
    "type": "cpu_high",
    "confidence": 85
  },
  "intent": "root_cause_analysis",
  "hypotheses": [
    {
      "id": "h1",
      "title": "热点线程消耗 CPU",
      "confidence": 70,
      "required_evidence": ["jvm.dashboard", "thread.top"]
    }
  ],
  "missing_context": []
}
```

### 8.3 生成诊断计划

```
POST /api/agent/sessions/{session_id}/plan
```

**响应示例**：

```json
{
  "plan_id": "plan-xxx",
  "steps": [
    {
      "id": "s1",
      "hypothesis_id": "h1",
      "capability_type": "skill",
      "capability_name": "cpu-high-thread-stack-trace",
      "risk_level": "low",
      "requires_confirmation": false
    },
    {
      "id": "s2",
      "capability_type": "arthas",
      "capability_name": "trace",
      "risk_level": "medium",
      "requires_confirmation": true
    }
  ]
}
```

### 8.4 执行与确认

```
POST /api/agent/sessions/{session_id}/confirm-action
POST /api/agent/sessions/{session_id}/execute
```

执行约束：

- 低风险动作可由计划自动执行。
- 中高风险动作必须先通过 `confirm-action`。
- 所有动作必须通过 Agent Tool Gateway。
- 执行结果必须返回 Evidence，并写入 `task_logs` / `step_logs`。

### 8.5 服务工作台

```
GET /api/services/{service_name}/workspace?cluster_name=prod-k8s&namespace=order
PUT /api/services/{service_name}/workspace
POST /api/services/{service_name}/resolve-connection
```

工作台响应需要包含：

- 服务画像状态。
- 已挂载 Skill。
- 可用 MCP Tool。
- CLI Adapter 状态。
- 当前解析 Pod 和 Arthas 连接状态。
- 服务记忆摘要。
- 历史案例命中摘要。

### 8.6 诊断流事件

P0 使用 SSE：

```
GET /api/agent/sessions/{session_id}/events
```

事件类型：

| 事件 | 说明 |
|---|---|
| `analysis` | 问题理解、服务上下文、症状和意图 |
| `hypothesis` | 诊断假设和待验证证据 |
| `plan` | 计划步骤、能力类型、风险等级 |
| `need_confirm` | 中高风险动作确认 |
| `tool_start` | 工具开始执行 |
| `evidence` | 结构化证据 |
| `report` | 诊断报告 |
| `memory_candidate` | 候选记忆 |
| `error` | 受控错误 |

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
