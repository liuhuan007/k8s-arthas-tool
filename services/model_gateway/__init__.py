"""Default Model Gateway lifecycle and public contracts."""

import threading

from services.model_gateway.config_repository import ConfigRepository
from services.model_gateway.contracts import (
    ConfigAccessError,
    ModelGatewayError,
    ModelRequest,
    ModelResponse,
    ModelStreamEvent,
    ProviderNotFoundError,
    ProviderResponseError,
    ProviderTransportError,
    ProviderUnavailableError,
    StructuredOutputValidationError,
)
from services.model_gateway.gateway import ModelGateway
from services.model_gateway.model_client import ModelClient
from services.model_gateway.provider_registry import ProviderRegistry, build_default_registry
from services.model_gateway.usage_tracker import UsageTracker


_lock = threading.Lock()
_config_repository = None
_provider_registry = None
_model_gateway = None


def initialize_model_gateway(database=None, repository=None, registry=None, gateway=None):
    global _config_repository, _provider_registry, _model_gateway
    with _lock:
        _config_repository = repository or ConfigRepository(database)
        _provider_registry = registry or build_default_registry()
        _model_gateway = gateway or ModelGateway(
            _config_repository,
            _provider_registry,
            usage_tracker=UsageTracker(),
        )
    return _model_gateway


def get_config_repository() -> ConfigRepository:
    if _config_repository is None:
        initialize_model_gateway()
    return _config_repository


def get_provider_registry() -> ProviderRegistry:
    if _provider_registry is None:
        initialize_model_gateway()
    return _provider_registry


def get_model_gateway() -> ModelGateway:
    if _model_gateway is None:
        initialize_model_gateway()
    return _model_gateway


__all__ = [
    "ConfigAccessError",
    "ConfigRepository",
    "ModelClient",
    "ModelGateway",
    "ModelGatewayError",
    "ModelRequest",
    "ModelResponse",
    "ModelStreamEvent",
    "ProviderNotFoundError",
    "ProviderRegistry",
    "ProviderResponseError",
    "ProviderTransportError",
    "ProviderUnavailableError",
    "StructuredOutputValidationError",
    "UsageTracker",
    "get_config_repository",
    "get_model_gateway",
    "get_provider_registry",
    "initialize_model_gateway",
]
