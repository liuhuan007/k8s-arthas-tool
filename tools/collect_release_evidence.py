#!/usr/bin/env python3
"""Collect redacted Phase 6.5 release evidence and write a hash manifest."""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import re
import shutil
from typing import Any, Sequence


_SECRET_KEY_PATTERN = re.compile(
    r"(?i)(password|secret|token|api[_-]?key|authorization|cookie|connection_id)"
)
_SECRET_VALUE_PATTERN = re.compile(
    r"(?i)(bearer\s+[a-z0-9._~+/-]+|-----BEGIN [A-Z ]+PRIVATE KEY-----)"
)


class SecretDetectedError(ValueError):
    """Raised when bundle content still contains prohibited secret material."""


class Redactor:
    """Recursively remove secret fields and sensitive inline values."""

    def redact(self, value: Any) -> Any:
        if isinstance(value, dict):
            result = {}
            for key, child in value.items():
                if _SECRET_KEY_PATTERN.search(str(key)):
                    result[str(key)] = "[REDACTED]"
                else:
                    result[str(key)] = self.redact(child)
            return result
        if isinstance(value, list):
            return [self.redact(item) for item in value]
        if isinstance(value, str):
            return _SECRET_VALUE_PATTERN.sub("[REDACTED]", value)
        return value


class EvidenceBundleWriter:
    """Write sanitized files and a SHA-256 indexed manifest."""

    def __init__(self, root: Path, redactor: Redactor | None = None) -> None:
        self.root = root
        self.redactor = redactor or Redactor()
        self.root.mkdir(parents=True, exist_ok=True)
        self.files: list[dict[str, Any]] = []

    def add_json(self, name: str, value: Any, source: str) -> Path:
        destination = self._destination(name)
        destination.parent.mkdir(parents=True, exist_ok=True)
        redacted = self.redactor.redact(value)
        destination.write_text(
            json.dumps(redacted, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )
        self._record(destination, source, "json")
        return destination

    def add_text(self, name: str, value: str, source: str) -> Path:
        destination = self._destination(name)
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_text(str(self.redactor.redact(value)), encoding="utf-8")
        self._record(destination, source, "text")
        return destination

    def add_file(self, name: str, path: Path, source: str) -> Path:
        destination = self._destination(name)
        destination.parent.mkdir(parents=True, exist_ok=True)
        source_path = path.resolve()
        destination_path = destination.resolve()
        if source_path != destination_path:
            shutil.copy2(source_path, destination_path)
        self._assert_no_secrets(destination)
        self._record(destination, source, "file")
        return destination

    def write_manifest(self, result: dict[str, Any]) -> Path:
        manifest = {
            "schema": "phase65-evidence-v1",
            "created_at": datetime.now(timezone.utc).isoformat(),
            **self.redactor.redact(result),
            "files": sorted(self.files, key=lambda item: item["path"]),
        }
        destination = self.root / "manifest.json"
        destination.write_text(
            json.dumps(manifest, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )
        self._assert_no_secrets(destination)
        return destination

    def _destination(self, name: str) -> Path:
        relative = Path(name)
        if relative.is_absolute() or ".." in relative.parts:
            raise ValueError("evidence path must be relative and contained")
        return self.root / relative

    def _record(self, path: Path, source: str, media_type: str) -> None:
        self._assert_no_secrets(path)
        self.files.append(
            {
                "path": path.relative_to(self.root).as_posix(),
                "sha256": sha256_file(path),
                "size": path.stat().st_size,
                "source": source,
                "media_type": media_type,
                "redaction_status": "passed",
            }
        )

    def _assert_no_secrets(self, path: Path) -> None:
        if path.suffix.lower() in {".html", ".json", ".log", ".txt", ".ndjson", ".yaml", ".yml"}:
            text = path.read_text(encoding="utf-8", errors="ignore")
            if _SECRET_VALUE_PATTERN.search(text):
                raise SecretDetectedError(f"prohibited secret material in {path.name}")


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def verify_manifest(manifest_path: Path) -> bool:
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    root = manifest_path.parent
    return all(
        (root / item["path"]).is_file()
        and sha256_file(root / item["path"]) == item["sha256"]
        for item in manifest.get("files", [])
    )


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--status", choices=("PASS", "FAIL", "BLOCKED"), required=True)
    parser.add_argument("--reason-code", default="")
    args = parser.parse_args(argv)
    writer = EvidenceBundleWriter(args.root)
    manifest = writer.write_manifest(
        {
            "status": args.status,
            "reason_code": args.reason_code,
            "identifiers": {},
            "missing_prerequisites": [],
            "failed_invariants": [],
        }
    )
    print(manifest)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
