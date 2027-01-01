// A panel only owns requests for its current connection and selection.
const artifactViews = new Map();

function resetArtifactViews(changedOnly = false) {
  for (const [id, view] of artifactViews) {
    if (changedOnly && view.key === collectionTarget()) continue;
    view.controller.abort();
    artifactViews.delete(id);
    const root = document.getElementById(id);
    if (!root) continue;
    root.replaceChildren(artifactRefresh(id));
  }
}

function artifactRefresh(id) {
  const button = document.createElement('button');
  button.className = 'btn btn-g';
  button.textContent = '刷新采样文件';
  button.onclick = () => loadArtifacts(id, true);
  return button;
}

async function loadArtifacts(id, force = false) {
  const root = document.getElementById(id);
  if (!root) return;
  const key = collectionTarget();
  const target = getT();
  const connection = _currentConnId;
  const namespaceValid = validateSelectedNamespace();
  const previous = artifactViews.get(id);
  // Store notifications also re-render the workspace. Do not discard a user's
  // preview or restart an in-flight request unless its target changed or the
  // user explicitly refreshed the panel.
  if (!force && previous?.key === key && previous.root === root &&
      previous.namespaceValid === namespaceValid) return;
  previous?.controller.abort();
  const view = {key, root, namespaceValid, controller:new AbortController(), selection:0};
  artifactViews.set(id, view);
  const current = () => artifactViews.get(id) === view &&
    view.key === collectionTarget() && document.getElementById(id) === root;
  const add = (parent, tag, cls, text) => {
    const el = document.createElement(tag);
    el.className = cls;
    el.textContent = text;
    parent.append(el);
    return el;
  };
  root.replaceChildren();
  const bar = add(root, 'div', 'fb-tb', '');
  add(bar, 'strong', '', '采样文件');
  bar.append(artifactRefresh(id));
  const status = add(bar, 'span', '', '正在读取任务…');
  status.setAttribute('role', 'status');
  if (!namespaceValid) {
    status.textContent = '当前命名空间不可用，请重新选择连接';
    return;
  }
  if (!connection || !target.pod_name) {
    status.textContent = '请先选择 Pod 连接';
    return;
  }
  const list = add(root, 'div', 'fb-list', '');
  list.style.overflowY = 'auto';
  const preview = add(root, 'pre', 'fb-preview', '');
  const options = {cache:'no-store', redirect:'error', signal:view.controller.signal};
  try {
    const response = await fetch(API + '/profile/tasks?conn_id=' + encodeURIComponent(connection), options);
    if (!response.ok) throw new Error('读取任务失败，请检查权限后刷新');
    const tasks = await response.json();
    if (!current()) return;
    const files = tasks.filter(t => t.has_file && t.status === 'completed' &&
      t.config.cluster === target.cluster_name && t.config.namespace === target.namespace &&
      t.config.pod === target.pod_name);
    status.textContent = target.namespace + ' / ' + target.pod_name + ' · 最近 50 个任务中有 ' + files.length + ' 份文件';
    if (!files.length) add(list, 'div', 'fb-item', '暂无可下载结果。请完成采样后刷新，或在任务中心查看执行记录。');
    for (const task of files) {
      const row = add(list, 'div', 'fb-item', '');
      add(row, 'span', '', task.file_name).style.flex = '1';
      add(row, 'span', '', [task.config.mode, task.created_at, task.id].join(' · '));
      const url = API + '/profile/' + encodeURIComponent(task.id) + '/download';
      const action = async (read, button) => {
        if (!current()) return resetArtifactViews(true);
        const selection = ++view.selection;
        const active = () => current() && selection === view.selection;
        preview.classList.remove('show');
        preview.textContent = '';
        button.disabled = true;
        try {
          const result = await fetch(url + (read ? '?preview=1' : ''), options);
          if (!result.ok) throw new Error(result.status === 403 ? '权限已变更，请刷新' : '文件不可用，请刷新任务');
          if (read && !result.headers.get('content-type')?.includes('application/json')) {
            throw new Error('预览服务不可用，请核对服务版本');
          }
          if (!read && !result.headers.get('content-disposition')?.startsWith('attachment')) {
            throw new Error('下载响应无效，请重新登录并刷新任务');
          }
          if (read) {
            const data = await result.json();
            if (!active()) return;
            preview.textContent = task.file_name + (data.truncated ? ' · 前 8 KiB' : '') + '\n' + data.text;
            preview.classList.add('show');
          } else {
            const blob = await result.blob();
            if (!active()) return;
            const link = document.createElement('a');
            link.href = URL.createObjectURL(blob);
            link.download = task.file_name;
            link.click();
            setTimeout(() => URL.revokeObjectURL(link.href), 1000);
          }
        } catch (error) {
          if (active()) status.textContent = error.message;
        } finally {
          button.disabled = false;
        }
      };
      if (/\.(txt|log|html|collapsed|json)$/i.test(task.file_name)) {
        const read = add(row, 'button', 'btn btn-g', '文本预览');
        read.onclick = () => action(true, read);
      }
      const download = add(row, 'button', 'btn btn-dl', '下载');
      download.onclick = () => action(false, download);
    }
  } catch (error) {
    if (current()) status.textContent = error.message;
  }
}
