"""Outbound URL validation for Model Gateway providers."""

import ipaddress
import os
import socket
from urllib.parse import urlsplit, urlunsplit


class URLPolicyError(ValueError):
    """Raised when a provider URL violates the outbound request policy."""


class URLPolicy:
    LOCAL_OLLAMA_HOSTS = {"localhost", "127.0.0.1", "::1"}
    BUILTIN_TRUSTED_HOSTS = {
        "api.deepseek.com",
        "api.moonshot.cn",
        "api.openai.com",
        "dashscope.aliyuncs.com",
        "open.bigmodel.cn",
    }

    def __init__(self, resolver=None, environ=None):
        self._resolver = resolver or socket.getaddrinfo
        self._environ = os.environ if environ is None else environ

    def validate_storage(self, url: str, provider_key: str) -> str:
        normalized, hostname, port = self._parse(url)
        literal = self._literal_ip(hostname)
        if literal is None and not self._is_trusted_hostname(hostname, port, provider_key):
            raise URLPolicyError("Model provider hostname is not trusted")
        if literal and not literal.is_global and not self._is_explicit_exception(
            hostname, port, provider_key
        ):
            raise URLPolicyError("Model provider URL resolves to a non-public address")
        return normalized

    def validate_outbound(self, url: str, provider_key: str) -> str:
        normalized, hostname, port = self._parse(url)
        explicit_exception = self._is_explicit_exception(hostname, port, provider_key)
        literal = self._literal_ip(hostname)
        if literal is not None:
            addresses = {str(literal)}
        else:
            if not self._is_trusted_hostname(hostname, port, provider_key):
                raise URLPolicyError("Model provider hostname is not trusted")
            try:
                addresses = {
                    item[4][0]
                    for item in self._resolver(hostname, port or 443, type=socket.SOCK_STREAM)
                }
            except (OSError, socket.gaierror) as exc:
                raise URLPolicyError("Model provider hostname cannot be resolved") from exc
        if not addresses:
            raise URLPolicyError("Model provider hostname resolved to no addresses")
        for address in addresses:
            try:
                resolved_ip = ipaddress.ip_address(address)
            except ValueError as exc:
                raise URLPolicyError("Model provider hostname resolved to an invalid address") from exc
            if not resolved_ip.is_global and not explicit_exception:
                raise URLPolicyError("Model provider URL resolves to a non-public address")
        return normalized

    def _parse(self, url: str):
        if not isinstance(url, str) or not url.strip():
            raise URLPolicyError("Model provider base URL is required")
        parsed = urlsplit(url.strip())
        if parsed.scheme not in {"http", "https"}:
            raise URLPolicyError("Model provider URL scheme must be http or https")
        if parsed.username is not None or parsed.password is not None:
            raise URLPolicyError("Model provider URL must not contain userinfo")
        if not parsed.hostname:
            raise URLPolicyError("Model provider URL hostname is required")
        if parsed.query or parsed.fragment:
            raise URLPolicyError("Model provider URL must not contain query or fragment")
        try:
            port = parsed.port
        except ValueError as exc:
            raise URLPolicyError("Model provider URL port is invalid") from exc
        hostname = parsed.hostname.rstrip(".").lower()
        if not hostname or any(character.isspace() for character in hostname):
            raise URLPolicyError("Model provider URL hostname is invalid")
        netloc = hostname
        if ":" in hostname and not hostname.startswith("["):
            netloc = f"[{hostname}]"
        if port is not None:
            netloc = f"{netloc}:{port}"
        normalized = urlunsplit((parsed.scheme, netloc, parsed.path.rstrip("/"), "", ""))
        return normalized, hostname, port

    def _is_explicit_exception(self, hostname: str, port: int | None, provider_key: str) -> bool:
        allowlisted_hosts = self._allowlisted_hosts()
        if hostname in allowlisted_hosts:
            return True
        return self._is_explicit_local_ollama(hostname, port, provider_key)

    def _is_trusted_hostname(
        self,
        hostname: str,
        port: int | None,
        provider_key: str,
    ) -> bool:
        return (
            hostname in self.BUILTIN_TRUSTED_HOSTS
            or hostname in self._allowlisted_hosts()
            or self._is_explicit_local_ollama(hostname, port, provider_key)
        )

    def _allowlisted_hosts(self) -> set[str]:
        return {
            item.strip().rstrip(".").lower()
            for item in self._environ.get("MODEL_GATEWAY_ALLOWED_HOSTS", "").split(",")
            if item.strip() and "*" not in item
        }

    def _is_explicit_local_ollama(
        self,
        hostname: str,
        port: int | None,
        provider_key: str,
    ) -> bool:
        allow_local_ollama = self._environ.get(
            "MODEL_GATEWAY_ALLOW_LOCAL_OLLAMA", ""
        ).strip().lower() in {"1", "true", "yes", "on"}
        return (
            allow_local_ollama
            and provider_key == "ollama"
            and hostname in self.LOCAL_OLLAMA_HOSTS
            and port in {None, 11434}
        )

    @staticmethod
    def _literal_ip(hostname: str):
        try:
            return ipaddress.ip_address(hostname)
        except ValueError:
            return None
