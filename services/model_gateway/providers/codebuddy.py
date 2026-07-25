"""Text-only CodeBuddy SDK provider without tool or permission orchestration."""

import importlib
import inspect
import queue
import threading

from services.model_gateway.contracts import (
    ModelRequest,
    ModelResponse,
    ModelStreamEvent,
    ProviderResponseError,
    ProviderTransportError,
    ProviderUnavailableError,
)
from services.model_gateway.config_repository import validate_model_options


class CodeBuddyProvider:
    key = "codebuddy"
    requires_api_key = True
    capabilities = {"streaming": True, "structured_output": True}
    MAX_BACKGROUND_WORKERS = 2

    def __init__(self, sdk_loader=None, url_policy=None, thread_factory=None):
        self._sdk_loader = sdk_loader or self._load_sdk
        self._thread_factory = thread_factory or threading.Thread
        self._worker_slots = threading.BoundedSemaphore(self.MAX_BACKGROUND_WORKERS)

    @staticmethod
    def _load_sdk():
        try:
            return importlib.import_module("codebuddy")
        except ImportError:
            return None

    def complete(self, config: dict, request) -> ModelResponse:
        return self._run_bounded(
            config,
            lambda: self._complete_once(config, request),
        )

    def _complete_once(self, config: dict, request) -> ModelResponse:
        client = self._create_client(config)
        raw = self._invoke_complete(client, config, request)
        body = self._to_dict(raw)
        choices = body.get("choices") or []
        if not choices:
            raise ProviderResponseError("CodeBuddy response has no choices")
        choice = choices[0]
        message = choice.get("message") or {}
        content = message.get("content") or ""
        if not isinstance(content, str):
            raise ProviderResponseError("CodeBuddy content must be text")
        return ModelResponse(
            content=content,
            provider_key=self.key,
            model_name=config["model_name"],
            finish_reason=choice.get("finish_reason"),
            usage=body.get("usage") if isinstance(body.get("usage"), dict) else None,
        )

    def stream(self, config: dict, request):
        yield ModelStreamEvent("start")
        response = self.complete(config, request)
        if response.content:
            yield ModelStreamEvent("delta", delta=response.content)
        if response.usage is not None:
            yield ModelStreamEvent("usage", usage=response.usage)
        yield ModelStreamEvent("done", finish_reason=response.finish_reason or "stop")

    def test_connection(self, config: dict) -> dict:
        response = self.complete(
            config,
            ModelRequest(messages=[{"role": "user", "content": "ping"}]),
        )
        return {
            "ok": True,
            "provider_key": self.key,
            "model_name": response.model_name,
        }

    def _create_client(self, config: dict):
        sdk = self._sdk_loader()
        if sdk is None or not hasattr(sdk, "Client"):
            raise ProviderUnavailableError("CodeBuddy SDK is unavailable")
        return sdk.Client(
            api_key=config.get("api_key", ""),
            model=config.get("model_name", ""),
        )

    def _invoke_complete(self, client, config: dict, request):
        payload = self._payload(config, request, stream=False)
        if hasattr(client, "chat") and callable(client.chat):
            result = client.chat(payload)
        elif hasattr(client, "chat") and hasattr(client.chat, "completions"):
            result = client.chat.completions.create(**payload)
        else:
            raise ProviderUnavailableError("CodeBuddy SDK has no supported text completion API")
        if inspect.isawaitable(result):
            raise ProviderUnavailableError("CodeBuddy async-only SDK is not supported by sync Model Gateway")
        return result

    def _run_bounded(self, config: dict, operation):
        if not self._worker_slots.acquire(blocking=False):
            raise ProviderTransportError("CodeBuddy SDK capacity exhausted")
        results = queue.Queue(maxsize=1)

        def run():
            outcome = None
            try:
                outcome = (True, operation())
            except Exception as exc:
                outcome = (False, exc)
            finally:
                if outcome is not None:
                    results.put(outcome)
                self._worker_slots.release()

        try:
            worker = self._thread_factory(
                target=run,
                name="codebuddy-model-call",
                daemon=True,
            )
            worker.start()
        except Exception:
            self._worker_slots.release()
            raise ProviderTransportError("CodeBuddy SDK request failed")
        worker.join(self._timeout_seconds(config))
        if worker.is_alive():
            raise ProviderTransportError(
                "CodeBuddy SDK request timed out",
            )
        try:
            succeeded, value = results.get_nowait()
        except queue.Empty:
            raise ProviderTransportError("CodeBuddy SDK request failed")
        if succeeded:
            return value
        self._raise_sdk_failure(value)

    @staticmethod
    def _timeout_seconds(config: dict) -> float:
        value = (config.get("options") or {}).get("timeout_seconds", 60)
        try:
            timeout = float(value)
        except (TypeError, ValueError):
            timeout = 60.0
        return max(0.01, min(timeout, 300.0))

    @staticmethod
    def _raise_sdk_failure(error):
        if isinstance(error, (ProviderUnavailableError, ProviderResponseError)):
            raise error
        retryable = isinstance(error, ProviderTransportError) and error.retryable
        raise ProviderTransportError(
            "CodeBuddy SDK request failed",
            retryable=retryable,
        )

    @staticmethod
    def _payload(config: dict, request, stream: bool) -> dict:
        payload = {
            "model": config["model_name"],
            "messages": [
                {"role": item["role"], "content": item["content"]}
                for item in request.messages
            ],
            "stream": stream,
        }
        for key, value in validate_model_options(config.get("options") or {}).items():
            if key not in {"tools", "tool_choice", "functions", "function_call", "timeout_seconds"}:
                payload[key] = value
        return payload

    @staticmethod
    def _to_dict(value) -> dict:
        if isinstance(value, dict):
            return value
        if hasattr(value, "model_dump"):
            return value.model_dump()
        if hasattr(value, "to_dict"):
            return value.to_dict()
        raise ProviderResponseError("CodeBuddy returned an unsupported response type")
