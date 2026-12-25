import pytest

from api import agent as agent_module
from services.agent_harness.contracts import (
    MAX_INCIDENT_DEPTH,
    MAX_RELATED_SCOPES,
    DiagnosisScope,
    ServiceKey,
)
from services.agent_harness.scope_resolver import ScopeResolver


@pytest.mark.parametrize(
    ("scope", "stable_key"),
    [
        (
            DiagnosisScope(
                scope_type="service",
                cluster_name="prod",
                namespace="order",
                service_name="order-service",
            ),
            "service:prod:order:order-service",
        ),
        (
            DiagnosisScope(
                scope_type="workload",
                cluster_name="prod",
                namespace="order",
                workload_kind="Deployment",
                workload_name="order-api",
            ),
            "workload:prod:order:Deployment:order-api",
        ),
        (
            DiagnosisScope(
                scope_type="pod",
                cluster_name="prod",
                namespace="order",
                pod_name="order-api-7f8d9",
            ),
            "pod:prod:order:order-api-7f8d9",
        ),
        (
            DiagnosisScope(scope_type="node", cluster_name="prod", node_name="node-a"),
            "node:prod:node-a",
        ),
        (
            DiagnosisScope(scope_type="cluster", cluster_name="prod"),
            "cluster:prod",
        ),
        (
            DiagnosisScope(scope_type="incident", incident_id="INC-2026-001"),
            "incident:INC-2026-001",
        ),
    ],
)
def test_diagnosis_scope_stable_keys_round_trip(scope, stable_key):
    restored = DiagnosisScope.from_dict(scope.to_dict())

    assert scope.stable_key() == stable_key
    assert restored == scope
    assert restored.stable_key() == stable_key


@pytest.mark.parametrize(
    ("scope_type", "kwargs", "missing_field"),
    [
        ("service", {"cluster_name": "prod", "namespace": "order"}, "service_name"),
        (
            "workload",
            {"cluster_name": "prod", "namespace": "order", "workload_kind": "Deployment"},
            "workload_name",
        ),
        ("pod", {"cluster_name": "prod", "namespace": "order"}, "pod_name"),
        ("node", {"cluster_name": "prod"}, "node_name"),
        ("cluster", {}, "cluster_name"),
        ("incident", {}, "incident_id"),
    ],
)
def test_diagnosis_scope_rejects_missing_stable_identifiers(scope_type, kwargs, missing_field):
    with pytest.raises(ValueError, match=missing_field):
        DiagnosisScope(scope_type=scope_type, **kwargs)


def test_diagnosis_scope_rejects_unsupported_type():
    with pytest.raises(ValueError, match="unsupported scope_type"):
        DiagnosisScope(scope_type="container", cluster_name="prod")


def test_node_scope_does_not_require_service_or_namespace():
    scope = DiagnosisScope(scope_type="node", cluster_name="prod", node_name="node-a")

    assert scope.service_name == ""
    assert scope.namespace == ""
    assert scope.stable_key() == "node:prod:node-a"


def test_service_key_is_a_compatibility_adapter_for_service_scope():
    key = ServiceKey("order-service", "prod", "order")

    scope = key.to_scope()

    assert scope.scope_type == "service"
    assert scope.stable_key() == "service:prod:order:order-service"
    assert ServiceKey.from_scope(scope) == key


class ChangingK8sResolver:
    def __init__(self):
        self.calls = []

    def resolve(self, scope, user_id):
        self.calls.append((scope.stable_key(), user_id))
        return {
            "status": "resolved",
            "cluster_name": scope.cluster_name,
            "namespace": scope.namespace,
            "pod_name": f"{scope.scope_type}-pod-{len(self.calls)}",
            "connection_id": f"conn-{len(self.calls)}",
            "label_selector": "app=order-service",
            "resolved_from_service": scope.scope_type == "service",
            "resolved_service_name": scope.service_name,
            "service_name": scope.service_name,
            "resolved_from_workload": scope.scope_type == "workload",
            "resolved_workload_name": scope.workload_name,
            "workload_kind": scope.workload_kind,
            "workload_name": scope.workload_name,
        }


@pytest.mark.parametrize(
    "scope",
    [
        DiagnosisScope(
            scope_type="service",
            cluster_name="prod",
            namespace="order",
            service_name="order-service",
        ),
        DiagnosisScope(
            scope_type="workload",
            cluster_name="prod",
            namespace="order",
            workload_kind="Deployment",
            workload_name="order-api",
        ),
    ],
)
def test_service_and_workload_resolution_refreshes_each_call_without_changing_stable_key(scope):
    adapter = ChangingK8sResolver()
    resolver = ScopeResolver(k8s_resolver=adapter, connection_provider=lambda: [])

    first = resolver.resolve(scope, user_id=7)
    second = resolver.resolve(scope, user_id=7)

    assert len(adapter.calls) == 2
    assert first.runtime_target["pod_name"] != second.runtime_target["pod_name"]
    assert first.stable_key() == scope.stable_key()
    assert second.stable_key() == scope.stable_key()
    assert scope.runtime_target == {}


def test_service_resolution_without_adapter_is_explicitly_unresolved():
    scope = DiagnosisScope(
        scope_type="service",
        cluster_name="prod",
        namespace="order",
        service_name="order-service",
    )

    resolved = ScopeResolver(connection_provider=lambda: []).resolve(scope, user_id=7)

    assert resolved.runtime_target == {
        "status": "unresolved",
        "reason": "k8s resolver is not configured",
    }


def test_agent_scope_resolver_reuses_service_runtime_target_resolution(monkeypatch):
    calls = []

    def resolve_target(scope, user_id):
        calls.append((scope.stable_key(), user_id))
        return {
            "status": "resolved",
            "cluster_name": scope.cluster_name,
            "namespace": scope.namespace,
            "pod_name": "order-service-new-pod",
            "container_name": "app",
            "label_selector": "app=order-service",
            "resolved_from_service": True,
            "resolved_service_name": "order-service",
            "service_name": "order-service",
        }

    monkeypatch.setattr(agent_module.agent_runtime, "resolve_runtime_scope_target", resolve_target)
    scope = DiagnosisScope(
        scope_type="service",
        cluster_name="prod",
        namespace="order",
        service_name="order-service",
    )

    resolved = agent_module._agent_scope_resolver().resolve(scope, user_id=7)

    assert calls == [("service:prod:order:order-service", 7)]
    assert resolved.stable_key() == scope.stable_key()
    assert resolved.runtime_target["status"] == "resolved"
    assert resolved.runtime_target["pod_name"] == "order-service-new-pod"
    assert resolved.runtime_target["label_selector"] == "app=order-service"


class ConnectionDatabase:
    def __init__(self, rows):
        self.rows = rows

    def fetch_one(self, sql, params=()):
        if sql.startswith("SELECT role FROM users"):
            return None
        cluster_name, namespace, pod_name, owner_user_id, *container_params = params
        container_name = container_params[0] if container_params else None
        for row in self.rows:
            if (
                row["cluster_name"] == cluster_name
                and row["namespace"] == namespace
                and row["pod_name"] == pod_name
                and row["owner_user_id"] == owner_user_id
                and (container_name is None or row.get("container_name", "") == container_name)
            ):
                return dict(row)
        return None


class NoDatabaseFallback:
    def fetch_one(self, sql, params=()):
        raise AssertionError("preferred connection resolution must not query database fallback")


def test_pod_resolution_enforces_user_visibility_for_live_and_database_targets():
    scope = DiagnosisScope(
        scope_type="pod",
        cluster_name="prod",
        namespace="order",
        pod_name="order-api-7f8d9",
    )
    live_connection = {
        "id": "prod/order/order-api-7f8d9@u8",
        "cluster_name": "prod",
        "namespace": "order",
        "pod_name": "order-api-7f8d9",
        "owner_user_id": 8,
        "java_pid": 88,
        "status": "arthas_ready",
    }
    database = ConnectionDatabase(
        [
            {
                "id": "prod/order/order-api-7f8d9@u7",
                "cluster_name": "prod",
                "namespace": "order",
                "pod_name": "order-api-7f8d9",
                "container_name": "app",
                "owner_user_id": 7,
                "java_pid": 77,
                "local_port": 18563,
                "level": "arthas",
                "status": "ready",
            }
        ]
    )
    resolver = ScopeResolver(database=database, connection_provider=lambda: [live_connection])

    owner_scope = resolver.resolve(scope, user_id=7)
    other_scope = resolver.resolve(scope, user_id=9)

    assert owner_scope.runtime_target["connection_id"].endswith("@u7")
    assert owner_scope.runtime_target["java_pid"] == 77
    assert other_scope.runtime_target["status"] == "unresolved"


def test_node_and_cluster_resolution_do_not_require_java_connections():
    resolver = ScopeResolver(connection_provider=lambda: [])

    node = resolver.resolve(
        DiagnosisScope(scope_type="node", cluster_name="prod", node_name="node-a"),
        user_id=7,
    )
    cluster = resolver.resolve(DiagnosisScope(scope_type="cluster", cluster_name="prod"), user_id=7)

    assert node.runtime_target == {
        "status": "resolved",
        "resource_type": "node",
        "cluster_name": "prod",
        "node_name": "node-a",
    }
    assert cluster.runtime_target == {
        "status": "resolved",
        "resource_type": "cluster",
        "cluster_name": "prod",
    }


def test_incident_resolution_refreshes_related_scopes_and_preserves_incident_key():
    adapter = ChangingK8sResolver()
    incident = DiagnosisScope(
        scope_type="incident",
        incident_id="INC-42",
        related_scopes=[
            DiagnosisScope(
                scope_type="service",
                cluster_name="prod",
                namespace="order",
                service_name="order-service",
            ),
            DiagnosisScope(scope_type="node", cluster_name="prod", node_name="node-a"),
        ],
    )

    resolved = ScopeResolver(k8s_resolver=adapter, connection_provider=lambda: []).resolve(
        incident,
        user_id=7,
    )

    assert resolved.stable_key() == "incident:INC-42"
    assert resolved.related_scopes[0].runtime_target["status"] == "resolved"
    assert resolved.related_scopes[1].runtime_target["resource_type"] == "node"
    assert len(adapter.calls) == 1


@pytest.mark.parametrize(
    ("scope_type", "field_name", "kwargs"),
    [
        ("service", "service_name", {"cluster_name": "prod", "namespace": "order"}),
        (
            "workload",
            "workload_name",
            {
                "cluster_name": "prod",
                "namespace": "order",
                "workload_kind": "Deployment",
            },
        ),
        ("pod", "pod_name", {"cluster_name": "prod", "namespace": "order"}),
        ("node", "node_name", {"cluster_name": "prod"}),
        ("cluster", "cluster_name", {}),
        ("incident", "incident_id", {}),
    ],
)
def test_stable_identifiers_reject_whitespace_for_all_scope_types(scope_type, field_name, kwargs):
    with pytest.raises(ValueError, match=field_name):
        DiagnosisScope(scope_type=scope_type, **kwargs, **{field_name: " \t "})


@pytest.mark.parametrize(
    ("scope_type", "field_name", "kwargs"),
    [
        (
            "service",
            "cluster_name",
            {"namespace": "order", "service_name": "order-service"},
        ),
        (
            "workload",
            "namespace",
            {
                "cluster_name": "prod",
                "workload_kind": "Deployment",
                "workload_name": "order-api",
            },
        ),
        (
            "pod",
            "pod_name",
            {"cluster_name": "prod", "namespace": "order"},
        ),
        ("node", "node_name", {"cluster_name": "prod"}),
        ("cluster", "cluster_name", {}),
        ("incident", "incident_id", {}),
    ],
)
def test_stable_identifiers_reject_colons_for_all_scope_types(scope_type, field_name, kwargs):
    with pytest.raises(ValueError, match=field_name):
        DiagnosisScope(scope_type=scope_type, **kwargs, **{field_name: "bad:value"})


def test_stable_identifiers_are_trimmed_and_cannot_collide():
    scope = DiagnosisScope(
        scope_type="service",
        cluster_name=" prod ",
        namespace=" order ",
        service_name=" order-service ",
    )

    assert scope.stable_key() == "service:prod:order:order-service"
    with pytest.raises(ValueError, match="cluster_name"):
        DiagnosisScope(
            scope_type="service",
            cluster_name="a:b",
            namespace="c",
            service_name="d",
        )
    with pytest.raises(ValueError, match="namespace"):
        DiagnosisScope(
            scope_type="service",
            cluster_name="a",
            namespace="b:c",
            service_name="d",
        )


def test_stable_identifiers_reject_non_strings_and_control_characters():
    with pytest.raises(ValueError, match="cluster_name"):
        DiagnosisScope(scope_type="cluster", cluster_name=123)
    with pytest.raises(ValueError, match="incident_id"):
        DiagnosisScope(scope_type="incident", incident_id="INC\n42")


def test_pod_resolution_matches_requested_container_and_selects_deterministically():
    connections = [
        {
            "id": "z-sidecar",
            "cluster_name": "prod",
            "namespace": "order",
            "pod_name": "order-api",
            "container_name": "sidecar",
            "owner_user_id": 7,
            "java_pid": 22,
            "status": "arthas_ready",
        },
        {
            "id": "a-app",
            "cluster_name": "prod",
            "namespace": "order",
            "pod_name": "order-api",
            "container_name": "app",
            "owner_user_id": 7,
            "java_pid": 11,
            "status": "arthas_ready",
        },
        {
            "id": "b-sidecar",
            "cluster_name": "prod",
            "namespace": "order",
            "pod_name": "order-api",
            "container_name": "sidecar",
            "owner_user_id": 7,
            "java_pid": 33,
            "status": "arthas_ready",
        },
    ]
    resolver = ScopeResolver(connection_provider=lambda: list(reversed(connections)))

    resolved = resolver.resolve(
        DiagnosisScope(
            scope_type="pod",
            cluster_name="prod",
            namespace="order",
            pod_name="order-api",
            container_name="sidecar",
        ),
        user_id=7,
    )

    assert resolved.runtime_target["container_name"] == "sidecar"
    assert resolved.runtime_target["connection_id"] == "b-sidecar"
    assert resolved.runtime_target["java_pid"] == 33


def test_pod_resolution_uses_exact_preferred_connection_from_same_pod_candidates():
    connections = [
        {
            "id": "conn-a",
            "cluster_name": "prod",
            "namespace": "order",
            "pod_name": "order-api",
            "container_name": "app",
            "owner_user_id": 7,
            "java_pid": 11,
            "status": "arthas_ready",
        },
        {
            "id": "conn-b",
            "cluster_name": "prod",
            "namespace": "order",
            "pod_name": "order-api",
            "container_name": "app",
            "owner_user_id": 7,
            "java_pid": 22,
            "status": "arthas_ready",
        },
    ]
    resolver = ScopeResolver(connection_provider=lambda: list(reversed(connections)))

    resolved = resolver.resolve(
        DiagnosisScope(
            scope_type="pod",
            cluster_name="prod",
            namespace="order",
            pod_name="order-api",
            container_name="app",
            runtime_target={"connection_id": "conn-b"},
        ),
        user_id=7,
    )

    assert resolved.runtime_target["connection_id"] == "conn-b"
    assert resolved.runtime_target["java_pid"] == 22


@pytest.mark.parametrize(
    "connections, preferred_id, container_name",
    [
        (
            [
                {
                    "id": "other-visible",
                    "cluster_name": "prod",
                    "namespace": "order",
                    "pod_name": "order-api",
                    "container_name": "app",
                    "owner_user_id": 7,
                }
            ],
            "missing",
            "app",
        ),
        (
            [
                {
                    "id": "preferred-hidden",
                    "cluster_name": "prod",
                    "namespace": "order",
                    "pod_name": "order-api",
                    "container_name": "app",
                    "owner_user_id": 8,
                },
                {
                    "id": "other-visible",
                    "cluster_name": "prod",
                    "namespace": "order",
                    "pod_name": "order-api",
                    "container_name": "app",
                    "owner_user_id": 7,
                },
            ],
            "preferred-hidden",
            "app",
        ),
        (
            [
                {
                    "id": "preferred-sidecar",
                    "cluster_name": "prod",
                    "namespace": "order",
                    "pod_name": "order-api",
                    "container_name": "sidecar",
                    "owner_user_id": 7,
                },
                {
                    "id": "other-visible",
                    "cluster_name": "prod",
                    "namespace": "order",
                    "pod_name": "order-api",
                    "container_name": "app",
                    "owner_user_id": 7,
                },
            ],
            "preferred-sidecar",
            "app",
        ),
    ],
)
def test_invalid_exact_preferred_connection_is_unresolved_without_live_fallback(
    connections, preferred_id, container_name
):
    resolver = ScopeResolver(database=NoDatabaseFallback(), connection_provider=lambda: connections)

    resolved = resolver.resolve(
        DiagnosisScope(
            scope_type="pod",
            cluster_name="prod",
            namespace="order",
            pod_name="order-api",
            container_name=container_name,
            runtime_target={"connection_id": preferred_id},
        ),
        user_id=7,
    )

    assert resolved.runtime_target["status"] == "unresolved"
    assert "connection_id" not in resolved.runtime_target


def test_exact_preferred_connection_does_not_treat_missing_scope_container_as_wildcard():
    resolver = ScopeResolver(
        database=NoDatabaseFallback(),
        connection_provider=lambda: [
            {
                "id": "preferred-app",
                "cluster_name": "prod",
                "namespace": "order",
                "pod_name": "order-api",
                "container_name": "app",
                "owner_user_id": 7,
            }
        ],
    )

    resolved = resolver.resolve(
        DiagnosisScope(
            scope_type="pod",
            cluster_name="prod",
            namespace="order",
            pod_name="order-api",
            runtime_target={"connection_id": "preferred-app"},
        ),
        user_id=7,
    )

    assert resolved.runtime_target["status"] == "unresolved"
    assert "connection_id" not in resolved.runtime_target


@pytest.mark.parametrize("status", ["disconnected", "failed", "dead"])
def test_inactive_exact_preferred_connection_is_unresolved(status):
    resolver = ScopeResolver(
        database=NoDatabaseFallback(),
        connection_provider=lambda: [
            {
                "id": "preferred-app",
                "cluster_name": "prod",
                "namespace": "order",
                "pod_name": "order-api",
                "container_name": "app",
                "owner_user_id": 7,
                "status": status,
            }
        ],
    )

    resolved = resolver.resolve(
        DiagnosisScope(
            scope_type="pod",
            cluster_name="prod",
            namespace="order",
            pod_name="order-api",
            container_name="app",
            runtime_target={"connection_id": "preferred-app"},
        ),
        user_id=7,
    )

    assert resolved.runtime_target["status"] == "unresolved"
    assert "connection_id" not in resolved.runtime_target


@pytest.mark.parametrize("status", ["failed", "disconnected", "dead", "stopped"])
def test_inactive_database_fallback_connection_is_unresolved(status):
    resolver = ScopeResolver(
        database=ConnectionDatabase(
            [
                {
                    "id": "database-app",
                    "cluster_name": "prod",
                    "namespace": "order",
                    "pod_name": "order-api",
                    "container_name": "app",
                    "owner_user_id": 7,
                    "status": status,
                }
            ]
        ),
        connection_provider=lambda: [],
    )

    resolved = resolver.resolve(
        DiagnosisScope(
            scope_type="pod",
            cluster_name="prod",
            namespace="order",
            pod_name="order-api",
            container_name="app",
        ),
        user_id=7,
    )

    assert resolved.runtime_target["status"] == "unresolved"
    assert "connection_id" not in resolved.runtime_target


def test_arthas_upgrading_exact_preferred_connection_remains_resolved():
    resolver = ScopeResolver(
        connection_provider=lambda: [
            {
                "id": "preferred-app",
                "cluster_name": "prod",
                "namespace": "order",
                "pod_name": "order-api",
                "container_name": "app",
                "owner_user_id": 7,
                "status": "arthas_upgrading",
                "level": "pod",
            }
        ]
    )

    resolved = resolver.resolve(
        DiagnosisScope(
            scope_type="pod",
            cluster_name="prod",
            namespace="order",
            pod_name="order-api",
            container_name="app",
            runtime_target={"connection_id": "preferred-app"},
        ),
        user_id=7,
    )

    assert resolved.runtime_target["status"] == "resolved"
    assert resolved.runtime_target["connection_id"] == "preferred-app"


def test_default_live_pool_snapshot_enriches_container_identity(monkeypatch):
    from backend import app_context

    connection = type(
        "Connection",
        (),
        {
            "target": type(
                "Target",
                (),
                {
                    "cluster_name": "prod",
                    "namespace": "order",
                    "pod_name": "order-api",
                    "container": "sidecar",
                },
            )(),
            "java_pid": 44,
            "local_port": 18563,
        },
    )()
    pool_connection = type("PoolConnection", (), {"conn": connection})()

    class Pool:
        def list_all(self):
            return [
                {
                    "id": "prod/order/order-api@u7",
                    "cluster_name": "prod",
                    "namespace": "order",
                    "pod_name": "order-api",
                    "owner_user_id": 7,
                    "java_pid": 44,
                    "status": "arthas_ready",
                }
            ]

        def get(self, connection_id):
            assert connection_id == "prod/order/order-api@u7"
            return pool_connection

    monkeypatch.setattr(app_context, "get_connection_pool", lambda: Pool())

    resolved = ScopeResolver(database=ConnectionDatabase([])).resolve(
        DiagnosisScope(
            scope_type="pod",
            cluster_name="prod",
            namespace="order",
            pod_name="order-api",
            container_name="sidecar",
        ),
        user_id=7,
    )

    assert resolved.runtime_target["status"] == "resolved"
    assert resolved.runtime_target["container_name"] == "sidecar"


def test_incident_from_dict_rejects_excessive_depth_and_cardinality():
    nested = {"scope_type": "cluster", "cluster_name": "prod"}
    for index in range(MAX_INCIDENT_DEPTH + 1):
        nested = {
            "scope_type": "incident",
            "incident_id": f"INC-depth-{index}",
            "related_scopes": [nested],
        }

    with pytest.raises(ValueError, match="maximum depth"):
        DiagnosisScope.from_dict(nested)


@pytest.mark.parametrize("scope_type", ["service", "workload"])
def test_pod_backed_scope_requires_resolver_provenance_bound_to_stable_scope(scope_type):
    identity = (
        {"service_name": "orders"}
        if scope_type == "service"
        else {"workload_kind": "Deployment", "workload_name": "orders"}
    )
    scope = DiagnosisScope(scope_type=scope_type, cluster_name="prod", namespace="orders", **identity)
    forged = {
        "status": "resolved", "cluster_name": "prod", "namespace": "orders",
        "pod_name": "arbitrary-pod", **identity,
    }
    resolved = ScopeResolver(k8s_resolver=lambda scope, user_id: forged).resolve(scope, 7)

    assert resolved.stable_key() == scope.stable_key()
    assert resolved.runtime_target["status"] == "unresolved"
    assert "pod_name" not in resolved.runtime_target


@pytest.mark.parametrize("scope_type", ["service", "workload"])
def test_pod_backed_scope_rejects_resolver_result_with_changed_stable_scope(scope_type):
    identity = (
        {"service_name": "orders"}
        if scope_type == "service"
        else {"workload_kind": "Deployment", "workload_name": "orders"}
    )
    scope = DiagnosisScope(scope_type=scope_type, cluster_name="prod", namespace="orders", **identity)
    changed = DiagnosisScope(scope_type=scope_type, cluster_name="prod", namespace="other", **identity)
    changed.runtime_target = {"status": "resolved", "pod_name": "orders-1"}
    resolved = ScopeResolver(k8s_resolver=lambda scope, user_id: changed).resolve(scope, 7)

    assert resolved.stable_key() == scope.stable_key()
    assert resolved.runtime_target["status"] == "unresolved"


@pytest.mark.parametrize("scope_type", ["service", "workload"])
def test_pod_backed_scope_accepts_authoritative_bound_resolver_target(scope_type):
    identity = (
        {"service_name": "orders"}
        if scope_type == "service"
        else {"workload_kind": "Deployment", "workload_name": "orders"}
    )
    scope = DiagnosisScope(scope_type=scope_type, cluster_name="prod", namespace="orders", **identity)
    proof_key = "resolved_service_name" if scope_type == "service" else "resolved_workload_name"
    target = {
        "status": "resolved", "cluster_name": "prod", "namespace": "orders",
        "pod_name": "orders-1", "container_name": "app", **identity,
        f"resolved_from_{scope_type}": True, proof_key: "orders", "label_selector": "app=orders",
    }
    resolved = ScopeResolver(k8s_resolver=lambda scope, user_id: target).resolve(scope, 7)

    assert resolved.stable_key() == scope.stable_key()
    assert resolved.runtime_target["pod_name"] == "orders-1"
    assert resolved.runtime_target[proof_key] == "orders"

    too_many = {
        "scope_type": "incident",
        "incident_id": "INC-many",
        "related_scopes": [
            {"scope_type": "cluster", "cluster_name": f"cluster-{index}"}
            for index in range(MAX_RELATED_SCOPES + 1)
        ],
    }
    with pytest.raises(ValueError, match="maximum related scopes"):
        DiagnosisScope.from_dict(too_many)


def test_incident_cycle_is_rejected_and_runtime_target_does_not_duplicate_children():
    incident = DiagnosisScope(scope_type="incident", incident_id="INC-cycle")
    incident.related_scopes.append(incident)

    with pytest.raises(ValueError, match="cycle"):
        incident.to_dict()

    acyclic = DiagnosisScope(
        scope_type="incident",
        incident_id="INC-safe",
        related_scopes=[
            DiagnosisScope(scope_type="node", cluster_name="prod", node_name="node-a")
        ],
    )
    resolved = ScopeResolver(connection_provider=lambda: []).resolve(acyclic, user_id=7)

    assert "related_scopes" not in resolved.runtime_target
    assert resolved.runtime_target["related_scope_keys"] == ["node:prod:node-a"]
