# K8s Arthas 智能诊断平台 — 任务中心设计

**文档版本**: v1.3
**更新日期**: 2026-07-17
**状态**: 当前权威设计

> 本文档承载任务中心的当前设计口径。实施细节以 `docs/plans/03-task-center-plan.md` 为准；工具包元数据、压缩包执行和产物归属规则以 [`docs/tool-management.md`](../tool-management.md) 为准。

---

## 1. 定位与边界

任务中心不是“脚本编辑器”，也不是新的工具市场。它的核心职责是把一次诊断动作变成可追溯的运行闭环：

```
工具来源选择
  → 参数与目标确认
  → 执行前预检
  → 创建 task_logs.run
  → 受控执行
  → 收集日志与产物
  → 写入证据索引
  → 可提升为报告、案例或服务记忆
```

| 模块 | 负责 | 不负责 |
| --- | --- | --- |
| 任务中心 | `task_definitions`、`task_schedules`、`task_logs`、运行详情、产物索引、预检、调度 | 维护工具包文件、直接管理 port-forward、直接暴露任意 shell |
| 工具箱 | `tool_packages`、工具上传/登记/校验/分发、分发历史 | 保存任务参数、生成 run、沉淀诊断证据 |
| 诊断中心 | 用户诊断入口、快捷诊断、场景方案、Agent 预览、诊断历史 | 绕过任务中心直接制造不可追溯运行 |
| Agent / MCP | 通过受控网关调用任务、工具或诊断能力 | 自由执行未注册命令或绕过风险门禁 |

---

## 2. 统一执行来源

任务定义使用必填物理字段 `execution_source` 表达“这个任务从哪里来”。本系统仍处于新开发阶段，不保留把来源信息塞入 `params_json` 的过渡方案，也不为旧来源表设计迁移或兼容读取。

| `execution_source` | 唯一权威来源 | 典型用途 | 是否可调度 |
| --- | --- | --- | --- |
| `tool_package` | `tool_packages` + `tool_package_artifacts` | `k8s_scan`、async-profiler、jattach 等二进制或离线工具包 | 是，需固定 artifact 并分发预检 |
| `script_template` | `script_templates` | Python/Shell 标准巡检和固定采集脚本 | 是 |
| `diagnosis_capability` | `diagnosis_capabilities` | Arthas/JVM 快捷诊断、场景能力和受控处理器 | 视能力连接要求而定 |
| `inline_script` | 不进入工具箱；仅保存在任务定义或本次运行快照 | 用户编写或 AI 生成的一次性脚本 | 是，需风险扫描 |

即时诊断可以直接创建 `task_logs(execution_mode='immediate')`；可复用、可编辑或可定时的任务必须先进入 `task_definitions`。

来源收敛约束：

- 删除 `script_tools`，脚本只由 `script_templates` 管理。
- 删除 `quick_actions`，快捷操作只是 `diagnosis_capabilities(category='quick')` 的 UI 展示视图，不保存第二份命令语义。
- 删除 `tool_distributions`，工具包分发历史只写 `tool_package_distributions`。
- 删除 `task_runs`，所有运行事实只写 `task_logs`。
- `inline_script` 只服务一次性生成和人工确认，不进入工具箱列表，不自动沉淀为模板。

### 2.1 工具来源选项契约

任务中心选择工具时只读取平台已经登记的来源，不让用户手写 Pod 内路径来冒充工具来源。`GET /api/tasks/tool-options` 是任务向导、Agent 计划和 MCP 受控调用共享的候选能力入口。

| 字段 | 要求 |
| --- | --- |
| `source` | `tool_package` / `diagnosis_capability` / `script_template` / `inline_script` |
| `id` | 来源表主键；`inline_script` 草案可为空，但必须在保存前生成来源快照 |
| `name` / `version` | 用户可读名称与版本，用于任务卡片和运行详情回放 |
| `risk_level` | `low` / `medium` / `high` / `critical`，决定是否需要确认 |
| `parameters_schema` | 任务表单和 Agent 参数校验的唯一来源 |
| `target_schema` | 声明支持 `service`、`pod`、`node` 或 `namespace` 目标 |
| `artifacts` | 仅 `tool_package` 返回；列出 artifact_id/key、os、arch、状态和 sha256，不在前端自行拼装 |
| `requires_distribution` | 工具箱工具为 `true` 时，执行前必须校验分发状态和 `sha256` |
| `execution_ready` | 计算态对象，至少包含 `ready/status/reasons/next_action`；不得作为数据库权威状态持久化 |
| `execution_policy` | 是否允许手动、定时、Agent 触发、是否需确认以及默认超时 |
| `source_snapshot` | 来源的最小可回放快照，执行时写入 `task_logs.source_snapshot_json` |
| `evidence_schema` | 预期产物、日志摘要或结构化结果，供 EvidenceRecorder 使用 |

工具箱工具的 `source_snapshot` 必须至少包含 `tool_package_id`、`tool_artifact_id`、`artifact_key`、`os`、`arch`、`install_path/archive_path`、`extract_dir`、`executable_path`、`launch_command`、`sha256` 和 `parameters_schema`。诊断能力的 `source_snapshot` 必须包含 `capability_id`、`handler_key`、`risk_level`、`steps` 或命令模板版本。

### 2.2 来源到运行的闭环契约

无论入口来自任务中心页面、诊断中心、Agent 计划还是 MCP 受控调用，真实执行都必须收敛为同一条链路：

```text
tool-options 来源候选
  → task_definition_draft
  → draft preflight
  → task_definitions（可复用/可调度任务）或 one-shot run draft
  → run preflight
  → TaskExecutionGateway
  → task_logs.id（API / Evidence 字段名为 run_id）
  → result_json / log_path / artifacts
  → Evidence / report / case / memory candidate
```

关键约束：

- 预检失败只返回 `need_action` 或 `409`，不创建“实际未开始”的失败 run。
- 手动、定时和 Agent 触发共用同一套 `preflight → execute → artifact collect` 语义。
- 已保存任务可编辑，但必须更新原 `task_definitions.id` 和原 `task_schedules.id`，不能因为编辑生成重复任务或重复调度。
- 工具箱只负责工具包生命周期和分发；任务中心只负责选择、调度、执行事实和证据闭环。

### ADR-TC-006：工具箱展示分类不等于执行来源

- **决策**：工具箱页面可以按“工具包、脚本、快捷诊断”分组展示，但后端只认 `tool_package / script_template / diagnosis_capability / inline_script` 四种 `execution_source`。
- **原因**：页面分组是产品导航，执行来源是数据库和网关契约。把 UI 分组直接建成 `script_tools`、`quick_actions`、`tool_distributions` 会制造重复命令、重复状态和双轨历史。
- **结果**：工具箱聚合读取 `tool_packages`、`script_templates`、`diagnosis_capabilities`；快捷诊断使用 `category='quick'` 过滤；分发详情只查询 `tool_package_distributions`。
- **实施约束**：初始化 Schema 直接不创建 `script_tools / quick_actions / tool_distributions / task_runs` 四张旧表，并删除相关路由、DAO、种子和前端假执行逻辑。由于是新开发系统，不编写数据搬迁、兼容视图或双写代码；开发环境通过重建数据库验证最终 Schema。

### ADR-TC-007：目标类型与触发模式使用不同字段

- **决策**：`task_definitions.target_type` 表达任务运行位置，只允许 `node / service / pod / connection`；`task_logs.execution_mode` 表达触发方式，只允许 `manual / scheduled / immediate / agent`。
- **原因**：旧 `task_definitions.execution_mode='node|pod'` 与运行日志的 manual/scheduled 语义冲突，导致 API、页面和调度器难以判断字段含义。
- **结果**：任务定义不再使用 `execution_mode` 表达目标；目标详情仍进入 `target_json`，运行时把解析后的真实 Pod 或 connection 固化到 `task_logs.target_json`。

### ADR-TC-008：任务固定来源版本，禁止静默升级

- **决策**：任务创建时固定 `source_id + source_snapshot_json`；工具包任务额外固定 `tool_package_id + tool_artifact_id`。工具版本不可原地覆盖；相同工具的新版本创建新的 `tool_packages.id`，版本内已存在 artifact 也不可覆盖。脚本模板和诊断能力更新递增 `revision`，既有任务继续执行创建时快照。
- **原因**：如果工具文件、sha256、命令模板或参数 Schema被原地修改，定时任务会在用户不知情时改变行为，历史也无法回放。
- **结果**：任务详情展示固定版本/revision；发现新版本时只提示“可升级”，用户显式确认后更新原任务的来源引用和快照，并重新预检。
- **安全约束**：来源被禁用或撤销时，即使任务保留快照也必须阻断执行；快照保证可追溯，不绕过安全下线。

### ADR-TC-009：触发幂等，重试创建新 run

- **决策**：每次触发携带 `idempotency_key`，`task_logs` 对该字段建立唯一约束。重复点击、调度重复投递或 Agent 重放返回原 run；用户点击重试时创建新 run，并通过 `retry_of_run_id` 引用原 run。
- **原因**：任务中心需要防止同一触发被执行两次，同时保留每次真实尝试的独立证据，不能把失败 run 重置为 running。
- **结果**：手动 key 由前端 UUID 生成；调度 key 使用 `schedule_id + scheduled_at`；Agent key 使用 `session_id + plan_step_id + attempt`。

### ADR-TC-010：产物完成后再成功，控制面重启必须收口

- **决策**：命令结束不等于 run 成功。必须完成日志落盘、必需产物拉取、sha256 校验和索引持久化后才能写 success；控制面启动时把遗留 pending/running run 收口为 failed，并写 `failure_type='controller_restarted'`。
- **原因**：只看退出码会产生“执行成功但文件不可下载”的假闭环；进程重启后遗留 running 会永久污染任务状态。
- **结果**：`task_logs` 增加 `heartbeat_at`；必需产物失败写 `artifact_collection_failed`，可选产物失败写 warnings；Pod 临时目录在本地校验成功后清理，清理失败只记 warning 并进入延迟清理。

### ADR-TC-011：服务目标稳定选择一个 Ready Pod，启动前防止目标漂移

- **决策**：`target_type='service'` 只查询同名 Kubernetes Service 的 `spec.selector`，从匹配 Pod 中筛选 `phase='Running'`、无 `deletionTimestamp` 且 Ready=True 的实例，按 `creationTimestamp ASC, pod_name ASC` 选择最早创建的一个。一个 run 只绑定一个 Pod，不广播全部副本。
- **原因**：定时诊断和服务记忆需要稳定的代表实例；选择最新 Pod 会在滚动期间频繁漂移，随机或轮询会让同一任务的历史难以比较。使用猜测性 `app=<service_name>` 回退还可能命中不属于该 Service 的 Pod。
- **失败语义**：Service 不存在、selector 为空或没有 Ready + Running Pod 时，预检返回 `target_unavailable`，不创建 run，也不尝试使用非 Ready Pod。全副本巡检后续作为批量任务能力独立设计。
- **竞态处理**：预检返回 Service UID、selector、Pod UID、Pod resourceVersion 和 `selection_policy='oldest_ready_running'`。创建 run 前再次读取所选 Pod；若 Pod 已删除、不再 Ready 或 UID 变化，则最多重新解析并重跑一次目标相关预检。第二次仍发生漂移时返回 `target_churn`，不创建 run。
- **运行后故障**：run 创建后目标 Pod 消失，当前 run 标记 `failed` 且 `failure_type='target_lost'`；不得在同一 run 内静默切换到另一个 Pod。手动重试或下一次调度创建新 run 并重新解析服务。

### ADR-TC-012：工具版本与系统制品分离，任务固定 artifact

- **决策**：`tool_packages` 只表示逻辑工具版本，文件与入口进入 `tool_package_artifacts`。工具任务固定 `tool_package_id + tool_artifact_id`；分发历史和 Pod sha256 校验只按 artifact 匹配。
- **平台识别**：解析 Pod 后读取 `spec.nodeName`，再读取 Node 的 `kubernetes.io/os` 与 `kubernetes.io/arch` 标签并规范化为 `linux/windows/darwin`、`amd64/arm64/any`。平台需增加只读 `nodes/get` RBAC；不依赖容器内 `uname` 或工具文件名猜测。
- **选择规则**：任务向导可根据当前目标推荐唯一兼容 artifact，但必须让请求显式提交 `artifact_id` 并写入任务。`os='any', arch='any'` 仅在 artifact 明确登记为通用时匹配。
- **失败语义**：服务滚动到不兼容 Node 时返回 `artifact_incompatible`，不创建 run、不自动切换 artifact。用户确认切换后更新原任务的 artifact 外键与来源快照，并重新执行分发预检。
- **不可变约束**：同一 `package_id + artifact_key` 不可原地覆盖文件、sha256、安装路径或入口；变化必须创建新的 package 版本。允许在同一版本下新增此前不存在的 artifact，不影响既有任务。

---

## 3. 核心数据模型

### 3.1 `task_definitions`

任务定义保存“将来如何运行”，不是一次运行事实。

| 字段 / JSON 键 | 说明 |
| --- | --- |
| `id` | 任务定义 ID |
| `name` | 用户可读任务名 |
| `execution_source` | `inline_script` / `script_template` / `tool_package` / `diagnosis_capability` |
| `tool_package_id + tool_artifact_id` / `template_id` / `capability_id` | 按来源选择一组；工具包必须固定版本与具体制品，`inline_script` 时全部为空 |
| `source_snapshot_json` | 定义创建时的来源版本/revision、参数 Schema、入口和风险快照，执行时复制到运行快照 |
| `params_json` | 用户参数、执行策略和分发策略；参数结构来自来源 `parameters_schema` |
| `target_type` | `node` / `service` / `pod` / `connection`，表示运行位置而不是触发方式 |
| `target_json` | 目标：`service_name` 或指定 `cluster/namespace/pod/container` |
| `inline_runtime` / `inline_script_body` | 仅 `inline_script` 使用；其他来源不复制脚本或命令正文 |
| `timeout_seconds` | 任务级执行超时，必须大于 0 |
| `status` | `active` / `paused` / `deleted` |
| `created_by` | 任务所有者 |

### 3.2 `task_logs`

`task_logs` 是运行事实的唯一权威表，所有手动、定时、Agent 触发的执行都必须进入该表。

| 字段 | 说明 |
| --- | --- |
| `id` / `run_id` | 运行 ID，产物、证据和报告都引用它 |
| `task_id` | 可选，关联 `task_definitions.id` |
| `idempotency_key` | 单次触发唯一键，重复提交返回已有 run |
| `retry_of_run_id` | 可选，重试时引用原 run，原 run 状态保持不变 |
| `execution_source` / `source_id` | 四类来源及其注册 ID；`inline_script` 的 `source_id` 为空 |
| `tool_artifact_id` | 仅工具包 run 必填，指向本次实际使用的不可变 artifact |
| `execution_type` | `script` / `tool_package` / `diagnosis` |
| `execution_mode` | `manual` / `scheduled` / `immediate` / `agent` |
| `status` | `pending` / `running` / `success` / `failed` / `cancelled` |
| `target_json` | 本次运行解析后的真实目标，服务任务必须固化本次 Pod |
| `params_json` | 本次运行参数快照 |
| `source_snapshot_json` | 工具包、诊断能力、脚本模板或 Agent 计划快照 |
| `rendered_command` | 渲染后的实际入口命令；敏感值需脱敏 |
| `log_path` | 大文本日志路径 |
| `result_json` | 摘要、退出码、产物清单、证据索引 |
| `heartbeat_at` | 后台 worker 最近心跳；用于控制面重启和孤儿 run 收口 |

### 3.3 `task_schedules`

P0 只支持固定间隔：

| 字段 | P0 要求 |
| --- | --- |
| `task_id` | 关联任务定义 |
| `schedule_type` | 仅 `interval` 可执行 |
| `interval_seconds` | 固定间隔，建议最小 60 秒 |
| `next_run_at` | 下次触发时间 |
| `status` | `active` / `paused` |
| `last_warning_code` / `last_warning_message` | 最近一次未创建 run 的预检阻断原因 |
| `last_resolved_target_json` | 最近一次调度解析出的 Service/Pod 快照 |
| `consecutive_skip_count` | 连续因预检未就绪而跳过的次数；成功创建 run 后清零 |

Cron 表达式只作为 P1 规划能力，P0 前端必须展示为禁用态，不能伪装成可执行 Cron。

---

## 4. 工具箱工具作为任务来源

### 4.1 元数据拆分

工具箱工具包必须区分“制品在哪里”和“怎么执行”。

| 元数据 | 示例 | 含义 |
| --- | --- | --- |
| `install_path` / `archive_path` | `/tmp/diagnostic-tools/k8s_scan/k8s_scan-v2.0.3-linux.tar.gz` | 工具箱分发到 Pod 的原始制品 |
| `source_manifest.extract_dir` | `/tmp/diagnostic-tools/k8s_scan/current` | 解压后的工作目录 |
| `source_manifest.executable_path` | `./k8s_scan` | 无 `launch_command` 时的默认入口 |
| `launch_command` | `./k8s_scan --namespace ${namespace:-default} --output "${TASK_OUTPUT_DIR}"` | 真正执行的入口命令 |
| `source_manifest.parameters_schema` | JSON Schema | 任务向导参数表单来源 |

`launch_command` 不能指向 `.tar.gz`、`.tgz`、`.zip` 等压缩包。压缩包只能出现在 `install_path` / `archive_path`。

### 4.2 工具包执行顺序

每次手动、定时或 Agent 触发 `tool_package` 任务时，必须按以下顺序执行：

1. 根据 `target_json` 解析目标；服务任务只使用真实 Service selector，并按 `oldest_ready_running` 选择一个 Pod。
2. 执行预检：校验用户权限、Namespace 权限、工具包状态、分发记录、`sha256` 和入口配置。
3. 预检失败时，手动执行返回 `409`，定时执行写调度 warning 并推进 `next_run_at`，不创建“实际未开始”的失败 run。
4. 创建 run 前使用 Service UID + Pod UID 再校验目标；目标漂移时最多重新解析和预检一次。
5. 目标稳定后创建 `task_logs.id`，把解析快照写入 `target_json`，并注入 `TASK_RUN_ID`、`TASK_OUTPUT_DIR`、目标上下文和 `TOOL_PARAM_*`。
6. 如果 `install_path` 是压缩包，先解压到 `extract_dir`。
7. 在 `extract_dir` 中执行渲染后的 `launch_command`。
8. 工具把 HTML、JSON、日志、压缩包等结果写入 Pod 内 `${TASK_OUTPUT_DIR}`。
9. 后端把产物拉回 `data/task_runs/{run_id}/artifacts/`。
10. 后端把产物索引写入 `task_logs.result_json.artifacts[]`。
11. 运行详情、Agent 和报告生成器统一引用 `task_logs.id` 和产物索引。

### 4.3 参数规则

参数只允许单向流动：

```
tool_packages.source_manifest.parameters_schema
  → 任务向导参数表单
  → task_definitions.params_json.tool_params
  → task_logs.params_json.tool_params
  → launch_command 占位符 / TOOL_PARAM_* 环境变量
```

- 后端只渲染 `${param}` 和 `${param:-default}`。
- `${TASK_OUTPUT_DIR}`、`${TASK_RUN_ID}` 等系统变量由运行时注入，不要求用户填写。
- 渲染命令必须 shell-safe quote，避免参数注入。
- 目标上下文参数由任务中心生成，不能要求用户在普通参数区重复填写。

### 4.4 服务目标受控自动补分发（P1）

**ADR-TC-005：服务目标的工具包就绪由任务策略驱动，并统一委托工具箱分发网关。**

**状态：Proposed（纳入 P1 实施与真实环境评审后转 Accepted）。**

**背景：** `service_name` 已能在每次运行前解析当前 Ready Pod，但 Pod 重建后，原 `tool_package_distributions` 记录仍绑定旧 Pod。仅重新解析目标不足以支撑无人值守定时任务和 Agent；如果任务中心自己实现 `kubectl cp`，又会破坏“工具箱管理工具生命周期”的边界。

| 方案 | 结论 | 原因 |
| --- | --- | --- |
| 始终人工分发 | 保留为默认安全模式 | 行为清晰，但服务滚动后定时任务会持续跳过 |
| 任务中心直接复制工具 | 拒绝 | 重复工具箱分发实现，权限、校验和审计会分叉 |
| 任务中心调用 `ToolDistributionGateway` | 采用 | 任务中心只表达策略，工具箱继续负责文件选择、复制、校验、分发历史和审计 |

**决策：** 采用 `ToolDistributionGateway`，任务定义只保存策略，不保存新的分发状态字段。手动、调度和 Agent 都先通过同一网关确保目标 Pod 工具就绪，再创建运行记录。

任务级策略保存在现有 `task_definitions.params_json.distribution_policy`，不新增物理字段：

```json
{
  "mode": "manual",
  "max_attempts": 1
}
```

`mode` 只允许以下值：

| 模式 | 行为 | 适用范围 |
| --- | --- | --- |
| `manual` | 预检返回 `missing/sha256_mismatch`，页面或 Agent 产生明确的补分发动作 | 默认；所有任务可用 |
| `auto_on_missing` | 仅在新 Pod 缺少工具时自动分发一次；`sha256_mismatch` 仍阻断并要求确认 | 推荐用于 `service_name + interval` 的只读诊断任务 |
| `auto_repair` | 缺失或版本不一致时都允许重新分发一次 | 仅管理员或显式授权用户；页面必须展示覆盖提示 |

执行顺序固定为：按 `oldest_ready_running` 解析当前 Pod → 查询分发状态 → 按策略调用 `ToolDistributionGateway` → 再次校验 `sha256` → 复验 Service UID + Pod UID → 通过后才创建 `task_logs.id`。P1 不在同一 run 内广播全部副本；全副本巡检另立批量任务能力。自动补分发失败只写 `tool_package_distributions` 和审计日志，不创建“执行未开始”的失败 run。

并发触发必须按 `artifact_id + cluster + namespace + pod + container + install_path + sha256` 做幂等保护；同一目标同一制品只允许一个分发动作，其余请求等待结果后复用。P1 以当前单控制进程部署为前提使用进程内锁；启用多 worker 或多副本控制面前，必须升级为数据库租约或分布式锁。自动补分发结果固化到本次 `task_logs.params_json.distribution_resolution`，包括 `mode/distribution_id/artifact_id/target/status/sha256_match`。

**结果与权衡：**

- 正向：服务滚动后不需要重新编辑任务；工具箱、任务中心和 Agent 共享一套权限、校验、历史和审计事实。
- 负向：执行前可能增加一次 Pod 文件复制和 sha256 校验；必须处理并发锁、超时和补分发失败恢复。
- 中性：P0 的 `manual` 行为保持不变，P1 仅在用户显式选择自动策略时增加副作用。

**参考：** [`docs/tool-management.md`](../tool-management.md) 的工具分发规则、`docs/plans/03-task-center-plan.md` F10 实施计划、`docs/plans/11-intelligent-diagnosis-platform-roadmap.md` 的 Agent 受控执行边界。

---

## 5. 预检模型

预检是任务中心闭环的硬边界，必须在创建 run 之前完成。

| 预检项 | 失败行为 |
| --- | --- |
| 来源存在且 active | 阻断创建或执行 |
| 工具 artifact 存在、active 且属于固定 package | 返回 `source_invalid` |
| `launch_command` 不指向压缩包 | 阻断创建或执行 |
| 压缩包工具有入口命令或 `executable_path` | 阻断选择为任务来源 |
| 用户有集群和 Namespace 权限 | 返回权限错误 |
| Service 存在且 selector 非空 | 返回 `target_unavailable`，不得猜测 label 回退 |
| 可选择最早创建的 Ready + Running Pod | 返回 `target_unavailable`，不得使用非 Ready Pod |
| 启动前 Service UID + Pod UID 复验通过 | 最多重新解析一次；仍漂移返回 `target_churn` |
| artifact 的 os/arch 与目标 Node 匹配 | 返回 `artifact_incompatible`，不得静默切换 |
| 固定 artifact 已分发到目标 Pod/container/install_path | 返回 `missing_distribution` 并引导去工具箱分发 |
| 分发记录 `sha256` 与本地制品一致 | 返回 `sha256_mismatch` |
| 自动补分发策略合法且调用者有权限 | 非法策略或越权的 `auto_repair` 直接阻断 |
| 高风险脚本或能力已确认 | 等待用户确认，不自动执行 |

任务创建前可使用草稿预检；任务保存后使用任务级预检。两个入口必须复用同一套后端检查逻辑。

### 5.1 预检状态、动作与 HTTP 语义

`PreflightResult.status` 只允许以下稳定值：

| status | 含义 | 可恢复动作 |
| --- | --- | --- |
| `ready` | 所有检查通过 | 无 |
| `source_invalid` | 来源不存在、inactive/revoked 或快照不合法 | 重新选择来源或升级任务 |
| `artifact_incompatible` | 固定 artifact 与目标 Node 的 OS/架构不匹配 | `select_artifact`，人工确认后更新任务 |
| `target_unavailable` | Service/Pod 不存在、selector 为空或没有 Ready Pod | 检查工作负载或改为显式 Pod |
| `target_churn` | 启动前连续两次目标漂移 | 等待滚动稳定后重试 |
| `missing_distribution` | 当前 Pod 没有匹配工具分发 | `distribute_tool_package` |
| `sha256_mismatch` | Pod 制品与任务固定 artifact 的 sha256 不一致 | `repair_distribution`，需权限 |
| `confirmation_required` | 中高风险来源尚未确认 | `confirm_risk` |
| `connection_required` | 诊断能力缺少所需 Pod/Arthas 连接 | `connect_service` |
| `permission_denied` | 用户无集群、Namespace、来源或高风险动作权限 | 不返回越权动作 |

HTTP 约束：

- 草稿预检和任务预检返回 `200 + PreflightResult`；业务未就绪使用 `can_run=false`，不是接口异常。
- 手动、one-shot 和 Agent 执行预检失败返回 `409 + PreflightResult`；权限失败返回 `403`，任务或来源不存在返回 `404`。
- 预检通过并首次提交后台任务返回 `202`。
- 相同 `idempotency_key` 命中已有 pending/running run 时返回 `202`，命中已完成 run 时返回 `200`；两者都带 `replayed=true`，不得重复执行。
- 定时触发不把预检失败写成 run；调度记录保存 `last_warning_code/message/resolved_target` 并推进 `next_run_at`。
- `actions[]` 只描述受控下一步，必须携带来源 ID、解析目标和风险信息；前端与 Agent 不得根据 message 文本推断动作。

---

## 6. 调度规则

P0 定时任务遵循以下约束：

- 只支持 `interval_seconds`。
- 每次触发都重新解析服务当前 Pod。
- 多副本服务固定选择最早创建的 Ready + Running Pod，不随机、不轮询、不广播。
- 每次触发都重新执行预检。
- 每次成功进入执行都创建独立 `task_logs.id` 和独立 `TASK_OUTPUT_DIR`。
- 调度线程不能依赖浏览器会话或用户本地 port-forward。
- 未分发、权限不足、Pod 不可解析、`sha256` 不一致时，不创建失败 run。
- P1 开启 `auto_on_missing` 后，服务滚动产生的新 Pod 可以先由工具箱网关补分发，再进入运行；补分发失败仍只推进 `next_run_at`。

适合 P0 定时的任务：只读脚本、Pod 内工具包、JVM 指标快照、健康巡检、GC 日志检查。依赖本地 port-forward 的 Arthas 交互式任务不进入 P0 定时。

---

## 7. API 设计

| API | 用途 |
| --- | --- |
| `GET /api/tasks/tool-options` | 聚合 `tool_packages`、`diagnosis_capabilities`、`script_templates`，供任务向导选择 |
| `POST /api/tasks/definitions/preflight` | 任务草稿预检，不落库、不创建 run |
| `GET /api/tasks/definitions/{task_id}/preflight` | 已保存任务预检 |
| `POST /api/tasks/definitions` | 创建任务定义 |
| `PUT /api/tasks/definitions/{task_id}` | 更新任务定义，不能误建新任务 |
| `POST /api/tasks/definitions/{task_id}/run` | 手动执行任务，预检通过后创建 run |
| `GET /api/tasks/runs` | 查询任务运行记录，包含工具包、诊断能力、脚本模板、内联脚本 |
| `GET /api/tasks/runs/{run_id}` | 查看运行详情 |
| `GET /api/tasks/runs/{run_id}/artifacts` | 查看产物清单 |
| `GET /api/tasks/runs/{run_id}/artifacts/{output_id}/download` | 下载运行产物；`output_id` 来自 `result_json.artifacts[]`，不是工具制品 ID |
| `POST /api/tasks/runs/{run_id}/promote-case` | 将成功 run 提升为案例或记忆候选 |

`/api/scheduler/*` 旧入口只做兼容包装，最终语义必须回到 `task_definitions`、`task_schedules` 和 `task_logs`。

---

## 8. 页面设计

### 8.1 创建任务向导

向导按六步组织：

1. 来源：工具箱工具、诊断能力、脚本模板、内联脚本。
2. 目标：按服务名或指定 Pod/container。
3. 参数：按来源 `parameters_schema` 渲染。
4. 预检：展示 `ready / missing / sha256_mismatch / failed`。
5. 风险确认：中高风险动作必须说明影响范围和超时。
6. 调度：仅手动或固定间隔，Cron 为 P1 禁用态。

选择工具箱工具时，界面必须同时展示：

- Pod 制品包 / 安装路径。
- 解压目录。
- 执行入口。
- 参数来源。
- 运行输出目录。
- 本地归档与下载入口。

### 8.2 任务卡片

任务卡片必须展示：

- 任务来源和来源 ID。
- 工具包名称、版本和安装路径。
- 最近一次预检结果。
- “预检”按钮。
- “立即执行”按钮；执行前复用预检。
- 未就绪时的“去工具箱分发”入口。

### 8.3 运行详情

运行详情至少包含：

- 来源闭环：来源类型、来源快照、工具箱跳转或能力详情跳转。
- 目标快照：服务名、执行时解析出的 Pod/container。
- 参数快照：用户参数和系统参数。
- 执行日志：摘要在 `result_json`，大文本在 `log_path`。
- 运行产物：来自 `data/task_runs/{run_id}/artifacts/` 的下载清单。
- 证据动作：提升为报告、案例或服务记忆候选。

---

## 9. Agent 与 AI 对话集成

参考 Databuff 这类运维 Agent 产品的经验，本系统可以提供“智能诊断、日志分析、CPU/线程、内存/GC、慢调用、巡检”等对话快捷入口，但这些入口只是意图模板，不是绕过任务中心的新执行通道。

### 9.1 Agent 选择工具的任务中心契约

Agent 不能直接把自然语言翻译成 shell、kubectl 或 Arthas HTTP 请求。它只能生成 `DiagnosisPlan`，再把计划步骤转换为任务中心动作草案：

```json
{
  "plan_step_id": "step-cpu-snapshot",
  "execution_source": "tool_package",
  "source_id": 12,
  "source_snapshot": {
    "name": "k8s_scan",
    "launch_command": "./k8s_scan --namespace ${namespace:-default} --output \"${TASK_OUTPUT_DIR}\""
  },
  "target": {
    "cluster_name": "prod",
    "namespace": "order",
    "service_name": "order-service",
    "container": "app"
  },
  "params": {
    "tool_params": {
      "namespace": "order"
    },
    "timeout_seconds": 300
  },
  "risk_level": "medium",
  "evidence_expectation": ["summary_json", "html_report", "log_excerpt"]
}
```

执行结果必须回到 Agent 事件流，而不是只返回一段模型文本：

```json
{
  "event": "evidence",
  "run_id": "task_logs.id",
  "execution_source": "tool_package",
  "source_id": 12,
  "artifacts": [],
  "log_path": "{run_id}/execution.log",
  "summary": "工具执行摘要"
}
```

如果工具包未分发、`sha256` 不一致或目标服务无法解析 Pod，Agent 必须遵守任务的 `distribution_policy`：`manual` 或不满足自动条件时输出 `need_action`；允许自动补分发时只能调用 `ToolDistributionGateway` 一次并重新预检。无论哪种模式，都不能自动降级为直接 shell、kubectl 或 Arthas HTTP 命令。

### 9.2 真实动作执行约束

Agent 触发真实动作时必须遵守：

1. 先生成诊断计划，说明要使用的工具箱工具、诊断能力或脚本模板。
2. 经过 SafetyGate 校验权限、风险、参数和目标。
3. 需要用户确认的中高风险动作必须等待确认。
4. 通过 TaskExecutionGateway 或 Tool Gateway 创建 `task_logs.id`，并将同一值作为 API / Evidence 的 `run_id`。
5. 以 `analysis / plan / tool_start / evidence / report / memory_candidate` 事件流展示过程。
6. 每个工具结果都形成 Evidence，引用 `run_id`、产物或日志摘要。
7. 只生成候选记忆，不能自动写入稳定 `MEMORY.md`。

这意味着“AI 对话可以干活”的落地点不是直接执行命令，而是把自然语言意图转成任务中心可审计、可取消、可下载、可复盘的运行。

---

## 10. 证据、报告、案例与记忆

任务中心的输出必须能被诊断闭环复用：

| 输出 | 保存位置 | 用途 |
| --- | --- | --- |
| 运行事实 | `task_logs` | 历史、审计、状态、耗时 |
| 步骤日志 | `step_logs` 或 `result_json.steps[]` | 回放执行路径 |
| 大文本日志 | `task_logs.log_path` | 避免把 stdout/stderr 堆进主表 |
| 产物 | `data/task_runs/{run_id}/artifacts/` | HTML、JSON、火焰图、压缩包下载 |
| 产物索引 | `task_logs.result_json.artifacts[]` | 页面和 Agent 查看清单 |
| 证据索引 | `data/memory/.../evidence/{run_id}.json` | 服务记忆和报告追溯 |
| 案例候选 | `diagnosis_cases` 或候选文件 | 成功 run 可人工提升 |

P0 不恢复空壳 `task_artifacts` 表；后续确有跨 run 检索、统计和保留策略需求时，再评估独立产物索引表。

每个运行产物必须分配稳定 `output_id=sha256(relative_posix_path)[:24]`，同一 run 内发现冲突则最终化失败。下载 API 只按 `run_id + output_id` 查询 `result_json.artifacts[]` 后解析本地路径。客户端不得把文件路径、文件名或 `tool_artifact_id` 直接作为下载标识。

---

## 11. 风险与约束

| 风险 | 约束 |
| --- | --- |
| 工具包配置把压缩包当命令执行 | 创建、更新、导入、任务选择和运行阶段全部拒绝 |
| 定时任务绑定旧 Pod | 服务名目标每次触发重新解析，启动前复验 Service UID + Pod UID |
| 无 Ready Pod 时误选非 Ready 实例 | 候选必须同时满足 Running、Ready、未删除，否则 `target_unavailable` 且不创建 run |
| 通过猜测标签命中错误 Pod | 只使用同名 Service 的真实 `spec.selector`，P0 不做 `app=<service_name>` 回退 |
| 工具未分发但生成失败 run | 预检失败不创建 run，避免“任务实际没开始” |
| 自动补分发成为隐藏副作用 | 任务默认 `manual`；向导明确展示策略、覆盖范围和最近一次分发结果 |
| 定时与 Agent 并发重复分发 | 分发网关按工具版本和目标做幂等锁，复用同一分发结果 |
| Agent 幻觉调用命令 | Agent 只能调用注册来源和白名单工具 |
| 大文本污染主表 | 大文本进 `log_path`，主表只存摘要和索引 |
| 工具箱与任务中心边界混乱 | 工具箱管工具生命周期，任务中心管运行事实 |

---

## 12. 最小闭环验收标准

### 12.1 P0 已验证闭环

- [x] 任务向导可选择工具箱 `tool_package`、诊断能力、脚本模板和内联脚本。验证：`tests/test_task_center_frontend.py::test_scheduler_wizard_loads_tool_options_and_posts_task_definitions`
- [x] 当前 `tool_package` 选项已能暴露 `install_path/archive_path/extract_dir/launch_command/parameters_schema`。验证：`tests/test_task_center_toolchain.py::test_tool_package_option_exposes_manifest_parameters_schema`
- [ ] 方案 C 最终还需改为 package 选项携带 `artifacts[]`，保存任务时明确提交 `artifact_id`，运行记录写 `tool_artifact_id`。
- [x] `launch_command` 指向 `.tar.gz/.tgz/.zip` 时，任务来源选择和运行脚本构建会拒绝。验证：`tests/test_task_center_toolchain.py::test_tool_package_archive_launch_command_must_not_point_to_archive`
- [x] 任务创建前和运行前能复用预检模型。验证：`tests/test_task_center_toolchain.py::test_task_execution_gateway_preflights_tool_package_before_creating_run`
- [x] `tool_package + service_name` 已能从 Service selector 优先选择 Ready Pod。验证：`tests/test_task_center_toolchain.py::test_service_target_resolves_ready_pod_from_service_selector`
- [ ] 最终严格语义还需补测：多 Ready Pod 选择最早实例、无 Ready Pod 必须失败、Service 不存在时不得猜测标签、启动前 Pod UID 漂移必须重新预检。
- [x] 预检失败不创建 `task_logs` 失败 run。验证：`tests/test_task_center_toolchain.py::test_due_schedule_preflight_failure_skips_run_without_failed_log`
- [x] 预检通过后，手动和定时执行都创建 `task_logs.id`。验证：`tests/test_scheduler_api_compat.py::test_scheduler_run_task_uses_task_log_execution_gateway`、`tests/test_task_center_toolchain.py::test_due_schedule_executes_task_definition_as_scheduled`
- [x] 工具运行时注入 `TASK_RUN_ID`、`TASK_OUTPUT_DIR` 和 `TOOL_PARAM_*`。验证：`tests/test_task_center_toolchain.py::test_pod_shell_command_exports_run_output_dir`
- [x] 产物拉回 `data/task_runs/{run_id}/artifacts/`。验证：`tests/test_task_center_toolchain.py::test_pod_artifact_collection_copies_files_to_run_artifact_dir`
- [x] 产物索引写入 `task_logs.result_json.artifacts[]`。验证：`tests/test_task_center_toolchain.py::test_task_result_payload_keeps_artifact_index`
- [x] 运行详情能查看来源、参数、目标、日志、产物和证据入口。验证：`tests/test_task_center_frontend.py::test_task_center_run_detail_links_back_to_source_details`、`tests/test_task_center_frontend.py::test_task_center_run_detail_shows_artifacts_and_download_links`
- [x] 成功 run 可以提升为报告、案例或服务记忆候选。验证：`tests/test_task_center_frontend.py::test_task_center_run_detail_can_promote_success_run_to_case_or_memory`、`tests/test_task_center_toolchain.py::test_success_run_can_be_promoted_to_case_without_new_memory_table`

### 12.2 Agent 接入已验证契约

- [x] Agent 服务层已有任务中心桥接契约：计划步骤只能转换为 `task_definition_draft`，执行前调用预检，执行后 Evidence 必须携带 `run_id`。验证：[`tests/test_agent_task_center_bridge.py`](../../tests/test_agent_task_center_bridge.py)
- [x] Agent 服务层选择工具箱工具时必须接收来自任务中心 `tool-options` 的 option 契约，并把 `source_snapshot` 固化到任务草稿，不直接拼接命令。验证：`tests/test_agent_task_center_bridge.py::test_agent_tool_package_action_uses_task_center_option_contract`
- [x] Agent API 层已把 `/api/agent/sessions/{session_id}/execute` 接到 `AgentTaskCenterBridge + TaskExecutionGateway`；预检失败返回 `need_action` 且不创建 run，成功执行返回携带真实 `run_id` 的 Evidence。验证：`tests/test_agent_task_center_api.py::test_agent_execute_endpoint_returns_need_action_when_preflight_fails`、`tests/test_agent_task_center_api.py::test_agent_execute_endpoint_returns_evidence_with_real_run_id`
- [x] 前端 Agent 证据卡片可从真实 Agent 执行事件打开任务运行详情，并展示/下载 Evidence 携带的 artifacts。验证：`tests/test_diagnosis_frontend.py::TestAgentChatJs::test_agent_evidence_can_open_task_run_and_artifacts`
- [x] `launch_command` 指向压缩包的配置在工具包导入、上传、创建、更新、任务来源选择和运行阶段保持同一套拒绝语义。验证：`tests/test_task_center_toolchain.py::test_tool_package_launch_command_validation_rejects_archive_entrypoint`、`tests/test_task_center_toolchain.py::test_tool_package_write_routes_reuse_launch_command_archive_guard`

### 12.3 仍需真实环境验收

以下项目依赖真实 Kubernetes 集群、真实 Pod 权限和工具包制品，不能仅靠单元测试证明完成：

- [ ] 使用 `k8s_scan` 或等价只读工具包跑通：登记 / 上传 → 分发 → 创建 `tool_package` 任务 → 草稿预检 → 手动执行 → 产物下载。
- [ ] 使用至少两个 Ready 副本的 `service_name + cluster + namespace` 目标，验证固定选择最早 Ready + Running Pod；Pod 重启或滚动发布后重新解析新实例，并在无 Ready Pod 时不创建 run。
- [ ] 同一工具版本登记 amd64/arm64 两个 artifact，验证任务只使用固定 artifact；目标滚动到不兼容 Node 时返回 `artifact_incompatible`，不静默切换。
- [ ] 固定间隔定时触发 `tool_package` 任务，验证预检失败只推进 `next_run_at`，不创建假失败 run。
- [ ] 成功 run 人工提升为案例或服务候选记忆，确认引用 `run_id/artifacts/log_path`，不直接写稳定 `MEMORY.md`。

### 12.4 P1 服务滚动自愈闭环

- [ ] `manual` 模式保持当前行为：新 Pod 未分发时产生可恢复的 `need_action`，不创建 run。
- [ ] `auto_on_missing` 模式在服务滚动后只补分发到本次解析出的 Ready Pod，校验通过后创建 run。
- [ ] `auto_on_missing` 遇到 `sha256_mismatch` 时不覆盖；`auto_repair` 只有显式授权后才能重新分发。
- [ ] 手动、定时和 Agent 触发复用同一个 `ToolDistributionGateway`，分发历史和审计来源可追溯。
- [ ] 并发触发同一工具、同一 Pod 和同一 sha256 时只执行一次真实分发。
- [ ] 页面按“解析服务 → 补分发 → 校验 → 执行”展示过程，错误信息包含原因和下一步动作。
