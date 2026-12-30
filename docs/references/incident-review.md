# 从告警接手到 CPU 对比与复测

入口为 [Alertmanager 接入](alertmanager-integration.md) 产生的单 Pod 告警。默认按 Pod 手动复测。启用[服务对照和自动复测](service-review.md)后，工作台单独展示服务入口的恢复结果。两种判断互相独立，均不执行生产变更或自动关闭故障。

## 故障调查工作台

登录后从诊断中心或告警中心进入“故障调查”，也可访问 `/incidents`。列表调用 `GET /api/agent/incidents`，按写入顺序倒序返回当前用户可见的最近 100 条已提交预检的 Alertmanager 告警。普通用户需同时具有集群和命名空间权限。未开启自动预检时，仅落库的通知不会出现在这里。

1. 按集群、命名空间、Pod 或规则筛选。接手时重新核对 Pod UID，重复接手回到本人的调查。页面地址中的片段标识来源会话，其他人打开后只能看到自己有权限的内容。
2. 点击“对比历史指标”。每个指标的上下条共用刻度，不同指标独立缩放。缺数据时保留缺口，结合候选原因的阈值和实际值判断是否补采。
3. 采纳或驳回建议。完成外部处置后填入变更单号并点击“记录已处置”。页面针对最近一次处置提供复测入口，时间线保留历史判断。告警解除和复测通过分别显示。
4. 到达可复测时间后点击“复测恢复情况”手动检查 Pod。服务自动复测独立运行，刷新列表可以查看最近一次结果。Pod 恢复后 30 分钟内再次手动复测可检查复发。刷新列表只重新读取记录，不触发采样或查询 Prometheus。

### 怎样判断处置效果

同一调查内变更单号按英文字母大小写不敏感匹配。相同目标、相同建议重复登记，返回首次记录及 replayed=true，沿用原对比和观察时间。重新对比不会重置观察期。若单号已绑定另一建议，返回 HTTP 409 和 change_reference_conflict。重发旧单不会把它重新设为当前处置。

以变更单为单位复测。第一次可复测时间为记录处置后 17 分钟，预留 1 分钟稳定时间、15 分钟观测和 1 分钟指标写入。手动复测只接受本次调查最新的已处置记录。若已有更新变更，接口返回 HTTP 409 和 `change_superseded`，刷新工作台后再复测。

工作台分别列出告警前、告警时及处置后三个 5 分钟窗口。前两列锚定告警时间，不能当成变更执行前的即时快照。每窗至少需要 1000 次请求，每分钟都有流量，平均请求量达到基线的 80%，最高 P95 低于 300 ms，最高错误率低于 0.5%。表中缺失值不能按零处理。

业务达标情况由原有 `outcome` 表示。处置效果另见 `assessment.outcome`。针对 GC 压力、CPU 限流、阻塞线程、业务方法热点和流量增长，系统用原告警前基线和相同判定规则逐窗复核所选信号。

| 处置效果 | 依据 | 值班操作 |
|---|---|---|
| 已恢复 | 三窗业务均达标，且均未再观察到原信号 | 继续观察复发，人工核实因果 |
| 部分恢复 | 业务已达标但原信号仍出现，或早期业务不达标、最新窗口达标且证据完整 | 继续复测，检查仍异常的窗口 |
| 未恢复 | 最新窗口有足够流量且延迟或错误率越线 | 重新诊断并评估回滚 |
| 证据不足 | 缺少有效流量、关键样本或可复测的原信号 | 检查记录规则并补采。仅补充上下文和发布关联建议不能单靠 Pod 指标证明处置有效 |
| 故障复发 | 已恢复后在原复发观察期内再次检测到业务越线 | 复核变更和原根因判断 |

复发和最新窗口明确越线时优先报告异常。标题和时间线使用 assessment.outcome 表示处置效果，outcome 单独保留业务窗口判定。业务三窗达标、GC 占比从 1% 升到 40% 后仍有 25% 时，显示“部分恢复 · GC 压力仍在”，同时显示“业务达标 3/3 · 原信号消失 0/3”。服务达标且 Pod 仍有异常时优先展示 Pod 证据。服务趋势仅评估服务级请求量、P95 和错误率。服务趋势部分恢复时，仍须等三个窗口全部达标才可人工确认根因。Pod 与服务分别判定，任何单项通过都不会自动关闭故障。

事件中的 `feedback_id`、`comparison_id` 和 `change_ref` 可追溯处置与对照数据。`assessment.metrics` 保存各指标的 `before`、`during` 与按时间排列的 `after`，`signal_states` 保存原信号逐窗判断，`reasons` 和 `windows[].reasons` 可定位未达标或缺数据的原因。旧事件没有这些字段时，页面仍显示原业务判定。

### 浏览器回归

在仓库根目录使用已安装项目测试依赖的 Python 环境。先在 `e2e-test` 安装项目声明的 Playwright 和 Chromium。可用 `INCIDENT_CHROMIUM` 指定已有 Chromium 可执行文件。运行以下 PowerShell 命令。

```powershell
$env:RUN_INCIDENT_BROWSER='1'
python -m pytest -q tests/test_alertmanager_receiver.py -k incident_browser
```

测试启动临时回环端口上的 Flask 应用，使用隔离 SQLite、测试登录态和模拟的 Pod、预检执行器、指标与时钟。覆盖筛选、接手、图表与候选原因、反馈、非法单号、提前复测、恢复、复发、刷新和两种视口宽度。

## 复测前检查指标覆盖

在服务使用的环境中运行[只读检查](../../tools/check_incident_metrics.py)。cluster 应填写记录规则的实际标签值。请先核实 Pod UID，避免将同名实例混入结果。

```bash
python tools/check_incident_metrics.py --cluster prod --namespace orders --pod api-1 --pod-uid uid-a
```

默认模式只查询一次 Prometheus，避开最新一分钟，检查过去连续四个五分钟窗口。每项 complete 的取值为 0 到 4，表示通过有效性校验的窗口数。退出码 0 表示请求量、P95 和错误率的四个窗口均完整。退出码 1 表示业务指标有缺口，检查 missing_business、目标标签、采集间隔及重复序列。退出码 2 表示配置、请求或响应不可用。检查不会生成调查事件或触发采样。完整数据仍可能反映低流量或故障，处置效果以实际复测为准。

调查页另行显示告警前后两窗的完整指标数。查询成功但没有任何可用窗口时，请核对数据源、记录规则与实例标签。Kubernetes 即时资源用量不能补齐历史业务指标。

### 通过 Kubernetes Service 核对数据源

若工作站的 Prometheus 没有目标数据，可以指定已授权的 Kubernetes 上下文和 HTTP Service。使用本机 kubectl 当前配置读取目标 Pod 和服务代理，要求有对应的 Pod 读取和 Service 代理访问权限。命令不修改应用数据源，不创建转发，也不传递 AIOPS_PROMETHEUS_TOKEN。两个参数必须一起提供，context 选择 Kubernetes 集群，cluster 仍表示记录规则标签，两者可以不同。

```bash
python tools/check_incident_metrics.py --cluster prod --namespace orders --pod api-1 --pod-uid uid-a \
  --context qa-context --prometheus-service monitoring/prometheus:9090
```

工具在查询前后校验 Pod 名称、命名空间、UID 和删除标志。若服务代理不可用，返回 service_proxy_unavailable。若身份无法确认，返回 target_changed_or_unavailable，均以退出码 2 结束。没有自动回退到其他 Prometheus。

仅当正式业务窗口不完整时，代理模式会额外执行两次只读聚合。在窗口结束时分别按 namespace / pod 和 kubernetes_namespace / kubernetes_pod_name 查询常见 Micrometer 序列数。source_series_by_name_only 只用于定位数据源与标签，不能证明历史归属、请求量或恢复。没有返回某项时，先确认指标命名和采集范围。

| 观察 | 接入动作 | 验证方式 |
|---|---|---|
| 第二种标签有数据，正式窗口为空 | 在采集端保留实际集群标识，将命名空间和 Pod 名映射成标准标签，并从发现元数据保留真实 Pod UID | 目标替换后，旧 UID 查不到新样本，新 UID 独立积累窗口 |
| HTTP 只有 count、sum、max | 为所选入口提供延迟直方图并核对桶边界、单位和路由范围 | 以对应请求量核对直方图总数，再计算 P95。不能用平均值、最大值、数据库耗时替代 |
| 只有成功或 4xx 状态码 | 确认失败定义并让数据源显式提供零错误计数或等价的可验证信号 | 采集断开时必须缺数，禁止无条件补零 |
| 存在 process_cpu_time_ns_total | 核对单位、抓取间隔和重启。可用 rate 结果除以十亿观察 JVM 消耗核数 | 保留 JVM 和容器 CPU 的对象区别。GC 暂停时长不表示 GC CPU 占比 |

### 查看最近五分钟的 JVM 现场

正式指标尚未接通时，可以先用以下命令排查。它只读 Pod 元数据和集群内 Prometheus，不挂载 Arthas。

```bash
python tools/check_incident_metrics.py --cluster prod --namespace orders --pod api-1 --pod-uid uid-a \
  --context qa-context --prometheus-service monitoring/prometheus:9090 --snapshot
```

网页入口默认关闭。部署方设置 `AIOPS_MICROMETER_CLUSTER=prod` 和 `AIOPS_MICROMETER_SERVICE=monitoring/prometheus:9090` 后重启服务。前者必须精确匹配平台注册集群名，该集群需配置明确的 kube context。确认服务端可读取目标 Pod 和指定 Service 的代理接口，并确认该数据源只覆盖目标集群。浏览器不能传入地址、查询表达式或其他目标。

接手告警后点击「查看 JVM 现场」。每次手动查询以当前时间前 60 秒为窗口终点，向前取 5 分钟。列表刷新清除现场，不会自动发起新查询。查询前后核对当前用户权限和运行中的 Pod UID。按名称找到的 up 和进程启动时间必须来自同一抓取目标，整个窗口内进程稳定，样本间隔不超过 60 秒。遇到重启、断采或多目标时先检查抓取配置并等待完整窗口。

- CPU 为进程平均使用核数，堆为窗口末使用量，GC 为累计暂停毫秒，阻塞线程为窗口峰值。请求和 5xx 为计数器增长估算，可出现小数。
- “缺数据”与零分开展示。缺少 5xx 时不能推断没有失败。先查抓取和状态码标签，再做业务复测。
- `observed` 仅表示返回了现场读数。原始指标按名称关联（`name_only`），无法证明历史 UID 归属，不写入处置结论，也不替代 `AIOPS_PROMETHEUS_URL` 的正式复测。

## 配置

- 设置 `AIOPS_PROMETHEUS_URL` 为只读 Prometheus 基地址，例如 `https://prometheus.example.com`，本机回环地址允许 HTTP。按需以 `AIOPS_PROMETHEUS_TOKEN` 配置只读 Bearer 密钥。禁用重定向。客户端不能指定服务端地址、查询表达式、时间或目标。
- 每个记录规则间隔 1 分钟，必须有 cluster、namespace、pod、pod_uid 四个标签，且对应每个 Pod 只有一条序列。业务指标应消除 uri、route、method、status、outcome、le、quantile 等分组维度。别名与标准标签冲突时，该项不参与恢复判断。先确保所有原始序列都有这些标签。对多副本采集器应先去重。Pod UID 改变后旧调查不会读取新实例。
- 使用 [Prometheus 即时查询](https://prometheus.io/docs/prometheus/latest/querying/api/#instant-queries) 和[范围向量](https://prometheus.io/docs/prometheus/latest/querying/basics/#range-vector-selectors)获取带原始时间戳的样本。每个五分钟窗口要求五个不同分钟各一个有效样本。缺失、重复、负值、无穷大和不合法比例使相应指标不可判定。响应上限 512 KiB。

| 记录规则 | 单位与含义 |
|---|---|
| aiops:cpu_cores | 每分钟平均消耗的 CPU 核数 |
| aiops:requests_per_minute | 过去一分钟请求增量 |
| aiops:gc_cpu_ratio | GC CPU 时间占 CPU 总耗时的比例，勿用暂停时间代替 |
| aiops:throttle_ratio | CPU 受限周期占总周期比例 |
| aiops:blocked_threads | JVM 阻塞线程数量 |
| aiops:hot_method_ratio | 已排除 JVM 和原生帧的最高业务方法自耗时样本占比。没有采样时留缺口 |
| aiops:p95_ms | 一分钟请求延迟 P95，毫秒 |
| aiops:error_ratio | 一分钟失败请求比例。流量、延迟、错误率须覆盖同一业务范围 |

以下示例假设应用暴露带 status 标签的请求计数和经典延迟直方图，抓取间隔 15 秒。需按现场指标名、成功定义和路由筛选调整。缺失的故障原因指标可以逐项接入。若计数器没有 5xx 序列，先在指标源初始化零计数，避免把采集失败当做零错误。

```yaml
groups:
  - name: aiops-pod
    interval: 1m
    rules:
      - record: aiops:requests_per_minute
        expr: sum by (cluster,namespace,pod,pod_uid) (increase(http_requests_total[1m]))
      - record: aiops:error_ratio
        expr: |
          sum by (cluster,namespace,pod,pod_uid) (increase(http_requests_total{status=~"5.."}[1m]))
          / sum by (cluster,namespace,pod,pod_uid) (increase(http_requests_total[1m]))
      - record: aiops:p95_ms
        expr: |
          1000 * histogram_quantile(0.95,
            sum by (cluster,namespace,pod,pod_uid,le) (rate(http_request_duration_seconds_bucket[1m])))
      - record: aiops:cpu_cores
        expr: sum by (cluster,namespace,pod,pod_uid) (rate(container_cpu_usage_seconds_total{container!="",container!="POD"}[1m]))
```

## Pod 接口操作顺序

使用登录 Cookie 访问 `/api/agent/sessions/<个人会话ID>/incident-review`。GET 返回最近 50 条记录，补齐当前处置、对应对比、最新对比及关联的最近 Pod 复测、服务复测和人工确认，按事件序号倒序去重，最多 56 条。POST 使用 JSON，请按下列顺序分别发送，每次从返回值顶层取 event_id。读取与提交都会复核会话归属和原预检会话的可见性。

1. `{"action":"compare"}` 以告警 startsAt 为界，比较前后各五分钟，预留一分钟采集延迟。返回 before、during、五个 candidates 和 recommendations。signal 表示达到启发式阈值，not_observed 表示未达到，unknown 表示证据不足。允许多个解释同时成立。锁竞争和限流可与高 CPU 同时出现，仍需线程栈和配额对照。业务热点依赖已有方法样本，接口不会发起采样。
2. `{"action":"feedback","comparison_id":"替换为对比事件ID","recommendation":"gc_cpu_pressure","decision":"accepted"}`。recommendation 必须取自该对比返回的 recommendations。可用 rejected 记录驳回。以上两种记录都不能作为处置完成依据。
3. 在既有流程实施措施后，另发 `{"action":"feedback","comparison_id":"替换为对比事件ID","recommendation":"gc_cpu_pressure","decision":"applied","change_ref":"OPS-51"}`。变更引用采用项目名和数字编号。该记录是值班人员自报，未向外部系统核验。复测从记录时刻算起。
4. `{"action":"verify","feedback_id":"替换为已处置反馈事件ID"}`。至少等待 17 分钟，取最近 15 分钟并避开最新一分钟。每五分钟至少 1000 请求、没有断流且平均流量至少为基线的 80%，每分钟 P95 小于 300 ms、错误率低于 0.5%。这些是试点阈值，见代码中 POLICY。三个窗口都满足才返回 recovered。任一有效窗口超标返回 not_recovered，缺数据或流量不足且无已知超标窗口返回 unknown。同一反馈在已判恢复后 30 分钟内再次复测超标标记 relapsed。复测由调用方发起，无常驻轮询。

同一处置的较早查询在更新窗口之后返回时，接口以 HTTP 409 和 verification_superseded 拒绝写入，刷新查看新结果。409 window_pending 提供 available_at（Unix 秒）。503 表示指标服务未配置或读取失败。缺少记录规则时会看到 missing，检查查询标签、样本时间与重复序列。所有历史指标和人工判断只进入个人会话事件，不提升为已证实根因，也不写入自动执行计划。
