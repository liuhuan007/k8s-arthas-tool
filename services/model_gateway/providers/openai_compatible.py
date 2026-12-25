"""OpenAI-compatible text completion provider using urllib."""

import json
import socket
import urllib.error
import urllib.request

from services.model_gateway.contracts import (
    ModelResponse,
    ModelStreamEvent,
    ProviderResponseError,
    ProviderTransportError,
)
from services.model_gateway.streaming import SSEParser
from services.model_gateway.config_repository import validate_model_options
from services.model_gateway.url_policy import URLPolicy


FORBIDDEN_PAYLOAD_FIELDS = {"tools", "tool_choice", "functions", "function_call"}


class NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, request, file_pointer, code, message, headers, new_url):
        return None


class OpenAICompatibleProvider:
    key = "openai-compatible"
    requires_api_key = True
    capabilities = {"streaming": True, "structured_output": True}

    def __init__(self, urlopen=None, stream_chunk_size: int = 4096, url_policy=None):
        self._urlopen = urlopen or urllib.request.build_opener(NoRedirectHandler()).open
        self._stream_chunk_size = stream_chunk_size
        self._url_policy = url_policy or URLPolicy()

    def complete(self, config: dict, request) -> ModelResponse:
        payload = self._build_payload(config, request, stream=False)
        response = self._send(config, payload)
        body = self._read_json(response)
        return self._normalize_response(config, body)

    def stream(self, config: dict, request):
        payload = self._build_payload(config, request, stream=True)
        response = self._send(config, payload)
        parser = SSEParser()
        finish_reason = None
        terminal_received = False
        with response:
            yield ModelStreamEvent("start")
            while True:
                chunk = response.read(self._stream_chunk_size)
                if not chunk:
                    break
                for data in parser.feed(chunk):
                    events, event_finish_reason, is_terminal = self._parse_sse_data(data)
                    finish_reason = event_finish_reason or finish_reason
                    for event in events:
                        yield event
                    if is_terminal:
                        terminal_received = True
                        break
                if terminal_received:
                    break
            for data in parser.close():
                events, event_finish_reason, is_terminal = self._parse_sse_data(data)
                finish_reason = event_finish_reason or finish_reason
                for event in events:
                    yield event
                terminal_received = terminal_received or is_terminal
        yield ModelStreamEvent("done", finish_reason=finish_reason or "stop")

    def test_connection(self, config: dict) -> dict:
        response = self.complete(
            config,
            type("ConnectionRequest", (), {
                "messages": [{"role": "user", "content": "ping"}],
            })(),
        )
        return {
            "ok": True,
            "provider_key": self.key,
            "model_name": response.model_name,
        }

    def _build_payload(self, config: dict, request, stream: bool) -> dict:
        payload = {
            "model": config["model_name"],
            "messages": [
                {"role": item["role"], "content": item["content"]}
                for item in request.messages
            ],
            "stream": stream,
        }
        for key, value in validate_model_options(config.get("options") or {}).items():
            if key not in FORBIDDEN_PAYLOAD_FIELDS and key not in {"model", "messages", "stream", "timeout_seconds"}:
                payload[key] = value
        if stream:
            payload.setdefault("stream_options", {"include_usage": True})
        return payload

    def _send(self, config: dict, payload: dict):
        base_url = self._url_policy.validate_outbound(
            (config.get("base_url") or "").rstrip("/"), self.key
        )
        headers = {
            "Content-Type": "application/json",
            "Accept": "text/event-stream" if payload.get("stream") else "application/json",
        }
        if config.get("api_key"):
            headers["Authorization"] = f"Bearer {config['api_key']}"
        request = urllib.request.Request(
            f"{base_url}/chat/completions",
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers=headers,
            method="POST",
        )
        timeout = self._timeout(config)
        try:
            return self._urlopen(request, timeout=timeout)
        except urllib.error.HTTPError as exc:
            retryable = exc.code == 429 or exc.code >= 500
            raise ProviderTransportError(
                f"Model provider HTTP error {exc.code}", retryable=retryable
            ) from exc
        except (urllib.error.URLError, TimeoutError, socket.timeout, OSError) as exc:
            raise ProviderTransportError("Model provider network request failed", retryable=True) from exc

    @staticmethod
    def _timeout(config: dict) -> float:
        value = (config.get("options") or {}).get("timeout_seconds", 60)
        try:
            timeout = float(value)
        except (TypeError, ValueError):
            timeout = 60.0
        return max(1.0, min(timeout, 300.0))

    @staticmethod
    def _read_json(response) -> dict:
        chunks = []
        with response:
            while True:
                chunk = response.read(65536)
                if not chunk:
                    break
                chunks.append(chunk)
        try:
            body = json.loads(b"".join(chunks).decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            raise ProviderResponseError("Model provider returned invalid JSON") from exc
        if not isinstance(body, dict):
            raise ProviderResponseError("Model provider returned a non-object response")
        return body

    def _normalize_response(self, config: dict, body: dict) -> ModelResponse:
        choices = body.get("choices")
        if not isinstance(choices, list) or not choices:
            raise ProviderResponseError("Model provider response has no choices")
        choice = choices[0]
        message = choice.get("message") or {}
        content = message.get("content")
        if content is None:
            content = ""
        if not isinstance(content, str):
            raise ProviderResponseError("Model provider content must be text")
        metadata = {
            key: body[key]
            for key in ("id", "object", "created")
            if key in body
        }
        return ModelResponse(
            content=content,
            provider_key=self.key,
            model_name=config["model_name"],
            finish_reason=choice.get("finish_reason"),
            usage=body.get("usage") if isinstance(body.get("usage"), dict) else None,
            raw_metadata=metadata,
        )

    @staticmethod
    def _parse_sse_data(data: str):
        if data.strip() == "[DONE]":
            return [], None, True
        try:
            body = json.loads(data)
        except ValueError as exc:
            raise ProviderResponseError("Model provider returned invalid SSE JSON") from exc
        if not isinstance(body, dict):
            raise ProviderResponseError("Model provider returned invalid SSE event")
        events = []
        finish_reason = None
        choices = body.get("choices") or []
        if choices:
            choice = choices[0]
            delta = choice.get("delta") or {}
            content = delta.get("content")
            if content:
                if not isinstance(content, str):
                    raise ProviderResponseError("Model provider stream delta must be text")
                events.append(ModelStreamEvent("delta", delta=content))
            finish_reason = choice.get("finish_reason")
        usage = body.get("usage")
        if isinstance(usage, dict):
            events.append(ModelStreamEvent("usage", usage=usage))
        return events, finish_reason, False
