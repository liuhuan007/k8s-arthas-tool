"""GET /api/mcp/tokens 的真实 HTTP 契约。

旧版浏览器 E2E 在 2026-07 记录到该接口返回 500。这里用真实 app、真实
登录端点和符合契约的临时库走完整路径，锁定它必须是 200 且 ``tokens`` 为列表，
未登录必须是 401 而非 5xx。
"""
import pytest

from server import app


@pytest.fixture
def client(conformant_database):
    app.config["TESTING"] = True
    with app.test_client() as test_client:
        yield test_client


def _login(client):
    return client.post(
        "/api/auth/login",
        json={"username": "admin", "password": "phase65-test-admin-password"},
    )


def test_list_tokens_requires_login_and_never_leaks_5xx(client):
    response = client.get("/api/mcp/tokens")

    assert response.status_code == 401


def test_list_tokens_returns_200_and_list_after_real_login(client):
    assert _login(client).status_code == 200

    response = client.get("/api/mcp/tokens")

    assert response.status_code == 200, response.get_data(as_text=True)
    payload = response.get_json()
    assert isinstance(payload, dict)
    assert isinstance(payload.get("tokens"), list)


def _seed_other_users_token(db_path):
    import sqlite3
    from contextlib import closing

    with closing(sqlite3.connect(db_path)) as conn, conn:
        other_id = conn.execute(
            "INSERT INTO users (username, password_hash) VALUES (?, ?)",
            ("someone-else", "not-a-real-hash"),
        ).lastrowid
        conn.execute(
            """INSERT INTO mcp_tokens
               (token, name, user_id, scope_type, scope_json, allowed_tools_json)
               VALUES (?, ?, ?, 'cluster', ?, '[]')""",
            ("other-user-secret-token", "other-user-token", other_id, "{}"),
        )


def test_list_tokens_returns_only_own_tokens_and_never_the_secret(client, conformant_database):
    _seed_other_users_token(conformant_database)
    assert _login(client).status_code == 200
    created = client.post(
        "/api/mcp/tokens",
        json={
            "name": "route-contract-token",
            "scope_type": "cluster",
            "scope": {"cluster_name": "prod"},
            "allowed_tools": ["arthas_get_dashboard"],
            "expires_at": "2030-01-01T00:00:00Z",
        },
    )
    assert created.status_code in (200, 201), created.get_data(as_text=True)

    response = client.get("/api/mcp/tokens")

    assert response.status_code == 200
    tokens = response.get_json()["tokens"]
    assert [t["name"] for t in tokens] == ["route-contract-token"]
    assert "other-user-secret-token" not in response.get_data(as_text=True)
    for token in tokens:
        assert "token" not in token
