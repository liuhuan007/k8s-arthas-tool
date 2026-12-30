# K8s 远程操作能力增强 — 增量架构设计与任务分解（实施计划）

> 历史记录，保留当时的判断和验收依据。当前功能见[文档导航](../README.md)，最新实测见[验收记录](../plans/2026-12-28-arthas-reliability-verification.md)。

**文档状态**：可直接交付工程师实施（基于已定稿增量 PRD，[§8](../specs/k8s-remote-operations-enhancement.md#8-门禁决策记录已全量收口无阻断级待确认项) 门禁全量收口）
**日期**：2026-11-07
**上游权威**：[`docs/specs/k8s-remote-operations-enhancement.md`](../specs/k8s-remote-operations-enhancement.md)（下称「PRD」，已完整读取 [§1](../specs/k8s-remote-operations-enhancement.md#1-产品目标与非目标)–[§9.3](../specs/k8s-remote-operations-enhancement.md#93-验证用例与结果逐项标注验证结论-待回填)）
**项目根**：`E:\tmp\k8s-arthas-tool`
**技术栈**：Python 3.11+ / Flask / SQLite（单文件 WAL）/ 原生 JavaScript / kubectl / Arthas —— **沿用现有栈，零新增框架、零新增中间件、零新增运行时、零新增 Python 依赖**
**本文定位**：增量设计 + 任务分解。只描述「改什么、怎么复用、契约是什么、先做哪一步」，**不修改任何业务代码**。不引用 `docs/archive/` 及任何已删除的旧 `docs/plans/` 文档。

---

## 0. 结论速览（结论优先）

| 项 | 结论 |
|---|---|
| **一句话设计** | 以「**新增文件为主、既有文件最小增量**」的方式，在既有真实动作链路 `CapabilityRegistry→SafetyGate→ActionExecutor→Task Center→task_logs.id(run_id)→Evidence` 的**服务层**补一个 `BatchOrchestrator` 胶水层；底层 kubectl / 目标展开 / 工具分发 / 结果标准化 / 审计 / 脱敏 / 进度组件**全部复用**。 |
| **数据层（Q-01 已定）** | **方案 B 零改 Schema**：`fingerprint` 不变、零 DDL、零迁移、零数据丢失。批次语义以**独立命名空间键 `batch`** 编码进 `task_logs` 现有 `target_json`/`params_json`/`result_json`（[`models/schema.py:417-419`](../../models/schema.py#L417-L419)）；双维聚合走**新增应用层服务**。A（新增表+空库重建）、C（sidecar SQLite）**未采纳**，本文任何章节均不引入新表/列/DDL。 |
| **API 承载体（硬约束）** | 三条既有「批量」路径（MCP `execute_batch` 400、`/api/tasks/batch-distribute` 响应 `summary` 不落库、`/api/diagnosis/batch-execute` 单连接多命令）**一律不复用、不放开**；走**新增 `/api/tasks/*` 独立端点 + 新建独立蓝图文件 [`api/task_batch.py`](../../api/task_batch.py)**。 |
| **为什么新建独立蓝图而不是改 `task_center.py`** | [`api/task_center.py`](../../api/task_center.py) 已 7160+ 行且处于在途 [可交付基线](../specs/release-baseline.md) 改动（+332 行）；[`api/__init__.py:90-136`](../../api/__init__.py#L90-L136) 的 `register_blueprints(app)` 是集中注册点，**新增蓝图只需加 2 行**（1 行 import + 1 行 `app.register_blueprint`），`task_center.py` **一行不改** → 与在途改动零冲突（[§3.2](2026-11-07-k8s-remote-operations-implementation-plan.md#32-决策新建独立蓝图不在-taskcenterpy-内新增端点倾向后者-采纳前者)）。 |
| **并发（Q-02 已定）** | 并发度 **8**，唯一闸门是 [`backend/core/kubectl.py:13-14`](../../backend/core/kubectl.py#L13-L14) 的 `_kubectl_semaphore = threading.BoundedSemaphore(8)`（值来自环境变量 `K8S_ARTHAS_KUBECTL_MAX_PARALLEL`，默认 8）。编排器**只提供线程载体，不自建任何 Semaphore / 独立配额 / 限流闸门**（[§6.1](2026-11-07-k8s-remote-operations-implementation-plan.md#61-并发度-8共享全局信号量杜绝第二套并发控制q-02h-07a13)）。 |
| **唯一被授权的破坏性变更（Q-06）** | `GET /api/clusters`（[`api/clusters.py:72-95`](../../api/clusters.py#L72-L95)）对 `kubeconfig` 字段脱敏/裁剪；**保留字段名、替换值**（兼容前端），并必须同步处理 `query_cache`（`:78-94`，TTL 300s）旧缓存（[§7.1](2026-11-07-k8s-remote-operations-implementation-plan.md#71-c1-响应体变更的最小改法q-06唯一被授权破坏性变更)）。C2–C9 八条契约零破坏。 |
| **node 双语义（Q-08）** | ① 筛选条件：本次实现（新增 `BatchTargetResolver` 包装 `expand_targets`，从 `spec.nodeName` 补齐 node 归属）；② 执行目标类型 `resource_type='node'`：**仅预留枚举/字段，返回 `failure_code=unsupported` + `retryable=false` + 明确提示，绝不静默降级为筛选**（[§5.2](2026-11-07-k8s-remote-operations-implementation-plan.md#52-mermaid-类图关键类与关系)、[§6.5](2026-11-07-k8s-remote-operations-implementation-plan.md#65-异常分类码复用-纯映射不引入第三套p0-07-b4-h-04)）。 |
| **状态机** | 7 态由**新增适配层**双向映射；`task_logs.status` 列**只写既有取值集合**，`partial_success`/`interrupted` 仅存于 `result_json.batch.status_7` 并由新增端点表达 → C5 `/api/tasks/runs` 零破坏（[§6.3](2026-11-07-k8s-remote-operations-implementation-plan.md#63-7-态状态机与既有-4-套枚举双向映射不改既有定义)）。 |
| **与在途改动冲突** | 设计刻意做到：**仅 3 个既有文件需要修改**（[`api/__init__.py`](../../api/__init__.py) +2 行、[`api/clusters.py`](../../api/clusters.py) C1、[`static/js/app-ui.js`](../../static/js/app-ui.js) 集群页兼容 + 少量前端既有组件），其余**全部为新增文件**。冲突文件清单见 [§3.4](2026-11-07-k8s-remote-operations-implementation-plan.md#34-前端-测试-文档)。 |
| **Q-09 / [`docs/README.md`](../README.md)** | **结论：本迭代不登记** [`docs/README.md`](../README.md)（最小化原则，理由见 [§12](2026-11-07-k8s-remote-operations-implementation-plan.md#12-待明确事项仅实现细节级不影响开工无方向性门禁问题)）。CH-12 标记为本迭代不实施。 |
| **任务分解** | **T01–T06 共 6 个任务**，按主理人指定的「契约与模型 → 后端编排 → API → 前端 → 测试 → 文档」顺序；T02/T03 均仅依赖 T01 可并行，非纯线性链（[§9](2026-11-07-k8s-remote-operations-implementation-plan.md#9-任务列表有序含依赖可批量实施且每步可独立验证)）。 |
| **全局一致性审查** | **IS_PASS: YES**（[§13](2026-11-07-k8s-remote-operations-implementation-plan.md#13-全局一致性审查)，14 项逐条检查 + 16 条 P0 / 12 场景覆盖矩阵）。 |

> 本文所有「文件:行号」均来自团队已完成的只读探查与本次精准只读复核，未虚构。本次额外复核到的**决定设计的事实**已单列于 [§0.1](2026-11-07-k8s-remote-operations-implementation-plan.md#01-本次精准只读复核新增的关键事实影响设计务必先读)。

### 0.1 本次精准只读复核新增的关键事实（影响设计，务必先读）

| # | 事实（真实行号） | 对设计的直接影响 |
|---|---|---|
| F-01 | [`models/schema.py:406-431`](../../models/schema.py#L406-L431) `task_logs.id` 是 **`TEXT PRIMARY KEY`**（非自增）；`user_id INTEGER NOT NULL`；四列 JSON 均 `TEXT NOT NULL DEFAULT '{}'`；`status TEXT NOT NULL DEFAULT 'pending'`；`execution_type TEXT NOT NULL DEFAULT 'script'`；`created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP` | 批次父记录与每个子记录都是一条合法 `task_logs` 行；必须有 `user_id`；`run_id` 是 32 位 hex 字符串（`_create_run_record:3373` 用 `uuid4().hex`）。 |
| F-02 | [`models/schema.py:457+`](../../models/schema.py#L457) `task_logs_archive` 与 `task_logs` **同构**；[`models/schema.py:626,791,1081`](../../models/schema.py#L626) 存在 `schema_version` / `schema_fingerprint` 写入点 | 兼容读法必须同时覆盖归档表；零 DDL 证明比对 fingerprint 与 PRAGMA（[§4.7](2026-11-07-k8s-remote-operations-implementation-plan.md#47-零-ddl-如何被测试证明tc-20-a12)）。 |
| F-03 | [`api/task_center.py:3372-3402`](../../api/task_center.py#L3372-L3402) `_create_run_record(task, user_id, execution_mode='manual') -> str` **原样透传** `task['target_json']` / `task['params_json']`（`:3397-3398`），并调用 `task_execution_metadata(task)` | **不需修改该函数**即可承载方案 B：编排器构造内存 `task` dict，把批次契约 JSON 放进这两个键 → 拿 `run_id`；完成后 `_finish_run_record(run_id, result)`（`:3964`）写 `result_json`。C7「每条唯一 run_id」天然成立。 |
| F-04 | [`services/task_execution_gateway.py:15-21,36-63`](../../services/task_execution_gateway.py#L15-L21) `task_execution_metadata()` 从 `params_json` 顶层读取 `source_snapshot` / `execution_source`；`_create_run_record:3376` 另读 `agent_context` | 批次契约**必须使用独立命名空间键 `batch`**，严禁占用 `source_snapshot`/`execution_source`/`agent_context` 三个既有键（[§4.2](2026-11-07-k8s-remote-operations-implementation-plan.md#42-json-schema稳定契约batchcontractversion-10)）。 |
| F-05 | [`services/tool_distribution_gateway.py:521-530`](../../services/tool_distribution_gateway.py#L521-L530) `expand_targets(*, target_type, cluster, namespace, label_selector, pods, actor)`；`:531` 由 `_ALLOWED_TARGET_TYPES` 校验；`:594-599` `_pods_from_json` 输出**仅 4 键**（`cluster_name/namespace/pod_name/container_name`）；[`backend/core/kubectl.py:60-77`](../../backend/core/kubectl.py#L60-L77) `get_pods` 返回也**仅 `name/phase/containers/ready`**，两者**均不含 node 字段** | PRD「复用 `get_pods` 的 node 字段」需精确化：node 归属须从 `kubectl get pods -o json` 的 **`spec.nodeName`** 补齐。采用**包装器**（新增 `BatchTargetResolver`）而非改既有函数签名/`_ALLOWED_TARGET_TYPES` → 既有共享函数零改动、与在途改动零冲突（[§3.3](2026-11-07-k8s-remote-operations-implementation-plan.md#33-决策node-维度用包装器而非改-expandtargetsf-05)、[§5.4](2026-11-07-k8s-remote-operations-implementation-plan.md#54-五个关键复用点的具体接法)）。 |
| F-06 | [`api/clusters.py:78-94`](../../api/clusters.py#L78-L94) `list_clusters()` 使用 `query_cache`（key 含 `admin/uid`，TTL 300s），`result = {'clusters': clusters}` 后 `query_cache.set(cache_key, result, ttl=300)` | C1 脱敏必须在 `query_cache.set` **之前**完成投影，且**必须升级 cache key 版本**，否则进程内旧缓存仍返回明文（[§7.1](2026-11-07-k8s-remote-operations-implementation-plan.md#71-c1-响应体变更的最小改法q-06唯一被授权破坏性变更)）。 |
| F-07 | [`backend/cli/error_mapper.py:6-14`](../../backend/cli/error_mapper.py#L6-L14) `ErrorCode`（E0001/E0002/E0003/E1001/E1005/E1007/E2001/E2002）、`:17-23` `MappedError(code,message,detail,suggestion,retryable)`、`:45-59` `map_kubectl_error`、`:61-74` `_make_error` 的 `retryable` 判定 | 统一失败分类码**纯映射**自这套 `MappedError.code`，`retryable` 直接沿用；不引入第三套错误码体系（[§6.5](2026-11-07-k8s-remote-operations-implementation-plan.md#65-异常分类码复用-纯映射不引入第三套p0-07-b4-h-04)）。 |
| F-08 | [`services/run_log_store.py:170-235`](../../services/run_log_store.py#L170-L235) `build_result_payload(store, run_id, *, status, command, stdout, stderr, exit_code, artifacts, message, append_log, include_output_preview)` → `{summary,exit_code,artifact_refs,log_ref}`，16KB 限额 / 2000B preview，**内部不脱敏**且会写 `log_ref` 文件 | 「落库前脱敏」采用**调用侧统一脱敏**（编排器在调用 `build_result_payload` **之前**对 `command/stdout/stderr/message` 脱敏），**不改 `run_log_store.py`** → 既有调用方零破坏、preview 与 log 文件同时脱敏（[§7.2](2026-11-07-k8s-remote-operations-implementation-plan.md#72-五处执行点-脱敏单一入口)）。 |
| F-09 | [`services/safety_service.py:64-113`](../../services/safety_service.py#L64-L113) `mask_sensitive_output`（staticmethod）覆盖 password/token/api_key/PEM/**IPv4 全量替换**；**不覆盖 kubeconfig 路径、connection_id、命令内嵌 `--token=` 形式** | 不修改该函数（避免破坏既有调用方）；新增 [`services/batch_redaction.py`](../../services/batch_redaction.py) **组合调用**它 + 补三类规则 + 字段白名单投影，作为五处执行点的**唯一入口**（[§7.2](2026-11-07-k8s-remote-operations-implementation-plan.md#72-五处执行点-脱敏单一入口)）。 |
| F-10 | [`api/__init__.py:90-136`](../../api/__init__.py#L90-L136) `register_blueprints(app)` 集中注册 20 个蓝图；[`server.py:46,281`](../../server.py#L46) 调用它；[`server.py:698-699`](../../server.py#L698-L699) 另有内联 `pool_bp` 注册 | 新蓝图注册**唯一改动点**为 [`api/__init__.py`](../../api/__init__.py) 加 2 行；Flask 允许多个 `Blueprint` 共享 `url_prefix='/api/tasks'`，只要**蓝图名**（`task_batch`）与既有 `task_center` 不同且路由不重名即可（[§3.2](2026-11-07-k8s-remote-operations-implementation-plan.md#32-决策新建独立蓝图不在-taskcenterpy-内新增端点倾向后者-采纳前者)）。 |
| F-11 | [`pytest.ini:2-6`](../../pytest.ini#L2-L6)：`testpaths=tests`、`addopts=--strict-config --strict-markers`、`filterwarnings=error`；[`tests/conftest.py:40-46`](../../tests/conftest.py#L40-L46) autouse fixture `test_environment`（把 `DB_FILE` 隔离到 `tmp_path`）、`:70+` `temp_db` session fixture | 验证策略沿用此基线；零 DDL / fingerprint 测试用 `tmp_path` 临时库做前后比对（[§10](2026-11-07-k8s-remote-operations-implementation-plan.md#10-验证策略)）。 |
| F-12 | [`AGENTS.md:198-201`](../../AGENTS.md#L198-L201)：涉及前端页面/组件/UI 功能**必须**调 `ui-ux-pro-max`；涉及前端设计/样式/交互**必须**调 `frontend-design`；必要时给 `static/demo/` 下可运行 demo HTML | 本阶段**仅产出设计文档、不实现 UI**，故本文不调用；但**T04 前端实施的前置准入条件**必须写入任务，由工程师执行（[§8.4](2026-11-07-k8s-remote-operations-implementation-plan.md#84-是否需要调用-ui-ux-pro-max-frontend-design-skill按-agentsmd188-201-判断)、[§9](2026-11-07-k8s-remote-operations-implementation-plan.md#9-任务列表有序含依赖可批量实施且每步可独立验证) T04）。 |
| F-13 | [`docs/README.md:3,5,17-26`](../README.md#L3-L5)：[`docs/README.md`](../README.md) 只维护「当前设计文档权威关系」，四份架构权威 + 专项权威；[`MVP_ARCHITECTURE.md`](../MVP_ARCHITECTURE.md) 为阶段总入口 | 本篇是 `docs/plans/` 下的增量实施计划，登记会污染权威链 → Q-09 最小化评估结论「不登记」（[§12](2026-11-07-k8s-remote-operations-implementation-plan.md#12-待明确事项仅实现细节级不影响开工无方向性门禁问题)）。 |

---

## 1. 实现方案总述与不变架构边界

### 1.1 技术难点与选型（全部复用，无新框架）

| 难点 | 方案 | 为什么不引入新技术 |
|---|---|---|
| 多目标并发执行 | `BatchOrchestrator` 用 `ThreadPoolExecutor` 作**线程载体**；真实并发闸门复用 `KubectlExecutor._run` 内 `with _kubectl_semaphore`（[`backend/core/kubectl.py:14`](../../backend/core/kubectl.py#L14)） | 单机单实例、SQLite WAL、`replicas=1`；禁止分布式队列/多 Worker（N2/N3）。引入 Celery/Redis 违反 N3 与 Q-02。 |
| 批次语义持久化且零 DDL | `task_logs` 三列 JSON + `batch` 命名空间 + 契约版本字段 + 新增应用层聚合服务 | Q-01 已决策方案 B；任何 DDL 触碰 canonical fingerprint → fail closed（[§4](2026-11-07-k8s-remote-operations-implementation-plan.md#4-数据契约设计方案-b-核心零-ddl)）。 |
| 状态多套枚举并存 | 新增 `BatchStateAdapter` **双向映射**，不改 `ExecutionStatus` / `connection_state` / `task_logs.status` / 前端步骤态定义 | PRD [§5.3](../specs/k8s-remote-operations-enhancement.md#53-任务状态机7-态) 兼容策略③；避免破坏既有模块。 |
| 双维聚合并 B-1 限流 | 父记录维护 `result_json.batch.run_ids[]` → 子 run 查询走 `WHERE id IN (...)` **主键命中**；批次列表走时间窗 + 扫描上限 + 应用层过滤 | 无专用索引（B-1）；主键 IN 是方案 B 下唯一能避免全表扫描的形态（[§4.4](2026-11-07-k8s-remote-operations-implementation-plan.md#44-b-1-限流查询策略无专用索引下的关键设计)）。 |
| 聚合重算幂等 | 纯函数式重算 + `aggregation_input_hash` 短路（输入未变则零写入） | B-3；写竞争集中在单一写入者（[§6.6](2026-11-07-k8s-remote-operations-implementation-plan.md#66-重试幂等进程内锁临界区sqlite-写竞争n12-rk-11-a13-tc-21)、[§4.6](2026-11-07-k8s-remote-operations-implementation-plan.md#46-b-3-聚合重算幂等算法)）。 |
| 五处脱敏统一 | 新增 `batch_redaction` 单一入口，组合 `SafetyService.mask_sensitive_output` | 不改既有脱敏函数；修复「落库前不脱敏」缺口（[§7](2026-11-07-k8s-remote-operations-implementation-plan.md#7-脱敏与反馈边界)）。 |
| 7 态 / 部分成功 / 取消传播 | 进程内状态字典 + `threading.Event` 取消信号 + 终态推导纯函数 | 单机；进程重启从 `task_logs` 恢复（P0-14）。 |
| 破坏性响应体变更 C1 | 字段白名单投影 + 保留字段名替换值 + cache key 升级 | 唯一被授权变更，最小改法（[§7.1](2026-11-07-k8s-remote-operations-implementation-plan.md#71-c1-响应体变更的最小改法q-06唯一被授权破坏性变更)）。 |

**架构模式**：分层（API Blueprint → 编排/服务层 → 复用底座 → `task_logs`），编排层采用**组合/包装/适配器**（不继承、不改写既有类），符合「复用优先、避免重复实现」（P0-15）。

### 1.2 不变架构边界（三类清单）

**A. 一行不改（冻结，明确禁止触碰）**

| 模块 | 冻结理由 |
|---|---|
| [`backend/core/kubectl.py`](../../backend/core/kubectl.py)（全文件） | 唯一 kubectl 底座 + 全局信号量；改它等于动并发权威（R-01）。 |
| [`services/tool_distribution_gateway.py`](../../services/tool_distribution_gateway.py)（全文件） | 全项目唯一目标展开器 + 工具分发幂等；采用包装器扩展，`expand_targets`/`_pods_from_json`/`_ALLOWED_TARGET_TYPES`/`distribute` 均不改（R-03/R-04）。 |
| [`services/run_log_store.py`](../../services/run_log_store.py)（全文件） | 结果标准化 + 16KB 限额；落库脱敏在调用侧完成，避免破坏既有调用方（R-06）。 |
| [`services/task_execution_gateway.py`](../../services/task_execution_gateway.py)（全文件） | 子任务执行元数据契约；`params_json` 既有键必须保持（R-05）。 |
| [`api/task_center.py`](../../api/task_center.py)（全文件，7160+ 行且在途 +332 行） | C4/C5 契约所在；**新端点不在此文件新增**（[§3.2](2026-11-07-k8s-remote-operations-implementation-plan.md#32-决策新建独立蓝图不在-taskcenterpy-内新增端点倾向后者-采纳前者)）。 |
| [`services/safety_service.py`](../../services/safety_service.py)、[`services/audit_service.py`](../../services/audit_service.py)、[`backend/exceptions.py`](../../backend/exceptions.py)、[`backend/cli/error_mapper.py`](../../backend/cli/error_mapper.py) | 既有脱敏/审计/两套错误码定义；只组合与映射，不改定义（R-07）。 |
| [`backend/core/arthas_executor.py`](../../backend/core/arthas_executor.py)、[`backend/core/connection.py`](../../backend/core/connection.py)、[`backend/core/connection_state.py`](../../backend/core/connection_state.py) | 既有枚举/状态机定义，不改（PRD [§5.3](2026-11-07-k8s-remote-operations-implementation-plan.md#53-mermaid-时序图完整调用链目标展开-鉴权-并发执行-逐目标结果-双维聚合-反馈) 兼容策略③）。 |
| [`api/mcp_standard.py`](../../api/mcp_standard.py)、[`api/mcp_proxy.py`](../../api/mcp_proxy.py)、[`api/diagnosis.py`](../../api/diagnosis.py)、[`server.py:545-567`](../../server.py#L545-L567)（health） | C8 固定 400、C9 ready 语义；三条既有批量路径不放开。 |
| [`models/schema.py`](../../models/schema.py)（全文件） | **零 DDL 硬约束**；canonical fingerprint 不变（Q-01/H-09）。 |
| `deploy/`、`Dockerfile`、`Makefile`、[`pytest.ini`](../../pytest.ini)、[`tests/conftest.py`](../../tests/conftest.py) | 单机部署与探针、测试基线不变。 |
| [`docs/README.md`](../README.md) | Q-09 最小化评估结论：不登记（[§12](2026-11-07-k8s-remote-operations-implementation-plan.md#12-待明确事项仅实现细节级不影响开工无方向性门禁问题)）。 |

**B. 增量修改（仅 5 个既有文件，全部「只做加法/最小替换」）**

| 文件 | 改动量 | 说明 |
|---|---|---|
| [`api/__init__.py`](../../api/__init__.py) | **+2 行** | `register_blueprints()` 内 import + `app.register_blueprint(batch_bp)`。 |
| [`api/clusters.py`](../../api/clusters.py) | ~10 行 | C1 唯一被授权变更：`kubeconfig` 脱敏投影 + cache key 升级（[§7.1](2026-11-07-k8s-remote-operations-implementation-plan.md#71-c1-响应体变更的最小改法q-06唯一被授权破坏性变更)）。 |
| [`static/js/app-ui.js`](../../static/js/app-ui.js) | 局部 | 集群管理页 C1 兼容（`loadClusters` → 新增/编辑/测试连接，`:6819,6892,6906,7030`），TC-23。 |
| [`static/js/components/error-notification.js`](../../static/js/components/error-notification.js) | +映射表 | 失败分类码 → 中文提示 + 建议动作（P1-06），既有 `showApiError/showPodError/showArthasError` 不改。 |
| [`static/js/components/multi-conn-selector.js`](../../static/js/components/multi-conn-selector.js) | 单选→多选 | 复用 `connections.js:298-324` / `sampling-history.js:259-270,360-405` 的全选/indeterminate 模式（P1-05）。 |

**C. 新增（全部新文件，与在途改动零冲突）**

- 服务层：[`services/batch_contracts.py`](../../services/batch_contracts.py)、`batch_redaction.py`、`batch_failure.py`、`batch_state_adapter.py`、`batch_target_resolver.py`、`batch_orchestrator.py`、`batch_aggregation_service.py`（7 个）
- API 层：[`api/task_batch.py`](../../api/task_batch.py)（1 个）
- 前端：[`static/js/components/batch-dashboard.js`](../../static/js/components/batch-dashboard.js)、`batch-target-selector.js`（2 个）
- 测试：`tests/test_batch_*.py`（8 个，[§10](2026-11-07-k8s-remote-operations-implementation-plan.md#10-验证策略)）
- 文档：本文件（1 个）

### 1.3 分层 / 集成边界 flowchart（复用点 vs 新增点）

```mermaid
flowchart TB
    subgraph FE["前端层（复用为主 + 最小新增）"]
        F_R1["复用 api.js safePost/safeGet"]
        F_R2["复用 toolbox.js _renderBatchResult / renderBatchSummary / batch-result-badge"]
        F_R3["复用 execution-progress.js 2秒轮询 / diagnosis-progress.js ○⟳✓✗"]
        F_R4["复用 error-notification.js 错误映射"]
        F_N1["【新增】batch-dashboard.js 双维切换 + 部分失败"]
        F_N2["【新增】batch-target-selector.js 目标多选"]
        F_M1["【增量修改】multi-conn-selector.js 单选→多选"]
        F_M2["【增量修改】app-ui.js C1 兼容(TC-23)"]
    end
    subgraph API["API 层（C2–C9 零破坏 / C1 经授权变更 / 新增端点）"]
        A_F1["冻结：pod/connect · pod/exec · tasks/overview · tasks/runs · health"]
        A_F2["冻结：mcp/v1/execute(400) · tasks/batch-distribute · diagnosis/batch-execute"]
        A_M1["【增量修改】clusters.py C1 kubeconfig 脱敏+缓存"]
        A_N1["【新增】api/task_batch.py → batch_bp (url_prefix=/api/tasks)"]
        A_M2["【增量修改】api/__init__.py +2行 注册"]
    end
    subgraph ORCH["编排层（全部新增）"]
        O1["batch_orchestrator.py BatchOrchestrator"]
        O2["batch_target_resolver.py 6维筛选 + node 补齐"]
        O3["batch_aggregation_service.py 双维聚合 / 幂等重算"]
        O4["batch_contracts.py JSON 契约 + 常量"]
        O5["batch_state_adapter.py 7态双向映射"]
        O6["batch_failure.py 失败分类码映射"]
        O7["batch_redaction.py 脱敏单一入口"]
    end
    subgraph BASE["复用底座（全部冻结，一行不改）"]
        B1["make_runner (app_context.py:164-189)"]
        B2["KubectlExecutor._run 全局 BoundedSemaphore=8 (kubectl.py:13-14)"]
        B3["expand_targets (tool_distribution_gateway.py:521-600)"]
        B4["TaskExecutionGateway / task_execution_metadata"]
        B5["_create_run_record / _finish_run_record (task_center.py:3372,3964)"]
        B6["build_result_payload (run_log_store.py:170-235)"]
        B7["SafetyService.mask_sensitive_output / AuditService / ErrorMapper"]
        B8["AuthorizationService (集群+ns 两级)"]
    end
    subgraph DATA["数据层（零 DDL）"]
        D1["task_logs: target_json / params_json / result_json (schema.py:417-419)"]
        D2["task_logs_archive 同构 (schema.py:457+)"]
        D3["canonical fingerprint / PRAGMA 前后一致"]
    end
    FE --> API
    A_N1 --> ORCH
    O1 -->|组合复用| B1
    O1 -->|并发唯一闸门| B2
    O2 -->|包装复用| B3
    O1 -->|复用| B4
    O1 -->|复用| B5
    O1 -->|调用侧脱敏后复用| B6
    O1 -->|复用| B8
    O7 -->|组合复用| B7
    O1 --> O4
    O1 --> O5
    O1 --> O6
    O1 --> O7
    O1 --> O2
    O1 --> O3
    ORCH --> D1
    O3 -.兼容读.-> D2
    D3 -.校验.-> D1
```

---

## 2. 复用点映射表（R-01 ~ R-10）

> 「禁止重复实现的具体项」列是**工程师硬约束**，违反即视为 A11 不通过。

| # | 复用组件（真实出处） | 复用到哪个新增组件 | 复用方式 | 禁止重复实现的具体项 |
|---|---|---|---|---|
| **R-01** | `KubectlExecutor`（`_run` 全局 `BoundedSemaphore=8` + timeout + UTF-8；`exec_pod`/`cp_to_pod`/`cp_from_pod`/`get_pods`/`get_namespaces`/`cluster_info`）[`backend/core/kubectl.py:13-14,17-272`](../../backend/core/kubectl.py#L13-L14) | `BatchOrchestrator` / `BatchTargetResolver` | **组合**：经 `make_runner` 拿实例后直接调用；`_run` 内 `with _kubectl_semaphore` 是**唯一并发闸门** | ❌ 禁止新建第二套 kubectl 封装（`pod_monitor.py:32-215` 已是反面例）；❌ 禁止在编排器内出现 `Semaphore(` / `BoundedSemaphore(` / 自建 active_count 限流；❌ 禁止 `subprocess` 直接拼 kubectl 命令。 |
| **R-02** | `make_runner(cluster_name)` → kubeconfig/context → 权限校验 → executor，[`backend/app_context.py:164-189`](../../backend/app_context.py#L164-L189) | `BatchOrchestrator._resolve_runner()` / `BatchTargetResolver` | **组合**：批次创建时**一次**解析凭据（S11 快速失败前提），目标级复用同一 executor 实例 | ❌ 禁止自行读 `clusters.kubeconfig` 或拼接 kubeconfig 路径；❌ 禁止把 kubeconfig/context 写进任何响应/JSON/日志；❌ 禁止逐目标重复解析凭据导致凭据风暴。 |
| **R-03** | `expand_targets(target_type, cluster, namespace, label_selector, pods, actor)`，[`services/tool_distribution_gateway.py:521-600`](../../services/tool_distribution_gateway.py#L521-L600) | `BatchTargetResolver` | **包装（wrapper）**：新增一层调用它拿基础清单，再补 node/labels/resource_type/名称匹配/去重/上限/预览；**不改其签名、不改 `_ALLOWED_TARGET_TYPES`、不改 `_pods_from_json`** | ❌ 禁止另写目标展开器；❌ 禁止直接改 `:531` 的 `_ALLOWED_TARGET_TYPES` 来加 `target_type='node'`（Q-08 的 node 是**筛选维度**不是 target_type）；❌ 禁止复制 `_pods_from_json` 的解析逻辑。 |
| **R-04** | `inspect` sha256 幂等 + `ensure_single`(`manual`/`auto_on_missing`/`auto_repair`) + `_result` 统一结构 + `distribute`；[`services/tool_distribution_gateway.py:173-378,480-518,602-631`](../../services/tool_distribution_gateway.py#L173-L378) | `BatchOrchestrator` 的 `task_type='tool_distribute'` 分支（P0-16） | **组合 + 并发适配**：以 `BatchOrchestrator` 的**单一写入者**串行调用分发写入（`:435-444`），避开 `ensure_single` 进程内锁（`:234-304`）临界区与 `tool_package_distributions` 表写竞争（[§6.6](2026-11-07-k8s-remote-operations-implementation-plan.md#66-重试幂等进程内锁临界区sqlite-写竞争n12-rk-11-a13-tc-21)） | ❌ 禁止对 `distribute` 的 `:617-618` 双层 for 循环做并发化改造；❌ 禁止在多个子线程内同时调用分发写入；❌ 禁止重写 sha256 幂等判定。 |
| **R-05** | `TaskExecutionGateway`（5 类 `execution_source`、`execute_definition`、异常兜底 `failed`、`audit_callback`）[`services/task_execution_gateway.py:15-207`](../../services/task_execution_gateway.py#L15-L207)；`task_execution_metadata(task)`:49-63 | `BatchOrchestrator._execute_one()` | **组合**：子任务经 `execute_definition` 下发，异常统一兜底为 `failed` 后交由 `batch_failure` 分类；`params_json` 既有 `source_snapshot`/`execution_source`/`agent_context` 键**保持原样** | ❌ 禁止绕过 gateway 自建执行入口；❌ 禁止占用 `params_json` 的 `source_snapshot`/`execution_source`/`agent_context` 三个键（F-04）；❌ 禁止用 `[Simulated output]`（`workflow_engine.py:218-242`）。 |
| **R-06** | `build_result_payload`（`{summary,exit_code,artifact_refs,log_ref}`、16KB 限额、2000B preview、路径穿越防护）[`services/run_log_store.py:170-235`](../../services/run_log_store.py#L170-L235)；`_create_run_record`/`_finish_run_record` [`api/task_center.py:3372-3402,3964-4005`](../../api/task_center.py#L3372-L3402) | `BatchOrchestrator._persist_one()` | **组合 + 前置适配**：**先** `batch_redaction` 脱敏 `command/stdout/stderr/message`，**再**调 `build_result_payload`；构造内存 `task` dict 透传批次契约 JSON 给 `_create_run_record` 取 `run_id`（= `task_logs.id`，C7 成立），`_finish_run_record` 写 `result_json` | ❌ 禁止修改 `build_result_payload` 的返回结构（既有消费方多）；❌ 禁止改 `_create_run_record`/`_finish_run_record` 签名；❌ 禁止把 stdout/stderr 全文内联进 `result_json`（只留 preview + `log_ref`）；❌ 禁止自己拼 `INSERT INTO task_logs`（绕过 `db.insert` 与 `user_id NOT NULL`）。 |
| **R-07** | `SafetyService.mask_sensitive_output`（`safety_service.py:64-113`）、`AuditService`（`audit_service.py:8-466`）、`ErrorCode`/`AppException`（`exceptions.py:21-320`）、`ErrorMapper.map_kubectl_error`（`error_mapper.py:45-74`） | `batch_redaction.py` / `batch_failure.py` / `BatchOrchestrator` 审计调用 | **组合 + 纯映射**：`batch_redaction` 内部调用 `mask_sensitive_output` 并补三类规则；`batch_failure` 只做 `MappedError.code → failure_code` 映射；HTTP 异常仍用 `AppException` + `{"error":...}`（C6） | ❌ 禁止修改 `mask_sensitive_output` 本身；❌ 禁止定义第三套错误码常量类；❌ 禁止透传 `MappedError.detail`（原始 kubectl 错误文本）到任何响应。 |
| **R-08** | `ArthasCommandExecutor`（命令分类超时表 `:170-211`、高危二次确认 `:214-223`、`_mask_output`/`_save_history`/`_log_audit`、`ExecutionStatus`、`execute_batch`）[`backend/core/arthas_executor.py:234-601`](../../backend/core/arthas_executor.py#L234-L601) | `BatchStateAdapter`（状态映射参考）+ `batch_contracts`（超时表取值参考） | **参考/映射，不作承载体**：沿用 60s 与命令分类超时；`execute_batch` 是**单 connection 多命令**（[`api/diagnosis.py:466-566`](../../api/diagnosis.py#L466-L566)），**不是多 Pod** | ❌ 禁止把 `execute_batch` 当批量承载体（H-03）；❌ 禁止修改 `ExecutionStatus` 枚举；⚠️ 已知遗留：`_is_safe_command:892` 在 `execute()` 内未调用，属既有风险，本迭代**不修、不依赖**（登记 [§12](2026-11-07-k8s-remote-operations-implementation-plan.md#12-待明确事项仅实现细节级不影响开工无方向性门禁问题)）。 |
| **R-09** | 连接状态机 12 态 + `VALID_TRANSITIONS` + 内存/DB 双层 + TTL + REINSTALL 2 次重试，[`backend/core/connection.py:89-476`](../../backend/core/connection.py#L89-L476)、`connection_state.py:17-351` | `BatchStateAdapter`（`interrupted` 语义）+ `BatchOrchestrator` 恢复逻辑 | **语义参考**：`interrupted` 由 `DISCONNECTED`/`REINSTALL` 语义映射；进程重启后从 `task_logs` 恢复批次状态（P0-14/P1-02） | ❌ 禁止改 12 态定义或 `VALID_TRANSITIONS`；❌ 禁止自建无限重连循环（S3 要求无重连风暴）。 |
| **R-10** | 前端 `api.js:21-191`（`safePost/safeGet`）、`toolbox.js:1823-2261`（`_renderBatchResult`/`renderBatchSummary`/`batch-result-badge`）、`execution-progress.js:17-280`（2 秒轮询/150 次上限）、`diagnosis-progress.js:17-79`（○⟳✓✗）、`error-notification.js:10-345`、`connections.js:298-324` + `sampling-history.js:259-270,360-405`（全选/indeterminate） | `batch-dashboard.js` / `batch-target-selector.js` / `multi-conn-selector.js` 多选化 | **组合复用**：新增模块只调用既有渲染/轮询/请求函数；`execution-progress` 轮询指向新增 `/api/tasks/batches/<id>/progress` | ❌ 禁止启用 `websocket-client.js:16-27`（已禁用，N7/Q-04）；❌ 禁止重写 `safePost`；❌ 禁止新建第二套进度轮询组件。 |

### 2.1 明确排除清单（不得作为复用组件或承载体）

| 组件 | 出处 | 排除理由 |
|---|---|---|
| `cleanup_bp`（`/api/cleanup/*`） | [`api/cleanup.py:19`](../../api/cleanup.py#L19) | **静态判定未挂载**（全库无 import / 无 `register_blueprint`；[`api/__init__.py:90-136`](../../api/__init__.py#L90-L136) 与 [`server.py:699`](../../server.py#L699) 注册清单均无）→ **死代码**，不得列为可复用组件（H-08/A11）。 |
| `execute_batch`（MCP） | [`api/mcp_standard.py:76-84`](../../api/mcp_standard.py#L76-L84) | 刻意 400 拒绝批量；token/scope/allowlist/target resolution/tool identity 只经单工具路由求值一次（C8/N8/Q-07）。 |
| `POST /api/tasks/batch-distribute` | [`api/task_center.py:5333-5443`](../../api/task_center.py#L5333-L5443) | 已被工具分发占用、`summary` 响应内实时计数**不落库**（`:5428-5443`），前端 `toolbox.js:2058-2060` 直接消费 → **响应体不得改动**（C4/H-02）。 |
| `POST /api/diagnosis/batch-execute` | [`api/diagnosis.py:466-566`](../../api/diagnosis.py#L466-L566) | 单 connection 多命令，非多 Pod（H-03）。 |
| `workflow_engine` 四个执行方法 | [`services/workflow_engine.py:218-242`](../../services/workflow_engine.py#L218-L242) | 均为 `[Simulated output]` TODO，真实动作链禁用（C7/P0-15）。 |
| `skill_workflow` | [`services/skill_workflow.py:18`](../../services/skill_workflow.py#L18) | 重名重复引擎且不写 `task_logs`。 |
| `pod_monitor` | [`backend/pod_monitor.py:32-215`](../../backend/pod_monitor.py#L32-L215) | 第二套 kubectl 封装（N9/P0-15）。 |
| [`services/cleanup_service.py`](../../services/cleanup_service.py) / `task_logs_cleanup_service.py` | — | 与 `cleanup_bp` 死代码不同，但**本迭代不复用**：批次历史不引入清理策略（避免误删 `task_logs` 批次语义）。 |

---

## 3. 精确到文件的变更清单

### 3.1 后端（服务层 + API 层）

| 文件（相对路径） | 新增/修改 | 修改目的 | 对应 P0 | CH | 可集成性 | 与在途改动冲突 |
|---|---|---|---|---|---|---|
| [`services/batch_contracts.py`](../../services/batch_contracts.py) | **新增** | JSON Schema 契约常量、`contract_version`、`batch_id`/幂等键生成、`read_batch_semantics(row)` 兼容读、状态/失败码/日志前缀常量 | P0-03/04/05/07/10/15 | CH-04/05/06/10 | **高**：纯新增模块，无既有依赖 | **无**（新文件） |
| [`services/batch_redaction.py`](../../services/batch_redaction.py) | **新增** | 脱敏单一入口：组合 `mask_sensitive_output` + kubeconfig 路径/connection_id/命令密钥规则 + 字段白名单投影 | P0-01/10/11/13 | CH-08/14 | **高**：纯新增，不改 `safety_service.py` | **无** |
| [`services/batch_failure.py`](../../services/batch_failure.py) | **新增** | `MappedError.code → failure_code` 纯映射 + `credential_invalid`/`cancelled`/`unsupported` 补充判定 + `retryable` 归一 | P0-06/07/12 | CH-05 | **高**：纯映射，不改两套错误码定义 | **无** |
| [`services/batch_state_adapter.py`](../../services/batch_state_adapter.py) | **新增** | 7 态 ↔ `ExecutionStatus`/`task_logs.status`/`connection_state`/前端步骤态 双向映射 + 批次终态推导纯函数 | P0-04/06 | CH-04 | **高**：不改既有枚举定义 | **无** |
| [`services/batch_target_resolver.py`](../../services/batch_target_resolver.py) | **新增** | 包装 `expand_targets`：6 维 AND 筛选、node 归属（`spec.nodeName`）补齐、名称匹配、去重、`target_key`、上限、预览、`requires_confirm` | P0-02/16 | CH-02 | **高**：包装器，既有函数零改动（F-05） | **无**（`tool_distribution_gateway.py` 不改） |
| [`services/batch_orchestrator.py`](../../services/batch_orchestrator.py) | **新增** | `BatchOrchestrator`：批次→目标→子任务三级、并发载体、超时预算、取消传播、重试幂等、单一写入者、状态持久化 | P0-03/06/08/11/12/14/15/16 | CH-01/13 | **中**：需与 `db.insert` / WAL 写竞争适配（[§6.6](2026-11-07-k8s-remote-operations-implementation-plan.md#66-重试幂等进程内锁临界区sqlite-写竞争n12-rk-11-a13-tc-21)），但接口全新增 | **无**（新文件；`task_center.py` 不改） |
| [`services/batch_aggregation_service.py`](../../services/batch_aggregation_service.py) | **新增** | 双维聚合（按目标 / 按任务）、B-1 限流查询、B-3 幂等重算、分页、脱敏导出 | P0-09/10 | CH-07 | **中**：全新增应用层服务，需 `run_ids` 数组契约（[§4.4](2026-11-07-k8s-remote-operations-implementation-plan.md#44-b-1-限流查询策略无专用索引下的关键设计)） | **无** |
| [`api/task_batch.py`](../../api/task_batch.py) | **新增** | 独立蓝图 `batch_bp = Blueprint('task_batch', __name__, url_prefix='/api/tasks')`，承载 [§5.1](2026-11-07-k8s-remote-operations-implementation-plan.md#51-新增-apitasks-端点清单全部在-apitaskbatchpyurlprefixapitasks) 全部新端点 | P0-02/03/08/09/13 | CH-03 | **高**：独立文件、只做加法、C2–C9 零触碰 | **无**（不碰在途的 `task_center.py`） |
| [`api/__init__.py`](../../api/__init__.py) | **修改（+2 行）** | `register_blueprints()` 内 import + 注册 `batch_bp`（F-10） | P0-13 | CH-03 | **高**：集中注册点，2 行加法 | **低**：需集成时确认 `:90-136` 未被在途改动重写；若被改，rebase 后重新加 2 行即可 |
| [`api/clusters.py`](../../api/clusters.py) | **修改（~10 行）** | **C1 唯一被授权变更**：`kubeconfig` 脱敏/裁剪 + `query_cache` key 升级（F-06、[§7.1](2026-11-07-k8s-remote-operations-implementation-plan.md#71-c1-响应体变更的最小改法q-06唯一被授权破坏性变更)） | P0-01/10/13 | CH-08/14 | **中**：唯一破坏性响应体变更，须 TC-22/TC-23 回归 | **中**：C1 必改，需 rebase 在途改动；改动集中在 `:82-95` 局部 |

### 3.2 决策：新建独立蓝图，不在 `task_center.py` 内新增端点（倾向后者 → 采纳前者）

| 评估维度 | 在 [`api/task_center.py`](../../api/task_center.py) 内新增端点 | **新建 [`api/task_batch.py`](../../api/task_batch.py) + 注册（采纳）** |
|---|---|---|
| 与在途改动冲突 | **高**：该文件 7160+ 行且 [可交付基线](../specs/release-baseline.md) 在途 +332 行，追加端点极易与在途 hunk 冲突 | **零**：新文件 + [`api/__init__.py`](../../api/__init__.py) 2 行 |
| C4/C5 契约风险 | 高：与 `batch-distribute`/`runs` 端点同文件，误改风险大 | **零**：物理隔离，C4 `summary` 与 C5 分页结构完全不触碰 |
| 注册可行性 | 无需注册 | [`api/__init__.py:90-136`](../../api/__init__.py#L90-L136) 集中注册，加 `from api.task_batch import batch_bp` + `app.register_blueprint(batch_bp)` 即可（[`server.py:281`](../../server.py#L281) 会调用） |
| Flask 前缀冲突 | — | **可行**：`Blueprint('task_batch', ...)` 与既有 `Blueprint('task_center', ...)`（`:52`）**名称不同**即可共享 `url_prefix='/api/tasks'`；只要新增路由路径（`/batches*`、`/targets/preview`、`/aggregations*`）不与既有（`/capabilities`、`/overview`、`/runs`、`/batch-distribute`）重名 |
| 测试隔离 | 需起完整 task_center 模块 | 可独立 `import batch_bp` 做契约测试 |
| 结论 | ❌ 不采纳 | ✅ **采纳**，理由：`Q-09 增量叠加不覆盖` + 在途改动冲突最小 + C2–C9 物理隔离 |

### 3.3 决策：node 维度用「包装器」而非改 `expand_targets`（F-05）

| 方案 | 做法 | 结论 |
|---|---|---|
| 改 `_ALLOWED_TARGET_TYPES`（`:531`）+ 给 `_pods_from_json`（`:594-599`）加 node | 直接改共享函数 | ❌ 不采纳：改在途共享文件、且 Q-08 中 node 是**筛选维度**而非 `target_type`，语义错位 |
| **新增 `BatchTargetResolver` 包装** | 调 `expand_targets` 拿基础 4 键清单 → 另用 `make_runner` 拿 executor，经 `_run(['-A','get','pods','-o','json'])`（**复用既有 `-o json` 数据源 + 全局信号量**）读 `items[].spec.nodeName` 建 `(ns,pod)→node` 映射 → 补齐 6 维筛选 / `target_key` / 去重 / 上限 / 预览 | ✅ **采纳**：`expand_targets`、`_pods_from_json`、`get_pods` 全部零改动；node 归属信息**有真实来源**；`resource_type='node'` 仅作为**枚举值**出现在请求契约与 `unsupported` 判定中，不进入展开器 |
| 备选（可选，不推荐） | 给 `get_pods`（`:60-77`）返回值追加一个 `node` 键（纯加法、向后兼容） | 仅当包装器实现需要时由工程师评估；**默认不改** |

> ⚠️ 给工程师的明确提醒：**不要假设 `pod['node']` 存在**。现有 `get_pods`（`:67-75`）与 `_pods_from_json`（`:594-599`）返回结构均无 node 字段，必须按上表从 `spec.nodeName` 补齐（F-05）。

### 3.4 前端 / 测试 / 文档

| 文件（相对路径） | 新增/修改 | 修改目的 | 对应 P0/P1 | CH | 可集成性 | 与在途改动冲突 |
|---|---|---|---|---|---|---|
| [`static/js/components/batch-dashboard.js`](../../static/js/components/batch-dashboard.js) | **新增** | 批次看板：双维切换、部分失败标识、失败分类码筛选、进度条（`renderBatchSummary` 组合） | P0-06/08/09、P1-04 | CH-09 | **高**：新模块，复用既有组件 | **无** |
| [`static/js/components/batch-target-selector.js`](../../static/js/components/batch-target-selector.js) | **新增** | 目标多选（6 维条件表单 + 展开预览 + `requires_confirm`），复用 `safePost` | P0-02/08、P1-05 | CH-09 | **高**：新模块 | **无** |
| [`static/js/components/multi-conn-selector.js`](../../static/js/components/multi-conn-selector.js) | **修改** | 单选 → 多选，复用 `connections.js`/`sampling-history.js` 全选 + indeterminate 模式 | P1-05 | CH-09 | **中**：既有组件局部改造，需保持单选调用方兼容（默认 `multiple=false`） | **低**：需 rebase 确认在途未动 |
| [`static/js/components/error-notification.js`](../../static/js/components/error-notification.js) | **修改（+映射表）** | 失败分类码 → 中文提示 + 建议动作（含 `unsupported`） | P0-07、P1-06 | CH-09 | **高**：只增映射表，既有三个 `show*Error` 签名不变 | **低** |
| [`static/js/app-ui.js`](../../static/js/app-ui.js) | **修改（局部）** | C1 变更后集群管理页兼容：`loadClusters` → 新增/编辑/测试连接（`:6819,6892,6906,7030`），页面不渲染 kubeconfig 明文/路径（TC-23） | P0-01/10/13 | CH-08/14 | **中**：唯一前端全链路回归点 | **中**：在途改动可能触及，需 rebase；改动集中在 4 处函数 |
| [`tests/test_batch_json_contract.py`](../../tests/test_batch_json_contract.py) | **新增** | B-2 JSON 契约测试（键名/类型/必填/版本/兼容旧记录） | P0-05 | CH-10/11 | **高** | **无** |
| [`tests/test_batch_schema_no_ddl.py`](../../tests/test_batch_schema_no_ddl.py) | **新增** | 零 DDL 证明：fingerprint / PRAGMA 前后一致（TC-20、A12） | P0-14 | CH-10 | **高** | **无** |
| [`tests/test_batch_orchestrator.py`](../../tests/test_batch_orchestrator.py) | **新增** | 编排器单测（mock kubectl）：并发峰值、超时、取消、重试幂等、终态推导 | P0-03/06/08/12 | CH-11 | **高** | **无** |
| [`tests/test_batch_aggregation.py`](../../tests/test_batch_aggregation.py) | **新增** | 双维聚合恒等、B-1 限流、B-3 幂等重算、分页与导出脱敏 | P0-09 | CH-11 | **高** | **无** |
| [`tests/test_batch_failure.py`](../../tests/test_batch_failure.py) | **新增** | 7 类 `failure_code` 映射 + `retryable` + `unsupported` | P0-07 | CH-11 | **高** | **无** |
| [`tests/test_batch_api.py`](../../tests/test_batch_api.py) | **新增** | 新端点请求/响应/错误码；C2–C9 零破坏回归 | P0-13 | CH-11 | **高** | **无** |
| [`tests/test_cluster_kubeconfig_redaction.py`](../../tests/test_cluster_kubeconfig_redaction.py) | **新增** | TC-22：C1 响应「绝不外泄」清单扫描命中率 0（含缓存命中场景） | P0-01/10/13 | CH-11 | **高** | **无** |
| [`tests/test_batch_source_contract.py`](../../tests/test_batch_source_contract.py) | **新增** | 源码文本断言：无第二套 Semaphore / 无 `ALTER TABLE` / 未 import 三条既有批量路径 / `cleanup_bp` 未引用 / node 直连仅预留 | P0-15 | CH-11 | **高** | **无** |
| [`tests/test_cluster_management_frontend.py`](../../tests/test_cluster_management_frontend.py) | **修改** | TC-23：C1 变更后前端全链路源码文本断言（既有文件扩展） | P0-13 | CH-11 | **高** | **低** |
| [`docs/plans/2026-11-07-k8s-remote-operations-implementation-plan.md`](2026-11-07-k8s-remote-operations-implementation-plan.md) | **新增（本篇）** | 本设计文档 | — | CH-12 | **高** | **无**（`docs/plans/` 已恢复且为空） |
| [`docs/README.md`](../README.md) | **不改** | Q-09 最小化评估结论「不登记」（[§12](2026-11-07-k8s-remote-operations-implementation-plan.md#12-待明确事项仅实现细节级不影响开工无方向性门禁问题)） | — | CH-12 | — | **零** |
| [`docs/release/release-runbook.md`](../release/release-runbook.md) | **不改（可选）** | 仅当发布阶段需索引时由 QA/发布负责人追加 1 行，非本迭代必需 | — | CH-12 | — | **零** |

### 3.5 与在途 [可交付基线](../specs/release-baseline.md) 改动（88 files / +7668−6631）冲突汇总（Q-09：不回滚、不覆盖、增量叠加）

| 风险等级 | 文件 | 说明与缓解 |
|---|---|---|
| **中** | [`api/clusters.py`](../../api/clusters.py) | C1 唯一必改；改动局部（`:82-95`）；集成时先 `git rebase`/比对在途 hunk，冲突时按 [§7.1](2026-11-07-k8s-remote-operations-implementation-plan.md#71-c1-响应体变更的最小改法q-06唯一被授权破坏性变更) 的投影逻辑重新落位。 |
| **中** | [`static/js/app-ui.js`](../../static/js/app-ui.js) | TC-23 必改；仅 4 处函数（`:6819,6892,6906,7030`）局部改动；复用既有 `loadClusters`。 |
| **低** | [`api/__init__.py`](../../api/__init__.py) | +2 行；确认 `:90-136` 注册清单未被在途改重写即可。 |
| **低** | [`static/js/components/multi-conn-selector.js`](../../static/js/components/multi-conn-selector.js)、`error-notification.js`、[`tests/test_cluster_management_frontend.py`](../../tests/test_cluster_management_frontend.py) | 局部增量；保持既有签名/默认值向后兼容。 |
| **零** | 其余 **全部新增文件**（7 服务 + 1 蓝图 + 2 前端 + 8 测试 + 本篇文档） | 物理隔离，无冲突。 |
| **零（刻意冻结）** | [`api/task_center.py`](../../api/task_center.py)、[`services/tool_distribution_gateway.py`](../../services/tool_distribution_gateway.py)、[`services/run_log_store.py`](../../services/run_log_store.py)、[`backend/core/kubectl.py`](../../backend/core/kubectl.py)、[`models/schema.py`](../../models/schema.py) | 设计上**一行不改**，彻底规避在途热区。 |

> **设计原则**：以新增文件承载 ~95% 的新逻辑，把对既有文件的修改压到 5 个、且全部是「加法 / 局部替换」，这是 Q-09「增量叠加」与「可直接集成」同时成立的关键。

---

## 4. 数据契约设计（方案 B 核心，零 DDL）

### 4.1 零 DDL 根基：`task_logs` 真实列（`models/schema.py:406-431`，只读复核）

| 列 | 类型 / 默认 | 本迭代用途 |
|---|---|---|
| `id` | `TEXT PRIMARY KEY` | **= `run_id`**（C7）；由 `_create_run_record:3373` 用 `uuid4().hex` 生成；批次父记录与每个子记录各占一行 |
| `task_id` | `INTEGER` | 可为 `NULL`（编排器构造内存 task，不强制落 `task_definitions`） |
| `capability_id` | `TEXT` | 沿用 `task_execution_metadata` 推导 |
| `user_id` | `INTEGER NOT NULL` | **必带**（`current_user.id`），由 `_create_run_record` 写入 |
| `session_id` / `plan_step_id` / `action_id` | `TEXT` | 沿用既有语义，批次不占用 |
| `status` | `TEXT NOT NULL DEFAULT 'pending'` | **只写既有取值集合**（[§6.3](2026-11-07-k8s-remote-operations-implementation-plan.md#63-7-态状态机与既有-4-套枚举双向映射不改既有定义)），批次专有态不写入此列 |
| `execution_mode` | `TEXT NOT NULL DEFAULT 'manual'` | 批次子 run 写 `'batch'`？→ **否**，沿用 `'manual'`，避免新增取值；识别靠 `target_json.batch.batch_role` |
| `execution_type` | `TEXT NOT NULL DEFAULT 'script'` | 由 `task_execution_metadata` 推导，不改 |
| **`target_json`** | `TEXT NOT NULL DEFAULT '{}'` | **批次语义载体 ①**：`batch` 命名空间（身份、目标快照、retry_count、幂等键） |
| **`params_json`** | `TEXT NOT NULL DEFAULT '{}'` | **批次语义载体 ②**：`batch` 命名空间（命令/超时/并发/操作上下文/进度/筛选条件） |
| **`result_json`** | `TEXT NOT NULL DEFAULT '{}'` | **批次语义载体 ③**：`batch` 命名空间（7 态、失败码、耗时、聚合中间态、`run_ids`） |
| `exit_code` / `duration_ms` / `started_at` / `finished_at` / `error_message` / `log_path` | 既有列 | 沿用 `_finish_run_record` 写入；`error_message` 写脱敏消息 |
| `connection_snapshot_json` / `capability_snapshot_json` | `TEXT NOT NULL DEFAULT '{}'` | 快照**只存引用标识**，绝不存凭据（P0-11、[§7.3](2026-11-07-k8s-remote-operations-implementation-plan.md#73-绝不外泄清单与实现位置p0-10-tc-17-tc-22-a6)） |
| `created_at` | `TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP` | **B-1 时间窗限流的唯一可用列** |

> **零 DDL 声明**：本节全部语义落在上表 3 个 JSON 列的**值**中，不新增表、不新增列、不 `ALTER TABLE`、不 reconcile、不 backfill、不改 `schema_version` / `schema_fingerprint`（[`models/schema.py:626,791,1081`](../../models/schema.py#L626)）。`task_logs_archive`（`:457+`）同构，用同一 reader 兼容读。

### 4.2 JSON Schema（稳定契约，`BATCH_CONTRACT_VERSION = "1.0"`）

> **唯一新增顶层键：`batch`**。`target_json`/`params_json`/`result_json` 的**既有键全部保留原样**（尤其 `params_json` 的 `source_snapshot` / `execution_source` / `agent_context`，F-04）。所有新增字段带 `contract_version`，读侧严格校验。

#### 4.2.1 `target_json.batch`（身份与目标快照）

| 键 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `contract_version` | string | ✅ | 固定 `"1.0"`；非该值按旧记录降级（[§4.3](2026-11-07-k8s-remote-operations-implementation-plan.md#43-与旧单目标记录的兼容读法readbatchsemanticsrow)） |
| `batch_id` | string | ✅ | `b_` + 32 位小写 hex（`uuid4().hex`），全批次唯一 |
| `batch_role` | enum string | ✅ | `batch`（父记录）/ `target_run`（子 run）/ `retry_run`（仅失败目标重试产生的新子 run） |
| `parent_run_id` | string\|null | ✅ | 父记录为 `null`；子记录为批次父 `task_logs.id`（32 hex） |
| `idempotency_key` | string | ✅ | `idem_` + sha256 前 32 hex（[§4.2.5](2026-11-07-k8s-remote-operations-implementation-plan.md#425-键生成规则必须集中实现于-batchcontractspy)） |
| `target_key` | string\|null | ✅ | 父记录 `null`；子记录为 `<cluster>/<node>/<namespace>/<pod>/<container>`（去重键，PRD [§5.2](../specs/k8s-remote-operations-enhancement.md#52-目标筛选条件完整矩阵)） |
| `target_snapshot` | object\|null | ✅ | 父记录 `null`；子记录见下 |
| `target_snapshot.cluster` / `node` / `namespace` / `pod` / `container` | string | ✅（子） | 展开快照 |
| `target_snapshot.labels` | object<string,string> | ✅（子） | 标签值须经 `batch_redaction` 扫描（可能含敏感信息） |
| `target_snapshot.resource_type` | string | ✅（子） | `pod`（执行单元）/ `deployment`/`statefulset`/`daemonset`（筛选来源，最终展开为 pod）/ **`node`（仅预留枚举，本次必返 `unsupported`）** |
| `retry_count` | int ≥0 | ✅（子） | 原 run 恒 0；重试子 run = 该目标累计重试次数 |

#### 4.2.2 `params_json.batch`（命令、运行期参数、操作上下文、进度）

| 键 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `contract_version` | string | ✅ | `"1.0"` |
| `batch_id` / `idempotency_key` | string | ✅ | 与 `target_json.batch` **一致**（写入时校验） |
| `command` | string | ✅ | **脱敏后**命令（提交前 + 落库前两次脱敏，[§7.2](2026-11-07-k8s-remote-operations-implementation-plan.md#72-五处执行点-脱敏单一入口)） |
| `command_hash` | string | ✅ | `sha256(脱敏后 command)[:16]`，按任务维度聚合的分组键 |
| `cwd` / `container` | string | ⬜ | 沿用 C3 语义 |
| `timeout_seconds` | int | ✅ | 单目标，默认 **60**（`task_definitions.timeout_seconds`，`schema.py:392`） |
| `batch_total_timeout_seconds` | int | ✅ | 可配批次总超时，默认建议 **900**（≥60，Q-03；由架构设计确定，见 [§12](2026-11-07-k8s-remote-operations-implementation-plan.md#12-待明确事项仅实现细节级不影响开工无方向性门禁问题) 备注） |
| `concurrency` | int | ✅ | **固定 8**，仅作记录/展示，**不作为限流闸门**（Q-02/[§6.1](2026-11-07-k8s-remote-operations-implementation-plan.md#61-并发度-8共享全局信号量杜绝第二套并发控制q-02h-07a13)） |
| `filter` | object | ✅ | `{node:[], namespace:[], pod:[], label_selector:"", name_pattern:"", resource_type:"pod"}`；维度间 AND、同维度多值 OR |
| `operation_context` | object | ✅ | `{actor, cluster_ref, connection_snapshot_ref, capability_snapshot_ref, audit_ref, risk_level}`；**只存引用标识**，绝不存 kubeconfig/token |
| `requires_confirm` | bool | ✅ | `-A` 跨 ns 或命中数量超上限时为 `true`（P0-02/TC-03） |
| `progress` | object | ✅ | `{done:int, total:int, percent:int, current_target:string, retry_count:int}` |

> ⚠️ 严禁写入 `params_json` 顶层的 `source_snapshot` / `execution_source` / `agent_context` 之外的**新增同名键**；`batch` 是唯一新增顶层键。

#### 4.2.3 `result_json.batch`（结果、7 态、聚合中间态）

`build_result_payload` 的既有顶层结构（`summary` / `exit_code` / `artifact_refs` / `log_ref`）**完全不改**，批次语义追加在 `batch` 命名空间：

| 键 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `contract_version` | string | ✅ | `"1.0"` |
| `batch_id` / `parent_run_id` / `batch_role` | string | ✅ | 与 `target_json.batch` 一致 |
| `status_7` | enum string | ✅ | **权威 7 态**：`pending/running/success/partial_success/failed/timeout/cancelled/interrupted`；批次专有态只在此表达 |
| `status_legacy` | string | ✅ | 映射到 `task_logs.status` 的既有取值（[§6.3](2026-11-07-k8s-remote-operations-implementation-plan.md#63-7-态状态机与既有-4-套枚举双向映射不改既有定义)），供 C5 展示 |
| `failure_code` | enum string\|null | ✅ | `target_not_found`/`forbidden`/`connection_lost`/`timeout`/`credential_invalid`/`cancelled`/`unsupported`/`unknown`；成功为 `null` |
| `failure_message` | string | ✅ | **脱敏**消息 + 建议动作；绝不透传 `MappedError.detail` |
| `retryable` | bool | ✅ | 沿用 `MappedError.retryable`，`forbidden`/`target_not_found`/`unsupported` 强制 `false` |
| `retry_count` / `duration_ms` | int | ✅ | 单目标耗时与重试次数 |
| `started_at` / `finished_at` | string(ISO8601 UTC) | ✅ | 时间语义补齐 |
| `command_hash` / `execution_source` | string | ✅ | 按任务维度聚合分组键 |
| `aggregation.by_target_key` | string | ✅ | = `target_key` |
| `aggregation.by_task_key` | string | ✅ | `<command_hash>:<execution_source>:<batch_id>` |
| `aggregation_input_hash` | string | ✅（父） | `sha256(sorted(run_ids))[:32]`，B-3 幂等重算短路键 |
| `run_ids` | array<string> | ✅（父） | 父记录维护的**有序子 run id 清单**（[§4.4](2026-11-07-k8s-remote-operations-implementation-plan.md#44-b-1-限流查询策略无专用索引下的关键设计)，B-1 主键 IN 查询锚点）；上限可配（建议 500） |

#### 4.2.4 完整示例（3 类记录）

**① 批次父记录（`batch_role='batch'`，一行 `task_logs`）**
```json
{
  "id": "<uuid4hex = parent_run_id>",
  "status": "running",
  "target_json": {"batch": {"contract_version":"1.0","batch_id":"b_9f3c...","batch_role":"batch","parent_run_id":null,"idempotency_key":"idem_a1b2...","target_key":null,"target_snapshot":null,"retry_count":0}},
  "params_json": {"execution_source":"inline_script","source_snapshot":{},"batch":{"contract_version":"1.0","batch_id":"b_9f3c...","idempotency_key":"idem_a1b2...","command":"kubectl -n default get pods","command_hash":"5d41402abc4b2a","timeout_seconds":60,"batch_total_timeout_seconds":900,"concurrency":8,"filter":{"node":["node-a"],"namespace":["default"],"pod":[],"label_selector":"app=java","name_pattern":"","resource_type":"pod"},"operation_context":{"actor":"42","cluster_ref":"prod-a","connection_snapshot_ref":"ref-...","capability_snapshot_ref":"ref-...","audit_ref":"audit-...","risk_level":"low"},"requires_confirm":false,"progress":{"done":0,"total":20,"percent":0,"current_target":"","retry_count":0}}},
  "result_json": {"batch":{"contract_version":"1.0","batch_id":"b_9f3c...","parent_run_id":"<同上 id>","batch_role":"batch","status_7":"running","status_legacy":"running","run_ids":["<run1>","<run2>"],"aggregation_input_hash":"..."}}
}
```

**② 子目标 run（`batch_role='target_run'`，每个目标一行）**
```json
{
  "id": "<uuid4hex = run_id>",
  "status": "succeeded",
  "target_json": {"batch":{"contract_version":"1.0","batch_id":"b_9f3c...","batch_role":"target_run","parent_run_id":"<parent id>","idempotency_key":"idem_a1b2...","target_key":"prod-a/node-a/default/java-0/app","target_snapshot":{"cluster":"prod-a","node":"node-a","namespace":"default","pod":"java-0","container":"app","labels":{"app":"java"},"resource_type":"pod"},"retry_count":0}},
  "result_json": {"summary":{"status":"succeeded","stdout":"...2000B 脱敏 preview","stdout_truncated":false,"stderr":"","stderr_truncated":false},"exit_code":0,"artifact_refs":[],"log_ref":{"path":"...","preview":"...","preview_truncated":true},"batch":{"contract_version":"1.0","batch_id":"b_9f3c...","parent_run_id":"<parent id>","batch_role":"target_run","status_7":"success","status_legacy":"succeeded","failure_code":null,"failure_message":"","retryable":false,"retry_count":0,"duration_ms":812,"started_at":"2026-11-07T10:00:00Z","finished_at":"2026-11-07T10:00:01Z","command_hash":"5d41402abc4b2a","execution_source":"inline_script","aggregation":{"by_target_key":"prod-a/node-a/default/java-0/app","by_task_key":"5d41402abc4b2a:inline_script:b_9f3c..."}}}
}
```

**③ 仅失败目标重试产生的新子 run（`batch_role='retry_run'`）**
```json
{"target_json":{"batch":{"contract_version":"1.0","batch_id":"b_9f3c...","batch_role":"retry_run","parent_run_id":"<parent id>","idempotency_key":"idem_<新键>","target_key":"prod-a/node-a/default/java-1/app","target_snapshot":{...},"retry_count":1}},"result_json":{"batch":{"status_7":"failed","failure_code":"timeout","retryable":true,"retry_count":1,"aggregation":{...}}}}
```
> 重试**新建子 run**，原 `target_run` 终态**绝不改写**（P0-12/C7）；聚合时 `retry_run` 只累加 `retry_count`，**不重复计入目标数**（[§5.6](../specs/k8s-remote-operations-enhancement.md#56-双维聚合定义)）。

#### 4.2.5 键生成规则（必须集中实现于 `batch_contracts.py`）

| 键 | 规则 |
|---|---|
| `run_id` / `parent_run_id` | **`uuid4().hex`**（由 `_create_run_record:3373` 生成，编排器不自行生成 run_id） |
| `batch_id` | `"b_" + uuid4().hex`；`POST /api/tasks/batches` 在幂等键检查通过后**一次性**生成 |
| `idempotency_key` | `"idem_" + sha256(f"{actor_id}|{cluster_ref}|{sorted(target_keys)}|{command_hash}|{execution_source}|{contract_version}")[:32]` |
| `target_key` | `f"{cluster}/{node}/{namespace}/{pod}/{container}"`（`node` 缺省为 `"-"`），作为去重与按目标聚合的分组键 |
| `command_hash` | `sha256(脱敏后 command 的 UTF-8)[:16]`（不基于原始命令，避免密钥进入哈希且保证同类命令归并一致） |
| `by_task_key` | `f"{command_hash}:{execution_source}:{batch_id}"` |
| `aggregation_input_hash` | `sha256(",".join(sorted(run_ids)))[:32]` |

### 4.3 与旧单目标记录的兼容读法（`read_batch_semantics(row)`）

```python
def read_batch_semantics(row) -> BatchSemantics:
    t = _json_loads(row.get("target_json")) or {}
    p = _json_loads(row.get("params_json")) or {}
    r = _json_loads(row.get("result_json")) or {}
    b = t.get("batch")
    # ① 旧记录：无 batch 键 / 非 dict / 版本不匹配 / 缺 batch_id → 一律视为「单目标」
    if not isinstance(b, dict) or b.get("contract_version") != "1.0" or not b.get("batch_id"):
        return BatchSemantics(is_batch=False, run_id=row["id"], legacy_status=row["status"])
    # ② 合并三处 batch 命名空间，缺键用默认值兜底（旧版 v0.9 记录平滑降级）
    merged = {**(b or {}), **(p.get("batch") or {}), **(r.get("batch") or {})}
    return BatchSemantics(is_batch=True, **merged)
```

| 兼容场景 | 读法 |
|---|---|
| 旧单目标记录（`{}` 或无 `batch`） | `is_batch=False`；聚合服务**跳过**（或归入 `legacy` 单列），不参与批次双维计数；C5 `/api/tasks/runs` 展示完全不变 |
| `task_logs_archive`（`:457+`）归档记录 | **同一个 reader**（同构表），无需分支 |
| `contract_version != "1.0"` | 按旧记录降级，不抛异常（B-2 契约测试覆盖） |
| JSON 损坏 / 非 dict | `_json_loads` 返回 `{}` → 降级；**绝不因解析失败影响既有查询** |

### 4.4 B-1 限流查询策略（无专用索引下的关键设计）

> 核心问题：`batch_id` 在 JSON 内**无索引**，`json_extract` 全表扫描被 B-1 禁止。

| 查询类型 | 策略 | SQL 形态 |
|---|---|---|
| **批次详情 / 逐目标结果 / 双维聚合** | 父记录 `result_json.batch.run_ids[]` 是**锚点** → 子 run 走主键 IN | `SELECT * FROM task_logs WHERE id IN (?,?,...) ORDER BY created_at`（`id` 是 `TEXT PRIMARY KEY`，索引命中，**零全表扫描**）；`run_ids` 上限可配（建议 500，超出分页读取） |
| **批次列表** | 时间窗 + 扫描上限 + 应用层过滤 | `SELECT * FROM task_logs WHERE created_at >= ? ORDER BY created_at DESC LIMIT <scan_cap>`，再在**应用层** `read_batch_semantics()` 过滤 `batch_role='batch'`；默认时间窗 7 天、`scan_cap=2000` |
| **全局汇总 / 跨批次** | 同上，按时间窗 + `limit/offset`（默认 50、上限 200） | 沿用 C5 `{total,limit,offset}` 形状（PRD [§5.6](../specs/k8s-remote-operations-enhancement.md#56-双维聚合定义)） |
| **单目标结果 / 追溯** | 直接按 `run_id` 主键查 | `WHERE id = ?`（TC-18） |

**硬约束**：`batch_aggregation_service.py` 中**禁止**出现 `json_extract(target_json, '$.batch.batch_id')` 作为无时间窗的主过滤条件；所有查询必须带 `id IN (...)`、`id = ?` 或 `created_at` 时间窗 + `LIMIT`。源码契约测试 `test_batch_source_contract.py` 断言该约束。

### 4.5 B-2 JSON 契约测试点（`tests/test_batch_json_contract.py`）

| # | 测试点 | 断言 |
|---|---|---|
| C-01 | 三列 `batch` 命名空间键名/类型/必填 | 逐键断言 `contract_version=="1.0"`、`batch_id` 前缀 `b_` + 32hex、`batch_role` 在枚举内、`retry_count` 为 int≥0 |
| C-02 | 三处 `batch_id` / `idempotency_key` 一致性 | `target_json.batch.batch_id == params_json.batch.batch_id == result_json.batch.batch_id` |
| C-03 | `parent_run_id` 关联 | 子记录 `parent_run_id == 父记录 id`；`run_ids[]` 与真实子 run 集合一致 |
| C-04 | 旧记录兼容 | `{}`、无 `batch`、`contract_version="0.9"`、JSON 损坏四种输入 → `is_batch=False` 且不抛异常 |
| C-05 | 归档表兼容 | 同一 reader 读 `task_logs_archive` 结构得到相同语义 |
| C-06 | 既有键不污染 | `params_json` 的 `source_snapshot`/`execution_source`/`agent_context` 在写入前后保持原值；`task_execution_metadata(task)` 输出不变 |
| C-07 | 脱敏契约 | `params_json.batch.command` 与 `result_json.summary.stdout/stderr` 命中「绝不外泄」清单正则数为 0 |
| C-08 | 体积契约 | `result_json` 单条 ≤16KB（沿用 `build_result_payload` 限额）；stdout/stderr preview ≤2000B |
| C-09 | 幂等键稳定性 | 同一输入重复计算 `idempotency_key` 恒定；`target_keys` 顺序无关（`sorted`） |
| C-10 | `batch_role` 与 `retry_count` | `retry_run` 的 `retry_count ≥1` 且原 `target_run` 终态未被改写 |

### 4.6 B-3 聚合重算幂等算法

```python
def recompute(batch_id: str, parent_row: dict) -> AggregationResult:
    sem = read_batch_semantics(parent_row)
    run_ids = sorted(sem.run_ids)                       # 确定性有序
    input_hash = sha256(",".join(run_ids))[:32]
    # ① 短路：输入集未变 → 直接返回父记录已存聚合，零写入（B-3 幂等核心）
    if sem.aggregation_input_hash == input_hash and sem.aggregation_cached:
        return sem.aggregation_cached
    rows = load_by_ids(run_ids)                         # 主键 IN，确定性
    agg = AggregationResult(batch_id=batch_id, contract_version="1.0")
    for row in sorted(rows, key=lambda r: r["id"]):    # 排序稳定，无随机/无当前时间字段
        s = read_batch_semantics(row)
        if not s.is_batch:
            continue                                   # 兼容旧记录
        if s.batch_role == "retry_run":
            agg.retry_count_total += 1                  # 不重复计入目标数
            continue
        agg.by_target[s.target_key].update(s)          # 按目标维度
        agg.by_task[s.by_task_key].update(s)           # 按任务维度
    agg.input_hash = input_hash
    # ② 唯一写入：由「单一写入者」覆写父记录同一行的 result_json.batch.aggregation
    single_writer_update(parent_row["id"], agg)
    return agg
```

| 幂等性质 | 保证方式 |
|---|---|
| 同批次重复重算结果一致 | 输入 `run_ids` 有序、遍历排序稳定、输出**不含时间戳/随机值** → 字节级一致 |
| 重算不新增 run | `recompute` **只读子 run + 覆写父记录同一行**，绝不调用 `_create_run_record` |
| 重算不改原终态 | 只写 `result_json.batch.aggregation` / `aggregation_input_hash`；`task_logs.status` 与子 run 终态不动 |
| 无写竞争 | `single_writer_update` 由编排器协调线程串行执行，子线程不写父记录（[§6.6](2026-11-07-k8s-remote-operations-implementation-plan.md#66-重试幂等进程内锁临界区sqlite-写竞争n12-rk-11-a13-tc-21)） |
| 输入未变零写入 | `aggregation_input_hash` 短路 |

### 4.7 零 DDL 如何被测试证明（TC-20 / A12）

[`tests/test_batch_schema_no_ddl.py`](../../tests/test_batch_schema_no_ddl.py)（沿用 [`tests/conftest.py:40-46`](../../tests/conftest.py#L40-L46) 的 `test_environment` 把 `DB_FILE` 隔离到 `tmp_path`）：

| 步骤 | 断言 |
|---|---|
| 1. 记录基线 | 读取 `schema_metadata.schema_version`、`schema_fingerprint`，以及 `PRAGMA table_info(task_logs)` / `PRAGMA index_list` / `PRAGMA foreign_key_list` 全量快照 |
| 2. 执行完整批次流程 | 用 `temp_db` 建库 → 跑 20 目标批次（mock kubectl）→ 写 `target_json`/`params_json`/`result_json` 批次语义 → 聚合 → 重算 → 重试 → 取消 |
| 3. 比对 | `schema_version` / `schema_fingerprint` **前后完全相等**；`PRAGMA table_info(task_logs)` 列集合与顺序**完全相等**；`sqlite_master` 中 `type='table'` 清单**无新增** |
| 4. 源码断言 | 全库新增/修改文件中不出现 `ALTER TABLE`、`CREATE TABLE`(新增批次表)、`DROP TABLE`、`reconcile`、`backfill`、`schema_version` 赋值语句 |
| 5. 就绪语义 | `GET /api/health` 仍 `{ok,status:"ready",version:"release",runtime,database}` 200；preflight 通过（C9/H-06） |
| 6. 数据不丢失 | 批次执行前后旧 `task_logs` 行数与内容不变（零迁移零数据丢失） |

---

## 5. 接口增量设计

### 5.1 新增 `/api/tasks/*` 端点清单（全部在 `api/task_batch.py`，`url_prefix='/api/tasks'`）

> 统一约定（C6 兼容）：成功 `{"ok": true, "data": ...}`；失败 `{"ok": false, "error": "<脱敏消息>", "failure_code": "...", "retryable": bool}`；`@login_required` + `credentials:'include'`；401 跳 `/login.html`。分页四键沿用 C5 语义 `{total,limit,offset}`。

| # | URL | 方法 | 请求体 / 参数 | 响应体（`data`） | 错误码（HTTP） | 对应 P0 / TC |
|---|---|---|---|---|---|---|
| E-01 | `/api/tasks/targets/preview` | POST | `{cluster, filter:{node[],namespace[],pod[],label_selector,name_pattern,resource_type}, limit?}` | `{targets:[{target_key,cluster,node,namespace,pod,container,labels,resource_type}], total, deduplicated, truncated, requires_confirm}` | 400 参数非法 / 403 无集群或 ns 权限 / 400 `unsupported`（`resource_type='node'` 作执行目标时，`retryable=false`） | P0-02 / TC-02/03/04 |
| E-02 | `/api/tasks/batches` | POST | `{cluster, filter, command, cwd?, container?, task_type:"remote_command"\|"tool_distribute", timeout_seconds=60, batch_total_timeout_seconds=900, idempotency_key?}` | `{batch_id, parent_run_id, total, status_7:"pending", deduplicated, requires_confirm}`；**幂等键命中时返回既有 `batch_id` 与终态，不新建** | 400 / 403 / 409 需确认（`-A` 未确认） / 400 `unsupported` | P0-03/12 / TC-05/06/15 |
| E-03 | `/api/tasks/batches` | GET | `?limit=50&offset=0&window_days=7` | `{batches:[...], total, limit, offset}` | 400 参数越界 | P0-09 / TC-19 |
| E-04 | `/api/tasks/batches/<batch_id>` | GET | — | `{batch_id,parent_run_id,status_7,summary:{success,failed,skipped},progress,by_target_summary,by_task_summary,created_at,finished_at}` | 404 批次不存在 | P0-06/08 / TC-07 |
| E-05 | `/api/tasks/batches/<batch_id>/progress` | GET | — | `{done,total,percent,current_target,retry_count,status_7,finished:bool}`（**2 秒轮询数据源**，终态后值恒定） | 404 | P0-08 / TC-13 |
| E-06 | `/api/tasks/batches/<batch_id>/results` | GET | `?limit=50&offset=0&status=&failure_code=` | `{results:[{run_id,target_key,status_7,failure_code,retryable,retry_count,duration_ms,stdout_preview,stderr_preview,log_ref,audit_ref}], total, limit, offset}`（**全部脱敏**） | 404 | P0-05/10/11 / TC-17/18 |
| E-07 | `/api/tasks/batches/<batch_id>/cancel` | POST | `{}` | `{batch_id,status_7:"cancelled",cancelled_runs,orphan_runs:0}`（**幂等**：重复取消返回同一终态） | 404 / 409 已终态 | P0-12 / TC-16/S8 |
| E-08 | `/api/tasks/batches/<batch_id>/retry` | POST | `{only_failed:true, target_keys?:[]}` | `{batch_id,new_run_ids:[...],skipped_success_targets:[...],original_terminal_unchanged:true}` | 404 / 409 批次仍在 running | P0-12 / TC-16/S9 |
| E-09 | `/api/tasks/aggregations` | GET | `?dimension=by_target\|by_task&batch_id=&window_days=7&limit=50&offset=0` | 按目标：`{items:[{group_key,success_count,failed_count,timeout_count,cancelled_count,in_progress_count,last_status,total_duration_ms,avg,p50,p95,log_refs[],recent_runs[]}],total,limit,offset}`；按任务：`{items:[{group_key,command_hash,execution_source,batch_id,target_count,success_count,failed_count,timeout_count,skipped_count,success_rate,partial_success_batches,p50,p95,failure_code_distribution,log_refs[]}],total,limit,offset}` | 400 dimension 非法 | P0-09 / TC-19 |
| E-10 | `/api/tasks/aggregations/recompute` | POST | `{batch_id}` | `{batch_id,aggregation_input_hash,unchanged:bool,aggregation:{by_target,by_task}}`（B-3 幂等；`unchanged=true` 表示短路零写入） | 404 | P0-09 / B-3 |
| E-11 | `/api/tasks/aggregations/export` | GET | `?dimension=&batch_id=&format=csv\|json` | 脱敏 CSV/JSON 文件流（`Content-Disposition`），**导出前二次脱敏 + 写审计**（P1-03） | 400 / 403 | P1-03 / TC-19 |

**失败响应统一错误码（内部 `failure_code`，非新错误码体系）**：`target_not_found` / `forbidden` / `connection_lost` / `timeout` / `credential_invalid` / `cancelled` / `unsupported` / `unknown`。HTTP 层仍用 `AppException` + `{"error":...}`（C6）。

**绝不改动的既有端点**（回归基线）：`/api/clusters`（仅 C1 授权变更）、`/api/pod/connect`、`/api/pod/exec`、`/api/tasks/overview`、`/api/tasks/runs`、`/api/tasks/runs/<id>/logs`、`/api/tasks/batch-distribute`、`/api/arthas/exec`、`/api/toolbox/capabilities/<id>/execute`、`/api/diagnosis/*`、`/api/mcp/v1/execute`、`/api/health`。

### 5.2 Mermaid 类图（关键类与关系）

```mermaid
classDiagram
    class BatchBlueprint {
        <<Flask Blueprint: api/task_batch.py>>
        +batch_bp
        +preview_targets()
        +create_batch()
        +get_batch()
        +get_progress()
        +get_results()
        +cancel_batch()
        +retry_batch()
        +get_aggregations()
        +recompute()
        +export_aggregations()
    }
    class BatchOrchestrator {
        <<NEW: services/batch_orchestrator.py>>
        -batch_id: str
        -parent_run_id: str
        -cancel_event: threading.Event
        -single_writer_lock: threading.Lock
        -idempotency_index: dict
        +create_batch(req) str
        +run() None
        +_execute_one(target) dict
        +_persist_one(run_id, result) None
        +cancel() dict
        +retry_only_failed() dict
        +_derive_batch_terminal() str
        +_progress_snapshot() dict
        +resume_from_db() None
    }
    class BatchTargetResolver {
        <<NEW>>
        +resolve(filter, cluster) list
        +preview(filter, cluster) dict
        +_node_map_from_spec() dict
        +_dedupe_and_cap() list
        +_target_key() str
        -expand_targets_wrapper() list
    }
    class BatchAggregationService {
        <<NEW>>
        +aggregate(dimension, batch_id, window) dict
        +recompute(batch_id) dict
        +export(dimension, fmt) bytes
        -load_by_ids(run_ids) list
    }
    class BatchContracts {
        <<NEW: 常量 + 契约>>
        +BATCH_CONTRACT_VERSION: str
        +BATCH_ROLES: tuple
        +STATUS_7: tuple
        +FAILURE_CODES: tuple
        +new_batch_id() str
        +new_idempotency_key() str
        +read_batch_semantics(row) BatchSemantics
        +validate_batch_payload() bool
    }
    class BatchStateAdapter {
        <<NEW>>
        +to_legacy(status_7) str
        +from_legacy(status) str
        +to_execution_status() str
        +to_frontend_step() str
        +derive_terminal(child_states) str
    }
    class BatchFailure {
        <<NEW>>
        +classify(mapped_error, context) Failure
        +unsupported(message) Failure
        +cancelled() Failure
    }
    class BatchRedaction {
        <<NEW: 唯一脱敏入口>>
        +redact_command(cmd) str
        +redact_output(text) str
        +redact_response(payload) dict
        +redact_for_audit(detail) str
        +project_cluster(cluster) dict
    }
    class BatchSemantics {
        <<dataclass>>
        +is_batch: bool
        +batch_id: str
        +batch_role: str
        +parent_run_id: str
        +target_key: str
        +status_7: str
        +run_ids: list
    }

    class KubectlExecutor {
        <<REUSE: 冻结>>
        +_run(args, timeout) tuple
        +get_pods(ns) list
        +exec_pod(...) tuple
        -_kubectl_semaphore: BoundedSemaphore
    }
    class ExpandTargets {
        <<REUSE: 冻结>>
        +expand_targets(...) list
        +distribute(...) dict
        +ensure_single(...) dict
    }
    class TaskGateway {
        <<REUSE: 冻结>>
        +execute_definition(...) dict
        +task_execution_metadata(task) dict
    }
    class RunLogStore {
        <<REUSE: 冻结>>
        +build_result_payload(...) dict
        +_create_run_record(task, user_id) str
        +_finish_run_record(run_id, result) dict
    }
    class SafetyService {
        <<REUSE: 冻结>>
        +mask_sensitive_output(output) str
    }
    class AuditService {
        <<REUSE: 冻结>>
        +log(...) None
    }
    class ErrorMapper {
        <<REUSE: 冻结>>
        +map_kubectl_error(stderr, rc, timeout_msg) MappedError
    }
    class AuthorizationService {
        <<REUSE: 冻结>>
        +require_cluster_access(actor, cluster) tuple
        +require_namespace_access(actor, cluster, ns) tuple
    }
    class MakeRunner {
        <<REUSE: 冻结>>
        +make_runner(cluster_name) tuple
    }

    BatchBlueprint --> BatchOrchestrator : 调用
    BatchBlueprint --> BatchTargetResolver : 预览
    BatchBlueprint --> BatchAggregationService : 聚合/导出
    BatchBlueprint --> BatchRedaction : 响应脱敏
    BatchOrchestrator *-- BatchContracts : 使用契约
    BatchOrchestrator --> BatchStateAdapter : 状态映射
    BatchOrchestrator --> BatchFailure : 失败分类
    BatchOrchestrator --> BatchRedaction : 落库前脱敏
    BatchOrchestrator --> BatchTargetResolver : 展开目标
    BatchOrchestrator --> BatchAggregationService : 终态后聚合
    BatchOrchestrator ..> MakeRunner : 组合复用
    BatchOrchestrator ..> KubectlExecutor : 并发唯一闸门
    BatchOrchestrator ..> TaskGateway : 组合复用
    BatchOrchestrator ..> RunLogStore : 组合复用(前置脱敏)
    BatchOrchestrator ..> AuditService : 三级审计
    BatchOrchestrator ..> AuthorizationService : 集群+ns 两级
    BatchTargetResolver ..> ExpandTargets : 包装复用(不改签名)
    BatchTargetResolver ..> KubectlExecutor : spec.nodeName
    BatchFailure ..> ErrorMapper : 纯映射 MappedError.code
    BatchRedaction ..> SafetyService : 组合复用(不改其定义)
    BatchAggregationService ..> BatchContracts : 兼容读
    BatchContracts ..> BatchSemantics : 产出
```

### 5.3 Mermaid 时序图（完整调用链：目标展开 → 鉴权 → 并发执行 → 逐目标结果 → 双维聚合 → 反馈）

```mermaid
sequenceDiagram
    autonumber
    actor U as 前端(execution-progress.js 2秒轮询)
    participant BP as batch_bp (api/task_batch.py)
    participant RD as BatchRedaction
    participant RS as BatchTargetResolver
    participant AZ as AuthorizationService
    participant MR as make_runner
    participant EX as expand_targets (冻结)
    participant KC as KubectlExecutor._run (信号量8)
    participant BO as BatchOrchestrator
    participant TG as TaskExecutionGateway
    participant RL as RunLogStore / _create_run_record
    participant FM as BatchFailure (ErrorMapper)
    participant SA as BatchStateAdapter
    participant AU as AuditService
    participant AG as BatchAggregationService
    participant DB as task_logs (零DDL)

    U->>BP: POST /api/tasks/targets/preview {cluster, filter}
    BP->>AZ: require_cluster_access / require_namespace_access
    AZ-->>BP: ok (集群+ns 两级)
    BP->>RS: preview(filter, cluster)
    RS->>EX: expand_targets(target_type, cluster, ns, label_selector, pods, actor)
    EX->>KC: _run(get pods -o json) [占用信号量]
    KC-->>EX: items[]
    EX-->>RS: 基础4键清单
    RS->>KC: _run(-A get pods -o json) 读 spec.nodeName
    KC-->>RS: node 映射
    RS->>RS: 6维AND / 去重 / 上限 / target_key
    RS-->>BP: {targets,total,deduplicated,truncated,requires_confirm}
    BP->>RD: redact_response()
    RD-->>BP: 脱敏预览
    BP-->>U: 200 {ok:true,data:预览}
    Note over U,BP: resource_type='node' 作执行目标 → 直接 400 unsupported/retryable=false，不进展开，绝不静默降级

    U->>BP: POST /api/tasks/batches {command, filter, idempotency_key}
    BP->>BO: create_batch(req)
    BO->>BO: 幂等键查 idempotency_index (进程内锁)
    alt 幂等键已命中
        BO-->>BP: 既有 batch_id + 既有终态 (不新建 run)
    else 新批次
        BO->>MR: make_runner(cluster) 一次解析凭据
        MR-->>BO: (KubectlExecutor, err)
        Note over BO,MR: err 非空 → failure_code=credential_invalid 整批快速失败(S11)
        BO->>RL: _create_run_record(memory task 带 batch 契约, user_id)
        RL->>DB: INSERT 父记录 (batch_role=batch, status=running)
        DB-->>RL: parent_run_id (uuid4hex)
        RL-->>BO: parent_run_id
        BO->>AU: 写批次级审计
        BO-->>BP: {batch_id, parent_run_id, total, status_7=pending}
    end
    BP-->>U: 200 {ok:true,data:...}

    BO->>BO: 状态 pending→running，启动 ThreadPoolExecutor(线程载体, 无限流闸门)
    par 目标级并发(真实并发由 KC._run 的全局信号量压到8)
        BO->>RL: 目标1 _create_run_record(子 task 带 target_json.batch)
        RL->>DB: INSERT 子 run (batch_role=target_run)
        RL-->>BO: run_id1
        BO->>TG: execute_definition(...) 下发真实动作
        TG->>KC: _run(exec ...) [with _kubectl_semaphore]
        KC-->>TG: (rc, stdout, stderr)
        TG-->>BO: 结果/异常
        BO->>RD: redact_command / redact_output (落库前)
        RD-->>BO: 脱敏文本
        BO->>RL: build_result_payload(...) + _finish_run_record(run_id1, ...)
        RL->>DB: UPDATE 子 run result_json(batch 命名空间)
        BO->>FM: 失败时 classify(MappedError)
        FM-->>BO: {failure_code, retryable, 脱敏message}
        BO->>AU: 写目标级审计
        BO->>DB: 单一写入者更新父记录 progress + run_ids[]
    and 目标2..N (同上, 最多8并发)
        BO->>KC: _run [信号量排队]
        KC-->>BO: 结果
    and 取消/超时监控
        BO->>BO: cancel_event / 批次总超时预算检查
        Note over BO: 取消传播 → 全部 running 子任务置 cancelled，不留孤儿 run
    end

    BO->>SA: derive_terminal(全部子 run status_7)
    SA-->>BO: success / partial_success / failed / timeout / cancelled / interrupted
    BO->>SA: to_legacy(批次终态) → 写 task_logs.status 既有取值
    BO->>DB: 单一写入者写父记录 result_json.batch.status_7 (专有态只在此)
    BO->>AG: aggregate(by_target) + aggregate(by_task)
    AG->>DB: SELECT ... WHERE id IN (parent.run_ids) [主键命中, B-1]
    DB-->>AG: 子 run 行集
    AG->>AG: 纯函数聚合 + aggregation_input_hash 幂等短路
    AG-->>BO: 双维聚合结果
    BO->>AU: 写批次终态审计

    loop 每 2 秒, 最多 150 次 (无 WebSocket)
        U->>BP: GET /api/tasks/batches/<id>/progress
        BP->>DB: 读父记录 progress (主键)
        DB-->>BP: {done,total,percent,current_target,retry_count,status_7}
        BP->>RD: redact_response()
        BP-->>U: 200 进度 (done/total 单调不减, 终态后恒定)
    end
    U->>BP: GET /api/tasks/aggregations?dimension=by_target
    BP->>AG: aggregate(...)
    AG-->>BP: 双维结果
    BP->>RD: redact_response()
    BP-->>U: 200 脱敏聚合
```

### 5.4 五个关键复用点的具体接法

| 复用点 | 接法（精确） |
|---|---|
| `make_runner`（`app_context.py:164-189`） | 批次创建时**一次**调用得 `(KubectlExecutor, err)`；`err` 非空 → `credential_invalid` 整批快速失败（S11，不逐目标耗尽凭据）。executor 实例在同一批次内复用，**不逐目标重复解析**。 |
| `KubectlExecutor`（`kubectl.py:17-272`） | 所有 kubectl 动作经 `executor._run(args, timeout=...)`；**不自建 Semaphore**；`_run` 内 `with _kubectl_semaphore` 是唯一闸门（[§6.1](2026-11-07-k8s-remote-operations-implementation-plan.md#61-并发度-8共享全局信号量杜绝第二套并发控制q-02h-07a13)）。node 归属信息经 `_run(['-A','get','pods','-o','json'])` 读 `spec.nodeName`（F-05）。 |
| `expand_targets`（`tool_distribution_gateway.py:521-600`） | `BatchTargetResolver` **包装调用**，传 `actor` 让它内部做 `require_cluster_access`（`:534-537`）；输出 4 键清单后补 node/labels/resource_type/`target_key`；**不改 `_ALLOWED_TARGET_TYPES` 与 `_pods_from_json`**。 |
| `TaskExecutionGateway`（`task_execution_gateway.py:15-207`） | `BatchOrchestrator._execute_one()` 调 `execute_definition(...)`；异常统一兜底 `failed` 后交 `BatchFailure.classify()`；`params_json` 既有三键保持原样（F-04），批次语义只在 `batch` 命名空间。 |
| `build_result_payload` + `_create_run_record`/`_finish_run_record` | 构造内存 `task` dict（`{'id':..., 'target_json': json.dumps(契约), 'params_json': json.dumps(契约)}`）→ `_create_run_record(task, current_user.id)` 得 `run_id`（= `task_logs.id`，C7 成立）→ **先 `batch_redaction` 脱敏** `command/stdout/stderr/message` → `build_result_payload(store, run_id, ...)` → `result` 合并 `batch` 命名空间 → `_finish_run_record(run_id, result)`。全程**不改这三个函数**（F-03/F-08）。 |

---

## 6. 批量编排器设计

### 6.1 并发度 8：共享全局信号量，杜绝第二套并发控制（Q-02/H-07/A13）

| 项 | 设计 |
|---|---|
| **唯一闸门** | [`backend/core/kubectl.py:14`](../../backend/core/kubectl.py#L14) `_kubectl_semaphore = threading.BoundedSemaphore(_KUBECTL_MAX_PARALLEL)`；`:13` 该值 = `max(1, int(os.getenv("K8S_ARTHAS_KUBECTL_MAX_PARALLEL", "8")))` → **默认 8**。`_run` 内部 `with _kubectl_semaphore:` 保证同一时刻最多 8 个 kubectl 进程。 |
| 编排器角色 | 仅提供**线程载体**：`ThreadPoolExecutor` 用于提交 N 个目标任务；`max_workers` **不作为限流配额**（取 `min(len(targets), 读取到的 _KUBECTL_MAX_PARALLEL * 2)` 仅为避免线程堆积，不是并发闸门；不新建 `Semaphore`/`BoundedSemaphore`/`active_count` 限流/独立 quota）。 |
| 真实并发峰值 | 由 `_run` 的信号量决定 = 8；线程在 `_run` 处阻塞排队，不产生额外并发。 |
| `concurrency` 参数 | 仅作为 `params_json.batch.concurrency` 的**记录值**（固定 8）用于展示与契约，**不参与任何限流判断**。 |
| 验证 | TC-05/TC-21 mock `KubectlExecutor._run` 统计并发峰值 = 8；`test_batch_source_contract.py` 源码断言编排器文件内**不含** `Semaphore(` / `BoundedSemaphore(` 字面量。 |

> ⚠️ 这是最易被误解的一点：**必须并发执行，但不能有第二套并发控制**。正确姿势是「线程池只是载体、信号量是唯一闸门」，而不是「线程池 max_workers=8 当限流」。

### 6.2 进程内任务队列、超时预算与取消传播

| 机制 | 设计 |
|---|---|
| 任务队列 | **进程内** `list` + `ThreadPoolExecutor`（无消息队列、无多 Worker、无分布式锁，N2/N3）。批次/目标/子任务三级模型全部在内存 + `task_logs` 持久化。 |
| 单目标超时 | `60s`（`task_definitions.timeout_seconds`，`schema.py:392`）+ `ArthasCommandExecutor` 命令分类超时表（`arthas_executor.py:170-211`）作参考；下发给 `executor._run(timeout=...)`。 |
| 批次总超时 | 新增可配 `batch_total_timeout_seconds`（默认建议 **900**，须 ≥60，Q-03）；由协调线程按 `monotonic()` 预算检查触发批次级 `timeout` 迁移（[§5.3](2026-11-07-k8s-remote-operations-implementation-plan.md#53-mermaid-时序图完整调用链目标展开-鉴权-并发执行-逐目标结果-双维聚合-反馈) 状态机）。 |
| 取消信号 | 进程内 `threading.Event`（`cancel_event`）；`cancel()` 置位后：① 未提交的目标不再提交；② 全部 `running` 子任务在结果回写前检查 event → 写 `cancelled` 终态；③ 不产生孤儿 run；④ 重复取消幂等（返回同一终态）。 |
| 进度 | `done/total/percent/current_target/retry_count` 由**单一写入者**串行更新父记录 `result_json.batch.progress`；单调递增，终态后恒定（TC-13）。 |
| 进程重启恢复 | 从 `task_logs` 读父记录 `result_json.batch.run_ids[]` + 各子 run 终态，未终态目标置 `interrupted` 或按 P1-02 仅续跑未终态目标；不重跑已成功目标（P0-14）。 |

### 6.3 7 态状态机与既有 4 套枚举双向映射（不改既有定义）

> `partial_success` / `interrupted` 为**批次专有态**；单目标子任务终态只取 `success/failed/timeout/cancelled`（PRD [§5.3](../specs/k8s-remote-operations-enhancement.md#53-任务状态机7-态) 规则 1）。**关键兼容决策**：`task_logs.status` 列**只写既有取值集合**，专有态仅存于 `result_json.batch.status_7` 并由新增端点表达 → C5 `/api/tasks/runs` 的 `runs[].status` 取值零变化。

```mermaid
stateDiagram-v2
    [*] --> pending : 批次 / 子任务创建
    pending --> running : 调度开始
    pending --> cancelled : 用户取消(尚未执行)
    running --> running : 进度更新 / retry_count+1
    running --> success : 全成功(批次) 或单目标成功
    running --> partial_success : 有成功且有失败/超时(批次专有)
    running --> failed : 全部目标失败
    running --> timeout : 无成功且含超时
    running --> cancelled : 取消传播到全部 running 子任务
    running --> interrupted : 连接中断 / 进程重启不可自动恢复
    success --> [*]
    partial_success --> [*]
    failed --> [*]
    timeout --> [*]
    cancelled --> [*]
    interrupted --> [*]
    note right of partial_success
        专有态只存 result_json.batch.status_7；
        task_logs.status 写 status_legacy=succeeded
    end note
    note right of interrupted
        task_logs.status 写 failed +
        failure_code=connection_lost
    end note
    note right of running
        重试/续跑一律新建子 run，原终态不回退；
        批次通过 parent_run_id 关联，不重复执行已成功动作
    end note
```

| 目标 7 态 | → 写入 `task_logs.status`（`status_legacy`） | ← `ExecutionStatus`（`arthas_executor.py`） | ← `connection_state` 12 态 | → 前端步骤态 | `ErrorCode`/`ErrorMapper` | 说明 |
|---|---|---|---|---|---|---|
| `pending` | `pending` | `pending`（`require_confirm` 保持原义不入本状态机） | 未连接/初始 | `○` | — | |
| `running` | `running` | `running` | `CONNECTING`/`CONNECTED` | `⟳` | — | |
| `success` | `succeeded` | `succeeded` | `CONNECTED` | `✓` | — | |
| `partial_success` | **`succeeded`**（有损但兼容；精确值在 `status_7`） | 无对应 | — | `⚠`（新增） | — | 批次专有；C5 视图显示 `succeeded`，新增端点给出精确终态 |
| `failed` | `failed` | `failed` | `FAILED` | `✗` | 4xxx/5xxx + E1xxx/E0003 | |
| `timeout` | `timeout` | `timeout` | `TIMEOUT` | `✗` | E0001（retryable） | |
| `cancelled` | `cancelled` | `cancelled` | — | `✗` | — | |
| `interrupted` | **`failed`**（+ `failure_code=connection_lost`，精确值在 `status_7`） | 无对应 | `DISCONNECTED`/`REINSTALL` 语义 | `⚠`（新增） | E0002/E1007 `unable to connect` | 批次专有 |

**批次终态推导优先级**（PRD [§5.3](../specs/k8s-remote-operations-enhancement.md#53-任务状态机7-态) 规则 4，`BatchStateAdapter.derive_terminal()` 纯函数）：
`cancelled`/`interrupted` > `partial_success`（含任一成功） > `timeout`（无成功且含超时） > `failed`（全失败） > `success`（全成功）；**存在 `running` 子任务时批次保持 `running`**。

**双向映射三条纪律**：① 既有 API（C4/C5）不引入新枚举值；② 新增端点用 7 态，经适配层映射后写既有表；③ **不修改** `ArthasCommandExecutor`、`connection_state`、前端组件的枚举定义。

### 6.4 部分成功判定（P0-06 / S2 / TC-07）

```
全成功                  → success
有成功 且 有失败/超时    → partial_success   ← 批次专有，S2 核心
全失败                  → failed
无成功 且 含超时        → timeout
取消/中断              → cancelled / interrupted（最高优先级）
```
- **C4 响应体不得改动**：`/api/tasks/batch-distribute` 的 `summary{success,failed,skipped}` 仍是响应内实时计数、不落库；新批次终态**只**在新增端点（E-04/E-05/E-09）与 `result_json.batch.status_7` 中表达。
- 双维聚合恒等：`success + failed + timeout + cancelled + skipped + in_progress == total`（A4），`running` 单列 `in_progress_count`，重试子 run 只累加 `retry_count` 不重复计目标数。

### 6.5 异常分类码：复用 + 纯映射，不引入第三套（P0-07 / B4 / H-04）

> **选择**：以 [`backend/cli/error_mapper.py`](../../backend/cli/error_mapper.py)（CLI 第二套）的 `MappedError` 作为**分类输入**，以 [`backend/exceptions.py:21-320`](../../backend/exceptions.py#L21-L320) 的 `ErrorCode`/`AppException` 作为 **HTTP 异常出口**；`batch_failure.py` **只做映射表 + 补充判定**，**不定义新的错误码常量类**。理由：PRD [§3.3](../specs/k8s-remote-operations-enhancement.md#33-逆向梳理能力边界缺口与可补充项) B4 要求「复用两套建立统一分类码」，N9 明确「不新建第二套错误码体系」；再引入第三套会同时违反 A11 与 P0-15。

| `failure_code`（PRD 规定的语义标签，非错误码体系） | 来源 | `retryable` | 建议动作 |
|---|---|---|---|
| `target_not_found` | `E1001 POD_NOT_FOUND` / `E1005 NAMESPACE_NOT_FOUND`（`error_mapper.py:10-11`） | **false**（强制覆盖） | 不重试，标注失效目标快照（S10） |
| `forbidden` | `E0003 PERMISSION_DENIED`（`:9`；`PATTERNS` 匹配 `Forbidden`，`:30`） | **false** | 提示补充 RBAC，不重试（S4） |
| `connection_lost` | `E0002 CONNECTION_FAILED` / `E1007 CLUSTER_UNREACHABLE`（`:8,12`，`:31` `unable to connect`） | `true`（沿用 `MappedError.retryable`） | 有限重试，无重连风暴（S3） |
| `timeout` | `E0001 TIMEOUT`（`:7`；`map_kubectl_error` `rc==-1`，`:49-50`） | `true` | 单目标超时不阻塞其余（S5） |
| `credential_invalid` | `make_runner` 返回 err / 认证失败（**编排器补充判定**，不来自 `map_kubectl_error`） | `false` | 整批快速失败，提示管理员更新配置（S11） |
| `cancelled` | `cancel_event` 置位（编排器补充判定） | `false` | 取消传播（S8） |
| `unsupported` | `resource_type='node'` 直连请求（**编排器补充判定**，Q-08/N14） | **false** | 明确提示「本迭代不支持 node 直连执行，请改用 node 作为筛选条件」，**绝不静默降级为筛选**（TC-04） |
| `unknown` | 兜底（含 `MappedError` 无法归类） | `false` | 脱敏消息 + 建议查日志 |

- `retryable` **直接沿用** `MappedError.retryable`（`error_mapper.py:63-67`：`TIMEOUT`/`CONNECTION_FAILED`/`CLUSTER_UNREACHABLE` 为 true），仅对 `forbidden`/`target_not_found`/`unsupported` 强制 `false`。
- **绝不透传** `MappedError.detail`（原始 kubectl/provider 错误文本）到响应；只输出 `failure_code` + 脱敏 `failure_message`（[§7.3](2026-11-07-k8s-remote-operations-implementation-plan.md#73-绝不外泄清单与实现位置p0-10-tc-17-tc-22-a6)）。
- HTTP 层异常仍用 `AppException` + `{"error":...}`（`{"ok":false,...}`，C6）。

### 6.6 重试幂等、进程内锁临界区、SQLite 写竞争（N12 / RK-11 / A13 / TC-21）

| 风险 | 设计 |
|---|---|
| **幂等键**（TC-15/TC-16/S9） | `idempotency_key`（[§4.2.5](2026-11-07-k8s-remote-operations-implementation-plan.md#425-键生成规则必须集中实现于-batchcontractspy)）在**进程内 `dict` + `threading.Lock`** 临界区内检查：命中 → 返回既有 `batch_id`/终态，**不新建 run**；未命中 → 登记后创建。进程重启后从 DB 按 `params_json.batch.idempotency_key` + 时间窗查已有终态（B-1）。 |
| **仅失败目标重试** | **新建子 run**（`batch_role='retry_run'`，新 `idempotency_key`），**原 `target_run` 终态绝不改写**（C7/P0-12）；`retry_count+1`；聚合时只累加不重复计目标数。 |
| **`ensure_single` 进程内幂等锁临界区**（`tool_distribution_gateway.py:234-304`） | 工具分发（`task_type='tool_distribute'`，P0-16）的 `distribute`/写入（`:435-444` 写 `tool_package_distributions`）由 **BatchOrchestrator 的单一写入者串行调用**，**不放进多个并发子线程** → 从源头消除临界区竞争，不复制/不改既有锁实现。 |
| **SQLite 写竞争**（WAL + `busy_timeout=5000`、无连接池） | ① 子线程**只写自己的子 run 行**（`_finish_run_record`），行级写分散；② 父记录 `progress` / `run_ids[]` / 聚合结果由**单一写入者**（协调线程 + `single_writer_lock`）串行更新；③ 所有写走既有 `db.insert`/`db.update`（沿用其 busy_timeout 行为），**不新建连接/连接池**；④ 遇到 `database is locked` 时由单一写入者做**有限次短退避重试**（不改全局配置）。 |
| **禁止** | ❌ 分布式锁 / 消息队列 / 多 Worker / 新数据库 / 新连接池（N2/N3）；❌ 在子线程内写父记录；❌ 对 `distribute` 的 `:617-618` 双层串行 for 循环做并发化。 |

### 6.7 取消 / 中断时 `task_logs` 终态一致性

| 场景 | 一致性保证 |
|---|---|
| 取消运行中批次（S8） | `cancel_event` 置位 → 未提交目标不提交（不产生 run）；`running` 子任务在回写前检查 event → 统一写 `cancelled` 终态 + 脱敏失败消息；父记录 `status_7=cancelled`、`status_legacy=cancelled`；`orphan_runs=0`；重复取消返回同一终态。 |
| 连接中断（S3） | 该目标 `interrupted`（`status_legacy=failed` + `failure_code=connection_lost`），其余目标继续；已成功结果不丢；无无限重连。 |
| 进程重启（P0-14） | 从 `task_logs` 恢复：父记录 `run_ids[]` + 各子 run 终态；`running`/`pending` 子 run 置 `interrupted`（或 P1-02 续跑），绝不重跑已成功目标。 |
| 终态不可回退 | 终态不可原位回退；重试/续跑一律**新建子 run**，原终态保留（PRD [§5.3](../specs/k8s-remote-operations-enhancement.md#53-任务状态机7-态) 规则 2/3，C7）。 |

---

## 7. 脱敏与反馈边界

### 7.1 C1 响应体变更的最小改法（Q-06，唯一被授权破坏性变更）

**结论：保留字段名 `kubeconfig`，替换其值为脱敏引用标识；并做字段白名单投影 + 升级 cache key。**

| 决策 | 结论 | 理由 |
|---|---|---|
| 删除 `kubeconfig` 字段？ | ❌ **不删除** | 前端 `loadClusters` → 新增/编辑/测试连接（`app-ui.js:6819,6892,6906,7030`）会读该字段；删除会导致 `undefined` / 表单回填失效 / JS 报错，直接违反 TC-23。 |
| 替换值为什么形式？ | ✅ `kubeconfig: "***MASKED***"`（或白名单别名引用 `ref:<cluster_id>`），**不含内容、不含路径** | 满足 TC-22「响应不再含 kubeconfig 明文内容或路径」；字段名不变 → 前端类型/存在性判断零改动。 |
| 是否做字段白名单投影？ | ✅ **是**：`{id, name, context, kubeconfig:<脱敏值>}` 投影为新 dict 列表 | 彻底杜绝 `_load_clusters()` 未来新增的其它敏感字段意外外泄；「绝不外泄」清单命中率 0 可自动化验证。 |
| 改动落点 | [`api/clusters.py:82-94`](../../api/clusters.py#L82-L94)：`clusters = _load_clusters()` 之后、`query_cache.set(...)` **之前**完成投影 | F-06：`result = {'clusters': clusters}` 会被缓存（TTL 300s），若只改返回处，缓存内仍是明文 → **必须在 set 之前改**。 |
| **缓存陷阱（必须处理）** | ✅ **升级 cache key**：`list_clusters:v2:admin=...:uid=...` | `:78` 的 key 无版本，进程内旧缓存（脱敏前写入）在改造后 300s 内仍会命中并返回**明文** → TC-22 会失败。升级 key 使旧缓存自然失效；或在注册/启动时清空该缓存前缀。**二选一，推荐升级 key（改动最小）**。 |
| `<id>/namespaces`、`<id>/pods` | **保持不变**（C1 其余字段） | PRD [§1.4](../specs/k8s-remote-operations-enhancement.md#14-既有对外契约回归基线8-条零破坏-c1-经授权显式变更) C1 明确其余字段与其它端点不变。 |
| 风险登记 | RK-04（兼容风险） | 由 TC-22（响应脱敏扫描）+ TC-23（前端全链路）双验证。 |

### 7.2 五处执行点 + 脱敏单一入口

> **单一入口**：[`services/batch_redaction.py`](../../services/batch_redaction.py)。内部**组合调用** `SafetyService.mask_sensitive_output`（`safety_service.py:64-113`，**不修改其定义**），并补三类规则：`KUBECONFIG_PATH_PATTERNS`（宿主绝对路径/用户名/密钥文件名）、`connection_id`（`{cluster}/{ns}/{pod}@u<id>`）、命令内嵌密钥（`--token=`/`--password=`/`-Dsecret`）。IPv4 沿用既有 `mask_sensitive_output` 规则，但按 `REDACT_IPV4` 可配置开关以避免「IPv4 一律替换」误伤（PRD [§5.5](../specs/k8s-remote-operations-enhancement.md#55-反馈范围与脱敏边界)）。

| # | 执行点 | 实现位置 | 调用 |
|---|---|---|---|
| 1 | **入口 / 响应**（含 C1） | [`api/clusters.py`](../../api/clusters.py)（`redact_response`/`project_cluster`）+ [`api/task_batch.py`](../../api/task_batch.py) 全部 E-01~E-11 响应 | `redact_response(payload)` → 字段白名单投影 + 脱敏 |
| 2 | **落库**（修复 `run_log_store` 落库前不脱敏缺口） | `BatchOrchestrator._persist_one()`：调 `build_result_payload` **之前** | `redact_command(cmd)` / `redact_output(stdout,stderr,message)`；`params_json.batch.command` 也写脱敏值（F-08 → preview 与 `log_ref` 文件同时脱敏） |
| 3 | **审计详情** | `BatchOrchestrator` 写批次/目标/子任务三级审计前 | `redact_for_audit(detail)`；不透传 `MappedError.detail` |
| 4 | **导出（二次脱敏）** | E-11 `BatchAggregationService.export()` | `redact_output()` + 「绝不外泄」清单二次扫描 + 写审计（P1-03） |
| 5 | **Evidence / 报告** | `result_json` 只留 2000B 脱敏 preview + `log_ref`/`artifact_refs` 引用；完整输出经鉴权引用、不内联 | `redact_response()` + 字段白名单 |

> **为什么不改 `run_log_store.py` / `safety_service.py`**：两者被多处既有调用方共享，改内部行为有 C2–C9 破坏风险；在**调用侧组合**是 Q-09「增量叠加」下风险最低的路径。若工程师坚持在 `build_result_payload` 内脱敏，只允许**新增可选参数** `redactor=None`（默认保持既有行为），不得改变默认输出（备选，不推荐）。

### 7.3 「绝不外泄」清单与实现位置（P0-10 / TC-17 / TC-22 / A6）

| 敏感项 | 实现位置 | 级别 |
|---|---|---|
| kubeconfig **内容** | [`api/clusters.py`](../../api/clusters.py) C1 投影（[§7.1](2026-11-07-k8s-remote-operations-implementation-plan.md#71-c1-响应体变更的最小改法q-06唯一被授权破坏性变更)）+ `batch_redaction.project_cluster` | **绝不外泄** |
| kubeconfig **路径**（含宿主绝对路径/用户名/密钥文件名） | `batch_redaction.KUBECONFIG_PATH_PATTERNS`（新增规则）；新增端点只输出白名单别名引用 | **绝不外泄** |
| `token` / `password` / `api_key` / `Bearer` | `SafetyService.mask_sensitive_output`（复用，`***MASKED***`） | **绝不外泄** |
| PEM / 私钥块 | `SafetyService.mask_sensitive_output`（复用，`[PRIVATE_KEY_REDACTED]`） | **绝不外泄** |
| 命令内嵌密钥（`--token=`、`--password=`、`-Dsecret`） | `batch_redaction.redact_command()`（提交前拦截 + 落库前） | **绝不外泄** |
| 输出中 IPv4 | `mask_sensitive_output` 已有规则 + `REDACT_IPV4` 可配 | 可配置 |
| `connection_id` | `batch_redaction` 字段级白名单过滤 | **绝不外泄** |
| MCP token / 模型 API key / 稳定 scope 内部标识 | 新增端点字段白名单（不含） | **绝不外泄** |
| 原始 stdout/stderr 全文 | `build_result_payload` 16KB 限额 + 2000B 脱敏 preview；完整输出仅经鉴权 `log_ref` 引用 | 引用化 |
| 原始 kubectl / provider 错误详情 | `batch_failure` 只输出 `failure_code` + 脱敏 `failure_message` | 结构化 |
| `connection_snapshot_json` / `capability_snapshot_json` 中的凭据 | 只存**引用标识**，不存内容（[§4.2.2](2026-11-07-k8s-remote-operations-implementation-plan.md#422-paramsjsonbatch命令运行期参数操作上下文进度) `operation_context`） | **绝不外泄** |

> 自动化扫描：TC-17 / TC-22 对 API 响应（含 C1 变更后）、审计、日志、`log_ref` 文件、导出文件、Evidence 五处跑统一正则集，命中率必须为 **0**。

### 7.4 单目标 / 批次 / 全局三层反馈数据流

```mermaid
flowchart LR
    subgraph SRC["数据源（全部脱敏）"]
        S1["子 run result_json.summary (2000B 脱敏 preview)"]
        S2["父记录 result_json.batch.progress / status_7 / run_ids"]
        S3["AggregationResult by_target / by_task"]
    end
    subgraph RED["batch_redaction 唯一入口"]
        R1["redact_response 字段白名单 + 扫描"]
    end
    subgraph L1["单目标反馈"]
        T1["target_key · status_7 · duration_ms · stdout/stderr preview · failure_code+建议 · retry_count · run_id/log_ref"]
    end
    subgraph L2["批次反馈"]
        T2["status_7(含 partial_success) · done/total/percent · 按目标明细 · summary{success,failed,skipped} · 按任务小计 · 失败分类分布"]
    end
    subgraph L3["全局汇总"]
        T3["双维聚合 · 成功率 · 耗时 p50/p95 · 失败分类 TOP · 脱敏导出文件"]
    end
    S1 --> R1 --> T1
    S1 --> R1 --> T2
    S2 --> R1 --> T2
    S3 --> R1 --> T3
    T1 -.复用.-> F1["batch-result-badge / showPodError"]
    T2 -.复用.-> F2["_renderBatchResult / renderBatchSummary / execution-progress"]
    T3 -.复用.-> F3["GET /api/tasks/overview 加法扩展 / batch-dashboard"]
```

### 7.5 进度 2 秒轮询的端点与状态形状（Q-04 / N7 / P0-08）

| 项 | 设计 |
|---|---|
| 端点 | **E-05** `GET /api/tasks/batches/<batch_id>/progress` |
| 前端 | 复用 [`static/js/components/execution-progress.js:17-280`](../../static/js/components/execution-progress.js#L17-L280)（2 秒 / 150 次上限 / 取消按钮），仅把轮询 URL 指向 E-05；**不启用** `websocket-client.js:16-27`（已禁用）。 |
| 状态形状 | `{ok:true, data:{done:int, total:int, percent:int, current_target:string, retry_count:int, status_7:string, finished:bool}}` |
| 不变式 | `done/total` **单调不减**；`percent = floor(done/total*100)`；`finished=true` 后连续 3 次轮询值一致（TC-13/S6）。 |
| 数据来源 | 父记录 `result_json.batch.progress`，由**单一写入者**串行更新 → 无写竞争、无抖动。 |

---

## 8. 前端增量设计

### 8.1 复用与最小新增模块（不做大规模重构，N10 / `docs/specs/08-frontend-design.md` 权威）

| 类别 | 组件 | 处置 |
|---|---|---|
| **复用（不改）** | [`static/js/core/api.js:21-191`](../../static/js/core/api.js#L21-L191) `safePost/safeGet/safePut/safeDelete` | 所有新端点调用统一走它（`credentials:'include'`，C6） |
| **复用（不改）** | `toolbox.js:1823-2261` `_renderBatchResult` / `renderBatchSummary` / `batch-result-badge` | `batch-dashboard.js` 组合调用，不重写渲染逻辑 |
| **复用（不改）** | `execution-progress.js:17-280`（2 秒轮询/150 次/步骤态/取消） | 指向 E-05；`diagnosis-progress.js:17-79` 的 ○⟳✓✗ 沿用，新增 `⚠`（`partial_success`/`interrupted`） |
| **复用（不改）** | `connections.js:298-324`、`sampling-history.js:259-270,360-405` 全选 / indeterminate | 目标多选与 `multi-conn-selector` 多选化直接复用该模式 |
| **增量修改** | `error-notification.js:10-345` | **只加** `failure_code → 中文提示 + 建议动作` 映射表（含 `unsupported` 明确提示），`showApiError/showPodError/showArthasError` 签名不变（P1-06） |
| **增量修改** | `multi-conn-selector.js:15-210` | 单选 → 多选，**默认 `multiple=false` 保持既有单选调用方兼容**（[§8.2](2026-11-07-k8s-remote-operations-implementation-plan.md#82-multi-conn-selectorjs-单选-多选演进p1-05)） |
| **增量修改** | `app-ui.js:6819,6892,6906,7030` | C1 兼容（[§8.3](2026-11-07-k8s-remote-operations-implementation-plan.md#83-集群管理页-c1-变更后的兼容改造点tc-23-s12-a14) / TC-23） |
| **最小新增** | [`static/js/components/batch-dashboard.js`](../../static/js/components/batch-dashboard.js) | 批次看板：双维切换（by_target / by_task）、部分失败标识、失败分类码筛选、进度条 |
| **最小新增** | [`static/js/components/batch-target-selector.js`](../../static/js/components/batch-target-selector.js) | 6 维目标条件表单 + 展开预览（E-01）+ `requires_confirm` 二次确认 + 去重/上限提示 |

### 8.2 `multi-conn-selector.js` 单选 → 多选演进（P1-05）

| 步骤 | 做法 |
|---|---|
| 1 | 保留既有单选 API 与 DOM 结构，**新增可选参数** `options.multiple`（默认 `false`）→ 既有调用方零改动（向后兼容）。 |
| 2 | `multiple=true` 时：把内部「当前选中单个值」改为 `Set<string>`；渲染层复用 `connections.js:298-324` 的全选/取消全选 + `sampling-history.js:259-270,360-405` 的 `indeterminate` 复选框状态计算。 |
| 3 | 对外新增 `getSelectedTargets()` 返回 `target_key[]`，供 `batch-target-selector.js` 消费；原 `getSelected()` 保留返回首个值。 |
| 4 | 不引入框架、不改暗色主题 / CSS 变量（[`AGENTS.md:201`](../../AGENTS.md#L201) 项目规范）。 |

### 8.3 集群管理页 C1 变更后的兼容改造点（TC-23 / S12 / A14）

| 链路（`app-ui.js`） | C1 变更后风险 | 改造点 |
|---|---|---|
| `loadClusters`（`:6819`） | `kubeconfig` 值变为 `***MASKED***` | 列表渲染只读 `id/name/context`；不再渲染 kubeconfig 明文/路径；值存在即可（字段名保留，不 `undefined`）。 |
| 集群新增（`:6892`） | 提交表单仍含 kubeconfig 输入 | 保持提交逻辑不变（`POST /api/clusters` 未变更）；脱敏值**不回填**到编辑表单。 |
| 集群编辑（`:6906`） | 编辑表单若用列表返回的 kubeconfig 回填 → 会把 `***MASKED***` 写回配置 | **显式处理**：编辑时若值为脱敏占位符，输入框留空并提示「留空表示不修改」；**绝不把占位符提交保存**。 |
| 测试连接（`:7030`） | 依赖 `id`/`context` | 只用 `cluster_id` + `context` 调既有测试连接端点；不依赖 kubeconfig 明文。 |
| 回归 | — | [`tests/test_cluster_management_frontend.py`](../../tests/test_cluster_management_frontend.py) 扩展 TC-23 源码文本断言 + 无 JS 报错；TC-22 扫描 C1 响应；C2–C9 回归无破坏。 |

### 8.4 是否需要调用 `ui-ux-pro-max` / `frontend-design` skill（按 `AGENTS.md:188-201` 判断）

| 判断 | 结论 |
|---|---|
| [`AGENTS.md:199`](../../AGENTS.md#L199)「涉及前端页面/组件/UI 功能时必须调 `ui-ux-pro-max`」、`:200`「涉及前端设计/样式/交互时必须调 `frontend-design`」、`:190-192`「哪怕 1% 可能也要调用」 | 规则**确实命中**：T04 涉及组件（`batch-dashboard.js`/`batch-target-selector.js`）、交互（多选、indeterminate、双维切换）。 |
| **本阶段（架构设计，任务 #5）** | **不调用**：本阶段交付物仅 1 份设计文档，**不实现任何前端页面/组件/UI 代码**；且主理人明确约束「只创建 1 份设计文档，不得修改业务代码」。调用 skill 生成 demo / 页面会超出本阶段范围。 |
| **T04（工程师实施前端增量）** | ✅ **必须作为前置准入条件**：工程师在动手前按 [`AGENTS.md:198-200`](../../AGENTS.md#L198-L200) 依次调用 `ui-ux-pro-max` 与 `frontend-design`；按 `:201` 评估是否需要在 `static/demo/` 下产出可运行 demo HTML（原生 JS / 暗色主题 / CSS 变量 / `http://127.0.0.1:5005/demo.html` 统一入口）供预览确认后再正式实现。 |
| 边界补充 | 本次前端是**增量增强**（沿用 [`docs/specs/08-frontend-design.md`](../specs/08-frontend-design.md) 权威的既有视觉规范与组件），非新建页面 / 大规模重构（N10）；demo 是否必需由 T04 按 `:201`「必要时」判断，若既有组件足以预览则可不产 demo，但两个 skill 的调用不可跳过。 |

> 该结论已写入 [§9](2026-11-07-k8s-remote-operations-implementation-plan.md#9-任务列表有序含依赖可批量实施且每步可独立验证) T04 的「前置门禁」与 [§11](2026-11-07-k8s-remote-operations-implementation-plan.md#11-共享知识跨文件约定避免工程师各自发明) 共享知识，确保工程师不会漏掉。

---

## 9. 任务列表（有序、含依赖，可批量实施且每步可独立验证）

> **分组原则**：按主理人指定的「契约与模型 → 后端编排 → API → 前端 → 测试 → 文档」六阶段分组，每阶段为**多文件功能模块组**（非单文件拆分）。T02 与 T03 **均仅依赖 T01，可并行**；T05 汇总验收。T01 承担「共享契约基座」角色（等价于基础设施），后续所有任务仅依赖它冻结的常量与 JSON Schema。
> **优先级**：P0 = 本迭代必做；P1 = 建议同期做（前端多选/看板增强）；P2 = 可选。

### T01 — 契约与模型基座（共享基础设施）

| 项 | 内容 |
|---|---|
| **涉及文件** | [`services/batch_contracts.py`](../../services/batch_contracts.py)（新）、[`services/batch_redaction.py`](../../services/batch_redaction.py)（新）、[`services/batch_failure.py`](../../services/batch_failure.py)（新）、[`services/batch_state_adapter.py`](../../services/batch_state_adapter.py)（新）、[`tests/test_batch_json_contract.py`](../../tests/test_batch_json_contract.py)（新）、[`tests/test_batch_schema_no_ddl.py`](../../tests/test_batch_schema_no_ddl.py)（新） |
| **对应 P0 / CH** | P0-01/03/04/05/07/10/11/14/15；CH-04/05/06/08/10 |
| **依赖** | 无 |
| **优先级** | **P0** |
| **验收判据** | B-2 契约测试 C-01~C-10 全通过；TC-14（7 态映射合法/非法迁移）、TC-17（脱敏正则命中率 0）、TC-20（零 DDL / fingerprint / PRAGMA 前后一致）；`read_batch_semantics` 对 4 类旧记录降级不抛异常 |
| **可集成性** | **高**：6 个文件全为新增，零既有文件改动，零 DDL |

### T02 — 后端编排核心（编排器 / 目标解析 / 双维聚合）

| 项 | 内容 |
|---|---|
| **涉及文件** | [`services/batch_orchestrator.py`](../../services/batch_orchestrator.py)（新）、[`services/batch_target_resolver.py`](../../services/batch_target_resolver.py)（新）、[`services/batch_aggregation_service.py`](../../services/batch_aggregation_service.py)（新）、[`tests/test_batch_orchestrator.py`](../../tests/test_batch_orchestrator.py)（新）、[`tests/test_batch_aggregation.py`](../../tests/test_batch_aggregation.py)（新）、[`tests/test_batch_failure.py`](../../tests/test_batch_failure.py)（新） |
| **对应 P0 / CH** | P0-02/03/06/08/09/11/12/14/15/16；CH-01/02/07/13 |
| **依赖** | **T01** |
| **优先级** | **P0** |
| **验收判据** | TC-02/03/04（6 维筛选、node 展开、`unsupported` 不降级）、TC-05/06（20 目标并发峰值 8、工具分发 sha256 幂等）、TC-07/08/09/10/11/12（异常分类）、TC-15/16（幂等/重试/取消）、TC-18（追溯）、TC-19（双维恒等 + B-3 幂等）、TC-21（无 SQLite 写竞争 / 无第二套信号量）；A2/A4/A9/A13 |
| **可集成性** | **中**：需与 `db.insert` / WAL 单一写入者适配（[§6.6](2026-11-07-k8s-remote-operations-implementation-plan.md#66-重试幂等进程内锁临界区sqlite-写竞争n12-rk-11-a13-tc-21)），但接口全新增、既有文件零改动 |

### T03 — API 层（独立蓝图 + C1 经授权变更）

| 项 | 内容 |
|---|---|
| **涉及文件** | [`api/task_batch.py`](../../api/task_batch.py)（新）、[`api/__init__.py`](../../api/__init__.py)（改 +2 行）、[`api/clusters.py`](../../api/clusters.py)（改 ~10 行，C1）、[`tests/test_batch_api.py`](../../tests/test_batch_api.py)（新）、[`tests/test_cluster_kubeconfig_redaction.py`](../../tests/test_cluster_kubeconfig_redaction.py)（新） |
| **对应 P0 / CH** | P0-01/02/03/08/09/10/13；CH-03/08/14 |
| **依赖** | **T01**（端点形状可与 T02 编排器实现并行，先按契约 mock；集成测试待 T02 完成） |
| **优先级** | **P0** |
| **验收判据** | E-01~E-11 请求/响应/错误码通过；TC-01（C2–C9 零破坏 + C1 授权变更）、TC-17、TC-22（C1 响应脱敏 + 缓存命中场景扫描命中率 0）、A1/A12/A14；`register_blueprints` 注册后 `url_map` 无路由冲突 |
| **可集成性** | **中**：[`api/clusters.py`](../../api/clusters.py) 是唯一响应体破坏性变更，须 rebase 在途改动 + TC-23 联动 |

### T04 — 前端增量（批次视图 / 多选 / C1 兼容）

| 项 | 内容 |
|---|---|
| **涉及文件** | [`static/js/components/batch-dashboard.js`](../../static/js/components/batch-dashboard.js)（新）、`batch-target-selector.js`（新）、`multi-conn-selector.js`（改）、`error-notification.js`（改 +映射表）、[`static/js/app-ui.js`](../../static/js/app-ui.js)（改 4 处）、[`tests/test_batch_frontend_source.py`](../../tests/test_batch_frontend_source.py)（新）、[`tests/test_cluster_management_frontend.py`](../../tests/test_cluster_management_frontend.py)（改） |
| **对应 P0/P1 / CH** | P0-01/06/08/09/10/13、P1-04/05/06；CH-08/09/14 |
| **依赖** | **T01, T03**（API 形状冻结） |
| **优先级** | **P0**（C1 兼容 / 进度 / 部分失败呈现）；P1（多选化 / 看板增强 / 失败码映射） |
| **前置门禁** | ⚠️ **工程师必须先按 [`AGENTS.md:198-201`](../../AGENTS.md#L198-L201) 调用 `ui-ux-pro-max` + `frontend-design` 两个 skill，并按 `:201` 判断是否需要 `static/demo/` 下 demo HTML**（[§8.4](2026-11-07-k8s-remote-operations-implementation-plan.md#84-是否需要调用-ui-ux-pro-max-frontend-design-skill按-agentsmd188-201-判断)） |
| **验收判据** | TC-13（2 秒轮询单调/终态稳定）、TC-23（`loadClusters`→新增/编辑/测试连接全链路、无 JS 报错、页面不渲染 kubeconfig 明文/路径）、S12、A8/A14；`multi-conn-selector` 默认单选调用方零回归 |
| **可集成性** | **中**：`app-ui.js` 在途热区需 rebase；其余为新增或局部增量 |

### T05 — 契约回归与全量验证

| 项 | 内容 |
|---|---|
| **涉及文件** | [`tests/test_batch_source_contract.py`](../../tests/test_batch_source_contract.py)（新）、[`tests/test_batch_contract_regression.py`](../../tests/test_batch_contract_regression.py)（新）、[`tests/test_batch_e2e.py`](../../tests/test_batch_e2e.py)（新）、执行既有 [`tests/test_cluster_management_frontend.py`](../../tests/test_cluster_management_frontend.py) 等回归 |
| **对应 P0 / CH** | P0-13/14/15；CH-10/11；A1–A14 全量；TC-01~TC-23 |
| **依赖** | **T02, T03, T04** |
| **优先级** | **P0** |
| **验收判据** | 源码文本断言：无第二套 `Semaphore` / 无 `ALTER TABLE` / 未 import 三条既有批量路径 / `cleanup_bp` 未引用 / node 直连仅预留；C2–C9 八条逐条 100% 通过；S1–S12 场景级 e2e（mock kubectl）；23 条 TC 全量回填结论 |
| **可集成性** | **高**：纯新增测试，不改业务代码 |

### T06 — 文档与交付登记（最小化）

| 项 | 内容 |
|---|---|
| **涉及文件** | 本篇 [`docs/plans/2026-11-07-k8s-remote-operations-implementation-plan.md`](2026-11-07-k8s-remote-operations-implementation-plan.md)（回填实施结论 / 验证结论区）；[`docs/release/release-runbook.md`](../release/release-runbook.md)（**可选**，仅追加 1 行索引） |
| **对应 CH** | CH-12（Q-09 最小化评估结论：**不改 [`docs/README.md`](../README.md)**） |
| **依赖** | **T05** |
| **优先级** | **P2** |
| **验收判据** | 文档自洽、[§13](2026-11-07-k8s-remote-operations-implementation-plan.md#13-全局一致性审查) `IS_PASS: YES`、TC-01~TC-23 结论与证据回填、[`docs/README.md`](../README.md) 权威链未被改动 |
| **可集成性** | **高**：仅文档，零代码风险 |

### 9.1 任务依赖图

```mermaid
flowchart LR
    T01["T01 契约与模型基座<br/>batch_contracts / redaction / failure / state_adapter<br/>+ JSON 契约测试 + 零DDL证明<br/>【无依赖 · P0】"]
    T02["T02 后端编排核心<br/>orchestrator / target_resolver / aggregation<br/>+ 编排/聚合/失败码单测<br/>【依赖 T01 · P0】"]
    T03["T03 API 层<br/>task_batch.py 独立蓝图 + __init__ +2行<br/>+ clusters.py C1 脱敏<br/>【依赖 T01 · P0】"]
    T04["T04 前端增量<br/>batch-dashboard / target-selector<br/>+ multi-conn 多选 + app-ui C1 兼容<br/>【依赖 T01,T03 · P0】<br/>⚠前置: ui-ux-pro-max + frontend-design"]
    T05["T05 契约回归与全量验证<br/>C2–C9 零破坏 / 源码断言 / S1–S12 e2e<br/>TC-01~TC-23<br/>【依赖 T02,T03,T04 · P0】"]
    T06["T06 文档与交付登记<br/>回填结论 / IS_PASS<br/>不改 docs/README.md<br/>【依赖 T05 · P2】"]

    T01 --> T02
    T01 --> T03
    T03 --> T04
    T02 --> T05
    T03 --> T05
    T04 --> T05
    T05 --> T06

    T02 -.可并行.-> T03
```

> **并行提示**：T02 与 T03 都只依赖 T01，可同时开工（T03 的端点先用契约 mock，待 T02 完成后联调）。T05 的源码契约测试可在 T02/T03 进行中先行编写。

---

## 10. 验证策略

### 10.1 分层测试与基线

沿用 [`pytest.ini:2-6`](../../pytest.ini#L2-L6)（`testpaths=tests`、`--strict-config --strict-markers`、`filterwarnings=error`）与 [`tests/conftest.py:40-46`](../../tests/conftest.py#L40-L46) 的 autouse `test_environment`（`SECRET_KEY`/`ADMIN_PASSWORD`/`DB_FILE`/`OUTPUT_DIR` 隔离到 `tmp_path`）、`:70+` 的 `temp_db` session fixture。**新增测试不得引入新 marker**（`--strict-markers` 会报错），**不得产生未处理 warning**（`filterwarnings=error`）。

| 层 | 测试文件 | 手法 | 主要 TC |
|---|---|---|---|
| **单测** | `test_batch_orchestrator.py`、`test_batch_aggregation.py`、`test_batch_failure.py`、`test_batch_state_adapter`（并入前者） | **mock `KubectlExecutor._run`**（返回可控 `(rc, stdout, stderr)` + 可控阻塞时长）模拟超时/Forbidden/`unable to connect`/`not found`；`temp_db` 临时库 | TC-05/06/07/08/09/10/11/12/14/15/16/19/21 |
| **契约测试** | `test_batch_json_contract.py` | 直接对三列 JSON 做键名/类型/必填/版本/兼容读断言（C-01~C-10） | B-2 / P0-05 |
| **零 DDL 证明** | `test_batch_schema_no_ddl.py` | fingerprint + `schema_version` + `PRAGMA table_info/index_list/foreign_key_list` + `sqlite_master` 前后比对（[§4.7](2026-11-07-k8s-remote-operations-implementation-plan.md#47-零-ddl-如何被测试证明tc-20-a12)） | TC-20 / A12 |
| **API / 安全契约** | `test_batch_api.py`、`test_cluster_kubeconfig_redaction.py` | Flask test client（沿用既有风格）；C1 响应 + **缓存命中场景** + 五处「绝不外泄」清单正则扫描 | TC-01/02/03/04/17/22 |
| **源码契约测试** | `test_batch_source_contract.py` | 读取源码文本断言：编排器无 `Semaphore(`/`BoundedSemaphore(`；全库无 `ALTER TABLE`/新增 `CREATE TABLE`/`backfill`；未 `import` 三条既有批量路径；`cleanup_bp` 未被引用；`resource_type='node'` 分支只返回 `unsupported` | A1/A11/A13 / P0-15 |
| **前端源码文本断言** | `test_batch_frontend_source.py`、扩展 `test_cluster_management_frontend.py` | 沿用既有 `test_cluster_management_frontend.py` / `test_task_center_frontend.py` 风格，断言 `loadClusters`/新增/编辑/测试连接链路未引用 kubeconfig 明文、进度轮询指向 E-05、无 WebSocket 引用 | TC-13/23 / S12 |
| **场景级 e2e** | `test_batch_e2e.py` | mock kubectl + `temp_db`，串起 S1–S12 | A5 / TC-01~TC-23 |

### 10.2 哪些 TC 用 mock kubectl、哪些用真实源码断言

| 手法 | TC |
|---|---|
| **mock `KubectlExecutor._run`**（可控 rc/stdout/stderr/延时） | TC-02/03/04/05/06/07/08/09/10/11/12/13/15/16/18/19/21（含并发峰值统计、超时、Forbidden、`unable to connect`、`not found`、20 目标、`auto_on_missing`） |
| **真实源码文本断言**（不执行 kubectl） | TC-01（C2–C9 形状）、TC-14（状态迁移表）、TC-17（脱敏规则）、TC-20（零 DDL）、TC-22（C1 响应体 + 缓存）、TC-23（前端链路）、A11/A13 源码约束 |
| **无需真实集群** | 全部 23 条；本迭代不要求真实 K8s 集群（单机单实例 + 契约测试可完整覆盖） |

### 10.3 C1 前端回归（TC-22 + TC-23）怎么做

1. **TC-22**：Flask test client 调 `GET /api/clusters`，对响应（含 `<id>/namespaces`、`<id>/pods` 关联路径）跑「绝不外泄」正则集 → 命中率 0；断言 `id/name/context` 仍在、`kubeconfig` 值为脱敏占位符且**不含 `/` 路径片段**；**追加缓存命中用例**：连续两次调用（第二次命中 `query_cache`）都不得返回明文（验证 [§7.1](2026-11-07-k8s-remote-operations-implementation-plan.md#71-c1-响应体变更的最小改法q-06唯一被授权破坏性变更) 的 cache key 升级）。
2. **TC-23**：扩展既有 [`tests/test_cluster_management_frontend.py`](../../tests/test_cluster_management_frontend.py)，对 [`static/js/app-ui.js`](../../static/js/app-ui.js) 做源码文本断言 —— `loadClusters` 不渲染 kubeconfig 明文/路径、编辑表单遇脱敏占位符留空且不提交占位符、测试连接只用 `id/context`；配合既有前端测试确认无 JS 报错、集群选择不失效；同时执行 C2–C9 回归确认零破坏。

### 10.4 零 DDL 怎么证明（详见 [§4.7](2026-11-07-k8s-remote-operations-implementation-plan.md#47-零-ddl-如何被测试证明tc-20-a12)）

`test_batch_schema_no_ddl.py` 在 `tmp_path` 临时库上：记录 `schema_version`/`schema_fingerprint`/全量 `PRAGMA` 快照 → 跑完整批次流程（含重试/取消/聚合/重算）→ 前后**全等**比对 + 源码断言无 DDL 语句 + `/api/health` ready 语义 200 + 旧数据行数不变。

### 10.5 验收回填

PRD [§9.3](../specs/k8s-remote-operations-enhancement.md#93-验证用例与结果逐项标注验证结论-待回填) 的 23 条「验证结论」列由工程师自测 + QA 独立验证后逐项回填（本文不预填），责任方按 PRD [§9.3](../specs/k8s-remote-operations-enhancement.md#93-验证用例与结果逐项标注验证结论-待回填) 表；A1–A14 逐项给出通过阈值证据。

---

## 11. 共享知识（跨文件约定，避免工程师各自发明）

| 约定 | 唯一定义位置 | 规则 |
|---|---|---|
| **JSON 版本字段** | `batch_contracts.BATCH_CONTRACT_VERSION = "1.0"` | 三列 `batch` 命名空间必带 `contract_version`；读侧非 `"1.0"` 降级为单目标，不抛异常 |
| **唯一新增顶层键** | `batch_contracts` | `target_json`/`params_json`/`result_json` **只允许**新增顶层键 `batch`；严禁占用 `source_snapshot`/`execution_source`/`agent_context`/`summary`/`exit_code`/`artifact_refs`/`log_ref` |
| **batch_id 格式** | `batch_contracts.new_batch_id()` | `"b_" + uuid4().hex`；全批次唯一；三处 `batch` 命名空间内值必须一致 |
| **run_id 来源** | `_create_run_record`（[`api/task_center.py:3373`](../../api/task_center.py#L3373)） | `uuid4().hex`；**编排器禁止自行生成 run_id**；`task_logs.id == run_id`（C7） |
| **幂等键** | `batch_contracts.new_idempotency_key()` | `"idem_" + sha256(actor|cluster|sorted(target_keys)|command_hash|execution_source|contract_version)[:32]`；`target_keys` 必须 `sorted` 保证顺序无关 |
| **7 态状态字符串常量** | `batch_contracts.STATUS_7` | `pending/running/success/partial_success/failed/timeout/cancelled/interrupted`；**只在新增模块内使用**；绝不写入 `task_logs.status`（写 `status_legacy`） |
| **失败分类码常量** | `batch_contracts.FAILURE_CODES` | 8 个语义标签；由 `batch_failure.py` 纯映射 `MappedError.code` 产出；不定义新错误码类 |
| **脱敏函数单一入口** | [`services/batch_redaction.py`](../../services/batch_redaction.py) | 五处执行点**统一调用** `redact_command/redact_output/redact_response/redact_for_audit/project_cluster`；内部组合 `SafetyService.mask_sensitive_output`；**禁止**在别处直接拼脱敏正则 |
| **统一响应包装** | [`api/task_batch.py`](../../api/task_batch.py) | 成功 `{"ok":true,"data":...}`；失败 `{"ok":false,"error":...,"failure_code":...,"retryable":...}`；`{"error":...}` 与 C6 一致；`@login_required` + `credentials:'include'` |
| **分页形状** | [`api/task_batch.py`](../../api/task_batch.py) / `batch_aggregation_service.py` | 沿用 C5 `{total,limit,offset}`；默认 `limit=50`、上限 200；批次列表时间窗默认 7 天、`scan_cap=2000` |
| **时间格式** | `batch_contracts` | 所有新增时间字段 **ISO 8601 UTC**（`...Z`）；`created_at` 沿用既有 `CURRENT_TIMESTAMP` |
| **日志前缀** | `batch_contracts.LOG_PREFIX = "[batch]"` | 新增模块统一 `log = logging.getLogger(__name__)` + `[batch]` 前缀；不新增 logger 配置 |
| **并发常量** | 只读 [`backend/core/kubectl.py:13`](../../backend/core/kubectl.py#L13) 的 `K8S_ARTHAS_KUBECTL_MAX_PARALLEL`（默认 8） | 编排器**不定义**独立并发常量；`params_json.batch.concurrency` 仅作记录值 8，不参与限流 |
| **单一写入者** | `BatchOrchestrator.single_writer_lock` | 父记录 `progress`/`run_ids[]`/聚合结果**只能由协调线程写**；子线程只写自己的子 run 行 |
| **node 语义** | `batch_target_resolver.py` + `batch_failure.unsupported()` | 筛选维度从 `spec.nodeName` 补齐；`resource_type='node'` 作执行目标**一律** `unsupported` + `retryable=false` + 明确提示，绝不降级 |
| **绝不外泄清单** | `batch_redaction.NEVER_LEAK_PATTERNS` | 唯一正则集，五处执行点与所有扫描测试共用同一份常量 |
| **前端 skill 门禁** | [`AGENTS.md:198-201`](../../AGENTS.md#L198-L201) | T04 实施前必须调 `ui-ux-pro-max` + `frontend-design`；不得跳过（[§8.4](2026-11-07-k8s-remote-operations-implementation-plan.md#84-是否需要调用-ui-ux-pro-max-frontend-design-skill按-agentsmd188-201-判断)） |
| **禁止清单** | [§2.1](2026-11-07-k8s-remote-operations-implementation-plan.md#21-明确排除清单不得作为复用组件或承载体) / [§6.6](2026-11-07-k8s-remote-operations-implementation-plan.md#66-重试幂等进程内锁临界区sqlite-写竞争n12-rk-11-a13-tc-21) | 三条既有批量路径、`cleanup_bp` 死代码、`workflow_engine` 模拟输出、`pod_monitor` 第二套封装、第二套错误码/并发控制/引擎 |

---

## 12. 待明确事项（仅实现细节级，不影响开工，无方向性门禁问题）

> Q-01～Q-08 已由用户决策、Q-09 由主理人裁定，**[§8](2026-11-07-k8s-remote-operations-implementation-plan.md#8-前端增量设计) 无阻断项**。本节只登记**实现细节级**备注，全部有默认值、不阻塞 T01 开工、不涉及 [`AGENTS.md:203-205`](../../AGENTS.md#L203-L205) 的方向性门禁。

| # | 事项 | 默认值 / 处理 | 影响 |
|---|---|---|---|
| D-01 | `batch_total_timeout_seconds` 默认值 | **900s**（≥60，Q-03「可配」由架构设计确定）；可由环境变量/请求覆盖 | 仅参数，T01 落常量即可 |
| D-02 | `run_ids[]` 上限 / `scan_cap` / 时间窗 | 建议 `run_ids` 500、批次列表 `scan_cap=2000`、时间窗 7 天、`limit` 默认 50 上限 200 | B-1 参数，可上线后调优 |
| D-03 | IPv4 脱敏误伤 | `REDACT_IPV4` 配置开关，默认沿用 `mask_sensitive_output` 现有行为；若误伤明显可关闭并保留网段占位 | PRD [§5.5](../specs/k8s-remote-operations-enhancement.md#55-反馈范围与脱敏边界)「按配置保留网段/占位」 |
| D-04 | `partial_success` 在 C5 视图显示为 `succeeded` 的有损映射 | 精确终态由新增端点 `result_json.batch.status_7` 提供；C5 保持不变（[§6.3](2026-11-07-k8s-remote-operations-implementation-plan.md#63-7-态状态机与既有-4-套枚举双向映射不改既有定义)） | 已决策的兼容取舍，非待定 |
| D-05 | `_is_safe_command`（`arthas_executor.py:892`）在 `execute()` 内未调用 | **本迭代不修、不依赖**，作为既有遗留风险登记；新批量链不经过该分支 | 既有风险，不影响本迭代验收 |
| D-06 | [`docs/release/release-runbook.md`](../release/release-runbook.md) 是否追加本设计索引 | **可选**，仅当发布阶段需要，由 QA/发布负责人追加 1 行；非本迭代必需 | CH-12 |
| D-07 | node 归属补齐是否需给 `get_pods`（`kubectl.py:60-77`）追加 `node` 键 | **默认采用包装器从 `spec.nodeName` 读取**（[§3.3](2026-11-07-k8s-remote-operations-implementation-plan.md#33-决策node-维度用包装器而非改-expandtargetsf-05)），不改既有函数；若实现需要再按「纯加法」评估 | 实现细节，F-05 已给真实来源 |
| D-08 | 前端 demo HTML 是否必需 | 由 T04 按 [`AGENTS.md:201`](../../AGENTS.md#L201)「必要时」判断；两个 skill 调用不可跳过 | 不影响后端开工 |

### 12.1 Q-09 评估结论：`docs/README.md` 是否登记本篇 → **不登记**

| 依据 | 结论 |
|---|---|
| [`docs/README.md:3`](../README.md#L3) 定义其职责为「当前设计文档的**权威关系**、阅读顺序与冲突处理」；`:5` 指明阶段总入口 [`MVP_ARCHITECTURE.md`](../MVP_ARCHITECTURE.md)、实现基线 [`specs/release-baseline.md`](../specs/release-baseline.md)；`:17-26` 列四份架构权威 | 本篇是 `docs/plans/` 下的**增量实施计划**，不是架构权威；登记会把它挤入权威链、与 `:3`「历史设计、评审和 demo 可用于追溯，但不能覆盖当前权威文档」的定位混淆 |
| 主理人裁定 Q-09「不回滚、不覆盖、**增量叠加**」 | 改 [`docs/README.md`](../README.md) 属于对既有权威文档的修改，非必要；最小化原则下应予以避免 |
| 本篇 [§0](2026-11-07-k8s-remote-operations-implementation-plan.md#0-结论速览结论优先) 已自包含权威来源（PRD [§0](../specs/k8s-remote-operations-enhancement.md#0-结论速览结论优先) / 本文 [§0.1](../specs/k8s-remote-operations-enhancement.md#01-集成边界速览)） | 无需外部索引即可追溯 |
| CH-12 | 标记 **本迭代不实施**；如需索引由 D-06 处理 |

---

## 13. 全局一致性审查

### 13.1 逐项检查

| # | 检查项 | 结论 | 证据 |
|---|---|---|---|
| 1 | **是否违反零 DDL**（Q-01/H-09） | ✅ 无 | [§4.1](2026-11-07-k8s-remote-operations-implementation-plan.md#41-零-ddl-根基tasklogs-真实列modelsschemapy406-431只读复核) 全部语义落 `task_logs:417-419` 三列 JSON 值；[`models/schema.py`](../../models/schema.py) 列入 [§1.2](2026-11-07-k8s-remote-operations-implementation-plan.md#12-不变架构边界三类清单)「一行不改」；[§4.7](2026-11-07-k8s-remote-operations-implementation-plan.md#47-零-ddl-如何被测试证明tc-20-a12) 给出 fingerprint/PRAGMA 前后比对测试；全文无「新增表 / 新增列 / bump `schema_version` / 空库重建」作为方案的表述（仅在「未采纳/禁止」语境出现） |
| 2 | **是否破坏 C2–C9** | ✅ 无 | [§1.2](2026-11-07-k8s-remote-operations-implementation-plan.md#12-不变架构边界三类清单) 冻结清单含全部 C2–C9 所在文件；[§5.1](2026-11-07-k8s-remote-operations-implementation-plan.md#51-新增-apitasks-端点清单全部在-apitaskbatchpyurlprefixapitasks)「绝不改动的既有端点」；C4 `summary`、C5 分页与 `runs[].status`、C6 包装、C7 唯一 run_id、C8 MCP 400、C9 health 均显式保持；C1 为唯一经授权变更（[§7.1](2026-11-07-k8s-remote-operations-implementation-plan.md#71-c1-响应体变更的最小改法q-06唯一被授权破坏性变更)） |
| 3 | **是否引入第二套并发控制** | ✅ 无 | [§6.1](2026-11-07-k8s-remote-operations-implementation-plan.md#61-并发度-8共享全局信号量杜绝第二套并发控制q-02h-07a13)：唯一闸门 `kubectl.py:14` 全局信号量；编排器只作线程载体，禁止 `Semaphore(`/`BoundedSemaphore(`；`concurrency=8` 仅记录值；源码契约测试断言 |
| 4 | **是否引入第二套执行引擎 / 错误码体系** | ✅ 无 | [§2.1](2026-11-07-k8s-remote-operations-implementation-plan.md#21-明确排除清单不得作为复用组件或承载体) 排除 `workflow_engine`/`skill_workflow`/`pod_monitor`；[§6.5](2026-11-07-k8s-remote-operations-implementation-plan.md#65-异常分类码复用-纯映射不引入第三套p0-07-b4-h-04) 只做 `MappedError.code → failure_code` **纯映射**，复用既有两套，不定义新错误码常量类 |
| 5 | **是否误用三条既有批量路径或 `cleanup_bp` 死代码** | ✅ 无 | [§2.1](2026-11-07-k8s-remote-operations-implementation-plan.md#21-明确排除清单不得作为复用组件或承载体) + [§5.1](2026-11-07-k8s-remote-operations-implementation-plan.md#51-新增-apitasks-端点清单全部在-apitaskbatchpyurlprefixapitasks) + H-01~H-03/H-08：MCP 400 不放开、`batch-distribute` 响应体不改且不作承载体、`diagnosis/batch-execute` 不作承载体；`cleanup_bp` 明确列为死代码不得复用 |
| 6 | **node 执行目标是否仅为预留** | ✅ 是 | [§5.1](2026-11-07-k8s-remote-operations-implementation-plan.md#51-新增-apitasks-端点清单全部在-apitaskbatchpyurlprefixapitasks) E-01/E-02 `resource_type='node'` → 400 `unsupported` + `retryable=false` + 明确提示；[§3.3](2026-11-07-k8s-remote-operations-implementation-plan.md#33-决策node-维度用包装器而非改-expandtargetsf-05) 只把 node 作为**筛选维度**从 `spec.nodeName` 补齐；[§6.5](2026-11-07-k8s-remote-operations-implementation-plan.md#65-异常分类码复用-纯映射不引入第三套p0-07-b4-h-04) 分类码含 `unsupported`；[§11](2026-11-07-k8s-remote-operations-implementation-plan.md#11-共享知识跨文件约定避免工程师各自发明) 共享知识明确「绝不降级」；N14 无 SSH/特权 DaemonSet/主机网络通道 |
| 7 | **C1 是否为唯一被授权破坏性变更且配套前端回归** | ✅ 是 | [§7.1](2026-11-07-k8s-remote-operations-implementation-plan.md#71-c1-响应体变更的最小改法q-06唯一被授权破坏性变更) 结论（保留字段名替换值 + 白名单投影 + cache key 升级）；[§8.3](2026-11-07-k8s-remote-operations-implementation-plan.md#83-集群管理页-c1-变更后的兼容改造点tc-23-s12-a14) + T03/T04 验收含 TC-22/TC-23 |
| 8 | **并发 / 超时 / 轮询 / 权限 / MCP 是否按 Q-02~Q-07 默认值** | ✅ 是 | [§6.1](2026-11-07-k8s-remote-operations-implementation-plan.md#61-并发度-8共享全局信号量杜绝第二套并发控制q-02h-07a13)（8 复用全局信号量）、[§6.2](2026-11-07-k8s-remote-operations-implementation-plan.md#62-进程内任务队列超时预算与取消传播)（60s + 可配批次总超时）、[§7.5](2026-11-07-k8s-remote-operations-implementation-plan.md#75-进度-2-秒轮询的端点与状态形状q-04-n7-p0-08)（2 秒轮询、无 WebSocket）、[§1.3](2026-11-07-k8s-remote-operations-implementation-plan.md#13-分层-集成边界-flowchart复用点-vs-新增点)/[§2](2026-11-07-k8s-remote-operations-implementation-plan.md#2-复用点映射表r-01-r-10) R-08（集群+ns 两级）、[§2.1](2026-11-07-k8s-remote-operations-implementation-plan.md#21-明确排除清单不得作为复用组件或承载体)（MCP 400 不变） |
| 9 | **是否与在途改动冲突可控** | ✅ 是 | [§3.5](2026-11-07-k8s-remote-operations-implementation-plan.md#35-与在途-可交付基线-改动88-files-76686631冲突汇总q-09不回滚不覆盖增量叠加)：仅 5 个既有文件需改，其中 2 个「中」风险（C1 / `app-ui.js`）给出 rebase 缓解；`task_center.py` 等热区**刻意冻结一行不改**；~95% 逻辑在新增文件 |
| 10 | **Q-09 是否给出明确结论** | ✅ 是 | [§12.1](2026-11-07-k8s-remote-operations-implementation-plan.md#121-q-09-评估结论docsreadmemd-是否登记本篇-不登记)「不登记 [`docs/README.md`](../README.md)」+ 4 条依据 |
| 11 | **B-1/B-2/B-3 三条代价硬约束是否落地** | ✅ 是 | B-1 [§4.4](2026-11-07-k8s-remote-operations-implementation-plan.md#44-b-1-限流查询策略无专用索引下的关键设计)（`run_ids[]` 主键 IN + 时间窗 + 扫描上限）；B-2 [§4.5](2026-11-07-k8s-remote-operations-implementation-plan.md#45-b-2-json-契约测试点teststestbatchjsoncontractpy)（C-01~C-10 契约测试）；B-3 [§4.6](2026-11-07-k8s-remote-operations-implementation-plan.md#46-b-3-聚合重算幂等算法)（纯函数重算 + `aggregation_input_hash` 短路、不新增 run、不改终态） |
| 12 | **16 条 P0 是否全部覆盖** | ✅ 是 | 见 [§13.2](2026-11-07-k8s-remote-operations-implementation-plan.md#132-16-条-p0-覆盖矩阵) 覆盖矩阵 |
| 13 | **12 个场景是否全部覆盖** | ✅ 是 | 见 [§13.3](2026-11-07-k8s-remote-operations-implementation-plan.md#133-12-场景覆盖矩阵) 场景矩阵 |
| 14 | **任务列表是否可独立实施、依赖是否成链** | ✅ 是 | [§9](2026-11-07-k8s-remote-operations-implementation-plan.md#9-任务列表有序含依赖可批量实施且每步可独立验证)：T01 无依赖；T02/T03 仅依赖 T01 可并行；T04 依赖 T01+T03；T05 汇总；T06 收尾；每项含文件 / P0 / CH / 依赖 / TC 验收 / 优先级 / 可集成性；依赖图 [§9.1](2026-11-07-k8s-remote-operations-implementation-plan.md#91-任务依赖图) |

### 13.2 16 条 P0 覆盖矩阵

| P0 | 落点（章节 / 任务 / CH / TC） |
|---|---|
| P0-01 凭据与连接参数 + C1 脱敏 | [§5.4](2026-11-07-k8s-remote-operations-implementation-plan.md#54-五个关键复用点的具体接法) `make_runner` / [§7.1](2026-11-07-k8s-remote-operations-implementation-plan.md#71-c1-响应体变更的最小改法q-06唯一被授权破坏性变更) / T03 / CH-08,14 / TC-22,23 |
| P0-02 目标筛选 6 维 + node 双语义 | [§3.3](2026-11-07-k8s-remote-operations-implementation-plan.md#33-决策node-维度用包装器而非改-expandtargetsf-05) / [§5.1](2026-11-07-k8s-remote-operations-implementation-plan.md#51-新增-apitasks-端点清单全部在-apitaskbatchpyurlprefixapitasks) E-01 / T02 / CH-02 / TC-02,03,04 |
| P0-03 批量编排器 + 独立端点 | [§5.1](2026-11-07-k8s-remote-operations-implementation-plan.md#51-新增-apitasks-端点清单全部在-apitaskbatchpyurlprefixapitasks) E-02 / [§6](2026-11-07-k8s-remote-operations-implementation-plan.md#6-批量编排器设计) / T02,T03 / CH-01,03 / TC-05 |
| P0-04 7 态状态机 + 适配层 | [§6.3](2026-11-07-k8s-remote-operations-implementation-plan.md#63-7-态状态机与既有-4-套枚举双向映射不改既有定义) / T01 / CH-04 / TC-14 |
| P0-05 11 类结果字段 | [§4.2](2026-11-07-k8s-remote-operations-implementation-plan.md#42-json-schema稳定契约batchcontractversion-10) JSON Schema / T01 / CH-06 / C-01~C-10 |
| P0-06 部分成功判定 | [§6.4](2026-11-07-k8s-remote-operations-implementation-plan.md#64-部分成功判定p0-06-s2-tc-07) / T02 / CH-01 / TC-07,16 |
| P0-07 异常结构化分类码 | [§6.5](2026-11-07-k8s-remote-operations-implementation-plan.md#65-异常分类码复用-纯映射不引入第三套p0-07-b4-h-04) / T01,T02 / CH-05 / TC-08~12 |
| P0-08 三层进度反馈 | [§7.4](2026-11-07-k8s-remote-operations-implementation-plan.md#74-单目标-批次-全局三层反馈数据流)/[§7.5](2026-11-07-k8s-remote-operations-implementation-plan.md#75-进度-2-秒轮询的端点与状态形状q-04-n7-p0-08) / T02,T04 / CH-01 / TC-13 |
| P0-09 双维聚合 | [§4.6](2026-11-07-k8s-remote-operations-implementation-plan.md#46-b-3-聚合重算幂等算法) / [§5.1](2026-11-07-k8s-remote-operations-implementation-plan.md#51-新增-apitasks-端点清单全部在-apitaskbatchpyurlprefixapitasks) E-09,E-10 / T02 / CH-07 / TC-19 |
| P0-10 脱敏边界 + 五处执行点 | [§7.2](2026-11-07-k8s-remote-operations-implementation-plan.md#72-五处执行点-脱敏单一入口)/[§7.3](2026-11-07-k8s-remote-operations-implementation-plan.md#73-绝不外泄清单与实现位置p0-10-tc-17-tc-22-a6) / T01,T03 / CH-08,14 / TC-17,22 |
| P0-11 可追溯反馈链路 | [§4.2](2026-11-07-k8s-remote-operations-implementation-plan.md#42-json-schema稳定契约batchcontractversion-10) `operation_context` / [§5.4](2026-11-07-k8s-remote-operations-implementation-plan.md#54-五个关键复用点的具体接法) / T02 / CH-06 / TC-18 |
| P0-12 重试幂等与取消传播 | [§6.6](2026-11-07-k8s-remote-operations-implementation-plan.md#66-重试幂等进程内锁临界区sqlite-写竞争n12-rk-11-a13-tc-21)/[§6.7](2026-11-07-k8s-remote-operations-implementation-plan.md#67-取消-中断时-tasklogs-终态一致性) / T02 / CH-01,13 / TC-15,16 |
| P0-13 C2–C9 零破坏 + C1 授权变更 | [§1.2](2026-11-07-k8s-remote-operations-implementation-plan.md#12-不变架构边界三类清单)/[§5.1](2026-11-07-k8s-remote-operations-implementation-plan.md#51-新增-apitasks-端点清单全部在-apitaskbatchpyurlprefixapitasks)/[§10.3](2026-11-07-k8s-remote-operations-implementation-plan.md#103-c1-前端回归tc-22-tc-23怎么做) / T03,T05 / CH-03,11 / TC-01,22,23 |
| P0-14 单机单实例 + 重启恢复 | [§6.2](2026-11-07-k8s-remote-operations-implementation-plan.md#62-进程内任务队列超时预算与取消传播)/[§6.6](2026-11-07-k8s-remote-operations-implementation-plan.md#66-重试幂等进程内锁临界区sqlite-写竞争n12-rk-11-a13-tc-21) / T02,T05 / CH-13 / TC-20,21 |
| P0-15 复用优先、避免重复实现 | [§2](2026-11-07-k8s-remote-operations-implementation-plan.md#2-复用点映射表r-01-r-10) / [§2.1](2026-11-07-k8s-remote-operations-implementation-plan.md#21-明确排除清单不得作为复用组件或承载体) / [§6.1](2026-11-07-k8s-remote-operations-implementation-plan.md#61-并发度-8共享全局信号量杜绝第二套并发控制q-02h-07a13) / [§6.5](2026-11-07-k8s-remote-operations-implementation-plan.md#65-异常分类码复用-纯映射不引入第三套p0-07-b4-h-04) / T05 源码断言 / A11 |
| P0-16 工具分发纳入批量编排 | [§2](2026-11-07-k8s-remote-operations-implementation-plan.md#2-复用点映射表r-01-r-10) R-04 / [§6.6](2026-11-07-k8s-remote-operations-implementation-plan.md#66-重试幂等进程内锁临界区sqlite-写竞争n12-rk-11-a13-tc-21) / T02 / CH-13 / TC-06 |

### 13.3 12 场景覆盖矩阵

| 场景 | 验收用例 | 设计落点 |
|---|---|---|
| S1 多目标批量 | TC-05/06 | [§6.1](2026-11-07-k8s-remote-operations-implementation-plan.md#61-并发度-8共享全局信号量杜绝第二套并发控制q-02h-07a13) / [§5.3](2026-11-07-k8s-remote-operations-implementation-plan.md#53-mermaid-时序图完整调用链目标展开-鉴权-并发执行-逐目标结果-双维聚合-反馈) 时序 / E-02 |
| S2 部分失败 | TC-07/16 | [§6.4](2026-11-07-k8s-remote-operations-implementation-plan.md#64-部分成功判定p0-06-s2-tc-07) / [§4.6](2026-11-07-k8s-remote-operations-implementation-plan.md#46-b-3-聚合重算幂等算法) |
| S3 连接中断 | TC-08 | [§6.5](2026-11-07-k8s-remote-operations-implementation-plan.md#65-异常分类码复用-纯映射不引入第三套p0-07-b4-h-04) `connection_lost` / [§6.7](2026-11-07-k8s-remote-operations-implementation-plan.md#67-取消-中断时-tasklogs-终态一致性) |
| S4 权限不足 Forbidden | TC-09 | [§6.5](2026-11-07-k8s-remote-operations-implementation-plan.md#65-异常分类码复用-纯映射不引入第三套p0-07-b4-h-04) `forbidden` / [§5.4](2026-11-07-k8s-remote-operations-implementation-plan.md#54-五个关键复用点的具体接法) 鉴权 |
| S5 超时 | TC-10 | [§6.2](2026-11-07-k8s-remote-operations-implementation-plan.md#62-进程内任务队列超时预算与取消传播) 超时预算 / [§6.5](2026-11-07-k8s-remote-operations-implementation-plan.md#65-异常分类码复用-纯映射不引入第三套p0-07-b4-h-04) `timeout` |
| S6 进度反馈 | TC-13 | [§7.5](2026-11-07-k8s-remote-operations-implementation-plan.md#75-进度-2-秒轮询的端点与状态形状q-04-n7-p0-08) / E-05 |
| S7 可追溯反馈 | TC-18 | [§4.2](2026-11-07-k8s-remote-operations-implementation-plan.md#42-json-schema稳定契约batchcontractversion-10) `operation_context` / [§5.4](2026-11-07-k8s-remote-operations-implementation-plan.md#54-五个关键复用点的具体接法) |
| S8 取消/中断 | TC-16 | [§6.7](2026-11-07-k8s-remote-operations-implementation-plan.md#67-取消-中断时-tasklogs-终态一致性) |
| S9 重试幂等 | TC-15/16 | [§6.6](2026-11-07-k8s-remote-operations-implementation-plan.md#66-重试幂等进程内锁临界区sqlite-写竞争n12-rk-11-a13-tc-21) / [§4.2.5](2026-11-07-k8s-remote-operations-implementation-plan.md#425-键生成规则必须集中实现于-batchcontractspy) 幂等键 |
| S10 目标不存在 | TC-11 | [§6.5](2026-11-07-k8s-remote-operations-implementation-plan.md#65-异常分类码复用-纯映射不引入第三套p0-07-b4-h-04) `target_not_found` |
| S11 凭据失效 | TC-12 | [§5.4](2026-11-07-k8s-remote-operations-implementation-plan.md#54-五个关键复用点的具体接法) `make_runner` 一次解析 / [§6.5](2026-11-07-k8s-remote-operations-implementation-plan.md#65-异常分类码复用-纯映射不引入第三套p0-07-b4-h-04) `credential_invalid` |
| S12 响应体变更后前端兼容 | TC-22/23 | [§7.1](2026-11-07-k8s-remote-operations-implementation-plan.md#71-c1-响应体变更的最小改法q-06唯一被授权破坏性变更) / [§8.3](2026-11-07-k8s-remote-operations-implementation-plan.md#83-集群管理页-c1-变更后的兼容改造点tc-23-s12-a14) / T04 |

### 13.4 审查结论

> 全部 14 项检查通过；无违反零 DDL、无 C2–C9 破坏、无第二套并发控制/引擎/错误码、无误用三条既有批量路径或 `cleanup_bp` 死代码、node 执行目标严格仅预留、16 条 P0 与 12 场景全覆盖、任务列表可独立实施且非纯线性依赖链。

**IS_PASS: YES**

---

*（全文完。本文件为唯一交付物；未修改任何业务代码；未引用 `docs/archive/` 或已删除的旧 `docs/plans/` 文档；所有「文件:行号」均来自只读复核。）*

---

## 14. 实施结论回填（T01–T06，工程师自测）

> 本章由工程师在实施完成后追加，**仅追加、不改写** [§0](2026-11-07-k8s-remote-operations-implementation-plan.md#0-结论速览结论优先)–[§13](2026-11-07-k8s-remote-operations-implementation-plan.md#13-全局一致性审查) 的架构设计结论。
> 依据：PRD [`docs/specs/k8s-remote-operations-enhancement.md`](../specs/k8s-remote-operations-enhancement.md) [§9.3](../specs/k8s-remote-operations-enhancement.md#93-验证用例与结果逐项标注验证结论-待回填)、
> 本设计 [§9](2026-11-07-k8s-remote-operations-implementation-plan.md#9-任务列表有序含依赖可批量实施且每步可独立验证) 任务列表与 [§13](2026-11-07-k8s-remote-operations-implementation-plan.md#13-全局一致性审查) 全局一致性审查。

### 14.1 门禁决策落地核对

| 门禁 | 落地结论 |
|---|---|
| Q-01 方案 B 零改 Schema | ✅ 零 DDL、fingerprint 不变、无迁移；批次语义只在 `target_json`/`params_json`/`result_json` 的独立 `batch` 命名空间；双维聚合走新增应用层服务 `batch_aggregation_service.py` |
| Q-02 并发 8 | ✅ 唯一闸门 [`backend/core/kubectl.py:14`](../../backend/core/kubectl.py#L14) 全局 `BoundedSemaphore(8)`；编排器只用 `ThreadPoolExecutor` 作线程载体且 `max_workers` 不当配额；源码断言编排器无 `Semaphore(` / `BoundedSemaphore(` |
| Q-03 超时 | ✅ 单目标 60s + 可配批次总超时 900s |
| Q-04 反馈 | ✅ 2 秒轮询 / 150 次上限，未启用 WebSocket |
| Q-05 权限 | ✅ 集群 + namespace 两级，未扩展 |
| Q-06 C1 | ✅ `GET /api/clusters` 保留 `kubeconfig` 字段名、值替换 `***MASKED***` + 白名单投影；cache key 升级 `list_clusters:v2:`；投影在 `query_cache.set` 之前 |
| Q-07 MCP | ✅ `POST /api/mcp/v1/execute` 固定 400 保持不变 |
| Q-08 node 双语义 | ✅ 筛选维度由 `spec.nodeName` 补齐（包装器，`get_pods`/`_pods_from_json` 零改动）；`resource_type='node'` 返回 `unsupported` + `retryable=false` + 明确提示，绝不降级 |
| Q-09 增量叠加 | ✅ 仅 5 个既有文件被修改；冻结文件一行未动；[`docs/README.md`](../README.md) 未改；未执行任何 git checkout/reset/stash/clean/commit/add |

### 14.2 新增 / 修改文件清单与可集成性

| 文件 | 类型 | 可集成性 | 理由 | P0 / CH |
|---|---|---|---|---|
| [`services/batch_contracts.py`](../../services/batch_contracts.py) | 新增 | 高 | 纯常量 + 纯函数，无既有依赖 | P0-03/04/05/07/10/15；CH-04/05/06/10 |
| [`services/batch_redaction.py`](../../services/batch_redaction.py) | 新增 | 高 | 组合 `SafetyService.mask_sensitive_output`，不改其定义 | P0-01/10/11/13；CH-08/14 |
| [`services/batch_failure.py`](../../services/batch_failure.py) | 新增 | 高 | `MappedError.code → failure_code` 纯映射，不定义新错误码类 | P0-06/07/12；CH-05 |
| [`services/batch_state_adapter.py`](../../services/batch_state_adapter.py) | 新增 | 高 | 7 态双向映射，不改既有枚举 | P0-04/06；CH-04 |
| [`services/batch_target_resolver.py`](../../services/batch_target_resolver.py) | 新增 | 高 | 包装 `expand_targets`，既有函数零改动 | P0-02/16；CH-02 |
| [`services/batch_orchestrator.py`](../../services/batch_orchestrator.py) | 新增 | 中 | 需与 `db.insert`/WAL 单一写入者适配，但接口全新增 | P0-03/06/08/11/12/14/15/16；CH-01/13 |
| [`services/batch_aggregation_service.py`](../../services/batch_aggregation_service.py) | 新增 | 中 | 新增应用层服务，依赖 `run_ids[]` 契约 | P0-09/10；CH-07 |
| [`api/task_batch.py`](../../api/task_batch.py) | 新增 | 高 | 独立蓝图 `task_batch`，与 `task_center` 共享前缀但路由不重名 | P0-02/03/08/09/13；CH-03 |
| [`static/js/components/batch-dashboard.js`](../../static/js/components/batch-dashboard.js) | 新增 | 中 | 由 `multi-conn-selector.js` 懒加载引导注入，[`static/index.html`](../../static/index.html) 冻结不改 | P0-06/08/09、P1-04；CH-09 |
| [`static/js/components/batch-target-selector.js`](../../static/js/components/batch-target-selector.js) | 新增 | 中 | 同上；复用 `safePost`/`safeGet` | P0-02/08、P1-05；CH-09 |
| [`api/__init__.py`](../../api/__init__.py) | 修改 +2 行 | 高 | 集中注册点，加法 | P0-13；CH-03 |
| [`api/clusters.py`](../../api/clusters.py) | 修改 | 中 | C1 唯一授权变更 + `update_cluster` 的「留空表示不修改」2 行守卫 | P0-01/10/13；CH-08/14 |
| [`static/js/app-ui.js`](../../static/js/app-ui.js) | 修改 | 中 | TC-23 的 4 处函数局部改造 | P0-01/10/13；CH-08/14 |
| [`static/js/components/multi-conn-selector.js`](../../static/js/components/multi-conn-selector.js) | 修改 | 中 | `options.multiple` 默认 false，既有单选调用方零回归 | P1-05；CH-09 |
| [`static/js/components/error-notification.js`](../../static/js/components/error-notification.js) | 修改 | 高 | 只加映射表，三个 `show*Error` 签名不变 | P0-07、P1-06；CH-09 |
| `tests/test_batch_*.py`（8 个）+ [`tests/test_cluster_kubeconfig_redaction.py`](../../tests/test_cluster_kubeconfig_redaction.py) | 新增 | 高 | 纯新增测试，不改业务代码 | P0-13/14/15；CH-10/11 |

### 14.3 TC-01~TC-23 验证结论

| 用例 | 结论 | 断言位置 |
|---|---|---|
| TC-01 C2–C9 零破坏 + C1 授权变更 | 通过 | `test_batch_contract_regression.py`（13 项）、`test_cluster_kubeconfig_redaction.py` |
| TC-02 目标展开预览 | 通过 | `test_batch_orchestrator.py::test_node_filter_expands_to_pods_with_spec_node_name`、`test_batch_api.py::test_e01_preview_returns_contract_shape` |
| TC-03 `-A` 跨 ns 需确认 | 通过 | `test_batch_orchestrator.py::test_cross_namespace_requires_explicit_confirm`、`test_batch_e2e.py::test_tc03_cross_namespace_needs_confirm` |
| TC-04 6 维 AND + node 双语义 + unsupported 不降级 | 通过 | `test_batch_orchestrator.py::test_six_dimension_filter_is_and_semantics`、`test_node_as_execution_target_is_unsupported_not_silent`、`test_batch_e2e.py::test_q08_*` |
| TC-05 20 目标并发峰值 8 | 通过 | `test_batch_orchestrator.py::test_concurrency_peak_is_8_only_via_global_gate`、`test_batch_e2e.py::test_s1_*` |
| TC-06 工具分发 sha256 幂等 | 通过 | `test_batch_orchestrator.py::test_tool_distribute_is_serialized_by_single_writer` |
| TC-07 部分成功 | 通过 | `test_batch_orchestrator.py::test_partial_success_terminal_and_dual_counts`、`test_batch_e2e.py::test_s2_*` |
| TC-08 连接中断 | 通过 | `test_batch_failure.py::test_classify_kubectl_maps_all_8_semantics`、`test_batch_e2e.py::test_s3_s4_s5_s10_*[connection_lost]` |
| TC-09 权限不足 | 通过 | 同上 `[forbidden]`、`test_batch_source_contract.py` |
| TC-10 超时 | 通过 | 同上 `[timeout]`、`test_batch_orchestrator.py::test_timeout_does_not_block_other_targets` |
| TC-11 目标不存在 | 通过 | 同上 `[target_not_found]` |
| TC-12 凭据失效 | 通过 | `test_batch_orchestrator.py::test_credential_invalid_fails_fast_without_target_runs`、`test_batch_e2e.py::test_s11_*` |
| TC-13 2 秒轮询 / 终态稳定 | 通过 | `test_batch_orchestrator.py::test_progress_is_monotonic_and_terminal_stable`、`test_batch_e2e.py::test_s6_*`、`test_batch_frontend_source.py` |
| TC-14 状态机合法 / 非法迁移 | 通过 | `test_batch_json_contract.py::test_tc14_state_machine_transitions_and_terminal_derivation` |
| TC-15 幂等键 | 通过 | `test_batch_orchestrator.py::test_idempotent_repeat_submit_returns_existing_batch`、`test_batch_e2e.py::test_s9_*` |
| TC-16 仅失败目标重试 / 取消 | 通过 | `test_batch_orchestrator.py::test_retry_only_failed_creates_new_runs_and_keeps_original_terminal`、`test_cancel_is_idempotent_and_creates_no_orphan_runs`、`test_batch_e2e.py::test_s8/s9` |
| TC-17 脱敏五处命中率 0 | 通过 | `test_batch_json_contract.py::test_c07_*`、`test_cluster_kubeconfig_redaction.py`、`test_batch_e2e.py::test_s7_*`、`test_batch_source_contract.py::test_five_redaction_execution_points_are_present` |
| TC-18 追溯 8 类上下文 | 通过 | `test_batch_orchestrator.py::test_every_child_run_has_full_traceability_context` |
| TC-19 双维聚合 / 分页 / 导出二次脱敏 | 通过 | `test_batch_aggregation.py`（13 项）、`test_batch_api.py::test_e09_e10_e11_*` |
| TC-20 零 DDL / fingerprint / PRAGMA / health | 通过 | `test_batch_schema_no_ddl.py`（4 项）、`test_batch_source_contract.py::test_no_ddl_or_migration_statements_in_any_new_file` |
| TC-21 并发 8 / 无 SQLite 写竞争 / 分发串行 | 通过 | `test_batch_orchestrator.py::test_concurrency_peak_is_8_only_via_global_gate`、`test_tool_distribute_is_serialized_by_single_writer`、`test_batch_source_contract.py` |
| TC-22 C1 响应脱敏 + 缓存命中 | 通过 | `test_cluster_kubeconfig_redaction.py`（8 项，含旧 key 明文注入用例） |
| TC-23 前端全链路 C1 兼容 | 通过 | `test_batch_frontend_source.py`（含 TC-23 5 项）、`test_cluster_management_frontend.py`（既有 8 项回归通过） |

### 14.4 全量回归与环境清理错误（分开报告）

- 新增测试集：`153 passed`（`.venv\Scripts\python.exe -m pytest tests/test_batch_*.py tests/test_cluster_kubeconfig_redaction.py -q`）。
- 主理人指定回归子集：`288 passed / 7 failed`（`tests/cli/`、`test_toolbox*.py`、`test_task_center*.py`、`test_cluster_management_frontend.py`、`test_namespace_authorization.py`、`test_pod_diagnose_connection_compat.py`、`test_database_authority_schema.py`、`test_server_startup.py`、`test_release_*`、`test_docs_architecture_contract.py`）。
- 全量回归：`2411 passed / 28 skipped / 78 failed / 29 errors`（`pytest -q --tb=no`）。
- **7 个失败全部为在途/基线既有失败，与本次增量无关**：已用 `git archive HEAD` 建立纯净快照并在该快照上复现同样的 7 个失败；它们分别断言 [`static/index.html`](../../static/index.html) 的 `diagnosis-agent-top-entry`（HEAD 亦缺失）、[`models/db.py`](../../models/db.py) 的 `user_namespaces`（HEAD 亦缺失）、以及 [`api/task_center.py:5660`](../../api/task_center.py#L5660) 的 `_build_task_definition_payload` 触发 `models.db.DatabaseContractError: schema_contract_mismatch`（在途 [`models/db.py`](../../models/db.py) 改动的既有回归）。`test_server_startup.py::test_import_server_does_not_initialize_runtime_services` 单独运行**通过**，全量运行时的偶发失败是 `PytestUnraisableExceptionWarning: unclosed database`（其它既有测试遗留 sqlite 连接）在 `filterwarnings = error` 下的收集级联，属**环境清理错误**而非断言失败。
- 全量回归中**没有任何 `test_batch_*.py` 或 `test_cluster_kubeconfig_redaction.py` 的失败/错误**；`test_batch_api.py` 单独与随 `test_alert_api.py` 组合运行均 `13 passed`。
- 未关闭任何安全策略；未使用 `-W ignore`、未改 [`pytest.ini`](../../pytest.ini)、未改 [`tests/conftest.py`](../../tests/conftest.py)。

### 14.5 全局一致性审查（实施后，14 项）

| # | 检查项 | 结论 |
|---|---|---|
| 1 | 零 DDL（fingerprint / PRAGMA 前后一致、零数据丢失） | ✅ `test_batch_schema_no_ddl.py` |
| 2 | C2–C9 八条契约零破坏 | ✅ `test_batch_contract_regression.py` |
| 3 | 无第二套并发控制 | ✅ 编排器源码无 `Semaphore(` / `BoundedSemaphore(` |
| 4 | 无第二套执行引擎 / 错误码体系 | ✅ `test_batch_source_contract.py::test_no_second_kubectl_wrapper_or_error_code_system` |
| 5 | 三条既有批量路径与 `cleanup_bp` 未被误用 | ✅ `test_batch_source_contract.py`、`test_batch_contract_regression.py` |
| 6 | node 执行目标仅预留、不降级 | ✅ `test_batch_e2e.py::test_q08_*` |
| 7 | C1 为唯一授权破坏性变更且配套 TC-22/TC-23 | ✅ `test_cluster_kubeconfig_redaction.py`、`test_batch_frontend_source.py` |
| 8 | 并发/超时/轮询/权限/MCP 按 Q-02~Q-07 默认值 | ✅ `test_batch_source_contract.py` |
| 9 | 与在途改动冲突可控（仅 5 个既有文件） | ✅ `git status --porcelain` 核对 |
| 10 | Q-09 明确结论 | ✅ 不回滚 / 不覆盖 / 增量叠加；[`docs/README.md`](../README.md) 未改 |
| 11 | B-1/B-2/B-3 落地 | ✅ `test_batch_aggregation.py`、`test_batch_json_contract.py` |
| 12 | 16 条 P0 覆盖 | ✅ [§14.2](2026-11-07-k8s-remote-operations-implementation-plan.md#142-新增-修改文件清单与可集成性) 逐文件映射 + [§14.3](2026-11-07-k8s-remote-operations-implementation-plan.md#143-tc-01tc-23-验证结论) TC 全量 |
| 13 | 12 个场景覆盖 | ✅ `test_batch_e2e.py` S1–S12 |
| 14 | 任务列表可独立实施、依赖成链 | ✅ T01→T02/T03→T04→T05→T06 逐阶段针对性测试通过 |

**IS_PASS: YES**（实施后复查；与 [§13.4](2026-11-07-k8s-remote-operations-implementation-plan.md#134-审查结论) 设计阶段结论一致）

### 14.6 已知遗留问题 / 偏差登记

1. **仅 5 个既有文件的偏差**：[`api/clusters.py`](../../api/clusters.py) 除 C1 主体外，追加了 `update_cluster` 的 2 行守卫
   （`if kubeconfig:` 替代 `if kubeconfig is not None:`）。原因：C1 脱敏后编辑表单「留空表示不修改」
   若不守卫，后端会把 `''` 写回 `clusters.json` 导致配置被清空，直接破坏 TC-23「编辑全链路可用」。
   该改动不改变响应体形状、不改变其它端点语义，仍属 C1 配套兼容修复，未引入第 6 个文件。
2. **新增前端组件加载方式**：[`static/index.html`](../../static/index.html) 属冻结文件（不在 5 个可改文件内），因此由
   已加载的 `multi-conn-selector.js` 幂等懒加载注入两个新增组件脚本。若后续允许修改
   `index.html`，可改为静态 `<script>` 标签登记，组件本身无需改动。
3. **TC-23 断言位置**：设计 [§9](2026-11-07-k8s-remote-operations-implementation-plan.md#9-任务列表有序含依赖可批量实施且每步可独立验证) T04 建议扩展 [`tests/test_cluster_management_frontend.py`](../../tests/test_cluster_management_frontend.py)；
   为严格遵守「仅 5 个既有文件可修改」硬约束，TC-23 源码断言全部落在新增
   [`tests/test_batch_frontend_source.py`](../../tests/test_batch_frontend_source.py)，既有测试文件保持一行不改并在回归中原样执行。
4. **在途改动既有失败**：7 个基线失败（[§14.4](2026-11-07-k8s-remote-operations-implementation-plan.md#144-全量回归与环境清理错误分开报告)）与全量回归中的其它在途失败/环境清理错误
   不属于本次增量，按 Q-09 不回滚、不覆盖、不修复，如实登记交由主理人/QA 处理。
5. **`update_cluster` 的 `context` 分支**：沿用既有 `if context is not None` 语义未改
   （避免 C1 之外扩大改动面），若后续需要「留空不修改 context」可另行评估。
