import json
import threading
from copy import deepcopy
from types import SimpleNamespace

import pytest

import services.anomaly_detector as detector_module
from services.anomaly_detector import AnomalyDetector
from services.agent_harness import evidence_hub as hub_module


class FakeDatabase:
    def fetch_one(self, *args, **kwargs):
        raise AssertionError("proactive triage must not look up an admin user")


class FakeHub:
    def __init__(self):
        self.calls = []
        self.session_count = 0
        self.fail_next_trigger = False
        self.on_trigger = None

    def trigger_proactive_triage(self, **kwargs):
        self.calls.append(kwargs)
        if self.fail_next_trigger:
            self.fail_next_trigger = False
            raise RuntimeError("triage unavailable")
        if self.on_trigger:
            callback, self.on_trigger = self.on_trigger, None
            callback()
        self.session_count += 1
        return {"session_id": f"session-{self.session_count}"}

    def supplement_proactive_evidence(self, session_id, signal_facts, workload):
        self.calls.append({
            "session_id": session_id, "signal_facts": signal_facts, "workload": workload,
        })
        return {"session_id": session_id, "supplemented": True}


class DeferredThread:
    targets = []

    def __init__(self, *, target, daemon, name):
        self.target = target
        self.targets.append(target)

    def start(self):
        pass


@pytest.fixture
def triage(monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(
        detector_module, "time",
        SimpleNamespace(time=lambda: now[0], monotonic=lambda: now[0], sleep=lambda _: None),
    )
    DeferredThread.targets = []
    monkeypatch.setattr(
        detector_module, "threading",
        SimpleNamespace(Thread=DeferredThread, Lock=threading.Lock),
    )
    database = FakeDatabase()
    hub = FakeHub()
    monkeypatch.setattr(hub_module, "get_evidence_hub", lambda database: hub)
    detector = AnomalyDetector(db=database)
    detector._auto_triage_merge_window = 0
    return SimpleNamespace(detector=detector, database=database, hub=hub, now=now)


def _resource(kind, name, owners=None):
    return {
        "kind": kind,
        "metadata": {
            "name": name,
            "namespace": "orders",
            "ownerReferences": owners or [],
        },
    }


def _owner_reader():
    objects = {
        ("ReplicaSet", "orders-rs"): _resource("ReplicaSet", "orders-rs", [{
            "kind": "Deployment", "name": "orders", "controller": True,
        }]),
        ("Deployment", "orders"): _resource("Deployment", "orders"),
    }
    calls = []

    def read(cluster, kind, namespace, name):
        calls.append((cluster, kind, namespace, name))
        return deepcopy(objects.get((kind, name), {}))

    return read, calls


def _snapshot(pod, uid, containers=None, restart=1):
    return {
        "pod_info": {
            "name": pod,
            "namespace": "orders",
            "uid": uid,
            "phase": "Running",
            "containers": containers or [{"name": "app", "state_reason": "", "restart_count": restart}],
        },
        "target_container": "app",
    }


def _schedule(triage, pod, uid, **overrides):
    kwargs = {
        "event_id": 1,
        "cluster": "prod",
        "namespace": "orders",
        "pod": pod,
        "rule_name": "cpu_high",
        "rule_id": "rule-7",
        "rule_metric": "cpu.usagePercent",
        "severity": "warning",
        "message": "cpu > 90%",
        "metrics_json": _snapshot(pod, uid),
    }
    kwargs.update(overrides)
    triage.detector._schedule_proactive_triage(**kwargs)


def _run_pending():
    targets = list(DeferredThread.targets)
    DeferredThread.targets.clear()
    for target in targets:
        target()


def test_same_deployment_and_rule_merges_pods_and_containers_once(triage):
    reader, calls = _owner_reader()
    triage.detector._metadata_reader = reader
    pod = _resource("Pod", "orders-1", [{
        "kind": "ReplicaSet", "name": "orders-rs", "controller": True,
    }])

    _schedule(
        triage, "orders-1", "uid-1", metrics_json={
            **_snapshot("orders-1", "uid-1", [
                {"name": "app"}, {"name": "sidecar"},
            ]), "pod_json": pod,
        },
    )
    _schedule(triage, "orders-2", "uid-2", metrics_json={
        **_snapshot("orders-2", "uid-2"),
        "pod_json": _resource("Pod", "orders-2", [{
            "kind": "ReplicaSet", "name": "orders-rs", "controller": True,
        }]),
    })
    _run_pending()

    assert len(triage.hub.calls) == 1
    call = triage.hub.calls[0]
    assert call["cluster"] == "prod"
    assert call["namespace"] == "orders"
    assert call["workload"] == {
        "cluster": "prod",
        "namespace": "orders",
        "workload_kind": "Deployment",
        "workload_name": "orders",
        "workload_unresolved": False,
        "pods": [
            {"pod_name": "orders-1", "pod_uid": "uid-1", "containers": [
                {"name": "app"}, {"name": "sidecar"},
            ]},
            {"pod_name": "orders-2", "pod_uid": "uid-2", "containers": [{"name": "app"}]},
        ],
    }
    assert call["signal_type"] == "status"
    assert call["signal_id"] == "uid-1"
    assert call["status_fingerprint"]
    assert "user_id" not in call
    assert calls == [
        ("prod", "ReplicaSet", "orders", "orders-rs"),
        ("prod", "Deployment", "orders", "orders"),
        ("prod", "ReplicaSet", "orders", "orders-rs"),
        ("prod", "Deployment", "orders", "orders"),
    ]
    assert list(triage.detector._auto_triage_history) == [
        "prod/orders/Deployment/orders/rule-7",
    ]


def test_workload_rule_cooldown_lasts_900_seconds_and_allows_new_status_session(triage):
    triage.detector._metadata_reader, _ = _owner_reader()

    def deployment_snapshot(number, restart=1):
        return {
            **_snapshot(f"orders-{number}", f"uid-{number}", restart=restart),
            "pod_json": _resource(f"Pod", f"orders-{number}", [{
                "kind": "ReplicaSet", "name": "orders-rs", "controller": True,
            }]),
        }

    _schedule(triage, "orders-1", "uid-1", metrics_json=deployment_snapshot(1))
    _run_pending()
    _schedule(triage, "orders-2", "uid-2", metrics_json=deployment_snapshot(2))
    _run_pending()
    assert len(triage.hub.calls) == 2
    assert triage.hub.calls[1]["session_id"] == "session-1"

    triage.now[0] += 899
    _schedule(triage, "orders-3", "uid-3", metrics_json=deployment_snapshot(3))
    _run_pending()
    assert len(triage.hub.calls) == 3
    supplement = triage.hub.calls[2]
    assert supplement["session_id"] == "session-1"
    assert supplement["signal_facts"] == [{
        "signal_type": "status", "source_uid": "uid-3", "evidence_type": "pod_snapshot",
        "facts": AnomalyDetector._status_snapshot(deployment_snapshot(3), "uid-3"),
    }]
    assert supplement["workload"]["pods"] == [
        {"pod_name": "orders-3", "pod_uid": "uid-3", "containers": [{"name": "app"}]},
    ]
    assert triage.detector._auto_triage_sessions == {
        "prod/orders/Deployment/orders/rule-7": "session-1",
    }

    triage.now[0] += 1
    _schedule(triage, "orders-3", "uid-3", metrics_json=deployment_snapshot(3, restart=2))
    _run_pending()
    assert len(triage.hub.calls) == 4
    assert "signal_id" in triage.hub.calls[3]
    assert triage.hub.calls[3]["signal_id"] == "uid-3"
    assert triage.hub.calls[3]["status_fingerprint"] != triage.hub.calls[0]["status_fingerprint"]
    assert triage.detector._auto_triage_sessions == {
        "prod/orders/Deployment/orders/rule-7": "session-2",
    }


def test_status_fingerprint_is_stable_and_uses_structured_status_only(triage):
    triage.detector._metadata_reader = _owner_reader()[0]
    first = _snapshot("orders-1", "uid-1")
    reordered = {
        "target_container": "app",
        "pod_info": {
            "containers": [{"restart_count": 1, "state_reason": "", "name": "app"}],
            "phase": "Running", "uid": "uid-1", "namespace": "orders", "name": "orders-1",
        },
    }
    _schedule(triage, "orders-1", "uid-1", metrics_json=first)
    _run_pending()
    _schedule(triage, "orders-1", "uid-1", metrics_json=reordered)
    _run_pending()
    assert len(triage.hub.calls) == 2
    assert triage.hub.calls[1]["session_id"] == "session-1"

    triage.detector._auto_triage_history.clear()
    _schedule(triage, "orders-1", "uid-1", metrics_json=reordered)
    _run_pending()
    assert triage.hub.calls[-1]["status_fingerprint"] == triage.hub.calls[0]["status_fingerprint"]


def test_warning_event_uses_event_uid_and_never_infers_oom_from_message(triage):
    event = {
        "type": "Warning",
        "reason": "BackOff",
        "message": "Back-off restarting failed container: OOMKilled",
        "uid": "event-uid-1",
        "involvedObject": {"kind": "Pod", "name": "orders-1", "namespace": "orders"},
    }
    _schedule(triage, "orders-1", "uid-1", metrics_json={**_snapshot("orders-1", "uid-1"), "events": [event]})
    _run_pending()

    assert len(triage.hub.calls) == 1
    call = triage.hub.calls[0]
    assert call["signal_type"] == "event"
    assert call["signal_id"] == "event-uid-1"
    assert call["status_fingerprint"] == ""
    assert "OOMKilled" not in call["message"]


def test_merged_batch_preserves_event_and_status_as_independent_sources(triage):
    triage.detector._metadata_reader = _owner_reader()[0]
    abnormal = {
        **_snapshot("orders-1", "uid-1", restart=3),
        "pod_json": _resource("Pod", "orders-1", [{
            "kind": "ReplicaSet", "name": "orders-rs", "controller": True,
        }]),
        "pod_info": {
            **_snapshot("orders-1", "uid-1")["pod_info"],
            "containers": [{"name": "app", "state_reason": "OOMKilled", "restart_count": 3}],
        },
        "events": [{"type": "Warning", "reason": "BackOff", "uid": "event-uid-1"}],
    }
    _schedule(triage, "orders-1", "uid-1", metrics_json=abnormal)
    _schedule(triage, "orders-2", "uid-2", metrics_json={
        **_snapshot("orders-2", "uid-2"),
        "pod_json": _resource("Pod", "orders-2", [{
            "kind": "ReplicaSet", "name": "orders-rs", "controller": True,
        }]),
    })
    _run_pending()

    assert len(triage.hub.calls) == 1
    assert triage.hub.calls[0]["signal_facts"] == [
        {"signal_type": "event", "source_uid": "event-uid-1", "evidence_type": "kubernetes_event",
         "event": abnormal["events"][0]},
        {"signal_type": "status", "source_uid": "uid-1", "evidence_type": "pod_snapshot",
         "facts": {"pod_uid": "uid-1", "status": AnomalyDetector._status_snapshot(abnormal, "uid-1")["status"]}},
        {"signal_type": "status", "source_uid": "uid-2", "evidence_type": "pod_snapshot",
         "facts": {"pod_uid": "uid-2", "status": AnomalyDetector._status_snapshot(_snapshot("orders-2", "uid-2"), "uid-2")["status"]}},
    ]


def test_event_without_uid_falls_back_to_pod_status_signal(triage):
    event = {"type": "Warning", "reason": "BackOff", "message": "OOMKilled"}
    _schedule(triage, "orders-1", "uid-1", metrics_json={**_snapshot("orders-1", "uid-1"), "events": [event]})
    _run_pending()

    call = triage.hub.calls[0]
    assert call["signal_type"] == "status"
    assert call["signal_id"] == "uid-1"
    assert call["status_fingerprint"]


def test_missing_pod_uid_does_not_fabricate_signal_identity(triage):
    _schedule(triage, "orders-1", "", metrics_json=_snapshot("orders-1", ""))
    _run_pending()
    assert triage.hub.calls == []
    assert triage.detector._auto_triage_history == {}


def test_info_severity_does_not_schedule_triage(triage):
    _schedule(triage, "orders-1", "uid-1", severity="info")
    _run_pending()
    assert triage.hub.calls == []
    assert DeferredThread.targets == []


def test_metadata_reader_failure_uses_existing_pod_metadata(triage):
    def unavailable(*args):
        raise RuntimeError("metadata unavailable")

    triage.detector._metadata_reader = unavailable
    _schedule(triage, "orders-1", "uid-1", metrics_json={
        **_snapshot("orders-1", "uid-1"),
        "pod_json": _resource("Pod", "orders-1", [{
            "kind": "ReplicaSet", "name": "orders-rs", "controller": True,
        }]),
    })
    _run_pending()
    workload = triage.hub.calls[0]["workload"]
    assert workload["workload_kind"] == "Pod"
    assert workload["workload_name"] == "orders-1"
    assert workload["workload_unresolved"] is True


def test_unresolvable_owner_uses_pod_fallback(triage):
    triage.detector._metadata_reader = lambda *args: {}
    _schedule(triage, "orders-1", "uid-1", metrics_json={
        **_snapshot("orders-1", "uid-1"),
        "pod_json": _resource("Pod", "orders-1", [{
            "kind": "ReplicaSet", "name": "orders-rs", "controller": True,
        }]),
    })
    _run_pending()
    workload = triage.hub.calls[0]["workload"]
    assert workload["workload_kind"] == "Pod"
    assert workload["workload_name"] == "orders-1"
    assert workload["workload_unresolved"] is True
    assert list(triage.detector._auto_triage_history) == ["prod/orders/Pod/orders-1/rule-7"]


def test_restart_rule_requires_growth_after_initial_baseline(triage):
    def snapshot(restart):
        return {
            **_snapshot("orders-1", "uid-1", restart=restart),
            "pod_info": {
                **_snapshot("orders-1", "uid-1")["pod_info"],
                "containers": [{
                    "name": "app",
                    "restart_count": restart,
                    "last_state": {"terminated": {"reason": "Error", "exit_code": 1}},
                }],
            },
        }

    _schedule(triage, "orders-1", "uid-1", rule_name="restart_count_high", rule_metric="pod.restart_count", metrics_json=snapshot(1))
    _run_pending()
    assert triage.hub.calls == []

    _schedule(triage, "orders-1", "uid-1", rule_name="restart_count_high", rule_metric="pod.restart_count", metrics_json=snapshot(2))
    _run_pending()
    assert len(triage.hub.calls) == 1
    facts = triage.hub.calls[0]["signal_facts"]
    assert facts[0]["facts"]["restart_growth"] == {"app": {"previous": 1, "current": 2}}
    assert facts[0]["facts"]["status"]["containers"][0]["last_state"]["terminated"]["reason"] == "Error"

    _schedule(triage, "orders-1", "uid-1", rule_name="restart_count_high", rule_metric="pod.restart_count", metrics_json=snapshot(2))
    _run_pending()
    assert len(triage.hub.calls) == 1


def test_workload_merge_forwards_stable_rule_id(triage):
    _schedule(triage, "orders-1", "uid-1", rule_name="cpu_high", metrics_json=_snapshot("orders-1", "uid-1"))
    _run_pending()
    assert triage.hub.calls[0]["rule_id"] == "rule-7"


def test_batch_retains_every_warning_event_uid_and_independent_statuses(triage):
    triage.detector._metadata_reader = _owner_reader()[0]
    first = {
        **_snapshot("orders-1", "uid-1"),
        "pod_json": _resource("Pod", "orders-1", [{
            "kind": "ReplicaSet", "name": "orders-rs", "controller": True,
        }]),
        "events": [
            {"type": "Warning", "reason": "BackOff", "uid": "event-1", "message": "OOMKilled"},
            {"type": "Warning", "reason": "Unhealthy", "event_uid": "event-2"},
            {"type": "Normal", "reason": "BackOff", "uid": "normal-1"},
            {"type": "Warning", "reason": "BackOff", "message": "no identity"},
        ],
    }
    second = {
        **_snapshot("orders-2", "uid-2"),
        "pod_json": _resource("Pod", "orders-2", [{
            "kind": "ReplicaSet", "name": "orders-rs", "controller": True,
        }]),
        "events": [{"type": "Warning", "reason": "FailedScheduling", "uid": "event-3"}],
    }
    _schedule(triage, "orders-1", "uid-1", metrics_json=first)
    _schedule(triage, "orders-2", "uid-2", metrics_json=second)
    _run_pending()

    facts = triage.hub.calls[0]["signal_facts"]
    assert [fact["source_uid"] for fact in facts] == [
        "event-1", "event-2", "event-3", "uid-1", "uid-2",
    ]
    assert [fact["signal_type"] for fact in facts] == ["event", "event", "event", "status", "status"]
    assert "OOMKilled" not in triage.hub.calls[0]["message"]


def test_cooldown_supplements_all_new_events_and_status_without_new_session(triage):
    triage.detector._metadata_reader = _owner_reader()[0]

    def deployment_snapshot(number):
        return {
            **_snapshot(f"orders-{number}", f"uid-{number}"),
            "pod_json": _resource(f"Pod", f"orders-{number}", [{
                "kind": "ReplicaSet", "name": "orders-rs", "controller": True,
            }]),
        }

    _schedule(triage, "orders-1", "uid-1", metrics_json=deployment_snapshot(1))
    _run_pending()
    triage.now[0] += 60
    snapshot = {
        **deployment_snapshot(2),
        "events": [
            {"type": "Warning", "reason": "BackOff", "uid": "event-a"},
            {"type": "Warning", "reason": "Unhealthy", "uid": "event-b"},
        ],
    }
    _schedule(triage, "orders-2", "uid-2", metrics_json=snapshot)
    _run_pending()

    assert len(triage.hub.calls) == 2
    supplement = triage.hub.calls[1]
    assert supplement["session_id"] == "session-1"
    assert [fact["source_uid"] for fact in supplement["signal_facts"]] == [
        "event-a", "event-b", "uid-2",
    ]


def test_restart_growth_is_not_masked_by_warning_events(triage):
    baseline = _snapshot("orders-1", "uid-1", restart=1)
    _schedule(triage, "orders-1", "uid-1", rule_name="custom-restart-policy",
              rule_metric="containers.restartCount", metrics_json=baseline)
    _run_pending()
    assert triage.hub.calls == []

    grown = {
        **_snapshot("orders-1", "uid-1", restart=2),
        "events": [{"type": "Warning", "reason": "BackOff", "uid": "event-restart"}],
    }
    _schedule(triage, "orders-1", "uid-1", rule_name="custom-restart-policy",
              rule_metric="containers.restartCount", metrics_json=grown)
    _run_pending()

    call = triage.hub.calls[0]
    assert call["signal_type"] == "status"
    assert call["signal_id"] == "uid-1"
    status_fact = next(fact for fact in call["signal_facts"] if fact["signal_type"] == "status")
    assert status_fact["facts"]["restart_growth"] == {
        "app": {"previous": 1, "current": 2},
    }
    assert call["signal_facts"][0]["source_uid"] == "event-restart"


def test_restart_intent_comes_from_metric_not_rule_name(triage):
    _schedule(triage, "orders-1", "uid-1", rule_name="restart_count_high",
              rule_metric="cpu.usagePercent", metrics_json=_snapshot("orders-1", "uid-1", restart=4))
    _run_pending()
    assert triage.hub.calls[0]["signal_type"] == "status"
    assert "restart_growth" not in triage.hub.calls[0]["signal_facts"][0]["facts"]


def test_failed_triage_does_not_commit_cooldown_and_next_signal_retries(triage):
    triage.detector._metadata_reader = _owner_reader()[0]
    triage.hub.fail_next_trigger = True

    def deployment_snapshot(pod, uid):
        return {
            **_snapshot(pod, uid),
            "pod_json": _resource("Pod", pod, [{
                "kind": "ReplicaSet", "name": "orders-rs", "controller": True,
            }]),
        }

    _schedule(triage, "orders-1", "uid-1", metrics_json=deployment_snapshot("orders-1", "uid-1"))
    _run_pending()

    assert triage.detector._auto_triage_history == {}
    assert triage.detector._auto_triage_sessions == {}
    assert triage.detector._auto_triage_pending

    _schedule(triage, "orders-2", "uid-2", metrics_json=deployment_snapshot("orders-2", "uid-2"))
    _run_pending()

    triggers = [call for call in triage.hub.calls if "session_id" not in call]
    assert len(triggers) == 2
    assert [pod["pod_name"] for pod in triggers[-1]["workload"]["pods"]] == [
        "orders-1", "orders-2",
    ]
    assert list(triage.detector._auto_triage_history) == [
        "prod/orders/Deployment/orders/rule-7",
    ]
    assert triage.detector._auto_triage_pending == {}


def test_signal_arriving_during_triage_is_supplemented_after_session_commit(triage):
    triage.detector._metadata_reader = _owner_reader()[0]

    def deployment_snapshot(number):
        return {
            **_snapshot(f"orders-{number}", f"uid-{number}"),
            "pod_json": _resource(f"Pod", f"orders-{number}", [{
                "kind": "ReplicaSet", "name": "orders-rs", "controller": True,
            }]),
        }

    triage.hub.on_trigger = lambda: _schedule(
        triage, "orders-2", "uid-2", metrics_json=deployment_snapshot(2),
    )
    _schedule(triage, "orders-1", "uid-1", metrics_json=deployment_snapshot(1))
    _run_pending()

    assert len(triage.hub.calls) == 2
    supplement = triage.hub.calls[1]
    assert supplement["session_id"] == "session-1"
    assert supplement["signal_facts"] == [{
        "signal_type": "status", "source_uid": "uid-2", "evidence_type": "pod_snapshot",
        "facts": AnomalyDetector._status_snapshot(deployment_snapshot(2), "uid-2"),
    }]
    assert triage.detector._auto_triage_pending == {}
    assert triage.detector._auto_triage_sessions == {
        "prod/orders/Deployment/orders/rule-7": "session-1",
    }


def test_record_event_forwards_rule_metric_to_triage(triage):
    triage.detector._create_notification = lambda **kwargs: None
    triage.detector._push_ws_alert = lambda **kwargs: None
    triage.database.insert = lambda *args, **kwargs: 17
    scheduled = {}
    triage.detector._schedule_proactive_triage = lambda **kwargs: scheduled.update(kwargs)

    triage.detector._record_event(
        cluster="prod", namespace="orders", pod="orders-1",
        rule_name="custom", severity="warning", message="restart growth",
        metrics_json=_snapshot("orders-1", "uid-1"), rule_id=9, rule_metric="pod.restart_count",
    )
    assert scheduled["rule_metric"] == "pod.restart_count"


def test_restart_rule_without_growth_still_preserves_warning_event(triage):
    signal = triage.detector._proactive_signal(
        {
            "events": [{"event_uid": "event-backoff", "type": "Warning", "reason": "BackOff"}],
            "pod_status": {"phase": "Running", "containers": [
                {"name": "app", "restart_count": 2},
            ]},
        },
        "uid-1", cluster="prod", namespace="orders", rule_metric="pod.restart_count",
    )

    assert signal["signal_type"] == "event"
    assert signal["signal_id"] == "event-backoff"
    assert signal["event_facts"][0]["event"]["event_uid"] == "event-backoff"


def test_production_owner_reader_uses_cluster_connection_and_allowlisted_kinds(monkeypatch):
    from backend import app_context
    from services.agent_harness import proactive_signal_service

    calls = []

    class FakeRunner:
        def _run(self, args, timeout):
            calls.append((args, timeout))
            kind, name = args[3], args[4]
            return 0, json.dumps(_resource(kind, name)), ""

    monkeypatch.setattr(app_context, "make_runner", lambda cluster: (FakeRunner(), None))
    monkeypatch.setattr(detector_module, "_detector_instance", None)
    detector = detector_module.get_anomaly_detector(db=FakeDatabase())
    reader = detector._metadata_reader

    assert reader("prod", "ReplicaSet", "orders", "orders-rs")["kind"] == "ReplicaSet"
    assert calls[0][0] == ["-n", "orders", "get", "ReplicaSet", "orders-rs", "-o", "json"]
    assert reader("prod", "Secret", "orders", "credentials") == {}
    assert reader("prod", "Deployment", "orders", "--all-namespaces") == {}
    assert len(calls) == 1


def test_production_owner_reader_merges_same_deployment_pods(monkeypatch, triage):
    import json
    from backend import app_context
    from services.agent_harness import proactive_signal_service

    objects = {
        ("ReplicaSet", "orders-rs"): _resource("ReplicaSet", "orders-rs", [{
            "kind": "Deployment", "name": "orders", "controller": True,
        }]),
        ("Deployment", "orders"): _resource("Deployment", "orders"),
    }

    class FakeRunner:
        def _run(self, args, timeout):
            return 0, json.dumps(objects[(args[3], args[4])]), ""

    monkeypatch.setattr(app_context, "make_runner", lambda cluster: (FakeRunner(), None))
    triage.detector._metadata_reader = proactive_signal_service.make_metadata_reader()
    for index in (1, 2):
        _schedule(
            triage, f"orders-{index}", f"uid-{index}", metrics_json={
                **_snapshot(f"orders-{index}", f"uid-{index}"),
                "pod_json": _resource(f"Pod", f"orders-{index}", [{
                    "kind": "ReplicaSet", "name": "orders-rs", "controller": True,
                }]),
            },
        )
    _run_pending()

    triggers = [call for call in triage.hub.calls if "workload" in call]
    assert len(triggers) == 1
    assert triggers[0]["workload"]["workload_kind"] == "Deployment"
    assert triggers[0]["workload"]["workload_name"] == "orders"
    assert {pod["pod_name"] for pod in triggers[0]["workload"]["pods"]} == {
        "orders-1", "orders-2",
    }


def test_pod_snapshot_preserves_owner_metadata():
    from backend import pod_monitor

    pod_json = _resource("Pod", "orders-1", [{
        "kind": "ReplicaSet", "name": "orders-rs", "controller": True,
    }])
    pod_json["status"] = {"phase": "Pending"}

    class FakeRunner:
        def get_pod_json(self, namespace, pod):
            return pod_json

        def get_pod_metrics(self, namespace, pod):
            return None

        def get_pod_events(self, namespace, pod):
            return []

    snapshot = pod_monitor.collect_pod_snapshot(FakeRunner(), "orders", "orders-1")

    assert snapshot["pod_json"] == pod_json
