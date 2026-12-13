"""Access-control contracts for proactive diagnosis sessions."""

from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest
from flask import Flask
from flask_login import LoginManager

from models.db import Database, db
from models.user import User
from services.agent_harness.contracts import DiagnosisScope
from services.agent_harness.proactive_access import (
    can_view_proactive_session,
    ensure_proactive_system_user,
    proactive_execution_authority,
)
from services.agent_harness.session_store import AgentSessionStore
from services.user_service import UserService


pytestmark = pytest.mark.usefixtures("conformant_database")

SYSTEM_USERNAME = "system:proactive-diagnosis"


def _user(username, *, role="user"):
    return SimpleNamespace(
        id=db.insert(
            "users",
            {
                "username": username,
                "password_hash": "unused-test-hash",
                "role": role,
                "status": "active",
                "auth_source": "local",
            },
        ),
        username=username,
        role=role,
        is_admin=role == "admin",
    )


def _grant_cluster(user_id, cluster_id):
    db.insert("user_clusters", {"user_id": user_id, "cluster_id": cluster_id})


def _grant_namespace(user_id, cluster_id, namespace):
    db.insert(
        "user_namespaces",
        {"user_id": user_id, "cluster_id": cluster_id, "namespace": namespace},
    )


def _pod_scope(cluster="prod", namespace="orders", pod="orders-1"):
    return DiagnosisScope(
        scope_type="pod",
        cluster_name=cluster,
        namespace=namespace,
        pod_name=pod,
    ).to_dict()


def _session(scope=None, *, scene="anomaly_auto", include_scope=True):
    session = {"id": "session-1", "scene": scene}
    if include_scope:
        session["scope"] = scope
    return session


def _authorized_user():
    user = _user("authorized-user")
    _grant_cluster(user.id, "prod")
    _grant_namespace(user.id, "prod", "orders")
    return user


def _persisted_proactive_session(scope=None, *, owner_id=None):
    owner_id = owner_id or ensure_proactive_system_user(database=db)
    scope = DiagnosisScope.from_dict(scope or _pod_scope())
    session, _ = AgentSessionStore().get_or_create_session(
        owner_id, "anomaly_auto", scope, "proactive test", session_id="scoped-session",
    )
    return session


def _authority_target(session, *, user_id=None, **overrides):
    from services.agent_harness.proactive_access import authorize_proactive_target

    scope = session["scope"]
    target = {
        "cluster_name": scope.get("cluster_name"),
        "namespace": scope.get("namespace"),
        "pod_name": scope.get("pod_name"),
        "container_name": scope.get("container_name"),
        "service_name": scope.get("service_name"),
        "workload_kind": scope.get("workload_kind"),
        "workload_name": scope.get("workload_name"),
    }
    target.update(overrides)
    return authorize_proactive_target(session["id"], user_id or session["user_id"], **target)


def test_scope_authority_accepts_only_the_exact_persisted_scope():
    from services.agent_harness.proactive_access import authorize_proactive_scope

    session = _persisted_proactive_session()
    exact_scope = DiagnosisScope.from_dict(session["scope"])

    with proactive_execution_authority(session["id"], session["user_id"], database=db):
        assert authorize_proactive_scope(session["id"], exact_scope, session["user_id"]) is True
        assert authorize_proactive_scope(
            session["id"],
            DiagnosisScope(scope_type="cluster", cluster_name="prod"),
            session["user_id"],
        ) is False
        assert authorize_proactive_scope(
            session["id"],
            DiagnosisScope(scope_type="service", cluster_name="prod", namespace="orders", service_name="orders"),
            session["user_id"],
        ) is False
        assert authorize_proactive_scope(
            session["id"],
            DiagnosisScope(scope_type="pod", cluster_name="prod", namespace="orders", pod_name="orders-2"),
            session["user_id"],
        ) is False
    assert authorize_proactive_scope(session["id"], exact_scope, session["user_id"]) is False


def test_capability_registry_authorizes_only_the_bound_proactive_scope():
    from services.agent_harness.capability_registry import CapabilityRegistry

    session = _persisted_proactive_session()
    registry = CapabilityRegistry(role_registry=SimpleNamespace())
    exact_scope = DiagnosisScope.from_dict(session["scope"])
    widened_scope = DiagnosisScope(scope_type="cluster", cluster_name="prod")

    assert registry._default_authorization(exact_scope, session["user_id"])[0] is False
    with proactive_execution_authority(session["id"], session["user_id"], database=db):
        assert registry._default_authorization(exact_scope, session["user_id"]) == (True, "")
        assert registry._default_authorization(widened_scope, session["user_id"])[0] is False
        ordinary = _user("ordinary-inactive")
        db.execute("UPDATE users SET status = 'inactive' WHERE id = ?", (ordinary.id,))
        assert registry._default_authorization(exact_scope, ordinary.id)[0] is False
    assert registry._default_authorization(exact_scope, session["user_id"])[0] is False


def test_scoped_authority_accepts_exact_persisted_target():
    session = _persisted_proactive_session()

    with proactive_execution_authority(session["id"], session["user_id"], database=db):
        assert _authority_target(session) is True


@pytest.mark.parametrize(
    "override",
    [
        {"cluster_name": "other"},
        {"namespace": "payments"},
        {"pod_name": "orders-2"},
        {"container_name": "sidecar"},
    ],
)
def test_scoped_authority_rejects_target_drift(override):
    session = _persisted_proactive_session()

    with proactive_execution_authority(session["id"], session["user_id"], database=db):
        assert _authority_target(session, **override) is False


def test_scoped_authority_rejects_ordinary_or_forged_system_identity():
    session = _persisted_proactive_session()
    ordinary = _user("inactive-operator")
    db.execute("UPDATE users SET status = 'inactive' WHERE id = ?", (ordinary.id,))

    with proactive_execution_authority(session["id"], session["user_id"], database=db):
        assert _authority_target(session, user_id=ordinary.id) is False
        assert _authority_target(session, user_id=999999) is False
    from services.agent_harness.proactive_access import authorize_proactive_target

    assert authorize_proactive_target(
        session["id"], session["user_id"], cluster_name="prod", namespace="orders", pod_name="orders-1",
    ) is False
    forged = SimpleNamespace(id=ordinary.id, username="operator", auth_source="system")
    from services.agent_harness.proactive_access import is_proactive_system_user

    assert is_proactive_system_user(forged) is False


def test_scoped_authority_rejects_non_proactive_session():
    owner = _user("session-owner")
    scope = DiagnosisScope(scope_type="pod", cluster_name="prod", namespace="orders", pod_name="orders-1")
    session, _ = AgentSessionStore().get_or_create_session(
        owner.id, "diagnosis", scope, "ordinary", session_id="ordinary-session",
    )

    with pytest.raises(PermissionError):
        with proactive_execution_authority(session["id"], owner.id, database=db):
            pass


def test_scoped_authority_does_not_leak_across_sessions_or_threads():
    first = _persisted_proactive_session(_pod_scope())
    second_scope = _pod_scope(pod="orders-2")
    second, _ = AgentSessionStore().get_or_create_session(
        first["user_id"], "anomaly_auto", DiagnosisScope.from_dict(second_scope),
        "another", session_id="scoped-session-2",
    )

    with proactive_execution_authority(first["id"], first["user_id"], database=db):
        with ThreadPoolExecutor(max_workers=1) as pool:
            assert pool.submit(_authority_target, second).result() is False
        assert _authority_target(first) is True
    assert _authority_target(first) is False


def test_workload_authority_accepts_only_recorded_pod_targets():
    scope = DiagnosisScope(
        scope_type="workload", cluster_name="prod", namespace="orders",
        workload_kind="Deployment", workload_name="orders",
        metadata={"targets": [{"pod_name": "orders-1", "containers": [{"name": "app"}]}]},
    ).to_dict()
    session = _persisted_proactive_session(scope)

    with proactive_execution_authority(session["id"], session["user_id"], database=db):
        assert _authority_target(session, pod_name="orders-1", container_name="app") is True
        assert _authority_target(session, pod_name="orders-2", container_name="app") is False
        assert _authority_target(session, pod_name="orders-1", container_name="sidecar") is False
        assert _authority_target(session, workload_kind="StatefulSet") is False


def test_scoped_authority_adds_no_persistent_grants():
    system_id = ensure_proactive_system_user(database=db)
    session = _persisted_proactive_session(owner_id=system_id)

    with proactive_execution_authority(session["id"], system_id, database=db):
        assert _authority_target(session) is True

    assert db.count("user_clusters", "user_id = ?", (system_id,)) == 0
    assert db.count("user_namespaces", "user_id = ?", (system_id,)) == 0
    assert User.get_by_id(system_id).is_active is False


def test_system_username_cannot_be_created_as_an_ordinary_user():
    user = _user("operator", role="admin")

    user_id, error = UserService.create(user.id, SYSTEM_USERNAME, "test-password")

    assert user_id is None
    assert "reserved" in error.lower() or "保留" in error
    assert db.count("users", "username = ?", (SYSTEM_USERNAME,)) == 0


def test_ordinary_user_cannot_be_renamed_to_reserved_system_username():
    user = _user("rename-target")
    operator = _user("rename-operator", role="admin")

    changes, error = UserService.update(operator.id, user.id, username=SYSTEM_USERNAME)

    assert changes is None
    assert "reserved" in error.lower() or "保留" in error
    assert User.get_by_id(user.id).username == "rename-target"


def test_system_account_is_hidden_from_normal_user_lists():
    ordinary_ids = {user.id for user in UserService.get_all()}
    system_id = ensure_proactive_system_user(database=db)

    assert {user.id for user in UserService.get_all()} == ordinary_ids
    assert all(user.username != SYSTEM_USERNAME for user in UserService.get_all())
    assert UserService.get_by_id(system_id).username == SYSTEM_USERNAME


@pytest.mark.parametrize("auth_source", ["local", "ldap"])
def test_system_account_cannot_authenticate(auth_source, monkeypatch):
    from services import auth_service, ldap_service

    system_id = ensure_proactive_system_user(database=db)
    if auth_source == "ldap":
        monkeypatch.setattr(ldap_service.LdapService, "is_enabled", lambda: True)
        monkeypatch.setattr(ldap_service.LdapService, "_search_user_dn", lambda username: "cn=test")
        monkeypatch.setattr(ldap_service.LdapService, "_try_bind", lambda dn, password: True)
        user, error = ldap_service.LdapService.authenticate(SYSTEM_USERNAME, "test-password")
    else:
        user, error = auth_service.AuthService.login(SYSTEM_USERNAME, "test-password")

    assert user is None
    assert error
    assert User.get_by_id(system_id).is_active is False


def test_system_account_without_row_does_not_allow_ldap_auto_provisioning(monkeypatch):
    from services import ldap_service

    monkeypatch.setattr(ldap_service.LdapService, "is_enabled", lambda: True)
    monkeypatch.setattr(ldap_service.LdapService, "_search_user_dn", lambda username: "cn=test")
    monkeypatch.setattr(ldap_service.LdapService, "_try_bind", lambda dn, password: True)

    user, error = ldap_service.LdapService.authenticate(SYSTEM_USERNAME, "test-password")

    assert user is None
    assert error
    assert db.count("users", "username = ?", (SYSTEM_USERNAME,)) == 0


def test_ensure_proactive_system_user_creates_disabled_system_account_once():
    first_id = ensure_proactive_system_user(database=db)
    second_id = ensure_proactive_system_user(database=db)

    row = db.fetch_one("SELECT * FROM users WHERE id = ?", (first_id,))
    assert second_id == first_id
    assert row["username"] == SYSTEM_USERNAME
    assert row["password_hash"] == "!disabled-system-account"
    assert row["role"] == "user"
    assert row["status"] == "inactive"
    assert row["auth_source"] == "system"
    assert db.count("users", "username = ?", (SYSTEM_USERNAME,)) == 1


def test_proactive_session_creation_is_atomic_under_concurrency():
    owner_id = ensure_proactive_system_user(database=db)
    store = AgentSessionStore()
    scope = DiagnosisScope(scope_type="pod", cluster_name="prod", namespace="orders", pod_name="orders-1")

    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(
            lambda _: store.get_or_create_session(owner_id, "anomaly_auto", scope, "same event", session_id="same-event"),
            range(32),
        ))

    assert {item[0]["id"] for item in results} == {"same-event"}
    assert sum(item[1] for item in results) == 1
    assert db.count("agent_sessions", "id = ?", ("same-event",)) == 1


def test_idempotent_session_creation_rejects_owner_conflict():
    owner_id = ensure_proactive_system_user(database=db)
    other_id = db.insert(
        "users",
        {
            "username": "other-session-owner", "password_hash": "unused-test-hash",
            "role": "user", "status": "active", "auth_source": "local",
        },
    )
    store = AgentSessionStore()
    scope = DiagnosisScope(scope_type="pod", cluster_name="prod", namespace="orders", pod_name="orders-1")
    store.get_or_create_session(owner_id, "anomaly_auto", scope, "same event", session_id="same-event")

    with pytest.raises(ValueError, match="identity conflict"):
        store.get_or_create_session(other_id, "anomaly_auto", scope, "forged", session_id="same-event")


def test_ensure_proactive_system_user_rejects_username_collision():
    db.insert(
        "users",
        {
            "username": SYSTEM_USERNAME,
            "password_hash": "ordinary-user-hash",
            "role": "admin",
            "status": "active",
            "auth_source": "local",
        },
    )

    with pytest.raises(ValueError, match="reserved"):
        ensure_proactive_system_user(database=db)


def test_proactive_session_without_user_is_denied():
    assert can_view_proactive_session(None, _session(_pod_scope()), database=db) is False


def test_ordinary_session_is_denied_even_for_admin():
    admin = _user("proactive-admin", role="admin")

    assert (
        can_view_proactive_session(
            admin,
            _session(_pod_scope(), scene="diagnosis"),
            database=db,
        )
        is False
    )


def test_scope_trigger_source_marks_proactive_session():
    user = _authorized_user()
    scope = _pod_scope()
    scope["trigger_source"] = "anomaly_auto"

    assert (
        can_view_proactive_session(
            user,
            _session(scope, scene="diagnosis"),
            database=db,
        )
        is True
    )


def test_admin_can_view_proactive_session_without_readable_scope():
    admin = _user("proactive-admin", role="admin")

    assert (
        can_view_proactive_session(
            admin,
            _session(include_scope=False),
            database=db,
        )
        is True
    )


def test_cluster_grant_is_required_even_when_namespace_is_granted():
    user = _user("namespace-only-user")
    _grant_namespace(user.id, "prod", "orders")

    assert (
        can_view_proactive_session(user, _session(_pod_scope()), database=db)
        is False
    )


def test_namespace_grant_is_required_even_when_cluster_is_granted():
    user = _user("cluster-only-user")
    _grant_cluster(user.id, "prod")

    assert (
        can_view_proactive_session(user, _session(_pod_scope()), database=db)
        is False
    )


def test_authorized_user_can_view_proactive_session():
    user = _authorized_user()

    assert (
        can_view_proactive_session(user, _session(_pod_scope()), database=db)
        is True
    )


def test_explicit_database_is_used_for_identity_and_authorization(tmp_path):
    database = Database.for_path(tmp_path / "explicit.db")
    database.initialize()
    user_id = database.insert(
        "users",
        {
            "username": "explicit-user",
            "password_hash": "unused-test-hash",
            "role": "user",
            "status": "active",
            "auth_source": "local",
        },
    )
    database.insert("user_clusters", {"user_id": user_id, "cluster_id": "prod"})
    database.insert(
        "user_namespaces",
        {"user_id": user_id, "cluster_id": "prod", "namespace": "orders"},
    )
    user = SimpleNamespace(id=user_id, is_admin=False)

    system_user_id = ensure_proactive_system_user(database=database)

    assert database.fetch_one("SELECT id FROM users WHERE id = ?", (system_user_id,))
    assert db.fetch_one("SELECT id FROM users WHERE username = ?", (SYSTEM_USERNAME,)) is None
    assert (
        can_view_proactive_session(user, _session(_pod_scope()), database=database)
        is True
    )


def test_missing_scope_is_denied_for_ordinary_user():
    user = _authorized_user()

    assert (
        can_view_proactive_session(user, _session(include_scope=False), database=db)
        is False
    )


def test_corrupt_scope_is_denied_for_ordinary_user():
    user = _authorized_user()
    system_user_id = ensure_proactive_system_user(database=db)
    store = AgentSessionStore(database=db)
    created = store.create_session(
        system_user_id,
        "anomaly_auto",
        DiagnosisScope.from_dict(_pod_scope()),
    )
    db.execute(
        "UPDATE agent_sessions SET scope_json = ? WHERE id = ?",
        ("{not-json", created["id"]),
    )
    stored = store.get_session(created["id"])

    assert stored["scope_corrupt"] is True
    assert can_view_proactive_session(user, stored, database=db) is False


def test_empty_scope_is_denied_for_ordinary_user():
    user = _authorized_user()

    assert can_view_proactive_session(user, _session({}), database=db) is False


def test_multi_namespace_scope_requires_grants_for_every_namespace():
    user = _authorized_user()
    _grant_namespace(user.id, "prod", "payments")
    scope = DiagnosisScope(
        scope_type="incident",
        incident_id="incident-1",
        related_scopes=[
            DiagnosisScope.from_dict(_pod_scope()),
            DiagnosisScope.from_dict(_pod_scope(namespace="payments", pod="payments-1")),
        ],
    ).to_dict()

    assert can_view_proactive_session(user, _session(scope), database=db) is True


def test_multi_namespace_scope_is_denied_when_one_namespace_is_unauthorized():
    user = _authorized_user()
    scope = DiagnosisScope(
        scope_type="incident",
        incident_id="incident-1",
        related_scopes=[
            DiagnosisScope.from_dict(_pod_scope()),
            DiagnosisScope.from_dict(_pod_scope(namespace="payments", pod="payments-1")),
        ],
    ).to_dict()

    assert can_view_proactive_session(user, _session(scope), database=db) is False


def test_namespace_wildcard_grant_allows_proactive_session():
    user = _user("wildcard-user")
    _grant_cluster(user.id, "prod")
    _grant_namespace(user.id, "prod", "*")

    assert (
        can_view_proactive_session(user, _session(_pod_scope()), database=db)
        is True
    )


def _users_snapshot():
    return db.fetch_all("SELECT * FROM users ORDER BY id")


def _users_api_client(operator_id):
    from api.users import users_bp

    app = Flask(__name__)
    app.config.update(TESTING=True, SECRET_KEY="proactive-user-api-test")
    login_manager = LoginManager(app)

    @login_manager.user_loader
    def load_user(user_id):
        return User.get_by_id(user_id)

    app.register_blueprint(users_bp)
    client = app.test_client()
    with client.session_transaction() as session:
        session["_user_id"] = str(operator_id)
        session["_fresh"] = True
    return client


@pytest.mark.parametrize("operation", ["update", "delete", "set_status"])
def test_proactive_system_account_is_immutable_without_database_mutation(operation):
    system_user_id = ensure_proactive_system_user(database=db)
    before = _users_snapshot()

    with pytest.raises(ValueError, match="system|系统"):
        if operation == "update":
            UserService.update(
                operator_id=999,
                user_id=system_user_id,
                username="stolen-account",
                role="admin",
                status="active",
            )
        elif operation == "delete":
            UserService.delete(operator_id=999, user_id=system_user_id)
        else:
            UserService.set_status(
                operator_id=999,
                user_id=system_user_id,
                status="active",
            )

    assert _users_snapshot() == before


def test_system_account_guard_precedes_last_admin_checks(monkeypatch):
    system_user_id = ensure_proactive_system_user(database=db)
    system_user = User.get_by_id(system_user_id)
    system_user.role = "admin"

    monkeypatch.setattr(User, "get_by_id", lambda user_id: system_user)

    def fail_last_admin_check(role):
        pytest.fail("reserved account must be rejected before last-admin checks")

    monkeypatch.setattr(User, "count_by_role", fail_last_admin_check)

    with pytest.raises(ValueError, match="system|系统"):
        UserService.set_status(operator_id=999, user_id=system_user_id, status="inactive")


def test_last_admin_protection_still_applies_to_regular_accounts(monkeypatch):
    admin = _user("only-admin", role="admin")
    before = _users_snapshot()
    monkeypatch.setattr(User, "count_by_role", lambda role: 1)

    assert UserService.delete(operator_id=999, user_id=admin.id) == "不能删除最后一个 admin 用户"
    assert UserService.set_status(operator_id=999, user_id=admin.id, status="inactive") == "不能停用最后一个 admin 用户"
    assert _users_snapshot() == before


@pytest.mark.parametrize(
    ("method", "path", "payload"),
    [
        ("put", "/api/users/{user_id}", {"username": "stolen-account", "role": "admin", "status": "active"}),
        ("delete", "/api/users/{user_id}", None),
        ("put", "/api/users/{user_id}/status", {"status": "active"}),
    ],
)
def test_user_api_returns_409_for_system_account_without_database_mutation(method, path, payload):
    operator = _user("system-account-api-admin", role="admin")
    system_user_id = ensure_proactive_system_user(database=db)
    before = _users_snapshot()
    client = _users_api_client(operator.id)

    response = getattr(client, method)(
        path.format(user_id=system_user_id),
        json=payload,
    )

    assert response.status_code == 409
    assert response.get_json()["code"] == "system_user_immutable"
    assert _users_snapshot() == before
