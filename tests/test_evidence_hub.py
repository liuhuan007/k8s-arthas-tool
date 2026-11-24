# -*- coding: utf-8 -*-
"""EvidenceHub 单测：证据包脱敏、分析回传校验、GC 事实落库、主动预检委托。

全部使用 conformant_database（临时 SQLite）与内存中的会话事件，不依赖真实集群。
"""

import json
from types import SimpleNamespace

import pytest

from models.db import db
from services.agent_harness.contracts import AgentEvent, DiagnosisScope
from services.agent_harness.evidence_hub import EvidenceHub
from services.agent_harness.session_store import AgentSessionStore

pytestmark = pytest.mark.usefixtures("conformant_database")

USER_ID = 11


def _scope():
    return DiagnosisScope(
        scope_type="pod",
        cluster_name="prod",
        namespace="orders",
        pod_name="orders-1",
    )


@pytest.fixture
def store():
    db.execute(
        "INSERT OR IGNORE INTO users (id, username, password_hash, role) VALUES (?, ?, ?, ?)",
        (USER_ID, "pytest-user", "x", "admin"),
    )
    return AgentSessionStore(database=db)


@pytest.fixture
def hub(store):
    return EvidenceHub(session_store=store, database=db)


def _new_session(store):
    return store.create_session(USER_ID, "diagnosis", _scope(), "CPU high")


def _append_evidence(store, session_id, items, run_id="run-1"):
    store.append_event(
        session_id,
        AgentEvent(
            "evidence",
            {"evidence_items": items, "run_id": run_id, "status": "success"},
            status="completed",
            run_id=run_id,
        ),
        user_id=USER_ID,
    )


def test_get_evidence_bundle_strips_sensitive_fields(store, hub):
    session = _new_session(store)
    _append_evidence(store, session["id"], [{
        "evidence_id": "ev-1",
        "evidence_type": "mcp_result",
        "summary": "collected",
        "attributes": {
            "connection_id": "conn-1",
            "token": "tok",
            "password": "pw",
            "api_key": "key",
            "nested": {"secret": "s", "safe": "keep"},
        },
    }])

    bundle = hub.get_evidence_bundle(session["id"], USER_ID)

    assert bundle["session_id"] == session["id"]
    assert bundle["evidence_count"] == 1
    assert bundle["evidence_ids"] == ["ev-1"]
    attributes = bundle["evidence_items"][0]["attributes"]
    assert set(attributes) == {"nested"}
    assert attributes["nested"] == {"safe": "keep"}


def test_get_evidence_bundle_rejects_other_owner(store, hub):
    session = _new_session(store)

    with pytest.raises(LookupError):
        hub.get_evidence_bundle(session["id"], USER_ID + 1)


def test_ingest_feedback_verifies_evidence_ids_and_drops_dangerous_actions(store, hub):
    session = _new_session(store)
    _append_evidence(store, session["id"], [{
        "evidence_id": "ev-known",
        "evidence_type": "gc_log_facts",
    }])

    result = hub.ingest_analysis_feedback(session["id"], USER_ID, {
        "summary": "GC pause spike",
        "root_cause": "old gen pressure",
        "supporting_evidence_ids": ["ev-known", "ev-ghost"],
        "suggested_actions": [
            {"execution_source": "mcp_tool", "source_id": "thread_top", "params": {"command": "rm -rf /"}},
            {"execution_source": "mcp_tool", "source_id": "thread_top", "params": {"count": 5}},
            {"source": "mcp_tool", "source_id": "profiler_cpu", "params": {"token": "x", "duration": 10}},
        ],
    })

    assert result["ok"] is True
    assert result["verified_evidence_ids"] == ["ev-known"]
    assert result["unverified_evidence_ids"] == ["ev-ghost"]
    assert result["suggested_actions_count"] == 2

    events = store.list_events(session["id"], user_id=USER_ID)
    stored = next(e for e in events if (e.get("type") or e.get("event_type")) == "external_analysis")
    payload = stored["payload"]
    assert payload["supporting_evidence_ids"] == ["ev-known"]
    assert payload["unverified_evidence_ids"] == ["ev-ghost"]
    assert payload["requires_human_decision"] is True
    serialized = json.dumps(payload, ensure_ascii=False)
    assert "rm -rf" not in serialized
    assert all(action.get("requires_human_confirmation") for action in payload["suggested_actions"])


def test_record_gc_facts_writes_governed_evidence(store, hub):
    session = _new_session(store)
    facts = {
        "log_format": "jdk8",
        "pause_count": 12,
        "full_gc_count": 2,
        "pause_ms_p95": 180.5,
        "pause_ms_max": 420.0,
        "throughput_percent": 97.2,
        "top_cause": "Allocation Failure",
    }

    recorded = hub.record_gc_facts(session["id"], USER_ID, facts, log_path="/tmp/gc.log")

    assert recorded["evidence_id"].startswith("ev-")
    bundle = hub.get_evidence_bundle(session["id"], USER_ID)
    assert recorded["evidence_id"] in bundle["evidence_ids"]
    item = next(i for i in bundle["evidence_items"] if i["evidence_id"] == recorded["evidence_id"])
    assert item["evidence_type"] == "gc_log_facts"
    assert item["run_id"] == recorded["run_id"]
    assert item["attributes"]["headline_pause_count"] == 12
    assert item["attributes"]["headline_full_gc_count"] == 2
    assert item["attributes"]["headline_top_cause"] == "Allocation Failure"


def test_trigger_proactive_triage_creates_session_and_brief(store, hub, monkeypatch):
    captured = {}

    class _FakeOrchestrator:
        def __init__(self, **kwargs):
            captured["orchestrator_kwargs"] = sorted(kwargs)

        def advance(self, session_id, user_id, trigger):
            captured["advance"] = (session_id, user_id, trigger)
            return SimpleNamespace(
                state="need_confirmation",
                required_action={"type": "confirm"},
                report_id=None,
            )

    monkeypatch.setattr(
        "services.agent_harness.diagnosis_run_orchestrator.DiagnosisRunOrchestrator",
        _FakeOrchestrator,
    )
    monkeypatch.setattr(
        EvidenceHub,
        "notify_external_webhooks",
        staticmethod(lambda *args, **kwargs: None),
    )

    brief = hub.trigger_proactive_triage(
        event_id=7,
        cluster="prod",
        namespace="orders",
        pod="orders-1",
        rule_name="cpu_high",
        severity="warning",
        message="cpu > 90%",
        user_id=USER_ID,
    )

    assert brief["type"] == "proactive_diagnosis_brief"
    assert brief["event_id"] == 7
    assert brief["state"] == "need_confirmation"
    assert captured["advance"][0] == brief["session_id"]
    assert captured["advance"][1] == USER_ID
    assert captured["advance"][2] == "start"
    session = store.get_session(brief["session_id"], user_id=USER_ID)
    assert session["scope"]["pod_name"] == "orders-1"
    assert "[主动异常预检]" in session["problem"]
