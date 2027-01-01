const {test, expect}=require('@playwright/test');
const path=require('node:path');
const snapshot=(cid='ctr-a', side='ctr-b')=>({
  timestamp:new Date().toISOString(),pod_uid:'uid-a',target_container:'app',
  pod_info:{name:'pod-a',namespace:'ns',phase:'Running',containers:[
    {name:'app',container_id:cid,ready:true,restart_count:0,state:'running'},
    {name:'sidecar',container_id:side,ready:true,restart_count:0,state:'running'}]},
  top_metrics:{},container_metrics:{},processes:[],events:[]
});
async function setup(page, withSnapshot=true) {
  await page.setContent('<input id="ptNs" value="ns"><input id="ptPod" value="pod-a"><input id="ptCtr" value="app"><input id="ptArthas"><span id="pmTs"></span><span id="evBdg"></span><select id="logCtr"></select><select id="logTail"><option value="200">200</option></select><select id="logSince"><option value="">all</option></select><input id="logFilt"><span id="logStat"></span><button id="btnDlLog" onclick="downloadLogsFile()">下载</button><div id="logBox"></div><div id="tab-monitor" class="on"></div>'+['ov','mt','pr','nw','dk','ev','cf','lg','fb'].map(id=>'<div id="pms-'+id+'"></div><div class="pm-panel" id="pmp-'+id+'"></div>').join(''));
  await page.evaluate(()=>{
    window.API='/api';window._manualTargetDirty=true;window.pending=[];window.snapPending=[];window.downloads=[];
    window.toast=()=>{};
    window.fetch=(url,opts)=>new Promise(resolve=>window.pending.push({url,body:JSON.parse(opts.body),resolve}));
    window.safePost=async(url,payload)=>{
      if(url.endsWith('/monitor/snapshot')) return new Promise(resolve=>window.snapPending.push(resolve));
      return url.endsWith('/history')?[]:{ok:true};
    };
    window.resetArtifactViews=()=>{};
    HTMLAnchorElement.prototype.click=function(){window.downloads.push(this.download);};
  });
  await page.addScriptTag({path:path.resolve(__dirname,'../../static/js/core/utils.js')});
  await page.addScriptTag({path:path.resolve(__dirname,'../../static/js/app-ui.js')});
  await page.evaluate(()=>{_ac='qa';_currentConnId='a';_connState='pod_connected';_connections=[{id:'a',cluster_name:'qa',namespace:'ns',pod_name:'pod-a',container_name:'app',state:'connected',level:'pod'}];});
  if(withSnapshot) await show(page,snapshot());
}
async function show(page,data) {
  await page.evaluate(()=>{loadSnap();});
  await expect.poll(()=>page.evaluate(()=>window.snapPending.length)).toBeGreaterThan(0);
  await page.evaluate(data=>window.snapPending.shift()(data),data);
  await expect(page.locator('#pmp-ov')).toContainText('pod-a');
}
async function load(page){
  await page.evaluate(()=>{loadLogs();});
  await expect.poll(()=>page.evaluate(()=>window.pending.length)).toBeGreaterThan(0);
  return page.evaluate(()=>window.pending[0].body);
}
async function answer(page,overrides={},status=200){
  await page.evaluate(({overrides,status})=>{
    const {resolve,body}=window.pending.shift();
    const data={logs:'hello\nerror\n',count:2,pod_uid:body.pod_uid,container:body.container,
      connection_id:'a',container_id:body.container_id,...overrides};
    resolve({ok:status===200,status,headers:new Headers({'content-type':'application/json'}),json:async()=>data});
  },{overrides,status});
}
test('log request explicitly binds connection, origin container and chosen sibling instance',async({page})=>{
  await setup(page);await page.locator('#logCtr').selectOption('sidecar');
  const req=await load(page);
  expect(req).toMatchObject({connection_id:'a',connection_container:'app',container:'sidecar',pod_uid:'uid-a',container_id:'ctr-b'});
  await answer(page);
  await expect(page.locator('#logStat')).toContainText('sidecar');
  await expect(page.locator('#logStat')).toContainText('2 行');
  await page.locator('#btnDlLog').click();
  expect(await page.evaluate(()=>window.downloads[0])).toContain('pod-a-sidecar');
});
for(const [name,changes] of [['wrong container',{container:'sidecar'}],['restarted container',{container_id:'expired'}],['missing UID',{pod_uid:''}],['wrong connection',{connection_id:'b'}]]){
  test('reject receipt: '+name,async({page})=>{
    await setup(page);await load(page);await answer(page,{...changes,logs:'wrong logs'});
    await expect(page.locator('#logBox')).toContainText('加载失败');
    await expect(page.locator('#logBox')).not.toContainText('wrong logs');
    await expect(page.locator('#btnDlLog')).toBeDisabled();
  });
}
test('no verified snapshot means no log request',async({page})=>{
  await setup(page,false);await page.evaluate(()=>{loadLogs();});
  await expect(page.locator('#logBox')).toContainText('刷新监控');
  expect(await page.evaluate(()=>window.pending.length)).toBe(0);
});
test('disconnect during read discards log response and download',async({page})=>{
  await setup(page);await load(page);
  await page.evaluate(()=>{_connState='disconnected';_connections[0].state='disconnected';});
  await answer(page);
  await expect(page.locator('#logBox')).not.toContainText('error');
  await expect(page.locator('#btnDlLog')).toBeDisabled();
});
test('instance replacement with same connection and selected container clears old log',async({page})=>{
  await setup(page);await load(page);await answer(page);
  await expect(page.locator('#logBox')).toContainText('hello');
  await show(page,snapshot('ctr-new'));
  await expect(page.locator('#logBox')).not.toContainText('hello');
  await expect(page.locator('#btnDlLog')).toBeDisabled();
});
test('keyword highlights current snapshot immediately and does not alter raw download',async({page})=>{
  await setup(page);await load(page);await answer(page,{logs:'<hello>\nerror\n'});
  await expect(page.locator('#logBox')).toContainText('<hello>');
  await page.locator('#logFilt').fill('<hello>');
  await expect(page.locator('#logBox mark')).toHaveText('<hello>');
  await page.locator('#logFilt').fill('error');
  await expect(page.locator('#logBox mark')).toHaveText('error');
  expect(await page.evaluate(()=>_logRaw)).toBe('<hello>\nerror\n');
});
test('empty result is distinguishable from failed and is zero lines',async({page})=>{
  await setup(page);await load(page);await answer(page,{logs:'',count:0});
  await expect(page.locator('#logBox')).toContainText('暂无日志');
  await expect(page.locator('#logStat')).toContainText('0 行');
  await expect(page.locator('#btnDlLog')).toBeDisabled();
});
