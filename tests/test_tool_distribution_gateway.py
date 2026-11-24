# -*- coding: utf-8 -*-
"""ToolDistributionGateway 单元测试。

覆盖：artifact 解析、inspect 状态核对、ensure_single 成功/幂等跳过、目标展开
（pods/namespace/selector）、多工具编排分发与 artifact_id 记录。
"""

import hashlib
import json
import pathlib
import sys

import pytest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

from services import tool_distribution_gateway as gw_mod
from services.tool_distribution_gateway import ToolDistributionGateway


class _FakeRunner:
    def __init__(self):
        self.calls = []
        self._copied = set()

    def exec_pod(self, ns, pod, container, cmd, timeout=30):
        self.calls.append(('exec', ns, pod, cmd))
        # 校验步骤返回带 sha256 的输出；分发前该 Pod 上尚无文件。
        if 'sha256sum' in cmd:
            if pod not in self._copied:
                return 1, '', ''
            sha = self._expect_sha
            return 0, f"-rw-r--r-- 1 root 1234 file\n{sha}  file", ''
        return 0, '', ''

    def cp_to_pod(self, ns, pod, container, local_path, pod_path, timeout=180):
        self.calls.append(('cp', ns, pod, local_path, pod_path))
        self._copied.add(pod)
        return 0, '', ''

    def _run(self, args, timeout=30):
        self.calls.append(('_run', list(args)))
        return 0, self._pods_json, ''


@pytest.fixture
def fake_user():
    class _U:
        id = 7
        is_admin = True
        role = 'admin'
    return _U()


@pytest.fixture
def artifact_file(tmp_path):
    f = tmp_path / 'tool-x64.bin'
    f.write_bytes(b'tool-binary-content')
    return f


def _sha_of(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


@pytest.fixture
def tool_row(artifact_file):
    return {
        'id': 42,
        'name': 'demo-tool',
        'tool_type': 'generic',
        'status': 'active',
        'file_path': '',
        'install_path': '',
        'artifacts_json': json.dumps([
            {
                'id': 'a1',
                'system': 'linux-x64',
                'file_path': str(artifact_file),
                'sha256': _sha_of(artifact_file),
            },
            {
                'id': 'a2',
                'system': 'linux-arm64',
                'file_path': str(artifact_file),
                'sha256': _sha_of(artifact_file),
            },
        ]),
    }


def test_resolve_artifact_by_index(tool_row, artifact_file):
    g = ToolDistributionGateway()
    artifact, path, sha = g.resolve_artifact(tool_row, 0)
    assert artifact['system'] == 'linux-x64'
    assert path == artifact_file
    assert sha == _sha_of(artifact_file)


def test_resolve_artifact_by_system_fallback(tool_row, artifact_file):
    g = ToolDistributionGateway()
    artifact, path, sha = g.resolve_artifact(tool_row, None, 'linux-x64')
    assert artifact['system'] == 'linux-x64'
    assert path == artifact_file


def test_resolve_artifact_unknown_index_returns_none(tool_row):
    g = ToolDistributionGateway()
    artifact, path, sha = g.resolve_artifact(tool_row, 99)
    assert artifact is None
    assert path is None


def test_inspect_missing():
    g = ToolDistributionGateway()
    db = pytest.importorskip('unittest.mock').MagicMock()
    db.fetch_one.return_value = None
    gw_mod.db = db
    res = g.inspect(42, 'a1', 'c1', 'ns', 'p1', '', '/tmp/t.bin', 'deadbeef' * 8)
    assert res['status'] == 'missing'
    gw_mod.db = __import__('models.db', fromlist=['db']).db


def test_inspect_distributed_when_sha_matches():
    g = ToolDistributionGateway()
    sha = 'deadbeef' * 8
    db = pytest.importorskip('unittest.mock').MagicMock()
    db.fetch_one.return_value = {
        'id': 99, 'local_sha256': sha, 'pod_sha256': sha,
        'pod_file_size': '1234', 'pod_check_status': 'verified',
    }
    gw_mod.db = db
    res = g.inspect(42, 'a1', 'c1', 'ns', 'p1', '', '/tmp/t.bin', sha)
    assert res['status'] == 'distributed'
    assert res['distribution_id'] == 99
    gw_mod.db = __import__('models.db', fromlist=['db']).db


def test_ensure_single_success_records_artifact_id(tool_row, artifact_file, fake_user, monkeypatch):
    g = ToolDistributionGateway()
    runner = _FakeRunner()
    runner._expect_sha = _sha_of(artifact_file)
    monkeypatch.setattr('backend.KubectlExecutor', lambda **kw: runner)
    monkeypatch.setattr('backend.app_context.load_clusters', lambda: [{'name': 'c1'}])
    monkeypatch.setattr(
        gw_mod.AuthorizationService, 'require_namespace_access',
        staticmethod(lambda u, c, ns: (None, 0)),
    )
    inserted = {}
    fake_db = pytest.importorskip('unittest.mock').MagicMock()
    fake_db.fetch_one.return_value = None  # inspect → missing
    fake_db.insert.side_effect = lambda table, data: inserted.update(data) or 1
    monkeypatch.setattr(gw_mod, 'db', fake_db)
    monkeypatch.setattr(gw_mod.AuditService, 'log_tool_package_distributed',
                        staticmethod(lambda *a, **k: None))

    result = g.ensure_single(
        tool_row=tool_row, cluster='c1', namespace='ns', pod='p1',
        artifact_id=0, strategy='auto_on_missing', actor=fake_user,
    )
    assert result['status'] == 'success'
    assert result['artifact_id'] == 0
    assert inserted.get('artifact_id') == 0
    assert inserted.get('package_id') == 42
    assert inserted.get('status') == 'success'
    assert result['sha256_match'] is True


def test_ensure_single_idempotent_skip(tool_row, artifact_file, fake_user, monkeypatch):
    g = ToolDistributionGateway()
    sha = _sha_of(artifact_file)
    monkeypatch.setattr('backend.KubectlExecutor', lambda **kw: _raise_if_called())
    monkeypatch.setattr(
        gw_mod.AuthorizationService, 'require_namespace_access',
        staticmethod(lambda u, c, ns: (None, 0)),
    )
    fake_db = pytest.importorskip('unittest.mock').MagicMock()
    fake_db.fetch_one.return_value = {
        'id': 5, 'local_sha256': sha, 'pod_sha256': sha,
        'pod_file_size': '1', 'pod_check_status': 'verified',
    }
    monkeypatch.setattr(gw_mod, 'db', fake_db)

    result = g.ensure_single(
        tool_row=tool_row, cluster='c1', namespace='ns', pod='p1',
        artifact_id=0, strategy='auto_on_missing', actor=fake_user,
    )
    assert result['status'] == 'skipped'
    assert result['distribution_id'] == 5


def _raise_if_called():
    raise AssertionError('KubectlExecutor should not be called on idempotent skip')


def test_expand_targets_pods(monkeypatch):
    g = ToolDistributionGateway()
    monkeypatch.setattr(
        gw_mod.AuthorizationService, 'require_cluster_access',
        staticmethod(lambda u, c: (None, 0)),
    )
    targets = g.expand_targets(
        target_type='pods', cluster='c1',
        pods=[{'cluster_name': 'c1', 'namespace': 'ns', 'pod_name': 'p1'},
              {'namespace': 'ns2', 'pod': 'p2'}],
        actor=None,
    )
    assert len(targets) == 2
    assert targets[0]['pod_name'] == 'p1'
    assert targets[1]['pod_name'] == 'p2'


def test_expand_targets_namespace(monkeypatch, fake_user):
    g = ToolDistributionGateway()
    runner = _FakeRunner()
    runner._pods_json = json.dumps({
        'items': [
            {'metadata': {'name': 'p1', 'namespace': 'ns'},
             'spec': {'containers': [{'name': 'main'}]}},
            {'metadata': {'name': 'p2', 'namespace': 'ns'}},
        ]
    })
    monkeypatch.setattr('backend.KubectlExecutor', lambda **kw: runner)
    monkeypatch.setattr('backend.app_context.load_clusters', lambda: [{'name': 'c1'}])
    monkeypatch.setattr(
        gw_mod.AuthorizationService, 'require_namespace_access',
        staticmethod(lambda u, c, ns: (None, 0)),
    )
    targets = g.expand_targets(
        target_type='namespace', cluster='c1', namespace='ns', actor=fake_user,
    )
    assert len(targets) == 2
    assert targets[0]['pod_name'] == 'p1'
    assert targets[0]['container_name'] == 'main'
    assert targets[1]['container_name'] == ''


def test_expand_targets_selector_cross_namespace(monkeypatch, fake_user):
    g = ToolDistributionGateway()
    runner = _FakeRunner()
    runner._pods_json = json.dumps({
        'items': [
            {'metadata': {'name': 'pA', 'namespace': 'ns1'}},
            {'metadata': {'name': 'pB', 'namespace': 'ns2'}},
        ]
    })
    monkeypatch.setattr('backend.KubectlExecutor', lambda **kw: runner)
    monkeypatch.setattr('backend.app_context.load_clusters', lambda: [{'name': 'c1'}])
    targets = g.expand_targets(
        target_type='selector', cluster='c1', label_selector='app=demo', actor=fake_user,
    )
    assert {t['pod_name'] for t in targets} == {'pA', 'pB'}
    assert {t['namespace'] for t in targets} == {'ns1', 'ns2'}
    # 跨 Namespace 使用 -A
    assert runner.calls[0][1][0] == '-A'


def test_distribute_orchestrates_multiple(tool_row, artifact_file, fake_user, monkeypatch):
    g = ToolDistributionGateway()
    runner = _FakeRunner()
    runner._expect_sha = _sha_of(artifact_file)
    monkeypatch.setattr('backend.KubectlExecutor', lambda **kw: runner)
    monkeypatch.setattr('backend.app_context.load_clusters', lambda: [{'name': 'c1'}])
    monkeypatch.setattr(
        gw_mod.AuthorizationService, 'require_namespace_access',
        staticmethod(lambda u, c, ns: (None, 0)),
    )
    fake_db = pytest.importorskip('unittest.mock').MagicMock()
    fake_db.fetch_one.return_value = None
    recorded = []
    fake_db.insert.side_effect = lambda table, data: (recorded.append(data) or len(recorded))
    monkeypatch.setattr(gw_mod, 'db', fake_db)
    monkeypatch.setattr(gw_mod.AuditService, 'log_tool_package_distributed',
                        staticmethod(lambda *a, **k: None))

    targets = [
        {'cluster_name': 'c1', 'namespace': 'ns', 'pod_name': 'p1'},
        {'cluster_name': 'c1', 'namespace': 'ns', 'pod_name': 'p2'},
    ]
    results = g.distribute(
        tool_rows={42: tool_row}, targets=targets, artifact_id=0,
        strategy='auto_on_missing', actor=fake_user,
    )
    assert len(results) == 2
    assert all(r['status'] == 'success' for r in results)
    assert len(recorded) == 2


def test_expand_targets_rejects_unknown_type():
    g = ToolDistributionGateway()
    with pytest.raises(ValueError):
        g.expand_targets(target_type='bogus', cluster='c1')


# ── Pod 环境探测 / 分发前预检 / 清理安全 ──────────────────────────────────────

class _EnvRunner:
    """按命令返回预置输出的 exec_pod 桩。"""

    def __init__(self, out='', rc=0):
        self.out = out
        self.rc = rc
        self.calls = []

    def exec_pod(self, ns, pod, container, cmd, timeout=30):
        self.calls.append(cmd)
        return self.rc, self.out, ''


def test_probe_pod_env_parses_x86_64_glibc():
    g = ToolDistributionGateway()
    out = (
        'x86_64\n---\nglibc 2.31\n---\n'
        '/dev/sda1 102400 1024 101376 2% /tmp\n'
    )
    env = g.probe_pod_env(_EnvRunner(out), 'ns', 'p1', '')

    assert env['arch'] == 'x86_64'
    assert env['libc'] == 'glibc'
    assert env['detected_system'] == 'linux-x64'
    assert env['tmp_avail_kb'] == 101376


def test_probe_pod_env_parses_arm64_musl():
    g = ToolDistributionGateway()
    out = (
        'aarch64\n---\nmusl libc (aarch64)\nVersion 1.2.4\n---\n'
        '/dev/sda1 102400 1024 101376 2% /tmp\n'
    )
    env = g.probe_pod_env(_EnvRunner(out), 'ns', 'p1', '')

    assert env['arch'] == 'aarch64'
    assert env['libc'] == 'musl'
    assert env['detected_system'] == 'linux-arm64-musl'
    assert env['tmp_avail_kb'] == 101376


def test_probe_pod_env_unavailable_returns_defaults():
    g = ToolDistributionGateway()
    env = g.probe_pod_env(_EnvRunner('', rc=1), 'ns', 'p1', '')

    assert env == {'arch': '', 'libc': 'glibc', 'detected_system': '', 'tmp_avail_kb': None}


def test_ensure_single_blocks_when_tmp_space_is_insufficient(tmp_path, monkeypatch):
    g = ToolDistributionGateway()
    big = tmp_path / 'tool-x64.bin'
    big.write_bytes(b'x' * 8192)
    row = {
        'id': 7,
        'name': 'demo',
        'tool_type': 'generic',
        'artifacts_json': json.dumps([{
            'id': 'a1', 'system': 'linux-x64', 'file_path': str(big),
            'sha256': _sha_of(big),
        }]),
    }
    runner = _EnvRunner('x86_64\n---\nglibc 2.31\n---\n/dev/sda1 100 90 1 99% /tmp\n')
    monkeypatch.setattr(g, '_runner', lambda cluster: runner)
    fake_db = pytest.importorskip('unittest.mock').MagicMock()
    fake_db.fetch_one.return_value = None
    monkeypatch.setattr(gw_mod, 'db', fake_db)

    result = g.ensure_single(
        tool_row=row, cluster='c1', namespace='ns', pod='p1',
        install_path='/tmp/arthas/tool.bin', strategy='auto_on_missing',
    )

    assert result['status'] == 'failed'
    assert result['pod_check_status'] == 'disk_insufficient'
    assert '/tmp 可用空间不足' in result['error_message']


def test_inspect_verify_live_detects_drift_and_missing(monkeypatch):
    g = ToolDistributionGateway()
    fake_db = pytest.importorskip('unittest.mock').MagicMock()
    fake_db.fetch_one.return_value = {'id': 5}
    monkeypatch.setattr(gw_mod, 'db', fake_db)

    drifted_sha = 'b' * 64
    runner = _EnvRunner(f'-rw-r--r-- 1 root 4096 tool.bin\n{drifted_sha}  tool.bin\n')
    monkeypatch.setattr(g, '_runner', lambda cluster: runner)
    drifted = g.inspect(
        7, 'a1', 'c1', 'ns', 'p1', '', '/tmp/arthas/tool.bin',
        local_sha256='a' * 64, verify_live=True,
    )
    assert drifted['status'] == 'version_mismatch'
    assert drifted['pod_sha256'] == drifted_sha
    assert drifted['distribution_id'] == 5

    monkeypatch.setattr(g, '_runner', lambda cluster: _EnvRunner('', rc=2))
    missing = g.inspect(
        7, 'a1', 'c1', 'ns', 'p1', '', '/tmp/arthas/tool.bin',
        local_sha256='a' * 64, verify_live=True,
    )
    assert missing['status'] == 'missing'


@pytest.mark.parametrize('path', ['/etc/passwd', '/usr/bin/java', 'relative/path', '/tmp/../etc/x'])
def test_cleanup_pod_path_rejects_sensitive_or_relative_paths(path):
    g = ToolDistributionGateway()

    with pytest.raises(ValueError):
        g.cleanup_pod_path(
            cluster='c1', namespace='ns', pod='p1', install_path=path,
        )


def test_cleanup_pod_path_quotes_install_path(monkeypatch):
    g = ToolDistributionGateway()
    runner = _EnvRunner('', rc=0)
    monkeypatch.setattr(g, '_runner', lambda cluster: runner)

    result = g.cleanup_pod_path(
        cluster='c1', namespace='ns', pod='p1', install_path='/tmp/arthas/tool.bin',
    )

    assert result == {'ok': True, 'install_path': '/tmp/arthas/tool.bin', 'error': ''}
    assert runner.calls == ["rm -rf /tmp/arthas/tool.bin"]
