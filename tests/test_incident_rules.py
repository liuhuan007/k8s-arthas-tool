import json
from types import SimpleNamespace

import pytest
import yaml

from services import incident_rules as rules
from services.incident_sources import _summarize


def test_yaml_rules_use_minute_units_and_never_manufacture_identity_or_zero_errors():
    group, = yaml.safe_load(rules.draft())["groups"]
    assert group["interval"] == "1m"
    expr = {row["record"].removeprefix("aiops:"): row["expr"] for row in group["rules"]}
    assert expr == rules.expressions() and len(expr) == len(rules.INPUTS) == 6
    for query in expr.values():
        assert all(k + '!=""' in query for k in rules.GROUP.split(","))
        assert rules.GROUP in query and "REPLACE_WITH_" in query
        assert " or " not in query and "label_replace" not in query
    assert "increase(" in expr["requests_per_minute"] and "[1m]" in expr["requests_per_minute"]
    for key, query in expr.items():
        if key != "blocked_threads":
            assert "count_over_time" in query and ">= 2" in query and "unless on" in query
    assert "status!~" in expr["error_ratio"]
    assert "1000 * histogram_quantile(0.95" in expr["p95_ms"]
    assert 'status=~"5[0-9][0-9]"' in expr["error_ratio"] and "> 0" in expr["error_ratio"]
    assert "process_cpu" not in expr["cpu_cores"] and rules.CPU in expr["cpu_cores"]
    assert rules.PERIODS in expr["throttle_ratio"] and "== 1" in expr["blocked_threads"]


def test_local_rule_selection_and_literal_job_names(capsys):
    rules.main(["--jvm-job", "apps/java", "--container-job", "kubelet", "--include", "requests_per_minute"])
    group, = yaml.safe_load(capsys.readouterr().out)["groups"]
    row, = group["rules"]
    assert row["record"] == "aiops:requests_per_minute" and 'job="apps/java"' in row["expr"]
    with pytest.raises(ValueError):
        rules.draft('other"} or up', "kubelet")


def test_mapping_preflight_is_scoped_and_conservative():
    reader = SimpleNamespace(end=2000, labels={"cluster": "test", "pod_uid": "uid-a"})

    def sample(name, **labels):
        return {"metric": {"__name__": name, **reader.labels, **labels}, "value": [2000, "1"]}

    rows = [sample(rules.THREADS, state="blocked"), sample(rules.HTTP, status="200"),
            sample(rules.BUCKET, le="+Inf"), sample("jvm_gc_pause_seconds_sum")]
    body = {"status": "success", "data": {"resultType": "vector", "result": rows}}
    result = _summarize(body, reader, True)["mapping"]
    assert not result["blocked_threads"]["issues"]
    assert result["p95_ms"]["issues"] == ["incomplete_buckets"]
    assert result["error_ratio"]["issues"] == ["no_5xx_series"]
    assert result["gc_cpu_ratio"]["issues"] == ["specialized_source"]
    assert result["cpu_cores"]["issues"] == ["source_missing"]
    rows.extend([sample(rules.THREADS, state="blocked"), sample(rules.BUCKET, le="0.2"),
                 sample(rules.HTTP, status="503")])
    result = _summarize(body, reader, True)["mapping"]
    assert result["blocked_threads"]["issues"] == ["blocked_not_unique"]
    assert not result["p95_ms"]["issues"] and not result["error_ratio"]["issues"]
    alias = _summarize(body, reader, False)["mapping"]
    assert "normalize_labels" in alias["requests_per_minute"]["issues"]
    assert "uid-a" not in json.dumps(alias)
