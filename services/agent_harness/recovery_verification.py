"""Fail-closed admission for post-remediation recovery verification.

A verification step is executable only after the authoritative Task Center run,
its governed event trail, and the persisted plan binding all agree.  This module
never executes capabilities itself; ActionExecutor remains the sole gateway.
"""

from __future__ import annotations

import json
from typing import Any, Mapping, Optional

from .contracts import DiagnosisPlan, DiagnosisScope, Evidence, PlanStep
from .scope_resolver import runtime_target_matches_scope


_SUCCESS_STATUSES = frozenset({"success", "succeeded", "completed"})
_TARGET_FIELDS = (
    "scope_type", "cluster_name", "namespace", "service_name", "workload_kind",
    "workload_name", "pod_name", "pod_uid", "container_name", "node_name", "incident_id",
)


def action_intent(step: PlanStep) -> str:
    display = step.display if isinstance(step.display, Mapping) else {}
    return str(display.get("intent") or "").strip().lower()


def remediation_step(plan: DiagnosisPlan) -> Optional[PlanStep]:
    return next((step for step in plan.steps if action_intent(step) == "remediation"), None)


def verification_step(plan: DiagnosisPlan) -> Optional[PlanStep]:
    return next((step for step in plan.steps if action_intent(step) == "recovery_verification"), None)


def _json_object(value: Any) -> dict[str, Any]:
    if isinstance(value, dict):
        return dict(value)
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
        except (TypeError, ValueError):
            return {}
        return parsed if isinstance(parsed, dict) else {}
    return {}


def _payload(event: dict[str, Any]) -> dict[str, Any]:
    payload = event.get("payload")
    return payload if isinstance(payload, dict) else {}


def recovery_snapshot(events, session_id, scope_key):
    """Read-only task references from the current plan. Never infer a business outcome."""
    from .report_context import ReportContextError, _plan_from_event

    index = next((i for i in range(len(events) - 1, -1, -1) if events[i].get("type") == "plan"), None)
    if index is None:
        return None
    sequence = events[-1]["sequence_no"]
    unavailable = {"sequence": sequence, "state": "unavailable"}
    try:
        plan = _plan_from_event(events[index], session_id, scope_key)
    except (ReportContextError, TypeError, KeyError, AttributeError):
        return unavailable
    snapshot = {"sequence": sequence, "plan_id": plan.plan_id, "state": "history"}
    bound = {}
    for role, intent in (("remediation", "remediation"), ("verification", "recovery_verification")):
        steps = [step for step in plan.steps if action_intent(step) == intent]
        if not steps:
            continue
        if len(steps) != 1:
            return unavailable
        step = steps[0]
        matches = [e for e in events[index + 1:] if e.get("action_id") == step.action_id
                   and e.get("type") in ("evidence", "tool_start", "need_confirmation", "rejected", "error")]
        if not matches:
            continue
        event = matches[-1]
        payload = _payload(event)
        run_id = event.get("run_id")
        if (event.get("type") != "evidence" or not run_id or event.get("session_id") != session_id
                or event.get("plan_step_id") != step.plan_step_id or payload.get("plan_id") != plan.plan_id
                or payload.get(role + "_run_id") != run_id or payload.get("run_id") != run_id):
            return unavailable
        bound[role] = event
        snapshot[role] = dict(action_id=step.action_id, plan_step_id=step.plan_step_id, run_id=run_id)
    repair, check = bound.get("remediation"), bound.get("verification")
    if check:
        if (not repair or repair["sequence_no"] >= check["sequence_no"] or repair["run_id"] == check["run_id"]
                or _payload(check).get("remediation_run_id") != repair["run_id"]
                or (check["status"] == "completed" and _payload(repair).get("verification_run_id") != check["run_id"])):
            return unavailable
    elif repair and _payload(repair).get("verification_run_id"):
        return unavailable
    return snapshot


class RecoveryVerificationService:
    def __init__(self, session_store: Any) -> None:
        self._store = session_store

    def validate_remediation(
        self,
        session_id: str,
        user_id: int,
        plan: DiagnosisPlan,
        run_id: str = "",
    ) -> tuple[bool, str]:
        step = remediation_step(plan)
        if step is None:
            return False, "remediation_capability_unavailable"
        if plan.session_id != session_id or plan.status != "active":
            return False, "remediation_plan_mismatch"
        session = self._store.get_session(session_id, user_id=user_id)
        if not session:
            return False, "remediation_session_mismatch"
        try:
            scope = DiagnosisScope.from_dict(session["scope"])
        except (KeyError, TypeError, ValueError):
            return False, "remediation_scope_mismatch"
        if plan.scope_key != scope.stable_key():
            return False, "remediation_scope_mismatch"

        events = self._store.list_events(session_id, user_id=user_id, limit=10000)
        plan_events = [event for event in events if event.get("type") == "plan"]
        if not plan_events:
            return False, "remediation_plan_mismatch"
        latest_plan = _payload(plan_events[-1]).get("plan", _payload(plan_events[-1]))
        if not isinstance(latest_plan, dict) or latest_plan.get("plan_id") != plan.plan_id:
            return False, "remediation_plan_mismatch"

        candidates = [
            event for event in events
            if event.get("action_id") == step.action_id
            and event.get("type") == "evidence"
            and str(event.get("run_id") or _payload(event).get("run_id") or "")
            and str(event.get("status") or "").lower() in {"completed", "success", "succeeded"}
            and str(_payload(event).get("status") or "").lower() in _SUCCESS_STATUSES
        ]
        if run_id:
            candidates = [event for event in candidates if str(event.get("run_id") or "") == run_id]
        if not candidates:
            return False, "remediation_not_successful"
        completion = candidates[-1]
        actual_run_id = str(completion.get("run_id") or "")
        database = getattr(self._store, "_db", None)
        if database is None:
            return False, "remediation_run_unavailable"
        run = database.fetch_one("SELECT * FROM task_logs WHERE id = ?", (actual_run_id,))
        if not run:
            return False, "remediation_run_unavailable"
        if str(run.get("status") or "").lower() not in _SUCCESS_STATUSES:
            return False, "remediation_not_successful"
        if run.get("finished_at") in (None, "") or run.get("exit_code") not in (None, 0):
            return False, "remediation_not_successful"
        result = _json_object(run.get("result_json"))
        if str(result.get("status") or "").lower() not in _SUCCESS_STATUSES:
            return False, "remediation_not_successful"
        if (
            str(run.get("session_id") or "") != session_id
            or int(run.get("user_id") or 0) != int(user_id)
            or str(run.get("action_id") or "") != step.action_id
            or str(run.get("plan_step_id") or "") != step.plan_step_id
            or str(run.get("execution_mode") or "") != "agent"
        ):
            return False, "remediation_binding_mismatch"

        params = _json_object(run.get("params_json"))
        context = params.get("agent_context")
        if not isinstance(context, dict):
            return False, "remediation_binding_mismatch"
        expected_context = {
            "session_id": session_id,
            "plan_id": plan.plan_id,
            "action_id": step.action_id,
            "plan_step_id": step.plan_step_id,
            "hypothesis_id": step.hypothesis_id,
            "role_key": step.role_key,
        }
        if any(str(context.get(key) or "") != value for key, value in expected_context.items()):
            return False, "remediation_binding_mismatch"
        if str(params.get("execution_source") or "") != step.execution_source:
            return False, "remediation_binding_mismatch"
        if step.execution_source == "diagnosis_capability" and (
            str(params.get("capability_id") or "") != step.source_id
            or str(run.get("capability_id") or "") != step.source_id
        ):
            return False, "remediation_binding_mismatch"
        if params.get("tool_params") != dict(step.params):
            return False, "remediation_parameter_mismatch"
        target = _json_object(run.get("target_json"))
        if not runtime_target_matches_scope(scope, target):
            return False, "remediation_scope_mismatch"

        starts = [
            event for event in events
            if event.get("action_id") == step.action_id
            and event.get("type") == "tool_start"
            and str(event.get("run_id") or "") == actual_run_id
            and int(event.get("sequence_no") or 0) < int(completion.get("sequence_no") or 0)
        ]
        if not starts:
            return False, "remediation_not_governed"
        start = starts[-1]
        start_action = _payload(start).get("action")
        if not isinstance(start_action, dict):
            return False, "remediation_not_governed"
        if any(
            start_action.get(key) != value
            for key, value in {
                "session_id": session_id, "plan_id": plan.plan_id,
                "action_id": step.action_id, "plan_step_id": step.plan_step_id,
                "hypothesis_id": step.hypothesis_id, "role_key": step.role_key,
                "execution_source": step.execution_source, "source_id": step.source_id,
                "params": dict(step.params),
            }.items()
        ):
            return False, "remediation_not_governed"
        confirmations = [
            event for event in events
            if event.get("action_id") == step.action_id
            and event.get("type") == "confirmation"
            and str(event.get("status") or "").lower() == "consumed"
            and int(event.get("sequence_no") or 0) < int(start.get("sequence_no") or 0)
            and int(event.get("sequence_no") or 0) > int(plan_events[-1].get("sequence_no") or 0)
        ]
        previous_starts = [
            event for event in events
            if event.get("action_id") == step.action_id
            and event.get("type") == "tool_start"
            and int(event.get("sequence_no") or 0) < int(start.get("sequence_no") or 0)
        ]
        if previous_starts and confirmations:
            confirmations = [
                event for event in confirmations
                if int(event.get("sequence_no") or 0)
                > int(previous_starts[-1].get("sequence_no") or 0)
            ]
        waiting = [
            event for event in events
            if event.get("action_id") == step.action_id
            and event.get("type") == "need_confirmation"
            and int(event.get("sequence_no") or 0) < int(start.get("sequence_no") or 0)
        ]
        if not confirmations or not waiting:
            return False, "remediation_not_authorized"
        items = _payload(completion).get("evidence_items")
        governed_evidence = False
        for item in items if isinstance(items, list) else []:
            if not isinstance(item, dict):
                continue
            expected_anchors = {
                "session_id": session_id,
                "plan_id": plan.plan_id,
                "action_id": step.action_id,
                "plan_step_id": step.plan_step_id,
                "hypothesis_id": step.hypothesis_id,
                "role_key": step.role_key,
            }
            if (
                str(item.get("run_id") or "") != actual_run_id
                or str(item.get("status") or "").lower() not in _SUCCESS_STATUSES
                or any(item.get(key) != value for key, value in expected_anchors.items())
            ):
                continue
            try:
                evidence = Evidence.from_dict(item)
            except (TypeError, ValueError):
                continue
            evidence_scope = dict(evidence.scope_snapshot)
            evidence_target = dict(evidence.target_snapshot)
            scope_data = scope.to_dict()
            runtime_target = target.get("runtime_target")
            effective_target = {**target, **(runtime_target if isinstance(runtime_target, dict) else {})}
            if any(
                evidence_scope.get(key) != value
                for key, value in scope_data.items()
                if key in _TARGET_FIELDS and value not in (None, "")
            ):
                continue
            if any(
                evidence_target.get(key) != effective_target.get(key)
                for key in _TARGET_FIELDS
                if key in evidence_target and effective_target.get(key) not in (None, "")
            ):
                continue
            governed_evidence = True
            break
        if not governed_evidence:
            return False, "remediation_evidence_missing"
        return True, actual_run_id

    def ready(self, session_id: str, user_id: int, plan: DiagnosisPlan) -> tuple[bool, str]:
        valid, detail = self.validate_remediation(session_id, user_id, plan)
        return valid, "" if valid else detail

    def successful_remediation_run(self, session_id: str, user_id: int, plan: DiagnosisPlan) -> str:
        valid, detail = self.validate_remediation(session_id, user_id, plan)
        if not valid:
            raise PermissionError(detail)
        return detail
