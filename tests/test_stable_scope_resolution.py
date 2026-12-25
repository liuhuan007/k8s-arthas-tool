import json
from types import SimpleNamespace

import pytest

from api import task_center
from services.agent_harness.contracts import DiagnosisScope


def _pod(name):
    return {
        "metadata": {"name": name},
        "status": {
            "phase": "Running",
            "conditions": [{"type": "Ready", "status": "True"}],
        },
    }


@pytest.mark.parametrize("case", ["forged_selector", "service_unavailable", "empty_selector"])
def test_service_resolution_never_uses_unproven_pod_selectors(case):
    calls = []

    class Runner:
        def _run(self, args, timeout=30):
            calls.append(list(args))
            if "svc" in args:
                if case == "service_unavailable":
                    return 1, "", "forbidden"
                selector = {} if case == "empty_selector" else {"app": "order"}
                return 0, json.dumps({"spec": {"selector": selector}}), ""
            if "pods" in args:
                selector = args[args.index("-l") + 1]
                name = "unrelated" if selector == "app=unrelated" else "order-service"
                return 0, json.dumps({"items": [_pod(name)]}), ""
            return 1, "", "unsupported"

    payload = {
        "cluster_name": "prod",
        "namespace": "order",
        "service_name": "order-service",
        "pod_name": "",
        "label_selector": "app=unrelated" if case == "forged_selector" else "",
    }
    if case == "forged_selector":
        resolved = task_center._resolve_service_pod_target(payload, Runner())
        assert resolved["pod_name"] == "order-service"
        assert resolved["label_selector"] == "app=order"
        assert resolved["resolved_service_name"] == "order-service"
    else:
        with pytest.raises(ValueError, match="不能解析 Pod"):
            task_center._resolve_service_pod_target(payload, Runner())

    pod_queries = [call for call in calls if "pods" in call]
    if case == "forged_selector":
        assert pod_queries == [["-n", "order", "get", "pods", "-l", "app=order", "-o", "json"]]
    else:
        assert pod_queries == []


def test_service_resolution_does_not_fall_back_when_authoritative_selector_has_no_pod():
    selectors = []

    class Runner:
        def _run(self, args, timeout=30):
            if "svc" in args:
                return 0, json.dumps({"spec": {"selector": {"app": "order"}}}), ""
            selectors.append(args[args.index("-l") + 1])
            name = "order-service" if args[args.index("-l") + 1] == "app=order-service" else ""
            return 0, json.dumps({"items": [_pod(name)] if name else []}), ""

    with pytest.raises(ValueError, match="没有可执行 Pod"):
        task_center._resolve_service_pod_target({
            "cluster_name": "prod",
            "namespace": "order",
            "service_name": "order-service",
            "pod_name": "",
        }, Runner())

    assert selectors == ["app=order"]


@pytest.mark.parametrize("case", ["workload_unavailable", "invalid_json", "empty_selector", "no_matching_pod"])
def test_workload_resolution_uses_only_authoritative_selector(case, monkeypatch):
    import api.mcp_proxy as mcp_proxy

    selectors = []
    monkeypatch.setattr(
        task_center,
        "_execution_user",
        lambda user_id, task=None: SimpleNamespace(id=user_id, is_admin=True, is_proactive=False),
    )
    monkeypatch.setattr(
        task_center,
        "_get_cluster_config",
        lambda *args, **kwargs: {"kubeconfig": "", "context": ""},
    )
    monkeypatch.setattr(
        task_center.AuthorizationService,
        "require_namespace_access",
        lambda *args: (None, 200),
    )

    class Runner:
        def __init__(self, **kwargs):
            pass

        def _run(self, args, timeout=30):
            if "pods" in args:
                selector = args[args.index("-l") + 1]
                selectors.append(selector)
                name = "orders-deploy" if case == "no_matching_pod" and selector != "app=orders" else ""
                return 0, json.dumps({"items": [_pod(name)] if name else []}), ""
            if case == "workload_unavailable":
                return 1, "", "forbidden"
            if case == "invalid_json":
                return 0, "not-json", ""
            selector = {} if case == "empty_selector" else {"matchLabels": {"app": "orders"}}
            return 0, json.dumps({"spec": {"selector": selector}}), ""

    monkeypatch.setattr("backend.KubectlExecutor", Runner)
    scope = DiagnosisScope(
        scope_type="workload",
        cluster_name="prod",
        namespace="order",
        workload_kind="Deployment",
        workload_name="orders",
        container_name="app",
    )

    result = mcp_proxy._resolve_workload_runtime_target(scope, 7)

    assert result["status"] == "unresolved"
    if case == "no_matching_pod":
        assert selectors == ["app=orders"]
    else:
        assert selectors == []
