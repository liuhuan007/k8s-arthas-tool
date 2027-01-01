// Human-only read-only Pod file browser, independent of sampled artifacts.
const podFileViews = new Map();

function resetPodFileViews(changedOnly = false) {
  for (const [id, view] of podFileViews) {
    if (changedOnly && view.key === collectionTarget() && view.host === document.getElementById(id) &&
        view.namespaceValid === validateSelectedNamespace()) continue;
    view.controller.abort();
    podFileViews.delete(id);
    const host = document.getElementById(id);
    if (host) host.replaceChildren();
  }
}

async function loadPodFiles(id = 'podFiles', force = false) {
  const host = document.getElementById(id);
  if (!host) return;
  const key = collectionTarget();
  const connection = _currentConnId;
  const target = getT(), namespaceValid = validateSelectedNamespace();
  const previous = podFileViews.get(id);
  if (!force && previous?.key === key && previous.host === host &&
      previous.namespaceValid === namespaceValid) return;
  previous?.controller.abort();
  const view = {key, host, namespaceValid, controller:new AbortController(), generation:0, token:null, roots:[], path:null};
  podFileViews.set(id, view);
  const current = () => podFileViews.get(id) === view && view.key === collectionTarget() &&
    document.getElementById(id) === host && namespaceValid === validateSelectedNamespace();
  const add = (parent, tag, cls, text) => {
    const element = document.createElement(tag);
    element.className = cls;
    element.textContent = text;
    parent.append(element);
    return element;
  };
  const button = (parent, text, action, cls='btn btn-g') => {
    const element = add(parent, 'button', cls, text);
    element.type = 'button';
    element.onclick = action;
    return element;
  };
  host.replaceChildren();
  const bar = add(host,'div','fb-tb','');
  add(bar,'strong','','Pod 文件（只读）');
  button(bar,'刷新连接与目录',()=>loadPodFiles(id,true));
  const status = add(bar,'span','','正在核对目标容器…');
  status.setAttribute('role','status');
  const rootsBar = add(host,'div','fb-tb','');
  const pathBar = add(host,'div','fb-tb','');
  const list = add(host,'div','fb-list','');
  const preview = add(host,'pre','fb-preview','');
  if (!connection || !namespaceValid || !target.pod_name) {
    status.textContent = '请先选择有效的 Pod 连接';
    return;
  }
  const request = async (action, path=null) => {
    const data = {connection_id:connection};
    if (action !== 'roots') Object.assign(data,{token:view.token,path});
    const response = await fetch(API+'/pod-file-browser/'+action,{
      method:'POST', credentials:'include', cache:'no-store', redirect:'error',
      headers:{'Content-Type':'application/json'}, body:JSON.stringify(data), signal:view.controller.signal,
    });
    if (!response.ok) {
      let message = '文件请求失败，请刷新', reason;
      try {
        const data = await response.json();
        message = data.error || message;
        reason = data.reason_code;
      } catch (_) {}
      const failure = new Error(message);
      failure.invalidated = response.status === 401 || response.status === 403 || reason === 'binding_changed';
      throw failure;
    }
    return response;
  };
  const error = (e, generation) => {
    if (!current() || generation !== view.generation) return;
    if (e.invalidated) {
      view.controller.abort();
      view.token = null;
      view.roots = [];
      view.path = null;
      rootsBar.replaceChildren();
      pathBar.replaceChildren();
      list.replaceChildren();
      preview.textContent = '';
      preview.classList.remove('show');
    }
    status.textContent = e.message;
  };
  function parent(path) {
    if (view.roots.includes(path)) return null;
    const prefix = path.slice(0,path.lastIndexOf('/'));
    return view.roots.some(root=>prefix===root || prefix.startsWith(root+'/')) ? prefix : null;
  }
  async function browse(path) {
    if (!current()) return;
    const generation = ++view.generation;
    view.path = path;
    preview.textContent = '';
    preview.classList.remove('show');
    list.replaceChildren();
    pathBar.replaceChildren();
    const up = parent(path);
    button(pathBar,'返回上级',()=>browse(up)).disabled = !up;
    add(pathBar,'span','',path);
    button(pathBar,'刷新目录',()=>browse(path));
    status.textContent = '正在读取目录…';
    try {
      const data = await (await request('list',path)).json();
      if (!current() || generation !== view.generation) return;
      if (data.ok !== true || data.path !== path || !Array.isArray(data.entries) ||
          data.entries.length > 200 || typeof data.truncated !== 'boolean' ||
          data.entries.some(entry => !entry || typeof entry.name !== 'string' ||
            !entry.name || ['.','..'].includes(entry.name) || entry.name.includes('/') ||
            entry.path !== path + '/' + entry.name || typeof entry.directory !== 'boolean') ||
          new Set(data.entries.map(entry=>entry.name)).size !== data.entries.length)
        throw new Error('目录响应无效');
      status.textContent = '当前目录 · '+data.entries.length+' 项'+(data.truncated?'（仅显示前 200 项）':'');
      if (!data.entries.length) add(list,'div','fb-item','此目录无可访问文件');
      for (const entry of data.entries) {
        const row = add(list,'div','fb-item','');
        add(row,'span','', (entry.directory?'📁 ':'📄 ')+entry.name).style.flex='1';
        if (entry.directory) button(row,'打开',()=>browse(entry.path));
        else {
          button(row,'文本预览',()=>read(entry,true));
          button(row,'下载',()=>read(entry,false),'btn btn-dl');
        }
      }
    } catch (e) { error(e,generation); }
  }
  async function read(entry, asText) {
    if (!current()) return;
    const generation=++view.generation;
    preview.textContent='';
    preview.classList.remove('show');
    status.textContent=asText?'正在预览…':'正在准备下载…';
    try {
      const result=await request(asText?'preview':'download',entry.path);
      if (!current() || generation!==view.generation) return;
      if (asText) {
        const data=await result.json();
        if (!current() || generation!==view.generation) return;
        const bytes = typeof data.text === 'string' ? new TextEncoder().encode(data.text).length : -1;
        if (data.ok !== true || data.path !== entry.path || !Number.isSafeInteger(data.size) ||
            data.size < 0 || typeof data.truncated !== 'boolean' || bytes < 0 ||
            data.truncated !== (data.size > 65536) || bytes > Math.min(data.size,65536) ||
            (!data.truncated && bytes !== data.size))
          throw new Error('预览响应无效');
        preview.textContent=entry.name+(data.truncated?' · 前 64 KiB':'')+'\n'+data.text;
        preview.classList.add('show');
      } else {
        const receiptPath = result.headers.get('x-pod-file-path');
        const length = result.headers.get('content-length');
        const digest = result.headers.get('x-content-sha256');
        if (!result.headers.get('content-disposition')?.startsWith('attachment') ||
            !result.headers.get('content-type')?.startsWith('application/octet-stream') ||
            !receiptPath || decodeURIComponent(receiptPath) !== entry.path ||
            !/^\d+$/.test(length || '') || !Number.isSafeInteger(Number(length)) ||
            Number(length) > 16*1024*1024 || !/^[a-f0-9]{64}$/.test(digest || ''))
          throw new Error('下载响应无效');
        const blob=await result.blob();
        if (!current() || generation!==view.generation) return;
        if (blob.size !== Number(length)) throw new Error('下载长度不一致，未保存');
        const subtle = globalThis.crypto?.subtle;
        if (subtle) {
          const actual = Array.from(new Uint8Array(await subtle.digest('SHA-256',await blob.arrayBuffer())),
            v=>v.toString(16).padStart(2,'0')).join('');
          if (!current() || generation!==view.generation) return;
          if (actual !== digest) throw new Error('下载摘要不一致，未保存');
        }
        const link=document.createElement('a');
        link.href=URL.createObjectURL(blob);
        link.download=entry.name;
        link.click();
        setTimeout(()=>URL.revokeObjectURL(link.href),1000);
      }
      status.textContent=asText?'文本预览':(globalThis.crypto?.subtle?'下载已准备 · SHA256 已校验':'下载已准备 · 当前浏览器无法复算 SHA256');
    } catch(e) { error(e,generation); }
  }
  try {
    const data=await (await request('roots')).json();
    if (!current()) return;
    if (data.ok !== true || typeof data.token !== 'string' || !data.token || !Array.isArray(data.roots) ||
        data.roots.some(root=>typeof root !== 'string' || !root.startsWith('/') || root === '/') ||
        data.connection_id !== connection || data.cluster_name !== target.cluster_name ||
        data.namespace !== target.namespace || data.pod_name !== target.pod_name ||
        typeof data.container !== 'string' || !data.container || (target.container && data.container !== target.container) ||
        typeof data.pod_uid !== 'string' || !data.pod_uid) throw new Error('容器响应无效');
    view.token=data.token;
    view.roots=data.roots;
    add(rootsBar,'span','',data.cluster_name+' / '+data.namespace+' / '+data.pod_name+' / '+data.container+' · UID '+data.pod_uid);
    for (const root of view.roots) button(rootsBar,root,()=>browse(root));
    status.textContent=view.roots.length?'请选择允许目录（下载上限 16 MiB）':'未配置允许目录，请联系管理员';
    if (view.roots.length) await browse(view.roots[0]);
  } catch(e) { error(e,view.generation); }
}
