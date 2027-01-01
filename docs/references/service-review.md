# 服务级根因定位与自动恢复验证

## 试点接入

先完成 [Alertmanager 接入](alertmanager-integration.md) 和 [Pod 指标配置](incident-review.md)。在启动服务的环境中设置 `AIOPS_SERVICE_REVIEW_ENABLED=1` 并重启，使异常检测器启动时一并开启自动复测。使用原有 `AIOPS_PROMETHEUS_URL` 和可选的 `AIOPS_PROMETHEUS_TOKEN`。需外部复发通知时，配置已有 `AGENT_WEBHOOK_URLS`，仅填写受信任且允许接收该环境事件的地址。默认关闭服务对照和自动复测。

记录规则每分钟采集一次，示例为同一时刻的 Prometheus 样本。以下名称为本项目约定，需在监控侧将真实数据映射到这些规则。示例值仅用于说明单位。

```text
aiops:replica_release_timestamp_seconds{cluster="prod",namespace="orders",service="checkout",service_uid="svc-1",pod="api-1",pod_uid="uid-a",version="v2"} 1798380000
aiops:replica_requests_per_minute{cluster="prod",namespace="orders",service="checkout",service_uid="svc-1",pod="api-2",pod_uid="uid-b",version="v1"} 300
aiops:service_requests_per_minute{cluster="prod",namespace="orders",service="checkout",service_uid="svc-1"} 620
aiops:service_p95_ms{cluster="prod",namespace="orders",service="checkout",service_uid="svc-1"} 133
aiops:service_error_ratio{cluster="prod",namespace="orders",service="checkout",service_uid="svc-1"} 0.001
```

- 服务身份由集群、命名空间、Service 名和 Service UID 决定。监控侧应按实际后端成员关系关联 Pod UID，并保留版本及发布系统记录的发布时间，时间未知填 0。告警发生前一分钟必须能唯一匹配目标实例。多个服务、版本冲突、缺少绑定时，工作台只保留 Pod 调查。重新对比可在补齐数据后重试。
- 每个副本使用上述七个标签提供 `aiops:replica_` 前缀的八项 [Pod 指标](incident-review.md)。最低对照要求为请求量、P95 和错误率。健康对照要求告警后五分钟数据完整，每分钟有流量，合计至少 1000 请求，最高 P95 小于 300 ms，最高错误率低于 0.5%。排除同名或同 UID 实例，优先同版本、相近流量，展示至多三个并保留跨版本对照。GC、阻塞线程、热点方法占比和限流的差异来自指标，仍需查看原始线程栈或 GC 日志核实。
- 发布发生在告警前 30 分钟内且存在其他版本的健康对照时，提示核对发布差异。单纯时间接近不能证明因果。
- 服务的三项指标应按真实服务入口聚合，P95 由合并的请求耗时分布计算，错误率用总错误数除以总请求数。禁止平均各 Pod 的 P95 或错误率。每项只保留一条序列，不带 pod、pod_uid、version、instance、kubernetes_pod_name、kubernetes_pod_uid、container、container_id 或按路由、方法、状态码、桶和分位数拆分的标签。缺失、重复、服务重建或查询失败时保留不确定性。接口响应上限 512 KiB。

## 值班流程

1. 在故障调查中接手并对比历史指标，先看服务入口是否受影响，再看同版本和跨版本对照。服务单独显示前后窗口和证据缺口。
2. 完成外部变更后登记变更单。只有带服务身份的对比所产生的“已处置”记录才启动服务观察。采纳、驳回或手动复测 Pod 均不触发。时间以服务器记录处置的时刻为准。
3. 服务器每分钟检查一次到期记录，从第 17 分钟至第 62 分钟每五分钟一个时点，共十次。每次避开最新一分钟，检查此前三个连续五分钟窗口。每窗必须满足健康对照的业务阈值，且平均流量至少达到告警前五分钟的 80%。所有窗口通过才标记服务恢复。缺数据、零流量或负载不足时不能判为恢复。有足够且可比流量时，任一完整业务指标越线即判为尚未恢复，即使另一业务指标缺失；同时记录缺失及越线原因。
4. 同一次处置最近 30 分钟内上次有效结论为恢复、本次超标时，记录服务复发，并通过现有 Webhook 发送 `service_relapsed`，包含事件 ID、集群、命名空间、服务名和时间。持续超标不重复通知。该通知尽力投递，无外部送达保证。没有配置 Webhook 时仍保留时间线。点击“刷新列表”查看后台结果。
5. 复测结果保存在个人会话的 `service_verification` 事件中。服务恢复后可人工复核处置对应的候选根因，通过原调查接口提交 `{"action":"confirm_cause","verification_id":"服务复测事件ID"}`。仅允许最近一次处置的最新恢复记录，不接受自由输入的结论。若这次处置的最新 Pod 复测有任一窗口仍出现原异常信号，工作台暂缓人工确认，接口返回 HTTP 409 和 signal_persists。先检查异常并重新复测。未做 Pod 复测时仍可按服务恢复记录人工判断，这不证明单个 JVM 已恢复。人工判断不授权自动执行变更。

### 同版本历史案例

打开调查或重新对比时，系统从本人的其他告警中选取本次告警开始前已确认的根因。集群、命名空间、服务名、服务 UID、版本必须一致，根因还要命中本次异常信号。缺少版本或仅有 unknown、latest 等占位值时不展示案例。

- 最多展示最近三条。按变更单核对当时记录的处置方式，并比较告警后与恢复末窗的 P95 和错误率。未填处置方式时保留“方式未记录”。
- 展开“对比本次与历史证据”，先看共同信号、仅本次出现、仅历史出现和缺少对照。只有另一侧明确未观察到信号，才归为单侧出现。缺采样、缺版本对照均保留不确定性。
- Pod 表列出 CPU、流量和两次异常涉及的指标。服务入口表列出流量、最高 P95 和最高错误率。每格按告警前后各 5 分钟排列，缺任一分钟不补值。历史末窗取人工确认前最后一次对应复测，未测 Pod 时不以服务恢复代替。
- 后续服务复测超标或 Pod 原信号再现时，刷新后转入“已撤出参考的案例”，最多展示最近三条。原判断保留在原调查时间线。
- 历史恢复只说明当时的观测结果。新调查仍需核对当前证据、走变更流程并独立复测。

关闭浏览器不影响后台观察。服务重启后按已保存的处置时间恢复当前时点，跳过错过的时点。相同处置和时点只写一条结果。新处置替代旧观察。会话关闭、账号失效或撤权停止采集。观察到期后不会继续监控，请保留原有告警规则。

## 验收

运行 `python -m pytest -q tests/test_service_review.py tests/test_alertmanager_receiver.py tests/test_incident_review.py`。浏览器验收按[工作台回归步骤](incident-review.md)开启。测试使用受控样本和时钟。真实环境应额外核对服务 UID、规则采样频率、跨版本成员、入口 P95、后台时点和通知接收端记录。
