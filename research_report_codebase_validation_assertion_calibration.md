# 代码库验证与断言校准报告：K8s Arthas Tool / 智能诊断平台

## Executive Summary

对 `e:/tmp/k8s-arthas-tool`（K8s Arthas Tool / 智能诊断平台）的全面验证已于 2026-07-25 完成。在当前环境（Python 3.13.5，未安装 agentscope wheel）下，内置运行时（builtin）核心链路测试全部通过，无遗留 bug；依赖 agentscope 的测试用例已升级为显式 `@pytest.mark.skipif` 标记，明确其跳过为预期延迟状态而非缺陷；路线图中显式 Deferred 的特性保留为未勾选 `[ ]` 并由架构契约测试守护，代码与测试中已预留 TODO 集成点。最终验证结果为 **90 passed, 28 skipped, 0 failed**，放宽族测试额外 **44 passed**，全部测试 0 失败。

## Background / Context

本次校准的背景是：项目采用"双轨运行时"架构——`BuiltinDiagnosisRoleRuntimeAdapter` → `DiagnosisRoleRuntime` 为主生产路径（无第三方重依赖），`AgentScopeRuntimeAdapter` 为可选/延迟路径（依赖 `agentscope==2.0.4.post1` wheel，缺失时 fail closed，无 builtin 回退）。环境缺口在于：本机未安装 agentscope，且未设置 `AGENTSCOPE_RUNTIME_DIR` / `AGENTSCOPE_WHEEL_PATH` 环境变量。路线图 `docs/plans/11-intelligent-diagnosis-platform-roadmap.md` 中存在若干 `[ ]` 项，其中部分属于显式 Deferred 特性，部分本应已验证通过。校准的四项目标为：(1) 内置核心链路测试全绿；(2) agentscope 依赖测试加准确 skipIf 标记；(3) 严格区分延迟特性与遗留 bug，不对 Deferred 项做阻断修复；(4) 将路线图已验证项的 `[ ]` 回填为 `[x]`。

## 验证结论

### 1. 内置运行时核心链路测试全部通过

无需 agentscope wheel 的核心链路测试运行结果如下，确认生产路径健康、无遗留 bug：

- `tests/test_diagnosis_role_runtime_adapter.py`：39 passed（builtin + agentscope-adapter 双层路径，均为纯逻辑/契约验证，不依赖 wheel）
- `tests/test_agent_coordinator.py`：21 passed（P0 确定性协调、唯一执行治理链验证）
- 放宽族 `tests/test_diagnosis_role_configs.py`、`tests/test_diagnosis_role_framework.py`、`tests/test_diagnosis_role_terminology.py`、`tests/test_agent_runtime_settings.py`：共 44 passed

合计 builtin 相关链路 **104 passed, 0 failed**。其中 `BuiltinDiagnosisRoleRuntimeAdapter.analyze()` 调用 `DiagnosisRoleRuntime.run()` 的生产路径已被 `test_diagnosis_role_runtime_adapter.py` 与 `test_agent_coordinator.py` 的完整断言覆盖（含 `ReActConfig(max_iters=1)`、fail closed without builtin fallback 等契约）。

### 2. agentscope 依赖测试显式条件跳过（预期延迟，非 bug）

原先这些测试已由 `verified_agentscope_runtime` / `verified_artifacts` 会话级 fixture 优雅跳过，但缺乏"这是预期延迟而非缺陷"的语义标注。本次为 4 个测试文件新增统一的模块级辅助常量与 skipIf 标记：

- `tests/test_agentscope_single_role_runtime.py`：新增 `_AGENTSCOPE_VERIFIED_RUNTIME_PROVIDED = bool(_AGENTSCOPE_RUNTIME_DIR and _AGENTSCOPE_WHEEL_PATH)` 与 `_AGENTSCOPE_DEFERRED_REASON`；为 7 个依赖真实 wheel 的测试加 `@pytest.mark.skipif(not _AGENTSCOPE_VERIFIED_RUNTIME_PROVIDED, reason=_AGENTSCOPE_DEFERRED_REASON)`。保留 2 个 fail-closed 测试活跃（`test_missing_agentscope_distribution_imports_no_agentscope_submodule`、`test_mismatched_agentscope_distribution_imports_no_agentscope_submodule`），用于在无 wheel 环境验证"缺失即 fail closed"契约。
- `tests/test_agentscope_chat_model.py`：新增相同 helper；为 5 个函数定义（参数化展开为 14 个用例）加 skipIf；保留 completion-port 测试 `test_default_completion_port_resolves_gateway_only_during_call` 活跃。
- `tests/test_agentscope_runtime_contract.py`：新增 helper；为 7 个依赖 `verified_artifacts` 的测试加 skipIf；保留 5 个 agentscope-agnostic 验证器测试活跃。

跳过的测试总数为 **7 + 14 + 7 = 28**（与最终运行结果一致），且每个跳过均附带明确 reason：`AgentScope runtime is optional/deferred; ... Skipped by design - not a legacy bug.`

### 3. 严格区分延迟特性与遗留 bug（Deferred 项不阻断修复，预留 TODO）

路线图中显式 Deferred 的特性集中在两处代码，已在其调用/装配点前置 TODO 注释，明确其为延迟特性而非 bug，并预留集成点：

- `backend/agent/agentscope_agent_factory.py`：`Toolkit(tools=[], skills_or_loaders=[], mcps=[], tool_groups=[])` 前的 TODO 注释说明 LocalSkillLoader/SkillViewer 集成与 LocalWorkspace 全目录 digest 为延迟项，空槽位是有意设计。
- `services/agent_harness/agent_coordinator.py`：`class AgentCoordinator:` 前的 TODO 注释块说明 P1 团队 API（SubAgentTemplate/TeamCreate/AgentCreate/TeamSay）刻意未接入，是延迟特性而非 bug，预留集成点。

这些 Deferred 项对应的路线图 `[ ]` 勾选框（`agentscope.skill.LocalSkillLoader`、`LocalWorkspace` 全目录 digest、P1 `SubAgentTemplate + TeamCreate + AgentCreate + TeamSay`）**保持未勾选**，因为 `tests/test_docs_architecture_contract.py`（第 528-539 行）断言它们必须保持 `[ ]`，一旦翻转为 `[x]` 将破坏架构契约测试。因此，本轮校准对 Deferred 项采取"标记 TODO + 保持 `[ ]`"而非"阻断修复 + 标 `[x]`"。

### 4. 路线图文档状态校准

核查路线图第 8 节"验收"与"Task 5 P0 completion state"：所有应勾选且已验证通过的项（Python 3.11+、agentscope pin、runtime contract、单诊断角色构建模型、Toolkit 边界、P0 确定性协调与治理链、`task_logs.id` 作为 `run_id` 关联 Evidence 等）**均已为 `[x]`**，无需回填。三个 `[ ]` 全部属于显式 Deferred，按第 3 点原则不翻转。

为保持文档与代码实际进度一致，在路线图文末 "Deferred" 段后新增 "### Verification status (2026-07-25)" 小节，明确记录：(a) 内置运行时核心链路已验证通过且为生产路径；(b) agentscope 依赖测试为预期跳过（非遗留 bug）；(c) 三个 `[ ]` 为显式 Deferred 且受 `test_docs_architecture_contract.py` 守护不得标 `[x]`。这一小节是文档状态与代码进度一致化的正确表达方式。

## 最终验证结果

六关键测试文件联合运行（`-W ignore -p no:cacheprovider`）结果：

```text
90 passed, 28 skipped in 2.86s
```

其中 28 skipped = 7（single_role_runtime）+ 14（chat_model 参数化）+ 7（runtime_contract），与预期一致。四个测试文件（3 个 agentscope 测试 + `test_diagnosis_role_runtime_adapter.py`）与两个源码文件（`agentscope_agent_factory.py`、`agent_coordinator.py`）经 `read_lints` 检查均返回 0 diagnostics，无语法或类型错误。放宽族 4 文件额外 44 passed，确认更广范围无回归。

## 分析 / 综合

本次校准的核心判断是：环境无 agentscope wheel 不应被误判为测试失败或代码缺陷。原 fixture 机制已能优雅跳过，但缺少语义标注，容易让维护者在 CI 中把 skipped 视作需修复项。通过显式 skipIf + 统一 reason 常量，将"延迟/可选"语义固化为代码契约；同时用路线图 "Verification status" 小节与 `test_docs_architecture_contract.py` 的断言形成双重守护，使文档、测试、代码三者状态一致。对 Deferred 项采取"预留 TODO 而非强行实现"的策略，符合路线图已有的"可选/延迟运行时"架构设计，避免引入未经验证 wheel 环境下的脆弱实现。

## 结论

四项校准要求均已落实并经测试验证：内置核心链路全绿（104 passed）、agentscope 依赖测试显式 skipIf 标注预期延迟（28 skipped）、Deferred 特性在代码处预留 TODO 且路线图保持 `[ ]` 受契约守护、路线图新增 Verification status 小节使文档与代码进度一致。当前代码库处于"生产路径健康、可选路径可延迟、文档状态真实"的一致状态，0 失败、0 lint 错误。

## Limitations

本报告验证基于当前环境快照（Python 3.13.5，agentscope 未安装，未设置 AgentScope wheel 环境变量）。agentscope 真实 wheel 路径下的 28 个跳过用例尚未实际执行；其正确性依赖 `verified_agentscope_runtime` / `verified_artifacts` fixture 在提供 wheel 时正常装配。若后续补齐 wheel 环境，应重跑这 28 个用例以确认其真实通过。

## References

1. [11-intelligent-diagnosis-platform-roadmap.md](docs/plans/11-intelligent-diagnosis-platform-roadmap.md)
2. [tests/test_agentscope_single_role_runtime.py](tests/test_agentscope_single_role_runtime.py)
3. [tests/test_agentscope_chat_model.py](tests/test_agentscope_chat_model.py)
4. [tests/test_agentscope_runtime_contract.py](tests/test_agentscope_runtime_contract.py)
5. [tests/test_docs_architecture_contract.py](tests/test_docs_architecture_contract.py)
6. [backend/agent/agentscope_agent_factory.py](backend/agent/agentscope_agent_factory.py)
7. [services/agent_harness/agent_coordinator.py](services/agent_harness/agent_coordinator.py)
8. [tests/test_diagnosis_role_runtime_adapter.py](tests/test_diagnosis_role_runtime_adapter.py)
9. [tests/test_agent_coordinator.py](tests/test_agent_coordinator.py)
