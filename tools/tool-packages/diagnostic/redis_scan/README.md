---
工具名称: Redis Key 前缀数量与内存分析工具
英文名称: redis_scan
工具分类: 一键采集
---

# Redis Key 前缀数量与内存分析工具

> 面向单机或集群主节点的低风险 Redis Key 前缀数量统计、内存占用估算与前置检查工具。

## 功能概述

Redis Key 前缀数量与内存分析工具用于在线或离线采集 Redis Key 分布证据，支持通过 SCAN 低风险遍历 Redis 实例，也支持直接解析 RDB 快照或纯 RESP AOF 文件进行离线分析。工具会输出前缀数量排行、内存估算排行、类型分布、TTL 分布、无 TTL/长 TTL 问题 Key、Big Key 候选、命令与慢日志等结构化结果，并生成 JSON、文本摘要和 HTML 报告，帮助现场快速定位 Redis 内存占用、Key 结构失控和持久化文件风险。

## 工具摘要

- 使用 SCAN 分批遍历 Redis Key，不执行 KEYS、MONITOR 或阻塞型调试命令
- 每批 Key 通过 pipeline 收集 TYPE、TTL、结构长度命令和 MEMORY USAGE
- 第一阶段采集结果持久化为 JSON/JSONL，第二阶段再汇总分析，降低内存峰值
- 提供 `-check` 低风险预检，验证连接、认证、DBSIZE、INFO 全量和 SCAN 探针
- 通过 `-batch-keys` 控制每批聚合 Key 数上限，达到后落盘清空防止 OOM
- 支持 Prometheus 高峰趋势采集，`-prom-only` 模式只访问 Prometheus，不连接 Redis
- 支持 RDB/AOF 离线文件分析；`-f` 模式不访问 Redis 即可解析 dump 文件

## 快速开始

```bash
./redis_scan -t 10.101.64.16:6379 -p 'pass' -m 'pre560:*' -c 4
```

## 常用命令

```bash
# 前置检查：验证连接、认证、DBSIZE、INFO 全量和 SCAN 探针
./redis_scan -check -t 10.101.64.16:6379 -p 'pass' -m 'pre560:*'

# 扫描单个实例，统计二级前缀的 TopN 分布
./redis_scan -t 10.101.64.16:6379 -p 'pass' -m 'pre560:*' -c 2

# 扫描多个主节点，启用内存+类型+TTL 诊断（默认对所有 Key 执行 MEMORY USAGE）
./redis_scan -t 10.101.64.16:6379,10.101.64.17:6379 -p 'pass' -m '*' -k 50

# 同时输出数量排序和内存排序（默认 TopN=20）
./redis_scan -t 10.101.64.16:6379,10.101.64.17:6379 -p 'pass' -m '*' -k 50

# 只采集不分析（适合离线后续 -analyze-only 复用）
./redis_scan -t 10.101.64.16:6379 -p 'pass' -m '*' -collect-only

# 高峰期只查询 Prometheus，不访问 Redis，不会主动触发 Redis 主从切换
./redis_scan -prom-only -prom-url http://prometheus:9090 -prom-lookback 7d -prom-job-regex 'dynamic_redis_exporter_targets'

# 离线分析 RDB 快照，不访问 Redis；内存字段为文件 payload 估算
./redis_scan -f dump.rdb

# 离线分析纯 RESP AOF，按写命令 best-effort 重放最终 Key 状态
./redis_scan -f appendonly.aof

# 自动生成 Redis 5.0.5 真实 RDB 夹具，再用离线模式验证
./gen-redis505-rdb.sh
./redis_scan -f ../log/redis505_rdb_fixture/dump.rdb -keep-temp

# 非高峰期合并 Prometheus 趋势与 Redis 前缀扫描证据
./redis_scan -t 10.101.64.16:6379 -p 'pass' -m '*' -mode all -prom-url http://prometheus:9090
```

## 生成 Redis 5.0.5 真实 RDB 夹具

当本地没有 Redis 5.0.5 社区版 RDB 文件时，可直接使用当前工程内置脚本自动生成真实 `dump.rdb`：

```bash
cd src
chmod +x ./gen-redis505-rdb.sh
./gen-redis505-rdb.sh
```

脚本行为：

1. 拉起 `redis:5.0.5` Docker 容器
2. 自动写入 `string/hash/set/zset/list(quicklist)/stream/TTL` 夹具数据，覆盖 Redis 5 社区版常见 RDB 编码场景
3. 触发 `BGSAVE` 生成真实 `dump.rdb`
4. 输出到 `../log/redis505_rdb_fixture/dump.rdb`
5. 同时生成 `../log/redis505_rdb_fixture/fixture_meta.txt`

常用环境变量：

- `OUTPUT_ROOT`：自定义输出目录
- `REDIS_IMAGE`：自定义 Redis 镜像，默认 `redis:5.0.5`
- `CONTAINER_NAME`：自定义容器名
- `REDIS_PORT`：映射到本机的端口，默认 `6395`
- `KEEP_CONTAINER=1`：生成完成后保留容器，便于手工复查

生成完成后，可直接验证离线解析：

```bash
cd ../dist
./redis_scan-<version>-darwin-arm64 -f ../log/redis505_rdb_fixture/dump.rdb -keep-temp
```

## 参数说明

| 参数 | 默认值 | 说明 |
| --- | --- | --- |
| `-t` | `""` | Redis 地址列表，多个用英文逗号分隔，格式 `host:port`（必填） |
| `-p` | `""` | Redis 密码，实例不要求认证时可不传 |
| `-m` | `"*"` | SCAN MATCH pattern，原样传递，不自动补星号 |
| `-c` | `0` | 冒号前缀统计层级；不指定时递归统计全部层级 |
| `-n` | `500` | 每批 SCAN COUNT 值，值越大单批压力越高 |
| `-k` | `20` | 排行展示 TopN |
| `-o` | `10` | 单条 Redis 命令读写超时秒数 |
| `-connect-timeout` | `30` | TCP/TLS 首次连接超时秒数 |
| `-s` | `0` | 每批 SCAN 后休眠毫秒数，用于降低扫描压力 |
| `-d` | `0` | Redis DB 编号；非 0 时会执行 `SELECT` |
| `-l` | `false` | 启用 TLS 连接 |
| `-f` | `""` | 离线文件路径；支持 `.rdb` 和纯 RESP `.aof`，不访问 Redis |
| `-output` | `output` | 输出根目录，按 `yyyyMMdd_hhmmss` 创建批次子目录 |
| `-html` | `true` | 是否生成静态 HTML 报告 |
| `-keep-temp` | `false` | 是否保留采集阶段结构化临时数据 |
| `-collect-only` | `false` | 只采集并落盘，不做汇总分析和 HTML 生成 |
| `-analyze-only` | `""` | 只分析已有 output 批次目录，不访问 Redis |
| `-analyze-workers` | `4` | 汇总分析并发读取目标数 |
| `-target-workers` | `1` | 目标实例并发采集数；默认串行，谨慎增大 |
| `-prom-url` | `""` | Prometheus 地址；prom-only 模式下必填 |
| `-prom-only` | `false` | 只查询 Prometheus，不连接 Redis |
| `-prom-lookback` | `7d` | 未指定 `-prom-start/-prom-end` 时查询最近多久 |
| `-prom-start` | `""` | Prometheus 查询开始时间，支持 RFC3339 或 `2006-01-02 15:04:05` |
| `-prom-end` | `""` | Prometheus 查询结束时间，默认当前时间 |
| `-prom-step` | `60s` | Prometheus query_range 步长 |
| `-prom-job-regex` | `.*redis.*` | Redis exporter 的 `job` 标签正则过滤 |
| `-prom-peak-start` | `08:30` | 业务高峰开始时间说明，用于报告展示 |
| `-prom-peak-end` | `18:30` | 业务高峰结束时间说明，用于报告展示 |
| `-bigkey-threshold` | `50` | Big Key 阈值（KB），超过后计入 Big Key 统计 |
| `-long-ttl-days` | `7` | 长 TTL 判定阈值，TTL 大于该天数记录明细 |
| `-problem-key-limit` | `10000` | 无 TTL / 长 TTL Key 明细保存上限 |
| `-pipeline-batch` | `100` | 每次 pipeline 最多命令数，限制瞬时压力 |
| `-slowlog-limit` | `50` | SLOWLOG GET 条数；0 表示只采集长度 |
| `-batch-keys` | `10000000` | 每批聚合 key 数阈值，达到后落盘清空内存 |
| `-max-duration` | `"0"` | 最大扫描时长，例如 30m、2h；0 不限制 |
| `-check` | `false` | 仅执行低风险前置检查，不做正式扫描 |
| `-h` | `false` | 显示帮助 |
| `-v` | `false` | 显示版本 |

## 推荐配置

默认配置优先保障全量扫描准确性：`-n 500 -pipeline-batch 100 -s 0 -o 10 -connect-timeout 30`，不指定 `-c` 时递归统计全部冒号层级。

| 同一前缀 Key 量级 | 推荐 -n | 推荐 -pipeline-batch | 推荐 -s | 说明 |
| --- | --- | --- | --- | --- |
| 1 千以内 | 500 | 100 | 0 | 小范围定位 |
| 1 千到 10 万 | 500 | 100 | 0 | 常规排查 |
| 10 万到 100 万 | 200 | 50 | 0 | 推荐默认值 |
| 100 万到 300 万 | 100 | 50 | 5 | 大前缀排查，降低单批压力并轻微休眠 |
| 300 万以上 | 100 | 20 | 10 | 超大前缀粗定位，优先减少 Redis 压力 |

## 分包模块图

当前代码已按 Go 标准入口结构拆分为 `cmd/redis_scan` 和 `internal/app`：`cmd/redis_scan` 只负责版本注入与启动，扫描、分析、报告、Redis RESP 客户端等核心逻辑集中在 `internal/app` 内，便于后续继续细拆到 `config`、`scanner`、`analysis`、`report`、`redisclient` 等独立包。

```mermaid
---
title: Redis扫描工具分包模块图
config:
  look: handDrawn
  theme: neutral
---
%%{init: {'theme':'base'}}%%
flowchart TB
  classDef startEnd fill:#E3F2FD, stroke:#42A5F5
  classDef process fill:#E8F5E9, stroke:#66BB6A
  classDef condition fill:#B2DFDB, stroke:#009688
  classDef dbOp fill:#FFF3E0, stroke:#FFA726
  classDef error fill:#FFE4E1, stroke:#FF6B6B
  classDef note fill:#FAFAD2, stroke:#DAA520
  classDef cache fill:#B2EBF2, stroke:#00BCD4

  Start([开始]):::startEnd
  End([结束]):::startEnd
  Cmd["`cmd/redis_scan
  -版本注入
  -启动app.Run`"]:::process
  App["`internal/app
  -运行编排
  -模式分支
  -错误退出`"]:::process
  Config["`配置解析
  -flag参数
  -合法性校验
  -风险模式`"]:::process
  RedisClient["`Redis客户端
  -TCP/TLS连接
  -RESP协议
  -Pipeline命令`"]:::cache
  Scanner["`扫描采集
  -SCAN分批
  -TTL/TYPE诊断
  -BigKey采样`"]:::dbOp
  Analysis["`汇总分析
  -读取JSONL
  -合并排名
  -诊断结论`"]:::process
  Report["`报告输出
  -JSON/JSONL
  -HTML/Summary
  -Prometheus趋势`"]:::process
  Risk["`风险控制
  -peak不扫Key
  -max-kinds限流
  -超时与低峰建议`"]:::note
  ErrorNode["`异常处理
  -参数错误退出
  -连接失败退出
  -报告生成失败降级`"]:::error

  Start --> Cmd
  Cmd --> App
  App --> Config
  App --> RedisClient
  RedisClient --> Scanner
  Scanner --> Report
  Report --> Analysis
  Analysis --> Report
  Report --> End
  App -.-> Risk
  App --> ErrorNode
  ErrorNode --> End
```

## 处理流程说明

### 文字说明

1. 解析命令行参数，校验目标地址格式、前缀层级、超时、前缀种类上限和扫描批次等合法性。
2. 如果启用 `-check`，则逐个目标串行执行前置检查：先建立 TCP/TLS 连接并自动完成 PING 探测与按需 AUTH 认证（连接失败直接返回 FAIL，必需项）；当 `-d > 0` 时执行 `SELECT <db>` 验证 DB 可切换（必需项），`-d 0` 时跳过 SELECT 并标记 WARN；接着执行 `SCAN 0 MATCH <pattern> COUNT 1` 低风险探针（必需项）；以上必需项通过后，再执行可选的 `DBSIZE`（非必需，失败只标记 WARN）和 `INFO` 全量读取（非必需，成功时拆分为 memory/server/keyspace/stats 四项展示，失败只标记 WARN）。每个目标输出 OK/FAIL/WARN 三态结果和 `passed X / total Y` 通过统计；全部目标检查完毕后退出，不创建输出目录、不执行正式扫描；若存在必需项失败，以退出码 1 退出。
3. 如果指定 `-analyze-only`，则跳过 Redis 连接，直接从已有 output 批次目录读取结构化 JSONL 数据做汇总分析。
4. 正式扫描阶段：先建立 TCP/TLS 连接，在非默认 DB 下执行 `SELECT`，再读取 `DBSIZE` 和 `INFO` 全量（server/stats/keyspace/replication/memory）作为 before 快照。
5. 按 `SCAN cursor MATCH <pattern> COUNT <scan-count>` 循环拉取 Key 列表，对每个 Key 在本地提取 1 到 5 层冒号前缀并累计计数；不做全量 key 去重以避免 OOM。
6. `-mode count` 默认不执行逐 Key 诊断命令；如果 `-mode memory`、`-mode all` 或启用 `-e`，则按 SCAN 批次 pipeline 执行 `TYPE`、`TTL`、类型长度命令，并只对采样 Key pipeline 执行 `MEMORY USAGE`。
7. 扫描结束后再读一次 `INFO` 全量作为 after 快照，输出 before/after 内存对比。
8. 采集结果按目标落盘到 `output/yyyyMMdd_hhmmss/targets/<target>/` 目录（JSONL 格式），随后跨目标汇总分析，生成 merged rank JSON、HTML 报告和 summary 文本。
9. 如果配置 `-prom-url`，工具会通过 Prometheus HTTP API 查询 Redis exporter 指标，生成 `prometheus_summary.json`，并把高峰趋势与非高峰扫描结果合并为诊断结论。
10. 如果指定 `-f`，工具进入离线文件模式：RDB 按快照解析最终 Key，AOF 按 RESP 写命令 best-effort 重放最终 Key；该模式不访问 Redis，不采集 INFO/SLOWLOG，内存字段为文件 payload 估算并以低置信度展示，不等同 Redis `MEMORY USAGE`。

### 文本简图

```text
参数解析与校验 -> -check 模式判断
-check 模式判断 -> 连接探测 + SCAN 探针 + DBSIZE + INFO
参数解析与校验 -> -analyze-only 模式判断
-analyze-only 模式判断 -> 读取已有 JSONL -> 汇总分析 -> HTML 报告
参数解析与校验 -> 正式连接 -> SELECT(可选) -> DBSIZE -> INFO(before)
INFO(before) -> SCAN 循环 -> 本地前缀累计统计 -> 批次 pipeline Key 诊断(仅 memory/all)
按前缀采样(可选) -> max-kinds 限流 -> INFO(after) -> 落盘 JSONL
落盘 JSONL -> 跨目标汇总分析 -> merged rank + HTML + summary
参数解析与校验 -> -f 离线模式判断 -> RDB解析/AOF重放 -> 落盘 JSONL -> 跨目标汇总分析 -> HTML + summary
```

## 命令集合

### 外部命令摘要

- 无外部命令依赖

### Redis 协议命令摘要

- `PING`
- `AUTH`
- `SELECT`
- `SCAN`
- `DBSIZE`
- `INFO`
- `MEMORY USAGE`
- `TYPE`
- `TTL`

### 外部命令明细

> 本工具为单文件 Go 程序，内置轻量 RESP 客户端，不通过 `exec` 调用任何外部命令（如 `redis-cli`）。全部 Redis 交互通过自实现的 TCP/TLS 连接完成。

| 命令 | 实际参数示例 | 用途 | 是否必需 | 风险等级 |
| --- | --- | --- | --- | --- |
| 无 | — | 本工具不调用任何外部命令 | — | — |

### Redis 协议命令明细

| 命令 | 实际参数示例 | 用途 | 是否必需 | 风险等级 |
| --- | --- | --- | --- | --- |
| `PING` | `PING` | 探测连接是否可用 | 是 | 低 |
| `AUTH` | `AUTH <password>` | 实例要求认证时登录 | 条件必需 | 低 |
| `SELECT` | `SELECT 3` | 切换到目标 DB | 条件必需 | 低 |
| `SCAN` | `SCAN 0 MATCH pre560:* COUNT 1` | `-check` 低风险探针 | 是 | 低 |
| `SCAN` | `SCAN <cursor> MATCH pre560:* COUNT 100` | 正式分批扫描并统计前缀 | 是 | 中 |
| `DBSIZE` | `DBSIZE` | 读取当前 DB 的 key 总数 | 条件可选 | 低 |
| `INFO` | `INFO` | 读取 server/clients/stats/keyspace/memory | 是 | 低 |
| `MEMORY USAGE` | `MEMORY USAGE <key>` | memory/all 模式下按采样估算单个 key 内存，按批次 pipeline 执行 | 条件可选 | 中 |
| `TYPE` | `TYPE <key>` | memory/all 模式下按批次 pipeline 获取 key 数据类型 | 条件可选 | 低 |
| `TTL` | `TTL <key>` | memory/all 模式下按批次 pipeline 获取 key 剩余过期时间 | 条件可选 | 低 |

### 高风险 / 禁用命令

| 命令 | 状态 | 说明 |
| --- | --- | --- |
| `KEYS *` | 禁用 | 会阻塞实例，工具明确不执行 |
| `SCAN` 全量大批次 | 受控 | 仅按 `-scan-count` 分批执行，受 `-max-kinds` 限制 |
| `MEMORY USAGE` 全量逐 key | 受控 | 对所有匹配 Key 使用 pipeline 执行，受 `-pipeline-batch` 控制每批命令数 |
| `MONITOR` / `DEBUG SLEEP` / `CLIENT KILL` | 禁用 | 工具不执行任何阻塞或高风险命令 |

## 输出说明

### 最终产物

- `output/yyyyMMdd_hhmmss/<app>_<batch>.html` — 静态 HTML 报告
- `output/yyyyMMdd_hhmmss/<app>_<batch>_summary.txt` — 纯文本汇总
- `output/yyyyMMdd_hhmmss/analysis/final_diagnosis.md` — Redis 内存高排查诊断报告
- `output/yyyyMMdd_hhmmss/analysis/redis_memory_diagnosis.json` — 结构化诊断结论
- `output/yyyyMMdd_hhmmss/prometheus/prometheus_summary.json` — Prometheus 指标趋势摘要
- `logs/<app>_<batch>.log` — 处理过程日志

### 中间文件

以下文件用于 `-analyze-only` 复用和问题追溯，通常不需要直接阅读：

- `output/yyyyMMdd_hhmmss/meta.json` — 批次元信息（目标、参数、版本）
- `output/yyyyMMdd_hhmmss/targets/<target>/raw_scan_summary.json` — 单目标采集摘要
- `output/yyyyMMdd_hhmmss/targets/<target>/prefix_counts.jsonl` — 前缀数量明细
- `output/yyyyMMdd_hhmmss/targets/<target>/prefix_memory_samples.jsonl` — 前缀内存采样明细
- `output/yyyyMMdd_hhmmss/analysis/merged_prefix_count_rank.json` — 跨目标合并数量排名
- `output/yyyyMMdd_hhmmss/analysis/merged_prefix_memory_rank.json` — 跨目标合并内存排名

阅读顺序建议：先看 stdout 的 Instance Info 确认环境，再看 Memory 的 delta 判断扫描期间内存变化，然后看 Scan Summary 确认扫描规模，最后根据 `-mode` 查看数量排名或内存排名。

## 风险与边界

- `-check` 只做低风险探测，不代表正式扫描期间数据一定保持稳定
- `DBSIZE` 只代表当前节点当前 DB 的总 key 数；Cluster 全量需对全部主节点分别对照
- `TYPE`、`TTL`、类型长度命令按 SCAN 批次 pipeline 执行，`MEMORY USAGE` 对所有匹配 Key 执行
- 工具不维护全量 key 去重集合，`matched_keys` 是 SCAN 命中累计数
- 通过 `-batch-keys` 控制每批聚合 Key 数上限，达到后落盘清空防止 OOM
- Redis Cluster 需传入全部主节点，不要同时传主从避免重复计数
- 多实例默认串行；可通过 `-target-workers` 控制并发，但需关注执行机和 Redis Server 压力
- 工具不执行 `KEYS *` 等高风险命令
- `-prom-only` 只访问 Prometheus，不连接 Redis，不会主动触发 Redis 主从切换
- 云 Redis 主从切换通常由云产品故障检测、维护、可用区故障或人工操作触发；本工具的 Redis 扫描为只读命令，不会主动发起切换，但非高峰扫描仍会增加实例命令负载，应通过 `-n`、`-pipeline-batch`、`-s` 控制压力
- 高峰期不允许执行 Redis 命令时，建议只使用 `-prom-only`；非高峰再执行完整扫描收集前缀、TTL 和内存证据
