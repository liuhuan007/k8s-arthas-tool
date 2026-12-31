(() => {
  'use strict';
  const {esc, stamp, sourceView} = window.MonitoringSources;
  const {metrics} = window.DiagnosisMetrics;
  const $ = id => document.getElementById(id);
  const api = '/api/monitoring-setup';
  const errors = {
    target_changed_or_unavailable:'Pod 已更换或不可用，请刷新实例列表。',
    unknown_cluster:'集群不存在或名称重复，请检查集群管理。',
    metrics_not_configured:'未配置或配置无效，请核对部署环境变量。',
    metrics_unavailable:'历史库读取失败，请检查网络、认证和响应格式。',
    metrics_incomplete:'指标响应不完整，请检查数据源。',
    service_proxy_unavailable:'集群监控服务不可达，请检查服务名、端口和代理权限。'
  };
  let config, controller;
  const selected = () => config?.clusters.find(c => c.id === $('cluster').value);
  const chosen = () => $('pod').selectedOptions[0];
  async function get(path, signal, body) {
    const response = await fetch(path,{credentials:'include',cache:'no-store',signal,
      ...(body ? {method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)} : {})});
    if (response.redirected || response.status === 401) {
      location.assign('/login.html');
      throw Error('请重新登录。');
    }
    if (response.status === 403) {
      $('config').replaceChildren();
      $('target').reset();
      for (const key of ['cluster','namespace','pod']) $(key).replaceChildren();
      throw Error('需要管理员权限，请重新登录。');
    }
    const data = await response.json();
    if (!response.ok) throw Error(errors[data.error] || '读取失败，请检查集群权限和连接。');
    return data;
  }
  function clearDraft() {
    $('hint').textContent = $('env').value = '';
    $('env').hidden = true;
  }
  async function run(task) {
    controller?.abort();
    controller = new AbortController();
    const signal = controller.signal;
    $('results').replaceChildren();
    $('check').disabled = true;
    $('notice').textContent = '正在读取…';
    try {
      const message = await task(signal);
      if (!signal.aborted) $('notice').textContent = message || '';
    } catch (error) {
      if (!signal.aborted) $('notice').textContent = error.message;
    } finally {
      if (!signal.aborted) {
        const uid = chosen()?.dataset.uid;
        $('identity').textContent = uid ? 'UID · ' + uid : '';
        $('check').disabled = !uid;
      }
    }
  }
  function load(level) {
    run(async signal => {
      const prior = ['cluster','namespace','pod'].map(id => $(id).value);
      if (level <= 1) {
        clearDraft();
        $('namespace').replaceChildren();
        $('config').replaceChildren();
      }
      if (level <= 2) $('pod').replaceChildren();
      if (!level) {
        $('cluster').replaceChildren();
        config = await get(api,signal);
        if (signal.aborted) return;
        $('cluster').replaceChildren(...config.clusters.map(c => new Option(c.name,c.id)));
        const preferred = config.clusters.find(c => c.id === prior[0]) || config.clusters.find(c => c.proxy);
        if (preferred) $('cluster').value = preferred.id;
      }
      const cluster = selected();
      if (!cluster) return '请先在集群管理中登记集群。';
      const base = '/api/clusters/' + encodeURIComponent(cluster.id);
      if (level <= 1) {
        $('config').textContent = '正式历史库 · ' + (config.history ? '已设置地址' : '未配置') +
          '　集群监控服务 · ' + (cluster.proxy ? '已配置' : '未配置');
        const {namespaces} = await get(base + '/namespaces',signal);
        if (signal.aborted) return;
        $('namespace').replaceChildren(...namespaces.map(ns => new Option(ns,ns)));
        if (!level && namespaces.includes(prior[1])) $('namespace').value = prior[1];
      }
      if (!$('namespace').value) return '没有可用命名空间。';
      if (level <= 2) {
        const {pods} = await get(base + '/pods?namespace=' + encodeURIComponent($('namespace').value),signal);
        if (signal.aborted) return;
        $('pod').replaceChildren(...pods.filter(p => p.uid && p.phase === 'Running').map(p => {
          const item = new Option(p.name,p.name);
          item.dataset.uid = p.uid;
          return item;
        }));
        if (!level && [...$('pod').options].some(o => o.value === prior[2])) $('pod').value = prior[2];
      }
      return chosen() ? '只读核对 Pod UID、正式历史窗口和集群指标来源，不触发采样。' : '没有运行中的 Pod，请切换命名空间。';
    });
  }
  function historyView(report) {
    if (!report.history) return '<article><h2>正式历史库 · 未完成检查</h2><p class="warn">' +
      esc(errors[report.history_error] || '无法确认历史窗口，请检查历史库配置。') + '</p></article>';
    const h = report.history;
    const missing = h.missing_business.map(k => metrics[k][0]);
    const rows = Object.entries(h.complete).map(([key,count]) =>
      '<div><span>' + esc(metrics[key][0]) + '</span><b class="' + (count === h.windows ? 'good' : 'warn') +
      '">' + count + ' / ' + h.windows + '</b></div>').join('');
    return '<article><h2>正式历史库 · ' + (missing.length ? '业务窗口有缺口' : '业务窗口完整') +
      '</h2><small>' + stamp(h.start) + ' — ' + stamp(h.end) + ' · 每窗 5 分钟</small>' +
      '<div class="windows">' + rows + '</div><p>' + (missing.length ?
        '优先核对 ' + esc(missing.join('、')) : '窗口完整只表示数据可用，仍需核对流量和业务阈值。') + '</p></article>';
  }
  $('target').onsubmit = event => {
    event.preventDefault();
    if (!chosen()?.dataset.uid || $('check').disabled) return;
    run(async signal => {
      $('notice').textContent = '正在核对实例、四个历史窗口和原始序列…';
      const body = {cluster:selected().name,namespace:$('namespace').value,pod:chosen().value,uid:chosen().dataset.uid};
      const report = await get(api,signal,body);
      if (signal.aborted) return;
      $('results').innerHTML = historyView(report) + (report.sources ? sourceView(report.sources) :
        '<article><h2>集群监控服务 · 未完成检查</h2><p class="warn">' +
        esc(errors[report.source_error] || '无法确认指标来源。') + '</p></article>');
      $('results').focus();
      return '已核对 ' + body.pod + ' 的 UID。两套数据源分别检查，结果互不替代。';
    });
  };
  $('draft').oninput = clearDraft;
  $('draft').onsubmit = event => {
    event.preventDefault();
    clearDraft();
    const address = $('url').value.trim(), service = $('service').value.trim(), cluster = selected()?.name;
    if (!address && !service) {
      $('hint').textContent = '请至少填写一个数据源。';
      return;
    }
    try {
      if (address) {
        const url = new URL(address);
        const local = url.protocol === 'http:' && ['127.0.0.1','localhost','[::1]'].includes(url.hostname);
        if ((!local && url.protocol !== 'https:') || url.username || url.password || url.search || url.hash ||
            !/^https?:\/\/[a-zA-Z0-9_./:%\[\]-]+$/.test(address)) throw Error();
      }
    } catch {
      $('hint').textContent = '请使用无账号、参数或片段的 HTTPS 地址。本机回环允许 HTTP。';
      return;
    }
    const match = service.match(/^[a-z0-9-]{1,63}\/[a-z0-9-]{1,63}:([0-9]{1,5})$/);
    if (service && (!match || +match[1] < 1 || +match[1] > 65535 || !cluster || !/^[\p{L}0-9_.:@/-]+$/u.test(cluster))) {
      $('hint').textContent = '请检查集群名与服务格式，示例 monitoring/prometheus:9090。';
      return;
    }
    const lines = [];
    if (address) lines.push('AIOPS_PROMETHEUS_URL=' + address);
    if (service) lines.push('AIOPS_MICROMETER_CLUSTER=' + cluster,'AIOPS_MICROMETER_SERVICE=' + service);
    $('env').value = lines.join('\n');
    $('env').hidden = false;
  };
  ['cluster','namespace','pod'].forEach((id,i) => $(id).onchange = () => load(i+1));
  $('reload').onclick = () => load(0);
  load(0);
})();