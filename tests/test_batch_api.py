#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""P0-13 / TC-01 / E-01~E-11：新端点请求/响应/错误码 + 蓝图注册契约。"""
from __future__ import annotations

import json
from types import SimpleNamespace

import pytest
from flask import Flask

import api.task_batch as batch_api
from services.batch_contracts import DEFAULT_LIMIT


class FakeOrchestrator:
    def __init__(self, batch_id="b_" + "1" * 32):
        self.batch_id = batch_id
        self.parent_run_id = "a" * 32
        self.cancelled = False
        self.retried = False

    def create_batch(self, payload, *, auto_start=True):
        return self.batch_id

    def describe_creation(self):
        return {"batch_id": self.batch_id, "parent_run_id": self.parent_run_id,
                "total": 2, "status_7": "pending", "deduplicated": 0,
                "requires_confirm": False, "idempotent_hit": False}

    def cancel(self):
        self.cancelled = True
        return {"batch_id": self.batch_id, "status_7": "cancelled",
                "cancelled_runs": 0, "orphan_runs": 0}

    def retry_only_failed(self, target_keys=None):
        self.retried = True
        return {"batch_id": self.batch_id, "new_run_ids": ["c" * 32],
                "skipped_success_targets": ["prod/node/ns/pod-0/app"],
                "original_terminal_unchanged": True}

    def resume_from_db(self, batch_id):
        return False


class FakeAggregation:
    def list_batches(self, limit=DEFAULT_LIMIT, offset=0, window_days=7):
        return {"batches": [{"batch_id": "b_" + "1" * 32,
                             "parent_run_id": "a" * 32, "status_7": "success"}],
                "total": 1, "limit": limit, "offset": offset}

    def get_batch_detail(self, batch_id):
        return None if batch_id == "missing" else {
            "batch_id": batch_id, "parent_run_id": "a" * 32,
            "status_7": "partial_success",
            "summary": {"success": 1, "failed": 1, "skipped": 0},
            "progress": {"done": 2, "total": 2, "percent": 100},
            "by_target_summary": [], "by_task_summary": [],
            "created_at": "", "finished_at": ""}

    def get_progress(self, batch_id):
        return None if batch_id == "missing" else {
            "done": 2, "total": 2, "percent": 100, "current_target": "",
            "retry_count": 0, "status_7": "success", "finished": True}

    def get_results(self, batch_id, limit=DEFAULT_LIMIT, offset=0,
                    status="", failure_code=""):
        return None if batch_id == "missing" else {
            "results": [{"run_id": "a" * 32, "status_7": "success"}],
            "total": 1, "limit": limit, "offset": offset}

    def aggregate(self, dimension, batch_id="", window_days=7,
                  limit=DEFAULT_LIMIT, offset=0):
        if dimension not in ("by_target", "by_task"):
            raise ValueError("dimension 非法")
        return {"items": [{"group_key": "k", "success_count": 1}],
                "total": 1, "limit": limit, "offset": offset}

    def recompute(self, batch_id, writer=None):
        return None if batch_id == "missing" else {
            "batch_id": batch_id, "aggregation_input_hash": "e" * 32,
            "unchanged": False, "aggregation": {"by_target": {}, "by_task": {}}}

    def export(self, dimension, fmt="json", batch_id="", actor_id=None):
        if dimension not in ("by_target", "by_task"):
            raise ValueError("dimension 非法")
        return b'{"items":[]}', "application/json", f"batch-{dimension}.{fmt}"

    def find_by_idempotency_key(self, key, window_days=7):
        return None

    def find_parent_row(self, batch_id, window_days=7):
        return None


class FakeResolver:
    @staticmethod
    def normalize_filter(raw):
        from services.batch_target_resolver import normalize_filter
        return normalize_filter(raw)

    def preview(self, filter_value, cluster, actor, limit=None):
        return {"targets": [{"target_key": "prod/node-a/default/java-0/app",
                             "cluster": cluster, "node": "node-a",
                             "namespace": "default", "pod": "java-0",
                             "container": "app", "labels": {},
                             "resource_type": "pod"}],
                "total": 1, "deduplicated": 0, "truncated": False,
                "requires_confirm": False}

    def set_runner(self, runner):
        pass


@pytest.fixture
def client(monkeypatch):
    app = Flask(__name__)
    app.secret_key = "batch-test-secret"
    app.config["TESTING"] = True
    # flask_login 的 LOGIN_DISABLED 绕过 @login_required；模块级 current_user 替身
    # 提供 id/is_admin，避免为契约测试初始化真实用户库。
    app.config["LOGIN_DISABLED"] = True
    app.register_blueprint(batch_api.batch_bp)
    monkeypatch.setattr(batch_api, "current_user",
                        SimpleNamespace(id=42, is_admin=True, is_authenticated=True))
    monkeypatch.setattr(batch_api, "_check_cluster", lambda cluster: None)
    monkeypatch.setattr(batch_api, "_check_namespaces", lambda cluster, f: None)
    monkeypatch.setattr(batch_api, "_aggregation_service", lambda: FakeAggregation())
    monkeypatch.setattr(batch_api, "BatchTargetResolver", FakeResolver)
    return app.test_client()


def _body(response):
    return response.get_json()


# ── TC-01 蓝图注册 / 路由不冲突 / 全部 @login_required ───────────────────────

def test_blueprint_registers_without_route_conflict():
    app = Flask(__name__)
    app.secret_key = "x"
    from api import register_blueprints
    register_blueprints(app)
    rules = {rule.rule for rule in app.url_map.iter_rules()}
    expected = {
        "/api/tasks/targets/preview", "/api/tasks/batches",
        "/api/tasks/batches/<batch_id>", "/api/tasks/batches/<batch_id>/progress",
        "/api/tasks/batches/<batch_id>/results",
        "/api/tasks/batches/<batch_id>/cancel",
        "/api/tasks/batches/<batch_id>/retry",
        "/api/tasks/aggregations", "/api/tasks/aggregations/recompute",
        "/api/tasks/aggregations/export",
    }
    assert expected <= rules
    # 既有端点仍在（C2–C9 零破坏）
    assert "/api/clusters" in rules
    assert "/api/tasks/runs" in rules
    assert "/api/tasks/overview" in rules
    assert "/api/tasks/batch-distribute" in rules


def test_all_batch_endpoints_require_login():
    import pathlib
    source = pathlib.Path(batch_api.__file__).read_text(encoding="utf-8")
    decorators = [line.strip() for line in source.splitlines()
                  if line.strip().startswith("@login_required")]
    assert len(decorators) == 11
    assert source.count("@batch_bp.route(") == 11
    assert "Blueprint('task_batch'" in source


def test_three_legacy_batch_paths_are_not_reused():
    import pathlib
    source = pathlib.Path(batch_api.__file__).read_text(encoding="utf-8")
    for forbidden in ("mcp_standard", "mcp_proxy", "batch-distribute",
                      "diagnosis/batch-execute", "cleanup_bp",
                      "workflow_engine", "skill_workflow", "pod_monitor"):
        assert forbidden not in source


# ── E-01~E-11 请求/响应形状 ─────────────────────────────────────────────────

def test_e01_preview_returns_contract_shape(client):
    response = client.post("/api/tasks/targets/preview",
                           json={"cluster": "prod-a",
                                 "filter": {"namespace": ["default"]}})
    assert response.status_code == 200
    body = _body(response)
    assert body["ok"] is True
    assert set(body["data"]) == {"targets", "total", "deduplicated",
                                 "truncated", "requires_confirm"}
    assert body["data"]["targets"][0]["node"] == "node-a"


def test_e02_create_batch_and_e03_list(client, monkeypatch):
    fake = FakeOrchestrator()
    monkeypatch.setattr(batch_api, "_new_orchestrator", lambda: fake)
    response = client.post("/api/tasks/batches", json={
        "cluster": "prod-a", "command": "kubectl get pods",
        "filter": {"namespace": ["default"]}, "confirmed": True})
    assert response.status_code == 200
    body = _body(response)
    assert body["ok"] is True and body["data"]["status_7"] == "pending"
    assert body["data"]["batch_id"].startswith("b_")
    listing = _body(client.get("/api/tasks/batches?limit=5&offset=0"))
    assert set(listing["data"]) == {"batches", "total", "limit", "offset"}


def test_e04_e05_e06_detail_progress_results(client):
    detail = _body(client.get("/api/tasks/batches/b_1"))
    assert detail["ok"] is True
    assert detail["data"]["status_7"] == "partial_success"
    progress = _body(client.get("/api/tasks/batches/b_1/progress"))
    assert progress["data"]["percent"] == 100
    assert progress["data"]["finished"] is True
    results = _body(client.get(
        "/api/tasks/batches/b_1/results?limit=1&failure_code=timeout"))
    assert set(results["data"]) == {"results", "total", "limit", "offset"}


def test_e04_e05_e06_missing_batch_returns_404(client):
    assert client.get("/api/tasks/batches/missing").status_code == 404
    assert client.get("/api/tasks/batches/missing/progress").status_code == 404
    assert client.get("/api/tasks/batches/missing/results").status_code == 404


def test_e07_cancel_and_e08_retry(client, monkeypatch):
    fake = FakeOrchestrator()
    monkeypatch.setattr(batch_api, "_orchestrator_for", lambda batch_id: fake)
    cancelled = _body(client.post("/api/tasks/batches/b_1/cancel", json={}))
    assert cancelled["data"]["status_7"] == "cancelled"
    assert cancelled["data"]["orphan_runs"] == 0
    retried = _body(client.post("/api/tasks/batches/b_1/retry",
                                json={"only_failed": True}))
    assert retried["data"]["original_terminal_unchanged"] is True
    assert len(retried["data"]["new_run_ids"]) == 1
    rejected = client.post("/api/tasks/batches/b_1/retry",
                           json={"only_failed": False})
    assert rejected.status_code == 400


def test_e09_e10_e11_aggregation_recompute_export(client):
    aggregation = _body(client.get(
        "/api/tasks/aggregations?dimension=by_target&limit=5"))
    assert aggregation["ok"] is True
    assert set(aggregation["data"]) == {"items", "total", "limit", "offset"}
    invalid = client.get("/api/tasks/aggregations?dimension=bogus")
    assert invalid.status_code == 400
    recomputed = _body(client.post("/api/tasks/aggregations/recompute",
                                   json={"batch_id": "b_1"}))
    assert recomputed["data"]["unchanged"] is False
    assert client.post("/api/tasks/aggregations/recompute",
                       json={"batch_id": "missing"}).status_code == 404
    exported = client.get(
        "/api/tasks/aggregations/export?dimension=by_task&format=json")
    assert exported.status_code == 200
    assert exported.mimetype == "application/json"
    assert "attachment" in exported.headers["Content-Disposition"]


def test_e02_unsupported_node_execution_target(client, monkeypatch):
    from services.batch_target_resolver import BatchUnsupportedError

    def fake_new_orchestrator():
        raise BatchUnsupportedError()

    monkeypatch.setattr(batch_api, "_new_orchestrator", fake_new_orchestrator)
    response = client.post("/api/tasks/batches", json={
        "cluster": "prod-a", "command": "kubectl get nodes",
        "filter": {"resource_type": "node"}})
    assert response.status_code == 400
    body = _body(response)
    assert body["ok"] is False
    assert body["failure_code"] == "unsupported"
    assert body["retryable"] is False
    assert "筛选条件" in body["error"]


def test_e02_requires_explicit_confirm(client, monkeypatch):
    from services.batch_orchestrator import BatchConfirmRequired

    def fake_new_orchestrator():
        raise BatchConfirmRequired()

    monkeypatch.setattr(batch_api, "_new_orchestrator", fake_new_orchestrator)
    response = client.post("/api/tasks/batches", json={
        "cluster": "prod-a", "command": "kubectl get pods",
        "filter": {"namespace": []}})
    assert response.status_code == 409
    assert _body(response)["ok"] is False


def test_error_response_never_leaks_raw_kubectl_detail(client, monkeypatch):
    def fake_new_orchestrator():
        raise RuntimeError("pods not found --token=abcdef123456 10.1.2.3")

    monkeypatch.setattr(batch_api, "_new_orchestrator", fake_new_orchestrator)
    body = _body(client.post("/api/tasks/batches", json={
        "cluster": "prod-a", "command": "x", "filter": {}}))
    assert body["ok"] is False
    assert "abcdef123456" not in json.dumps(body)
    assert "10.1.2.3" not in json.dumps(body)


def test_unified_response_wrapper_is_c6_compatible(client):
    body = _body(client.get("/api/tasks/batches?limit=1"))
    assert "ok" in body and "data" in body
    failed = _body(client.post("/api/tasks/aggregations/recompute", json={}))
    assert failed["ok"] is False
    assert "error" in failed
    assert "failure_code" in failed
    assert "retryable" in failed
