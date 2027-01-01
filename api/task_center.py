#!/usr/bin/env python3
"""通用脚本 / 工具任务中心 API。

M1 范围：
- 工具包、脚本模板、任务定义、执行记录基础表
- Node 本机执行器最小闭环
- Pod 内执行器最小闭环
- 定时调度、OSS 同步仅预留模型字段，后续迭代实现
"""
from __future__ import annotations

import base64
import csv
import hashlib
import io
import json
import logging
import mimetypes
import os
import re
import secrets
import shlex
import shutil
import subprocess
import sys
import tarfile
import threading
import time
import urllib.error
import urllib.request
import uuid
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timedelta
from pathlib import Path, PurePosixPath, PureWindowsPath
from types import SimpleNamespace
from typing import Any, Dict, Optional

from flask import Blueprint, jsonify, request, send_file
from flask_login import current_user, login_required
from werkzeug.utils import secure_filename

from backend import Config
from models.db import db
from services.authorization_service import AuthorizationService
from backend.core.parameter_validator import ParameterValidator
from backend.core.command_builder import build_command
from services.audit_service import AuditService
from services.tool_distribution_gateway import tool_distribution_gateway
from services.run_log_store import DEFAULT_RUN_LOG_ROOT, RunLogStore, build_result_payload
from services.task_execution_gateway import TaskExecutionGateway, task_execution_metadata
from services.agent_harness.runtime_config import evidence_automation_enabled
from services.agent_harness.entry_safety import (
    EntrySafetyDenied,
    task_execution_denial,
)


task_bp = Blueprint('task_center', __name__, url_prefix='/api/tasks')
log = logging.getLogger(__name__)
_GOVERNED_AGENT_EXECUTION = ContextVar('governed_agent_execution', default=False)


@contextmanager
def governed_agent_execution():
    token = _GOVERNED_AGENT_EXECUTION.set(True)
    try:
        yield
    finally:
        _GOVERNED_AGENT_EXECUTION.reset(token)

# ═══════════════════════════════════════════════════════════════════════════════
# 诊断能力 API
# ═══════════════════════════════════════════════════════════════════════════════

@task_bp.route('/capabilities', methods=['GET'])
@login_required
def list_capabilities():
    """查询诊断能力目录"""
    type_filter = request.args.get('type')
    category_filter = request.args.get('category') or type_filter  # type 是 category 的别名
    level_filter = request.args.get('level')
    keyword = request.args.get('keyword', '').strip()
    include_disabled = request.args.get('include_disabled') == '1'

    where_clauses = []
    params = []

    if category_filter:
        where_clauses.append('category = ?')
        params.append(category_filter)
    if level_filter:
        try:
            where_clauses.append('level = ?')
            params.append(int(level_filter))
        except (ValueError, TypeError):
            return _error('level 参数必须是整数')
    if keyword:
        where_clauses.append('(name LIKE ? OR description LIKE ?)')
        params.extend([f'%{keyword}%', f'%{keyword}%'])

    if not include_disabled:
        where_clauses.append("COALESCE(status, 'active') = 'active'")
    
    access_sql, access_params = AuthorizationService.capability_access_filter(current_user)
    where_clauses.append(access_sql)
    params.extend(access_params)
    
    where_sql = ' AND '.join(where_clauses) if where_clauses else '1=1'
    
    rows = db.fetch_all(
        f'SELECT * FROM diagnosis_capabilities WHERE {where_sql} ORDER BY level, category, id',
        tuple(params)
    )
    
    capabilities = []
    for row in rows:
        cap = dict(row)
        # 加载扩展数据
        cap['extension'] = load_extension(cap['category'], cap['id'])
        capabilities.append(cap)
    
    return jsonify({'capabilities': capabilities})


@task_bp.route('/capabilities/<int:cap_id>', methods=['GET'])
@login_required
def get_capability(cap_id: int):
    """获取单个诊断能力详情"""
    cap = db.fetch_one('SELECT * FROM diagnosis_capabilities WHERE id = ?', (cap_id,))
    if not cap:
        return jsonify({'error': '能力不存在'}), 404
    if not AuthorizationService.can_access_capability(current_user, cap):
        return jsonify({'error': '无权访问该能力'}), 403
    
    result = dict(cap)
    result['extension'] = load_extension(cap['category'], cap_id)
    return jsonify({'capability': result})



def load_extension(cap_type: str, capability_id: int) -> dict:
    """加载能力扩展数据。

    cap_type is the product category: quick/tool/scenario/ai.
    arthas_command_templates, diagnosis_scenario_steps, ai_diagnosis_handlers
    已移除（空壳表），返回空 extension。
    """
    return {}


_CAPABILITY_CATEGORIES = {'quick', 'tool', 'scenario', 'ai', 'mcp'}
_CAPABILITY_STATUSES = {'active', 'disabled'}
_CAPABILITY_VISIBILITIES = {'public', 'private'}


def _is_admin_user() -> bool:
    return bool(getattr(current_user, 'is_admin', False) or getattr(current_user, 'role', '') == 'admin')


def _task_agent_context(task: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    params = _json_loads((task or {}).get('params_json'), {})
    context = params.get('agent_context') if isinstance(params, dict) else {}
    return context if isinstance(context, dict) else {}


def _bound_proactive_authority(user_id: int, task: Optional[Dict[str, Any]] = None):
    if not _GOVERNED_AGENT_EXECUTION.get() or task is None:
        return None
    from services.agent_harness.proactive_access import current_proactive_authority

    authority = current_proactive_authority()
    if authority is None or authority.user_id != int(user_id):
        return None
    if str(_task_agent_context(task).get('session_id') or '') != authority.session_id:
        return None
    return authority


def _authorize_proactive_target(target: Dict[str, Any], user_id: int, task: Dict[str, Any]) -> None:
    from services.agent_harness.proactive_access import (
        authorize_proactive_service_target,
        authorize_proactive_target,
        authorize_proactive_workload_target,
    )
    from services.agent_harness.contracts import DiagnosisScope

    authority = _bound_proactive_authority(user_id, task)
    scope = DiagnosisScope.from_dict(json.loads(authority.scope_json)) if authority else None
    if scope is not None and scope.scope_type == 'service' and target.get('pod_name'):
        authorized = authorize_proactive_service_target(
            authority.session_id,
            user_id,
            cluster_name=target.get('cluster_name', ''),
            namespace=target.get('namespace', ''),
            service_name=target.get('service_name', ''),
            container_name=target.get('container_name', ''),
            pod_name=target.get('pod_name', ''),
        )
    elif scope is not None and scope.scope_type == 'workload' and target.get('pod_name'):
        authorized = authorize_proactive_workload_target(
            authority.session_id,
            user_id,
            cluster_name=target.get('cluster_name', ''),
            namespace=target.get('namespace', ''),
            workload_kind=target.get('workload_kind', ''),
            workload_name=target.get('workload_name', ''),
            container_name=target.get('container_name', ''),
            pod_name=target.get('pod_name', ''),
        )
    else:
        authorized = bool(authority) and authorize_proactive_target(
            authority.session_id,
            user_id,
            **{key: target.get(key, '') for key in (
                'cluster_name', 'namespace', 'pod_name', 'container_name',
                'service_name', 'workload_kind', 'workload_name', 'node_name',
            )},
        )
    if not authorized:
        raise PermissionError('主动诊断执行目标未绑定到当前会话 Scope')


def _execution_user(user_id: int, task: Optional[Dict[str, Any]] = None) -> Any:
    try:
        normalized_user_id = int(user_id)
    except (TypeError, ValueError):
        raise ValueError('任务所属用户无效，不能执行')

    row = db.fetch_one(
        'SELECT id, username, role, status, auth_source FROM users WHERE id = ?',
        (normalized_user_id,),
    )
    if not row:
        raise ValueError('任务所属用户不存在，不能执行')
    status = row.get('status') or 'active'
    role = row.get('role') or 'user'
    actor = SimpleNamespace(
        id=row['id'],
        username=row.get('username') or '',
        role=role,
        status=status,
        auth_source=row.get('auth_source') or 'local',
        is_admin=(role == 'admin'),
        is_active=(status == 'active'),
        is_proactive=False,
    )
    if status != 'active':
        from services.agent_harness.proactive_access import (
            authorize_proactive_scope,
            is_proactive_system_user,
        )
        from services.agent_harness.contracts import DiagnosisScope

        authority = _bound_proactive_authority(normalized_user_id, task)
        if not is_proactive_system_user(actor):
            raise ValueError('任务所属用户已停用，不能执行')
        if not _GOVERNED_AGENT_EXECUTION.get():
            raise ValueError('主动诊断任务缺少受治理会话绑定，不能执行')
        if authority is None:
            raise ValueError('主动诊断任务会话绑定无效，不能执行')
        authority_scope = DiagnosisScope.from_dict(json.loads(authority.scope_json))
        if not authorize_proactive_scope(authority.session_id, authority_scope, normalized_user_id):
            raise ValueError('主动诊断会话 Scope 已变更，不能执行')
        actor.is_proactive = True
    return actor


def _require_admin():
    if not _is_admin_user():
        return _error('仅管理员可维护诊断能力', 403)
    return None


def _normalize_capability_level(value: Any) -> int:
    if value in ('pod', 'quick'):
        return 1
    if value in ('arthas', 'tool'):
        return 2
    if value == 'scenario':
        return 3
    if value == 'ai':
        return 4
    try:
        level = int(value or 1)
    except Exception:
        raise ValueError('level 必须是整数或 pod/arthas/scenario/ai')
    return max(1, min(level, 4))


def _validate_capability_payload(data: Dict[str, Any], partial: bool = False) -> Dict[str, Any]:
    fields: Dict[str, Any] = {}

    if not partial or 'name' in data:
        name = (data.get('name') or '').strip()
        if not name:
            raise ValueError('能力名称不能为空')
        fields['name'] = name

    if not partial or 'category' in data:
        category = (data.get('category') or '').strip().lower()
        if category not in _CAPABILITY_CATEGORIES:
            raise ValueError('category 只能是 quick/tool/scenario/ai/mcp')
        fields['category'] = category

    if 'level' in data:
        fields['level'] = _normalize_capability_level(data.get('level'))
    elif not partial:
        fields['level'] = _normalize_capability_level(data.get('level') or 1)

    if 'description' in data or not partial:
        fields['description'] = (data.get('description') or '').strip()

    if 'arthas_command' in data:
        fields['arthas_command'] = (data.get('arthas_command') or '').strip()

    if 'parameters_schema' in data or not partial:
        schema = data.get('parameters_schema') if 'parameters_schema' in data else {}
        if isinstance(schema, str):
            _json_loads(schema, {})
            fields['parameters_schema'] = schema or '{}'
        else:
            fields['parameters_schema'] = _json_dumps(schema or {})

    if 'risk_level' in data:
        risk_level = (data.get('risk_level') or 'low').strip().lower()
        if risk_level not in {'low', 'medium', 'high'}:
            raise ValueError('risk_level 只能是 low/medium/high')
        fields['risk_level'] = risk_level

    if 'estimated_duration' in data:
        fields['estimated_duration'] = max(0, int(data.get('estimated_duration') or 0))

    if 'prerequisites' in data:
        fields['prerequisites'] = _json_dumps(data.get('prerequisites') or [])

    if 'related_capabilities' in data:
        fields['related_capabilities'] = _json_dumps(data.get('related_capabilities') or [])

    if 'confirm_required' in data:
        fields['confirm_required'] = 1 if data.get('confirm_required') else 0

    if 'visibility' in data or not partial:
        visibility = (data.get('visibility') or 'public').strip().lower()
        if visibility not in _CAPABILITY_VISIBILITIES:
            raise ValueError('visibility 只能是 public/private')
        fields['visibility'] = visibility

    if 'status' in data or not partial:
        status = (data.get('status') or 'active').strip().lower()
        if status not in _CAPABILITY_STATUSES:
            raise ValueError('status 只能是 active/disabled')
        fields['status'] = status

    if 'sort_order' in data:
        fields['sort_order'] = int(data.get('sort_order') or 0)

    if 'handler_key' in data:
        fields['handler_key'] = (data.get('handler_key') or '').strip()

    return fields


@task_bp.route('/capabilities', methods=['POST'])
@login_required
def create_capability():
    """管理员创建诊断能力。"""
    admin_error = _require_admin()
    if admin_error:
        return admin_error

    data = request.json or {}
    try:
        fields = _validate_capability_payload(data)
    except (ValueError, TypeError) as exc:
        return _error(str(exc))

    fields.update({
        'is_builtin': 0,
        'version': 1,
        'created_by': current_user.id,
        'created_at': _now_text(),
        'updated_at': _now_text(),
    })
    cap_id = db.insert('diagnosis_capabilities', fields)
    cap = db.fetch_one('SELECT * FROM diagnosis_capabilities WHERE id = ?', (cap_id,))
    return jsonify({'ok': True, 'capability': dict(cap)}), 201


@task_bp.route('/capabilities/<int:cap_id>', methods=['PUT'])
@login_required
def update_capability(cap_id: int):
    """管理员更新诊断能力，并递增版本号。"""
    admin_error = _require_admin()
    if admin_error:
        return admin_error

    capability = db.fetch_one('SELECT * FROM diagnosis_capabilities WHERE id = ?', (cap_id,))
    if not capability:
        return _error('能力不存在', 404)

    data = request.json or {}
    try:
        fields = _validate_capability_payload(data, partial=True)
    except (ValueError, TypeError) as exc:
        return _error(str(exc))
    if not fields:
        return _error('没有可更新字段')

    fields['version'] = int(capability.get('version') or 1) + 1
    fields['updated_at'] = _now_text()
    db.update('diagnosis_capabilities', fields, 'id = ?', (cap_id,))
    cap = db.fetch_one('SELECT * FROM diagnosis_capabilities WHERE id = ?', (cap_id,))
    return jsonify({'ok': True, 'capability': dict(cap)})


@task_bp.route('/capabilities/<int:cap_id>', methods=['DELETE'])
@login_required
def disable_capability(cap_id: int):
    """管理员禁用诊断能力，避免破坏历史快照。"""
    admin_error = _require_admin()
    if admin_error:
        return admin_error

    capability = db.fetch_one('SELECT * FROM diagnosis_capabilities WHERE id = ?', (cap_id,))
    if not capability:
        return _error('能力不存在', 404)

    db.update('diagnosis_capabilities', {
        'status': 'disabled',
        'version': int(capability.get('version') or 1) + 1,
        'updated_at': _now_text(),
    }, 'id = ?', (cap_id,))
    return jsonify({'ok': True, 'id': cap_id, 'status': 'disabled'})


def _get_active_arthas_connection(
    connection_id: str,
    connection_row: Optional[Dict[str, Any]] = None,
    *,
    user_id: Optional[int] = None,
    is_admin: Optional[bool] = None,
):
    """Return active ArthasConnection from server runtime state.

    Diagnosis execution must use ArthasConnection because ArthasCommandExecutor
    depends on `connection.http_client.exec_once()`. DB rows or PodConnection are
    metadata only and cannot execute Arthas HTTP commands.
    """
    server_mod = sys.modules.get('server')
    if server_mod is None:
        raise ValueError('服务运行态不可用，无法获取连接对象')

    runtime_connections = getattr(server_mod, '_connections', None)
    if runtime_connections is None:
        raise ValueError('连接运行态不可用')

    candidates = [connection_id]
    if connection_row:
        base_id = f"{connection_row.get('cluster_name')}/{connection_row.get('namespace')}/{connection_row.get('pod_name')}"
        if base_id not in candidates:
            candidates.append(base_id)
        owner_user_id = connection_row.get('owner_user_id') or user_id or getattr(current_user, 'id', None)
        if owner_user_id:
            user_scoped = f"{base_id}@u{owner_user_id}"
            if user_scoped not in candidates:
                candidates.insert(0, user_scoped)

    for cid in candidates:
        entry = runtime_connections.get(cid)
        if not entry:
            continue
        actor_id = user_id if user_id is not None else getattr(current_user, 'id', None)
        actor_is_admin = bool(is_admin) if is_admin is not None else bool(getattr(current_user, 'is_admin', False))
        if not actor_is_admin and entry.get('owner_user_id') != actor_id:
            continue
        conn = entry.get('conn')
        if conn and getattr(conn, 'http_client', None):
            return conn

    raise ValueError('Arthas 连接不可用或已断开，请重新建立连接')


_ALLOWED_RUNTIMES = {'python', 'shell'}
_ALLOWED_EXECUTION_MODES = {'node', 'pod'}
_ALLOWED_EXECUTION_SOURCES = {'inline_script', 'script_template', 'tool_package', 'diagnosis_capability', 'mcp_tool'}
_ALLOWED_TARGET_TYPES = {'node', 'pod', 'service', 'connection', 'namespace'}
_TASK_CENTER_MCP_TOOLS = {
    'jvm_dashboard',
    'thread_top',
    'thread_stack',
    'deadlock_detect',
    'memory_info',
    'jvm_info',
    'profiler_cpu',
    'thread_dump',
}
_MCP_SECRET_KEY_MARKERS = {
    'connection',
    'credential',
    'token',
    'secret',
    'password',
    'apikey',
    'accesskey',
}
_DEFAULT_TIMEOUT_SECONDS = 60
_MAX_TIMEOUT_SECONDS = 600
_OUTPUT_ROOT = Path('data/task_runs')
_RUN_LOG_ROOT = DEFAULT_RUN_LOG_ROOT
_PROFILER_OUTPUT_ROOT = Path(Config.OUTPUT_DIR)
_TOOL_PACKAGE_ROOT = Path('tools/tool-packages')
_PREBUILT_DIAGNOSTIC_TOOL_ROOT = _TOOL_PACKAGE_ROOT / 'diagnostic'
_TOOL_TYPES = {'arthas', 'async-profiler', 'jattach', 'generic'}
_TOOL_ARCHIVE_SUFFIXES = ('.tar.gz', '.tgz', '.zip')
_BUILTIN_ARTHAS_PATH = str(Path(__file__).resolve().parent.parent / 'tools' / 'arthas' / 'arthas-boot.jar')
_DEFAULT_ARTHAS_INSTALL_PATH = '/tmp/arthas/arthas-boot.jar'
_TOOL_CATALOG_SOURCE = 'feishu-reference'
_DEFAULT_SUPPORTED_SYSTEMS = ['linux-x64', 'linux-arm64', 'darwin-x64', 'darwin-arm64', 'windows-x64']
_SCHEDULER_STARTED = False
_SCHEDULER_LOCK = threading.Lock()
_SCHEDULER_POLL_SECONDS = 5
_scheduler_thread = None
_scheduler_last_success = 0.0
_recovery_problem = None
_recovery_finished = threading.Event()


def scheduler_problem():
    if not _scheduler_thread or not _scheduler_thread.is_alive():
        return 'scheduler_stopped'
    if time.monotonic() - _scheduler_last_success > 6 * _SCHEDULER_POLL_SECONDS:
        return 'scheduler_stalled'
    return _recovery_problem


_MIN_INTERVAL_SECONDS = 60
_MAX_INTERVAL_SECONDS = 86400
_MAX_TASK_ARTIFACTS = 200

_USER_CASE_CAPABILITIES = [
    {
        'name': 'CPU 高负载一键诊断',
        'github_issue': '#1202/#569',
        'product_stage': 'M1',
        'category': 'runtime-diagnosis',
        'script': 'thread -n 5\nprofiler start --event cpu --duration 30\nprofiler stop\ntrace ${CLASS_PATTERN:-com.example.*} ${METHOD_PATTERN:-*} --skipJDKMethod false',
        'description': '来自 Arthas user-case：高 CPU 线程定位、热点方法分析和 profiler 采样组合。',
    },
    {
        'name': 'Trace 调用链耗时分析',
        'github_issue': '#597/#764/#729',
        'product_stage': 'M1',
        'category': 'trace',
        'script': 'trace ${CLASS_NAME:-com.example.Service} ${METHOD_NAME:-*} --skipJDKMethod false',
        'description': '把 trace 调用树、慢调用和 Controller/Service/DAO 分层耗时产品化。',
    },
    {
        'name': 'Watch 方法现场观测',
        'github_issue': '#764/#772',
        'product_stage': 'M1',
        'category': 'watch',
        'script': 'watch ${CLASS_NAME:-com.example.Service} ${METHOD_NAME:-*} "{params,returnObj,throwExp}" -x 3 -n 5',
        'description': '观测入参、返回值、异常和 OGNL 表达式，沉淀为方法现场观测器。',
    },
    {
        'name': 'Controller 请求入口定位',
        'github_issue': '#729',
        'product_stage': 'M1',
        'category': 'web',
        'script': 'stack ${CONTROLLER_PATTERN:-*Controller} ${METHOD_NAME:-*} -n 5\ntrace ${CONTROLLER_PATTERN:-*Controller} ${METHOD_NAME:-*}',
        'description': '定位某个请求由哪个 Controller/Interceptor/Service 处理。',
    },
    {
        'name': 'TraceId 上下文提取',
        'github_issue': '#1244',
        'product_stage': 'M2',
        'category': 'observability',
        'script': 'ognl "@org.slf4j.MDC@getCopyOfContextMap()"\nthread -n 3',
        'description': '从 MDC、ThreadLocal 或 RPC 上下文中提取 traceId，打通日志和链路。',
    },
    {
        'name': 'Spring 事务配置生效诊断',
        'github_issue': '#764',
        'product_stage': 'M1',
        'category': 'spring',
        'script': 'sc -d ${TX_CLASS:-*Service}\ntrace ${TX_CLASS:-*Service} ${TX_METHOD:-*}\nwatch ${TX_CLASS:-*Service} ${TX_METHOD:-*} "{params,returnObj,throwExp}" -x 2 -n 3',
        'description': '组合 sc/trace/watch 验证事务代理、超时和传播行为是否生效。',
    },
    {
        'name': 'Logger 动态日志级别调整',
        'github_issue': '#849',
        'product_stage': 'M1',
        'category': 'logging',
        'script': 'logger\nlogger --name ${LOGGER_NAME:-root} --level ${LEVEL:-DEBUG}',
        'description': '在线查看和调整 logger 级别，排查完成后可恢复。',
    },
    {
        'name': 'Heapdump 内存快照工具',
        'github_issue': '#849',
        'product_stage': 'M1',
        'category': 'memory',
        'script': 'heapdump ${DUMP_PATH:-/tmp/arthas-heapdump.hprof}',
        'description': '生成 heapdump，并与文件下载服务组合导出分析。',
    },
    {
        'name': 'VMOption 运行时参数查看',
        'github_issue': '#849',
        'product_stage': 'M1',
        'category': 'jvm',
        'script': 'vmoption\nvmoption ${OPTION_NAME:-PrintGC} ${OPTION_VALUE:-true}',
        'description': '查看/调整 HotSpot Diagnostic Options，附带风险提示。',
    },
    {
        'name': 'ClassLoader 类冲突排查',
        'github_issue': '#763/#1003',
        'product_stage': 'M1',
        'category': 'classloader',
        'script': 'sc -d ${CLASS_NAME:-com.example.Demo}\nclassloader -t\njad --source-only ${CLASS_NAME:-com.example.Demo}',
        'description': '定位类来源、ClassLoader hash、线上实际字节码和源码差异。',
    },
    {
        'name': '在线反编译 jad',
        'github_issue': '#763/#1003',
        'product_stage': 'M1',
        'category': 'decompile',
        'script': 'jad --source-only ${CLASS_NAME:-com.example.Demo}',
        'description': '在线反编译类字节码为 Java 源码，用于查看线上实际代码。',
    },
    {
        'name': 'CPU 火焰图',
        'github_issue': '#1202/#569',
        'product_stage': 'M1',
        'category': 'profiler',
        'script': 'profiler start --event cpu --duration ${DURATION:-30}\nprofiler stop --format html\nprofiler getSamples',
        'description': '生成 CPU 火焰图，可视化热点方法和调用栈。',
    },
    {
        'name': 'Spectre 热替换工作台',
        'github_issue': 'spectre/retransform.png',
        'product_stage': 'M2',
        'category': 'hotfix',
        'script': 'sc -d ${CLASS_NAME}\njad --source-only ${CLASS_NAME}\nmc --classLoaderHash ${CLASS_LOADER_HASH} ${JAVA_FILE} -d /tmp/arthas-classes\nretransform ${CLASS_FILE}',
        'description': '借鉴 spectre，把 jad → 编辑 → mc → retransform 封装为热替换工作台。',
    },
]

def _catalog_tool_dir_name(name: str) -> str:
    """Return stable local/Pod directory name without version suffix."""
    return re.sub(r'-[vV]?\d+(?:\.\d+)*$', '', name).strip() or name


def _doc_tool_catalog_entry(name: str, description: str, usage_markdown: str,
                            launch_command: str = '',
                            parameters_schema: Optional[Dict[str, Any]] = None,
                            executable_path: str = '') -> Dict[str, Any]:
    tool_dir_name = _catalog_tool_dir_name(name)
    install_root = f'/tmp/diagnostic-tools/{tool_dir_name}'
    local_root = _PREBUILT_DIAGNOSTIC_TOOL_ROOT / tool_dir_name
    archive_path = f'{install_root}/{name}-linux.tar.gz'
    systems = ['linux', 'macos', 'windows']
    artifacts = []
    for system in systems:
        file_name = f'{name}-{system}.tar.gz'
        file_path = local_root / system / file_name
        artifact = {
            'system': system,
            'source_url': '',
            'file_name': file_name,
            'install_path': f'{install_root}/{file_name}',
        }
        if file_path.exists() and file_path.stat().st_size > 0:
            artifact.update({
                'file_path': str(file_path),
                'file_size': file_path.stat().st_size,
            })
        artifacts.append(artifact)
    readme_path = local_root / 'README.md'
    if readme_path.exists():
        try:
            usage_markdown = readme_path.read_text(encoding='utf-8', errors='replace').strip() or usage_markdown
        except OSError:
            pass
    return {
        'name': name,
        'description': description,
        'tool_type': 'generic',
        'version': name.rsplit('-', 1)[-1].lstrip('v') if '-' in name else '',
        'source_url': '',
        'file_name': f'{name}-linux.tar.gz',
        'install_path': archive_path,
        'supported_systems': systems,
        'artifacts': artifacts,
        'usage_markdown': usage_markdown,
        'launch_command': launch_command,
        'parameters_schema': parameters_schema or {},
        'source_manifest': {
            'archive_path': archive_path,
            'extract_dir': f'{install_root}/current',
            'executable_path': executable_path,
            'output_dir': '${TASK_OUTPUT_DIR}',
            'parameters_schema': parameters_schema or {},
        },
        'is_builtin': True,
    }


_REFERENCE_TOOL_CATALOG = [
    {
        'name': 'arthas-boot',
        'description': 'Alibaba Arthas Java 诊断启动器，适合在线 attach、thread、watch、trace、profiler 等场景。',
        'tool_type': 'arthas',
        'version': 'latest',
        'source_url': 'https://arthas.aliyun.com/arthas-boot.jar',
        'file_name': 'arthas-boot.jar',
        'install_path': _DEFAULT_ARTHAS_INSTALL_PATH,
        'supported_systems': _DEFAULT_SUPPORTED_SYSTEMS,
        'artifacts': [
            {
                'system': system,
                'source_url': 'https://arthas.aliyun.com/arthas-boot.jar',
                'file_name': 'arthas-boot.jar',
                'install_path': _DEFAULT_ARTHAS_INSTALL_PATH,
            }
            for system in _DEFAULT_SUPPORTED_SYSTEMS
        ],
        'usage_markdown': '1. 分发到 Pod 的 /tmp/arthas/arthas-boot.jar。\n2. 执行 java -jar /tmp/arthas/arthas-boot.jar --target-ip 127.0.0.1。\n3. 通过连接中心或快速诊断执行 thread/watch/trace/profiler。',
        'launch_command': 'java -jar /tmp/arthas/arthas-boot.jar',
    },
    {
        'name': 'async-profiler',
        'description': '低开销 Java 采样分析工具，用于 CPU、alloc、lock 等火焰图采样。',
        'tool_type': 'async-profiler',
        'version': '2.10',
        'source_url': 'https://github.com/async-profiler/async-profiler/releases/download/v2.10/async-profiler-2.10-linux-x64.tar.gz',
        'file_name': 'async-profiler-2.10-linux-x64.tar.gz',
        'install_path': '/tmp/arthas/async-profiler.tar.gz',
        'supported_systems': ['linux-x64', 'linux-arm64'],
        'artifacts': [
            {
                'system': 'linux-x64',
                'source_url': 'https://github.com/async-profiler/async-profiler/releases/download/v2.10/async-profiler-2.10-linux-x64.tar.gz',
                'file_name': 'async-profiler-2.10-linux-x64.tar.gz',
                'install_path': '/tmp/arthas/async-profiler.tar.gz',
            },
            {
                'system': 'linux-arm64',
                'source_url': 'https://github.com/async-profiler/async-profiler/releases/download/v2.10/async-profiler-2.10-linux-arm64.tar.gz',
                'file_name': 'async-profiler-2.10-linux-arm64.tar.gz',
                'install_path': '/tmp/arthas/async-profiler.tar.gz',
            },
        ],
        'usage_markdown': '1. 分发压缩包到 Pod 后解压到 /tmp/arthas/async-profiler。\n2. 使用 profiler.sh -d 60 -e cpu -f /tmp/cpu.html <pid>。\n3. 采样结束后从 /tmp/cpu.html 下载结果。',
        'launch_command': '/tmp/arthas/async-profiler/profiler.sh -d 60 -e cpu -f /tmp/cpu.html <pid>',
    },
    {
        'name': 'jattach',
        'description': 'JVM attach 辅助工具，适合容器内没有完整 JDK 工具链时触发诊断命令。',
        'tool_type': 'jattach',
        'version': '2.2',
        'source_url': 'https://github.com/jattach/jattach/releases/download/v2.2/jattach',
        'file_name': 'jattach-linux-x64',
        'install_path': '/tmp/arthas/jattach',
        'supported_systems': ['linux-x64', 'linux-arm64'],
        'artifacts': [
            {
                'system': 'linux-x64',
                'source_url': 'https://github.com/jattach/jattach/releases/download/v2.2/jattach',
                'file_name': 'jattach-linux-x64',
                'install_path': '/tmp/arthas/jattach',
            },
            {
                'system': 'linux-arm64',
                'source_url': 'https://github.com/jattach/jattach/releases/download/v2.2/jattach-linux-arm64.tgz',
                'file_name': 'jattach-linux-arm64',
                'install_path': '/tmp/arthas/jattach',
                'archive_member': 'jattach',
            },
        ],
        'usage_markdown': '1. 分发到 /tmp/arthas/jattach 并 chmod +x。\n2. 执行 /tmp/arthas/jattach <pid> properties 或 load instrument false <agent>。\n3. 与 Arthas/async-profiler 组合用于 attach 场景兜底。',
        'launch_command': '/tmp/arthas/jattach <pid> properties',
    },
    _doc_tool_catalog_entry(
        'k8s_scan-v2.0.3',
        'K8S 全景诊断信息采集工具，用于采集 Namespace、Pod、节点拓扑和资源 request/limit 运行时信息。',
        '1. 从后台上传对应系统制品并分发到目标环境。\n2. 配置 kubeconfig 或集群访问参数。\n3. 执行全景扫描，收集 Namespace、Pod、Node、资源配额与运行时状态。\n4. 用于问题初筛、资源配置核对和巡检报告生成。',
        './k8s_scan --namespace ${namespace:-default} --output "${TASK_OUTPUT_DIR}"',
        parameters_schema={
            'type': 'object',
            'properties': {
                'namespace': {
                    'type': 'string',
                    'title': 'Namespace',
                    'default': 'default',
                    'description': '巡检目标 Namespace，默认使用 default；也可由任务目标上下文覆盖。',
                },
            },
            'required': [],
        },
        executable_path='/tmp/diagnostic-tools/k8s_scan/current/k8s_scan',
    ),
    _doc_tool_catalog_entry(
        'redis_scan-V2.1.11',
        'Redis Key 前缀数量与内存分析工具，用于在线或离线采集 Redis Key 分布证据。',
        '1. 从后台上传 macOS/Linux/Windows 对应制品。\n2. 准备 Redis 连接信息或离线采样文件。\n3. 扫描 Key 前缀、数量、内存占用和热点分布。\n4. 用于定位大 Key、异常前缀膨胀和缓存治理问题。',
        './redis_scan --host <host> --port <port> --pattern "*"',
    ),
    _doc_tool_catalog_entry(
        'form_load_statistics-1.0.0',
        '表单加载耗时分析工具，支持多目录扫描、YAML 配置、ZIP 流式读取和可视化报表生成。',
        '1. 从后台上传对应系统制品。\n2. 指定日志目录、YAML 配置或 ZIP 日志包。\n3. 解析表单加载链路耗时，聚合慢加载接口和关键阶段。\n4. 生成 HTML/CSV 报表用于性能环境回归对比。',
        './form_load_statistics --config config.yaml --input ./logs --output ./report',
    ),
    _doc_tool_catalog_entry(
        'error_log_statistics-v1.1.6',
        '错误日志分析工具，支持错误分类、趋势分析和交互式 HTML 报告生成。',
        '1. 从后台上传对应系统制品。\n2. 指定一个或多个日志目录，支持递归扫描。\n3. 自动识别错误关键字、异常堆栈和聚类趋势。\n4. 输出交互式 HTML 报告，辅助快速定位高频错误。',
        './error_log_statistics --input ./logs --output ./error-report.html',
    ),
    _doc_tool_catalog_entry(
        'dm_log_analyzer-1.5.0',
        '达梦日志分析工具，支持日志文件、目录和 ZIP 压缩包解析，并提供 SQL 指标分析。',
        '1. 从后台上传对应系统制品。\n2. 输入达梦数据库日志文件、目录或 ZIP 包。\n3. 解析慢查询、错误、连接和 SQL 相关指标。\n4. 输出分析报告用于数据库慢查询和异常排查。',
        './dm_log_analyzer --input ./dm-logs --output ./dm-report',
    ),
    _doc_tool_catalog_entry(
        'diag_flow-v1.0.2',
        '脚本通用入口工具，用于扫描 config/scenes 下的场景配置并按场景输出可执行清单和帮助信息。',
        '1. 从后台上传对应系统制品。\n2. 在 config/scenes 下维护诊断场景配置。\n3. 执行入口工具列出可用场景和参数帮助。\n4. 选择场景后按模板执行诊断流程，适合统一封装多类脚本。',
        './diag_flow --scenes ./config/scenes --list',
    ),
    _doc_tool_catalog_entry(
        'log_search-v3.6.9',
        '日志关键字检索工具，支持普通文本和 ZIP 日志关键字检索及聚合分析。',
        '1. 从后台上传对应系统制品。\n2. 指定文本日志目录或 ZIP 日志包。\n3. 配置关键字、正则、通配符和函数表达式。\n4. 输出命中明细与聚合结果，用于快速查找异常上下文。',
        './log_search --input ./logs --keyword ERROR --context 20',
    ),
    _doc_tool_catalog_entry(
        'log_statistics-1.0.0',
        '日志量统计工具，用于递归扫描日志目录，按类别、应用维度统计日志量级并生成 HTML 报表。',
        '1. 从后台上传对应系统制品。\n2. 指定日志根目录和应用/模块维度规则。\n3. 递归统计日志文件大小、行数、级别分布和时间趋势。\n4. 生成 HTML 报表用于容量评估和异常日志量排查。',
        './log_statistics --input ./logs --output ./log-statistics.html',
    ),
    _doc_tool_catalog_entry(
        'sy_profiler-v1.0.2',
        '容器内执行火焰图工具，用于把本地 ext 目录中的 async-profiler 扩展包复制到目标容器并自动解压执行。',
        '1. 后台上传当前系统制品，并确认 ext 目录包含目标架构 async-profiler。\n2. 分发到目标容器或可访问容器的执行节点。\n3. 指定 Pod、容器、PID、事件和采样时长执行 profiler。\n4. 下载生成的火焰图结果用于 CPU/内存热点分析。',
        './sy_profiler --pod <pod> --pid <pid> --event cpu --duration 60',
    ),
    _doc_tool_catalog_entry(
        'db_stress-v1.1.4',
        '数据库混合场景压测工具，支持达梦和 MySQL 多场景并发压测，提供 CSV 参数化和无参 SQL 写入能力。',
        '1. 从后台上传对应系统制品。\n2. 准备数据库连接、CSV 参数和压测场景配置。\n3. 配置并发、持续时间、SQL 模板和写入策略。\n4. 执行压测并输出吞吐、耗时、错误率等结果。',
        './db_stress --config config.yaml --duration 300 --concurrency 20',
    ),
]


def _now_text() -> str:
    return datetime.now().strftime('%Y-%m-%d %H:%M:%S')


def _json_dumps(data: Any) -> str:
    return json.dumps(data if data is not None else {}, ensure_ascii=False)


def _json_loads(text: Optional[str], default: Any = None) -> Any:
    if not text:
        return {} if default is None else default
    try:
        return json.loads(text)
    except (json.JSONDecodeError, TypeError) as exc:
        log.warning('JSON 解析失败: %s (input=%s...)', exc, str(text)[:80])
        return {} if default is None else default


def _row_to_task(row: Dict[str, Any], include_script: bool = False) -> Dict[str, Any]:
    item = dict(row)
    item['params'] = _json_loads(item.pop('params_json', None), {})
    item['target'] = _json_loads(item.pop('target_json', None), {})
    item['has_inline_script'] = bool(item.get('script_body'))
    if not include_script:
        item.pop('script_body', None)
    return item


def _row_to_template(row: Dict[str, Any]) -> Dict[str, Any]:
    item = dict(row)
    item['parameters_schema'] = _json_loads(item.get('parameters_schema'), {})
    return item


def _row_to_tool_package(row: Dict[str, Any]) -> Dict[str, Any]:
    item = dict(row)
    item['is_builtin'] = bool(item.get('is_builtin'))
    item['file_size'] = item.get('file_size') or 0
    item['template_count'] = item.get('template_count') or 0
    item['supported_systems'] = _json_loads(item.get('supported_systems_json'), [])
    item['artifacts'] = _json_loads(item.get('artifacts_json'), [])
    item['source_manifest'] = _json_loads(item.get('source_manifest_json'), {})
    item.pop('supported_systems_json', None)
    item.pop('artifacts_json', None)
    item.pop('source_manifest_json', None)
    return item


def _safe_int(value: Any) -> Optional[int]:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _normalize_execution_source(value: Any) -> Optional[str]:
    source = (value or '').strip().lower()
    aliases = {
        'inline': 'inline_script',
        'upload': 'inline_script',
        'path': 'inline_script',
        'template': 'script_template',
        'capability': 'diagnosis_capability',
    }
    source = aliases.get(source, source)
    return source if source in _ALLOWED_EXECUTION_SOURCES else None


def _normalize_target_type(value: Any) -> str:
    target_type = (value or '').strip().lower()
    if not target_type:
        return 'node'
    return target_type if target_type in _ALLOWED_TARGET_TYPES else 'node'


class _TaskSourceError(ValueError):
    def __init__(self, reason_code: str, message: str):
        super().__init__(message)
        self.reason_code = reason_code


def _source_actor(user_id: int, task: Optional[Dict[str, Any]] = None) -> Any:
    try:
        return _execution_user(user_id, task=task)
    except Exception as original_error:
        try:
            actor = current_user
            actor_id = int(getattr(actor, 'id', 0) or 0)
        except Exception:
            actor = None
            actor_id = 0
        if actor is not None and actor_id == int(user_id):
            role = getattr(actor, 'role', 'user') or 'user'
            return SimpleNamespace(
                id=actor_id,
                username=getattr(actor, 'username', '') or '',
                role=role,
                status='active',
                is_admin=bool(getattr(actor, 'is_admin', False) or role == 'admin'),
                is_active=True,
                is_proactive=False,
            )
        raise original_error


def _capability_authority(capability: Dict[str, Any], actor: Any) -> Dict[str, Any]:
    status = str(capability.get('status') or 'active').strip().lower()
    if status not in {'active', 'published'}:
        raise _TaskSourceError('source_unavailable', 'diagnosis capability is disabled or unpublished')

    owner_user_id = _safe_int(AuthorizationService._capability_owner_user_id(capability))
    visibility = str(capability.get('visibility') or 'public').strip().lower()
    if not AuthorizationService.can_access_capability(actor, capability):
        raise _TaskSourceError('source_forbidden', 'diagnosis capability is not authorized for this user')
    if actor.is_admin:
        access_mode = 'admin'
    elif visibility == 'public':
        access_mode = 'public'
    else:
        access_mode = 'owner'

    return {
        'status': status,
        'visibility': visibility,
        'owner_user_id': owner_user_id,
        'access_mode': access_mode,
    }


def _normalized_mcp_param_key(value: Any) -> str:
    return re.sub(r'[^a-z0-9]', '', str(value or '').lower())


def _mcp_params_contain_secret(value: Any) -> bool:
    if isinstance(value, dict):
        for key, child in value.items():
            normalized = _normalized_mcp_param_key(key)
            if any(marker in normalized for marker in _MCP_SECRET_KEY_MARKERS):
                return True
            if _mcp_params_contain_secret(child):
                return True
    elif isinstance(value, list):
        return any(_mcp_params_contain_secret(item) for item in value)
    return False


def _mcp_public_tool_schema(tool: Dict[str, Any]) -> Dict[str, Any]:
    from api.mcp_proxy import mcp_tool_parameters_schema

    try:
        raw_schema = mcp_tool_parameters_schema(tool)
    except ValueError as exc:
        raise _TaskSourceError('tool_definition_invalid', str(exc)) from exc
    if raw_schema.get('type') not in (None, 'object'):
        raise _TaskSourceError('tool_definition_invalid', 'MCP tool definition has an invalid input schema')
    return _copy_json_safe_value(raw_schema)


def _normalize_mcp_tool_params(tool_params: Any, schema: Dict[str, Any]) -> Dict[str, Any]:
    if not isinstance(tool_params, dict):
        raise _TaskSourceError('mcp_params_invalid', 'MCP tool_params must be an object')
    if _mcp_params_contain_secret(tool_params):
        raise _TaskSourceError(
            'mcp_params_forbidden',
            'MCP tool_params cannot contain client connection or credential fields',
        )
    properties = schema.get('properties') if isinstance(schema.get('properties'), dict) else {}
    if schema.get('additionalProperties') is False:
        unknown = sorted(set(tool_params) - set(properties))
        if unknown:
            raise _TaskSourceError('mcp_params_invalid', f"unsupported MCP tool parameter: {unknown[0]}")
    try:
        normalized = _normalize_tool_params_with_schema(tool_params, schema)
    except ValueError as exc:
        raise _TaskSourceError('mcp_params_invalid', str(exc)) from exc
    for key, definition in properties.items():
        if not isinstance(definition, dict) or key not in normalized:
            continue
        value = normalized[key]
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            minimum = definition.get('minimum')
            maximum = definition.get('maximum')
            if minimum is not None and value < minimum:
                raise _TaskSourceError('mcp_params_invalid', f'MCP tool parameter is below minimum: {key}')
            if maximum is not None and value > maximum:
                raise _TaskSourceError('mcp_params_invalid', f'MCP tool parameter exceeds maximum: {key}')
    return normalized


def _mcp_source_parts(metadata: Dict[str, Any]) -> tuple[int, str, str]:
    snapshot = metadata.get('source_snapshot') if isinstance(metadata.get('source_snapshot'), dict) else {}
    metadata_source_id = str(metadata.get('source_id') or '').strip()
    snapshot_source_id = str(snapshot.get('source_id') or '').strip()
    # 外部 MCP 的 tool_name 可能含非 ASCII；compare_digest 只接受纯 ASCII str 或 bytes
    if metadata_source_id and snapshot_source_id and not secrets.compare_digest(
        metadata_source_id.encode("utf-8"),
        snapshot_source_id.encode("utf-8"),
    ):
        raise _TaskSourceError('source_invalid', 'MCP source binding metadata is inconsistent')
    source_id = metadata_source_id or snapshot_source_id

    metadata_registration_id = _safe_int(metadata.get('registration_id'))
    snapshot_registration_id = _safe_int(snapshot.get('registration_id'))
    if metadata.get('registration_id') not in (None, '') and not metadata_registration_id:
        raise _TaskSourceError('source_invalid', 'MCP registration_id is invalid')
    if snapshot.get('registration_id') not in (None, '') and not snapshot_registration_id:
        raise _TaskSourceError('source_invalid', 'MCP source snapshot registration_id is invalid')
    if (
        metadata_registration_id
        and snapshot_registration_id
        and metadata_registration_id != snapshot_registration_id
    ):
        raise _TaskSourceError('source_invalid', 'MCP source binding metadata is inconsistent')
    registration_id = metadata_registration_id or snapshot_registration_id

    metadata_tool_name = str(metadata.get('tool_name') or '').strip()
    snapshot_tool_name = str(snapshot.get('tool_name') or '').strip()
    if metadata_tool_name and snapshot_tool_name and not secrets.compare_digest(
        metadata_tool_name.encode("utf-8"),
        snapshot_tool_name.encode("utf-8"),
    ):
        raise _TaskSourceError('source_invalid', 'MCP source binding metadata is inconsistent')
    tool_name = metadata_tool_name or snapshot_tool_name
    if source_id and (registration_id in (None, '') or not tool_name):
        source_parts = source_id.split(':', 1)
        if len(source_parts) == 2:
            registration_id = registration_id or source_parts[0]
            tool_name = tool_name or source_parts[1]
    registration_id = _safe_int(registration_id)
    if not registration_id or not tool_name or ':' in tool_name:
        raise _TaskSourceError(
            'source_invalid',
            'mcp_tool source_id must use registration_id:tool_name',
        )
    canonical_source_id = f'{registration_id}:{tool_name}'
    if source_id and not secrets.compare_digest(
        source_id.encode("utf-8"), canonical_source_id.encode("utf-8")
    ):
        raise _TaskSourceError('source_invalid', 'MCP source_id does not match registration and tool')
    return registration_id, tool_name, canonical_source_id


def _mcp_requested_scope(metadata: Dict[str, Any]):
    target = metadata.get('target')
    if not isinstance(target, dict) or not target:
        raise _TaskSourceError('invalid_scope', 'MCP task requires a stable target scope')
    from services.agent_harness.contracts import DiagnosisScope

    try:
        return DiagnosisScope.from_dict(target)
    except ValueError as exc:
        raise _TaskSourceError('invalid_scope', f'invalid MCP task target scope: {exc}') from exc


def _resolve_mcp_task_source(
    metadata: Dict[str, Any],
    user_id: int,
    *,
    resolve_connection: bool = False,
) -> Dict[str, Any]:
    from api import mcp_proxy
    from services.agent_harness.contracts import DiagnosisScope

    registration_id, tool_name, source_id = _mcp_source_parts(metadata)
    token_entry = mcp_proxy.get_user_mcp_token(user_id, registration_id)
    if not token_entry:
        raise _TaskSourceError('foreign_owner', 'MCP registration is missing or belongs to another user')
    if not token_entry.get('is_active'):
        raise _TaskSourceError('inactive', 'MCP registration is inactive')
    if mcp_proxy._token_is_expired(token_entry):
        raise _TaskSourceError('expired', 'MCP registration has expired')
    allowed_tools = mcp_proxy._persisted_allowed_tools(token_entry)
    if not allowed_tools:
        raise _TaskSourceError('invalid_allowlist', 'MCP registration has an invalid tool allowlist')
    if tool_name not in allowed_tools:
        raise _TaskSourceError('tool_not_allowed', 'MCP tool is not present in the registration allowlist')

    registrations = mcp_proxy.list_user_mcp_registrations(user_id)
    registration = next(
        (item for item in registrations if _safe_int(item.get('id')) == registration_id),
        None,
    )
    if not registration or registration.get('user_id') != user_id:
        raise _TaskSourceError('foreign_owner', 'MCP registration is not authoritative for this user')
    tool = next(
        (
            item
            for item in registration.get('tools') or []
            if isinstance(item, dict) and item.get('name') == tool_name
        ),
        None,
    )
    if not tool:
        raise _TaskSourceError('tool_definition_missing', 'MCP tool definition is unavailable')
    schema = _mcp_public_tool_schema(tool)
    tool_params = _normalize_mcp_tool_params(metadata.get('tool_params') or {}, schema)

    scope_data = _json_loads(token_entry.get('scope_json'), {})
    scope_data.setdefault('scope_type', token_entry.get('scope_type'))
    try:
        stable_scope = DiagnosisScope.from_dict(scope_data)
    except ValueError as exc:
        raise _TaskSourceError('invalid_scope', f'invalid MCP stable scope: {exc}') from exc
    requested_scope = _mcp_requested_scope(metadata)
    if not mcp_proxy.mcp_scopes_match(stable_scope, requested_scope):
        raise _TaskSourceError('scope_mismatch', 'MCP registration does not match the task stable scope')

    public_tool = mcp_proxy.public_mcp_tool_definition(tool)
    revision_registration = {
        'id': registration_id,
        'user_id': token_entry.get('user_id'),
        'is_active': token_entry.get('is_active'),
        'expires_at': token_entry.get('expires_at'),
        'scope_type': token_entry.get('scope_type'),
        'scope_json': scope_data,
        'allowed_tools_json': list(allowed_tools),
    }
    definition = {
        'id': source_id,
        'source': 'mcp_tool',
        'source_id': source_id,
        'registration_id': registration_id,
        'user_id': token_entry.get('user_id'),
        'is_active': bool(token_entry.get('is_active')),
        'tool_name': tool_name,
        'name': tool.get('name') or tool_name,
        'description': tool.get('description') or '',
        'status': 'active',
        'expires_at': token_entry.get('expires_at'),
        'scope_type': token_entry.get('scope_type'),
        'scope_json': scope_data,
        'allowed_tools': list(allowed_tools),
        'parameters_schema': schema,
        'tool_definition': public_tool,
        'tool_params': tool_params,
        '__authority__': {'owner_user_id': user_id, 'access_mode': 'owner'},
    }
    result = {
        'execution_source': 'mcp_tool',
        'source_id': source_id,
        'registration_id': registration_id,
        'tool_name': tool_name,
        'definition': definition,
        'tool_params': tool_params,
        'source_revision_digest': mcp_proxy.mcp_source_revision_digest(
            revision_registration,
            tool,
        ),
    }
    if resolve_connection:
        resolution, resolution_error = mcp_proxy.resolve_mcp_token_connection(token_entry)
        if not resolution:
            raise _TaskSourceError(
                'mcp_disconnected',
                resolution_error or 'MCP connection for the current stable-scope target is unavailable',
            )
        connection = resolution.get('connection')
        if connection is None:
            raise _TaskSourceError('mcp_disconnected', 'resolved MCP connection is unavailable')
        verify = getattr(connection, 'ensure_jvm_transport', None)
        if callable(verify) and not verify(scope_data.get('pod_uid') or (resolution.get('runtime_target') or {}).get('pod_uid')):
            raise _TaskSourceError('mcp_disconnected', 'JVM identity or transport unavailable')
        is_alive = getattr(connection, 'is_alive', None)
        if callable(is_alive) and not is_alive():
            raise _TaskSourceError('mcp_disconnected', 'resolved MCP connection is not alive')
        result['connection'] = connection
        result['runtime_target'] = {
            key: value
            for key, value in (resolution.get('runtime_target') or {}).items()
            if key not in {'connection_id', 'connection'}
        }
    return result


def _option_label(name: str, version: str = '') -> str:
    name = (name or '').strip()
    version = (version or '').strip()
    if version and version.lower() not in name.lower():
        return f'{name}-{version}'
    return name


def _is_archive_path(path: str) -> bool:
    normalized = (path or '').strip().strip('"\'').lower()
    return any(normalized.endswith(suffix) for suffix in _TOOL_ARCHIVE_SUFFIXES)


def _launch_command_points_to_archive(command: str) -> bool:
    command = (command or '').strip()
    if not command:
        return False
    try:
        tokens = shlex.split(command)
    except ValueError:
        tokens = command.split()
    first_token = tokens[0] if tokens else command
    return _is_archive_path(first_token)


def _validate_tool_launch_command(command: Any) -> str:
    launch_command = (command or '').strip()
    if _launch_command_points_to_archive(launch_command):
        raise ValueError(
            'launch_command 不能指向压缩包；请将压缩包配置到 install_path/archive_path，'
            '并把 launch_command 配置为解压后的入口命令'
        )
    return launch_command


def _default_tool_extract_dir(install_path: str) -> str:
    if not _is_archive_path(install_path):
        return ''
    parent = str(Path(install_path).parent).replace('\\', '/')
    return f'{parent}/current'


def _tool_package_manifest(package: Dict[str, Any]) -> Dict[str, Any]:
    manifest = package.get('source_manifest')
    if isinstance(manifest, dict):
        return manifest
    manifest = _json_loads(package.get('source_manifest_json'), {})
    return manifest if isinstance(manifest, dict) else {}


def _tool_package_parameters_schema(package: Dict[str, Any]) -> Dict[str, Any]:
    schema = package.get('parameters_schema')
    if isinstance(schema, str):
        schema = _json_loads(schema, {})
    if isinstance(schema, dict) and schema:
        return schema
    manifest_schema = _tool_package_manifest(package).get('parameters_schema')
    return manifest_schema if isinstance(manifest_schema, dict) else {}


def _tool_package_source_snapshot(package: Dict[str, Any]) -> Dict[str, Any]:
    manifest = _tool_package_manifest(package)
    return {
        'id': package.get('id'),
        'source': 'tool_package',
        'name': package.get('name'),
        'version': package.get('version'),
        'tool_type': package.get('tool_type'),
        'status': package.get('status'),
        'install_path': package.get('install_path'),
        'launch_command': package.get('launch_command'),
        'sha256': package.get('sha256') or '',
        'supported_systems': package.get('supported_systems') or [],
        'artifacts': package.get('artifacts') or [],
        'parameters_schema': _tool_package_parameters_schema(package),
        'extract_dir': manifest.get('extract_dir') or _default_tool_extract_dir(package.get('install_path') or ''),
        'executable_path': manifest.get('executable_path') or '',
        'output_dir': manifest.get('output_dir') or '${TASK_OUTPUT_DIR}',
    }


def _revision_json_value(value: Any, default: Any) -> Any:
    if isinstance(value, (dict, list)):
        return value
    if isinstance(value, str):
        parsed = _json_loads(value, default)
        return parsed if isinstance(parsed, type(default)) else default
    return default


def _file_revision_digest(path_value: Any) -> str:
    path_text = str(path_value or '').strip()
    if not path_text:
        return ''
    try:
        path = Path(path_text)
        if not path.exists() or not path.is_file():
            return ''
        digest = hashlib.sha256()
        with path.open('rb') as source_file:
            for chunk in iter(lambda: source_file.read(1024 * 1024), b''):
                digest.update(chunk)
        return digest.hexdigest()
    except OSError:
        return ''


def _source_revision_semantics(source: str, definition: Dict[str, Any]) -> Dict[str, Any]:
    source = _normalize_execution_source(source)
    row = dict(definition or {})
    authority = row.get('__authority__') if isinstance(row.get('__authority__'), dict) else {}
    if source == 'script_template':
        return {
            'source': source,
            'id': row.get('id'),
            'version': row.get('version') or '',
            'runtime': row.get('runtime') or '',
            'script_body': row.get('script_body') or '',
            'default_timeout': row.get('default_timeout'),
            'tool_package_id': row.get('tool_package_id'),
            'capability_id': row.get('capability_id'),
            'status': row.get('status') or '',
            'risk_level': row.get('risk_level') or '',
            'parameters_schema': _revision_json_value(row.get('parameters_schema'), {}),
            'authority': authority,
        }
    if source == 'tool_package':
        artifacts = row.get('artifacts')
        if not isinstance(artifacts, list):
            artifacts = _revision_json_value(row.get('artifacts_json'), [])
        artifact_revisions = []
        for artifact in artifacts:
            if not isinstance(artifact, dict):
                continue
            artifact_revisions.append({
                'system': artifact.get('system') or '',
                'file_name': artifact.get('file_name') or '',
                'sha256': artifact.get('sha256') or '',
                'file_revision_digest': _file_revision_digest(artifact.get('file_path')),
            })
        return {
            'source': source,
            'id': row.get('id'),
            'name': row.get('name') or '',
            'version': row.get('version') or '',
            'tool_type': row.get('tool_type') or '',
            'status': row.get('status') or '',
            'launch_command': row.get('launch_command') or '',
            'install_path': row.get('install_path') or '',
            'file_name': row.get('file_name') or '',
            'sha256': row.get('sha256') or '',
            'file_revision_digest': _file_revision_digest(row.get('file_path')),
            'source_manifest': row.get('source_manifest')
            if isinstance(row.get('source_manifest'), dict)
            else _revision_json_value(row.get('source_manifest_json'), {}),
            'parameters_schema': _tool_package_parameters_schema(row),
            'artifacts': artifact_revisions,
            'authority': authority,
        }
    if source == 'diagnosis_capability':
        handler_files = {}
        if str(row.get('handler_key') or '').strip():
            for relative_path in (
                'services/ai_skill_handler.py',
                'services/mcp_skill_handler.py',
            ):
                handler_files[relative_path] = _file_revision_digest(relative_path)
        return {
            'source': source,
            'id': row.get('id'),
            'name': row.get('name') or '',
            'version': row.get('version') or '',
            'category': row.get('category') or '',
            'level': row.get('level'),
            'status': row.get('status') or '',
            'risk_level': row.get('risk_level') or '',
            'arthas_command': row.get('arthas_command') or '',
            'steps': _revision_json_value(row.get('steps_json'), []),
            'handler': row.get('handler') or '',
            'handler_key': row.get('handler_key') or '',
            'confirm_required': bool(row.get('confirm_required')),
            'estimated_duration': row.get('estimated_duration'),
            'params_schema': _revision_json_value(
                row.get('params_schema') or row.get('parameters_schema') or row.get('param_schema'),
                {},
            ),
            'evidence_expectations': _revision_json_value(
                row.get('evidence_expectations_json'),
                ['arthas_output'],
            ),
            'handler_files': handler_files,
            'authority': authority,
        }
    if source == 'mcp_tool':
        from api.mcp_proxy import mcp_source_revision_semantics

        registration = {
            'id': row.get('registration_id'),
            'user_id': row.get('user_id') or authority.get('owner_user_id'),
            'is_active': row.get('is_active', str(row.get('status') or '').lower() == 'active'),
            'expires_at': row.get('expires_at') or '',
            'scope_type': row.get('scope_type') or '',
            'scope_json': _revision_json_value(row.get('scope_json'), {}),
            'allowed_tools_json': row.get('allowed_tools') or [],
        }
        tool = row.get('tool_definition') if isinstance(row.get('tool_definition'), dict) else {
            'name': row.get('tool_name') or row.get('name') or '',
            'description': row.get('description') or '',
            'inputSchema': row.get('parameters_schema') or {},
        }
        return mcp_source_revision_semantics(registration, tool)
    raise ValueError('unsupported source revision type')


def _source_revision_digest(source: str, definition: Dict[str, Any]) -> str:
    semantics = _source_revision_semantics(source, definition)
    payload = json.dumps(
        semantics,
        ensure_ascii=False,
        sort_keys=True,
        separators=(',', ':'),
        allow_nan=False,
    )
    return hashlib.sha256(payload.encode('utf-8')).hexdigest()


def _public_source_snapshot(snapshot: Dict[str, Any]) -> Dict[str, Any]:
    allowed_keys = {
        'id', 'source', 'name', 'version', 'tool_type', 'status', 'install_path',
        'sha256', 'supported_systems', 'artifacts', 'parameters_schema', 'extract_dir',
        'executable_path', 'output_dir', 'runtime', 'default_timeout',
        'tool_package_id', 'capability_id', 'category', 'level', 'source_id',
        'registration_id', 'tool_name', 'scope_type',
    }
    return {
        key: value
        for key, value in snapshot.items()
        if key in allowed_keys
    }


def _template_source_snapshot(template: Dict[str, Any]) -> Dict[str, Any]:
    return {
        'id': template.get('id'),
        'source': 'script_template',
        'name': template.get('name'),
        'runtime': template.get('runtime'),
        'default_timeout': template.get('default_timeout'),
        'tool_package_id': template.get('tool_package_id'),
        'capability_id': template.get('capability_id'),
    }


def _capability_source_snapshot(capability: Dict[str, Any]) -> Dict[str, Any]:
    return {
        'id': capability.get('id'),
        'source': 'diagnosis_capability',
        'name': capability.get('name'),
        'category': capability.get('category'),
        'level': capability.get('level'),
        'handler_key': capability.get('handler_key'),
        'status': capability.get('status'),
    }


def _mcp_source_snapshot(definition: Dict[str, Any]) -> Dict[str, Any]:
    return _public_source_snapshot({
        'id': definition.get('source_id'),
        'source': 'mcp_tool',
        'source_id': definition.get('source_id'),
        'registration_id': definition.get('registration_id'),
        'tool_name': definition.get('tool_name'),
        'name': definition.get('name'),
        'status': definition.get('status'),
        'scope_type': definition.get('scope_type'),
        'parameters_schema': definition.get('parameters_schema') or {},
    })


def _user_can_use_capability(
    capability: Dict[str, Any],
    user_id: int,
    user_role: str = 'user',
) -> bool:
    actor = SimpleNamespace(
        id=user_id,
        is_admin=user_role == 'admin',
    )
    return AuthorizationService.can_access_capability(actor, capability)


def _current_user_can_use_capability(capability: Dict[str, Any]) -> bool:
    user_role = current_user.role if hasattr(current_user, 'role') else 'user'
    return _user_can_use_capability(capability, current_user.id, user_role)


def _tool_package_has_task_entrypoint(package: Dict[str, Any]) -> bool:
    return bool((package.get('launch_command') or '').strip() or (package.get('install_path') or '').strip())


def _tool_package_entrypoint_error(package: Dict[str, Any]) -> str:
    launch_command = (package.get('launch_command') or '').strip()
    install_path = (package.get('install_path') or '').strip()
    manifest = _tool_package_manifest(package)
    executable_path = (
        (manifest.get('executable_path') or '').strip()
        or (package.get('executable_path') or '').strip()
    )
    try:
        _validate_tool_launch_command(launch_command)
    except ValueError as exc:
        return str(exc)
    if _is_archive_path(install_path) and not launch_command and not executable_path:
        return '压缩包工具必须配置 launch_command 或 executable_path，不能直接执行压缩包'
    return ''


def _tool_package_has_local_artifact(package: Dict[str, Any]) -> bool:
    file_path = (package.get('file_path') or '').strip()
    if file_path:
        path = Path(file_path)
        if path.exists() and path.is_file():
            return True

    artifacts = package.get('artifacts')
    if not isinstance(artifacts, list):
        artifacts = _json_loads(package.get('artifacts_json'), [])
    if isinstance(artifacts, list):
        for artifact in artifacts:
            if not isinstance(artifact, dict):
                continue
            artifact_path = (artifact.get('file_path') or '').strip()
            if artifact_path:
                path = Path(artifact_path)
                if path.exists() and path.is_file():
                    return True

    is_builtin_arthas = (
        bool(package.get('is_builtin'))
        or package.get('source_type') == 'builtin'
    ) and (
        package.get('tool_type') == 'arthas'
        or package.get('file_name') == 'arthas-boot.jar'
        or package.get('name') == 'builtin-arthas-offline'
    )
    return bool(is_builtin_arthas and Path(_BUILTIN_ARTHAS_PATH).exists())


def _tool_package_task_source_unavailable_reason(
    package: Dict[str, Any],
    allow_metadata_only: bool = False,
) -> str:
    if not _tool_package_has_task_entrypoint(package):
        return '工具包缺少 launch_command 或 install_path，不能作为任务来源'
    entrypoint_error = _tool_package_entrypoint_error(package)
    if entrypoint_error:
        return entrypoint_error
    if allow_metadata_only:
        return ''
    if not _tool_package_has_local_artifact(package):
        return '工具包缺少可分发制品，请先在工具箱上传、下载或验证后再创建任务'
    return ''


def _tool_package_is_task_selectable(
    package: Dict[str, Any],
    allow_metadata_only: bool = False,
) -> bool:
    return not _tool_package_task_source_unavailable_reason(package, allow_metadata_only)


def _tool_package_to_option(package: Dict[str, Any]) -> Dict[str, Any]:
    snapshot = _tool_package_source_snapshot(package)
    revision_digest = _source_revision_digest('tool_package', package)
    parameters_schema = _tool_package_parameters_schema(package)
    return {
        'source': 'tool_package',
        'id': package.get('id'),
        'name': package.get('name') or f"tool-{package.get('id')}",
        'label': _option_label(package.get('name'), package.get('version')),
        'description': package.get('description') or package.get('usage_markdown') or '',
        'category': package.get('tool_type') or 'tool',
        'version': package.get('version') or '',
        'status': package.get('status') or 'active',
        'runtime': 'shell',
        'risk_level': 'medium',
        'tool_package_id': package.get('id'),
        'capability_id': None,
        'template_id': None,
        'has_launch_command': bool((package.get('launch_command') or '').strip()),
        'install_path': package.get('install_path') or '',
        'archive_path': package.get('install_path') if _is_archive_path(package.get('install_path') or '') else '',
        'extract_dir': snapshot.get('extract_dir') or '',
        'executable_path': snapshot.get('executable_path') or '',
        'output_dir': snapshot.get('output_dir') or '${TASK_OUTPUT_DIR}',
        'params_schema': parameters_schema,
        'parameters_schema': parameters_schema,
        'requires_distribution': True,
        'source_snapshot': _public_source_snapshot(snapshot),
        'source_revision_digest': revision_digest,
    }


def _template_to_option(template: Dict[str, Any]) -> Dict[str, Any]:
    template = _row_to_template(template)
    snapshot = _template_source_snapshot(template)
    revision_digest = _source_revision_digest('script_template', template)
    capability_status = (template.get('capability_status') or '').strip().lower()
    publication_status = (
        'published'
        if template.get('capability_id') and capability_status in {'active', 'published'}
        else 'draft'
    )
    return {
        'source': 'script_template',
        'id': template.get('id'),
        'name': template.get('name') or f"template-{template.get('id')}",
        'label': template.get('name') or f"template-{template.get('id')}",
        'description': template.get('description') or '',
        'category': 'script_template',
        'version': str(template.get('version') or ''),
        'status': publication_status,
        'publication_status': publication_status,
        'created_by': template.get('created_by'),
        'owner_user_id': template.get('created_by'),
        'runtime': template.get('runtime') or 'shell',
        'risk_level': template.get('risk_level') or 'medium',
        'tool_package_id': template.get('tool_package_id'),
        'capability_id': template.get('capability_id'),
        'template_id': template.get('id'),
        'install_path': '',
        'params_schema': template.get('parameters_schema') or {},
        'parameters_schema': template.get('parameters_schema') or {},
        'requires_distribution': bool(template.get('tool_package_id')),
        'source_snapshot': snapshot,
        'source_revision_digest': revision_digest,
    }


def _capability_to_option(capability: Dict[str, Any]) -> Dict[str, Any]:
    snapshot = _capability_source_snapshot(capability)
    revision_digest = _source_revision_digest('diagnosis_capability', capability)
    params_schema = _json_loads(
        capability.get('params_schema') or capability.get('parameters_schema') or capability.get('param_schema'),
        {}
    )
    return {
        'source': 'diagnosis_capability',
        'id': capability.get('id'),
        'name': capability.get('name') or f"capability-{capability.get('id')}",
        'label': capability.get('name') or f"capability-{capability.get('id')}",
        'description': capability.get('description') or '',
        'version': str(capability.get('version') or ''),
        'status': capability.get('status') or 'active',
        'runtime': 'arthas',
        'risk_level': capability.get('risk_level') or 'medium',
        'category': capability.get('category'),
        'level': capability.get('level'),
        'tool_package_id': None,
        'capability_id': capability.get('id'),
        'template_id': None,
        'install_path': '',
        'params_schema': params_schema,
        'parameters_schema': params_schema,
        'evidence_expectation': _json_loads(
            capability.get('evidence_expectations_json'),
            ['arthas_output'],
        ),
        'requires_distribution': False,
        'source_snapshot': _public_source_snapshot(snapshot),
        'source_revision_digest': revision_digest,
    }


def _tool_param_to_text(value: Any) -> str:
    if value is None:
        return ''
    if isinstance(value, bool):
        return 'true' if value else 'false'
    if isinstance(value, (dict, list)):
        return _json_dumps(value)
    return str(value)


def _tool_param_env_name(key: str) -> str:
    name = re.sub(r'[^A-Za-z0-9_]', '_', str(key or '').strip()).upper()
    name = re.sub(r'_+', '_', name).strip('_')
    return f'TOOL_PARAM_{name or "VALUE"}'


def _render_tool_launch_command(command_template: str, tool_params: Dict[str, Any]) -> str:
    """Render ${param} / ${param:-default} in launch_command with shell-safe values."""
    params = tool_params or {}

    def replace_default(match):
        key = match.group(1)
        default = match.group(2)
        value = params.get(key, default)
        if value in (None, ''):
            value = default
        return shlex.quote(_tool_param_to_text(value))

    command = re.sub(r'\$\{([A-Za-z0-9_.-]+):-([^}]*)\}', replace_default, command_template or '')

    def replace_param(match):
        key = match.group(1)
        if key not in params:
            return match.group(0)
        return shlex.quote(_tool_param_to_text(params.get(key)))

    return re.sub(r'\$\{([A-Za-z0-9_.-]+)\}', replace_param, command)


def _tool_param_env_lines(tool_params: Dict[str, Any]) -> list[str]:
    lines = []
    for key in sorted((tool_params or {}).keys()):
        env_name = _tool_param_env_name(key)
        env_value = shlex.quote(_tool_param_to_text(tool_params.get(key)))
        lines.append(f'export {env_name}={env_value}')
    return lines


def _copy_json_safe_value(value: Any) -> Any:
    try:
        return json.loads(json.dumps(value, ensure_ascii=False))
    except (TypeError, ValueError):
        return value


def _tool_param_matches_type(value: Any, expected_type: str) -> bool:
    if expected_type == 'string':
        return isinstance(value, str)
    if expected_type == 'integer':
        return isinstance(value, int) and not isinstance(value, bool)
    if expected_type == 'number':
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    if expected_type == 'boolean':
        return isinstance(value, bool)
    if expected_type == 'array':
        return isinstance(value, list)
    if expected_type == 'object':
        return isinstance(value, dict)
    return True


def _normalize_tool_params_with_schema(tool_params: Dict[str, Any], schema: Dict[str, Any]) -> Dict[str, Any]:
    params = dict(tool_params or {})
    if not isinstance(schema, dict):
        return params
    properties = schema.get('properties') if isinstance(schema.get('properties'), dict) else {}
    required = schema.get('required') if isinstance(schema.get('required'), list) else []

    for key, prop in properties.items():
        if not isinstance(prop, dict) or 'default' not in prop:
            continue
        if key not in params or params.get(key) in (None, ''):
            params[key] = _copy_json_safe_value(prop.get('default'))

    missing = [
        str(key)
        for key in required
        if params.get(str(key)) in (None, '')
    ]
    if missing:
        raise ValueError('工具参数缺少必填项: ' + ', '.join(missing))

    for key, prop in properties.items():
        if not isinstance(prop, dict) or key not in params or params.get(key) in (None, ''):
            continue
        value = params.get(key)
        expected_types = prop.get('type')
        if isinstance(expected_types, str):
            expected_types = [expected_types]
        if isinstance(expected_types, list) and expected_types:
            if not any(_tool_param_matches_type(value, str(item)) for item in expected_types):
                raise ValueError(f'工具参数类型不匹配: {key} 应为 {"/".join(map(str, expected_types))}')
        enum_values = prop.get('enum')
        if isinstance(enum_values, list) and enum_values and value not in enum_values:
            raise ValueError(f'工具参数取值不合法: {key}')
    return params


def _build_tool_package_script(package: Dict[str, Any], tool_params: Optional[Dict[str, Any]] = None) -> str:
    launch_command = _validate_tool_launch_command(package.get('launch_command'))
    install_path = (package.get('install_path') or '').strip()
    if not launch_command and not install_path:
        raise ValueError('tool_package requires launch_command or install_path')
    tool_params = tool_params if isinstance(tool_params, dict) else {}
    manifest = _tool_package_manifest(package)
    tool_params = _normalize_tool_params_with_schema(tool_params, _tool_package_parameters_schema(package))
    is_archive_install = _is_archive_path(install_path)
    extract_dir = (
        (manifest.get('extract_dir') or '').strip()
        or (package.get('extract_dir') or '').strip()
        or _default_tool_extract_dir(install_path)
    )
    executable_path = (
        (manifest.get('executable_path') or '').strip()
        or (package.get('executable_path') or '').strip()
    )
    if is_archive_install and not launch_command and not executable_path:
        raise ValueError('压缩包工具必须配置 launch_command 或 executable_path，不能直接执行压缩包')

    lines = [
        'set -e',
        f"# Task Center tool package: {shlex.quote(str(package.get('name') or 'tool'))}",
        'TASK_RUN_ID="${TASK_RUN_ID:-manual}"',
        'if [ -z "${TASK_OUTPUT_DIR:-}" ]; then',
        '  if [ "$TASK_RUN_ID" = "manual" ]; then',
        '    TASK_OUTPUT_DIR="$(mktemp -d /tmp/task-center-run-XXXXXX)"',
        '  else',
        '    TASK_OUTPUT_DIR="/tmp/task-center-runs/$TASK_RUN_ID"',
        '  fi',
        'fi',
        'mkdir -p "$TASK_OUTPUT_DIR"',
        'export TASK_RUN_ID TASK_OUTPUT_DIR',
        'echo "TASK_OUTPUT_DIR=$TASK_OUTPUT_DIR"',
    ]
    lines.extend(_tool_param_env_lines(tool_params))
    if install_path:
        lines.append(f"TOOL_INSTALL_PATH={shlex.quote(install_path)}")
        lines.append('TOOL_INSTALL_DIR="$(dirname "$TOOL_INSTALL_PATH")"')
        lines.append('export TOOL_INSTALL_PATH TOOL_INSTALL_DIR')
        if is_archive_install:
            if extract_dir:
                lines.append(f"TOOL_EXTRACT_DIR={shlex.quote(extract_dir)}")
            else:
                lines.append('TOOL_EXTRACT_DIR="${TOOL_INSTALL_DIR}/current"')
            lines.append('export TOOL_EXTRACT_DIR')
            lines.append('mkdir -p "$TOOL_EXTRACT_DIR"')
            lines.append('case "$TOOL_INSTALL_PATH" in')
            lines.append('  *.tar.gz|*.tgz) tar -xzf "$TOOL_INSTALL_PATH" -C "$TOOL_EXTRACT_DIR" ;;')
            lines.append('  *.zip) unzip -oq "$TOOL_INSTALL_PATH" -d "$TOOL_EXTRACT_DIR" ;;')
            lines.append('  *) echo "unsupported archive: $TOOL_INSTALL_PATH" >&2; exit 2 ;;')
            lines.append('esac')
            if executable_path:
                lines.append(f"TOOL_EXECUTABLE={shlex.quote(executable_path)}")
                lines.append('export TOOL_EXECUTABLE')
                lines.append('chmod +x "$TOOL_EXECUTABLE" 2>/dev/null || true')
            lines.append('cd "$TOOL_EXTRACT_DIR"')
        else:
            lines.append('if [ -n "$TOOL_INSTALL_PATH" ]; then')
            lines.append('  cd "$TOOL_INSTALL_DIR" 2>/dev/null || true')
            lines.append('fi')
    if executable_path and not is_archive_install:
        lines.append(f"TOOL_EXECUTABLE={shlex.quote(executable_path)}")
        lines.append('export TOOL_EXECUTABLE')
        lines.append('chmod +x "$TOOL_EXECUTABLE" 2>/dev/null || true')
    if launch_command:
        rendered_command = _render_tool_launch_command(launch_command, tool_params)
        lines.append(f"TOOL_LAUNCH_COMMAND={shlex.quote(rendered_command)}")
        lines.append('eval "$TOOL_LAUNCH_COMMAND"')
    elif executable_path:
        lines.append('"$TOOL_EXECUTABLE"')
    else:
        lines.append('if [ -x "$TOOL_INSTALL_PATH" ]; then')
        lines.append('  "$TOOL_INSTALL_PATH"')
        lines.append('else')
        lines.append('  sh "$TOOL_INSTALL_PATH"')
        lines.append('fi')
    return '\n'.join(lines) + '\n'


def _normalize_tool_type(value: Any) -> str:
    tool_type = (value or 'generic').strip().lower()
    return tool_type if tool_type in _TOOL_TYPES else 'generic'


def _normalize_supported_systems(value: Any) -> list:
    if isinstance(value, str):
        value = [x.strip() for x in value.split(',')]
    if not isinstance(value, list):
        return []
    result = []
    for item in value:
        text = str(item or '').strip().lower()
        if text and text not in result:
            result.append(text)
    return result


def _infer_supported_systems(tool_type: str, file_name: str = '') -> list:
    if tool_type == 'arthas' or file_name.endswith('.jar'):
        return list(_DEFAULT_SUPPORTED_SYSTEMS)
    lower_name = (file_name or '').lower()
    if 'linux' in lower_name:
        systems = []
        if 'arm64' in lower_name or 'aarch64' in lower_name:
            systems.append('linux-arm64')
        if 'x64' in lower_name or 'amd64' in lower_name or not systems:
            systems.append('linux-x64')
        return systems
    return []


def _normalize_tool_artifacts(entry: Dict[str, Any], supported_systems: Optional[list] = None) -> list:
    artifacts = entry.get('artifacts')
    if not isinstance(artifacts, list) or not artifacts:
        artifacts = [{
            'system': (supported_systems or ['universal'])[0],
            'source_url': entry.get('source_url') or '',
            'file_name': entry.get('file_name') or Path(entry.get('source_url') or '').name,
            'install_path': entry.get('install_path') or '',
        }]
    result = []
    for artifact in artifacts:
        if not isinstance(artifact, dict):
            continue
        system = str(artifact.get('system') or 'universal').strip().lower()
        file_name = secure_filename(
            artifact.get('file_name') or Path(artifact.get('source_url') or '').name
        ) or 'tool.bin'
        result.append({
            'system': system,
            'source_url': (artifact.get('source_url') or '').strip(),
            'file_name': file_name,
            'install_path': (artifact.get('install_path') or entry.get('install_path') or '').strip(),
            'archive_member': (artifact.get('archive_member') or '').strip(),
            'file_path': (artifact.get('file_path') or '').strip(),
            'file_size': int(artifact.get('file_size') or 0),
            'sha256': (artifact.get('sha256') or '').strip(),
            'downloaded_at': (artifact.get('downloaded_at') or '').strip(),
        })
    return result


def _catalog_entry_to_package(entry: Dict[str, Any]) -> Dict[str, Any]:
    supported_systems = _normalize_supported_systems(entry.get('supported_systems'))
    artifacts = _normalize_tool_artifacts(entry, supported_systems)
    if not supported_systems:
        supported_systems = _normalize_supported_systems([a.get('system') for a in artifacts])
    primary_artifact = artifacts[0] if artifacts else {}
    entry_manifest = entry.get('source_manifest') if isinstance(entry.get('source_manifest'), dict) else {}
    parameters_schema = entry.get('parameters_schema') or entry_manifest.get('parameters_schema') or {}
    install_path = (entry.get('install_path') or primary_artifact.get('install_path') or '').strip()
    launch_command = _validate_tool_launch_command(entry.get('launch_command'))
    return {
        'name': (entry.get('name') or '').strip(),
        'description': (entry.get('description') or '').strip(),
        'source_type': _TOOL_CATALOG_SOURCE,
        'source_url': (entry.get('source_url') or primary_artifact.get('source_url') or '').strip(),
        'version': (entry.get('version') or '').strip(),
        'tool_type': _normalize_tool_type(entry.get('tool_type')),
        'file_name': secure_filename(entry.get('file_name') or primary_artifact.get('file_name') or Path(entry.get('source_url') or '').name) or 'tool.bin',
        'install_path': install_path,
        'supported_systems_json': _json_dumps(supported_systems),
        'artifacts_json': _json_dumps(artifacts),
        'usage_markdown': (entry.get('usage_markdown') or '').strip(),
        'launch_command': launch_command,
        'is_builtin': bool(entry.get('is_builtin')),
        'source_manifest_json': _json_dumps({
            'catalog': _TOOL_CATALOG_SOURCE,
            'supported_systems': supported_systems,
            'source_url': entry.get('source_url') or '',
            'artifacts': artifacts,
            'local_artifacts': any((artifact.get('file_path') or '') for artifact in artifacts),
            'archive_path': entry_manifest.get('archive_path') or install_path,
            'extract_dir': entry_manifest.get('extract_dir') or _default_tool_extract_dir(install_path),
            'executable_path': entry_manifest.get('executable_path') or '',
            'output_dir': entry_manifest.get('output_dir') or '${TASK_OUTPUT_DIR}',
            'parameters_schema': parameters_schema if isinstance(parameters_schema, dict) else {},
        }),
    }


def _first_value(data: Dict[str, Any], *keys: str) -> Any:
    for key in keys:
        if key in data and data.get(key) not in (None, ''):
            return data.get(key)
    return ''


def _normalize_catalog_import_entry(entry: Dict[str, Any]) -> Dict[str, Any]:
    """兼容表格导出字段和后端参考目录字段。"""
    if not isinstance(entry, dict):
        raise ValueError('工具目录条目必须是对象')
    artifacts = _first_value(entry, 'artifacts', 'Artifacts', '文件清单', '多系统文件')
    if isinstance(artifacts, str):
        artifacts = _json_loads(artifacts, [])
    normalized_artifacts = []
    if isinstance(artifacts, list):
        for artifact in artifacts:
            if not isinstance(artifact, dict):
                continue
            normalized_artifacts.append({
                'system': _first_value(artifact, 'system', '系统', '支持系统', 'arch', '架构') or 'universal',
                'source_url': _first_value(artifact, 'source_url', 'url', 'URL', '下载地址', 'download_url'),
                'file_name': _first_value(artifact, 'file_name', '文件名', 'name', 'filename'),
                'install_path': _first_value(artifact, 'install_path', '安装路径', 'path'),
                'archive_member': _first_value(artifact, 'archive_member', '归档文件名', '解压文件'),
            })
    return {
        'name': _first_value(entry, 'name', '工具名称', '名称', 'tool_name'),
        'description': _first_value(entry, 'description', '工具说明', '说明', 'desc'),
        'tool_type': _first_value(entry, 'tool_type', '工具类型', '类型', 'type') or 'generic',
        'version': _first_value(entry, 'version', '版本'),
        'source_url': _first_value(entry, 'source_url', 'url', 'URL', '下载地址', 'download_url'),
        'file_name': _first_value(entry, 'file_name', '文件名', 'filename'),
        'install_path': _first_value(entry, 'install_path', '安装路径', 'path'),
        'supported_systems': _first_value(entry, 'supported_systems', '支持系统', '支持环境', 'systems'),
        'artifacts': normalized_artifacts,
        'usage_markdown': _first_value(entry, 'usage_markdown', '使用方法', '使用说明', 'runbook'),
        'launch_command': _first_value(entry, 'launch_command', '启动命令', '执行命令', 'command'),
    }


def _parse_catalog_import_payload(data: Any) -> tuple[list, bool]:
    """解析参考工具导入 payload，支持 JSON 数组、{tools}、{csv}/{content}。"""
    if isinstance(data, list):
        return data, False
    if not isinstance(data, dict):
        raise ValueError('导入内容必须是 JSON 对象或数组')
    download = data.get('download') is True
    raw_entries = data.get('tools') or data.get('entries') or data.get('rows')
    if raw_entries is None:
        csv_text = data.get('csv') or data.get('content') or ''
        if isinstance(csv_text, str) and csv_text.strip():
            raw_entries = _parse_catalog_csv(csv_text)
        else:
            raw_entries = []
    if isinstance(raw_entries, dict):
        raw_entries = [raw_entries]
    if not isinstance(raw_entries, list) or not raw_entries:
        raise ValueError('请提供 tools/entries/rows 工具目录数组或 csv/content 文本')
    return raw_entries, download


def _parse_catalog_csv(text: str) -> list:
    """解析表格导出的 CSV 为工具目录条目。"""
    reader = csv.DictReader(io.StringIO(text.strip('\ufeff\r\n ')))
    rows = []
    for row in reader:
        cleaned = {
            str(key or '').strip(): (value or '').strip()
            for key, value in row.items()
            if str(key or '').strip()
        }
        if any(cleaned.values()):
            rows.append(cleaned)
    return rows


def _catalog_entry_has_download_sources(entry: Dict[str, Any]) -> bool:
    artifacts = entry.get('artifacts')
    if isinstance(artifacts, list):
        return any((artifact or {}).get('source_url') for artifact in artifacts if isinstance(artifact, dict))
    return bool(entry.get('source_url'))


def _catalog_package_without_download(entry: Dict[str, Any]) -> Dict[str, Any]:
    package = _catalog_entry_to_package(entry)
    artifacts = _json_loads(package.get('artifacts_json'), [])
    available_artifacts = []
    iter_artifacts = artifacts if isinstance(artifacts, list) else []
    for artifact in iter_artifacts:
        file_path = artifact.get('file_path') or ''
        path = Path(file_path) if file_path else None
        if path and path.exists() and path.stat().st_size > 0:
            artifact['file_size'] = path.stat().st_size
            artifact['sha256'] = artifact.get('sha256') or _sha256_file(path)
            artifact['downloaded_at'] = artifact.get('downloaded_at') or _now_text()
            available_artifacts.append(artifact)
    primary = next(
        (a for a in available_artifacts if (a.get('system') or '').lower() in ('linux', 'linux-x64', 'universal')),
        available_artifacts[0] if available_artifacts else None,
    )
    if primary:
        package.update({
            'file_path': primary.get('file_path') or '',
            'file_name': primary.get('file_name') or package.get('file_name') or '',
            'file_size': int(primary.get('file_size') or 0),
            'sha256': primary.get('sha256') or '',
            'install_path': primary.get('install_path') or package.get('install_path') or '',
            'artifacts_json': _json_dumps(artifacts),
            'status': 'active',
            'downloaded_at': primary.get('downloaded_at') or _now_text(),
            'last_verified_at': _now_text(),
        })
    else:
        package.update({
            'file_path': '',
            'file_size': 0,
            'sha256': '',
            'status': 'inactive',
            'downloaded_at': '',
            'last_verified_at': '',
        })
    manifest = _json_loads(package.get('source_manifest_json'), {})
    manifest['requires_upload'] = not bool(primary)
    manifest['local_artifacts'] = bool(primary)
    manifest['note'] = (
        'catalog metadata with local prebuilt artifacts'
        if primary else
        'catalog metadata only; upload artifacts from backend'
    )
    package['source_manifest_json'] = _json_dumps(manifest)
    package['is_builtin'] = bool(entry.get('is_builtin'))
    return package


def _upsert_tool_package_from_catalog(package: Dict[str, Any]) -> Dict[str, Any]:
    existing = db.fetch_one('SELECT * FROM tool_packages WHERE name = ?', (package['name'],))
    payload = {
        'description': package.get('description', ''),
        'source_type': package.get('source_type', _TOOL_CATALOG_SOURCE),
        'source_url': package.get('source_url', ''),
        'version': package.get('version', ''),
        'tool_type': package.get('tool_type', 'generic'),
        'file_path': package.get('file_path', ''),
        'file_name': package.get('file_name', ''),
        'file_size': int(package.get('file_size') or 0),
        'sha256': package.get('sha256', ''),
        'install_path': package.get('install_path', ''),
        'supported_systems_json': package.get('supported_systems_json', '[]'),
        'artifacts_json': package.get('artifacts_json', '[]'),
        'usage_markdown': package.get('usage_markdown', ''),
        'launch_command': package.get('launch_command', ''),
        'source_manifest_json': package.get('source_manifest_json', '{}'),
        'downloaded_at': package.get('downloaded_at', ''),
        'last_verified_at': package.get('last_verified_at', ''),
        'status': package.get('status', 'inactive'),
        'is_builtin': 1 if package.get('is_builtin') else 0,
        'updated_at': _now_text(),
    }
    if existing:
        db.update('tool_packages', payload, 'id = ?', (existing['id'],))
        package_id = existing['id']
    else:
        package_id = db.insert('tool_packages', {
            'name': package['name'],
            **payload,
            'created_by': current_user.id,
        })
    row = db.fetch_one('SELECT * FROM tool_packages WHERE id = ?', (package_id,))
    return _row_to_tool_package(row)


def _download_catalog_tool(entry: Dict[str, Any]) -> Dict[str, Any]:
    package = _catalog_entry_to_package(entry)
    if not package['name']:
        raise ValueError('工具名称不能为空')
    install_path = _validate_tool_install_path(package['install_path'] or _DEFAULT_ARTHAS_INSTALL_PATH)
    package['install_path'] = install_path

    artifacts = _json_loads(package.get('artifacts_json'), [])
    if not artifacts:
        raise ValueError(f"{package['name']} 缺少 artifacts，无法下载")

    downloaded = []
    errors = []
    for artifact in artifacts:
        source_url = artifact.get('source_url') or package.get('source_url') or ''
        if not source_url:
            errors.append(f"{artifact.get('system', 'unknown')} 缺少 source_url")
            continue
        artifact_install_path = _validate_tool_install_path(
            artifact.get('install_path') or package['install_path'] or _DEFAULT_ARTHAS_INSTALL_PATH
        )
        system = artifact.get('system') or 'universal'
        target_path = _catalog_artifact_path(package, artifact)
        target_path.parent.mkdir(parents=True, exist_ok=True)
        archive_member = (artifact.get('archive_member') or '').strip()
        download_path = target_path.with_name(target_path.name + '.download') if archive_member else target_path
        try:
            if target_path.exists() and target_path.stat().st_size > 0:
                cache_hit = True
            else:
                cache_hit = False
                with urllib.request.urlopen(source_url, timeout=60) as response:
                    with download_path.open('wb') as f:
                        shutil.copyfileobj(response, f)
                if archive_member:
                    _extract_archive_member(download_path, archive_member, target_path)
                    download_path.unlink(missing_ok=True)
        except (urllib.error.URLError, TimeoutError, OSError, ValueError, tarfile.TarError) as exc:
            if archive_member:
                download_path.unlink(missing_ok=True)
                target_path.unlink(missing_ok=True)
            errors.append(f"{system}: {exc}")
            continue
        item = {
            **artifact,
            'source_url': source_url,
            'install_path': artifact_install_path,
            'file_path': str(target_path),
            'file_size': target_path.stat().st_size,
            'sha256': _sha256_file(target_path),
            'downloaded_at': _now_text(),
            'cache_hit': cache_hit,
        }
        downloaded.append(item)

    if not downloaded:
        raise RuntimeError(f"下载 {package['name']} 失败: {'; '.join(errors) or 'no artifact downloaded'}")

    primary = next((a for a in downloaded if a.get('system') in ('linux-x64', 'universal')), downloaded[0])

    package.update({
        'file_path': primary['file_path'],
        'file_name': primary.get('file_name') or package['file_name'],
        'file_size': primary['file_size'],
        'sha256': primary['sha256'],
        'install_path': primary.get('install_path') or package['install_path'],
        'artifacts_json': _json_dumps(downloaded),
        'status': 'active',
        'downloaded_at': _now_text(),
        'last_verified_at': _now_text(),
    })
    if errors:
        manifest = _json_loads(package.get('source_manifest_json'), {})
        manifest['download_errors'] = errors
        package['source_manifest_json'] = _json_dumps(manifest)
    return package


def _catalog_artifact_path(package: Dict[str, Any], artifact: Dict[str, Any]) -> Path:
    """返回参考目录 artifact 在本机缓存中的稳定路径。"""
    system = (artifact.get('system') or 'universal').strip().lower()
    target_dir = _TOOL_PACKAGE_ROOT / 'catalog' / package['name']
    if system != 'universal':
        target_dir = target_dir / system
    return target_dir / (artifact.get('file_name') or package['file_name'])


def _extract_archive_member(archive_path: Path, member_name: str, target_path: Path) -> None:
    """从参考工具归档中抽取单个文件，避免把 tgz/zip 直接分发到 Pod。"""
    if not tarfile.is_tarfile(archive_path):
        raise ValueError(f'不支持的归档格式: {archive_path.name}')
    wanted = member_name.strip().replace('\\', '/').lstrip('/')
    with tarfile.open(archive_path, 'r:*') as archive:
        for member in archive.getmembers():
            member_basename = Path(member.name).name
            member_path = member.name.replace('\\', '/').lstrip('/')
            if member.isfile() and (member_path == wanted or member_basename == wanted):
                extracted = archive.extractfile(member)
                if not extracted:
                    break
                with target_path.open('wb') as out:
                    shutil.copyfileobj(extracted, out)
                try:
                    target_path.chmod(0o755)
                except OSError:
                    pass
                return
    raise ValueError(f'归档中未找到文件: {member_name}')


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with Path(path).open('rb') as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b''):
            digest.update(chunk)
    return digest.hexdigest()


def _safe_run_id(value: Any) -> str:
    run_id = str(value or '').strip()
    if not re.fullmatch(r'[A-Za-z0-9_-]{1,80}', run_id):
        raise ValueError('run_id 不合法')
    return run_id


def _run_artifact_dir(run_id: str) -> Path:
    safe_run_id = _safe_run_id(run_id)
    base = _OUTPUT_ROOT.resolve()
    artifact_dir = (_OUTPUT_ROOT / safe_run_id / 'artifacts').resolve()
    try:
        artifact_dir.relative_to(base)
    except ValueError as exc:
        raise ValueError('产物目录不合法') from exc
    return artifact_dir


def _safe_artifact_relative_path(value: Any) -> str:
    text = str(value or '').replace('\\', '/').strip()
    while text.startswith('./'):
        text = text[2:]
    path = PurePosixPath(text)
    if not text or path.is_absolute() or '..' in path.parts:
        return ''
    safe_parts = []
    for part in path.parts:
        if not part or part == '.':
            continue
        safe = secure_filename(part)
        if not safe:
            safe = hashlib.sha1(part.encode('utf-8', errors='ignore')).hexdigest()[:10]
        safe_parts.append(safe)
    return '/'.join(safe_parts)


def _artifact_id(relative_path: str) -> str:
    return hashlib.sha1(relative_path.encode('utf-8')).hexdigest()[:16]


def _artifact_download_url(run_id: str, artifact_id: str) -> str:
    return f'/api/tasks/runs/{run_id}/artifacts/{artifact_id}/download'


def _artifact_entry(run_id: str, relative_path: str, local_path: Path,
                    pod_path: str = '') -> Dict[str, Any]:
    relative_path = _safe_artifact_relative_path(relative_path)
    size = local_path.stat().st_size if local_path.exists() else 0
    artifact_id = _artifact_id(relative_path)
    content_type = mimetypes.guess_type(relative_path)[0] or 'application/octet-stream'
    return {
        'id': artifact_id,
        'name': relative_path,
        'relative_path': relative_path,
        'size': size,
        'sha256': _sha256_file(local_path) if local_path.exists() and local_path.is_file() else '',
        'pod_path': pod_path,
        'local_path': str(local_path).replace('\\', '/'),
        'download_url': _artifact_download_url(run_id, artifact_id),
        'content_type': content_type,
    }


def _index_local_run_artifacts(run_id: str, artifact_dir: Path) -> list[Dict[str, Any]]:
    artifact_dir = artifact_dir.resolve()
    if not artifact_dir.exists() or not artifact_dir.is_dir():
        return []
    entries = []
    for path in sorted(artifact_dir.rglob('*')):
        if not path.is_file():
            continue
        relative_path = path.relative_to(artifact_dir).as_posix()
        safe_relative_path = _safe_artifact_relative_path(relative_path)
        if not safe_relative_path:
            continue
        entries.append(_artifact_entry(run_id, safe_relative_path, path))
        if len(entries) >= _MAX_TASK_ARTIFACTS:
            break
    return entries


def _collect_pod_run_artifacts(run_id: str, runner: Any, target: Dict[str, str],
                               pod_output_dir: str, local_artifact_dir: Path) -> tuple[list[Dict[str, Any]], str]:
    list_cmd = (
        f'if [ -d {shlex.quote(pod_output_dir)} ]; then '
        f'cd {shlex.quote(pod_output_dir)} && find . -type f | sed "s#^\\./##"; '
        'fi'
    )
    rc, stdout, stderr = runner.exec_pod(
        target['namespace'],
        target['pod_name'],
        _target_container_name(target),
        list_cmd,
        timeout=30,
    )
    if rc != 0:
        return [], (stderr or stdout or '产物目录扫描失败')[:1000]

    artifacts = []
    errors = []
    seen = set()
    local_artifact_dir.mkdir(parents=True, exist_ok=True)
    for line in (stdout or '').splitlines():
        original_relative_path = line.strip()
        safe_relative_path = _safe_artifact_relative_path(original_relative_path)
        if not safe_relative_path or safe_relative_path in seen:
            continue
        seen.add(safe_relative_path)
        pod_file_path = f"{pod_output_dir.rstrip('/')}/{original_relative_path.lstrip('./')}"
        local_path = local_artifact_dir / safe_relative_path
        local_path.parent.mkdir(parents=True, exist_ok=True)
        rc_cp, out_cp, err_cp = runner.cp_from_pod(
            target['namespace'],
            target['pod_name'],
            _target_container_name(target),
            pod_file_path,
            str(local_path),
        )
        if rc_cp == 0 and local_path.exists() and local_path.is_file():
            artifacts.append(_artifact_entry(run_id, safe_relative_path, local_path, pod_file_path))
        else:
            errors.append(f'{original_relative_path}: {err_cp or out_cp or "下载失败"}')
        if len(artifacts) >= _MAX_TASK_ARTIFACTS:
            break
    return artifacts, '; '.join(errors)[:1000]


def _resolve_tool_file_path(tool_row: Dict[str, Any]) -> Optional[Path]:
    """解析工具包本地文件路径，兼容历史内置 Arthas 记录。"""
    file_path = tool_row.get('file_path') or ''
    path = Path(file_path) if file_path else None
    if path and path.exists():
        return path
    is_builtin_arthas = (
        bool(tool_row.get('is_builtin'))
        or tool_row.get('source_type') == 'builtin'
    ) and (
        tool_row.get('tool_type') == 'arthas'
        or tool_row.get('file_name') == 'arthas-boot.jar'
        or tool_row.get('name') == 'builtin-arthas-offline'
    )
    builtin_path = Path(_BUILTIN_ARTHAS_PATH)
    if is_builtin_arthas and builtin_path.exists():
        return builtin_path
    return path


def _select_tool_artifact(tool_row: Dict[str, Any], artifact_system: str = '') -> Optional[Dict[str, Any]]:
    artifacts = _json_loads(tool_row.get('artifacts_json'), [])
    if not isinstance(artifacts, list) or not artifacts:
        return None
    requested = (artifact_system or '').strip().lower()
    preferred_systems = [requested] if requested else ['linux', 'linux-x64', 'universal']
    for system in preferred_systems:
        for artifact in artifacts:
            if (artifact.get('system') or '').lower() == system and artifact.get('file_path'):
                path = Path(artifact.get('file_path'))
                if path.exists():
                    return artifact
    if requested:
        return None
    for artifact in artifacts:
        file_path = artifact.get('file_path')
        if file_path and Path(file_path).exists():
            return artifact
    return None


def _resolve_distribution_file_path(tool_row: Dict[str, Any], artifact_system: str = '') -> Optional[Path]:
    artifact = _select_tool_artifact(tool_row, artifact_system)
    if artifact and artifact.get('file_path'):
        return Path(artifact['file_path'])
    if artifact_system and _json_loads(tool_row.get('artifacts_json'), []):
        return None
    return _resolve_tool_file_path(tool_row)


def _validate_tool_install_path(value: Any) -> str:
    path = (value or '').strip() or _DEFAULT_ARTHAS_INSTALL_PATH
    if not path.startswith('/'):
        raise ValueError('安装路径必须是 Pod 内绝对路径')
    if '..' in Path(path).parts or '\n' in path or '\r' in path or '\x00' in path:
        raise ValueError('安装路径包含非法字符')
    blocked = ('/etc', '/bin', '/sbin', '/usr/bin', '/usr/sbin', '/root', '/home', '/proc', '/sys', '/dev', '/var', '/boot', '/lib', '/lib64')
    if path in blocked or any(path.startswith(prefix + '/') for prefix in blocked):
        raise ValueError('安装路径不能位于系统敏感目录')
    return path


def _safe_pod_path(path: str) -> str:
    return shlex.quote(_validate_tool_install_path(path))


def _validate_java_source_filename(value: Any) -> str:
    name = secure_filename((value or '').strip())
    if not name or name != (value or '').strip() or '/' in name or '\\' in name:
        raise ValueError('Java 源码文件名不合法')
    if not name.endswith('.java'):
        raise ValueError('仅支持上传 .java 源码文件')
    return name


def _row_to_run(row: Dict[str, Any], include_logs: bool = False) -> Dict[str, Any]:
    item = dict(row)
    item['target'] = _json_loads(item.pop('target_json', None), {})
    item['params'] = _json_loads(item.pop('params_json', None), {})
    item['result'] = _json_loads(item.pop('result_json', None), None)
    item['connection_snapshot'] = _json_loads(item.pop('connection_snapshot_json', None), {})
    item['capability_snapshot'] = _json_loads(item.pop('capability_snapshot_json', None), {})
    item['execution_source'] = item['params'].get('execution_source') or item.get('execution_type') or 'inline_script'
    item['source_snapshot'] = item['params'].get('source_snapshot') or item['capability_snapshot'] or {}
    item['tool_params'] = item['params'].get('tool_params') if isinstance(item['params'].get('tool_params'), dict) else {}
    item['tool_package_id'] = item['params'].get('tool_package_id')
    item['capability_id'] = item['params'].get('capability_id')
    item['template_id'] = item['params'].get('template_id') or item.get('template_id')
    item['rendered_tool_command'] = item['params'].get('rendered_tool_command') or ''
    item['run_id'] = item.get('id')
    item['execution_id'] = item.get('id')
    if isinstance(item.get('result'), dict):
        result = item['result']
        delivery_state = result.get('delivery_state') or result.get('_evidence_delivery')
        if delivery_state:
            item['evidence_delivery'] = {
                'state': delivery_state,
                'cycle': int(result.get('delivery_cycle', 1)),
                'attempt_count': int(result.get('delivery_attempt_count', 0)),
            }
    summary = item['result'].get('summary', {}) if isinstance(item.get('result'), dict) else {}
    if include_logs and item['execution_source'] == 'mcp_tool':
        item.pop('stdout', None)
        item.pop('stderr', None)
        item['log_preview'] = None
    elif include_logs:
        item['stdout'] = summary.get('stdout', '')
        item['stderr'] = summary.get('stderr', '')
        log_path = item.get('log_path') or (
            item['result'].get('log_ref', {}).get('path')
            if isinstance(item.get('result'), dict) else ''
        )
        if log_path:
            try:
                item['log_preview'] = _run_log_store().read_preview(log_path)
            except (FileNotFoundError, OSError, ValueError):
                item['log_preview'] = None
    else:
        item.pop('stdout', None)
        item.pop('stderr', None)
    return item


def _get_run_for_current_user(run_id: str) -> Optional[Dict[str, Any]]:
    row = db.fetch_one('SELECT * FROM task_logs WHERE id = ?', (_safe_run_id(run_id),))
    if not row:
        return None
    if row.get('user_id') != current_user.id and not _is_admin_user():
        return None
    return row


def _artifacts_from_run_row(row: Dict[str, Any]) -> list[Dict[str, Any]]:
    result = _json_loads(row.get('result_json'), {})
    artifacts = result.get('artifact_refs') if isinstance(result, dict) else []
    if not artifacts and isinstance(result, dict):
        artifacts = result.get('artifacts')
    return artifacts if isinstance(artifacts, list) else []


def _persist_run_artifacts(row: Dict[str, Any], artifacts: list[Dict[str, Any]]) -> None:
    if not row or not artifacts:
        return
    run_id = str(row.get('id') or '')
    result = _json_loads(row.get('result_json'), {})
    if not isinstance(result, dict):
        result = {}
    existing = result.get('artifact_refs')
    if isinstance(existing, list) and existing == artifacts:
        return
    result['artifact_refs'] = artifacts
    db.update('task_logs', {'result_json': _json_dumps(result)}, 'id = ?', (run_id,))


def _run_artifacts_with_local_backfill(row: Dict[str, Any], run_id: str) -> list[Dict[str, Any]]:
    artifacts = _artifacts_from_run_row(row)
    if artifacts:
        return artifacts
    artifacts = _index_local_run_artifacts(run_id, _run_artifact_dir(run_id))
    if artifacts:
        _persist_run_artifacts(row, artifacts)
    return artifacts


def _artifact_local_path_for_download(run_id: str, artifact: Dict[str, Any]) -> Optional[Path]:
    root = _run_artifact_dir(run_id).resolve()
    local_path = artifact.get('local_path') or ''
    candidate = Path(local_path).resolve() if local_path else None
    if not candidate or not candidate.exists():
        relative_path = _safe_artifact_relative_path(
            artifact.get('relative_path') or artifact.get('name') or ''
        )
        candidate = (root / relative_path).resolve() if relative_path else None
    if not candidate:
        return None
    try:
        candidate.relative_to(root)
    except ValueError:
        return None
    return candidate if candidate.exists() and candidate.is_file() else None


def _case_evidence_payload(run: Dict[str, Any], data: Dict[str, Any]) -> Dict[str, Any]:
    target = run.get('target') or {}
    params = run.get('params') or {}
    snapshot = run.get('source_snapshot') or run.get('capability_snapshot') or {}
    evidence_run_ids = data.get('evidence_run_ids_json') or data.get('evidence_run_ids') or [run.get('id') or run.get('run_id')]
    if not isinstance(evidence_run_ids, list):
        evidence_run_ids = [evidence_run_ids]
    evidence_run_ids = [str(item).strip() for item in evidence_run_ids if str(item or '').strip()]

    evidence_case_ids = data.get('evidence_case_ids_json') or data.get('evidence_case_ids') or []
    if not isinstance(evidence_case_ids, list):
        evidence_case_ids = [evidence_case_ids]
    evidence_case_ids = [str(item).strip() for item in evidence_case_ids if str(item or '').strip()]

    service_name = (data.get('service_name') or target.get('service_name') or params.get('service_name') or '').strip()
    cluster_name = (data.get('cluster_name') or target.get('cluster_name') or params.get('cluster_name') or '').strip()
    namespace = (data.get('namespace') or target.get('namespace') or params.get('namespace') or 'default').strip()

    return {
        'source': 'task_center_run',
        'run_id': run.get('id') or run.get('run_id'),
        'execution_source': run.get('execution_source') or params.get('execution_source') or run.get('execution_type'),
        'source_snapshot': snapshot,
        'service_key': {
            'cluster_name': cluster_name,
            'namespace': namespace,
            'service_name': service_name,
        },
        'evidence_run_ids_json': evidence_run_ids,
        'evidence_case_ids_json': evidence_case_ids,
    }


def _safe_memory_segment(value: Any, fallback: str) -> str:
    text = str(value or '').strip() or fallback
    text = re.sub(r'[^A-Za-z0-9._-]+', '-', text).strip('.-_')
    return text or fallback


def _append_memory_candidate(case_id: int, title: str, conclusion: str, evidence: Dict[str, Any], tags: list[str]) -> str:
    service_key = evidence.get('service_key') or {}
    cluster = _safe_memory_segment(service_key.get('cluster_name'), 'cluster')
    namespace = _safe_memory_segment(service_key.get('namespace'), 'namespace')
    service = _safe_memory_segment(service_key.get('service_name'), 'service')
    memory_dir = Path('data/memory/services') / cluster / namespace / service
    memory_dir.mkdir(parents=True, exist_ok=True)
    memory_path = memory_dir / 'CANDIDATES.md'
    created_at = _now_text()
    entry = (
        f"\n\n## {created_at} · {title}\n\n"
        f"- status: pending_review\n"
        f"- source: task_center_run\n"
        f"- diagnosis_case_id: {case_id}\n"
        f"- evidence_run_ids_json: {_json_dumps(evidence.get('evidence_run_ids_json') or [])}\n"
        f"- evidence_case_ids_json: {_json_dumps(evidence.get('evidence_case_ids_json') or [])}\n"
        f"- tags: {_json_dumps(tags)}\n\n"
        f"### 候选结论\n\n{conclusion or '待补充'}\n"
    )
    if not memory_path.exists():
        memory_path.write_text('# 候选记忆\n\n> Agent / 任务中心生成的候选项，需人工审核后再合入 MEMORY.md。', encoding='utf-8')
    with memory_path.open('a', encoding='utf-8', newline='\n') as handle:
        handle.write(entry)
    return str(memory_path).replace('\\', '/')


def _row_to_schedule(row: Dict[str, Any]) -> Dict[str, Any]:
    item = dict(row)
    item['schedule_config'] = _json_loads(item.pop('schedule_config_json', None), {})
    return item


def _error(message: str, status: int = 400, **extra):
    payload = {'error': message}
    payload.update(extra)
    return jsonify(payload), status


def _draft_execution_policy_denial(data: Dict[str, Any], *, trusted_agent_mcp: bool = False):
    params = data.get('params') if isinstance(data.get('params'), dict) else {}
    tool_option = data.get('tool_option') if isinstance(data.get('tool_option'), dict) else {}
    source = (
        data.get('execution_source')
        or tool_option.get('source')
        or params.get('execution_source')
        or ('script_template' if data.get('template_id') or tool_option.get('template_id') else 'inline_script')
    )
    return task_execution_denial(
        data.get('execution_mode') or 'node',
        _normalize_execution_source(source),
        trusted_agent_mcp=trusted_agent_mcp,
    )


def _require_draft_execution_policy(data: Dict[str, Any]):
    denial = _draft_execution_policy_denial(data)
    if denial:
        raise EntrySafetyDenied(**denial)


def _task_execution_policy_denial(task: Dict[str, Any]):
    try:
        metadata = task_execution_metadata(task)
    except (TypeError, ValueError):
        metadata = {}
    return task_execution_denial(
        task.get('execution_mode') or 'node',
        metadata.get('execution_source'),
        trusted_agent_mcp=bool(_GOVERNED_AGENT_EXECUTION.get()),
    )


def _require_task_execution_policy(task: Dict[str, Any]) -> None:
    denial = _task_execution_policy_denial(task)
    if denial:
        raise _TaskSourceError(**denial)


def _preflight_response(preflight: Dict[str, Any]):
    payload = dict(preflight or {})
    http_status = int(payload.pop('http_status', 200) or 200)
    if http_status >= 400:
        reason_code = payload.get('reason_code')
        extra = {'reason_code': reason_code} if reason_code else {}
        return _error(
            payload.get('message') or '任务预检未通过',
            http_status,
            preflight=payload,
            **extra,
        )
    return jsonify({'ok': True, **payload})


def _normalize_timeout(value: Any) -> int:
    try:
        timeout = int(value or _DEFAULT_TIMEOUT_SECONDS)
    except Exception:
        timeout = _DEFAULT_TIMEOUT_SECONDS
    return max(1, min(timeout, _MAX_TIMEOUT_SECONDS))


def _normalize_schedule_interval(value: Any) -> int:
    try:
        seconds = int(value or _MIN_INTERVAL_SECONDS)
    except Exception:
        seconds = _MIN_INTERVAL_SECONDS
    return max(_MIN_INTERVAL_SECONDS, min(seconds, _MAX_INTERVAL_SECONDS))


def _parse_time_text(value: Optional[str]) -> datetime:
    if value:
        return datetime.strptime(value, '%Y-%m-%d %H:%M:%S')
    return datetime.now()


def _compute_next_run_at(interval_seconds: Any, from_time: Optional[str] = None) -> str:
    base = _parse_time_text(from_time)
    next_time = base + timedelta(seconds=_normalize_schedule_interval(interval_seconds))
    return next_time.strftime('%Y-%m-%d %H:%M:%S')


def _validate_runtime(runtime: str) -> Optional[str]:
    runtime = (runtime or '').strip().lower()
    return runtime if runtime in _ALLOWED_RUNTIMES else None


def _validate_execution_mode(mode: str) -> Optional[str]:
    mode = (mode or '').strip().lower()
    return mode if mode in _ALLOWED_EXECUTION_MODES else None


def _normalize_pod_target(target: Any) -> Dict[str, str]:
    if not isinstance(target, dict):
        raise ValueError('Pod 执行目标格式不正确')

    return {
        'scope_type': (target.get('scope_type') or '').strip(),
        'cluster_name': (target.get('cluster_name') or target.get('cluster') or '').strip(),
        'namespace': (target.get('namespace') or 'default').strip(),
        'workload_kind': (target.get('workload_kind') or '').strip(),
        'workload_name': (target.get('workload_name') or '').strip(),
        'pod_name': (target.get('pod_name') or target.get('pod') or '').strip(),
        'service_name': (target.get('service_name') or target.get('service') or '').strip(),
        'container_name': (
            target.get('container_name') or target.get('container') or ''
        ).strip(),
        'label_selector': (target.get('label_selector') or target.get('selector') or '').strip(),
    }


def _target_container_name(target: Dict[str, Any]) -> str:
    return str(target.get('container_name') or target.get('container') or '').strip()


def _validate_pod_target(target: Any) -> Dict[str, str]:
    normalized = _normalize_pod_target(target)
    if not normalized['cluster_name']:
        raise ValueError('Pod 执行目标缺少集群')
    if not normalized['pod_name']:
        raise ValueError('Pod 执行目标缺少 Pod 名称')
    return normalized


def _label_selector_from_dict(selector: Dict[str, Any]) -> str:
    if not isinstance(selector, dict):
        return ''
    parts = []
    for key in sorted(selector.keys()):
        value = selector.get(key)
        key = str(key or '').strip()
        value = str(value or '').strip()
        if key and value:
            parts.append(f'{key}={value}')
    return ','.join(parts)


def _pod_items_from_json(text: str) -> list[Dict[str, Any]]:
    try:
        items = json.loads(text or '{}').get('items', [])
    except Exception:
        return []
    return items if isinstance(items, list) else []


def _pod_is_ready(item: Dict[str, Any]) -> bool:
    conditions = ((item or {}).get('status') or {}).get('conditions') or []
    return any(
        condition.get('type') == 'Ready' and condition.get('status') == 'True'
        for condition in conditions
        if isinstance(condition, dict)
    )


def _select_service_pod_name(items: list[Dict[str, Any]]) -> str:
    candidates = []
    for item in items:
        metadata = item.get('metadata') or {}
        status = item.get('status') or {}
        name = (metadata.get('name') or '').strip()
        if not name:
            continue
        candidates.append({
            'name': name,
            'phase': status.get('phase') or '',
            'ready': _pod_is_ready(item),
            'created_at': metadata.get('creationTimestamp') or '',
        })
    if not candidates:
        return ''
    candidates.sort(
        key=lambda item: (
            item['ready'],
            item['phase'] == 'Running',
            item['created_at'],
            item['name'],
        ),
        reverse=True,
    )
    return candidates[0]['name']


def _service_selector(runner: Any, namespace: str, service_name: str) -> str:
    rc, out, _ = runner._run(['-n', namespace, 'get', 'svc', service_name, '-o', 'json'], timeout=10)
    if rc != 0:
        return ''
    try:
        selector = (json.loads(out or '{}').get('spec') or {}).get('selector') or {}
    except Exception:
        return ''
    return _label_selector_from_dict(selector)


def _pods_by_selector(runner: Any, namespace: str, selector: str) -> list[Dict[str, Any]]:
    if not selector:
        return []
    rc, out, _ = runner._run(['-n', namespace, 'get', 'pods', '-l', selector, '-o', 'json'], timeout=15)
    if rc != 0:
        return []
    return _pod_items_from_json(out)


def _resolve_service_pod_target(target: Dict[str, str], runner: Any) -> Dict[str, str]:
    target = dict(target)
    if target.get('pod_name') and not target.get('service_name'):
        return target
    service_name = (target.get('service_name') or '').strip()
    if not service_name:
        raise ValueError('Pod 执行目标缺少 Pod 名称或 service_name')
    target['pod_name'] = ''

    service_selector = _service_selector(runner, target['namespace'], service_name)
    if not service_selector:
        raise ValueError(f'服务 {service_name} 缺少权威 selector，不能解析 Pod')
    pod_name = _select_service_pod_name(
        _pods_by_selector(runner, target['namespace'], service_selector)
    )
    if pod_name:
        target.update({
            'pod_name': pod_name,
            'resolved_from_service': True,
            'resolved_service_name': service_name,
            'label_selector': service_selector,
        })
        return target
    raise ValueError(f'服务 {service_name} 当前没有可执行 Pod')


def _proactive_scope_cluster_config(scope: Any, user_id: int) -> Dict[str, str]:
    from backend.app_context import load_clusters
    from services.agent_harness.proactive_access import (
        authorize_proactive_scope,
        current_proactive_authority,
    )

    authority = current_proactive_authority()
    if authority is None or not authorize_proactive_scope(authority.session_id, scope, user_id):
        raise PermissionError('主动诊断只读解析未绑定到当前会话 Scope')
    cluster = next((item for item in load_clusters() if item.get('name') == scope.cluster_name), None)
    if not cluster:
        raise ValueError('集群不存在')
    return cluster


def _pod_has_container(item: Dict[str, Any], container_name: str) -> bool:
    if not container_name:
        return True
    containers = ((item or {}).get('spec') or {}).get('containers') or []
    return any(
        isinstance(container, dict) and container.get('name') == container_name
        for container in containers
    )


def _resolve_proactive_service_scope_target(scope: Any, user_id: int) -> Dict[str, str]:
    from backend import KubectlExecutor
    from services.agent_harness.proactive_access import (
        authorize_proactive_service_target,
        current_proactive_authority,
    )

    cluster = _proactive_scope_cluster_config(scope, user_id)
    runner = KubectlExecutor(kubeconfig=cluster.get('kubeconfig', ''), context=cluster.get('context', ''))
    resolved = _resolve_service_pod_target({
        'scope_type': 'service',
        'cluster_name': scope.cluster_name,
        'namespace': scope.namespace,
        'service_name': scope.service_name,
        'container_name': scope.container_name,
    }, runner)
    pods = _pods_by_selector(runner, resolved['namespace'], resolved['label_selector'])
    selected = next((pod for pod in pods if (pod.get('metadata') or {}).get('name') == resolved['pod_name']), None)
    if selected is None or not _pod_has_container(selected, scope.container_name):
        raise ValueError(f'服务 {scope.service_name} 当前没有包含目标容器的可执行 Pod')
    authority = current_proactive_authority()
    if authority is None:
        raise PermissionError('主动诊断解析缺少会话授权')
    if not authorize_proactive_service_target(
        authority.session_id,
        user_id,
        cluster_name=resolved['cluster_name'],
        namespace=resolved['namespace'],
        service_name=resolved['service_name'],
        container_name=resolved['container_name'],
        pod_name=resolved['pod_name'],
    ):
        raise PermissionError('主动诊断解析 Pod 未绑定到当前会话 Service Scope')
    return {'status': 'resolved', **resolved}


def _resolve_workload_pod_target(target: Dict[str, str], runner: Any) -> Dict[str, str]:
    target = dict(target)
    workload_kind = target.get('workload_kind', '')
    workload_name = target.get('workload_name', '')
    if not workload_kind or not workload_name:
        raise ValueError('Workload 执行目标缺少 workload_kind 或 workload_name')
    rc, output, _ = runner._run(
        ['-n', target['namespace'], 'get', workload_kind.lower(), workload_name, '-o', 'json'],
        timeout=10,
    )
    if rc != 0:
        raise ValueError(f'Workload {workload_name} 无法加载')
    try:
        selector = ((json.loads(output or '{}').get('spec') or {}).get('selector') or {}).get('matchLabels') or {}
    except Exception:
        raise ValueError(f'Workload {workload_name} selector 数据无效')
    label_selector = _label_selector_from_dict(selector)
    if not label_selector:
        raise ValueError(f'Workload {workload_name} 缺少权威 selector')
    pods = [
        pod for pod in _pods_by_selector(runner, target['namespace'], label_selector)
        if _pod_has_container(pod, target.get('container_name', ''))
    ]
    pod_name = _select_service_pod_name(pods)
    if not pod_name:
        raise ValueError(f'Workload {workload_name} 当前没有包含目标容器的可执行 Pod')
    if target.get('pod_name') and target['pod_name'] != pod_name:
        raise ValueError(f'Pod {target["pod_name"]} 不是 Workload {workload_name} 当前选定的可执行 Pod')
    target.update({
        'scope_type': 'workload',
        'pod_name': pod_name,
        'label_selector': label_selector,
        'resolved_from_workload': True,
        'resolved_workload_name': workload_name,
    })
    return target


def _resolve_proactive_workload_scope_target(scope: Any, user_id: int) -> Dict[str, str]:
    from backend import KubectlExecutor
    from services.agent_harness.proactive_access import (
        authorize_proactive_workload_target,
        current_proactive_authority,
    )

    cluster = _proactive_scope_cluster_config(scope, user_id)
    runner = KubectlExecutor(kubeconfig=cluster.get('kubeconfig', ''), context=cluster.get('context', ''))
    resolved = _resolve_workload_pod_target({
        'cluster_name': scope.cluster_name,
        'namespace': scope.namespace,
        'workload_kind': scope.workload_kind,
        'workload_name': scope.workload_name,
        'container_name': scope.container_name,
    }, runner)
    authority = current_proactive_authority()
    if authority is None:
        raise PermissionError('主动诊断解析缺少会话授权')
    if not authorize_proactive_workload_target(
        authority.session_id,
        user_id,
        cluster_name=resolved['cluster_name'],
        namespace=resolved['namespace'],
        workload_kind=resolved['workload_kind'],
        workload_name=resolved['workload_name'],
        container_name=resolved['container_name'],
        pod_name=resolved['pod_name'],
    ):
        raise PermissionError('主动诊断解析 Pod 未绑定到当前会话 Workload Scope')
    return {'status': 'resolved', **resolved}


def _resolve_pod_target_for_user(
    target_payload: Any,
    user_id: int,
    task: Optional[Dict[str, Any]] = None,
) -> Dict[str, str]:
    target = _normalize_pod_target(target_payload)
    if not target['cluster_name']:
        raise ValueError('Pod 执行目标缺少集群')

    actor = _execution_user(user_id, task=task)
    if getattr(actor, 'is_proactive', False):
        _authorize_proactive_target(target, user_id, task)
        cluster = _get_cluster_config(target['cluster_name'], actor, target=target, task=task)
    else:
        cluster = _get_cluster_config(target['cluster_name'], actor, target=target, task=task)
        auth_err, _ = AuthorizationService.require_namespace_access(
            actor, target['cluster_name'], target['namespace'])
        if auth_err:
            raise PermissionError(auth_err.get('error') or '无权访问目标 namespace')

    from backend import KubectlExecutor

    if getattr(actor, 'is_proactive', False) and target.get('workload_name'):
        runner = KubectlExecutor(kubeconfig=cluster.get('kubeconfig', ''), context=cluster.get('context', ''))
        resolved = _resolve_workload_pod_target(target, runner)
        from services.agent_harness.proactive_access import (
            authorize_proactive_workload_target,
            current_proactive_authority,
        )

        authority = current_proactive_authority()
        if not (
            authority is not None
            and resolved.get('resolved_from_workload') is True
            and resolved.get('resolved_workload_name') == target.get('workload_name')
            and authorize_proactive_workload_target(
                authority.session_id,
                user_id,
                cluster_name=resolved.get('cluster_name', ''),
                namespace=resolved.get('namespace', ''),
                workload_kind=resolved.get('workload_kind', ''),
                workload_name=resolved.get('workload_name', ''),
                container_name=resolved.get('container_name', ''),
                pod_name=resolved.get('pod_name', ''),
            )
        ):
            raise PermissionError('主动诊断运行 Pod 未绑定到当前会话 Workload Scope')
        return resolved

    if target.get('pod_name') and not target.get('service_name') and target.get('scope_type') != 'service':
        return target

    runner = KubectlExecutor(kubeconfig=cluster.get('kubeconfig', ''), context=cluster.get('context', ''))
    resolved = _resolve_service_pod_target(target, runner)
    if getattr(actor, 'is_proactive', False):
        from services.agent_harness.proactive_access import (
            authorize_proactive_service_target,
            current_proactive_authority,
        )

        authority = current_proactive_authority()
        if not (
            authority is not None
            and resolved.get('resolved_from_service') is True
            and resolved.get('resolved_service_name') == target.get('service_name')
            and authorize_proactive_service_target(
                authority.session_id,
                user_id,
                cluster_name=resolved.get('cluster_name', ''),
                namespace=resolved.get('namespace', ''),
                service_name=resolved.get('service_name', ''),
                container_name=resolved.get('container_name', ''),
                pod_name=resolved.get('pod_name', ''),
            )
        ):
            raise PermissionError('主动诊断运行 Pod 未绑定到当前会话 Service Scope')
    return resolved


def _prepare_task_for_execution(task: Dict[str, Any], user_id: int) -> Dict[str, Any]:
    if (task.get('execution_mode') or 'node') != 'pod':
        return task
    target = _resolve_pod_target_for_user(
        _json_loads(task.get('target_json'), {}), user_id, task=task)
    prepared = dict(task)
    prepared['target_json'] = _json_dumps(target)
    return prepared


def _compare_source_revision_digest(
    expected_digest: Any,
    current_digest: Any,
    *,
    required: bool,
    source_label: str,
) -> None:
    expected = str(expected_digest or '').strip().lower()
    current = str(current_digest or '').strip().lower()
    if not expected:
        if required:
            raise _TaskSourceError('source_revision_missing', 'source revision digest is missing')
        return
    if len(expected) != 64 or any(character not in '0123456789abcdef' for character in expected):
        raise _TaskSourceError('source_revision_invalid', 'source revision digest is invalid')
    if len(current) != 64 or any(character not in '0123456789abcdef' for character in current):
        raise _TaskSourceError('source_revision_missing', 'authoritative source revision digest is unavailable')
    if not secrets.compare_digest(expected, current):
        raise _TaskSourceError(
            'source_revision_mismatch',
            f'source revision mismatch; refresh the {source_label} and confirm again',
        )


def _resolve_authoritative_task_source(
    metadata: Dict[str, Any],
    *,
    user_id: int,
    require_digest: bool = True,
    require_execution_adapter: bool = True,
    task: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    metadata = dict(metadata or {})
    source = _normalize_execution_source(metadata.get('execution_source'))
    if source == 'inline_script':
        return {
            'execution_source': source,
            'source_revision_digest': '',
            'definition': {},
        }
    if source == 'mcp_tool':
        resolved = _resolve_mcp_task_source(metadata, user_id, resolve_connection=False)
        _compare_source_revision_digest(
            metadata.get('source_revision_digest'),
            resolved['source_revision_digest'],
            required=require_digest,
            source_label='MCP registration',
        )
        return resolved
    if source not in {'script_template', 'tool_package', 'diagnosis_capability'}:
        raise _TaskSourceError('source_invalid', 'unsupported registered task source')

    id_key = {
        'script_template': 'template_id',
        'tool_package': 'tool_package_id',
        'diagnosis_capability': 'capability_id',
    }[source]
    source_id = _safe_int(metadata.get(id_key))
    if not source_id:
        raise _TaskSourceError('source_invalid', f'{id_key} is required for {source} source')
    expected_digest = str(metadata.get('source_revision_digest') or '').strip().lower()
    if require_digest and not expected_digest:
        raise _TaskSourceError('source_revision_missing', 'source revision digest is missing')

    actor = _source_actor(user_id, task=task)

    table = {
        'script_template': 'script_templates',
        'tool_package': 'tool_packages',
        'diagnosis_capability': 'diagnosis_capabilities',
    }[source]
    definition = db.fetch_one(f'SELECT * FROM {table} WHERE id = ?', (source_id,))
    if not definition:
        raise _TaskSourceError('source_unavailable', 'registered task source is missing')
    definition = dict(definition)

    if source == 'script_template':
        owner_user_id = _safe_int(definition.get('created_by'))
        if not actor.is_admin and owner_user_id != actor.id:
            raise _TaskSourceError('source_forbidden', 'script template belongs to another user')
        template_status = str(definition.get('status') or '').strip().lower()
        if template_status in {'draft', 'disabled', 'inactive', 'deleted'}:
            raise _TaskSourceError('source_unavailable', 'script template is not published')
        capability_id = _safe_int(definition.get('capability_id'))
        if not capability_id:
            raise _TaskSourceError('source_unavailable', 'script template is not linked to a published capability')
        capability = db.fetch_one('SELECT * FROM diagnosis_capabilities WHERE id = ?', (capability_id,))
        if not capability:
            raise _TaskSourceError('source_unavailable', 'linked diagnosis capability is missing')
        capability = dict(capability)
        capability_authority = _capability_authority(capability, actor)

        tool_package_id = _safe_int(definition.get('tool_package_id'))
        package_authority = {}
        if tool_package_id:
            package = db.fetch_one('SELECT * FROM tool_packages WHERE id = ?', (tool_package_id,))
            package_status = str((package or {}).get('status') or 'active').strip().lower()
            if not package or package_status not in {'active', 'available', 'published'}:
                raise _TaskSourceError('source_unavailable', 'linked tool package is missing or inactive')
            package_authority = {'id': tool_package_id, 'status': package_status}
        definition['__authority__'] = {
            'owner_user_id': owner_user_id,
            'publication': 'published',
            'capability': {'id': capability_id, **capability_authority},
            'tool_package': package_authority,
        }
    elif source == 'tool_package':
        package_status = str(definition.get('status') or 'active').strip().lower()
        if package_status not in {'active', 'available', 'published'}:
            raise _TaskSourceError('source_unavailable', 'tool package is inactive')
        definition['__authority__'] = {'status': package_status}
    else:
        definition['__authority__'] = _capability_authority(definition, actor)

    current_digest = _source_revision_digest(source, definition)
    _compare_source_revision_digest(
        expected_digest,
        current_digest,
        required=require_digest,
        source_label='capability',
    )

    return {
        'execution_source': source,
        id_key: source_id,
        'source_revision_digest': current_digest,
        'definition': definition,
    }


def _bind_task_source_revision(task: Dict[str, Any], user_id: Optional[int] = None) -> Dict[str, Any]:
    metadata = task_execution_metadata(task)
    source = metadata.get('execution_source')
    if source == 'inline_script':
        return dict(task)
    if user_id is None:
        user_id = _safe_int(task.get('created_by'))
        if not user_id:
            try:
                user_id = int(current_user.id)
            except Exception:
                raise _TaskSourceError('source_forbidden', 'task source validation requires a user')
    resolved = _resolve_authoritative_task_source(
        metadata,
        user_id=user_id,
        require_digest=source != 'mcp_tool',
        require_execution_adapter=True,
        task=task,
    )
    definition = resolved['definition']
    current_digest = resolved['source_revision_digest']

    bound = dict(task)
    params = _json_loads(bound.get('params_json'), {})
    if not isinstance(params, dict):
        params = {}
    params['source_revision_digest'] = current_digest
    if source == 'script_template':
        template = _row_to_template(definition)
        params['template_id'] = template.get('id')
        params['source_snapshot'] = _template_source_snapshot(template)
        bound['template_id'] = template.get('id')
        bound['runtime'] = _validate_runtime(template.get('runtime'))
        bound['script_body'] = (template.get('script_body') or '').strip()
        bound['timeout_seconds'] = _normalize_timeout(
            bound.get('timeout_seconds') or template.get('default_timeout')
        )
    elif source == 'tool_package':
        package = _row_to_tool_package(definition)
        params['tool_package_id'] = package.get('id')
        params['source_snapshot'] = _tool_package_source_snapshot(package)
        bound['runtime'] = 'shell'
        bound['script_body'] = _build_tool_package_script(
            package,
            metadata.get('tool_params') or {},
        )
    elif source == 'diagnosis_capability':
        params['capability_id'] = resolved['capability_id']
        params['source_snapshot'] = _capability_source_snapshot(definition)
        params['tool_params'] = metadata.get('tool_params') or {}
        bound['runtime'] = 'shell'
        bound['script_body'] = ''
    elif source == 'mcp_tool':
        params['source_id'] = resolved['source_id']
        params['registration_id'] = resolved['registration_id']
        params['tool_name'] = resolved['tool_name']
        params['source_snapshot'] = _mcp_source_snapshot(definition)
        params['tool_params'] = resolved['tool_params']
        bound['runtime'] = 'shell'
        bound['script_body'] = ''
    if source not in {'mcp_tool', 'diagnosis_capability'} and not (bound.get('script_body') or '').strip():
        raise ValueError('source revision resolved to empty executable content')
    bound['params_json'] = _json_dumps(params)
    return bound


def _get_template(template_id: Optional[int]) -> Optional[Dict[str, Any]]:
    if not template_id:
        return None
    return db.fetch_one('SELECT * FROM script_templates WHERE id = ?', (template_id,))


def _resolve_task_script(task: Dict[str, Any]) -> tuple[str, str, int]:
    """返回 runtime, script_body, timeout_seconds。"""
    template = _get_template(task.get('template_id'))
    runtime = _validate_runtime(task.get('runtime') or (template or {}).get('runtime'))
    if not runtime:
        raise ValueError('脚本运行时不支持，仅支持 python / shell')

    script_body = (task.get('script_body') or '').strip()
    if not script_body and template:
        script_body = (template.get('script_body') or '').strip()
    if not script_body:
        raise ValueError('任务没有可执行脚本内容')

    timeout = _normalize_timeout(task.get('timeout_seconds') or (template or {}).get('default_timeout'))
    return runtime, script_body, timeout


def _write_script_file(run_dir: Path, runtime: str, script_body: str) -> Path:
    suffix = '.py' if runtime == 'python' else '.sh'
    script_path = run_dir / f'script{suffix}'
    script_path.write_text(script_body, encoding='utf-8', newline='\n')
    if os.name != 'nt':
        script_path.chmod(0o700)
    return script_path


def _is_wsl_bash(bash_path: str) -> bool:
    normalized = str(bash_path or '').replace('\\', '/').lower()
    name = PureWindowsPath(normalized).name.lower()
    return name in {'bash.exe', 'wsl.exe'} and (
        '/windows/system32/' in normalized
        or '/windows/sysnative/' in normalized
        or normalized.endswith('/system32/bash.exe')
        or normalized.endswith('/system32/wsl.exe')
    )


def _windows_path_to_wsl(path: os.PathLike[str] | str) -> str:
    win_path = PureWindowsPath(str(path))
    if not win_path.drive:
        win_path = PureWindowsPath(str(Path(path).resolve()))
    drive = win_path.drive.rstrip(':').lower()
    if not drive:
        return str(path).replace('\\', '/')
    rest = '/'.join(part for part in win_path.parts[1:] if part not in ('\\', '/'))
    return f'/mnt/{drive}/{rest}' if rest else f'/mnt/{drive}'


def _windows_path_for_bash(bash_path: str, path: os.PathLike[str] | str) -> str:
    if _is_wsl_bash(bash_path):
        return _windows_path_to_wsl(path)
    return str(PureWindowsPath(str(path))).replace('\\', '/')


def _build_command(runtime: str, script_path: Path) -> list[str]:
    if runtime == 'python':
        return [sys.executable, str(script_path)]

    if os.name == 'nt':
        bash = shutil.which('bash')
        if bash:
            return [bash, _windows_path_for_bash(bash, script_path)]
        raise RuntimeError('当前 Windows 环境未找到 bash，shell 脚本请在 Linux 节点执行，或改用 python 运行时')

    shell = shutil.which('sh') or '/bin/sh'
    return [shell, str(script_path)]


def _run_node_task(run_id: str, task: Dict[str, Any], user_id: int) -> Dict[str, Any]:
    execution_user = _execution_user(user_id)
    if not getattr(execution_user, 'is_admin', False):
        raise ValueError('Node 本机执行仅限管理员')
    runtime, script_body, timeout = _resolve_task_script(task)
    run_dir = (_OUTPUT_ROOT / run_id).resolve()
    run_dir.mkdir(parents=True, exist_ok=True)
    artifact_dir = _run_artifact_dir(run_id)
    artifact_dir.mkdir(parents=True, exist_ok=True)
    script_path = _write_script_file(run_dir, runtime, script_body)
    command = _build_command(runtime, script_path)
    env = os.environ.copy()
    env['TASK_RUN_ID'] = run_id
    env['TASK_OUTPUT_DIR'] = str(artifact_dir)
    if runtime == 'shell' and os.name == 'nt' and command:
        env['TASK_OUTPUT_DIR'] = _windows_path_for_bash(command[0], artifact_dir)

    started = time.time()
    try:
        completed = subprocess.run(
            command,
            cwd=str(run_dir),
            env=env,
            capture_output=True,
            text=True,
            timeout=timeout,
            shell=False,
            encoding='utf-8',
            errors='replace',
        )
        duration_ms = int((time.time() - started) * 1000)
        status = 'success' if completed.returncode == 0 else 'failed'
        artifacts = _index_local_run_artifacts(run_id, artifact_dir)
        return {
            'status': status,
            'stdout': completed.stdout[-200000:],
            'stderr': completed.stderr[-200000:],
            'exit_code': completed.returncode,
            'duration_ms': duration_ms,
            'error_message': '' if completed.returncode == 0 else f'进程退出码 {completed.returncode}',
            'work_dir': str(run_dir),
            'output_dir': str(artifact_dir),
            'local_output_dir': str(artifact_dir),
            'artifacts': artifacts,
        }
    except subprocess.TimeoutExpired as exc:
        duration_ms = int((time.time() - started) * 1000)
        artifacts = _index_local_run_artifacts(run_id, artifact_dir)
        return {
            'status': 'timeout',
            'stdout': (exc.stdout or '')[-200000:] if isinstance(exc.stdout, str) else '',
            'stderr': (exc.stderr or '')[-200000:] if isinstance(exc.stderr, str) else '',
            'exit_code': -1,
            'duration_ms': duration_ms,
            'error_message': f'执行超时，超过 {timeout} 秒',
            'work_dir': str(run_dir),
            'output_dir': str(artifact_dir),
            'local_output_dir': str(artifact_dir),
            'artifacts': artifacts,
        }


def _get_cluster_config(
    cluster_name: str,
    user: Optional[Any] = None,
    *,
    target: Optional[Dict[str, Any]] = None,
    task: Optional[Dict[str, Any]] = None,
) -> Dict[str, str]:
    """复用 server.py 的集群配置和用户权限校验逻辑，避免在任务中心重复维护集群权限。"""
    from backend.app_context import load_clusters

    clusters = load_clusters()
    cluster = next((c for c in clusters if c.get('name') == cluster_name), None)
    if not cluster:
        raise ValueError('集群不存在')

    actor = user or current_user
    if getattr(actor, 'is_proactive', False):
        if target is None:
            raise PermissionError('主动诊断集群访问缺少精确执行目标')
        _authorize_proactive_target(dict(target), actor.id, task or {})
    elif not getattr(actor, 'is_admin', False):
        user_clusters = db.fetch_all(
            'SELECT cluster_id FROM user_clusters WHERE user_id = ?',
            (getattr(actor, 'id', None),)
        )
        allowed = {r['cluster_id'] for r in user_clusters}
        if cluster.get('id') not in allowed:
            raise ValueError('无权访问此集群')
    return cluster


def _build_pod_shell_command(runtime: str, script_body: str, run_id: str = '') -> str:
    encoded = base64.b64encode(script_body.encode('utf-8')).decode('ascii')
    if runtime == 'python':
        script_path = f'/tmp/task-center-{uuid.uuid4().hex}.py'
        interpreter = 'python3'
    else:
        script_path = f'/tmp/task-center-{uuid.uuid4().hex}.sh'
        interpreter = 'sh'

    quoted_path = shlex.quote(script_path)
    quoted_interpreter = shlex.quote(interpreter)
    quoted_run_id = shlex.quote(run_id or '')
    return (
        f"cat <<'TASK_CENTER_B64' | base64 -d > {quoted_path}\n"
        f"{encoded}\n"
        f"TASK_CENTER_B64\n"
        f"chmod 700 {quoted_path} 2>/dev/null || true\n"
        f"TASK_RUN_ID={quoted_run_id}\n"
        f"export TASK_RUN_ID\n"
        f"if [ -n \"$TASK_RUN_ID\" ] && [ -z \"${{TASK_OUTPUT_DIR:-}}\" ]; then\n"
        f"  TASK_OUTPUT_DIR=\"/tmp/task-center-runs/$TASK_RUN_ID\"\n"
        f"  export TASK_OUTPUT_DIR\n"
        f"fi\n"
        f"[ -z \"${{TASK_OUTPUT_DIR:-}}\" ] || mkdir -p \"$TASK_OUTPUT_DIR\"\n"
        f"{quoted_interpreter} {quoted_path}\n"
        f"rc=$?\n"
        f"rm -f {quoted_path}\n"
        f"exit $rc"
    )


def _run_pod_task(run_id: str, task: Dict[str, Any], user_id: int) -> Dict[str, Any]:
    runtime, script_body, timeout = _resolve_task_script(task)
    target = _resolve_pod_target_for_user(_json_loads(task.get('target_json'), {}), user_id, task=task)
    execution_user = _execution_user(user_id, task=task)
    cluster = _get_cluster_config(target['cluster_name'], execution_user, target=target, task=task)
    if not getattr(execution_user, 'is_proactive', False):
        auth_err, auth_code = AuthorizationService.require_namespace_access(
            execution_user, target['cluster_name'], target['namespace'])
        if auth_err:
            raise ValueError(auth_err['error'])

    from backend import KubectlExecutor

    runner = KubectlExecutor(kubeconfig=cluster.get('kubeconfig', ''), context=cluster.get('context', ''))
    shell_cmd = _build_pod_shell_command(runtime, script_body, run_id)
    started = time.time()
    rc, stdout, stderr = runner.exec_pod(
        target['namespace'],
        target['pod_name'],
        _target_container_name(target),
        shell_cmd,
        timeout=timeout,
    )
    duration_ms = int((time.time() - started) * 1000)
    timeout_hit = rc == -1 and '超时' in (stderr or '')
    status = 'timeout' if timeout_hit else ('success' if rc == 0 else 'failed')
    pod_output_dir = f'/tmp/task-center-runs/{_safe_run_id(run_id)}'
    local_artifact_dir = _run_artifact_dir(run_id)
    artifacts, artifact_error = _collect_pod_run_artifacts(
        run_id,
        runner,
        target,
        pod_output_dir,
        local_artifact_dir,
    )
    target_text = f"{target['cluster_name']}/{target['namespace']}/{target['pod_name']}"
    if _target_container_name(target):
        target_text += f"/{_target_container_name(target)}"
    result = {
        'status': status,
        'stdout': (stdout or '')[-200000:],
        'stderr': (stderr or '')[-200000:],
        'exit_code': rc,
        'duration_ms': duration_ms,
        'error_message': '' if rc == 0 else (stderr or stdout or f'Pod 命令退出码 {rc}')[:1000],
        'work_dir': f'pod://{target_text}',
        'output_dir': pod_output_dir,
        'pod_output_dir': pod_output_dir,
        'local_output_dir': str(local_artifact_dir),
        'artifacts': artifacts,
    }
    if artifact_error:
        result['artifact_collection_error'] = artifact_error
    return result


def _execute_task(run_id: str, task: Dict[str, Any], user_id: int) -> Dict[str, Any]:
    mode = task.get('execution_mode') or 'node'
    if mode == 'node':
        return _run_node_task(run_id, task, user_id)
    if mode == 'pod':
        return _run_pod_task(run_id, task, user_id)
    raise ValueError('执行位置仅支持 node / pod')


def _execute_mcp_task(run_id: str, task: Dict[str, Any], user_id: int) -> Dict[str, Any]:
    metadata = task_execution_metadata(task)
    started_at = time.time()
    resolved = _resolve_mcp_task_source(metadata, user_id, resolve_connection=True)
    _compare_source_revision_digest(
        metadata.get('source_revision_digest'),
        resolved.get('source_revision_digest'),
        required=True,
        source_label='MCP registration',
    )
    tool_name = resolved['tool_name']
    if tool_name not in _TASK_CENTER_MCP_TOOLS:
        raise _TaskSourceError(
            'execution_adapter_missing',
            f'Task Center MCP execution is not enabled for tool: {tool_name}',
        )
    if tool_name in ('profiler_cpu', 'thread_dump'):
        return _execute_profiler_task(run_id, task, user_id, resolved)
    from services.mcp_server import execute_tool_with_connection

    output = execute_tool_with_connection(
        resolved['connection'],
        tool_name,
        resolved['tool_params'],
    )
    return {
        'status': 'success',
        'stdout': output,
        'stderr': '',
        'exit_code': 0,
        'duration_ms': int((time.time() - started_at) * 1000),
        'error_message': '',
        'message': f'MCP tool {tool_name} completed',
        'command': f'mcp:{tool_name}',
        'work_dir': '',
        'runtime_target': resolved.get('runtime_target') or {},
        'artifacts': [],
    }


def _validate_profiler_cpu_params(metadata: Dict[str, Any]) -> Dict[str, Any]:
    if metadata.get('tool_name') == 'thread_dump':
        if metadata.get('tool_params') not in (None, {}):
            raise _TaskSourceError('profiler_parameters_invalid', 'thread_dump does not accept overrides')
        return {'duration': 0, 'event': 'thread', 'format': 'html'}
    params = metadata.get('tool_params') if isinstance(metadata.get('tool_params'), dict) else {}
    duration = params.get('duration', 30)
    event = params.get('event', 'cpu')
    if type(duration) is not int or duration != 30 or event != 'cpu':
        raise _TaskSourceError(
            'profiler_parameters_invalid',
            'profiler_cpu requires persisted duration=30 and event=cpu',
        )
    return {'duration': 30, 'event': 'cpu', 'format': 'collapsed'}


def _ensure_governed_profiler_action(task: Dict[str, Any], user_id: int) -> None:
    params = _json_loads(task.get('params_json'), {})
    context = params.get('agent_context') if isinstance(params, dict) else {}
    context = context if isinstance(context, dict) else {}
    if not _GOVERNED_AGENT_EXECUTION.get() or not all(
        str(context.get(key) or '').strip()
        for key in ('session_id', 'plan_id', 'action_id', 'plan_step_id')
    ):
        raise _TaskSourceError(
            'execution_adapter_missing',
            'CPU profiler execution requires a governed persisted Agent action',
        )

    from services.agent_harness.contracts import DiagnosisPlan, DiagnosisScope
    from services.agent_harness.session_store import get_agent_session_store

    try:
        # Task Center is also an injection boundary.  Re-read the authoritative
        # session/plan here rather than treating caller-supplied anchor strings as
        # proof that ActionExecutor authorized this draft.
        _execution_user(user_id, task=task)
        store = get_agent_session_store(database=db)
        session = store.get_session(str(context['session_id']), user_id=user_id)
        if not session or session.get('scope_corrupt'):
            raise ValueError('session is unavailable')
        if str(session.get('status') or 'active').lower() == 'closed':
            raise ValueError('session is closed')
        events = store.list_current_plan_events(session['id'], user_id=user_id)
        plan_event = next((item for item in reversed(events) if item.get('type') == 'plan'), None)
        if not plan_event or plan_event.get('status') == 'corrupt':
            raise ValueError('active plan is unavailable')
        payload = plan_event.get('payload') if isinstance(plan_event.get('payload'), dict) else {}
        plan = DiagnosisPlan.from_dict(payload.get('plan') or payload)
        if plan.status != 'active' or plan.session_id != session['id']:
            raise ValueError('active plan is unavailable')
        step = next((item for item in plan.steps if item.action_id == context['action_id']), None)
        if step is None:
            raise ValueError('action is absent from the active plan')
        metadata = task_execution_metadata(task)
        expected = {
            'plan_id': plan.plan_id,
            'action_id': step.action_id,
            'plan_step_id': step.plan_step_id,
            'hypothesis_id': step.hypothesis_id,
            'role_key': step.role_key,
        }
        if any(str(context.get(key) or '') != value for key, value in expected.items()):
            raise ValueError('action anchors do not match the active plan')
        if (
            step.execution_source != 'mcp_tool'
            or step.source_id != metadata.get('source_id')
            or metadata.get('tool_name') not in ('profiler_cpu', 'thread_dump')
            or (metadata.get('tool_name') == 'thread_dump' and (
                step.role_key != 'thread-concurrency-role' or not step.requires_confirmation
                or step.risk_level not in ('medium', 'high') or not step.source_id.endswith(':thread_dump')))
            or dict(step.params) != (metadata.get('tool_params') or {})
        ):
            raise ValueError('profiler source or parameters do not match the active plan')
        session_scope = DiagnosisScope.from_dict(session['scope'])
        target_scope = DiagnosisScope.from_dict(_json_loads(task.get('target_json'), {}))
        if (
            plan.scope_key != session_scope.stable_key()
            or target_scope.stable_key() != session_scope.stable_key()
        ):
            raise ValueError('profiler target does not match the session scope')
    except (KeyError, TypeError, ValueError, json.JSONDecodeError) as exc:
        raise _TaskSourceError(
            'governed_action_invalid',
            f'CPU profiler action is not bound to the persisted Agent plan: {exc}',
        ) from exc


def _bind_profiler_run_target(run_id, user_id, task, resolved):
    """Persist the resolved instance before a fast worker can publish its Evidence."""
    scope = _json_loads(task.get('target_json'), {})
    connection = resolved['connection']
    target = connection.target
    lookup = target.get if isinstance(target, dict) else lambda key: getattr(target, key, None)
    actual = {key: lookup(key) for key in ('cluster_name', 'namespace', 'pod_name')}
    if not all(actual.values()):
        raise _TaskSourceError('mcp_disconnected', 'profiler target is incomplete')
    container = lookup('container') or lookup('container_name')
    if container:
        actual['container_name'] = container
    identity = getattr(connection, 'profiler_identity', None)
    verified = identity() if callable(identity) else None
    if verified and verified.get('pod_uid'):
        actual['pod_uid'] = verified['pod_uid']
    resolved_target = resolved.get('runtime_target') or {}
    for key in ('cluster_name', 'namespace', 'pod_name', 'container_name', 'pod_uid'):
        for expected in (scope.get(key), resolved_target.get(key)):
            if expected and actual.get(key) != expected:
                raise _TaskSourceError('mcp_disconnected', 'profiler target changed before execution')
    scope['runtime_target'] = actual
    changed = db.update('task_logs', {'target_json': _json_dumps(scope)},
                        "id = ? AND user_id = ? AND status = 'running' AND execution_type = 'profiler'",
                        (run_id, user_id))
    if changed != 1:
        raise _TaskSourceError('governed_action_invalid', 'profiler run is no longer active')


def _execute_profiler_task(
    run_id: str,
    task: Dict[str, Any],
    user_id: int,
    resolved: Dict[str, Any],
) -> Dict[str, Any]:
    _ensure_governed_profiler_action(task, user_id)
    metadata = task_execution_metadata(task)
    profiler_params = _validate_profiler_cpu_params(metadata)
    connection = resolved.get('connection')
    if connection is None:
        raise _TaskSourceError('mcp_disconnected', 'resolved profiler connection is unavailable')
    connection_id = str(getattr(connection, 'connection_id', '') or '').strip()
    if not connection_id:
        raise _TaskSourceError(
            'mcp_disconnected',
            'resolved profiler connection has no authoritative connection id',
        )

    from services.profiler_service import get_profiler_service

    _bind_profiler_run_target(run_id, user_id, task, resolved)
    service = get_profiler_service()
    service.output_root = Path(_PROFILER_OUTPUT_ROOT)
    service.task_run_root = Path(_RUN_LOG_ROOT)
    profiler_task_id = service.create_task(
        connection_id=connection_id,
        task_type='thread_dump' if metadata['tool_name'] == 'thread_dump' else 'cpu',
        event=profiler_params['event'],
        duration=profiler_params['duration'],
        fmt=profiler_params['format'],
        user_id=user_id,
        run_id=run_id,
        connection=connection,
        mode='threaddump' if metadata['tool_name'] == 'thread_dump' else 'profiler',
    )
    started = service.start_task(
        profiler_task_id,
        conn_obj=connection,
        completion_callback=lambda bound_run_id, bound_task_id, profiler_task, result: _complete_profiler_run(
            bound_run_id,
            bound_task_id,
            task,
            profiler_task,
            result,
            user_id,
        ),
    )
    if not started.get('success'):
        raise RuntimeError(started.get('message') or 'Unable to start CPU profiler')
    return {
        'status': 'running',
        'message': 'Thread dump started' if metadata['tool_name'] == 'thread_dump' else 'CPU profiler sampling started',
        'profiler_task_id': profiler_task_id,
        'log_ref': {'path': f'{run_id}/execution.log'},
    }


def _run_log_store() -> RunLogStore:
    return RunLogStore(_RUN_LOG_ROOT)


def _result_log_stream(result: Dict[str, Any], *keys: str) -> str:
    for key in keys:
        value = result.get(key)
        if value is None or value == '':
            continue
        return value if isinstance(value, str) else _json_dumps(value)
    return ''


def _task_result_payload(
    run_id: str,
    result: Dict[str, Any],
    *,
    append_log: bool = False,
    include_output_preview: bool = True,
) -> Dict[str, Any]:
    status = result.get('status') or ''
    stdout = _result_log_stream(result, 'stdout', 'output', 'body')
    if not stdout and result:
        stdout = _json_dumps(result)
    stderr = _result_log_stream(result, 'stderr')
    if not stderr and status in {'failed', 'timeout', 'error'}:
        stderr = str(result.get('error_message') or result.get('error') or '')
    exit_code = result.get('exit_code')
    if exit_code is None and status:
        exit_code = 0 if status in {'success', 'completed'} else 1
    return build_result_payload(
        _run_log_store(),
        run_id,
        status=status,
        command=result.get('command') or result.get('rendered_command') or '',
        stdout=stdout,
        stderr=stderr,
        exit_code=exit_code,
        artifacts=result.get('artifacts') or result.get('artifact_refs') or [],
        message=result.get('message') or result.get('error_message') or result.get('error') or '',
        append_log=append_log,
        include_output_preview=include_output_preview,
    )


def _create_run_record(task: Dict[str, Any], user_id: int, execution_mode: str = 'manual') -> str:
    run_id = uuid.uuid4().hex
    metadata = task_execution_metadata(task)
    params = _json_loads(task.get('params_json'), {})
    agent_context = params.get('agent_context') if isinstance(params.get('agent_context'), dict) else {}
    execution_type = metadata.get('execution_type')
    capability_id = metadata.get('capability_id')
    is_profiler_run = (
        metadata.get('execution_source') == 'mcp_tool'
        and metadata.get('tool_name') in ('profiler_cpu', 'thread_dump')
    )
    if is_profiler_run:
        execution_type = 'profiler'
        capability_id = metadata['tool_name']
    db.insert('task_logs', {
        'id': run_id,
        'task_id': task.get('id'),
        'capability_id': capability_id,
        'user_id': user_id,
        'session_id': agent_context.get('session_id') or None,
        'plan_step_id': agent_context.get('plan_step_id') or None,
        'action_id': agent_context.get('action_id') or None,
        'status': 'running',
        'execution_mode': execution_mode,
        'execution_type': execution_type,
        'target_json': task.get('target_json') or '{}',
        'params_json': task.get('params_json') or '{}',
        'capability_snapshot_json': _json_dumps(metadata.get('source_snapshot') or {}),
        'started_at': _now_text(),
    })
    return run_id


def _mark_run_running_record(run_id: str, result: Dict[str, Any]) -> Dict[str, Any]:
    profiler_task_id = str(result.get('profiler_task_id') or '')
    payload = {
        'status': 'running',
        'message': result.get('message') or 'CPU profiler sampling started',
        'artifact_refs': [],
        'log_ref': {'path': f'{run_id}/execution.log'},
    }
    db.update('task_logs', {
        'status': 'running',
        'result_json': _json_dumps(payload),
        'log_path': payload['log_ref']['path'],
    }, 'id = ? AND status = ?', (run_id, 'running'))
    row = db.fetch_one('SELECT * FROM task_logs WHERE id = ?', (run_id,))
    row['profiler_task_id'] = profiler_task_id
    return row


_PROFILER_FACT_HEADLINE_FIELDS = frozenset({
    'headline_total_samples',
    'headline_stack_count',
    'headline_top_self_method',
    'headline_top_self_percent',
    'headline_top_self_samples',
    'headline_unresolved_percent',
    'headline_thread_count',
    'headline_blocked_count',
    'headline_deadlock_count',
    'headline_top_blocked_lock',
})
_PROFILER_ARTIFACT_FORMATS = {"collapsed", "html", "jfr", "txt", "bin"}
_PROFILER_FACTS_TYPES = {
    "cpu_profile_facts": {"json"},
    "thread_dump_facts": {"json"},
    "gc_log_facts": {"json"},
    "heap_facts": {"json"},
}


def _validated_profiler_artifact_refs(run_id: str, artifacts: Any) -> list[Dict[str, Any]]:
    refs = []
    expected_prefix = f'data/profiler/{run_id}/'
    for artifact in artifacts or []:
        if not isinstance(artifact, dict):
            raise ValueError('profiler artifact must be an object')
        path = str(artifact.get('path') or '').replace('\\', '/')
        posix_path = PurePosixPath(path)
        artifact_type = str(artifact.get('artifact_type') or '')
        artifact_format = str(artifact.get('format') or '').lower()
        allowed_formats = (
            _PROFILER_ARTIFACT_FORMATS
            if artifact_type == 'profiler_artifact'
            else _PROFILER_FACTS_TYPES.get(artifact_type)
        )
        if (
            allowed_formats is None
            or artifact_format not in allowed_formats
            or not path.startswith(expected_prefix)
            or posix_path.is_absolute()
            or any(part in {'.', '..'} for part in posix_path.parts)
            or len(posix_path.parts) != 4
        ):
            raise ValueError('invalid profiler artifact reference')
        ref = {
            'artifact_type': artifact_type,
            'path': path,
            'format': artifact_format,
        }
        source = Path(_PROFILER_OUTPUT_ROOT).resolve() / run_id / posix_path.name
        if source.resolve() != source or not source.is_file() or not source.stat().st_size:
            raise ValueError('profiler artifact unavailable')
        ref['size'] = source.stat().st_size
        ref['sha256'] = _sha256_file(source)
        if artifact.get('sha256') and artifact['sha256'] != ref['sha256']:
            raise ValueError('profiler artifact SHA256 mismatch')
        if artifact_type in _PROFILER_FACTS_TYPES:
            for key in _PROFILER_FACT_HEADLINE_FIELDS:
                value = artifact.get(key)
                if isinstance(value, (str, int, float, bool)):
                    ref[key] = value
        refs.append(ref)
    return refs


def _finish_profiler_run_record(run_id: str, result: Dict[str, Any]) -> Dict[str, Any]:
    safe_run_id = RunLogStore.validate_run_id(run_id)
    if safe_run_id != run_id:
        raise ValueError('invalid profiler run_id')
    log_store = _run_log_store()
    expected_log_path = f'{safe_run_id}/execution.log'
    log_store.resolve_log_path(expected_log_path)
    current = db.fetch_one('SELECT * FROM task_logs WHERE id = ?', (run_id,))
    if not current:
        raise ValueError('Task Center run is unavailable')
    if current.get('status') in {'success', 'failed', 'cancelled'}:
        return current
    status = 'success' if result.get('status') == 'success' else 'failed'
    try:
        artifacts = _validated_profiler_artifact_refs(run_id, result.get('artifacts') or [])
        if status == 'success' and not any(a['artifact_type'] == 'profiler_artifact' for a in artifacts):
            raise ValueError('profiler artifact required')
    except (ValueError, OSError, RuntimeError):
        log.warning('Profiler artifact validation failed for run %s', run_id)
        status, artifacts = 'failed', []
    log_ref = result.get('log_ref')
    if log_ref is not None:
        if not isinstance(log_ref, dict) or log_ref.get('path') != expected_log_path:
            raise ValueError('invalid profiler log reference')
        log_path = expected_log_path
    else:
        log_path = log_store.write_execution_log(
            run_id,
            command='mcp:' + str(current.get('capability_id') or 'profiler_cpu'),
            stdout=result.get('stdout') or '',
            stderr=result.get('stderr') or '',
        )
    exit_code = 0 if status == 'success' else 1
    label = 'Thread dump' if current.get('capability_id') == 'thread_dump' else 'CPU profiler'
    message = f'{label} completed' if status == 'success' else f'{label} execution failed'
    payload = {
        'status': status,
        'message': message,
        'exit_code': exit_code,
        'artifact_refs': artifacts,
        'log_ref': {'path': log_path},
    }
    db.update('task_logs', {
        'status': status,
        'exit_code': exit_code,
        'duration_ms': int(result.get('duration_ms') or 0),
        'result_json': _json_dumps(payload),
        'finished_at': _now_text(),
        'error_message': '' if status == 'success' else 'CPU profiler execution failed',
        'log_path': log_path,
    }, "id = ? AND status = 'running'", (run_id,))
    return db.fetch_one('SELECT * FROM task_logs WHERE id = ?', (run_id,))


def _profiler_completion_action(run_record: Dict[str, Any]) -> Dict[str, Any]:
    params = _json_loads(run_record.get('params_json'), {})
    context = params.get('agent_context') if isinstance(params.get('agent_context'), dict) else {}
    target = _json_loads(run_record.get('target_json'), {})
    return {
        'session_id': context.get('session_id') or run_record.get('session_id') or '',
        'plan_id': context.get('plan_id') or '',
        'action_id': context.get('action_id') or run_record.get('action_id') or '',
        'plan_step_id': context.get('plan_step_id') or run_record.get('plan_step_id') or '',
        'hypothesis_id': context.get('hypothesis_id') or '',
        'role_key': context.get('role_key') or '',
        'execution_source': 'mcp_tool',
        'source_name': context.get('source_name') or run_record.get('capability_id') or 'profiler_cpu',
        'target': target,
        'scope': target,
    }


def _append_profiler_completion_event(run_record: Dict[str, Any], user_id: int) -> None:
    action = _profiler_completion_action(run_record)
    session_id = str(action.get('session_id') or '')
    if not session_id:
        return
    from services.agent_harness.session_store import get_agent_session_store
    from services.agent_harness.task_center_bridge import AgentTaskCenterBridge

    event = AgentTaskCenterBridge().completion_event_from_run(action, user_id, run_record)
    get_agent_session_store(database=db).append_completion_event_once(
        session_id,
        event,
        user_id,
    )


def _audit_profiler_completion_once(run_record: Dict[str, Any], user_id: int) -> bool:
    run_id = str(run_record.get('id') or '')
    if not run_id:
        raise ValueError('Profiler completion audit requires run_id')
    status = str(run_record.get('status') or 'unknown')
    with db.connection() as connection:
        connection.execute('BEGIN IMMEDIATE')
        existing = connection.execute(
            """SELECT id FROM audit_logs
               WHERE user_id = ? AND action = 'task_executed'
                 AND resource_type = 'task_run' AND resource_id = ?
               LIMIT 1""",
            (user_id, run_id),
        ).fetchone()
        if existing:
            return False
        connection.execute(
            """INSERT INTO audit_logs
               (user_id, action, resource_type, resource_id, details, ip_address, user_agent)
               VALUES (?, 'task_executed', 'task_run', ?, ?, NULL, '')""",
            (user_id, run_id, f'CPU profiler run {run_id} completed with status {status}'),
        )
    return True


def _complete_profiler_run(
    run_id: str,
    profiler_task_id: str,
    task: Dict[str, Any],
    profiler_task: Dict[str, Any],
    result: Dict[str, Any],
    user_id: int,
) -> None:
    current = db.fetch_one('SELECT * FROM task_logs WHERE id = ?', (run_id,))
    if not current:
        log.error('Profiler completion has no Task Center run: run_id=%s', run_id)
        return
    was_running = current.get('status') == 'running'
    if current.get('user_id') != user_id:
        raise ValueError('profiler callback owner mismatch')
    if was_running and result.get('status') == 'success':
        stored = db.fetch_one('SELECT * FROM profiler_tasks WHERE id = ? AND run_id = ?',
                              (profiler_task_id, run_id))
        target = _json_loads(current.get('target_json'), {})
        paths = [ref.get('path') for ref in result.get('artifacts') or []
                 if isinstance(ref, dict) and ref.get('artifact_type') == 'profiler_artifact']
        if (not stored or stored.get('status') != 'completed' or stored.get('user_id') != user_id
                or not isinstance(target, dict) or not stored.get('output_path')
                or paths != [stored['output_path']]
                or any(snapshot.get(k) and snapshot[k] != stored.get(k)
                       for snapshot in (target, target.get('runtime_target') or {})
                       for k in ('cluster_name', 'namespace', 'pod_name'))):
            log.warning('Profiler completion binding rejected for run %s', run_id)
            result = dict(result, status='failed', artifacts=[])
    run_record = _finish_profiler_run_record(run_id, result) if was_running else current
    run_record['profiler_task_id'] = profiler_task_id
    _audit_profiler_completion_once(run_record, user_id)
    _append_profiler_completion_event(run_record, user_id)


def _recover_cpu_facts_artifact(run_id: str, output_path: str, *, allow_rebuild=True) -> Dict[str, Any]:
    from services.evidence_parsers.cpu_profile import CpuProfileParseError, cpu_profile_headline, parse_collapsed_file

    run_dir = (Path(_PROFILER_OUTPUT_ROOT) / run_id).resolve(strict=False)
    source_name = PurePosixPath(output_path).name
    source = (run_dir / source_name).resolve(strict=False)
    facts_name = f'{Path(source_name).stem}.facts.json'
    facts_path = (run_dir / facts_name).resolve(strict=False)
    try:
        source.relative_to(run_dir)
        facts_path.relative_to(run_dir)
    except ValueError as exc:
        raise ValueError('profile facts destination escape rejected') from exc

    try:
        if facts_path.is_file():
            payload = json.loads(facts_path.read_text(encoding='utf-8'))
            if not isinstance(payload, dict):
                raise ValueError('cpu profile facts sidecar must be a JSON object')
        else:
            if not allow_rebuild:
                raise ValueError('missing recorded CPU facts')
            facts = parse_collapsed_file(source, event='cpu')
            payload = {
                'schema': 'cpu-profile-facts-v1',
                'status': 'success',
                'facts': facts.to_dict(),
            }
            facts_path.write_text(
                json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(',', ':')),
                encoding='utf-8',
            )
    except (CpuProfileParseError, OSError, TypeError, ValueError) as error:
        if not allow_rebuild:
            raise ValueError('unreadable recorded CPU facts') from error
        payload = {
            'schema': 'cpu-profile-facts-v1',
            'status': 'corrupt',
            'error': str(error)[:200],
        }
        facts_path.write_text(
            json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(',', ':')),
            encoding='utf-8',
        )

    artifact = {
        'artifact_type': 'cpu_profile_facts',
        'path': f'data/profiler/{run_id}/{facts_name}',
        'format': 'json',
    }
    facts = payload.get('facts')
    if payload.get('status') == 'success' and isinstance(facts, dict):
        artifact.update(cpu_profile_headline(facts))
    return artifact


def _profiler_recovery_result(profiler_task: Dict[str, Any]) -> Dict[str, Any]:
    from services.profiler_artifacts import receipt_files

    run_id = RunLogStore.validate_run_id(profiler_task.get('run_id'))
    status = 'success' if profiler_task.get('status') == 'completed' else 'failed'
    artifacts = []
    output_path = str(profiler_task.get('output_path') or '').strip()
    files = None
    if status == 'success':
        artifact_format = str(profiler_task.get('format') or Path(output_path).suffix.lstrip('.')).lower()
        root = Path(_PROFILER_OUTPUT_ROOT).resolve()
        name = PurePosixPath(output_path).name
        source = root / run_id / name
        try:
            valid = (artifact_format in _PROFILER_ARTIFACT_FORMATS
                     and output_path == f'data/profiler/{run_id}/{name}'
                     and source.suffix.lower() == '.' + artifact_format
                     and source.resolve() == source and source.is_file() and source.stat().st_size > 0)
            if valid:
                files = receipt_files(db, root, profiler_task)
        except (OSError, RuntimeError, ValueError, KeyError):
            valid = False
        if not valid:
            status = 'failed'
            log.warning('Missing or invalid profiler artifact for run %s', run_id)
    if status == 'success':
        artifacts.append({
            'artifact_type': 'profiler_artifact',
            'path': output_path,
            'format': artifact_format,
        })
        if artifact_format == 'collapsed':
            try:
                artifacts.append(_recover_cpu_facts_artifact(run_id, output_path, allow_rebuild=not files))
            except ValueError:
                status, artifacts = 'failed', []
        elif profiler_task.get('mode') == 'threaddump':
            from services.profiler_service import thread_facts_ref, verified_thread_facts

            sidecar = root / run_id / 'threads.json'
            try:
                if sidecar.resolve() != sidecar or not sidecar.is_file():
                    raise ValueError('Missing thread dump data')
                facts = verified_thread_facts(sidecar)
                artifacts.append(thread_facts_ref(run_id, facts))
            except (OSError, ValueError, KeyError, TypeError, RuntimeError):
                status, artifacts = 'failed', []
    if status == 'success' and files:
        paths = [ref['path'].removeprefix('data/profiler/') for ref in artifacts]
        if set(paths) != set(files):
            status, artifacts = 'failed', []
        else:
            for ref, path in zip(artifacts, paths):
                ref.update(size=files[path]['size'], sha256=files[path]['sha256'])
    is_dump = profiler_task.get('mode') == 'threaddump'
    label = 'Thread dump' if is_dump else 'CPU profiler'
    result = {
        'status': status,
        'stdout': '',
        'stderr': '',
        'exit_code': 0 if status == 'success' else 1,
        'duration_ms': int(profiler_task.get('duration') or 0) * 1000,
        'error_message': '' if status == 'success' else f'{label} execution failed',
        'message': f'{label} completed' if status == 'success' else f'{label} execution failed',
        'command': 'mcp:thread_dump' if is_dump else 'mcp:profiler_cpu',
        'artifacts': artifacts,
    }
    log_path = f'{run_id}/execution.log'
    if _run_log_store().resolve_log_path(log_path).is_file():
        result['log_ref'] = {'path': log_path}
    return result


def reconcile_profiler_runs(*, task_id=None) -> Dict[str, int]:
    if task_id is None:
        from services.profiler_recovery import recover_unsubmitted

        recover_unsubmitted(db)
    rows = db.fetch_all(
        """SELECT p.*, t.status AS task_log_status, t.user_id AS run_user_id,
                  t.task_id AS run_task_id, t.target_json AS run_target_json
           FROM profiler_tasks p
           JOIN task_logs t ON t.id = p.run_id
           WHERE p.run_id IS NOT NULL
             AND (? IS NULL OR p.id = ?)
             AND p.status IN ('completed', 'failed', 'stopped')
             AND t.execution_mode = 'agent'
             AND (
               t.status = 'running'
               OR NOT EXISTS (
                 SELECT 1 FROM agent_events e
                 WHERE e.session_id = t.session_id
                   AND e.run_id = p.run_id
                   AND e.action_id = t.action_id
                   AND e.event_type IN ('evidence', 'failed')
               )
               OR NOT EXISTS (
                 SELECT 1 FROM audit_logs a
                 WHERE a.user_id = t.user_id
                   AND a.action = 'task_executed'
                   AND a.resource_type = 'task_run'
                   AND a.resource_id = p.run_id
               )
             )
           ORDER BY p.updated_at, p.id""", (task_id, task_id)
    )
    reconciled = 0
    failed = 0
    for profiler_task in rows:
        try:
            run_id = str(profiler_task.get('run_id') or '')
            task = {
                'id': profiler_task.get('run_task_id') or 0,
                'name': 'CPU profiler',
                'target_json': profiler_task.get('run_target_json') or '{}',
            }
            _complete_profiler_run(
                run_id,
                str(profiler_task.get('id') or ''),
                task,
                profiler_task,
                _profiler_recovery_result(profiler_task),
                int(profiler_task.get('run_user_id') or 0),
            )
            reconciled += 1
        except Exception:
            failed += 1
            log.error(
                'Unable to reconcile profiler completion: task_id=%s run_id=%s',
                profiler_task.get('id'),
                profiler_task.get('run_id'),
                exc_info=True,
            )
    return {'scanned': len(rows), 'reconciled': reconciled, 'failed': failed}


def _ensure_tool_package_distribution_ready(task: Dict[str, Any], user_id: int) -> None:
    preflight = _preflight_task_definition(task, user_id)
    if not preflight.get('can_run'):
        raise ValueError(preflight.get('message') or '任务预检未通过，不能执行')
    # A Pod may have been replaced since the last successful distribution.
    target = preflight['target']
    distribution = preflight['distribution']
    expected = distribution.get('expected_sha256') or distribution.get('local_sha256')
    if not expected:
        raise ValueError('工具包缺少 SHA256，不能执行')
    live = tool_distribution_gateway.inspect(
        preflight['tool_package_id'], distribution['distribution'].get('artifact_id'),
        target['cluster_name'], target['namespace'], target['pod_name'], _target_container_name(target),
        preflight['install_path'], expected, verify_live=True)
    if live.get('status') != 'distributed' or live.get('pod_sha256') != expected:
        raise ValueError('目标 Pod 工具实时 SHA256 校验未通过，请检查文件并重新分发')


def _ensure_mcp_tool_ready(task: Dict[str, Any], user_id: int) -> None:
    preflight = _preflight_task_definition(task, user_id)
    if preflight.get('can_run'):
        return
    raise _TaskSourceError(
        preflight.get('reason_code') or 'mcp_disconnected',
        preflight.get('message') or 'MCP tool preflight did not pass',
    )


def _diagnosis_capability_task_context(
    task: Dict[str, Any],
    user_id: int,
    *,
    require_runtime: bool,
) -> Dict[str, Any]:
    metadata = task_execution_metadata(task)
    capability_id = _safe_int(metadata.get('capability_id'))
    if not capability_id:
        raise _TaskSourceError('source_invalid', 'diagnosis capability task is missing capability_id')
    capability = db.fetch_one('SELECT * FROM diagnosis_capabilities WHERE id = ?', (capability_id,))
    if not capability:
        raise _TaskSourceError('source_unavailable', 'diagnosis capability is unavailable')
    capability = dict(capability)
    actor = _source_actor(user_id, task=task)
    _capability_authority(capability, actor)

    target = _resolve_pod_target_for_user(
        _json_loads(task.get('target_json'), {}),
        user_id,
        task=task,
    )
    params = metadata.get('tool_params') or {}
    error = ParameterValidator.validate(capability.get('parameters_schema', '{}'), params)
    if error:
        raise _TaskSourceError('parameters_invalid', error)

    connections = db.fetch_all(
        '''SELECT * FROM connections
           WHERE cluster_name = ? AND namespace = ? AND pod_name = ?
           ORDER BY last_active_at DESC, updated_at DESC, created_at DESC''',
        (target['cluster_name'], target['namespace'], target['pod_name']),
    )
    connection = _select_diagnosis_connection(
        connections,
        target,
        user_id=user_id,
        is_admin=actor.is_admin,
    )
    _ensure_connection_ready_for_capability(connection, capability)

    active_connection = None
    if require_runtime:
        active_connection = _get_active_arthas_connection(
            str(connection.get('id') or ''),
            connection,
            user_id=user_id,
            is_admin=actor.is_admin,
        )
    return {
        'capability': capability,
        'extension': load_extension(capability['category'], capability_id),
        'params': params,
        'target': target,
        'connection': connection,
        'active_connection': active_connection,
    }


def _select_diagnosis_connection(
    connections: list[Dict[str, Any]],
    target: Dict[str, Any],
    *,
    user_id: int,
    is_admin: bool,
) -> Dict[str, Any]:
    eligible = [
        dict(row)
        for row in connections
        if str(row.get('status') or '').strip().lower() in {'ready', 'active', 'connected', 'pod_ready'}
        and (is_admin or row.get('owner_user_id') == user_id)
    ]
    container_name = _target_container_name(target)
    if container_name:
        eligible = [
            row for row in eligible
            if str(row.get('container_name') or '').strip() == container_name
        ]
    else:
        containers = {
            str(row.get('container_name') or '').strip()
            for row in eligible
            if str(row.get('container_name') or '').strip()
        }
        if len(containers) > 1:
            raise _TaskSourceError(
                'connection_ambiguous',
                '当前 Pod 存在多个容器连接，请明确 container_name',
            )
    if not eligible:
        raise _TaskSourceError(
            'connection_unavailable',
            '当前服务 Pod 没有可用连接，请先在连接池建立或恢复连接',
        )
    eligible.sort(
        key=lambda row: (
            str(row.get('last_active_at') or ''),
            str(row.get('updated_at') or ''),
            str(row.get('created_at') or ''),
            str(row.get('id') or ''),
        ),
        reverse=True,
    )
    return eligible[0]


def _preflight_diagnosis_capability_task(task: Dict[str, Any], user_id: int) -> Dict[str, Any]:
    try:
        context = _diagnosis_capability_task_context(task, user_id, require_runtime=True)
    except PermissionError as exc:
        return {
            'can_run': False,
            'status': 'unauthorized',
            'reason_code': 'unauthorized_scope',
            'message': str(exc),
        }
    except (_TaskSourceError, ValueError) as exc:
        reason_code = getattr(exc, 'reason_code', 'connection_unavailable')
        return {
            'can_run': False,
            'status': 'need_action' if reason_code in {'connection_unavailable', 'target_unresolved'} else 'invalid',
            'reason_code': reason_code,
            'message': str(exc),
        }
    return {
        'can_run': True,
        'status': 'ready',
        'message': '诊断能力与当前服务连接已就绪',
        'connection_id': context['connection'].get('id'),
        'target': context['target'],
    }


def _ensure_diagnosis_capability_ready(task: Dict[str, Any], user_id: int) -> None:
    preflight = _preflight_diagnosis_capability_task(task, user_id)
    if preflight.get('can_run'):
        return
    raise _TaskSourceError(
        preflight.get('reason_code') or 'connection_unavailable',
        preflight.get('message') or 'diagnosis capability preflight did not pass',
    )


def _preflight_task_definition(task: Dict[str, Any], user_id: int) -> Dict[str, Any]:
    policy_denial = _task_execution_policy_denial(task)
    if policy_denial:
        return {
            'can_run': False,
            'status': 'invalid',
            **policy_denial,
            'http_status': 410,
            'execution_source': (
                _json_loads(task.get('params_json'), {}).get('execution_source')
                if isinstance(_json_loads(task.get('params_json'), {}), dict)
                else task.get('execution_source')
            ),
            'execution_mode': task.get('execution_mode') or 'node',
            'requires_distribution': False,
        }
    raw_metadata = task_execution_metadata(task)
    raw_execution_source = raw_metadata.get('execution_source')
    raw_execution_mode = task.get('execution_mode') or 'node'
    raw_requires_distribution = (
        raw_execution_source == 'tool_package' and raw_execution_mode == 'pod'
    )
    try:
        task = _bind_task_source_revision(task, user_id)
    except _TaskSourceError as exc:
        return {
            'can_run': False,
            'status': 'invalid',
            'reason_code': exc.reason_code,
            'message': str(exc),
            'execution_source': task_execution_metadata(task).get('execution_source'),
            'execution_mode': task.get('execution_mode') or 'node',
            'requires_distribution': raw_requires_distribution,
        }
    metadata = task_execution_metadata(task)
    execution_source = metadata.get('execution_source')
    execution_mode = task.get('execution_mode') or 'node'
    base = {
        'can_run': True,
        'status': 'ready',
        'message': '任务预检通过',
        'execution_source': execution_source,
        'execution_mode': execution_mode,
        'requires_distribution': False,
    }
    if execution_source == 'mcp_tool':
        try:
            resolved = _resolve_mcp_task_source(metadata, user_id, resolve_connection=True)
        except _TaskSourceError as exc:
            return {
                **base,
                'can_run': False,
                'status': 'need_action' if exc.reason_code in {'mcp_disconnected', 'target_unresolved'} else 'invalid',
                'reason_code': exc.reason_code,
                'message': str(exc),
            }
        if resolved['tool_name'] not in _TASK_CENTER_MCP_TOOLS:
            return {
                **base,
                'can_run': False,
                'status': 'need_action',
                'reason_code': 'execution_adapter_missing',
                'message': f"Task Center MCP execution is not enabled for tool: {resolved['tool_name']}",
            }
        if resolved['tool_name'] in ('profiler_cpu', 'thread_dump'):
            try:
                _ensure_governed_profiler_action(task, user_id)
            except _TaskSourceError as exc:
                return {
                    **base,
                    'can_run': False,
                    'status': 'need_action',
                    'reason_code': exc.reason_code,
                    'message': str(exc),
                }
            connection = resolved.get('connection')
            if not str(getattr(connection, 'connection_id', '') or '').strip():
                return {
                    **base,
                    'can_run': False,
                    'status': 'need_action',
                    'reason_code': 'execution_adapter_missing',
                    'message': 'Profiler execution requires an authoritative current connection',
                }
            try:
                _validate_profiler_cpu_params(metadata)
            except _TaskSourceError as exc:
                return {
                    **base,
                    'can_run': False,
                    'status': 'invalid',
                    'reason_code': exc.reason_code,
                    'message': str(exc),
                }
        return {
            **base,
            'source_id': resolved['source_id'],
            'registration_id': resolved['registration_id'],
            'tool_name': resolved['tool_name'],
            'target': resolved.get('runtime_target') or {},
        }
    if execution_source == 'diagnosis_capability':
        return {**base, **_preflight_diagnosis_capability_task(task, user_id)}
    if execution_source != 'tool_package' or execution_mode != 'pod':
        base['message'] = '非 Pod 工具包任务，无需分发预检'
        return base

    base['requires_distribution'] = True
    tool_package_id = _safe_int(metadata.get('tool_package_id'))
    if not tool_package_id:
        return {
            **base,
            'can_run': False,
            'status': 'invalid',
            'message': '工具包任务缺少 tool_package_id',
        }

    package = db.fetch_one('SELECT * FROM tool_packages WHERE id = ?', (tool_package_id,))
    if not package:
        return {
            **base,
            'can_run': False,
            'status': 'missing_package',
            'tool_package_id': tool_package_id,
            'message': '工具包不存在或已删除',
        }

    try:
        target = _resolve_pod_target_for_user(
            _json_loads(task.get('target_json'), {}),
            user_id,
            task=task,
        )
    except PermissionError as exc:
        return {
            **base,
            'can_run': False,
            'status': 'unauthorized',
            'tool_package_id': tool_package_id,
            'message': str(exc),
            'http_status': 403,
        }
    except ValueError as exc:
        return {
            **base,
            'can_run': False,
            'status': 'invalid',
            'tool_package_id': tool_package_id,
            'message': str(exc),
        }

    snapshot = metadata.get('source_snapshot') or {}
    install_path = _validate_tool_install_path(
        snapshot.get('install_path') or package.get('install_path') or _DEFAULT_ARTHAS_INSTALL_PATH
    )
    distribution = _tool_package_distribution_status(
        package,
        target,
        install_path,
        snapshot.get('sha256') or package.get('sha256') or '',
    )
    can_run = bool(distribution.get('distributed') and distribution.get('status') == 'ready')
    return {
        **base,
        'can_run': can_run,
        'status': distribution.get('status') or ('ready' if can_run else 'missing'),
        'message': distribution.get('message') or ('任务预检通过' if can_run else '工具包未就绪'),
        'tool_package_id': tool_package_id,
        'tool_name': package.get('name') or '',
        'install_path': install_path,
        'target': target,
        'distribution': distribution,
    }


_TERMINAL_TASK_STATUSES = {'success', 'succeeded', 'completed', 'failed', 'error', 'cancelled', 'timeout'}


def _prepare_evidence_delivery(payload: Dict[str, Any]) -> Dict[str, Any]:
    if _GOVERNED_AGENT_EXECUTION.get():
        payload['_evidence_delivery'] = 'governed'
        payload['delivery_state'] = 'governed'
        return payload
    if not evidence_automation_enabled():
        return payload
    payload['_evidence_delivery'] = 'pending'
    payload['delivery_state'] = 'pending'
    payload.setdefault('delivery_cycle', 1)
    payload.setdefault('delivery_attempt_count', 0)
    payload.setdefault('delivery_next_retry_at', 0)
    return payload


def _commit_terminal_task_log(
    run_id: str,
    updates: Dict[str, Any],
    payload: Dict[str, Any],
) -> tuple[Optional[Dict[str, Any]], bool]:
    updates = dict(updates)
    updates['result_json'] = _json_dumps(_prepare_evidence_delivery(payload))
    with db.connection() as connection:
        connection.execute('BEGIN IMMEDIATE')
        row = connection.execute('SELECT * FROM task_logs WHERE id = ?', (run_id,)).fetchone()
        if not row:
            return None, False
        record = dict(row)
        if str(record.get('status') or '').lower() in _TERMINAL_TASK_STATUSES:
            return record, False
        assignments = ', '.join(f'{key} = ?' for key in updates)
        connection.execute(
            f'UPDATE task_logs SET {assignments} WHERE id = ?',
            (*updates.values(), run_id),
        )
        record.update(updates)
        return record, True


def _deliver_task_run_evidence(run_id: str) -> None:
    if _GOVERNED_AGENT_EXECUTION.get():
        return
    try:
        from services.agent_harness.evidence_delivery import EvidenceDeliveryService

        EvidenceDeliveryService(database=db).deliver_once(run_id)
    except Exception:
        log.exception('Task Center evidence delivery pending for run %s', run_id)


def _finish_run_record(run_id: str, result: Dict[str, Any]) -> Dict[str, Any]:
    current = db.fetch_one(
        'SELECT status, execution_type, params_json, target_json FROM task_logs WHERE id = ?',
        (run_id,),
    )
    if current and current.get('status') == 'cancelled':
        return db.fetch_one('SELECT * FROM task_logs WHERE id = ?', (run_id,))
    metadata = task_execution_metadata(current or {})
    payload = _task_result_payload(
        run_id,
        result,
        include_output_preview=metadata.get('execution_source') not in {'mcp_tool', 'diagnosis_capability', 'platform_tool'},
    )
    record, transitioned = _commit_terminal_task_log(run_id, {
        'status': result['status'],
        'exit_code': result['exit_code'],
        'duration_ms': result['duration_ms'],
        'finished_at': _now_text(),
        'error_message': result['error_message'],
        'log_path': payload['log_ref']['path'],
    }, payload)
    if transitioned:
        _deliver_task_run_evidence(run_id)
        return db.fetch_one('SELECT * FROM task_logs WHERE id = ?', (run_id,))
    return record or db.fetch_one('SELECT * FROM task_logs WHERE id = ?', (run_id,))


def _execute_task_definition(task: Dict[str, Any], user_id: int, execution_mode: str = 'manual') -> Dict[str, Any]:
    _require_task_execution_policy(task)
    task = _bind_task_source_revision(task, user_id)
    if task_execution_metadata(task).get('execution_source') != 'mcp_tool':
        task = _prepare_task_for_execution(task, user_id)
    gateway = TaskExecutionGateway(
        create_run_record=_create_run_record,
        execute_task=_execute_task,
        execute_diagnosis_capability=_execute_diagnosis_capability_task,
        execute_mcp_tool=_execute_mcp_task,
        finish_run_record=_finish_run_record,
        audit_callback=_audit_task_run,
        ensure_tool_package_ready=_ensure_tool_package_distribution_ready,
        ensure_diagnosis_capability_ready=_ensure_diagnosis_capability_ready,
        ensure_mcp_tool_ready=_ensure_mcp_tool_ready,
        mark_run_running=_mark_run_running_record,
    )
    return gateway.execute_definition(task, user_id, execution_mode)


def _audit_task_run(run_record: Dict[str, Any], task: Dict[str, Any], user_id: int, execution_mode: str) -> None:
    task_name = task.get('name', '')
    target = _json_loads(task.get('target_json'), {})
    target_str = f"{target.get('cluster_name', '')}/{target.get('namespace', '')}/{target.get('pod_name', '')}" if target else ''
    AuditService.log_task_executed(
        user_id, task.get('id', 0), task_name,
        execution_mode, target_str, run_record.get('status', 'unknown')
    )


def _create_failed_task_log(task_id: Optional[int], user_id: int, execution_mode: str, error_message: str) -> str:
    run_id = uuid.uuid4().hex
    payload = _prepare_evidence_delivery(_task_result_payload(run_id, {
        'status': 'failed',
        'stderr': error_message,
        'exit_code': 1,
        'error_message': error_message,
    }))
    db.insert('task_logs', {
        'id': run_id,
        'task_id': task_id,
        'user_id': user_id,
        'status': 'failed',
        'execution_mode': execution_mode,
        'execution_type': 'script',
        'target_json': '{}',
        'params_json': '{}',
        'result_json': _json_dumps(payload),
        'exit_code': 1,
        'started_at': _now_text(),
        'finished_at': _now_text(),
        'error_message': error_message,
        'log_path': payload['log_ref']['path'],
    })
    _deliver_task_run_evidence(run_id)
    return run_id


def _seed_builtin_catalog_packages(conn) -> None:
    for entry in _REFERENCE_TOOL_CATALOG:
        if not entry.get('is_builtin'):
            continue
        try:
            package = _catalog_package_without_download(entry)
        except Exception as exc:
            log.warning('预置工具目录初始化失败: %s', exc)
            continue
        payload = {
            'description': package.get('description', ''),
            'source_type': package.get('source_type', _TOOL_CATALOG_SOURCE),
            'source_url': package.get('source_url', ''),
            'version': package.get('version', ''),
            'tool_type': package.get('tool_type', 'generic'),
            'file_path': package.get('file_path', ''),
            'file_name': package.get('file_name', ''),
            'file_size': int(package.get('file_size') or 0),
            'sha256': package.get('sha256', ''),
            'install_path': package.get('install_path', ''),
            'supported_systems_json': package.get('supported_systems_json', '[]'),
            'artifacts_json': package.get('artifacts_json', '[]'),
            'usage_markdown': package.get('usage_markdown', ''),
            'launch_command': package.get('launch_command', ''),
            'source_manifest_json': package.get('source_manifest_json', '{}'),
            'downloaded_at': package.get('downloaded_at', ''),
            'last_verified_at': package.get('last_verified_at', ''),
            'status': package.get('status', 'inactive'),
            'is_builtin': 1,
            'updated_at': _now_text(),
        }
        row = conn.execute('SELECT id FROM tool_packages WHERE name = ?', (package['name'],)).fetchone()
        if row:
            assignments = ', '.join(f'{key} = ?' for key in payload)
            conn.execute(
                f'UPDATE tool_packages SET {assignments} WHERE id = ?',
                tuple(payload.values()) + (row[0],),
            )
        else:
            columns = ['name', *payload.keys(), 'created_by']
            placeholders = ', '.join('?' for _ in columns)
            conn.execute(
                f'INSERT INTO tool_packages ({", ".join(columns)}) VALUES ({placeholders})',
                (package['name'], *payload.values(), None),
            )


def _seed_default_templates(conn):
    conn.execute(
        '''
        INSERT OR IGNORE INTO tool_packages (
            name, description, source_type, tool_type, file_path, file_name,
            file_size, sha256, install_path, supported_systems_json, usage_markdown,
            launch_command, source_manifest_json, is_builtin, status, created_by
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ''',
        (
            'builtin', '系统内置工具包，用于任务中心最小闭环验证', 'builtin', 'generic',
            '', '', 0, '', '', '[]', '内置占位工具包，用于任务中心脚本模板闭环。',
            '', '{}', 1, 'active', None
        )
    )
    conn.execute(
        '''
        INSERT OR IGNORE INTO tool_packages (
            name, description, source_type, tool_type, file_path, file_name,
            file_size, sha256, install_path, supported_systems_json, usage_markdown,
            launch_command, source_manifest_json, is_builtin, status, created_by
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ''',
        (
            'builtin-arthas-offline',
            '系统内置 Arthas 离线工具。Pod 未预装 Arthas 时，可从这里分发 arthas-boot.jar。',
            'builtin',
            'arthas',
            _BUILTIN_ARTHAS_PATH,
            'arthas-boot.jar',
            0,
            '',
            _DEFAULT_ARTHAS_INSTALL_PATH,
            _json_dumps(_DEFAULT_SUPPORTED_SYSTEMS),
            '1. 分发 arthas-boot.jar 到 Pod。\n2. 通过 java -jar /tmp/arthas/arthas-boot.jar 启动 Arthas。\n3. 在诊断中心执行 thread/watch/trace/profiler。',
            'java -jar /tmp/arthas/arthas-boot.jar',
            _json_dumps({'source': 'builtin', 'catalog': _TOOL_CATALOG_SOURCE}),
            1,
            'active' if Path(_BUILTIN_ARTHAS_PATH).exists() else 'inactive',
            None,
        )
    )

    package_id = conn.execute('SELECT id FROM tool_packages WHERE name = ?', ('builtin',)).fetchone()[0]
    arthas_package_id = conn.execute('SELECT id FROM tool_packages WHERE name = ?', ('builtin-arthas-offline',)).fetchone()[0]
    _seed_builtin_catalog_packages(conn)
    
    # ✅ 停用旧版种子数据（全新架构无需兼容）
    # 旧版：15 个 user-case 脚本模板 + Arthas 工具脚本
    # 新版：脚本模板由用户手动创建，关联 diagnosis_capabilities
    if False:  # 永久停用旧版种子数据
        pass
    if conn.execute('SELECT COUNT(*) FROM script_templates').fetchone()[0] == 0:
        script = '''#!/usr/bin/env python3
import os
import platform
import sys
from datetime import datetime

print("任务中心 Node 本机执行检查")
print("time=", datetime.now().isoformat(timespec="seconds"))
print("python=", sys.version.split()[0])
print("platform=", platform.platform())
print("cwd=", os.getcwd())
'''.strip()
        conn.execute(
            '''
            INSERT INTO script_templates (
                name, runtime, script_body, default_timeout, description,
                parameters_schema, tool_package_id, created_by
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ''',
            (
                'Node 本机环境检查', 'python', script, 30,
                '内置 Python 脚本，用于验证 Node 本机执行器、日志采集和执行记录闭环。',
                '{}', package_id, None,
            )
        )

    arthas_check_script = '''#!/bin/sh
set -eu
ARTHAS_JAR="${ARTHAS_JAR:-/tmp/arthas/arthas-boot.jar}"
echo "Arthas offline jar path: $ARTHAS_JAR"
if [ -f "$ARTHAS_JAR" ]; then
  ls -lh "$ARTHAS_JAR"
  echo "OK: arthas jar exists"
else
  echo "MISS: arthas jar not found"
  exit 2
fi
'''.strip()
    conn.execute(
        '''
        INSERT OR IGNORE INTO script_templates (
            name, runtime, script_body, default_timeout, description,
            parameters_schema, tool_package_id, created_by
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        ''',
        (
            'Pod 内 Arthas JAR 检查', 'shell', arthas_check_script, 30,
            '检查 Pod 内指定路径是否已分发 arthas-boot.jar。',
            '{}', arthas_package_id, None,
        )
    )

    arthas_start_script = '''#!/bin/sh
set -eu
ARTHAS_JAR="${ARTHAS_JAR:-/tmp/arthas/arthas-boot.jar}"
echo "Use Arthas jar: $ARTHAS_JAR"
if [ ! -f "$ARTHAS_JAR" ]; then
  echo "Arthas jar not found, please distribute it from Toolchain first."
  exit 2
fi
java -jar "$ARTHAS_JAR" --help | head -80
'''.strip()
    conn.execute(
        '''
        INSERT OR IGNORE INTO script_templates (
            name, runtime, script_body, default_timeout, description,
            parameters_schema, tool_package_id, created_by
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        ''',
        (
            'Pod 内 Arthas 快速启动脚本', 'shell', arthas_start_script, 60,
            '验证 Pod 内 Arthas JAR 可被 Java 启动；真正诊断连接仍走现有 Arthas 连接流程。',
            '{}', arthas_package_id, None,
        )
    )

    retransform_workflow_script = '''#!/bin/sh
set -eu
CLASS_NAME="${CLASS_NAME:-com.example.DemoService}"
SOURCE_DIR="${SOURCE_DIR:-/tmp/arthas-sources}"
CLASS_DIR="${CLASS_DIR:-/tmp/arthas-classes}"
echo "1) jad --source-only $CLASS_NAME > $SOURCE_DIR/${CLASS_NAME##*.}.java"
echo "2) edit source or upload replacement .java from Toolchain"
echo "3) mc -d $CLASS_DIR $SOURCE_DIR/${CLASS_NAME##*.}.java"
echo "4) retransform $CLASS_DIR/${CLASS_NAME//./\\/}.class"
echo "Arthas commands: jad --source-only, mc, retransform"
'''.strip()
    conn.execute(
        '''
        INSERT OR IGNORE INTO script_templates (
            name, runtime, script_body, default_timeout, description,
            parameters_schema, tool_package_id, created_by
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        ''',
        (
            'Arthas jad/retransform 热更新工作流', 'shell', retransform_workflow_script, 60,
            '规划 jad 反编译、源码修改、mc 编译和 retransform 生效的热更新步骤。',
            '{}', arthas_package_id, None,
        )
    )

    source_override_script = '''#!/bin/sh
set -eu
SOURCE_DIR="${SOURCE_DIR:-/tmp/arthas-sources}"
CLASS_DIR="${CLASS_DIR:-/tmp/arthas-classes}"
JAVA_FILE="${JAVA_FILE:-Demo.java}"
CLASS_FILE="${CLASS_FILE:-}"
mkdir -p "$SOURCE_DIR" "$CLASS_DIR"
echo "Uploaded source should be placed at $SOURCE_DIR/$JAVA_FILE"
echo "Compile: mc -d $CLASS_DIR $SOURCE_DIR/$JAVA_FILE"
echo "Apply: retransform ${CLASS_FILE:-$CLASS_DIR/<package>/<Class>.class}"
'''.strip()
    conn.execute(
        '''
        INSERT OR IGNORE INTO script_templates (
            name, runtime, script_body, default_timeout, description,
            parameters_schema, tool_package_id, created_by
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        ''',
        (
            'Arthas 上传源码覆盖并 retransform', 'shell', source_override_script, 60,
            '配合工具链源码上传，把修改后的 .java 放入 Pod 后使用 mc + retransform 生效。',
            '{}', arthas_package_id, None,
        )
    )

    file_server_script = '''#!/bin/sh
set -eu
SERVE_DIR="${SERVE_DIR:-/tmp/arthas-share}"
PORT="${PORT:-18080}"
mkdir -p "$SERVE_DIR"
echo "Starting Python file server: http://0.0.0.0:$PORT/"
echo "Put files into $SERVE_DIR, then use kubectl port-forward to expose the URL."
cd "$SERVE_DIR"
python3 -m http.server "$PORT" --bind 0.0.0.0
'''.strip()
    conn.execute(
        '''
        INSERT OR IGNORE INTO script_templates (
            name, runtime, script_body, default_timeout, description,
            parameters_schema, tool_package_id, created_by
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        ''',
        (
            'Pod Python 文件下载服务', 'shell', file_server_script, 3600,
            '在 Pod 内启动 python3 -m http.server，快速暴露文件下载 URL。',
            '{}', arthas_package_id, None,
        )
    )
    for capability in _USER_CASE_CAPABILITIES:
        conn.execute(
            '''
            INSERT OR IGNORE INTO script_templates (
                name, runtime, script_body, default_timeout, description,
                parameters_schema, tool_package_id, created_by
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ''',
            (
                capability['name'], 'shell', capability['script'], 120,
                capability['description'],
                _json_dumps({
                    'github_issue': capability['github_issue'],
                    'product_stage': capability['product_stage'],
                    'category': capability['category'],
                    'source': 'arthas user-case + spectre',
                }),
                arthas_package_id,
                None,
            )
        )


@task_bp.route('/overview', methods=['GET'])
@login_required
def overview():
    run_where = "user_id = ? AND task_id IS NOT NULL"
    return jsonify({
        'templates': db.count('script_templates'),
        'tasks': db.count('task_definitions', 'created_by = ?', (current_user.id,)),
        'runs': db.count('task_logs', run_where, (current_user.id,)),
        'running': db.count('task_logs', run_where + ' AND status = ?', (current_user.id, 'running')),
        'schedules': db.count('task_schedules', 'user_id = ?', (current_user.id,)),
    })


@task_bp.route('/tool-packages', methods=['GET'])
@login_required
def list_tool_packages():
    rows = db.fetch_all('''
        SELECT p.*, COUNT(t.id) AS template_count
        FROM tool_packages p
        LEFT JOIN script_templates t ON t.tool_package_id = p.id
        GROUP BY p.id
        ORDER BY p.is_builtin DESC, p.updated_at DESC, p.id DESC
    ''')
    return jsonify({'packages': [_row_to_tool_package(row) for row in rows]})


@task_bp.route('/tool-options', methods=['GET'])
@login_required
def list_tool_options():
    source_filter = (request.args.get('source') or 'all').strip().lower()
    query = (request.args.get('q') or '').strip()
    try:
        limit = max(1, min(int(request.args.get('limit') or 50), 200))
        offset = max(0, int(request.args.get('offset') or 0))
    except (TypeError, ValueError):
        limit, offset = 50, 0
    try:
        options = get_user_tool_options(
            user_id=current_user.id,
            user_role=current_user.role if hasattr(current_user, 'role') else 'user',
            source_filter=source_filter,
            query=query,
            limit=limit,
            offset=offset,
        )
    except ValueError:
        return _error('unsupported tool option source')

    source_counts = {
        source: len([option for option in options if option.get('source') == source])
        for source in ('tool_package', 'diagnosis_capability', 'script_template')
    }

    return jsonify({
        'ok': True,
        'source': source_filter,
        'q': query,
        'limit': limit,
        'offset': offset,
        'returned': len(options),
        'sources': source_counts,
        'options': options,
    })


def get_user_tool_options(
    user_id: int,
    user_role: Optional[str] = None,
    source_filter: str = 'all',
    scope: Any = None,
    query: str = '',
    limit: int = 200,
    offset: int = 0,
    include_unavailable: bool = False,
) -> list[Dict[str, Any]]:
    """Return Task Center option metadata without loopback HTTP or Flask globals.

    P0 改进：支持关键字搜索（name/description LIKE）与分页（limit/offset），
    并移除原先对每一行调用 ``_resolve_authoritative_task_source`` 造成的 N+1 回库；
    列表场景的 source_revision_digest 直接由各 option 构造器基于已取出的行计算。
    """
    source_filter = (source_filter or 'all').strip().lower()
    if source_filter not in {'all', 'tool_package', 'diagnosis_capability', 'script_template'}:
        raise ValueError('unsupported tool option source')
    if user_role is None:
        user = db.fetch_one('SELECT role, status FROM users WHERE id = ?', (user_id,))
        if not user or (user.get('status') or 'active') != 'active':
            return []
        user_role = user.get('role') or 'user'

    like_clause = ''
    like_params: list[Any] = []
    if query:
        like_clause = " AND (p.name LIKE ? OR p.description LIKE ? OR p.usage_markdown LIKE ?) "
        like_params = [f'%{query}%', f'%{query}%', f'%{query}%']

    options = []

    if source_filter in {'all', 'tool_package'}:
        status_clause = "" if include_unavailable else " AND COALESCE(p.status, 'active') = 'active'"
        rows = db.fetch_all('''
            SELECT p.*, COUNT(t.id) AS template_count
            FROM tool_packages p
            LEFT JOIN script_templates t ON t.tool_package_id = p.id
            WHERE 1=1''' + status_clause + like_clause + '''
            GROUP BY p.id
            ORDER BY p.is_builtin DESC, p.updated_at DESC, p.id DESC
            LIMIT ? OFFSET ?
        ''', tuple(like_params + [limit, offset]))
        allow_metadata_only = user_role == 'admin'
        selectable_packages = []
        package_options = []
        for package in (_row_to_tool_package(row) for row in rows):
            if not include_unavailable and not _tool_package_is_task_selectable(package, allow_metadata_only):
                continue
            option = _tool_package_to_option(package)
            selectable_packages.append(package)
            package_options.append(option)
        if scope is not None:
            runtime_target = dict(getattr(scope, 'runtime_target', {}) or {})
            for package, option in zip(selectable_packages, package_options):
                if runtime_target.get('status') != 'resolved' or not runtime_target.get('pod_name'):
                    option['distributed'] = False
                    option['availability_reason'] = 'target_unresolved'
                    continue
                install_path = (
                    option.get('source_snapshot', {}).get('install_path')
                    or package.get('install_path')
                    or _DEFAULT_ARTHAS_INSTALL_PATH
                )
                distribution = _tool_package_distribution_status(
                    package,
                    runtime_target,
                    install_path,
                    option.get('source_snapshot', {}).get('sha256') or package.get('sha256') or '',
                )
                option['distributed'] = bool(
                    distribution.get('distributed') and distribution.get('status') == 'ready'
                )
                option['availability_reason'] = distribution.get('status') or ''
        options.extend(package_options)

    if source_filter in {'all', 'script_template'}:
        template_like = ''
        template_params: list[Any] = []
        if query:
            template_like = " AND (t.name LIKE ? OR t.description LIKE ?) "
            template_params = [f'%{query}%', f'%{query}%']
        rows = db.fetch_all('''
            SELECT t.*, p.name AS tool_package_name,
                   c.status AS capability_status
            FROM script_templates t
            LEFT JOIN tool_packages p ON p.id = t.tool_package_id
            LEFT JOIN diagnosis_capabilities c ON c.id = t.capability_id
            WHERE 1=1
            ''' + template_like + '''
            ORDER BY t.updated_at DESC, t.id DESC
            LIMIT ? OFFSET ?
        ''', tuple(template_params + [limit, offset]))
        template_options = []
        for row in rows:
            option = _template_to_option(row)
            template_options.append(option)
        options.extend(template_options)

    if source_filter in {'all', 'diagnosis_capability'}:
        where_clauses = ["COALESCE(status, 'active') = 'active'"]
        params: list[Any] = []
        if query:
            where_clauses.append("(name LIKE ? OR description LIKE ?)")
            params.extend([f'%{query}%', f'%{query}%'])
        actor = SimpleNamespace(id=user_id, is_admin=user_role == 'admin')
        access_sql, access_params = AuthorizationService.capability_access_filter(actor)
        where_clauses.append(access_sql)
        params.extend(access_params)
        rows = db.fetch_all(
            f"SELECT * FROM diagnosis_capabilities WHERE {' AND '.join(where_clauses)} ORDER BY level, category, id LIMIT ? OFFSET ?",
            tuple(params + [limit, offset])
        )
        capability_options = []
        for row in rows:
            option = _capability_to_option(row)
            capability_options.append(option)
        options.extend(capability_options)
    return options


@task_bp.route('/tool-packages/catalog', methods=['GET'])
@login_required
def list_tool_package_catalog():
    """返回后端内置参考工具目录；说明型条目只用于登记元数据。"""
    return jsonify({
        'source': _TOOL_CATALOG_SOURCE,
        'local_root': str(_TOOL_PACKAGE_ROOT / 'catalog'),
        'tools': [_catalog_entry_to_package(entry) for entry in _REFERENCE_TOOL_CATALOG],
    })


@task_bp.route('/tool-packages/catalog/sync', methods=['POST'])
@login_required
def sync_tool_package_catalog():
    """同步参考目录；有下载源的工具下载，说明型工具登记为待上传。"""
    data = request.json or {}
    selected_names = set(data.get('names') or [])
    download = data.get('download', True) is not False
    entries = [
        entry for entry in _REFERENCE_TOOL_CATALOG
        if not selected_names or entry.get('name') in selected_names
    ]
    results = []
    for entry in entries:
        try:
            can_download = download and _catalog_entry_has_download_sources(entry)
            package = _download_catalog_tool(entry) if can_download else _catalog_package_without_download(entry)
            results.append({
                'ok': True,
                'downloaded': can_download,
                'requires_upload': not can_download,
                'package': _upsert_tool_package_from_catalog(package),
            })
        except Exception as exc:
            log.warning('同步工具目录失败: %s', exc)
            results.append({'ok': False, 'name': entry.get('name', ''), 'error': str(exc)})
    return jsonify({
        'ok': all(item.get('ok') for item in results),
        'local_root': str(_TOOL_PACKAGE_ROOT / 'catalog'),
        'results': results,
    })


@task_bp.route('/tool-packages/catalog/import', methods=['POST'])
@login_required
def import_tool_package_catalog():
    """导入后台整理的工具目录 JSON/CSV；默认用于登记说明型元数据。"""
    data = request.get_json(force=True)
    try:
        raw_entries, download = _parse_catalog_import_payload(data)
    except ValueError as exc:
        return _error(str(exc))
    results = []
    for raw in raw_entries:
        name = ''
        try:
            entry = _normalize_catalog_import_entry(raw)
            name = entry.get('name', '')
            if not name:
                raise ValueError('工具名称不能为空')
            can_download = download and _catalog_entry_has_download_sources(entry)
            package = _download_catalog_tool(entry) if can_download else _catalog_package_without_download(entry)
            results.append({
                'ok': True,
                'downloaded': can_download,
                'requires_upload': not can_download,
                'package': _upsert_tool_package_from_catalog(package),
            })
        except Exception as exc:
            log.warning('导入工具目录失败: %s', exc)
            results.append({'ok': False, 'name': name, 'error': str(exc)})
    return jsonify({
        'ok': all(item.get('ok') for item in results),
        'download': download,
        'local_root': str(_TOOL_PACKAGE_ROOT / 'catalog'),
        'results': results,
    })


@task_bp.route('/tool-packages', methods=['POST'])
@login_required
def create_tool_package():
    data = request.json or {}
    name = (data.get('name') or '').strip()
    if not name:
        return _error('工具包名称不能为空')
    install_path = data.get('install_path') or (_DEFAULT_ARTHAS_INSTALL_PATH if data.get('tool_type') == 'arthas' else '')
    try:
        install_path = _validate_tool_install_path(install_path) if install_path else ''
    except ValueError as exc:
        return _error(str(exc))
    try:
        launch_command = _validate_tool_launch_command(data.get('launch_command'))
    except ValueError as exc:
        return _error(str(exc))
    package_id = db.insert('tool_packages', {
        'name': name,
        'description': (data.get('description') or '').strip(),
        'source_type': (data.get('source_type') or 'local').strip(),
        'source_url': (data.get('source_url') or '').strip(),
        'version': (data.get('version') or '').strip(),
        'tool_type': _normalize_tool_type(data.get('tool_type')),
        'file_path': (data.get('file_path') or '').strip(),
        'file_name': (data.get('file_name') or '').strip(),
        'file_size': int(data.get('file_size') or 0),
        'sha256': (data.get('sha256') or '').strip(),
        'install_path': install_path,
        'supported_systems_json': _json_dumps(_normalize_supported_systems(data.get('supported_systems'))),
        'artifacts_json': _json_dumps(data.get('artifacts') or []),
        'usage_markdown': (data.get('usage_markdown') or '').strip(),
        'launch_command': launch_command,
        'source_manifest_json': _json_dumps(data.get('source_manifest') or {}),
        'is_builtin': 0,
        'status': (data.get('status') or 'active').strip(),
        'created_by': current_user.id,
    })
    return jsonify({'ok': True, 'id': package_id}), 201


@task_bp.route('/tool-packages/upload', methods=['POST'])
@login_required
def upload_tool_package():
    file = request.files.get('file')
    if not file or not file.filename:
        return _error('请选择要上传的离线工具文件')
    name = (request.form.get('name') or '').strip() or Path(file.filename).stem
    tool_type = _normalize_tool_type(request.form.get('tool_type') or 'arthas')
    try:
        install_path = _validate_tool_install_path(request.form.get('install_path') or _DEFAULT_ARTHAS_INSTALL_PATH)
    except ValueError as exc:
        return _error(str(exc))
    safe_name = secure_filename(file.filename) or f'tool-{uuid.uuid4().hex}'
    supported_systems = _normalize_supported_systems(request.form.get('supported_systems'))
    artifact_system = (request.form.get('artifact_system') or '').strip().lower()
    if not supported_systems:
        supported_systems = _infer_supported_systems(tool_type, safe_name)
    if not artifact_system:
        artifact_system = supported_systems[0] if supported_systems else 'universal'
    if artifact_system not in supported_systems:
        supported_systems.append(artifact_system)
    existing = db.fetch_one('SELECT * FROM tool_packages WHERE name = ?', (name,))
    effective_launch_command = (
        request.form.get('launch_command')
        or (existing.get('launch_command') if existing else '')
        or ''
    )
    try:
        launch_command = _validate_tool_launch_command(effective_launch_command)
    except ValueError as exc:
        return _error(str(exc))
    target_dir = _TOOL_PACKAGE_ROOT / tool_type
    target_dir.mkdir(parents=True, exist_ok=True)
    target_path = target_dir / f'{uuid.uuid4().hex}-{safe_name}'
    file.save(str(target_path))
    sha256 = _sha256_file(target_path)
    new_artifact = {
        'system': artifact_system,
        'file_path': str(target_path),
        'file_name': safe_name,
        'file_size': target_path.stat().st_size,
        'sha256': sha256,
        'install_path': install_path,
        'downloaded_at': _now_text(),
    }
    if existing:
        existing_artifacts = _json_loads(existing.get('artifacts_json'), [])
        existing_artifacts = [
            artifact for artifact in existing_artifacts
            if (artifact.get('system') or '').lower() != artifact_system
        ]
        existing_artifacts.append(new_artifact)
        merged_systems = _normalize_supported_systems(
            _json_loads(existing.get('supported_systems_json'), []) + supported_systems
        )
        source_manifest = _json_loads(existing.get('source_manifest_json'), {})
        uploaded_systems = _normalize_supported_systems(
            source_manifest.get('uploaded_systems') or []
        )
        uploaded_systems = _normalize_supported_systems(uploaded_systems + [artifact_system])
        source_manifest.update({
            'source': 'upload',
            'requires_upload': False,
            'uploaded_systems': uploaded_systems,
            'last_uploaded_system': artifact_system,
            'original_name': file.filename,
        })
        db.update('tool_packages', {
            'description': (request.form.get('description') or existing.get('description') or '').strip(),
            'source_type': 'upload',
            'version': (request.form.get('version') or existing.get('version') or '').strip(),
            'tool_type': tool_type,
            'file_path': str(target_path),
            'file_name': safe_name,
            'file_size': target_path.stat().st_size,
            'sha256': sha256,
            'install_path': install_path,
            'supported_systems_json': _json_dumps(merged_systems),
            'artifacts_json': _json_dumps(existing_artifacts),
            'usage_markdown': (request.form.get('usage_markdown') or existing.get('usage_markdown') or '').strip(),
            'launch_command': launch_command,
            'source_manifest_json': _json_dumps(source_manifest),
            'status': 'active',
            'last_verified_at': _now_text(),
            'updated_at': _now_text(),
        }, 'id = ?', (existing['id'],))
        package_id = existing['id']
    else:
        package_id = db.insert('tool_packages', {
            'name': name,
            'description': (request.form.get('description') or '').strip(),
            'source_type': 'upload',
            'version': (request.form.get('version') or '').strip(),
            'tool_type': tool_type,
            'file_path': str(target_path),
            'file_name': safe_name,
            'file_size': target_path.stat().st_size,
            'sha256': sha256,
            'install_path': install_path,
            'supported_systems_json': _json_dumps(supported_systems),
            'artifacts_json': _json_dumps([new_artifact]),
            'usage_markdown': (request.form.get('usage_markdown') or '').strip(),
            'launch_command': launch_command,
            'source_manifest_json': _json_dumps({
                'source': 'upload',
                'original_name': file.filename,
                'supported_systems': supported_systems,
            }),
            'is_builtin': 0,
            'status': 'active',
            'last_verified_at': _now_text(),
            'created_by': current_user.id,
        })
    row = db.fetch_one('SELECT * FROM tool_packages WHERE id = ?', (package_id,))
    # 审计日志
    AuditService.log_tool_package_uploaded(
        current_user.id, package_id, row.get('name', ''), tool_type
    )
    return jsonify({'ok': True, 'package': _row_to_tool_package(row)}), 201


@task_bp.route('/tool-packages/<int:package_id>', methods=['PUT'])
@login_required
def update_tool_package(package_id: int):
    row = db.fetch_one('SELECT * FROM tool_packages WHERE id = ?', (package_id,))
    if not row:
        return _error('工具包不存在', 404)
    data = request.json or {}
    updates: Dict[str, Any] = {'updated_at': _now_text()}
    for key in ('name', 'description', 'source_url', 'version', 'status', 'usage_markdown'):
        if key in data:
            updates[key] = (data.get(key) or '').strip()
    if 'launch_command' in data:
        try:
            updates['launch_command'] = _validate_tool_launch_command(data.get('launch_command'))
        except ValueError as exc:
            return _error(str(exc))
    if 'tool_type' in data:
        updates['tool_type'] = _normalize_tool_type(data.get('tool_type'))
    if 'install_path' in data:
        try:
            updates['install_path'] = _validate_tool_install_path(data.get('install_path'))
        except ValueError as exc:
            return _error(str(exc))
    if 'supported_systems' in data:
        updates['supported_systems_json'] = _json_dumps(_normalize_supported_systems(data.get('supported_systems')))
    if 'artifacts' in data:
        updates['artifacts_json'] = _json_dumps(data.get('artifacts') or [])
    if 'source_manifest' in data:
        updates['source_manifest_json'] = _json_dumps(data.get('source_manifest') or {})
    db.update('tool_packages', updates, 'id = ?', (package_id,))
    row = db.fetch_one('SELECT * FROM tool_packages WHERE id = ?', (package_id,))
    return jsonify({'ok': True, 'package': _row_to_tool_package(row)})


@task_bp.route('/tool-packages/<int:package_id>', methods=['DELETE'])
@login_required
def delete_tool_package(package_id: int):
    row = db.fetch_one('SELECT * FROM tool_packages WHERE id = ?', (package_id,))
    if not row:
        return _error('工具包不存在', 404)
    if row.get('is_builtin'):
        return _error('内置工具包不能删除')
    file_path = row.get('file_path') or ''
    if row.get('source_type') == 'upload' and file_path:
        try:
            path = Path(file_path)
            if path.exists() and _TOOL_PACKAGE_ROOT.resolve() in path.resolve().parents:
                path.unlink()
        except Exception:
            pass
    db.execute('DELETE FROM tool_packages WHERE id = ?', (package_id,))
    # 审计日志
    AuditService.log_tool_package_deleted(
        current_user.id, package_id, row.get('name', '')
    )
    return jsonify({'ok': True})


@task_bp.route('/tool-packages/<int:package_id>/verify', methods=['POST'])
@login_required
def verify_tool_package(package_id: int):
    row = db.fetch_one('SELECT * FROM tool_packages WHERE id = ?', (package_id,))
    if not row:
        return _error('工具包不存在', 404)
    file_path = row.get('file_path') or ''
    path = Path(file_path) if file_path else None
    exists = bool(path and path.exists())
    result = {'exists': exists, 'file_size': 0, 'sha256': ''}
    status = 'missing'
    if exists and path:
        result['file_size'] = path.stat().st_size
        result['sha256'] = _sha256_file(path)
        status = 'active'
        db.update('tool_packages', {
            'file_size': result['file_size'],
            'sha256': result['sha256'],
            'status': status,
            'last_verified_at': _now_text(),
            'updated_at': _now_text(),
        }, 'id = ?', (package_id,))
    elif row.get('source_type') == 'builtin':
        db.update('tool_packages', {'status': 'inactive', 'updated_at': _now_text()}, 'id = ?', (package_id,))
    return jsonify({'ok': exists, 'result': result})


@task_bp.route('/tool-packages/<int:package_id>/distribute', methods=['POST'])
@login_required
def distribute_tool_package(package_id: int):
    """分发工具包到 Pod，并记录分发历史和校验结果。"""
    row = db.fetch_one('SELECT * FROM tool_packages WHERE id = ?', (package_id,))
    if not row:
        return _error('工具包不存在', 404)
    if row.get('status') not in ('active', 'inactive'):
        return _error('工具包状态不可分发')

    data = request.json or {}
    artifact_system = (data.get('artifact_system') or data.get('system') or '').strip().lower()
    artifact_id = data.get('artifact_id')
    try:
        target = _validate_pod_target(data)
        install_path = _validate_tool_install_path(
            data.get('install_path') or row.get('install_path') or _DEFAULT_ARTHAS_INSTALL_PATH
        )
    except ValueError as exc:
        return _error(str(exc))

    auth_err, auth_code = AuthorizationService.require_namespace_access(
        current_user, target['cluster_name'], target['namespace'])
    if auth_err:
        return _error(auth_err['error'], auth_code)
    try:
        result = tool_distribution_gateway.ensure_single(
            tool_row=row, cluster=target['cluster_name'], namespace=target['namespace'],
            pod=target['pod_name'], container=_target_container_name(target),
            install_path=install_path, artifact_id=artifact_id, artifact_system=artifact_system,
            strategy='manual', actor=current_user,
        )
    except Exception as exc:
        log.exception('Tool package distribution failed: %s', package_id)
        _record_tool_distribution(row, target, install_path, 'failed', '分发失败',
                                  str(exc), artifact_system, artifact_id=artifact_id)
        return _error('工具包分发失败，请检查 Pod 连接', 500)
    ok = result['status'] == 'success'
    return jsonify({**result, 'ok': ok, 'target': target, 'stdout': '',
                    'stderr': result.get('error_message', '')})



def _record_distribution(
    package_id: int,
    target: Dict[str, str],
    install_path: str,
    local_sha256: str,
    status: str,
    error_message: str,
    stderr: str,
    pod_sha256: str = '',
    pod_file_size: str = '',
    pod_check_status: str = '',
    package_name: str = '',
    artifact_id: Any = None,
) -> None:
    """记录工具包分发历史。"""
    try:
        _artifact_id = None
        try:
            _artifact_id = int(artifact_id) if artifact_id is not None else None
        except (TypeError, ValueError):
            _artifact_id = None
        db.insert('tool_package_distributions', {
            'package_id': package_id,
            'artifact_id': _artifact_id,
            'user_id': current_user.id,
            'target_cluster': target.get('cluster_name', ''),
            'target_namespace': target.get('namespace', ''),
            'target_pod': target.get('pod_name', ''),
            'target_container': _target_container_name(target),
            'install_path': install_path,
            'local_sha256': local_sha256,
            'pod_sha256': pod_sha256,
            'pod_file_size': pod_file_size,
            'pod_check_status': pod_check_status,
            'status': status,
            'error_message': error_message,
            'stderr': stderr,
        })

        # 审计日志
        target_str = f"{target.get('cluster_name', '')}/{target.get('namespace', '')}/{target.get('pod_name', '')}"
        AuditService.log_tool_package_distributed(
            current_user.id, package_id, package_name or '',
            target_str, install_path, status
        )
    except Exception as exc:
        log.warning('记录分发历史失败: %s', exc)


def _record_tool_distribution(tool_row: Dict[str, Any], target: Dict[str, str], install_path: str,
                              status: str, error_message: str = '', stderr: str = '',
                              artifact_system: str = '', artifact_id: Any = None) -> None:
    """把工具分发结果统一写入分发历史。"""
    local_sha256 = ''
    artifact = _select_tool_artifact(tool_row, artifact_system)
    file_path = (artifact or {}).get('file_path') or tool_row.get('file_path') or ''
    if file_path and Path(file_path).exists():
        local_sha256 = _sha256_file(Path(file_path))
    _record_distribution(
        int(tool_row.get('id') or 0),
        target,
        install_path,
        local_sha256,
        status,
        error_message,
        stderr,
        package_name=tool_row.get('name', ''),
        artifact_id=artifact_id,
    )


def _latest_tool_package_distribution(
    package_id: int,
    target: Dict[str, str],
    install_path: str,
) -> Optional[Dict[str, Any]]:
    container = _target_container_name(target)
    return db.fetch_one('''
        SELECT *
        FROM tool_package_distributions
        WHERE package_id = ?
          AND target_cluster = ?
          AND target_namespace = ?
          AND target_pod = ?
          AND COALESCE(target_container, '') = ?
          AND install_path = ?
          AND status = 'success'
        ORDER BY created_at DESC, id DESC
        LIMIT 1
    ''', (
        package_id,
        target.get('cluster_name', ''),
        target.get('namespace', ''),
        target.get('pod_name', ''),
        container,
        install_path,
    ))


def _tool_package_distribution_status(
    package: Dict[str, Any],
    target: Dict[str, str],
    install_path: str = '',
    expected_sha: str = '',
) -> Dict[str, Any]:
    package_id = int(package.get('id') or 0)
    resolved_install_path = _validate_tool_install_path(
        install_path or package.get('install_path') or _DEFAULT_ARTHAS_INSTALL_PATH
    )
    expected_sha = (expected_sha or package.get('sha256') or '').strip()
    distribution = _latest_tool_package_distribution(package_id, target, resolved_install_path)
    target_text = f"{target.get('cluster_name', '')}/{target.get('namespace', '')}/{target.get('pod_name', '')}"
    if _target_container_name(target):
        target_text += f"/{_target_container_name(target)}"

    result = {
        'package_id': package_id,
        'package_name': package.get('name') or '',
        'target': target,
        'target_text': target_text,
        'install_path': resolved_install_path,
        'expected_sha256': expected_sha,
        'distributed': bool(distribution),
        'sha256_match': None,
        'status': 'missing',
        'message': '工具包尚未分发到目标 Pod',
        'distribution': None,
    }
    if not distribution:
        return result

    local_sha = (distribution.get('local_sha256') or '').strip()
    pod_sha = (distribution.get('pod_sha256') or '').strip()
    sha_mismatch = (
        not local_sha or not pod_sha or local_sha != pod_sha
        or bool(expected_sha and local_sha and expected_sha != local_sha)
        or bool(expected_sha and pod_sha and expected_sha != pod_sha)
    )
    result.update({
        'distribution': dict(distribution),
        'local_sha256': local_sha,
        'pod_sha256': pod_sha,
        'sha256_match': not sha_mismatch,
        'status': 'sha256_mismatch' if sha_mismatch else 'ready',
        'message': '目标 Pod 工具 sha256 不一致，请重新分发' if sha_mismatch else '工具包已分发，可创建并执行任务',
    })
    return result


@task_bp.route('/tool-packages/<int:package_id>/distribution-status', methods=['GET'])
@login_required
def get_tool_package_distribution_status(package_id: int):
    """查询工具包是否已分发到指定 Pod，用于任务创建前预检。"""
    package = db.fetch_one('SELECT * FROM tool_packages WHERE id = ?', (package_id,))
    if not package:
        return _error('工具包不存在或已删除', 404)

    target_payload = {
        'cluster_name': request.args.get('cluster_name') or request.args.get('cluster') or '',
        'namespace': request.args.get('namespace') or '',
        'pod_name': request.args.get('pod_name') or request.args.get('pod') or '',
        'container': request.args.get('container') or '',
    }
    try:
        target = _validate_pod_target(target_payload)
        auth_err, auth_code = AuthorizationService.require_namespace_access(
            current_user, target['cluster_name'], target['namespace'])
        if auth_err:
            return _error(auth_err['error'], auth_code)
        status = _tool_package_distribution_status(
            package,
            target,
            request.args.get('install_path') or '',
            request.args.get('sha256') or '',
        )
    except ValueError as exc:
        return _error(str(exc))

    return jsonify({'ok': True, **status})


@task_bp.route('/tool-packages/distributions', methods=['GET'])
@login_required
def list_distributions():
    """查询工具包分发历史。"""
    limit = min(int(request.args.get('limit', 50)), 200)
    offset = int(request.args.get('offset', 0))
    package_id = request.args.get('package_id', type=int)

    where_clauses = ['1=1']
    params = []

    if not getattr(current_user, 'is_admin', False):
        where_clauses.append('user_id = ?')
        params.append(current_user.id)

    if package_id:
        where_clauses.append('package_id = ?')
        params.append(package_id)

    where_sql = ' AND '.join(where_clauses)
    rows = db.fetch_all(
        f'''
        SELECT d.*,
               p.name AS package_name,
               p.tool_type AS package_tool_type
        FROM tool_package_distributions d
        LEFT JOIN tool_packages p ON p.id = d.package_id
        WHERE {where_sql}
        ORDER BY d.created_at DESC
        LIMIT ? OFFSET ?
        ''',
        tuple(params + [limit, offset])
    )

    distributions = []
    for row in rows:
        item = dict(row)
        distributions.append(item)

    return jsonify({
        'ok': True,
        'distributions': distributions,
        'count': len(distributions),
    })


# ═══════════════════════════════════════════════════════════════════════════════
# Pod 能力检测 API
# ═══════════════════════════════════════════════════════════════════════════════

@task_bp.route('/detect-capability', methods=['POST'])
@login_required
def detect_pod_capability():
    """检测 Pod 能力（Java/Go/Python，Arthas 状态）"""
    data = request.get_json(force=True)
    cluster = data.get('cluster')
    namespace = data.get('namespace', 'default')
    pod = data.get('pod')
    container = data.get('container', '')
    if not cluster or not pod:
        return _error('cluster 和 pod 不能为空')

    result = {
        'has_java': False,
        'java_version': None,
        'has_arthas': False,
        'arthas_version': None,
        'has_exec': True,
        'capability_level': 'unknown',
    }

    try:
        cmd_parts = ['kubectl', 'exec', '-n', namespace, pod]
        if container:
            cmd_parts.extend(['-c', container])
        cmd_parts.extend(['--', 'java', '-version'])

        proc = subprocess.run(cmd_parts, capture_output=True, text=True, timeout=10)
        if proc.returncode == 0:
            result['has_java'] = True
            version_match = re.search(r'"(\d+\.\d+\.\d+)', proc.stderr or proc.stdout)
            if version_match:
                result['java_version'] = version_match.group(1)

            arthas_paths = ['/app/arthas/arthas-boot.jar', '/opt/arthas/arthas-boot.jar',
                           '/arthas/arthas-boot.jar', '/home/admin/arthas-boot.jar']
            for arthas_path in arthas_paths:
                check_cmd = cmd_parts[:-3] + ['--', 'ls', '-la', arthas_path]
                check_proc = subprocess.run(check_cmd, capture_output=True, text=True, timeout=5)
                if check_proc.returncode == 0 and 'arthas-boot.jar' in (check_proc.stdout or ''):
                    result['has_arthas'] = True
                    break
        elif 'exec' in (proc.stderr or '').lower() or 'forbidden' in (proc.stderr or '').lower():
            result['has_exec'] = False
    except subprocess.TimeoutExpired:
        result['has_exec'] = False
    except Exception as e:
        log.warning(f"能力检测失败: {e}")

    if result['has_java'] and result['has_arthas']:
        result['capability_level'] = 'pod+arthas'
    elif result['has_java']:
        result['capability_level'] = 'pod-only'
    elif result['has_exec']:
        result['capability_level'] = 'non-java'
    else:
        result['capability_level'] = 'no-exec'

    return jsonify(result)


# ═══════════════════════════════════════════════════════════════════════════════
# 单工具分发 API
# ═══════════════════════════════════════════════════════════════════════════════

@task_bp.route('/distribute', methods=['POST'])
@login_required
def distribute_single_tool():
    """分发单个工具到指定 Pod（前端 toolboxConfirmDistribute 调用）"""
    data = request.json or {}
    tool_id = data.get('tool_id')
    if not tool_id:
        return _error('缺少 tool_id')

    tool_row = db.fetch_one('SELECT * FROM tool_packages WHERE id = ?', (tool_id,))
    if not tool_row:
        return _error('工具不存在', 404)
    if tool_row.get('status') not in ('active', 'inactive'):
        return _error('工具状态不可分发')

    try:
        target = _validate_pod_target(data)
        install_path = _validate_tool_install_path(
            data.get('install_path') or tool_row.get('install_path') or _DEFAULT_ARTHAS_INSTALL_PATH
        )
    except ValueError as exc:
        return _error(str(exc))

    auth_err, auth_code = AuthorizationService.require_namespace_access(
        current_user, target['cluster_name'], target['namespace'])
    if auth_err:
        return _error(auth_err['error'], auth_code)
    dist_target = {
        'cluster_name': target['cluster_name'],
        'namespace': target['namespace'],
        'pod_name': target['pod_name'],
        'container_name': _target_container_name(target),
    }

    artifact_system = (data.get('artifact_system') or data.get('system') or '').strip().lower()
    artifact_id = data.get('artifact_id')
    try:
        result = tool_distribution_gateway.ensure_single(
            tool_row=tool_row,
            cluster=target['cluster_name'],
            namespace=target['namespace'],
            pod=target['pod_name'],
            container=_target_container_name(target),
            install_path=install_path,
            artifact_id=artifact_id,
            artifact_system=artifact_system,
            strategy='manual',
            actor=current_user,
        )
        if result.get('status') == 'failed':
            return _error(result.get('error_message') or '分发失败', 500)
        return jsonify({
            'ok': True,
            'package_id': result.get('package_id'),
            'artifact_id': result.get('artifact_id'),
            'target': result.get('target'),
            'install_path': result.get('install_path'),
            'local_sha256': result.get('local_sha256'),
            'pod_sha256': result.get('pod_sha256'),
            'pod_check_status': result.get('pod_check_status'),
            'sha256_match': result.get('sha256_match'),
            'status': result.get('status'),
            'duration_ms': result.get('duration_ms'),
            'distribution_id': result.get('distribution_id'),
            'artifact_system': artifact_system,
        })
    except Exception as e:
        _record_tool_distribution(tool_row, dist_target, install_path, 'failed', str(e), str(e), artifact_system, artifact_id=artifact_id)
        return _error(f'分发失败: {e}', 500)


# ═══════════════════════════════════════════════════════════════════════════════
# 批量分发 API
# ═══════════════════════════════════════════════════════════════════════════════

@task_bp.route('/batch-distribute', methods=['POST'])
@login_required
def batch_distribute():
    """批量分发工具到多个 Pod。

    支持三种目标描述（``target_type``）：
    - ``pods``（默认）：显式 Pod 列表 ``targets=[{cluster_name, namespace, pod_name, container_name}]``；
    - ``namespace``：``cluster_name`` + ``namespace``（可选 ``label_selector``）自动展开为 Pod 列表；
    - ``selector``：``cluster_name`` + ``label_selector`` 跨 Namespace 按标签筛选 Pod。

    返回结构统一为 ``results`` 数组，每项包含目标 Pod、状态、错误信息、``duration_ms``、
    ``distribution_id``、``artifact_id`` 与 ``sha256_match``。
    """
    data = request.get_json(force=True)
    tool_ids = data.get('tool_ids', [])
    targets_raw = data.get('targets', [])
    target_type = (data.get('target_type') or 'pods').strip().lower()
    requested_install_path = data.get('install_path')
    requested_artifact_system = (data.get('artifact_system') or data.get('system') or '').strip().lower()
    requested_artifact_id = data.get('artifact_id')
    strategy = (data.get('strategy') or 'auto_on_missing').strip().lower()

    if not tool_ids:
        return _error('请选择至少一个工具')
    if target_type == 'pods' and not targets_raw:
        return _error('请选择目标 Pod')

    # 加载工具行
    tool_rows: Dict[int, Dict[str, Any]] = {}
    for tool_id in tool_ids:
        try:
            tid = int(tool_id)
        except (TypeError, ValueError):
            continue
        tool_row = db.fetch_one('SELECT * FROM tool_packages WHERE id = ?', (tid,))
        if tool_row and tool_row.get('status') in ('active', 'inactive'):
            tool_rows[tid] = tool_row
    if not tool_rows:
        return _error('没有可分发工具（工具不存在或状态不可分发）', 404)

    # 展开目标
    try:
        if target_type == 'pods':
            expanded_targets = tool_distribution_gateway.expand_targets(
                target_type='pods',
                cluster='',
                pods=targets_raw,
                actor=current_user,
            )
        else:
            expanded_targets = tool_distribution_gateway.expand_targets(
                target_type=target_type,
                cluster=(data.get('cluster_name') or ''),
                namespace=(data.get('namespace') or ''),
                label_selector=(data.get('label_selector') or ''),
                actor=current_user,
            )
    except PermissionError as exc:
        return _error(str(exc), 403)
    except ValueError as exc:
        return _error(str(exc))

    if not expanded_targets:
        return _error('未解析到任何目标 Pod，请检查 Namespace 或标签选择器')

    # 通过网关统一分发（含幂等锁与 artifact_id 记录）
    raw_results = tool_distribution_gateway.distribute(
        tool_rows=tool_rows,
        targets=expanded_targets,
        artifact_id=requested_artifact_id,
        install_path=requested_install_path,
        artifact_system=requested_artifact_system,
        strategy=strategy,
        actor=current_user,
    )

    results = []
    for r in raw_results:
        t = r.get('target', {})
        results.append({
            'package_id': r.get('package_id'),
            'tool': r.get('package_name') or f"tool-{r.get('package_id')}",
            'artifact_id': r.get('artifact_id'),
            'cluster_name': t.get('cluster_name'),
            'namespace': t.get('namespace'),
            'pod': t.get('pod_name'),
            'container_name': t.get('container_name'),
            'install_path': r.get('install_path'),
            'status': r.get('status'),
            'sha256_match': r.get('sha256_match'),
            'distribution_id': r.get('distribution_id'),
            'duration_ms': r.get('duration_ms'),
            'error': r.get('error_message') or '',
        })

    success_count = sum(1 for r in results if r['status'] == 'success')
    failed_count = sum(1 for r in results if r['status'] == 'failed')
    skipped_count = sum(1 for r in results if r['status'] == 'skipped')

    return jsonify({
        'batch_id': f"batch-{datetime.now().strftime('%Y%m%d-%H%M%S')}",
        'target_type': target_type,
        'total': len(results),
        'expanded_pods': len(expanded_targets),
        'results': results,
        'summary': {
            'success': success_count,
            'failed': failed_count,
            'skipped': skipped_count,
        }
    })


@task_bp.route('/arthas/source-upload', methods=['POST'])
@login_required
def upload_arthas_source():
    file = request.files.get('file')
    if not file or not file.filename:
        return _error('请选择要上传的 Java 源码文件')
    try:
        filename = _validate_java_source_filename(file.filename)
        target = _validate_pod_target(request.form)
        source_dir = _validate_tool_install_path(request.form.get('source_dir') or '/tmp/arthas-sources')
    except ValueError as exc:
        return _error(str(exc))
    cluster = _get_cluster_config(target['cluster_name'])
    auth_err, auth_code = AuthorizationService.require_namespace_access(
        current_user, target['cluster_name'], target['namespace'])
    if auth_err:
        return _error(auth_err['error'], auth_code)
    tmp_dir = _TOOL_PACKAGE_ROOT / 'source_uploads'
    tmp_dir.mkdir(parents=True, exist_ok=True)
    local_path = tmp_dir / f'{uuid.uuid4().hex}-{filename}'
    file.save(str(local_path))
    from backend import KubectlExecutor
    runner = KubectlExecutor(kubeconfig=cluster.get('kubeconfig', ''), context=cluster.get('context', ''))
    pod_path = f"{source_dir.rstrip('/')}/{filename}"
    rc_mkdir, out_mkdir, err_mkdir = runner.exec_pod(
        target['namespace'], target['pod_name'], _target_container_name(target),
        f'mkdir -p {_safe_pod_path(source_dir)}', timeout=30
    )
    if rc_mkdir != 0:
        return _error(f'创建源码目录失败: {err_mkdir or out_mkdir}', 500)
    rc_cp, out_cp, err_cp = runner.cp_to_pod(
        target['namespace'], target['pod_name'], _target_container_name(target), str(local_path), pod_path
    )
    try:
        local_path.unlink()
    except Exception:
        pass
    if rc_cp != 0:
        return _error(f'上传源码到 Pod 失败: {err_cp or out_cp}', 500)
    return jsonify({
        'ok': True,
        'target': target,
        'source_path': pod_path,
        'next_steps': [
            f'jad --source-only <class> > {pod_path}',
            f'mc -d /tmp/arthas-classes {pod_path}',
            'retransform /tmp/arthas-classes/<package>/<Class>.class',
        ],
    })


@task_bp.route('/templates', methods=['GET'])
@login_required
def list_templates():
    rows = db.fetch_all('''
        SELECT t.*, p.name AS tool_package_name
        FROM script_templates t
        LEFT JOIN tool_packages p ON p.id = t.tool_package_id
        ORDER BY t.updated_at DESC, t.id DESC
    ''')
    return jsonify({'templates': [_row_to_template(row) for row in rows]})


@task_bp.route('/templates', methods=['POST'])
@login_required
def create_template():
    data = request.json or {}
    name = (data.get('name') or '').strip()
    runtime = _validate_runtime(data.get('runtime') or 'python')
    script_body = (data.get('script_body') or '').strip()
    if not name:
        return _error('模板名称不能为空')
    if not runtime:
        return _error('运行时仅支持 python / shell')
    if not script_body:
        return _error('脚本内容不能为空')

    template_id = db.insert('script_templates', {
        'name': name,
        'runtime': runtime,
        'script_body': script_body,
        'default_timeout': _normalize_timeout(data.get('default_timeout')),
        'description': (data.get('description') or '').strip(),
        'parameters_schema': _json_dumps(data.get('parameters_schema') or {}),
        'tool_package_id': data.get('tool_package_id'),
        'created_by': current_user.id,
    })
    return jsonify({'ok': True, 'id': template_id}), 201


@task_bp.route('/definitions', methods=['GET'])
@login_required
def list_definitions():
    rows = db.fetch_all('''
        SELECT d.*, t.name AS template_name
        FROM task_definitions d
        LEFT JOIN script_templates t ON t.id = d.template_id
        WHERE d.created_by = ?
        ORDER BY d.updated_at DESC, d.id DESC
    ''', (current_user.id,))
    return jsonify({'tasks': [_row_to_task(row) for row in rows]})


@task_bp.route('/definitions/<int:task_id>', methods=['GET'])
@login_required
def get_definition(task_id: int):
    row = db.fetch_one('''
        SELECT d.*, t.name AS template_name
        FROM task_definitions d
        LEFT JOIN script_templates t ON t.id = d.template_id
        WHERE d.id = ? AND d.created_by = ?
    ''', (task_id, current_user.id))
    if not row:
        return _error('任务不存在或无权限', 404)
    return jsonify({'ok': True, 'task': _row_to_task(row, include_script=True)})


def _validate_definition_pod_target(target_payload: Any) -> Dict[str, str]:
    target = _normalize_pod_target(target_payload)
    if not target['cluster_name']:
        raise ValueError('Pod 执行目标缺少集群')
    if not target['pod_name'] and not target['service_name']:
        raise ValueError('Pod 执行目标缺少 Pod 名称或 service_name')
    return target


def _is_governed_agent_mcp_draft(data: Dict[str, Any], execution_source: Optional[str]) -> bool:
    """Recognize the internal Agent draft shape; HTTP routes still reject MCP.

    This keeps the existing Agent bridge callable without making request-body
    fields a trust signal.  Actual MCP execution additionally requires the
    process-local ``governed_agent_execution`` ContextVar in preflight/execute.
    """
    if execution_source != 'mcp_tool':
        return False
    params = data.get('params') if isinstance(data.get('params'), dict) else {}
    snapshot = data.get('source_snapshot') if isinstance(data.get('source_snapshot'), dict) else {}
    if snapshot.get('source') != 'mcp_tool':
        snapshot = params.get('source_snapshot') if isinstance(params.get('source_snapshot'), dict) else {}
    registration_id = snapshot.get('registration_id') or params.get('registration_id')
    tool_name = snapshot.get('tool_name') or params.get('tool_name')
    source_id = str(
        data.get('source_id') or params.get('source_id') or snapshot.get('source_id') or ''
    ).strip()
    return (
        snapshot.get('source') == 'mcp_tool'
        and bool(registration_id)
        and tool_name in _TASK_CENTER_MCP_TOOLS
        and source_id == f'{registration_id}:{tool_name}'
    )


def _build_task_definition_payload(
    data: Dict[str, Any],
    user_id: Optional[int] = None,
) -> tuple[Optional[Dict[str, Any]], Any]:
    # Direct callers may still use _build_task_definition_payload(data).
    name = (data.get('name') or '').strip()
    execution_mode = _validate_execution_mode(data.get('execution_mode') or 'node')
    target_type = _normalize_target_type(data.get('target_type') or ('pod' if execution_mode == 'pod' else 'node'))
    runtime = _validate_runtime(data.get('runtime') or '') if data.get('runtime') else None
    template_id = _safe_int(data.get('template_id'))
    script_body = (data.get('script_body') or '').strip()
    tool_option = data.get('tool_option') if isinstance(data.get('tool_option'), dict) else {}
    execution_source = _normalize_execution_source(
        data.get('execution_source') or tool_option.get('source') or (
            'script_template' if template_id else 'inline_script'
        )
    )
    policy_denial = _draft_execution_policy_denial(
        data,
        trusted_agent_mcp=_is_governed_agent_mcp_draft(data, execution_source),
    )
    if policy_denial:
        return None, _error(policy_denial['message'], 410, reason_code=policy_denial['reason_code'])
    tool_package_id = _safe_int(data.get('tool_package_id') or tool_option.get('tool_package_id'))
    capability_id = _safe_int(data.get('capability_id') or tool_option.get('capability_id'))
    template_id = template_id or _safe_int(tool_option.get('template_id'))
    source_snapshot = data.get('source_snapshot') if isinstance(data.get('source_snapshot'), dict) else {}
    source_id = str(data.get('source_id') or tool_option.get('source_id') or source_snapshot.get('source_id') or '').strip()
    params_payload = data.get('params') or {}
    if not isinstance(params_payload, dict):
        params_payload = {}
    params_payload = dict(params_payload)
    source_revision_digest = str(
        data.get('source_revision_digest')
        or tool_option.get('source_revision_digest')
        or params_payload.get('source_revision_digest')
        or ''
    ).strip().lower()
    if source_revision_digest and (
        len(source_revision_digest) != 64
        or any(character not in '0123456789abcdef' for character in source_revision_digest)
    ):
        return None, _error('source revision digest is invalid')
    tool_params = data.get('tool_params') or tool_option.get('params') or params_payload.get('tool_params') or {}
    if not isinstance(tool_params, dict):
        tool_params = {}
    rendered_tool_command = ''

    if not name:
        return None, _error('任务名称不能为空')
    if not execution_mode:
        return None, _error('执行位置仅支持 node / pod')
    if not execution_source:
        return None, _error('unsupported execution_source')
    draft_task = {'params_json': _json_dumps({'agent_context': params_payload.get('agent_context') or {}})}
    if user_id is None:
        try:
            user_id = int(current_user.id)
        except Exception:
            return None, _error('任务所属用户无效')
    try:
        actor = _source_actor(user_id, task=draft_task)
    except (ValueError, PermissionError) as exc:
        return None, _error(str(exc), 403)
    if execution_mode == 'node' and not actor.is_admin:
        return None, _error('Node 本机执行仅限管理员', 403)

    try:
        target = _validate_definition_pod_target(data.get('target') or {}) if execution_mode == 'pod' else {}
        if execution_mode == 'pod':
            if getattr(actor, 'is_proactive', False):
                try:
                    _authorize_proactive_target(target, user_id, draft_task)
                except PermissionError as exc:
                    return None, _error(str(exc), 403)
            else:
                auth_err, auth_code = AuthorizationService.require_namespace_access(
                    actor, target['cluster_name'], target['namespace'])
                if auth_err:
                    return None, _error(auth_err['error'], auth_code)
    except ValueError as exc:
        return None, _error(str(exc))

    resolved_source = None
    if execution_source != 'inline_script':
        try:
            resolved_source = _resolve_authoritative_task_source(
                {
                    'execution_source': execution_source,
                    'tool_package_id': tool_package_id,
                    'capability_id': capability_id,
                    'template_id': template_id,
                    'source_id': source_id,
                    'source_snapshot': source_snapshot,
                    'tool_params': tool_params,
                    'target': target,
                    'source_revision_digest': source_revision_digest,
                },
                user_id=user_id,
                task=draft_task,
                require_digest=False,
                require_execution_adapter=False,
            )
            source_revision_digest = resolved_source['source_revision_digest']
        except _TaskSourceError as exc:
            status_code = 409 if exc.reason_code.startswith('source_revision_') else 403
            return None, _error(str(exc), status_code)

    try:
        if execution_source == 'tool_package':
            package = _row_to_tool_package(resolved_source['definition'])
            unavailable_reason = _tool_package_task_source_unavailable_reason(
                package,
                allow_metadata_only=actor.is_admin,
            )
            if unavailable_reason:
                return None, _error(unavailable_reason, 403)
            source_snapshot = _tool_package_source_snapshot(package)
            parameters_schema = (
                source_snapshot.get('parameters_schema')
                if isinstance(source_snapshot.get('parameters_schema'), dict)
                else _tool_package_parameters_schema(package)
            )
            tool_params = _normalize_tool_params_with_schema(tool_params, parameters_schema)
            launch_command = _validate_tool_launch_command(package.get('launch_command'))
            if launch_command:
                rendered_tool_command = _render_tool_launch_command(launch_command, tool_params)
            else:
                rendered_tool_command = (
                    source_snapshot.get('executable_path')
                    or source_snapshot.get('install_path')
                    or package.get('install_path')
                    or ''
                )
            # A tool package is an authoritative executable source.  Caller
            # script/template fields must never override its deterministic script.
            script_body = _build_tool_package_script(package, tool_params)
            template_id = None
            runtime = 'shell'
        elif execution_source == 'script_template':
            template_id = resolved_source['template_id']
        elif execution_source == 'diagnosis_capability':
            capability = resolved_source['definition']
            capability_id = resolved_source['capability_id']
            source_snapshot = _capability_source_snapshot(capability)
            runtime = runtime or 'shell'
        elif execution_source == 'mcp_tool':
            definition = resolved_source['definition']
            source_id = resolved_source['source_id']
            source_snapshot = _mcp_source_snapshot(definition)
            tool_params = resolved_source['tool_params']
            runtime = 'shell'
    except ValueError as exc:
        return None, _error(str(exc))

    if template_id:
        template = (
            resolved_source['definition']
            if execution_source == 'script_template' and resolved_source
            else _get_template(int(template_id))
        )
        if not template:
            return None, _error('脚本模板不存在', 404)
        runtime = runtime or _validate_runtime(template.get('runtime'))
        if execution_source == 'script_template':
            source_snapshot = _template_source_snapshot(template)
        if not tool_package_id:
            tool_package_id = _safe_int(template.get('tool_package_id'))
        if not capability_id:
            capability_id = _safe_int(template.get('capability_id'))

    if execution_source not in {'mcp_tool', 'diagnosis_capability'} and not template_id and not script_body:
        return None, _error('script_body or template_id is required')
    if not runtime:
        return None, _error('运行时仅支持 python / shell')

    params_payload.update({
        'execution_source': execution_source,
        'source_id': source_id,
        'registration_id': resolved_source.get('registration_id') if execution_source == 'mcp_tool' and resolved_source else None,
        'tool_name': resolved_source.get('tool_name') if execution_source == 'mcp_tool' and resolved_source else None,
        'tool_package_id': tool_package_id,
        'capability_id': capability_id,
        'template_id': _safe_int(template_id),
        'source_snapshot': source_snapshot or {},
        'tool_params': tool_params or params_payload.get('tool_params') or {},
        'rendered_tool_command': rendered_tool_command or params_payload.get('rendered_tool_command') or '',
        'source_revision_digest': source_revision_digest,
    })

    task_payload = {
        'name': name,
        'execution_mode': execution_mode,
        'execution_source': execution_source,
        'tool_package_id': tool_package_id or None,
        'tool_artifact_id': _safe_int(data.get('tool_artifact_id') or (source_snapshot or {}).get('artifact_id') or tool_option.get('tool_artifact_id')) or None,
        'capability_id': capability_id or None,
        'template_id': _safe_int(template_id) or None,
        'runtime': runtime,
        'script_body': script_body,
        'timeout_seconds': _normalize_timeout(data.get('timeout_seconds')),
        'params_json': _json_dumps(params_payload),
        'source_snapshot_json': _json_dumps(source_snapshot or {}),
        'target_type': target_type,
        'target_json': _json_dumps(target),
        'status': 'active',
    }
    return task_payload, None


@task_bp.route('/definitions', methods=['POST'])
@login_required
def create_definition():
    data = request.json or {}
    try:
        _require_draft_execution_policy(data)
    except EntrySafetyDenied as exc:
        return _error(str(exc), exc.status_code, reason_code=exc.reason_code)
    payload, error_response = _build_task_definition_payload(data, user_id=current_user.id)
    if error_response:
        return error_response
    payload['created_by'] = current_user.id
    task_id = db.insert('task_definitions', payload)
    return jsonify({'ok': True, 'id': task_id}), 201


@task_bp.route('/definitions/<int:task_id>', methods=['PUT'])
@login_required
def update_definition(task_id: int):
    row = db.fetch_one(
        'SELECT * FROM task_definitions WHERE id = ? AND created_by = ?',
        (task_id, current_user.id)
    )
    if not row:
        return _error('任务不存在或无权限', 404)
    data = request.json or {}
    try:
        _require_draft_execution_policy(data)
    except EntrySafetyDenied as exc:
        return _error(str(exc), exc.status_code, reason_code=exc.reason_code)
    payload, error_response = _build_task_definition_payload(data, user_id=current_user.id)
    if error_response:
        return error_response
    payload['updated_at'] = _now_text()
    db.update('task_definitions', payload, 'id = ?', (task_id,))
    row = db.fetch_one('SELECT * FROM task_definitions WHERE id = ?', (task_id,))
    return jsonify({'ok': True, 'id': task_id, 'task': _row_to_task(row)})


@task_bp.route('/definitions/preflight', methods=['POST'])
@login_required
def preflight_definition_draft():
    """对尚未保存的任务定义做预检；不创建 task_definitions，也不创建 task_logs。"""
    data = request.get_json(force=True, silent=True) or {}
    params_payload = data.get('params') if isinstance(data.get('params'), dict) else {}
    params_payload.update({
        'execution_source': data.get('execution_source') or params_payload.get('execution_source') or 'inline_script',
        'source_id': data.get('source_id') or params_payload.get('source_id') or '',
        'registration_id': _safe_int(data.get('registration_id') or params_payload.get('registration_id')),
        'tool_name': data.get('tool_name') or params_payload.get('tool_name') or '',
        'tool_package_id': _safe_int(data.get('tool_package_id') or params_payload.get('tool_package_id')),
        'capability_id': _safe_int(data.get('capability_id') or params_payload.get('capability_id')),
        'template_id': _safe_int(data.get('template_id') or params_payload.get('template_id')),
        'source_snapshot': data.get('source_snapshot') or params_payload.get('source_snapshot') or {},
        'tool_params': data.get('tool_params') or params_payload.get('tool_params') or {},
        'source_revision_digest': data.get('source_revision_digest') or params_payload.get('source_revision_digest') or '',
    })
    task = {
        'id': None,
        'name': data.get('name') or 'draft',
        'execution_mode': data.get('execution_mode') or 'node',
        'runtime': data.get('runtime') or 'shell',
        'target_json': _json_dumps(data.get('target') or {}),
        'params_json': _json_dumps(params_payload),
        'timeout_seconds': _normalize_timeout(data.get('timeout_seconds')),
    }
    try:
        preflight = _preflight_task_definition(task, current_user.id)
    except ValueError as exc:
        return _error(str(exc))
    return _preflight_response(preflight)


@task_bp.route('/definitions/<int:task_id>/preflight', methods=['GET', 'POST'])
@login_required
def preflight_definition(task_id: int):
    task = db.fetch_one('SELECT * FROM task_definitions WHERE id = ? AND created_by = ?', (task_id, current_user.id))
    if not task:
        return _error('任务不存在或无权限', 404)
    try:
        preflight = _preflight_task_definition(task, current_user.id)
    except ValueError as exc:
        return _error(str(exc))
    return _preflight_response(preflight)


@task_bp.route('/definitions/<int:task_id>/run', methods=['POST'])
@task_bp.route('/definitions/<int:task_id>/execute', methods=['POST'])
@login_required
def run_definition(task_id: int):
    task = db.fetch_one('SELECT * FROM task_definitions WHERE id = ? AND created_by = ?', (task_id, current_user.id))
    if not task:
        return _error('任务不存在或无权限', 404)
    if task.get('status') != 'active':
        return _error('任务不是 active 状态，不能执行')
    if not _validate_execution_mode(task.get('execution_mode') or 'node'):
        return _error('执行位置仅支持 node / pod')

    preflight = _preflight_task_definition(task, current_user.id)
    if not preflight.get('can_run'):
        return _error(
            preflight.get('message') or '任务预检未通过，不能执行',
            int(preflight.get('http_status', 409) or 409),
            reason_code=preflight.get('reason_code'),
            preflight=preflight,
        )

    run = _execute_task_definition(task, current_user.id)
    return jsonify({'ok': True, 'run': _row_to_run(run, include_logs=True)})


@task_bp.route('/definitions/<int:task_id>', methods=['DELETE'])
@login_required
def delete_definition(task_id: int):
    """删除任务定义，关联调度会级联删除。"""
    row = db.fetch_one(
        'SELECT * FROM task_definitions WHERE id = ? AND created_by = ?',
        (task_id, current_user.id)
    )
    if not row:
        return _error('任务不存在或无权限', 404)
    db.execute('DELETE FROM task_definitions WHERE id = ?', (task_id,))
    return jsonify({'ok': True})


@task_bp.route('/runs', methods=['GET'])
@login_required
def list_runs():
    limit = min(int(request.args.get('limit', 50)), 200)
    offset = int(request.args.get('offset', 0))
    total = db.fetch_one(
        "SELECT COUNT(*) AS cnt FROM task_logs WHERE user_id = ? AND task_id IS NOT NULL",
        (current_user.id,)
    )
    rows = db.fetch_all('''
        SELECT r.*, d.name AS task_name
        FROM task_logs r
        LEFT JOIN task_definitions d ON d.id = r.task_id
        WHERE r.user_id = ? AND r.task_id IS NOT NULL
        ORDER BY r.created_at DESC
        LIMIT ? OFFSET ?
    ''', (current_user.id, limit, offset))
    return jsonify({
        'runs': [_row_to_run(row) for row in rows],
        'total': total['cnt'] if total else 0,
        'limit': limit,
        'offset': offset,
    })


@task_bp.route('/runs/<run_id>/logs', methods=['GET'])
@login_required
def get_run_logs(run_id: str):
    """查询执行记录详情。"""
    row = db.fetch_one('''
        SELECT t.*, d.name AS task_name, c.name AS capability_name, c.category AS capability_category
        FROM task_logs t
        LEFT JOIN task_definitions d ON d.id = t.task_id
        LEFT JOIN diagnosis_capabilities c ON c.id = t.capability_id
        WHERE t.id = ? AND t.user_id = ?
    ''', (run_id, current_user.id))
    if not row:
        return _error('执行记录不存在或无权限', 404)
    item = _row_to_run(row, include_logs=True)
    item['task_name'] = item.get('task_name') or item.get('capability_name') or '即时诊断'
    item['error'] = item.get('error_message') or item.get('error') or ''
    return jsonify({'run': item})


@task_bp.route('/runs/<run_id>/logs/download', methods=['GET'])
@login_required
def download_run_log(run_id: str):
    row = _get_run_for_current_user(run_id)
    if not row:
        return _error('执行记录不存在或无权限', 404)
    log_path = row.get('log_path')
    if not log_path:
        return _error('执行日志不存在或已清理', 404)
    try:
        resolved = _run_log_store().resolve_log_path(log_path)
    except ValueError:
        return _error('执行日志路径无效', 404)
    if not resolved.is_file():
        return _error('执行日志不存在或已清理', 404)
    AuditService.log_file_downloaded(current_user.id, resolved.name)
    return send_file(
        str(resolved),
        as_attachment=True,
        download_name=f'{_safe_run_id(run_id)}-execution.log',
        mimetype='text/plain; charset=utf-8',
    )


@task_bp.route('/runs/<run_id>/evidence/redrive', methods=['POST'])
@login_required
def redrive_run_evidence(run_id: str):
    if not _is_admin_user():
        return _error('仅管理员可重驱证据投递', 403)
    body = request.get_json(silent=True) or {}
    reason = body.get('reason') if isinstance(body, dict) else ''
    if not isinstance(reason, str) or not reason.strip():
        return _error('证据投递重驱原因不能为空', 400)
    from services.agent_harness.evidence_delivery import get_evidence_delivery_service

    try:
        delivery = get_evidence_delivery_service(db).redrive(
            _safe_run_id(run_id), operator_id=current_user.id, reason=reason,
        )
    except LookupError:
        return _error('执行记录不存在', 404)
    except ValueError as exc:
        return _error(str(exc), 400)
    return jsonify({'ok': True, 'run_id': run_id, 'delivery': delivery})


@task_bp.route('/runs/<run_id>/artifacts', methods=['GET'])
@login_required
def list_run_artifacts(run_id: str):
    """列出任务运行产物。"""
    row = _get_run_for_current_user(run_id)
    if not row:
        return _error('执行记录不存在或无权限', 404)
    artifacts = _run_artifacts_with_local_backfill(row, run_id)
    return jsonify({
        'ok': True,
        'run_id': run_id,
        'artifacts': artifacts,
        'total': len(artifacts),
    })


@task_bp.route('/runs/<run_id>/artifacts/<artifact_id>/download', methods=['GET'])
@login_required
def download_run_artifact(run_id: str, artifact_id: str):
    """下载任务运行产物。"""
    row = _get_run_for_current_user(run_id)
    if not row:
        return _error('执行记录不存在或无权限', 404)
    artifacts = _run_artifacts_with_local_backfill(row, run_id)
    artifact = next((item for item in artifacts if str(item.get('id')) == str(artifact_id)), None)
    if not artifact:
        return _error('产物不存在', 404)
    local_path = _artifact_local_path_for_download(run_id, artifact)
    if not local_path:
        return _error('产物文件不存在或已清理', 404)
    download_name = Path(artifact.get('name') or local_path.name).name
    AuditService.log_file_downloaded(current_user.id, download_name)
    return send_file(
        str(local_path),
        as_attachment=True,
        download_name=download_name,
        mimetype=artifact.get('content_type') or None,
    )


@task_bp.route('/runs/<run_id>/promote-case', methods=['POST'])
@login_required
def promote_run_case(run_id: str):
    """将成功任务 run 沉淀为诊断案例和可选服务记忆候选。

    P0 不新增字段、不新增服务记忆物理表：
    - 证据索引写入 diagnosis_cases.symptoms 的 JSON 结构；
    - run_id 追溯同时写入 case_matches.execution_id；
    - 服务记忆只追加到 data/memory/.../CANDIDATES.md。
    """
    row = db.fetch_one('''
        SELECT t.*, d.name AS task_name
        FROM task_logs t
        LEFT JOIN task_definitions d ON d.id = t.task_id
        WHERE t.id = ? AND t.user_id = ?
    ''', (run_id, current_user.id))
    if not row:
        return _error('执行记录不存在或无权限', 404)

    run = _row_to_run(row, include_logs=True)
    if run.get('status') != 'success':
        return _error('只有成功执行的 run 才能沉淀为案例/记忆', 400)

    data = request.json or {}
    title = (data.get('title') or data.get('case_title') or '').strip()
    if not title:
        source_name = (run.get('source_snapshot') or {}).get('name') or run.get('task_name') or run_id
        title = f'{source_name} 诊断案例'

    conclusion = (data.get('conclusion') or data.get('root_cause') or '').strip()
    if not conclusion:
        result = run.get('result') or {}
        summary = result.get('summary', {}) if isinstance(result, dict) else {}
        stdout = (run.get('stdout') or summary.get('stdout') or '').strip()
        conclusion = stdout[:500] if stdout else '由任务中心成功运行沉淀，结论待人工补充。'

    tags = data.get('tags') or []
    if isinstance(tags, str):
        tags = [item.strip() for item in re.split(r'[,，\s]+', tags) if item.strip()]
    if not isinstance(tags, list):
        tags = []
    tags = [str(item).strip() for item in tags if str(item or '').strip()]

    severity = (data.get('severity') or 'medium').strip().lower()
    if severity not in ('low', 'medium', 'high', 'critical'):
        return _error(f'Invalid severity: {severity}')

    evidence = _case_evidence_payload(run, data)
    write_memory = bool(data.get('write_memory_candidate') or data.get('write_service_memory_candidate'))
    if write_memory and not (evidence.get('service_key') or {}).get('service_name'):
        return _error('写入服务记忆候选需要 service_name')

    description = (data.get('description') or '').strip()
    if not description:
        description = (
            '由任务中心成功 run 沉淀的诊断案例。'
            f" evidence_run_ids_json={_json_dumps(evidence.get('evidence_run_ids_json') or [])}"
        )

    now = _now_text()
    case_id = db.insert('diagnosis_cases', {
        'title': title,
        'description': description,
        'symptoms': _json_dumps(evidence),
        'root_cause': conclusion,
        'solution': (data.get('solution') or '').strip(),
        'capability_id': str(run.get('capability_id') or ''),
        'tags': _json_dumps(tags),
        'severity': severity,
        'status': 'draft',
        'match_count': 0,
        'created_by': current_user.id,
        'created_at': now,
        'updated_at': now,
    })

    db.insert('case_matches', {
        'case_id': case_id,
        'execution_id': run_id,
        'match_score': 1.0,
        'matched_at': now,
    })

    memory_path = ''
    if write_memory:
        memory_path = _append_memory_candidate(case_id, title, conclusion, evidence, tags)

    AuditService.log_event(
        current_user.id, 'task_run_promoted_case', 'task_log',
        run_id, f'Promoted task run to diagnosis case: {case_id}'
    )

    return jsonify({
        'ok': True,
        'diagnosis_case_id': case_id,
        'evidence_run_ids_json': evidence.get('evidence_run_ids_json') or [],
        'evidence_case_ids_json': evidence.get('evidence_case_ids_json') or [],
        'memory_path': memory_path,
    }), 201


@task_bp.route('/runs/<run_id>/cancel', methods=['POST'])
@login_required
def cancel_task_run(run_id: str):
    """取消诊断/任务执行记录。

    P0 阶段先做状态取消：running/pending -> cancelled。
    后续可接入 DiagnosisExecutorPool 的主动中断能力。
    """
    row = db.fetch_one('SELECT * FROM task_logs WHERE id = ?', (run_id,))
    if not row:
        return _error('执行记录不存在', 404)
    if row.get('user_id') != current_user.id and not getattr(current_user, 'is_admin', False):
        return _error('无权取消该执行记录', 403)
    if row.get('status') not in ('pending', 'running'):
        return _error('当前状态不可取消', 400)

    payload = _json_loads(row.get('result_json'), {})
    if not isinstance(payload, dict):
        payload = {}
    payload['cancelled_by'] = current_user.id
    payload['cancel_reason'] = '用户取消执行'
    record, transitioned = _commit_terminal_task_log(run_id, {
        'status': 'cancelled',
        'finished_at': _now_text(),
        'error_message': '用户取消执行',
    }, payload)
    if transitioned:
        _deliver_task_run_evidence(run_id)

    # 通知 DiagnosisExecutorPool 设置取消信号（加速场景方案步骤中断）
    try:
        from backend.core.diagnosis_executor_pool import get_diagnosis_executor_pool
        pool = get_diagnosis_executor_pool()
        pool.cancel_execution(run_id)
    except Exception:
        pass  # 任务可能不在 pool 中（如手动任务），忽略错误

    return jsonify({'ok': True, 'run_id': run_id, 'status': 'cancelled'})


@task_bp.route('/diagnosis/history', methods=['GET'])
@login_required
def diagnosis_history():
    """查询诊断执行历史（仅 diagnosis 类型记录）。"""
    limit = min(int(request.args.get('limit', 50)), 200)
    offset = int(request.args.get('offset', 0))
    status_filter = request.args.get('status', '').strip()

    where_sql = "t.execution_type = 'diagnosis'"
    params = []
    if not getattr(current_user, 'is_admin', False):
        where_sql += ' AND t.user_id = ?'
        params.append(current_user.id)
    if status_filter:
        where_sql += ' AND t.status = ?'
        params.append(status_filter)

    total = db.fetch_one(
        f'SELECT COUNT(*) AS cnt FROM task_logs t WHERE {where_sql}',
        tuple(params)
    )

    rows = db.fetch_all(f'''
        SELECT
            t.id,
            t.capability_id,
            t.user_id,
            t.execution_mode,
            t.execution_type,
            t.target_json,
            t.params_json,
            t.status,
            t.result_json,
            t.error_message,
            t.duration_ms,
            t.started_at,
            t.finished_at,
            t.created_at,
            c.name AS capability_name,
            c.category AS capability_category,
            c.level AS capability_level,
            c.risk_level AS risk_level
        FROM task_logs t
        LEFT JOIN diagnosis_capabilities c ON c.id = t.capability_id
        WHERE {where_sql}
        ORDER BY COALESCE(t.started_at, t.created_at) DESC
        LIMIT ? OFFSET ?
    ''', tuple(params + [limit, offset]))

    history = []
    for row in rows:
        item = dict(row)
        item['target'] = _json_loads(item.pop('target_json', None), {})
        item['params'] = _json_loads(item.pop('params_json', None), {})
        item['result'] = _json_loads(item.pop('result_json', None), None)
        history.append(item)

    return jsonify({
        'ok': True,
        'history': history,
        'count': len(history),
        'total': total['cnt'] if total else 0,
        'limit': limit,
        'offset': offset,
    })


# ─────────────────────────────────────────────────────────────
# 调度路由
# ─────────────────────────────────────────────────────────────

@task_bp.route('/schedules', methods=['GET'])
@login_required
def list_schedules():
    rows = db.fetch_all('''
        SELECT s.*, d.name AS task_name
        FROM task_schedules s
        LEFT JOIN task_definitions d ON d.id = s.task_id
        WHERE s.user_id = ?
        ORDER BY s.updated_at DESC, s.id DESC
    ''', (current_user.id,))
    return jsonify({'schedules': [_row_to_schedule(row) for row in rows]})


@task_bp.route('/schedules', methods=['POST'])
@login_required
def create_schedule():
    data = request.json or {}
    task_id = data.get('task_id')
    name = (data.get('name') or '').strip()
    interval_seconds = _normalize_schedule_interval(data.get('interval_seconds') or 3600)

    if not task_id:
        return _error('task_id 不能为空')
    if not name:
        return _error('调度名称不能为空')

    task = db.fetch_one(
        'SELECT * FROM task_definitions WHERE id = ? AND created_by = ? AND status = ?',
        (int(task_id), current_user.id, 'active')
    )
    if not task:
        return _error('任务不存在、无权限或已停用', 404)
    policy_denial = _task_execution_policy_denial(task)
    if policy_denial:
        return _error(policy_denial['message'], 410, reason_code=policy_denial['reason_code'])

    now = _now_text()
    next_run_at = _compute_next_run_at(interval_seconds, now)
    schedule_config = data.get('schedule_config') or {}

    schedule_id = db.insert('task_schedules', {
        'task_id': int(task_id),
        'user_id': current_user.id,
        'name': name,
        'schedule_type': 'interval',
        'interval_seconds': interval_seconds,
        'schedule_config_json': _json_dumps(schedule_config),
        'status': 'active',
        'next_run_at': next_run_at,
    })
    row = db.fetch_one('SELECT * FROM task_schedules WHERE id = ?', (schedule_id,))
    return jsonify({'ok': True, 'schedule': _row_to_schedule(row)}), 201


@task_bp.route('/schedules/<int:schedule_id>', methods=['PUT'])
@login_required
def update_schedule(schedule_id: int):
    """暂停 / 恢复调度，或修改 interval / name。"""
    row = db.fetch_one(
        'SELECT * FROM task_schedules WHERE id = ? AND user_id = ?',
        (schedule_id, current_user.id)
    )
    if not row:
        return _error('调度不存在或无权限', 404)

    data = request.json or {}
    updates: Dict[str, Any] = {'updated_at': _now_text()}

    if 'status' in data:
        new_status = (data['status'] or '').strip().lower()
        if new_status not in ('active', 'paused'):
            return _error('status 只能是 active 或 paused')
        updates['status'] = new_status
        # 恢复 active 时重新计算 next_run_at
        if new_status == 'active':
            updates['next_run_at'] = _compute_next_run_at(
                data.get('interval_seconds') or row['interval_seconds']
            )

    if 'name' in data:
        name = (data['name'] or '').strip()
        if not name:
            return _error('调度名称不能为空')
        updates['name'] = name

    if 'interval_seconds' in data:
        updates['interval_seconds'] = _normalize_schedule_interval(data['interval_seconds'])
        if updates.get('status', row['status']) == 'active':
            updates['next_run_at'] = _compute_next_run_at(updates['interval_seconds'])

    if updates.get('status', row['status']) == 'active':
        task = db.fetch_one(
            'SELECT * FROM task_definitions WHERE id = ? AND created_by = ? AND status = ?',
            (row['task_id'], current_user.id, 'active'),
        )
        if not task:
            return _error('任务不存在、无权限或已停用', 404)
        policy_denial = _task_execution_policy_denial(task)
        if policy_denial:
            return _error(policy_denial['message'], 410, reason_code=policy_denial['reason_code'])

    db.update('task_schedules', updates, 'id = ?', (schedule_id,))
    row = db.fetch_one('SELECT * FROM task_schedules WHERE id = ?', (schedule_id,))
    return jsonify({'ok': True, 'schedule': _row_to_schedule(row)})


@task_bp.route('/schedules/<int:schedule_id>', methods=['DELETE'])
@login_required
def delete_schedule(schedule_id: int):
    row = db.fetch_one(
        'SELECT id FROM task_schedules WHERE id = ? AND user_id = ?',
        (schedule_id, current_user.id)
    )
    if not row:
        return _error('调度不存在或无权限', 404)
    db.execute('DELETE FROM task_schedules WHERE id = ?', (schedule_id,))
    return jsonify({'ok': True})


# ─────────────────────────────────────────────────────────────
# 后台调度器
# ─────────────────────────────────────────────────────────────

_sched_log = logging.getLogger('task_scheduler')


def _run_due_schedules_once() -> int:
    """执行所有到期的调度任务，返回本次执行的数量。"""
    now = _now_text()
    schedules = db.fetch_all(
        "SELECT * FROM task_schedules WHERE status = 'active' AND next_run_at <= ?",
        (now,)
    )
    count = 0
    for schedule in schedules:
        task = db.fetch_one(
            "SELECT * FROM task_definitions WHERE id = ? AND status = 'active'",
            (schedule['task_id'],)
        )
        if not task:
            _sched_log.warning('调度 %s: 任务 %s 不存在或已停用，跳过', schedule['id'], schedule['task_id'])
            continue

        user_id = schedule.get('user_id') or task.get('created_by') or 0
        _sched_log.info('调度 %s 触发: task=%s user=%s', schedule['id'], task['id'], user_id)
        policy_denial = _task_execution_policy_denial(task)
        if policy_denial:
            # Safety denials advance the schedule but never prepare a runner or
            # create a failed task_log/evidence record.
            preflight = {'can_run': False, **policy_denial}
        else:
            try:
                prepared_task = _prepare_task_for_execution(task, user_id)
                preflight = _preflight_task_definition(prepared_task, user_id)
            except (PermissionError, ValueError) as exc:
                _sched_log.warning('调度 %s 预检异常，跳过执行: %s', schedule['id'], exc)
            except Exception as exc:
                _sched_log.error('调度 %s 预检异常: %s', schedule['id'], exc)
                _create_failed_task_log(task.get('id'), user_id, 'scheduled', str(exc))
            else:
                if not preflight.get('can_run'):
                    _sched_log.warning(
                        '调度 %s 预检未通过，跳过执行: %s',
                        schedule['id'],
                        preflight.get('message') or preflight.get('status') or 'unknown',
                    )
                else:
                    try:
                        _execute_task_definition(prepared_task, user_id, execution_mode='scheduled')
                    except Exception as exc:
                        _sched_log.error('调度 %s 执行异常: %s', schedule['id'], exc)
                        _create_failed_task_log(task.get('id'), user_id, 'scheduled', str(exc))

        next_run = _compute_next_run_at(schedule['interval_seconds'])
        db.update('task_schedules', {
            'last_run_at': now,
            'next_run_at': next_run,
            'updated_at': _now_text(),
        }, 'id = ?', (schedule['id'],))
        count += 1
    return count


def _scheduler_loop():
    global _scheduler_last_success
    failed = False
    _sched_log.info('任务调度器启动，轮询间隔 %ss', _SCHEDULER_POLL_SECONDS)
    while True:
        try:
            fired = _run_due_schedules_once()
            _scheduler_last_success = time.monotonic()
            if failed:
                _sched_log.info('调度轮询已恢复')
                failed = False
            if fired:
                _sched_log.info('本轮触发 %s 个调度', fired)
        except Exception as exc:
            if not failed:
                _sched_log.error('调度轮询异常: %s', exc)
                failed = True
        time.sleep(_SCHEDULER_POLL_SECONDS)


def start_task_scheduler():
    """启动后台调度线程（幂等，多次调用无副作用）。"""
    global _SCHEDULER_STARTED, _scheduler_thread, _scheduler_last_success
    with _SCHEDULER_LOCK:
        if _SCHEDULER_STARTED:
            return
        # Enable WAL once before the first poll and recovery race for a fresh database.
        with db.connection() as connection:
            if connection.execute("PRAGMA journal_mode").fetchone()[0].lower() != "wal":
                raise RuntimeError("database_wal_unavailable")
        _recovery_finished.clear()
        thread = threading.Thread(
            target=_scheduler_loop,
            name='task-scheduler',
            daemon=True,
        )
        _scheduler_thread = thread
        _scheduler_last_success = time.monotonic()  # First poll grace period.
        thread.start()
        _SCHEDULER_STARTED = True
        _sched_log.info('任务调度线程已启动 (daemon=True)')
        recovery_thread = threading.Thread(
            target=_reconcile_profiler_runs_on_startup,
            name='profiler-completion-recovery',
            daemon=True,
        )
        recovery_thread.start()


def _reconcile_profiler_runs_on_startup() -> None:
    global _recovery_problem
    try:
        for delay in (0, 1, 3):
            if delay:
                time.sleep(delay)
            try:
                result = reconcile_profiler_runs()
            except Exception:
                _recovery_problem = 'sampling_recovery_failed'
                if delay == 3:
                    _sched_log.exception('启动时采样任务核对失败')
                continue
            _recovery_problem = 'sampling_recovery_failed' if result['failed'] else None
            if not _recovery_problem:
                return
    finally:
        _recovery_finished.set()


# ═══════════════════════════════════════════════════════════════════════════════
# 即时诊断执行 API
# ═══════════════════════════════════════════════════════════════════════════════

def _build_connection_snapshot(connection_row: Dict[str, Any]) -> Dict[str, Any]:
    return {
        'id': connection_row.get('id'),
        'cluster_name': connection_row.get('cluster_name'),
        'namespace': connection_row.get('namespace'),
        'pod_name': connection_row.get('pod_name'),
        'container_name': connection_row.get('container_name'),
        'level': connection_row.get('level'),
        'status': connection_row.get('status'),
        'local_port': connection_row.get('local_port'),
        'java_pid': connection_row.get('java_pid'),
        'arthas_version': connection_row.get('arthas_version'),
        'owner_user_id': connection_row.get('owner_user_id'),
        'captured_at': _now_text(),
    }


def _build_capability_snapshot(capability: Dict[str, Any], extension: Dict[str, Any]) -> Dict[str, Any]:
    snapshot = dict(capability)
    snapshot['extension'] = extension or {}
    return snapshot


def _resolve_rendered_command(capability: Dict[str, Any], extension: Dict[str, Any], params: Dict[str, Any], step_outputs: Optional[Dict[str, Any]] = None) -> str:
    category = capability.get('category')
    if category in ('quick', 'tool'):
        template = (extension or {}).get('template', {})
        command_template = template.get('arthas_command') or capability.get('arthas_command', '')
        return build_command(command_template, params, step_outputs or {})
    if category == 'scenario':
        commands = []
        for step in (extension or {}).get('steps', []):
            commands.append({
                'step_order': step.get('step_order'),
                'command': build_command(step.get('command', ''), params, step_outputs or {}),
            })
        return _json_dumps(commands)
    return ''


def _create_task_log_for_diagnosis(
    run_id: str,
    capability: Dict[str, Any],
    extension: Dict[str, Any],
    connection: Dict[str, Any],
    params: Dict[str, Any],
    user_id: int,
    rendered_command: str,
) -> None:
    log_path = _run_log_store().write_execution_log(run_id, command=rendered_command)
    stored_params = dict(params)
    stored_params['rendered_command'] = rendered_command
    db.insert('task_logs', {
        'id': run_id,
        'task_id': None,
        'capability_id': capability.get('id'),
        'user_id': user_id,
        'execution_mode': 'immediate',
        'execution_type': 'diagnosis',
        'status': 'running',
        'target_json': _json_dumps({
            'connection_id': connection.get('id'),
            'cluster_name': connection.get('cluster_name'),
            'namespace': connection.get('namespace'),
            'pod_name': connection.get('pod_name'),
            'container_name': connection.get('container_name'),
        }),
        'params_json': _json_dumps(stored_params),
        'connection_snapshot_json': _json_dumps(_build_connection_snapshot(connection)),
        'capability_snapshot_json': _json_dumps(_build_capability_snapshot(capability, extension)),
        'started_at': _now_text(),
        'log_path': log_path,
    })


def _update_task_log_success(run_id: str, result: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    current = db.fetch_one('SELECT status FROM task_logs WHERE id = ?', (run_id,))
    if current and current.get('status') == 'cancelled':
        return db.fetch_one('SELECT * FROM task_logs WHERE id = ?', (run_id,))
    status = result.get('status') or 'success'
    if status == 'completed':
        status = 'success'
    normalized_result = dict(result)
    normalized_result['status'] = status
    payload = _task_result_payload(run_id, normalized_result, append_log=True)
    record, transitioned = _commit_terminal_task_log(run_id, {
        'status': status,
        'exit_code': payload.get('exit_code'),
        'duration_ms': result.get('duration_ms', result.get('total_duration_ms', 0)),
        'finished_at': _now_text(),
        'error_message': result.get('error_message') or result.get('error') or '',
        'log_path': payload['log_ref']['path'],
    }, payload)
    if transitioned:
        _deliver_task_run_evidence(run_id)
    return record or db.fetch_one('SELECT * FROM task_logs WHERE id = ?', (run_id,))


def _update_task_log_failed(run_id: str, error: Any) -> Optional[Dict[str, Any]]:
    current = db.fetch_one('SELECT status FROM task_logs WHERE id = ?', (run_id,))
    if current and current.get('status') == 'cancelled':
        return db.fetch_one('SELECT * FROM task_logs WHERE id = ?', (run_id,))
    payload = _task_result_payload(run_id, {
        'status': 'failed',
        'stderr': str(error),
        'exit_code': 1,
        'error_message': str(error),
    }, append_log=True)
    record, transitioned = _commit_terminal_task_log(run_id, {
        'status': 'failed',
        'exit_code': 1,
        'error_message': str(error),
        'finished_at': _now_text(),
        'log_path': payload['log_ref']['path'],
    }, payload)
    if transitioned:
        _deliver_task_run_evidence(run_id)
    return record or db.fetch_one('SELECT * FROM task_logs WHERE id = ?', (run_id,))


def _is_task_log_cancelled(run_id: str) -> bool:
    row = db.fetch_one('SELECT status FROM task_logs WHERE id = ?', (run_id,))
    return bool(row and row.get('status') == 'cancelled')


def _row_to_diagnosis_run(row: Dict[str, Any]) -> Dict[str, Any]:
    return _row_to_run(row, include_logs=True)


def _ensure_connection_ready_for_capability(connection: Dict[str, Any], capability: Dict[str, Any]) -> None:
    category = capability.get('category')
    required_arthas = category in ('quick', 'tool', 'scenario', 'ai') or int(capability.get('level') or 1) >= 2
    if required_arthas and connection.get('level') != 'arthas':
        raise ValueError('当前能力需要 Arthas Ready 连接，请升级连接')
    if not required_arthas and connection.get('level') not in ('pod', 'arthas'):
        raise ValueError('当前能力需要 Pod 连接')
    status = (connection.get('status') or '').lower()
    allowed_statuses = {'ready', 'active', 'connected'} if required_arthas else {'ready', 'active', 'connected', 'pod_ready'}
    if status and status not in allowed_statuses:
        raise ValueError('Arthas 连接状态不可用，请重新建立连接')


def _ensure_arthas_connection_ready(connection: Dict[str, Any]) -> None:
    _ensure_connection_ready_for_capability(connection, {'category': 'tool', 'level': 2})


def _execute_diagnosis_capability_core(
    run_id: str,
    connection_id: str,
    capability: Dict[str, Any],
    extension: Dict[str, Any],
    params: Dict[str, Any],
    active_conn: Any,
    connection: Dict[str, Any],
    user_id: int,
    *,
    cancel_event=None,
) -> Dict[str, Any]:
    from backend.core.connection_aware_executor import get_connection_aware_executor

    def execute():
        if capability['category'] in ('quick', 'tool'):
            return _execute_arthas_command(capability, extension, params, active_conn)
        if capability['category'] == 'scenario':
            return _execute_scenario(
                capability,
                extension,
                params,
                active_conn,
                run_id=run_id,
                cancel_event=cancel_event,
            )
        if capability['category'] == 'ai':
            return _execute_ai_diagnosis(capability, extension, params, connection)
        if capability['category'] == 'mcp':
            return _execute_mcp_skill(capability, params, active_conn)
        raise ValueError(f'不支持的能力类型: {capability["category"]}')

    return get_connection_aware_executor().execute_with_connection_guard(
        connection_id=connection_id,
        capability_id=capability['id'],
        params=params,
        user_id=user_id,
        execution_func=execute,
        execution_id=run_id,
    )


def _execute_diagnosis_capability_task(
    run_id: str,
    task: Dict[str, Any],
    user_id: int,
) -> Dict[str, Any]:
    context = _diagnosis_capability_task_context(task, user_id, require_runtime=True)
    capability = context['capability']
    extension = context['extension']
    params = context['params']
    connection = context['connection']
    active_connection = context['active_connection']
    connection_id = str(connection.get('id') or '')

    from backend.core.diagnosis_executor_pool import get_diagnosis_executor_pool, ConcurrencyError

    try:
        submission = get_diagnosis_executor_pool().submit_diagnosis(
            connection_id=connection_id,
            capability_id=capability['id'],
            params=params,
            user_id=user_id,
            execution_id=run_id,
        )
    except ConcurrencyError as exc:
        raise ValueError(str(exc)) from exc
    if not submission.get('ok'):
        raise ValueError(submission.get('error') or '诊断能力提交失败')

    rendered_command = _resolve_rendered_command(capability, extension, params)
    db.update('task_logs', {
        'target_json': _json_dumps({
            'connection_id': connection_id,
            'cluster_name': connection.get('cluster_name'),
            'namespace': connection.get('namespace'),
            'pod_name': connection.get('pod_name'),
            'container_name': connection.get('container_name'),
        }),
        'connection_snapshot_json': _json_dumps(_build_connection_snapshot(connection)),
        'capability_snapshot_json': _json_dumps(_build_capability_snapshot(capability, extension)),
    }, 'id = ?', (run_id,))

    cleanup = submission['cleanup']
    try:
        raw_result = _execute_diagnosis_capability_core(
            run_id,
            connection_id,
            capability,
            extension,
            params,
            active_connection,
            connection,
            user_id,
            cancel_event=submission.get('cancel_event'),
        )
        cleanup(status='completed')
    except Exception as exc:
        cleanup(status='failed', error=str(exc))
        raise

    result = dict(raw_result or {})
    status = str(result.get('status') or 'success').strip().lower()
    if status == 'completed':
        status = 'success'
    stdout = result.get('stdout')
    if stdout in (None, ''):
        stdout = result.get('output') or result.get('message') or ''
    return {
        **result,
        'status': status,
        'stdout': str(stdout or ''),
        'stderr': str(result.get('stderr') or ''),
        'exit_code': int(result.get('exit_code') or (0 if status == 'success' else 1)),
        'duration_ms': int(result.get('duration_ms') or result.get('total_duration_ms') or 0),
        'error_message': str(result.get('error_message') or result.get('error') or ''),
        'rendered_command': rendered_command,
    }


def _run_diagnosis_execution(
    run_id: str,
    connection_id: str,
    capability: Dict[str, Any],
    extension: Dict[str, Any],
    params: Dict[str, Any],
    active_conn: Any,
    connection: Dict[str, Any],
    user_id: int,
    cleanup,
    cancel_event=None,
) -> Dict[str, Any]:
    try:
        result = _execute_diagnosis_capability_core(
            run_id,
            connection_id,
            capability,
            extension,
            params,
            active_conn,
            connection,
            user_id,
            cancel_event=cancel_event,
        )
        cleanup(status='completed')
        _update_task_log_success(run_id, result)
        return result
    except Exception as exc:
        cleanup(status='failed', error=str(exc))
        _update_task_log_failed(run_id, exc)
        log.error('诊断执行失败: %s', exc, exc_info=True)
        raise


class GovernedExecutionError(Exception):
    """Typed failure of the governed capability chain; ``status`` is the HTTP status to return."""

    def __init__(self, message: str, status: int = 409):
        super().__init__(message)
        self.status = status


def governed_capability_execution(capability_id, connection_id, params, user) -> tuple[Any, int]:
    """authorization → availability → SafetyGate → one Task Center run → Evidence.

    The only capability execution chain in the codebase; the Task Center entry and the
    orchestrator compatibility adapters both delegate here so no adapter can mint a
    parallel execution path.
    """
    if not capability_id:
        raise GovernedExecutionError('capability_id 不能为空', 400)
    if not connection_id:
        raise GovernedExecutionError('connection_id 不能为空', 400)

    capability = db.fetch_one('SELECT * FROM diagnosis_capabilities WHERE id = ?', (capability_id,))
    if not capability:
        raise GovernedExecutionError('诊断能力不存在', 404)

    if not AuthorizationService.can_access_capability(user, capability):
        raise GovernedExecutionError('无权执行该诊断能力', 403)

    extension = load_extension(capability['category'], capability_id)
    error = ParameterValidator.validate(capability.get('parameters_schema', '{}'), params)
    if error:
        raise GovernedExecutionError(error, 400)

    connection = db.fetch_one('SELECT * FROM connections WHERE id = ?', (connection_id,))
    if not connection:
        raise GovernedExecutionError('连接不存在', 404)
    if connection.get('owner_user_id') != user.id and not getattr(user, 'is_admin', False):
        raise GovernedExecutionError('无权使用该连接', 403)

    try:
        _ensure_connection_ready_for_capability(connection, capability)
    except ValueError as exc:
        raise GovernedExecutionError(str(exc), 409) from exc

    from backend.core.diagnosis_executor_pool import ConcurrencyError

    from api import agent as agent_api
    try:
        event, session_id = agent_api.execute_selected_capability(
            capability,
            connection,
            params,
            user.id,
            connection_id=connection_id,
            confirmed=False,
        )
    except ConcurrencyError as exc:
        raise GovernedExecutionError(str(exc), 429) from exc
    except PermissionError as exc:
        raise GovernedExecutionError(str(exc), 403) from exc
    except ValueError as exc:
        raise GovernedExecutionError(str(exc), 409) from exc

    return _governed_execution_response(event, session_id, capability)


def _governed_execution_response(event, session_id, capability) -> tuple[Any, int]:
    """Map the terminal governed event onto the §8.2 body: run_id / status / evidence_refs / artifacts."""
    payload = event.payload or {}
    if event.event_type == 'need_confirmation':
        return (
            {
                'ok': False,
                'status': 'needs_confirmation',
                'session_id': session_id,
                'action_id': event.action_id,
                'risk_level': payload.get('risk_level') or capability.get('risk_level'),
                'message': payload.get('reason') or '该诊断动作需要人工确认后执行',
                'error': payload.get('reason') or '该诊断动作需要人工确认后执行',
                'capability_id': capability.get('id'),
            },
            409,
        )
    if event.event_type == 'tool_start' and event.status == 'running':
        return (
            {
                'ok': True,
                'run_id': event.run_id,
                'execution_id': event.run_id,
                'status': 'running',
                'evidence_refs': [],
                'artifacts': [],
            },
            200,
        )
    if event.event_type != 'evidence':
        raise GovernedExecutionError(payload.get('reason') or '诊断执行失败', 409)

    evidence_items = payload.get('evidence_items') or []
    base = evidence_items[0] if evidence_items and isinstance(evidence_items[0], dict) else {}
    summary = base.get('summary') if isinstance(base.get('summary'), dict) else {}
    status = 'success' if base.get('status') == 'success' else (base.get('status') or 'failed')
    artifacts = payload.get('artifacts') or []
    evidence_refs = [
        item.get('evidence_id') for item in evidence_items
        if isinstance(item, dict) and item.get('evidence_id')
    ]
    result = {
        'status': status,
        'stdout': str(summary.get('stdout') or ''),
        'stderr': str(summary.get('stderr') or ''),
        'error_message': str(summary.get('error') or base.get('error') or ''),
        'evidence_items': evidence_items,
        'artifacts': artifacts,
        'log_path': payload.get('log_path') or '',
        'session_id': session_id,
    }
    run_id = event.run_id or payload.get('run_id')
    body = {
        'ok': status == 'success',
        'run_id': run_id,
        'execution_id': run_id,
        'log_id': run_id,
        'session_id': session_id,
        'status': status,
        'evidence_refs': evidence_refs,
        'artifacts': artifacts,
        'result': result,
    }
    if status != 'success':
        body['error'] = result['error_message'] or '诊断执行失败'
        return body, 409
    return body, 200


@task_bp.route('/diagnosis/execute', methods=['POST'])
@login_required
def execute_diagnosis():
    """即时诊断执行。quick/tool 同步返回结果；scenario/ai 后台执行并通过 run_id 轮询。"""
    data = request.json or {}
    capability_id = data.get('capability_id')
    params = data.get('params') or {}
    connection_id = data.get('connection_id')

    try:
        body, status = governed_capability_execution(capability_id, connection_id, params, current_user)
    except GovernedExecutionError as exc:
        return _error(str(exc), exc.status)
    return jsonify(body), status


@task_bp.route('/diagnosis/executions/<run_id>/status', methods=['GET'])
@task_bp.route('/diagnosis/runs/<run_id>', methods=['GET'])
@login_required
def get_diagnosis_run_status(run_id: str):
    row = db.fetch_one('SELECT * FROM task_logs WHERE id = ?', (run_id,))
    if not row:
        return _error('执行记录不存在', 404)
    if row.get('user_id') != current_user.id and not getattr(current_user, 'is_admin', False):
        return _error('无权查看该执行记录', 403)
    return jsonify({'ok': True, 'run': _row_to_diagnosis_run(row)})


@task_bp.route('/diagnosis/runs/<run_id>/cancel', methods=['POST'])
@login_required
def cancel_diagnosis_run(run_id: str):
    return cancel_task_run(run_id)


def _execute_arthas_command(capability, extension, params, connection):
    """执行单条 Arthas 命令"""
    from backend.core.arthas_executor import ArthasCommandExecutor

    if not connection or not getattr(connection, 'http_client', None):
        raise ValueError('Arthas 连接不可用，请重新建立连接')
    
    # 获取命令模板
    template = extension.get('template', {})
    command_template = template.get('arthas_command') or capability.get('arthas_command', '')
    
    # 构建命令
    command = build_command(command_template, params)
    
    # 执行命令
    result = ArthasCommandExecutor.execute(
        connection,
        command,
        skip_audit=False,
        skip_history=False,
    )
    
    return {
        'status': 'success' if result.get('state') == 'SUCCEEDED' else 'failed',
        'result': result,
        'duration_ms': result.get('duration_ms', 0),
    }


def _execute_scenario(capability, extension, params, connection, run_id=None, cancel_event=None):
    """执行场景方案（多步骤）"""
    from backend.core.arthas_executor import ArthasCommandExecutor

    if not connection or not getattr(connection, 'http_client', None):
        raise ValueError('Arthas 连接不可用，请重新建立连接')

    # 解析步骤
    steps = extension.get('steps', [])
    if not steps:
        raise ValueError('场景方案未配置步骤')

    if (capability.get('risk_level') or 'low') in ('medium', 'high'):
        raise ValueError(
            '场景包含中/高风险步骤，需人工确认后才能执行（confirmation required）'
        )

    # 执行步骤（支持跨步数据传递）
    step_outputs = {}
    step_results = []
    total_duration = 0

    cancelled = False

    for step in steps:
        # 检查取消信号：优先检查内存中的 cancel_event（更快），其次查 DB
        if cancel_event and cancel_event.is_set():
            cancelled = True
            break
        if run_id and _is_task_log_cancelled(run_id):
            cancelled = True
            break
        # 构建命令（支持 ${stepN.field} 语法）
        command = build_command(step['command'], params, step_outputs)
        
        # 执行命令
        try:
            result = ArthasCommandExecutor.execute(
                connection,
                command,
                timeout_ms=step.get('timeout_ms'),
                skip_audit=True,
                skip_history=True,
            )
            
            success = result.get('state') == 'SUCCEEDED'
            
            # 记录步骤输出（供后续步骤引用）
            step_outputs[f"step{step['step_order']}"] = result
            
            step_results.append({
                'step_order': step['step_order'],
                'command': command,
                'desc': step.get('desc', ''),
                'success': success,
                'result': result,
            })
            
            total_duration += result.get('duration_ms', 0)
            
            # fail_fast 控制
            if not success and step.get('fail_fast', 1):
                break
            
        except Exception as e:
            step_results.append({
                'step_order': step['step_order'],
                'command': command,
                'desc': step.get('desc', ''),
                'success': False,
                'error': str(e),
            })
            
            # fail_fast 控制
            if step.get('fail_fast', 1):
                break
    
    # 判断整体状态
    all_success = all(r.get('success') for r in step_results)
    status = 'cancelled' if cancelled else ('success' if all_success else 'partial')
    
    return {
        'status': status,
        'total_steps': len(steps),
        'completed_steps': len(step_results),
        'cancelled': cancelled,
        'steps': step_results,
        'duration_ms': total_duration,
    }


def _execute_ai_diagnosis(capability, extension, params, connection):
    """执行 AI 诊断

    Dispatch order (Phase 7 T02):
    1. handler_key-based routing via AISkillHandler (new AI skills)
    2. Legacy extension['handler'] routing via performance_diagnose (backward compat)
    """
    # Phase 7 T02: handler_key-based dispatch for new AI skills
    handler_key = (capability.get('handler_key') or '').strip()
    if handler_key:
        from services.ai_skill_handler import execute_ai_skill
        skill_params = dict(params)
        skill_params['handler_key'] = handler_key
        skill_params['user_id'] = connection.get('owner_user_id')
        result = execute_ai_skill(skill_params, connection['id'])
        if not result.get('ok'):
            raise ValueError(result.get('error', 'AI 技能执行失败'))
        return {
            'status': 'success',
            'result': result,
            'duration_ms': 0,
        }

    # Legacy: extension-based handler dispatch (backward compatibility)
    handler = extension.get('handler', {})
    handler_name = handler.get('handler', '')

    if not handler_name:
        raise ValueError('AI 诊断未配置处理器')

    # 调用 performance_diagnose 模块
    if handler_name.startswith('performance_diagnose.'):
        from api.performance_diagnose import run_diagnosis
        result = run_diagnosis(connection['id'], params)
        return {
            'status': 'success',
            'result': result,
            'duration_ms': result.get('duration_ms', 0),
        }
    
    raise ValueError(f'不支持的 AI 诊断处理器: {handler_name}')


def _execute_mcp_skill(capability, params, active_conn):
    """Execute an MCP-category skill via MCPSkillHandler bridge.

    Dispatches based on capability['handler_key'] to the appropriate
    handler in services/mcp_skill_handler.py.
    """
    from services.mcp_skill_handler import get_mcp_skill_handler

    handler_key = capability.get('handler_key', '')
    if not handler_key:
        raise ValueError(f'MCP 能力未配置 handler_key: {capability["name"]}')

    handler = get_mcp_skill_handler()
    result = handler.execute(handler_key, params, connection=active_conn)

    if not result.get('ok'):
        raise ValueError(result.get('error', 'MCP skill execution failed'))

    return {
        'status': 'success',
        'result': result.get('result', {}),
    }


# ═══════════════════════════════════════════════════════════════════════════════
# 脚本模板 API
# ═══════════════════════════════════════════════════════════════════════════════

@task_bp.route('/script-templates', methods=['GET'])
@login_required
def list_script_templates():
    """查询脚本模板列表；canonical 视图按稳定标识去重并分页。"""
    if request.args.get('view') != 'canonical':
        templates = db.fetch_all(
            'SELECT * FROM script_templates ORDER BY created_at DESC'
        )
        return jsonify({
            'ok': True,
            'templates': [_row_to_template(t) for t in templates]
        })

    try:
        page = max(1, int(request.args.get('page', 1)))
    except (TypeError, ValueError):
        page = 1
    try:
        page_size = max(1, min(int(request.args.get('page_size', 20)), 100))
    except (TypeError, ValueError):
        page_size = 20

    columns = {row['name'] for row in db.fetch_all('PRAGMA table_info(script_templates)')}
    key_expr = "NULLIF(TRIM(template_key), '')" if 'template_key' in columns else 'NULL'
    partition_sql = f'''
        CASE WHEN {key_expr} IS NOT NULL
            THEN 'key:' || {key_expr}
            ELSE 'legacy:' || COALESCE(runtime, '')
        END,
        CASE WHEN {key_expr} IS NOT NULL THEN NULL ELSE script_body END,
        CASE WHEN {key_expr} IS NOT NULL THEN NULL ELSE name END
    '''
    canonical_sql = f'''
        WITH ranked AS (
            SELECT script_templates.*,
                   ROW_NUMBER() OVER (
                       PARTITION BY {partition_sql}
                       ORDER BY created_at DESC, id DESC
                   ) AS _canonical_rank,
                   COUNT(*) OVER (PARTITION BY {partition_sql}) AS duplicate_count
            FROM script_templates
        )
        SELECT * FROM ranked
        WHERE _canonical_rank = 1
    '''
    params = []
    query = (request.args.get('q') or '').strip()
    if query:
        canonical_sql += ' AND (name LIKE ? OR description LIKE ? OR runtime LIKE ?)'
        params.extend([f'%{query}%'] * 3)

    totals = db.fetch_one(
        f'SELECT COUNT(*) AS total, COALESCE(SUM(duplicate_count), 0) AS total_records '
        f'FROM ({canonical_sql})',
        tuple(params)
    )
    total = int(totals['total'])
    total_records = int(totals['total_records'])
    rows = db.fetch_all(
        canonical_sql + ' ORDER BY created_at DESC, id DESC LIMIT ? OFFSET ?',
        tuple(params + [page_size, (page - 1) * page_size])
    )
    templates = []
    for row in rows:
        item = _row_to_template(row)
        item.pop('_canonical_rank', None)
        item['duplicate_count'] = int(row['duplicate_count'])
        templates.append(item)

    return jsonify({
        'ok': True,
        'templates': templates,
        'total_records': total_records,
        'total': total,
        'page': page,
        'page_size': page_size,
        'legacy_duplicate_count': total_records - total,
    })


@task_bp.route('/script-templates', methods=['POST'])
@login_required
def create_script_template():
    """创建脚本模板"""
    data = request.get_json() or {}
    
    name = data.get('name', '').strip()
    runtime = data.get('runtime', 'python').strip()
    script_body = data.get('script_body', '').strip()
    capability_id = data.get('capability_id')
    description = data.get('description', '').strip()
    
    if not name:
        return jsonify({'ok': False, 'message': '模板名称不能为空'}), 400
    if not script_body:
        return jsonify({'ok': False, 'message': '脚本内容不能为空'}), 400

    creator_id = current_user.id if hasattr(current_user, 'id') else None
    template_key = (data.get('template_key') or '').strip()
    if not template_key:
        template_key = f'custom-{creator_id or "anonymous"}-{secrets.token_hex(8)}'
    
    template_id = db.insert('script_templates', {
        'template_key': template_key,
        'name': name,
        'runtime': runtime,
        'script_body': script_body,
        'capability_id': capability_id,
        'description': description,
        'source_type': 'custom',
        'review_status': 'approved',
        'created_by': creator_id,
    })
    
    return jsonify({
        'ok': True,
        'id': template_id,
        'message': '脚本模板创建成功'
    }), 201


@task_bp.route('/script-templates/<int:template_id>', methods=['GET'])
@login_required
def get_script_template(template_id):
    """获取脚本模板详情"""
    template = db.fetch_one(
        'SELECT * FROM script_templates WHERE id = ?',
        (template_id,)
    )
    
    if not template:
        return jsonify({'ok': False, 'message': '模板不存在'}), 404
    
    return jsonify({
        'ok': True,
        'template': dict(template)
    })


@task_bp.route('/script-templates/<int:template_id>', methods=['PUT'])
@login_required
def update_script_template(template_id):
    """更新脚本模板（仅创建者或 admin）"""
    template = db.fetch_one(
        'SELECT * FROM script_templates WHERE id = ?',
        (template_id,)
    )
    if not template:
        return jsonify({'ok': False, 'message': '模板不存在'}), 404
    if template.get('created_by') != current_user.id and not _is_admin_user():
        return jsonify({'ok': False, 'message': '无权修改此模板'}), 403

    data = request.get_json()
    
    fields = {}
    if 'name' in data:
        fields['name'] = data['name'].strip()
    if 'runtime' in data:
        fields['runtime'] = data['runtime'].strip()
    if 'script_body' in data:
        fields['script_body'] = data['script_body'].strip()
    if 'capability_id' in data:
        fields['capability_id'] = data['capability_id']
    if 'description' in data:
        fields['description'] = data['description'].strip()
    
    if not fields:
        return jsonify({'ok': False, 'message': '无更新内容'}), 400
    
    db.update('script_templates', fields, 'id = ?', (template_id,))
    
    return jsonify({
        'ok': True,
        'message': '脚本模板更新成功'
    })


@task_bp.route('/script-templates/<int:template_id>', methods=['DELETE'])
@login_required
def delete_script_template(template_id):
    """删除脚本模板（仅创建者或 admin）"""
    template = db.fetch_one(
        'SELECT * FROM script_templates WHERE id = ?',
        (template_id,)
    )

    if not template:
        return jsonify({'ok': False, 'message': '模板不存在'}), 404
    if template.get('created_by') != current_user.id and not _is_admin_user():
        return jsonify({'ok': False, 'message': '无权删除此模板'}), 403

    db.execute('DELETE FROM script_templates WHERE id = ?', (template_id,))
    
    return jsonify({
        'ok': True,
        'message': '脚本模板已删除'
    })


# ═══════════════════════════════════════════════════════════════════════════════
# ✅ Phase 6: 任务中心增强
# ═══════════════════════════════════════════════════════════════════════════════

@task_bp.route('/health/connections', methods=['GET'])
@login_required
def check_connections_health():
    """检查当前用户的 Arthas 连接健康状态"""
    from backend.core.connection import ArthasConnection

    if getattr(current_user, 'is_admin', False):
        connections = db.fetch_all('SELECT * FROM connections WHERE status = ?', ('active',))
    else:
        connections = db.fetch_all(
            'SELECT * FROM connections WHERE status = ? AND owner_user_id = ?',
            ('active', current_user.id)
        )
    
    health_results = []
    for conn in connections:
        conn_id = dict(conn)['id']
        try:
            # 尝试 ping Arthas
            arthas_conn = ArthasConnection(conn_id)
            is_healthy = arthas_conn.ping(timeout=5)
            
            health_results.append({
                'connection_id': conn_id,
                'healthy': is_healthy,
                'last_checked': datetime.now().isoformat(),
            })
            
            # 更新连接状态
            if not is_healthy:
                db.update('connections', {'status': 'unhealthy'}, 'id = ?', (conn_id,))
        except Exception as e:
            health_results.append({
                'connection_id': conn_id,
                'healthy': False,
                'error': str(e),
                'last_checked': datetime.now().isoformat(),
            })
            db.update('connections', {'status': 'unhealthy'}, 'id = ?', (conn_id,))
    
    return jsonify({
        'ok': True,
        'connections': health_results,
        'total': len(health_results),
        'healthy_count': sum(1 for r in health_results if r['healthy']),
    })
