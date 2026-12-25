#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""K8s 远程批量操作：独立批次编排蓝图（架构设计 §5.1，E-01~E-11）。

设计约束（§3.2）：
- **新建独立蓝图** ``task_batch``，与在途的 7160+ 行 ``task_center.py`` 物理隔离；
- 与既有 ``task_center`` 共享 ``url_prefix='/api/tasks'``，但蓝图名不同、路由不重名；
- 三条既有「批量」路径（MCP 固定 400 / 工具分发专用端点 / 单连接多命令端点）
  **一律不复用、不放开**；
- 全部端点 ``@login_required``（C6），成功 ``{"ok":true,"data":...}``，
  失败 ``{"ok":false,"error":...,"failure_code":...,"retryable":...}``；
- 分页沿用 C5 ``{total,limit,offset}``；所有响应经 ``redact_response`` 脱敏。
"""
from __future__ import annotations

import logging
from typing import Any, Dict, Optional, Tuple

from flask import Blueprint, Response, jsonify, request
from flask_login import current_user, login_required

from backend.exceptions import (
    AppException, BadRequestException, NotFoundException, PermissionException,
)
from services.audit_service import AuditService
from services.authorization_service import AuthorizationService
from services.batch_aggregation_service import BatchAggregationService
from services.batch_contracts import DEFAULT_LIMIT, DEFAULT_WINDOW_DAYS
from services.batch_failure import UNSUPPORTED_MESSAGE, unsupported
from services.batch_orchestrator import (
    BatchConfirmRequired, BatchCredentialError, BatchNotRunning,
    BatchOrchestrator, batch_registry,
)
from services.batch_redaction import redact_for_audit, redact_response
from services.batch_target_resolver import BatchTargetResolver, BatchUnsupportedError

log = logging.getLogger(__name__)

batch_bp = Blueprint('task_batch', __name__, url_prefix='/api/tasks')


# ── 统一响应包装（C6 兼容） ──────────────────────────────────────────────────

def _ok(data: Any, status_code: int = 200) -> Tuple[Response, int]:
    """成功响应：``{"ok":true,"data":...}``，并做出口脱敏。"""
    return jsonify({"ok": True, "data": redact_response(data)}), status_code


def _fail(message: str, status_code: int = 400,
          failure_code: str = "unknown", retryable: bool = False) -> Tuple[Response, int]:
    """失败响应：``{"ok":false,"error":...}``（C6）+ 批次分类码。"""
    return jsonify({
        "ok": False,
        "error": redact_for_audit(message),
        "failure_code": failure_code,
        "retryable": bool(retryable),
    }), status_code


def _error_from_exception(exc: Exception) -> Tuple[Response, int]:
    """把内部异常映射为统一 HTTP 响应；绝不透传原始 kubectl 错误文本。"""
    if isinstance(exc, BatchUnsupportedError):
        return _fail(exc.message or UNSUPPORTED_MESSAGE, 400, "unsupported", False)
    if isinstance(exc, BatchCredentialError):
        from services.batch_failure import credential_invalid
        failure = credential_invalid()
        return _fail(failure.failure_message, 400, "credential_invalid", False)
    if isinstance(exc, BatchConfirmRequired):
        return _fail("跨 namespace 或命中数量超上限，请确认后重新提交", 409,
                     "unknown", False)
    if isinstance(exc, BatchNotRunning):
        return _fail("批次仍在 running，禁止重试", 409, "unknown", False)
    if isinstance(exc, AppException):
        return _fail(exc.message, exc.status_code)
    if isinstance(exc, ValueError):
        return _fail(redact_for_audit(str(exc)), 400, "unknown", False)
    log.warning("[batch] 未分类异常: %s", redact_for_audit(str(exc)))
    return _fail("批次请求处理失败", 500, "unknown", False)


# ── 依赖装配（惰性，便于契约测试替换） ───────────────────────────────────────

def _aggregation_service() -> BatchAggregationService:
    return BatchAggregationService(audit_callback=_write_audit)


def _write_audit(user_id: Any, action: str, resource_type: str,
                 resource_id: str, details: str) -> None:
    """三级审计写 ``audit_logs``（复用 AuditService.log_event）。"""
    try:
        AuditService.log_event(int(user_id or 0), action, resource_type,
                               str(resource_id), redact_for_audit(details))
    except Exception as exc:  # 审计失败不阻断批次主链路
        log.warning("[batch] 审计写入失败: %s", redact_for_audit(str(exc)))


def _new_orchestrator() -> BatchOrchestrator:
    """构造编排器；凭据/权限校验由 ``make_runner`` / ``AuthorizationService`` 承担。"""
    return BatchOrchestrator(
        user_id=int(getattr(current_user, "id", 0) or 0),
        actor=current_user,
        resolver=BatchTargetResolver(),
        aggregation_service=_aggregation_service(),
        audit_callback=_write_audit,
    )


def _check_cluster(cluster: str) -> Optional[Tuple[Response, int]]:
    """集群级权限（Q-05：维持集群 + namespace 两级，不扩展）。"""
    err, _code = AuthorizationService.require_cluster_access(current_user, cluster)
    if err:
        raise PermissionException(err.get("error") or "无权访问此集群")
    return None


def _check_namespaces(cluster: str, filter_value: Dict[str, Any]) -> None:
    """namespace 级权限：显式列出的每个 namespace 都校验。"""
    namespaces = filter_value.get("namespace") or []
    if not namespaces:
        return  # -A 跨 namespace 由「显式确认」+ 集群级权限共同约束
    for namespace in namespaces:
        if str(namespace) in ("*", "all"):
            continue
        err, _code = AuthorizationService.require_namespace_access(
            current_user, cluster, str(namespace))
        if err:
            raise PermissionException(err.get("error") or "无权访问该 namespace")


def _orchestrator_for(batch_id: str) -> Optional[BatchOrchestrator]:
    """先查进程内注册表；进程重启后从 ``task_logs`` 恢复（P0-14）。"""
    orchestrator = batch_registry.get(batch_id)
    if orchestrator is not None:
        return orchestrator
    recovered = _new_orchestrator()
    if recovered.resume_from_db(batch_id):
        batch_registry.register(recovered)
        return recovered
    return None


# ── E-01 目标展开预览 ───────────────────────────────────────────────────────

@batch_bp.route('/targets/preview', methods=['POST'])
@login_required
def preview_targets():
    """``POST /api/tasks/targets/preview`` → 6 维筛选展开预览。"""
    try:
        payload = request.get_json(silent=True) or {}
        cluster = str(payload.get("cluster") or "").strip()
        if not cluster:
            raise BadRequestException("cluster 必填")
        _check_cluster(cluster)
        filter_value = BatchTargetResolver.normalize_filter(payload.get("filter") or {})
        _check_namespaces(cluster, filter_value)
        limit = payload.get("limit")
        resolver = BatchTargetResolver()
        preview = resolver.preview(filter_value, cluster, current_user,
                                   limit=int(limit) if limit else None)
        return _ok(preview)
    except Exception as exc:
        return _error_from_exception(exc)


# ── E-02 / E-03 批次创建与列表 ───────────────────────────────────────────────

@batch_bp.route('/batches', methods=['POST'])
@login_required
def create_batch():
    """``POST /api/tasks/batches`` → 创建批次（幂等键命中返回既有 batch_id）。"""
    try:
        payload = request.get_json(silent=True) or {}
        cluster = str(payload.get("cluster") or "").strip()
        if not cluster:
            raise BadRequestException("cluster 必填")
        _check_cluster(cluster)
        filter_value = BatchTargetResolver.normalize_filter(payload.get("filter") or {})
        _check_namespaces(cluster, filter_value)
        orchestrator = _new_orchestrator()
        batch_id = orchestrator.create_batch(payload)
        batch_registry.register(orchestrator)
        return _ok(orchestrator.describe_creation(), 200)
    except Exception as exc:
        return _error_from_exception(exc)


@batch_bp.route('/batches', methods=['GET'])
@login_required
def list_batches():
    """``GET /api/tasks/batches`` → C5 分页形状。"""
    try:
        result = _aggregation_service().list_batches(
            limit=request.args.get("limit", DEFAULT_LIMIT),
            offset=request.args.get("offset", 0),
            window_days=int(request.args.get("window_days", DEFAULT_WINDOW_DAYS)),
        )
        return _ok(result)
    except Exception as exc:
        return _error_from_exception(exc)


# ── E-04 / E-05 / E-06 详情 / 进度 / 逐目标结果 ─────────────────────────────

@batch_bp.route('/batches/<batch_id>', methods=['GET'])
@login_required
def get_batch(batch_id: str):
    """``GET /api/tasks/batches/<batch_id>``。"""
    try:
        detail = _aggregation_service().get_batch_detail(batch_id)
        if detail is None:
            raise NotFoundException("批次不存在")
        return _ok(detail)
    except Exception as exc:
        return _error_from_exception(exc)


@batch_bp.route('/batches/<batch_id>/progress', methods=['GET'])
@login_required
def get_progress(batch_id: str):
    """``GET /api/tasks/batches/<batch_id>/progress``（2 秒轮询数据源）。"""
    try:
        progress = _aggregation_service().get_progress(batch_id)
        if progress is None:
            raise NotFoundException("批次不存在")
        return _ok(progress)
    except Exception as exc:
        return _error_from_exception(exc)


@batch_bp.route('/batches/<batch_id>/results', methods=['GET'])
@login_required
def get_results(batch_id: str):
    """``GET /api/tasks/batches/<batch_id>/results``（全部脱敏）。"""
    try:
        result = _aggregation_service().get_results(
            batch_id,
            limit=request.args.get("limit", DEFAULT_LIMIT),
            offset=request.args.get("offset", 0),
            status=request.args.get("status", ""),
            failure_code=request.args.get("failure_code", ""),
        )
        if result is None:
            raise NotFoundException("批次不存在")
        return _ok(result)
    except Exception as exc:
        return _error_from_exception(exc)


# ── E-07 / E-08 取消 / 仅失败目标重试 ───────────────────────────────────────

@batch_bp.route('/batches/<batch_id>/cancel', methods=['POST'])
@login_required
def cancel_batch(batch_id: str):
    """``POST /api/tasks/batches/<batch_id>/cancel``（幂等）。"""
    try:
        orchestrator = _orchestrator_for(batch_id)
        if orchestrator is None:
            raise NotFoundException("批次不存在")
        return _ok(orchestrator.cancel())
    except Exception as exc:
        return _error_from_exception(exc)


@batch_bp.route('/batches/<batch_id>/retry', methods=['POST'])
@login_required
def retry_batch(batch_id: str):
    """``POST /api/tasks/batches/<batch_id>/retry``（仅失败目标，新建子 run）。"""
    try:
        orchestrator = _orchestrator_for(batch_id)
        if orchestrator is None:
            raise NotFoundException("批次不存在")
        payload = request.get_json(silent=True) or {}
        only_failed = bool(payload.get("only_failed", True))
        target_keys = payload.get("target_keys") or []
        if not only_failed:
            raise BadRequestException("仅支持 only_failed=true 的重试")
        return _ok(orchestrator.retry_only_failed(target_keys))
    except Exception as exc:
        return _error_from_exception(exc)


# ── E-09 / E-10 / E-11 双维聚合 / 重算 / 导出 ───────────────────────────────

@batch_bp.route('/aggregations', methods=['GET'])
@login_required
def get_aggregations():
    """``GET /api/tasks/aggregations?dimension=by_target|by_task``。"""
    try:
        result = _aggregation_service().aggregate(
            dimension=request.args.get("dimension", ""),
            batch_id=request.args.get("batch_id", ""),
            window_days=int(request.args.get("window_days", DEFAULT_WINDOW_DAYS)),
            limit=request.args.get("limit", DEFAULT_LIMIT),
            offset=request.args.get("offset", 0),
        )
        return _ok(result)
    except Exception as exc:
        return _error_from_exception(exc)


@batch_bp.route('/aggregations/recompute', methods=['POST'])
@login_required
def recompute_aggregation():
    """``POST /api/tasks/aggregations/recompute``（B-3 幂等重算）。"""
    try:
        payload = request.get_json(silent=True) or {}
        batch_id = str(payload.get("batch_id") or "").strip()
        if not batch_id:
            raise BadRequestException("batch_id 必填")
        result = _aggregation_service().recompute(batch_id)
        if result is None:
            raise NotFoundException("批次不存在")
        return _ok(result)
    except Exception as exc:
        return _error_from_exception(exc)


@batch_bp.route('/aggregations/export', methods=['GET'])
@login_required
def export_aggregations():
    """``GET /api/tasks/aggregations/export`` → 脱敏 CSV/JSON 文件流（P1-03）。"""
    try:
        body, mimetype, filename = _aggregation_service().export(
            dimension=request.args.get("dimension", ""),
            fmt=request.args.get("format", "json"),
            batch_id=request.args.get("batch_id", ""),
            actor_id=getattr(current_user, "id", 0),
        )
        response = Response(body, mimetype=mimetype)
        response.headers["Content-Disposition"] = f'attachment; filename="{filename}"'
        return response
    except Exception as exc:
        return _error_from_exception(exc)


__all__ = ["batch_bp"]
