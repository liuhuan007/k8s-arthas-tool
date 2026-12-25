from types import SimpleNamespace

import pytest

from services.agent_harness.contracts import (
    AgentEvent,
    DiagnosisPlan,
    DiagnosisScope,
    PlanStep,
)
from services.agent_harness.diagnosis_run_orchestrator import DiagnosisRunOrchestrator
from services.agent_harness.memory_candidate_extractor import MemoryCandidateError
from services.agent_harness.report_context import load_current_plan
from services.agent_harness.report_writer import ReportGenerationError
from services.agent_harness.report_writer import ReportConflictError


def _scope():
    return DiagnosisScope(
        scope_type="service",
        cluster_name="prod",
        namespace="orders",
        service_name="order-service",
    )


def _step(action_id, risk="low", confirmation=False):
    return PlanStep(
        action_id=action_id,
        plan_step_id=f"step-{action_id}",
        hypothesis_id="h1",
        role_key="cpu-performance-role",
        execution_source="mcp_tool",
        source_id=f"mcp:{action_id}",
        params={},
        risk_level=risk,
        requires_confirmation=confirmation,
        evidence_expectation=("task_run",),
        timeout_seconds=60,
        display={"name": action_id},
    )


def _plan(*steps):
    return DiagnosisPlan(
        plan_id="plan-1",
        session_id="session-1",
        scope_key=_scope().stable_key(),
        version=1,
        status="active",
        created_at="2026-08-15T00:00:00+00:00",
        steps=list(steps),
    )


class _Store:
    def __init__(self, *, status="active", owner=7):
        self.session = {
            "id": "session-1",
            "session_id": "session-1",
            "user_id": owner,
            "status": status,
            "scope": _scope().to_dict(),
            "problem": "order-service CPU is high",
        }
        self.events = []

    def get_session(self, session_id, user_id=None):
        if session_id != "session-1" or user_id != self.session["user_id"]:
            return {}
        return dict(self.session)

    def list_events(self, session_id, user_id=None, after_sequence=0, limit=5000):
        if not self.get_session(session_id, user_id=user_id):
            return []
        return [dict(item) for item in self.events if item["sequence_no"] > after_sequence][:limit]

    def append_event(self, session_id, event, user_id=None):
        if not self.get_session(session_id, user_id=user_id):
            raise ValueError("session not found or not owned by user")
        event.session_id = session_id
        event.sequence_no = len(self.events) + 1
        stored = event.to_dict()
        stored["id"] = f"event-{event.sequence_no}"
        self.events.append(stored)
        return dict(stored)

    def claim_memory_candidate(self, session_id, user_id, report_id, stale_after_seconds=120):
        matching = [
            item
            for item in self.events
            if item["type"] in {"memory_candidate", "memory_candidate_start", "memory_candidate_failed"}
            and item.get("payload", {}).get("report_id") == report_id
        ]
        existing = next((item for item in reversed(matching) if item["type"] == "memory_candidate"), None)
        if existing is not None:
            return {"status": "existing", "event": existing}
        latest_start = next((item for item in reversed(matching) if item["type"] == "memory_candidate_start"), None)
        latest_failure = next((item for item in reversed(matching) if item["type"] == "memory_candidate_failed"), None)
        if latest_start is not None and (
            latest_failure is None
            or latest_failure["sequence_no"] < latest_start["sequence_no"]
        ):
            return {"status": "in_progress", "event": latest_start}
        attempt = 1 + max(
            (
                int(item.get("payload", {}).get("attempt") or 0)
                for item in matching
                if item["type"] == "memory_candidate_start"
            ),
            default=0,
        )
        event = self.append_event(
            session_id,
            AgentEvent(
                "memory_candidate_start",
                {"report_id": report_id, "attempt": attempt},
                status="running",
            ),
            user_id=user_id,
        )
        return {"status": "claimed", "event": event}

    def append_memory_candidate_event_once(self, session_id, user_id, report_id, event):
        existing = next(
            (
                item
                for item in reversed(self.events)
                if item["type"] == "memory_candidate"
                and item.get("payload", {}).get("report_id") == report_id
            ),
            None,
        )
        return existing or self.append_event(session_id, event, user_id=user_id)

    def append_memory_candidate_failure_once(
        self,
        session_id,
        user_id,
        report_id,
        start_sequence_no,
        reason_code,
    ):
        existing = next(
            (
                item
                for item in reversed(self.events)
                if item["type"] == "memory_candidate_failed"
                and item.get("payload", {}).get("report_id") == report_id
                and item.get("payload", {}).get("start_sequence_no") == start_sequence_no
            ),
            None,
        )
        if existing is not None:
            return existing
        return self.append_event(
            session_id,
            AgentEvent(
                "memory_candidate_failed",
                {
                    "report_id": report_id,
                    "start_sequence_no": start_sequence_no,
                    "reason_code": reason_code,
                },
                status="failed",
            ),
            user_id=user_id,
        )


class _ReportClaimStore(_Store):
    def claim_report_generation(self, session_id, user_id, stale_after_seconds=300):
        event = self.append_event(
            session_id,
            AgentEvent("report_generation_start", {"attempt": 1}, status="running"),
            user_id=user_id,
        )
        return {"status": "claimed", "event": event}

    def append_report_generation_failure_once(
        self,
        session_id,
        user_id,
        start_sequence_no,
        reason_code,
    ):
        return self.append_event(
            session_id,
            AgentEvent(
                "report_generation_failed",
                {
                    "start_sequence_no": start_sequence_no,
                    "reason_code": reason_code,
                },
                status="failed",
            ),
            user_id=user_id,
        )


class _PlanningService:
    def __init__(self, store, plan):
        self.store = store
        self.plan = plan
        self.calls = 0

    def ensure_plan(self, session_id, user_id, selected_role_key=None):
        self.calls += 1
        existing = next((item for item in self.store.events if item["type"] == "plan"), None)
        if existing is None:
            self.store.append_event(
                session_id,
                AgentEvent("plan", {"plan": self.plan.to_dict()}, status="completed"),
                user_id=user_id,
            )
            created = True
        else:
            created = False
        return SimpleNamespace(plan=self.plan, created=created)


class _ActionExecutor:
    def __init__(self, store, batches):
        self.store = store
        self.batches = list(batches)
        self.calls = 0
        self.retry_flags = []

    def advance_current_plan(self, session_id, user_id, retry_failed=False):
        self.calls += 1
        self.retry_flags.append(bool(retry_failed))
        batch = self.batches.pop(0) if self.batches else []
        if not batch:
            latest = next(
                (
                    item
                    for item in reversed(self.store.events)
                    if item["type"] in {"need_confirmation", "tool_start"}
                ),
                None,
            )
            return [latest] if latest is not None else []
        for event in batch:
            self.store.append_event(session_id, event, user_id=user_id)
        return list(batch)


class _ReportWriter:
    def __init__(self):
        self.report = None
        self.generate_calls = 0
        self.regenerate_calls = 0

    def get_latest_generated(self, session_id, user_id):
        return self.report

    def generate(self, session_id, user_id):
        self.generate_calls += 1
        self.report = {
            "report_id": "report-1",
            "session_id": session_id,
            "status": "generated",
            "report_json": {
                "report_id": "report-1",
                "session_id": session_id,
                "status": "generated",
                "scope": _scope().to_dict(),
            },
        }
        return self.report

    def regenerate(self, session_id, user_id):
        self.regenerate_calls += 1
        return self.generate(session_id, user_id)

    def get_status(self, session_id, user_id):
        if self.report:
            return {
                "session_id": session_id,
                "report_id": self.report["report_id"],
                "version": 1,
                "status": "generated",
            }
        return {
            "session_id": session_id,
            "report_id": None,
            "version": 0,
            "status": "not_generated",
        }

    def is_current(self, session_id, user_id, report):
        return True


class _EvidenceAwareReportWriter(_ReportWriter):
    def __init__(self, store):
        super().__init__()
        self.store = store

    def is_current(self, session_id, user_id, report):
        current_ids = {
            item["evidence_id"]
            for event in self.store.events
            if event["type"] == "evidence" and event["status"] == "completed"
            for item in event.get("payload", {}).get("evidence_items", [])
        }
        return current_ids == set(report["report_json"].get("evidence_ids", []))

    def generate(self, session_id, user_id):
        report = super().generate(session_id, user_id)
        report["report_id"] = f"report-{self.generate_calls}"
        report["report_json"]["report_id"] = report["report_id"]
        report["report_json"]["evidence_ids"] = sorted(
            item["evidence_id"]
            for event in self.store.events
            if event["type"] == "evidence" and event["status"] == "completed"
            for item in event.get("payload", {}).get("evidence_items", [])
        )
        return report


class _MemoryExtractor:
    def __init__(self):
        self.calls = 0

    def append(self, report, user_id):
        self.calls += 1
        return {
            "candidate_ids": ["candidate-1"],
            "candidates": [{
                "candidate_id": "candidate-1",
                "status": "pending_review",
                "source_report_id": report["report_id"],
                "session_id": "session-1",
            }],
            "appended": True,
        }


def _orchestrator(store, plan, batches, writer=None, memory=None):
    planning = _PlanningService(store, plan)
    executor = _ActionExecutor(store, batches)
    writer = writer or _ReportWriter()
    memory = memory or _MemoryExtractor()
    orchestrator = DiagnosisRunOrchestrator(
        session_store=store,
        planning_service=planning,
        action_executor=executor,
        report_writer=writer,
        memory_extractor=memory,
    )
    return orchestrator, planning, executor, writer, memory


def test_advance_stops_at_confirmation_and_replays_without_duplicate_plan():
    store = _Store()
    plan = _plan(_step("dashboard"), _step("profiler", risk="medium", confirmation=True))
    batches = [[
        AgentEvent("evidence", {"run_id": "run-1"}, status="completed", action_id="dashboard", run_id="run-1"),
        AgentEvent("need_confirmation", {"reason_code": "confirmation_required"}, status="pending", action_id="profiler"),
    ]]
    orchestrator, planning, executor, writer, memory = _orchestrator(store, plan, batches)

    first = orchestrator.advance("session-1", 7)
    second = orchestrator.advance("session-1", 7, trigger="resume")

    assert first.state == "need_confirmation"
    assert first.current_action_id == "profiler"
    assert second.state == "need_confirmation"
    assert second.progressed is False
    assert len([item for item in store.events if item["type"] == "plan"]) == 1
    assert len([item for item in store.events if item["type"] == "need_confirmation"]) == 1
    assert writer.generate_calls == 0
    assert memory.calls == 0
    assert planning.calls == 2
    assert executor.calls == 2


def test_empty_plan_fails_closed_without_execution_or_report():
    store = _Store()
    orchestrator, _, executor, writer, memory = _orchestrator(store, _plan(), [])

    state = orchestrator.advance("session-1", 7)

    assert state.state == "invalidated"
    assert state.reason_code == "empty_diagnosis_plan"
    assert state.retryable is False
    assert state.report_id == ""
    assert executor.calls == 0
    assert writer.generate_calls == 0
    assert writer.regenerate_calls == 0
    assert memory.calls == 0


def test_running_action_waits_without_report_generation():
    store = _Store()
    plan = _plan(_step("profiler", risk="medium", confirmation=True))
    batches = [[AgentEvent("tool_start", {"run_id": "run-1"}, status="running", action_id="profiler", run_id="run-1")]]
    orchestrator, _, _, writer, memory = _orchestrator(store, plan, batches)

    state = orchestrator.advance("session-1", 7, trigger="task_run_updated")

    assert state.state == "waiting_run"
    assert state.current_action_id == "profiler"
    assert state.run_id == "run-1"
    assert writer.generate_calls == 0
    assert memory.calls == 0


def test_completed_run_generates_report_and_one_pending_memory_event():
    store = _Store()
    plan = _plan(_step("dashboard"), _step("threads"))
    batches = [[
        AgentEvent("evidence", {"run_id": "run-1"}, status="completed", action_id="dashboard", run_id="run-1"),
        AgentEvent("evidence", {"run_id": "run-2"}, status="completed", action_id="threads", run_id="run-2"),
    ]]
    orchestrator, _, _, writer, memory = _orchestrator(store, plan, batches)

    first = orchestrator.advance("session-1", 7)
    second = orchestrator.advance("session-1", 7, trigger="resume")

    assert first.state == "completed"
    assert first.report_id == "report-1"
    assert first.memory_candidate_ids == ("candidate-1",)
    assert second.state == "completed"
    assert writer.generate_calls == 1
    assert memory.calls == 1
    memory_events = [item for item in store.events if item["type"] == "memory_candidate"]
    assert len(memory_events) == 1
    assert memory_events[0]["status"] == "pending_review"


def test_terminal_need_action_with_evidence_generates_partial_report():
    store = _Store()
    plan = _plan(_step("dashboard"), _step("missing"))
    batches = [[
        AgentEvent("evidence", {"run_id": "run-1"}, status="completed", action_id="dashboard", run_id="run-1"),
        AgentEvent("need_action", {"reason_code": "capability_unavailable"}, status="completed", action_id="missing"),
    ]]
    orchestrator, _, _, writer, memory = _orchestrator(store, plan, batches)

    state = orchestrator.advance("session-1", 7)

    assert state.state == "completed_with_gaps"
    assert state.reason_code == "capability_unavailable"
    assert state.report_id == "report-1"
    assert writer.generate_calls == 1
    assert memory.calls == 1


def test_new_evidence_regenerates_stale_report_once():
    store = _Store()
    plan = _plan(_step("dashboard"), _step("missing"))
    writer = _EvidenceAwareReportWriter(store)
    batches = [
        [
            AgentEvent(
                "evidence",
                {"run_id": "run-1", "evidence_items": [{"evidence_id": "ev-1"}]},
                status="completed",
                action_id="dashboard",
                run_id="run-1",
            ),
            AgentEvent(
                "need_action",
                {"reason_code": "capability_unavailable"},
                status="completed",
                action_id="missing",
            ),
        ],
        [AgentEvent(
            "evidence",
            {"run_id": "run-2", "evidence_items": [{"evidence_id": "ev-2"}]},
            status="completed",
            action_id="missing",
            run_id="run-2",
        )],
    ]
    orchestrator, _, _, _, memory = _orchestrator(store, plan, batches, writer=writer)

    first = orchestrator.advance("session-1", 7)
    refreshed = orchestrator.advance("session-1", 7, trigger="retry_failed")
    unchanged = orchestrator.advance("session-1", 7, trigger="resume")

    assert first.state == "completed_with_gaps"
    assert first.report_id == "report-1"
    assert refreshed.state == "completed"
    assert refreshed.report_id == "report-2"
    assert unchanged.report_id == "report-2"
    assert writer.regenerate_calls == 1
    assert writer.generate_calls == 2
    assert memory.calls == 2


def test_generating_follow_up_version_does_not_return_previous_report():
    store = _Store()
    plan = _plan(_step("dashboard"))
    writer = _GeneratingReportWriter()
    writer.report = {
        "report_id": "report-old",
        "session_id": "session-1",
        "status": "generated",
        "report_json": {"report_id": "report-old", "evidence_ids": ["ev-old"]},
    }
    orchestrator, _, _, _, _ = _orchestrator(
        store,
        plan,
        [[AgentEvent(
            "evidence",
            {"run_id": "run-1", "evidence_items": [{"evidence_id": "ev-new"}]},
            status="completed",
            action_id="dashboard",
            run_id="run-1",
        )]],
        writer=writer,
    )

    state = orchestrator.advance("session-1", 7)

    assert state.state == "reporting"
    assert state.report_id == "report-generating"
    assert state.required_action == "wait_for_report"


def test_failed_follow_up_version_does_not_return_previous_report():
    store = _Store()
    plan = _plan(_step("dashboard"))
    writer = _FailedFollowupReportWriter()
    writer.report = {
        "report_id": "report-old",
        "session_id": "session-1",
        "status": "generated",
        "report_json": {"report_id": "report-old", "evidence_ids": ["ev-old"]},
    }
    orchestrator, _, _, _, _ = _orchestrator(
        store,
        plan,
        [[AgentEvent(
            "evidence",
            {"run_id": "run-1", "evidence_items": [{"evidence_id": "ev-new"}]},
            status="completed",
            action_id="dashboard",
            run_id="run-1",
        )]],
        writer=writer,
    )

    state = orchestrator.advance("session-1", 7)

    assert state.state == "completed"
    assert writer.regenerate_calls == 1
    assert writer.generate_calls == 1


def test_failed_evidence_is_a_retryable_gap_and_does_not_generate_report():
    store = _Store()
    plan = _plan(_step("dashboard"))
    batches = [[AgentEvent(
        "evidence",
        {"run_id": "run-1", "evidence_items": [{"status": "failed"}]},
        status="failed",
        action_id="dashboard",
        run_id="run-1",
    )]]
    orchestrator, _, _, writer, memory = _orchestrator(store, plan, batches)

    state = orchestrator.advance("session-1", 7)

    assert state.state == "need_action"
    assert state.reason_code == "evidence_failed"
    assert state.retryable is True
    assert writer.generate_calls == 0
    assert memory.calls == 0


def test_retry_failed_trigger_opens_a_new_action_attempt():
    store = _Store()
    plan = _plan(_step("dashboard"))
    batches = [
        [AgentEvent(
            "evidence",
            {"run_id": "run-1", "evidence_items": [{"status": "failed"}]},
            status="failed",
            action_id="dashboard",
            run_id="run-1",
        )],
        [AgentEvent(
            "evidence",
            {"run_id": "run-2"},
            status="completed",
            action_id="dashboard",
            run_id="run-2",
        )],
    ]
    orchestrator, _, executor, writer, memory = _orchestrator(store, plan, batches)

    first = orchestrator.advance("session-1", 7)
    retried = orchestrator.advance("session-1", 7, trigger="retry_failed")

    assert first.state == "need_action"
    assert first.required_action == "retry_failed_action"
    assert retried.state == "completed"
    assert executor.retry_flags == [False, True]
    assert writer.generate_calls == 1
    assert memory.calls == 1


class _FailingMemoryExtractor:
    def append(self, report, user_id):
        raise MemoryCandidateError("candidate cannot be created")


class _MalformedMemoryExtractor:
    def append(self, report, user_id):
        return {
            "candidate_ids": ["candidate-1"],
            "candidates": [{
                "candidate_id": "candidate-1",
                "status": "confirmed",
                "source_report_id": "wrong-report",
                "session_id": "wrong-session",
            }],
            "appended": True,
        }


@pytest.mark.parametrize("memory", [_FailingMemoryExtractor(), _MalformedMemoryExtractor()])
def test_memory_candidate_failure_is_persisted_and_blocks_completion(memory):
    store = _Store()
    plan = _plan(_step("dashboard"))
    batches = [[AgentEvent(
        "evidence",
        {"run_id": "run-1"},
        status="completed",
        action_id="dashboard",
        run_id="run-1",
    )]]
    orchestrator, _, _, writer, _ = _orchestrator(store, plan, batches, memory=memory)

    state = orchestrator.advance("session-1", 7)

    assert state.state == "need_action"
    assert state.reason_code == "memory_candidate_failed"
    assert state.report_id == "report-1"
    assert writer.generate_calls == 1
    failures = [item for item in store.events if item["type"] == "memory_candidate_failed"]
    assert len(failures) == 1
    assert failures[0]["payload"]["report_id"] == "report-1"


def test_each_memory_candidate_start_gets_its_own_failure_event():
    store = _Store()
    plan = _plan(_step("dashboard"))
    batches = [[AgentEvent(
        "evidence",
        {"run_id": "run-1"},
        status="completed",
        action_id="dashboard",
        run_id="run-1",
    )]]
    orchestrator, _, _, _, _ = _orchestrator(
        store,
        plan,
        batches,
        memory=_FailingMemoryExtractor(),
    )

    first = orchestrator.advance("session-1", 7)
    second = orchestrator.advance("session-1", 7, trigger="resume")

    assert first.state == "need_action"
    assert second.state == "need_action"
    starts = [item for item in store.events if item["type"] == "memory_candidate_start"]
    failures = [item for item in store.events if item["type"] == "memory_candidate_failed"]
    assert len(starts) == 2
    assert len(failures) == 2
    assert [item["payload"]["start_sequence_no"] for item in failures] == [
        item["sequence_no"] for item in starts
    ]


class _GeneratingReportWriter(_ReportWriter):
    def get_status(self, session_id, user_id):
        return {
            "session_id": session_id,
            "report_id": "report-generating",
            "version": 1,
            "status": "generating",
        }

    def generate(self, session_id, user_id):
        self.generate_calls += 1
        raise ReportConflictError("report generation is already in progress")


class _FailedReportWriter(_ReportWriter):
    def get_status(self, session_id, user_id):
        if self.report:
            return super().get_status(session_id, user_id)
        return {
            "session_id": session_id,
            "report_id": "report-failed",
            "version": 1,
            "status": "failed",
        }


class _FailedFollowupReportWriter(_ReportWriter):
    def get_status(self, session_id, user_id):
        return {
            "session_id": session_id,
            "report_id": "report-failed",
            "version": 2,
            "status": "failed",
        }


class _AlwaysFailReportWriter(_ReportWriter):
    def generate(self, session_id, user_id):
        self.generate_calls += 1
        raise ReportGenerationError("report generation failed")


def test_generating_report_keeps_orchestrator_in_reporting_state():
    store = _Store()
    plan = _plan(_step("dashboard"))
    writer = _GeneratingReportWriter()
    orchestrator, _, _, _, _ = _orchestrator(
        store,
        plan,
        [[AgentEvent(
            "evidence",
            {"run_id": "run-1"},
            status="completed",
            action_id="dashboard",
            run_id="run-1",
        )]],
        writer=writer,
    )

    state = orchestrator.advance("session-1", 7)

    assert state.state == "reporting"
    assert state.report_id == "report-generating"
    assert state.required_action == "wait_for_report"


def test_failed_report_is_recovered_as_a_new_version():
    store = _Store()
    plan = _plan(_step("dashboard"))
    writer = _FailedReportWriter()
    orchestrator, _, _, _, _ = _orchestrator(
        store,
        plan,
        [[AgentEvent(
            "evidence",
            {"run_id": "run-1"},
            status="completed",
            action_id="dashboard",
            run_id="run-1",
        )]],
        writer=writer,
    )

    state = orchestrator.advance("session-1", 7)

    assert state.state == "completed"
    assert writer.regenerate_calls == 1


def test_report_failure_state_uses_sequence_after_failure_event():
    store = _ReportClaimStore()
    plan = _plan(_step("dashboard"))
    orchestrator, _, _, _, _ = _orchestrator(
        store,
        plan,
        [[AgentEvent(
            "evidence",
            {"run_id": "run-1"},
            status="completed",
            action_id="dashboard",
            run_id="run-1",
        )]],
        writer=_AlwaysFailReportWriter(),
    )

    state = orchestrator.advance("session-1", 7)

    failures = [
        item for item in store.events if item["type"] == "report_generation_failed"
    ]
    assert state.state == "failed"
    assert len(failures) == 1
    assert state.last_sequence_no == failures[0]["sequence_no"]


def test_closed_session_is_invalidated_without_planning_or_execution():
    store = _Store(status="closed")
    plan = _plan(_step("dashboard"))
    orchestrator, planning, executor, writer, memory = _orchestrator(store, plan, [])

    state = orchestrator.advance("session-1", 7)

    assert state.state == "invalidated"
    assert state.reason_code == "session_closed"
    assert planning.calls == 0
    assert executor.calls == 0
    assert writer.generate_calls == 0
    assert memory.calls == 0


def test_cross_user_and_unknown_trigger_fail_closed():
    store = _Store(owner=7)
    plan = _plan(_step("dashboard"))
    orchestrator, _, _, _, _ = _orchestrator(store, plan, [])

    with pytest.raises(PermissionError):
        orchestrator.advance("session-1", 8)
    with pytest.raises(ValueError, match="trigger"):
        orchestrator.advance("session-1", 7, trigger="force_execute")


def test_load_current_plan_fallback_paginates_beyond_5000_events():
    store = _Store()
    plan = _plan(_step("dashboard"))
    store.append_event(
        "session-1",
        AgentEvent("plan", {"plan": plan.to_dict()}, status="completed"),
        user_id=7,
    )
    for index in range(5001):
        store.append_event(
            "session-1",
            AgentEvent("message", {"index": index}, status="completed"),
            user_id=7,
        )
    store.append_event(
        "session-1",
        AgentEvent(
            "evidence",
            {"run_id": "run-final"},
            status="completed",
            action_id="dashboard",
            run_id="run-final",
        ),
        user_id=7,
    )

    _, events, plan_event, loaded_plan = load_current_plan(store, "session-1", 7)

    assert plan_event["sequence_no"] == 1
    assert loaded_plan.plan_id == plan.plan_id
    assert len(events) == 5003
    assert events[-1]["type"] == "evidence"


@pytest.mark.parametrize("status", ["timeout", "unavailable", "partial"])
def test_failed_evidence_statuses_never_complete_without_usable_evidence(status):
    store = _Store()
    plan = _plan(_step("diagnose"))
    batch = [AgentEvent(
        "evidence",
        {"status": status, "evidence_items": [{"evidence_id": f"ev-{status}", "status": status}]},
        status=status,
        run_id=f"run-{status}",
        action_id="diagnose",
        plan_step_id="step-diagnose",
    )]
    orchestrator, _, _, writer, memory = _orchestrator(store, plan, [batch])

    state = orchestrator.advance("session-1", 7)

    assert state.state == "need_action"
    assert writer.report is None
    assert writer.generate_calls == writer.regenerate_calls == 0
    assert memory.calls == 0


@pytest.mark.parametrize("status", ["timeout", "unavailable", "partial"])
def test_failed_evidence_alongside_success_remains_an_explicit_gap(status):
    store = _Store()
    plan = _plan(_step("diagnose-a"), _step("diagnose-b"))
    batch = [
        AgentEvent("evidence", {"status": "success", "evidence_items": [{"evidence_id": "ev-ok", "status": "success"}]}, status="completed", run_id="run-ok", action_id="diagnose-a", plan_step_id="step-diagnose-a"),
        AgentEvent("evidence", {"status": status, "evidence_items": [{"evidence_id": f"ev-{status}", "status": status}]}, status=status, run_id=f"run-{status}", action_id="diagnose-b", plan_step_id="step-diagnose-b"),
    ]
    orchestrator, _, _, _, _ = _orchestrator(store, plan, [batch])

    state = orchestrator.advance("session-1", 7)

    assert state.state == "completed_with_gaps"
    assert state.gaps and all(item["status"] == status for item in state.gaps)
