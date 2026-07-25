Exit code: 0
Wall time: 3.3 seconds
Output:
# Agent Harness Phase 0 契约实施计划

> **给智能体执行者：** 本计划用于落地 Agent Harness Phase 0。建议按 `superpowers:executing-plans` 或 `superpowers:subagent-driven-development` 的方式逐项执行，并使用 checkbox（`- [ ]`）跟踪进度。

## 目标

构建“本体论优先的 AI 诊断助手”Phase 0 基础能力：

- 类型化诊断契约：统一问题、症状、意图、假设、证据、计划、报告、事件等对象表达。
- 确定性问题分析：在调用 LLM、Arthas、MCP、CLI 之前，先做服务名、症状和诊断意图抽取。
- 内存态 Agent 会话：Phase 0 只保存运行期会话和事件，不引入数据库 schema 变更。
- SSE 事件契约：为前端和后续 Agent 编排提供稳定的事件 envelope。
- 兼容现有入口：保留并增强 `/api/agent/send_message`，不破坏现有 AI 助手聊天和工具事件。

## 架构边界

新增一个小而聚焦的 `services/agent_harness/` 包，负责诊断本体契约和 LLM 调用前的确定性分析。继续使用现有 `api/agent.py` 蓝图作为 API 入口，避免改变注册方式。Phase 0 的会话只存在内存中，明确不修改数据库 schema。

技术栈保持当前项目风格：

- Python 3.10+
- Flask
- 现有 `flask_login`
- 现有 `models.db`
- 标准库：`dataclasses`、`enum`、`json`、`threading`、`uuid`、`datetime`
- 当前 `tests/` 已使用的 pytest / unittest 风格

## 全局约束

- Phase 0 不新增、不修改数据库表。
- 不新增迁移 SQL，不写 `CREATE TABLE`、`ALTER TABLE`、`DROP TABLE`，不改 schema 初始化逻辑。
- 如果实现过程中发现必须修改 SQL，立即停止编码，先单独整理 SQL 审核说明交给用户确认。
- 保持 `/api/agent/send_message` 对 `static/js/components/agent-chat.js` 的向后兼容。
- Phase 0 不执行真实 Arthas / MCP / CLI 动作；只输出 analysis、计划形态契约和兼容事件。
- 长期服务上下文以 `service_name + cluster_name + namespace` 为主键；`connection_id` 只作为当前会话的可选线索。
- 服务记忆优先使用 `data/memory/` 下的本地文件路径；Phase 0 不创建 `service_memory_items` 表。
- 本计划中的提交步骤只作为检查点说明；实际 `git add` / `git commit` 需要用户明确确认后再执行。

---

## SQL 审核门禁

Phase 0 理论上不需要 SQL。任何后续任务一旦涉及 SQL，必须暂停并让用户审核：

````markdown
## SQL 审核申请

原因：
- Phase 0 必须保持文件优先和内存态。
- 如果后续实现步骤无法在无持久化查询 / 索引能力下满足需求，需要在编码前说明具体原因。

拟执行 SQL：

```sql
-- 在单独 SQL 审核步骤中填写完整 SQL diff。
-- 在用户批准前，本 Phase 0 计划不需要任何 SQL。
```

兼容性：
- Existing reads 必须列出文件路径和查询名称。
- Existing writes 必须列出文件路径和写入路径。
- Backfill 必须说明不需要、自动执行或人工执行。
- Rollback 必须包含精确 SQL，或说明回滚仅涉及文件。
- Tests 必须列出能证明新旧数据都可工作的精确测试命令。
````

用户明确批准前，不允许继续执行 SQL 相关实现。

---

## 文件结构

| 文件 | 职责 |
|---|---|
| `services/agent_harness/__init__.py` | 导出 Phase 0 Harness 基础对象。 |
| `services/agent_harness/contracts.py` | 定义诊断本体对象、SSE 事件、Evidence、Plan、Report 等 dataclass 契约。 |
| `services/agent_harness/problem_analyzer.py` | 在 LLM / 工具调用前做确定性的服务、症状、意图抽取。 |
| `services/agent_harness/session_store.py` | 管理内存态会话生命周期和事件缓冲，不写数据库。 |
| `api/agent.py` | 在现有蓝图上新增 Phase 0 路由，并保持 `/api/agent/send_message` 兼容。 |
| `tests/test_agent_harness_contracts.py` | 测试 dataclass 序列化和事件契约。 |
| `tests/test_agent_harness_problem_analyzer.py` | 测试服务、症状、意图抽取。 |
| `tests/test_agent_harness_session_store.py` | 测试内存态会话创建和事件缓存。 |
| `tests/test_agent_harness_api_contract.py` | 测试新增 API 契约和 no-SQL 防线。 |

---

## 任务 1：诊断本体契约

**文件：**

- 创建：`services/agent_harness/__init__.py`
- 创建：`services/agent_harness/contracts.py`
- 测试：`tests/test_agent_harness_contracts.py`

**接口：**

- 产出：`ServiceKey`、`ProblemStatement`、`Symptom`、`DiagnosisIntent`、`Hypothesis`、`DiagnosisPlan`、`DiagnosisStep`、`Evidence`、`DiagnosisReport`、`MemoryCandidate`、`AgentEvent`、`event_to_sse_payload(event: AgentEvent) -> str`
- 依赖：仅标准库

- [x] **Step 1：编写失败测试**

创建 `tests/test_agent_harness_contracts.py`：

```python
import json

from services.agent_harness.contracts import (
    AgentEvent,
    DiagnosisIntent,
    DiagnosisPlan,
    DiagnosisStep,
    Hypothesis,
    ProblemStatement,
    ServiceKey,
    Symptom,
    event_to_sse_payload,
)


def test_service_key_has_stable_id():
    key = ServiceKey(service_name="order-service", cluster_name="prod", namespace="order")
    assert key.stable_id == "prod/order/order-service"


def test_problem_statement_serializes_ontology_fields():
    problem = ProblemStatement(
        raw_text="order-service CPU 又高了",
        service_key=ServiceKey("order-service", "prod", "order"),
        connection_id="prod/order/order-service-abc",
    )
    data = problem.to_dict()
    assert data["raw_text"] == "order-service CPU 又高了"
    assert data["service_key"]["service_name"] == "order-service"
    assert data["connection_id"] == "prod/order/order-service-abc"


def test_plan_step_requires_risk_and_capability():
    plan = DiagnosisPlan(
        plan_id="plan-1",
        steps=[
            DiagnosisStep(
                step_id="s1",
                hypothesis_id="h1",
                capability_type="skill",
                capability_name="cpu-high-thread-stack-trace",
                risk_level="low",
                requires_confirmation=False,
            )
        ],
    )
    data = plan.to_dict()
    assert data["steps"][0]["capability_type"] == "skill"
    assert data["steps"][0]["risk_level"] == "low"


def test_agent_event_sse_payload_is_data_line():
    event = AgentEvent(
        event_type="analysis",
        payload={
            "problem": ProblemStatement(
                "CPU 高",
                ServiceKey("order-service", "prod", "order"),
            ).to_dict(),
            "symptom": Symptom(type="cpu_high", confidence=80).to_dict(),
            "intent": DiagnosisIntent(type="root_cause_analysis").to_dict(),
            "hypotheses": [
                Hypothesis(
                    hypothesis_id="h1",
                    title="热点线程",
                    confidence=70,
                    required_evidence=["jvm.dashboard", "thread.top"],
                ).to_dict()
            ],
        },
    )
    payload = event_to_sse_payload(event)
    assert payload.startswith("data: ")
    parsed = json.loads(payload[len("data: "):].strip())
    assert parsed["type"] == "analysis"
    assert parsed["payload"]["symptom"]["type"] == "cpu_high"
```

- [x] **Step 2：运行测试，确认失败**

```bash
pytest tests/test_agent_harness_contracts.py -q
```

预期：失败，错误包含 `ModuleNotFoundError: No module named 'services.agent_harness'`。

- [x] **Step 3：编写最小实现**

创建 `services/agent_harness/__init__.py`：

```python
"""Ontology-first Agent Harness primitives."""

from .contracts import (
    AgentEvent,
    DiagnosisIntent,
    DiagnosisPlan,
    DiagnosisReport,
    DiagnosisStep,
    Evidence,
    Hypothesis,
    MemoryCandidate,
    ProblemStatement,
    ServiceKey,
    Symptom,
    event_to_sse_payload,
)

__all__ = [
    "AgentEvent",
    "DiagnosisIntent",
    "DiagnosisPlan",
    "DiagnosisReport",
    "DiagnosisStep",
    "Evidence",
    "Hypothesis",
    "MemoryCandidate",
    "ProblemStatement",
    "ServiceKey",
    "Symptom",
    "event_to_sse_payload",
]
```

创建 `services/agent_harness/contracts.py`：

```python
import json
from dataclasses import asdict, dataclass, field
from datetime import datetime
from typing import Any, Dict, List


@dataclass(frozen=True)
class ServiceKey:
    service_name: str
    cluster_name: str = ""
    namespace: str = ""

    @property
    def stable_id(self) -> str:
        return f"{self.cluster_name}/{self.namespace}/{self.service_name}".strip("/")

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class ProblemStatement:
    raw_text: str
    service_key: ServiceKey
    connection_id: str = ""
    preferred_pod_name: str = ""
    created_at: str = field(default_factory=lambda: datetime.now().isoformat())

    def to_dict(self) -> Dict[str, Any]:
        data = asdict(self)
        data["service_key"] = self.service_key.to_dict()
        return data


@dataclass
class Symptom:
    type: str
    confidence: int
    signals: List[str] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class DiagnosisIntent:
    type: str
    confidence: int = 80

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class Hypothesis:
    hypothesis_id: str
    title: str
    confidence: int
    required_evidence: List[str] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class DiagnosisStep:
    step_id: str
    hypothesis_id: str
    capability_type: str
    capability_name: str
    risk_level: str
    requires_confirmation: bool
    params: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class DiagnosisPlan:
    plan_id: str
    steps: List[DiagnosisStep]

    def to_dict(self) -> Dict[str, Any]:
        return {
            "plan_id": self.plan_id,
            "steps": [step.to_dict() for step in self.steps],
        }


@dataclass
class Evidence:
    source: str
    content: str
    run_id: str = ""
    step_id: str = ""
    hypothesis_id: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class DiagnosisReport:
    summary: str
    root_cause: str = ""
    confidence: int = 0
    evidence: List[Evidence] = field(default_factory=list)
    recommendations: List[str] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        data = asdict(self)
        data["evidence"] = [item.to_dict() for item in self.evidence]
        return data


@dataclass
class MemoryCandidate:
    memory_type: str
    title: str
    content: str
    confidence: int
    evidence_run_ids: List[str] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class AgentEvent:
    event_type: str
    payload: Dict[str, Any]
    session_id: str = ""
    created_at: str = field(default_factory=lambda: datetime.now().isoformat())

    def to_dict(self) -> Dict[str, Any]:
        return {
            "type": self.event_type,
            "session_id": self.session_id,
            "created_at": self.created_at,
            "payload": self.payload,
        }


def event_to_sse_payload(event: AgentEvent) -> str:
    return "data: " + json.dumps(event.to_dict(), ensure_ascii=False) + "\n\n"
```

- [x] **Step 4：运行测试，确认通过**

```bash
pytest tests/test_agent_harness_contracts.py -q
```

- [x] **Step 5：检查点**

检查变更范围：

```bash
git status --short
git diff -- services/agent_harness/__init__.py services/agent_harness/contracts.py tests/test_agent_harness_contracts.py
```

如需提交，等待用户明确确认后再执行。

---

## 任务 2：确定性问题分析器

**文件：**

- 创建：`services/agent_harness/problem_analyzer.py`
- 测试：`tests/test_agent_harness_problem_analyzer.py`

**接口：**

- 依赖：`ServiceKey`、`ProblemStatement`、`Symptom`、`DiagnosisIntent`、`Hypothesis`
- 产出：`ProblemAnalyzer.analyze(message: str, context: dict) -> dict`

- [x] **Step 1：编写失败测试**

创建 `tests/test_agent_harness_problem_analyzer.py`：

```python
from services.agent_harness.problem_analyzer import ProblemAnalyzer


def test_analyze_cpu_high_problem_with_explicit_service():
    result = ProblemAnalyzer().analyze(
        "order-service CPU 又高了，帮我定位",
        {"cluster_name": "prod", "namespace": "order"},
    )
    assert result["problem"]["service_key"]["service_name"] == "order-service"
    assert result["symptom"]["type"] == "cpu_high"
    assert result["intent"]["type"] == "root_cause_analysis"
    assert result["hypotheses"][0]["required_evidence"] == ["jvm.dashboard", "thread.top"]


def test_analyze_uses_context_service_when_message_has_no_service():
    result = ProblemAnalyzer().analyze(
        "接口响应慢，帮我看看",
        {"service_name": "payment-service", "cluster_name": "prod", "namespace": "pay"},
    )
    assert result["problem"]["service_key"]["service_name"] == "payment-service"
    assert result["symptom"]["type"] == "slow_request"


def test_analyze_unknown_symptom_stays_low_risk_snapshot_first():
    result = ProblemAnalyzer().analyze(
        "线上行为不太对",
        {"service_name": "user-service", "cluster_name": "prod", "namespace": "user"},
    )
    assert result["symptom"]["type"] == "unknown"
    assert result["hypotheses"][0]["title"] == "未知症状，需要先采集低风险快照"
```

- [x] **Step 2：运行测试，确认失败**

```bash
pytest tests/test_agent_harness_problem_analyzer.py -q
```

预期：失败，原因是缺少 `ProblemAnalyzer`。

- [x] **Step 3：编写最小实现**

创建 `services/agent_harness/problem_analyzer.py`：

```python
import re
from typing import Any, Dict

from .contracts import DiagnosisIntent, Hypothesis, ProblemStatement, ServiceKey, Symptom


class ProblemAnalyzer:
    SERVICE_PATTERN = re.compile(r"([a-zA-Z][a-zA-Z0-9_-]*-service)")

    def analyze(self, message: str, context: Dict[str, Any] = None) -> Dict[str, Any]:
        context = context or {}
        service_name = self._extract_service_name(message, context)
        service_key = ServiceKey(
            service_name=service_name,
            cluster_name=context.get("cluster_name", ""),
            namespace=context.get("namespace", ""),
        )
        symptom = self._classify_symptom(message)
        intent = DiagnosisIntent(type="root_cause_analysis")
        hypothesis = self._default_hypothesis(symptom)
        problem = ProblemStatement(
            raw_text=message,
            service_key=service_key,
            connection_id=context.get("connection_id", ""),
            preferred_pod_name=context.get("preferred_pod_name", ""),
        )
        return {
            "problem": problem.to_dict(),
            "symptom": symptom.to_dict(),
            "intent": intent.to_dict(),
            "hypotheses": [hypothesis.to_dict()],
            "missing_context": [] if service_name else ["service_name"],
        }

    def _extract_service_name(self, message: str, context: Dict[str, Any]) -> str:
        match = self.SERVICE_PATTERN.search(message or "")
        if match:
            return match.group(1)
        return context.get("service_name", "")

    def _classify_symptom(self, message: str) -> Symptom:
        text = (message or "").lower()
        if "cpu" in text or "飙高" in text or "高了" in text:
            return Symptom(type="cpu_high", confidence=85, signals=["cpu"])
        if "慢" in text or "响应" in text or "耗时" in text:
            return Symptom(type="slow_request", confidence=80, signals=["latency"])
        if "内存" in text or "oom" in text:
            return Symptom(type="memory", confidence=75, signals=["memory"])
        if "gc" in text:
            return Symptom(type="gc", confidence=75, signals=["gc"])
        if "死锁" in text or "线程" in text:
            return Symptom(type="thread", confidence=70, signals=["thread"])
        return Symptom(type="unknown", confidence=30, signals=[])

    def _default_hypothesis(self, symptom: Symptom) -> Hypothesis:
        if symptom.type == "cpu_high":
            return Hypothesis("h1", "热点线程消耗 CPU", 70, ["jvm.dashboard", "thread.top"])
        if symptom.type == "slow_request":
            return Hypothesis("h1", "慢请求可能集中在业务方法或下游依赖", 65, ["trace", "watch"])
        if symptom.type == "memory":
            return Hypothesis("h1", "对象增长或泄漏导致内存压力", 60, ["jvm.memory", "heap.summary"])
        if symptom.type == "gc":
            return Hypothesis("h1", "GC 频率或停顿异常", 60, ["jvm.gc", "dashboard"])
        if symptom.type == "thread":
            return Hypothesis("h1", "线程阻塞或死锁", 60, ["thread", "thread.deadlock"])
        return Hypothesis("h1", "未知症状，需要先采集低风险快照", 30, ["jvm.dashboard", "pod.metrics"])
```

- [x] **Step 4：运行测试，确认通过**

```bash
pytest tests/test_agent_harness_problem_analyzer.py -q
```

- [x] **Step 5：检查点**

```bash
git status --short
git diff -- services/agent_harness/problem_analyzer.py tests/test_agent_harness_problem_analyzer.py
```

如需提交，等待用户明确确认后再执行。

---

## 任务 3：内存态 Agent 会话存储

**文件：**

- 创建：`services/agent_harness/session_store.py`
- 测试：`tests/test_agent_harness_session_store.py`

**接口：**

- 依赖：`AgentEvent`、`ServiceKey`
- 产出：
  - `AgentSessionStore.create_session(user_id: int, service_key: ServiceKey, problem: str, context: dict) -> dict`
  - `AgentSessionStore.append_event(session_id: str, event: AgentEvent) -> None`
  - `AgentSessionStore.list_events(session_id: str) -> list`

- [x] **Step 1：编写失败测试**

创建 `tests/test_agent_harness_session_store.py`：

```python
from services.agent_harness.contracts import AgentEvent, ServiceKey
from services.agent_harness.session_store import AgentSessionStore


def test_create_session_is_in_memory_and_service_keyed():
    store = AgentSessionStore()
    session = store.create_session(
        user_id=7,
        service_key=ServiceKey("order-service", "prod", "order"),
        problem="CPU 高",
        context={"connection_id": "prod/order/pod-a"},
    )
    assert session["service_key"]["service_name"] == "order-service"
    assert session["context"]["connection_id"] == "prod/order/pod-a"
    assert session["status"] == "created"


def test_append_and_list_events():
    store = AgentSessionStore()
    session = store.create_session(7, ServiceKey("order-service", "prod", "order"), "CPU 高", {})
    store.append_event(session["session_id"], AgentEvent("analysis", {"ok": True}))
    events = store.list_events(session["session_id"])
    assert len(events) == 1
    assert events[0]["type"] == "analysis"
```

- [x] **Step 2：运行测试，确认失败**

```bash
pytest tests/test_agent_harness_session_store.py -q
```

预期：失败，原因是缺少 `session_store`。

- [x] **Step 3：编写最小实现**

创建 `services/agent_harness/session_store.py`：

```python
import threading
import uuid
from datetime import datetime
from typing import Any, Dict, List

from .contracts import AgentEvent, ServiceKey


class AgentSessionStore:
    def __init__(self):
        self._sessions: Dict[str, Dict[str, Any]] = {}
        self._events: Dict[str, List[Dict[str, Any]]] = {}
        self._lock = threading.Lock()

    def create_session(
        self,
        user_id: int,
        service_key: ServiceKey,
        problem: str,
        context: Dict[str, Any],
    ) -> Dict[str, Any]:
        session_id = uuid.uuid4().hex
        session = {
            "session_id": session_id,
            "user_id": user_id,
            "service_key": service_key.to_dict(),
            "problem": problem,
            "context": dict(context or {}),
            "status": "created",
            "created_at": datetime.now().isoformat(),
        }
        with self._lock:
            self._sessions[session_id] = session
            self._events[session_id] = []
        return dict(session)

    def get_session(self, session_id: str) -> Dict[str, Any]:
        with self._lock:
            return dict(self._sessions.get(session_id, {}))

    def append_event(self, session_id: str, event: AgentEvent) -> None:
        with self._lock:
            if session_id not in self._events:
                self._events[session_id] = []
            event.session_id = session_id
            self._events[session_id].append(event.to_dict())

    def list_events(self, session_id: str) -> List[Dict[str, Any]]:
        with self._lock:
            return list(self._events.get(session_id, []))


_default_store = AgentSessionStore()


def get_agent_session_store() -> AgentSessionStore:
    return _default_store
```

- [x] **Step 4：运行测试，确认通过**

```bash
pytest tests/test_agent_harness_session_store.py -q
```

- [x] **Step 5：检查点**

```bash
git status --short
git diff -- services/agent_harness/session_store.py tests/test_agent_harness_session_store.py
```

如需提交，等待用户明确确认后再执行。

---

## 任务 4：Phase 0 Agent API 契约

**文件：**

- 修改：`api/agent.py`
- 测试：`tests/test_agent_harness_api_contract.py`

**接口：**

- 依赖：`ProblemAnalyzer`、`AgentSessionStore`、`ServiceKey`、`AgentEvent`、`event_to_sse_payload`
- 产出：
  - `POST /api/agent/sessions`
  - `POST /api/agent/sessions/<session_id>/analyze`
  - `GET /api/agent/sessions/<session_id>/events`

- [x] **Step 1：编写失败的静态契约测试**

创建 `tests/test_agent_harness_api_contract.py`：

```python
from pathlib import Path


SOURCE = Path("api/agent.py").read_text(encoding="utf-8")


def test_phase0_agent_session_routes_exist():
    assert "'/api/agent/sessions'" in SOURCE
    assert "'/api/agent/sessions/<session_id>/analyze'" in SOURCE
    assert "'/api/agent/sessions/<session_id>/events'" in SOURCE


def test_phase0_routes_use_problem_analyzer_and_session_store():
    assert "ProblemAnalyzer" in SOURCE
    assert "get_agent_session_store" in SOURCE
    assert "AgentEvent" in SOURCE


def test_phase0_agent_api_has_no_sql_schema_changes():
    forbidden = ["CREATE TABLE", "ALTER TABLE", "DROP TABLE", "service_memory_items"]
    upper_source = SOURCE.upper()
    for token in forbidden[:3]:
        assert token not in upper_source
    assert "service_memory_items" not in SOURCE
```

- [x] **Step 2：运行测试，确认失败**

```bash
pytest tests/test_agent_harness_api_contract.py -q
```

预期：失败，因为 Phase 0 路由尚不存在。

- [x] **Step 3：在现有蓝图中增加路由**

修改 `api/agent.py` import：

```python
from services.agent_harness.contracts import AgentEvent, ServiceKey, event_to_sse_payload
from services.agent_harness.problem_analyzer import ProblemAnalyzer
from services.agent_harness.session_store import get_agent_session_store
```

在 `_get_or_create_session` 后追加路由：

```python
@agent_bp.route('/api/agent/sessions', methods=['POST'])
@login_required
def create_agent_session():
    d = request.json or {}
    problem = (d.get('problem') or d.get('message') or '').strip()
    service_name = (d.get('service_name') or '').strip()
    cluster_name = (d.get('cluster_name') or '').strip()
    namespace = (d.get('namespace') or '').strip()
    if not problem:
        return jsonify({"success": False, "error": "问题描述不能为空"}), 400
    context = {
        "service_name": service_name,
        "cluster_name": cluster_name,
        "namespace": namespace,
        "connection_id": d.get("connection_id", ""),
        "preferred_pod_name": d.get("preferred_pod_name", ""),
    }
    analysis = ProblemAnalyzer().analyze(problem, context)
    service_data = analysis["problem"]["service_key"]
    service_key = ServiceKey(
        service_name=service_data.get("service_name", ""),
        cluster_name=service_data.get("cluster_name", ""),
        namespace=service_data.get("namespace", ""),
    )
    store = get_agent_session_store()
    session = store.create_session(current_user.id, service_key, problem, context)
    store.append_event(session["session_id"], AgentEvent("analysis", analysis))
    return jsonify({"success": True, "session": session, "analysis": analysis})


@agent_bp.route('/api/agent/sessions/<session_id>/analyze', methods=['POST'])
@login_required
def analyze_agent_session(session_id: str):
    d = request.json or {}
    store = get_agent_session_store()
    session = store.get_session(session_id)
    if not session or session.get("user_id") != current_user.id:
        return jsonify({"success": False, "error": "会话不存在"}), 404
    problem = (d.get("problem") or session.get("problem") or "").strip()
    context = dict(session.get("context") or {})
    analysis = ProblemAnalyzer().analyze(problem, context)
    store.append_event(session_id, AgentEvent("analysis", analysis))
    return jsonify({"success": True, "analysis": analysis})


@agent_bp.route('/api/agent/sessions/<session_id>/events', methods=['GET'])
@login_required
def stream_agent_session_events(session_id: str):
    store = get_agent_session_store()
    session = store.get_session(session_id)
    if not session or session.get("user_id") != current_user.id:
        return jsonify({"success": False, "error": "会话不存在"}), 404

    def generate():
        for event in store.list_events(session_id):
            yield event_to_sse_payload(
                AgentEvent(
                    event.get("type", "message"),
                    event.get("payload", {}),
                    session_id=session_id,
                )
            )

    return Response(stream_with_context(generate()), content_type='text/event-stream')
```

- [x] **Step 4：运行测试，确认通过**

```bash
pytest tests/test_agent_harness_api_contract.py -q
```

- [x] **Step 5：运行相关定向测试**

```bash
pytest tests/test_ai_assist.py tests/test_diagnosis_frontend.py::TestAgentChatJs -q
```

预期：通过。如出现无关既有失败，不修无关代码，只记录失败原因。

- [x] **Step 6：检查点**

```bash
git status --short
git diff -- api/agent.py tests/test_agent_harness_api_contract.py
```

如需提交，等待用户明确确认后再执行。

---

## 任务 5：兼容现有聊天入口的 analysis 事件

**文件：**

- 修改：`api/agent.py`
- 测试：`tests/test_agent_harness_api_contract.py`

**接口：**

- 依赖：`ProblemAnalyzer`、现有 `/api/agent/send_message`
- 产出：在现有 LLM 流开始前，如果存在 `message`，先发出 `analysis` SSE 事件。

- [x] **Step 1：扩展静态测试**

追加到 `tests/test_agent_harness_api_contract.py`：

```python
def test_send_message_emits_analysis_before_llm_stream():
    assert "analysis = ProblemAnalyzer().analyze" in SOURCE
    assert "'type': 'analysis'" in SOURCE or '"type": "analysis"' in SOURCE
```

- [x] **Step 2：运行测试，确认失败**

```bash
pytest tests/test_agent_harness_api_contract.py::test_send_message_emits_analysis_before_llm_stream -q
```

预期：失败，直到 `/api/agent/send_message` 输出 `analysis` 事件。

- [x] **Step 3：为现有流包装器增加 analysis 事件**

在 `send_message()` 中，在 `_wrap_stream_response` 前构建 `analysis`：

```python
analysis = ProblemAnalyzer().analyze(message, {
    "connection_id": connection_id,
    "service_name": d.get("service_name", ""),
    "cluster_name": d.get("cluster_name", ""),
    "namespace": d.get("namespace", ""),
    "preferred_pod_name": d.get("preferred_pod_name", ""),
})
```

修改 wrapper 调用：

```python
return _wrap_stream_response(resp, session, session_id, anomaly_events, analysis)
```

修改 wrapper 签名：

```python
def _wrap_stream_response(resp, session: dict, session_id: str, anomaly_events: list = None, analysis: dict = None):
```

在 `wrapped_generate()` 开始处加入：

```python
if analysis:
    evt_data = json.dumps({
        'type': 'analysis',
        'payload': analysis,
    }, ensure_ascii=False)
    yield f"data: {evt_data}\n\n"
```

- [x] **Step 4：运行测试**

```bash
pytest tests/test_agent_harness_api_contract.py tests/test_diagnosis_frontend.py::TestAgentChatJs -q
```

预期：通过。

- [x] **Step 5：检查点**

```bash
git status --short
git diff -- api/agent.py tests/test_agent_harness_api_contract.py
```

如需提交，等待用户明确确认后再执行。

---

## 自检清单

- 规格覆盖：Phase 0 覆盖本体契约、问题分析、会话 envelope、SSE 事件和当前聊天入口兼容。
- SQL 覆盖：不需要 SQL；任何 SQL 需求都必须触发 SQL 审核门禁。
- 类型一致性：`ServiceKey`、`ProblemStatement`、`Symptom`、`DiagnosisIntent`、`Hypothesis`、`DiagnosisPlan`、`DiagnosisStep`、`Evidence`、`AgentEvent` 都先定义再使用。
- UI 兼容：现有 `tool_start` / `tool_result` 事件不变；新增 `analysis` 事件是增量兼容。
- 风险边界：Phase 0 不新增真实 Arthas / MCP / CLI 执行能力。
- 服务定位：服务上下文优先使用 `service_name + cluster_name + namespace`，Pod / connection 只作为运行时线索。
- 记忆边界：Phase 0 使用 `data/memory/` 文件路径作为后续扩展方向，不创建记忆表。

---

## 推荐下一步任务

从 **任务 1：诊断本体契约** 开始。它不影响数据库，会先建立共享类型词汇，并为后续 Agent Harness、服务记忆、Skill 调度和 MCP 能力边界奠定基础。

