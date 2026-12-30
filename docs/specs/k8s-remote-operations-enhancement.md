# K8s 远程操作能力增强 — 增量 PRD

**文档状态**：已决策 / 增量需求规格（[§8](k8s-remote-operations-enhancement.md#8-门禁决策记录已全量收口无阻断级待确认项) 门禁决策记录已全量收口，**无阻断级待确认项，架构设计可启动**）
**日期**：2026-11-07
**Project Name**：`k8s_remote_operations_enhancement`
**Language**：中文
**Programming Language / Stack**：Python 3.11+、Flask、SQLite、原生 JavaScript、Kubernetes/kubectl、Arthas（**沿用现有栈，不新增框架/中间件/运行时**）
**文档定位**：增量 PRD。遵循 [`docs/README.md:5`](../README.md#L5) 的权威关系（当前阶段总入口 [`docs/MVP_ARCHITECTURE.md`](../MVP_ARCHITECTURE.md)、实现基线 [`docs/specs/release-baseline.md`](release-baseline.md)）；不覆盖四份架构权威与专项权威，仅描述增量需求、规格与验收口径。本文事实均来自团队已完成的只读代码底数研究，不重复探查、不虚构文件行号。`docs/plans/`、`docs/archive/` 已删除，本文不引用。

---

## 0. 结论速览（结论优先）

| 项 | 结论 |
|---|---|
| **一句话判断** | 底层能力（kubectl 执行、目标展开、工具分发、结果标准化、审计、脱敏、进度组件）已齐备；缺口集中在**批量编排、统一状态机、双维聚合、反馈闭环**四块「胶水层」，应以复用为主做增量集成，不新建第二套执行链。 |
| **核心可复用点** | 10 个（详见 [§9.2](k8s-remote-operations-enhancement.md#92-复用点清单10-个)），其中 `expand_targets`、`KubectlExecutor`、`make_runner`、`TaskExecutionGateway`、`build_result_payload` 是主骨架。 |
| **需求池** | P0 **16** 条（覆盖用户点名全部要素，对照表见 [§4.4](k8s-remote-operations-enhancement.md#44-p0-对原始需求覆盖对照表自检)）；P1 6 条；P2 5 条。 |
| **覆盖场景** | 12 个，逐项给出期望行为与验收判据（[§6](k8s-remote-operations-enhancement.md#6-覆盖场景清单12-个)，新增 S12 前端兼容）。 |
| **验证用例** | 23 条，供 QA 使用（[§7.2](k8s-remote-operations-enhancement.md#72-建议验证用例清单供-qa)）。 |
| **通道选型（硬约束）** | 三条既有「批量」路径（MCP `execute_batch`、`/api/tasks/batch-distribute`、`/api/diagnosis/batch-execute`）**都不能承载新能力**；新能力走**新增 `/api/tasks/*` 独立端点 + 新网关**，批次语义**零 DDL**落 `task_logs` JSON 字段，双维聚合走新增应用层服务（Q-01 已决策方案 B，[§1.5](k8s-remote-operations-enhancement.md#15-通道选型与兼容边界已收口的硬约束)、[§8.1](k8s-remote-operations-enhancement.md#81-q-01-决策方案-b零改-schema)）。 |
| **数据层决策（已决策）** | **方案 B 零改 Schema**：canonical fingerprint 不变、零迁移、零数据丢失、可直接集成在途工作区；A（新增表+空库重建）与 C（sidecar SQLite）**未采纳**（[§8.1](k8s-remote-operations-enhancement.md#81-q-01-决策方案-b零改-schema)）。代价硬约束：按 `run_id`/时间窗限流、JSON 契约测试固化、聚合重算幂等口径。 |
| **脱敏边界（已授权变更）** | **用户已授权调整 `GET /api/clusters` 响应体（覆盖原 H-05）**：本迭代 P0 对 `kubeconfig` 字段脱敏/裁剪，是**唯一被授权的破坏性变更**，须配套前端集群管理页全链路回归；「绝不外泄」清单不变（[§5.5](k8s-remote-operations-enhancement.md#55-反馈范围与脱敏边界)、[§8.2](k8s-remote-operations-enhancement.md#82-q-01q-09-决策全量清单) Q-06）。 |
| **并发控制（硬约束）** | 并发度确定值 **8**，复用 `KubectlExecutor` 全局 `BoundedSemaphore=8`（[`backend/core/kubectl.py:13-14`](../../backend/core/kubectl.py#L13-L14)），不叠加第二套并发控制、不设独立配额；须显式处理进程内幂等锁临界区与 SQLite 写竞争（[§1.5](k8s-remote-operations-enhancement.md#15-通道选型与兼容边界已收口的硬约束)、RK-11）。 |
| **运行期默认（已决策）** | 单目标超时 **60s** + 新增可配批次总超时；反馈维持 **2 秒轮询**、不启用 WebSocket；权限维持集群 + namespace 两级；MCP 固定 400 拒绝批量不变（[§8.2](k8s-remote-operations-enhancement.md#82-q-01q-09-决策全量清单) Q-02~Q-05/Q-07）。 |
| **node 维度（已决策）** | **两者都要**：筛选条件本次实现（展开为该 node 上的 Pod）+ 执行目标类型仅预留枚举/字段（本次不实现直连执行，返回 `unsupported`，不得静默降级为筛选）；不引入 SSH / 特权 DaemonSet / 主机网络 node 执行通道（[§5.2](k8s-remote-operations-enhancement.md#52-目标筛选条件完整矩阵)、N14）。 |
| **门禁状态** | **Q-01～Q-08 用户已决策、Q-09 主理人裁定；[§8](k8s-remote-operations-enhancement.md#8-门禁决策记录已全量收口无阻断级待确认项) 无阻断级待确认项，架构设计（任务 #5）可启动**（[§8](k8s-remote-operations-enhancement.md#8-门禁决策记录已全量收口无阻断级待确认项)）。 |
| **明确不做** | 不改整体架构、不加分布式组件、**8 条既有契约零破坏 + C1 经用户授权显式变更**、不做旧库迁移/原位升级、不启用 WebSocket、**不放开/不复用 MCP 批量通道**、不引入 node 直连执行通道。 |

### 0.1 集成边界速览

```mermaid
flowchart TB
    subgraph FE["前端：复用，不做大规模重构"]
        F1["toolbox.js 批量勾选 / _renderBatchResult / renderBatchSummary"]
        F2["execution-progress.js 2 秒轮询"]
        F3["error-notification.js 错误码映射"]
        F4["api.js safePost / safeGet"]
    end
    subgraph API["API 层：C2–C9 零破坏 + C1 经授权脱敏变更 + 新增批次端点"]
        A1["既有端点：clusters / pod/connect / pod/exec / tasks/runs / health（三条既有批量路径不复用、不放开）"]
        A2["【新增】/api/tasks 独立批次端点 + 新网关 + 进度 / 双维聚合"]
    end
    subgraph SVC["服务层：复用为主，仅新增编排器"]
        S1["make_runner 凭据到 executor"]
        S2["KubectlExecutor 全局信号量 8"]
        S3["expand_targets 目标展开"]
        S4["TaskExecutionGateway 执行"]
        S5["safety_service 脱敏 / audit_service 审计"]
        S6["RunLogStore 结果标准化"]
        S7["【新增】BatchOrchestrator：状态机 / 并发 / 重试 / 双维聚合"]
    end
    subgraph DATA["数据层：方案 B 零 DDL，fingerprint 不变"]
        D1["task_logs（run_id 语义不变）"]
        D2["复用 target_json / result_json / params_json 承载批次语义 + 新增应用层双维聚合服务"]
    end
    FE --> API --> SVC --> DATA
    S7 -.复用.-> S1
    S7 -.复用.-> S2
    S7 -.复用.-> S3
    S7 -.复用.-> S4
    S7 -.复用.-> S5
    S7 -.复用.-> S6
```

---

## 1. 产品目标与非目标

### 1.1 原始需求复述（重点逐字保留）

> 基于现有代码库，**复用已有能力并避免重复实现**，完善并集成作为核心竞争点的 K8s 远程操作功能，交付**可直接集成的改动**。功能应支持通过 K8s 命令**连接集群节点及不同命名空间下 pod 等目标资源**，完整覆盖**连接配置、目标选择、远程命令执行、工具分发、多目标批量任务编排、结果汇总、异常处理与操作反馈**。明确纳入：**凭据来源与连接参数**；**目标筛选条件（节点、命名空间、pod、标签/名称、资源类型）**；**任务状态（待执行、运行中、成功、部分成功、失败、超时、中断）**；**结果字段（目标标识、任务标识、命令、时间、状态、输出/错误输出、失败原因、耗时、重试/进度信息、操作上下文）**；**反馈范围（单目标、批次、全局汇总与敏感信息脱敏边界）**。结果需**按目标与任务两个维度分别聚合成功、失败及输出**。对标同类工具中**覆盖完整、交互与反馈体验较好**的设计点，逆向梳理**能力边界、缺口与可补充项**，补齐**多目标批量操作、部分失败、连接中断、权限不足、超时、进度反馈和可追溯反馈**等场景。**保持现有模块接口与数据结构兼容，不改变整体架构，满足单机部署与运行约束**。最终交付需以**结构化清单**输出：变更范围（逐项标注可集成性）、复用点、覆盖场景、验证用例与结果（逐项标注验证结论）、遗留风险。

### 1.2 产品目标（3 个正交目标）

| # | 目标 | 可度量结果 |
|---|---|---|
| G1 | **能力完整**：把「单目标远程操作」升级为「多目标批量编排」全链路 | 支持 ≥6 类筛选维度、7 态状态机、11 类结果字段、3 层反馈、双维聚合，12 个场景全部有明确期望行为 |
| G2 | **反馈可信**：任何时刻用户都能看清进度、部分失败与原因，且可追溯 | 批次进度 `done/total` 单调递增；每条结果可回溯到 `run_id` + 目标快照 + 连接/能力快照 + 审计；公共响应敏感信息零泄漏 |
| G3 | **增量可集成**：以复用方式落地，不破坏既有契约与单机部署 | C2–C9 八条既有契约零破坏回归 100% 通过；C1 经用户授权显式变更且前端全链路回归通过；零 DDL、canonical fingerprint 不变；不新增进程/端口/中间件/外部依赖；`replicas=1` 与 `/api/health` 语义不变 |

### 1.3 非目标（明确边界）

| # | 非目标 | 依据 / 说明 |
|---|---|---|
| N1 | **不改变整体架构** | 真实动作唯一链路仍为 `CapabilityRegistry → SafetyGate → ActionExecutor → Task Center → task_logs.id（对外 run_id）→ Evidence`（[`docs/specs/release-baseline.md:20-29`](release-baseline.md#L20-L29)）；本增量只在该链路的服务层补编排器 |
| N2 | **维持单机单实例** | [`deploy/k8s/single-instance.yaml:19-21`](../../deploy/k8s/single-instance.yaml#L19-L21) 为 `replicas:1` + `strategy: Recreate`；SQLite 单文件 WAL、10+ 处进程内全局字典/锁；不引入多副本、HPA、独立 Worker、共享 SQLite |
| N3 | **不引入分布式锁 / 消息队列 / 多 Worker** | 并发仅使用进程内 `KubectlExecutor` 的 `BoundedSemaphore=8`（[`backend/core/kubectl.py:17-272`](../../backend/core/kubectl.py#L17-L272)）与进程内状态；批次状态落 SQLite |
| N4 | **8 条既有契约零破坏 + C1 经授权显式变更** | 逐条清单见 [§1.4](k8s-remote-operations-enhancement.md#14-既有对外契约回归基线8-条零破坏-c1-经授权显式变更)；C2–C9 的响应字段、状态码、错误结构只允许「新增」，不允许「改名/删除/改语义」；**C1 由用户显式授权（Q-06）调整 `GET /api/clusters` 响应体，本迭代 P0 对 `kubeconfig` 字段脱敏/裁剪，是本次唯一被授权的破坏性变更**，须配套前端集群管理页全链路回归（TC-22/TC-23） |
| N5 | **不做旧库迁移 / 原位升级 / 数据回填** | [`docs/specs/release-baseline.md:15`](release-baseline.md#L15)、[`docs/release/release-runbook.md:131,147`](../release/release-runbook.md#L131)：fingerprint mismatch 必须 fail closed，禁止 `ALTER TABLE`、reconcile、backfill |
| N6 | 不改 Python 最低版本、AgentScope 版本与运行时选择 | 沿用 Python 3.11+ 与 `AGENT_ROLE_RUNTIME=builtin` 默认；属方向性门禁范围 |
| N7 | 不启用 WebSocket 实时推送 | [`static/js/core/websocket-client.js:16-27`](../../static/js/core/websocket-client.js#L16-L27) 已禁用；**Q-04 已决策**：本迭代维持 2 秒轮询（[`static/js/components/execution-progress.js:17-280`](../../static/js/components/execution-progress.js#L17-L280)）、150 次上限；实时推送不在本迭代范围（P2-01） |
| N8 | **不放开 / 不复用 MCP 批量通道** | `POST /api/mcp/v1/execute`（[`api/mcp_standard.py:76-84`](../../api/mcp_standard.py#L76-L84)）函数名虽为 `execute_batch`，函数体却只返回 `{"error":"batch MCP execution is not supported"}, 400`，是**设计上刻意禁止批量**的安全模型（token / stable scope / allowlist / target resolution / tool identity 只经单工具路由求值一次）；新增多目标批量**不得复用或放开此通道**，须走新增独立端点/新网关（[§1.5](k8s-remote-operations-enhancement.md#15-通道选型与兼容边界已收口的硬约束)） |
| N9 | 不新建第二套 kubectl 封装 / 执行引擎 / 错误码体系 | [`backend/pod_monitor.py:32-215`](../../backend/pod_monitor.py#L32-L215) 已是重复封装、[`backend/cli/error_mapper.py:6-74`](../../backend/cli/error_mapper.py#L6-L74) 已是第二套错误码；本增量以复用/收敛为原则，不新增同类重复实现 |
| N10 | 不做前端大规模重构、不新增诊断域、不做拖拽编排 / 能力市场 | 沿用 [`docs/specs/08-frontend-design.md`](08-frontend-design.md) 权威；仅做批次看板的增量增强 |
| N11 | 本 PRD 不修改任何业务代码 | 只产出本文一份文档；数据库方案已由**用户决策为方案 B 零改 Schema**（[§8.1](k8s-remote-operations-enhancement.md#81-q-01-决策方案-b零改-schema)），架构设计可据此启动，PRD 不再另作方案假定 |
| N12 | **不叠加第二套并发控制，不假定现有串行实现支持并发** | 批量并发度上限 ≤8 且**复用** `KubectlExecutor` 全局 `BoundedSemaphore=8`（[`backend/core/kubectl.py:13-14`](../../backend/core/kubectl.py#L13-L14)）；须显式处理 `ensure_single` 进程内幂等锁临界区（`tool_distribution_gateway.py:234-304`）与 `tool_package_distributions` 表（[`models/schema.py:502-522`](../../models/schema.py#L502-L522)，写入见 `:435-444`）的 SQLite 写竞争（WAL + `busy_timeout=5000`、无连接池）；现有 `distribute` 为 `:617-618` 双层 for 循环、`:640` 单例注释自述「单 worker」（[§1.5](k8s-remote-operations-enhancement.md#15-通道选型与兼容边界已收口的硬约束)、RK-11） |
| N13 | **仅 C1 经授权可改响应体，其余既有响应零破坏；不破坏 ready 语义** | Q-06 用户显式授权调整 `GET /api/clusters`（[`api/clusters.py:72-95`](../../api/clusters.py#L72-L95)）响应体，本迭代 P0 对 `kubeconfig` 字段脱敏/裁剪并配套前端全链路回归；C2–C9 一律不改；`GET /api/health`（[`server.py:545-558`](../../server.py#L545-L558)）ready 语义被 `Dockerfile:45-46`、`Makefile:65,85`、[`deploy/k8s/single-instance.yaml:58-72`](../../deploy/k8s/single-instance.yaml#L58-L72) 探针依赖，新增启动检查不得破坏（[§1.5](k8s-remote-operations-enhancement.md#15-通道选型与兼容边界已收口的硬约束)、[§8.2](k8s-remote-operations-enhancement.md#82-q-01q-09-决策全量清单)） |
| N14 | **本迭代不引入 node 直连执行通道** | Q-08 决策「两者都要」中的执行目标类型**仅预留枚举/字段，本次不实现直连执行**；不引入 SSH / 特权 DaemonSet / 主机网络 node 执行通道；请求该能力返回 `unsupported` 错误码与明确提示，**不得静默降级为筛选**（[§5.2](k8s-remote-operations-enhancement.md#52-目标筛选条件完整矩阵)、[§8.2](k8s-remote-operations-enhancement.md#82-q-01q-09-决策全量清单)） |

### 1.4 既有对外契约回归基线（8 条零破坏 + C1 经授权显式变更）

| # | 契约 | 出处 | 兼容要求 |
|---|---|---|---|
| C1 | `GET /api/clusters` → `{clusters:[{id,name,kubeconfig,context}]}`；`<id>/namespaces`、`?namespace=` 的 `<id>/pods` | [`api/clusters.py:72-95,266,305`](../../api/clusters.py#L72-L95) | **经用户显式授权（Q-06，覆盖原 H-05）允许调整响应体**：本迭代 P0 对 `kubeconfig` 字段做**脱敏/裁剪**，响应不再含 kubeconfig 明文内容或路径；为本次**唯一被授权的破坏性变更**；`kubeconfig` 内容/路径、token、password、PEM 私钥、命令内嵌密钥**绝不外泄**清单不变；须配套**前端集群管理页全链路回归**（`app-ui.js:6819,6892,6906,7030`，TC-22/TC-23）；其余字段与 `<id>/namespaces`、`<id>/pods` 保持不变 |
| C2 | `POST /api/pod/connect` → `{ok,connection_id,...}`，`connection_id={cluster}/{ns}/{pod}`（非 admin 加 `@u<id>`） | [`api/pod_apis.py:36-41,109-178`](../../api/pod_apis.py#L36-L41) | 生成规则不变；`connection_id` 仍不得在公共响应外泄 |
| C3 | `POST /api/pod/exec` 请求 `{cluster_name,namespace,pod_name,container,command,cwd,timeout}` → `{stdout,stderr,rc,cwd}`，含危险命令正则拦截 | [`server.py:2373-2424`](../../server.py#L2373-L2424) | 请求/响应字段不变，危险命令拦截保留 |
| C4 | `POST /api/tasks/batch-distribute` → `{batch_id,total,expanded_pods,results[],summary:{success,failed,skipped}}` | [`api/task_center.py:5333-5443,5428-5443`](../../api/task_center.py#L5333-L5443)；前端 [`static/js/components/toolbox.js:2055-2068,2058-2060`](../../static/js/components/toolbox.js#L2055-L2068) 直接消费 `summary` | **响应体不得改动**；`summary` 为响应内实时计数**不落库**、三键语义不变；该端点已被工具批量分发占用且底层为串行 for 循环（`tool_distribution_gateway.py:602-631`），只作**契约形状参考**，**不可作新批量承载体**；批次历史另走新增端点 + 新载体（[§1.5](k8s-remote-operations-enhancement.md#15-通道选型与兼容边界已收口的硬约束)） |
| C5 | `GET /api/tasks/overview`、`/api/tasks/runs`（`{runs,total,limit,offset}`）、`/runs/<run_id>/logs`（`{run}`） | [`api/task_center.py:4317,5906,5931`](../../api/task_center.py#L4317) | 分页参数与返回结构不变 |
| C6 | 统一 `@login_required` + `credentials:'include'` + 401 跳 `/login.html`；错误 `{"error":...}`/`{"ok":false,...}`；成功 `{"ok":true}` | [`static/js/core/api.js:21-191`](../../static/js/core/api.js#L21-L191) | 认证与错误包装不变 |
| C7 | 真实动作唯一链路与 `task_logs.id == run_id`；模型文本只能是 inference | [`docs/specs/release-baseline.md:20-29,70`](release-baseline.md#L20-L29) | 批量子任务同样每条产生唯一 `run_id`，不得用模拟输出 |
| C8 | MCP token / 稳定 scope / allowlist；`POST /api/mcp/v1/execute` 固定 400 拒绝批量 | [`api/mcp_proxy.py:523-536`](../../api/mcp_proxy.py#L523-L536)、[`api/mcp_standard.py:76-84`](../../api/mcp_standard.py#L76-L84) | **刻意禁止批量，保持不变且不得复用或放开**（N8、[§1.5](k8s-remote-operations-enhancement.md#15-通道选型与兼容边界已收口的硬约束)） |
| C9 | `GET /api/health` ready 语义 `{ok,status:"ready",version:"release",runtime,database}` 200 / 未就绪 503 | [`server.py:545-558`](../../server.py#L545-L558)；探针 `Dockerfile:45-46`、`Makefile:65,85`、[`deploy/k8s/single-instance.yaml:58-72`](../../deploy/k8s/single-instance.yaml#L58-L72) | 字段与状态码不变；**新增启动检查不得破坏 ready 语义**；Q-01 已决策方案 B **零 DDL**，canonical fingerprint 与 PRAGMA contract 不变，fingerprint 行为符合基线 |

### 1.5 通道选型与兼容边界（已收口的硬约束）

> 来源：后端只读复核 + 前端契约研究二次交叉核实（H-01~H-08），以及 [§8.2](k8s-remote-operations-enhancement.md#82-q-01q-09-决策全量清单) 用户门禁决策（Q-01~Q-08）与主理人裁定（Q-09）。以下为**已收口的方案选点硬约束**，不是待确认项（统一登记于 [§8.3](k8s-remote-operations-enhancement.md#83-硬约束清单已收口含本次决策覆盖)）；**[§8](k8s-remote-operations-enhancement.md#8-门禁决策记录已全量收口无阻断级待确认项) 无阻断级待确认项**。

**三条既有「批量」路径都不能承载新能力**

| 路径 | 实际语义 | 结论 |
|---|---|---|
| `POST /api/mcp/v1/execute`（[`api/mcp_standard.py:76-84`](../../api/mcp_standard.py#L76-L84)） | 函数名 `execute_batch`，函数体只返回 `{"error":"batch MCP execution is not supported"}, 400`；刻意禁止批量，token / stable scope / allowlist / target resolution / tool identity 只经单工具路由求值一次 | **不得复用、不得放开**；批量须走新增独立端点/新网关 |
| `POST /api/tasks/batch-distribute`（[`api/task_center.py:5333-5443,5428-5443`](../../api/task_center.py#L5333-L5443)） | 已被「工具批量分发」占用；`summary{success,failed,skipped}` 只在 HTTP 响应实时计数、**不落库**；底层 `distribute()` 为串行 for 循环（`tool_distribution_gateway.py:602-631`）无并发/重试 | 只作**契约形状参考**，**不可作承载体**；响应体不得改动（前端 `toolbox.js:2058-2060` 直接消费） |
| `POST /api/diagnosis/batch-execute`（[`api/diagnosis.py:466-566`](../../api/diagnosis.py#L466-L566)） | `ArthasCommandExecutor.execute_batch` 为**单 connection 多命令**，不是多 Pod | 不可作承载体 |

**结论（通道）**：新能力 = **新增 `/api/tasks/*` 系列独立端点 + 新网关 + 新增应用层双维聚合服务**；**Q-01 已决策方案 B 零改 Schema**：批次语义（`batch_id`/`parent_run_id`/`retry_count`/进度/聚合中间态）落 `task_logs` 现有 `target_json`/`result_json`/`params_json`（[`models/schema.py:406-432`](../../models/schema.py#L406-L432)），**零 DDL、零迁移、零数据丢失、canonical fingerprint 不变**；既有单目标端点契约 `/api/arthas/exec:1114`、`/api/toolbox/capabilities/<id>/execute`、`/api/diagnosis/*` 的请求/响应**一律不改**。

**结论（脱敏与就绪）**：**Q-06 用户已授权调整 `GET /api/clusters`（[`api/clusters.py:72-95`](../../api/clusters.py#L72-L95)）响应体**（覆盖原 H-05），本迭代 P0 对 `kubeconfig` 字段脱敏/裁剪并配套前端集群管理页全链路回归（TC-22/TC-23）；其余既有响应（C2–C9）零破坏；`GET /api/health`（[`server.py:545-558`](../../server.py#L545-L558)）ready 语义被 `Dockerfile:45-46`、`Makefile:65,85`、[`deploy/k8s/single-instance.yaml:58-72`](../../deploy/k8s/single-instance.yaml#L58-L72) 探针依赖，新增启动检查不得破坏。

**路径与组件口径（易错点）**

| 项 | 正确口径 |
|---|---|
| 任务中心前缀 | **`/api/tasks`**（[`api/task_center.py:52`](../../api/task_center.py#L52)）；全库**不存在** `/api/task-center/*`，本文统一使用 `/api/tasks/*` |
| `/api/pod/*` | **不是单一蓝图**：`connect` / `disconnect` / `connections` / `upgrade-to-arthas` / `diagnose` 在 [`api/pod_apis.py`](../../api/pod_apis.py)（经 [`server.py:828-829`](../../server.py#L828-L829) 的 `register_pod_apis` 闭包内 `@app.route` 注册）；`/api/pod/files*`、`/api/pod/exec` 是 [`server.py`](../../server.py) 内联（`:2241,2279,2304,2340,2373,2427`）。若描述「扩展 Pod 执行链」须**同时覆盖两处** |
| [`api/cleanup.py:19`](../../api/cleanup.py#L19) 的 `cleanup_bp` | **静态判定未挂载**（全库无 import、无 `register_blueprint`；[`api/__init__.py:90-136`](../../api/__init__.py#L90-L136) 与 [`server.py:699`](../../server.py#L699) 注册清单均无）→ 死代码，**不得列为可复用组件**（[§9.2.1](k8s-remote-operations-enhancement.md#921-明确排除的既有实现不得复用)） |

**并发控制口径**：批量并发度确定值 **8**（Q-02 已决策），须**复用** `KubectlExecutor` 的全局 `BoundedSemaphore=8`（[`backend/core/kubectl.py:13-14`](../../backend/core/kubectl.py#L13-L14)），**不得叠加第二套并发控制、不设独立配额**；须显式处理 `ensure_single` 进程内幂等锁临界区（`tool_distribution_gateway.py:234-304`）与 `tool_package_distributions` 表（写入见 `:435-444`）的 SQLite 写竞争（WAL + `busy_timeout=5000`、无连接池）；不能假定现有串行实现（`:617-618` 双层 for 循环 `tool_rows × targets`、`:640` 单例注释自述「单 worker」）支持并发。

**方案 B 代价硬约束（Q-01 决策配套，必须落设计）**

| # | 代价 | 硬约束 |
|---|---|---|
| B-1 | 无专用索引 | 查询必须按 `run_id` / 时间窗限流，禁止全表扫描；分页上限可配 |
| B-2 | 字段语义靠约定 | 必须用 **JSON 契约测试**固化 `target_json` / `result_json` / `params_json` 的键名、类型、必填项与版本标识 |
| B-3 | 聚合在应用层 | 必须定义**批次结果重算 / 幂等口径**：同一批次重复重算结果一致，重算不新增 run、不改原终态 |

**已决策的运行期默认参数（Q-02/03/04/05/07）**：并发 `8`（复用全局 `BoundedSemaphore=8`、无独立配额）；单目标超时 `60s`（沿用 `task_definitions.timeout_seconds` 与命令分类超时表）+ **新增可配批次总超时**；反馈维持 **2 秒轮询**、不启用 WebSocket；权限维持**集群 + namespace 两级**，不扩展到 Pod/标签/操作级；MCP `POST /api/mcp/v1/execute` 固定 400 拒绝批量保持不变。

---

## 2. 用户故事

| # | 用户故事 | 覆盖环节 |
|---|---|---|
| US1 | **As an 管理员，I want** 用已有 kubeconfig / context 配置集群凭据与连接参数（超时、并发度），且只看到脱敏后的引用，**so that** 无需暴露密钥即可让平台连接集群节点与多命名空间 Pod。 | 配置凭据 |
| US2 | **As an SRE，I want** 按 node / namespace / pod / 标签 selector / 名称匹配 / 资源类型组合筛选目标并预览展开清单与数量，**so that** 批次下发前能确认目标边界、避免误操作全集群。 | 目标选择 |
| US3 | **As an SRE，I want** 对筛选结果批量下发远程命令或工具分发（复用既有幂等分发策略），**so that** 一次操作即可覆盖几十个目标而无需逐个点击。 | 批量下发 / 工具分发 |
| US4 | **As an SRE，I want** 实时看到批次与每个目标的进度（`done/total`、当前目标、耗时、重试次数），**so that** 长批次执行期间不盲等、能判断卡点。 | 实时进度 |
| US5 | **As an operator，I want** 分别按「目标维度」和「任务/命令维度」查看成功、失败及输出统计，**so that** 能快速回答「哪几个 Pod 失败」与「哪条命令失败最多」。 | 双维聚合 |
| US6 | **As an operator，I want** 在部分失败、连接中断、权限不足 Forbidden、超时时看到分类明确的失败原因，并只对失败目标重试或取消整个批次，**so that** 不用整批重跑、也不重复执行已成功的危险动作。 | 异常处理 / 重试幂等 / 取消 |
| US7 | **As an operator，I want** 在单目标 / 批次 / 全局汇总三个层级获得一致的反馈，且所有输出已脱敏，**so that** 分享与导出结果时不会泄漏 token、kubeconfig 或内网信息。 | 反馈范围 / 脱敏 |
| US8 | **As an auditor，I want** 每条结果都能追溯到 actor、连接快照、能力快照、命令、`run_id` 与审计记录，**so that** 事后可复核「谁、在哪个目标、执行了什么、结果如何」。 | 可追溯审计 / 脱敏导出 |

---

## 3. 同类工具逆向分析（7 组）

### 3.1 能力定位象限图

> X 轴＝交互与反馈体验成熟度；Y 轴＝批量编排与结果聚合覆盖度。分数均匀分布 0–1，含本项目「现状」与「目标态」两个定位点。

```mermaid
quadrantChart
    title K8s 远程批量操作能力定位
    x-axis 交互反馈体验弱 --> 交互反馈体验强
    y-axis 编排与聚合覆盖低 --> 编排与聚合覆盖高
    quadrant-1 标杆区（体验强·覆盖高）
    quadrant-2 工程强·体验弱
    quadrant-3 基础区
    quadrant-4 单点顺手·编排弱
    kubectl+shell批量: [0.18, 0.32]
    k9s: [0.70, 0.15]
    Lens: [0.88, 0.28]
    Rancher UI: [0.76, 0.44]
    Ansible k8s 模块: [0.34, 0.84]
    Argo Workflows: [0.46, 0.93]
    蓝鲸标准运维 / AWX / SaltStack: [0.82, 0.88]
    本项目现状: [0.40, 0.12]
    本项目目标态: [0.72, 0.68]
```

**定位结论**：本项目现状落在「基础区」——有串行批量分发与简易结果徽标，但缺状态机、双维聚合与进度闭环；目标态为「标杆区下沿」，即对齐运维批量执行工具的反馈体验，但受单机单实例约束不追求分布式调度能力（Y 不设到 0.9+）。

### 3.2 逐项设计点对比表

| 对标对象 | 目标选择交互 | 批次进度反馈 | 部分失败呈现 | 结果双维聚合 | 可追溯审计 | 脱敏边界 | 本项目可借鉴点 |
|---|---|---|---|---|---|---|---|
| **kubectl 原生多目标 / shell 批量**（`-l`、`-A`、`for`+`xargs -P`） | `-l` 标签选择、`-A` 跨命名空间、名称/资源类型过滤，声明式且可预览 `get -o name` | 无内建进度，靠 shell 输出；`-P` 控并发 | 靠退出码与手工汇总，无聚合 | 无 | 无（依赖外部日志） | 依赖使用者自律 | 目标筛选语义（标签/`-A`/名称）已由 `expand_targets` 覆盖，本增量补「展开预览 + 数量上限 + 去重」 |
| **Lens**（Kubernetes IDE） | 多集群/命名空间树形导航、资源联动、批量勾选工作负载 | 单资源操作即时反馈，批量弱 | 逐项 toast，缺少批次汇总视图 | 无 | 依赖集群审计 | UI 不回显 Secret 明文 | 树形目标导航与「先预览再执行」的交互节奏；Secret 不回显的克制 |
| **k9s**（终端 TUI） | 快捷键过滤、标签/命名空间快速切换、单资源聚焦 | 实时刷新的单资源状态，体验极顺 | 单资源错误即时可见 | 无 | 无 | 不展示 Secret 值 | 步骤态 `○⟳✓✗`（本项目 `diagnosis-progress.js:17-79` 已有）与错误即时映射 |
| **Rancher UI** | 多集群 + 项目/命名空间两级、工作负载批量选择 | 批量操作进度条与逐项状态 | 部分失败列表 + 失败原因 | 以资源为中心的轻量汇总 | 项目级审计事件 | 凭据由后端托管，UI 只见引用 | 「批次进度条 + 逐项状态 + 失败原因」三件套；凭据仅暴露引用 |
| **Ansible k8s 模块 / kubernetes.core** | inventory / 标签 / 主机模式匹配 | `serial` 批次、`--forks` 并发、逐 host 回调 | `failed` / `unreachable` 分离，play recap 汇总 | play recap 按 host 与 task 分列 | 事实缓存 + 回调审计 | `no_log: true` 抑制敏感输出 | **`serial`+`forks` 并发模型**（对应本项目信号量 8）、**play recap 即双维聚合原型**、`no_log` 脱敏开关 |
| **Argo Workflows** | DAG / `withItems` 参数化目标展开 | 节点级状态、重试、超时、进度可视化 | `retryStrategy` + `when` 表达式，失败节点与成功节点并存 | 每 template/node 状态与输出工件 | 完整 workflow 事件与工件归档 | 工件与 Secret 分离引用 | 状态机 + `retryStrategy` + `activeDeadlineSeconds` 超时 + 工件引用的形式化定义 |
| **蓝鲸标准运维 / Ansible AWX / SaltStack** | 可视化目标分组、标签/资产选择器、执行前确认 | 全局进度 + 步骤条 + 单目标实时日志 | **部分成功显式终态**，失败节点可单独重试 | **按目标 / 按任务双维报表**，成功率与耗时 | job id + 操作人 + 参数快照 + 全程审计 + 可导出 | 参数/输出分级脱敏，导出二次脱敏 | **本增量的主要体验标杆**：7 态含 `partial_success`、单失败目标重试、双维报表、审计导出、脱敏边界 |

### 3.3 逆向梳理：能力边界、缺口与可补充项

> 「本项目现状」列引用团队已验证的只读代码底数事实，不虚构行号。

| # | 能力点 | 同类做法（标杆） | 本项目现状 | 缺口 | 补齐建议 | 优先级 |
|---|---|---|---|---|---|---|
| B1 | 目标筛选完整度 | 标签 / 名称 / 命名空间 / 节点 / 资源类型组合 + 展开预览 | [`services/tool_distribution_gateway.py:521-600`](../../services/tool_distribution_gateway.py#L521-L600) `expand_targets` 支持 `namespace`/`selector`/`pods` 三种 `target_type`，含 `-l` 与 `selector` 模式 `-A` 跨 ns | **缺 node 维度**、缺名称匹配器、缺资源类型枚举、缺展开预览与数量上限；node 执行目标类型未实现 | 复用 `expand_targets` 并**扩展 node 维度与名称/资源类型匹配器**，增加展开预览 API 与去重/上限；**Q-08 已决策 node 双语义**：筛选条件本次实现（复用 `expand_targets` + `get_pods` 的 node 字段展开为该 node 上的 Pod），执行目标类型仅预留枚举/字段、本次不实现直连执行，返回 `unsupported` 且不得静默降级为筛选（[§5.2](k8s-remote-operations-enhancement.md#52-目标筛选条件完整矩阵)、N14） | P0 |
| B2 | 多目标批量编排 | `serial` + `forks` 并发、批次 id、目标级任务 | [`services/tool_distribution_gateway.py:602-631`](../../services/tool_distribution_gateway.py#L602-L631) `distribute()` 为**串行 for 循环**；[`api/task_center.py:5433`](../../api/task_center.py#L5433) 的 `batch_id` 仅是响应临时串、**不落库**；所有任务表**无 `batch_id`/`parent_run_id`/`retry_count`/`concurrency` 字段** | 无批次实体、无并发、无取消传播 | 新增 `BatchOrchestrator`（进程内，复用全局信号量 8），批次/目标/子任务三级模型；**Q-01 已决策方案 B：零 DDL**，批次语义落 `task_logs` JSON 字段，双维聚合走新增应用层服务（[§8.1](k8s-remote-operations-enhancement.md#81-q-01-决策方案-b零改-schema)） | P0 |
| B3 | 统一任务状态机 | 7 态含 `partial_success`、`interrupted`，含合法迁移 | 至少 4 套枚举并存：`ArthasCommandExecutor.ExecutionStatus`（[`backend/core/arthas_executor.py:234-601`](../../backend/core/arthas_executor.py#L234-L601)，含 `require_confirm`）、`connection_state` 12 态（[`backend/core/connection_state.py:17-351`](../../backend/core/connection_state.py#L17-L351)）、`task_logs.status`/`task_definitions.status`（[`models/schema.py:381-432`](../../models/schema.py#L381-L432)）、前端 `○⟳✓✗` 步骤态 | 无统一状态机、无批次终态推导、无合法迁移约束 | 定义 7 态 + 迁移图（[§5.3](k8s-remote-operations-enhancement.md#53-任务状态机7-态)），**用适配层双向映射，不改既有枚举定义**；批次专有态仅在批次上下文表达 | P0 |
| B4 | 部分失败与异常分类 | `failed`/`unreachable`/`timeout` 分类、逐项原因码 | [`api/task_center.py:5333-5443`](../../api/task_center.py#L5333-L5443) 只有 `success/failed/skipped` 计数；[`backend/cli/error_mapper.py:6-74`](../../backend/cli/error_mapper.py#L6-L74) 已有 `map_kubectl_error`（Pod/ns not found、Forbidden、unable to connect、retryable 标记）；[`backend/exceptions.py:21-320`](../../backend/exceptions.py#L21-L320) 有 `ErrorCode` 1xxx–6xxx | 失败原因无结构化分类码、无 `partial_success` 终态、错误码两套并存 | 复用 `map_kubectl_error` + `ErrorCode` 建立**统一失败分类码表**，新增批次 `partial_success` 推导 | P0 |
| B5 | 进度反馈 | 全局进度 + 步骤条 + 单目标实时日志 | [`static/js/components/execution-progress.js:17-280`](../../static/js/components/execution-progress.js#L17-L280) 2 秒轮询 / 150 次上限 / 步骤状态 / 取消；[`static/js/components/diagnosis-progress.js:17-79`](../../static/js/components/diagnosis-progress.js#L17-L79) `○⟳✓✗`；[`static/js/core/websocket-client.js:16-27`](../../static/js/core/websocket-client.js#L16-L27) **推送已禁用** | 服务端无批次进度实体，轮询无 `done/total` 数据源 | 复用现有 2 秒轮询组件，新增批次进度字段（`done/total/percent/current_target`），不启用 WebSocket | P0 |
| B6 | 结果双维聚合 | play recap / 按目标与按任务双维报表 + 成功率/耗时 | `tool_package_distributions`（[`models/schema.py:502-522`](../../models/schema.py#L502-L522)）结果结构最完整（`local_sha256`/`pod_sha256`/`pod_check_status`/`stderr`）；**全库 GROUP BY 仅 5 处简单计数**；无双维聚合 | 无按目标 / 按任务聚合口径、无分页导出 | 定义双维聚合口径（[§5.6](k8s-remote-operations-enhancement.md#56-双维聚合定义)），**Q-01 已决策新增应用层聚合服务（零 DDL）**，按 `run_id`/时间窗限流并以 JSON 契约测试固化字段语义，新增分页与脱敏导出 | P0 |
| B7 | 结果字段标准化 | 每 job 含目标、命令、时间、状态、输出、原因、耗时、重试、上下文 | [`services/run_log_store.py:13-235`](../../services/run_log_store.py#L13-L235) `build_result_payload` 已有 `{summary{stdout,stderr,truncated,message},exit_code,artifact_refs,log_ref}`、16KB 限额、路径穿越防护；`task_logs` 有 `duration_ms`/`error_message`/`connection_snapshot_json`/`capability_snapshot_json` | **缺 retry_count / progress / batch_id / 失败分类码**；**落库前不脱敏**，stdout/stderr 仅 2000B preview | 复用 `build_result_payload` 与 `task_logs` 字段，补齐缺失字段（[§5.4](k8s-remote-operations-enhancement.md#54-结果字段完整表)），**落库前统一脱敏** | P0 |
| B8 | 可追溯审计 | job id + 操作人 + 参数快照 + 全程审计 + 导出 | [`services/audit_service.py:8-466`](../../services/audit_service.py#L8-L466) 全量审计；[`services/authorization_service.py:14-149`](../../services/authorization_service.py#L14-L149) 仅**集群 + ns 两级**（`filter_namespaces` 支持 `*`）；`arthas_command_logs`（[`models/schema.py:77-95`](../../models/schema.py#L77-L95)）含 `masked_output`/`duration_ms`/`risk_level` | 无 Pod/标签/操作级鉴权；批次维度审计关联弱 | 复用 `audit_service` 写批次/目标/子任务三级审计；**Q-05 已决策维持集群 + namespace 两级，不扩展 Pod/标签/操作级** | P0 |
| B9 | 敏感信息脱敏边界 | `no_log`、Secret 引用化、导出二次脱敏、凭据不回显 | [`services/safety_service.py:65-113`](../../services/safety_service.py#L65-L113) `mask_sensitive_output` 覆盖 password/token/api_key/PEM/IPv4；但 `GET /api/clusters`（[`api/clusters.py:72-95`](../../api/clusters.py#L72-L95)）返回 **kubeconfig 明文**，[`services/run_log_store.py:13-235`](../../services/run_log_store.py#L13-L235) **落库前不脱敏** | 脱敏未覆盖「入口 + 落库 + 导出」全链路；无「绝不外泄」字段清单 | **Q-06 用户已授权调整 `GET /api/clusters` 响应体**（覆盖原 H-05）：本迭代 P0 对 `kubeconfig` 字段脱敏/裁剪，配套前端集群管理页全链路回归（TC-22/TC-23）；定义三层反馈脱敏边界与绝不外泄清单（[§5.5](k8s-remote-operations-enhancement.md#55-反馈范围与脱敏边界)），五处强制 `mask_sensitive_output` | P0 |
| B10 | 目标选择交互组件 | 树形导航、批量勾选 indeterminate、执行前确认 | [`static/js/components/toolbox.js:1823-2261`](../../static/js/components/toolbox.js#L1823-L2261) 批量勾选 + `_renderBatchResult` + `renderBatchSummary` + `batch-result-badge`；`connections.js:298-324`、`sampling-history.js:259-270,360-405` 全选/indeterminate；`multi-conn-selector.js:15-210` **是单选模态框** | 多集群/多目标选择器为单选，无法一次选 node+ns+pod 组合 | 复用勾选与 indeterminate 模式，扩展 `multi-conn-selector` 为多选（P1），批次看板复用 `renderBatchSummary` | P1 |
| B11 | 工具分发幂等 | sha256 校验、缺失自动补发、修复策略 | [`services/tool_distribution_gateway.py:173-378`](../../services/tool_distribution_gateway.py#L173-L378) `inspect` sha256 幂等 + `ensure_single`（`manual`/`auto_on_missing`/`auto_repair`）+ `_result` 统一结构 | 已具备，**但未被批量编排统一调度** | 直接复用，纳入 `BatchOrchestrator` 作为一类任务类型（P0-16） | P0 |
| B12 | 连接中断与恢复 | `unreachable` 独立态、断点续跑 | [`backend/core/connection.py:89-476`](../../backend/core/connection.py#L89-L476) + `connection_state.py:17-351` 12 态状态机 + `VALID_TRANSITIONS` + 内存/DB 双层 + TTL 清理 + REINSTALL 2 次重试 | 批次层无 `interrupted` 态、无中断后续跑 | 复用连接状态机语义，批次层新增 `interrupted` 与「仅失败目标续跑」 | P0 |
| B13 | 批量通道与并发幂等 | 独立 batch API + 受控并发 + 幂等锁 | 三条既有「批量」路径均不可承载：MCP `execute_batch` 刻意 400 拒绝、`/api/tasks/batch-distribute` 已被工具分发占用且 `summary` 不落库、`/api/diagnosis/batch-execute` 为单 connection 多命令；`distribute` 为 `:617-618` 串行双层 for 循环，`ensure_single` 幂等锁 `:234-304` 是进程内锁，`:640` 自述「单 worker」 | 无独立批量端点/网关；无并发适配；批量并发下存在幂等锁临界区与 SQLite 写竞争风险 | **新增** `/api/tasks/*` 独立端点 + 新网关；批次语义落 `task_logs` JSON 字段（**零 DDL**）+ 新增应用层聚合服务；并发复用全局信号量 8、不叠加第二套控制；显式处理锁临界区与 WAL 写竞争（[§1.5](k8s-remote-operations-enhancement.md#15-通道选型与兼容边界已收口的硬约束)、RK-11） | P0 |

**能力边界结论**：本项目的边界是「**单机进程内的多目标批量编排与反馈**」，不应越界到分布式调度、跨实例接管或多副本并行；**Q-01 已决策方案 B 零改 Schema**，数据层不新增表/列、双维聚合走应用层服务。缺口全部落在编排/聚合/状态/反馈四类**胶水层**，底层执行、分发、审计、脱敏能力均已具备，因此「复用优先、避免重复实现」成立。

---

## 4. 需求池 P0 / P1 / P2

> **可集成性**口径：`高`＝仅新增/扩展现有模块、零 DDL；`中`＝需新增模块但接口可增量、零 DDL；`可集成（零 DDL）`＝方案 B 已决策可定案。**Q-01 已决策方案 B（[§8.1](k8s-remote-operations-enhancement.md#81-q-01-决策方案-b零改-schema)），全部 P0 均可集成，不再有待门禁项**。

### 4.1 P0 — Must Have（16 条）

| ID | 需求 | 可度量要求 | 可集成性 |
|---|---|---|---|
| **P0-01** | **凭据来源与连接参数统一** | 复用 `make_runner(cluster_name)`（[`backend/app_context.py:164-189`](../../backend/app_context.py#L164-L189)）全链路；明确 kubeconfig 路径/context/timeout/并发度四类参数来源与默认值（并发 `8`、单目标 `60s` + 可配批次总超时）；**经用户授权（Q-06）本迭代 P0 对 `GET /api/clusters` 响应的 `kubeconfig` 字段脱敏/裁剪**（唯一被授权破坏性变更），配套前端集群管理页全链路回归（TC-22/TC-23）；新增输出仅返回脱敏引用标识；kubeconfig 内容/路径、token、password、PEM、命令内嵌密钥绝不外泄（N13、[§1.5](k8s-remote-operations-enhancement.md#15-通道选型与兼容边界已收口的硬约束)、[§5.5](k8s-remote-operations-enhancement.md#55-反馈范围与脱敏边界)） | 高 |
| **P0-02** | **目标筛选完整矩阵** | 支持 node / namespace / pod / label selector / 名称匹配 / 资源类型 6 类维度组合（AND 语义）；复用 `expand_targets`（[`services/tool_distribution_gateway.py:521-600`](../../services/tool_distribution_gateway.py#L521-L600)）并扩展 node 维度；**Q-08 已决策 node 双语义**：筛选条件本次实现（复用 `expand_targets` + `get_pods` 的 node 字段展开为该 node 上的 Pod），执行目标类型仅预留枚举/字段、本次不实现直连执行；请求未实现能力返回 `unsupported`（`retryable=false`）+ 明确提示，**不得静默降级为筛选**（N14、[§5.2](k8s-remote-operations-enhancement.md#52-目标筛选条件完整矩阵)）；提供展开预览（数量 + 去重 + 上限），`-A` 跨 ns 需显式确认 | 高（Q-08 已决策，零 DDL） |
| **P0-03** | **多目标批量任务编排器** | **新增 `/api/tasks/*` 独立端点 + 新网关**（不复用/不放开三条既有批量路径，[§1.5](k8s-remote-operations-enhancement.md#15-通道选型与兼容边界已收口的硬约束)）；新增进程内 `BatchOrchestrator`：批次 → 目标 → 子任务三级模型；**批次语义落 `task_logs.target_json`/`result_json`/`params_json`，零 DDL（方案 B）**，双维聚合走新增应用层服务，**C4 响应体不改**；并发确定值 **8** 且**复用** `KubectlExecutor` 全局 `BoundedSemaphore=8`（[`backend/core/kubectl.py:13-14`](../../backend/core/kubectl.py#L13-L14)），**不叠加第二套并发控制**；须显式处理进程内幂等锁临界区与 SQLite 写竞争；遵守 B-1~B-3 代价硬约束；不引入队列/多 Worker/分布式锁 | 可集成（零 DDL，方案 B 已决策） |
| **P0-04** | **统一任务状态机（7 态）** | `pending/running/success/partial_success/failed/timeout/cancelled/interrupted`；给出合法迁移图与批次终态推导规则；用适配层与现有 4 套枚举双向映射，**不修改既有枚举定义**（[§5.3](k8s-remote-operations-enhancement.md#53-任务状态机7-态)） | 中 |
| **P0-05** | **结果字段标准化（11 类）** | 目标标识 / 任务标识 / 命令 / 时间 / 状态 / stdout+stderr / 失败原因(分类码) / 耗时 / 重试+进度 / 操作上下文 / exit_code+工件引用 全部齐备；**零 DDL，新增语义落 `task_logs` JSON 字段并以 JSON 契约测试固化**（[§5.4](k8s-remote-operations-enhancement.md#54-结果字段完整表)、B-2） | 可集成（零 DDL，JSON 字段承载） |
| **P0-06** | **部分成功 / 部分失败判定** | 批次终态由子任务终态聚合：全成功→`success`，有成功且有失败/超时→`partial_success`，全失败→`failed`；**C4 响应体不得改动**，其 `summary{success,failed,skipped}` 为响应内实时计数、不落库；新批次终态只在新增端点/新载体中表达（[§1.5](k8s-remote-operations-enhancement.md#15-通道选型与兼容边界已收口的硬约束)） | 高 |
| **P0-07** | **异常结构化分类码** | 复用 `map_kubectl_error`（[`backend/cli/error_mapper.py:6-74`](../../backend/cli/error_mapper.py#L6-L74)）与 `ErrorCode`（[`backend/exceptions.py:21-320`](../../backend/exceptions.py#L21-L320)）建立统一分类码：`target_not_found` / `forbidden` / `connection_lost` / `timeout` / `credential_invalid` / `cancelled` / `unknown`；每条失败结果必带分类码 + `retryable` 标记 + 脱敏消息 | 高 |
| **P0-08** | **三层进度反馈** | 单目标 / 批次 / 全局三层均可查 `done/total/percent/current_target/retry_count`；沿用 `execution-progress.js` 2 秒轮询、150 次上限；终态后进度不再变化；**不启用 WebSocket**（N7） | 高 |
| **P0-09** | **按目标 + 按任务双维聚合** | 两个维度分别给出成功数/失败数/超时数/输出引用/耗时；口径统一（终态为准、running 单列、重试子 run 不重复计目标数）；**新增应用层聚合服务（零 DDL）**，按 `run_id`/时间窗限流、重算幂等；支持 `limit/offset` 分页（沿用 C5 结构）与脱敏导出（[§5.6](k8s-remote-operations-enhancement.md#56-双维聚合定义)、B-1/B-3） | 可集成（零 DDL，新增应用层聚合服务） |
| **P0-10** | **反馈范围与脱敏边界** | 定义单目标/批次/全局三层反馈内容；**绝不外泄清单必须含 kubeconfig 内容/路径、token、password、PEM 私钥、命令内嵌密钥**（另含 api_key、输出中 IP、`connection_id`）；**经用户授权（Q-06）调整 C1 响应体**，本迭代 P0 对 `kubeconfig` 字段脱敏/裁剪，配套前端集群管理页全链路回归（TC-22/TC-23），C2–C9 零破坏；入口（含 C1）/落库/审计/导出/Evidence 五处强制 `mask_sensitive_output`（[`services/safety_service.py:65-113`](../../services/safety_service.py#L65-L113)），修复 `run_log_store` 落库前不脱敏问题（[§5.5](k8s-remote-operations-enhancement.md#55-反馈范围与脱敏边界)） | 高 |
| **P0-11** | **可追溯反馈链路** | 每条结果可回溯 `run_id`（=`task_logs.id`，C7）+ 目标快照 + `connection_snapshot_json` + `capability_snapshot_json` + actor + 审计记录 + `log_ref`；复用 `audit_service.py:8-466`；模型文本仍只能是 inference | 高 |
| **P0-12** | **重试幂等与取消传播** | 幂等键保证同一批次/目标重复提交最多一个真实 run；「仅失败目标重试」创建新子 run 且**不改变原 run 终态**；取消传播到全部 running 子任务且不产生孤儿 run；`retry_count` 可查（沿用基线「禁止无条件重复真实动作」约束） | 中 |
| **P0-13** | **8 条既有契约零破坏 + C1 经授权显式变更** | [§1.4](k8s-remote-operations-enhancement.md#14-既有对外契约回归基线8-条零破坏-c1-经授权显式变更) 的 **C2–C9 八条**逐条自动化回归 100% 通过（零破坏）；**C1 经用户授权（Q-06）对 `kubeconfig` 字段脱敏/裁剪**，按 TC-22/TC-23 验证响应不再含明文且前端集群管理页全链路回归通过；新增端点与新增字段只做加法；`GET /api/health` 结构与状态码不变 | 高 |
| **P0-14** | **单机单实例约束** | 不新增进程/端口/中间件/外部依赖；`replicas=1` + `Recreate` 不变；SQLite 单文件 WAL（`busy_timeout=5000`、无连接池）下须处理分发记录表写竞争与进程内幂等锁临界区（N12）；批量并发仅复用现有全局信号量；**新增启动检查不得破坏 `/api/health` ready 语义**（探针依赖，C9）；进程重启后批次状态可从 DB 恢复 | 高 |
| **P0-15** | **复用优先、避免重复实现** | 不新建第二套 kubectl 封装、第二套执行引擎、第二套错误码体系；[`backend/pod_monitor.py:32-215`](../../backend/pod_monitor.py#L32-L215)、[`services/workflow_engine.py:218-242`](../../services/workflow_engine.py#L218-L242)（4 个方法均为 `[Simulated output]` TODO）、[`services/skill_workflow.py:18`](../../services/skill_workflow.py#L18)（重名重复引擎且不写 `task_logs`）**均不得作为本增量执行链**；[`api/cleanup.py:19`](../../api/cleanup.py#L19) 的 `cleanup_bp` 静态判定未挂载（死代码）**不得列为可复用组件**；三条既有批量路径不得复用/放开（[§1.5](k8s-remote-operations-enhancement.md#15-通道选型与兼容边界已收口的硬约束)、[§9.2.1](k8s-remote-operations-enhancement.md#921-明确排除的既有实现不得复用)）；真实动作仍唯一经 C7 链路 | 高 |
| **P0-16** | **工具分发纳入批量编排** | 复用 `distribute`/`inspect` sha256 幂等/`ensure_single`（`manual`/`auto_on_missing`/`auto_repair`）（[`services/tool_distribution_gateway.py:173-378,602-631`](../../services/tool_distribution_gateway.py#L173-L378)）作为批次的一类任务类型；结果沿用 `tool_package_distributions`（[`models/schema.py:502-522`](../../models/schema.py#L502-L522)）完整结构 | 高 |

### 4.2 P1 — Should Have（6 条）

| ID | 需求 | 可度量要求 |
|---|---|---|
| P1-01 | 批次模板化 | 保存/复用上次的筛选条件与命令组合；重放前必须重新展开预览并确认 |
| P1-02 | 批次级断点续跑 | 进程重启后从 DB 恢复批次状态，仅继续未终态目标，不重跑已成功目标 |
| P1-03 | 脱敏结果导出 | CSV/JSON 导出（单目标/批次/全局三层），导出前二次脱敏并写审计记录 |
| P1-04 | 批次看板增强 | 复用 `renderBatchSummary`/`batch-result-badge`（[`static/js/components/toolbox.js:1823-2261`](../../static/js/components/toolbox.js#L1823-L2261)），增加双维切换、失败分类码筛选、部分成功标识 |
| P1-05 | 多目标选择器多选化 | [`static/js/components/multi-conn-selector.js:15-210`](../../static/js/components/multi-conn-selector.js#L15-L210) 由单选扩展为多选，复用 `connections.js:298-324` 与 `sampling-history.js:259-270,360-405` 的全选/indeterminate 模式 |
| P1-06 | 失败原因前端映射 | 复用 [`static/js/components/error-notification.js:10-345`](../../static/js/components/error-notification.js#L10-L345) 的 `showApiError`/`showPodError`/`showArthasError`，增加分类码 → 中文提示 + 建议动作 |

### 4.3 P2 — Nice to Have / 后续阶段（5 条）

- **P2-01** WebSocket 推送恢复（**不在本迭代范围**；Q-04 已决策维持 2 秒轮询，N7）。
- **P2-02** 多集群批量批次（跨 cluster 目标集合，需评估凭据与权限模型）。
- **P2-03** 并发度自适应与指数退避策略调优（当前固定信号量 8）。
- **P2-04** 历史批次对比与成功率/耗时趋势看板。
- **P2-05** 目标分组收藏、常用标签选择器快捷入口。

### 4.4 P0 对原始需求覆盖对照表（自检）

| # | 用户点名要素 | 覆盖 P0 |
|---|---|---|
| 1 | 连接集群节点及不同命名空间下 pod 等目标资源 | P0-01 / P0-02 |
| 2 | 凭据来源与连接参数 | P0-01 |
| 3 | 目标筛选：节点 / 命名空间 / pod / 标签 / 名称 / 资源类型 | P0-02 |
| 4 | 远程命令执行 | P0-03 / P0-15（复用 `KubectlExecutor`、`TaskExecutionGateway`） |
| 5 | 工具分发 | P0-16 |
| 6 | 多目标批量任务编排 | P0-03 |
| 7 | 结果按目标与任务双维聚合成功/失败/输出 | P0-09 |
| 8 | 任务状态 7 态 | P0-04 |
| 9 | 结果字段 11 类 | P0-05 |
| 10 | 反馈范围（单目标/批次/全局）+ 脱敏边界 | P0-10 |
| 11 | 异常处理：部分失败 / 连接中断 / 权限不足 / 超时 / 进度 / 可追溯 | P0-06 / P0-07 / P0-08 / P0-11 / P0-12 |
| 12 | 复用已有能力、避免重复实现 | P0-15 / P0-16 |
| 13 | 接口与数据结构兼容、不改架构、单机约束 | P0-13 / P0-14 |
| 14 | 可直接集成（可集成性标注） | [§4.1](k8s-remote-operations-enhancement.md#41-p0-must-have16-条) 逐条标注 + [§9.1](k8s-remote-operations-enhancement.md#91-变更范围逐项标注可集成性) 变更范围 |

---

## 5. 规格定义

### 5.1 凭据来源与连接参数

| 参数 | 来源 | 默认值 | 脱敏要求 | 复用点 |
|---|---|---|---|---|
| `cluster_name` / `cluster_id` | `GET /api/clusters`（C1，经授权脱敏变更后）及请求参数 | 必填 | 可明文（非敏感） | [`api/clusters.py:72-95`](../../api/clusters.py#L72-L95) |
| `kubeconfig` 路径 | `clusters.kubeconfig`（C1）→ 由 `make_runner` 解析 | 平台配置 | **路径与内容均「绝不外泄」**；**Q-06 已授权调整 C1 响应体**，本迭代 P0 对该字段脱敏/裁剪，响应不再含明文内容或路径；须配套前端集群管理页全链路回归（TC-22/TC-23）；新增端点只输出脱敏引用标识 | [`backend/app_context.py:164-189`](../../backend/app_context.py#L164-L189) |
| `context` | `clusters.context`（C1） | 当前 context | 可明文 | 同上 |
| `namespace` / `node` / `pod` / `container` | 请求参数 + 目标展开结果 | 依筛选条件 | 可明文 | `expand_targets`、`POST /api/pod/exec`（C3） |
| `timeout_seconds` | `task_definitions.timeout_seconds=60`（[`models/schema.py:381-404`](../../models/schema.py#L381-L404)）；命令级分类超时表（[`backend/core/arthas_executor.py:170-211`](../../backend/core/arthas_executor.py#L170-L211)） | **确定值 60s** / 按命令分类 | 可明文 | Q-03 已决策：沿用 60s + 命令分类表 |
| `concurrency` | 新增批次参数 | **确定值 8**，复用全局 `BoundedSemaphore=8`（不叠加第二套并发控制、不设独立配额） | 可明文 | [`backend/core/kubectl.py:13-14,17-272`](../../backend/core/kubectl.py#L13-L14)；Q-02 已决策 |
| `batch_total_timeout_seconds` | 新增批次参数 | **可配**（须 ≥ 单目标 `60s`；默认值由架构设计确定） | 可明文 | Q-03 已决策；批次级 `timeout` 迁移由该值触发 |
| 权限校验 | `make_runner` → kubeconfig/context → 权限校验 → executor | 强制 | 失败仅返回分类码 | [`backend/app_context.py:164-189`](../../backend/app_context.py#L164-L189)、`authorization_service.py:14-149` |
| 凭据有效性 | kubectl 返回 `unable to connect` / 认证失败 | — | 错误详情脱敏 | [`backend/cli/error_mapper.py:6-74`](../../backend/cli/error_mapper.py#L6-L74) |
| `cwd` / `command` | `POST /api/pod/exec`（C3） | 依请求 | **命令中密钥必须脱敏后才落库/回显**；危险命令正则拦截保留 | [`server.py:2373-2424`](../../server.py#L2373-L2424) |

> **脱敏总原则**：凭据只在服务端用于建立连接，任何 API 响应（含 C1 变更后）、日志、审计详情、导出文件、Evidence 中均不出现明文凭据（详见 [§5.5](k8s-remote-operations-enhancement.md#55-反馈范围与脱敏边界)）。
> **加固方式（Q-06 已授权）**：用户显式授权调整 `GET /api/clusters` 响应体，本迭代 P0 对 `kubeconfig` 字段脱敏/裁剪（**唯一被授权的破坏性变更**），须配套前端集群管理页全链路回归（TC-22/TC-23）；C2–C9 零破坏；兼容风险登记为 RK-04。

### 5.2 目标筛选条件完整矩阵

> 组合语义：维度间 **AND**，同维度内多值 **OR**；展开后按 `(cluster, node, namespace, pod, container)` 去重；命中数量超过上限或 `-A` 全集群展开必须显式确认。

| 维度 | 取值 / 语法 | 来源 / API | 复用或扩展 | 校验 / 权限 |
|---|---|---|---|---|
| `cluster` | 已配置集群 id | `GET /api/clusters`（C1） | 复用 | `can_access_cluster`（`authorization_service.py:14-149`） |
| `node` | 节点名 / 名称匹配 / 标签 | `cluster_info` 能力、`KubectlExecutor.get_pods` 的 node 字段（[`backend/core/kubectl.py:17-272`](../../backend/core/kubectl.py#L17-L272)） | **Q-08 已决策双语义**：筛选条件本次实现（扩展 `expand_targets` + 按 node 字段展开为该 node 上的 Pod）；执行目标类型 `resource_type='node'` **仅预留枚举/字段、本次不实现直连执行** | 需 `can_access_cluster`；未实现能力返回 `unsupported`，不得静默降级为筛选（[§5.2](k8s-remote-operations-enhancement.md#52-目标筛选条件完整矩阵) 下表、N14） |
| `namespace` | 单个 / 多个 / `*` 全命名空间 | `GET /api/clusters/<id>/namespaces`（C1） | 复用 | `can_access_namespace`（支持 `*`）、`filter_namespaces` |
| `pod` | 名称列表 | `GET /api/clusters/<id>/pods?namespace=`（C1）、`expand_targets(target_type='pods')` | 复用 | 名称合法性校验；**Q-05 已决策维持集群 + namespace 两级，不扩展 Pod/标签/操作级鉴权** |
| `label selector` | `-l k=v` / 表达式 | `expand_targets` 的 `-l`（[`services/tool_distribution_gateway.py:521-600`](../../services/tool_distribution_gateway.py#L521-L600)） | 复用；`selector` 模式支持 `-A` 跨 ns | 展开预览 + 数量上限 + 显式确认 |
| 名称匹配 | 精确 / 前缀 / 白名单正则 | 新增匹配器，作用于 `get_pods`/`get_namespaces` 结果 | **新增（轻量）** | 禁止任意正则回溯；匹配结果需预览 |
| 资源类型 | `pod` / `node`；`deployment`/`statefulset`/`daemonset` 作为筛选来源并最终展开为 pod | `KubectlExecutor.get_pods`（[`backend/core/kubectl.py:17-272`](../../backend/core/kubectl.py#L17-L272)） | **扩展**：类型枚举 + 展开为可执行目标；node 执行目标类型仅预留枚举/字段 | 展开后仍以 pod/container 为执行单元；**Q-08 已决策双语义**，未实现的 node 直连执行返回 `unsupported` |
| `container` | 容器名 | `POST /api/pod/exec` 的 `container`（C3） | 复用 | 多容器 Pod 必须显式指定或取默认并回显 |

**展开结果契约（新增端点，做加法）**：`{targets:[{target_key, cluster, node, namespace, pod, container, labels, resource_type}], total, deduplicated, truncated, requires_confirm}`。该端点**不改动** C2–C9 任何既有响应；C1 经用户授权单独变更（Q-06）。

**node 双语义与未实现能力反馈（Q-08 已决策）**

| 语义 | 本迭代状态 | 实现 / 反馈 |
|---|---|---|
| 筛选条件 `node` | **本次实现** | 复用 `expand_targets`（[`services/tool_distribution_gateway.py:521-600`](../../services/tool_distribution_gateway.py#L521-L600)）与 `KubectlExecutor.get_pods`（[`backend/core/kubectl.py:17-272`](../../backend/core/kubectl.py#L17-L272)）的 node 字段，把 node 展开为「该 node 上的 Pod」，最终仍以 pod/container 为执行单元；展开预览标注每个目标所属 node |
| 执行目标类型 `resource_type='node'` | **仅预留枚举/字段，本次不实现直连执行** | 请求该能力必须返回 `failure_code=unsupported`、`retryable=false`、脱敏提示「本迭代不支持 node 直连执行，请改用 node 作为筛选条件」；**不得静默降级为筛选**、不得伪造成功或模拟输出（N14、P0-15） |

> 本迭代不引入 SSH / 特权 DaemonSet / 主机网络 node 执行通道（N14）；`unsupported` 需纳入统一失败分类码表（P0-07）与前端错误映射（P1-06）。

### 5.3 任务状态机（7 态）

```mermaid
stateDiagram-v2
    [*] --> pending : 批次 / 子任务创建
    pending --> running : 调度开始
    pending --> cancelled : 用户取消（尚未执行）
    running --> running : 进度更新 / 进程内重试（retry_count+1）
    running --> success : 全部目标成功（批次）或单目标成功
    running --> partial_success : 批次存在成功且存在失败或超时（批次专有）
    running --> failed : 全部目标失败
    running --> timeout : 批次或单目标超时且无成功
    running --> cancelled : 用户取消并传播到全部 running 子任务
    running --> interrupted : 连接中断 / 进程重启且不可自动恢复
    success --> [*]
    partial_success --> [*]
    failed --> [*]
    timeout --> [*]
    cancelled --> [*]
    interrupted --> [*]
    note right of running
      显式「仅失败目标重试」= 新建子 run（幂等键），
      原 run 保持终态不变；批次通过 parent_run_id 关联，
      不重复执行已成功的真实动作。
    end note
```

**合法迁移补充规则**

1. `partial_success` / `interrupted` 为**批次专有态**；单目标子任务终态只取 `success/failed/timeout/cancelled`。
2. 终态不可原位回退；「重试 / 断点续跑」一律新建子 run，原终态保留，满足幂等与 C7「真实动作唯一 run」。
3. `pending → cancelled` 与 `running → cancelled` 均不产生新的真实 run；取消需传播，不留孤儿 run。
4. 批次终态推导优先级：`cancelled` / `interrupted` > `partial_success`（含任一成功）> `timeout`（无成功且含超时）> `failed`（全失败）> `success`（全成功）；存在 `running` 子任务时批次保持 `running`。
5. **运行期确定参数（Q-02/03/04 已决策）**：并发 `8`（复用 `KubectlExecutor` 全局 `BoundedSemaphore=8`，无独立配额）；单目标超时 `60s`（沿用 `task_definitions.timeout_seconds` 与命令分类超时表）+ **可配批次总超时**；进度反馈维持 **2 秒轮询**、150 次上限、不启用 WebSocket。批次级 `timeout` 迁移由批次总超时触发，单目标 `timeout` 由单目标超时触发。

**与现有 4 套枚举的兼容映射策略（不改既有定义）**

| 目标 7 态 | `ExecutionStatus`（`arthas_executor.py:234-601`） | `task_logs.status`（[`models/schema.py:406-432`](../../models/schema.py#L406-L432)） | `connection_state` 12 态（`connection_state.py:17-351`） | 前端步骤态（`diagnosis-progress.js:17-79` / `execution-progress.js:17-280`） | 错误码（`exceptions.py:21-320` / `error_mapper.py:6-74`） |
|---|---|---|---|---|---|
| `pending` | `pending`（`require_confirm` 保持原义，不入本状态机） | `pending` | 未连接 / 初始态 | `○` | — |
| `running` | `running` | `running` | `CONNECTING` / `CONNECTED` | `⟳` | — |
| `success` | `succeeded` | `succeeded`（沿用既有取值） | `CONNECTED` | `✓` | — |
| `partial_success` | **无对应** | **无对应** | — | `⚠`（新增） | — |
| `failed` | `failed` | `failed` | `FAILED` | `✗` | 4xxx/5xxx + E1xxx |
| `timeout` | `timeout` | `timeout` | `TIMEOUT` | `✗` | E2xxx（retryable） |
| `cancelled` | `cancelled` | `cancelled` | — | `✗` | — |
| `interrupted` | **无对应** | **无对应** | `DISCONNECTED` / `REINSTALL` 语义 | `⚠`（新增） | E0xxx `unable to connect` |

**兼容策略三条**：① 对既有 API（C4/C5）**不引入新枚举值**，`summary` 三键与 `runs[].status` 取值保持原样；② 新增批次端点使用 7 态，在**适配层**双向映射后写入既有表（批次专有态只在批次上下文/`target_json`/`result_json` 中表达）；③ 不修改 `ArthasCommandExecutor`、`connection_state`、前端组件的枚举定义，避免破坏既有模块。

### 5.4 结果字段完整表

| # | 字段 | 类型 / 语义 | 复用现有 | 新增 / 扩展 | 脱敏 | 必填 |
|---|---|---|---|---|---|---|
| 1 | **目标标识** `target_key` + 目标快照 | `(cluster,node,namespace,pod,container,labels,resource_type)` | `task_logs.target_json`（[`models/schema.py:406-432`](../../models/schema.py#L406-L432)）、`tool_package_distributions`（`:502-522`） | 结构化 `target_key`、node/labels/resource_type 字段 | 标签值可含敏感信息需扫描 | ✅ |
| 2 | **任务标识** `run_id` / `batch_id` / `parent_run_id` / `task_definition_id` | `run_id == task_logs.id`（C7） | `run_id`、`task_logs.id` | `batch_id` / `parent_run_id` 写入 `target_json` / `result_json`（**零 DDL，方案 B**） | 不外泄 `connection_id` | ✅ |
| 3 | **命令** `command` / `cwd` / `container` / `execution_source` | 实际下发命令与执行来源 | `task_logs.params_json`、`step_logs`（`:434-455`）；5 类 `execution_source`（`task_execution_gateway.py:15-207`） | 命令哈希用于按任务聚合 | **命令中密钥必须脱敏后落库/回显** | ✅ |
| 4 | **时间** `created_at` / `started_at` / `finished_at` | 创建/开始/结束时间 | `task_logs` 既有时间列（`:406-432`） | 补充时间语义写入 `result_json`（**零 DDL，方案 B**） | — | ✅ |
| 5 | **状态** `status` | 7 态（[§5.3](k8s-remote-operations-enhancement.md#53-任务状态机7-态)） | `task_logs.status` | 批次专有态映射 | — | ✅ |
| 6 | **输出 / 错误输出** `stdout` / `stderr` | 脱敏输出 + 工件/日志引用 | `build_result_payload`（[`services/run_log_store.py:13-235`](../../services/run_log_store.py#L13-L235)）：`summary{stdout,stderr,truncated,message}`、`exit_code`、`artifact_refs`、`log_ref`、16KB 限额、2000B preview | 落库前脱敏（当前缺失） | ✅ 强制 | ✅ |
| 7 | **失败原因** `failure_code` + `failure_message` + `retryable` | 统一分类码（P0-07） | `task_logs.error_message`（`:406-432`）、`ErrorCode`（`exceptions.py:21-320`）、`map_kubectl_error`（`error_mapper.py:6-74`） | `failure_code` / `retryable` 结构化 | 消息脱敏 | 失败时 ✅ |
| 8 | **耗时** `duration_ms` | 单目标/批次耗时、p50/p95 聚合 | `task_logs.duration_ms`、`arthas_command_logs.duration_ms`（[`models/schema.py:77-95`](../../models/schema.py#L77-L95)） | 批次级汇总 | — | ✅ |
| 9 | **重试 / 进度** `retry_count` / `progress{done,total,percent,current_target}` | 重试次数与批次进度 | 无（**所有任务表均无 `retry_count`**） | **新增**：写入 `result_json`（**零 DDL，方案 B**） | — | 批次 ✅ |
| 10 | **操作上下文** `actor` / `connection_snapshot_json` / `capability_snapshot_json` / `audit_ref` / `risk_level` | 操作人、连接/能力快照、审计引用 | `task_logs.connection_snapshot_json` / `capability_snapshot_json`（`:406-432`）、`audit_service.py:8-466`、`arthas_command_logs.risk_level`/`masked_output`（`:77-95`） | 批次级审计关联 | 快照中的凭据字段绝不外泄 | ✅ |
| 11 | 附加：`exit_code` / `artifact_refs` / `log_ref` / `truncated` | 退出码、工件与完整日志引用 | `build_result_payload`（`run_log_store.py:13-235`） | — | 完整日志仅经鉴权引用，不内联 | ✅ |

> **原则（Q-01 已决策方案 B）**：尽量复用 `task_logs` / `build_result_payload` / `tool_package_distributions` 的既有字段；确需新增的字段集中在 `retry_count`、进度、批次标识、失败分类码四类，**全部落 `task_logs.target_json` / `result_json` / `params_json`，零 DDL**；因无专用索引须按 `run_id`/时间窗限流查询（B-1）、用 JSON 契约测试固化键名/类型/必填/版本标识（B-2）、聚合结果重算须幂等（B-3）。

### 5.5 反馈范围与脱敏边界

**三层反馈范围**

| 层级 | 范围 | 内容 | 脱敏 | 复用前端 / 契约 |
|---|---|---|---|---|
| **单目标** | 一个 `target_key` 的一次执行 | 目标标识、状态、耗时、脱敏 stdout/stderr preview、`failure_code`+建议动作、`retry_count`、`run_id`/`log_ref` | 强制 | `batch-result-badge`、`error-notification.js:10-345` 的 `showPodError` |
| **批次** | 一个 `batch_id` | 批次终态（含 `partial_success`）、进度 `done/total/percent`、按目标明细、`summary{success,failed,skipped}`（C4 不变）、按任务小计、失败分类分布 | 强制 | `_renderBatchResult` / `renderBatchSummary`（`toolbox.js:1823-2261`）、`execution-progress.js:17-280` |
| **全局汇总** | 跨批次 | 按目标 / 按任务双维聚合、成功率、耗时分布、失败分类 TOP、导出文件 | 强制 + **导出二次脱敏** | `GET /api/tasks/overview`（C5）扩展（只做加法） |

**敏感信息脱敏规则表**

| 敏感项 | 出现位置 | 规则 | 级别 |
|---|---|---|---|
| kubeconfig **内容** | `GET /api/clusters`（[`api/clusters.py:72-95`](../../api/clusters.py#L72-L95)）当前明文返回 | **Q-06 用户已授权调整响应体**（覆盖原 H-05）：本迭代 P0 对该字段**脱敏/裁剪**，响应不再含 kubeconfig 明文内容或路径；`id`/`name`/`context` 等其余字段保持不变；须配套前端集群管理页全链路回归（`app-ui.js:6819,6892,6906,7030`，TC-22/TC-23）；新增端点同样只输出脱敏引用标识 | **绝不外泄** |
| kubeconfig **路径** | 配置、连接快照、日志、新增端点 | 路径本身**绝不外泄**（含宿主绝对路径、用户名、密钥文件名）；新增端点只输出白名单别名引用 | **绝不外泄** |
| `token` / `password` / `api_key` / `Bearer` | 命令、输出、审计详情 | `***MASKED***`（复用 `mask_sensitive_output`，`safety_service.py:65-113`） | **绝不外泄** |
| PEM / 私钥块（`-----BEGIN ... PRIVATE KEY-----`） | 输出、日志 | 整块替换 | **绝不外泄** |
| **命令中密钥**（`--token=`、`--password=`、`-Dsecret` 等） | `command` 字段、审计、结果 | 提交前拦截 + **落库前**脱敏 | **绝不外泄** |
| 输出中 **IPv4** | stdout/stderr | `mask_sensitive_output` 已有规则，按配置保留网段/占位 | 可配置脱敏 |
| `connection_id`（`{cluster}/{ns}/{pod}@u<id>`） | 公共响应、Evidence、报告 | 基线 P0-11 要求不外泄 | **绝不外泄** |
| MCP token / 模型 API key / 稳定 scope 内部标识 | 公共响应、Evidence、日志 | 基线约束 | **绝不外泄** |
| stdout/stderr **原始全文** | 结果 | 公共 API 仅给 2000B 脱敏 preview + 16KB 限额（复用 `run_log_store.py:13-235`）；完整输出仅经鉴权以 `log_ref`/`artifact_refs` 引用，不内联 | 引用化 |
| 原始 provider / kubectl 错误详情 | 异常响应 | 仅返回统一 `failure_code` + 脱敏消息，不透传原始错误文本 | 结构化 |

**「绝不外泄」清单（所有输出（含 C1 变更后响应）自动化扫描命中率必须为 0）**：**kubeconfig 内容**、**kubeconfig 路径**、**token**、**password**、**api_key**、**PEM 私钥**、**命令内嵌密钥**（`--token=`、`--password=`、`-Dsecret` 等）、`connection_id`、MCP token、模型 key、未脱敏原始 stdout/stderr 全文。

**加固边界（Q-06 用户授权，覆盖原 H-05）**：用户已显式授权调整 `GET /api/clusters`（[`api/clusters.py:72-95`](../../api/clusters.py#L72-L95)）响应体，本迭代 **P0 对 `kubeconfig` 字段脱敏/裁剪**，这是本次**唯一被授权的破坏性变更**；须配套前端集群管理页全链路回归（TC-22/TC-23）并把兼容风险登记为 RK-04。其余既有响应（C2–C9）仍零破坏；三层反馈（单目标/批次/全局）均只消费脱敏字段；「绝不外泄」清单不变。

**执行点**：入口（**含 C1 经授权脱敏变更** + 新增端点）→ 落库（`run_log_store` 当前缺脱敏，P0-10 必须补）→ 审计详情 → 导出（二次脱敏）→ Evidence/报告，五处统一调用 `mask_sensitive_output`。

### 5.6 双维聚合定义

| 维度 | 分组键 | 聚合指标 | 口径 |
|---|---|---|---|
| **按目标** | `target_key`（cluster/node/namespace/pod/container） | `success_count` / `failed_count` / `timeout_count` / `cancelled_count` / `last_status` / `total_duration_ms` / 耗时 avg·p50·p95 / 输出引用集合（`log_ref` 列表，**不内联全文**）/ 最近 N 次记录 | 以**终态**为准；`running` 单列 `in_progress_count` 不计入成功/失败；重试子 run 计入 `retry_count`，**不重复计入目标数**；脱敏字段只参与分类计数，不参与内容聚合 |
| **按任务** | `command_hash` + `execution_source` + `task_definition_id` + `batch_id` | 目标数、成功/失败/超时数、成功率、`partial_success` 批次数、耗时 p50/p95、失败分类码分布、输出引用集合 | 同批同命令合并统计；跨批次按 `command_hash` 归并；`skipped` 单列（对齐 C4 的 `summary.skipped`） |

**分页 / 导出**：沿用 `GET /api/tasks/runs` 的 `{runs,total,limit,offset}` 结构（C5）；默认 `limit=50`、上限可配；导出为脱敏 CSV/JSON（P1-03），导出动作写审计并按「绝不外泄」清单二次扫描。**Q-01 已决策方案 B：双维聚合走新增应用层服务、零 DDL**（不做新表 SQL `GROUP BY`）；因无专用索引须按 `run_id`/时间窗限流查询并限制扫描行数（B-1），字段语义以 JSON 契约测试固化（B-2），聚合结果重算须定义幂等口径——同批次重复重算结果一致且不新增 run（B-3）。**运行期确定参数（Q-02/03/04 已决策）**：并发 `8`、单目标超时 `60s` + 可配批次总超时、进度反馈 `2` 秒轮询、不启用 WebSocket。

---

## 6. 覆盖场景清单（12 个）

> 每个场景给出期望行为与验收判据，供 [§7](k8s-remote-operations-enhancement.md#7-验收标准与验证用例清单) 验证用例直接引用。

| # | 场景 | 触发条件 | 期望行为 | 验收判据（可量化） | 关联 P0 |
|---|---|---|---|---|---|
| S1 | **多目标批量** | 展开 N 个目标（建议 N≥20）下发同一命令/工具分发 | 一次批次创建 N 个子任务；并发 ≤8；去重后目标数=展开预览数；每个目标产生唯一 `run_id` 且可关联 `batch_id` | N 个子 run 全部可查；并发峰值 ≤8；无重复目标执行；C4 `summary` 三键仍可用 | P0-02/03/16 |
| S2 | **部分失败** | 批次中部分目标成功、部分失败/超时 | 批次终态 `partial_success`；成功目标结果保留；按目标/按任务聚合计数一致；仅失败目标可重试 | 终态=`partial_success`；双维聚合 `success+failed+timeout+skipped == total`；重试不新建已成功目标的 run | P0-06/09/12 |
| S3 | **连接中断** | kubectl 返回 `unable to connect` / 连接态 `DISCONNECTED` | 该目标 `interrupted`（批次层）或 `failed(failure_code=connection_lost)`；其余目标继续执行；已成功结果不丢；不自动无限重连 | 已成功目标数不减少；`retryable` 标记正确；无死循环重试；进程重启后状态可从 DB 恢复 | P0-07/12/14 |
| S4 | **权限不足 Forbidden** | RBAC 拒绝（Forbidden） | `failure_code=forbidden`、`retryable=false`；错误详情脱敏；不重试；其余目标继续；提示补充权限 | 无 Forbidden 原始错误文本外泄；该目标不被重试；批次不被整体判失败 | P0-07/10 |
| S5 | **超时** | 单目标超过 `timeout_seconds` / 命令分类超时 | 该目标 `timeout`；不阻塞其余目标；批次总时长 ≤ 单目标超时 + 合理余量；超时不伪装为成功 | 超时目标 `duration_ms` 与配置一致；其余目标仍在超时窗口内完成；`failure_code=timeout` | P0-01/07 |
| S6 | **进度反馈** | 批次执行中轮询 | `done/total` 单调递增、`percent` 与之吻合、`current_target` 可读；终态后不再变化；2 秒轮询 / 150 次上限沿用 | 采样序列单调不减；终态后连续 3 次轮询值一致；无 WebSocket 依赖 | P0-08 |
| S7 | **可追溯反馈** | 查询任一结果 | 可回溯 `run_id` + 目标快照 + 连接快照 + 能力快照 + actor + 命令 + 审计记录 + `log_ref`；模型文本仅为 inference | 每条结果 8 类上下文齐备；`task_logs.id == run_id`；审计记录可按 `batch_id` 检索 | P0-11 |
| S8 | **取消 / 中断** | 用户取消运行中批次 | `cancelled` 传播到全部 `running` 子任务；已成功结果保留；不产生孤儿 run；重复取消幂等 | 取消后无新增 run；`running` 子任务数归零；重复取消返回同一终态 | P0-12 |
| S9 | **重试幂等** | 同一幂等键重复提交 / 仅失败目标重试 | 重复提交最多 1 个真实 run；重试**新建子 run**、原 run 终态不变；`retry_count` 可查 | 同幂等键的 run 数 == 1；原 run 状态不变；`retry_count` 与实际重试次数一致 | P0-12 |
| S10 | **目标不存在** | Pod/ns/node 在展开后、执行前被删除 | `failure_code=target_not_found`、`retryable=false`；不重试不存在的目标；其余目标继续；结果明确标注失效目标快照 | 无 `kubectl` 原始错误外泄；该目标 1 条终态结果；批次聚合计入失败 | P0-02/07 |
| S11 | **凭据失效** | kubeconfig 过期 / context 不存在 / 认证失败 | `failure_code=credential_invalid`；整批次快速失败（不逐目标耗尽凭据）；不泄漏凭据内容；提示管理员更新配置 | 失败响应中「绝不外泄」清单命中率 0；无逐目标重试风暴；`/api/health` 仍按 C9 语义返回 | P0-01/07/10/13 |
| S12 | **响应体变更后的前端兼容** | C1 经用户授权对 `kubeconfig` 字段脱敏/裁剪后 | 前端 `loadClusters` 正常渲染集群列表；集群新增 / 编辑 / 测试连接（`app-ui.js:6819,6892,6906,7030`）全链路可用；页面不再渲染 kubeconfig 明文/路径；C1 响应「绝不外泄」清单命中率 0 | TC-22（响应脱敏）+ TC-23（前端全链路）均通过；C2–C9 回归无破坏；无 JS 报错、无集群选择失效 | P0-01/10/13 |

---

## 7. 验收标准与验证用例清单

### 7.1 总体验收标准（可测试、可量化）

| # | 标准 | 通过阈值 |
|---|---|---|
| A1 | 契约回归 | [§1.4](k8s-remote-operations-enhancement.md#14-既有对外契约回归基线8-条零破坏-c1-经授权显式变更) 的 **C2–C9 八条零破坏**逐条自动化回归 **100% 通过**；**C1 经用户授权（Q-06）显式变更**，按 TC-22/TC-23 验证；三条既有批量路径未被复用/放开；既有单目标端点（`/api/arthas/exec:1114`、`/api/toolbox/capabilities/<id>/execute`、`/api/diagnosis/*`）请求/响应不变 |
| A2 | 批量能力 | ≥20 目标一次批次，子 run 数 == 去重目标数，并发峰值 ≤8，无重复执行 |
| A3 | 状态机 | 7 态合法迁移全部覆盖；非法迁移被拒绝；批次终态推导与 S2/S5/S8 一致 |
| A4 | 双维聚合 | 按目标 / 按任务两维 `success+failed+timeout+cancelled+skipped+in_progress == total`，逐批次恒等 |
| A5 | 异常覆盖 | 12 个场景（[§6](k8s-remote-operations-enhancement.md#6-覆盖场景清单12-个)，含 S12 前端兼容）全部有对应用例并通过；失败结果 100% 带 `failure_code` + `retryable` + 脱敏消息 |
| A6 | 脱敏 | 「绝不外泄」清单在 API 响应 / 审计 / 日志 / 导出 / Evidence 五处自动化扫描命中率 **0** |
| A7 | 追溯 | 每条结果 `run_id == task_logs.id`，8 类上下文齐备；审计可按 `batch_id`/`run_id` 检索 |
| A8 | 进度 | `done/total` 单调递增、终态稳定、无 WebSocket 依赖、2 秒轮询可用 |
| A9 | 幂等 | 同一幂等键重复提交 `run` 数 == 1；取消无孤儿 run；重试不改原 run 终态 |
| A10 | 单机约束 | 无新增进程/端口/中间件/外部依赖；`replicas=1` + `Recreate` 不变；SQLite WAL；`GET /api/health` ready 语义不变且 `Dockerfile:45-46` / `Makefile:65,85` / [`deploy/k8s/single-instance.yaml:58-72`](../../deploy/k8s/single-instance.yaml#L58-L72) 探针仍通过 |
| A11 | 复用约束 | 不新增第二套 kubectl 封装/执行引擎/错误码体系；**不叠加第二套并发控制**；不使用 `workflow_engine.py:218-242` 的模拟输出链路；[`api/cleanup.py:19`](../../api/cleanup.py#L19) 的 `cleanup_bp` 死代码未被列为可复用组件 |
| A12 | 数据层决策验收 | **Q-01 已决策方案 B 零改 Schema**：无新增表/列、无 `ALTER TABLE`/reconcile/backfill，canonical fingerprint 与 PRAGMA contract 不变、零迁移零数据丢失；批次语义落 `task_logs` JSON 字段，双维聚合走新增应用层服务；B-1~B-3 代价硬约束有对应实现与测试；preflight / `/api/health` 仍通过（[`docs/release/release-runbook.md:119-131,147`](../release/release-runbook.md#L119-L131)、[§8.1](k8s-remote-operations-enhancement.md#81-q-01-决策方案-b零改-schema)） |
| A13 | 并发幂等与写竞争 | 并发峰值 = 8 且仅使用 `KubectlExecutor` 全局 `BoundedSemaphore=8`；20 目标并发批次无 SQLite `database is locked` / 写竞争错误；`ensure_single` 进程内幂等锁临界区不产生重复分发记录；同一幂等键重复提交仅 1 个真实 run（N12、RK-11） |
| A14 | C1 经授权变更与前端兼容 | `GET /api/clusters` 响应不再含 kubeconfig 明文内容/路径，「绝不外泄」清单命中率 **0**（TC-22）；前端 `loadClusters` → 集群新增/编辑/测试连接（`app-ui.js:6819,6892,6906,7030`）全链路回归通过（TC-23）；C2–C9 零破坏 |

### 7.2 建议验证用例清单（供 QA）

> 「结论」列由后续架构师/工程师/QA 回填；本文只给用例与预期，不预填验证结论。

| 用例 ID | 类型 | 前置 | 步骤摘要 | 预期结果 | 覆盖 |
|---|---|---|---|---|---|
| TC-01 | 契约 | 8 条零破坏 + C1 经授权变更基线 | 逐条调用 C2–C9 端点并比对响应结构/状态码；C1 按 Q-06 授权变更单独验证 | C2–C9 与基线一致、无删改；C1 按授权脱敏/裁剪且不再含 kubeconfig 明文/路径；三条既有批量路径未被复用/放开 | C2–C9 / P0-13 / H-01~H-05 |
| TC-02 | 功能 | 已配置集群 | 按 label selector 展开目标并预览 | 返回 targets/total/deduplicated/truncated/requires_confirm；数量与 `kubectl get -l` 一致 | P0-02 / S1 |
| TC-03 | 功能 | 多命名空间 | `selector` 模式 `-A` 跨 ns 展开 | 需显式确认；未确认不执行 | P0-02 |
| TC-04 | 功能 | node 维度 | 按 node + 名称匹配 + 资源类型组合筛选；并请求 `resource_type='node'` 直连执行 | 6 维度 AND 生效、去重正确；node 筛选展开为该 node 上的 Pod；直连执行返回 `unsupported`（`retryable=false`）+ 明确提示，**未静默降级为筛选** | P0-02 / Q-08 / N14 |
| TC-05 | 功能 | 20 目标 | 批量下发只读远程命令 | 20 个唯一 `run_id`、并发峰值 ≤8、仅复用全局信号量（无第二套并发控制）、无 SQLite 写锁竞争错误；新增端点返回等价 success/failed/skipped 计数 | P0-03 / S1 / A13 |
| TC-06 | 功能 | 20 目标 | 批量工具分发（`auto_on_missing`） | sha256 幂等生效，已存在目标不重复传输 | P0-16 / S1 |
| TC-07 | 异常 | 3 成功 2 失败 | 制造部分失败 | 批次 `partial_success`；双维计数恒等；成功结果保留 | P0-06/09 / S2 |
| TC-08 | 异常 | 执行中断开连接 | 制造 `unable to connect` | 该目标 `connection_lost`；其余目标继续；无重连风暴 | P0-07/12 / S3 |
| TC-09 | 异常 | 低权限账号 | 对无权限 ns 下发 | `forbidden`、`retryable=false`、错误脱敏、其余目标继续 | P0-07/10 / S4 |
| TC-10 | 异常 | 短超时配置 | 制造慢命令 | 单目标 `timeout`；其余目标不被拖死；批次总时长受控 | P0-01/07 / S5 |
| TC-11 | 异常 | Pod 执行前删除 | 展开后删除目标 | `target_not_found`、不重试、失效目标快照可查 | P0-07 / S10 |
| TC-12 | 异常 | 过期 kubeconfig | 用失效凭据发起批次 | `credential_invalid`、快速失败、零凭据泄漏 | P0-01/07 / S11 |
| TC-13 | 进度 | 运行中批次 | 2 秒轮询采样直至终态 | `done/total` 单调不减；终态后 3 次一致；无 WebSocket | P0-08 / S6 |
| TC-14 | 状态机 | 各态样本 | 尝试全部合法与非法迁移 | 合法通过、非法拒绝；批次终态推导正确 | P0-04 |
| TC-15 | 幂等 | 同一幂等键 | 并发/重复提交 5 次 | 仅 1 个真实 run；其余返回既有终态 | P0-12 / S9 |
| TC-16 | 幂等 | 部分失败批次 | 仅失败目标重试 / 取消运行中批次 | 新建子 run、原终态不变；取消无孤儿 run | P0-12 / S2/S8 |
| TC-17 | 安全 | 含密钥命令、PEM、IP、kubeconfig 路径的输出 | 检查 API（含 C1 变更后）/审计/日志/导出/Evidence 五处 | 「绝不外泄」清单命中率 0；`command` 已脱敏；C1 响应经授权脱敏/裁剪后不再含 kubeconfig 明文/路径；新增端点凭据输出已脱敏 | P0-10 / H-05 / Q-06 |
| TC-18 | 追溯 | 任一已完成结果 | 反查 `run_id` 与审计 | 8 类上下文齐备；`task_logs.id == run_id` | P0-11 / S7 |
| TC-19 | 聚合 | 多批次历史 | 按目标 / 按任务双维查询 + 分页 + 导出 | 计数恒等、分页结构符合 C5、导出二次脱敏 | P0-09 / P1-03 |
| TC-20 | 部署 | 单实例环境 | 重启进程 / 检查部署清单与健康检查 / 校验数据库 fingerprint | 状态可恢复；无新进程/端口/中间件；`replicas=1`；**零 DDL、canonical fingerprint 不变、preflight 通过**；`/api/health` ready 语义不变且 Dockerfile / Makefile / deploy 探针通过 | P0-14 / A10/A12 / H-06 |
| TC-21 | 并发幂等 | 20 目标、同一幂等键 | 并发下发 + 重复提交 + 检查分发记录表与锁 | 并发峰值 = 8 且仅用 `KubectlExecutor` 全局信号量；无 `database is locked` / 写竞争错误；`ensure_single` 幂等锁临界区不产生重复 `tool_package_distributions` 记录；同幂等键仅 1 个真实 run | N12 / P0-03/12/14 / A13 / RK-11 |
| TC-22 | 安全 / 契约 | C1 经用户授权脱敏/裁剪后 | 调用 `GET /api/clusters` 并扫描响应（含 `<id>/namespaces`、`<id>/pods` 关联路径） | 响应不再含 kubeconfig 明文内容或路径、token、password、PEM、命令内嵌密钥；「绝不外泄」清单命中率 0；`id`/`name`/`context` 等其他字段保持可用 | Q-06 / C1 / P0-01/10/13 / A14 / H-05 |
| TC-23 | 前端兼容 | C1 响应体变更后 | 前端 `loadClusters` → 集群新增 / 编辑 / 测试连接（`app-ui.js:6819,6892,6906,7030`）全链路回归 | 集群列表正常渲染、集群新增/编辑/测试连接均可用、无 JS 报错、无集群选择失效；页面不渲染 kubeconfig 明文/路径；C2–C9 回归无破坏 | Q-06 / P0-13 / S12 / A14 / RK-04 |

---

## 8. 门禁决策记录（已全量收口，无阻断级待确认项）

> 用户已对 Q-01～Q-08 作出决策，Q-09 由主理人裁定。**[§8](k8s-remote-operations-enhancement.md#8-门禁决策记录已全量收口无阻断级待确认项) 不含任何阻断级待确认项，架构设计（任务 #5）可据此定案数据层与目标维度并启动。** 本章已由待确认清单改写为决策记录。

### 8.1 Q-01 决策：方案 B（零改 Schema）

**决策结论（用户已决策）**：**采用方案 B — 零改 Schema**。

- 批次语义（`batch_id` / `parent_run_id` / `retry_count` / 进度 / 双维聚合中间态）落 `task_logs` 现有 `target_json` / `result_json` / `params_json`（[`models/schema.py:406-432`](../../models/schema.py#L406-L432)）；
- 双维聚合走**新增应用层聚合服务**，不做新表 SQL `GROUP BY`；
- **零 DDL**：不新增表/列、不执行 `ALTER TABLE` / reconcile / backfill，canonical fingerprint 与 PRAGMA contract 不变、**零迁移、零数据丢失**，可直接集成当前在途 [Phase 6.5](release-baseline.md) 工作区；`schema_metadata.schema_version`、preflight 与 `/api/health` 语义不变。

**方案 B 代价 → 硬约束（必须落设计）**

| # | 代价 | 硬约束 |
|---|---|---|
| B-1 | 无专用索引 | 查询必须按 `run_id` / 时间窗限流，禁止全表扫描；分页上限可配 |
| B-2 | 字段语义靠约定 | 必须用 **JSON 契约测试**固化 `target_json` / `result_json` / `params_json` 的键名、类型、必填项与版本标识 |
| B-3 | 聚合在应用层 | 必须定义**批次结果重算 / 幂等口径**：同一批次重复重算结果一致，重算不新增 run、不改原终态 |

**原冲突（追溯，已由本决策消解）**：本 PRD 的 P0-03 / P0-04 / P0-05 / P0-09 需要把批次语义**持久化**，但当时存在以下发布门禁约束：

- [`docs/release/release-runbook.md:119-131`](../release/release-runbook.md#L119-L131) 规定正常重启必须同时满足 `schema_metadata.schema_version == 1`、**marker fingerprint 等于当前 canonical fingerprint**、实际 PRAGMA contract 完全一致；旧库 / 部分库 / **fingerprint mismatch** / PRAGMA mismatch 必须 **fail closed**，`/api/health` 返回 503。
- [`docs/release/release-runbook.md:147`](../release/release-runbook.md#L147) 明确**不得**手工对旧库执行 `ALTER TABLE`、复制新 marker、reconcile 或 backfill。
- [`docs/specs/release-baseline.md:15,41`](release-baseline.md#L15) 与 [`docs/MVP_ARCHITECTURE.md:123,199`](../MVP_ARCHITECTURE.md#L123) 锁定「**仅空库重建、无迁移策略、单实例**」。
- 因此**任何新增表或新增列都会改变 canonical fingerprint**；「数据库权威、兼容与迁移策略」属于 [`AGENTS.md:203-205`](../../AGENTS.md#L203-L205) / [`CODEBUDDY.md:133-135`](../../CODEBUDDY.md#L133-L135) / [`CLAUDE.md:194-196`](../../CLAUDE.md#L194-L196) 规定的**方向性架构决策门禁**，需用户决策。**方案 B 零改 Schema 正是绕开该冲突的选定路径：不触碰 fingerprint，也无需迁移。**

**未采纳方案（保留追溯，均标注未采纳原因）**

| 方案 | 未采纳原因 |
|---|---|
| **A. 新增独立批次表 + 空库重建** | 触碰 [Phase 6.5](release-baseline.md) 发布门禁（fingerprint mismatch 必须 fail closed、`/api/health` 503），且**重建即清空历史**；与「零数据丢失、可直接集成在途工作区」冲突。本决策下**不新增任何批次表** |
| **C. 独立 sidecar SQLite** | 引入**数据库权威分裂**（双库备份/恢复/事务一致性复杂），与单机单实例 WAL 约束张力大 |

> **B 为唯一采纳方案**，落地要点见本节开头「决策结论」与「方案 B 代价 → 硬约束」。

> 历史先例 [`docs/specs/09-security-audit.md:254`](09-security-audit.md#L254) 仅为讨论参照，**不构成本次决策依据**。

**结论**：Q-01 已决策完毕，**无阻断项**；架构设计按方案 B 定案数据层（零 DDL），无需再向用户确认。

### 8.2 Q-01～Q-09 决策全量清单

| ID | 决策结论 | 决策来源 | 落地要点 |
|---|---|---|---|
| **Q-01** | **方案 B 零改 Schema**；批次语义落 `task_logs` JSON 字段，双维聚合走新增应用层服务；A / C **未采纳**（[§8.1](k8s-remote-operations-enhancement.md#81-q-01-决策方案-b零改-schema)） | 用户已决策 | 零 DDL、fingerprint 不变、零迁移零数据丢失；B-1~B-3 代价硬约束；[§9.1](k8s-remote-operations-enhancement.md#91-变更范围逐项标注可集成性) 全部 CH 可集成 |
| **Q-02** | 并发 **8**，复用 `KubectlExecutor` 全局 `BoundedSemaphore=8`（[`backend/core/kubectl.py:13-14`](../../backend/core/kubectl.py#L13-L14)），不叠加第二套并发控制、不设独立配额 | 用户已决策（按推荐默认值） | N12 / [§1.5](k8s-remote-operations-enhancement.md#15-通道选型与兼容边界已收口的硬约束) / P0-03/14 / A13 / TC-21 |
| **Q-03** | 单目标超时沿用 **60s**（`task_definitions.timeout_seconds` + 命令分类超时表），**新增可配批次总超时** | 用户已决策（按推荐默认值） | [§5.1](k8s-remote-operations-enhancement.md#51-凭据来源与连接参数) / [§5.3](k8s-remote-operations-enhancement.md#53-任务状态机7-态) / S5 / TC-10 |
| **Q-04** | 维持 **2 秒轮询**（`execution-progress.js:17-280`），**不启用 WebSocket**（`websocket-client.js:16-27` 已禁用） | 用户已决策（按推荐默认值） | N7 / P0-08 / S6 / A8 |
| **Q-05** | 权限**维持集群 + namespace 两级**，不扩展到 Pod/标签/操作级 | 用户已决策（按推荐默认值） | `authorization_service.py:14-149`；RK-06 降级为已知边界 |
| **Q-06** | **允许调整 `GET /api/clusters` 响应体（用户授权覆盖原 H-05）**：本迭代 P0 对 `kubeconfig` 字段脱敏/裁剪，为本次**唯一被授权的破坏性变更**，须配套前端集群管理页全链路回归 | 用户已决策（显式授权） | C1 / P0-01/10/13 / [§5.5](k8s-remote-operations-enhancement.md#55-反馈范围与脱敏边界) / S12 / A14 / TC-22 / TC-23 / H-05（已改写） |
| **Q-07** | MCP `POST /api/mcp/v1/execute` 固定 400 拒绝批量**保持不变**，不得复用或放开 | 用户已决策（按推荐默认值） | N8 / C8 / H-01 |
| **Q-08** | **两者都要**：node 既作筛选条件（本次实现：展开为该 node 上的 Pod，复用 `expand_targets` + `get_pods` 的 node 字段），也作执行目标类型（**仅预留枚举/字段，本次不实现直连执行**）；未实现能力返回 `unsupported`（`retryable=false`）+ 明确提示，**不得静默降级为筛选** | 用户已决策 | N14 / P0-02 / [§5.2](k8s-remote-operations-enhancement.md#52-目标筛选条件完整矩阵) / B1 / TC-04 |
| **Q-09** | 在途 [Phase 6.5](release-baseline.md) 未提交改动（88 files / +7668−6631）**不回滚、不覆盖、增量叠加**；[`docs/README.md`](../README.md) 是否登记本篇由架构师按最小化原则评估，PRD 只作提示不自行要求 | **主理人裁定** | [§9.1](k8s-remote-operations-enhancement.md#91-变更范围逐项标注可集成性) CH-12 / RK-02 |

### 8.3 硬约束清单（已收口，含本次决策覆盖）

> 来源：后端只读复核 + 前端契约研究二次交叉核实（H-01~H-08）、[§8.2](k8s-remote-operations-enhancement.md#82-q-01q-09-决策全量清单) 用户门禁决策（H-05 改写）、以及本次决策新增（H-09/H-10）。均为**已收口硬约束**，不需再拍板。

| # | 硬约束 | 落点 |
|---|---|---|
| H-01 | `POST /api/mcp/v1/execute` 刻意禁止批量，**不得复用或放开**；批量须走新增独立端点/新网关 | N8、C8、[§1.5](k8s-remote-operations-enhancement.md#15-通道选型与兼容边界已收口的硬约束)、P0-03 |
| H-02 | `POST /api/tasks/batch-distribute` 已被工具分发占用、`summary` 不落库，**不可作承载体且响应体不得改动**；只作契约形状参考 | C4、[§1.5](k8s-remote-operations-enhancement.md#15-通道选型与兼容边界已收口的硬约束)、P0-06 |
| H-03 | `POST /api/diagnosis/batch-execute` 为单 connection 多命令，不是多 Pod | [§1.5](k8s-remote-operations-enhancement.md#15-通道选型与兼容边界已收口的硬约束)、R-08 |
| H-04 | 既有单目标端点契约 `/api/arthas/exec:1114`、`/api/toolbox/capabilities/<id>/execute`、`/api/diagnosis/*` 请求/响应一律不改 | [§1.5](k8s-remote-operations-enhancement.md#15-通道选型与兼容边界已收口的硬约束)、A1 |
| **H-05（本次改写）** | **用户已授权调整 `GET /api/clusters` 响应体**：本迭代 P0 对 `kubeconfig` 字段脱敏/裁剪；`kubeconfig` 内容/路径、token、password、PEM 私钥、命令内嵌密钥**绝不外泄**清单不变；须配套前端集群管理页全链路回归（TC-22/TC-23）。此项**覆盖**此前「响应体保持原样」口径 | Q-06、C1、N13、[§5.5](k8s-remote-operations-enhancement.md#55-反馈范围与脱敏边界)、P0-01/10/13、S12、A14、RK-04 |
| H-06 | `GET /api/health` ready 语义不得被新增启动检查破坏（`Dockerfile` / `Makefile` / deploy 探针依赖） | N13、C9、A10 |
| H-07 | 批量并发确定值 **8**、复用 `KubectlExecutor` 全局信号量、不叠加第二套并发控制；须处理进程内幂等锁临界区与 SQLite 写竞争 | N12、[§1.5](k8s-remote-operations-enhancement.md#15-通道选型与兼容边界已收口的硬约束)、P0-03/14、RK-11 |
| H-08 | [`api/cleanup.py:19`](../../api/cleanup.py#L19) 的 `cleanup_bp` 静态未挂载为死代码，不得列为可复用组件；任务中心前缀为 `/api/tasks`（不存在 `/api/task-center/*`）；`/api/pod/*` 分属两个注册处 | [§1.5](k8s-remote-operations-enhancement.md#15-通道选型与兼容边界已收口的硬约束)、[§9.2.1](k8s-remote-operations-enhancement.md#921-明确排除的既有实现不得复用) |
| **H-09（新增）** | **零 DDL**：不新增表/列、不执行 `ALTER TABLE` / reconcile / backfill，canonical fingerprint 不变；批次语义落 `task_logs` JSON 字段，双维聚合走新增应用层服务；遵守 B-1~B-3 代价硬约束 | Q-01、[§8.1](k8s-remote-operations-enhancement.md#81-q-01-决策方案-b零改-schema)、[§9.1](k8s-remote-operations-enhancement.md#91-变更范围逐项标注可集成性) |
| **H-10（新增）** | **node 双语义**：筛选条件本次实现、执行目标类型仅预留枚举/字段；未实现能力返回 `unsupported`（`retryable=false`）+ 明确提示，不得静默降级为筛选；本迭代不引入 SSH / 特权 DaemonSet / 主机网络 node 执行通道 | Q-08、N14、[§5.2](k8s-remote-operations-enhancement.md#52-目标筛选条件完整矩阵) |

> **结论：[§8](k8s-remote-operations-enhancement.md#8-门禁决策记录已全量收口无阻断级待确认项) 已无阻断级待确认项，架构设计（任务 #5）可启动。**

---

## 9. 交付物结构化清单骨架（交由架构师与工程师填充）

> 本节为**骨架**。[§9.1](k8s-remote-operations-enhancement.md#91-变更范围逐项标注可集成性) / [§9.2](k8s-remote-operations-enhancement.md#92-复用点清单10-个) / [§9.4](k8s-remote-operations-enhancement.md#94-覆盖场景清单索引) / [§9.5](k8s-remote-operations-enhancement.md#95-遗留风险初步评估后续补充) 由产品经理给出初步评估；**[§9.3](k8s-remote-operations-enhancement.md#93-验证用例与结果逐项标注验证结论-待回填) 的「验证结论」列逐项留空，由后续架构师设计、工程师自测、QA 独立验证后回填**（本文不预填结论）。**Q-01 已决策方案 B 零改 Schema，[§9.1](k8s-remote-operations-enhancement.md#91-变更范围逐项标注可集成性) 全部 CH 项标注为可集成（零 DDL），不再有待门禁/阻断项。**

### 9.1 变更范围（逐项标注可集成性）

| # | 变更项 | 类型 | 可集成性 | 依据 / 依赖 |
|---|---|---|---|---|
| CH-01 | `BatchOrchestrator`（批次→目标→子任务、并发、取消传播、进度、终态推导） | 新增服务层模块 | **可集成（零 DDL，方案 B 已决策）** | P0-03；批次语义落 `task_logs` JSON 字段；并发复用 `KubectlExecutor` 全局信号量、不叠加第二套控制；须处理幂等锁临界区与 SQLite 写竞争（N12、RK-11） |
| CH-02 | `expand_targets` 扩展 node 筛选维度 + 名称/资源类型匹配器 + 展开预览；`resource_type='node'` 仅预留枚举/字段并返回 `unsupported` | 扩展既有函数 | **高**（零 DDL，单一函数扩展，不改签名语义） | `tool_distribution_gateway.py:521-600`；Q-08 已决策双语义 / N14 / [§5.2](k8s-remote-operations-enhancement.md#52-目标筛选条件完整矩阵) |
| CH-03 | 新增 `/api/tasks/*` 独立批次编排 / 进度 / 双维聚合端点 + 新网关（不复用三条既有批量路径） | 新增 API + 网关 | **高**（零 DDL，只做加法；C2–C9 零破坏、C1 经授权变更，既有单目标端点不动） | [§1.5](k8s-remote-operations-enhancement.md#15-通道选型与兼容边界已收口的硬约束) / [§5.2](k8s-remote-operations-enhancement.md#52-目标筛选条件完整矩阵) / [§5.6](k8s-remote-operations-enhancement.md#56-双维聚合定义) |
| CH-04 | 7 态状态机 + 适配层双向映射 | 新增模块 + 适配层 | **高**（不改既有枚举定义） | [§5.3](k8s-remote-operations-enhancement.md#53-任务状态机7-态) |
| CH-05 | 统一失败分类码 + `retryable` | 复用 + 映射层 | **高** | `error_mapper.py:6-74` / `exceptions.py:21-320` |
| CH-06 | 结果字段补齐（retry_count / progress / batch_id / failure_code） | JSON 字段扩展 | **可集成（零 DDL）**：批次语义落 `task_logs` JSON 字段 + JSON 契约测试固化 | [§5.4](k8s-remote-operations-enhancement.md#54-结果字段完整表) / B-2 / H-09 |
| CH-07 | **新增应用层双维聚合服务 + JSON 契约**（按 `run_id`/时间窗限流、重算幂等）+ 分页 + 脱敏导出 | 新增查询层 | **可集成（零 DDL）**：不建新表、不做新表 SQL `GROUP BY` | [§5.6](k8s-remote-operations-enhancement.md#56-双维聚合定义) / B-1 / B-3 / H-09 |
| CH-08 | **C1 经授权脱敏/裁剪**（`GET /api/clusters` 的 `kubeconfig` 字段）+ 脱敏链路补齐（落库/审计/导出/Evidence 五处）+ 前端集群管理页兼容改造与全链路回归 | 既有响应体变更 + 增强既有 | **高**（唯一被授权的响应体变更，须 TC-22/TC-23 前端回归；`run_log_store.py:13-235` 落库前脱敏为明确缺口） | Q-06 / C1 / N13 / H-05 / `safety_service.py:65-113` / S12 / A14 |
| CH-09 | 前端批次看板 / 多选目标选择器 / 失败码映射 | 前端增量 | **高**（复用既有组件，不做重构） | `toolbox.js:1823-2261` 等；P1 |
| CH-10 | **零 DDL 与 fingerprint 契约校验**（禁止新增表/列、`ALTER TABLE` / reconcile / backfill；校验 canonical fingerprint 与 PRAGMA 不变） | 校验 / 测试 | **可集成（零 DDL，方案 B 已决策）** | Q-01 / [§8.1](k8s-remote-operations-enhancement.md#81-q-01-决策方案-b零改-schema) / H-09 / [`release-runbook.md:119-131,147`](../release/release-runbook.md#L119-L131) |
| CH-11 | 契约回归测试 + **23 条验证用例** | 测试 | **高**（不改动业务代码） | [§7](k8s-remote-operations-enhancement.md#7-验收标准与验证用例清单) |
| CH-12 | 文档登记（[`docs/README.md`](../README.md) 权威关系 / 发布 runbook） | 文档 | **可集成（零 DDL）**：Q-09 主理人裁定「不回滚、不覆盖、增量叠加」；是否登记本篇由架构师按最小化原则评估，本文不修改其他文档 | [`docs/README.md`](../README.md) / [§8.2](k8s-remote-operations-enhancement.md#82-q-01q-09-决策全量清单) |
| CH-13 | 并发幂等与 SQLite 写竞争适配（幂等锁临界区、分发记录表写入串行化/重试、并发度确定值 `8`） | 服务层 + 数据访问层 | **可集成（零 DDL，方案 B 已决策）** | N12 / [§1.5](k8s-remote-operations-enhancement.md#15-通道选型与兼容边界已收口的硬约束) / RK-11 / A13 / TC-21 |
| CH-14 | 凭据脱敏引用：**C1 响应 `kubeconfig` 字段脱敏/裁剪（经用户授权）** + 新增字段/新端点仅输出引用标识（内容/路径绝不外泄） | 既有响应体变更 + 新增 API | **高**（唯一被授权响应体变更，须前端回归） | Q-06 / C1 / N13 / H-05 / [§5.5](k8s-remote-operations-enhancement.md#55-反馈范围与脱敏边界) / TC-22 / TC-23 |

### 9.2 复用点清单（10 个）

| # | 复用组件 | 出处 | 复用方式 |
|---|---|---|---|
| R-01 | `KubectlExecutor`（`_run` 信号量 8 + timeout + UTF-8；`exec_pod`/`cp_to_pod`/`cp_from_pod`/`get_pods`/`get_namespaces`/`cluster_info`） | [`backend/core/kubectl.py:13-14,17-272`](../../backend/core/kubectl.py#L13-L14) | 唯一 kubectl 执行底座；批量并发**复用其全局 `BoundedSemaphore=8`**，不叠加第二套并发控制 |
| R-02 | `make_runner(cluster_name)` 凭据→context→权限校验→executor | [`backend/app_context.py:164-189`](../../backend/app_context.py#L164-L189) | 连接配置统一入口 |
| R-03 | `expand_targets` 目标展开（`-l` / `-A` / `pods`） | [`services/tool_distribution_gateway.py:521-600`](../../services/tool_distribution_gateway.py#L521-L600) | 目标筛选主骨架，扩展 node 维度 |
| R-04 | `inspect` sha256 幂等 + `ensure_single` + `_result` 统一结构 + `distribute` | [`services/tool_distribution_gateway.py:173-378,602-631`](../../services/tool_distribution_gateway.py#L173-L378) | 工具分发作为批次任务类型；**前提是并发适配**：现有为串行（`:617-618`）、幂等锁为进程内锁（`:234-304`），须先处理临界区与 SQLite 写竞争（RK-11） |
| R-05 | `TaskExecutionGateway`（5 类 `execution_source`、`execute_definition`、异常兜底、`audit_callback`） | [`services/task_execution_gateway.py:15-207`](../../services/task_execution_gateway.py#L15-L207) | 子任务执行统一入口 |
| R-06 | `build_result_payload`（结果标准化、16KB 限额、路径穿越防护）、`_create_run_record`/`_finish_run_record` | [`services/run_log_store.py:13-235`](../../services/run_log_store.py#L13-L235)、[`api/task_center.py:3372-3402,3964-4005`](../../api/task_center.py#L3372-L3402) | 结果字段与 run 生命周期 |
| R-07 | `mask_sensitive_output` + `audit_service` + `ErrorCode`/`AppException` + `map_kubectl_error` | [`services/safety_service.py:65-113`](../../services/safety_service.py#L65-L113)、[`services/audit_service.py:8-466`](../../services/audit_service.py#L8-L466)、[`backend/exceptions.py:21-320`](../../backend/exceptions.py#L21-L320)、[`backend/cli/error_mapper.py:6-74`](../../backend/cli/error_mapper.py#L6-L74) | 脱敏、审计、错误分类 |
| R-08 | `ArthasCommandExecutor`（命令分类超时表、高危二次确认、`_mask_output`/`_save_history`/`_log_audit`、`ExecutionStatus`、`execute_batch`） | [`backend/core/arthas_executor.py:234-601`](../../backend/core/arthas_executor.py#L234-L601) | 命令级执行与状态映射参考；**`execute_batch` 为单 connection 多命令（[`api/diagnosis.py:466-566`](../../api/diagnosis.py#L466-L566)），不是多 Pod，不得作批量承载体**；**注意 `_is_safe_command:892` 在 `execute()` 内未调用，属既有遗留风险（[§9.5](k8s-remote-operations-enhancement.md#95-遗留风险初步评估后续补充)）** |
| R-09 | 连接状态机（12 态、`VALID_TRANSITIONS`、内存/DB 双层、TTL、REINSTALL 重试） | [`backend/core/connection.py:89-476`](../../backend/core/connection.py#L89-L476)、[`backend/core/connection_state.py:17-351`](../../backend/core/connection_state.py#L17-L351) | `interrupted` 语义与恢复参考 |
| R-10 | 前端：`api.js`、`toolbox.js` 批量结果组件、`execution-progress.js`、`diagnosis-progress.js`、`error-notification.js`、全选/indeterminate 模式 | [`static/js/core/api.js:21-191`](../../static/js/core/api.js#L21-L191)、`static/js/components/*` | 反馈 UI 复用，不重构 |

#### 9.2.1 明确排除的既有实现（不得复用）

| 组件 | 出处 | 排除理由 |
|---|---|---|
| `cleanup_bp`（`/api/cleanup/*` 四个路由） | [`api/cleanup.py:19`](../../api/cleanup.py#L19) | **静态判定未挂载**（全库无 import / 无 `register_blueprint`；[`api/__init__.py:90-136`](../../api/__init__.py#L90-L136)、[`server.py:699`](../../server.py#L699) 注册清单均无）→ 死代码，不得列为可复用组件 |
| `execute_batch`（MCP） | [`api/mcp_standard.py:76-84`](../../api/mcp_standard.py#L76-L84) | 刻意返回 400 拒绝批量，安全模型要求单工具路由；不得复用或放开 |
| `POST /api/tasks/batch-distribute` | [`api/task_center.py:5333-5443`](../../api/task_center.py#L5333-L5443) | 已被工具分发占用、`summary` 不落库、底层串行；只作契约形状参考，响应体不得改动 |
| `POST /api/diagnosis/batch-execute` | [`api/diagnosis.py:466-566`](../../api/diagnosis.py#L466-L566) | 单 connection 多命令，非多 Pod |
| `workflow_engine` 四个执行方法 | [`services/workflow_engine.py:218-242`](../../services/workflow_engine.py#L218-L242) | 均为 `[Simulated output]` TODO，不得接入真实执行链 |
| `skill_workflow` | [`services/skill_workflow.py:18`](../../services/skill_workflow.py#L18) | 重名重复引擎且不写 `task_logs` |
| `pod_monitor` 第二套 kubectl 封装 | [`backend/pod_monitor.py:32-215`](../../backend/pod_monitor.py#L32-L215) | 重复实现，不新增同类封装 |

### 9.3 验证用例与结果（逐项标注验证结论 — 待回填）

| 用例 ID | 覆盖 P0 / 场景 | 验证结论 | 证据（测试报告 / 日志引用） | 责任方 / 备注 |
|---|---|---|---|---|
| TC-01 | P0-13 / C2–C9 零破坏 + C1 经授权变更 | ⬜ 未验证（待填：通过 / 失败 / 阻塞 / 不适用） | ⬜ 待填 | QA |
| TC-02 | P0-02 / S1 | ⬜ 未验证 | ⬜ 待填 | QA |
| TC-03 | P0-02 | ⬜ 未验证 | ⬜ 待填 | QA |
| TC-04 | P0-02 / Q-08 / N14 | ⬜ 未验证 | ⬜ 待填 | QA（Q-08 已决策） |
| TC-05 | P0-03 / S1 | ⬜ 未验证 | ⬜ 待填 | 工程师 + QA |
| TC-06 | P0-16 / S1 | ⬜ 未验证 | ⬜ 待填 | 工程师 + QA |
| TC-07 | P0-06/09 / S2 | ⬜ 未验证 | ⬜ 待填 | QA |
| TC-08 | P0-07/12 / S3 | ⬜ 未验证 | ⬜ 待填 | QA |
| TC-09 | P0-07/10 / S4 | ⬜ 未验证 | ⬜ 待填 | QA |
| TC-10 | P0-01/07 / S5 | ⬜ 未验证 | ⬜ 待填 | QA |
| TC-11 | P0-07 / S10 | ⬜ 未验证 | ⬜ 待填 | QA |
| TC-12 | P0-01/07 / S11 | ⬜ 未验证 | ⬜ 待填 | QA |
| TC-13 | P0-08 / S6 | ⬜ 未验证 | ⬜ 待填 | QA |
| TC-14 | P0-04 | ⬜ 未验证 | ⬜ 待填 | QA |
| TC-15 | P0-12 / S9 | ⬜ 未验证 | ⬜ 待填 | QA |
| TC-16 | P0-12 / S2/S8 | ⬜ 未验证 | ⬜ 待填 | QA |
| TC-17 | P0-10 | ⬜ 未验证 | ⬜ 待填 | 安全 + QA |
| TC-18 | P0-11 / S7 | ⬜ 未验证 | ⬜ 待填 | QA |
| TC-19 | P0-09 | ⬜ 未验证 | ⬜ 待填 | QA（方案 B 零 DDL） |
| TC-20 | P0-14 / A10/A12 | ⬜ 未验证 | ⬜ 待填 | 工程师 + QA |
| TC-21 | N12 / P0-03/12/14 / A13 | ⬜ 未验证 | ⬜ 待填 | 工程师 + QA |
| TC-22 | Q-06 / C1 / P0-01/10/13 / A14 / H-05 | ⬜ 未验证 | ⬜ 待填 | 安全 + QA |
| TC-23 | Q-06 / P0-13 / S12 / A14 / RK-04 | ⬜ 未验证 | ⬜ 待填 | 前端 + QA |

> 回填规约：每项必须给出明确结论（通过 / 失败 / 阻塞 / 不适用）与可定位证据；**[§8](k8s-remote-operations-enhancement.md#8-门禁决策记录已全量收口无阻断级待确认项) 为决策记录、已无待确认项**，「阻塞」项须注明具体技术阻塞与责任方；不得以「历史失败」方式放行未登记失败。

### 9.4 覆盖场景清单（索引）

| 场景 | 期望行为 / 验收判据 | 状态 |
|---|---|---|
| S1–S12（多目标批量 / 部分失败 / 连接中断 / 权限不足 / 超时 / 进度反馈 / 可追溯反馈 / 取消中断 / 重试幂等 / 目标不存在 / 凭据失效 / 响应体变更后的前端兼容） | 详见 [§6](k8s-remote-operations-enhancement.md#6-覆盖场景清单12-个) 表格 | ⬜ 全部待验证（对应 TC-05 ~ TC-18、TC-21 ~ TC-23） |

### 9.5 遗留风险（初步评估，后续补充）

| # | 风险 | 等级 | 缓解方向 | 责任方 |
|---|---|---|---|---|
| RK-01 | **方案 B 零 DDL 的语义风险**：批次语义靠 JSON 字段约定、无专用索引、聚合在应用层；若未按 B-1~B-3 实现会导致查询失控或聚合结果不一致 | 中 | 按 `run_id`/时间窗限流、JSON 契约测试固化键名/类型/必填/版本标识、聚合重算幂等口径；Q-01 已决策，架构设计可启动 | 架构师 / 工程师 |
| RK-02 | 在途 [Phase 6.5](release-baseline.md) 未提交改动（88 files / +7668−6631）与本增量叠加时可能产生文件级冲突 | 中 | Q-09 主理人裁定：不回滚、不覆盖、增量叠加；实施前确认基线快照，避免在同一在途文件上叠加冲突改动 | 主理人 / 架构师 |
| RK-03 | 现有 4 套状态枚举 + 2 套错误码并存，适配层映射遗漏导致状态错判 | 中 | 用 TC-14 / TC-01 覆盖全部映射；不改既有定义 | 架构师 / 工程师 |
| RK-04 | **C1 响应体经用户授权脱敏/裁剪（Q-06）后，前端 `loadClusters` 与集群新增/编辑/测试连接（`app-ui.js:6819,6892,6906,7030`）存在兼容风险**；这是本迭代唯一被授权的破坏性变更 | 高 | TC-22 扫描响应「绝不外泄」清单命中率 0；TC-23 前端集群管理页全链路回归；前端对 `kubeconfig` 字段缺失/脱敏值做兼容处理并在发布说明登记该变更 | 产品 / 前端 / QA |
| RK-05 | `ArthasCommandExecutor._is_safe_command`（[`backend/core/arthas_executor.py:892`](../../backend/core/arthas_executor.py#L892)）在 `execute()` 内未调用，批量放大高危命令风险 | 高 | 批量编排入口必须复用既有高危二次确认（`arthas_executor.py:214-223`）；本增量不绕过 SafetyGate | 架构师 / 工程师 |
| RK-06 | `authorization_service.py:14-149` 仅集群+namespace 两级，node/pod/label 维度缺操作级鉴权 | 中 | **Q-05 已决策维持两级、不扩展**；在目标预览/执行确认环节强提示权限边界，并在安全文档登记为已知边界 | 产品 / 架构师 |
| RK-07 | [`services/workflow_engine.py:218-242`](../../services/workflow_engine.py#L218-L242) 四个方法为 `[Simulated output]` TODO、[`services/skill_workflow.py:18`](../../services/skill_workflow.py#L18) 重名重复引擎且不写 `task_logs` | 中 | 明确排除在本增量执行链之外（P0-15），避免误接入模拟输出 | 架构师 |
| RK-08 | 方案 B 下 JSON 字段聚合需扫描 `task_logs`，单机可能拖慢主进程 | 中 | 按 B-1 限制 `run_id`/时间窗、限制扫描行数与分页上限；方案 B 已决策，不再重新评估 | 架构师 |
| RK-09 | 单机进程重启时批次状态恢复与「不重复执行真实动作」的边界 | 中 | 复用连接状态机双层恢复语义 + 幂等键；TC-20 覆盖 | 工程师 |
| RK-10 | `multi-conn-selector.js:15-210` 为单选、WebSocket 已禁用，交互体验与标杆仍有差距 | 低 | P1-05 / P2-01 分阶段补齐 | 产品 / 前端 |
| RK-11 | **并发幂等风险**：`distribute` 为串行（`tool_distribution_gateway.py:617-618` 双层 for 循环 `tool_rows × targets`），`ensure_single` 幂等锁（`:234-304`）为**进程内锁**、`:640` 自述「单 worker」；改为并发后存在幂等锁临界区、`tool_package_distributions` 表（`:435-444`）在 WAL + `busy_timeout=5000`、无连接池下的 SQLite 写竞争，**不能假定现有实现支持并发** | **高** | 并发上限 ≤8 且复用 `KubectlExecutor` 全局信号量、不叠加第二套控制；收窄锁临界区、分发记录写入串行化/重试与 `busy_timeout` 处理；重试幂等键保证同目标不产生重复 run/记录；TC-21 + A13 验证 | 架构师 / 工程师 |
| RK-12 | 三条既有批量路径若被误复用（MCP 刻意 400、`batch-distribute` 已被占用且响应体不得改、`diagnosis/batch-execute` 为单连接多命令）会破坏安全模型或契约 | 中 | 以 [§1.5](k8s-remote-operations-enhancement.md#15-通道选型与兼容边界已收口的硬约束) / [§9.2.1](k8s-remote-operations-enhancement.md#921-明确排除的既有实现不得复用) 为排除清单，A1 + TC-01 断言三条路径未被复用/放开；`cleanup_bp` 死代码不得列入复用点 | 架构师 / QA |

---

## 附录 A：本文引用的真实出处索引

> 全部来自团队已完成的只读代码底数研究与本文编写时的只读核对，未虚构行号。

- 代码：[`backend/core/kubectl.py:17-272`](../../backend/core/kubectl.py#L17-L272)、[`backend/pod_monitor.py:32-215`](../../backend/pod_monitor.py#L32-L215)、[`backend/app_context.py:164-189`](../../backend/app_context.py#L164-L189)、[`services/tool_distribution_gateway.py:173-378,521-600,602-631`](../../services/tool_distribution_gateway.py#L173-L378)、[`backend/core/arthas_executor.py:170-211,214-223,234-601,892`](../../backend/core/arthas_executor.py#L170-L211)、[`services/task_execution_gateway.py:15-207`](../../services/task_execution_gateway.py#L15-L207)、[`api/task_center.py:3372-3402,3964-4005,5333-5443,4317,5906,5931`](../../api/task_center.py#L3372-L3402)、[`services/run_log_store.py:13-235`](../../services/run_log_store.py#L13-L235)、[`backend/core/connection.py:89-476`](../../backend/core/connection.py#L89-L476)、[`backend/core/connection_state.py:17-351`](../../backend/core/connection_state.py#L17-L351)、[`services/authorization_service.py:14-149`](../../services/authorization_service.py#L14-L149)、[`services/safety_service.py:65-113`](../../services/safety_service.py#L65-L113)、[`services/audit_service.py:8-466`](../../services/audit_service.py#L8-L466)、[`backend/exceptions.py:21-320`](../../backend/exceptions.py#L21-L320)、[`backend/cli/error_mapper.py:6-74`](../../backend/cli/error_mapper.py#L6-L74)、[`models/schema.py:77-95,381-404,406-432,434-455,502-522`](../../models/schema.py#L77-L95)、[`services/workflow_engine.py:218-242`](../../services/workflow_engine.py#L218-L242)、[`services/skill_workflow.py:18`](../../services/skill_workflow.py#L18)、[`api/clusters.py:72-95,266,305`](../../api/clusters.py#L72-L95)、[`api/pod_apis.py:36-41,109-178`](../../api/pod_apis.py#L36-L41)、[`server.py:2373-2424,545-558`](../../server.py#L2373-L2424)、[`api/mcp_proxy.py:523-536`](../../api/mcp_proxy.py#L523-L536)、[`api/mcp_standard.py:76-84`](../../api/mcp_standard.py#L76-L84)、[`deploy/k8s/single-instance.yaml:19-21`](../../deploy/k8s/single-instance.yaml#L19-L21)
- 前端：[`static/js/core/api.js:21-191`](../../static/js/core/api.js#L21-L191)、[`static/js/components/toolbox.js:1823-2261,2055-2068`](../../static/js/components/toolbox.js#L1823-L2261)、`connections.js:298-324`、`sampling-history.js:259-270,360-405`、`execution-progress.js:17-280`、`diagnosis-progress.js:17-79`、`error-notification.js:10-345`、`multi-conn-selector.js:15-210`、[`static/js/core/websocket-client.js:16-27`](../../static/js/core/websocket-client.js#L16-L27)
- 文档：[`docs/README.md:5`](../README.md#L5)、[`docs/MVP_ARCHITECTURE.md:123,199`](../MVP_ARCHITECTURE.md#L123)、[`docs/specs/release-baseline.md:15,20-29,41,70`](release-baseline.md#L15-L20)、[`docs/release/release-runbook.md:119-131,147`](../release/release-runbook.md#L119-L131)、[`docs/specs/09-security-audit.md:254`](09-security-audit.md#L254)、[`docs/specs/08-frontend-design.md`](08-frontend-design.md)（前端权威）
- 门禁：[`AGENTS.md:203-205`](../../AGENTS.md#L203-L205)、[`CODEBUDDY.md:133-135`](../../CODEBUDDY.md#L133-L135)、[`CLAUDE.md:194-196`](../../CLAUDE.md#L194-L196)（方向性架构决策门禁）
- 补充复核（后端只读 + 前端契约二次交叉核实，由主理人转达）：[`api/cleanup.py:19`](../../api/cleanup.py#L19)、[`api/__init__.py:90-136`](../../api/__init__.py#L90-L136)、[`api/diagnosis.py:466-566`](../../api/diagnosis.py#L466-L566)、[`api/task_center.py:52,5428-5443`](../../api/task_center.py#L52-L5428)、[`api/clusters.py:72-95`](../../api/clusters.py#L72-L95)、[`api/pod_apis.py`](../../api/pod_apis.py)（经 [`server.py:828-829`](../../server.py#L828-L829) 的 `register_pod_apis` 闭包注册）、[`server.py:2241,2279,2304,2340,2373,2427,545-558,699`](../../server.py#L2241-L2279)、[`services/tool_distribution_gateway.py:234-304,435-444,480-518,617-618,640`](../../services/tool_distribution_gateway.py#L234-L304)、[`backend/core/kubectl.py:13-14`](../../backend/core/kubectl.py#L13-L14)、`Dockerfile:45-46`、`Makefile:65,85`、[`deploy/k8s/single-instance.yaml:58-72`](../../deploy/k8s/single-instance.yaml#L58-L72)、[`static/js/components/toolbox.js:2058-2060`](../../static/js/components/toolbox.js#L2058-L2060)、`api/arthas/exec:1114`、`api/toolbox/capabilities/<id>/execute`、[`static/js/app-ui.js:6819,6892,6906,7030`](../../static/js/app-ui.js#L6819)（前端集群管理页全链路回归，Q-06 配套）
- 决策记录：[§8.1](k8s-remote-operations-enhancement.md#81-q-01-决策方案-b零改-schema)/[§8.2](k8s-remote-operations-enhancement.md#82-q-01q-09-决策全量清单) 依据用户门禁决策回灌（主理人转达）；Q-09 为主理人裁定；本文未新增虚构文件行号。
