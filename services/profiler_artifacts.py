"""Bind profiler output to its producing task before callbacks or restart recovery."""
import errno
import hashlib
import io
import json
import os
import shutil
import tempfile
import threading
from contextlib import contextmanager
from pathlib import Path

from services.runtime_health import MIN_FREE_BYTES

PREVIEW_BYTES = 8192
_MEMORY_LIMIT = 1024 * 1024
_snapshot_lock = threading.Lock()
_inflight_bytes = 0


class ArtifactMismatch(ValueError):
    pass


class SnapshotUnavailable(OSError):
    pass


def content_ref(data):
    return {"size": len(data), "sha256": hashlib.sha256(data).hexdigest()}


@contextmanager
def _snapshot_budget(size):
    """Reserve space until the copy has been flushed and is visible to disk_usage."""
    global _inflight_bytes
    if size <= _MEMORY_LIMIT:
        yield
        return
    with _snapshot_lock:
        if shutil.disk_usage(tempfile.gettempdir()).free < size + _inflight_bytes + MIN_FREE_BYTES:
            raise SnapshotUnavailable("insufficient temporary space")
        _inflight_bytes += size
    try:
        yield
    finally:
        with _snapshot_lock:
            _inflight_bytes -= size


def fingerprint(stream, *, snapshot=None, start=0, stop=None):
    """Hash the open file, rejecting a concurrent write while reading it."""
    before = os.fstat(stream.fileno())
    digest = hashlib.sha256()
    offset = 0
    stop = before.st_size if stop is None else stop
    while offset < before.st_size:
        chunk = stream.read(min(1024 * 1024, before.st_size - offset))
        if not chunk:
            raise ArtifactMismatch("unexpected end of profiler output")
        digest.update(chunk)
        end = offset + len(chunk)
        if snapshot is not None and end > start and offset < stop:
            part = memoryview(chunk)[max(start - offset, 0):stop - offset]
            if snapshot.write(part) != len(part):
                raise SnapshotUnavailable("short snapshot write")
        offset = end
    after = os.fstat(stream.fileno())
    if (not after.st_size or before.st_size != after.st_size
            or before.st_mtime_ns != after.st_mtime_ns):
        raise ArtifactMismatch("profiler artifact changed during verification")
    stream.seek(0)
    return {"size": after.st_size, "sha256": digest.hexdigest()}


def verified_snapshot(stream, expected, *, preview=False, window=None):
    """Verify the full digest but stage only the bytes to be served."""
    size = os.fstat(stream.fileno()).st_size
    if not size or any(ref.get("size") != size for ref in expected):
        raise ArtifactMismatch("profiler output size mismatch")
    start, stop, total = window or (0, min(size, PREVIEW_BYTES + 1) if preview else size, size)
    if total != size or not 0 <= start < stop <= size:
        raise ArtifactMismatch("profiler range changed")
    length = stop - start
    try:
        with _snapshot_budget(length):
            target = io.BytesIO() if length <= _MEMORY_LIMIT else tempfile.TemporaryFile()
            try:
                actual = fingerprint(stream, snapshot=target, start=start, stop=stop)
                if target.tell() != length or any(ref.get("sha256") != actual["sha256"] for ref in expected):
                    raise ArtifactMismatch("profiler output digest mismatch")
                target.flush()
                target.seek(0)
                return target
            except BaseException:
                target.close()
                raise
    except OSError as exc:
        if exc.errno in (errno.ENOSPC, getattr(errno, "EDQUOT", errno.ENOSPC)):
            raise SnapshotUnavailable("insufficient temporary space") from exc
        raise


def _binding(task):
    return {key: task.get(key) for key in (
        "id", "user_id", "connection_id", "cluster_name", "namespace", "pod_name",
        "run_id", "mode", "event", "duration", "format", "created_at",
    )}


def _relative(root, task):
    raw = task["output_path"]
    if task.get("run_id"):
        return raw.removeprefix("data/profiler/")
    return Path(raw).resolve().relative_to(Path(root).resolve()).as_posix()


def publish(database, root, task, output, artifacts, message, updated_at, *, source_sha256=None):
    """Compute hashes outside the SQLite write lock, then commit completion and receipt together."""
    root = Path(root).resolve()
    main = _relative(root, dict(task, output_path=output))
    files = {}
    for ref in artifacts or [{"path": main}]:
        relative = ref["path"].removeprefix("data/profiler/") if artifacts else main
        path = root / relative
        if (not path.is_relative_to(root) or path.resolve() != path or not path.is_file()
                or relative in files or (task.get("run_id") and path.parent != root / task["run_id"])):
            raise ArtifactMismatch("invalid profiler output")
        with path.open("rb") as stream:
            actual = fingerprint(stream)
        if any(key in ref and ref[key] != value for key, value in actual.items()):
            raise ArtifactMismatch("profiler artifact changed after parsing")
        files[relative] = actual
        ref.update(actual)
    if main not in files:
        raise ArtifactMismatch("missing primary profiler output")
    if source_sha256 and files[main]["sha256"] != source_sha256:
        raise ArtifactMismatch("published output differs from the Pod transfer")
    binding = _binding(task)
    details = json.dumps({"binding": binding, "main": main, "files": files})
    with database.connection() as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("SELECT * FROM profiler_tasks WHERE id=?", (task["id"],)).fetchone()
        if not row or row["status"] != "running" or _binding(dict(row)) != binding:
            raise ArtifactMismatch("profiler task changed before completion")
        conn.execute("""UPDATE profiler_tasks SET status='completed', progress=100,
                        output_path=?, message=?, updated_at=? WHERE id=?""",
                     (output, message, updated_at, task["id"]))
        conn.execute("""INSERT INTO audit_logs(user_id,action,resource_type,resource_id,details)
                        VALUES (?, 'profiler_artifact_published', 'profiler_task', ?, ?)""",
                     (task.get("user_id"), task["id"], details))


def receipt_files(database, root, task):
    """Never accept a prior attempt's receipt after the same task ID is retried."""
    row = database.fetch_one(
        """SELECT action, details FROM audit_logs WHERE resource_type='profiler_task'
           AND resource_id=? AND action IN ('sampling_reserved','profiler_artifact_published')
           ORDER BY id DESC LIMIT 1""", (task["id"],))
    if not row:
        return None
    try:
        receipt = json.loads(row["details"])
        main = _relative(root, task)
        files = receipt["files"]
        if (row["action"] == "profiler_artifact_published" and receipt["binding"] == _binding(task)
                and receipt["main"] == main and isinstance(files, dict) and main in files
                and all(isinstance(ref, dict) and ref.get("size") and ref.get("sha256")
                        for ref in files.values())):
            return files
    except (KeyError, ValueError, TypeError, OSError, RuntimeError):
        pass
    raise ArtifactMismatch("profiler publication receipt missing or inconsistent")
