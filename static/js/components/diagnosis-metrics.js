// Shared display units for recorded five-minute incident windows.
(() => {
  'use strict';
  const names = {business_thread_hotspot:'业务方法热点', traffic_or_queue_growth:'流量增长',
    gc_cpu_pressure:'GC 压力', cpu_throttling:'CPU 限流', lock_spin_or_contention:'锁竞争',
    release_correlation:'发布版本差异', collect_context:'补充现场证据'};
  const decisions = {accepted:'已采纳', rejected:'已驳回', applied:'已处置'};
  const effects = {recovered:'已恢复', partially_recovered:'部分恢复', unknown:'证据不足',
    not_recovered:'未恢复', relapsed:'故障复发'};
  const metrics = {
    cpu_cores:['CPU 核数',''], requests_per_minute:['每分钟请求',''],
    error_ratio:['最高错误率','%'], p95_ms:['最高 P95',' ms'],
    gc_cpu_ratio:['GC 占比','%'], throttle_ratio:['限流比例','%'],
    blocked_threads:['阻塞线程',''], hot_method_ratio:['热点占比','%']
  };
  const fmt = (k,v) => Number.isFinite(v) ?
    +(v * (metrics[k][1] === '%' ? 100 : 1)).toFixed(3) + metrics[k][1] : '缺数据';
  const reasons = {
    missing_baseline:'缺少有效的告警前流量基线', insufficient_requests:'请求量不足或采样不完整',
    low_traffic:'流量低于基线的 80%', missing_p95_ms:'缺少 P95 数据', missing_error_ratio:'缺少错误率数据',
    high_p95_ms:'P95 未达标', high_error_ratio:'错误率未达标', missing_signal:'原异常指标不完整',
    signal_persists:'部分窗口仍有原异常信号', no_target_signal:'本次建议没有可直接复测的 Pod 信号'
  };

  function delta(key, from, to) {
    if (!Number.isFinite(from) || !Number.isFinite(to)) return '缺数据';
    if (to === from) return '持平';
    const ratio = metrics[key][1] === '%';
    const raw = ratio ? (to - from) * 100 : from > 0 ? (to - from) / from * 100 : to - from;
    const unit = ratio ? ' 个百分点' : from > 0 ? '%' : metrics[key][1];
    const n = Math.abs(raw);
    const magnitude = n < .001 ? '<0.001' : String(+n.toFixed(3));
    return (raw > 0 ? '增加 ' : '减少 ') + magnitude + unit;
  }

  function checkText(check, index, baseline) {
    const status = {recovered:'业务达标',not_recovered:'业务越线',unknown:'证据不足'};
    const parts = ['复测 ' + (index + 1)];
    const end = new Date(check.end * 1000);
    if (Number.isFinite(check.end) && Number.isFinite(end.getTime())) {
      parts.push('截至 ' + end.toLocaleString('zh-CN', {hour12:false}));
    }
    parts.push(Object.hasOwn(status, check.state) ? status[check.state] : status.unknown);
    const rpm = check.metrics?.requests_per_minute;
    const ratio = Number.isFinite(rpm) && Number.isFinite(baseline) && baseline > 0
      ? rpm / baseline : check.traffic_ratio;
    if (Number.isFinite(ratio)) parts.push('流量为基线的 ' + fmt('error_ratio', ratio));
    if (Array.isArray(check.reasons)) {
      check.reasons.forEach(key => { if (Object.hasOwn(reasons, key)) parts.push(reasons[key]); });
    }
    return parts.join(' · ');
  }

  window.DiagnosisMetrics = Object.freeze({metrics, fmt, reasons, delta, checkText, names, decisions, effects});
})();
