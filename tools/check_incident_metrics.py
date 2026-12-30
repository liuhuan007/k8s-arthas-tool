"""Read-only check of four recent Pod metric windows. Never runs a diagnosis."""
import argparse
import json
import re
from pathlib import Path
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from services import incident_review as review, micrometer_snapshot as snapshot


# Raw source counts help troubleshoot missing recording rules. They are not SLIs.
SOURCES = (
    "up", "process_start_time_seconds", "process_cpu_time_ns_total", "process_cpu_usage",
    "jvm_threads_states_threads", "jvm_gc_pause_seconds_count", "jvm_memory_used_bytes",
    "http_server_requests_seconds_count", "http_server_requests_seconds_bucket",
    "http_server_requests_seconds_max", "http_server_requests_seconds_sum",
)


def _counts(body):
    data = body.get("data", {})
    if (body.get("status") != "success" or body.get("warnings")
            or data.get("resultType") != "vector" or not isinstance(data.get("result"), list)):
        raise review.MetricsUnavailable("metrics_incomplete")
    counts = {}
    for row in data["result"]:
        name = row["metric"]["__name__"]
        count = int(row["value"][1])
        if name not in SOURCES or name in counts or count < 0:
            raise review.MetricsUnavailable("metrics_incomplete")
        counts[name] = count
    return counts


def check_service(executor, service, labels, end):
    reader = snapshot.ServiceReader(executor, service, labels, end)
    reader.check_target()
    query = reader.query
    values = query(review.matrix_expression(labels, review.METRICS, 20),
                   lambda body: review.samples(body, labels))
    report = review.coverage_from_samples(values, end)
    if report["missing_business"]:
        sources = {}
        for ns_key, pod_key in (("namespace", "pod"), ("kubernetes_namespace", "kubernetes_pod_name")):
            selector = review.selector({ns_key: labels["namespace"], pod_key: labels["pod"]}, SOURCES)
            sources[ns_key] = query(f"count by (__name__) ({selector})", _counts)
        report["source_series_by_name_only"] = sources
    reader.check_target()
    return report


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("cluster", "namespace", "pod", "pod-uid"):
        parser.add_argument("--" + name, required=True)
    parser.add_argument("--context", help="explicit kubectl context for service proxy mode")
    parser.add_argument("--snapshot", action="store_true", help="five-minute Micrometer observations only")
    parser.add_argument("--prometheus-service", type=snapshot.parse_service, metavar="NAMESPACE/SERVICE:PORT")
    labels = vars(parser.parse_args(argv))
    observe = labels.pop("snapshot")
    context = labels.pop("context")
    service = labels.pop("prometheus_service")
    if (context is None) != (service is None) or (context is not None and not context.strip()):
        parser.error("--context and --prometheus-service must be provided together")
    if observe and not service:
        parser.error("--snapshot requires an explicit Kubernetes service")
    if any(not value.strip() for value in labels.values()):
        parser.error("Target labels cannot be empty")
    try:
        end = int(time.time()) - 60
        if service:
            from backend.core.kubectl import KubectlExecutor

            if any(not re.fullmatch(r"[a-z0-9][a-z0-9.-]{0,252}", labels[k]) for k in ("namespace", "pod")):
                parser.error("Invalid target namespace or Pod name")
            runner = KubectlExecutor("", context)
            if observe:
                result = snapshot.observe(snapshot.ServiceReader(runner, service, labels, end))
                print(json.dumps({"status": "observed", **result}))
                return 0
            report = check_service(runner, service, labels, end)
        else:
            report = review.check_coverage(labels, end)
    except review.MetricsUnavailable as exc:
        print(json.dumps({"status": "unavailable", "reason": str(exc)}))
        return 2
    status = "incomplete" if report["missing_business"] else "business_windows_complete"
    print(json.dumps({"status": status, **report}))
    return 1 if report["missing_business"] else 0


if __name__ == "__main__":
    sys.exit(main())
