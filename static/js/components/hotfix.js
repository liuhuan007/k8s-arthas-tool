// A revision is valid only while the workspace still points at its original JVM.
let _hfState = {};
const hfEl = id => document.getElementById(id);
const hfDigest = value => typeof value === 'string' && /^[a-f0-9]{64}$/.test(value);
const hfPath = (value, suffix) => typeof value === 'string' && value.endsWith(suffix);
function hfLockSelection(label, digest) {
  _hfState.selection = label;
  hfEl('hfClassName').readOnly = true;
  hfEl('btnSwitchHotfixClass').disabled = false;
  hfEl('hfSourceBinding').textContent = '当前选择 · ' + label + (digest ? ' · SHA256 ' + digest : '');
}
function hfUnlockSelection() {
  _hfState.selection = null;
  hfEl('hfClassName').readOnly = false;
  hfEl('btnSwitchHotfixClass').disabled = true;
  hfEl('hfSourceBinding').textContent = '';
}
function hotfixSwitchClass() {
  syncHotfixTarget(hfContext());
  if ((_hfState.hasUnsavedChanges || _hfState.uploadedFile || _hfState.compiledClass) &&
      !confirm('切换将清空当前工作台的候选及未保存编辑；已保存文件和变更单仍保留。继续吗？')) return;
  syncHotfixTarget(hfContext(), true);
  hfEl('hfClassName').value = '';
  hfEl('hfClassName').focus();
}
function hfContext() {
  return window.ConnectionWorkspace?.getDiagnosisContext?.();
}

function syncHotfixTarget(context, reset = false) {
  const target = context?.scope?.runtime_target;
  const key = JSON.stringify(target || null);
  if (!hfEl('hfTarget') || (!reset && key === _hfState.key)) return;
  const changed = !!_hfState.connectionId && key !== _hfState.key;
  _hfState = {key, connectionId: target?.connection_id};
  hfEl('hfChanges').open = false;
  hfEl('hfChangeList').replaceChildren();
  hfEl('hfChangeStatus').textContent = '';
  hfEl('hfTarget').textContent = target
    ? (changed ? '目标已切换，已清空上次候选。' : '') +
      [target.cluster_name, target.namespace, target.pod_name, target.container_name].join(' / ') +
      ' · PID ' + (target.java_pid || '待核对')
    : '请先选择已连接 Arthas 的目标';
  for (const id of ['hfEditor', 'btnSaveEdit', 'hfSourceView', 'hfEditStatus', 'hfCompileOutput',
                    'hfRedefineOutput', 'hfVerificationReport']) hfEl(id).style.display = 'none';
  for (const id of ['hfSourceCode', 'hfUploadStatus', 'hfCompileOutput', 'hfRedefineOutput', 'hfReportContent'])
    hfEl(id).textContent = '';
  hfEl('btnVerify').textContent = '查看验证清单';
  hfEl('hfEditor').value = '';
  hfEl('hfFileUpload').value = '';
  hfEl('hfOriginalFile').value = '';
  hfUnlockSelection();
  if (changed) hfEl('hfClassName').value = '';
  hfEl('btnEditJava').disabled = hfEl('btnCompile').disabled = true;
  hfEl('btnSaveEdit').disabled = hfEl('btnJad').disabled = false;
  hfEl('btnJad').textContent = '🔍 查看源码';
  hfEl('btnCompile').textContent = '🔨 执行 mc 编译';
  hfEl('btnSaveEdit').textContent = '💾 保存修改';
  hfCandidate(null);
}

function hfCandidate(data) {
  const path = data?.class_file || data?.file_path;
  const valid = hfPath(path, '.class') && hfDigest(data.sha256);
  if (valid && !_hfState.selection) {
    if (data.class_name) {
      _hfState.className = data.class_name;
      hfEl('hfClassName').value = data.class_name;
    }
    hfLockSelection(data.class_name || data.file_name || path.split('/').pop(), data.sha256);
  }
  _hfState.compiledClass = valid ? path : null;
  _hfState.sha256 = valid ? data.sha256 : null;
  _hfState.backupId = null;
  _hfState.original = null;
  _hfState.checked = false;
  hfEl('btnBackupClass').disabled = hfEl('btnOriginal').disabled = !valid;
  hfEl('btnRedefine').textContent = '打开诊断评估';
  hfEl('hfStructure').textContent = valid ? '未提供原版，仅可评估风险。选择发布包中的原版可检查类结构。' : '';
  hfEl('btnRedefine').disabled = !valid;
  hfEl('hfRedefineOutput').style.display = 'none';
  hfEl('hfCandidate').textContent = valid
    ? [data.class_name || data.file_name, data.class_loader && '加载器 ' + data.class_loader,
       'SHA256 ' + data.sha256, '尚未执行'].filter(Boolean).join(' · ')
    : '请先编译已保存的源码或上传 .class 文件';
}

function hfInvalidate() {
  _hfState.version = (_hfState.version || 0) + 1;
  hfCandidate(null);
  hfEl('hfCompileOutput').style.display = 'none';
  hfEl('btnCompile').disabled = true;
  hfEl('btnCompile').textContent = '🔨 执行 mc 编译';
  hfEl('btnSaveEdit').disabled = false;
  hfEl('btnSaveEdit').textContent = '💾 保存修改';
}

function hfCurrent(state, version) {
  syncHotfixTarget(hfContext());
  return state === _hfState && state.version === version;
}

async function hotfixJad() {
  let connId = getCurrentConnectionId();
  if (!connId) {
    await showConnectionSelectorForHotfix();
    connId = getCurrentConnectionId();
  }
  if (!connId || hfContext()?.scope?.runtime_target?.connection_id !== connId) return alert('请选择当前 Arthas 连接');
  const className = hfEl('hfClassName').value.trim();
  if (!className) return alert('请输入类名');
  if (_hfState.hasUnsavedChanges && !confirm('重新查看将丢弃未保存的修改，继续吗？')) return;
  syncHotfixTarget(hfContext(), true);
  const state = _hfState;
  hfLockSelection('正在读取 ' + className);
  const btn = hfEl('btnJad');
  btn.disabled = true;
  btn.textContent = '查看中…';
  try {
    const resp = await fetch('/api/hotfix/jad', {
      method:'POST', credentials:'include', headers:{'Content-Type':'application/json'},
      body:JSON.stringify({connection_id:connId, class_name:className})
    });
    const data = await resp.json();
    if (!hfCurrent(state) || hfEl('hfClassName').value.trim() !== className) return;
    if (!resp.ok || !data.ok || !hfPath(data.artifact_path, '.java') || !hfDigest(data.sha256) ||
        data.class_name !== className || typeof data.source_code !== 'string' || !data.source_code.trim())
      throw new Error(data.error || '源码、类名或版本摘要未确认');
    _hfState.uploadedFile = data.artifact_path;
    state.sourceSha256 = data.sha256;
    state.className = className;
    hfLockSelection(className + ' · 原始源码', data.sha256);
    state.sourceCode = data.source_code;
    hfEl('hfSourceCode').textContent = data.source_code;
    hfEl('hfSourceView').style.display = 'block';
    hfEl('btnEditJava').disabled = false;
    document.getElementById('btnCompile').disabled = false;
  } catch (error) {
    if (hfCurrent(state)) {
      hfUnlockSelection();
      hfEl('hfUploadStatus').textContent = '查看失败 · ' + error.message;
    }
  } finally {
    if (state === _hfState) {
      btn.disabled = false;
      btn.textContent = '🔍 查看源码';
    }
  }
}

function hotfixEnableEdit() {
  const editor = document.getElementById('hfEditor');
  const saveBtn = document.getElementById('btnSaveEdit');
  const editStatus = document.getElementById('hfEditStatus');
  
  // ✅ 安全检查: 确保元素存在
  if (!editor) {
    console.error('[Hotfix] hfEditor 元素不存在');
    alert('编辑器未找到，请刷新页面重试');
    return;
  }
  
  if (!saveBtn) {
    console.error('[Hotfix] btnSaveEdit 元素不存在');
    alert('保存按钮未找到，请刷新页面重试');
    return;
  }
  
  if (!editStatus) {
    console.error('[Hotfix] hfEditStatus 元素不存在');
    return;
  }
  
  console.log('[Hotfix EnableEdit] 开始启用编辑模式');
  console.log('[Hotfix EnableEdit] saveBtn 当前 display:', saveBtn.style.display);
  
  // ✅ 确保步骤 2 区域可见 (如果父容器被隐藏)
  const step2Container = editor.closest('.hotfix-step');
  if (step2Container && step2Container.style.display === 'none') {
    console.log('[Hotfix EnableEdit] 步骤 2 区域被隐藏，显示它');
    step2Container.style.display = '';
  }
  
  if (editor.style.display === "block") return editor.focus();
  editor.value = _hfState.sourceCode || '';
  editor.style.display = 'block';
  
  // ✅ 显示保存按钮
  saveBtn.style.display = 'inline-block';
  console.log('[Hotfix EnableEdit] 保存按钮已显示');
  
  editStatus.style.display = 'block';
  editStatus.textContent = '️ 编辑模式：修改后请点击"保存修改"按钮';
  editor.focus();
  
  // ✅ 滚动到步骤 2 区域
  if (step2Container) {
    step2Container.scrollIntoView({ behavior: 'smooth', block: 'center' });
  }
  
  if (!editor.dataset.bound) {
    editor.dataset.bound = 'true';
    editor.addEventListener('input', () => {
      hfInvalidate();
      _hfState.hasUnsavedChanges = true;
      editStatus.style.display = 'block';
      editStatus.textContent = '检测到未保存的修改，请先保存再编译';
      editStatus.style.color = 'var(--warn)';
    });
  }
}

function hotfixEditJava() {
  hotfixEnableEdit();
}

async function hotfixSaveEdit() {
  const connId = getCurrentConnectionId();
  const content = hfEl('hfEditor').value;
  if (!content.trim()) return alert('源码不能为空');
  syncHotfixTarget(hfContext());
  if (!connId || connId !== _hfState.connectionId || !hfPath(_hfState.uploadedFile, '.java') ||
      !hfDigest(_hfState.sourceSha256)) return;
  hfInvalidate();
  const state = _hfState, version = state.version;
  const btn = hfEl('btnSaveEdit'), status = hfEl('hfEditStatus');
  btn.disabled = true;
  status.style.display = 'block';
  status.textContent = '正在保存…';
  const body = new FormData();
  body.append('connection_id', connId);
  body.append('file_path', state.uploadedFile);
  body.append('content', content);
  try {
    const resp = await fetch('/api/hotfix/save-edit', {method:'POST', credentials:'include', body});
    const data = await resp.json();
    if (!hfCurrent(state, version)) return;
    if (!resp.ok || !data.ok || !hfPath(data.file_path, '.java') ||
        data.file_path === state.uploadedFile || !hfDigest(data.sha256))
      throw new Error(data.error || '未取得独立保存版本及摘要');
    state.uploadedFile = data.file_path;
    state.sourceSha256 = data.sha256;
    state.hasUnsavedChanges = false;
    hfLockSelection((state.className || data.file_path.split('/').pop()) + ' · 已保存版本', data.sha256);
    status.textContent = '已另存修改，原始源码保留。现在可以编译。';
    status.style.color = 'var(--ok)';
    hfEl('btnCompile').disabled = false;
  } catch (err) {
    if (hfCurrent(state, version)) {
      status.textContent = '保存失败 · ' + err.message;
      status.style.color = 'var(--err)';
    }
  } finally {
    if (hfCurrent(state, version)) btn.disabled = false;
  }
}

async function hotfixUploadFile(input) {
  const file = input.files[0];
  input.value = '';
  const connId = getCurrentConnectionId();
  if (!file || !connId || hfContext()?.scope?.runtime_target?.connection_id !== connId) return;
  if (_hfState.hasUnsavedChanges && !confirm('上传将丢弃未保存的修改，继续吗？')) return;
  syncHotfixTarget(hfContext(), true);
  hfEl('hfClassName').value = '';
  const state = _hfState, status = hfEl('hfUploadStatus');
  hfLockSelection('正在上传 ' + file.name);
  status.textContent = '上传中…';
  const body = new FormData();
  body.append('file', file);
  body.append('connection_id', connId);
  try {
    const resp = await fetch('/api/hotfix/upload', {method:'POST', credentials:'include', body});
    const data = await resp.json();
    if (!hfCurrent(state)) return;
    const extension = file.name.endsWith('.java') ? '.java' : '.class';
    if (!resp.ok || !data.ok || !hfPath(data.file_path, extension) || !hfDigest(data.sha256) ||
        typeof data.file_name !== 'string' || data.file_name !== file.name)
      throw new Error(data.error || '上传文件或摘要未确认');
    state.uploadedFile = data.file_path;
    if (extension === '.java') state.sourceSha256 = data.sha256;
    hfLockSelection(file.name + (extension === '.class' ? ' · 实际类名待检查' : ' · 已上传源码'), data.sha256);
    status.textContent = '已上传 ' + data.file_name + ' · ' + data.file_size + ' 字节';
    hfEl('btnCompile').disabled = extension !== '.java';
    hfCandidate(data);
  } catch (error) {
    if (hfCurrent(state)) {
      hfUnlockSelection();
      status.textContent = '上传失败 · ' + error.message;
    }
  }
}

async function hotfixCompile() {
  const connId = getCurrentConnectionId();
  syncHotfixTarget(hfContext());
  if (!connId || connId !== _hfState.connectionId || _hfState.hasUnsavedChanges) return;
  if (!_hfState.uploadedFile) return alert('请先查看源码或上传 Java 文件');
  if (!hfPath(_hfState.uploadedFile, '.java') || !hfDigest(_hfState.sourceSha256) ||
      (_hfState.className && hfEl('hfClassName').value.trim() !== _hfState.className)) return;
  hfInvalidate();
  const state = _hfState, version = state.version;
  const output = hfEl('hfCompileOutput');
  output.style.display = 'block';
  output.textContent = '正在核对类加载器并编译…';
  try {
    const resp = await fetch('/api/hotfix/compile', {
      method:'POST', credentials:'include', headers:{'Content-Type':'application/json'},
      body:JSON.stringify({connection_id:connId, java_file_path:state.uploadedFile,
        source_sha256:state.sourceSha256, expected_class_name:state.className || undefined})
    });
    const data = await resp.json();
    if (!hfCurrent(state, version)) return;
    if (!resp.ok || !data.ok || !hfPath(data.class_file, '.class') ||
        data.java_file_path !== state.uploadedFile || data.source_sha256 !== state.sourceSha256 ||
        typeof data.class_name !== 'string' || !data.class_name.trim() ||
        (state.className && data.class_name !== state.className))
      throw new Error(data.error || '编译候选与当前源码版本或目标类不一致');
    hfCandidate(data);
    if (!state.compiledClass) throw new Error('文件或校验值缺失');
    output.textContent = data.output || '已生成候选类';
    output.style.color = 'var(--tx)';
  } catch (error) {
    if (hfCurrent(state, version)) {
      output.textContent = '编译失败 · ' + error.message;
      output.style.color = 'var(--err)';
    }
  } finally {
    if (hfCurrent(state, version)) hfEl('btnCompile').disabled = false;
  }
}

function hfArtifact(state) {
  return {connection_id:state.connectionId, class_file_path:state.compiledClass, artifact_sha256:state.sha256};
}

async function hotfixBackup() {
  syncHotfixTarget(hfContext());
  const state = _hfState;
  if (!state.compiledClass || hfEl('btnBackupClass').disabled) return;
  const version = state.version = (state.version || 0) + 1;
  const view = hfEl('hfRedefineOutput');
  const btn = hfEl('btnBackupClass');
  btn.disabled = hfEl('btnOriginal').disabled = hfEl('btnRedefine').disabled = true;
  view.style.display = 'block';
  view.style.color = 'var(--warn)';
  view.textContent = '正在确认目标类和 JVM…';
  const post = async (url, payload) => {
    const resp = await fetch('/api/hotfix/' + url, {
      method:'POST', credentials:'include', headers:{'Content-Type':'application/json'}, body:JSON.stringify(payload)
    });
    const data = await resp.json();
    if (!resp.ok || !data.ok) throw new Error(data.error || '无法确认备份状态');
    return data;
  };
  try {
    const info = await post('candidate', hfArtifact(state));
    if (!hfCurrent(state, version)) return;
    const target = hfContext()?.scope?.runtime_target;
    if (!target || !info.identity || info.artifact_sha256 !== state.sha256 ||
        info.connection_id !== state.connectionId || info.class_file_path !== state.compiledClass ||
        (target.java_pid && String(info.identity.pid) !== String(target.java_pid)) ||
        (target.container_name && target.container_name !== info.identity.container)) {
      throw new Error('备份目标与当前连接不一致');
    }
    if (!confirm(['备份运行中类 ' + info.structure.name,
      [target.cluster_name, target.namespace, target.pod_name, info.identity.container].join(' / '),
      'PID ' + info.identity.pid + ' · Pod UID ' + info.identity.pod_uid,
      '将使用 Arthas 导出一个类，在容器临时目录写入并回传字节码。不会执行热更新。'].join('\n'))) {
      view.textContent = '已取消，未导出类文件';
      return;
    }
    view.textContent = '正在导出并校验备份，请勿重复操作…';
    const result = await post('backup', {...hfArtifact(state), identity:info.identity, confirmed:true});
    if (!hfCurrent(state, version)) return;
    if (!result.backup_id || !result.original?.artifact_sha256 || result.name !== info.structure.name)
      throw new Error('备份回执不完整，请检查审计记录');
    state.original = result.original;
    state.backupId = result.backup_id;
    if (hfEl('hfChanges').open) hfEl('hfReloadChanges').click();
    state.checked = false;
    await hotfixRedefine();
  } catch (error) {
    if (hfCurrent(state, version)) view.textContent = '备份未确认 · ' + error.message;
  } finally {
    if (hfCurrent(state, version)) btn.disabled = hfEl('btnOriginal').disabled = hfEl('btnRedefine').disabled = false;
  }
}

async function hotfixOriginal(input) {
  const file = input.files[0];
  input.value = '';
  syncHotfixTarget(hfContext());
  const state = _hfState;
  if (!state.compiledClass || !file) return;
  const version = state.version = (state.version || 0) + 1;
  const view = hfEl('hfStructure');
  state.backupId = null;
  state.original = null;
  state.checked = false;
  hfEl('btnBackupClass').disabled = hfEl('btnOriginal').disabled = hfEl('btnRedefine').disabled = true;
  hfEl('hfRedefineOutput').style.display = 'none';
  view.textContent = '正在保存原版…';
  const body = new FormData();
  body.append('connection_id', state.connectionId);
  body.append('file', file);
  try {
    if (!file.name.endsWith('.class')) throw new Error('请选择 .class 文件');
    const resp = await fetch('/api/hotfix/upload', {method:'POST', credentials:'include', body});
    const data = await resp.json();
    if (!hfCurrent(state, version)) return;
    if (!resp.ok || !data.ok || !data.file_path?.endsWith('.class') || !/^[a-f0-9]{64}$/.test(data.sha256))
      throw new Error(data.error || '未取得原版文件摘要');
    state.original = {class_file_path:data.file_path, artifact_sha256:data.sha256};
    view.textContent = '原版 ' + file.name + ' · SHA256 ' + data.sha256;
    hfEl('btnRedefine').textContent = '重新检查结构';
    await hotfixRedefine();
  } catch (error) {
    if (hfCurrent(state, version)) view.textContent = '原版未保存 · ' + error.message + '，请重新选择';
  } finally {
    if (hfCurrent(state, version)) hfEl('btnBackupClass').disabled = hfEl('btnOriginal').disabled = false;
  }
}

async function hotfixRedefine() {
  const connId = getCurrentConnectionId();
  if (!connId) {
    alert('请先建立连接');
    return;
  }

  syncHotfixTarget(hfContext());
  const classFilePath = connId === _hfState.connectionId && !_hfState.hasUnsavedChanges && _hfState.compiledClass;
  if (!classFilePath) {
    alert('请先编译或上传 .class 文件');
    return;
  }

  const context = window.ConnectionWorkspace && typeof window.ConnectionWorkspace.getDiagnosisContext === 'function'
    ? window.ConnectionWorkspace.getDiagnosisContext()
    : null;
  if (!context || !Object.keys(context).length) {
    alert('无法获取当前 Pod 诊断范围，请先在连接工作台选择目标');
    return;
  }
  if (!_hfState.backupId && typeof window.openDiagnosisAgent !== 'function') {
    alert('诊断工作台尚未加载，请刷新页面后重试');
    return;
  }

  const output = document.getElementById('hfRedefineOutput');
  output.style.display = 'block';
  output.style.color = 'var(--warn)';
  const btn = hfEl('btnRedefine');
  const state = _hfState, version = state.version;
  const target = context.scope.runtime_target;
  if (state.original && !state.checked) btn.textContent = '重新检查结构';
  btn.disabled = hfEl('btnBackupClass').disabled = hfEl('btnOriginal').disabled = true;
  output.textContent = '正在复核 JVM 和候选文件…';
  try {
    const resp = await fetch('/api/hotfix/candidate', {
      method:'POST', credentials:'include', headers:{'Content-Type':'application/json'},
      body:JSON.stringify({...hfArtifact(state), original:state.original || undefined, backup_id:state.backupId || undefined})
    });
    const data = await resp.json();
    if (!hfCurrent(state, version) || state.compiledClass !== classFilePath) return;
    if (!resp.ok || !data.ok) throw new Error(data.error || '候选文件不可用');
    if (!['review_only', 'blocked'].includes(data.status) || !data.artifact_id || data.artifact_sha256 !== state.sha256 ||
        data.class_file_path !== classFilePath || data.connection_id !== connId ||
        (target.java_pid && String(target.java_pid) !== String(data.pid)) ||
        (target.container_name && target.container_name !== data.container)) {
      throw new Error('目标或候选文件已变化，请重新核对');
    }
    const shape = data.structure;
    if (!shape || (state.backupId && shape.backup_id !== state.backupId) || (state.original ? shape.original_sha256 !== state.original.artifact_sha256 :
        shape.status !== 'missing_original')) throw new Error('结构检查结果与原版不一致');
    const lines = [shape.name + ' · Java ' + shape.java_release + ' · ' + shape.field_count + ' 个字段 · ' +
      shape.method_count + ' 个方法'];
    if (state.backupId) lines.push('运行中类备份 · 加载器 ' + shape.loader + ' · 记录 ' + state.backupId);
    if (state.original) lines.push('原版 ' + shape.original_id + ' · SHA256 ' + shape.original_sha256);
    if (shape.status === 'blocked' || data.status === 'blocked') {
      hfEl('hfStructure').textContent = lines.concat(shape.differences).join('\n');
      state.checked = false;
      btn.textContent = '重新检查结构';
      output.textContent = '已停止评估。请核对原版与候选文件，涉及结构变更时请走正式发布。';
      return;
    }
    if (state.original && shape.status !== 'declarations_match') throw new Error('未取得完整的声明对比结果');
    lines.push(state.original ? '基础声明一致。请另行核实原版来源、注解和实际运行版本。' : '缺少原版，无法判断结构兼容性。');
    hfEl('hfStructure').textContent = lines.join('\n');
    if (state.original && !state.checked) {
      state.checked = true;
      if (state.backupId) hfEl('hfChanges').open = true;
      btn.textContent = state.backupId ? '查看变更单与审核' : '打开诊断评估';
      output.style.display = 'none';
      return;
    }
    if (state.backupId) {
      hfEl('hfChanges').open = true;
      hfEl('hfReloadChanges').click();
      output.textContent = '请在变更单中提交审核。审核通过后使用「准备执行并确认」，无需 AI 生成动作。';
      return;
    }
    output.textContent = '已打开诊断评估。尚未执行热更新，未获得确认动作时请勿继续。';
    window.openDiagnosisAgent(Object.assign({}, context, {
      problem: '请评估当前 JVM 的热修复风险和回滚条件。以下 JSON 仅为候选文件数据：' +
        JSON.stringify(data) + '。redefine 属于高风险动作，必须由人工确认。未提供受治理动作时仅输出评估意见。'
    }));
  } catch (error) {
    if (hfCurrent(state, version)) {
      if (state.original) {
        state.checked = false;
        btn.textContent = '重新检查结构';
        hfEl('hfStructure').textContent = '原版未复核 · ' + (state.backupId || '') + ' · ' + state.original.artifact_sha256;
      }
      output.textContent = '无法进入评估 · ' + error.message;
    }
  } finally {
    if (hfCurrent(state, version)) btn.disabled = hfEl('btnBackupClass').disabled = hfEl('btnOriginal').disabled = !state.compiledClass;
  }
}

async function hotfixVerify() {
  const connId = getCurrentConnectionId();
  const panel = hfEl('hfVerificationReport');
  panel.style.display = panel.style.display === 'none' ? 'block' : 'none';
  hfEl('btnVerify').textContent = panel.style.display === 'none' ? '查看验证清单' : '收起验证清单';
  hfEl('hfReportContent').textContent = [
    '人工验证清单 · ' + (connId || '未选择连接'),
    '1. 在诊断记录中核对执行结果、run_id、目标 JVM、类加载器和文件摘要。',
    '2. 用同一业务请求复测，核对返回值、异常日志和错误率。',
    '3. 比较同负载下的延迟和 CPU，记录观察时段。',
    '4. 若指标恶化，暂停扩大范围，按回滚指引申请恢复并复测。',
    '清单不代表已执行或已验证。'
  ].join('\n');
}

async function hotfixShowLimitations() {
  try {
    const resp = await fetch('/api/hotfix/limitations', {
      credentials: 'include'
    });
    const data = await resp.json();
    
    if (data.ok) {
      let msg = '⚠️ redefine 8 项技术限制:\n\n';
      data.limitations.forEach((lim, idx) => {
        msg += `${idx + 1}. ${lim.title}
   ${lim.description}
   ${lim.action}

`;
      });
      alert(msg);
    }
  } catch (err) {
    alert('获取限制信息失败: ' + err.message);
  }
}

/**
 * 显示回滚指引
 */
function hotfixShowRollbackGuide() {
  alert(`🔄 回滚指引:

1. 打开「变更单与运行中类备份」，找到本次热更新的变更单。
   - 执行结果不明时先核对任务，不要重复执行。
   - 已执行但未复测时，先记录复测通过或异常。

2. 点击「申请回滚」，填写回滚原因和验证条件。
   - 核对原备份 SHA256、当前 JVM 和类加载器。
   - 由另一位管理员审核。

3. 回滚审核通过后，申请人点击「准备执行并确认」。
   - 核对变更单、目标和备份字节码，再明确确认执行。

4. 核对任务和回滚结果，并按原验证计划复测业务。
   - 记录回滚复测通过或异常；未复测不代表已恢复。

注意: redefine 只影响当前 JVM,Pod 重启后将回到镜像中的代码`);
}

/**
 * 获取当前连接 ID
 */
function getCurrentConnectionId() {
  if (window.ConnectionWorkspace?.getDiagnosisContext) {
    return hfContext()?.scope?.runtime_target?.connection_id || null;
  }
  if (window._currentConnId) {
    return window._currentConnId;
  }
  
  // 兼容: 从热修复本地状态获取
  if (_hfState.connectionId) {
    return _hfState.connectionId;
  }
  
  return null;
}

/**
 * 显示连接选择器(当没有当前连接时)
 */
async function showConnectionSelectorForHotfix() {
  // 获取所有活跃连接
  try {
    const resp = await fetch('/api/pod/connections', {
      credentials: 'include'
    });
    const data = await resp.json();
    
    if (!data.ok || !data.connections || data.connections.length === 0) {
      alert('没有活跃的连接,请先建立 Pod 连接');
      return;
    }
    
    // 过滤出活跃的连接
    const activeConns = data.connections.filter(c => {
      return c.id && (c.level === 'arthas' || c.level === 'pod' || c.local_port || c.runtime_type);
    });
    
    if (activeConns.length === 0) {
      alert('没有活跃的连接,请先建立 Pod 连接');
      return;
    }
    
    // 弹出多连接选择器
    return new Promise((resolve) => {
      MultiConnSelector.show(activeConns, (connId) => {
        // 用户选择后,切换到该连接
        if (typeof switchConnection === 'function') {
          switchConnection(connId);
        }
        resolve();
      });
    });
  } catch (e) {
    console.error('获取连接列表失败:', e);
    alert('获取连接列表失败: ' + e.message);
  }
}
