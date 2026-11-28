from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
import re
import shutil
import subprocess
from pathlib import Path

import pytest
from flask import Flask
from flask_login import LoginManager

from api.auth import auth_bp
from models.user import User


ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def auth_app(monkeypatch):
    from services import auth_service

    user = User(7, "login-test", "unused", "admin", "active")
    monkeypatch.setattr(User, "get_by_username", lambda username: user if username == user.username else None)
    monkeypatch.setattr(User, "get_by_id", lambda user_id: user if str(user_id) == str(user.id) else None)
    monkeypatch.setattr(auth_service, "verify_password", lambda password, hashed: password == "test-password")
    monkeypatch.setattr(auth_service.AuditService, "log_login_success", lambda *args: None)
    monkeypatch.setattr(auth_service.AuditService, "log_login_failed", lambda *args: None)
    monkeypatch.setattr(auth_service.AuthService, "logout", lambda *args: None)

    app = Flask(__name__)
    app.config.update(
        TESTING=True,
        SECRET_KEY="login-test-secret",
        REMEMBER_COOKIE_HTTPONLY=True,
        REMEMBER_COOKIE_SAMESITE="Lax",
        REMEMBER_COOKIE_DURATION=30 * 24 * 60 * 60,
    )
    manager = LoginManager(app)
    manager.user_loader(User.get_by_id)
    manager.unauthorized_handler(lambda: ({"error": "unauthorized"}, 401))
    app.register_blueprint(auth_bp)
    return app


def test_login_rejects_malformed_field_types_without_touching_auth(auth_app, monkeypatch):
    from services import auth_service

    monkeypatch.setattr(auth_service.AuthService, "login", lambda *args, **kwargs: pytest.fail("invalid input reached auth"))
    client = auth_app.test_client()

    for payload in (
        {"username": [], "password": "test-password"},
        {"username": "login-test", "password": {"value": "test-password"}},
        {"username": "x" * 129, "password": "test-password"},
        {"username": "login-test", "password": "x" * 1025},
    ):
        response = client.post("/api/auth/login", json=payload)
        assert response.status_code == 400
        assert response.get_json()["error"] == "用户名或密码格式不正确"


@pytest.mark.filterwarnings("ignore:datetime.datetime.utcnow\\(\\) is deprecated:DeprecationWarning")
@pytest.mark.parametrize("password", ["x" * 73, "密" * 25])
def test_login_rejects_password_beyond_bcrypt_limit(auth_app, monkeypatch, password):
    from services import auth_service

    monkeypatch.setattr(auth_service.AuthService, "login", lambda *args, **kwargs: pytest.fail("oversized password reached bcrypt"))
    response = auth_app.test_client().post(
        "/api/auth/login",
        json={"username": "login-test", "password": password},
    )

    assert response.status_code == 400
    assert response.get_json()["error"] == "用户名或密码格式不正确"


@pytest.mark.parametrize("source,status,audit_reason", [
    ("local", "disabled", "账户已停用"),
    ("ldap", "active", "LDAP 账号尝试本地登录"),
])
def test_local_login_does_not_disclose_account_state(monkeypatch, source, status, audit_reason):
    from services import auth_service

    user = User(7, "login-test", "unused", "user", status, auth_source=source)
    failures = []
    monkeypatch.setattr(User, "get_by_username", lambda username: user)
    monkeypatch.setattr(auth_service.AuditService, "log_login_failed", lambda *args: failures.append(args))

    returned_user, error = auth_service.AuthService.login("login-test", "wrong-password", auth_type="local")

    assert returned_user is None
    assert error == "用户名或密码错误"
    assert failures == [(7, "login-test", audit_reason)]


def _stub_ldap_bind(monkeypatch):
    from services import ldap_service
    from services.audit_service import AuditService

    monkeypatch.setattr(AuditService, "log_login_failed", lambda *args: None)
    monkeypatch.setattr(AuditService, "log_login_success", lambda *args: None)
    monkeypatch.setattr(ldap_service, "_get_ldap3", lambda: object())
    monkeypatch.setattr(ldap_service.LdapService, "is_enabled", lambda: True)
    monkeypatch.setattr(ldap_service.LdapService, "_search_user_dn", lambda username: f"uid={username},ou=users,dc=test")
    monkeypatch.setattr(ldap_service.LdapService, "_try_bind", lambda dn, password: True)


def test_ldap_login_rejects_disabled_local_account(monkeypatch):
    from services import ldap_service

    _stub_ldap_bind(monkeypatch)
    user = User(7, "ldap-test", "unused", "user", "disabled", auth_source="ldap")
    monkeypatch.setattr(User, "get_by_username", lambda username: user)

    returned_user, error = ldap_service.LdapService.authenticate("ldap-test", "valid-password")

    assert returned_user is None
    assert error == "账户已被停用"


def test_ldap_first_login_uses_bcrypt_safe_placeholder(monkeypatch):
    from services import ldap_service

    _stub_ldap_bind(monkeypatch)
    monkeypatch.setattr(User, "get_by_username", lambda username: None)
    created = {}

    def create_user(**kwargs):
        created.update(kwargs)
        return 9

    username = "ldap-" + "u" * 80
    user = User(9, username, created.get("password_hash", ""), "user", "active", auth_source="ldap")
    monkeypatch.setattr(User, "create", staticmethod(create_user))
    monkeypatch.setattr(User, "get_by_id", lambda user_id: user)

    returned_user, error = ldap_service.LdapService.authenticate(username, "valid-password")

    assert error is None
    assert returned_user.id == 9
    assert len(created["password_hash"].encode("utf-8")) == 60
    assert created["password_hash"].startswith("$2")


def test_ldap_first_login_respects_disabled_default_status(monkeypatch):
    from services import ldap_service
    from backend.config import Config

    _stub_ldap_bind(monkeypatch)
    monkeypatch.setattr(Config, "LDAP_DEFAULT_STATUS", "disabled")
    monkeypatch.setattr(User, "get_by_username", lambda username: None)
    monkeypatch.setattr(User, "create", staticmethod(lambda **kwargs: 9))
    user = User(9, "ldap-test", "unused", "user", "disabled", auth_source="ldap")
    monkeypatch.setattr(User, "get_by_id", lambda user_id: user)

    returned_user, error = ldap_service.LdapService.authenticate("ldap-test", "valid-password")

    assert returned_user is None
    assert error == "账户已被停用"


def test_auth_config_exposes_only_ldap_availability(auth_app, monkeypatch):
    from services import ldap_service

    monkeypatch.setattr(ldap_service.LdapService, "is_enabled", lambda: True)
    monkeypatch.setattr(ldap_service.LdapService, "get_settings", lambda: pytest.fail("LDAP internals were exposed"))

    response = auth_app.test_client().get("/api/auth/config")

    assert response.status_code == 200
    assert response.get_json() == {"ldap_enabled": True}


def test_change_password_rejects_malformed_json_without_touching_auth(auth_app, monkeypatch):
    from services import auth_service

    monkeypatch.setattr(auth_service.AuthService, "change_password", lambda *args: pytest.fail("invalid input reached password change"))

    with auth_app.test_client() as client:
        with client.session_transaction() as session:
            session["_user_id"] = "7"
        response = client.post("/api/auth/change-password", json=[])

    assert response.status_code == 400
    assert response.get_json()["error"] == "请求格式不正确"


def test_login_does_not_report_success_for_inactive_user(auth_app, monkeypatch):
    from services import auth_service

    user = User(7, "login-test", "unused", "user", "disabled")
    monkeypatch.setattr(auth_service.AuthService, "login", lambda *args, **kwargs: (user, None))

    with auth_app.test_client() as client:
        response = client.post(
            "/api/auth/login",
            json={"username": "login-test", "password": "test-password"},
        )
        current = client.get("/api/auth/current").get_json()

    assert response.status_code == 401
    assert response.get_json()["error"] == "用户名或密码错误"
    assert current["authenticated"] is False


@pytest.mark.filterwarnings("ignore:datetime.datetime.utcnow\\(\\) is deprecated:DeprecationWarning")
def test_remember_login_sets_a_bounded_persistent_session(auth_app):
    client = auth_app.test_client()
    response = client.post(
        "/api/auth/login",
        json={"username": "login-test", "password": "test-password", "remember": True},
    )

    assert response.status_code == 200
    cookies = response.headers.getlist("Set-Cookie")
    remember_cookie = next(cookie for cookie in cookies if cookie.startswith("remember_token="))
    assert "HttpOnly" in remember_cookie
    assert "SameSite=Lax" in remember_cookie
    expires = re.search(r"Expires=([^;]+)", remember_cookie).group(1)
    lifetime = (parsedate_to_datetime(expires) - datetime.now(timezone.utc)).total_seconds()
    assert 2591990 <= lifetime <= 2592000
    assert client.get("/api/auth/current").get_json()["authenticated"] is True

    client.delete_cookie("session")
    restored = client.get("/api/auth/current")
    assert restored.status_code == 200
    assert restored.get_json()["authenticated"] is True
    assert restored.get_json()["user"]["id"] == 7


def _run_node(script):
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node.js is required for frontend behavior checks")
    result = subprocess.run([node, "-e", script], capture_output=True, timeout=15)
    output = (result.stdout + result.stderr).decode("utf-8", errors="replace")
    assert result.returncode == 0, output


def test_login_failure_does_not_redirect_or_replace_authentication_error():
    source = (ROOT / "static/js/core/api.js").read_text(encoding="utf-8")
    start = source.index("async function safePost")
    end = source.index("async function safeGet")
    function = source[start:end]

    _run_node(f"""
const errors = [];
const API = '/api';
const window = {{ location: {{ replace: url => errors.push(url) }} }};
{function}
(async () => {{
  global.fetch = async () => ({{
    status: 401,
    headers: {{ get: () => 'application/json' }},
    json: async () => ({{ error: '用户名或密码错误' }}),
  }});
  try {{ await safePost('/auth/login', {{}}); }} catch (error) {{
    if (error.message !== '用户名或密码错误') throw new Error('wrong error: ' + error.message);
  }}
  if (errors.length) throw new Error('login failure redirected');
  global.fetch = async () => ({{
    status: 401,
    headers: {{ get: () => 'application/json' }},
    json: async () => ({{ error: 'expired' }}),
  }});
  try {{ await safePost('/tasks/start', {{}}); }} catch {{}}
  if (errors[0] !== '/login.html') throw new Error('protected request did not redirect');
}})();
""")


def test_remember_me_never_persists_password_and_migrates_legacy_value():
    source = (ROOT / "static/login.html").read_text(encoding="utf-8")

    assert "JSON.stringify({ u, p })" not in source
    assert "d.p || ''" not in source
    assert "localStorage.setItem(REMEMBER_KEY, JSON.stringify({ u }))" in source
    assert "remember: rm" in source
    assert "console.log('Login response:'" not in source
    assert "console.log('Logging in...'" not in source


def test_login_form_exposes_labels_live_errors_and_loading_state():
    source = (ROOT / "static/login.html").read_text(encoding="utf-8")

    assert 'id="username" name="username"' in source
    assert 'id="password" name="password"' in source
    assert 'id="rememberMe" name="remember"' in source
    assert '@media (pointer:coarse){.btn-login,.password-toggle{min-height:44px}' in source
    assert '.form-input{font-size:16px}' in source
    assert re.search(r'<label[^>]+for="username"', source)
    assert re.search(r'<label[^>]+for="password"', source)
    assert 'id="errMsg" role="alert" aria-live="assertive"' in source
    assert 'aria-describedby="errMsg"' in source
    assert 'aria-busy="false"' in source
    assert "setLoginBusy(true)" in source
    assert "setLoginBusy(false)" in source
    assert "if (btn.disabled) return" in source
