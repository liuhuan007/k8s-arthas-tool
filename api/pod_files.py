"""Human-only read-only Pod file browser; old arbitrary routes remain retired."""
import hashlib
import io
import json
from urllib.parse import quote

from flask import Blueprint, current_app, jsonify, request, send_file
from flask_login import current_user, login_required
from itsdangerous import BadSignature, URLSafeTimedSerializer

from backend.app_context import get_connection_entry
from services import pod_file_browser as files
from services.audit_service import AuditService
from services.authorization_service import AuthorizationService

pod_files_bp = Blueprint("pod_files", __name__, url_prefix="/api/pod-file-browser")
TOKEN_TTL = 600


class BrowserBindingError(files.FilePolicyError):
    pass


def _serializer():
    return URLSafeTimedSerializer(current_app.secret_key, salt="human-pod-files-v1")


def _connection(key):
    if not isinstance(key, str) or not 1 <= len(key) <= 500:
        raise files.FilePolicyError("连接标识无效")
    entry = get_connection_entry(key) or {}
    connection = entry.get("conn")
    if (not connection or entry.get("owner_user_id") != current_user.id
            or entry.get("level") not in ("pod", "arthas")
            or not (getattr(connection, "_healthy", False) or getattr(connection, "_pod_connected", False))):
        raise PermissionError("请先建立自己的有效 Pod 连接")
    target = connection.target
    if (not AuthorizationService.can_access_cluster(current_user, target.cluster_name)
            or not AuthorizationService.can_access_namespace(current_user, target.cluster_name, target.namespace)):
        raise PermissionError("当前集群或命名空间未授权")
    return connection


def _scope(connection):
    try:
        allowed = files.roots_from_env()
        identity, blocked = files.pod_identity(connection)
        allowed = tuple(root for root in allowed if not any(files.within(root, mount) for mount in blocked))
        return identity, blocked, allowed
    except files.FilePolicyError as exc:
        raise BrowserBindingError(str(exc)) from exc


def _binding(key, connection, identity, mounts, roots):
    # Bind actor, live connection object, Pod UID, container instance and server
    # policy. The signed browsing token is not a grant; every call reauthorizes.
    fingerprint = hashlib.sha256(json.dumps(
        {"identity": identity, "mounts": mounts, "roots": roots,
         "target": [connection.target.cluster_name, connection.target.namespace, connection.target.pod_name]},
        sort_keys=True, separators=(",", ":"),
    ).encode()).hexdigest()
    return dict(user=current_user.id, connection_id=key, connection_instance=id(connection),
                fingerprint=fingerprint)


def _audit(key, operation, path, result):
    AuditService.log_event(current_user.id, "pod_file_" + operation, "pod_file", key,
                           json.dumps({"path": path, "result": result}, ensure_ascii=False))


def _private(response):
    response.headers["Cache-Control"] = "private, no-store"
    response.headers["X-Content-Type-Options"] = "nosniff"
    return response


@pod_files_bp.route("/roots", methods=["POST"])
@login_required
def roots():
    data = request.get_json(silent=True)
    if not isinstance(data, dict) or set(data) != {"connection_id"}:
        return jsonify(error="仅接受当前连接标识"), 400
    try:
        key = data["connection_id"]
        conn = _connection(key)
        identity, blocked, allowed = _scope(conn)
        if _connection(key) is not conn:
            raise PermissionError("连接已变化")
        token = _serializer().dumps(_binding(key, conn, identity, blocked, allowed))
        _audit(key, "roots", "", "success")
        return _private(jsonify(ok=True, token=token, roots=list(allowed),
                                pod_uid=identity["pod_uid"], container=identity["container"],
                                connection_id=key, cluster_name=conn.target.cluster_name,
                                namespace=conn.target.namespace, pod_name=conn.target.pod_name))
    except PermissionError as exc:
        return jsonify(error=str(exc)), 403
    except files.FilePolicyError as exc:
        return jsonify(error=str(exc)), 409


def _operate(operation):
    data = request.get_json(silent=True)
    if (not isinstance(data, dict) or set(data) != {"connection_id", "token", "path"}
            or not isinstance(data["token"], str) or len(data["token"]) > 12000):
        return jsonify(error="请求必须绑定当前文件页"), 400
    key, path = data["connection_id"], data["path"]
    audited = False
    try:
        conn = _connection(key)
        token = _serializer().loads(data["token"], max_age=TOKEN_TTL)
        identity, blocked, allowed = _scope(conn)
        binding = _binding(key, conn, identity, blocked, allowed)
        if token != binding:
            raise BrowserBindingError("Pod、容器、权限或浏览范围已变化，请刷新")
        path = files.policy_path(path, allowed, blocked)
        _audit(key, operation, path, "requested")
        audited = True
        if operation == "list":
            result = files.list_directory(conn, identity, path, allowed, blocked)
        else:
            result = files.read_file(conn, identity, path, allowed, blocked, preview=operation == "preview")
        # Withhold all results after replacement or revocation during the read.
        if _connection(key) is not conn:
            raise BrowserBindingError("读取期间目标或授权已变化，结果已丢弃")
        after, after_blocked, after_allowed = _scope(conn)
        if (_connection(key) is not conn
                or _binding(key, conn, after, after_blocked, after_allowed) != binding):
            raise BrowserBindingError("读取期间目标或授权已变化，结果已丢弃")
        _audit(key, operation, path, "success")
        if operation == "download":
            content, name = result
            response = send_file(io.BytesIO(content), mimetype="application/octet-stream",
                                 as_attachment=True, download_name=name, conditional=False)
            response.headers["X-Content-SHA256"] = hashlib.sha256(content).hexdigest()
            response.headers["X-Pod-File-Path"] = quote(path, safe="")
            return _private(response)
        return _private(jsonify(ok=True, **result))
    except BadSignature:
        return jsonify(error="文件页已过期，请刷新", reason_code="binding_changed"), 409
    except PermissionError as exc:
        if audited:
            _audit(key, operation, path, "denied")
        return jsonify(error=str(exc)), 403
    except BrowserBindingError as exc:
        if audited:
            _audit(key, operation, path, "failed")
        return jsonify(error=str(exc), reason_code="binding_changed"), 409
    except files.FilePolicyError as exc:
        if audited:
            _audit(key, operation, path, "failed")
        return jsonify(error=str(exc)), 409


@pod_files_bp.route("/list", methods=["POST"])
@login_required
def list_files():
    return _operate("list")


@pod_files_bp.route("/preview", methods=["POST"])
@login_required
def preview():
    return _operate("preview")


@pod_files_bp.route("/download", methods=["POST"])
@login_required
def download():
    return _operate("download")
