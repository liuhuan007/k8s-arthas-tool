"""Opt-in, Pod-scoped Alertmanager receiver for the single control process."""
import hashlib
import json
import re
import threading
from datetime import datetime, timedelta, timezone

from services.agent_harness.evidence_hub import get_evidence_hub
from services.agent_harness.proactive_signal_service import make_metadata_reader, merge_target
from services.agent_harness.runtime_config import evidence_automation_enabled

# Keep retries serialized per episode without holding a SQLite lock during triage.
_locks = tuple(threading.Lock() for _ in range(16))


class InvalidNotification(ValueError):
    pass


def _timestamp(value):
    if not isinstance(value, str):
        raise InvalidNotification()
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            raise InvalidNotification()
        return parsed.astimezone(timezone.utc)
    except (ValueError, OverflowError):
        raise InvalidNotification() from None


def parse_notification(body, cluster, namespace, rules):
    if not isinstance(body, dict) or body.get("version") != "4":
        raise InvalidNotification()
    alerts = body.get("alerts")
    if not isinstance(alerts, list) or not 1 <= len(alerts) <= 10 or body.get("truncatedAlerts", 0) != 0:
        raise InvalidNotification()
    now = datetime.now(timezone.utc)
    items = []
    for alert in alerts:
        if not isinstance(alert, dict) or not isinstance(alert.get("labels"), dict):
            raise InvalidNotification()
        labels = alert["labels"]
        if labels.get("cluster") != cluster or labels.get("namespace") != namespace:
            raise InvalidNotification()
        rule = labels.get("alertname")
        pod = labels.get("pod")
        uid = labels.get("pod_uid")
        fingerprint = alert.get("fingerprint")
        status = alert.get("status")
        severity = labels.get("severity", "warning")
        if (not isinstance(rule, str) or rule not in rules
                or not re.fullmatch(r"[A-Za-z_][A-Za-z_0-9]{0,99}", rule)
                or not isinstance(pod, str) or len(pod) > 253
                or not re.fullmatch(r"[a-z0-9][a-z0-9.-]*", pod)
                or not isinstance(uid, str) or not re.fullmatch(r"[A-Za-z0-9-]{1,64}", uid)
                or not isinstance(fingerprint, str) or not re.fullmatch(r"[0-9a-f]{16}", fingerprint)
                or status not in ("firing", "resolved")
                or severity not in ("warning", "critical", "emergency")):
            raise InvalidNotification()
        start = _timestamp(alert.get("startsAt"))
        end = _timestamp(alert.get("endsAt")) if status == "resolved" else None
        observed = end or start
        if observed < start or not -timedelta(minutes=2) <= now - observed <= timedelta(hours=24):
            raise InvalidNotification()
        identity = [cluster, namespace, pod, uid, rule, fingerprint, start.isoformat()]
        episode = hashlib.sha256(json.dumps(identity).encode()).hexdigest()
        items.append(dict(cluster=cluster, namespace=namespace, pod=pod, uid=uid, rule=rule,
                          severity=severity, status=status, episode=episode, fingerprint=fingerprint,
                          starts_at=start.isoformat(), ends_at=end.isoformat() if end else None))
    return items


def receive(item, database):
    episode = item["episode"]
    lock = _locks[int(episode[0], 16)]
    if not lock.acquire(blocking=False):
        return "retry"
    try:
        return _receive(item, database)
    finally:
        lock.release()


def _receive(item, database):
    cluster, namespace, pod = item["cluster"], item["namespace"], item["pod"]
    episode, rule = item["episode"], item["rule"]
    resolved = item["status"] == "resolved"
    marker = f"Alertmanager {episode}"
    rows = database.fetch_all(
        "SELECT id, message, metrics_json FROM anomaly_events WHERE cluster=? AND namespace=? "
        "AND pod=? AND rule_name=? AND message IN (?, ?)",
        (cluster, namespace, pod, rule, marker + " firing", marker + " resolved"),
    )
    if any(row["message"] == marker + " resolved" for row in rows):
        return "duplicate"
    previous = rows[0] if rows and not resolved else None
    if previous and json.loads(previous["metrics_json"]).get("delivery") != "pending":
        return "duplicate"
    payload = {"source": "alertmanager", **item, "delivery": "resolved" if resolved else "pending"}
    if resolved and rows:
        session_id = json.loads(rows[0]["metrics_json"]).get("session_id")
        if session_id:
            payload["session_id"] = session_id
    if previous:
        event_id = previous["id"]
    else:
        event_id = database.insert("anomaly_events", {
            "cluster": cluster, "namespace": namespace, "pod": pod, "rule_name": rule,
            "severity": "info" if resolved else item["severity"],
            "message": marker + " " + item["status"], "metrics_json": json.dumps(payload),
            "created_at": datetime.now().isoformat(),
        })
    if resolved:
        return "resolved"

    def finish(delivery):
        payload["delivery"] = delivery
        database.execute("UPDATE anomaly_events SET metrics_json=? WHERE id=?", (json.dumps(payload), event_id))
        return delivery

    if not evidence_automation_enabled():
        return finish("recorded")
    obj = make_metadata_reader()(cluster, "Pod", namespace, pod)
    if not obj:
        return "retry"
    metadata = obj.get("metadata", {})
    if (obj.get("kind") != "Pod" or metadata.get("name") != pod
            or metadata.get("namespace") != namespace or metadata.get("uid") != item["uid"]
            or metadata.get("deletionTimestamp")):
        return finish("target_changed")
    uid = item["uid"]
    status = obj.get("status", {})
    facts = {"pod_uid": uid, "status": {"phase": status.get("phase", ""), "containers": [
        {k: c[k] for k in ("name", "ready", "restartCount") if k in c}
        for c in status.get("containerStatuses", [])
    ]}}
    # Preserve the verified Pod UID. Never expand a webhook to sibling Pods.
    workload = merge_target(
        {"workload_kind": "Pod", "workload_name": pod, "workload_unresolved": True},
        {"name": pod, "uid": uid}, "",
    )
    # Pin the first observation for retried deliveries of this episode.
    if previous:
        payload = json.loads(previous["metrics_json"])
    if "snapshot" not in payload:
        payload["snapshot"] = facts
        database.execute("UPDATE anomaly_events SET metrics_json=? WHERE id=?", (json.dumps(payload), event_id))
    facts = payload["snapshot"]
    status_hash = hashlib.sha256(json.dumps(facts, sort_keys=True).encode()).hexdigest()
    brief = get_evidence_hub(database=database).trigger_proactive_triage(
        event_id=event_id, cluster=cluster, namespace=namespace, pod=pod,
        rule_name=rule, rule_id="am-" + episode, severity=item["severity"],
        message="Alertmanager firing", signal_type="status", signal_id=uid,
        status_fingerprint=status_hash, workload=workload,
        signal_facts=[{"signal_type": "status", "source_uid": uid,
                       "evidence_type": "pod_snapshot", "facts": facts}],
    )
    payload["session_id"] = brief["session_id"]
    return finish("submitted")
