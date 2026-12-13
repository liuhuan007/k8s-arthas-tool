from typing import Any, Callable, Dict, Iterable, Mapping, Optional

from models.db import db

from .contracts import DiagnosisScope


def runtime_target_matches_scope(scope: DiagnosisScope, target: Any) -> bool:
    """Validate a resolver-produced target: it must carry its identity and selector provenance."""
    if not isinstance(target, Mapping):
        return False
    if _target_disagrees_with_scope(scope, target, require_identity=True) is not None:
        return False
    effective = _effective_target(target)
    pod_name = str(effective.get("pod_name") or "").strip()
    if scope.scope_type not in {"service", "workload"} or not pod_name:
        return True
    if not str(effective.get("label_selector") or "").strip():
        return False
    if scope.scope_type == "service":
        return (
            effective.get("resolved_from_service") is True
            and effective.get("resolved_service_name") == scope.service_name
            and effective.get("service_name") == scope.service_name
        )
    return (
        effective.get("resolved_from_workload") is True
        and effective.get("resolved_workload_name") == scope.workload_name
        and effective.get("workload_kind") == scope.workload_kind
        and effective.get("workload_name") == scope.workload_name
    )


def runtime_target_bound_to_scope(scope: DiagnosisScope, target: Any) -> bool:
    """Check that a recorded target agrees with the stable scope, without requiring resolver provenance.

    Persisted evidence snapshots only keep identity fields, so they can never carry
    selector provenance, and sparse snapshots inherit identity from the session scope.
    A field that is absent is therefore not a conflict; a field that disagrees is.
    """
    return _target_disagrees_with_scope(scope, target, require_identity=False) is None


def _effective_target(target: Mapping[str, Any]) -> Dict[str, Any]:
    effective = dict(target)
    runtime = target.get("runtime_target")
    if isinstance(runtime, Mapping):
        effective.update(runtime)
    return effective


def _target_disagrees_with_scope(
    scope: DiagnosisScope,
    target: Any,
    *,
    require_identity: bool,
) -> Optional[str]:
    if not isinstance(target, Mapping):
        return "not_a_mapping"
    effective = _effective_target(target)
    scope_data = scope.to_dict()
    stable_fields = (
        "cluster_name", "namespace", "service_name", "workload_kind",
        "workload_name", "pod_name", "pod_uid", "container_name", "node_name",
    )
    for field in stable_fields:
        expected = scope_data.get(field)
        if expected in (None, ""):
            continue
        recorded = effective.get(field)
        if recorded in (None, ""):
            if require_identity:
                return field
            continue
        if recorded != expected:
            return field
    if effective.get("scope_type") not in (None, "", scope.scope_type):
        return "scope_type"
    pod_name = str(effective.get("pod_name") or "").strip()
    if scope.scope_type not in {"service", "workload"}:
        return None
    if not pod_name and str(effective.get("status") or "") == "resolved":
        return "pod_name"
    return None


_AVAILABLE_STATES = frozenset(
    {
        "ready",
        "connected",
        "recovered",
        "pod_connected",
        "arthas_upgrading",
        "arthas_ready",
        "degraded",
        "healthy",
        "running",
        "ok",
    }
)


class ScopeResolver:
    def __init__(
        self,
        database=None,
        k8s_resolver=None,
        connection_provider: Optional[Callable[[], Iterable[Any]]] = None,
        is_admin_checker: Optional[Callable[[int], bool]] = None,
    ) -> None:
        self._db = database or db
        self._k8s_resolver = k8s_resolver
        self._connection_provider = connection_provider or self._default_connection_provider
        self._is_admin_checker = is_admin_checker

    def resolve(self, scope: DiagnosisScope, user_id: int) -> DiagnosisScope:
        if not isinstance(scope, DiagnosisScope):
            raise ValueError("scope must be a DiagnosisScope")

        refreshed = DiagnosisScope.from_dict(scope.to_dict())
        if refreshed.scope_type in {"service", "workload"}:
            refreshed.runtime_target = self._resolve_k8s_target(refreshed, user_id)
        elif refreshed.scope_type == "pod":
            refreshed.runtime_target = self._resolve_pod_target(refreshed, user_id)
        elif refreshed.scope_type == "node":
            refreshed.runtime_target = {
                "status": "resolved",
                "resource_type": "node",
                "cluster_name": refreshed.cluster_name,
                "node_name": refreshed.node_name,
            }
        elif refreshed.scope_type == "cluster":
            refreshed.runtime_target = {
                "status": "resolved",
                "resource_type": "cluster",
                "cluster_name": refreshed.cluster_name,
            }
        else:
            refreshed.related_scopes = [
                self.resolve(related_scope, user_id)
                for related_scope in refreshed.related_scopes
            ]
            refreshed.runtime_target = {
                "status": "resolved",
                "resource_type": "incident",
                "related_scope_count": len(refreshed.related_scopes),
                "related_scope_keys": [
                    related_scope.stable_key() for related_scope in refreshed.related_scopes
                ],
            }
        return refreshed

    def _resolve_k8s_target(self, scope: DiagnosisScope, user_id: int) -> Dict[str, Any]:
        if self._k8s_resolver is None:
            return {
                "status": "unresolved",
                "reason": "k8s resolver is not configured",
            }

        if hasattr(self._k8s_resolver, "resolve"):
            result = self._k8s_resolver.resolve(scope, user_id)
        else:
            result = self._k8s_resolver(scope, user_id)
        if isinstance(result, DiagnosisScope):
            if result.stable_key() != scope.stable_key():
                return {
                    "status": "unresolved",
                    "reason": "k8s resolver changed the stable scope",
                }
            target = dict(result.runtime_target)
        elif isinstance(result, dict):
            target = dict(result)
        else:
            target = {}
        if not runtime_target_matches_scope(scope, target):
            return {
                "status": "unresolved",
                "reason": "k8s resolver target is not bound to the stable scope",
            }
        return target

    def _resolve_pod_target(self, scope: DiagnosisScope, user_id: int) -> Dict[str, Any]:
        preferred_connection_id = str(scope.runtime_target.get("connection_id") or "")
        if preferred_connection_id:
            for connection in self._connection_provider() or []:
                data = self._connection_to_dict(connection)
                connection_id = str(data.get("id") or "")
                if connection_id != preferred_connection_id:
                    continue
                connection_container = data.get("container_name") or ""
                if (
                    self._is_visible(data, user_id)
                    and self._matches_pod(data, scope)
                    and connection_container == scope.container_name
                    and self._is_runtime_usable(data)
                ):
                    return self._runtime_target_from_connection(data, source="live")
                return {
                    "status": "unresolved",
                    "reason": "preferred connection is not usable, visible, or matching pod scope",
                }
            return {
                "status": "unresolved",
                "reason": "preferred connection is unavailable",
            }

        candidates = []
        for connection in self._connection_provider() or []:
            data = self._connection_to_dict(connection)
            if (
                not self._matches_pod(data, scope)
                or not self._is_visible(data, user_id)
                or not self._is_runtime_usable(data)
            ):
                continue
            candidates.append(data)
        if candidates:
            selected = sorted(candidates, key=self._connection_sort_key)[0]
            return self._runtime_target_from_connection(selected, source="live")

        row = self._find_database_connection(scope, user_id)
        if row and self._is_runtime_usable(row):
            return self._runtime_target_from_connection(row, source="database")
        return {
            "status": "unresolved",
            "reason": "no visible runtime target for pod scope",
        }

    def _find_database_connection(
        self,
        scope: DiagnosisScope,
        user_id: int,
    ) -> Optional[Dict[str, Any]]:
        columns = (
            "id, cluster_name, namespace, pod_name, container_name, owner_user_id, "
            "java_pid, local_port, level, status"
        )
        container_clause = ""
        container_params: tuple = ()
        if scope.container_name:
            container_clause = " AND COALESCE(container_name, '') = ?"
            container_params = (scope.container_name,)
        if self._is_admin(user_id):
            return self._db.fetch_one(
                f"SELECT {columns} FROM connections "
                "WHERE cluster_name = ? AND namespace = ? AND pod_name = ?"
                f"{container_clause} ORDER BY updated_at DESC, id ASC LIMIT 1",
                (scope.cluster_name, scope.namespace, scope.pod_name) + container_params,
            )
        return self._db.fetch_one(
            f"SELECT {columns} FROM connections "
            "WHERE cluster_name = ? AND namespace = ? AND pod_name = ? AND owner_user_id = ?"
            f"{container_clause} ORDER BY updated_at DESC, id ASC LIMIT 1",
            (scope.cluster_name, scope.namespace, scope.pod_name, user_id) + container_params,
        )

    def _is_admin(self, user_id: int) -> bool:
        if self._is_admin_checker is not None:
            return bool(self._is_admin_checker(user_id))
        try:
            row = self._db.fetch_one("SELECT role FROM users WHERE id = ?", (user_id,))
        except Exception:
            return False
        return bool(row and row.get("role") == "admin")

    def _is_visible(self, connection: Dict[str, Any], user_id: int) -> bool:
        return self._is_admin(user_id) or connection.get("owner_user_id") == user_id

    def _is_runtime_usable(self, connection: Dict[str, Any]) -> bool:
        status = str(connection.get("status") or "").lower()
        return status in _AVAILABLE_STATES

    def _matches_pod(self, connection: Dict[str, Any], scope: DiagnosisScope) -> bool:
        pod_matches = (
            connection.get("cluster_name") == scope.cluster_name
            and connection.get("namespace") == scope.namespace
            and connection.get("pod_name") == scope.pod_name
        )
        if not pod_matches:
            return False
        if not scope.container_name:
            return True
        container_name = connection.get("container_name") or ""
        return container_name == scope.container_name

    def _connection_sort_key(self, connection: Dict[str, Any]):
        return (
            str(connection.get("id") or ""),
            str(connection.get("container_name") or ""),
            str(connection.get("java_pid") or ""),
        )

    def _connection_to_dict(self, connection: Any) -> Dict[str, Any]:
        if isinstance(connection, dict):
            return dict(connection)
        if hasattr(connection, "to_dict"):
            return dict(connection.to_dict())
        return {}

    def _runtime_target_from_connection(
        self,
        connection: Dict[str, Any],
        source: str,
    ) -> Dict[str, Any]:
        status = connection.get("status") or "unknown"
        return {
            "status": "resolved",
            "source": source,
            "connection_status": status,
            "connection_id": connection.get("id") or "",
            "cluster_name": connection.get("cluster_name") or "",
            "namespace": connection.get("namespace") or "",
            "pod_name": connection.get("pod_name") or "",
            "container_name": connection.get("container_name") or "",
            "java_pid": connection.get("java_pid"),
            "local_port": connection.get("local_port"),
            "level": connection.get("level") or "",
        }

    def _default_connection_provider(self):
        from backend.app_context import connections, connections_lock, get_connection_pool

        pool = get_connection_pool()
        if pool is not None:
            snapshots = pool.list_all()
            for snapshot in snapshots:
                pool_connection = pool.get(snapshot.get("id"))
                target = getattr(getattr(pool_connection, "conn", None), "target", None)
                snapshot["container_name"] = getattr(target, "container", "")
            return snapshots

        result = []
        with connections_lock:
            entries = list(connections.items())
        for connection_id, entry in entries:
            connection = entry.get("conn")
            target = getattr(connection, "target", None)
            result.append(
                {
                    "id": connection_id,
                    "owner_user_id": entry.get("owner_user_id"),
                    "level": entry.get("level"),
                    "cluster_name": getattr(target, "cluster_name", ""),
                    "namespace": getattr(target, "namespace", ""),
                    "pod_name": getattr(target, "pod_name", ""),
                    "container_name": getattr(target, "container", ""),
                    "java_pid": getattr(connection, "java_pid", None),
                    "local_port": getattr(connection, "local_port", None),
                    "status": "ready",
                }
            )
        return result
