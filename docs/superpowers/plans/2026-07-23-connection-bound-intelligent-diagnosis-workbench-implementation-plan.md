# Connection-Bound Intelligent Diagnosis Workbench Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 将智能诊断作为连接池右侧工作区的连接级标签，并收拢重复导航与会话展示。

**Architecture:** `ConnectionStore.focusId` 决定当前运行连接，`ConnectionWorkspace` 将连接转换为 Agent `DiagnosisScope + runtime_target` 后挂载现有共享工作台。旧诊断中心仅保留兼容，所有可见入口转向连接级 Agent 标签或全局抽屉。

**Tech Stack:** 原生 JavaScript、HTML、CSS、Flask 现有 Agent API、pytest、Node.js 合约测试。

## Global Constraints

- 不新增第二套 Agent、Session、Plan、Evidence 或执行链。
- 连接工作区始终使用 Pod Scope + exact `connection_id`；`service_name` 仅作为 metadata，不猜测或自动升级 Service Scope。
- Agent 标签在 Pod Connected 时可用，JVM 动作继续由能力与 SafetyGate 管控。
- 保留 `/diagnosis-center` 兼容页面，本阶段只移除主导航入口。
- 不修改数据库表，不执行数据迁移。
- 不自动 stage、commit 或 push。

---

### Task 1: 连接上下文适配与 Agent 标签

**Files:**
- Modify: `static/js/components/connection-workspace.js`
- Modify: `static/js/app-ui.js`
- Test: `tests/test_connection_bound_agent_workspace.py`

**Interfaces:**
- Consumes: `ConnectionStore.getFocusConnection()`、`window.renderDiagnosisAgentWorkbench(container, context)`。
- Produces: `ConnectionWorkspace.getDiagnosisContext(connection?)`、工作区标签 `agent`。

- [ ] **Step 1: 编写失败测试**

验证 Pod Connected 时存在“智能诊断”标签、上下文始终为 Pod Scope 且包含当前 exact `connection_id`，服务名仅保留在 metadata。

- [ ] **Step 2: 运行测试确认失败**

Run: `pytest tests/test_connection_bound_agent_workspace.py -q`

Expected: FAIL，提示缺少 `agent` 标签或 `getDiagnosisContext`。

- [ ] **Step 3: 实现连接上下文适配**

在 `connection-workspace.js` 增加：

```javascript
function buildDiagnosisContext(connection, vm) {
  const serviceName = firstValue(connection.service_name, connection.serviceName);
  const scope = { scope_type: 'pod', cluster_name: vm.cluster, namespace: vm.namespace, pod_name: vm.pod, container_name: vm.container };
  if (serviceName) scope.metadata = { service_name: serviceName };
  scope.runtime_target = {
    status: 'resolved', source: 'connection_pool', connection_id: vm.id,
    cluster_name: vm.cluster, namespace: vm.namespace, pod_name: vm.pod,
    container_name: vm.container, java_pid: vm.pid === '—' ? '' : vm.pid, level: vm.level
  };
  return { scope };
}
```

服务级稳定 Scope 由未来服务选择入口负责；连接工作区不从连接 metadata 推断或自动升级 Service Scope。

将 `agent` 标签放在监控之后，并通过 `renderDiagnosisAgentWorkbench` 挂载。

- [ ] **Step 4: 增加 Deep Link**

为 `agent`、`intelligent-diagnosis` 和 `diagnosis-agent` 增加工作区映射，并纳入 `WORKSPACE_MANAGED_TABS`。

- [ ] **Step 5: 运行测试确认通过**

Run: `pytest tests/test_connection_bound_agent_workspace.py -q`

Expected: PASS。

### Task 2: 主导航与全局入口收拢

**Files:**
- Modify: `static/index.html`
- Modify: `static/js/app-ui.js`
- Modify: `static/js/components/agent-chat.js`
- Test: `tests/test_diagnosis_frontend.py`

**Interfaces:**
- Consumes: `ConnectionWorkspace.switchTab('agent')`、`ConnectionWorkspace.getDiagnosisContext()`。
- Produces: 可见主入口仅包含连接工作区 Agent 标签和全局抽屉。

- [ ] **Step 1: 更新失败测试**

断言左侧不存在 `data-side-group="diagnosis"`，并断言 `openIntelligentDiagnosis()` 优先进入连接工作区 Agent 标签。

- [ ] **Step 2: 运行测试确认失败**

Run: `pytest tests/test_diagnosis_frontend.py -q`

Expected: FAIL，仍检测到旧诊断中心菜单。

- [ ] **Step 3: 删除重复可见菜单**

从 `static/index.html` 删除诊断中心侧栏组，保留旧 Panel 作为兼容挂载点。

- [ ] **Step 4: 重定向入口**

`openIntelligentDiagnosis()` 在存在焦点连接时调用 `ConnectionWorkspace.switchTab('agent')`；否则调用 `openDiagnosisAgent({})`。`openDiagnosisAgent` 未收到明确上下文时自动读取焦点连接上下文。

- [ ] **Step 5: 运行测试确认通过**

Run: `pytest tests/test_diagnosis_frontend.py -q`

Expected: PASS。

### Task 3: 会话列表收纳与连接范围提示

**Files:**
- Modify: `static/js/components/agent-chat.js`
- Modify: `static/css/components/diagnosis.css`
- Test: `tests/test_intelligent_diagnosis_workbench.py`

**Interfaces:**
- Consumes: 连接上下文中的 `runtime_target.source=connection_pool`。
- Produces: 默认收起的紧凑会话列表和连接池绑定提示。

- [ ] **Step 1: 编写失败测试**

验证初始化及新建诊断后 `sessionsExpanded === false`，连接池上下文渲染“当前连接”提示。

- [ ] **Step 2: 运行测试确认失败**

Run: `pytest tests/test_intelligent_diagnosis_workbench.py -q`

Expected: FAIL，当前默认展开会话列表。

- [ ] **Step 3: 修改默认状态与样式**

将初始化和 reset 的 `sessionsExpanded` 设为 `false`；会话列表改为单列紧凑行，并限制展开区域高度。

- [ ] **Step 4: 增加绑定提示**

上下文横幅在 `runtime_target.source === 'connection_pool'` 时显示“由连接池当前连接提供运行目标”。

- [ ] **Step 5: 运行测试确认通过**

Run: `pytest tests/test_intelligent_diagnosis_workbench.py -q`

Expected: PASS。

### Task 4: 定向与聚合回归

**Files:**
- Verify only.

- [ ] **Step 1: 运行定向测试**

Run: `pytest tests/test_connection_bound_agent_workspace.py tests/test_diagnosis_frontend.py tests/test_intelligent_diagnosis_workbench.py tests/test_workspace_reconnect_flow.py -q`

Expected: PASS。

- [ ] **Step 2: 运行前端与 Agent 聚合测试**

Run: `pytest tests/test_diag_layout_and_newapi.py tests/test_task_center_frontend.py tests/test_agent_* tests/test_diagnosis_* -q`

Expected: PASS；若存在与本任务无关的历史失败，只记录不修改。

- [ ] **Step 3: 检查变更范围**

Run: `git diff -- docs/superpowers/specs/2026-07-23-connection-bound-intelligent-diagnosis-workbench-design.md docs/superpowers/plans/2026-07-23-connection-bound-intelligent-diagnosis-workbench-implementation-plan.md static/index.html static/js/app-ui.js static/js/components/connection-workspace.js static/js/components/agent-chat.js static/css/components/diagnosis.css tests/test_connection_bound_agent_workspace.py tests/test_diagnosis_frontend.py tests/test_intelligent_diagnosis_workbench.py`

Expected: 只包含本计划相关改动，不覆盖工作区其他未提交内容。
