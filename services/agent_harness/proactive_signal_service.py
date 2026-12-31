"""Deterministic proactive signal classification, workload identity, and target merging."""

import json
import re
from copy import deepcopy
from inspect import Parameter, signature
from typing import Any, Callable, Mapping


EVENT_REASONS = {"BackOff", "Unhealthy", "FailedScheduling"}
STATUS_REASONS = {"OOMKilled", "CrashLoopBackOff", "Evicted"}
_EVENT_REASON_ORDER = ("BackOff", "Unhealthy", "FailedScheduling")
_STATUS_REASON_ORDER = ("OOMKilled", "CrashLoopBackOff", "Evicted")
_MAX_OWNER_DEPTH = 8
_WORKLOAD_KINDS = {"Deployment", "StatefulSet", "DaemonSet", "Job", "CronJob"}
_METADATA_KINDS = {"Pod", "ReplicaSet", *_WORKLOAD_KINDS}
_RESOURCE_NAME = re.compile(r"^[a-z0-9](?:[-a-z0-9.]*[a-z0-9])?$")


def matches_pod_identity(obj, namespace, name, uid):
    """Match the recorded Pod, including its incarnation, without asserting readiness."""
    metadata = obj.get("metadata") if isinstance(obj, Mapping) else None
    return bool(uid and namespace and name and isinstance(metadata, Mapping)
                and obj.get("kind") == "Pod" and metadata.get("namespace") == namespace
                and metadata.get("name") == name and metadata.get("uid") == uid
                and not metadata.get("deletionTimestamp"))


def make_metadata_reader():
    def read(cluster: str, kind: str, namespace: str, name: str) -> Mapping[str, Any]:
        if kind not in _METADATA_KINDS:
            return {}
        namespace = _text(namespace)
        name = _text(name)
        if not namespace or not _RESOURCE_NAME.fullmatch(namespace):
            return {}
        if not _RESOURCE_NAME.fullmatch(name):
            return {}
        if len(namespace) > 63 or len(name) > 253:
            return {}
        if any(len(label) > 63 for label in name.split(".")):
            return {}
        try:
            from backend.app_context import make_runner

            runner, error = make_runner(_text(cluster))
            if runner is None or error:
                return {}
            code, output, _ = runner._run(
                ["-n", namespace, "get", kind, name, "-o", "json"], timeout=15,
            )
            if code != 0:
                return {}
            value = json.loads(output)
            return _mapping(value)
        except Exception:
            return {}

    return read


def _mapping(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def _list(value: Any) -> list:
    return value if isinstance(value, list) else []


def _text(value: Any) -> str:
    return value.strip() if isinstance(value, str) else ""


def classify_signal(source_payload: dict) -> dict:
    """Classify structured Event or Pod status without interpreting prose text."""
    payload = _mapping(source_payload)
    involved = _mapping(payload.get("involvedObject") or payload.get("involved_object"))
    is_event = bool(involved or _text(payload.get("event_type")))
    is_event = is_event or (
        "type" in payload
        and any(key in payload for key in ("reason", "uid", "event_uid", "message", "count"))
        and "status" not in payload
    )
    if is_event:
        reason = _text(payload.get("reason"))
        matched = _text(payload.get("type")).lower() == "warning"
        return {
            "source": "kubernetes_event",
            "evidence_type": "kubernetes_event",
            "signals": [reason] if matched and reason in EVENT_REASONS else [],
        }

    status = _mapping(payload.get("status") or payload)
    reasons = {_text(status.get("reason"))}
    for field in (
        "container_statuses", "init_container_statuses",
        "containerStatuses", "initContainerStatuses",
    ):
        for container in _list(status.get(field)):
            container_status = _mapping(container)
            for state_field in ("state", "lastState", "last_state"):
                state = _mapping(container_status.get(state_field))
                reasons.add(_text(state.get("reason")))
                for phase in ("waiting", "terminated", "running"):
                    reasons.add(_text(_mapping(state.get(phase)).get("reason")))
    signals = [reason for reason in _STATUS_REASON_ORDER if reason in reasons]
    return {
        "source": "pod_status",
        "evidence_type": "pod_snapshot",
        "signals": signals,
    }


def _unresolved_workload(cluster: str, namespace: str, pod_name: str, reason: str) -> dict:
    return {
        "cluster": cluster,
        "namespace": namespace,
        "workload_kind": "Pod",
        "workload_name": pod_name,
        "workload_unresolved": True,
        "unresolved_reason": reason,
    }


def _object_identity(obj: Mapping[str, Any], fallback_namespace: str) -> tuple[str, str, str]:
    metadata = _mapping(obj.get("metadata"))
    return (
        _text(obj.get("kind")),
        _text(metadata.get("namespace")) or fallback_namespace,
        _text(metadata.get("name")),
    )


def _matches_scope(obj: Mapping[str, Any], kind: str, namespace: str, name: str) -> bool:
    object_kind, object_namespace, object_name = _object_identity(obj, namespace)
    return (
        (not object_kind or object_kind == kind)
        and object_namespace == namespace
        and (not object_name or object_name == name)
    )


def _controller(owner_references: Any) -> Mapping[str, Any]:
    for owner in _list(owner_references):
        candidate = _mapping(owner)
        if candidate.get("controller") is True:
            return candidate
    return {}


def _read_metadata(
    metadata_reader: Callable[..., Mapping[str, Any]],
    cluster: str,
    kind: str,
    namespace: str,
    name: str,
    current_json: Mapping[str, Any],
) -> Mapping[str, Any]:
    """Read metadata using the canonical reader shape or a single-object reader."""
    try:
        reader_signature = signature(metadata_reader)
    except (TypeError, ValueError):
        return _mapping(metadata_reader(cluster, kind, namespace, name))

    positional = [
        item for item in reader_signature.parameters.values()
        if item.kind in (Parameter.POSITIONAL_ONLY, Parameter.POSITIONAL_OR_KEYWORD)
    ]
    has_varargs = any(
        item.kind == Parameter.VAR_POSITIONAL
        for item in reader_signature.parameters.values()
    )
    if has_varargs or len(positional) >= 4:
        args = (cluster, kind, namespace, name)
    elif len(positional) == 3:
        args = (kind, namespace, name)
    elif len(positional) == 2:
        args = (namespace, name)
    elif len(positional) == 1:
        args = (current_json,)
    else:
        return {}
    return _mapping(metadata_reader(*args))


def resolve_workload(
    cluster: str,
    namespace: str,
    pod: str | Mapping[str, Any],
    metadata_reader: Callable[..., Mapping[str, Any]],
) -> dict:
    """Resolve controller owners, including ReplicaSet -> Deployment, in scope."""
    cluster = _text(cluster)
    namespace = _text(namespace)
    pod_json = _mapping(pod)
    metadata = _mapping(pod_json.get("metadata"))
    pod_name = _text(pod) if isinstance(pod, str) else _text(metadata.get("name"))
    if not all((cluster, namespace, pod_name)) or not callable(metadata_reader):
        return _unresolved_workload(cluster, namespace, pod_name, "invalid_target")

    if isinstance(pod, Mapping) and pod:
        if _text(metadata.get("namespace")) not in ("", namespace):
            return _unresolved_workload(cluster, namespace, pod_name, "namespace_mismatch")
        if not _matches_scope(pod_json, "Pod", namespace, pod_name):
            return _unresolved_workload(cluster, namespace, pod_name, "pod_identity_mismatch")
    else:
        pod_json = _read_metadata(
            metadata_reader, cluster, "Pod", namespace, pod_name,
            {"kind": "Pod", "metadata": {"namespace": namespace, "name": pod_name}},
        )
        if not _matches_scope(pod_json, "Pod", namespace, pod_name):
            return _unresolved_workload(cluster, namespace, pod_name, "pod_unavailable")

    kind = "Pod"
    name = pod_name
    current = pod_json
    visited = {(kind, namespace, name)}
    for _ in range(_MAX_OWNER_DEPTH):
        owner = _controller(_mapping(current.get("metadata")).get("ownerReferences"))
        owner_kind = _text(owner.get("kind"))
        owner_name = _text(owner.get("name"))
        if not owner_kind or not owner_name:
            reason = "replicaset_owner_unresolved" if kind == "ReplicaSet" else "owner_missing"
            return _unresolved_workload(cluster, namespace, pod_name, reason)
        if owner_kind not in _WORKLOAD_KINDS and owner_kind != "ReplicaSet":
            return _unresolved_workload(cluster, namespace, pod_name, "unsupported_workload_kind")
        owner_object = _read_metadata(
            metadata_reader, cluster, owner_kind, namespace, owner_name, current,
        )
        if not owner_object:
            return _unresolved_workload(cluster, namespace, pod_name, "owner_unavailable")
        if not _matches_scope(owner_object, owner_kind, namespace, owner_name):
            return _unresolved_workload(cluster, namespace, pod_name, "owner_identity_mismatch")
        identity = (owner_kind, namespace, owner_name)
        if identity in visited:
            return _unresolved_workload(cluster, namespace, pod_name, "owner_cycle")
        if kind == "ReplicaSet" and owner_kind != "Deployment":
            return _unresolved_workload(cluster, namespace, pod_name, "replicaset_owner_unresolved")
        visited.add(identity)
        kind, name, current = owner_kind, owner_name, owner_object
        if owner_kind != "ReplicaSet":
            break
    else:
        return _unresolved_workload(cluster, namespace, pod_name, "owner_depth_exceeded")

    if kind == "ReplicaSet":
        return _unresolved_workload(cluster, namespace, pod_name, "replicaset_owner_unresolved")
    return {
        "cluster": cluster,
        "namespace": namespace,
        "workload_kind": kind,
        "workload_name": name,
        "workload_unresolved": False,
    }


def build_merge_key(cluster, namespace, workload, rule_id) -> str:
    workload = _mapping(workload)
    values = (
        _text(cluster), _text(namespace),
        _text(workload.get("workload_kind")),
        _text(workload.get("workload_name")),
        _text(rule_id),
    )
    if not all(values) or any("/" in value for value in values):
        raise ValueError("merge key components must be non-empty and contain no '/'")
    return "/".join(values)


def merge_target(workload, pod, container, previous=None) -> dict:
    """Accumulate unique pod/container targets without dropping previous UIDs."""
    workload = _mapping(workload)
    merged = deepcopy(dict(previous)) if isinstance(previous, Mapping) else {}
    pods = [deepcopy(dict(item)) for item in _list(merged.get("pods")) if isinstance(item, Mapping)]
    merged.update(deepcopy(dict(workload)))
    merged["workload_unresolved"] = bool(workload.get("workload_unresolved", False))

    if isinstance(pod, Mapping):
        pod_name = _text(pod.get("name") or pod.get("pod_name") or _mapping(pod.get("metadata")).get("name"))
        pod_uid = _text(pod.get("uid") or _mapping(pod.get("metadata")).get("uid"))
    else:
        pod_name = _text(pod)
        pod_uid = ""
    if not pod_name:
        raise ValueError("pod name is required")
    container_name = _text(container)
    target = next(
        (
            item for item in pods
            if _text(item.get("pod_name") or item.get("name")) == pod_name
            and (
                not pod_uid
                or not _text(item.get("pod_uid"))
                or _text(item.get("pod_uid")) == pod_uid
            )
        ),
        None,
    )
    if target is None:
        target = {"pod_name": pod_name}
        if pod_uid:
            target["pod_uid"] = pod_uid
        pods.append(target)
    elif pod_uid and not _text(target.get("pod_uid")):
        target["pod_uid"] = pod_uid
    if container_name:
        containers = [deepcopy(dict(item)) for item in _list(target.get("containers")) if isinstance(item, Mapping)]
        if not any(
            _text(item.get("name") or item.get("container_name")) == container_name
            for item in containers
        ):
            containers.append({"name": container_name})
        target["containers"] = containers
    merged["pods"] = pods
    return merged
