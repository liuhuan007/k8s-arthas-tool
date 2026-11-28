from copy import deepcopy

import pytest

from services.agent_harness.proactive_signal_service import (
    EVENT_REASONS,
    STATUS_REASONS,
    build_merge_key,
    classify_signal,
    merge_target,
    resolve_workload,
)


def _event(reason, message="", event_type="Warning"):
    return {
        "type": event_type,
        "reason": reason,
        "message": message,
        "involvedObject": {"kind": "Pod", "name": "orders-1", "namespace": "orders"},
        "uid": "event-1",
    }


def _pod_status(**status):
    return {
        "metadata": {"name": "orders-1", "namespace": "orders", "uid": "pod-uid-1"},
        "status": {"phase": "Running", **status},
    }


def _resource(kind, name, namespace="orders", owners=None):
    return {
        "kind": kind,
        "metadata": {
            "name": name,
            "namespace": namespace,
            "ownerReferences": owners or [],
        },
    }


def test_public_reason_sets_are_exact():
    assert EVENT_REASONS == {"BackOff", "Unhealthy", "FailedScheduling"}
    assert STATUS_REASONS == {"OOMKilled", "CrashLoopBackOff", "Evicted"}


@pytest.mark.parametrize("reason", sorted(EVENT_REASONS))
def test_warning_event_reasons_classify_as_event(reason):
    result = classify_signal(_event(reason))
    assert result["source"] == "kubernetes_event"
    assert result["evidence_type"] == "kubernetes_event"
    assert result["signals"] == [reason]


@pytest.mark.parametrize("reason", ["OOMKilled", "CrashLoopBackOff", "Evicted", "Scheduled"])
def test_event_reason_does_not_cross_classify_status(reason):
    assert classify_signal(_event(reason))["signals"] == []
    assert classify_signal(_event("BackOff"))["signals"] == ["BackOff"]


def test_non_warning_event_does_not_trigger():
    assert classify_signal(_event("BackOff", event_type="Normal"))["signals"] == []


def test_oom_is_not_inferred_from_event_text():
    event = _event("BackOff", "Back-off restarting failed container: OOMKilled CrashLoopBackOff")
    result = classify_signal(event)
    assert result["evidence_type"] == "kubernetes_event"
    assert result["signals"] == ["BackOff"]


@pytest.mark.parametrize("field", ["state", "lastState", "last_state"])
@pytest.mark.parametrize(
    "phase,reason",
    [("terminated", "OOMKilled"), ("waiting", "CrashLoopBackOff"), ("terminated", "Evicted")],
)
def test_container_state_reasons_are_status_signals(field, phase, reason):
    payload = _pod_status(container_statuses=[{
        "name": "app", "restartCount": 3, field: {phase: {"reason": reason}},
    }])
    result = classify_signal(payload)
    assert result["source"] == "pod_status"
    assert result["evidence_type"] == "pod_snapshot"
    assert result["signals"] == [reason]


def test_init_container_status_uses_camel_case_kubernetes_shape():
    payload = _pod_status(initContainerStatuses=[{
        "name": "migrate", "lastState": {"terminated": {"reason": "OOMKilled"}},
    }])
    assert classify_signal(payload)["signals"] == ["OOMKilled"]


def test_pod_status_reason_is_supported():
    payload = _pod_status(phase="Failed", reason="Evicted")
    assert classify_signal(payload)["signals"] == ["Evicted"]


def test_unknown_status_and_empty_payload_are_ignored_deterministically():
    assert classify_signal(_pod_status(phase="Running"))["signals"] == []
    assert classify_signal({}) == {
        "source": "pod_status", "evidence_type": "pod_snapshot", "signals": [],
    }
    assert classify_signal(_pod_status(container_statuses="bad"))["signals"] == []


def test_deployment_via_replicaset_owner_reference():
    objects = {
        ("ReplicaSet", "orders-rs"): _resource("ReplicaSet", "orders-rs", owners=[{
            "apiVersion": "apps/v1", "kind": "Deployment", "name": "orders",
            "uid": "deployment-uid", "controller": True,
        }]),
        ("Deployment", "orders"): _resource("Deployment", "orders"),
    }
    calls = []

    def reader(kind, namespace, name):
        calls.append((kind, namespace, name))
        return deepcopy(objects.get((kind, name), {}))

    pod = _resource("Pod", "orders-1", owners=[{
        "kind": "ReplicaSet", "name": "orders-rs", "controller": True,
    }])
    workload = resolve_workload("prod", "orders", pod, reader)
    assert workload == {
        "cluster": "prod", "namespace": "orders", "workload_kind": "Deployment",
        "workload_name": "orders", "workload_unresolved": False,
    }
    assert calls == [("ReplicaSet", "orders", "orders-rs"), ("Deployment", "orders", "orders")]


@pytest.mark.parametrize("kind", ["Deployment", "StatefulSet", "DaemonSet", "Job", "CronJob"])
def test_direct_canonical_owner_reference_is_supported(kind):
    objects = {(kind, "orders"): _resource(kind, "orders")}
    pod = _resource("Pod", "orders-1", owners=[{
        "kind": kind, "name": "orders", "controller": True,
    }])
    workload = resolve_workload("prod", "orders", pod, lambda kind, ns, name: objects.get((kind, name), {}))
    assert workload == {
        "cluster": "prod", "namespace": "orders", "workload_kind": kind,
        "workload_name": "orders", "workload_unresolved": False,
    }


def test_pod_string_metadata_can_resolve_replicaset_to_deployment():
    objects = {
        ("Pod", "orders-1"): _resource("Pod", "orders-1", owners=[{
            "kind": "ReplicaSet", "name": "orders-rs", "controller": True,
        }]),
        ("ReplicaSet", "orders-rs"): _resource("ReplicaSet", "orders-rs", owners=[{
            "kind": "Deployment", "name": "orders", "controller": True,
        }]),
        ("Deployment", "orders"): _resource("Deployment", "orders"),
    }
    workload = resolve_workload(
        "prod", "orders", "orders-1", lambda cluster, kind, ns, name: objects.get((kind, name), {}),
    )
    assert workload["workload_kind"] == "Deployment"
    assert workload["workload_name"] == "orders"


@pytest.mark.parametrize(
    "scenario,reason",
    [
        ("owner_unavailable", "owner_unavailable"),
        ("owner_identity_mismatch", "owner_identity_mismatch"),
        ("owner_cycle", "owner_cycle"),
    ],
)
def test_unresolvable_workload_falls_back_to_pod(scenario, reason):
    owner = {"kind": "ReplicaSet", "name": "orders-rs", "controller": True}
    pod = _resource("Pod", "orders-1", owners=[owner])
    objects = {}
    if scenario == "owner_identity_mismatch":
        objects[("ReplicaSet", "orders-rs")] = _resource("ReplicaSet", "orders-rs", namespace="other")
    elif scenario == "owner_cycle":
        objects[("ReplicaSet", "orders-rs")] = _resource("ReplicaSet", "orders-rs", owners=[owner])
    workload = resolve_workload("prod", "orders", pod, lambda kind, ns, name: objects.get((kind, name), {}))
    assert workload == {
        "cluster": "prod", "namespace": "orders", "workload_kind": "Pod",
        "workload_name": "orders-1", "workload_unresolved": True,
        "unresolved_reason": reason,
    }


def test_pod_without_owner_is_unresolved():
    pod = _resource("Pod", "orders-1")
    workload = resolve_workload(
        "prod", "orders", pod, lambda *args: pytest.fail("owner must not be read"),
    )
    assert workload == {
        "cluster": "prod", "namespace": "orders", "workload_kind": "Pod",
        "workload_name": "orders-1", "workload_unresolved": True,
        "unresolved_reason": "owner_missing",
    }


def test_replicaset_without_deployment_owner_falls_back_to_pod():
    objects = {("ReplicaSet", "orders-rs"): _resource("ReplicaSet", "orders-rs")}
    pod = _resource("Pod", "orders-1", owners=[{
        "kind": "ReplicaSet", "name": "orders-rs", "controller": True,
    }])
    workload = resolve_workload("prod", "orders", pod, lambda kind, ns, name: objects.get((kind, name), {}))
    assert workload == {
        "cluster": "prod", "namespace": "orders", "workload_kind": "Pod",
        "workload_name": "orders-1", "workload_unresolved": True,
        "unresolved_reason": "replicaset_owner_unresolved",
    }


def test_replicaset_with_non_deployment_owner_falls_back_to_pod():
    objects = {
        ("ReplicaSet", "orders-rs"): _resource("ReplicaSet", "orders-rs", owners=[{
            "kind": "StatefulSet", "name": "orders", "controller": True,
        }]),
        ("StatefulSet", "orders"): _resource("StatefulSet", "orders"),
    }
    pod = _resource("Pod", "orders-1", owners=[{
        "kind": "ReplicaSet", "name": "orders-rs", "controller": True,
    }])
    workload = resolve_workload("prod", "orders", pod, lambda kind, ns, name: objects.get((kind, name), {}))
    assert workload == {
        "cluster": "prod", "namespace": "orders", "workload_kind": "Pod",
        "workload_name": "orders-1", "workload_unresolved": True,
        "unresolved_reason": "replicaset_owner_unresolved",
    }


def test_unsupported_controller_kind_falls_back_to_pod():
    objects = {("CustomWorkload", "orders"): _resource("CustomWorkload", "orders")}
    pod = _resource("Pod", "orders-1", owners=[{
        "kind": "CustomWorkload", "name": "orders", "controller": True,
    }])
    workload = resolve_workload("prod", "orders", pod, lambda kind, ns, name: objects.get((kind, name), {}))
    assert workload == {
        "cluster": "prod", "namespace": "orders", "workload_kind": "Pod",
        "workload_name": "orders-1", "workload_unresolved": True,
        "unresolved_reason": "unsupported_workload_kind",
    }


def test_pod_json_from_another_namespace_is_not_used():
    pod = _resource("Pod", "orders-1", namespace="other")
    reader = lambda *args: pytest.fail("cross-namespace metadata must not be read")
    workload = resolve_workload("prod", "orders", pod, reader)
    assert workload["workload_name"] == "orders-1"
    assert workload["workload_unresolved"] is True
    assert workload["unresolved_reason"] == "namespace_mismatch"


def test_non_controller_owner_is_not_followed():
    pod = _resource("Pod", "orders-1", owners=[{
        "kind": "Deployment", "name": "unrelated", "controller": False,
    }])
    workload = resolve_workload("prod", "orders", pod, lambda *args: pytest.fail("owner must not be read"))
    assert workload == {
        "cluster": "prod", "namespace": "orders", "workload_kind": "Pod",
        "workload_name": "orders-1", "workload_unresolved": True,
        "unresolved_reason": "owner_missing",
    }


def test_merge_key_is_workload_scoped_not_pod_scoped():
    workload = {"workload_kind": "Deployment", "workload_name": "orders"}
    assert build_merge_key("prod", "orders", workload, "OOMKilled") == "prod/orders/Deployment/orders/OOMKilled"
    assert build_merge_key("prod", "orders", workload, "OOMKilled") != build_merge_key("other", "orders", workload, "OOMKilled")
    assert build_merge_key("prod", "orders", workload, "OOMKilled") != build_merge_key("prod", "orders", workload, "Evicted")


@pytest.mark.parametrize("parts", [
    ("", "orders", "Deployment", "orders", "rule"),
    ("prod", "orders", "Deployment", "bad/name", "rule"),
])
def test_merge_key_rejects_ambiguous_components(parts):
    cluster, namespace, kind, name, rule = parts
    with pytest.raises(ValueError):
        build_merge_key(cluster, namespace, {"workload_kind": kind, "workload_name": name}, rule)


def test_same_workload_and_rule_merge_across_pods():
    workload = {"workload_kind": "Deployment", "workload_name": "orders", "workload_unresolved": False}
    merged = merge_target(workload, "orders-1", "app")
    merged = merge_target(workload, "orders-2", "app", previous=merged)
    assert [item["pod_name"] for item in merged["pods"]] == ["orders-1", "orders-2"]
    assert merged["workload_unresolved"] is False


def test_merge_deduplicates_pods_and_containers_and_preserves_pod_uid():
    workload = {"workload_kind": "Deployment", "workload_name": "orders", "workload_unresolved": True}
    pod = {"name": "orders-1", "uid": "uid-1"}
    merged = merge_target(workload, pod, "app")
    original = deepcopy(merged)
    merged = merge_target(workload, pod, "app", previous=merged)
    merged = merge_target(workload, pod, "sidecar", previous=merged)
    merged = merge_target(workload, {"name": "orders-2", "uid": "uid-2"}, "app", previous=merged)
    assert [item["pod_name"] for item in merged["pods"]] == ["orders-1", "orders-2"]
    assert merged["pods"][0]["pod_uid"] == "uid-1"
    assert merged["pods"][0]["containers"] == [{"name": "app"}, {"name": "sidecar"}]
    assert merged["pods"][1]["pod_uid"] == "uid-2"
    assert merged["workload_unresolved"] is True
    assert original["pods"] == [{"pod_name": "orders-1", "pod_uid": "uid-1", "containers": [{"name": "app"}]}]


def test_merge_supports_kubernetes_pod_metadata_shape():
    merged = merge_target(
        {"workload_kind": "Pod", "workload_name": "orders-1", "workload_unresolved": True},
        {"kind": "Pod", "metadata": {"name": "orders-1", "uid": "uid-1"}},
        "app",
    )
    assert merged["pods"] == [{
        "pod_name": "orders-1", "pod_uid": "uid-1", "containers": [{"name": "app"}],
    }]


def test_merge_keeps_recreated_pod_uid_as_separate_target():
    workload = {"workload_kind": "Deployment", "workload_name": "orders", "workload_unresolved": False}
    merged = merge_target(workload, {"name": "orders-1", "uid": "uid-old"}, "app")
    merged = merge_target(workload, {"name": "orders-1", "uid": "uid-new"}, "sidecar", previous=merged)
    merged = merge_target(workload, {"name": "orders-1", "uid": "uid-old"}, "app", previous=merged)

    assert merged["pods"] == [
        {"pod_name": "orders-1", "pod_uid": "uid-old", "containers": [{"name": "app"}]},
        {"pod_name": "orders-1", "pod_uid": "uid-new", "containers": [{"name": "sidecar"}]},
    ]


def test_merge_uidless_pod_can_be_bound_to_later_uid_without_duplicate():
    workload = {"workload_kind": "Deployment", "workload_name": "orders", "workload_unresolved": False}
    merged = merge_target(workload, "orders-1", "app")
    merged = merge_target(workload, {"name": "orders-1", "uid": "uid-1"}, "app", previous=merged)
    assert merged["pods"] == [
        {"pod_name": "orders-1", "pod_uid": "uid-1", "containers": [{"name": "app"}]},
    ]
