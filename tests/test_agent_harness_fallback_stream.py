import json

import pytest

from api.agent import _iter_fallback_diagnosis_events
from backend.config import Config
from models import db as db_module
from models.db import Database
from services.agent_harness.contracts import DiagnosisScope
from services.agent_harness.diagnostic_reporter import DeterministicDiagnosisReporter
from services.agent_harness.problem_analyzer import ProblemAnalyzer
from services.agent_harness.session_store import AgentSessionStore


def _sse_payloads(chunks):
    payloads = []
    for chunk in chunks:
        for line in chunk.splitlines():
            if line.startswith("data: "):
                payloads.append(json.loads(line[len("data: "):]))
    return payloads


@pytest.fixture
def fallback_session_store(tmp_path):
    original_db_file = Config.DB_FILE
    Config.DB_FILE = str(tmp_path / "fallback-stream.db")
    Database._instance = None
    db_module._db_instance = None
    database = Database()
    database.initialize()
    database.execute(
        "INSERT INTO users (id, username, password_hash, role, status) VALUES (?, ?, ?, ?, ?)",
        (7001, "fallback-user", "hash", "user", "active"),
    )
    store = AgentSessionStore(database=database)
    session = store.create_session(
        7001,
        "diagnosis",
        DiagnosisScope(
            scope_type="service",
            cluster_name="prod",
            namespace="order",
            service_name="order-service",
        ),
        "order-service CPU is high",
    )
    yield store, session
    Database._instance = None
    db_module._db_instance = None
    Config.DB_FILE = original_db_file


def test_fallback_stream_emits_analysis_content_and_done(fallback_session_store):
    store, session = fallback_session_store
    analysis = ProblemAnalyzer().analyze(
        "order-service CPU 又高了",
        {"service_name": "order-service", "cluster_name": "prod", "namespace": "order"},
    )
    content = DeterministicDiagnosisReporter().build_content(analysis, reason="无 AI 配置")

    events = _sse_payloads(
        _iter_fallback_diagnosis_events(store, session["id"], 7001, analysis, content)
    )

    assert [event["type"] for event in events] == ["analysis", "content", "done"]
    assert events[0]["payload"]["symptom"]["type"] == "cpu_high"
    assert "thread -n 5" in events[1]["content"]
    persisted_events = store.list_events(session["id"], user_id=7001)
    assert persisted_events[-1]["type"] == "message"
    assert persisted_events[-1]["payload"]["role"] == "assistant"
    assert "智能诊断结果" in persisted_events[-1]["payload"]["content"]


def test_fallback_stream_preserves_anomaly_events_first(fallback_session_store):
    store, session = fallback_session_store
    analysis = ProblemAnalyzer().analyze(
        "接口响应慢",
        {"service_name": "pay-service", "cluster_name": "prod", "namespace": "pay"},
    )
    content = DeterministicDiagnosisReporter().build_content(analysis)

    events = _sse_payloads(_iter_fallback_diagnosis_events(
        store,
        session["id"],
        7001,
        analysis,
        content,
        anomaly_events=[{"id": 1, "severity": "high"}],
    ))

    assert events[0]["type"] == "anomaly_events"
    assert events[1]["type"] == "analysis"
    persisted_events = store.list_events(session["id"], user_id=7001)
    assert persisted_events[-1]["payload"]["role"] == "assistant"
