const {test, expect}=require('@playwright/test');
const path=require('node:path');
const fixedTime='2027-01-02T02:00:00Z';
const snapshot=(timestamp=fixedTime, overrides={})=>({
  timestamp, pod_uid:'uid-a',target_container:'app',
  pod_info:{name:'pod-a',namespace:'ns',phase:'Running',containers:[
    {name:'app',container_id:'container-a',ready:true,restart_count:0,state:'running'}]},
  top_metrics:{cpu_raw:'95m',cpu_percent:19,memory_raw:'100Mi',memory_percent:10},
  container_metrics:{},processes:[],events:[],...overrides
});
async function setup(page) {
  await page.clock.install({time:new Date(fixedTime)});
  await page.setContent('<style>.pm-panel{display:block}</style><input id="ptNs" value="ns"><input id="ptPod" value="pod-a"><input id="ptCtr" value="app"><input id="ptArthas" value=""><span id="pmTs"></span><span id="evBdg"></span><select id="logCtr"></select><span id="logStat"></span><button id="btnDlLog"></button><div id="logBox"></div><div id="tab-monitor" class="on"></div>'+['ov','mt','pr','nw','dk','ev','cf','lg','fb'].map(id=>'<div id="pms-'+id+'"></div><div class="pm-panel" id="pmp-'+id+'"></div>').join(''));
  await page.evaluate(()=>{
    window.API='/api';
    window._manualTargetDirty=true;
    window.pending=[];
    window.fetch=async()=>({ok:true});
    window.safePost=async(url,payload)=>{
      if(url.endsWith('/monitor/snapshot')) return new Promise(resolve=>window.pending.push({payload,resolve}));
      if(url.endsWith('/monitor/start-polling')) return {ok:true};
      if(url.endsWith('/monitor/history')) return [];
      if(url.endsWith('/monitor/stop-polling')) return {ok:true};
      throw Error('unexpected '+url);
    };
    window.resetArtifactViews=()=>{};
  });
  await page.addScriptTag({path:path.resolve(__dirname,'../../static/js/core/utils.js')});
  await page.addScriptTag({path:path.resolve(__dirname,'../../static/js/app-ui.js')});
  await page.evaluate(()=>{_ac='qa';_currentConnId='a';_connections=[{id:'a',cluster_name:'qa',namespace:'ns',pod_name:'pod-a',container_name:'app'}];});
}
async function show(page,data) {
  await page.evaluate(()=>{loadSnap();});
  await expect.poll(()=>page.evaluate(()=>window.pending.length)).toBeGreaterThan(0);
  await page.evaluate(data=>window.pending.shift().resolve(data),data);
  await expect(page.locator('#pmp-ov')).toContainText('pod-a');
}
test('unknown metrics are not marked live and a true zero remains a measured zero',async({page})=>{
  await setup(page); await show(page,snapshot(fixedTime,{top_metrics:{cpu_raw:'0m',cpu_percent:0},
    container_metrics:{cgroup_mem_usage_bytes:0}}));
  await page.evaluate(()=>switchPm('mt'));
  const cards=page.locator('#pmp-mt .gauge-card');
  await expect(cards.nth(0)).toContainText('0%');
  await expect(cards.nth(0)).toHaveAttribute('data-metric-state','measured',{timeout:1200});
  await expect(cards.nth(1)).toHaveAttribute('data-metric-state','unknown',{timeout:1200});
  await expect(cards.nth(2)).toHaveAttribute('data-metric-state','unknown',{timeout:1200});
  await expect(cards.nth(3)).toContainText('0 B');
});
test('missing CPU ticks differ from actual zero in process table',async({page})=>{
  await setup(page); await show(page,snapshot(fixedTime,{processes:[
    {pid:'1',name:'java',cpu_ticks:0,threads:0},{pid:'2',name:'other'}]}));
  await page.evaluate(()=>switchPm('pr'));
  const rows=page.locator('#pmp-pr tbody tr');
  await expect(rows.nth(0).locator('td').nth(4)).toHaveText('0',{timeout:1200});
  await expect(rows.nth(1).locator('td').nth(4)).toHaveText('—',{timeout:1200});
});
test('backend capture timestamp rather than request receipt determines freshness',async({page})=>{
  await setup(page); await show(page,snapshot('2027-01-02T01:58:30Z'));
  await expect(page.locator('#pmTs')).toContainText('已过期',{timeout:1200});
  expect(await page.evaluate(()=>workspaceMonitorState('a').snap)).toBeNull();
});
test('manual snapshot expires without a new request and stale JVM guidance is disabled',async({page})=>{
  await setup(page); await show(page,snapshot());
  await expect(page.locator('#pmTs')).toContainText('快照采集');
  expect(await page.evaluate(()=>!!workspaceMonitorState('a').snap)).toBe(true);
  await page.clock.fastForward(65000);
  await expect(page.locator('#pmTs')).toContainText('已过期',{timeout:1200});
  expect(await page.evaluate(()=>workspaceMonitorState('a').snap)).toBeNull();
});
test('timezone-less capture is explicitly unknown not current',async({page})=>{
  await setup(page); await show(page,snapshot('2027-01-02T02:00:00'));
  await expect(page.locator('#pmTs')).toContainText('采集时间未知',{timeout:1200});
  expect(await page.evaluate(()=>workspaceMonitorState('a').snap)).toBeNull();
});
test('changing target then switching metrics tab cannot display previous Pod data',async({page})=>{
  await setup(page); await show(page,snapshot());
  await page.evaluate(()=>{_currentConnId='b';document.querySelector('#ptPod').value='pod-b';switchPm('mt');});
  await expect(page.locator('#pmp-mt')).not.toContainText('95m',{timeout:1200});
  await expect(page.locator('#pmp-ov')).not.toContainText('pod-a',{timeout:1200});
});

test('workspace JVM guide stops recommending stale PID and offers refresh',async({page})=>{
  await setup(page); await show(page,snapshot(fixedTime,{processes:[{pid:'12',name:'java',threads:8}]}));
  await page.evaluate(()=>{
    const guide=document.createElement('div');guide.id='wsInstanceGuide';guide.dataset.connection='a';
    guide.innerHTML='<div><strong></strong><span></span><small></small></div><div></div>';
    document.body.append(guide);
    const conn={id:'a',cluster:'qa',namespace:'ns',pod:'pod-a',container:'app',level:'pod',state:'connected'};
    window.ConnectionStore={getFocusId:()=>conn.id,getFocusConnection:()=>conn};
  });
  await page.addScriptTag({path:path.resolve(__dirname,'../../static/js/components/connection-workspace.js')});
  await page.evaluate(()=>ConnectionWorkspace.refreshGuide());
  await expect(page.locator('#wsInstanceGuide')).toContainText('Java · PID 12');
  await expect(page.locator('#wsInstanceGuide').getByRole('button',{name:'启动 Arthas'})).toBeVisible();
  await page.clock.fastForward(65000);
  await expect(page.locator('#wsInstanceGuide')).toContainText('监控快照已过期');
  await expect(page.locator('#wsInstanceGuide').getByRole('button',{name:'刷新监控'})).toBeVisible();
  await expect(page.locator('#wsInstanceGuide')).not.toContainText('PID 12');
  await expect(page.locator('#wsInstanceGuide').getByRole('button',{name:'启动 Arthas'})).toHaveCount(0);
});
test('cached refresh does not renew the original collection time',async({page})=>{
  await setup(page); await show(page,snapshot());
  await page.clock.fastForward(65000);
  await expect(page.locator('#pmTs')).toContainText('已过期');
  await show(page,snapshot());
  await expect(page.locator('#pmTs')).toContainText('已过期');
  expect(await page.evaluate(()=>workspaceMonitorState('a').snap)).toBeNull();
});

test('container telemetry explicitly states cumulative units and PID 1 scope',async({page})=>{
  await setup(page); await show(page,snapshot(fixedTime,{container_metrics:{
    cgroup_mem_usage_bytes:0,cgroup_mem_limit_unbounded:true,cpu_throttled_time:1250000000,
    cpu_nr_throttled:2,open_fds:0
  },processes:[{pid:'1',name:'java',cpu_ticks:0}]}));
  await page.evaluate(()=>switchPm('mt'));
  const metrics=page.locator('#pmp-mt');
  await expect(metrics).toContainText('本层不限额（上级可能限制）');
  await expect(metrics).toContainText('CPU 累计节流时间');
  await expect(metrics).toContainText('1.25s');
  await expect(metrics).toContainText('CPU 累计节流次数');
  await expect(metrics).toContainText('PID 1 打开 FD 数');
  await page.evaluate(()=>switchPm('pr'));
  await expect(page.locator('#pmp-pr')).toContainText('累计 CPU ticks');
  await expect(page.locator('#pmp-pr')).toContainText('不是当前 CPU 使用率');
});
