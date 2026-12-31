"""Inspect metric label coverage, without promoting discovery data to diagnosis evidence."""
import re

from services import incident_review as review, incident_rules as ruleset
from services import micrometer_snapshot as snapshot


# Raw source counts help troubleshoot missing recording rules. They are not SLIs.
SOURCES = (
    ruleset.CPU, ruleset.THROTTLED, ruleset.PERIODS,
    "up", "process_start_time_seconds", "process_cpu_time_ns_total", "process_cpu_usage",
    "jvm_threads_states_threads", "jvm_gc_pause_seconds_count", "jvm_gc_pause_seconds_sum", "jvm_memory_used_bytes",
    "http_server_requests_seconds_count", "http_server_requests_seconds_bucket",
    "http_server_requests_seconds_max", "http_server_requests_seconds_sum",
)


RULES = tuple("aiops:" + k for k in review.METRICS)
FAMILIES = (("namespace", "pod"), ("kubernetes_namespace", "kubernetes_pod_name"))


def _summarize(body, reader, canonical):
    data = body.get("data", {})
    if (body.get("status") != "success" or body.get("warnings")
            or data.get("resultType") != "vector" or not isinstance(data.get("result"), list)):
        raise review.MetricsUnavailable("metrics_incomplete")
    counts, raw, rules = {}, set(), set()
    matched, statuses, bounds = set(), set(), set()
    blocked = 0
    for row in data["result"]:
        metric = row["metric"]
        name = metric["__name__"]
        timestamp, value = row["value"]
        count = int(value)
        if (name not in SOURCES + RULES or timestamp != reader.end or count <= 0
                or str(count) != value):
            raise review.MetricsUnavailable("metrics_incomplete")
        states = rules if name in RULES else raw
        if name in SOURCES:
            counts[name] = counts.get(name, 0) + count
        if name == ruleset.BUCKET:
            bounds.add(metric.get("le", ""))
        if name == ruleset.THREADS and metric.get("state") == "blocked":
            blocked += count
        if name == ruleset.HTTP:
            status = metric.get("status", "")
            statuses.add(status if re.fullmatch("[1-5][0-9]{2}", status) else None)
        cluster = metric.get("cluster")
        uids = {metric[k] for k in ("pod_uid", "kubernetes_pod_uid") if metric.get(k)}
        state = set()
        if not cluster:
            state.add("cluster_missing")
        elif cluster != reader.labels["cluster"]:
            state.add("cluster_mismatch")
        if not uids:
            state.add("uid_missing")
        elif uids != {reader.labels["pod_uid"]}:
            state.add("uid_mismatch")
        elif not metric.get("pod_uid"):
            state.add("uid_alias")
        if name in RULES and not canonical:
            state.add("name_alias")
        if not state and name in RULES:
            matched.add(name.removeprefix("aiops:"))
        states.update(state or {"matched"})
    http = "no_requests_metric"
    if statuses:
        if None in statuses:
            http = "status_incomplete"
        elif any(s.startswith("5") for s in statuses):
            http = "has_5xx_series"
        else:
            http = "no_5xx_series"
    family = {"counts": counts, "http_status": http, "raw_identity": sorted(raw), "rule_identity": sorted(rules),
              "matching_rules": sorted(matched), "blocked_series": blocked,
              "classic_buckets": "+Inf" in bounds and any(re.fullmatch(r"[0-9]+(?:[.][0-9]+)?", b) for b in bounds)}
    family["mapping"] = ruleset.mapping(family, canonical)
    return family


def inspect_sources(reader):
    result = {}
    for ns, pod in FAMILIES:
        selector = review.selector({ns: reader.labels["namespace"], pod: reader.labels["pod"]}, SOURCES + RULES)
        expression = f"count by (__name__,cluster,pod_uid,kubernetes_pod_uid,status,state,le) ({selector})"
        result[ns] = reader.query(expression, lambda body: _summarize(body, reader, ns == "namespace"))
    return result


def source_report(reader):
    return {"at": reader.end, "families": inspect_sources(reader), "rule_draft": ruleset.draft()}


def for_scope(scope):
    reader = snapshot.reader_for_scope(scope)
    reader.check_target()
    report = source_report(reader)
    reader.check_target()
    return report
