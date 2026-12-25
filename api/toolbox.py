#!/usr/bin/env python3
"""工具箱 API - 诊断能力市场

路由:
  GET  /api/toolbox/capabilities           - 获取能力目录
  GET  /api/toolbox/capabilities/<id>      - 获取能力详情
  POST /api/toolbox/capabilities/<id>/execute - 执行诊断能力(委托 Task Center 受管治理链)
"""
import json
import logging
from typing import Any, Dict

from flask import Blueprint, jsonify, request
from flask_login import current_user, login_required

from models.db import db
from services.authorization_service import AuthorizationService

log = logging.getLogger(__name__)

toolbox_bp = Blueprint('toolbox', __name__, url_prefix='/api/toolbox')


# ═══════════════════════════════════════════════════════════════════════════════
# 工具函数
# ═══════════════════════════════════════════════════════════════════════════════

def _error(message: str, status: int = 400):
    return jsonify({'error': message}), status


def _row_to_capability(row: Dict[str, Any]) -> Dict[str, Any]:
    """将数据库行转换为能力对象"""
    item = dict(row)
    item['parameters_schema'] = json.loads(item.get('parameters_schema') or '{}')
    item['prerequisites'] = json.loads(item.get('prerequisites') or '[]')
    item['related_capabilities'] = json.loads(item.get('related_capabilities') or '[]')
    if item.get('steps_json'):
        item['steps'] = json.loads(item['steps_json'])
    item.pop('steps_json', None)
    return item


# ═══════════════════════════════════════════════════════════════════════════════
# API 路由
# ═══════════════════════════════════════════════════════════════════════════════

@toolbox_bp.route('/capabilities', methods=['GET'])
@login_required
def list_capabilities():
    """获取诊断能力目录,支持按 category/level 筛选"""
    category = request.args.get('category', '')
    level = request.args.get('level', '')
    
    where = "1=1"
    params = []
    
    if category:
        where += " AND category = ?"
        params.append(category)
    
    if level:
        where += " AND level = ?"
        params.append(int(level))
    
    rows = db.fetch_all(
        f"SELECT * FROM diagnosis_capabilities WHERE {where} ORDER BY level ASC, id ASC",
        tuple(params)
    )
    
    return jsonify({
        'capabilities': [_row_to_capability(row) for row in rows],
        'count': len(rows)
    })


@toolbox_bp.route('/capabilities/<int:cap_id>', methods=['GET'])
@login_required
def get_capability(cap_id: int):
    """获取能力详情(含参数定义、关联推荐)"""
    row = db.fetch_one('SELECT * FROM diagnosis_capabilities WHERE id = ?', (cap_id,))
    if not row:
        return _error('能力不存在', 404)
    
    return jsonify({'capability': _row_to_capability(row)})


@toolbox_bp.route('/capabilities/<int:cap_id>/execute', methods=['POST'])
@login_required
def execute_capability(cap_id: int):
    """执行诊断能力

    委托 authorization → SafetyGate → ActionExecutor → Task Center → Evidence 单一治理链;
    本入口不再直接调用 Arthas 执行器, 客户端传入的 confirmed 不参与授权判定。
    响应包络保持不变: 成功 ``{"ok": True, "result": {...}}``。
    """
    from api.task_center import GovernedExecutionError, governed_capability_execution

    data = request.json or {}

    try:
        body, status = governed_capability_execution(
            cap_id, data.get('connection_id'), data.get('params') or {}, current_user,
        )
    except GovernedExecutionError as exc:
        return _error(str(exc), exc.status)

    if body.get('status') == 'needs_confirmation':
        capability = db.fetch_one('SELECT * FROM diagnosis_capabilities WHERE id = ?', (cap_id,))
        return jsonify({
            'ok': False,
            'error': body.get('message') or '此操作需要人工确认后执行',
            'require_confirm': True,
            'status': 'needs_confirmation',
            'action_id': body.get('action_id'),
            'risk_level': body.get('risk_level'),
            'session_id': body.get('session_id'),
            'capability': _row_to_capability(capability) if capability else {'id': cap_id},
        }), status

    result = dict(body.get('result') or {})
    result.update({
        'run_id': body.get('run_id'),
        'evidence_refs': body.get('evidence_refs') or [],
        'session_id': body.get('session_id'),
        'capability_id': cap_id,
    })
    if status != 200:
        return jsonify({'ok': False, 'error': body.get('error') or '执行失败', 'result': result}), status
    return jsonify({'ok': True, 'result': result}), status


@toolbox_bp.route('/cleanup-pod', methods=['POST'])
@login_required
def cleanup_pod_tool():
    """受控清理 Pod 内已分发的工具文件"""
    from services.tool_distribution_gateway import tool_distribution_gateway

    data = request.get_json(silent=True) or {}
    cluster = str(data.get('cluster_name') or data.get('cluster') or '').strip()
    namespace = str(data.get('namespace') or 'default').strip()
    pod = str(data.get('pod_name') or data.get('pod') or '').strip()
    container = str(data.get('container_name') or data.get('container') or '').strip()
    install_path = str(data.get('install_path') or '').strip()
    if not (cluster and pod and install_path):
        return _error('cluster_name、pod_name 和 install_path 不能为空', 400)
    try:
        res = tool_distribution_gateway.cleanup_pod_path(
            cluster=cluster,
            namespace=namespace,
            pod=pod,
            container=container,
            install_path=install_path,
            actor=current_user,
        )
        return jsonify(res), (200 if res.get('ok') else 400)
    except ValueError as exc:
        return _error(str(exc), 400)
    except Exception as exc:
        log.error("清理 Pod 工具文件失败: %s", exc)
        return _error(str(exc), 500)


@toolbox_bp.route('/probe-pod', methods=['POST'])
@login_required
def probe_pod_environment():
    """探测目标 Pod 的架构、libc 类型与 /tmp 可用空间"""
    from services.tool_distribution_gateway import tool_distribution_gateway

    data = request.get_json(silent=True) or {}
    cluster = str(data.get('cluster_name') or data.get('cluster') or '').strip()
    namespace = str(data.get('namespace') or 'default').strip()
    pod = str(data.get('pod_name') or data.get('pod') or '').strip()
    container = str(data.get('container_name') or data.get('container') or '').strip()
    if not (cluster and pod):
        return _error('cluster_name 和 pod_name 不能为空', 400)
    err, code = AuthorizationService.require_namespace_access(current_user, cluster, namespace)
    if err:
        return jsonify(err), code
    try:
        runner = tool_distribution_gateway._runner(cluster)
        env = tool_distribution_gateway.probe_pod_env(runner, namespace, pod, container)
        return jsonify({'ok': True, 'env': env})
    except Exception as exc:
        log.error("探测 Pod 环境失败: %s", exc)
        return _error(str(exc), 500)
