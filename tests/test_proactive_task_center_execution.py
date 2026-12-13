"""Task Center must not turn a proactive session binding into ambient authority."""

import json
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest
from flask import Flask

from api import task_center
from models.db import db
from services.agent_harness import agent_runtime
from services.agent_harness.contracts import DiagnosisScope
from services.agent_harness.proactive_access import (
    current_proactive_authority,
    ensure_proactive_system_user,
    proactive_execution_authority,
)
from services.agent_harness.session_store import AgentSessionStore


pytestmark = pytest.mark.usefixtures("conformant_database")


def _session(*, pod="orders-1", container="", scope=None, session_id="proactive-run"):
    owner_id = ensure_proactive_system_user(database=db)
    scope = scope or DiagnosisScope(
        scope_type="pod", cluster_name="prod", namespace="orders",
        pod_name=pod, container_name=container,
    )
    session, _ = AgentSessionStore().get_or_create_session(
        owner_id, "anomaly_auto", scope, "proactive execution", session_id=session_id,
    )
    return session


def _task(session_id="proactive-run", **target):
    scope = DiagnosisScope(
        scope_type="pod", cluster_name="prod", namespace="orders", pod_name="orders-1",
    ).to_dict()
    payload = {
        "session_id": session_id,
        "plan_id": "plan-1",
        "action_id": "action-1",
        "plan_step_id": "step-1",
        "hypothesis_id": "hypothesis-1",
    }
    target = {"cluster_name": "prod", "namespace": "orders", "pod_name": "orders-1", **target}
    return {
        "execution_mode": "pod",
        "runtime": "shell",
        "script_body": "printf governed",
        "target_json": json.dumps(target),
        "params_json": json.dumps({"agent_context": payload}),
        "execution_source": "inline_script",
    }


def test_inactive_user_cannot_forge_proactive_task_context():
    user_id = db.insert("users", {
        "username": "inactive-forger", "password_hash": "unused", "role": "user", "status": "inactive",
    })
    with pytest.raises(ValueError, match="停用"):
        task_center._execution_user(user_id, task=_task())


def test_bound_proactive_task_identity_remains_inactive_and_non_admin():
    session = _session()
    with task_center.governed_agent_execution():
        with proactive_execution_authority(session["id"], session["user_id"], database=db):
            actor = task_center._execution_user(session["user_id"], task=_task())
    assert actor.id == session["user_id"]
    assert actor.status == "inactive"
    assert actor.is_admin is False
    assert actor.is_proactive is True


@pytest.mark.parametrize("session_id", ["other-session", ""])
def test_proactive_task_rejects_unbound_or_missing_session(session_id):
    session = _session()
    with task_center.governed_agent_execution():
        with proactive_execution_authority(session["id"], session["user_id"], database=db):
            with pytest.raises(ValueError, match="会话"):
                task_center._execution_user(session["user_id"], task=_task(session_id))


def test_proactive_task_rechecks_scope_after_preflight():
    session = _session()
    with task_center.governed_agent_execution():
        with proactive_execution_authority(session["id"], session["user_id"], database=db):
            db.execute("UPDATE agent_sessions SET scope_json = ? WHERE id = ?", (
                json.dumps(DiagnosisScope(scope_type="pod", cluster_name="prod", namespace="orders", pod_name="orders-2").to_dict(), ensure_ascii=False),
                session["id"],
            ))
            with pytest.raises(ValueError, match="Scope|scope"):
                task_center._execution_user(session["user_id"], task=_task())


def test_proactive_pod_target_accepts_only_exact_bound_target(monkeypatch):
    session = _session(container="app")
    cluster_calls = []

    def cluster(name, actor, *, target=None, task=None):
        cluster_calls.append((name, actor.id))
        return {"name": name, "kubeconfig": "", "context": ""}

    monkeypatch.setattr(task_center, "_get_cluster_config", cluster)
    monkeypatch.setattr(task_center.AuthorizationService, "require_namespace_access", lambda *args: (None, 200))
    with task_center.governed_agent_execution():
        with proactive_execution_authority(session["id"], session["user_id"], database=db):
            target = task_center._resolve_pod_target_for_user({
                "cluster_name": "prod", "namespace": "orders", "pod_name": "orders-1", "container_name": "app",
            }, session["user_id"], task=_task())
            assert target["pod_name"] == "orders-1"
            with pytest.raises(PermissionError):
                task_center._resolve_pod_target_for_user({
                    "cluster_name": "prod", "namespace": "orders", "pod_name": "orders-2", "container_name": "app",
                }, session["user_id"], task=_task())
    assert len(cluster_calls) == 1
    assert db.fetch_one("SELECT COUNT(*) AS count FROM user_clusters WHERE user_id = ?", (session["user_id"],))["count"] == 0


def test_proactive_node_execution_is_never_enabled():
    session = _session()
    task = _task()
    task["execution_mode"] = "node"
    app = Flask(__name__)
    with app.test_request_context("/"):
        with task_center.governed_agent_execution():
            with proactive_execution_authority(session["id"], session["user_id"], database=db):
                payload, error_response = task_center._build_task_definition_payload({
                    "name": "proactive node", "execution_mode": "node", "runtime": "shell",
                    "script_body": "id", "params": {"agent_context": json.loads(task["params_json"])["agent_context"]},
                }, session["user_id"])
    assert payload is None
    assert error_response[1] == 410
    assert db.fetch_one("SELECT COUNT(*) AS count FROM task_logs WHERE user_id = ?", (session["user_id"],))["count"] == 0


def test_proactive_cluster_config_requires_exact_target_and_creates_no_grant(monkeypatch):
    from backend import app_context

    session = _session(container="app")
    monkeypatch.setattr(app_context, "load_clusters", lambda: [{
        "id": "prod", "name": "prod", "kubeconfig": "", "context": "",
    }])
    target = {"cluster_name": "prod", "namespace": "orders", "pod_name": "orders-1", "container_name": "app"}
    with task_center.governed_agent_execution():
        with proactive_execution_authority(session["id"], session["user_id"], database=db):
            actor = task_center._execution_user(session["user_id"], task=_task())
            cluster = task_center._get_cluster_config("prod", actor, target=target, task=_task())
            assert cluster["name"] == "prod"
            with pytest.raises(PermissionError):
                task_center._get_cluster_config("prod", actor, target={**target, "pod_name": "orders-2"}, task=_task())
    assert db.fetch_one("SELECT COUNT(*) AS count FROM user_clusters WHERE user_id = ?", (session["user_id"],))["count"] == 0


def test_proactive_service_scope_accepts_only_resolver_bound_pod(monkeypatch):
    scope = DiagnosisScope(
        scope_type="service", cluster_name="prod", namespace="orders",
        service_name="orders", container_name="app",
    )
    session = _session(scope=scope)
    monkeypatch.setattr(task_center, "_resolve_service_pod_target", lambda target, runner: {
        **target, "pod_name": "orders-1",
        "resolved_from_service": True, "resolved_service_name": "orders",
    })
    monkeypatch.setattr(task_center, "_get_cluster_config", lambda *args, **kwargs: {"kubeconfig": "", "context": ""})
    stable = {"cluster_name": "prod", "namespace": "orders", "service_name": "orders", "container_name": "app"}
    with task_center.governed_agent_execution():
        with proactive_execution_authority(session["id"], session["user_id"], database=db):
            resolved = task_center._resolve_pod_target_for_user(stable, session["user_id"], task=_task())
            assert resolved["pod_name"] == "orders-1"
            assert resolved["service_name"] == "orders"
            monkeypatch.setattr(task_center, "_resolve_service_pod_target", lambda target, runner: {
                **target, "pod_name": "unrelated-1",
            })
            with pytest.raises(PermissionError):
                task_center._resolve_pod_target_for_user(stable, session["user_id"], task=_task())


def test_proactive_authority_does_not_leak_to_worker_thread():
    session = _session()
    with task_center.governed_agent_execution():
        with proactive_execution_authority(session["id"], session["user_id"], database=db):
            with ThreadPoolExecutor(max_workers=1) as pool:
                authority = pool.submit(current_proactive_authority).result()
                with pytest.raises(ValueError, match="受治理会话绑定"):
                    pool.submit(task_center._execution_user, session["user_id"], task=_task()).result()
    assert authority is None


def test_proactive_draft_builder_runs_inside_governed_authority(monkeypatch):
    session = _session()
    observed = []
    task = _task()
    draft = {
        "name": "proactive read-only",
        "execution_mode": "pod",
        "runtime": "shell",
        "script_body": "printf governed",
        "params_json": task["params_json"],
        "target_json": task["target_json"],
        "execution_source": "inline_script",
    }

    def builder(draft, user_id=None):
        authority = current_proactive_authority()
        observed.append((task_center._GOVERNED_AGENT_EXECUTION.get(), authority.session_id if authority else None))
        return draft

    monkeypatch.setattr(task_center, "_preflight_task_definition", lambda task, user_id: {"can_run": True})
    with proactive_execution_authority(session["id"], session["user_id"], database=db):
        result = agent_runtime.agent_task_preflight_runner(draft, session["user_id"], draft_builder=builder)
    assert result == {"can_run": True}
    assert observed == [(True, session["id"])]


@pytest.mark.parametrize(("task_session_id", "can_run"), [
    ("proactive-run", True),
    ("other-session", False),
])
def test_proactive_tool_package_preflight_keeps_task_binding(
    monkeypatch, task_session_id, can_run,
):
    session = _session()
    task = _task()
    task["execution_mode"] = "pod"
    task["params_json"] = json.dumps({
        "execution_source": "tool_package",
        "tool_package_id": 1,
        "agent_context": json.loads(task["params_json"])["agent_context"],
    })
    package_id = db.insert("tool_packages", {
        "name": "governed-probe",
        "install_path": "/tmp/governed-probe",
        "launch_command": "./probe",
        "status": "active",
    })
    metadata = json.loads(task["params_json"])
    metadata["tool_package_id"] = package_id
    with task_center.governed_agent_execution():
        with proactive_execution_authority(session["id"], session["user_id"], database=db):
            resolved = task_center._resolve_authoritative_task_source(
                metadata,
                user_id=session["user_id"],
                require_digest=False,
                require_execution_adapter=False,
                task=task,
            )
    digest = resolved["source_revision_digest"]
    metadata["source_revision_digest"] = digest
    metadata["agent_context"]["session_id"] = task_session_id
    task["params_json"] = json.dumps(metadata)
    target = json.loads(task["target_json"])
    cluster_calls = []

    def cluster_config(*args, **kwargs):
        cluster_calls.append(args)
        return {"kubeconfig": "", "context": ""}

    monkeypatch.setattr(task_center, "_get_cluster_config", cluster_config)
    monkeypatch.setattr(task_center, "_tool_package_distribution_status", lambda *args: {
        "distributed": True, "status": "ready", "message": "ready",
    })

    if can_run:
        with task_center.governed_agent_execution():
            with proactive_execution_authority(session["id"], session["user_id"], database=db):
                result = task_center._preflight_task_definition(task, session["user_id"])
        assert result["can_run"] is True, result
        assert result["status"] == "ready"
        assert result["target"]["pod_name"] == target["pod_name"]
        assert len(cluster_calls) == 1
    else:
        with task_center.governed_agent_execution():
            with proactive_execution_authority(session["id"], session["user_id"], database=db):
                with pytest.raises(ValueError, match="会话绑定无效"):
                    task_center._preflight_task_definition(task, session["user_id"])
        assert cluster_calls == []


def _resolution_runner(monkeypatch):
    from backend import app_context

    monkeypatch.setattr(app_context, "load_clusters", lambda: [{
        "id": "prod", "name": "prod", "kubeconfig": "", "context": "",
    }])

    class Runner:
        def __init__(self, **kwargs):
            pass

        def _run(self, args, timeout=30):
            if "svc" in args:
                return 0, json.dumps({"spec": {"selector": {"app": "orders"}}}), ""
            if "deployment" in args:
                return 0, json.dumps({"spec": {"selector": {"matchLabels": {"app": "orders"}}}}), ""
            if "pods" in args:
                return 0, json.dumps({"items": [{
                    "metadata": {"name": "orders-1"},
                    "spec": {"containers": [{"name": "app"}]},
                    "status": {"phase": "Running", "conditions": [{"type": "Ready", "status": "True"}]},
                }]}), ""
            return 1, "", "unsupported"

    monkeypatch.setattr("backend.KubectlExecutor", Runner)


@pytest.mark.parametrize("scope_type", ["service", "workload"])
def test_proactive_scope_resolution_uses_session_authority_without_task(monkeypatch, scope_type):
    _resolution_runner(monkeypatch)
    scope = DiagnosisScope(
        scope_type=scope_type, cluster_name="prod", namespace="orders",
        service_name="orders" if scope_type == "service" else "",
        workload_kind="Deployment" if scope_type == "workload" else "",
        workload_name="orders" if scope_type == "workload" else "",
        container_name="app",
    )
    session = _session(scope=scope)
    with proactive_execution_authority(session["id"], session["user_id"], database=db):
        resolved = agent_runtime.resolve_runtime_scope_target(scope, session["user_id"])
    assert resolved["status"] == "resolved"
    assert resolved["pod_name"] == "orders-1"
    assert resolved["container_name"] == "app"
    assert resolved["label_selector"] == "app=orders"
    assert resolved[f"resolved_from_{scope_type}"] is True
    assert db.fetch_one("SELECT COUNT(*) AS count FROM user_clusters WHERE user_id = ?", (session["user_id"],))["count"] == 0


@pytest.mark.parametrize("case", ["no_authority", "worker_thread", "scope_drift", "wrong_user"])
def test_proactive_scope_resolution_rejects_unbound_authority(monkeypatch, case):
    _resolution_runner(monkeypatch)
    scope = DiagnosisScope(
        scope_type="service", cluster_name="prod", namespace="orders",
        service_name="orders", container_name="app",
    )
    session = _session(scope=scope)

    def resolve():
        requested = scope
        user_id = session["user_id"]
        if case == "scope_drift":
            requested = DiagnosisScope(scope_type="cluster", cluster_name="prod")
        if case == "wrong_user":
            user_id += 1000
        return agent_runtime.resolve_runtime_scope_target(requested, user_id)

    if case == "no_authority":
        result = resolve()
        assert result["status"] == "unresolved"
        assert "受治理会话绑定" in result["reason"]
    else:
        with proactive_execution_authority(session["id"], session["user_id"], database=db):
            if case == "worker_thread":
                with ThreadPoolExecutor(max_workers=1) as pool:
                    result = pool.submit(resolve).result()
                assert result["status"] == "unresolved"
                assert "受治理会话绑定" in result["reason"]
            else:
                with pytest.raises(PermissionError):
                    resolve()


def test_proactive_workload_execution_rechecks_authoritative_pod_membership(monkeypatch):
    _resolution_runner(monkeypatch)
    scope = DiagnosisScope(
        scope_type="workload", cluster_name="prod", namespace="orders",
        workload_kind="Deployment", workload_name="orders", container_name="app",
    )
    session = _session(scope=scope)
    target = {
        "cluster_name": "prod", "namespace": "orders", "pod_name": "orders-1",
        "workload_kind": "Deployment", "workload_name": "orders", "container_name": "app",
    }
    with task_center.governed_agent_execution():
        with proactive_execution_authority(session["id"], session["user_id"], database=db):
            resolved = task_center._resolve_pod_target_for_user(target, session["user_id"], task=_task())
            assert resolved["pod_name"] == "orders-1"
            assert resolved["resolved_from_workload"] is True
            with pytest.raises(ValueError, match="Workload"):
                task_center._resolve_pod_target_for_user(
                    {**target, "pod_name": "unrelated-1"}, session["user_id"], task=_task(),
                )
