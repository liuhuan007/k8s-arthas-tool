#!/usr/bin/env python3
import argparse
import json
import os
import shutil
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Sequence


PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from models.db import Database


SQLITE_SUFFIXES = {".db", ".sqlite", ".sqlite3"}


def reset_database(
    database_path: Path | str,
    *,
    confirm: bool = False,
    backup: bool = False,
    project_root: Path | str = PROJECT_ROOT,
) -> dict:
    project_root = Path(project_root).resolve()
    data_db_root = (project_root / "data" / "db").resolve()
    path = Path(database_path)
    resolved = path.resolve(strict=False)

    if resolved == data_db_root or data_db_root not in resolved.parents:
        raise ValueError("database path must stay inside project data/db")
    if path.suffix.lower() not in SQLITE_SUFFIXES:
        raise ValueError("database path must be an explicit SQLite file")
    if path.exists() and path.is_dir():
        raise ValueError("database path must not be a directory")
    if path.is_symlink():
        raise ValueError("database path must not be a symbolic link")

    result = {
        "database_path": str(resolved),
        "dry_run": not confirm,
        "backup_path": None,
        "state_before": Database.for_path(resolved).inspect_state().state.value,
        "state_after": None,
        "guidance": (
            "Stop the service, back up the database, remove the old SQLite file and "
            "sidecars, then rebuild a fresh empty Phase 6.5 database."
        ),
    }
    if not confirm:
        return result

    sidecars = [Path(f"{resolved}-wal"), Path(f"{resolved}-shm")]
    active_sidecars = [sidecar for sidecar in sidecars if sidecar.exists()]
    if active_sidecars:
        raise ValueError("database has active SQLite sidecar files; stop the service first")

    backup_path = None
    if resolved.exists() and backup:
        timestamp = datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S")
        backup_path = resolved.with_name(f"{resolved.name}.{timestamp}.bak")
        shutil.copy2(resolved, backup_path)
        result["backup_path"] = str(backup_path)

    try:
        if resolved.exists():
            resolved.unlink()
        admin_password = os.environ.get("ADMIN_PASSWORD", "")
        if len(admin_password) < 8:
            raise ValueError(
                "ADMIN_PASSWORD must be explicitly configured before confirmed reset"
            )
        inspection = Database.for_path(resolved).initialize()
        if inspection.state.value != "CURRENT":
            raise RuntimeError("database reset did not produce a current schema")
        result["state_after"] = inspection.state.value
    except Exception:
        if backup_path is not None and backup_path.exists():
            shutil.copy2(backup_path, resolved)
        raise
    return result


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Safely reset one SQLite database under project data/db.",
    )
    parser.add_argument("database", type=Path)
    parser.add_argument(
        "--confirm",
        action="store_true",
        help="delete and rebuild the database; without this flag only print a dry run",
    )
    parser.add_argument(
        "--backup",
        action="store_true",
        help="copy the existing database before confirmed reset",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    result = reset_database(
        args.database,
        confirm=args.confirm,
        backup=args.backup,
    )
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
