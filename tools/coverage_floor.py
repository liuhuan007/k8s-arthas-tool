"""Coverage floor gate for the governed diagnosis core.

    python tools/coverage_floor.py --measure        # run pytest-cov, print the baseline
    python tools/coverage_floor.py --check          # run pytest-cov, fail below the floor
    python tools/coverage_floor.py --update-floor   # rewrite config/coverage-floor.json

The floor is per-scope so a low-coverage package cannot be hidden by a high
one. Only whole-number percentages are stored; the check allows a 0.5 point
tolerance for rounding so a stable suite does not flap.
"""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
FLOOR_FILE = ROOT / "config" / "coverage-floor.json"
DEFAULT_SCOPES = ["services/agent_harness", "services/evidence_parsers", "api", "models"]
TOLERANCE = 0.5
_SUITE_FAILED = False


def _suite_failed() -> bool:
    return _SUITE_FAILED


def _aggregate(scopes: list[str], data: dict) -> dict[str, float]:
    """Statement-weighted coverage per scope (a big file counts more than a small one)."""
    per_scope: dict[str, list[float]] = {}
    for path, info in data["files"].items():
        normalized = path.replace("\\", "/")
        for scope in scopes:
            if normalized.startswith(scope + "/"):
                summary = info["summary"]
                per_scope.setdefault(scope, []).append(summary["percent_covered"] * summary["num_statements"])
                per_scope.setdefault(scope + "__stmts", []).append(summary["num_statements"])
    out: dict[str, float] = {}
    for scope in scopes:
        covered = sum(per_scope.get(scope, [0.0]))
        stmts = sum(per_scope.get(scope + "__stmts", [0]))
        out[scope] = round(covered / stmts, 2) if stmts else 0.0
    return out


def _run_cov(scopes: list[str]) -> dict[str, float]:
    global _SUITE_FAILED
    (ROOT / "tmp").mkdir(exist_ok=True)
    # Absolute path: pytest-cov resolves a relative report path against its own
    # cwd, which is not guaranteed to equal ROOT on every runner. Read and write
    # must agree byte for byte.
    report = ROOT / "tmp" / "coverage.json"
    command = [
        sys.executable, "-m", "pytest", "tests/", "-q", "-p", "no:cacheprovider",
        *[f"--cov={scope}" for scope in scopes],
        # as_posix(): a Windows drive colon in "json:E:\..." could be mis-split.
        f"--cov-report=json:{report.as_posix()}",
    ]
    result = subprocess.run(command, cwd=ROOT)
    _SUITE_FAILED = result.returncode != 0
    if result.returncode not in (0, 1):
        raise SystemExit(f"pytest exited {result.returncode}")
    if not report.exists():
        raise SystemExit(
            f"pytest-cov did not write {report}; refusing to judge coverage without a report"
        )
    data = json.loads(report.read_text(encoding="utf-8"))
    return _aggregate(scopes, data)


def _load_floor() -> dict[str, float]:
    if not FLOOR_FILE.exists():
        return {}
    return json.loads(FLOOR_FILE.read_text(encoding="utf-8"))["floors"]


def _below_floor(current: dict[str, float], floors: dict[str, float]) -> dict[str, tuple[float, float]]:
    return {
        scope: (current[scope], floors[scope])
        for scope in current
        if scope in floors and current[scope] < floors[scope] - TOLERANCE
    }


def _floor_scopes(floors: dict[str, float]) -> set[str]:
    return set(floors)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--measure", action="store_true")
    mode.add_argument("--check", action="store_true")
    mode.add_argument("--update-floor", action="store_true")
    parser.add_argument("--scope", action="append", help="repeatable; defaults to the governed core")
    options = parser.parse_args(argv)
    # `make cov` passes COV_SCOPE as one comma-joined value; a single
    # `--cov=a,b,c` would be treated by coverage as one non-existent module.
    scopes = [s for value in (options.scope or DEFAULT_SCOPES) for s in value.split(",") if s]

    floors = _load_floor()
    if options.check and not floors:
        raise SystemExit("no coverage floor recorded; run --update-floor once to establish the baseline")

    current = _run_cov(scopes)
    print("coverage:")
    for scope in scopes:
        print(f"  {scope:32s} {current[scope]:6.2f}%")

    if options.measure:
        return 0

    if options.update_floor:
        FLOOR_FILE.parent.mkdir(parents=True, exist_ok=True)
        FLOOR_FILE.write_text(
            json.dumps({"scopes": scopes, "floors": current, "tolerance_points": TOLERANCE}, indent=2) + "\n",
            encoding="utf-8",
        )
        print(f"floor written: {FLOOR_FILE}")
        return 0

    if _suite_failed():
        raise SystemExit(
            "the test suite failed; coverage numbers from a failing run are not a valid gate result"
        )
    below = _below_floor(current, floors)
    if below:
        print("coverage BELOW floor:")
        for scope, (now, floor) in sorted(below.items()):
            print(f"  {scope:32s} {now:6.2f}% < {floor:6.2f}%")
        return 1
    print("coverage floor OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())
