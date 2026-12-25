#!/usr/bin/env python3
"""Model Gateway configuration compatibility APIs and gone chat routes."""

import json
import logging
import urllib.error
import urllib.request

from flask import Blueprint, jsonify, request
from flask_login import current_user, login_required

from models.db import db
from services.model_gateway import ModelClient
from services.model_gateway.config_repository import ConfigRepository


log = logging.getLogger(__name__)
ai_bp = Blueprint("ai_chat", __name__)


def _config_repository():
    return ConfigRepository(db)


def _default_model_config_row(user_id):
    return _config_repository().find_default_row(user_id)


def _runtime_model_config(user_id):
    return _config_repository().load_default_runtime(user_id)


def _request_model_options(payload, existing=None):
    options = dict(existing or {})
    submitted = payload.get("options")
    if isinstance(submitted, dict):
        options = dict(submitted)
    for key in ("temperature", "max_tokens", "top_p", "timeout_seconds"):
        if key in payload:
            options[key] = payload[key]
    return options


def _gone_response():
    response = jsonify(
        {
            "deprecated": True,
            "error": "endpoint_gone",
            "replacement": "/api/agent/*",
        }
    )
    response.status_code = 410
    response.headers["Deprecation"] = "true"
    response.headers["Link"] = '</api/agent/>; rel="successor-version"'
    response.headers["Warning"] = '299 - "Free-form AI product API removed"'
    return response


@ai_bp.route("/api/ai/config", methods=["GET"])
@login_required
def get_ai_config():
    row = _default_model_config_row(current_user.id)
    if not row:
        return jsonify({"config": None})

    config = {
        "id": row["id"],
        "user_id": row["user_id"],
        "base_url": row["base_url"],
        "model": row["model_name"],
        "provider": row["provider_key"],
        "api_key_masked": "***" if row.get("api_key_ciphertext") else "",
        "options": ConfigRepository.to_safe_dto(row)["options"],
        "system_prompt": "",
        "created_at": row.get("created_at"),
        "updated_at": row.get("updated_at"),
    }
    return jsonify({"config": config})


@ai_bp.route("/api/ai/config", methods=["POST"])
@login_required
def save_ai_config():
    payload = request.json or {}
    api_key = payload.get("api_key", "").strip()
    base_url = payload.get("base_url", "").strip().rstrip("/")
    model = payload.get("model", "").strip()
    provider = payload.get("provider", "").strip()

    if not base_url:
        return jsonify({"error": "API Base URL 不能为空"}), 400
    if not model:
        return jsonify({"error": "模型名称不能为空"}), 400

    repository = _config_repository()
    existing = repository.find_legacy_compat_row(current_user.id)
    is_ollama = provider == "ollama" or "ollama" in base_url.lower()
    existing_ciphertext = existing.get("api_key_ciphertext") if existing else ""
    if not api_key and not existing_ciphertext and not is_ollama:
        return jsonify({"error": "API Key 不能为空（Ollama 本地模型可留空）"}), 400

    data = {
        "base_url": base_url,
        "model_name": model,
        "provider_key": provider or ("ollama" if is_ollama else "openai"),
        "options": _request_model_options(
            payload,
            ConfigRepository.to_safe_dto(existing)["options"] if existing else None,
        ),
        "is_default": True,
        "is_enabled": True,
    }
    if api_key:
        data["api_key"] = api_key

    try:
        if existing:
            repository.update(existing["id"], current_user.id, data)
        else:
            data["config_name"] = "legacy-default"
            repository.create(current_user.id, data)
    except Exception as exc:
        log.error("Legacy model config save failed: %s", exc)
        return jsonify({"error": "模型凭据加密未配置"}), 503

    from services.audit_service import AuditService

    AuditService._log_raw(
        current_user.id,
        "model_config_saved",
        "model_config",
        f"model_config:user_{current_user.id}",
        f"更新 AI 配置: model={model}, provider={provider}, base_url={base_url}",
    )
    return jsonify({"ok": True})


@ai_bp.route("/api/ai/config/test", methods=["POST"])
@login_required
def test_ai_config():
    payload = request.json or {}
    api_key = payload.get("api_key", "").strip()
    base_url = payload.get("base_url", "").strip().rstrip("/")
    model = payload.get("model", "").strip()
    if not base_url or not model:
        return jsonify({"error": "参数不完整"}), 400

    provider = payload.get("provider", "").strip() or (
        "ollama"
        if "ollama" in base_url.lower() or "localhost:11434" in base_url
        else "openai"
    )
    try:
        client = ModelClient(
            {
                "provider_key": provider,
                "base_url": base_url,
                "model_name": model,
                "api_key": api_key,
                "options": {"max_tokens": 10, "timeout_seconds": 30},
            }
        )
        response = client.complete(
            messages=[{"role": "user", "content": "Hi, reply with just 'OK'."}]
        )
        return jsonify({"ok": True, "response": response.content})
    except Exception as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400


@ai_bp.route("/api/ai/providers", methods=["GET"])
@login_required
def get_ai_providers():
    return jsonify(
        {
            "providers": [
                {
                    "id": "deepseek",
                    "name": "DeepSeek",
                    "base_url": "https://api.deepseek.com/v1",
                    "models": ["deepseek-chat", "deepseek-reasoner"],
                    "needs_key": True,
                },
                {
                    "id": "qwen",
                    "name": "通义千问",
                    "base_url": "https://dashscope.aliyuncs.com/compatible-mode/v1",
                    "models": ["qwen3-max", "qwen-plus", "qwen-turbo"],
                    "needs_key": True,
                },
                {
                    "id": "openai",
                    "name": "OpenAI",
                    "base_url": "https://api.openai.com/v1",
                    "models": ["gpt-4o", "gpt-4o-mini"],
                    "needs_key": True,
                },
                {
                    "id": "newapi",
                    "name": "NewAPI / OpenAI 兼容中转站",
                    "base_url": "http://127.0.0.1:3000/v1",
                    "models": ["gpt-4o-mini", "deepseek-chat", "qwen-plus"],
                    "needs_key": True,
                },
                {
                    "id": "moonshot",
                    "name": "月之暗面 (Kimi)",
                    "base_url": "https://api.moonshot.cn/v1",
                    "models": ["kimi-k2.5", "moonshot-v1-128k"],
                    "needs_key": True,
                },
                {
                    "id": "zhipu",
                    "name": "智谱 AI (GLM)",
                    "base_url": "https://open.bigmodel.cn/api/paas/v4",
                    "models": ["glm-5", "glm-4.5-air"],
                    "needs_key": True,
                },
                {
                    "id": "ollama",
                    "name": "Ollama (本地)",
                    "base_url": "http://localhost:11434/v1",
                    "models": ["qwen2.5:7b", "llama3.1:8b"],
                    "needs_key": False,
                },
            ]
        }
    )


@ai_bp.route("/api/ai/ollama/models", methods=["GET"])
@login_required
def list_ollama_models():
    base_url = request.args.get("base_url", "http://localhost:11434").rstrip("/")
    try:
        req = urllib.request.Request(f"{base_url}/api/tags", method="GET")
        req.add_header("Accept", "application/json")
        with urllib.request.urlopen(req, timeout=5) as response:
            result = json.loads(response.read().decode("utf-8"))
        models = [
            {
                "name": model.get("name", ""),
                "size": model.get("size", 0),
                "modified_at": model.get("modified_at", ""),
            }
            for model in result.get("models", [])
        ]
        return jsonify({"ok": True, "models": models})
    except urllib.error.URLError:
        return jsonify(
            {
                "ok": False,
                "error": f"无法连接 Ollama 服务 ({base_url})，请确认 Ollama 已启动",
            }
        ), 400
    except Exception as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400


@ai_bp.route("/api/ai/chat", methods=["POST"])
@login_required
def ai_chat():
    return _gone_response()


@ai_bp.route("/api/ai/chat/history", methods=["GET"])
@login_required
def get_chat_history():
    return _gone_response()


@ai_bp.route("/api/ai/chat/history", methods=["DELETE"])
@login_required
def clear_chat_history():
    return _gone_response()


@ai_bp.route("/api/ai/explain", methods=["POST"])
@login_required
def ai_explain_command():
    return _gone_response()


@ai_bp.route("/api/ai/summarize", methods=["POST"])
@login_required
def ai_summarize_result():
    return _gone_response()


@ai_bp.route("/api/ai/suggest", methods=["POST"])
@login_required
def ai_suggest_solutions():
    return _gone_response()


@ai_bp.route("/api/ai/cases", methods=["GET"])
@login_required
def ai_get_cases():
    return _gone_response()


def init_ai_tables():
    """Compatibility no-op; Database.initialize() owns the final schema."""
    return None
