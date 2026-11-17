#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""K8s 远程批量操作：目标解析器（架构设计 §3.3 / §5.4 / F-05）。

**包装器**：调用冻结的 ``ToolDistributionGateway.expand_targets`` 拿基础 4 键
清单（``cluster_name`` / ``namespace`` / ``pod_name`` / ``container_name``），
再经 ``KubectlExecutor._run(['-A','get','pods','-o','json'])`` 读
``items[].spec.nodeName`` 补齐 node 维度与 labels。既有 ``get_pods`` /
``_pods_from_json`` / ``_ALLOWED_TARGET_TYPES`` **一行不改**。

node 双语义（Q-08）：
- 作为**筛选维度**（``filter.node``）：本次实现，展开为该 node 上的 Pod；
- 作为**执行目标类型**（``filter.resource_type == 'node'``）：仅预留枚举，
  一律抛 :class:`BatchUnsupportedError`（``unsupported`` + ``retryable=false``），
  **绝不静默降级为筛选**。
"""
from __future__ import annotations

import json
import logging
import re
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Tuple

from services.batch_contracts import (
    DEFAULT_TARGET_LIMIT, FILTER_DIMENSIONS, MAX_TARGET_LIMIT, new_target_key,
)
from services.batch_failure import UNSUPPORTED_MESSAGE
from services.batch_redaction import redact_output

log = logging.getLogger(__name__)

# 名称匹配器：只允许安全字符，禁止任意正则回溯（PRD §5.2）
_NAME_PATTERN_ALLOWED = re.compile(r"^[A-Za-z0-9._*?\-]+$")
_MAX_NAME_PATTERN_LEN = 128
_MAX_WILDCARDS = 8


class BatchUnsupportedError(ValueError):
    """``resource_type='node'`` 直连执行等本迭代未实现能力的拒绝信号。"""

    def __init__(self, message: str = UNSUPPORTED_MESSAGE):
        super().__init__(message)
        self.message = message
        self.failure_code = "unsupported"
        self.retryable = False


def normalize_filter(raw: Mapping[str, Any]) -> Dict[str, Any]:
    """规范化 6 维筛选条件；维度间 AND、同维度多值 OR。"""
    source = dict(raw or {})
    normalized: Dict[str, Any] = {}
    for dimension in ("node", "namespace", "pod"):
        value = source.get(dimension, [])
        if isinstance(value, str):
            value = [value] if value else []
        elif isinstance(value, (list, tuple, set)):
            value = [str(item) for item in value if item]
        else:
            value = []
        normalized[dimension] = value
    normalized["label_selector"] = str(source.get("label_selector") or "").strip()
    normalized["name_pattern"] = str(source.get("name_pattern") or "").strip()
    normalized["resource_type"] = str(source.get("resource_type") or "pod").strip().lower()
    return normalized


def compile_name_pattern(pattern: str) -> Optional[re.Pattern]:
    """把受限 glob 编译为线性正则；非法/超长/过多通配一律拒绝。"""
    if not pattern:
        return None
    if len(pattern) > _MAX_NAME_PATTERN_LEN:
        raise ValueError("name_pattern 过长")
    if not _NAME_PATTERN_ALLOWED.fullmatch(pattern):
        raise ValueError("name_pattern 含非法字符，仅允许字母数字 . _ * ? -")
    if pattern.count("*") + pattern.count("?") > _MAX_WILDCARDS:
        raise ValueError("name_pattern 通配符过多")
    parts: List[str] = []
    for char in pattern:
        if char == "*":
            parts.append("[A-Za-z0-9._-]*")
        elif char == "?":
            parts.append("[A-Za-z0-9._-]")
        else:
            parts.append(re.escape(char))
    return re.compile(r"\A" + "".join(parts) + r"\Z")


def _parse_pod_spec_json(out: str) -> Dict[Tuple[str, str], Dict[str, Any]]:
    """解析 ``kubectl -A get pods -o json`` → ``(ns,pod) -> {node,labels}``。"""
    try:
        payload = json.loads(out or "")
    except (TypeError, ValueError, json.JSONDecodeError):
        return {}
    items = payload.get("items") if isinstance(payload, dict) else None
    if not isinstance(items, list):
        return {}
    mapping: Dict[Tuple[str, str], Dict[str, Any]] = {}
    for item in items:
        if not isinstance(item, dict):
            continue
        meta = item.get("metadata") or {}
        namespace = str(meta.get("namespace") or "default")
        pod = str(meta.get("name") or "")
        if not pod:
            continue
        spec = item.get("spec") or {}
        labels = meta.get("labels") if isinstance(meta.get("labels"), dict) else {}
        mapping[(namespace, pod)] = {
            "node": str(spec.get("nodeName") or "-"),
            # 标签值可能含敏感信息，统一经 batch_redaction 扫描
            "labels": {str(k): redact_output(str(v)) for k, v in labels.items()},
        }
    return mapping


class BatchTargetResolver:
    """6 维目标解析器（组合 / 包装，不继承、不改既有函数）。"""

    def __init__(
        self,
        runner: Any = None,
        gateway: Any = None,
        runner_factory: Optional[Callable[[str], Tuple[Any, Optional[str]]]] = None,
        namespace_authorizer: Optional[Callable[[Any, str, str], Tuple[Any, int]]] = None,
    ):
        self._runner = runner
        self._gateway = gateway
        self._runner_factory = runner_factory
        self._namespace_authorizer = namespace_authorizer
        self._node_map: Dict[Tuple[str, str], Dict[str, Any]] = {}

    # ── 依赖解析（惰性导入，避免与 api 层形成循环导入） ──────────────────────

    @staticmethod
    def normalize_filter(raw: Mapping[str, Any]) -> Dict[str, Any]:
        """规范化 6 维筛选条件（供编排器复用）。"""
        return normalize_filter(raw)

    def set_runner(self, runner: Any) -> None:
        """批次级注入已解析的 executor（同一批次内复用，不逐目标解析）。"""
        self._runner = runner
        self._node_map = {}

    def _resolve_runner(self, cluster: str) -> Any:
        if self._runner is not None:
            return self._runner
        factory = self._runner_factory
        if factory is None:
            from backend.app_context import make_runner
            factory = make_runner
        runner, err = factory(cluster)
        if err or runner is None:
            raise RuntimeError(str(err or "集群凭据解析失败"))
        self._runner = runner
        return runner

    def _resolve_gateway(self) -> Any:
        if self._gateway is not None:
            return self._gateway
        from services.tool_distribution_gateway import tool_distribution_gateway
        self._gateway = tool_distribution_gateway
        return self._gateway

    # ── node 归属补齐（F-05：既有返回结构均无 node 字段） ─────────────────────

    def _node_map_from_spec(self, cluster: str = "") -> Dict[Tuple[str, str], Dict[str, Any]]:
        """经全局信号量的 ``_run`` 读 ``spec.nodeName``，零改动既有函数。"""
        if self._node_map:
            return self._node_map
        runner = self._resolve_runner(cluster)
        rc, out, _stderr = runner._run(["-A", "get", "pods", "-o", "json"], timeout=20)
        if rc != 0:
            log.warning("%s node 归属查询失败(rc=%s)，node 维度以 '-' 兜底", "[batch]", rc)
            return {}
        self._node_map = _parse_pod_spec_json(out)
        return self._node_map

    # ── 包装 expand_targets（冻结函数，签名与 _ALLOWED_TARGET_TYPES 均不改） ──

    def expand_targets_wrapper(self, filter_value: Mapping[str, Any],
                               cluster: str, actor: Any) -> List[Dict[str, Any]]:
        """调用 ``expand_targets`` 拿基础 4 键清单；不改其签名。"""
        gateway = self._resolve_gateway()
        base_filter = normalize_filter(filter_value)
        pods = base_filter["pod"]
        label_selector = base_filter["label_selector"]
        namespaces = base_filter["namespace"]
        cross_namespace = (not namespaces) or any(
            str(item) in ("*", "all") for item in namespaces)

        if pods:
            pod_payload = [
                {
                    "cluster_name": cluster,
                    "namespace": str(item).split("/")[0] if "/" in str(item) else (
                        namespaces[0] if namespaces else "default"),
                    "pod_name": str(item).split("/")[-1],
                    "container_name": "",
                }
                for item in pods
            ]
            return list(gateway.expand_targets(
                target_type="pods", cluster=cluster, pods=pod_payload, actor=actor))

        expanded: List[Dict[str, Any]] = []
        if cross_namespace and label_selector:
            # selector 模式 -A 跨 namespace，由 expand_targets 内部 -l 处理
            expanded.extend(gateway.expand_targets(
                target_type="selector", cluster=cluster, namespace="",
                label_selector=label_selector, actor=actor))
        elif cross_namespace:
            runner = self._resolve_runner(cluster)
            all_namespaces = runner.get_namespaces() or ["default"]
            for namespace in all_namespaces:
                expanded.extend(gateway.expand_targets(
                    target_type="namespace", cluster=cluster,
                    namespace=namespace, actor=actor))
        else:
            for namespace in namespaces:
                if label_selector:
                    expanded.extend(gateway.expand_targets(
                        target_type="selector", cluster=cluster,
                        namespace=namespace, label_selector=label_selector,
                        actor=actor))
                else:
                    expanded.extend(gateway.expand_targets(
                        target_type="namespace", cluster=cluster,
                        namespace=namespace, actor=actor))
        return expanded

    # ── 6 维 AND 筛选 / 去重 / 上限 / 预览 ────────────────────────────────────

    def _target_key(self, target: Mapping[str, Any]) -> str:
        return new_target_key(
            target.get("cluster", ""), target.get("node", ""),
            target.get("namespace", ""), target.get("pod", ""),
            target.get("container", ""),
        )

    def _dedupe_and_cap(self, targets: Iterable[Dict[str, Any]],
                        limit: int) -> Tuple[List[Dict[str, Any]], int, bool]:
        """按 ``target_key`` 去重并按上限截断；返回 (清单, 去重数, 是否截断)。"""
        seen: Dict[str, Dict[str, Any]] = {}
        order: List[str] = []
        deduplicated = 0
        for target in targets:
            key = target["target_key"]
            if key in seen:
                deduplicated += 1
                continue
            seen[key] = target
            order.append(key)
        truncated = len(order) > limit
        selected = [seen[key] for key in order[:limit]]
        return selected, deduplicated, truncated

    def resolve(self, filter_value: Mapping[str, Any], cluster: str,
                actor: Any = None, limit: int = DEFAULT_TARGET_LIMIT) -> List[Dict[str, Any]]:
        """解析出可执行目标清单（每个目标最终都是 pod/container 执行单元）。"""
        cap = max(1, min(int(limit or DEFAULT_TARGET_LIMIT), MAX_TARGET_LIMIT))
        filter_normalized = normalize_filter(filter_value)

        # Q-08：node 作执行目标类型仅预留，绝不静默降级为筛选
        if filter_normalized["resource_type"] == "node":
            raise BatchUnsupportedError()

        name_matcher = compile_name_pattern(filter_normalized["name_pattern"])
        node_map = self._node_map_from_spec(cluster)
        base = self.expand_targets_wrapper(filter_normalized, cluster, actor)

        # deployment/statefulset/daemonset 作为筛选来源，最终展开为 pod
        workload_prefixes = self._workload_prefixes(filter_normalized, cluster)

        candidates: List[Dict[str, Any]] = []
        for item in base:
            namespace = str(item.get("namespace") or "default")
            pod = str(item.get("pod_name") or "")
            container = str(item.get("container_name") or "")
            if not pod:
                continue
            spec = node_map.get((namespace, pod), {})
            node = str(spec.get("node") or "-")
            labels = dict(spec.get("labels") or {})

            # 6 维 AND：node / namespace / pod / label_selector / name_pattern / resource_type
            if filter_normalized["node"] and node not in filter_normalized["node"]:
                continue
            if filter_normalized["namespace"] and not any(
                    str(ns) in ("*", "all") for ns in filter_normalized["namespace"]):
                if namespace not in [str(ns) for ns in filter_normalized["namespace"]]:
                    continue
            if filter_normalized["pod"]:
                pod_names = [str(item).split("/")[-1] for item in filter_normalized["pod"]]
                if pod not in pod_names:
                    continue
            if name_matcher is not None and not name_matcher.fullmatch(pod):
                continue
            if not self._match_label_selector(filter_normalized["label_selector"], labels):
                continue
            if workload_prefixes and not any(pod.startswith(prefix) for prefix in workload_prefixes):
                continue

            target = {
                "cluster": str(item.get("cluster_name") or cluster),
                "node": node,
                "namespace": namespace,
                "pod": pod,
                "container": container,
                "labels": labels,
                "resource_type": "pod",
            }
            target["target_key"] = new_target_key(
                target["cluster"], target["node"], target["namespace"],
                target["pod"], target["container"])
            candidates.append(target)

        selected, _dedup_count, _truncated = self._dedupe_and_cap(candidates, cap)
        return selected

    @staticmethod
    def _match_label_selector(selector: str, labels: Mapping[str, str]) -> bool:
        """``k=v`` / ``k`` 存在性 / 逗号分隔 AND 的应用层校验。

        kubectl 侧 ``-l`` 已由 ``expand_targets`` 执行；这里做二次确认，
        避免 ``pods`` 模式（无 ``-l``）下漏筛。
        """
        if not selector:
            return True
        for clause in selector.split(","):
            clause = clause.strip()
            if not clause:
                continue
            if "=" in clause:
                key, value = clause.split("=", 1)
                if str(labels.get(key.strip(), "")) != value.strip():
                    return False
            elif clause.startswith("!"):
                if clause[1:].strip() in labels:
                    return False
            elif clause.strip() not in labels:
                return False
        return True

    def _workload_prefixes(self, filter_value: Mapping[str, Any],
                           cluster: str) -> List[str]:
        """把 workload 资源类型展开为 pod 名称前缀（筛选来源 → 执行单元）。"""
        resource_type = filter_value.get("resource_type")
        if resource_type not in ("deployment", "statefulset", "daemonset"):
            return []
        plural = {
            "deployment": "deployments",
            "statefulset": "statefulsets",
            "daemonset": "daemonsets",
        }[resource_type]
        try:
            runner = self._resolve_runner(cluster)
            rc, out, _stderr = runner._run(["-A", "get", plural, "-o", "json"], timeout=20)
            if rc != 0:
                return []
            payload = json.loads(out or "{}")
            items = payload.get("items", []) if isinstance(payload, dict) else []
            return [f"{str(item.get('metadata', {}).get('name', ''))}-"
                    for item in items if isinstance(item, dict) and item.get("metadata", {}).get("name")]
        except (TypeError, ValueError, json.JSONDecodeError, AttributeError):
            return []

    def preview(self, filter_value: Mapping[str, Any], cluster: str,
                actor: Any = None, limit: int = DEFAULT_TARGET_LIMIT) -> Dict[str, Any]:
        """E-01 展开预览：``{targets,total,deduplicated,truncated,requires_confirm}``。"""
        cap = max(1, min(int(limit or DEFAULT_TARGET_LIMIT), MAX_TARGET_LIMIT))
        filter_normalized = normalize_filter(filter_value)
        if filter_normalized["resource_type"] == "node":
            raise BatchUnsupportedError()

        # 预览需要知道「展开前」的数量以计算去重与截断，故用 cap+1 扫描
        unlimited = self.resolve(filter_normalized, cluster, actor,
                                 limit=MAX_TARGET_LIMIT)
        total = len(unlimited)
        selected, deduplicated, truncated = self._dedupe_and_cap(unlimited, cap)
        cross_namespace = (not filter_normalized["namespace"]) or any(
            str(item) in ("*", "all") for item in filter_normalized["namespace"])
        requires_confirm = bool(cross_namespace or total > cap)
        return {
            "targets": selected,
            "total": total,
            "deduplicated": deduplicated,
            "truncated": truncated or total > cap,
            "requires_confirm": requires_confirm,
        }


__all__ = [
    "BatchUnsupportedError", "BatchTargetResolver", "normalize_filter",
    "compile_name_pattern",
]
