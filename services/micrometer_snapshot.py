"""Read-only, name-scoped JVM observations. Never feed these into recovery decisions."""
from datetime import datetime
import math
import os
import re
import time

from services import incident_review as review


def parse_service(value):
    match = re.fullmatch(r"([a-z0-9-]{1,63})/([a-z0-9-]{1,63}):([0-9]{1,5})", value)
    if not match or not 1 <= int(match[3]) <= 65535:
        raise ValueError("expected namespace/service:port")
    return match[1], match[2], int(match[3])


def configured_service(cluster):
    if not cluster or cluster != os.getenv("AIOPS_MICROMETER_CLUSTER"):
        return None
    try:
        return parse_service(os.getenv("AIOPS_MICROMETER_SERVICE", ""))
    except ValueError:
        return None


class ServiceReader:
    def __init__(self, executor, service, labels, end):
        self.executor = executor
        self.service = service
        self.labels = labels
        self.end = end

    def check_target(self):
        labels = self.labels
        pod = self.executor.get_pod_json(labels["namespace"], labels["pod"])
        metadata = (pod or {}).get("metadata") or {}
        if (not labels.get("pod_uid") or metadata.get("uid") != labels["pod_uid"]
                or metadata.get("name") != labels["pod"] or metadata.get("namespace") != labels["namespace"]
                or metadata.get("deletionTimestamp")):
            raise review.MetricsUnavailable("target_changed_or_unavailable")
        return pod

    def query(self, expression, parse):
        try:
            path = review.query_path(expression, self.end)
            text = self.executor.get_service_query(*self.service, path)
        except (OSError, ValueError):
            raise review.MetricsUnavailable("service_proxy_unavailable") from None
        return review.parse_response(text.encode("utf-8"), parse)


def _identity(body, labels, created, end, uid):
    # Require a single continuously scraped JVM for this name, not a sum across replicas.
    rows = review.matrix_rows(body)
    by_name = {row["metric"]["__name__"]: row for row in rows}
    if len(rows) != 2 or set(by_name) != {"up", "process_start_time_seconds"}:
        raise review.MetricsUnavailable("jvm_series_unavailable")
    sources = []
    for key, row in by_name.items():
        metric = row["metric"]
        if (any(metric.get(k) != v for k, v in labels.items())
                or any(metric.get(k) not in (None, "", uid) for k in ("pod_uid", "kubernetes_pod_uid"))):
            raise review.MetricsUnavailable("jvm_series_unavailable")
        sources.append((metric.get("job"), metric.get("instance")))
        points = row["values"]
        times = [float(t) for t, _ in points]
        values = {float(v) for _, v in points}
        if (len(times) < 5 or any(not math.isfinite(t) or not end - 300 < t <= end for t in times)
                or times[0] > end - 240 or times[-1] < end - 60
                or any(not 0 < b - a <= 60 for a, b in zip(times, times[1:]))
                or len(values) != 1 or (key == "up" and values != {1.0})):
            raise review.MetricsUnavailable("jvm_window_unstable")
        if key == "process_start_time_seconds":
            started = values.pop()
            if not created <= started <= end - 300:
                raise review.MetricsUnavailable("jvm_window_unstable")
    if sources[0] != sources[1] or not all(isinstance(x, str) and x.strip() for x in sources[0]):
        raise review.MetricsUnavailable("jvm_series_unavailable")
    return dict(zip(("job", "instance"), sources[0]))


# The counter is nanoseconds of process CPU. GC pause is elapsed time, not CPU.
_SIGNALS = {
    "cpu_cores": "sum(rate(process_cpu_time_ns_total@scope[5m])) / 1e9",
    "gc_pause_ms": "sum(increase(jvm_gc_pause_seconds_sum@scope[5m])) * 1000",
    "blocked_max": 'max(max_over_time(jvm_threads_states_threads@blocked[5m]))',
    "heap_bytes": 'sum(jvm_memory_used_bytes@heap)',
    "requests": "sum(increase(http_server_requests_seconds_count@scope[5m]))",
    "errors_5xx": 'sum(increase(http_server_requests_seconds_count@errors[5m]))',
}


def _observations(body, end):
    data = body.get("data", {})
    if (body.get("status") != "success" or body.get("warnings")
            or data.get("resultType") != "vector" or not isinstance(data.get("result"), list)):
        raise review.MetricsUnavailable("metrics_incomplete")
    result = {}
    for row in data["result"]:
        key = row["metric"]["signal"]
        timestamp, raw = row["value"]
        if timestamp != end:
            raise review.MetricsUnavailable("metrics_incomplete")
        value = float(raw)
        if key not in _SIGNALS or key in result or not math.isfinite(value) or value < 0:
            raise review.MetricsUnavailable("metrics_incomplete")
        result[key] = value
    if not result:
        raise review.MetricsUnavailable("metrics_incomplete")
    return result


def _expression(labels):
    def scope(extra, suffix=""):
        return "{" + review.label_matchers({**labels, **extra}) + suffix + "}"

    filters = {"@scope": scope({}), "@heap": scope({"area": "heap"}),
               "@blocked": scope({"state": "blocked"}), "@errors": scope({}, ',status=~"5.."')}
    expressions = []
    for key, template in _SIGNALS.items():
        term = re.sub(r"@[a-z]+", lambda match: filters[match.group()], template)
        expressions.append(f'label_replace({term}, "signal", "{key}", "job", ".*")')
    return " or ".join(expressions)


def observe(reader):
    pod = reader.check_target()
    try:
        created = datetime.fromisoformat(pod["metadata"]["creationTimestamp"]).timestamp()
    except (KeyError, TypeError, ValueError, OverflowError):
        raise review.MetricsUnavailable("target_changed_or_unavailable") from None
    if pod.get("status", {}).get("phase") != "Running":
        raise review.MetricsUnavailable("target_changed_or_unavailable")
    labels = {"kubernetes_namespace": reader.labels["namespace"], "kubernetes_pod_name": reader.labels["pod"]}
    expression = review.selector(labels, ("up", "process_start_time_seconds")) + "[5m]"
    match = reader.query(expression, lambda body: _identity(body, labels, created, reader.end, reader.labels['pod_uid']))
    metrics = reader.query(_expression({**labels, **match}), lambda body: _observations(body, reader.end))
    if reader.check_target().get("status", {}).get("phase") != "Running":
        raise review.MetricsUnavailable("target_changed_or_unavailable")
    return {"start": reader.end - 300, "end": reader.end, "metrics": metrics,
            "missing": sorted(_SIGNALS.keys() - metrics.keys()), "attribution": "name_only"}


def reader_for_scope(scope):
    from backend.app_context import make_runner

    service = configured_service(scope.cluster_name)
    if not service:
        raise review.MetricsUnavailable("metrics_not_configured")
    runner, error = make_runner(scope.cluster_name)
    if not runner or error:
        raise review.MetricsUnavailable("target_changed_or_unavailable")
    labels = {"namespace": scope.namespace, "pod": scope.pod_name, "pod_uid": scope.pod_uid}
    return ServiceReader(runner, service, labels, int(time.time()) - 60)


def for_scope(scope):
    return observe(reader_for_scope(scope))
