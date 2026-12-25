---
工具名称: 全景诊断信息采集入口
英文名称: diag_flow
---

# 全景诊断信息采集入口

> 统一调度全景诊断场景和子脚本的入口程序。

## 功能概述

- 扫描 `config/scenes` 下的场景配置，按场景输出可执行清单和帮助信息
- 根据 `-s` 选择单个场景，统一完成参数映射、环境变量展开和子脚本调用
- 自动解析 `tools`、`output`、`logs` 目录，作为各子脚本的标准运行上下文
- 支持根帮助和场景帮助两级说明，便于在入口侧查看子脚本参数透传关系

## 使用场景

- 希望把 `k8s_scan`、`db_scan`、`redis_scan` 等脚本按场景串起来统一执行
- 需要把同一套输出目录、日志目录和工具目录约束下发给多个诊断脚本
- 需要先查看场景参数、脚本映射和调用示例，再决定执行哪个场景

## 处理流程简图

```text
读取 config.yaml
  -> 构建入口运行上下文
  -> 扫描 config/scenes 场景配置
  -> 根据 -s 选择单个场景
  -> 展开默认参数与透传参数
  -> 按 steps 顺序调度子脚本
  -> 子脚本结果输出到 output/，入口日志输出到 logs/
```

## 快速开始

```bash
./diag_flow -s <scene_name>
```

## 命令行帮助

```text
========================================
全景诊断信息采集入口 [v1.0.2]
========================================

用法:
  ./diag_flow [-c <config.yaml>] -s <scene_name> [params...]
  ./diag_flow -s <scene_name> -h

参数说明:
  -c string  (可选) 主配置文件路径，默认 config.yaml
  -s string  (必填) 要执行的场景名称，对应场景配置中的 name
  -h         (可选) 显示根帮助；与 -s 一起使用时显示场景帮助
  -v         (可选) 显示版本信息
  [params]   (可选) 透传给目标场景脚本的参数，格式为 -key value

功能说明:
  1. 扫描 config/scenes 下的场景配置并按场景分组展示
  2. 根据 -s 选择单个场景执行，统一完成参数映射、环境变量展开和脚本调度
  3. 默认使用入口目录下的 config.yaml，并自动解析 tools、output、logs 目录
  4. 支持查看场景级帮助，展示参数定义、脚本映射和调用示例

示例:
  ./diag_flow -s <scene_name>
  ./diag_flow -c ./config.yaml -s <scene_name> -param value
  ./diag_flow -s <scene_name> -h

输出文件:
  logs/diag-flow_<timestamp>.log
  output/<scene_name>/ 或各子脚本约定的结果目录
```

## 配置文件说明

- `config.yaml` 定义入口的基础路径，如 `scene_dir`、`tools_dir`、`output_dir`、`log_dir`
- `config/scenes/*.yaml` 定义可执行场景、步骤顺序、参数映射和脚本透传规则
- 场景内脚本的实际参数仍由各子工具自己的 `config.yaml` 或 CLI 参数控制

## 注意事项

- 入口一次只执行一个场景，不会并发执行多组脚本
- 实际输出物以场景内子脚本约定为准，入口侧主要负责调度和统一日志
- 若要查看某个场景的细粒度参数，使用 `./diag_flow -s <scene_name> -h`
