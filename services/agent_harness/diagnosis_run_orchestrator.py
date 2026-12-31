from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import datetime
from typing import Any, Mapping, Optional

from .contracts import AgentEvent, DiagnosisPlan
from .diagnosis_planning_service import PlanGenerationInProgress
from .memory_candidate_extractor import MemoryCandidateError
from .report_context import ReportContextError, load_current_plan
from .recovery_verification import RecoveryVerificationService, remediation_step, verification_step
from .report_writer import (
    ReportConflictError,
    ReportDataCorruptError,
    ReportGenerationError,
    ReportNotFoundError,
)


RUN_TRIGGERS = frozenset(
    {
        "start", "resume", "retry_failed", "confirmation_granted",
        "task_run_updated", "supplemental_evidence",
    }
)
TERMINAL_ACTION_EVENTS = frozenset(
    {"evidence", "deny", "need_action", "failed", "cancelled"}
)
GAP_ACTION_EVENTS = frozenset({"deny", "need_action", "failed", "cancelled"})


@dataclass(frozen=True)
class DiagnosisRunState:
    session_id: str
    state: str
    plan_id: str = ""
    last_sequence_no: int = 0
    current_action_id: str = ""
    run_id: str = ""
    remediation_run_id: str = ""
    verification_run_id: str = ""
    reason_code: str = ""
    required_action: str = ""
    report_id: str = ""
    memory_candidate_ids: tuple[str, ...] = ()
    progressed: bool = False
    retryable: bool = True
    gaps: tuple[dict[str, Any], ...] = ()

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["memory_candidate_ids"] = list(self.memory_candidate_ids)
        data["gaps"] = [dict(item) for item in self.gaps]
        return data


class DiagnosisRunOrchestrator:
    def __init__(
        self,
        *,
        session_store: Any,
        planning_service: Any,
        action_executor: Any,
        report_writer: Any,
        memory_extractor: Any,
    ) -> None:
        self._session_store = session_store
        self._planning_service = planning_service
        self._action_executor = action_executor
        self._report_writer = report_writer
        self._memory_extractor = memory_extractor
        self._recovery_verification = RecoveryVerificationService(session_store)

    def advance(
        self,
        session_id: str,
        user_id: int,
        *,
        trigger: str = "start",
        selected_role_key: Optional[str] = None,
        replan_evidence_ids: tuple[str, ...] = (),
        retry_sequence: Optional[int] = None,
    ) -> DiagnosisRunState:
        trigger_name = str(trigger or "").strip().lower()
        if trigger_name not in RUN_TRIGGERS:
            raise ValueError("unsupported diagnosis run trigger")
        session = self._session_store.get_session(session_id, user_id=int(user_id))
        if not session:
            raise PermissionError("session not found or not owned by user")
        if session.get("scope_corrupt"):
            return self._state(
                session_id,
                "invalidated",
                reason_code="corrupt_session_scope",
                retryable=False,
            )
        if str(session.get("status") or "active").lower() == "closed":
            return self._state(
                session_id,
                "invalidated",
                reason_code="session_closed",
                retryable=False,
            )

        initial_events = self._current_events(session_id, int(user_id))
        initial_sequence = self._last_persisted_sequence(
            session_id,
            int(user_id),
            initial_events,
        )
        try:
            planning_kwargs: dict[str, Any] = {"selected_role_key": selected_role_key}
            if replan_evidence_ids:
                planning_kwargs["replan_evidence_ids"] = tuple(replan_evidence_ids)
            planning = self._planning_service.ensure_plan(
                session_id,
                int(user_id),
                **planning_kwargs,
            )
            plan = planning.plan
            if not isinstance(plan, DiagnosisPlan):
                raise ValueError("planning service returned an invalid plan")
            if not plan.steps:
                return self._state(
                    session_id,
                    "invalidated",
                    plan_id=plan.plan_id,
                    last_sequence_no=initial_sequence,
                    reason_code="empty_diagnosis_plan",
                    retryable=False,
                )
            metadata = plan.metadata if isinstance(plan.metadata, Mapping) else {}
            recovery_required = bool(metadata.get("recovery_verification_required")) or (
                verification_step(plan) is not None
            )
            if recovery_required and remediation_step(plan) is None:
                return self._state(
                    session_id,
                    "need_action",
                    plan_id=plan.plan_id,
                    last_sequence_no=initial_sequence,
                    reason_code="remediation_capability_unavailable",
                    required_action="register_remediation_capability",
                    progressed=False,
                    retryable=False,
                )
            before_execution_events = self._current_events(session_id, int(user_id))
            before_execution_sequence = self._last_persisted_sequence(
                session_id,
                int(user_id),
                before_execution_events,
            )
            execution_events = self._action_executor.advance_current_plan(
                session_id,
                int(user_id),
                retry_failed=trigger_name == "retry_failed",
                **({"retry_sequence": retry_sequence} if retry_sequence is not None else {}),
            )
            _, events, plan_event, persisted_plan = load_current_plan(
                self._session_store,
                session_id,
                int(user_id),
            )
        except PlanGenerationInProgress:
            return self._state(
                session_id,
                "planning",
                last_sequence_no=initial_sequence,
                required_action="wait_for_plan",
                progressed=False,
            )
        except ReportContextError as exc:
            return self._state(
                session_id,
                "invalidated",
                reason_code=str(exc),
                retryable=False,
            )

        plan_sequence = int(plan_event.get("sequence_no") or 0)
        execution_progressed = self._last_sequence(events) > before_execution_sequence
        action_events = self._latest_action_events(events, plan_sequence)
        waiting = self._first_event(persisted_plan, action_events, "need_confirmation")
        if waiting is not None:
            return self._event_state(
                session_id,
                persisted_plan,
                events,
                waiting,
                "need_confirmation",
                progressed=bool(getattr(planning, "created", False) or execution_progressed),
                required_action="confirm_action",
            )
        running = self._first_running(persisted_plan, action_events)
        if running is not None:
            return self._event_state(
                session_id,
                persisted_plan,
                events,
                running,
                "waiting_run",
                progressed=bool(getattr(planning, "created", False) or execution_progressed),
                required_action="wait_for_task_run",
            )

        unresolved_steps = [
            step
            for step in persisted_plan.steps
            if action_events.get(step.action_id, {}).get("type") not in TERMINAL_ACTION_EVENTS
        ]
        if unresolved_steps:
            if verification_step(persisted_plan) is not None and unresolved_steps[0].action_id == verification_step(persisted_plan).action_id:
                _, reason = self._recovery_verification.ready(
                    session_id, int(user_id), persisted_plan,
                )
                return self._state(
                    session_id,
                    "need_action",
                    plan_id=persisted_plan.plan_id,
                    last_sequence_no=self._last_sequence(events),
                    current_action_id=unresolved_steps[0].action_id,
                    reason_code=reason or "remediation_not_successful",
                    required_action="complete_authorized_remediation",
                    progressed=bool(getattr(planning, "created", False) or execution_progressed),
                    retryable=False,
                )
            return self._state(
                session_id,
                "executing",
                plan_id=persisted_plan.plan_id,
                last_sequence_no=self._last_sequence(events),
                current_action_id=unresolved_steps[0].action_id,
                progressed=bool(getattr(planning, "created", False) or execution_progressed),
            )

        terminal_events = [
            action_events[step.action_id]
            for step in persisted_plan.steps
            if step.action_id in action_events
        ]
        gap_events = [item for item in terminal_events if self._is_gap_event(item)]
        evidence_events = [item for item in terminal_events if self._is_success_evidence(item)]
        if recovery_required and (
            gap_events or any(not self._is_success_evidence(item) for item in terminal_events)
        ):
            gap = gap_events[0] if gap_events else terminal_events[0]
            return self._event_state(
                session_id,
                persisted_plan,
                events,
                gap,
                "need_action",
                progressed=bool(getattr(planning, "created", False) or execution_progressed),
                required_action="resolve_recovery_gap",
                reason_code=str((gap.get("payload") or {}).get("reason_code") or "recovery_not_verified"),
                retryable=True,
            )

        if gap_events and not evidence_events:
            gap = gap_events[0]
            retry_failed_action = gap.get("type") in {"failed", "evidence"}
            return self._event_state(
                session_id,
                persisted_plan,
                events,
                gap,
                "need_action",
                progressed=bool(getattr(planning, "created", False) or execution_progressed),
                required_action=(
                    "retry_failed_action"
                    if retry_failed_action
                    else "resolve_diagnosis_gap"
                ),
                retryable=retry_failed_action,
            )

        report, report_created, report_status = self._ensure_report(
            session_id,
            int(user_id),
        )
        if report_status == "in_progress":
            refreshed_events = self._current_events(session_id, int(user_id))
            return self._state(
                session_id,
                "reporting",
                plan_id=persisted_plan.plan_id,
                last_sequence_no=self._last_persisted_sequence(
                    session_id,
                    int(user_id),
                    refreshed_events,
                ),
                report_id=str(report.get("report_id") or ""),
                required_action="wait_for_report",
                progressed=bool(
                    getattr(planning, "created", False) or execution_progressed
                ),
            )
        if not report:
            refreshed_events = self._current_events(session_id, int(user_id))
            return self._state(
                session_id,
                "failed",
                plan_id=persisted_plan.plan_id,
                last_sequence_no=self._last_persisted_sequence(
                    session_id,
                    int(user_id),
                    refreshed_events,
                ),
                reason_code="report_generation_failed",
                progressed=bool(getattr(planning, "created", False) or execution_events),
            )
        report_id = str(report.get("report_id") or "")
        scope = session.get("scope") if isinstance(session.get("scope"), dict) else {}
        memory_required = str(scope.get("scope_type") or "") == "service"
        candidate_ids = []
        memory_created = False
        memory_status = "not_required"
        if memory_required:
            candidate_ids, memory_created, memory_status = self._ensure_memory_candidate(
                session_id,
                int(user_id),
                report,
                report_id,
            )
            if memory_status == "in_progress":
                return self._state(
                    session_id,
                    "reporting",
                    plan_id=persisted_plan.plan_id,
                    last_sequence_no=self._last_sequence(events),
                    report_id=report_id,
                    required_action="wait_for_memory_candidate",
                    progressed=bool(report_created or execution_progressed),
                )
            if memory_status != "completed":
                refreshed_events = self._current_events(session_id, int(user_id))
                return self._state(
                    session_id,
                    "need_action",
                    plan_id=persisted_plan.plan_id,
                    last_sequence_no=self._last_sequence(refreshed_events),
                    reason_code="memory_candidate_failed",
                    required_action="retry_memory_candidate",
                    report_id=report_id,
                    progressed=bool(report_created or memory_created or execution_progressed),
                )
        refreshed_events = self._current_events(session_id, int(user_id))
        reason_code = self._reason_code(gap_events[0]) if gap_events else ""
        return self._state(
            session_id,
            "completed_with_gaps" if gap_events else "completed",
            plan_id=persisted_plan.plan_id,
            last_sequence_no=self._last_sequence(refreshed_events),
            reason_code=reason_code,
            remediation_run_id=str((terminal_events[-1].get("payload") or {}).get("remediation_run_id") or ""),
            verification_run_id=str((terminal_events[-1].get("payload") or {}).get("verification_run_id") or ""),
            report_id=report_id,
            memory_candidate_ids=tuple(candidate_ids),
            progressed=bool(
                getattr(planning, "created", False)
                or execution_progressed
                or report_created
                or memory_created
            ),
            retryable=bool(gap_events),
            gaps=tuple(dict(item) for item in gap_events),
        )

    def _ensure_report(
        self,
        session_id: str,
        user_id: int,
    ) -> tuple[dict[str, Any], bool, str]:
        def current_status() -> dict[str, Any]:
            getter = getattr(self._report_writer, "get_status", None)
            if not callable(getter):
                return {}
            result = getter(session_id, user_id)
            return result if isinstance(result, dict) else {}

        def report_is_current(report: dict[str, Any]) -> bool:
            checker = getattr(self._report_writer, "is_current", None)
            return bool(checker(session_id, user_id, report)) if callable(checker) else True

        report_claim_sequence = 0
        claim_method = getattr(self._session_store, "claim_report_generation", None)
        try:
            status = current_status()
            status_name = str(status.get("status") or "not_generated").lower()
            if status_name == "generating":
                if not self._report_status_is_stale(status):
                    return status, False, "in_progress"
                recover = getattr(self._report_writer, "recover_stale_generation", None)
                if not callable(recover):
                    return {}, False, "failed"
                return recover(session_id, user_id), True, "completed"
            if status_name == "corrupt":
                return {}, False, "failed"
            if status_name == "generated":
                existing = self._report_writer.get_latest_generated(session_id, user_id)
                if existing and report_is_current(existing):
                    return existing, False, "completed"
            if callable(claim_method):
                claim = claim_method(session_id, user_id)
                claim_status = str(claim.get("status") or "")
                if claim_status == "in_progress":
                    return current_status(), False, "in_progress"
                if claim_status != "claimed":
                    return {}, False, "failed"
                claim_event = claim.get("event") if isinstance(claim, dict) else {}
                if isinstance(claim_event, dict):
                    report_claim_sequence = int(claim_event.get("sequence_no") or 0)
            status = current_status()
            status_name = str(status.get("status") or "not_generated").lower()
            if status_name == "generating":
                if not self._report_status_is_stale(status):
                    return status, bool(report_claim_sequence), "in_progress"
                recover = getattr(self._report_writer, "recover_stale_generation", None)
                if not callable(recover):
                    return {}, False, "failed"
                return recover(session_id, user_id), True, "completed"
            if status_name == "corrupt":
                return {}, False, "failed"
            if status_name == "generated":
                existing = self._report_writer.get_latest_generated(session_id, user_id)
                if existing and report_is_current(existing):
                    return existing, False, "completed"
            if status_name == "failed" or status_name == "generated":
                regenerate = getattr(self._report_writer, "regenerate", None)
                if not callable(regenerate):
                    return {}, False, "failed"
                return regenerate(session_id, user_id), True, "completed"
            return self._report_writer.generate(session_id, user_id), True, "completed"
        except ReportConflictError:
            status = current_status()
            status_name = str(status.get("status") or "").lower()
            if status_name == "generating":
                return status, False, "in_progress"
            if status_name == "generated":
                existing = self._report_writer.get_latest_generated(session_id, user_id)
                if existing and report_is_current(existing):
                    return existing, False, "completed"
            self._persist_report_failure(
                session_id,
                user_id,
                report_claim_sequence,
                "report_generation_conflict",
            )
            return {}, False, "failed"
        except (
            ReportNotFoundError,
            ReportDataCorruptError,
            ReportGenerationError,
            ValueError,
        ):
            self._persist_report_failure(
                session_id,
                user_id,
                report_claim_sequence,
                "report_generation_failed",
            )
            return {}, False, "failed"

    @staticmethod
    def _report_status_is_stale(
        status: dict[str, Any],
        stale_after_seconds: int = 300,
    ) -> bool:
        try:
            created_at = datetime.fromisoformat(str(status.get("created_at") or ""))
        except (TypeError, ValueError):
            return False
        if created_at.tzinfo is not None and created_at.utcoffset() is not None:
            created_at = created_at.astimezone().replace(tzinfo=None)
        return (datetime.now() - created_at).total_seconds() >= max(
            1,
            int(stale_after_seconds),
        )

    def _persist_report_failure(
        self,
        session_id: str,
        user_id: int,
        start_sequence_no: int,
        reason_code: str,
    ) -> None:
        append_once = getattr(
            self._session_store,
            "append_report_generation_failure_once",
            None,
        )
        if start_sequence_no > 0 and callable(append_once):
            append_once(
                session_id,
                user_id,
                start_sequence_no,
                reason_code,
            )

    def _ensure_memory_candidate(
        self,
        session_id: str,
        user_id: int,
        report: dict[str, Any],
        report_id: str,
    ) -> tuple[list[str], bool, str]:
        existing = self._memory_event(session_id, user_id, report_id)
        if existing is not None:
            payload = existing.get("payload") if isinstance(existing.get("payload"), dict) else {}
            return self._candidate_ids(payload), False, "completed"
        start_sequence_no = 0
        claim_method = getattr(self._session_store, "claim_memory_candidate", None)
        if callable(claim_method):
            claim = claim_method(session_id, user_id, report_id)
            claim_status = str(claim.get("status") or "")
            if claim_status == "existing":
                payload = claim.get("event", {}).get("payload") if isinstance(claim.get("event"), dict) else {}
                return self._candidate_ids(payload), False, "completed"
            if claim_status == "in_progress":
                return [], False, "in_progress"
            if claim_status != "claimed":
                self._persist_memory_failure(session_id, user_id, report_id, "memory_candidate_claim_failed")
                return [], False, "failed"
            claim_event = claim.get("event") if isinstance(claim, dict) else {}
            if isinstance(claim_event, dict):
                start_sequence_no = int(claim_event.get("sequence_no") or 0)
        try:
            result = self._memory_extractor.append(report, user_id)
        except (MemoryCandidateError, ValueError):
            self._persist_memory_failure(
                session_id,
                user_id,
                report_id,
                "memory_candidate_failed",
                start_sequence_no=start_sequence_no,
            )
            return [], False, "failed"
        if not self._valid_memory_result(result, session_id, report_id):
            self._persist_memory_failure(
                session_id,
                user_id,
                report_id,
                "memory_candidate_invalid",
                start_sequence_no=start_sequence_no,
            )
            return [], False, "failed"
        payload = {
            "report_id": report_id,
            "candidate_ids": self._candidate_ids(result),
            "candidates": list(result.get("candidates") or []),
            "appended": bool(result.get("appended")),
        }
        event = AgentEvent("memory_candidate", payload, status="pending_review")
        append_once = getattr(self._session_store, "append_memory_candidate_event_once", None)
        if callable(append_once):
            stored = append_once(session_id, user_id, report_id, event)
            stored_payload = stored.get("payload") if isinstance(stored, dict) else {}
            return self._candidate_ids(stored_payload or payload), True, "completed"
        self._session_store.append_event(session_id, event, user_id=user_id)
        return list(payload["candidate_ids"]), True, "completed"

    def _persist_memory_failure(
        self,
        session_id: str,
        user_id: int,
        report_id: str,
        reason_code: str,
        *,
        start_sequence_no: int = 0,
    ) -> None:
        append_once = getattr(
            self._session_store,
            "append_memory_candidate_failure_once",
            None,
        )
        if start_sequence_no > 0 and callable(append_once):
            append_once(
                session_id,
                user_id,
                report_id,
                start_sequence_no,
                reason_code,
            )
            return
        events = self._current_events(session_id, user_id)
        latest_start = next(
            (
                event
                for event in reversed(events)
                if event.get("type") == "memory_candidate_start"
                and str((event.get("payload") or {}).get("report_id") or "")
                == report_id
            ),
            None,
        )
        paired_start_sequence = int(
            start_sequence_no
            or (latest_start or {}).get("sequence_no")
            or 0
        )
        for event in reversed(events):
            if event.get("type") != "memory_candidate_failed":
                continue
            payload = event.get("payload") if isinstance(event.get("payload"), dict) else {}
            if (
                str(payload.get("report_id") or "") == report_id
                and int(payload.get("start_sequence_no") or 0)
                == paired_start_sequence
            ):
                return
        self._session_store.append_event(
            session_id,
            AgentEvent(
                "memory_candidate_failed",
                {
                    "report_id": report_id,
                    "start_sequence_no": paired_start_sequence,
                    "reason_code": reason_code,
                },
                status="failed",
            ),
            user_id=user_id,
        )

    def _memory_event(self, session_id: str, user_id: int, report_id: str) -> Optional[dict[str, Any]]:
        events = self._current_events(session_id, user_id)
        for event in reversed(events):
            if event.get("type") != "memory_candidate":
                continue
            payload = event.get("payload") if isinstance(event.get("payload"), dict) else {}
            if str(payload.get("report_id") or "") == report_id:
                return event
        return None

    def _current_events(self, session_id: str, user_id: int) -> list[dict[str, Any]]:
        current = getattr(self._session_store, "list_current_plan_events", None)
        if callable(current):
            return current(session_id, user_id=user_id)
        events = []
        cursor = 0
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

    def _last_persisted_sequence(
        self,
        session_id: str,
        user_id: int,
        events: list[dict[str, Any]],
    ) -> int:
        getter = getattr(self._session_store, "get_last_event_sequence", None)
        if callable(getter):
            return int(getter(session_id, user_id=user_id))
        return self._last_sequence(events)

    @staticmethod
    def _latest_action_events(events: list[dict[str, Any]], plan_sequence: int) -> dict[str, dict[str, Any]]:
        latest = {}
        for event in events:
            if int(event.get("sequence_no") or 0) <= plan_sequence:
                continue
            action_id = str(event.get("action_id") or "")
            if action_id:
                latest[action_id] = event
        return latest

    @staticmethod
    def _first_event(plan: DiagnosisPlan, events: dict[str, dict[str, Any]], event_type: str) -> Optional[dict[str, Any]]:
        for step in plan.steps:
            event = events.get(step.action_id)
            if event and event.get("type") == event_type:
                return event
        return None

    @staticmethod
    def _first_running(plan: DiagnosisPlan, events: dict[str, dict[str, Any]]) -> Optional[dict[str, Any]]:
        for step in plan.steps:
            event = events.get(step.action_id)
            if event and event.get("type") == "tool_start" and event.get("status") == "running":
                return event
        return None

    def _event_state(
        self,
        session_id: str,
        plan: DiagnosisPlan,
        events: list[dict[str, Any]],
        event: dict[str, Any],
        state: str,
        *,
        progressed: bool,
        required_action: str,
        reason_code: str = "",
        retryable: bool = False,
    ) -> DiagnosisRunState:
        payload = event.get("payload") if isinstance(event.get("payload"), dict) else {}
        return self._state(
            session_id,
            state,
            plan_id=plan.plan_id,
            last_sequence_no=self._last_sequence(events),
            current_action_id=str(event.get("action_id") or ""),
            run_id=str(event.get("run_id") or payload.get("run_id") or ""),
            remediation_run_id=str(payload.get("remediation_run_id") or ""),
            verification_run_id=str(payload.get("verification_run_id") or ""),
            reason_code=reason_code or self._reason_code(event),
            required_action=required_action,
            progressed=progressed,
            retryable=retryable,
        )

    @staticmethod
    def _reason_code(event: dict[str, Any]) -> str:
        payload = event.get("payload") if isinstance(event.get("payload"), dict) else {}
        if DiagnosisRunOrchestrator._is_failed_status(event):
            return str(payload.get("reason_code") or payload.get("failure_code") or "evidence_failed")
        return str(payload.get("reason_code") or payload.get("failure_code") or "")

    @staticmethod
    def _candidate_ids(value: Any) -> list[str]:
        if isinstance(value, dict):
            values = value.get("candidate_ids") or []
        else:
            values = []
        return [str(item) for item in values if str(item).strip()][:100]

    @staticmethod
    def _valid_memory_result(value: Any, session_id: str, report_id: str) -> bool:
        if not isinstance(value, dict):
            return False
        candidate_ids = DiagnosisRunOrchestrator._candidate_ids(value)
        candidates = value.get("candidates")
        if not candidate_ids or not isinstance(candidates, list) or not candidates:
            return False
        seen = set()
        for candidate in candidates:
            if not isinstance(candidate, dict):
                return False
            candidate_id = str(candidate.get("candidate_id") or "")
            if (
                not candidate_id
                or candidate_id not in candidate_ids
                or candidate_id in seen
                or candidate.get("status") != "pending_review"
                or str(candidate.get("source_report_id") or "") != report_id
                or str(candidate.get("session_id") or "") != session_id
            ):
                return False
            seen.add(candidate_id)
        return seen == set(candidate_ids)

    @staticmethod
    def _is_success_evidence(event: dict[str, Any]) -> bool:
        return event.get("type") == "evidence" and not DiagnosisRunOrchestrator._is_failed_status(event)

    @staticmethod
    def _is_gap_event(event: dict[str, Any]) -> bool:
        return event.get("type") in GAP_ACTION_EVENTS or (
            event.get("type") == "evidence" and DiagnosisRunOrchestrator._is_failed_status(event)
        )

    @staticmethod
    def _is_failed_status(event: dict[str, Any]) -> bool:
        failed = {"failed", "cancelled", "corrupt", "error", "timeout", "unavailable", "partial"}
        if str(event.get("status") or "").lower() in failed:
            return True
        payload = event.get("payload") if isinstance(event.get("payload"), dict) else {}
        if str(payload.get("status") or "").lower() in failed:
            return True
        evidence_items = payload.get("evidence_items")
        if isinstance(evidence_items, list):
            return any(
                isinstance(item, dict) and str(item.get("status") or "").lower() in failed
                for item in evidence_items
            )
        return False

    @staticmethod
    def _last_sequence(events: list[dict[str, Any]]) -> int:
        return max((int(item.get("sequence_no") or 0) for item in events), default=0)

    @staticmethod
    def _state(session_id: str, state: str, **kwargs: Any) -> DiagnosisRunState:
        return DiagnosisRunState(session_id=session_id, state=state, **kwargs)
