"""Thin async compatibility adapter over the text-only Model Gateway."""

from __future__ import annotations

import os

from services.model_gateway import ModelClient


class LLMClient:
    """Preserve Expert Framework chat/classify signatures without owning transport."""

    def __init__(
        self,
        provider: str = "openai",
        model: str = "gpt-4o-mini",
        api_key: str = "",
        base_url: str = "",
        temperature: float = 0.3,
        model_client=None,
    ):
        self.provider = provider
        self.model = model
        self.api_key = api_key or os.environ.get("LLM_API_KEY", "")
        self.base_url = base_url or self._default_base_url()
        self.temperature = temperature
        self._model_client = model_client or ModelClient({
            "provider_key": provider,
            "model_name": model,
            "api_key": self.api_key,
            "base_url": self.base_url,
            "options": {"temperature": temperature},
        })

    def _default_base_url(self) -> str:
        defaults = {
            "openai": "https://api.openai.com/v1",
            "qwen": "https://dashscope.aliyuncs.com/compatible-mode/v1",
            "newapi": "http://127.0.0.1:3000/v1",
            "openai-compatible": "http://127.0.0.1:3000/v1",
            "ollama": "http://localhost:11434/v1",
        }
        return defaults.get(self.provider, defaults["openai"])

    async def chat(
        self,
        messages: list[dict],
        tools: list[dict] | None = None,
    ) -> dict:
        if tools is not None:
            return {
                "content": "[Model Gateway] Model Gateway does not execute tools",
                "tool_calls": None,
            }
        try:
            response = await self._model_client.complete_async(messages=messages)
        except Exception as exc:
            return {"content": f"[LLM 调用失败] {exc}", "tool_calls": None}
        return {"content": response.content, "tool_calls": None}

    async def classify(self, user_input: str, options: list[str]) -> str:
        prompt = f"""根据用户输入，判断属于以下哪个类别，只返回类别名称：
类别：{', '.join(options)}

用户输入：{user_input}"""

        result = await self.chat([
            {"role": "system", "content": "你是意图分类器，只返回类别名称。"},
            {"role": "user", "content": prompt},
        ])
        answer = result.get("content", "").strip().lower()
        for option in options:
            if option.lower() in answer:
                return option
        return options[0] if options else "ops"
