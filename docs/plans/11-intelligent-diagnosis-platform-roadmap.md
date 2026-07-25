# 智能诊断平台实施路线图

> 面向 Kubernetes 的全链路智能诊断与运维分析平台，通过 Diagnosis Agent Harness、诊断角色框架、Model Gateway、诊断 Skill、MCP 与受控平台工具，完成从问题描述、上下文解析、诊断计划、安全执行、Evidence 归集到版本化报告和知识候选的闭环；Java/JVM 与 Arthas 是平台的差异化核心能力，但不是唯一诊断域。

**权威关系**：产品契约以 `docs/specs/15-intelligent-diagnosis-agent-platform.md` 为准；能力发布与执行治理以 `docs/specs/12-skill-registry-workflow-engine-gateway.md` 为准；本文只维护实施顺序、兼容收敛和 AgentScope 可选运行时路线。

---

## 1. 不变边界

1. **`DiagnosisScope` 是平台核心对象**，覆盖 `service/workload/pod/node/cluster/incident`；Pod 与 connection 只是执行时解析快照。
2. `/api/agent/*` 与 `services/agent_harness/` 是唯一产品级 Agent 主链；`backend/agent/` 仅为内部 Diagnosis Role Framework。
3. Model Gateway 只拥有 provider/config/model inference，不拥有 Session、诊断角色、工具、Evidence 或报告。
4. 目标术语统一为 `DiagnosisRoleDefinition`、`DiagnosisRoleRegistry`、`DiagnosisRoleRouter`、`AgentCoordinator`、`AgentDelegationTask`、`DiagnosisRoleResult`、`role_key` 和 `agent_delegation_tasks`；旧 Expert 命名只作为待删除实现术语。
5. 所有真实动作必须经过唯一治理链：

```text
DiagnosisPlan / capability proposal
  -> CapabilityRegistry
  -> SafetyGate
  -> ActionExecutor
  -> AgentTaskCenterBridge / Task Center
  -> task_logs.id（对外 run_id）
  -> Evidence
  -> versioned report / knowledge candidate
```

5. 产品 Session/Event 权威是 `agent_sessions` / `agent_events`；确认后的服务记忆仍以 `data/memory/` 文件为权威。

---

## 2. 当前收敛状态

| 能力 | 当前状态 | 后续重点 |
|---|---|---|
| DiagnosisScope、Session/Event 与 Evidence | 已形成统一 scope、计划、运行记录和报告链路 | 补强 incident/service 关联与回放 |
| Diagnosis Role Framework | 已形成配置、发布态、确定性路由和严格输出 | 以受控 2.x adapter 执行单诊断角色 |
| CapabilityRegistry / SafetyGate | 已完成授权、可用性、风险、确认和版本检查 | 补齐正式 execution adapter |
| Agent Workbench | 已形成 Session-backed 统一工作台 | 优化事件增量和失败恢复 |

`/api/agent/send_message` 仅保留为 owned compatibility route，返回 Harness 的确定性分析；active 前端不再调用。`/api/agent/sessions/{session_id}/execute` 是 persisted action_id 的正式执行端点：服务端重新读取持久化计划与 action，经 `CapabilityRegistry -> SafetyGate -> ActionExecutor -> Task Center` 执行；兼容的是旧 `send_message` 入口，不是该 execute 端点。

---

## 3. AgentScope 2.x 构建模型

### 3.1 版本锁定与单诊断角色工厂

可选依赖锁定为 `agentscope==2.0.4.post1`，部署与运行基线为 `Python 3.11` 或更高。可信工厂只按以下 wheel 构建模型装配单个诊断角色：

```text
agentscope.agent.Agent + ChatModelBase + Toolkit + AgentState + ContextConfig + ReActConfig
```

`Agent.__init__` 不接收独立 `formatter` 参数；不得把旧式 Agent、Formatter 或 Memory 组合写成当前构建模型。P0 保持 `AgentCoordinator` 确定性顺序调度，单个诊断角色可由可信、版本锁定的 2.x Agent adapter 执行；依赖、版本或输出不合规时 fail closed。

### 3.2 Toolkit、模型与事件边界

可信工厂以 `Toolkit(tools=..., skills_or_loaders=..., mcps=..., tool_groups=...)` 装配声明式能力。模型调用复用 Model Gateway 的可信 `ChatModelBase` adapter，但 adapter 只接收清洗后的纯数据，不能持有 provider secret、gateway、executor 或数据库对象。

AgentScope `AgentEvent`、`RequireUserConfirmEvent` 与 `RequireExternalExecutionEvent` 可映射为平台分析、确认和外部执行事件；它们不能替代 `SafetyGate`、Task Center 或 Evidence。所有真实动作仍回到 `CapabilityRegistry -> SafetyGate -> ActionExecutor -> Task Center -> task_logs.id（对外 run_id） -> Evidence`。

### 3.3 Memory 与产品权威

`AgentState` 仅保存有界、可重建的工作状态；不替代 `agent_sessions`、`agent_events` 或 `data/memory/`，也不持久化 raw prompt、reasoning、token、credential 或 raw tool result。

---

## 4. Skill 与工作区契约

`agentscope.skill.LocalSkillLoader` 解析 `SKILL.md` frontmatter，并将 Markdown 正文保存为 `Skill.markdown`。`agentscope.tool._builtin.SkillViewer` 是 Toolkit 内建的只读、非 MCP 内部工具：只返回目标 Skill 的 `markdown` 正文，不自动执行 `scripts/`，也不读取全部资源。

`agentscope.workspace.LocalWorkspace` 复制完整 Skill 目录，并持久化 `.mcp`、`skills/`、`sessions/`。其重复检测 SHA-256 只覆盖 `SKILL.md` 内容；平台 provenance/version 的**全目录 digest**必须覆盖整个 Skill 包，不能复用该去重 hash。

标准/外部 Skill 仍采用双表示：完整 instruction asset（`SKILL.md`、Markdown 正文、`references/`、`scripts/`、resources、来源、版本与风险 metadata）和发布后的 execution capability。当前 Marketplace/Registry 仍是 frontmatter-only：只保存 frontmatter，会丢失正文与目录资源；完整导入尚未实现，不能宣称已完成。

---

## 5. Toolkit 与安全边界

Toolkit 只能获得清洗后的上下文读取、声明式 capability proposal、已发布 Skill 的受控查看和受控角色委派，不得传入 Skill handler、shell/kubectl/Arthas executor、`ActionExecutor`、Task Center runner、credential、database object 或 Evidence writer。即使 AgentScope `MCPClient` 能被 Toolkit 直接调用，生产 P0 也不得传入 live MCP client，仍只传递 capability descriptors/proposals。

---

## 6. 分阶段路线

### P0：单诊断角色、确定性协调、分析-only 2.x adapter

1. 使用 `agentscope==2.0.4.post1` 与 `Python 3.11` 基线核验 wheel 签名。
2. 实现可信单诊断角色 `agentscope.agent.Agent` adapter，只交换清洗后的 context、能力描述和受限输出 schema。
3. 使用 `AgentEvent`、`RequireUserConfirmEvent`、`RequireExternalExecutionEvent` 映射平台事件，不改变安全治理链。
4. 补齐 Skill 正文、目录资源、provenance/version 的**全目录 digest**保存；在完整导入实现前保持 frontmatter-only gap 显式可见。

### P1：评估 2.x 团队 API

评估 `SubAgentTemplate + TeamCreate + AgentCreate + TeamSay` 的受控协作，不把旧 worker-as-tool 或消息总线写成 2.x 目标 API。团队事件仍是 analysis/inference，不能直接成为 Evidence；诊断角色输出汇总后仍由 Planner 产生受治理的 capability proposal。

### P2：隔离运行时与可观测性

在固定身份、严格 RPC schema、配额约束的隔离 worker 中评估真实 MCP 与完整 Skill 导入；增加成本、路由质量、proposal 命中率、SafetyGate 拒绝率、Evidence 完整度和回放指标，不改变数据库/文件权威。

---

## 7. API 与前端路线

- 主入口：`POST /api/agent/sessions`、`/analyze`、`/plan`、action confirmation、`/events`、`/reports`。
- 执行：所有 action 通过 `ActionExecutor` 和 Task Center；报告只引用 Evidence。
- 兼容：`/api/agent/send_message` 不再调用自由 AI Chat；`/api/agent-fw/*`、`/api/ai/chat|explain|summarize|suggest|chat/history|cases` 返回 410 gone。
- 前端：只保留 `static/js/components/agent-chat.js` 的 Session-backed 工作台；高级诊断继续作为人工回退。

---

## 8. 验收

- [x] Python 3.11+ 基线已核验。
- [x] `agentscope==2.0.4.post1` 精确 pin 已核验。
- [x] AgentScope 2.x 公开 API/runtime contract 已核验；见 `tools/verify_agentscope_contract.py` 与 `docs/references/agentscope-2.0.4.post1-runtime-contract.md`。
- [x] 单诊断角色由 `agentscope.agent.Agent + ChatModelBase + Toolkit + AgentState + ContextConfig + ReActConfig` 构建，且没有独立 formatter 参数。
- [x] `Toolkit(tools=..., skills_or_loaders=..., mcps=..., tool_groups=...)` 不包含 live executor/client/credential/database/Evidence writer。
- [ ] `agentscope.skill.LocalSkillLoader` 产生 `Skill.markdown`；`agentscope.tool._builtin.SkillViewer` 仅只读返回目标正文。
- [ ] `agentscope.workspace.LocalWorkspace` 的完整目录复制、`.mcp`、`skills/`、`sessions/` 与平台**全目录 digest**契约均有测试。
- [x] P0 保留 `AgentCoordinator` 确定性协调和唯一执行治理链；真实动作生成 `task_logs.id`，并以同一值作为 `run_id` 关联 Evidence。
- [ ] P1 仅评估 `SubAgentTemplate`、`TeamCreate`、`AgentCreate`、`TeamSay`；事件映射包含 `RequireExternalExecutionEvent`。

### Task 5 P0 completion state

- [x] Single-role Agent construction
- [x] Toolkit live-object boundary
- [x] P0 deterministic Coordinator and execution chain
- [ ] LocalSkillLoader/SkillViewer integration
- [ ] LocalWorkspace/full-directory digest
- [ ] P1 SubAgentTemplate + TeamCreate + AgentCreate + TeamSay

The proven production chain is `AGENT_ROLE_RUNTIME=agentscope` -> `AgentCoordinator` -> `AgentScopeAgentFactory` -> real `Agent.reply()` -> `ModelGatewayChatModel` -> `DefaultModelGatewayCompletionPort` -> Model Gateway -> strict DiagnosisRoleRuntime normalization. The factory creates `Toolkit(tools=[], skills_or_loaders=[], mcps=[], tool_groups=[])` and `ReActConfig(max_iters=1)` for each task.

Trusted server configuration selects the runtime; request cannot select runtime, factory, driver, timeout, or model configuration. Explicit AgentScope failures fail closed without builtin fallback. The default deployment remains builtin and optional-import-safe.

Deferred: full Skill package import, read-only SkillViewer integration, LocalWorkspace/full-directory digest integration, live MCP integration, P1 `SubAgentTemplate + TeamCreate + AgentCreate + TeamSay`, and the P2 isolated worker.

### Verification status (2026-07-25)

- The default **builtin runtime core chain is VERIFIED PASSING** in this environment (no AgentScope wheel required): `tests/test_diagnosis_role_runtime_adapter.py` (builtin + agentscope-adapter path) and `tests/test_agent_coordinator.py` all pass. `BuiltinDiagnosisRoleRuntimeAdapter` -> `DiagnosisRoleRuntime` is the proven production path.
- The AgentScope-dependent tests in `tests/test_agentscope_single_role_runtime.py`, `tests/test_agentscope_chat_model.py` and `tests/test_agentscope_runtime_contract.py` require the verified wheel/runtime (env `AGENTSCOPE_RUNTIME_DIR` / `AGENTSCOPE_WHEEL_PATH`). They are now marked with `@pytest.mark.skipif` and are skipped by design in environments without the wheel. This is an **EXPECTED, deferred status — NOT a legacy bug**.
- The three remaining `[ ]` items below (LocalSkillLoader/SkillViewer integration, LocalWorkspace/full-directory digest, P1 `SubAgentTemplate + TeamCreate + AgentCreate + TeamSay`) are explicitly **Deferred**. They are guarded as unchecked by `tests/test_docs_architecture_contract.py`; do **NOT** mark them `[x]` or treat them as bugs. They are reserved integration points (see TODO markers in `backend/agent/agentscope_agent_factory.py` and `services/agent_harness/agent_coordinator.py`).
