import pytest

from backend.config import Config
from models import db as db_module
from models.db import Database
from services.agent_harness.contracts import AgentEvent, DiagnosisScope
from services.agent_harness.session_store import AgentSessionStore


@pytest.fixture
def database(tmp_path):
    original_db_file = Config.DB_FILE
    Config.DB_FILE = str(tmp_path / "harness-store.db")
    Database._instance = None
    db_module._db_instance = None
    database = Database()
    database.initialize()
    database.execute(
        "INSERT INTO users (id, username, password_hash, role, status) VALUES (?, ?, ?, ?, ?)",
        (7, "harness-user", "hash", "user", "active"),
    )
    yield database
    Database._instance = None
    db_module._db_instance = None
    Config.DB_FILE = original_db_file


def _scope():
    return DiagnosisScope(
        scope_type="service",
        cluster_name="prod",
        namespace="order",
        service_name="order-service",
        runtime_target={"connection_id": "prod/order/pod-a"},
    )


def test_create_session_is_persistent_and_scope_keyed(database):
    store = AgentSessionStore(database=database)
    session = store.create_session(
        user_id=7,
        scene="diagnosis",
        scope=_scope(),
        problem="CPU high",
    )

    assert session["scope"]["service_name"] == "order-service"
    assert session["context"]["connection_id"] == "prod/order/pod-a"
    assert session["status"] == "active"


def test_append_and_list_events(database):
    store = AgentSessionStore(database=database)
    session = store.create_session(7, "diagnosis", _scope(), "CPU high")
    store.append_event(
        session["session_id"],
        AgentEvent("analysis", {"ok": True}),
        user_id=7,
    )

    events = store.list_events(session["session_id"], user_id=7)

    assert len(events) == 1
    assert events[0]["type"] == "analysis"
    assert events[0]["sequence_no"] == 1
