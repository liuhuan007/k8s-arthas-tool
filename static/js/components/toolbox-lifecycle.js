/**
 * Tool lifecycle workbench.
 *
 * This component is an IA/adapter only: canonical catalog and Task Center data
 * come from the existing REST API; mutations stay in toolbox.js/task-center.js.
 * It intentionally does not implement a scheduler, runner, retry queue or cleanup
 * engine. A host can intercept every action with options.onNavigate.
 */
(function () {
  'use strict';

  const SECTIONS = [
    { key: 'library', label: '工具库', hint: 'canonical 模板' },
    { key: 'intake', label: '上传 / 校验', hint: '登记与制品' },
    { key: 'distribution', label: '分发', hint: 'Pod 与历史' },
    { key: 'execution', label: '执行 / 定时', hint: '定义与调度' },
    { key: 'artifacts', label: '运行产物', hint: '日志与文件' },
    { key: 'governance', label: '生命周期治理', hint: '清理与边界' },
  ];

  const instances = new Map();
  let instanceSequence = 0;
  const MUTATING_ACTIONS = new Set([
    'upload_binary', 'create_template', 'edit_template', 'sync_catalog',
    'verify_package', 'upload_artifact', 'distribute_package',
    'cleanup_record', 'retry_failed', 'run_task', 'toggle_schedule',
  ]);

  function make(tag, attributes, ...children) {
    const node = document.createElement(tag);
    Object.keys(attributes || {}).forEach(function (key) {
      const value = attributes[key];
      if (value === null || value === undefined || value === false) return;
      if (key === 'text') {
        node.textContent = String(value);
      } else if (key === 'class') {
        node.className = String(value);
      } else if (key === 'disabled') {
        node.disabled = Boolean(value);
      } else {
        node.setAttribute(key, String(value));
      }
    });
    children.flat(Infinity).forEach(function (child) {
      if (child === null || child === undefined || child === false) return;
      node.appendChild(child instanceof Node ? child : document.createTextNode(String(child)));
    });
    return node;
  }

  function button(label, handler, variant, disabled) {
    const node = make('button', {
      type: 'button',
      class: 'tlc-button' + (variant ? ' tlc-button-' + variant : ''),
      disabled: Boolean(disabled),
    }, label);
    node.addEventListener('click', handler);
    return node;
  }

  function metricValue(value) {
    if (value === null || value === undefined || String(value).trim() === '') return '暂无接口数据';
    const number = Number(value);
    return Number.isFinite(number) ? number.toLocaleString('zh-CN') : String(value);
  }

  function metric(label, value, detail) {
    return make('div', { class: 'tlc-metric' },
      make('span', { class: 'tlc-metric-label', text: label }),
      make('strong', { class: 'tlc-metric-value', text: metricValue(value) }),
      make('span', { class: 'tlc-metric-detail', text: detail || '' }),
    );
  }

  function arrayField(data, field, label) {
    const value = data && data[field];
    if (!Array.isArray(value)) throw new Error(label + '接口未返回 ' + field + ' 数组');
    if (value.some(function (item) { return !item || typeof item !== 'object' || Array.isArray(item); })) {
      throw new Error(label + '接口返回了无效记录');
    }
    return value;
  }

  function checkedApiResult(data) {
    if (!data || typeof data !== 'object') throw new Error('接口未返回有效 JSON 对象');
    if (data.ok === false) throw new Error(data.error || data.message || '接口返回失败');
    return data;
  }

  function errorText(error) {
    if (typeof error === 'string' && error.trim()) return error;
    return error && error.message ? error.message : '请求失败，请稍后重试';
  }

  function statusClass(value) {
    const status = String(value || '').toLowerCase();
    if (status === 'success' || status === 'active' || status === 'ready' || status === 'verified') return 'success';
    if (status === 'failed' || status === 'error' || status === 'blocked') return 'error';
    if (status === 'running' || status === 'pending' || status === 'paused') return 'pending';
    return 'neutral';
  }

  function safeArtifactUrl(runId, artifact) {
    const artifactId = artifact && artifact.id;
    if (runId && artifactId !== null && artifactId !== undefined && String(artifactId).trim() !== '') {
      return '/api/tasks/runs/' + encodeURIComponent(runId) +
        '/artifacts/' + encodeURIComponent(artifactId) + '/download';
    }
    const supplied = String(artifact && artifact.download_url || '').trim();
    const validPath = supplied.startsWith('/api/tasks/runs/') &&
      /^\/api\/tasks\/runs\/[^/?#\\]+\/artifacts\/[^/?#\\]+\/download(?:[?#].*)?$/.test(supplied);
    return validPath ? supplied : '';
  }

  function resolveMount(mountIdOrElement) {
    if (typeof mountIdOrElement === 'string') {
      const mount = document.getElementById(mountIdOrElement);
      if (!mount) throw new Error('未找到工具生命周期挂载点：' + mountIdOrElement);
      return mount;
    }
    if (mountIdOrElement && mountIdOrElement.nodeType === 1) return mountIdOrElement;
    throw new Error('mountIdOrElement 必须是元素 ID 或 DOM 元素');
  }

  window.renderToolboxLifecycle = async function (mountIdOrElement, options) {
    const mount = resolveMount(mountIdOrElement);
    options = options || {};
    const previous = instances.get(mount);
    if (previous) previous.destroy();

    const state = {
      page: 1,
      pageSize: Math.max(1, Math.min(100, Number(options.pageSize) || 20)),
      query: '',
      activeSection: 'library',
      catalog: null,
      catalogStatus: 'loading',
      catalogError: '',
      packages: null,
      packagesStatus: 'loading',
      packagesError: '',
      distributions: null,
      distributionsStatus: 'loading',
      distributionsError: '',
      tasks: null,
      tasksStatus: 'loading',
      tasksError: '',
      runs: null,
      runsStatus: 'loading',
      runsError: '',
      schedules: null,
      schedulesStatus: 'loading',
      schedulesError: '',
      selectedRunId: '',
      artifacts: null,
      artifactsStatus: 'idle',
      artifactsError: '',
    };

    let destroyed = false;
    let catalogSequence = 0;
    let artifactSequence = 0;
    let refreshSequence = 0;
    let searchTimer = null;
    let root = null;
    let notice = null;
    const regions = {};
    const navButtons = {};
    const sectionNodes = {};

    function setNotice(message, kind) {
      if (!notice) return;
      notice.textContent = message || '';
      notice.className = 'tlc-notice' + (message ? ' is-' + (kind || 'info') : '');
      notice.setAttribute('role', kind === 'error' ? 'alert' : 'status');
    }

    async function apiGet(path, params) {
      if (typeof options.apiGet === 'function') return checkedApiResult(await options.apiGet(path, params || {}));
      if (typeof window.safeGet === 'function') return checkedApiResult(await window.safeGet(path, params || {}));
      const query = new URLSearchParams(params || {}).toString();
      const response = await fetch('/api' + path + (query ? '?' + query : ''), {
        method: 'GET',
        credentials: 'include',
        headers: { Accept: 'application/json' },
      });
      const data = await response.json().catch(function () { return null; });
      if (!response.ok || !data) throw new Error((data && (data.error || data.message)) || '请求失败 (HTTP ' + response.status + ')');
      return checkedApiResult(data);
    }

    async function apiPost(path, body) {
      if (typeof options.apiPost === 'function') return checkedApiResult(await options.apiPost(path, body || {}));
      if (typeof window.safePost === 'function') return checkedApiResult(await window.safePost(path, body || {}));
      const response = await fetch('/api' + path, {
        method: 'POST',
        credentials: 'include',
        headers: { Accept: 'application/json', 'Content-Type': 'application/json' },
        body: JSON.stringify(body || {}),
      });
      const data = await response.json().catch(function () { return null; });
      if (!response.ok || !data) throw new Error((data && (data.error || data.message)) || '请求失败 (HTTP ' + response.status + ')');
      return checkedApiResult(data);
    }

    async function apiPut(path, body) {
      if (typeof window.safePut === 'function') return checkedApiResult(await window.safePut(path, body || {}));
      const response = await fetch('/api' + path, {
        method: 'PUT',
        credentials: 'include',
        headers: { Accept: 'application/json', 'Content-Type': 'application/json' },
        body: JSON.stringify(body || {}),
      });
      const data = await response.json().catch(function () { return null; });
      if (!response.ok || !data) throw new Error((data && (data.error || data.message)) || '请求失败 (HTTP ' + response.status + ')');
      return checkedApiResult(data);
    }

    function isCurrent(name, token) {
      return !destroyed && token === state[name + 'Sequence'];
    }

    function renderRegion(name, content, busy) {
      const region = regions[name];
      if (!region) return;
      region.setAttribute('aria-busy', busy ? 'true' : 'false');
      region.replaceChildren(content);
    }

    function stateMessage(status, error, emptyText) {
      if (status === 'loading') return make('div', { class: 'tlc-state', role: 'status' }, '正在加载真实接口数据…');
      if (status === 'error') return make('div', { class: 'tlc-state is-error', role: 'alert' },
        make('strong', { text: '加载失败' }),
        make('span', { text: errorText(error) }),
        make('span', { text: '统计保持“暂无接口数据”，不会用 0 代替失败。' }),
      );
      return make('div', { class: 'tlc-state', role: 'status' }, emptyText || '暂无数据');
    }

    function activate(section, focus) {
      if (!sectionNodes[section]) return;
      state.activeSection = section;
      SECTIONS.forEach(function (item) {
        const active = item.key === section;
        sectionNodes[item.key].hidden = !active;
        if (active) {
          navButtons[item.key].classList.add('is-active');
          navButtons[item.key].setAttribute('aria-current', 'page');
        } else {
          navButtons[item.key].classList.remove('is-active');
          navButtons[item.key].removeAttribute('aria-current');
        }
      });
      if (focus && navButtons[section]) navButtons[section].focus();
    }

    async function navigate(section, payload) {
      activate(section);
      if (typeof options.onNavigate === 'function') {
        await options.onNavigate(section, payload);
        return true;
      }
      return false;
    }

    async function withToolbox(action) {
      if (typeof window.openToolboxLegacyWorkspace !== 'function') {
        throw new Error('未接线：请加载 toolbox.js，或通过 options.onNavigate 接管此操作');
      }
      await window.openToolboxLegacyWorkspace();
      if (destroyed) return;
      await action();
    }

    async function notifyHost(action, payload) {
      if (typeof options.refresh !== 'function') return;
      try {
        await options.refresh({ action: action, payload: payload || {} });
      } catch (error) {
        setNotice('宿主刷新失败：' + errorText(error), 'error');
      }
    }

    function actionButton(label, action, payload, section, variant, disabled) {
      return button(label, async function () {
        try {
          await handleAction(action, payload || {}, section || 'library', variant || 'secondary');
        } catch (error) {
          setNotice(errorText(error), 'error');
        }
      }, variant || 'secondary', disabled);
    }

    async function handleAction(action, payload, section, variant) {
      const intercepted = await navigate(section, payload);
      if (intercepted) {
        if (MUTATING_ACTIONS.has(action)) await notifyHost(action, payload);
        return;
      }

      if (action === 'refresh') {
        await refresh();
        return;
      }
      if (action === 'upload_binary' || action === 'create_template' || action === 'sync_catalog') {
        await withToolbox(async function () {
          const fn = {
            upload_binary: window.toolboxUploadBinary,
            create_template: window.toolboxCreateTemplate,
            sync_catalog: window.toolboxSyncReferenceCatalog,
          }[action];
          if (typeof fn !== 'function') throw new Error('未接线：toolbox.js 缺少 ' + action);
          await fn();
        });
      } else if (action === 'edit_template') {
        await withToolbox(async function () {
          if (typeof window.openEditTemplateModal !== 'function') throw new Error('未接线：缺少 openEditTemplateModal');
          window.openEditTemplateModal(payload.template_id);
        });
      } else if (action === 'create_task_from_template') {
        if (typeof window.scOpenWizard !== 'function') throw new Error('未接线：请加载 scheduler-wizard.js');
        window.scOpenWizard({
          name: '运行 ' + String(payload.name || '模板'),
          runtime: payload.runtime || 'shell',
          script_source: 'tool_option',
          execution_source: 'script_template',
          template_id: payload.template_id,
          _tool_option_id: payload.template_id,
          source_snapshot: payload.template || {},
          schedule_type: 'none',
        });
      } else if (action === 'verify_package' || action === 'upload_artifact' || action === 'distribute_package') {
        await withToolbox(async function () {
          const fn = {
            verify_package: window.toolboxVerify,
            upload_artifact: window.openEditBinaryModal,
            distribute_package: window.openDistributeModal,
          }[action];
          if (typeof fn !== 'function') throw new Error('未接线：toolbox.js 缺少 ' + action);
          if (action === 'distribute_package') fn(payload.package_id, 'binary');
          else await fn(payload.package_id);
        });
      } else if (action === 'retry_failed') {
        const record = payload.record || {};
        const hasArtifactId = record.artifact_id !== null && record.artifact_id !== undefined &&
          String(record.artifact_id).trim() !== '';
        if (!record.package_id || !hasArtifactId || !payload.cluster_name || !payload.namespace || !payload.pod_name) {
          await withToolbox(function () {
            if (typeof window.toolboxOpenBatchDistribute !== 'function') throw new Error('未接线：缺少 toolboxOpenBatchDistribute');
            window.toolboxOpenBatchDistribute();
            setNotice('历史记录缺少工具包、原 artifact_id 或完整 Pod 目标，已打开批量分发表单，请重新选择制品和目标。', 'info');
          });
          return;
        }
        if (!window.confirm('确认向 ' + payload.target + ' 重新分发 ' + String(record.package_name || record.package_id) + '？')) return;
        const retryResult = checkedApiResult(await apiPost('/tasks/batch-distribute', {
          tool_ids: [record.package_id],
          artifact_id: record.artifact_id,
          targets: [{
            cluster_name: payload.cluster_name,
            namespace: payload.namespace,
            pod_name: payload.pod_name,
            container_name: payload.container_name || '',
          }],
          target_type: 'pods',
          install_path: payload.install_path,
        }));
        const results = arrayField(retryResult, 'results', '批量分发');
        const failed = results.filter(function (item) { return item.status !== 'success'; });
        if (failed.length) {
          throw new Error('重试仍有失败：' + failed.map(function (item) {
            return String(item.pod_name || payload.pod_name) + '（' + String(item.error || item.status || '未知错误') + '）';
          }).join('；'));
        }
        setNotice('历史失败目标已通过现有批量分发接口重试成功。', 'success');
      } else if (action === 'batch_distribute' || action === 'probe_pod') {
        await withToolbox(async function () {
          if (typeof window.toolboxOpenBatchDistribute !== 'function') throw new Error('未接线：缺少 toolboxOpenBatchDistribute');
          window.toolboxOpenBatchDistribute();
        });
      } else if (action === 'distribution_history') {
        if (typeof window.openDistributeHistory !== 'function') throw new Error('未接线：缺少 openDistributeHistory');
        window.openDistributeHistory();
      } else if (action === 'cleanup_record') {
        if (!window.confirm('确认清理 ' + String(payload.target || '目标 Pod') + ' 上的 ' + String(payload.install_path || '工具文件') + '？')) return;
        const result = await apiPost('/toolbox/cleanup-pod', {
          cluster_name: payload.cluster_name,
          namespace: payload.namespace,
          pod_name: payload.pod_name,
          container_name: payload.container_name,
          install_path: payload.install_path,
        });
        if (result && result.ok === false) throw new Error(result.error || '清理失败');
        setNotice('已通过现有 cleanup-pod 受控接口完成清理。', 'success');
      } else if (action === 'create_task') {
        if (typeof window.scOpenWizard !== 'function') throw new Error('未接线：请加载 scheduler-wizard.js');
        window.scOpenWizard(payload.task || {});
      } else if (action === 'run_task') {
        if (typeof window.scRunTask === 'function') {
          await window.scRunTask(payload.task_id);
        } else {
          const result = await apiPost('/tasks/definitions/' + encodeURIComponent(payload.task_id) + '/run', {});
          if (!result || result.ok === false) throw new Error((result && result.error) || '任务执行失败');
          setNotice('任务已通过现有 Task Center 执行接口触发。', 'success');
        }
      } else if (action === 'edit_task') {
        if (typeof window.scEditTask !== 'function') throw new Error('未接线：缺少 scEditTask');
        await window.scEditTask(payload.task_id);
      } else if (action === 'view_task_runs') {
        if (typeof window.scViewRuns !== 'function') throw new Error('未接线：缺少 scViewRuns');
        await window.scViewRuns(payload.task_id);
      } else if (action === 'toggle_schedule') {
        if (typeof window.scToggleSchedule === 'function') {
          await window.scToggleSchedule(payload.schedule_id, payload.status);
        } else {
          const result = await apiPut('/tasks/schedules/' + encodeURIComponent(payload.schedule_id), { status: payload.status });
          if (!result || result.ok === false) throw new Error((result && result.error) || '调度状态更新失败');
        }
      } else if (action === 'view_run') {
        if (typeof window.scViewRunDetail !== 'function') throw new Error('未接线：缺少 scViewRunDetail');
        await window.scViewRunDetail(payload.run_id);
      } else if (action === 'reload_artifacts') {
        await loadArtifacts(payload.run_id);
      } else {
        throw new Error('未接线的生命周期操作：' + action);
      }

      if (MUTATING_ACTIONS.has(action)) {
        await refresh();
        await notifyHost(action, payload);
      }
    }

    function listPanel(title, subtitle, children) {
      return make('div', { class: 'tlc-list-panel' },
        make('div', { class: 'tlc-list-heading' },
          make('h3', { text: title }),
          make('span', { text: subtitle }),
        ),
        children,
      );
    }

    function renderCatalog() {
      const data = state.catalog;
      const templates = data ? arrayField(data, 'templates', 'canonical 工具库') : [];
      const summary = make('div', { class: 'tlc-metrics', 'aria-label': 'canonical 工具库统计' },
        metric('total_records · 历史原始行数', data && data.total_records, '搜索范围内的历史记录，包含重复种子'),
        metric('total · canonical 去重组数', data && data.total, '每个稳定模板只返回一条 canonical 记录'),
        metric('legacy_duplicate_count · 历史重复行数', data && data.legacy_duplicate_count, '原始行数减 canonical 组数；历史行保留，不删除'),
      );
      const toolbar = make('div', { class: 'tlc-library-toolbar' },
        make('label', { class: 'tlc-search-label' },
          make('span', { text: '搜索 canonical 模板' }),
          make('input', {
            type: 'search', value: state.query, name: '', autocomplete: 'off',
            autocorrect: 'off', autocapitalize: 'off', spellcheck: 'false',
            'data-lpignore': 'true', 'data-1p-ignore': 'true', 'data-bwignore': 'true',
            'data-form-type': 'other', 'aria-label': '搜索 canonical 模板',
            placeholder: '名称、说明或运行时',
          }),
        ),
        actionButton('刷新工具库', 'refresh', {}, 'library', 'secondary'),
      );
      toolbar.querySelector('input').addEventListener('input', function (event) {
        state.query = event.target.value;
        if (searchTimer) clearTimeout(searchTimer);
        searchTimer = setTimeout(function () {
          state.page = 1;
          loadCatalog();
        }, 250);
      });

      let body;
      if (state.catalogStatus === 'loading') {
        body = stateMessage('loading');
      } else if (state.catalogStatus === 'error') {
        body = make('div', null,
          stateMessage('error', state.catalogError),
          actionButton('重试工具库', 'refresh', {}, 'library', 'secondary'),
        );
      } else if (!templates.length) {
        body = stateMessage('empty', '', state.query ? '未找到匹配的 canonical 模板。' : 'canonical 工具库当前为空。');
      } else {
        body = make('div', { class: 'tlc-card-grid' }, templates.map(function (template) {
          const duplicateCount = template.duplicate_count;
          return make('article', { class: 'tlc-card' },
            make('div', { class: 'tlc-card-top' },
              make('h3', { text: template.name || '未命名模板' }),
              make('span', { class: 'tlc-badge is-' + statusClass(template.review_status), text: template.review_status || '状态未返回' }),
            ),
            make('p', { class: 'tlc-description', text: template.description || '暂无模板说明' }),
            make('dl', { class: 'tlc-facts' },
              make('div', null, make('dt', { text: '运行时' }), make('dd', { text: template.runtime || '暂无接口数据' })),
              make('div', null, make('dt', { text: '模板 ID' }), make('dd', { text: template.id === undefined ? '暂无接口数据' : String(template.id) })),
              make('div', null, make('dt', { text: '组内历史行数' }), make('dd', { text: metricValue(duplicateCount) })),
            ),
            make('div', { class: 'tlc-actions' },
              actionButton('编辑模板', 'edit_template', { template_id: template.id, template: template }, 'intake'),
              actionButton('从此模板创建任务', 'create_task_from_template', {
                template_id: template.id, name: template.name, runtime: template.runtime, template: template,
              }, 'execution', 'primary'),
            ),
          );
        }));
      }

      const total = data && Number(data.total);
      const pageCount = Number.isFinite(total) && total > 0 ? Math.max(1, Math.ceil(total / state.pageSize)) : null;
      const pageLabel = pageCount === null
        ? '分页总数暂无接口数据'
        : '第 ' + metricValue(data.page) + ' / ' + metricValue(pageCount) + ' 页';
      const pager = make('div', { class: 'tlc-pager' },
        make('span', { text: pageLabel }),
        button('上一页', function () { if (state.page > 1) { state.page -= 1; loadCatalog(); } }, 'secondary', state.page <= 1),
        button('下一页', function () {
          if (pageCount !== null && state.page < pageCount) { state.page += 1; loadCatalog(); }
        }, 'secondary', pageCount === null || state.page >= pageCount),
      );

      renderRegion('library', make('div', null,
        make('div', { class: 'tlc-explainer' },
          make('strong', { text: 'canonical 是视图去重，不是数据迁移' }),
          make('span', { text: 'total_records 统计历史原始行；total 统计去重后的模板组；legacy_duplicate_count 是二者差值。历史重复行继续保留，本组件不提供删除入口。' }),
        ),
        summary, toolbar, body, pager,
      ), state.catalogStatus === 'loading');
    }

    function packageReadiness(pkg) {
      if (!Array.isArray(pkg.artifacts)) return '制品清单暂无接口数据';
      if (!pkg.artifacts.length) return '制品清单为空';
      const ready = pkg.artifacts.filter(function (artifact) { return Boolean(artifact.file_path); }).length;
      return '已上传制品 ' + ready + ' / ' + pkg.artifacts.length + '（按接口清单）';
    }

    function renderPackages() {
      let content;
      if (state.packagesStatus === 'loading') content = stateMessage('loading');
      else if (state.packagesStatus === 'error') content = stateMessage('error', state.packagesError);
      else {
        const packages = arrayField(state.packages, 'packages', '工具包');
        content = packages.length ? make('div', { class: 'tlc-card-grid' }, packages.map(function (pkg) {
          return make('article', { class: 'tlc-card' },
            make('div', { class: 'tlc-card-top' },
              make('h3', { text: pkg.name || '未命名工具包' }),
              make('span', { class: 'tlc-badge is-' + statusClass(pkg.status), text: pkg.status || '状态未返回' }),
            ),
            make('p', { class: 'tlc-description', text: pkg.description || '暂无工具包说明' }),
            make('dl', { class: 'tlc-facts' },
              make('div', null, make('dt', { text: '安装路径' }), make('dd', { text: pkg.install_path || '暂无接口数据' })),
              make('div', null, make('dt', { text: '制品就绪度' }), make('dd', { text: packageReadiness(pkg) })),
            ),
            make('div', { class: 'tlc-actions' },
              actionButton('校验制品', 'verify_package', { package_id: pkg.id, package: pkg }, 'intake'),
              actionButton('上传 / 补齐制品', 'upload_artifact', { package_id: pkg.id, package: pkg }, 'intake'),
              actionButton('分发到 Pod', 'distribute_package', { package_id: pkg.id, package: pkg }, 'distribution', 'primary'),
            ),
          );
        })) : stateMessage('empty', '', '暂无工具包。可通过上方上传或同步参考目录登记。');
      }
      renderRegion('intake', make('div', null,
        make('div', { class: 'tlc-stage-grid' },
          make('article', { class: 'tlc-stage-card' },
            make('span', { class: 'tlc-step', text: '02' }),
            make('h3', { text: '上传与创建' }),
            make('p', { text: '二进制工具上传到现有工具包上传接口；脚本模板进入 canonical 工具库。' }),
            make('div', { class: 'tlc-actions' },
              actionButton('上传二进制工具', 'upload_binary', { endpoint: 'POST /api/tasks/tool-packages/upload' }, 'intake', 'primary'),
              actionButton('新建脚本模板', 'create_template', { endpoint: 'POST /api/tasks/script-templates' }, 'intake'),
            ),
          ),
          make('article', { class: 'tlc-stage-card' },
            make('span', { class: 'tlc-step', text: '03' }),
            make('h3', { text: '校验与参考目录' }),
            make('p', { text: '校验沿用 toolboxVerify；参考目录同步可能下载文件，只有用户点击后才执行。' }),
            make('div', { class: 'tlc-actions' },
              actionButton('同步参考工具目录', 'sync_catalog', { endpoint: 'POST /api/tasks/tool-packages/catalog/sync' }, 'intake'),
            ),
          ),
        ),
        listPanel('已登记工具包', 'GET /api/tasks/tool-packages · 当前接口返回值', content),
      ), state.packagesStatus === 'loading');
    }

    function distributionPayload(record) {
      return {
        record: record,
        cluster_name: record.target_cluster,
        namespace: record.target_namespace,
        pod_name: record.target_pod,
        container_name: record.target_container,
        install_path: record.install_path,
        target: [record.target_cluster, record.target_namespace, record.target_pod].filter(Boolean).join(' / '),
      };
    }

    function renderDistributions() {
      let content;
      if (state.distributionsStatus === 'loading') content = stateMessage('loading');
      else if (state.distributionsStatus === 'error') content = stateMessage('error', state.distributionsError);
      else {
        const records = arrayField(state.distributions, 'distributions', '分发历史');
        content = records.length ? make('div', { class: 'tlc-table-wrap', tabindex: '0', role: 'region', 'aria-label': '可横向滚动的数据表' },
          make('table', { class: 'tlc-table' },
            make('thead', null, make('tr', null,
              make('th', { text: '工具 / 目标' }), make('th', { text: '状态' }),
              make('th', { text: '安装路径' }), make('th', { text: '操作' }),
            )),
            make('tbody', null, records.map(function (record) {
              const payload = distributionPayload(record);
              const canCleanup = record.status === 'success' && Boolean(record.install_path);
              return make('tr', null,
                make('td', null,
                  make('strong', { text: record.package_name || record.tool_name || '工具名未返回' }),
                  make('span', { class: 'tlc-cell-sub', text: payload.target || '目标未返回' }),
                ),
                make('td', null, make('span', { class: 'tlc-badge is-' + statusClass(record.status), text: record.status || '状态未返回' })),
                make('td', null, make('code', { text: record.install_path || '暂无接口数据' })),
                make('td', null, make('div', { class: 'tlc-actions' },
                  canCleanup ? actionButton('清理此记录', 'cleanup_record', payload, 'governance') : null,
                  record.status === 'failed' ? actionButton('重试 / 重新选择目标', 'retry_failed', payload, 'distribution') : null,
                )),
              );
            })),
          ),
        ) : stateMessage('empty', '', '暂无分发记录。');
      }
      renderRegion('distribution', make('div', null,
        make('div', { class: 'tlc-stage-grid' },
          make('article', { class: 'tlc-stage-card' },
            make('span', { class: 'tlc-step', text: '04' }),
            make('h3', { text: '单个与批量分发' }),
            make('p', { text: '从工具包卡片选择系统制品和 Pod；批量分发与失败重试沿用 toolbox.js，不另建重试引擎。' }),
            make('div', { class: 'tlc-actions' },
              actionButton('打开批量分发', 'batch_distribute', { endpoint: 'POST /api/tasks/batch-distribute' }, 'distribution', 'primary'),
              actionButton('打开发布历史', 'distribution_history', { endpoint: 'GET /api/tasks/tool-packages/distributions' }, 'distribution'),
            ),
          ),
          make('article', { class: 'tlc-stage-card' },
            make('span', { class: 'tlc-step', text: '05' }),
            make('h3', { text: 'Pod 环境探测' }),
            make('p', { text: '探测架构、libc 与 /tmp 余量需要明确目标。将在现有批量分发表单中选择 Pod 后预览，不自动连接集群。' }),
            make('code', { class: 'tlc-endpoint', text: 'POST /api/toolbox/probe-pod' }),
            make('div', { class: 'tlc-actions' }, actionButton('选择目标并探测', 'probe_pod', { endpoint: 'POST /api/toolbox/probe-pod' }, 'distribution')),
          ),
        ),
        listPanel('最近分发记录', 'GET /api/tasks/tool-packages/distributions?limit=20&offset=0', content),
      ), state.distributionsStatus === 'loading');
    }

    function renderTasks() {
      let content;
      if (state.tasksStatus === 'loading') content = stateMessage('loading');
      else if (state.tasksStatus === 'error') content = stateMessage('error', state.tasksError);
      else {
        const tasks = arrayField(state.tasks, 'tasks', '任务定义');
        content = tasks.length ? make('div', { class: 'tlc-card-grid' }, tasks.map(function (task) {
          const params = task.params && typeof task.params === 'object' ? task.params : {};
          return make('article', { class: 'tlc-card' },
            make('div', { class: 'tlc-card-top' },
              make('h3', { text: task.name || '未命名任务' }),
              make('span', { class: 'tlc-badge is-' + statusClass(task.status), text: task.status || '状态未返回' }),
            ),
            make('p', { class: 'tlc-description', text: params.description || task.description || '暂无任务说明' }),
            make('dl', { class: 'tlc-facts' },
              make('div', null, make('dt', { text: '来源' }), make('dd', { text: params.execution_source || task.execution_source || '暂无接口数据' })),
              make('div', null, make('dt', { text: '执行位置' }), make('dd', { text: task.execution_mode || '暂无接口数据' })),
            ),
            make('div', { class: 'tlc-actions' },
              actionButton('立即执行', 'run_task', { task_id: task.id, task: task }, 'execution', 'primary', task.status !== 'active'),
              actionButton('编辑任务', 'edit_task', { task_id: task.id, task: task }, 'execution'),
              actionButton('查看运行记录', 'view_task_runs', { task_id: task.id, task: task }, 'artifacts'),
            ),
          );
        })) : stateMessage('empty', '', '暂无任务定义。执行与定时都从现有 Task Center 任务向导创建。');
      }
      renderRegion('tasks', content, state.tasksStatus === 'loading');
    }

    function renderSchedules() {
      let content;
      if (state.schedulesStatus === 'loading') content = stateMessage('loading');
      else if (state.schedulesStatus === 'error') content = stateMessage('error', state.schedulesError);
      else {
        const schedules = arrayField(state.schedules, 'schedules', '调度');
        content = schedules.length ? make('div', { class: 'tlc-table-wrap', tabindex: '0', role: 'region', 'aria-label': '可横向滚动的数据表' },
          make('table', { class: 'tlc-table' },
            make('thead', null, make('tr', null,
              make('th', { text: '调度' }), make('th', { text: '固定间隔' }),
              make('th', { text: '下次运行' }), make('th', { text: '操作' }),
            )),
            make('tbody', null, schedules.map(function (schedule) {
              return make('tr', null,
                make('td', null,
                  make('strong', { text: schedule.name || '未命名调度' }),
                  make('span', { class: 'tlc-cell-sub', text: '任务 ID ' + metricValue(schedule.task_id) }),
                ),
                make('td', null, make('span', { class: 'tlc-badge is-' + statusClass(schedule.status), text: schedule.status || '状态未返回' }),
                  make('span', { class: 'tlc-cell-sub', text: schedule.interval_seconds === undefined ? '间隔暂无接口数据' : schedule.interval_seconds + ' 秒' })),
                make('td', { text: schedule.next_run_at || '暂无接口数据' }),
                make('td', null, actionButton(schedule.status === 'active' ? '暂停' : '恢复', 'toggle_schedule', {
                  schedule_id: schedule.id, schedule: schedule, status: schedule.status === 'active' ? 'paused' : 'active',
                }, 'execution')),
              );
            })),
          ),
        ) : stateMessage('empty', '', '暂无调度。当前仅支持固定 interval_seconds，不支持 Cron。');
      }
      renderRegion('schedules', content, state.schedulesStatus === 'loading');
    }

    function renderExecution() {
      renderRegion('execution', make('div', null,
        make('div', { class: 'tlc-stage-grid' },
          make('article', { class: 'tlc-stage-card' },
            make('span', { class: 'tlc-step', text: '06' }),
            make('h3', { text: '任务定义与执行' }),
            make('p', { text: '立即执行沿用 scRunTask 的预检与治理链；服务端仍会再次校验，run_id 由 Task Center 产生。' }),
            make('code', { class: 'tlc-endpoint', text: 'POST /api/tasks/definitions/{task_id}/run' }),
            make('div', { class: 'tlc-actions' }, actionButton('新建任务定义', 'create_task', { task: {} }, 'execution', 'primary')),
          ),
          make('article', { class: 'tlc-stage-card' },
            make('span', { class: 'tlc-step', text: '07' }),
            make('h3', { text: '固定间隔调度' }),
            make('p', { text: '调度创建、暂停与恢复沿用现有 Task Center；不实现 Cron，也不在本组件启动调度器。' }),
            make('code', { class: 'tlc-endpoint', text: 'GET/POST /api/tasks/schedules · PUT /api/tasks/schedules/{id}' }),
            make('div', { class: 'tlc-actions' }, actionButton('创建间隔调度', 'create_task', { task: { schedule_type: 'interval', interval_seconds: 3600 } }, 'execution')),
          ),
        ),
        listPanel('任务定义', 'GET /api/tasks/definitions · 接口未提供总数时只描述当前返回值', regions.tasks),
        listPanel('调度', 'GET /api/tasks/schedules · 固定 interval_seconds', regions.schedules),
      ));
    }

    function renderArtifacts() {
      const runs = state.runs && Array.isArray(state.runs.runs) ? state.runs.runs : [];
      const select = make('select', { class: 'tlc-select', 'aria-label': '选择运行记录', disabled: !runs.length || state.runsStatus !== 'ready' });
      runs.forEach(function (run) {
        const runId = run.id || run.run_id;
        if (runId === null || runId === undefined) return;
        select.appendChild(make('option', { value: String(runId) }, (run.task_name || '运行') + ' · ' + String(runId) + ' · ' + (run.status || '状态未返回')));
      });
      if (state.selectedRunId) select.value = state.selectedRunId;
      select.addEventListener('change', function () { loadArtifacts(select.value); });

      let body;
      if (state.runsStatus === 'error') body = stateMessage('error', state.runsError);
      else if (state.runsStatus === 'loading') body = stateMessage('loading');
      else if (!runs.length) body = stateMessage('empty', '', '暂无运行记录。执行任务后才能查看日志与产物。');
      else if (state.artifactsStatus === 'loading') body = stateMessage('loading');
      else if (state.artifactsStatus === 'error') body = make('div', null,
        stateMessage('error', state.artifactsError),
        actionButton('重试产物清单', 'reload_artifacts', { run_id: state.selectedRunId }, 'artifacts'),
      );
      else if (state.artifactsStatus === 'ready') {
        const artifacts = arrayField(state.artifacts, 'artifacts', '运行产物');
        body = artifacts.length ? make('div', { class: 'tlc-table-wrap', tabindex: '0', role: 'region', 'aria-label': '可横向滚动的数据表' },
          make('table', { class: 'tlc-table' },
            make('thead', null, make('tr', null, make('th', { text: '产物' }), make('th', { text: '大小' }), make('th', { text: '操作' }))),
            make('tbody', null, artifacts.map(function (artifact) {
              const href = safeArtifactUrl(state.selectedRunId, artifact);
              const download = make('a', {
                class: 'tlc-button tlc-button-secondary', href: href || '#',
                download: '', target: '_blank', rel: 'noopener noreferrer', 'aria-disabled': href ? 'false' : 'true',
              }, '下载产物');
              if (!href) {
                download.removeAttribute('href');
                download.setAttribute('tabindex', '-1');
              }
              const logDownload = make('a', {
                class: 'tlc-button tlc-button-secondary', target: '_blank', download: '', rel: 'noopener noreferrer',
                href: '/api/tasks/runs/' + encodeURIComponent(state.selectedRunId) + '/logs/download',
              }, '下载运行日志');
              return make('tr', null,
                make('td', null,
                  make('strong', { text: artifact.file_name || artifact.name || '未命名产物' }),
                  make('span', { class: 'tlc-cell-sub', text: artifact.relative_path || artifact.path || '路径未返回' }),
                ),
                make('td', { text: artifact.file_size === undefined ? '暂无接口数据' : metricValue(artifact.file_size) + ' 字节' }),
                make('td', null, make('div', { class: 'tlc-actions' },
                  download,
                  actionButton('查看运行详情', 'view_run', { run_id: state.selectedRunId, run: runs.find(function (run) { return String(run.id || run.run_id) === String(state.selectedRunId); }) }, 'artifacts'),
                  logDownload,
                )),
              );
            })),
          ),
        ) : stateMessage('empty', '', '该 run 暂无产物。工具可将报告、JSON、HTML 或压缩包写入 TASK_OUTPUT_DIR。');
      } else body = stateMessage('empty', '', '请选择运行记录以加载真实产物清单。');

      renderRegion('artifacts', make('div', null,
        make('div', { class: 'tlc-artifact-toolbar' },
          make('label', null, make('span', { text: '运行记录' }), select),
          actionButton('加载产物', 'reload_artifacts', { run_id: state.selectedRunId }, 'artifacts', 'primary', !state.selectedRunId),
        ),
        make('p', { class: 'tlc-boundary', text: '产物按 run_id 隔离；下载地址只接受现有 /api/tasks/runs/ 路径。产物解析能力不等同于文件存在，火焰图与 JFR 不伪造分析结论。' }),
        body,
      ), state.artifactsStatus === 'loading');
    }

    function unavailableCard(title, description) {
      return make('article', { class: 'tlc-stage-card is-unavailable' },
        make('span', { class: 'tlc-badge is-neutral', text: '暂无接口' }),
        make('h3', { text: title }),
        make('p', { text: description }),
      );
    }

    function renderGovernance() {
      renderRegion('governance', make('div', null,
        make('div', { class: 'tlc-stage-grid' },
          unavailableCard('责任人 / 所有者', '当前读取范围没有生命周期责任人 API；不根据创建者字段伪造完整所有权视图。'),
          unavailableCard('审批流', '当前没有独立的工具生命周期审批 API；执行风险确认仍由 Task Center 治理链负责。'),
          unavailableCard('产物保留周期', '当前没有产物 TTL / 保留策略 API；不展示虚构的天数或自动清理状态。'),
          unavailableCard('产物删除', '当前没有 run artifact 删除 API；下载与日志保留沿用 Task Center 现状。'),
        ),
        make('article', { class: 'tlc-stage-card' },
          make('span', { class: 'tlc-step', text: '12' }),
          make('h3', { text: '已接线的治理动作' }),
          make('p', { text: 'Pod 工具清理调用受控 cleanup-pod 接口；失败批次重试跳回现有批量分发结果页。删除 canonical 历史模板不是治理动作，本组件不提供。' }),
          make('code', { class: 'tlc-endpoint', text: 'POST /api/toolbox/cleanup-pod' }),
          make('div', { class: 'tlc-actions' },
            actionButton('前往分发记录清理', 'distribution_history', {}, 'governance', 'primary'),
            actionButton('打开当前批次重试', 'retry_failed', { endpoint: 'POST /api/tasks/batch-distribute' }, 'governance'),
          ),
        ),
      ));
    }

    function renderAll() {
      renderCatalog();
      renderPackages();
      renderDistributions();
      renderTasks();
      renderSchedules();
      renderExecution();
      renderArtifacts();
      renderGovernance();
    }

    function renderResource(name) {
      if (name === 'packages') renderPackages();
      else if (name === 'distributions') renderDistributions();
      else if (name === 'tasks') renderTasks();
      else if (name === 'schedules') renderSchedules();
      else if (name === 'runs') renderArtifacts();
    }

    async function loadCatalog() {
      const token = ++catalogSequence;
      state.catalogStatus = 'loading';
      state.catalogError = '';
      state.catalog = null;
      renderCatalog();
      const params = { view: 'canonical', page: state.page, page_size: state.pageSize };
      if (state.query.trim()) params.q = state.query.trim();
      try {
        const data = await apiGet('/tasks/script-templates', params);
        if (destroyed || token !== catalogSequence) return;
        arrayField(data, 'templates', 'canonical 工具库');
        state.catalog = data;
        if (Number.isFinite(Number(data.page)) && Number(data.page) > 0) state.page = Number(data.page);
        state.catalogStatus = 'ready';
      } catch (error) {
        if (destroyed || token !== catalogSequence) return;
        state.catalogStatus = 'error';
        state.catalogError = errorText(error);
      }
      renderCatalog();
    }

    async function loadCollection(name, path, params, arrayName, label) {
      state[name + 'Sequence'] = Number.isFinite(state[name + 'Sequence']) ? state[name + 'Sequence'] + 1 : 1;
      const token = state[name + 'Sequence'];
      state[name + 'Status'] = 'loading';
      state[name + 'Error'] = '';
      state[name] = null;
      renderResource(name);
      try {
        const data = await apiGet(path, params || {});
        if (!isCurrent(name, token)) return;
        arrayField(data, arrayName, label);
        state[name] = data;
        state[name + 'Status'] = 'ready';
      } catch (error) {
        if (!isCurrent(name, token)) return;
        state[name + 'Status'] = 'error';
        state[name + 'Error'] = errorText(error);
      }
      renderResource(name);
    }

    async function loadArtifacts(runId) {
      const token = ++artifactSequence;
      state.selectedRunId = runId || '';
      state.artifactsStatus = 'idle';
      state.artifactsError = '';
      state.artifacts = null;
      renderArtifacts();
      if (!runId) return;
      state.artifactsStatus = 'loading';
      renderArtifacts();
      try {
        const data = await apiGet('/tasks/runs/' + encodeURIComponent(runId) + '/artifacts', {});
        if (destroyed || token !== artifactSequence) return;
        arrayField(data, 'artifacts', '运行产物');
        state.artifacts = data;
        state.artifactsStatus = 'ready';
      } catch (error) {
        if (destroyed || token !== artifactSequence) return;
        state.artifactsStatus = 'error';
        state.artifactsError = errorText(error);
      }
      renderArtifacts();
    }

    async function refresh() {
      if (destroyed) return;
      const token = ++refreshSequence;
      const previousRunId = state.selectedRunId;
      await Promise.all([
        loadCatalog(),
        loadCollection('packages', '/tasks/tool-packages', {}, 'packages', '工具包'),
        loadCollection('distributions', '/tasks/tool-packages/distributions', { limit: 20, offset: 0 }, 'distributions', '分发历史'),
        loadCollection('tasks', '/tasks/definitions', {}, 'tasks', '任务定义'),
        loadCollection('schedules', '/tasks/schedules', {}, 'schedules', '调度'),
        loadCollection('runs', '/tasks/runs', { limit: 50 }, 'runs', '运行记录'),
      ]);
      if (destroyed || token !== refreshSequence) return;
      const runs = state.runs && Array.isArray(state.runs.runs) ? state.runs.runs : [];
      const selected = runs.some(function (run) { return String(run.id || run.run_id) === String(previousRunId); });
      const firstRunId = selected ? previousRunId : (runs.length ? String(runs[0].id || runs[0].run_id || '') : '');
      await loadArtifacts(firstRunId);
    }

    function renderShell() {
      root = make('section', {
        class: 'toolbox-lifecycle',
        'data-lifecycle-root': '',
        'aria-label': '工具生命周期工作台',
      });
      const nav = make('nav', { class: 'tlc-nav', 'aria-label': '工具生命周期六段导航' });
      SECTIONS.forEach(function (section) {
        const navButton = button(section.label, function () { activate(section.key); });
        navButton.classList.add('tlc-nav-button');
        navButton.setAttribute('data-lifecycle-nav', section.key);
        navButton.appendChild(make('span', { class: 'tlc-nav-hint', text: section.hint }));
        navButtons[section.key] = navButton;
        nav.appendChild(navButton);
      });

      root.appendChild(make('header', { class: 'tlc-header' },
        make('div', null,
          make('span', { class: 'tlc-eyebrow', text: 'TOOL LIFECYCLE / EXISTING RUNTIME' }),
          make('h1', { text: '工具生命周期工作台' }),
          make('p', { text: '工具库 → 上传/校验 → 分发 → 执行/定时 → 运行产物 → 生命周期治理。所有动作接线到现有工具箱与 Task Center。' }),
        ),
        actionButton('刷新全部真实数据', 'refresh', {}, state.activeSection, 'primary'),
      ));
      root.appendChild(nav);
      const main = make('main', { class: 'tlc-main' });
      SECTIONS.forEach(function (section) {
        const sectionNode = make('section', {
          class: 'tlc-section',
          'data-lifecycle-section': section.key,
          'aria-label': section.label,
        });
        sectionNode.appendChild(make('div', { class: 'tlc-section-heading' },
          make('h2', { text: section.label }),
          make('span', { text: section.hint }),
        ));
        ['library', 'intake', 'distribution', 'tasks', 'schedules', 'execution', 'artifacts', 'governance'].forEach(function (name) {
          if ((name === 'tasks' || name === 'schedules') ? section.key !== 'execution' : name !== section.key) return;
          const region = make('div', { class: 'tlc-region', 'data-lifecycle-region': name, 'aria-busy': 'true', role: 'region' });
          region.setAttribute('aria-label', name);
          regions[name] = region;
          sectionNode.appendChild(region);
        });
        sectionNodes[section.key] = sectionNode;
        main.appendChild(sectionNode);
      });
      root.appendChild(main);
      notice = make('div', { class: 'tlc-notice', role: 'status', 'aria-live': 'polite', 'aria-atomic': 'true' });
      root.appendChild(notice);
      mount.replaceChildren(root);
      activate('library');
      renderAll();
    }

    function destroy() {
      destroyed = true;
      catalogSequence += 1;
      artifactSequence += 1;
      refreshSequence += 1;
      if (searchTimer) clearTimeout(searchTimer);
      if (root && root.parentNode === mount) mount.replaceChildren();
      instances.delete(mount);
    }

    renderShell();
    const handle = { refresh: refresh, navigate: navigate, destroy: destroy };
    instances.set(mount, handle);
    await refresh();
    return handle;
  };
}());
