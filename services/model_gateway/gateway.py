"""Model Gateway orchestration for config, providers, retries, and usage."""

import time

from services.model_gateway.contracts import (
    ModelRequest,
    ModelStreamEvent,
    ProviderTransportError,
)
from services.model_gateway.structured_output import validate_structured_output
from services.model_gateway.usage_tracker import UsageTracker


class ModelGateway:
    def __init__(
        self,
        config_repository,
        provider_registry,
        usage_tracker=None,
        max_retries: int = 1,
        sleep=None,
    ):
        self.config_repository = config_repository
        self.provider_registry = provider_registry
        self.usage_tracker = usage_tracker or UsageTracker()
        self.max_retries = max(0, min(int(max_retries), 3))
        self._sleep = sleep or time.sleep

    def complete(self, request: ModelRequest, user_id: int):
        self._validate_boundary(request)
        config = self.config_repository.resolve_runtime(user_id, request.config_id)
        return self.complete_with_config(request, config, user_id=user_id)

    def complete_with_config(self, request: ModelRequest, config: dict, user_id: int | None = None):
        self._validate_boundary(request)
        provider = self.provider_registry.get(config.get("provider_key"))
        started_at = time.monotonic()
        last_error = None
        for attempt in range(self.max_retries + 1):
            try:
                response = provider.complete(config, request)
                if request.response_schema is not None:
                    structured = validate_structured_output(response.content, request.response_schema)
                    response.raw_metadata = dict(response.raw_metadata or {})
                    response.raw_metadata["structured"] = structured
                self._record_usage(
                    config,
                    user_id,
                    started_at,
                    True,
                    usage=response.usage,
                )
                return response
            except ProviderTransportError as exc:
                last_error = exc
                if not exc.retryable or attempt >= self.max_retries:
                    break
                self._sleep(min(0.1 * (2 ** attempt), 0.5))
            except Exception as exc:
                self._record_usage(
                    config,
                    user_id,
                    started_at,
                    False,
                    error=self._safe_error(exc, config),
                )
                raise
        self._record_usage(
            config,
            user_id,
            started_at,
            False,
            error=self._safe_error(last_error, config),
        )
        raise last_error

    def stream(self, request: ModelRequest, user_id: int):
        self._validate_boundary(request)
        config = self.config_repository.resolve_runtime(user_id, request.config_id)
        yield from self.stream_with_config(request, config, user_id=user_id)

    def stream_with_config(self, request: ModelRequest, config: dict, user_id: int | None = None):
        self._validate_boundary(request)
        provider = self.provider_registry.get(config.get("provider_key"))
        started_at = time.monotonic()
        content_parts = []
        usage = None
        provider_iterator = None
        recorded = False
        exposed_delta = False
        try:
            yield ModelStreamEvent("start")
            for attempt in range(self.max_retries + 1):
                try:
                    provider_iterator = iter(provider.stream(config, request))
                    for event in provider_iterator:
                        if event.event_type == "start":
                            continue
                        if event.event_type == "delta":
                            exposed_delta = True
                            content_parts.append(event.delta)
                            yield event
                            continue
                        if event.event_type == "usage":
                            usage = event.usage
                            yield event
                            continue
                        if event.event_type == "error":
                            error = self._safe_error(
                                RuntimeError(event.error or "Model provider stream failed"),
                                config,
                            )
                            self._record_usage(
                                config, user_id, started_at, False, usage=usage, error=error
                            )
                            recorded = True
                            yield ModelStreamEvent("error", error=error)
                            return
                        if event.event_type == "done":
                            if request.response_schema is not None:
                                validate_structured_output(
                                    "".join(content_parts), request.response_schema
                                )
                            self._record_usage(
                                config, user_id, started_at, True, usage=usage
                            )
                            recorded = True
                            yield event
                            return
                    if request.response_schema is not None:
                        validate_structured_output(
                            "".join(content_parts), request.response_schema
                        )
                    self._record_usage(config, user_id, started_at, True, usage=usage)
                    recorded = True
                    yield ModelStreamEvent("done", finish_reason="stop")
                    return
                except ProviderTransportError as exc:
                    if not exposed_delta and exc.retryable and attempt < self.max_retries:
                        self._sleep(min(0.1 * (2 ** attempt), 0.5))
                        continue
                    error = self._safe_error(exc, config)
                    self._record_usage(
                        config, user_id, started_at, False, usage=usage, error=error
                    )
                    recorded = True
                    yield ModelStreamEvent("error", error=error)
                    return
                except Exception as exc:
                    error = self._safe_error(exc, config)
                    self._record_usage(
                        config, user_id, started_at, False, usage=usage, error=error
                    )
                    recorded = True
                    yield ModelStreamEvent("error", error=error)
                    return
                finally:
                    if provider_iterator is not None:
                        close = getattr(provider_iterator, "close", None)
                        if close:
                            close()
                        provider_iterator = None
        finally:
            if provider_iterator is not None:
                close = getattr(provider_iterator, "close", None)
                if close:
                    close()
            if not recorded:
                error = "Model stream cancelled before terminal event"
                self._record_usage(
                    config, user_id, started_at, False, usage=usage, error=error
                )

    def test_connection(self, config_id: int, user_id: int) -> dict:
        config = self.config_repository.resolve_runtime(user_id, config_id)
        provider = self.provider_registry.get(config.get("provider_key"))
        return provider.test_connection(config)

    @staticmethod
    def _validate_boundary(request: ModelRequest):
        if request.tools is not None:
            raise ValueError("Model Gateway does not execute tools")
        request.validate()

    def _record_usage(
        self,
        config: dict,
        user_id: int | None,
        started_at: float,
        success: bool,
        usage: dict | None = None,
        error: str | None = None,
    ):
        self.usage_tracker.record(
            provider_key=config.get("provider_key", ""),
            model_name=config.get("model_name", ""),
            config_id=config.get("id"),
            user_id=user_id,
            duration_ms=(time.monotonic() - started_at) * 1000,
            success=success,
            usage=usage,
            error=error,
        )

    @staticmethod
    def _safe_error(error: Exception | None, config: dict) -> str:
        message = str(error or "Model Gateway request failed")
        secret = config.get("api_key") or ""
        if secret:
            message = message.replace(secret, "***")
        return message
