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

## JVM 性能证据

通过 kubectl 读取测试 Pod 已有 Arthas 的 `jvm` 结果，核对三个 G1 收集器的汇总及线程、死锁字段。JVM 累计收集耗时、GC 日志暂停 P95 和监控窗口 GC 占比各有时间范围，不能相互替代。任一收集器的计数或耗时不完整时，省略对应汇总值，保留其他完整字段。见[解析测试](../../tests/test_evidence_parsers_arthas_json.py)。

## 时间线复盘

- 通过 kubectl 读取测试 Pod 的阶段，经异常检测器和证据中心转换为告警事件，在隔离会话验证时间线。告警现场可依赖外层事件完成状态。受管任务缺少证据状态时不能据此认定成功。
- [浏览器回归](../../e2e-test/interaction-regression.js)用 27 条记录验证展开早期事件、筛选异常、追溯补采依据和查看原报告。回看过程不提交执行请求。

## 从证据缺口返回计划

- [后端补采回归](../../tests/test_agent_plan_api.py)验证五项失败中只重试指定一项、旧序号不可重放、死锁证据改变优先顺序，以及接口结果和重试事件保留相同的选择依据。混合 Pod UID 不得产生推荐项。
- [补采排序](../../tests/test_intelligent_diagnosis_workbench.py)覆盖死锁、GC 工作线程、业务线程、执行失败、重复任务与跨计划证据。用 kubectl 读取测试 Pod 身份后，把名称、UID 和容器代入受控证据。替换 UID 或容器名称后不应出现「查看已有证据」。
- [会话测试](../../tests/test_intelligent_diagnosis_workbench.py)把计划放在第 201 条事件，核对翻页后可定位。旧报告、其他会话的计划和多个候选步骤均不可定位。
- [版本对比测试](../../tests/test_diagnosis_ui_review_contract.py)排除其他会话、其他计划、失败证据及重复成功引用，检查新增证据的跳转编号。
- [浏览器回归](../../e2e-test/interaction-regression.js)用受控会话检查焦点、目标 UID、采样时长和确认提示，核对浏览过程没有向该会话提交写请求。
- 通过 kubectl 读取测试 Pod 的名称、容器和 UID，分别核对后端范围与前端会话恢复结果。此项只验证身份传递，不验证实际采样。

## 处置与复测记录

- 用 kubectl 两次读取测试 Pod 元数据，核对当前 UID。将旧实例 UID 或旧 Pod 名分别代入，均须拒绝。浏览器测试使用隔离的元数据读取器，覆盖身份核对、建议展开和原处置依据回读。
- 用 kubectl 在读取 Metrics API 前后核对同一测试 Pod 的 UID。将单次容器 CPU 读数送入[业务复测判定](../../tests/test_incident_review.py)，三个窗口均须显示证据不足。缺少基线时不显示流量百分比，单点 CPU 不能填充五分钟窗口。
- [告警到复测的回归](../../tests/test_alertmanager_receiver.py)覆盖恢复后首次越线和持续越线，分别显示复发和未恢复。
- [执行与关联测试](../../tests/test_proactive_replan_recovery.py)通过隔离任务记录验证人工确认、修复、复测及证据包回读。替换计划或篡改关联后，旧记录不能作为当前计划的复测结果。
- [总览测试](../../tests/test_diagnosis_overview_frontend.py)覆盖重新打开会话、任务步骤不符、证据冲突、同名 Pod 更换 UID 和 UID 缺失。读取记录不触发处置。
- 用 kubectl 读取测试 Pod 元数据，将真实名称、容器和 UID 传入范围校验，再逐项替换为模拟旧值。范围已绑定 UID 时三种变化均被拒绝。只记录名称时无法识别同名重建。此检查没有触发真实业务变更或复测。

## 热修复候选验收

- 2026-12-30 使用 kubectl 只读核对 seeyon-test 的 app-common-78584745bf-rvxns。具备 Java 编译工具和传输依赖，临时目录可写，未观察到默认 Arthas 端口监听。没有挂载、上传、编译或替换业务类。
- 同一测试容器的 JDK 21.0.13 提供五个标准类。通过 kubectl 在内存中读取 Runnable、String、Map、Thread 和 Record，解析版本均为 65.0。两轮均通过，第二轮改按关联类名比较嵌套关系。未读取业务字节码。另用仓库 arthas-boot.jar 的 83 个类逐个核对内部名称。
- [候选服务测试](../../tests/test_hotfix_candidate.py)在临时目录验证另存、唯一加载器、单类产物、传输摘要、目标替换、权限变化及文件复核。Arthas 和容器响应用测试替身。
- [浏览器回归](../../e2e-test/interaction-regression.js)通过登录后的工作台操作源码输入、保存、编译、摘要不符、原版结构冲突、声明一致后手动打开评估和编译返回前再次编辑。热修复请求和诊断入口受控，未调用真实变更。
- 运行中类备份使用受控 Arthas 与容器响应、真实临时文件和隔离 SQLite。验证取消、目标替换、加载器歧义与变化、额外输出、回传摘要不符、账号切换、撤权及凭据复核。浏览器验证取消未提交、确认只提交一次、比较后仍需单独打开评估。通过 kubectl 核对测试容器 Java 进程和既有 Arthas 监听归属。只读查询 `sc -d org.springframework.boot.SpringApplication` 两次均命中同一加载器，复查 `row_affect.rowCount` 为 1。尚未在业务 JVM 验证 dump、临时目录清理或恢复。
- 变更单测试用隔离 SQLite 验证备份归属、本人不能审核、撤权和并发决定互斥。Playwright 使用受控接口验证必填项、提交后重新加载、恢复材料和防止隐式执行。kubectl 只读读取测试 Pod 的 UID 和 Java 进程启动信息，用合成旧记录分别替换 UID、容器、PID 和启动时刻，四种情况均在访问工件和 Arthas 前拒绝。没有重启真实实例或执行变更。
- 变更单执行测试使用隔离数据库、已持久化计划、真实确认令牌和任务中心桥接器，执行端为测试替身。正向和回滚均验证查找动作、阻止重复提交、核对任务与证据、人工复测。篡改目标、参数或证据及任务未完成时不能结案。当前及归档任务一并查重，混入失败证据或第二条任务均拒绝推进。浏览器使用受控执行响应，不代表真实 JVM 执行。
- [确认测试](../../tests/test_hotfix_confirmation.py)预置了高风险计划步骤。尚需验证实际诊断会话能生成并持久化绑定文件的审批动作、交接到执行器和保留验证证据。未通过前不能将评估请求计为已执行。

## 复验方法

从项目根目录运行，使用已安装依赖的 Python 环境。

```powershell
python tests/smoke_diagnostics_runtime.py
python -m pytest -q tests/test_arthas_executor.py tests/test_tool_distribution_gateway.py tests/test_task_center_toolchain.py tests/test_cpu_profiler_confirmation.py tests/test_profiler_cpu_facts_sidecar.py tests/test_correlation_analyzer.py
```

独立冒烟脚本在临时目录内创建空数据库和随机凭据，启动真实 Flask 应用及运行时，绑定回环随机端口。脚本通过 HTTP 检查健康状态、登录、工具目录和分发接口，模拟 Pod 文件操作，核对摘要一致与不一致时的安装次数和落库状态。脚本结束时关闭 HTTP 服务并清理临时目录。

真实集群验收应另选授权的测试命名空间，验证容器内平台探测、临时文件复制和重命名、Arthas 附加、一次受确认的 CPU 采样、实际折叠栈下载及报告中的 run 引用。
