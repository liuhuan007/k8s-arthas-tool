from types import SimpleNamespace

from flask import Flask

from api import agent as agent_module


def test_send_message_stream_falls_back_without_ai_config(monkeypatch):
    app = Flask(__name__)
    monkeypatch.setattr(agent_module, "current_user", SimpleNamespace(id=7001))
    monkeypatch.setattr(agent_module.db, "fetch_one", lambda *args, **kwargs: None)
    monkeypatch.setattr(agent_module, "_fetch_anomaly_context", lambda connection_id: "")
    monkeypatch.setattr(agent_module, "_fetch_anomaly_events_list", lambda connection_id: [])

    with app.test_request_context(
        "/api/agent/send_message",
        method="POST",
        json={
            "message": "order-service CPU 又高了",
            "session_id": "fallback-stream-test",
            "service_name": "order-service",
            "cluster_name": "prod",
            "namespace": "order",
            "stream": True,
        },
    ):
        response = agent_module.send_message.__wrapped__()
        body = "".join(
            chunk.decode("utf-8") if isinstance(chunk, bytes) else chunk
            for chunk in response.response
        )

    assert response.status_code == 200
    assert response.content_type.startswith("text/event-stream")
    assert '"type": "analysis"' in body
    assert '"type": "content"' in body
    assert '"type": "done"' in body
    assert "智能诊断结果" in body
    assert "thread -n 5" in body


def test_send_message_non_stream_returns_fallback_json_without_ai_config(monkeypatch):
    app = Flask(__name__)
    monkeypatch.setattr(agent_module, "current_user", SimpleNamespace(id=7002))
    monkeypatch.setattr(agent_module.db, "fetch_one", lambda *args, **kwargs: None)
    monkeypatch.setattr(agent_module, "_fetch_anomaly_context", lambda connection_id: "")

    with app.test_request_context(
        "/api/agent/send_message",
        method="POST",
        json={
            "message": "接口响应慢，帮我看看",
            "session_id": "fallback-json-test",
            "service_name": "payment-service",
            "cluster_name": "prod",
            "namespace": "pay",
            "stream": False,
        },
    ):
        response = agent_module.send_message.__wrapped__()
        data = response.get_json()

    assert response.status_code == 200
    assert data["success"] is True
    assert data["mode"] == "deterministic_fallback"
    assert data["analysis"]["symptom"]["type"] == "slow_request"
    assert "智能诊断结果" in data["message"]["content"]
