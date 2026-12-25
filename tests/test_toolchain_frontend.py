import pathlib

ROOT = pathlib.Path(__file__).resolve().parents[1]
INDEX = (ROOT / 'static' / 'index.html').read_text(encoding='utf-8')
TASKS = (ROOT / 'static' / 'tasks.html').read_text(encoding='utf-8')
APP_UI = (ROOT / 'static' / 'js' / 'app-ui.js').read_text(encoding='utf-8')
APP_CSS = (ROOT / 'static' / 'css' / 'app.css').read_text(encoding='utf-8')
TOOLBOX_JS = (ROOT / 'static' / 'js' / 'components' / 'toolbox.js').read_text(encoding='utf-8')
DIAGNOSIS_JS = (ROOT / 'static' / 'js' / 'components' / 'diagnosis.js').read_text(encoding='utf-8')


def test_toolchain_page_has_upload_and_package_list_ui():
    assert 'toolchain-page' in TASKS
    assert 'toolPackageFile' in TASKS
    assert 'toolPackageList' in TASKS
    assert 'uploadToolPackageFromForm()' in TASKS
    assert 'distributeToolPackage' in TASKS


def test_toolchain_frontend_exports_inline_handlers():
    for name in (
        'loadToolchainCenter',
        'uploadToolPackageFromForm',
        'distributeToolPackage',
        'verifyToolPackage',
        'deleteToolPackage',
    ):
        assert f'window.{name} = {name};' in APP_UI


def test_task_template_options_show_tool_package_name():
    assert 'tool_package_name' in APP_UI
    assert 'toolPackageName' in APP_UI


def test_toolchain_upload_button_targets_real_file_input_and_uses_safe_multipart_helper():
    assert 'document.getElementById(\'toolPackageFile\')?.click()' in TASKS
    assert 'safeUploadToolPackage' in APP_UI
    assert 'credentials: \'include\'' in APP_UI
    assert 'if (r.status === 401)' in APP_UI


def test_toolchain_inputs_use_dark_upload_styles():
    assert 'class="inp toolchain-file-input" type="file"' in TASKS
    assert '.inp,' in (ROOT / 'static' / 'css' / 'app.css').read_text(encoding='utf-8')
    assert '.toolchain-file-input' in (ROOT / 'static' / 'css' / 'app.css').read_text(encoding='utf-8')
    assert 'color:var(--tx)' in (ROOT / 'static' / 'css' / 'app.css').read_text(encoding='utf-8')


def test_toolchain_exposes_source_upload_handlers():
    for name in ('uploadArthasSourceFromForm', 'renderToolQuickPlans'):
        assert f'window.{name} = {name};' in APP_UI
    assert 'arthasSourceFile' in TASKS
    assert 'toolQuickPlanList' in TASKS


def test_user_case_capability_frontend_panel_exists():
    assert 'arthasUserCaseList' in TASKS
    assert 'renderArthasUserCaseCapabilities' in APP_UI
    assert 'CPU 高负载一键诊断' in APP_UI
    assert 'Spectre 热替换工作台' in APP_UI
    assert 'window.renderArthasUserCaseCapabilities = renderArthasUserCaseCapabilities;' in APP_UI


def test_toolchain_ops_tech_theme_tokens_exist():
    assert '--ops-cyan' in APP_CSS
    assert '--ops-green' in APP_CSS
    assert '--ops-grid' in APP_CSS
    assert 'opsScan' in APP_CSS
    assert '.toolchain-page::before' in APP_CSS
    assert '.toolchain-package-item::before' in APP_CSS


def test_toolbox_status_overview_and_search_feedback_exist():
    for snippet in (
        'toolbox-hero-metrics',
        'tbMetricActive',
        'tbMetricPending',
        'tbMetricScript',
        'toolbox-result-hint',
        'toolbox-search-clear',
    ):
        assert snippet in INDEX

    for snippet in (
        'updateToolboxMetrics',
        'updateSearchFeedback',
        'toolboxClearSearch',
        'data-tool-status',
    ):
        assert snippet in TOOLBOX_JS


def test_toolbox_polished_state_styles_exist():
    for snippet in (
        '.toolbox-empty-state',
        '.toolbox-readiness-pill',
        '.toolbox-metric-chip',
        '.toolbox-search-clear.show',
        '.toolbox-card.is-ready',
        '.toolbox-card.is-needs-upload',
    ):
        assert snippet in APP_CSS


def test_toolbox_uses_authoritative_script_templates_only():
    assert "safeGet('/tasks/script-templates'," in TOOLBOX_JS
    assert "view: 'canonical'" in TOOLBOX_JS
    assert "safePost('/tasks/script-templates'" in TOOLBOX_JS
    assert "safePut(`/tasks/script-templates/${templateId}`" in TOOLBOX_JS
    assert "safeDelete(`/tasks/script-templates/${id}`" in TOOLBOX_JS
    assert '脚本模板' in INDEX

    for legacy_snippet in (
        '/tasks/script-tools',
        'loadScriptTools',
        'toolboxCreateScript',
        'toolboxDeleteScript',
        'openEditScriptModal',
        'saveScriptTool',
    ):
        assert legacy_snippet not in TOOLBOX_JS


def test_toolbox_removes_quick_action_and_legacy_distribution_ui():
    assert "safeGet(`/tasks/tool-packages/distributions?" in TOOLBOX_JS
    assert "safeGet('/tasks/capabilities'" in DIAGNOSIS_JS

    for legacy_snippet in (
        '/tasks/quick-actions',
        'loadQuickActions',
        'renderQuickActionCards',
        'toolboxCreateQuick',
        '/tasks/distributions/retry',
        '/tasks/distributions/batch-retry',
        'retryDist',
        'openRetryModal',
        'openBatchRetryModal',
        'executeBatchRetry',
    ):
        assert legacy_snippet not in TOOLBOX_JS
