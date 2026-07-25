# 工具管理说明

工具管理用于维护可分发到 Pod 的诊断工具包，例如 Arthas、async-profiler、jattach 以及业务诊断二进制工具。

## 权威对象与表边界

工具箱是聚合管理页面，不等于每个页签都需要一张独立表。任务中心和 Agent 只通过以下权威对象选择执行来源：

| 页面分组 | 权威表 | `execution_source` | 说明 |
| --- | --- | --- | --- |
| 二进制/离线工具 | `tool_packages` + `tool_package_artifacts` | `tool_package` | 主表管理逻辑版本，artifact 表管理 sha256、平台、安装路径和启动入口 |
| Python/Shell 脚本 | `script_templates` | `script_template` | 只保存真实可执行脚本和参数 Schema |
| Arthas/JVM 快捷诊断 | `diagnosis_capabilities` | `diagnosis_capability` | `category='quick'` 生成快捷操作视图，不复制命令 |
| AI 一次性脚本 | 不入工具箱 | `inline_script` | 人工确认后仅保存到任务定义或运行快照 |

分发历史只使用 `tool_package_distributions`。以下旧表从最终 Schema、路由和前端数据源中直接删除：

- `script_tools`：与 `script_templates` 重复。
- `quick_actions`：与 `diagnosis_capabilities(category='quick')` 重复。
- `tool_distributions`：与 `tool_package_distributions` 重复，且缺少工具包 sha256 复验语义。

本系统是新开发系统，不设计旧表数据迁移、兼容读取、兼容视图或双写。开发数据库如已存在这些试验表，实施时直接重建 Schema；本文件不包含立即执行的删表 SQL。

## 工具版本与任务固定规则

- `tool_packages.tool_key` 表示稳定工具身份，`version` 表示逻辑工具版本，唯一约束为 `(tool_key, version)`。
- `tool_package_artifacts` 保存版本下的系统/架构制品；文件、sha256、安装路径和启动入口不再放在 `tool_packages` 或 `artifacts_json`。
- 上传、目录同步或手工登记新版本时创建新的 `tool_packages.id`；同一版本可新增此前不存在的 artifact，但已存在 artifact 不得覆盖文件、sha256、安装路径或入口。
- 任务定义固定 `package_id + artifact_id + source_snapshot_json`；工具箱出现新版本或新 artifact 时只展示“可升级/可切换”，不会让已有任务静默变化。
- 用户确认升级任务后，更新原 `task_definitions.id` 的来源引用和快照，重新执行参数与分发预检；原运行历史保持不变。
- 工具版本被撤销时状态改为 `revoked`，新运行被阻断，但历史产物和运行快照仍可查看。

## 本地目录规划

- 统一根目录：`tools/tool-packages/`
- 参考工具同步目录：`tools/tool-packages/catalog/<tool_name>/<system>/`
- 通用参考工具目录：`tools/tool-packages/catalog/<tool_name>/`
- 预置诊断工具目录：`tools/tool-packages/diagnostic/<tool_slug>/<system>/`
- 临时源码上传目录：`tools/tool-packages/source_uploads/`

目录名保持稳定，不带版本号；文件名可以携带版本号。例如：

```text
tools/tool-packages/diagnostic/k8s_scan/linux/k8s_scan-v2.0.3-linux.tar.gz
tools/tool-packages/diagnostic/redis_scan/windows/redis_scan-V2.1.11-windows.tar.gz
tools/tool-packages/catalog/arthas-boot/arthas-boot.jar
tools/tool-packages/catalog/async-profiler/linux-x64/async-profiler-2.10-linux-x64.tar.gz
tools/tool-packages/catalog/jattach/linux-arm64/jattach-linux-arm64
```

分发到 Pod 时也遵循同样规则，目录不带版本，文件名保留版本：

```text
/tmp/diagnostic-tools/k8s_scan/k8s_scan-v2.0.3-linux.tar.gz
```

## 工具元数据

- `tool_packages`：只保存工具名、逻辑版本、描述、类型、版本级参数/证据 Schema 和生命周期状态。
- `tool_package_artifacts`：每个系统/架构对应一个不可变 artifact，保存 `artifact_key/os/arch/file_path/file_size/sha256/install_path/archive_type/extract_dir/executable_path/launch_command`。
- `usage_markdown`：工具使用方法或排障 runbook。
- `install_path`：分发到 Pod 内的目标制品路径，必须是安全的绝对路径；如果是 `.tar.gz/.tgz/.zip`，它只是归档包，不是执行入口。
- `launch_command`：工具常用启动命令，必须指向解压后的入口或相对入口，不能直接指向压缩包。
- `source_manifest.parameters_schema`：任务中心向导渲染工具参数的 JSON Schema。
- `source_manifest.extract_dir`：压缩包在 Pod 内的解压目录，例如 `/tmp/diagnostic-tools/k8s_scan/current`。
- `source_manifest.executable_path`：解压后的主入口，例如 `/tmp/diagnostic-tools/k8s_scan/current/k8s_scan`。
- `source_manifest.output_dir`：运行输出目录占位符，默认 `${TASK_OUTPUT_DIR}`。

## 压缩包工具配置规范

如果工具分发到 Pod 后是压缩包，`launch_command` 不能写成压缩包路径。下面这种配置是错误的：

```json
{
  "install_path": "/tmp/diagnostic-tools/k8s_scan/k8s_scan-v2.0.3-linux.tar.gz",
  "launch_command": "/tmp/diagnostic-tools/k8s_scan/k8s_scan-v2.0.3-linux.tar.gz"
}
```

原因是 `.tar.gz` 只是制品，不是可执行入口。任务中心应保存“制品在哪里”和“解压后怎么执行”两层语义：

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

执行入口规则：

- `install_path/archive_path` 只表示工具箱已经分发到 Pod 的原始制品。
- `extract_dir` 表示任务执行前的解压目录，默认可使用 `{install_dir}/current`。
- `executable_path` 表示解压后的入口文件，用于 `chmod +x` 和兜底执行。
- `launch_command` 表示最终命令，必须是相对 `extract_dir` 的入口或解压后的绝对入口。
- 如果 `launch_command` 直接指向 `.tar.gz/.tgz/.zip`，创建任务和执行阶段都应拒绝。

## 工具包执行契约

以 `k8s_scan-v2.0.3` 为例，分发到 Pod 的文件是：

```text
/tmp/diagnostic-tools/k8s_scan/k8s_scan-v2.0.3-linux.tar.gz
```

任务中心执行时不会把这个 `.tar.gz` 当命令运行，而是按以下顺序处理：

1. 校验该压缩包已经由工具箱分发到目标 Pod，且 sha256 与本地制品一致。
2. 解压到 `/tmp/diagnostic-tools/k8s_scan/current`。
3. 导出 `TASK_RUN_ID`、`TASK_OUTPUT_DIR`、`TOOL_INSTALL_PATH`、`TOOL_EXTRACT_DIR` 和 `TOOL_PARAM_*`。
4. 在解压目录中执行 `launch_command`，例如：

```bash
./k8s_scan --namespace ${namespace:-default} --output "${TASK_OUTPUT_DIR}"
```

规则：

- `launch_command` 只能描述“怎么运行工具”，不能描述“工具包在哪里”。
- `${param}` 和 `${param:-default}` 来自任务向导提交的 `tool_params`。
- `${TASK_OUTPUT_DIR}` 是系统变量，运行时由任务中心注入，不需要用户填写。
- 如果工具包内存在多级目录，`launch_command` 应写成相对解压目录的真实入口，例如 `./bin/k8s_scan ...`。

## 参数、调度与下载闭环

以 `k8s_scan-v2.0.3` 为例，任务中心页面和 API 必须把“工具包制品”和“执行入口”拆开展示与保存：

```json
{
  "execution_source": "tool_package",
  "tool_package_id": 12,
  "execution_mode": "pod",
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

该任务真正执行时，`/tmp/diagnostic-tools/k8s_scan/k8s_scan-v2.0.3-linux.tar.gz` 只用于校验和解压；命令预览与最终执行都应显示解压后的入口：

```bash
cd /tmp/diagnostic-tools/k8s_scan/current
./k8s_scan --namespace default --output "${TASK_OUTPUT_DIR}"
```

参数设置：

- 工具参数统一由 `source_manifest.parameters_schema` 描述，任务向导按 Schema 渲染表单。
- 用户提交值写入 `task_definitions.params_json.tool_params`，每次执行再固化到 `task_logs.params_json`。
- 后端只替换 `launch_command` 中的 `${param}` / `${param:-default}`，同时导出 `TOOL_PARAM_<NAME>` 环境变量。
- `TASK_RUN_ID`、`TASK_OUTPUT_DIR`、`cluster_name`、`namespace`、`service_name`、`pod_name` 属于任务目标上下文，不要求用户重复填写。

定时执行：

- 调度配置归属 `task_schedules`；P0 后端已落地固定间隔 `interval_seconds`，Cron 只作为 P1 规划项，不在 P0 伪装成可执行 Cron。
- 页面只开放“手动执行 / 固定间隔”两种可运行选项；固定间隔保存示例为 `{"schedule_type":"interval","interval_seconds":3600,"enabled":true}`。
- 每次调度触发都会新建独立 `task_logs.id`，并注入新的 `TASK_OUTPUT_DIR`。
- 后台调度线程不依赖浏览器会话 `current_user`，而是按 `task_schedules.user_id` / `task_definitions.created_by` 解析任务所有者身份并重新做集群、Namespace、Node 执行权限校验。
- 服务名任务每次触发前会重新解析当前可用 Pod，优先读取 Kubernetes Service selector，再回退常见 `app.kubernetes.io/name/app/k8s-app` 标签，避免 Pod 重启后继续绑定旧 Pod。
- 如果新 Pod 没有对应工具包分发记录，P0 阻断本次执行并引导用户去工具箱分发；手动执行返回 `409`，定时执行记录 warning 并推进下次触发时间，不创建“任务其实没开始”的失败 run；P1 按下述策略接入受控自动补分发。

受控自动补分发（P1）：

- 自动补分发仍属于工具箱能力。任务中心、调度器和 Agent 只能调用统一 `ToolDistributionGateway`，不能各自实现 `kubectl cp`。
- 任务策略复用 `task_definitions.params_json.distribution_policy`，支持 `manual / auto_on_missing / auto_repair`；默认 `manual`，不新增数据库字段。
- `auto_on_missing` 只处理服务滚动后新 Pod 没有分发记录的情况，不覆盖 sha256 不一致的文件；`auto_repair` 才允许重新分发版本不一致制品，并要求管理员或显式授权。
- 网关接收显式 `user_id`，不能依赖 Flask `current_user`，从而支持后台调度和 Agent 受控调用；权限仍按任务所有者的集群、Namespace 权限校验。
- 网关必须复用工具箱的制品选择、安装路径校验、复制、Pod 内 sha256 校验、`tool_package_distributions` 历史和审计日志。
- 自动动作发生在创建 `task_logs.id` 之前；失败只形成分发失败记录和可恢复状态，不形成任务失败 run。
- 同一 `artifact_id + target + install_path + sha256` 的并发请求必须幂等，避免定时任务和 Agent 同时重复复制。
- 成功补分发的 `distribution_id/artifact_id/target/sha256_match/policy_mode` 固化到后续 `task_logs.params_json.distribution_resolution`，便于运行详情、报告和 Agent Evidence 解释“为何该次运行可以开始”。

手动执行：

- 任务列表点击“立即执行”前，会对 `tool_package + pod` 任务调用 `GET /api/tasks/definitions/{task_id}/preflight` 做任务级预检；该接口内部复用工具包分发状态检查。
- `tool_package + pod` 任务卡片提供独立“预检”按钮，用户可在不触发执行、不创建 run 的情况下确认工具包是否已分发。
- 任务卡片会保留最近一次预检结果，直接显示“工具包已分发”“未分发”“sha256 不一致”等状态，并在未就绪时提供“去工具箱分发”入口。
- 新建任务向导支持“按服务名”目标，填写 `cluster_name/namespace/service_name/container` 后可调用草稿预检；后端不创建任务、不创建 run，只解析当前 Pod 并检查分发状态。
- 服务目标只使用同名 Kubernetes Service 的真实 `spec.selector`，从 Ready + Running 且未删除的 Pod 中按创建时间升序选择一个；不得使用猜测性 label 回退或选择非 Ready Pod。
- 预检返回 Service UID、Pod UID 和选择策略；创建 run 前必须复验 Pod UID，目标漂移时重新预检一次，仍不稳定则返回 `target_churn`。
- `/api/tasks/definitions/{id}/run` 和兼容层 `/api/scheduler/tasks/{id}/run` 也会在创建 `task_logs` 前复用同一预检，避免 API 直接调用绕过前端。
- 如果工具包未分发、sha256 不一致或检查失败，手动运行不会创建“任务其实没开始”的失败 run。
- 阻断后复用工具箱分发弹窗，携带 `cluster/namespace/pod/container/install_path`，让用户直接补齐分发后再执行。
- P1 在任务向导增加“工具就绪策略”：默认“未就绪时暂停”，服务定时任务可选“新 Pod 缺失时自动分发”，管理员可选“缺失或版本不一致时自动修复”。自动流程必须显示“解析服务 → 分发工具 → 校验 → 执行”进度，不允许静默后台覆盖。

产物下载：

- Pod 内运行目录：`/tmp/task-center-runs/{run_id}`。
- 本地归档目录：`data/task_runs/{run_id}/artifacts/`。
- 产物索引写入 `task_logs.result_json.artifacts[]`，下载接口按 `task_logs.user_id` / admin 校验权限。
- 页面和 Agent 统一使用 `GET /api/tasks/runs/{run_id}/artifacts` 查看清单，用 `GET /api/tasks/runs/{run_id}/artifacts/{output_id}/download` 下载。
- 用户入口是“任务中心 → 运行详情 → 运行产物”；工具只需把 HTML/JSON/压缩包写入 `TASK_OUTPUT_DIR`，不需要知道本地归档路径。

## 运行产物归属

工具运行结果先写入 Pod 内本次运行目录：

```text
/tmp/task-center-runs/{run_id}
```

闭环目标是由后端在执行完成后拉回到本地：

```text
data/task_runs/{run_id}/artifacts/
```

归属规则：

- 权威归属是 `task_logs.id/run_id + user_id`，不是 Pod 名称；Pod 重启不影响历史下载。
- stdout/stderr 摘要写入 `task_logs.result_json`，大文本日志写入 `task_logs.log_path`。
- 文件清单写入 `task_logs.result_json.artifacts[]`，包含 `output_id/name/size/sha256/pod_path/local_path/download_url`；`output_id` 是运行产物标识，不等于 `tool_artifact_id`。
- 页面和 Agent 统一通过 `GET /api/tasks/runs/{run_id}/artifacts` 查看清单，通过 `GET /api/tasks/runs/{run_id}/artifacts/{output_id}/download` 下载。
- P0 不恢复 `task_artifacts` 空壳表；产物索引优先放在 `result_json`，后续确有检索需求再评估独立表。

## 多系统分发

任务向导和工具箱分发弹窗展示 artifact 选择器，选项来自 `tool_package_artifacts`。后端可以根据目标 Pod 所在 Node 的 `kubernetes.io/os`、`kubernetes.io/arch` 推荐唯一兼容 artifact，但最终必须提交并持久化明确的 `artifact_id`。

- 平台通过 Pod `spec.nodeName` 查询 Node 标准标签，需要只读 `nodes/get` RBAC；不执行容器内 `uname`，也不从文件名猜测架构。
- 不允许按 `linux`、列表顺序或“任意可用文件”静默回退。
- `os='any', arch='any'` 的通用 artifact 只有在制品明确登记为通用时才可推荐。
- 任务固定 artifact 后，服务 Pod 滚动到不兼容架构时返回 `artifact_incompatible`，不自动切换；用户确认后更新原任务的 artifact 引用和快照。
- 工具箱分发历史只按 `artifact_id` 匹配，不能把同 package 的其他 artifact 分发记录当作已就绪。

## 预置诊断工具

当前预置诊断工具已放在 `tools/tool-packages/diagnostic/`，目录名不带版本：

- `k8s_scan`
- `redis_scan`
- `form_load_statistics`
- `error_log_statistics`
- `dm_log_analyzer`
- `diag_flow`
- `log_search`
- `log_statistics`
- `sy_profiler`
- `db_stress`

这些工具启动时会自动注册 `tool_packages + tool_package_artifacts`。后续新增制品仍通过系统后台添加：新版本创建新的 package；同版本只允许新增新 `artifact_key`，已存在 artifact 内容变化必须创建新版本，不执行“合并后覆盖”。
