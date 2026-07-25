---
工具名称: 容器内执行火焰图工具
英文名称: sy_profiler
---

# 容器内执行火焰图工具

> 在 K8s master 节点通过 `kubectl cp/exec` 对目标 Pod 容器执行 async-profiler 采样。

## 功能概述

- 将本地 `ext` 目录中的 async-profiler 扩展包复制到目标容器并自动解压
- 自动识别唯一 Java PID，对目标进程采集 `HTML/JFR/collapsed` 三类火焰图结果
- 在容器内生成结果目录和 `metadata.json`，再把压缩包复制回本地输出目录
- 支持 `dry-run`，用于提前验证配置、定位逻辑和执行计划

## 使用场景

- 需要对 Java 容器做 CPU、内存分配、锁竞争或 wall time 火焰图采集
- 希望在不改业务镜像的前提下，通过外挂 async-profiler 做一次现场采样
- 需要按 `-id` 固定本地结果目录和压缩包名称，便于归档或二次上传

## 处理流程简图

```text
解析 CLI 与配置文件
  -> 校验 Pod/instance/container 参数
  -> kubectl 定位目标容器并识别 Java PID
  -> 下发 async-profiler 到容器
  -> 采集 html / jfr / collapsed / metadata
  -> 压缩容器结果目录并回传本地 output/
```

## 快速开始

```bash
./sy_profiler -c config.yaml -n default -pod app-0 -container app
```

## 命令行帮助

```text
========================================
容器内执行火焰图工具 [v1.0.2]
========================================

用法:
  ./sy_profiler -c config.yaml -container <name> [-pod <pod> | -instance <value>] [options]

参数说明:
  -c, -config <path>               (可选) 配置文件路径，默认 config.yaml
  -n <namespace>                   (可选) 目标 Pod namespace，默认空表示按定位规则搜索
  -pod <name>                      (条件必填) 直接指定目标 Pod；未传时必须结合 -instance 使用
  -container <name>                (必填) 目标容器名称，默认空
  -instance-label-key <key>        (可选) Pod instance 标签名，默认自动尝试常见标签键
  -instance <value>                (条件必填) Pod 为空时用于自动定位 Pod 的标签值或 Pod IP
  -profiler-dir <path>             (可选) 容器内 async-profiler 解压目录，默认 app/diag/async-profiler
  -container-output-dir <path>     (可选) 容器内结果输出目录，默认 app/diag/flamegraph
  -o <path>                        (可选) 本地输出基础目录，默认 ./output
  -l <path>                        (可选) 本地运行日志目录，默认 ./logs
  -id <name>                       (可选) 本地结果标识；传入后归档文件名固定为 <id>.tar.gz，默认空
  -duration <seconds>              (可选) 单次采样时长，默认 30
  -event <name>                    (可选) 采样事件，支持 cpu、alloc、lock、wall，默认 cpu
  -app <name>                      (可选) 应用名称，用于结果目录命名，默认自动推导
  -prefix <name>                   (可选) 输出文件名前缀，默认 flamegraph
  -ext <path>                      (可选) 本地 async-profiler 扩展包目录，默认 ./ext
  -dry-run                         (可选) 试运行，仅校验配置和执行计划，默认 false
  -h                               (可选) 显示帮助信息
  -v                               (可选) 显示版本号

功能说明:
  1. 通过 kubectl cp/exec 将 async-profiler 下发到目标容器并自动识别唯一 Java PID
  2. 采集 HTML 火焰图，并尽量补采 JFR 与 collapsed 原始数据以及 metadata.json
  3. 将容器内结果目录压缩后回传到本地输出目录，保留本地日志与容器内 asprof 日志
  4. 支持 dry-run 模式，只检查配置、定位和执行计划，不实际访问集群

示例:
  ./sy_profiler -c config.yaml -n default -pod app-0 -container app
  ./sy_profiler -c config.yaml -n default -instance user-service -container app -event wall -duration 60
  ./sy_profiler -c config.yaml -pod app-0 -container app -o ./output -id case001

输出文件:
  ./logs/sy_profiler_<timestamp>.log
  <output_dir>/<timestamp>/ 或 <output_dir>/<id>/async_profiler/
  <output_dir>/<timestamp>/<result>.tar.gz 或 <output_dir>/<id>/async_profiler/<id>.tar.gz
  归档内文件: <prefix>.html、<prefix>.jfr、<prefix>.collapsed、metadata.json、logs/*.log
```

## 配置文件说明

- `config.yaml` 主要定义 K8s 定位参数、容器内 profiler/结果目录、本地输出目录和采样参数
- CLI 参数会覆盖配置文件，适合临时切换 `pod`、`instance`、`event`、`duration` 和输出目录
- `ext` 目录需要放置 async-profiler 扩展包，脚本会根据容器架构选择合适压缩包下发

## 注意事项

- 容器内必须能执行 `sh`、`tar`、`tail`，并允许 attach 目标 Java 进程
- 若识别到多个 Java 进程，脚本会直接失败并要求人工指定或处理
- 本地 `./ext` 目录不存在时会自动创建，但 async-profiler 扩展包仍需提前准备
