import json
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

import api.agent as agent_api
import api.task_center as task_center
import server
from services.agent_harness.contracts import AgentEvent


def _response_parts(response):
    if isinstance(response, tuple):
        return response
    return response, 200


def _view(name):
    return getattr(task_center, name).__wrapped__


def _capability(category="quick", risk_level="low"):
    return {
        "id": "cap-thread",
        "name": "thread",
        "category": category,
        "risk_level": risk_level,
        "parameters_schema": "{}",
    }


def _connection():
    return {
        "id": "cluster/ns/pod",
        "cluster_name": "cluster",
        "namespace": "ns",
        "pod_name": "pod",
        "container_name": "app",
        "owner_user_id": 7,
        "status": "connected",
    }


def _stub_legacy_submission(monkeypatch):
    pool = MagicMock()
    pool.submit_diagnosis.return_value = {
        "ok": True,
        "cleanup": lambda: None,
        "cancel_event": None,
    }
    monkeypatch.setattr(
        "backend.core.diagnosis_executor_pool.get_diagnosis_executor_pool",
        lambda: pool,
    )
    monkeypatch.setattr(task_center, "_create_task_log_for_diagnosis", lambda **kwargs: None)


def test_immediate_diagnosis_uses_governed_action_instead_of_direct_executor(monkeypatch):
    database = MagicMock()
    database.fetch_one.side_effect = [_capability(), _connection()]
    monkeypatch.setattr(task_center, "db", database)
    monkeypatch.setattr(task_center, "current_user", SimpleNamespace(id=7, is_admin=False))
    monkeypatch.setattr(task_center.AuthorizationService, "can_access_capability", lambda *args: True)
    monkeypatch.setattr(task_center, "load_extension", lambda *args: {})
    monkeypatch.setattr(task_center.ParameterValidator, "validate", lambda *args: None)
    monkeypatch.setattr(task_center, "_ensure_connection_ready_for_capability", lambda *args: None)
    monkeypatch.setattr(task_center, "_get_active_arthas_connection", lambda *args: SimpleNamespace(http_client=object()))
    _stub_legacy_submission(monkeypatch)
    direct = MagicMock(side_effect=AssertionError("direct diagnosis executor must not run"))
    monkeypatch.setattr(task_center, "_run_diagnosis_execution", direct)
    event = AgentEvent(
        "evidence",
        {"run_id": "run-governed", "evidence_items": [{"status": "success", "summary": {}}], "artifacts": []},
        status="completed",
        run_id="run-governed",
    )
    governed = MagicMock(return_value=(event, "session-governed"))
    monkeypatch.setattr(agent_api, "execute_selected_capability", governed, raising=False)

    with server.app.test_request_context(
        "/tasks/diagnosis/execute",
        method="POST",
        json={"capability_id": "cap-thread", "connection_id": "cluster/ns/pod", "params": {}},
    ):
        response = _view("execute_diagnosis")()

    response, status_code = _response_parts(response)
    payload = json.loads(response.get_data(as_text=True))
    assert status_code == 200
    assert payload["ok"] is True
    assert payload["run_id"] == "run-governed"
    assert payload["session_id"] == "session-governed"
    assert payload["result"]["status"] == "success"
    governed.assert_called_once()
    direct.assert_not_called()


def test_immediate_medium_risk_diagnosis_requires_explicit_confirmation(monkeypatch):
    database = MagicMock()
    database.fetch_one.side_effect = [_capability(risk_level="medium"), _connection()]
    monkeypatch.setattr(task_center, "db", database)
    monkeypatch.setattr(task_center, "current_user", SimpleNamespace(id=7, is_admin=False))
    monkeypatch.setattr(task_center.AuthorizationService, "can_access_capability", lambda *args: True)
    monkeypatch.setattr(task_center, "load_extension", lambda *args: {})
    monkeypatch.setattr(task_center.ParameterValidator, "validate", lambda *args: None)
    monkeypatch.setattr(task_center, "_ensure_connection_ready_for_capability", lambda *args: None)
    monkeypatch.setattr(task_center, "_get_active_arthas_connection", lambda *args: SimpleNamespace(http_client=object()))
    _stub_legacy_submission(monkeypatch)
    direct = MagicMock(side_effect=AssertionError("direct diagnosis executor must not run"))
    monkeypatch.setattr(task_center, "_run_diagnosis_execution", direct)
    event = AgentEvent(
        "need_confirmation",
        {"risk_level": "medium", "reason_code": "confirmation_required"},
        status="waiting",
    )
    governed = MagicMock(return_value=(event, "session-governed"))
    monkeypatch.setattr(agent_api, "execute_selected_capability", governed, raising=False)

    with server.app.test_request_context(
        "/tasks/diagnosis/execute",
        method="POST",
        json={"capability_id": "cap-thread", "connection_id": "cluster/ns/pod", "params": {}},
    ):
        response = _view("execute_diagnosis")()

    response, status_code = _response_parts(response)
    payload = json.loads(response.get_data(as_text=True))
    assert status_code == 409
    assert payload["ok"] is False
    assert payload["status"] == "needs_confirmation"
    assert payload["session_id"] == "session-governed"
    assert governed.call_args.kwargs["confirmed"] is False
    direct.assert_not_called()


def test_scenario_rejects_high_risk_step_before_any_http_execution(monkeypatch):
    calls = []

    class RecordingHttpClient:
        def exec_once(self, command, timeout_ms=30000):
            calls.append(command)
            return {"state": "SUCCEEDED"}

    monkeypatch.setattr(
        "backend.core.arthas_executor.ArthasCommandExecutor.execute",
        lambda *args, **kwargs: calls.append(kwargs.get("command") or args[1]) or {"state": "SUCCEEDED"},
    )
    connection = SimpleNamespace(http_client=RecordingHttpClient())
    extension = {
        "steps": [
            {"step_order": 1, "name": "version", "command": "version"},
            {"step_order": 2, "name": "redefine", "command": "REDEFINE /tmp/Service.class"},
        ]
    }

    with pytest.raises(ValueError, match="confirmation"):
        task_center._execute_scenario(
            _capability(category="scenario", risk_level="high"),
            extension,
            {},
            connection,
        )

    assert calls == []


def _stub_governed_prerequisites(monkeypatch, *, user, risk_level="low", owner_user_id=7):
    """Drive the governed chain up to execute_selected_capability without any real DB."""
    database = MagicMock()
    database.fetch_one.side_effect = [_capability(risk_level=risk_level), _connection() | {"owner_user_id": owner_user_id}]
    monkeypatch.setattr(task_center, "db", database)
    monkeypatch.setattr(task_center, "current_user", user)
    monkeypatch.setattr(task_center.AuthorizationService, "can_access_capability", lambda *args: True)
    monkeypatch.setattr(task_center, "load_extension", lambda *args: {})
    monkeypatch.setattr(task_center.ParameterValidator, "validate", lambda *args: None)
    monkeypatch.setattr(task_center, "_ensure_connection_ready_for_capability", lambda *args: None)


def _governed_evidence_event():
    return AgentEvent(
        "evidence",
        {
            "run_id": "run-governed",
            "evidence_items": [{"status": "success", "summary": {"stdout": "ok"}, "evidence_id": "ev-1"}],
            "artifacts": [{"path": "data/profiler/out.html"}],
        },
        status="completed",
        run_id="run-governed",
    )


def test_orchestrator_adapter_delegates_to_governed_chain_not_simulated_engine(monkeypatch):
    """§8.2: the orchestrator adapter must delegate authorization → SafetyGate → one Task Center run."""
    import services.workflow_engine as workflow_engine
    import api.skills as skills

    user = SimpleNamespace(id=7, is_admin=False)
    _stub_governed_prerequisites(monkeypatch, user=user)
    monkeypatch.setattr(skills, "current_user", user)
    simulated = MagicMock(side_effect=AssertionError("simulated WorkflowEngine must not run"))
    monkeypatch.setattr(workflow_engine, "get_workflow_engine", simulated)
    monkeypatch.setattr(skills, "get_workflow_engine", simulated)
    governed = MagicMock(return_value=(_governed_evidence_event(), "session-governed"))
    monkeypatch.setattr(agent_api, "execute_selected_capability", governed, raising=False)

    with server.app.test_request_context(
        "/skills/orchestrator/execute",
        method="POST",
        json={"capability_id": "cap-thread", "connection_id": "cluster/ns/pod", "params": {}},
    ):
        response = skills.execute_skill.__wrapped__()

    response, status_code = _response_parts(response)
    payload = json.loads(response.get_data(as_text=True))
    assert status_code == 200
    assert payload["ok"] is True
    assert payload["run_id"] == "run-governed"
    assert payload["status"] == "success"
    assert payload["evidence_refs"] == ["ev-1"]
    assert payload["artifacts"] == [{"path": "data/profiler/out.html"}]
    governed.assert_called_once()
    assert governed.call_args.kwargs["confirmed"] is False
    simulated.assert_not_called()


def test_orchestrator_adapter_surfaces_confirmation_requirement_instead_of_fake_success(monkeypatch):
    """A medium-risk capability must surface needs_confirmation, never a fabricated run_id."""
    import api.skills as skills

    user = SimpleNamespace(id=7, is_admin=False)
    _stub_governed_prerequisites(monkeypatch, user=user, risk_level="medium")
    monkeypatch.setattr(skills, "current_user", user)
    monkeypatch.setattr(skills, "get_workflow_engine", MagicMock(side_effect=AssertionError("must not run")))
    event = AgentEvent("need_confirmation", {"risk_level": "medium", "reason_code": "confirmation_required"}, status="waiting")
    monkeypatch.setattr(agent_api, "execute_selected_capability", MagicMock(return_value=(event, "session-governed")), raising=False)

    with server.app.test_request_context(
        "/skills/orchestrator/execute",
        method="POST",
        json={"capability_id": "cap-thread", "connection_id": "cluster/ns/pod", "params": {}},
    ):
        response = skills.execute_skill.__wrapped__()

    response, status_code = _response_parts(response)
    payload = json.loads(response.get_data(as_text=True))
    assert status_code == 409
    assert payload["ok"] is False
    assert payload["status"] == "needs_confirmation"
    assert "run_id" not in payload


def test_agent_tool_gateway_capability_execution_resolves_user_and_delegates(monkeypatch):
    """MCP token path: the gateway must resolve a real User from context['user_id'] and delegate."""
    from services.agent_tool_gateway import AgentToolGateway

    gateway = AgentToolGateway()
    resolved_user = SimpleNamespace(id=7, is_admin=False)
    monkeypatch.setattr("services.user_service.UserService.get_by_id", lambda user_id: resolved_user if user_id == 7 else None)
    _stub_governed_prerequisites(monkeypatch, user=resolved_user)
    import services.workflow_engine as workflow_engine
    monkeypatch.setattr(workflow_engine, "get_workflow_engine", MagicMock(side_effect=AssertionError("must not run")))
    governed = MagicMock(return_value=(_governed_evidence_event(), "session-governed"))
    monkeypatch.setattr(agent_api, "execute_selected_capability", governed, raising=False)

    outcome = gateway.execute_tool(
        "execute_capability",
        {"capability_id": "cap-thread", "params": {}},
        user_id=7,
        context={"connection_id": "cluster/ns/pod"},
    )

    assert outcome["success"] is True
    assert outcome["result"]["run_id"] == "run-governed"
    assert outcome["result"]["status"] == "success"
    governed.assert_called_once()
    assert governed.call_args.args[3] == 7
    assert governed.call_args.kwargs["confirmed"] is False


def test_agent_tool_gateway_rejects_unknown_user_before_any_execution(monkeypatch):
    """No User row means no identity: refuse before the governed chain or any executor runs."""
    from services.agent_tool_gateway import AgentToolGateway

    gateway = AgentToolGateway()
    monkeypatch.setattr("services.user_service.UserService.get_by_id", lambda user_id: None)
    governed = MagicMock(side_effect=AssertionError("governed chain must not run without an identity"))
    monkeypatch.setattr(agent_api, "execute_selected_capability", governed, raising=False)

    outcome = gateway.execute_tool(
        "execute_capability",
        {"capability_id": "cap-thread", "params": {}},
        user_id=999,
        context={"connection_id": "cluster/ns/pod"},
    )

    assert outcome["success"] is False
    assert "identity" in outcome["error"]
    governed.assert_not_called()


def _toolbox_entry(risk_level="low"):
    return {
        "id": 5,
        "name": "thread",
        "category": "quick",
        "level": 1,
        "risk_level": risk_level,
        "arthas_command": "thread -n 3",
        "parameters_schema": "[]",
        "steps_json": None,
        "handler": None,
    }


def _call_toolbox_execute(monkeypatch, *, body, event=None):
    """POST /api/toolbox/capabilities/5/execute with every raw execution path trapped."""
    import api.toolbox as toolbox
    import backend.core.arthas_executor as arthas_executor

    toolbox_db = MagicMock()
    toolbox_db.fetch_one.return_value = _toolbox_entry()
    monkeypatch.setattr(toolbox, "db", toolbox_db)
    monkeypatch.setattr(toolbox, "current_user", SimpleNamespace(id=7, is_admin=False))
    _stub_governed_prerequisites(monkeypatch, user=SimpleNamespace(id=7, is_admin=False))
    execute = MagicMock(side_effect=AssertionError("raw Arthas executor must not run"))
    monkeypatch.setattr(arthas_executor.ArthasCommandExecutor, "execute", execute)
    monkeypatch.setattr(arthas_executor.ArthasCommandExecutor, "execute_async", execute)
    evidence = AgentEvent(
        "evidence",
        {
            "run_id": "run-toolbox",
            "evidence_items": [{"status": "success", "summary": {"stdout": "ok"}, "evidence_id": "ev-toolbox"}],
            "artifacts": [],
        },
        status="completed",
        run_id="run-toolbox",
    )
    governed = MagicMock(return_value=(event or evidence, "session-toolbox"))
    monkeypatch.setattr(agent_api, "execute_selected_capability", governed, raising=False)

    with server.app.test_request_context(
        "/api/toolbox/capabilities/5/execute", method="POST", json=body,
    ):
        response = getattr(toolbox, "execute_capability").__wrapped__(5)

    response, status_code = _response_parts(response)
    return json.loads(response.get_data(as_text=True)), status_code, governed, execute


def test_toolbox_execute_delegates_to_governed_chain_and_keeps_result_envelope(monkeypatch):
    payload, status_code, governed, execute = _call_toolbox_execute(
        monkeypatch,
        body={"connection_id": "cluster/ns/pod", "params": {}, "confirmed": True},
    )

    assert status_code == 200
    assert payload["ok"] is True
    assert payload["result"]["run_id"] == "run-toolbox"
    assert payload["result"]["evidence_refs"] == ["ev-toolbox"]
    assert payload["result"]["session_id"] == "session-toolbox"
    assert "error" not in payload
    governed.assert_called_once()
    assert governed.call_args.args[0]["id"] == "cap-thread"
    assert governed.call_args.args[1]["id"] == "cluster/ns/pod"
    assert governed.call_args.args[3] == 7
    assert governed.call_args.kwargs["confirmed"] is False
    execute.assert_not_called()


def test_toolbox_execute_client_confirmed_flag_cannot_authorize_high_risk(monkeypatch):
    """A client-supplied ``confirmed`` must never satisfy SafetyGate for a high-risk capability."""
    need = AgentEvent(
        "need_confirmation",
        {"risk_level": "high", "reason_code": "confirmation_required"},
        status="waiting",
        action_id="action-high",
    )
    payload, status_code, governed, execute = _call_toolbox_execute(
        monkeypatch,
        body={"connection_id": "cluster/ns/pod", "params": {}, "confirmed": True},
        event=need,
    )

    assert status_code == 409
    assert payload["ok"] is False
    assert payload["status"] == "needs_confirmation"
    assert payload["require_confirm"] is True
    assert payload["action_id"] == "action-high"
    assert "run_id" not in payload
    assert governed.call_args.kwargs["confirmed"] is False
    execute.assert_not_called()
