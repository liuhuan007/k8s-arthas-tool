from __future__ import annotations

import inspect
import logging
import threading
from collections import defaultdict
from copy import deepcopy
from datetime import datetime
from typing import Any, Mapping, Optional

from .capability_registry import CapabilityRegistry, get_default_capability_registry
from .contracts import (
    AgentEvent,
    DiagnosisPlan,
    DiagnosisScope,
    PlanStep,
    normalize_security_key,
    sanitize_problem_text,
)
from .cpu_collection import cpu_collection_review, is_cpu_collection_plan
from .diagnosis_planner import validate_capability_params
from .recovery_verification import (
    RecoveryVerificationService,
    action_intent,
    remediation_step,
)
from .safety_gate import (
    CPU_AUTO_CAPABILITIES,
    CPU_CONFIRM_CAPABILITIES,
    CPU_DENIED_CAPABILITIES,
    CPU_ROLE_KEY,
    AgentEventConfirmationStore,
    SafetyDecision,
    SafetyGate,
)
from .scope_resolver import ScopeResolver
from .session_store import AgentSessionStore, get_agent_session_store
from .task_center_bridge import AgentTaskCenterBridge

log = logging.getLogger(__name__)


class ActionExecutor:
    _locks: dict[tuple[str, str], threading.Lock] = defaultdict(threading.RLock)
    _locks_guard = threading.Lock()

    def __init__(
        self,
        session_store: Optional[AgentSessionStore] = None,
        scope_resolver: Optional[ScopeResolver] = None,
        capability_registry: Optional[CapabilityRegistry] = None,
        safety_gate: Optional[SafetyGate] = None,
        bridge: Optional[AgentTaskCenterBridge] = None,
        claim_stale_seconds: int = 120,
    ) -> None:
        self._session_store = session_store or get_agent_session_store()
        self._scope_resolver = scope_resolver or ScopeResolver()
        self._registry = capability_registry or get_default_capability_registry()
        if safety_gate is not None:
            self._safety_gate = safety_gate
        elif bridge is not None and getattr(bridge, "_safety_gate", None) is not None:
            self._safety_gate = bridge._safety_gate
        else:
            self._safety_gate = SafetyGate(
                self._registry,
                confirmation_store=AgentEventConfirmationStore(
                    database=getattr(self._session_store, "_db", None),
                ),
            )
        self._bridge = bridge or AgentTaskCenterBridge(
            capability_registry=self._registry,
            safety_gate=self._safety_gate,
        )
        self._claim_stale_seconds = max(1, int(claim_stale_seconds))
        self._recovery_verification = RecoveryVerificationService(self._session_store)

    def execute(
        self,
        session_id: str,
        action_id: str,
        confirmed: bool,
        user_id: int,
        *,
        expected_source_id: Optional[str] = None,
    ) -> AgentEvent:
        session_key = str(session_id or "")
        action_key = str(action_id or "")
        if not session_key or not action_key:
            raise ValueError("session_id and action_id are required")
        lock = self._action_lock(session_key, action_key)
        with lock:
            return self._execute_locked(
                session_key,
                action_key,
                bool(confirmed),
                int(user_id),
                expected_source_id=expected_source_id,
            )

    def advance_current_cpu_plan(self, session_id: str, user_id: int) -> list[AgentEvent]:
        session_key = str(session_id or "")
        if not session_key:
            raise ValueError("session_id is required")
        events = self._events(session_key, int(user_id))
        plan, _ = self._latest_plan(events, session_key)
        results = []
        for step in plan.steps:
            if step.role_key != CPU_ROLE_KEY:
                continue
            if action_intent(step) == "recovery_verification":
                ready, reason_code = self._recovery_verification.ready(
                    session_key, int(user_id), plan,
                )
                if not ready:
                    results.append(
                        self._persist_auto_skip(
                            session_key,
                            int(user_id),
                            step,
                            "need_action",
                            reason_code,
                            "recovery verification requires an authorized successful remediation run",
                        )
                    )
                    continue
            blocked = self._blocked_step_reason(step)
            if blocked is not None:
                reason_code, reason = blocked
                results.append(
                    self._persist_auto_skip(
                        session_key,
                        int(user_id),
                        step,
                        "need_action",
                        reason_code,
                        reason,
                    )
                )
                continue
            capability_name = self._step_capability_name(step)
            if capability_name in CPU_CONFIRM_CAPABILITIES:
                event = self.execute(
                    session_key,
                    step.action_id,
                    confirmed=False,
                    user_id=user_id,
                )
                results.append(event)
                if event.event_type in {"deny", "tool_start"} or event.status == "running":
                    break
                continue
            if capability_name in CPU_DENIED_CAPABILITIES:
                results.append(
                    self._persist_auto_skip(
                        session_key,
                        int(user_id),
                        step,
                        "deny",
                        "cpu_capability_denied",
                        "capability is denied for CPU diagnosis execution",
                    )
                )
                continue
            if (
                capability_name in CPU_AUTO_CAPABILITIES
                and step.risk_level == "low"
                and not self._requires_confirmation(step)
            ):
                event = self.execute(
                    session_key,
                    step.action_id,
                    confirmed=False,
                    user_id=user_id,
                )
                results.append(event)
                if event.event_type in {"deny", "tool_start"} or event.status == "running":
                    break
                continue
            if step.risk_level in {"high", "forbidden"}:
                results.append(
                    self._persist_auto_skip(
                        session_key,
                        int(user_id),
                        step,
                        "deny",
                        "cpu_auto_risk_denied",
                        "CPU automatic execution does not allow high or forbidden risk steps",
                    )
                )
                continue
            results.append(
                self._persist_auto_skip(
                    session_key,
                    int(user_id),
                    step,
                    "need_action",
                    "cpu_auto_capability_not_allowed",
                    "CPU automatic execution requires an allowed low-risk capability",
                )
            )
        return results

    def _retry_selection(self, session_id, user_id, plan, events, plan_sequence, sequence):
        """Select one durable failure. Never turn an outdated click into another action."""
        failures = {}
        for step in plan.steps:
            attempt = self._current_attempt(events, step.action_id, plan_sequence)
            event = self._latest_terminal(events, step.action_id, plan_sequence, attempt)
            if event and self._is_retryable_terminal(event):
                failures[step.action_id] = event
            elif self._latest_running(events, step.action_id, plan_sequence, attempt):
                raise ValueError("retry_action_running")
        if sequence is not None:
            failures = {key: event for key, event in failures.items()
                        if event.get("sequence_no") == sequence and event.get("type") in {"failed", "evidence", "need_action"}}
            if not failures:
                raise ValueError("retry_superseded")
        if not is_cpu_collection_plan(plan):
            return next(iter(failures)), sequence, None

        from .report_context import load_evidence

        session = self._session_store.get_session(session_id, user_id=user_id)
        evidence = load_evidence(events, {"sequence_no": plan_sequence}, plan, session_id,
                                 scope=DiagnosisScope.from_dict(session["scope"]))
        review = cpu_collection_review(plan, evidence)
        for candidate in review["pending"]:
            event = failures.get(candidate["action_id"])
            if event:
                return candidate["action_id"], event["sequence_no"], candidate
        if sequence is not None:
            raise ValueError("retry_evidence_already_present_or_uncertain")
        return None, None, None

    def advance_current_plan(
        self,
        session_id: str,
        user_id: int,
        retry_failed: bool = False,
        retry_sequence: Optional[int] = None,
    ) -> list[AgentEvent]:
        session_key = str(session_id or "")
        if not session_key:
            raise ValueError("session_id is required")
        events = self._events(session_key, int(user_id))
        plan, plan_sequence = self._latest_plan(events, session_key)
        results = []
        steps = plan.steps
        claim_options = {}
        if retry_sequence is not None and not retry_failed:
            raise ValueError("invalid retry trigger")
        if retry_failed and (retry_sequence is not None or is_cpu_collection_plan(plan)):
            selected, expected, decision = self._retry_selection(
                session_key, int(user_id), plan, events, plan_sequence, retry_sequence)
            steps = [step for step in steps if step.action_id == selected]
            claim_options = {"expected_sequence": expected, "collection_decision": decision}
        for step in steps:
            attempt = self._current_attempt(events, step.action_id, plan_sequence)
            terminal = self._latest_terminal(
                events,
                step.action_id,
                after_sequence=plan_sequence,
                attempt=attempt,
            )
            if retry_failed and terminal is not None and self._is_retryable_terminal(terminal):
                claim_retry = getattr(self._session_store, "claim_action_retry", None)
                if not callable(claim_retry):
                    raise ValueError("durable action retry claim is unavailable")
                retry_claim = claim_retry(
                    session_key,
                    int(user_id),
                    plan.plan_id,
                    step.action_id,
                    **claim_options,
                )
                if retry_sequence is not None and retry_claim.get("status") != "claimed":
                    raise ValueError("retry_superseded")
                if retry_claim.get("status") not in {"claimed", "already_claimed"}:
                    continue
                events = self._events(session_key, int(user_id))
                attempt = self._current_attempt(events, step.action_id, plan_sequence)
                terminal = self._latest_terminal(
                    events,
                    step.action_id,
                    after_sequence=plan_sequence,
                    attempt=attempt,
                )
            if terminal is not None:
                continue
            waiting = self._latest_waiting(
                events,
                step.action_id,
                after_sequence=plan_sequence,
                attempt=attempt,
            )
            if waiting is not None:
                results.append(self._public_event(waiting))
                break
            running = self._latest_running(
                events,
                step.action_id,
                after_sequence=plan_sequence,
                attempt=attempt,
            )
            if running is not None:
                results.append(
                    self._running_or_reconciliation(
                        session_key,
                        int(user_id),
                        plan.plan_id,
                        step.action_id,
                        running,
                        attempt,
                    )
                )
                break
            if action_intent(step) == "recovery_verification":
                ready, reason_code = self._recovery_verification.ready(
                    session_key, int(user_id), plan,
                )
                if not ready:
                    results.append(
                        self._persist_auto_skip(
                            session_key,
                            int(user_id),
                            step,
                            "need_action",
                            reason_code,
                            "recovery verification requires an authorized successful remediation run",
                        )
                    )
                    events = self._events(session_key, int(user_id))
                    continue
            blocked = self._blocked_step_reason(step)
            if blocked is not None:
                reason_code, reason = blocked
                results.append(
                    self._persist_auto_skip(
                        session_key,
                        int(user_id),
                        step,
                        "need_action",
                        reason_code,
                        reason,
                    )
                )
                events = self._events(session_key, int(user_id))
                continue
            if step.risk_level in {"high", "forbidden"}:
                results.append(
                    self._persist_auto_skip(
                        session_key,
                        int(user_id),
                        step,
                        "deny",
                        "automatic_risk_denied",
                        "automatic diagnosis does not execute high or forbidden risk actions",
                    )
                )
                events = self._events(session_key, int(user_id))
                continue
            event = self.execute(
                session_key,
                step.action_id,
                confirmed=False,
                user_id=int(user_id),
            )
            results.append(event)
            events = self._events(session_key, int(user_id))
            if event.event_type == "need_confirmation" or event.event_type == "tool_start" or event.status == "running":
                break
        return results

    def has_pending_confirmation(self, session_id: str, action_id: str, user_id: int) -> bool:
        session = self._session_store.get_session(session_id, user_id=user_id)
        if not session or session.get("scope_corrupt"):
            return False
        events = self._events(session_id, user_id)
        try:
            _, plan_sequence = self._latest_plan(events, session_id)
        except ValueError:
            return False
        return self._latest_waiting(events, action_id, after_sequence=plan_sequence) is not None

    def _execute_locked(
        self,
        session_id: str,
        action_id: str,
        confirmed: bool,
        user_id: int,
        *,
        expected_source_id: Optional[str] = None,
    ) -> AgentEvent:
        session = self._session_store.get_session(session_id, user_id=user_id)
        if not session:
            raise PermissionError("session not found or not owned by user")
        if session.get("scope_corrupt"):
            raise ValueError("session scope is corrupt")
        if str(session.get("status") or "active").lower() == "closed":
            raise ValueError("session is closed")

        events = self._events(session_id, user_id)
        try:
            plan, plan_sequence = self._latest_plan(events, session_id)
        except ValueError as exc:
            if str(exc) == "persisted plan is corrupt":
                return self._persist_plan_rejection(
                    session_id,
                    user_id,
                    action_id,
                    "corrupt_plan",
                    "persisted diagnosis plan is corrupt",
                )
            raise
        step = next((item for item in plan.steps if item.action_id == action_id), None)
        if step is None:
            raise ValueError("unknown or stale action_id")
        if action_intent(step) == "recovery_verification":
            ready, reason_code = self._recovery_verification.ready(
                session_id, user_id, plan,
            )
            if not ready:
                return self._persist_auto_skip(
                    session_id,
                    user_id,
                    step,
                    "need_action",
                    reason_code,
                    "recovery verification requires an authorized successful remediation run",
                )
        if expected_source_id is not None and (
            step.execution_source != "mcp_tool"
            or str(step.source_id) != expected_source_id
        ):
            return AgentEvent(
                "failed",
                {
                    "reason_code": "mcp_tool_identity_mismatch",
                    "message": "MCP registration does not own the persisted action",
                },
                session_id=session_id,
                status="failed",
                role_key=step.role_key,
                action_id=step.action_id,
                plan_step_id=step.plan_step_id,
                hypothesis_id=step.hypothesis_id,
            )

        stable_scope = self._load_stable_scope(session)
        if plan.scope_key != stable_scope.stable_key():
            return self._persist_rejection(
                session_id,
                user_id,
                step,
                "stale_plan",
                "plan no longer matches the persisted stable scope",
            )
        refreshed_scope = self._scope_resolver.resolve(stable_scope, user_id)
        refreshed_scope = DiagnosisScope.from_dict(refreshed_scope.to_dict())
        if refreshed_scope.stable_key() != stable_scope.stable_key():
            return self._persist_rejection(
                session_id,
                user_id,
                step,
                "stable_scope_changed",
                "runtime refresh changed the stable scope",
            )

        role = self._registry.get_role(step.role_key)
        if role is None or not self._role_supports_scope(role, stable_scope.scope_type):
            return self._persist_rejection(
                session_id,
                user_id,
                step,
                "role_unavailable",
                "published role declaration is unavailable",
            )
        option = self._registry.find_candidate(
            step.execution_source,
            step.source_id,
            refreshed_scope,
            role,
            user_id,
        )
        if option is None:
            if action_intent(step) == "remediation":
                return self._persist_auto_skip(
                    session_id,
                    user_id,
                    step,
                    "need_action",
                    "option_missing",
                    "registered remediation capability is unavailable",
                )
            return self._persist_rejection(
                session_id,
                user_id,
                step,
                "option_missing",
                "registered capability option is unavailable",
            )

        try:
            validated_params = validate_capability_params(
                step.to_dict()["params"],
                getattr(option, "parameters_schema", {}),
            )
        except (TypeError, ValueError) as exc:
            return self._persist_rejection(
                session_id,
                user_id,
                step,
                "invalid_parameters",
                f"persisted action parameters do not match the current capability schema: {exc}",
            )

        attempt = self._current_attempt(events, action_id, plan_sequence)
        terminal = self._latest_terminal(
            events,
            action_id,
            after_sequence=plan_sequence,
            attempt=attempt,
        )
        if terminal is not None:
            return self._public_event(terminal)
        waiting = self._latest_waiting(
            events,
            action_id,
            after_sequence=plan_sequence,
            attempt=attempt,
        )
        if not confirmed and waiting is not None:
            return self._public_event(waiting)
        running = self._latest_running(
            events,
            action_id,
            after_sequence=plan_sequence,
            attempt=attempt,
        )
        if running is not None:
            return self._running_or_reconciliation(
                session_id,
                user_id,
                plan.plan_id,
                action_id,
                running,
                attempt,
            )
        blocked = self._blocked_step_reason(step)
        if blocked is not None:
            reason_code, reason = blocked
            return self._persist_auto_skip(
                session_id,
                user_id,
                step,
                "need_action",
                reason_code,
                reason,
            )
        if confirmed and waiting is None and self._requires_confirmation(step):
            return self._persist_rejection(
                session_id,
                user_id,
                step,
                "confirmation_not_pending",
                "action has no current pending confirmation",
            )

        action = self._action_from_step(
            step,
            session_id,
            refreshed_scope,
            plan.plan_id,
            validated_params,
            attempt,
        )
        if confirmed and self._requires_confirmation(step):
            token = self._confirmation_token(waiting)
            if not token:
                return self._persist_rejection(
                    session_id,
                    user_id,
                    step,
                    "confirmation_missing",
                    "server-side confirmation token is unavailable",
                )
            action["confirmation"] = {"token": token}

        decision = self._safety_gate.evaluate(action, refreshed_scope, user_id)
        if decision.status != "allow":
            return self._persist_decision(
                session_id,
                user_id,
                plan.plan_id,
                step,
                action,
                decision,
                attempt,
            )

        tool_start = AgentEvent(
            "tool_start",
            {"action": self._public_action(action), "attempt": attempt},
            session_id=session_id,
            status="running",
            role_key=step.role_key,
            hypothesis_id=step.hypothesis_id,
            plan_step_id=step.plan_step_id,
            action_id=step.action_id,
        )
        claim_action = getattr(self._session_store, "claim_action", None)
        if not callable(claim_action):
            return self._persist_rejection(
                session_id,
                user_id,
                step,
                "claim_unavailable",
                "durable action claim is unavailable",
            )
        claim = claim_action(
            session_id,
            user_id,
            plan.plan_id,
            step.action_id,
            tool_start,
        )
        claim_status = claim.get("status") if isinstance(claim, dict) else "invalid"
        if claim_status == "already_claimed":
            return self._public_event(claim.get("event") or {})
        if claim_status != "claimed":
            if claim_status == "invalid_plan":
                return self._persist_plan_rejection(
                    session_id,
                    user_id,
                    step.action_id,
                    "corrupt_plan",
                    "persisted diagnosis plan is corrupt",
                )
            return self._persist_rejection(
                session_id,
                user_id,
                step,
                "action_claim_rejected",
                "persisted action claim was rejected",
            )
        run_id = ""
        try:
            result_event = self._bridge_execute(action, user_id, decision)
            if not isinstance(result_event, AgentEvent):
                raise ValueError("Task Center Bridge returned an invalid event")
            run_id = str(result_event.run_id or result_event.payload.get("run_id") or "")
            intent = action_intent(step)
            remediation_run_id = ""
            verification_run_id = ""
            if intent == "remediation" and run_id:
                remediation_run_id = run_id
            elif intent == "recovery_verification":
                remediation_run_id = self._recovery_verification.successful_remediation_run(
                    session_id, user_id, plan,
                )
                verification_run_id = run_id
            if result_event.event_type == "tool_start" and result_event.status == "running":
                if not run_id:
                    raise ValueError("Task Center running execution did not return run_id")
                bind_action_run = getattr(self._session_store, "bind_action_run", None)
                if not callable(bind_action_run):
                    raise ValueError("durable action run binding is unavailable")
                bound = bind_action_run(
                    session_id,
                    user_id,
                    step.action_id,
                    AgentEvent(
                        "tool_start",
                        {
                            **deepcopy(result_event.payload or {}),
                            "remediation_run_id": remediation_run_id,
                            "verification_run_id": verification_run_id,
                        },
                        session_id=session_id,
                        status="running",
                        role_key=step.role_key,
                        run_id=run_id,
                        hypothesis_id=step.hypothesis_id,
                        plan_step_id=step.plan_step_id,
                        action_id=step.action_id,
                    ),
                )
                return self._public_event(bound)
            if result_event.event_type != "evidence" or not run_id:
                raise ValueError("Task Center execution did not return run_id")
            bind_action_run = getattr(self._session_store, "bind_action_run", None)
            if not callable(bind_action_run):
                raise ValueError("durable action run binding is unavailable")
            bind_action_run(
                session_id,
                user_id,
                step.action_id,
                AgentEvent(
                    "tool_start",
                    {"run_id": run_id, "attempt": attempt},
                    session_id=session_id,
                    status="running",
                    role_key=step.role_key,
                    run_id=run_id,
                    hypothesis_id=step.hypothesis_id,
                    plan_step_id=step.plan_step_id,
                    action_id=step.action_id,
                ),
            )
            payload = deepcopy(result_event.payload or {})
            payload.update(
                {
                    "run_id": run_id,
                    "action_id": step.action_id,
                    "plan_step_id": step.plan_step_id,
                    "hypothesis_id": step.hypothesis_id,
                    "attempt": attempt,
                    "remediation_run_id": remediation_run_id,
                    "verification_run_id": verification_run_id,
                }
            )
            evidence = AgentEvent(
                "evidence",
                payload,
                session_id=session_id,
                status=result_event.status,
                role_key=step.role_key,
                run_id=run_id,
                hypothesis_id=step.hypothesis_id,
                plan_step_id=step.plan_step_id,
                action_id=step.action_id,
            )
            self._session_store.append_event(session_id, evidence, user_id=user_id)
            if intent == "recovery_verification" and result_event.status == "completed":
                binder = getattr(self._session_store, "bind_recovery_verification", None)
                if not callable(binder):
                    raise ValueError("durable recovery run binding is unavailable")
                binder(
                    session_id,
                    user_id,
                    remediation_action_id=remediation_step(plan).action_id,
                    verification_action_id=step.action_id,
                    remediation_run_id=remediation_run_id,
                    verification_run_id=verification_run_id,
                )
            return self._public_event(evidence)
        except Exception as exc:
            log.exception(
                "Task Center execution failed for session=%s action=%s plan_step=%s run_id=%s",
                session_id,
                step.action_id,
                step.plan_step_id,
                run_id,
            )
            failed = AgentEvent(
                "failed",
                {
                    "reason_code": "execution_failed",
                    "reason": "Task Center execution failed",
                    "action": self._public_action(action),
                    "attempt": attempt,
                },
                session_id=session_id,
                status="failed",
                role_key=step.role_key,
                hypothesis_id=step.hypothesis_id,
                plan_step_id=step.plan_step_id,
                action_id=step.action_id,
            )
            self._session_store.append_event(session_id, failed, user_id=user_id)
            return self._public_event(failed)

    def _bridge_execute(self, action: dict[str, Any], user_id: int, decision: SafetyDecision) -> AgentEvent:
        authorized = getattr(self._bridge, "execute_authorized_action", None)
        if authorized is not None:
            return authorized(action, user_id, decision)
        execute = getattr(self._bridge, "execute_task_action")
        try:
            parameters = inspect.signature(execute).parameters
            if "decision" in parameters:
                return execute(action, user_id, decision=decision)
        except (TypeError, ValueError):
            pass
        return execute(action, user_id)

    def _persist_decision(
        self,
        session_id: str,
        user_id: int,
        plan_id: str,
        step: PlanStep,
        action: dict[str, Any],
        decision: SafetyDecision,
        attempt: int,
    ) -> AgentEvent:
        payload = decision.to_dict()
        confirmation = dict(payload.get("confirmation") or {})
        token = confirmation.pop("token", "")
        authoritative_confirmation = getattr(decision, "confirmation", {})
        if not token and isinstance(authoritative_confirmation, dict):
            token = authoritative_confirmation.get("token", "")
        payload["confirmation"] = confirmation
        payload["reason"] = decision.message
        payload["action"] = self._public_action(action)
        payload["attempt"] = int(attempt)
        if decision.required_action:
            payload["action_required"] = dict(decision.required_action)
        if decision.status == "need_confirmation" and not token:
            payload["reason_code"] = decision.reason_code
        internal_payload = deepcopy(payload)
        if token:
            internal_payload["_internal_confirmation_token"] = token
        event = AgentEvent(
            decision.status,
            internal_payload,
            session_id=session_id,
            status="pending" if decision.status == "need_confirmation" else "completed",
            role_key=step.role_key,
            hypothesis_id=step.hypothesis_id,
            plan_step_id=step.plan_step_id,
            action_id=step.action_id,
        )
        claim_action = getattr(self._session_store, "claim_action", None)
        if not callable(claim_action):
            raise ValueError("durable action claim is unavailable")
        claim = claim_action(
            session_id,
            user_id,
            plan_id,
            step.action_id,
            event,
        )
        if claim.get("status") in {"claimed", "already_claimed"} and claim.get("event"):
            return self._public_event(claim["event"])
        raise ValueError("safety decision action claim failed")

    def _persist_rejection(
        self,
        session_id: str,
        user_id: int,
        step: PlanStep,
        reason_code: str,
        reason: str,
    ) -> AgentEvent:
        event = AgentEvent(
            "deny",
            {
                "status": "deny",
                "reason_code": reason_code,
                "reason": reason,
                "action": {
                    "action_id": step.action_id,
                    "plan_step_id": step.plan_step_id,
                    "hypothesis_id": step.hypothesis_id,
                    "role_key": step.role_key,
                    "execution_source": step.execution_source,
                    "source_id": step.source_id,
                },
            },
            session_id=session_id,
            status="completed",
            role_key=step.role_key,
            hypothesis_id=step.hypothesis_id,
            plan_step_id=step.plan_step_id,
            action_id=step.action_id,
        )
        self._session_store.append_event(session_id, event, user_id=user_id)
        return self._public_event(event)

    def _persist_plan_rejection(
        self,
        session_id: str,
        user_id: int,
        action_id: str,
        reason_code: str,
        reason: str,
    ) -> AgentEvent:
        event = AgentEvent(
            "deny",
            {
                "status": "deny",
                "reason_code": reason_code,
                "reason": reason,
                "action": {"action_id": action_id},
            },
            session_id=session_id,
            status="completed",
            action_id=action_id,
        )
        self._session_store.append_event(session_id, event, user_id=user_id)
        return self._public_event(event)

    def _persist_auto_skip(
        self,
        session_id: str,
        user_id: int,
        step: PlanStep,
        event_type: str,
        reason_code: str,
        reason: str,
    ) -> AgentEvent:
        lock = self._action_lock(session_id, step.action_id)
        with lock:
            events = self._events(session_id, user_id)
            plan, plan_sequence = self._latest_plan(events, session_id)
            current_step = next(
                (item for item in plan.steps if item.action_id == step.action_id),
                None,
            )
            if current_step is None:
                raise ValueError("unknown or stale action_id")
            terminal = self._latest_terminal(
                events,
                step.action_id,
                after_sequence=plan_sequence,
            )
            if terminal is not None:
                return self._public_event(terminal)
            waiting = self._latest_waiting(
                events,
                step.action_id,
                after_sequence=plan_sequence,
            )
            if waiting is not None:
                return self._public_event(waiting)
            event = AgentEvent(
                event_type,
                {
                    "status": event_type,
                    "reason_code": reason_code,
                    "reason": reason,
                    "attempt": self._current_attempt(
                        events,
                        current_step.action_id,
                        plan_sequence,
                    ),
                    "action": {
                        "action_id": current_step.action_id,
                        "plan_step_id": current_step.plan_step_id,
                        "hypothesis_id": current_step.hypothesis_id,
                        "role_key": current_step.role_key,
                        "execution_source": current_step.execution_source,
                        "source_id": current_step.source_id,
                    },
                },
                session_id=session_id,
                status="completed",
                role_key=current_step.role_key,
                hypothesis_id=current_step.hypothesis_id,
                plan_step_id=current_step.plan_step_id,
                action_id=current_step.action_id,
            )
            claim_method = getattr(self._session_store, "claim_action", None)
            if callable(claim_method):
                claim = claim_method(
                    session_id,
                    user_id,
                    plan.plan_id,
                    current_step.action_id,
                    event,
                )
                if claim.get("status") in {"claimed", "already_claimed"} and claim.get("event"):
                    return self._public_event(claim["event"])
                raise ValueError("automatic action claim failed")
            self._session_store.append_event(session_id, event, user_id=user_id)
            return self._public_event(event)

    @staticmethod
    def _blocked_step_reason(step: PlanStep) -> Optional[tuple[str, str]]:
        if step.execution_state != "blocked":
            return None
        return step.blocking_reason_code, "CPU diagnostic step is blocked by the authoritative plan"

    def _events(self, session_id: str, user_id: int) -> list[dict[str, Any]]:
        def paged(after_sequence: int = 0) -> list[dict[str, Any]]:
            events = []
            cursor = max(0, int(after_sequence))
            while True:
                batch = self._session_store.list_events(
                    session_id,
                    user_id=user_id,
                    after_sequence=cursor,
                    limit=5000,
                )
                if not batch:
                    return events
                events.extend(batch)
                next_cursor = int(batch[-1].get("sequence_no") or cursor)
                if next_cursor <= cursor or len(batch) < 5000:
                    return events
                cursor = next_cursor

        current_plan_events = getattr(self._session_store, "list_current_plan_events", None)
        if callable(current_plan_events):
            return current_plan_events(session_id, user_id=user_id)
        recent_events = getattr(self._session_store, "list_recent_events", None)
        if callable(recent_events):
            latest_plan = recent_events(
                session_id,
                user_id=user_id,
                limit=1,
                event_type="plan",
            )
            if latest_plan:
                plan_sequence = int(latest_plan[-1].get("sequence_no") or 0)
                return paged(max(0, plan_sequence - 1))
            return paged()
        return paged()

    def _latest_plan(
        self,
        events: list[dict[str, Any]],
        session_id: str,
    ) -> tuple[DiagnosisPlan, int]:
        plan_event = next((event for event in reversed(events) if event.get("type") == "plan"), None)
        if plan_event is None or plan_event.get("status") == "corrupt":
            raise ValueError("no active persisted plan exists")
        payload = plan_event.get("payload") if isinstance(plan_event.get("payload"), dict) else {}
        plan_payload = payload.get("plan") if isinstance(payload.get("plan"), dict) else payload
        try:
            plan = DiagnosisPlan.from_dict(plan_payload)
        except (TypeError, ValueError) as exc:
            raise ValueError("persisted plan is corrupt") from exc
        if plan.session_id != session_id or not plan.scope_key:
            raise ValueError("persisted plan is corrupt")
        if plan.status != "active":
            raise ValueError("no active persisted plan exists")
        return plan, int(plan_event.get("sequence_no") or 0)

    @classmethod
    def _latest_terminal(
        cls,
        events: list[dict[str, Any]],
        action_id: str,
        after_sequence: int = 0,
        attempt: Optional[int] = None,
    ) -> Optional[dict[str, Any]]:
        for event in reversed(events):
            if int(event.get("sequence_no") or 0) <= after_sequence:
                continue
            if event.get("action_id") != action_id:
                continue
            if event.get("type") in {
                "confirmation",
                "action_retry",
                "action_reconciliation_confirmed",
            }:
                continue
            if attempt is not None and cls._event_attempt(
                events,
                event,
                action_id,
                after_sequence,
            ) != attempt:
                continue
            if event.get("type") == "need_confirmation":
                return None
            if event.get("type") in {
                "evidence",
                "deny",
                "need_action",
                "failed",
                "cancelled",
            }:
                return event
            return None
        return None

    @classmethod
    def _latest_running(
        cls,
        events: list[dict[str, Any]],
        action_id: str,
        after_sequence: int = 0,
        attempt: Optional[int] = None,
    ) -> Optional[dict[str, Any]]:
        for event in reversed(events):
            if int(event.get("sequence_no") or 0) <= after_sequence:
                continue
            if event.get("action_id") != action_id:
                continue
            if event.get("type") in {
                "confirmation",
                "action_retry",
                "action_reconciliation_confirmed",
            }:
                continue
            if attempt is not None and cls._event_attempt(
                events,
                event,
                action_id,
                after_sequence,
            ) != attempt:
                continue
            if event.get("type") == "tool_start" and event.get("status") == "running":
                return event
            return None
        return None

    @classmethod
    def _latest_waiting(
        cls,
        events: list[dict[str, Any]],
        action_id: str,
        after_sequence: int = 0,
        attempt: Optional[int] = None,
    ) -> Optional[dict[str, Any]]:
        for event in reversed(events):
            if int(event.get("sequence_no") or 0) <= after_sequence:
                continue
            if event.get("action_id") != action_id:
                continue
            if event.get("type") in {
                "confirmation",
                "action_retry",
                "action_reconciliation_confirmed",
            }:
                continue
            if attempt is not None and cls._event_attempt(
                events,
                event,
                action_id,
                after_sequence,
            ) != attempt:
                continue
            if event.get("type") == "need_confirmation":
                return event
            if event.get("type") in {
                "tool_start",
                "evidence",
                "deny",
                "need_action",
                "failed",
                "cancelled",
            }:
                return None
        return None

    @classmethod
    def _current_attempt(
        cls,
        events: list[dict[str, Any]],
        action_id: str,
        plan_sequence: int,
    ) -> int:
        attempt = 1
        for event in events:
            if int(event.get("sequence_no") or 0) <= plan_sequence:
                continue
            if event.get("action_id") != action_id or event.get("type") != "action_retry":
                continue
            payload = event.get("payload") if isinstance(event.get("payload"), dict) else {}
            try:
                attempt = max(attempt, int(payload.get("attempt") or 1))
            except (TypeError, ValueError):
                continue
        return attempt

    @classmethod
    def _event_attempt(
        cls,
        events: list[dict[str, Any]],
        event: dict[str, Any],
        action_id: str,
        plan_sequence: int,
    ) -> int:
        payload = event.get("payload") if isinstance(event.get("payload"), dict) else {}
        try:
            explicit = int(payload.get("attempt") or 0)
        except (TypeError, ValueError):
            explicit = 0
        if explicit > 0:
            return explicit
        attempt = 1
        event_sequence = int(event.get("sequence_no") or 0)
        for marker in events:
            sequence_no = int(marker.get("sequence_no") or 0)
            if sequence_no <= plan_sequence or sequence_no > event_sequence:
                continue
            if marker.get("action_id") != action_id or marker.get("type") != "action_retry":
                continue
            marker_payload = marker.get("payload") if isinstance(marker.get("payload"), dict) else {}
            try:
                attempt = max(attempt, int(marker_payload.get("attempt") or 1))
            except (TypeError, ValueError):
                continue
        return attempt

    @staticmethod
    def _is_retryable_terminal(event: dict[str, Any]) -> bool:
        if event.get("type") == "failed":
            return True
        if event.get("type") == "need_action":
            payload = event.get("payload") if isinstance(event.get("payload"), dict) else {}
            return payload.get("reason_code") == "action_claim_reconciliation_required"
        if event.get("type") != "evidence":
            return False
        failed = {"failed", "cancelled", "corrupt", "error", "timeout", "unavailable", "partial"}
        if str(event.get("status") or "").lower() in failed:
            return True
        payload = event.get("payload") if isinstance(event.get("payload"), dict) else {}
        if str(payload.get("status") or "").lower() in failed:
            return True
        evidence_items = payload.get("evidence_items")
        return isinstance(evidence_items, list) and any(
            isinstance(item, dict) and str(item.get("status") or "").lower() in failed
            for item in evidence_items
        )

    def _running_or_reconciliation(
        self,
        session_id: str,
        user_id: int,
        plan_id: str,
        action_id: str,
        running: dict[str, Any],
        attempt: int,
    ) -> AgentEvent:
        payload = running.get("payload") if isinstance(running.get("payload"), dict) else {}
        if str(running.get("run_id") or payload.get("run_id") or ""):
            return self._public_event(running)
        marker = getattr(self._session_store, "mark_action_reconciliation_required", None)
        if not callable(marker):
            return self._public_event(running)
        result = marker(
            session_id,
            user_id,
            plan_id,
            action_id,
            int(running.get("sequence_no") or 0),
            int(attempt),
            stale_after_seconds=self._claim_stale_seconds,
        )
        if result.get("status") in {"marked", "existing"} and result.get("event"):
            return self._public_event(result["event"])
        return self._public_event(running)

    @staticmethod
    def _confirmation_token(event: Optional[dict[str, Any]]) -> str:
        if not event:
            return ""
        payload = event.get("payload") if isinstance(event.get("payload"), dict) else {}
        token = payload.get("_internal_confirmation_token")
        return token if isinstance(token, str) else ""

    @staticmethod
    def _load_stable_scope(session: dict[str, Any]) -> DiagnosisScope:
        try:
            return DiagnosisScope.from_dict(session["scope"])
        except (KeyError, TypeError, ValueError) as exc:
            raise ValueError("session scope is corrupt") from exc

    @staticmethod
    def _step_capability_name(step: PlanStep) -> str:
        if step.execution_source == "mcp_tool" and step.source_id.count(":") == 1:
            registration_id, tool_name = (
                part.strip() for part in step.source_id.split(":", 1)
            )
            if registration_id and tool_name:
                return tool_name
        return step.source_id

    @staticmethod
    def _role_supports_scope(role: Any, scope_type: str) -> bool:
        supports_scope = getattr(role, "supports_scope", None)
        if callable(supports_scope):
            return bool(supports_scope(scope_type))
        return scope_type in tuple(getattr(role, "supported_scope_types", ()) or ())

    @staticmethod
    def _requires_confirmation(step: PlanStep) -> bool:
        return bool(step.requires_confirmation or action_intent(step) == "remediation")

    @staticmethod
    def _action_from_step(
        step: PlanStep,
        session_id: str,
        scope: DiagnosisScope,
        plan_id: str,
        params: Optional[dict[str, Any]] = None,
        attempt: int = 1,
    ) -> dict[str, Any]:
        target = scope.to_dict()
        params = params if params is not None else step.to_dict()["params"]
        return {
            "session_id": session_id,
            "plan_id": plan_id,
            "action_id": step.action_id,
            "attempt": int(attempt),
            "execution_key": f"{session_id}:{step.plan_step_id}:{int(attempt)}",
            "plan_step_id": step.plan_step_id,
            "hypothesis_id": step.hypothesis_id,
            "role_key": step.role_key,
            "source": step.execution_source,
            "execution_source": step.execution_source,
            "source_id": step.source_id,
            "params": params,
            "requires_confirmation": step.requires_confirmation or action_intent(step) == "remediation",
            "timeout_seconds": step.timeout_seconds,
            "evidence_expectation": list(step.evidence_expectation),
            "target": target,
            "scope": target,
        }

    @staticmethod
    def _public_action(action: dict[str, Any]) -> dict[str, Any]:
        allowed = {
            "session_id",
            "plan_id",
            "action_id",
            "plan_step_id",
            "hypothesis_id",
            "role_key",
            "source",
            "execution_source",
            "source_id",
            "params",
            "timeout_seconds",
            "evidence_expectation",
            "attempt",
            "execution_key",
        }
        return {key: deepcopy(value) for key, value in action.items() if key in allowed}

    def _public_event(self, event: Any) -> AgentEvent:
        if isinstance(event, AgentEvent):
            payload = self._redact_payload(event.payload)
            return AgentEvent(
                event.event_type,
                payload,
                session_id=event.session_id,
                status=event.status,
                role_key=event.role_key,
                run_id=event.run_id,
                hypothesis_id=event.hypothesis_id,
                plan_step_id=event.plan_step_id,
                action_id=event.action_id,
                round_index=event.round_index,
                sequence_no=event.sequence_no,
                created_at=event.created_at,
            )
        payload = event.get("payload") if isinstance(event, dict) else {}
        return AgentEvent(
            event.get("type", "failed"),
            self._redact_payload(payload),
            session_id=event.get("session_id", ""),
            status=event.get("status", "pending"),
            role_key=event.get("role_key", ""),
            run_id=event.get("run_id", ""),
            hypothesis_id=event.get("hypothesis_id", ""),
            plan_step_id=event.get("plan_step_id", ""),
            action_id=event.get("action_id", ""),
            sequence_no=event.get("sequence_no", 0),
            created_at=event.get("created_at") or "",
        )

    @classmethod
    def _redact_payload(cls, value: Any) -> Any:
        if isinstance(value, dict):
            redacted = {}
            for key, child in value.items():
                key_text = str(key)
                normalized = normalize_security_key(key_text)
                if key_text.startswith("_internal_") or normalized.startswith("internal_") or normalized in {"binding_hash", "canonical_draft", "task_definition_draft", "connection_id"}:
                    continue
                if isinstance(child, str):
                    redacted[key] = sanitize_problem_text(child)
                else:
                    redacted[key] = cls._redact_payload(child)
            return redacted
        if isinstance(value, list):
            return [cls._redact_payload(child) for child in value]
        return value

    @classmethod
    def _action_lock(cls, session_id: str, action_id: str) -> threading.Lock:
        key = (session_id, action_id)
        with cls._locks_guard:
            return cls._locks.setdefault(key, threading.RLock())
