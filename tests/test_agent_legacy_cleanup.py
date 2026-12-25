from __future__ import annotations

import asyncio
import inspect
from pathlib import Path

import pytest
from flask import Flask

from api import agent_framework, ai_chat
from services.agent_factory import AgentFactory
from services.agent_interface import AgentConfig
from services.agent_sdk_config import AgentSDKConfig
from services.agents.codebuddy_agent import CodeBuddyAgent
from services.agents.fallback_agent import FallbackAgent


ROOT = Path(__file__).resolve().parents[1]
STATIC = ROOT / "static"


def _response_json(result):
    if isinstance(result, tuple):
        response, status = result
    else:
        response = result
        status = response.status_code
    return response.get_json(), status, response


def test_active_pages_and_scripts_do_not_reference_legacy_agent_products():
    excluded = {
        (STATIC / "js" / "ai-chat.js").resolve(),
        (STATIC / "js" / "components" / "agent-panel.js").resolve(),
    }
    forbidden = (
        "agent-panel.js",
        "ai-chat.js",
        "/api/agent-fw",
        "/api/ai/chat",
        "_aiMessages",
        "ai_chat_history",
    )
    matches = []

    for path in STATIC.rglob("*"):
        if not path.is_file() or path.suffix.lower() not in {".html", ".js"}:
            continue
        if path.resolve() in excluded:
            continue
        content = path.read_text(encoding="utf-8", errors="replace")
        for token in forbidden:
            if token in content:
                matches.append((path.relative_to(ROOT).as_posix(), token))

    assert matches == []


def test_legacy_frontend_files_are_deleted():
    assert not (STATIC / "js" / "ai-chat.js").exists()
    assert not (STATIC / "js" / "components" / "agent-panel.js").exists()


def test_agent_framework_routes_are_gone_without_running_experts(monkeypatch):
    class MustNotRun:
        def __getattr__(self, name):
            raise AssertionError(f"deprecated Expert Framework touched {name}")

    monkeypatch.setattr(agent_framework, "_registry", MustNotRun(), raising=False)
    monkeypatch.setattr(agent_framework, "_router", MustNotRun(), raising=False)
    monkeypatch.setattr(agent_framework, "_runtime", MustNotRun(), raising=False)
    monkeypatch.setattr(agent_framework, "_model_gateway", MustNotRun(), raising=False)
    app = Flask(__name__)

    cases = (
        ("/api/agent-fw/list", "GET", None, agent_framework.list_agents),
        ("/api/agent-fw/chat", "POST", {"message": "run analysis"}, agent_framework.agent_chat),
        ("/api/agent-fw/stream", "POST", {"message": "run analysis"}, agent_framework.agent_stream),
    )
    for path, method, payload, view in cases:
        with app.test_request_context(path, method=method, json=payload):
            data, status, response = _response_json(view.__wrapped__())

        assert status == 410
        assert data == {
            "deprecated": True,
            "error": "endpoint_gone",
            "replacement": "/api/agent/*",
        }
        assert response.headers["Deprecation"] == "true"


def test_free_form_ai_routes_are_gone_but_model_gateway_compatibility_remains():
    app = Flask(__name__)
    app.register_blueprint(ai_chat.ai_bp)
    rules = {rule.rule for rule in app.url_map.iter_rules()}

    assert {
        "/api/ai/config",
        "/api/ai/config/test",
        "/api/ai/providers",
        "/api/ai/ollama/models",
    } <= rules

    gone_views = (
        ("/api/ai/chat", "POST", ai_chat.ai_chat),
        ("/api/ai/explain", "POST", ai_chat.ai_explain_command),
        ("/api/ai/summarize", "POST", ai_chat.ai_summarize_result),
        ("/api/ai/suggest", "POST", ai_chat.ai_suggest_solutions),
        ("/api/ai/chat/history", "GET", ai_chat.get_chat_history),
        ("/api/ai/chat/history", "DELETE", ai_chat.clear_chat_history),
        ("/api/ai/cases", "GET", ai_chat.ai_get_cases),
    )
    for path, method, view in gone_views:
        with app.test_request_context(path, method=method, json={} if method == "POST" else None):
            data, status, response = _response_json(view.__wrapped__())

        assert status == 410
        assert data == {
            "deprecated": True,
            "error": "endpoint_gone",
            "replacement": "/api/agent/*",
        }
        assert response.headers["Deprecation"] == "true"


def test_server_does_not_initialize_a_public_expert_framework_runtime():
    source = (ROOT / "server.py").read_text(encoding="utf-8")

    assert "init_agent_framework" not in source
    assert "Expert Framework 初始化" not in source


def test_legacy_session_manager_and_exports_are_removed():
    assert not (ROOT / "services" / "session_manager.py").exists()

    production_roots = (ROOT / "api", ROOT / "backend", ROOT / "services", ROOT / "server.py")
    matches = []
    for root in production_roots:
        paths = [root] if root.is_file() else root.rglob("*.py")
        for path in paths:
            content = path.read_text(encoding="utf-8", errors="replace")
            if "SessionManager" in content or "session_manager" in content:
                matches.append(path.relative_to(ROOT).as_posix())

    assert matches == []


def test_agent_execute_route_has_no_unreachable_client_built_action_path():
    source = (ROOT / "api" / "agent.py").read_text(encoding="utf-8")

    assert "client-built actions are no longer accepted; use persisted action_id" not in source
    assert "def _agent_task_action_from_request" not in source
    assert "def _agent_session_scope_target" not in source
    assert "def _public_agent_task_action" not in source


def test_retained_agent_sdk_is_provider_compatibility_only():
    factory_source = (ROOT / "services" / "agent_factory.py").read_text(encoding="utf-8")
    interface_source = (ROOT / "services" / "agent_interface.py").read_text(encoding="utf-8")

    assert "provider compatibility" in factory_source.lower()
    assert "provider compatibility" in interface_source.lower()
    for forbidden in (
        "session_id",
        "execute_tool",
        "get_message_history",
        "get_agent(",
        "release_agent(",
        "list_agents(",
        "_agents",
    ):
        assert forbidden not in factory_source + interface_source

    assert "ModelClient" not in inspect.getsource(agent_framework)


class MustNotCallModelClient:
    def __init__(self):
        self.calls = []

    async def complete_async(self, **kwargs):
        self.calls.append(("complete_async", kwargs))
        raise AssertionError("tool rejection reached complete_async")

    async def stream_async(self, **kwargs):
        self.calls.append(("stream_async", kwargs))
        raise AssertionError("tool rejection reached stream_async")
        yield

    async def close(self):
        return None


async def _consume_stream(stream):
    return [chunk async for chunk in stream]


def test_codebuddy_provider_adapter_rejects_tools_without_calling_model():
    client = MustNotCallModelClient()
    adapter = CodeBuddyAgent(
        AgentConfig(provider="codebuddy", model="test-model"),
        model_client=client,
    )
    asyncio.run(adapter.initialize())

    response = asyncio.run(
        adapter.send_message("inspect CPU", tools=[{"name": "forbidden"}])
    )
    assert response.finish_reason == "error"
    assert "does not execute tools" in response.content

    with pytest.raises(ValueError, match="does not execute tools"):
        asyncio.run(
            _consume_stream(
                adapter.send_message_stream(
                    "inspect CPU",
                    tools=[{"name": "forbidden"}],
                )
            )
        )

    assert client.calls == []


def test_fallback_provider_adapter_rejects_tools_without_calling_model():
    client = MustNotCallModelClient()
    adapter = FallbackAgent(
        AgentConfig(provider="openai", model="test-model"),
        model_client=client,
    )
    asyncio.run(adapter.initialize())

    with pytest.raises(ValueError, match="does not execute tools"):
        asyncio.run(
            adapter.send_message("inspect CPU", tools=[{"name": "forbidden"}])
        )
    with pytest.raises(ValueError, match="does not execute tools"):
        asyncio.run(
            _consume_stream(
                adapter.send_message_stream(
                    "inspect CPU",
                    tools=[{"name": "forbidden"}],
                )
            )
        )

    assert client.calls == []


def test_agent_factory_creates_fresh_stateless_provider_adapters(monkeypatch):
    monkeypatch.setattr(
        AgentSDKConfig,
        "get_config",
        lambda user_id: {"provider": "openai", "model": "test-model"},
    )
    factory = AgentFactory(model_client_factory=lambda config: MustNotCallModelClient())

    first = asyncio.run(factory.create_agent(user_id=1))
    second = asyncio.run(factory.create_agent(user_id=1))

    assert first is not second
    for adapter in (first, second):
        assert not hasattr(adapter, "session_id")
        assert not hasattr(adapter, "get_message_history")
        assert not hasattr(adapter, "execute_tool")
        assert all(
            token not in attribute.lower()
            for attribute in vars(adapter)
            for token in ("session", "history", "tool")
        )
    assert all(
        token not in attribute.lower()
        for attribute in vars(factory)
        for token in ("session", "history", "tool", "agents")
    )
