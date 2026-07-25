# 工具箱管理系统改进方案研究计划

## 研究目标
针对当前 k8s-arthas-tool 工具箱管理系统存在的三个核心问题，提供一套全面的改进方案：
1. 任务与工具逻辑串联：重构新建任务与分发工具之间的数据关联和状态传递机制
2. 分发机制扩展：从单 Pod 分发扩展到 Namespace 批量分发、多选/标签筛选跨 Pod 批量分发
3. UI/UX 优化：重新设计工具箱管理界面布局与操作流，改进交互细节

## 查询类型
这是一个**深度优先（Depth-first）**的代码库问题诊断与架构改进类查询。核心问题单一（工具箱任务闭环），但需要从技术实现、产品设计、交互体验三个视角进行系统分析，最终给出可落地的改进方案。

## 研究方法
由于该问题高度依赖代码库内部实现，研究将以代码分析为主，文档为辅：
- 使用代码探索子代理（code-explorer）对关键文件进行深度分析
- 结合现有设计文档（docs/specs/、docs/plans/）验证当前实现与设计的偏差
- 复现截图中的问题（工具选项加载超时、Agent evidence 409 冲突）
- 识别现有 API 与前端之间的契约断裂点

## 信息检索策略
本任务以代码库内部分析为主。受当前环境限制，`wechat-article-search` 技能不可用，且该问题为公司内部代码库问题，外部文章参考价值有限。研究将聚焦：
- `api/task_center.py` 中任务定义、工具选项、分发、预检相关实现
- `static/js/components/scheduler-wizard.js` 新建任务向导
- `static/js/components/toolbox.js` 工具箱管理前端
- `services/task_execution_gateway.py` 统一执行网关
- `services/agent_harness/capability_registry.py` 能力注册与选项聚合
- `api/toolbox.py` 与 `api/agent.py` 中的相关端点
- `models/db.py` 数据库 Schema（tool_packages、tool_package_artifacts、tool_package_distributions、task_definitions、task_logs 等）

## 子任务分解

### 子任务 1：任务与工具逻辑串联分析
- 分析 `scheduler-wizard.js` 中工具来源选择、参数收集、分发预检与任务提交的数据流
- 分析 `api/task_center.py` 中 `/tasks/tool-options`、`/tasks/definitions`、`/tasks/definitions/preflight` 的契约
- 检查 `task_definitions` 是否完整保存 `execution_source`、`tool_package_id`、`tool_artifact_id`、`source_snapshot_json`、`target_type`、`target_json`
- 检查 `TaskExecutionGateway` 是否能正确将工具包任务路由到执行器，并记录 `run_id`
- 输出：当前任务-工具闭环的数据流图、契约断裂点、需要新增/修改的字段和 API

### 子任务 2：分发机制扩展分析
- 分析 `api/task_center.py` 中 `/tool-packages/{id}/distribute`、`/distribute`、`/batch-distribute` 的实现
- 分析 `tool_package_distributions` 表结构及幂等/并发保护机制
- 检查当前分发是否支持：按 Namespace 全 Pod 分发、按标签选择器批量分发、多 Pod 多选分发
- 检查是否有 `ToolDistributionGateway` 或等价抽象层
- 输出：当前分发能力边界、扩展方案设计、涉及的数据表和 API 变更

### 子任务 3：UI/UX 问题诊断与改进
- 分析截图中的两个错误：工具选项加载超时 15s、`/api/agent/sessions/{id}/evidence` 409 CONFLICT
- 检查 `tool-options` 超时原因：是否因为 `_resolve_authoritative_task_source` 计算慢、数据库查询慢、缺少缓存
- 检查 `agent evidence` 409 原因：会话状态、计划事件、证据解析逻辑
- 检查 `toolbox.js` 中的搜索框自动填充 hardening、分发状态反馈、批量操作确认等交互细节
- 输出：UI/UX 问题清单、根因分析、改进建议

## 预期产出
- 一份综合改进方案报告（Markdown），包含：
  - 执行摘要
  - 三个核心问题的根因分析
  - 具体改进方案（数据模型、API、前端、状态流转）
  - 实施优先级与路线图
  - 风险与验收标准
- 方案文件：`research_report_toolbox_task_improvement.md`

## 研究计划文件
本计划保存为：`research_plan_toolbox_task_improvement.md`
