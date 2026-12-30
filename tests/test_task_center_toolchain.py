import hashlib
import json
import pathlib
import re
import tarfile
from types import SimpleNamespace

import pytest
from flask import Flask

from api import task_center
from services import task_execution_gateway as execution_gateway
from services.run_log_store import MAX_RESULT_JSON_BYTES, RunLogStore
from services.task_execution_gateway import TaskExecutionGateway, task_execution_metadata

ROOT = pathlib.Path(__file__).resolve().parents[1]
TASK_CENTER = (ROOT / 'api' / 'task_center.py').read_text(encoding='utf-8')
SCHEMA = (ROOT / 'models' / 'schema.py').read_text(encoding='utf-8')
TASK_EXECUTION_GATEWAY = (ROOT / 'services' / 'task_execution_gateway.py').read_text(encoding='utf-8')


class _RevisionDb:
    def __init__(self):
        self.rows = {
            'script_template': {
                'id': 1,
                'name': 'template-v1',
                'version': '1',
                'runtime': 'shell',
                'script_body': 'echo template-v1',
                'default_timeout': 60,
                'tool_package_id': 2,
                'capability_id': 3,
                'status': 'published',
                'risk_level': 'medium',
                'parameters_schema': '{}',
                'created_by': 7,
            },
            'tool_package': {
                'id': 2,
                'name': 'package-v1',
                'version': '1',
                'tool_type': 'generic',
                'status': 'active',
                'launch_command': 'echo package-v1',
                'install_path': '',
                'file_path': '',
                'file_name': '',
                'sha256': 'package-sha-v1',
                'source_manifest_json': '{}',
                'parameters_schema': '{}',
            },
            'diagnosis_capability': {
                'id': 3,
                'name': 'capability-v1',
                'version': '1',
                'category': 'jvm',
                'level': 'basic',
                'status': 'active',
                'risk_level': 'low',
                'handler_key': 'jvm.dashboard.v1',
                'params_schema': '{}',
                'visibility': 'public',
                'created_by': 8,
            },
        }
        self.user = {
            'id': 7,
            'username': 'task-user',
            'role': 'user',
            'status': 'active',
        }

    def fetch_one(self, sql, params=()):
        if 'FROM users' in sql:
            return dict(self.user) if params and params[0] == self.user['id'] else None
        if 'FROM script_templates' in sql:
            return dict(self.rows['script_template'])
        if 'FROM tool_packages' in sql:
            return dict(self.rows['tool_package'])
        if 'FROM diagnosis_capabilities' in sql:
            return dict(self.rows['diagnosis_capability'])
        return None

    def fetch_all(self, sql, params=()):
        return []


def _revision_task(source, source_id, digest):
    id_key = {
        'script_template': 'template_id',
        'tool_package': 'tool_package_id',
        'diagnosis_capability': 'capability_id',
    }[source]
    params = {
        'execution_source': source,
        id_key: source_id,
        'source_revision_digest': digest,
        'source_snapshot': {'source': source, 'id': source_id},
        'tool_params': {},
    }
    return {
        'id': None,
        'name': f'{source}-{source_id}',
        'execution_mode': 'pod',
        'template_id': source_id if source == 'script_template' else None,
        'runtime': 'shell',
        'script_body': '',
        'timeout_seconds': 60,
        'params_json': json.dumps(params),
        'target_json': '{}',
    }


def _authoritative_revision(source, source_id, user_id=7):
    id_key = {
        'script_template': 'template_id',
        'tool_package': 'tool_package_id',
        'diagnosis_capability': 'capability_id',
    }[source]
    resolved = task_center._resolve_authoritative_task_source(
        {
            'execution_source': source,
            id_key: source_id,
        },
        user_id=user_id,
        require_digest=False,
        require_execution_adapter=False,
    )
    return resolved['source_revision_digest']


@pytest.mark.parametrize(
    ('source', 'changed_field', 'changed_value'),
    [
        ('script_template', 'script_body', 'echo template-v2'),
        ('tool_package', 'launch_command', 'echo package-v2'),
        ('diagnosis_capability', 'handler_key', 'jvm.dashboard.v2'),
    ],
)
def test_authoritative_source_revision_digest_changes_with_execution_semantics(
    source,
    changed_field,
    changed_value,
):
    database = _RevisionDb()
    row = database.rows[source]
    first = task_center._source_revision_digest(source, row)

    row[changed_field] = changed_value
    second = task_center._source_revision_digest(source, row)

    assert len(first) == 64
    assert len(second) == 64
    assert first != second


@pytest.mark.parametrize(
    ('source', 'source_id', 'changed_field', 'changed_value'),
    [
        ('script_template', 1, 'script_body', 'echo template-v2'),
        ('tool_package', 2, 'launch_command', 'echo package-v2'),
    ],
)
def test_task_center_execute_fails_closed_when_source_revision_changes(
    monkeypatch,
    source,
    source_id,
    changed_field,
    changed_value,
):
    database = _RevisionDb()
    monkeypatch.setattr(task_center, 'db', database)
    expected = _authoritative_revision(source, source_id)
    task = _revision_task(source, source_id, expected)
    database.rows[source][changed_field] = changed_value
    monkeypatch.setattr(
        task_center,
        '_create_run_record',
        lambda *args, **kwargs: pytest.fail('revision mismatch must stop before runner creation'),
    )

    if source == 'script_template':
        with pytest.raises(ValueError) as error:
            task_center._execute_task_definition(task, user_id=7, execution_mode='agent')
        assert getattr(error.value, 'reason_code', '') == 'free_form_execution_forbidden'
        with pytest.raises(ValueError, match='source revision'):
            task_center._bind_task_source_revision(task, user_id=7)
    else:
        with pytest.raises(ValueError, match='source revision'):
            task_center._execute_task_definition(task, user_id=7, execution_mode='agent')


@pytest.mark.parametrize(
    ('source', 'source_id', 'expected_marker'),
    [
        ('script_template', 1, 'template-v1'),
        ('tool_package', 2, 'package-v1'),
    ],
)
def test_task_center_execute_binds_unchanged_authoritative_content_once(
    monkeypatch,
    source,
    source_id,
    expected_marker,
):
    database = _RevisionDb()
    executed = []
    monkeypatch.setattr(task_center, 'db', database)
    expected = _authoritative_revision(source, source_id)
    task = _revision_task(source, source_id, expected)
    if source == 'script_template':
        monkeypatch.setattr(
            task_center,
            '_bind_task_source_revision',
            lambda *args, **kwargs: pytest.fail('retired template must be denied before source binding'),
        )
        with pytest.raises(ValueError) as error:
            task_center._execute_task_definition(task, user_id=7, execution_mode='agent')
        assert getattr(error.value, 'reason_code', '') == 'free_form_execution_forbidden'
        return

    monkeypatch.setattr(task_center, '_prepare_task_for_execution', lambda task, user_id: task)
    monkeypatch.setattr(task_center, '_preflight_task_definition', lambda task, user_id: {
        'can_run': True, 'tool_package_id': 2, 'install_path': '/tmp/package',
        'target': {'cluster_name': 'test', 'namespace': 'orders', 'pod_name': 'p1'},
        'distribution': {'expected_sha256': 'package-sha-v1', 'distribution': {'artifact_id': 0}},
    })
    monkeypatch.setattr(task_center.tool_distribution_gateway, 'inspect', lambda *args, **kwargs: {
        'status': 'distributed', 'pod_sha256': 'package-sha-v1',
    })
    monkeypatch.setattr(task_center, '_create_run_record', lambda *args, **kwargs: 'run-revision')
    monkeypatch.setattr(
        task_center,
        '_execute_task',
        lambda run_id, bound_task, user_id: executed.append(dict(bound_task)) or {
            'status': 'success',
            'stdout': 'ok',
            'stderr': '',
            'exit_code': 0,
            'duration_ms': 1,
            'error_message': '',
            'work_dir': '',
        },
    )
    monkeypatch.setattr(
        task_center,
        '_finish_run_record',
        lambda run_id, result: {'id': run_id, 'status': result['status']},
    )
    monkeypatch.setattr(task_center, '_audit_task_run', lambda *args, **kwargs: None)

    run = task_center._execute_task_definition(task, user_id=7, execution_mode='agent')

    assert run['id'] == 'run-revision'
    assert len(executed) == 1
    assert expected_marker in executed[0]['script_body']


def test_registered_source_missing_digest_fails_closed_but_inline_manual_preflight_is_retired(monkeypatch):
    database = _RevisionDb()
    monkeypatch.setattr(task_center, 'db', database)
    registered = _revision_task('tool_package', 2, '')
    inline = {
        'id': None,
        'name': 'manual-inline',
        'execution_mode': 'pod',
        'runtime': 'shell',
        'script_body': 'echo manual',
        'timeout_seconds': 60,
        'params_json': json.dumps({'execution_source': 'inline_script'}),
        'target_json': '{}',
    }

    registered_preflight = task_center._preflight_task_definition(registered, user_id=7)
    inline_preflight = task_center._preflight_task_definition(inline, user_id=7)

    assert registered_preflight['can_run'] is False
    assert registered_preflight['reason_code'] == 'source_revision_missing'
    assert inline_preflight['can_run'] is False
    assert inline_preflight['reason_code'] == 'free_form_execution_forbidden'


@pytest.mark.parametrize(
    'revocation',
    [
        'foreign_template',
        'private_capability',
        'draft_template',
        'linked_capability_disabled',
        'linked_tool_package_inactive',
    ],
)
def test_template_authority_revocation_blocks_build_preflight_and_execute(monkeypatch, revocation, conformant_database):
    database = _RevisionDb()
    monkeypatch.setattr(task_center, 'db', database)
    digest = _authoritative_revision('script_template', 1)
    if revocation == 'foreign_template':
        database.rows['script_template']['created_by'] = 8
    elif revocation == 'private_capability':
        database.rows['diagnosis_capability']['visibility'] = 'private'
    elif revocation == 'draft_template':
        database.rows['script_template']['capability_id'] = None
    elif revocation == 'linked_capability_disabled':
        database.rows['diagnosis_capability']['status'] = 'disabled'
    elif revocation == 'linked_tool_package_inactive':
        database.rows['tool_package']['status'] = 'inactive'

    app = Flask(__name__)
    with app.app_context():
        payload, error = task_center._build_task_definition_payload(
            {
                'name': 'registered-template',
                'execution_mode': 'pod',
                'execution_source': 'script_template',
                'template_id': 1,
                'source_revision_digest': digest,
                'target': {
                    'cluster_name': 'prod',
                    'namespace': 'order',
                    'pod_name': 'order-abc',
                },
            },
            user_id=7,
        )
    assert payload is None
    assert error is not None
    assert error[1] == 410
    assert error[0].get_json()['reason_code'] == 'free_form_execution_forbidden'

    task = _revision_task('script_template', 1, digest)
    preflight = task_center._preflight_task_definition(task, user_id=7)
    assert preflight['can_run'] is False
    assert preflight['reason_code'] == 'free_form_execution_forbidden'
    monkeypatch.setattr(
        task_center,
        '_create_run_record',
        lambda *args, **kwargs: pytest.fail('revoked source must stop before runner creation'),
    )
    with pytest.raises(ValueError) as error:
        task_center._execute_task_definition(task, user_id=7, execution_mode='agent')
    assert getattr(error.value, 'reason_code', '') == 'free_form_execution_forbidden'
    with pytest.raises(ValueError):
        task_center._bind_task_source_revision(task, user_id=7)


def test_authoritative_digest_changes_when_capability_authorization_mode_changes(monkeypatch):
    database = _RevisionDb()
    database.rows['diagnosis_capability']['created_by'] = 7
    monkeypatch.setattr(task_center, 'db', database)

    public_digest = _authoritative_revision('diagnosis_capability', 3)
    database.rows['diagnosis_capability']['visibility'] = 'private'
    owner_digest = _authoritative_revision('diagnosis_capability', 3)

    assert public_digest != owner_digest


def test_group_visibility_is_not_authorized(monkeypatch):
    database = _RevisionDb()
    database.rows['diagnosis_capability']['visibility'] = 'group'
    monkeypatch.setattr(task_center, 'db', database)

    with pytest.raises(task_center._TaskSourceError, match='not authorized'):
        _authoritative_revision('diagnosis_capability', 3)


def test_diagnosis_capability_uses_task_center_execution_adapter(monkeypatch):
    database = _RevisionDb()
    monkeypatch.setattr(task_center, 'db', database)
    digest = _authoritative_revision('diagnosis_capability', 3)
    task = _revision_task('diagnosis_capability', 3, digest)
    monkeypatch.setattr(task_center, '_preflight_diagnosis_capability_task', lambda task, user_id: {
        'can_run': True,
        'status': 'ready',
        'message': 'diagnosis capability ready',
        'connection_id': 'conn-1',
    })
    monkeypatch.setattr(task_center, '_prepare_task_for_execution', lambda task, user_id: task)
    monkeypatch.setattr(task_center, '_create_run_record', lambda *args, **kwargs: 'run-1')
    monkeypatch.setattr(task_center, '_execute_diagnosis_capability_task', lambda run_id, task, user_id: {
        'status': 'success',
        'stdout': '',
        'stderr': '',
        'exit_code': 0,
        'duration_ms': 12,
        'error_message': '',
    })
    monkeypatch.setattr(task_center, '_finish_run_record', lambda run_id, result: {
        'id': run_id,
        'run_id': run_id,
        'status': result['status'],
        'user_id': 7,
        'started_at': '2026-08-15T10:00:00+00:00',
        'finished_at': '2026-08-15T10:00:01+00:00',
        'result_json': {'summary': 'Diagnosis completed', 'artifacts': []},
    })
    monkeypatch.setattr(task_center, '_audit_task_run', lambda *args, **kwargs: None)

    preflight = task_center._preflight_task_definition(task, user_id=7)
    run = task_center._execute_task_definition(task, user_id=7, execution_mode='agent')

    assert preflight['can_run'] is True
    assert preflight['connection_id'] == 'conn-1'
    assert run['run_id'] == 'run-1'
    assert run['status'] == 'success'


def test_create_and_update_routes_use_user_aware_registered_source_builder():
    assert TASK_CENTER.count(
        '_build_task_definition_payload(data, user_id=current_user.id)'
    ) == 2


def test_seed_builtin_arthas_tool_package_source_exists():
    assert 'builtin-arthas-offline' in TASK_CENTER
    assert "tool_type" in TASK_CENTER
    assert "arthas" in TASK_CENTER
    assert "arthas-boot.jar" in TASK_CENTER
    assert "install_path" in TASK_CENTER


def test_tool_package_upload_and_distribute_routes_exist():
    assert "@task_bp.route('/tool-packages/upload'" in TASK_CENTER
    assert "@task_bp.route('/tool-packages/<int:package_id>/distribute'" in TASK_CENTER
    assert "@task_bp.route('/tool-packages/<int:package_id>/verify'" in TASK_CENTER


def test_tool_package_catalog_sync_routes_and_metadata_exist():
    assert "@task_bp.route('/tool-packages/catalog'" in TASK_CENTER
    assert "@task_bp.route('/tool-packages/catalog/sync'" in TASK_CENTER
    assert "@task_bp.route('/tool-packages/catalog/import'" in TASK_CENTER
    assert '_REFERENCE_TOOL_CATALOG' in TASK_CENTER
    assert 'supported_systems_json' in TASK_CENTER
    assert 'artifacts_json' in TASK_CENTER
    assert 'usage_markdown' in TASK_CENTER
    assert 'launch_command' in TASK_CENTER
    assert 'downloaded_at' in TASK_CENTER
    assert "tools/tool-packages" in TASK_CENTER
    assert '_resolve_distribution_file_path' in TASK_CENTER
    assert 'artifact_system' in TASK_CENTER
    assert "'requires_upload': False" in TASK_CENTER
    assert "'uploaded_systems': uploaded_systems" in TASK_CENTER
    assert "'status': 'active'" in TASK_CENTER
    assert 'jattach-linux-arm64.tgz' in TASK_CENTER
    assert 'archive_member' in TASK_CENTER
    assert '_catalog_artifact_path' in TASK_CENTER
    assert 'cache_hit' in TASK_CENTER
    assert '_normalize_catalog_import_entry' in TASK_CENTER
    assert '_upsert_tool_package_from_catalog' in TASK_CENTER
    assert '_parse_catalog_import_payload' in TASK_CENTER
    assert '_parse_catalog_csv' in TASK_CENTER


def test_extract_archive_member_writes_target_file(tmp_path):
    source_file = tmp_path / 'jattach'
    source_file.write_bytes(b'arm64-binary')
    archive_file = tmp_path / 'jattach-linux-arm64.tgz'
    target_file = tmp_path / 'jattach-linux-arm64'
    with tarfile.open(archive_file, 'w:gz') as archive:
        archive.add(source_file, arcname='bin/jattach')

    task_center._extract_archive_member(archive_file, 'jattach', target_file)

    assert target_file.read_bytes() == b'arm64-binary'


def test_catalog_artifact_path_uses_stable_tool_system_layout():
    package = {'tool_type': 'jattach', 'name': 'jattach', 'file_name': 'jattach'}
    artifact = {'system': 'linux-arm64', 'file_name': 'jattach-linux-arm64'}

    path = task_center._catalog_artifact_path(package, artifact)

    assert path.as_posix().endswith('tools/tool-packages/catalog/jattach/linux-arm64/jattach-linux-arm64')


def test_catalog_artifact_path_keeps_universal_at_tool_root():
    package = {'tool_type': 'arthas', 'name': 'arthas-boot', 'file_name': 'arthas-boot.jar'}
    artifact = {'system': 'universal', 'file_name': 'arthas-boot.jar'}

    path = task_center._catalog_artifact_path(package, artifact)

    assert path.as_posix().endswith('tools/tool-packages/catalog/arthas-boot/arthas-boot.jar')


def test_reference_catalog_contains_summarized_doc_tools_without_download_sources():
    names = {entry['name'] for entry in task_center._REFERENCE_TOOL_CATALOG}

    for name in {
        'k8s_scan-v2.0.3',
        'redis_scan-V2.1.11',
        'form_load_statistics-1.0.0',
        'error_log_statistics-v1.1.6',
        'dm_log_analyzer-1.5.0',
        'diag_flow-v1.0.2',
        'log_search-v3.6.9',
        'log_statistics-1.0.0',
        'sy_profiler-v1.0.2',
        'db_stress-v1.1.4',
    }:
        assert name in names

    entry = next(item for item in task_center._REFERENCE_TOOL_CATALOG if item['name'] == 'k8s_scan-v2.0.3')
    package = task_center._catalog_package_without_download(entry)

    assert package['status'] == 'active'
    assert package['file_path'].replace('\\', '/').endswith('tools/tool-packages/diagnostic/k8s_scan/linux/k8s_scan-v2.0.3-linux.tar.gz')
    assert package['usage_markdown']
    assert task_center._json_loads(package['source_manifest_json'])['requires_upload'] is False
    assert task_center._catalog_tool_dir_name(entry['name']) == 'k8s_scan'
    assert task_center._catalog_entry_has_download_sources(entry) is False
    assert '--output "${TASK_OUTPUT_DIR}"' in entry['launch_command']
    manifest = task_center._json_loads(package['source_manifest_json'])
    assert manifest['extract_dir'] == '/tmp/diagnostic-tools/k8s_scan/current'
    assert manifest['executable_path'] == '/tmp/diagnostic-tools/k8s_scan/current/k8s_scan'
    assert manifest['parameters_schema']['properties']['namespace']['default'] == 'default'


def test_normalize_catalog_import_entry_accepts_chinese_field_names():
    entry = task_center._normalize_catalog_import_entry({
        '工具名称': 'demo-tool',
        '工具类型': 'generic',
        '支持系统': 'linux-x64, linux-arm64',
        '下载地址': 'https://example.com/demo-tool',
        '安装路径': '/tmp/arthas/demo-tool',
        '使用方法': 'run demo-tool',
        '启动命令': '/tmp/arthas/demo-tool --help',
        '多系统文件': [
            {'系统': 'linux-x64', '下载地址': 'https://example.com/x64', '文件名': 'demo-x64'},
        ],
    })

    assert entry['name'] == 'demo-tool'
    assert entry['source_url'] == 'https://example.com/demo-tool'
    assert entry['supported_systems'] == 'linux-x64, linux-arm64'
    assert entry['usage_markdown'] == 'run demo-tool'
    assert entry['launch_command'] == '/tmp/arthas/demo-tool --help'
    assert entry['artifacts'][0]['file_name'] == 'demo-x64'


def test_parse_catalog_csv_accepts_feishu_export_headers():
    rows = task_center._parse_catalog_csv(
        '工具名称,工具类型,下载地址,支持系统,安装路径,使用方法,启动命令\n'
        'demo-tool,generic,https://example.com/demo,"linux-x64, linux-arm64",/tmp/demo,run demo,/tmp/demo --help\n'
    )

    assert rows[0]['工具名称'] == 'demo-tool'
    assert rows[0]['支持系统'] == 'linux-x64, linux-arm64'
    entry = task_center._normalize_catalog_import_entry(rows[0])
    assert entry['name'] == 'demo-tool'
    assert entry['launch_command'] == '/tmp/demo --help'


def test_catalog_import_payload_requires_explicit_download_flag():
    rows, download = task_center._parse_catalog_import_payload([
        {'name': 'doc-only-tool', 'tool_type': 'generic'},
    ])

    assert rows[0]['name'] == 'doc-only-tool'
    assert download is False

    rows, download = task_center._parse_catalog_import_payload({
        'tools': [{'name': 'downloadable-tool', 'source_url': 'https://example.com/tool'}],
        'download': True,
    })

    assert rows[0]['name'] == 'downloadable-tool'
    assert download is True


def test_distribution_artifact_selection_prefers_requested_system(tmp_path):
    x64_file = tmp_path / 'tool-x64.bin'
    arm64_file = tmp_path / 'tool-arm64.bin'
    x64_file.write_bytes(b'x64')
    arm64_file.write_bytes(b'arm64')
    row = {
        'file_path': str(x64_file),
        'artifacts_json': task_center._json_dumps([
            {'system': 'linux-x64', 'file_path': str(x64_file), 'file_name': 'tool-x64.bin'},
            {'system': 'linux-arm64', 'file_path': str(arm64_file), 'file_name': 'tool-arm64.bin'},
        ]),
    }

    artifact = task_center._select_tool_artifact(row, 'linux-arm64')
    assert artifact['file_name'] == 'tool-arm64.bin'
    assert task_center._resolve_distribution_file_path(row, 'linux-arm64') == arm64_file


def test_distribution_artifact_selection_falls_back_to_linux_x64_when_unspecified(tmp_path):
    x64_file = tmp_path / 'tool-x64.bin'
    x64_file.write_bytes(b'x64')
    row = {
        'file_path': '',
        'artifacts_json': task_center._json_dumps([
            {'system': 'linux-x64', 'file_path': str(x64_file), 'file_name': 'tool-x64.bin'},
        ]),
    }

    artifact = task_center._select_tool_artifact(row)
    assert artifact['file_name'] == 'tool-x64.bin'
    assert task_center._resolve_distribution_file_path(row) == x64_file


def test_distribution_artifact_selection_skips_placeholder_when_unspecified(tmp_path):
    x64_file = tmp_path / 'tool-x64.bin'
    x64_file.write_bytes(b'x64')
    row = {
        'file_path': '',
        'artifacts_json': task_center._json_dumps([
            {'system': 'linux-arm64', 'file_path': '', 'file_name': 'tool-arm64.bin'},
            {'system': 'linux-x64', 'file_path': str(x64_file), 'file_name': 'tool-x64.bin'},
        ]),
    }

    artifact = task_center._select_tool_artifact(row)
    assert artifact['file_name'] == 'tool-x64.bin'
    assert task_center._resolve_distribution_file_path(row) == x64_file


def test_distribution_artifact_selection_rejects_missing_requested_system(tmp_path):
    x64_file = tmp_path / 'tool-x64.bin'
    x64_file.write_bytes(b'x64')
    row = {
        'file_path': str(x64_file),
        'artifacts_json': task_center._json_dumps([
            {'system': 'linux-x64', 'file_path': str(x64_file), 'file_name': 'tool-x64.bin'},
        ]),
    }

    assert task_center._select_tool_artifact(row, 'linux-arm64') is None
    assert task_center._resolve_distribution_file_path(row, 'linux-arm64') is None


def test_validate_tool_install_path_rejects_unsafe_paths():
    invalid_paths = ['../arthas.jar', 'tmp/arthas.jar', '/etc/passwd', '/bin/arthas.jar', '/usr/bin/arthas.jar', '/tmp/a\nb.jar']
    for path in invalid_paths:
        try:
            task_center._validate_tool_install_path(path)
        except ValueError:
            continue
        raise AssertionError(f'{path} should be rejected')


def test_validate_tool_install_path_accepts_safe_paths():
    assert task_center._validate_tool_install_path('/tmp/arthas/arthas-boot.jar') == '/tmp/arthas/arthas-boot.jar'
    assert task_center._validate_tool_install_path('/app/arthas/arthas-boot.jar') == '/app/arthas/arthas-boot.jar'


def test_sha256_helper_returns_expected_digest(tmp_path):
    f = tmp_path / 'arthas-boot.jar'
    f.write_bytes(b'arthas-offline-test')
    assert task_center._sha256_file(f) == hashlib.sha256(b'arthas-offline-test').hexdigest()


def test_retransform_and_pod_file_server_templates_are_seeded():
    assert 'Arthas jad/retransform 热更新工作流' in TASK_CENTER
    assert 'Arthas 上传源码覆盖并 retransform' in TASK_CENTER
    assert 'Pod Python 文件下载服务' in TASK_CENTER
    assert 'jad --source-only' in TASK_CENTER
    assert 'retransform' in TASK_CENTER
    assert 'python3 -m http.server' in TASK_CENTER


def test_arthas_user_case_product_templates_are_seeded():
    expected = [
        'CPU 高负载一键诊断',
        'Trace 调用链耗时分析',
        'Watch 方法现场观测',
        'Controller 请求入口定位',
        'TraceId 上下文提取',
        'Spring 事务配置生效诊断',
        'Logger 动态日志级别调整',
        'Heapdump 内存快照工具',
        'VMOption 运行时参数查看',
        'ClassLoader 类冲突排查',
        '在线反编译 jad',
        'CPU 火焰图',
    ]
    for name in expected:
        assert name in TASK_CENTER, f'Missing template: {name}'
    for command in ('thread -n 5', 'trace ', 'watch ', 'stack ', 'logger', 'heapdump', 'vmoption', 'classloader', 'jad ', 'profiler '):
        assert command in TASK_CENTER, f'Missing command: {command}'


def test_user_case_capability_metadata_exists():
    assert '_USER_CASE_CAPABILITIES' in TASK_CENTER
    assert 'github_issue' in TASK_CENTER
    assert 'product_stage' in TASK_CENTER
    assert 'spectre' in TASK_CENTER


def test_upload_source_route_and_safe_java_source_validation_exist():
    assert "@task_bp.route('/arthas/source-upload'" in TASK_CENTER
    assert '_validate_java_source_filename' in TASK_CENTER
    assert task_center._validate_java_source_filename('Demo.java') == 'Demo.java'
    for name in ('../Demo.java', 'Demo.txt', 'A/B.java', ''):
        try:
            task_center._validate_java_source_filename(name)
        except ValueError:
            continue
        raise AssertionError(f'{name} should be rejected')


def test_distribution_history_route_exists():
    """测试：分发历史 API 端点存在。"""
    assert "@task_bp.route('/tool-packages/distributions'" in TASK_CENTER
    assert 'list_distributions' in TASK_CENTER


def test_legacy_toolbox_routes_and_tables_are_absent():
    for route in (
        "@task_bp.route('/script-tools",
        "@task_bp.route('/quick-actions",
        "@task_bp.route('/distributions",
    ):
        assert route not in TASK_CENTER

    for table in ('script_tools', 'quick_actions', 'tool_distributions'):
        assert table not in TASK_CENTER


def test_authoritative_toolbox_sources_remain_available():
    assert "@task_bp.route('/script-templates'" in TASK_CENTER
    assert 'FROM script_templates' in TASK_CENTER
    assert "@task_bp.route('/capabilities'" in TASK_CENTER
    assert 'FROM diagnosis_capabilities' in TASK_CENTER
    assert "@task_bp.route('/tool-packages/distributions'" in TASK_CENTER
    assert 'FROM tool_package_distributions' in TASK_CENTER


def test_distribute_response_includes_standardized_fields():
    """测试：分发接口返回标准化字段。"""
    # 检查 distribute_tool_package 返回结果包含所需字段
    assert 'local_sha256' in TASK_CENTER
    assert 'pod_sha256' in TASK_CENTER
    assert 'pod_check_status' in TASK_CENTER
    assert 'install_path' in TASK_CENTER
    assert 'sha256_match' in TASK_CENTER


def test_record_distribution_helper_exists():
    """测试：_record_distribution 辅助函数存在。"""
    assert '_record_distribution' in TASK_CENTER
    assert 'tool_package_distributions' in TASK_CENTER


def test_distribution_history_table_schema():
    """测试：分发历史表结构正确。"""
    # 检查表创建 SQL 包含必要字段
    assert 'CREATE TABLE IF NOT EXISTS tool_package_distributions' in SCHEMA
    assert 'package_id INTEGER' in SCHEMA
    assert 'local_sha256 TEXT' in SCHEMA
    assert 'pod_sha256 TEXT' in SCHEMA
    assert 'pod_check_status TEXT' in SCHEMA
    assert 'status TEXT' in SCHEMA
    assert 'stderr TEXT' in SCHEMA


def test_task_center_consumes_authoritative_schema_without_runtime_ddl():
    assert 'def init_task_tables' not in TASK_CENTER
    assert re.search(r'CREATE\s+TABLE|ALTER\s+TABLE|RENAME\s+TO', TASK_CENTER, re.I) is None


def test_distribution_history_returns_correct_structure():
    """测试：分发历史 API 返回正确结构。"""
    # 检查 list_distributions 返回结构
    assert "'distributions'" in TASK_CENTER
    assert "'count'" in TASK_CENTER


def test_distribute_records_history_on_success_and_failure():
    """测试：分发成功和失败时都记录历史。"""
    # 旧接口与批量分发共用网关，由网关统一校验并记录。
    route = TASK_CENTER.split('def distribute_tool_package(')[1].split('def _record_distribution(')[0]
    assert 'tool_distribution_gateway.ensure_single(' in route
    assert 'cp_to_pod(' not in route


def test_task_center_tool_options_contract_exists():
    assert "@task_bp.route('/tool-options'" in TASK_CENTER
    assert '_ALLOWED_EXECUTION_SOURCES' in TASK_CENTER
    assert '_tool_package_to_option' in TASK_CENTER
    assert '_template_to_option' in TASK_CENTER
    assert '_capability_to_option' in TASK_CENTER
    assert "'tool_package'" in TASK_CENTER
    assert "'diagnosis_capability'" in TASK_CENTER
    assert "'script_template'" in TASK_CENTER
    assert "'source_snapshot'" in TASK_CENTER
    assert "'name': package.get('name')" in TASK_CENTER
    assert "'parameters_schema':" in TASK_CENTER
    assert "'requires_distribution': True" in TASK_CENTER
    assert "'category': capability.get('category')" in TASK_CENTER
    assert "'level': capability.get('level')" in TASK_CENTER
    assert '_tool_package_is_task_selectable(package, allow_metadata_only)' in TASK_CENTER
    assert '_tool_package_task_source_unavailable_reason(' in TASK_CENTER


def test_create_definition_persists_tool_source_in_params_json_without_schema_change():
    assert 'params_payload.update({' in TASK_CENTER
    assert "'execution_source': execution_source" in TASK_CENTER
    assert "'tool_package_id': tool_package_id" in TASK_CENTER
    assert "'capability_id': capability_id" in TASK_CENTER
    assert "'source_snapshot': source_snapshot or {}" in TASK_CENTER
    assert "'params_json': _json_dumps(params_payload)" in TASK_CENTER
    assert 'ALTER TABLE task_definitions ADD COLUMN execution_source' not in TASK_CENTER
    assert 'ALTER TABLE task_definitions ADD COLUMN tool_package_id' not in TASK_CENTER
    assert 'ALTER TABLE task_definitions ADD COLUMN source_snapshot_json' not in TASK_CENTER


def test_task_definition_update_route_uses_same_tool_source_contract():
    assert "@task_bp.route('/definitions/<int:task_id>', methods=['PUT'])" in TASK_CENTER
    assert 'def update_definition(task_id: int):' in TASK_CENTER
    assert '_build_task_definition_payload(data)' in TASK_CENTER
    assert "db.update('task_definitions', payload, 'id = ?'" in TASK_CENTER


def test_task_definition_detail_route_returns_script_for_safe_editing():
    assert "@task_bp.route('/definitions/<int:task_id>', methods=['GET'])" in TASK_CENTER
    assert 'def get_definition(task_id: int):' in TASK_CENTER
    assert '_row_to_task(row, include_script=True)' in TASK_CENTER

    row = {
        'id': 9,
        'name': 'inline check',
        'script_body': 'echo keep-me',
        'params_json': json.dumps({'description': 'desc'}, ensure_ascii=False),
        'target_json': json.dumps({'cluster_name': 'prod'}, ensure_ascii=False),
    }

    list_item = task_center._row_to_task(row)
    assert list_item['has_inline_script'] is True
    assert 'script_body' not in list_item

    detail_item = task_center._row_to_task(row, include_script=True)
    assert detail_item['has_inline_script'] is True
    assert detail_item['script_body'] == 'echo keep-me'


def test_task_definition_payload_accepts_service_name_pod_target(monkeypatch):
    class FakeUser:
        id = 1
        role = 'admin'
        is_admin = True

    monkeypatch.setattr(task_center, 'current_user', FakeUser())
    monkeypatch.setattr(task_center, 'db', _RevisionDb())
    monkeypatch.setattr(
        task_center.AuthorizationService,
        'require_namespace_access',
        lambda user, cluster, namespace: (None, 200),
    )

    app = Flask(__name__)
    with app.app_context():
        payload, error = task_center._build_task_definition_payload({
            'name': 'order service check',
            'execution_mode': 'pod',
            'runtime': 'shell',
            'script_body': 'echo caller-override-must-not-be-used',
            'target': {
                'cluster_name': 'prod',
                'namespace': 'order',
                'service_name': 'order-service',
                'container': 'app',
            },
            'execution_source': 'tool_package',
            'tool_package_id': 2,
            'tool_params': {},
        }, user_id=1)

    assert error is None
    assert payload['execution_mode'] == 'pod'
    assert 'package-v1' in payload['script_body']
    assert 'caller-override' not in payload['script_body']
    target = json.loads(payload['target_json'])
    assert target['service_name'] == 'order-service'
    assert target['pod_name'] == ''


def test_tool_package_source_generates_executable_shell_script():
    package = {
        'id': 3,
        'name': 'demo-tool',
        'install_path': '/tmp/diagnostic-tools/demo/demo-tool',
        'launch_command': './demo-tool --class ${class} --limit ${limit:-10} --flag ${flag}',
        'sha256': 'abc123',
    }
    script = task_center._build_tool_package_script(package, {
        'class': 'demo.Foo; rm -rf /',
        'limit': 5,
        'flag': True,
    })
    snapshot = task_center._tool_package_source_snapshot(package)

    assert 'TOOL_INSTALL_PATH=' in script
    assert 'export TOOL_INSTALL_PATH TOOL_INSTALL_DIR' in script
    assert 'TOOL_LAUNCH_COMMAND=' in script
    assert 'TASK_OUTPUT_DIR=' in script
    assert 'export TOOL_PARAM_CLASS=' in script
    assert 'export TOOL_PARAM_LIMIT=5' in script
    assert 'export TOOL_PARAM_FLAG=true' in script
    assert 'demo.Foo; rm -rf /' in script
    assert '--limit 5' in script
    assert '${class}' not in script
    assert '${limit:-10}' not in script
    assert 'eval "$TOOL_LAUNCH_COMMAND"' in script
    assert snapshot['sha256'] == 'abc123'


def test_tool_launch_command_default_uses_default_for_missing_or_empty_values():
    command = './k8s_scan --namespace ${namespace:-default} --output "${TASK_OUTPUT_DIR}"'

    missing_value = task_center._render_tool_launch_command(command, {})
    empty_value = task_center._render_tool_launch_command(command, {'namespace': ''})
    explicit_value = task_center._render_tool_launch_command(command, {'namespace': 'prod'})

    assert '--namespace default' in missing_value
    assert '--namespace default' in empty_value
    assert '--namespace prod' in explicit_value
    assert '${TASK_OUTPUT_DIR}' in explicit_value


def test_tool_launch_command_renders_json_schema_property_names_with_dash_or_dot():
    command = './scan --service ${service-name:-order-api} --threshold ${jvm.threshold} --output "${TASK_OUTPUT_DIR}"'

    rendered = task_center._render_tool_launch_command(command, {
        'service-name': 'pay-api',
        'jvm.threshold': 80,
    })

    assert '--service pay-api' in rendered
    assert '--threshold 80' in rendered
    assert '${TASK_OUTPUT_DIR}' in rendered


def test_tool_package_archive_script_extracts_before_launching():
    package = {
        'id': 3,
        'name': 'k8s_scan-v2.0.3',
        'install_path': '/tmp/diagnostic-tools/k8s_scan/k8s_scan-v2.0.3-linux.tar.gz',
        'launch_command': './k8s_scan --namespace ${namespace:-default} --output "${TASK_OUTPUT_DIR}"',
        'source_manifest': {
            'extract_dir': '/tmp/diagnostic-tools/k8s_scan/current',
            'executable_path': '/tmp/diagnostic-tools/k8s_scan/current/k8s_scan',
        },
    }

    script = task_center._build_tool_package_script(package, {'namespace': 'prod'})

    assert 'TOOL_EXTRACT_DIR=/tmp/diagnostic-tools/k8s_scan/current' in script
    assert 'export TOOL_EXTRACT_DIR' in script
    assert 'tar -xzf "$TOOL_INSTALL_PATH" -C "$TOOL_EXTRACT_DIR"' in script
    assert 'TOOL_EXECUTABLE=/tmp/diagnostic-tools/k8s_scan/current/k8s_scan' in script
    assert 'export TOOL_EXECUTABLE' in script
    assert 'cd "$TOOL_EXTRACT_DIR"' in script
    assert '--namespace prod' in script
    assert '--output "${TASK_OUTPUT_DIR}"' in script


def test_tool_package_archive_launch_command_must_not_point_to_archive():
    package = {
        'id': 3,
        'name': 'k8s_scan-v2.0.3',
        'install_path': '/tmp/diagnostic-tools/k8s_scan/k8s_scan-v2.0.3-linux.tar.gz',
        'launch_command': '/tmp/diagnostic-tools/k8s_scan/k8s_scan-v2.0.3-linux.tar.gz',
    }

    with pytest.raises(ValueError, match='launch_command 不能指向压缩包'):
        task_center._build_tool_package_script(package, {})


def test_tool_package_launch_command_validation_rejects_archive_entrypoint():
    with pytest.raises(ValueError, match='install_path/archive_path'):
        task_center._validate_tool_launch_command('/tmp/diagnostic-tools/k8s_scan/k8s_scan-v2.0.3-linux.tar.gz')

    with pytest.raises(ValueError, match='launch_command 不能指向压缩包'):
        task_center._catalog_entry_to_package({
            'name': 'bad-k8s-scan',
            'install_path': '/tmp/diagnostic-tools/k8s_scan/k8s_scan-v2.0.3-linux.tar.gz',
            'launch_command': '/tmp/diagnostic-tools/k8s_scan/k8s_scan-v2.0.3-linux.tar.gz',
        })


def test_tool_package_write_routes_reuse_launch_command_archive_guard():
    route_patterns = {
        'create': r"def create_tool_package\(\):(?P<body>.*?)(?=\n@task_bp\.route)",
        'upload': r"def upload_tool_package\(\):(?P<body>.*?)(?=\n@task_bp\.route)",
        'update': r"def update_tool_package\(package_id: int\):(?P<body>.*?)(?=\n@task_bp\.route)",
    }

    for route_name, pattern in route_patterns.items():
        match = re.search(pattern, TASK_CENTER, re.S)
        assert match, f'{route_name} route should exist'
        assert '_validate_tool_launch_command' in match.group('body')


def test_tool_package_option_exposes_manifest_parameters_schema():
    package = {
        'id': 3,
        'name': 'k8s_scan-v2.0.3',
        'install_path': '/tmp/diagnostic-tools/k8s_scan/k8s_scan-v2.0.3-linux.tar.gz',
        'launch_command': './k8s_scan --namespace ${namespace:-default}',
        'source_manifest': {
            'parameters_schema': {
                'type': 'object',
                'properties': {
                    'namespace': {'type': 'string', 'default': 'default'},
                },
            },
        },
    }

    option = task_center._tool_package_to_option(package)

    assert option['parameters_schema']['properties']['namespace']['default'] == 'default'
    assert option['params_schema'] == option['parameters_schema']
    assert option['archive_path'] == '/tmp/diagnostic-tools/k8s_scan/k8s_scan-v2.0.3-linux.tar.gz'
    assert option['output_dir'] == '${TASK_OUTPUT_DIR}'


def test_pod_shell_command_exports_run_output_dir():
    shell_command = task_center._build_pod_shell_command('shell', 'echo ok', 'run-123')

    assert 'TASK_RUN_ID=run-123' in shell_command
    assert 'TASK_OUTPUT_DIR="/tmp/task-center-runs/$TASK_RUN_ID"' in shell_command
    assert 'mkdir -p "$TASK_OUTPUT_DIR"' in shell_command


def test_windows_shell_command_converts_script_path_for_wsl_bash(monkeypatch):
    monkeypatch.setattr(task_center.os, 'name', 'nt')
    monkeypatch.setattr(task_center.shutil, 'which', lambda name: r'C:\Windows\System32\bash.exe')

    command = task_center._build_command(
        'shell',
        pathlib.PureWindowsPath(r'D:\workspace\runs\run-123\script.sh'),
    )

    assert command == [
        r'C:\Windows\System32\bash.exe',
        '/mnt/d/workspace/runs/run-123/script.sh',
    ]


def test_windows_shell_output_dir_uses_bash_compatible_path():
    wsl_path = task_center._windows_path_for_bash(
        r'C:\Windows\System32\bash.exe',
        pathlib.PureWindowsPath(r'D:\workspace\runs\run-123\artifacts'),
    )
    git_bash_path = task_center._windows_path_for_bash(
        r'C:\Program Files\Git\bin\bash.exe',
        pathlib.PureWindowsPath(r'D:\workspace\runs\run-123\artifacts'),
    )

    assert wsl_path == '/mnt/d/workspace/runs/run-123/artifacts'
    assert git_bash_path == 'D:/workspace/runs/run-123/artifacts'


def test_task_result_payload_keeps_artifact_refs(monkeypatch, tmp_path):
    monkeypatch.setattr(task_center, '_RUN_LOG_ROOT', tmp_path / 'task-logs')
    payload = task_center._task_result_payload('run-123', {
        'stdout': 'ok',
        'stderr': '',
        'exit_code': 0,
        'work_dir': 'pod://demo',
        'output_dir': '/tmp/task-center-runs/run-123',
        'pod_output_dir': '/tmp/task-center-runs/run-123',
        'local_output_dir': 'data/task_runs/run-123/artifacts',
        'artifacts': [{'id': 'abc', 'name': 'report.html'}],
        'artifact_collection_error': '',
    })

    assert payload['artifact_refs'][0]['name'] == 'report.html'
    assert 'pod_output_dir' not in payload
    assert 'local_output_dir' not in payload


def test_local_artifact_index_creates_download_metadata(tmp_path):
    run_id = 'run-local-123'
    artifact_dir = tmp_path / 'artifacts'
    artifact_dir.mkdir()
    report = artifact_dir / 'report.html'
    report.write_text('<h1>ok</h1>', encoding='utf-8')

    artifacts = task_center._index_local_run_artifacts(run_id, artifact_dir)

    assert len(artifacts) == 1
    assert artifacts[0]['name'] == 'report.html'
    assert artifacts[0]['size'] == report.stat().st_size
    assert artifacts[0]['sha256'] == task_center._sha256_file(report)
    assert artifacts[0]['download_url'] == f"/api/tasks/runs/{run_id}/artifacts/{artifacts[0]['id']}/download"
    assert artifacts[0]['content_type'] == 'text/html'


def test_run_artifacts_backfill_persists_result_json(monkeypatch, tmp_path):
    run_id = 'run-backfill-123'
    artifact_dir = tmp_path / run_id / 'artifacts'
    artifact_dir.mkdir(parents=True)
    (artifact_dir / 'report.html').write_text('<h1>ok</h1>', encoding='utf-8')
    updates = []

    class FakeDb:
        def update(self, table, data, where, params):
            updates.append((table, data, where, params))

    monkeypatch.setattr(task_center, '_OUTPUT_ROOT', tmp_path)
    monkeypatch.setattr(task_center, 'db', FakeDb())

    artifacts = task_center._run_artifacts_with_local_backfill({'id': run_id, 'result_json': '{}'}, run_id)

    assert artifacts[0]['name'] == 'report.html'
    assert updates
    table, data, where, params = updates[0]
    assert table == 'task_logs'
    assert where == 'id = ?'
    assert params == (run_id,)
    result = json.loads(data['result_json'])
    assert result['artifact_refs'][0]['name'] == 'report.html'
    assert 'local_output_dir' not in result


def test_task_execution_metadata_uses_execution_type_without_run_type():
    metadata = task_execution_metadata({
        'params_json': json.dumps({'execution_source': 'tool_package', 'tool_package_id': 3}),
    })

    assert metadata['execution_type'] == 'tool_package'
    assert 'run_type' not in metadata


def test_create_run_record_inserts_execution_type_without_run_type(monkeypatch):
    inserts = []

    class FakeDb:
        def insert(self, table, data):
            inserts.append((table, data))

    monkeypatch.setattr(task_center, 'db', FakeDb())

    task_center._create_run_record({
        'id': 7,
        'name': 'demo-tool-task',
        'params_json': json.dumps({
            'execution_source': 'tool_package',
            'tool_package_id': 3,
        }),
    }, user_id=42)

    table, row = inserts[0]
    assert table == 'task_logs'
    assert row['execution_type'] == 'tool_package'
    assert 'run_type' not in row


def test_task_result_payload_spills_full_output_to_contained_atomic_log(monkeypatch, tmp_path):
    run_id = 'run-log-123'
    log_root = tmp_path / 'task-logs'
    monkeypatch.setattr(task_center, '_RUN_LOG_ROOT', log_root)

    payload = task_center._task_result_payload(run_id, {
        'status': 'success',
        'command': 'python script.py',
        'stdout': 'x' * 5000,
        'stderr': 'warning',
        'exit_code': 0,
        'artifacts': [{'id': 'artifact-1', 'name': 'report.html'}],
    })

    assert set(payload) == {'summary', 'exit_code', 'artifact_refs', 'log_ref'}
    assert payload['summary']['status'] == 'success'
    assert payload['summary']['stdout'] == 'x' * 2000
    assert payload['summary']['stdout_truncated'] is True
    assert payload['summary']['stderr'] == 'warning'
    assert payload['artifact_refs'][0]['name'] == 'report.html'
    assert len(json.dumps(payload, ensure_ascii=False).encode('utf-8')) <= MAX_RESULT_JSON_BYTES

    assert payload['log_ref']['path'] == f'{run_id}/execution.log'
    store = RunLogStore(log_root)
    log_path = store.resolve_log_path(payload['log_ref']['path'])
    assert log_path == (log_root / run_id / 'execution.log').resolve()
    log_text = log_path.read_text(encoding='utf-8')
    assert '[command]\npython script.py' in log_text
    assert f'[stdout]\n{"x" * 5000}' in log_text
    assert '[stderr]\nwarning' in log_text
    assert list(log_path.parent.glob('*.tmp')) == []


def test_task_result_payload_rejects_run_id_path_escape(monkeypatch, tmp_path):
    monkeypatch.setattr(task_center, '_RUN_LOG_ROOT', tmp_path / 'task-logs')

    with pytest.raises(ValueError, match='run_id'):
        task_center._task_result_payload('../escape', {
            'status': 'failed',
            'stdout': '',
            'stderr': 'blocked',
            'exit_code': 1,
        })


def test_run_log_store_rejects_symlinked_run_directory_escape(tmp_path):
    log_root = tmp_path / 'task-logs'
    outside = tmp_path / 'outside'
    log_root.mkdir()
    outside.mkdir()
    try:
        (log_root / 'run-link').symlink_to(outside, target_is_directory=True)
    except OSError as exc:
        pytest.skip(f'symlink unavailable: {exc}')

    with pytest.raises(ValueError, match='escape'):
        RunLogStore(log_root).write_execution_log('run-link', stdout='blocked')


def test_run_log_store_reads_bounded_preview_and_rejects_log_path_traversal(tmp_path):
    store = RunLogStore(tmp_path / 'task-logs')
    log_path = store.write_execution_log('run-preview', stdout='z' * 10000)

    preview = store.read_preview(log_path, max_bytes=128)

    assert len(preview['text'].encode('utf-8')) <= 128
    assert preview['truncated'] is True
    with pytest.raises(ValueError, match='log_path'):
        store.read_preview('../outside.log')


def test_run_log_store_serializes_concurrent_appends(tmp_path):
    from concurrent.futures import ThreadPoolExecutor

    store = RunLogStore(tmp_path / 'task-logs')
    store.write_execution_log('run-concurrent', stdout='initial')

    def append(index):
        store.write_execution_log(
            'run-concurrent', stdout=f'entry-{index}', append=True,
        )

    with ThreadPoolExecutor(max_workers=8) as executor:
        list(executor.map(append, range(24)))

    log_text = store.resolve_log_path('run-concurrent/execution.log').read_text(encoding='utf-8')
    assert 'initial' in log_text
    for index in range(24):
        assert f'entry-{index}' in log_text


def test_finish_run_record_updates_only_authoritative_task_log_columns(monkeypatch, tmp_path):
    updates = []

    class FakeConnection:
        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc_value, traceback):
            return False

        def execute(self, sql, params=()):
            if sql == 'BEGIN IMMEDIATE':
                return None
            if sql.startswith('SELECT * FROM task_logs'):
                return SimpleNamespace(fetchone=lambda: {'id': params[0], 'status': 'running'})
            if sql.startswith('UPDATE task_logs SET '):
                assignments = sql.removeprefix('UPDATE task_logs SET ').split(' WHERE id = ?')[0].rstrip(',')
                data = dict(zip(
                    (item.split(' = ', 1)[0].strip() for item in assignments.split(', ')),
                    params[:-1],
                ))
                updates.append(('task_logs', data, 'id = ?', (params[-1],)))
                return None
            raise AssertionError(sql)

    class FakeDb:
        def fetch_one(self, sql, params=()):
            if 'SELECT status' in sql:
                return {'status': 'running'}
            return {'id': params[0], 'status': 'success'}

        def connection(self):
            return FakeConnection()

    monkeypatch.setattr(task_center, 'db', FakeDb())
    monkeypatch.setattr(task_center, '_RUN_LOG_ROOT', tmp_path / 'task-logs')
    monkeypatch.setattr(task_center, '_deliver_task_run_evidence', lambda run_id: None)

    task_center._finish_run_record('run-finish-123', {
        'status': 'success',
        'stdout': 'full stdout',
        'stderr': 'full stderr',
        'exit_code': 0,
        'duration_ms': 15,
        'error_message': '',
        'work_dir': 'pod://demo',
        'artifacts': [],
    })

    assert len(updates) == 1
    table, data, where, params = updates[0]
    assert table == 'task_logs'
    assert where == 'id = ?'
    assert params == ('run-finish-123',)
    assert set(data) == {
        'status', 'exit_code', 'duration_ms', 'result_json',
        'finished_at', 'error_message', 'log_path',
    }
    assert not {'stdout', 'stderr', 'work_dir', 'run_type'} & set(data)
    assert not pathlib.Path(data['log_path']).is_absolute()
    assert RunLogStore(tmp_path / 'task-logs').resolve_log_path(data['log_path']).is_file()


def test_tool_package_revision_ignores_removed_checksum_alias():
    package = {
        'id': 3,
        'name': 'demo-tool',
        'version': '1',
        'tool_type': 'generic',
        'status': 'active',
        'install_path': '/tmp/demo-tool',
        'launch_command': './demo-tool',
        'sha256': '',
        'checksum': 'legacy-checksum-must-not-be-used',
        'artifacts': [{
            'system': 'linux-x64',
            'file_name': 'demo-tool',
            'sha256': '',
            'checksum': 'legacy-artifact-checksum',
        }],
    }

    snapshot = task_center._tool_package_source_snapshot(package)
    revision = task_center._source_revision_semantics('tool_package', package)

    assert snapshot['sha256'] == ''
    assert revision['sha256'] == ''
    assert revision['artifacts'][0]['sha256'] == ''
    assert 'checksum' not in TASK_CENTER


def test_preflight_response_preserves_payload_on_http_error():
    from flask import Flask

    app = Flask(__name__)
    preflight = {
        'can_run': False,
        'status': 'unauthorized',
        'message': 'permission denied',
        'tool_package_id': 12,
        'distribution': {'status': 'missing'},
        'http_status': 403,
    }

    with app.app_context():
        response, status = task_center._preflight_response(preflight)

    payload = response.get_json()
    assert status == 403
    assert payload['error'] == 'permission denied'
    assert payload['preflight']['status'] == 'unauthorized'
    assert payload['preflight']['distribution']['status'] == 'missing'
    assert payload['preflight']['tool_package_id'] == 12
    assert 'http_status' not in payload['preflight']
    assert preflight['http_status'] == 403


def test_pod_artifact_collection_copies_files_to_run_artifact_dir(tmp_path):
    class FakeRunner:
        def exec_pod(self, namespace, pod, container, shell_cmd, timeout=30):
            assert namespace == 'default'
            assert pod == 'demo-pod'
            assert '/tmp/task-center-runs/run-pod-123' in shell_cmd
            return 0, 'report.html\nnested/result.json\n', ''

        def cp_from_pod(self, namespace, pod, container, pod_path, local_path):
            pathlib.Path(local_path).parent.mkdir(parents=True, exist_ok=True)
            pathlib.Path(local_path).write_text(f'copied:{pod_path}', encoding='utf-8')
            return 0, '', ''

    artifacts, error = task_center._collect_pod_run_artifacts(
        'run-pod-123',
        FakeRunner(),
        {'namespace': 'default', 'pod_name': 'demo-pod', 'container': ''},
        '/tmp/task-center-runs/run-pod-123',
        tmp_path / 'artifacts',
    )

    assert error == ''
    assert [item['name'] for item in artifacts] == ['report.html', 'nested/result.json']
    assert artifacts[0]['pod_path'] == '/tmp/task-center-runs/run-pod-123/report.html'
    assert (tmp_path / 'artifacts' / 'nested' / 'result.json').exists()


def test_run_artifact_download_routes_exist_and_validate_local_path():
    assert "@task_bp.route('/runs/<run_id>/artifacts'" in TASK_CENTER
    assert "@task_bp.route('/runs/<run_id>/artifacts/<artifact_id>/download'" in TASK_CENTER
    assert 'def list_run_artifacts(run_id: str):' in TASK_CENTER
    assert 'def download_run_artifact(run_id: str, artifact_id: str):' in TASK_CENTER
    assert 'candidate.relative_to(root)' in TASK_CENTER
    assert 'send_file(' in TASK_CENTER


def test_tool_package_task_selectable_requires_entrypoint_and_artifact_for_regular_user(tmp_path):
    tool_file = tmp_path / 'demo-tool'
    tool_file.write_bytes(b'#!/bin/sh\necho demo\n')

    package = {
        'name': 'demo-tool',
        'launch_command': './demo-tool',
        'install_path': '/tmp/diagnostic-tools/demo-tool',
        'file_path': str(tool_file),
        'artifacts': [],
    }
    assert task_center._tool_package_is_task_selectable(package) is True

    missing_artifact_package = {
        **package,
        'file_path': str(tmp_path / 'missing-tool'),
    }
    assert task_center._tool_package_is_task_selectable(missing_artifact_package) is False
    assert '可分发制品' in task_center._tool_package_task_source_unavailable_reason(missing_artifact_package)
    assert task_center._tool_package_is_task_selectable(
        missing_artifact_package,
        allow_metadata_only=True,
    ) is True

    no_entrypoint_package = {
        **package,
        'launch_command': '',
        'install_path': '',
    }
    assert task_center._tool_package_is_task_selectable(
        no_entrypoint_package,
        allow_metadata_only=True,
    ) is False
    assert 'launch_command 或 install_path' in task_center._tool_package_task_source_unavailable_reason(
        no_entrypoint_package,
        allow_metadata_only=True,
    )

    archive_launch_package = {
        **package,
        'install_path': '/tmp/diagnostic-tools/k8s_scan/k8s_scan-v2.0.3-linux.tar.gz',
        'launch_command': '/tmp/diagnostic-tools/k8s_scan/k8s_scan-v2.0.3-linux.tar.gz',
    }
    assert task_center._tool_package_is_task_selectable(
        archive_launch_package,
        allow_metadata_only=True,
    ) is False
    assert 'launch_command 不能指向压缩包' in task_center._tool_package_task_source_unavailable_reason(
        archive_launch_package,
        allow_metadata_only=True,
    )

    archive_without_entry_package = {
        **package,
        'install_path': '/tmp/diagnostic-tools/k8s_scan/k8s_scan-v2.0.3-linux.tar.gz',
        'launch_command': '',
    }
    assert task_center._tool_package_is_task_selectable(
        archive_without_entry_package,
        allow_metadata_only=True,
    ) is False
    assert '压缩包工具必须配置 launch_command 或 executable_path' in task_center._tool_package_task_source_unavailable_reason(
        archive_without_entry_package,
        allow_metadata_only=True,
    )

    archive_with_executable_package = {
        **archive_without_entry_package,
        'source_manifest': {
            'executable_path': '/tmp/diagnostic-tools/k8s_scan/current/k8s_scan',
        },
    }
    assert task_center._tool_package_is_task_selectable(
        archive_with_executable_package,
        allow_metadata_only=True,
    ) is True


def test_tool_package_task_selectable_accepts_existing_artifact_file(tmp_path):
    tool_file = tmp_path / 'tool-linux-x64'
    tool_file.write_bytes(b'binary')

    package = {
        'name': 'multi-system-tool',
        'launch_command': './tool-linux-x64',
        'install_path': '/tmp/diagnostic-tools/multi-system-tool',
        'file_path': '',
        'artifacts': [
            {'system': 'linux-arm64', 'file_path': ''},
            {'system': 'linux-x64', 'file_path': str(tool_file)},
        ],
    }

    assert task_center._tool_package_is_task_selectable(package) is True


def test_create_definition_passes_tool_params_into_tool_package_script():
    assert 'tool_params = data.get(' in TASK_CENTER
    assert "params_payload.get('tool_params')" in TASK_CENTER
    assert '_build_tool_package_script(package, tool_params)' in TASK_CENTER


def test_tool_package_definition_persists_rendered_tool_command(monkeypatch):
    class FakeUser:
        id = 1
        role = 'admin'
        is_admin = True

    class FakeDb:
        def fetch_one(self, sql, params=()):
            assert 'tool_packages' in sql
            return {
                'id': 12,
                'name': 'k8s_scan',
                'status': 'active',
                'install_path': '/tmp/diagnostic-tools/k8s_scan/k8s_scan-v2.0.3-linux.tar.gz',
                'launch_command': './k8s_scan --namespace ${namespace:-default} --output "${TASK_OUTPUT_DIR}"',
                'source_manifest_json': json.dumps({
                    'extract_dir': '/tmp/diagnostic-tools/k8s_scan/current',
                    'executable_path': '/tmp/diagnostic-tools/k8s_scan/current/k8s_scan',
                }, ensure_ascii=False),
                'artifacts_json': '[]',
                'supported_systems_json': '[]',
                'sha256': 'abc123',
            }

    monkeypatch.setattr(task_center, 'current_user', FakeUser())
    monkeypatch.setattr(task_center, 'db', FakeDb())
    monkeypatch.setattr(
        task_center.AuthorizationService,
        'require_namespace_access',
        lambda user, cluster, namespace: (None, 200),
    )

    payload, error = task_center._build_task_definition_payload({
        'name': 'k8s scan prod',
        'execution_mode': 'pod',
        'execution_source': 'tool_package',
        'tool_package_id': 12,
        'target': {
            'cluster_name': 'prod',
            'namespace': 'default',
            'pod_name': 'order-0',
        },
        'tool_params': {'namespace': 'prod'},
    })

    assert error is None
    params = json.loads(payload['params_json'])
    assert params['rendered_tool_command'] == './k8s_scan --namespace prod --output "${TASK_OUTPUT_DIR}"'
    assert params['source_snapshot']['name'] == 'k8s_scan'


def test_tool_package_definition_merges_schema_defaults_into_tool_params(monkeypatch):
    class FakeUser:
        id = 1
        role = 'admin'
        is_admin = True

    class FakeDb:
        def fetch_one(self, sql, params=()):
            assert 'tool_packages' in sql
            return {
                'id': 12,
                'name': 'k8s_scan',
                'status': 'active',
                'install_path': '/tmp/diagnostic-tools/k8s_scan/k8s_scan-v2.0.3-linux.tar.gz',
                'launch_command': './k8s_scan --namespace ${namespace} --mode ${mode}',
                'source_manifest_json': json.dumps({
                    'extract_dir': '/tmp/diagnostic-tools/k8s_scan/current',
                    'executable_path': '/tmp/diagnostic-tools/k8s_scan/current/k8s_scan',
                    'parameters_schema': {
                        'type': 'object',
                        'required': ['namespace'],
                        'properties': {
                            'namespace': {'type': 'string', 'default': 'default'},
                            'mode': {'type': 'string', 'default': 'quick'},
                        },
                    },
                }, ensure_ascii=False),
                'artifacts_json': '[]',
                'supported_systems_json': '[]',
                'sha256': 'abc123',
            }

    monkeypatch.setattr(task_center, 'current_user', FakeUser())
    monkeypatch.setattr(task_center, 'db', FakeDb())
    monkeypatch.setattr(
        task_center.AuthorizationService,
        'require_namespace_access',
        lambda user, cluster, namespace: (None, 200),
    )

    payload, error = task_center._build_task_definition_payload({
        'name': 'k8s scan default',
        'execution_mode': 'pod',
        'execution_source': 'tool_package',
        'tool_package_id': 12,
        'target': {
            'cluster_name': 'prod',
            'namespace': 'default',
            'pod_name': 'order-0',
        },
    })

    assert error is None
    params = json.loads(payload['params_json'])
    assert params['tool_params'] == {'namespace': 'default', 'mode': 'quick'}
    assert params['rendered_tool_command'] == './k8s_scan --namespace default --mode quick'
    assert 'export TOOL_PARAM_NAMESPACE=default' in payload['script_body']
    assert 'export TOOL_PARAM_MODE=quick' in payload['script_body']


def test_tool_package_schema_required_param_rejects_missing_value():
    schema = {
        'type': 'object',
        'required': ['namespace'],
        'properties': {
            'namespace': {'type': 'string'},
        },
    }

    with pytest.raises(ValueError, match='namespace'):
        task_center._normalize_tool_params_with_schema({}, schema)


def test_task_execution_gateway_maps_tool_package_to_task_log_metadata():
    task = {
        'id': 7,
        'name': 'demo-tool-task',
        'template_id': None,
        'params_json': json.dumps({
            'execution_source': 'tool_package',
            'tool_package_id': 3,
            'capability_id': None,
            'source_snapshot': {
                'source': 'tool_package',
                'id': 3,
                'name': 'demo-tool',
                'version': '1.0.0',
            },
            'rendered_tool_command': './demo-tool --namespace prod',
        }, ensure_ascii=False),
        'script_body': 'echo demo',
    }

    metadata = task_execution_metadata(task)

    assert metadata['execution_source'] == 'tool_package'
    assert metadata['execution_type'] == 'tool_package'
    assert 'run_type' not in metadata
    assert metadata['tool_package_id'] == 3
    assert metadata['source_snapshot']['name'] == 'demo-tool'
    assert metadata['rendered_tool_command'] == './demo-tool --namespace prod'


def test_task_execution_gateway_passes_user_id_to_executor():
    seen = []

    gateway = TaskExecutionGateway(
        create_run_record=lambda task, user_id, execution_mode: 'run-1',
        execute_task=lambda run_id, task, user_id: seen.append(
            (run_id, task['id'], user_id)
        ) or {
            'status': 'success',
            'stdout': '',
            'stderr': '',
            'exit_code': 0,
            'duration_ms': 1,
            'error_message': '',
            'work_dir': '',
        },
        finish_run_record=lambda run_id, result: {'id': run_id, **result},
    )

    result = gateway.execute_definition(
        {'id': 7, 'params_json': json.dumps({'execution_source': 'tool_package'})},
        user_id=42,
        execution_mode='scheduled',
    )

    assert result['id'] == 'run-1'
    assert seen == [('run-1', 7, 42)]


def test_task_execution_gateway_preflights_tool_package_before_creating_run():
    created_runs = []

    def fail_preflight(task, user_id):
        raise ValueError('工具包未就绪')

    gateway = TaskExecutionGateway(
        create_run_record=lambda task, user_id, execution_mode: created_runs.append(task['id']) or 'run-1',
        execute_task=lambda run_id, task, user_id: {
            'status': 'success',
            'stdout': '',
            'stderr': '',
            'exit_code': 0,
            'duration_ms': 1,
            'error_message': '',
            'work_dir': '',
        },
        finish_run_record=lambda run_id, result: {'id': run_id, **result},
        ensure_tool_package_ready=fail_preflight,
    )

    with pytest.raises(ValueError, match='工具包未就绪'):
        gateway.execute_definition(
            {'id': 7, 'params_json': json.dumps({'execution_source': 'tool_package'})},
            user_id=42,
            execution_mode='scheduled',
        )

    assert created_runs == []


def test_task_execution_gateway_contract_is_used_by_task_center_runs():
    assert 'class TaskExecutionGateway' in TASK_EXECUTION_GATEWAY
    assert 'task_execution_metadata' in TASK_EXECUTION_GATEWAY
    assert 'ensure_tool_package_ready' in TASK_EXECUTION_GATEWAY
    assert 'TaskExecutionGateway' in TASK_CENTER
    assert 'def _execution_user(user_id: int,' in TASK_CENTER
    assert 'task: Optional[Dict[str, Any]] = None,' in TASK_CENTER
    assert 'def _preflight_task_definition(task: Dict[str, Any], user_id: int)' in TASK_CENTER
    assert "@task_bp.route('/definitions/preflight'" in TASK_CENTER
    assert 'def preflight_definition_draft():' in TASK_CENTER
    assert "@task_bp.route('/definitions/<int:task_id>/preflight'" in TASK_CENTER
    assert 'def _execute_task(run_id: str, task: Dict[str, Any], user_id: int)' in TASK_CENTER
    assert 'AuthorizationService.require_namespace_access(\n            execution_user' in TASK_CENTER
    assert '_ensure_tool_package_distribution_ready' in TASK_CENTER
    assert 'preflight = _preflight_task_definition(task, user_id)' in TASK_CENTER
    assert 'preflight = _preflight_task_definition(task, current_user.id)' in TASK_CENTER
    assert "preflight.get('message') or '任务预检未通过，不能执行'" in TASK_CENTER
    assert "int(preflight.get('http_status', 409) or 409)" in TASK_CENTER
    assert "reason_code=preflight.get('reason_code')" in TASK_CENTER
    assert "'capability_snapshot_json': _json_dumps(metadata.get('source_snapshot') or {})" in TASK_CENTER
    assert "r.task_id IS NOT NULL" in TASK_CENTER


def test_task_definition_preflight_rejects_registered_source_without_revision_digest():
    preflight = task_center._preflight_task_definition({
        'id': 7,
        'execution_mode': 'pod',
        'params_json': json.dumps({
            'execution_source': 'tool_package',
            'tool_package_id': 3,
        }),
    }, user_id=42)

    assert preflight['can_run'] is False
    assert preflight['reason_code'] == 'source_revision_missing'
    assert preflight['requires_distribution'] is True


def test_task_definition_preflight_rejects_pod_tool_task_without_package_id():
    preflight = task_center._preflight_task_definition({
        'id': 8,
        'execution_mode': 'pod',
        'target_json': '{}',
        'params_json': json.dumps({'execution_source': 'tool_package'}),
    }, user_id=42)

    assert preflight['can_run'] is False
    assert preflight['requires_distribution'] is True
    assert preflight['status'] == 'invalid'


def test_service_target_resolves_ready_pod_from_service_selector():
    class FakeRunner:
        def _run(self, args, timeout=30):
            if 'svc' in args:
                return 0, json.dumps({
                    'spec': {
                        'selector': {
                            'app': 'order',
                        }
                    }
                }), ''
            if 'pods' in args:
                return 0, json.dumps({
                    'items': [
                        {
                            'metadata': {'name': 'order-old', 'creationTimestamp': '2026-01-01T00:00:00Z'},
                            'status': {
                                'phase': 'Running',
                                'conditions': [{'type': 'Ready', 'status': 'False'}],
                            },
                        },
                        {
                            'metadata': {'name': 'order-ready', 'creationTimestamp': '2026-01-02T00:00:00Z'},
                            'status': {
                                'phase': 'Running',
                                'conditions': [{'type': 'Ready', 'status': 'True'}],
                            },
                        },
                    ]
                }), ''
            return 1, '', 'unsupported'

    target = task_center._resolve_service_pod_target({
        'cluster_name': 'prod',
        'namespace': 'order',
        'service_name': 'order-service',
        'pod_name': '',
        'container': 'app',
        'label_selector': '',
    }, FakeRunner())

    assert target['pod_name'] == 'order-ready'
    assert target['service_name'] == 'order-service'
    assert target['label_selector'] == 'app=order'
    assert target['resolved_from_service'] is True


def test_prepare_task_for_execution_records_resolved_service_target(monkeypatch):
    def fake_resolve(target_payload, user_id, task=None):
        assert task is not None
        assert user_id == 42
        target = dict(target_payload)
        target.update({
            'pod_name': 'order-ready',
            'resolved_from_service': True,
            'resolved_service_name': target.get('service_name'),
            'label_selector': 'app=order',
        })
        return target

    monkeypatch.setattr(task_center, '_resolve_pod_target_for_user', fake_resolve)
    original_target = {
        'cluster_name': 'prod',
        'namespace': 'order',
        'service_name': 'order-service',
        'container': 'app',
    }
    task = {
        'id': 9,
        'execution_mode': 'pod',
        'target_json': json.dumps(original_target),
    }

    prepared = task_center._prepare_task_for_execution(task, user_id=42)
    prepared_target = json.loads(prepared['target_json'])

    assert prepared is not task
    assert 'pod_name' not in original_target
    assert prepared_target['pod_name'] == 'order-ready'
    assert prepared_target['service_name'] == 'order-service'
    assert prepared_target['resolved_from_service'] is True


def test_service_scope_re_resolves_current_ready_pod_even_when_old_pod_is_present(monkeypatch):
    monkeypatch.setattr(task_center, '_execution_user', lambda user_id, task=None: SimpleNamespace(id=user_id, is_admin=False))
    monkeypatch.setattr(task_center, '_get_cluster_config', lambda cluster_name, actor, *, target=None, task=None: {
        'kubeconfig': '',
        'context': '',
    })
    monkeypatch.setattr(
        task_center.AuthorizationService,
        'require_namespace_access',
        lambda actor, cluster_name, namespace: (None, 200),
    )

    class FakeRunner:
        def __init__(self, **kwargs):
            pass

    monkeypatch.setattr('backend.KubectlExecutor', FakeRunner)
    monkeypatch.setattr(
        task_center,
        '_resolve_service_pod_target',
        lambda target, runner: {**target, 'pod_name': 'order-current', 'resolved_from_service': True},
    )

    target = task_center._resolve_pod_target_for_user({
        'scope_type': 'service',
        'cluster_name': 'prod',
        'namespace': 'order',
        'service_name': 'order-service',
        'pod_name': 'order-stale',
    }, user_id=7)

    assert target['pod_name'] == 'order-current'
    assert target['resolved_from_service'] is True


def test_diagnosis_connection_selection_honors_container_and_rejects_ambiguity():
    rows = [
        {'id': 'app-conn', 'owner_user_id': 7, 'container_name': 'app', 'status': 'active', 'last_active_at': '2'},
        {'id': 'sidecar-conn', 'owner_user_id': 7, 'container_name': 'sidecar', 'status': 'active', 'last_active_at': '3'},
    ]

    selected = task_center._select_diagnosis_connection(
        rows,
        {'container_name': 'app'},
        user_id=7,
        is_admin=False,
    )
    assert selected['id'] == 'app-conn'

    with pytest.raises(task_center._TaskSourceError, match='多个容器'):
        task_center._select_diagnosis_connection(
            rows,
            {'container_name': ''},
            user_id=7,
            is_admin=False,
        )


def test_diagnosis_capability_revision_changes_with_executable_definition(monkeypatch):
    database = _RevisionDb()
    monkeypatch.setattr(task_center, 'db', database)

    first = _authoritative_revision('diagnosis_capability', 3)
    database.rows['diagnosis_capability']['arthas_command'] = 'thread -n 20'
    second = _authoritative_revision('diagnosis_capability', 3)

    assert first != second


def test_tool_package_task_requires_distribution_before_pod_execution():
    assert 'FROM tool_package_distributions' in TASK_CENTER
    assert "status = 'success'" in TASK_CENTER
    assert '工具包尚未分发到目标 Pod' in TASK_CENTER
    assert 'sha256 不一致' in TASK_CENTER
    assert "@task_bp.route('/tool-packages/<int:package_id>/distribution-status'" in TASK_CENTER
    assert '_tool_package_distribution_status(' in TASK_CENTER
    assert '_latest_tool_package_distribution(' in TASK_CENTER
    assert '_resolve_service_pod_target(' in TASK_CENTER
    assert '_prepare_task_for_execution(task, user_id)' in TASK_CENTER


@pytest.mark.parametrize("actual", ["a" * 64, "b" * 64, ""])
def test_execution_checks_live_pod_digest_before_run(monkeypatch, actual):
    expected = "a" * 64
    preflight = dict(can_run=True, tool_package_id=3, install_path="/tmp/bin",
                     target=dict(cluster_name="c", namespace="ns", pod_name="p"),
                     distribution=dict(expected_sha256=expected, distribution=dict(artifact_id=0)))
    monkeypatch.setattr(task_center, "_preflight_task_definition", lambda *args: preflight)

    def inspect(*args, **kw):
        assert args == (3, 0, "c", "ns", "p", "", "/tmp/bin", expected)
        assert kw["verify_live"] is True
        return {"status": "distributed", "pod_sha256": actual}

    monkeypatch.setattr(task_center.tool_distribution_gateway, "inspect", inspect)
    if actual == expected:
        task_center._ensure_tool_package_distribution_ready({}, 7)
    else:
        with pytest.raises(ValueError, match="SHA256"):
            task_center._ensure_tool_package_distribution_ready({}, 7)


def test_tool_package_distribution_status_reports_ready(monkeypatch):
    class FakeDb:
        def fetch_one(self, sql, params=()):
            assert 'tool_package_distributions' in sql
            return {
                'id': 99,
                'package_id': 3,
                'local_sha256': 'abc123',
                'pod_sha256': 'abc123',
                'status': 'success',
            }

    monkeypatch.setattr(task_center, 'db', FakeDb())

    status = task_center._tool_package_distribution_status(
        {'id': 3, 'name': 'demo-tool', 'install_path': '/tmp/tools/demo', 'sha256': 'abc123'},
        {'cluster_name': 'prod', 'namespace': 'default', 'pod_name': 'demo-pod', 'container': ''},
    )

    assert status['distributed'] is True
    assert status['status'] == 'ready'
    assert status['sha256_match'] is True
    assert status['distribution']['id'] == 99


def test_tool_package_distribution_status_reports_sha_mismatch(monkeypatch):
    class FakeDb:
        def fetch_one(self, sql, params=()):
            return {
                'id': 100,
                'package_id': 3,
                'local_sha256': 'old-sha',
                'pod_sha256': 'old-sha',
                'status': 'success',
            }

    monkeypatch.setattr(task_center, 'db', FakeDb())

    status = task_center._tool_package_distribution_status(
        {'id': 3, 'name': 'demo-tool', 'install_path': '/tmp/tools/demo', 'sha256': 'new-sha'},
        {'cluster_name': 'prod', 'namespace': 'default', 'pod_name': 'demo-pod', 'container': 'app'},
    )

    assert status['distributed'] is True
    assert status['status'] == 'sha256_mismatch'
    assert status['sha256_match'] is False
    assert status['target_text'] == 'prod/default/demo-pod/app'


def test_due_schedule_executes_task_definition_as_scheduled(monkeypatch):
    class FakeDb:
        def __init__(self):
            self.updates = []

        def fetch_all(self, sql, params=()):
            assert 'task_schedules' in sql
            return [{
                'id': 11,
                'task_id': 7,
                'user_id': 3,
                'interval_seconds': 60,
            }]

        def fetch_one(self, sql, params=()):
            assert 'task_definitions' in sql
            return {
                'id': 7,
                'name': 'tool task',
                'created_by': 3,
                'status': 'active',
                'execution_mode': 'pod',
                'params_json': json.dumps({'execution_source': 'tool_package', 'tool_package_id': 2}),
            }

        def update(self, table, updates, where, params=()):
            self.updates.append((table, updates, where, params))

    fake_db = FakeDb()
    calls = []

    def fake_execute(task, user_id, execution_mode='manual'):
        calls.append((task['id'], user_id, execution_mode))
        return {'id': 'run-1', 'status': 'success'}

    monkeypatch.setattr(task_center, 'db', fake_db)
    monkeypatch.setattr(task_center, '_prepare_task_for_execution', lambda task, user_id: task)
    monkeypatch.setattr(task_center, '_preflight_task_definition', lambda task, user_id: {'can_run': True})
    monkeypatch.setattr(task_center, '_execute_task_definition', fake_execute)
    monkeypatch.setattr(task_center, '_compute_next_run_at', lambda interval: '2099-01-01 00:00:00')

    fired = task_center._run_due_schedules_once()

    assert fired == 1
    assert calls == [(7, 3, 'scheduled')]
    assert fake_db.updates[0][0] == 'task_schedules'
    assert fake_db.updates[0][1]['next_run_at'] == '2099-01-01 00:00:00'


def test_due_schedule_failure_writes_failed_task_log(monkeypatch):
    class FakeDb:
        def fetch_all(self, sql, params=()):
            return [{
                'id': 12,
                'task_id': 8,
                'user_id': 4,
                'interval_seconds': 120,
            }]

        def fetch_one(self, sql, params=()):
            return {
                'id': 8,
                'name': 'bad task',
                'created_by': 4,
                'status': 'active',
                'execution_mode': 'pod',
                'params_json': json.dumps({'execution_source': 'diagnosis_capability', 'capability_id': 3}),
            }

        def update(self, table, updates, where, params=()):
            pass

    failed_logs = []

    def fake_execute(task, user_id, execution_mode='manual'):
        raise RuntimeError('boom')

    def fake_failed_log(task_id, user_id, execution_mode, error_message):
        failed_logs.append((task_id, user_id, execution_mode, error_message))
        return 'failed-run'

    monkeypatch.setattr(task_center, 'db', FakeDb())
    monkeypatch.setattr(task_center, '_prepare_task_for_execution', lambda task, user_id: task)
    monkeypatch.setattr(task_center, '_preflight_task_definition', lambda task, user_id: {'can_run': True})
    monkeypatch.setattr(task_center, '_execute_task_definition', fake_execute)
    monkeypatch.setattr(task_center, '_create_failed_task_log', fake_failed_log)
    monkeypatch.setattr(task_center, '_compute_next_run_at', lambda interval: '2099-01-01 00:00:00')

    fired = task_center._run_due_schedules_once()

    assert fired == 1
    assert failed_logs == [(8, 4, 'scheduled', 'boom')]


def test_due_schedule_preflight_failure_skips_run_without_failed_log(monkeypatch):
    class FakeDb:
        def __init__(self):
            self.updates = []

        def fetch_all(self, sql, params=()):
            return [{
                'id': 13,
                'task_id': 9,
                'user_id': 5,
                'interval_seconds': 300,
            }]

        def fetch_one(self, sql, params=()):
            return {
                'id': 9,
                'name': 'k8s scan',
                'created_by': 5,
                'status': 'active',
                'execution_mode': 'pod',
                'params_json': json.dumps({'execution_source': 'tool_package', 'tool_package_id': 2}),
            }

        def update(self, table, updates, where, params=()):
            self.updates.append((table, updates, where, params))

    fake_db = FakeDb()
    executed = []
    failed_logs = []

    monkeypatch.setattr(task_center, 'db', fake_db)
    monkeypatch.setattr(task_center, '_prepare_task_for_execution', lambda task, user_id: task)
    monkeypatch.setattr(
        task_center,
        '_preflight_task_definition',
        lambda task, user_id: {'can_run': False, 'status': 'missing', 'message': '工具包未分发'},
    )
    monkeypatch.setattr(
        task_center,
        '_execute_task_definition',
        lambda task, user_id, execution_mode='manual': executed.append(task['id']),
    )
    monkeypatch.setattr(task_center, '_create_failed_task_log', lambda *args: failed_logs.append(args))
    monkeypatch.setattr(task_center, '_compute_next_run_at', lambda interval: '2099-01-01 00:00:00')

    fired = task_center._run_due_schedules_once()

    assert fired == 1
    assert executed == []
    assert failed_logs == []
    assert fake_db.updates[0][1]['next_run_at'] == '2099-01-01 00:00:00'


def test_run_logs_reuses_row_to_run_for_source_snapshot():
    assert "def get_run_logs(run_id: str):" in TASK_CENTER
    assert "_row_to_run(row, include_logs=True)" in TASK_CENTER
    assert "item['error'] = item.get('error_message')" in TASK_CENTER


def test_row_to_run_exposes_tool_source_ids_and_params_for_detail_loop():
    run = task_center._row_to_run({
        'id': 'run-1',
        'task_id': 7,
        'execution_type': 'tool_package',
        'params_json': json.dumps({
            'execution_source': 'tool_package',
            'tool_package_id': 12,
            'tool_params': {'namespace': 'prod'},
            'rendered_tool_command': './k8s_scan --namespace prod --output "${TASK_OUTPUT_DIR}"',
            'source_snapshot': {'name': 'k8s_scan', 'launch_command': './k8s_scan --namespace ${namespace:-default}'},
        }, ensure_ascii=False),
        'target_json': '{}',
        'result_json': '{}',
        'connection_snapshot_json': '{}',
        'capability_snapshot_json': '{}',
    })

    assert run['execution_source'] == 'tool_package'
    assert run['tool_package_id'] == 12
    assert run['tool_params'] == {'namespace': 'prod'}
    assert run['rendered_tool_command'] == './k8s_scan --namespace prod --output "${TASK_OUTPUT_DIR}"'
    assert run['source_snapshot']['name'] == 'k8s_scan'


def test_success_run_can_be_promoted_to_case_without_new_memory_table():
    assert "@task_bp.route('/runs/<run_id>/promote-case'" in TASK_CENTER
    assert "def promote_run_case(run_id: str):" in TASK_CENTER
    assert "run.get('status') != 'success'" in TASK_CENTER
    assert "'diagnosis_cases'" in TASK_CENTER
    assert "'case_matches'" in TASK_CENTER
    assert "'execution_id': run_id" in TASK_CENTER
    assert "'evidence_run_ids_json'" in TASK_CENTER
    assert "data/memory/services" in TASK_CENTER
    assert "CANDIDATES.md" in TASK_CENTER
    assert "service_memory_items" not in TASK_CENTER
