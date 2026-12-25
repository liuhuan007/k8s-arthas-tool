from pathlib import Path
import re
import shutil
import subprocess


STATIC_DIR = Path(__file__).resolve().parents[1] / 'static'
THEME_PAGES = [
    'index.html', 'tasks.html', 'diagnosis-center.html', 'connection-detail.html',
    'alerts.html', 'audit-logs.html', 'cluster-management.html',
    'skill-management.html', 'user-management.html', 'connections.html',
    'diagnose.html', 'filebrowser.html', 'history.html', 'monitor.html',
    'profiler.html', 'terminal.html', 'workspace.html', 'arthas-console.html',
]


def test_every_application_page_restores_theme_before_styles():
    for name in THEME_PAGES:
        content = (STATIC_DIR / name).read_text(encoding='utf-8')
        assert 'js/theme-init.js' in content, name
        assert content.index('js/theme-init.js') < content.index('css/app.css'), name


def test_every_application_page_synchronizes_theme_changes():
    for name in THEME_PAGES:
        content = (STATIC_DIR / name).read_text(encoding='utf-8')
        assert 'js/theme-switcher.js' in content, name


def test_scheduler_uses_shared_semantic_colors():
    content = (STATIC_DIR / 'css/components/scheduler.css').read_text(encoding='utf-8')
    for legacy_color in ('#007AFF', '#4DA3FF', '#34C759', '#FF453A', '#FF9500'):
        assert legacy_color not in content
    assert 'rgba(8,12,20' not in content
    assert 'rgba(15,23,42' not in content
    assert 'var(--sc-success)' in content


def test_diagnosis_center_does_not_hardcode_dark_agent_surfaces():
    content = (STATIC_DIR / 'diagnosis-center.html').read_text(encoding='utf-8')
    for legacy_color in ('rgba(15,23,42', 'rgba(2,6,23', '#bae6fd', '#86efac', '#dbeafe'):
        assert legacy_color not in content
    assert 'var(--dc-agent-panel)' in content


def test_diagnosis_session_surfaces_use_theme_tokens():
    content = (STATIC_DIR / 'css/components/diagnosis.css').read_text(encoding='utf-8')
    sessions = content.split('.diagnosis-agent-sessions {', 1)[1].split('}', 1)[0]
    assert 'rgba(4, 19, 37' not in sessions
    assert not re.search(r'rgba?\(\s*\d', sessions), 'session sidebar must not hard-code a dark surface'
    background = re.search(r'background:\s*([^;]+);', sessions).group(1)
    assert 'var(--diagnosis-agent-panel' in background, background


def test_diagnosis_states_use_readable_theme_aware_surfaces():
    content = (STATIC_DIR / 'css/components/diagnosis.css').read_text(encoding='utf-8')
    error = content.split('.diagnosis-agent-correlation-error {', 1)[1].split('}', 1)[0]
    assert 'rgba(127, 29, 29' not in error
    assert 'background: var(--err-soft)' in error
    rules = re.findall(r'([^{}]+)\{([^}]*)\}', content)
    for overlay in ('#diagLoadingOverlay', '.capability-modal-overlay', '.execution-modal-overlay'):
        overlay_rules = [rule for selectors, rule in rules if overlay in selectors]
        assert overlay_rules, overlay
        assert any('background: var(--scrim)' in rule for rule in overlay_rules), overlay
    indicator = content.split('.execution-indicator {', 1)[1].split('}', 1)[0]
    assert 'color: var(--a)' in indicator
    assert '#3b82f6' not in indicator


def test_legacy_compatibility_surfaces_use_theme_tokens():
    content = (STATIC_DIR / 'css/app.css').read_text(encoding='utf-8')
    compat = content.split('.legacy-compat-shell{', 1)[1].split('.ws-mounted-panel', 1)[0]
    for legacy_color in ('rgba(11,31,56', 'rgba(6,20,38', 'rgba(18,28,44', 'rgba(8,12,20'):
        assert legacy_color not in compat
    assert 'var(--panel-bg)' in compat
    assert 'var(--card-bg)' in compat


def test_dynamic_components_only_reference_defined_theme_tokens():
    sources = {
        'static/js/app-ui.js': ('--bg-2', '--br', '--tx-2', '--bg-3', '--red'),
        'static/css/app.css': ('--green', '--red'),
        'static/js/components/diagnosis.js': ('--text-primary', '--text-secondary'),
        'static/js/components/toolbox.js': ('--border-color',),
        'static/js/components/parameter-form.js': ('--text-secondary',),
        'static/js/components/two-step-connection.js': ('--green', '--red'),
        'static/index.html': ('--text-primary',),
        'static/tasks.html': ('--border-color',),
    }
    for path, tokens in sources.items():
        content = (Path(__file__).resolve().parents[1] / path).read_text(encoding='utf-8')
        for token in tokens:
            assert f'var({token})' not in content, f'{path}: {token}'


def test_page_shell_pages_load_diagnosis_component_styles():
    for name in ('index.html', 'tasks.html', 'connection-detail.html'):
        content = (STATIC_DIR / name).read_text(encoding='utf-8')
        assert 'js/components/page-shell.js' in content, name
        assert 'css/components/diagnosis.css' in content, name


def test_page_shell_initializes_when_lazy_loaded_after_dom_content_loaded():
    content = (STATIC_DIR / 'js/components/page-shell.js').read_text(encoding='utf-8')
    assert "document.readyState === 'loading'" in content
    assert 'initPageShell();' in content


def test_diagnosis_center_return_button_has_themed_surface():
    content = (STATIC_DIR / 'diagnosis-center.html').read_text(encoding='utf-8')
    button = content.split('.dc-tab {', 1)[1].split('}', 1)[0]
    assert 'var(--bg2)' in button
    assert 'var(--tx2)' in button
    assert 'var(--hover-bg)' in content


def test_shared_tokens_define_overlay_and_accessible_foregrounds():
    content = (STATIC_DIR / 'css/app.css').read_text(encoding='utf-8')
    for token in ('--scrim', '--on-accent', '--on-status', '--ok-soft', '--err-soft', '--warn-soft'):
        assert content.count(f'{token}:') >= 2, token


def test_connection_pool_expanded_surface_is_themed():
    content = (STATIC_DIR / 'css/app.css').read_text(encoding='utf-8')
    detail = content.split('.pool-card-detail {', 1)[1].split('}', 1)[0]
    assert 'var(--bg2)' in detail
    assert 'rgba(0,0,0' not in detail


def test_connection_health_and_confirmation_use_semantic_colors():
    health = (STATIC_DIR / 'js/app-ui.js').read_text(encoding='utf-8').split('// 健康状态图标与样式', 1)[1].split('html += `', 1)[0]
    assert '#f59e0b' not in health
    for token in ('var(--ok)', 'var(--warn)', 'var(--err)'):
        assert token in health
    confirmation = (STATIC_DIR / 'js/components/connection-pool.js').read_text(encoding='utf-8').split('function showConfirm(', 1)[1].split('return {', 1)[0]
    assert 'background:var(--scrim)' in confirmation
    assert 'background:var(--err);color:var(--on-status)' in confirmation
    assert 'rgba(0,0,0' not in confirmation


def test_theme_bridge_preserves_component_status_semantics():
    content = (STATIC_DIR / 'css/ops-theme-bridge.css').read_text(encoding='utf-8')
    assert not re.search(r'\.badge,\.status,\.pill,\.tag\s*\{', content)


def test_theme_switcher_synchronizes_dynamically_inserted_frames():
    content = (STATIC_DIR / 'js/theme-switcher.js').read_text(encoding='utf-8')
    assert 'MutationObserver' in content
    assert "type: 'ops-ui-theme'" in content
    assert "document.addEventListener('load'" in content
    assert 'event.target instanceof HTMLIFrameElement' in content
    assert 'new URL(frame.src || window.location.href, window.location.href)' in content
    assert 'target.origin' in content
    assert 'syncFrame,' in content


def test_batch_dashboard_uses_readable_semantic_surfaces():
    content = (STATIC_DIR / 'js/components/batch-dashboard.js').read_text(encoding='utf-8')
    assert '.bd-tab.on{background:var(--a);border-color:var(--a);color:var(--on-accent)' in content
    assert '.bd-table tr:hover td{background:var(--hover-bg)}' in content
    assert '<code style="color:var(--a2)">batch-result-badge</code>' in content
    for surface in ('--ok-soft', '--warn-soft', '--err-soft', '--soft-bg'):
        assert surface in content


def test_diagnosis_result_states_use_theme_tokens_and_readable_danger_text():
    content = (STATIC_DIR / 'css/app.css').read_text(encoding='utf-8')
    danger = content.split('.diag-tag.danger{', 1)[1].split('}', 1)[0]
    blocked = content.split('.diag-thread-state.BLOCKED{', 1)[1].split('}', 1)[0]
    assert 'background:var(--err-soft)' in danger
    assert 'color:color-mix(in srgb,var(--a5) 90%,var(--tx))' in danger
    assert 'background:var(--err-soft)' in blocked
    assert 'color:color-mix(in srgb,var(--a5) 90%,var(--tx))' in blocked
    for token in ('--warn-soft', '--ok-soft', '--hover-bg'):
        assert f'var({token})' in content
    assert '.diag-metric-row{display:flex;justify-content:space-between;padding:5px 0;border-bottom:1px solid var(--ln)' in content


def test_agent_selected_hover_and_progress_states_use_semantic_surfaces():
    content = (STATIC_DIR / 'css/components/diagnosis.css').read_text(encoding='utf-8')
    tab = content.split('.diagnosis-agent-tab[aria-selected="true"]', 1)[1].split('}', 1)[0]
    assert 'background: var(--soft-bg)' in tab
    assert 'color: var(--diagnosis-agent-accent-soft)' in tab
    evidence = content.split('.diagnosis-agent-evidence-card[aria-selected="true"]', 1)[1].split('}', 1)[0]
    assert 'background: var(--soft-bg)' in evidence
    hover = content.split('.diagnosis-agent-entry:hover,', 1)[1].split('}', 1)[0]
    assert 'background: var(--hover-bg)' in hover
    assert 'border-color: var(--diagnosis-agent-accent' in hover
    mobile = content.split('.diagnosis-agent-mobile-stage-button[aria-pressed="true"]', 1)[1].split('}', 1)[0]
    assert 'background: var(--soft-bg)' in mobile
    for state, surface in (('running', '--soft-bg'), ('success', '--ok-soft'), ('failed', '--err-soft')):
        rule = content.split(f'.progress-step.step-{state} {{', 1)[1].split('}', 1)[0]
        assert f'background: var({surface})' in rule


def test_scheduler_and_hotfix_surfaces_use_shared_effect_tokens():
    scheduler = (STATIC_DIR / 'css/components/scheduler.css').read_text(encoding='utf-8')
    assert scheduler.count('box-shadow: var(--shadow);') == 3
    assert 'rgba(0,0,0' not in scheduler
    app = (STATIC_DIR / 'css/app.css').read_text(encoding='utf-8')
    scrollbar = app.split('#panel-hotfix.panel.on::-webkit-scrollbar-track', 1)[1].split('}', 1)[0]
    assert 'background: var(--bg3)' in scrollbar
    assert '.ptbl tr:hover td{background:var(--hover-bg)}' in app


def test_arthas_log_modal_renders_untrusted_content_as_text():
    content = (STATIC_DIR / 'js/app-ui.js').read_text(encoding='utf-8')
    modal = content.split('function showArthasLogModal', 1)[1].split('function ', 1)[0]
    assert 'background: var(--scrim)' in modal
    assert 'box-shadow:var(--shadow)' in modal or 'box-shadow: var(--shadow)' in modal
    assert "content.querySelector('pre').textContent = logContent" in modal
    assert '${logContent}' not in modal


def test_shared_theme_tokens_stay_consistent_across_stylesheets():
    app = (STATIC_DIR / 'css/app.css').read_text(encoding='utf-8')
    bridge = (STATIC_DIR / 'css/ops-theme-bridge.css').read_text(encoding='utf-8')
    for token in ('--on-status', '--ease'):
        assert app.count(f'{token}:') >= 1, token
        assert bridge.count(f'{token}:') >= 1, token
    assert '--err-soft:#fff7f7' in app
    assert '--err-soft:#fff7f7' in bridge


def test_remaining_production_surfaces_have_devops_overrides():
    content = (STATIC_DIR / 'css/app.css').read_text(encoding='utf-8')
    selectors = (
        '.conn-list-main', '.task-card', '.task-item', '.toolchain-page',
        '.sh-row.sh-row-active', '.sh-row.sh-row-failed',
        '.sh-row.sh-row-selected', '.sh-row.sh-row-focused',
        '.add-conn-view', '.add-conn-preview-body',
    )
    for selector in selectors:
        assert f'html[data-ops-theme="devops"] {selector}' in content, selector
    assert '.mobile-nav-backdrop{position:fixed;inset:48px 0 0;z-index:8999;background:var(--scrim)' in content
    assert 'html[data-ops-theme="devops"] .add-conn-preview-body{background:var(--bg2);border-color:var(--ln);color:var(--tx2)}' in content


def test_accent_foregrounds_use_theme_aware_tokens():
    for name in ('index.html', 'diagnosis-center.html'):
        content = (STATIC_DIR / name).read_text(encoding='utf-8')
        for selector in ('.dc-chat-send-btn {', '.dc-chat-msg.user .dc-chat-bubble {'):
            rule = content.split(selector, 1)[1].split('}', 1)[0]
            assert 'color: var(--on-accent)' in rule, (name, selector)
    content = (STATIC_DIR / 'js/app-ui.js').read_text(encoding='utf-8')
    confirmation = content.split('id="pidConfirmBtn"', 1)[1].split('</button>', 1)[0]
    assert 'color:var(--on-accent)' in confirmation


def test_production_styles_do_not_reference_undefined_custom_properties():
    sources = [
        path for path in STATIC_DIR.rglob('*')
        if path.suffix in ('.css', '.js', '.html')
        and 'demo' not in path.parts
        and path.name not in ('login.html', 'demo.html')
    ]
    content = '\n'.join(path.read_text(encoding='utf-8') for path in sources)
    defined = set(re.findall(r'(--[A-Za-z0-9_-]+)\s*:', content))
    referenced = set(re.findall(r'var\(\s*(--[A-Za-z0-9_-]+)', content))
    assert referenced - defined == set()


def test_devops_text_and_accent_tokens_stay_synchronized():
    app = (STATIC_DIR / 'css/app.css').read_text(encoding='utf-8')
    bridge = (STATIC_DIR / 'css/ops-theme-bridge.css').read_text(encoding='utf-8')
    for token, value in (
        ('--tx2', '#42546a'),
        ('--tx3', '#52657c'),
        ('--a2', '#1d4ed8'),
        ('--a3', '#15803d'),
        ('--a6', '#b45309'),
        ('--ok', '#15803d'),
        ('--warn', '#b45309'),
    ):
        declaration = f'{token}:{value}'
        assert declaration in app, declaration
        assert declaration in bridge, declaration
    assert '--tx3:#82a5c0' in app
    assert '--tx3:#82a5c0' in bridge


def test_scheduler_tokens_cover_body_level_overlays_and_active_states():
    content = (STATIC_DIR / 'css/components/scheduler.css').read_text(encoding='utf-8')
    assert content.startswith('/* ═══ Scheduler 模块样式 — UI/UX Pro Max 优化 ═══ */\n:root {')
    for selector in ('.sc-option-btn.active {', '.sc-cron-tag.active {'):
        rule = content.split(selector, 1)[1].split('}', 1)[0]
        assert 'color: var(--a2)' in rule, selector
        assert 'color: #fff' not in rule, selector
    for selector in ('.sc-empty-action {', '.sc-btn-new {', '.sc-btn-next {'):
        rule = content.split(selector, 1)[1].split('}', 1)[0]
        assert 'color: var(--on-accent)' in rule, selector
    for token in ('--sc-success-soft:var(--ok-soft)', '--sc-warning-soft:var(--warn-soft)', '--sc-danger-soft:var(--err-soft)'):
        assert token in content, token


def test_devops_sidebar_rules_preserve_primary_cta_surface():
    content = (STATIC_DIR / 'css/app.css').read_text(encoding='utf-8')
    primary = content.split('.side-nav-item.primary{', 1)[1].split('}', 1)[0]
    assert 'color:var(--on-accent)' in primary
    assert 'linear-gradient(135deg,var(--a),var(--a2))' in primary
    assert '#4DA3FF' not in primary
    icon = content.split('.side-nav-item.primary > span:first-child{', 1)[1].split('}', 1)[0]
    assert 'background:transparent' in icon
    assert 'color:var(--on-accent)' in icon
    for selector in (
        'html[data-ops-theme="devops"] .side-nav-item:not(.primary){',
        'html[data-ops-theme="devops"] .side-nav-item:not(.primary):hover{',
        'html[data-ops-theme="devops"] .side-nav-item:not(.primary).on{',
    ):
        assert selector in content, selector


def test_dynamic_scheduler_and_embedded_surfaces_use_theme_tokens():
    wizard = (STATIC_DIR / 'js/components/scheduler-wizard.js').read_text(encoding='utf-8')
    for legacy_color in ('#007AFF', '#FF9500', '#86efac', '#ffd28a', '#ff9f9f', 'rgba(15,23,42'):
        assert legacy_color not in wizard, legacy_color
    bridge = (STATIC_DIR / 'css/ops-theme-bridge.css').read_text(encoding='utf-8')
    assert 'body.embed .main {\n  background:transparent !important;' in bridge
    assert 'option {\n  background:var(--bg2) !important;' in bridge


def test_diagnosis_and_dashboard_status_colors_use_shared_tokens():
    diagnosis = (STATIC_DIR / 'css/components/diagnosis.css').read_text(encoding='utf-8')
    for selector in ('.execution-status.running {', '.execution-status.success {', '.execution-status.failed {'):
        rule = diagnosis.split(selector, 1)[1].split('}', 1)[0]
        assert 'var(--' in rule, selector
        assert '#3b82f6' not in rule and '#22c55e' not in rule and '#ef4444' not in rule
    failed = diagnosis.split('.diagnosis-agent-step-state-failed {', 1)[1].split('}', 1)[0]
    warning = diagnosis.split('.diagnosis-agent-report-warning {', 1)[1].split('}', 1)[0]
    assert 'var(--diagnosis-agent-danger)' in failed
    assert 'var(--diagnosis-agent-warning)' in warning
    app = (STATIC_DIR / 'css/app.css').read_text(encoding='utf-8')
    for selector in ('.dc-high{', '.dc-mid{', '.dc-low{', '.thread-table .dc-high{'):
        rule = app.split(selector, 1)[1].split('}', 1)[0]
        assert 'var(--a' in rule, selector


def test_semantic_buttons_are_not_overridden_by_neutral_theme_rules():
    app = (STATIC_DIR / 'css/app.css').read_text(encoding='utf-8')
    neutral = app.split('html[data-ops-theme="devops"] .btn:not(.btn-primary)', 1)[1].split('\n', 1)[0]
    assert ':not(.btn-danger)' in neutral
    assert ':not(.btn-warning)' in neutral
    assert 'html[data-ops-theme="devops"] .btn-primary,' in app
    bridge = (STATIC_DIR / 'css/ops-theme-bridge.css').read_text(encoding='utf-8')
    neutral_bridge = bridge.split(':where(button,.btn,.ab,', 1)[1].split('{', 1)[0]
    assert ':not(.ab-d)' in neutral_bridge
    assert ':not(.ab-w)' in neutral_bridge
    alerts = (STATIC_DIR / 'js/components/alert-rules.js').read_text(encoding='utf-8')
    assert 'class="btn-alert danger" onclick="deleteRule' in alerts


def test_diagnosis_accent_status_pills_use_readable_foreground():
    content = (STATIC_DIR / 'css/components/diagnosis.css').read_text(encoding='utf-8')
    for selector in (
        '.diagnosis-agent-status-pill,\n.diagnosis-agent-status {',
        '.diagnosis-agent-status-generating {',
        '.diagnosis-agent-status-ai {',
    ):
        rule = content.split(selector, 1)[1].split('}', 1)[0]
        assert 'color: var(--diagnosis-agent-accent-soft' in rule, selector


def test_dashboard_status_colors_only_apply_to_metric_values():
    content = (STATIC_DIR / 'js/app-ui.js').read_text(encoding='utf-8')
    dashboard = content.split('function renderDashboard(data)', 1)[1].split('function closeDashboard()', 1)[0]
    assert '<div class="${cls}">' not in dashboard
    assert '<span class="${cls}">CPU ${t.cpu}%</span>' in dashboard
    threads = content.split('function renderThreads(data)', 1)[1].split('function loadThreads()', 1)[0]
    assert "<tr class=\" + cls" not in threads
    assert "'<td><span class=\"' + cls + '\">'" in threads
    monitor = content.split('function renderMonitorMessage', 1)[1].split('function stopMonitorBackendPolling()', 1)[0]
    assert "type === 'warn' ? 'var(--warn)'" in monitor


def test_history_status_badges_use_readable_semantic_surfaces():
    content = (STATIC_DIR / 'css/components/diagnosis.css').read_text(encoding='utf-8')
    for status, surface, accent in (
        ('success', '--ok-soft', '--a3'),
        ('failed', '--err-soft', '--a5'),
        ('running', '--soft-bg', '--a'),
    ):
        rule = content.split(f'.badge.status-{status} {{', 1)[1].split('}', 1)[0]
        assert f'background: var({surface})' in rule, status
        foreground = rf'color:\s*color-mix\(\s*in srgb,\s*var\({accent}\)\s*90%,\s*var\(--tx\)\s*\)'
        assert re.search(foreground, rule), status
    hover = content.split('.history-row:hover {', 1)[1].split('}', 1)[0]
    assert 'background: var(--hover-bg)' in hover


def test_diagnosis_filters_and_primary_buttons_use_theme_aware_foregrounds():
    for name in ('index.html', 'diagnosis-center.html'):
        content = (STATIC_DIR / name).read_text(encoding='utf-8')
        rule = content.split('.dc-filter-btn.active {', 1)[1].split('}', 1)[0]
        assert 'background: var(--soft-bg)' in rule, name
        assert re.search(r'color:\s*color-mix\(\s*in srgb,\s*var\(--a\)\s*90%,\s*var\(--tx\)\s*\)', rule), name
    app = (STATIC_DIR / 'css/app.css').read_text(encoding='utf-8')
    primary = app.split('.btn-p{', 1)[1].split('}', 1)[0]
    assert 'color:var(--on-accent)' in primary
    assert 'color:#fff' not in primary


def test_legacy_accent_controls_use_theme_aware_foregrounds():
    content = (STATIC_DIR / 'css/app.css').read_text(encoding='utf-8')
    accent_selectors = (
        '.tb-lnk.tb-primary{', '.toolchain-page .btn-p{', '.cg-btn-primary{', '.cp-cbtn{', '.bldr-send{',
        '.cin-run{', '.pf-start-btn{', '#ai-drawer-btn {', '.ai-drawer-send-btn {',
        '.ttl-option.active {', '.btn-primary {', '.sh-batch-count{', '.tc-btn-primary{',
        '.tc-step-active .tc-step-no{', '.agent-msg-user .agent-msg-content {',
        '.agent-send-btn {', '.pool-add-btn-active {', '.ws-btn-primary {',
    )
    for selector in accent_selectors:
        rule = content.split(selector, 1)[1].split('}', 1)[0]
        assert 'color:var(--on-accent)' in rule or 'color: var(--on-accent)' in rule, selector
        assert '#4DA3FF' not in rule, selector
    for selector in ('.pt-btn.success{', '.pf-stop-btn:hover{', '.tc-step-done .tc-step-no{'):
        rule = content.split(selector, 1)[1].split('}', 1)[0]
        assert 'color:var(--on-status)' in rule or 'color: var(--on-status)' in rule, selector
    hover = content.split('.agent-send-btn:hover {', 1)[1].split('}', 1)[0]
    assert 'background:var(--a2)' in hover or 'background: var(--a2)' in hover
    devops_primary = content.split('html[data-ops-theme="devops"] .tb-lnk.tb-primary{', 1)[1].split('}', 1)[0]
    assert 'color:var(--on-accent)' in devops_primary
    devops_primary_hover = content.split('html[data-ops-theme="devops"] .tb-lnk.tb-primary:hover{', 1)[1].split('}', 1)[0]
    assert 'color:var(--on-accent)' in devops_primary_hover
    devops_toolchain = content.split('html[data-ops-theme="devops"] .toolchain-page .btn-p,', 1)[1].split('}', 1)[0]
    assert 'color:var(--on-accent)' in devops_toolchain


def test_theme_bridge_does_not_override_legacy_primary_link_colors():
    bridge = (STATIC_DIR / 'css/ops-theme-bridge.css').read_text(encoding='utf-8')
    muted_start = bridge.index('.stat-lbl,.muted,.hint,.page-info,.tb-srv,')
    muted_rule = bridge[muted_start:bridge.index('}', muted_start)]
    assert '.tb-lnk:not(.tb-primary)' in muted_rule
    assert '.tb-lnk,' not in muted_rule

    accent_start = bridge.index('a:not(.tb-lnk):not([class*="primary"]):not(.btn-p):not(.ab-p),.link,.admin-header h1 span')
    accent_rule = bridge[accent_start:bridge.index('}', accent_start)]
    assert 'a:not(.tb-lnk)' in accent_rule
    assert 'a:not(.tb-lnk):not([class*="primary"]):not(.btn-p):not(.ab-p)' in accent_rule


def test_embedded_and_login_pages_restore_theme_before_first_stylesheet():
    for name, stylesheet in (('mcp-config.html', 'css/ops-theme-bridge.css'), ('login.html', '<style>')):
        content = (STATIC_DIR / name).read_text(encoding='utf-8')
        restore = content.index("localStorage.getItem('ops_ui_theme')")
        assert restore < content.index(stylesheet), name
        assert 'js/theme-switcher.js' in content, name


def test_theme_switcher_propagates_to_nested_frames_without_repersistence():
    node = shutil.which('node')
    if not node:
        return
    harness = r"""
const fs = require('fs');
const vm = require('vm');
const source = fs.readFileSync(process.argv[2], 'utf8');
const makeElement = () => {
  const attributes = new Map();
  return {
    setAttribute(name, value) { attributes.set(name, value); },
    removeAttribute(name) { attributes.delete(name); },
    getAttribute(name) { return attributes.get(name) || null; },
  };
};
const makeFrame = (children = []) => {
  const documentElement = makeElement();
  const messages = [];
  return {
    src: 'http://127.0.0.1:5005/child.html',
    contentDocument: {
      documentElement,
      querySelectorAll(selector) { return selector === 'iframe' ? children : []; },
    },
    contentWindow: { postMessage(message, origin) { messages.push({ message, origin }); } },
    messages,
  };
};
const inner = makeFrame();
const outer = makeFrame([inner]);
const root = makeElement();
const documentListeners = {};
const windowListeners = {};
let storedTheme = 'apm';
const document = {
  readyState: 'complete',
  documentElement: root,
  querySelectorAll(selector) { return selector === 'iframe' ? [outer] : []; },
  addEventListener(type, callback) { documentListeners[type] = callback; },
};
const window = {
  location: { origin: 'http://127.0.0.1:5005', href: 'http://127.0.0.1:5005/index.html' },
  addEventListener(type, callback) { windowListeners[type] = callback; },
};
const context = {
  window, document, URL,
  localStorage: {
    getItem() { return storedTheme; },
    setItem(_key, value) { storedTheme = value; },
  },
  Node: { ELEMENT_NODE: 1 },
  HTMLIFrameElement: class {},
  MutationObserver: class { observe() {} },
};
vm.runInNewContext(source, context);
const assertTheme = (label, expected) => {
  for (const [name, frame] of [['outer', outer], ['inner', inner]]) {
    const actual = frame.contentDocument.documentElement.getAttribute('data-ops-theme') || 'apm';
    if (actual !== expected) throw new Error(`${label}: ${name} was ${actual}, expected ${expected}`);
  }
};
window.OpsTheme.apply('devops');
assertTheme('apply', 'devops');
storedTheme = 'apm';
outer.contentDocument.documentElement.removeAttribute('data-ops-theme');
inner.contentDocument.documentElement.removeAttribute('data-ops-theme');
windowListeners.message({ origin: window.location.origin, data: { type: 'ops-ui-theme', theme: 'devops' } });
assertTheme('message', 'devops');
if (storedTheme !== 'apm') throw new Error('message repersisted the theme');
outer.contentDocument.documentElement.removeAttribute('data-ops-theme');
inner.contentDocument.documentElement.removeAttribute('data-ops-theme');
windowListeners.storage({ key: 'ops_ui_theme', newValue: 'devops' });
assertTheme('storage', 'devops');
if (storedTheme !== 'apm') throw new Error('storage event repersisted the theme');
windowListeners.storage({ key: 'unrelated-setting', newValue: 'apm' });
assertTheme('unrelated storage', 'devops');
"""
    result = subprocess.run(
        [node, '-', str(STATIC_DIR / 'js/theme-switcher.js')],
        input=harness, capture_output=True, text=True, encoding='utf-8', timeout=15,
    )
    assert result.returncode == 0, result.stderr


def test_dynamic_action_components_use_shared_theme_surfaces():
    selector = (STATIC_DIR / 'js/components/batch-target-selector.js').read_text(encoding='utf-8')
    assert '.bts-btn-primary{background:var(--a);border-color:var(--a);color:var(--on-accent)' in selector
    assert '.bts-row:hover{background:var(--hover-bg)}' in selector
    assert '.bts-badge.fail{background:var(--err-soft);color:color-mix(in srgb,var(--a5) 90%,var(--tx))}' in selector

    progress = (STATIC_DIR / 'js/components/execution-progress.js').read_text(encoding='utf-8')
    assert 'border:3px solid color-mix(in srgb,var(--a) 20%,transparent)' in progress
    assert 'background:var(--err-soft)' in progress
    assert 'color:color-mix(in srgb,var(--a5) 90%,var(--tx))' in progress

    history = (STATIC_DIR / 'js/components/execution-history.js').read_text(encoding='utf-8')
    for surface in ('--soft-bg', '--warn-soft', '--ok-soft'):
        assert f'var({surface})' in history

    diagnose = (STATIC_DIR / 'js/components/diagnose.js').read_text(encoding='utf-8')
    assert 'background:var(--err-soft);border:1px solid var(--a5)' in diagnose
    assert 'background:var(--bg3)' in diagnose

    users = (STATIC_DIR / 'js/user-management.js').read_text(encoding='utf-8')
    page = (STATIC_DIR / 'user-management.html').read_text(encoding='utf-8')
    for status in ('active', 'disabled', 'admin', 'user'):
        assert f'class="badge bg-{status}"' in users
        rule = page.split(f'.bg-{status}{{', 1)[1].split('}', 1)[0]
        assert 'var(--' in rule, status


def test_theme_related_scripts_have_valid_javascript_syntax():
    node = shutil.which('node')
    if not node:
        return
    scripts = [
        'js/theme-init.js', 'js/theme-switcher.js', 'js/app-ui.js',
        'js/components/diagnosis.js', 'js/components/toolbox.js',
        'js/components/parameter-form.js', 'js/components/two-step-connection.js',
        'js/components/page-shell.js', 'js/components/connection-pool.js',
        'js/components/connections.js', 'js/mcp-config.js',
        'js/components/alert-card.js', 'js/components/alert-rules.js',
        'js/components/task-center.js', 'js/components/hotfix.js',
        'js/components/scheduler-wizard.js', 'js/components/execution-history.js',
        'js/components/batch-target-selector.js', 'js/components/batch-dashboard.js',
        'js/components/execution-progress.js', 'js/components/diagnose.js',
        'js/user-management.js',
    ]
    for script in scripts:
        result = subprocess.run(
            [node, '--check', str(STATIC_DIR / script)],
            capture_output=True, text=True, timeout=15,
        )
        assert result.returncode == 0, f'{script}: {result.stderr}'


def test_modified_page_inline_scripts_have_valid_javascript_syntax():
    node = shutil.which('node')
    if not node:
        return
    pages = [
        'index.html', 'diagnosis-center.html', 'connections.html', 'alerts.html',
        'audit-logs.html', 'cluster-management.html', 'skill-management.html',
        'user-management.html', 'mcp-config.html',
    ]
    pattern = re.compile(r'<script\b([^>]*)>(.*?)</script>', re.IGNORECASE | re.DOTALL)
    for name in pages:
        content = (STATIC_DIR / name).read_text(encoding='utf-8')
        for index, match in enumerate(pattern.finditer(content), 1):
            attributes, source = match.groups()
            if re.search(r'\bsrc\s*=', attributes, re.IGNORECASE):
                continue
            script_type = re.search(r'\btype\s*=\s*["\']([^"\']+)', attributes, re.IGNORECASE)
            if script_type and script_type.group(1).lower() not in ('text/javascript', 'module'):
                continue
            result = subprocess.run(
                [node, '--check', '-'], input=source, capture_output=True,
                text=True, encoding='utf-8', timeout=15,
            )
            assert result.returncode == 0, f'{name} inline script {index}: {result.stderr}'
