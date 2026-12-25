"""System identity and visibility rules for proactive diagnosis sessions."""

from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
import json
from typing import Any, Dict, Iterator
from pathlib import Path

from models.db import db
from services import authorization_service as authorization_module
from services.authorization_service import AuthorizationService

from .contracts import DiagnosisScope


PROACTIVE_SYSTEM_USERNAME = "system:proactive-diagnosis"
_SYSTEM_USERNAME = PROACTIVE_SYSTEM_USERNAME
_SYSTEM_USER_FIELDS = {
    "username": _SYSTEM_USERNAME,
    "password_hash": "!disabled-system-account",
    "role": "user",
    "status": "inactive",
    "auth_source": "system",
}


@dataclass(frozen=True)
class _ProactiveAuthority:
    session_id: str
    user_id: int
    database: Any
    scope_json: str


_PROACTIVE_AUTHORITY: ContextVar[_ProactiveAuthority | None] = ContextVar(
    "proactive_execution_authority", default=None
)


def is_proactive_system_user(user) -> bool:
    """Return whether an account has the exact reserved proactive identity."""
    return bool(
        getattr(user, "username", None) == PROACTIVE_SYSTEM_USERNAME
        and getattr(user, "auth_source", None) == "system"
        and getattr(user, "status", None) == "inactive"
    )


def _reserved_user_row(database, user_id: Any) -> Dict[str, Any] | None:
    try:
        normalized_user_id = int(user_id)
    except (TypeError, ValueError):
        return None
    row = database.fetch_one("SELECT * FROM users WHERE id = ?", (normalized_user_id,))
    if not row or any(row[field] != value for field, value in _SYSTEM_USER_FIELDS.items()):
        return None
    return dict(row)


def _load_authority(database, session_id: str, user_id: Any) -> _ProactiveAuthority:
    row = _reserved_user_row(database, user_id)
    if row is None:
        raise PermissionError("proactive execution requires the reserved inactive account")
    session = database.fetch_one(
        "SELECT id, user_id, scene, scope_json FROM agent_sessions WHERE id = ?",
        (str(session_id),),
    )
    if not session or int(session["user_id"]) != int(row["id"]) or session["scene"] != "anomaly_auto":
        raise PermissionError("proactive execution requires an owned anomaly_auto session")
    try:
        scope = DiagnosisScope.from_dict(json.loads(session["scope_json"]))
    except (TypeError, ValueError, json.JSONDecodeError) as exc:
        raise PermissionError("proactive execution requires a valid scope") from exc
    return _ProactiveAuthority(
        session_id=str(session["id"]),
        user_id=int(row["id"]),
        database=database,
        scope_json=json.dumps(scope.to_dict(), ensure_ascii=False, sort_keys=True),
    )


@contextmanager
def proactive_execution_authority(session_id: str, user_id: int, *, database=None):
    """Authorize only the persisted session scope within this synchronous context."""
    target = db if database is None else database
    authority = _load_authority(target, str(session_id), user_id)
    token = _PROACTIVE_AUTHORITY.set(authority)
    try:
        yield authority
    finally:
        _PROACTIVE_AUTHORITY.reset(token)


def current_proactive_authority() -> _ProactiveAuthority | None:
    return _PROACTIVE_AUTHORITY.get()


def authorize_proactive_scope(
    session_id: str,
    scope: DiagnosisScope,
    user_id: int,
) -> bool:
    """Authorize only the exact scope persisted for the current proactive session."""
    authority = _PROACTIVE_AUTHORITY.get()
    if authority is None or authority.session_id != str(session_id):
        return False
    try:
        normalized_user_id = int(user_id)
    except (TypeError, ValueError):
        return False
    if authority.user_id != normalized_user_id or not isinstance(scope, DiagnosisScope):
        return False
    try:
        current = _load_authority(authority.database, session_id, user_id)
    except PermissionError:
        return False
    if current.scope_json != authority.scope_json:
        return False
    requested_scope = json.dumps(
        scope.to_dict(), ensure_ascii=False, sort_keys=True
    )
    return requested_scope == authority.scope_json


def authorize_proactive_target(
    session_id: str,
    user_id: int,
    *,
    cluster_name: str = "",
    namespace: str = "",
    pod_name: str = "",
    container_name: str = "",
    service_name: str = "",
    workload_kind: str = "",
    workload_name: str = "",
    node_name: str = "",
) -> bool:
    """Revalidate persisted ownership, identity, scope and exact execution target."""
    authority = _PROACTIVE_AUTHORITY.get()
    if authority is None or authority.session_id != str(session_id):
        return False
    try:
        normalized_user_id = int(user_id)
    except (TypeError, ValueError):
        return False
    if authority.user_id != normalized_user_id:
        return False
    try:
        current = _load_authority(authority.database, session_id, user_id)
    except PermissionError:
        return False
    if current.scope_json != authority.scope_json:
        return False
    scope = DiagnosisScope.from_dict(json.loads(authority.scope_json))
    target = {
        "cluster_name": str(cluster_name or "").strip(),
        "namespace": str(namespace or "").strip(),
        "pod_name": str(pod_name or "").strip(),
        "container_name": str(container_name or "").strip(),
        "service_name": str(service_name or "").strip(),
        "workload_kind": str(workload_kind or "").strip(),
        "workload_name": str(workload_name or "").strip(),
        "node_name": str(node_name or "").strip(),
    }
    return _matches_authority_scope(scope, target)


def authorize_proactive_workload_target(
    session_id: str,
    user_id: int,
    *,
    cluster_name: str,
    namespace: str,
    workload_kind: str,
    workload_name: str,
    container_name: str = "",
    pod_name: str,
) -> bool:
    """Authorize a concrete Pod only after authoritative workload resolution."""
    authority = _PROACTIVE_AUTHORITY.get()
    if authority is None or authority.session_id != str(session_id):
        return False
    try:
        if int(user_id) != authority.user_id:
            return False
        current = _load_authority(authority.database, session_id, user_id)
    except (PermissionError, TypeError, ValueError):
        return False
    if current.scope_json != authority.scope_json:
        return False
    scope = DiagnosisScope.from_dict(json.loads(authority.scope_json))
    return (
        scope.scope_type == "workload"
        and bool(str(pod_name or "").strip())
        and scope.cluster_name == str(cluster_name or "").strip()
        and scope.namespace == str(namespace or "").strip()
        and scope.workload_kind == str(workload_kind or "").strip()
        and scope.workload_name == str(workload_name or "").strip()
        and scope.container_name == str(container_name or "").strip()
    )


def authorize_proactive_service_target(
    session_id: str,
    user_id: int,
    *,
    cluster_name: str,
    namespace: str,
    service_name: str,
    container_name: str = "",
    pod_name: str,
) -> bool:
    """Authorize a concrete Pod resolved from the persisted service Scope."""
    authority = _PROACTIVE_AUTHORITY.get()
    if authority is None or authority.session_id != str(session_id):
        return False
    try:
        if int(user_id) != authority.user_id:
            return False
        current = _load_authority(authority.database, session_id, user_id)
    except (PermissionError, TypeError, ValueError):
        return False
    if current.scope_json != authority.scope_json:
        return False
    scope = DiagnosisScope.from_dict(json.loads(authority.scope_json))
    if scope.scope_type != "service":
        return False
    return (
        bool(str(pod_name or "").strip())
        and scope.cluster_name == str(cluster_name or "").strip()
        and scope.namespace == str(namespace or "").strip()
        and scope.service_name == str(service_name or "").strip()
        and scope.container_name == str(container_name or "").strip()
    )


def _matches_authority_scope(scope: DiagnosisScope, target: Dict[str, str]) -> bool:
    if scope.scope_type == "incident":
        return any(_matches_authority_scope(related, target) for related in scope.related_scopes)
    for field in ("cluster_name", "namespace", "service_name", "workload_kind", "workload_name", "node_name"):
        if getattr(scope, field) != target[field]:
            return False
    if scope.scope_type == "pod":
        return scope.pod_name == target["pod_name"] and scope.container_name == target["container_name"]
    if scope.scope_type == "workload":
        if not target["pod_name"]:
            return target["container_name"] in ("", scope.container_name)
        for pod in scope.metadata.get("targets", []):
            if not isinstance(pod, dict) or str(pod.get("pod_name") or pod.get("name") or "") != target["pod_name"]:
                continue
            containers = pod.get("containers", [])
            if not target["container_name"]:
                return True
            return any(
                isinstance(container, dict) and str(container.get("name") or "") == target["container_name"]
                for container in containers
            )
        return False
    if scope.scope_type == "service":
        return not target["pod_name"] and scope.container_name == target["container_name"]
    return not any(target[field] for field in ("pod_name", "container_name", "service_name", "workload_kind", "workload_name"))



def ensure_proactive_system_user(database=None) -> int:
    """Return the reserved inactive account used to own proactive sessions."""
    target = db if database is None else database
    with target.connection() as connection:
        connection.execute("BEGIN IMMEDIATE")
        row = connection.execute(
            "SELECT * FROM users WHERE username = ?",
            (_SYSTEM_USERNAME,),
        ).fetchone()
        if row is not None:
            if any(row[field] != value for field, value in _SYSTEM_USER_FIELDS.items()):
                raise ValueError("proactive system username is reserved")
            return int(row["id"])

        cursor = connection.execute(
            """INSERT INTO users
               (username, password_hash, role, status, auth_source)
               VALUES (?, ?, ?, ?, ?)""",
            tuple(_SYSTEM_USER_FIELDS.values()),
        )
        return int(cursor.lastrowid)


def can_view_proactive_session(user, session, database=None) -> bool:
    """Return whether a user may view an automatically created diagnosis session."""
    if not user or not isinstance(session, dict):
        return False
    scope_data = session.get("scope")
    metadata = scope_data.get("metadata") if isinstance(scope_data, dict) else None
    scope_trigger = scope_data.get("trigger_source") if isinstance(scope_data, dict) else None
    metadata_trigger = metadata.get("trigger_source") if isinstance(metadata, dict) else None
    if (
        session.get("scene") != "anomaly_auto"
        and scope_trigger != "anomaly_auto"
        and metadata_trigger != "anomaly_auto"
    ):
        return False
    if getattr(user, "is_admin", False):
        return True
    if getattr(user, "id", None) is None or session.get("scope_corrupt"):
        return False

    if not isinstance(scope_data, dict) or not scope_data:
        return False
    try:
        scope = DiagnosisScope.from_dict(scope_data)
    except (TypeError, ValueError):
        return False

    try:
        targets = list(_scope_targets(scope))
    except ValueError:
        return False
    if not targets:
        return False

    target = db if database is None else database
    for cluster_name, namespace in targets:
        if not _can_access_cluster(target, user, cluster_name):
            return False
        if namespace and not _can_access_namespace(
            target,
            user,
            cluster_name,
            namespace,
        ):
            return False
    return True


def _can_access_cluster(database, user, cluster_name) -> bool:
    if _uses_default_authorization_database(database):
        return AuthorizationService.can_access_cluster(user, cluster_name)
    if not user or not cluster_name:
        return False
    user_id = getattr(user, "id", None)
    if user_id is None:
        return False
    return any(
        database.exists(
            "user_clusters",
            "user_id = ? AND cluster_id = ?",
            (user_id, key),
        )
        for key in AuthorizationService._cluster_keys(cluster_name)
    )


def _can_access_namespace(database, user, cluster_name, namespace) -> bool:
    if _uses_default_authorization_database(database):
        return AuthorizationService.can_access_namespace(user, cluster_name, namespace)
    if not user or not cluster_name or not namespace:
        return False
    user_id = getattr(user, "id", None)
    if user_id is None:
        return False
    return any(
        database.exists(
            "user_namespaces",
            "user_id = ? AND cluster_id = ? AND (namespace = ? OR namespace = ?)",
            (user_id, key, namespace, "*"),
        )
        for key in AuthorizationService._cluster_keys(cluster_name)
    )


def _uses_default_authorization_database(database) -> bool:
    if database is authorization_module.db:
        return True
    database_path = getattr(database, "path", None)
    default_path = getattr(authorization_module.db, "path", None)
    return (
        database_path is not None
        and default_path is not None
        and Path(database_path) == Path(default_path)
    )


def _scope_targets(scope: DiagnosisScope) -> Iterator[tuple[str, str | None]]:
    """Yield every cluster/namespace boundary referenced by a scope graph."""
    if scope.namespace:
        if not scope.cluster_name:
            raise ValueError("namespace scope requires a cluster")
        yield scope.cluster_name, scope.namespace
    elif scope.scope_type in {"cluster", "node"}:
        yield scope.cluster_name, None

    for related_scope in scope.related_scopes:
        yield from _scope_targets(related_scope)
