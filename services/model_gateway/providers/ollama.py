"""Ollama text-only provider preserving Ollama provider identity."""

from services.model_gateway.providers.openai_compatible import OpenAICompatibleProvider


class OllamaProvider(OpenAICompatibleProvider):
    key = "ollama"
    requires_api_key = False

    def _send(self, config: dict, payload: dict):
        runtime = dict(config)
        runtime["api_key"] = ""
        return super()._send(runtime, payload)
