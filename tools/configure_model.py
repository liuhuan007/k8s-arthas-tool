#!/usr/bin/env python3
"""Create a model_configs row locally, with the API key kept out of argv and logs.

The key is read from a file, from MODEL_API_KEY, or from an interactive prompt --
never from a command-line argument, so it cannot land in shell history or `ps` output.
"""

from __future__ import annotations

import argparse
import getpass
import json
import os
import sqlite3
import sys
from pathlib import Path
from typing import Any


PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from backend.config import Config
from models.db import Database, DatabaseContractError
from services.model_gateway.config_repository import (
    CIPHERTEXT_PREFIX,
    ConfigRepository,
    ModelConfigSecurityError,
)
from services.model_gateway.contracts import ConfigAccessError, ProviderNotFoundError
from services.model_gateway.provider_registry import build_default_registry
from services.model_gateway.url_policy import URLPolicyError

EXIT_OK = 0
EXIT_USAGE = 2
EXIT_SECURITY = 3
EXIT_STATE = 4

_SAFE_FIELDS = (
    "id",
    "config_name",
    "provider_key",
    "model_name",
    "base_url",
    "is_default",
    "is_enabled",
    "has_api_key",
)


def _fail(reason: str, detail: str = "", *, code: int = EXIT_USAGE) -> int:
    payload: dict[str, Any] = {"status": "failed", "reason": reason}
    if detail:
        payload["detail"] = detail
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return code


def _read_api_key(args: argparse.Namespace, *, required: bool) -> str:
    if args.api_key_file:
        path = Path(args.api_key_file)
        if not path.is_file():
            raise ValueError(f"api_key_file not found: {path}")
        return path.read_text(encoding="utf-8").strip()
    from_environ = (os.environ.get("MODEL_API_KEY") or "").strip()
    if from_environ:
        return from_environ
    if not required:
        return ""
    if sys.stdin.isatty():
        return getpass.getpass("Model API key (input is hidden): ").strip()
    return sys.stdin.readline().strip()


def _resolve_provider(provider_key: str):
    registry = build_default_registry()
    try:
        return registry.get(provider_key)
    except ProviderNotFoundError as exc:
        accepted = ", ".join(
            "/".join([entry.get("key", "")] + list(entry.get("aliases", [])))
            for entry in registry.describe()
        )
        raise ValueError(f"{exc}; accepted: {accepted}") from exc


def _url_hint(message: str) -> str:
    if "non-public" not in message and "local" not in message.lower():
        return message
    return (
        f"{message}; the gateway blocks private addresses unless "
        "MODEL_GATEWAY_ALLOWED_HOSTS lists the host, or "
        "MODEL_GATEWAY_ALLOW_LOCAL_OLLAMA=1 for provider ollama on 127.0.0.1/localhost:11434"
    )


class DatabaseUnavailable(LookupError):
    def __init__(self, reason: str, detail: str):
        super().__init__(detail)
        self.reason = reason
        self.detail = detail


def _open_database(args: argparse.Namespace) -> Database:
    target = Path(args.db) if args.db else Path(Config.DB_FILE)
    if not target.is_file():
        raise DatabaseUnavailable("database_unavailable", f"database file not found: {target}")
    database = Database.for_path(target)
    try:
        database.fetch_all("SELECT id FROM model_configs LIMIT 1")
    except DatabaseContractError as exc:
        raise DatabaseUnavailable(
            "database_contract_refused",
            f"{target}: {exc}; the platform rebuilds an empty database only, "
            "so a drifted database must be resolved before model configs can be written",
        ) from exc
    except sqlite3.OperationalError as exc:
        raise DatabaseUnavailable(
            "database_unavailable", f"model_configs is not available in {target}: {exc}"
        ) from exc
    return database


def _assert_key_is_encrypted(database: Database, config_id: int, api_key: str) -> None:
    rows = database.fetch_all(
        "SELECT api_key_ciphertext FROM model_configs WHERE id = ?", (config_id,)
    )
    if not rows:
        raise LookupError(f"config {config_id} disappeared after insert")
    ciphertext = str(rows[0]["api_key_ciphertext"] or "")
    if not ciphertext.startswith(CIPHERTEXT_PREFIX):
        raise ModelConfigSecurityError("stored credential is not encrypted")
    if api_key and api_key in ciphertext:
        raise ModelConfigSecurityError("stored credential leaks the plaintext key")


def build_payload(args: argparse.Namespace, api_key: str) -> dict[str, Any]:
    options: dict[str, Any] = {}
    if args.temperature is not None:
        options["temperature"] = args.temperature
    if args.max_tokens is not None:
        options["max_tokens"] = args.max_tokens
    return {
        "config_name": args.config_name or args.model_name,
        "provider_key": args.provider_key,
        "model_name": args.model_name,
        "base_url": args.base_url,
        "api_key": api_key,
        "options": options,
        "is_default": not args.no_default,
        "is_enabled": not args.disabled,
    }


def _emit(status: str, values: dict[str, Any], code: int = EXIT_OK) -> int:
    safe = {field: values.get(field) for field in _SAFE_FIELDS if field in values}
    print(json.dumps({"status": status, "config": safe}, ensure_ascii=False, indent=2))
    return code


def list_configs(args: argparse.Namespace) -> int:
    try:
        database = _open_database(args)
    except DatabaseUnavailable as exc:
        return _fail(exc.reason, exc.detail, code=EXIT_STATE)
    rows = ConfigRepository(database).list(args.user_id)
    print(
        json.dumps(
            {
                "status": "ok",
                "user_id": args.user_id,
                "count": len(rows),
                "configs": [
                    {field: row.get(field) for field in _SAFE_FIELDS}
                    for row in rows
                ],
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    return EXIT_OK


def create_config(args: argparse.Namespace) -> int:
    try:
        provider = _resolve_provider(args.provider_key)
    except ValueError as exc:
        return _fail("provider_key_unsupported", str(exc))

    requires_key = bool(getattr(provider, "requires_api_key", True))
    try:
        api_key = _read_api_key(args, required=requires_key)
    except (OSError, ValueError) as exc:
        return _fail("api_key_unreadable", str(exc))
    if not api_key and requires_key:
        return _fail("api_key_required", "supply --api-key-file, MODEL_API_KEY, or stdin")

    if api_key and not (
        os.environ.get("MODEL_CONFIG_ENCRYPTION_KEY") or os.environ.get("SECRET_KEY")
    ):
        return _fail(
            "encryption_secret_required",
            "export MODEL_CONFIG_ENCRYPTION_KEY (or SECRET_KEY) matching the running server",
            code=EXIT_SECURITY,
        )

    if args.disabled and not args.no_default:
        return _fail(
            "default_must_be_enabled",
            "a disabled config cannot be the default; pass --no-default",
        )

    try:
        database = _open_database(args)
    except DatabaseUnavailable as exc:
        return _fail(exc.reason, exc.detail, code=EXIT_STATE)

    repository = ConfigRepository(database)
    try:
        created = repository.create(args.user_id, build_payload(args, api_key))
    except URLPolicyError as exc:
        return _fail("base_url_rejected", _url_hint(str(exc)))
    except ValueError as exc:
        return _fail("config_rejected", str(exc))
    except ModelConfigSecurityError as exc:
        return _fail("encryption_failed", str(exc), code=EXIT_SECURITY)

    try:
        if api_key:
            _assert_key_is_encrypted(database, created["id"], api_key)
        if api_key and created.get("is_enabled"):
            runtime = repository.resolve_runtime(args.user_id, created["id"])
            if runtime.get("api_key") != api_key:
                raise ConfigAccessError("decrypted credential does not match the supplied key")
    except (LookupError, ModelConfigSecurityError, ConfigAccessError) as exc:
        return _fail("post_write_verification_failed", str(exc), code=EXIT_STATE)

    return _emit("created", created)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--db", help="SQLite path (default: Config.DB_FILE)")
    parser.add_argument("--user-id", type=int, default=1, help="owner user id (default: 1)")
    parser.add_argument("--list", action="store_true", help="list existing configs and exit")
    parser.add_argument("--provider-key", default="qwen", help="provider alias (default: qwen)")
    parser.add_argument("--model-name", help="model name, e.g. qwen-flash")
    parser.add_argument(
        "--base-url",
        default="https://dashscope.aliyuncs.com/compatible-mode/v1",
        help="OpenAI-compatible base URL",
    )
    parser.add_argument("--config-name", help="display name (default: model name)")
    parser.add_argument("--api-key-file", help="file containing the API key on one line")
    parser.add_argument("--temperature", type=float, help="optional temperature override")
    parser.add_argument("--max-tokens", type=int, help="optional max_tokens override")
    parser.add_argument(
        "--no-default", action="store_true", help="create without making it the default"
    )
    parser.add_argument("--disabled", action="store_true", help="create in disabled state")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.list:
        return list_configs(args)
    if not args.model_name:
        return _fail("model_name_required", "pass --model-name, or use --list")
    return create_config(args)


if __name__ == "__main__":
    raise SystemExit(main())
