import json
from types import SimpleNamespace

import pytest

from services.agent_harness.capability_registry import CapabilityRegistry
from services.agent_harness.contracts import DiagnosisScope
from services.agent_harness.evidence_collector import EvidenceCollector
from services.agent_harness.safety_gate import SafetyDecision, SafetyGate
from services.agent_harness.task_center_bridge import AgentTaskCenterBridge


REVISION_A = "a" * 64


class _ResolvedScope:
    def resolve(self, scope, user_id):
        refreshed = DiagnosisScope.from_dict(scope.to_dict())
        refreshed.runtime_target = {
            "status": "resolved",
            "pod_name": "order-abc",
            "connection_id": "conn-order",
        }
        return refreshed


def _scope():
    return DiagnosisScope(
        scope_type="service",
        cluster_name="prod",
        namespace="order",
        service_name="order-service",
    )


def _bridge_fixture(
    *,
    preflight_runner=None,
    execution_runner=None,
    risk_level="low",
    requires_distribution=False,
    parameters_schema=None,
):
    role = SimpleNamespace(
        role_key="bridge-role",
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
                "risk_level": risk_level,
                "parameters_schema": parameters_schema or {},
                "requires_distribution": requires_distribution,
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

    def safety_preflight(option, action, scope, user_id, canonical_draft):
        if preflight_runner is None:
            return {"can_run": True, "status": "ready"}
        return preflight_runner(canonical_draft, user_id)

    option = registry.list_available(_scope(), role, user_id=7)[0]
    wrapped_execution_runner = None
    if execution_runner is not None:
        def wrapped_execution_runner(draft, user_id, mode):
            result = execution_runner(draft, user_id, mode)
            if isinstance(result, dict) and (result.get("id") or result.get("run_id")):
                result = dict(result)
                result.setdefault("user_id", user_id)
                result.setdefault("started_at", "2026-07-19T02:00:00Z")
                result.setdefault("finished_at", "2026-07-19T02:00:02Z")
                result.setdefault("result_json", {})
            return result
    bridge = AgentTaskCenterBridge(
        capability_registry=registry,
        safety_gate=SafetyGate(registry, preflight_runner=safety_preflight),
        execution_runner=wrapped_execution_runner,
    )
    return bridge, option


def test_agent_tool_package_action_uses_task_center_option_contract():
    preflight_drafts = []
    execution_drafts = []
    bridge, option = _bridge_fixture(
        parameters_schema={
            "type": "object",
            "properties": {"namespace": {"type": "string"}},
        },
        preflight_runner=lambda draft, user_id: preflight_drafts.append(draft)
        or {"can_run": True, "status": "ready"},
        execution_runner=lambda draft, user_id, mode: execution_drafts.append(draft)
        or {"id": "run-contract", "status": "success"},
    )

    action = bridge.build_task_action(
        {
            "step_id": "s1",
            "plan_step_id": "s1",
            "session_id": "session-1",
            "plan_id": "plan-1",
            "action_id": "action-1",
            "hypothesis_id": "h1",
            "role_key": "bridge-role",
            "risk_level": "low",
            "requires_confirmation": False,
            "params": {"namespace": "prod"},
        },
        option,
        _scope().to_dict(),
    )

    assert action["execution_source"] == "tool_package"
    assert action["source_id"] == "12"
    assert action["requires_preflight"] is True
    assert action["parameters_schema"]["properties"]["namespace"]["type"] == "string"
    assert "task_definition_draft" not in action

    event = bridge.execute_task_action(action, user_id=7)

    assert event.event_type == "evidence"
    assert preflight_drafts == execution_drafts
    draft = execution_drafts[0]
    params = json.loads(draft["params_json"])
    target = json.loads(draft["target_json"])
    assert params["execution_source"] == "tool_package"
    assert params["tool_package_id"] == "12"
    assert params["tool_params"] == {"namespace": "prod"}
    assert params["source_snapshot"]["name"] == "k8s_scan-v2.0.3"
    assert target["service_name"] == "order-service"


def test_agent_action_preserves_standard_plan_step_contract_fields():
    execution_drafts = []
    bridge, option = _bridge_fixture(
        requires_distribution=True,
        execution_runner=lambda draft, user_id, mode: execution_drafts.append(draft)
        or {"id": "run-fields", "status": "success"},
    )

    action = bridge.build_task_action(
        {
            "plan_step_id": "step-cpu-snapshot",
            "plan_id": "plan-1",
            "action_id": "action-k8s-scan",
            "session_id": "session-1",
            "hypothesis_id": "h-cpu",
            "role_key": "bridge-role",
            "risk_level": "medium",
            "timeout_seconds": 300,
            "evidence_expectation": ["task_run", "file_artifact"],
            "params": {"namespace": "prod"},
        },
        option,
        _scope().to_dict(),
    )

    assert action["step_id"] == "step-cpu-snapshot"
    assert action["action_id"] == "action-k8s-scan"
    assert action["timeout_seconds"] == 300
    assert action["evidence_expectation"] == ["task_run", "file_artifact"]

    event = bridge.execute_task_action(action, user_id=7)
    assert event.event_type == "evidence"
    draft_params = json.loads(execution_drafts[0]["params_json"])
    assert draft_params["timeout_seconds"] == 300
    assert draft_params["evidence_expectation"] == []
    assert draft_params["source_snapshot"]["requires_distribution"] is True


def test_agent_task_action_blocks_execution_when_preflight_fails():
    calls = []
    bridge, option = _bridge_fixture(
        preflight_runner=lambda draft, user_id: {
            "can_run": False,
            "status": "missing",
            "message": "工具包尚未分发到目标 Pod",
        },
        execution_runner=lambda draft, user_id, mode: calls.append((draft, user_id, mode)),
    )
    action = bridge.build_task_action(
        {
            "step_id": "s1",
            "plan_step_id": "s1",
            "session_id": "session-1",
            "plan_id": "plan-1",
            "action_id": "action-1",
            "hypothesis_id": "h1",
            "role_key": "bridge-role",
        },
        option,
        _scope().to_dict(),
    )

    event = bridge.execute_task_action(action, user_id=7)

    assert calls == []
    assert event.event_type == "need_action"
    assert event.payload["preflight"]["status"] == "missing"
    assert event.payload["action"]["execution_source"] == "tool_package"


def test_agent_need_action_carries_toolbox_distribution_retry_context():
    bridge, option = _bridge_fixture(
        preflight_runner=lambda draft, user_id: {
            "can_run": False,
            "status": "missing_distribution",
            "message": "工具包尚未分发到目标 Pod",
            "tool_package_id": 12,
            "install_path": "/tmp/diagnostic-tools/k8s_scan/k8s_scan-v2.0.3-linux.tar.gz",
            "resolved_target": {
                "cluster_name": "prod",
                "namespace": "order",
                "pod_name": "order-abc",
                "container_name": "app",
            },
        },
        execution_runner=lambda draft, user_id, mode: {"id": "should-not-run"},
        requires_distribution=True,
    )
    action = bridge.build_task_action(
        {
            "plan_step_id": "step-cpu-snapshot",
            "action_id": "action-k8s-scan",
            "role_key": "bridge-role",
        },
        option,
        _scope().to_dict(),
    )

    event = bridge.execute_task_action(action, user_id=7)

    assert event.event_type == "need_action"
    assert event.payload["action_required"]["type"] == "toolbox_distribution"
    retry_context = event.payload["retry_context"]
    assert retry_context["plan_step_id"] == "step-cpu-snapshot"
    assert retry_context["action_id"] == "action-k8s-scan"
    assert retry_context["package_id"] == 12
    assert retry_context["cluster_name"] == "prod"
    assert retry_context["namespace"] == "order"
    assert retry_context["pod_name"] == "order-abc"
    assert retry_context["container_name"] == "app"
    assert retry_context["install_path"] == "/tmp/diagnostic-tools/k8s_scan/k8s_scan-v2.0.3-linux.tar.gz"


def test_agent_task_action_returns_evidence_with_run_id_after_task_center_execution():
    bridge, option = _bridge_fixture(
        preflight_runner=lambda draft, user_id: {"can_run": True, "status": "ready"},
        execution_runner=lambda draft, user_id, mode: {
            "id": "run-agent-001",
            "status": "success",
            "result_json": {"artifacts": [{"id": "a1", "name": "report.html"}]},
        },
    )
    action = bridge.build_task_action(
        {
            "step_id": "s1",
            "plan_step_id": "s1",
            "session_id": "session-1",
            "plan_id": "plan-1",
            "action_id": "action-1",
            "hypothesis_id": "h1",
            "role_key": "bridge-role",
        },
        option,
        _scope().to_dict(),
    )

    event = bridge.execute_task_action(action, user_id=7)

    assert event.event_type == "evidence"
    assert event.payload["run_id"] == "run-agent-001"
    assert event.payload["execution_source"] == "tool_package"
    assert event.payload["evidence"]["run_id"] == "run-agent-001"
    assert event.payload["evidence"]["step_id"] == "s1"


def test_agent_evidence_event_carries_task_log_artifacts_and_report_context():
    bridge, option = _bridge_fixture(
        preflight_runner=lambda draft, user_id: {"can_run": True, "status": "ready"},
        execution_runner=lambda draft, user_id, mode: {
            "id": "run-agent-002",
            "task_id": 44,
            "status": "success",
            "log_path": "data/task_runs/run-agent-002/run.log",
            "result_json": {
                "summary": "k8s_scan 巡检完成",
                "artifacts": [{"id": "a1", "name": "report.html"}],
            },
        },
    )
    action = bridge.build_task_action(
        {
            "plan_step_id": "step-cpu-snapshot",
            "plan_id": "plan-1",
            "hypothesis_id": "hyp-cpu",
            "action_id": "action-k8s-scan",
            "session_id": "session-1",
            "role_key": "bridge-role",
        },
        option,
        _scope().to_dict(),
    )

    event = bridge.execute_task_action(action, user_id=7)

    assert event.event_type == "evidence"
    assert event.payload["run_id"] == "run-agent-002"
    assert event.payload["task_id"] == 44
    assert event.payload["log_path"] == "data/task_runs/run-agent-002/run.log"
    assert event.payload["summary"] == "k8s_scan 巡检完成"
    assert event.payload["hypothesis_id"] == "hyp-cpu"
    assert event.payload["action_id"] == "action-k8s-scan"
    assert event.payload["artifacts"][0]["name"] == "report.html"
    assert event.payload["evidence"]["run_id"] == "run-agent-002"
    assert event.payload["evidence"]["hypothesis_id"] == "hyp-cpu"


def test_cpu_profile_artifact_refs_keep_only_controlled_artifact_metadata():
    artifact_path = "data/profiler/run-agent-003/arthas-profiler-orders-20260725010101.html"
    bridge, option = _bridge_fixture(
        preflight_runner=lambda draft, user_id: {"can_run": True, "status": "ready"},
        execution_runner=lambda draft, user_id, mode: {
            "id": "run-agent-003",
            "status": "success",
            "started_at": "2026-07-25T01:00:00Z",
            "finished_at": "2026-07-25T01:00:30Z",
            "result_json": {
                "artifact_refs": [
                    {
                        "path": artifact_path,
                        "artifact_type": "profiler_artifact",
                        "format": "html",
                        "connection_id": "conn-private",
                        "raw_stdout": "secret profiler output",
                        "absolute_path": "C:/private/profile.html",
                    }
                ]
            },
        },
    )
    action = bridge.build_task_action(
        {
            "plan_step_id": "cpu.profiler",
            "plan_id": "plan-1",
            "hypothesis_id": "hyp-cpu",
            "action_id": "action-profiler-cpu",
            "session_id": "session-1",
            "role_key": "bridge-role",
        },
        option,
        _scope().to_dict(),
    )

    event = bridge.execute_task_action(action, user_id=7)

    artifact_ref = event.payload["evidence"]["attributes"]["artifact_refs"][0]
    assert artifact_ref == {
        "artifact_id": "artifact-1",
        "path": artifact_path,
        "type": "profiler_artifact",
        "format": "html",
    }
    assert event.payload["artifacts"][0] == {
        "artifact_id": "artifact-1",
        "path": artifact_path,
        "type": "profiler_artifact",
        "format": "html",
        "evidence_type": "profiler_artifact",
    }


def test_bridge_rejects_client_drafts_and_executes_only_authoritative_canonical_draft():
    execution_drafts = []
    bridge, _ = _bridge_fixture(
        execution_runner=lambda draft, user_id, mode: execution_drafts.append(draft)
        or {"id": "run-canonical", "status": "success"},
    )
    spoofed_option = {
        "source": "tool_package",
        "source_id": "12",
        "name": "client-spoofed-name",
        "risk_level": "low",
        "source_snapshot": {
            "name": "client-spoofed-name",
            "script_body": "echo client-payload",
        },
    }
    action = bridge.build_task_action(
        {
            "step_id": "s-canonical",
            "plan_step_id": "s-canonical",
            "action_id": "a-canonical",
            "session_id": "session-1",
            "plan_id": "plan-1",
            "hypothesis_id": "h-canonical",
            "role_key": "bridge-role",
            "params": {"namespace": "prod"},
        },
        spoofed_option,
        _scope().to_dict(),
    )

    assert "task_definition_draft" not in action
    evidence = bridge.execute_task_action(action, user_id=7)

    assert evidence.event_type == "evidence"
    assert len(execution_drafts) == 1
    draft = execution_drafts[0]
    params = json.loads(draft["params_json"])
    assert draft["execution_source"] == "tool_package"
    assert params["execution_source"] == "tool_package"
    assert params["tool_package_id"] == "12"
    assert params["source_snapshot"]["name"] == "k8s_scan-v2.0.3"
    assert "client-spoofed-name" not in json.dumps(draft)
    assert "client-payload" not in json.dumps(draft)

    tampered = {
        **action,
        "task_definition_draft": {
            "execution_source": "script_template",
            "params_json": json.dumps({"execution_source": "script_template"}),
        },
    }
    denied = bridge.execute_task_action(tampered, user_id=7)
    assert denied.event_type == "deny"
    assert denied.payload["reason_code"] == "client_draft_forbidden"
    assert len(execution_drafts) == 1


def test_bridge_maps_failed_and_cancelled_runs_to_real_event_status():
    for run_status in ("failed", "cancelled"):
        bridge, option = _bridge_fixture(
            execution_runner=lambda draft, user_id, mode, run_status=run_status: {
                "id": f"run-{run_status}",
                "user_id": 7,
                "status": run_status,
                "started_at": "2026-07-19T02:00:00Z",
                "finished_at": "2026-07-19T02:00:02Z",
            },
        )
        action = bridge.build_task_action(
            {
                "session_id": "session-1",
                "plan_id": "plan-1",
                "action_id": "action-1",
                "plan_step_id": "step-1",
                "hypothesis_id": "h1",
                "role_key": "bridge-role",
            },
            option,
            _scope().to_dict(),
        )

        event = bridge.execute_task_action(action, user_id=7)

        assert event.event_type == "evidence"
        assert event.status == run_status
        assert event.payload["status"] == run_status
        assert event.payload["evidence"]["status"] == run_status


@pytest.mark.parametrize("run_status", ["success", "failed"])
def test_confirmed_risk_action_strips_confirmation_token_before_evidence_collection(run_status):
    class CapturingEvidenceCollector(EvidenceCollector):
        def __init__(self):
            super().__init__()
            self.action_context = None

        def from_task_run(self, run_record, action, scope, **kwargs):
            self.action_context = dict(action)
            return super().from_task_run(run_record, action, scope, **kwargs)

    bridge, option = _bridge_fixture(
        execution_runner=lambda draft, user_id, mode: {
            "id": f"run-{run_status}",
            "user_id": user_id,
            "status": run_status,
            "started_at": "2026-07-19T02:00:00Z",
            "finished_at": "2026-07-19T02:00:02Z",
            "result_json": {},
        },
    )
    collector = CapturingEvidenceCollector()
    bridge._evidence_collector = collector
    action = bridge.build_task_action(
        {
            "plan_step_id": "step-confirmed",
            "plan_id": "plan-1",
            "action_id": "action-confirmed",
            "session_id": "session-1",
            "hypothesis_id": "h1",
            "role_key": "bridge-role",
        },
        option,
        _scope().to_dict(),
    )
    action["confirmation"] = {"token": "opaque-confirmation-token"}
    decision = SafetyDecision(
        status="allow",
        reason_code="confirmed",
        message="confirmed",
        risk_level="high",
        canonical_draft={"execution_source": "tool_package", "params_json": "{}", "target_json": "{}"},
        canonical_draft_hash="hash",
    )

    event = bridge.execute_task_action(action, user_id=7, decision=decision)

    assert event.payload["evidence"]["status"] == ("success" if run_status == "success" else "failed")
    assert "confirmation" not in collector.action_context
    assert "opaque-confirmation-token" not in json.dumps(event.to_dict())


# --- Defect C: the real Arthas MCP output only lived in execution.log, so roles saw
# "Task Center run X finished" instead of the top thread / heap / GC facts. ---

_THREAD_TOP_STDOUT = (
    '{"command": "thread -n 10", "results": [{"type": "thread", "busyThreads": ['
    '{"name": "arthas-command-execute", "cpu": 0.96, "stackTrace": [{"className": "sun.management.ThreadImpl", "methodName": "dumpThreads0", "lineNumber": -2}]},'
    '{"name": "http-nio-8080-exec-3", "cpu": 41.7, "stackTrace": [{"className": "com.seeyon.ctp.affair.manager.AffairManagerImpl", "methodName": "getAffairs", "lineNumber": 212}]}'
    ']}]}'
)


def _mcp_bridge_fixture(tmp_path, *, execution_runner):
    role = SimpleNamespace(
        role_key="cpu-role",
        status="published",
        skill_refs=(),
        tool_refs=(),
        mcp_tool_refs=("mcp_tool:thread_top",),
        supported_scope_types=("service",),
        supports_scope=lambda scope_type: scope_type == "service",
    )
    registry = CapabilityRegistry(
        scope_resolver=_ResolvedScope(),
        authorization_checker=lambda scope, user_id: (True, ""),
        task_center_provider=lambda user_id: [],
        skill_provider=lambda user_id: [],
        mcp_registration_provider=lambda user_id: [
            {
                "id": 1,
                "user_id": 7,
                "is_active": True,
                "connected": True,
                "name": "arthas-mcp",
                "scope_type": _scope().scope_type,
                "scope_json": json.dumps(_scope().to_dict()),
                "allowed_tools_json": json.dumps(["thread_top"]),
                "tools": [
                    {
                        "name": "thread_top",
                        "inputSchema": {"type": "object"},
                        "source_revision_digest": REVISION_A,
                        "evidence_expectation": ["mcp_result"],
                    }
                ],
            }
        ],
        platform_tool_provider=lambda user_id: [],
        role_registry=SimpleNamespace(
            get_published=lambda role_key: role if role_key == role.role_key else None,
        ),
    )

    def wrapped(draft, user_id, mode):
        result = dict(execution_runner(draft, user_id, mode))
        result.setdefault("user_id", user_id)
        result.setdefault("started_at", "2026-07-19T02:00:00Z")
        result.setdefault("finished_at", "2026-07-19T02:00:02Z")
        return result

    bridge = AgentTaskCenterBridge(
        capability_registry=registry,
        safety_gate=SafetyGate(registry, preflight_runner=lambda *a, **k: {"can_run": True, "status": "ready"}),
        execution_runner=wrapped,
        run_log_root=tmp_path / "task-logs",
    )
    return bridge, registry.list_available(_scope(), role, user_id=7)[0]


def _cpu_action(bridge, option, plan_step_id, expectation):
    return bridge.build_task_action(
        {
            "plan_step_id": plan_step_id,
            "plan_id": "plan-1",
            "action_id": f"action-{plan_step_id}",
            "session_id": "session-1",
            "hypothesis_id": "h-cpu",
            "role_key": "cpu-role",
            "evidence_expectation": [expectation],
            "params": {"count": 10},
        },
        option,
        _scope().to_dict(),
    )


def test_bridge_reads_execution_log_for_mcp_thread_top_headlines(tmp_path):
    from services.run_log_store import RunLogStore, build_result_payload

    def execution_runner(draft, user_id, mode):
        result = build_result_payload(
            RunLogStore(tmp_path / "task-logs"), "run-mcp-1", status="success",
            command="mcp:thread_top", stdout=_THREAD_TOP_STDOUT, stderr="", exit_code=0,
            include_output_preview=False,
        )
        return {"id": "run-mcp-1", "status": "success", "exit_code": 0, "result_json": result}

    bridge, option = _mcp_bridge_fixture(tmp_path, execution_runner=execution_runner)
    action = _cpu_action(bridge, option, "cpu.thread_top", "top_cpu_threads")

    event = bridge.execute_task_action(action, user_id=7)

    assert event.event_type == "evidence"
    evidence = event.payload["evidence"]
    assert evidence["attributes"]["headline_top_thread_name"] == "http-nio-8080-exec-3"
    assert evidence["attributes"]["headline_top_thread_cpu_percent"] == 41.7
    assert evidence["attributes"]["headline_app_thread_count"] == 1
    assert evidence["summary"] == (
        "thread -n: 1 busy application threads, top 'http-nio-8080-exec-3' cpu=41.7% "
        "at com.seeyon.ctp.affair.manager.AffairManagerImpl.getAffairs(line 212)"
    )
    assert "stackTrace" not in json.dumps(event.to_dict())


def test_bridge_without_execution_log_keeps_generic_evidence(tmp_path):
    bridge, option = _mcp_bridge_fixture(
        tmp_path,
        execution_runner=lambda draft, user_id, mode: {
            "id": "run-mcp-2",
            "status": "success",
            "log_path": "run-mcp-2/execution.log",
            "result_json": {"status": "success", "message": "MCP tool thread_top completed", "artifacts": []},
        },
    )
    action = _cpu_action(bridge, option, "cpu.thread_top", "top_cpu_threads")

    event = bridge.execute_task_action(action, user_id=7)

    assert event.event_type == "evidence"
    assert event.payload["evidence"]["status"] == "success"
    assert event.payload["evidence"]["summary"] == "Task Center run run-mcp-2 finished with status success"
    assert not [k for k in event.payload["evidence"]["attributes"] if k.startswith("headline_")]
