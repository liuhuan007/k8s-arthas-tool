import json
import os
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace

import pytest

from backend.config import Config
from models import db as db_module
from models.db import Database
from services.agent_harness.case_promoter import CasePromotionError, CasePromoter
from services.agent_harness.contracts import AgentEvent, DiagnosisPlan, DiagnosisScope, Evidence, PlanStep
from services.agent_harness.memory_candidate_extractor import MemoryCandidateError, MemoryCandidateExtractor
from services.agent_harness.report_context import load_current_plan
from services.agent_harness.report_writer import ReportGenerationError, ReportWriter
from services.agent_harness.session_store import AgentSessionStore
from services.agent_harness import memory_candidate_extractor as memory_module
from services.agent_harness import report_writer as report_writer_module


def _scope():
    return DiagnosisScope(
        scope_type="service",
        cluster_name="prod",
        namespace="orders",
        service_name="orders-api",
        runtime_target={"status": "resolved", "pod_name": "orders-1"},
    )


def _plan(session_id, plan_id="plan-1"):
    return DiagnosisPlan(
        plan_id=plan_id,
        session_id=session_id,
        scope_key=_scope().stable_key(),
        status="active",
        steps=[
            PlanStep(
                action_id="action-1",
                plan_step_id="step-1",
                hypothesis_id="h1",
                role_key="jvm-role",
                execution_source="tool_package",
                source_id="pkg-1",
                evidence_expectation=("metric_snapshot",),
                display={"name": "CPU snapshot"},
            )
        ],
    )


def _evidence(session_id, plan_id, evidence_id="ev-1", run_id="run-1"):
    scope = _scope()
    return Evidence(
        evidence_id=evidence_id,
        evidence_type="metric_snapshot",
        source="kubelet",
        source_ref=f"metric:{evidence_id}",
        summary="authoritative CPU snapshot",
        scope_snapshot={**scope.to_dict(), "scope_key": scope.stable_key()},
        target_snapshot={"pod_name": "orders-1"},
        time_range={"start": "2026-07-19T02:00:00+00:00", "end": "2026-07-19T02:00:00+00:00"},
        collected_at="2026-07-19T02:00:00+00:00",
        run_id=run_id,
        session_id=session_id,
        plan_id=plan_id,
        action_id="action-1",
        plan_step_id="step-1",
        hypothesis_id="h1",
        role_key="jvm-role",
        attributes={"measurements": {"cpu_percent": 88}},
    )


class _Gateway:
    def __init__(self, content):
        self.content = content

    def complete(self, request, user_id):
        return SimpleNamespace(content=json.dumps(self.content), raw_metadata={})


@pytest.fixture
def review_env(tmp_path, monkeypatch):
    original_db_file = Config.DB_FILE
    Config.DB_FILE = str(tmp_path / "task10-review.db")
    Database._instance = None
    db_module._db_instance = None
    database = Database()
    database.initialize()
    for user_id in (1001, 1002):
        database.execute(
            "INSERT INTO users (id, username, password_hash, role, status) VALUES (?, ?, ?, ?, ?)",
            (user_id, f"review-user-{user_id}", "hash", "user", "active"),
        )
    database.execute(
        """INSERT INTO model_configs
           (id, user_id, config_name, provider_key, base_url, model_name, options_json, is_default, is_enabled)
           VALUES (9, 1001, 'review-model', 'openai-compatible', 'http://127.0.0.1', 'review', '{}', 0, 1)"""
    )
    monkeypatch.setattr(report_writer_module, "REPORT_ROOT", tmp_path / "reports")
    store = AgentSessionStore(database=database)
    session = store.create_session(1001, "diagnosis", _scope(), "CPU is high", session_id="review-session")
    plan = _plan(session["id"])
    store.append_event(
        session["id"],
        AgentEvent(
            "plan",
            {"plan": plan.to_dict(), "hypotheses": [{"hypothesis_id": "h1", "required_evidence": ["metric_snapshot"]}]},
            status="completed",
        ),
        user_id=1001,
    )
    store.append_event(
        session["id"],
        AgentEvent(
            "evidence",
            {"plan_id": plan.plan_id, "evidence_items": [_evidence(session["id"], plan.plan_id).to_dict()]},
            status="completed",
            action_id="action-1",
            plan_step_id="step-1",
        ),
        user_id=1001,
    )
    monkeypatch.setattr(report_writer_module, "load_default_model_config", lambda user_id, database=None: None)
    yield database, store, session
    Database._instance = None
    db_module._db_instance = None
    Config.DB_FILE = original_db_file


def _candidate_report():
    return {
        "report_id": "report-1",
        "session_id": "session-1",
        "status": "generated",
        "scope": {"scope_type": "service", "cluster_name": "prod", "namespace": "orders", "service_name": "orders-api"},
        "scope_key": "service:prod:orders:orders-api",
        "summary": "CPU saturation",
        "root_cause": "CPU saturation is supported",
        "confidence": 80,
        "facts": [{"kind": "fact", "text": "fact", "evidence_ids": ["ev-1"]}],
        "inferences": ["supported"],
        "unresolved_items": [],
        "recommendations": ["Review the next window"],
        "next_actions": ["Compare evidence"],
        "evidence_refs": [{
            "evidence_id": "ev-1",
            "evidence_type": "metric_snapshot",
            "run_id": "run-1",
            "artifact_id": "",
            "external_ref": "",
            "source": "kubelet",
            "source_ref": "metric:ev-1",
            "status": "observed",
        }],
        "evidence_ids": ["ev-1"],
        "evidence_run_ids": ["run-1"],
        "tags": ["agent-report"],
    }


def test_reserved_names_are_mapped_and_root_reparse_is_rejected(monkeypatch, tmp_path):
    root = tmp_path / "reports"
    root.mkdir()
    monkeypatch.setattr(report_writer_module, "REPORT_ROOT", root)
    monkeypatch.setattr(Path, "is_symlink", lambda path: path.resolve() == root.resolve())
    with pytest.raises(ReportGenerationError):
        ReportWriter()._write_markdown("session", "report", "safe")
    for value in ("CON", "NUL", "COM1.txt", "LPT9.log"):
        assert report_writer_module._safe_segment(value, "fallback") not in {"CON", "NUL", "COM1.txt", "LPT9.log"}
        assert memory_module._safe_segment(value, "fallback") not in {"CON", "NUL", "COM1.txt", "LPT9.log"}


def test_existing_candidates_final_reparse_is_rejected(monkeypatch, tmp_path):
    root = tmp_path / "memory" / "services" / "prod" / "orders" / "orders-api"
    root.mkdir(parents=True)
    path = root / "CANDIDATES.md"
    path.write_text("# existing", encoding="utf-8")
    monkeypatch.setattr(Path, "is_symlink", lambda candidate: candidate.name == "CANDIDATES.md")
    with pytest.raises(MemoryCandidateError):
        MemoryCandidateExtractor(memory_root=tmp_path / "memory").append(_candidate_report(), user_id=1001)


def test_memory_append_path_validation_diagnostic_race(tmp_path, monkeypatch):
    original_validate = memory_module._validate_confined_path
    failures = []
    trace_lock = threading.Lock()

    def traced_validate(path, lexical_root, real_root, **kwargs):
        lexical_path = memory_module._lexical_path(path)
        snapshot = {
            "lexical": os.fspath(lexical_path),
            "root": os.fspath(lexical_root),
            "real_root": os.fspath(real_root),
            "real_path_before": os.path.realpath(lexical_path),
            "real_root_now_before": os.path.realpath(lexical_root),
            "path_exists_before": os.path.exists(lexical_path),
            "path_lexists_before": os.path.lexists(lexical_path),
            "root_exists_before": os.path.exists(lexical_root),
        }
        try:
            return original_validate(path, lexical_root, real_root, **kwargs)
        except Exception as exc:
            snapshot.update(
                {
                    "error": type(exc).__name__,
                    "real_path_after": os.path.realpath(lexical_path),
                    "real_root_now_after": os.path.realpath(lexical_root),
                    "path_exists_after": os.path.exists(lexical_path),
                    "path_lexists_after": os.path.lexists(lexical_path),
                    "root_exists_after": os.path.exists(lexical_root),
                }
            )
            with trace_lock:
                failures.append(snapshot)
            raise

    monkeypatch.setattr(memory_module, "_validate_confined_path", traced_validate)
    errors = []
    for iteration in range(30):
        extractor = MemoryCandidateExtractor(memory_root=tmp_path / f"memory-{iteration}")
        with ThreadPoolExecutor(max_workers=8) as pool:
            futures = [pool.submit(extractor.append, _candidate_report(), 1001) for _ in range(8)]
            for future in futures:
                try:
                    future.result()
                except Exception as exc:
                    errors.append(type(exc).__name__ + ": " + str(exc))
    assert not errors and not failures, json.dumps(
        {"errors": errors[:5], "traces": failures[:5]}, ensure_ascii=False, indent=2
    )


def test_report_projection_fails_closed_for_corrupt_and_unsafe_rows(review_env):
    database, store, session = review_env
    database.execute(
        """INSERT INTO diagnosis_reports (id, session_id, version, status, report_json, report_path, evidence_refs_json)
           VALUES ('bad-refs', ?, 1, 'generated', 'not-json', 'C:\\internal\\path', 'DB-SECRET')""",
        (session["id"],),
    )
    database.execute(
        """INSERT INTO diagnosis_reports (id, session_id, version, status, report_json, report_path, evidence_refs_json)
           VALUES ('bad-fields', ?, 2, 'generated', ?, 'C:\\internal\\path', '[]')""",
        (session["id"], json.dumps({"status": "generated", "stdout": "RAW-STDOUT", "prompt": "RAW-PROMPT"})),
    )
    writer = ReportWriter(database=database, session_store=store)
    listed = writer.list_reports(session["id"], 1001)
    serialized = json.dumps(listed)
    assert "DB-SECRET" not in serialized
    assert "RAW-STDOUT" not in serialized
    assert "RAW-PROMPT" not in serialized
    assert all(item["status"] == "corrupt" for item in listed)
    assert writer.get_status(session["id"], 1001)["status"] == "corrupt"


def test_persisted_correlation_unknown_fields_and_raw_text_fail_closed(review_env):
    database, store, session = review_env
    store.append_event(
        session["id"],
        AgentEvent(
            "correlation",
            {
                "plan_id": "plan-1",
                "scope_key": _scope().stable_key(),
                "facts": [{"kind": "fact", "text": "raw stdout leak", "evidence_ids": ["ev-1"]}],
                "inferences": [],
                "unresolved_items": [{"stdout": "RAW-STDOUT"}],
                "supported_hypotheses": [],
                "contradicted_hypotheses": [],
                "evidence_ids": ["ev-1"],
                "status": "complete",
            },
            status="complete",
        ),
        user_id=1001,
    )
    with pytest.raises(ReportGenerationError):
        ReportWriter(database=database, session_store=store).generate(session["id"], 1001)


def test_db_finish_failure_removes_orphan_markdown(review_env, monkeypatch):
    database, store, session = review_env
    writer = ReportWriter(database=database, session_store=store)
    monkeypatch.setattr(writer, "_finish_success", lambda *args, **kwargs: (_ for _ in ()).throw(RuntimeError("finish failed")))
    with pytest.raises(ReportGenerationError):
        writer.generate(session["id"], 1001)
    assert not list(report_writer_module.REPORT_ROOT.rglob("*.md"))


def test_event_failure_is_durable_failed_not_generated(review_env, monkeypatch):
    database, store, session = review_env
    original_append = store.append_event

    def append_event(session_id, event, user_id=None):
        if event.event_type == "report":
            raise RuntimeError("event unavailable")
        return original_append(session_id, event, user_id=user_id)

    monkeypatch.setattr(store, "append_event", append_event)
    with pytest.raises(ReportGenerationError):
        ReportWriter(database=database, session_store=store).generate(session["id"], 1001)
    row = database.fetch_one("SELECT status, error_message FROM diagnosis_reports WHERE version = 1")
    assert row["status"] == "failed"
    assert "repair" in (row["error_message"] or "")


def test_early_report_failure_is_durable_failed_and_traceable(review_env, monkeypatch):
    database, store, session = review_env
    writer = ReportWriter(database=database, session_store=store)

    def fail_before_file(*args, **kwargs):
        raise ReportGenerationError("write failed")

    monkeypatch.setattr(writer, "_write_markdown", fail_before_file)
    with pytest.raises(ReportGenerationError):
        writer.generate(session["id"], 1001)
    row = database.fetch_one("SELECT status, report_json, report_path FROM diagnosis_reports WHERE version = 1")
    event = database.fetch_one(
        "SELECT status, payload_json FROM agent_events WHERE session_id = ? AND event_type = 'report' ORDER BY sequence_no DESC LIMIT 1",
        (session["id"],),
    )
    assert row["status"] == "failed"
    assert row["report_json"] is None
    assert row["report_path"] is None
    assert event["status"] == "failed"
    assert json.loads(event["payload_json"])["status"] == "failed"


def test_case_promotion_rejects_forged_report_identity_and_arrays(review_env):
    database, store, session = review_env
    writer = ReportWriter(database=database, session_store=store)
    report = writer.generate(session["id"], 1001)
    payload = dict(report["report_json"])
    payload["report_id"] = "forged-report"
    payload["session_id"] = "forged-session"
    payload["evidence_refs"] = []
    payload["evidence_ids"] = ["forged-evidence"]
    payload["evidence_run_ids"] = ["forged-run"]
    database.execute("UPDATE diagnosis_reports SET report_json = ?, evidence_refs_json = '[]' WHERE id = ?", (json.dumps(payload), report["report_id"]))
    with pytest.raises(CasePromotionError):
        CasePromoter(database=database, report_writer=writer).promote(report["report_id"], 1001)


def test_latest_plan_is_loaded_after_long_session_tail(review_env):
    database, store, session = review_env
    new_plan = _plan(session["id"], "new-plan")
    with database.connection() as connection:
        for sequence in range(4, 5005):
            connection.execute(
                """INSERT INTO agent_events
                   (id, session_id, sequence_no, round_index, event_type, status, payload_json, created_at)
                   VALUES (?, ?, ?, 0, 'message', 'completed', '{}', CURRENT_TIMESTAMP)""",
                (f"message-{sequence}", session["id"], sequence),
            )
        connection.execute(
            """INSERT INTO agent_events
               (id, session_id, sequence_no, round_index, event_type, status, payload_json, created_at)
               VALUES (?, ?, 5005, 0, 'plan', 'completed', ?, CURRENT_TIMESTAMP)""",
            (uuid.uuid4().hex, session["id"], json.dumps({"plan": new_plan.to_dict()})),
        )
    _, _, plan_event, plan = load_current_plan(store, session["id"], 1001)
    assert plan.plan_id == "new-plan"
    assert plan_event["sequence_no"] == 5005


def test_model_narrative_rejects_hyphenated_anchors_and_paths(review_env, monkeypatch):
    database, store, session = review_env
    monkeypatch.setattr(report_writer_module, "load_default_model_config", lambda user_id, database=None: {"id": 9})
    output = {
        "summary": "run-id=forged evidence-id=forged C:\\internal\\credential.txt",
        "root_cause": "safe",
        "confidence": 80,
        "inferences": [],
        "recommendations": [],
        "next_actions": [],
    }
    with pytest.raises(ReportGenerationError):
        ReportWriter(database=database, session_store=store, model_gateway=_Gateway(output)).generate(session["id"], 1001)


def test_memory_append_requires_server_validated_owner_projection(review_env, tmp_path):
    database, store, session = review_env
    writer = ReportWriter(database=database, session_store=store)
    report = writer.generate(session["id"], 1001)
    forged = dict(report["report_json"])
    forged["evidence_refs"] = []
    forged["evidence_ids"] = ["forged-evidence"]
    forged["evidence_run_ids"] = ["forged-run"]
    with pytest.raises(MemoryCandidateError):
        MemoryCandidateExtractor(memory_root=tmp_path, report_writer=writer).append(
            {"report_json": forged},
            user_id=1001,
        )
