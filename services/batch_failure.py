#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""K8s 远程批量操作：失败分类码纯映射（架构设计 §6.5）。

以 ``backend/cli/error_mapper.py`` 的 ``MappedError.code`` 为分类输入，以
``backend/exceptions.py`` 的 ``AppException`` 为 HTTP 异常出口。本模块**只做
映射表 + 补充判定**，不定义第三套错误码常量类、不透传 ``MappedError.detail``。

``failure_code`` 是 PRD 规定的 8 个**语义标签**（不是错误码体系）。
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Dict, Optional

from backend.cli.error_mapper import ErrorCode as MapperErrorCode
from backend.cli.error_mapper import ErrorMapper, MappedError
from services.batch_contracts import FAILURE_CODES
from services.batch_redaction import redact_for_audit

# MappedError.code → failure_code 纯映射（不引入新常量类）
_CODE_TO_FAILURE: Dict[str, str] = {
    MapperErrorCode.POD_NOT_FOUND: "target_not_found",
    MapperErrorCode.NAMESPACE_NOT_FOUND: "target_not_found",
    MapperErrorCode.PERMISSION_DENIED: "forbidden",
    MapperErrorCode.CONNECTION_FAILED: "connection_lost",
    MapperErrorCode.CLUSTER_UNREACHABLE: "connection_lost",
    MapperErrorCode.TIMEOUT: "timeout",
    MapperErrorCode.ARTHAS_NOT_CONNECTED: "connection_lost",
    MapperErrorCode.ARTHAS_COMMAND_FAILED: "unknown",
}

# 强制 retryable=false（S4/S10/S11/S8/TC-04）
_FORCED_NON_RETRYABLE: frozenset[str] = frozenset({
    "target_not_found", "forbidden", "credential_invalid",
    "cancelled", "unsupported",
})

UNSUPPORTED_MESSAGE: str = (
    "本迭代不支持 node 直连执行，请改用 node 作为筛选条件"
)

# 中文提示 + 建议动作（P1-06，前端 error-notification.js 复用同一语义）
_FAILURE_ADVICE: Dict[str, Dict[str, str]] = {
    "target_not_found": {
        "message": "目标不存在或已被删除",
        "suggestion": "不重试该目标；请复核目标快照并重新展开预览后再下发",
    },
    "forbidden": {
        "message": "权限不足（RBAC 拒绝）",
        "suggestion": "不重试该目标；请联系管理员补充集群 / namespace 的 RBAC 权限",
    },
    "connection_lost": {
        "message": "连接中断或集群不可达",
        "suggestion": "可有限重试该目标；请检查集群 API Server 与目标 Pod 网络",
    },
    "timeout": {
        "message": "单目标执行超时",
        "suggestion": "可重试该目标；请检查命令耗时或调大单目标超时（默认 60s）",
    },
    "credential_invalid": {
        "message": "集群凭据失效或 context 不存在",
        "suggestion": "整批快速失败，不逐目标重试；请管理员更新 kubeconfig / context 配置",
    },
    "cancelled": {
        "message": "批次或目标已被取消",
        "suggestion": "取消不重试；如需继续请新建批次",
    },
    "unsupported": {
        "message": UNSUPPORTED_MESSAGE,
        "suggestion": "不重试；请把 node 作为筛选条件展开为该节点上的 Pod 后重新下发",
    },
    "unknown": {
        "message": "未知执行失败",
        "suggestion": "请查看该目标的 log_ref 与审计记录定位原因",
    },
}


@dataclass(frozen=True)
class Failure:
    """统一失败分类结果（脱敏）。"""
    failure_code: str
    failure_message: str
    retryable: bool
    suggestion: str
    mapped_code: str = ""

    def as_dict(self) -> Dict[str, Any]:
        return {
            "failure_code": self.failure_code,
            "failure_message": self.failure_message,
            "retryable": self.retryable,
            "suggestion": self.suggestion,
        }


def _build(failure_code: str, retryable: bool, mapped_code: str = "",
           extra_message: str = "") -> Failure:
    """构造脱敏 Failure；绝不拼接 ``MappedError.detail``。"""
    if failure_code not in FAILURE_CODES:
        failure_code = "unknown"
    advice = _FAILURE_ADVICE[failure_code]
    message = advice["message"]
    if extra_message:
        # extra_message 只允许是编排器生成的脱敏上下文，仍需再脱敏一次
        message = f"{message}：{redact_for_audit(extra_message)}"
    if failure_code in _FORCED_NON_RETRYABLE:
        retryable = False
    return Failure(
        failure_code=failure_code,
        failure_message=redact_for_audit(message),
        retryable=bool(retryable),
        suggestion=advice["suggestion"],
        mapped_code=mapped_code,
    )


def classify(mapped_error: MappedError, context: Optional[Dict[str, Any]] = None) -> Failure:
    """``MappedError.code → Failure`` 纯映射。

    ``retryable`` 直接沿用 ``MappedError.retryable``，仅对
    ``forbidden`` / ``target_not_found`` / ``unsupported`` 等强制 ``false``。
    ``MappedError.detail``（原始 kubectl 错误文本）**绝不**进入返回值。
    """
    code = getattr(mapped_error, "code", "") or ""
    failure_code = _CODE_TO_FAILURE.get(code, "unknown")
    retryable = bool(getattr(mapped_error, "retryable", False))
    del context  # 预留上下文，当前不参与分类，避免透传原始错误文本
    return _build(failure_code, retryable, mapped_code=code)


def classify_kubectl(stderr: str, returncode: int,
                     timeout_msg: str = "") -> Failure:
    """从 kubectl 原始输出直接分类（组合复用 ``ErrorMapper``）。"""
    mapped = ErrorMapper.map_kubectl_error(stderr or "", returncode, timeout_msg)
    return classify(mapped)


def unsupported(message: str = "") -> Failure:
    """``resource_type='node'`` 直连执行：**绝不静默降级为筛选**。"""
    return _build("unsupported", False, extra_message=message or UNSUPPORTED_MESSAGE)


def cancelled() -> Failure:
    """取消传播产生的目标终态。"""
    return _build("cancelled", False)


def credential_invalid(message: str = "") -> Failure:
    """``make_runner`` 返回 err → 整批快速失败（S11）。"""
    return _build("credential_invalid", False, extra_message=message)


def connection_lost(message: str = "") -> Failure:
    """连接中断（S3），retryable=true。"""
    return _build("connection_lost", True, extra_message=message)


def timeout(message: str = "") -> Failure:
    """单目标 / 批次超时（S5），retryable=true。"""
    return _build("timeout", True, extra_message=message)


def target_not_found(message: str = "") -> Failure:
    """目标不存在（S10），retryable=false。"""
    return _build("target_not_found", False, extra_message=message)


def forbidden(message: str = "") -> Failure:
    """权限不足（S4），retryable=false。"""
    return _build("forbidden", False, extra_message=message)


def unknown(message: str = "") -> Failure:
    """兜底分类，retryable=false。"""
    return _build("unknown", False, extra_message=message)


__all__ = [
    "Failure", "UNSUPPORTED_MESSAGE", "classify", "classify_kubectl",
    "unsupported", "cancelled", "credential_invalid", "connection_lost",
    "timeout", "target_not_found", "forbidden", "unknown",
]
