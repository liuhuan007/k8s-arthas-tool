# K8s Arthas 智能诊断平台 — Skill Registry + Workflow Engine + Capability Gateway

> 面向 Kubernetes 的全链路智能诊断与运维分析平台，通过 Diagnosis Agent Harness、Diagnosis Role Framework、Model Gateway、诊断 Skill、MCP 与受控平台工具，完成从问题描述、上下文解析、诊断计划、安全执行、Evidence 归集到版本化报告和知识候选的闭环；Java/JVM 与 Arthas 是平台的差异化核心能力，但不是唯一诊断域。

## 从工具到可执行能力

| 使用者 | 先确认 | 操作与失败处理 |
|---|---|---|
| Skill 维护者 | 来源、版本、包内容与参数约束 | 导入后先校验，再发布。修改脚本或资源也要重新核对包摘要 |
| 接入管理员 | 目标 MCP 服务、认证方式、可见工具和允许范围 | 先验证连接与目录，再核对当前用户权限。禁止将令牌写入日志或示例 |
| 任务执行人 | 已发布版本、目标和风险 | 查看预检与确认要求。拒绝或缺依赖时修正原因，不重放已提交任务 |
| 审计人员 | 能力版本、操作者、目标与运行编号 | 从[任务中心](04-task-center.md)查实际记录，模型文本不能证明工具执行过 |

[注册表路由](../../api/skills.py)给出现有接口，[外部 MCP](../references/external-mcp-integration.md)区分设计与启用条件。下文工作流、界面草图和分期计划描述设计范围，运行时能力以注册和授权结果为准。

## 权威边界

本文只负责 Skill 导入/校验/发布、Workflow/DSL 执行、能力注册、MCP/平台工具暴露、授权与可用性过滤、SafetyGate 集成、审计和 **Task Center 执行交接**。

本文不负责产品级 Agent 会话、诊断角色协调、问题理解、诊断报告或记忆；这些以 [`15-intelligent-diagnosis-agent-platform.md`](15-intelligent-diagnosis-agent-platform.md) 为权威。诊断中心如何提供人工场景执行与诊断角色工具回退，以 [`03-diagnosis-center.md`](03-diagnosis-center.md) 为权威。

> 兼容历史名称 `Agent Tool Gateway` 仅用于说明既有接口来源；平台级权威边界统一称为 `Capability Gateway`。

---

## 0. P0范围定义

### 0.1 各模块P0范围

| 模块 | P0范围 | 说明 |
|------|--------|------|
| **Skill Registry** | 导入、校验、发布到capabilities | 管理态核心 |
| **Workflow Engine** | DSL步骤执行、错误处理、执行记录 | 执行态核心 |
| **Capability Gateway** | 能力注册、参数校验、授权/可用性过滤、SafetyGate、审计和 Task Center 交接 | 平台能力治理核心 |
| **Skill管理中心** | 内置/自定义/导入Skill管理 | 管理界面 |

### 0.2 P0必须实现的API

| API | 说明 |
|-----|------|
| `POST /api/skills/registry/import` | 导入Skill |
| `POST /api/skills/registry/{id}/publish` | 发布Skill |
| `POST /api/skills/orchestrator/execute` | compatibility-only 适配器：委托 Capability Gateway → SafetyGate → Task Center，创建 `task_logs.id`（对外 `run_id`）和 shared `run_context`；不是独立 Workflow 执行入口 |
| `POST /api/capability-gateway/tools/{tool_name}/execute` | 受控执行工具；旧接口仅做兼容适配 |

### 0.3 技能来源：GitHub 开源 + 团队自研

技能既可来源于 **GitHub 开源项目**，也可由 **团队自行开发**，二者经同一套受治理生命周期（导入 / 校验 / 发布 / 版本）进入平台：

| 来源 | 示例 | 入库方式 |
|------|------|----------|
| GitHub 开源 | async-profiler、社区 Arthas 诊断脚本与 Playbook、开源巡检/采集工具 | 作为 `tool_package` 或 `diagnosis_capability` 导入，固定版本与 `sha256` |
| 团队自研 | 内部诊断经验沉淀的 Skill / Workflow DSL / 脚本模板 | 在 Skill Registry 登记、校验、发布，不可变版本 |

MVP 不交付完整 Skill 包市场、自动发布流水线或社区评分/检索；来源治理的权威约束见 [`MVP_ARCHITECTURE.md`](../MVP_ARCHITECTURE.md) [§2.2](12-skill-registry-workflow-engine-gateway.md#22-skill来源) 与本文各章节。

---

## 1. 核心抽象概述

### 1.1 三个核心问题

| 问题 | 解决方案 | 核心抽象 |
|------|---------|---------|
| 系统如何向 Agent、诊断中心、任务定义和 MCP 暴露能力？ | 通过统一注册、过滤和受控执行边界 | **Capability Gateway** |
| 诊断能力如何管理？ | 导入、校验、版本化、发布 | **Skill Registry** |
| DSL流程怎么执行？ | DSL步骤编排 + 执行引擎 | **Workflow Engine** |

### 1.2 架构定位

```
┌─────────────────────────────────────────────────────────────────────────────────┐
│                                    Agent层                                      │
│  ┌─────────────────────────────────────────────────────────────────────────┐   │
│  │                    CodeBuddy Agent SDK                                  │   │
│  │                         │                                               │   │
│  │                         ▼                                               │   │
│  │               ┌─────────────────────┐                                   │   │
│  │               │  Capability Gateway │  ← 所有调用方只能使用受控能力     │   │
│  │               └─────────────────────┘                                   │   │
│  └─────────────────────────────────────────────────────────────────────────┘   │
│                                    │                                            │
│                                    ▼                                            │
├─────────────────────────────────────────────────────────────────────────────────┤
│                                   执行层                                        │
│  ┌─────────────────────────────────────────────────────────────────────────┐   │
│  │                      Workflow Engine                                     │   │
│  │                    (DSL步骤执行 + 错误处理)                               │   │
│  └─────────────────────────────────────────────────────────────────────────┘   │
│                                    │                                            │
│                                    ▼                                            │
├─────────────────────────────────────────────────────────────────────────────────┤
│                                   注册层                                        │
│  ┌─────────────────────────────────────────────────────────────────────────┐   │
│  │                       Skill Registry                                    │   │
│  │              (导入 + 校验 + 版本化 + 发布到 capabilities)                │   │
│  └─────────────────────────────────────────────────────────────────────────┘   │
│                                    │                                            │
│                                    ▼                                            │
├─────────────────────────────────────────────────────────────────────────────────┤
│                                   存储层                                        │
│  ┌─────────────────────────────────────────────────────────────────────────┐   │
│  │              diagnosis_capabilities (扁平主表)                           │   │
│  │              task_logs (执行日志)                                        │   │
│  │              audit_logs (审计日志)                                       │   │
│  └─────────────────────────────────────────────────────────────────────────┘   │
└─────────────────────────────────────────────────────────────────────────────────┘
```

---

## 2. Skill管理中心

### 2.1 设计目标

Skill管理中心提供完整的Skill生命周期管理，支持三种来源的Skill统一管理。

### 2.2 Skill来源

| 来源 | 说明 | 适用场景 | 管理权限 |
|------|------|---------|---------|
| **内置Skill** | 系统随版本发布 | JVM Dashboard、CPU飙高、线程死锁 | 系统预置，不可删除 |
| **管理员自定义Skill** | 管理员在UI上传/编辑 | 企业内部诊断流程 | 管理员可增删改 |
| **外部导入Skill** | 从Git/目录/压缩包导入 | 团队共享、版本迁移 | 管理员可导入 |

### 2.3 Skill生命周期

```
┌─────────────────────────────────────────────────────────────────────────────────┐
│                          Skill 生命周期状态机                                    │
├─────────────────────────────────────────────────────────────────────────────────┤
│                                                                                   │
│   ┌──────────┐     ┌──────────┐     ┌──────────┐     ┌──────────┐             │
│   │  草稿    │────▶│  校验中  │────▶│  测试中  │────▶│  已发布  │             │
│   │ (Draft)  │     │(Validat) │     │(Testing) │     │(Published)│             │
│   └──────────┘     └──────────┘     └──────────┘     └──────────┘             │
│        │               │                │                  │                     │
│        │               │                │                  │                     │
│        ▼               ▼                ▼                  ▼                     │
│   ┌──────────┐   ┌──────────┐   ┌──────────┐       ┌──────────┐              │
│   │  已删除  │   │  校验失败│   │  测试失败│       │  已归档  │              │
│   │(Deleted) │   │(Failed)  │   │(Failed)  │       │(Archived)│              │
│   └──────────┘   └──────────┘   └──────────┘       └──────────┘              │
│                                                                                   │
└─────────────────────────────────────────────────────────────────────────────────┘
```

### 2.4 Skill来源管理

#### 2.4.1 内置Skill

```python
# 内置Skill定义（随代码发布）
BUILTIN_SKILLS = [
    {
        "name": "jvm-dashboard",
        "version": "1.0.0",
        "source": "builtin",
        "category": "quick",
        "level": 1,
        "description": "查看JVM运行概况",
        "arthas_command": "dashboard -n 1",
        "risk_level": "low"
    },
    {
        "name": "cpu-high-diagnosis",
        "version": "1.0.0",
        "source": "builtin",
        "category": "performance",
        "level": 2,
        "description": "排查CPU飙高问题",
        "dsl": "steps: [...]",  # 执行DSL
        "risk_level": "medium"
    },
    # ... 更多内置Skill
]
```

#### 2.4.2 管理员自定义Skill

```
┌─────────────────────────────────────────────────────────────────────────────────┐
│  ⚙️ Skill管理中心 - 管理员自定义Skill                                            │
├─────────────────────────────────────────────────────────────────────────────────┤
│                                                                                   │
│  ┌─────────────────────────────────────────────────────────────────────────┐   │
│  │  📋 Skill列表                                                            │   │
│  │  ┌─────────────────────────────────────────────────────────────────┐   │   │
│  │  │ 来源    │ 名称           │ 版本   │ 状态    │ 操作            │   │   │
│  │  ├─────────────────────────────────────────────────────────────────┤   │   │
│  │  │ 内置   │ JVM Dashboard  │ 1.0.0  │ 已发布 │ [查看]          │   │   │
│  │  │ 内置   │ CPU飙高诊断    │ 1.0.0  │ 已发布 │ [查看]          │   │   │
│  │  │ 自定义 │ 企业OOM诊断    │ 1.0.0  │ 已发布 │ [编辑][删除]    │   │   │
│  │  │ 导入   │ 团队性能分析   │ 2.0.0  │ 草稿   │ [编辑][发布]    │   │   │
│  │  └─────────────────────────────────────────────────────────────────┘   │   │
│  └─────────────────────────────────────────────────────────────────────────┘   │
│                                                                                   │
│  ┌─────────────────────────────────────────────────────────────────────────┐   │
│  │  [+ 新建Skill]  [导入Skill]  [批量导入]                                  │   │
│  └─────────────────────────────────────────────────────────────────────────┘   │
│                                                                                   │
└─────────────────────────────────────────────────────────────────────────────────┘
```

#### 2.4.3 外部导入Skill

```text
完整目录或 ZIP
  -> 校验根目录 SKILL.md 与 UTF-8 frontmatter
  -> 拒绝 symlink/junction、绝对路径、.. 与 ZIP path traversal
  -> 校验文件数、单文件大小与总包大小
  -> 生成全目录 package_manifest_json / package_digest
  -> 原子复制到 data/skills/<normalized-name>/<version>/
  -> skill_registry 仅登记索引
```

GitHub 或本地目录导入必须先落入服务端受控临时目录，再复用同一完整包校验器；不得继续用 `glob("*.md")` 把标准 Skill 降级成互不关联的 Markdown 文件。

### 2.5 Skill管理界面

```
┌─────────────────────────────────────────────────────────────────────────────────┐
│  ⚙️ Skill管理中心                                                              │
├─────────────────────────────────────────────────────────────────────────────────┤
│                                                                                   │
│  ┌─────────────────┐  ┌─────────────────────────────────────────────────────┐  │
│  │  📂 来源筛选     │  │                                                     │  │
│  │  [全部]         │  │  📋 Skill列表                                       │  │
│  │  [内置]         │  │  ┌─────────────────────────────────────────────┐   │  │
│  │  [自定义]       │  │  │ 来源 │ 名称          │ 版本  │ 状态  │ 操作 │   │  │
│  │  [导入]         │  │  ├─────────────────────────────────────────────┤   │  │
│  │                 │  │  │ 内置 │ JVM Dashboard │ 1.0.0 │ 已发布 │ [查看]│  │  │
│  │  📊 状态筛选    │  │  │ 内置 │ CPU飙高诊断   │ 1.0.0 │ 已发布 │ [查看]│  │  │
│  │  [全部]         │  │  │ 自定义│ 企业OOM诊断   │ 1.0.0 │ 已发布 │ [编辑]│  │  │
│  │  [草稿]         │  │  │ 导入 │ 团队性能分析  │ 2.0.0 │ 草稿   │ [发布]│  │  │
│  │  [已发布]       │  │  └─────────────────────────────────────────────┘   │  │
│  │  [已归档]       │  │                                                     │  │
│  │                 │  │  [+ 新建Skill]  [导入Skill]  [批量导入]            │  │
│  └─────────────────┘  └─────────────────────────────────────────────────────┘  │
│                                                                                   │
│  ┌─────────────────────────────────────────────────────────────────────────┐   │
│  │  📊 统计信息                                                             │   │
│  │  ┌──────────┐  ┌──────────┐  ┌──────────┐  ┌──────────┐  ┌──────────┐ │   │
│  │  │ 总数     │  │ 内置     │  │ 自定义   │  │ 导入     │  │ 草稿     │ │   │
│  │  │   25     │  │   14     │  │    6     │  │    5     │  │    3     │ │   │
│  │  └──────────┘  └──────────┘  └──────────┘  └──────────┘  └──────────┘ │   │
│  └─────────────────────────────────────────────────────────────────────────┘   │
│                                                                                   │
└─────────────────────────────────────────────────────────────────────────────────┘
```

### 2.6 Skill编辑器

```
┌─────────────────────────────────────────────────────────────────────────────────┐
│  ✏️ Skill编辑器 - 企业OOM诊断                                    [保存] [发布]  │
├─────────────────────────────────────────────────────────────────────────────────┤
│                                                                                   │
│  ┌─────────────────────────────────────────────────────────────────────────┐   │
│  │  基本信息                                                               │   │
│  │  ┌─────────────────────────────────────────────────────────────────┐   │   │
│  │  │  名称: [企业OOM诊断                                          ]  │   │   │
│  │  │  描述: [排查JVM Metaspace OOM问题                            ]  │   │   │
│  │  │  分类: [性能诊断 ▼]  层级: [Level 2 ▼]  风险: [中风险 ▼]      │   │   │
│  │  │  来源: 自定义  版本: 1.0.0                                     │   │   │
│  │  └─────────────────────────────────────────────────────────────────┘   │   │
│  └─────────────────────────────────────────────────────────────────────────┘   │
│                                                                                   │
│  ┌─────────────────────────────────────────────────────────────────────────┐   │
│  │  执行DSL                                                                │   │
│  │  ┌─────────────────────────────────────────────────────────────────┐   │   │
│  │  │  steps:                                                         │   │   │
│  │  │    - id: step1                                                  │   │   │
│  │  │      name: 获取JVM状态                                          │   │   │
│  │  │      command: "dashboard -n 1"                                  │   │   │
│  │  │      timeout: 10                                                │   │   │
│  │  │    - id: step2                                                  │   │   │
│  │  │      name: 检查Metaspace                                        │   │   │
│  │  │      command: "memory"                                          │   │   │
│  │  │      timeout: 10                                                │   │   │
│  │  └─────────────────────────────────────────────────────────────────┘   │   │
│  └─────────────────────────────────────────────────────────────────────────┘   │
│                                                                                   │
│  ┌─────────────────────────────────────────────────────────────────────────┐   │
│  │  参数定义                                                                │   │
│  │  ┌─────────────────────────────────────────────────────────────────┐   │   │
│  │  │  {                                                               │   │   │
│  │  │    "type": "object",                                            │   │   │
│  │  │    "properties": {                                              │   │   │
│  │  │      "class": {"type": "string", "description": "目标类名"}     │   │   │
│  │  │    }                                                            │   │   │
│  │  │  }                                                               │   │   │
│  │  └─────────────────────────────────────────────────────────────────┘   │   │
│  └─────────────────────────────────────────────────────────────────────────┘   │
│                                                                                   │
│  ┌─────────────────────────────────────────────────────────────────────────┐   │
│  │  [校验DSL]  [测试执行]  [保存草稿]  [发布]                              │   │
│  └─────────────────────────────────────────────────────────────────────────┘   │
│                                                                                   │
└─────────────────────────────────────────────────────────────────────────────────┘
```

---

## 3. Skill Registry（技能注册中心）

### 3.1 职责

| 职责 | 说明 |
|------|------|
| **导入** | 导入根目录含 `SKILL.md` 的标准完整目录/ZIP；JSON/单文件仅保留兼容入口 |
| **校验** | 验证Skill格式、参数、命令合法性 |
| **版本化** | 管理Skill版本，支持回滚 |
| **发布** | 将Skill发布到diagnosis_capabilities表 |
| **分类** | 按类型/层级/风险等级分类管理 |

### 3.2 Skill定义格式

```yaml
---
name: cpu-high-diagnosis
version: 1.0.0
description: 排查JVM/应用CPU飙高问题
category: performance
level: 2
risk_level: medium
estimated_duration: 60
tags: [cpu, performance, thread]
author: admin
---

# CPU飙高诊断

## 诊断步骤

### 步骤1: 获取JVM整体状态
**命令**: `dashboard -n 1`
**风险等级**: low
**超时**: 10s
**Evidence 提取提示（由 15 的 Model Gateway 消费）**: 标注 JVM 整体状态中的异常指标

### 步骤2: 获取CPU占用最高的线程
**命令**: `thread -n 5`
**风险等级**: low
**超时**: 10s
**Evidence 提取提示（由 15 的 Model Gateway 消费）**: 标注线程堆栈和热点代码 facts

### 步骤3: 检测死锁
**命令**: `thread -b`
**风险等级**: low
**超时**: 5s
**Evidence 提取提示（由 15 的 Model Gateway 消费）**: 标注死锁相关 facts

### 步骤4: 追踪慢方法（条件执行）
**条件**: 步骤2发现高CPU线程
**命令**: `stack ${class} ${method}`
**风险等级**: medium
**超时**: 30s
**Evidence 提取提示（由 15 的 Model Gateway 消费）**: 标注热点方法相关 facts

## 参数定义

```json
{
  "type": "object",
  "properties": {
    "class": {
      "type": "string",
      "description": "热点类名（可选）"
    },
    "method": {
      "type": "string",
      "description": "热点方法名（可选）",
      "default": "*"
    }
  }
}
```

## 推理提示元数据（非执行）

该字段作为已发布 capability 的 opaque metadata 返回给 15 号文档的 Model Gateway；Workflow Engine 和 Capability Gateway 不执行推理、选择下一动作或生成结论。

```
你是负责 Java 应用性能分析的诊断角色。请分析以下 CPU 飙高诊断结果：
{diagnosis_data}
```
```

### 3.3 Arthas官方Skills导入（P0）

> **设计目标**：支持导入 Arthas 官方 skills，经校验、发布和 Capability Gateway 暴露给受控调用方。

#### 3.3.1 核心设计

Arthas 官方 skills 是可导入的诊断指导资产，但不能作为 Agent 可自由解释并直接执行的 prompt。导入后必须校验元数据、提取 executable steps、补齐风险与 Evidence 契约，再发布为受控 capability。

```
管理员导入 Arthas Skill (cpu-high/SKILL.md)
    │
    ▼
Skill Registry 校验来源、格式、步骤、参数和风险
    │
    ▼
发布 validated Skill metadata + executable steps
    │
    ▼
Capability Gateway 返回 capability_id、版本、参数 schema、风险、可用性和 Evidence expectations
    │
    ▼
受控调用方提交既有 DiagnosisAction envelope
    │
    ▼
authorization → availability → SafetyGate → one Task Center run
    │
    ▼
返回 run status、Evidence refs 和 artifacts
```

假设选择、下一动作决策、结论和报告均由 [`15-intelligent-diagnosis-agent-platform.md`](15-intelligent-diagnosis-agent-platform.md) 的 Diagnosis Agent Harness 负责；本文只定义能力资产如何被治理和执行。

#### 3.3.2 Capability Gateway 实现

```python
# Capability Gateway 提供已发布 Skill 的受控消费视图
@tool("get_arthas_skill", "Get Arthas skill content for diagnosis", {
    "skill_name": str
})
async def get_arthas_skill(args: dict) -> dict:
    """获取已校验的 Skill 元数据和步骤引用，不返回可自由执行的 prompt"""
    
    skill_name = args['skill_name']
    
    published_skill = load_published_skill(skill_name)

    return {
        "skill_name": skill_name,
        "capability_id": published_skill.capability_id,
        "version": published_skill.version,
        "validated Skill metadata": published_skill.metadata,
        "executable steps": published_skill.executable_steps,
        "parameters_schema": published_skill.parameters_schema,
        "risk_level": published_skill.risk_level,
        "Evidence expectations": published_skill.evidence_expectations,
    }
```

#### 3.3.3 Arthas官方Skills示例

```yaml
---
name: cpu-high
description: CPU飙高排查
---

## 适用场景
机器CPU飙高、应用响应变慢、负载异常升高

## 核心步骤
1. `dashboard -n 1` 查看CPU/线程/GC概况
2. `thread -n 5` 定位最忙线程及堆栈
3. 根据堆栈判断方向（CPU密集计算 / 锁竞争 / GC 等）
4. 按需使用 `stack` / `trace` / `watch` 进一步确认热点方法调用路径
5. 汇总运行事实、Evidence refs 和 artifacts，不在 Skill 中生成产品结论

## 注意事项
- watch/trace必须设置-n参数
- 避免对线上应用造成压力
```

#### 3.3.4 受控能力执行示例

```
Diagnosis Agent Harness 已选择 cpu-high capability，并形成 DiagnosisAction
    │
    ▼
Capability Gateway 校验 capability/version/params/target
    │
    ▼
SafetyGate 返回 allow / ask / deny
    │ allow 或用户确认
    ▼
Task Center 创建一个 run，返回 `task_logs.id` 对应的 `run_id`
    │
    ▼
Workflow Engine 在 shared run_context 中执行全部步骤
    │
    ▼
返回：run_id、status、step statuses、Evidence refs、artifacts
```

#### 3.3.5 导入方式

| 方式 | 说明 | 适用场景 |
|------|------|---------|
| **文件导入** | 上传Markdown文件 | 管理员手动导入 |
| **Git同步** | 从Arthas仓库同步 | 自动更新 |
| **内置Skills** | 预置常用skills | 开箱即用 |

### 3.4 校验规则

| 校验项 | 规则 | 失败处理 |
|--------|------|---------|
| **格式校验** | YAML前置元数据完整 | 拒绝导入 |
| **命令白名单** | Arthas命令必须在白名单内 | 拒绝导入 |
| **参数校验** | 参数schema符合JSON Schema | 拒绝导入 |
| **风险评估** | 高风险命令必须有确认步骤 | 警告提示 |
| **版本冲突** | 同名Skill版本号不能重复 | 自动递增版本 |

### 3.5 Arthas命令白名单

```python
# 允许的Arthas命令（低风险）
ALLOWED_COMMANDS_LOW_RISK = [
    "dashboard", "thread", "jvm", "sysprop", "sysenv",
    "vmoption", "memory", "heap", "gc", "logger",
    "sc", "sm", "jad", "classloader", "perfcounter"
]

# 允许的Arthas命令（中风险）
ALLOWED_COMMANDS_MEDIUM_RISK = [
    "trace", "watch", "stack", "monitor", "tt",
    "profiler", "heapdump"
]

# 禁止的Arthas命令（高风险）
FORBIDDEN_COMMANDS = [
    "redefine", "retransform",  # 修改代码
    "ognl", "ognl -x 100",     # 可能执行任意代码
    "reset",                    # 重置增强
    "shutdown"                  # 关闭Agent
]
```

### 3.6 Skill生命周期

```
草稿(Draft) → 校验(Validated) → 测试(Testing) → 发布(Published) → 归档(Archived)
                  │                    │                │
                  └── 校验失败 ──┘    └── 测试失败 ──┘  └── 下线 ──┘
```

---

## 4. Workflow Engine（技能编排器）

### 4.1 职责

| 职责 | 说明 |
|------|------|
| **步骤编排** | 按DSL定义执行多步骤诊断流程 |
| **条件分支** | 支持if/else条件执行 |
| **参数传递** | 步骤间参数传递 |
| **错误处理** | 步骤失败时的重试/跳过/终止策略 |
| **执行记录** | 一个正式执行对应一个 `task_logs.id`；API 使用同一值作为 `run_id`，步骤写入共享 run context 下的 step logs 和 audit logs |

### 4.2 执行DSL格式

```yaml
# Skill执行DSL
steps:
  - id: step1
    name: 获取JVM状态
    command: "dashboard -n 1"
    timeout: 10
    on_success: next
    on_failure: abort
    
  - id: step2
    name: 获取CPU线程
    command: "thread -n 5"
    timeout: 10
    on_success: next
    on_failure: abort
    
  - id: step3
    name: 检测死锁
    command: "thread -b"
    timeout: 5
    on_success: next
    on_failure: skip
    
  - id: step4
    name: 追踪慢方法
    command: "stack ${class} ${method}"
    timeout: 30
    condition: "step2.output contains 'RUNNABLE'"
    on_success: next
    on_failure: skip
    
  - id: step5
    name: 汇总执行结果
    type: evidence_bundle
    inputs: [step1, step2, step3, step4]
    on_success: complete
    on_failure: abort
```

### 4.3 执行引擎

```python
class SkillOrchestrator:
    """技能编排器 - 只在 Task Center 创建的 shared run_context 中执行步骤"""
    
    def __init__(self, run_context: RunContext, skill_id: int, params: dict):
        self.run_context = run_context
        self.skill_id = skill_id
        self.params = params
        self.context = {}  # 步骤间共享上下文
        self.results = []  # 执行结果
        
    async def execute(self) -> SkillExecutionResult:
        """执行诊断流程"""
        
        # 1. 加载Skill定义
        skill = self._load_skill(self.skill_id)
        
        # 2. 解析执行DSL
        steps = self._parse_dsl(skill.dsl)
        
        # 3. 逐步执行
        for step in steps:
            # 检查条件
            if step.condition and not self._evaluate_condition(step.condition):
                continue
            
            # 所有步骤通过统一执行边界运行，并复用同一个 task_logs.id（对外 run_id）
            result = await TaskExecutionGateway.execute_step(
                run_context=self.run_context,
                step=step,
                params=self.params,
            )
            self.results.append(result)
            
            # 记录到共享 run 下的 step logs / Evidence / artifacts
            self._record_step_result(step, result)
            
            # 记录到audit_logs
            self._log_to_audit_logs(step, result)
            
            # 处理错误
            if result.status == 'failed':
                if step.on_failure == 'abort':
                    break
                elif step.on_failure == 'skip':
                    continue
        
        # 4. 生成执行结果和 Evidence 引用；不生成产品诊断报告
        return self._finalize_execution_result()
    
    def _record_step_result(self, step: SkillStep, result: StepResult) -> None:
        TaskCenter.append_step_result(
            run_id=self.run_context.run_id,
            step_id=step.id,
            status=result.status,
            output_ref=result.output_ref,
            evidence_refs=result.evidence_refs,
            artifacts=result.artifacts,
        )
```

### 4.4 执行记录

```python
# 每个步骤复用 Task Center 已创建的 task_logs.id（对外 run_id）
def _record_step_result(self, step: SkillStep, result: StepResult):
    TaskCenter.append_step_result(
        run_id=self.run_context.run_id,
        step_id=step.id,
        status=result.status,
        output_ref=result.output_ref,
        evidence_refs=result.evidence_refs,
        artifacts=result.artifacts,
        duration_ms=result.duration_ms,
    )

# 同时记录到audit_logs
def _log_to_audit_logs(self, step: SkillStep, result: StepResult):
    AuditService.log_diagnosis_execution(
        skill_id=self.skill_id,
        run_id=self.run_context.run_id,
        step_name=step.name,
        status=result.status,
        user_id=current_user.id
    )
```

---

## 5. Capability Gateway（能力网关）

Capability Gateway 对 Skill、MCP、平台工具、工具包和脚本模板输出**唯一的 Capability Descriptor**。上游 Registry 可以保存来源特有字段，但 Agent Harness、诊断中心和 Task Center 只能消费以下归一化结构：

```json
{
  "capability_key": "mcp_tool:grafana-prod:query_metrics@sha256:...",
  "source": "mcp_tool",
  "source_id": "grafana-prod:query_metrics",
  "reference_type": "mcp_tool",
  "reference_id": "query_metrics",
  "version": "1",
  "revision_digest": "<sha256>",
  "diagnosis_domains": ["application_performance"],
  "scope_types": ["service", "workload", "pod"],
  "symptom_types": ["cpu_high", "slow_request"],
  "parameters_schema": {},
  "evidence_expectations": ["metric_snapshot"],
  "risk_level": "low",
  "availability": {"ready": true, "reason_code": ""},
  "authorization": {"allowed": true, "reason_code": ""},
  "handoff": "task_center"
}
```

约束：

- `capability_key` 必须包含不可变来源标识与 revision，禁止用可变显示名做执行主键。
- `diagnosis_domains/scope_types/symptom_types` 与 `15` 号文档本体枚举对齐，供 OntologyClassifier 和 Planner 过滤。
- Skill 完整 instruction asset、MCP Server 注册和 Capability Descriptor 是三个对象；Descriptor 只保存安全的执行/证据契约，不复制 Skill 正文或 MCP 凭据。
- `availability` 与 `authorization` 分离：环境不可用和用户无权限必须返回不同原因。
- `handoff` 在 P0 固定为 `task_center`；任何来源都不得借 Capability Descriptor 暴露直接 handler。

### 5.1 职责

| 职责 | 说明 |
|------|------|
| **能力注册** | 注册 Agent、诊断中心、任务中心和 MCP 可消费的受控能力 |
| **授权过滤** | 按用户、集群、scope、角色和能力策略过滤可见/可执行能力 |
| **可用性过滤** | 按目标平台、架构、分发状态、连接和依赖检查能力是否就绪 |
| **参数校验** | 校验工具调用参数 |
| **SafetyGate 集成** | 计算风险、确认要求、禁止项和审计上下文 |
| **执行交接** | 将正式执行交给 Task Center，返回 `task_logs.id` 对应的 `run_id` |
| **审计记录** | 记录所有能力查询、拒绝、确认和执行交接 |

### 5.2 受控工具清单

| 工具名 | 说明 | 参数 | 风险 |
|--------|------|------|------|
| `execute_capability` | 执行预定义诊断能力 | capability_id, params | 受控 |
| `get_pod_status` | 获取Pod状态 | connection_id | 只读 |
| `get_pod_metrics` | 获取Pod指标 | connection_id | 只读 |
| `list_capabilities` | 列出可用能力 | category, level | 只读 |
| `get_diagnosis_history` | 获取诊断历史 | connection_id | 只读 |
| `analyze_output` | 分析命令输出 | output, context | 只读 |

### 5.3 禁止的工具

| 工具名 | 原因 |
|--------|------|
| `execute_kubectl` | 任意kubectl命令，安全风险 |
| `execute_arthas_command` | 任意Arthas命令，安全风险 |
| `execute_shell` | 任意Shell命令，安全风险 |
| `modify_connection` | 修改连接状态，超出范围 |
| `delete_pod` | 删除Pod，高风险操作 |

### 5.4 Gateway实现

```python
class CapabilityGateway:
    """能力网关 - 控制所有调用方可见和可执行的平台注册能力"""
    
    # 注册表只保存治理元数据，不保存可被直接调用的 handler
    REGISTERED_TOOLS = {
        'execute_capability': {
            'params_schema': {...},
            'risk_level': 'medium',
            'requires_confirmation': True,
            'execution_source': 'diagnosis_capability',
        },
        'get_pod_status': {
            'params_schema': {...},
            'risk_level': 'low',
            'requires_confirmation': False,
            'execution_source': 'platform_tool',
        },
        # ... 其他工具
    }
    
    def register_tool(self, name: str, schema: dict, risk: str, execution_source: str):
        """注册工具"""
        self.REGISTERED_TOOLS[name] = {
            'params_schema': schema,
            'risk_level': risk,
            'execution_source': execution_source,
        }
    
    async def execute_tool(self, tool_name: str, params: dict, user_id: int) -> dict:
        """执行工具调用"""
        
        # 1. 检查工具是否注册
        if tool_name not in self.REGISTERED_TOOLS:
            return {'error': f'Tool {tool_name} not registered'}
        
        tool = self.REGISTERED_TOOLS[tool_name]
        
        # 2. 参数校验
        if not self._validate_params(params, tool['params_schema']):
            return {'error': 'Invalid parameters'}
        
        # 3. authorization
        if not AuthorizationService.can_execute(user_id, tool_name, params):
            return {'error': 'Permission denied'}
        
        # 4. availability
        availability = CapabilityAvailability.check(tool_name, params)
        if not availability.ready:
            return {'status': 'unavailable', 'reason': availability.reason}

        # 5. SafetyGate
        safety = SafetyGate.evaluate(user_id=user_id, tool=tool, params=params)
        if safety.decision != 'allow':
            return {'status': safety.decision, 'confirmation': safety.confirmation}

        # 6. one Task Center run
        run_context = TaskCenter.create_run(
            execution_source=tool['execution_source'],
            source_id=params['source_id'],
            params=params,
            user_id=user_id,
        )

        # 7. 统一执行边界；Workflow steps 共享同一个 run_context
        result = await TaskExecutionGateway.execute(
            run_context=run_context,
            capability_id=params['source_id'],
            params=params,
        )
        
        # 5. 记录审计日志
        AuditService.log_agent_tool_call(
            tool_name=tool_name,
            run_id=run_context.run_id,
            params=params,
            result=result,
            user_id=user_id
        )
        
        return {
            'run_id': run_context.run_id,
            'status': result.status,
            'evidence_refs': result.evidence_refs,
            'artifacts': result.artifacts,
        }
```

上述代码表达唯一规范链路：**authorization → availability → SafetyGate → one Task Center run → shared `run_context` → Workflow steps → Evidence refs / artifacts**。兼容接口可以适配参数，但不得保留直接 handler 或直接工具执行旁路。

### 5.5 与受控调用方集成

```python
# Agent SDK 是 Capability Gateway 的一个受控调用方
from codebuddy_agent_sdk import CodeBuddyAgentOptions

options = CodeBuddyAgentOptions(
    model="deepseek-v3.1",
    permission_mode="default",  # P0: 不使用bypassPermissions
    mcp_servers={
        "diagnosis": {
            "type": "stdio",
            "command": "python",
            "args": ["-m", "services.agent.tool_gateway"],
        }
    }
)

# 所有调用方只能使用注册且当前可用的工具
# 不能执行任意命令；正式动作交接 Task Center
```

---

## 6. 三者协作关系

### 6.1 三种执行流程

#### 6.1.1 人工/前端执行流程

```
用户
    │
    │  1. 提交 capability_id、target、params
    ▼
Capability Gateway
    │
    │  2. authorization / availability / 参数校验
    │  3. SafetyGate 风险与确认
    ▼
Task Center
    │
    │  4. 创建一个 task_logs.id（对外 run_id）和 shared run_context
    ▼
Workflow Engine
    │
    │  5. 在 run_context 中解析 DSL
    │  6. 通过 TaskExecutionGateway 执行步骤
    ▼
Task Center / Evidence Store
    │
    │  7. 更新同一 run、step logs、Evidence refs、artifacts、audit logs
    ▼
返回 run_id、状态、Evidence refs 和 artifacts 给前端
```

#### 6.1.2 产品 Agent 能力交接流程

```
Diagnosis Agent Harness（会话、问题理解与诊断角色路由由 15 号文档定义）
    │
    │  1. 提交已确认的 DiagnosisAction
    ▼
Capability Gateway
    │
    │  2. 校验能力注册和参数
    │  3. authorization / availability
    │  4. SafetyGate 风险与确认检查
    ▼
Task Center
    │
    │  5. 创建一个 task_logs.id（对外 run_id）和 shared run_context
    ▼
Workflow Engine
    │
    │  6. 在 run_context 中解析 DSL
    │  7. 通过 TaskExecutionGateway 执行步骤
    ▼
Task Center / Evidence Store
    │
    │  8. 更新同一 run、step logs、Evidence refs、artifacts、audit logs
    ▼
返回运行状态、Evidence 引用和 artifacts
    │
    │  9. Harness 继续假设验证、下一动作决策和报告生成（不属于本文）
    ▼
返回给用户
```

#### 6.1.3 Skill管理流程

```
管理员
    │
    │  1. 创建/编辑Skill
    ▼
Skill Registry (P0/P1)
    │
    │  2. 校验Skill格式
    │  3. 校验命令白名单
    │  4. 校验参数schema
    ▼
Skill草稿 (status=draft)
    │
    │  5. 测试Skill
    ▼
Skill测试中 (status=testing)
    │
    │  6. 发布Skill
    ▼
diagnosis_capabilities (生产执行态)
    │
    │  7. 同步到生产表
    ▼
可供用户/Agent调用
```

### 6.2 组件边界

| 组件 | 职责 | 不做什么 |
|------|------|---------|
| **Skill Registry** | Skill导入、校验、版本、发布 | 不执行Skill |
| **Workflow Engine** | 执行已发布capability的DSL | 不管理Skill生命周期 |
| **Capability Gateway** | 注册、过滤和受控交接 capability | 不拥有产品 Agent 会话、诊断角色协调、问题理解、报告或记忆 |
| **diagnosis_capabilities** | 存储生产执行态能力 | 不存储管理态Skill |
| **task_logs** | 记录run级执行日志 | 不记录step级细节 |
| **step_logs** | 记录step级执行日志 | 不记录run级汇总 |

---

## 7. 数据模型

### 7.1 Skill Registry表

```sql
-- 技能注册表（草稿箱）
CREATE TABLE skill_registry (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    version TEXT NOT NULL,
    description TEXT,
    category TEXT,  -- performance/stability/security
    level INTEGER,  -- 1/2/3/4
    risk_level TEXT,  -- low/medium/high
    dsl TEXT,  -- 执行DSL (YAML/JSON)
    parameters_schema TEXT,  -- 参数schema
    llm_prompt TEXT,  -- 大模型提示词
    status TEXT DEFAULT 'draft',  -- draft/validated/testing/published/archived
    capability_id INTEGER,
    evidence_expectations_json TEXT NOT NULL DEFAULT '["arthas_output"]',
    package_path TEXT,  -- 相对 data/skills/ 的目录
    entrypoint_path TEXT,  -- 固定 SKILL.md
    package_manifest_json TEXT,  -- 文件路径、大小与文件 sha256
    package_digest TEXT,  -- 覆盖相对路径和文件字节的全目录摘要
    published_at TIMESTAMP,
    created_by INTEGER,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    UNIQUE(name, version)
);
```

正文、`references/`、`scripts/` 和资源文件不进入数据库；文件目录是 instruction asset 权威，数据库只保存检索、权限、版本、digest 和 capability 发布映射。
> ```json
> {
>   "mode": "resume",  // resume: 从失败步骤继续 | restart: 重新开始
>   "max_retries": 3,
>   "retryable_step_types": ["arthas_command", "evidence_bundle", "get_pod_status"],
>   "non_retryable_step_types": ["redefine", "mc"]
> }
> ```

### 7.2 Skill DSL幂等性设计（P0）

> **问题修复**：明确Skill DSL执行的幂等性和重试策略。

#### 7.2.1 步骤幂等性分类

| step_type | 幂等性 | 说明 | 重试建议 |
|-----------|--------|------|---------|
| `arthas_command` (只读) | ✅ 幂等 | dashboard、thread、jmap等 | 安全重试 |
| `arthas_command` (有副作用) | ❌ 非幂等 | redefine、mc等 | 需要确认 |
| `evidence_bundle` | ✅ 幂等 | 汇总事实和产物引用 | 安全重试 |
| `get_pod_status` | ✅ 幂等 | 只读操作 | 安全重试 |
| `get_pod_metrics` | ✅ 幂等 | 只读操作 | 安全重试 |

#### 7.2.2 重试策略配置

```yaml
# Skill定义中的retry_policy
retry_policy:
  # 重试模式
  mode: "resume"  # resume: 从失败步骤继续 | restart: 重新开始
  
  # 最大重试次数
  max_retries: 3
  
  # 可重试的步骤类型
  retryable_step_types:
    - arthas_command  # 只读命令
    - evidence_bundle
    - get_pod_status
    - get_pod_metrics
  
  # 不可重试的步骤类型（有副作用）
  non_retryable_step_types:
    - redefine  # 热更新代码
    - mc        # 编译代码
```

#### 7.2.3 重试执行流程

```
步骤执行失败
    │
    ▼
检查retry_policy
    │
    ├── mode = "restart"
    │       │
    │       └── 重新执行整个Skill
    │
    └── mode = "resume"
            │
            ▼
        检查失败步骤是否可重试
            │
            ├── 可重试
            │       │
            │       ├── 重试次数 < max_retries
            │       │       │
            │       │       └── 重试失败步骤
            │       │
            │       └── 重试次数 >= max_retries
            │               │
            │               └── 标记为失败，停止执行
            │
            └── 不可重试
                    │
                    └── 标记为失败，停止执行
```

#### 7.2.4 步骤状态持久化

每个步骤的执行状态写入`step_logs`表，支持断点续传：

```sql
-- step_logs表（支持重试）
CREATE TABLE step_logs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT NOT NULL,
    step_number INTEGER NOT NULL,
    step_name TEXT,
    step_type TEXT,
    command TEXT,
    output TEXT,
    status TEXT DEFAULT 'pending',  -- pending/running/success/failed/skipped
    retry_count INTEGER DEFAULT 0,  -- 当前重试次数
    duration_ms INTEGER,
    error_message TEXT,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (run_id) REFERENCES task_logs(id)
);
```

### 7.3 与diagnosis_capabilities的关系

```
skill_registry (草稿箱)
    │
    │  发布(Publish)
    ▼
diagnosis_capabilities (生产表)
    │
    │  执行
    ▼
task_logs (执行日志)
```

---

## 8. API设计

### 8.1 Skill Registry API

```
# 导入Skill
POST /api/skills/registry/import
Content-Type: multipart/form-data
Body: file（标准 Skill ZIP；单文件仅为兼容入口）

# 只读查看 SKILL.md 正文
GET /api/skills/registry/{id}/viewer

# 校验Skill
POST /api/skills/registry/{id}/validate

# 发布Skill
POST /api/skills/registry/{id}/publish

# 列出草稿
GET /api/skills/registry?status=draft

# 获取Skill详情
GET /api/skills/registry/{id}
```

### 8.2 Workflow Engine API

> `POST /api/skills/orchestrator/execute` 是 compatibility-only 适配器（非独立执行入口）。外部调用不得直接调用 Workflow Engine；适配器必须委托完整的 **authorization → availability → SafetyGate → one Task Center run** 链路，创建 `task_logs.id`（对外 `run_id`）和 shared `run_context` 后，才允许 Workflow 执行步骤。

```
# 兼容执行 Skill；请求会转换为受治理 capability action
POST /api/skills/orchestrator/execute
Body: {
  "skill_id": 1,
  "connection_id": "conn_123",
  "params": {...}
}

# 内部委托语义（不是第二个公开执行路径）
Capability Gateway
  -> authorization / availability
  -> SafetyGate
  -> Task Center.create_run
  -> task_logs.id（对外 run_id）+ shared run_context
  -> Workflow Engine(run_context)

# 响应至少返回
{
  "run_id": "task_logs.id",
  "status": "queued|running|completed|failed",
  "evidence_refs": [],
  "artifacts": []
}

# 查询执行状态（委托 Task Center run）
GET /api/skills/orchestrator/runs/{run_id}/status

# 取消执行（委托 Task Center cancel）
POST /api/skills/orchestrator/runs/{run_id}/cancel
```

内部 Workflow 方法只接受 Task Center 已创建的 shared `run_context`；缺少有效 `task_logs.id` 对应 `run_id`、授权/availability 结果或 SafetyGate 决策时必须拒绝执行。

### 8.3 Capability Gateway API

```
# 列出可用工具
GET /api/agent/tools

# 执行工具（受控调用方）
POST /api/capability-gateway/tools/{tool_name}/execute
Body: {
  "params": {...},
  "connection_id": "conn_123"
}

# 查询工具调用历史
GET /api/agent/tools/history
```

---

## 9. 实施计划

### 9.1 P0范围

| 模块 | P0范围 | 不包含 |
|------|--------|--------|
| **Skill Registry** | 导入、校验、发布到capabilities | 版本管理、草稿箱 |
| **Workflow Engine** | 基础步骤执行、错误处理 | 条件分支、参数传递 |
| **Capability Gateway** | 能力注册、参数校验、授权/可用性过滤、SafetyGate、Task Center 交接 | 跨产品会话、诊断角色协调、报告或记忆 |

### 9.2 实施顺序

```
Phase 1: Skill Registry基础
├── 导入功能
├── 校验功能
└── 发布到capabilities

Phase 2: Workflow Engine基础
├── DSL解析
├── 步骤执行
└── 执行记录

Phase 3: Capability Gateway 基础
├── 工具注册
├── 参数校验
└── 审计记录

Phase 4: 增强功能（P1/P2）
├── 版本管理
├── 条件分支
├── 权限组
└── 动态注册
```

## AgentScope Skill 资产对齐与版本门禁

`agentscope-ai/skills` 是编码助手知识包仓库，不是 AgentScope Python 运行时，也不是本项目的 Skill Marketplace。可选运行时锁定为 `agentscope==2.0.4.post1`，运行基线为 `Python 3.11` 或更高；本文不拥有产品 Agent 会话或推理编排。

可信运行时仅按 `agentscope.agent.Agent + ChatModelBase + Toolkit + AgentState + ContextConfig + ReActConfig` 构建。`Agent.__init__` 不接收独立 `formatter` 参数；Toolkit 必须通过 `Toolkit(tools=..., skills_or_loaders=..., mcps=..., tool_groups=...)` 装配。P0 的 `AgentCoordinator` 仍确定性协调，单个诊断角色才可由受控 2.x Agent adapter 执行。

`agentscope.skill.LocalSkillLoader` 解析 `SKILL.md` frontmatter，并将 Markdown 正文写入 `Skill.markdown`。`agentscope.tool._builtin.SkillViewer` 是 Toolkit 内建的只读、非 MCP 内部工具，只返回目标 Skill 的 `markdown` 正文；它不自动执行 `scripts/`，也不读取所有资源。

`agentscope.workspace.LocalWorkspace` 复制完整 Skill 目录，并持久化 `.mcp`、`skills/`、`sessions/`。该实现的 SHA-256 重复检测仅覆盖 `SKILL.md` 内容；平台来源与版本的**全目录 digest**必须覆盖整个 Skill 包，不能复用该去重 hash。

标准/外部 Skill 使用“双表示”：完整 instruction asset（`SKILL.md`、Markdown 正文、`references/`、`scripts/`、资源、来源、版本、风险与 Evidence metadata）与发布后的 execution capability。标准包导入的文件权威目录为 `data/skills/<normalized-name>/<version>/`，数据库只保存索引、全目录 digest 和发布映射，不保存大正文。

完整包导入必须满足以下边界：

- 根目录必须存在 UTF-8 `SKILL.md`，frontmatter 至少包含 `name`、`description`；未声明 `version` 时使用 `1.0.0`。
- 禁止符号链接、junction/reparse point、绝对路径、`..` 越界和 ZIP path traversal。
- 单包最多 256 个文件、单文件最多 2 MiB、总包最多 20 MiB。
- `package_digest` 覆盖排序后的相对路径和文件字节；`package_manifest_json` 记录相对路径、大小和文件 SHA-256。
- `package_path` 只保存相对 `data/skills/` 的目录，`entrypoint_path` 固定为 `SKILL.md`；重复 name/version/digest 幂等，不同 digest 冲突时拒绝覆盖。
- SkillViewer 只返回已授权 Skill 的 Markdown 正文，不返回绝对路径，不读取或执行 `scripts/`，也不授予 shell、Kubernetes、Arthas、MCP 或 Task Center 权限。
- `PROFILE.yaml.skill_refs` 只绑定 Skill 名称；上下文只装载已发布 Skill card，不把完整 Markdown 自动塞入模型上下文。
- 用户导入统一记为 `source=custom`，不能通过 frontmatter 伪造 `builtin`；校验、发布、修改、归档、恢复和删除均要求 owner/admin 授权。

Phase 3 先补齐可执行发布闭环：发布时必须写入
`skill_registry.capability_id`、`evidence_expectations_json`、`published_at`，
并同步创建带相同 Evidence 契约的 `diagnosis_capabilities` 记录。Agent 侧
只消费映射后的 capability descriptor；未映射、revision 缺失或 Evidence
adapter 不匹配时必须返回 `need_action`，不得退回占位 shell 脚本。

当前阶段在 Phase 3 发布映射之上补齐完整目录导入、只读 SkillViewer、服务画像绑定和 AgentScope `LocalSkillLoader` 注入。运行时重新读取权威 `PROFILE.yaml`，仅对 `DiagnosisRole.skill_refs` 与画像绑定的交集解析已发布且当前用户可访问的 Skill；digest 校验后只生成包含 `SKILL.md` 的临时只读快照交给 `LocalSkillLoader`，不暴露包内脚本和资源目录。`tools=[]`、`mcps=[]` 和执行权威链保持不变。

`diagnosis_capability` 的真实执行适配器复用诊断中心已有 Arthas/场景/AI
执行服务，并在每次执行前按稳定服务范围重新解析当前 Pod 和连接。MCP
继续走独立受控适配器。两者都必须形成 `task_logs.id`，再分别转换为
`arthas_output` 或 `mcp_result`；原始 stdout/stderr 只进入物理日志，不进入
Agent 上下文或 Evidence 属性。

AgentScope `Toolkit` 只能获得 instruction cards、纯数据 capability descriptors 与 proposal/delegation 工具，不得获得 Skill handler、shell/kubectl/Arthas executor、`ActionExecutor`、Task Center runner、凭据、数据库对象或 Evidence writer。即使 AgentScope `MCPClient` 能被 Toolkit 直接调用，生产 P0 也不得传入 live MCP client，仍只传递 capability descriptors/proposals。真实动作继续经过 `CapabilityRegistry -> SafetyGate -> ActionExecutor -> Task Center -> task_logs.id（对外 run_id） -> Evidence`。

---

**文档结束**
