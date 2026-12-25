"""Deterministic provider registration and alias lookup."""

from collections import OrderedDict

from services.model_gateway.contracts import ProviderNotFoundError


class ProviderRegistry:
    def __init__(self):
        self._providers = OrderedDict()
        self._aliases = {}

    def register(self, provider, aliases=()):
        key = provider.key.strip().lower()
        if not key:
            raise ValueError("Provider key is required")
        existing = self._providers.get(key)
        if existing is not None and existing is not provider:
            raise ValueError(f"Provider already registered: {key}")
        self._providers[key] = provider
        for alias in sorted({item.strip().lower() for item in aliases if item and item.strip()}):
            if alias in self._providers and alias != key:
                raise ValueError(f"Provider alias conflicts with provider key: {alias}")
            current = self._aliases.get(alias)
            if current and current != key:
                raise ValueError(f"Provider alias already registered: {alias}")
            self._aliases[alias] = key
        return provider

    def get(self, key: str):
        normalized = (key or "").strip().lower()
        canonical = self._aliases.get(normalized, normalized)
        provider = self._providers.get(canonical)
        if provider is None:
            raise ProviderNotFoundError(f"Model provider is not registered: {normalized or '<empty>'}")
        return provider

    def describe(self) -> list[dict]:
        descriptions = []
        for key, provider in self._providers.items():
            aliases = sorted(alias for alias, target in self._aliases.items() if target == key)
            capabilities = getattr(provider, "capabilities", {
                "streaming": True,
                "structured_output": True,
            })
            descriptions.append({
                "key": key,
                "aliases": aliases,
                "requires_api_key": bool(getattr(provider, "requires_api_key", True)),
                "capabilities": dict(capabilities),
            })
        return descriptions


def build_default_registry() -> ProviderRegistry:
    from services.model_gateway.providers.codebuddy import CodeBuddyProvider
    from services.model_gateway.providers.ollama import OllamaProvider
    from services.model_gateway.providers.openai_compatible import OpenAICompatibleProvider

    registry = ProviderRegistry()
    registry.register(
        OpenAICompatibleProvider(),
        aliases=("openai", "deepseek", "qwen", "newapi"),
    )
    registry.register(OllamaProvider())
    registry.register(CodeBuddyProvider())
    return registry
