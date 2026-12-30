from datetime import datetime, timezone
from unittest.mock import Mock

import pytest

from backend import pod_monitor as monitor
from models.schema import DEFAULT_ALERT_RULES
from services.anomaly_detector import AnomalyDetector


@pytest.fixture
def pipeline(monkeypatch):
    runner = monitor.KubectlRunner.__new__(monitor.KubectlRunner)
    runner.run = Mock(return_value=(0, "api 950m 900Mi", ""))
    container = {"resources": {"limits": {"cpu": "500m", "memory": "512Mi"}}}
    runner.get_pod_json = Mock(return_value={
        "metadata": {"uid": "pod-a"},
        "spec": {"containers": [container, container]},
        "status": {"phase": "Running"},
    })
    history = []
    monkeypatch.setattr(monitor, "_metrics_history", {"local/ns/api": history})
    detector = AnomalyDetector()
    detector._record_event = Mock()
    detector._is_duplicate = Mock(return_value=False)
    detector.get_all_rules = lambda: DEFAULT_ALERT_RULES
    return runner, history, detector


def test_top_through_rules_and_status_identity(pipeline):
    runner, history, detector = pipeline
    point = monitor._poll_point(runner, "ns", "api")
    assert point["cpu_m"] == 950
    assert point["top_metrics"]["cpu_percent"] == 95
    history.append(point)
    assert "pod_info" not in monitor.get_metrics_history("local", "ns", "api")[0]
    detector._run_detection_cycle()
    event = detector._record_event.call_args.kwargs
    assert event["rule_metric"] == "memory.usagePercent"
    uid, _ = detector._pod_identity(event["metrics_json"], "api")
    assert detector._proactive_signal(point, uid)["signal_id"] == "pod-a"


def test_unknown_data_and_partial_limits(pipeline):
    runner, history, detector = pipeline
    runner.get_pod_json.return_value["spec"]["containers"].append({})
    point = monitor._poll_point(runner, "ns", "api")
    assert "cpu_percent" not in point["top_metrics"]
    assert "memory_percent" not in point["top_metrics"]
    assert monitor.parse_top_metrics("api 1 1Gi")["memory_bytes"] == 2**30
    assert "cpu_millicores" not in monitor.parse_top_metrics("unknown 0Mi")
    point["container_metrics"] = {"jvm": {
        "gc_pause_ms": 501, "thread_count": 501, "heap_usage_percent": 91,
    }}
    history.append(point)
    detector._run_detection_cycle()
    assert {call.kwargs["rule_metric"] for call in detector._record_event.call_args_list} == {
        "jvm.gcPauseMs", "jvm.threadCount", "jvm.heapUsagePercent",
    }


@pytest.mark.parametrize("interrupt", ["none", "stale", "replacement", "low", "missing"])
def test_duration_requires_fresh_continuous_observations(pipeline, monkeypatch, interrupt):
    runner, history, detector = pipeline
    detector.get_all_rules = lambda: DEFAULT_ALERT_RULES[:1]
    for index in range(6):
        now = 1700000000 + 60 * index
        monkeypatch.setattr("services.anomaly_detector.time.time", lambda: now)
        point = monitor._poll_point(runner, "ns", "api")
        point["ts"] = datetime.fromtimestamp(now, timezone.utc).isoformat()
        if index == 3:
            if interrupt == "stale":
                point["ts"] = history[0]["ts"]
            if interrupt == "replacement":
                point["pod_info"]["uid"] = "pod-b"
            if interrupt == "low":
                point["top_metrics"]["cpu_percent"] = 79
            if interrupt == "missing":
                point["top_metrics"].clear()
        history.append(point)
        for _ in range(5):
            detector._run_detection_cycle()
        if index < 5:
            detector._record_event.assert_not_called()
    assert detector._record_event.call_count == int(interrupt == "none")
