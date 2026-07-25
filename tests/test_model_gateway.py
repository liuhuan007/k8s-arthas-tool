import asyncio
import inspect
import json
import socket
import threading
import time
import urllib.request
import urllib.response
from email.message import Message
from io import BytesIO
from pathlib import Path

import pytest

from backend.config import Config
from models import db as db_module
from models.db import Database
from services.agent_interface import AgentConfig
from services.agent_factory import AgentFactory
from services.agent_sdk_config import AgentSDKConfig
from services.agents.codebuddy_agent import CodeBuddyAgent
from services.agents.fallback_agent import FallbackAgent
from services.model_gateway.config_repository import ConfigRepository
from services.model_gateway.contracts import (
    ConfigAccessError,
    ModelGatewayError,
    ModelRequest,
    ModelResponse,
    ModelStreamEvent,
    ProviderTransportError,
    ProviderUnavailableError,
    StructuredOutputValidationError,
)
from services.model_gateway.gateway import ModelGateway
from services.model_gateway.model_client import ModelClient
from services.model_gateway.provider_registry import ProviderRegistry
from services.model_gateway.providers.codebuddy import CodeBuddyProvider
from services.model_gateway.providers.openai_compatible import OpenAICompatibleProvider
from services.model_gateway.streaming import SSEParser
from services.model_gateway.structured_output import validate_structured_output
from services.model_gateway.usage_tracker import UsageTracker
from services.model_gateway.url_policy import URLPolicy, URLPolicyError


ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def fresh_db(tmp_path, monkeypatch):
    monkeypatch.setenv("MODEL_CONFIG_ENCRYPTION_KEY", "task-4-test-encryption-key")
    monkeypatch.setenv("MODEL_GATEWAY_ALLOWED_HOSTS", "models.example")
    monkeypatch.setenv("MODEL_GATEWAY_ALLOW_LOCAL_OLLAMA", "true")
    original_db_file = Config.DB_FILE
    Config.DB_FILE = str(tmp_path / "model-gateway.db")
    Database._instance = None
    db_module._db_instance = None
    database = Database()
    database.initialize()
    yield database
    Database._instance = None
    db_module._db_instance = None
    Config.DB_FILE = original_db_file


class StaticConfigRepository:
    def __init__(self, config):
        self.config = config
        self.calls = []

    def resolve_runtime(self, user_id, config_id=None):
        self.calls.append((user_id, config_id))
        return dict(self.config)


class RecordingProvider:
    key = "recording"

    def __init__(self, response=None, error=None, stream_events=None):
        self.response = response or ModelResponse(
            content="ok",
            provider_key=self.key,
            model_name="test-model",
            finish_reason="stop",
            usage={"total_tokens": 3},
        )
        self.error = error
        self.stream_events = stream_events or [
            ModelStreamEvent("start"),
            ModelStreamEvent("delta", delta="ok"),
            ModelStreamEvent("done", finish_reason="stop"),
        ]
        self.complete_calls = 0
        self.stream_calls = 0

    def complete(self, config, request):
        self.complete_calls += 1
        if self.error:
            raise self.error
        return self.response

    def stream(self, config, request):
        self.stream_calls += 1
        if self.error:
            raise self.error
        yield from self.stream_events

    def test_connection(self, config):
        return {"ok": True, "provider_key": self.key}


class TrackingRegistry(ProviderRegistry):
    def __init__(self):
        super().__init__()
        self.lookup_count = 0

    def get(self, key):
        self.lookup_count += 1
        return super().get(key)


def runtime_config(provider_key="recording"):
    return {
        "id": 7,
        "user_id": 1,
        "provider_key": provider_key,
        "base_url": "https://api.openai.com/v1",
        "model_name": "test-model",
        "api_key": "secret-key",
        "options": {"temperature": 0.2, "timeout_seconds": 12},
    }


def test_model_request_rejects_empty_messages_and_any_tools_value():
    with pytest.raises(ValueError, match="messages"):
        ModelRequest(messages=[])

    with pytest.raises(ValueError, match="role/content"):
        ModelRequest(messages=[{"role": "user", "content": ""}])

    with pytest.raises(ValueError, match="does not execute tools"):
        ModelRequest(
            messages=[{"role": "user", "content": "hello"}],
            tools=[],
        )


def test_gateway_rejects_mutated_tools_before_config_or_provider_lookup():
    provider = RecordingProvider()
    registry = TrackingRegistry()
    registry.register(provider)
    repository = StaticConfigRepository(runtime_config())
    gateway = ModelGateway(repository, registry)
    request = ModelRequest(messages=[{"role": "user", "content": "hello"}])
    request.tools = [{"type": "function"}]

    with pytest.raises(ValueError, match="does not execute tools"):
        gateway.complete(request, user_id=1)

    assert repository.calls == []
    assert registry.lookup_count == 0
    assert provider.complete_calls == 0


def test_provider_registry_resolves_aliases_deterministically():
    provider = RecordingProvider()
    registry = ProviderRegistry()
    registry.register(provider, aliases=("openai", "deepseek"))

    assert registry.get("recording") is provider
    assert registry.get("openai") is provider
    assert registry.get("deepseek") is provider
    assert registry.describe()[0]["key"] == "recording"
    assert registry.describe()[0]["aliases"] == ["deepseek", "openai"]


def test_codebuddy_provider_reports_unavailable_sdk_without_mocking_success():
    provider = CodeBuddyProvider(sdk_loader=lambda: None)

    with pytest.raises(ProviderUnavailableError, match="CodeBuddy SDK is unavailable"):
        provider.complete(
            runtime_config("codebuddy"),
            ModelRequest(messages=[{"role": "user", "content": "hello"}]),
        )


class ChunkedResponse:
    def __init__(self, chunks):
        self.chunks = list(chunks)
        self.headers = {"Content-Type": "application/json"}

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, traceback):
        return False

    def read(self, size=-1):
        if not self.chunks:
            return b""
        return self.chunks.pop(0)


def test_openai_compatible_complete_normalizes_response_and_strips_tool_fields():
    captured = {}

    def open_url(request, timeout):
        captured["url"] = request.full_url
        captured["payload"] = json.loads(request.data.decode("utf-8"))
        captured["headers"] = dict(request.header_items())
        captured["timeout"] = timeout
        return ChunkedResponse([
            json.dumps({
                "id": "resp-1",
                "choices": [{
                    "message": {"role": "assistant", "content": "hello"},
                    "finish_reason": "stop",
                }],
                "usage": {
                    "prompt_tokens": 2,
                    "completion_tokens": 1,
                    "total_tokens": 3,
                },
            }).encode("utf-8")
        ])

    provider = OpenAICompatibleProvider(
        urlopen=open_url,
        url_policy=URLPolicy(resolver=_resolver_for("93.184.216.34"), environ={}),
    )
    response = provider.complete(
        runtime_config("openai-compatible"),
        ModelRequest(messages=[{"role": "user", "content": "hello"}]),
    )

    assert response.content == "hello"
    assert response.provider_key == "openai-compatible"
    assert response.model_name == "test-model"
    assert response.usage["total_tokens"] == 3
    assert captured["url"] == "https://api.openai.com/v1/chat/completions"
    assert captured["timeout"] == 12
    assert captured["payload"]["temperature"] == 0.2
    assert not ({"tools", "tool_choice", "functions", "function_call"} & captured["payload"].keys())
    assert captured["headers"]["Authorization"] == "Bearer secret-key"


def test_sse_parser_and_provider_handle_partial_chunks():
    raw_chunks = [
        b'data: {"choices":[{"delta":{"content":"hel',
        b'lo"},"finish_reason":null}]}\n\n',
        b'data: {"choices":[{"delta":{"content":" world"},',
        b'"finish_reason":"stop"}],"usage":{"total_tokens":4}}\n',
        b'\ndata: [DONE]\n\n',
    ]
    captured = {}

    def open_url(request, timeout):
        captured["payload"] = json.loads(request.data.decode("utf-8"))
        return ChunkedResponse(raw_chunks)

    parser = SSEParser()
    assert parser.feed(b"data: one\n") == []
    assert parser.feed(b"\n") == ["one"]

    provider = OpenAICompatibleProvider(
        urlopen=open_url,
        url_policy=URLPolicy(resolver=_resolver_for("93.184.216.34"), environ={}),
    )
    events = list(provider.stream(
        runtime_config("openai-compatible"),
        ModelRequest(messages=[{"role": "user", "content": "hello"}], stream=True),
    ))

    assert [event.event_type for event in events] == [
        "start", "delta", "delta", "usage", "done"
    ]
    assert "".join(event.delta for event in events if event.event_type == "delta") == "hello world"
    assert next(event for event in events if event.event_type == "usage").usage == {"total_tokens": 4}
    assert captured["payload"]["stream"] is True
    assert not ({"tools", "tool_choice", "functions", "function_call"} & captured["payload"].keys())


def test_structured_output_validates_required_types_and_additional_properties():
    schema = {
        "type": "object",
        "required": ["status", "score"],
        "properties": {
            "status": {"type": "string"},
            "score": {"type": "number"},
        },
        "additionalProperties": False,
    }

    assert validate_structured_output('{"status":"ok","score":1.5}', schema) == {
        "status": "ok",
        "score": 1.5,
    }

    with pytest.raises(StructuredOutputValidationError, match="valid JSON"):
        validate_structured_output("not json", schema)
    with pytest.raises(StructuredOutputValidationError, match="required key"):
        validate_structured_output('{"status":"ok"}', schema)
    with pytest.raises(StructuredOutputValidationError, match="score"):
        validate_structured_output('{"status":"ok","score":"high"}', schema)
    with pytest.raises(StructuredOutputValidationError, match="additional property"):
        validate_structured_output('{"status":"ok","score":1,"extra":true}', schema)


def test_gateway_tracks_success_failure_and_retries_bounded_transport_errors():
    success_provider = RecordingProvider(response=ModelResponse(
        content='{"status":"ok"}',
        provider_key="recording",
        model_name="test-model",
        finish_reason="stop",
        usage={"prompt_tokens": 2, "completion_tokens": 1, "total_tokens": 3},
    ))
    registry = ProviderRegistry()
    registry.register(success_provider)
    tracker = UsageTracker()
    gateway = ModelGateway(
        StaticConfigRepository(runtime_config()),
        registry,
        usage_tracker=tracker,
        max_retries=1,
        sleep=lambda _: None,
    )

    response = gateway.complete(ModelRequest(
        messages=[{"role": "user", "content": "hello"}],
        response_schema={
            "type": "object",
            "required": ["status"],
            "properties": {"status": {"type": "string"}},
        },
    ), user_id=1)

    assert response.raw_metadata["structured"] == {"status": "ok"}
    assert tracker.records[-1]["success"] is True
    assert tracker.records[-1]["total_tokens"] == 3

    failing_provider = RecordingProvider(error=ProviderTransportError("temporary", retryable=True))
    failing_registry = ProviderRegistry()
    failing_registry.register(failing_provider)
    failing_tracker = UsageTracker()
    failing_gateway = ModelGateway(
        StaticConfigRepository(runtime_config()),
        failing_registry,
        usage_tracker=failing_tracker,
        max_retries=1,
        sleep=lambda _: None,
    )

    with pytest.raises(ProviderTransportError, match="temporary"):
        failing_gateway.complete(
            ModelRequest(messages=[{"role": "user", "content": "hello"}]),
            user_id=1,
        )

    assert failing_provider.complete_calls == 2
    assert failing_tracker.records[-1]["success"] is False
    assert "secret-key" not in failing_tracker.records[-1]["error"]


def test_gateway_stream_validates_structured_content_before_done():
    provider = RecordingProvider(stream_events=[
        ModelStreamEvent("start"),
        ModelStreamEvent("delta", delta='{"status":"ok"}'),
        ModelStreamEvent("usage", usage={"total_tokens": 2}),
        ModelStreamEvent("done", finish_reason="stop"),
    ])
    registry = ProviderRegistry()
    registry.register(provider)
    tracker = UsageTracker()
    gateway = ModelGateway(
        StaticConfigRepository(runtime_config()),
        registry,
        usage_tracker=tracker,
    )

    events = list(gateway.stream(ModelRequest(
        messages=[{"role": "user", "content": "hello"}],
        stream=True,
        response_schema={
            "type": "object",
            "required": ["status"],
            "properties": {"status": {"type": "string"}},
        },
    ), user_id=1))

    assert events[-1].event_type == "done"
    assert tracker.records[-1]["success"] is True


def test_config_repository_encrypts_dtos_enforces_ownership_and_single_default(fresh_db):
    repository = ConfigRepository(fresh_db)
    user_one = fresh_db.fetch_one("SELECT id FROM users ORDER BY id LIMIT 1")["id"]
    user_two = fresh_db.insert("users", {
        "username": "task4-user",
        "password_hash": "hash",
        "role": "user",
        "status": "active",
    })

    first = repository.create(user_one, {
        "config_name": "primary",
        "provider_key": "openai",
        "base_url": "https://models.example/v1/",
        "model_name": "model-a",
        "api_key": "first-secret",
        "options": {"temperature": 0.1},
        "is_default": True,
    })
    second = repository.create(user_one, {
        "config_name": "secondary",
        "provider_key": "ollama",
        "base_url": "http://localhost:11434/v1",
        "model_name": "qwen3",
        "is_default": True,
    })

    listed = repository.list(user_one)
    assert [item["config_name"] for item in listed] == ["primary", "secondary"]
    assert [item["is_default"] for item in listed] == [False, True]
    assert all("api_key" not in item and "api_key_ciphertext" not in item for item in listed)
    assert first["has_api_key"] is True
    assert second["has_api_key"] is False
    stored = fresh_db.fetch_one("SELECT * FROM model_configs WHERE id = ?", (first["id"],))
    assert stored["api_key_ciphertext"] != "first-secret"
    assert stored["api_key_ciphertext"].startswith("fernet:v1:")

    runtime = repository.resolve_runtime(user_one, first["id"])
    assert runtime["api_key"] == "first-secret"
    assert runtime["base_url"] == "https://models.example/v1"
    with pytest.raises(ConfigAccessError):
        repository.resolve_runtime(user_two, first["id"])

    repository.update(first["id"], user_one, {
        "model_name": "model-b",
        "is_enabled": False,
    })
    with pytest.raises(ConfigAccessError, match="enabled"):
        repository.resolve_runtime(user_one, first["id"])


def test_config_repository_rejects_custom_codebuddy_endpoint_and_stores_default_marker(fresh_db):
    repository = ConfigRepository(fresh_db)
    user_id = fresh_db.fetch_one("SELECT id FROM users ORDER BY id LIMIT 1")["id"]

    with pytest.raises(ValueError, match="custom base_url"):
        repository.create(user_id, {
            "config_name": "unsafe-codebuddy",
            "provider_key": "codebuddy",
            "base_url": "http://93.184.216.34/v1",
            "model_name": "codebuddy-model",
        })

    created = repository.create(user_id, {
        "config_name": "default-codebuddy",
        "provider_key": "codebuddy",
        "base_url": "",
        "model_name": "codebuddy-model",
    })

    assert created["base_url"] == ""


@pytest.mark.parametrize("options", [
    {"api_key": "plaintext-secret"},
    {"extra_body": {"tools": [{"type": "function"}]}},
    {"metadata": {"session_id": "agent-session"}},
    {"stop": ["ok", {"system_prompt": "hidden"}]},
])
def test_config_repository_recursively_rejects_secret_tool_and_agent_options(
    fresh_db, options
):
    repository = ConfigRepository(fresh_db)
    user_id = fresh_db.fetch_one("SELECT id FROM users ORDER BY id LIMIT 1")["id"]

    with pytest.raises(ValueError):
        repository.create(user_id, {
            "config_name": "unsafe",
            "provider_key": "openai",
            "base_url": "https://models.example/v1",
            "model_name": "model-a",
            "options": options,
        })

    assert fresh_db.fetch_one(
        "SELECT id FROM model_configs WHERE config_name = 'unsafe'"
    ) is None


def test_safe_dto_drops_invalid_persisted_options(fresh_db):
    user_id = fresh_db.fetch_one("SELECT id FROM users ORDER BY id LIMIT 1")["id"]
    config_id = fresh_db.insert("model_configs", {
        "user_id": user_id,
        "config_name": "persisted-unsafe",
        "provider_key": "openai",
        "base_url": "https://models.example/v1",
        "model_name": "model-a",
        "options_json": json.dumps({"extra_body": {"tools": []}}),
        "is_default": 0,
        "is_enabled": 1,
    })

    dto = ConfigRepository(fresh_db).list(user_id)[0]

    assert dto["id"] == config_id
    assert dto["options"] == {}


def test_provider_revalidates_options_before_serialization():
    opened = []
    provider = OpenAICompatibleProvider(urlopen=lambda *args, **kwargs: opened.append(args))
    config = runtime_config("openai-compatible")
    config["options"] = {"extra_body": {"tools": [{"type": "function"}]}}

    with pytest.raises(ValueError):
        provider.complete(
            config,
            ModelRequest(messages=[{"role": "user", "content": "hello"}]),
        )

    assert opened == []


def test_model_client_and_legacy_adapters_never_forward_tools():
    provider = RecordingProvider()
    registry = ProviderRegistry()
    registry.register(provider)
    gateway = ModelGateway(StaticConfigRepository(runtime_config()), registry)
    client = ModelClient(runtime_config(), gateway=gateway)

    with pytest.raises(ValueError, match="does not execute tools"):
        client.complete(
            messages=[{"role": "user", "content": "hello"}],
            tools=[],
        )
    assert provider.complete_calls == 0

    class AsyncFakeModelClient:
        def __init__(self):
            self.calls = 0

        async def complete_async(self, **kwargs):
            self.calls += 1
            return ModelResponse(
                content="ok",
                provider_key="recording",
                model_name="test-model",
                finish_reason="stop",
            )

        async def stream_async(self, **kwargs):
            self.calls += 1
            yield ModelStreamEvent("delta", delta="ok")
            yield ModelStreamEvent("done", finish_reason="stop")

    fallback_client = AsyncFakeModelClient()
    fallback = FallbackAgent(AgentConfig(), model_client=fallback_client)
    asyncio.run(fallback.initialize())
    with pytest.raises(ValueError, match="does not execute tools"):
        asyncio.run(fallback.send_message("hello", tools=[]))
    assert fallback_client.calls == 0

    codebuddy_client = AsyncFakeModelClient()
    codebuddy = CodeBuddyAgent(AgentConfig(provider="codebuddy"), model_client=codebuddy_client)
    asyncio.run(codebuddy.initialize())
    result = asyncio.run(codebuddy.send_message("hello", tools=[]))
    assert result.finish_reason == "error"
    assert codebuddy_client.calls == 0


def test_model_client_async_stream_finishes_without_stop_iteration_leak():
    provider = RecordingProvider(stream_events=[
        ModelStreamEvent("start"),
        ModelStreamEvent("delta", delta="hello"),
        ModelStreamEvent("done", finish_reason="stop"),
    ])
    registry = ProviderRegistry()
    registry.register(provider)
    client = ModelClient(
        runtime_config(),
        gateway=ModelGateway(StaticConfigRepository(runtime_config()), registry),
    )

    async def collect_events():
        return [
            event
            async for event in client.stream_async(
                messages=[{"role": "user", "content": "hello"}],
            )
        ]

    events = asyncio.run(collect_events())
    assert [event.event_type for event in events] == ["start", "delta", "done"]


def test_openai_stream_delays_done_until_post_finish_usage_and_requests_sse():
    captured = {}
    raw_chunks = [
        b'data: {"choices":[{"delta":{"content":"ok"},"finish_reason":"stop"}]}\n\n',
        b'data: {"choices":[],"usage":{"prompt_tokens":2,"completion_tokens":1,"total_tokens":3}}\n\n',
        b'data: [DONE]\n\n',
    ]

    def open_url(request, timeout):
        captured["accept"] = dict(request.header_items())["Accept"]
        return ChunkedResponse(raw_chunks)

    events = list(OpenAICompatibleProvider(
        urlopen=open_url,
        url_policy=URLPolicy(resolver=_resolver_for("93.184.216.34"), environ={}),
    ).stream(
        runtime_config("openai-compatible"),
        ModelRequest(messages=[{"role": "user", "content": "hello"}], stream=True),
    ))

    assert [event.event_type for event in events] == ["start", "delta", "usage", "done"]
    assert events[-1].finish_reason == "stop"
    assert captured["accept"] == "text/event-stream"


def test_gateway_stream_retries_before_delta_without_duplicate_start():
    class RetryProvider(RecordingProvider):
        def stream(self, config, request):
            self.stream_calls += 1
            if self.stream_calls == 1:
                raise ProviderTransportError("temporary", retryable=True)
            yield ModelStreamEvent("start")
            yield ModelStreamEvent("delta", delta="ok")
            yield ModelStreamEvent("done", finish_reason="stop")

    provider = RetryProvider()
    registry = ProviderRegistry()
    registry.register(provider)
    gateway = ModelGateway(
        StaticConfigRepository(runtime_config()),
        registry,
        max_retries=1,
        sleep=lambda _: None,
    )

    events = list(gateway.stream(
        ModelRequest(messages=[{"role": "user", "content": "hello"}], stream=True),
        user_id=1,
    ))

    assert provider.stream_calls == 2
    assert [event.event_type for event in events] == ["start", "delta", "done"]


def test_gateway_stream_sanitizes_provider_error_event_and_records_failure():
    provider = RecordingProvider(stream_events=[
        ModelStreamEvent("start"),
        ModelStreamEvent("error", error="bad secret-key response"),
    ])
    registry = ProviderRegistry()
    registry.register(provider)
    tracker = UsageTracker()
    gateway = ModelGateway(
        StaticConfigRepository(runtime_config()),
        registry,
        usage_tracker=tracker,
    )

    events = list(gateway.stream(
        ModelRequest(messages=[{"role": "user", "content": "hello"}], stream=True),
        user_id=1,
    ))

    assert [event.event_type for event in events] == ["start", "error"]
    assert "secret-key" not in events[-1].error
    assert "secret-key" not in tracker.records[-1]["error"]
    assert tracker.records[-1]["success"] is False


def test_gateway_stream_cancellation_closes_provider_and_records_failure():
    state = {"closed": False}

    class CancellableProvider(RecordingProvider):
        def stream(self, config, request):
            self.stream_calls += 1
            try:
                yield ModelStreamEvent("start")
                yield ModelStreamEvent("delta", delta="first")
                yield ModelStreamEvent("delta", delta="second")
            finally:
                state["closed"] = True

    provider = CancellableProvider()
    registry = ProviderRegistry()
    registry.register(provider)
    tracker = UsageTracker()
    gateway = ModelGateway(
        StaticConfigRepository(runtime_config()),
        registry,
        usage_tracker=tracker,
    )
    iterator = gateway.stream(
        ModelRequest(messages=[{"role": "user", "content": "hello"}], stream=True),
        user_id=1,
    )

    assert next(iterator).event_type == "start"
    assert next(iterator).delta == "first"
    iterator.close()

    assert state["closed"] is True
    assert tracker.records[-1]["success"] is False
    assert "cancel" in tracker.records[-1]["error"].lower()


def test_model_client_async_stream_closes_sync_iterator_on_cancellation():
    state = {"closed": False}

    class ClosingGateway:
        provider_registry = None

        @staticmethod
        def stream_with_config(request, config):
            try:
                yield ModelStreamEvent("delta", delta="one")
                yield ModelStreamEvent("delta", delta="two")
            finally:
                state["closed"] = True

    client = ModelClient(runtime_config(), gateway=ClosingGateway())

    async def consume_one():
        stream = client.stream_async(messages=[{"role": "user", "content": "hello"}])
        assert (await anext(stream)).delta == "one"
        await stream.aclose()

    asyncio.run(consume_one())
    assert state["closed"] is True


def _resolver_for(address):
    family = socket.AF_INET6 if ":" in address else socket.AF_INET
    return lambda host, port, type=0: [
        (family, socket.SOCK_STREAM, 6, "", (address, port or 443))
    ]


def test_url_policy_allows_public_and_rejects_private_link_local_and_loopback():
    assert URLPolicy(resolver=_resolver_for("93.184.216.34"), environ={}).validate_outbound(
        "https://api.openai.com/v1", "openai-compatible"
    ) == "https://api.openai.com/v1"

    for address in ("10.1.2.3", "169.254.169.254", "127.0.0.1"):
        with pytest.raises(URLPolicyError):
            URLPolicy(resolver=_resolver_for(address), environ={}).validate_outbound(
                "https://api.openai.com/v1", "openai-compatible"
            )


def test_url_policy_permits_only_explicit_ollama_and_allowlisted_internal_hosts():
    ollama_policy = URLPolicy(
        resolver=_resolver_for("127.0.0.1"),
        environ={"MODEL_GATEWAY_ALLOW_LOCAL_OLLAMA": "true"},
    )
    assert ollama_policy.validate_outbound(
        "http://localhost:11434/v1", "ollama"
    ) == "http://localhost:11434/v1"
    with pytest.raises(URLPolicyError):
        ollama_policy.validate_outbound(
            "http://localhost:11434/v1", "openai-compatible"
        )

    internal_policy = URLPolicy(
        resolver=_resolver_for("10.2.3.4"),
        environ={"MODEL_GATEWAY_ALLOWED_HOSTS": "gateway.internal"},
    )
    assert internal_policy.validate_outbound(
        "https://gateway.internal/v1", "openai-compatible"
    ) == "https://gateway.internal/v1"

    wildcard_policy = URLPolicy(
        resolver=_resolver_for("10.2.3.4"),
        environ={"MODEL_GATEWAY_ALLOWED_HOSTS": "*.internal"},
    )
    with pytest.raises(URLPolicyError, match="trusted"):
        wildcard_policy.validate_outbound(
            "https://gateway.internal/v1", "openai-compatible"
        )


def test_url_policy_denies_attacker_controlled_rebinding_host_before_dns_or_transport():
    resolutions = []
    opened = []

    def rebinding_resolver(host, port, type=0):
        address = "93.184.216.34" if not resolutions else "127.0.0.1"
        resolutions.append(address)
        return _resolver_for(address)(host, port, type=type)

    provider = OpenAICompatibleProvider(
        urlopen=lambda *args, **kwargs: opened.append(args),
        url_policy=URLPolicy(resolver=rebinding_resolver, environ={}),
    )
    config = runtime_config("openai-compatible")
    config["base_url"] = "https://attacker-controlled.example/v1"

    with pytest.raises(URLPolicyError, match="trusted"):
        provider.complete(
            config,
            ModelRequest(messages=[{"role": "user", "content": "hello"}]),
        )

    assert resolutions == []
    assert opened == []


def test_provider_revalidates_ssrf_policy_before_opening_transport():
    opened = []
    provider = OpenAICompatibleProvider(
        urlopen=lambda *args, **kwargs: opened.append(args),
        url_policy=URLPolicy(resolver=_resolver_for("127.0.0.1"), environ={}),
    )
    config = runtime_config("openai-compatible")
    config["base_url"] = "http://blocked.example/v1"

    with pytest.raises(URLPolicyError):
        provider.complete(
            config,
            ModelRequest(messages=[{"role": "user", "content": "hello"}]),
        )

    assert opened == []


@pytest.mark.parametrize("operation", ["complete", "stream", "test_connection"])
def test_openai_compatible_transport_rejects_redirects_without_second_target(operation):
    targets = []

    class RedirectingHandler(urllib.request.BaseHandler):
        handler_order = 100

        def http_open(self, request):
            targets.append(request.full_url)
            headers = Message()
            headers["Location"] = "http://127.0.0.1/private"
            response = urllib.response.addinfourl(
                BytesIO(b""),
                headers,
                request.full_url,
                code=302,
            )
            response.msg = "Found"
            return response

    provider = OpenAICompatibleProvider(
        url_policy=URLPolicy(resolver=_resolver_for("93.184.216.34"), environ={}),
    )
    default_opener = provider._urlopen.__self__
    redirect_handlers = [
        handler
        for handler in default_opener.handlers
        if isinstance(handler, urllib.request.HTTPRedirectHandler)
    ]
    assert redirect_handlers
    provider._urlopen = urllib.request.build_opener(
        RedirectingHandler(),
        *redirect_handlers,
    ).open
    config = runtime_config("openai-compatible")
    config["base_url"] = "http://93.184.216.34/v1"
    request = ModelRequest(messages=[{"role": "user", "content": "hello"}], stream=True)

    with pytest.raises(ProviderTransportError, match="HTTP error 302"):
        if operation == "complete":
            provider.complete(config, request)
        elif operation == "stream":
            list(provider.stream(config, request))
        else:
            provider.test_connection(config)

    assert targets == ["http://93.184.216.34/v1/chat/completions"]


def test_codebuddy_connection_test_performs_text_probe_and_propagates_failure():
    calls = []

    class Client:
        def __init__(self, **kwargs):
            pass

        def chat(self, payload):
            calls.append(payload)
            return {
                "choices": [{
                    "message": {"content": "OK"},
                    "finish_reason": "stop",
                }]
            }

    sdk = type("SDK", (), {"Client": Client})
    provider = CodeBuddyProvider(
        sdk_loader=lambda: sdk,
        url_policy=URLPolicy(resolver=_resolver_for("93.184.216.34"), environ={}),
    )
    result = provider.test_connection(runtime_config("codebuddy"))

    assert result["ok"] is True
    assert calls and calls[0]["messages"][0]["content"] == "ping"

    class FailingClient(Client):
        def chat(self, payload):
            raise RuntimeError("invalid credential secret-key")

    failing_sdk = type("SDK", (), {"Client": FailingClient})
    with pytest.raises(ProviderTransportError, match="CodeBuddy SDK request failed") as exc_info:
        CodeBuddyProvider(
            sdk_loader=lambda: failing_sdk,
            url_policy=URLPolicy(resolver=_resolver_for("93.184.216.34"), environ={}),
        ).test_connection(runtime_config("codebuddy"))

    assert "secret-key" not in str(exc_info.value)
    assert exc_info.value.__cause__ is None


def test_codebuddy_custom_base_url_never_reaches_sdk_client_construction():
    constructor_kwargs = []

    class Client:
        def __init__(self, **kwargs):
            constructor_kwargs.append(kwargs)

        def chat(self, payload):
            return {
                "choices": [{
                    "message": {"content": "OK"},
                    "finish_reason": "stop",
                }]
            }

    config = runtime_config("codebuddy")
    config["base_url"] = "http://93.184.216.34/v1"

    response = CodeBuddyProvider(
        sdk_loader=lambda: type("SDK", (), {"Client": Client}),
    ).complete(
        config,
        ModelRequest(messages=[{"role": "user", "content": "hello"}]),
    )

    assert response.content == "OK"
    assert constructor_kwargs
    assert "base_url" not in constructor_kwargs[0]


@pytest.mark.parametrize("operation", ["complete", "test_connection"])
def test_codebuddy_complete_and_connection_test_honor_timeout_seconds(operation):
    class HungClient:
        def __init__(self, **kwargs):
            pass

        def chat(self, payload):
            time.sleep(0.2)
            return {
                "choices": [{
                    "message": {"content": "late"},
                    "finish_reason": "stop",
                }]
            }

    provider = CodeBuddyProvider(sdk_loader=lambda: type("SDK", (), {"Client": HungClient}))
    config = runtime_config("codebuddy")
    config["base_url"] = ""
    config["options"]["timeout_seconds"] = 0.01
    request = ModelRequest(messages=[{"role": "user", "content": "hello"}])

    started_at = time.monotonic()
    with pytest.raises(ProviderTransportError, match="timed out"):
        if operation == "complete":
            provider.complete(config, request)
        else:
            provider.test_connection(config)

    assert time.monotonic() - started_at < 0.15


def test_codebuddy_stream_uses_bounded_complete_response_without_native_streaming():
    usage = {"prompt_tokens": 2, "completion_tokens": 1, "total_tokens": 3}
    calls = []

    class Client:
        def __init__(self, **kwargs):
            pass

        def chat(self, payload):
            calls.append(payload)
            return {
                "choices": [{
                    "message": {"content": "OK"},
                    "finish_reason": "stop",
                }],
                "usage": usage,
            }

        def chat_stream(self, payload):
            raise AssertionError("native CodeBuddy streaming must not be used")

    provider = CodeBuddyProvider(sdk_loader=lambda: type("SDK", (), {"Client": Client}))
    config = runtime_config("codebuddy")
    config["base_url"] = ""

    events = list(provider.stream(
        config,
        ModelRequest(messages=[{"role": "user", "content": "hello"}], stream=True),
    ))

    assert [event.event_type for event in events] == ["start", "delta", "usage", "done"]
    assert events[-2].usage == usage
    assert events[-1].finish_reason == "stop"
    assert calls and calls[0]["stream"] is False


def test_codebuddy_repeated_timeouts_hold_capacity_and_reject_without_new_threads():
    release = threading.Event()
    all_started = threading.Event()
    all_finished = threading.Event()
    state_lock = threading.Lock()
    state = {"started": 0, "finished": 0}
    created_threads = []
    original_thread = threading.Thread

    def thread_factory(*args, **kwargs):
        created_threads.append(kwargs.get("name"))
        return original_thread(*args, **kwargs)

    class HungClient:
        def __init__(self, **kwargs):
            pass

        def chat(self, payload):
            with state_lock:
                state["started"] += 1
                if state["started"] == CodeBuddyProvider.MAX_BACKGROUND_WORKERS:
                    all_started.set()
            release.wait(1)
            with state_lock:
                state["finished"] += 1
                if state["finished"] == CodeBuddyProvider.MAX_BACKGROUND_WORKERS:
                    all_finished.set()
            return {
                "choices": [{
                    "message": {"content": "done"},
                    "finish_reason": "stop",
                }]
            }

    provider = CodeBuddyProvider(
        sdk_loader=lambda: type("SDK", (), {"Client": HungClient}),
        thread_factory=thread_factory,
    )
    config = runtime_config("codebuddy")
    config["base_url"] = ""
    config["options"]["timeout_seconds"] = 0.01
    request = ModelRequest(messages=[{"role": "user", "content": "hello"}])

    try:
        for _ in range(CodeBuddyProvider.MAX_BACKGROUND_WORKERS):
            with pytest.raises(ProviderTransportError, match="timed out"):
                provider.complete(config, request)

        assert all_started.wait(0.1)
        started_at = time.monotonic()
        with pytest.raises(ProviderTransportError, match="capacity exhausted"):
            provider.complete(config, request)
        assert time.monotonic() - started_at < 0.05
        assert len(created_threads) == CodeBuddyProvider.MAX_BACKGROUND_WORKERS
    finally:
        release.set()

    assert all_finished.wait(0.2)


def test_codebuddy_stream_runs_inside_bounded_worker_timeout():
    release = threading.Event()
    started = threading.Event()
    finished = threading.Event()
    created_threads = []
    native_stream_calls = []
    original_thread = threading.Thread

    def thread_factory(*args, **kwargs):
        created_threads.append(kwargs.get("name"))
        return original_thread(*args, **kwargs)

    class HungStreamClient:
        def __init__(self, **kwargs):
            pass

        def chat(self, payload):
            started.set()
            release.wait(1)
            finished.set()
            return {
                "choices": [{
                    "message": {"content": "late"},
                    "finish_reason": "stop",
                }]
            }

        def chat_stream(self, payload):
            native_stream_calls.append(payload)
            raise AssertionError("native CodeBuddy streaming must not be used")

    provider = CodeBuddyProvider(
        sdk_loader=lambda: type("SDK", (), {"Client": HungStreamClient}),
        thread_factory=thread_factory,
    )
    config = runtime_config("codebuddy")
    config["base_url"] = ""
    config["options"]["timeout_seconds"] = 0.01

    stream = provider.stream(
        config,
        ModelRequest(messages=[{"role": "user", "content": "hello"}], stream=True),
    )
    assert next(stream).event_type == "start"
    try:
        with pytest.raises(ProviderTransportError, match="timed out"):
            next(stream)
        assert started.wait(0.1)
        assert created_threads == ["codebuddy-model-call"]
        assert native_stream_calls == []
        time.sleep(0.03)
        assert native_stream_calls == []
    finally:
        release.set()

    assert finished.wait(0.2)
    assert native_stream_calls == []


def test_wrappers_use_explicit_injection_and_preserve_error_status():
    class FailingModelClient:
        async def complete_async(self, **kwargs):
            raise ProviderTransportError("model failed")

        async def stream_async(self, **kwargs):
            raise ProviderTransportError("stream failed")
            yield

        async def close(self):
            return None

    async def exercise(agent):
        await agent.initialize()
        response = await agent.send_message("hello")
        assert response.finish_reason == "error"
        assert agent.status.value == "error"
        with pytest.raises(ModelGatewayError, match="stream failed"):
            async for _ in agent.send_message_stream("hello again"):
                pass
        assert agent.status.value == "error"

    asyncio.run(exercise(CodeBuddyAgent(AgentConfig(provider="codebuddy"), FailingModelClient())))
    asyncio.run(exercise(FallbackAgent(AgentConfig(provider="openai"), FailingModelClient())))

    codebuddy_source = inspect.getsource(CodeBuddyAgent)
    fallback_source = inspect.getsource(FallbackAgent)
    assert "PYTEST_CURRENT_TEST" not in codebuddy_source
    assert "PYTEST_CURRENT_TEST" not in fallback_source


def test_agent_factory_injects_model_clients_without_owning_transport(monkeypatch):
    class FakeModelClient:
        async def complete_async(self, **kwargs):
            return ModelResponse(
                content="ok",
                provider_key="recording",
                model_name="test-model",
                finish_reason="stop",
            )

        async def stream_async(self, **kwargs):
            yield ModelStreamEvent("done", finish_reason="stop")

        async def close(self):
            return None

    fake_client = FakeModelClient()
    monkeypatch.setattr(AgentSDKConfig, "get_config", lambda user_id: {
        "provider": "openai",
        "model": "test-model",
        "api_key": "test-key",
        "base_url": "https://models.example/v1",
    })
    factory = AgentFactory(model_client_factory=lambda config: fake_client)

    agent = asyncio.run(factory.create_agent(user_id=1, agent_type="fallback"))

    assert agent._model_client is fake_client
    asyncio.run(agent.close())


def test_compatibility_sources_have_no_independent_chat_completion_transport():
    ai_chat_source = (ROOT / "api" / "ai_chat.py").read_text(encoding="utf-8")
    llm_source = (ROOT / "backend" / "agent" / "llm_client.py").read_text(encoding="utf-8")
    fallback_source = (ROOT / "services" / "agents" / "fallback_agent.py").read_text(encoding="utf-8")

    assert "/chat/completions" not in ai_chat_source
    assert "/chat/completions" not in llm_source
    assert "/chat/completions" not in fallback_source
    assert "urllib.request.urlopen" not in llm_source
    assert "ModelClient" in llm_source
    assert "ModelClient" in fallback_source
    assert "ModelClient" in inspect.getsource(CodeBuddyAgent)
