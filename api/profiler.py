#!/usr/bin/env python3
"""Profiler Blueprint - 性能采样 API 路由

本模块提供 Profiler 相关的 API 路由：
- POST   /api/profiler/tasks          创建任务
- POST   /api/profiler/tasks/<id>/start  启动任务
- POST   /api/profiler/tasks/<id>/stop   停止任务
- GET    /api/profiler/tasks/<id>        查询任务状态
- GET    /api/profiler/tasks           列出任务列表

Author: Kou (software-engineer)
Created: 2025-05-25
"""

import logging
from flask import Blueprint, request, jsonify
from flask_login import login_required, current_user

from services.profiler_service import get_profiler_service
from services.profiler_access import ProfilerAccess
from services.profiler_recovery import (
    can_inspect, close_interrupted, inspect_remote, interrupted_attempt, record_inspection, valid_inspection,
)
from backend.app_context import get_connection_entry
from models.db import db


def checked_task(task_id):
    task = db.fetch_one("SELECT * FROM profiler_tasks WHERE id = ?", (task_id,))
    if not task:
        return None, (jsonify(success=False, error="任务不存在"), 404)
    if not ProfilerAccess(current_user).allows(task):
        return None, (jsonify(success=False, error="无权限"), 403)
    return task, None


log = logging.getLogger(__name__)

# 创建 Blueprint
profiler_bp = Blueprint('profiler', __name__)


@profiler_bp.route('/api/profiler/tasks', methods=['POST'])
@login_required
def create_task():
    """创建 Profiler 任务"""
    d = request.json or {}
    
    connection_id = d.get('connection_id', '')
    task_type = d.get('type', 'cpu')  # cpu/jfr/threaddump/heapdump
    event = d.get('event', task_type)
    duration = int(d.get('duration', 60))
    fmt = d.get('format', 'html')  # html/jfr/txt/bin
    
    if not connection_id:
        return jsonify({"success": False, "error": "connection_id 必填"}), 400
    
    # 验证任务类型
    valid_types = ('cpu', 'jfr', 'threaddump', 'heapdump')
    if task_type not in valid_types:
        return jsonify({
            "success": False, 
            "error": f"无效的任务类型: {task_type}，支持: {valid_types}"
        }), 400
    
    try:
        service = get_profiler_service()
        user_id = current_user.id if current_user.is_authenticated else None
        conn = ProfilerAccess(current_user).connection(get_connection_entry(connection_id))
        if not conn:
            return jsonify(success=False, error="连接不可用或无权限"), 403
        task_id = service.create_task(
            connection=conn,
            connection_id=connection_id,
            task_type=task_type,
            event=event,
            duration=duration,
            fmt=fmt,
            user_id=user_id
        )
        
        return jsonify({
            "success": True,
            "task_id": task_id,
            "message": "任务已创建"
        })
    except Exception as e:
        log.error("创建 Profiler 任务失败: %s", e, exc_info=True)
        return jsonify({"success": False, "error": str(e)}), 500


@profiler_bp.route('/api/profiler/tasks/<task_id>/start', methods=['POST'])
@login_required
def start_task(task_id: str):
    """启动 Profiler 任务"""
    try:
        service = get_profiler_service()
        task, denied = checked_task(task_id)
        if denied:
            return denied
        conn = ProfilerAccess(current_user).connection(get_connection_entry(task["connection_id"]))
        if not conn:
            return jsonify(success=False, error="连接不可用或无权限"), 403
        result = service.start_task(task_id, conn_obj=conn)
        return jsonify(result)
    except Exception as e:
        log.error("启动 Profiler 任务失败: %s", e, exc_info=True)
        return jsonify({"success": False, "error": str(e)}), 500


@profiler_bp.route('/api/profiler/tasks/<task_id>/stop', methods=['POST'])
@login_required
def stop_task(task_id: str):
    """停止 Profiler 任务"""
    try:
        service = get_profiler_service()
        task, denied = checked_task(task_id)
        if denied:
            return denied
        result = service.stop_task(task_id)
        return jsonify(result)
    except Exception as e:
        log.error("停止 Profiler 任务失败: %s", e, exc_info=True)
        return jsonify({"success": False, "error": str(e)}), 500


@profiler_bp.route('/api/profiler/tasks/<task_id>', methods=['GET'])
@login_required
def get_task_status(task_id: str):
    """查询任务状态"""
    try:
        service = get_profiler_service()
        task, denied = checked_task(task_id)
        if denied:
            return denied
        result = service.get_task_status(task_id)
        return jsonify(result)
    except Exception as e:
        log.error("查询 Profiler 任务状态失败: %s", e, exc_info=True)
        return jsonify({"success": False, "error": str(e)}), 500


@profiler_bp.route('/api/profiler/tasks', methods=['GET'])
@login_required
def list_tasks():
    """列出任务列表"""
    connection_id = request.args.get('connection_id', '')
    status = request.args.get('status', '')
    
    try:
        service = get_profiler_service()
        user_id = current_user.id if current_user.is_authenticated else None
        
        # 如果不传 connection_id，根据权限返回
        tasks = service.list_tasks(
            connection_id=connection_id or None,
            user_id=None if current_user.is_admin else user_id
        )
        
        access = ProfilerAccess(current_user)
        tasks = [task for task in tasks if access.allows(task)]
        # 如果指定了状态，过滤
        if status:
            tasks = [t for t in tasks if t.get('status') == status]
        
        return jsonify({
            "success": True,
            "tasks": tasks,
            "count": len(tasks)
        })
    except Exception as e:
        log.error("列出 Profiler 任务失败: %s", e, exc_info=True)
        return jsonify({"success": False, "error": str(e)}), 500


@profiler_bp.post('/api/profiler/tasks/<task_id>/recovery')
@login_required
def recover_sampling(task_id):
    """Inspect or explicitly close an interrupted sampling. Never restart or stop the JVM."""
    if not current_user.is_admin or not can_inspect(db, current_user.id):
        return jsonify(error="需要管理员核实失联任务"), 403
    data = request.get_json(silent=True)
    if not isinstance(data, dict) or data.get("action") not in ("inspect", "close"):
        return jsonify(error="请指定核实或结案操作"), 400
    task, denied = checked_task(task_id)
    if denied:
        return denied
    service = get_profiler_service()
    if service.owns_sampling_slot(task):
        return jsonify(error="本地采样尚未回收，请等待任务结束"), 409
    attempt = interrupted_attempt(db, task)
    if not attempt:
        return jsonify(error="缺少可核实的历史采样记录，或任务已结束"), 409
    attempt_id, identity = attempt
    receipt = data.get("receipt")
    if data["action"] == "close" and not valid_inspection(db, receipt, current_user.id, task, attempt_id):
        return jsonify(error="核实记录无效或已超过 5 分钟，请重新核实"), 409
    connection_id = data.get("connection_id") or task["connection_id"]
    if not isinstance(connection_id, str):
        return jsonify(error="连接编号无效"), 400
    conn = ProfilerAccess(current_user).connection(get_connection_entry(connection_id))
    state = inspect_remote(task, conn, identity)
    if state != "idle" or data["action"] == "inspect":
        probe = record_inspection(db, task, attempt_id, current_user.id, state)
        if not probe:
            return jsonify(error="权限或任务状态已变化，请刷新"), 409
        if state != "idle":
            return jsonify(error=probe["message"], state=state), 409
        return jsonify(state="idle", receipt=probe["receipt"], pid=identity["pid"], container=identity["container"])
    if not close_interrupted(db, task, attempt_id, receipt, current_user.id):
        return jsonify(error="任务状态已变化，请刷新"), 409
    pending = False
    if task.get("run_id"):
        from api.task_center import reconcile_profiler_runs
        try:
            pending = bool(reconcile_profiler_runs(task_id=task_id)["failed"])
        except Exception:
            log.exception("Interrupted task reconciliation pending: %s", task_id)
            pending = True
    return jsonify(state="failed", reconciliation_pending=pending)
