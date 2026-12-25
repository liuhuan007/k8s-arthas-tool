#!/usr/bin/env python3
"""诊断 API 兼容层。

旧自由命令、Skill、批量、场景及取消入口已退役；真实诊断动作必须通过
/api/tasks/diagnosis/execute 进入治理链。此蓝图仅保留执行元数据和连接摘要。
"""
from __future__ import annotations

import logging

from flask import Blueprint, jsonify
from flask_login import login_required

from backend.core.arthas_executor import ArthasCommandExecutor
from backend.core.connection_selector import ConnectionSelector
from services.agent_harness.entry_safety import gone_response

log = logging.getLogger(__name__)

diagnosis_bp = Blueprint('diagnosis', __name__, url_prefix='/api/diagnosis')


def _get_arthas_connection(connection_id: str):
    """从已有内存连接管理器获取连接，不创建或重建连接。"""
    try:
        from backend.app_context import connections  # 全局活跃连接字典
        if connections and connection_id in connections:
            return connections[connection_id]
    except (ImportError, AttributeError):
        pass

    try:
        from flask import current_app
        manager = current_app.config.get('connection_manager')
        if manager:
            return manager.get(connection_id)
    except Exception:
        pass

    return None


@diagnosis_bp.route('/execute', methods=['POST'])
@login_required
def execute_diagnosis():
    """退役旧直接诊断入口；使用受治理的 Task Center 诊断动作链。"""
    return gone_response()


@diagnosis_bp.route('/status/<execution_id>', methods=['GET'])
@login_required
def poll_status(execution_id: str):
    """只读查询旧执行记录元数据，不连接目标，也不触发 HTTP 轮询。"""
    try:
        status = ArthasCommandExecutor.get_execution(execution_id)
        if status is None:
            return jsonify({'ok': False, 'error': '执行记录不存在'}), 404
        return jsonify({'ok': True, 'status': status})
    except Exception as e:
        log.error("Get execution status failed: %s", e)
        return jsonify({'ok': False, 'error': str(e)}), 500


@diagnosis_bp.route('/cancel/<execution_id>', methods=['POST'])
@login_required
def cancel_execution(execution_id: str):
    """退役旧执行控制入口；使用 Task Center 的治理取消入口。"""
    return gone_response()


@diagnosis_bp.route('/execute-skill', methods=['POST'])
@login_required
def execute_skill():
    """退役旧 Skill 直接执行入口；使用受治理的 Task Center 诊断动作链。"""
    return gone_response()


@diagnosis_bp.route('/connections/<connection_id>/info', methods=['GET'])
@login_required
def get_connection_info(connection_id: str):
    """获取已有连接的摘要信息。"""
    try:
        connection = _get_arthas_connection(connection_id)
        if not connection:
            return jsonify({
                'ok': False,
                'error': '连接不存在或已断开',
            }), 404

        info = ConnectionSelector.get_connection_info(connection)
        return jsonify({'ok': True, 'info': info})

    except Exception as e:
        log.error("Get connection info failed: %s", e)
        return jsonify({'ok': False, 'error': str(e)}), 500


@diagnosis_bp.route('/batch-execute', methods=['POST'])
@login_required
def batch_execute():
    """退役旧批量直接执行入口；使用受治理的 Task Center 诊断动作链。"""
    return gone_response()
