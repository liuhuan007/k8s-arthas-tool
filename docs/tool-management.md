# 工具管理说明

工具管理用于维护可分发到 Pod 的诊断工具包，例如 Arthas、async-profiler、jattach 以及自定义二进制工具。

## 本地目录

- 手工上传的工具保存到 `data/tool_packages/`。
- 参考工具同步保存到 `data/tool_packages/catalog/<tool_type>/<tool_name>/<system>/`。
- 每个工具记录会保存主文件信息，并通过 `artifacts_json` 保存多系统文件清单。

## 工具元数据

二进制工具建议维护以下字段：

- `supported_systems`：工具支持的系统/架构，例如 `linux-x64`、`linux-arm64`。
- `artifacts`：每个系统对应的文件、下载来源、本地路径、sha256 和安装路径。
- `usage_markdown`：工具使用方法或排障 runbook，前端卡片会展示首行说明。
- `launch_command`：工具常用启动命令，便于分发后快速复制执行。
- `install_path`：分发到 Pod 内的目标路径，必须是安全的绝对路径。

## 多系统分发

分发工具时，前端会展示“系统版本”选择器。用户选择 `linux-arm64` 时，后端只会分发该系统对应的 artifact；如果该系统文件不存在，会直接失败，不会静默回退到 `linux-x64`，避免架构混发。

未指定系统版本时，后端按 `linux-x64`、`universal`、任意可用 artifact 的顺序自动选择，兼容历史单文件工具包。

## 使用方法维护

上传或编辑工具时，建议把以下内容写入 `usage_markdown`：

1. 适用场景：例如 CPU 火焰图、JVM 连接、线程分析。
2. 分发路径：例如 `/tmp/arthas/arthas-boot.jar`。
3. 启动命令：例如 `java -jar /tmp/arthas/arthas-boot.jar`。
4. 验证命令：例如 `ls -lh <path>` 或工具自带 `--version`。
5. 风险提示：例如是否会采样 CPU、是否生成大文件。

## 参考目录同步

“同步参考工具”会读取后端内置参考目录并下载到本地工具目录。若目标文件已经存在且大小大于 0，同步会直接复用本地缓存并登记数据库，不会强制重新联网下载。当前实现已具备多 artifact、使用说明、启动命令和分发选择能力；如果需要完全对齐飞书工具表，需要先确保飞书文档读取依赖可用，再把真实表格内容导入 `_REFERENCE_TOOL_CATALOG`。

## 飞书表格导入

如果飞书 API 读取不可用，可以在工具管理页面点击“导入目录”，把飞书表格导出的 JSON 或 CSV 粘贴进去。导入接口支持后端标准字段，也支持常见中文字段名：

- `工具名称` / `名称` → `name`
- `工具类型` / `类型` → `tool_type`
- `下载地址` / `URL` → `source_url`
- `支持系统` / `支持环境` → `supported_systems`
- `使用方法` / `使用说明` → `usage_markdown`
- `启动命令` / `执行命令` → `launch_command`
- `多系统文件` / `文件清单` → `artifacts`

勾选“导入后立即下载/登记到本地工具目录”时，导入会复用与“同步参考工具”相同的下载、缓存、解包和数据库登记逻辑。

CSV 示例：

```csv
工具名称,工具类型,下载地址,支持系统,安装路径,使用方法,启动命令
demo-tool,generic,https://example.com/demo,"linux-x64, linux-arm64",/tmp/arthas/demo-tool,run demo,/tmp/arthas/demo-tool --help
```

## 当前本地参考工具

以下文件已按当前参考目录下载到本地 `data/tool_packages/catalog/`。该目录属于运行时数据，默认被 `.gitignore` 排除，不随代码提交。

| 工具 | 系统 | 本地文件 | SHA256 |
| --- | --- | --- | --- |
| Arthas | universal | `data/tool_packages/catalog/arthas/arthas-boot/universal/arthas-boot.jar` | `8d02447b3f0143ba84fd1c294a3b009bd0202fb1d97687809f14255dd60b6b28` |
| async-profiler | linux-x64 | `data/tool_packages/catalog/async-profiler/async-profiler/linux-x64/async-profiler-2.10-linux-x64.tar.gz` | `5ce4aed3d7e941f39ea11f31e25c89d14ee7c09e71abae6ecc847cc4a4fd8c32` |
| async-profiler | linux-arm64 | `data/tool_packages/catalog/async-profiler/async-profiler/linux-arm64/async-profiler-2.10-linux-arm64.tar.gz` | `897da03c67c6d5032c7299e3ba35e81330dd4fca102a84ac672ce2c0522520de` |
| jattach | linux-x64 | `data/tool_packages/catalog/jattach/jattach/linux-x64/jattach-linux-x64` | `a08cb795a1e8d11ea6c2dd6adf8c9edead9a7c3bbca07681dad79cc3eaec0ef4` |
| jattach | linux-arm64 | `data/tool_packages/catalog/jattach/jattach/linux-arm64/jattach-linux-arm64` | `a2b015914a1e7db4387884d68e5970e2473aea26e3309153644ce2d66a046293` |
