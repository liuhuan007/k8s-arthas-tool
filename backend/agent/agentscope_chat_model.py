from __future__ import annotations

import asyncio
import json

from pydantic import BaseModel

from agentscope.credential import CredentialBase
from agentscope.message import TextBlock
from agentscope.model import ChatModelBase, ChatResponse, ChatUsage

from backend.agent.model_gateway_completion_port import ModelGatewayCompletionPort
from services.model_gateway.contracts import ModelResponse, StructuredOutputValidationError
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
        raw_metadata = response.raw_metadata
        if not isinstance(raw_metadata, dict):
            raise StructuredOutputValidationError(
                "Model Gateway structured metadata must be an object"
            )
        structured_metadata = raw_metadata.get("structured")
        if not isinstance(structured_metadata, dict):
            raise StructuredOutputValidationError(
                "Model Gateway structured metadata must be an object"
            )
        raw_structured = json.dumps(structured_metadata, ensure_ascii=False)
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
                raise ValueError(
                    "Model Gateway usage tokens must be non-negative integers"
                )
            return raw

        return ChatUsage(
            input_tokens=token_count("input_tokens", "prompt_tokens"),
            output_tokens=token_count("output_tokens", "completion_tokens"),
            time=0.0,
        )
