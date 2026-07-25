# 任务中心重新设计 — Scheduler 模块

**版本**: v1.0 | **日期**: 2026-06-07 | **状态**: 已确认

## 1. 概述

### 1.1 核心定位

任务中心重新定位为**定时任务 + 系统任务 + 自定义脚本执行平台**，支持在 Pod 或 Node 上运行监控脚本/运维工具（如 k8s_scan）。P0 已落地固定间隔调度；Cron 是 P1 规划能力，不在 P0 伪装成可执行 Cron。

与现有诊断中心完全解耦：诊断中心负责 JVM 深度诊断（Arthas 命令、场景方案、AI 诊断），任务中心负责脚本执行和定时调度。

### 1.2 设计决策

| 决策 | 选择 | 理由 |
|------|------|------|
| 架构方案 | B. 独立重建 | 干净模块边界，零历史包袱 |
| 工具分发 | 与执行分离 | 工具箱管分发，任务中心管调度执行 |
| 调度能力 | P0 固定间隔；P1 Cron | 先保证可审计执行闭环，再扩展复杂调度表达式 |
| 与诊断关系 | 完全分离 | 各自独立 API、独立数据表 |
| 脚本管理 | 在线编写 + 上传 | 灵活度最高 |
| 旧数据迁移 | 不迁移 | 全新起步 |

### 1.3 2026-07-11 架构修订：任务中心 × 工具箱闭环

> 本节作为 v1.1 修订，优先级高于 §1.1~§1.2 中“完全分离”“全新 scheduler_* 表”的早期设定。

当前系统已经同时存在两条任务线：

- `/api/tasks/*`：以 `task_definitions`、`task_schedules`、`task_logs` 为核心，承载诊断能力、工具包、脚本模板、执行历史和调度。
- `/api/scheduler/*`：历史上承载独立脚本调度模块；P0 已收敛为兼容外观，映射到 `task_definitions`、`task_schedules`、`task_logs`，不再扩大 `scheduler_*` 双轨。

新的架构方向不再继续扩大双轨，而是收敛为：

```text
工具箱（工具/能力资产目录）
    │
    │ 选择能力 / 工具包 / 脚本模板
    ▼
任务中心（任务定义 + 调度 + 执行入口）
    │
    │ 生成 run_id，固化工具快照和目标快照
    ▼
统一执行网关（脚本 / 工具包 / 诊断能力）
    │
    │ 写入运行日志、步骤日志、产物路径
    ▼
task_logs（统一运行记录）
    │
    │ 供历史、报告、Agent、案例沉淀引用
    ▼
诊断报告 / 复盘案例 / 服务记忆
```

#### 1.3.1 关键架构决策

| 主题 | 修订后决策 | 说明 |
|---|---|---|
| 工具箱定位 | 工具/能力资产目录 | 管工具包、脚本工具、诊断能力、分发记录、使用说明，不承接周期调度职责 |
| 任务中心定位 | 调度与运行闭环中心 | 创建任务定义、选择工具来源、调度/手动触发、生成运行记录、汇总报告 |
| 执行记录 | `task_logs` 为权威表 | 新增执行不再扩大 `scheduler_runs` / `task_runs` 双轨 |
| 任务定义 | 优先复用 `task_definitions` | 不新建 `scheduler_tasks` 作为长期主表；已有 `/api/scheduler` 逐步作为兼容外观或迁移入口 |
| 工具包 | 复用 `tool_packages` | 表示二进制、JAR、压缩包、业务诊断工具、安装路径、sha256 和使用说明 |
| 诊断能力 | 复用 `diagnosis_capabilities` | 表示可执行诊断能力、Arthas 命令模板、场景步骤、风险等级和参数 Schema |
| 脚本模板 | 复用 `script_templates` | 表示可复用脚本，允许关联 `tool_package_id` 或 `capability_id` |
| 执行网关 | 新增逻辑边界，少建表 | 代码层抽象 `TaskExecutionGateway`，统一路由到脚本执行、工具包命令、WorkflowEngine |

#### 1.3.2 工具选择模型

任务创建时不复制工具实现，只保存“引用 + 快照”。推荐抽象字段如下，作为后续 SQL 审核材料，不在本文档中直接执行迁移：

| 字段 | 建议位置 | 语义 | P0 策略 |
|---|---|---|---|
| `execution_source` | `task_definitions` | `inline_script` / `script_template` / `tool_package` / `diagnosis_capability` | 拟新增 |
| `capability_id` | `task_definitions` | 关联 `diagnosis_capabilities.id` | 拟新增，或先放入 `params_json` 兼容 |
| `tool_package_id` | `task_definitions` | 关联 `tool_packages.id` | 拟新增，或复用 `script_templates.tool_package_id` |
| `source_snapshot_json` | `task_definitions` | 创建/更新任务时的工具来源快照 | 方案 C 直接纳入最终 Schema，执行时写入 `task_logs.source_snapshot_json` |
| `target_json` | `task_definitions` | 服务/Pod/Namespace/Node 目标配置 | 已有，继续复用 |
| `params_json` | `task_definitions` | 参数默认值、环境变量、工具参数 | 已有，继续复用 |

`task_logs` 执行时必须固化：

- `execution_type`：`script` / `diagnosis` / `tool_package`
- `execution_mode`：`manual` / `scheduled` / `immediate` / `agent`
- `task_id`：来自任务中心定义；即时诊断可为空
- `capability_id`：来自诊断能力或 Skill 发布结果；工具包任务可为空
- `target_json`：执行目标快照
- `params_json`：本次执行参数快照
- `source_snapshot_json`：工具/能力/模板版本快照
- `connection_snapshot_json`：服务、Pod、连接、容器和运行时状态快照
- `result_json` / `log_path`：结构化结果与大文本输出路径

#### 1.3.3 闭环流程

```text
1. 工具箱登记工具
   - tool_packages：二进制/JAR/压缩包/业务诊断工具
   - diagnosis_capabilities：Arthas 命令、场景方案、AI 诊断能力
   - script_templates：脚本模板，可关联工具包或能力

2. 任务中心选择工具
   - 选择“工具箱工具 / 诊断能力 / 脚本模板 / 内联脚本”
   - 根据 source 的参数 Schema 渲染表单
   - 根据风险等级展示确认策略

3. 生成任务定义
   - 保存工具引用、参数默认值、目标配置、调度配置
   - 不复制工具文件或能力实现

4. 触发执行
   - 手动、调度、Agent 推荐均先生成 `task_logs.id`
   - 执行前固化工具快照、目标快照、参数快照

5. 执行网关分发
   - `diagnosis_capability` → `WorkflowEngine.execute_skill()` 或现有诊断执行器
   - `tool_package` → 校验分发状态后执行解压后的 `launch_command`
   - `script_template` / `inline_script` → 脚本执行器

6. 结果沉淀
   - 写 `task_logs.result_json`、`step_logs`、`log_path`
   - 诊断报告引用 `run_id`
   - 案例库/服务记忆引用 `evidence_run_ids_json`
```

#### 1.3.3.1 压缩包工具执行约束

当工具箱分发到 Pod 的文件是压缩包时，例如：

```json
{
  "install_path": "/tmp/diagnostic-tools/k8s_scan/k8s_scan-v2.0.3-linux.tar.gz",
  "launch_command": "/tmp/diagnostic-tools/k8s_scan/k8s_scan-v2.0.3-linux.tar.gz"
}
```

该配置必须被判定为错误。`install_path` 表示归档制品，不能被当作命令执行；任务中心需要执行的是解压后的入口：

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

执行规则：

- 创建任务前校验：`launch_command` 不能指向 `.tar.gz/.tgz/.zip`。
- 如果 `install_path` 是压缩包且未配置 `launch_command`，必须配置 `source_manifest.executable_path`。
- 每次手动/定时触发先创建 `task_logs.id`，注入 `TASK_RUN_ID` 与 `TASK_OUTPUT_DIR`。
- Pod 内输出目录固定为 `/tmp/task-center-runs/{run_id}`，执行完成后拉回 `data/task_runs/{run_id}/artifacts/`。
- 参数来自 `source_manifest.parameters_schema` → `task_definitions.params_json.tool_params` → `task_logs.params_json`，同时以 `${param}` 和 `TOOL_PARAM_<NAME>` 两种方式供工具使用。
- 后台调度不依赖 Web 请求中的 `current_user`，而是按 `task_schedules.user_id` / `task_definitions.created_by` 解析任务所有者并重新校验集群、Namespace 和 Node 执行权限。
- P0 `task_schedules.schedule_type` 固定写入 `interval`；Cron 表达式可以作为 P1 设计草案保留在文档或配置中，但前端不得创建“看似 Cron、实际 86400 秒间隔”的任务。
- 手动点击“立即执行”前也必须调用 `GET /api/tasks/definitions/{id}/preflight` 做任务级预检；任务卡片同时提供独立“预检”按钮，让用户不触发执行也能确认工具包分发状态。该接口内部检查 `tool_package + pod` 分发状态。`/definitions/{id}/run` 与兼容层 `/api/scheduler/tasks/{id}/run` 在创建 `task_logs` 前也必须执行同一预检，未 ready 时避免生成“后台任务没有真正开始”的失败 run。Agent 后续触发任务也应复用同一预检接口。

面向 `k8s_scan` 的 UI/API 契约补充：

- 任务定义保存 `execution_source='tool_package'`、`tool_package_id`、`target` 和 `params.tool_params`；不把压缩包路径写成执行命令。
- 参数页来自 `source_manifest.parameters_schema`，例如 `namespace=default`，运行时渲染为 `./k8s_scan --namespace default --output "${TASK_OUTPUT_DIR}"`。
- 调度页 P0 只保存 `schedule_type='interval'` 与 `interval_seconds`；Cron 只能以禁用态或 P1 说明出现。
- `target.service_name` 是长期稳定目标；预检和执行前解析当前 Ready Pod，并把解析出的 `pod_name` 写入本次运行快照。
- 新建任务向导以“按服务名 / 指定 Pod”结构化表单表达目标；服务名模式通过草稿预检接口检查当前解析 Pod 的工具分发状态。
- 任务卡片展示最近一次任务级预检结果，未分发或 sha256 不一致时可直接打开工具箱分发弹窗。
- 执行完成后的用户入口是“任务中心 → 运行详情 → 运行产物”，下载来源为 `task_logs.result_json.artifacts[]`，本地文件位于 `data/task_runs/{run_id}/artifacts/`。

#### 1.3.4 API 收敛建议

| API | 用途 | 说明 |
|---|---|---|
| `GET /api/tasks/tool-options` | 任务中心工具选择候选 | 聚合 `diagnosis_capabilities`、`tool_packages`、`script_templates`，返回统一 option schema |
| `POST /api/tasks/definitions` | 创建任务定义 | 接收 `execution_source`、工具引用、参数、目标、调度策略 |
| `GET /api/tasks/definitions/{id}/preflight` | 任务执行预检 | 对 `tool_package + pod` 任务检查工具包分发和权限，未 ready 时不创建 run |
| `POST /api/tasks/definitions/{id}/run` | 手动触发 | 生成 `task_logs`，调用统一执行网关 |
| `GET /api/tasks/runs/{run_id}/logs` | 运行详情 | 返回工具快照、目标快照、日志、结果和报告入口 |
| `POST /api/tasks/runs/{run_id}/promote-case` | 沉淀案例 | 将成功诊断结果转为 `diagnosis_cases` 或服务记忆候选 |

`/api/scheduler/*` 的处理策略：

- P0：保留现有前端可用性，但新增闭环功能优先落在 `/api/tasks/*`。
- P1：提供兼容适配层，把 `/api/scheduler/tasks` 映射到 `task_definitions`，把 `/api/scheduler/runs` 映射到 `task_logs`。
- P2：若确认无外部依赖，再归档 `backend/scheduler/*` 的独立表模型。

2026-07-14 落地修订：

- `/api/scheduler/*` 已作为兼容外观保留，不再启动旧 `SchedulerManager`。
- 旧 `POST /api/scheduler/tasks` 兼容创建到 `task_definitions`，不再写 `scheduler_tasks`。
- 旧 `POST /api/scheduler/tasks/{id}/run` 兼容触发 `_execute_task_definition()`，不再写 `scheduler_runs`。
- 旧 `PUT/POST /api/scheduler/tasks/{id}/schedule` 兼容写入 `task_schedules`。
- 字符串型旧 `scheduler_tasks.id` 不自动执行，返回迁移提示；历史迁移需另起计划，避免误跑旧脚本。

#### 1.3.5 前端向导修订

新建任务向导应从“脚本来源”升级为“工具来源”：

1. **选择来源**
   - 工具箱工具（`tool_package`）
   - 诊断能力（`diagnosis_capability`）
   - 脚本模板（`script_template`）
   - 内联脚本（`inline_script`）
2. **选择目标**
   - 服务名优先；可下钻到 Namespace / Pod / Container
   - Pod 重启后，服务级任务应重新解析当前 Pod，而不是固定旧 Pod
3. **参数配置**
   - 使用工具/能力的参数 Schema 渲染
   - 显示 `launch_command` 或 Arthas 命令预览
4. **风险确认**
   - 低风险可自动执行
   - 中风险需要超时、采样范围和输出限制
   - 高风险需要显式确认和审计
5. **调度策略**
   - 仅手动 / 固定间隔；Cron 作为 P1 禁用态展示
   - P0 定时任务不依赖用户本地 port-forward
6. **执行预览**
   - 展示来源、目标、命令预览、输出位置、预计日志记录字段

#### 1.3.6 安全与表设计约束

- 本修订只描述目标架构，不直接执行 SQL。
- 字段新增必须单独走 SQL 审核，列出 backfill、rollback 和兼容读取。
- 大文本输出不堆在主表；优先写 `log_path`，结构化摘要写 `result_json`。
- 工具包执行必须校验 `install_path`、sha256、分发状态、目标命名空间权限。
- 任务定义只保存工具引用；执行记录保存快照，保证历史可审计。
- 删除工具包或禁用能力不能破坏历史；历史依赖 `task_logs.*_snapshot_json` 还原。

## 2. 模块架构

### 2.1 项目结构

```
├── api/
│   ├── task_center.py          # 保留，仅供诊断中心使用
│   └── scheduler.py            # 新增，任务中心专属
├── services/
│   └── scheduler_service.py    # 新增，调度引擎核心逻辑
└── static/js/components/
    └── scheduler.js            # 新增，前端组件
```

### 2.2 API 设计

前缀：`/api/scheduler/`，与 `/api/tasks/`（诊断）零耦合。

**任务管理**

| 方法 | 路径 | 说明 |
|------|------|------|
| GET | `/api/scheduler/tasks` | 任务列表（支持筛选/分页） |
| POST | `/api/scheduler/tasks` | 创建任务（在线脚本 or 上传文件） |
| GET | `/api/scheduler/tasks/<id>` | 任务详情 |
| PUT | `/api/scheduler/tasks/<id>` | 编辑任务 |
| DELETE | `/api/scheduler/tasks/<id>` | 删除任务 |

**执行管理**

| 方法 | 路径 | 说明 |
|------|------|------|
| POST | `/api/scheduler/tasks/<id>/run` | 手动触发执行（单目标） |
| POST | `/api/scheduler/tasks/<id>/run-batch` | 批量执行（按 NS / Pod 列表） |
| POST | `/api/scheduler/logs/<id>/cancel` | 取消执行 |
| GET | `/api/scheduler/logs` | 执行日志列表 |
| GET | `/api/scheduler/logs/<id>` | 执行日志详情（含 stdout/stderr） |
| GET | `/api/scheduler/logs/export` | 导出执行日志（JSON/CSV/TXT） |

**调度管理**

| 方法 | 路径 | 说明 |
|------|------|------|
| GET | `/api/scheduler/schedules` | 调度列表 |
| POST | `/api/scheduler/schedules` | 创建调度（P0 interval；P1 再扩展 cron） |
| PUT | `/api/scheduler/schedules/<id>` | 修改/暂停/恢复 |
| DELETE | `/api/scheduler/schedules/<id>` | 删除调度 |

**文件上传**

| 方法 | 路径 | 说明 |
|------|------|------|
| POST | `/api/scheduler/upload` | 上传脚本/二进制文件 |

### 2.3 模块边界

- **诊断中心** → 继续用 `/api/tasks/`，不动
- **工具箱** → 继续用 `/api/tasks/tool-packages/`，不动
- **任务中心（新）** → 全部走 `/api/scheduler/`
- **告警中心** → 任务失败时通过现有告警模块发通知

## 3. 数据模型

3 张核心表，存于同一 SQLite 数据库。

### 3.1 scheduler_tasks（任务定义）

```sql
CREATE TABLE scheduler_tasks (
    id TEXT PRIMARY KEY,              -- UUID
    name TEXT NOT NULL,               -- 任务名称
    description TEXT,                 -- 说明

    -- 脚本来源
    script_source TEXT NOT NULL,      -- 'inline' | 'upload' | 'path'
    script_body TEXT,                 -- 内联脚本内容（inline 时用）
    script_path TEXT,                 -- 上传文件路径（upload）或 Pod 内绝对路径（path）
    runtime TEXT NOT NULL,            -- 'shell' | 'python' | 'binary'

    -- 执行目标
    target_type TEXT NOT NULL,        -- 'node' | 'pod' | 'pods' | 'namespace'
    target_config TEXT,               -- JSON: {"cluster":"","namespace":"","pod":"","pods":[],"container":""}

    -- 参数
    timeout_seconds INTEGER DEFAULT 300,
    env_vars TEXT,                    -- JSON: {"KEY":"VAL"}
    params_schema TEXT,               -- JSON: 参数定义（模板化时用）

    -- 告警
    alert_on_failure INTEGER DEFAULT 0,  -- 失败时是否告警

    -- 元数据
    status TEXT DEFAULT 'active',     -- 'active' | 'disabled'
    created_by TEXT,
    created_at TEXT,
    updated_at TEXT
);
```

### 3.2 scheduler_logs（早期草案，P0 已收敛）

> 以下 `scheduler_*` 表是早期独立调度模块草案。当前 P0 不新建、不写入这些表；新增执行统一进入 `task_logs`，新增调度统一进入 `task_schedules`。保留本节仅用于理解历史设计来源。

```sql
CREATE TABLE scheduler_logs (
    id TEXT PRIMARY KEY,              -- UUID
    task_id TEXT NOT NULL,            -- FK → scheduler_tasks
    schedule_id TEXT,                 -- FK → scheduler_schedules（手动执行时为 NULL）

    -- 目标快照（执行时锁定）
    target_snapshot TEXT,             -- JSON: 实际执行时的集群/NS/Pod/容器
    connection_id TEXT,               -- 关联连接 ID（Pod 模式时用）

    -- 执行结果
    status TEXT DEFAULT 'pending',    -- 'pending' | 'running' | 'success' | 'failed' | 'cancelled'
    exit_code INTEGER,
    stdout TEXT,
    stderr TEXT,
    duration_ms INTEGER,

    -- 触发信息
    trigger_type TEXT,                -- 'manual' | 'scheduled' | 'retry'

    -- 时间
    started_at TEXT,
    finished_at TEXT,
    created_at TEXT
);
```

### 3.3 scheduler_schedules（早期草案，P0 已收敛）

```sql
CREATE TABLE scheduler_schedules (
    id TEXT PRIMARY KEY,              -- UUID
    task_id TEXT NOT NULL,            -- FK → scheduler_tasks
    name TEXT,                        -- 调度名称

    -- 调度类型
    schedule_type TEXT NOT NULL,      -- P0 固定为 'interval'；P1 可扩展 'cron'
    cron_expr TEXT,                   -- P1 Cron 表达式草案（P0 不执行）
    interval_seconds INTEGER,         -- P0 间隔秒数（如 300）

    -- 状态
    status TEXT DEFAULT 'active',     -- 'active' | 'paused'
    last_run_at TEXT,
    next_run_at TEXT,

    -- 元数据
    created_by TEXT,
    created_at TEXT,
    updated_at TEXT
);
```

**设计要点**：

1. **批量执行 = 多条 log 记录**：一次"按 Namespace 批量"执行，每个 Pod 产生独立 log，可单独查看/取消
2. **target_config 是灵活 JSON**：不同 target_type 填不同字段，避免多列稀疏
3. **script_source 三种模式**：inline（在线编写）、upload（上传文件）、path（引用已分发工具路径）
4. **env_vars 支持环境变量注入**：脚本执行时传入

## 4. 调度引擎

### 4.1 架构

```
┌─────────────────────────────────────────────────────┐
│              scheduler_service.py                     │
├─────────────────────────────────────────────────────┤
│                                                       │
│  ┌──────────────┐     ┌──────────────────────────┐   │
│  │ SchedulerLoop│     │     TaskExecutor          │   │
│  │ (后台线程)    │     │     (执行引擎)            │   │
│  │              │     │                          │   │
│  │ 每 30s 检查  │────▶│ Node 模式:               │   │
│  │ next_run_at  │     │   subprocess.Popen()     │   │
│  │ 到期的调度   │     │   本机执行脚本/二进制     │   │
│  │              │     │                          │   │
│  │ P0 固定间隔  │     │ Pod 模式:                │   │
│  │ 计算下次时间 │     │   kubectl exec 执行      │   │
│  │ Cron 为 P1   │     │   单Pod / 批量 / NS全量  │   │
│  └──────────────┘     │                          │   │
│                       │ 批量执行:                 │   │
│  ┌──────────────┐     │   列出目标 Pod 列表      │   │
│  │ CronParser   │     │   每 Pod 创建一条 run    │   │
│  │ P1 croniter  │     │   并行执行(ThreadPool)   │   │
│  └──────────────┘     └──────────────────────────┘   │
│                                                       │
│  ┌──────────────────────────────────────────────┐    │
│  │ AlertBridge (告警桥接)                        │    │
│  │ 执行失败 → 调用现有告警中心 API 发送通知      │    │
│  └──────────────────────────────────────────────┘    │
└─────────────────────────────────────────────────────┘
```

### 4.2 关键技术选型

| 决策 | 选择 | 理由 |
|------|------|------|
| Cron 解析库 | `croniter`（P1） | Python 生态成熟；P0 不引入，避免额外依赖和伪执行 |
| 调度循环间隔 | 30 秒 | 平衡精度与负载，Cron 最细粒度通常为分钟级 |
| Node 执行方式 | `subprocess.Popen` | 非阻塞，支持超时 kill，捕获 stdout/stderr |
| Pod 执行方式 | `kubectl exec` | 复用现有 KubectlExecutor 基础能力 |
| 批量并发度 | `ThreadPoolExecutor(max_workers=5)` | 避免大量并发 kubectl 导致 API Server 压力 |
| 超时处理 | `subprocess + timeout` | Node: Popen timeout; Pod: 后台线程跟踪 |
| 失败告警 | 桥接现有告警模块 | 不自建通知通道，复用 `/api/alerts/` |

### 4.3 调度循环伪代码

```python
def scheduler_loop():
    while True:
        now = datetime.utcnow()
        due = db.query("SELECT * FROM task_schedules WHERE status='active' AND next_run_at <= ?", now)
        for schedule in due:
            task = db.get_task(schedule.task_id)
            if task.status != 'active':
                continue
            schedule.last_triggered_at = now
            schedule.next_run_at = now + timedelta(seconds=schedule.interval_seconds)
            preflight = task_execution_gateway.preflight(task, user_id=schedule.user_id)
            schedule.last_resolved_target_json = preflight.resolved_target
            if not preflight.can_run:
                schedule.last_warning_code = preflight.status
                schedule.last_warning_message = preflight.message
                schedule.consecutive_skip_count += 1
                db.update_schedule(schedule)
                continue
            run = task_execution_gateway.start_definition(
                task,
                user_id=schedule.user_id,
                execution_mode='scheduled',
                idempotency_key=f"schedule:{schedule.id}:{now.isoformat()}",
            )
            schedule.last_run_id = run.id
            schedule.last_warning_code = None
            schedule.last_warning_message = None
            schedule.consecutive_skip_count = 0
            db.update_schedule(schedule)
        sleep(30)
```

### 4.4 执行流程

**Node 模式**：
1. 创建 scheduler_log 记录（status=pending）
2. `subprocess.Popen(script, env=env_vars, stdout=PIPE, stderr=PIPE)`
3. 更新 status=running, started_at
4. 等待完成或超时 kill
5. 记录 exit_code, stdout, stderr, duration_ms
6. status=success/failed
7. 如果 failed 且 task.alert_on_failure → 调用告警 API

**Pod 模式（单 Pod）**：
1. 创建 scheduler_log 记录
2. `kubectl exec {pod} -- {script}` （通过 KubectlExecutor）
3. 同 Node 模式步骤 3-7

**批量模式（按 NS / Pod 列表）**：
1. 列出目标 Pod 列表
2. 为每个 Pod 创建独立的 scheduler_log 记录
3. `ThreadPoolExecutor(max_workers=5)` 并行执行
4. 每条 log 独立记录结果

## 5. 前端设计

### 5.1 导航

侧边栏"任务"分组下，仅一个入口"📦 任务中心"。

### 5.2 四个子面板

| 面板 | 图标 | 核心内容 |
|------|------|---------|
| 任务列表 | 📋 | 卡片式任务列表，名称+类型标签+调度状态+上次执行结果 |
| 调度管理 | ⏱ | 调度列表，固定间隔配置，暂停/恢复；Cron 为 P1 |
| 执行日志 | 📊 | 表格式日志，展开行显示 stdout/stderr |
| 脚本库 | 📁 | 可复用脚本模板，在线编写/上传文件 |

### 5.3 任务卡片设计

每张任务卡片包含：
- **标题行**：任务名 + 运行时标签(SHELL/PYTHON/BINARY) + 执行目标标签(NODE/POD/批量) + 调度标签(间隔/Cron P1)
- **状态**：上次执行结果（成功/失败/无记录）
- **描述**：一行任务说明
- **操作按钮**：立即执行 / 编辑 / 查看记录

### 5.4 任务创建流程（3 步向导）

**Step 1 — 基本信息 + 执行目标**：
- 任务名称（必填）
- 说明
- 运行时：Shell / Python / Binary
- 执行目标：Node 本机 / 指定 Pod / 批量 Pod / 按 Namespace
- 超时时间（1~3600 秒）

**Step 2 — 脚本配置**：
- 脚本来源：在线编写 / 上传文件 / 工具路径
- 在线编写 → 代码编辑器
- 上传文件 → 文件选择器（.sh/.py/二进制）
- 工具路径 → 输入框（引用工具箱已分发的路径）
- 环境变量：键值对列表，可动态添加

**Step 3 — 调度设置**：
- 执行方式：固定间隔 / 仅手动；Cron 定时以 P1 禁用态展示
- Cron 模式 → P1 再接入表达式输入、快捷按钮和下次执行预览；P0 不创建 Cron 调度
- 间隔模式 → 秒数输入
- 失败告警：开关

### 5.5 执行日志表

| 列 | 说明 |
|------|------|
| 任务名 | 关联 scheduler_tasks.name |
| 目标 | Node / pod-name / 批量(N个Pod) |
| 触发 | 手动 / 间隔调度 / 重试（Cron P1） |
| 状态 | pending → running → success/failed/cancelled |
| 耗时 | duration_ms 格式化为 "12s" / "2m30s" |
| 时间 | started_at |

展开行：stdout / stderr / 退出码 / 连接快照

筛选：按任务名 / 按状态 / 按时间范围

导出：JSON / CSV / TXT（单条或批量勾选）

## 6. 告警联动

任务创建时可开启"失败告警"开关（`alert_on_failure` 字段）。

执行失败时：
1. 后端检测 `task.alert_on_failure == 1`
2. 调用现有 `/api/alerts/` 接口创建告警记录
3. 告警内容包含：任务名、目标、错误摘要、时间、快速跳转链接
4. 侧边栏"🔔 告警中心"中展示

## 7. 依赖

- `croniter` — P1 Cron 表达式解析候选（P0 不加入 requirements.txt）
- 现有 `KubectlExecutor` — Pod 内命令执行
- 现有告警模块 — 失败通知
