"""Recipient isolation contracts for proactive WebSocket delivery."""

import importlib
import json
import threading

from backend import websocket_server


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
    from flask import Flask

    with Flask(__name__).test_request_context("/ws"):
        assert websocket_server.authenticated_user_id() is None


def test_websocket_registry_is_usable_without_runtime_initialization(monkeypatch):
    importlib.reload(websocket_server)
    first = FakeWebSocket()
    monkeypatch.setattr(websocket_server, "_ws_clients", {101: [first]})

    websocket_server.broadcast_to_users({"type": "private"}, [101])

    assert first.messages == [{"type": "private"}]
