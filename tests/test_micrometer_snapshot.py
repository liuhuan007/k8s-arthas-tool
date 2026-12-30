import json
from unittest.mock import Mock
from urllib.parse import parse_qs, urlsplit

import pytest

from services import micrometer_snapshot as snapshot
from services.incident_review import MetricsUnavailable

TARGET = {"namespace": "qa", "pod": "demo", "pod_uid": "uid-a"}


def fixture():
    pod = {"metadata": {"namespace": "qa", "name": "demo", "uid": "uid-a",
                        "creationTimestamp": "1970-01-01T00:00:01Z"}, "status": {"phase": "Running"}}
    source = {"kubernetes_namespace": "qa", "kubernetes_pod_name": "demo",
              "instance": "private-address", "job": "jvm"}
    rows = [{"metric": {**source, "__name__": name}, "values": [[1800 - n * 30, value] for n in range(9, -1, -1)]}
            for name, value in (("up", "1"), ("process_start_time_seconds", "42"))]
    matrix = {"status": "success", "data": {"resultType": "matrix", "result": rows}}
    vector = {"status": "success", "data": {"resultType": "vector", "result": [
        {"metric": {"signal": "cpu_cores"}, "value": [1800, "0.179"]},
        {"metric": {"signal": "blocked_max"}, "value": [1800, "0"]},
    ]}}
    runner = Mock()
    runner.get_pod_json.return_value = pod
    runner.get_service_query.side_effect = lambda *args: json.dumps(
        matrix if "process_start_time_seconds" in _expression(args) else vector)
    return snapshot.ServiceReader(runner, ("monitor", "prom", 9090), TARGET, 1800), rows, vector


def _expression(args):
    query = parse_qs(urlsplit(args[-1]).query)
    assert query["time"] == ["1800"]
    return query["query"][0]


def test_fixed_queries_and_missing_signals():
    reader, _, _ = fixture()
    result = snapshot.observe(reader)
    assert result["attribution"] == "name_only" and result["start"] == 1500
    assert result["metrics"] == {"cpu_cores": .179, "blocked_max": 0}
    assert "errors_5xx" in result["missing"] and "outcome" not in result
    assert "private-address" not in json.dumps(result)
    assert reader.executor.get_pod_json.call_count == 2
    identity, metrics = reader.executor.get_service_query.call_args_list
    assert 'kubernetes_pod_name="demo"' in _expression(identity.args)
    expression = _expression(metrics.args)
    assert 'instance="private-address"' in expression and 'job="jvm"' in expression
    assert 'state="blocked"' in expression and 'area="heap"' in expression
    assert "http_server_requests_seconds_max" not in expression


@pytest.mark.parametrize("problem", [
    "restart", "gap", "multiple", "instance", "missing", "down", "late", "stale", "uid", "invalid",
])
def test_unstable_target_never_runs_second_query(problem):
    reader, rows, _ = fixture()
    up, start = rows
    if problem == "restart":
        start["values"][4][1] = "100"
    elif problem == "gap":
        del up["values"][3:6]
    elif problem == "multiple":
        rows.append(dict(start))
    elif problem == "instance":
        start["metric"]["instance"] = "other"
    elif problem == "missing":
        rows.pop()
    elif problem == "down":
        up["values"][4][1] = "0"
    elif problem == "uid":
        start["metric"]["pod_uid"] = "old"
    else:
        for point in start["values"]:
            point[1] = {"late": "1700", "stale": "0", "invalid": "NaN"}[problem]
    with pytest.raises(MetricsUnavailable):
        snapshot.observe(reader)
    assert reader.executor.get_service_query.call_count == 1


@pytest.mark.parametrize("problem", ["replaced", "duplicate", "raw_label", "partial", "timestamp", "invalid"])
def test_discard_unverified_observations(problem):
    reader, _, vector = fixture()
    rows = vector["data"]["result"]
    if problem == "replaced":
        read = reader.executor.get_pod_json
        read.side_effect = [read.return_value, {"metadata": {**read.return_value["metadata"], "uid": "new"}}]
    elif problem == "duplicate":
        rows.append(dict(rows[0]))
    elif problem == "raw_label":
        rows[0]["metric"]["signal"] = "uri"
    elif problem == "timestamp":
        rows[0]["value"][0] -= 300
    elif problem == "partial":
        vector["warnings"] = ["timeout"]
    else:
        rows[0]["value"][1] = "+Inf"
    with pytest.raises(MetricsUnavailable):
        snapshot.observe(reader)
