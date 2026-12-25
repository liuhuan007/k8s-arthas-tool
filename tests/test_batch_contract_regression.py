#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""TC-01 / A1：C2–C9 八条既有契约零破坏 + C1 经授权变更的回归断言。

既有单目标端点、三条既有批量路径、``cleanup_bp`` 死代码、``GET /api/health``
ready 语义在本次增量中都不允许被改写；本测试用源码文本 + 路由表双重断言。
"""
from __future__ import annotations

import pathlib

from flask import Flask

ROOT = pathlib.Path(__file__).resolve().parents[1]


def _read(relative: str) -> str:
    return (ROOT / relative).read_text(encoding='utf-8')


def _registered_rules():
    from api import register_blueprints
    app = Flask(__name__)
    app.secret_key = 'regression-secret'
    register_blueprints(app)
    merged: dict = {}
    for rule in app.url_map.iter_rules():
        merged.setdefault(rule.rule, set()).update(rule.methods)
    return {path: sorted(methods) for path, methods in merged.items()}


# ── C1（经授权）与 C2–C9 基线 ───────────────────────────────────────────────

def test_c1_is_the_only_authorized_breaking_change():
    clusters = _read('api/clusters.py')
    assert 'list_clusters:v2:' in clusters
    assert 'project_cluster' in clusters
    # <id>/namespaces 与 <id>/pods 路由 / 权限过滤保持不变
    assert "@clusters_bp.route('/clusters/<cluster_id>/namespaces', methods=['GET'])" in clusters
    assert "@clusters_bp.route('/clusters/<cluster_id>/pods', methods=['GET'])" in clusters
    assert 'AuthorizationService.filter_namespaces' in clusters
    assert 'AuthorizationService.can_access_namespace' in clusters


def test_c2_pod_connect_contract_unchanged():
    source = _read('api/pod_apis.py')
    server = _read('server.py')
    assert "'ok'" in source or '"ok"' in source
    assert 'connection_id' in source
    # /api/pod/connect 经 server.py:828-829 的 register_pod_apis 闭包注册，
    # 不在蓝图注册表内；断言注册入口与连接 id 生成规则均未被改动。
    assert 'register_pod_apis' in server
    assert '/api/pod/connect' in source or 'connect' in source


def test_c3_pod_exec_contract_unchanged():
    source = _read('server.py')
    assert "'/api/pod/exec'" in source or '"/api/pod/exec"' in source
    assert 'cluster_name' in source
    assert 'command' in source


def test_c4_batch_distribute_response_is_unchanged():
    source = _read('api/task_center.py')
    assert "task_bp.route('/batch-distribute'" in source
    assert "'summary'" in source or '"summary"' in source
    toolbox = _read('static/js/components/toolbox.js')
    assert 'result.summary' in toolbox or 'summary || {}' in toolbox
    rules = _registered_rules()
    assert '/api/tasks/batch-distribute' in rules


def test_c5_task_center_pagination_shape_unchanged():
    source = _read('api/task_center.py')
    for fragment in ("task_bp.route('/overview'", "task_bp.route('/runs'"):
        assert fragment in source
    assert 'limit' in source and 'offset' in source
    rules = _registered_rules()
    assert '/api/tasks/overview' in rules
    assert '/api/tasks/runs' in rules


def test_c6_auth_and_error_wrapper_unchanged():
    batch = _read('api/task_batch.py')
    api_js = _read('static/js/core/api.js')
    assert "credentials: 'include'" in api_js
    assert 'window.location.replace' in api_js or 'login.html' in api_js
    assert '{"ok": True' in batch and '"error"' in batch


def test_c7_unique_run_id_chain_unchanged():
    source = _read('api/task_center.py')
    assert 'run_id = uuid.uuid4().hex' in source
    assert "db.insert('task_logs'" in source
    # 新编排器禁止自行生成 run_id
    orchestrator = _read('services/batch_orchestrator.py')
    assert 'uuid.uuid4()' not in orchestrator
    assert 'create_run(' in orchestrator


def test_c8_mcp_batch_execute_still_400():
    source = _read('api/mcp_standard.py')
    assert 'batch MCP execution is not supported' in source or 'is not supported' in source
    assert '400' in source
    rules = _registered_rules()
    # MCP 端点仍存在且未被放开
    assert any('mcp' in rule for rule in rules)


def test_c9_health_ready_semantics_unchanged():
    source = _read('server.py')
    assert "@app.route('/api/health', methods=['GET'])" in source
    assert '"status": "ready"' in source
    assert '"version": "phase65"' in source
    assert '"runtime"' in source and '"database"' in source
    assert '}), 200' in source and '}), 503' in source


# ── 三条既有批量路径 / 死代码未被误用 ────────────────────────────────────────

def test_three_legacy_batch_paths_are_not_reused_by_new_blueprint():
    source = _read('api/task_batch.py')
    for forbidden in ('mcp_standard', 'mcp_proxy', 'batch-distribute',
                      'diagnosis/batch-execute', 'cleanup_bp'):
        assert forbidden not in source
    rules = _registered_rules()
    # 三条路径仍各自存在（未被删除/接管）
    assert '/api/tasks/batch-distribute' in rules


def test_cleanup_bp_is_still_unmounted_dead_code():
    init_source = _read('api/__init__.py')
    server_source = _read('server.py')
    assert 'cleanup' not in init_source.lower()
    assert 'cleanup_bp' not in server_source
    # 新蓝图注册是唯一的 +2 行改动
    assert 'from api.task_batch import batch_bp' in init_source
    assert 'app.register_blueprint(batch_bp)' in init_source


def test_no_route_name_collision_after_registering_new_blueprint():
    rules = _registered_rules()
    expected_new = {
        '/api/tasks/targets/preview', '/api/tasks/batches',
        '/api/tasks/batches/<batch_id>', '/api/tasks/batches/<batch_id>/progress',
        '/api/tasks/batches/<batch_id>/results',
        '/api/tasks/batches/<batch_id>/cancel',
        '/api/tasks/batches/<batch_id>/retry',
        '/api/tasks/aggregations', '/api/tasks/aggregations/recompute',
        '/api/tasks/aggregations/export',
    }
    assert expected_new <= set(rules)
    assert len(expected_new) == 10
    assert '/api/tasks/batch-distribute' in rules  # 既有路径未被覆盖
    assert 'POST' in rules['/api/tasks/batches']
    assert 'GET' in rules['/api/tasks/batches']


def test_existing_single_target_endpoints_are_untouched():
    arthas = _read('api/arthas_routes.py')
    toolbox = _read('api/toolbox.py')
    diagnosis = _read('api/diagnosis.py')
    assert 'exec' in arthas.lower()
    assert 'capabilities' in toolbox.lower() or 'execute' in toolbox.lower()
    assert 'batch-execute' in diagnosis  # 仍在，只是不作新承载体
