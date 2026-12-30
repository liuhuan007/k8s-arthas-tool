// Shared by the diagnosis and task pages. Keep one request in flight per page.
const runtimeHints = {
  database_busy: ['数据库忙', '任务写入受阻，请稍后刷新并核对任务状态'],
  database_unreadable: ['数据库不可读', '登录和任务查询受影响，请检查数据库文件和访问权限'],
  database_incompatible: ['数据库异常', '任务不可用，请核对数据库版本和启动检查结果'],
  database_readonly: ['数据库只读', '任务无法写入，请检查数据库写权限'],
  database_unwritable: ['数据库目录异常', '任务写入受阻，请检查目录写权限'],
  database_disk_low: ['数据库空间不足', '任务写入有风险，请释放数据库所在磁盘空间'],
  output_disk_low: ['采集空间不足', '新采集暂停，请清理或扩容采集盘'],
  output_unwritable: ['采集目录异常', '新采集暂停，请检查输出目录和写权限'],
  sampling_recovery_failed: ['采样核对失败', '历史任务可能缺少终态，请检查恢复日志，核对任务中心后再操作'],
  scheduler_stopped: ['调度已停止', '定时任务受影响，请核对在途任务并恢复调度服务'],
  scheduler_stalled: ['调度延迟', '请检查调度日志和数据库状态，核对是否漏执行'],
};
let healthPending, healthTimer;

function checkServerHealth() {
  if (healthPending) return healthPending;
  healthPending = (async () => {
    let data, ready = false;
    try {
      const response = await fetch('/api/health?details=1', {
        signal: AbortSignal.timeout(3000), cache: 'no-store'
      });
      data = await response.json();
      ready = response.ok && data?.ok === true && data.status === 'ready';
    } catch {
      data = null;
    }
    const hints = (data?.issues || []).map(code => runtimeHints[code]).filter(Boolean);
    const label = ready ? '服务在线' : !data ? '服务不可达' :
      data.status === 'initializing' ? '启动中' : hints[0]?.[0] || '服务异常';
    const info = hints.map(([name, action]) => name + ' · ' + action);
    if (!ready && !info.length) info.push('请检查服务启动日志和网络连接');
    if (data?.last_success_at) info.push('最近正常 ' + new Date(data.last_success_at).toLocaleString());
    const dot = document.getElementById('svDot');
    const lbl = document.getElementById('svLbl');
    if (dot) dot.className = ready ? 'dot live ok' : 'dot err';
    if (lbl) {
      if (lbl.textContent !== label) lbl.textContent = label;
      lbl.title = info.join('\n');
      lbl.setAttribute('aria-label', [label, ...info].join('，'));
    }
    return ready;
  })().finally(() => { healthPending = null; });
  return healthPending;
}

function startHealthPolling() {
  if (healthTimer) return;
  checkServerHealth();
  healthTimer = setInterval(checkServerHealth, 8000);
}
