"""Resume service observation from applied feedback in the existing event journal."""
import hashlib
import json
import logging
import sqlite3
import threading
import time

from models.user import User
from services import incident_review as review, service_review
from services.agent_harness.contracts import AgentEvent, DiagnosisScope
from services.agent_harness.evidence_hub import EvidenceHub
from services.agent_harness.proactive_access import can_view_proactive_session, is_proactive_system_user
from services.agent_harness.session_store import AgentSessionStore

log = logging.getLogger(__name__)


def start_watch(database):
    if not service_review.enabled() or database is None:
        return None
    stop = threading.Event()

    def work():
        while not stop.is_set():
            try:
                tick(database, int(time.time()), stop)
            except Exception:
                log.exception("Service verification scan failed")
            stop.wait(60)

    threading.Thread(target=work, name="service-verification", daemon=True).start()
    return stop


def tick(database, now, stop=None):
    if not service_review.enabled():
        return
    rows = database.fetch_all(
        """SELECT e.id, e.session_id, e.payload_json, s.user_id FROM agent_events e
           JOIN agent_sessions s ON s.id=e.session_id
           WHERE e.event_type='incident_feedback' AND s.status='active'
             AND json_extract(e.payload_json,'$.decision')='applied'
             AND json_extract(e.payload_json,'$.service_watch.first') <= ?
             AND json_extract(e.payload_json,'$.service_watch.until') + 300 > ?
             AND NOT EXISTS (SELECT 1 FROM agent_events newer WHERE newer.session_id=e.session_id
                AND newer.sequence_no>e.sequence_no AND newer.event_type='incident_feedback'
                AND json_extract(newer.payload_json,'$.decision')='applied')
           ORDER BY e.created_at""", (now, now))
    store = AgentSessionStore(database=database)
    for row in rows:
        if stop and stop.is_set():
            break
        try:
            _observe(database, store, row, now, stop)
        except Exception:
            log.exception("Service verification failed for feedback %s", row["id"])


def _authorized(db, store, sid, owner, feedback):
    session = store.get_session(sid, user_id=owner)
    if not session or session.get("scope_corrupt") or session["status"] != "active":
        return False
    scope = DiagnosisScope.from_dict(session["scope"])
    source_id = scope.metadata.get("source_session_id")
    if not source_id or review.takeover_id(owner, source_id, scope.pod_uid) != sid:
        return False
    source = store.get_session(source_id)
    user = User.get_by_id(owner)
    if (not user or not user.is_active or source.get("scene") != "anomaly_auto" or source.get("scope_corrupt")
            or not is_proactive_system_user(User.get_by_id(source["user_id"]))
            or not can_view_proactive_session(user, source, db)):
        return False
    alert = review.alert_for_session(db, source_id, scope)
    return bool(alert and alert["event_id"] == feedback["alert_event_id"])


def _observe(db, store, row, now, stop):
    sid, owner, fid = row["session_id"], row["user_id"], row["id"]
    feedback = json.loads(row["payload_json"])
    first = feedback["service_watch"]["first"]
    slot = first + ((now - first) // 300) * 300
    key = hashlib.sha256(f"service:{sid}:{fid}:{slot}".encode()).hexdigest()[:32]
    if db.fetch_one("SELECT id FROM agent_events WHERE id=?", (key,)) or not _authorized(db, store, sid, owner, feedback):
        return
    comparison = review._previous(db, sid, owner, "incident_comparison", feedback["comparison_id"])
    if not comparison or comparison["alert_event_id"] != feedback["alert_event_id"]:
        return
    service = comparison["service"]
    identity = service["identity"]
    if any(identity[k] != feedback["target"][k] for k in ("cluster", "namespace")):
        return
    result = service_review.verification(service, slot - 60)
    if (stop and stop.is_set()) or not _authorized(db, store, sid, owner, feedback):
        return
    prior = db.fetch_one(
        """SELECT id, json_extract(payload_json,'$.outcome') AS outcome FROM agent_events
           WHERE session_id=? AND event_type='service_verification'
             AND json_extract(payload_json,'$.feedback_id')=?
             AND json_extract(payload_json,'$.slot') BETWEEN ? AND ?
             AND json_extract(payload_json,'$.outcome')!='unknown'
           ORDER BY sequence_no DESC LIMIT 1""", (sid, fid, slot - 1800, slot - 1))
    if prior and prior["outcome"] == "recovered" and result["outcome"] == "not_recovered":
        result.update(outcome="relapsed", prior_recovery_id=prior["id"])
        result["assessment"]["outcome"] = "relapsed"
    result.update(comparison_id=feedback["comparison_id"], change_ref=feedback["change_ref"])
    result.update(observed_at=now, slot=slot, feedback_id=fid, alert_event_id=feedback["alert_event_id"])
    try:
        store.append_event(sid, AgentEvent("service_verification", result, status="completed"),
                           user_id=owner, event_id=key,
                           before_insert=lambda conn: review.guard_review(conn, sid, "service_verification", result))
    except review.ReviewConflict:
        return
    except sqlite3.IntegrityError:
        if db.fetch_one("SELECT id FROM agent_events WHERE id=?", (key,)):
            return
        raise
    if result["outcome"] == "relapsed":
        EvidenceHub.notify_external_webhooks("service_relapsed", {
            "event_id": key, "cluster": identity["cluster"], "namespace": identity["namespace"],
            "service": identity["service"], "observed_at": now,
        })
