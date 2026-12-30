"""Reconcile interrupted async-profiler attempts without starting or stopping a JVM action."""
import json
import os
import socket
import uuid

from backend.core.profiler import profiler_state

# A restarted interpreter must never treat its own active work as abandoned.
_PROCESS = uuid.uuid4().hex
_ACTIONS = ("sampling_reserved", "sampling_verified", "sampling_interrupted", "sampling_unresolved")
_LATEST = """SELECT id, action, details FROM audit_logs
             WHERE resource_type='profiler_task' AND resource_id=?
               AND action IN (?,?,?,?) ORDER BY id DESC LIMIT 1"""


def _target(task):
    return [task.get(k) for k in ("cluster_name", "namespace", "pod_name", "connection_id",
                                  "user_id", "run_id", "mode")]


def _pid_exited(pid):
    """Only a positive observation of exit permits automatic recovery."""
    if type(pid) is not int or not 0 < pid < 2**31:
        return False
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes

        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.OpenProcess.restype = wintypes.HANDLE
        handle = kernel.OpenProcess(0x00100000, False, pid)  # SYNCHRONIZE
        if not handle:
            return ctypes.get_last_error() == 87  # ERROR_INVALID_PARAMETER, PID absent
        try:
            return kernel.WaitForSingleObject(wintypes.HANDLE(handle), 0) == 0
        finally:
            kernel.CloseHandle(wintypes.HANDLE(handle))
    try:
        os.kill(pid, 0)  # POSIX existence check, no signal sent
    except ProcessLookupError:
        return True
    except OSError:
        pass
    return False


def _attempt_values(task, identity=None, *, unresolved=False):
    """A reservation supersedes any older verification, including retries of the same ID."""
    detail = {"process": _PROCESS, "target": _target(task), "identity": identity}
    if task.get("_prepare") and not identity and not unresolved:
        detail.update(dispatch="guarded-v1", host=socket.gethostname(), pid=os.getpid())
    action = "sampling_verified" if identity else "sampling_reserved"
    return {
        "action": "sampling_unresolved" if unresolved else action,
        "resource_type": "profiler_task", "resource_id": task["id"],
        "user_id": task.get("user_id"), "details": json.dumps(detail),
    }


def record_attempt(database, task, identity=None, *, unresolved=False):
    database.insert("audit_logs", _attempt_values(task, identity, unresolved=unresolved))


def reserve_attempt(database, task, key, now):
    """Claim the Pod and invalidate old receipts in one transaction across processes."""
    with database.connection() as conn:
        conn.execute("BEGIN IMMEDIATE")
        current = conn.execute("SELECT * FROM profiler_tasks WHERE id=?", (task["id"],)).fetchone()
        if not current or dict(current) != task:
            return "sampling_target_changed"
        if conn.execute(
            """SELECT 1 FROM profiler_tasks WHERE cluster_name=? AND namespace=? AND pod_name=?
               AND status IN ('running','starting') LIMIT 1""", key,
        ).fetchone():
            return "sampling_recovery_required"
        # Persist resolved fields even for older rows missing part of the Pod key.
        task.update(zip(("cluster_name", "namespace", "pod_name"), key))
        message = "Thread dump started" if task.get("mode") == "threaddump" else "CPU profiler sampling started"
        task["_prepare"] = task.get("mode") in ("cpu", "profiler")
        if task["_prepare"]:
            message = "正在准备采样，尚未提交启动命令"
        audit = conn.execute(
            """INSERT INTO audit_logs(action,resource_type,resource_id,user_id,details)
               VALUES (:action,:resource_type,:resource_id,:user_id,:details)""", _attempt_values(task),
        )
        if audit.rowcount != 1:
            raise RuntimeError("sampling_reservation_audit_failed")
        task["_reservation"] = audit.lastrowid
        changed = conn.execute(
            """UPDATE profiler_tasks SET status=?,progress=0,message=?,updated_at=?,
               cluster_name=?,namespace=?,pod_name=? WHERE id=?""",
            ("starting" if task["_prepare"] else "running", message, now, *key, task["id"]),
        )
        if changed.rowcount != 1:
            raise RuntimeError("sampling_reservation_failed")
    return None


def _preparation(conn, task):
    row = conn.execute(_LATEST, (task["id"], *_ACTIONS)).fetchone()
    if row and row["action"] == "sampling_reserved":
        try:
            detail = json.loads(row["details"])
            if (isinstance(detail, dict) and detail.get("dispatch") == "guarded-v1"
                    and detail.get("target") == _target(task) and detail.get("host") == socket.gethostname()
                    and isinstance(detail.get("process"), str) and detail["process"]):
                return row["id"], detail
        except (ValueError, TypeError):
            pass
    return None, {}


def leave_preparation(database, task, status, message):
    """Only the reserving worker may submit or finish this preparation."""
    with database.connection() as conn:
        conn.execute("BEGIN IMMEDIATE")
        current = conn.execute("SELECT * FROM profiler_tasks WHERE id=?", (task["id"],)).fetchone()
        reservation, detail = _preparation(conn, task)
        if (not current or current["status"] != "starting" or _target(dict(current)) != _target(task)
                or reservation != task["_reservation"] or detail.get("process") != _PROCESS
                or detail.get("pid") != os.getpid()):
            return False
        changed = conn.execute(
            """UPDATE profiler_tasks SET status=?,message=?,updated_at=datetime('now','localtime')
               WHERE id=? AND status='starting'""", (status, message, task["id"]),
        )
        if changed.rowcount != 1:
            raise RuntimeError("sampling_transition_failed")
    task["_prepare"] = False
    return True


def authorize_dispatch(database, task):
    """Commit before sending start. A crash immediately after commit must retain the slot."""
    if not leave_preparation(database, task, "running", "正在提交采样启动命令"):
        raise RuntimeError("sampling_reservation_changed")


def recover_unsubmitted(database):
    """Fail only fenced CPU preparations whose original service process has exited."""
    candidates = database.fetch_all(
        "SELECT id FROM profiler_tasks WHERE status='starting' AND mode IN ('cpu','profiler')"
    )
    recovered = 0
    for candidate in candidates:
        with database.connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT * FROM profiler_tasks WHERE id=? AND status='starting'",
                               (candidate["id"],)).fetchone()
            if not row:
                continue
            task = dict(row)
            reservation, detail = _preparation(conn, task)
            if not reservation or detail["process"] == _PROCESS or not _pid_exited(detail.get("pid")):
                continue
            changed = conn.execute(
                """UPDATE profiler_tasks SET status='failed',output_path=NULL,
                   message='服务在采样启动命令提交前退出，未执行采样', updated_at=datetime('now','localtime')
                   WHERE id=? AND status='starting'""", (task["id"],),
            )
            audit = conn.execute(
                """INSERT INTO audit_logs(user_id,action,resource_type,resource_id,details)
                   VALUES (?, 'sampling_not_submitted','profiler_task',?,?)""",
                (task["user_id"], task["id"], json.dumps({"reservation": reservation})),
            )
            if changed.rowcount != 1 or audit.rowcount != 1:
                raise RuntimeError("sampling_preparation_recovery_failed")
            recovered += 1
    return recovered


def interrupted_attempt(database, task):
    if task["status"] != "running" or task.get("mode") not in ("cpu", "profiler"):
        return None
    row = database.fetch_one(_LATEST, (task["id"], *_ACTIONS))
    if not row or row["action"] not in ("sampling_verified", "sampling_unresolved"):
        return None
    try:
        detail = json.loads(row["details"])
        if (detail.get("process") and (detail["process"] != _PROCESS or row["action"] == "sampling_unresolved")
                and detail["target"] == _target(task) and detail["identity"]):
            return row["id"], detail["identity"]
    except (KeyError, AttributeError, TypeError, ValueError):
        pass
    return None


def inspect_remote(task, connection, identity):
    if not connection or any(getattr(connection.target, k, None) != task.get(k)
                             for k in ("cluster_name", "namespace", "pod_name")):
        return "target_changed"
    try:
        with connection.verified_profiler_client(identity) as client:
            if not client:
                return "identity_unverified"
            return profiler_state(client.exec_once("profiler status", timeout_ms=5000))
    except Exception:
        return "unknown"


_ADMIN = "SELECT 1 FROM users WHERE id=? AND role='admin' AND status='active'"
_INSPECTION = """SELECT 1 FROM audit_logs AS receipt WHERE id=? AND action='sampling_inspected'
                 AND NOT EXISTS (
                     SELECT 1 FROM audit_logs blocked
                     WHERE blocked.id > receipt.id AND blocked.action='sampling_probe_blocked'
                       AND blocked.resource_type='profiler_task' AND blocked.resource_id=receipt.resource_id)
                 AND user_id=? AND resource_type='profiler_task' AND resource_id=? AND details=?
                 AND timestamp BETWEEN datetime('now','-5 minutes') AND CURRENT_TIMESTAMP"""


def _probe_details(attempt_id, state):
    return json.dumps({"attempt": attempt_id, "remote": state})


def _inspection_key(receipt, actor, task, attempt_id):
    return receipt, actor, task["id"], _probe_details(attempt_id, "idle")


def can_inspect(database, actor):
    return bool(database.fetch_one(_ADMIN, (actor,)))


def valid_inspection(database, receipt, actor, task, attempt_id):
    return (type(receipt) is int and 0 < receipt < 2**63
            and bool(database.fetch_one(_INSPECTION, _inspection_key(receipt, actor, task, attempt_id))))


def _current(conn, task, attempt_id, actor):
    row = conn.execute(_LATEST, (task["id"], *_ACTIONS)).fetchone()
    fresh = conn.execute("SELECT * FROM profiler_tasks WHERE id=?", (task["id"],)).fetchone()
    return (row and row["id"] == attempt_id and fresh and fresh["status"] == "running"
            and _target(dict(fresh)) == _target(task) and conn.execute(_ADMIN, (actor,)).fetchone())


_PROBE_MESSAGES = {
    "running": "核实时原 JVM 仍在采样。请联系负责人确认采样归属，结束后重新核实。",
    "target_changed": "请连接原 Pod 和 JVM 后再核实",
    "identity_unverified": "Pod 或 JVM 身份无法核实，请检查原连接",
    "unknown": "无法确认采样停止，保留占用",
    "idle": "核实时原 JVM 已空闲，等待管理员确认标记失败",
}


def record_inspection(database, task, attempt_id, actor, state):
    """Record observations atomically. A non-idle result invalidates prior idle receipts."""
    if state not in _PROBE_MESSAGES:
        state = "unknown"
    message = _PROBE_MESSAGES[state]
    with database.connection() as conn:
        conn.execute("BEGIN IMMEDIATE")
        if not _current(conn, task, attempt_id, actor):
            return None
        conn.execute(
            "UPDATE profiler_tasks SET message=?,updated_at=datetime('now','localtime') WHERE id=?",
            (message, task["id"]),
        )
        action = "sampling_inspected" if state == "idle" else "sampling_probe_blocked"
        receipt = conn.execute(
            """INSERT INTO audit_logs(user_id,action,resource_type,resource_id,details)
               VALUES (?, ?, 'profiler_task',?,?)""",
            (actor, action, task["id"], _probe_details(attempt_id, state)),
        ).lastrowid
        return {"message": message, "receipt": receipt if state == "idle" else None}


def close_interrupted(database, task, attempt_id, receipt, actor):
    """Commit the failure and its audit together. Never promote a partial artifact."""
    with database.connection() as conn:
        conn.execute("BEGIN IMMEDIATE")
        if not _current(conn, task, attempt_id, actor):
            return False
        if not conn.execute(_INSPECTION, _inspection_key(receipt, actor, task, attempt_id)).fetchone():
            return False
        changed = conn.execute(
            """UPDATE profiler_tasks SET status='failed', output_path=NULL,
               message='采样中断，已核实原 JVM 采样停止，未发布结果', updated_at=datetime('now','localtime')
               WHERE id=? AND status='running'""", (task["id"],)
        )
        if changed.rowcount != 1:
            return False
        conn.execute(
            """INSERT INTO audit_logs(user_id,action,resource_type,resource_id,details)
               VALUES (?, 'sampling_interrupted','profiler_task',?,?)""",
            (actor, task["id"], json.dumps({"attempt": attempt_id, "receipt": receipt, "remote": "idle"})),
        )
        return True
