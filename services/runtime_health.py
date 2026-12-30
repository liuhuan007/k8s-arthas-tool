"""Bounded, on-demand readiness checks. No bootstrap, background I/O or secrets."""
import logging
import shutil
import tempfile
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

log = logging.getLogger(__name__)
MIN_FREE_BYTES = 64 * 1024 * 1024


def storage_problem(directory, kind):
    try:
        if shutil.disk_usage(directory).free < MIN_FREE_BYTES:
            return kind + "_disk_low"
        with tempfile.TemporaryFile(dir=directory) as probe:
            probe.write(b"1")
            probe.flush()
    except OSError:
        return kind + "_unwritable"
    return None


class RuntimeHealth:
    def __init__(self, database, output, scheduler, clock=time.monotonic):
        self.database = database
        self.output = Path(output)
        self.scheduler = scheduler
        self.clock = clock
        self._lock = threading.Lock()
        self._expires = 0
        self._snapshot = None

    def snapshot(self):
        with self._lock:
            if self._snapshot and self.clock() < self._expires:
                return self._snapshot
            db = self.database()
            issues = [reason for reason in (
                db.probe_runtime(),
                storage_problem(db.path.parent, "database"),
                storage_problem(self.output, "output"),
                self.scheduler(),
            ) if reason]
            issues = list(dict.fromkeys(issues))
            previous = self._snapshot or {}
            now = datetime.now(timezone.utc).isoformat(timespec="seconds")
            if issues != previous.get("issues", []):
                if issues:
                    log.warning("服务降级 %s", ", ".join(issues))
                else:
                    log.info("运行检查已恢复")
            self._snapshot = {
                "issues": issues, "checked_at": now,
                "last_success_at": previous.get("last_success_at") if issues else now,
            }
            self._expires = self.clock() + 5
            return self._snapshot
