#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""S1–S12 场景级 e2e（mock kubectl + 内存 DB，串起 API → 编排 → 聚合 → 反馈）。

不依赖真实 K8s 集群；覆盖 12 个场景的期望行为与 A5「失败结果 100% 带
failure_code + retryable + 脱敏消息」。
"""
from __future__ import annotations

import json
import threading
import uuid
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest
from flask import Flask

import api.task_batch as batch_api
from services.batch_aggregation_service import BatchAggregationService
from services.batch_contracts import (
    DEFAULT_CONCURRENCY, json_dumps, json_loads, read_batch_semantics,
)
from services.batch_orchestrator import (
    BatchConfirmRequired, BatchCredentialError, BatchOrchestrator,
    TaskCenterRunAdapter, batch_registry,
)
from services.batch_redaction import scan_payload_never_leak
from services.batch_target_resolver import BatchTargetResolver, BatchUnsupportedError


class MemoryDatabase:
    def __init__(self):
        self.rows = {}
        self.lock = threading.Lock()

    def insert(self, table, data):
        with self.lock:
            self.rows[str(data.get('id'))] = dict(data)
        return 1

    def update(self, table, data, where, params):
        with self.lock:
            row = self.rows.get(str(params[0]))
            if row is None:
                return 0
            row.update(data)
        return 1

    def fetch_one(self, sql, params=()):
        with self.lock:
            key = str(params[0]) if params else ''
            return dict(self.rows[key]) if key in self.rows else None

    def fetch_all(self, sql, params=()):
        with self.lock:
            if 'IN (' in sql:
                return [dict(self.rows[str(key)]) for key in params
                        if str(key) in self.rows]
            cap = int(params[1]) if len(params) > 1 else 2000
            rows = sorted(self.rows.values(),
                          key=lambda item: str(item.get('created_at', '')),
                          reverse=True)
            return [dict(row) for row in rows[:cap]]


class MemoryRunAdapter(TaskCenterRunAdapter):
    def __init__(self, database):
        super().__init__(database=database)

    def create_run(self, task, user_id, execution_mode='manual'):
        run_id = uuid.uuid4().hex
        self.database.insert('task_logs', {
            'id': run_id, 'user_id': user_id, 'status': 'running',
            'created_at': datetime.now(timezone.utc).isoformat(timespec='seconds').replace('+00:00', 'Z'),
            'target_json': task.get('target_json') or '{}',
            'params_json': task.get('params_json') or '{}',
            'result_json': '{}',
        })
        return run_id

    def finish_run(self, run_id, result):
        payload = {
            'summary': {'status': result.get('status', 'failed'),
                        'stdout': str(result.get('stdout', ''))[:2000],
                        'stderr': str(result.get('stderr', ''))[:2000]},
            'exit_code': result.get('exit_code', -1),
            'artifact_refs': [],
            'log_ref': {'path': f'{run_id}/execution.log', 'preview': '',
                        'preview_truncated': False},
        }
        self.database.update('task_logs', {
            'status': result.get('status', 'failed'),
            'result_json': json_dumps(payload),
            'duration_ms': result.get('duration_ms', 0),
        }, 'id = ?', (run_id,))
        return {'id': run_id, 'status': result.get('status', 'failed')}


class FakeGateway:
    def __init__(self, pods):
        self.pods = pods

    def expand_targets(self, *, target_type, cluster, namespace='',
                       label_selector='', pods=None, actor=None):
        if target_type == 'pods' and pods:
            return [dict(item) for item in pods]
        return [dict(item) for item in self.pods]


class FakeRunner:
    def __init__(self, pods, outcomes):
        self.pods = pods
        self.outcomes = outcomes
        self.exec_calls = []
        self.lock = threading.Lock()
        self.active = 0
        self.peak = 0

    def get_namespaces(self):
        return ['default']

    def _run(self, args, timeout=20):
        if 'get' in args and 'pods' in args and '-o' in args:
            items = [{
                'metadata': {'name': pod, 'namespace': 'default',
                             'labels': {'app': 'java'}},
                'spec': {'nodeName': 'node-a'},
            } for pod in self.pods]
            return 0, json.dumps({'items': items}), ''
        return 0, json.dumps({'items': []}), ''

    def exec_pod(self, namespace, pod, container, shell_cmd, timeout=30):
        import backend.core.kubectl as kubectl_core
        import time
        acquired = kubectl_core._kubectl_semaphore.acquire(timeout=10)
        if not acquired:
            return -1, '', 'kubectl 并发过高'
        try:
            with self.lock:
                self.active += 1
                self.peak = max(self.peak, self.active)
                self.exec_calls.append(pod)
            # 短暂停留以便观测真实并发峰值（全局信号量 = 8）
            time.sleep(0.02)
            rc, out, err = self.outcomes.get(pod, (0, 'ok', ''))
            return rc, out, err
        finally:
            with self.lock:
                self.active -= 1
            kubectl_core._kubectl_semaphore.release()


def _harness(count=20, outcomes=None, confirmed=True):
    database = MemoryDatabase()
    pods = [f'java-{index}' for index in range(count)]
    gateway = FakeGateway([{
        'cluster_name': 'prod-a', 'namespace': 'default',
        'pod_name': pod, 'container_name': 'app',
    } for pod in pods])
    runner = FakeRunner(pods, outcomes or {})
    resolver = BatchTargetResolver(runner=runner, gateway=gateway)
    aggregation = BatchAggregationService(database=database)
    adapter = MemoryRunAdapter(database)
    audits = []
    orchestrator = BatchOrchestrator(
        user_id=42, actor=None, resolver=resolver,
        aggregation_service=aggregation, run_adapter=adapter,
        runner_factory=lambda cluster: (runner, None),
        audit_callback=lambda *args: audits.append(args),
    )
    request = {
        'cluster': 'prod-a', 'command': 'kubectl -n default get pods',
        'filter': {'namespace': ['default'], 'node': ['node-a']},
        'task_type': 'remote_command', 'timeout_seconds': 60,
        'batch_total_timeout_seconds': 900, 'confirmed': confirmed,
    }
    return orchestrator, database, runner, aggregation, audits, request


@pytest.fixture(autouse=True)
def _isolate():
    BatchOrchestrator.reset_idempotency_index()
    batch_registry.clear()
    yield
    BatchOrchestrator.reset_idempotency_index()
    batch_registry.clear()


@pytest.fixture
def api_client(monkeypatch):
    app = Flask(__name__)
    app.secret_key = 'e2e-secret'
    app.config['TESTING'] = True
    app.config['LOGIN_DISABLED'] = True
    app.register_blueprint(batch_api.batch_bp)
    monkeypatch.setattr(batch_api, 'current_user',
                        SimpleNamespace(id=42, is_admin=True, is_authenticated=True))
    monkeypatch.setattr(batch_api, '_check_cluster', lambda cluster: None)
    monkeypatch.setattr(batch_api, '_check_namespaces', lambda cluster, f: None)
    return app.test_client()


# ── S1 多目标批量 ────────────────────────────────────────────────────────────

def test_s1_multi_target_batch_20_unique_runs_peak_8():
    orchestrator, database, runner, aggregation, audits, request = _harness(20)
    orchestrator.create_batch(request, auto_start=False)
    orchestrator.run()
    parent = read_batch_semantics(database.rows[orchestrator.parent_run_id])
    assert parent.status_7 == 'success'
    assert len(parent.run_ids) == 20
    assert len(set(parent.run_ids)) == 20
    assert runner.peak == DEFAULT_CONCURRENCY == 8
    assert len(set(runner.exec_calls)) == 20
    assert len(database.rows) == 21


# ── S2 部分失败 ──────────────────────────────────────────────────────────────

def test_s2_partial_success_dual_aggregation_identity():
    outcomes = {f'java-{i}': (0, 'ok', '') for i in range(5)}
    outcomes['java-5'] = (1, '', 'Error from server (Forbidden): forbidden')
    outcomes['java-6'] = (-1, '', 'kubectl 超时 (60s)')
    orchestrator, database, _, aggregation, _, request = _harness(7, outcomes)
    orchestrator.create_batch(request, auto_start=False)
    orchestrator.run()
    parent = read_batch_semantics(database.rows[orchestrator.parent_run_id])
    assert parent.status_7 == 'partial_success'
    assert database.rows[orchestrator.parent_run_id]['status'] == 'success'
    detail = aggregation.get_batch_detail(orchestrator.batch_id)
    assert detail['summary']['success'] == 5
    assert detail['summary']['failed'] == 2
    for dimension in ('by_target', 'by_task'):
        items = aggregation.aggregate(dimension, batch_id=orchestrator.batch_id)['items']
        total = sum(int(group['target_count']) for group in items)
        success = sum(int(group['success_count']) for group in items)
        failed = sum(int(group['failed_count']) for group in items)
        timeout = sum(int(group['timeout_count']) for group in items)
        assert success + failed + timeout == total == 7  # A4 恒等


# ── S3 连接中断 / S4 权限不足 / S5 超时 / S10 目标不存在 / S11 凭据失效 ──────

@pytest.mark.parametrize('stderr,rc,expected', [
    ('Unable to connect to the server', 1, 'connection_lost'),
    ('Error from server (Forbidden)', 1, 'forbidden'),
    # 超时由 rc=-1 + timeout_msg 触发（ErrorMapper.map_kubectl_error 的既有语义）
    ('kubectl 超时 (60s)', -1, 'timeout'),
    ('pods "java-0" not found', 1, 'target_not_found'),
])
def test_s3_s4_s5_s10_failure_codes_and_retryable(stderr, rc, expected):
    outcomes = {'java-0': (rc, '', stderr), 'java-1': (0, 'ok', '')}
    orchestrator, database, _, _, _, request = _harness(2, outcomes)
    orchestrator.create_batch(request, auto_start=False)
    orchestrator.run()
    parent = read_batch_semantics(database.rows[orchestrator.parent_run_id])
    children = [read_batch_semantics(database.rows[run_id]) for run_id in parent.run_ids]
    failed = [item for item in children if item.failure_code == expected]
    assert len(failed) == 1
    assert failed[0].failure_message and failed[0].retryable in (True, False)
    assert stderr not in failed[0].failure_message
    # 其余目标继续执行，批次不被整体判失败
    assert parent.status_7 == 'partial_success'


def test_s11_credential_invalid_fails_fast():
    orchestrator, database, _, _, _, request = _harness(3)
    orchestrator.runner_factory = lambda cluster: (None, 'kubeconfig 失效')
    with pytest.raises(BatchCredentialError):
        orchestrator.create_batch(request, auto_start=False)
    assert len(database.rows) == 0


# ── S6 进度反馈 ──────────────────────────────────────────────────────────────

def test_s6_progress_monotonic_and_terminal_stable():
    orchestrator, database, _, aggregation, _, request = _harness(4)
    orchestrator.create_batch(request, auto_start=False)
    orchestrator.run()
    snapshot = orchestrator._progress_snapshot()
    assert snapshot['done'] == snapshot['total'] == 4
    assert snapshot['percent'] == 100 and snapshot['finished'] is True
    assert [orchestrator._progress_snapshot() for _ in range(3)] == [snapshot] * 3
    progress = aggregation.get_progress(orchestrator.batch_id)
    assert progress['finished'] is True


# ── S7 可追溯反馈 ────────────────────────────────────────────────────────────

def test_s7_full_traceability_and_zero_secret_leak():
    orchestrator, database, _, _, audits, request = _harness(2)
    request['command'] = ('kubectl --kubeconfig C:\\Users\\Administrator\\.kube\\config '
                          '--token=abcdef123456 get pods')
    orchestrator.create_batch(request, auto_start=False)
    orchestrator.run()
    parent = read_batch_semantics(database.rows[orchestrator.parent_run_id])
    for run_id in parent.run_ids:
        sem = read_batch_semantics(database.rows[run_id])
        assert sem.batch_id == orchestrator.batch_id
        assert sem.parent_run_id == orchestrator.parent_run_id
        assert sem.target_key and sem.target_snapshot
        assert sem.command_hash and sem.operation_context.get('audit_ref')
    assert scan_payload_never_leak(list(database.rows.values())) == []
    assert {'batch_created', 'batch_started', 'target_finished', 'batch_finished'} <= {
        item[1] for item in audits}


# ── S8 取消 / 中断 ───────────────────────────────────────────────────────────

def test_s8_cancel_idempotent_no_orphan():
    orchestrator, database, _, _, _, request = _harness(3)
    orchestrator.create_batch(request, auto_start=False)
    orchestrator.run()
    rows_before = len(database.rows)
    first = orchestrator.cancel()
    second = orchestrator.cancel()
    assert first == second
    assert first['status_7'] == 'cancelled' and first['orphan_runs'] == 0
    assert len(database.rows) == rows_before


# ── S9 重试幂等 ──────────────────────────────────────────────────────────────

def test_s9_idempotent_submit_and_failed_only_retry():
    orchestrator, database, _, _, _, request = _harness(3, {
        'java-0': (0, 'ok', ''), 'java-1': (1, '', 'pods not found'),
        'java-2': (0, 'ok', ''),
    })
    first_id = orchestrator.create_batch(request, auto_start=False)
    orchestrator.run()
    rows_after_first = len(database.rows)
    second, _, _, _, _, _ = _harness(3)
    assert second.create_batch(request, auto_start=False) == first_id
    assert len(database.rows) == rows_after_first

    parent_before = read_batch_semantics(database.rows[orchestrator.parent_run_id])
    original = {run_id: read_batch_semantics(database.rows[run_id]).status_7
                for run_id in parent_before.run_ids}
    retry = orchestrator.retry_only_failed()
    assert retry['original_terminal_unchanged'] is True
    assert len(retry['new_run_ids']) == 1
    assert len(retry['skipped_success_targets']) == 2
    for run_id, status in original.items():
        assert read_batch_semantics(database.rows[run_id]).status_7 == status
    retry_sem = read_batch_semantics(database.rows[retry['new_run_ids'][0]])
    assert retry_sem.batch_role == 'retry_run' and retry_sem.retry_count >= 1


# ── S12 响应体变更后的前端兼容（TC-22/TC-23） ───────────────────────────────

def test_s12_c1_response_and_frontend_chain(api_client, monkeypatch):
    from services.batch_redaction import MASKED_KUBECONFIG, project_cluster
    projected = project_cluster({
        'id': 'c1', 'name': 'prod',
        'kubeconfig': 'C:\\Users\\Administrator\\.kube\\config',
        'context': 'ctx', 'token': 'abcdef123456',
    })
    assert projected['kubeconfig'] == MASKED_KUBECONFIG
    assert set(projected) == {'id', 'name', 'context', 'kubeconfig'}
    assert scan_payload_never_leak(projected) == []

    import pathlib
    app_ui = (pathlib.Path(__file__).resolve().parents[1] /
              'static/js/app-ui.js').read_text(encoding='utf-8')
    assert 'isMaskedKubeconfig(c.kubeconfig)' in app_ui
    assert 'if (keepKubeconfig) payload.kubeconfig = kc;' in app_ui
    assert "clusters/${encodeURIComponent(name)}/test" in app_ui


# ── Q-08 node 双语义 / TC-03 二次确认 ────────────────────────────────────────

def test_q08_node_filter_implemented_but_direct_execution_unsupported():
    orchestrator, _, runner, _, _, request = _harness(3)
    preview = orchestrator.resolver.preview(request['filter'], 'prod-a')
    assert preview['total'] == 3
    assert all(item['node'] == 'node-a' for item in preview['targets'])
    request['filter']['resource_type'] = 'node'
    with pytest.raises(BatchUnsupportedError) as error:
        orchestrator.create_batch(request, auto_start=False)
    assert error.value.failure_code == 'unsupported'
    assert error.value.retryable is False


def test_tc03_cross_namespace_needs_confirm():
    orchestrator, _, _, _, _, request = _harness(2, confirmed=False)
    request['filter']['namespace'] = []
    with pytest.raises(BatchConfirmRequired):
        orchestrator.create_batch(request, auto_start=False)


# ── A5 失败结果 100% 带分类码 + retryable + 脱敏消息 ─────────────────────────

def test_a5_every_failed_result_has_code_retryable_and_redacted_message():
    outcomes = {
        'java-0': (1, '', 'Error from server (Forbidden): forbidden'),
        'java-1': (-1, '', 'kubectl 超时 (60s)'),
        'java-2': (1, '', 'pods "java-2" not found'),
        'java-3': (1, '', 'Unable to connect to the server'),
    }
    orchestrator, database, _, aggregation, _, request = _harness(4, outcomes)
    orchestrator.create_batch(request, auto_start=False)
    orchestrator.run()
    parent = read_batch_semantics(database.rows[orchestrator.parent_run_id])
    failed = []
    for run_id in parent.run_ids:
        sem = read_batch_semantics(database.rows[run_id])
        if sem.status_7 != 'success':
            failed.append(sem)
    assert len(failed) == 4
    for sem in failed:
        assert sem.failure_code in ('forbidden', 'timeout', 'target_not_found',
                                    'connection_lost')
        assert isinstance(sem.retryable, bool)
        assert sem.failure_message
        assert scan_payload_never_leak(sem.failure_message) == []
    # 无成功且含超时 → 按 §5.3 规则 4 推导为 timeout（不是 failed）
    assert parent.status_7 == 'timeout'
