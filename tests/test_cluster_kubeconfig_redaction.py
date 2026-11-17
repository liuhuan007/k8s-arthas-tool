#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""TC-22：C1 经授权变更 —— ``GET /api/clusters`` 响应「绝不外泄」扫描命中率 0。

覆盖：
- 字段名 ``kubeconfig`` 保留、值脱敏且**不含路径片段**；
- ``id`` / ``name`` / ``context`` 保持可用；
- 字段白名单投影（额外敏感字段不外泄）；
- **缓存命中场景**：连续两次调用（第二次命中 query_cache）都不得返回明文；
- cache key 升级（旧版脱敏前缓存不会被命中）；
- ``<id>/namespaces`` / ``<id>/pods`` 路由形状保持不变。
"""
from __future__ import annotations

import json
from types import SimpleNamespace

import pytest
from flask import Flask

import api.clusters as clusters_api
from services.batch_redaction import (
    CLUSTER_WHITELIST_FIELDS, MASKED_KUBECONFIG, scan_payload_never_leak,
)
from services.cache_service import query_cache

RAW_CLUSTERS = [
    {
        "id": "e272008a", "name": "性能环境",
        "kubeconfig": "C:\\Users\\Administrator\\.kube\\config-performance",
        "context": "kubernetes-admin@cluster.local",
        "client_key_data": "LS0tLS1CRUdJTiBQUklWQVRFIEtFWS0tLS0t",
    },
    {
        "id": "87ca21d0", "name": "内部环境",
        "kubeconfig": "/home/alice/.kube/config",
        "context": "kubernetes-admin@cluster.local",
        "token": "abcdef1234567890",
    },
]


@pytest.fixture
def app(monkeypatch):
    flask_app = Flask(__name__)
    flask_app.secret_key = "clusters-test-secret"
    flask_app.config["TESTING"] = True
    flask_app.config["LOGIN_DISABLED"] = True
    flask_app.register_blueprint(clusters_api.clusters_bp)
    monkeypatch.setattr(clusters_api, "_load_clusters", lambda: RAW_CLUSTERS)
    monkeypatch.setattr(clusters_api, "current_user",
                        SimpleNamespace(id=1, is_admin=True, is_authenticated=True))
    query_cache.clear()
    return flask_app


def _get(client, path="/api/clusters"):
    return client.get(path)


def test_c1_response_has_zero_never_leak_hits(app):
    with app.test_client() as client:
        response = _get(client)
        assert response.status_code == 200
        body = response.get_json()
        assert scan_payload_never_leak(body) == []
        text = json.dumps(body, ensure_ascii=False)
        for secret in ("C:\\Users", ".kube", "config-performance",
                       "/home/alice", "LS0tLS1CRUdJTi", "abcdef1234567890"):
            assert secret not in text


def test_c1_keeps_kubeconfig_field_name_with_masked_value(app):
    with app.test_client() as client:
        clusters = _get(client).get_json()["clusters"]
        assert len(clusters) == 2
        for item in clusters:
            assert "kubeconfig" in item  # 字段名保留，前端不 undefined
            assert item["kubeconfig"] == MASKED_KUBECONFIG
            assert "/" not in item["kubeconfig"]
            assert "\\" not in item["kubeconfig"]


def test_c1_whitelist_projection_preserves_id_name_context(app):
    with app.test_client() as client:
        clusters = _get(client).get_json()["clusters"]
        for item in clusters:
            assert set(item.keys()) == set(CLUSTER_WHITELIST_FIELDS)
            assert item["id"] and item["name"] and item["context"]
        assert clusters[0]["id"] == "e272008a"
        assert clusters[0]["name"] == "性能环境"
        assert clusters[0]["context"] == "kubernetes-admin@cluster.local"


def test_c1_cache_hit_never_returns_plaintext(app):
    """第二次调用命中 query_cache（TTL 300s）也必须是脱敏值。"""
    with app.test_client() as client:
        first = _get(client).get_json()
        # 断言第二次确实命中缓存（脱敏投影在 set 之前完成）
        cached = query_cache.get(
            "list_clusters:v2:admin=True:uid=1")
        assert cached is not None
        assert isinstance(cached, dict) and "clusters" in cached
        second = _get(client).get_json()
        assert first == second
        assert scan_payload_never_leak(cached) == []
        assert scan_payload_never_leak(second) == []


def test_c1_cache_key_is_version_upgraded(app):
    """旧版（脱敏前）cache key 写入明文，升级后不得被命中。"""
    query_cache.set("list_clusters:admin=True:uid=1",
                    {"clusters": RAW_CLUSTERS}, ttl=300)
    with app.test_client() as client:
        body = _get(client).get_json()
        assert scan_payload_never_leak(body) == []
        assert body["clusters"][0]["kubeconfig"] == MASKED_KUBECONFIG


def test_c1_projection_happens_before_cache_set(app):
    """源码断言：投影在 query_cache.set 之前完成（F-06）。"""
    import pathlib
    source = pathlib.Path(clusters_api.__file__).read_text(encoding="utf-8")
    body = source[source.index("def list_clusters"):source.index("def create_cluster")]
    assert "project_cluster" in body
    # 用最后一次出现（真正的调用语句）比较，避免命中注释/文档字符串
    assert body.rindex("project_cluster") < body.rindex("query_cache.set(")
    assert "list_clusters:v2:" in body
    assert "query_cache.set(cache_key, result, ttl=300)" in body


def test_c1_other_cluster_endpoints_are_unchanged():
    """``<id>/namespaces`` / ``<id>/pods`` / ``<id>/test`` 路由形状不变。"""
    import pathlib
    source = pathlib.Path(clusters_api.__file__).read_text(encoding="utf-8")
    assert "@clusters_bp.route('/clusters/<cluster_id>/namespaces', methods=['GET'])" in source
    assert "@clusters_bp.route('/clusters/<cluster_id>/pods', methods=['GET'])" in source
    assert "@clusters_bp.route('/clusters/<cluster_id>/test', methods=['POST'])" in source
    assert "AuthorizationService.filter_namespaces" in source
    assert "AuthorizationService.can_access_namespace" in source


def test_c1_project_cluster_is_idempotent():
    from services.batch_redaction import project_cluster
    once = project_cluster(RAW_CLUSTERS[0])
    twice = project_cluster(once)
    assert once == twice
    assert scan_payload_never_leak(once) == []
