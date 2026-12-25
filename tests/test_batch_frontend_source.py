#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""T04 前端源码契约断言（TC-13 / TC-23 / S12 / A8 / A14）。

沿用既有 ``test_cluster_management_frontend.py`` / ``test_task_center_frontend.py``
的「源码文本断言」风格：断言新增组件复用既有函数、进度轮询指向 E-05、
无 WebSocket、C1 编辑链路不提交脱敏占位符。
"""
from __future__ import annotations

import pathlib

ROOT = pathlib.Path(__file__).resolve().parents[1]
COMPONENTS = ROOT / 'static' / 'js' / 'components'
APP_UI = (ROOT / 'static' / 'js' / 'app-ui.js').read_text(encoding='utf-8')
INDEX = (ROOT / 'static' / 'index.html').read_text(encoding='utf-8')
API_JS = (ROOT / 'static' / 'js' / 'core' / 'api.js').read_text(encoding='utf-8')
TOOLBOX = (COMPONENTS / 'toolbox.js').read_text(encoding='utf-8')
EXECUTION_PROGRESS = (COMPONENTS / 'execution-progress.js').read_text(encoding='utf-8')
MULTI_CONN = (COMPONENTS / 'multi-conn-selector.js').read_text(encoding='utf-8')
ERROR_NOTIFICATION = (COMPONENTS / 'error-notification.js').read_text(encoding='utf-8')
DASHBOARD = (COMPONENTS / 'batch-dashboard.js').read_text(encoding='utf-8')
TARGET_SELECTOR = (COMPONENTS / 'batch-target-selector.js').read_text(encoding='utf-8')


# ── 新增组件存在性与全局导出 ──────────────────────────────────────────────────

def test_new_components_exist_and_export_globals():
    assert (COMPONENTS / 'batch-dashboard.js').is_file()
    assert (COMPONENTS / 'batch-target-selector.js').is_file()
    assert 'window.BatchDashboard = BatchDashboard' in DASHBOARD
    assert 'window.BatchTargetSelector = BatchTargetSelector' in TARGET_SELECTOR


def test_new_components_reuse_existing_api_helpers():
    # 复用 api.js safePost / safeGet，不重写请求封装（R-10）
    assert 'async function safePost(' in API_JS
    assert 'async function safeGet(' in API_JS
    assert "credentials: 'include'" in API_JS
    for source in (DASHBOARD, TARGET_SELECTOR):
        assert 'safeGet(' in source
    assert 'safePost(' in TARGET_SELECTOR
    assert 'fetch(' not in DASHBOARD
    assert 'fetch(' not in TARGET_SELECTOR


def test_new_components_reuse_existing_render_semantics():
    # 复用 toolbox.js 的批量结果徽标 / 汇总语义，不重写渲染逻辑
    assert 'renderBatchSummary' in TOOLBOX
    assert 'batch-result-badge' in TOOLBOX
    assert 'batch-result-badge' in DASHBOARD
    assert 'renderBatchSummary' in DASHBOARD


def test_no_new_visual_style_is_invented():
    """沿用项目既有 CSS 变量体系，不引入框架、不自创配色。"""
    for source in (DASHBOARD, TARGET_SELECTOR):
        assert 'var(--bg' in source or 'var(--bg)' in source
        assert 'var(--a' in source or 'var(--a)' in source
        assert 'var(--tx' in source or 'var(--tx)' in source
        assert 'var(--mono)' in source
        assert 'prefers-reduced-motion' in source  # ui-ux-pro-max 无障碍规则
        assert 'focus-visible' in source or ':focus' in source
        assert 'React' not in source and 'Vue' not in source and 'import ' not in source


# ── TC-13 2 秒轮询指向 E-05、终态稳定、无 WebSocket ──────────────────────────

def test_progress_polling_points_to_e05_with_2s_interval():
    assert '_POLL_INTERVAL = 2000' in EXECUTION_PROGRESS
    assert '_MAX_POLL_ATTEMPTS = 150' in EXECUTION_PROGRESS
    for source in (DASHBOARD, TARGET_SELECTOR):
        assert '_POLL_INTERVAL = 2000' in source
        assert '_MAX_POLL_ATTEMPTS = 150' in source
        assert "'/tasks/batches/' + encodeURIComponent" in source
        assert "/progress" in source
        assert 'setInterval' in source
        assert 'stopProgressPolling' in source


def test_no_websocket_usage_in_new_components():
    import re
    for source in (DASHBOARD, TARGET_SELECTOR):
        # 去掉块注释后再断言（注释里说明「不启用」是允许的，代码里不得出现）
        code = re.sub(r'/\*[\s\S]*?\*/', '', source)
        assert 'WebSocket' not in code
        assert 'websocket-client' not in code
        assert 'ws://' not in code
        assert 'new WebSocket(' not in code


def test_partial_success_and_failure_code_filtering_are_rendered():
    assert 'partial_success' in DASHBOARD
    assert 'interrupted' in DASHBOARD
    assert 'failure_code_distribution' in DASHBOARD
    assert 'bdFailureCode' in DASHBOARD
    for code in ('target_not_found', 'forbidden', 'connection_lost', 'timeout',
                 'credential_invalid', 'cancelled', 'unsupported', 'unknown'):
        assert code in DASHBOARD


# ── TC-23 C1 前端全链路兼容 ──────────────────────────────────────────────────

def test_tc23_load_clusters_does_not_render_kubeconfig_plaintext():
    assert 'async function loadClusters()' in APP_UI
    # 只消费白名单字段，kubeconfig 仅作存在性判断
    assert "id: c.id || '', name: c.name || '', context: c.context || ''" in APP_UI
    assert 'MASKED_KUBECONFIG_PLACEHOLDER' in APP_UI
    assert 'kubeconfig 值仅作存在性判断' in APP_UI


def test_tc23_edit_form_leaves_masked_value_empty_and_never_submits_it():
    assert 'function openEditCluster(name)' in APP_UI
    assert 'isMaskedKubeconfig(c.kubeconfig)' in APP_UI
    assert "kcEl.value = ''" in APP_UI
    assert '留空表示不修改 kubeconfig' in APP_UI
    assert "kcEl.dataset.masked = '1'" in APP_UI
    assert '不可提交脱敏占位符' in APP_UI
    assert 'if (keepKubeconfig) payload.kubeconfig = kc;' in APP_UI
    # 绝不把占位符写进请求体
    assert 'JSON.stringify({name, kubeconfig:kc, context:ctx})' not in APP_UI


def test_tc23_fetch_contexts_rejects_masked_placeholder():
    assert 'async function fetchCtxs()' in APP_UI
    assert "if(!kc || isMaskedKubeconfig(kc))" in APP_UI
    assert '脱敏占位符不可用于读取 context' in APP_UI


def test_tc23_test_connection_uses_only_cluster_id_and_credentials_include():
    assert 'async function pingCluster(' in APP_UI
    assert "clusters/${encodeURIComponent(name)}/test" in APP_UI
    assert "credentials: 'include'" in APP_UI
    # 测试连接不读取 kubeconfig 值（仅 toast 文案可能提到该词）
    body = APP_UI[APP_UI.index('async function pingCluster('):
                  APP_UI.index('async function delCluster(')]
    assert 'c.kubeconfig' not in body
    assert 'mKc' not in body
    assert "fetch(`${API}/clusters/${encodeURIComponent(name)}/test`" in body


def test_tc23_add_cluster_flow_still_requires_real_path():
    assert 'function openAddCluster()' in APP_UI
    assert "kcEl.dataset.masked = '0'" in APP_UI
    assert "if(!name || (!_editingCluster && !kc))" in APP_UI
    assert "'名称和路径必填'" in APP_UI


def test_tc23_existing_cluster_management_markup_is_intact():
    assert 'id="mSaveBtn"' in INDEX
    assert 'mKc' in APP_UI


# ── P1-05 多选 / P1-06 失败分类码映射 ───────────────────────────────────────

def test_multi_conn_selector_multi_select_is_backward_compatible():
    assert 'window.MultiConnSelector = MultiConnSelector' in MULTI_CONN
    assert 'function show(' in MULTI_CONN
    assert 'options.multiple' in MULTI_CONN
    assert '_multiple = !!(options && options.multiple)' in MULTI_CONN
    assert 'getSelectedTargets' in MULTI_CONN
    assert 'getSelected' in MULTI_CONN
    assert 'indeterminate' in MULTI_CONN
    assert 'mcsSelectAll' in MULTI_CONN
    # 既有单选调用方零回归
    assert '_connections.length === 1' in MULTI_CONN
    assert '自动选中' in MULTI_CONN


def test_error_notification_adds_failure_code_mapping_without_changing_existing_api():
    assert 'window.BatchFailureMessages = BatchFailureMessages' in ERROR_NOTIFICATION
    assert 'window.showBatchFailure = showBatchFailure' in ERROR_NOTIFICATION
    assert 'function showBatchFailure(' in ERROR_NOTIFICATION
    for code in ('target_not_found', 'forbidden', 'connection_lost', 'timeout',
                 'credential_invalid', 'cancelled', 'unsupported', 'unknown'):
        assert code in ERROR_NOTIFICATION
    assert '本迭代不支持 node 直连执行，请改用 node 作为筛选条件' in ERROR_NOTIFICATION
    # 既有三个 show*Error 签名不变
    for name in ('showApiError', 'showPodError', 'showArthasError'):
        assert f'function {name}(' in ERROR_NOTIFICATION
    assert 'Object.keys(BatchFailureMessages).forEach' in ERROR_NOTIFICATION


def test_batch_components_use_new_endpoints_only():
    """不得引用三条既有批量路径或死代码。"""
    for source in (DASHBOARD, TARGET_SELECTOR):
        for forbidden in ('batch-distribute', 'mcp/v1/execute',
                          'diagnosis/batch-execute', 'cleanup_bp'):
            assert forbidden not in source
    assert '/tasks/aggregations' in DASHBOARD
    assert '/tasks/batches/' in DASHBOARD
    assert '/tasks/targets/preview' in TARGET_SELECTOR


def test_new_components_are_loaded_without_touching_frozen_index_html():
    """index.html 冻结（仅 5 个既有文件可改），由已加载组件懒加载引导注入。"""
    assert 'js/components/multi-conn-selector.js' in INDEX
    assert 'ensureBatchComponents' in MULTI_CONN
    assert 'batch-target-selector.js' in MULTI_CONN
    assert 'batch-dashboard.js' in MULTI_CONN
    assert 'window.BatchComponents' in MULTI_CONN
    # 断言引导是幂等的：重复注入前检查已存在的 script
    assert "document.querySelector('script[src=" in MULTI_CONN
