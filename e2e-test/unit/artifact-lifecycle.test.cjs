// Run: node --test e2e-test/unit/artifact-lifecycle.test.cjs
// Real production component source with deterministic DOM/transport fixtures.
// No live Pod, Flask, real browser, or actual download is involved.
const {test}=require('node:test');
const fs=require('node:fs');
const path=require('node:path');

function makeHarness() {
  let namespaceValid=true; let target='qa/ns/a/app'; let connection='qa/ns/a'; let clicked=0; let requests=[]; let deferred=[];
  class Element {
    constructor(tag){this.tagName=tag;this.children=[];this.style={};this.parentNode=null;this._text='';this._classes=new Set();this.classList={add:(...v)=>v.forEach(x=>this._classes.add(x)),remove:(...v)=>v.forEach(x=>this._classes.delete(x)),toggle:(c,v)=>v?this._classes.add(c):this._classes.delete(c),contains:c=>this._classes.has(c)};}
    set textContent(v){this._text=String(v);this.children=[]} get textContent(){return this._text+this.children.map(c=>c.textContent).join('')}
    append(...items){for(const item of items){if(item.parentNode){const p=item.parentNode;p.children=p.children.filter(c=>c!==item)}item.parentNode=this;this.children.push(item)}} 
    appendChild(x){this.append(x);return x}
    replaceChildren(...items){this.children.forEach(c=>c.parentNode=null);this.children=[];this._text='';this.append(...items)}
    insertBefore(x,ref){if(!ref){this.append(x);return x;} if(x.parentNode){const p=x.parentNode;p.children=p.children.filter(c=>c!==x)};x.parentNode=this;this.children.splice(Math.max(0,this.children.indexOf(ref)),0,x);return x}
    get nextSibling(){const i=this.parentNode?.children.indexOf(this);return i>=0?this.parentNode.children[i+1]:null}
    setAttribute(){} querySelector(){return null} click(){clicked++;} set innerHTML(v){this._html=v;this.replaceChildren()} get innerHTML(){return this._html}
  }
  class Abort {constructor(){this.signal={aborted:false}}abort(){this.signal.aborted=true}}
  const nodes={artifacts:new Element('div'),wsBody:new Element('div'),wsTabs:new Element('div'),wsEmpty:new Element('div'),wsContent:new Element('div'),'panel-artifacts':new Element('div')};
  const outer=new Element('div');outer.append(nodes['panel-artifacts']);nodes['panel-artifacts'].append(nodes.artifacts);
  const document={getElementById:id=>nodes[id]??null,createElement:tag=>new Element(tag),createComment:t=>new Element('comment')};
  const files=[{id:'t1',status:'completed',has_file:true,file_name:'cpu.collapsed',created_at:'2027',config:{cluster:'qa',namespace:'ns',pod:'a',mode:'cpu'}}];
  const result=(body,headers={})=>({ok:true,headers:{get:k=>headers[k]||null},json:async()=>body,blob:async()=>({})});
  const fetch=async (url,opt)=>{requests.push({url,signal:opt.signal});if(url.includes('/profile/tasks?'))return result(files);if(url.endsWith('?preview=1'))return result({text:'java.Hotspot;work 110'},{'content-type':'application/json'});if(url.endsWith('/download'))return new Promise(resolve=>deferred.push(()=>resolve(result(null,{'content-disposition':'attachment; filename=cpu.collapsed'}))));throw Error('unexpected url '+url)};
  const window={};let focus={id:connection,cluster:'qa',namespace:'ns',pod:'a',level:'pod',state:'connected',tab:'artifacts'};
  const ConnectionStore={getFocusId:()=>focus?.id,getFocusConnection:()=>focus,getState:()=>({currentConnId:focus?.id,connState:'pod_connected'}),setState:()=>{},updateConnection:(_,fields)=>Object.assign(focus,fields),subscribe:()=>{}};
  const api={document,window,ConnectionStore,fetch,AbortController:Abort,API:'/api',collectionTarget:()=>target,getT:()=>({cluster_name:'qa',namespace:'ns',pod_name:'a'}),validateSelectedNamespace:()=>namespaceValid,_currentConnId:connection,URL:{createObjectURL:()=> 'blob:fixture',revokeObjectURL:()=>{}},setTimeout:()=>0,clearTimeout:()=>{},resetPodFileViews:()=>{}};
  const find=(el,t)=>el.tagName==='button'&&el.textContent===t?el:el.children.map(k=>find(k,t)).find(Boolean);
  return {api,nodes,requests,deferred,find,get clicks(){return clicked},setNamespaceAllowed:x=>{namespaceValid=x},setTarget:x=>{target=x},setFocus:x=>{focus=x},replaceRoot:()=>{nodes.artifacts=new Element('div');return nodes.artifacts}};
}
function execute(src,ws) {
  const h=makeHarness();
  const keys=Object.keys(h.api),vals=Object.values(h.api);
  const suffix='; return {loadArtifacts, resetArtifactViews, artifactViews'+(ws?', ConnectionWorkspace':'')+'};';
  const m=Function(...keys,src+'\n'+(ws||'')+suffix)(...vals);
  return {...h,m,get clicked(){return h.clicks}};
}
function assert(ok,msg){if(!ok)throw Error(msg)}

const componentPath=path.resolve(__dirname,'../../static/js/components');
const artifactSrc=fs.readFileSync(path.join(componentPath,'filebrowser.js'),'utf8');
const workspaceSrc=fs.readFileSync(path.join(componentPath,'connection-workspace.js'),'utf8');
const make=()=>execute(artifactSrc,workspaceSrc);
const taskRequestCount=h=>h.requests.filter(x=>x.url.includes('/profile/tasks?')).length;
test('same-target workspace refresh preserves current artifact preview',async()=>{
 const h=make();
 await h.m.loadArtifacts('artifacts');
 await h.find(h.nodes.artifacts,'文本预览').onclick();
 await h.m.loadArtifacts('artifacts');
 assert(taskRequestCount(h)===1,'same-target rerender must not refetch');
 assert(h.nodes.artifacts.textContent.includes('java.Hotspot'),'preview must remain');
});
test('leaving artifacts for History prevents a delayed response from starting download',async()=>{
 const h=make(); await h.m.loadArtifacts('artifacts');
 const pending=h.find(h.nodes.artifacts,'下载').onclick(), signal=h.requests.at(-1).signal;
 h.m.ConnectionWorkspace.switchTab('history');
 h.deferred.shift()(); await pending;
 assert(signal.aborted,'view request must be aborted');
 assert(h.clicked===0,'stale response must not start a download');
});
test('explicit refresh reloads the task list and cancels the previous view',async()=>{
 const h=make();await h.m.loadArtifacts('artifacts');const signal=h.requests[0].signal;
 h.find(h.nodes.artifacts,'刷新采样文件').onclick();await Promise.resolve();await Promise.resolve();
 assert(taskRequestCount(h)===2&&signal.aborted,'explicit refresh must fetch once and invalidate stale view');
});
test('switching selected target cancels in-flight download',async()=>{
 const h=make();await h.m.loadArtifacts('artifacts');const pending=h.find(h.nodes.artifacts,'下载').onclick();
 const signal=h.requests.at(-1).signal;h.setTarget('qa/ns/b/app');await h.m.loadArtifacts('artifacts');
 h.deferred.shift()();await pending;assert(h.clicked===0&&signal.aborted,'target change must cancel previous request');
});
test('clearing selected connection cancels in-flight download',async()=>{
 const h=make();await h.m.loadArtifacts('artifacts');const pending=h.find(h.nodes.artifacts,'下载').onclick();
 const signal=h.requests.at(-1).signal;h.setFocus(null);h.m.ConnectionWorkspace.render();
 h.deferred.shift()();await pending;assert(h.clicked===0&&signal.aborted,'empty focus must clear view');
});
test('replacement of the panel root cannot trigger a stale download',async()=>{
 const h=make();await h.m.loadArtifacts('artifacts');const pending=h.find(h.nodes.artifacts,'下载').onclick();
 h.replaceRoot();h.deferred.shift()();await pending;assert(h.clicked===0,'detached view must not download');
 await h.m.loadArtifacts('artifacts');assert(taskRequestCount(h)===2,'new root must receive a fresh request');
});
test('namespace denial clears the cached view and a renewed grant reloads',async()=>{
 const h=make();await h.m.loadArtifacts('artifacts');
 const pending=h.find(h.nodes.artifacts,'下载').onclick(),signal=h.requests.at(-1).signal;
 h.setNamespaceAllowed(false);await h.m.loadArtifacts('artifacts');h.deferred.shift()();await pending;
 assert(h.clicked===0&&signal.aborted,'denial must cancel pending download');
 assert(h.nodes.artifacts.textContent.includes('命名空间不可用'),'denial explanation must be visible');
 assert(taskRequestCount(h)===1,'denied view must not query tasks');
 h.setNamespaceAllowed(true);await h.m.loadArtifacts('artifacts');
 assert(taskRequestCount(h)===2&&h.find(h.nodes.artifacts,'下载'),'renewed grant must reload');
});

test('background workspace render does not reclaim an artifact panel in legacy shell',async()=>{
 const h=make();await h.m.loadArtifacts('artifacts');h.m.resetArtifactViews();
 h.api.window.__mainShellMode='legacy';h.m.ConnectionWorkspace.render();
 assert(taskRequestCount(h)===1,'hidden workspace must not start another request');
 assert(h.nodes['panel-artifacts'].parentNode!==h.nodes.wsBody,'legacy panel must not be remounted into hidden workspace');
});
