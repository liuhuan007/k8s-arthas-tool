const {test,expect}=require('@playwright/test');
const path=require('node:path');
const a='qa/ns/pod-a@u1',b='qa/ns/pod-b@u1';
async function setup(page){
  await page.route('http://127.0.0.1:32129/**',route=>route.fulfill({contentType:'text/html',body:'<html></html>'}));
  await page.goto('http://127.0.0.1:32129/');
  await page.evaluate(()=>{
    window.API='/api';window.requests=[];window.notices=[];
    window.fetch=(url,options={})=>new Promise(resolve=>requests.push({url,options,resolve}));
  });
  await page.setContent('<div id="pfTaskInfo">'+['pfInfoStatus','pfInfoTaskId','pfInfoType','pfInfoEvent','pfInfoDur','pfInfoProgress','pfProgFill','pfProgLbl','pfProgPct','pfStatusTime','pfLogCnt','pfStatusDot'].map(id=>'<span id="'+id+'"></span>').join('')+'<div id="pfCpuSummary"></div><div id="pfInfoDownloadWrap"><button id="pfInfoDownloadBtn">下载</button></div><button id="pfBtn">开始</button><button id="pfStopBtn">中断</button><button id="pfRecoveryBtn">历史</button><button id="pfRetryStatusBtn" onclick="pfRetryStatus()">重新核实</button><div id="pfl-panel-log"></div><div id="tab-profiler" class="on"></div></div>');
  await page.addScriptTag({path:path.resolve(__dirname,'../../static/js/core/utils.js')});
  await page.addScriptTag({path:path.resolve(__dirname,'../../static/js/app-ui.js')});
  await page.evaluate(({a,b})=>{
    _currentConnId=a;_connState='arthas_ready';
    window._currentConnId=a;_connections=[{id:a},{id:b}];
    toast=(message,type)=>window.notices.push({message,type});
    loadLocalFiles=()=>{};loadPfHistory=()=>{};
    window.setActive=(conn,task)=>{
      _currentConnId=conn;window._currentConnId=conn;_pfPollingForConn=conn;_pfTaskId=task;_pfStart=Date.now();_pfDur=30;
      _pfTaskInfo={taskId:task,connectionId:conn,type:'async-profiler',event:'cpu',duration:30,status:'running',progressPercent:10};
      _pfLL=0;_pfLastMsg='';updatePfTaskInfo();
      _persistPfTask(conn,task,{type:'async-profiler',event:'cpu',duration:30});
    };
    window.setActive(a,'task-a');
  },{a,b});
}
async function begin(page){
  await page.evaluate(()=>{pfPoll();});
  await expect.poll(()=>page.evaluate(()=>requests.length)).toBeGreaterThan(0);
}
async function respond(page,changes={},status=200){
  await page.evaluate(({changes,status,a})=>{
    const item=requests.shift();
    item.resolve({ok:status===200,status,json:async()=>({task_id:'task-a',connection_id:a,status:'running',
      progress:25,elapsed_seconds:12,duration:30,logs:[],...changes})});
  },{changes,status,a});
}
for(const [label,changes,status] of [
  ['wrong task',{task_id:'task-b',status:'completed',output_file:'foreign.html'},200],
  ['wrong owner suffix',{connection_id:'qa/ns/pod-a@u2',status:'completed',output_file:'foreign.html'},200],
  ['missing receipt',{task_id:undefined,status:'completed',output_file:'foreign.html'},200],
  ['denied',{error:'禁止访问',status:'failed'},403],
  ['unknown status',{status:'nonsense'},200],
]){
  test('unverified status: '+label,async({page})=>{
    await setup(page);await begin(page);await respond(page,changes,status);
    await expect(page.locator('#pfInfoStatus')).toContainText('待核实');
    await expect(page.locator('#pfBtn')).toBeDisabled();
    await expect(page.locator('#pfInfoDownloadWrap')).toBeHidden();
    expect(await page.evaluate(()=>_pfTaskId)).toBe('task-a');
    expect(await page.evaluate(()=>notices.some(n=>n.type==='success'))).toBe(false);
  });
}
test('client observation overrun never unlocks a still-running backend task',async({page})=>{
  await setup(page);await begin(page);await respond(page,{elapsed_seconds:181,status:'running'});
  await expect(page.locator('#pfInfoProgress')).toContainText('后端仍在执行');
  await expect(page.locator('#pfBtn')).toBeDisabled();
  expect(await page.evaluate(()=>_pfTaskId)).toBe('task-a');
});
test('verified completion without output clearly reports unavailable result',async({page})=>{
  await setup(page);await begin(page);await respond(page,{status:'completed',output_file:null});
  await expect(page.locator('#pfInfoStatus')).toContainText('无结果文件');
  await expect(page.locator('#pfInfoDownloadWrap')).toBeHidden();
  expect(await page.evaluate(()=>notices.some(n=>n.type==='success'))).toBe(false);
});
test('a valid terminal receipt enables actual task download',async({page})=>{
  await setup(page);await begin(page);await respond(page,{status:'completed',output_file:'our.html'});
  await expect(page.locator('#pfInfoStatus')).toHaveText('已完成');
  await expect(page.locator('#pfInfoDownloadWrap')).toBeVisible();
  await expect(page.locator('#pfBtn')).toBeEnabled();
  expect(await page.evaluate(()=>_pfTaskId)).toBeNull();
});
test('recovery receipt keeps task locked even after an error and resolves on confirmed terminal response',async({page})=>{
  await setup(page);await begin(page);await respond(page,{status:'running',recovery_required:true});
  await expect(page.locator('#pfInfoStatus')).toHaveText('待核实');
  await expect(page.locator('#pfBtn')).toBeDisabled();
  await begin(page);await respond(page,{status:'stopped'});
  await expect(page.locator('#pfInfoStatus')).toHaveText('已停止');
  await expect(page.locator('#pfBtn')).toBeEnabled();
});
test('no false completed sampling API remains in production workspace',async({page})=>{
  await setup(page);
  await page.evaluate(()=>{window.ConnectionStore={getConnection:()=>({}),updateConnection:(id,state)=>window.fakeState=state};});
  await page.addScriptTag({path:path.resolve(__dirname,'../../static/js/components/connection-workspace.js')});
  expect(await page.evaluate(()=>typeof ConnectionWorkspace.startSample)).toBe('undefined');
});
test('focus change clears old state and restores exact cached task without waiting on old poll',async({page})=>{
  await setup(page);await begin(page);
  await page.evaluate(({a,b})=>{
    window.testFocus=a;
    window.ConnectionStore={getState:()=>({connections:_connections,currentConnId:testFocus,connState:'arthas_ready'}),
      getFocusId:()=>testFocus,subscribe:fn=>window.onFocus=fn};
    renderConnList=()=>{};window.updateConnectionButton=()=>{};window.updateFeatureTabs=()=>{};
    _pfTasksByConn[b]={taskId:'task-b',duration:30,startTime:Date.now(),type:'async-profiler',event:'cpu'};
    _initConnectionStore();
    const previous=ConnectionStore.getState();testFocus=b;onFocus(ConnectionStore.getState(),previous);
  },{a,b});
  await expect(page.locator('#pfInfoTaskId')).toHaveText('task-b');
  await expect.poll(()=>page.evaluate(()=>requests.filter(r=>r.url.endsWith('/task-b')).length)).toBe(1);
  await respond(page,{status:'completed',output_file:'old.html'});
  await expect(page.locator('#pfInfoTaskId')).toHaveText('task-b');
  await expect(page.locator('#pfInfoDownloadWrap')).toBeHidden();
});
test('recent task summaries consume tasks rather than nonexistent logs and render text safely',async({page})=>{
  await setup(page);
  await page.evaluate(({a})=>{_pfTaskId=null;_pfPollingForConn=null;loadConnectionProfilerLogs(a);},{a});
  await expect.poll(()=>page.evaluate(()=>requests.length)).toBe(1);
  await page.evaluate(({a})=>requests.shift().resolve({ok:true,status:200,json:async()=>({connection_id:a,count:1,tasks:[
    {id:'task-old',status:'failed',message:'<img src=x onerror=alert(1)> diagnostic text',updated_at:'2027-01-01T00:00:00Z'}]})}),{a});
  await expect(page.locator('#pfl-panel-log')).toContainText('最近任务状态');
  await expect(page.locator('#pfl-panel-log')).toContainText('<img src=x onerror=alert(1)> diagnostic text');
  await expect(page.locator('#pfl-panel-log img')).toHaveCount(0);
});
test('old task summary responses do not paint a newly focused connection',async({page})=>{
  await setup(page);
  await page.evaluate(({a,b})=>{_pfTaskId=null;_pfPollingForConn=null;loadConnectionProfilerLogs(a);_currentConnId=b;window._currentConnId=b;loadConnectionProfilerLogs(b);},{a,b});
  await expect.poll(()=>page.evaluate(()=>requests.length)).toBe(2);
  await page.evaluate(({a,b})=>{
    const old=requests.shift(),fresh=requests.shift();
    fresh.resolve({ok:true,status:200,json:async()=>({connection_id:b,count:1,tasks:[{id:'b-log',status:'failed',message:'B only'}],logs:[{message:'B only'}]})});
    old.resolve({ok:true,status:200,json:async()=>({connection_id:a,count:1,tasks:[{id:'a-log',status:'failed',message:'A old'}],logs:[{message:'A old'}]})});
  },{a,b});
  await expect(page.locator('#pfl-panel-log')).toContainText('B only');
  await expect(page.locator('#pfl-panel-log')).not.toContainText('A old');
});

async function prepareStart(page) {
  await setup(page);
  await page.evaluate(()=>{
    document.body.append(document.getElementById('pfBtn'));
    _pfTaskId=null;_pfPollingForConn=null;hidePfTaskInfo();
    document.body.insertAdjacentHTML('beforeend','<input id="ptNs" value="ns"><input id="ptPod" value="pod-a"><input id="ptCtr" value="app"><input id="ptArthas"><input type="number" id="pfDurNum" min="30" max="7200" value="30"><input type="range" id="pfDur" min="30" max="7200" value="30"><select id="pfEvent"><option value="cpu">CPU</option></select><select id="pfFmt"><option value="html">HTML</option></select>');
    _ac='qa';window._manualTargetDirty=true;
    document.querySelector('#pfBtn').onclick=pfStart;
  });
}
test('start acceptance binds task ID and only polling confirms the running state',async({page})=>{
  await prepareStart(page);await page.locator('#pfBtn').click();
  await expect.poll(()=>page.evaluate(()=>requests.length)).toBe(1);
  const req=await page.evaluate(()=>JSON.parse(requests[0].options.body));
  expect(req).toMatchObject({connection_id:a,container:'app',event:'cpu',duration:30});
  await page.evaluate(({a})=>requests.shift().resolve({ok:true,status:200,json:async()=>({ok:true,task_id:'new-task',connection_id:a})}),{a});
  await expect(page.locator('#pfInfoTaskId')).toHaveText('new-task');
  await expect(page.locator('#pfInfoStatus')).toHaveText('待核实');
  await expect(page.locator('#pfBtn')).toBeDisabled();
  await expect.poll(()=>page.evaluate(()=>requests.length)).toBe(1);
  await respond(page,{task_id:'new-task',status:'running'});
  await expect(page.locator('#pfInfoStatus')).toHaveText('采样中');
});
test('invalid start receipt cannot announce start or enable repeated submission',async({page})=>{
  await prepareStart(page);await page.locator('#pfBtn').click();
  await expect.poll(()=>page.evaluate(()=>requests.length)).toBe(1);
  await page.evaluate(({b})=>requests.shift().resolve({ok:true,status:200,json:async()=>({ok:true,task_id:'wrong-task',connection_id:b})}),{b});
  await expect(page.locator('#pfInfoStatus')).toHaveText('待核实');
  await expect(page.locator('#pfInfoProgress')).toContainText('不要重复启动');
  await expect(page.locator('#pfBtn')).toBeDisabled();
  expect(await page.evaluate(()=>requests.length)).toBe(0);
});
test('late start acceptance stays in its original connection cache, not the focused Pod',async({page})=>{
  await prepareStart(page);await page.locator('#pfBtn').click();
  await expect.poll(()=>page.evaluate(()=>requests.length)).toBe(1);
  await page.evaluate(({a,b})=>{
    window._currentConnId=b;_currentConnId=b;activateProfilerConnection(b);
    requests.shift().resolve({ok:true,status:200,json:async()=>({ok:true,task_id:'a-new',connection_id:a})});
  },{a,b});
  await expect(page.locator('#pfTaskInfo')).toBeHidden();
  await expect.poll(()=>page.evaluate(a=>_pfTasksByConn[a]?.taskId,a)).toBe('a-new');
  expect(await page.evaluate(()=>requests.length)).toBe(0);
  await page.evaluate(({a})=>{_currentConnId=a;window._currentConnId=a;activateProfilerConnection(a);},{a});
  await expect(page.locator('#pfInfoTaskId')).toHaveText('a-new');
  await expect.poll(()=>page.evaluate(()=>requests.length)).toBe(1);
});

test('denied status pauses automatic polling and offers manual verification without unlocking start',async({page})=>{
  await setup(page);await begin(page);await respond(page,{error:'禁止访问'},403);
  await expect(page.locator('#pfRetryStatusBtn')).toBeVisible();
  await expect(page.locator('#pfBtn')).toBeDisabled();
  expect(await page.evaluate(()=>_pfPollTimer)).toBeNull();
  await page.locator('#pfRetryStatusBtn').click();
  await expect.poll(()=>page.evaluate(()=>requests.length)).toBe(1);
  await respond(page,{status:'stopped'});
  await expect(page.locator('#pfInfoStatus')).toHaveText('已停止');
  await expect(page.locator('#pfBtn')).toBeEnabled();
});
test('no backend elapsed time is labelled frontend observation, not measured sample duration',async({page})=>{
  await setup(page);await begin(page);await respond(page,{elapsed_seconds:null,status:'running'});
  await expect(page.locator('#pfInfoStatus')).toHaveText('后端执行中');
  await expect(page.locator('#pfInfoProgress')).toContainText('前端观察');
  await expect(page.locator('#pfInfoProgress')).not.toContainText('后端采样');
});

test('unknown late start receipt is not forgotten on returning to the original Pod',async({page})=>{
  await prepareStart(page);await page.locator('#pfBtn').click();
  await expect.poll(()=>page.evaluate(()=>requests.length)).toBe(1);
  await page.evaluate(({b})=>{
    _currentConnId=b;window._currentConnId=b;activateProfilerConnection(b);
    requests.shift().resolve({ok:true,status:200,json:async()=>({ok:true,task_id:null})});
  },{b});
  await expect.poll(()=>page.evaluate(a=>_pfTasksByConn[a]?.submissionUnknown,a)).toBe(true);
  await page.evaluate(a=>{_currentConnId=a;window._currentConnId=a;activateProfilerConnection(a);},a);
  await expect(page.locator('#pfInfoStatus')).toHaveText('待核实');
  await expect(page.locator('#pfBtn')).toBeDisabled();
  expect(await page.evaluate(()=>requests.length)).toBe(0);
});
