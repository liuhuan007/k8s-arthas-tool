---
工具名称: 日志关键字检索工具
英文名称: log_search
---

# 日志关键字检索工具

> 日志和压缩日志关键字、正则、表达式检索

## 功能概述

支持普通文本与 ZIP 日志关键字检索及聚合分析。提供字符串、正则、通配符和函数表达式四种匹配模式，支持上下文行显示、时间趋势聚合和多种输出格式（HTML/JSON/CSV）。

## 快速开始

```bash
./log-search -d ./logs -k "ERROR" -f html -o ./output
```

## 使用场景

- 日志排查与关键字检索
- 错误/异常关键字快速定位
- 日志时间趋势聚合分析

## 完整帮助输出

```text
========================================
日志关键字检索工具 [v3.6.9]
========================================

用法:
  ./log_search -d <目录> [-k <关键字>] [-m <模式>] [-i] [-ext <后缀>] [-f <输出格式>] [-w <并发数>] [-o <输出目录>]
  ./log_search -d <目录> -k "<逻辑表达式>" [-A <后行数>] [-B <前行数>] [-C <上下文行数>]

参数说明:
  -d string  (必填) 扫描目录、文件或路径通配符，支持多个目标以逗号分隔
  -k string  (可选) 搜索关键字或表达式，默认 ERROR
  -pm string (可选) 处理模式，支持 memory/disk，默认 memory
  -m string  (可选) 匹配模式，支持 s(字符串)、r(正则)、w(通配符)、f(函数)，默认 s
  -i         (可选) 传入后区分大小写；默认不传表示忽略大小写
  -ext string(可选) 指定后缀过滤，逗号分隔
  -p string  (可选) 文件名通配符过滤，支持 * ? 通配符，例如 *-info-* 或 *-error*.log
  -f string  (可选) 输出格式，支持 html/json/csv，逗号分隔，默认 html
  -w int     (可选) 并发 worker 数量，默认 CPU 核数 8
  -tb int    (可选) 时间聚合桶大小，单位分钟，默认 5；支持 1、5、10 等正整数，传 1 表示分钟级显示
  -o string  (可选) 输出目录，默认 ./output
  -A int     (可选) 显示匹配行之后的行数，默认 0
  -B int     (可选) 显示匹配行之前的行数，默认 0
  -C int     (可选) 显示匹配行前后的行数，默认 0；设置后会覆盖 -A/-B
  -ts string (可选) 指定时间范围趋势开始时间，格式 HH:mm，默认 07:00
  -te string (可选) 指定时间范围趋势结束时间，格式 HH:mm，默认 10:00
  -v         (可选) 显示版本信息
  -h         (可选) 显示帮助

关键字模式:
  -m s -k "ERROR"                       普通字符串包含匹配
  -m r -k "^FATAL.*[0-9]{4}"            正则匹配
  -m w -k "Null*ception"                通配符匹配
  -m f -k "and(ERROR, Database)"        函数表达式匹配
  -m f -k "or(ERROR, WARN)"             函数 OR 匹配
  -m f -k "not(ERROR, DEBUG)"          函数 NOT 匹配
  -m f -k "and(ERROR, or(Database, MySQL))" 组合表达式

功能说明:
  1. 递归扫描普通文本文件与 ZIP 压缩包内文件
  2. 支持 -d 指定目录、文件、路径通配符或多个目标
  3. 支持字符串、通配符、正则、函数表达式四种匹配模式
  4. 函数表达式仅在 -m f 时生效，避免与普通字符串冲突
  5. 支持上下行显示（-A/-B/-C）
  6. 默认输出 HTML，可通过 -f 选择 HTML、JSON、CSV，支持多种格式同时输出
  7. 支持按 1 分钟或任意正整数分钟粒度聚合命中结果的时间分布
  8. 支持全天趋势与指定时间范围趋势，指定范围默认 07:00-10:00
  9. 处理前预统计待处理文件总数，并在处理过程中展示进度
  10. 支持 memory/disk 两种处理模式；默认 memory，内存不足时可手动切换到 disk
  11. disk 模式会将临时结果写入 output/tmp，并在该目录所在磁盘使用率达到 98% 时终止并清理本次临时文件
  12. 生成独立运行日志，便于回溯问题

示例:
  简单示例:
  ./log_search -d ../log -k "NullPointer"
  ./log_search -d ../log -k "error"                     # 默认忽略大小写匹配 ERROR/error/Error
  ./log_search -d ../log -k "ERROR" -i                  # 传入 -i 后区分大小写，只匹配完全同大小写内容
  ./log_search -d ../log -k "ERROR" -A 5 -B 2
  ./log_search -d ../log -k "ERROR" -C 2                # 默认忽略大小写并展示命中前后 2 行
  ./log_search -d ../log -k "ERROR" -f html,json

  复杂示例:
  ./log_search -d ../log -pm memory -k "ERROR"          # 显式指定内存模式，适合中小规模日志
  ./log_search -d ../log -pm disk -k "ERROR"            # 手动切换持久化模式，适合大日志量或 memory OOM 后重试
  ./log_search -d ../log -pm disk -k "ERROR" -f html,json # disk 模式下同时输出 HTML 和 JSON
  ./log_search -d ../log -m w -k "Null*ception"
  ./log_search -d ../log -m r -k "^FATAL.*[0-9]{4}"
  ./log_search -d ../log -m f -k "and(ERROR, Database)"
  ./log_search -d ../log -m f -k "or(ERROR, WARN, INFO)"
  ./log_search -d ../log -m f -k "not(ERROR, DEBUG)"
  ./log_search -d ../log -m f -k "and(ERROR, or(Database, MySQL))"
  ./log_search -d ../log -m f -k "or(and(ERROR, Database), and(INFO, dynamic))"
  ./log_search -d ../log -m f -k "and('\"applicationName\":\"dynamic7018624116346405796\"', ERROR)"
  ./log_search -d ../log -m f -k "and(\"name='demo' and key=\\\"v1\\\"\", ERROR)"
  ./log_search -d ../log -k "and(ERROR)"      # 默认按普通字符串处理
  ./log_search -d ../log -k "ERROR" -p "*-info-*"  # 只扫描文件名包含 -info- 的日志
  ./log_search -d "../log/*-info*" -k "ERROR"    # 只扫描路径通配符命中的日志
  ./log_search -d ../log -k "ERROR" -ts 09:00 -te 18:00 -tb 1  # 指定趋势时间范围并按分钟级显示
  ./log_search -d ../log -k "ERROR" -p "*-error*.log"  # 只扫描文件名匹配 *-error*.log 的日志

输出文件:
  默认仅输出以下文件:
  log_search_result_<时间戳>.html
  如通过 -f 选择其他格式，还可输出:
  log_search_result_<时间戳>.csv
  log_search_result_<时间戳>.json
  log_search_result_<时间戳>.html
  若使用 -pm disk，还会在 ./output/tmp 下生成本次运行的临时结果文件；正常结束或因 98% 磁盘阈值中止时会自动清理
```

## 输入/输出

| 项 | 说明 |
|----|------|
| 输入 | 日志目录、日志文件、ZIP 压缩日志 |
| 输出 | HTML / JSON / Excel 检索结果及趋势图 |

## 注意事项

- 适合先做粗筛，再交给专项分析工具深挖
- ZIP 文件支持流式读取，无需解压
- 大量文件建议使用 `-pm disk` 模式降低内存占用
