# Phase 1 治理型证据采集实施计划

> 历史记录，保留当时的判断和验收依据。当前功能见[文档导航](../README.md)，最新实测见[验收记录](../plans/2026-12-28-arthas-reliability-verification.md)。

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 落地 D6 系统账户与共享可见性、D5 Workload 合并、D1/D2 双信号证据，并补齐普通 Task Center 执行自动入库与热更新确认治理。

**Architecture:** 复用现有 users、agent_sessions、task_logs 与 EvidenceHub，不新增表。确定性代码负责身份、授权、合并与证据关联，所有真实动作继续经过 SafetyGate → ActionExecutor → Task Center → Evidence，远程 Node 执行继续明确拒绝。

**Tech Stack:** Python 3.11+、Flask、SQLite、pytest、原生 JavaScript。

**Spec:** [`docs/plans/2026-11-28-phase1-spec-and-acceptance.md`](2026-11-28-phase1-spec-and-acceptance.md)

## Global Constraints

- 不新增表、不做旧库原位迁移，不修改真实 `data/db/arthas.db`。
- 不创建提交、不重启 5005 服务、不连接真实集群。
- `task_logs.id` 是唯一权威 `run_id`；禁止用 `gc-<hex>` 或 `k8s-<hex>` 冒充治理执行。
- 禁止自由命令与任意文件读取；模型不得执行命令、提供事实、决定风险或晋升知识。
- REST 与 MCP 必须调用同一个主动会话可见性判断。
- Node 仅可过滤、预览和作为证据 Scope；直接执行返回 `unsupported_remote_node_execution`。
- 所有测试使用临时 SQLite 和桩对象；`TEMP`、`TMPDIR`、`--basetemp` 必须指向 E:。
- 用户禁止提交，因此本计划不包含 `git commit` 步骤。

---

### Task 1: 普通 Task Center 执行自动入库适配

**Files:**
- Modify: [`services/agent_harness/evidence_hub.py`](../../services/agent_harness/evidence_hub.py)
- Modify: [`services/agent_harness/evidence_collector.py`](../../services/agent_harness/evidence_collector.py)
- Modify: [`api/task_center.py`](../../api/task_center.py)
- Test: [`tests/test_task_center_evidence_adapter.py`](../../tests/test_task_center_evidence_adapter.py)

**Interfaces:**
- Consumes: `EvidenceCollector.from_task_run(run_record, action, scope, owner_id=None)`、`task_logs` 行、`DiagnosisScope.from_dict()`。
- Produces: `EvidenceHub.ingest_task_run(run_record: Mapping[str, Any], *, session_id: str = "") -> dict[str, Any]`，返回 `primary_evidence_id`、`evidence_ids`、`delivery_status`。

- [ ] **Step 1: 写失败测试**

```python
def test_ingest_task_run_creates_task_run_evidence(tmp_store):
    hub = EvidenceHub(session_store=tmp_store)
    result = hub.ingest_task_run({
        "id": "run-1", "user_id": 11, "status": "success",
        "target_json": '{"cluster_name":"prod","namespace":"orders","pod_name":"orders-1"}',
        "result_json": '{"artifacts":[]}', "exit_code": 0,
        "started_at": "2026-11-28T00:00:00", "finished_at": "2026-11-28T00:00:01",
    })
    assert result["primary_evidence_id"].startswith("ev-")
    assert result["evidence_ids"] == [result["primary_evidence_id"]]
```

- [ ] **Step 2: 运行测试确认失败**

Run: `python -m pytest -q tests/test_task_center_evidence_adapter.py::test_ingest_task_run_creates_task_run_evidence --basetemp=E:/tmp/pytest-phase1-task1`
Expected: FAIL，`EvidenceHub` 无 `ingest_task_run`。

- [ ] **Step 3: 实现普通执行适配**

```python
def ingest_task_run(self, run_record: Mapping[str, Any], *, session_id: str = "") -> dict[str, Any]:
    run_id = str(run_record.get("id") or "").strip()
    if not run_id:
        raise ValueError("run_id is required")
    target = json.loads(run_record.get("target_json") or "{}")
    scope = DiagnosisScope.from_dict(target)
    owner_id = int(run_record["user_id"])
    evidence = self._evidence_collector.from_task_run(
        run_record,
        action={"plan_id": "", "action_id": "", "owner_id": owner_id},
        scope,
        owner_id=owner_id,
    )
    primary = evidence[0].evidence_id
    return {
        "primary_evidence_id": primary,
        "evidence_ids": [item.evidence_id for item in evidence],
        "delivery_status": "delivered",
    }
```

实现时把空 Agent 锚点显式标记为普通执行上下文；无诊断会话时创建或复用 `incident_id=collection:<target_key>` 的证据账本会话，并保留空 `plan_id`/`action_id`。

- [ ] **Step 4: 在 Task Center 终态提交钩子调用适配**

```python
result_json["_evidence_delivery"] = "pending"
db.execute(
    "UPDATE task_logs SET status = ?, result_json = ?, finished_at = ? WHERE id = ? AND status NOT IN ('success','failed','cancelled')",
    (terminal_status, json.dumps(result_json), finished_at, run_id),
)
```

终态事务提交后调用 `get_evidence_hub(database=db).ingest_task_run(run_record)`；成功用条件更新写 `delivered`、`primary_evidence_id`、`evidence_ids`，失败保留 `pending`，不得回滚动作。

- [ ] **Step 5: 运行测试确认通过**

Run: `python -m pytest -q tests/test_task_center_evidence_adapter.py --basetemp=E:/tmp/pytest-phase1-task1`
Expected: PASS。

### Task 2: 系统服务账户与统一主动会话授权

**Files:**
- Modify: [`services/authorization_service.py`](../../services/authorization_service.py)
- Create: [`services/agent_harness/proactive_access.py`](../../services/agent_harness/proactive_access.py)
- Test: [`tests/test_proactive_access.py`](../../tests/test_proactive_access.py)

**Interfaces:**
- Consumes: `users`、`user_clusters`、`user_namespaces`、主动会话 Scope JSON。
- Produces: `ensure_proactive_system_user(database=None) -> int`、`can_view_proactive_session(user: Any, session: Mapping[str, Any], database=None) -> bool`。

- [ ] **Step 1: 写失败测试**

```python
def test_namespace_user_can_view_only_authorized_proactive_session(tmp_db):
    system_id = ensure_proactive_system_user(tmp_db)
    session = {"user_id": system_id, "scope": {"cluster_name": "prod", "namespace": "orders"}}
    alice = SimpleNamespace(id=1, is_admin=False)
    bob = SimpleNamespace(id=2, is_admin=False)
    grant(tmp_db, alice.id, "prod", "orders")
    grant(tmp_db, bob.id, "prod", "billing")
    assert can_view_proactive_session(alice, session, tmp_db) is True
    assert can_view_proactive_session(bob, session, tmp_db) is False
```

- [ ] **Step 2: 运行测试确认失败**

Run: `python -m pytest -q tests/test_proactive_access.py --basetemp=E:/tmp/pytest-phase1-task2`
Expected: FAIL，模块或函数不存在。

- [ ] **Step 3: 实现系统账户与共享授权**

```python
SYSTEM_USERNAME = "system:proactive-diagnosis"

def ensure_proactive_system_user(database=None) -> int:
    db = database or default_db
    row = db.fetch_one("SELECT id FROM users WHERE username = ?", (SYSTEM_USERNAME,))
    if row:
        return int(row["id"])
    return int(db.insert("users", {
        "username": SYSTEM_USERNAME,
        "password_hash": "!disabled-system-account",
        "role": "user",
        "status": "inactive",
        "auth_source": "system",
    }))
```

`can_view_proactive_session` 先判断 admin；普通用户必须同时通过 `can_access_cluster` 与 Scope 中每个 Namespace 的 `can_access_namespace`。Scope 缺失、损坏或跨 Namespace 覆盖不完整时返回 False。

- [ ] **Step 4: 运行测试确认通过**

Run: `python -m pytest -q tests/test_proactive_access.py --basetemp=E:/tmp/pytest-phase1-task2`
Expected: PASS。

### Task 3: D6 会话系统归属、幂等与 REST/MCP 可见性

**Files:**
- Modify: [`services/agent_harness/evidence_hub.py`](../../services/agent_harness/evidence_hub.py)
- Modify: [`services/agent_harness/session_store.py`](../../services/agent_harness/session_store.py)
- Modify: [`services/anomaly_detector.py`](../../services/anomaly_detector.py)
- Test: [`tests/test_evidence_hub.py`](../../tests/test_evidence_hub.py)
- Test: [`tests/test_mcp_diagnosis_hub.py`](../../tests/test_mcp_diagnosis_hub.py)
- Test: [`tests/test_agent_evidence_api.py`](../../tests/test_agent_evidence_api.py)

**Interfaces:**
- Consumes: Task 2 的 `ensure_proactive_system_user()`、`can_view_proactive_session()`。
- Produces: `EvidenceHub._get_visible_session(session_id, user_id)`、`trigger_proactive_triage(..., user_id: int | None = None, signal_type: str, signal_id: str, status_fingerprint: str = "", workload: Mapping[str, Any] | None = None)`。

- [ ] **Step 1: 写失败测试**

```python
def test_same_event_uid_reuses_system_owned_session(store, hub, monkeypatch):
    first = hub.trigger_proactive_triage(
        event_id=1, cluster="prod", namespace="orders", pod="orders-1",
        rule_name="OOMKilled", severity="warning", message="oom",
        signal_type="event", signal_id="uid-1",
    )
    second = hub.trigger_proactive_triage(
        event_id=2, cluster="prod", namespace="orders", pod="orders-1",
        rule_name="OOMKilled", severity="warning", message="oom",
        signal_type="event", signal_id="uid-1",
    )
    assert first["session_id"] == second["session_id"]
    session = store.get_session(first["session_id"])
    assert session["user_id"] == ensure_proactive_system_user()
    assert session["scope"]["trigger_source"] == "anomaly_auto"
```

- [ ] **Step 2: 运行测试确认失败**

Run: `python -m pytest -q tests/test_evidence_hub.py::test_same_event_uid_reuses_system_owned_session --basetemp=E:/tmp/pytest-phase1-task3`
Expected: FAIL，重复创建或归属错误。

- [ ] **Step 3: 实现系统归属与幂等**

```python
idempotency_key = (
    f"anomaly:{cluster}:{namespace}:{rule_name}:event:{signal_id}"
    if signal_type == "event"
    else f"anomaly:{cluster}:{namespace}:{rule_name}:status:{signal_id}:{status_fingerprint}"
)
scope["trigger_source"] = "anomaly_auto"
scope["idempotency_key"] = idempotency_key
```

创建前查询已有会话 Scope JSON 中的同一幂等键；命中则直接返回原会话简报。新会话所有者固定为 `ensure_proactive_system_user()`，编排执行仍使用系统账户，但原始触发者、规则、Event UID 保存在元数据中。

- [ ] **Step 4: 统一列表、详情、bundle、反馈和资源读取授权**

```python
def _get_visible_session(self, session_id: str, user_id: int) -> Dict[str, Any]:
    session = self._session_store.get_session(session_id)
    if session and session.get("scope", {}).get("trigger_source") == "anomaly_auto":
        user = self._database.fetch_one("SELECT * FROM users WHERE id = ?", (int(user_id),))
        if not can_view_proactive_session(user, session, database=self._database):
            raise LookupError("session not found")
        return session
    return self._session_store.get_session(session_id, user_id=int(user_id))
```

`list_sessions_summary` 合并普通自有会话与可见主动会话；`get_evidence_bundle`、`ingest_analysis_feedback`、[`api/agent.py`](../../api/agent.py) 与 [`api/mcp_proxy.py`](../../api/mcp_proxy.py) 均通过 Hub 的同一判断，禁止 API 自行按 owner 过滤。

- [ ] **Step 5: 修改异常检测器委托**

删除“首个 active admin”查询；`_schedule_proactive_triage` 不传人工 `user_id`，由 Hub 创建/复用系统账户会话。

- [ ] **Step 6: 运行受影响测试**

Run: `python -m pytest -q tests/test_evidence_hub.py tests/test_mcp_diagnosis_hub.py tests/test_agent_evidence_api.py tests/test_anomaly_detection.py --basetemp=E:/tmp/pytest-phase1-task3`
Expected: PASS。

### Task 4: D5 Workload 解析、合并键与 900 秒冷却

**Files:**
- Create: [`services/agent_harness/proactive_signal_service.py`](../../services/agent_harness/proactive_signal_service.py)
- Modify: [`services/anomaly_detector.py`](../../services/anomaly_detector.py)
- Modify: [`services/agent_harness/evidence_hub.py`](../../services/agent_harness/evidence_hub.py)
- Test: [`tests/test_proactive_signal_service.py`](../../tests/test_proactive_signal_service.py)
- Test: [`tests/test_anomaly_detection.py`](../../tests/test_anomaly_detection.py)

**Interfaces:**
- Consumes: 异常记录中的 cluster/namespace/pod、可注入的 Kubernetes 元数据读取器。
- Produces: `resolve_workload(cluster, namespace, pod, metadata_reader) -> dict[str, Any]`、`build_merge_key(...) -> str`、`merge_target(workload, pod, container) -> dict[str, Any]`。

- [ ] **Step 1: 写失败测试**

```python
def test_same_workload_and_rule_merge_across_pods():
    workload = {"workload_kind": "Deployment", "workload_name": "orders"}
    key = build_merge_key("prod", "orders", workload, "OOMKilled")
    merged = merge_target(workload, "orders-1", "app")
    merged = merge_target(workload, "orders-2", "app", previous=merged)
    assert key == "prod/orders/Deployment/orders/OOMKilled"
    assert [item["pod_name"] for item in merged["pods"]] == ["orders-1", "orders-2"]
```

- [ ] **Step 2: 运行测试确认失败**

Run: `python -m pytest -q tests/test_proactive_signal_service.py --basetemp=E:/tmp/pytest-phase1-task4`
Expected: FAIL，服务不存在。

- [ ] **Step 3: 实现 Workload 解析与合并**

```python
def build_merge_key(cluster, namespace, workload, rule_id):
    return "/".join([
        cluster, namespace, workload["workload_kind"], workload["workload_name"], rule_id,
    ])
```

解析 ownerReferences；Deployment 的 Pod 经 ReplicaSet 归并到 Deployment。无法解析时使用 Pod 级回退键并标记 `workload_unresolved=true`。冷却键不再包含 Pod 名。

- [ ] **Step 4: 替换异常检测器冷却键**

```python
workload = resolve_workload(cluster, namespace, pod, self._metadata_reader)
cooldown_key = build_merge_key(cluster, namespace, workload, rule_name)
```

保留 `_auto_triage_cooldown = 900`；用进程内单调时钟记录。合并会话 Scope 使用 `scope_type="workload"`，并保留所有触发 Pod、容器、Event UID 与状态快照。

- [ ] **Step 5: 运行测试确认通过**

Run: `python -m pytest -q tests/test_proactive_signal_service.py tests/test_anomaly_detection.py --basetemp=E:/tmp/pytest-phase1-task4`
Expected: PASS。

### Task 5: D1/D2 双信号源与独立证据

**Files:**
- Create: [`services/agent_harness/proactive_signal_service.py`](../../services/agent_harness/proactive_signal_service.py)
- Modify: [`services/agent_harness/evidence_hub.py`](../../services/agent_harness/evidence_hub.py)
- Modify: [`services/anomaly_detector.py`](../../services/anomaly_detector.py)
- Test: [`tests/test_proactive_signal_service.py`](../../tests/test_proactive_signal_service.py)
- Test: [`tests/test_evidence_hub.py`](../../tests/test_evidence_hub.py)

**Interfaces:**
- Consumes: Kubernetes Event JSON、Pod/container status JSON、Task Center `run_id`。
- Produces: `classify_signal(source_payload) -> dict[str, Any]`、`EvidenceHub.record_governed_k8s_evidence(session_id, run_id, evidence_type, facts)`。

- [ ] **Step 1: 写失败测试**

```python
def test_oom_is_not_inferred_from_event_text():
    event = {"type": "Warning", "reason": "BackOff", "message": "OOMKilled text only"}
    assert classify_signal(event)["evidence_type"] == "kubernetes_event"
    status = {"container_statuses": [{"lastState": {"terminated": {"reason": "OOMKilled"}}}]}
    assert classify_signal(status)["evidence_type"] == "pod_snapshot"
    assert classify_signal(status)["signals"] == ["OOMKilled"]
```

- [ ] **Step 2: 运行测试确认失败**

Run: `python -m pytest -q tests/test_proactive_signal_service.py::test_oom_is_not_inferred_from_event_text --basetemp=E:/tmp/pytest-phase1-task5`
Expected: FAIL，分类函数不存在。

- [ ] **Step 3: 实现双信号分类**

```python
EVENT_REASONS = {"BackOff", "Unhealthy", "FailedScheduling"}
STATUS_REASONS = {"OOMKilled", "CrashLoopBackOff", "Evicted"}
```

Event 只从 `type/reason/involvedObject/uid` 生成 `kubernetes_event` 事实；Pod/container status 从 `state/lastState/restartCount` 生成 `pod_snapshot` 事实。首次重启计数只建立内存基线，增长才触发。

- [ ] **Step 4: 实现受治理 K8s 证据入口**

```python
def record_governed_k8s_evidence(self, session_id, run_id, evidence_type, facts):
    if not run_id:
        raise ValueError("governed run_id is required")
    if evidence_type not in {"kubernetes_event", "pod_snapshot"}:
        raise ValueError("unsupported evidence type")
    evidence_id = "ev-" + hashlib.sha256(
        f"{run_id}|{evidence_type}|{facts['source_uid']}".encode("utf-8")
    ).hexdigest()[:20]
```

旧 `collect_k8s_context_evidence` 不再生成 `k8s-<hex>` 作为治理执行证明；上下文快照可保留，但必须标记 `governed=false`。真实采集通过既有 CapabilityRegistry/SafetyGate/ActionExecutor/Task Center 获取 `run_id` 后调用新入口。

- [ ] **Step 5: 运行测试确认通过**

Run: `python -m pytest -q tests/test_proactive_signal_service.py tests/test_evidence_hub.py tests/test_anomaly_detection.py --basetemp=E:/tmp/pytest-phase1-task5`
Expected: PASS。

### Task 6: 热更新确认旁路收敛

**Files:**
- Modify: [`api/hotfix.py`](../../api/hotfix.py)
- Test: [`tests/test_hotfix_confirmation.py`](../../tests/test_hotfix_confirmation.py)

**Interfaces:**
- Consumes: 既有 SafetyGate、ActionExecutor、Task Center 运行入口。
- Produces: 热更新请求只有携带有效确认上下文时才进入执行；无确认返回 `confirmation_required`。

- [ ] **Step 1: 写失败测试**

```python
def test_hotfix_never_defaults_confirmed_true(client, actor):
    response = client.post("/api/hotfix/apply", json={"package_id": 1})
    assert response.status_code == 409
    assert response.get_json()["reason_code"] == "confirmation_required"
```

- [ ] **Step 2: 运行测试确认失败**

Run: `python -m pytest -q tests/test_hotfix_confirmation.py::test_hotfix_never_defaults_confirmed_true --basetemp=E:/tmp/pytest-phase1-task6`
Expected: FAIL，当前代码直接执行。

- [ ] **Step 3: 移除直接置真并接入治理链**

```python
confirmed = bool(payload.get("confirmed") is True and payload.get("confirmation_token"))
if not confirmed:
    return jsonify({"success": False, "reason_code": "confirmation_required"}), 409
```

确认令牌必须来自既有预览/批准记录并绑定动作、目标、风险、参数摘要和操作者；随后调用统一 SafetyGate 与 Task Center 执行入口，不创建热更新专用旁路。

- [ ] **Step 4: 运行测试确认通过**

Run: `python -m pytest -q tests/test_hotfix_confirmation.py tests/test_cpu_profiler_confirmation.py --basetemp=E:/tmp/pytest-phase1-task6`
Expected: PASS。

### Task 7: 全量语法、回归与交付审计

**Files:**
- Verify: 所有本轮修改的 `.py` 与 `.js` 文件。
- Verify: [`docs/plans/2026-11-28-phase1-spec-and-acceptance.md`](2026-11-28-phase1-spec-and-acceptance.md) 与本计划。

- [ ] **Step 1: Python 语法校验**

Run: `python -m py_compile services/authorization_service.py services/agent_harness/proactive_access.py services/agent_harness/proactive_signal_service.py services/agent_harness/evidence_hub.py services/agent_harness/evidence_collector.py services/agent_harness/session_store.py services/anomaly_detector.py api/task_center.py api/agent.py api/mcp_proxy.py api/hotfix.py`
Expected: exit 0。

- [ ] **Step 2: JavaScript 语法校验**

Run: `node --check static/js/components/agent-chat.js`
Expected: exit 0。

- [ ] **Step 3: 新增与受影响测试**

Run: `TEMP=E:/tmp TMPDIR=E:/tmp python -m pytest -q tests/test_task_center_evidence_adapter.py tests/test_proactive_access.py tests/test_proactive_signal_service.py tests/test_evidence_hub.py tests/test_mcp_diagnosis_hub.py tests/test_agent_evidence_api.py tests/test_anomaly_detection.py tests/test_hotfix_confirmation.py tests/test_diagnosis_frontend.py tests/test_intelligent_diagnosis_workbench.py --basetemp=E:/tmp/pytest-phase1-focused`
Expected: PASS。

- [ ] **Step 4: 受影响模块联合回归**

Run: `TEMP=E:/tmp TMPDIR=E:/tmp python -m pytest -q tests/test_agent_harness_session_store.py tests/test_agent_task_center_api.py tests/test_agent_evidence_api.py tests/test_mcp_diagnosis_hub.py tests/test_alert_api.py tests/test_batch_api.py tests/test_batch_e2e.py --basetemp=E:/tmp/pytest-phase1-joint`
Expected: PASS。

- [ ] **Step 5: 全量回归**

Run: `TEMP=E:/tmp TMPDIR=E:/tmp python -m pytest -q --basetemp=E:/tmp/pytest-phase1-full`
Expected: PASS；任何失败必须记录完整测试 ID 并归因，不得静默忽略。

- [ ] **Step 6: 差异与范围审计**

Run: `git diff --check && git status --short && git diff --stat`
Expected: 无空白错误；仅包含规格、计划与本轮授权实现/测试；无提交、无真实库改动、无密钥文件。

## Self-Review

- D6：Task 2、3 覆盖系统账户、不可登录、REST/MCP 共用授权、幂等与撤销后重判。
- D5：Task 4 覆盖 Workload 解析、跨 Pod 合并、900 秒冷却与解析失败回退。
- D1/D2：Task 5 覆盖 Event/status 分离、OOM 状态判定、重启基线与独立证据。
- P0 前置依赖：Task 1 覆盖普通 Task Center 执行自动入库，先于 K8s 受治理证据。
- 热更新：Task 6 删除直接确认旁路并复用治理链。
- 明确不做：P0 二完整目录、P0 四完整批量预览、D7/D8/D9/D3/D4/D10/D12/D14/D13 留待后续切片，本计划不伪造完成。
