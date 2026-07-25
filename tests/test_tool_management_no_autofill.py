from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


def read_text(path: str) -> str:
    return (ROOT / path).read_text(encoding="utf-8")


def test_skill_management_search_inputs_disable_browser_autofill():
    html = read_text("static/skill-management.html")

    for input_id in ["searchInput", "browseSearch"]:
        start = html.index(f'id="{input_id}"')
        snippet = html[max(0, start - 160):start + 500]
        assert 'type="search"' in snippet
        assert 'name=""' in snippet
        assert 'autocomplete="off"' in snippet
        assert 'autocorrect="off"' in snippet
        assert 'autocapitalize="off"' in snippet
        assert 'spellcheck="false"' in snippet
        assert 'data-lpignore="true"' in snippet
        assert 'data-1p-ignore="true"' in snippet
        assert 'data-bwignore="true"' in snippet
        assert 'data-form-type="other"' in snippet

    assert "function hardenSkillSearchInputs()" in html
    assert "input.readOnly = true" in html
    assert "value.includes('@')" in html


def test_toolbox_batch_search_inputs_use_connection_pool_hardening():
    js = read_text("static/js/components/toolbox.js")

    for placeholder in ["搜索工具", "搜索 Pod", "搜索 Node", "搜索 Namespace"]:
        start = js.index(f'placeholder="{placeholder}..."')
        snippet = js[start - 120:start + 500]
        assert 'type="search"' in snippet
        assert 'name=""' in snippet
        assert 'autocomplete="off"' in snippet
        assert 'data-lpignore="true"' in snippet
        assert 'data-1p-ignore="true"' in snippet
        assert 'data-bwignore="true"' in snippet
        assert 'data-form-type="other"' in snippet

    assert "ConnectionPool.hardenSearchInput(input)" in js


def test_diagnosis_search_inputs_disable_browser_autofill():
    for path in ["static/index.html", "static/diagnosis-center.html"]:
        html = read_text(path)
        for input_id in ["dcSearchInput-quick", "dcSearchInput-scenario", "dcSearchInput-ai"]:
            start = html.index(f'id="{input_id}"')
            snippet = html[max(0, start - 180):start + 520]
            assert 'type="search"' in snippet
            assert 'name=""' in snippet
            assert 'autocomplete="off"' in snippet
            assert 'autocorrect="off"' in snippet
            assert 'autocapitalize="off"' in snippet
            assert 'spellcheck="false"' in snippet
            assert 'data-lpignore="true"' in snippet
            assert 'data-1p-ignore="true"' in snippet
            assert 'data-bwignore="true"' in snippet
            assert 'data-form-type="other"' in snippet

    js = read_text("static/js/components/diagnosis-center.js")
    assert "function _hardenDiagnosisSearchInputs()" in js
    assert "ConnectionPool.hardenSearchInput(input)" in js
    assert "admin|administrator" in js


def test_toolbox_reference_catalog_frontend_entry_exists():
    html = read_text("static/index.html")
    js = read_text("static/js/components/toolbox.js")
    assert "toolboxSyncReferenceCatalog()" in html
    assert "toolboxImportReferenceCatalog()" in html
    assert "导入说明目录" in html
    assert "toolboxSyncReferenceCatalog" in js
    assert "toolboxImportReferenceCatalog" in js
    assert "/tasks/tool-packages/catalog/sync" in js
    assert "/tasks/tool-packages/catalog/import" in js
    assert "payload = { csv: trimmed, download }" in js
    assert "导入参考说明目录" in js
    assert "不从飞书 URL 自动导入制品" in js
    assert '<input id="tbImportCatalogDownload" type="checkbox">' in js
    assert "renderSupportedSystems" in js
    assert "renderUsageBlock" in js
    assert "openToolUsageModal" in js
    assert "toolboxCopyToolField" in js
    assert "toolRequiresUpload" in js
    assert "toolHasMissingArtifacts" in js
    assert "renderUploadPendingNotice" in js
    assert "pendingUpload" in js
    assert "openEditBinaryModal(${p.id})" in js
    assert "openEditBinaryModal(toolId)" in js
    assert "left.file_path ? 0 : 1" in js
    assert "部分系统待补齐" in js
    assert "${a.file_path ? '' : 'disabled'}" in js
    assert "requires_upload" in js
    assert "downloadedCount" in js
    assert "uploadCount" in js
    assert "_distributionArtifacts" in js
    assert "dist-artifact-${toolId}" in js
    assert "distOnArtifactChange" in js
    assert "artifact_system: artifactSystem" in js
    assert "editBinArtifactSystem-${toolId}" in js
    assert "safeUploadToolPackage('/tasks/tool-packages/upload'" in js
    assert "value=\"${esc(tool.name || tool.file_name)}\"" in js


def test_toolbox_main_search_inputs_disable_autofill():
    html = read_text("static/index.html")

    for input_id in ["searchBinary", "searchScript", "distHistorySearch"]:
        start = html.index(f'id="{input_id}"')
        snippet = html[max(0, start - 180):start + 620]
        assert 'type="search"' in snippet
        assert 'name=""' in snippet
        assert 'autocomplete="off"' in snippet
        assert 'autocorrect="off"' in snippet
        assert 'autocapitalize="off"' in snippet
        assert 'spellcheck="false"' in snippet
        assert 'data-lpignore="true"' in snippet
        assert 'data-1p-ignore="true"' in snippet
        assert 'data-bwignore="true"' in snippet
        assert 'data-form-type="other"' in snippet
        assert 'readonly onfocus=' in snippet

    assert "input.setAttribute('name', '')" in html
    assert "admin|administrator" in html
    assert "input.dispatchEvent(new Event('input'" in html


def test_toolbox_search_inputs_clear_delayed_admin_autofill():
    js = read_text("static/js/components/toolbox.js")

    assert "let _toolboxSearch = { binary: '', script: '', dist: '' }" in js
    assert "function isToolboxAutofillValue(value)" in js
    assert "text === 'admin' || text === 'administrator' || text.includes('@')" in js
    assert "function hardenToolboxSearchInputs()" in js
    assert "['searchBinary', 'searchScript', 'distHistorySearch']" in js
    assert "setTimeout(() => syncToolboxSearchInput(input), delay)" in js
    assert "if (!_toolboxSearch.binary && isToolboxAutofillValue(query))" in js
    assert "if (!_toolboxSearch.script && isToolboxAutofillValue(query))" in js
    assert "if (!_toolboxSearch.dist && isToolboxAutofillValue(query))" in js


def test_toolbox_page_reapplies_chrome_visibility_after_connection_updates():
    html = read_text("static/index.html")
    js = read_text("static/js/app-ui.js")

    assert "window.__currentLegacyTab = tab" in js
    assert "function refreshMainShellChrome()" in js
    assert "window.refreshMainShellChrome = refreshMainShellChrome" in js
    assert "if (tab) updateConnectionBarVisibility(tab)" in js
    assert "if (typeof window.refreshMainShellChrome === 'function')" in html
    assert "window.refreshMainShellChrome();" in html


def test_task_log_search_input_disables_browser_autofill():
    html = read_text("static/tasks.html")

    start = html.index('id="tcLogSearchFilter"')
    snippet = html[max(0, start - 180):start + 760]
    assert 'type="search"' in snippet
    assert 'name=""' in snippet
    assert 'autocomplete="off"' in snippet
    assert 'autocorrect="off"' in snippet
    assert 'autocapitalize="off"' in snippet
    assert 'spellcheck="false"' in snippet
    assert 'data-lpignore="true"' in snippet
    assert 'data-1p-ignore="true"' in snippet
    assert 'data-bwignore="true"' in snippet
    assert 'data-form-type="other"' in snippet
    assert 'readonly onfocus=' in snippet
    assert "function hardenTaskSearchAutofill()" in html
    assert "admin|administrator" in html


def test_dynamic_history_search_inputs_disable_autofill():
    history_js = read_text("static/js/components/execution-history.js")
    sampling_js = read_text("static/js/components/sampling-history.js")

    assert '<input type="search" class="dc-search-input"' in history_js
    assert 'name="" inputmode="search" autocomplete="off"' in history_js
    assert 'data-lpignore="true" data-1p-ignore="true" data-bwignore="true" data-form-type="other"' in history_js
    assert "function _hardenHistorySearchInput()" in history_js
    assert "text === 'admin'" in history_js

    assert 'id="shSearchInput"' in sampling_js
    assert 'autocomplete="off" autocorrect="off" autocapitalize="off"' in sampling_js
    assert 'name=""' in sampling_js
    assert 'data-form-type="other"' in sampling_js
    assert "function hardenSamplingSearchInput(searchEl)" in sampling_js


def test_connection_pool_search_hardener_clears_login_autofill():
    js = read_text("static/js/components/connection-pool.js")
    legacy_js = read_text("static/js/connection-pool.js")

    assert "const alreadyReady = input.dataset.noAutofillReady === '1'" in js
    assert "input.setAttribute('data-1p-ignore', 'true')" in js
    assert "input.setAttribute('data-bwignore', 'true')" in js
    assert "input.setAttribute('name', '')" in js
    assert "v === 'admin' || v === 'administrator' || v.includes('@')" in js
    assert "input.dispatchEvent(new Event('input'" in js

    assert '<input type="search" class="pool-search"' in legacy_js
    assert 'data-lpignore="true" data-1p-ignore="true" data-bwignore="true" data-form-type="other"' in legacy_js
    assert "_hardenPoolSearch(input)" in legacy_js
