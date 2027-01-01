const {test,expect}=require('@playwright/test');
const path=require('node:path');
const a='qa/ns/pod-a@u1', b='qa/ns/pod-b@u1';
const target={cluster_name:'qa',namespace:'ns',pod_name:'pod-a',container:'app',connection_id:a};
const log="/app/logs/gc'quoted.log";
const receipt={...target,pod_uid:'uid-a',container_id:'ctr-a',pid:'42',start_ticks:'12345'};
const info={...receipt,gc_enabled:true,gc_flags:['-Xlog:gc'],log_paths:[log],stdout_gc:true,log_path:''};

async function setup(page){
  await page.route('http://127.0.0.1:32129/**',r=>r.fulfill({contentType:'text/html',body:'<html></html>'}));
  await page.goto('http://127.0.0.1:32129/');
  await page.evaluate(()=>{window.API='/api';window.requests=[];window.notices=[];
    window.fetch=(url,options={})=>new Promise(resolve=>requests.push({url,options,resolve}));});
  await page.setContent('<input id="ptNs" value="ns"><input id="ptPod" value="pod-a"><input id="ptCtr" value="app"><input id="ptArthas"><div id="gcLogInfo"><div id="gcFlagsDisplay"></div><div id="gcPathList"></div></div><div id="gcHint"></div><div id="pfTaskInfo">'+['pfInfoStatus','pfInfoTaskId','pfInfoType','pfInfoEvent','pfInfoDur','pfInfoProgress','pfProgFill','pfProgLbl','pfProgPct','pfStatusTime','pfLogCnt','pfStatusDot'].map(id=>'<span id="'+id+'"></span>').join('')+'<div id="pfCpuSummary"></div><div id="pfInfoDownloadWrap"><button id="pfInfoDownloadBtn">下载</button></div><button id="pfBtn">开始</button><button id="pfStopBtn">中断</button><button id="pfRecoveryBtn">历史</button><button id="pfRetryStatusBtn">重新核实</button><div id="pfl-panel-log"></div></div>');
  await page.addScriptTag({path:path.resolve(__dirname,'../../static/js/core/utils.js')});
  await page.addScriptTag({path:path.resolve(__dirname,'../../static/js/app-ui.js')});
  await page.evaluate(({a,target})=>{_currentConnId=a;window._currentConnId=a;_connState='arthas_ready';_ac='qa';_pfMode='gclog';
    toast=(message,type)=>notices.push({message,type}); window.downloads=[];
    HTMLAnchorElement.prototype.click=function(){downloads.push(this.download)};
    window.startGC=()=>pfRunGcLog(target);
  },{a,target});
}
async function start(page){
  await setup(page);await page.evaluate(()=>{startGC()});
  await expect.poll(()=>page.evaluate(()=>requests.length)).toBe(1);
}
async function reply(page,data,status=200,headers={}){
  await page.evaluate(({data,status,headers})=>requests.shift().resolve({ok:status===200,status,
    json:async()=>data,blob:async()=>new Blob(['fixture']),headers:new Headers(headers)}),{data,status,headers});
}
async function ready(page){await start(page);await reply(page,info);await expect(page.locator('#gcLogInfo')).toBeVisible();}
test('probe binds target, renders quoted paths safely and supports mixed stdout/file',async({page})=>{
  await ready(page);
  await expect(page.locator('#gcPathList input').first()).toHaveValue(log);
  await expect(page.locator('#gcPathList')).toContainText('stdout');
  await expect(page.locator('#gcPathList [onclick]')).toHaveCount(0);
  await page.getByRole('button',{name:'预览'}).click();
  await expect.poll(()=>page.evaluate(()=>requests[0]?.url)).toBe('/api/gc/preview');
  expect(await page.evaluate(()=>JSON.parse(requests[0].options.body))).toMatchObject({...receipt,log_path:log});
  await reply(page,{...receipt,ok:true,log_path:log,content:'GC line',truncated:true});
  await expect(page.locator('#pfl-panel-log')).toContainText('GC line');
  await expect(page.locator('#pfl-panel-log')).toContainText('截断');
});
test('late info response does not render after switching connection',async({page})=>{
  await start(page);
  await page.evaluate(b=>{_currentConnId=b;window._currentConnId=b;document.getElementById('ptPod').value='pod-b';activateProfilerConnection(b)},b);
  await reply(page,info);
  await expect(page.locator('#gcLogInfo')).toBeHidden();
  await expect(page.locator('#pfl-panel-log')).not.toContainText('42');
});
test('wrong probe receipt does not display results',async({page})=>{
  await start(page);await reply(page,{...info,connection_id:b});
  await expect(page.locator('#gcLogInfo')).toBeHidden();
  await expect(page.locator('#pfl-panel-log')).toContainText('目标');
});
test('late download never starts browser download for a different focused Pod',async({page})=>{
  await ready(page);await page.getByRole('button',{name:'下载'}).click();
  await expect.poll(()=>page.evaluate(()=>requests.length)).toBe(1);
  await page.evaluate(b=>{_currentConnId=b;window._currentConnId=b;document.getElementById('ptPod').value='pod-b';activateProfilerConnection(b)},b);
  await reply(page,{},200,{'X-GC-Receipt':encodeURIComponent(JSON.stringify({...receipt,log_path:log}))});
  expect(await page.evaluate(()=>downloads.length)).toBe(0);
});
test('wrong download receipt fails closed',async({page})=>{
  await ready(page);await page.getByRole('button',{name:'下载'}).click();
  await expect.poll(()=>page.evaluate(()=>requests.length)).toBe(1);
  await reply(page,{},200,{'X-GC-Receipt':encodeURIComponent(JSON.stringify({...receipt,container_id:'wrong',log_path:log}))});
  await expect(page.locator('#pfl-panel-log')).toContainText('目标');
  expect(await page.evaluate(()=>downloads.length)).toBe(0);
});
test('analysis button shows structured measured facts, not a health verdict',async({page})=>{
  await ready(page);await page.getByRole('button',{name:'分析'}).click();
  await expect.poll(()=>page.evaluate(()=>requests[0]?.url)).toBe('/api/gc/analyze');
  await reply(page,{...receipt,log_path:log,status:'success',facts:{pause_count:3,full_gc_count:1,pause_ms_p95:20,pause_ms_max:456.789,throughput_percent:null}});
  await expect(page.locator('#pfl-panel-log')).toContainText('456.789');
  await expect(page.locator('#pfl-panel-log')).toContainText('未知');
});
test('valid download receipt delivers one exact file',async({page})=>{
  await ready(page);await page.getByRole('button',{name:'下载'}).click();
  await expect.poll(()=>page.evaluate(()=>requests.length)).toBe(1);
  await reply(page,{},200,{'X-GC-Receipt':encodeURIComponent(JSON.stringify({...receipt,log_path:log}))});
  await expect.poll(()=>page.evaluate(()=>downloads.length)).toBe(1);
  expect(await page.evaluate(()=>downloads[0])).toMatch(/^gc-pod-a-.*\.log$/);
});
test('parse failure does not imply zero pauses',async({page})=>{
  await ready(page);await page.getByRole('button',{name:'分析'}).click();
  await expect.poll(()=>page.evaluate(()=>requests.length)).toBe(1);
  await reply(page,{...receipt,log_path:log,status:'corrupt'});
  await expect(page.locator('#pfl-panel-log')).toContainText('不能判断 GC 是否正常');
  await expect(page.locator('#pfl-panel-log')).not.toContainText('停顿次数: 0');
});
test('connection permission failure clears old path controls',async({page})=>{
  await ready(page);await page.getByRole('button',{name:'预览'}).click();
  await expect.poll(()=>page.evaluate(()=>requests.length)).toBe(1);
  await reply(page,{error:'禁止访问'},403);
  await expect(page.locator('#gcLogInfo')).toBeHidden();
  await expect(page.locator('#gcPathList input')).toHaveCount(0);
});
