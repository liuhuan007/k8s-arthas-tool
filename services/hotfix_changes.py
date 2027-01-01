"""Review journal for JVM backups. No entry here authorizes a redefine."""
import json

from services.hotfix_structure import compare_classes


DECISIONS = {
    "submit": "submitted", "approve": "approved", "reject": "rejected", "withdraw": "withdrawn",
    "verify": "verified", "regression": "regressed", "request_rollback": "rollback_requested",
    "approve_rollback": "rollback_approved", "reject_rollback": "rollback_rejected",
    "verify_rollback": "rollback_verified", "rollback_issue": "rollback_issue",
}
OWN_ACTIONS = {
    "saved": ["submit"], "submitted": ["withdraw"], "executing": ["sync"],
    "applied": ["verify", "regression"], "regressed": ["request_rollback"],
    "verified": ["request_rollback"], "rollback_rejected": ["request_rollback"],
    "rolling_back": ["sync"], "rolled_back": ["verify_rollback", "rollback_issue"],
}
REVIEW_ACTIONS = {"submitted": ["approve", "reject"], "rollback_requested": ["approve_rollback", "reject_rollback"]}


def available_actions(status, owner, actor, admin):
    if actor == owner:
        return OWN_ACTIONS.get(status, [])
    return REVIEW_ACTIONS.get(status, []) if admin else []


def _record(row):
    details = json.loads(row["details"])
    return dict(backup_id=row["resource_id"], owner=row["user_id"], created_at=row["timestamp"],
                receipt=details, status="saved")


def _apply(item, row):
    data = json.loads(row["details"])
    item["status"] = row["action"].removeprefix("hotfix_change_")
    item.setdefault("timeline", []).append(dict(status=item["status"], actor=row["user_id"], at=row["timestamp"],
                                                comment=data.get("comment", ""), run_id=data.get("run_id", "")))
    if item["status"] in ("executing", "rolling_back"):
        item["dispatch"] = data
    elif item["status"] in ("applied", "rolled_back"):
        item["run_id"] = data["run_id"]
    elif item["status"] == "submitted":
        item.update(reason=data["reason"], verification=data["verification"], submitted_at=row["timestamp"])
    elif item["status"] in ("approved", "rejected", "withdrawn"):
        item.update(comment=data["comment"], reviewer=row["user_id"], reviewed_at=row["timestamp"])


def changes(database, key, actor, admin, backup_id=None):
    query = """SELECT resource_id, user_id, timestamp, details FROM audit_logs
               WHERE resource_type='hotfix' AND action='hotfix_backup_saved' AND user_id IS NOT NULL
               AND json_extract(CASE WHEN json_valid(details) THEN details END,'$.connection_id')=?"""
    params = [key]
    if backup_id:
        query += " AND resource_id=?"
        params.append(backup_id)
    if not admin:
        query += " AND user_id=?"
        params.append(actor)
    with database.connection() as conn:
        conn.execute("BEGIN")
        records = {row["resource_id"]: _record(row) for row in
                   conn.execute(query + " ORDER BY id DESC LIMIT 30", params)}
        if records:
            slots = ",".join("?" for _ in records)
            for row in conn.execute(
                f"""SELECT * FROM audit_logs WHERE resource_type='hotfix_change'
                    AND resource_id IN ({slots}) ORDER BY id""", tuple(records)
            ):
                _apply(records[row["resource_id"]], row)
            if not backup_id:
                for item in records.values():
                    if item["status"] in ("executing", "rolling_back"):
                        item["execution"] = _execution_report(conn, item)
                _mark_viewable_runs(conn, records.values(), actor)
    return list(records.values())


def _mark_viewable_runs(conn, items, actor):
    """Mirror the task detail endpoint's active-log and owner restrictions in one query."""
    entries = [entry for item in items if item["owner"] == actor
               for entry in (*item.get("timeline", ()), item.get("execution", {})) if entry.get("run_id")]
    ids = {entry["run_id"] for entry in entries}
    if not ids:
        return
    slots = ",".join("?" for _ in ids)
    visible = {row[0] for row in conn.execute(
        f"SELECT id FROM task_logs WHERE user_id=? AND id IN ({slots})", (actor, *ids))}
    for entry in entries:
        entry["can_view_run"] = entry["run_id"] in visible


def public_change(record, actor, admin):
    receipt = record["receipt"]
    return dict(**{k: v for k, v in record.items() if k not in ("receipt", "dispatch")},
                can_confirm=actor == record["owner"] and record["status"] in ("approved", "rollback_approved"),
                can_restore=actor == record["owner"], actions=available_actions(record["status"], record["owner"], actor, admin),
                name=receipt["name"], loader=receipt["loader"], identity=receipt["identity"],
                candidate_sha256=receipt["candidate_sha256"], original_sha256=receipt["original"]["artifact_sha256"])


def recheck(record, service, conn):
    """Reconstruct both managed paths from the server receipt, never from reviewer input."""
    receipt = record["receipt"]
    key, identity = receipt["connection_id"], receipt["identity"]
    current = conn.profiler_identity()
    if not identity or not current:
        raise ValueError("缺少 JVM 实例标识，请重新连接并备份")
    for key_name, label in (("pod_uid", "Pod UID"), ("container", "容器"), ("pid", "PID"),
                            ("start_ticks", "进程启动时刻")):
        if not identity.get(key_name) or current.get(key_name) != identity[key_name]:
            raise ValueError(f"JVM 的{label}已变化或缺失，请重新备份")
    if not conn.matches_profiler_identity(identity):
        raise ValueError("无法确认原 JVM 仍在运行，请重新连接并备份")
    path = (service.output_base / receipt["candidate_id"]).as_posix()
    candidate, _ = service.prepare_class_artifact(path, key, receipt["candidate_id"], receipt["candidate_sha256"])
    original, _ = service.prepare_class_artifact(connection_id=key, **receipt["original"])
    if not candidate or not original:
        raise ValueError("候选或备份文件已变化，请重新准备")
    shape = compare_classes(candidate, original)
    if shape["status"] != "declarations_match" or shape["name"] != receipt["name"]:
        raise ValueError("类声明不匹配或无需变更，请重新核对")
    if (service.unique_loader(conn.http_client, shape["name"]) != receipt["loader"]
            or not conn.matches_profiler_identity(identity)):
        raise ValueError("类加载器或 JVM 已变化，请重新备份")
    return dict(class_file_path=path, artifact_sha256=candidate.sha256, original=receipt["original"],
                structure=shape)


def _execution_report(conn, record):
    """Inspect all attempts, including conflicting failures, in the caller's snapshot."""
    dispatch = record["dispatch"]
    sid, aid = dispatch["session_id"], dispatch["action_id"]
    args = (record["owner"], sid, aid)
    runs = conn.execute("""
        SELECT id,plan_step_id,status,execution_mode,target_json,params_json,result_json,exit_code,finished_at
        FROM task_logs WHERE user_id=? AND session_id=? AND action_id=?
        UNION ALL
        SELECT id,plan_step_id,status,execution_mode,target_json,params_json,result_json,exit_code,finished_at
        FROM task_logs_archive WHERE user_id=? AND session_id=? AND action_id=? LIMIT 2""", args + args).fetchall()
    evidence = conn.execute("""
        SELECT e.status,e.run_id,e.plan_step_id,e.payload_json FROM agent_events e
        JOIN agent_sessions s ON s.id=e.session_id
        WHERE s.user_id=? AND e.session_id=? AND e.action_id=? AND e.event_type='evidence'
          AND e.sequence_no>? LIMIT 2""", (*args, dispatch["after_sequence"])).fetchall()

    def report(code, message):
        return dict(session_id=sid, action_id=aid, run_id=runs[0]["id"] if len(runs) == 1 else "",
                    code=code, message=message)

    if len(runs) > 1 or len(evidence) > 1:
        return report("ambiguous", "同一动作存在多条任务或证据，请人工核查，勿重复执行")
    if not runs:
        return report("missing_task", "未找到任务，请按会话和动作核查执行日志，勿重复执行")
    run = runs[0]
    if run["status"] in ("pending", "running", "queued"):
        return report("running", "任务尚未结束，请稍后刷新，勿重复执行")
    if run["status"] in ("failed", "cancelled", "canceled", "timeout", "error", "timed_out"):
        return report("failed", "任务未成功，JVM 是否发生变化仍需人工核实，勿重复执行")
    if not evidence:
        return report("missing_evidence", "缺少执行申请后的诊断证据，请核对任务与会话，勿重复执行")
    try:
        _validate_run(run, evidence[0], dispatch)
    except (ValueError, TypeError):
        return report("inconsistent", "任务、目标、工件或诊断证据不一致，请人工核实，勿重复执行")
    return report("ready", "任务与诊断证据一致，核对执行结果后请按计划复测")


def _validate_run(run, evidence, dispatch):
    if (run["execution_mode"] != "agent" or run["plan_step_id"] != dispatch["plan_step_id"]
            or evidence["status"] != "completed" or evidence["run_id"] != run["id"]
            or evidence["plan_step_id"] != dispatch["plan_step_id"]):
        raise ValueError("动作与完成证据不匹配")
    event = json.loads(evidence["payload_json"])
    result = json.loads(run["result_json"])
    params = json.loads(run["params_json"])
    target = json.loads(run["target_json"])
    if not all(isinstance(obj, dict) for obj in (event, result, params, target)):
        raise ValueError("运行证据格式异常")
    context = params.get("agent_context")
    tools = params.get("tool_params")
    success = ("success", "succeeded", "completed")
    if (run["status"] not in success or not run["finished_at"] or run["exit_code"] not in (0, None)
            or result.get("status") not in success or event.get("status") not in success
            or event.get("run_id") != run["id"] or event.get("plan_id") != dispatch["plan_id"]
            or not isinstance(context, dict) or not isinstance(tools, dict)
            or any(context.get(k) != dispatch[k] for k in ("session_id", "action_id", "plan_step_id", "plan_id"))
            or any(tools.get(k) != dispatch[k] for k in ("artifact_id", "artifact_sha256"))
            or any(target.get(k) != v for k, v in dispatch["target"].items())):
        raise ValueError("任务、工件或目标证据不一致，不能确认执行成功")


def append_decision(database, record, actor, action, details, client):
    """Serialize decisions after remote checks. No network I/O under the write lock."""
    key = record["backup_id"]
    with database.connection() as conn:
        conn.execute("BEGIN IMMEDIATE")
        user = conn.execute("SELECT role FROM users WHERE id=? AND status='active'", (actor,)).fetchone()
        backup = conn.execute("""SELECT * FROM audit_logs WHERE resource_id=? AND resource_type='hotfix'
                                 AND action='hotfix_backup_saved' ORDER BY id DESC LIMIT 1""", (key,)).fetchone()
        if not user or not backup or backup["user_id"] != record["owner"] or json.loads(backup["details"]) != record["receipt"]:
            raise PermissionError("账号或备份记录已变化")
        previous = conn.execute("""SELECT action FROM audit_logs WHERE resource_type='hotfix_change'
                                   AND resource_id=? ORDER BY id DESC LIMIT 1""", (key,)).fetchone()
        status = previous[0].removeprefix("hotfix_change_") if previous else "saved"
        if status != record["status"]:
            raise ValueError("变更单已更新，请刷新后重试")
        if action == "_dispatch":
            if actor != record["owner"] or status not in ("approved", "rollback_approved"):
                raise PermissionError("变更单未通过独立审核")
            details["after_sequence"] = conn.execute(
                "SELECT COALESCE(MAX(sequence_no), 0) FROM agent_events WHERE session_id=?",
                (details["session_id"],)).fetchone()[0]
            result = "executing" if status == "approved" else "rolling_back"
        elif action not in available_actions(status, record["owner"], actor, user["role"] == "admin"):
            raise PermissionError("当前账号不能执行此审核操作")
        elif action == "sync":
            report = _execution_report(conn, record)
            if report["code"] != "ready":
                raise ValueError(report["message"])
            details = {"run_id": report["run_id"]}
            result = "applied" if status == "executing" else "rolled_back"
        else:
            result = DECISIONS[action]
        conn.execute("""INSERT INTO audit_logs(user_id, action, resource_type, resource_id, details, ip_address, user_agent)
                        VALUES (?, ?, 'hotfix_change', ?, ?, ?, ?)""",
                     (actor, "hotfix_change_" + result, key, json.dumps(details, ensure_ascii=False),
                      client["ip_address"], client["user_agent"]))
    receipt = {"status": result}
    if action == "sync":
        receipt["run_id"] = details["run_id"]
    return receipt
