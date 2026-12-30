"""Browser gates must boot the actual server without production credentials."""
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize(
    ("workflow", "job_name"),
    [("ci.yml", "browser-e2e"), ("release-gate.yml", "local-gates")],
)
def test_browser_gate_has_valid_isolated_startup_credentials(workflow, job_name):
    path = ROOT / ".github" / "workflows" / workflow
    job = yaml.safe_load(path.read_text(encoding="utf-8"))["jobs"][job_name]
    env = job["env"]
    # The real startup preflight rejects short keys even when FLASK_ENV=testing.
    assert env["FLASK_ENV"] == "testing"
    assert len(env["SECRET_KEY"]) >= 16
    assert len(env["ADMIN_PASSWORD"]) >= 8
    assert env["TEST_PASS"] == env["ADMIN_PASSWORD"]
    assert env["BASE_URL"] == "http://127.0.0.1:5005"
    assert any("python server.py --host 127.0.0.1"
               in step.get("run", "") for step in job["steps"])
