# Arthas 诊断、性能采集与工具分发验收

适用于 [MVP 诊断执行链](../MVP_ARCHITECTURE.md) 中的 Arthas 命令执行器、任务中心绑定的 CPU 采集和工具分发网关。保留现有权限、确认及审计边界。本文不改变数据库、部署模式或集群 RBAC。

## 线程死锁的验收步骤

1. 在授权测试环境选择允许诊断的 Java Pod。记录集群、命名空间、Pod UID、容器和当前 JVM PID。确认目标容器可以读取 `/proc/net/tcp*`、Java 进程的 `comm`、`fd` 和 `stat`，并提供 sh、awk、ls、grep 和 cat。无法核实监听进程时应停止诊断。
2. 在持久化诊断计划里选择 `thread-concurrency-role` 的 `thread_dump`。用已认证的 MCP 身份提交 `session_id` 和 `action_id`，先收到 `needs_confirmation`，人工核对目标后对同一动作提交 `confirmed=true`。直接携带确认位、替换目标或自定义命令均不得启动新采集。
3. 沿同一 `run_id` 检查任务状态和证据。执行成功应有 HTML 和当前任务目录中的 `threads.json`。首次登记和恢复都要从原始线程重新计算并比对事实。删除或篡改事实的模拟用例应使恢复失败。
4. 用线程互相等待的样本验证 `thread_dump_facts`。只有 `headline_deadlock_count` 至少为 1 才支持死锁假设。阻塞数高、`thread -b` 的输出和未解析的等待边均不能单独证明死锁。若存在未解析的等待边，零环也不能排除死锁。
5. 处置后重新发起独立采集，核对目标身份、等待环、阻塞数和业务延迟。记录两次 run 及处置动作。当前版本需要人工判定恢复，未自动执行修复或关闭事件。

## 连接中断与并发验收

- 在测试环境中断本地端口转发。并发探活只应重建一条转发。重建前后核对 Pod UID、监听 Java PID 和进程启动时钟值。任何一项变化均应拒绝复用，重新选择并确认目标。已发出的诊断命令不会自动重放。
- 在两个会话用不同连接对同一个 Pod 发起采样。后到的任务应返回 `sampling_busy`，另一 Pod 可同时运行。按集群、命名空间与 Pod 互斥，同一 Pod 的不同容器不能同时主动采样。进程内协调配合数据库占用记录，重启后未核实的远端采样仍会阻止重采。部署仍限定单实例。已发现外部 profiler 运行时不得自动停止它。
- 取消和超时均为协作式。超时阈值为 120 秒与三倍采样时长中的较大值。等待进行中的命令返回，在工作线程完成清理前保留互斥。人工取消后采样任务为 `stopped`，超时为 `failed`，两者均不得发布成功证据。若远端仍有采样，先核对发起人和状态再人工处理。
- 本地回归可运行 `python -m pytest -q tests/test_sampling_lifecycle.py tests/test_cpu_profiler_confirmation.py tests/test_profiler_cpu_facts_sidecar.py`。测试使用模拟 Kubernetes 和 Arthas 响应，真实集群还需验证容器工具、权限、转发和目标 Arthas 版本返回的线程字段。

## 值班排查

| 症状 | 先核对 | 后续处理 |
|---|---|---|
| Arthas HTTP 返回成功但命令失败 | 查看 `body.results` 内所有 `type=status` 的 `statusCode` 及消息 | 非零状态使同步命令和异步拉取结果失败，检查实际命令参数和目标 JVM。批量执行仍按原有失败策略处理 |
| CPU 采集完成但报告没有热点 | 先看任务中心 run 的 `artifact_refs`，再查折叠栈解析结果 | 检查文件是否属于当前 run，原始文件和事实文件是否齐全、有非零大小及 SHA256。解析损坏时保留 corrupt 信息，不能据此确认热点 |
| 工具分发失败 | 查看 `pod_check_status`、`local_sha256`、`pod_sha256` 和分发历史 | 先排查平台匹配、容器权限、磁盘和 `sha256sum` 可用性，再确认登记的制品内容。核对无误后重新分发 |
| 已有分发历史但执行被拦截 | 检查同名 Pod 是否发生重建、容器和安装路径是否一致 | 任务执行网关在创建 run 前对目标文件进行实时校验。旧记录无法代替当前文件 |

## 执行约束

- Arthas 客户端保留多行响应中的命令状态和结果。CPU 专项计划的 `hypothesis-cpu` 只能由 CPU 采样中可识别的业务热点支持。方法自耗时占比至少 20%，排除已识别的 JVM 内部帧和原生库。单次热点观测仍需结合现场证据诊断。
- 绑定 run 的采集只接收支持格式的非空文件。任务中心索引文件时计算大小和 SHA256，有上游摘要时要求一致。启动恢复时检查路径归属、后缀、文件和大小。缺失或无效的主文件不能生成成功结果。只有采集侧提供过独立摘要时才能据此发现内容变更。
- 单次、批量及原工具包分发路由复用 `ToolDistributionGateway`。先校验命名空间权限，再按现有平台探测结果核对架构相关制品，固定制品 ID 也要核对。对已登记摘要的制品先比对本地文件。同一进程内按目标容器和安装路径串行处理。
- 文件先传到安装路径旁的随机临时文件。远端摘要不一致最多额外重传三次，缺少有效摘要直接失败。校验通过后再重命名、解包或赋权。传输校验失败不替换目标。解包和赋权位于重命名之后，失败后需检查目标目录，当前不提供目录级事务回滚。

## 复验方法

从项目根目录运行，使用已安装依赖的 Python 环境。

```powershell
python tests/smoke_diagnostics_runtime.py
python -m pytest -q tests/test_arthas_executor.py tests/test_tool_distribution_gateway.py tests/test_task_center_toolchain.py tests/test_cpu_profiler_confirmation.py tests/test_profiler_cpu_facts_sidecar.py tests/test_correlation_analyzer.py
```

独立冒烟脚本在临时目录内创建空数据库和随机凭据，启动真实 Flask 应用及运行时，绑定回环随机端口。脚本通过 HTTP 检查健康状态、登录、工具目录和分发接口，模拟 Pod 文件操作，核对摘要一致与不一致时的安装次数和落库状态。脚本结束时关闭 HTTP 服务并清理临时目录。

真实集群验收应另选授权的测试命名空间，验证容器内平台探测、临时文件复制和重命名、Arthas 附加、一次受确认的 CPU 采样、实际折叠栈下载及报告中的 run 引用。
