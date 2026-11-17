from types import SimpleNamespace

import pytest
from flask import Flask

from api import agent as agent_module
from backend.config import Config
from models import db as db_module
from models.db import Database
from services.agent_harness.contracts import DiagnosisPlan, PlanStep, ServiceKey
from services.agent_harness.capability_registry import CapabilityRegistry
from services.agent_harness.contracts import DiagnosisScope
from services.agent_harness.session_store import AgentSessionStore
from services.agent_harness import task_center_bridge as bridge_module


REVISION_A = "a" * 64


def _response_status(response):
    return response[1] if isinstance(response, tuple) else response.status_code


def _response_json(response):
    return response[0].get_json() if isinstance(response, tuple) else response.get_json()


@pytest.fixture
def agent_store(tmp_path, monkeypatch):
    original_db_file = Config.DB_FILE
    Config.DB_FILE = str(tmp_path / "agent-task-center.db")
    Database._instance = None
    db_module._db_instance = None
    database = Database()
    database.initialize()
    for user_id in (8101, 8102):
        database.execute(
            "INSERT INTO users (id, username, password_hash, role, status) VALUES (?, ?, ?, ?, ?)",
            (user_id, f"agent-task-user-{user_id}", "hash", "user", "active"),
        )
    store = AgentSessionStore(database=database)
    monkeypatch.setattr(agent_module, "get_agent_session_store", lambda database=None: store)
    yield store
    Database._instance = None
    db_module._db_instance = None
    Config.DB_FILE = original_db_file


def _create_session(store, user_id=8101):
    session = store.create_session(
        user_id,
        ServiceKey(
            service_name="order-service",
            cluster_name="prod",
            namespace="order",
        ),
        "order-service CPU 又高了",
        {
            "service_name": "order-service",
            "cluster_name": "prod",
            "namespace": "order",
        },
    )
    return store, session


def _persist_action(store, session, action_id="action-1"):
    plan = DiagnosisPlan(
        plan_id="plan-compat",
        session_id=session["session_id"],
        scope_key=DiagnosisScope.from_dict(session["scope"]).stable_key(),
        version=1,
        status="active",
        steps=[
            PlanStep(
                action_id=action_id,
                plan_step_id="step-compat",
                hypothesis_id="h1",
                role_key="api-role",
                execution_source="tool_package",
                source_id="12",
                params={"namespace": "order"},
                risk_level="low",
                requires_confirmation=False,
                evidence_expectation=("task_run",),
                timeout_seconds=60,
                display={"name": "k8s scan"},
            )
        ],
    )
    store.append_event(
        session["session_id"],
        agent_module.AgentEvent("plan", {"plan": plan.to_dict()}, status="completed"),
        user_id=session["user_id"],
    )


class _ResolvedScope:
    def resolve(self, scope, user_id):
        refreshed = DiagnosisScope.from_dict(scope.to_dict())
        refreshed.runtime_target = {
            "status": "resolved",
            "pod_name": "order-abc",
            "connection_id": "conn-order",
        }
        return refreshed


def _install_registry(monkeypatch):
    role = SimpleNamespace(
        role_key="api-role",
        status="published",
        skill_refs=(),
        mcp_tool_refs=(),
        tool_refs=("tool_package:12",),
        supported_scope_types=("service",),
        supports_scope=lambda scope_type: scope_type == "service",
    )
    registry = CapabilityRegistry(
        scope_resolver=_ResolvedScope(),
        authorization_checker=lambda scope, user_id: (True, ""),
        task_center_provider=lambda user_id: [
            {
                "source": "tool_package",
                "id": 12,
                "name": "k8s_scan-v2.0.3",
                "reference_id": "tool.k8s-scan",
                "status": "active",
                "risk_level": "low",
                "parameters_schema": {
                    "type": "object",
                    "properties": {"namespace": {"type": "string"}},
                    "required": ["namespace"],
                    "additionalProperties": False,
                },
                "requires_distribution": True,
                "distributed": True,
                "source_revision_digest": REVISION_A,
            }
        ],
        skill_provider=lambda user_id: [],
        mcp_registration_provider=lambda user_id: [],
        platform_tool_provider=lambda user_id: [],
        role_registry=SimpleNamespace(
            get_published=lambda role_key: role if role_key == role.role_key else None,
        ),
    )
    monkeypatch.setattr(bridge_module, "get_default_capability_registry", lambda: registry)
    monkeypatch.setattr(agent_module, "get_default_capability_registry", lambda: registry)


def test_agent_execute_endpoint_returns_need_action_when_preflight_fails(monkeypatch, agent_store):
    app = Flask(__name__)
    store, session = _create_session(agent_store, 8101)
    _persist_action(store, session)
    execution_calls = []
    _install_registry(monkeypatch)

    monkeypatch.setattr(agent_module, "current_user", SimpleNamespace(id=8101))
    monkeypatch.setattr(
        agent_module,
        "_agent_task_preflight_runner",
        lambda draft, user_id: {
            "can_run": False,
            "status": "missing_distribution",
            "message": "工具包尚未分发到目标 Pod",
        },
    )
    monkeypatch.setattr(
        agent_module,
        "_agent_task_execution_runner",
        lambda draft, user_id, mode: execution_calls.append((draft, user_id, mode)),
    )

    with app.test_request_context(
        f"/api/agent/sessions/{session['session_id']}/execute",
        method="POST",
        json={"action_id": "action-1", "confirmed": True},
    ):
        response = agent_module.execute_agent_session_action.__wrapped__(session["session_id"])
        data = response.get_json()

    assert response.status_code == 200
    assert data["success"] is True
    assert data["event"]["type"] == "need_action"
    assert data["event"]["payload"]["preflight"]["status"] == "missing_distribution"
    assert execution_calls == []

    events = store.list_events(session["session_id"])
    assert events[-1]["type"] == "need_action"


def test_agent_execute_endpoint_returns_evidence_with_real_run_id(monkeypatch, agent_store):
    app = Flask(__name__)
    store, session = _create_session(agent_store, 8102)
    _persist_action(store, session)
    _install_registry(monkeypatch)

    monkeypatch.setattr(agent_module, "current_user", SimpleNamespace(id=8102))
    monkeypatch.setattr(
        agent_module,
        "_agent_task_preflight_runner",
        lambda draft, user_id: {"can_run": True, "status": "ready"},
    )
    monkeypatch.setattr(
        agent_module,
        "_agent_task_execution_runner",
        lambda draft, user_id, mode: {
            "id": "run-agent-001",
            "user_id": user_id,
            "status": "success",
            "started_at": "2026-07-19T02:00:00Z",
            "finished_at": "2026-07-19T02:00:02Z",
            "result_json": {
                "artifacts": [
                    {"id": "a1", "name": "report.html"},
                ],
            },
        },
    )

    with app.test_request_context(
        f"/api/agent/sessions/{session['session_id']}/execute",
        method="POST",
        json={"action_id": "action-1", "confirmed": False},
    ):
        response = agent_module.execute_agent_session_action.__wrapped__(session["session_id"])
        data = response.get_json()

    assert response.status_code == 200
    assert data["success"] is True
    assert data["run_id"] == "run-agent-001"
    assert data["artifacts"][0]["name"] == "report.html"
    assert data["event"]["type"] == "evidence"
    assert data["event"]["payload"]["evidence"]["run_id"] == "run-agent-001"

    events = store.list_events(session["session_id"])
    assert [event["type"] for event in events][-2:] == ["tool_start", "evidence"]


@pytest.mark.parametrize(
    "field",
    [
        "duration",
        "event",
        "target",
        "connection_id",
        "registration_id",
        "tool_name",
        "token",
    ],
)
def test_agent_execute_endpoint_rejects_client_action_field_overrides(field):
    app = Flask(__name__)

    with app.test_request_context(
        "/api/agent/sessions/session-1/execute",
        method="POST",
        json={"action_id": "persisted-action", field: "forged"},
    ):
        response = agent_module.execute_agent_session_action.__wrapped__("session-1")

    assert _response_status(response) == 400
    assert _response_json(response)["success"] is False


@pytest.mark.parametrize(
    "field",
    [
        "duration",
        "event",
        "target",
        "connection_id",
        "registration_id",
        "tool_name",
        "token",
    ],
)
def test_agent_confirm_endpoint_rejects_client_action_field_overrides(field):
    app = Flask(__name__)

    with app.test_request_context(
        "/api/agent/sessions/session-1/actions/persisted-action/confirm",
        method="POST",
        json={field: "forged"},
    ):
        response = agent_module.confirm_agent_session_action.__wrapped__(
            "session-1",
            "persisted-action",
        )

    assert _response_status(response) == 400
    assert _response_json(response)["success"] is False
