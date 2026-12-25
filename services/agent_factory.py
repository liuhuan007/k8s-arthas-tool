#!/usr/bin/env python3
"""Stateless provider compatibility factory over Model Gateway clients."""

from typing import Any, Dict, Optional, Type

from services.agent_interface import AgentConfig, AgentInterface
from services.agent_sdk_config import AgentSDKConfig


class AgentFactory:
    """Build one provider compatibility adapter without product lifecycle state."""

    PROVIDER_ADAPTERS: Dict[str, Type[AgentInterface]] = {}

    def __init__(self, model_client_factory=None):
        self._model_client_factory = model_client_factory
        self._register_provider_adapters()

    def _register_provider_adapters(self) -> None:
        from services.agents.codebuddy_agent import CodeBuddyAgent
        from services.agents.fallback_agent import FallbackAgent

        self.PROVIDER_ADAPTERS = {
            "codebuddy": CodeBuddyAgent,
            "openai": FallbackAgent,
            "openai-compatible": FallbackAgent,
            "newapi": FallbackAgent,
            "deepseek": FallbackAgent,
            "qwen": FallbackAgent,
            "ollama": FallbackAgent,
            "fallback": FallbackAgent,
        }

    async def create_agent(
        self,
        user_id: int,
        agent_type: Optional[str] = None,
        config_override: Optional[Dict[str, Any]] = None,
    ) -> AgentInterface:
        sdk_config = AgentSDKConfig.get_config(user_id)
        config = self._build_config(sdk_config, config_override)
        adapter_key = (agent_type or sdk_config.get("provider") or "fallback").lower()
        adapter_class = self.PROVIDER_ADAPTERS.get(
            adapter_key,
            self.PROVIDER_ADAPTERS["fallback"],
        )
        adapter = self._instantiate(adapter_class, config)
        if not await adapter.initialize():
            raise ValueError(f"Provider adapter initialization failed: {adapter_key}")
        return adapter

    def _instantiate(self, adapter_class, config: AgentConfig) -> AgentInterface:
        if self._model_client_factory is None:
            return adapter_class(config)
        return adapter_class(config, model_client=self._model_client_factory(config))

    @staticmethod
    def _build_config(
        sdk_config: Dict[str, Any],
        override: Optional[Dict[str, Any]],
    ) -> AgentConfig:
        values = {
            "model": sdk_config.get("model", "default"),
            "api_key": sdk_config.get("api_key", ""),
            "base_url": sdk_config.get("base_url", ""),
            "provider": sdk_config.get("provider", "openai"),
            "temperature": sdk_config.get("temperature", 0.7),
            "timeout_seconds": sdk_config.get("timeout_seconds", 300),
            "max_tokens": sdk_config.get("max_tokens", 4096),
        }
        if override:
            values.update(override)
        return AgentConfig(**values)


_agent_factory: Optional[AgentFactory] = None


def get_agent_factory() -> AgentFactory:
    """Return the stateless provider compatibility factory singleton."""
    global _agent_factory
    if _agent_factory is None:
        _agent_factory = AgentFactory()
    return _agent_factory
