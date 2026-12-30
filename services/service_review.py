"""Service evidence pinned to the Alertmanager Pod at the time of the incident."""
import json
import os
import re
from collections import defaultdict

from services import incident_review as review

SLIS = review.BUSINESS_METRICS
SERVICE = tuple("service_" + key for key in SLIS)
RELEASE = "release_timestamp_seconds"
REPLICAS = tuple("replica_" + key for key in (*review.METRICS, RELEASE))
LABEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,252}")


def enabled():
    return os.getenv("AIOPS_SERVICE_REVIEW_ENABLED") == "1"


def _matches(metric, labels):
    return all(metric.get(k) == v for k, v in labels.items())


def _identify(body, target, start):
    # Require a unique binding observed within the minute ending at alert onset.
    matches = []
    for row in review.matrix_rows(body):
        metric = row["metric"]
        if metric["__name__"] != "aiops:replica_" + RELEASE or not _matches(metric, target):
            continue
        if not any(start - 60 < t <= start for t, _ in row["values"]):
            continue
        if not all(LABEL.fullmatch(metric.get(k, "")) for k in ("service", "service_uid", "version")):
            return None
        matches.append(metric)
    if len(matches) != 1:
        return None
    metric = matches[0]
    return ({k: metric[k] for k in ("cluster", "namespace", "service", "service_uid")}, metric["version"])


def _slis(rows, identity):
    # Never turn a single Pod's data into a service aggregate.
    dimensions = {
        "pod", "pod_uid", "version", "instance", "kubernetes_pod_name", "kubernetes_pod_uid",
        "container", "container_id",
    }
    aggregated = [row for row in rows if dimensions.isdisjoint(row["metric"])]
    return review.parse_rows(aggregated, identity, "aiops:service_", SLIS)


def _summary(values, end):
    window = review._window(values, end)
    window["missing"] = [k for k in SLIS if k not in window["metrics"]]
    return window


def _replicas(rows, identity, target, version, start, comparison):
    groups = defaultdict(list)
    for row in rows:
        m = row["metric"]
        if not _matches(m, identity) or not m["__name__"].startswith("aiops:replica_"):
            continue
        key = tuple(m.get(k, "") for k in ("pod", "pod_uid", "version"))
        if all(LABEL.fullmatch(v) for v in key):
            groups[key].append(row)
    peers, release = [], None
    for (pod, uid, rev), group in sorted(groups.items()):
        values = review.parse_rows(group, identity, "aiops:replica_", (*review.METRICS, RELEASE))
        if uid == target["pod_uid"] or pod == target["pod"]:
            if (pod, uid, rev) == (target["pod"], target["pod_uid"], version):
                points = [v for t, v in values.get(RELEASE, {}).items() if start - 60 < t <= start]
                if len(points) == 1 and points[0] and 0 < points[0] <= start:
                    release = int(points[0])
            continue
        metrics = review._window(values, start + 300)["metrics"]
        if not all(k in metrics for k in SLIS) or not metrics["min_requests_per_minute"]:
            continue
        if (metrics["p95_ms"] >= review.POLICY["p95_ms"] or metrics["error_ratio"] >= review.POLICY["error_ratio"]
                or metrics["requests_per_minute"] * 5 < review.POLICY["min_requests"]):
            continue
        peers.append({"pod": pod, "version": rev, "metrics": metrics})
    current = comparison["during"]["metrics"]
    rpm = current.get("requests_per_minute", 0)
    peers.sort(key=lambda p: (p["version"] != version, abs(p["metrics"]["requests_per_minute"] - rpm)))
    other = next((p for p in peers if p["version"] != version), None)
    controls = peers[:3]
    if other and other not in controls:
        controls[-1] = other
    recent = release is not None and start - release <= 1800
    signals = [c["id"] for c in comparison["candidates"] if c["state"] == "signal"]
    contrasts = []
    if peers:
        control = peers[0]["metrics"]
        for cause, key, gap in (("gc_cpu_pressure", "gc_cpu_ratio", .05),
                                ("business_thread_hotspot", "hot_method_ratio", .1),
                                ("lock_spin_or_contention", "blocked_threads", 3),
                                ("cpu_throttling", "throttle_ratio", .1)):
            if cause in signals and key in control and current[key] - control[key] >= gap:
                contrasts.append({"cause": cause, "metric": key, "target": current[key],
                                  "control": control[key], "pod": peers[0]["pod"]})
    if recent and other:
        comparison["recommendations"].append({
            "id": "release_correlation", "risk": "read_only", "requires_human_review": True,
            "verification": review.verification_plan(),
            "check": "核对近 30 分钟发布差异、路由分流及新旧版本请求结构。时间相关性不能单独证明发布导致故障。"})
        signals.append("release_correlation")
    return {"version": version, "release_at": release, "recent_release": recent,
            "healthy_count": len(peers), "controls": controls, "signals": signals, "contrasts": contrasts}


def enrich(comparison, target, start, database, user_id):
    try:
        binding = review.fetch_matrix(target, ("replica_" + RELEASE,), start, 1,
                                      lambda body: _identify(body, target, start))
        if not binding:
            comparison["service"] = {"error": "binding_unavailable"}
            return
        identity, version = binding

        def parse(body):
            rows = review.matrix_rows(body)
            values = _slis(rows, identity)
            return {"identity": identity, "before": _summary(values, start),
                    "during": _summary(values, start + 300),
                    **_replicas(rows, identity, target, version, start, comparison)}

        service = review.fetch_matrix(identity, SERVICE + REPLICAS, start + 300, 10, parse)
        comparison["service"] = service
        service["cases"] = matching_cases(database, user_id, identity, service["signals"])
    except review.MetricsUnavailable as exc:
        comparison["service"] = {"error": str(exc)}


def verification(service, end):
    identity = service["identity"]
    baseline = service["before"]["metrics"]
    rpm = baseline.get("requests_per_minute") if baseline.get("min_requests_per_minute") else None
    values, error = {}, None
    try:
        values = review.fetch_matrix(identity, SERVICE, end, 15,
                                     lambda body: _slis(review.matrix_rows(body), identity))
    except review.MetricsUnavailable as exc:
        error = str(exc)
    result = review.verify(values, end, rpm)
    for window in result["windows"]:
        window["missing"] = [k for k in SLIS if k not in window["metrics"]]
    return {**result, "identity": identity, "error": error,
            "assessment": review.assess_change(service, result)}


def matching_cases(database, user_id, identity, signals):
    if not signals:
        return []
    return database.fetch_all(
        """SELECT json_extract(e.payload_json,'$.cause') AS cause,
                  json_extract(e.payload_json,'$.change_ref') AS change_ref,
                  json_extract(e.payload_json,'$.observed_at') AS observed_at
           FROM agent_events e JOIN agent_sessions s ON e.session_id=s.id
           WHERE s.user_id=? AND e.event_type='incident_cause'
             AND json_extract(e.payload_json,'$.identity.cluster')=?
             AND json_extract(e.payload_json,'$.identity.namespace')=?
             AND json_extract(e.payload_json,'$.identity.service_uid')=?
             AND json_extract(e.payload_json,'$.identity.service')=?
             AND json_extract(e.payload_json,'$.cause') IN (SELECT value FROM json_each(?))
             AND NOT EXISTS (
                 SELECT 1 FROM agent_events v
                 WHERE v.session_id=e.session_id AND v.sequence_no>e.sequence_no
                   AND json_extract(v.payload_json,'$.feedback_id')=json_extract(e.payload_json,'$.feedback_id')
                   AND ((v.event_type='service_verification'
                         AND json_extract(v.payload_json,'$.outcome') IN ('relapsed','not_recovered'))
                     OR (v.event_type='incident_verification'
                         AND EXISTS (SELECT 1 FROM json_each(v.payload_json,'$.assessment.signal_states')
                                     WHERE value='signal'))))
           ORDER BY observed_at DESC LIMIT 3""",
        (user_id, identity["cluster"], identity["namespace"], identity["service_uid"],
         identity["service"], json.dumps(signals)))
