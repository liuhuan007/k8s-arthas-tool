from types import SimpleNamespace

from flask import Flask

from api import agent as agent_module
from api import performance_diagnose as performance_module


class _Writer:
    def __init__(self, **kwargs):
        self.calls = []

    def generate(self, session_id, user_id):
        self.calls.append(("generate", session_id, user_id))
        return {"report_id": "report-1", "session_id": session_id, "version": 1, "status": "generated"}

    def regenerate(self, session_id, user_id):
        self.calls.append(("regenerate", session_id, user_id))
        return {"report_id": "report-2", "session_id": session_id, "version": 2, "status": "generated"}

    def list_reports(self, session_id, user_id):
        self.calls.append(("list", session_id, user_id))
        return [{"report_id": "report-1", "session_id": session_id, "status": "generated"}]

    def get_report(self, report_id, user_id):
        self.calls.append(("get", report_id, user_id))
        return {"report_id": report_id, "session_id": "session-1", "status": "generated"}

    def get_latest_generated(self, session_id, user_id):
        self.calls.append(("latest", session_id, user_id))
        return {"report_id": "report-1", "session_id": session_id, "status": "generated"}


class _Promoter:
    def __init__(self, **kwargs):
        self.calls = []

    def promote(self, report_id, user_id):
        self.calls.append((report_id, user_id))
        return {"case_id": 11, "status": "draft", "report_id": report_id}


class _Extractor:
    def __init__(self, **kwargs):
        self.calls = []

    def append(self, report, user_id, evidence_case_ids=None):
        self.calls.append((report, user_id, evidence_case_ids))
        return {"candidate_ids": ["mc-1"], "path": "data/memory/services/prod/orders/orders-api/CANDIDATES.md"}


def _status(response):
    return response[1] if isinstance(response, tuple) else response.status_code


def _response(response):
    return response[0] if isinstance(response, tuple) else response


def test_agent_report_case_memory_routes_are_owner_filtered_and_reject_unknown_fields(monkeypatch):
    writer = _Writer()
    promoter = _Promoter()
    extractor = _Extractor()
    monkeypatch.setattr(agent_module, "ReportWriter", lambda **kwargs: writer)
    monkeypatch.setattr(agent_module, "CasePromoter", lambda **kwargs: promoter)
    monkeypatch.setattr(agent_module, "MemoryCandidateExtractor", lambda **kwargs: extractor)
    monkeypatch.setattr(agent_module, "current_user", SimpleNamespace(id=1001))
    monkeypatch.setattr(agent_module, "get_agent_session_store", lambda **kwargs: SimpleNamespace(get_session=lambda *args, **inner_kwargs: {"id": "session-1", "user_id": 1001}))
    app = Flask(__name__)

    with app.test_request_context("/api/agent/sessions/session-1/report", method="POST", json={}):
        response = agent_module.create_agent_report.__wrapped__("session-1")
    assert _status(response) == 201
    assert _response(response).get_json()["report"]["report_id"] == "report-1"

    with app.test_request_context("/api/agent/sessions/session-1/report", method="POST", json={"diagnosis": {}}):
        response = agent_module.create_agent_report.__wrapped__("session-1")
    assert _status(response) == 400

    with app.test_request_context("/api/agent/sessions/session-1/reports"):
        response = agent_module.list_agent_reports.__wrapped__("session-1")
    assert _status(response) == 200
    assert _response(response).get_json()["reports"][0]["report_id"] == "report-1"

    with app.test_request_context("/api/agent/sessions/session-1/reports/report-1"):
        response = agent_module.get_agent_report.__wrapped__("session-1", "report-1")
    assert _status(response) == 200

    with app.test_request_context("/api/agent/sessions/session-1/promote-case", method="POST", json={}):
        response = agent_module.promote_agent_case.__wrapped__("session-1")
    assert _status(response) == 201
    assert promoter.calls == [("report-1", 1001)]

    with app.test_request_context("/api/agent/sessions/session-1/memory-candidates", method="POST", json={"evidence_case_ids": [12]}):
        response = agent_module.append_agent_memory_candidates.__wrapped__("session-1")
    assert _status(response) == 201
    assert extractor.calls[0][2] == [12]


def test_report_regeneration_and_detail_reject_cross_session(monkeypatch):
    writer = _Writer()
    monkeypatch.setattr(agent_module, "ReportWriter", lambda **kwargs: writer)
    monkeypatch.setattr(agent_module, "current_user", SimpleNamespace(id=1001))
    monkeypatch.setattr(agent_module, "get_agent_session_store", lambda **kwargs: SimpleNamespace(get_session=lambda *args, **inner_kwargs: {"id": "session-1", "user_id": 1001}))
    app = Flask(__name__)

    with app.test_request_context("/api/agent/sessions/session-1/report/regenerate", method="POST", json={}):
        response = agent_module.regenerate_agent_report.__wrapped__("session-1")
    assert _status(response) == 201
    assert writer.calls[-1][0] == "regenerate"

    with app.test_request_context("/api/agent/sessions/other/reports/report-1"):
        response = agent_module.get_agent_report.__wrapped__("other", "report-1")
    assert _status(response) == 404


def test_old_performance_report_route_only_forwards_session_id(monkeypatch):
    writer = _Writer()
    monkeypatch.setattr(performance_module, "ReportWriter", lambda **kwargs: writer)
    monkeypatch.setattr(performance_module, "current_user", SimpleNamespace(id=1001))
    app = Flask(__name__)

    with app.test_request_context(
        "/api/ai/diagnose_performance/report",
        method="POST",
        json={"session_id": "session-1", "regenerate": True},
    ):
        response = performance_module.generate_diagnose_report.__wrapped__()
    assert _status(response) == 201
    assert _response(response).get_json()["deprecated"] is True
    assert writer.calls == [("regenerate", "session-1", 1001)]

    with app.test_request_context(
        "/api/ai/diagnose_performance/report",
        method="POST",
        json={"session_id": "session-1", "diagnosis": {"facts": ["forged"]}},
    ):
        response = performance_module.generate_diagnose_report.__wrapped__()
    assert _status(response) == 400


def test_analysis_feedback_route_propagates_report_refresh_status(monkeypatch):
    class _Hub:
        def ingest_analysis_feedback(self, session_id, user_id, payload, *, agent_source):
            return {
                "ok": True,
                "report_id": "report-2",
                "report_version": 2,
                "report_status": "generated",
            }

    monkeypatch.setattr("services.agent_harness.evidence_hub.get_evidence_hub", lambda **kwargs: _Hub())
    monkeypatch.setattr(agent_module, "current_user", SimpleNamespace(id=1001))
    app = Flask(__name__)

    with app.test_request_context(
        "/api/agent/sessions/session-1/feedback",
        method="POST",
        json={"summary": "External analysis", "agent_source": "external_mcp"},
    ):
        response = agent_module.submit_session_analysis_feedback.__wrapped__("session-1")

    assert _status(response) == 200
    body = _response(response).get_json()
    assert body["success"] is True
    assert body["report_id"] == "report-2"
    assert body["report_version"] == 2
    assert body["report_status"] == "generated"
