// Human-only read-only Pod file browser, independent of sampled artifacts.
const podFileViews = new Map();

function resetPodFileViews(changedOnly = false) {
  for (const [id, view] of podFileViews) {
    if (changedOnly && view.key === collectionTarget()) continue;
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
  if (!force && podFileViews.get(id)?.key === key) return;
  podFileViews.get(id)?.controller.abort();
  const view = {key, controller:new AbortController(), generation:0, token:null, roots:[], path:null};
  podFileViews.set(id, view);
  const current = () => podFileViews.get(id) === view && view.key === collectionTarget();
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
  if (!connection || !validateSelectedNamespace()) {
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
      let message = '文件请求失败，请刷新';
      try { message = (await response.json()).error || message; } catch (_) {}
      throw new Error(message);
    }
    return response;
  };
  const error = (e, generation) => {
    if (current() && generation === view.generation) status.textContent = e.message;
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
      if (!data.ok || data.path !== path || !Array.isArray(data.entries)) throw new Error('目录响应无效');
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
      if (asText) {
        const data=await result.json();
        if (!current() || generation!==view.generation) return;
        preview.textContent=entry.name+(data.truncated?' · 前 64 KiB':'')+'\n'+data.text;
        preview.classList.add('show');
      } else {
        if (!result.headers.get('content-disposition')?.startsWith('attachment')) throw new Error('下载响应无效');
        const blob=await result.blob();
        if (!current() || generation!==view.generation) return;
        const link=document.createElement('a');
        link.href=URL.createObjectURL(blob);
        link.download=entry.name;
        link.click();
        setTimeout(()=>URL.revokeObjectURL(link.href),1000);
      }
      status.textContent=asText?'文本预览':'下载已准备';
    } catch(e) { error(e,generation); }
  }
  try {
    const data=await (await request('roots')).json();
    if (!current()) return;
    if (!data.ok || !data.token || !Array.isArray(data.roots)) throw new Error('容器响应无效');
    view.token=data.token;
    view.roots=data.roots;
    add(rootsBar,'span','',data.namespace+' / '+data.pod_name+' / '+data.container+' · UID '+data.pod_uid);
    for (const root of view.roots) button(rootsBar,root,()=>browse(root));
    status.textContent=view.roots.length?'请选择允许目录（下载上限 16 MiB）':'未配置允许目录，请联系管理员';
    if (view.roots.length) await browse(view.roots[0]);
  } catch(e) { error(e,view.generation); }
}
