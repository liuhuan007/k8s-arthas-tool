"""Ownership-safe persistence and runtime loading for model configurations."""

import base64
import hashlib
import json
import logging
import os
import sqlite3
from datetime import datetime
from typing import Any

from cryptography.fernet import Fernet, InvalidToken

from models.db import db
from services.model_gateway.contracts import ConfigAccessError
from services.model_gateway.url_policy import URLPolicy


log = logging.getLogger(__name__)

LEGACY_CONFIG_NAME = "legacy-default"
CIPHERTEXT_PREFIX = "fernet:v1:"
ALLOWED_MODEL_OPTIONS = {
    "temperature",
    "max_tokens",
    "top_p",
    "timeout_seconds",
    "frequency_penalty",
    "presence_penalty",
    "seed",
    "stop",
}
FORBIDDEN_OPTION_KEYS = {
    "api_key",
    "apikey",
    "api_key_ciphertext",
    "authorization",
    "tools",
    "tool_choice",
    "functions",
    "function_call",
    "extra_body",
    "system_prompt",
    "agent",
    "agent_id",
    "session",
    "session_id",
    "execution",
    "execution_mode",
    "report",
    "diagnosis_report",
    "evidence",
    "memory",
    "diagnosisplan",
    "diagnosis_plan",
}


class ModelConfigSecurityError(RuntimeError):
    """Raised when protected model credentials cannot be safely handled."""


def load_options(options_json: Any) -> dict:
    if isinstance(options_json, dict):
        return dict(options_json)
    try:
        options = json.loads(options_json or "{}")
    except (TypeError, ValueError):
        return {}
    return options if isinstance(options, dict) else {}


def _scan_forbidden_option_keys(value: Any, path: str = "options") -> None:
    if isinstance(value, dict):
        for key, nested_value in value.items():
            normalized = str(key).strip().casefold()
            if (
                normalized in FORBIDDEN_OPTION_KEYS
                or normalized.startswith(("agent_", "session_", "execution_", "report_"))
            ):
                raise ValueError(f"Forbidden model option field: {path}.{key}")
            _scan_forbidden_option_keys(nested_value, f"{path}.{key}")
    elif isinstance(value, list):
        for index, nested_value in enumerate(value):
            _scan_forbidden_option_keys(nested_value, f"{path}[{index}]")


def validate_model_options(options: Any) -> dict:
    if not isinstance(options, dict):
        raise ValueError("options must be an object")
    _scan_forbidden_option_keys(options)
    unknown = sorted(set(options) - ALLOWED_MODEL_OPTIONS)
    if unknown:
        raise ValueError(f"Unsupported model option: {unknown[0]}")
    validated = {}
    for key, value in options.items():
        if key in {"temperature", "top_p", "timeout_seconds", "frequency_penalty", "presence_penalty"}:
            if not isinstance(value, (int, float)) or isinstance(value, bool):
                raise ValueError(f"Model option {key} must be a number")
        elif key in {"max_tokens", "seed"}:
            if not isinstance(value, int) or isinstance(value, bool):
                raise ValueError(f"Model option {key} must be an integer")
        elif key == "stop":
            if isinstance(value, str):
                pass
            elif isinstance(value, list) and all(isinstance(item, str) for item in value):
                value = list(value)
            else:
                raise ValueError("Model option stop must be a string or list of strings")
        if isinstance(value, (dict, list)) and key != "stop":
            raise ValueError(f"Model option {key} must be flat")
        validated[key] = value
    return validated


def _configured_secret() -> str:
    secret = os.environ.get("MODEL_CONFIG_ENCRYPTION_KEY") or os.environ.get("SECRET_KEY")
    if not secret:
        raise ModelConfigSecurityError(
            "MODEL_CONFIG_ENCRYPTION_KEY or an explicitly configured SECRET_KEY is required"
        )
    return secret


def _fernet() -> Fernet:
    secret = _configured_secret().encode("utf-8")
    try:
        return Fernet(secret)
    except (TypeError, ValueError):
        return Fernet(base64.urlsafe_b64encode(hashlib.sha256(secret).digest()))


def encrypt_api_key(api_key: str) -> str:
    if not api_key:
        return ""
    token = _fernet().encrypt(api_key.encode("utf-8")).decode("ascii")
    return f"{CIPHERTEXT_PREFIX}{token}"


def decrypt_api_key(ciphertext: str) -> str:
    if not ciphertext:
        return ""
    if not ciphertext.startswith(CIPHERTEXT_PREFIX):
        raise ModelConfigSecurityError("Unsupported or plaintext model credential")
    token = ciphertext[len(CIPHERTEXT_PREFIX):]
    try:
        return _fernet().decrypt(token.encode("ascii")).decode("utf-8")
    except (InvalidToken, UnicodeDecodeError, ValueError) as exc:
        raise ModelConfigSecurityError("Unable to decrypt model credential") from exc


class ConfigRepository:
    def __init__(self, database=None, url_policy=None):
        self.database = database or db
        self.url_policy = url_policy or URLPolicy()

    def list(self, user_id: int) -> list[dict]:
        rows = self.database.fetch_all(
            "SELECT * FROM model_configs WHERE user_id = ? ORDER BY id",
            (user_id,),
        )
        return [self.to_safe_dto(row) for row in rows]

    def get_row(self, config_id: int, user_id: int, enabled_only: bool = False) -> dict:
        enabled_clause = " AND is_enabled = 1" if enabled_only else ""
        row = self.database.fetch_one(
            f"SELECT * FROM model_configs WHERE id = ? AND user_id = ?{enabled_clause}",
            (config_id, user_id),
        )
        if not row:
            if enabled_only:
                existing = self.database.fetch_one(
                    "SELECT id FROM model_configs WHERE id = ? AND user_id = ?",
                    (config_id, user_id),
                )
                if existing:
                    raise ConfigAccessError("Model config is not enabled")
            raise ConfigAccessError("Model config not found")
        return row

    def find_default_row(self, user_id: int, enabled_only: bool = False) -> dict | None:
        enabled_clause = " AND is_enabled = 1" if enabled_only else ""
        return self.database.fetch_one(
            f"""SELECT * FROM model_configs
                WHERE user_id = ? AND is_default = 1{enabled_clause}
                ORDER BY id LIMIT 1""",
            (user_id,),
        )

    def find_legacy_compat_row(self, user_id: int) -> dict | None:
        row = self.find_default_row(user_id)
        if row:
            return row
        return self.database.fetch_one(
            """SELECT * FROM model_configs
               WHERE user_id = ? AND config_name = ?
               ORDER BY id LIMIT 1""",
            (user_id, LEGACY_CONFIG_NAME),
        )

    def create(self, user_id: int, payload: dict) -> dict:
        data = self._normalize_create(payload)
        data["user_id"] = user_id
        now = self._timestamp()
        data["created_at"] = now
        data["updated_at"] = now
        try:
            with self.database.connection() as connection:
                if data["is_default"]:
                    connection.execute(
                        "UPDATE model_configs SET is_default = 0, updated_at = ? WHERE user_id = ?",
                        (now, user_id),
                    )
                columns = ", ".join(data)
                placeholders = ", ".join("?" for _ in data)
                cursor = connection.execute(
                    f"INSERT INTO model_configs ({columns}) VALUES ({placeholders})",
                    tuple(data.values()),
                )
                config_id = cursor.lastrowid
                row = connection.execute(
                    "SELECT * FROM model_configs WHERE id = ?", (config_id,)
                ).fetchone()
                return self.to_safe_dto(dict(row))
        except sqlite3.IntegrityError as exc:
            raise ValueError("Model config name already exists") from exc

    def update(self, config_id: int, user_id: int, payload: dict) -> dict:
        current = self.get_row(config_id, user_id)
        data = self._normalize_update(payload, current)
        if not data:
            return self.to_safe_dto(current)
        now = self._timestamp()
        data["updated_at"] = now
        try:
            with self.database.connection() as connection:
                if data.get("is_default"):
                    connection.execute(
                        """UPDATE model_configs SET is_default = 0, updated_at = ?
                           WHERE user_id = ? AND id != ?""",
                        (now, user_id, config_id),
                    )
                set_clause = ", ".join(f"{key} = ?" for key in data)
                cursor = connection.execute(
                    f"UPDATE model_configs SET {set_clause} WHERE id = ? AND user_id = ?",
                    tuple(data.values()) + (config_id, user_id),
                )
                if cursor.rowcount != 1:
                    raise ConfigAccessError("Model config not found")
                row = connection.execute(
                    "SELECT * FROM model_configs WHERE id = ? AND user_id = ?",
                    (config_id, user_id),
                ).fetchone()
                return self.to_safe_dto(dict(row))
        except sqlite3.IntegrityError as exc:
            raise ValueError("Model config name already exists") from exc

    def delete(self, config_id: int, user_id: int) -> None:
        with self.database.connection() as connection:
            cursor = connection.execute(
                "DELETE FROM model_configs WHERE id = ? AND user_id = ?",
                (config_id, user_id),
            )
            if cursor.rowcount != 1:
                raise ConfigAccessError("Model config not found")

    def resolve_runtime(self, user_id: int, config_id: int | None = None) -> dict:
        if config_id is None:
            row = self.find_default_row(user_id, enabled_only=True)
            if not row:
                raise ConfigAccessError("No enabled default model config")
        else:
            row = self.get_row(config_id, user_id, enabled_only=True)
        try:
            api_key = decrypt_api_key(row.get("api_key_ciphertext") or "")
        except ModelConfigSecurityError as exc:
            log.error("Model credential is unavailable for config %s", row.get("id"))
            raise ConfigAccessError("Model credential is unavailable") from exc
        try:
            options = validate_model_options(load_options(row.get("options_json")))
        except ValueError as exc:
            raise ConfigAccessError("Model config options are invalid") from exc
        return {
            **row,
            "base_url": "" if str(row.get("provider_key") or "").casefold() == "codebuddy"
            else (row.get("base_url") or "").rstrip("/"),
            "api_key": api_key,
            "options": options,
        }

    def load_default_runtime(self, user_id: int) -> dict | None:
        try:
            runtime = self.resolve_runtime(user_id)
        except ConfigAccessError:
            return None
        return {
            **runtime,
            "provider": runtime["provider_key"],
            "model": runtime["model_name"],
        }

    @staticmethod
    def to_safe_dto(row: dict) -> dict:
        try:
            safe_options = validate_model_options(load_options(row.get("options_json")))
        except ValueError:
            safe_options = {}
        return {
            "id": row["id"],
            "user_id": row["user_id"],
            "config_name": row["config_name"],
            "provider_key": row["provider_key"],
            "base_url": "" if str(row.get("provider_key") or "").casefold() == "codebuddy"
            else row["base_url"],
            "model_name": row["model_name"],
            "options": safe_options,
            "is_default": bool(row.get("is_default")),
            "is_enabled": bool(row.get("is_enabled")),
            "has_api_key": bool(row.get("api_key_ciphertext")),
            "created_at": row.get("created_at"),
            "updated_at": row.get("updated_at"),
        }

    def _normalize_create(self, payload: dict) -> dict:
        required = ("config_name", "provider_key", "model_name")
        values = {}
        for key in required:
            value = payload.get(key)
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"{key} is required")
            values[key] = value.strip()
        base_url = payload.get("base_url", "")
        if not isinstance(base_url, str):
            raise ValueError("base_url must be a string")
        if values["provider_key"].casefold() == "codebuddy":
            if base_url.strip():
                raise ValueError("CodeBuddy custom base_url is not supported")
            values["base_url"] = ""
        else:
            if not base_url.strip():
                raise ValueError("base_url is required")
            values["base_url"] = self.url_policy.validate_storage(
                base_url.strip().rstrip("/"), values["provider_key"]
            )
        values["api_key_ciphertext"] = encrypt_api_key(str(payload.get("api_key") or "").strip())
        values["options_json"] = self._encode_options(payload.get("options", {}))
        values["is_default"] = 1 if self._as_bool(payload.get("is_default", False)) else 0
        values["is_enabled"] = 1 if self._as_bool(payload.get("is_enabled", True)) else 0
        return values

    def _normalize_update(self, payload: dict, current: dict) -> dict:
        data = {}
        for key in ("config_name", "provider_key", "model_name"):
            if key not in payload:
                continue
            value = payload[key]
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"{key} cannot be empty")
            data[key] = value.strip()
        provider_key = data.get("provider_key", current["provider_key"])
        if provider_key.casefold() == "codebuddy":
            submitted_base_url = payload.get("base_url", "")
            if not isinstance(submitted_base_url, str):
                raise ValueError("base_url must be a string")
            if submitted_base_url.strip():
                raise ValueError("CodeBuddy custom base_url is not supported")
            if current.get("base_url") or "provider_key" in data or "base_url" in payload:
                data["base_url"] = ""
        elif "base_url" in payload:
            base_url = payload["base_url"]
            if not isinstance(base_url, str) or not base_url.strip():
                raise ValueError("base_url cannot be empty")
            data["base_url"] = self.url_policy.validate_storage(
                base_url.strip().rstrip("/"), provider_key
            )
        elif "provider_key" in data:
            if not current.get("base_url"):
                raise ValueError("base_url is required")
            self.url_policy.validate_storage(current["base_url"], provider_key)
        if "api_key" in payload:
            data["api_key_ciphertext"] = encrypt_api_key(str(payload.get("api_key") or "").strip())
        if "options" in payload:
            data["options_json"] = self._encode_options(payload["options"])
        if "is_default" in payload:
            data["is_default"] = 1 if self._as_bool(payload["is_default"]) else 0
        if "is_enabled" in payload:
            data["is_enabled"] = 1 if self._as_bool(payload["is_enabled"]) else 0
        return data

    @staticmethod
    def _encode_options(options: Any) -> str:
        return json.dumps(validate_model_options(options), ensure_ascii=False, sort_keys=True)

    @staticmethod
    def _as_bool(value: Any) -> bool:
        if isinstance(value, bool):
            return value
        if value in (0, 1):
            return bool(value)
        raise ValueError("Boolean model config fields must be true or false")

    @staticmethod
    def _timestamp() -> str:
        return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def find_default_model_config_row(
    user_id: int,
    database=None,
    enabled_only: bool = False,
) -> dict | None:
    return ConfigRepository(database).find_default_row(user_id, enabled_only=enabled_only)


def find_legacy_compat_config_row(user_id: int, database=None) -> dict | None:
    return ConfigRepository(database).find_legacy_compat_row(user_id)


def load_default_model_config(user_id: int, database=None) -> dict | None:
    return ConfigRepository(database).load_default_runtime(user_id)
