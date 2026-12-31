(() => {
  'use strict';
  const {metrics} = window.DiagnosisMetrics;
  const esc = value => String(value ?? '').replace(/[&<>"']/g, c =>
    ({'&':'&amp;', '<':'&lt;', '>':'&gt;', '"':'&quot;', "'":'&#39;'}[c]));
  const stamp = t => new Date(typeof t === 'number' ? t * 1000 : t)
    .toLocaleString('zh-CN', {hour12:false});
  function sourceMapping(family) {
    if (!family.mapping || !Object.keys(family.counts).length) return '';
    const reasons = {source_missing:'缺少原始序列', specialized_source:'需要专用采集',
      normalize_labels:'先统一目标标签', status_incomplete:'补齐 HTTP 状态码',
      no_5xx_series:'缺少 5xx 计数', incomplete_buckets:'缺少有限桶或 +Inf 桶',
      blocked_not_unique:'需唯一的 blocked 状态序列'};
    const rows = Object.entries(family.mapping).map(([key,item]) => {
      const issue = item.issues.map(id => reasons[id] || '待核实').join('、');
      return '<dt>' + esc(metrics[key]?.[0]) + '</dt><dd>' + esc(issue || '输入已发现，待验证窗口') +
        (item.inputs.length ? '<br><code>' + esc(item.inputs.join(' + ')) + '</code>' : '') + '</dd>';
    }).join('');
    return '<details class="change-guide"><summary>查看指标映射与接入条件</summary><dl>' + rows + '</dl></details>';
  }
  function ruleDraft(yaml) {
    if (!yaml) return '';
    return '<details class="change-guide rule-draft"><summary>预览 Prometheus 规则草案</summary>' +
      '<p>仅供审阅，包含尚未接入的指标。请替换两个抓取任务占位符，先统一 cluster、namespace、pod、pod_uid，' +
      '去除重复采集并核实 HTTP 统计范围。此处不会发布规则。</p>' +
      '<textarea aria-label="规则草案" readonly rows="10" wrap="off">' + esc(yaml) + '</textarea>' +
      '<div class="row"><a download="aiops-pod.draft.yaml" href="data:text/plain;charset=utf-8,' +
      encodeURIComponent(yaml) + '">下载 YAML 草案</a></div>' +
      '<small>接入后用连续四个五分钟窗口验收。规则不会回填已过去的告警时段。</small></details>';
  }
  function sourceView(report) {
    const states = {
      cluster_missing:'缺少 cluster', cluster_mismatch:'cluster 不匹配', uid_missing:'缺少 Pod UID',
      uid_mismatch:'Pod UID 不匹配', uid_alias:'UID 标签需映射为 pod_uid',
      name_alias:'名称标签需映射为 namespace 和 pod', matched:'身份标签匹配'
    };
    const describe = codes => codes.map(key => states[key]).join('、') || '未查到序列';
    const families = Object.entries(report.families).map(([key, family]) => {
      const labels = key === 'namespace' ? 'namespace / pod' : 'kubernetes_namespace / kubernetes_pod_name';
      const raw = family.counts, rules = family.matching_rules;
      const observed = [['process_cpu_time_ns_total','进程 CPU 时间'],['jvm_threads_states_threads','线程状态'],
        ['jvm_gc_pause_seconds_sum','GC 暂停'],['jvm_memory_used_bytes','JVM 内存'],
        ['http_server_requests_seconds_count','HTTP 计数'],['http_server_requests_seconds_bucket','延迟直方图']]
        .filter(([name]) => raw[name]).map(([name,label]) => label + ' ' + raw[name] + ' 条');
      const notes = [];
      if (family.raw_identity.some(k => k !== 'matched'))
        notes.push('核对抓取标签映射，从服务发现元数据保留真实集群和 Pod UID。');
      if (raw.http_server_requests_seconds_count && !raw.http_server_requests_seconds_bucket)
        notes.push('未发现 HTTP 延迟桶，请检查直方图采集。计数、总耗时和最大值无法还原 P95。');
      if (family.http_status === 'no_5xx_series')
        notes.push('未发现 5xx 序列，错误率未知。请核对是否显式采集零错误计数。');
      if (family.http_status === 'status_incomplete')
        notes.push('HTTP 计数缺少有效的 status 标签，请核对状态码映射。');
      if (family.http_status === 'has_5xx_series')
        notes.push('已发现 5xx 计数序列，需结合窗口增量判断是否发生错误。');
      if (raw.jvm_gc_pause_seconds_sum) notes.push('GC 暂停时长不能替代 GC CPU 占比。');
      if (observed.length && !rules.length) notes.push('检查 aiops 记录规则和输出标签，再补查历史窗口。');
      return '<div class="line"><b>' + labels + '</b><p>原始指标 · ' + esc(describe(family.raw_identity)) +
        '</p>' + (observed.length ? '<small>' + esc(observed.join(' · ')) + '</small>' : '') +
        '<p>标准规则 · ' + esc(describe(family.rule_identity)) +
        (rules.length ? ' · ' + esc(rules.map(k => metrics[k]?.[0]).join('、')) : '') + '</p>' +
        (notes.length ? '<p class="warn">' + notes.join('') + '</p>' : '') + sourceMapping(family) + '</div>';
    }).join('');
    return '<article><h2>指标来源检查</h2><small>' + stamp(report.at) +
      ' · 当前配置的集群监控服务，按 Pod 名查询。数量为序列条数，不代表请求量或窗口完整性。</small>' +
      families + ruleDraft(report.rule_draft) + '<small>本次结果只用于排查接入，不写入历史证据或恢复结论。</small></article>';
  }
  window.MonitoringSources = {sourceView, esc, stamp};
})();
