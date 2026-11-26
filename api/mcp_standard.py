"""
MCP Standard API — Flask HTTP Bridge

提供 HTTP 端点，让远程 AI 客户端通过标准 HTTP 调用 MCP Tools。
内部调用 services/mcp_server.py 的 execute_tool()。

端点:
  GET  /api/mcp/v1/tools              列出所有 MCP Tools
  POST /api/mcp/v1/tools/<name>/call  调用指定 Tool
"""
import json
import logging
from flask import Blueprint, request, jsonify
from flask_login import login_required, current_user

import api.mcp_proxy as mcp_policy
from services.mcp_server import TOOLS, execute_tool

log = logging.getLogger(__name__)

mcp_std_bp = Blueprint('mcp_standard', __name__)


@mcp_std_bp.route('/api/mcp/v1/tools', methods=['GET'])
@login_required
def list_tools():
    """List only tools allowed by an owned stable-scope MCP token."""
    entry, resolution, error_response = _authorized_token(
        {'token_id': request.args.get('token_id')},
        resolve_target=False,
    )
    if error_response:
        return error_response
    allowed = set(mcp_policy._persisted_allowed_tools(entry) or [])
    tools = [_sanitize_tool(tool) for tool in TOOLS if tool.get('name') in allowed]
    return jsonify({
        "tools": tools,
        "count": len(tools),
        "server": "arthas-diagnosis",
        "scope_key": resolution.get('stable_scope_binding') or resolution.get('stable_scope_key'),
    })


@mcp_std_bp.route('/api/mcp/v1/tools/<tool_name>/call', methods=['POST'])
@login_required
def call_tool(tool_name):
    """调用指定 MCP Tool

    请求体: { "connection_id": "...", ...其他参数 }
    响应:   { "result": "..." }
    """
    import asyncio

    valid_names = {t["name"] for t in TOOLS}
    if tool_name not in valid_names:
        return jsonify({"error": f"未知工具: {tool_name}"}), 404

    d = request.json or {}
    entry, resolution, error_response = _authorized_token(d, tool_name=tool_name)
    if error_response:
        return error_response
    arguments = {
        key: value
        for key, value in d.items()
        if key not in {'token_id', 'connection_id', 'user_id'}
    }
    from services.mcp_server import _EVIDENCE_HUB_TOOLS
    if tool_name in _EVIDENCE_HUB_TOOLS:
        arguments['user_id'] = int(current_user.id)
    else:
        arguments['connection_id'] = resolution['connection_id']

    try:
        result = asyncio.run(execute_tool(tool_name, arguments))
        return jsonify({"result": result, "tool": tool_name})
    except Exception as e:
        log.error("MCP tool '%s' 调用失败: %s", tool_name, e, exc_info=True)
        return jsonify({
            "error": {
                "status": "failed",
                "reason_code": "tool_execution_failed",
                "message": "工具执行失败，请查看服务端日志。",
            },
            "tool": tool_name,
        }), 500


@mcp_std_bp.route('/api/mcp/v1/execute', methods=['POST'])
@login_required
def execute_batch():
    """Reject the legacy alternate batch dispatcher.

    MCP calls must use the single-tool route so token, stable scope, allowlist,
    target resolution and tool identity are evaluated once through one path.
    """
    return jsonify({"error": "batch MCP execution is not supported"}), 400


def _authorized_token(payload, tool_name='', resolve_target=True):
    token_id = payload.get('token_id') if isinstance(payload, dict) else None
    if token_id in (None, ''):
        return None, None, (jsonify({'error': 'token_id 必填'}), 400)
    entry = mcp_policy.get_user_mcp_token(current_user.id, token_id)
    if not entry:
        return None, None, (jsonify({'error': 'MCP token 不存在或无权访问'}), 404)
    if not entry.get('is_active'):
        return None, None, (jsonify({'error': 'MCP token 未启用'}), 401)
    if mcp_policy._token_is_expired(entry):
        return None, None, (jsonify({'error': 'MCP token 已过期'}), 401)
    allowed_tools = mcp_policy._persisted_allowed_tools(entry)
    if not allowed_tools:
        return None, None, (jsonify({'error': 'MCP token allowlist 无效'}), 403)
    if tool_name and tool_name not in allowed_tools:
        return None, None, (jsonify({'error': f'{tool_name} 不在 token allowlist'}), 403)

    stable_scope, scope_error = mcp_policy.resolve_mcp_token_scope(entry)
    if scope_error:
        return None, None, (jsonify({
            'error': {'code': 'mcp_scope_invalid', 'message': scope_error},
        }), 409)

    from services.mcp_server import _EVIDENCE_HUB_TOOLS
    if not resolve_target or tool_name in _EVIDENCE_HUB_TOOLS:
        binding = mcp_policy.canonical_mcp_scope_binding(stable_scope)
        return entry, {
            'connection_id': None,
            'stable_scope_key': binding,
            'stable_scope_binding': binding,
        }, None

    resolution, resolution_error = mcp_policy.resolve_mcp_token_connection(entry)
    if not resolution:
        forbidden = str(resolution_error or '').startswith('forbidden:')
        return None, None, (jsonify({
            'error': {
                'code': 'mcp_scope_forbidden' if forbidden else 'mcp_scope_target_unavailable',
                'message': resolution_error or 'MCP scope target unavailable',
            },
        }), 403 if forbidden else 409)
    return entry, resolution, None


def _sanitize_tool(tool):
    sanitized = json.loads(json.dumps(tool))
    schema = sanitized.get('inputSchema') or {}
    properties = schema.get('properties') if isinstance(schema, dict) else None
    if isinstance(properties, dict):
        properties.pop('connection_id', None)
    required = schema.get('required') if isinstance(schema, dict) else None
    if isinstance(required, list):
        schema['required'] = [name for name in required if name != 'connection_id']
    return sanitized
