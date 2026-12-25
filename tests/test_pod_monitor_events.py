import json

from backend.pod_monitor import KubectlRunner, parse_pod_info


class FakeKubectl:
    def __init__(self, items):
        self.items = items
        self.calls = []

    def run(self, *args, **kwargs):
        self.calls.append((args, kwargs))
        return 0, json.dumps({"items": self.items}), ""


def test_pod_events_preserve_identity_and_involved_object_for_signal_classification():
    items = [
        {
            "type": "Warning", "reason": "BackOff", "message": "Back-off restarting",
            "uid": "event-old", "count": 3,
            "firstTimestamp": "2026-11-28T01:00:00Z",
            "lastTimestamp": "2026-11-28T01:01:00Z",
            "source": {"component": "kubelet"},
            "involvedObject": {
                "kind": "Pod", "namespace": "orders", "name": "orders-1", "uid": "pod-uid-1",
            },
        },
        {
            "type": "Warning", "reason": "Unhealthy", "message": "Readiness failed",
            "metadata": {"uid": "event-new"}, "eventType": "Warning",
            "involvedObject": {"kind": "Pod", "namespace": "orders", "name": "orders-1", "uid": "pod-uid-1"},
        },
    ]
    kubectl = FakeKubectl(items)
    runner = object.__new__(KubectlRunner)
    runner.run = kubectl.run

    events = runner.get_pod_events("orders", "orders-1")

    assert [event["uid"] for event in events] == ["event-new", "event-old"]
    assert events[1] == {
        "type": "Warning", "event_type": "Warning", "reason": "BackOff",
        "message": "Back-off restarting", "uid": "event-old", "event_uid": "event-old",
        "count": 3, "first_time": "2026-11-28T01:00:00Z",
        "last_time": "2026-11-28T01:01:00Z", "source": "kubelet",
        "involvedObject": items[0]["involvedObject"],
        "involved_object": items[0]["involvedObject"],
    }


def test_pod_events_fail_closed_without_identity():
    runner = object.__new__(KubectlRunner)
    runner.run = lambda *args, **kwargs: (1, "", "forbidden")
    assert runner.get_pod_events("orders", "orders-1") == []


def test_parse_pod_info_preserves_structured_last_state_for_oom_evidence():
    pod = {
        "metadata": {"name": "orders-1", "namespace": "orders", "uid": "pod-uid-1"},
        "spec": {"containers": [{"name": "app", "image": "orders:1"}]},
        "status": {
            "phase": "Running",
            "containerStatuses": [{
                "name": "app",
                "ready": True,
                "restartCount": 2,
                "state": {"running": {"startedAt": "2026-11-28T01:02:00Z"}},
                "lastState": {"terminated": {
                    "exitCode": 137,
                    "reason": "OOMKilled",
                    "startedAt": "2026-11-28T01:00:00Z",
                    "finishedAt": "2026-11-28T01:01:00Z",
                }},
            }],
        },
    }

    container = parse_pod_info(pod)["containers"][0]

    assert container["restart_count"] == 2
    assert container["last_state"] == pod["status"]["containerStatuses"][0]["lastState"]
