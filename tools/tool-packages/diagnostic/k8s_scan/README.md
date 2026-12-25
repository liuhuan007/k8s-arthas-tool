---
工具名称: K8s Java 全景诊断雷达
英文名称: k8s_scan
---

# K8s Java 全景诊断雷达

> 对 Kubernetes 中的 Java 应用做拓扑、资源、JVM、事件和节点风险的全景诊断。

## 功能概述

- 发现目标 Namespace 与 Pod，采集节点拓扑、资源 request/limit 和运行时极值
- 穿透拉取 JVM 指标、GC、线程、死锁、内存泄漏嫌疑和 Node OS 日志
- 可选接入 Prometheus 采集近 30 分钟宏观指标，补充容量和趋势信息
- 输出 `HTML/CSV/JSON` 报告、原始快照目录和 `response.json`，并将结果目录打包归档

## 使用场景

- 排查 K8s 中 Java 服务的 CPU、内存、GC、线程、死锁和配置风险
- 对多 Pod 集群做一次性现场快照采集，形成可分享的巡检归档
- 只想先验证权限、命令和工具链是否齐备，可用 `-check` 做前置检查

## 处理流程简图

```text
解析 CLI 与 config.yaml
  -> 创建结果目录与日志目录
  -> 发现集群拓扑与目标 Pod
  -> 采集 K8s 事件、Node OS 日志、JVM/系统指标
  -> 运行诊断规则与报表组装
  -> 输出 index.html / metrics.csv / metrics.json / data.js / raw/
  -> 写入 response.json 并打包为 tar.gz
```

## 快速开始

```bash
./k8s_scan -n default -p user
```

## 命令行帮助

```text
========================================
K8s Java 全景诊断雷达 [v1.1.13]
========================================

用法:
  ./k8s_scan [-check] [-o <输出路径>] [-l <日志路径>] [-c <配置文件>] [-id <结果目录名>] [-n <命名空间>] [-p <Pod关键字>]... [-u <Prometheus地址>] [-v]

参数说明:
  -o string (可选) 指定输出基础目录，结果目录将输出到该路径下。
  -l string (可选) 指定运行日志目录，默认 logs。
  -c string (可选) 指定 YAML 配置文件路径。 (默认值: config.yaml)
  -id string (可选) 指定本次输出结果目录名，输出目录为 <输出路径>/<id>/k8s_scan；如目录已存在则覆盖。
  -n string (可选) 指定目标 Namespace，优先级高于配置文件中的 target_namespace。
  -p string (可选) 指定目标 Pod 名称关键字，支持重复传参或逗号分隔，优先级高于配置文件中的 target_pods。
  -u string (可选) 指定 Prometheus 地址，如 http://10.x.x.x:9090。
  -t int    (可选) 手动并发数，0表示自动CPU自适应 (默认: 0)
  -m string (可选) 采集模式: auto/quick/deep (默认: auto)
  -check    (可选) 执行前置命令、权限、容器内工具与磁盘挂载检查，不跑正式诊断。
  -v flag   (可选) 显示版本号信息。
  -h flag   (可选) 显示本详细帮助信息。

功能说明:
  1. 采集 Kubernetes 节点与 Pod 拓扑、资源 request/limit 与运行时极值。
  2. 穿透采集 JVM 指标、GC、线程、死锁、内存泄漏嫌疑与 Node OS 日志。
  3. 输出结构化 JSON/CSV/HTML 报告，支持配置合理性与节点超卖风险分析。

示例:
  ./k8s_scan
  ./k8s_scan -n default -p user
  ./k8s_scan -n default -p ai -p ctp-user -p ctp-webapi-gateway
  ./k8s_scan -o /tmp/radar_output -n default -p user -u http://10.1.1.1:9090
  ./k8s_scan -check -n default -p user

输出文件:
  <日志路径>/radar_<timestamp>.log
  <输出路径>/<时间戳>/ 或 <输出路径>/<id>/k8s_scan/
  <输出路径>/<时间戳>/<时间戳>.tar.gz 或 <输出路径>/<id>/k8s_scan/<id>.tar.gz
  压缩包内包含 index.html、metrics.csv、metrics.json、data.js、response.json 与 raw/ 原始快照
```

## 配置文件说明

- `config.yaml` 保存目标 Namespace、Pod 关键字、Prometheus 地址和各类风险阈值
- CLI 参数优先级高于 `config.yaml`，可临时覆盖 `target_namespace`、`target_pods`、`prom_url` 等关键项
- 未传 `-id` 时结果目录按时间戳生成；传入 `-id` 时会覆盖同名目录并输出固定归档名

## 注意事项

- 需要具备 `kubectl` 执行权限以及目标 Pod 的 `exec` 权限
- 目标容器建议包含 `jstack`、`jstat`、`jmap`、`jcmd` 或 `jps` 等 JDK 工具
