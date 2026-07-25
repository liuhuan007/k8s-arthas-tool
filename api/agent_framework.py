"""Gone compatibility API for the former public Diagnosis Role Framework."""

from flask import Blueprint, jsonify

from api.auth import login_required


agent_fw_bp = Blueprint("agent_framework", __name__, url_prefix="/api/agent-fw")


def init_agent_framework(*_args, **_kwargs):
    """Compatibility no-op; the Diagnosis Role Framework is internal infrastructure."""
    return None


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
    response.headers["Warning"] = '299 - "Diagnosis Role Framework product API removed"'
    return response


@agent_fw_bp.route("/list", methods=["GET"])
@login_required
def list_agents():
    return _gone_response()


@agent_fw_bp.route("/chat", methods=["POST"])
@login_required
def agent_chat():
    return _gone_response()


@agent_fw_bp.route("/stream", methods=["POST"])
@login_required
def agent_stream():
    return _gone_response()
