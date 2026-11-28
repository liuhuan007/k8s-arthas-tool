import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from flask import Flask, request

from backend.config import Config
from models import db as db_module
from models.db import Database


@pytest.fixture
def fresh_db(tmp_path, monkeypatch):
    monkeypatch.setenv("MODEL_CONFIG_ENCRYPTION_KEY", "task-7-test-encryption-key")
    original_db_file = Config.DB_FILE
    Config.DB_FILE = str(tmp_path / "task-7-mcp.db")
    Database._instance = None
    db_module._db_instance = None
    database = Database()
    database.initialize()
    yield database
    Database._instance = None
    db_module._db_instance = None
    Config.DB_FILE = original_db_file


def _service_scope():
    return {
        "scope_type": "service",
        "cluster_name": "prod",
        "namespace": "order",
        "service_name": "order-service",
        "container_name": "app",
    }


def _token_entry(user_id, **overrides):
    entry = {
        "id": 71,
        "token": "service-token-secret",
        "name": "service-token",
        "user_id": user_id,
        "is_active": 1,
        "expires_at": (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat(),
        "scope_type": "service",
        "scope_json": json.dumps(_service_scope()),
        "allowed_tools_json": json.dumps(["jvm_dashboard"]),
    }
    entry.update(overrides)
    return entry


def _connection(pod_name, container_name="app"):
    return SimpleNamespace(
        target=SimpleNamespace(
            cluster_name="prod",
            namespace="order",
            pod_name=pod_name,
            container=container_name,
        ),
        client=object(),
        local_port=45678,
    )


def test_same_service_token_resolves_replacement_pod_on_every_list_or_call():
    import api.mcp_proxy as mcp_proxy

    resolver_calls = []
    resolved_pods = iter(("order-old", "order-new"))

    def runtime_resolver(scope, user_id):
        pod_name = next(resolved_pods)
        resolver_calls.append((scope.stable_key(), user_id, pod_name))
        return {
            "status": "resolved",
            "cluster_name": "prod",
            "namespace": "order",
            "pod_name": pod_name,
            "container_name": "app",
        }

    connections = {
        "conn-old": {"owner_user_id": 7, "conn": _connection("order-old")},
        "conn-new": {"owner_user_id": 7, "conn": _connection("order-new")},
    }
    token = _token_entry(7)

    first, first_error = mcp_proxy.resolve_mcp_token_connection(
        token,
        runtime_scope_resolver=runtime_resolver,
        connection_provider=lambda: connections,
    )
    second, second_error = mcp_proxy.resolve_mcp_token_connection(
        token,
        runtime_scope_resolver=runtime_resolver,
        connection_provider=lambda: connections,
    )

    assert first_error is None
    assert second_error is None
    assert first["connection_id"] == "conn-old"
    assert second["connection_id"] == "conn-new"
    assert first["stable_scope_key"] == second["stable_scope_key"]
    assert [call[2] for call in resolver_calls] == ["order-old", "order-new"]


def test_service_scope_resolution_is_owner_isolated_and_container_aware():
    import api.mcp_proxy as mcp_proxy

    token = _token_entry(7)
    connections = {
        "foreign": {"owner_user_id": 8, "conn": _connection("order-new", "app")},
        "sidecar": {"owner_user_id": 7, "conn": _connection("order-new", "sidecar")},
        "owner-app": {"owner_user_id": 7, "conn": _connection("order-new", "app")},
    }
    resolution, error = mcp_proxy.resolve_mcp_token_connection(
        token,
        runtime_scope_resolver=lambda scope, user_id: {
            "status": "resolved",
            "cluster_name": "prod",
            "namespace": "order",
            "pod_name": "order-new",
            "container_name": "app",
        },
        connection_provider=lambda: connections,
    )

    assert error is None
    assert resolution["connection_id"] == "owner-app"
    assert resolution["runtime_target"]["container_name"] == "app"


def test_canonical_mcp_scope_binding_includes_container_but_not_replacement_pod():
    import api.mcp_proxy as mcp_proxy
    from services.agent_harness.contracts import DiagnosisScope

    app_scope = DiagnosisScope.from_dict(_service_scope())
    app_replacement = DiagnosisScope.from_dict({
        **_service_scope(),
        "runtime_target": {"status": "resolved", "pod_name": "order-new"},
    })
    sidecar_scope = DiagnosisScope.from_dict({
        **_service_scope(),
        "container_name": "sidecar",
    })

    app_binding = mcp_proxy.canonical_mcp_scope_binding(app_scope)

    assert app_binding == mcp_proxy.canonical_mcp_scope_binding(app_replacement)
    assert app_binding != mcp_proxy.canonical_mcp_scope_binding(sidecar_scope)
    assert '"container_name":"app"' in app_binding
    assert "order-new" not in app_binding


def test_mcp_scopes_match_supports_non_ascii_cluster_names():
    """真实部署的集群名可以是中文。canonical binding 用 ensure_ascii=False，
    若把含非 ASCII 的 str 直接交给 secrets.compare_digest 会抛 TypeError，
    连带整个能力候选列表崩溃（实测：中文集群名下 list_available 直接 500）。
    匹配必须在 UTF-8 字节上做，且不改变 constant-time 语义。"""
    import api.mcp_proxy as mcp_proxy
    from services.agent_harness.contracts import DiagnosisScope

    left = DiagnosisScope.from_dict({**_service_scope(), "cluster_name": "智慧集群"})
    right = DiagnosisScope.from_dict({**_service_scope(), "cluster_name": "智慧集群"})
    other = DiagnosisScope.from_dict({**_service_scope(), "cluster_name": "内部集群"})

    assert mcp_proxy.mcp_scopes_match(left, right) is True
    assert mcp_proxy.mcp_scopes_match(left, other) is False


def test_connection_id_scope_binding_preserves_container_name(monkeypatch):
    import api.mcp_proxy as mcp_proxy

    monkeypatch.setattr(
        mcp_proxy,
        "_get_connection_entry",
        lambda connection_id: {
            "conn": _connection("order-pod", "sidecar"),
            "cluster": "prod",
            "namespace": "order",
            "pod": "order-pod",
        },
    )

    scope, entry = mcp_proxy._pod_scope_from_connection("conn-sidecar")

    assert entry is not None
    assert scope["container_name"] == "sidecar"


def test_runtime_resolution_cannot_switch_token_to_different_container():
    import api.mcp_proxy as mcp_proxy

    resolution, error = mcp_proxy.resolve_mcp_token_connection(
        _token_entry(7),
        runtime_scope_resolver=lambda scope, user_id: {
            "status": "resolved",
            "cluster_name": "prod",
            "namespace": "order",
            "pod_name": "order-new",
            "container_name": "sidecar",
        },
        connection_provider=lambda: {
            "sidecar": {"owner_user_id": 7, "conn": _connection("order-new", "sidecar")},
        },
    )

    assert resolution is None
    assert "container" in error.lower()


def test_mcp_scope_payload_rejects_conflicting_embedded_scope_type():
    import api.mcp_proxy as mcp_proxy

    scope_type, scope, connection, error = mcp_proxy._scope_from_request({
        "scope_type": "service",
        "scope": {
            "scope_type": "pod",
            "cluster_name": "prod",
            "namespace": "order",
            "pod_name": "order-abc",
        },
    })

    assert scope_type is None
    assert scope is None
    assert connection is None
    assert "scope_type" in error


def test_service_token_creation_returns_dynamic_runtime_scope_hint(fresh_db, monkeypatch):
    import api.mcp_proxy as mcp_proxy
    from services.audit_service import AuditService

    app = Flask(__name__)
    user_id = fresh_db.fetch_one("SELECT id FROM users ORDER BY id LIMIT 1")["id"]
    monkeypatch.setattr(mcp_proxy, "db", fresh_db)
    monkeypatch.setattr(mcp_proxy, "current_user", SimpleNamespace(id=user_id, is_admin=False))
    monkeypatch.setattr(AuditService, "_log_raw", lambda *args, **kwargs: None)

    with app.test_request_context(
        "/api/mcp/tokens",
        method="POST",
        json={
            "name": "service-runtime-token",
            "scope_type": "service",
            "scope": _service_scope(),
            "allowed_tools": ["arthas_get_dashboard"],
            "expires_at": "2030-01-01T00:00:00Z",
        },
    ):
        payload = mcp_proxy.create_mcp_token.__wrapped__().get_json()

    assert "need_action" not in payload
    assert payload["scope_type"] == "service"
    assert "Pod 重启后无需重新配置" in payload["scope_hint"]


@pytest.mark.parametrize(
    ("scope_type", "scope"),
    [
        (
            "service",
            {
                "cluster_name": "prod",
                "namespace": "order",
                "service_name": "order-service",
            },
        ),
        (
            "workload",
            {
                "cluster_name": "prod",
                "namespace": "order",
                "workload_kind": "Deployment",
                "workload_name": "order-api",
            },
        ),
        (
            "pod",
            {
                "cluster_name": "prod",
                "namespace": "order",
                "pod_name": "order-abc",
            },
        ),
    ],
)
def test_pod_backed_token_scope_creation_requires_container_name(scope_type, scope):
    import api.mcp_proxy as mcp_proxy

    resolved_type, resolved_scope, connection, error = mcp_proxy._scope_from_request({
        "scope_type": scope_type,
        "scope": scope,
    })

    assert resolved_type is None
    assert resolved_scope is None
    assert connection is None
    assert "container" in error.lower()


@pytest.mark.parametrize(
    ("scope_type", "scope"),
    [
        ("node", {"cluster_name": "prod", "node_name": "worker-1"}),
        ("cluster", {"cluster_name": "prod"}),
    ],
)
def test_non_pod_backed_token_scopes_do_not_require_container_name(scope_type, scope):
    import api.mcp_proxy as mcp_proxy

    resolved_type, resolved_scope, connection, error = mcp_proxy._scope_from_request({
        "scope_type": scope_type,
        "scope": scope,
    })

    assert error is None
    assert resolved_type == scope_type
    assert resolved_scope == scope
    assert connection is None


def test_legacy_pod_backed_token_without_container_fails_before_connection_selection():
    import api.mcp_proxy as mcp_proxy

    resolver_calls = []
    connection_calls = []
    token = _token_entry(
        7,
        scope_json=json.dumps({
            "scope_type": "service",
            "cluster_name": "prod",
            "namespace": "order",
            "service_name": "order-service",
        }),
    )

    resolution, error = mcp_proxy.resolve_mcp_token_connection(
        token,
        runtime_scope_resolver=lambda scope, user_id: resolver_calls.append((scope, user_id)) or {
            "status": "resolved",
            "cluster_name": "prod",
            "namespace": "order",
            "pod_name": "order-new",
        },
        connection_provider=lambda: connection_calls.append(True) or {
            "app": {"owner_user_id": 7, "conn": _connection("order-new", "app")},
            "sidecar": {"owner_user_id": 7, "conn": _connection("order-new", "sidecar")},
        },
    )

    assert resolution is None
    assert "container" in error.lower()
    assert resolver_calls == []
    assert connection_calls == []


def test_registry_mcp_provider_returns_only_sanitized_owned_registrations(fresh_db, monkeypatch):
    import api.mcp_proxy as mcp_proxy

    user_id = fresh_db.fetch_one("SELECT id FROM users ORDER BY id LIMIT 1")["id"]
    other_user_id = fresh_db.insert(
        "users",
        {
            "username": "task-7-other",
            "password_hash": "hash",
            "role": "user",
            "status": "active",
        },
    )
    fresh_db.insert("mcp_tokens", _token_entry(user_id))
    fresh_db.insert(
        "mcp_tokens",
        _token_entry(
            other_user_id,
            id=72,
            token="foreign-secret",
            name="foreign-token",
        ),
    )
    monkeypatch.setattr(mcp_proxy, "db", fresh_db)

    registrations = mcp_proxy.list_user_mcp_registrations(user_id)

    assert len(registrations) == 1
    assert registrations[0]["user_id"] == user_id
    assert registrations[0]["scope_type"] == "service"
    assert registrations[0]["allowed_tools_json"] == ["jvm_dashboard"]
    assert "token" not in registrations[0]


def test_standard_mcp_list_and_call_use_same_token_scope_allowlist_policy(
    fresh_db,
    monkeypatch,
):
    import api.mcp_proxy as mcp_proxy
    import api.mcp_standard as mcp_standard

    app = Flask(__name__)
    user_id = fresh_db.fetch_one("SELECT id FROM users ORDER BY id LIMIT 1")["id"]
    token_id = fresh_db.insert("mcp_tokens", _token_entry(user_id))
    monkeypatch.setattr(mcp_proxy, "db", fresh_db)
    monkeypatch.setattr(mcp_standard, "current_user", SimpleNamespace(id=user_id, is_admin=False))
    resolutions = []

    def resolve_token(entry):
        connection_id = f"conn-{len(resolutions) + 1}"
        resolutions.append((entry["id"], connection_id))
        return {
            "connection_id": connection_id,
            "connection": object(),
            "runtime_target": {"pod_name": f"order-{len(resolutions)}"},
            "stable_scope_key": "service:prod:order:order-service",
        }, None

    monkeypatch.setattr(mcp_proxy, "resolve_mcp_token_connection", resolve_token)
    executed = []

    async def fake_execute(tool_name, arguments):
        executed.append((tool_name, dict(arguments)))
        return "ok"

    monkeypatch.setattr(mcp_standard, "execute_tool", fake_execute)

    with app.test_request_context(f"/api/mcp/v1/tools?token_id={token_id}", method="GET"):
        response = mcp_standard.list_tools.__wrapped__()
        listed = response.get_json()

    assert response.status_code == 200
    assert [tool["name"] for tool in listed["tools"]] == ["jvm_dashboard"]

    with app.test_request_context(
        "/api/mcp/v1/tools/jvm_dashboard/call",
        method="POST",
        json={"token_id": token_id, "connection_id": "foreign-connection"},
    ):
        response = mcp_standard.call_tool.__wrapped__("jvm_dashboard")
        called = response.get_json()

    assert response.status_code == 200
    assert called["result"] == "ok"
    assert executed == [("jvm_dashboard", {"connection_id": "conn-1"})]
    assert resolutions == [(token_id, "conn-1")]

    with app.test_request_context(
        "/api/mcp/v1/tools/thread_top/call",
        method="POST",
        json={"token_id": token_id},
    ):
        denied = mcp_standard.call_tool.__wrapped__("thread_top")
    denied_response, denied_status = denied
    assert denied_status == 403
    assert "allowlist" in denied_response.get_json()["error"]


def test_standard_mcp_discovery_does_not_require_a_live_pod(fresh_db, monkeypatch):
    import api.mcp_proxy as mcp_proxy
    import api.mcp_standard as mcp_standard

    app = Flask(__name__)
    user_id = fresh_db.fetch_one("SELECT id FROM users ORDER BY id LIMIT 1")["id"]
    token_id = fresh_db.insert("mcp_tokens", _token_entry(user_id))
    monkeypatch.setattr(mcp_proxy, "db", fresh_db)
    monkeypatch.setattr(mcp_standard, "current_user", SimpleNamespace(id=user_id, is_admin=False))
    monkeypatch.setattr(
        mcp_proxy,
        "resolve_mcp_token_connection",
        lambda entry: pytest.fail("tool discovery must not resolve a runtime Pod"),
    )

    with app.test_request_context(f"/api/mcp/v1/tools?token_id={token_id}", method="GET"):
        response = mcp_standard.list_tools.__wrapped__()

    assert response.status_code == 200
    payload = response.get_json()
    assert [tool["name"] for tool in payload["tools"]] == ["jvm_dashboard"]
    assert payload["scope_key"] == mcp_proxy.canonical_mcp_scope_binding(
        mcp_proxy.DiagnosisScope.from_dict(_service_scope())
    )


def test_standard_mcp_hub_call_does_not_require_a_live_pod(fresh_db, monkeypatch):
    import api.mcp_proxy as mcp_proxy
    import api.mcp_standard as mcp_standard

    app = Flask(__name__)
    user_id = fresh_db.fetch_one("SELECT id FROM users ORDER BY id LIMIT 1")["id"]
    token_id = fresh_db.insert(
        "mcp_tokens",
        _token_entry(user_id, allowed_tools_json='["diagnosis_list_sessions"]'),
    )
    monkeypatch.setattr(mcp_proxy, "db", fresh_db)
    monkeypatch.setattr(mcp_standard, "current_user", SimpleNamespace(id=user_id, is_admin=False))
    monkeypatch.setattr(
        mcp_proxy,
        "resolve_mcp_token_connection",
        lambda entry: pytest.fail("evidence hub tools must not resolve a runtime Pod"),
    )
    executed = []

    async def fake_execute(tool_name, arguments):
        from services.mcp_server import get_trusted_mcp_identity

        executed.append((tool_name, dict(arguments), get_trusted_mcp_identity()))
        return "ok"

    monkeypatch.setattr(mcp_standard, "execute_tool", fake_execute)
    with app.test_request_context(
        "/api/mcp/v1/tools/diagnosis_list_sessions/call",
        method="POST",
        json={"token_id": token_id},
    ):
        response = mcp_standard.call_tool.__wrapped__("diagnosis_list_sessions")

    assert response.status_code == 200
    assert response.get_json()["result"] == "ok"
    assert executed == [(
        "diagnosis_list_sessions",
        {},
        {"user_id": user_id, "registration_id": token_id},
    )]


def test_standard_mcp_missing_pod_returns_structured_conflict(fresh_db, monkeypatch):
    import api.mcp_proxy as mcp_proxy
    import api.mcp_standard as mcp_standard

    app = Flask(__name__)
    user_id = fresh_db.fetch_one("SELECT id FROM users ORDER BY id LIMIT 1")["id"]
    token_id = fresh_db.insert("mcp_tokens", _token_entry(user_id))
    monkeypatch.setattr(mcp_proxy, "db", fresh_db)
    monkeypatch.setattr(mcp_standard, "current_user", SimpleNamespace(id=user_id, is_admin=False))
    monkeypatch.setattr(
        mcp_proxy,
        "resolve_mcp_token_connection",
        lambda entry: (None, "need_action: service order-service has no runnable Pod"),
    )

    async def forbidden_execute(tool_name, arguments):
        pytest.fail("runtime tools must not execute without a resolved Pod")

    monkeypatch.setattr(mcp_standard, "execute_tool", forbidden_execute)
    with app.test_request_context(
        "/api/mcp/v1/tools/jvm_dashboard/call",
        method="POST",
        json={"token_id": token_id},
    ):
        response, status = mcp_standard.call_tool.__wrapped__("jvm_dashboard")

    assert status == 409
    assert response.get_json()["error"] == {
        "code": "mcp_scope_target_unavailable",
        "message": "need_action: service order-service has no runnable Pod",
    }


def test_mcp_scope_resolver_exception_returns_need_action():
    import api.mcp_proxy as mcp_proxy

    def broken_resolver(scope, user_id):
        raise RuntimeError("cluster API unavailable")

    resolution, error = mcp_proxy.resolve_mcp_token_connection(
        _token_entry(7),
        runtime_scope_resolver=broken_resolver,
    )

    assert resolution is None
    assert error == "need_action: current scope target resolution failed"


@pytest.mark.parametrize(
    "token_overrides",
    [
        {"is_active": 0},
        {"expires_at": (datetime.now(timezone.utc) - timedelta(minutes=1)).isoformat()},
        {"allowed_tools_json": "[]"},
    ],
)
def test_standard_mcp_rejects_inactive_expired_or_empty_allowlist_tokens(
    fresh_db,
    monkeypatch,
    token_overrides,
):
    import api.mcp_proxy as mcp_proxy
    import api.mcp_standard as mcp_standard

    app = Flask(__name__)
    user_id = fresh_db.fetch_one("SELECT id FROM users ORDER BY id LIMIT 1")["id"]
    token_id = fresh_db.insert("mcp_tokens", _token_entry(user_id, **token_overrides))
    monkeypatch.setattr(mcp_proxy, "db", fresh_db)
    monkeypatch.setattr(mcp_standard, "current_user", SimpleNamespace(id=user_id, is_admin=False))
    monkeypatch.setattr(
        mcp_proxy,
        "resolve_mcp_token_connection",
        lambda entry: pytest.fail("invalid token must not resolve a target"),
    )

    with app.test_request_context(f"/api/mcp/v1/tools?token_id={token_id}", method="GET"):
        result = mcp_standard.list_tools.__wrapped__()

    response, status = result
    assert status in {401, 403}
    assert response.get_json()["error"]


def test_standard_mcp_requires_owned_token_instead_of_free_connection_id(fresh_db, monkeypatch):
    import api.mcp_proxy as mcp_proxy
    import api.mcp_standard as mcp_standard

    app = Flask(__name__)
    user_id = fresh_db.fetch_one("SELECT id FROM users ORDER BY id LIMIT 1")["id"]
    monkeypatch.setattr(mcp_proxy, "db", fresh_db)
    monkeypatch.setattr(mcp_standard, "current_user", SimpleNamespace(id=user_id, is_admin=False))

    with app.test_request_context(
        "/api/mcp/v1/tools/jvm_dashboard/call",
        method="POST",
        json={"connection_id": "forged"},
    ):
        result = mcp_standard.call_tool.__wrapped__("jvm_dashboard")

    response, status = result
    assert status == 400
    assert "token_id" in response.get_json()["error"]


def test_standard_mcp_alternate_batch_api_fails_closed(fresh_db, monkeypatch):
    import api.mcp_proxy as mcp_proxy
    import api.mcp_standard as mcp_standard

    app = Flask(__name__)
    user_id = fresh_db.fetch_one("SELECT id FROM users ORDER BY id LIMIT 1")["id"]
    token_id = fresh_db.insert(
        "mcp_tokens",
        _token_entry(user_id, allowed_tools_json='["unknown_tool"]'),
    )
    monkeypatch.setattr(mcp_proxy, "db", fresh_db)
    monkeypatch.setattr(mcp_standard, "current_user", SimpleNamespace(id=user_id, is_admin=False))
    monkeypatch.setattr(
        mcp_proxy,
        "resolve_mcp_token_connection",
        lambda entry: pytest.fail("alternate batch API must fail before scope resolution"),
    )

    async def forbidden_execute(tool_name, arguments):
        pytest.fail("unknown allowlisted tools must not reach execute_tool")

    monkeypatch.setattr(mcp_standard, "execute_tool", forbidden_execute)
    with app.test_request_context(
        "/api/mcp/v1/execute",
        method="POST",
        json={
            "token_id": token_id,
            "commands": [{"tool": "unknown_tool", "args": {}}],
        },
    ):
        response, status = mcp_standard.execute_batch.__wrapped__()

    payload = response.get_json()
    assert status == 400
    assert "batch" in payload["error"].lower()


@pytest.mark.parametrize(
    "method",
    [
        "tools.call",
        "tools/call/v2",
        "tool.invoke",
        "mcp/tools/execute",
    ],
)
def test_proxy_unknown_tool_call_shaped_methods_fail_closed_without_upstream(
    monkeypatch,
    method,
):
    import api.mcp_proxy as mcp_proxy

    app = Flask(__name__)
    upstream_calls = []
    monkeypatch.setattr(
        mcp_proxy.urllib.request,
        "urlopen",
        lambda *args, **kwargs: upstream_calls.append((args, kwargs)),
    )

    with app.test_request_context(
        "/mcp/service-token",
        method="POST",
        json={
            "jsonrpc": "2.0",
            "method": method,
            "params": {"name": "jvm_dashboard", "arguments": {}},
            "id": "rpc-1",
        },
    ):
        response = mcp_proxy._proxy_post(
            "http://127.0.0.1:8563/mcp",
            request,
            token_entry=_token_entry(7),
        )

    assert response.status_code in {400, 403}
    assert upstream_calls == []


def test_proxy_supported_tool_call_aliases_map_to_one_canonical_method():
    import api.mcp_proxy as mcp_proxy

    assert mcp_proxy._canonical_mcp_method("tools/call") == "tools/call"
    assert mcp_proxy._canonical_mcp_method("tools/call/stream") == "tools/call"
    assert mcp_proxy._canonical_mcp_method("mcp_tools_call") == "tools/call"
    assert mcp_proxy._canonical_mcp_method("tools.call") is None


@pytest.mark.parametrize(
    "method",
    [
        "tools.list",
        "tools/list/v2",
        "mcp_tools_list",
    ],
)
def test_proxy_supported_tool_list_aliases_never_use_native_discovery(monkeypatch, method):
    import api.mcp_proxy as mcp_proxy

    app = Flask(__name__)
    native_calls = []
    monkeypatch.setattr(
        mcp_proxy,
        "_fetch_native_tool_definitions",
        lambda target_url, original_request: native_calls.append((target_url, original_request)) or [
            {"name": "jvm_dashboard"},
            {"name": "thread_top"},
        ],
    )
    monkeypatch.setattr(
        mcp_proxy.urllib.request,
        "urlopen",
        lambda *args, **kwargs: pytest.fail("list aliases must not bypass canonical discovery"),
    )

    with app.test_request_context(
        "/mcp/service-token",
        method="POST",
        json={"jsonrpc": "2.0", "method": method, "params": {}, "id": "rpc-list"},
    ):
        response = mcp_proxy._proxy_post(
            "http://127.0.0.1:8563/mcp",
            request,
            token_entry=_token_entry(7),
        )

    payload = json.loads(response.get_data(as_text=True))
    assert response.status_code == 200
    assert [tool["name"] for tool in payload["result"]["tools"]] == []
    assert native_calls == []


@pytest.mark.parametrize(
    "method",
    [
        "tools/discover",
        "tool.list.experimental",
        "mcp_tool_catalog",
    ],
)
def test_proxy_unknown_tool_discovery_shaped_methods_fail_closed(monkeypatch, method):
    import api.mcp_proxy as mcp_proxy

    app = Flask(__name__)
    upstream_calls = []
    monkeypatch.setattr(
        mcp_proxy.urllib.request,
        "urlopen",
        lambda *args, **kwargs: upstream_calls.append((args, kwargs)),
    )

    with app.test_request_context(
        "/mcp/service-token",
        method="POST",
        json={"jsonrpc": "2.0", "method": method, "params": {}, "id": "rpc-discovery"},
    ):
        response = mcp_proxy._proxy_post(
            "http://127.0.0.1:8563/mcp",
            request,
            token_entry=_token_entry(7),
        )

    assert response.status_code == 400
    assert upstream_calls == []


def test_proxy_get_filters_every_discovery_tools_collection(monkeypatch):
    import api.mcp_proxy as mcp_proxy

    class FakeResponse:
        headers = {"Content-Type": "application/json"}

        def read(self):
            return json.dumps({
                "tools": [
                    {"name": "jvm_dashboard"},
                    {"name": "thread_top"},
                ],
                "result": {
                    "tools": [
                        {"name": "jvm_dashboard"},
                        {"name": "heap_dump"},
                    ]
                },
            }).encode("utf-8")

        def close(self):
            return None

    monkeypatch.setattr(
        mcp_proxy.urllib.request,
        "urlopen",
        lambda *args, **kwargs: FakeResponse(),
    )

    response = mcp_proxy._proxy_get(
        "http://127.0.0.1:8563/mcp",
        token_entry=_token_entry(7),
    )

    payload = json.loads(response.get_data(as_text=True))
    assert [tool["name"] for tool in payload["tools"]] == []
    assert [tool["name"] for tool in payload["result"]["tools"]] == []


class _ChunkedSseResponse:
    headers = {"Content-Type": "text/event-stream; charset=utf-8"}

    def __init__(self, chunks):
        self._chunks = iter(chunks)

    def read(self, size=-1):
        return next(self._chunks, b"")

    def close(self):
        return None


def test_proxy_get_sse_filters_chunked_discovery_and_preserves_non_discovery_events(
    monkeypatch,
):
    import api.mcp_proxy as mcp_proxy

    response = _ChunkedSseResponse([
        b"event: tools\ndata: {\"jsonrpc\":\"2.0\",\"result\":{\"to",
        b"ols\":[\ndata: {\"name\":\"jvm_dashboard\"},\n",
        b"data: {\"name\":\"thread_top\"}]},\"id\":1}\n\n",
        b"event: progress\ndata: not-json\n\n",
        b"data: {\"jsonrpc\":\"2.0\",\"method\":\"tools/discover\",\"id\":2}\n\n",
    ])
    monkeypatch.setattr(mcp_proxy.urllib.request, "urlopen", lambda *args, **kwargs: response)

    body = mcp_proxy._proxy_get(
        "http://127.0.0.1:8563/mcp",
        token_entry=_token_entry(7),
    ).get_data(as_text=True)

    assert '"name": "jvm_dashboard"' not in body
    assert '"name": "thread_top"' not in body
    assert '"tools": []' in body
    assert "event: progress\ndata: not-json\n\n" in body
    assert "tools/discover" not in body


def test_proxy_post_sse_filters_allowlisted_tools_in_one_chunk(monkeypatch):
    import api.mcp_proxy as mcp_proxy

    response = _ChunkedSseResponse([
        b"data: {\"jsonrpc\":\"2.0\",\"result\":{\"tools\":[{\"name\":\"jvm_dashboard\"},{\"name\":\"thread_top\"}]},\"id\":3}\n\n",
    ])
    monkeypatch.setattr(mcp_proxy.urllib.request, "urlopen", lambda *args, **kwargs: response)

    body = b''.join(mcp_proxy._filtered_sse_stream(response, _token_entry(7))).decode('utf-8')

    assert '"name": "jvm_dashboard"' not in body
    assert '"name": "thread_top"' not in body
    assert '"tools": []' in body
