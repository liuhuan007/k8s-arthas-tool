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


def _compare_windows(before, during):
    base, now = before["metrics"], during["metrics"]
    candidates, advice = [], []

    def assess(key, fields, predicate, check, reason):
        missing = [f for f in fields if f not in base or f not in now]
        state = "unknown" if missing else "signal" if predicate() else "not_observed"
        candidates.append({"id": key, "state": state, "metrics": fields, "missing": missing,
                           "criterion": reason})
        if state == "signal":
            advice.append({"id": key, "check": check, "risk": "read_only",
                           "requires_human_review": True})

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
        advice.append({"id": "collect_context", "check": "核对缺失的指标、发布记录和健康副本，不据此变更生产。",
                       "risk": "read_only", "requires_human_review": True})
    for item in advice:
        candidate = next((c for c in candidates if c["id"] == item["id"]), None)
        item["verification"] = verification_plan(candidate)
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
        for key in ("p95_ms", "error_ratio"):
            if key not in metrics:
                reasons.append("missing_" + key)
        if reasons:
            state = "unknown"
        else:
            for key in ("p95_ms", "error_ratio"):
                if metrics[key] >= POLICY[key]:
                    reasons.append("high_" + key)
            state = "not_recovered" if reasons else "recovered"
        window["state"] = state
    states = {window["state"] for window in windows}
    outcome = next(s for s in ("not_recovered", "unknown", "recovered") if s in states)
    return {"outcome": outcome, "windows": windows, "policy": POLICY, "baseline_rpm": baseline_rpm}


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


class ReviewConflict(Exception):
    """Abort a journal write if another request already changed the decision."""


def guard_review(connection, session_id, kind, payload):
    if kind == "incident_feedback" and payload.get("decision") == "applied":
        existing = connection.execute(
            """SELECT id, payload_json FROM agent_events WHERE session_id=? AND event_type='incident_feedback'
               AND json_extract(payload_json,'$.decision')='applied'
               AND json_extract(payload_json,'$.change_ref')=? COLLATE NOCASE
               ORDER BY sequence_no DESC LIMIT 1""", (session_id, payload["change_ref"]),
        ).fetchone()
        if existing:
            previous = json.loads(existing["payload_json"])
            if any(previous.get(k) != payload[k] for k in ("alert_event_id", "target", "recommendation")):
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
    if action == "compare" and set(body) == {"action"}:
        start = int(datetime.fromisoformat(alert["starts_at"]).timestamp())
        if now < start + 360:
            return {"error": "window_pending", "available_at": start + 360}, 409
        values = query(labels, start + 300, 10)
        payload = compare(values, start)
        from services import service_review
        if service_review.enabled():
            service_review.enrich(payload, labels, start, database, user_id)
        kind = "incident_comparison"
    elif action == "feedback":
        fields = {"action", "comparison_id", "recommendation", "decision"}
        if body.get("decision") == "applied":
            fields.add("change_ref")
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
        last_recovery = database.fetch_one(
            """SELECT id FROM agent_events WHERE session_id=? AND event_type='incident_verification'
               AND json_extract(payload_json,'$.feedback_id')=?
               AND json_extract(payload_json,'$.outcome')='recovered'
               AND json_extract(payload_json,'$.observed_at') BETWEEN ? AND ?
               ORDER BY sequence_no DESC LIMIT 1""",
            (session_id, body["feedback_id"], now - 1800, now - 1),
        )
        if last_recovery and payload["outcome"] == "not_recovered":
            payload["outcome"] = "relapsed"
            payload["prior_recovery_id"] = last_recovery["id"]
        payload["assessment"] = assess_change(comparison, payload, feedback["recommendation"])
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
    return {"success": True, "event_id": event["id"], "result": event["payload"]}, 200
