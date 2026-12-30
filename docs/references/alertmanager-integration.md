# Alertmanager 告警接入与值班接手

适用于单控制进程、单集群单命名空间试点。采用 Alertmanager 发送通知的方式，不要求打开监控页面，也不会周期性拉取 Prometheus。当前只处理带 Pod UID 的告警，建议先使用单服务专用接收器，保留现有值班通知。

## 1. 启用前

在平台进程环境配置以下变量。缺少任一项时接收端返回 404。仅通过受信任网络的 HTTPS 入口转发，限制请求速率。外部原始记录及其统计只向管理员开放，常规事件删除接口不删除外部投递记录。普通值班员通过预检会话查看授权范围内的简报。

| 变量 | 值 |
|---|---|
| `ALERTMANAGER_WEBHOOK_TOKEN` | 独立随机密钥，至少 32 字符，由密钥管理系统注入。不要写入仓库、URL 或日志 |
| `ALERTMANAGER_CLUSTER` | 平台已登记集群名，例如 prod |
| `ALERTMANAGER_NAMESPACE` | 精确命名空间，例如 orders |
| `ALERTMANAGER_RULES` | 允许的 alertname，用逗号分隔，例如 PodCpuHigh,PodMemoryHigh |
| `EVIDENCE_AUTOMATION_ENABLED` | 现有全局开关。0 时只记录告警，同一轮已记录的通知在重新开启后不会自动补跑。关闭也会影响其他主动流程 |

该接收器会触发真实的受控低风险预检。启用前核对执行权限、模型配置和通知范围。停用接入可移除接收器密钥并重启平台，随后停发该路通知。已发起的执行按原任务流程检查。

## 2. 发送端

在 Alertmanager 的 receivers 列表中加入专用接收器。示例域名和挂载路径需要按现场替换。发送端密钥文件内容与平台密钥一致。参考 [Alertmanager 配置说明](https://prometheus.io/docs/alerting/latest/configuration/#webhook_config)。

```yaml
- name: arthas-orders
  webhook_configs:
    - url: https://diagnosis.example.com/api/anomaly/alertmanager
      send_resolved: true
      http_config:
        authorization:
          type: Bearer
          credentials_file: /etc/alertmanager/secrets/arthas-token
```

在现有路由中只分发白名单规则，按 cluster、namespace、alertname、pod、pod_uid 分组，保持每批 1 至 10 条。请核实上游确实提供 pod_uid，不能用 Pod 名代替。授权配置和通知字段见 [Prometheus 通知参考](https://prometheus.io/docs/alerting/latest/notifications/)。

`POST /api/anomaly/alertmanager` 使用 JSON v4，最大 128 KiB，拒绝截断批次。逐条读取 alerts 的 status、fingerprint、startsAt、labels，resolved 还需 endsAt。每条都要有上述五种分组标签。severity 缺省 warning，也允许 critical 和 emergency。规则名仅允许字母、数字、下划线，首字符不能是数字。指纹要求 16 位小写十六进制。时间须带时区，触发开始或恢复结束距当前不超过 24 小时，允许未来 2 分钟时钟偏差。超过 24 小时的持续告警重发也会被拒绝。任一条校验失败整批不写入。不会转发 annotations、外部地址或任意命令给模型。

## 3. 时序与排障

1. 按集群、命名空间、Pod 名及 UID、规则、指纹和开始时间确定告警轮次。重复通知复用已有事件。幂等记录依赖 anomaly_events 的保留期，请勿在重投窗口内清理。
2. firing 入库后读取实时 Pod 元数据，校验 UID 与删除标记。只提交该 Pod 的状态快照给 EvidenceHub，沿用系统账户与治理链。接收请求同步等待预检推进。发送端超时后重试，若仍有请求处理中会得到 503。
3. `200` 的 results 顺序对应输入。submitted 表示已交编排器，仍可能需要人工或补证。recorded 表示仅记录，target_changed 表示目标已变更，duplicate 表示本轮已处理或先收到恢复。resolved 只追加恢复通知并尽可能关联原会话，不能据此判定业务恢复。
4. `503` 的 retry 表示处理中、目标暂不可读或内部处理失败。允许整批重投，已成功项会去重。重试先复核实时 UID，再沿用首次快照。没有单独后台重试队列，发送端停止重试后应人工检查 pending 记录。401 检查 Bearer，400 检查标签、规则范围、时间、批次和截断，413 检查大小，415 检查 Content-Type。
5. 有权限的值班员从主动简报或会话列表查看原会话及证据。通过登录会话发送 `POST /api/agent/sessions/<session_id>/takeover`，请求体为空或 `{}`。只允许单个已知 UID 的目标。原会话不可见返回 404，目标不确定或已变更返回 409。响应 session_id 为本人会话，同人重试复用，source_session_id 指向原会话。仅关联原证据来源，不能继承系统权限、计划、动作或确认。用本人会话走现有 plan、run 和人工确认流程。不同值班人可创建各自的调查，跨会话采样互斥仍需人工协调。

## 4. 验证范围

接手后可使用[历史指标对比与业务复测](incident-review.md)记录判断、人工处置和复发情况。

[接入测试](../../tests/test_alertmanager_receiver.py) 使用真实 Flask 蓝图、临时 SQLite 与 EvidenceHub，模拟 Kubernetes 读取和编排推进。上线前在测试环境关闭浏览器，核对告警入库、简报、权限、接手、拒绝采样和恢复通知，确认原告警渠道独立可用。检查故障和恢复记录的 session_id 以及治理链 run 和证据。缺少实时集群和实际发送端测试时不能据此宣称生产可用。
