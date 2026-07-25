#!/usr/bin/env python3
"""Compatibility re-exports for callers not yet migrated to Model Gateway."""

from services.model_gateway.config_repository import (
    CIPHERTEXT_PREFIX,
    LEGACY_CONFIG_NAME,
    ModelConfigSecurityError,
    decrypt_api_key,
    encrypt_api_key,
    find_default_model_config_row,
    find_legacy_compat_config_row,
    load_default_model_config,
    load_options,
)

__all__ = [
    "CIPHERTEXT_PREFIX",
    "LEGACY_CONFIG_NAME",
    "ModelConfigSecurityError",
    "decrypt_api_key",
    "encrypt_api_key",
    "find_default_model_config_row",
    "find_legacy_compat_config_row",
    "load_default_model_config",
    "load_options",
]
