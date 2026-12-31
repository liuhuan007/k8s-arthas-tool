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
        comparison["recommendations"].append(review.recommendation(
            "release_correlation", "核对近 30 分钟发布差异、路由分流及新旧版本请求结构。时间相关性不能单独证明发布导致故障。"))
        signals.append("release_correlation")
    return {"version": version, "release_at": release, "recent_release": recent,
            "healthy_count": len(peers), "controls": controls, "signals": signals, "contrasts": contrasts}


def enrich(comparison, target, start):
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


def _case_evidence(previous, current, pod):
    """Compare recorded decisions; never infer a negative from a missing window."""
    old = {item["id"]: item for item in previous.get("candidates", [])}
    new = {item["id"]: item for item in current.get("candidates", [])}
    groups = {"shared": [], "current_only": [], "previous_only": [], "uncertain": []}
    fields = {"cpu_cores", "requests_per_minute"}
    for key in dict.fromkeys(current["service"]["signals"] + previous["service"].get("signals", [])):
        a, b = old.get(key, {}), new.get(key, {})
        if key == "release_correlation":
            # Without a healthy alternate version no negative conclusion is possible.
            shared = all(key in c["service"].get("signals", []) for c in (previous, current))
            groups["shared" if shared else "uncertain"].append(key)
            continue
        fields.update(a.get("metrics", []))
        fields.update(b.get("metrics", []))
        states = (a.get("state"), b.get("state"))
        group = {("signal", "signal"): "shared", ("signal", "not_observed"): "previous_only",
                 ("not_observed", "signal"): "current_only"}.get(states, "uncertain")
        groups[group].append(key)

    def pair(record, key):
        return [record.get(w, {}).get("metrics", {}).get(key) for w in ("before", "during")]

    rows = []
    for key in review.METRICS:
        if key in fields:
            after = pod.get("metrics", {}).get(key, {}).get("after", [])
            rows.append({"key": key, "previous": pair(previous, key), "current": pair(current, key),
                         "last": after[-1] if after else None})
    return {**groups, "pod": rows, "pod_outcome": pod.get("outcome"),
            "service": [{"key": k, "previous": pair(previous["service"], k),
                         "current": pair(current["service"], k)} for k in SLIS]}


def attach_cases(database, user_id, session_id, comparison):
    """Derive references at read time so a later relapse can withdraw a case."""
    service = comparison.get("service")
    if not service or not service.get("identity"):
        return
    service["cases"] = []
    service["withdrawn_cases"] = []
    identity = service["identity"]
    version = service.get("version")
    if (not service.get("signals") or not version
            or version.lower() in {"unknown", "none", "null", "latest", "undefined"}):
        return
    rows = database.fetch_all(
        """WITH matched AS (
           SELECT c.id AS comparison_id, f.id AS feedback_id, e.sequence_no AS confirmed,
                  json_extract(e.payload_json,'$.cause') AS cause,
                  json_extract(f.payload_json,'$.change_kind') AS change_kind,
                  json_extract(f.payload_json,'$.change_ref') AS change_ref,
                  json_extract(e.payload_json,'$.observed_at') AS observed_at,
                  json_extract(v.payload_json,'$.assessment.metrics.requests_per_minute') AS rpm,
                  json_extract(v.payload_json,'$.assessment.metrics.p95_ms') AS p95,
                  json_extract(v.payload_json,'$.assessment.metrics.error_ratio') AS errors,
                  (SELECT x.event_type FROM agent_events x
                   WHERE x.session_id=e.session_id AND x.sequence_no>e.sequence_no
                     AND json_extract(x.payload_json,'$.feedback_id')=f.id
                     AND ((x.event_type='service_verification'
                           AND json_extract(x.payload_json,'$.outcome') IN ('relapsed','not_recovered'))
                       OR (x.event_type='incident_verification'
                           AND EXISTS (SELECT 1 FROM json_each(x.payload_json,'$.assessment.signal_states')
                                       WHERE value='signal')))
                   ORDER BY x.sequence_no DESC LIMIT 1) AS withdrawn
           FROM agent_events e JOIN agent_sessions s ON e.session_id=s.id
           JOIN agent_events f ON f.id=json_extract(e.payload_json,'$.feedback_id')
                AND f.session_id=e.session_id AND f.event_type='incident_feedback'
           JOIN agent_events c ON c.id=json_extract(f.payload_json,'$.comparison_id')
                AND c.session_id=e.session_id AND c.event_type='incident_comparison'
           JOIN agent_events v ON v.id=json_extract(e.payload_json,'$.verification_id')
                AND v.session_id=e.session_id AND v.event_type='service_verification'
           WHERE s.user_id=? AND e.event_type='incident_cause' AND e.session_id<>?
             AND json_extract(e.payload_json,'$.alert_event_id')<>?
             AND json_extract(e.payload_json,'$.observed_at')<?
             AND json_extract(f.payload_json,'$.decision')='applied'
             AND json_extract(v.payload_json,'$.feedback_id')=f.id
             AND json_extract(v.payload_json,'$.outcome')='recovered'
             AND json_extract(c.payload_json,'$.service.version')=?
             AND json_extract(e.payload_json,'$.identity.cluster')=?
             AND json_extract(e.payload_json,'$.identity.namespace')=?
             AND json_extract(e.payload_json,'$.identity.service_uid')=?
             AND json_extract(e.payload_json,'$.identity.service')=?
             AND json_extract(e.payload_json,'$.cause') IN (SELECT value FROM json_each(?))
         ), ranked AS (
           SELECT *, ROW_NUMBER() OVER (PARTITION BY withdrawn IS NULL ORDER BY observed_at DESC) AS pos
           FROM matched
          ) SELECT r.*, c.payload_json AS previous,
                  (SELECT json_extract(p.payload_json,'$.assessment') FROM agent_events p
                   WHERE p.session_id=c.session_id AND p.event_type='incident_verification'
                     AND p.sequence_no<r.confirmed AND json_extract(p.payload_json,'$.feedback_id')=r.feedback_id
                   ORDER BY p.sequence_no DESC LIMIT 1) AS pod
           FROM ranked r JOIN agent_events c ON c.id=r.comparison_id WHERE pos<=3 ORDER BY pos""",
        (user_id, session_id, comparison["alert_event_id"], comparison["during"]["start"], version,
         identity["cluster"], identity["namespace"], identity["service_uid"], identity["service"],
         json.dumps(service["signals"])))
    for row in rows:
        case = {k: row[k] for k in ("cause", "change_kind", "change_ref", "observed_at")}
        if row["withdrawn"]:
            service["withdrawn_cases"].append({**case, "reason": row["withdrawn"]})
        else:
            case["metrics"] = {key: json.loads(row[col]) for key, col in
                               (("p95_ms", "p95"), ("error_ratio", "errors"),
                                ("requests_per_minute", "rpm")) if row[col]}
            case["evidence"] = _case_evidence(json.loads(row["previous"]), comparison,
                                              json.loads(row["pod"] or "{}"))
            service["cases"].append(case)
