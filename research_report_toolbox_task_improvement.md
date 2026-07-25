# 工具箱管理系统全面改进方案研究报告

## 执行摘要

当前 k8s-arthas-tool 的工具箱管理系统存在三个层面的结构性问题：任务与工具的闭环未真正打通、分发机制仍停留在单 Pod/显式列表阶段、前端交互在高负载和复杂会话下频繁失败。本次调研覆盖 `api/task_center.py`、`static/js/components/scheduler-wizard.js`、`static/js/components/toolbox.js`、数据库 Schema 及相关 Agent 端点，发现核心瓶颈在于：任务定义表未按设计规范固化 `execution_source`/`tool_package_id`/`tool_artifact_id`/`source_snapshot_json`/`target_type` 等字段，全部依赖 `params_json` 大字段；分发接口缺少 Namespace 展开、标签选择器和幂等控制；`GET /tasks/tool-options` 存在全量拉取+N+1 回库+每次重算 SHA256 的性能缺陷，且 `/api/agent/sessions/{id}/evidence` 的 409 冲突源于会话计划事件缺失。建议按“数据模型收敛 → 分发网关抽象 → 前端分页与状态可视化”三阶段落地，优先补齐字段、建立 `ToolDistributionGateway`、为工具选项接口增加分页/缓存/搜索。

## 背景与上下文

项目采用 Flask + SQLite 架构，后端核心集中在 `api/task_center.py`（约 6854 行），前端任务向导在 `static/js/components/scheduler-wizard.js`，工具箱管理在 `static/js/components/toolbox.js`。设计文档 `docs/specs/04-task-center.md` 与 `docs/plans/03-task-center-plan.md` 已经明确：任务中心应统一使用 `task_definitions` 和 `task_logs`，工具来源只保留 `tool_package`、`script_template`、`diagnosis_capability`、`inline_script` 四种，且工具包必须按不可变 `tool_artifact_id` 固定。然而当前实现仍混合旧字段，前端向导提交 `execution_mode` 与 `target`，后端任务定义表只有 `execution_mode` 列而没有 `target_type` 列，导致设计与实现之间存在明显偏差。

## 研究发现

### 1. 任务与工具逻辑串联问题

任务定义表结构位于 `models/schema.py:364-380`，当前字段包括 `id`、`name`、`execution_mode`、`template_id`、`runtime`、`script_body`、`timeout_seconds`、`params_json`、`target_json`、`status`、`created_by`、`created_at`、`updated_at`。设计文档中要求的 `execution_source`、`tool_package_id`、`capability_id`、`tool_artifact_id`、`source_snapshot_json`、`target_type` 均未作为独立列存在。`api/task_center.py:5519-5541` 的 `_build_task_definition_payload` 把这些字段打包进 `params_json`，使任务来源无法通过 SQL 索引或 JOIN 查询，也无法在数据库层保证外键约束。

前端向导 `static/js/components/scheduler-wizard.js:1054-1080` 提交时仍使用旧契约：发送 `execution_mode`（`node`/`pod`）和 `target`，而不是设计要求的 `target_type`（`node`/`service`/`pod`/`connection`）和 `target_json`。同时 `target_type='namespace'` 在提交前被直接阻止，提示“新版任务中心暂不支持按 Namespace 批量执行”。这导致 Namespace 批量任务在产品入口就被切断。

`tool_artifact_id` 概念几乎未实现。`tool_package_artifacts` 表虽然存在，但任务定义只引用 `tool_package_id`，运行时也按 `package_id` 查询分发，而不是按不可变 `artifact_id`。`api/task_center.py:4248-4267` 在 `get_user_tool_options` 中虽然会计算分发状态，但只针对当前已解析的 Pod，且结果仅作为选项的 `distributed` 字段返回，不会持久化到任务定义。

分发预检在向导中通过 `scWizardCheckToolDistribution` 调用，但预检结果只保存在前端内存 `_formData.distribution_check` 中。任务创建时该状态不会写入后端，任务执行时 `api/task_center.py:5625-5645` 的 `run_definition` 会重新执行 `_preflight_task_definition`，相当于重复劳动，且前后端预检口径可能不一致。

诊断能力作为任务来源时，`services/task_execution_gateway.py:125-128` 明确抛出 `execution_adapter_missing: diagnosis capability executor is not connected`。这意味着即使前端选择了诊断能力，后端也无法通过统一网关执行，闭环在此处中断。

### 2. 分发机制扩展问题

当前分发能力集中在 `api/task_center.py`。`POST /api/tasks/tool-packages/<id>/distribute`（4649-4776）与 `POST /api/tasks/distribute`（5066-5110）均要求请求中提供 `pod_name`，经过 `_validate_pod_target`（2587-2593）校验。`POST /api/tasks/batch-distribute`（5117-5204）虽然接收 `targets` 数组，但每个目标仍需显式指定 `cluster_name`、`namespace`、`pod_name`，本质仍是“显式 Pod 列表”批量，而非 Namespace 或标签选择器批量。

`api/task_center.py` 中已经存在 `_pods_by_selector`（2665-2671）和 `_resolve_service_pod_target`（2674-2709）等辅助函数，但它们目前只用于任务执行链路（如 `_resolve_pod_target_for_user`），分发接口并未复用。`api/clusters.py:245-309` 提供 `list_namespaces` 和 `list_pods`，前端具备获取 Namespace Pod 列表的能力，但分发 API 没有接收 `namespace` 或 `label_selector` 作为目标描述。

数据库层面，`tool_package_distributions` 表（`models/schema.py:479-498`）包含 `package_id`、`artifact_system`、`cluster_name`、`namespace`、`pod_name`、`container_name`、`install_path`、`local_sha256`、`pod_sha256`、`status` 等字段，但缺少 `artifact_id` 外键。`api/task_center.py:4821-4839` 的 `_record_tool_distribution` 按 `package_id` 和 Pod 目标写入记录，未区分同一版本的不同架构 artifact。也没有分布式/进程内幂等锁，同一 artifact 同一目标并发分发会重复执行 kubectl cp。

`static/js/components/toolbox.js:1928-1930` 的 `executeBatchDistribute` 目前仅弹出 toast，说明批量分发浮层仍是占位实现。工具箱前端没有 Namespace 选择器、标签输入框、跨 Pod 多选表格等组件。

### 3. UI 与交互体验问题

截图中的“加载失败！请求超时 (15s)”有明确根因。`static/js/core/api.js:70` 的 `safeGet` 默认超时为 15000ms，而 `static/js/components/scheduler-wizard.js:630` 调用 `safeGet('/tasks/tool-options', {})` 时不带任何分页或搜索参数。后端 `api/task_center.py:4200-4321` 的 `get_user_tool_options` 对三类来源分别做全表查询，并对每一行再调用 `_resolve_authoritative_task_source`（4234-4239、4282-4287、4309-4314），该函数内部又对每行回库查一次（`api/task_center.py:2812`）。此外 `_source_revision_digest`（`api/task_center.py:1300-1309`）对每行每次重新序列化 JSON 并计算 SHA256，造成 N+1 查询加 CPU 序列化瓶颈。响应体还包含大量 `source_snapshot`、`params_schema` 等嵌套 JSON，进一步放大网络传输和前端解析开销。

`/api/agent/sessions/{session_id}/evidence` 返回 409 的根因在于会话缺少 Plan 事件或会话 Scope 损坏。`api/agent.py:661-688` 的 `list_agent_session_evidence` 调用 `_task9_public_evidence_context`，后者调用 `load_current_plan`（`services/agent_harness/report_context.py:161-191`）。如果会话中没有任何 `event_type='plan'` 事件，或 `session.scope` 解析失败，会抛出 `ReportContextError`（继承 `ValueError`），最终返回 409。这与工具箱管理页面本身无直接关系，但说明 Agent 会话与任务中心/工具箱的闭环尚未稳定衔接，用户在新建任务弹窗同时可能触发 Agent 证据轮询，导致冲突错误被误展示。

`toolbox.js` 中搜索框存在过度 hardening。`isToolboxAutofillValue`（57-60）把 `admin`、`administrator` 和包含 `@` 的字符串视为自动填充值并清空，这可能在用户搜索包含这些关键词的工具时造成困惑。`hardenToolboxSearchInputs`（77-96）使用多个 `setTimeout` 反复同步输入框，既增加代码复杂度，也可能与用户正常输入冲突。

分发状态反馈不足。`toolbox.js` 中工具卡片展示 `supported_systems` 和 artifact 文件状态，但没有统一的“已分发/未分发/版本不一致”状态徽章，也没有按 Pod 维度的分发矩阵。批量分发浮层未完成，用户无法直观选择 Namespace 或标签批量目标。

## 综合分析

三个问题并非孤立，而是同一架构债务在不同层面的表现。任务定义未固定来源和 artifact，导致运行时必须依赖 `params_json` 解析，运行前无法高效判断是否需要补分发；分发接口缺乏抽象层，无法支撑 Namespace/标签批量目标；前端为弥补后端能力不足，在向导中增加了大量状态检查和二次预检，但后端接口未做分页缓存，高负载下直接超时。最终用户在新建任务弹窗中看到的是“工具选项加载失败”，同时 Agent 证据接口因会话状态不完整返回 409，进一步降低可信度。

从设计一致性看，当前实现与设计文档的差距主要体现在：设计文档要求 `task_definitions` 必填 `execution_source` 物理字段，实际只存在于 `params_json` 内；设计文档要求工具任务固定 `tool_package_id + tool_artifact_id`，实际缺少 `tool_artifact_id`；设计文档要求 `target_type` 独立字段，实际由 `execution_mode` 列表达，且 `namespace` 被前端拒绝；设计文档规划 `ToolDistributionGateway`（F10），实际尚未实现，分发逻辑仍散落在 `api/task_center.py` 中。

## 改进方案

### 第一阶段：任务定义模型收敛

将 `task_definitions` 表扩展为包含以下独立列：`execution_source`（TEXT，必填）、`tool_package_id`（INTEGER，可空）、`tool_artifact_id`（INTEGER，可空）、`capability_id`（INTEGER，可空）、`template_id`（INTEGER，可空）、`source_snapshot_json`（TEXT，必填）、`target_type`（TEXT，必填）、`target_json`（TEXT，已存在）。同步删除旧 `execution_mode` 在任务定义中的语义，改为仅由 `target_type` 表达目标类型，由 `task_logs.execution_mode` 表达触发方式（`manual`/`scheduled`/`immediate`/`agent`）。

在 `api/task_center.py` 中新增或调整 `_build_task_definition_payload`：校验 `execution_source` 属于四类来源之一；`tool_package` 来源必须提供 `tool_package_id` 和 `tool_artifact_id`；`script_template` 来源必须提供 `template_id`；`diagnosis_capability` 来源必须提供 `capability_id`；`inline_script` 三者为空。来源快照在服务层生成，包含名称、版本、风险等级、参数 Schema、入口命令、sha256，并写入 `source_snapshot_json`。

前端 `scheduler-wizard.js` 提交时改为 `target_type` 与 `target`，移除 `execution_mode`。保留 `target_type='namespace'` 并将其作为批量任务的合法入口，由后端在任务执行时解析为多个 Pod。

### 第二阶段：建立工具分发网关

新建 `services/tool_distribution_gateway.py`，对外暴露 `inspect` 和 `ensure` 两个核心方法：`inspect` 仅检查目标 Pod 上是否存在与 artifact 的 `install_path` 和 `sha256` 匹配的分发记录；`ensure` 根据策略 `manual`/`auto_on_missing`/`auto_repair` 决定是否执行 kubectl cp。同一 `artifact_id + cluster + namespace + pod + container + install_path + sha256` 使用进程内锁（或后续升级为 SQLite 租约/分布式锁）保证幂等。分发完成后必须重新读取 Pod 端 sha256 并写入 `tool_package_distributions`。

将 `api/task_center.py` 中的 `distribute_tool_package`、`distribute_single_tool`、`batch_distribute`、`_do_distribute` 逐步迁移到 `ToolDistributionGateway`，原路由仅作为薄适配层。`/tool-packages/<id>/distribute` 改为接收 `artifact_id`，而不是让后端猜测 artifact。

扩展批量分发 API：`POST /api/tasks/batch-distribute` 支持 `target_type: 'namespace'`，接收 `cluster_name`、`namespace`、`label_selector`（可选），后端调用 `list_pods` 自动展开为 Pod 列表；支持 `target_type: 'selector'`，直接按 `label_selector` 跨 Namespace 筛选 Pod；支持 `target_type: 'pods'`，保持现有显式 Pod 列表。返回结构统一为 `results` 数组，每项包含目标 Pod、状态、错误信息、duration_ms、distribution_id。

### 第三阶段：前端分页与状态可视化

重构 `GET /tasks/tool-options`：增加 `source`、`q`、`limit`、`offset` 参数，默认 `limit=50`；在 SQL 层对 `name`/`description` 做 LIKE 过滤；`_source_revision_digest` 结果写入表字段或缓存，避免每次重算；列表接口只做基础存在/权限/状态过滤，点击具体选项时再调完整校验。如内部仍需要 `capability_registry` 聚合，建议拆分为三个独立端点：`/tool-options/packages`、 `/tool-options/templates`、 `/tool-options/capabilities`，前端按当前标签按需加载。

`scheduler-wizard.js` 中：工具选项下拉改为支持搜索的异步加载组件，输入关键词后触发后端搜索；增加骨架屏、超时重试、后台静默刷新；错误提示区分“网络超时”“无权限”“无可用工具”等具体原因。分发预检状态可展示为进度条或阶段徽章，包含“解析目标 → 检查分发 → 校验 sha256 → 可执行”四阶段。

`toolbox.js` 中：工具卡片增加统一的分发状态徽章（未分发、已分发、版本不一致、分发失败）。批量分发浮层改为完整组件：左侧选择目标方式（Namespace、标签选择器、多选 Pod），右侧展示待分发 Pod 列表及当前分发状态，底部显示批量确认与执行进度。移除或简化 `isToolboxAutofillValue` 和 `hardenToolboxSearchInputs` 的过度同步逻辑，改为在提交/搜索时做一次性校验。

对于 Agent evidence 409 问题，建议在 `api/agent.py` 中：当会话缺少 Plan 事件时返回更明确的错误码（如 `plan_required`），前端在调用证据接口前检查会话状态；或者将 evidence 端点改为在 Plan 缺失时返回空数组而不是 409，避免非 Agent 页面被错误状态污染。

## 实施路线图

| 阶段 | 主要工作 | 关键文件 | 预期收益 |
|------|---------|----------|----------|
| P0（2-3 周） | 扩展 `task_definitions` 表；修改 `_build_task_definition_payload` 和 `scheduler-wizard.js` 提交契约；`tool-options` 增加分页/搜索/缓存 | `models/schema.py`、`api/task_center.py`、`static/js/components/scheduler-wizard.js`、`static/js/core/api.js` | 任务来源可追溯，新建任务弹窗不再超时 |
| P1（2-3 周） | 建立 `ToolDistributionGateway`；批量分发支持 Namespace/标签/多选 Pod；`tool_package_distributions` 增加 `artifact_id` | `services/tool_distribution_gateway.py`、`api/task_center.py`、`models/schema.py` | 分发逻辑统一，支持批量运维 |
| P2（1-2 周） | 工具箱 UI 状态可视化、批量分发浮层、分发状态徽章、Agent evidence 错误处理优化 | `static/js/components/toolbox.js`、`static/css/components/toolbox.css`、`api/agent.py` | 界面直观易用，错误信息明确 |

## 风险与验收标准

主要风险包括：数据库 Schema 变更需要重建开发环境（按项目惯例不编写迁移脚本）；`params_json` 大字段中遗留字段需要清理，避免新旧双写；`ToolDistributionGateway` 的进程内锁在 Gunicorn 多 worker 部署下会失效，需要后续升级为分布式锁；诊断能力执行器未接入 `TaskExecutionGateway`，如果优先做工具包闭环，诊断能力任务仍会失败。

验收标准：新建数据库的 `task_definitions` 包含 `execution_source`、`tool_package_id`、`tool_artifact_id` 等独立列；`GET /tasks/tool-options` 在 100 个工具包、200 个模板、50 个能力场景下响应时间低于 2 秒；`POST /api/tasks/batch-distribute` 支持 `target_type='namespace'` 并返回每个 Pod 的分发结果；工具箱管理页面显示每个工具的分发状态徽章，批量分发浮层可选择 Namespace 或标签；Agent evidence 接口在 Plan 缺失时返回明确错误码或空数组，不再无条件返回 409。

## 结论

工具箱管理系统的三个核心问题源于设计规范未在代码中完整落地。建议优先收敛 `task_definitions` 数据模型，建立 `ToolDistributionGateway` 统一分发语义，再优化前端分页与状态可视化。按 P0/P1/P2 三阶段实施后，可实现“任务创建时选择工具 → 自动或手动分发 → 执行并追踪运行 → 产物与分发状态回显”的完整闭环，并支持 Namespace 级和标签级的批量分发，显著提升运维效率。

## 参考文献

1. [任务中心设计规范](file:///e:/tmp/k8s-arthas-tool/docs/specs/04-task-center.md)
2. [任务中心实施计划](file:///e:/tmp/k8s-arthas-tool/docs/plans/03-task-center-plan.md)
3. [工具箱实施计划](file:///e:/tmp/k8s-arthas-tool/docs/plans/04-toolbox-plan.md)
4. [任务中心 API 实现](file:///e:/tmp/k8s-arthas-tool/api/task_center.py)
5. [新建任务向导前端](file:///e:/tmp/k8s-arthas-tool/static/js/components/scheduler-wizard.js)
6. [工具箱前端](file:///e:/tmp/k8s-arthas-tool/static/js/components/toolbox.js)
7. [统一执行网关](file:///e:/tmp/k8s-arthas-tool/services/task_execution_gateway.py)
8. [Agent 会话接口](file:///e:/tmp/k8s-arthas-tool/api/agent.py)
