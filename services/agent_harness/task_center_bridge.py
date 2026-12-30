import json
from typing import Any, Callable, Dict, Optional

from .capability_registry import (
    CapabilityOption,
    CapabilityRegistry,
    get_default_capability_registry,
)
from .contracts import (
    AgentEvent,
    _EVIDENCE_ATTRIBUTE_FIELDS,
    normalize_security_key,
)
from .evidence_collector import EvidenceCollector
from .safety_gate import SafetyDecision, SafetyGate
from services.run_log_store import DEFAULT_RUN_LOG_ROOT, RunLogStore


def _execution_log_reader(run_log_root: Any) -> Callable[[str], str]:
    store = RunLogStore(run_log_root if run_log_root is not None else DEFAULT_RUN_LOG_ROOT)
    return store.read_text


def _without_connection_id(value: Any) -> Any:
    if type(value) is dict:
        return {
            key: _without_connection_id(child)
            for key, child in value.items()
            if normalize_security_key(key) != "connection_id"
        }
    if type(value) in {list, tuple}:
        return [_without_connection_id(item) for item in value]
    return value


class AgentTaskCenterBridge:
    """Convert Agent plan steps into Task Center actions.

    The bridge is intentionally small: it does not execute shell/Arthas commands
    itself. It prepares a Task Center draft, runs the same preflight contract, and
    delegates execution to the injected TaskExecutionGateway-compatible runner.
    """

    def __init__(
        self,
        preflight_runner: Optional[Callable[[Dict[str, Any], int], Dict[str, Any]]] = None,
        execution_runner: Optional[Callable[[Dict[str, Any], int, str], Dict[str, Any]]] = None,
        capability_registry: Optional[CapabilityRegistry] = None,
        safety_gate: Optional[SafetyGate] = None,
        confirmation_store: Any = None,
        evidence_collector: Optional[EvidenceCollector] = None,
        run_log_root: Any = None,
    ):
        self._preflight_runner = preflight_runner
        self._execution_runner = execution_runner
        self._capability_registry = capability_registry or get_default_capability_registry()
        self._safety_gate = safety_gate or SafetyGate(
            self._capability_registry,
            preflight_runner=self._safety_preflight,
            confirmation_store=confirmation_store,
        )
        self._evidence_collector = evidence_collector or EvidenceCollector(
            log_reader=_execution_log_reader(run_log_root),
        )

    def build_task_action(
        self,
        plan_step: Dict[str, Any],
        tool_option: Any,
        target: Dict[str, Any],
    ) -> Dict[str, Any]:
        if isinstance(tool_option, CapabilityOption):
            option = tool_option.to_dict()
            trusted_option = True
        elif type(tool_option) is dict:
            option = tool_option.copy()
            trusted_option = False
        else:
            raise ValueError("tool_option must be a CapabilityOption or sanitized option object")
        if any(normalize_security_key(key) == "task_definition_draft" for key in plan_step):
            raise ValueError("Agent plan steps cannot carry Task Center drafts")
        execution_source = option.get("source")
        if type(execution_source) is not str:
            execution_source = ""
        execution_source = execution_source.strip()
        if execution_source == "inline_script":
            raise ValueError("Agent actions cannot use inline_script")
        if execution_source not in {
            "tool_package",
            "diagnosis_capability",
            "script_template",
            "mcp_tool",
            "platform_tool",
        }:
            raise ValueError("tool_option.source must come from CapabilityRegistry")

        source_id = self._source_id(execution_source, option)
        step_id = plan_step.get("plan_step_id") or plan_step.get("step_id") or ""
        action_id = plan_step.get("action_id") or ""
        timeout_seconds = plan_step.get("timeout_seconds") or option.get("timeout_seconds")
        evidence_expectation = (
            plan_step.get("evidence_expectation")
            or (option.get("evidence_expectation") if trusted_option else None)
            or []
        )
        tool_params = plan_step.get("params") or {}
        if type(tool_params) is not dict:
            raise ValueError("plan_step.params must be an object")
        tool_params = tool_params.copy()
        target = target or {}
        if type(target) is not dict:
            raise ValueError("target must be an object")
        target = _without_connection_id(target)
        source_snapshot = (
            option.get("source_snapshot")
            if trusted_option and type(option.get("source_snapshot")) is dict
            else {}
        )
        source_snapshot = _without_connection_id(source_snapshot)

        source_name = option.get("name") or option.get("label") or execution_source
        if type(source_name) is not str:
            source_name = execution_source

        return {
            "step_id": step_id,
            "plan_step_id": step_id,
            "action_id": action_id,
            "plan_id": plan_step.get("plan_id") or "",
            "hypothesis_id": plan_step.get("hypothesis_id") or "",
            "execution_source": execution_source,
            "source_id": source_id,
            "source_name": source_name,
            "source_snapshot": source_snapshot,
            "source_revision_digest": (
                option.get("source_revision_digest") if trusted_option else ""
            ),
            "risk_level": option.get("risk_level") if trusted_option else "",
            "requires_confirmation": (
                option.get("risk_level") in {"medium", "high"} if trusted_option else False
            ),
            "requires_preflight": True,
            "timeout_seconds": timeout_seconds,
            "evidence_expectation": evidence_expectation,
            "parameters_schema": (
                option.get("parameters_schema") if trusted_option else {}
            ) or {},
            "params": tool_params,
            "target": target,
            "scope": self._scope_payload(target),
            "role_key": plan_step.get("role_key")
            or (option.get("role_key") if trusted_option else ""),
            "session_id": plan_step.get("session_id") or "",
            "confirmation": plan_step.get("confirmation") or {},
        }

    def execute_task_action(
        self,
        action: Dict[str, Any],
        user_id: int,
        decision: Optional[SafetyDecision] = None,
    ) -> AgentEvent:
        scope_payload = action.get("scope") or self._scope_payload(action.get("target") or {})
        decision = decision or self._safety_gate.evaluate(action, scope_payload, user_id)
        if decision.status != "allow":
            return self._decision_event(action, decision)

        if not self._execution_runner:
            raise ValueError("execution_runner is required to execute an Agent task action")

        draft = dict(decision.canonical_draft)
        if not draft or not decision.canonical_draft_hash:
            raise ValueError("SafetyGate did not return a canonical Task Center draft")
        run_record = self._execution_runner(draft, user_id, "agent")
        if not isinstance(run_record, dict):
            raise ValueError("Task Center execution returned an invalid run record")
        run_id = str(run_record.get("id") or run_record.get("run_id") or "")
        if not run_id:
            raise ValueError("Task Center execution did not return run_id")

        result = self._result_json(run_record)
        if str(run_record.get("status") or result.get("status") or "").lower() == "running":
            payload = _without_connection_id(
                {
                    "run_id": run_id,
                    "profiler_task_id": run_record.get("profiler_task_id")
                    or result.get("profiler_task_id")
                    or "",
                    "status": "running",
                    "summary": result.get("message") or "Task Center run is running",
                    "log_path": run_record.get("log_path")
                    or (result.get("log_ref") or {}).get("path")
                    or "",
                    "artifacts": [],
                    "plan_id": action.get("plan_id") or "",
                    "session_id": action.get("session_id") or "",
                    "action_id": action.get("action_id") or "",
                    "plan_step_id": action.get("plan_step_id")
                    or action.get("step_id")
                    or "",
                    "hypothesis_id": action.get("hypothesis_id") or "",
                }
            )
            return AgentEvent(
                "tool_start",
                payload,
                session_id=action.get("session_id") or "",
                status="running",
                role_key=action.get("role_key") or "",
                run_id=run_id,
                hypothesis_id=action.get("hypothesis_id") or "",
                plan_step_id=action.get("plan_step_id") or action.get("step_id") or "",
                action_id=action.get("action_id") or "",
            )

        return self._event_from_completed_run(action, user_id, run_record)

    def completion_event_from_run(
        self,
        action: Dict[str, Any],
        user_id: int,
        run_record: Dict[str, Any],
    ) -> AgentEvent:
        return self._event_from_completed_run(
            action,
            user_id,
            run_record,
            failure_event_type=True,
        )

    def _event_from_completed_run(
        self,
        action: Dict[str, Any],
        user_id: int,
        run_record: Dict[str, Any],
        *,
        failure_event_type: bool = False,
    ) -> AgentEvent:
        run_id = str(run_record.get("id") or run_record.get("run_id") or "")
        if not run_id:
            raise ValueError("Task Center execution did not return run_id")
        result = self._result_json(run_record)
        collector_result = dict(result)
        artifact_refs = collector_result.pop("artifact_refs", None)
        if "artifacts" not in collector_result and isinstance(artifact_refs, list):
            collector_result["artifacts"] = self._artifacts_from_task_center_refs(artifact_refs)
        collector_run = dict(run_record)
        collector_run["result_json"] = collector_result
        evidence_action = self._evidence_action_context(action, user_id)
        evidence_scope = _without_connection_id(
            action.get("scope") or action.get("target") or {}
        )
        evidence_items = self._evidence_collector.from_task_run(
            collector_run,
            evidence_action,
            evidence_scope,
            owner_id=user_id,
        )
        base_evidence = evidence_items[0]
        summary = base_evidence.summary
        log_path = run_record.get("log_path") or result.get("log_path") or ""
        event_status = "completed" if base_evidence.status == "success" else base_evidence.status
        payload = _without_connection_id(
            {
                "run_id": run_id,
                "task_id": run_record.get("task_id") or "",
                "execution_source": action.get("execution_source"),
                "source_id": action.get("source_id"),
                "source_name": action.get("source_name"),
                "step_id": action.get("step_id") or "",
                "plan_step_id": action.get("plan_step_id") or action.get("step_id") or "",
                "hypothesis_id": action.get("hypothesis_id") or "",
                "action_id": action.get("action_id") or "",
                "status": base_evidence.status,
                "summary": summary,
                "log_path": log_path,
                "artifacts": self._artifacts_from_result(result),
                "plan_id": action.get("plan_id") or "",
                "session_id": action.get("session_id") or "",
                "evidence_items": [item.to_dict() for item in evidence_items],
                "evidence": base_evidence.to_dict(),
            }
        )
        event_type = (
            "failed"
            if failure_event_type and base_evidence.status in {"failed", "cancelled", "corrupt"}
            else "evidence"
        )
        return AgentEvent(
            event_type,
            payload,
            session_id=action.get("session_id") or "",
            status=event_status,
            role_key=action.get("role_key") or "",
            run_id=run_id,
            hypothesis_id=action.get("hypothesis_id") or "",
            plan_step_id=action.get("plan_step_id") or action.get("step_id") or "",
            action_id=action.get("action_id") or "",
        )

    def execute_authorized_action(
        self,
        action: Dict[str, Any],
        user_id: int,
        decision: SafetyDecision,
    ) -> AgentEvent:
        if not isinstance(decision, SafetyDecision) or decision.status != "allow":
            raise ValueError("an allow SafetyDecision is required")
        return self.execute_task_action(action, user_id, decision=decision)

    def _safety_preflight(
        self,
        option: CapabilityOption,
        action: Dict[str, Any],
        scope,
        user_id: int,
        canonical_draft: Dict[str, Any],
    ) -> Dict[str, Any]:
        return self._run_preflight(canonical_draft, user_id)

    def _decision_event(self, action: Dict[str, Any], decision: SafetyDecision) -> AgentEvent:
        payload = decision.to_dict()
        confirmation = payload.get("confirmation")
        if isinstance(confirmation, dict):
            confirmation.pop("token", None)
            payload["confirmation"] = confirmation
        payload["reason"] = decision.message
        payload["action"] = self._public_action(action)
        if decision.required_action:
            payload["action_required"] = dict(decision.required_action)
        if decision.status == "need_action" and action.get("execution_source") == "tool_package":
            preflight = dict(payload.get("preflight") or {})
            payload["action_required"] = {
                "type": "toolbox_distribution",
                "status": preflight.get("status") or decision.reason_code,
                "message": decision.message,
            }
            payload["retry_context"] = self._toolbox_retry_context(action, preflight)
        return AgentEvent(decision.status, payload)

    def _public_action(self, action: Dict[str, Any]) -> Dict[str, Any]:
        return _without_connection_id({
            key: value
            for key, value in action.items()
            if normalize_security_key(key)
            not in {"confirmation", "role", "task_definition_draft"}
        })

    @staticmethod
    def _evidence_action_context(action: Dict[str, Any], user_id: int) -> Dict[str, Any]:
        allowed = {
            "session_id",
            "plan_id",
            "action_id",
            "step_id",
            "plan_step_id",
            "hypothesis_id",
            "role_key",
            "execution_source",
            "source_name",
            "evidence_expectation",
            "target",
            "scope",
        }
        context = {}
        for key in allowed:
            if key not in action:
                continue
            value = action[key]
            context[key] = _without_connection_id(
                dict(value) if type(value) is dict else value
            )
        context["user_id"] = user_id
        return context

    def _scope_payload(self, target: Dict[str, Any]) -> Dict[str, Any]:
        target = target.copy() if type(target) is dict else {}
        if target.get("scope_type"):
            return target
        if target.get("incident_id"):
            target["scope_type"] = "incident"
        elif target.get("node_name"):
            target["scope_type"] = "node"
        elif target.get("workload_name"):
            target["scope_type"] = "workload"
        elif target.get("service_name"):
            target["scope_type"] = "service"
        elif target.get("pod_name"):
            target["scope_type"] = "pod"
        elif target.get("cluster_name"):
            target["scope_type"] = "cluster"
        return target

    def _run_preflight(self, draft: Dict[str, Any], user_id: int) -> Dict[str, Any]:
        if not self._preflight_runner:
            return {"can_run": True, "status": "ready"}
        preflight = self._preflight_runner(draft, user_id)
        return preflight if isinstance(preflight, dict) else {"can_run": False, "status": "failed"}

    def _source_id(self, execution_source: str, tool_option: Dict[str, Any]) -> Any:
        if execution_source == "tool_package":
            source_id = tool_option.get("source_id") or tool_option.get("tool_package_id") or tool_option.get("id")
        elif execution_source == "diagnosis_capability":
            source_id = tool_option.get("source_id") or tool_option.get("capability_id") or tool_option.get("id")
        elif execution_source == "script_template":
            source_id = tool_option.get("source_id") or tool_option.get("template_id") or tool_option.get("id")
        else:
            source_id = tool_option.get("source_id") or tool_option.get("id")
        if source_id in ("", None):
            raise ValueError("tool_option must include a source id")
        return source_id

    def _need_action_payload(self, action: Dict[str, Any], preflight: Dict[str, Any]) -> Dict[str, Any]:
        payload = {
            "reason": preflight.get("message") or "任务预检未通过，不能执行",
            "preflight": preflight,
            "action": action,
        }
        if action.get("execution_source") == "tool_package":
            payload["action_required"] = {
                "type": "toolbox_distribution",
                "status": preflight.get("status") or "failed",
                "message": preflight.get("message") or "工具包需要先在工具箱完成分发或校验",
            }
            payload["retry_context"] = self._toolbox_retry_context(action, preflight)
        return payload

    def _toolbox_retry_context(self, action: Dict[str, Any], preflight: Dict[str, Any]) -> Dict[str, Any]:
        target = {}
        if isinstance(action.get("target"), dict):
            target.update(action.get("target") or {})
        resolved_target = preflight.get("resolved_target")
        if isinstance(resolved_target, dict):
            target.update(resolved_target)
        distribution = preflight.get("distribution")
        if isinstance(distribution, dict):
            target.update({
                key: value
                for key, value in distribution.items()
                if key in {"cluster_name", "namespace", "pod_name", "container_name"}
            })
        container_name = target.get("container_name") or target.get("container")
        if container_name:
            target["container_name"] = container_name
        target.pop("container", None)

        source_snapshot = action.get("source_snapshot") if isinstance(action.get("source_snapshot"), dict) else {}
        package_id = (
            preflight.get("tool_package_id")
            or preflight.get("package_id")
            or action.get("source_id")
            or source_snapshot.get("tool_package_id")
            or source_snapshot.get("id")
        )
        install_path = (
            preflight.get("install_path")
            or target.get("install_path")
            or source_snapshot.get("install_path")
            or source_snapshot.get("archive_path")
            or ""
        )
        step_id = action.get("plan_step_id") or action.get("step_id") or ""
        context = {
            "retry_execute_token": f"{step_id}:{action.get('source_id', '')}:{preflight.get('status', 'failed')}",
            "plan_step_id": step_id,
            "action_id": action.get("action_id") or "",
            "package_id": package_id,
            "install_path": install_path,
        }
        for key in ("cluster_name", "namespace", "pod_name", "container_name", "service_name"):
            if target.get(key):
                context[key] = target.get(key)
        return context

    def _artifacts_from_run(self, run_record: Dict[str, Any]) -> list:
        return self._artifacts_from_result(self._result_json(run_record))

    def _result_json(self, run_record: Dict[str, Any]) -> Dict[str, Any]:
        if "result_json" not in run_record:
            raise ValueError("result_json is required")
        result = run_record["result_json"]
        if type(result) is str:
            if not result.strip():
                raise ValueError("result_json must be an explicit object")
            try:
                result = json.loads(result)
            except json.JSONDecodeError as exc:
                raise ValueError("result_json is corrupt") from exc
        if type(result) is not dict:
            raise ValueError("result_json must be an object")
        return result

    def _artifacts_from_result(self, result: Dict[str, Any]) -> list:
        public_result = dict(result)
        artifact_refs = public_result.pop("artifact_refs", None)
        if "artifacts" not in public_result and isinstance(artifact_refs, list):
            public_result["artifacts"] = self._artifacts_from_task_center_refs(artifact_refs)
        return EvidenceCollector.public_artifacts_from_result(public_result)

    @staticmethod
    def _artifacts_from_task_center_refs(artifact_refs: list) -> list[dict]:
        artifacts = []
        for index, artifact in enumerate(artifact_refs, start=1):
            if type(artifact) is not dict:
                continue
            converted = {
                "id": f"artifact-{index}",
                "path": artifact.get("path"),
                "artifact_type": artifact.get("artifact_type"),
                "format": artifact.get("format"),
            }
            allowed = _EVIDENCE_ATTRIBUTE_FIELDS.get(
                str(artifact.get("artifact_type") or ""), frozenset()
            )
            for key in allowed:
                if (key.startswith("headline_") or key in {"size", "sha256"}) and key in artifact:
                    converted[key] = artifact[key]
            artifacts.append(converted)
        return artifacts

    def _summary_from_run(self, run_record: Dict[str, Any], result: Dict[str, Any]) -> str:
        for value in (
            result.get("summary"),
            result.get("message"),
            run_record.get("summary"),
            run_record.get("message"),
            run_record.get("error_message"),
        ):
            if value:
                return str(value)
        status = run_record.get("status", "unknown")
        return f"Task Center run {run_record.get('id') or run_record.get('run_id') or ''} finished with status {status}"
