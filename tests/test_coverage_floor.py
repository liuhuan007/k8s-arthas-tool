"""tools/coverage_floor.py 的纯逻辑契约。

不运行 pytest-cov（太慢）；用假数据验证加权计算、下限比较与容差。
"""
import json
import pytest

from tools import coverage_floor as cf


class TestWeighting:
    def test_scope_percentage_is_statement_weighted_not_file_averaged(self, monkeypatch, tmp_path):
        # file A: 100% of 90 stmts; file B: 0% of 10 stmts -> 90%, not 50%
        (tmp_path / "coverage.json").write_text(json.dumps({"files": {
            "api/a.py": {"summary": {"percent_covered": 100.0, "num_statements": 90}},
            "api/b.py": {"summary": {"percent_covered": 0.0, "num_statements": 10}},
            "models/m.py": {"summary": {"percent_covered": 40.0, "num_statements": 5}},
        }}), encoding="utf-8")
        monkeypatch.setattr(cf, "ROOT", tmp_path)
        out = cf._aggregate(["api", "models"], json.loads((tmp_path / "coverage.json").read_text(encoding="utf-8")))
        assert out["api"] == pytest.approx(90.0)
        assert out["models"] == pytest.approx(40.0)

    def test_backslash_paths_are_normalized(self, monkeypatch, tmp_path):
        data = {"files": {r"api\x.py": {"summary": {"percent_covered": 100.0, "num_statements": 10}}}}
        monkeypatch.setattr(cf, "ROOT", tmp_path)
        assert cf._aggregate(["api"], data)["api"] == pytest.approx(100.0)

    def test_scope_with_no_files_is_zero(self):
        assert cf._aggregate(["nothing/here"], {"files": {}})["nothing/here"] == 0.0


class TestFloorCheck:
    def _floor(self, tmp_path, monkeypatch, floors):
        target = tmp_path / "config" / "coverage-floor.json"
        target.parent.mkdir()
        target.write_text(json.dumps({"floors": floors}), encoding="utf-8")
        monkeypatch.setattr(cf, "FLOOR_FILE", target)

    def test_passes_at_or_above_floor(self, tmp_path, monkeypatch):
        self._floor(tmp_path, monkeypatch, {"api": 80.0})
        assert cf._below_floor({"api": 80.0}, cf._load_floor()) == {}

    def test_fails_below_floor(self, tmp_path, monkeypatch):
        self._floor(tmp_path, monkeypatch, {"api": 80.0})
        below = cf._below_floor({"api": 79.0}, cf._load_floor())
        assert below == {"api": (79.0, 80.0)}

    def test_rounding_tolerance_does_not_flap(self, tmp_path, monkeypatch):
        self._floor(tmp_path, monkeypatch, {"api": 80.0})
        assert cf._below_floor({"api": 79.7}, cf._load_floor()) == {}

    def test_scope_missing_from_floor_is_ignored(self, tmp_path, monkeypatch):
        self._floor(tmp_path, monkeypatch, {"api": 80.0})
        assert cf._below_floor({"api": 90.0, "models": 1.0}, cf._load_floor()) == {}

    def test_missing_floor_file_errors_clearly(self, tmp_path, monkeypatch):
        monkeypatch.setattr(cf, "FLOOR_FILE", tmp_path / "nope.json")
        assert cf._load_floor() == {}


class TestFailClosed:
    """The coverage gate must not pass when the test suite itself failed."""

    @pytest.fixture
    def floor(self, tmp_path, monkeypatch):
        target = tmp_path / "config" / "coverage-floor.json"
        target.parent.mkdir()
        target.write_text(json.dumps({"floors": {"api": 50.0}}), encoding="utf-8")
        monkeypatch.setattr(cf, "FLOOR_FILE", target)

    def test_failing_test_suite_is_not_treated_as_passing(self, floor, monkeypatch, capsys):
        monkeypatch.setattr(cf, "_run_cov", lambda scopes: {"api": 55.0})
        monkeypatch.setattr(cf, "_suite_failed", lambda: True)

        with pytest.raises(SystemExit) as exc:
            cf.main(["--check", "--scope", "api"])

        assert "test suite failed" in str(exc.value).lower()

    def test_scope_not_in_floor_does_not_crash(self, floor, monkeypatch):
        monkeypatch.setattr(cf, "_run_cov", lambda scopes: {"models": 70.0})
        monkeypatch.setattr(cf, "_suite_failed", lambda: False)

        assert cf.main(["--check", "--scope", "models"]) == 0

    def test_comma_joined_scope_is_split_into_separate_scopes(self, floor, monkeypatch):
        """`make cov` passes COV_SCOPE as one comma-joined --scope value.

        If it is not split, pytest-cov receives `--cov=a,b,c` as a single
        module name, collects nothing and the gate has no report to judge.
        """
        seen = {}

        def _fake_run_cov(scopes):
            seen["scopes"] = scopes
            return {scope: 55.0 for scope in scopes}

        monkeypatch.setattr(cf, "_run_cov", _fake_run_cov)
        monkeypatch.setattr(cf, "_suite_failed", lambda: False)

        code = cf.main(["--check", "--scope", "api,models"])

        assert code == 0
        assert seen["scopes"] == ["api", "models"]
