"""lint 基线工具的契约测试。

基线按 (文件, 错误码, 消息) 归一化并保留出现次数，不含行号，
这样行号漂移不会让基线失效；门禁只拦截“当前有、基线没有”的新增违规。
"""
import json
import subprocess
import sys
from pathlib import Path

import pytest

from tools import lint_baseline

ROOT = Path(__file__).resolve().parents[1]
TOOL = ROOT / "tools" / "lint_baseline.py"


def _run(*args):
    return subprocess.run(
        [sys.executable, str(TOOL), *args],
        cwd=ROOT, capture_output=True, text=True, encoding="utf-8",
    )


class TestNormalize:
    def test_strips_line_and_column_so_drift_does_not_matter(self):
        a = lint_baseline._normalize_line("api/x.py:12:5: F401 'os' imported but unused")
        b = lint_baseline._normalize_line("api/x.py:900:1: F401 'os' imported but unused")
        assert a == b
        assert a == ("api/x.py", "F401", "'os' imported but unused")

    def test_uses_forward_slashes_on_windows(self):
        line = r"services\a.py:1:1: E302 expected 2 blank lines"
        assert lint_baseline._normalize_line(line)[0] == "services/a.py"

    def test_non_violation_lines_are_ignored(self):
        assert lint_baseline._normalize_line("some random output") is None

    def test_normalizes_crlf(self):
        assert lint_baseline._normalize_line("a.py:1:1: W293 blank line contains whitespace\r\n") == (
            "a.py", "W293", "blank line contains whitespace",
        )


class TestNewViolations:
    def test_only_additions_are_reported(self):
        current = {("a.py", "F401", "x"): 2, ("b.py", "E501", "y"): 1}
        baseline = {("a.py", "F401", "x"): 2, ("c.py", "W291", "z"): 5}
        added = lint_baseline._new_violations(current, baseline)
        assert added == {("b.py", "E501", "y"): 1}

    def test_count_increase_counts_as_new(self):
        current = {("a.py", "F401", "x"): 3}
        baseline = {("a.py", "F401", "x"): 1}
        assert lint_baseline._new_violations(current, baseline) == {("a.py", "F401", "x"): 2}

    def test_fewer_violations_is_not_new(self):
        current = {("a.py", "F401", "x"): 1}
        baseline = {("a.py", "F401", "x"): 4}
        assert lint_baseline._new_violations(current, baseline) == {}


@pytest.fixture
def fake_tree(tmp_path, monkeypatch):
    pkg = tmp_path / "api"
    pkg.mkdir()
    (pkg / "clean.py").write_text("import os\n", encoding="utf-8")
    (pkg / "dirty.py").write_text("import os\nimport sys  \n", encoding="utf-8")
    monkeypatch.setattr(lint_baseline, "FLAKE8_ARGS", ["--select=F401,W291"])
    monkeypatch.setattr(lint_baseline, "LINT_PATHS", [str(pkg)])
    return tmp_path


class TestCli:
    @pytest.fixture
    def fake_tree(self, fake_tree):
        return fake_tree

    def test_check_passes_when_nothing_new(self, fake_tree, capsys):
        baseline_path = fake_tree / "baseline.json"
        assert lint_baseline.main(["--update-baseline", str(baseline_path)]) == 0
        assert lint_baseline.main(["--baseline", str(baseline_path)]) == 0

    def test_check_fails_and_names_the_new_violation(self, fake_tree, capsys):
        baseline_path = fake_tree / "baseline.json"
        lint_baseline.main(["--update-baseline", str(baseline_path)])
        (fake_tree / "api" / "clean.py").write_text("import os\nimport json\n", encoding="utf-8")

        code = lint_baseline.main(["--baseline", str(baseline_path)])

        assert code == 1
        out = capsys.readouterr().out
        assert "clean.py" in out
        assert "F401" in out
        assert "'json' imported but unused" in out

    def test_baseline_is_sorted_and_deterministic(self, fake_tree):
        first = fake_tree / "b1.json"
        second = fake_tree / "b2.json"
        lint_baseline.main(["--update-baseline", str(first)])
        lint_baseline.main(["--update-baseline", str(second)])
        assert first.read_text(encoding="utf-8") == second.read_text(encoding="utf-8")
        data = json.loads(first.read_text(encoding="utf-8"))
        keys = [e["key"] for e in data["entries"]]
        assert keys == sorted(keys)

    def test_cli_entrypoint_runs(self, fake_tree):
        result = _run("--update-baseline", str(fake_tree / "b.json"))
        assert result.returncode == 0, result.stderr


class TestFailClosed:
    """A gate that cannot run must fail, never report OK."""

    def test_missing_flake8_fails_instead_of_passing(self, fake_tree, monkeypatch):
        baseline_path = fake_tree / "baseline.json"
        assert lint_baseline.main(["--update-baseline", str(baseline_path)]) == 0
        monkeypatch.setattr(lint_baseline, "_flake8_available", lambda: False)

        with pytest.raises(SystemExit) as exc:
            lint_baseline.main(["--baseline", str(baseline_path)])

        assert "flake8 is not installed" in str(exc.value)

    def test_empty_current_against_nonempty_baseline_fails(self, fake_tree, monkeypatch):
        baseline_path = fake_tree / "baseline.json"
        assert lint_baseline.main(["--update-baseline", str(baseline_path)]) == 0
        monkeypatch.setattr(lint_baseline, "_collect", lambda args, paths: lint_baseline.Counter())

        with pytest.raises(SystemExit) as exc:
            lint_baseline.main(["--baseline", str(baseline_path)])

        assert "baseline is non-empty" in str(exc.value)

    def test_empty_current_against_empty_baseline_is_ok(self, fake_tree, monkeypatch):
        (fake_tree / "api" / "clean.py").write_text("x = 1\n", encoding="utf-8")
        (fake_tree / "api" / "dirty.py").write_text("x = 2\n", encoding="utf-8")
        baseline_path = fake_tree / "baseline.json"
        assert lint_baseline.main(["--update-baseline", str(baseline_path)]) == 0
        monkeypatch.setattr(lint_baseline, "_collect", lambda args, paths: lint_baseline.Counter())

        assert lint_baseline.main(["--baseline", str(baseline_path)]) == 0
