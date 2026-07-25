# CPU High Real Diagnosis Closed Loop Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 以 Java 服务 CPU 持续过高为首个纵向场景，打通自然语言分析、确定性诊断计划、低风险自动执行、Profiler 人工确认、Evidence、版本化报告和服务记忆候选。

**Architecture:** `ProblemAnalyzer` 识别 `cpu_high`，`AgentCoordinator` 调用 CPU 诊断角色（`DiagnosisRoleDefinition`）形成假设，`DiagnosisPlanner` 只选择 CapabilityRegistry 中已发布且可执行的 `jvm_dashboard`、`thread_top`、`thread_stack`、`jvm_info` 和 `profiler_cpu`。真实动作唯一经过 `SafetyGate -> ActionExecutor -> Task Center -> task_logs.id -> Evidence`。

**Tech Stack:** Flask、Python 3.11+、AgentScope 2.0.4.post1、Arthas、async-profiler、SQLite、原生 JavaScript、pytest。

---

## Global Constraints

- 必须先完成 DiagnosisRole 术语改造和数据库权威重建。
- 连接工作区始终使用 Pod Scope + exact connection/container。
- `service_name` 只作为 metadata 和记忆归属，不改变执行 Scope。
- 低风险只读动作自动执行；`profiler_cpu` 必须人工确认。
- 不允许任意 Shell、Heap Dump、Pod 重启、JVM 参数修改或未发布能力。
- 模型文本不能成为 Evidence。
- 不自动 stage、commit、reset、checkout 或 clean。
- 执行顺序固定为：术语契约与代码重命名 → 数据库 Schema 安装 → 角色任务持久化 → 本 CPU 闭环；本计划不得跳过前置阶段。

### Task 1: 建立 CPU 闭环契约测试

**Files:**
- Create: `tests/test_cpu_high_diagnosis_closed_loop.py`
- Modify: `tests/test_diagnosis_planner.py`
- Modify: `tests/test_agent_safety_gate.py`

- [ ] **Step 1: 编写问题分析测试**

```python
def test_cpu_high_problem_produces_required_evidence(problem_analyzer, pod_scope):
    result = problem_analyzer.analyze(
        "orders-service CPU 持续超过 80%，定位热点线程和方法",
        pod_scope,
    )
    assert result.symptom_type == "cpu_high"
    assert result.required_evidence == (
        "jvm_overview",
        "top_cpu_threads",
        "thread_stacks",
        "gc_summary",
        "cpu_profile",
    )
```

- [ ] **Step 2: 编写计划测试**

断言计划顺序为：

```text
cpu.jvm_overview
cpu.thread_top
cpu.thread_stack
cpu.jvm_info
cpu.profiler
```

前四步自动执行，最后一步 `need_confirmation=True`。

- [ ] **Step 3: 运行测试确认失败**

Run: `pytest tests/test_cpu_high_diagnosis_closed_loop.py -q`

Expected: FAIL，当前没有完整 CPU 场景模板。

### Task 2: 固化 CPU 诊断角色和问题分析

**Files:**
- Modify: `config/agents/diagnosis/roles/cpu-performance.yaml`
- Modify: `config/agents/diagnosis/roles/cpu-performance.md`
- Modify: `services/agent_harness/problem_analyzer.py`
- Test: `tests/test_cpu_high_diagnosis_closed_loop.py`

- [ ] **Step 1: 配置 CPU 角色**

```yaml
role_key: cpu-performance-role
name: CPU Performance Role
domain: cpu_performance
symptom_types:
  - cpu_high
  - cpu_saturation
tool_refs:
  - jvm_dashboard
  - thread_top
  - thread_stack
  - jvm_info
  - profiler_cpu
status: published
```

- [ ] **Step 2: 输出结构化分析**

`ProblemAnalyzer` 的 `cpu_high` 分支输出：

```python
CpuHighAnalysis(
    symptom_type="cpu_high",
    hypotheses=(
        "business_thread_hotspot",
        "lock_spin_or_contention",
        "gc_cpu_pressure",
        "traffic_or_queue_growth",
    ),
    required_evidence=(
        "jvm_overview",
        "top_cpu_threads",
        "thread_stacks",
        "gc_summary",
        "cpu_profile",
    ),
)
```

- [ ] **Step 3: 运行分析测试**

Run: `pytest tests/test_cpu_high_diagnosis_closed_loop.py -q`

Expected: 问题分析部分通过。

### Task 3: 生成确定性 CPU 诊断计划

**Files:**
- Modify: `services/agent_harness/diagnosis_planner.py`
- Modify: `services/agent_harness/contracts.py`
- Modify: `services/agent_harness/capability_registry.py`
- Test: `tests/test_diagnosis_planner.py`

- [ ] **Step 1: 增加 CPU 场景计划模板**

```python
CPU_HIGH_PLAN = (
    CpuPlanStep(
        plan_step_id="cpu.jvm_overview",
        capability_source="mcp_tool",
        capability_id="jvm_dashboard",
        expected_evidence_type="jvm_overview",
        risk_level="low",
        need_confirmation=False,
        params={"n": 1},
    ),
    CpuPlanStep(
        plan_step_id="cpu.thread_top",
        capability_source="mcp_tool",
        capability_id="thread_top",
        expected_evidence_type="top_cpu_threads",
        risk_level="low",
        need_confirmation=False,
        params={"top_n": 10, "check_deadlock": True},
    ),
    CpuPlanStep(
        plan_step_id="cpu.thread_stack",
        capability_source="mcp_tool",
        capability_id="thread_stack",
        expected_evidence_type="thread_stacks",
        risk_level="low",
        need_confirmation=False,
        params={"top_thread_count": 10, "expand_stack": True},
    ),
    CpuPlanStep(
        plan_step_id="cpu.jvm_info",
        capability_source="mcp_tool",
        capability_id="jvm_info",
        expected_evidence_type="gc_summary",
        risk_level="low",
        need_confirmation=False,
        params={},
    ),
    CpuPlanStep(
        plan_step_id="cpu.profiler",
        capability_source="mcp_tool",
        capability_id="profiler_cpu",
        expected_evidence_type="cpu_profile",
        risk_level="medium",
        need_confirmation=True,
        params={"duration": 30, "event": "cpu"},
    ),
)
```

- [ ] **Step 2: 过滤不可用能力**

Planner 只能使用 `CapabilityRegistry.list_available()` 返回的 option；Profiler 不可用时保留 `need_action`，不能替换为任意 Shell。

- [ ] **Step 3: 运行计划测试**

Run: `pytest tests/test_diagnosis_planner.py tests/test_capability_registry.py -q`

Expected: PASS。

### Task 4: 自动执行低风险步骤

**Files:**
- Modify: `services/agent_harness/action_executor.py`
- Modify: `services/agent_harness/safety_gate.py`
- Modify: `services/agent_harness/task_center_bridge.py`
- Modify: `api/agent.py`
- Test: `tests/test_agent_task_center_api.py`

- [ ] **Step 1: SafetyGate 明确 CPU 策略**

```python
CPU_AUTO_CAPABILITIES = {"jvm_dashboard", "thread_top", "thread_stack", "jvm_info"}
CPU_CONFIRM_CAPABILITIES = {"profiler_cpu"}
CPU_DENIED_CAPABILITIES = {"heapdump", "vmoption", "shell", "pod_restart"}
```

- [ ] **Step 2: 自动执行前四步**

计划创建后，服务端依次执行所有 `allowed` 且 `need_confirmation=False` 的步骤。每一步必须产生：

```text
task_logs.id
agent_events.role_start / tool_start / evidence
step status and Evidence reference
```

- [ ] **Step 3: Profiler 停在待确认状态**

API 返回：

```json
{
  "status": "needs_confirmation",
  "action_id": "action_cpu_profiler",
  "risk_level": "medium",
  "reason": "CPU sampling consumes target resources and creates an artifact"
}
```

- [ ] **Step 4: 运行执行测试**

Run: `pytest tests/test_agent_safety_gate.py tests/test_agent_task_center_api.py tests/test_agent_task_center_bridge.py -q`

Expected: PASS。

### Task 5: 接入真实 Profiler 确认执行

**Files:**
- Modify: `services/agent_harness/action_executor.py`
- Modify: `services/profiler_service.py`
- Modify: `services/profiler_skill_handler.py`
- Modify: `api/agent.py`
- Test: `tests/test_profiler_migration.py`
- Test: `tests/test_cpu_high_diagnosis_closed_loop.py`

- [ ] **Step 1: 确认后创建 Task Center run**

确认请求必须携带持久化 `action_id`，服务端重新读取计划，不接受客户端重写 duration、event、target 或 connection_id。

- [ ] **Step 2: 绑定 Profiler task 与 run_id**

`profiler_tasks` 继续保存异步运行状态，但增加或使用关联字段将其绑定到 `task_logs.id`。正式 Evidence 只引用 run_id 和 artifact path。

- [ ] **Step 3: 产物归属**

产物保存为：

```text
data/profiler/{run_id}/arthas-profiler-{pod}-{timestamp}.html
```

Task Center `result_json` 保存：

```json
{
  "artifact_refs": [
    {
      "artifact_type": "profiler_artifact",
      "path": "data/profiler/run_xxx/arthas-profiler-orders.html",
      "format": "html"
    }
  ]
}
```

- [ ] **Step 4: 运行 Profiler 测试**

Run: `pytest tests/test_profiler_migration.py tests/test_cpu_high_diagnosis_closed_loop.py -q`

Expected: PASS。

### Task 6: 归集 CPU Evidence

**Files:**
- Modify: `services/agent_harness/evidence_collector.py`
- Modify: `services/agent_harness/contracts.py`
- Modify: `api/agent.py`
- Test: `tests/test_evidence_collector.py`
- Test: `tests/test_agent_evidence_api.py`

- [ ] **Step 1: 定义证据类型**

```python
CPU_EVIDENCE_TYPES = {
    "jvm_overview",
    "top_cpu_threads",
    "thread_stacks",
    "gc_summary",
    "cpu_profile",
}
```

- [ ] **Step 2: 只从真实 run 生成 Evidence**

每条 Evidence 必须验证：run 属于当前用户、当前 session、当前 scope，且 run status 为 completed 或 failed-with-result。

- [ ] **Step 3: 运行 Evidence 测试**

Run: `pytest tests/test_evidence_collector.py tests/test_agent_evidence_api.py -q`

Expected: PASS。

### Task 7: 生成版本化 CPU 报告

**Files:**
- Modify: `services/agent_harness/report_writer.py`
- Modify: `services/agent_harness/diagnostic_reporter.py`
- Modify: `api/agent.py`
- Test: `tests/test_diagnosis_report_versions.py`
- Test: `tests/test_agent_report_api.py`

- [ ] **Step 1: 报告输入分层**

```python
report_input = {
    "facts": evidence_facts,
    "inferences": role_results,
    "unresolved_questions": unresolved_questions,
    "missing_evidence": missing_evidence,
}
```

- [ ] **Step 2: 强制引用 Evidence**

每个 root cause 或排除项必须包含 `evidence_ids`。没有 Profiler 时允许生成报告，但必须标记 `cpu_profile` 缺失和置信度上限。

- [ ] **Step 3: 支持重新生成**

重新生成创建 `version + 1`，旧版本不可覆盖。

- [ ] **Step 4: 运行报告测试**

Run: `pytest tests/test_diagnosis_report_versions.py tests/test_agent_report_api.py -q`

Expected: PASS。

### Task 8: 生成服务记忆候选

**Files:**
- Modify: `services/agent_harness/memory_candidate_extractor.py`
- Modify: `api/agent.py`
- Modify: file-memory tests

- [ ] **Step 1: 校验服务归属**

只有 `scope.metadata.service_name` 存在时才能生成候选。

- [ ] **Step 2: 写入候选文件**

```markdown
## CPU High Candidate

- session_id: session_xxx
- report_id: report_xxx
- evidence_run_ids: [run_1, run_2]
- applicability: orders-service
- status: pending_review
```

- [ ] **Step 3: 运行记忆测试**

Run: `pytest tests/test_memory_candidate_extractor.py tests/test_agent_convergence_baseline.py -q`

Expected: PASS。

### Task 9: 完善工作台执行与报告交互

**Files:**
- Modify: `static/js/components/agent-chat.js`
- Modify: `static/css/components/diagnosis.css`
- Modify: `static/demo.html`
- Test: `tests/test_intelligent_diagnosis_workbench.py`

- [ ] **Step 1: 展示 CPU 诊断阶段**

工作台展示：问题分析、计划、自动执行、待确认、Evidence、报告六个阶段。

- [ ] **Step 2: 实现确认交互**

Profiler 卡片必须显示 duration、event、目标 Pod/容器、风险和预计产物；确认按钮只提交 action_id。

- [ ] **Step 3: 报告状态**

显示 `未生成 / 生成中 / 已生成 / 失败`，已生成时提供“重新生成”。

- [ ] **Step 4: 运行前端测试**

Run: `pytest tests/test_intelligent_diagnosis_workbench.py tests/test_diagnosis_frontend.py -q`

Expected: PASS。

### Task 10: 纵向闭环和聚合回归

**Files:**
- Verify only.

- [ ] **Step 1: 运行 CPU 纵向测试**

Run:

```powershell
pytest tests/test_cpu_high_diagnosis_closed_loop.py tests/test_diagnosis_planner.py tests/test_agent_safety_gate.py tests/test_agent_task_center_api.py tests/test_evidence_collector.py tests/test_diagnosis_report_versions.py tests/test_memory_candidate_extractor.py tests/test_intelligent_diagnosis_workbench.py -q
```

Expected: PASS。

- [ ] **Step 2: 运行 Agent/诊断聚合测试**

Run:

```powershell
pytest tests/test_agent_* tests/test_diagnosis_* tests/test_profiler_migration.py tests/test_task_center_frontend.py -q
```

Expected: PASS；只排除已经登记且与本计划无关的历史失败。

- [ ] **Step 3: 差异检查**

Run: `git diff --check`

Expected: exit 0。
