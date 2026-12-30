"""Shared, request-scoped Profiler permissions and artifact resolution."""
import json
from pathlib import Path

from services.agent_harness.entry_safety import resolve_managed_path
from services.authorization_service import AuthorizationService
from services.profiler_artifacts import ArtifactMismatch, fingerprint, receipt_files, verified_snapshot


class ProfilerAccess:
    def __init__(self, user):
        self.user = user
        self._allowed = {}

    def connection(self, entry):
        conn = (entry or {}).get("conn")
        target = getattr(conn, "target", None)
        if conn and self.allows({
            "user_id": entry.get("owner_user_id"),
            "cluster_name": getattr(target, "cluster_name", None),
            "namespace": getattr(target, "namespace", None),
        }):
            return conn
        return None

    def allows(self, task):
        if self.user.is_admin:
            return True
        if not self.user.id or task.get("user_id") != self.user.id:
            return False
        target = task.get("cluster_name"), task.get("namespace")
        if target not in self._allowed:
            self._allowed[target] = bool(
                all(target) and AuthorizationService.can_access_cluster(self.user, target[0])
                and AuthorizationService.can_access_namespace(self.user, *target)
            )
        return self._allowed[target]


ARTIFACT_QUERY = """
    SELECT pt.*, u.username, r.status AS run_status, r.user_id AS run_owner,
           r.result_json AS run_result
    FROM profiler_tasks pt
    LEFT JOIN users u ON pt.user_id = u.id
    LEFT JOIN task_logs r ON pt.run_id = r.id
"""


def _artifact(root, task):
    """Only return an existing, non-empty file explicitly bound to a finished task."""
    raw = task.get("output_path")
    if task.get("status") != "completed" or not raw:
        return None
    logical = Path(raw).as_posix()
    prefix = "data/profiler/"
    relative = logical.removeprefix(prefix)
    path = resolve_managed_path(root, relative, allow_absolute=not logical.startswith(prefix))
    run_id = task.get("run_id")
    if run_id:
        if task.get("run_status") != "success" or task.get("run_owner") != task.get("user_id"):
            return None
        expected = f"{run_id}/{path.name}"
        if relative != expected or path.relative_to(Path(root).resolve()).as_posix() != expected:
            return None
        try:
            result = json.loads(task.get("run_result") or "{}")
        except (TypeError, ValueError):
            return None
        refs = result.get("artifact_refs") if isinstance(result, dict) else None
        if not isinstance(refs, list):
            return None
        matched = [ref for ref in refs if isinstance(ref, dict)
                   and ref.get("artifact_type") == "profiler_artifact"
                   and ref.get("path") == prefix + expected]
        if len(matched) != 1:
            return None
        ref = matched[0]
    try:
        if not path.is_file() or not path.stat().st_size:
            return None
        if run_id and ref.get("size") != path.stat().st_size:
            return None
        return path, ref if run_id else None
    except OSError:
        return None


def artifact_path(root, task, *, verify=False):
    artifact = _artifact(root, task)
    if not artifact:
        return None
    path, ref = artifact
    if verify and ref:
        try:
            with path.open("rb") as stream:
                if fingerprint(stream)["sha256"] != ref.get("sha256"):
                    return None
        except (OSError, ArtifactMismatch):
            return None
    return path


def artifact_rows(database, root, path):
    relative = path.relative_to(Path(root).resolve())
    candidates = (str(path), path.as_posix(), str(relative), relative.as_posix(),
                  "data/profiler/" + relative.as_posix())
    return database.fetch_all(ARTIFACT_QUERY + " WHERE pt.output_path IN (?,?,?,?,?) ORDER BY pt.id", candidates)


def delivery_allowed(database, root, path, tasks, task_id, user):
    """Discard a staged response if authorization or task ownership changed while hashing."""
    if task_id:
        current = database.fetch_all(ARTIFACT_QUERY + " WHERE pt.id = ?", (task_id,))
    else:
        current = artifact_rows(database, root, path)
    if current != tasks or (not current and not user.is_admin):
        return False
    actor = database.fetch_one("SELECT role FROM users WHERE id=? AND status='active'", (user.id,))
    if not actor or (user.is_admin and actor["role"] != "admin"):
        return False
    access = ProfilerAccess(user)
    return all(access.allows(task) for task in current)


def open_verified(database, root, path, tasks, *, preview=False, window=None, require_receipt=False):
    """Return an immutable copy when integrity metadata exists."""
    expected = []
    for task in tasks:
        artifact = _artifact(root, task)
        if not artifact or artifact[0] != path:
            raise ArtifactMismatch("unavailable profiler output")
        if artifact[1]:
            expected.append(artifact[1])
        files = receipt_files(database, root, task)
        if require_receipt and not files:
            raise ArtifactMismatch("missing publication receipt")
        if files:
            relative = path.relative_to(Path(root).resolve()).as_posix()
            if relative not in files:
                raise ArtifactMismatch("wrong profiler output")
            expected.append(files[relative])
    if not expected and not window:
        return path.open("rb")
    with path.open("rb") as stream:
        return verified_snapshot(stream, expected, preview=preview, window=window)


def visible_files(database, root, user):
    access = ProfilerAccess(user)
    query = ARTIFACT_QUERY + " WHERE pt.status='completed' AND pt.output_path IS NOT NULL"
    params = ()
    if not user.is_admin:
        query += " AND pt.user_id = ?"
        params = (user.id,)
    for row in database.fetch_all(query, params):
        if not access.allows(row):
            continue
        try:
            path = artifact_path(root, row)
        except ValueError:
            continue
        if path:
            yield path, row
