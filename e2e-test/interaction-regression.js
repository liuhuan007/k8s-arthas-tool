// Run against the isolated local server with ADMIN_PASSWORD set. No cluster required.
const { chromium, expect } = require('@playwright/test');
const fs = require('node:fs');
const path = require('node:path');
const base = 'http://127.0.0.1:' + Number(process.env.QA_PORT || 5005);
const output = path.resolve('tmp/qa-modules/fixed');
const wait = ms => new Promise(resolve => setTimeout(resolve, ms));

async function run() {
  fs.mkdirSync(output, {recursive:true});
  const browser = await chromium.launch({executablePath:process.env.INCIDENT_CHROMIUM,
    headless:!process.env.HEADED, slowMo:process.env.HEADED ? 115 : 0});
  const context = await browser.newContext({viewport:{width:1440,height:900}});
  const p = await context.newPage();
  const errors = [];
  p.on('pageerror', e => errors.push(e.message));
  p.setDefaultTimeout(6000);
  const capture = name => process.env.QA_SCREENSHOTS && p.screenshot({path:path.join(output,name+'.png')});
  const check = async (name, fn) => {
    try {
      await fn();
      console.log('PASS', name);
    } catch(e) {
      console.error('FAIL', name, e.message.slice(0,450));
      await capture('fail-'+name);
      process.exitCode = 1;
    }
  };
  try {
    await p.goto(base+'/login.html');
    await p.fill('#username','admin');
    await p.fill('#password',process.env.ADMIN_PASSWORD);
    await p.click('#loginBtn');
    await p.waitForURL(u=>!u.pathname.includes('login'), {waitUntil:'domcontentloaded'});
    await check('websocket-recovery', async () => {
      const probe = await p.context().newPage();
      try {
        await probe.addInitScript(() => {
          window.sockets = [];
          window.lateMessages = 0;
          window.addEventListener('agent_session_update', () => window.lateMessages++);
          window.restores = 0;
          window.pongs = 0;
          window.addEventListener('arthas_ws_restored', () => window.restores++);
          window.WebSocket = class extends WebSocket {
            constructor(...args) {
              super(...args);
              window.sockets.push(this);
              this.addEventListener('message', event => {
                if (JSON.parse(event.data).type === 'pong') window.pongs++;
              });
            }
          };
        });
        await probe.goto(base+'/index.html', {waitUntil:'domcontentloaded'});
        await probe.waitForFunction(() => window.WebSocketClient?.isConnected());
        await probe.evaluate(() => {
          WebSocketClient.connect();
          window.sockets[0].close(4000, 'QA disconnect');
        });
        await probe.waitForFunction(() => window.restores === 1 && WebSocketClient.isConnected());
        await probe.evaluate(() => {
          const old = window.sockets[0];
          old.onmessage({data:JSON.stringify({type:'agent_session_update',session_id:'old'})});
          old.onclose({code:1005});
        });
        await probe.waitForFunction(() => window.pongs > 0, null, {timeout:40000});
        expect(await probe.evaluate(() => [window.sockets.length,window.restores,window.lateMessages])).toEqual([2,1,0]);
        await probe.evaluate(() => {
          WebSocketClient.disconnect();
          window.dispatchEvent(new Event('online'));
        });
        await probe.waitForTimeout(1250);
        expect(await probe.evaluate(() => [window.sockets.length,WebSocketClient.isConnected()])).toEqual([2,false]);
      } finally {
        await probe.close();
      }
    });
    for (const page of ['index', 'tasks']) {
      await check(page+'-health-recovery', async () => {
        await p.goto(base+'/'+page+'.html', {waitUntil:'domcontentloaded'});
        const label = p.locator('#svLbl');
        await expect(label).toHaveText('服务在线');
        const pattern = '**/api/health?details=1';
        await p.route(pattern, r => r.fulfill({status:503, json:{
          ok:false, status:'degraded', issues:['output_disk_low'],
          last_success_at:'2026-12-28T08:00:00Z'
        }}));
        try {
          await p.evaluate(() => checkServerHealth());
          await expect(label).toHaveText('采集空间不足');
          await expect(label).toHaveAttribute('title', /新采集暂停[\s\S]*最近正常/);
        } finally {
          await p.unroute(pattern);
        }
        await p.evaluate(() => checkServerHealth());
        await expect(label).toHaveText('服务在线');
      });
    }
    await p.goto(base+'/index.html');
    const route = (url,json) => p.route('**/api/'+url, r=>r.fulfill({json}));
    await route('clusters',{clusters:[{name:'qa'}]});
    await route('clusters/qa/namespaces',{namespaces:['slow','fast','denied','orders']});
    let containers = ['istio-proxy','orders-app'];
    await p.route('**/api/clusters/qa/pods?*', async r=>{
      const ns=new URL(r.request().url()).searchParams.get('namespace');
      if(ns==='denied') return r.fulfill({status:403,json:{error:'namespace_forbidden'}});
      if(ns==='slow') await wait(950);
      await r.fulfill({json:{pods:[{name:ns+'-orders',phase:'Running',containers}]}}).catch(()=>{});
    });
    let target;
    await p.route('**/api/pod/connect',r=>{
      target=r.request().postDataJSON();
      return r.fulfill({status:409,json:{error:'QA only'}});
    });
    await p.reload();
    await p.click('#poolAddBtn');
    await p.selectOption('#poolSelCluster','qa');
    const ns = value => p.selectOption('#poolSelNs',value);
    await check('pod-403',async()=>{
      await ns('denied');
      await expect(p.locator('#addConnPreview')).toContainText('无权');
      await expect(p.locator('#poolAddConfirm')).toBeDisabled();
      await capture('permission');
    });
    await check('pod-race',async()=>{
      await ns('slow'); await wait(100); await ns('fast'); await wait(1100);
      await expect(p.locator('#poolSelPod')).toContainText('fast-orders');
      await expect(p.locator('#poolSelPod')).not.toContainText('slow-orders');
    });
    await check('container-reorder',async()=>{
      await p.selectOption('#poolSelPod','fast-orders');
      await p.selectOption('#poolSelContainer','orders-app');
      containers = ['orders-app','istio-proxy'];
      await ns('denied');
      await ns('fast');
      await p.selectOption('#poolSelPod','fast-orders');
      await expect(p.locator('#poolSelContainer option').nth(1)).toHaveText('orders-app');
      await expect(p.locator('#poolSelContainer')).toHaveValue('');
      await expect(p.locator('#poolAddConfirm')).toBeDisabled();
    });
    await check('container',async()=>{
      await p.selectOption('#poolSelPod','fast-orders');
      await expect(p.locator('#poolAddConfirm')).toBeDisabled();
      await p.selectOption('#poolSelContainer','orders-app');
      await capture('container');
      await p.click('#poolAddConfirm');
      await expect.poll(()=>target?.container).toBe('orders-app');
    });
    const id='qa/orders/orders-1';
    await route('arthas/connections',{ok:true,connections:[{id,connection_id:id,cluster_name:'qa',namespace:'orders',
      pod_name:'orders-1',container_name:'app',level:'arthas',status:'connected',state:'connected',
      local_port:13001,java_pid:7,runtime:{runtime_type:'java',java_pid:7}}]});
    await route('arthas/connections/check',{ok:true,results:{[id]:{alive:true,pod_exists:true,pod_phase:'Running'}}});
    await route('monitor/snapshot',{ok:false,error:'metrics unavailable'});
    await p.route('**/api/monitor/logs',r=>r.request().postDataJSON().since==='5m'?
      r.fulfill({status:503,json:{error:'QA logs unavailable'}}):r.fulfill({json:{logs:'QA-EARLIER-SNAPSHOT'}}));
    const durations=[];
    await p.route('**/api/profile/start',async r=>{
      durations.push(r.request().postDataJSON().duration);
      await wait(780);
      await r.fulfill({status:409,json:{message:'sampling_busy'}}).catch(()=>{});
    });
    await p.goto(base+'/index.html');
    await wait(4400);
    const tab = text=>p.locator('.ws-tab:visible').filter({hasText:text}).first().click();
    await check('logs',async()=>{
      await p.click('#pms-lg');
      await p.click('[onclick="loadLogs()"]');
      await expect(p.locator('#btnDlLog')).toBeEnabled();
      await p.selectOption('#logSince','5m');
      await p.click('[onclick="loadLogs()"]');
      await expect(p.locator('#logBox')).toContainText('QA logs unavailable');
      await expect(p.locator('#btnDlLog')).toBeDisabled();
      await expect(p.locator('#logStat')).toBeEmpty();
      await capture('log-error');
    });
    await check('monitor-instance-continuity', async()=>{
      const snap = (uid, cid, cpu) => ({
        pod_uid:uid, target_container:'app', top_metrics:{cpu_raw:cpu, cpu_percent:parseInt(cpu)/10, cpu_limit_millicores:1000,
          memory_raw:'512Mi',memory_percent:50,memory_limit_bytes:1073741824},
        pod_info:{namespace:'orders',name:'orders-1',phase:'Running',
          containers:[{name:'sidecar',limits_cpu:'250m',ready:true,restart_count:0,container_id:'ctr-side',image:'proxy'},
            {name:'app',limits_cpu:'750m',ready:true,restart_count:0,container_id:cid,ports:[],env:[],volume_mounts:[],resources:{},image:"demo"}]},
        events:[], container_metrics:{cgroup_mem_usage_bytes:1048576,cgroup_mem_limit_bytes:20971520}, processes:[]
      });
      const starts=[], history=[];
      let response=snap('new','ctr1','42m'), delayed;
      await p.route('**/api/monitor/start-polling',r=>{
        starts.push(r.request().postDataJSON());
        return r.fulfill({json:{ok:true,started:true}});
      });
      await route('monitor/stop-polling',{ok:true});
      await p.route('**/api/monitor/history',r=>{
        history.push(r.request().postDataJSON());
        return r.fulfill({json:[{cpu_m:123,mem_bytes:1024},{cpu_m:null,mem_bytes:null},{cpu_m:0,mem_bytes:null}]});
      });
      await p.route('**/api/monitor/snapshot',r=>{
        if(!delayed) { delayed=r; return; }
        return r.fulfill({json:response});
      });
      await p.evaluate(()=>{window.qaOld=loadSnap();});
      await expect.poll(()=>!!delayed).toBe(true);
      await p.evaluate(()=>loadSnap());
      await expect(p.locator('#pmp-ov')).toContainText('42m');
      await delayed.fulfill({json:snap('old','old-ctr','999m')});
      await p.evaluate(()=>window.qaOld);
      await expect(p.locator('#pmp-ov')).toContainText('42m',{timeout:900});
      await expect.poll(()=>starts.map(x=>x.pod_uid)).toEqual(['new']);
      await expect.poll(()=>history[0]?.pod_uid).toBe('new');
      expect(history[0].poll_id).toBeTruthy();
      expect(history[0].poll_id).toBe(starts[0].poll_id);
      await expect(p.locator('#pms-lg')).toHaveClass(/\bon\b/);
      await expect(p.locator('#logCtr')).toHaveValue('app');
      await p.click('#pms-mt');
      const gauges=p.locator('#pmp-mt .gauge-pct');
      await expect(gauges.nth(0)).toHaveText('4.2%');
      await expect(gauges.nth(1)).toHaveText('50%');
      await expect(p.locator('#pmp-mt')).toContainText('容器 · app');
      await expect(p.locator('#hcv')).toHaveText('0m');
      await expect(p.locator('#hmv')).toHaveText('暂无数据');
      await p.click('#pms-lg');
      await p.selectOption('#logSince','');
      const logs=p.waitForRequest('**/api/monitor/logs');
      await p.click('[onclick="loadLogs()"]');
      expect((await logs).postDataJSON().pod_uid).toBe('new');
      await expect(p.locator('#btnDlLog')).toBeEnabled();
      response={...snap('new','ctr1','49m'),events_error:'事件读取失败'};
      await p.evaluate(()=>loadSnap());
      await expect(p.locator('#pmp-ev')).toContainText('事件读取失败');
      await expect(p.locator('#logSince')).toBeVisible();
      await expect(p.locator('#btnDlLog')).toBeEnabled();
      expect(starts.length).toBe(1);
      response=snap('new','ctr2','50m');
      delete response.top_metrics.cpu_percent;
      delete response.top_metrics.cpu_limit_millicores;
      await p.evaluate(()=>loadSnap());
      await expect(p.locator('#btnDlLog')).toBeDisabled();
      await expect(p.locator('#logBox')).not.toContainText('QA-EARLIER');
      await expect.poll(()=>starts.length).toBe(2);
      expect(starts[1].container_id).toBe('ctr2');
      await expect(gauges.nth(0)).toHaveText('—');
      expect(starts[1].poll_id).not.toBe(starts[0].poll_id);
      response={error:'权限已撤销'};
      await p.evaluate(()=>loadSnap());
      await expect(p.locator('#pmp-mt')).toContainText('权限已撤销');
      await expect(p.locator('#pmTs')).toBeEmpty();
      delayed=null;
      await p.evaluate(()=>{window.qaLeave=loadSnap();});
      await expect.poll(()=>!!delayed).toBe(true);
      await tab('文件');
      await delayed.fulfill({json:snap('departed','ctr3','777m')});
      await p.evaluate(()=>window.qaLeave);
      await expect(p.locator('#pmp-ov')).not.toContainText('777m');
      expect(starts.length).toBe(2);
    });
    await check('real-artifact',async()=>{
      await tab('文件');
      const panel = p.locator('#artifacts');
      await expect(panel).toContainText('sample.txt');
      await panel.getByText('文本预览').click();
      await expect(panel.locator('pre')).toContainText('QA verified sample');
      const size = Number(process.env.QA_DOWNLOAD_SIZE || 0);
      if (size > 8192) {
        const partial = await p.request.get(base+'/api/profile/qa-sample/download', {headers:{Range:'bytes=-8192'}});
        expect(partial.status()).toBe(206);
        expect(partial.headers()['content-range']).toBe(`bytes ${size-8192}-${size-1}/${size}`);
        expect((await partial.body()).equals(Buffer.alloc(8192))).toBe(true);
        await partial.dispose();
      }
      const session = await context.newCDPSession(p);
      const before = await session.send('Runtime.getHeapUsage');
      const started = Date.now();
      const downloaded = p.waitForEvent('download',{timeout:20000});
      await panel.getByText('下载',{exact:true}).click();
      const file = await downloaded;
      expect(file.suggestedFilename()).toBe('sample.txt');
      const destination = await file.path();
      const after = await session.send('Runtime.getHeapUsage');
      await session.detach();
      if (process.env.QA_DOWNLOAD_SHA256) {
        expect(fs.statSync(destination).size).toBe(size);
        const digest = require('node:crypto').createHash('sha256');
        for await (const chunk of fs.createReadStream(destination)) digest.update(chunk);
        expect(digest.digest('hex')).toBe(process.env.QA_DOWNLOAD_SHA256);
        console.log('artifact bytes=%d elapsed_ms=%d js_heap_before=%d js_heap_after=%d',
          size,Date.now()-started,before.usedSize,after.usedSize);
      } else {
        expect(fs.readFileSync(destination,'utf8')).toBe('QA verified sample');
      }
    });
    await check('stale-artifact',async()=>{
      const panel = p.locator('#artifacts');
      const retired = await p.request.post(base+'/api/pod/files',{data:{}});
      expect(retired.status()).toBe(410);
      const pattern = '**/api/profile/qa-sample/download*';
      let downloads = 0;
      const track = () => downloads++;
      p.on('download',track);
      await p.route(pattern,async r=>{
        const response = await r.fetch();
        await wait(600);
        await r.fulfill({response}).catch(()=>{});
      });
      try {
        for(const action of ['文本预览','下载']) {
          const pending = p.waitForRequest(pattern);
          await panel.getByText(action,{exact:true}).click();
          await pending;
          const pod = await p.locator('#ptPod').inputValue();
          await p.evaluate(()=>document.getElementById('ptPod').value='other');
          await wait(850);
          await expect(panel.locator('pre')).toBeHidden();
          expect(downloads).toBe(0);
          await p.evaluate(value=>document.getElementById('ptPod').value=value,pod);
        }
      } finally {
        p.off('download',track);
        await p.unroute(pattern);
      }
    });
    await check('artifact-permission-revoked',async()=>{
      const panel = p.locator('#artifacts');
      const pattern = '**/api/profile/qa-sample/download*';
      await p.route(pattern,r=>r.fulfill({status:403,json:{error:'denied'}}));
      try {
        await panel.getByText('文本预览').click();
        await expect(panel).toContainText('权限已变更');
        await expect(panel.locator('pre')).toBeHidden();
      } finally {
        await p.unroute(pattern);
      }
    });
    await check('namespace-revoked',async()=>{
      await p.evaluate(()=>normalizeActiveNamespace(['slow']));
      expect(await p.locator('#ptNs').inputValue()).toBe('orders');
      await expect(p.locator('#artifacts')).not.toContainText('sample.txt');
      await p.evaluate(()=>normalizeActiveNamespace(['slow','orders']));
    });
    await check('duration',async()=>{
      await tab('采样');
      await p.fill('#pfDurNum','5');
      await p.click('#pfBtn');
      await wait(300);
      expect(durations).toHaveLength(0);
      await p.fill('#pfDurNum','3600');
      await expect(p.locator('#pfDur')).toHaveValue('3600');
      await capture('duration');
    });
    await check('sampling-submit',async()=>{
      await p.dblclick('#pfBtn');
      await wait(1000);
      expect(durations).toEqual([3600]);
      await expect(p.locator('#pfBtn')).toBeEnabled();
    });
    await check('sampling-complete',async()=>{
      await route('profile/start',{ok:true,task_id:'qa-cpu',connection_id:id});
      let finished=false;
      await p.route('**/api/profile/qa-cpu',r=>r.fulfill({json:{
        status:finished?'completed':'running',event:'cpu',output_file:finished?'qa-cpu.collapsed':null,duration:60,progress:finished?100:25
      }}));
      await p.selectOption('#pfFmt','collapsed');
      await p.fill('#pfDurNum','60');
      await p.click('#pfBtn');
      await expect(p.locator('#pfInfoStatus')).toHaveText('采样中');
      await expect(p.locator('#pfBtn')).toBeDisabled();
      finished=true;
      await expect(p.locator('#pfInfoStatus')).toHaveText('已完成',{timeout:6500});
      await expect(p.locator('#pfBtn')).toBeEnabled();
      const summary = p.locator('#pfCpuSummary');
      await expect(summary).toContainText('样本不足 · 19 / 100');
      await summary.locator('summary').click();
      await expect(summary).toContainText('10.53% · 2 个 · app.Run.hot');
      await capture('sampling-complete');
    });
    await check('sampling-cancel-pending', async()=>{
      await route('profile/start',{ok:true,task_id:'qa-cancel',connection_id:id});
      await route('profile/qa-cancel/cancel',{ok:true,status:'cancelling'});
      let polls=0;
      await p.route('**/api/profile/qa-cancel',async r=>{
        const index=++polls;
        if (index===1) await wait(2700);
        await r.fulfill({json:{status:index===1?'running':'stopped',duration:60,
          message:'Java <Sample> diagnostic'}});
      });
      await p.click('#pfBtn');
      await expect(p.locator('#pfCpuSummary')).toBeHidden();
      await expect.poll(()=>polls).toBe(1);
      p.once('dialog',dialog=>dialog.accept());
      await p.getByRole('button',{name:'中断采样',exact:true}).click();
      await expect(p.locator('#pfInfoStatus')).toHaveText('正在中断');
      await expect(p.locator('#pfStopBtn')).not.toBeVisible();
      await expect(p.locator('#pfBtn')).toBeDisabled();
      await wait(2300);
      expect(polls).toBe(1);
      await expect(p.locator('#pfInfoStatus')).toHaveText('已停止',{timeout:6000});
      await expect(p.locator('#pfl-panel-log')).toContainText('Java <Sample> diagnostic');
      await expect(p.locator('#pfBtn')).toBeEnabled();
    });
    await check('sampling-uncertain', async()=>{
      await route('profile/start',{ok:true,task_id:'qa-uncertain',connection_id:id});
      let resolved=false;
      await p.route('**/api/profile/qa-uncertain',r=>r.fulfill({json:{
        status:resolved?'failed':'running',duration:60,recovery_required:!resolved,
        message:resolved?'已结案':'原 JVM 采样状态未知'
      }}));
      await p.click('#pfBtn');
      await expect(p.locator('#pfInfoStatus')).toHaveText('待核实');
      await expect(p.locator('#pfRecoveryBtn')).toBeVisible();
      await expect(p.locator('#pfStopBtn')).not.toBeVisible();
      await expect(p.locator('#pfBtn')).toBeDisabled();
      await expect(p.locator('#pfInfoDownloadWrap')).not.toBeVisible();
      await expect(p.locator('#pfInfoProgress')).toContainText('采样历史');
      resolved=true;
      await expect(p.locator('#pfInfoStatus')).toHaveText('失败',{timeout:12000});
      await expect(p.locator('#pfBtn')).toBeEnabled();
    });
    await check('sampling-recovery', async()=>{
      await p.locator('[onclick="openSamplingHistory()"]:visible').first().click();
      const row = p.locator('.sh-row:visible').filter({hasText:'待核实'}).first();
      await row.locator('.sh-row-main').click();
      const action = row.locator('[data-inspect]');
      await action.click();
      await expect(row).toContainText('PID 7 已停止采样');
      await expect(action).toHaveText('确认标记失败并解除占用');
      await action.click();
      await expect(p.locator('.sh-row:visible').filter({hasText:'已核实原 JVM 采样停止'})).toHaveCount(1);
    });
    await p.goto(base+'/skill-management.html');
    await check('skill-search',async()=>{
      const rows=p.locator('#skillTableBody');
      await expect(rows).toContainText('cpu-hotspot-analysis');
      await p.fill('#searchInput','qa-nonexistent');
      await expect(rows).toContainText('没有匹配');
      await p.fill('#searchInput','');
      await expect(rows).toContainText('cpu-hotspot-analysis');
    });
    await check('skill-modal',async()=>{
      const open=p.getByText('＋ 创建 Skill',{exact:true});
      await open.click();
      await p.getByLabel('名称 *',{exact:true}).fill('qa-draft');
      await p.keyboard.press('Escape');
      await expect(open).toBeFocused();
      await open.click();
      await expect(p.locator('#createName')).toHaveValue('qa-draft');
      await capture('skill');
    });
    await route('mcp/connections',{connections:[{id:'qa-1',cluster:'qa',namespace:'orders',pod:'orders-app',
      level:'arthas',status:'connected',alive:true,local_port:12345}]});
    let posts=0,failList=true;
    await p.route('**/api/mcp/tokens',async r=>{
      if(r.request().method()==='GET') return failList ? r.fulfill({status:503,json:{error:'unavailable'}}) : r.fulfill({json:{tokens:[]}});
      ++posts;
      await wait(700);
      await r.fulfill({status:503,json:{message:'unavailable'}});
    });
    await p.goto(base+'/mcp-config.html');
    await check('token-list',async()=>{
      await expect(p.locator('#token-list')).toContainText('加载失败');
      await capture('mcp-list');
      failList=false;
      await p.locator('#token-list button').click();
      await expect(p.locator('#token-list')).toContainText('暂无 Token');
    });
    await check('token-submit',async()=>{
      await p.click('.conn-option');
      await p.fill('#token-name','qa-test');
      await p.dblclick('#create-token');
      await wait(900);
      expect(posts).toBe(1);
    });
    await check('token-error',async()=>{
      await expect(p.locator('body')).toContainText('生成失败');
      await expect(p.locator('.tm-overlay')).toHaveCount(0);
      await expect(p.locator('#token-name')).toHaveValue('qa-test');
      await expect(p.locator('#create-token')).toBeEnabled();
      await capture('mcp-error');
    });
    expect(errors).toEqual([]);
  } finally {
    await browser.close();
  }
}
run().catch(e=>{console.error(e);process.exitCode=1});
