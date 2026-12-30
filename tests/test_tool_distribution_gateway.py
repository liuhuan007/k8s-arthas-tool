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
        if 'uname -m' in cmd:
            return 0, 'x86_64\n---\nglibc 2.31\n---\n/dev/sda1 100000 90 99910 1% /tmp\n', ''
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


def test_resolve_artifact_index_preserves_original_json_positions(tmp_path):
    local = tmp_path / 'tool.bin'
    local.write_bytes(b'tool')
    row = {'artifacts_json': json.dumps([
        None,
        {'id': 'a1', 'system': 'linux-x64', 'file_path': str(local)},
    ])}

    artifact, path, sha = ToolDistributionGateway().resolve_artifact(row, 1)

    assert artifact['id'] == 'a1'
    assert path == local
    assert sha == _sha_of(local)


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


@pytest.mark.parametrize("digest,attempts", [("b" * 64, 4), ("z" * 64, 1), ("", 1)])
def test_bad_copy_never_published_or_prepared(tool_row, monkeypatch, digest, attempts):
    from unittest.mock import Mock
    gateway = ToolDistributionGateway()
    runner = _FakeRunner()
    runner._expect_sha = digest
    monkeypatch.setattr(gateway, '_runner', lambda _: runner)
    record = Mock(return_value=42)
    monkeypatch.setattr(gateway, '_record', record)
    result = gateway.ensure_single(tool_row=tool_row, cluster='c1', namespace='ns', pod='p1',
                                   artifact_id=0, strategy='manual', install_path='/tmp/demo.bin')
    assert result['status'] == 'failed' and result['sha256_match'] is not True
    assert record.call_args.args[8] == 'failed'
    copies = [c for c in runner.calls if c[0] == 'cp']
    assert len(copies) == attempts and all('.part-' in c[-1] for c in copies)
    assert not any('mv -f' in c[-1] or 'chmod' in c[-1] for c in runner.calls)
    assert 'rm -f' in runner.calls[-1][-1]


def test_tampered_local_artifact_never_copied(tool_row, artifact_file, monkeypatch):
    gateway = ToolDistributionGateway()
    artifact_file.write_bytes(b'changed after upload')
    monkeypatch.setattr(gateway, '_record', lambda *a: 1)
    runner = _FakeRunner()
    monkeypatch.setattr(gateway, '_runner', lambda _: runner)
    result = gateway.ensure_single(tool_row=tool_row, cluster='c1', namespace='ns', pod='p1',
                                   artifact_id=0, strategy='manual')
    assert result['status'] == 'failed' and 'SHA256' in result['error_message']
    assert not any(c[0] == 'cp' for c in runner.calls)


def test_pinned_arm_artifact_is_not_copied_to_x86(tool_row, monkeypatch):
    gateway = ToolDistributionGateway()
    runner = _FakeRunner()
    monkeypatch.setattr(gateway, '_runner', lambda _: runner)
    result = gateway.ensure_single(tool_row=tool_row, cluster='c1', namespace='ns', pod='p1',
                                   artifact_id=1, strategy='manual')
    assert result['pod_check_status'] == 'artifact_system_mismatch'
    assert not any(c[0] == 'cp' for c in runner.calls)


def test_live_check_error_never_uses_old_success(tool_row, monkeypatch):
    from unittest.mock import Mock
    gateway = ToolDistributionGateway()
    fake_db = Mock()
    fake_db.fetch_one.return_value = {'id': 1, 'local_sha256': 'a' * 64, 'pod_sha256': 'a' * 64}
    monkeypatch.setattr(gw_mod, 'db', fake_db)
    monkeypatch.setattr(gateway, '_runner', Mock(side_effect=TimeoutError()))
    result = gateway.inspect(42, 0, 'c1', 'ns', 'p1', '', '/tmp/demo.bin', 'a' * 64, verify_live=True)
    assert result['status'] == 'verification_failed'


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
    runner = _FakeRunner()
    runner._expect_sha = sha
    runner._copied.add('p1')
    monkeypatch.setattr(g, '_runner', lambda cluster: runner)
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
    assert not any(c[0] == 'cp' for c in runner.calls)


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


@pytest.mark.parametrize(
    ('arch_output', 'libc_output', 'want_arch', 'want_libc', 'want_system'),
    [
        ('x86_64', 'ldd (GNU libc) 2.31', 'x86_64', 'glibc', 'linux-x64'),
        ('amd64', 'ldd (Ubuntu GLIBC 2.35-0ubuntu3.4) 2.35', 'x86_64', 'glibc', 'linux-x64'),
        ('aarch64', 'ldd (GNU libc) 2.28', 'aarch64', 'glibc', 'linux-arm64'),
        ('arm64', 'ldd (Debian GLIBC 2.36-9+deb12u10) 2.36', 'aarch64', 'glibc', 'linux-arm64'),
        ('x86_64', 'musl libc (x86_64)\nVersion 1.2.4', 'x86_64', 'musl', 'linux-musl'),
        ('aarch64', 'musl libc (aarch64)\nVersion 1.2.4', 'aarch64', 'musl', 'linux-arm64-musl'),
        ('arm64', 'musl libc (aarch64)\nVersion 1.2.4', 'aarch64', 'musl', 'linux-arm64-musl'),
    ],
)
def test_probe_pod_env_parses_supported_architecture_and_libc(
    arch_output, libc_output, want_arch, want_libc, want_system,
):
    g = ToolDistributionGateway()
    out = (
        f'{arch_output}\n---\n{libc_output}\n---\n'
        '/dev/sda1 102400 1024 101376 2% /tmp\n'
    )

    env = g.probe_pod_env(_EnvRunner(out), 'ns', 'p1', '')

    assert env['arch'] == want_arch
    assert env['libc'] == want_libc
    assert env['detected_system'] == want_system
    assert env['tmp_avail_kb'] == 101376
    assert env['status'] == 'ok'
    assert env['reason'] == ''


@pytest.mark.parametrize(
    ('out', 'rc', 'want_status', 'want_reason'),
    [
        ('x86_64\n---\nglibc 2.31\n---\n/dev/sda1 100 1 99 1% /tmp\n', 1, 'failed', 'probe_exec_failed'),
        ('', 0, 'failed', 'probe_empty_output'),
        ('x86_64\n---\nglibc 2.31\n', 0, 'failed', 'invalid_probe_output'),
        ('x86_64\n---\nldd: not found\n---\n/dev/sda1 100 1 99 1% /tmp\n', 0, 'unknown', 'libc_unrecognized'),
        ('x86_64\n---\nnot a dynamic executable\n---\n/dev/sda1 100 1 99 1% /tmp\n', 0, 'unknown', 'libc_unrecognized'),
        ('x86_64\n---\nldd: glibc not found\n---\n/dev/sda1 100 1 99 1% /tmp\n', 0, 'unknown', 'libc_unrecognized'),
        ('x86_64\n---\nmusl libc not found\n---\n/dev/sda1 100 1 99 1% /tmp\n', 0, 'unknown', 'libc_unrecognized'),
        ('x86_64\n---\nglibc 2.31\nmusl libc 1.2.4\n---\n/dev/sda1 100 1 99 1% /tmp\n', 0, 'unknown', 'libc_conflict'),
        ('ppc64le\n---\nglibc 2.31\n---\n/dev/sda1 100 1 99 1% /tmp\n', 0, 'unknown', 'arch_unsupported'),
    ],
)
def test_probe_pod_env_never_guesses_libc_or_system(
    out, rc, want_status, want_reason,
):
    g = ToolDistributionGateway()

    env = g.probe_pod_env(_EnvRunner(out, rc=rc), 'ns', 'p1', '')

    assert env['status'] == want_status
    assert env['reason'] == want_reason
    assert env['detected_system'] == ''
    if want_reason.startswith('libc_'):
        assert env['libc'] == 'unknown'
        assert env['arch'] in ('x86_64', 'ppc64le')


def test_probe_pod_env_runner_exception_is_unknown_not_glibc():
    class _BrokenRunner:
        def exec_pod(self, *args, **kwargs):
            raise TimeoutError('exec timed out')

    env = ToolDistributionGateway().probe_pod_env(_BrokenRunner(), 'ns', 'p1', '')

    assert env['libc'] == 'unknown'
    assert env['detected_system'] == ''
    assert env['status'] == 'failed'
    assert env['reason'] == 'probe_exception'


def test_resolve_artifact_does_not_guess_platform_when_detection_unknown(tool_row):
    g = ToolDistributionGateway()

    artifact, path, sha = g.resolve_artifact(tool_row, detected_system='unknown')

    assert artifact is None
    assert path is None
    assert sha == ''


def test_resolve_artifact_musl_detection_does_not_fall_back_to_glibc(tool_row):
    g = ToolDistributionGateway()

    artifact, path, sha = g.resolve_artifact(tool_row, detected_system='linux-musl')

    assert artifact is None
    assert path is None
    assert sha == ''


def test_resolve_artifact_detection_prefers_exact_then_universal(tmp_path):
    g = ToolDistributionGateway()
    universal = tmp_path / 'universal.bin'
    universal.write_bytes(b'universal')
    row = {
        'artifacts_json': json.dumps([
            {'id': 'glibc', 'system': 'linux-arm64', 'file_path': str(universal)},
            {'id': 'universal', 'system': 'universal', 'file_path': str(universal)},
        ]),
    }

    artifact, path, sha = g.resolve_artifact(row, detected_system='linux-x64')

    assert artifact['id'] == 'universal'
    assert path == universal
    assert sha == _sha_of(universal)


def test_resolve_artifact_unknown_detection_allows_only_universal(tmp_path):
    g = ToolDistributionGateway()
    universal = tmp_path / 'universal.bin'
    universal.write_bytes(b'universal')
    row = {
        'artifacts_json': json.dumps([
            {'id': 'glibc', 'system': 'linux-x64', 'file_path': str(universal)},
            {'id': 'universal', 'system': 'universal', 'file_path': str(universal)},
        ]),
    }

    artifact, path, sha = g.resolve_artifact(row, detected_system='')

    assert artifact['id'] == 'universal'
    assert path == universal
    assert sha == _sha_of(universal)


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


class _AutoDistributionRunner:
    """执行真实网关分发步骤，仅把 kubectl/Pod 文件系统替换为内存桩。"""

    def __init__(self, probe_out, probe_rc=0):
        self.probe_out = probe_out
        self.probe_rc = probe_rc
        self.copied = {}
        self.calls = []

    def exec_pod(self, ns, pod, container, cmd, timeout=30):
        self.calls.append(('exec', cmd))
        if 'uname -m' in cmd:
            return self.probe_rc, self.probe_out, ''
        if 'sha256sum' in cmd:
            for pod_path, sha in self.copied.items():
                if pod_path in cmd:
                    return 0, f'-rw-r--r-- 1 root 20 tool\n{sha}  {pod_path}', ''
            return 1, '', ''
        return 0, '', ''

    def cp_to_pod(self, ns, pod, container, local_path, pod_path, timeout=180):
        self.calls.append(('cp', local_path, pod_path))
        self.copied[pod_path] = _sha_of(pathlib.Path(local_path))
        return 0, '', ''


@pytest.mark.parametrize(
    ('probe_out', 'probe_rc', 'want_reason'),
    [
        ('x86_64\n---\nldd: not found\n---\n/dev/sda1 100 1 99 1% /tmp\n', 0, 'libc_unrecognized'),
        ('x86_64\n---\nglibc 2.31\nmusl libc 1.2.4\n---\n/dev/sda1 100 1 99 1% /tmp\n', 0, 'libc_conflict'),
        ('', 1, 'probe_exec_failed'),
    ],
)
@pytest.mark.parametrize('artifact_system', ['', 'linux-x64'])
def test_ensure_single_unknown_environment_never_distributes_glibc(
    tmp_path, monkeypatch, probe_out, probe_rc, want_reason, artifact_system,
):
    g = ToolDistributionGateway()
    local = tmp_path / 'tool-x64.bin'
    local.write_bytes(b'x64-glibc')
    row = {
        'id': 7,
        'name': 'demo',
        'tool_type': 'generic',
        'artifacts_json': json.dumps([
            {'id': 0, 'system': 'linux-x64', 'file_path': str(local)},
        ]),
    }
    runner = _AutoDistributionRunner(probe_out, probe_rc)
    monkeypatch.setattr(g, '_runner', lambda cluster: runner)
    monkeypatch.setattr(g, '_execute_distribution', lambda *a, **k: pytest.fail('不得分发'))

    result = g.ensure_single(
        tool_row=row, cluster='c1', namespace='ns', pod='p1',
        artifact_system=artifact_system, install_path='/tmp/arthas/tool.bin',
    )

    assert result['status'] == 'failed'
    assert result['pod_check_status'] == want_reason
    assert result['probe_status'] in ('unknown', 'failed')
    assert result['probe_reason'] == want_reason
    assert not any(call[0] == 'cp' for call in runner.calls)


def test_ensure_single_rejects_explicit_artifact_for_other_architecture(tmp_path, monkeypatch):
    g = ToolDistributionGateway()
    local = tmp_path / 'tool-x64.bin'
    local.write_bytes(b'x64-glibc')
    row = {
        'id': 7,
        'name': 'demo',
        'tool_type': 'generic',
        'artifacts_json': json.dumps([
            {'id': 0, 'system': 'linux-x64', 'file_path': str(local)},
        ]),
    }
    runner = _AutoDistributionRunner(
        'aarch64\n---\nmusl libc (aarch64)\nVersion 1.2.4\n---\n'
        '/dev/sda1 102400 1024 101376 2% /tmp\n'
    )
    monkeypatch.setattr(g, '_runner', lambda cluster: runner)
    monkeypatch.setattr(g, '_execute_distribution', lambda *a, **k: pytest.fail('不得分发'))

    result = g.ensure_single(
        tool_row=row, cluster='c1', namespace='ns', pod='p1',
        artifact_system='linux-x64', install_path='/tmp/arthas/tool.bin',
    )

    assert result['status'] == 'failed'
    assert result['pod_check_status'] == 'artifact_system_mismatch'
    assert 'linux-arm64-musl' in result['error_message']
    assert not any(call[0] == 'cp' for call in runner.calls)


@pytest.mark.parametrize(
    ('probe_out', 'want_system'),
    [
        ('x86_64\n---\nldd (GNU libc) 2.31\n---\n/dev/sda1 102400 1024 101376 2% /tmp\n', 'linux-x64'),
        ('arm64\n---\nldd (GNU libc) 2.36\n---\n/dev/sda1 102400 1024 101376 2% /tmp\n', 'linux-arm64'),
        ('aarch64\n---\nmusl libc (aarch64)\nVersion 1.2.4\n---\n/dev/sda1 102400 1024 101376 2% /tmp\n', 'linux-arm64-musl'),
    ],
)
@pytest.mark.parametrize('explicit_system', [False, True])
def test_ensure_single_selects_matching_glibc_or_musl_artifact(
    tmp_path, monkeypatch, probe_out, want_system, explicit_system,
):
    g = ToolDistributionGateway()
    artifacts = []
    for index, system in enumerate(('linux-x64', 'linux-arm64', 'linux-arm64-musl')):
        local = tmp_path / f'tool-{index}.bin'
        local.write_bytes(system.encode())
        artifacts.append({'id': index, 'system': system, 'file_path': str(local)})
    row = {'id': 7, 'name': 'demo', 'tool_type': 'generic', 'artifacts_json': json.dumps(artifacts)}
    runner = _AutoDistributionRunner(probe_out)
    monkeypatch.setattr(g, '_runner', lambda cluster: runner)
    fake_db = pytest.importorskip('unittest.mock').MagicMock()
    fake_db.fetch_one.return_value = None
    fake_db.insert.return_value = 1
    monkeypatch.setattr(gw_mod, 'db', fake_db)
    monkeypatch.setattr(gw_mod.AuditService, 'log_tool_package_distributed', staticmethod(lambda *a, **k: None))

    result = g.ensure_single(
        tool_row=row, cluster='c1', namespace='ns', pod='p1',
        artifact_system=want_system if explicit_system else '',
        install_path=f'/tmp/arthas/{want_system}.bin',
    )

    assert result['status'] == 'success'
    copied = [call for call in runner.calls if call[0] == 'cp']
    assert len(copied) == 1
    assert copied[0][1] == str(tmp_path / f"tool-{('linux-x64', 'linux-arm64', 'linux-arm64-musl').index(want_system)}.bin")
    assert result['sha256_match'] is True


def test_ensure_single_unknown_environment_can_use_explicit_universal_artifact(tmp_path, monkeypatch):
    g = ToolDistributionGateway()
    local = tmp_path / 'universal.bin'
    local.write_bytes(b'universal')
    row = {
        'id': 7,
        'name': 'demo',
        'tool_type': 'generic',
        'artifacts_json': json.dumps([
            {'id': 0, 'system': 'universal', 'file_path': str(local)},
        ]),
    }
    runner = _AutoDistributionRunner('x86_64\n---\nldd: not found\n---\n/dev/sda1 100 1 99 1% /tmp\n')
    monkeypatch.setattr(g, '_runner', lambda cluster: runner)
    fake_db = pytest.importorskip('unittest.mock').MagicMock()
    fake_db.fetch_one.return_value = None
    fake_db.insert.return_value = 1
    monkeypatch.setattr(gw_mod, 'db', fake_db)
    monkeypatch.setattr(gw_mod.AuditService, 'log_tool_package_distributed', staticmethod(lambda *a, **k: None))

    result = g.ensure_single(
        tool_row=row, cluster='c1', namespace='ns', pod='p1',
        artifact_system='universal', install_path='/tmp/arthas/universal.bin',
    )

    assert result['status'] == 'success'
    assert any(call[0] == 'cp' and call[1] == str(local) for call in runner.calls)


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
