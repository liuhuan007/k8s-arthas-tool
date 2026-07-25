"""Final toolbox authority and legacy-removal contracts."""
from pathlib import Path

from flask import Flask

from api.task_center import task_bp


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
