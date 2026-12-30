# K8s Arthas 智能诊断平台 — 诊断中心设计

> 面向 Kubernetes 的全链路智能诊断与运维分析平台，通过 Diagnosis Agent Harness、Diagnosis Role Framework、Model Gateway、诊断 Skill、MCP 与受控平台工具，完成从问题描述、上下文解析、诊断计划、安全执行、Evidence 归集到版本化报告和知识候选的闭环；Java/JVM 与 Arthas 是平台的差异化核心能力，但不是唯一诊断域。

**文档版本**: v2.0
**创建日期**: 2026-05-23
**状态**: 当前权威

---

## 0. 权威边界

诊断中心是**高级人工诊断工作台与 Agent 失败回退入口**，不是第二套产品级 Agent 主线。

本文只负责：

- 快速诊断、参数化工具、场景执行和诊断角色工具回退。
- 人工选择目标、连接、容器、PID、能力和风险参数。
- 结果、原始输出、Evidence 引用、文件产物、报告展示和执行历史。
- Agent 无法解析 scope、能力不可用、模型降级或用户需要手工复核时的工作台承接。

本文不负责：

- Skill 导入、校验、发布、Workflow DSL 或 Capability Gateway；这些以 [`12-skill-registry-workflow-engine-gateway.md`](12-skill-registry-workflow-engine-gateway.md) 为权威。
- Diagnosis Agent Harness、Diagnosis Role Framework、Model Gateway、问题理解、诊断角色路由、产品级会话、Evidence Schema、版本化报告或知识候选；这些以 [`15-intelligent-diagnosis-agent-platform.md`](15-intelligent-diagnosis-agent-platform.md) 为权威。
- 数据表最终 Schema；字段和迁移以 [`06-data-model.md`](06-data-model.md) 为权威。

---

## 目录

1. [核心定位](#1-核心定位)
2. [工作台架构](#2-工作台架构)
3. [人工诊断能力模型](#3-人工诊断能力模型)
4. [能力治理引用](#4-能力治理引用)
5. [统一 Arthas 命令执行器](#5-统一-arthas-命令执行器)
6. [执行引擎与场景执行](#6-执行引擎与场景执行)
7. [快速诊断](#7-快速诊断)
8. [结果、产物与报告展示](#8-结果产物与报告展示)
9. [执行历史](#9-执行历史)
10. [Agent 失败回退](#10-agent-失败回退)

---

## 1. 核心定位

诊断中心统一承载人工深诊断操作，保留原有分散入口中的独有能力，但不复制产品 Agent 的分析主线。

```text
快捷入口 / 异常卡片 / Agent need_action
  → 诊断中心工作台
  → 选择 DiagnosisScope 当前实例或明确 Pod/连接
  → 快速诊断 / 参数化工具 / 场景方案 / 诊断角色工具回退
  → SafetyGate 与统一执行网关
  → task_logs.id（对外 run_id）
  → 原始结果 / Evidence 引用 / artifacts / 展示报告 / 执行历史
```

诊断中心面向熟悉运行时和工具细节的 Java 开发、SRE、性能工程师与平台管理员。用户可以明确控制命令、参数、采样时长、目标实例和风险确认；系统必须保留审计、超时、取消、产物下载和复盘入口。

---

## 2. 工作台架构

```text
┌──────────────────────────────────────────────────────────────┐
│  诊断中心 UI                                                  │
│  scope/实例选择 │ 快速诊断 │ 场景方案 │ 诊断角色工具 │ 结果 │ 历史  │
└──────────────────────────────────────────────────────────────┘
                              │
                              ▼
┌──────────────────────────────────────────────────────────────┐
│  诊断中心应用层                                               │
│  参数校验 │ 风险提示 │ 运行草稿 │ 状态轮询 │ 结果聚合 │ 产物索引  │
└──────────────────────────────────────────────────────────────┘
                              │
                              ▼
┌──────────────────────────────────────────────────────────────┐
│  能力治理与执行边界                                           │
│  Skill/Workflow/Capability Gateway/SafetyGate → Task Center   │
└──────────────────────────────────────────────────────────────┘
                              │
                              ▼
┌──────────────────────────────────────────────────────────────┐
│  受控工具                                                     │
│  Arthas │ profiler/JFR/Dump │ logs │ K8s │ system │ app tools │
└──────────────────────────────────────────────────────────────┘
```

诊断中心只消费已发布、当前用户可用且目标环境可执行的能力视图。能力注册、授权和执行交接属于 12 号文档；产品 Agent 如何选择能力属于 15 号文档。

---

## 3. 人工诊断能力模型

诊断中心保留扁平能力视图，通过 `category` 区分人工工作台中的使用方式。最终数据表和字段以 [`06-data-model.md`](06-data-model.md) 为准。

| 能力类型 | `category` | 人工执行方式 | 典型用途 |
|---|---|---|---|
| 快捷工具 | `quick` | 使用安全默认参数直接执行 | dashboard、thread、资源/日志快照 |
| 诊断模板 | `tool` | 展示参数表单并执行单能力 | trace、watch、日志查询、资源检查 |
| 场景方案 | `scenario` | 多步骤异步执行并显示进度 | CPU 高、慢请求、线程阻塞、GC、巡检 |
| 智能入口 | `ai` | 跳转或回到产品 Agent，不在诊断中心自建编排 | 问题理解、诊断角色路由、报告与知识候选 |

人工能力卡片至少展示：

- 名称、诊断域、说明、风险等级和预计耗时。
- 当前 scope/实例、容器、Java PID 和连接状态。
- 参数 Schema、默认值、枚举、必填项和示例。
- 能力来源、版本、发布状态、可用性和授权状态。
- 预期 Evidence、可能产物、超时、取消和清理策略。

---

## 4. 能力治理引用

诊断中心不定义第二套 Skill Registry、Workflow Engine 或 Gateway：

1. Skill 导入、校验、发布和版本由 [`12-skill-registry-workflow-engine-gateway.md`](12-skill-registry-workflow-engine-gateway.md) 管理。
2. 场景步骤由已发布 Workflow DSL 描述，诊断中心只渲染参数、确认点和运行进度。
3. MCP 与平台工具由 Capability Gateway 按授权、目标可用性和风险策略过滤。
4. 正式执行通过 SafetyGate 交接 Task Center，并生成可追踪的 `task_logs.id`；对外使用同一值作为 `run_id`。
5. 产品 Agent 生成的 `DiagnosisPlan` / `DiagnosisAction` 需要人工接管时，可预填诊断中心，但不能绕过上述治理链路。

---

## 5. 统一 Arthas 命令执行器

当前系统有多个 Arthas 命令入口；人工工作台必须复用统一执行器，避免安全、超时、脱敏、历史和审计逻辑分叉。

```python
class ArthasCommandExecutor:
    """统一的 Arthas 命令执行器"""

    @staticmethod
    def execute(connection, command, timeout_ms=None, skip_audit=False,
                skip_history=False, confirmed=False):
        """高危检查 → 超时 → 执行 → 脱敏 → 命令历史 → 审计日志"""

    @staticmethod
    def execute_batch(connection, commands, timeout_ms=None, fail_fast=True):
        """批量执行，供场景方案使用"""
```

| 类别 | 命令示例 | 默认超时 | 人工控制 |
|---|---|---:|---|
| 快捷查询 | `dashboard`、`thread` | 15–30s | 可停止、可查看原始输出 |
| 方法诊断 | `trace`、`watch` | 60s | 必须显示类、方法、表达式和影响 |
| 采样与 Dump | `profiler`、`jfr`、`heapdump` | 120s 或任务策略 | 必须确认、后台化并展示产物 |

`redefine`、`retransform`、`heapdump`、`profiler`、`logger` 等高风险能力必须显示影响、目标、预计时长、磁盘风险和取消/清理方式。

---

## 6. 执行引擎与场景执行

诊断中心发起任何诊断执行时，必须通过统一执行网关创建 `task_logs` 运行记录，写入 `execution_source='diagnosis_capability'`、`source_id`、`execution_type='diagnosis'`、`execution_mode`、`connection_snapshot_json`、`source_snapshot_json` 和 `params_json`。AI 分析统一写入 `result_json.ai_analysis`；异常中心形成闭环后由异常事件表引用 `task_logs.id`，不在运行主表预留 `anomaly_event_id`。

以上段落保留既有未提交的数据模型收敛内容；字段最终定义仍以 [`06-data-model.md`](06-data-model.md) 为准。

### 6.1 场景执行

场景方案采用异步执行 + HTTP 轮询。前端提交后立即获得 `run_id`，每 2 秒查询状态，展示当前步骤、已完成步骤、等待确认、错误、取消状态、结果摘要和产物。

```text
选择已发布场景
  → 校验 scope、实例、参数、权限和工具可用性
  → 展示步骤、风险、预计耗时和 Evidence 预期
  → 用户确认
  → Task Center 创建 run
  → 按 Workflow DSL 执行
  → 诊断中心轮询并展示步骤状态
  → 汇总原始结果、Evidence 引用和 artifacts
```

场景失败时必须保留已完成步骤、失败步骤、stderr/错误摘要、清理状态和可重试建议。失败不得伪造成无结果成功，也不得自动降级为任意 shell。

### 6.2 诊断角色工具回退

诊断角色工具回退用于用户明确知道需要执行的动作，或 Agent 返回 `need_action` / `needs_confirmation` / `capability_unavailable` 时人工接管。

- Agent 可以携带 scope、候选实例、能力 ID、参数草稿、风险说明和 Evidence 预期跳转诊断中心。
- 用户必须看到并确认最终目标、参数和风险；诊断中心不得直接重放模型生成的自由命令。
- 诊断中心执行后只把 `run_id`、Evidence 引用和产物索引返回 Agent 会话，不把展示摘要当作运行事实。

---

## 7. 快速诊断

快速诊断提供低门槛人工快照和常见问题入口，不在本文拥有自动 RCA、诊断角色编排或知识循环。

| 快速入口 | 默认动作 | 下一步 |
|---|---|---|
| CPU 高 | Pod/system CPU、JVM dashboard、top threads | 建议线程栈或 profiler 场景 |
| 内存上涨 | 容器内存、JVM memory、GC 概览 | 建议 JFR、class histogram 或 heapdump |
| 线程阻塞 | thread summary、BLOCKED/WAITING 线程 | 建议锁分析或目标线程栈 |
| GC 异常 | GC 次数/耗时、堆区快照、JVM 参数 | 建议 JFR 或 GC 日志分析 |
| 慢请求 | 应用性能线索、相关日志、入口方法 | 建议 trace/watch 或采样场景 |
| Pod 异常 | 状态、重启、资源、events、近期日志 | 建议 Kubernetes/系统资源诊断角色工具 |

P0 可使用安全默认阈值作为提示，不把阈值命中直接写成根因：CPU 80%、内存 90%、BLOCKED 线程 3、FGC 每分钟 2 次、响应时间 2 秒。异常卡片可打开诊断中心并预填上下文；自动触发、事件模型和产品 Agent 分析分别由对应权威文档定义。

---

## 8. 结果、产物与报告展示

诊断中心展示的是执行事实和报告视图，不重新定义 15 号文档的 Evidence/报告 Schema。

### 8.1 结果视图

- 运行状态、开始/结束时间、执行用户、scope 与实际实例快照。
- 每个步骤的输入摘要、原始 stdout/stderr、结构化结果和错误。
- `task_logs.id` 对应的 `run_id`、能力来源、版本、风险确认和审计引用。
- facts / inferences / unresolved_items 的只读展示；模型推理与运行事实必须视觉区分。

### 8.2 文件产物

- profiler/JFR/heapdump/thread dump/日志包等产物显示文件名、大小、校验值、生成时间和来源步骤。
- 下载必须经过授权和安全路径校验；大文件显示生成进度、保留期和清理状态。
- 产物删除或过期后保留元数据与审计记录，不伪造可下载状态。

### 8.3 报告展示

```text
┌─────────────────────────────────────────────────────────┐
│  诊断报告 vN                                             │
│  Scope / 实际 Pod / run_id / 时间 / 操作者               │
├─────────────────────────────────────────────────────────┤
│  Facts：可追踪执行事实与产物                              │
│  Inferences：诊断角色/规则/模型解释与置信度                   │
│  Unresolved：证据缺口、冲突项和下一步                     │
│  Recommendations：建议、风险和验证方式                   │
│  Similar Cases：已审核案例引用                            │
│                                                         │
│  [查看原始结果] [下载产物] [导出 Markdown] [打开 Agent]  │
└─────────────────────────────────────────────────────────┘
```

报告版本、案例和知识候选由 [`15-intelligent-diagnosis-agent-platform.md`](15-intelligent-diagnosis-agent-platform.md) 定义。诊断中心只负责显示、导出、跳转和人工复核。

---

## 9. 执行历史

执行历史按权限展示人工与 Agent 发起的正式运行，默认支持：

- 按时间、用户、cluster、namespace、scope、实际 Pod、诊断域、能力、状态和风险筛选。
- 查看运行详情、步骤、参数快照、连接快照、原始结果、Evidence 引用、产物和审计记录。
- 从历史运行重新打开同一能力；重新执行前必须重新解析当前实例、权限、工具版本和风险，不能复用失效连接或静默重放高风险参数。
- 从历史运行打开关联 Agent 会话、报告版本或案例；不存在关联时明确显示“仅人工运行”。
- 取消、超时、失败和部分成功都保留真实状态，禁止只展示最终摘要而隐藏中间失败。

---

## 10. Agent 失败回退

Diagnosis Agent Harness 出现以下情况时应回退诊断中心，而不是创建第二套工具调用逻辑：

1. `DiagnosisScope` 无法唯一解析，需要用户选择 workload、Pod、容器或 Java PID。
2. 能力未分发、版本不匹配、授权不足或目标环境缺少前置条件。
3. 中高风险动作需要用户查看具体参数、影响范围和产物风险。
4. Model Gateway 不可用、输出校验失败或 Evidence 不足，需要人工诊断角色判断。
5. 用户希望直接查看原始输出、手工调整参数或执行高级 Arthas 操作。

回退完成后，诊断中心把正式 `run_id` 和 Evidence/产物引用返回 `/api/agent/*` 会话。问题理解、诊断角色协调、报告版本和记忆候选仍由 15 号文档定义。
