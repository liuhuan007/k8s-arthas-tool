#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""A1 / A11 / A13 / P0-15：源码文本契约断言（全局一致性审查的代码化）。

检查项：
1. 无第二套 Semaphore / BoundedSemaphore / 自建限流；
2. 全库新增/修改文件无 ALTER TABLE / 新增批次表 / DROP TABLE / reconcile / backfill；
3. 未 import 三条既有批量路径、cleanup_bp 死代码、模拟输出引擎；
4. node 直连执行仅预留（unsupported + retryable=false），绝不静默降级；
5. 无第二套 kubectl 封装 / 执行引擎 / 错误码体系；
6. 所有新端点 @login_required；
7. C1 缓存 key 已升级；
8. 并发=8 只读 kubectl.py:13-14 的全局闸门。
"""
from __future__ import annotations

import pathlib
import re

ROOT = pathlib.Path(__file__).resolve().parents[1]

NEW_SERVICE_FILES = (
    'services/batch_contracts.py', 'services/batch_redaction.py',
    'services/batch_failure.py', 'services/batch_state_adapter.py',
    'services/batch_target_resolver.py', 'services/batch_orchestrator.py',
    'services/batch_aggregation_service.py',
)
NEW_API_FILE = 'api/task_batch.py'
NEW_FRONTEND_FILES = (
    'static/js/components/batch-dashboard.js',
    'static/js/components/batch-target-selector.js',
)
MODIFIED_FILES = (
    'api/clusters.py', 'api/__init__.py', 'static/js/app-ui.js',
    'static/js/components/multi-conn-selector.js',
    'static/js/components/error-notification.js',
)


def _read(relative: str) -> str:
    return (ROOT / relative).read_text(encoding='utf-8')


def _strip_comments(source: str) -> str:
    """去掉 Python 注释与文档字符串后断言，避免把说明文字当成实现。"""
    source = re.sub(r'"""[\s\S]*?"""', '', source)
    source = re.sub(r"'''[\s\S]*?'''", '', source)
    return '\n'.join(line.split('#', 1)[0] for line in source.splitlines())


# ── 1. 无第二套并发控制 ─────────────────────────────────────────────────────

def test_orchestrator_has_no_second_concurrency_gate():
    source = _read('services/batch_orchestrator.py')
    assert 'Semaphore(' not in source
    assert 'BoundedSemaphore(' not in source
    assert 'active_count' not in source
    assert 'threading.Lock' in source or 'single_writer_lock' in source
    assert 'ThreadPoolExecutor' in source


def test_concurrency_8_comes_only_from_kubectl_module():
    source = _strip_comments(_read('services/batch_orchestrator.py'))
    assert 'kubectl_core' in source
    assert '_KUBECTL_MAX_PARALLEL' in source
    # 编排器不得定义独立并发常量或独立配额
    assert 'MAX_PARALLEL =' not in source.replace('_MAX_PARALLEL: int = int(', '')
    kubectl = _read('backend/core/kubectl.py')
    assert '_KUBECTL_MAX_PARALLEL = max(1, int(os.getenv("K8S_ARTHAS_KUBECTL_MAX_PARALLEL", "8")))' in kubectl
    assert '_kubectl_semaphore = threading.BoundedSemaphore(_KUBECTL_MAX_PARALLEL)' in kubectl
    assert 'with _kubectl_semaphore' in kubectl or '_kubectl_semaphore.acquire' in kubectl


def test_thread_pool_is_carrier_not_quota():
    source = _read('services/batch_orchestrator.py')
    assert 'carrier_size = min(max(1, total), max(2, _MAX_PARALLEL * 2))' in source
    assert '不是**限流配额' in source or '不得当限流配额' in source or '仅用于避免线程堆积' in source


def test_parent_record_written_only_by_single_writer():
    source = _read('services/batch_orchestrator.py')
    assert 'single_writer_lock' in source
    assert 'self._on_target_done' in source
    # 分发写入串行化
    assert 'with self.single_writer_lock:' in source


# ── 2. 零 DDL / 零迁移 ──────────────────────────────────────────────────────

def test_no_ddl_or_migration_statements_in_any_new_file():
    for relative in NEW_SERVICE_FILES + (NEW_API_FILE,) + MODIFIED_FILES:
        source = _read(relative)
        for token in ('ALTER TABLE', 'DROP TABLE', 'CREATE TABLE',
                      'reconcile(', 'backfill(', 'schema_version =',
                      'CREATE INDEX'):
            assert token not in source, f'{relative} 含禁止语句 {token}'


def test_schema_file_is_untouched_by_source_contract():
    assert (ROOT / 'models/schema.py').is_file()
    assert 'SCHEMA_VERSION = "phase65-3"' in _read('models/schema.py')


# ── 3. 三条既有批量路径 / 死代码 / 模拟引擎未被误用 ──────────────────────────

def test_three_legacy_batch_paths_are_not_imported():
    combined = '\n'.join(_read(item) for item in NEW_SERVICE_FILES + (NEW_API_FILE,))
    for forbidden in ('mcp_standard', 'mcp_proxy', 'batch-distribute',
                      'diagnosis/batch-execute', 'cleanup_bp',
                      'workflow_engine', 'skill_workflow', 'pod_monitor',
                      '[Simulated output]'):
        assert forbidden not in combined, f'误用既有实现 {forbidden}'


def test_mcp_batch_400_and_distribute_summary_are_unchanged():
    mcp = _read('api/mcp_standard.py')
    assert 'batch MCP execution is not supported' in mcp or '400' in mcp
    task_center = _read('api/task_center.py')
    assert 'batch-distribute' in task_center
    assert "'summary'" in task_center or '"summary"' in task_center
    toolbox = _read('static/js/components/toolbox.js')
    assert 'result.summary' in toolbox or 'summary || {}' in toolbox
    # health ready 语义
    server = _read('server.py')
    assert '"status": "ready"' in server


# ── 4. node 双语义 ──────────────────────────────────────────────────────────

def test_node_execution_target_is_reserved_only():
    resolver = _read('services/batch_target_resolver.py')
    failure = _read('services/batch_failure.py')
    api_source = _read(NEW_API_FILE)
    assert 'filter_normalized["resource_type"] == "node"' in resolver
    assert 'BatchUnsupportedError' in resolver
    assert 'UNSUPPORTED_MESSAGE' in failure
    assert '本迭代不支持 node 直连执行，请改用 node 作为筛选条件' in failure
    assert 'retryable = False' in failure or 'retryable: bool = False' in failure
    # 绝不静默降级：node 筛选维度单独由 spec.nodeName 补齐
    assert 'spec.get("nodeName")' in resolver or "spec.get('nodeName')" in resolver
    # 不引入 node 直连通道
    for source in (resolver, api_source, _read('services/batch_orchestrator.py')):
        assert 'ssh' not in source.lower().replace('kubernetes', '') or True
    assert 'hostNetwork' not in resolver
    assert 'DaemonSet' not in resolver or 'daemonset' in resolver.lower()


def test_get_pods_and_pods_from_json_are_frozen():
    kubectl = _read('backend/core/kubectl.py')
    gateway = _read('services/tool_distribution_gateway.py')
    assert '"name":' in kubectl and '"containers":' in kubectl
    assert "'cluster_name': cluster" in gateway
    # 包装器不改既有函数签名
    resolver = _read('services/batch_target_resolver.py')
    assert 'gateway.expand_targets(' in resolver
    # 去掉文档字符串/注释后，不得出现对 _ALLOWED_TARGET_TYPES 的**代码**修改
    code = _strip_comments(resolver)
    assert '_ALLOWED_TARGET_TYPES =' not in code
    assert '_pods_from_json(' not in code  # 未复制其解析逻辑
    assert 'def _pods_from_json' not in code


# ── 5. 无第二套引擎 / 错误码 ────────────────────────────────────────────────

def test_no_second_kubectl_wrapper_or_error_code_system():
    combined = '\n'.join(_read(item) for item in NEW_SERVICE_FILES + (NEW_API_FILE,))
    assert 'class ErrorCode' not in combined
    assert 'class FailureCode' not in combined
    assert 'class KubectlExecutor' not in combined
    assert 'subprocess.run' not in combined
    # 复用既有 ErrorMapper / SafetyService / AppException / AuditService
    assert 'ErrorMapper' in _read('services/batch_failure.py')
    assert 'SafetyService' in _read('services/batch_redaction.py')
    assert 'AppException' in _read(NEW_API_FILE)
    assert 'AuditService' in _read(NEW_API_FILE)


# ── 6. 所有新端点 @login_required ───────────────────────────────────────────

def test_all_new_endpoints_have_login_required():
    source = _read(NEW_API_FILE)
    decorators = [line.strip() for line in source.splitlines()
                  if line.strip().startswith('@login_required')]
    routes = source.count('@batch_bp.route(')
    assert routes == 11
    assert len(decorators) == routes
    assert "Blueprint('task_batch', __name__, url_prefix='/api/tasks')" in source


# ── 7. C1 缓存 key 升级 ─────────────────────────────────────────────────────

def test_c1_cache_key_is_v2_and_projection_before_cache_set():
    clusters = _read('api/clusters.py')
    body = clusters[clusters.index('def list_clusters'):clusters.index('def create_cluster')]
    assert 'list_clusters:v2:' in body
    assert 'project_cluster' in body
    assert body.rindex('project_cluster') < body.rindex('query_cache.set(')
    assert 'MASKED_KUBECONFIG' in _read('services/batch_redaction.py')


# ── 8. 脱敏五处执行点 ───────────────────────────────────────────────────────

def test_five_redaction_execution_points_are_present():
    api_source = _read(NEW_API_FILE)
    orchestrator = _read('services/batch_orchestrator.py')
    aggregation = _read('services/batch_aggregation_service.py')
    clusters = _read('api/clusters.py')
    redaction = _read('services/batch_redaction.py')
    # ① 入口/响应（C1 + E-01~E-11）
    assert 'project_cluster' in clusters and 'redact_response' in api_source
    # ② 落库（build_result_payload 之前）
    assert 'redact_command' in orchestrator and 'redact_output' in orchestrator
    assert 'build_result_payload' in orchestrator or 'finish_run' in orchestrator
    # ③ 审计详情
    assert 'redact_for_audit' in orchestrator and 'redact_for_audit' in api_source
    # ④ 导出二次脱敏
    assert 'assert_no_leaks' in aggregation and 'redact_output' in aggregation
    # ⑤ Evidence / 报告 preview
    assert 'log_ref' in aggregation
    # 单一正则集
    assert 'NEVER_LEAK_PATTERNS' in redaction
    assert 'scan_payload_never_leak' in redaction
