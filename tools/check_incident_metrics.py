"""Read-only check of four recent Pod metric windows. Never runs a diagnosis."""
import argparse
import json
import re
from pathlib import Path
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from services import incident_review as review, micrometer_snapshot as snapshot
from services.incident_sources import inspect_sources


def check_service(executor, service, labels, end):
    reader = snapshot.ServiceReader(executor, service, labels, end)
    reader.check_target()
    query = reader.query
    values = query(review.matrix_expression(labels, review.METRICS, 20),
                   lambda body: review.samples(body, labels))
    report = review.coverage_from_samples(values, end)
    if report["missing_business"]:
        sources = inspect_sources(reader)
        report["source_series_by_name_only"] = {key: value["counts"] for key, value in sources.items()}
        report["source_identity"] = {key: {k: v for k, v in value.items() if k != "counts"}
                                     for key, value in sources.items()}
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
