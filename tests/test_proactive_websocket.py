"""Authentication, Origin and recipient contracts for WebSocket delivery."""

import importlib
import json
import socket
import threading

import flask_sock
import pytest
from flask import Flask, session

from backend import websocket_server


WS_UPGRADE_HEADERS = {
    "Connection": "Upgrade",
    "Upgrade": "websocket",
    "Sec-WebSocket-Version": "13",
    "Sec-WebSocket-Key": "dGhlIHNhbXBsZSBub25jZQ==",
}


class FakeWebSocket:
    def __init__(self):
        self.messages = []

    def send(self, message):
        self.messages.append(json.loads(message))


def _install_clients(monkeypatch):
    first = FakeWebSocket()
    second = FakeWebSocket()
    third = FakeWebSocket()
    monkeypatch.setattr(
        websocket_server,
        "_ws_clients",
        {101: [first], 202: [second], 303: [third]},
    )
    monkeypatch.setattr(websocket_server, "_ws_lock", threading.Lock())
    return first, second, third


def test_broadcast_to_users_sends_only_to_selected_users_once(monkeypatch):
    first, second, third = _install_clients(monkeypatch)
    message = {"type": "agent_session_update", "session_id": "private-session"}

    websocket_server.broadcast_to_users(message, [101, 303, 101])

    assert first.messages == [message]
    assert third.messages == [message]
    assert second.messages == []


def test_broadcast_to_users_with_no_recipients_sends_nothing(monkeypatch):
    first, second, third = _install_clients(monkeypatch)

    websocket_server.broadcast_to_users({"type": "private"}, [])

    assert first.messages == []
    assert second.messages == []
    assert third.messages == []


def test_authenticated_websocket_user_uses_flask_login_session_key():
    from flask import Flask

    app = Flask(__name__)
    app.secret_key = "test-only"
    with app.test_request_context("/ws"):
        from flask import session

        session["_user_id"] = "101"
        session["user_id"] = "999"
        assert websocket_server.authenticated_user_id() == 101


def test_unauthenticated_websocket_user_is_rejected():
    with Flask(__name__).test_request_context("/ws"):
        assert websocket_server.authenticated_user_id() is None


def _preprocess_websocket_handshake(user_id=None, origin="http://localhost"):
    import server as server_module

    headers = dict(WS_UPGRADE_HEADERS)
    if origin is not None:
        headers["Origin"] = origin
    with server_module.app.test_request_context("/ws", headers=headers):
        if user_id is not None:
            session["_user_id"] = str(user_id)
        response = server_module.app.preprocess_request()
        return server_module.app.make_response(response) if response is not None else None


def test_websocket_handshake_rejects_missing_flask_session():
    response = _preprocess_websocket_handshake()

    assert response is not None
    assert response.status_code == 401
    assert response.get_json()["error"] == "authentication_required"


def test_websocket_handshake_rejects_unapproved_origin_with_valid_session():
    response = _preprocess_websocket_handshake(101, "https://attacker.example")

    assert response is not None
    assert response.status_code == 403
    assert response.get_json()["error"] == "websocket_origin_forbidden"


@pytest.mark.parametrize("origin", ["null", "http://localhost:bad", "https://attacker.example/path"])
def test_websocket_handshake_rejects_malformed_origin_with_valid_session(origin):
    response = _preprocess_websocket_handshake(101, origin)

    assert response is not None
    assert response.status_code == 403
    assert response.get_json()["error"] == "websocket_origin_forbidden"


def test_invalid_origin_config_does_not_allow_malformed_origin(monkeypatch):
    import server as server_module

    monkeypatch.setattr(server_module, "_CORS_ORIGINS", ["not-an-origin"])
    response = _preprocess_websocket_handshake(101, "null")

    assert response is not None
    assert response.status_code == 403
    assert response.get_json()["error"] == "websocket_origin_forbidden"


def test_websocket_handshake_accepts_session_and_same_origin():
    assert _preprocess_websocket_handshake(101, "http://localhost") is None


def test_websocket_handshake_accepts_configured_cors_origin():
    assert _preprocess_websocket_handshake(101, "http://127.0.0.1:5005") is None


def test_websocket_handshake_accepts_non_browser_client_without_origin():
    assert _preprocess_websocket_handshake(101, None) is None


class ScriptedWebSocket(FakeWebSocket):
    def __init__(self, incoming):
        super().__init__()
        self.incoming = iter(incoming)
        self.closed = False

    def receive(self, timeout=None):
        return next(self.incoming, None)

    def close(self):
        self.closed = True


def _run_websocket_handler(monkeypatch, user_id, first_message):
    app = Flask(__name__)
    app.secret_key = "test-only"
    websocket_server.init_websocket(app)
    ws = ScriptedWebSocket([json.dumps(first_message), None])

    # flask-sock 0.7 constructs `Server(environ, **opts)`; 1.0 calls the
    # static `Server.accept(environ, **opts)`. Support both so the test does
    # not depend on which release the environment resolved.
    def _fake_server(environ, **options):
        return ws

    _fake_server.accept = _fake_server
    monkeypatch.setattr(flask_sock, "Server", _fake_server)
    monkeypatch.setattr(websocket_server, "_ws_clients", {})
    monkeypatch.setattr(websocket_server, "_ws_lock", threading.Lock())

    with app.test_request_context("/ws"):
        if user_id is not None:
            session["_user_id"] = str(user_id)
        app.view_functions["ws_handler"]()

    assert ws.closed is True
    return ws


def test_tokenless_auth_frame_uses_flask_session(monkeypatch):
    ws = _run_websocket_handler(monkeypatch, 101, {"type": "auth"})

    assert ws.messages == [{
        "type": "system_notification",
        "message": "WebSocket 连接成功",
        "level": "success",
    }]


def test_auth_frame_cannot_override_flask_session_identity(monkeypatch):
    ws = _run_websocket_handler(
        monkeypatch,
        101,
        {"type": "auth", "token": "untrusted", "user_id": 202},
    )

    assert ws.messages[0]["type"] == "system_notification"


def test_auth_frame_without_flask_session_is_rejected(monkeypatch):
    ws = _run_websocket_handler(monkeypatch, None, {"type": "auth", "token": "untrusted"})

    assert ws.messages == [{"type": "error", "message": "未认证"}]


def test_http_only_session_cookie_completes_loopback_websocket_handshake(monkeypatch):
    import server as server_module
    from werkzeug.serving import make_server

    monkeypatch.setattr(websocket_server, "_ws_clients", {})
    monkeypatch.setattr(websocket_server, "_ws_lock", threading.Lock())
    httpd = make_server("127.0.0.1", 0, server_module.app, threaded=True)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    origin = f"http://127.0.0.1:{httpd.server_port}"
    try:
        with server_module.app.test_client() as flask_client:
            with flask_client.session_transaction() as flask_session:
                flask_session["_user_id"] = "101"
            session_cookie = flask_client.get_cookie("session")
        assert session_cookie is not None

        request = (
            "GET /ws HTTP/1.1\r\n"
            f"Host: 127.0.0.1:{httpd.server_port}\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            "Sec-WebSocket-Version: 13\r\n"
            "Sec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==\r\n"
            f"Origin: {origin}\r\n"
            f"Cookie: session={session_cookie.value}\r\n"
            "\r\n"
        )
        with socket.create_connection(("127.0.0.1", httpd.server_port), timeout=2) as sock:
            sock.sendall(request.encode("ascii"))
            response = b""
            while b"\r\n\r\n" not in response:
                chunk = sock.recv(4096)
                if not chunk:
                    break
                response += chunk

        assert response.startswith(b"HTTP/1.1 101 "), response.split(b"\r\n", 1)[0]
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=2)


def test_websocket_registry_is_usable_without_runtime_initialization(monkeypatch):
    importlib.reload(websocket_server)
    first = FakeWebSocket()
    monkeypatch.setattr(websocket_server, "_ws_clients", {101: [first]})

    websocket_server.broadcast_to_users({"type": "private"}, [101])

    assert first.messages == [{"type": "private"}]


def test_broadcast_cleanup_race_keeps_second_tab(monkeypatch):
    first, second, _ = _install_clients(monkeypatch)
    websocket_server._ws_clients[101].append(second)

    def disconnect_during_send(_):
        websocket_server._unregister(101, first)
        raise websocket_server.ConnectionClosed(1005)

    first.send = disconnect_during_send
    websocket_server.broadcast_to_user(101, {"type": "update"})
    websocket_server._unregister(101, first)
    assert second.messages == [{"type": "update"}]
    assert websocket_server._ws_clients[101] == [second]
    websocket_server._unregister(101, second)
    assert 101 not in websocket_server._ws_clients
