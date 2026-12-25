#!/usr/bin/env python3
"""Print the Phase 6.5 release preflight as a safe JSON or text summary."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import shutil
import sys
from typing import Sequence


PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from backend.config import Config
from models.db import Database
from services.startup_preflight import StartupContractError, StartupPreflight


def build_report(
    *,
    database: Database | None = None,
    environ: dict[str, str] | None = None,
    initialize_database: bool = True,
) -> dict:
    """Build a public-safe preflight report."""
    values = dict(os.environ if environ is None else environ)
    selected_database = database or Database.for_path(values.get("DB_FILE", Config.DB_FILE))
    report = {
        "status": "failed",
        "python": {},
        "database": {},
        "runtime": {},
        "agentscope": {},
        "kubectl": {"available": shutil.which("kubectl") is not None},
        "paths": {},
        "secrets": {},
        "single_instance": {"ok": True, "replicas": 1, "strategy": "Recreate"},
        "reason_codes": [],
    }
    preflight = StartupPreflight(selected_database, values)
    try:
        snapshot = preflight.run(initialize_database=initialize_database)
    except StartupContractError as error:
        checks = error.checks
        report["reason_codes"] = [error.reason_code]
        report["python"] = checks.get("python", {})
        report["database"] = checks.get("database", {})
        report["runtime"] = checks.get("runtime", {})
        path_check = checks.get("paths_and_secrets", {})
        report["paths"] = {
            "ok": bool(path_check.get("ok")),
            "output_writable": bool(path_check.get("output_writable")),
            "config_exists": bool(path_check.get("config_exists")),
        }
        report["secrets"] = {
            "secret_key_configured": len(values.get("SECRET_KEY", "")) >= 16,
            "admin_password_configured": len(values.get("ADMIN_PASSWORD", "")) >= 8,
        }
        return report

    report["status"] = "pass"
    checks = snapshot.checks
    report["python"] = checks["python"]
    report["database"] = checks["database"]
    report["runtime"] = checks["runtime"]
    report["agentscope"] = {
        "selected": checks["runtime"]["name"] == "agentscope",
        "version": checks["runtime"].get("version", ""),
    }
    path_check = checks["paths_and_secrets"]
    report["paths"] = {
        "ok": True,
        "output_writable": path_check["output_writable"],
        "config_exists": path_check["config_exists"],
        "database_parent_writable": path_check["database_parent_writable"],
    }
    report["secrets"] = {
        "secret_key_configured": True,
        "admin_password_configured": True,
    }
    return report


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Phase 6.5 release preflight")
    parser.add_argument("--json", action="store_true", help="emit compact JSON")
    parser.add_argument(
        "--inspect-only",
        action="store_true",
        help="inspect database without installing an absent/empty database",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    report = build_report(initialize_database=not args.inspect_only)
    if args.json:
        print(json.dumps(report, ensure_ascii=False, sort_keys=True))
    else:
        print(json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True))
    return 0 if report["status"] == "pass" else 1


if __name__ == "__main__":
    raise SystemExit(main())
