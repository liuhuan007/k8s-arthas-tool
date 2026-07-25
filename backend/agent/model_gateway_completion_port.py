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
