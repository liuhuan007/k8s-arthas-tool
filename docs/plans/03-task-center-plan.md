# 任务中心实施计划

> **For Claude:** REQUIRED SUB-SKILL: Use superpowers:executing-plans to implement this plan task-by-task.

**Goal:** 任务中心负责 run 生命周期、日志、调度、清理、产物索引，不直接执行 kubectl、不直接维护 port-forward、不直接执行 Arthas HTTP 细节。

**Architecture:** 任务中心作为执行记录和调度中心，与连接中心、诊断中心、工具箱明确边界。统一执行日志以 `task_logs` 作为权威表，支持即时诊断和定时任务。

**Tech Stack:** Python, Flask, SQLite, pytest

## Global Constraints

- 当前是新开发系统，实施目标是最终 Schema，不保留试验表数据。
- 不编写旧表数据迁移、兼容读取、兼容视图或双写逻辑；开发环境通过重建数据库完成切换。
- 执行来源只允许 `tool_package / script_template / diagnosis_capability / inline_script`。
- `task_definitions.target_type` 只表示 node/service/pod/connection；`task_logs.execution_mode` 只表示 manual/scheduled/immediate/agent。

---

## 1. 目标

任务中心负责 run 生命周期、日志、调度、清理、产物索引，不直接执行 kubectl、不直接维护 port-forward、不直接执行 Arthas HTTP 细节。

## 2. 架构决策

### 2.1 数据模型决策

| 主题 | 决策 |
|---|---|
| 统一执行日志 | `task_logs` 是唯一运行事实表 |
| `task_runs` 处理 | 最终 Schema 不创建、不读取、不保留兼容逻辑 |
| 执行来源 | 只允许 `tool_package / script_template / diagnosis_capability / inline_script` |
| 旧来源表 | 直接删除 `script_tools / quick_actions / tool_distributions` 的 Schema、路由、DAO 和前端调用 |
| 即时诊断 | 不创建 `task_definitions`，直接创建 `task_logs` |
| 定时/手动任务 | 可保留 `task_definitions` 作为定义层，但执行记录进入 `task_logs` |
| Arthas 命令历史 | 单条命令仍可写 `arthas_commands`，但必须能通过 `run_id`/`correlation_id` 关联到 `task_logs` |
| 历史可追溯 | 执行开始即固化连接快照、能力快照、参数快照、渲染命令和能力版本 |

### 2.2 执行边界决策

| 组件 | 应负责 | 不应负责 |
|---|---|---|
| 任务中心 | run 生命周期、日志、调度、清理、产物索引 | 直接执行 kubectl、直接维护 port-forward、直接执行 Arthas HTTP 细节 |
| 诊断中心 | 能力目录、参数表单、即时执行、场景编排、历史与报告 | 成为新的连接中心或万能工具市场 |
| 连接中心 | 连接状态、连接快照、健康探测、连接复用 | 长任务业务逻辑、诊断模板解析 |
| 执行器 | Pod / Arthas 原语执行、命令超时、连接保护 | UI 状态、能力管理、调度策略 |
| 前端 `DiagnosisContext` | 当前连接上下文、运行中任务索引、真实 `run_id` 轮询 | 生成替代后端的伪运行 ID、连接切换时默认取消所有后端任务 |

### 2.3 API 决策

| 场景 | 目标 API | 落库 |
|---|---|---|
| 能力目录 | `GET /api/tasks/capabilities` | `diagnosis_capabilities` |
| 能力详情 | `GET /api/tasks/capabilities/{id}` | `diagnosis_capabilities` + 扩展信息 |
| 能力管理 | `POST/PUT/DELETE /api/tasks/capabilities` | `diagnosis_capabilities`，软删除/禁用优先 |
| 即时诊断 | `POST /api/tasks/diagnosis/execute` | `task_logs(execution_mode='immediate')` |
| 状态查询 | `GET /api/tasks/diagnosis/executions/{run_id}/status` | `task_logs` |
| 取消执行 | `POST /api/tasks/diagnosis/runs/{run_id}/cancel` | `task_logs.status='cancelled'` + 执行器中断标记 |
| 诊断历史 | `GET /api/tasks/diagnosis/history` | `task_logs` |
| 任务执行历史 | `GET /api/tasks/runs` | 只读 `task_logs` |

## 3. 当前落地状态

### 3.1 已落地或基本具备

| 模块 | 状态 | 代码位置 |
|---|---|---|
| `task_logs` 初始化 | 当前仍混有 `task_runs` 重命名和逐列补齐逻辑，方案 C 要改为直接创建最终表 | `models/db.py` |
| `task_logs` 核心索引 | 已有 `execution_mode`、`execution_type`、`run_type`、`status` 等索引 | `models/db.py` |
| 诊断能力种子数据 | 已有 quick/tool/scenario/ai 能力初始化 | `backend/core/diagnosis_capabilities.py` |
| 能力查询 | 已有列表和详情接口 | `api/task_center.py` |
| 参数校验 | 已接入 `ParameterValidator` | `api/task_center.py` |
| 即时诊断执行 | 已有 `POST /api/tasks/diagnosis/execute` | `api/task_center.py` |
| 执行开始创建日志 | 已有 `_create_task_log_for_diagnosis()` | `api/task_center.py` |
| 快照字段写入 | 已写连接快照、能力快照、参数、渲染命令 | `api/task_center.py` |
| 状态查询 | 已有按 `run_id` 查询接口 | `api/task_center.py` |
| 诊断历史 | 已有按 `task_logs` 查询 | `api/task_center.py` |
| 定时任务基础 | 已有 `task_schedules` 和后台轮询 | `api/task_center.py` |
| 前端能力卡片 | 已有加载、过滤、执行能力逻辑 | `static/js/components/diagnosis.js` |
| 前端运行上下文 | 已有 `DiagnosisContext` 与真实 `run_id` 兼容逻辑 | `static/js/core/diagnosis-context.js` |
| 工具候选聚合 | 已有 `GET /api/tasks/tool-options`，聚合工具包、诊断能力和脚本模板 | `api/task_center.py` |
| 工具箱工具来源 | 已支持 `execution_source='tool_package'`，但当前仍写入旧名 `capability_snapshot_json`；方案 C 统一改为 `task_logs.source_snapshot_json` | `api/task_center.py`、`services/task_execution_gateway.py` |
| 工具包入口校验 | 已拒绝 `launch_command` 指向 `.tar.gz/.tgz/.zip`，压缩包只作为制品路径 | `api/task_center.py` |
| 工具包参数渲染 | 已支持 `${param}` / `${param:-default}`，保留 `${TASK_OUTPUT_DIR}` 运行时变量 | `api/task_center.py` |
| 分发预检 | 已有草稿预检和任务级预检，未分发/sha256 不一致时阻断执行 | `api/task_center.py` |
| 统一执行网关 | 已有 `TaskExecutionGateway`，执行前可先跑工具包预检 | `services/task_execution_gateway.py` |
| 运行产物闭环 | 已有 `artifacts` 索引、列表和下载接口，前端运行详情展示下载卡片 | `api/task_center.py`、`static/js/components/task-center.js` |
| Agent 执行桥接 | Agent 可把计划步骤转为任务中心草稿，预检后返回包含 `run_id/artifacts` 的 Evidence | `api/agent.py`、`services/agent_harness/task_center_bridge.py` |

### 3.2 仍需纠偏

| 问题 | 影响 | 优先级 |
|---|---|---|
| 旧计划状态与当前实现不同步 | 后续执行容易重复做已完成项，或误以为闭环已全部验收 | P0 |
| 工具包任务创建向导仍需继续产品化 | 用户能选择工具，但对入口、参数、分发状态、产物归属的理解仍依赖提示文案 | P0 |
| 服务目标解析当前不满足最终语义 | 当前实现按倒序可能选择最新实例，在没有 Ready Pod 时仍可能返回非 Ready Pod，并带猜测性 label 回退；F13 改为真实 Service selector + 最早 Ready Pod + 启动前 UID 复验 | P0 |
| 预检失败与执行失败口径需统一 | 预检失败不创建 run；执行开始后的失败必须写 `task_logs.failed`，文档和 UI 需保持同一口径 | P0 |
| 产物提升为案例/记忆仍需闭环验收 | 已有 `promote-case` 与 `CANDIDATES.md` 规划/代码线索，但需要端到端验证成功 run → 案例/候选记忆 | P0 |
| Agent 计划到任务中心执行仍需端到端场景 | API 和前端 Evidence 已具备基础，但要用真实 `tool_package` 验证 plan → preflight → run → artifacts | P0 |
| 能力 CRUD 与 handler 安全仍需确认 | 管理员维护能力生命周期、`handler_key` 白名单是否完全替代旧 `handler` 需要单独验收 | P1 |
| 场景方案失败策略不完整 | 只能近似 fail-fast，缺 `on_failure`/`required`/`timeout` 标准语义 | P1 |
| 诊断中心与任务中心入口仍需减法 | 诊断中心只做入口和解释，真实执行回到任务中心；避免两个中心都维护一套执行细节 | P1 |
| 多连接选择器能力过滤不足 | 用户可能选错连接层级或运行中切换上下文导致误解 | P1 |

## 4. P0 范围

P0 只做能形成稳定闭环的内容：

1. 统一 `task_logs` 执行语义
2. 修复诊断执行 API 的场景方案、状态、取消、连接校验问题
3. 补齐能力管理最小 CRUD
4. 将通用任务和调度执行统一接入 `task_logs`
5. 前端使用真实 `run_id` 完成执行、轮询、取消、历史展示

P0 明确不做：

- 完整 LLM RCA 报告
- 异常自动检测与告警中心
- 案例库与知识推荐
- 工具市场与拖拽编排
- WebSocket 实时输出
- 用户组级复杂能力权限
- 在线修复的全自动业务验证与自动回滚

## 4.1 任务中心 × 工具箱闭环补充范围（2026-07-11）

本补充计划承接“任务选择的工具可以使用工具箱的工具，形成闭环”的目标。当前代码已经存在：

- `api/task_center.py`：`/api/tasks/*`，包含 `task_definitions`、`task_schedules`、`task_logs`、`tool_packages`、`script_templates`、`diagnosis_capabilities`。
- `api/scheduler_routes.py`：`/api/scheduler/*` 已收敛为兼容外观，映射到 `task_definitions`、`task_schedules`、`task_logs`，不再维护新的 `scheduler_tasks`、`scheduler_runs`、`scheduler_schedules` 双轨。
- `static/js/components/task-center.js` 与 `static/js/components/scheduler-wizard.js`：当前任务中心前端主路径调用 `/api/tasks/*`，旧 `/api/scheduler/*` 仅保留兼容入口。
- `static/js/components/toolbox.js`：工具箱管理工具包、脚本工具、快捷动作、分发历史。
- `services/workflow_engine.py`：已有 `execute_skill(capability_id, params, connection_id, user_id)`，可作为诊断能力执行内核。

### 4.1.1 闭环目标

```text
工具箱登记工具/能力
  → 任务中心选择工具来源
  → 生成 task_definitions
  → 手动或调度触发
  → 生成 task_logs.id（对外 run_id）
  → 统一执行网关执行
  → 写 result_json / log_path / step_logs
  → 报告、案例、服务记忆引用 run_id
```

### 4.1.2 P0 必须收敛的差异

| 差异 | 当前状态 | P0 决策 |
|---|---|---|
| 前端任务中心 API | 调用 `/api/scheduler/*` | 逐步切到 `/api/tasks/*`；短期可做兼容 adapter |
| 任务定义表 | `task_definitions` 与 `scheduler_tasks` 并存 | 长期权威为 `task_definitions` |
| 运行记录表 | `task_logs` 与 `scheduler_runs` 并存 | 长期权威为 `task_logs` |
| 工具选择 | 向导只有 inline/upload/path | 升级为 `inline_script` / `script_template` / `tool_package` / `diagnosis_capability` |
| 工具执行 | 工具箱能分发，任务中心能跑脚本，但缺统一入口 | 新增代码层 `TaskExecutionGateway`，少建表 |
| 历史闭环 | 工具箱分发历史、任务执行历史、诊断历史分散 | 任务执行统一回到 `task_logs.id`，对外使用 `run_id` |

### 4.1.3 表设计原则

本阶段文档先固化最终 Schema；实施时直接修改初始化建表逻辑并重建开发数据库，不编写 `ALTER TABLE` 迁移或兼容读取。

| 最终字段 | 表 | 说明 | 约束 |
|---|---|---|---|
| `execution_source` | `task_definitions` | 工具来源类型 | 必填，只允许四类来源 |
| `capability_id/tool_package_id/template_id` | `task_definitions` | 注册来源主键 | 按来源三选一，inline_script 全为空 |
| `source_snapshot_json` | `task_definitions` | 定义创建时的来源快照 | 必填，执行时复制到运行快照 |
| `target_type` | `task_definitions` | 任务运行位置 | node / service / pod / connection；不再复用 execution_mode |
| `execution_source/source_id` | `task_logs` | 本次运行来源 | 注册来源必须有 source_id，inline_script 为空 |
| `execution_type` | `task_logs` | 实际执行器类型 | 只允许 tool_package / script / diagnosis |

字段清理原则延续既有决策：

- 最终 Schema 不创建 `task_runs` / `scheduler_runs`。
- 大文本输出进入 `log_path`，结构化摘要进入 `result_json`。
- 工具或能力变更后，历史依赖 `task_logs.source_snapshot_json` 回放。

### 4.1.4 `k8s_scan` 压缩包工具执行闭环

本节专门补齐 `launch_command`、参数、定时执行、产物归属和下载入口，避免把“工具包制品在哪里”和“工具怎么运行”混成一个字段。

#### 四个必须明确的问题

| 问题 | P0 决策 |
|---|---|
| `launch_command` 写成 `/tmp/diagnostic-tools/k8s_scan/k8s_scan-v2.0.3-linux.tar.gz` 怎么执行？ | 不执行，直接判定为错误配置。`.tar.gz/.tgz/.zip` 只能作为 `install_path/archive_path` 制品路径，任务中心必须先解压，再执行解压后的入口命令。 |
| 参数怎么设置？ | 参数由工具包 `source_manifest.parameters_schema` 定义，任务向导渲染表单，保存到 `task_definitions.params_json.tool_params`，每次执行固化到 `task_logs.params_json.tool_params`，并渲染到 `${param}` / `${param:-default}` 与 `TOOL_PARAM_*` 环境变量。 |
| 定时怎么设置和执行？ | P0 只支持 `task_schedules.schedule_type='interval'` + `interval_seconds`。每次触发都重新解析服务当前 Ready Pod、执行工具包预检、创建新的 `task_logs.id` 与新的 `TASK_OUTPUT_DIR`；Cron 只作为 P1 禁用态规划。 |
| 执行后文件归属和下载到哪里？ | 工具只写 Pod 内 `/tmp/task-center-runs/{run_id}`；后端执行结束后拉回 `data/task_runs/{run_id}/artifacts/`；索引写入 `task_logs.result_json.artifacts[]`；用户从“任务中心 → 运行详情 → 运行产物”下载。 |

#### 错误配置

下面这种配置不能执行，必须在创建任务、导入工具目录、更新工具包和运行阶段全部拒绝：

```json
{
  "install_path": "/tmp/diagnostic-tools/k8s_scan/k8s_scan-v2.0.3-linux.tar.gz",
  "launch_command": "/tmp/diagnostic-tools/k8s_scan/k8s_scan-v2.0.3-linux.tar.gz"
}
```

原因：`/tmp/diagnostic-tools/k8s_scan/k8s_scan-v2.0.3-linux.tar.gz` 是分发到 Pod 的压缩包制品，不是可执行入口。任务中心不能 `sh xxx.tar.gz`，也不能把 tar.gz 当二进制直接运行。

#### 正确配置

工具包元数据必须拆成四层：

```json
{
  "install_path": "/tmp/diagnostic-tools/k8s_scan/k8s_scan-v2.0.3-linux.tar.gz",
  "launch_command": "./k8s_scan --namespace ${namespace:-default} --output \"${TASK_OUTPUT_DIR}\"",
  "source_manifest": {
    "archive_path": "/tmp/diagnostic-tools/k8s_scan/k8s_scan-v2.0.3-linux.tar.gz",
    "extract_dir": "/tmp/diagnostic-tools/k8s_scan/current",
    "executable_path": "/tmp/diagnostic-tools/k8s_scan/current/k8s_scan",
    "output_dir": "${TASK_OUTPUT_DIR}",
    "parameters_schema": {
      "type": "object",
      "properties": {
        "namespace": {
          "type": "string",
          "title": "Namespace",
          "default": "default",
          "description": "巡检目标 Namespace；为空时使用 default 或任务目标上下文。"
        }
      }
    }
  }
}
```

字段语义：

- `install_path/archive_path`：只表示 Pod 内压缩包制品路径，用于分发校验和解压。
- `extract_dir`：每次执行前的稳定解压目录，P0 默认使用 `{install_dir}/current`。
- `executable_path`：解压后的主入口，用于 `chmod +x` 和兜底执行。
- `launch_command`：最终执行命令，必须是相对 `extract_dir` 的入口或解压后的绝对入口，不能指向 `.tar.gz/.tgz/.zip`。

#### 执行顺序

每次手动、定时或 Agent 触发 `tool_package + pod` 任务时按固定顺序执行：

1. 按 `target.service_name` 或 `target.pod_name` 解析当前可执行 Pod；服务名任务每次运行前重新解析 Ready Pod。
2. 调用任务级预检，检查工具包是否已分发到本次解析出的 Pod，且 sha256 与本地制品一致。
3. 预检失败时直接返回 `409` 或调度日志 warning，不创建 `task_logs` 失败 run。
4. 预检通过后创建 `task_logs.id`，固化 `target_json`、`params_json` 和 `source_snapshot_json`。
5. 在 Pod 内设置 `TASK_RUN_ID={run_id}` 和 `TASK_OUTPUT_DIR=/tmp/task-center-runs/{run_id}`。
6. 解压 `install_path/archive_path` 到 `extract_dir`，对 `executable_path` 做 `chmod +x`。
7. `cd extract_dir` 后执行渲染后的 `launch_command`。
8. 执行完成后扫描 `TASK_OUTPUT_DIR`，把文件拉回本地并写入 `task_logs.result_json.artifacts[]`。

推荐由后端渲染成一次性受控脚本，而不是把压缩包路径直接交给 shell：

```bash
set -euo pipefail
export TASK_RUN_ID="{run_id}"
export TASK_OUTPUT_DIR="/tmp/task-center-runs/{run_id}"
export TOOL_INSTALL_PATH="/tmp/diagnostic-tools/k8s_scan/k8s_scan-v2.0.3-linux.tar.gz"
export TOOL_EXTRACT_DIR="/tmp/diagnostic-tools/k8s_scan/current"
export TOOL_PARAM_NAMESPACE="${TOOL_PARAM_NAMESPACE:-default}"

mkdir -p "$TASK_OUTPUT_DIR" "$TOOL_EXTRACT_DIR"
tar -xzf "$TOOL_INSTALL_PATH" -C "$TOOL_EXTRACT_DIR"
chmod +x "$TOOL_EXTRACT_DIR/k8s_scan"
cd "$TOOL_EXTRACT_DIR"
./k8s_scan --namespace "${TOOL_PARAM_NAMESPACE}" --output "$TASK_OUTPUT_DIR"
```

说明：

- `TOOL_INSTALL_PATH` 指向压缩包，只能用于校验和解压。
- `launch_command` 只允许描述最后一行真正执行的入口命令。
- `TASK_OUTPUT_DIR` 是工具唯一需要关心的输出目录；下载归档由任务中心统一处理。

#### 参数设置

参数来源保持单向流动：

```text
tool_packages.source_manifest.parameters_schema
  → 任务向导参数表单
  → task_definitions.params_json.tool_params
  → task_logs.params_json.tool_params
  → launch_command 占位符 / TOOL_PARAM_* 环境变量
```

规则：

- `${namespace}` 使用用户提交值；`${namespace:-default}` 在用户未填时使用 `default`。
- `TASK_RUN_ID`、`TASK_OUTPUT_DIR`、`cluster_name`、`namespace`、`service_name`、`pod_name` 是系统上下文，不要求用户重复填。
- 后端渲染参数时必须 shell-safe quote，避免参数里包含空格、分号或特殊字符导致命令注入。
- 工具内部既可以读取命令行参数，也可以读取 `TOOL_PARAM_NAMESPACE` 等环境变量。

#### 定时执行

P0 定时只支持固定间隔，不伪装 Cron：

```json
{
  "schedule_type": "interval",
  "interval_seconds": 3600,
  "enabled": true
}
```

执行规则：

- 调度配置写入 `task_schedules`，每次触发都生成新的 `task_logs.id` 和新的 `TASK_OUTPUT_DIR`。
- 后台调度使用 `task_schedules.user_id` 或 `task_definitions.created_by` 作为任务所有者，不依赖浏览器会话 `current_user`。
- 调度触发前同样执行服务名解析和工具包预检；未分发、sha256 不一致或无权限时跳过执行并推进 `next_run_at`，不生成“任务其实没开始”的失败 run。
- Cron 表达式作为 P1 规划能力，P0 前端只能展示禁用态说明，不能保存为可运行配置。

#### 任务编辑与调度去重

工具箱任务进入编辑态时必须保持“更新原定义”，不能退化为重新创建任务：

- 编辑入口把原任务的 `execution_source/tool_package_id/capability_id/template_id/source_snapshot/tool_params/target` 带回向导。
- 保存已有任务使用 `PUT /api/tasks/definitions/{task_id}`，复用创建时同一套工具来源、参数和目标校验。
- 如果原任务已有调度，向导带回 `schedule_id` 和 `interval_seconds`；继续选择固定间隔时更新该 `task_schedules.id`，不再新增重复调度。
- 如果用户在编辑时改为“仅手动”，P0 先把原调度置为 `paused`，不删除历史调度记录。
- 按服务名绑定的任务允许保存 `target.service_name`；执行和预检阶段再解析当前 Ready Pod，避免编辑时强制绑定旧 Pod。

#### 产物归属与下载

工具只需要把报告、JSON、HTML、日志压缩包写入：

```text
/tmp/task-center-runs/{run_id}
```

任务中心执行完成后负责拉回：

```text
data/task_runs/{run_id}/artifacts/
```

归属规则：

- 权威归属是 `task_logs.id/run_id + task_logs.user_id`，不是 Pod 名称；Pod 重启不影响历史下载。
- 文件索引写入 `task_logs.result_json.artifacts[]`，每项包含 `id/name/relative_path/size/sha256/pod_path/local_path/download_url/content_type`。
- 页面入口：`任务中心 → 运行详情 → 运行产物`。
- API 入口：`GET /api/tasks/runs/{run_id}/artifacts` 查看清单，`GET /api/tasks/runs/{run_id}/artifacts/{output_id}/download` 下载。
- P0 不恢复 `task_artifacts` 空壳表；后续确有跨 run 检索需求时，再评估独立产物索引表。

#### P0 验收口径

- 工具包创建、目录导入、工具更新和任务创建阶段都必须拒绝 `launch_command` 指向压缩包的配置。
- 任务详情必须展示渲染后的真实命令，例如 `./k8s_scan --namespace prod --output "${TASK_OUTPUT_DIR}"`，而不是压缩包路径。
- 手动执行和调度执行必须共用同一套预检；未分发、sha256 不一致、服务无法解析 Pod 时不创建“已开始”的失败 run。
- 成功执行后，`task_logs.result_json` 必须包含 `pod_output_dir`、`local_output_dir` 和 `artifacts[]`，下载接口只按 `run_id + user_id/admin` 授权。

## 5. 实施计划

## Phase F：任务中心 × 工具箱闭环

### F1. 建立工具选择候选 API

**目标**：任务中心可在创建任务时获取统一的工具来源候选。

**文件：**

- 修改：`api/task_center.py`
- 测试：`tests/test_task_center_toolchain.py`

**接口：**

```text
GET /api/tasks/tool-options?source=all|tool_package|diagnosis_capability|script_template
```

**返回结构：**

```json
{
  "options": [
    {
      "source": "tool_package",
      "id": 1,
      "name": "k8s_scan-v2.0.3",
      "description": "K8s 巡检工具",
      "risk_level": "medium",
      "runtime": "binary",
      "parameters_schema": {
        "type": "object",
        "properties": {
          "namespace": {
            "type": "string",
            "title": "Namespace",
            "default": "default"
          }
        }
      },
      "install_path": "/tmp/diagnostic-tools/k8s_scan/k8s_scan-v2.0.3-linux.tar.gz",
      "archive_path": "/tmp/diagnostic-tools/k8s_scan/k8s_scan-v2.0.3-linux.tar.gz",
      "extract_dir": "/tmp/diagnostic-tools/k8s_scan/current",
      "executable_path": "/tmp/diagnostic-tools/k8s_scan/current/k8s_scan",
      "launch_command": "./k8s_scan --namespace ${namespace:-default} --output \"${TASK_OUTPUT_DIR}\"",
      "output_dir": "${TASK_OUTPUT_DIR}",
      "requires_distribution": true
    }
  ]
}
```

验收：

- [x] `GET /api/tasks/tool-options` 同时返回 active `tool_packages`、active `diagnosis_capabilities`、`script_templates`
- [x] 每个 option 都有 `source/id/name/risk_level/parameters_schema`
- [x] 工具包 option 暴露 `launch_command/install_path/requires_distribution`
- [x] 工具包 option 能通过来源快照表达 `archive_path/extract_dir/executable_path/output_dir`，避免把压缩包误当成可执行命令
- [x] 诊断能力 option 暴露 `capability_id/category/level`
- [x] 普通用户只能看到可执行或可引用的工具候选

### F2. 扩展任务定义创建契约

**目标**：`task_definitions` 能表达“这个任务来自工具箱哪个工具”。

**文件：**

- 修改：`api/task_center.py`
- 修改：`static/js/components/scheduler-wizard.js`
- 测试：新增或扩展 `tests/test_task_center_toolchain.py`

**输入契约：**

```json
{
  "name": "order-service CPU 巡检",
  "execution_source": "diagnosis_capability",
  "capability_id": 12,
  "tool_package_id": null,
  "template_id": null,
  "runtime": "shell",
  "target_type": "service",
  "target": {
    "cluster_name": "prod",
    "namespace": "order",
    "service_name": "order-service"
  },
  "params": {
    "top_n": 5
  },
  "timeout_seconds": 120
}
```

最终 Schema 策略：

- `task_definitions.execution_source` 为必填物理字段，不再放入 `params_json` 作为过渡语义。
- `tool_package_id / template_id / capability_id` 按来源三选一，`inline_script` 时三者必须为空。
- `source_snapshot_json` 为必填快照字段，任务创建时固化，运行时复制到 `task_logs.source_snapshot_json`。
- 通过 `CHECK` 或服务层校验保证来源和 ID 对应关系，不保留旧结构兼容读取。

验收：

- [x] 后端拒绝未知 `execution_source`
- [x] `diagnosis_capability` 必须校验 `capability_id` 存在且 active
- [x] `tool_package` 必须校验 `tool_package_id` 存在且 active
- [x] `script_template` 必须校验 `template_id` 存在
- [x] 任务详情能回显工具来源和工具名称

2026-07-12 补充进展：

- `tool_package` 来源创建任务时会把向导采集到的 `tool_params` 写入 `task_definitions.params_json.tool_params`。
- 工具包 `launch_command` 支持 `${param}` 和 `${param:-default}` 占位符，后端按向导参数进行 shell-safe 渲染，同时导出 `TOOL_PARAM_*` 环境变量供工具脚本读取。
- 实施方案 C 时直接新增 `task_definitions.execution_source/tool_package_id/capability_id/source_snapshot_json/target_type` 物理字段；`template_id` 继续关联 `script_templates.id`。
- 工具包作为任务来源时必须具备 `launch_command` 或 `install_path`；普通用户还必须具备已上传、已下载或已验证存在的本地制品，避免在任务向导中选择到只能登记、不能执行/分发的说明型工具。管理员可在工具维护阶段看到元数据型 active 工具，但创建任务仍拒绝没有执行入口的工具包。
- 任务列表卡片新增“任务来源 / 工具或能力 / 来源 ID / 命令或安装路径”回显，用户不用进入运行记录也能确认任务绑定了哪个工具箱工具、诊断能力或脚本模板。

### F2.1 自然语言生成任务脚本

**目标**：任务中心创建脚本任务时，可以由用户输入自然语言，让大模型生成脚本草案，再由用户审核后进入任务定义。

边界：

- 复用现有 `/api/ai/chat`，不新增模型配置表、不新增任务脚本生成表。
- 大模型只生成 `inline_script` 草案，默认要求只读采集证据，禁止 kill、删除文件、修改 JVM 参数等破坏性动作。
- 生成后必须回填到“在线编写”脚本编辑器，由用户人工审核后才能创建任务。
- 生成脚本创建后仍走 `task_definitions -> task_logs`，执行结果同样可以沉淀为案例或记忆候选。

验收：

- [x] 任务创建向导 Step 2 提供“自然语言描述 -> AI 生成脚本”入口
- [x] AI 请求显式使用 `stream=false`，返回代码后写入 `script_body`
- [x] 切回在线脚本时清理旧工具来源 ID，避免工具证据串错
- [x] 生成脚本执行前增加更细的风险提示和只读策略校验

2026-07-12 补充进展：

- 在线脚本编辑器增加“只读策略”提示，AI 生成脚本或手工修改脚本时即时展示 `通过 / 需确认 / 阻断`。
- 提交任务定义前会扫描删除文件、终止进程、K8s 变更、JVM 参数修改、Arthas 热更新等高风险规则；命中后阻断创建任务。
- `chmod/chown`、系统包安装、远程脚本执行、输出重定向、长期循环等中风险规则会触发二次确认。
- 只读策略评估结果写入 `task_definitions.params_json.readonly_policy`，后续 run、报告或审计可以回溯当时的风险判断。

### F3. 新增统一执行网关

**目标**：任务中心不复制工具箱执行逻辑，通过统一网关分发到正确执行器。

**文件：**

- 创建：`services/task_execution_gateway.py`
- 修改：`api/task_center.py`
- 测试：新增 `tests/test_task_execution_gateway.py`

**代码边界：**

```python
class TaskExecutionGateway:
    def execute_definition(self, task: dict, user_id: int, execution_mode: str = "manual") -> dict:
        """生成 task_logs 并按 execution_source 分发执行。"""

    def execute_diagnosis_capability(self, run_id: str, task: dict, user_id: int) -> dict:
        """调用 WorkflowEngine 或现有诊断执行器。"""

    def execute_tool_package(self, run_id: str, task: dict, user_id: int) -> dict:
        """校验工具分发状态，渲染 launch_command，执行并写 result_json/log_path。"""

    def execute_script(self, run_id: str, task: dict, user_id: int) -> dict:
        """执行 inline_script 或 script_template。"""
```

执行策略：

- `diagnosis_capability` → 优先复用 `WorkflowEngine.execute_skill()` 或 `api/task_center.py` 已有 `_run_diagnosis_execution()`。
- `tool_package` → 读取任务固定的 `tool_package_artifacts` 行，校验 artifact 平台、sha256 和目标 Pod 分发状态后执行。
- `script_template` / `inline_script` → 复用当前脚本执行逻辑。

验收：

- [x] 所有任务定义执行入口在预检通过后生成同一个 `task_logs.id/run_id`
- [x] 执行前写入 `target_json/params_json/source_snapshot_json`
- [x] 成功写 `status='success'`、`result_json`、`duration_ms`
- [x] 失败写 `status='failed'`、`error_message`
- [x] 用户取消后最终状态不会被 success 覆盖

2026-07-12 进展：

- 新增 `services/task_execution_gateway.py`，已初步固化 `execution_source -> execution_type` 的代码边界；现有 `run_type` 临时写入由 F11 删除。
- `tool_package` 任务执行记录写入 `task_logs.execution_type='tool_package'`，同时把来源快照写入 `source_snapshot_json`，避免工具版本变更后历史不可回放。
- `GET /api/tasks/runs` 从只查 `execution_type='script'` 调整为查询 `task_id IS NOT NULL` 的任务运行记录，因此工具包、脚本模板、内联脚本、诊断能力引用任务都能回到任务中心执行记录列表。
- 前端运行记录表和运行详情增加“来源/工具”展示，用于确认任务选择的工具箱工具已经进入闭环。
- 当前工具包 Pod 任务按 package 查询分发；方案 C 最终改为按不可变 `artifact_id + cluster + namespace + pod + container + install_path` 校验并对比 `sha256`，避免误用同版本其他架构制品。
- 2026-07-14 修正：工具包分发预检必须发生在创建 `task_logs` 前；未分发、`sha256` 不一致或 Pod 解析失败时，手动执行返回 `409`，定时执行写调度 warning 并推进 `next_run_at`，不创建“实际未开始”的失败 run。只有预检通过、`task_logs` 已创建后的解压/执行/产物拉取异常，才写入失败 run。
- 任务预检状态能识别 `工具包尚未分发到目标 Pod` / `sha256 不一致`，展示“去工具箱分发”引导，并把工具包、安装路径和目标 Pod 预填到工具箱分发弹窗。
- 当前 P0 网关仍复用现有脚本执行器执行工具包生成脚本；真正的“自动补分发 / 诊断能力直连 WorkflowEngine”留到下一步网关增强。

### F3.1 工具包归档执行、参数、调度与产物闭环

**目标**：把“分发的是压缩包、执行的是解压后的入口、输出归属于 run”这条链路固定下来，避免 `launch_command` 指向 `.tar.gz` 这类不可执行制品。

路径语义：

| 字段 / 变量 | 示例 | 语义 |
|---|---|---|
| `install_path` / `archive_path` | `/tmp/diagnostic-tools/k8s_scan/k8s_scan-v2.0.3-linux.tar.gz` | 工具箱分发到 Pod 的原始制品，通常是压缩包，不直接执行 |
| `extract_dir` | `/tmp/diagnostic-tools/k8s_scan/current` | 任务执行前解压目录，可被同一工具后续 run 复用或覆盖 |
| `executable_path` | `/tmp/diagnostic-tools/k8s_scan/current/k8s_scan` | 解压后的可执行入口，用于 `chmod +x` 和安全提示 |
| `launch_command` | `./k8s_scan --namespace ${namespace:-default} --output "${TASK_OUTPUT_DIR}"` | 真正执行的命令，只能指向解压后的入口或相对入口，不能指向压缩包 |
| `TASK_RUN_ID` | `task_logs.id` | 每次手动/定时触发生成的真实 run id |
| `TASK_OUTPUT_DIR` | `/tmp/task-center-runs/{run_id}` | Pod 内本次运行输出目录，由任务中心注入 |
| 本地归档目录 | `data/task_runs/{run_id}/artifacts/` | 后端拉回后的权威下载目录，绑定 `task_logs.id/user_id` |

配置纠偏：

```json
{
  "launch_command": "/tmp/diagnostic-tools/k8s_scan/k8s_scan-v2.0.3-linux.tar.gz"
}
```

上述配置必须视为无效，因为它把“工具包制品路径”误写成“运行入口”。正确任务来源快照必须拆成：

```json
{
  "install_path": "/tmp/diagnostic-tools/k8s_scan/k8s_scan-v2.0.3-linux.tar.gz",
  "archive_path": "/tmp/diagnostic-tools/k8s_scan/k8s_scan-v2.0.3-linux.tar.gz",
  "extract_dir": "/tmp/diagnostic-tools/k8s_scan/current",
  "executable_path": "/tmp/diagnostic-tools/k8s_scan/current/k8s_scan",
  "launch_command": "./k8s_scan --namespace ${namespace:-default} --output \"${TASK_OUTPUT_DIR}\"",
  "output_dir": "${TASK_OUTPUT_DIR}"
}
```

产品行为：

- 工具箱允许保存 `install_path` 为 `.tar.gz/.tgz/.zip`，但任务中心选择来源时必须校验 `launch_command` 不能指向压缩包。
- 如果 `install_path` 是压缩包且没有 `launch_command`，则必须存在 `source_manifest.executable_path`，否则禁止作为任务来源。
- 命令预览应展示“解压目录 + 实际入口 + 输出目录”，而不是只展示压缩包路径。
- 错误提示应直接说明：“压缩包不能直接执行，请配置解压后的入口命令或 executable_path”。

任务定义保存契约：

```json
{
  "execution_source": "tool_package",
  "tool_package_id": 12,
  "target_type": "service",
  "target": {
    "cluster_name": "prod",
    "namespace": "default",
    "service_name": "order-service",
    "container": "app"
  },
  "params": {
    "tool_params": {
      "namespace": "default"
    },
    "timeout_seconds": 300
  }
}
```

调度保存契约：

```json
{
  "schedule_type": "interval",
  "interval_seconds": 3600,
  "enabled": true
}
```

界面必须清楚分成四块：工具来源选择展示 `install_path/archive_path`；参数配置来自 `parameters_schema`；调度配置只允许手动或固定间隔；运行详情展示 `data/task_runs/{run_id}/artifacts/` 的下载清单。

执行顺序：

1. 解析目标：如果任务保存的是 `service_name`，先解析当前 Ready Pod，并把解析结果作为本次执行快照。
2. 预检分发：按目标 Pod 校验 `tool_package_distributions`，必须匹配 `artifact_id + cluster + namespace + pod + container + install_path + sha256`。
3. 预检通过后创建 `task_logs`，得到真实 `run_id`，写入 `execution_mode='manual'` 或 `execution_mode='scheduled'`。
4. 在 Pod 内导出 `TASK_RUN_ID`、`TASK_OUTPUT_DIR`、`TOOL_PARAM_*`，创建本次输出目录。
5. 若 `install_path` 是 `.tar.gz/.tgz/.zip`，先解压到 `extract_dir`，再 `cd extract_dir`；`launch_command` 指向压缩包时直接拒绝。
6. 渲染 `${param}` 与 `${param:-default}`，执行 `launch_command`；工具自身必须把报告、JSON、HTML、压缩包等结果写入 `TASK_OUTPUT_DIR`。
7. 执行完成后，网关汇总 stdout/stderr、退出码、输出目录清单，写入 `task_logs.result_json`；大文本日志写 `log_path`。
8. 后端把 `TASK_OUTPUT_DIR` 拉回 `data/task_runs/{run_id}/artifacts/`，生成 `result_json.artifacts[]` 下载索引；Pod 内目录只作为临时来源。

参数设置：

- 工具参数来自 option 的 `parameters_schema`，前端按 Schema 渲染，提交后写入 `task_definitions.params_json.tool_params`。
- 后端渲染 `launch_command` 时只替换 `${param}` / `${param:-default}`；未声明的系统变量如 `${TASK_OUTPUT_DIR}` 保留给 shell 运行期展开。
- 每个参数同时导出为 `TOOL_PARAM_<NAME>`，复杂工具可以不依赖命令行参数，直接读取环境变量。
- 目标上下文参数（`cluster_name/namespace/service_name/pod_name/container/run_id`）由任务中心生成，不要求用户在普通参数区重复填写。

定时执行：

- `task_schedules` 只保存“任务定义 + 调度规则”；P0 已落地固定间隔 `interval_seconds`，Cron 只作为 P1 规划能力，不在 P0 伪装成可执行 Cron。
- 每次触发都按 `task_schedules.user_id` / `task_definitions.created_by` 解析任务所有者身份，不依赖浏览器会话 `current_user`。
- 每次触发先做目标解析和分发预检；预检通过后才新建一条 `task_logs(execution_mode='scheduled')` 和独立 `TASK_OUTPUT_DIR`。
- 服务名优先的任务在每次触发时重新解析当前可用 Pod；Pod 重启后不复用旧 Pod 名称。
- 如果新 Pod 尚未分发工具包，P0 阻断本次执行并记录调度 warning，不创建失败 run；P1 按 F10 的 `manual / auto_on_missing / auto_repair` 策略接入受控自动补分发。
- 定时任务不依赖用户本地 port-forward，只允许 Pod/Node 可稳定执行的脚本、工具包或健康检查能力。

产物归属与下载：

- 权威归属是 `task_logs.id/run_id + user_id`，不是 Pod、不是工具包、也不是调度记录。
- Pod 内路径：`/tmp/task-center-runs/{run_id}`，用于工具运行时落盘和后端拉取。
- 本地路径：`data/task_runs/{run_id}/artifacts/`，用于页面下载、案例证据和后续服务记忆候选。
- `task_logs.result_json.artifacts[]` 应包含 `name/size/sha256/pod_path/local_path/download_url/content_type`；不恢复 `task_artifacts` 空壳表。
- 下载 API 规划为 `GET /api/tasks/runs/{run_id}/artifacts` 与 `GET /api/tasks/runs/{run_id}/artifacts/{output_id}/download`。

验收：

- [x] 工具包脚本执行器拒绝 `launch_command` 直接指向 `.tar.gz/.tgz/.zip`。
- [x] 工具包作为任务来源前拒绝 `launch_command` 直接指向 `.tar.gz/.tgz/.zip`。
- [x] 压缩包工具没有 `launch_command` 时，必须配置 `source_manifest.executable_path` 才能作为任务来源。
- [x] Pod 执行脚本注入 `TASK_RUN_ID` 和 `TASK_OUTPUT_DIR`。
- [x] 压缩包制品执行前自动解压到 `extract_dir`，再执行解压后的入口命令。
- [x] `k8s_scan` 内置目录默认命令输出到 `${TASK_OUTPUT_DIR}`，参数由 `parameters_schema` 暴露给任务向导。
- [x] 执行完成后把 `TASK_OUTPUT_DIR` 拉回 `data/task_runs/{run_id}/artifacts/`。
- [x] 后端提供产物清单与下载接口，下载权限按 `task_logs.user_id` / admin 校验。
- [x] 运行详情展示产物清单和下载入口。
- [x] 后台调度按任务所有者 `user_id` 执行，并重新做集群、Namespace、Node 权限校验。
- [x] 服务名任务在预检和执行前重新解析当前 Ready Pod，并把本次解析出的 `pod_name` 固化到 `task_logs.target_json`。
- [x] 任务向导支持“按服务名”目标配置，并提供草稿预检接口，创建前也能检查当前解析 Pod 的工具分发状态。
- [x] 任务列表、新 `/api/tasks/definitions/{id}/run` 和旧 `/api/scheduler/tasks/{id}/run` 都对 `tool_package + pod` 任务先执行任务级预检，未 ready 时不创建失败 run，直接引导去工具箱分发。
- [x] 任务卡片保留最近一次预检结果，可见展示 `ready/missing/sha256_mismatch/failed` 状态，并在未就绪时直接跳转工具箱分发。

2026-07-13 补充进展：

- Node 任务统一把 `TASK_OUTPUT_DIR` 指向 `data/task_runs/{run_id}/artifacts/`，执行完成后索引本地文件。
- Pod 任务统一把 `TASK_OUTPUT_DIR` 指向 `/tmp/task-center-runs/{run_id}`，执行完成后通过 `find + kubectl cp` 拉回本地归档目录。
- `task_logs.result_json.artifacts[]` 写入 `id/name/relative_path/size/sha256/pod_path/local_path/download_url/content_type`，不新增 `task_artifacts` 表。
- 新增 `GET /api/tasks/runs/{run_id}/artifacts` 和 `GET /api/tasks/runs/{run_id}/artifacts/{output_id}/download`，下载接口会校验本地文件必须位于当前 run 的 `artifacts/` 目录内。
- 运行详情新增“运行产物”卡片，进入详情时刷新 `/tasks/runs/{run_id}/artifacts`，展示文件名、大小、MIME、Pod 来源、sha256 摘要和下载按钮。
- 任务卡片新增预检状态条；用户点击“预检”或“立即执行”触发预检后，结果会留在卡片上，避免只靠 toast/confirm 传递关键状态。
- Pod 任务支持 `service_name` 目标：执行前通过 Service selector 或常见应用标签解析当前 Ready Pod，避免定时任务因 Pod 重启绑定旧 Pod。
- 新建任务向导从手写目标 JSON 升级为“按服务名 / 指定 Pod”结构化表单；服务名模式调用 `POST /api/tasks/definitions/preflight` 做不落库草稿预检。

### F4. 删除旧调度表双轨

**目标**：最终 Schema 不创建、不读取 `scheduler_tasks/scheduler_runs`，前端只使用任务中心 API。

**文件：**

- 修改：`api/scheduler_routes.py`
- 修改：`static/js/components/task-center.js`
- 修改：`static/js/components/scheduler-wizard.js`
- 测试：新增 `tests/test_scheduler_api_compat.py`

P0 路线：

1. `static/js/components/task-center.js` 改为优先请求 `/api/tasks/definitions`、`/api/tasks/runs`、`/api/tasks/schedules`。
2. `static/js/components/scheduler-wizard.js` 创建任务改为 `POST /api/tasks/definitions`。
3. `/api/scheduler/*` 如暂时保留，只能作为无状态路由别名读取新表，不得包含旧表判断、迁移提示或双写。
4. 新增执行不再写 `scheduler_runs`。

验收：

- [x] 新建任务从前端写入 `task_definitions`
- [x] 手动执行从前端生成 `task_logs`
- [x] 执行记录列表从 `task_logs` 获取
- [x] `/api/scheduler/runs` 不再产生新的权威运行记录
- [x] 前端和后台调度不读取 `scheduler_tasks/scheduler_runs`

2026-07-14 补充进展：

- 任务中心前端主路径已调用 `/api/tasks/definitions`、`/api/tasks/runs`、`/api/tasks/schedules`，不再把 `/api/scheduler/*` 作为新增任务权威入口。
- 创建向导提交 `POST /api/tasks/definitions`；如配置 interval 调度，再提交 `POST /api/tasks/schedules` 绑定 `task_definitions.id`。
- 后台 `_run_due_schedules_once()` 到期触发时调用 `_execute_task_definition(..., execution_mode='scheduled')`，因此工具箱工具、脚本模板、诊断能力引用任务都会进入 `task_logs`。
- 调度预检失败不会创建 run；预检通过且 `task_logs` 已创建后的解压、命令执行或产物拉取异常，才创建/更新 `execution_mode='scheduled'` 的失败 run，避免“没真正开始”的假失败记录。

2026-07-14 路由别名收敛：

- `api/scheduler_routes.py` 已改为 `/api/scheduler/*` 路由别名，不再导入 `backend.scheduler.*`，`init_scheduler()` 不再启动旧 `SchedulerManager`。
- `GET /api/scheduler/tasks`、`GET /api/scheduler/runs`、`GET /api/scheduler/schedules` 分别映射读取 `task_definitions`、`task_logs`、`task_schedules`。
- `POST /api/scheduler/tasks` 作为路由别名创建任务，但只落库到 `task_definitions`。
- `POST /api/scheduler/tasks/{id}/run` 作为路由别名触发运行，调用 `_execute_task_definition(..., execution_mode='manual')`，只生成 `task_logs`。
- `PUT/POST /api/scheduler/tasks/{id}/schedule` 只写入 `task_schedules`；非数字 ID 直接按非法请求处理，不探测旧表。
- 方案 C 不提供 `scheduler_tasks -> task_definitions` 数据迁移脚本；完成调用方切换后删除 `/api/scheduler/*` 路由别名。

### F5. 前端向导升级为“工具来源”向导

**目标**：用户创建任务时能从工具箱选择工具。

**文件：**

- 修改：`static/js/components/scheduler-wizard.js`
- 修改：`static/js/components/task-center.js`
- 修改：`static/css/components/scheduler.css`
- 测试：扩展前端静态测试或新增 `tests/test_task_center_frontend.py`

向导步骤：

1. 来源：工具箱工具 / 诊断能力 / 脚本模板 / 内联脚本
2. 目标：服务名优先，可下钻 Pod / Namespace / Node
3. 参数：按 option 的 `parameters_schema` 渲染
4. 风险：展示风险等级、分发状态、命令预览
5. 调度：仅手动 / 固定间隔；Cron 作为 P1 能力展示但 P0 不落库、不伪执行

验收：

- [x] “工具箱工具”来源能显示 `tool_packages`
- [x] “诊断能力”来源能显示 `diagnosis_capabilities`
- [x] 选择来源后自动带出 runtime、参数 Schema、命令预览
- [x] 高风险工具显示二次确认提示
- [x] 工具包未分发/sha256 不一致时，用户能从任务详情跳转到工具箱分发弹窗
- [x] 用户能从任务详情跳转到工具箱工具详情或能力详情

2026-07-12 补充进展：

- 运行详情新增“来源闭环”卡片：`tool_package` 可跳转工具箱并打开工具使用方法，`diagnosis_capability` 可打开只读能力详情。
- `script_template` 来源展示创建任务时固化的来源快照；方案 C 将来源字段直接纳入最终 Schema。
- 任务创建向导已从 `/api/tasks/tool-options` 加载 `tool_package`、`diagnosis_capability`、`script_template`，选择后展示 runtime、参数 Schema、命令预览和风险等级。
- `high/critical` 风险来源在详情区显示二次确认提示，并在创建任务前弹出确认框。
- 本次只补齐查看与追溯闭环，不做自动分发、不直连 WorkflowEngine。

2026-07-14 补充进展：

- 任务创建向导在选择工具箱工具时新增“执行闭环”卡片，展示 `Pod 制品包/安装路径`、`解压目录`、`执行入口`、`运行输出`、`本地归档`。
- 压缩包工具的命令预览优先展示 `executable_path`，避免用户误以为 `.tar.gz/.tgz/.zip` 会被直接执行。
- 向导明确说明参数来自下方 Schema 表单，执行时同时渲染 `${param}` 并导出 `TOOL_PARAM_*`。
- 向导明确运行产物下载位置：Pod 内写入 `${TASK_OUTPUT_DIR}`，运行详情“运行产物”从 `data/task_runs/{run_id}/artifacts/` 下载。
- 新增任务创建前分发预检：`GET /api/tasks/tool-packages/{package_id}/artifacts/{artifact_id}/distribution-status` 按目标 Pod、安装路径和 sha256 检查固定制品是否已分发。
- 向导在工具箱工具来源下展示“分发预检”卡片，用户可在创建前看到 `ready / missing / sha256_mismatch`，减少创建后才失败的情况。
- 向导将 Cron 标记为 P1 禁用态，P0 只会在选择固定间隔时创建 `task_schedules(schedule_type='interval')`，避免把 Cron 误落成 86400 秒间隔任务。
- 任务卡片补充“执行前置：运行前检查 Pod 分发状态”，并对 `tool_package + pod` 任务显示独立“预检”按钮；点击“立即执行”时也复用任务级预检接口。若未就绪，则阻断 `/run` 请求并打开工具箱分发入口；后端 run 路由也做同一拦截，防止 API 直接绕过。

### F6. 结果闭环到报告、案例和服务记忆

**目标**：任务执行不是终点，成功 run 能继续沉淀为诊断知识。

**文件：**

- 修改：`api/task_center.py`
- 修改：`api/knowledge.py` 或现有案例相关 API
- 修改：`services/agent_harness/*`（仅引用 run 证据，不新增表）
- 测试：新增 `tests/test_task_center_evidence_loop.py`

P0 输出：

- `POST /api/tasks/runs/{run_id}/promote-case`
- 输入：案例标题、结论、标签、是否写入服务记忆候选
- 输出：`diagnosis_case_id` 或 memory 文件路径

约束：

- P0 优先使用 `data/memory/` 文件，不新建 `service_memory_items` 表。
- 案例必须引用 `evidence_run_ids_json`，不能只保存一段孤立文本。
- 如果现有 `diagnosis_cases` 字段不足，先写文档和 API 契约，不直接改 SQL。

验收：

- [x] 成功 run 详情页出现“沉淀为案例/记忆”入口
- [x] 案例记录能追溯 `run_id`
- [ ] Agent 对话可引用历史 run 作为证据
- [x] 不创建新的记忆表

当前落地说明：

- `POST /api/tasks/runs/{run_id}/promote-case` 只接受成功 run。
- P0 不扩展 `diagnosis_cases` 表，证据索引暂写入 `diagnosis_cases.symptoms` JSON，并同步写入 `case_matches.execution_id` 追溯 `run_id`。
- 如用户勾选服务记忆候选，则追加到 `data/memory/services/{cluster}/{namespace}/{service}/CANDIDATES.md`，不创建 `service_memory_items`。
- 前端运行详情页只在成功 run 显示“沉淀为案例/记忆”入口。

### F7. 诊断中心菜单边界与任务中心闭环关系

**目标**：解决“诊断中心到底加了几个菜单、每个菜单做什么、和原诊断有什么差异”的认知问题，避免继续把 UI 做成多套诊断入口。

P0 诊断中心只保留 4 个用户可理解入口：

| 菜单 | 面向用户的含义 | 复用现有功能 | 与任务中心闭环的关系 |
|---|---|---|---|
| `快捷诊断` | 立即执行单项 JVM / Pod 诊断能力 | 复用旧诊断中的 JVM 概览、线程分析、方法追踪、Pod 系统概览等能力 | 即时 run 写入 `task_logs`，成功后可沉淀案例 |
| `场景方案` | 多步骤 Playbook，例如 CPU 飙高、慢接口、线程阻塞 | 复用现有 `diagnosis_capabilities.category=scenario`、步骤执行、进度轮询 | 场景执行结果统一回到 run 详情和证据链 |
| `诊断角色 Agent 预览` | 上层诊断角色调度视图，展示服务识别、假设、计划、证据、报告、候选记忆 | 复用 Skill / MCP / Arthas / 工具箱的能力目录，不直接替代快捷诊断 | 后续 Agent 只能通过 TaskExecutionGateway / Tool Gateway 产生可追溯 run |
| `诊断历史` | 查看运行记录、报告、错误、证据来源 | 复用 `task_logs`、诊断运行详情、取消语义 | 任务中心和诊断中心共享 run 语义 |

边界说明：

- 旧诊断入口仍是“连接内快捷操作”，服务于快速人工排查；诊断中心是“能力目录 + 执行记录 + 证据沉淀”的产品化入口。
- `诊断角色 Agent 预览` 目前只表达信息架构，不应让用户误解为已经能自动执行所有 Arthas / MCP / 工具箱动作。
- 任务中心不再只是脚本调度器，而是统一的运行闭环：工具箱工具、诊断能力、脚本模板和 AI 生成脚本都必须进入 `task_definitions -> task_logs -> run detail -> case/memory candidate`。
- 工具箱仍负责工具包维护、上传、校验和分发；任务中心负责“选择工具作为任务来源”和“运行后形成证据闭环”，不复制工具箱管理能力。
- AI 助手后续应收敛为“JVM 诊断 Agent”，不再要求用户先手动选择 Arthas / K8s / Skill 分组；工具选择由 Agent 内部根据服务、症状、风险和能力就绪状态路由。

验收：

- [x] 诊断中心菜单明确为 `快捷诊断 / 场景方案 / 诊断角色 Agent 预览 / 诊断历史`。
- [x] 计划文档明确旧诊断、诊断中心、任务中心、工具箱的边界。
- [x] UI 顶部增加说明卡：`诊断角色 Agent 预览不替代快捷诊断，后续通过受控网关复用现有能力`。
- [x] 运行详情展示来源时区分 `tool_package / diagnosis_capability / script_template / inline_script`。
- [ ] Agent 真正执行工具前必须创建计划并经过风险门禁，不允许直接自由执行命令。

### F8. AI 对话分类与任务中心执行闭环

**目标**：吸收 Databuff 这类运维 Agent 产品的经验，让“智能运维 / 日志分析 / JVM 诊断”等 AI 对话入口可以真正干活，但真实执行必须落到任务中心，不新增一条不可审计的聊天执行链。

产品口径：

- `智能诊断`、`日志分析`、`CPU/线程`、`内存/GC`、`慢调用`、`巡检` 只作为意图快捷入口或提示词模板。
- 用户日常仍面对一个 `JVM 诊断 Agent`，不要求先手动选择 Arthas / K8s / MCP / 工具箱分组。
- Agent 内部可以采用分层诊断角色模型进行委派，但诊断角色只能选择已注册的 `tool_package`、`diagnosis_capability`、`script_template` 或受控 MCP Tool。
- P0 不引入自由 Bash 运维诊断角色；本平台定位是 Arthas/JVM/Kubernetes 在线诊断平台，所有动作必须有目标服务、风险等级、参数 Schema 和运行记录。

后端闭环：

```
用户自然语言
  → ProblemAnalyzer / IntentRouter
  → Agent 生成 DiagnosisPlan
  → SafetyGate 校验权限、风险、参数、目标
  → 选择或生成 task_definition / one-shot run draft
  → TaskExecutionGateway 创建 task_logs.id（对外 run_id）
  → 工具箱工具或诊断能力执行
  → EvidenceRecorder 引用 run_id、artifact、log_path
  → Report / MemoryCandidate
```

实施约束：

- Agent 不能直接调用 `_exec_arthas()`、`kubectl`、任意 shell 或未注册 MCP Tool。
- Agent 若选择工具箱工具，必须走 `GET /api/tasks/tool-options` 读取候选能力，而不是自行拼命令。
- Agent 若生成临时脚本，默认进入 `inline_script` 草案，先做风险扫描；中高风险必须人工确认。
- Agent 触发工具运行时必须创建 `task_logs`，并在 SSE 中输出 `analysis / plan / tool_start / evidence / report / memory_candidate`。
- Agent 事件中的 evidence 必须包含 `run_id` 或运行产物 `output_id`，不能只是一段模型总结。

实施补齐项：

1. **计划步骤标准化**：`DiagnosisPlan.steps[]` 必须包含 `plan_step_id`、`execution_source`、`source_id`、`source_snapshot`、`target`、`params`、`risk_level`、`timeout_seconds` 和 `evidence_expectation`。
2. **工具候选来源唯一化**：Agent 选择工具箱工具、诊断能力或脚本模板时，只能使用 `/api/tasks/tool-options` 返回的 option；禁止从模型输出中直接拼 `launch_command`、Pod 路径或 shell。
3. **草稿预检前移**：Agent 在生成可执行动作前先调用任务中心草稿预检；`missing_distribution`、`sha256_mismatch`、`target_unresolved` 都转成 `need_action`，不创建 run。
4. **工具箱回跳闭环**：`need_action` 事件必须携带 `package_id`、`cluster_name`、`namespace`、`pod_name`、`container`、`install_path` 和 `retry_execute_token`，前端完成分发后可回到同一计划步骤重试预检。
5. **Evidence 结构统一**：执行成功事件必须包含 `run_id`、`task_id`、`execution_source`、`source_id`、`artifacts[]`、`log_path`、`summary` 和 `hypothesis_id/action_id` 关联，报告生成器只引用 Evidence，不引用模型临时文本。
6. **一键转任务**：Agent 推荐的可复用巡检动作可以保存为 `task_definitions` 并配置 `task_schedules`；一次性诊断动作只创建 one-shot run draft，不污染任务列表。

验收：

- [x] Agent 计划动作能列出将要使用的 `execution_source`、`source_id`、`source_snapshot`、`target`、`risk_level` 和 `evidence_expectation`。验证：`tests/test_agent_task_center_bridge.py::test_agent_tool_package_action_uses_task_center_option_contract`
- [x] Agent 触发工具箱工具前复用任务中心草稿预检；预检失败返回 `need_action`，不创建 run。验证：`tests/test_agent_task_center_bridge.py::test_agent_task_action_blocks_execution_when_preflight_fails`、`tests/test_agent_task_center_api.py::test_agent_execute_endpoint_returns_need_action_when_preflight_fails`
- [x] Agent 触发成功后返回真实 `task_logs.id/run_id`，Evidence 携带 `task_id/log_path/artifacts/summary`。验证：`tests/test_agent_task_center_api.py::test_agent_execute_endpoint_returns_evidence_with_real_run_id`、`tests/test_agent_task_center_bridge.py::test_agent_evidence_event_carries_task_log_artifacts_and_report_context`
- [x] Agent 证据卡片可打开运行详情和产物下载。验证：`tests/test_diagnosis_frontend.py::TestAgentChatJs::test_agent_evidence_can_open_task_run_and_artifacts`
- [x] “日志分析 / 智能诊断”等分类入口的执行语义已限定为 `DiagnosisPlan -> SafetyGate -> Task Center / Tool Gateway -> Evidence`，不新增聊天直接执行命令旁路。验证：`docs/specs/15-intelligent-diagnosis-agent-platform.md`、`docs/plans/11-intelligent-diagnosis-platform-roadmap.md`

2026-07-17 补充进展：

- `AgentTaskCenterBridge` 已透传标准计划字段：`plan_step_id`、`action_id`、`timeout_seconds`、`evidence_expectation`，并把它们固化到任务中心草稿 `params_json`。
- `need_action` 事件已补齐工具箱分发回跳上下文：`package_id`、`cluster_name`、`namespace`、`pod_name`、`container`、`install_path`、`retry_execute_token`。
- `evidence` 事件已补齐 `task_id`、`log_path`、`summary`、`hypothesis_id`、`action_id` 和 `artifacts[]`，报告层可直接引用运行事实。
- 当前验证：`tests/test_agent_task_center_bridge.py`、`tests/test_agent_task_center_api.py`。

仍需真实环境验收：

1. 用真实 `k8s_scan` 或等价只读工具包跑完整链路：工具箱登记 / 上传 → 分发 → 任务选择 `tool_package` → 草稿预检 → 手动执行 → 产物下载。
2. 用 `service_name + cluster + namespace` 创建任务，验证 Pod 重启或滚动发布后，每次执行前解析当前 Ready Pod。
3. 用固定间隔定时触发 `tool_package` 任务，验证预检失败只推进 `next_run_at`，不创建假失败 run。
4. 将成功 run 人工提升为案例或服务候选记忆，确认引用 `run_id/artifacts/log_path`，不直接写稳定 `MEMORY.md`。

### F9. 任务中心 × 工具箱端到端闭环验收矩阵

本节用于后续实现和评审时逐项打勾，避免只完成“能创建任务”但没有形成真正闭环。

| 闭环环节 | 必须成立的行为 | 权威证据 |
|---|---|---|
| 工具登记 | 工具箱工具有 `tool_packages` 记录，包含 `artifacts/source_manifest/launch_command/sha256` 等元数据 | `GET /api/tasks/tool-packages`、`tool_packages` 表 |
| 工具选择 | 任务向导从 `GET /api/tasks/tool-options` 选择 `source='tool_package'`，不让用户手写工具包路径冒充来源 | `api/task_center.py::_tool_package_to_option`、前端来源选择 |
| 入口校验 | `launch_command` 不能指向 `.tar.gz/.tgz/.zip`；压缩包只作为 `install_path/archive_path` | `_validate_tool_launch_command()`、相关测试 |
| 参数表单 | 工具参数来自 `source_manifest.parameters_schema`，保存为 `params_json.tool_params` | 任务定义详情、运行详情参数快照 |
| 目标选择 | 支持指定 Pod/container，也支持 `service_name`；服务目标每次运行前重新解析 Ready Pod | `target_json`、本次运行 `task_logs.target_json` |
| 分发预检 | `tool_package + pod` 任务执行前检查分发记录和 `sha256`；失败不创建 run | `POST /api/tasks/definitions/preflight`、`GET /api/tasks/definitions/{id}/preflight` |
| 手动执行 | 手动运行先复用预检，预检通过后创建 `task_logs.id` | `POST /api/tasks/definitions/{id}/run` 返回 `run_id` |
| 定时执行 | 定时触发每次重新解析目标并预检；预检失败只推进下次调度，不创建假失败 run | 调度日志、`task_logs` 无对应失败 run |
| 执行环境 | Pod 内注入 `TASK_RUN_ID`、`TASK_OUTPUT_DIR`、`TOOL_INSTALL_PATH`、`TOOL_EXTRACT_DIR`、`TOOL_PARAM_*` | `task_logs.rendered_command`、执行日志 |
| 压缩包执行 | 压缩包先解压到 `extract_dir`，再在解压目录执行入口命令 | `_build_tool_package_script()`、运行日志 |
| 产物归属 | 工具写 Pod 内 `/tmp/task-center-runs/{run_id}`，后端拉回 `data/task_runs/{run_id}/artifacts/` | `task_logs.result_json.artifacts[]` |
| 下载入口 | 运行详情通过 `GET /api/tasks/runs/{run_id}/artifacts` 和下载 API 展示产物 | 前端运行详情“运行产物”卡片 |
| 证据提升 | 成功 run 可提升为案例或服务候选记忆，证据引用 `run_id/artifacts/log_path` | `POST /api/tasks/runs/{run_id}/promote-case`、`CANDIDATES.md` |
| Agent 计划 | Agent 计划步骤包含 `execution_source/source_id/source_snapshot/target/params/risk_level/evidence_expectation` | `DiagnosisPlan` 事件、`AgentTaskCenterBridge` 入参 |
| Agent 调用 | Agent 只能从 `tool-options` 选择来源，执行仍走预检、风险确认和 `TaskExecutionGateway` | `/api/agent/sessions/{session_id}/execute`、Agent Evidence |
| Agent 缺口动作 | P0 或 `manual` 策略下返回 `need_action`；P1 自动策略只能调用工具箱分发网关一次并重新预检 | SSE `need_action/distribution` 事件、前端阶段状态 |
| Agent 证据 | Agent 证据必须能打开任务运行详情和产物下载，报告只引用 Evidence | `run_id/artifacts/log_path`、前端 Evidence 卡片 |

P0 工具箱闭环至少必须满足“工具登记 → 下载入口”的所有行为；`证据提升`、`Agent 计划/调用/缺口动作/证据` 如果界面仍处于预览阶段，也要保证后端契约和事件格式已经稳定，不得留下“聊天直接执行命令”的旁路。

#### F9.1 真实环境验收证据包

真实 Kubernetes 验收不只“页面看起来成功”，每次验收在本地生成 `data/acceptance/task-center-toolbox/<timestamp>/` 证据目录。该目录不提交 Git，也不能保存 kubeconfig、Cookie、Token 等凭据。

必须保留：

| 文件 | 内容 |
|---|---|
| `environment.json` | 集群别名、Namespace、Service、容器、验收时间和平台版本，不含凭据 |
| `tool-package.json` | `package_id/name/version/source_manifest` 与固定 `artifact_id/artifact_key/os/arch/install_path/sha256/launch_command` |
| `distribution.json` | `distribution_id/target_pod/install_path/local_sha256/pod_sha256/status` |
| `draft-preflight.json` | 草稿预检结果和解析出的当前 Ready Pod |
| `task-definition.json` | `task_id/execution_source/source_snapshot/target/tool_params/distribution_policy` |
| `run.json` | `run_id/status/rendered_command/target/params/log_path` |
| `artifacts.json` | 产物清单、下载 URL、文件大小和 sha256 |
| `schedule-before.json` / `schedule-after.json` | `last_triggered_at/next_run_at/last_run_id/last_warning_code/consecutive_skip_count` 变化和失败前后 task_logs 数量 |
| `promotion.json` | `diagnosis_case_id/evidence_run_ids_json/evidence_case_ids_json/memory_path` |

真实环境按四个场景验收：

1. **手动闭环**：上传或登记只读工具 → 分发到当前 Pod → 从 `GET /api/tasks/tool-options` 选择工具 → 草稿预检 → 保存任务 → 手动运行 → 下载至少一个产物并核对 sha256。
2. **服务滚动**：首次运行记录 Pod A；在专用验收环境滚动服务得到 Pod B；再次预检必须解析 Pod B，任务定义仍保存 `service_name`，运行快照保存 Pod B。
3. **调度失败语义**：保持 `manual` 策略并让 Pod B 缺少工具；固定间隔触发后 `next_run_at` 前进，`task_logs` 不新增假失败 run，调度日志给出“去工具箱分发”的恢复动作。
4. **证据提升**：成功 run 提升为案例和可选服务候选记忆；案例引用真实 `run_id/artifacts/log_path`，仅追加 `CANDIDATES.md`，不直接写稳定 `MEMORY.md`。

#### F10. 服务目标受控自动补分发闭环（P1）

**目标**：服务滚动后，固定间隔任务和 Agent 可以按显式策略复用工具箱工具，不因 Pod 名变化永久停摆，同时不把分发实现复制到任务中心。

**架构选择**：新增代码层 `ToolDistributionGateway`，从 `api/task_center.py` 提取制品选择、Pod 复制、sha256 校验、分发历史和审计；任务中心只保存 `distribution_policy` 并编排“检查 → 补分发 → 再检查 → 创建 run”。不新增表、不新增 `task_definitions` 字段。

策略契约：

```json
{
  "params": {
    "distribution_policy": {
      "mode": "manual",
      "max_attempts": 1
    }
  }
}
```

`mode` 只允许 `manual / auto_on_missing / auto_repair`。`manual` 默认；`auto_on_missing` 只处理无分发记录；`auto_repair` 才处理 sha256 不一致，并要求管理员或显式授权。

##### F10.1 提取工具箱分发网关

**文件：**

- 新建：`services/tool_distribution_gateway.py`
- 修改：`api/task_center.py`
- 新建：`tests/test_tool_distribution_gateway.py`

**接口：**

```python
@dataclass(frozen=True)
class DistributionEnsureResult:
    ready: bool
    status: str
    message: str
    distribution_id: int | None
    target: dict[str, str]
    local_sha256: str
    pod_sha256: str
    action: str  # reused | distributed | repaired | need_action | failed
```

`ToolDistributionGateway` 对外暴露两个精确签名：

- `inspect(artifact_id: int, target: dict[str, str], user_id: int) -> DistributionEnsureResult`
- `ensure(artifact_id: int, target: dict[str, str], user_id: int, policy_mode: str, max_attempts: int = 1) -> DistributionEnsureResult`

实施要求：

- 把 `_record_distribution()` 的用户来源从 `current_user.id` 改为显式 `user_id`，路由、调度器和 Agent 共用。
- `ensure()` 内部先 `inspect()`；`manual` 不复制，`auto_on_missing` 只处理 `missing`，`auto_repair` 可处理 `missing/sha256_mismatch`。
- 分发成功后必须再次读取 Pod sha256；校验不通过返回 `failed`，不能声称 ready。
- 按 `artifact_id + cluster + namespace + pod + container + install_path + expected_sha256` 做进程内幂等锁；同键并发请求复用首个结果。
- P1 明确以单控制进程为部署约束；如果服务改为 Gunicorn 多 worker 或控制面多副本，实施前必须把幂等锁升级为 SQLite 租约或外部协调锁。
- 工具箱分发入口统一为 `/tool-packages/{package_id}/artifacts/{artifact_id}/distribute`；详情、重试和批量分发都调用同一网关，不保留第二套复制逻辑。

验收：

- [ ] `manual` 遇到 missing 时不调用 `cp_to_pod`。
- [ ] `auto_on_missing` 只分发一次并返回真实 `distribution_id`。
- [ ] `auto_on_missing` 遇到 sha256 mismatch 时返回 `need_action`。
- [ ] `auto_repair` 未授权时拒绝，授权后可重新分发并复验 sha256。
- [ ] 并发相同键只发生一次真实复制。

##### F10.2 扩展任务定义与执行网关契约

**文件：**

- 修改：`services/task_execution_gateway.py`
- 修改：`api/task_center.py`
- 修改：`services/agent_harness/task_center_bridge.py`
- 修改：`tests/test_task_center_toolchain.py`
- 修改：`tests/test_agent_task_center_bridge.py`

实施要求：

- `_build_task_definition_payload()` 校验并保存 `params_json.distribution_policy`；未知 mode、`max_attempts < 1` 或 `max_attempts > 1` 直接拒绝。
- `TaskExecutionGateway` 的工具包准备回调返回 `DistributionEnsureResult`，不能再只返回 `None`。
- 自动补分发和最终预检都发生在 `_create_run_record()` 之前；失败时不创建 `task_logs`。
- 通过后把 `mode/distribution_id/action/target/local_sha256/pod_sha256` 写入本次 `params_json.distribution_resolution`。
- `source_snapshot` 保留任务创建时版本，实际分发仍按快照 sha256 校验；工具包已升级但任务未确认时，不静默切换新版本。
- Agent 计划动作携带 `distribution_policy`；`manual` 返回 `need_action`，自动模式先产生可见 `tool_start`/`distribution` 事件，再进入任务 run 和 Evidence。

验收：

- [ ] 服务滚动后的新 Pod 在 `auto_on_missing` 下先补分发，再创建真实 run。
- [ ] 补分发失败、目标不可解析和权限失败都不创建 run。
- [ ] 运行快照同时保留 `service_name` 和本次解析出的 `pod_name`。
- [ ] 多副本 Service 延续现有确定性单 Pod 选择，不在一次 run 中隐式广播所有副本。
- [ ] Agent 不能绕过网关改走直接 shell。

##### F10.3 调度器失败语义与审计

**文件：**

- 修改：`api/task_center.py`
- 修改：`api/scheduler_routes.py`
- 修改：`tests/test_scheduler_api_compat.py`
- 修改：`tests/test_task_center_toolchain.py`

实施要求：

- `_run_due_schedules_once()` 每次触发重新解析服务目标，并以任务所有者 `user_id` 调用分发网关。
- `manual` 缺失、自动补分发失败或预检异常都只记录 scheduler warning 和分发/审计事实，然后推进 `next_run_at`。
- 修正当前通用 preflight 异常创建 `_create_failed_task_log()` 的分支：只要 run 尚未创建，任何预检阶段异常都不能制造失败 run。
- 只有 `_create_run_record()` 成功后的解压、命令执行、产物收集异常，才更新该 run 为 `failed`。

验收：

- [ ] 预检内部异常不创建假失败 run。
- [ ] 自动补分发失败不创建 run，`next_run_at` 正常推进。
- [ ] 自动补分发成功后调度 run 的 `execution_mode='scheduled'`。

##### F10.4 任务向导与运行状态交互

**文件：**

- 修改：`static/js/components/scheduler-wizard.js`
- 修改：`static/js/components/task-center.js`
- 修改：`static/css/components/scheduler.css`
- 修改：`tests/test_task_center_frontend.py`

交互要求：

- 仅当 `execution_source='tool_package'` 且目标为 Pod/服务时显示“工具就绪策略”，默认“未就绪时暂停”。
- 三个选项使用完整文字：`未就绪时暂停`、`新 Pod 缺失时自动分发`、`缺失或版本不一致时自动修复`；不能只显示内部枚举。
- `auto_on_missing` 下方持续显示说明“不会覆盖 sha256 不一致文件”；`auto_repair` 显示覆盖警告和授权要求。
- 手动运行遇到 missing 时，具备权限的用户看到主按钮“分发并执行”，次按钮“去工具箱”；按钮执行期间禁用并显示阶段进度。
- 自动流程以“解析服务 → 分发工具 → 校验 → 执行”四阶段展示，失败状态在对应阶段内说明原因和恢复动作，使用文本与图标共同表达，不能只靠颜色。
- 任务卡片和运行详情展示本次 `distribution_resolution`，让用户知道是复用已有分发、自动补分发还是自动修复。

验收：

- [ ] 非工具包任务不显示分发策略。
- [ ] 普通用户看不到未授权的 `auto_repair` 可选态。
- [ ] 加载、成功、失败和 need_action 都有可访问文本反馈。
- [ ] 编辑任务能回填原 `distribution_policy`，不会静默恢复默认值。

##### F10.5 自动化与真实环境验收

自动化测试命令：

```powershell
$env:PYTHONPATH='.venv\Lib\site-packages'
& 'C:\Users\Administrator\.cache\codex-runtimes\codex-primary-runtime\dependencies\python\python.exe' -m pytest tests/test_tool_distribution_gateway.py tests/test_task_center_toolchain.py tests/test_scheduler_api_compat.py tests/test_agent_task_center_bridge.py tests/test_agent_task_center_api.py tests/test_task_center_frontend.py -q --basetemp tmp_pytest_task_center_auto_distribution -p no:cacheprovider
```

真实环境增加第五个场景：任务目标保存 `service_name` 且策略为 `auto_on_missing`，先在 Pod A 成功运行，再滚动为 Pod B；下一次固定间隔触发应产生一条 Pod B 的成功分发记录和一条成功 task run，运行快照指向 Pod B，且全程不需要重新编辑任务。验收后删除临时任务、调度和 Pod 内 `/tmp/task-center-runs/<run_id>`，保留本地证据包与业务产物。

### F11. 方案 C：执行来源与工具箱表直接收敛

**目标**：删除重复来源表和假执行路径，让工具箱、任务中心、诊断中心和 Agent 共享四种权威 `execution_source`。本阶段按新系统实施，不安排数据搬迁或兼容读取。

详细执行计划：`docs/superpowers/plans/2026-07-17-task-center-toolbox-closed-loop-implementation-plan.md`。

权威映射：

| 内容 | 权威表 | `execution_source` |
|---|---|---|
| 二进制/离线工具 | `tool_packages` + `tool_package_artifacts` | `tool_package` |
| Python/Shell 脚本 | `script_templates` | `script_template` |
| Arthas/JVM 快捷动作 | `diagnosis_capabilities` | `diagnosis_capability` |
| 一次性 AI 脚本 | 不入工具箱 | `inline_script` |

直接删除：`script_tools`、`quick_actions`、`tool_distributions`、`task_runs`。统一分发历史使用 `tool_package_distributions`；`quick_actions` 只作为 `diagnosis_capabilities(category='quick')` 的前端视图名称。

#### F11.1 删除重复 Schema 与数据访问层

**文件：**

- 修改：`models/db.py`
- 修改：`api/task_center.py`
- 修改：`static/js/components/toolbox.js`
- 修改：`tests/test_toolbox.py`
- 修改：`tests/test_task_center_frontend.py`
- 修改：`tests/test_tool_management_no_autofill.py`

实施要求：

- 从数据库初始化中删除四张旧表及其索引，不增加 `DROP/ALTER/INSERT SELECT` 迁移代码。
- 删除旧表对应的查询、创建、执行、详情和重试分支；接口只聚合 `tool_packages/script_templates/diagnosis_capabilities`。
- 开发环境删除本地试验数据库后重新初始化，以最终 Schema 作为唯一验收结果；本系统不设计旧数据迁移脚本。
- 对源码执行静态搜索，除本计划的“删除说明”和 `data/task_runs/` 文件目录名外，不得再出现把四张旧表当作运行时依赖的代码。

#### F11.2 修正 `script_templates` Schema 与种子

**文件：**

- 修改：`api/task_center.py`
- 修改：`models/db.py`
- 修改：`backend/core/diagnosis_capabilities.py`
- 修改：`tests/test_task_center_toolchain.py`
- 修改：`tests/test_toolbox.py`

最终字段要求：

- 保留 `name/runtime/script_body/default_timeout/description/parameters_schema/created_by/created_at/updated_at`。
- 新增 `risk_level/status/metadata_json`；`metadata_json` 只保存来源、标签、文档链接等非参数元数据。
- `parameters_schema` 只允许 JSON Schema 对象，根节点必须为 `type='object'`；GitHub Issue、阶段、分类说明不得再写入该字段。
- 平台内置模板以名称建立唯一约束，种子使用幂等 upsert，重复启动不能继续插入相同模板。
- Arthas 命令序列改为 `diagnosis_capabilities`；仅含步骤说明或 `echo` 的热更新示例不作为可执行脚本模板初始化。

#### F11.3 删除工具箱假执行

**文件：**

- 修改：`static/js/components/toolbox.js`
- 修改：`api/task_center.py`
- 修改：`services/task_execution_gateway.py`
- 修改：`tests/test_task_center_frontend.py`
- 修改：`tests/test_task_center_toolchain.py`
- 修改：`tests/test_toolbox.py`

实施要求：

- 工具箱“执行脚本”不能再用前端定时器模拟成功；必须创建 one-shot draft 或任务定义，并调用 `TaskExecutionGateway` 生成真实 `task_logs.id`。
- 工具箱“快捷操作”从 `diagnosis_capabilities(category='quick')` 读取，并调用现有诊断执行入口；不保留未实现的 `toolboxExecuteQuick()` 占位函数。
- `diagnosis_capability` 任务不得生成占位 `echo`；即时执行和任务执行必须复用同一受控能力执行器。
- 页面成功态必须来自后端 run 状态，且可以打开运行详情、日志和产物；浏览器本地状态不能冒充执行事实。

#### F11.4 统一分发历史和 Pod 端校验

**文件：**

- 修改：`api/task_center.py`
- 新建：`services/tool_distribution_gateway.py`
- 新建：`tests/test_tool_distribution_gateway.py`
- 修改：`tests/test_task_center_toolchain.py`

实施要求：

- 主分发、详情、批量、重试和任务预检全部读写 `tool_package_distributions`。
- 每次复制完成后必须读取 Pod 端 sha256，写入 `pod_sha256/pod_check_status`；没有复验结果不能标记成功。
- 旧 `tool_distributions` 的三条失败记录不迁移、不展示、不参与统计。

#### F11.5 验收

```powershell
rg -n "script_tools|quick_actions|tool_distributions|run_type|FROM\s+task_runs|INTO\s+task_runs|UPDATE\s+task_runs|TABLE(?:\s+IF\s+NOT\s+EXISTS)?\s+task_runs|ALTER\s+TABLE\s+task_runs" models api services static tests
python -m pytest tests/test_toolbox.py tests/test_task_center_toolchain.py tests/test_tool_distribution_gateway.py tests/test_task_center_frontend.py tests/test_tool_management_no_autofill.py -q
```

验收标准：

- [ ] 新建数据库不存在 `script_tools/quick_actions/tool_distributions/task_runs`。
- [ ] `GET /api/tasks/tool-options` 只返回四种约定来源，且注册来源都有 `execution_ready/execution_policy`。
- [ ] 内置脚本模板重复初始化后数量不变，所有 `parameters_schema` 都通过 JSON Schema 根对象校验。
- [ ] Arthas 快捷动作只从 `diagnosis_capabilities` 执行，脚本按钮和快捷按钮都产生真实 `run_id`。
- [ ] 所有分发详情、重试和预检都查询 `tool_package_distributions`，成功记录包含 Pod 端 sha256。

---

### F12. 来源版本固定、触发幂等与产物收口

**目标**：保证任务不会静默切换工具版本，同一次触发不会重复执行，且只有日志与必需产物完成收集后才允许把 run 标记为成功。

详细执行步骤见 `docs/superpowers/plans/2026-07-17-task-center-toolbox-closed-loop-implementation-plan.md` 的 Task 10。

权威约束：

- `tool_packages` 使用 `UNIQUE(tool_key, version)`；新版本创建新 `id`，不得原地覆盖 version、文件、sha256、安装路径和启动入口。
- `script_templates.revision` 与 `diagnosis_capabilities.revision` 每次发布态修改递增；任务固定 `source_id + source_snapshot_json`，工具包额外固定 `tool_artifact_id`，运行时复制到 `task_logs.source_snapshot_json`。
- `task_logs.idempotency_key` 必填且唯一；重复手动点击、重复调度投递或 Agent 重放返回原 run，不重复提交后台任务。
- 重试必须创建新 run，并使用 `retry_of_run_id` 引用原 run；原 run 状态和来源快照保持不变。
- run 的最终化顺序固定为：日志落盘 → 产物拉取 → sha256 校验 → 必需证据检查 → 索引持久化 → Pod 临时目录清理 → 最终状态。
- worker 定期更新 `heartbeat_at`；控制面重启后遗留的 `pending/running` run 统一收口为 `failed`，写入 `failure_type='controller_restarted'`，不自动重放。
- 方案 C 直接在最终 Schema 创建 `revision/idempotency_key/retry_of_run_id/heartbeat_at/source_snapshot_json`，不编写旧字段迁移、兼容读取或双写逻辑。

验收：

- [ ] 相同 `tool_key + version` 不能重复创建，新增版本生成新的 `package_id`。
- [ ] 已保存任务在工具或能力发布新版本后仍执行原 `source_id/revision`，只有人工确认升级才更新任务。
- [ ] 相同 `idempotency_key` 连续提交两次只产生一个 run；重试产生新 run 并保留引用链。
- [ ] 缺少必需产物、sha256 不一致或索引持久化失败时，run 不得标记为 success。
- [ ] 控制面重启后不存在永久停留的 pending/running run。

---

### F13. 服务目标确定性解析与启动竞态收口

**目标**：让按服务名创建的手动、定时和 Agent 任务稳定绑定一个真实 Ready Pod，并防止预检通过后因滚动发布执行到已失效实例。

权威规则：

- 只读取同名 Kubernetes Service 的 `spec.selector`，不使用 `app=<service_name>`、`k8s-app=<service_name>` 等猜测性回退。
- 候选 Pod 必须同时满足 `phase='Running'`、Ready=True、无 `deletionTimestamp`；按 `creationTimestamp ASC, pod_name ASC` 选择最早实例。
- 一个 run 只绑定一个 Pod；全副本诊断属于后续批量任务，不复用单 run 语义。
- 预检结果返回 Service UID、selector、Pod UID、resourceVersion、选择策略和选择时间；运行快照写入同一组字段。
- 创建 run 前再次校验所选 Pod；发生漂移时最多重新解析和预检一次，第二次仍漂移返回 `target_churn` 且不创建 run。
- run 创建后 Pod 消失写 `failure_type='target_lost'`，不得静默切换实例；重试创建新 run。

涉及文件：

- 新建：`services/task_target_resolver.py`
- 修改：`services/task_execution_gateway.py`
- 修改：`api/task_center.py`
- 新建：`tests/test_task_target_resolver.py`
- 修改：`tests/test_task_center_toolchain.py`

验收：

- [ ] 多 Ready 副本始终选择最早创建实例，输入顺序变化不影响结果。
- [ ] Service 不存在、selector 为空、全部 Pod 非 Ready 时，预检失败且不创建 run。
- [ ] 预检后 Pod UID 改变时重新预检一次，不能沿用旧 Pod 的分发状态。
- [ ] 第二次仍漂移时返回 `target_churn`；run 创建后 Pod 丢失时记录 `target_lost`。

---

### F14. 工具版本与多系统 artifact 单一权威

**目标**：消除 `tool_packages.sha256` 与 `artifacts_json[].sha256` 双重事实，让任务、分发和运行都引用同一个不可变制品。

最终模型：

- `tool_packages`：逻辑工具版本，唯一键 `tool_key + version`；不保存文件、sha256、安装路径和启动入口。
- `tool_package_artifacts`：版本下的系统/架构制品，唯一键 `package_id + artifact_key`；保存文件、sha256、安装路径、解压目录和入口。
- `task_definitions`：工具来源同时固定 `tool_package_id + tool_artifact_id + source_snapshot_json`。
- `tool_package_distributions`：只保存 `artifact_id`，不能用同 package 其他 artifact 的成功记录通过预检。
- `task_logs`：`source_id=tool_package_id`，并写 `tool_artifact_id`；来源快照保存 artifact_key、os、arch、sha256 和入口。

平台匹配：

- 解析目标 Pod 后读取 Node 的 `kubernetes.io/os`、`kubernetes.io/arch`，规范化平台值。
- 向导可以推荐唯一兼容 artifact，但请求必须明确提交 `artifact_id`。
- 服务滚动到不兼容 Node 时返回 `artifact_incompatible`，不自动切换；用户确认后更新原任务并重新预检。
- `deploy/rbac.yaml` 只增加 `nodes/get`，不增加 Node 写权限。

验收：

- [ ] 最终 Schema 不存在 `tool_packages.sha256/file_path/install_path/artifacts_json/supported_systems_json/launch_command`。
- [ ] 相同 package 的 linux-x64 与 linux-arm64 分发记录不能互相通过预检。
- [ ] 已固定 linux-x64 artifact 的任务不会因新增 linux-arm64 artifact 发生变化。
- [ ] 目标 Node 架构不匹配时不创建 run，并返回 `select_artifact` 受控动作。

---

## Phase A：统一执行日志语义

### A1. 固化 `task_logs` 为权威运行表

**目标**：所有执行入口只写 `task_logs`，最终 Schema 不创建 `task_runs`。

行动：
- 梳理所有 `task_runs` 读写点
- 全部执行路径和查询改写为 `task_logs`
- 从初始化、DAO、API 和前端删除 `task_runs` 分支
- 开发数据库直接重建，不实现历史兼容查询

重点文件：
- `api/task_center.py`
- `models/db.py`
- `static/js/components/task-center.js`

验收：
- [ ] 新增即时诊断写入 `task_logs`
- [ ] 新增手动任务执行写入 `task_logs(execution_mode='manual')`
- [ ] 新增调度任务执行写入 `task_logs(execution_mode='scheduled')`
- [ ] `GET /api/tasks/runs` 可返回 `task_logs` 运行记录
- [ ] 新建数据库不存在 `task_runs`

### A2. 统一 `run_id / execution_id / task_logs.id`

**目标**：前后端只认一个服务端真实运行 ID。

规则：
```text
task_logs.id == run_id == execution_id
```

行动：
- 后端执行入口创建 `run_id` 后立即插入 `task_logs`
- 所有响应统一返回 `run_id` 与 `execution_id`，且两者相同
- 前端允许临时本地 ID，但必须在后端响应后替换为真实 `run_id`
- 取消、轮询、历史详情只能使用真实 `run_id`

验收：
- [ ] quick/tool 同步执行返回真实 `run_id`
- [ ] scenario/ai 异步执行返回真实 `run_id`
- [ ] 前端运行中列表展示后端 `run_id`
- [ ] 取消请求命中同一条 `task_logs`

### A3. 执行开始即写入快照

**目标**：历史记录不受后续连接、能力、参数变化影响。

必须写入：
- `connection_snapshot_json`
- `source_snapshot_json`
- `params_json`
- `rendered_command`
- `target_json`

来源名称、工具版本或能力 revision 统一包含在 `source_snapshot_json`，不在 `task_logs` 维护重复列。

验收：
- [ ] 能力禁用或修改后，历史记录仍能还原当时能力定义
- [ ] 连接删除或状态变化后，历史记录仍能看到当时连接信息
- [ ] 历史详情能看到实际执行命令或场景步骤命令

---

## Phase B：修正诊断执行闭环

### B1. 修复场景方案执行签名

当前 `_run_diagnosis_execution()` 调用：

```python
_execute_scenario(capability, extension, params, active_conn, run_id=run_id)
```

但 `_execute_scenario()` 当前签名未接收 `run_id`。应修正为：

```python
def _execute_scenario(capability, extension, params, connection, run_id=None):
    ...
```

并在每一步执行前检查取消状态：

```python
if run_id and _is_task_log_cancelled(run_id):
    break
```

验收：
- [ ] scenario 能成功进入后台线程
- [ ] 取消 scenario 后不会继续执行后续步骤
- [ ] result 中包含已完成步骤、取消状态和耗时

### B2. 分层连接校验

**目标**：不同能力按层级选择不同连接要求。

| 能力类型 | 连接要求 | 行为 |
|---|---|---|
| Pod 文件/日志/脚本 | `level=pod` 或 `level=arthas` | Arthas 连接可作为 Pod 上下文复用 |
| Arthas 命令 | `level=arthas` 且 HTTP Ready | Pod-only 连接提示升级 |
| profiler/JFR/dump | `level=arthas`、PID 已确认 | 展示风险与预计耗时 |
| redefine/热更新 | `level=arthas`、PID、类名、SHA256、二次确认 | 必须强确认 |

行动：
- 将 `_ensure_arthas_connection_ready()` 扩展为能力感知校验
- 根据 `capability.category`、`capability.level`、`risk_level` 决定连接要求
- 返回前端可理解的错误码和引导动作：`connect_pod`、`upgrade_arthas`、`confirm_risk`

验收：
- [ ] Pod 级能力不强制 Arthas Ready
- [ ] Arthas 能力不会误用 Pod-only 连接
- [ ] 无可用连接时前端展示建立连接或升级入口

### B3. 取消语义升级

**P0 目标**：至少做到步骤级中断和状态一致。

行动：
- `cancel` 将 `pending/running` 更新为 `cancelled`
- 场景方案每步前检查 `task_logs.status`
- 执行完成回写时必须先检查是否已取消，避免覆盖 `cancelled`
- `DiagnosisExecutorPool` 维护 `run_id → future/cancel_token` 的结构预留

**P1 目标**：主动取消 future 或执行器 cancel token。

验收：
- [ ] 取消后状态不会被后续成功结果覆盖
- [ ] 场景方案取消后停止后续步骤
- [ ] 前端取消按钮状态与后端一致

---

## Phase C：能力管理最小闭环

### C1. 管理员 CRUD

目标 API：
- `POST /api/tasks/capabilities`
- `PUT /api/tasks/capabilities/{id}`
- `DELETE /api/tasks/capabilities/{id}`

规则：
- 仅 admin 可创建、更新、禁用内置能力
- 删除优先实现为软删除或 `status='disabled'`
- 禁止物理删除已被 `task_logs.capability_id` 引用的能力
- 每次更新能力时递增 `version`

能力字段最小集：

| 字段 | P0 要求 |
|---|---|
| `name` | 必填 |
| `category` | 必填，`quick/tool/scenario/ai` |
| `level` | 必填，能力层级 |
| `parameters_schema` | 必填或默认 `{}` |
| `status` | `active/disabled` |
| `is_builtin` | 区分内置和自定义 |
| `sort_order` | 控制展示排序 |
| `visibility` | P0 简化为 `public/private` |
| `version` | 更新递增 |

### C2. handler 安全

AI 能力不应让数据库直接保存任意可 import 路径。目标改为：

```text
handler_key = "slow_request_analysis"
registry[handler_key] = actual_callable
```

验收：
- [ ] 数据库只保存 `handler_key`
- [ ] 代码白名单注册表负责映射 handler
- [ ] 未注册 handler 返回明确错误，不执行任意导入

---

## Phase D：通用任务与定时任务统一接入

### D1. 通用任务写入 `task_logs`

当前通用任务仍存在明显 `task_runs` 读写。方案 C 直接删除旧路径，目标：

```text
task_definitions → task_logs(execution_mode='manual')
```

最终字段语义：

| 运行语义 | 权威字段 |
|---|---|
| 运行 ID | `task_logs.id` |
| 任务定义 | `task_logs.task_id` |
| 脚本/命令类型 | `task_logs.execution_type='script'` |
| 手动运行 | `task_logs.execution_mode='manual'` |
| 运行状态 | `task_logs.status` |
| 输出结果 | `task_logs.result_json` 或 `log_path` |

### D2. 定时任务写入 `task_logs`

目标：

```text
task_definitions → task_schedules → task_logs(execution_mode='scheduled')
```

约束：
- 定时任务 P0 不支持依赖用户本地 port-forward 的 Arthas 连接模式
- 定时任务只支持 node/pod 可稳定执行的脚本或健康检查
- 调度触发后先执行预检；预检失败只记录调度 warning 并推进 `next_run_at`，不创建“实际未开始”的失败 run
- 预检通过并创建 run 后，执行过程失败必须更新同一条 `task_logs.status='failed'`，便于审计

验收：
- [x] 手动运行任务新增记录进入 `task_logs`
- [x] 调度运行任务新增记录进入 `task_logs`
- [x] 调度失败有失败日志和错误信息
- [x] 前端任务中心历史来自统一日志视图

---

## Phase E：前端诊断中心产品化

### E1. 统一入口

目标菜单：

```text
诊断中心
├── 快捷诊断
├── Arthas 工具
├── 场景方案
├── 智能诊断
├── 运行中
├── 历史记录
└── 能力管理（admin）
```

行动：
- 侧边栏保留一个诊断中心主入口
- 旧入口保留兼容函数，但不作为主产品路径
- `diagnosis.js` 从能力卡片组件升级为诊断中心控制器

### E2. 多连接选择器

规则：
- 只有一个符合条件连接时自动选中，但展示连接摘要
- 多个符合条件连接时弹出选择器
- 无符合条件连接时展示建立 Pod 连接或升级 Arthas 连接入口
- 执行开始后连接选择随 `run_id` 固化
- 前端当前连接切换只影响后续新建诊断，不自动取消已运行任务

### E3. 运行中与历史面板

运行中面板必须展示：
- `run_id`
- 能力名称与版本
- 连接快照摘要
- 当前状态
- 开始时间与耗时
- 取消按钮
- 轮询错误提示

历史详情必须展示：
- 连接快照
- 能力快照
- 参数
- 实际命令
- 步骤结果
- 结果/错误
- 耗时
- 状态

验收：
- [ ] 诊断中心子菜单切换正常
- [ ] 无连接时不能误执行
- [ ] 执行中任务使用真实 `run_id`
- [ ] 取消按钮命中真实后端记录
- [ ] 历史详情可追溯快照与实际命令

---

## 6. 推荐实施顺序

### 6.1 当前推荐顺序（2026-07-17）

结合当前代码和测试状态，先执行 F11 删除重复来源和假执行，再验证端到端闭环，避免继续在旧表上增加实现。

1. **执行 F11 来源收敛**
   - 重建最终 Schema，删除 `script_tools/quick_actions/tool_distributions/task_runs`。
   - 修正脚本模板种子、快捷能力执行和分发历史查询。
2. **端到端跑通一个真实工具包**
   - 使用 `k8s_scan` 或等价只读工具包。
   - 验证上传/登记 → 分发 → 创建任务 → 预检 → 手动执行 → 产物下载。
3. **验证服务名目标**
   - 用 `service_name + cluster + namespace` 创建任务。
   - 验证 Pod 重启或滚动发布后，每次执行前重新解析当前 Ready Pod。
4. **验证定时任务**
   - 固定间隔触发 `tool_package` 任务。
   - 验证预检失败不创建假失败 run，执行开始后的失败写入同一条 `task_logs`。
5. **验证产物提升**
   - 成功 run 提升为案例。
   - 勾选服务候选记忆时写入 `data/memory/.../CANDIDATES.md`，但不自动写稳定 `MEMORY.md`。
6. **验证 Agent 执行桥接**
   - 从 Agent 计划选择 `tool_package`。
   - 走任务中心预检和风险确认，Evidence 能打开运行详情和产物下载。

### 6.2 原始 P0 修复顺序

1. **修复 P0 运行错误**
   - 修复 `_execute_scenario(..., run_id=...)` 签名不一致
   - 场景步骤前检查取消状态
2. **删除 `task_logs`/`task_runs` 双轨**
   - 全部写入和查询统一进入 `task_logs`
   - 初始化不再创建 `task_runs`
3. **补齐诊断执行状态闭环**
   - 校验连接层级
   - 统一 `run_id`
   - 取消状态不被覆盖
4. **补齐能力 CRUD**
   - admin 创建/更新/禁用能力
   - 更新能力版本与快照策略
5. **统一接入通用任务与调度日志**
   - 手动任务、定时任务执行记录进入 `task_logs`
6. **前端统一诊断中心**
   - 子导航、连接选择、运行中、历史、能力管理
7. **回归验证**
   - 后端 API、前端流程、权限隔离、历史追溯

## 7. 涉及文件清单

| 文件 | 类型 | 计划动作 |
|---|---|---|
| `models/db.py` | 数据库 | 直接定义最终 `task_logs` 和来源表，删除旧表初始化与兼容分支 |
| `api/task_center.py` | 后端 API | 修复场景方案签名、取消语义、能力 CRUD、统一任务执行与状态查询 |
| `backend/core/diagnosis_executor_pool.py` | 执行池 | 接入 `run_id → future/cancel_token`，提供主动中断预留 |
| `backend/core/connection_aware_executor.py` | 连接保护 | 连接断开时更新真实 `task_logs`，避免孤儿运行态 |
| `backend/core/diagnosis_capabilities.py` | 能力目录 | 补齐生命周期字段和 handler_key 安全注册策略 |
| `static/js/core/diagnosis-context.js` | 前端状态 | 使用真实 `run_id`，连接切换不默认取消运行中任务 |
| `static/js/components/diagnosis.js` | 前端控制器 | 升级为统一诊断中心入口，接入轮询、取消、历史详情 |
| `static/js/components/task-center.js` | 前端任务中心 | 只读取 `task_logs` 统一历史，删除旧表分支 |
| `static/js/app-ui.js` | 页面切换 | 接入 `diagnosis-center` 主入口 |
| `static/css/app.css` | 样式 | 增加诊断中心子导航、运行中面板、历史详情样式 |

## 8. 风险与处理策略

| 风险 | 等级 | 策略 |
|---|---|---|
| 旧表残留导致查询不一致 | 高 | 新系统直接重建最终 Schema，删除旧表、旧查询和双写 |
| 场景方案取消无法中断已发出的 Arthas HTTP 请求 | 中 | P0 做步骤级中断，P1 接入 future/cancel token |
| 能力删除破坏历史 | 高 | 禁止硬删除已引用能力，使用禁用或软删除 |
| 连接切换影响运行中任务 | 中 | run 固化连接快照，连接切换只影响新任务 |
| 同步改异步影响旧前端 | 中 | quick/tool 保留同步结果，同时统一返回 `run_id` |
| handler 配置污染 | 中 | 使用 `handler_key` + 代码白名单注册表 |
| 定时任务依赖用户 port-forward | 高 | P0 定时任务不支持 Arthas 连接模式，只支持稳定 pod/node 执行 |

## 9. 最小闭环验收标准

本轮完成后必须达到：

1. 用户可以在任务中心来源向导中选择工具箱 `tool_package`，而不是手写工具路径。
2. 工具包来源能展示 `install_path/archive_path`、`extract_dir`、执行入口、参数 Schema 和风险等级。
3. `launch_command` 指向压缩包时，创建、更新、预检和执行都必须拒绝。
4. 手动运行前必须复用任务预检；未分发、`sha256` 不一致、目标不可用时不创建 run。
5. 预检通过后立即生成真实 `task_logs.id/run_id`，并固化来源快照、目标快照、参数快照和渲染命令。
6. 工具执行时注入 `TASK_RUN_ID`、`TASK_OUTPUT_DIR` 和 `TOOL_PARAM_*`，压缩包先解压再执行入口。
7. 后端完成后更新同一条 `task_logs`，大文本进入 `log_path`，结构化摘要和 `artifacts[]` 进入 `result_json`。
8. 运行详情可刷新产物清单，并从 `data/task_runs/{run_id}/artifacts/` 下载文件。
9. 定时任务每次触发都重新解析服务目标并预检；预检失败不创建假失败 run，执行开始后失败才更新 `task_logs.failed`。
10. 成功 run 可提升为案例或服务候选记忆，引用 `run_id/artifacts/log_path`。
11. Agent 触发工具箱工具必须通过 `tool-options → preflight → TaskExecutionGateway → Evidence`，不能直接执行命令。
12. 普通用户只能执行和查看自己有权限的任务、工具包、运行记录和产物。
13. 前端主路径不再让用户在多个诊断入口之间迷路：诊断中心负责入口，任务中心负责运行闭环，工具箱负责工具维护和分发。

## 10. 后续 P1/P2

### P1

- 场景方案标准失败策略：`on_failure='stop|continue|skip_remaining'`
- 步骤级输出映射：`output_mapping_json`
- 能力版本历史 UI
- 多连接选择器完整产品化
- future/cancel token 主动取消
- 在线修复 L0/L1 技术验证

### P2

- 异常自动检测规则与告警中心
- LLM RCA 报告
- 案例库和知识推荐
- AI 对话工具全量纳入能力平台
- MCP 全量通过诊断能力平台执行
- WebSocket 实时输出
- 工具市场和拖拽编排
