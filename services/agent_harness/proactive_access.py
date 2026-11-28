"""System identity and visibility rules for proactive diagnosis sessions."""

from __future__ import annotations

from typing import Iterator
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


def is_proactive_system_user(user) -> bool:
    """Return whether an account is reserved for proactive diagnosis."""
    return bool(
        getattr(user, "username", None) == PROACTIVE_SYSTEM_USERNAME
        or getattr(user, "auth_source", None) == "system"
    )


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
