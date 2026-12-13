"""Final toolbox authority and legacy-removal contracts."""
from pathlib import Path

from flask import Flask

from api import toolbox as toolbox_api
from api.task_center import task_bp
from services import tool_distribution_gateway as gateway_module


ROOT = Path(__file__).resolve().parents[1]
TASK_CENTER = (ROOT / "api" / "task_center.py").read_text(encoding="utf-8")
SCHEMA = (ROOT / "models" / "schema.py").read_text(encoding="utf-8")


def _task_routes():
    app = Flask(__name__)
    app.register_blueprint(task_bp)
    routes = {}
    for rule in app.url_map.iter_rules():
        methods = set(rule.methods) - {"HEAD", "OPTIONS"}
        routes.setdefault(rule.rule, set()).update(methods)
    return routes


def test_legacy_toolbox_routes_are_not_registered():
    routes = _task_routes()

    for legacy_prefix in (
        "/api/tasks/script-tools",
        "/api/tasks/quick-actions",
        "/api/tasks/distributions",
    ):
        assert not any(route.startswith(legacy_prefix) for route in routes)


def test_authoritative_toolbox_replacement_routes_are_registered():
    routes = _task_routes()

    assert {"GET", "POST"} <= routes["/api/tasks/script-templates"]
    assert {"GET", "PUT", "DELETE"} <= routes[
        "/api/tasks/script-templates/<int:template_id>"
    ]
    assert {"GET", "POST"} <= routes["/api/tasks/capabilities"]
    assert {"GET", "PUT", "DELETE"} <= routes[
        "/api/tasks/capabilities/<int:cap_id>"
    ]
    assert routes["/api/tasks/tool-packages/distributions"] == {"GET"}


def test_task_center_contains_no_legacy_toolbox_sql():
    for legacy_table in ("script_tools", "quick_actions", "tool_distributions"):
        assert legacy_table not in TASK_CENTER

    assert "script_templates" in TASK_CENTER
    assert "diagnosis_capabilities" in TASK_CENTER
    assert "tool_package_distributions" in TASK_CENTER


def test_authoritative_schema_excludes_legacy_toolbox_tables():
    for legacy_table in ("script_tools", "quick_actions", "tool_distributions"):
        assert legacy_table not in SCHEMA

    for authoritative_table in (
        "script_templates",
        "diagnosis_capabilities",
        "tool_package_distributions",
    ):
        assert f"CREATE TABLE IF NOT EXISTS {authoritative_table}" in SCHEMA


def _probe_client(monkeypatch, probe_output, probe_rc=0):
    app = Flask(__name__)
    app.config.update(TESTING=True, LOGIN_DISABLED=True)
    app.register_blueprint(toolbox_api.toolbox_bp)

    class _Runner:
        def exec_pod(self, namespace, pod, container, command, timeout=15):
            return probe_rc, probe_output, ''

    monkeypatch.setattr(
        gateway_module.tool_distribution_gateway, '_runner', lambda cluster: _Runner(),
    )
    monkeypatch.setattr(
        toolbox_api.AuthorizationService, 'require_namespace_access',
        staticmethod(lambda user, cluster, namespace: (None, 0)),
    )
    return app.test_client()


def test_probe_api_exposes_unknown_libc_reason_instead_of_glibc(monkeypatch):
    client = _probe_client(
        monkeypatch,
        'x86_64\n---\nldd: not found\n---\n/dev/sda1 100 1 99 1% /tmp\n',
    )

    response = client.post('/api/toolbox/probe-pod', json={
        'cluster_name': 'cluster-a', 'namespace': 'ns-a', 'pod_name': 'pod-a',
    })

    assert response.status_code == 200
    body = response.get_json()
    assert body['ok'] is True
    assert body['env']['arch'] == 'x86_64'
    assert body['env']['libc'] == 'unknown'
    assert body['env']['detected_system'] == ''
    assert body['env']['status'] == 'unknown'
    assert body['env']['reason'] == 'libc_unrecognized'


def test_probe_api_exposes_failed_status_for_exec_failure(monkeypatch):
    client = _probe_client(monkeypatch, '', probe_rc=1)

    response = client.post('/api/toolbox/probe-pod', json={
        'cluster_name': 'cluster-a', 'pod_name': 'pod-a',
    })

    assert response.status_code == 200
    body = response.get_json()
    assert body['env']['libc'] == 'unknown'
    assert body['env']['detected_system'] == ''
    assert body['env']['status'] == 'failed'
    assert body['env']['reason'] == 'probe_exec_failed'
