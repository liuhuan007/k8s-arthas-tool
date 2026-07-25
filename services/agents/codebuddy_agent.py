#!/usr/bin/env python3
"""CodeBuddy provider adapter backed by Model Gateway."""

from typing import Any, AsyncGenerator, Dict, List, Optional

from services.agent_interface import (
    AgentCapability,
    AgentConfig,
    AgentConnectionError,
    AgentInterface,
    AgentResponse,
    AgentStatus,
)
from services.model_gateway import ModelClient, ModelGatewayError


class CodeBuddyAgent(AgentInterface):
    """Stateless provider compatibility wrapper; never executes tools."""

    def __init__(self, config: AgentConfig, model_client=None):
        super().__init__(config)
        self._provided_model_client = model_client
        self._model_client = None

    def get_capabilities(self) -> List[AgentCapability]:
        return [
            AgentCapability.TEXT_GENERATION,
            AgentCapability.CODE_GENERATION,
            AgentCapability.ANALYSIS,
        ]

    async def initialize(self) -> bool:
        self._model_client = self._provided_model_client or self._build_model_client()
        self._update_status(AgentStatus.IDLE)
        return True

    async def send_message(
        self,
        message: str,
        context: Optional[Dict[str, Any]] = None,
        tools: Optional[List[Dict[str, Any]]] = None,
    ) -> AgentResponse:
        if self._model_client is None:
            raise AgentConnectionError("Provider adapter not initialized")
        if tools is not None:
            return AgentResponse(
                content="Model Gateway does not execute tools",
                finish_reason="error",
            )

        self._update_status(AgentStatus.THINKING)
        try:
            response = await self._model_client.complete_async(
                messages=[{"role": "user", "content": message}],
                metadata=self._metadata(context),
            )
        except Exception as exc:
            self._update_status(AgentStatus.ERROR)
            return AgentResponse(
                content=f"[CodeBuddy unavailable] {exc}",
                finish_reason="error",
            )
        self._update_status(AgentStatus.IDLE)
        return AgentResponse(
            content=response.content,
            finish_reason=response.finish_reason or "stop",
            usage=response.usage,
            metadata={"provider_key": response.provider_key},
        )

    async def send_message_stream(
        self,
        message: str,
        context: Optional[Dict[str, Any]] = None,
        tools: Optional[List[Dict[str, Any]]] = None,
    ) -> AsyncGenerator[str, None]:
        if self._model_client is None:
            raise AgentConnectionError("Provider adapter not initialized")
        if tools is not None:
            raise ValueError("Model Gateway does not execute tools")

        self._update_status(AgentStatus.THINKING)
        try:
            async for event in self._model_client.stream_async(
                messages=[{"role": "user", "content": message}],
                metadata=self._metadata(context),
            ):
                if event.event_type == "delta":
                    yield event.delta
                elif event.event_type == "error":
                    raise ModelGatewayError(event.error or "CodeBuddy stream failed")
        except Exception:
            self._update_status(AgentStatus.ERROR)
            raise
        self._update_status(AgentStatus.IDLE)

    async def close(self) -> bool:
        if self._model_client and hasattr(self._model_client, "close"):
            await self._model_client.close()
        self._model_client = None
        self._update_status(AgentStatus.DISCONNECTED)
        return True

    def _build_model_client(self):
        return ModelClient(
            {
                "provider_key": "codebuddy",
                "model_name": self._config.model,
                "api_key": self._config.api_key,
                "base_url": self._config.base_url,
                "options": {
                    "temperature": self._config.temperature,
                    "max_tokens": self._config.max_tokens,
                    "timeout_seconds": self._config.timeout_seconds,
                },
            }
        )

    @staticmethod
    def _metadata(context: Optional[Dict[str, Any]]) -> dict:
        if not context:
            return {}
        return {"user_id": context.get("user_id")}
