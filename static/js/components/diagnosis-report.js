var DIAGNOSIS_REPORT_EXECUTION_STATUSES = Object.freeze({
  success: { key: 'success', text: '成功' },
  completed: { key: 'success', text: '成功' },
  failed: { key: 'failed', text: '失败' },
  partial: { key: 'partial', text: '部分成功' },
  running: { key: 'running', text: '执行中' },
  cancelled: { key: 'cancelled', text: '已取消' },
  pending: { key: 'pending', text: '等待中' },
  unknown: { key: 'unknown', text: '未知' }
});

var DIAGNOSIS_REPORT_LIFECYCLE_STATUSES = Object.freeze({
  not_generated: { key: 'not_generated', text: '尚未生成报告' },
  generating: { key: 'generating', text: '报告生成中' },
  generated: { key: 'generated', text: '报告已生成' },
  failed: { key: 'failed', text: '报告生成失败' },
  unknown: { key: 'unknown', text: '报告状态未知' }
});

function diagnosisReportStatus(value, lifecycle) {
  var key = typeof value === 'string' ? value.trim().toLowerCase() : '';
  var statuses = lifecycle ? DIAGNOSIS_REPORT_LIFECYCLE_STATUSES : DIAGNOSIS_REPORT_EXECUTION_STATUSES;
  return statuses[key] || statuses.unknown;
}

function diagnosisReportSafeUrl(value, allowBlob) {
  if (typeof value !== 'string' || !value || value !== value.trim() || /[\u0000-\u001f\u007f]/.test(value)) return '';
  if (allowBlob && /^blob:(?:https?:\/\/|null\/)/i.test(value)) return value;
  if (/^https?:\/\//i.test(value)) {
    try {
      var parsed = new URL(value);
      return parsed.protocol === 'http:' || parsed.protocol === 'https:' ? value : '';
    } catch (_) {
      return '';
    }
  }
  if (/^\/(?!\/)/.test(value) || /^\.\.?\//.test(value)) return value;
  return '';
}

/**
 * diagnosis-report.js — 诊断报告展示组件
 *
 * 功能：
 * 1. 展示诊断执行结果（单步/多步骤/文件链接/AI 报告）
 * 2. 支持结果格式化（表格、Markdown、纯文本）
 * 3. 支持结果下载为文件
 * 4. 支持结果复制到剪贴板
 */
(function () {
  'use strict';

  // ════════════════════════════════════════════════════════════════════════
  // 公开 API
  // ════════════════════════════════════════════════════════════════════════

  /**
   * 展示诊断报告
   * @param {object} result - 执行结果对象
   * @param {object} [capability] - 能力元数据（可选）
   * @param {HTMLElement} [container] - 目标容器（默认 dcResultContainer）
   */
  window.diagReportShow = function (result, capability, container) {
    container = container || document.getElementById('dcResultContainer');
    if (!container) {
      console.warn('[diagReport] 目标容器不存在');
      return;
    }

    container.classList.add('visible');
    container.innerHTML = _renderReport(result, capability);

    // 滚动到结果区域
    container.scrollIntoView({ behavior: 'smooth', block: 'start' });
  };

  /**
   * 清除报告
   */
  window.diagReportClear = function (container) {
    container = container || document.getElementById('dcResultContainer');
    if (container) {
      container.classList.remove('visible');
      container.innerHTML = '';
    }
  };

  /**
   * 下载报告为文本文件
   */
  window.diagReportDownload = function (filename) {
    var container = document.getElementById('dcResultContainer');
    if (!container || !container.textContent.trim()) {
      if (typeof dcShowError === 'function') dcShowError('无可下载的内容');
      return;
    }

    var text = container.innerText;
    var blob = new Blob([text], { type: 'text/plain;charset=utf-8' });
    var url = URL.createObjectURL(blob);
    var safeBlobUrl = diagnosisReportSafeUrl(url, true);
    if (!safeBlobUrl) {
      URL.revokeObjectURL(url);
      if (typeof dcShowError === 'function') dcShowError('下载链接不可用');
      return;
    }
    var a = document.createElement('a');
    a.href = safeBlobUrl;
    a.download = filename || ('diagnosis-report-' + Date.now() + '.txt');
    a.click();
    URL.revokeObjectURL(url);
  };

  /**
   * 复制报告到剪贴板
   */
  window.diagReportCopy = function () {
    var container = document.getElementById('dcResultContainer');
    if (!container || !container.textContent.trim()) {
      if (typeof dcShowError === 'function') dcShowError('无内容可复制');
      return;
    }

    var text = container.innerText;
    if (navigator.clipboard) {
      navigator.clipboard.writeText(text).then(function () {
        if (typeof dcShowSuccess === 'function') dcShowSuccess('已复制到剪贴板');
      });
    } else {
      // 降级
      var ta = document.createElement('textarea');
      ta.value = text;
      document.body.appendChild(ta);
      ta.select();
      document.execCommand('copy');
      document.body.removeChild(ta);
      if (typeof dcShowSuccess === 'function') dcShowSuccess('已复制到剪贴板');
    }
  };

  // ════════════════════════════════════════════════════════════════════════
  // 渲染引擎
  // ════════════════════════════════════════════════════════════════════════

  function _renderReport (result, capability) {
    if (!result) {
      return '<div class="empty-state">无诊断结果</div>';
    }

    // 检测渲染模式
    var renderMode = result.render_mode || _detectMode(result, capability);

    var headerHtml = _renderHeader(result, capability);
    var bodyHtml = '';

    switch (renderMode) {
      case 'table':
        bodyHtml = _renderTable(result.structured_data || result);
        break;
      case 'file_link':
        bodyHtml = _renderFileLink(result.structured_data || result);
        break;
      case 'markdown':
        bodyHtml = _renderMarkdown(result.raw_output || result.message || '');
        break;
      case 'multi_step':
        bodyHtml = _renderMultiStep(result.steps || []);
        break;
      case 'scenario':
        bodyHtml = _renderScenarioResult(result, capability);
        break;
      default:
        bodyHtml = _renderText(result.raw_output || result.message || result);
    }

    var actionsHtml = '<div class="result-actions">'
      + '<button class="btn btn-secondary" onclick="diagReportDownload()">📄 下载报告</button>'
      + '<button class="btn btn-secondary" onclick="diagReportCopy()">📋 复制</button>'
      + '<button class="btn btn-primary" onclick="diagReportClear()">关闭</button>'
      + '</div>';

    return '<div class="diag-result">'
      + headerHtml
      + '<div class="report-body">' + bodyHtml + '</div>'
      + actionsHtml
      + '</div>';
  }

  function _renderHeader (result, capability) {
    var status = diagnosisReportStatus(result.status, false);
    var duration = result.duration_ms ? (result.duration_ms / 1000).toFixed(2) + 's' : '-';

    var progressInfo = '';
    if (result.completed_steps !== undefined && result.total_steps !== undefined) {
      progressInfo = '<span class="meta-item">进度: ' + _esc(String(result.completed_steps)) + '/' + _esc(String(result.total_steps)) + '</span>';
    }

    return '<div class="result-header">'
      + '<h3>' + _esc(capability ? capability.name : '诊断报告') + '</h3>'
      + '<div class="result-meta">'
      + '<span class="meta-item status-' + status.key + '">' + status.text + '</span>'
      + progressInfo
      + '<span class="meta-item">耗时: ' + duration + '</span>'
      + '</div>'
      + '</div>';
  }

  function _renderTable (data) {
    if (!data) return '<div class="empty-state">无结构化数据</div>';

    // 如果是数组
    if (Array.isArray(data)) {
      if (data.length === 0) return '<div class="empty-state">数据为空</div>';

      var headers = Object.keys(data[0]);
      var rows = data.map(function (row) {
        return '<tr>' + headers.map(function (h) {
          return '<td>' + _esc(String(row[h] != null ? row[h] : '')) + '</td>';
        }).join('') + '</tr>';
      }).join('');

      return '<div class="result-table-wrapper">'
        + '<table class="result-table">'
        + '<thead><tr>' + headers.map(function (h) { return '<th>' + _esc(h) + '</th>'; }).join('') + '</tr></thead>'
        + '<tbody>' + rows + '</tbody>'
        + '</table></div>';
    }

    // 对象转键值对
    return '<div style="padding:12px">' + _renderKvPairs(data) + '</div>';
  }

  function _renderFileLink (data) {
    if (typeof data === 'string') {
      var directUrl = diagnosisReportSafeUrl(data, false);
      return directUrl
        ? '<div class="file-links"><a href="' + _esc(directUrl) + '" class="file-link" target="_blank" rel="noopener noreferrer">📄 下载诊断报告</a></div>'
        : '<div class="file-links"><span class="file-link-disabled">下载链接不可用</span></div>';
    }

    if (data && data.file_path) {
      var fileUrl = diagnosisReportSafeUrl('/api/files/' + encodeURIComponent(data.file_path), false);
      return '<div class="file-links">'
        + '<a href="' + _esc(fileUrl) + '" class="file-link" target="_blank" rel="noopener noreferrer">'
        + '📄 ' + _esc(data.file_name || '诊断报告')
        + '</a>'
        + (data.file_size ? '<span class="file-size">' + _formatSize(data.file_size) + '</span>' : '')
        + '</div>';
    }

    return '<pre class="result-text">' + _esc(JSON.stringify(data, null, 2)) + '</pre>';
  }

  function _renderMarkdown (text) {
    if (!text) return '<div class="empty-state">无内容</div>';

    var html = _esc(text);
    // 代码块
    html = html.replace(/```(\w*)\n([\s\S]*?)```/g, '<pre class="result-output">$2</pre>');
    // 行内代码
    html = html.replace(/`([^`]+)`/g, '<code style="background:var(--bg2);padding:1px 4px;border-radius:3px;font-size:12px">$1</code>');
    // 标题
    html = html.replace(/^### (.+)$/gm, '<h4 style="font-size:14px;font-weight:600;color:var(--tx);margin:12px 0 6px">$1</h4>');
    html = html.replace(/^## (.+)$/gm, '<h3 style="font-size:15px;font-weight:600;color:var(--tx);margin:14px 0 8px">$1</h3>');
    html = html.replace(/^# (.+)$/gm, '<h2 style="font-size:16px;font-weight:600;color:var(--tx);margin:16px 0 8px">$1</h2>');
    // 粗体
    html = html.replace(/\*\*(.+?)\*\*/g, '<strong>$1</strong>');
    // 列表
    html = html.replace(/^- (.+)$/gm, '<div style="display:flex;gap:6px;margin:2px 0"><span style="color:var(--a)">•</span><span>$1</span></div>');
    html = html.replace(/^\d+\. (.+)$/gm, '<div style="display:flex;gap:6px;margin:2px 0"><span style="color:var(--a)">$&</span></div>');
    // 段落
    html = html.replace(/\n\n/g, '</p><p style="margin:8px 0">');
    html = '<div style="line-height:1.6"><p style="margin:8px 0">' + html + '</p></div>';

    return html;
  }

  function _renderMultiStep (steps) {
    if (!Array.isArray(steps) || steps.length === 0) {
      return '<div class="empty-state">暂无步骤结果</div>';
    }

    return '<div class="multi-step-results">'
      + steps.map(function (step, index) {
        var stepStatus = step.success !== false ? 'success' : 'failed';
        var icon = step.success !== false ? '✅' : '❌';
        return '<div class="step-result-item">'
          + '<div class="step-result-header">'
          + '<span class="step-number">Step ' + (index + 1) + '/' + steps.length + '</span>'
          + '<span class="step-status">' + icon + '</span>'
          + '<span class="step-name">' + _esc(step.name || step.command || '') + '</span>'
          + '</div>'
          + '<div class="step-result-body">'
          + (step.output ? '<pre>' + _esc(step.output) + '</pre>' : '')
          + (step.duration_ms ? '<div class="step-duration">耗时: ' + (step.duration_ms / 1000).toFixed(2) + 's</div>' : '')
          + '</div>'
          + '</div>';
      }).join('')
      + '</div>';
  }

  function _renderScenarioResult (result, capability) {
    var status = diagnosisReportStatus(result.status, false);
    var duration = result.duration_ms ? (result.duration_ms / 1000).toFixed(2) + 's' : '-';
    var steps = result.steps || [];

    var headerHtml = '<div class="result-header">'
      + '<h3>' + _esc(capability ? capability.name : '场景方案结果') + '</h3>'
      + '<div class="result-meta">'
      + '<span class="meta-item status-' + status.key + '">' + status.text + '</span>'
      + '<span class="meta-item">进度: ' + _esc(String(result.completed_steps || 0)) + '/' + _esc(String(result.total_steps || steps.length)) + '</span>'
      + '<span class="meta-item">耗时: ' + duration + '</span>'
      + '</div></div>';

    var stepsHtml = steps.map(function (step) {
      var s = step.success !== false ? 'success' : 'failed';
      return '<div class="step-item step-' + s + '">'
        + '<div class="step-header">'
        + '<span class="step-icon ' + s + '">' + (s === 'success' ? '✓' : '✗') + '</span>'
        + '<span class="step-title">步骤 ' + _esc(String(step.step_order || '?')) + ': ' + _esc(step.desc || '') + '</span>'
        + '</div>'
        + (step.result ? '<div class="step-output">'
          + (step.result.message ? '<div class="result-message">' + _esc(step.result.message) + '</div>' : '')
          + (step.result.body ? '<pre class="result-output">' + _esc(typeof step.result.body === 'string' ? step.result.body : JSON.stringify(step.result.body, null, 2)) + '</pre>' : '')
          + '</div>' : '')
        + '</div>';
    }).join('');

    return '<div class="diag-result scenario-result">'
      + headerHtml
      + '<div class="steps-container">' + stepsHtml + '</div>'
      + '</div>';
  }

  function _renderText (data) {
    if (!data && data !== 0) return '<div class="empty-state">无输出</div>';

    var text = typeof data === 'object' ? JSON.stringify(data, null, 2) : String(data);
    return '<pre class="result-text">' + _esc(text) + '</pre>';
  }

  function _renderKvPairs (obj) {
    return Object.keys(obj).map(function (k) {
      var v = obj[k];
      var vs = typeof v === 'object' ? JSON.stringify(v, null, 2) : String(v != null ? v : '—');
      return '<div style="display:flex;gap:8px;margin:4px 0;font-size:12px">'
        + '<span style="color:var(--tx3);min-width:120px">' + _esc(k) + '</span>'
        + '<span style="color:var(--tx);word-break:break-all">' + _esc(vs) + '</span>'
        + '</div>';
    }).join('');
  }

  // ════════════════════════════════════════════════════════════════════════
  // 工具
  // ════════════════════════════════════════════════════════════════════════

  function _detectMode (result, capability) {
    if (!capability) return 'text';
    if (capability.type === 'ai_diagnosis') return 'markdown';
    if (capability.type === 'diagnosis_scenario') return 'scenario';
    if (result.steps && Array.isArray(result.steps)) return 'scenario';
    var cmd = (result.command || capability.name || '').toLowerCase();
    if (cmd.indexOf('trace') >= 0 || cmd.indexOf('watch') >= 0) return 'table';
    if (cmd.indexOf('profiler') >= 0 || cmd.indexOf('jfr') >= 0) return 'file_link';
    return 'text';
  }

  function _getStatusText (status) {
    return diagnosisReportStatus(status, false).text;
  }

  function _formatSize (bytes) {
    if (!bytes) return '';
    if (bytes < 1024) return bytes + 'B';
    if (bytes < 1024 * 1024) return (bytes / 1024).toFixed(1) + 'KB';
    return (bytes / (1024 * 1024)).toFixed(1) + 'MB';
  }

  function _esc (text) {
    if (text === null || text === undefined) return '';
    var d = document.createElement('div');
    d.textContent = String(text);
    return d.innerHTML;
  }

})();

/* Versioned report renderer used by the shared intelligent diagnosis workbench. */
(function () {
  'use strict';

  function agentNode(tag, className, value) {
    var node = document.createElement(tag);
    if (className) node.className = className;
    if (value !== undefined && value !== null) node.textContent = String(value);
    return node;
  }

  function agentIcon() {
    var svg = document.createElementNS('http://www.w3.org/2000/svg', 'svg');
    svg.setAttribute('viewBox', '0 0 24 24');
    svg.setAttribute('aria-hidden', 'true');
    svg.classList.add('diagnosis-agent-icon');
    var path = document.createElementNS('http://www.w3.org/2000/svg', 'path');
    path.setAttribute('fill', 'none');
    path.setAttribute('stroke', 'currentColor');
    path.setAttribute('stroke-width', '1.8');
    path.setAttribute('d', 'M7 3h8l3 3v15H7zM15 3v4h4M10 13h5M10 17h5');
    svg.appendChild(path);
    return svg;
  }

  function agentButton(label, handler) {
    var node = agentNode('button', 'diagnosis-agent-button', '');
    node.type = 'button';
    node.setAttribute('aria-label', label);
    node.appendChild(agentIcon());
    node.appendChild(document.createTextNode(label));
    node.addEventListener('click', handler);
    return node;
  }

  function agentList(container, heading, values, onSelect) {
    var section = agentNode('section', 'diagnosis-agent-report-section');
    section.appendChild(agentNode('h4', '', heading));
    var list = agentNode('ul', 'diagnosis-agent-list');
    (Array.isArray(values) ? values : []).forEach(function (value) {
      var label = typeof value === 'string' ? value : (value.summary || value.title || value.evidence_id || value.id || '已记录');
      var item = agentNode('li', '');
      var evidenceId = typeof value === 'string' ? value : (value.evidence_id || value.id || '');
      if (typeof onSelect === 'function' && evidenceId) {
        var reference = agentNode('button', 'diagnosis-agent-evidence-ref', label);
        reference.type = 'button';
        reference.setAttribute('aria-label', '查看诊断证据 ' + evidenceId);
        reference.addEventListener('click', function () { onSelect(evidenceId); });
        item.appendChild(reference);
      } else {
        item.textContent = label;
      }
      list.appendChild(item);
    });
    if (!list.children.length) list.appendChild(agentNode('li', 'diagnosis-agent-empty', '暂无内容'));
    section.appendChild(list);
    container.appendChild(section);
  }

  function agentStatements(container, heading, values, onSelect) {
    var details = agentNode('details', 'diagnosis-agent-report-section diagnosis-agent-report-statements');
    var items = Array.isArray(values) ? values : [];
    details.appendChild(agentNode('summary', '', heading + '（' + items.length + '）'));
    if (!items.length) {
      details.appendChild(agentNode('p', 'diagnosis-agent-empty', '暂无内容'));
    }
    items.forEach(function (item) {
      var statement = agentNode('article', 'diagnosis-agent-report-statement');
      statement.appendChild(agentNode('p', '', typeof item === 'string' ? item : (item.summary || item.title || item.statement || item.reason || '已记录结论')));
      var evidenceIds = typeof item === 'object' && Array.isArray(item.evidence_ids) ? item.evidence_ids : [];
      if (evidenceIds.length) {
        var references = agentNode('div', 'diagnosis-agent-report-evidence-refs');
        references.appendChild(agentNode('span', '', 'Evidence：'));
        evidenceIds.forEach(function (evidenceId) {
          var reference = agentNode('button', 'diagnosis-agent-evidence-ref', evidenceId);
          reference.type = 'button';
          reference.setAttribute('aria-label', '聚焦 Evidence ' + evidenceId);
          reference.addEventListener('click', function () { if (typeof onSelect === 'function') onSelect(evidenceId); });
          references.appendChild(reference);
        });
        statement.appendChild(references);
      }
      details.appendChild(statement);
    });
    container.appendChild(details);
  }

  var hints = {
    cpu_profile: 'CPU 采样 · 核对业务热点与调用路径',
    top_cpu_threads: '繁忙线程 · 确认 CPU 主要消耗在哪些线程',
    thread_stacks: '线程栈 · 复核调用位置与锁等待',
    jvm_overview: 'JVM 概览 · 核对堆使用和线程数量',
    gc_summary: 'GC 摘要 · 核对收集器及累计耗时'
  };

  function gapTypes(report) {
    return new Set(report.missing_evidence.map(function (item) {
      return typeof item === 'string' ? item : item && item.evidence_type;
    }).filter(Boolean));
  }

  function renderGapChanges(container, active, versions, onSelect) {
    if (active.status !== 'generated' || !active.plan_id || !active.session_id ||
        !Number.isInteger(active.version) || !Array.isArray(active.missing_evidence)) return;
    var previous = versions.reduce(function (best, row) {
      if (row.status !== 'generated' || row.session_id !== active.session_id ||
          row.plan_id !== active.plan_id || !Number.isInteger(row.version) ||
          row.version >= active.version || (best && row.version <= best.version)) return best;
      return row;
    }, null);
    if (!previous || !Array.isArray(previous.missing_evidence)) return;
    var before = gapTypes(previous);
    var now = gapTypes(active);
    if (!before.size && !now.size) return;
    var refs = Array.isArray(active.evidence_refs) ? active.evidence_refs : [];
    var oldRefs = Array.isArray(previous.evidence_refs) ? previous.evidence_refs : [];
    var changes = [];
    new Set([...before, ...now]).forEach(function (type) {
      var label = Object.hasOwn(hints, type) ? hints[type].split(' · ')[0] : type;
      if (now.has(type)) {
        changes.push({summary: (before.has(type) ? '仍缺少' : '新增缺口') + ' · ' + label});
        return;
      }
      var proof = refs.find(function (ref) {
        return ref.evidence_type === type && ref.status === 'success' && ref.evidence_id &&
          !oldRefs.some(function (old) { return old.evidence_id === ref.evidence_id && old.status === 'success'; });
      });
      changes.push(proof ? {summary: '已补齐 · ' + label + ' · 查看证据', evidence_id: proof.evidence_id}
        : {summary: '待核对 · ' + label + '缺口已移除，未找到新增成功证据'});
    });
    agentList(container, '证据变化 · 版本 ' + previous.version + ' → ' + active.version, changes, onSelect);
  }

  function missingCpuProfile(active) {
    return (Array.isArray(active.missing_evidence) ? active.missing_evidence : []).some(function (item) {
      var type = typeof item === 'string' ? item : (item.evidence_type || item.type || item.name || '');
      return String(type).toLowerCase() === 'cpu_profile';
    });
  }

  window.renderAgentReport = function (container, report, reports, options) {
    var active = report || { status: 'not_generated' };
    active.error = active.error_message || active.error || active.message || '';
    var settings = options || {};
    container.textContent = '';
    var statusInfo = diagnosisReportStatus(active.status || 'not_generated', true);
    var status = statusInfo.key;
    var header = agentNode('div', 'diagnosis-agent-report-header');
    header.setAttribute('role', 'status');
    header.setAttribute('aria-live', 'polite');
    header.appendChild(agentIcon());
    header.appendChild(agentNode('span', 'diagnosis-agent-status diagnosis-agent-status-' + status, statusInfo.text));
    container.appendChild(header);

    var versions = Array.isArray(reports) ? reports : [];
    if (versions.length) {
      var select = document.createElement('select');
      select.setAttribute('aria-label', '报告版本历史');
      if (!active.report_id) {
        var placeholder = agentNode('option', '', '选择历史版本');
        placeholder.value = '';
        placeholder.disabled = true;
        placeholder.selected = true;
        select.appendChild(placeholder);
      }
      versions.forEach(function (item, index) {
        var option = agentNode('option', '', '版本 ' + (item.version || index + 1));
        option.value = String(item.report_id || item.version || index);
        option.selected = item === active || item.report_id === active.report_id;
        select.appendChild(option);
      });
      select.disabled = Boolean(settings.loadingVersion);
      select.addEventListener('change', function () { if (typeof settings.onSelect === 'function') settings.onSelect(select.value); });
      container.appendChild(select);
    }
    if (status === 'not_generated') {
      if (settings.canGenerate === false) {
        container.appendChild(agentNode('p', 'diagnosis-agent-empty', '至少需要一条正式 Evidence 才能生成诊断报告。'));
      }
      var generateButton = agentButton('生成报告', settings.onGenerate || function () {});
      generateButton.disabled = settings.canGenerate === false;
      container.appendChild(generateButton);
      return;
    }
    if (status === 'generating') {
      container.appendChild(agentNode('p', '', '正在整合事实、推断与证据引用。'));
      return;
    }
    if (status === 'failed') {
      var reportError = agentNode('p', 'diagnosis-agent-error', active.error || active.message || '请重试生成报告。');
      reportError.setAttribute('role', 'alert');
      container.appendChild(reportError);
      var failedRegenerateButton = agentButton('重新生成', settings.onRegenerate || function () {});
      failedRegenerateButton.disabled = settings.canGenerate === false;
      container.appendChild(failedRegenerateButton);
      return;
    }

    renderGapChanges(container, active, versions, settings.onEvidenceSelect);
    container.appendChild(agentNode('p', 'diagnosis-agent-report-meta', '生成方式：' + (active.generation_mode || '标准')));
    agentList(container, '事实', active.facts);
    agentList(container, '推断', active.inferences);
    agentList(container, '未解决项', active.unresolved_items);
    agentList(container, '证据引用', active.evidence_refs, settings.onEvidenceSelect);
    agentList(container, '建议', active.recommendations);
    var missing = Array.isArray(active.missing_evidence) ? active.missing_evidence : [];
    if (missing.length) {
      var missingDetails = agentNode('details', 'diagnosis-agent-report-section diagnosis-agent-report-missing');
      missingDetails.appendChild(agentNode('summary', '', '报告中的证据缺口（' + gapTypes(active).size + '）'));
      missingDetails.open = true;
      missingDetails.appendChild(agentNode('p', 'diagnosis-agent-report-meta', '定位仅查看原计划，不会启动采集。请核对目标、风险和已有任务。'));
      var entries = Array.from(gapTypes(active)).map(function (type) {
        var guide = typeof settings.gapGuide === 'function' && settings.gapGuide(active, type);
        return {type: type, guide: guide, rank: guide && Number.isFinite(guide.priority) ? guide.priority : Infinity};
      }).sort(function (a,b) { return a.rank - b.rank; });
      entries.forEach(function (entry, index) {
        var type = entry.type;
        var guide = entry.guide;
        var row = agentNode('div', 'diagnosis-agent-gap');
        row.appendChild(agentNode('strong', '', Object.hasOwn(hints, type) ? hints[type] : type || '未识别证据'));
        row.appendChild(agentNode('p', '', guide ? guide.description : '未匹配到当前计划的唯一步骤，请核对最新报告和计划。'));
        if (index === 0 && Number.isFinite(entry.rank)) {
          row.appendChild(agentNode('p', 'diagnosis-agent-report-meta', '优先核对 · ' + guide.reason));
        }
        if (guide && guide.inspect) row.appendChild(agentButton('查看已有证据', guide.inspect));
        else if (guide) row.appendChild(agentButton('定位采集步骤', guide.locate));
        missingDetails.appendChild(row);
      });
      container.appendChild(missingDetails);
    }
    if (missingCpuProfile(active)) container.appendChild(agentNode('p', 'diagnosis-agent-report-warning', 'CPU 采样证据缺失，当前置信度最高 70%'));
    agentStatements(container, '根因', active.root_causes, settings.onEvidenceSelect);
    agentStatements(container, '排除项', active.exclusions, settings.onEvidenceSelect);
    container.appendChild(agentNode('p', 'diagnosis-agent-report-meta', '根因：' + (active.root_cause || '待确认') + '；置信度：' + (active.confidence || '待评估')));
    var regenerateButton = agentButton('重新生成', settings.onRegenerate || function () {});
    regenerateButton.disabled = settings.canGenerate === false;
    container.appendChild(regenerateButton);
    var promoteButton = agentButton('沉淀为案例草稿', settings.onPromoteCase || function () {});
    promoteButton.disabled = settings.canGenerate === false;
    container.appendChild(promoteButton);
    if (settings.scope && settings.scope.scope_type === 'service') {
      var memoryButton = agentButton('生成服务记忆候选', settings.onMemoryCandidate || function () {});
      memoryButton.disabled = settings.canGenerate === false;
      container.appendChild(memoryButton);
    }
    container.appendChild(agentNode('p', 'diagnosis-agent-review-note', '候选写入 CANDIDATES.md，状态为 pending_review，必须经 human review，绝不会自动进入 MEMORY.md。'));
  };
})();
