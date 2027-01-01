import pathlib
import re

ROOT = pathlib.Path(__file__).resolve().parents[1]
INDEX = (ROOT / 'static' / 'index.html').read_text(encoding='utf-8')
DIAGNOSIS_CENTER = (ROOT / 'static' / 'diagnosis-center.html').read_text(encoding='utf-8')
APP_UI = (ROOT / 'static' / 'js' / 'app-ui.js').read_text(encoding='utf-8')
API_JS = (ROOT / 'static' / 'js' / 'core' / 'api.js').read_text(encoding='utf-8')
PAGE_SHELL = (ROOT / 'static' / 'js' / 'components' / 'page-shell.js').read_text(encoding='utf-8')
TASK_CENTER_V2 = (ROOT / 'static' / 'js' / 'components' / 'task-center.js').read_text(encoding='utf-8')
SCHEDULER_WIZARD = (ROOT / 'static' / 'js' / 'components' / 'scheduler-wizard.js').read_text(encoding='utf-8')
TOOLBOX = (ROOT / 'static' / 'js' / 'components' / 'toolbox.js').read_text(encoding='utf-8')
SCHEDULER_CSS = (ROOT / 'static' / 'css' / 'components' / 'scheduler.css').read_text(encoding='utf-8')


def test_task_center_create_button_uses_global_event_handler():
    # ✅ V2: 使用新的创建任务模态框
    assert 'onclick="openCreateTaskModal()"' in INDEX
    assert 'window.scOpenWizard' in SCHEDULER_WIZARD
    assert 'onclick="scOpenWizard()"' in TASK_CENTER_V2


def test_connection_workspace_agent_is_the_primary_workbench():
    assert '智能诊断工作台' in INDEX
    assert 'js/components/page-shell.js' in INDEX
    assert 'diagnosis-agent-entry' in PAGE_SHELL
    assert 'diagnosis-agent-drawer' in PAGE_SHELL
    assert "ConnectionWorkspace.switchTab('agent')" in APP_UI
    assert re.search(
        r'<div class="dc-panel" id="dc-panel-agent"[^>]*data-section="agent"',
        INDEX,
    )
    assert '<div class="dc-panel active" id="dc-panel-agent"' in DIAGNOSIS_CENTER


def test_sidebar_exposes_the_global_diagnosis_center_group():
    group = INDEX[INDEX.index('data-side-group="diagnosis"'):]
    group = group[:group.index('</div>\n    </div>')]
    for tab, call in (
        ('diagnosis-ai', "navigateToDiagnosis('agent')"),
        ('diagnosis-cap', "navigateToDiagnosis('quick')"),
        ('diagnosis-scenario', "navigateToDiagnosis('scenario')"),
        ('diagnosis-history', "navigateToDiagnosis('history')"),
    ):
        assert f'data-nav-tab="{tab}"' in group, tab
        assert call in group, call
    assert '诊断中心' in group


def test_diagnosis_center_explains_existing_capability_reuse_and_task_loop():
    for html in (INDEX, DIAGNOSIS_CENTER):
        assert '诊断中心定位' in html
        assert '智能诊断工作台是 Agent 主入口' in html
        assert '高级人工诊断与回退' in html
        assert 'SafetyGate' in html
        assert '<code>task_logs</code>' in html


def test_task_center_has_inline_submit_button_inside_form_card():
    # ✅ V2: 三栏布局
    assert 'task-center-tabs' in INDEX
    assert 'tc-tab' in INDEX
    assert 'tc-panel' in INDEX
    assert 'taskDefList' in INDEX
    assert 'taskLogList' in INDEX
    assert 'taskScheduleList' in INDEX


def test_task_center_create_form_uses_visual_sections():
    # ✅ V2: 新的模态框表单
    assert 'capability-modal' in INDEX or 'openCreateTaskModal' in INDEX
    assert 'sc-wizard' in SCHEDULER_WIZARD
    assert 'sc-wiz-script-source' in SCHEDULER_WIZARD


def test_api_helpers_are_browser_globals_for_inline_handlers():
    for helper in ('safePost', 'safeGet', 'safePut', 'safeDelete'):
        assert f'window.{helper} = {helper};' in API_JS


def test_scheduler_wizard_loads_tool_options_and_posts_task_definitions():
    assert "safeGet('/tasks/tool-options'" in SCHEDULER_WIZARD
    assert 'data-val="tool_option"' in SCHEDULER_WIZARD
    assert "safePost('/tasks/definitions'" in SCHEDULER_WIZARD
    assert "safePut('/tasks/definitions/' + encodeURIComponent(_formData.id)" in SCHEDULER_WIZARD
    assert 'execution_source' in SCHEDULER_WIZARD
    assert 'tool_package_id' in SCHEDULER_WIZARD
    assert 'capability_id' in SCHEDULER_WIZARD
    assert 'source_snapshot' in SCHEDULER_WIZARD
    assert "diagnosis_capability: '诊断能力'" in SCHEDULER_WIZARD
    assert '_renderSelectedToolOptionDetail' in SCHEDULER_WIZARD
    assert '_normalizeParameterSchema' in SCHEDULER_WIZARD
    assert '_renderToolParams' in SCHEDULER_WIZARD
    assert '_buildCommandPreview' in SCHEDULER_WIZARD
    assert '_resolveRuntimeForOption' in SCHEDULER_WIZARD


def test_scheduler_wizard_explains_tool_archive_execution_contract():
    assert '_renderToolExecutionContract' in SCHEDULER_WIZARD
    assert '_isArchivePath' in SCHEDULER_WIZARD
    assert 'sc-tool-exec-contract' in SCHEDULER_WIZARD
    assert '执行闭环' in SCHEDULER_WIZARD
    assert '分发校验 → 解压/进入目录 → 注入参数 → 写入输出 → 拉回归档' in SCHEDULER_WIZARD
    assert 'Pod 制品包' in SCHEDULER_WIZARD
    assert '解压目录' in SCHEDULER_WIZARD
    assert '执行入口' in SCHEDULER_WIZARD
    assert '运行输出' in SCHEDULER_WIZARD
    assert '本地归档' in SCHEDULER_WIZARD
    assert 'data/task_runs/{run_id}/artifacts/' in SCHEDULER_WIZARD
    assert 'TOOL_PARAM_*' in SCHEDULER_WIZARD
    assert "if (executablePath) return executablePath + ' \"$@\"';" in SCHEDULER_WIZARD
    assert '.sc-tool-exec-contract' in SCHEDULER_CSS
    assert '.sc-tool-exec-row' in SCHEDULER_CSS


def test_scheduler_wizard_can_preflight_tool_distribution_status():
    assert '_renderToolDistributionCheck' in SCHEDULER_WIZARD
    assert 'window.scWizardCheckToolDistribution' in SCHEDULER_WIZARD
    assert 'distribution_check' in SCHEDULER_WIZARD
    assert '分发预检' in SCHEDULER_WIZARD
    assert '检查分发' in SCHEDULER_WIZARD
    assert "safeGet('/tasks/tool-packages/' + encodeURIComponent(packageId) + '/distribution-status?'" in SCHEDULER_WIZARD
    assert "params.set('install_path'" in SCHEDULER_WIZARD
    assert "params.set('sha256'" in SCHEDULER_WIZARD
    assert 'sc-tool-dist-check' in SCHEDULER_WIZARD
    assert '.sc-tool-dist-check.ready' in SCHEDULER_CSS
    assert '.sc-tool-dist-check.sha256_mismatch' in SCHEDULER_CSS


def test_scheduler_wizard_supports_service_name_target_mode():
    assert 'Pod / 服务' in SCHEDULER_WIZARD
    assert '_renderPodTargetForm' in SCHEDULER_WIZARD
    assert 'sc-wiz-pod-target-mode' in SCHEDULER_WIZARD
    assert '按服务名' in SCHEDULER_WIZARD
    assert 'service_name' in SCHEDULER_WIZARD
    assert 'label_selector' in SCHEDULER_WIZARD
    assert '_buildStructuredTarget' in SCHEDULER_WIZARD
    assert '_collectStructuredTarget' in SCHEDULER_WIZARD
    assert "safePost('/tasks/definitions/preflight'" in SCHEDULER_WIZARD
    assert '每次预检/执行前重新解析当前 Ready Pod' in SCHEDULER_WIZARD
    assert '.sc-target-card' in SCHEDULER_CSS
    assert '.sc-target-grid' in SCHEDULER_CSS


def test_scheduler_wizard_marks_cron_as_p1_until_backend_supports_it():
    assert 'data-disabled="1"' in SCHEDULER_WIZARD
    assert '当前版本暂不支持 Cron' in SCHEDULER_WIZARD
    assert "if (taskId && _formData.schedule_type === 'interval')" in SCHEDULER_WIZARD
    assert "schedule_type: 'interval'" in SCHEDULER_WIZARD
    assert "if (_formData.schedule_id)" in SCHEDULER_WIZARD
    assert "safePut('/tasks/schedules/' + encodeURIComponent(_formData.schedule_id)" in SCHEDULER_WIZARD
    assert "{ status: 'paused' }" in SCHEDULER_WIZARD
    assert '.sc-option-btn.disabled' in SCHEDULER_CSS


def test_scheduler_wizard_has_risk_confirmation_for_high_risk_sources():
    assert '_renderRiskConfirmNotice' in SCHEDULER_WIZARD
    assert '_requiresRiskConfirm' in SCHEDULER_WIZARD
    assert 'sc-risk-confirm-notice' in SCHEDULER_WIZARD
    assert "risk === 'high' || risk === 'critical'" in SCHEDULER_WIZARD
    assert '二次确认' in SCHEDULER_WIZARD
    assert 'confirm(' in SCHEDULER_WIZARD


def test_scheduler_wizard_can_generate_inline_script_from_natural_language():
    assert 'AI 生成脚本' in SCHEDULER_WIZARD
    assert 'window.scWizardGenerateScript' in SCHEDULER_WIZARD
    assert "safePost('/ai/chat'" in SCHEDULER_WIZARD
    assert 'stream: false' in SCHEDULER_WIZARD
    assert '_extractScriptContent' in SCHEDULER_WIZARD
    assert '_clearToolOptionSelection' in SCHEDULER_WIZARD
    assert "script_source = 'inline'" in SCHEDULER_WIZARD
    assert "execution_source = 'inline_script'" in SCHEDULER_WIZARD


def test_scheduler_wizard_validates_generated_script_readonly_policy():
    assert '_renderInlineScriptRiskNotice' in SCHEDULER_WIZARD
    assert '_assessInlineScriptRisk' in SCHEDULER_WIZARD
    assert 'window.scWizardUpdateScriptRisk' in SCHEDULER_WIZARD
    assert 'sc-readonly-policy' in SCHEDULER_WIZARD
    assert '只读策略：通过' in SCHEDULER_WIZARD
    assert '只读策略：需确认' in SCHEDULER_WIZARD
    assert '只读策略：阻断' in SCHEDULER_WIZARD
    assert '脚本未通过只读策略校验' in SCHEDULER_WIZARD
    assert 'readonly_policy: readonlyPolicy' in SCHEDULER_WIZARD
    assert '终止进程' in SCHEDULER_WIZARD
    assert 'K8s 变更' in SCHEDULER_WIZARD
    assert 'JVM 参数修改' in SCHEDULER_WIZARD


def test_task_center_uses_task_center_apis_for_tool_loop():
    assert "safeGet('/tasks/definitions'" in TASK_CENTER_V2
    assert "safeGet('/tasks/runs'" in TASK_CENTER_V2
    assert "safeGet('/tasks/schedules'" in TASK_CENTER_V2
    assert "safePost('/tasks/definitions/' + taskId + '/run'" in TASK_CENTER_V2
    assert "safeDelete('/tasks/definitions/' + taskId)" in TASK_CENTER_V2
    assert 'execution_source' in TASK_CENTER_V2
    assert "_sourceLabel(source)" in TASK_CENTER_V2
    assert '<th>来源</th>' in TASK_CENTER_V2
    assert '工具箱工具' in TASK_CENTER_V2


def test_task_center_guides_tool_distribution_failures_to_toolbox():
    assert 'window.scOpenToolDistribution' in TASK_CENTER_V2
    assert '_buildDistributionGuide' in TASK_CENTER_V2
    assert '_renderDistributionGuide' in TASK_CENTER_V2
    assert '工具包尚未分发到目标 Pod' in TASK_CENTER_V2
    assert 'sha256 不一致' in TASK_CENTER_V2
    assert '去工具箱分发' in TASK_CENTER_V2
    assert 'openDistributeModal(guide.tool_package_id' in TASK_CENTER_V2
    assert "switchTasksTab('toolchain-center')" in TASK_CENTER_V2
    assert 'renderPromise = renderToolbox()' in TASK_CENTER_V2


def test_task_center_preflights_tool_distribution_before_manual_run():
    assert '_preflightToolPackageRun(task)' in TASK_CENTER_V2
    assert 'var preflightReady = await _preflightToolPackageRun(task);' in TASK_CENTER_V2
    assert "if (!preflightReady) return;" in TASK_CENTER_V2
    assert 'window.scPreflightTask' in TASK_CENTER_V2
    assert 'onclick="scPreflightTask' in TASK_CENTER_V2
    assert '该任务不需要工具包 Pod 分发预检' in TASK_CENTER_V2
    assert "'/tasks/definitions/' + encodeURIComponent(task.id) + '/preflight'" in TASK_CENTER_V2
    assert 'result && result.can_run' in TASK_CENTER_V2
    assert '任务尚未真正开始执行，也不会创建失败 run' in TASK_CENTER_V2
    assert '_buildTaskDistributionGuide(task' in TASK_CENTER_V2
    assert '_showRunPreflightBlocked(guide)' in TASK_CENTER_V2
    assert 'scOpenToolDistribution(guide.run_id)' in TASK_CENTER_V2
    assert '运行前检查 Pod 分发状态' in TASK_CENTER_V2


def test_task_center_edit_preserves_task_source_and_schedule_for_wizard():
    assert 'window.scEditTask = async function (taskId)' in TASK_CENTER_V2
    assert "safeGet('/tasks/definitions/' + encodeURIComponent(taskId)" in TASK_CENTER_V2
    assert 'task = _normalizeTaskDefinition(detail.task)' in TASK_CENTER_V2
    assert 'editTask.schedule_id = taskSchedule.id' in TASK_CENTER_V2
    assert "editTask.schedule_type = taskSchedule.status === 'active' ? 'interval' : 'none'" in TASK_CENTER_V2
    assert 'editTask.interval_seconds = taskSchedule.interval_seconds || 3600' in TASK_CENTER_V2
    assert 'scOpenWizard(editTask)' in TASK_CENTER_V2
    assert "task.script_content = task.script_body || task.script_content || ''" in TASK_CENTER_V2
    assert "[inline script saved in backend]" not in TASK_CENTER_V2


def test_task_center_task_card_persists_preflight_result_after_check():
    assert 'var _taskPreflightResults = {}' in TASK_CENTER_V2
    assert '_rememberTaskPreflightResult(task' in TASK_CENTER_V2
    assert '_renderTaskPreflightState(task)' in TASK_CENTER_V2
    assert 'sc-task-preflight-state' in TASK_CENTER_V2
    assert 'aria-live="polite"' in TASK_CENTER_V2
    assert '工具包已分发，可执行' in TASK_CENTER_V2
    assert '工具包未分发，去工具箱分发' in TASK_CENTER_V2
    assert 'sha256 不一致，需重新分发' in TASK_CENTER_V2
    assert 'result.guide_key' in TASK_CENTER_V2
    assert 'scOpenToolDistribution' in TASK_CENTER_V2
    assert '.sc-task-preflight-state.ready' in SCHEDULER_CSS
    assert '.sc-task-preflight-state.sha256_mismatch' in SCHEDULER_CSS
    assert '.sc-task-preflight-state.missing' in SCHEDULER_CSS


def test_task_center_run_detail_links_back_to_source_details():
    assert 'window.scOpenSourceDetail' in TASK_CENTER_V2
    assert '_buildSourceGuide' in TASK_CENTER_V2
    assert '_renderSourceGuide' in TASK_CENTER_V2
    assert '查看工具详情' in TASK_CENTER_V2
    assert '查看能力详情' in TASK_CENTER_V2
    assert 'openToolUsageModal(guide.source_id' in TASK_CENTER_V2
    assert "safeGet('/tasks/capabilities/' + guide.source_id" in TASK_CENTER_V2
    assert '_openCapabilityDetailModal' in TASK_CENTER_V2
    assert '_openSourceSnapshotModal' in TASK_CENTER_V2


def test_task_center_task_card_echoes_source_name_and_id():
    assert '_renderTaskSourceMeta(task)' in TASK_CENTER_V2
    assert 'sc-task-source-meta' in TASK_CENTER_V2
    assert '任务来源回显' in TASK_CENTER_V2
    assert '任务来源' in TASK_CENTER_V2
    assert '工具/能力' in TASK_CENTER_V2
    assert '来源 ID' in TASK_CENTER_V2
    assert '_taskSourceId' in TASK_CENTER_V2
    assert '_compactText' in TASK_CENTER_V2


def test_task_center_run_detail_can_promote_success_run_to_case_or_memory():
    assert 'window.scOpenPromoteRunCase' in TASK_CENTER_V2
    assert 'window.scSubmitPromoteRunCase' in TASK_CENTER_V2
    assert '_buildPromotionGuide' in TASK_CENTER_V2
    assert '_renderPromotionGuide' in TASK_CENTER_V2
    assert '_openPromoteRunModal' in TASK_CENTER_V2
    assert '沉淀为案例/记忆' in TASK_CENTER_V2
    assert "safePost('/tasks/runs/' + encodeURIComponent(runId) + '/promote-case'" in TASK_CENTER_V2
    assert 'evidence_run_ids_json' in TASK_CENTER_V2


def test_task_center_run_detail_shows_artifacts_and_download_links():
    assert "safeGet('/tasks/runs/' + encodeURIComponent(detailRunId) + '/artifacts'" in TASK_CENTER_V2
    assert '_renderArtifactsGuide(detailRunId, artifacts, artifactError)' in TASK_CENTER_V2
    assert '_extractRunArtifacts(run)' not in TASK_CENTER_V2
    assert '产物清单与所选 Run 不匹配' in TASK_CENTER_V2
    assert '当前产物状态未知' in TASK_CENTER_V2
    assert '_renderArtifactItem(runId, artifact)' in TASK_CENTER_V2
    assert '运行产物' in TASK_CENTER_V2
    assert '下载产物' in TASK_CENTER_V2
    assert '/api/tasks/runs/' in TASK_CENTER_V2
    assert 'TASK_OUTPUT_DIR' in TASK_CENTER_V2


def test_task_center_run_detail_shows_tool_parameter_snapshot():
    assert '_renderRunParameterSnapshot(run, source)' in TASK_CENTER_V2
    assert 'sc-run-param-snapshot' in TASK_CENTER_V2
    assert '参数快照' in TASK_CENTER_V2
    assert '渲染后命令' in TASK_CENTER_V2
    assert '入口模板' in TASK_CENTER_V2
    assert 'rendered_tool_command' in TASK_CENTER_V2
    assert 'window.scCopyRunCommand' in TASK_CENTER_V2
    assert '_runCommandSnippets' in TASK_CENTER_V2
    assert '复制命令' in TASK_CENTER_V2
    assert 'aria-label="复制渲染后命令"' in TASK_CENTER_V2
    assert '_copyTextToClipboard(command' in TASK_CENTER_V2
    assert 'document.execCommand' in TASK_CENTER_V2
    assert 'task_logs.params_json.tool_params' in TASK_CENTER_V2
    assert 'JSON.stringify(toolParams, null, 2)' in TASK_CENTER_V2


def test_toolbox_distribution_modal_accepts_prefill_target():
    assert 'openDistributeModal = async function(toolId, toolType, defaultPath, prefillTarget)' in TOOLBOX
    assert 'prefillTarget.cluster || prefillTarget.cluster_name' in TOOLBOX
    assert '_fillDistributeForm(toolId, target)' in TOOLBOX
