"""Authenticated model provider and configuration APIs."""

from flask import Blueprint, jsonify, request
from flask_login import current_user, login_required

from services.model_gateway import (
    ConfigAccessError,
    ModelGatewayError,
    ProviderNotFoundError,
    get_config_repository,
    get_model_gateway,
    get_provider_registry,
    initialize_model_gateway,
)


model_gateway_bp = Blueprint("model_gateway", __name__)

ALLOWED_FIELDS = {
    "config_name",
    "provider_key",
    "base_url",
    "model_name",
    "api_key",
    "options",
    "is_default",
    "is_enabled",
}
FORBIDDEN_FIELDS = {
    "system_prompt",
    "tools",
    "tool_choice",
    "functions",
    "function_call",
    "messages",
    "agent",
    "agent_id",
    "session",
    "session_id",
    "execution",
    "execution_mode",
    "diagnosis_plan",
    "diagnosisPlan",
    "evidence",
    "report",
    "memory",
}


def init_model_gateway(database=None, repository=None, gateway=None, registry=None):
    return initialize_model_gateway(
        database=database,
        repository=repository,
        gateway=gateway,
        registry=registry,
    )


def _request_payload():
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        raise ValueError("JSON object body is required")
    forbidden = sorted(
        key
        for key in payload
        if key in FORBIDDEN_FIELDS
        or key.lower().startswith(("agent_", "session_", "execution_"))
    )
    if forbidden:
        return None, forbidden
    unknown = sorted(set(payload) - ALLOWED_FIELDS)
    if unknown:
        raise ValueError(f"Unsupported model config fields: {', '.join(unknown)}")
    return payload, []


def _error_response(exc):
    if isinstance(exc, ConfigAccessError):
        return jsonify({"error": str(exc)}), 404
    if isinstance(exc, ProviderNotFoundError):
        return jsonify({"error": str(exc)}), 400
    if isinstance(exc, ValueError):
        return jsonify({"error": str(exc)}), 400
    if isinstance(exc, ModelGatewayError):
        return jsonify({"error": str(exc)}), 502
    return jsonify({"error": "Model configuration operation failed"}), 500


@model_gateway_bp.route("/api/models/providers", methods=["GET"])
@login_required
def list_model_providers():
    return jsonify({"providers": get_provider_registry().describe()})


@model_gateway_bp.route("/api/models/configs", methods=["GET"])
@login_required
def list_model_configs():
    return jsonify({"configs": get_config_repository().list(current_user.id)})


@model_gateway_bp.route("/api/models/configs", methods=["POST"])
@login_required
def create_model_config():
    try:
        payload, forbidden = _request_payload()
        if forbidden:
            return jsonify({
                "error": "Agent, session, execution, system prompt, and tool fields are not model config fields",
                "forbidden_fields": forbidden,
            }), 400
        get_provider_registry().get(payload.get("provider_key"))
        config = get_config_repository().create(current_user.id, payload)
        return jsonify({"config": config}), 201
    except Exception as exc:
        return _error_response(exc)


@model_gateway_bp.route("/api/models/configs/<int:config_id>", methods=["PUT"])
@login_required
def update_model_config(config_id: int):
    try:
        payload, forbidden = _request_payload()
        if forbidden:
            return jsonify({
                "error": "Agent, session, execution, system prompt, and tool fields are not model config fields",
                "forbidden_fields": forbidden,
            }), 400
        if "provider_key" in payload:
            get_provider_registry().get(payload["provider_key"])
        config = get_config_repository().update(config_id, current_user.id, payload)
        return jsonify({"config": config})
    except Exception as exc:
        return _error_response(exc)


@model_gateway_bp.route("/api/models/configs/<int:config_id>", methods=["DELETE"])
@login_required
def delete_model_config(config_id: int):
    try:
        get_config_repository().delete(config_id, current_user.id)
        return jsonify({"ok": True})
    except Exception as exc:
        return _error_response(exc)


@model_gateway_bp.route("/api/models/configs/<int:config_id>/test", methods=["POST"])
@login_required
def test_model_config(config_id: int):
    try:
        result = get_model_gateway().test_connection(config_id, current_user.id)
        return jsonify({"result": result})
    except Exception as exc:
        return _error_response(exc)
