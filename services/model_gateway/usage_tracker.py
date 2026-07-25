"""In-memory and logging usage sink for Model Gateway calls."""

import logging
import threading


log = logging.getLogger(__name__)


class UsageTracker:
    def __init__(self):
        self.records = []
        self._lock = threading.Lock()

    def record(
        self,
        *,
        provider_key: str,
        model_name: str,
        config_id: int | None,
        user_id: int | None,
        duration_ms: float,
        success: bool,
        usage: dict | None = None,
        error: str | None = None,
    ) -> dict:
        usage = usage or {}
        record = {
            "provider_key": provider_key,
            "model_name": model_name,
            "config_id": config_id,
            "user_id": user_id,
            "duration_ms": round(duration_ms, 3),
            "success": success,
            "prompt_tokens": usage.get("prompt_tokens"),
            "completion_tokens": usage.get("completion_tokens"),
            "total_tokens": usage.get("total_tokens"),
            "error": error,
        }
        with self._lock:
            self.records.append(record)
        log.info(
            "Model usage provider=%s model=%s config=%s user=%s duration_ms=%.3f success=%s total_tokens=%s",
            provider_key,
            model_name,
            config_id,
            user_id,
            duration_ms,
            success,
            record["total_tokens"],
        )
        return record
