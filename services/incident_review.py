"""Read-only incident analysis of historical Prometheus recording rules."""
import hashlib
import json
import math
import os
import re
import time
from datetime import datetime
from http.client import HTTPException
from statistics import mean
from urllib.parse import urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from services.agent_harness.contracts import AgentEvent

METRICS = ("cpu_cores", "requests_per_minute", "gc_cpu_ratio", "throttle_ratio",
           "blocked_threads", "hot_method_ratio", "p95_ms", "error_ratio")
BUSINESS_METRICS = ("requests_per_minute", "error_ratio", "p95_ms")
# A single container or scrape instance cannot establish a Pod-wide observation.
_PARTIAL_POD_DIMENSIONS = frozenset({"container", "container_id", "instance"})
# A single route, response code, or bucket is not an aggregate business signal.
_REQUEST_DIMENSIONS = frozenset({"uri", "route", "method", "status", "outcome", "le", "quantile"})
_TARGET_ALIASES = {
    "kubernetes_namespace": "namespace",
    "kubernetes_pod_name": "pod",
    "kubernetes_pod_uid": "pod_uid",
}
POLICY = {"min_requests": 1000, "min_traffic_ratio": .8, "p95_ms": 300, "error_ratio": .005}


class MetricsUnavailable(Exception):
    pass


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def query(labels, end, minutes):
    """Fetch actual samples rather than carrying forward the last known value."""
    target = {key: labels[key] for key in ("cluster", "namespace", "pod", "pod_uid")}
    return fetch_matrix(target, METRICS, end, minutes, lambda body: samples(body, target))


def label_matchers(labels):
    return ",".join(f"{key}={json.dumps(value)}" for key, value in labels.items())


def selector(labels, names):
    matchers = label_matchers(labels)
    return '{__name__=~"(' + "|".join(names) + ')",' + matchers + "}"


def matrix_expression(labels, names, minutes):
    return selector(labels, ["aiops:" + name for name in names]) + f"[{minutes}m]"


def query_path(expression, end):
    return "/api/v1/query?" + urlencode({"query": expression, "time": end, "timeout": "4s"})


def parse_response(raw, parse):
    if len(raw) > 524288:
        raise MetricsUnavailable("metrics_too_large")
    try:
        return parse(json.loads(raw))
    except (ValueError, KeyError, TypeError, AttributeError, RecursionError, OverflowError, IndexError):
        raise MetricsUnavailable("metrics_unavailable") from None


def fetch_matrix(labels, names, end, minutes, parse):
    base = os.getenv("AIOPS_PROMETHEUS_URL", "").rstrip("/")
    token = os.getenv("AIOPS_PROMETHEUS_TOKEN", "")
    try:
        url = urlsplit(base)
        local = url.hostname in ("localhost", "127.0.0.1", "::1")
        if (not url.hostname or url.username is not None or url.query or url.fragment
                or not (url.scheme == "https" or (local and url.scheme == "http"))):
            raise MetricsUnavailable("metrics_not_configured")
        path = query_path(matrix_expression(labels, names, minutes), end)
        headers = {"Authorization": "Bearer " + token} if token else {}
        request = Request(base + path, headers=headers)
        with build_opener(NoRedirect()).open(request, timeout=6) as response:
            raw = response.read(524289)
        return parse_response(raw, parse)
    except (OSError, HTTPException, ValueError, KeyError, TypeError, AttributeError, RecursionError, OverflowError):
        raise MetricsUnavailable("metrics_unavailable") from None


def matrix_rows(body):
    data = body.get("data", {})
    if (body.get("status") != "success" or body.get("warnings")
            or data.get("resultType") != "matrix" or not isinstance(data.get("result"), list)):
        raise MetricsUnavailable("metrics_incomplete")
    return data["result"]


def samples(body, labels):
    return parse_rows(matrix_rows(body), labels)


def parse_rows(rows, labels, prefix="aiops:", names=METRICS):
    seen, result = set(), {}
    for series in rows:
        metric = series["metric"]
        name = metric["__name__"]
        if not name.startswith(prefix) or any(metric.get(k) != v for k, v in labels.items()):
            continue
        key = name.removeprefix(prefix)
        if key not in names or key in seen:
            result.pop(key, None)
            continue
        seen.add(key)
        if not _PARTIAL_POD_DIMENSIONS.isdisjoint(metric):
            continue
        if key in BUSINESS_METRICS and not _REQUEST_DIMENSIONS.isdisjoint(metric):
            continue
        if any(alias in metric and canonical in metric and metric[alias] != metric[canonical]
               for alias, canonical in _TARGET_ALIASES.items()):
            continue
        points = {}
        for timestamp, raw in series["values"]:
            if type(timestamp) not in (float, int) or not isinstance(raw, str):
                break
            ts, value = float(timestamp), float(raw)
            if ts in points or not math.isfinite(ts):
                break
            if not math.isfinite(value) or value < 0 or (key.endswith("_ratio") and value > 1):
                points[ts] = None
            else:
                points[ts] = value
        else:
            result[key] = points
    return result


def _window(values, end):
    """Five complete, distinct 60s buckets, left-open and right-closed."""
    summary = {}
    for key in METRICS:
        points = values.get(key, {})
        selected = [v for t, v in points.items() if end - 300 < t <= end]
        buckets = {int((end - t) // 60) for t in points if end - 300 < t <= end}
        if len(selected) != 5 or len(buckets) != 5 or None in selected:
            continue
        summary[key] = max(selected) if key in ("p95_ms", "error_ratio") else mean(selected)
        if key == "requests_per_minute":
            summary["min_requests_per_minute"] = min(selected)
    return {"start": end - 300, "end": end, "metrics": summary,
            "missing": [key for key in METRICS if key not in summary]}


def coverage(windows):
    """Count usable minutes via the same five-sample rule as actual verification."""
    counts = {key: sum(key in w["metrics"] for w in windows) for key in METRICS}
    return {
        "windows": len(windows),
        "complete": counts,
        "missing_business": [k for k in BUSINESS_METRICS if counts[k] != len(windows)],
    }


def check_coverage(labels, end):
    return coverage_from_samples(query(labels, end, 20), end)


def coverage_from_samples(values, end):
    """One prospective baseline and three observation windows, without claiming recovery."""
    windows = [_window(values, end - i * 300) for i in (3, 2, 1, 0)]
    return {"start": windows[0]["start"], "end": end, **coverage(windows)}


def compare(values, start):
    before, during = _window(values, start), _window(values, start + 300)
    return {**_compare_windows(before, during), "coverage": coverage([before, during])}


# These notes describe external decisions only. They never grant execution authority.
_CHANGE_GUIDANCE = {
    "traffic_or_queue_growth": (
        "先比较各副本的请求分布、队列深度和下游余量，再评估分流。",
        "分流可能把拥塞转移到健康副本或下游。",
        "若接收方排队加深或错误率升高，暂停扩大分流，评估恢复原路由权重。"),
    "business_thread_hotspot": (
        "核对相同请求结构下的多次方法栈和样本量，确认热点是否随版本出现。",
        "高频调用也会形成热点，仅凭栈顶占比修改代码可能损害正常请求。",
        "若同等负载下热点未减且延迟或错误率恶化，评估撤回对应代码变更。"),
    "gc_cpu_pressure": (
        "核对进程启动时间、分配速率、暂停和容器内存余量，保留原 JVM 参数。",
        "扩大堆可能挤占堆外内存，重启会清空累计计数。",
        "若容器内存逼近上限或暂停加长，停止扩大变更，评估恢复原 JVM 参数。"),
    "cpu_throttling": (
        "比较容器 CPU 限额、受限周期和节点余量，保留原资源配置。",
        "放宽限额可能加剧同节点争用。",
        "若同节点副本延迟升高或节点余量耗尽，评估恢复原资源配置。"),
    "lock_spin_or_contention": (
        "从连续线程栈确认相同锁与持有者，检查锁内是否存在慢调用。",
        "增加并发可能放大锁等待和下游压力。",
        "若阻塞线程持续增加或下游超时上升，评估撤回并发或锁相关变更。"),
    "release_correlation": (
        "核对新旧版本在相似流量下的差异，检查数据和配置能否回退。",
        "发布时间相近不足以确认因果，旧版本可能无法读取新数据。",
        "若仅新版本持续越线，暂停扩大发布，确认兼容性后评估回退。"),
    "collect_context": (
        "补齐缺失窗口和可比副本，先排除采集异常。",
        "当前证据无法支持具体变更。",
        "暂缓依据本建议变更。若已有外部处置，按原变更单的回退条件复核。"),
}


def recommendation(key, check, candidate=None):
    precheck, risk, rollback = _CHANGE_GUIDANCE[key]
    return {"id": key, "check": check, "risk": "read_only", "requires_human_review": True,
            "guidance": {"precheck": precheck, "change_risk": risk, "rollback": rollback},
            "verification": verification_plan(candidate)}


def _compare_windows(before, during):
    base, now = before["metrics"], during["metrics"]
    candidates, advice = [], []

    def assess(key, fields, predicate, check, reason):
        missing = [f for f in fields if f not in base or f not in now]
        state = "unknown" if missing else "signal" if predicate() else "not_observed"
        candidates.append({"id": key, "state": state, "metrics": fields, "missing": missing,
                           "criterion": reason})
        if state == "signal":
            advice.append(recommendation(key, check, candidates[-1]))

    def growth(key):
        return now[key] >= max(base[key] * 1.5, base[key] + .1)

    assess("traffic_or_queue_growth", ["cpu_cores", "requests_per_minute"],
           lambda: growth("cpu_cores") and growth("requests_per_minute")
           and base["requests_per_minute"] > 0
           and now["cpu_cores"] * base["requests_per_minute"] <=
           1.2 * base["cpu_cores"] * now["requests_per_minute"],
           "对照路由流量与队列，检查是否集中到少数副本。", "CPU 和请求量同步上升，单位请求 CPU 增幅不超过 20%")
    assess("business_thread_hotspot", ["cpu_cores", "hot_method_ratio"],
           lambda: growth("cpu_cores") and now["hot_method_ratio"] >= .2
           and now["hot_method_ratio"] - base["hot_method_ratio"] >= .1,
           "对照同版本健康副本的已有业务方法栈和请求结构。", "CPU 上升且业务方法占比至少 20%，增加至少 10 个百分点")
    for key, metric, floor, delta, check in (
        ("gc_cpu_pressure", "gc_cpu_ratio", .1, .05, "核对同一 JVM 的 GC 暂停与分配速率，排除进程重启。"),
        ("cpu_throttling", "throttle_ratio", .2, .1, "检查容器配额、受限周期与同节点副本。"),
        ("lock_spin_or_contention", "blocked_threads", 5, 3, "对照连续线程栈和锁持有者，排除下游等待。"),
    ):
        assess(key, [metric], lambda: now[metric] >= floor and now[metric] - base[metric] >= delta,
               check, f"{metric} 至少 {floor} 且增加至少 {delta}")
    if not advice:
        advice.append(recommendation("collect_context", "核对缺失的指标、发布记录和健康副本，不据此变更生产。"))
    return {"before": before, "during": during, "candidates": candidates, "recommendations": advice}


def verification_plan(candidate=None):
    return {
        "signal_metrics": candidate["metrics"] if candidate else [],
        "expected": "连续三个窗口业务达标，且原异常信号均消失。" if candidate else "仅核对业务指标，补齐证据后再评估处置效果。",
        "prerequisite": "确认 Pod UID 和变更单，记录处置后至少等待 17 分钟。",
        "policy": dict(POLICY),
    }


def verify(values, end, baseline_rpm):
    windows = [_window(values, end - n * 300) for n in (2, 1, 0)]
    for window in windows:
        metrics = window["metrics"]
        rpm = metrics.get("requests_per_minute", 0)
        reasons = window["reasons"] = []
        if not baseline_rpm:
            reasons.append("missing_baseline")
        if not metrics.get("min_requests_per_minute") or rpm * 5 < POLICY["min_requests"]:
            reasons.append("insufficient_requests")
        elif baseline_rpm and rpm < POLICY["min_traffic_ratio"] * baseline_rpm:
            reasons.append("low_traffic")
        traffic_ok = not reasons
        breaches = []
        for key in ("p95_ms", "error_ratio"):
            if key not in metrics:
                reasons.append("missing_" + key)
            elif traffic_ok and metrics[key] >= POLICY[key]:
                breaches.append("high_" + key)
        # Missing a separate SLI prevents proving recovery, but must not mask
        # an independently complete, over-threshold SLI under comparable traffic.
        reasons.extend(breaches)
        state = "not_recovered" if breaches else "unknown" if reasons else "recovered"
        window["state"] = state
    states = {window["state"] for window in windows}
    outcome = next(s for s in ("not_recovered", "unknown", "recovered") if s in states)
    return {"outcome": outcome, "windows": windows, "policy": POLICY, "baseline_rpm": baseline_rpm}


def mark_relapse(database, session_id, feedback_id, kind, timestamp, result):
    """A sustained breach is one transition. Inconclusive checks do not reset it."""
    if result["outcome"] != "not_recovered":
        return
    clock = {"incident_verification": "$.observed_at", "service_verification": "$.slot"}[kind]
    prior = database.fetch_one(
        """SELECT id, json_extract(payload_json,'$.outcome') AS outcome FROM agent_events
           WHERE session_id=? AND event_type=?
             AND json_extract(payload_json,'$.feedback_id')=?
             AND json_extract(payload_json,?) BETWEEN ? AND ?
             AND json_extract(payload_json,'$.outcome')!='unknown'
           ORDER BY sequence_no DESC LIMIT 1""",
        (session_id, kind, feedback_id, clock, timestamp - 1800, timestamp))
    if prior and prior["outcome"] == "recovered":
        result.update(outcome="relapsed", prior_recovery_id=prior["id"])
        result["assessment"]["outcome"] = "relapsed"


def assess_change(comparison, result, recommendation=None):
    """Keep business SLI recovery distinct from clearance of the selected Pod signal."""
    windows = result["windows"]
    before = comparison["before"]
    during = comparison.get("during", {}).get("metrics", {})
    keys = ["requests_per_minute", "p95_ms", "error_ratio"]
    reasons = [reason for w in windows for reason in w["reasons"]]
    signals = []
    if recommendation is not None:
        candidate = next((c for c in comparison["candidates"]
                          if c["id"] == recommendation and c["state"] == "signal"), None)
        if not candidate:
            reasons.append("no_target_signal")
        else:
            keys.extend(candidate["metrics"])
            for window in windows:
                candidates = _compare_windows(before, window)["candidates"]
                signal = next(c for c in candidates if c["id"] == recommendation)
                signals.append(signal["state"])
            if "unknown" in signals:
                reasons.append("missing_signal")
            if "signal" in signals:
                reasons.append("signal_persists")

    metrics = {key: {"before": before["metrics"].get(key), "during": during.get(key),
                     "after": [w["metrics"].get(key) for w in windows]}
               for key in dict.fromkeys(keys)}
    outcome = result["outcome"]
    if outcome != "relapsed" and windows[-1]["state"] != "not_recovered":
        if any(w["state"] == "unknown" for w in windows) or "unknown" in signals or "no_target_signal" in reasons:
            outcome = "unknown"
        elif outcome == "not_recovered" or "signal" in signals:
            outcome = "partially_recovered"
    return {"outcome": outcome, "metrics": metrics, "signal_states": signals,
            "recommendation": recommendation, "reasons": list(dict.fromkeys(reasons))}


def takeover_id(user_id, source_id, uid):
    key = f"takeover:{user_id}:{source_id}:{uid}"
    return hashlib.sha256(key.encode()).hexdigest()[:32]


def alert_for_session(database, source_id, scope):
    row = database.fetch_one(
        """SELECT id, metrics_json FROM anomaly_events
           WHERE cluster=? AND namespace=? AND pod=?
           AND json_valid(metrics_json)
           AND json_extract(metrics_json,'$.source')='alertmanager'
           AND json_extract(metrics_json,'$.delivery')='submitted'
           AND json_extract(metrics_json,'$.session_id')=?
           AND json_extract(metrics_json,'$.uid')=? LIMIT 1""",
        (scope.cluster_name, scope.namespace, scope.pod_name, source_id, scope.pod_uid),
    )
    if not row:
        return None
    return {**json.loads(row["metrics_json"]), "event_id": row["id"]}


def _previous(database, session_id, user_id, kind, event_id):
    if not isinstance(event_id, str) or not event_id:
        return None
    row = database.fetch_one(
        """SELECT payload_json FROM agent_events e JOIN agent_sessions s ON s.id=e.session_id
           WHERE e.session_id=? AND s.user_id=? AND e.event_type=? AND e.id=?""",
        (session_id, user_id, kind, event_id),
    )
    return json.loads(row["payload_json"]) if row else None


def review_history(database, session_id, user_id):
    """Keep the active investigation visible even after the 50-event timeline rolls over."""
    rows = database.fetch_all(
        """WITH journal AS (
             SELECT e.id, e.event_type, e.sequence_no, e.payload_json FROM agent_events e
             JOIN agent_sessions s ON s.id=e.session_id
             WHERE e.session_id=? AND s.user_id=? AND e.event_type IN
               ('incident_comparison','incident_feedback','incident_verification','service_verification','incident_cause')
           ), recent AS (
             SELECT id FROM journal ORDER BY sequence_no DESC LIMIT 50
           ), applied AS (
             SELECT id, json_extract(payload_json,'$.comparison_id') AS comparison_id
             FROM journal WHERE event_type='incident_feedback' AND json_extract(payload_json,'$.decision')='applied'
             ORDER BY sequence_no DESC LIMIT 1
           ), latest AS (
             SELECT id FROM journal WHERE event_type='incident_comparison' ORDER BY sequence_no DESC LIMIT 1
           ), bound AS (
             SELECT MAX(sequence_no) AS seq FROM journal
             WHERE event_type IN ('incident_verification','service_verification','incident_cause')
               AND json_extract(payload_json,'$.feedback_id')=(SELECT id FROM applied)
             GROUP BY event_type
           )
           SELECT id,event_type,payload_json FROM journal
           WHERE id IN (SELECT id FROM recent UNION SELECT id FROM applied
                        UNION SELECT comparison_id FROM applied UNION SELECT id FROM latest)
              OR sequence_no IN (SELECT seq FROM bound)
           ORDER BY sequence_no DESC""",
        (session_id, user_id),
    )
    return [{"event_id": row["id"], "type": row["event_type"], "result": json.loads(row["payload_json"])}
            for row in rows]


def _review_metrics(comparison, record=None):
    """Use recorded five-minute windows only, preserving gaps and their position."""
    before = comparison.get("before", {}).get("metrics", {})
    during = comparison.get("during", {}).get("metrics", {})
    windows = (record or {}).get("windows") or []
    assessment = (record or {}).get("assessment") or {}

    def value(metrics, key):
        raw = metrics.get(key)
        return raw if type(raw) in (int, float) and math.isfinite(raw) and raw >= 0 else None

    rows = {}
    for key in METRICS:
        after = [value(window.get("metrics", {}), key) for window in windows] if len(windows) == 3 else []
        baseline, alert = value(before, key), value(during, key)
        if any(v is not None for v in (baseline, alert, *after)) or key in BUSINESS_METRICS:
            rows[key] = {"before": baseline, "during": alert, "after": after}
    checks = []
    baseline_rpm = value(record or {}, "baseline_rpm")
    if len(windows) == 3:
        for window in windows:
            rpm = value(window.get("metrics", {}), "requests_per_minute")
            checks.append({
                "end": value(window, "end"),
                "state": window.get("state", "unknown"),
                "reasons": window.get("reasons", []),
                "traffic_ratio": rpm / baseline_rpm if baseline_rpm and rpm is not None else None,
            })
    return {"metrics": rows, "checks": checks, "reasons": assessment.get("reasons", []),
            "signals": assessment.get("signal_states", [])}


def review_summary(events):
    """The journal is newest first. Only one applied change owns the displayed outcomes."""
    change = next((e for e in events if e["type"] == "incident_feedback"
                   and e["result"].get("decision") == "applied"), None)
    if not change:
        latest = next((e["result"] for e in events if e["type"] == "incident_comparison"), None)
        result = {"change_ref": None}
        if latest:
            result["pod_windows"] = _review_metrics(latest)
            if latest.get("service", {}).get("before"):
                result["service_windows"] = _review_metrics(latest["service"])
        return result
    feedback = change["result"]
    comparison = next((e["result"] for e in events if e["type"] == "incident_comparison"
                       and e["event_id"] == feedback["comparison_id"]), {})
    advice = next((item.get("check") for item in comparison.get("recommendations", [])
                   if item.get("id") == feedback["recommendation"]), None)
    result = {"change_ref": feedback["change_ref"], "advice": advice}
    for label, kind in (("pod", "incident_verification"), ("service", "service_verification")):
        record = next((e["result"] for e in events if e["type"] == kind
                       and e["result"].get("feedback_id") == change["event_id"]), None)
        if record and record.get("change_ref") != feedback["change_ref"]:
            record = None
        if record:
            result[label] = (record.get("assessment") or {}).get("outcome") or record.get("outcome")
        baseline = comparison if label == "pod" else comparison.get("service", {})
        if baseline.get("before"):
            result[label + "_windows"] = _review_metrics(baseline, record)
    return result


class ReviewConflict(Exception):
    """Abort a journal write if another request already changed the decision."""


def evidence_gaps(comparison):
    """Return only server-defined historical inputs, never executable query text."""
    gaps = []
    service = comparison.get("service")
    sources = [("pod", comparison, METRICS)]
    if service is not None:
        sources.append(("service", service, BUSINESS_METRICS))
        if not service.get("identity"):
            gaps.append("binding")
        if not service.get("release_at"):
            gaps.append("release")
        if not any(p["version"] == service.get("version") for p in service.get("controls", [])):
            gaps.append("peer")
    for scope, record, keys in sources:
        for window in ("before", "during"):
            values = record.get(window, {}).get("metrics", {})
            gaps.extend(f"{scope}.{window}.{key}" for key in keys if values.get(key) is None)
    return gaps


def _latest_comparison(connection, session_id, event_id):
    row = connection.execute(
        """SELECT id FROM agent_events WHERE session_id=? AND event_type='incident_comparison'
           ORDER BY sequence_no DESC LIMIT 1""", (session_id,)).fetchone()
    return row and row["id"] == event_id


def _recheck(previous, fresh):
    old, new = previous.get("service", {}), fresh.get("service", {})
    if old.get("identity") and any(old.get(k) != new.get(k) for k in ("identity", "version")):
        raise ReviewConflict("binding_changed")
    before, after = set(evidence_gaps(previous)), set(evidence_gaps(fresh))
    if after - before or ("service" in previous and "service" not in fresh):
        raise ReviewConflict("evidence_regressed")
    if not before - after:
        raise ReviewConflict("no_new_evidence")

    def signals(record):
        return {item["id"] for item in record["recommendations"] if item["id"] != "collect_context"}

    return {"filled": sorted(before - after), "added": sorted(signals(fresh) - signals(previous)),
            "removed": sorted(signals(previous) - signals(fresh))}


def guard_review(connection, session_id, kind, payload):
    if kind == "incident_comparison" and "recheck" in payload:
        if not _latest_comparison(connection, session_id, payload["recheck"]["comparison_id"]):
            raise ReviewConflict("comparison_superseded")
        return
    if kind == "incident_feedback" and payload.get("decision") == "applied":
        existing = connection.execute(
            """SELECT id, payload_json FROM agent_events WHERE session_id=? AND event_type='incident_feedback'
               AND json_extract(payload_json,'$.decision')='applied'
               AND json_extract(payload_json,'$.change_ref')=? COLLATE NOCASE
               ORDER BY sequence_no DESC LIMIT 1""", (session_id, payload["change_ref"]),
        ).fetchone()
        if existing:
            previous = json.loads(existing["payload_json"])
            if (any(previous.get(k) != payload[k] for k in ("alert_event_id", "target", "recommendation"))
                    or ("change_kind" in payload and previous.get("change_kind") != payload["change_kind"])):
                raise ReviewConflict("change_reference_conflict")
            raise ReviewConflict("already_applied", existing["id"], previous)
        return
    if kind not in ("incident_verification", "service_verification", "incident_cause"):
        return
    latest = connection.execute(
        """SELECT id FROM agent_events WHERE session_id=? AND event_type='incident_feedback'
           AND json_extract(payload_json,'$.decision')='applied' ORDER BY sequence_no DESC LIMIT 1""",
        (session_id,),
    ).fetchone()
    if not latest or latest["id"] != payload["feedback_id"]:
        raise ReviewConflict("change_superseded")
    if kind != "incident_cause":
        clock = "slot" if kind == "service_verification" else "observed_at"
        newer = connection.execute(
            """SELECT 1 FROM agent_events WHERE session_id=? AND event_type=?
               AND json_extract(payload_json,'$.feedback_id')=?
               AND json_extract(payload_json,?)>? LIMIT 1""",
            (session_id, kind, payload["feedback_id"], "$." + clock, payload[clock]),
        ).fetchone()
        if newer:
            raise ReviewConflict("verification_superseded")
        return
    for event_type in ("incident_cause", "service_verification", "incident_verification"):
        row = connection.execute(
            """SELECT id, payload_json FROM agent_events WHERE session_id=? AND event_type=?
               AND json_extract(payload_json,'$.feedback_id')=? ORDER BY sequence_no DESC LIMIT 1""",
            (session_id, event_type, payload["feedback_id"]),
        ).fetchone()
        if event_type == "incident_cause" and row:
            raise ReviewConflict("cause_already_confirmed")
        if event_type == "service_verification" and (not row or row["id"] != payload["verification_id"]):
            raise ReviewConflict("service_recovery_required")
        if event_type == "incident_verification" and row:
            assessment = json.loads(row["payload_json"]).get("assessment", {})
            if "signal" in assessment.get("signal_states", []):
                raise ReviewConflict("signal_persists")


def review_incident(database, store, session_id, user_id, alert, body):
    """Append observations and human decisions without granting execution authority."""
    now = int(time.time())
    labels = {key: alert[key] for key in ("cluster", "namespace", "pod")}
    labels["pod_uid"] = alert["uid"]
    common = {"alert_event_id": alert["event_id"], "observed_at": now, "target": labels}
    action = body.get("action")
    recheck = action == "recheck" and set(body) == {"action", "comparison_id"}
    if (action == "compare" and set(body) == {"action"}) or recheck:
        if recheck:
            previous = _previous(database, session_id, user_id, "incident_comparison", body["comparison_id"])
            with database.connection() as conn:
                latest_match = previous and _latest_comparison(conn, session_id, body["comparison_id"])
            if (not latest_match or previous.get("alert_event_id") != alert["event_id"]
                    or previous.get("target") != labels):
                return {"error": "comparison_superseded"}, 409
            if not evidence_gaps(previous):
                return {"error": "no_new_evidence"}, 409
        start = int(datetime.fromisoformat(alert["starts_at"]).timestamp())
        if now < start + 360:
            return {"error": "window_pending", "available_at": start + 360}, 409
        values = query(labels, start + 300, 10)
        payload = compare(values, start)
        from services import service_review
        if service_review.enabled():
            service_review.enrich(payload, labels, start)
        payload["gaps"] = evidence_gaps(payload)
        if recheck:
            try:
                payload["recheck"] = {"comparison_id": body["comparison_id"], **_recheck(previous, payload)}
            except ReviewConflict as exc:
                return {"error": exc.args[0]}, 409
        kind = "incident_comparison"
    elif action == "feedback":
        fields = {"action", "comparison_id", "recommendation", "decision"}
        if body.get("decision") == "applied":
            fields.add("change_ref")
            if "change_kind" in body:
                if body["change_kind"] not in ("rollback", "capacity", "jvm", "traffic", "code", "config"):
                    return {"error": "invalid_feedback"}, 400
                fields.add("change_kind")
            if not isinstance(body.get("change_ref"), str) or not re.fullmatch(
                    r"[A-Za-z][A-Za-z0-9_-]{0,31}-[0-9]{1,16}", body["change_ref"]):
                return {"error": "change_reference_required"}, 400
        if set(body) != fields:
            return {"error": "invalid_feedback"}, 400
        comparison = _previous(database, session_id, user_id, "incident_comparison", body["comparison_id"])
        if (not comparison or comparison["alert_event_id"] != alert["event_id"]
                or body["recommendation"] not in [r["id"] for r in comparison["recommendations"]]
                or body["decision"] not in ("accepted", "rejected", "applied")):
            return {"error": "invalid_feedback"}, 400
        payload = {k: body[k] for k in fields if k != "action"}
        if body["decision"] == "applied" and comparison.get("service", {}).get("identity"):
            from services import service_review
            if service_review.enabled():
                payload["service_watch"] = {"first": now + 1020, "until": now + 3720}
        kind = "incident_feedback"
    elif action == "confirm_cause" and set(body) == {"action", "verification_id"}:
        verified = _previous(database, session_id, user_id, "service_verification", body["verification_id"])
        latest = database.fetch_one(
            """SELECT id FROM agent_events WHERE session_id=? AND (event_type='service_verification'
               OR (event_type='incident_feedback' AND json_extract(payload_json,'$.decision')='applied'))
               ORDER BY sequence_no DESC LIMIT 1""", (session_id,))
        if (not verified or latest["id"] != body["verification_id"] or verified["outcome"] != "recovered"
                or verified["alert_event_id"] != alert["event_id"]):
            return {"error": "service_recovery_required"}, 409
        feedback = _previous(database, session_id, user_id, "incident_feedback", verified["feedback_id"])
        if not feedback or feedback["recommendation"] == "collect_context":
            return {"error": "cause_unavailable"}, 409
        payload = {"identity": verified["identity"], "cause": feedback["recommendation"],
                   "change_ref": feedback["change_ref"], "verification_id": latest["id"],
                   "feedback_id": verified["feedback_id"]}
        kind = "incident_cause"
    elif action == "verify" and set(body) == {"action", "feedback_id"}:
        feedback = _previous(database, session_id, user_id, "incident_feedback", body["feedback_id"])
        if (not feedback or feedback["decision"] != "applied"
                or feedback["alert_event_id"] != alert["event_id"]):
            return {"error": "applied_feedback_required"}, 409
        comparison = _previous(database, session_id, user_id, "incident_comparison", feedback["comparison_id"])
        if not comparison or comparison["alert_event_id"] != alert["event_id"] or feedback["target"] != labels:
            return {"error": "missing_comparison"}, 409
        def current_change():
            latest = database.fetch_one(
                """SELECT id FROM agent_events WHERE session_id=? AND event_type='incident_feedback'
                   AND json_extract(payload_json,'$.decision')='applied' ORDER BY sequence_no DESC LIMIT 1""",
                (session_id,))
            return latest and latest["id"] == body["feedback_id"]

        if not current_change():
            return {"error": "change_superseded"}, 409
        # Allow one minute for stabilization and one for ingestion.
        end = now - 60
        if end < feedback["observed_at"] + 960:
            return {"error": "window_pending", "available_at": feedback["observed_at"] + 1020}, 409
        baseline = comparison["before"]["metrics"].get("requests_per_minute")
        if not comparison["before"]["metrics"].get("min_requests_per_minute"):
            baseline = None
        payload = verify(query(labels, end, 15), end, baseline)
        payload["feedback_id"] = body["feedback_id"]
        payload["assessment"] = assess_change(comparison, payload, feedback["recommendation"])
        mark_relapse(database, session_id, body["feedback_id"], "incident_verification", now, payload)
        payload["comparison_id"] = feedback["comparison_id"]
        payload["change_ref"] = feedback["change_ref"]
        kind = "incident_verification"
    else:
        return {"error": "invalid_review_request"}, 400

    record = {**common, **payload}
    try:
        event = store.append_event(
            session_id, AgentEvent(kind, record, status="completed"), user_id=user_id,
            before_insert=lambda conn: guard_review(conn, session_id, kind, record),
        )
    except ReviewConflict as exc:
        if exc.args[0] == "already_applied":
            return {"success": True, "replayed": True, "event_id": exc.args[1], "result": exc.args[2]}, 200
        return {"error": exc.args[0]}, 409
    if kind == "incident_comparison":
        service_review.attach_cases(database, user_id, session_id, event["payload"])
    return {"success": True, "event_id": event["id"], "result": event["payload"]}, 200
