"""Configured text-only client over Model Gateway."""

import asyncio

from services.model_gateway.contracts import ModelRequest


def _next_event(iterator):
    try:
        return True, next(iterator)
    except StopIteration:
        return False, None


class ModelClient:
    def __init__(self, runtime_config: dict, gateway=None):
        if gateway is None:
            from services.model_gateway import get_model_gateway
            gateway = get_model_gateway()
        self.runtime_config = dict(runtime_config)
        self.gateway = gateway

    def complete(
        self,
        messages: list[dict],
        *,
        response_schema: dict | None = None,
        tools: list[dict] | None = None,
        metadata: dict | None = None,
    ):
        request = ModelRequest(
            messages=messages,
            response_schema=response_schema,
            tools=tools,
            metadata=metadata or {},
        )
        return self.gateway.complete_with_config(request, self.runtime_config)

    def stream(
        self,
        messages: list[dict],
        *,
        response_schema: dict | None = None,
        tools: list[dict] | None = None,
        metadata: dict | None = None,
    ):
        request = ModelRequest(
            messages=messages,
            response_schema=response_schema,
            stream=True,
            tools=tools,
            metadata=metadata or {},
        )
        return self.gateway.stream_with_config(request, self.runtime_config)

    async def complete_async(self, **kwargs):
        return await asyncio.to_thread(self.complete, **kwargs)

    async def stream_async(self, **kwargs):
        iterator = self.stream(**kwargs)
        try:
            while True:
                has_event, event = await asyncio.to_thread(_next_event, iterator)
                if not has_event:
                    return
                yield event
        finally:
            close = getattr(iterator, "close", None)
            if close:
                await asyncio.to_thread(close)

    def test_connection(self) -> dict:
        provider = self.gateway.provider_registry.get(self.runtime_config.get("provider_key"))
        return provider.test_connection(self.runtime_config)

    async def close(self):
        return None
