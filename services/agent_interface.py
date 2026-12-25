#!/usr/bin/env python3
"""Stateless provider compatibility contracts for legacy model adapters."""

from abc import ABC, abstractmethod
from dataclasses import dataclass
from enum import Enum
from typing import Any, AsyncGenerator, Dict, List, Optional


class AgentStatus(Enum):
    IDLE = "idle"
    THINKING = "thinking"
    ERROR = "error"
    DISCONNECTED = "disconnected"


class AgentCapability(Enum):
    TEXT_GENERATION = "text_generation"
    CODE_GENERATION = "code_generation"
    ANALYSIS = "analysis"


@dataclass
class AgentMessage:
    role: str
    content: str
    metadata: Optional[Dict[str, Any]] = None

    def to_dict(self) -> Dict[str, Any]:
        result = {"role": self.role, "content": self.content}
        if self.metadata:
            result["metadata"] = self.metadata
        return result

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "AgentMessage":
        return cls(
            role=data.get("role", "user"),
            content=data.get("content", ""),
            metadata=data.get("metadata"),
        )


@dataclass
class AgentResponse:
    content: str
    finish_reason: str = "stop"
    usage: Optional[Dict[str, int]] = None
    metadata: Optional[Dict[str, Any]] = None

    def to_dict(self) -> Dict[str, Any]:
        result = {
            "content": self.content,
            "finish_reason": self.finish_reason,
        }
        if self.usage:
            result["usage"] = self.usage
        if self.metadata:
            result["metadata"] = self.metadata
        return result


@dataclass
class AgentConfig:
    model: str = "default"
    api_key: str = ""
    base_url: str = ""
    temperature: float = 0.7
    timeout_seconds: int = 300
    max_tokens: int = 4096
    provider: str = "openai"
    extra: Optional[Dict[str, Any]] = None

    def to_dict(self) -> Dict[str, Any]:
        result = {
            "model": self.model,
            "api_key": self.api_key,
            "base_url": self.base_url,
            "temperature": self.temperature,
            "timeout_seconds": self.timeout_seconds,
            "max_tokens": self.max_tokens,
            "provider": self.provider,
        }
        if self.extra:
            result["extra"] = self.extra
        return result


class AgentInterface(ABC):
    """Provider compatibility adapter; not a product Session or Tool runtime."""

    def __init__(self, config: AgentConfig):
        self._config = config
        self._status = AgentStatus.DISCONNECTED

    @property
    def status(self) -> AgentStatus:
        return self._status

    @property
    def config(self) -> AgentConfig:
        return self._config

    def get_capabilities(self) -> List[AgentCapability]:
        return [AgentCapability.TEXT_GENERATION]

    @abstractmethod
    async def initialize(self) -> bool:
        raise NotImplementedError

    @abstractmethod
    async def send_message(
        self,
        message: str,
        context: Optional[Dict[str, Any]] = None,
        tools: Optional[List[Dict[str, Any]]] = None,
    ) -> AgentResponse:
        raise NotImplementedError

    @abstractmethod
    async def send_message_stream(
        self,
        message: str,
        context: Optional[Dict[str, Any]] = None,
        tools: Optional[List[Dict[str, Any]]] = None,
    ) -> AsyncGenerator[str, None]:
        raise NotImplementedError

    @abstractmethod
    async def close(self) -> bool:
        raise NotImplementedError

    def health_check(self) -> Dict[str, Any]:
        return {
            "status": self._status.value,
            "model": self._config.model,
            "provider": self._config.provider,
        }

    def _update_status(self, status: AgentStatus) -> None:
        self._status = status


class AgentError(Exception):
    def __init__(self, message: str, error_code: str = "AGENT_ERROR"):
        super().__init__(message)
        self.message = message
        self.error_code = error_code

    def to_dict(self) -> Dict[str, str]:
        return {"error": self.message, "error_code": self.error_code}


class AgentConnectionError(AgentError):
    def __init__(self, message: str = "Failed to connect to provider adapter"):
        super().__init__(message, "AGENT_CONNECTION_ERROR")


class AgentTimeoutError(AgentError):
    def __init__(self, message: str = "Provider request timed out"):
        super().__init__(message, "AGENT_TIMEOUT_ERROR")


class AgentRateLimitError(AgentError):
    def __init__(self, message: str = "Rate limit exceeded", retry_after: int = 60):
        super().__init__(message, "AGENT_RATE_LIMIT_ERROR")
        self.retry_after = retry_after
