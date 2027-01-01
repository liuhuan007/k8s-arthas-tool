#!/usr/bin/env python3
"""热更新 API — jad → 编辑/上传 → mc → redefine → 验证"""
import json
import uuid
import logging
import re
from collections.abc import Mapping
from flask import Blueprint, request, jsonify
from flask_login import login_required, current_user

from models.db import db
from services import hotfix_changes, hotfix_execution
from services.hotfix_service import HotfixService
from services.hotfix_structure import compare_classes
from services.audit_service import AuditService
from services.authorization_service import AuthorizationService
from backend.core.connection import ArthasConnection

log = logging.getLogger(__name__)

hotfix_bp = Blueprint('hotfix', __name__, url_prefix='/api/hotfix')

# 全局服务实例
_hotfix_service = HotfixService()


def _preparation_connection(conn_id):
    """Use the selected live connection only. A stale draft must never attach a new JVM."""
    from backend.app_context import get_connection_entry
    from services.authorization_service import AuthorizationService

    if not HotfixService._validate_connection_id(conn_id):
        return None, "连接标识无效"
    entry = get_connection_entry(conn_id) or {}
    conn = entry.get("conn")
    target = getattr(conn, "target", None)
    if not target or not getattr(conn, "http_client", None):
        return None, "当前 Arthas 连接已失效，请重新选择目标"
    if not current_user.is_admin and (
        entry.get("owner_user_id") != current_user.id
        or not AuthorizationService.can_access_cluster(current_user, target.cluster_name)
        or not AuthorizationService.can_access_namespace(current_user, target.cluster_name, target.namespace)
    ):
        return None, "当前连接或命名空间未授权"
    return conn, None


def _get_connection(conn_id: str):
    """从全局连接池获取连接,支持自动重建"""
    try:
        from backend.app_context import (
            connections,
            connections_lock,
            ensure_connection,
            get_connection_entry,
            unregister_connection,
        )
    except ImportError:
        return None, "服务未初始化"
    
    # ✅ 第一步: 尝试从内存获取
    with connections_lock:
        available = list(connections.keys())
    log.info(f"[_get_connection] 查找 conn_id={conn_id}, 可用连接: {available}")

    entry = get_connection_entry(conn_id)
    if entry:
        log.info(f"[_get_connection] 内存中找到连接, owner_user_id={entry.get('owner_user_id')}, current_user.id={current_user.id}")

        # 检查权限
        if entry.get('owner_user_id') != current_user.id and not current_user.is_admin:
            log.warning(f"[权限拒绝] conn_id={conn_id}, owner_user_id={entry.get('owner_user_id')}, current_user.id={current_user.id}")
            return None, "无权操作此连接"

        conn = entry.get('conn')
        if not conn:
            return None, "连接对象为空"

        # ✅ 关键修复: 验证 Arthas 连接是否完整
        if not hasattr(conn, 'http_client') or conn.http_client is None:
            log.warning(f"[_get_connection] 连接不完整, http_client=None, 删除并重建 conn_id={conn_id}")
            unregister_connection(conn_id)
        else:
            return conn, None
    
    # ✅ 第二步: 内存中不存在,尝试自动重建
    log.info(f"[_get_connection] 内存中未找到,尝试自动重建 conn_id={conn_id}")
    
    # 从 conn_id 解析连接信息
    parts = conn_id.split('/')
    if len(parts) < 3:
        return None, f"连接不存在 (conn_id={conn_id})"
    
    cluster_name = parts[0]
    namespace = parts[1]
    pod_name = parts[2]
    
    # 调用 ensure_connection 自动重建
    d = {
        'cluster_name': cluster_name,
        'namespace': namespace,
        'pod_name': pod_name,
        'container': ''
    }
    
    try:
        conn, err = ensure_connection(conn_id, d)
        if err:
            log.warning(f"[_get_connection] 自动重建失败: {err}")
            return None, f"连接已丢失，请重新建立连接: {err}"
        
        log.info(f"[_get_connection] 自动重建成功 conn_id={conn_id}")
        return conn, None
    except Exception as e:
        log.exception(f"[_get_connection] 自动重建异常: {e}")
        return None, f"连接已丢失，请重新建立连接: {str(e)}"


# ── jad: 一键查看源码 ──────────────────────────────────────────────────────

@hotfix_bp.route('/jad', methods=['POST'])
@login_required
def hotfix_jad():
    """一键查看目标类源码"""
    d = request.json or {}
    conn_id = d.get('connection_id', '')
    class_name = d.get('class_name', '')

    log.info(f"[Hotfix jad] 收到请求: conn_id={conn_id}, class_name={class_name}, user_id={current_user.id}")

    if not conn_id or not class_name:
        return jsonify({"error": "connection_id 和 class_name 为必填项"}), 400

    conn, err = _preparation_connection(conn_id)
    if err:
        log.warning(f"[Hotfix jad] 连接获取失败: {err}")
        return jsonify({"error": err}), 400

    log.info(f"[Hotfix jad] 连接获取成功, 开始执行 jad")

    # 执行 jad
    result = _hotfix_service.execute_jad(
        connection=conn,
        class_name=class_name,
        connection_id=conn_id,
        user_id=current_user.id
    )

    # 记录审计
    if result.get('ok'):
        AuditService.log_event(
            user_id=current_user.id,
            action='hotfix_jad',
            resource_type='hotfix',
            resource_id=conn_id,
            details=f'jad 查看源码: {class_name}'
        )
        return jsonify(result), 200
    else:
        return jsonify(result), 400


# ── upload: 上传文件 ───────────────────────────────────────────────────────

@hotfix_bp.route('/upload', methods=['POST'])
@login_required
def hotfix_upload():
    """上传 .java 或 .class 文件到受控目录"""
    conn_id = request.form.get('connection_id', '')
    
    if not conn_id:
        return jsonify({"error": "connection_id 为必填项"}), 400

    if 'file' not in request.files:
        return jsonify({"error": "未找到上传文件"}), 400

    file = request.files['file']
    if not file or not file.filename:
        return jsonify({"error": "文件名为空"}), 400

    # 验证文件类型
    if not file.filename.endswith(('.java', '.class')):
        return jsonify({"error": "仅支持 .java 或 .class 文件"}), 400

    _, err = _preparation_connection(conn_id)
    if err:
        return jsonify(error=err), 403
    file_content = file.read(HotfixService.MAX_ARTIFACT_BYTES + 1)

    # 上传文件
    result = _hotfix_service.upload_file(
        connection_id=conn_id,
        file_content=file_content,
        filename=file.filename,
        user_id=current_user.id
    )

    # 记录审计
    if result.get('ok'):
        AuditService.log_event(
            user_id=current_user.id,
            action='hotfix_upload',
            resource_type='hotfix',
            resource_id=conn_id,
            details=f'上传文件: {file.filename} (sha256: {result.get("sha256", "")[:16]}...)'
        )
        return jsonify(result), 200
    else:
        return jsonify(result), 400


# ── save-edit: 保存在线编辑内容 ───────────────────────────────────────────

@hotfix_bp.route('/save-edit', methods=['POST'])
@login_required
def hotfix_save_edit():
    """保存在线编辑的 Java 源码到文件"""
    conn_id = request.form.get('connection_id', '')
    file_path = request.form.get('file_path', '')
    content = request.form.get('content', '')

    if not conn_id or not file_path or not content:
        return jsonify({"error": "connection_id, file_path 和 content 为必填项"}), 400

    conn, err = _preparation_connection(conn_id)
    if err:
        return jsonify({"error": err}), 400

    # 保存编辑内容
    result = _hotfix_service.save_edit_content(
        connection=conn,
        file_path=file_path,
        content=content,
        connection_id=conn_id,
        user_id=current_user.id
    )

    # 记录审计
    if result.get('ok'):
        AuditService.log_event(
            user_id=current_user.id,
            action='hotfix_save_edit',
            resource_type='hotfix',
            resource_id=conn_id,
            details=f'保存编辑内容: {file_path} ({len(content)} bytes)'
        )
        return jsonify(result), 200
    else:
        return jsonify(result), 400


# ── compile: mc 编译 ───────────────────────────────────────────────────────

@hotfix_bp.route('/compile', methods=['POST'])
@login_required
def hotfix_compile():
    """对 .java 执行 Arthas mc 编译"""
    d = request.get_json(silent=True)
    if not isinstance(d, dict):
        return jsonify(error="请提供已保存的源码版本"), 400
    conn_id, java_file_path = d.get("connection_id"), d.get("java_file_path")
    source_sha256 = d.get("source_sha256")
    expected_class_name = d.get("expected_class_name")
    if (not all(isinstance(value, str) and value for value in (conn_id, java_file_path, source_sha256))
            or not re.fullmatch("[a-f0-9]{64}", source_sha256)):
        return jsonify(error="请选择并核对已保存的源码路径和 SHA256 摘要"), 400
    if expected_class_name is not None and (not isinstance(expected_class_name, str)
            or not re.fullmatch(r"[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*", expected_class_name)):
        return jsonify(error="请选择完整的顶层类名"), 400

    conn, err = _preparation_connection(conn_id)
    if err:
        return jsonify({"error": err}), 400

    # 执行 mc
    result = _hotfix_service.execute_mc(
        connection=conn,
        java_file_path=java_file_path,
        connection_id=conn_id,
        user_id=current_user.id,
        source_sha256=source_sha256,
        expected_class_name=expected_class_name,
    )

    # 记录审计
    if result.get('ok'):
        AuditService.log_event(
            user_id=current_user.id,
            action='hotfix_compile',
            resource_type='hotfix',
            resource_id=conn_id,
            details=f'mc 编译: {java_file_path}'
        )
        return jsonify(result), 200
    else:
        return jsonify(result), 400


# ── redefine: 热更新 ───────────────────────────────────────────────────────

def _candidate_fields(data):
    return (isinstance(data, dict) and set(data) == {"connection_id", "class_file_path", "artifact_sha256"}
            and all(isinstance(v, str) for v in data.values())
            and re.fullmatch("[a-f0-9]{64}", data["artifact_sha256"]))


@hotfix_bp.route('/backup', methods=['POST'])
@login_required
def hotfix_backup():
    """Export one class derived from a reviewed artifact. Never accept an arbitrary pattern."""
    data = request.get_json(silent=True)
    if not isinstance(data, dict) or data.pop("confirmed", None) is not True:
        return jsonify(error="请先确认备份目标"), 409
    expected = data.pop("identity", None)
    if not _candidate_fields(data) or not isinstance(expected, dict):
        return jsonify(error="候选文件或 JVM 标识不完整"), 400
    key = data["connection_id"]
    conn, error = _preparation_connection(key)
    if error:
        return jsonify(error=error), 403
    identity = conn.profiler_identity()
    if not identity or identity != expected:
        return jsonify(error="确认后 JVM 已变化，请重新检查目标"), 409
    artifact, _ = _hotfix_service.prepare_class_artifact(**data)
    if not artifact:
        return jsonify(error="候选文件已变化，请重新准备"), 409
    action = uuid.uuid4().hex
    try:
        name = compare_classes(artifact)["name"]
        details = dict(identity=identity, connection_id=key, name=name, candidate_id=artifact.artifact_id,
                       candidate_sha256=artifact.sha256)
        AuditService.log_event(current_user.id, "hotfix_backup_requested", "hotfix", action, json.dumps(details))
        content, loader = _hotfix_service.backup_class(conn, identity, name)
        if _preparation_connection(key)[0] is not conn:
            return jsonify(error="连接或授权已变化，未保存备份"), 403
        stored = _hotfix_service.upload_file(key, content, artifact.class_file_path.name, current_user.id)
        if not stored["ok"]:
            return jsonify(error=stored["error"]), 409
        original = dict(class_file_path=stored["file_path"], artifact_sha256=stored["sha256"])
        details.update(original=original, loader=loader, original_id=f'{key}/{stored["timestamp"]}/{artifact.class_file_path.name}')
        AuditService.log_event(current_user.id, "hotfix_backup_saved", "hotfix", action, json.dumps(details))
        response = jsonify(ok=True, backup_id=action, original=original, name=name, loader=loader)
        response.headers["Cache-Control"] = "private, no-store"
        return response
    except ValueError as exc:
        return jsonify(error=str(exc)), 409
    except Exception:
        log.exception("Hotfix backup interrupted: %s", action)
        return jsonify(error="备份未确认，请检查审计记录和临时目录", backup_id=action), 503


def _backup_receipt(backup_id, artifact, original, identity, name):
    row = db.fetch_one(
        """SELECT details FROM audit_logs WHERE user_id=? AND action='hotfix_backup_saved'
           AND resource_type='hotfix' AND resource_id=? ORDER BY id DESC LIMIT 1""",
        (current_user.id, backup_id))
    if not row:
        return None
    try:
        receipt = json.loads(row["details"])
        if (receipt["identity"] == identity and receipt["connection_id"] == artifact.connection_id
                and receipt["candidate_id"] == artifact.artifact_id and receipt["candidate_sha256"] == artifact.sha256
                and receipt["name"] == name and receipt["original"] == original):
            return receipt["loader"]
    except (ValueError, TypeError, KeyError):
        pass
    return None


@hotfix_bp.route('/candidate', methods=['POST'])
@login_required
def hotfix_candidate():
    """Recheck bytes and current target for review. Never execute or grant confirmation."""
    data = request.get_json(silent=True)
    original = data.pop("original", None) if isinstance(data, dict) else None
    backup_id = data.pop("backup_id", None) if isinstance(data, dict) else None
    if backup_id is not None and (not original or not isinstance(backup_id, str)
                                  or not re.fullmatch("[0-9a-f]{32}", backup_id)):
        return jsonify(error="缺少有效的备份凭据"), 400
    if original is not None and (
        not isinstance(original, dict) or set(original) != {"class_file_path", "artifact_sha256"}
        or not all(isinstance(v, str) for v in original.values())
        or not re.fullmatch("[a-f0-9]{64}", original["artifact_sha256"])
    ):
        return jsonify(error="请重新上传原版 class 文件"), 400
    if not _candidate_fields(data):
        return jsonify(error="请提供连接、候选文件和摘要"), 400
    conn, error = _preparation_connection(data["connection_id"])
    if error:
        return jsonify(error=error), 403
    identity = conn.profiler_identity()
    artifact, reason = _hotfix_service.prepare_class_artifact(**data)
    if artifact is None:
        return jsonify(error="候选文件已变化或不可用，请重新编译或上传", reason_code=reason), 409
    baseline = None
    if original is not None:
        baseline, reason = _hotfix_service.prepare_class_artifact(connection_id=data["connection_id"], **original)
        if baseline is None:
            return jsonify(error="原版文件已变化或不可用，请重新上传", reason_code=reason), 409
    try:
        structure = compare_classes(artifact, baseline)
    except ValueError as exc:
        return jsonify(error=f"无法检查类结构 · {exc}"), 422
    if not identity or not conn.matches_profiler_identity(identity):
        return jsonify(error="无法核实原 JVM，请重新连接并核对目标"), 409
    if backup_id:
        loader = _backup_receipt(backup_id, artifact, original, identity, structure["name"])
        if not loader:
            return jsonify(error="备份与当前 JVM、候选文件或账号不匹配，请重新备份"), 409
        try:
            if (_hotfix_service.unique_loader(conn.http_client, structure["name"]) != loader
                    or not conn.matches_profiler_identity(identity)):
                return jsonify(error="备份后的 JVM 或类加载器已变化，请重新备份"), 409
        except Exception:
            return jsonify(error="无法复核备份对应的类加载器"), 409
        structure.update(backup_id=backup_id, loader=loader)
    if _preparation_connection(data["connection_id"])[0] is not conn:
        return jsonify(error="连接或授权已变化，请重新核对目标"), 403
    result = jsonify(ok=True, identity=identity, structure=structure, artifact_id=artifact.artifact_id,
                     artifact_sha256=artifact.sha256,
                     class_file_path=data["class_file_path"], connection_id=artifact.connection_id,
                     pid=identity["pid"], container=identity["container"],
                     status="blocked" if structure["status"] == "blocked" else "review_only")
    result.headers["Cache-Control"] = "private, no-store"
    return result


@hotfix_bp.route('/changes', methods=['GET', 'POST'])
@login_required
def hotfix_changes_api():
    data = request.args if request.method == "GET" else request.get_json(silent=True)
    if not isinstance(data, Mapping) or not isinstance(data.get("connection_id"), str):
        return jsonify(error="请指定当前连接"), 400
    key = data["connection_id"]
    conn, error = _preparation_connection(key)
    if error:
        return jsonify(error=error), 403
    actor, admin = current_user.id, current_user.is_admin
    if request.method == "GET":
        records = hotfix_changes.changes(db, key, actor, admin)
        response = jsonify(ok=True, changes=[hotfix_changes.public_change(row, actor, admin) for row in records])
    else:
        reference, action = data.get("backup_id"), data.get("action")
        if (not isinstance(reference, str) or not re.fullmatch("[0-9a-f]{32}", reference)
                or not isinstance(action, str) or action not in (*hotfix_changes.DECISIONS, "restore", "sync")):
            return jsonify(error="无效的变更单或操作"), 400
        fields = ("reason", "verification") if action == "submit" else (() if action in ("restore", "sync") else ("comment",))
        if set(data) != {"connection_id", "backup_id", "action", *fields} or any(
            not isinstance(data[field], str) or not 1 <= len(data[field].strip()) <= 500 for field in fields
        ):
            return jsonify(error="请填写完整信息，每项最多 500 字，不接受额外参数"), 400
        rows = hotfix_changes.changes(db, key, actor, admin, reference)
        if not rows:
            return jsonify(error="变更单不存在或无权访问"), 404
        record = rows[0]
        if action == "restore":
            if record["owner"] != actor:
                return jsonify(error="仅备份人可以恢复候选"), 403
        elif action not in hotfix_changes.available_actions(record["status"], record["owner"], actor, admin):
            return jsonify(error="状态或权限不允许此次操作"), 409
        try:
            if action in ("submit", "approve", "restore", "verify", "verify_rollback", "approve_rollback"):
                verified = hotfix_changes.recheck(record, _hotfix_service, conn)
            if _preparation_connection(key)[0] is not conn:
                return jsonify(error="连接或权限已变化"), 403
            if action == "restore":
                response = jsonify(ok=True, **verified, backup_id=reference, status=record["status"])
            else:
                receipt = hotfix_changes.append_decision(
                    db, record, actor, action, {k: data[k].strip() for k in fields}, AuditService._get_client_info())
                response = jsonify(ok=True, backup_id=reference, **receipt)
        except PermissionError as exc:
            return jsonify(error=str(exc)), 403
        except ValueError as exc:
            return jsonify(error=str(exc)), 409
        except Exception:
            log.exception("Hotfix review interrupted: %s", reference)
            return jsonify(error="变更单操作未确认，请刷新核实"), 503
    response.headers["Cache-Control"] = "private, no-store"
    return response


def _approved_hotfix(store, record, conn):
    from api import agent as agent_api

    return hotfix_execution.ApprovedHotfix(
        store, record, _hotfix_service, conn,
        lambda: _preparation_connection(record["receipt"]["connection_id"])[0] is conn,
        agent_api.get_default_capability_registry(), agent_api._agent_scope_resolver(),
    )


@hotfix_bp.route('/prepare', methods=['POST'])
@login_required
def hotfix_prepare():
    """Build a fixed pending action from an independently approved change only."""
    from api import agent as agent_api

    data = request.get_json(silent=True)
    if (not isinstance(data, dict) or set(data) != {"connection_id", "backup_id"}
            or not isinstance(data["backup_id"], str) or not re.fullmatch("[0-9a-f]{32}", data["backup_id"])):
        return jsonify(error="请指定连接与已审核变更单"), 400
    key, reference, actor = data["connection_id"], data["backup_id"], current_user.id
    conn, error = _preparation_connection(key)
    if error:
        return jsonify(error=error), 403
    store = agent_api.get_agent_session_store(database=agent_api.db)
    records = hotfix_changes.changes(getattr(store, "_db", agent_api.db), key, actor, False, reference)
    if not records or records[0]["status"] not in ("approved", "rollback_approved"):
        return jsonify(error="仅已通过独立审核的变更单可准备执行"), 409
    try:
        prepared = _approved_hotfix(store, records[0], conn).prepare()
    except PermissionError as exc:
        return jsonify(error=str(exc)), 403
    except ValueError as exc:
        return jsonify(error=str(exc)), 409
    result = jsonify(ok=True, **prepared)
    result.headers["Cache-Control"] = "private, no-store"
    return result


@hotfix_bp.route('/pending', methods=['POST'])
@login_required
def hotfix_pending():
    """Resolve an existing high-risk action without creating, confirming or replaying one."""
    from api import agent as agent_api

    data = request.get_json(silent=True)
    if (not isinstance(data, dict) or set(data) != {"connection_id", "backup_id"}
            or not isinstance(data["backup_id"], str) or not re.fullmatch("[0-9a-f]{32}", data["backup_id"])):
        return jsonify(error="请指定连接与变更单"), 400
    key, reference, actor = data["connection_id"], data["backup_id"], current_user.id
    conn, error = _preparation_connection(key)
    if error:
        return jsonify(error=error), 403
    store = agent_api.get_agent_session_store(database=agent_api.db)
    database = getattr(store, "_db", agent_api.db)
    rows = hotfix_changes.changes(database, key, actor, False, reference)
    if not rows or rows[0]["status"] not in ("approved", "rollback_approved"):
        return jsonify(error="当前变更单不可执行"), 409
    record = rows[0]
    receipt = record["receipt"]
    rollback = record["status"] == "rollback_approved"
    expected = receipt["original"]["artifact_sha256"] if rollback else receipt["candidate_sha256"]
    events = database.fetch_all(
        """SELECT e.session_id, e.action_id, MAX(e.rowid) AS seq FROM agent_events e
           JOIN agent_sessions s ON e.session_id=s.id WHERE s.user_id=? AND s.closed_at IS NULL
           AND e.event_type='need_confirmation' AND e.plan_step_id='hotfix.redefine'
           GROUP BY e.session_id,e.action_id ORDER BY seq DESC LIMIT 50""", (actor,))
    executor = agent_api._task8_action_executor(store)
    matches = []
    for item in events:
        sid, aid = item["session_id"], item["action_id"]
        session = store.get_session(sid, user_id=actor)
        scope = (session or {}).get("scope") or {}
        if ("/".join(str(scope.get(k) or "") for k in ("cluster_name", "namespace", "pod_name")) != key
                or scope.get("container_name") != receipt["identity"]["container"]
                or not executor.has_pending_confirmation(sid, aid, actor)):
            continue
        plan, _ = executor._latest_plan(executor._events(sid, actor), sid)
        step = next((s for s in plan.steps if s.action_id == aid), None)
        if (not step or step.plan_step_id != "hotfix.redefine" or step.risk_level != "high"
                or not step.requires_confirmation or step.params.get("artifact_sha256") != expected):
            continue
        ref = step.params.get("class_file_path")
        path, _ = _hotfix_service.validate_class_artifact(ref, key)
        if not path:
            continue
        artifact_id = path.relative_to(_hotfix_service.output_base.absolute()).as_posix()
        if step.params.get("artifact_id") != artifact_id:
            continue
        if rollback:
            if path != _hotfix_service._absolute_path(receipt["original"]["class_file_path"]):
                continue
        elif artifact_id != receipt["candidate_id"]:
            continue
        matches.append(dict(session_id=sid, action_id=aid, class_file_path=ref))
    if len(matches) != 1:
        message = "存在多条匹配动作，请在诊断工作台核对" if matches else "尚无匹配的待确认动作，请先完成诊断评估"
        return jsonify(error=message), 409
    try:
        hotfix_changes.recheck(record, _hotfix_service, conn)
    except ValueError as exc:
        return jsonify(error=str(exc)), 409
    if _preparation_connection(key)[0] is not conn:
        return jsonify(error="连接或授权已变化"), 403
    response = jsonify(ok=True, rollback=rollback, sha256=expected, backup_id=reference, **matches[0])
    response.headers["Cache-Control"] = "private, no-store"
    return response


@hotfix_bp.route('/redefine', methods=['POST'])
@login_required
def hotfix_redefine():
    """通过持久化诊断动作执行热更新，禁止直连 Arthas 旁路。"""
    d = request.get_json(silent=True)
    if not isinstance(d, dict):
        return jsonify({"success": False, "reason_code": "invalid_request"}), 400

    allowed_fields = {
        "connection_id",
        "class_file_path",
        "class_file",
        "backup_id",
        "session_id",
        "action_id",
        "confirmed",
    }
    if set(d) - allowed_fields:
        return jsonify({
            "success": False,
            "reason_code": "persisted_action_required",
            "message": "hotfix redefine accepts only a persisted action reference and confirmation",
        }), 400

    conn_id = d.get("connection_id", "")
    class_file_path = d.get("class_file_path", "") or d.get("class_file", "")
    session_id = d.get("session_id", "")
    action_id = d.get("action_id", "")
    confirmed = d.get("confirmed", False)
    if (
        not all(isinstance(value, str) and value.strip() for value in (
            conn_id, class_file_path, session_id, action_id,
        ))
        or type(confirmed) is not bool
    ):
        return jsonify({
            "success": False,
            "reason_code": "confirmation_required",
            "message": "a persisted action reference and explicit confirmation are required",
        }), 409

    if confirmed is not True:
        return jsonify({
            "success": False,
            "reason_code": "confirmation_required",
            "message": "explicit confirmation for the persisted hotfix action is required",
        }), 409

    from api import agent as agent_api

    store = agent_api.get_agent_session_store(database=agent_api.db)
    session = store.get_session(session_id.strip(), user_id=current_user.id)
    if not session:
        return jsonify({"success": False, "reason_code": "session_not_found"}), 404
    scope = session.get("scope") if isinstance(session.get("scope"), dict) else {}
    bound_target = "/".join(
        str(scope.get(key) or "") for key in ("cluster_name", "namespace", "pod_name")
    )
    if conn_id.strip() != bound_target:
        return jsonify({
            "success": False,
            "reason_code": "hotfix_action_mismatch",
            "message": "connection does not match the persisted action scope",
        }), 409

    try:
        executor = agent_api._task8_action_executor(store)
        plan, _ = executor._latest_plan(
            executor._events(session_id.strip(), current_user.id),
            session_id.strip(),
        )
        step = next((item for item in plan.steps if item.action_id == action_id.strip()), None)
        display = step.display if step and isinstance(step.display, dict) else {}
        is_hotfix = bool(
            step
            and step.risk_level in {"medium", "high"}
            and step.requires_confirmation
            and (
                step.plan_step_id == "hotfix.redefine"
                or display.get("name") == "hotfix_redefine"
            )
        )
        params = step.params if step and isinstance(step.params, Mapping) else {}
        artifact_id = params.get("artifact_id")
        artifact_sha256 = params.get("artifact_sha256")
        if (
            not is_hotfix
            or params.get("class_file_path") != class_file_path.strip()
            or not isinstance(artifact_id, str)
            or not artifact_id
            or not isinstance(artifact_sha256, str)
            or len(artifact_sha256) != 64
            or any(char not in "0123456789abcdef" for char in artifact_sha256)
        ):
            return jsonify({
                "success": False,
                "reason_code": "hotfix_action_mismatch",
                "message": "request does not match the persisted high-risk hotfix action",
            }), 409

        artifact, _ = _hotfix_service.prepare_class_artifact(
            class_file_path.strip(),
            conn_id.strip(),
            artifact_id=artifact_id,
            artifact_sha256=artifact_sha256,
        )
        if artifact is None:
            return jsonify({
                "success": False,
                "reason_code": "hotfix_action_mismatch",
                "message": "persisted hotfix artifact binding does not match",
            }), 409

        # A managed backup binds the governed action to an independently reviewed change.
        reference = d.get("backup_id")
        managed = hotfix_execution.is_managed_step(step)
        if managed and (not reference or params.get("backup_id") != reference):
            return jsonify(success=False, reason_code="review_required", message="请指定与动作绑定的已审核变更单"), 409
        database = getattr(store, "_db", agent_api.db)
        linked = database.fetch_one(
            """SELECT resource_id FROM audit_logs WHERE action='hotfix_backup_saved'
               AND resource_type='hotfix' AND json_valid(details)
               AND json_extract(details,'$.connection_id')=?
               AND (json_extract(details,'$.candidate_id')=? OR json_extract(details,'$.original_id')=?
                    OR json_extract(details,'$.original.class_file_path')=?)
               LIMIT 1""", (conn_id.strip(), artifact.artifact_id, artifact.artifact_id, class_file_path.strip()))
        if linked or "backup_id" in d:
            if not isinstance(reference, str) or not re.fullmatch("[0-9a-f]{32}", reference):
                return jsonify(success=False, reason_code="review_required", message="请指定已审核的变更单"), 409
            records = hotfix_changes.changes(database, conn_id.strip(), current_user.id, False, reference)
            if not records or records[0]["status"] not in ("approved", "rollback_approved"):
                return jsonify(success=False, reason_code="review_required", message="未通过独立审核或已申请执行"), 409
            record = records[0]
            receipt = record["receipt"]
            rollback = record["status"] == "rollback_approved"
            expected = receipt["original"]["artifact_sha256"] if rollback else receipt["candidate_sha256"]
            if (artifact.sha256 != expected or step.risk_level != "high" or step.plan_step_id != "hotfix.redefine"
                    or scope.get("container_name") != receipt["identity"]["container"]
                    or not executor.has_pending_confirmation(session_id.strip(), action_id.strip(), current_user.id)):
                return jsonify(success=False, reason_code="hotfix_action_mismatch"), 409
            conn, error = _preparation_connection(conn_id.strip())
            if error:
                return jsonify(success=False, message=error), 403
            verified = hotfix_changes.recheck(record, _hotfix_service, conn)
            expected_path = verified["original"]["class_file_path"] if rollback else verified["class_file_path"]
            if (artifact.class_file_path != _hotfix_service._absolute_path(expected_path)
                    or _preparation_connection(conn_id.strip())[0] is not conn):
                return jsonify(success=False, reason_code="hotfix_action_mismatch"), 409
            if managed:
                executor = _approved_hotfix(store, record, conn).executor()
            dispatch = dict(session_id=session_id.strip(), action_id=step.action_id,
                            plan_id=plan.plan_id, plan_step_id=step.plan_step_id,
                            artifact_id=artifact.artifact_id, artifact_sha256=artifact.sha256,
                            target={k: scope.get(k) for k in ("cluster_name", "namespace", "pod_name", "container_name")})
            if not managed:
                hotfix_changes.append_decision(database, record, current_user.id, "_dispatch",
                                               dispatch, AuditService._get_client_info())

        # The ref is process-local and scoped to this exact executor call; it
        # cannot be supplied by the client or persisted as an execution bypass.
        with _hotfix_service.bind_class_artifact(artifact):
            event = executor.execute(
                session_id.strip(),
                action_id.strip(),
                confirmed=confirmed,
                user_id=current_user.id,
            )
    except PermissionError as exc:
        return jsonify({"success": False, "error": str(exc)}), 403
    except ValueError as exc:
        return jsonify({"success": False, "error": str(exc)}), 409

    return agent_api._agent_action_response(event)


# ── artifacts: 查询产物 ────────────────────────────────────────────────────

@hotfix_bp.route('/artifacts', methods=['GET'])
@login_required
def hotfix_artifacts():
    """查看当前连接最近的源码、class、编译输出和 redefine 输出文件"""
    conn_id = request.args.get('connection_id', '')
    limit = int(request.args.get('limit', '20'))

    if not conn_id:
        return jsonify({"error": "connection_id 为必填项"}), 400

    # 验证连接归属
    _, err = _get_connection(conn_id)
    if err:
        return jsonify({"error": err}), 400

    # 查询产物
    result = _hotfix_service.list_artifacts(
        connection_id=conn_id,
        limit=limit
    )

    return jsonify(result), 200


# ── limitations: 获取 redefine 限制 ────────────────────────────────────────

@hotfix_bp.route('/limitations', methods=['GET'])
@login_required
def hotfix_limitations():
    """获取 redefine 8 项技术限制"""
    limitations = _hotfix_service.get_redefine_limitations()
    return jsonify({
        "ok": True,
        "limitations": limitations
    }), 200


# ── verification: 生成验证报告 ─────────────────────────────────────────────

@hotfix_bp.route('/verification', methods=['POST'])
@login_required
def hotfix_verification():
    """生成验证报告"""
    d = request.json or {}
    conn_id = d.get('connection_id', '')
    timestamp = d.get('timestamp', '')
    class_name = d.get('class_name', '')
    old_source = d.get('old_source', '')
    new_source = d.get('new_source', '')
    redefine_output = d.get('redefine_output', '')

    if not conn_id or not timestamp or not class_name:
        return jsonify({"error": "connection_id、timestamp 和 class_name 为必填项"}), 400

    # 验证连接归属
    _, err = _get_connection(conn_id)
    if err:
        return jsonify({"error": err}), 400

    # 生成验证报告
    result = _hotfix_service.generate_verification_report(
        connection_id=conn_id,
        timestamp=timestamp,
        class_name=class_name,
        old_source=old_source,
        new_source=new_source,
        redefine_output=redefine_output
    )

    # 记录审计
    if result.get('ok'):
        AuditService.log_event(
            user_id=current_user.id,
            action='hotfix_verification',
            resource_type='hotfix',
            resource_id=conn_id,
            details=f'生成验证报告: {class_name}'
        )
        return jsonify(result), 200
    else:
        return jsonify(result), 400
