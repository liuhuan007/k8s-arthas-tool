# 任务中心与执行记录

**任务列表**维护可执行定义，**调度管理**决定何时触发，**执行记录**回答某次动作实际发生了什么。临时采样可直接从连接工作台发起。发生超时或重复提交疑虑时，先找原执行记录。

## 1. 一次执行如何追溯

| 对象 | 标识 | 用途 |
|---|---|---|
| 任务定义 | 定义 ID | 记录执行来源、参数和目标选择规则，修改后核对下次执行 |
| 单次运行 | `run_id`、`task_logs.id` | 查执行人、目标、状态、日志与产物 |
| 批次 | `batch_id` | 查展开后的目标、逐项结果和汇总 |
| 采样任务 | `profiler_tasks.id` | 查采样状态、占用、恢复与工件 |
| 调查或 Agent 会话 | `session_id` | 回看问题、动作确认、证据引用和报告版本 |

定义 ID 与运行 ID 分开保存。采样记录存在关联运行时使用明确关联。不能用名称相同、时间接近或当前焦点推断归属。字段见[数据模型](06-data-model.md)。

## 2. 任务生命周期

1. **解析来源**　明确工具包、脚本、诊断能力或已发布工作流。按[工具管理](../tool-management.md)核对版本与参数。
2. **展开目标**　显示集群、命名空间和目标清单。执行时重新检查授权、实例身份、依赖和风险确认。预览不保留执行资格。
3. **提交与调度**　记录本次运行的来源和目标。执行过程可查进度、输出和错误。浏览器超时后先按运行编号查询。
4. **检查结果**　逐目标核对终态和工件。日志可读、命令返回、文件存在都不足以单独判定成功。
5. **交给分析**　只提交可验证的证据。证据投递失败时先核对原运行和已有产物，区分重新投递与重新执行。

## 3. 采样状态与恢复

| 观察到的情况 | 处理 |
|---|---|
| `pending` | 尚未开始，确认目标与采样预算 |
| `starting` / `running` | 已进入准备或执行。公开状态可统一显示 running，按原任务查询 |
| `sampling_busy` | 同一 Pod 已有占用，查原任务，不通过新连接绕开 |
| `sampling_recovery_required` 或 `recovery_required` | 原执行归属或远端状态待核实，进入采样历史 |
| 已请求停止 | 等待后台清理和终态，不能立刻重采 |
| `completed` | 通过权限、路径和内容校验后交付工件 |
| `failed` / `stopped` | 保留原因与日志，不能发布为成功证据 |

[采样服务](../../services/profiler_service.py)在进程内协调执行，[恢复模块](../../services/profiler_recovery.py)通过数据库记录占用与发起尝试。不同容器可共享监控读取，主动采样仍按 Pod 排他。持久化占用不代表支持多实例部署。

服务中断后，先区分尚未下发的准备动作和可能已下发的采样。后者需要按[人工核对流程](../plans/2026-12-28-arthas-reliability-verification.md)检查当前目标和远端状态。状态未知时保留占用。确认已空闲后按原尝试结案，不能把中断改写为有成功证据的任务。

## 4. 批量执行

在 [批次接口](../../api/task_batch.py) 中先预览目标，再创建批次。每个目标保留独立结果。部分成功时，先按目标查看失败原因和已完成动作，再决定重试范围。取消未完成项不会撤销已完成的外部动作。

聚合视图用于对比目标，不用于覆盖原始记录。重算只刷新汇总。账号授权改变后再次读取和导出时应核实可见范围。批量契约与调度边界见[批量方案](../plans/2026-11-07-k8s-remote-operations-implementation-plan.md)。

## 5. 接口定位

以下路径相对 `/api/tasks`。请求字段与授权检查见[任务蓝图](../../api/task_center.py)。

| 使用场景 | 入口 |
|---|---|
| 运行定义 | `POST /definitions/<task_id>/run` |
| 查执行和日志 | `GET /runs`、`GET /runs/<run_id>/logs` |
| 查工件 | `GET /runs/<run_id>/artifacts` |
| 重新投递证据 | `POST /runs/<run_id>/evidence/redrive` |
| 批量预览与提交 | `POST /targets/preview`、`POST /batches` |
| 进度与逐项结果 | `GET /batches/<batch_id>/progress`、`GET /batches/<batch_id>/results` |
| 取消或重试 | `POST /batches/<batch_id>/cancel`、`POST /batches/<batch_id>/retry` |

采样入口另见 [Profiler API](../../api/profiler.py) 和 [工作台路由](../../server.py)。验收优先检查[采样生命周期](../../tests/test_sampling_lifecycle.py)、[工件访问](../../tests/test_profiler_access.py)和[批次契约](../../tests/test_batch_contract_regression.py)。
