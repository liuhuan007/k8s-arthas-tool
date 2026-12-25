#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""K8s 远程批量操作：脱敏单一入口（架构设计 §7.2 / §7.3）。

五处执行点（入口响应含 C1 / 落库 / 审计详情 / 导出 / Evidence）统一调用本
模块；内部**组合调用**冻结的 ``SafetyService.mask_sensitive_output``，并补三类
既有规则未覆盖的敏感项：kubeconfig 路径、connection_id、命令内嵌密钥。

本模块**不修改** ``safety_service.py`` 与 ``run_log_store.py`` 的定义；落库前
脱敏由 ``BatchOrchestrator._persist_one`` 在调用 ``build_result_payload`` 之前
完成（调用侧适配），因此 preview 与 ``log_ref`` 文件同时脱敏。
"""
from __future__ import annotations

import os
import re
from typing import Any, Dict, Iterable, List, Mapping, Tuple

from services.safety_service import SafetyService

# 脱敏占位符：C1 保留 kubeconfig 字段名、替换值，**不含内容、不含路径**
MASKED_KUBECONFIG: str = "***MASKED***"
MASKED_SECRET: str = "***MASKED***"
MASKED_PATH: str = "[PATH_REDACTED]"
MASKED_CONNECTION_ID: str = "[CONNECTION_ID_REDACTED]"

# C1 字段白名单投影（api/clusters.py:82-95 使用）
CLUSTER_WHITELIST_FIELDS: Tuple[str, ...] = ("id", "name", "context", "kubeconfig")

# 递归响应投影中需要整键丢弃的敏感字段（绝不外泄）
_FORBIDDEN_KEYS: frozenset[str] = frozenset({
    "connection_id", "connection_snapshot", "capability_snapshot",
    "client_key_data", "client_certificate_data", "private_key",
    "mcp_token", "model_api_key", "stable_scope", "raw_stdout", "raw_stderr",
})

# IPv4 脱敏开关（PRD §5.5「按配置保留网段/占位」，默认沿用既有行为）
REDACT_IPV4: bool = os.getenv("K8S_ARTHAS_BATCH_REDACT_IPV4", "1") != "0"

# ── 补三类规则（F-09：mask_sensitive_output 未覆盖） ────────────────────────

# ① kubeconfig 宿主绝对路径 / 用户名 / 密钥文件名
KUBECONFIG_PATH_PATTERNS: Tuple[re.Pattern, ...] = (
    # Windows: C:\Users\alice\.kube\config / ...\config-performance
    re.compile(r"[A-Za-z]:\\[^\s'\"<>|]*?(?:\.kube|kubeconfig|config)[^\s'\"<>|]*", re.IGNORECASE),
    # POSIX: /home/alice/.kube/config、/root/.kube/config、/etc/kubernetes/admin.conf
    re.compile(r"/(?:home|Users|root|etc|var|opt|tmp)/[^\s'\"<>|]*?(?:\.kube|kubeconfig|admin\.conf)[^\s'\"<>|]*", re.IGNORECASE),
    # 裸相对路径形式 .kube/config、xxx.kubeconfig
    re.compile(r"(?<![\w.])\.kube[\\/][^\s'\"<>|]+", re.IGNORECASE),
    re.compile(r"[\w.-]+\.kubeconfig\b", re.IGNORECASE),
    # --kubeconfig 参数（路径本身绝不外泄）
    re.compile(r"--kubeconfig[=\s]+[^\s'\"<>]+", re.IGNORECASE),
)

# ② connection_id: {cluster}/{ns}/{pod}@u<id>
CONNECTION_ID_PATTERN: re.Pattern = re.compile(
    r"\b[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+@u\d+\b"
)

# ③ 命令内嵌密钥（--token= / --password= / -Dsecret / Bearer / api_key=）
INLINE_SECRET_PATTERNS: Tuple[Tuple[re.Pattern, str], ...] = (
    (re.compile(r"(--(?:token|password|api[_-]?key|secret|access[_-]?key)\s*=\s*)(?!\*\*\*)[^\s'\"&;]+", re.IGNORECASE), r"\1" + MASKED_SECRET),
    (re.compile(r"(-D(?:secret|password|token|api[_-]?key)\s*[=:]\s*)(?!\*\*\*)[^\s'\"&;]+", re.IGNORECASE), r"\1" + MASKED_SECRET),
    (re.compile(r"(Bearer\s+)(?!\*\*\*)[A-Za-z0-9._~+/\-=]{8,}", re.IGNORECASE), r"\1" + MASKED_SECRET),
    (re.compile(r"((?:api[_-]?key|access[_-]?key|secret[_-]?key)\s*[=:]\s*)(?!\*\*\*)[^\s'\"&;,]{4,}", re.IGNORECASE), r"\1" + MASKED_SECRET),
)

# kubeconfig 内容特征（YAML 明文）
_KUBECONFIG_CONTENT_PATTERN: re.Pattern = re.compile(
    r"(?:apiVersion:\s*v1[\s\S]{0,80}?(?:clusters:|current-context:)|"
    r"(?:client-key-data|client-certificate-data)\s*:|(?:current-context)\s*:)",
    re.IGNORECASE,
)

# PEM 私钥块（mask_sensitive_output 已覆盖，探测用）
_PEM_PATTERN: re.Pattern = re.compile(
    r"-----BEGIN (?:RSA |EC |DSA |OPENSSH )?PRIVATE KEY-----"
)

# ── 「绝不外泄」清单：唯一正则集（五处执行点 + 所有扫描测试共用） ─────────────

NEVER_LEAK_PATTERNS: Tuple[Tuple[str, re.Pattern], ...] = (
    ("kubeconfig_content", _KUBECONFIG_CONTENT_PATTERN),
    ("kubeconfig_path_win", KUBECONFIG_PATH_PATTERNS[0]),
    ("kubeconfig_path_posix", KUBECONFIG_PATH_PATTERNS[1]),
    ("kubeconfig_path_relative", KUBECONFIG_PATH_PATTERNS[2]),
    ("kubeconfig_path_filename", KUBECONFIG_PATH_PATTERNS[3]),
    ("kubeconfig_flag", KUBECONFIG_PATH_PATTERNS[4]),
    ("pem_private_key", _PEM_PATTERN),
    ("connection_id", CONNECTION_ID_PATTERN),
    ("inline_secret", re.compile(r"(?:--(?:token|password|api[_-]?key|secret|access[_-]?key)\s*=\s*|-D(?:secret|password|token)\s*[=:]\s*|Bearer\s+)(?!\*\*\*|\[)[^\s'\"&;,]+", re.IGNORECASE)),
    ("token_value", re.compile(r"\b(?:token|password|api[_-]?key)\s*[:=]\s*(?!\*\*\*|\[)[^\s'\"&;,]{4,}", re.IGNORECASE)),
    ("ipv4", re.compile(r"\b\d{1,3}\.\d{1,3}\.\d{1,3}\.\d{1,3}\b")),
)


def _extra_redact(text: str) -> str:
    """在 ``mask_sensitive_output`` 之后补三类规则。"""
    redacted = text
    for pattern in KUBECONFIG_PATH_PATTERNS:
        redacted = pattern.sub(MASKED_PATH, redacted)
    redacted = _KUBECONFIG_CONTENT_PATTERN.sub("[KUBECONFIG_REDACTED]", redacted)
    redacted = CONNECTION_ID_PATTERN.sub(MASKED_CONNECTION_ID, redacted)
    for pattern, replacement in INLINE_SECRET_PATTERNS:
        redacted = pattern.sub(replacement, redacted)
    return redacted


def redact_output(text: Any) -> str:
    """脱敏自由文本（stdout / stderr / message / 日志预览）。

    组合复用 ``SafetyService.mask_sensitive_output``（password/token/api_key/
    PEM/IPv4），再补 kubeconfig 路径 / connection_id / 命令内嵌密钥。
    """
    value = "" if text is None else str(text)
    if not value:
        return ""
    # 顺序：先复用既有 mask_sensitive_output（password/token/api_key/PEM/IPv4），
    # 再执行新增三类规则。既有规则会把 ``--token=abc`` 收敛为 ``token: ***``；
    # 新增规则负责其未覆盖的 ``-Dsecret=`` / ``Bearer xxx`` /
    # ``--kubeconfig <路径>`` / ``connection_id`` 形态。两遍叠加后
    # ``scan_never_leak`` 命中率必须为 0。
    masked = SafetyService.mask_sensitive_output(value)
    if not REDACT_IPV4:
        # 可配置关闭 IPv4 全量替换：还原 mask_sensitive_output 的 IPv4 占位为
        # 网段占位（保留网段语义，不泄露完整地址）。
        masked = masked.replace("***.***.***.***", "[IP_REDACTED]")
    return _extra_redact(masked)


def redact_command(command: Any) -> str:
    """提交前 + 落库前两次调用的**命令脱敏**入口。"""
    return redact_output(command)


def redact_for_audit(detail: Any) -> str:
    """审计详情脱敏：绝不透传 ``MappedError.detail`` 原始 kubectl 文本。"""
    return redact_output(detail)


def scan_never_leak(text: str) -> List[str]:
    """返回命中「绝不外泄」清单的规则名列表；命中率必须为 0。

    用于 TC-17 / TC-22 与导出二次扫描；与 ``NEVER_LEAK_PATTERNS`` 共用同一份
    正则集，避免各执行点各写一套导致漏检。
    """
    value = "" if text is None else str(text)
    hits: List[str] = []
    for name, pattern in NEVER_LEAK_PATTERNS:
        if name == "ipv4" and not REDACT_IPV4:
            continue
        if pattern.search(value):
            hits.append(name)
    return hits


def scan_payload_never_leak(payload: Any) -> List[str]:
    """递归序列化任意响应/导出对象并执行「绝不外泄」扫描。"""
    if isinstance(payload, Mapping):
        chunks: List[str] = []
        for key, value in payload.items():
            chunks.append(str(key))
            chunks.append(_flatten(value))
        return scan_never_leak(" ".join(chunks))
    return scan_never_leak(_flatten(payload))


def _flatten(value: Any) -> str:
    if isinstance(value, Mapping):
        return " ".join(f"{k} {_flatten(v)}" for k, v in value.items())
    if isinstance(value, (list, tuple, set)):
        return " ".join(_flatten(item) for item in value)
    return "" if value is None else str(value)


def redact_response(payload: Any) -> Any:
    """响应体字段白名单投影 + 递归脱敏（C1 与 E-01~E-11 统一入口）。

    - 丢弃 ``_FORBIDDEN_KEYS`` 中的敏感键；
    - 其余字符串值经 :func:`redact_output` 二次脱敏；
    - 保留所有既有键名与结构（严格只做「脱敏」不做「改形状」）。
    """
    if isinstance(payload, Mapping):
        result: Dict[str, Any] = {}
        for key, value in payload.items():
            key_text = str(key)
            if key_text.lower() in _FORBIDDEN_KEYS:
                result[key_text] = MASKED_SECRET
                continue
            result[key_text] = redact_response(value)
        return result
    if isinstance(payload, list):
        return [redact_response(item) for item in payload]
    if isinstance(payload, tuple):
        return [redact_response(item) for item in payload]
    if isinstance(payload, str):
        return redact_output(payload)
    return payload


def project_cluster(cluster: Mapping[str, Any]) -> Dict[str, Any]:
    """C1 唯一被授权变更：``GET /api/clusters`` 的字段白名单投影。

    保留 ``kubeconfig`` **字段名**（前端 ``app-ui.js`` 编辑/测试连接链路依赖
    其存在性），替换值为脱敏占位符；只输出白名单字段，杜绝未来新增敏感字段
    意外外泄。``id`` / ``name`` / ``context`` 保持不变。
    """
    projected: Dict[str, Any] = {}
    for field_name in CLUSTER_WHITELIST_FIELDS:
        if field_name == "kubeconfig":
            projected[field_name] = MASKED_KUBECONFIG
        else:
            value = cluster.get(field_name, "")
            projected[field_name] = redact_output(value) if isinstance(value, str) else value
    return projected


def assert_no_leaks(payload: Any, *, context: str = "") -> None:
    """五处执行点的收口断言：命中任一「绝不外泄」规则立即抛错。"""
    hits = scan_payload_never_leak(payload)
    if hits:
        raise ValueError(f"{context or 'payload'} 命中绝不外泄清单: {sorted(set(hits))}")


__all__ = [
    "MASKED_KUBECONFIG", "MASKED_SECRET", "MASKED_PATH",
    "MASKED_CONNECTION_ID", "CLUSTER_WHITELIST_FIELDS", "REDACT_IPV4",
    "KUBECONFIG_PATH_PATTERNS", "CONNECTION_ID_PATTERN",
    "INLINE_SECRET_PATTERNS", "NEVER_LEAK_PATTERNS",
    "redact_command", "redact_output", "redact_response",
    "redact_for_audit", "project_cluster", "scan_never_leak",
    "scan_payload_never_leak", "assert_no_leaks",
]
