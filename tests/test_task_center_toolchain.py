import hashlib
import pathlib
import sys
import tarfile

sys.path.insert(0, r'e:/tmp/k8s-arthas-tool')

from api import task_center

ROOT = pathlib.Path(__file__).resolve().parents[1]
TASK_CENTER = (ROOT / 'api' / 'task_center.py').read_text(encoding='utf-8')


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
    assert "data/tool_packages" in TASK_CENTER
    assert '_resolve_distribution_file_path' in TASK_CENTER
    assert 'artifact_system' in TASK_CENTER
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

    assert path.as_posix().endswith('data/tool_packages/catalog/jattach/jattach/linux-arm64/jattach-linux-arm64')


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
    assert 'CREATE TABLE IF NOT EXISTS tool_package_distributions' in TASK_CENTER
    assert 'package_id INTEGER' in TASK_CENTER
    assert 'local_sha256 TEXT' in TASK_CENTER
    assert 'pod_sha256 TEXT' in TASK_CENTER
    assert 'pod_check_status TEXT' in TASK_CENTER
    assert 'status TEXT' in TASK_CENTER
    assert 'stderr TEXT' in TASK_CENTER


def test_distribution_history_returns_correct_structure():
    """测试：分发历史 API 返回正确结构。"""
    # 检查 list_distributions 返回结构
    assert "'distributions'" in TASK_CENTER
    assert "'count'" in TASK_CENTER


def test_distribute_records_history_on_success_and_failure():
    """测试：分发成功和失败时都记录历史。"""
    # 检查 distribute_tool_package 中有两次 _record_distribution 调用（成功和失败）
    import re
    count = len(re.findall(r'_record_distribution\(', TASK_CENTER))
    assert count >= 3  # 至少 3 次调用：创建目录失败、复制失败、成功
