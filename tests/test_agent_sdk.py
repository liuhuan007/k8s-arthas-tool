import asyncio

from services.agent_factory import AgentFactory
from services.agent_interface import AgentConfig, AgentMessage, AgentResponse
from services.agent_sdk_config import AgentSDKConfig
from services.model_gateway import ModelResponse, ModelStreamEvent


class FakeModelClient:
    async def complete_async(self, **kwargs):
        return ModelResponse(
            content="ok",
            provider_key="fake",
            model_name="test-model",
            finish_reason="stop",
        )

    async def stream_async(self, **kwargs):
        yield ModelStreamEvent("delta", delta="ok")
        yield ModelStreamEvent("done", finish_reason="stop")

    async def close(self):
        return None


def test_provider_compatibility_dtos_are_plain_data():
    config = AgentConfig(model="test-model", provider="openai")
    message = AgentMessage(role="user", content="hello")
    response = AgentResponse(content="ok")

    assert config.to_dict()["model"] == "test-model"
    assert message.to_dict() == {"role": "user", "content": "hello"}
    assert response.to_dict() == {"content": "ok", "finish_reason": "stop"}


def test_factory_builds_a_stateless_provider_adapter(monkeypatch):
    monkeypatch.setattr(
        AgentSDKConfig,
        "get_config",
        lambda user_id: {
            "provider": "openai",
            "model": "test-model",
            "api_key": "test-key",
            "base_url": "https://models.example/v1",
        },
    )
    client = FakeModelClient()
    factory = AgentFactory(model_client_factory=lambda config: client)

    adapter = asyncio.run(factory.create_agent(user_id=1))
    result = asyncio.run(adapter.send_message("hello"))

    assert result.content == "ok"
    assert not hasattr(adapter, "session_id")
    assert not hasattr(adapter, "get_message_history")
    assert not hasattr(adapter, "execute_tool")
    asyncio.run(adapter.close())


def test_provider_adapter_rejects_tool_payloads(monkeypatch):
    monkeypatch.setattr(
        AgentSDKConfig,
        "get_config",
        lambda user_id: {"provider": "openai", "model": "test-model"},
    )
    factory = AgentFactory(model_client_factory=lambda config: FakeModelClient())
    adapter = asyncio.run(factory.create_agent(user_id=1))

    try:
        asyncio.run(adapter.send_message("hello", tools=[]))
    except ValueError as exc:
        assert "does not execute tools" in str(exc)
    else:
        raise AssertionError("provider adapter accepted tools")
