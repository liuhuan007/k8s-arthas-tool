"""Read-only recording-rule drafts. Never synthesize target identity or missing counters."""
import json
import re

from services import incident_review as review


HTTP = "http_server_requests_seconds_count"
BUCKET = "http_server_requests_seconds_bucket"
THREADS = "jvm_threads_states_threads"
CPU = "container_cpu_usage_seconds_total"
THROTTLED = "container_cpu_cfs_throttled_periods_total"
PERIODS = "container_cpu_cfs_periods_total"
INPUTS = {
    "cpu_cores": (CPU,),
    "requests_per_minute": (HTTP,),
    "blocked_threads": (THREADS,),
    "throttle_ratio": (THROTTLED, PERIODS),
    "error_ratio": (HTTP,),
    "p95_ms": (HTTP, BUCKET),
}
GROUP = "cluster,namespace,pod,pod_uid"
JOBS = {"jvm": "REPLACE_WITH_MICROMETER_JOB", "container": "REPLACE_WITH_CADVISOR_JOB"}


def expressions(jvm_job=JOBS["jvm"], container_job=JOBS["container"]):
    """Inputs must be normalized and deduplicated at scrape time."""
    if any(not re.fullmatch(r"[a-zA-Z0-9_./:-]{1,128}", job) for job in (jvm_job, container_job)):
        raise ValueError("invalid_scrape_job")
    required = ",".join(key + '!=""' for key in GROUP.split(","))
    jvm = f'job="{jvm_job}",{required}'
    container = f'job="{container_job}",{required},container!="",container!="POD"'

    def complete(expr, name, filters):
        # A sum silently drops series with fewer than two samples. Exclude that Pod
        # if any currently visible counter cannot support a one-minute rate.
        raw = f"{name}{{{filters}}}"
        sparse = f"({raw} unless (count_over_time({raw}[1m]) >= 2))"
        return f"({expr} unless on ({GROUP}) {sparse})"

    def total(name, filters, op="increase", labels=GROUP):
        value = f"sum by ({labels}) ({op}({name}{{{filters}}}[1m]))"
        return complete(value, name, filters)

    requests = total(HTTP, jvm)
    failed = total(HTTP, jvm + ',status=~"5[0-9][0-9]"')
    unknown_status = HTTP + "{" + jvm + ',status!~"[1-5][0-9][0-9]"}'
    buckets = total(BUCKET, jvm, "rate", GROUP + ",le")
    blocked = THREADS + "{" + jvm + ',state="blocked"}'
    return {
        "cpu_cores": total(CPU, container, "rate"),
        "requests_per_minute": requests,
        "blocked_threads": f"max by ({GROUP}) ({blocked}) and (count by ({GROUP}) ({blocked}) == 1)",
        "throttle_ratio": total(THROTTLED, container) + " / (" + total(PERIODS, container) + " > 0)",
        "error_ratio": f"({failed} / ({requests} > 0)) unless on ({GROUP}) {unknown_status}",
        "p95_ms": f"1000 * histogram_quantile(0.95, {buckets}) and ({requests} > 0)",
    }


def mapping(family, canonical):
    """Describe source prerequisites per family; no cross-family joins."""
    counts = family["counts"]
    result = {}
    for key in review.METRICS:
        inputs = INPUTS.get(key, ())
        issues = []
        if not inputs:
            issues.append("specialized_source")
        elif not all(counts.get(name) for name in inputs):
            issues.append("source_missing")
        else:
            if not canonical or family["raw_identity"] != ["matched"]:
                issues.append("normalize_labels")
            if key == "error_ratio" and family["http_status"] != "has_5xx_series":
                issues.append(family["http_status"])
            if key == "p95_ms" and not family["classic_buckets"]:
                issues.append("incomplete_buckets")
            if key == "blocked_threads" and family["blocked_series"] != 1:
                issues.append("blocked_not_unique")
        result[key] = {"inputs": list(inputs), "issues": issues}
    return result


def draft(jvm_job=JOBS["jvm"], container_job=JOBS["container"], keys=None):
    rows = ["groups:", "  - name: aiops-pod", "    interval: 1m", "    rules:"]
    for key, expr in expressions(jvm_job, container_job).items():
        if keys is None or key in keys:
            rows.extend([f"      - record: aiops:{key}", "        expr: " + json.dumps(expr)])
    return chr(10).join(rows) + chr(10) if len(rows) > 4 else ""


def main(argv=None):
    import argparse

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--jvm-job", required=True)
    parser.add_argument("--container-job", required=True)
    parser.add_argument("--include", nargs="+", choices=tuple(INPUTS))
    args = parser.parse_args(argv)
    try:
        print(draft(args.jvm_job, args.container_job, args.include), end="")
    except ValueError:
        parser.error("Use a literal job name containing only letters, digits or _./:-")


if __name__ == "__main__":
    main()
