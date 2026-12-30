# Phase 1 治理型证据采集规格与验收

> 历史记录，保留当时的判断和验收依据。当前功能见[文档导航](../README.md)，最新实测见[验收记录](../plans/2026-12-28-arthas-reliability-verification.md)。

## 1. 文档定位与冻结边界

本文冻结方向 B「治理型证据采集与诊断动作入口」Phase 1 的范围、依赖顺序、接口语义与验收标准。上位依据为 [`docs/plans/2026-11-22-proactive-diagnosis-architecture-and-tasks.md`](2026-11-22-proactive-diagnosis-architecture-and-tasks.md) 与 [`docs/plans/2026-11-23-proactive-diagnosis-status-and-delta.md`](2026-11-23-proactive-diagnosis-status-and-delta.md)。本文批准前不编写实现代码和测试代码。

### 1.1 目标

建立统一的诊断目标身份、版本化采集目录、执行到证据的自动闭环，以及不会掩盖部分失败的批量安全预览。首个实施切片依次完成 D6、D5、D1/D2，为后续确定性诊断场景提供可信输入。

### 1.2 范围内

- Cluster、Node、Pod、Container、Workload 五类目标的统一身份、选择、预览、授权和重试语义。
- 工具与采集器的版本、摘要、运行环境、参数、输出、风险和保留策略目录。
- 所有 Task Center 终态执行自动生成或关联 `run_id`、`evidence_id`，并进入 EvidenceHub。
- 批量执行的数量、范围、风险、确认要求和部分失败语义。
- D6 系统服务账户与共享可见性判断。
- D5 Workload 级异常合并与冷却。
- D1/D2 Warning Event 与 Pod/容器状态两类信号及独立证据。
- 热更新确认旁路收敛到既有治理链。

### 1.3 范围外

- 不新增数据库表，不做旧库原位迁移。
- 不实现远程 Node 命令执行，不把 Node 执行静默降级为 Pod 执行。
- 不实施方案 3 常驻采样。
- 不实现 RAG、向量检索、记忆自动晋升、多 Agent 并行委派或多模型路由。
- 不实现多实例分布式锁。
- 不默认启用 live 外部 MCP。
- 禁止自由命令与任意文件读取；REST、MCP、Agent、定时任务四个入口均执行同一拒绝策略。
- 不实现生产自动修复或不可回滚动作的自动执行。
- D3 基线窗口只保存在内存中，进程重启即丢失；此限制必须在相关说明中明示。

## 2. 现状证据与断点

| 领域 | 当前证据 | Phase 1 结论 |
| --- | --- | --- |
| 目标解析 | [`services/batch_target_resolver.py`](../../services/batch_target_resolver.py) 已支持 Pod/Container 展开与 Node 过滤；`resource_type=node` 被明确拒绝 | 复用解析器，补齐统一身份；不得开放伪远程 Node 执行 |
| 工具目录 | `tool_packages`、工具产物表已保存版本、SHA256、支持系统和安装信息 | 在既有表与 JSON 字段上补完整目录契约，不新增表 |
| 执行记录 | `task_logs.id` 是 Task Center 的权威 `run_id`；批量已有 `partial` 状态 | 所有通道复用该标识，保留部分失败状态 |
| 证据入库 | `AgentTaskCenterBridge` 仅为 Agent action 调用 `EvidenceCollector.from_task_run` | 新增普通执行适配入口，禁止伪造 Agent 计划锚点 |
| 主动会话 | [`services/anomaly_detector.py`](../../services/anomaly_detector.py) 选择首个 active admin；`EvidenceHub` 使用传入用户建会话 | 改为系统服务账户持有，按目标授权可见 |
| 异常合并 | 当前冷却键为 Pod + rule | 改为 Workload + rule，并保留 Pod 信号明细 |
| 信号来源 | K8s Event 与状态采集尚未形成并列的规范化输入 | Event 与状态快照分别入证据，禁止文本替代状态 |
| 风险执行 | 热更新存在确认字段被直接置真的旁路 | 所有中高风险动作统一经 SafetyGate 与人工确认 |

## 3. 架构契约

```mermaid
flowchart TD
    A[统一目标选择] --> B[目录与版本解析]
    B --> C[安全预览与授权]
    C --> D[SafetyGate]
    D --> E[ActionExecutor]
    E --> F[Task Center run_id]
    F --> G[工件采集]
    G --> H[EvidenceHub 自动入库]
    H --> I[解析与 evidence_id]
    I --> J[Agent 确定性关联]
    J --> K[有界模型提议或人工裁决]
    K --> C
    classDef control fill:#e8f0fe,stroke:#4285f4,color:#174ea6;
    classDef evidence fill:#e6f4ea,stroke:#34a853,color:#137333;
    classDef human fill:#fef7e0,stroke:#fbbc04,color:#7a4f01;
    class A,B,C,D,E,F,G control;
    class H,I,J evidence;
    class K human;
```

### 3.1 唯一治理链

真实动作只能沿 `CapabilityRegistry → SafetyGate → ActionExecutor → Task Center → Evidence` 执行。工具分发、定时采集、Agent 动作、热更新和未来修复动作均不得建立旁路。Task Center 的 `task_logs.id` 是唯一权威外部 `run_id`；EvidenceHub 自生成的 `gc-<hex>`、`k8s-<hex>` 只能作为非执行引线，不能证明动作经过治理链。

### 3.2 职责边界

| 主体 | 独占职责 | 禁止事项 |
| --- | --- | --- |
| Agent 确定性代码 | 触发、去重、合并、Scope 解析、执行编排、工件解析、证据关联、ID 校验、风险分级 | 不把规则可判定事实交给模型 |
| 大模型 | 假设排序、因果解释、白名单内下一步取证提议、Playbook 摘要 | 不下发命令、不提供事实、不晋升知识、不决定风险、不输出缺少 `supporting_evidence_ids` 的条目 |
| 人 | 中高风险批准、业务语义裁决、知识晋升、Scope 歧义确认 | 不以模型自述替代批准证据 |

## 4. P0 一：统一目标模型

### 4.1 规范目标

单目标和批量目标共用同一规范结构。字段名保持现有实现风格，不建立第二套对象。

| 字段 | 类型 | 必填条件 | 语义 |
| --- | --- | --- | --- |
| `cluster_name` | string | 全部目标 | 集群逻辑名，按配置解析，不使用展示名猜测 |
| `node_name` | string | Node 目标、Pod 已调度时 | Node 身份；Pod 目标中作为归属事实 |
| `namespace` | string | Pod/Container/Workload | Namespace 身份 |
| `workload_kind` | string | Workload 目标或可解析 Pod | 封闭枚举：`Deployment`、`StatefulSet`、`DaemonSet`、`Job`、`CronJob` |
| `workload_name` | string | 同上 | Workload 名称 |
| `workload_uid` | string | 可获得时 | Workload 重建身份校验 |
| `pod_name` | string | Pod/Container 目标 | Pod 名称 |
| `pod_uid` | string | 全部可执行 Pod/Container 目标 | Pod 重建身份校验；缺失即拒绝执行 |
| `container_name` | string | Container 目标或多容器 Pod | 容器名；多容器未指定时返回 `container_ambiguous` |
| `container_selector` | object | Workload 展开且未指定单容器时 | 使用既有标签或容器名选择规则，展开后固定具体容器 |
| `resource_type` | enum | 全部目标 | `cluster`、`node`、`workload`、`pod`、`container` |
| `target_key` | string | 全部规范目标 | 由下方确定性算法生成，服务端重新计算 |

### 4.2 身份与重试

- `cluster`：`cluster:<cluster_name>`；仅作为授权根、选择范围和证据 Scope，不是可直接执行目标。展开时必须限定调用者已授权的 Namespace 与选择器；请求直接执行返回 `unsupported_cluster_execution`。
- `node`：`node:<cluster_name>:<node_name>`。
- `workload`：`workload:<cluster_name>:<namespace>:<workload_kind>:<workload_name>`。
- `pod`：`pod:<cluster_name>:<namespace>:<pod_name>`；执行前强制以 `pod_uid` 复核。UID 缺失返回 `target_identity_unverified`，发现重建返回 `target_replaced`，两者均拒绝执行且不得自动重试到同名新 Pod。
- `container`：`container:<cluster_name>:<namespace>:<pod_name>:<container_name>`；同样强制受 `pod_uid` 约束。
- 选择器只影响候选集合，不进入持久身份。执行前重新展开并生成新的预览令牌。
- Workload 通过 ownerReferences 解析到规范 Workload 身份，再展开为就绪、未终止的 Pod 列表；多容器 Pod 必须由选择规则唯一确定容器。预览固定每个 Pod UID 与容器名，执行前再次复核。
- 重试必须显式携带原 `target_key`、原 `run_id` 与失败类别；仅 `target_missing`、`transient_exec_error` 可自动重试，最多 1 次。重试创建新的 `task_logs.id/run_id`，通过 `retry_of_run_id` 指向原运行；原运行终态与证据保持不变，新运行拥有独立终态与证据。`permission_denied`、`target_replaced`、`target_identity_unverified`、`unsupported`、`invalid_artifact` 不自动重试。
- Node 在 Phase 1 可作为过滤条件、预览维度和证据 Scope；请求 Node 执行返回 `unsupported_remote_node_execution`，不得改写为 Pod 执行。

### 4.3 单批共用语义

选择、预览、授权、执行、重试必须调用同一目标服务。批量 API 返回的每个结果保留原规范目标和 `target_key`。REST 与 MCP 的目标授权使用同一个判断函数，不允许各写一套。认证主体由各入口现有会话或 Token 解析，匿名、过期和失效凭据统一拒绝；内部系统任务也通过同一授权入口解析目标权限，不绕过 Namespace 校验。

## 5. P0 二：版本化工具与采集器目录

### 5.1 目录条目

复用 `tool_packages` 与既有工具产物数据。一个可执行目录条目必须包含以下字段；缺失字段的条目不进入可执行目录。

| 字段 | 约束 |
| --- | --- |
| `catalog_key` | 稳定名称，区分工具与采集器用途 |
| `version` | 非空版本，与产物绑定 |
| `variants` | 非空数组；每个变体包含 `artifact_id`、`architecture`、`libc`、`sha256`、`file_size` |
| `architectures` | 由变体汇总，封闭枚举 `x86_64`、`aarch64` |
| `libc` | 由变体汇总，封闭枚举 `glibc`、`musl`、`any` |
| `parameters_schema` | JSON Schema，未知参数拒绝 |
| `output_types` | Phase 1 封闭枚举：`task_run`、`gc_log_facts`、`heap_facts`、`thread_dump_facts`、`file_artifact`；扩展必须升级目录版本 |
| `risk_level` | `low`、`medium`、`high`，由 CapabilityRegistry 的映射决定，目录不能自行降级 |
| `retention_policy` | `run_default`、`evidence_default`、`ephemeral` 之一，含义见下 |
| `compatibility_status` | `compatible`、`incompatible`、`unknown`，由目标探测与变体匹配计算 |

### 5.2 选择规则

1. 按 `catalog_key` 与显式版本选择；未指定版本时选择目录中标记为默认的最高可用版本，不自动选择 prerelease。
2. 用目标 Pod 探测结果匹配变体架构与 libc；每个可执行变体只有一个产物 ID 和一个 SHA256。`unknown` 不允许执行需要二进制的采集器。Cluster 与 Node 不是二进制执行目标，不进行 Pod 变体匹配，也不得直接执行；Workload 必须先展开为 Pod/Container 后再匹配。
3. `/tmp` 可用空间必须至少为工具文件大小的 2 倍，否则返回 `disk_insufficient`。
4. 执行快照保存目录版本、选中变体、产物 ID、SHA256、参数 Schema 摘要、风险等级和保留策略。运行中目录变更不改变该次执行。
5. 路径必须位于允许的安装根目录，拒绝遍历、系统敏感目录和任意路径覆盖；禁止自由命令与任意文件读取。
6. `run_default` 的原始工件默认保留 7 天，`evidence_default` 的事实与元数据默认保留 90 天；两者均可由既有保留配置缩短，不得无限期延长。`ephemeral` 在 EvidenceHub 确认持久化工件后立即清理，入库未确认时最多保留 24 小时。清理由 Task Center 保留任务负责，删除结果进入运行记录。

## 6. P0 三：执行自动进入 EvidenceHub

### 6.1 普通执行适配

Task Center 每次进入终态时，由统一完成钩子调用 EvidenceHub 的普通执行入库入口。该入口复用 `EvidenceCollector` 的脱敏、Scope、产物和解析能力，但不伪造 `plan_id`、`action_id` 或 Agent 会话上下文。

- 权威 `run_id` 来自 `task_logs.id`。
- 有诊断会话时，证据关联该会话；无诊断会话时，为该执行所有者复用或创建既有 `agent_sessions` 中的证据账本会话，`incident_id = collection:<target_key>`，`plan_id`、`action_id` 为空。
- 每次执行至少生成一条 `task_run` Evidence，记录真实终态、退出码、耗时和目标快照；该条证据为 `primary_evidence_id`，完整集合写入 `evidence_ids`。
- 每个工件生成独立 Evidence，并保留 `artifact_id`、SHA256、输出类型和原 `run_id`。
- 解析成功生成对应事实 Evidence；解析失败生成失败状态的工件 Evidence，保留错误类别，不得把坏工件标为解析成功。
- `evidence_id` 由确定性代码在证据规范化时生成并持久化；同一 `run_id + evidence_type + artifact_id + parser_version` 重复入库必须去重。不同 `run_id` 的重复定时采集必须生成新证据。
- 终态提交前先在既有 `task_logs.result_json` 写入 `_evidence_delivery=pending`，与终态在同一事务提交；成功后写 `delivered` 与 `primary_evidence_id`、`evidence_ids`。投递失败不得回滚 Task Center 动作。
- 投递 worker 按 5 秒、15 秒、45 秒、135 秒、405 秒间隔最多重试 5 次；同一投递周期累计最多 6 次真实调用。每次真实调用前必须在数据库事务中原子占用投递租约并登记 `delivery_cycle`、`delivery_attempt_count`、`delivery_lease_owner`、`delivery_lease_until`；租约未过期或条件更新失败不得调用 EvidenceHub。耗尽后标记 `dead_letter`，不再自动重试，并在运行详情与任务中心显示。
- 对账任务每 5 分钟扫描超过 5 分钟仍为 `pending` 的终态运行，沿用当前 `delivery_cycle` 的 `delivery_attempt_count` 与既有预算继续投递，不得重置预算；已标记 `dead_letter` 的运行跳过。worker、对账与人工重驱均通过同一租约竞争，任何时刻同一周期最多一个真实调用。`delivered` 与证据去重键共同保证重复投递不产生第二组证据。
- `dead_letter` 的人工重驱只允许 admin 执行，必须提交原因；在既有 `task_logs.result_json` 追加 `redrive_history`，记录操作者、时间、原因与重驱前状态。重驱原子创建新的 `delivery_cycle`，仅重置新周期的 `delivery_attempt_count` 为 0，并开启最多 6 次真实调用的新周期；原周期记录保持不变，自动对账只消费当前周期预算。
- 所有状态变化复用既有 `task_logs.result_json`，不新增表；状态写入使用条件更新，防止并发 worker 覆盖已完成的投递结果。
- EvidenceHub 不可用时执行结果明确返回 `evidence_pending`；只有持久化成功才返回 `evidence_delivered`，不得把进程内成功当作业务完成。

### 6.2 证据状态

| 状态 | 含义 | 是否可支持结论 |
| --- | --- | --- |
| `observed` | 原始事实已采集 | 是，限事实本身 |
| `parsed` | 解析器成功生成事实 | 是 |
| `failed` | 执行或工件明确失败 | 仅支持失败事实 |
| `invalid` | 工件损坏、格式不符或摘要不一致 | 否 |

### 6.3 脱敏与引用

- 入库前按既有规则移除命令、脚本、任意文件内容、凭证和敏感输出。
- 模型只接收脱敏 `EvidenceBundle`。
- 反馈中的 `supporting_evidence_ids` 必须逐条存在于当前会话证据集合；伪造 ID 被拒绝或标记为未验证，不能形成结论。
- 外部分析只能引用证据，不能通过反馈接口触发执行。

### 6.4 定时触发身份与幂等

- 定时任务的每次计划触发生成新的 `run_id` 与新证据；完成事件重复投递只更新原运行，不生成第二组证据。
- 触发幂等键为 `task_definition_id:scheduled_at:target_key`。创建运行前按任务定义串行化检查，并在既有 `task_logs.params_json` 中查询该键；已存在时返回原运行，不重复执行。
- 每次触发均通过统一预览服务生成新的 `preview_id` 和令牌，不复用历史令牌。授权、目标 UID、目录快照或参数变化时拒绝本次触发并记录原因。
- 进程内锁只保证单实例串行化；多实例不承诺全局恰好一次执行，该限制与 D5 一致。

## 7. P0 四：批量执行安全预览

### 7.1 预览契约

执行前预览必须返回：

| 字段 | 语义 |
| --- | --- |
| `target_count` | 展开后的规范目标总数 |
| `counts_by_type` | 按 Cluster/Node/Workload/Pod/Container 分组数量 |
| `counts_by_cluster_namespace` | 跨集群与 Namespace 分布 |
| `deduplicated_count` | 按 `target_key` 去重数量 |
| `effective_scope` | 授权后的有效目标集合与范围摘要 |
| `rejected_targets` | 越权、无法解析、已消失目标及原因 |
| `unsupported_targets` | 远程 Node 等不支持执行目标 |
| `risk_summary` | low/medium/high 数量与最高风险 |
| `irreversible_actions` | 不可回滚动作列表；存在时禁止自动执行 |
| `requires_confirmation` | 中高风险、跨 Namespace、目标数超过 50、发生截断或存在部分拒绝时任一成立即为真 |
| `preview_content_digest` | 对目标快照、目录版本、参数和风险计算的确定性摘要；仅用于检测内容变化，不作为执行凭证 |
| `preview_id` | 一次性预览令牌 ID，与服务端签发的不可猜测令牌绑定 |

### 7.2 预览、确认与重放

- 预览令牌绑定认证主体、规范化 Scope、`preview_content_digest` 和过期时间，有效期 10 分钟；服务端只保存令牌 SHA256，令牌只在当前服务进程内保存，最多保留 1000 条，进程重启后全部失效并要求重新预览。
- 执行请求必须同时提交 `preview_id` 与令牌。服务端原子校验并消费令牌，重复提交返回 `preview_replayed`，不得执行。
- 执行前重新校验摘要、目标 UID、目录快照、风险与授权。任何变化返回 `preview_stale` 或 `permission_denied`，已消费令牌不得复用，必须重新预览。
- 合法的重复采集必须创建新预览和新令牌；同一内容摘要可以再次出现，不因摘要相同而拒绝新的预览。
- 目标全部越权或失效时返回 `authorization_denied`，不创建运行；部分目标被拒绝时返回授权后的有效集合与 `rejected_targets`，只有用户确认后才执行有效目标。仅有不支持目标时返回 `unsupported_targets`，不得改写目标类型。
- 批量确认阈值由后端常量 `BATCH_CONFIRM_TARGET_THRESHOLD = 50` 提供；超过 50 个有效目标必须确认，阈值在 Phase 1 不做动态配置。

### 7.3 部分失败语义

- 批量终态只有 `success`、`partial`、`failed`、`cancelled`；预览阶段的全拒或全不支持不创建运行，分别返回 `authorization_denied` 或 `unsupported_targets`。
- 聚合对象覆盖全部候选目标，并返回 `outcome_counts`：`succeeded`、`failed`、`rejected`、`unsupported`、`cancelled`。全部候选成功才为 `success`；至少一个成功且存在失败、拒绝或不支持目标时为 `partial`；没有取消且全部候选均已终止、零成功时为 `failed`，包括可执行目标全部失败以及可执行目标全部被拒绝或标记不支持。
- 用户取消且仍有未完成目标时，终态为 `cancelled`，同时保留已完成、失败、拒绝和不支持计数；全部目标已终止后的取消请求不改变既有终态。
- 每个目标返回独立状态、错误码、是否可重试、`run_id` 和证据引用。部分拒绝后即使有效目标全部成功，聚合状态仍为 `partial`，不得掩盖未执行目标。
- 前端必须展示“部分成功”及失败、拒绝、不支持数量，不得使用全绿状态。
- 预览后目标集合、目录版本或风险发生变化时返回 `preview_stale`，要求重新预览。

## 8. D6：系统服务账户与可见性

### 8.1 身份

- 复用既有 `users` 表保存系统服务账户，不新增表。
- 账户名固定为 `system:proactive-diagnosis`，不可登录、不可交互式使用、不持有 API Token。
- 主动预检会话的 `agent_sessions.user_id` 固定为该账户。
- 主动会话元数据固定标记 `trigger_source = anomaly_auto`。Event 信号幂等键为 `anomaly:<cluster>:<namespace>:<rule_id>:event:<event_uid>`；状态信号幂等键为 `anomaly:<cluster>:<namespace>:<rule_id>:status:<pod_uid>:<status_fingerprint>`，重启信号额外包含上次基线值。幂等键保存在既有会话 Scope JSON 中，创建前查询复用。
- 执行动作的实际发起者、规则和事件 ID 保存在会话元数据或 Evidence 属性中，不能冒用系统账户作为人工操作者。

### 8.2 可见性

- REST 与 MCP 调用同一个 `can_view_proactive_session(user, session)` 判断。
- 判定输入为会话 Scope 中的集群与 Namespace；admin 沿用既有全局权限，普通用户必须具有对应集群和 Namespace 授权。
- 列表、详情、EvidenceBundle 和资源读取全部使用同一判断。
- 跨 Namespace 的批量或主动会话要求用户覆盖会话 Scope 中的全部 Namespace；Workload 身份本身只属于一个 Namespace。Scope 不明确时转人工，不自动扩大范围。
- 授权在每次读取、预览和执行前重新判断；用户授权被撤销后，后续 REST/MCP 请求立即拒绝。定时任务保存创建时的所有者、目标快照与目录快照，每次触发前重新检查所有权与集群/Namespace 授权；撤销时将该目标记为 `permission_denied`，不得沿用旧授权执行。
- 已返回给客户端的数据无法追回，但后续新请求不得再次返回；列表与资源读取在授权变化后立即生效。

### 8.3 D6 验收

- 两个用户分别授权不同 Namespace，只能看到各自主动会话。
- 同一会话通过 REST 与 MCP 读取的判定结果一致。
- 系统账户无法登录，且不出现在普通用户下拉选择中。
- 未授权用户无法通过列表、详情、bundle 或资源 URI 获取会话或证据。
- 不新增表，既有主动会话创建保持幂等。
- 同一 Event UID 或同一状态指纹重复触发返回原会话，`trigger_source` 固定为 `anomaly_auto`，系统账户不作为人工操作者。

## 9. D5：Workload 级合并与冷却

### 9.1 合并键

合并键为 `cluster_name + namespace + workload_kind + workload_name + rule_id`。Pod 名和容器名不进入合并键。冷却窗口为 900 秒，以服务进程内单调时钟计量。

- 同 Workload、同规则在窗口内多次异常只创建一个 Workload 级主动会话。
- 会话证据保留全部触发 Pod、容器、Event UID 和状态快照引用。
- 窗口结束后出现新信号才创建新会话；同一次扫描中的重复信号必须在事务性创建前合并。
- 无法解析 Workload 的 Pod 使用 Pod 级降级键，并在元数据标记 `workload_unresolved`；不得伪造 Workload。
- 多实例部署不提供分布式去重保证；本限制须保留在文档中。

### 9.2 D5 验收

- 同 Workload 两个 Pod 在同一轮扫描触发同规则，只生成一个会话。
- 窗口内后续扫描不重复建会话，但可补充证据。
- 不同 Workload 或不同规则互不错误合并。
- Workload 解析失败时使用明确降级键，不产生伪 Workload 会话。

## 10. D1/D2：双信号源与独立证据

### 10.1 信号归一化

| 信号源 | 必采信号 | 证据类型 | 禁止判定 |
| --- | --- | --- | --- |
| Warning Event | `BackOff`、`Unhealthy` 或探针失败、`FailedScheduling` | `kubernetes_event` | 不把 Event 文本当作容器终止状态 |
| Pod/容器状态 | `OOMKilled`、`CrashLoopBackOff`、`Evicted`、重启次数增长 | `pod_snapshot` | 不只凭 Event 文本推断状态 |

- 保留 Event 原文、UID、类型、原因、次数和观测时间。
- 状态快照保留阶段、容器状态、`restartCount`、`lastState` 和资源用量可得字段。
- 首次观察到重启次数只建立基线；只有 `restartCount` 相对上次快照增长才触发。
- 同一异常可同时拥有 Event 与状态证据，但两类证据不得互相覆盖。
- 采集类 K8s 上下文证据必须引用真实 Task Center `run_id`；无法获得真实执行记录时只允许生成非执行性的上下文快照，且不得宣称完成治理化采集。

### 10.2 D1/D2 验收

- 仅有 `OOMKilled` Event 文本、没有状态证据时，不产生 OOM 状态结论。
- 状态中出现 `OOMKilled` 时生成 `pod_snapshot`，可触发 memory-oom 场景。
- Event 与状态同时存在时生成两条独立证据。
- 重启次数未增长不触发；增长一次只触发一次，并在后续重复快照中去重。

## 11. 实施切片与依赖顺序

总顺序固定为 `D6 → D5 → D1/D2 → D7 → D8/D9 → D3/D4 → D10 → D12 → D14 → D13`。本轮首个切片只实施 D6、D5、D1/D2 及其必要的 P0 基础适配。

| 顺序 | 交付物 | 依赖 | 完成证据 |
| --- | --- | --- | --- |
| 1 | 统一目标服务与身份计算 | 本文批准 | 单批目标契约测试 |
| 2 | 版本化目录读取、变体匹配与执行快照 | 统一目标 | 目录版本、架构/libc、空间与漂移测试 |
| 3 | Task Center 终态自动证据适配与投递恢复 | 统一目标、目录快照 | 普通执行入库、去重与故障恢复测试 |
| 4 | 系统账户与共享可见性判断 | 统一 Scope、证据账本 | D6 越权与 REST/MCP 一致性测试 |
| 5 | 主动会话创建幂等与系统所有权 | D6 | 会话所有者与重复创建测试 |
| 6 | Workload 解析、合并键与 900 秒冷却 | D6 | D5 合并测试 |
| 7 | Event/状态双通道采集与证据分离 | D5、统一目标、自动证据适配 | D1/D2 信号测试 |
| 8 | 批量预览与部分失败呈现 | 上述契约 | 一次性令牌、预览陈旧与部分失败测试 |
| 9 | 热更新确认旁路收敛 | SafetyGate 既有接口 | 未确认动作被拒绝测试 |

后续 D8 确定性场景顺序固定为 `memory-oom → gc → thread-concurrency`，复用既有 heap、GC、thread 解析器。`gc_log_analyze` 可为 low 风险自动执行，但必须经完整治理链产生真实 `run_id`。

## 12. 最小闭环 Spike 验收

### 12.1 环境与角色

使用隔离测试集群和临时数据库，不连接生产集群。固定 1 个 Node、1 个 Pod、1 个低风险采集器、1 个定时任务、1 个 Agent 会话，跑通「执行—入库—解析—分析—复采」。Node 仅用于目标归属与预览，不执行远程命令。

### 12.2 成功路径

1. 选择 Node 作为过滤条件，展开到 1 个 Pod，生成预览摘要与一次性令牌。
2. 校验采集器版本、SHA256、架构、libc 和 `/tmp` 空间。
3. SafetyGate 允许 low 风险动作，ActionExecutor 创建 Task Center 运行。
4. 获得真实 `run_id`，采集工件并自动进入 EvidenceHub。
5. 解析器生成事实与 `evidence_id`，Agent 会话可读取脱敏 Bundle。
6. 模型仅基于证据提出一次白名单内复采提议，不直接执行。
7. 编排器重新执行预览、授权、SafetyGate 和 Task Center，生成复采运行的第二个 `run_id` 与新证据。
8. 定时任务再次触发生成定时任务运行的第三个 `run_id` 与新证据；同一触发幂等键的重复投递返回原运行。Agent 报告全部引用可验证 `evidence_id`。

### 12.3 五类反例

| 反例 | 注入条件 | 必须结果 |
| --- | --- | --- |
| 越权 | 用户无目标 Namespace 权限 | 预览和执行均拒绝，无 Task Center 动作、无证据泄露 |
| 重放 | 重复提交同一预览令牌、同一触发幂等键或重复投递完成事件 | 预览重放被拒绝；同一触发返回原运行；重复证据入库被去重 |
| Pod 消失 | 预览后 Pod 被删除或 UID 变化 | 返回 `target_missing` 或 `target_replaced`，不执行、不自动改投同名 Pod |
| 坏工件 | 工件损坏、SHA256 不匹配或解析器失败 | 生成失败/无效证据，报告不得给出解析成功结论 |
| 部分失败 | 两个目标中一个成功、一个失败 | 批量状态为 `partial`，展示失败目标与成功目标证据，禁止全绿 |

### 12.4 验收追溯矩阵

| 需求 | 契约位置 | 自动测试证据 | Spike 证据 |
| --- | --- | --- | --- |
| P0 一：统一目标模型 | [§4](2026-11-28-phase1-spec-and-acceptance.md#4-p0-一统一目标模型) | 五类身份、UID、单批共用、重试与 Node 拒绝用例 | 成功路径步骤 1；Pod 消失反例 |
| P0 二：版本化目录 | [§5](2026-11-28-phase1-spec-and-acceptance.md#5-p0-二版本化工具与采集器目录) | 版本固定、变体匹配、空间、摘要与保留用例 | 成功路径步骤 2 |
| P0 三：执行自动进入 EvidenceHub | [§3.1](2026-11-28-phase1-spec-and-acceptance.md#31-唯一治理链)、[§6](2026-11-28-phase1-spec-and-acceptance.md#6-p0-三执行自动进入-evidencehub) | 普通执行、去重、投递恢复、坏工件与伪造 ID 用例 | 成功路径步骤 3—5；坏工件反例 |
| P0 四：批量安全预览 | [§7](2026-11-28-phase1-spec-and-acceptance.md#7-p0-四批量执行安全预览) | 一次性令牌、阈值、全拒/部分拒绝与 `partial` 用例 | 部分失败反例 |
| D6：系统账户与可见性 | [§8](2026-11-28-phase1-spec-and-acceptance.md#8-d6系统服务账户与可见性) | 系统所有权、REST/MCP 同判、撤销授权用例 | 越权反例 |
| D5：Workload 合并 | [§9](2026-11-28-phase1-spec-and-acceptance.md#9-d5workload-级合并与冷却) | 同 Workload 合并、跨 Workload 隔离与冷却边界用例 | 同轮多 Pod 信号合并记录 |
| D1/D2：双信号源 | [§10](2026-11-28-phase1-spec-and-acceptance.md#10-d1d2双信号源与独立证据) | Event/状态分离、重启增长与去重用例 | 状态证据进入 Bundle |
| 最小闭环 | [§12.1](2026-11-28-phase1-spec-and-acceptance.md#121-环境与角色)—[§12.2](2026-11-28-phase1-spec-and-acceptance.md#122-成功路径) | 两次独立触发、同一触发重放、完整证据引用用例 | 1 Node + 1 Pod + 1 采集器 + 1 定时任务 + 1 Agent |
| 五类反例 | [§12.3](2026-11-28-phase1-spec-and-acceptance.md#123-五类反例) | 越权、重放、Pod 消失、坏工件、部分失败各至少一条用例 | [§12.3](2026-11-28-phase1-spec-and-acceptance.md#123-五类反例) 全项通过 |
| 安全边界 | [§1.3](2026-11-28-phase1-spec-and-acceptance.md#13-范围外)、[§6.3](2026-11-28-phase1-spec-and-acceptance.md#63-脱敏与引用)、[§13.1](2026-11-28-phase1-spec-and-acceptance.md#131-自动测试) | 四入口自由命令/任意文件读取拒绝用例 | 无旁路执行记录 |

## 13. 测试与发布门禁

### 13.1 自动测试

- 目标身份：五类目标、中文名称、Pod UID 变化、去重与不支持目标。
- D6：系统账户、REST/MCP 同判、列表/详情/资源越权。
- D5：同 Workload 合并、跨 Workload 隔离、冷却边界、解析失败降级。
- D1/D2：Event 与状态分离、重启增长触发、重复信号去重。
- 证据：普通执行入库、坏工件、脱敏、重复完成事件、伪造证据 ID、投递重试与对账恢复、worker/对账并发租约竞争、死信人工重驱新周期预算。
- 重试：仅允许两类失败自动重试一次，生成新 `run_id` 并保留 `retry_of_run_id`，原运行与证据不变。
- 定时任务：不同触发生成新 `run_id` 与证据、同一幂等键返回原运行、授权撤销后拒绝。
- 目录：版本固定、架构/libc 不匹配、空间不足、SHA256 漂移。
- 批量：内容摘要变化、一次性令牌过期与重放、跨 Namespace 确认、超过 50 个目标确认、全部拒绝与部分拒绝、零成功全终止兜底、部分失败、不可逆动作禁止自动执行。
- 安全边界：REST、MCP、Agent、定时任务四类入口均拒绝自由命令与任意文件读取，覆盖正常请求和字段伪装请求。
- 热更新：未确认拒绝、确认后仍受 SafetyGate 约束、真实 `run_id` 可追踪。

### 13.2 验证顺序

1. 对改动 Python 文件执行 `python -m py_compile`。
2. 对改动 JavaScript 文件执行 `node --check`。
3. 运行新增与受影响测试。
4. 运行受影响模块联合回归。
5. 运行 `python -m pytest -q`；`TEMP`、`TMPDIR` 和 `--basetemp` 全部指向 E 盘。
6. 对失败逐项归因，区分既存、并行改动和本次回归。
7. 执行 `git diff --check`。
8. 输出改动清单、命令结果、未验证项和回滚方式。

### 13.3 发布与回滚

- 本规格不授权生产发布、真实集群操作或数据库重建。
- 功能通过环境变量 `EVIDENCE_AUTOMATION_ENABLED` 统一控制，未设置时默认启用。
- 启用值仅接受 `1`、`true`、`yes`、`on`，不区分大小写并忽略首尾空白；禁用值接受 `0`、`false`、`no`、`off`。空值与其余值均按关闭处理，配置错误不得反向开启自动化。
- 该开关同时控制新建主动诊断会话、普通 Task Center 终态自动入库排队和后台自动 Evidence 投递；关闭后不创建系统账户或主动会话，不提交冷却/会话映射，不访问投递数据库，也不删除既有证据、待投递记录或治理标记。
- 运行中关闭时，已排队批次保留且停止真实 Hub 调用；重新启用后，既有投递单例可继续启动，普通检测与既有证据读取不受影响。
- 回滚只回退应用版本，不删除 Task Center 记录或 EvidenceHub 数据。
- 不创建提交、不重启 5005 服务、不连接真实集群、不重建真实数据库。

## 14. 护栏与完成定义

- 高风险动作人工确认率 100%。
- 可行动结论的 `evidence_id` 关联率 100%。
- 越权访问与未授权执行为 0。
- 不可回滚动作禁止自动执行。
- 北极星指标为“异常发现到可行动诊断的时间”；同时记录主动会话数、重复合并数、证据入库成功率、坏工件率和部分失败率。

本规格完成当且仅当：P0 四项均有可执行契约和验收用例；D6、D5、D1/D2 按依赖顺序实现；最小闭环成功路径与五类反例全部通过；全部验证命令有真实输出；不存在把 Node 执行、普通执行证据、模型结论或部分失败伪装为已完成的情况。
