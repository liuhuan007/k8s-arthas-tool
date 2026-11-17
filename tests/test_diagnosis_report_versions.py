import json
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from backend.config import Config
from models import db as db_module
from models.db import Database
from services.agent_harness.contracts import AgentEvent, DiagnosisPlan, DiagnosisScope, Evidence, PlanStep
from services.agent_harness.report_writer import (
    ReportConflictError,
    ReportDataCorruptError,
    ReportGenerationError,
    ReportWriter,
)
from services.agent_harness.case_promoter import CasePromotionError, CasePromoter
from services.agent_harness.session_store import AgentSessionStore
from services.agent_harness import report_writer as report_writer_module


def _scope(service="orders-api"):
    return DiagnosisScope(
        scope_type="service",
        cluster_name="prod",
        namespace="orders",
        service_name=service,
        runtime_target={"status": "resolved", "pod_name": "orders-1"},
    )


def _plan(session_id, plan_id="plan-1", action_id="action-1"):
    return DiagnosisPlan(
        plan_id=plan_id,
        session_id=session_id,
        scope_key=_scope().stable_key(),
        status="active",
        steps=[
            PlanStep(
                action_id=action_id,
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
    return Evidence(
        evidence_id=evidence_id,
        evidence_type="metric_snapshot",
        source="kubelet",
        source_ref=f"metric:{evidence_id}",
        summary="authoritative CPU snapshot",
        scope_snapshot={**_scope().to_dict(), "scope_key": _scope().stable_key()},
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
        status="success",
    )


class _Gateway:
    def __init__(self, content=None, callback=None, error=None):
        self.content = content or {
            "summary": "CPU saturation is observed",
            "root_cause": "The CPU snapshot supports saturation",
            "confidence": 82,
            "inferences": ["CPU saturation is supported by the current snapshot"],
            "recommendations": ["Collect a short bounded profile"],
            "next_actions": ["Review the next evidence window"],
        }
        self.callback = callback
        self.error = error
        self.calls = 0

    def complete(self, request, user_id):
        self.calls += 1
        if self.callback:
            self.callback()
        if self.error:
            raise self.error
        return SimpleNamespace(content=json.dumps(self.content, ensure_ascii=False), raw_metadata={})


@pytest.fixture
def report_env(tmp_path, monkeypatch):
    original_db_file = Config.DB_FILE
    Config.DB_FILE = str(tmp_path / "task10-reports.db")
    Database._instance = None
    db_module._db_instance = None
    database = Database()
    database.initialize()
    for user_id in (1001, 1002):
        database.execute(
            "INSERT INTO users (id, username, password_hash, role, status) VALUES (?, ?, ?, ?, ?)",
            (user_id, f"task10-user-{user_id}", "hash", "user", "active"),
        )
    for config_id in (7, 9):
        database.execute(
            """INSERT INTO model_configs
               (id, user_id, config_name, provider_key, base_url, model_name, api_key_ciphertext, options_json, is_default, is_enabled)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0, 1)""",
            (config_id, 1001, f"task10-config-{config_id}", "openai-compatible", "http://127.0.0.1", "test-model", "", "{}"),
        )
    monkeypatch.setattr(report_writer_module, "REPORT_ROOT", tmp_path / "reports")
    store = AgentSessionStore(database=database)
    session = store.create_session(1001, "diagnosis", _scope(), "CPU is high", session_id="session-1")
    plan = _plan(session["id"])
    store.append_event(
        session["id"],
        AgentEvent(
            "role_result",
            {"hypotheses": [{"hypothesis_id": "h1", "title": "CPU saturation", "confidence": 90}]},
            status="completed",
            role_key="jvm-role",
        ),
        user_id=1001,
    )
    store.append_event(
        session["id"],
        AgentEvent(
            "plan",
            {
                "plan": plan.to_dict(),
                "hypotheses": [{"hypothesis_id": "h1", "title": "CPU saturation", "required_evidence": ["metric_snapshot"]}],
            },
            status="completed",
        ),
        user_id=1001,
    )
    store.append_event(
        session["id"],
        AgentEvent(
            "evidence",
            {
                "plan_id": plan.plan_id,
                "run_id": "run-1",
                "status": "success",
                "evidence_items": [_evidence(session["id"], plan.plan_id).to_dict()],
            },
            status="completed",
            run_id="run-1",
            action_id="action-1",
            plan_step_id="step-1",
        ),
        user_id=1001,
    )
    store.append_event(
        session["id"],
        AgentEvent(
            "evidence",
            {
                "plan_id": "old-plan",
                "run_id": "run-stale",
                "status": "success",
                "evidence_items": [_evidence(session["id"], "old-plan", "ev-stale", "run-stale").to_dict()],
            },
            status="completed",
            run_id="run-stale",
            action_id="action-1",
            plan_step_id="step-1",
        ),
        user_id=1001,
    )
    yield database, store, session
    Database._instance = None
    db_module._db_instance = None
    Config.DB_FILE = original_db_file


def _writer(database, store, gateway=None):
    return ReportWriter(database=database, session_store=store, model_gateway=gateway)


def test_not_generated_is_virtual_and_owner_filtered(report_env):
    database, store, session = report_env
    writer = _writer(database, store)

    assert writer.get_status(session["id"], 1001)["status"] == "not_generated"
    assert writer.list_reports(session["id"], 1001) == []
    assert writer.list_reports(session["id"], 1002) == []
    assert writer.get_status(session["id"], 1002)["status"] == "not_generated"


def test_first_generate_and_regenerate_allocate_preserving_versions(report_env, monkeypatch):
    database, store, session = report_env
    monkeypatch.setattr(report_writer_module, "load_default_model_config", lambda user_id, database=None: None)
    writer = _writer(database, store)

    first = writer.generate(session["id"], 1001)
    with pytest.raises(ReportConflictError):
        writer.generate(session["id"], 1001)
    second = writer.regenerate(session["id"], 1001)

    assert first["version"] == 1
    assert second["version"] == 2
    assert first["report_id"] != second["report_id"]
    assert writer.get_report(first["report_id"], 1001)["status"] == "generated"
    assert writer.get_status(session["id"], 1001)["report_id"] == second["report_id"]


def test_generating_is_observable_before_success_and_failed_versions_remain_traceable(report_env, monkeypatch):
    database, store, session = report_env
    monkeypatch.setattr(report_writer_module, "load_default_model_config", lambda user_id, database=None: {"id": 7})
    observed = []
    gateway = _Gateway(callback=lambda: observed.append(database.fetch_all("SELECT version, status FROM diagnosis_reports ORDER BY version")))
    writer = _writer(database, store, gateway)

    generated = writer.generate(session["id"], 1001)
    assert observed == [[{"version": 1, "status": "generating"}]]
    assert generated["status"] == "generated"

    failing = _Gateway(error=RuntimeError("provider secret should be hidden"))
    writer = _writer(database, store, failing)
    with pytest.raises(ReportGenerationError):
        writer.regenerate(session["id"], 1001)
    rows = database.fetch_all("SELECT version, status, error_message FROM diagnosis_reports ORDER BY version")
    assert [(row["version"], row["status"]) for row in rows] == [(1, "generated"), (2, "failed")]
    assert rows[-1]["error_message"] == "report generation failed"


def test_stale_generating_report_is_failed_before_recovery_version(report_env, monkeypatch):
    database, store, session = report_env
    monkeypatch.setattr(report_writer_module, "load_default_model_config", lambda user_id, database=None: None)
    stale_created_at = (datetime.now(timezone.utc) - timedelta(minutes=10)).isoformat()
    database.execute(
        """INSERT INTO diagnosis_reports
           (id, session_id, version, status, evidence_refs_json, prompt_revision, created_at)
           VALUES (?, ?, ?, 'generating', '[]', ?, ?)""",
        ("stale-report", session["id"], 1, "test", stale_created_at),
    )

    recovered = _writer(database, store).recover_stale_generation(
        session["id"],
        1001,
        stale_after_seconds=1,
    )

    rows = database.fetch_all(
        "SELECT version, status, error_message FROM diagnosis_reports ORDER BY version"
    )
    assert recovered["version"] == 2
    assert [(row["version"], row["status"]) for row in rows] == [
        (1, "failed"),
        (2, "generated"),
    ]
    assert rows[0]["error_message"] == "stale report generation recovered"


def test_concurrent_regeneration_allocates_unique_sequential_versions(report_env, monkeypatch):
    database, store, session = report_env
    monkeypatch.setattr(report_writer_module, "load_default_model_config", lambda user_id, database=None: None)
    writer = _writer(database, store)
    writer.generate(session["id"], 1001)

    def regenerate():
        return writer.regenerate(session["id"], 1001)["version"]

    with ThreadPoolExecutor(max_workers=2) as pool:
        versions = sorted(pool.map(lambda _: regenerate(), range(2)))
    assert versions == [2, 3]
    assert [row["version"] for row in database.fetch_all("SELECT version FROM diagnosis_reports ORDER BY version")] == [1, 2, 3]


def test_model_output_cannot_replace_server_facts_or_evidence_refs(report_env, monkeypatch):
    database, store, session = report_env
    monkeypatch.setattr(report_writer_module, "load_default_model_config", lambda user_id, database=None: {"id": 9})
    gateway = _Gateway()
    report = _writer(database, store, gateway).generate(session["id"], 1001)

    facts = report["report_json"]["facts"]
    refs = report["report_json"]["evidence_refs"]
    assert report["report_json"]["participating_roles"] == [
        {"role_key": "jvm-role", "status": "completed"}
    ]
    assert "participating_experts" not in report["report_json"]
    assert facts
    assert all("ev-1" in item["evidence_ids"] for item in facts)
    assert refs == [{
        "evidence_id": "ev-1",
        "evidence_type": "metric_snapshot",
        "run_id": "run-1",
        "artifact_id": "",
        "external_ref": "",
        "source": "kubelet",
        "source_ref": "metric:ev-1",
        "status": "success",
    }]
    assert "attributes" not in json.dumps(refs)


def test_unsafe_model_output_fails_the_new_version(monkeypatch, report_env):
    database, store, session = report_env
    monkeypatch.setattr(report_writer_module, "load_default_model_config", lambda user_id, database=None: {"id": 9})
    gateway = _Gateway(content={
        "summary": "leak secret-token",
        "root_cause": "unsafe",
        "confidence": 90,
        "inferences": [],
        "recommendations": [],
        "next_actions": [],
    })
    with pytest.raises(ReportGenerationError):
        _writer(database, store, gateway).generate(session["id"], 1001)
    row = database.fetch_one("SELECT status FROM diagnosis_reports WHERE version = 1")
    assert row["status"] == "failed"


def test_current_plan_only_evidence_and_corrupt_payload_fail_closed(report_env, monkeypatch):
    database, store, session = report_env
    monkeypatch.setattr(report_writer_module, "load_default_model_config", lambda user_id, database=None: None)
    report = _writer(database, store).generate(session["id"], 1001)
    assert report["report_json"]["evidence_run_ids"] == ["run-1"]
    assert "run-stale" not in json.dumps(report)

    store.append_event(
        session["id"],
        AgentEvent(
            "evidence",
            {
                "plan_id": "plan-1",
                "run_id": "run-1",
                "status": "success",
                "evidence_items": [_evidence(session["id"], "plan-1", "ev-mismatch").to_dict()],
            },
            status="completed",
            run_id="run-1",
            action_id="not-a-plan-action",
        ),
        user_id=1001,
    )
    database.execute(
        "UPDATE agent_events SET payload_json = ? WHERE event_type = 'evidence' AND payload_json LIKE '%ev-1%'",
        ("not-json",),
    )
    with pytest.raises(ReportGenerationError):
        _writer(database, store).regenerate(session["id"], 1001)


def test_markdown_is_confined_atomic_and_redacted(report_env, monkeypatch):
    database, store, session = report_env
    monkeypatch.setattr(report_writer_module, "load_default_model_config", lambda user_id, database=None: None)
    report = _writer(database, store).generate(session["id"], 1001)
    path = report_writer_module.REPORT_ROOT / "session-1" / "{}.md".format(report["report_id"])
    assert path.resolve().is_relative_to(report_writer_module.REPORT_ROOT.resolve())
    assert path.exists()
    content = path.read_text(encoding="utf-8")
    assert all(marker not in content.lower() for marker in ("stdout", "stderr", "prompt", "token", "secret"))
    assert "Facts" in content
    assert "Evidence references" in content
    assert "run-1" in content


def test_corrupt_json_is_handled_without_leaking_internal_data(report_env):
    database, store, session = report_env
    database.execute(
        "INSERT INTO diagnosis_reports (id, session_id, version, status, report_json) VALUES (?, ?, ?, ?, ?)",
        ("bad-report", session["id"], 1, "generated", "not-json"),
    )
    writer = _writer(database, store)
    listed = writer.list_reports(session["id"], 1001)
    assert listed[0]["corrupt"] is True
    with pytest.raises(ReportDataCorruptError):
        writer.get_report("bad-report", 1001)


def test_case_promotion_is_draft_idempotent_and_matches_unique_runs(report_env, monkeypatch):
    database, store, session = report_env
    monkeypatch.setattr(report_writer_module, "load_default_model_config", lambda user_id, database=None: None)
    writer = _writer(database, store)
    report = writer.generate(session["id"], 1001)
    promoter = CasePromoter(database=database, report_writer=writer)

    first = promoter.promote(report["report_id"], 1001)
    second = promoter.promote(report["report_id"], 1001)
    case = database.fetch_one(
        """SELECT status, symptoms, scope_type, scope_key, scope_json, source_session_id, source_report_id,
                  evidence_run_ids_json, applicability
           FROM diagnosis_cases WHERE id = ?""",
        (first["case_id"],),
    )
    matches = database.fetch_all(
        """SELECT session_id, report_id, match_reason_json, status
           FROM case_matches WHERE case_id = ?""",
        (first["case_id"],),
    )

    assert first["case_id"] == second["case_id"]
    assert case["status"] == "draft"
    assert json.loads(case["symptoms"])["report_id"] == report["report_id"]
    assert case["scope_type"] == "service"
    assert case["scope_key"] == _scope().stable_key()
    assert json.loads(case["scope_json"])["service_name"] == "orders-api"
    assert case["source_session_id"] == session["id"]
    assert case["source_report_id"] == report["report_id"]
    assert json.loads(case["evidence_run_ids_json"]) == ["run-1"]
    assert case["applicability"] == "scope_only"
    assert len(matches) == 1
    assert matches[0]["session_id"] == session["id"]
    assert matches[0]["report_id"] == report["report_id"]
    assert matches[0]["status"] == "matched"
    assert json.loads(matches[0]["match_reason_json"]) == {"evidence_ids": ["ev-1"], "run_id": "run-1"}


def test_case_promotion_requires_evidence_and_real_run_ids(report_env, monkeypatch):
    database, store, session = report_env
    monkeypatch.setattr(report_writer_module, "load_default_model_config", lambda user_id, database=None: None)
    writer = _writer(database, store)
    report = writer.generate(session["id"], 1001)
    payload = dict(report["report_json"])
    payload["evidence_refs"] = []
    payload["evidence_ids"] = []
    payload["evidence_run_ids"] = []
    database.execute("UPDATE diagnosis_reports SET report_json = ?, evidence_refs_json = '[]' WHERE id = ?", (json.dumps(payload), report["report_id"]))
    with pytest.raises(CasePromotionError):
        CasePromoter(database=database, report_writer=writer).promote(report["report_id"], 1001)
