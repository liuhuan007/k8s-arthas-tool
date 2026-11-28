import json

import pytest
from flask import Flask
from flask_login import LoginManager, UserMixin, login_user

from models.db import db
from services.agent_harness.evidence_delivery import EvidenceDeliveryService

pytestmark = pytest.mark.usefixtures("conformant_database")


class _User(UserMixin):
    def __init__(self, user_id, role):
        self.id = user_id
        self.role = role
        self.is_admin = role == "admin"


class _Clock:
    now = 1000.0

    def __call__(self):
        return self.now


class _Hub:
    def ingest_task_run(self, record):
        return {"primary_evidence_id": "ev-1", "evidence_ids": ["ev-1"]}


@pytest.fixture
def client():
    from api.task_center import task_bp

    app = Flask(__name__)
    app.secret_key = "test-only"
    manager = LoginManager(app)
    users = {1: _User(1, "admin"), 2: _User(2, "user")}

    @manager.user_loader
    def load_user(user_id):
        return users.get(int(user_id))

    app.register_blueprint(task_bp, url_prefix="/api/tasks")
    return app.test_client(), users


def _insert_dead_letter():
    payload = {
        "artifacts": [], "delivery_state": "dead_letter", "_evidence_delivery": "dead_letter",
        "delivery_cycle": 1, "delivery_attempt_count": 6, "delivery_next_retry_at": None,
    }
    db.execute(
        "INSERT INTO task_logs (id, user_id, status, execution_type, target_json, params_json, "
        "result_json, started_at, finished_at) VALUES ('run-1', 2, 'success', 'script', '{}', '{}', ?, "
        "'2026-11-28T00:00:00', '2026-11-28T00:00:01')",
        (json.dumps(payload),),
    )


def _login(client, users, user_id):
    with client.session_transaction() as session:
        session["_user_id"] = str(user_id)
        session["_fresh"] = True


def test_redrive_route_rejects_non_admin(client):
    http, users = client
    _insert_dead_letter()
    _login(http, users, 2)
    response = http.post("/api/tasks/runs/run-1/evidence/redrive", json={"reason": "verified"})
    assert response.status_code == 403
    assert json.loads(db.fetch_one("SELECT result_json FROM task_logs WHERE id='run-1'")["result_json"])["delivery_cycle"] == 1


def test_redrive_route_requires_reason(client):
    http, users = client
    _insert_dead_letter()
    _login(http, users, 1)
    response = http.post("/api/tasks/runs/run-1/evidence/redrive", json={"reason": " "})
    assert response.status_code == 400
    assert json.loads(db.fetch_one("SELECT result_json FROM task_logs WHERE id='run-1'")["result_json"])["delivery_cycle"] == 1


def test_redrive_route_admin_success_records_operator(client, monkeypatch):
    from api import task_center
    from services.agent_harness import evidence_delivery

    http, users = client
    _insert_dead_letter()
    _login(http, users, 1)
    service = EvidenceDeliveryService(db, clock=_Clock(), hub_factory=lambda database: _Hub())
    monkeypatch.setattr(evidence_delivery, "get_evidence_delivery_service", lambda database: service)
    monkeypatch.setattr(task_center, "_safe_run_id", lambda value: value)

    response = http.post("/api/tasks/runs/run-1/evidence/redrive", json={"reason": "verified downstream"})
    assert response.status_code == 200
    assert response.get_json()["delivery"]["delivery_state"] == "pending"
    payload = json.loads(db.fetch_one("SELECT result_json FROM task_logs WHERE id='run-1'")["result_json"])
    assert payload["delivery_cycle"] == 2
    assert payload["delivery_cycles"][0]["attempt_count"] == 6
    assert payload["redrive_history"][0] == {
        "operator_id": 1, "reason": "verified downstream", "at": 1000.0, "from_cycle": 1,
    }


def test_run_serialization_exposes_delivery_state_without_internal_lease_owner():
    from api.task_center import _row_to_run

    row = {
        "id": "run-1", "target_json": "{}", "params_json": "{}",
        "result_json": json.dumps({
            "delivery_state": "dead_letter", "delivery_cycle": 2,
            "delivery_attempt_count": 6, "delivery_lease_owner": "internal",
        }),
    }
    result = _row_to_run(row)
    assert result["evidence_delivery"] == {
        "state": "dead_letter", "cycle": 2, "attempt_count": 6,
    }
    assert "delivery_lease_owner" not in result["evidence_delivery"]
