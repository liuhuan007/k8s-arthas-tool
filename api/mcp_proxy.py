#!/usr/bin/env python3
"""
MCP 代理蓝图 — 方案 C：后端代理层

架构：
  AI 客户端 (Claude Desktop / Cherry Studio / Cline)
       │
       ▼
  Flask 后端 /mcp/{token}/... (认证 + 用户隔离)
       │
       ▼
  Pod 内 Arthas MCP Server (8563/mcp)

核心功能：
  1. Token 管理 — 每个用户可生成 MCP 接入 Token
  2. MCP 请求代理 — 将 AI 客户端的 MCP 请求转发到对应 Pod 的 Arthas MCP
  3. Scope 管理 — Token 持久绑定稳定 scope，运行时解析当前 Arthas 连接
"""
import hashlib
import json
import logging
import re
import secrets
import time
import urllib.request
from datetime import datetime, timezone
from flask import Blueprint, request, jsonify, Response, current_app
from flask_login import login_required, current_user

from models.db import db
from backend import ArthasConnection, PodTarget
from backend.core.arthas_executor import ArthasCommandExecutor
from services.agent_harness.contracts import DiagnosisScope
from services.agent_harness.entry_safety import (
    GOVERNED_ACTION_REQUIRED,
    contains_mcp_execution_override,
)

log = logging.getLogger(__name__)

mcp_bp = Blueprint('mcp_proxy', __name__)

SAFE_DEFAULT_ALLOWED_TOOLS = (
    'arthas_get_dashboard',
    'arthas_analyze_threads',
)
_MCP_METHOD_ALIASES = {
    'tools/call': 'tools/call',
    'tools/call/stream': 'tools/call',
    'mcp_tools_call': 'tools/call',
    'tools/list': 'tools/list',
    'tools.list': 'tools/list',
    'tools/list/v2': 'tools/list',
    'mcp_tools_list': 'tools/list',
}
_POD_BACKED_SCOPE_TYPES = frozenset({'service', 'workload', 'pod'})
_MCP_SCOPE_FIELDS = {
    'service': ('cluster_name', 'namespace', 'service_name', 'container_name'),
    'workload': (
        'cluster_name', 'namespace', 'workload_kind', 'workload_name', 'container_name'
    ),
    'pod': ('cluster_name', 'namespace', 'pod_name', 'container_name'),
    'node': ('cluster_name', 'node_name'),
    'cluster': ('cluster_name',),
    'incident': ('incident_id',),
}
_MCP_PUBLIC_SECRET_MARKERS = (
    'accesskey',
    'apikey',
    'authorization',
    'connection',
    'credential',
    'password',
    'privatekey',
    'secret',
    'token',
)


def _canonical_mcp_method(method):
    if not isinstance(method, str):
        return None
    return _MCP_METHOD_ALIASES.get(method.strip())


def _is_tool_call_shaped_method(method):
    if not isinstance(method, str):
        return False
    normalized = method.strip().lower()
    if not normalized:
        return False
    parts = [part for part in re.split(r'[^a-z0-9]+', normalized) if part]
    has_tool = any(part in {'tool', 'tools', 'mcp'} for part in parts) or 'tool' in normalized
    has_call = any(
        part in {'call', 'execute', 'invoke', 'run'}
        for part in parts
    ) or any(marker in normalized for marker in ('call', 'execute', 'invoke'))
    return has_tool and has_call


def _is_tool_discovery_shaped_method(method):
    if not isinstance(method, str):
        return False
    normalized = method.strip().lower()
    if not normalized:
        return False
    parts = [part for part in re.split(r'[^a-z0-9]+', normalized) if part]
    has_tool = any(part in {'tool', 'tools', 'mcp'} for part in parts) or 'tool' in normalized
    has_discovery = any(
        part in {'list', 'discover', 'discovery', 'catalog'}
        for part in parts
    ) or any(marker in normalized for marker in ('list', 'discover', 'catalog'))
    return has_tool and has_discovery


def _scope_requires_container(scope):
    return (
        isinstance(scope, DiagnosisScope)
        and scope.scope_type in _POD_BACKED_SCOPE_TYPES
        and not str(scope.container_name or '').strip()
    )


def _json_object(value):
    if isinstance(value, dict):
        return value
    if isinstance(value, str):
        try:
            parsed = json.loads(value or '{}')
        except (TypeError, ValueError):
            return {}
        return parsed if isinstance(parsed, dict) else {}
    return {}


def _json_list(value):
    if isinstance(value, list):
        return value
    if isinstance(value, str):
        try:
            parsed = json.loads(value or '[]')
        except (TypeError, ValueError):
            return []
        return parsed if isinstance(parsed, list) else []
    return []


def _validated_allowed_tools(value):
    if not isinstance(value, list) or not value:
        return None
    tools = []
    for item in value:
        if not isinstance(item, str) or not item.strip():
            return None
        tool_name = item.strip()
        if tool_name not in tools:
            tools.append(tool_name)
    return tools


def _request_allowed_tools(payload, use_safe_default=False):
    supplied = 'allowed_tools' in payload or 'allowed_tools_json' in payload
    if not supplied:
        return list(SAFE_DEFAULT_ALLOWED_TOOLS) if use_safe_default else None, None
    value = payload.get('allowed_tools') if 'allowed_tools' in payload else payload.get('allowed_tools_json')
    tools = _validated_allowed_tools(value)
    if tools is None:
        return None, 'allowed_tools must be a non-empty list of tool names'
    return tools, None


def _persisted_allowed_tools(entry):
    try:
        value = json.loads(entry.get('allowed_tools_json') or '')
    except (TypeError, ValueError):
        return None
    return _validated_allowed_tools(value)


def _normalize_expires_at(value):
    if value in (None, ''):
        return None, None
    if not isinstance(value, str):
        return None, 'expires_at must be an ISO-8601 timestamp with timezone'
    text = value.strip()
    if not text.endswith('Z') and not re.search(r'[+-]\d{2}:\d{2}$', text):
        return None, 'expires_at must include Z or an explicit UTC offset'
    try:
        parsed = datetime.fromisoformat(text.replace('Z', '+00:00'))
    except ValueError:
        return None, 'expires_at must be a valid ISO-8601 timestamp'
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        return None, 'expires_at must include an explicit timezone'
    normalized = parsed.astimezone(timezone.utc).replace(microsecond=0)
    if normalized <= datetime.now(timezone.utc):
        return None, 'expires_at must be in the future'
    return normalized.isoformat().replace('+00:00', 'Z'), None


def _stored_expiry(entry):
    value = entry.get('expires_at')
    if not value:
        return None, True
    if not isinstance(value, str):
        return None, False
    text = value.strip()
    if not text.endswith('Z') and not re.search(r'[+-]\d{2}:\d{2}$', text):
        return None, False
    try:
        parsed = datetime.fromisoformat(text.replace('Z', '+00:00'))
    except ValueError:
        return None, False
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        return None, False
    return parsed.astimezone(timezone.utc), True


def _pod_scope_from_connection(connection_id):
    entry = _get_connection_entry(connection_id)
    if not entry:
        return None, None
    conn = entry.get('conn')
    target = getattr(conn, 'target', None) if conn else None
    scope = {
        'cluster_name': entry.get('cluster') or getattr(target, 'cluster_name', ''),
        'namespace': entry.get('namespace') or getattr(target, 'namespace', ''),
        'pod_name': entry.get('pod') or getattr(target, 'pod_name', ''),
        'container_name': (
            entry.get('container_name')
            or entry.get('container')
            or getattr(target, 'container', '')
            or getattr(target, 'container_name', '')
        ),
    }
    if not all(scope.get(key) for key in ('cluster_name', 'namespace', 'pod_name')):
        return None, entry
    return scope, entry


def _scope_from_request(payload):
    connection_id = (payload.get('connection_id') or '').strip()
    if connection_id:
        scope, connection_entry = _pod_scope_from_connection(connection_id)
        if not scope:
            return None, None, None, '连接不存在、无权访问或缺少稳定 Pod 标识'
        if not str(scope.get('container_name') or '').strip():
            return None, None, None, 'Pod-backed MCP scope requires container_name'
        return 'pod', scope, connection_entry, None

    scope_type = (payload.get('scope_type') or '').strip()
    scope = _json_object(payload.get('scope', payload.get('scope_json')))
    if not scope_type or not scope:
        return None, None, None, '请提供 scope_type + scope，或提供兼容 connection_id'
    embedded_scope_type = str(scope.get('scope_type') or '').strip()
    if embedded_scope_type and embedded_scope_type != scope_type:
        return None, None, None, 'scope_type 与 scope.scope_type 不一致'
    scope.pop('scope_type', None)
    try:
        diagnosis_scope = DiagnosisScope.from_dict({'scope_type': scope_type, **scope})
    except ValueError as exc:
        return None, None, None, str(exc)
    if _scope_requires_container(diagnosis_scope):
        return None, None, None, 'Pod-backed MCP scope requires container_name'
    return diagnosis_scope.scope_type, _stable_scope_payload(diagnosis_scope), None, None


def _public_token(entry):
    allowed_tools = _persisted_allowed_tools(entry)
    return {
        'id': entry['id'],
        'name': entry['name'],
        'scope_type': entry['scope_type'],
        'scope': _json_object(entry.get('scope_json')),
        'allowed_tools': allowed_tools or [],
        'allowlist_valid': allowed_tools is not None,
        'expires_at': entry.get('expires_at'),
        'is_expired': _token_is_expired(entry),
        'created_at': entry.get('created_at'),
        'last_used_at': entry.get('last_used_at'),
        'is_active': bool(entry.get('is_active')),
    }


def _token_is_expired(entry):
    expires, valid = _stored_expiry(entry)
    if not valid:
        return True
    if expires is None:
        return False
    return expires <= datetime.now(timezone.utc)


def _tool_is_allowed(entry, tool_name):
    if not isinstance(tool_name, str) or not tool_name:
        return False
    allowed_tools = _persisted_allowed_tools(entry)
    return bool(allowed_tools and tool_name in allowed_tools)


def _canonical_mcp_scope_payload(scope):
    if not isinstance(scope, DiagnosisScope):
        scope = DiagnosisScope.from_dict(scope)
    payload = {'scope_type': scope.scope_type}
    for field in _MCP_SCOPE_FIELDS[scope.scope_type]:
        value = getattr(scope, field)
        if value not in (None, ''):
            payload[field] = value
    if scope.scope_type == 'incident' and scope.related_scopes:
        related = [_canonical_mcp_scope_payload(item) for item in scope.related_scopes]
        payload['related_scopes'] = sorted(
            related,
            key=lambda item: json.dumps(item, sort_keys=True, separators=(',', ':')),
        )
    return payload


def canonical_mcp_scope_binding(scope):
    return json.dumps(
        _canonical_mcp_scope_payload(scope),
        ensure_ascii=False,
        sort_keys=True,
        separators=(',', ':'),
    )


def mcp_scopes_match(left_scope, right_scope):
    try:
        left_binding = canonical_mcp_scope_binding(left_scope)
        right_binding = canonical_mcp_scope_binding(right_scope)
    except (TypeError, ValueError):
        return False
    # canonical binding 用 ensure_ascii=False，集群/服务名可以是中文；
    # compare_digest 对含非 ASCII 的 str 会抛 TypeError，必须比较 UTF-8 字节。
    return secrets.compare_digest(
        left_binding.encode("utf-8"), right_binding.encode("utf-8")
    )


def _stable_scope_payload(scope):
    payload = _canonical_mcp_scope_payload(scope)
    payload.pop('scope_type', None)
    return payload


def _normalized_mcp_public_key(value):
    return re.sub(r'[^a-z0-9]', '', str(value or '').lower())


def _mcp_public_key_is_sensitive(value):
    normalized = _normalized_mcp_public_key(value)
    return not normalized or any(marker in normalized for marker in _MCP_PUBLIC_SECRET_MARKERS)


def _public_mcp_schema(value):
    if not isinstance(value, dict):
        return {}
    sanitized = {}
    for key, child in value.items():
        if not isinstance(key, str):
            continue
        if key == 'properties':
            if not isinstance(child, dict):
                continue
            sanitized[key] = {
                property_name: _public_mcp_schema(property_schema)
                for property_name, property_schema in child.items()
                if isinstance(property_name, str)
                and not _mcp_public_key_is_sensitive(property_name)
                and isinstance(property_schema, dict)
            }
            continue
        if key == 'required':
            if isinstance(child, list):
                sanitized[key] = [
                    item
                    for item in child
                    if isinstance(item, str) and not _mcp_public_key_is_sensitive(item)
                ]
            continue
        if isinstance(child, dict):
            sanitized[key] = _public_mcp_schema(child)
        elif isinstance(child, list):
            sanitized[key] = [
                _public_mcp_schema(item) if isinstance(item, dict) else item
                for item in child
                if item is None or isinstance(item, (dict, str, int, float, bool))
            ]
        elif child is None or isinstance(child, (str, int, float, bool)):
            sanitized[key] = child
    return sanitized


def mcp_tool_parameters_schema(tool):
    if not isinstance(tool, dict):
        return {}
    if tool.get("name") in {"profiler_cpu", "thread_dump"}:
        return _public_mcp_schema(tool.get("executionParametersSchema") or {})
    return _public_mcp_schema(tool.get("parameters_schema") or tool.get("inputSchema") or {})


def public_mcp_tool_definition(tool):
    if not isinstance(tool, dict) or not str(tool.get('name') or '').strip():
        raise ValueError('MCP tool definition is invalid')
    definition = {
        'name': str(tool.get('name') or '').strip(),
        'description': str(tool.get('description') or ''),
        'inputSchema': _public_mcp_schema(
            tool.get('inputSchema') or tool.get('parameters_schema') or {}
        ),
    }
    for key in ('category', 'version', 'risk_level', 'evidence_expectation'):
        value = tool.get(key)
        if value is None or isinstance(value, (str, int, float, bool, list, dict)):
            if value not in (None, '', [], {}):
                definition[key] = value
    return definition


def _mcp_revision_expiry(value):
    if value in (None, ''):
        return ''
    text = str(value).strip()
    try:
        parsed = datetime.fromisoformat(text.replace('Z', '+00:00'))
    except ValueError:
        return text
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        return text
    return parsed.astimezone(timezone.utc).isoformat()


def _mcp_revision_allowlist(registration):
    raw = registration.get('allowed_tools_json')
    if isinstance(raw, str):
        try:
            raw = json.loads(raw or '[]')
        except (TypeError, ValueError):
            raw = []
    if not isinstance(raw, (list, tuple)):
        raw = registration.get('allowed_tools') or []
    return sorted({
        item.strip()
        for item in raw
        if isinstance(item, str) and item.strip()
    })


def mcp_source_revision_semantics(registration, tool):
    if not isinstance(registration, dict):
        raise ValueError('MCP registration is invalid')
    scope_data = _json_object(registration.get('scope_json'))
    scope_data.setdefault('scope_type', registration.get('scope_type'))
    scope = DiagnosisScope.from_dict(scope_data)
    semantics = {
        'source': 'mcp_tool',
        'registration_id': str(registration.get('id') or registration.get('registration_id') or ''),
        'owner_user_id': registration.get('user_id') or registration.get('owner_user_id'),
        'is_active': bool(registration.get('is_active')),
        'expires_at': _mcp_revision_expiry(registration.get('expires_at')),
        'stable_scope_binding': canonical_mcp_scope_binding(scope),
        'allowed_tools': _mcp_revision_allowlist(registration),
        'tool': public_mcp_tool_definition(tool),
    }
    if isinstance(tool, dict) and tool.get('executionParametersSchema') is not None:
        semantics['executionParametersSchema'] = _public_mcp_schema(
            tool['executionParametersSchema']
        )
    return semantics


def mcp_source_revision_digest(registration, tool):
    payload = json.dumps(
        mcp_source_revision_semantics(registration, tool),
        ensure_ascii=False,
        sort_keys=True,
        separators=(',', ':'),
        allow_nan=False,
    )
    return hashlib.sha256(payload.encode('utf-8')).hexdigest()


def _token_owner_is_usable(user_id):
    from types import SimpleNamespace
    from services.agent_harness.proactive_access import is_proactive_system_user

    owner = db.fetch_one('SELECT * FROM users WHERE id = ?', (int(user_id),))
    return bool(
        owner
        and owner.get('status') == 'active'
        and not is_proactive_system_user(SimpleNamespace(**owner))
    )


def get_user_mcp_token(user_id, token_id):
    try:
        normalized_id = int(token_id)
    except (TypeError, ValueError):
        return None
    return db.fetch_one(
        'SELECT * FROM mcp_tokens WHERE id = ? AND user_id = ?',
        (normalized_id, user_id),
    )


def list_user_mcp_registrations(user_id):
    """Return sanitized registration metadata for CapabilityRegistry discovery."""
    rows = db.fetch_all(
        '''SELECT id, name, user_id, is_active, expires_at, scope_type,
                  scope_json, allowed_tools_json, created_at, last_used_at
           FROM mcp_tokens WHERE user_id = ? ORDER BY created_at DESC, id DESC''',
        (user_id,),
    )
    definitions = _known_mcp_tool_definitions()
    registrations = []
    for row in rows or []:
        allowed_tools = _persisted_allowed_tools(row)
        registration = {
            'id': row.get('id'),
            'name': row.get('name') or '',
            'user_id': row.get('user_id'),
            'is_active': bool(row.get('is_active')),
            'expires_at': row.get('expires_at'),
            'scope_type': row.get('scope_type'),
            'scope_json': _json_object(row.get('scope_json')),
            'allowed_tools_json': allowed_tools or [],
            'created_at': row.get('created_at'),
            'last_used_at': row.get('last_used_at'),
        }
        tools = []
        for name in allowed_tools or []:
            if name not in definitions:
                continue
            raw_tool = dict(definitions[name])
            tool = public_mcp_tool_definition(raw_tool)
            if raw_tool.get('executionParametersSchema') is not None:
                tool['executionParametersSchema'] = _public_mcp_schema(
                    raw_tool['executionParametersSchema']
                )
            tool['source_revision_digest'] = mcp_source_revision_digest(registration, raw_tool)
            tools.append(tool)
        registration['tools'] = tools
        registrations.append(registration)
    return registrations


def _known_mcp_tool_definitions():
    from services.mcp_server import TOOLS

    definitions = {
        tool['name']: dict(tool)
        for tool in TOOLS
        if isinstance(tool, dict) and tool.get('name')
    }
    for tool in PERF_MCP_TOOLS:
        if isinstance(tool, dict) and tool.get('name'):
            definitions[tool['name']] = dict(tool)
    return definitions

# ═══════════════════════════════════════════════════════════════════════════════
# Token 管理 API（需要 Flask-Login 认证）
# ═══════════════════════════════════════════════════════════════════════════════

@mcp_bp.route('/api/mcp/tokens', methods=['GET'])
@login_required
def list_mcp_tokens():
    """列出当前用户的所有 MCP Token"""
    tokens = db.fetch_all(
        '''SELECT id, name, scope_type, scope_json, allowed_tools_json,
                  expires_at, created_at, last_used_at, is_active
           FROM mcp_tokens WHERE user_id = ? ORDER BY created_at DESC''',
        (current_user.id,)
    )
    return jsonify({"tokens": [_public_token(token) for token in (tokens or [])]})


@mcp_bp.route('/api/mcp/tokens', methods=['POST'])
@login_required
def create_mcp_token():
    """创建绑定稳定 DiagnosisScope 的 MCP Token。"""
    d = request.json or {}
    name = d.get('name', '').strip() or f"MCP-{datetime.now().strftime('%m%d%H%M')}"
    scope_type, scope, conn_entry, scope_error = _scope_from_request(d)
    if scope_error:
        return jsonify({"error": scope_error}), 400
    allowed_tools, allowlist_error = _request_allowed_tools(d, use_safe_default=True)
    if allowlist_error:
        return jsonify({"error": allowlist_error}), 400
    expires_at, expiry_error = _normalize_expires_at(d.get('expires_at'))
    if expiry_error:
        return jsonify({"error": expiry_error}), 400

    if conn_entry and conn_entry.get('db_only'):
        conn_alive = False
    elif conn_entry:
        conn = conn_entry.get('conn')
        try:
            conn_alive = conn.is_alive() if conn else False
        except Exception:
            conn_alive = False
    else:
        conn_alive = False

    token = f"mcp_{secrets.token_hex(24)}"

    db.insert('mcp_tokens', {
        'token': token,
        'name': name,
        'user_id': current_user.id,
        'is_active': 1,
        'scope_type': scope_type,
        'scope_json': json.dumps(scope, ensure_ascii=False, sort_keys=True),
        'allowed_tools_json': json.dumps(allowed_tools, ensure_ascii=False),
        'expires_at': expires_at,
        'created_at': datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
    })

    # 记录审计
    from services.audit_service import AuditService
    AuditService._log_raw(current_user.id, 'mcp_token_created', 'mcp_token',
                          name, f'创建 MCP Token: {name}，scope={scope_type}:{scope}')

    # 返回 Token 原文（仅此一次）
    result = {
        "ok": True,
        "token": token,
        "name": name,
        "scope_type": scope_type,
        "scope": scope,
        "allowed_tools": allowed_tools,
        "expires_at": expires_at,
        "is_expired": False,
    }
    if scope_type == 'pod' and not conn_alive:
        result["warning"] = "连接当前未激活，请先在 Web 界面连接 Pod 后再使用 MCP"
    elif scope_type in {'service', 'workload'}:
        result["scope_hint"] = "Token 稳定绑定 Service/Workload；调用时按当前 Ready Pod 动态解析，Pod 重启后无需重新配置。"

    return jsonify(result)


@mcp_bp.route('/api/mcp/tokens/<int:token_id>', methods=['DELETE'])
@login_required
def delete_mcp_token(token_id):
    """删除 MCP Token"""
    entry = db.fetch_one('SELECT * FROM mcp_tokens WHERE id = ? AND user_id = ?',
                         (token_id, current_user.id))
    if not entry:
        return jsonify({"error": "Token 不存在"}), 404

    db.delete('mcp_tokens', 'id = ? AND user_id = ?', (token_id, current_user.id))

    from services.audit_service import AuditService
    AuditService._log_raw(current_user.id, 'mcp_token_deleted', 'mcp_token',
                          str(token_id), f'删除 MCP Token: {entry["name"]}')

    return jsonify({"ok": True})


@mcp_bp.route('/api/mcp/tokens/<int:token_id>/toggle', methods=['POST'])
@login_required
def toggle_mcp_token(token_id):
    """启用/禁用 MCP Token"""
    entry = db.fetch_one('SELECT * FROM mcp_tokens WHERE id = ? AND user_id = ?',
                         (token_id, current_user.id))
    if not entry:
        return jsonify({"error": "Token 不存在"}), 404

    new_status = 0 if entry['is_active'] else 1
    db.update('mcp_tokens', {'is_active': new_status}, 'id = ?', (token_id,))

    return jsonify({
        "ok": True,
        "is_active": bool(new_status),
        "expires_at": entry.get('expires_at'),
        "is_expired": _token_is_expired(entry),
    })


@mcp_bp.route('/api/mcp/tokens/<int:token_id>/bind', methods=['POST'])
@login_required
def bind_mcp_token(token_id):
    """Update a token's stable scope, translating a legacy connection immediately."""
    data = request.json or {}
    entry = db.fetch_one('SELECT * FROM mcp_tokens WHERE id = ? AND user_id = ?', (token_id, current_user.id))
    if not entry:
        return jsonify({"error": "Token 不存在"}), 404

    scope_type, scope, _, scope_error = _scope_from_request(data)
    if scope_error:
        return jsonify({"error": scope_error}), 400
    update_data = {
        'scope_type': scope_type,
        'scope_json': json.dumps(scope, ensure_ascii=False, sort_keys=True),
    }
    if 'allowed_tools' in data or 'allowed_tools_json' in data:
        allowed_tools, allowlist_error = _request_allowed_tools(data)
        if allowlist_error:
            return jsonify({"error": allowlist_error}), 400
        update_data['allowed_tools_json'] = json.dumps(
            allowed_tools,
            ensure_ascii=False,
        )
    if 'expires_at' in data:
        expires_at, expiry_error = _normalize_expires_at(data.get('expires_at'))
        if expiry_error:
            return jsonify({"error": expiry_error}), 400
        update_data['expires_at'] = expires_at
    db.update('mcp_tokens', update_data, 'id = ?', (token_id,))

    # 审计日志
    from services.audit_service import AuditService
    AuditService._log_raw(current_user.id, 'mcp_token_bound', 'mcp_token', str(token_id), f'绑定 MCP Token: {entry["name"]} -> scope={scope_type}:{scope}')

    updated_entry = dict(entry)
    updated_entry.update(update_data)
    return jsonify({
        "ok": True,
        "scope_type": scope_type,
        "scope": scope,
        "expires_at": updated_entry.get('expires_at'),
        "is_expired": _token_is_expired(updated_entry),
    })

@mcp_bp.route('/api/mcp/config/<int:token_id>', methods=['GET'])
@login_required
def get_mcp_client_config(token_id):
    """生成 AI 客户端的 MCP 配置 JSON"""
    entry = db.fetch_one('SELECT * FROM mcp_tokens WHERE id = ? AND user_id = ?',
                         (token_id, current_user.id))
    if not entry:
        return jsonify({"error": "Token 不存在"}), 404
    if _token_is_expired(entry):
        return jsonify({"error": "Token 已过期", "is_expired": True}), 410

    # 构建 MCP 端点 URL
    base_url = request.host_url.rstrip('/')
    mcp_url = f"{base_url}/mcp/{entry['token']}"
    mcp_sse_url = f"{base_url}/mcp/{entry['token']}/sse"

    configs = {
        "cherry_studio_cline": {
            "mcpServers": {
                "arthas-mcp": {
                    "type": "streamableHttp",
                    "url": mcp_url,
                }
            }
        },
        "cherry_studio_sse": {
            "mcpServers": {
                "arthas-mcp": {
                    "type": "sse",
                    "url": mcp_sse_url,
                }
            }
        },
        "claude_desktop": {
            "mcpServers": {
                "arthas-mcp": {
                    "type": "streamableHttp",
                    "url": mcp_url,
                }
            }
        },
        "cursor": {
            "mcpServers": {
                "arthas-mcp": {
                    "type": "streamableHttp",
                    "url": mcp_url,
                }
            }
        },
    }

    return jsonify({
        "ok": True,
        "mcp_url": mcp_url,
        "configs": configs,
        "scope_type": entry['scope_type'],
        "scope": _json_object(entry.get('scope_json')),
        "allowed_tools": _persisted_allowed_tools(entry) or [],
        "expires_at": entry.get('expires_at'),
        "is_expired": False,
        "token_name": entry['name'],
        "is_active": bool(entry.get('is_active')),
        "hint": "将配置复制到 AI 客户端后即可使用。Token 稳定绑定 Service/Workload，调用时动态解析当前 Ready Pod；Pod 重启后无需重新配置。目标 Pod 的 Arthas 连接需处于活跃状态。",
    })


# ═══════════════════════════════════════════════════════════════════════════════
# MCP 代理端点（Token 认证，不走 Flask-Login）
# ═══════════════════════════════════════════════════════════════════════════════

def _local_mcp_tool_names():
    from services.mcp_server import _EVIDENCE_HUB_TOOLS, _GOVERNED_ARTIFACT_TOOLS

    return (
        _EVIDENCE_HUB_TOOLS
        | _GOVERNED_ARTIFACT_TOOLS
        | {tool['name'] for tool in PERF_MCP_TOOLS}
    )


def _parse_local_tool_call(params):
    """Accept one unambiguous call and reject nested execution overrides."""
    if not isinstance(params, dict) or contains_mcp_execution_override(params):
        return None
    if 'tool_calls' in params:
        tool_calls = params.get('tool_calls')
        if not isinstance(tool_calls, list) or len(tool_calls) != 1:
            return None
        tool_call = tool_calls[0]
    else:
        tool_call = params
    if not isinstance(tool_call, dict) or contains_mcp_execution_override(tool_call):
        return None

    function = tool_call.get('function')
    if function is not None and not isinstance(function, dict):
        return None
    function = function or {}
    direct_name = tool_call.get('name')
    function_name = function.get('name')
    if direct_name and function_name and direct_name != function_name:
        return None
    tool_name = direct_name or function_name
    if not isinstance(tool_name, str) or not tool_name.strip():
        return None

    argument_values = [
        tool_call[key] for key in ('input', 'arguments') if key in tool_call
    ]
    argument_values.extend(
        function[key] for key in ('input', 'arguments') if key in function
    )
    if any(not isinstance(value, dict) for value in argument_values):
        return None
    if argument_values and any(value != argument_values[0] for value in argument_values[1:]):
        return None
    arguments = argument_values[0] if argument_values else {}
    if contains_mcp_execution_override(arguments):
        return None
    return tool_name.strip(), arguments


def _is_local_only_mcp_request(entry):
    if request.method not in {'POST', 'PUT'}:
        return False
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return False
    method = _canonical_mcp_method(payload.get('method', ''))
    if payload.get('method') in {'initialize', 'notifications/initialized'}:
        return True
    # Tool calls, including denied/native names, must be handled locally so a
    # connection failure cannot mask the policy decision or trigger forwarding.
    return method in {'tools/list', 'tools/call'}


# 支持多种 MCP 传输协议路径
@mcp_bp.route('/mcp/<token>/', methods=['GET', 'POST', 'PUT', 'DELETE', 'OPTIONS'])
@mcp_bp.route('/mcp/<token>', methods=['GET', 'POST', 'PUT', 'DELETE', 'OPTIONS'])
@mcp_bp.route('/mcp/<token>/sse', methods=['GET', 'OPTIONS'])
@mcp_bp.route('/mcp/<token>/message', methods=['POST', 'OPTIONS'])
@mcp_bp.route('/mcp/<token>/messages', methods=['POST', 'OPTIONS'])
def mcp_proxy(token):
    """MCP 请求代理 — 转发到 Pod 内 Arthas MCP Server

    认证方式：URL 中的 token 参数
    请求转发：直接透传到 Arthas MCP 端点
    """
    # CORS preflight
    if request.method == 'OPTIONS':
        resp = Response('', status=204)
        resp.headers['Access-Control-Allow-Origin'] = '*'
        resp.headers['Access-Control-Allow-Methods'] = 'GET, POST, PUT, DELETE, OPTIONS'
        resp.headers['Access-Control-Allow-Headers'] = 'Content-Type, Authorization, Accept, X-Requested-With, Mcp-Session-Id'
        resp.headers['Access-Control-Expose-Headers'] = 'Mcp-Session-Id'
        return resp

    # 验证 Token
    entry = db.fetch_one('SELECT * FROM mcp_tokens WHERE token = ? AND is_active = 1', (token,))
    if not entry:
        return jsonify({"jsonrpc": "2.0", "error": {"code": -32001, "message": "Invalid or inactive MCP token"}, "id": None}), 401
    if not _token_owner_is_usable(entry['user_id']):
        return jsonify({"jsonrpc": "2.0", "error": {"code": -32001, "message": "Invalid or inactive MCP token owner"}, "id": None}), 401
    if _token_is_expired(entry):
        return jsonify({"jsonrpc": "2.0", "error": {"code": -32001, "message": "MCP token has expired"}, "id": None}), 401
    if not _persisted_allowed_tools(entry):
        return jsonify({"jsonrpc": "2.0", "error": {"code": -32004, "message": "MCP token allowlist is missing or invalid"}, "id": None}), 403

    local_only = _is_local_only_mcp_request(entry)
    conn = None
    local_port = None
    if not local_only:
        conn, resolution_error = _resolve_token_connection(entry)
        if not conn:
            return jsonify({"jsonrpc": "2.0", "error": {"code": -32002, "message": resolution_error}, "id": None}), 503

        if not conn.client:
            return jsonify({"jsonrpc": "2.0", "error": {"code": -32002, "message": "Arthas HTTP client not available. Please reconnect the Pod in the web UI first, then try again."}, "id": None}), 503

        local_port = conn.local_port
        if not local_port:
            return jsonify({"jsonrpc": "2.0", "error": {"code": -32002, "message": "Arthas port-forward is not active. Please reconnect the Pod in the web UI to establish a port-forward, then try again."}, "id": None}), 503

    # 更新 Token 最后使用时间
    try:
        db.update('mcp_tokens', {
            'last_used_at': datetime.now().strftime('%Y-%m-%d %H:%M:%S')
        }, 'id = ?', (entry['id'],))
    except Exception:
        pass

    # 转发请求到 Pod 内 Arthas MCP 端点
    try:
        # 根据请求路径决定转发的目标 URL
        path = request.path
        if local_only:
            arthas_mcp_url = ''
        elif path.endswith('/sse'):
            arthas_mcp_url = f"http://127.0.0.1:{local_port}/mcp/sse"
        elif path.endswith('/message') or path.endswith('/messages'):
            arthas_mcp_url = f"http://127.0.0.1:{local_port}/mcp/message"
        else:
            arthas_mcp_url = f"http://127.0.0.1:{local_port}/mcp"

        if request.method == 'GET':
            # MCP SSE 初始化 / 服务发现
            return _proxy_get(arthas_mcp_url, token_entry=entry)
        elif request.method == 'POST':
            # MCP JSON-RPC 请求
            return _proxy_post(arthas_mcp_url, request, token_entry=entry)
        elif request.method == 'PUT':
            # MCP 更新请求（部分客户端使用）
            return _proxy_post(arthas_mcp_url, request, token_entry=entry)
        elif request.method == 'DELETE':
            # MCP 会话关闭
            return _proxy_delete(arthas_mcp_url, request)
    except urllib.error.URLError as e:
        log.error("MCP proxy URLError for %s: %s", entry.get('scope_json'), e)
        return jsonify({"jsonrpc": "2.0", "error": {"code": -32003, "message": "Cannot reach Arthas MCP"}, "id": None}), 502
    except Exception as e:
        log.error("MCP proxy error for %s: %s", entry.get('scope_json'), e, exc_info=True)
        return jsonify({"jsonrpc": "2.0", "error": {"code": -32603, "message": "Internal proxy error"}, "id": None}), 500


# ═══════════════════════════════════════════════════════════════════════════════
# 连接可用性检查
# ═══════════════════════════════════════════════════════════════════════════════

@mcp_bp.route('/api/mcp/connections', methods=['GET'])
@login_required
def list_availableconnections():
    """列出可作为一次性 Pod-scope 转换提示的活跃 Arthas 连接。

    MCP 代理依赖 Arthas HTTP/MCP port-forward，因此这里优先返回当前内存中
    属于当前用户、仍存活且具备本地端口的 Arthas 连接；
    内存为空时回退到数据库（兼容重启后连接未恢复的场景）。
    """
    from backend.app_context import connections, connections_lock

    available = []
    with connections_lock:
        for conn_id, entry in connections.items():
            if not current_user.is_admin and entry.get('owner_user_id') != current_user.id:
                continue

            conn = entry.get('conn')
            if not conn:
                continue

            try:
                alive = conn.is_alive()
            except Exception:
                alive = False

            local_port = getattr(conn, 'local_port', None)
            if not alive or not local_port:
                continue

            target = getattr(conn, 'target', None)
            available.append({
                "id": conn_id,
                "alive": True,
                "pod_exists": True,
                "local_port": local_port,
                "cluster": getattr(target, 'cluster_name', '') if target else '',
                "cluster_name": getattr(target, 'cluster_name', '') if target else '',
                "namespace": getattr(target, 'namespace', '') if target else '',
                "pod": getattr(target, 'pod_name', '') if target else '',
                "pod_name": getattr(target, 'pod_name', '') if target else '',
                "status": "connected",
                "level": "arthas",
                "java_pid": getattr(conn, 'java_pid', None),
                "arthas_version": getattr(conn, 'arthas_version', None),
                "arthas_address": getattr(conn, 'arthas_address', None),
                "mcp_available": entry.get('mcp_available', False),
            })

    # 内存为空时回退到数据库
    if not available:
        try:
            if current_user.is_admin:
                rows = db.fetch_all(
                    "SELECT id, cluster_name, namespace, pod_name, local_port, "
                    "java_pid, arthas_version, owner_user_id FROM connections "
                    "WHERE level = 'arthas' AND status = 'ready' AND local_port IS NOT NULL"
                )
            else:
                rows = db.fetch_all(
                    "SELECT id, cluster_name, namespace, pod_name, local_port, "
                    "java_pid, arthas_version, owner_user_id FROM connections "
                    "WHERE level = 'arthas' AND status = 'ready' AND local_port IS NOT NULL "
                    "AND owner_user_id = ?",
                    (current_user.id,)
                )
            for row in (rows or []):
                available.append({
                    "id": row['id'],
                    "alive": False,
                    "pod_exists": True,
                    "local_port": row.get('local_port'),
                    "cluster": row.get('cluster_name', ''),
                    "cluster_name": row.get('cluster_name', ''),
                    "namespace": row.get('namespace', ''),
                    "pod": row.get('pod_name', ''),
                    "pod_name": row.get('pod_name', ''),
                    "status": "db_only",
                    "level": "arthas",
                    "java_pid": row.get('java_pid'),
                    "arthas_version": row.get('arthas_version'),
                    "arthas_address": None,
                    "mcp_available": False,
                })
        except Exception:
            pass

    return jsonify({"connections": available})


# ═══════════════════════════════════════════════════════════════════════════════
# 内部辅助函数
# ═══════════════════════════════════════════════════════════════════════════════

def _get_connection_entry(connection_id: str):
    """从内存中获取连接条目，验证归属；内存无则回退到数据库"""
    from backend.app_context import connections, connections_lock
    with connections_lock:
        entry = connections.get(connection_id)
        if entry and (current_user.is_admin or entry.get('owner_user_id') == current_user.id):
            return entry

    # 内存无，回退数据库
    try:
        if current_user.is_admin:
            row = db.fetch_one(
                "SELECT id, cluster_name, namespace, pod_name, container_name, local_port, owner_user_id "
                "FROM connections WHERE id = ? AND level = 'arthas'",
                (connection_id,)
            )
        else:
            row = db.fetch_one(
                "SELECT id, cluster_name, namespace, pod_name, container_name, local_port, owner_user_id "
                "FROM connections WHERE id = ? AND level = 'arthas' AND owner_user_id = ?",
                (connection_id, current_user.id)
            )
        if row:
            return {
                "conn": None,
                "owner_user_id": row['owner_user_id'],
                "db_only": True,
                "cluster": row.get('cluster_name', ''),
                "namespace": row.get('namespace', ''),
                "pod": row.get('pod_name', ''),
                "container_name": row.get('container_name', ''),
                "local_port": row.get('local_port'),
            }
    except Exception:
        pass
    return None


def _get_connection_obj(connection_id: str):
    """从内存中获取 ArthasConnection 对象"""
    from backend.app_context import connections, connections_lock
    with connections_lock:
        entry = connections.get(connection_id)
        if entry:
            return entry.get('conn')
    return None


def resolve_runtime_scope_target(scope, user_id):
    if not isinstance(scope, DiagnosisScope):
        scope = DiagnosisScope.from_dict(scope)
    if scope.scope_type == 'pod':
        return {
            'status': 'resolved',
            'cluster_name': scope.cluster_name,
            'namespace': scope.namespace,
            'pod_name': scope.pod_name,
            'container_name': scope.container_name,
        }
    from services.agent_harness.proactive_access import (
        authorize_proactive_scope,
        current_proactive_authority,
    )

    authority = current_proactive_authority()
    if authority is not None:
        if not authorize_proactive_scope(authority.session_id, scope, user_id):
            raise PermissionError('proactive runtime scope is not bound to the session')
        if scope.scope_type == 'service':
            from api import task_center

            return task_center._resolve_proactive_service_scope_target(scope, user_id)
        if scope.scope_type == 'workload':
            from api import task_center

            return task_center._resolve_proactive_workload_scope_target(scope, user_id)
    if scope.scope_type == 'service':
        from api import task_center

        target = task_center._resolve_pod_target_for_user({
            'cluster_name': scope.cluster_name,
            'namespace': scope.namespace,
            'service_name': scope.service_name,
            'container_name': scope.container_name,
        }, user_id)
        return {
            'status': 'resolved',
            **target,
            'container_name': target.get('container_name') or scope.container_name,
        }
    if scope.scope_type == 'workload':
        return _resolve_workload_runtime_target(scope, user_id)
    return {'status': 'unresolved', 'reason': f'MCP scope_type={scope.scope_type!r} has no Pod runtime target'}


def _resolve_workload_runtime_target(scope, user_id):
    from api import task_center
    from backend import KubectlExecutor

    actor = task_center._execution_user(user_id)
    cluster = task_center._get_cluster_config(scope.cluster_name, actor)
    auth_error, _ = task_center.AuthorizationService.require_namespace_access(
        actor,
        scope.cluster_name,
        scope.namespace,
    )
    if auth_error:
        raise PermissionError(auth_error.get('error') or '无权访问目标 namespace')
    runner = KubectlExecutor(
        kubeconfig=cluster.get('kubeconfig', ''),
        context=cluster.get('context', ''),
    )
    resource = scope.workload_kind.lower()
    try:
        resolved = task_center._resolve_workload_pod_target({
            'cluster_name': scope.cluster_name,
            'namespace': scope.namespace,
            'workload_kind': scope.workload_kind,
            'workload_name': scope.workload_name,
            'container_name': scope.container_name,
        }, runner)
    except ValueError as exc:
        return {'status': 'unresolved', 'reason': str(exc)}
    return {
        'status': 'resolved',
        **{key: resolved[key] for key in (
            'cluster_name', 'namespace', 'pod_name', 'container_name',
            'label_selector', 'resolved_from_workload', 'resolved_workload_name',
            'workload_kind', 'workload_name',
        )},
    }


def _default_connection_provider():
    from backend.app_context import connections, connections_lock

    with connections_lock:
        return dict(connections)


def resolve_mcp_token_scope(token_entry):
    if not token_entry or not token_entry.get('is_active'):
        return None, 'invalid or inactive MCP token'
    if _token_is_expired(token_entry):
        return None, 'MCP token has expired'
    if not _persisted_allowed_tools(token_entry):
        return None, 'MCP token allowlist is missing or invalid'
    scope_data = _json_object(token_entry.get('scope_json'))
    scope_data.setdefault('scope_type', token_entry.get('scope_type'))
    try:
        stable_scope = DiagnosisScope.from_dict(scope_data)
    except ValueError as exc:
        return None, f'Invalid MCP stable scope: {exc}'
    if _scope_requires_container(stable_scope):
        return None, 'Invalid MCP stable scope: Pod-backed scope requires container_name'
    return stable_scope, None


def resolve_mcp_token_connection(
    token_entry,
    runtime_scope_resolver=None,
    connection_provider=None,
):
    stable_scope, scope_error = resolve_mcp_token_scope(token_entry)
    if scope_error:
        return None, scope_error

    resolver = runtime_scope_resolver or resolve_runtime_scope_target
    try:
        if hasattr(resolver, 'resolve'):
            runtime_result = resolver.resolve(stable_scope, token_entry.get('user_id'))
        else:
            runtime_result = resolver(stable_scope, token_entry.get('user_id'))
    except PermissionError as exc:
        return None, f'forbidden: {exc}'
    except Exception:
        log.warning(
            "MCP runtime scope resolution failed for token %s",
            token_entry.get('id'),
            exc_info=True,
        )
        return None, 'need_action: current scope target resolution failed'
    if isinstance(runtime_result, DiagnosisScope):
        runtime_target = dict(runtime_result.runtime_target)
    else:
        runtime_target = dict(runtime_result or {})
    if runtime_target.get('status') != 'resolved':
        return None, f"need_action: {runtime_target.get('reason') or 'current scope target cannot be resolved'}"

    cluster_name = runtime_target.get('cluster_name') or stable_scope.cluster_name
    namespace = runtime_target.get('namespace') or stable_scope.namespace
    pod_name = runtime_target.get('pod_name') or stable_scope.pod_name
    resolved_container_name = (
        runtime_target.get('container_name')
        or runtime_target.get('container')
    )
    stable_container_name = stable_scope.container_name
    if (
        stable_container_name
        and resolved_container_name
        and resolved_container_name != stable_container_name
    ):
        return None, 'need_action: resolved MCP target container does not match token scope'
    container_name = stable_container_name or resolved_container_name
    if not cluster_name or not namespace or not pod_name:
        return None, 'need_action: resolved MCP target is missing cluster, namespace or Pod'

    provider = connection_provider or _default_connection_provider
    entries = provider() or {}
    if not isinstance(entries, dict):
        entries = {
            str(index): entry
            for index, entry in enumerate(entries)
        }
    matches = []
    for connection_id, entry in entries.items():
        if not isinstance(entry, dict) or entry.get('owner_user_id') != token_entry.get('user_id'):
            continue
        conn = entry.get('conn')
        target = getattr(conn, 'target', None) if conn else None
        target_container = getattr(target, 'container', '') or getattr(target, 'container_name', '')
        if (
            getattr(target, 'cluster_name', None) == cluster_name
            and getattr(target, 'namespace', None) == namespace
            and getattr(target, 'pod_name', None) == pod_name
            and (not container_name or target_container == container_name)
        ):
            matches.append((str(connection_id), conn))
    if not matches:
        return None, 'need_action: Arthas connection for the current stable-scope target is not active'
    connection_id, conn = sorted(matches, key=lambda item: item[0])[0]
    return {
        'connection_id': connection_id,
        'connection': conn,
        'runtime_target': {
            **runtime_target,
            'cluster_name': cluster_name,
            'namespace': namespace,
            'pod_name': pod_name,
            'container_name': container_name,
        },
        'stable_scope_key': canonical_mcp_scope_binding(stable_scope),
        'stable_scope_binding': canonical_mcp_scope_binding(stable_scope),
    }, None


def _resolve_token_connection(token_entry):
    resolution, error = resolve_mcp_token_connection(token_entry)
    return (resolution.get('connection') if resolution else None), error


def _filter_discovery_payload(value, token_entry):
    if isinstance(value, list):
        return [_filter_discovery_payload(item, token_entry) for item in value]
    if not isinstance(value, dict):
        return value
    filtered = {}
    for key, child in value.items():
        if key == 'tools' and isinstance(child, list):
            filtered[key] = _filter_tool_definitions(child, token_entry)
        else:
            filtered[key] = _filter_discovery_payload(child, token_entry)
    return filtered


def _sse_event_boundary(buffer):
    return re.search(br'\r?\n\r?\n', buffer)


def _contains_tool_collection(value):
    if isinstance(value, list):
        return any(_contains_tool_collection(item) for item in value)
    if not isinstance(value, dict):
        return False
    return any(
        (key == 'tools' and isinstance(child, list))
        or _contains_tool_collection(child)
        for key, child in value.items()
    )


def _filter_sse_event(event, token_entry):
    try:
        event_text = event.decode('utf-8')
    except UnicodeDecodeError:
        return event

    data_lines = []
    lines = event_text.splitlines(keepends=True)
    for line in lines:
        field = line.rstrip('\r\n')
        if field.startswith('data:'):
            data_lines.append(field[5:].lstrip(' '))
    if not data_lines:
        return event

    try:
        payload = json.loads('\n'.join(data_lines))
    except (TypeError, ValueError):
        return event

    method = payload.get('method') if isinstance(payload, dict) else None
    if (
        _is_tool_discovery_shaped_method(method)
        and _canonical_mcp_method(method) != 'tools/list'
    ):
        return b''
    if not _contains_tool_collection(payload):
        return event

    filtered_payload = _filter_discovery_payload(payload, token_entry)
    separator = '\r\n' if '\r\n' in event_text else '\n'
    rewritten = []
    inserted = False
    for line in lines:
        field = line.rstrip('\r\n')
        if field.startswith('data:'):
            if not inserted:
                rewritten.append(
                    f"data: {json.dumps(filtered_payload, ensure_ascii=False)}{separator}"
                )
                inserted = True
            continue
        rewritten.append(line)
    return ''.join(rewritten).encode('utf-8')


def _filtered_sse_stream(resp, token_entry):
    buffer = b''
    try:
        while True:
            chunk = resp.read(4096)
            if not chunk:
                break
            buffer += chunk
            while True:
                boundary = _sse_event_boundary(buffer)
                if not boundary:
                    break
                event = buffer[:boundary.end()]
                buffer = buffer[boundary.end():]
                filtered_event = _filter_sse_event(event, token_entry)
                if filtered_event:
                    yield filtered_event
        if buffer:
            filtered_event = _filter_sse_event(buffer, token_entry)
            if filtered_event:
                yield filtered_event
    finally:
        resp.close()


def _upstream_http_error_response(error):
    log.error("Arthas MCP upstream HTTP %s", error.code, exc_info=True)
    error.close()
    return Response(
        "Arthas MCP request failed",
        status=error.code,
        content_type="text/plain; charset=utf-8",
    )


def _proxy_get(target_url: str, token_entry=None):
    """代理 GET 请求（MCP 服务发现 / SSE 流）"""
    req = urllib.request.Request(target_url, method='GET')
    req.add_header('Accept', 'text/event-stream, application/json')

    try:
        resp = urllib.request.urlopen(req, timeout=30)
        content_type = resp.headers.get('Content-Type', 'application/json')

        if 'text/event-stream' in content_type:
            flask_resp = Response(
                _filtered_sse_stream(resp, token_entry),
                status=200,
                content_type=content_type,
            )
            flask_resp.headers['Access-Control-Allow-Origin'] = '*'
            flask_resp.headers['Cache-Control'] = 'no-cache'
            return flask_resp
        else:
            body = resp.read()
            resp.close()
            if token_entry and 'json' in content_type.lower():
                try:
                    payload = json.loads(body.decode('utf-8'))
                except (UnicodeDecodeError, ValueError):
                    payload = None
                if payload is not None:
                    body = json.dumps(
                        _filter_discovery_payload(payload, token_entry),
                        ensure_ascii=False,
                    ).encode('utf-8')
            flask_resp = Response(body, status=200, content_type=content_type)
            flask_resp.headers['Access-Control-Allow-Origin'] = '*'
            return flask_resp
    except urllib.error.HTTPError as e:
        flask_resp = _upstream_http_error_response(e)
        flask_resp.headers['Access-Control-Allow-Origin'] = '*'
        return flask_resp


# ═══════════════════════════════════════════════════════════════════════════════
# 性能诊断 MCP Tools 定义（本地处理，不转发到 Arthas MCP Server）
# ═══════════════════════════════════════════════════════════════════════════════

# 性能诊断工具定义（MCP Tool Schema）
PERF_MCP_TOOLS = [
    {
        "name": "arthas_trace_method",
        "description": "快速追踪方法调用链耗时。返回归一化耗时数据，适合定位慢方法根因。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "class_pattern": {"type": "string", "description": "类名模式，如 com.example.service.*"},
                "method_pattern": {"type": "string", "description": "方法名，支持 * 通配"},
                "skip_jdk": {"type": "boolean", "default": True, "description": "跳过 JDK 自身方法"},
                "max_depth": {"type": "integer", "default": 3},
                "sample_count": {"type": "integer", "default": 5}
            },
            "required": ["class_pattern", "method_pattern"]
        }
    },
    {
        "name": "arthas_get_dashboard",
        "description": "获取当前 JVM 实时指标快照（内存/GC/线程/cpu），返回归一化 JSON。",
        "inputSchema": {"type": "object", "properties": {}}
    },
    {
        "name": "arthas_analyze_threads",
        "description": "线程快照 + 阻塞分析。返回所有线程状态、BLOCKED 线程列表和可能的死锁信息。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "top_n": {"type": "integer", "default": 10},
                "check_deadlock": {"type": "boolean", "default": True}
            }
        }
    },
    {
        "name": "arthas_diagnose_performance",
        "description": "一键性能诊断核心入口。自动组合 trace + dashboard + thread 采样 → 规则预筛 → 结构化报告。直接返回根因、影响范围、优化建议。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "target": {"type": "string", "enum": ["method_slow", "oom", "thread_block", "general"], "default": "general"},
                "class_pattern": {"type": "string"},
                "method_pattern": {"type": "string"}
            }
        }
    },
]


def _handle_perf_mcp_tool(token_entry: dict, tool_name: str, arguments: dict) -> dict:
    """在 Python 层本地处理性能诊断工具调用"""
    if not _tool_is_allowed(token_entry, tool_name):
        return {
            "content": [{"type": "text", "text": f"错误: Token 未授权工具 {tool_name}"}]
        }
    conn, resolution_error = _resolve_token_connection(token_entry)
    if not conn or not conn.is_alive():
        return {
            "content": [{"type": "text", "text": f"错误: {resolution_error or 'Arthas 连接不可用'}"}]
        }

    try:
        from api.performance_diagnose import _run_diagnosis
        from backend.core.rule_engine import RuleEngine, extract_metrics_from_diagnosis
    except ImportError:
        pass

    try:
        # 分发到对应的诊断函数
        if tool_name == "arthas_trace_method":
            result = _exec_trace_method(conn, arguments)
        elif tool_name == "arthas_get_dashboard":
            result = _exec_dashboard(conn)
        elif tool_name == "arthas_analyze_threads":
            result = _exec_thread_analysis(conn, arguments.get('top_n', 10), arguments.get('check_deadlock', True))
        elif tool_name == "arthas_diagnose_performance":
            result = _run_diagnosis(
                conn,
                arguments.get('target', 'general'),
                arguments.get('class_pattern', ''),
                arguments.get('method_pattern', '')
            )
        else:
            result = {"error": f"未知工具: {tool_name}"}

        return {
            "content": [{"type": "text", "text": json.dumps(result, ensure_ascii=False, indent=2)}]
        }

    except Exception as e:
        import logging
        logging.getLogger(__name__).error("Perf MCP tool error: %s", e, exc_info=True)
        return {
            "content": [{"type": "text", "text": json.dumps({
                "error": {
                    "status": "failed",
                    "reason_code": "tool_execution_failed",
                    "message": "工具执行失败，请查看服务端日志。",
                }
            }, ensure_ascii=False)}]
        }


def _exec_trace_method(conn, args: dict) -> dict:
    """执行 trace 命令"""
    import re
    class_pattern = args.get('class_pattern', '')
    method_pattern = args.get('method_pattern', '*')
    skip_jdk = args.get('skip_jdk', True)
    sample_count = args.get('sample_count', 5)

    if not class_pattern:
        return {"error": "class_pattern 不能为空"}

    skip_flag = '--skipJDKMethod true' if skip_jdk else ''
    cmd = f"trace {class_pattern} {method_pattern} -n {sample_count} '{skip_flag} #cost > .1'"
    result = ArthasCommandExecutor.execute(conn, cmd, timeout_ms=30000)

    body = result.get('body', [])
    trace_lines = []
    if isinstance(body, list):
        for line in body:
            cost_match = re.findall(r'#(\d+)\s+[^\[]+\[(\d+(?:\.\d+)?)(ms|us|s)\]', str(line))
            for seq, val, unit in cost_match:
                ms_val = float(val) * (1000 if unit == 's' else (1 if unit == 'ms' else 0.001))
                trace_lines.append({"seq": seq, "cost_ms": round(ms_val, 3), "unit": unit})

    trace_lines.sort(key=lambda x: x['cost_ms'], reverse=True)
    return {
        "command": cmd,
        "slow_methods": trace_lines[:10],
        "total_sampled": len(trace_lines),
        "summary": f"采样 {len(trace_lines)} 次，最高耗时 {trace_lines[0]['cost_ms']:.2f}ms" if trace_lines else "未采样到数据"
    }


def _exec_dashboard(conn) -> dict:
    """执行 dashboard 命令"""
    import re
    result = ArthasCommandExecutor.execute(conn, "dashboard -n 1", timeout_ms=15000)
    body = result.get('body', [])
    raw = '\n'.join(str(l) for l in (body if isinstance(body, list) else [body]))

    metrics = {}
    cpu = re.search(r'cpu\s*=\s*(\d+(?:\.\d+)?)\s*%', raw, re.I)
    if cpu:
        metrics['cpu_percent'] = round(float(cpu.group(1)), 2)

    mem = re.findall(r'(Old|Young|Eden|Survivor|heap)[^\d]*(\d+(?:\.\d+)?)\s*(MB|GB)', raw, re.I)
    if mem:
        metrics['memory'] = [{"area": a, "value": float(v), "unit": u} for a, v, u in mem[:6]]

    gc = re.findall(r'(YGC|FGC|GCT)[^\d]*(\d+)', raw, re.I)
    if gc:
        metrics['gc'] = [{"type": t.upper(), "count": int(c)} for t, c in gc[:4]]

    return {"metrics": metrics, "raw_snippet": raw[:2000], "timestamp": conn.target.pod_name}


def _exec_thread_analysis(conn, top_n: int, check_deadlock: bool) -> dict:
    """执行线程分析"""
    thread_resp = ArthasCommandExecutor.execute(conn, f"thread -n {top_n}", timeout_ms=20000)
    threads = []
    body = thread_resp.get('body', {})
    if isinstance(body, dict):
        for r in body.get('results', []):
            busy = r.get('busyThreads') or r.get('threads') or []
            for th in (busy if isinstance(busy, list) else []):
                threads.append({
                    "name": th.get('name', '?'),
                    "id": th.get('id', 0),
                    "state": th.get('state', '?'),
                    "cpu": th.get('cpu', 0),
                    "deltaTime": th.get('deltaTime', 0),
                })

    deadlock_info = None
    if check_deadlock:
        try:
            dl_resp = ArthasCommandExecutor.execute(conn, "thread -b", timeout_ms=15000)
            dl_body = dl_resp.get('body', {}) if isinstance(dl_resp, dict) else {}
            bt = dl_body.get('blockingThread')
            if bt and isinstance(bt, dict) and bt.get('threadName'):
                deadlock_info = json.dumps(dl_resp, ensure_ascii=False)[:500]
        except Exception:
            pass

    blocked = [t for t in threads if t['state'] == 'BLOCKED']
    return {
        "summary": {"total": len(threads), "blocked": len(blocked), "deadlock": deadlock_info is not None},
        "top_threads": threads[:top_n],
        "blocked_threads": blocked[:5],
        "deadlock_info": deadlock_info
    }


# ═══════════════════════════════════════════════════════════════════════════════
# 代理 POST 请求（拦截性能诊断工具）
# ═══════════════════════════════════════════════════════════════════════════════

def _filter_tool_definitions(tools, token_entry):
    allowed_tools = _persisted_allowed_tools(token_entry)
    if not allowed_tools:
        return []
    allowed = set(allowed_tools)
    return [
        tool for tool in tools
        if isinstance(tool, dict) and tool.get('name') in allowed
        and tool.get('name') in _local_mcp_tool_names()
    ]


def _fetch_native_tool_definitions(target_url, original_request):
    discovery_body = json.dumps({
        "jsonrpc": "2.0",
        "method": "tools/list",
        "params": {},
        "id": "authz",
    }).encode('utf-8')
    req = urllib.request.Request(target_url, data=discovery_body, method='POST')
    req.add_header('Content-Type', original_request.content_type or 'application/json')
    req.add_header('Accept', 'application/json')
    try:
        resp = urllib.request.urlopen(req, timeout=30)
        payload = json.loads(resp.read().decode('utf-8'))
        resp.close()
    except Exception:
        return []
    tools = payload.get('result', {}).get('tools', []) if isinstance(payload, dict) else []
    return tools if isinstance(tools, list) else []


def _tool_denied_response(rpc_id, tool_name):
    return Response(
        json.dumps({
            "jsonrpc": "2.0",
            "error": {
                "code": -32004,
                "message": f"Tool not allowed: {tool_name}",
                "reason_code": GOVERNED_ACTION_REQUIRED,
            },
            "id": rpc_id,
        }, ensure_ascii=False),
        status=403,
        content_type='application/json',
    )


def _invalid_json_rpc_request_response():
    return Response(
        json.dumps({
            "jsonrpc": "2.0",
            "error": {
                "code": -32600,
                "message": (
                    "Invalid Request: top-level JSON-RPC payload must be an object; "
                    "batch requests are not supported"
                ),
            },
            "id": None,
        }, ensure_ascii=False),
        status=400,
        content_type='application/json',
    )


def _unsupported_tool_method_response(rpc_id, method):
    return Response(
        json.dumps({
            "jsonrpc": "2.0",
            "error": {
                "code": -32601,
                "message": f"Unsupported MCP tool-call method: {method}",
            },
            "id": rpc_id,
        }, ensure_ascii=False),
        status=400,
        content_type='application/json',
    )


def _proxy_post(target_url: str, original_request, token_entry=None):
    """代理 POST 请求（MCP JSON-RPC），支持 SSE 流式响应，拦截性能诊断工具本地处理"""
    body = original_request.get_data()
    import json as _json
    try:
        rpc_req = _json.loads(body.decode('utf-8'))
    except (UnicodeDecodeError, ValueError):
        return _invalid_json_rpc_request_response()
    if not isinstance(rpc_req, dict):
        return _invalid_json_rpc_request_response()

    method = rpc_req.get('method', '')
    rpc_id = rpc_req.get('id')
    if token_entry and method == 'initialize':
        return Response(
            _json.dumps({
                "jsonrpc": "2.0",
                "result": {
                    "protocolVersion": "2025-06-18",
                    "capabilities": {
                        "tools": {"listChanged": False},
                        "resources": {"subscribe": False, "listChanged": False},
                    },
                    "serverInfo": {"name": "arthas-diagnosis", "version": "1.0.0"},
                },
                "id": rpc_id,
            }, ensure_ascii=False),
            status=200,
            content_type='application/json',
        )
    if token_entry and method == 'notifications/initialized':
        return Response('', status=202)
    canonical_method = _canonical_mcp_method(method)
    if canonical_method is None and (
        _is_tool_call_shaped_method(method)
        or _is_tool_discovery_shaped_method(method)
    ):
        return _unsupported_tool_method_response(rpc_id, method)
    if canonical_method is not None:
        rpc_req['method'] = canonical_method
        body = _json.dumps(rpc_req, ensure_ascii=False, separators=(',', ':')).encode('utf-8')

    if canonical_method == 'tools/call':
        parsed_call = _parse_local_tool_call(rpc_req.get('params'))
        if parsed_call is None:
            return _tool_denied_response(rpc_id, '')
        tool_name, arguments = parsed_call

        token_entry = token_entry or _proxy_token_entry(original_request)
        if not token_entry or not _tool_is_allowed(token_entry, tool_name):
            return _tool_denied_response(rpc_id, tool_name)

        from services.mcp_server import (
            _EVIDENCE_HUB_TOOLS,
            _GOVERNED_ARTIFACT_TOOLS,
            execute_tool,
            trusted_mcp_identity,
        )
        local_names = _EVIDENCE_HUB_TOOLS | _GOVERNED_ARTIFACT_TOOLS
        if tool_name not in local_names and tool_name not in _local_mcp_tool_names():
            return _tool_denied_response(rpc_id, tool_name)

        if tool_name in local_names:
            import asyncio
            try:
                with trusted_mcp_identity(int(token_entry['user_id']), int(token_entry['id'])):
                    text_result = asyncio.run(execute_tool(tool_name, arguments))
            except Exception:
                log.error("MCP local tool '%s' 执行失败", tool_name, exc_info=True)
                return _tool_denied_response(rpc_id, tool_name)
            result = {"content": [{"type": "text", "text": text_result}]}
            try:
                structured = _json.loads(text_result)
            except (TypeError, ValueError):
                structured = None
            if isinstance(structured, dict):
                result["structuredContent"] = structured
            return Response(
                _json.dumps({"jsonrpc": "2.0", "result": result, "id": rpc_id}, ensure_ascii=False),
                status=200,
                content_type='application/json',
            )

        try:
            result = _handle_perf_mcp_tool(token_entry, tool_name, arguments)
        except Exception:
            log.error("MCP performance tool '%s' 执行失败", tool_name, exc_info=True)
            return _tool_denied_response(rpc_id, tool_name)
        return Response(
            _json.dumps({
                "jsonrpc": "2.0",
                "result": result,
                "id": rpc_id,
            }, ensure_ascii=False),
            status=200,
            content_type='application/json',
        )

    if canonical_method == 'tools/list':
        from services.mcp_server import (
            TOOLS as MCP_SERVER_TOOLS,
            _EVIDENCE_HUB_TOOLS,
            _GOVERNED_ARTIFACT_TOOLS,
        )
        local_names = _EVIDENCE_HUB_TOOLS | _GOVERNED_ARTIFACT_TOOLS
        local_tool_defs = [
            public_mcp_tool_definition(tool)
            for tool in MCP_SERVER_TOOLS
            if tool.get('name') in local_names
        ]
        token_entry = token_entry or _proxy_token_entry(original_request)
        # Native upstream discovery is intentionally never consulted.  Only
        # local, allowlisted governed/evidence/performance definitions appear.
        filtered_tools = _filter_tool_definitions(
            PERF_MCP_TOOLS + local_tool_defs,
            token_entry or {},
        )
        return Response(
            _json.dumps({
                "jsonrpc": "2.0",
                "result": {"tools": filtered_tools},
                "id": rpc_id,
            }, ensure_ascii=False),
            status=200,
            content_type='application/json',
        )

    if method == 'resources/list':
        from services.agent_harness.evidence_hub import get_evidence_hub
        token_entry = token_entry or _proxy_token_entry(original_request)
        if not token_entry:
            return _tool_denied_response(rpc_id, 'resources/list')
        raw_uid = token_entry.get('user_id')
        try:
            uid = int(raw_uid)
        except (TypeError, ValueError):
            uid = 0
        if uid <= 0:
            return _tool_denied_response(rpc_id, method)
        sessions = get_evidence_hub().list_sessions_summary(uid, limit=20)
        resources = [
            {
                "uri": f"diagnosis://sessions/{s['session_id']}/evidence-bundle",
                "name": f"Evidence Bundle ({s['session_id']})",
                "mimeType": "application/json",
                "description": s.get("problem") or "Diagnosis session evidence bundle",
            }
            for s in sessions if s.get("session_id")
        ]
        return Response(
            _json.dumps({"jsonrpc": "2.0", "result": {"resources": resources}, "id": rpc_id}, ensure_ascii=False),
            status=200,
            content_type='application/json',
        )

    if method == 'resources/read':
        from services.agent_harness.evidence_hub import get_evidence_hub
        token_entry = token_entry or _proxy_token_entry(original_request)
        if not token_entry:
            return _tool_denied_response(rpc_id, 'resources/read')
        raw_uid = token_entry.get('user_id')
        try:
            uid = int(raw_uid)
        except (TypeError, ValueError):
            uid = 0
        if uid <= 0:
            return _tool_denied_response(rpc_id, method)
        uri = str((rpc_req.get('params') or {}).get('uri') or '').strip()
        prefix = "diagnosis://sessions/"
        suffix = "/evidence-bundle"
        if not (uri.startswith(prefix) and uri.endswith(suffix)):
            return _tool_denied_response(rpc_id, uri or 'resources/read')
        sid = uri[len(prefix):-len(suffix)]
        try:
            bundle = get_evidence_hub().get_evidence_bundle(sid, uid)
        except Exception:
            return _tool_denied_response(rpc_id, uri)
        return Response(
            _json.dumps({
                "jsonrpc": "2.0",
                "result": {"contents": [{"uri": uri, "mimeType": "application/json", "text": _json.dumps(bundle, ensure_ascii=False, default=str)}]},
                "id": rpc_id,
            }, ensure_ascii=False),
            status=200,
            content_type='application/json',
        )

    # ── 正常代理到 Arthas MCP Server ────────────────────────────

    req = urllib.request.Request(target_url, data=body, method='POST')
    req.add_header('Content-Type', original_request.content_type or 'application/json')
    req.add_header('Accept', 'text/event-stream, application/json')

    try:
        resp = urllib.request.urlopen(req, timeout=120)
        content_type = resp.headers.get('Content-Type', 'application/json')

        if 'text/event-stream' in content_type:
            flask_resp = Response(
                _filtered_sse_stream(resp, token_entry),
                status=200,
                content_type=content_type,
            )
            flask_resp.headers['Access-Control-Allow-Origin'] = '*'
            flask_resp.headers['Cache-Control'] = 'no-cache'
            return flask_resp
        else:
            response_body = resp.read()
            resp.close()
            flask_resp = Response(response_body, status=200, content_type=content_type)
            flask_resp.headers['Access-Control-Allow-Origin'] = '*'
            return flask_resp
    except urllib.error.HTTPError as e:
        log.error("Arthas MCP upstream HTTP %s", e.code, exc_info=True)
        e.close()
        return jsonify({
            "jsonrpc": "2.0",
            "id": rpc_id,
            "error": {"code": -32000, "message": "Arthas MCP request failed"},
        }), e.code


def _proxy_token_entry(original_request):
    token_value = original_request.view_args.get('token', '') if hasattr(original_request, 'view_args') else ''
    if not token_value:
        return None
    try:
        entry = db.fetch_one(
            'SELECT * FROM mcp_tokens WHERE token = ? AND is_active = 1',
            (token_value,),
        )
    except Exception:
        return None
    if not entry or _token_is_expired(entry) or not _persisted_allowed_tools(entry):
        return None
    return entry


def _proxy_delete(target_url: str, original_request):
    """代理 DELETE 请求（MCP 会话关闭）"""
    req = urllib.request.Request(target_url, method='DELETE')
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            body = resp.read()
            flask_resp = Response(body, status=resp.status, content_type='application/json')
            flask_resp.headers['Access-Control-Allow-Origin'] = '*'
            return flask_resp
    except urllib.error.HTTPError as e:
        flask_resp = _upstream_http_error_response(e)
        flask_resp.headers['Access-Control-Allow-Origin'] = '*'
        return flask_resp


# ═══════════════════════════════════════════════════════════════════════════════
# 数据库表初始化
# ═══════════════════════════════════════════════════════════════════════════════

def init_mcp_tables():
    """Compatibility no-op; Database.initialize() owns the final schema."""
    return None
