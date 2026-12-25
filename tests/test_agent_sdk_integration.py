import asyncio

from services.agent_factory import AgentFactory
from services.agent_interface import AgentConfig
from services.agents.codebuddy_agent import CodeBuddyAgent
from services.agents.fallback_agent import FallbackAgent
from services.model_gateway import ModelResponse, ModelStreamEvent


class RecordingModelClient:
    def __init__(self):
        self.requests = []

    async def complete_async(self, **kwargs):
        self.requests.append(kwargs)
        return ModelResponse(
            content="analysis",
            provider_key="recording",
            model_name="test-model",
            finish_reason="stop",
        )

    async def stream_async(self, **kwargs):
        self.requests.append(kwargs)
        yield ModelStreamEvent("delta", delta="analysis")
        yield ModelStreamEvent("done", finish_reason="stop")

    async def close(self):
        return None


def test_fallback_adapter_forwards_only_current_message_and_safe_metadata():
    client = RecordingModelClient()
    adapter = FallbackAgent(AgentConfig(model="test-model"), model_client=client)
    asyncio.run(adapter.initialize())

    result = asyncio.run(adapter.send_message("inspect CPU", context={"user_id": 7, "connection_id": "ignored"}))

    assert result.content == "analysis"
    assert client.requests == [{
        "messages": [{"role": "user", "content": "inspect CPU"}],
        "metadata": {"user_id": 7},
    }]


def test_codebuddy_adapter_returns_error_instead_of_accepting_tools():
    adapter = CodeBuddyAgent(
        AgentConfig(model="test-model", provider="codebuddy"),
        model_client=RecordingModelClient(),
    )
    asyncio.run(adapter.initialize())

    result = asyncio.run(adapter.send_message("inspect CPU", tools=[]))

    assert result.finish_reason == "error"
    assert "does not execute tools" in result.content


def test_factory_creates_new_stateless_adapter_per_request(monkeypatch):
    from services.agent_sdk_config import AgentSDKConfig

    monkeypatch.setattr(
        AgentSDKConfig,
        "get_config",
        lambda user_id: {"provider": "openai", "model": "test-model"},
    )
    factory = AgentFactory(model_client_factory=lambda config: RecordingModelClient())

    first = asyncio.run(factory.create_agent(user_id=1))
    second = asyncio.run(factory.create_agent(user_id=1))

    assert first is not second
    assert not hasattr(factory, "get_agent")
    assert not hasattr(factory, "release_agent")
    assert not hasattr(factory, "list_agents")
