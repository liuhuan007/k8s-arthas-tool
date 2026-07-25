import pytest

from backend.config import Config
from models import db as db_module
from models.db import Database
from services.agent_harness.contracts import AgentEvent, DiagnosisScope
from services.agent_harness.session_store import AgentSessionStore


@pytest.fixture
def session_database(tmp_path):
    original_db_file = Config.DB_FILE
    Config.DB_FILE = str(tmp_path / "agent-sessions.db")
    Database._instance = None
    db_module._db_instance = None
    database = Database()
    database.initialize()
    database.execute(
        "INSERT INTO users (id, username, password_hash, role, status) VALUES (?, ?, ?, ?, ?)",
        (7, "task5-user-7", "hash", "user", "active"),
    )
    database.execute(
        "INSERT INTO users (id, username, password_hash, role, status) VALUES (?, ?, ?, ?, ?)",
        (8, "task5-user-8", "hash", "user", "active"),
    )
    yield database
    Database._instance = None
    db_module._db_instance = None
    Config.DB_FILE = original_db_file


def service_scope():
    return DiagnosisScope(
        scope_type="service",
        cluster_name="prod",
        namespace="order",
        service_name="order-service",
        runtime_target={"status": "unresolved"},
    )


def test_session_and_events_survive_store_recreation(session_database):
    first_store = AgentSessionStore(database=session_database)
    session = first_store.create_session(
        user_id=7,
        scene="diagnosis",
        scope=service_scope(),
        problem="order-service CPU is high",
    )
    first_store.append_event(
        session["id"],
        AgentEvent("analysis", {"symptom": "cpu_high"}, status="completed"),
        user_id=7,
    )

    second_store = AgentSessionStore(database=session_database)
    restored = second_store.get_session(session["id"], user_id=7)
    events = second_store.list_events(session["id"], user_id=7)

    assert restored["id"] == session["id"]
    assert restored["session_id"] == session["id"]
    assert restored["scene"] == "diagnosis"
    assert restored["scope"]["scope_type"] == "service"
    assert restored["scope"]["runtime_target"]["status"] == "unresolved"
    assert restored["problem"] == "order-service CPU is high"
    assert events[0]["type"] == "analysis"
    assert events[0]["sequence_no"] == 1
    assert events[0]["status"] == "completed"


def test_event_sequence_is_strict_and_after_sequence_filters(session_database):
    store = AgentSessionStore(database=session_database)
    session = store.create_session(7, "diagnosis", service_scope(), "CPU high")

    for index in range(5):
        stored = store.append_event(
            session["id"],
            AgentEvent("message", {"role": "user", "content": str(index)}),
            user_id=7,
        )
        assert stored["sequence_no"] == index + 1

    resumed = store.list_events(
        session["id"],
        user_id=7,
        after_sequence=2,
        limit=2,
    )

    assert [event["sequence_no"] for event in resumed] == [3, 4]
    assert [event["payload"]["content"] for event in resumed] == ["2", "3"]


def test_event_task3_columns_round_trip(session_database):
    store = AgentSessionStore(database=session_database)
    session = store.create_session(7, "diagnosis", service_scope(), "CPU high")
    event = AgentEvent(
        event_type="evidence",
        payload={"ok": True},
        status="completed",
        role_key="jvm-role",
        run_id="run-1",
        hypothesis_id="h1",
        plan_step_id="step-1",
        action_id="action-1",
        round_index=2,
    )

    stored = store.append_event(session["id"], event, user_id=7)

    assert stored["status"] == "completed"
    assert stored["role_key"] == "jvm-role"
    assert stored["run_id"] == "run-1"
    assert stored["hypothesis_id"] == "h1"
    assert stored["plan_step_id"] == "step-1"
    assert stored["action_id"] == "action-1"
    assert stored["round_index"] == 2


@pytest.mark.parametrize(
    ("event_type", "status"),
    [("role_start", "running"), ("role_result", "completed")],
)
def test_role_lifecycle_events_round_trip_with_role_key(
    session_database,
    event_type,
    status,
):
    store = AgentSessionStore(database=session_database)
    session = store.create_session(7, "diagnosis", service_scope(), "CPU high")

    stored = store.append_event(
        session["id"],
        AgentEvent(
            event_type=event_type,
            payload={"summary": "safe"},
            status=status,
            role_key="jvm-role",
        ),
        user_id=7,
    )
    restored = store.list_events(session["id"], user_id=7)[0]

    assert stored["role_key"] == "jvm-role"
    assert restored["type"] == event_type
    assert restored["role_key"] == "jvm-role"
    assert restored["status"] == status


def test_session_ownership_is_enforced_for_all_operations(session_database):
    store = AgentSessionStore(database=session_database)
    session = store.create_session(7, "diagnosis", service_scope(), "CPU high")

    assert store.get_session(session["id"], user_id=8) == {}
    assert store.list_sessions(user_id=8) == []
    assert store.update_session(session["id"], 8, status="closed") == {}
    assert store.list_events(session["id"], user_id=8) == []
    with pytest.raises(ValueError, match="session not found"):
        store.append_event(session["id"], AgentEvent("message", {}), user_id=8)
    assert store.delete_session(session["id"], user_id=8) is False
    assert store.get_session(session["id"], user_id=7)["status"] == "active"


def test_update_list_and_delete_session(session_database):
    store = AgentSessionStore(database=session_database)
    session = store.create_session(7, "diagnosis", service_scope(), "CPU high")

    updated = store.update_session(
        session["id"],
        7,
        status="closed",
        current_stage="complete",
    )

    assert updated["status"] == "closed"
    assert updated["current_stage"] == "complete"
    assert updated["closed_at"]
    assert [item["id"] for item in store.list_sessions(7, limit=10)] == [session["id"]]
    assert store.delete_session(session["id"], user_id=7) is True
    assert store.get_session(session["id"], user_id=7) == {}


def test_malformed_stored_json_is_visible_to_callers(session_database):
    store = AgentSessionStore(database=session_database)
    session = store.create_session(7, "diagnosis", service_scope(), "CPU high")
    event = store.append_event(
        session["id"],
        AgentEvent("message", {"role": "user", "content": "hello"}),
        user_id=7,
    )
    session_database.execute(
        "UPDATE agent_sessions SET scope_json = ? WHERE id = ?",
        ("{broken", session["id"]),
    )
    session_database.execute(
        "UPDATE agent_events SET payload_json = ? WHERE id = ?",
        ("[broken", event["id"]),
    )

    restored = store.get_session(session["id"], user_id=7)
    restored_event = store.list_events(session["id"], user_id=7)[0]

    assert restored["scope"] == {}
    assert restored["scope_corrupt"] is True
    assert restored["corruption"] == {"field": "scope", "status": "corrupt"}
    assert "scope_json" not in restored
    assert "scope_json_raw" not in restored
    assert restored_event["payload"] == {"corrupt": True, "status": "corrupt_payload"}
    assert restored_event["payload_corrupt"] is True
    assert restored_event["status"] == "corrupt"
    assert "payload_json" not in restored_event
    assert "payload_json_raw" not in restored_event


def test_normalized_results_remove_raw_json_columns_and_mark_empty_json_corrupt(session_database):
    store = AgentSessionStore(database=session_database)
    session = store.create_session(7, "diagnosis", service_scope(), "CPU high")
    event = store.append_event(
        session["id"],
        AgentEvent("message", {"role": "user", "content": "hello"}),
        user_id=7,
    )

    valid_session = store.get_session(session["id"], user_id=7)
    valid_event = store.list_events(session["id"], user_id=7)[0]
    assert "scope_json" not in valid_session
    assert "payload_json" not in valid_event

    session_database.execute(
        "UPDATE agent_sessions SET scope_json = '' WHERE id = ?",
        (session["id"],),
    )
    session_database.execute(
        "UPDATE agent_events SET payload_json = '' WHERE id = ?",
        (event["id"],),
    )

    corrupt_session = store.get_session(session["id"], user_id=7)
    corrupt_event = store.list_events(session["id"], user_id=7)[0]
    assert corrupt_session["scope_corrupt"] is True
    assert corrupt_session["scope"] == {}
    assert "scope_json" not in corrupt_session
    assert corrupt_event["status"] == "corrupt"
    assert corrupt_event["payload_corrupt"] is True
    assert corrupt_event["payload"] == {"corrupt": True, "status": "corrupt_payload"}
    assert "payload_json" not in corrupt_event


def test_session_stable_scope_cannot_be_replaced(session_database):
    store = AgentSessionStore(database=session_database)
    session = store.create_session(7, "diagnosis", service_scope(), "CPU high")

    with pytest.raises(ValueError, match="stable scope"):
        store.update_session(
            session["id"],
            7,
            scope=DiagnosisScope(scope_type="cluster", cluster_name="other"),
        )

    restored = store.get_session(session["id"], user_id=7)
    assert DiagnosisScope.from_dict(restored["scope"]).stable_key() == service_scope().stable_key()


def test_message_count_counts_only_message_events(session_database):
    store = AgentSessionStore(database=session_database)
    session = store.create_session(7, "diagnosis", service_scope(), "CPU high")
    store.append_event(session["id"], AgentEvent("analysis", {"ok": True}), user_id=7)
    store.append_event(
        session["id"],
        AgentEvent("message", {"role": "user", "content": "hello"}),
        user_id=7,
    )
    store.append_event(session["id"], AgentEvent("evidence", {"ok": True}), user_id=7)

    listed = store.list_sessions(7)

    assert listed[0]["message_count"] == 1


class OwnershipRaceDatabase:
    def __init__(self, database, session_id, replacement_scope):
        self.database = database
        self.session_id = session_id
        self.replacement_scope = replacement_scope
        self.triggered = False

    def __getattr__(self, name):
        return getattr(self.database, name)

    def fetch_one(self, sql, params=()):
        row = self.database.fetch_one(sql, params)
        if (
            not self.triggered
            and "FROM agent_sessions" in sql
            and params == (self.session_id, 7)
        ):
            self.triggered = True
            self.database.execute("DELETE FROM agent_sessions WHERE id = ?", (self.session_id,))
            replacement_store = AgentSessionStore(database=self.database)
            replacement_store.create_session(
                8,
                "diagnosis",
                self.replacement_scope,
                "replacement",
                session_id=self.session_id,
            )
            replacement_store.append_event(
                self.session_id,
                AgentEvent("message", {"role": "assistant", "content": "owner-b-secret"}),
                user_id=8,
            )
        return row


@pytest.mark.parametrize("method_name", ["list_events", "list_recent_events"])
def test_event_reads_apply_ownership_in_the_same_select(session_database, method_name):
    store = AgentSessionStore(database=session_database)
    session = store.create_session(7, "diagnosis", service_scope(), "CPU high")
    store.append_event(
        session["id"],
        AgentEvent("message", {"role": "user", "content": "owner-a"}),
        user_id=7,
    )
    race_database = OwnershipRaceDatabase(session_database, session["id"], service_scope())
    racing_store = AgentSessionStore(database=race_database)

    events = getattr(racing_store, method_name)(session["id"], user_id=7)

    assert [event["payload"]["content"] for event in events] == ["owner-a"]
    assert race_database.triggered is False
