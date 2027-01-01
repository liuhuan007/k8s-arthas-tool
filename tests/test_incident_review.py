from unittest.mock import Mock
from urllib.parse import parse_qs, urlsplit
import json

import pytest

from services import incident_review as review


LABELS = dict(cluster="prod", namespace="orders", pod="api-1", pod_uid="uid-a")
BASE = dict(cpu_cores=1, requests_per_minute=300, gc_cpu_ratio=.01, throttle_ratio=.01,
            blocked_threads=0, hot_method_ratio=.01, p95_ms=100, error_ratio=.001)


def test_case_evidence_separates_missing_windows_from_negative_signals():
    from services.service_review import _case_evidence

    def sample(during):
        item = review._compare_windows({"metrics": BASE}, {"metrics": during})
        item["service"] = {"signals": [c["id"] for c in item["candidates"] if c["state"] == "signal"],
                           "before": {"metrics": BASE}, "during": {"metrics": during}}
        return item

    old = sample(dict(BASE, gc_cpu_ratio=.2, throttle_ratio=.4, blocked_threads=12))
    old["service"]["signals"].append("release_correlation")
    now = dict(BASE, gc_cpu_ratio=.3, cpu_cores=3, hot_method_ratio=.8)
    del now["blocked_threads"]
    current = sample(now)
    result = _case_evidence(old, current, {})
    assert result["shared"] == ["gc_cpu_pressure"]
    assert result["current_only"] == ["business_thread_hotspot"]
    assert result["previous_only"] == ["cpu_throttling"]
    assert result["uncertain"] == ["lock_spin_or_contention", "release_correlation"]
    blocked = next(r for r in result["pod"] if r["key"] == "blocked_threads")
    assert blocked["current"] == [0, None] and blocked["previous"] == [0, 12]
    assert set(row["key"] for row in result["service"]) == set(review.BUSINESS_METRICS)


def test_live_cpu_point_cannot_replace_an_incident_window():
    values = {"cpu_cores": {600: .039}}
    assert "cpu_cores" not in review._window(values, 600)["metrics"]
    assert all(c["state"] == "unknown" for c in review.compare(values, 300)["candidates"])


def matrix(end, rows):
    return {"status": "success", "data": {"resultType": "matrix", "result": [
        {"metric": {**LABELS, "__name__": "aiops:" + key},
         "values": [[end - 60 * (len(rows) - i - 1), str(row[key])]
                    for i, row in enumerate(rows) if key in row]}
        for key in BASE
    ]}}


@pytest.mark.parametrize("changes,expected", [
    ({"requests_per_minute": 600}, "traffic_or_queue_growth"),
    ({"gc_cpu_ratio": .4}, "gc_cpu_pressure"),
    ({"throttle_ratio": .5}, "cpu_throttling"),
    ({"blocked_threads": 15}, "lock_spin_or_contention"),
    ({"hot_method_ratio": .55}, "business_thread_hotspot"),
])
def test_compare(changes, expected):
    data = matrix(1800, [BASE] * 5 + [dict(BASE, cpu_cores=2, **changes)] * 5)
    result = review.compare(review.samples(data, LABELS), 1500)
    assert [h["id"] for h in result["candidates"] if h["state"] == "signal"] == [expected]
    assert result["recommendations"][0]["id"] == expected
    advice = result["recommendations"][0]
    assert advice["risk"] == "read_only" and advice["requires_human_review"]
    assert all(advice["guidance"][key] for key in ("precheck", "change_risk", "rollback"))
    assert advice["verification"]["policy"] == review.POLICY


def test_no_signal_does_not_recommend_a_change():
    comparison = review.compare({}, 1500)
    advice, = comparison["recommendations"]
    assert advice["id"] == "collect_context"
    assert "暂缓" in advice["guidance"]["rollback"]
    assert not advice["verification"]["signal_metrics"]


@pytest.mark.parametrize("change,state", [
    ({}, "recovered"), ({"requests_per_minute": 0}, "unknown"),
    ({"requests_per_minute": 201}, "unknown"), ({"error_ratio": .1}, "not_recovered"),
    ({"p95_ms": 350}, "not_recovered"), ({"p95_ms": "NaN"}, "unknown"),
])
def test_all_windows_required(change, state):
    rows = [BASE] * 15
    rows[7] = dict(BASE, **change)
    if change.get("requests_per_minute") == 201:
        rows = [rows[7]] * 15
    data = review.samples(matrix(1800, rows), LABELS)
    assert review.verify(data, 1800, 300)["outcome"] == state


@pytest.mark.parametrize("change,expected", [
    ({}, "recovered"), ({"gc_cpu_ratio": .25}, "partially_recovered"),
    ({"gc_cpu_ratio": .4}, "partially_recovered"),
    ({"gc_cpu_ratio": "NaN"}, "unknown"), ({"requests_per_minute": 100}, "unknown"),
    ({"p95_ms": 310}, "not_recovered"),
])
def test_verify_change_checks_the_selected_signal(change, expected):
    incident = dict(BASE, cpu_cores=2, gc_cpu_ratio=.4)
    comparison = review.compare(review.samples(matrix(900, [BASE] * 5 + [incident] * 5), LABELS), 600)
    rows = [dict(BASE, **change)] * 15
    result = review.verify(review.samples(matrix(2400, rows), LABELS), 2400, 300)
    assessment = review.assess_change(comparison, result, "gc_cpu_pressure")
    assert assessment["outcome"] == expected
    assert assessment["metrics"]["gc_cpu_ratio"]["during"] == .4
    assert len(assessment["metrics"]["gc_cpu_ratio"]["after"]) == 3
    if expected == "unknown":
        assert assessment["reasons"]


@pytest.mark.parametrize("key,signal,change", [
    ("lock_spin_or_contention", "blocked_threads", 15),
    ("business_thread_hotspot", "hot_method_ratio", .6),
    ("cpu_throttling", "throttle_ratio", .45),
    ("traffic_or_queue_growth", "requests_per_minute", 600),
])
def test_original_signal_is_checked_in_every_window(key, signal, change):
    incident = {**BASE, "cpu_cores": 2, signal: change}
    comparison = review.compare(review.samples(matrix(900, [BASE] * 5 + [incident] * 5), LABELS), 600)
    assert signal in comparison["recommendations"][0]["verification"]["signal_metrics"]
    values = review.samples(matrix(2400, [incident] * 5 + [BASE] * 10), LABELS)
    assessment = review.assess_change(comparison, review.verify(values, 2400, 300), key)
    assert assessment["outcome"] == "partially_recovered"
    assert assessment["signal_states"] == ["signal", "not_observed", "not_observed"]


def test_service_improving_does_not_relax_recovery_gate():
    rows = [dict(BASE, p95_ms=400)] * 5 + [BASE] * 10
    result = review.verify(review.samples(matrix(2400, rows), LABELS), 2400, 300)
    trend = review.assess_change({"before": {"metrics": BASE}}, result)
    assert trend["outcome"] == "partially_recovered"
    assert result["outcome"] == "not_recovered"
    assert trend["reasons"] == ["high_p95_ms"]


def test_ambiguous_or_wrong_series_never_used():
    data = matrix(1800, [BASE] * 15)
    result = data["data"]["result"]
    result.append(result[0])
    result[-2]["metric"]["pod_uid"] = "old"
    samples = review.samples(data, LABELS)
    assert "cpu_cores" not in samples and "error_ratio" not in samples
    assert review.verify(samples, 1800, 300)["outcome"] == "unknown"


def test_query_is_scoped_and_bounded(monkeypatch):
    monkeypatch.setenv("AIOPS_PROMETHEUS_URL", "https://metrics.example.test")
    monkeypatch.setenv("AIOPS_PROMETHEUS_TOKEN", "private")
    response = Mock()
    response.read.return_value = json.dumps(matrix(1800, [BASE] * 10)).encode()
    opener = Mock()
    opener.open.return_value.__enter__ = Mock(return_value=response)
    opener.open.return_value.__exit__ = Mock(return_value=False)
    monkeypatch.setattr(review, "build_opener", lambda *args: opener)
    assert review.query(LABELS, 1800, 10)["cpu_cores"]
    request = opener.open.call_args.args[0]
    assert request.get_header("Authorization") == "Bearer private"
    assert "private" not in request.full_url
    params = parse_qs(urlsplit(request.full_url).query)
    assert params["time"] == ["1800"]
    assert 'pod_uid="uid-a"' in params["query"][0]
    assert params["query"][0].endswith("[10m]")
    response.read.return_value = b"x" * 524289
    with pytest.raises(review.MetricsUnavailable, match="metrics_too_large"):
        review.query(LABELS, 1800, 10)


def test_multiple_signals_and_missing_bucket():
    during = dict(BASE, gc_cpu_ratio=.25, throttle_ratio=.3)
    series = review.samples(matrix(1800, [BASE] * 5 + [during] * 5), LABELS)
    del series["blocked_threads"][1800]
    result = review.compare(series, 1500)
    assert {item["id"] for item in result["recommendations"]} == {"cpu_throttling", "gc_cpu_pressure"}
    assert result["during"]["missing"] == ["blocked_threads"]


def test_remote_plain_http_rejected_before_transport(monkeypatch):
    monkeypatch.setenv("AIOPS_PROMETHEUS_URL", "http://metrics.example.test")
    opener = Mock()
    monkeypatch.setattr(review, "build_opener", opener)
    with pytest.raises(review.MetricsUnavailable, match="metrics_not_configured"):
        review.query(LABELS, 1800, 10)
    opener.assert_not_called()


@pytest.mark.parametrize("gap", ["none", "empty", "stale", "duplicate", "missing_minute", "optional"])
def test_coverage_probe_matches_verification_windows(monkeypatch, capsys, gap):
    from tools import check_incident_metrics as probe

    def fetch(labels, end, minutes):
        assert labels == LABELS and minutes == 20
        body = matrix(end, [BASE] * 20)
        rows = body["data"]["result"]
        request_series = next(row for row in rows if row["metric"]["__name__"] == "aiops:requests_per_minute")
        if gap == "empty":
            rows.clear()
        elif gap == "stale":
            request_series["metric"]["pod_uid"] = "another-pod"
        elif gap == "duplicate":
            rows.append(request_series)
        elif gap == "missing_minute":
            request_series["values"].pop(4)
        elif gap == "optional":
            rows.pop(0)
        return review.samples(body, labels)

    monkeypatch.setattr(review, "query", fetch)
    code = probe.main(["--cluster", "prod", "--namespace", "orders", "--pod", "api-1", "--pod-uid", "uid-a"])
    result = json.loads(capsys.readouterr().out)
    assert result["windows"] == 4
    assert result["end"] - result["start"] == 1200
    assert "outcome" not in result
    if gap in ("none", "optional"):
        assert code == 0 and not result["missing_business"]
        assert result["complete"]["cpu_cores"] == (0 if gap == "optional" else 4)
    else:
        assert code == 1 and "requests_per_minute" in result["missing_business"]
        assert result["complete"]["requests_per_minute"] == (3 if gap == "missing_minute" else 0)


def test_coverage_without_source_never_prints_credentials(monkeypatch, capsys):
    from tools import check_incident_metrics as probe

    monkeypatch.delenv("AIOPS_PROMETHEUS_URL", raising=False)
    monkeypatch.setenv("AIOPS_PROMETHEUS_TOKEN", "do-not-print")
    assert probe.main(["--cluster", "prod", "--namespace", "orders", "--pod", "api-1", "--pod-uid", "uid-a"]) == 2
    assert json.loads(capsys.readouterr().out) == {"status": "unavailable", "reason": "metrics_not_configured"}


def _proxy():
    from backend.core.kubectl import KubectlExecutor
    runner = KubectlExecutor("", "qa")
    runner.get_pod_json = Mock(return_value={"metadata": {"name": "api-1", "uid": "uid-a", "namespace": "orders"}})
    return runner


def test_proxy_only_accepts_uid_bound_rules_and_aggregates_sources(monkeypatch):
    from tools.check_incident_metrics import check_service

    monkeypatch.setenv("AIOPS_PROMETHEUS_TOKEN", "never-pass-to-kubectl")
    runner = _proxy()
    raw = {"status": "success", "data": {"resultType": "vector", "result": [
        {"metric": {"__name__": "http_server_requests_seconds_max"}, "value": [1800, "73"]},
    ]}}
    wrong = matrix(1800, [BASE] * 20)
    for row in wrong["data"]["result"]:
        row["metric"]["pod_uid"] = "stale"
    runner._run = Mock(side_effect=[(0, json.dumps(data), "") for data in (wrong, raw, raw)])
    report = check_service(runner, ("monitor", "prom", 9090), LABELS, 1800)
    assert report["missing_business"] == list(review.BUSINESS_METRICS)
    assert report["source_series_by_name_only"]["kubernetes_namespace"] == {"http_server_requests_seconds_max": 73}
    assert runner.get_pod_json.call_count == 2
    for index, call in enumerate(runner._run.call_args_list):
        args = call.args[0]
        assert args[:3] == ["--request-timeout=8s", "get", "--raw"]
        assert "never-pass-to-kubectl" not in str(args)
        url = urlsplit(args[-1])
        assert url.path == "/api/v1/namespaces/monitor/services/http:prom:9090/proxy/api/v1/query"
        params = parse_qs(url.query)
        assert params["time"] == ["1800"]
        expression = params["query"][0]
        if index == 0:
            assert expression.endswith("[20m]") and 'pod_uid="uid-a"' in expression
        else:
            assert expression.startswith("count by (__name__,cluster,pod_uid,kubernetes_pod_uid,status,state,le)")
            assert 'namespace="orders"' in expression
            assert ('kubernetes_pod_name="api-1"' if index == 2 else 'pod="api-1"') in expression


def test_metric_discovery_never_exports_foreign_labels_or_promotes_aliases():
    from services import incident_sources as sources
    from services.micrometer_snapshot import ServiceReader

    reader = ServiceReader(_proxy(), ("monitor", "prom", 9090), LABELS, 1800)

    def row(name, **labels):
        return {"metric": {"__name__": name, **labels}, "value": [1800, "1"]}

    body = {"status": "success", "data": {"resultType": "vector", "result": [
        row("up"), row("up", cluster="foreign", pod_uid="old-uid"),
        row("aiops:cpu_cores", cluster="prod", pod_uid="uid-a"),
        row("aiops:error_ratio", cluster="prod", kubernetes_pod_uid="uid-a"),
        row("aiops:p95_ms", cluster="prod", pod_uid="uid-a", kubernetes_pod_uid="old-uid")]}}
    result = sources._summarize(body, reader, True)
    assert result["counts"] == {"up": 2}
    assert result["matching_rules"] == ["cpu_cores"]
    assert set(result["raw_identity"]) == {"cluster_missing", "uid_missing", "cluster_mismatch", "uid_mismatch"}
    assert set(result["rule_identity"]) == {"matched", "uid_alias", "uid_mismatch"}
    assert "foreign" not in str(result) and "old-uid" not in str(result)
    assert sources._summarize(body, reader, False)["matching_rules"] == []
    rows = body["data"]["result"]
    assert result["http_status"] == "no_requests_metric"
    rows.append(row("http_server_requests_seconds_count", status="200"))
    assert sources._summarize(body, reader, True)["http_status"] == "no_5xx_series"
    rows.append(row("http_server_requests_seconds_count", status="503"))
    assert sources._summarize(body, reader, True)["http_status"] == "has_5xx_series"
    rows.append(row("http_server_requests_seconds_count"))
    assert sources._summarize(body, reader, True)["http_status"] == "status_incomplete"
    body["data"]["result"][0]["value"][0] = 1799
    with pytest.raises(review.MetricsUnavailable, match="metrics_incomplete"):
        sources._summarize(body, reader, True)


def test_proxy_complete_windows_use_one_query_and_preserve_low_traffic(monkeypatch, capsys):
    from tools import check_incident_metrics as probe
    from backend.core.kubectl import KubectlExecutor

    runner = _proxy()
    runner._run = Mock(return_value=(0, json.dumps(matrix(1800, [dict(BASE, requests_per_minute=1)] * 20)), ""))
    monkeypatch.setattr(probe, "time", Mock(time=lambda: 1860))
    monkeypatch.setattr(KubectlExecutor, "get_pod_json", runner.get_pod_json)
    monkeypatch.setattr(KubectlExecutor, "_run", runner._run)
    assert probe.main(["--cluster", "prod", "--namespace", "orders", "--pod", "api-1", "--pod-uid", "uid-a",
                       "--context", "qa", "--prometheus-service", "monitor/prom:9090"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["status"] == "business_windows_complete" and result["end"] == 1800
    assert "source_series_by_name_only" not in result and "outcome" not in result
    runner._run.assert_called_once()
    assert runner.get_pod_json.call_count == 2


def test_proxy_rejects_replacement_after_successful_query():
    from tools.check_incident_metrics import check_service

    runner = _proxy()
    runner._run = Mock(return_value=(0, json.dumps(matrix(1800, [BASE] * 20)), ""))
    runner.get_pod_json.side_effect = [runner.get_pod_json.return_value,
                                       {"metadata": {"name": "api-1", "uid": "new", "namespace": "orders"}}]
    with pytest.raises(review.MetricsUnavailable, match="target_changed_or_unavailable"):
        check_service(runner, ("monitor", "prom", 9090), LABELS, 1800)
    runner._run.assert_called_once()


@pytest.mark.parametrize("failure", ["denied", "malformed", "oversized", "partial"])
def test_proxy_does_not_fallback_on_errors(failure):
    from tools.check_incident_metrics import check_service

    runner = _proxy()
    result = {"denied": (1, "", "access denied"), "malformed": (0, "error", ""),
              "oversized": (0, "x" * 524289, ""),
              "partial": (0, json.dumps(dict(matrix(1800, [BASE] * 20), warnings=["partial"])), "")}
    runner._run = Mock(return_value=result[failure])
    with pytest.raises(review.MetricsUnavailable):
        check_service(runner, ("monitor", "prom", 9090), LABELS, 1800)
    runner._run.assert_called_once()


@pytest.mark.parametrize("options", [
    ["--context", "qa"], ["--prometheus-service", "ns/prom:9090"],
    ["--context", "qa", "--prometheus-service", "other/../secret:9090"],
    ["--context", "qa", "--prometheus-service", "monitor/prom:99999"],
])
def test_proxy_requires_explicit_context_and_valid_service(options):
    from tools.check_incident_metrics import main

    with pytest.raises(SystemExit) as exc:
        main(["--cluster", "prod", "--namespace", "orders", "--pod", "api-1", "--pod-uid", "uid-a", *options])
    assert exc.value.code == 2


@pytest.mark.parametrize("extra", [
    {"uri": "/health"}, {"status": "200"}, {"le": "5"}, {"quantile": "0.9"},
    {"container": "sidecar"}, {"container_id": "sidecar-id"}, {"instance": "sidecar:8080"},
    {"kubernetes_namespace": "other"}, {"kubernetes_pod_name": "api-2"}, {"kubernetes_pod_uid": "old"},
])
def test_inconsistent_or_partial_scope_cannot_prove_recovery(extra):
    body = matrix(1800, [BASE] * 20)
    for series in body["data"]["result"]:
        if series["metric"]["__name__"] == "aiops:p95_ms":
            series["metric"].update(extra)
    values = review.samples(body, LABELS)
    assert review.coverage_from_samples(values, 1800)["missing_business"] == ["p95_ms"]
    assert review.verify(values, 1800, 300)["outcome"] == "unknown"


def test_one_cpu_snapshot_cannot_establish_business_recovery():
    end = 1800
    record = review.verify({"cpu_cores": {end: .086178941}}, end, None)
    summary = review._review_metrics({}, record)
    assert record["outcome"] == "unknown"
    assert "cpu_cores" not in summary["metrics"]
    assert [check["end"] for check in summary["checks"]] == [1200, 1500, 1800]
    for check in summary["checks"]:
        assert check["state"] == "unknown" and check["traffic_ratio"] is None
        assert set(check["reasons"]) == {"missing_baseline", "insufficient_requests",
                                         "missing_p95_ms", "missing_error_ratio"}


def test_summary_preserves_zero_missing_middle_and_change_binding():
    comparison = {"before": {"metrics": {"error_ratio": 0}}, "during": {"metrics": {"error_ratio": .03}},
                  "recommendations": [{"id": "gc_cpu_pressure", "check": "check GC"}]}
    events = [{"event_id": "c", "type": "incident_comparison", "result": comparison}]
    assert review.review_summary(events)["pod_windows"]["metrics"]["error_ratio"]["before"] == 0
    events.insert(0, {"event_id": "f", "type": "incident_feedback",
                      "result": {"decision": "applied", "change_ref": "A-1", "comparison_id": "c",
                                 "recommendation": "gc_cpu_pressure"}})
    record = {"feedback_id": "f", "change_ref": "A-1", "windows": [
        {"metrics": {"error_ratio": 0}}, {"metrics": {}}, {"metrics": {"error_ratio": .001}}],
        "assessment": {"outcome": "unknown", "reasons": ["missing_error_ratio"]}}
    events.insert(0, {"type": "incident_verification", "result": record})
    summary = review.review_summary(events)
    assert summary["pod_windows"]["metrics"]["error_ratio"]["after"] == [0, None, .001]
    assert summary["pod_windows"]["reasons"] == ["missing_error_ratio"]
    record["change_ref"] = "A-2"
    summary = review.review_summary(events)
    assert "pod" not in summary and not summary["pod_windows"]["metrics"]["error_ratio"]["after"]


@pytest.mark.parametrize("missing,breach,value", [
    ("p95_ms", "error_ratio", .03),
    ("error_ratio", "p95_ms", 400),
])
def test_known_breach_with_valid_traffic_is_not_hidden_by_missing_other_sli(missing, breach, value):
    rows = [dict(BASE) for _ in range(15)]
    for row in rows[-5:]:
        row.pop(missing)
        row[breach] = value
    data = review.samples(matrix(1800, rows), LABELS)
    result = review.verify(data, 1800, 300)
    last = result["windows"][-1]
    assert result["outcome"] == last["state"] == "not_recovered"
    assert set(last["reasons"]) == {"missing_" + missing, "high_" + breach}

    # An isolated measurement with insufficient traffic is not proof of business deterioration.
    for row in rows[-5:]:
        row["requests_per_minute"] = 10
    result = review.verify(review.samples(matrix(1800, rows), LABELS), 1800, 300)
    assert result["outcome"] == "unknown"


def test_partial_container_jvm_series_cannot_clear_original_signal():
    incident = dict(BASE, gc_cpu_ratio=.4)
    comparison = review.compare(review.samples(matrix(900, [BASE] * 5 + [incident] * 5), LABELS), 600)
    body = matrix(2400, [BASE] * 15)
    for series in body["data"]["result"]:
        if series["metric"]["__name__"] == "aiops:gc_cpu_ratio":
            series["metric"]["container"] = "healthy-sidecar"
    result = review.verify(review.samples(body, LABELS), 2400, 300)
    assessment = review.assess_change(comparison, result, "gc_cpu_pressure")
    assert result["outcome"] == "recovered"  # business SLI remains independent
    assert assessment["outcome"] == "unknown"
    assert assessment["signal_states"] == ["unknown"] * 3
