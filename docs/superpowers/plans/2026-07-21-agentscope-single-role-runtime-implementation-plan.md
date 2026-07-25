# AgentScope 2.x Single-Role Runtime Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 在可信服务端配置启用时，通过真实 AgentScope 2.0.4.post1 `Agent.reply()`、Model Gateway-backed `ChatModelBase` 和空 Toolkit 完成单角色分析，同时保持 builtin 默认路径与唯一安全执行链不变。

**Architecture:** 采用同进程、可选安装、分析-only 运行时。服务端 `AgentRuntimeSettings` 选择 builtin/agentscope；`AgentCoordinator` 只将已发布的 `DiagnosisRoleDefinition` 和权威 `AgentDelegationTask.id` 交给 `DiagnosisRoleRuntimeAdapter`。AgentScope 路径通过无状态 `ModelGatewayCompletionPort` 调用现有 Model Gateway，真实创建每任务独立的 `Agent + Toolkit + AgentState + ModelConfig + ContextConfig + ReActConfig`，最终输出继续由 `DiagnosisRoleRuntime` 严格归一化为 `DiagnosisRoleResult`。API 请求不能选择运行时，AgentScope 失败时 fail closed 且不回退 builtin。

**Tech Stack:** Python 3.11+、AgentScope 2.0.4.post1、Flask、现有 Model Gateway、pytest、SQLite 既有任务持久化。

## Global Constraints

- AgentScope 必须精确为 `agentscope==2.0.4.post1`，不得回退 1.x API。
- 部署方向固定为同进程、可选安装、分析-only；默认 runtime 为 `builtin`。
- 运行时只能由服务端 `AGENT_ROLE_RUNTIME=builtin|agentscope` 决定，请求、Session metadata、诊断角色 YAML 不得覆盖。
- 显式选择 `agentscope` 后依赖、模型配置、超时、模型或输出失败必须 fail closed，不得静默回退 builtin。
- 每个已发布 `DiagnosisRoleDefinition` 对应的 AgentDelegationTask 必须创建独立 Agent、AgentState 和 ChatModel adapter，不跨用户、Session 或诊断角色共享状态。
- P0 Toolkit 必须为空：`tools=[]`、`skills_or_loaders=[]`、`mcps=[]`、`tool_groups=[]`。
- AgentScope 和 Toolkit 不得获得 live MCP、Skill handler、shell/kubectl/Arthas executor、ActionExecutor、Task Center runner、数据库、Provider credential/API secret 或 Evidence writer。
- Model Gateway 仍是唯一模型配置、密钥解密、Provider、重试、结构化输出与 usage 权威。
- 模型调用继续经过现有 `UsageTracker`，不得由 AgentScope 创建第二套 usage 记录。
- 所有真实动作仍唯一经过 `CapabilityRegistry -> SafetyGate -> ActionExecutor -> Task Center -> task_logs.id（对外 run_id） -> Evidence`。
- 不修改数据库 Schema，不实现多诊断角色 Team API、独立 Worker、LocalWorkspace、长期 Memory 或完整 Skill 导入。
- 保持基础环境 import-safe；只有可信服务端选择 AgentScope 时才延迟导入可选依赖。
- 本计划不提交、不推送、不暂存、不 reset/clean，不覆盖现有未提交工作区。

---

## File Structure

### New files

- `services/agent_harness/agent_runtime_settings.py`：解析可信服务端 runtime、timeout 和固定模型配置 ID。
- `services/agent_harness/agent_coordinator_factory.py`：按可信 settings 创建 Coordinator，不接收请求 runtime。
- `backend/agent/model_gateway_completion_port.py`：无状态、能力受限的 Model Gateway 调用端口。
- `backend/agent/agentscope_chat_model.py`：AgentScope `ChatModelBase` 到 Model Gateway 的纯文本结构化适配。
- `backend/agent/agentscope_agent_factory.py`：延迟导入并装配真实 AgentScope Agent。
- `tests/test_agent_runtime_settings.py`：服务端配置与可信 Coordinator 工厂测试。
- `tests/test_agentscope_chat_model.py`：Model Gateway port、消息转换和拒绝边界测试。
- `tests/test_agentscope_single_role_runtime.py`：真实 AgentScope `Agent.reply()` 集成测试。

### Modified files

- `backend/agent/agentscope_runtime_adapter.py`：默认使用真实 Agent factory，保留显式 legacy driver 兼容入口。
- `services/agent_harness/agent_coordinator.py`：AgentScope 模式接受 factory/settings，不接收 raw Model Gateway。
- `api/agent.py`：改用可信 `build_agent_coordinator()`，忽略请求 runtime 字段。
- `tests/test_diagnosis_role_runtime_adapter.py`：真实 factory、timeout、输出和兼容 driver 回归。
- `tests/test_agent_coordinator.py`：更新旧 gateway-free 壳约束，验证受限 factory 与不回退语义。
- `tests/test_agent_plan_api.py`：API 不能注入 runtime/factory/model adapter，可信环境可启用 AgentScope。
- `tests/test_docs_architecture_contract.py`：记录真实 P0 单角色链已完成但 Skill/Workspace/P1 未完成。
- `docs/plans/11-intelligent-diagnosis-platform-roadmap.md`：只勾选真实完成的单角色、Toolkit 和 P0 协调项。
- `docs/specs/15-intelligent-diagnosis-agent-platform.md`：把真实运行链从路线描述更新为已实现边界。
- `docs/references/agentscope-2.0.4.post1-runtime-contract.md`：增加运行配置和 smoke test 说明。
- `docs/superpowers/specs/2026-07-21-agentscope-single-role-runtime-design.md`：实现完成后勾选验收项。

---

### Task 1: Trusted Runtime Settings and Coordinator Construction Boundary

**Files:**
- Create: `services/agent_harness/agent_runtime_settings.py`
- Create: `services/agent_harness/agent_coordinator_factory.py`
- Modify: `services/agent_harness/agent_coordinator.py`
- Create: `tests/test_agent_runtime_settings.py`

**Interfaces:**
- Produces: `AgentRuntimeSettings.from_env(environ=None) -> AgentRuntimeSettings`
- Produces: `build_agent_coordinator(*, role_registry=None, session_store=None, database=None, settings=None, agentscope_agent_factory=None) -> AgentCoordinator`
- Consumes later: Task 4 API integration uses only `build_agent_coordinator()`.

- [x] **Step 1: Write failing settings tests**

Create `tests/test_agent_runtime_settings.py` with these exact cases:

```python
import pytest

from services.agent_harness.agent_runtime_settings import AgentRuntimeSettings


def test_runtime_settings_default_to_builtin():
    settings = AgentRuntimeSettings.from_env({})
    assert settings.runtime_name == "builtin"
    assert settings.timeout_seconds == 90
    assert settings.model_config_id is None


def test_runtime_settings_accept_trusted_agentscope_values():
    settings = AgentRuntimeSettings.from_env({
        "AGENT_ROLE_RUNTIME": "agentscope",
        "AGENTSCOPE_ANALYSIS_TIMEOUT_SECONDS": "120",
        "AGENTSCOPE_MODEL_CONFIG_ID": "7",
    })
    assert settings.runtime_name == "agentscope"
    assert settings.timeout_seconds == 120
    assert settings.model_config_id == 7


@pytest.mark.parametrize("value", ["10", "300"])
def test_runtime_settings_accept_timeout_boundaries(value):
    settings = AgentRuntimeSettings.from_env({
        "AGENT_ROLE_RUNTIME": "agentscope",
        "AGENTSCOPE_ANALYSIS_TIMEOUT_SECONDS": value,
    })
    assert settings.timeout_seconds == int(value)


@pytest.mark.parametrize("value", ["", "experimental", "reactagent", "worker"])
def test_runtime_settings_reject_unknown_runtime(value):
    with pytest.raises(ValueError, match="runtime"):
        AgentRuntimeSettings.from_env({"AGENT_ROLE_RUNTIME": value})


@pytest.mark.parametrize("value", ["9", "301", "not-a-number"])
def test_runtime_settings_reject_invalid_timeout(value):
    with pytest.raises(ValueError, match="timeout"):
        AgentRuntimeSettings.from_env({
            "AGENT_ROLE_RUNTIME": "agentscope",
            "AGENTSCOPE_ANALYSIS_TIMEOUT_SECONDS": value,
        })


@pytest.mark.parametrize("value", ["0", "-1", "not-a-number"])
def test_runtime_settings_reject_invalid_model_config_id(value):
    with pytest.raises(ValueError, match="model config id"):
        AgentRuntimeSettings.from_env({
            "AGENT_ROLE_RUNTIME": "agentscope",
            "AGENTSCOPE_MODEL_CONFIG_ID": value,
        })
```

- [x] **Step 2: Run the settings tests and confirm RED**

Run:

```powershell
python -m pytest tests/test_agent_runtime_settings.py -q
```

Expected: collection fails because `agent_runtime_settings.py` does not exist.

- [x] **Step 3: Implement immutable runtime settings**

Create `services/agent_harness/agent_runtime_settings.py`:

```python
from __future__ import annotations

from dataclasses import dataclass
import os
from typing import Mapping


@dataclass(frozen=True)
class AgentRuntimeSettings:
    runtime_name: str = "builtin"
    timeout_seconds: int = 90
    model_config_id: int | None = None

    @classmethod
    def from_env(cls, environ: Mapping[str, str] | None = None):
        values = os.environ if environ is None else environ
        runtime_name = str(values.get("AGENT_ROLE_RUNTIME", "builtin")).strip().lower()
        if runtime_name not in {"builtin", "agentscope"}:
            raise ValueError("Unsupported role runtime")
        raw_timeout = str(values.get("AGENTSCOPE_ANALYSIS_TIMEOUT_SECONDS", "90")).strip()
        try:
            timeout_seconds = int(raw_timeout)
        except ValueError as exc:
            raise ValueError("AgentScope analysis timeout is invalid") from exc
        if timeout_seconds < 10 or timeout_seconds > 300:
            raise ValueError("AgentScope analysis timeout is outside 10-300 seconds")
        raw_config_id = str(values.get("AGENTSCOPE_MODEL_CONFIG_ID", "")).strip()
        model_config_id = None
        if raw_config_id:
            try:
                model_config_id = int(raw_config_id)
            except ValueError as exc:
                raise ValueError("AgentScope model config id is invalid") from exc
            if model_config_id < 1:
                raise ValueError("AgentScope model config id must be positive")
        return cls(runtime_name, timeout_seconds, model_config_id)
```

- [x] **Step 4: Add failing Coordinator factory tests**

Extend `tests/test_agent_runtime_settings.py`:

```python
from services.agent_harness.agent_coordinator_factory import build_agent_coordinator


class _Factory:
    pass


def test_coordinator_factory_keeps_builtin_default(monkeypatch):
    captured = {}
    monkeypatch.setattr(
        "services.agent_harness.agent_coordinator_factory.AgentCoordinator",
        lambda **kwargs: captured.update(kwargs) or kwargs,
    )
    coordinator = build_agent_coordinator(settings=AgentRuntimeSettings())
    assert coordinator["runtime_name"] == "builtin"
    assert captured["agentscope_agent_factory"] is None


def test_coordinator_factory_constructs_real_builtin_coordinator():
    coordinator = build_agent_coordinator(settings=AgentRuntimeSettings())
    assert coordinator._runtime_adapter.__class__.__name__ == "BuiltinDiagnosisRoleRuntimeAdapter"


def test_coordinator_factory_passes_only_trusted_agentscope_factory(monkeypatch):
    monkeypatch.setattr(
        "services.agent_harness.agent_coordinator_factory.AgentCoordinator",
        lambda **kwargs: kwargs,
    )
    factory = _Factory()
    coordinator = build_agent_coordinator(
        settings=AgentRuntimeSettings("agentscope", 120, 7),
        agentscope_agent_factory=factory,
    )
    assert coordinator["runtime_name"] == "agentscope"
    assert coordinator["agentscope_agent_factory"] is factory
    assert coordinator["agentscope_timeout_seconds"] == 120
    assert coordinator["agentscope_model_config_id"] == 7
```

Expected RED: `agent_coordinator_factory.py` is missing and Coordinator does not yet accept the factory contract.

- [x] **Step 5: Implement the trusted Coordinator builder shell**

Create `services/agent_harness/agent_coordinator_factory.py` with a narrow wrapper:

```python
from services.agent_harness.agent_runtime_settings import AgentRuntimeSettings
from services.agent_harness.agent_coordinator import AgentCoordinator


def build_agent_coordinator(
    *,
    role_registry=None,
    session_store=None,
    database=None,
    settings=None,
    agentscope_agent_factory=None,
):
    selected = settings or AgentRuntimeSettings.from_env()
    return AgentCoordinator(
        role_registry=role_registry,
        session_store=session_store,
        database=database,
        runtime_name=selected.runtime_name,
        agentscope_agent_factory=agentscope_agent_factory,
        agentscope_timeout_seconds=selected.timeout_seconds,
        agentscope_model_config_id=selected.model_config_id,
    )
```

Add these keyword-only parameters to `AgentCoordinator.__init__()` without changing runtime behavior yet:

```python
agentscope_agent_factory: Any = None,
agentscope_timeout_seconds: int = 90,
agentscope_model_config_id: int | None = None,
```

The builtin branch ignores them. The existing AgentScope driver branch remains unchanged until Task 3/4. This makes the default builder callable now while preserving the planned runtime migration boundary.

- [x] **Step 6: Run Task 1 tests**

Run:

```powershell
python -m pytest tests/test_agent_runtime_settings.py tests/test_agent_coordinator.py -q
```

Expected: all Task 1 tests pass and existing Coordinator tests remain green without changing Coordinator behavior.

---

### Task 2: Model Gateway Completion Port and AgentScope ChatModel

**Files:**
- Create: `backend/agent/model_gateway_completion_port.py`
- Create: `backend/agent/agentscope_chat_model.py`
- Modify: `tests/conftest.py`
- Create: `tests/test_agentscope_chat_model.py`
- Modify: `tests/test_model_gateway.py`

**Interfaces:**
- Produces: `ModelGatewayCompletionPort.complete(messages, user_id, config_id, response_schema, metadata) -> ModelResponse`
- Produces: `DefaultModelGatewayCompletionPort`
- Produces: `ModelGatewayChatModel(completion_port, user_id, config_id, response_schema, metadata)` implementing AgentScope `ChatModelBase`.
- Consumes: existing `ModelRequest`, `ModelResponse`, `get_model_gateway()`.

- [x] **Step 1: Write failing completion-port tests**

Create the dependency-independent portion of `tests/test_agentscope_chat_model.py`:

```python
from backend.agent.model_gateway_completion_port import DefaultModelGatewayCompletionPort
from services.model_gateway.contracts import ModelResponse


class _Gateway:
    def __init__(self):
        self.calls = []

    def complete(self, request, user_id):
        self.calls.append((request, user_id))
        return ModelResponse(
            content='{"hypotheses":[],"observations":[],"inferences":[],"capability_requests":[],"unresolved_items":[],"confidence":50}',
            provider_key="fake",
            model_name="fake-model",
            finish_reason="stop",
            usage={"input_tokens": 11, "output_tokens": 7},
            raw_metadata={"structured": {"confidence": 50}},
        )


def test_default_completion_port_resolves_gateway_only_during_call(monkeypatch):
    gateway = _Gateway()
    monkeypatch.setattr(
        "services.model_gateway.get_model_gateway",
        lambda: gateway,
    )
    port = DefaultModelGatewayCompletionPort()
    response = port.complete(
        messages=[{"role": "user", "content": "diagnose"}],
        user_id=42,
        config_id=7,
        response_schema={"type": "object"},
        metadata={"purpose": "role-analysis"},
    )
    request, user_id = gateway.calls[0]
    assert user_id == 42
    assert request.config_id == 7
    assert request.tools is None
    assert response.model_name == "fake-model"
    assert not hasattr(port, "gateway")
    assert not hasattr(port, "database")
```

- [x] **Step 2: Implement the bounded completion port**

Create `backend/agent/model_gateway_completion_port.py`:

```python
from __future__ import annotations

from typing import Protocol, runtime_checkable

from services.model_gateway.contracts import ModelRequest, ModelResponse


@runtime_checkable
class ModelGatewayCompletionPort(Protocol):
    def complete(
        self,
        *,
        messages: list[dict],
        user_id: int,
        config_id: int | None,
        response_schema: dict,
        metadata: dict,
    ) -> ModelResponse:
        ...


class DefaultModelGatewayCompletionPort:
    def complete(self, *, messages, user_id, config_id, response_schema, metadata):
        from services.model_gateway import get_model_gateway

        request = ModelRequest(
            messages=messages,
            config_id=config_id,
            response_schema=response_schema,
            tools=None,
            metadata=dict(metadata),
        )
        return get_model_gateway().complete(request, user_id=int(user_id))
```

- [x] **Step 3: Write failing real ChatModel tests**

Append this shared fixture to `tests/conftest.py`:

```python
import os
from pathlib import Path

import pytest

from tools.verify_agentscope_contract import verify_contract


@pytest.fixture
def verified_agentscope_runtime() -> Path:
    runtime_value = os.environ.get("AGENTSCOPE_RUNTIME_DIR")
    wheel_value = os.environ.get("AGENTSCOPE_WHEEL_PATH")
    if not runtime_value or not wheel_value:
        pytest.skip("verified AgentScope runtime and wheel were not provided")
    runtime = Path(runtime_value)
    wheel = Path(wheel_value)
    if not runtime.is_dir() or not wheel.is_file():
        pytest.skip("verified AgentScope runtime and wheel are unavailable")
    report = verify_contract(runtime_dir=runtime, wheel_path=wheel)
    assert report["status"] == "compatible", report
    return runtime.resolve()
```

In `tests/test_agentscope_chat_model.py`, request `verified_agentscope_runtime` before importing AgentScope-specific modules. Test these behaviors against real AgentScope message classes:

```python
def test_chat_model_maps_text_messages_and_structured_response(
    verified_agentscope_runtime,
):
    import asyncio

    from agentscope.message import SystemMsg, UserMsg
    from agentscope.tool import ToolChoice
    from backend.agent.agentscope_chat_model import ModelGatewayChatModel

    async def exercise():
        port = _PortReturningStructuredResult()
        model = ModelGatewayChatModel(
            completion_port=port,
            user_id=42,
            config_id=7,
            response_schema=DIAGNOSIS_ROLE_OUTPUT_SCHEMA,
            metadata={"role_key": "jvm-role"},
        )
        response = await model(
            [SystemMsg("system", "safe prompt"), UserMsg("user", "safe context")]
        )
        assert response.is_last is True
        assert response.content[0].text.startswith("{")
        assert port.calls[0]["user_id"] == 42
        assert port.calls[0]["messages"][0] == {
            "role": "system",
            "content": "safe prompt",
        }
        with pytest.raises(ValueError, match="tools"):
            await model(
                [UserMsg("user", "safe")],
                tools=[{"type": "function", "function": {"name": "unsafe"}}],
            )
        with pytest.raises(ValueError, match="tool_choice"):
            await model(
                [UserMsg("user", "safe")],
                tool_choice=ToolChoice(mode="required"),
            )

    asyncio.run(exercise())
```

Also add cases rejecting `DataBlock`, `ToolCallBlock`, empty text, non-`ModelResponse`, missing structured output, and invalid usage values.

- [x] **Step 4: Implement `ModelGatewayChatModel`**

Create `backend/agent/agentscope_chat_model.py`. The module may import AgentScope at top level because no base-platform module may import this file eagerly.

Required structure:

```python
from __future__ import annotations

import asyncio
import json
from pydantic import BaseModel

from agentscope.credential import CredentialBase
from agentscope.message import TextBlock
from agentscope.model import ChatModelBase, ChatResponse, ChatUsage

from backend.agent.model_gateway_completion_port import ModelGatewayCompletionPort
from services.model_gateway.contracts import ModelResponse
from services.model_gateway.structured_output import validate_structured_output


class ModelGatewayCredential(CredentialBase):
    @classmethod
    def get_chat_model_class(cls):
        return ModelGatewayChatModel


class ModelGatewayChatModel(ChatModelBase):
    class Parameters(BaseModel):
        pass

    def __init__(self, *, completion_port, user_id, config_id, response_schema, metadata):
        if not isinstance(completion_port, ModelGatewayCompletionPort):
            raise ValueError("Model Gateway completion port is required")
        self._completion_port = completion_port
        self._user_id = int(user_id)
        self._config_id = config_id
        self._response_schema = dict(response_schema)
        self._metadata = dict(metadata)
        super().__init__(
            credential=ModelGatewayCredential(name="model-gateway"),
            model="model-gateway",
            parameters=self.Parameters(),
            stream=False,
            max_retries=0,
            context_size=131072,
        )

    async def _call_api(self, model_name, messages, tools=None, tool_choice=None, **kwargs):
        if tools:
            raise ValueError("AgentScope tools are disabled in P0")
        if tool_choice is not None:
            raise ValueError("AgentScope tool_choice is disabled in P0")
        normalized_messages = self._text_messages(messages)
        response = await asyncio.to_thread(
            self._completion_port.complete,
            messages=normalized_messages,
            user_id=self._user_id,
            config_id=self._config_id,
            response_schema=self._response_schema,
            metadata=self._metadata,
        )
        if not isinstance(response, ModelResponse):
            raise ValueError("Model Gateway returned an invalid response")
        structured_metadata = (response.raw_metadata or {}).get("structured")
        raw_structured = (
            json.dumps(structured_metadata, ensure_ascii=False)
            if isinstance(structured_metadata, dict)
            else response.content
        )
        structured = validate_structured_output(raw_structured, self._response_schema)
        canonical = json.dumps(structured, ensure_ascii=False, sort_keys=True)
        usage = self._usage(response.usage)
        return ChatResponse(
            content=[TextBlock(text=canonical)],
            is_last=True,
            usage=usage,
            metadata={
                "provider_key": response.provider_key,
                "model_name": response.model_name,
                "finish_reason": response.finish_reason or "",
            },
        )

    @staticmethod
    def _text_messages(messages):
        normalized = []
        for message in messages:
            role = getattr(message, "role", None)
            blocks = list(message.get_content_blocks())
            if role not in {"system", "user", "assistant"}:
                raise ValueError("AgentScope message role is unsupported")
            if not blocks or any(not isinstance(block, TextBlock) for block in blocks):
                raise ValueError("AgentScope model accepts text blocks only")
            content = "\n".join(block.text for block in blocks).strip()
            if not content:
                raise ValueError("AgentScope model message text is empty")
            normalized.append({"role": role, "content": content})
        if not normalized:
            raise ValueError("AgentScope model messages are required")
        return normalized

    @staticmethod
    def _usage(value):
        if value is None:
            return None
        if not isinstance(value, dict):
            raise ValueError("Model Gateway usage must be an object")

        def token_count(*names):
            raw = next((value[name] for name in names if name in value), 0)
            if isinstance(raw, bool) or not isinstance(raw, int) or raw < 0:
                raise ValueError("Model Gateway usage tokens must be non-negative integers")
            return raw

        return ChatUsage(
            input_tokens=token_count("input_tokens", "prompt_tokens"),
            output_tokens=token_count("output_tokens", "completion_tokens"),
            time=0.0,
        )
```

Do not add a Formatter parameter to Agent construction; this model adapter consumes AgentScope `Msg` objects directly.

- [x] **Step 5: Run Task 2 tests**

Run base tests without AgentScope artifacts, then artifact-enabled tests:

```powershell
python -m pytest tests/test_agentscope_chat_model.py tests/test_model_gateway.py -q
```

Expected: base completion-port tests always pass; real ChatModel tests pass when verified runtime is supplied and otherwise skip only artifact-dependent cases.

---

### Task 3: Real Agent Factory and Runtime Adapter

**Files:**
- Create: `backend/agent/agentscope_agent_factory.py`
- Create: `tests/test_agentscope_single_role_runtime.py`
- Modify: `backend/agent/agentscope_runtime_adapter.py`
- Modify: `tests/test_diagnosis_role_runtime_adapter.py`

**Interfaces:**
- Produces: `AgentScopeAgentFactory(completion_port=None)`
- Produces: `AgentScopeAgentFactory.create_session(...) -> AgentScopeAgentSession`
- Produces: `AgentScopeAgentSession.reply_text(payload: dict, timeout_seconds: int) -> str`
- Consumes: Task 2 `ModelGatewayChatModel` and `ModelGatewayCompletionPort`.

- [x] **Step 1: Write failing factory contract tests**

Create `tests/test_agentscope_single_role_runtime.py` with real-runtime cases:

```python
import asyncio
import json

from backend.agent.agentscope_agent_factory import AgentScopeAgentFactory
from backend.agent.agentscope_runtime_adapter import AgentScopeRuntimeAdapter
from backend.agent.diagnosis_role_registry import get_default_diagnosis_role_registry
from services.model_gateway.contracts import ModelResponse


SAFE_CONTEXT_WITH_USER_ID = {
    "session_id": "session-1",
    "user_id": 42,
    "scope_key": "service:payments",
    "scope": {"scope_type": "service", "service_name": "payments"},
    "problem": "CPU is high",
}


def _published_role():
    role = get_default_diagnosis_role_registry().get_published("cpu-performance-role")
    assert role is not None
    return role


class _StructuredPort:
    def __init__(self):
        self.calls = []

    def complete(self, **payload):
        self.calls.append(payload)
        structured = {
            "hypotheses": [{
                "title": "A hot thread may explain the CPU pressure.",
                "confidence": 80,
                "required_evidence": ["thread snapshot"],
            }],
            "observations": ["CPU is elevated."],
            "inferences": ["Thread evidence is required."],
            "capability_requests": [],
            "unresolved_items": ["No thread snapshot is available."],
            "confidence": 80,
        }
        return ModelResponse(
            content=json.dumps(structured),
            provider_key="fake",
            model_name="fake-model",
            finish_reason="stop",
            usage={"input_tokens": 11, "output_tokens": 7},
            raw_metadata={"structured": structured},
        )


def test_factory_builds_real_single_turn_agent(verified_agentscope_runtime):
    role = _published_role()
    factory = AgentScopeAgentFactory(completion_port=_StructuredPort())
    session = factory.create_session(
        role=role,
        system_prompt="safe system prompt",
        user_id=42,
        config_id=7,
        session_id="session-1:task-1",
        output_schema=role.output_schema,
    )
    assert session.agent.__class__.__module__.startswith("agentscope.agent")
    assert session.agent.react_config.max_iters == 1
    assert session.agent.model_config.max_retries == 0
    assert session.agent.state.session_id == "session-1:task-1"
    assert asyncio.run(session.agent.toolkit.get_tool_schemas()) == []
    assert asyncio.run(session.agent.toolkit.get_skill_instructions()) is None
```

Add a true reply test:

```python
def test_real_agent_reply_returns_strict_role_result(verified_agentscope_runtime):
    role = _published_role()
    port = _StructuredPort()
    adapter = AgentScopeRuntimeAdapter(
        agent_factory=AgentScopeAgentFactory(completion_port=port),
        timeout_seconds=30,
    )
    result = adapter.analyze(
        role,
        SAFE_CONTEXT_WITH_USER_ID,
        [{"source": "tool", "source_id": "tool_package:12"}],
    )
    assert result.status == "completed"
    assert result.confidence == 80
    assert port.calls[0]["metadata"]["purpose"] == "diagnosis-role-analysis"
```

- [x] **Step 2: Implement the lazy real Agent factory**

Create `backend/agent/agentscope_agent_factory.py` with:

```python
from __future__ import annotations

import asyncio
from dataclasses import dataclass
import importlib.metadata
import json
from typing import Any

from backend.agent.diagnosis_role_runtime_adapter import DiagnosisRoleRuntimeUnavailableError
from backend.agent.model_gateway_completion_port import DefaultModelGatewayCompletionPort


EXPECTED_AGENTSCOPE_VERSION = "2.0.4.post1"


@dataclass(frozen=True)
class _AgentScopeRuntime:
    Agent: type
    AgentState: type
    ContextConfig: type
    ModelConfig: type
    ReActConfig: type
    TextBlock: type
    Toolkit: type
    UserMsg: type


def _load_agentscope_runtime():
    try:
        actual_version = importlib.metadata.version("agentscope")
    except importlib.metadata.PackageNotFoundError as exc:
        raise DiagnosisRoleRuntimeUnavailableError("AgentScope 2.x is not installed") from exc
    if actual_version != EXPECTED_AGENTSCOPE_VERSION:
        raise DiagnosisRoleRuntimeUnavailableError(
            f"AgentScope {EXPECTED_AGENTSCOPE_VERSION} is required"
        )
    try:
        from agentscope.agent import Agent, ContextConfig, ModelConfig, ReActConfig
        from agentscope.message import TextBlock, UserMsg
        from agentscope.state import AgentState
        from agentscope.tool import Toolkit
    except (ImportError, ModuleNotFoundError) as exc:
        raise DiagnosisRoleRuntimeUnavailableError("AgentScope 2.x is not installed") from exc
    return _AgentScopeRuntime(
        Agent=Agent,
        AgentState=AgentState,
        ContextConfig=ContextConfig,
        ModelConfig=ModelConfig,
        ReActConfig=ReActConfig,
        TextBlock=TextBlock,
        Toolkit=Toolkit,
        UserMsg=UserMsg,
    )


@dataclass(frozen=True)
class AgentScopeAgentSession:
    agent: Any
    user_message_type: type
    text_block_type: type

    async def reply_text(self, payload: dict, timeout_seconds: int) -> str:
        message = self.user_message_type(
            name="platform",
            content=json.dumps(payload, ensure_ascii=False, sort_keys=True),
        )
        reply = await asyncio.wait_for(
            self.agent.reply(message),
            timeout=float(timeout_seconds),
        )
        blocks = list(reply.get_content_blocks())
        if not blocks or any(not isinstance(block, self.text_block_type) for block in blocks):
            raise ValueError("AgentScope reply must contain text blocks only")
        text = reply.get_text_content()
        if not isinstance(text, str) or not text.strip():
            raise ValueError("AgentScope reply text is empty")
        return text.strip()


class AgentScopeAgentFactory:
    def __init__(self, completion_port=None):
        self._completion_port = completion_port or DefaultModelGatewayCompletionPort()

    def create_session(
        self,
        *,
        role,
        system_prompt,
        user_id,
        config_id,
        session_id,
        output_schema,
    ):
        runtime = _load_agentscope_runtime()
        from backend.agent.agentscope_chat_model import ModelGatewayChatModel

        model = ModelGatewayChatModel(
            completion_port=self._completion_port,
            user_id=user_id,
            config_id=config_id,
            response_schema=output_schema,
            metadata={
                "purpose": "diagnosis-role-analysis",
                "role_key": role.role_key,
                "role_version": role.version,
            },
        )
        toolkit = runtime.Toolkit(
            tools=[],
            skills_or_loaders=[],
            mcps=[],
            tool_groups=[],
        )
        agent = runtime.Agent(
            name=role.role_key,
            system_prompt=system_prompt,
            model=model,
            toolkit=toolkit,
            state=runtime.AgentState(session_id=session_id),
            model_config=runtime.ModelConfig(max_retries=0),
            context_config=runtime.ContextConfig(),
            react_config=runtime.ReActConfig(
                max_iters=1,
                interruption_raise_cancelled_error=True,
            ),
        )
        return AgentScopeAgentSession(agent, runtime.UserMsg, runtime.TextBlock)
```

`_load_agentscope_runtime()` must use lazy imports and `importlib.metadata.version("agentscope")`, reject a missing distribution or any version other than `2.0.4.post1` before every `agentscope.*` import, and return a private immutable namespace containing exact symbols. It must not import Model Gateway or resolve credentials.

`agentscope_agent_factory.py` must not import `agentscope_chat_model.py` at module import time. Import `ModelGatewayChatModel` inside `create_session()` only after `_load_agentscope_runtime()` succeeds, so constructing the trusted Coordinator remains import-safe when AgentScope is not installed.

`AgentScopeAgentSession.reply_text()` must JSON-serialize the payload, build a real `UserMsg`, call `await asyncio.wait_for(agent.reply(message), timeout_seconds)`, reject non-text/tool/data output, and return the final text.

- [x] **Step 3: Write failing adapter migration tests**

Extend `tests/test_diagnosis_role_runtime_adapter.py`:

```python
import asyncio


SAFE_CONTEXT_WITH_USER_ID = {
    "session_id": "session-1",
    "user_id": 42,
    "scope_key": "service:payments",
    "problem": "CPU is high",
}
SAFE_CAPABILITIES = [{"source": "tool", "source_id": "jvm.thread_snapshot"}]


class _ReplySession:
    def __init__(self, output=None, error=None):
        self.output = output
        self.error = error

    async def reply_text(self, payload, timeout_seconds):
        if self.error is not None:
            raise self.error
        return self.output


class _FactoryReturningStrictJson:
    def __init__(self):
        self.calls = []

    def create_session(self, **payload):
        self.calls.append(payload)
        return _ReplySession(json.dumps(_valid_output()))


class _TimeoutFactory:
    def create_session(self, **payload):
        return _ReplySession(error=asyncio.TimeoutError())


class _LegacyDriver:
    def __init__(self):
        self.calls = []

    def analyze(self, **payload):
        self.calls.append(payload)
        return _valid_output()


class _FailingFactory:
    def __init__(self, marker):
        self.marker = marker

    def create_session(self, **payload):
        return _ReplySession(error=RuntimeError(self.marker))


def test_agentscope_default_path_uses_factory_without_analysis_driver(tmp_path):
    role = _role()
    factory = _FactoryReturningStrictJson()
    adapter = AgentScopeRuntimeAdapter(
        agent_factory=factory,
        timeout_seconds=30,
        model_config_id=7,
        config_root=_runtime_root(tmp_path),
    )
    result = adapter.analyze(role, SAFE_CONTEXT_WITH_USER_ID, SAFE_CAPABILITIES)
    assert result.status == "completed"
    assert factory.calls[0]["user_id"] == 42
    assert factory.calls[0]["config_id"] == 7


def test_agentscope_factory_timeout_is_safe_failure(tmp_path):
    role = _role()
    adapter = AgentScopeRuntimeAdapter(
        agent_factory=_TimeoutFactory(),
        timeout_seconds=10,
        config_root=_runtime_root(tmp_path),
    )
    result = adapter.analyze(role, SAFE_CONTEXT_WITH_USER_ID, SAFE_CAPABILITIES)
    assert result.status == "failed"
    assert "secret" not in result.error.lower()


def test_explicit_legacy_driver_still_uses_compatibility_path(tmp_path):
    role = _role()
    driver = _LegacyDriver()
    adapter = AgentScopeRuntimeAdapter(
        analysis_driver=driver,
        config_root=_runtime_root(tmp_path),
    )
    result = adapter.analyze(role, SAFE_CONTEXT_WITH_USER_ID, SAFE_CAPABILITIES)
    assert result.status == "completed"
    assert driver.calls


def test_agentscope_rejects_factory_and_legacy_driver_together(tmp_path):
    with pytest.raises(ValueError, match="one.*execution mechanism"):
        AgentScopeRuntimeAdapter(
            analysis_driver=_LegacyDriver(),
            agent_factory=_FactoryReturningStrictJson(),
            config_root=_runtime_root(tmp_path),
        )


def test_agentscope_logging_is_structured_and_does_not_leak_model_errors(
    tmp_path,
    caplog,
):
    role = _role()
    adapter = AgentScopeRuntimeAdapter(
        agent_factory=_FailingFactory("api-key-marker"),
        timeout_seconds=10,
        config_root=_runtime_root(tmp_path),
    )
    result = adapter.analyze(role, SAFE_CONTEXT_WITH_USER_ID, SAFE_CAPABILITIES)
    assert result.status == "failed"
    records = [record for record in caplog.records if record.name.endswith("agentscope_runtime_adapter")]
    assert records[-1].runtime == "agentscope"
    assert records[-1].role_key == role.role_key
    assert records[-1].status == "failed"
    assert records[-1].failure_category in {
        "dependency", "config", "timeout", "model", "output", "internal"
    }
    assert "api-key-marker" not in caplog.text
```

- [x] **Step 4: Migrate `AgentScopeRuntimeAdapter`**

Modify constructor semantics:

```python
def __init__(
    self,
    runtime=None,
    analysis_driver=None,
    *,
    driver=None,
    agent_factory=None,
    timeout_seconds=90,
    model_config_id=None,
    config_root=None,
):
```

- Reject conflicting `analysis_driver`/`driver` as today.
- Reject any combination of an explicit legacy driver and `agent_factory`; only one execution mechanism may be configured.
- If an explicit driver exists, preserve the old `_invoke_driver()` path.
- Otherwise use `agent_factory` or lazily construct `AgentScopeAgentFactory()`.
- Validate timeout 10–300 and positive optional config ID.
- In factory mode require integer `context["user_id"] > 0` and non-empty `session_id`.
- Pass a deterministic AgentState session ID derived from `session_id`, role key and context scope key.
- Build payload from sanitized context, copied capabilities and copied output schema.
- Normalize returned text using `DiagnosisRoleRuntime.normalize_external_output()`.
- Measure duration with `time.monotonic()` and emit exactly one structured completion log per analysis containing only `runtime`, `agentscope_version`, `session_id`, the internal `task_key` derived from authoritative server-owned `AgentDelegationTask.id`, `role_key`, `duration_ms`, `status` and `failure_category`.
- `AgentCoordinator` passes `AgentDelegationTask.id` only after identity validation. The task identifier is never accepted from request, Session metadata, model output, or role YAML, and never enters the prompt or model payload.
- Never log exception text, prompt, context, model response or capability params. Classify `asyncio.TimeoutError` as `timeout`, AgentScope unavailable/version failures as `dependency`, model-config access failures as `config`, Model Gateway failures as `model`, schema/normalization failures as `output`, and all other failures as `internal`.

- [x] **Step 5: Run Task 3 tests**

Run:

```powershell
python -m pytest \
  tests/test_agentscope_single_role_runtime.py \
  tests/test_diagnosis_role_runtime_adapter.py \
  tests/test_agentscope_runtime_contract.py -q
```

Expected: real AgentScope tests pass with verified artifacts; base adapter and legacy driver tests pass without requiring AgentScope installation.

---

### Task 4: Coordinator and API Trusted Activation

**Files:**
- Modify: `services/agent_harness/agent_coordinator.py`
- Modify: `services/agent_harness/agent_coordinator_factory.py`
- Modify: `api/agent.py`
- Modify: `tests/test_agent_runtime_settings.py`
- Modify: `tests/test_agent_coordinator.py`
- Modify: `tests/test_agent_plan_api.py`

**Interfaces:**
- Consumes: Task 1 settings/builder and Task 3 `AgentScopeAgentFactory`.
- Produces: production Agent API can use real AgentScope when trusted environment selects it.

- [x] **Step 1: Replace obsolete Coordinator security assertions with the new bounded-factory contract**

Update `tests/test_agent_coordinator.py`:

- Remove tests requiring the entire AgentScope call stack to be Model-Gateway-free.
- Keep assertions that Coordinator and Agent/Toolkit/state do not retain a raw Gateway, database or secret.
- Add:

```python
class _AgentFactory:
    def create_session(self, **payload):
        return type(
            "Session",
            (),
            {"reply_text": lambda self, payload, timeout_seconds: "{}"},
        )()


class _FailingAgentFactory:
    def create_session(self, **payload):
        raise RuntimeError("agentscope factory failed")


def test_agentscope_coordinator_accepts_factory_not_raw_gateway():
    factory = _AgentFactory()
    coordinator = AgentCoordinator(
        runtime_name="agentscope",
        agentscope_agent_factory=factory,
        agentscope_timeout_seconds=60,
        agentscope_model_config_id=7,
    )
    assert coordinator._runtime_adapter._agent_factory is factory
    assert not hasattr(coordinator, "_model_gateway")


def test_agentscope_coordinator_still_rejects_raw_model_gateway():
    with pytest.raises(ValueError, match="model_gateway"):
        AgentCoordinator(
            runtime_name="agentscope",
            model_gateway=object(),
            agentscope_agent_factory=_AgentFactory(),
        )


def test_explicit_agentscope_failure_never_runs_builtin_runtime():
    builtin = _Runtime()
    coordinator = AgentCoordinator(
        runtime_name="agentscope",
        role_runtime=builtin,
        agentscope_agent_factory=_FailingAgentFactory(),
    )
    result = coordinator.run(_context(), coordinator.coordinate(_context()))
    assert result[0].status == "failed"
    assert builtin.calls == []
```

- [x] **Step 2: Wire new constructor values into the adapter**

Modify `AgentCoordinator.__init__()` to accept:

```python
agentscope_agent_factory: Any = None,
agentscope_timeout_seconds: int = 90,
agentscope_model_config_id: int | None = None,
```

The AgentScope branch constructs:

```python
AgentScopeRuntimeAdapter(
    analysis_driver=agentscope_driver,
    agent_factory=agentscope_agent_factory,
    timeout_seconds=agentscope_timeout_seconds,
    model_config_id=agentscope_model_config_id,
    config_root=config_root,
)
```

Retain the explicit raw `model_gateway` rejection for AgentScope. Do not import or create a raw Gateway in Coordinator.

- [x] **Step 3: Write failing API trust-boundary tests**

In `tests/test_agent_plan_api.py`, patch `build_agent_coordinator` and submit payloads containing:

```json
{
  "runtime": "builtin",
  "runtime_name": "builtin",
  "agentscope_driver": "module.path",
  "agent_factory": "module.path",
  "model_config_id": 999
}
```

Assert the builder receives none of those fields and the public response contract is unchanged. Add an environment/settings test proving `AGENT_ROLE_RUNTIME=agentscope` selects the supplied trusted factory.

- [x] **Step 4: Replace direct API construction with trusted builder**

In `api/agent.py` replace:

```python
coordinator = AgentCoordinator(
    role_registry=role_registry,
    session_store=store,
)
```

with:

```python
coordinator = build_agent_coordinator(
    role_registry=role_registry,
    session_store=store,
)
```

Import only `build_agent_coordinator`. Do not read request fields for runtime selection.

- [x] **Step 5: Complete production factory construction**

In `build_agent_coordinator()`:

- For builtin, do not import AgentScope modules.
- For agentscope, if no injected factory is supplied, lazily import the import-safe `AgentScopeAgentFactory` module and create the factory object; do not import the AgentScope package or `agentscope_chat_model.py` yet.
- Pass trusted timeout/model config settings.
- AgentScope dependency/version validation occurs only in `create_session()` during role analysis. Missing or incompatible AgentScope therefore produces the existing failed `DiagnosisRoleResult` for each selected task and never selects builtin.
- A programming/import failure in the platform-owned factory module raises immediately and terminates the request; it must never trigger builtin fallback.

- [x] **Step 6: Run Task 4 tests**

Run:

```powershell
python -m pytest \
  tests/test_agent_runtime_settings.py \
  tests/test_agent_coordinator.py \
  tests/test_agent_plan_api.py \
  tests/test_agent_harness_api_contract.py -q
```

Expected: trusted environment activation works, request injection is ignored, builtin default stays green, AgentScope failures remain failed.

---

### Task 5: Documentation, Runtime Smoke Verification, and Acceptance Closure

**Files:**
- Modify: `api/agent.py` (only the verified owned-compatibility system-context gap)
- Modify: `tests/test_agent_harness_send_message_route.py` (behavioral regression for that gap)
- Modify: `docs/plans/11-intelligent-diagnosis-platform-roadmap.md`
- Modify: `docs/specs/15-intelligent-diagnosis-agent-platform.md`
- Modify: `docs/references/agentscope-2.0.4.post1-runtime-contract.md`
- Modify: `docs/superpowers/specs/2026-07-21-agentscope-single-role-runtime-design.md`
- Modify: `tests/test_docs_architecture_contract.py`
- Create: `.superpowers/sdd/agentscope-single-role-completion-audit.md`

**Interfaces:**
- Consumes: Tasks 1–4 complete behavior and test evidence.
- Produces: authoritative documentation and requirement-by-requirement completion evidence.

- [x] **Step 1: Add failing documentation-contract assertions**

Update `tests/test_docs_architecture_contract.py` to require the active roadmap and Agent authority to state:

```text
AGENT_ROLE_RUNTIME=agentscope
AgentScopeAgentFactory
ModelGatewayChatModel
DefaultModelGatewayCompletionPort
Agent.reply()
Toolkit(tools=[], skills_or_loaders=[], mcps=[], tool_groups=[])
ReActConfig(max_iters=1)
request cannot select runtime
fail closed without builtin fallback
```

Also assert roadmap acceptance state:

- Single-role Agent construction: checked.
- Toolkit live-object boundary: checked.
- P0 deterministic Coordinator and execution chain: checked.
- LocalSkillLoader/SkillViewer integration: unchecked.
- LocalWorkspace/full-directory digest: unchecked.
- P1 `SubAgentTemplate + TeamCreate + AgentCreate + TeamSay`: unchecked.

- [x] **Step 2: Update authority documents without overclaiming**

Document that the real single-role chain is implemented, while explicitly retaining these deferred items:

- Full Skill package import.
- Read-only SkillViewer integration.
- LocalWorkspace/full-directory digest integration.
- Live MCP integration.
- P1 `SubAgentTemplate + TeamCreate + AgentCreate + TeamSay`。
- P2 isolated worker.

Update the design acceptance checklist only after implementation and tests prove each item.

- [x] **Step 3: Run real AgentScope smoke verification**

With verified runtime and wheel inputs, run:

```powershell
python tools/verify_agentscope_contract.py
python -m pytest \
  tests/test_agentscope_runtime_contract.py \
  tests/test_agentscope_chat_model.py \
  tests/test_agentscope_single_role_runtime.py \
  tests/test_diagnosis_role_runtime_adapter.py \
  tests/test_agent_coordinator.py -q
```

Expected:

- Verifier JSON has `status=compatible`, `version=2.0.4.post1` and pinned wheel SHA.
- Real Agent test proves `Agent.reply()` is invoked.
- ChatModel test proves Model Gateway request has `tools is None`.
- Runtime result is a completed strict `DiagnosisRoleResult`.

- [x] **Step 4: Run affected platform regression tests**

Before the aggregate, close the Task 4 review's verified pre-existing owned-compatibility gap: `/api/agent/send_message` must persist a bounded system-scope context message for its owned Session/Event history, without reintroducing free AI Chat or changing the formal Agent plan/execution chain. Add a behavioral route regression; do not satisfy the source contract with an unused literal.

Run:

```powershell
python -m pytest \
  tests/test_agent_runtime_settings.py \
  tests/test_model_gateway.py \
  tests/test_model_gateway_api.py \
  tests/test_agent_plan_api.py \
  tests/test_agent_harness_api_contract.py \
  tests/test_agent_harness_session_store.py \
  tests/test_diagnosis_role_framework.py \
  tests/test_diagnosis_role_configs.py \
  tests/test_docs_architecture_contract.py \
  tests/test_python_runtime_baseline.py -q
```

Expected: no new failures; existing unrelated environment warnings may remain.

- [x] **Step 5: Run documentation and Git checks**

Run:

```powershell
python tools/check_docs_integrity.py --root docs --fail-on-broken-links --fail-on-active-duplicates
git diff --check
```

Expected: 0 broken links, 0 active/archive exact duplicates, exit code 0.

- [x] **Step 6: Write the completion audit**

Create `.superpowers/sdd/agentscope-single-role-completion-audit.md` with one evidence row for every acceptance item in the design. Record exact commands, pass counts, verifier JSON, remaining deferred roadmap items, final review verdicts, and confirmation that no commit/push/reset/clean occurred.

---

## Completion Audit

- [x] Trusted server configuration selects builtin/agentscope; request data cannot select runtime.
- [x] Default deployment remains builtin and import-safe without AgentScope.
- [x] Explicit AgentScope deployment uses real `agentscope.agent.Agent.reply()`.
- [x] Model Gateway-backed `ChatModelBase` uses only the bounded completion port and no Provider secret.
- [x] Toolkit is real and empty; model tool calls and tool choice fail closed.
- [x] AgentState, ModelConfig, ContextConfig and `ReActConfig(max_iters=1)` are created per task.
- [x] Model output passes Model Gateway structured validation and DiagnosisRoleRuntime strict normalization.
- [x] Model usage continues through the existing Model Gateway `UsageTracker` without a second AgentScope usage store.
- [x] AgentScope completion logs are structured and contain no prompt, context, model output or secret material.
- [x] AgentScope failures never fall back to builtin.
- [x] Existing task persistence, Session Event and public API contracts remain compatible.
- [x] Unique execution authority remains Task Center/Evidence chain.
- [x] Real AgentScope tests, affected platform tests, docs integrity and `git diff --check` pass.
- [x] Documentation marks only proven P0 items complete and leaves Skill/Workspace/`SubAgentTemplate + TeamCreate + AgentCreate + TeamSay`/Worker work deferred.
- [x] No commit, push, stage, reset, clean or unrelated workspace overwrite occurred.
