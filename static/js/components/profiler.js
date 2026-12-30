/**
 * 性能分析组件
 * 处理 async-profiler、JFR、线程/堆 Dump 等任务
 */

// ── State ─────────────────────────────────────────────────────────────────
// _pfTaskId, _pfPollTimer, _pfStart, _pfDur, _pfLL, _pfTasksByConn 在 app-ui.js 中声明

// 设置采样任务
function pfSetTask(connId, task) {
  if (!window._pfTasksByConn) window._pfTasksByConn = {};
  window._pfTasksByConn[connId] = task;
}

// 获取采样任务
function pfGetTask(connId) {
  return _pfTasksByConn[connId] || null;
}

// 获取当前任务的采样状态
function getPfState() {
  return {
    taskId: _pfTaskId,
    pollTimer: _pfPollTimer,
    start: _pfStart,
    duration: _pfDur,
    lastLines: _pfLL,
    pollingForConn: null
  };
}

// 设置采样模式
function pfSetMode(mode) {
  // 更新 UI 模式选择
  const el = document.querySelector(`.pf-mode-${mode}`);
  if (el) {
    document.querySelectorAll('.pf-mode-btn').forEach(b => b.classList.remove('active'));
    el.classList.add('active');
  }
}

// 设置采样持续时间
function pfSetDur(s) {
  _pfDur = s;
  document.getElementById('pfDurSlider').value = s;
  document.getElementById('pfDurVal').textContent = s + 's';
}

// 开始采样任务
async function startProfilerTask(connId, mode, duration) {
  const conn = getCurrentConnection();
  if (!conn) {
    toast('请先选择连接', 'error');
    return;
  }
  
  try {
    const resp = await safePost('/api/profile/start', {
      connection_id: connId,
      type: mode,
      duration: duration
    });
    
    _pfTaskId = resp.task_id;
    _pfStart = Date.now();
    _pfDur = duration;
    _pfLL = 0;
    
    pfSetTask(connId, {
      taskId: resp.task_id,
      startTime: _pfStart,
      duration,
      status: 'running',
      logLines: []
    });
    
    // 启动轮询
    pollProfilerStatus(connId);
    toast(`采样任务已启动 (${mode})`, 'success');
  } catch (e) {
    toast('启动采样失败: ' + e.message, 'error');
  }
}

// 轮询采样状态
async function pollProfilerStatus(connId) {
  if (!_pfTaskId) return;
  const taskId = _pfTaskId;
  
  try {
    const resp = await safePost('/api/profile/status', {
      task_id: _pfTaskId
    });
    
    if (taskId !== _pfTaskId) return;
    const task = pfGetTask(connId);
    if (task) {
      task.status = resp.status;
      task.logLines = resp.logs || [];
      task.progress = resp.progress;
    }
    
    // 更新 UI
    renderProfilerStatus(resp);
    
    if (['completed', 'failed', 'stopped'].includes(resp.status)) {
      _pfPollTimer = null;
      _pfTaskId = null;
    } else {
      _pfPollTimer = setTimeout(() => pollProfilerStatus(connId), resp.recovery_required ? 8000 : 2000);
    }
  } catch (e) {
    console.error('轮询采样状态失败:', e);
  }
}

// 渲染采样状态
function renderProfilerStatus(resp) {
  const el = document.getElementById('pfStatus');
  if (!el) return;
  
  el.innerHTML = `
    <div class="pf-status">
      <span class="pf-status-label">状态:</span>
      <span class="pf-status-value pf-status-${resp.status}">${resp.recovery_required ? '待核实' : resp.status}</span>
      <span class="pf-progress">${resp.progress || 0}%</span>
    </div>`;
}

// 停止采样
async function stopProfilerTask() {
  if (!_pfTaskId) return;
  
  try {
    const result = await safePost('/api/profile/stop', { task_id: _pfTaskId });
    if (!result.ok) throw new Error(result.msg || '无法停止');
    toast('已请求中断，等待采样结束', 'info');
  } catch (e) {
    toast('停止采样失败: ' + e.message, 'error');
  }
}

// 导出
if (typeof module !== 'undefined' && module.exports) {
  module.exports = {
    pfSetTask,
    pfGetTask,
    getPfState,
    pfSetMode,
    pfSetDur,
    startProfilerTask,
    pollProfilerStatus,
    stopProfilerTask,
    renderProfilerStatus
  };
}

// ── Phase 7 新增：支持从诊断中心启动 ─────────────────────
// 从诊断中心启动性能采样
async function startProfilerFromDiagnosisCenter(connId, mode, duration) {
  if (!connId) {
    toast('请先建立连接', 'error');
    return;
  }
  
  try {
    const resp = await safePost('/api/profiler/tasks', {
      connection_id: connId,
      type: mode || 'cpu',
      duration: duration || 60
    });
    
    if (!resp.success) {
      toast('启动采样失败: ' + (resp.error || '未知错误'), 'error');
      return;
    }
    
    // 启动任务
    const startResp = await safePost('/api/profiler/tasks/' + resp.task_id + '/start');
    
    if (startResp.success) {
      toast('性能采样已启动（任务ID: ' + resp.task_id + '）', 'success');
      
      // 如果需要轮询状态，可以在这里启动
      if (typeof window.dcStartProfilerPoll === 'function') {
        window.dcStartProfilerPoll(resp.task_id);
      }
    } else {
      toast('启动任务失败', 'error');
    }
  } catch (e) {
    toast('启动性能采样失败: ' + e.message, 'error');
  }
}

// 暴露给诊断中心调用
window.startProfilerFromDiagnosisCenter = startProfilerFromDiagnosisCenter;
