import hashlib
import json
import subprocess
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from flask import Flask

from api import agent as agent_api
from api import hotfix
from backend.config import Config
from models.db import Database
from services.agent_harness.action_executor import ActionExecutor
from services.agent_harness.capability_registry import CapabilityOption
from services.agent_harness.contracts import (
    AgentEvent,
    DiagnosisPlan,
    DiagnosisScope,
    PlanStep,
)
from services.agent_harness.safety_gate import AgentEventConfirmationStore
from services.agent_harness.session_store import AgentSessionStore
from services.agent_harness.task_center_bridge import AgentTaskCenterBridge


USER_ID = 8123
CONNECTION_ID = "prod/orders/orders-1"
TIMESTAMP = "20261128000000"
ARTIFACT_ID = f"{CONNECTION_ID}/{TIMESTAMP}/Foo.class"
VALID_CLASS = b"\xca\xfe\xba\xbe\x00\x00\x00\x34"
TAMPERED_CLASS = b"\xca\xfe\xba\xbe\x00\x00\x00\x35"


class _ScopeResolver:
    def resolve(self, scope, user_id):
        refreshed = DiagnosisScope.from_dict(scope.to_dict())
        refreshed.runtime_target = {
            "status": "resolved",
            "cluster_name": "prod",
            "namespace": "orders",
            "pod_name": "orders-1",
            "container_name": "app",
        }
        return refreshed


class _HotfixRegistry:
    def __init__(self, option):
        self.option = option

    def get_role(self, role_key):
        if role_key != "hotfix-role":
            return None
        return SimpleNamespace(
            role_key="hotfix-role",
            status="published",
            supported_scope_types=("pod",),
            supports_scope=lambda scope_type: scope_type == "pod",
        )

    def find_candidate(self, source, source_id, scope, role, user_id):
        if source == self.option.source and str(source_id) == self.option.source_id:
            return self.option
        return None


@pytest.fixture
def hotfix_confirmation_env(tmp_path, monkeypatch):
    output_base = tmp_path / "data" / "hotfix"
    class_file_path = output_base / ARTIFACT_ID
    class_file_path.parent.mkdir(parents=True)
    class_file_path.write_bytes(VALID_CLASS)
    monkeypatch.setattr(hotfix._hotfix_service, "output_base", output_base)

    original_db_file = Config.DB_FILE
    Config.DB_FILE = str(tmp_path / "hotfix-confirmation.db")
    Database._instance = None
    database = Database()
    database.initialize()
    database.execute(
        "INSERT INTO users (id, username, password_hash, role, status) VALUES (?, ?, ?, ?, ?)",
        (USER_ID, "hotfix-user", "hash", "admin", "active"),
    )

    scope = DiagnosisScope(
        scope_type="pod",
        cluster_name="prod",
        namespace="orders",
        pod_name="orders-1",
        container_name="app",
    )
    store = AgentSessionStore(database=database)
    session = store.create_session(USER_ID, "diagnosis", scope, "Apply bound hotfix")
    plan = DiagnosisPlan(
        plan_id="plan-hotfix-1",
        session_id=session["id"],
        scope_key=scope.stable_key(),
        version=1,
        status="active",
        steps=[
            PlanStep(
                action_id="action-hotfix-1",
                plan_step_id="hotfix.redefine",
                hypothesis_id="hypothesis-hotfix",
                role_key="hotfix-role",
                execution_source="diagnosis_capability",
                source_id="1",
                params={
                    "class_file_path": class_file_path.as_posix(),
                    "artifact_id": ARTIFACT_ID,
                    "artifact_sha256": hashlib.sha256(VALID_CLASS).hexdigest(),
                },
                risk_level="high",
                requires_confirmation=True,
                evidence_expectation=("arthas_output",),
                timeout_seconds=60,
                display={"name": "hotfix_redefine"},
            )
        ],
    )
    store.append_event(
        session["id"],
        AgentEvent("plan", {"plan": plan.to_dict()}, status="completed"),
        user_id=USER_ID,
    )

    option = CapabilityOption(
        source="diagnosis_capability",
        source_id="1",
        name="hotfix_redefine",
        description="Governed hotfix redefine",
        parameters_schema={
            "type": "object",
            "properties": {
                "class_file_path": {"type": "string"},
                "artifact_id": {"type": "string"},
                "artifact_sha256": {"type": "string"},
            },
            "required": ["class_file_path", "artifact_id", "artifact_sha256"],
            "additionalProperties": False,
        },
        evidence_expectation=("task_run",),
        risk_level="high",
        available=True,
        source_snapshot={
            "source": "diagnosis_capability",
            "source_id": "1",
            "name": "hotfix_redefine",
        },
        role_key="hotfix-role",
        reference_id="hotfix_redefine",
        runtime="arthas",
        source_revision_digest="a" * 64,
    )
    registry = _HotfixRegistry(option)
    bridge = AgentTaskCenterBridge(
        preflight_runner=lambda draft, user_id: {"can_run": True, "status": "ready"},
        execution_runner=lambda draft, user_id, mode: _record_hotfix_run(
            database, draft, user_id,
        ),
        capability_registry=registry,
        confirmation_store=AgentEventConfirmationStore(database=database),
    )
    executor = ActionExecutor(
        session_store=store,
        scope_resolver=_ScopeResolver(),
        capability_registry=registry,
        safety_gate=bridge._safety_gate,
        bridge=bridge,
    )

    app = Flask(__name__)
    app.config.update(TESTING=True, LOGIN_DISABLED=True)
    app.register_blueprint(hotfix.hotfix_bp)
    monkeypatch.setattr(hotfix, "current_user", SimpleNamespace(id=USER_ID, is_admin=True))
    monkeypatch.setattr(agent_api, "get_agent_session_store", lambda database=None: store)
    monkeypatch.setattr(agent_api, "_task8_action_executor", lambda current_store: executor)

    direct_calls = []
    service = hotfix._hotfix_service
    execute_redefine = service.execute_redefine
    monkeypatch.setattr(
        hotfix,
        "_get_connection",
        lambda conn_id: (direct_calls.append(("connection", conn_id)) or object(), None),
    )
    monkeypatch.setattr(
        service,
        "execute_redefine",
        lambda **kwargs: direct_calls.append(("redefine", kwargs))
        or {"ok": True, "sha256": "b" * 64},
    )

    yield {
        "app": app,
        "client": app.test_client(),
        "database": database,
        "session": session,
        "executor": executor,
        "bridge": bridge,
        "service": service,
        "execute_redefine": execute_redefine,
        "direct_calls": direct_calls,
        "class_file_path": class_file_path.as_posix(),
    }

    Config.DB_FILE = original_db_file
    Database._instance = None


def _record_hotfix_run(database, draft, user_id):
    run_id = "run-hotfix-1"
    context = json.loads(draft["params_json"])["agent_context"]
    database.insert(
        "task_logs",
        {
            "id": run_id,
            "user_id": user_id,
            "session_id": context["session_id"],
            "action_id": context["action_id"],
            "plan_step_id": context["plan_step_id"],
            "status": "success",
            "execution_mode": "agent",
            "execution_type": "diagnosis_capability",
            "target_json": draft["target_json"],
            "params_json": draft["params_json"],
            "result_json": json.dumps({"status": "success", "artifacts": []}),
            "exit_code": 0,
            "started_at": "2026-11-28T00:00:00",
            "finished_at": "2026-11-28T00:00:01",
        },
    )
    return database.fetch_one("SELECT * FROM task_logs WHERE id = ?", (run_id,))


def _request_payload(base_class_file_path, **overrides):
    payload = {
        "connection_id": CONNECTION_ID,
        "class_file_path": base_class_file_path,
        "session_id": "session-hotfix",
        "action_id": "action-hotfix-1",
        "confirmed": False,
    }
    payload.update(overrides)
    return payload


def test_hotfix_never_defaults_confirmed_true(hotfix_confirmation_env):
    env = hotfix_confirmation_env

    response = env["client"].post(
        "/api/hotfix/redefine",
        json={"connection_id": CONNECTION_ID, "class_file_path": env["class_file_path"]},
    )

    assert response.status_code == 409
    assert response.get_json()["reason_code"] == "confirmation_required"
    assert env["direct_calls"] == []
    assert env["database"].count("task_logs") == 0


def test_hotfix_confirmation_is_bound_to_persisted_high_risk_action(hotfix_confirmation_env):
    env = hotfix_confirmation_env
    payload = _request_payload(env["class_file_path"], session_id=env["session"]["id"])

    pending = env["executor"].execute(
        env["session"]["id"],
        "action-hotfix-1",
        confirmed=False,
        user_id=USER_ID,
    )
    assert pending.event_type == "need_confirmation"
    assert pending.payload["reason_code"] == "confirmation_required"
    assert env["database"].count("task_logs") == 0
    assert env["direct_calls"] == []

    unconfirmed = env["client"].post("/api/hotfix/redefine", json=payload)
    assert unconfirmed.status_code == 409
    assert unconfirmed.get_json()["reason_code"] == "confirmation_required"
    assert env["database"].count("task_logs") == 0
    assert env["direct_calls"] == []

    confirmed = env["client"].post(
        "/api/hotfix/redefine",
        json={**payload, "confirmed": True},
    )
    body = confirmed.get_json()
    assert confirmed.status_code == 200, json.dumps(body, ensure_ascii=False, indent=2)
    assert body["success"] is True
    assert body["run_id"] == "run-hotfix-1"
    assert body["event"]["event_type"] == "evidence"
    assert body["event"]["payload"]["evidence"]["run_id"] == body["run_id"]
    assert env["direct_calls"] == []
    runs = env["database"].fetch_all("SELECT * FROM task_logs")
    assert len(runs) == 1
    assert runs[0]["id"] == body["run_id"]


def test_hotfix_rejects_action_parameter_override(hotfix_confirmation_env):
    env = hotfix_confirmation_env

    response = env["client"].post(
        "/api/hotfix/redefine",
        json=_request_payload(
            env["class_file_path"],
            session_id=env["session"]["id"],
            class_file_path=env["class_file_path"].rsplit("/", 1)[0] + "/Other.class",
            confirmed=True,
        ),
    )

    assert response.status_code == 409
    assert response.get_json()["reason_code"] == "hotfix_action_mismatch"
    assert env["direct_calls"] == []
    assert env["database"].count("task_logs") == 0


def test_task_center_runner_consumes_bound_snapshot_after_source_replacement(
    hotfix_confirmation_env, monkeypatch,
):
    env = hotfix_confirmation_env
    artifact = Path(env["class_file_path"])
    payload = _request_payload(env["class_file_path"], session_id=env["session"]["id"])
    pending = env["executor"].execute(
        env["session"]["id"], "action-hotfix-1", confirmed=False, user_id=USER_ID,
    )
    assert pending.event_type == "need_confirmation"

    connection = SimpleNamespace(
        target=SimpleNamespace(
            cluster_name="prod",
            namespace="orders",
            pod_name="orders-1",
            container_name="",
        ),
        http_client=SimpleNamespace(exec_once=Mock(return_value={
            "state": "SUCCEEDED",
            "message": "redefine succeeded",
            "body": {"results": [{"statusCode": 0}]},
        })),
    )
    uploads = []

    def record_run(command, **kwargs):
        if "-i" in command:
            uploads.append(kwargs.get("input"))
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    run = Mock(side_effect=record_run)
    monkeypatch.setattr(subprocess, "run", run)
    monkeypatch.setattr(env["service"], "execute_redefine", env["execute_redefine"])
    consumed = []

    def consume_in_task_center(draft, user_id, mode):
        artifact.write_bytes(TAMPERED_CLASS)
        result = env["service"].execute_redefine(
            connection, env["class_file_path"], CONNECTION_ID, user_id,
        )
        consumed.append(result)
        return _record_hotfix_run(env["database"], draft, user_id)

    env["bridge"]._execution_runner = consume_in_task_center

    response = env["client"].post(
        "/api/hotfix/redefine", json={**payload, "confirmed": True},
    )

    assert response.status_code == 200, response.get_data(as_text=True)
    assert len(consumed) == 1
    assert consumed[0]["ok"] is True
    assert consumed[0]["sha256"] == hashlib.sha256(VALID_CLASS).hexdigest()
    assert uploads == [VALID_CLASS]
    assert artifact.read_bytes() == TAMPERED_CLASS
    assert env["direct_calls"] == []
    connection.http_client.exec_once.assert_called_once()


@pytest.mark.parametrize("fault", [
    None, "task", "evidence", "target", "artifact", "rollback", "failed", "missing_task",
    "missing_evidence", "conflict", "duplicate", "archived", "invalid_json",
])
def test_approved_change_requires_persisted_action_and_consistent_run(hotfix_confirmation_env, monkeypatch, fault):
    env = hotfix_confirmation_env
    database, client = env["database"], env["client"]
    monkeypatch.setattr(hotfix, "db", database)
    connection = object()
    monkeypatch.setattr(hotfix, "_preparation_connection", lambda key: (connection, None))
    monkeypatch.setattr(hotfix.hotfix_changes, "recheck", lambda *args: {
        "class_file_path": env["class_file_path"], "original": {"class_file_path": env["class_file_path"]}})
    reference = "b" * 32
    digest = hashlib.sha256(VALID_CLASS).hexdigest()
    rollback = fault == "rollback"
    details = dict(connection_id=CONNECTION_ID, identity={"container": "app"}, loader="abc1", name="qa.Foo",
                   candidate_id="other" if rollback else ARTIFACT_ID, candidate_sha256="a" * 64 if rollback else digest,
                   original=dict(class_file_path=env["class_file_path"] if rollback else "other",
                                 artifact_sha256=digest if rollback else "a" * 64))
    database.insert("audit_logs", dict(user_id=USER_ID, action="hotfix_backup_saved", resource_type="hotfix",
                                       resource_id=reference, details=json.dumps(details)))
    actor = database.insert("users", dict(username="reviewer", role="admin", password_hash="disabled"))
    action = "hotfix_change_rollback_approved" if rollback else "hotfix_change_approved"
    database.insert("audit_logs", dict(user_id=actor, action=action, resource_type="hotfix_change",
                                       resource_id=reference, details=json.dumps({"comment": "checked"})))
    key = dict(connection_id=CONNECTION_ID, backup_id=reference)
    assert client.post("/api/hotfix/pending", json=key).status_code == 409
    sid = env["session"]["id"]
    pending = env["executor"].execute(sid, "action-hotfix-1", confirmed=False, user_id=USER_ID)
    assert pending.event_type == "need_confirmation"
    found = client.post("/api/hotfix/pending", json=key)
    assert found.status_code == 200, found.json
    assert found.json["sha256"] == digest and found.json["rollback"] == rollback
    assert database.count("task_logs") == 0
    payload = _request_payload(env["class_file_path"], session_id=sid, confirmed=True)
    assert client.post("/api/hotfix/redefine", json=payload).status_code == 409
    payload.update(backup_id=reference)
    sent = client.post("/api/hotfix/redefine", json=payload)
    assert sent.status_code == 200, sent.json
    assert client.post("/api/hotfix/redefine", json=payload).status_code == 409
    assert database.count("task_logs") == 1
    if fault == "task":
        database.execute("UPDATE task_logs SET status='running'")
    if fault == "evidence":
        database.execute("UPDATE agent_events SET status='failed' WHERE event_type='evidence'")
    if fault == "target":
        database.execute("UPDATE task_logs SET target_json='{}'")
    if fault == "artifact":
        database.execute("UPDATE task_logs SET params_json='{}'")
    if fault == "failed":
        database.execute("UPDATE task_logs SET status='failed'")
    if fault == "missing_task":
        database.execute("UPDATE task_logs SET action_id='unrelated'")
    if fault == "missing_evidence":
        database.execute("UPDATE agent_events SET action_id='unrelated' WHERE event_type='evidence'")
    if fault == "invalid_json":
        database.execute("UPDATE task_logs SET result_json='{'")
    if fault == "conflict":
        event = dict(database.fetch_one("SELECT * FROM agent_events WHERE event_type='evidence'"))
        event.update(id="conflicting", sequence_no=999, status="failed")
        database.insert("agent_events", event)
    if fault in ("duplicate", "archived"):
        task = dict(database.fetch_one("SELECT * FROM task_logs"))
        if fault == "duplicate":
            task.update(id="second-attempt", status="failed")
        else:
            database.execute("DELETE FROM task_logs")
        database.insert("task_logs_archive", task)
    item = client.get("/api/hotfix/changes", query_string={"connection_id": CONNECTION_ID}).json["changes"][0]
    expected = {None: "ready", "rollback": "ready", "archived": "ready", "task": "running", "failed": "failed",
                "missing_task": "missing_task", "missing_evidence": "missing_evidence",
                "conflict": "ambiguous", "duplicate": "ambiguous"}.get(fault, "inconsistent")
    assert item["execution"]["code"] == expected
    assert bool(item["execution"].get("can_view_run")) == (fault not in ("missing_task", "archived", "duplicate"))
    reviewed = hotfix.hotfix_changes.changes(database, CONNECTION_ID, actor, True)[0]
    assert not reviewed["execution"].get("can_view_run")
    assert item["execution"]["session_id"] == sid
    assert "dispatch" not in item and item["actions"] == ["sync"] and not item["can_confirm"]
    sync = client.post("/api/hotfix/changes", json=dict(key, action="sync"))
    if expected != "ready":
        assert sync.json["error"] == item["execution"]["message"]
        assert sync.status_code == 409 and "status" not in sync.json
        return
    assert sync.status_code == 200, sync.json
    assert sync.json["status"] == ("rolled_back" if rollback else "applied")
    assert sync.json["backup_id"] == reference and sync.json["run_id"] == "run-hotfix-1"
    assert client.post("/api/hotfix/changes", json=dict(key, action="sync")).status_code == 409
    step = "verify_rollback" if rollback else "verify"
    checked = client.post("/api/hotfix/changes", json=dict(key, action=step, comment="orders checked"))
    assert checked.status_code == 200, checked.json
    history = client.get("/api/hotfix/changes", query_string={"connection_id": CONNECTION_ID}).json["changes"][0]
    assert history["run_id"] == "run-hotfix-1"
    assert history["timeline"][-1]["comment"] == "orders checked"
    assert history["status"] == ("rollback_verified" if rollback else "verified")
    assert env["direct_calls"] == []
