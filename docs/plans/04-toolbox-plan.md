# 工具箱实施计划

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:executing-plans to implement this plan task-by-task.

**Goal:** 工具箱中心负责登记工具包（toolbox packages）：工具类型、版本、来源地址、本地缓存、安装路径、校验信息和启停状态。不包含"工具自动升级/Arthas 版本升级/Tunnel 升级"等升级能力。

**Architecture:** 工具箱是聚合管理入口，不为每个 UI 分组新建表。二进制工具、脚本和 Arthas/JVM 快捷诊断分别复用 `tool_packages`、`script_templates`、`diagnosis_capabilities`，真实执行统一进入任务中心。

**Tech Stack:** Python, Flask, SQLite, pytest

---

## 1. 目标

工具箱中心负责登记工具包（toolbox packages）：工具类型、版本、来源地址、本地缓存、安装路径、校验信息和启停状态。不包含"工具自动升级/Arthas 版本升级/Tunnel 升级"等升级能力。Arthas JAR 分发只作为"安装/补齐工具"能力，不做版本升级闭环。

## 2. 架构

工具箱中心负责工具包生命周期，并聚合展示脚本模板和快捷诊断。任务中心负责 run、调度、日志和产物；诊断中心负责诊断入口与解释；工具箱不得维护第二套执行记录。

权威来源：

| 工具箱分组 | 权威表 | `execution_source` |
|---|---|---|
| 二进制/离线工具 | `tool_packages` + `tool_package_artifacts` | `tool_package` |
| Python/Shell 脚本 | `script_templates` | `script_template` |
| Arthas/JVM 快捷动作 | `diagnosis_capabilities` | `diagnosis_capability` |
| 一次性 AI 脚本 | 不入工具箱 | `inline_script` |

最终 Schema 直接删除 `script_tools`、`quick_actions`、`tool_distributions`，分发历史只使用 `tool_package_distributions`。本系统不考虑旧表数据迁移或兼容读取。

任务中心选择工具箱来源并形成真实运行闭环的详细执行计划：`docs/superpowers/plans/2026-07-17-task-center-toolbox-closed-loop-implementation-plan.md`。

## 3. 工具包表设计

### 3.1 `tool_packages` 逻辑版本表

`tool_packages` 一行只表示一个逻辑工具版本。当前代码中的文件、sha256、安装路径、入口和 `artifacts_json` 在方案 C 中移出主表。

| 字段 | 类型 | 约束/默认值 | 说明 |
|---|---|---|---|
| `id` | INTEGER | PRIMARY KEY AUTOINCREMENT | 工具包 ID |
| `tool_key` | TEXT | NOT NULL | 稳定工具标识，例如 `k8s_scan` |
| `name` | TEXT | NOT NULL | 展示名称，同一工具不同版本可重复 |
| `description` | TEXT | NULL | 描述 |
| `source_type` | TEXT | DEFAULT `'local'` | 来源类型 |
| `source_url` | TEXT | NULL | 来源 URL |
| `version` | TEXT | NOT NULL | 可执行版本，与 `tool_key` 组成唯一约束 |
| `tool_type` | TEXT | DEFAULT `'generic'` | 工具类型 |
| `usage_markdown` | TEXT | NULL | 工具使用说明 |
| `source_manifest_json` | TEXT | DEFAULT `'{}'` | 版本级参数 Schema、证据 Schema 和通用说明 |
| `is_builtin` | INTEGER | DEFAULT 0 | 是否内置工具 |
| `status` | TEXT | DEFAULT `'active'` | 状态 |
| `created_by` | INTEGER | FK → `users.id` ON DELETE SET NULL | 创建用户 |
| `created_at` | TIMESTAMP | DEFAULT CURRENT_TIMESTAMP | 创建时间 |
| `updated_at` | TIMESTAMP | DEFAULT CURRENT_TIMESTAMP | 更新时间 |

唯一约束：`UNIQUE(tool_key, version)`。

初始化逻辑直接按最终字段创建 `tool_packages`，不再创建 `checksum/sha256/file_path/install_path/artifacts_json/supported_systems_json/launch_command` 等制品字段，也不保留逐列 `ALTER TABLE` 的兼容分支。上传或同步新版本必须创建新行。

### 3.2 `tool_package_artifacts` 不可变制品表

每个版本可以包含多个系统/架构 artifact，但任务和分发必须固定其中一个：

| 字段 | 类型 | 说明 |
|---|---|---|
| `id` | INTEGER | artifact ID |
| `package_id` | INTEGER | 所属逻辑版本 |
| `artifact_key` | TEXT | 版本内稳定键，例如 linux-x64 |
| `os` / `arch` | TEXT | 目标平台 |
| `file_path/file_name/file_size` | TEXT / INTEGER | 本地制品 |
| `sha256` | TEXT | 唯一制品校验值 |
| `install_path` | TEXT | Pod 内原始制品路径 |
| `archive_type/extract_dir/executable_path` | TEXT | 解压与入口信息 |
| `launch_command` | TEXT | 真实执行命令，不得指向压缩包 |
| `status/verified_at` | TEXT / TIMESTAMP | 生命周期与校验时间 |

唯一约束：`UNIQUE(package_id, artifact_key)`。已存在 artifact 的可执行字段不可覆盖；内容变化必须创建新的 package 版本。

## 4. 任务分解

### 任务 P0-5.1：工具包分发结果标准化

**文件：**
- 修改：`api/task_center.py`
- 修改：`static/js/app-ui.js`
- 测试：`tests/test_task_center_toolchain.py`

**需求：**
- 分发返回 install_path、sha256、pod 校验结果
- 分发请求必须携带明确 `artifact_id`，并校验 artifact 属于 URL 中的 package
- UI 展示最近分发状态
- 失败时展示 kubectl stderr
- 不实现工具升级流程，只记录当前分发文件和校验结果
- 主分发、详情、批量、重试和预检只读写 `tool_package_distributions`
- `tool_package_distributions` 只关联 `artifact_id`，不保留可由 artifact 推导的 `package_id`
- 删除 `tool_distributions` 的 Schema 和调用，不迁移其中的试验记录

### 任务 P0-5.2：内置诊断内容按来源分流

**文件：**
- 修改：`api/task_center.py`
- 修改：`backend/core/diagnosis_capabilities.py`
- 测试：`tests/test_task_center_toolchain.py`
- 测试：`tests/test_toolbox.py`

**分流规则：**
- CPU 高负载、Trace、Watch、Jad、线程和 JVM 快捷动作进入 `diagnosis_capabilities`
- 真实 Python/Shell 采集脚本进入 `script_templates`
- CPU 火焰图等二进制工具入口引用 `tool_packages`
- 一次性 AI 生成脚本保持 `inline_script`，用户确认后执行，不自动进入模板库
- 只有步骤说明或 `echo` 的示例不初始化为可执行模板
- 内置模板使用唯一约束和幂等 upsert，重复启动不产生重复数据

### 任务 P0-5.3：任务执行与审计打通

**文件：**
- 修改：`api/task_center.py`
- 修改：`services/audit_service.py`
- 测试：`tests/test_task_audit.py`

**需求：**
- 每次任务执行写 audit_logs
- 记录 user_id、目标 Pod、任务名、执行模式、状态

## 5. 执行顺序

### Sprint 3：工具链 + 任务 + 审计 + Namespace 授权

本 Sprint 不加入升级能力；重点是工具链/任务稳定性、审计闭环，以及账号到 namespace 的精细授权。

1. P0-7.1 设计并迁移用户 Namespace 授权表
2. P0-7.2 新增 Namespace 授权 API
3. P0-7.3 统一 Namespace 权限校验函数
4. P0-7.4 用户管理页面支持 Namespace 授权配置
5. P0-7.5 Namespace 授权审计
6. P0-5.1 工具包分发结果标准化（不做升级能力）
7. P0-5.2 内置诊断模板补齐
8. P0-5.3 任务执行与审计打通
9. P0-6.1 敏感命令确认机制
10. P0-6.2 审计字段补强

## 6. 验收标准

- [ ] 工具包分发结果标准化完成
- [ ] 内置诊断模板补齐 P0 清单
- [ ] 任务执行与审计打通
- [ ] 敏感命令确认机制实现
- [ ] 审计字段补强完成
- [ ] Namespace 授权功能完整
- [ ] 新建数据库不存在 `script_tools/quick_actions/tool_distributions`
- [ ] 工具箱脚本和快捷动作均生成真实 `task_logs.id`，并以同一值作为 `run_id`，不再模拟成功
- [ ] 工具包成功分发记录包含 `local_sha256/pod_sha256/pod_check_status`

## 7. 后续演进

### Phase P1：增强体验与金融级安全能力

- 方法 monitor / stack 支持
- 诊断模板保存与复用
- 热修复审批和回滚
- 历史趋势和诊断报告

### Phase P2：生态扩展

- Arthas Tunnel Server 模式
- 批量诊断
- 外部系统集成（TAPD/工单集成、IDE 插件协议）
