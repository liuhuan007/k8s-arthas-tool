import threading
from unittest.mock import Mock

import pytest

from services import service_review as service, incident_review as review, service_watch

IDENTITY = dict(cluster="prod", namespace="orders", service="checkout", service_uid="svc-1")
TARGET = dict(cluster="prod", namespace="orders", pod="api-1", pod_uid="uid-a")
BINDING = {**IDENTITY, **TARGET, "version": "v2", "__name__": "aiops:replica_release_timestamp_seconds"}


def matrix(rows):
    return {"status": "success", "data": {"resultType": "matrix", "result": rows}}


def row(labels, value, n=15):
    return {"metric": labels, "values": [[1800 - i * 60, str(value)] for i in range(n)]}


def test_unique_binding_requires_matching_uid_version_and_fresh_sample():
    valid = row(BINDING, 1600, 1)
    assert service._identify(matrix([valid]), TARGET, 1800) == (IDENTITY, "v2")
    for rows in ([], [valid, row(dict(BINDING, service_uid="other"), 1600)],
                 [row(dict(BINDING, version=""), 1600)], [row(dict(BINDING, pod_uid="new"), 1600)]):
        assert service._identify(matrix(rows), TARGET, 1800) is None
    assert service._identify(matrix([valid]), TARGET, 1860) is None


@pytest.mark.parametrize("change,expected", [
    ("ok", "recovered"), ("no_traffic", "unknown"), ("low_traffic", "unknown"),
    ("new_uid", "unknown"), ("pod_only", "unknown"), ("alias", "unknown"), ("route", "unknown"), ("lost_minute", "unknown"),
    ("duplicates", "unknown"), ("slow", "not_recovered"), ("errors", "not_recovered"),
    ("unavailable", "unknown"), ("invalid_baseline", "unknown"),
])
def test_service_verification_uses_only_complete_service_series(monkeypatch, change, expected):
    labels = IDENTITY.copy()
    if change == "new_uid":
        labels["service_uid"] = "recreated"
    if change == "alias":
        labels["kubernetes_pod_name"] = "api-1"
    if change == "route":
        labels["uri"] = "/one-route"
    if change == "pod_only":
        labels["pod"] = "api-1"
    rows = [row(dict(labels, __name__="aiops:service_" + k), v)
            for k, v in (("requests_per_minute", 300), ("p95_ms", 100), ("error_ratio", .001))]
    if change == "duplicates":
        rows.append(rows[0])
    if change == "lost_minute":
        rows[0]["values"].pop()
    if change == "no_traffic":
        rows[0]["values"][0][1] = "0"
    if change == "low_traffic":
        rows[0] = row(rows[0]["metric"], 220)
    if change == "slow":
        rows[1]["values"][0][1] = "300"
    if change == "errors":
        rows[2]["values"][0][1] = "0.005"

    def fetch(identity, rules, end, minutes, parse):
        assert identity == IDENTITY and rules == service.SERVICE and minutes == 15
        if change == "unavailable":
            raise review.MetricsUnavailable("metrics_unavailable")
        return parse(matrix(rows))

    monkeypatch.setattr(review, "fetch_matrix", fetch)
    baseline = {"requests_per_minute": 300, "min_requests_per_minute": int(change != "invalid_baseline")}
    result = service.verification({"identity": IDENTITY, "before": {"metrics": baseline}}, 1800)
    assert result["outcome"] == expected
    assert len(result["windows"]) == 3


def test_watch_startup_and_stop(monkeypatch):
    database = Mock()
    monkeypatch.delenv("AIOPS_SERVICE_REVIEW_ENABLED", raising=False)
    assert service_watch.start_watch(database) is None
    monkeypatch.setenv("AIOPS_SERVICE_REVIEW_ENABLED", "1")
    called = threading.Event()
    monkeypatch.setattr(service_watch, "tick", lambda db, now, stop: called.set())
    stop = service_watch.start_watch(database)
    try:
        assert called.wait(3)
    finally:
        stop.set()


def test_detector_uses_lazy_database_and_stops_watch(monkeypatch):
    from services.anomaly_detector import AnomalyDetector

    database, stopped = Mock(), threading.Event()
    detector = AnomalyDetector()
    monkeypatch.setenv("AIOPS_SERVICE_REVIEW_ENABLED", "1")
    monkeypatch.setattr(detector, "_get_db", lambda: database)
    monkeypatch.setattr(detector, "_detection_loop", lambda: None)
    start = Mock(return_value=stopped)
    monkeypatch.setattr(service_watch, "start_watch", start)
    detector.start()
    detector.start()
    detector.stop()
    start.assert_called_once_with(database)
    assert stopped.is_set()
