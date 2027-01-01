import json
import os
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from flask import Flask

from api.anomaly import anomaly_bp
from models.db import db
from services.agent_harness.evidence_hub import EvidenceHub
from services.agent_harness.proactive_access import current_proactive_authority
from services.agent_harness.session_store import AgentSessionStore

pytestmark = pytest.mark.usefixtures("conformant_database")
URL = "/api/anomaly/alertmanager"
TOKEN = "a" * 40


@pytest.fixture
def receiver(monkeypatch):
    for key, value in {"WEBHOOK_TOKEN": TOKEN, "CLUSTER": "prod", "NAMESPACE": "orders",
                       "RULES": "PodCpuHigh"}.items():
        monkeypatch.setenv("ALERTMANAGER_" + key, value)
    monkeypatch.setenv("EVIDENCE_AUTOMATION_ENABLED", "1")
    app = Flask(__name__)
    app.register_blueprint(anomaly_bp)
    client = app.test_client()
    read = Mock(return_value={
        "kind": "Pod", "metadata": {"name": "api-1", "namespace": "orders", "uid": "uid-a"},
        "status": {"phase": "Running"},
    })
    monkeypatch.setattr("services.alertmanager.make_metadata_reader", lambda: read)
    monkeypatch.setattr(EvidenceHub, "notify_external_webhooks", lambda *a, **kw: None)
    calls = []

    def advance(self, session_id, user_id, trigger, **kwargs):
        assert current_proactive_authority().session_id == session_id
        calls.append((session_id, user_id))
        return SimpleNamespace(state="need_confirmation", required_action=None, report_id=None)

    monkeypatch.setattr("services.agent_harness.diagnosis_run_orchestrator.DiagnosisRunOrchestrator.advance", advance)
    alert = {
        "labels": {"cluster": "prod", "namespace": "orders", "pod": "api-1",
                   "pod_uid": "uid-a", "alertname": "PodCpuHigh"},
        "fingerprint": "0123456789abcdef", "status": "firing",
        "annotations": {"description": "untrusted message"},
        "startsAt": (datetime.now(timezone.utc) - timedelta(minutes=5)).isoformat(),
    }

    def send(*alerts):
        return client.post(URL, json={"version": "4", "alerts": list(alerts)},
                           headers={"Authorization": "Bearer " + TOKEN})

    return client, send, alert, read, calls


def test_webhook_to_authorized_session_and_replay(receiver):
    from services.anomaly_detector import AnomalyDetector

    client, send, alert, read, calls = receiver
    assert send(alert, alert).json["results"] == ["submitted", "duplicate"]
    assert len(calls) == read.call_count == 1
    sid, owner = calls[0]
    session = AgentSessionStore(database=db).get_session(sid, user_id=owner)
    assert session["scope"]["metadata"]["targets"][0]["pod_uid"] == "uid-a"
    assert "untrusted message" not in str(session)
    event = db.fetch_one("SELECT * FROM anomaly_events")
    detector = AnomalyDetector(db=db)
    assert detector.get_events()["total"] == detector.get_events_stats()["total"] == 0
    assert detector.get_events(include_external=True)["total"] == 1
    assert detector.get_events_stats(include_external=True)["total"] == 1
    assert not detector.delete_event(event["id"])
    assert json.loads(event["metrics_json"])["session_id"] == sid
    assert "untrusted message" not in str(event)
    resolved = dict(alert, status="resolved", endsAt=datetime.now(timezone.utc).isoformat())
    assert send(resolved, alert).json["results"] == ["resolved", "duplicate"]
    assert len(calls) == 1
    assert send(dict(alert, startsAt=datetime.now(timezone.utc).isoformat())).json["results"] == ["submitted"]
    assert calls[1][0] != sid


def test_validate_whole_batch_before_side_effects(receiver, monkeypatch):
    client, send, alert, read, calls = receiver
    assert client.post(URL).status_code == 401
    for field in ("namespace", "cluster", "alertname", "pod_uid"):
        other = dict(alert, labels={**alert["labels"], field: ""})
        assert send(alert, other).status_code == 400
    assert send(dict(alert, startsAt="2000-01-01T00:00:00Z")).status_code == 400
    assert send(*([alert] * 11)).status_code == 400
    monkeypatch.delenv("ALERTMANAGER_WEBHOOK_TOKEN")
    assert send(alert).status_code == 404
    assert not read.called and not calls
    assert not db.fetch_all("SELECT id FROM anomaly_events")


def _operator_client(receiver, monkeypatch, age=15):
    from flask_login import LoginManager
    from api.agent import agent_bp
    from models.user import User

    _, send, alert, read, calls = receiver
    alert["startsAt"] = (datetime.now(timezone.utc) - timedelta(minutes=age)).isoformat()
    assert send(alert).status_code == 200
    sid, system = calls[0]
    monkeypatch.setattr("services.agent_harness.proactive_signal_service.make_metadata_reader", lambda: read)
    app = Flask(__name__)
    app.config.update(TESTING=True, SECRET_KEY="test-only")
    login = LoginManager(app)
    login.user_loader(lambda user_id: User.get_by_id(int(user_id)))
    app.register_blueprint(agent_bp)
    client = app.test_client()
    operator = db.insert("users", {"username": "operator", "role": "admin", "password_hash": "x"})
    with client.session_transaction() as session:
        session["_user_id"] = str(operator)
        session["_fresh"] = True
    url = f"/api/agent/sessions/{sid}/takeover"
    return client, url, operator, sid, system, read


def test_check_incident_identity_is_read_only_and_rejects_replacement(receiver, monkeypatch):
    client, url, operator, _, _, read = _operator_client(receiver, monkeypatch)
    personal = client.post(url).json["session_id"]
    endpoint = f"/api/agent/sessions/{personal}/incident-review"
    action = {"action": "check_target"}
    read.reset_mock()
    assert client.post(endpoint, json={**action, "pod": "other"}).status_code == 400
    read.assert_not_called()
    checked = client.post(endpoint, json=action)
    read.assert_called_once_with("prod", "Pod", "orders", "api-1")
    assert checked.json["pod_uid"] == "uid-a" and checked.json["checked_at"]
    assert "no-store" in checked.headers["Cache-Control"]
    for changes in ({"uid": "replacement"}, {"deletionTimestamp": "now"}, {"namespace": "wrong"}):
        read.return_value = {"kind": "Pod", "metadata": {
            "uid": "uid-a", "namespace": "orders", "name": "api-1", **changes}}
        assert client.post(endpoint, json=action).status_code == 409
    assert client.get(endpoint).json["events"] == []
    db.execute("UPDATE users SET role='user' WHERE id=?", (operator,))
    read.reset_mock()
    assert client.post(endpoint, json=action).status_code == 404
    read.assert_not_called()


def test_personal_snapshot_rejects_overrides_and_permission_loss(receiver, monkeypatch):
    client, url, operator, *_ = _operator_client(receiver, monkeypatch)
    personal = client.post(url).json["session_id"]
    endpoint = f"/api/agent/sessions/{personal}/incident-review"
    monkeypatch.setenv("AIOPS_MICROMETER_CLUSTER", "other")
    monkeypatch.setenv("AIOPS_MICROMETER_SERVICE", "monitor/prom:9090")
    action = {"action": "snapshot"}
    assert client.get(endpoint).json["snapshot_enabled"] is False
    assert client.get(f"/api/agent/sessions/{personal}/bundle").json["bundle"]["personal_review"] is True
    summary = client.get(endpoint + "?view=summary")
    assert summary.json["review"] == {"change_ref": None}
    assert summary.json["session_id"] == personal and summary.json["source_session_id"] == url.split("/")[-2]
    assert "events" not in summary.json and "no-store" in summary.headers["Cache-Control"]
    assert client.post(endpoint, json=action).status_code == 503
    monkeypatch.setenv("AIOPS_MICROMETER_CLUSTER", "prod")
    assert client.get(endpoint).json["snapshot_enabled"] is True
    for field in ("pod", "namespace", "query", "service", "time"):
        assert client.post(endpoint, json={**action, field: "override"}).status_code == 400

    def observe(scope):
        assert scope.pod_name == "api-1" and scope.pod_uid == "uid-a"
        db.execute("UPDATE users SET role='user' WHERE id=?", (operator,))
        return {"metrics": {"heap_bytes": 1234}}

    monkeypatch.setattr("services.micrometer_snapshot.for_scope", observe)
    response = client.post(endpoint, json=action)
    assert response.status_code == 404 and "observation" not in response.json
    assert not AgentSessionStore(database=db).list_events(personal, user_id=operator)


def test_source_check_scoped_no_cache_or_journal(receiver, monkeypatch):
    client, url, operator, *_ = _operator_client(receiver, monkeypatch)
    personal = client.post(url).json["session_id"]
    endpoint = f"/api/agent/sessions/{personal}/incident-review"
    action = {"action": "check_sources"}
    monkeypatch.delenv("AIOPS_MICROMETER_CLUSTER", raising=False)
    assert client.post(endpoint, json=action).status_code == 503
    for field in ("pod", "query", "context", "service"):
        assert client.post(endpoint, json={**action, field: "override"}).status_code == 400

    def inspect(scope):
        assert scope.pod_uid == "uid-a" and scope.namespace == "orders"
        return {"at": 1234, "families": {}}

    monkeypatch.setattr("services.incident_sources.for_scope", inspect)
    response = client.post(endpoint, json=action)
    assert response.json["sources"]["at"] == 1234 and "no-store" in response.headers["Cache-Control"]
    assert not client.get(endpoint).json["events"]

    def revoke(scope):
        db.execute("UPDATE users SET role='user' WHERE id=?", (operator,))
        return inspect(scope)

    monkeypatch.setattr("services.incident_sources.for_scope", revoke)
    response = client.post(endpoint, json=action)
    assert response.status_code == 404 and "sources" not in response.json


def test_personal_takeover_rechecks_visibility_uid_and_never_copies_plan(receiver, monkeypatch):
    client, url, operator, sid, system, read = _operator_client(receiver, monkeypatch)

    def summaries():
        return client.get("/api/agent/incidents").json["incidents"]

    item, = summaries()
    assert item["session_id"] == sid and item["personal_id"] is None
    assert "uid-a" not in str(item) and "snapshot" not in item
    _, send, alert, *_ = receiver
    end = datetime.now(timezone.utc).isoformat()
    assert send(dict(alert, status="resolved", endsAt=end)).status_code == 200
    assert summaries()[0]["resolved_at"] == end
    assert client.post(url, json={"confirmed": True}).status_code == 400
    first = client.post(url, json={})
    assert first.status_code == 200, first.json
    personal = first.json["session_id"]
    assert summaries()[0]["personal_id"] == personal
    assert first.json["created"] and personal != sid
    assert client.post(url).json["created"] is False
    store = AgentSessionStore(database=db)
    scope = store.get_session(personal, user_id=operator)["scope"]
    assert scope["metadata"] == {"source_session_id": sid}
    assert scope["pod_uid"] == "uid-a"
    assert not store.list_events(personal, user_id=operator)
    assert store.get_session(sid, user_id=system)
    assert client.post(f"/api/agent/sessions/{personal}/takeover").status_code == 404
    read.return_value["metadata"]["uid"] = "uid-b"
    assert client.post(url).status_code == 409
    db.execute("UPDATE users SET role='user' WHERE id=?", (operator,))
    assert client.post(url).status_code == 404
    assert summaries() == []
    grant = {"user_id": operator, "cluster_id": "prod"}
    db.insert("user_clusters", grant)
    db.insert("user_namespaces", {**grant, "namespace": "other"})
    assert summaries() == []
    db.insert("user_namespaces", {**grant, "namespace": "orders"})
    assert summaries()[0]["taken_at"] == first.json["taken_at"]
    assert first.json["taken_at"].endswith("Z")


@pytest.fixture
def service_metrics(monkeypatch):
    from services import incident_review as review

    monkeypatch.setenv("AIOPS_SERVICE_REVIEW_ENABLED", "1")
    state = SimpleNamespace(now=int(datetime.now(timezone.utc).timestamp()), degraded=False, gc=.01, queries=[])
    monkeypatch.setattr(review, "time", SimpleNamespace(time=lambda: state.now))

    def matrix(labels, names, end, minutes, parse):
        state.queries.append((labels, end, minutes))
        assert labels["cluster"] == "prod" and labels["namespace"] == "orders"
        service = dict(cluster="prod", namespace="orders", service="checkout", service_uid="svc-1")
        target = dict(pod="api-1", pod_uid="uid-a")
        rows = []

        def emit(key, extra, value):
            if key == "service_p95_ms" and (
                    (getattr(state, "missing_service_p95", False) and minutes == 10)
                    or (getattr(state, "missing_watch_p95", False) and minutes == 15)):
                return
            if key in names:
                rows.append({"metric": {"__name__": "aiops:" + key, **extra},
                             "values": [[end - i * 60, str(value(i))] for i in range(minutes)]})

        if "pod" in labels:
            assert labels == dict(cluster="prod", namespace="orders", **target)
        else:
            assert labels == service
        if getattr(state, "backfill", False) and minutes == 10:
            emit("blocked_threads", labels, lambda i: 10 if i < 5 else 0)
        emit("replica_release_timestamp_seconds", dict(**service, **target, version="v2"), lambda i: state.now - 1200)
        for key, value in {"requests_per_minute": 300, "p95_ms": 100, "error_ratio": .001,
                           "cpu_cores": 1, "gc_cpu_ratio": .01}.items():
            emit("replica_" + key, dict(**service, pod="api-2", pod_uid="uid-b", version="v1"), lambda i: value)
            if key in ("requests_per_minute", "p95_ms", "error_ratio"):
                emit("service_" + key, service, lambda i: .03 if state.degraded and key == "error_ratio" and i == 0 else value)
            if minutes == 15 and key == "gc_cpu_ratio":
                value = state.gc
            emit(key, labels, lambda i: ({"cpu_cores": 2, "gc_cpu_ratio": .4}.get(key, value)
                 if minutes == 10 and i < 5 else .03 if state.degraded and key == "error_ratio" and not i else value))
        return parse({"status": "success", "data": {"resultType": "matrix", "result": rows}})

    monkeypatch.setattr(review, "fetch_matrix", matrix)
    state.notify = Mock()
    monkeypatch.setattr(EvidenceHub, "notify_external_webhooks", state.notify)
    return state


def test_recheck_comparison_preserves_baseline_and_rejects_stale_reads(receiver, monkeypatch, service_metrics):
    client, url, *_ = _operator_client(receiver, monkeypatch)
    sid = client.post(url).json["session_id"]
    endpoint = f"/api/agent/sessions/{sid}/incident-review"
    first = client.post(endpoint, json={"action": "compare"}).json
    body = dict(action="recheck", comparison_id=first["event_id"])
    assert "pod.before.blocked_threads" in first["result"]["gaps"]
    assert client.post(endpoint, json=dict(body, pod="another")).status_code == 400
    assert client.post(endpoint, json=body).json["error"] == "no_new_evidence"
    service_metrics.backfill = True
    service_metrics.missing_service_p95 = True
    assert client.post(endpoint, json=body).json["error"] == "evidence_regressed"
    assert len(client.get(endpoint).json["events"]) == 1
    service_metrics.missing_service_p95 = False
    second = client.post(endpoint, json=body).json
    assert second["result"]["recheck"] == {
        "comparison_id": first["event_id"], "added": ["lock_spin_or_contention"], "removed": [],
        "filled": ["pod.before.blocked_threads", "pod.during.blocked_threads"]}
    assert second["result"]["before"]["start"] == first["result"]["before"]["start"]
    count = len(service_metrics.queries)
    assert client.post(endpoint, json=body).json["error"] == "comparison_superseded"
    assert len(service_metrics.queries) == count
    events = client.get(endpoint).json["events"]
    assert len(events) == 2 and events[0]["result"]["recheck"] == second["result"]["recheck"]
    assert "pod.before.blocked_threads" in events[1]["result"]["gaps"]
    # A delayed second response must not append after a newer comparison wins.
    from services.incident_review import guard_review, ReviewConflict
    with db.connection() as conn, pytest.raises(ReviewConflict, match="comparison_superseded"):
        guard_review(conn, sid, "incident_comparison", second["result"])


def _second_alert(receiver):
    _, send, alert, _, calls = receiver
    second = dict(alert, fingerprint="123456789abcdef0",
                  startsAt=(datetime.now(timezone.utc) - timedelta(minutes=7)).isoformat())
    assert send(second).json["results"] == ["submitted"]
    return calls[-1][0]


def test_service_watch_persists_rechecks_access_and_notifies_once(receiver, monkeypatch, service_metrics):
    from services.service_watch import tick

    state = service_metrics
    state.now -= 1800
    client, url, operator, *_ = _operator_client(receiver, monkeypatch, age=45)
    assert state.notify.call_args.args[0] == "evidence_bundle_ready"
    state.notify.reset_mock()
    personal = client.post(url).json["session_id"]
    endpoint = f"/api/agent/sessions/{personal}/incident-review"
    compare = client.post(endpoint, json={"action": "compare"}).json
    service = compare["result"]["service"]
    assert service["controls"][0]["version"] == "v1" and service["recent_release"]
    assert service["signals"] == ["gc_cpu_pressure", "release_correlation"]
    release = next(r for r in compare["result"]["recommendations"] if r["id"] == "release_correlation")
    assert "兼容性" in release["guidance"]["rollback"] and release["risk"] == "read_only"
    body = dict(action="feedback", comparison_id=compare["event_id"], recommendation="gc_cpu_pressure",
                decision="applied", change_ref="OPS-76", change_kind="jvm")
    assert client.post(endpoint, json=dict(body, change_kind="unknown")).status_code == 400
    applied = client.post(endpoint, json=body).json
    assert applied["result"]["service_watch"]["first"] == state.now + 1020
    tick(db, state.now + 1019)
    assert len(state.queries) == 3
    state.now += 1020
    tick(db, state.now)
    tick(db, state.now + 60)
    assert len(state.queries) == 4
    recovered = client.get(endpoint).json["events"][0]
    assert recovered["type"] == "service_verification" and recovered["result"]["outcome"] == "recovered"
    assert recovered["result"]["assessment"]["metrics"]["p95_ms"]["after"] == [100] * 3
    assert recovered["result"]["change_ref"] == "OPS-76"
    summary = client.get(endpoint + "?view=summary").json["review"]
    assert summary["change_ref"] == "OPS-76" and summary["service"] == "recovered"
    assert summary["advice"] and "pod" not in summary
    assert summary["pod_windows"]["metrics"]["gc_cpu_ratio"] == {"before": .01, "during": .4, "after": []}
    assert summary["service_windows"]["metrics"]["p95_ms"]["after"] == [100] * 3
    cause = dict(action="confirm_cause", verification_id=recovered["event_id"])
    assert client.post(endpoint, json=cause).status_code == 200
    assert client.post(endpoint, json=cause).status_code == 409
    again = client.post(endpoint, json={"action": "compare"}).json
    assert again["result"]["service"]["cases"] == []
    assert client.post(endpoint, json=dict(body, change_kind="code")).status_code == 409
    state.now += 780
    new_source = _second_alert(receiver)
    state.notify.reset_mock()
    other = client.post(f"/api/agent/sessions/{new_source}/takeover").json["session_id"]
    other_endpoint = f"/api/agent/sessions/{other}/incident-review"
    result = client.post(other_endpoint, json={"action": "compare"}).json["result"]
    case, = result["service"]["cases"]
    assert case["change_ref"] == "OPS-76" and case["change_kind"] == "jvm"
    assert case["metrics"]["p95_ms"]["after"] == [100] * 3
    evidence = case["evidence"]
    assert evidence["pod_outcome"] is None
    assert "gc_cpu_pressure" in evidence["shared"]
    assert next(r for r in evidence["pod"] if r["key"] == "gc_cpu_ratio") == {
        "key": "gc_cpu_ratio", "previous": [.01, .4], "current": [.01, .4], "last": None}
    assert "target" not in evidence and "identity" not in evidence
    from services.service_review import attach_cases
    from copy import deepcopy
    early = deepcopy(result)
    early["during"]["start"] = case["observed_at"]
    attach_cases(db, operator, other, early)
    assert not early["service"]["cases"]
    for owner, version, uid in [(operator + 1, "v2", "svc-1"), (operator, "v3", "svc-1"),
                                (operator, "v2", "svc-2")]:
        changed = deepcopy(result)
        changed["service"]["version"] = version
        changed["service"]["identity"]["service_uid"] = uid
        attach_cases(db, owner, other, changed)
        assert not changed["service"]["cases"] and not changed["service"]["withdrawn_cases"]
    state.degraded = True
    state.now += 300
    tick(db, state.now)
    tick(db, state.now)
    assert client.post(endpoint, json=cause).status_code == 409
    assert client.get(endpoint).json["events"][0]["result"]["outcome"] == "relapsed"
    assert client.get(endpoint + "?view=summary").json["review"]["service"] == "relapsed"
    assert client.get(endpoint).json["events"][0]["result"]["assessment"]["outcome"] == "relapsed"
    refreshed = client.get(other_endpoint).json["events"][0]["result"]["service"]
    assert not refreshed["cases"]
    assert refreshed["withdrawn_cases"][0]["reason"] == "service_verification"
    state.notify.assert_called_once()
    assert state.notify.call_args.args[0] == "service_relapsed"
    tick(db, state.now + 300)
    state.notify.assert_called_once()
    db.execute("UPDATE users SET role='user' WHERE id=?", (operator,))
    tick(db, state.now + 600)
    assert len(state.queries) == 12  # Three additional reads for the second incident.


def test_change_replay_preserves_first_window_and_does_not_revive_superseded_change(receiver, monkeypatch, service_metrics):
    client, url, *_ = _operator_client(receiver, monkeypatch)
    sid = client.post(url).json["session_id"]
    endpoint = f"/api/agent/sessions/{sid}/incident-review"
    comparison = client.post(endpoint, json={"action": "compare"}).json
    body = dict(action="feedback", comparison_id=comparison["event_id"], recommendation="gc_cpu_pressure",
                decision="applied", change_ref="OPS-10")
    first = client.post(endpoint, json=body).json
    service_metrics.now += 300
    comparison = client.post(endpoint, json={"action": "compare"}).json
    body.update(comparison_id=comparison["event_id"], change_ref="ops-10")
    assert client.post(endpoint, json=body).json == {**first, "replayed": True}
    conflict = client.post(endpoint, json={**body, "recommendation": "release_correlation"})
    assert conflict.status_code == 409 and conflict.json["error"] == "change_reference_conflict"
    service_metrics.now += 720
    verify = dict(action="verify", feedback_id=first["event_id"])
    assert client.post(endpoint, json=verify).status_code == 200
    latest = client.post(endpoint, json={**body, "change_ref": "OPS-11"}).json
    assert client.post(endpoint, json=body).json["event_id"] == first["event_id"]
    assert client.post(endpoint, json=verify).json["error"] == "change_superseded"
    history = client.get(endpoint).json["events"]
    assert [e["event_id"] for e in history if e["type"] == "incident_feedback"] == [
        latest["event_id"], first["event_id"]]


def test_concurrent_change_retries_append_once(receiver, monkeypatch, service_metrics):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier
    from services.agent_harness.session_store import AgentSessionStore
    from services.incident_review import review_incident

    client, url, operator, *_ = _operator_client(receiver, monkeypatch)
    sid = client.post(url).json["session_id"]
    comparison = client.post(f"/api/agent/sessions/{sid}/incident-review", json={"action": "compare"}).json
    body = dict(action="feedback", comparison_id=comparison["event_id"], recommendation="gc_cpu_pressure",
                decision="applied", change_ref="OPS-10")
    alert = dict(cluster="prod", namespace="orders", pod="api-1", uid="uid-a",
                 event_id=comparison["result"]["alert_event_id"])
    gate = Barrier(4)

    def submit(_):
        gate.wait(timeout=10)
        return review_incident(db, AgentSessionStore(database=db), sid, operator, alert, body)

    with ThreadPoolExecutor(max_workers=4) as pool:
        responses = list(pool.map(submit, range(4)))
    assert all(code == 200 for _, code in responses)
    assert len({data["event_id"] for data, _ in responses}) == 1
    assert sum(bool(data.get("replayed")) for data, _ in responses) == 3


def test_persisting_gc_prevents_cause_confirmation_and_invalidates_recommendation(receiver, monkeypatch, service_metrics):
    from services.service_watch import tick

    service_metrics.now -= 1800
    client, url, *_ = _operator_client(receiver, monkeypatch, age=45)
    sid = client.post(url).json["session_id"]
    endpoint = f"/api/agent/sessions/{sid}/incident-review"
    comparison = client.post(endpoint, json={"action": "compare"}).json
    applied = client.post(endpoint, json=dict(action="feedback", comparison_id=comparison["event_id"],
                          recommendation="gc_cpu_pressure", decision="applied", change_ref="OPS-20")).json
    service_metrics.now += 1020
    tick(db, service_metrics.now)
    service = client.get(endpoint).json["events"][0]
    cause = dict(action="confirm_cause", verification_id=service["event_id"])
    verify = dict(action="verify", feedback_id=applied["event_id"])
    service_metrics.gc = .25
    partial = client.post(endpoint, json=verify).json["result"]
    assert partial["outcome"] == "recovered"
    assert partial["assessment"]["outcome"] == "partially_recovered"
    blocked = client.post(endpoint, json=cause)
    assert blocked.status_code == 409 and blocked.json["error"] == "signal_persists"
    service_metrics.now += 300
    service_metrics.gc = .01
    assert client.post(endpoint, json=verify).json["result"]["assessment"]["outcome"] == "recovered"
    assert client.post(endpoint, json=cause).status_code == 200
    service_metrics.now += 480
    source = _second_alert(receiver)
    other = client.post(f"/api/agent/sessions/{source}/takeover").json["session_id"]
    second = f"/api/agent/sessions/{other}/incident-review"
    case, = client.post(second, json={"action": "compare"}).json["result"]["service"]["cases"]
    assert case["change_kind"] is None and case["change_ref"] == "OPS-20"
    assert case["evidence"]["pod_outcome"] == "recovered"
    assert next(r for r in case["evidence"]["pod"] if r["key"] == "gc_cpu_ratio")["last"] == .01
    service_metrics.gc = .25
    assert client.post(endpoint, json=verify).status_code == 200
    refreshed = client.get(second).json["events"][0]["result"]["service"]
    assert not refreshed["cases"]
    assert refreshed["withdrawn_cases"][0]["reason"] == "incident_verification"


def test_history_keeps_active_change_and_evidence_beyond_recent_page(receiver, monkeypatch, service_metrics):
    from services.agent_harness.contracts import AgentEvent
    from services.incident_review import review_history
    from services.service_watch import tick

    client, url, owner, *_ = _operator_client(receiver, monkeypatch)
    sid = client.post(url).json["session_id"]
    endpoint = f"/api/agent/sessions/{sid}/incident-review"
    comparison = client.post(endpoint, json={"action": "compare"}).json
    change = client.post(endpoint, json=dict(action="feedback", comparison_id=comparison["event_id"],
                         recommendation="gc_cpu_pressure", decision="applied", change_ref="OPS-22")).json
    service_metrics.now += 1020
    tick(db, service_metrics.now)
    service_id = client.get(endpoint).json["events"][0]["event_id"]
    pod = client.post(endpoint, json={"action": "verify", "feedback_id": change["event_id"]}).json
    cause = client.post(endpoint, json={"action": "confirm_cause", "verification_id": service_id}).json
    newest = client.post(endpoint, json={"action": "compare"}).json
    store = AgentSessionStore(database=db)
    for _ in range(51):
        store.append_event(sid, AgentEvent("incident_feedback", {"decision": "accepted"}), user_id=owner)
    events = client.get(endpoint).json["events"]
    assert len(events) == 56
    assert [e["event_id"] for e in events[50:]] == [
        newest["event_id"], cause["event_id"], pod["event_id"], service_id,
        change["event_id"], comparison["event_id"]]
    assert review_history(db, sid, owner + 1) == []


def test_late_pod_query_cannot_replace_newer_verification(receiver, monkeypatch, service_metrics):
    from services import incident_review as review

    client, url, *_ = _operator_client(receiver, monkeypatch)
    sid = client.post(url).json["session_id"]
    endpoint = f"/api/agent/sessions/{sid}/incident-review"
    comparison = client.post(endpoint, json={"action": "compare"}).json
    change = client.post(endpoint, json=dict(action="feedback", comparison_id=comparison["event_id"],
                         recommendation="gc_cpu_pressure", decision="applied", change_ref="OPS-25")).json
    service_metrics.now += 1020
    verify = {"action": "verify", "feedback_id": change["event_id"]}
    query = review.query

    def delayed(*args):
        values = query(*args)
        monkeypatch.setattr(review, "query", query)
        service_metrics.now += 300
        service_metrics.gc = .25
        assert client.post(endpoint, json=verify).status_code == 200
        return values

    monkeypatch.setattr(review, "query", delayed)
    response = client.post(endpoint, json=verify)
    assert response.status_code == 409 and response.json["error"] == "verification_superseded"
    history = client.get(endpoint).json["events"]
    assert history[0]["result"]["assessment"]["outcome"] == "partially_recovered"
    assert len([e for e in history if e["type"] == "incident_verification"]) == 1


def test_restart_observes_latest_change_only_and_skips_expired_slots(receiver, monkeypatch, service_metrics):
    from threading import Event
    from services import service_watch

    state = service_metrics
    client, url, *_ = _operator_client(receiver, monkeypatch)
    sid = client.post(url).json["session_id"]
    endpoint = f"/api/agent/sessions/{sid}/incident-review"
    compare = client.post(endpoint, json={"action": "compare"}).json
    for ref in ("OPS-1", "OPS-2"):
        last = client.post(endpoint, json=dict(action="feedback", comparison_id=compare["event_id"],
                           recommendation="gc_cpu_pressure", decision="applied", change_ref=ref)).json
    state.now += 1660
    monkeypatch.setattr(service_watch, "time", SimpleNamespace(time=lambda: state.now))
    original = service_watch.tick
    finished = Event()

    def observe(*args):
        original(*args)
        finished.set()

    monkeypatch.setattr(service_watch, "tick", observe)
    for _ in range(2):
        finished.clear()
        stop = service_watch.start_watch(db)
        try:
            assert finished.wait(10)
        finally:
            stop.set()
    original(db, state.now + 3600)
    records = [e for e in client.get(endpoint).json["events"] if e["type"] == "service_verification"]
    assert len(records) == 1
    assert records[0]["result"]["slot"] == state.now - 40
    assert records[0]["result"]["feedback_id"] == last["event_id"]
    assert len(state.queries) == 4


@pytest.mark.skipif(os.getenv("RUN_INCIDENT_BROWSER") != "1", reason="requires Playwright and Chromium")
def test_incident_browser(receiver, monkeypatch, tmp_path, service_metrics):
    import subprocess
    from pathlib import Path
    from threading import Thread
    from flask import redirect, session
    from werkzeug.serving import make_server
    from services.service_watch import tick

    client, _, operator, *_ = _operator_client(receiver, monkeypatch, age=45)
    db.execute("UPDATE users SET role='user' WHERE id=?", (operator,))
    grant = {"user_id": operator, "cluster_id": "prod"}
    db.insert("user_clusters", grant)
    db.insert("user_namespaces", {**grant, "namespace": "orders"})
    monkeypatch.setenv("AIOPS_MICROMETER_CLUSTER", "prod")
    monkeypatch.setenv("AIOPS_MICROMETER_SERVICE", "monitor/prom:9090")
    from services import incident_rules
    monkeypatch.setattr("services.incident_sources.for_scope", lambda scope: {
        "at": service_metrics.now - 60, "rule_draft": incident_rules.draft(), "families": {
            "namespace": {"counts": {}, "raw_identity": [], "rule_identity": [], "matching_rules": []},
            "kubernetes_namespace": {"counts": {"http_server_requests_seconds_count": 65,
                                                "jvm_gc_pause_seconds_sum": 3},
                                     "http_status": "no_5xx_series",
                                     "mapping": {"error_ratio": {"inputs": [incident_rules.HTTP],
                                                                 "issues": ["normalize_labels", "no_5xx_series"]}},
                                     "raw_identity": ["cluster_missing", "uid_missing"],
                                     "rule_identity": [], "matching_rules": []}}})
    monkeypatch.setattr("services.micrometer_snapshot.for_scope", lambda scope: {
        "start": service_metrics.now - 360, "end": service_metrics.now - 60, "attribution": "name_only",
        "metrics": {"cpu_cores": .18, "blocked_max": 0, "requests": 1452, "gc_pause_ms": 288,
                    "heap_bytes": 104857600}, "missing": ["errors_5xx"],
    })
    app = client.application
    root = Path(__file__).resolve().parents[1]
    app.static_folder = str(root / "static")
    app.add_url_rule("/<path:filename>", "test_assets", app.send_static_file)
    start = int(datetime.now(timezone.utc).timestamp()) - 1800
    elapsed = 0

    @app.post("/fixture/second")
    def second_incident():
        nonlocal elapsed
        elapsed += 480
        service_metrics.now = start + elapsed
        service_metrics.missing_service_p95 = True
        return _second_alert(receiver)

    @app.get("/fixture-login")
    def fixture_login():
        session["_user_id"] = str(operator)
        session["_fresh"] = True
        return redirect("/incidents")

    @app.post("/fixture/advance")
    def advance():
        nonlocal elapsed
        elapsed += 300 if elapsed else 1020
        service_metrics.now = start + elapsed
        service_metrics.gc = .25 if elapsed == 1020 else .01
        service_metrics.degraded = elapsed > 1500
        service_metrics.missing_watch_p95 = service_metrics.degraded
        tick(db, service_metrics.now)
        return "", 204

    @app.post("/fixture/backfill")
    def backfill():
        service_metrics.missing_service_p95 = False
        service_metrics.backfill = True
        return "", 204

    @app.post("/fixture/no-metrics")
    def no_metrics():
        monkeypatch.setattr("services.incident_review.query", lambda *_: {})
        return "", 204

    @app.post("/fixture/revoke")
    def revoke():
        db.execute("DELETE FROM user_namespaces WHERE user_id=?", (operator,))
        return "", 204

    service_metrics.now = start
    with make_server("127.0.0.1", 0, app) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            subprocess.run(["node", "e2e-test/incident-browser.js",
                            f"http://127.0.0.1:{server.server_port}", str(tmp_path)],
                           cwd=root, timeout=75, check=True)
        finally:
            server.shutdown()
            thread.join()


def test_alert_through_personal_review_and_recovery(receiver, monkeypatch):
    from services import incident_review as review

    client, url, operator, sid, _, _ = _operator_client(receiver, monkeypatch)
    personal = client.post(url).json["session_id"]
    endpoint = f"/api/agent/sessions/{personal}/incident-review"
    now = int(datetime.now(timezone.utc).timestamp())
    monkeypatch.setattr(review, "time", SimpleNamespace(time=lambda: now))

    def fetch(labels, end, minutes):
        assert labels == dict(cluster="prod", namespace="orders", pod="api-1", pod_uid="uid-a")
        return {key: {end - i * 60: value for i in range(minutes)}
                for key, value in {"requests_per_minute": 300, "p95_ms": 100, "error_ratio": .001}.items()}

    query = Mock(side_effect=fetch)
    monkeypatch.setattr(review, "query", query)
    assert client.post(endpoint, json={"action": "compare", "query": "up"}).status_code == 400
    assert not query.called
    result = client.post(endpoint, json={"action": "compare"})
    assert result.status_code == 200, result.json
    assert all(c["state"] == "unknown" for c in result.json["result"]["candidates"])
    body = dict(action="feedback", comparison_id=result.json["event_id"],
                recommendation="collect_context", decision="accepted")
    assert client.post(endpoint, json={**body, "comparison_id": "forged"}).status_code == 400
    accepted = client.post(endpoint, json=body)
    assert accepted.status_code == 200
    verify = dict(action="verify", feedback_id=accepted.json["event_id"])
    assert client.post(endpoint, json=verify).json["error"] == "applied_feedback_required"
    applied = client.post(endpoint, json={**body, "decision": "applied", "change_ref": "OPS-51"})
    assert applied.status_code == 200, applied.json
    verify["feedback_id"] = applied.json["event_id"]
    assert client.post(endpoint, json=verify).json["error"] == "window_pending"
    now += 1020
    verified = client.post(endpoint, json=verify)
    assert verified.json["result"]["outcome"] == "recovered"
    assert verified.json["result"]["assessment"]["outcome"] == "unknown"
    assert "no_target_signal" in verified.json["result"]["assessment"]["reasons"]
    now += 300
    degraded = fetch(verified.json["result"]["target"], now - 60, 15)
    degraded["error_ratio"][now - 60] = .03
    query.side_effect = lambda *_: degraded
    relapse = client.post(endpoint, json=verify).json["result"]
    assert relapse["outcome"] == "relapsed"
    assert relapse["prior_recovery_id"] == verified.json["event_id"]
    summary = client.get(endpoint + "?view=summary").json["review"]["pod_windows"]
    now += 300
    degraded = fetch(verified.json["result"]["target"], now - 60, 15)
    degraded["error_ratio"][now - 60] = .03
    ongoing = client.post(endpoint, json=verify).json["result"]
    assert ongoing["outcome"] == "not_recovered" and "prior_recovery_id" not in ongoing
    assert [item["state"] for item in summary["checks"]] == ["recovered", "recovered", "not_recovered"]
    assert summary["checks"][-1]["reasons"] == ["high_error_ratio"]
    assert summary["checks"][-1]["traffic_ratio"] == 1
    assert summary["checks"][-1]["end"] == now - 360
    query.return_value = {}
    query.side_effect = None
    assert client.post(endpoint, json=verify).json["result"]["outcome"] == "unknown"
    history = client.get(endpoint).json["events"]
    assert history[-1]["event_id"] == result.json["event_id"]
    assert history[0]["type"] == "incident_verification"
    newer = client.post(endpoint, json={**body, "decision": "applied", "change_ref": "OPS-52"})
    assert newer.status_code == 200
    summary = client.get(endpoint + "?view=summary").json["review"]
    assert summary["change_ref"] == "OPS-52" and "pod" not in summary and "service" not in summary
    assert client.post(endpoint, json=verify).json["error"] == "change_superseded"
    db.execute("UPDATE users SET role='user' WHERE id=?", (operator,))
    assert client.post(endpoint, json=verify).status_code == 404
    assert client.get(endpoint).status_code == 404
    assert client.get(endpoint + "?view=summary").status_code == 404
    assert query.call_count == 5  # one comparison and four authorized checks


def test_retry_then_replaced_pod(receiver):
    _, send, alert, read, calls = receiver
    read.side_effect = [{}, {**read.return_value, "metadata": {**read.return_value["metadata"], "uid": "new"}}]
    assert send(alert).status_code == 503
    assert send(alert).json["results"] == ["target_changed"]
    assert not calls
    assert len(db.fetch_all("SELECT id FROM anomaly_events")) == 1


def test_transient_hub_failure_keeps_first_snapshot_and_reuses_event(receiver, monkeypatch):
    _, send, alert, read, calls = receiver
    with monkeypatch.context() as transient:
        transient.setattr(EvidenceHub, "trigger_proactive_triage", Mock(side_effect=RuntimeError("private")))
        response = send(alert)
        assert response.status_code == 503 and b"private" not in response.data
    read.return_value["status"]["phase"] = "Pending"
    assert send(alert).json["results"] == ["submitted"]
    events = db.fetch_all("SELECT metrics_json FROM anomaly_events")
    assert len(events) == len(calls) == 1
    assert json.loads(events[0]["metrics_json"])["snapshot"]["status"]["phase"] == "Running"


def test_resolved_first_and_automation_off(receiver, monkeypatch):
    _, send, alert, read, calls = receiver
    resolved = dict(alert, status="resolved", endsAt=datetime.now(timezone.utc).isoformat())
    assert send(resolved, alert).json["results"] == ["resolved", "duplicate"]
    monkeypatch.setenv("EVIDENCE_AUTOMATION_ENABLED", "0")
    assert send(dict(alert, fingerprint="1" * 16)).json["results"] == ["recorded"]
    assert not read.called and not calls


def test_watch_unknown_does_not_hide_a_confirmed_relapse(receiver, monkeypatch, service_metrics):
    from services.service_watch import tick

    state = service_metrics
    client, url, *_ = _operator_client(receiver, monkeypatch)
    sid = client.post(url).json["session_id"]
    endpoint = f"/api/agent/sessions/{sid}/incident-review"
    comparison = client.post(endpoint, json={"action": "compare"}).json
    applied = client.post(endpoint, json={
        "action": "feedback", "comparison_id": comparison["event_id"],
        "recommendation": "gc_cpu_pressure", "decision": "applied", "change_ref": "OPS-89",
    }).json
    state.now = applied["result"]["service_watch"]["first"]
    state.notify.reset_mock()

    def observe():
        tick(db, state.now)
        result = client.get(endpoint).json["events"][0]["result"]
        state.now += 300
        return result

    assert observe()["outcome"] == "recovered"
    state.missing_watch_p95 = True
    assert observe()["outcome"] == "unknown"
    state.notify.assert_not_called()
    state.degraded = True
    result = observe()
    assert result["outcome"] == "relapsed"
    assert {"missing_p95_ms", "high_error_ratio"} <= set(result["windows"][-1]["reasons"])
    state.notify.assert_called_once()
    assert observe()["outcome"] == "not_recovered"
    state.notify.assert_called_once()
