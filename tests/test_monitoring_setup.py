import json
import os
from pathlib import Path
import subprocess
from threading import Thread
from unittest.mock import Mock

import pytest
from flask import Flask, redirect, session
from flask_login import LoginManager
from werkzeug.serving import make_server

from api.clusters import clusters_bp
from api.monitoring_setup import monitoring_bp
from models.db import db
from models.user import User
from services import incident_review as review

TARGET = dict(cluster="prod", namespace="orders", pod="api-1", uid="uid-a")
API = "/api/monitoring-setup"


@pytest.fixture
def admin_client(conformant_database):
    root = Path(__file__).resolve().parents[1]
    app = Flask(__name__, static_folder=str(root / "static"), static_url_path="")
    app.config.update(TESTING=True, SECRET_KEY="test-only")
    login = LoginManager(app)
    login.user_loader(lambda user_id: User.get_by_id(int(user_id)))
    app.register_blueprint(clusters_bp)
    app.register_blueprint(monitoring_bp)
    uid = db.insert("users", {"username": "setup-admin", "role": "admin", "password_hash": "x"})

    @app.get("/fixture-login")
    def fixture_login():
        session["_user_id"] = str(uid)
        session["_fresh"] = True
        return redirect("/monitoring-setup")

    client = app.test_client()
    client.get("/fixture-login")
    return client, uid


@pytest.fixture
def setup_app(admin_client, monkeypatch):
    client, uid = admin_client
    monkeypatch.setenv("AIOPS_MICROMETER_CLUSTER", "prod")
    monkeypatch.setenv("AIOPS_MICROMETER_SERVICE", "monitor/prom:9090")
    monkeypatch.setenv("AIOPS_PROMETHEUS_URL", "https://private.invalid")
    monkeypatch.setenv("AIOPS_PROMETHEUS_TOKEN", "never-share")
    monkeypatch.setattr("api.clusters._load_clusters", lambda: [
        {"name": "prod", "id": "prod-id", "kubeconfig": "private-path", "context": "private-context"}])
    runner = Mock()
    runner.get_pod_json.return_value = {"metadata": {"name": "api-1", "namespace": "orders", "uid": "uid-a"}}
    runner.get_service_query.return_value = json.dumps({"status": "success", "data": {
        "resultType": "vector", "result": [{"metric": {"__name__": "up"}, "value": [1800, "1"]}]}})
    monkeypatch.setattr("backend.app_context.make_runner", lambda name: (runner, None))
    monkeypatch.setattr("api.monitoring_setup.time", Mock(time=lambda: 1860))

    def cluster_query(self, args, **kwargs):
        if "ns" in args:
            items = [{"metadata": {"name": "orders"}}]
        else:
            items = [{"metadata": {"name": "api-" + n, "uid": "uid-" + suffix},
                      "spec": {"containers": [{"name": "app"}]}, "status": {"phase": "Running"}}
                     for n, suffix in [("1", "a"), ("2", "b")]]
        return 0, json.dumps({"items": items}), ""

    monkeypatch.setattr("backend.core.kubectl.KubectlExecutor._run", cluster_query)
    monkeypatch.setattr(review, "query", lambda labels, end, minutes: {
        "requests_per_minute": {end - i * 60: 400 for i in range(20)}})
    return client.application, client, runner, uid


@pytest.mark.skipif(not os.getenv("MONITORING_PILOT_TARGET"), reason="explicit live target required")
def test_read_only_monitoring_pilot(admin_client, monkeypatch):
    """Run only on a caller-selected, UID-bound Pod with a local kubectl context."""
    target = json.loads(os.environ["MONITORING_PILOT_TARGET"])
    client, _ = admin_client
    cluster = target["cluster"]
    monkeypatch.setattr("api.clusters._load_clusters", lambda: [
        {"id": "pilot", "name": cluster, "context": target["context"]}])
    monkeypatch.setenv("AIOPS_MICROMETER_CLUSTER", cluster)
    monkeypatch.setenv("AIOPS_MICROMETER_SERVICE", target["service"])
    monkeypatch.delenv("AIOPS_PROMETHEUS_URL", raising=False)
    response = client.post(API, json={key: target[key] for key in TARGET})
    assert response.status_code == 200, response.json
    assert response.json["uid"] == target["uid"]
    assert response.json["history_error"] == "metrics_not_configured"
    families = response.json["sources"]["families"]
    assert any(f["counts"] for f in families.values())
    print({key: {"raw": info["raw_identity"], "status": info["http_status"],
                 "rules": info["matching_rules"]} for key, info in families.items()})


def test_admin_only_and_no_endpoint_override(setup_app):
    app, client, runner, uid = setup_app
    assert app.test_client().get(API).status_code == 401
    config = client.get(API)
    assert config.json == {"clusters": [{"id": "prod-id", "name": "prod", "proxy": True}], "history": True}
    assert "no-store" in config.headers["Cache-Control"]
    for key in ("url", "service", "query", "time"):
        assert client.post(API, json={**TARGET, key: "override"}).status_code == 400
    assert client.post(API, json=dict(TARGET, pod="--help")).status_code == 400
    assert client.post(API, json=dict(TARGET, cluster="other")).status_code == 409
    assert not runner.get_pod_json.called
    db.execute("UPDATE users SET role='user' WHERE id=?", (uid,))
    assert client.get("/monitoring-setup").status_code == client.get(API).status_code == 403
    assert client.post(API, json=TARGET).status_code == 403


def test_separate_results_recheck_uid_and_access(setup_app, monkeypatch):
    _, client, runner, uid = setup_app
    result = client.post(API, json=TARGET).json
    assert result["history"]["complete"]["requests_per_minute"] == 4
    assert result["sources"]["families"]["namespace"]["raw_identity"] == ["cluster_missing", "uid_missing"]
    assert "never-share" not in str(result) and "private" not in str(result)
    runner.get_service_query.side_effect = OSError()
    partial = client.post(API, json=TARGET).json
    assert partial["source_error"] == "service_proxy_unavailable" and "history" in partial
    runner.get_service_query.side_effect = None
    monkeypatch.setattr(review, "query", Mock(side_effect=review.MetricsUnavailable("metrics_unavailable")))
    partial = client.post(API, json=TARGET).json
    assert partial["history_error"] == "metrics_unavailable" and "sources" in partial
    runner.get_pod_json.side_effect = [runner.get_pod_json.return_value, None]
    response = client.post(API, json=TARGET)
    assert response.status_code == 409 and "sources" not in response.json
    runner.get_pod_json.side_effect = None

    def revoke(*args):
        db.execute("UPDATE users SET role='user' WHERE id=?", (uid,))
        return {}

    monkeypatch.setattr(review, "query", revoke)
    assert client.post(API, json=TARGET).status_code == 403


@pytest.mark.skipif(os.getenv("RUN_INCIDENT_BROWSER") != "1", reason="requires Playwright")
def test_setup_browser(setup_app):
    app, _, _, _ = setup_app
    with make_server("127.0.0.1", 0, app) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            subprocess.run(["node", "e2e-test/monitoring-setup.js", f"http://127.0.0.1:{server.server_port}"],
                           timeout=60, check=True)
        finally:
            server.shutdown()
            thread.join()
