from pathlib import Path

from flask import Flask

from api import register_blueprints


REPO_ROOT = Path(__file__).resolve().parents[1]


def test_legacy_scheduler_implementation_is_deleted():
    assert not (REPO_ROOT / 'api' / 'scheduler_routes.py').exists()
    assert not (REPO_ROOT / 'backend' / 'scheduler').exists()


def test_scheduler_blueprint_and_compat_routes_are_not_registered():
    app = Flask(__name__)

    register_blueprints(app)

    assert 'scheduler' not in app.blueprints
    assert not any(rule.rule.startswith('/api/scheduler') for rule in app.url_map.iter_rules())
