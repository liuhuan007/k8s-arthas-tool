"""Regression guard: no test may leave mkdtemp() directories in the CWD.

Run with a --basetemp under tmp/ so pytest itself never writes to the CWD;
any tmp*/ directory left behind is a fixture leaking via gettempdir().
"""
import os
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
OFFENDERS = [
    "tests/test_audit_coverage_contract.py",
    "tests/test_connection_state_manager.py",
    "tests/test_system_design_db_contract.py",
    "tests/test_download_safety_contract.py",
]


def _mkdtemp_dirs() -> set:
    return {
        p.name
        for p in REPO_ROOT.iterdir()
        if p.is_dir() and p.name.startswith("tmp") and p.name != "tmp"
    }


@pytest.mark.parametrize("path", OFFENDERS)
def test_fixture_does_not_leak_mkdtemp_into_cwd(path):
    before = _mkdtemp_dirs()
    env = {
        **os.environ,
        "PYTHONUTF8": "1",
        # Force gettempdir() to fall back to the CWD so a bare mkdtemp()
        # would be visible as a tmp???????? directory at the repo root.
        # The opt-out keeps conftest's per-session scratch redirect from
        # hiding the leak this probe exists to detect.
        "PYTEST_NO_SCRATCH_REDIRECT": "1",
        "TEMP": str(REPO_ROOT),
        "TMP": str(REPO_ROOT),
        "TMPDIR": str(REPO_ROOT),
    }
    completed = subprocess.run(
        [sys.executable, "-B", "-m", "pytest", path, "-p", "no:cacheprovider",
         "--basetemp=tmp/pytest-leak-probe", "-W", "ignore", "--assert=plain", "-q"],
        capture_output=True, text=True, encoding="utf-8",
        cwd=REPO_ROOT, env=env,
    )
    leaked = _mkdtemp_dirs() - before
    for name in leaked:
        # best effort so the probe itself never leaves garbage behind
        import shutil
        shutil.rmtree(REPO_ROOT / name, ignore_errors=True)
    assert completed.returncode == 0, completed.stdout[-2000:] + completed.stderr[-2000:]
    assert not leaked, f"{path} leaked mkdtemp dirs into the repo root: {sorted(leaked)}"
