#!/usr/bin/env python3
"""
异常检测引擎 — Phase 6

功能：
  1. P0 预制规则（CPU / 内存 / GC / 线程 / 堆内存）
  2. 后台检测线程每 60 秒执行一次检测
  3. 支持自定义规则（JSON 配置）
  4. 异常事件记录到数据库
  5. WebSocket 实时告警推送
"""

import hashlib
import json
import math
import logging
import threading
import time
from copy import deepcopy
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional, Tuple

from services.agent_harness.runtime_config import evidence_automation_enabled

log = logging.getLogger(__name__)

# ── 严重级别常量 ──────────────────────────────────────────────────────────────
SEVERITY_INFO = "info"
SEVERITY_WARNING = "warning"
SEVERITY_CRITICAL = "critical"
SEVERITY_EMERGENCY = "emergency"

# External deliveries include replay state and session references. Only an
# explicit administrative query may include them in the raw event feed.
_LOCAL_EVENT = "(CASE WHEN json_valid(metrics_json) THEN json_extract(metrics_json, '$.source') END IS NOT 'alertmanager')"

SEVERITY_ORDER = {
    SEVERITY_INFO: 0,
    SEVERITY_WARNING: 1,
    SEVERITY_CRITICAL: 2,
    SEVERITY_EMERGENCY: 3,
}

# ── 比较运算符 ────────────────────────────────────────────────────────────────
OPERATORS = {
    ">": lambda v, t: v > t,
    ">=": lambda v, t: v >= t,
    "<": lambda v, t: v < t,
    "<=": lambda v, t: v <= t,
    "==": lambda v, t: v == t,
    "!=": lambda v, t: v != t,
}

# ── 默认 P0 规则 ─────────────────────────────────────────────────────────────
def _get_nested_value(obj: Any, path: str) -> Optional[float]:
    """从嵌套字典中通过点号路径获取数值。

    Args:
        obj: 嵌套字典数据（如 Pod 指标快照）
        path: 点号分隔的路径（如 "cpu.usagePercent"）

    Returns:
        浮点数值，若路径无效或值非数值则返回 None
    """
    keys = path.split(".")
    current = obj
    for key in keys:
        if isinstance(current, dict):
            current = current.get(key)
        else:
            return None
    if current is None:
        return None
    try:
        value = float(current)
        return value if math.isfinite(value) else None
    except (TypeError, ValueError):
        return None


class AnomalyDetector:
    """异常检测引擎。

    负责：
    - 从数据库加载告警规则
    - 采集最新指标数据（复用已有快照接口）
    - 对每条规则执行阈值检测
    - 将异常事件写入数据库
    - 通过 WebSocket 推送告警通知
    """

    def __init__(self, db=None, metadata_reader=None):
        """初始化异常检测器。

        Args:
            db: Database 实例，延迟传入以避免循环导入
            metadata_reader: 可选的集群元数据读取器，用于解析 Pod owner；
                默认只使用检测快照中已有的元数据，不主动访问集群。
        """
        self._db = db
        self._metadata_reader = metadata_reader
        self._running = False
        self._service_watch = None
        self._thread: Optional[threading.Thread] = None
        self._interval_seconds: int = 60
        # 每个 Pod 和规则保存连续超限的首末观测时间和 Pod UID。
        self._duration_buffers: Dict[str, Tuple[float, float, str]] = {}
        self._duration_lock = threading.Lock()
        # 事件去重窗口（秒）：同一 pod + 同一规则在此窗口内不重复告警
        self._dedup_window: int = 300
        # 主动预检冷却窗口（秒）：同一 Workload + 同一规则 15 分钟内只触发一次
        self._auto_triage_cooldown: int = 900
        self._auto_triage_history: Dict[str, float] = {}
        self._auto_triage_sessions: Dict[str, str] = {}
        self._auto_triage_pending: Dict[str, Dict] = {}
        self._auto_triage_lock = threading.Lock()
        # 合并同一检测周期内先后到达的 Pod 目标，避免只提交首个 Pod。
        self._auto_triage_merge_window: float = 1.0
        # 重启基线仅保存在内存，进程重启后重新建立。
        self._restart_baselines: Dict[tuple[str, str, str, str], int] = {}

    def _get_db(self):
        """延迟获取数据库实例。"""
        if self._db is None:
            from models.db import get_db
            self._db = get_db()
        return self._db

    # ── 规则管理 ──────────────────────────────────────────────────────────────

    def get_all_rules(self) -> List[Dict]:
        """获取所有告警规则（数据库 + 内置默认规则合并）。

        Returns:
            规则列表
        """
        db = self._get_db()
        return db.fetch_all("SELECT * FROM alert_rules ORDER BY created_at DESC")

    def get_rule_by_id(self, rule_id: int) -> Optional[Dict]:
        """根据 ID 获取单条规则。

        Args:
            rule_id: 规则 ID

        Returns:
            规则字典，不存在则返回 None
        """
        db = self._get_db()
        return db.fetch_one(
            "SELECT * FROM alert_rules WHERE id = ?", (rule_id,)
        )

    def create_rule(self, data: Dict) -> int:
        """创建告警规则。

        Args:
            data: 包含规则字段的字典

        Returns:
            新规则的 ID
        """
        db = self._get_db()
        now = datetime.now().isoformat()
        record = {
            "name": data.get("name", "未命名规则"),
            "metric": data.get("metric", ""),
            "operator": data.get("operator", ">"),
            "threshold": float(data.get("threshold", 0)),
            "duration": int(data.get("duration", 0)),
            "severity": data.get("severity", SEVERITY_WARNING),
            "enabled": 1 if data.get("enabled", True) else 0,
            "description": data.get("description", ""),
            "created_by": data.get("created_by", ""),
            "created_at": now,
        }
        rule_id = db.insert("alert_rules", record)
        log.info("告警规则已创建: id=%s name=%s", rule_id, record["name"])
        return rule_id

    def update_rule(self, rule_id: int, data: Dict) -> bool:
        """更新告警规则。

        Args:
            rule_id: 规则 ID
            data: 待更新的字段

        Returns:
            是否更新成功
        """
        db = self._get_db()
        existing = self.get_rule_by_id(rule_id)
        if not existing:
            return False

        allowed_fields = {
            "name", "metric", "operator", "threshold", "duration",
            "severity", "enabled", "description",
        }
        update_data = {}
        for field in allowed_fields:
            if field in data:
                val = data[field]
                if field == "threshold":
                    val = float(val)
                elif field == "duration":
                    val = int(val)
                elif field == "enabled":
                    val = 1 if val else 0
                update_data[field] = val

        if not update_data:
            return False

        db.update("alert_rules", update_data, "id = ?", (rule_id,))
        log.info("告警规则已更新: id=%s", rule_id)
        return True

    def delete_rule(self, rule_id: int) -> bool:
        """删除告警规则。

        Args:
            rule_id: 规则 ID

        Returns:
            是否删除成功
        """
        db = self._get_db()
        existing = self.get_rule_by_id(rule_id)
        if not existing:
            return False
        db.delete("alert_rules", "id = ?", (rule_id,))
        log.info("告警规则已删除: id=%s", rule_id)
        return True

    # ── 事件管理 ──────────────────────────────────────────────────────────────

    def get_events(
        self,
        cluster: str = "",
        namespace: str = "",
        pod: str = "",
        severity: str = "",
        page: int = 1,
        page_size: int = 50,
        include_external: bool = False,
    ) -> Dict:
        """查询异常事件（支持过滤和分页）。

        Args:
            cluster: 集群名过滤
            namespace: 命名空间过滤
            pod: Pod 名过滤
            severity: 严重级别过滤
            page: 页码（从 1 开始）
            page_size: 每页数量

        Returns:
            包含 events 列表和 total 的字典
        """
        db = self._get_db()
        conditions = [] if include_external else [_LOCAL_EVENT]
        params: list = []

        if cluster:
            conditions.append("cluster = ?")
            params.append(cluster)
        if namespace:
            conditions.append("namespace = ?")
            params.append(namespace)
        if pod:
            conditions.append("pod = ?")
            params.append(pod)
        if severity:
            conditions.append("severity = ?")
            params.append(severity)

        where = " AND ".join(conditions) if conditions else "1=1"

        total = db.count("anomaly_events", where, tuple(params))
        offset = (max(page, 1) - 1) * page_size

        events = db.fetch_all(
            f"SELECT * FROM anomaly_events WHERE {where} "
            f"ORDER BY created_at DESC LIMIT ? OFFSET ?",
            tuple(params) + (page_size, offset),
        )

        return {
            "events": events,
            "total": total,
            "page": page,
            "page_size": page_size,
        }

    def get_events_stats(self, *, include_external: bool = False) -> Dict:
        """获取异常事件统计。

        Returns:
            包含各类统计数据的字典
        """
        db = self._get_db()

        visible = "1=1" if include_external else _LOCAL_EVENT
        total = db.count("anomaly_events", visible)

        # 按严重级别统计
        severity_stats = {}
        for sev in [SEVERITY_INFO, SEVERITY_WARNING, SEVERITY_CRITICAL, SEVERITY_EMERGENCY]:
            cnt = db.count("anomaly_events", f"{visible} AND severity = ?", (sev,))
            severity_stats[sev] = cnt

        # 最近 24 小时事件数
        day_ago = (datetime.now() - timedelta(hours=24)).isoformat()
        recent = db.count(
            "anomaly_events", f"{visible} AND created_at >= ?", (day_ago,)
        )

        # 按集群统计
        cluster_rows = db.fetch_all(
            f"SELECT cluster, COUNT(*) as cnt FROM anomaly_events WHERE {visible} "
            "GROUP BY cluster ORDER BY cnt DESC"
        )

        return {
            "total": total,
            "recent_24h": recent,
            "by_severity": severity_stats,
            "by_cluster": cluster_rows,
        }

    def delete_event(self, event_id: int) -> bool:
        """删除异常事件。

        Args:
            event_id: 事件 ID

        Returns:
            是否删除成功
        """
        db = self._get_db()
        existing = db.fetch_one(
            f"SELECT id FROM anomaly_events WHERE id = ? AND {_LOCAL_EVENT}", (event_id,)
        )
        if not existing:
            return False
        db.delete("anomaly_events", "id = ?", (event_id,))
        log.info("异常事件已删除: id=%s", event_id)
        return True

    # ── 通知管理 ──────────────────────────────────────────────────────────────

    def get_notifications(self, user_id: int = 0, unread_only: bool = False) -> List[Dict]:
        """获取通知列表。

        Args:
            user_id: 用户 ID 过滤（0 表示全部）
            unread_only: 是否只返回未读通知

        Returns:
            通知列表
        """
        db = self._get_db()
        conditions = []
        params: list = []

        if user_id:
            conditions.append("user_id = ?")
            params.append(user_id)
        if unread_only:
            conditions.append("is_read = 0")

        where = " AND ".join(conditions) if conditions else "1=1"

        return db.fetch_all(
            f"SELECT * FROM alert_notifications WHERE {where} "
            f"ORDER BY created_at DESC LIMIT 100",
            tuple(params),
        )

    def mark_notification_read(self, notification_id: int) -> bool:
        """标记通知为已读。

        Args:
            notification_id: 通知 ID

        Returns:
            是否更新成功
        """
        db = self._get_db()
        existing = db.fetch_one(
            "SELECT id FROM alert_notifications WHERE id = ?",
            (notification_id,),
        )
        if not existing:
            return False
        db.update(
            "alert_notifications",
            {"is_read": 1},
            "id = ?",
            (notification_id,),
        )
        return True

    def get_unread_count(self, user_id: int = 0) -> int:
        """获取未读通知数量。

        Args:
            user_id: 用户 ID（0 表示全部）

        Returns:
            未读通知数
        """
        db = self._get_db()
        if user_id:
            return db.count(
                "alert_notifications",
                "is_read = 0 AND user_id = ?",
                (user_id,),
            )
        return db.count("alert_notifications", "is_read = 0")

    # ── 检测引擎 ──────────────────────────────────────────────────────────────

    def start(self, interval_seconds: int = 60):
        """启动后台检测线程。

        Args:
            interval_seconds: 检测间隔（秒），默认 60
        """
        if self._running:
            log.warning("异常检测引擎已在运行")
            return

        self._interval_seconds = interval_seconds
        self._running = True
        self._thread = threading.Thread(
            target=self._detection_loop,
            name="anomaly-detector",
            daemon=True,
        )
        self._thread.start()
        from services.service_review import enabled as service_review_enabled
        if service_review_enabled():
            from services.service_watch import start_watch
            self._service_watch = start_watch(self._get_db())
        log.info("异常检测引擎已启动 (间隔 %ds)", interval_seconds)

    def stop(self):
        """停止后台检测线程。"""
        self._running = False
        if self._service_watch:
            self._service_watch.set()
            self._service_watch = None
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=5)
        log.info("异常检测引擎已停止")

    def _detection_loop(self):
        """后台检测主循环。"""
        log.info("异常检测循环开始")
        while self._running:
            try:
                self._run_detection_cycle()
            except Exception as e:
                log.error("异常检测周期执行失败: %s", e, exc_info=True)
            # 分段 sleep 以便快速响应 stop 信号
            for _ in range(self._interval_seconds):
                if not self._running:
                    break
                time.sleep(1)
        log.info("异常检测循环结束")

    def _run_detection_cycle(self):
        """执行一次完整的检测周期：加载规则 → 采集指标 → 检测 → 记录事件。"""
        rules = self.get_all_rules()
        enabled_rules = [r for r in rules if r.get("enabled")]

        if not enabled_rules:
            return

        # 获取所有活跃连接对应的 Pod 指标
        metrics_samples = self._collect_latest_metrics()
        if not metrics_samples:
            return

        for sample in metrics_samples:
            self._check_sample(sample, enabled_rules)

    def _collect_latest_metrics(self) -> List[Dict]:
        """收集最新的 Pod 指标数据。

        只读取轮询缓冲，缺少数据时不推断指标为零。

        Returns:
            指标样本列表，每个包含 pod_key, cluster, namespace, pod, metrics
        """
        samples = []
        try:
            from backend.pod_monitor import _metrics_history, _metrics_lock

            with _metrics_lock:
                for key, history in _metrics_history.items():
                    if not history:
                        continue
                    latest = history[-1]
                    parts = key.split("/", 2)
                    if len(parts) != 3:
                        continue
                    cluster, namespace, pod = parts

                    # 从 latest 中提取指标
                    top = latest.get("top_metrics", {})
                    container = latest.get("container_metrics", {})

                    jvm = container.get("jvm") or {}
                    metrics = {
                        "cpu": {"usagePercent": top.get("cpu_percent")},
                        "memory": {"usagePercent": top.get("memory_percent")},
                        "jvm": {
                            "gcPauseMs": jvm.get("gc_pause_ms"),
                            "threadCount": jvm.get("thread_count"),
                            "heapUsagePercent": jvm.get("heap_usage_percent"),
                            "heapUsed": jvm.get("heap_used"),
                            "heapMax": jvm.get("heap_max"),
                        },
                        "disk": {"usePercent": str(container.get("disk_use_pct", "")).rstrip("%")},
                    }

                    samples.append({
                        "pod_key": key,
                        "cluster": cluster,
                        "namespace": namespace,
                        "pod": pod,
                        "metrics": metrics,
                        "raw": latest,
                    })
        except ImportError:
            log.debug("pod_monitor 模块不可用，跳过指标采集")
        except Exception as e:
            log.warning("采集指标数据失败: %s", e)

        return samples

    def _check_sample(self, sample: Dict, rules: List[Dict]):
        """对单个 Pod 样本执行所有规则的检测。

        Args:
            sample: 指标样本
            rules: 启用的规则列表
        """
        metrics = sample.get("metrics", {})
        pod_key = sample.get("pod_key", "")
        cluster = sample.get("cluster", "")
        namespace = sample.get("namespace", "")
        pod = sample.get("pod", "")

        raw = sample.get("raw", {})
        try:
            observed = datetime.fromisoformat(raw.get("ts", "")).timestamp()
        except (ValueError, TypeError, OSError, OverflowError):
            return
        uid = (raw.get("pod_info") or {}).get("uid", "")
        fresh = 0 <= time.time() - observed <= self._interval_seconds
        for rule in rules:
            rule_name = rule.get("name", "")
            metric_path = rule.get("metric", "")
            operator_str = rule.get("operator", ">")
            threshold = float(rule.get("threshold", 0))
            duration = int(rule.get("duration", 0))
            severity = rule.get("severity", SEVERITY_WARNING)

            value = _get_nested_value(metrics, metric_path)
            buf_key = f"{pod_key}:{rule_name}"
            if value is None or not fresh:
                with self._duration_lock:
                    self._duration_buffers.pop(buf_key, None)
                continue

            op_func = OPERATORS.get(operator_str)
            if not op_func:
                log.warning("未知运算符: %s", operator_str)
                continue

            triggered = op_func(value, threshold)

            # 持续时间检测
            if duration > 0:
                with self._duration_lock:
                    if not triggered:
                        self._duration_buffers.pop(buf_key, None)
                    else:
                        window = self._duration_buffers.get(buf_key)
                        if window and window[2] == uid and observed <= window[1]:
                            continue
                        if not window or window[2] != uid or observed - window[1] > self._interval_seconds * 1.5:
                            window = (observed, observed, uid)
                        self._duration_buffers[buf_key] = (window[0], observed, uid)
                        triggered = observed - window[0] >= duration

            if triggered:
                # 去重检查
                if self._is_duplicate(pod_key, rule_name):
                    continue

                message = (
                    f"{rule_name}: {metric_path} = {value:.2f} "
                    f"(阈值 {operator_str} {threshold})"
                )
                if duration > 0:
                    message += f" 持续 {duration}s"

                self._record_event(
                    cluster=cluster,
                    namespace=namespace,
                    pod=pod,
                    rule_name=rule_name,
                    severity=severity,
                    message=message,
                    metrics_json=sample.get("raw", {}),
                    rule_id=rule.get("id"),
                    rule_metric=metric_path,
                )

    def _is_duplicate(self, pod_key: str, rule_name: str) -> bool:
        """检查是否在去重窗口内已有相同事件。

        Args:
            pod_key: Pod 标识 (cluster/namespace/pod)
            rule_name: 规则名称

        Returns:
            是否为重复事件
        """
        db = self._get_db()
        since = (
            datetime.now() - timedelta(seconds=self._dedup_window)
        ).isoformat()

        cluster, namespace, pod = pod_key.split("/", 2)
        existing = db.fetch_one(
            "SELECT id FROM anomaly_events "
            "WHERE cluster = ? AND COALESCE(NULLIF(namespace, ''), 'default') = ? "
            "AND pod = ? AND rule_name = ? AND created_at >= ? "
            "ORDER BY created_at DESC LIMIT 1",
            (cluster, namespace or "default", pod, rule_name, since),
        )
        return existing is not None

    def _record_event(
        self,
        cluster: str,
        namespace: str,
        pod: str,
        rule_name: str,
        severity: str,
        message: str,
        metrics_json: Dict,
        rule_id: Optional[int] = None,
        rule_metric: str = "",
    ):
        """记录异常事件到数据库并推送通知。

        Args:
            cluster: 集群名
            namespace: 命名空间
            pod: Pod 名
            rule_name: 触发的规则名
            severity: 严重级别
            message: 事件描述
            metrics_json: 当时的完整指标数据
        """
        db = self._get_db()
        now = datetime.now().isoformat()

        event_id = db.insert("anomaly_events", {
            "cluster": cluster,
            "namespace": namespace,
            "pod": pod,
            "rule_name": rule_name,
            "severity": severity,
            "message": message,
            "metrics_json": json.dumps(metrics_json, ensure_ascii=False, default=str),
            "created_at": now,
        })

        log.info(
            "异常事件已记录: [%s] %s/%s/%s - %s",
            severity.upper(), cluster, namespace, pod, rule_name,
        )

        # 创建通知记录
        self._create_notification(
            event_id=event_id,
            cluster=cluster,
            namespace=namespace,
            pod=pod,
            rule_name=rule_name,
            severity=severity,
            message=message,
        )

        # 尝试 WebSocket 推送
        self._push_ws_alert(
            event_id=event_id,
            cluster=cluster,
            namespace=namespace,
            pod=pod,
            rule_name=rule_name,
            severity=severity,
            message=message,
        )

        # 主动触发低风险自动预检（Auto-Triage）
        self._schedule_proactive_triage(
            event_id=event_id,
            cluster=cluster,
            namespace=namespace,
            pod=pod,
            rule_name=rule_name,
            severity=severity,
            message=message,
            metrics_json=metrics_json,
            rule_id=rule_id,
            rule_metric=rule_metric,
        )

    @staticmethod
    def _pod_identity(metrics_json: Dict, pod: str) -> tuple[str, Dict]:
        """从现有采集快照提取 Pod UID 和可供 owner 解析的 Pod 元数据。"""
        pod_info = metrics_json.get("pod_info")
        pod_info = pod_info if isinstance(pod_info, dict) else {}
        metadata = metrics_json.get("pod_metadata")
        metadata = metadata if isinstance(metadata, dict) else {}
        pod_json = metrics_json.get("pod_json")
        if not isinstance(pod_json, dict) or not pod_json:
            pod_json = {
                "kind": "Pod",
                "metadata": {
                    "name": pod_info.get("name") or pod,
                    "namespace": pod_info.get("namespace", ""),
                    "uid": pod_info.get("uid", ""),
                    "ownerReferences": metadata.get("ownerReferences")
                    or metrics_json.get("owner_references")
                    or metrics_json.get("ownerReferences")
                    or [],
                },
            }
        pod_metadata = pod_json.get("metadata") if isinstance(pod_json.get("metadata"), dict) else {}
        pod_uid = str(pod_info.get("uid") or pod_metadata.get("uid") or "").strip()
        return pod_uid, pod_json

    @staticmethod
    def _status_snapshot(metrics_json: Dict, pod_uid: str) -> Dict:
        """选择稳定的结构化状态字段，排除年龄、采样时间等易变字段。"""
        status = metrics_json.get("pod_status")
        if not isinstance(status, dict):
            status = metrics_json.get("status")
        pod_info = metrics_json.get("pod_info")
        pod_info = pod_info if isinstance(pod_info, dict) else {}
        if not isinstance(status, dict) or not status:
            containers = []
            for container in pod_info.get("containers") or []:
                if not isinstance(container, dict):
                    continue
                containers.append({
                    key: container.get(key)
                    for key in (
                    "name", "state", "state_reason", "restart_count", "restartCount",
                    "last_state", "lastState", "container_id", "containerID", "ready",
                    "resources", "resource_usage",
                )
                })
            status = {
                "phase": pod_info.get("phase", ""),
                "reason": pod_info.get("reason", ""),
                "containers": containers,
                "conditions": pod_info.get("conditions") or [],
            }
        return {"pod_uid": pod_uid, "status": status}

    @staticmethod
    def _is_restart_metric(rule_metric: str) -> bool:
        """Derive restart intent from the configured metric path, not a rule label."""
        leaf = str(rule_metric or "").rsplit(".", 1)[-1].replace("_", "").lower()
        return leaf in {"restartcount", "restarts"}

    def _proactive_signal(
        self, metrics_json: Dict, pod_uid: str, *, cluster: str = "", namespace: str = "",
        rule_metric: str = "",
    ) -> Optional[Dict]:
        """Collect every identified Event plus an independent structured status snapshot."""
        from services.agent_harness.proactive_signal_service import classify_signal

        event_facts = []
        seen_event_uids = set()
        for event in metrics_json.get("events") or []:
            if not isinstance(event, dict):
                continue
            event_uid = str(event.get("event_uid") or event.get("uid") or "").strip()
            classified = classify_signal(event)
            if (event_uid and event_uid not in seen_event_uids
                    and classified.get("source") == "kubernetes_event"
                    and classified.get("signals")):
                seen_event_uids.add(event_uid)
                event_facts.append({
                    "signal_type": "event", "source_uid": event_uid,
                    "evidence_type": "kubernetes_event", "event": deepcopy(event),
                })

        snapshot = None
        growth = {}
        if pod_uid:
            snapshot = self._status_snapshot(metrics_json, pod_uid)
            if self._is_restart_metric(rule_metric):
                with self._auto_triage_lock:
                    for container in snapshot["status"].get("containers") or []:
                        if not isinstance(container, dict):
                            continue
                        current = container.get("restart_count", container.get("restartCount"))
                        if not isinstance(current, int) or isinstance(current, bool):
                            continue
                        name = str(container.get("name") or "")
                        key = (cluster, namespace, pod_uid, name)
                        previous = self._restart_baselines.get(key)
                        self._restart_baselines[key] = current
                        if previous is not None and current > previous:
                            growth[name] = {"previous": previous, "current": current}
                if not growth and not event_facts:
                    return None
                snapshot["restart_growth"] = growth
        if not event_facts and snapshot is None:
            return None

        if snapshot is not None:
            encoded = json.dumps(snapshot, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str)
            status_signal = {
                "signal_type": "status", "signal_id": pod_uid,
                "status_fingerprint": hashlib.sha256(encoded.encode("utf-8")).hexdigest(),
            }
        else:
            status_signal = None
        # Restart growth is a status signal and must not be hidden by Event precedence.
        primary = status_signal if growth or not event_facts else {
            "signal_type": "event", "signal_id": event_facts[0]["source_uid"], "status_fingerprint": "",
        }
        return {
            **primary,
            "event_facts": event_facts,
            "status_snapshot": snapshot,
            **({"restart_growth": growth} if growth else {}),
        }

    @staticmethod
    def _batch_signal_facts(batch: Dict) -> List[Dict]:
        return deepcopy(batch.get("event_facts", [])) + [
            {"signal_type": "status", "source_uid": uid, "evidence_type": "pod_snapshot", "facts": snapshot}
            for uid, snapshot in sorted(batch.get("statuses", {}).items())
        ]

    def _resolve_proactive_workload(self, cluster: str, namespace: str, pod: str,
                                    metrics_json: Dict, pod_json: Dict) -> Dict:
        from services.agent_harness.proactive_signal_service import resolve_workload

        metadata_reader = self._metadata_reader or (lambda *args: {})
        try:
            return resolve_workload(cluster, namespace, pod_json, metadata_reader)
        except Exception as exc:
            log.debug("Pod owner 元数据不可用，回退 Pod 级目标 (%s/%s/%s): %s", cluster, namespace, pod, exc)
            return resolve_workload(cluster, namespace, pod_json, lambda *args: {})

    @staticmethod
    def _snapshot_containers(metrics_json: Dict) -> List[str]:
        pod_info = metrics_json.get("pod_info")
        pod_info = pod_info if isinstance(pod_info, dict) else {}
        names = []
        for container in pod_info.get("containers") or []:
            name = container.get("name") if isinstance(container, dict) else container
            if isinstance(name, str) and name.strip() and name not in names:
                names.append(name)
        target = metrics_json.get("target_container")
        if isinstance(target, str) and target.strip() and target not in names:
            names.append(target)
        return names

    def _schedule_proactive_triage(
        self,
        *,
        event_id: int,
        cluster: str,
        namespace: str,
        pod: str,
        rule_name: str,
        severity: str,
        message: str,
        metrics_json: Optional[Dict] = None,
        rule_id: Optional[int] = None,
        rule_metric: str = "",
    ) -> None:
        """按 Workload/rule 冷却，并在窗口内合并全部 Pod/容器后委托 EvidenceHub。"""
        if not evidence_automation_enabled():
            return
        if severity not in (SEVERITY_WARNING, SEVERITY_CRITICAL, SEVERITY_EMERGENCY):
            return
        if not (cluster and namespace and pod):
            return
        metrics_json = metrics_json if isinstance(metrics_json, dict) else {}
        pod_uid, pod_json = self._pod_identity(metrics_json, pod)
        signal = self._proactive_signal(
            metrics_json, pod_uid, cluster=cluster, namespace=namespace, rule_metric=rule_metric,
        )
        if not signal:
            return
        try:
            workload = self._resolve_proactive_workload(cluster, namespace, pod, metrics_json, pod_json)
            from services.agent_harness.proactive_signal_service import build_merge_key, merge_target

            merge_rule_id = str(rule_id if rule_id is not None else rule_name)
            cooldown_key = build_merge_key(cluster, namespace, workload, merge_rule_id)
        except (TypeError, ValueError):
            log.debug("主动异常预检目标无效 (%s/%s/%s)", cluster, namespace, pod)
            return

        incoming = {
            "event_facts": signal["event_facts"],
            "statuses": {pod_uid: signal["status_snapshot"]} if signal["status_snapshot"] is not None else {},
        }
        now_ts = time.monotonic()
        supplement_session = None
        start_worker = False
        with self._auto_triage_lock:
            pending = self._auto_triage_pending.get(cooldown_key)
            in_cooldown = (
                pending is None
                and now_ts - self._auto_triage_history.get(cooldown_key, float("-inf")) < self._auto_triage_cooldown
            )
            if in_cooldown:
                supplement_session = self._auto_triage_sessions.get(cooldown_key)
            elif pending is None:
                pending = {
                    "workload": workload, "event_id": event_id,
                    "cluster": cluster, "namespace": namespace, "pod": pod,
                    "rule_name": rule_name, "rule_id": rule_id,
                    "severity": severity, "message": message,
                    "event": None, "statuses": {}, "event_facts": [],
                    "first_pod_uid": pod_uid,
                    "signal": {
                        key: signal[key]
                        for key in ("signal_type", "signal_id", "status_fingerprint")
                    },
                    "signal_event_id": event_id,
                }
                self._auto_triage_pending[cooldown_key] = pending
                start_worker = True

            merged = pending["workload"] if pending is not None else workload
            for container in self._snapshot_containers(metrics_json):
                merged = merge_target(workload, {"name": pod, "uid": pod_uid}, container, previous=merged)
            if not merged.get("pods"):
                merged = merge_target(workload, {"name": pod, "uid": pod_uid}, "", previous=merged)
            if pending is not None:
                pending["workload"] = merged
                known_events = {fact["source_uid"] for fact in pending["event_facts"]}
                pending["event_facts"].extend(
                    fact for fact in incoming["event_facts"] if fact["source_uid"] not in known_events
                )
                if pending["event"] is None and incoming["event_facts"]:
                    pending["event"] = {
                        "event_id": event_id, **pending["signal"], "event": incoming["event_facts"][0]["event"],
                    }
                for uid, status_snapshot in incoming["statuses"].items():
                    pending["statuses"][uid] = status_snapshot
                if not pending.get("worker_running"):
                    pending["worker_running"] = True
                    start_worker = True

        if in_cooldown:
            if supplement_session:
                try:
                    from services.agent_harness.evidence_hub import get_evidence_hub

                    get_evidence_hub(database=self._get_db()).supplement_proactive_evidence(
                        supplement_session, self._batch_signal_facts(incoming), merged,
                    )
                except Exception as exc:
                    log.debug("主动异常预检补充证据跳过 (%s): %s", supplement_session, exc)
            return
        if not start_worker:
            return

        def _worker() -> None:
            # 给同一检测周期后续 Pod 留出合并时间；测试可注入线程与时钟确定性执行。
            if self._auto_triage_merge_window > 0:
                time.sleep(self._auto_triage_merge_window)
            with self._auto_triage_lock:
                batch = self._auto_triage_pending.get(cooldown_key)
                if not batch or not batch.get("worker_running"):
                    return
            if not evidence_automation_enabled():
                with self._auto_triage_lock:
                    current = self._auto_triage_pending.get(cooldown_key)
                    if current is batch:
                        current["worker_running"] = False
                return
            with self._auto_triage_lock:
                signal = dict(batch["signal"])
                trigger_workload = deepcopy(batch["workload"])
                trigger_facts = self._batch_signal_facts(batch)
            try:
                from services.agent_harness.evidence_hub import get_evidence_hub

                result = get_evidence_hub(database=self._get_db()).trigger_proactive_triage(
                    event_id=batch["signal_event_id"],
                    cluster=batch["cluster"],
                    namespace=batch["namespace"],
                    pod=batch["pod"],
                    rule_name=batch["rule_name"],
                    rule_id=batch["rule_id"],
                    severity=batch["severity"],
                    message=batch["message"],
                    signal_type=signal["signal_type"],
                    signal_id=signal["signal_id"],
                    status_fingerprint=signal["status_fingerprint"],
                    workload=trigger_workload,
                    signal_facts=trigger_facts,
                )
                session_id = result.get("session_id") if isinstance(result, dict) else None
                if not session_id:
                    raise RuntimeError("triage returned no session_id")
            except Exception as exc:
                with self._auto_triage_lock:
                    current = self._auto_triage_pending.get(cooldown_key)
                    if current is batch:
                        current["worker_running"] = False
                log.debug(
                    "主动异常预检跳过 (%s/%s/%s): %s",
                    batch["cluster"], batch["namespace"], batch["pod"], exc,
                )
                return

            supplement_facts = []
            supplement_workload = trigger_workload
            with self._auto_triage_lock:
                current = self._auto_triage_pending.get(cooldown_key)
                if current is batch:
                    sent = {
                        json.dumps(fact, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str)
                        for fact in trigger_facts
                    }
                    supplement_facts = [
                        fact for fact in self._batch_signal_facts(current)
                        if json.dumps(fact, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str) not in sent
                    ]
                    supplement_workload = deepcopy(current["workload"])
                    self._auto_triage_pending.pop(cooldown_key, None)
                self._auto_triage_history[cooldown_key] = time.monotonic()
                self._auto_triage_sessions[cooldown_key] = str(session_id)

            if supplement_facts:
                try:
                    from services.agent_harness.evidence_hub import get_evidence_hub

                    get_evidence_hub(database=self._get_db()).supplement_proactive_evidence(
                        str(session_id), supplement_facts, supplement_workload,
                    )
                except Exception as exc:
                    log.debug("主动异常预检补充证据跳过 (%s): %s", session_id, exc)

        threading.Thread(target=_worker, daemon=True, name=f"auto-triage-{event_id}").start()

    def _create_notification(
        self,
        event_id: int,
        cluster: str,
        namespace: str,
        pod: str,
        rule_name: str,
        severity: str,
        message: str,
    ):
        """为所有活跃用户创建通知记录。

        Args:
            event_id: 关联的事件 ID
            cluster: 集群名
            namespace: 命名空间
            pod: Pod 名
            rule_name: 规则名称
            severity: 严重级别
            message: 通知消息
        """
        db = self._get_db()
        now = datetime.now().isoformat()

        try:
            users = db.fetch_all(
                "SELECT id FROM users WHERE status = 'active'"
            )
            for user in users:
                db.insert("alert_notifications", {
                    "user_id": user["id"],
                    "event_id": event_id,
                    "title": f"[{severity.upper()}] {rule_name}",
                    "message": message,
                    "cluster": cluster,
                    "namespace": namespace,
                    "pod": pod,
                    "severity": severity,
                    "is_read": 0,
                    "created_at": now,
                })
        except Exception as e:
            log.warning("创建通知记录失败: %s", e)

    def _push_ws_alert(
        self,
        event_id: int,
        cluster: str,
        namespace: str,
        pod: str,
        rule_name: str,
        severity: str,
        message: str,
    ):
        """通过 WebSocket 推送告警。

        Args:
            event_id: 事件 ID
            cluster: 集群名
            namespace: 命名空间
            pod: Pod 名
            rule_name: 规则名称
            severity: 严重级别
            message: 告警消息
        """
        try:
            from backend.websocket_server import broadcast_to_all

            alert_payload = {
                "type": "anomaly_alert",
                "event_id": event_id,
                "cluster": cluster,
                "namespace": namespace,
                "pod": pod,
                "rule_name": rule_name,
                "severity": severity,
                "message": message,
                "timestamp": int(time.time()),
            }
            broadcast_to_all(alert_payload)
        except ImportError:
            pass
        except Exception as e:
            log.debug("WebSocket 推送失败: %s", e)

    # ── 数据库初始化 ──────────────────────────────────────────────────────────

# ── 单例 ──────────────────────────────────────────────────────────────────────

_detector_instance: Optional[AnomalyDetector] = None
_detector_lock = threading.Lock()


def get_anomaly_detector(db=None) -> AnomalyDetector:
    """获取 AnomalyDetector 单例。

    Args:
        db: 可选的 Database 实例，首次调用时设置

    Returns:
        AnomalyDetector 单例
    """
    global _detector_instance
    if _detector_instance is None:
        with _detector_lock:
            if _detector_instance is None:
                from services.agent_harness.proactive_signal_service import make_metadata_reader

                _detector_instance = AnomalyDetector(db=db, metadata_reader=make_metadata_reader())
    return _detector_instance
