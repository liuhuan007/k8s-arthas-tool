import asyncio
import os

import pytest

_AGENTSCOPE_RUNTIME_DIR = os.environ.get("AGENTSCOPE_RUNTIME_DIR")
_AGENTSCOPE_WHEEL_PATH = os.environ.get("AGENTSCOPE_WHEEL_PATH")
_AGENTSCOPE_VERIFIED_RUNTIME_PROVIDED = bool(
    _AGENTSCOPE_RUNTIME_DIR and _AGENTSCOPE_WHEEL_PATH
)
# AgentScope is an OPTIONAL, DEFERRED runtime (see docs/plans/11-intelligent-diagnosis-platform-roadmap.md,
# "Deferred" section). The tests below drive the REAL AgentScope runtime and require the verified wheel/runtime
# provided via AGENTSCOPE_RUNTIME_DIR / AGENTSCOPE_WHEEL_PATH. When absent, skipping them is EXPECTED and by
# design: a deferred feature gap, NOT a legacy bug.
_AGENTSCOPE_DEFERRED_REASON = (
    "AgentScope runtime is optional/deferred; the verified wheel/runtime was not provided "
    "(set AGENTSCOPE_RUNTIME_DIR and AGENTSCOPE_WHEEL_PATH). Skipped by design - not a legacy bug."
)

from backend.agent.model_gateway_completion_port import DefaultModelGatewayCompletionPort
from services.model_gateway.contracts import (
    ModelResponse,
    StructuredOutputValidationError,
)


EXPERT_OUTPUT_SCHEMA = {
    "type": "object",
    "required": ["status", "confidence"],
    "properties": {
        "status": {"type": "string"},
        "confidence": {"type": "integer"},
    },
    "additionalProperties": False,
}


class _Gateway:
    def __init__(self):
        self.calls = []

    def complete(self, request, user_id):
        self.calls.append((request, user_id))
        return ModelResponse(
            content=(
                '{"hypotheses":[],"observations":[],"inferences":[],'
                '"capability_requests":[],"unresolved_items":[],'
                '"confidence":50}'
            ),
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
        metadata={"purpose": "expert-analysis"},
    )

    request, user_id = gateway.calls[0]
    assert user_id == 42
    assert request.config_id == 7
    assert request.tools is None
    assert response.model_name == "fake-model"
    assert not hasattr(port, "gateway")
    assert not hasattr(port, "database")


class _PortReturningStructuredResult:
    def __init__(self, response=None):
        self.calls = []
        self.response = response if response is not None else ModelResponse(
            content='{"status":"ok","confidence":50}',
            provider_key="fake",
            model_name="fake-model",
            finish_reason="stop",
            usage={"input_tokens": 11, "output_tokens": 7},
            raw_metadata={"structured": {"status": "ok", "confidence": 50}},
        )

    def complete(self, **payload):
        self.calls.append(payload)
        return self.response


def _model(port, model_type):
    return model_type(
        completion_port=port,
        user_id=42,
        config_id=7,
        response_schema=EXPERT_OUTPUT_SCHEMA,
        metadata={"role_key": "jvm-diagnosis-role"},
    )


@pytest.mark.skipif(not _AGENTSCOPE_VERIFIED_RUNTIME_PROVIDED, reason=_AGENTSCOPE_DEFERRED_REASON)
def test_chat_model_maps_text_messages_and_structured_response(
    verified_agentscope_runtime,
):
    from agentscope.message import SystemMsg, UserMsg
    from agentscope.tool import ToolChoice
    from backend.agent.agentscope_chat_model import ModelGatewayChatModel

    async def exercise():
        port = _PortReturningStructuredResult()
        model = _model(port, ModelGatewayChatModel)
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


@pytest.mark.skipif(not _AGENTSCOPE_VERIFIED_RUNTIME_PROVIDED, reason=_AGENTSCOPE_DEFERRED_REASON)
def test_chat_model_rejects_non_text_or_empty_messages(verified_agentscope_runtime):
    from agentscope.message import (
        AssistantMsg,
        Base64Source,
        DataBlock,
        ToolCallBlock,
        UserMsg,
    )
    from backend.agent.agentscope_chat_model import ModelGatewayChatModel

    async def exercise():
        model = _model(_PortReturningStructuredResult(), ModelGatewayChatModel)
        with pytest.raises(ValueError, match="messages are required"):
            await model([])
        with pytest.raises(ValueError, match="text blocks only"):
            await model([
                UserMsg(
                    "user",
                    [
                        DataBlock(
                            source=Base64Source(
                                data="c2FmZQ==",
                                media_type="text/plain",
                            )
                        )
                    ],
                )
            ])
        with pytest.raises(ValueError, match="text blocks only"):
            await model([
                AssistantMsg(
                    "assistant",
                    [ToolCallBlock(id="unsafe", name="unsafe", input="{}")],
                )
            ])
        with pytest.raises(ValueError, match="message text is empty"):
            await model([UserMsg("user", "   ")])

    asyncio.run(exercise())


@pytest.mark.skipif(not _AGENTSCOPE_VERIFIED_RUNTIME_PROVIDED, reason=_AGENTSCOPE_DEFERRED_REASON)
def test_chat_model_rejects_invalid_gateway_response_and_schema_output(
    verified_agentscope_runtime,
):
    from agentscope.message import UserMsg
    from backend.agent.agentscope_chat_model import ModelGatewayChatModel

    async def exercise():
        invalid_type_model = _model(
            _PortReturningStructuredResult(response={}),
            ModelGatewayChatModel,
        )
        with pytest.raises(ValueError, match="invalid response"):
            await invalid_type_model([UserMsg("user", "safe")])

        missing_structured_model = _model(
            _PortReturningStructuredResult(
                response=ModelResponse(
                    content="not-json",
                    provider_key="fake",
                    model_name="fake-model",
                    finish_reason="stop",
                    raw_metadata={},
                )
            ),
            ModelGatewayChatModel,
        )
        with pytest.raises(StructuredOutputValidationError, match="structured metadata"):
            await missing_structured_model([UserMsg("user", "safe")])

        invalid_metadata_model = _model(
            _PortReturningStructuredResult(
                response=ModelResponse(
                    content='{"status":"ok","confidence":50}',
                    provider_key="fake",
                    model_name="fake-model",
                    finish_reason="stop",
                    raw_metadata={"structured": {"status": "ok", "confidence": "50"}},
                )
            ),
            ModelGatewayChatModel,
        )
        with pytest.raises(StructuredOutputValidationError, match="must be integer"):
            await invalid_metadata_model([UserMsg("user", "safe")])

    asyncio.run(exercise())


@pytest.mark.parametrize(
    "raw_metadata",
    [
        None,
        [],
        "metadata",
        {},
        {"structured": None},
        {"structured": []},
        {"structured": "not-an-object"},
    ],
)
@pytest.mark.skipif(not _AGENTSCOPE_VERIFIED_RUNTIME_PROVIDED, reason=_AGENTSCOPE_DEFERRED_REASON)
def test_chat_model_rejects_invalid_structured_metadata_even_with_valid_content(
    verified_agentscope_runtime,
    raw_metadata,
):
    from agentscope.message import UserMsg
    from backend.agent.agentscope_chat_model import ModelGatewayChatModel

    response = ModelResponse(
        content='{"status":"ok","confidence":50}',
        provider_key="fake",
        model_name="fake-model",
        finish_reason="stop",
        raw_metadata=raw_metadata,
    )

    async def exercise():
        model = _model(
            _PortReturningStructuredResult(response=response),
            ModelGatewayChatModel,
        )
        with pytest.raises(StructuredOutputValidationError, match="structured metadata"):
            await model([UserMsg("user", "safe")])

    asyncio.run(exercise())


@pytest.mark.parametrize(
    "usage",
    [
        "invalid",
        {"input_tokens": -1},
        {"input_tokens": True},
        {"output_tokens": "7"},
    ],
)
@pytest.mark.skipif(not _AGENTSCOPE_VERIFIED_RUNTIME_PROVIDED, reason=_AGENTSCOPE_DEFERRED_REASON)
def test_chat_model_rejects_invalid_usage(verified_agentscope_runtime, usage):
    from agentscope.message import UserMsg
    from backend.agent.agentscope_chat_model import ModelGatewayChatModel

    response = ModelResponse(
        content='{"status":"ok","confidence":50}',
        provider_key="fake",
        model_name="fake-model",
        finish_reason="stop",
        usage=usage,
        raw_metadata={"structured": {"status": "ok", "confidence": 50}},
    )

    async def exercise():
        model = _model(
            _PortReturningStructuredResult(response=response),
            ModelGatewayChatModel,
        )
        with pytest.raises(ValueError, match="usage"):
            await model([UserMsg("user", "safe")])

    asyncio.run(exercise())
