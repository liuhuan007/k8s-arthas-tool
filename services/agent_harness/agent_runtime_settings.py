from __future__ import annotations

from dataclasses import dataclass
import os
from typing import Mapping


@dataclass(frozen=True)
class AgentRuntimeSettings:
    runtime_name: str = "builtin"
    timeout_seconds: int = 90
    model_config_id: int | None = None

    @classmethod
    def from_env(cls, environ: Mapping[str, str] | None = None):
        values = os.environ if environ is None else environ
        runtime_name = str(values.get("AGENT_ROLE_RUNTIME", "builtin")).strip().lower()
        if runtime_name not in {"builtin", "agentscope"}:
            raise ValueError("Unsupported diagnosis role runtime")
        raw_timeout = str(values.get("AGENTSCOPE_ANALYSIS_TIMEOUT_SECONDS", "90")).strip()
        try:
            timeout_seconds = int(raw_timeout)
        except ValueError as exc:
            raise ValueError("AgentScope analysis timeout is invalid") from exc
        if timeout_seconds < 10 or timeout_seconds > 300:
            raise ValueError("AgentScope analysis timeout is outside 10-300 seconds")
        raw_config_id = str(values.get("AGENTSCOPE_MODEL_CONFIG_ID", "")).strip()
        model_config_id = None
        if raw_config_id:
            try:
                model_config_id = int(raw_config_id)
            except ValueError as exc:
                raise ValueError("AgentScope model config id is invalid") from exc
            if model_config_id < 1:
                raise ValueError("AgentScope model config id must be positive")
        return cls(runtime_name, timeout_seconds, model_config_id)
