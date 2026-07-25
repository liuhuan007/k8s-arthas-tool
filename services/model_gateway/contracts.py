"""Stable Model Gateway contracts and normalized errors."""

from dataclasses import dataclass, field
from typing import Any, Iterator, Protocol


class ModelGatewayError(RuntimeError):
    """Base error for Model Gateway failures."""


class ConfigAccessError(ModelGatewayError):
    """Raised when a model config is missing, disabled, or not owned by a user."""


class ProviderNotFoundError(ModelGatewayError):
    """Raised when no provider is registered for a provider key or alias."""


class ProviderUnavailableError(ModelGatewayError):
    """Raised when an optional provider dependency is unavailable."""


class ProviderTransportError(ModelGatewayError):
    """Raised for normalized provider HTTP or network transport failures."""

    def __init__(self, message: str, retryable: bool = False):
        super().__init__(message)
        self.retryable = retryable


class ProviderResponseError(ModelGatewayError):
    """Raised when a provider returns an invalid response shape."""


class StructuredOutputValidationError(ModelGatewayError):
    """Raised when structured model output does not match its schema."""


@dataclass
class ModelRequest:
    messages: list[dict]
    config_id: int | None = None
    response_schema: dict | None = None
    stream: bool = False
    tools: list[dict] | None = None
    metadata: dict = field(default_factory=dict)

    def __post_init__(self):
        self.validate()

    def validate(self):
        if not isinstance(self.messages, list) or not self.messages:
            raise ValueError("ModelRequest messages must be a non-empty list")
        for message in self.messages:
            if not isinstance(message, dict):
                raise ValueError("ModelRequest messages require non-empty role/content")
            role = message.get("role")
            content = message.get("content")
            if not isinstance(role, str) or not role.strip():
                raise ValueError("ModelRequest messages require non-empty role/content")
            if not isinstance(content, str) or not content.strip():
                raise ValueError("ModelRequest messages require non-empty role/content")
        if self.tools is not None:
            raise ValueError("Model Gateway does not execute tools")
        if self.response_schema is not None and not isinstance(self.response_schema, dict):
            raise ValueError("response_schema must be an object")
        if not isinstance(self.metadata, dict):
            raise ValueError("metadata must be an object")


@dataclass
class ModelResponse:
    content: str
    provider_key: str
    model_name: str
    finish_reason: str | None
    usage: dict | None = None
    raw_metadata: dict = field(default_factory=dict)


@dataclass
class ModelStreamEvent:
    event_type: str
    delta: str = ""
    finish_reason: str | None = None
    usage: dict | None = None
    error: str | None = None

    def __post_init__(self):
        if self.event_type not in {"start", "delta", "usage", "done", "error"}:
            raise ValueError(f"Unsupported model stream event type: {self.event_type}")


class ModelProvider(Protocol):
    @property
    def key(self) -> str:
        ...

    def complete(self, config: dict, request: ModelRequest) -> ModelResponse:
        ...

    def stream(self, config: dict, request: ModelRequest) -> Iterator[ModelStreamEvent]:
        ...

    def test_connection(self, config: dict) -> dict:
        ...
