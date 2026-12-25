#!/usr/bin/env python3
"""flake8 基线门禁：只拦截新增违规，不阻塞既有技术债。

用法：
    python tools/lint_baseline.py --update-baseline <path>   # 重新生成基线
    python tools/lint_baseline.py --baseline <path>          # 门禁：有新增则退出 1

基线按 (文件, 错误码, 消息) 归一化并记录出现次数，不含行号，
因此行号漂移不会让基线失效；同一违规出现次数增加则视为新增。
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import re
import subprocess
import sys
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

# 与 Makefile 的 lint 目标保持一致；扩展范围时同步修改两处。
FLAKE8_ARGS = ["--max-line-length=120", "--ignore=E501,W503,E402,W504"]
LINT_PATHS = ["models/db.py", "models/schema.py", "services/startup_preflight.py", "tools", "tests"]

_LINE = re.compile(r"^(.+?):\d+:\d+: ([EWF]\d+) (.*)$")


def _normalize_line(line: str) -> tuple[str, str, str] | None:
    line = line.rstrip("\r\n")
    match = _LINE.match(line)
    if not match:
        return None
    path, code, message = match.groups()
    return path.replace("\\", "/"), code, message


def _flake8_available() -> bool:
    return importlib.util.find_spec("flake8") is not None


def _collect(args: list[str], paths: list[str]) -> Counter:
    if not _flake8_available():
        raise SystemExit(
            "flake8 is not installed; the lint gate cannot run. "
            "Install requirements-test.txt. A gate that cannot run must not report OK."
        )
    command = [sys.executable, "-m", "flake8", *args, *paths]
    result = subprocess.run(command, cwd=ROOT, capture_output=True, text=True, encoding="utf-8")
    counter: Counter = Counter()
    for line in result.stdout.splitlines():
        normalized = _normalize_line(line)
        if normalized:
            counter[normalized] += 1
    if result.returncode not in (0, 1):
        raise RuntimeError(f"flake8 failed (exit {result.returncode}): {result.stderr.strip()}")
    return counter


def _new_violations(current: Counter, baseline: Counter) -> dict[tuple[str, str, str], int]:
    return {key: current[key] - baseline.get(key, 0) for key in current if current[key] > baseline.get(key, 0)}


def _load(path: Path) -> Counter:
    if not path.exists():
        raise SystemExit(f"baseline not found: {path}; run --update-baseline first")
    data = json.loads(path.read_text(encoding="utf-8"))
    return Counter({tuple(entry["key"]): entry["count"] for entry in data["entries"]})


def _dump(counter: Counter, path: Path) -> None:
    entries = sorted(
        ({"key": list(key), "count": count} for key, count in counter.items()),
        key=lambda e: e["key"],
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps({"entries": entries, "flake8_args": FLAKE8_ARGS, "paths": LINT_PATHS}, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--update-baseline", metavar="PATH", help="regenerate the baseline file")
    group.add_argument("--baseline", metavar="PATH", help="check current violations against the baseline")
    options = parser.parse_args(argv)

    current = _collect(FLAKE8_ARGS, LINT_PATHS)
    target = Path(options.update_baseline or options.baseline)
    if not target.is_absolute():
        target = ROOT / target

    if options.update_baseline:
        _dump(current, target)
        print(f"baseline written: {target} ({len(current)} distinct, {sum(current.values())} total)")
        return 0

    baseline = _load(target)
    if baseline and not current:
        # flake8 produced nothing against a non-empty baseline: it almost
        # certainly did not run. Never treat that as "no new violations".
        raise SystemExit(
            "flake8 reported no violations but the baseline is non-empty; "
            "refusing to pass. Check that flake8 ran on the right paths."
        )
    added = _new_violations(current, baseline)
    if added:
        print(f"NEW lint violations ({sum(added.values())}):")
        for (path, code, message), count in sorted(added.items()):
            print(f"  {path}: {code} {message} (+{count})")
        print("\nFix them, or if intentional, regenerate: python tools/lint_baseline.py --update-baseline <path>")
        return 1
    print(f"lint baseline OK ({len(current)} distinct, {sum(current.values())} total; no new violations)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
