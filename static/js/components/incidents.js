(() => {
  'use strict';
  const {metrics, fmt, reasons, delta} = window.DiagnosisMetrics;
  const byId = id => document.getElementById(id);
  const {names, decisions, effects} = window.DiagnosisMetrics;
  const outcomes = {unknown:'待验证', recovered:'Pod 指标已恢复', not_recovered:'尚未恢复', relapsed:'故障复发'};
  const errors = {metrics_not_configured:'尚未配置 Prometheus 地址', metrics_unavailable:'指标服务不可用',
    service_proxy_unavailable:'无法读取集群监控服务，请核对服务地址和访问权限。',
    jvm_series_unavailable:'未找到唯一的 JVM 抓取目标，请核对采集标签和进程指标。',
    jvm_window_unstable:'近五分钟内进程或采集状态不连续，请等待完整窗口后重试。',
    verification_superseded:'已有更新的复测结果，请刷新查看。',
    change_reference_conflict:'该变更单的建议或处置方式与原记录不一致，请核对。',
    signal_persists:'原异常信号仍在，请刷新后复核 Pod 证据。',
    change_superseded:'已有更新的处置记录，请刷新后复测最新变更。',
    metrics_incomplete:'指标响应不完整', change_reference_required:'请填写变更单号，例如 OPS-51',
    target_changed_or_unavailable:'Pod 已更换或不可用，请重新核对目标。',
    cause_already_confirmed:'该处置已有人工确认，请刷新记录。',
    service_recovery_required:'服务状态已变化，请刷新后重新核对。',
    comparison_superseded:'已有新对比，请刷新列表后按最新缺口补查。',
    binding_changed:'原服务身份或版本无法确认，已保留原对比。请检查服务归属。',
    no_new_evidence:'未补到新证据，已保留原对比。请检查采集规则、标签和历史数据保留期。',
    evidence_regressed:'本次读取缺少原有证据，已保留原对比。请检查指标源。',
    window_pending:'观测窗口尚未结束', session_not_found:'会话已失效或无权访问，请刷新列表。'};
  const {sourceView, esc, stamp} = window.MonitoringSources;
  const api = id => '/api/agent/sessions/' + encodeURIComponent(id);
  let items = [], current, events = [], busy = false, snapshotEnabled = false, observation = null;
  async function request(path, body) {
    const res = await fetch(path, {credentials:'include', cache:'no-store',
      ...(body ? {method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)} : {})});
    if (res.redirected || res.status === 401) {
      location.assign('/login.html');
      throw Error('请重新登录');
    }
    const data = await res.json();
    if (res.status === 403 || res.status === 404) {
      items = [];
      current = null;
      events = [];
      list();
      byId('detail').replaceChildren();
      throw Error(errors.session_not_found);
    }
    if (!res.ok) throw Error((errors[data.error] || '操作失败，请刷新后重试') +
      (data.available_at ? '，可操作时间 ' + stamp(data.available_at) : ''));
    return data;
  }
  async function run(fn) {
    if (busy) return;
    busy = true;
    byId('notice').textContent = '正在读取调查记录…';
    document.querySelectorAll('button').forEach(b => b.disabled = true);
    try {
      byId('notice').textContent = (await fn()) || '';
    } catch (error) {
      byId('notice').textContent = error.message;
    } finally {
      busy = false;
      document.querySelectorAll('button').forEach(b => b.disabled = false);
    }
  }
  function list() {
    const q = byId('search').value.trim().toLowerCase();
    const visible = items.filter(i => [i.rule,i.cluster,i.namespace,i.pod].join(' ').toLowerCase().includes(q));
    byId('count').textContent = visible.length;
    byId('queue').innerHTML = visible.map(i => `
      <button data-source="${esc(i.session_id)}" aria-current="${current === i}">
        <small class="${i.resolved_at ? 'muted' : 'warn'}">${i.resolved_at ? '告警已解除' : '告警中'} · ${stamp(i.starts_at)}</small>
        <b>${esc(i.pod)}</b><small>${esc(i.rule)} · ${i.personal_id ? '已接手' : '待接手'}</small>
      </button>`).join('') || '<p class="muted">暂无匹配事件</p>';
  }
  async function select(item) {
    current = item;
    observation = null;
    snapshotEnabled = false;
    events = [];
    list();
    byId('detail').replaceChildren();
    if (!item) {
      byId('detail').innerHTML = '<h2>暂无可调查的告警</h2><p>仅显示已授权且已提交预检的 Alertmanager 告警。</p>';
      return;
    }
    history.replaceState(null, '', '#' + encodeURIComponent(item.session_id));
    if (item.personal_id) {
      const review = await request(api(item.personal_id) + '/incident-review');
      events = review.events;
      snapshotEnabled = review.snapshot_enabled === true;
    }
    render();
  }
  function refresh() {
    run(async () => {
      items = (await request('/api/agent/incidents')).incidents;
      byId('stamp').textContent = '列表更新于 ' + stamp(Date.now()/1000);
      const requested = location.hash.slice(1);
      const item = requested ? items.find(i => encodeURIComponent(i.session_id) === requested) : items[0];
      await select(item);
      if (requested && !item) byId('detail').textContent = '指定调查已不在可见列表中，请从左侧重新选择。';
    });
  }
  const serviceOutcomes = {...outcomes, recovered:'服务指标已恢复', relapsed:'服务复发'};
  const podResult = feedback => events.find(e =>
    e.type === 'incident_verification' && e.result.feedback_id === feedback.event_id)?.result;
  const persists = record => record?.assessment?.signal_states?.includes('signal');
  function verdict(record, service = false) {
    const a = record.assessment;
    const state = a?.outcome || record.outcome;
    const tone = state === 'recovered' ? 'good' : ['unknown','partially_recovered'].includes(state) ? 'warn' : 'bad';
    const label = service ? serviceOutcomes : outcomes;
    let title = state === 'partially_recovered' || state === 'unknown' ? effects[state] : label[state];
    if (!service && state === 'partially_recovered' && persists(record)) {
      const last = a.signal_states.at(-1);
      title += ' · ' + (names[a.recommendation] || '原异常') + (last === 'signal' ? '仍在' : '曾在复测中出现');
    }
    return {title, tone};
  }
  function assessment(record, service = false) {
    const a = record?.assessment;
    if (!a) return '';
    const {tone} = verdict(record, service);
    const passed = record.windows.filter(w => w.state === 'recovered').length;
    const signalCount = a.signal_states.filter(s => s === 'not_observed').length;
    const check = events.find(e => e.event_id === record.comparison_id)?.result.recommendations
      ?.find(item => item.id === a.recommendation)?.check;
    const rows = Object.entries(a.metrics).filter(([key]) => Object.hasOwn(metrics,key)).map(([key,m]) =>
      `<tr><th scope="row">${metrics[key][0]}</th><td>${fmt(key,m.before)}</td><td>${fmt(key,m.during)}</td>
        ${m.after.map(v => '<td>'+fmt(key,v)+'</td>').join('')}</tr>`).join('');
    const next = persists(record) && check && tone === 'warn' ? check :
      a.outcome === 'unknown' ? '补齐指标并核对流量后复测。' :
      a.outcome === 'partially_recovered' ? '继续观察，下个窗口复核异常指标。' :
      a.outcome === 'recovered' ? '继续观察是否复发，根因仍需人工核实。' : '核对变更影响，评估回滚并重新诊断。';
    const p = record.policy;
    return `<section class="assessment"><b class="${tone}">${service ? '服务趋势' : '处置效果'} · ${effects[a.outcome]}</b>
      <p>业务达标 ${passed}/${record.windows.length}${a.signal_states.length ?
        ' · 原信号消失 ' + signalCount + '/' + a.signal_states.length : ''}</p>
      <p>${esc(a.reasons.map(k=>reasons[k]).filter(Boolean).join('，'))}${a.reasons.length ? '。' : ''}${next}</p>
      <small>每 5 分钟至少 ${esc(p.min_requests)} 次请求，流量达到基线的 ${fmt('error_ratio',p.min_traffic_ratio)}，P95 低于 ${fmt('p95_ms',p.p95_ms)}，错误率低于 ${fmt('error_ratio',p.error_ratio)}。</small>
      ${record.windows.map((w,i) => '<p>' + esc(window.DiagnosisMetrics.checkText(w,i,record.baseline_rpm)) + '</p>').join('')}
      <div class="comparison-scroll" tabindex="0" role="region" aria-label="处置前后指标">
      <table><caption>复测窗口按时间排列，每窗 5 分钟</caption>
      <thead><tr>${['指标','告警前','告警时','复测 1','复测 2','复测 3'].map(v=>'<th scope="col">'+v+'</th>').join('')}</tr></thead>
      <tbody>${rows}${a.signal_states.length ? '<tr><th scope="row">原异常信号</th><td>基线</td><td>出现</td>' +
        a.signal_states.map(s=>'<td>'+({signal:'仍在',unknown:'缺数据',not_observed:'未见'}[s] || '未知')+'</td>').join('')+'</tr>' : ''}
      </tbody></table></div></section>`;
  }
  const sli = m => ['requests_per_minute','p95_ms','error_ratio']
    .map(k => metrics[k][0] + ' ' + fmt(k,m[k])).join(' · ');
  const kinds = {rollback:'版本回退', capacity:'调整容量', jvm:'调整 JVM 参数', traffic:'调整流量', code:'代码修复', config:'调整配置'};
  const method = kind => Object.hasOwn(kinds,kind) ? kinds[kind] : '方式未记录';
  function caseEvidence(c, comparison) {
    const e = c.evidence;
    if (!e) return '';
    const groups = [['shared','共同信号'],['current_only','仅本次出现'],['previous_only','仅历史出现'],['uncertain','缺少对照']];
    const signals = groups.filter(([key]) => e[key].length).map(([key,label]) =>
      '<dt>' + label + '</dt><dd>' + e[key].map(id => esc(names[id] || id)).join('、') + '</dd>').join('');
    const table = (scope, rows) => {
      const body = rows.filter(r => Object.hasOwn(metrics,r.key)).map(r => {
        const pair = values => values.map(v => fmt(r.key,v)).join(' → ');
        const last = scope === 'Pod' ? r.last : c.metrics[r.key]?.after?.at(-1);
        return '<tr><th scope="row">' + metrics[r.key][0] + '</th><td>' + pair(r.current) +
          '</td><td>' + pair(r.previous) + '</td><td>' + (Number.isFinite(last) ? fmt(r.key,last) : '无记录') + '</td></tr>';
      }).join('');
      return '<div class="comparison-scroll" tabindex="0" role="region" aria-label="' + scope + '指标对比">' +
        '<table><caption>' + scope + ' · 告警前 → 告警后（各 5 分钟）</caption><thead><tr><th>指标</th>' +
        '<th>本次</th><th>历史</th><th>历史复测末窗</th></tr></thead><tbody>' + body + '</tbody></table></div>';
    };
    const check = comparison.recommendations.find(r => r.id === c.cause)?.guidance?.precheck;
    const gaps = [];
    if (!c.change_kind) gaps.push('向变更单负责人核实实际操作');
    if (!e.pod_outcome) gaps.push('历史确认前没有 Pod 复测结论');
    else if (e.pod_outcome !== 'recovered') gaps.push('历史 Pod 复测未证实恢复');
    if (e.current_only.length) gaps.push('先排查本次新增信号');
    if (e.previous_only.length) gaps.push('确认历史独有信号是否为当时处置的前提');
    if (e.uncertain.includes('release_correlation')) gaps.push('核对发布时点与健康跨版本副本');
    for (const [scope,rows] of [['Pod',e.pod],['服务入口',e.service]]) {
      for (const [field,label] of [['current','本次'],['previous','历史']]) {
        const missing = rows.filter(r => r[field].some(v => !Number.isFinite(v))).map(r => metrics[r.key]?.[0]);
        if (missing.length) gaps.push(label + scope + '缺少完整窗口 · ' + missing.join('、'));
      }
    }
    return '<details class="change-guide case-evidence"><summary>对比本次与历史证据' +
      (gaps.length ? ' · ' + gaps.length + ' 项待核对' : '') + '</summary><dl>' + signals +
      '<dt>历史 Pod 复测</dt><dd>' + esc(effects[e.pod_outcome] || '无记录') + '</dd></dl>' +
      (gaps.length ? '<p class="warn">' + gaps.join('。') + '。</p>' : '') +
      (check ? '<p>本次先核对 · ' + esc(check) + '</p>' : '') +
      table('Pod',e.pod) + table('服务入口',e.service) +
      '<small>历史复测取人工确认前的记录。末窗只展示最后 5 分钟，不能单独证明恢复。</small></details>';
  }
  function caseHistory(s, comparison) {
    const cases = s.cases || [], withdrawn = s.withdrawn_cases || [];
    if (!cases.length && !withdrawn.length) return '';
    const heading = c => esc(names[c.cause]) + ' · ' + esc(c.change_ref) + ' · ' + method(c.change_kind);
    const details = cases.map(c => {
      const results = Object.entries(c.metrics).filter(([key,m]) => Object.hasOwn(metrics,key) && m.after?.length)
        .map(([key,m]) => metrics[key][0] + ' ' + fmt(key,m.during) + ' → ' + fmt(key,m.after.at(-1)));
      return '<div class="line"><b>' + heading(c) + '</b><small>本人确认于 ' + stamp(c.observed_at) +
        ' · 服务曾恢复</small>' + (results.length ? '<p>告警后 → 恢复末窗 · ' + results.join(' · ') + '</p>' : '') + caseEvidence(c, comparison) + '</div>';
    }).join('');
    const cautions = withdrawn.map(c => '<p class="warn">' + heading(c) +
      (c.reason === 'service_verification' ? ' · 后续服务复测未达标' : ' · Pod 原信号再现') + '</p>').join('');
    return '<h3>同版本历史案例 · ' + esc(s.version) + '</h3>' + details +
      (cautions ? '<details><summary>已撤出参考的案例（' + withdrawn.length + '）</summary>' + cautions + '</details>' : '') +
      '<small>仅匹配本人确认过的同服务异常。请先核对本次证据，历史恢复不能证明处置有效。</small>';
  }
  function serviceComparison(comparison) {
    const s = comparison.service;
    if (!s) return '';
    if (s.error) return '<article><h2>服务证据不足</h2><p>请检查告警时刻的服务归属、版本及指标采集。仅显示 Pod 判断，未安排服务复测。</p></article>';
    return `<article id="service-comparison"><h2>服务对照 · ${esc(s.identity.service)}</h2>
      <p>告警前 · ${sli(s.before.metrics)}</p><p>告警后 · ${sli(s.during.metrics)}</p>
      <div class="line"><b>目标版本 ${esc(s.version)} · ${s.release_at ? stamp(s.release_at) + ' 发布' : '发布时间未知'}</b>
      ${s.recent_release ? '<span class="warn">告警前 30 分钟内有发布，需核对变更内容</span>' : ''}
      <small>${s.healthy_count} 个健康对照，优先展示同版本、流量接近的副本</small></div>
      ${s.controls.map(p => `<div class="line"><b>${esc(p.pod)} · ${esc(p.version)}</b><small>${sli(p.metrics)}</small></div>`).join('')}
      ${s.contrasts.map(d => `<p class="warn">${names[d.cause]} · 目标 ${fmt(d.metric,d.target)}，对照 ${esc(d.pod)} ${fmt(d.metric,d.control)}</p>`).join('')}
      ${caseHistory(s, comparison)}
      <p class="muted">发布和指标差异提供调查线索，需人工核实。</p></article>`;
  }
  function serviceVerification(applied) {
    const watch = applied.result.service_watch;
    if (!watch) return '';
    const record = events.find(e => e.type === 'service_verification' && e.result.feedback_id === applied.event_id);
    const r = record?.result;
    const conflict = persists(podResult(applied));
    const confirmed = events.some(e => e.type === 'incident_cause' && e.result.feedback_id === applied.event_id);
    return `<article id="service-watch"><h2 class="${r ? verdict(r,true).tone : 'warn'}">
      ${r ? esc(r.identity.service) + ' · ' + verdict(r,true).title : '等待服务自动复测'}</h2>
      <small>变更单 ${esc(applied.result.change_ref)} · 计划每 5 分钟复测 · ${stamp(watch.first)} 至 ${stamp(watch.until)}</small>
      ${r ? `<p>最近观测 · ${stamp(r.observed_at)}</p>` : ''}
      ${r?.error ? '<p>服务指标读取失败，本轮无法验证。</p>' : ''}
      ${assessment(r,true)}
      ${r ? r.windows.map(w => `<div class="line"><b>${stamp(w.end)} · ${serviceOutcomes[w.state]}</b><small>${sli(w.metrics)}</small></div>`).join('') : ''}
      ${conflict ? '<p class="warn">Pod 复测仍有原异常信号，请复核对应证据，暂缓确认根因。</p>' :
        confirmed ? (r?.outcome === 'relapsed' || r?.outcome === 'not_recovered' ?
        '<p class="warn">服务再次异常，请复核原根因判断。该处置已退出案例推荐。</p>' : '<p>已记录人工根因判断</p>') :
        r?.outcome === 'recovered' && applied.result.recommendation !== 'collect_context' ?
          `<button data-action="confirm_cause" data-index="${esc(record.event_id)}">人工确认根因 · ${names[applied.result.recommendation]}</button>` : ''}
      </article>`;
  }
  function coverage(c) {
    const data = c.coverage;
    if (!data) return '';
    const usable = Object.values(data.complete).filter(n => n === data.windows).length;
    if (!Object.values(data.complete).some(Boolean)) {
      return '<p class="warn">没有可用的完整指标窗口，暂不能判断恢复。</p>';
    }
    const missing = data.missing_business.map(key => metrics[key]?.[0]).filter(Boolean);
    return '<p class="' + (missing.length ? 'warn' : 'muted') + '">两窗完整指标 ' +
      usable + '/' + Object.keys(data.complete).length +
      (missing.length ? ' · 业务证据缺失，需核对' + esc(missing.join('、')) + '。' : '') + '</p>';
  }
  function gapLabels(keys) {
    const labels = {binding:'告警时服务归属',release:'发布时间',peer:'同版本健康副本'};
    const grouped = new Map();
    for (const key of keys) {
      const [scope,window,metric] = key.split('.');
      const label = labels[key] || (scope === 'pod' ? 'Pod ' : '服务入口 ') + metrics[metric]?.[0];
      if (!grouped.has(label)) grouped.set(label, []);
      if (window) grouped.get(label).push(window === 'before' ? '告警前' : '告警后');
    }
    return [...grouped].map(([label,windows]) => label + (windows.length ? '（' + windows.join('、') + '）' : '')).join('、');
  }
  function evidencePanel(c) {
    const gaps = c.gaps || [], result = c.recheck;
    if (!gaps.length && !result) return '';
    const signalNames = ids => ids.map(id => names[id]).join('、');
    const unknown = c.candidates.filter(h => h.state === 'unknown').map(h => h.id);
    const changes = result ? '<p class="good">已补齐 · ' + esc(gapLabels(result.filled)) + '</p>' +
      (result.added.length ? '<p>本次补查发现 · ' + esc(signalNames(result.added)) + '</p>' : '') +
      (result.removed.length ? '<p>本次未再命中 · ' + esc(signalNames(result.removed)) + '</p>' : '') +
      (!result.added.length && !result.removed.length ? '<p>候选线索未变化。</p>' : '') : '';
    const empty = c.coverage && !Object.values(c.coverage.complete).some(Boolean);
    const pending = gaps.length ? (empty ?
      '<p class="warn">历史窗口为空，先核对集群标签、Pod UID 和 aiops 记录规则。当前 JVM 原始序列不能填补历史窗口，HTTP 计数和最大值也不能推算 P95。</p>' : '') +
      '<details' + (empty ? '' : ' open') + '><summary>缺失的指标与对照</summary><p>' + esc(gapLabels(gaps)) + '</p></details>' +
      (unknown.length ? '<p>暂不能判断 · ' + esc(signalNames(unknown)) + '</p>' : '') +
      (gaps.includes('peer') ? '<p>缺少同版本健康对照，无法判断异常是否局限于单副本。</p>' : '') +
      (gaps.some(k => k.includes('blocked_threads') || k.includes('hot_method_ratio')) ?
        '<p>热点或锁竞争可结合告警时段已有的采样堆栈、线程转储核实。</p>' : '') +
      '<small>只读重查原告警窗口并重新分析。不会启动 Arthas 或执行变更。</small>' +
      '<div class="row actions"><button data-action="recheck">补查历史证据</button>' +
      (snapshotEnabled ? '<button data-action="snapshot">查看当前 JVM 指标</button>' : '') + '</div>' : '';
    return '<article id="evidence-gaps" tabindex="-1"><h2>' + (result ? '补查结果' : '待补证据') +
      '</h2>' + changes + (result && pending ? '<h3>仍需补充</h3>' : '') + pending + '</article>';
  }
  function comparison(c) {
    const bars = Object.entries(metrics).map(([key,[label]]) => {
      const vals = [c.before.metrics[key],c.during.metrics[key]];
      const max = Math.max(...vals.map(v => v || 0));
      return `<div class="metric"><span>${label}<small style="display:block">${delta(key, vals[0], vals[1])}</small></span><div class="pair">${vals.map((v,i) =>
        `<div class="bar" aria-label="${i ? '告警后' : '告警前'} ${fmt(key,v)}">
          <i style="width:${max && v ? v/max*100 : 0}%"></i>${fmt(key,v)}</div>`).join('')}</div></div>`;
    }).join('');
    const candidates = c.candidates.map(h => `<div class="line">
      <div class="row split"><b>${names[h.id]}</b><span class="${h.state === 'signal' ? 'warn' : 'muted'}">
      ${({signal:'有线索',unknown:'证据不足',not_observed:'未观察到'})[h.state]}</span></div>
      <p class="muted">${esc(h.metrics.reduce((s,k) => s.replace(k,metrics[k][0]),h.criterion))}</p>
      <small>${h.metrics.map(k => metrics[k][0] + ' ' + fmt(k,c.before.metrics[k]) + ' → ' + fmt(k,c.during.metrics[k])).join(' · ')}</small>
    </div>`).join('');
    return `<article><div class="row split"><h2>指标对比</h2>${coverage(c)}<small>上条 · 告警前　<span class="good">下条 · 告警后</span></small></div>
      <p class="muted">前后各 5 分钟，每项独立刻度 · ${stamp(c.before.start)} — ${stamp(c.during.end)}</p>${bars}</article>
      <article><h2>候选原因</h2><p class="muted">线索按阈值判断，仍需结合 JVM 证据核实。</p>${candidates}</article>`;
  }
  function changeGuide(comparison, item, historical = false) {
    if (!item) return '';
    const g = item.guidance;
    const v = item.verification;
    const policy = v?.policy;
    const target = comparison.target || {};
    const signal = comparison.candidates?.find(c => c.id === item.id && c.state === 'signal');
    const facts = (signal?.metrics || []).filter(key => Object.hasOwn(metrics, key)).map(key =>
      metrics[key][0] + ' ' + fmt(key,comparison.before.metrics[key]) + ' → ' + fmt(key,comparison.during.metrics[key]));
    const identity = [target.cluster,target.namespace,target.pod].filter(Boolean).join(' / ');
    const goal = policy ? '每窗至少 ' + policy.min_requests + ' 次请求，流量不低于基线的 ' +
      fmt('error_ratio',policy.min_traffic_ratio) + '，P95 低于 ' + fmt('p95_ms',policy.p95_ms) +
      '，错误率低于 ' + fmt('error_ratio',policy.error_ratio) + '。' : '';
    const fields = [
      ['告警目标', identity + ' · UID ' + (target.pod_uid || '未记录')],
      ['告警前后', facts.join(' · ')],
      ['原建议', historical && item.check],
      ['变更前核对', g?.precheck],
      ['外部变更风险', g?.change_risk],
      ['验收条件', v && v.expected + goal],
      ['回退依据', g?.rollback]
    ];
    return '<details class="change-guide"><summary>' +
      (historical ? '核对处置时的建议与验收条件' : '查看变更前检查、验收与回退依据') +
      '</summary><dl>' + fields.filter(([,value]) => value).map(([label,value]) =>
        '<dt>' + label + '</dt><dd>' + esc(value) + '</dd>').join('') + '</dl></details>';
  }
  function advice(entry) {
    return '<article><h2>处置建议与反馈</h2><p class="muted">仅记录人工决定和外部变更，不执行生产操作。</p>' +
      '<button data-action="check_target">核对当前 Pod 身份</button><p id="identity-check" role="status" class="muted"></p>' +
      entry.result.recommendations.map((r,i) => {
        const last = events.find(e => e.type === 'incident_feedback' && e.result.comparison_id === entry.event_id && e.result.recommendation === r.id);
        return `<div class="line"><b>${names[r.id]} · ${last ? decisions[last.result.decision] : '待评估'}</b>
          <p>${esc(r.check)}</p>
          ${r.verification ? '<small>复测条件 · '+esc(r.verification.prerequisite)+'</small>' : ''}
          ${changeGuide(entry.result, r)}
          <div class="row actions">
          <button data-action="accepted" data-index="${i}">采纳</button><button data-action="rejected" data-index="${i}">驳回</button></div>
          <form class="row" data-index="${i}"><label>变更单号 <input name="ref" required maxlength="49" placeholder="OPS-51"></label>
          <label>处置方式 <select name="kind"><option value="">未记录</option>${Object.entries(kinds).map(([id,label]) => '<option value="'+id+'">'+label+'</option>').join('')}</select></label>
          <button>记录已处置</button></form></div>`;
      }).join('') + '</article>';
  }
  function verification(applied) {
    const record = podResult(applied);
    const summary = record ? verdict(record) : {tone:'',title:'等待复测'};
    const original = events.find(e => e.type === 'incident_comparison' && e.event_id === applied.result.comparison_id)?.result;
    const suggestion = original?.recommendations.find(r => r.id === applied.result.recommendation);
    const table = record && !record.assessment ? record.windows.map(w => `<div class="line"><b>${stamp(w.end)} · ${outcomes[w.state]}</b>
      <small>每分钟请求 ${fmt('requests_per_minute', w.metrics.requests_per_minute)} · P95 ${fmt('p95_ms',w.metrics.p95_ms)} · 错误率 ${fmt('error_ratio',w.metrics.error_ratio)}</small></div>`).join('') : '';
    return `<article id="pod-watch"><h2 class="${summary.tone}">
      ${esc(summary.title)} · ${esc(applied.result.change_ref)}</h2>
      <p>Pod 复测 · 最近一次处置 · ${names[applied.result.recommendation]} · ${method(applied.result.change_kind)}</p>
      ${changeGuide(original, suggestion, true)}
      <p class="muted">首次可复测时间 ${stamp(applied.result.observed_at + 1020)}。手动检查连续三个 5 分钟窗口，仅判定当前 Pod。</p>
      ${assessment(record)}${table}<button class="primary" data-action="verify">复测恢复情况</button></article>`;
  }
  function timeline() {
    const lines = [[current.starts_at,'告警触发']];
    if (current.taken_at) lines.push([current.taken_at,'本人接手']);
    if (current.resolved_at) lines.push([current.resolved_at,'告警解除，业务仍需复测']);
    for (const {result:r,type} of events) {
      const title = type === 'service_verification' ? '自动复测 · ' + verdict(r,true).title :
        type === 'incident_cause' ? '人工确认 · ' + names[r.cause] :
        type === 'incident_comparison' ? (r.recheck ? '补查历史证据并重新分析' : '完成指标对比') : r.decision ?
        decisions[r.decision] + ' · ' + names[r.recommendation] + ' ' + (r.change_ref || '') : 'Pod 复测 · ' + verdict(r).title;
      lines.push([r.observed_at,title]);
    }
    const ms = t => typeof t === 'number' ? t*1000 : Date.parse(t);
    return '<article><h2>调查时间线</h2><ol>' + lines.sort((a,b) => ms(b[0])-ms(a[0])).map(([time,title]) =>
      `<li><time>${stamp(time)}</time>${esc(title)}</li>`).join('') + '</ol></article>';
  }
  const latest = () => events.find(e => e.type === 'incident_comparison');
  const applied = () => events.find(e => e.result.decision === 'applied');
  function snapshotView() {
    if (!observation) return '';
    const fields = [
      ['cpu_cores','进程平均 CPU',' 核',3], ['heap_bytes','窗口末堆内存',' MiB',1],
      ['gc_pause_ms','GC 暂停累计',' ms',1], ['blocked_max','阻塞线程峰值','',0],
      ['requests','请求增量估计','',0], ['errors_5xx','5xx 增量估计','',0]
    ];
    const values = fields.map(([key,label,unit,places]) => {
      const raw = observation.metrics[key];
      const number = key === 'heap_bytes' ? raw / 1048576 : raw;
      return '<div><dt>' + label + '</dt><dd>' + (Number.isFinite(raw) ?
        number.toLocaleString('zh-CN', {maximumFractionDigits:places}) + unit :
        '<span class="muted">缺数据</span>') + '</dd></div>';
    }).join('');
    return `<article><h2>JVM 现场 · 五分钟</h2>
      <small>${stamp(observation.start)} — ${stamp(observation.end)}</small>
      <dl class="jvm-snapshot">${values}</dl>
      <p class="warn">按 Pod 名称匹配。原始序列未核实 UID，仅供排查，不参与恢复判定。</p>
      <small>GC 暂停表示耗时。请求计数无法推算 P95，缺少 5xx 序列时错误率未知。</small></article>`;
  }
  function render() {
    const i = current, entry = latest(), change = applied();
    const pod = change && podResult(change);
    const service = change && events.find(e => e.type === 'service_verification' &&
      e.result.feedback_id === change.event_id)?.result;
    const leadWithPod = pod && verdict(pod).tone !== 'good' && service?.outcome === 'recovered';
    const watches = !change ? '' : leadWithPod ?
      verification(change) + serviceVerification(change) : serviceVerification(change) + verification(change);
    byId('detail').innerHTML = `<div class="row split">
      <div><small class="warn">${esc(i.rule)} · ${esc(i.severity)} · ${i.resolved_at ? '告警已解除' : '告警中'}</small>
      <h3>${esc(i.pod)}</h3><p class="muted">${esc(i.cluster)} / ${esc(i.namespace)} · ${stamp(i.starts_at)}</p></div>
      <div class="row">${snapshotEnabled ? '<button data-action="check_sources">检查指标来源</button><button data-action="snapshot">查看 JVM 现场</button>' : ''}
      <button class="primary" data-action="${i.personal_id ? 'compare' : 'takeover'}">
      ${i.personal_id ? (entry ? '重新对比' : '对比历史指标') : '接手调查'}</button></div></div>
      <div class="grid"><div>${watches}
      <div id="source-check" tabindex="-1" aria-live="polite"></div>
      <div id="live-observation" aria-live="polite">${snapshotView()}</div>
      ${entry ? evidencePanel(entry.result) + serviceComparison(entry.result) + comparison(entry.result) + advice(entry) :
        `<article><h2>${i.personal_id ? '调查已接手' : '等待接手'}</h2><p>${i.personal_id ?
          '对比告警前后各五分钟的 Prometheus 指标，检查 CPU、流量、延迟和错误率。' :
          '接手会核对 Pod 身份并创建个人调查会话，不会执行采样或变更。'}</p></article>`}
      </div>${timeline()}</div>`;
  }
  function act(action, index, ref, kind) {
    run(async () => {
      if (action === 'takeover') {
        const taken = await request(api(current.session_id) + '/takeover', {});
        current.personal_id = taken.session_id;
        current.taken_at = taken.taken_at;
        await select(current);
        return;
      }
      if (action === 'check_target') {
        const panel = byId('identity-check');
        panel.textContent = '';
        byId('notice').textContent = '正在核对告警实例…';
        const result = await request(api(current.personal_id) + '/incident-review', {action});
        panel.textContent = stamp(result.checked_at) + ' · Pod UID 与告警一致 · ' + result.pod_uid +
          '。仅核对实例身份，仍需检查 JVM 是否重启。';
        return;
      }
      if (action === 'check_sources') {
        const panel = byId('source-check');
        panel.replaceChildren();
        byId('notice').textContent = '正在核对 Pod 身份、两种采集标签与标准规则…';
        const response = await request(api(current.personal_id) + '/incident-review', {action});
        panel.innerHTML = sourceView(response.sources);
        panel.focus();
        return;
      }
      if (action === 'snapshot') {
        observation = null;
        const panel = byId('live-observation');
        panel.replaceChildren();
        byId('notice').textContent = '正在核对 Pod 身份并读取最近五分钟的 JVM 指标…';
        const response = await request(api(current.personal_id) + '/incident-review', {action});
        observation = response.observation;
        panel.innerHTML = snapshotView();
        panel.scrollIntoView({block:'nearest'});
        return;
      }
      let body = {action};
      if (action === 'recheck') {
        body.comparison_id = latest().event_id;
        byId('notice').textContent = '正在重查告警前后窗口、核对证据并重新分析…';
      }
      if (action === 'confirm_cause') body.verification_id = index;
      if (action === 'verify') body.feedback_id = applied().event_id;
      if (Object.hasOwn(decisions,action)) {
        const entry = latest();
        body = {action:'feedback', comparison_id:entry.event_id, decision:action,
          recommendation:entry.result.recommendations[index].id};
        if (ref) body.change_ref = ref;
        if (kind) body.change_kind = kind;
      }
      const result = await request(api(current.personal_id) + '/incident-review', body);
      if (result.replayed) {
        await select(current);
        return '该变更已记录，保留原观察时间。当前复测对象为 ' + (applied()?.result.change_ref || '最新变更') + '。';
      }
      events.unshift({event_id:result.event_id, result:result.result, type:'incident_' +
        ({compare:'comparison',recheck:'comparison',verify:'verification',feedback:'feedback',confirm_cause:'cause'})[body.action]});
      render();
      if (action === 'recheck') {
        byId('evidence-gaps').focus();
        return '已保存新对比，原变更和复测仍关联原始证据。';
      }
      if (action === 'applied') byId('detail').querySelector('article').scrollIntoView({block:'start'});
      else if (body.action === 'feedback') byId('detail').querySelectorAll('form')[index].closest('.line').scrollIntoView({block:'nearest'});
    });
  }
  byId('refresh').onclick = refresh;
  byId('search').oninput = list;
  byId('queue').onclick = e => {
    const button = e.target.closest('button');
    if (button) run(() => select(items.find(i => i.session_id === button.dataset.source)));
  };
  byId('detail').onclick = e => {
    const b = e.target.closest('[data-action]');
    if (b) act(b.dataset.action,b.dataset.index);
  };
  byId('detail').onsubmit = e => {
    e.preventDefault();
    act('applied',e.target.dataset.index,e.target.elements.ref.value.trim(),e.target.elements.kind.value);
  };
  refresh();
})();
