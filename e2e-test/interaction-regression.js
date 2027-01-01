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
  p.setDefaultNavigationTimeout(20000);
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
    await p.goto(base+'/index.html', {waitUntil:'domcontentloaded'});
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
      await tab('采集文件');
      await delayed.fulfill({json:snap('departed','ctr3','777m')});
      await p.evaluate(()=>window.qaLeave);
      await expect(p.locator('#pmp-ov')).not.toContainText('777m');
      expect(starts.length).toBe(2);
    });
    await check('real-artifact',async()=>{
      await tab('采集文件');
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
    await check('hotfix-candidate', async()=>{
      await tab('热修复');
      await expect(p.locator('#hfTarget')).toContainText('orders-1');
      await route('hotfix/jad',{ok:true, source_code:'package qa; class Demo {}',artifact_path:'r1/Demo.java',class_name:'qa.Demo',sha256:'d'.repeat(64)});
      await route('hotfix/save-edit',{ok:true,file_path:'r2/Demo.java',sha256:'e'.repeat(64)});
      let pending;
      await p.route('**/api/hotfix/compile',r=>{pending=r;});
      await p.fill('#hfClassName','qa.Demo');
      await p.click('#btnJad');
      await p.click('#btnEditJava');
      await p.fill('#hfEditor','package qa; class Demo { int n; }');
      await expect(p.locator('#btnCompile')).toBeDisabled();
      await p.click('#btnSaveEdit');
      await p.click('#btnCompile');
      await expect.poll(()=>!!pending).toBe(true);
      expect(pending.request().postDataJSON().java_file_path).toBe('r2/Demo.java');
      const candidate={ok:true,class_name:'qa.Demo',class_file:'r3/Demo.class',sha256:'a'.repeat(64),java_file_path:'r2/Demo.java',source_sha256:'e'.repeat(64)};
      await pending.fulfill({json:candidate});
      await expect(p.locator('#btnRedefine')).toBeEnabled();
      await expect(p.locator('#hfCandidate')).toContainText('尚未执行');
      await p.route('**/api/hotfix/candidate', r => r.fulfill({status:409,json:{error:'候选文件已变化'}}));
      await p.click('#btnRedefine');
      await expect(p.locator('#hfRedefineOutput')).toContainText('候选文件已变化');
      await p.unroute('**/api/hotfix/candidate');
      const shape={name:'qa.Demo',java_release:21,field_count:1,method_count:2,
        original_id:'original/Demo.class',original_sha256:'b'.repeat(64)};
      await route('hotfix/upload',{ok:true,file_path:'original/Demo.class',sha256:shape.original_sha256});
      const pair={ok:true,connection_id:id,artifact_id:'qa/orders/orders-1/r3/Demo.class',
        artifact_sha256:candidate.sha256,class_file_path:candidate.class_file,pid:7,container:'app'};
      await route('hotfix/candidate',{...pair,status:'blocked',structure:{...shape,status:'blocked',differences:['新增字段 1 项']}});
      const original={name:'Demo.class',mimeType:'application/octet-stream',buffer:Buffer.from('sample')};
      await p.setInputFiles('#hfOriginalFile',original);
      await expect(p.locator('#hfStructure')).toContainText('新增字段 1 项');
      await expect(p.locator('#hfRedefineOutput')).toContainText('已停止评估');
      await p.unroute('**/api/hotfix/candidate');
      await route('hotfix/candidate',{ok:true,status:'review_only',connection_id:id,
        structure:{...shape,status:'declarations_match',differences:[]},
        artifact_id:'qa/orders/orders-1/r3/Demo.class',artifact_sha256:candidate.sha256,
        class_file_path:candidate.class_file,pid:7,container:'app'});
      await p.evaluate(()=>{window.qaAgent=window.openDiagnosisAgent;window.openDiagnosisAgent=c=>{window.qaReview=c;};});
      await p.setInputFiles('#hfOriginalFile',original);
      await expect(p.locator('#hfStructure')).toContainText('基础声明一致');
      expect(await p.evaluate(()=>!!window.qaReview)).toBe(false);
      await p.click('#btnRedefine');
      await expect.poll(()=>p.evaluate(()=>window.qaReview?.problem)).toContain(candidate.sha256);
      await p.unroute('**/api/hotfix/candidate');
      const identity={pod_uid:'uid1',container:'app',pid:7,start_ticks:32};
      const backupId='1'.repeat(32);
      const backups=[];
      const decisions=[];
      const record={backup_id:backupId,identity,loader:'abc1',name:'qa.Demo',owner:1,created_at:'2026-12-30 12:30:00',
        candidate_sha256:candidate.sha256,original_sha256:shape.original_sha256,status:'saved',actions:['submit'],can_restore:true};
      await p.route('**/api/hotfix/changes**',r=>{
        if(r.request().method()==='GET') return r.fulfill({json:{ok:true,changes:[record]}});
        const payload=r.request().postDataJSON();
        decisions.push(payload);
        if(payload.action==='restore') return r.fulfill({json:{...pair,backup_id:backupId,
          original:{class_file_path:'backup/Demo.class',artifact_sha256:shape.original_sha256}}});
        if (payload.action==='sync') {
          Object.assign(record,{status:'applied',run_id:'qa-hotfix-run',actions:['verify','regression'],
            timeline:[{status:'applied',actor:1,at:'2026-12-30 12:34:00',run_id:'qa-hotfix-run'}]});
          return r.fulfill({json:{ok:true,backup_id:backupId,status:'applied',run_id:'qa-hotfix-run'}});
        }
        if (payload.action==='regression') {
          Object.assign(record,{status:'regressed',actions:['request_rollback']});
          return r.fulfill({json:{ok:true,backup_id:backupId,status:'regressed'}});
        }
        Object.assign(record,payload,{status:'submitted',actions:['withdraw']});
        return r.fulfill({json:{ok:true,backup_id:backupId,status:'submitted'}});
      });
      await p.route('**/api/hotfix/candidate',r=>{
        const data=r.request().postDataJSON();
        const structure=data.backup_id ? {...shape,status:'declarations_match',differences:[],backup_id:data.backup_id,loader:'abc1'} :
          {...shape,status:'missing_original'};
        return r.fulfill({json:{...pair,identity,structure,status:'review_only'}});
      });
      await p.route('**/api/hotfix/backup',r=>{
        backups.push(r.request().postDataJSON());
        return r.fulfill({json:{ok:true,backup_id:backupId,name:'qa.Demo',
          original:{class_file_path:'backup/Demo.class',artifact_sha256:shape.original_sha256}}});
      });
      await p.evaluate(()=>{window.qaReview=null;});
      p.once('dialog', d=>d.dismiss());
      await p.click('#btnBackupClass');
      await expect(p.locator('#hfRedefineOutput')).toContainText('已取消');
      expect(backups.length).toBe(0);
      p.once('dialog', d=>d.accept());
      await p.click('#btnBackupClass');
      await expect(p.locator('#hfStructure')).toContainText('运行中类备份 · 加载器 abc1');
      expect(backups).toHaveLength(1);
      const journal=p.locator('#hfChangeList');
      await journal.getByText('提交审核',{exact:true}).click();
      await expect(journal).toContainText('请填写完整信息');
      expect(decisions).toHaveLength(0);
      await journal.getByLabel('变更原因').fill('修复异常 <demo>');
      await journal.getByLabel('验证计划与回滚条件').fill('复测订单查询，失败则回滚');
      await journal.getByText('提交审核',{exact:true}).click();
      await expect(journal).toContainText('待审核');
      await expect(journal).toContainText('修复异常 <demo>');
      expect(decisions).toHaveLength(1);
      expect(decisions[0].backup_id).toBe(backupId);
      expect(decisions[0].action).toBe('submit');
      expect(decisions[0].confirmed).toBeUndefined();
      expect(backups[0].identity).toEqual(identity);
      expect(await p.evaluate(()=>window.qaReview)).toBeNull();
      await p.click('#btnRedefine');
      await expect(p.locator('#hfRedefineOutput')).toContainText('无需 AI 生成动作');
      expect(await p.evaluate(()=>window.qaReview)).toBeNull();
      await p.evaluate(()=>{window.openDiagnosisAgent=window.qaAgent;});
      pending=null;
      await p.click('#btnCompile');
      await expect.poll(()=>!!pending).toBe(true);
      await p.fill('#hfEditor','package qa; class Demo { int another; }');
      await pending.fulfill({json:candidate});
      await p.click('#btnVerify');
      await expect(p.locator('#hfReportContent')).toContainText('清单不代表已执行');
      await expect(p.locator('#btnRedefine')).toBeDisabled();
      await expect(p.locator('#btnCompile')).toBeDisabled();
      await expect(p.locator('#hfCandidate')).not.toContainText('qa.Demo');
      await expect(p.locator('#hfStructure')).toBeEmpty();
      p.once('dialog',d=>d.accept());
      await journal.getByText('恢复到工作台',{exact:true}).click();
      await expect(p.locator('#hfStructure')).toContainText('运行中类备份 · 加载器 abc1');
      expect(decisions[1].action).toBe('restore');
      const attempts=[];
      await route('hotfix/prepare',{ok:true,rollback:false,backup_id:backupId,session_id:'qa-hf-session',
        action_id:'qa-hf-action',class_file_path:candidate.class_file,sha256:candidate.sha256});
      await p.route('**/api/hotfix/redefine',r=>{
        attempts.push(r.request().postDataJSON());
        Object.assign(record,{status:'executing',can_confirm:false,actions:['sync'],
          execution:{can_view_run:true,session_id:'qa-hf-session',action_id:'qa-hf-action',run_id:'qa-hf-task',message:'任务尚未结束，请稍后刷新，勿重复执行'}});
        // Server accepted the request but its response was lost.
        return r.abort('connectionreset');
      });
      Object.assign(record,{status:'approved',can_confirm:true,actions:[]});
      await p.click('#hfReloadChanges');
      const pendingButton=journal.getByText('准备执行并确认',{exact:true});
      p.once('dialog',d=>d.dismiss());
      await pendingButton.click();
      await expect(journal).toContainText('已取消，未提交执行');
      expect(attempts).toHaveLength(0);
      p.once('dialog',d=>d.accept());
      await pendingButton.click();
      await expect(journal).toContainText('执行结果待核实');
      await expect(journal).toContainText('任务 qa-hf-task');
      await expect(journal).toContainText('勿重复执行');
      await expect(pendingButton).toHaveCount(0);
      await route('tasks/runs/qa-hf-task/logs',{run:{id:'qa-hf-task',task_name:'热修复核查',status:'running'}});
      await route('tasks/runs/qa-hf-task/artifacts',{artifacts:[]});
      await journal.getByRole('button',{name:'查看任务详情 qa-hf-task'}).click();
      const runDetail=p.locator('.sc-run-detail-overlay');
      await expect(runDetail).toContainText('热修复核查');
      await runDetail.getByText('关闭',{exact:true}).click();
      await expect(runDetail).toHaveCount(0);
      expect(attempts).toHaveLength(1);
      expect(attempts[0]).toMatchObject({backup_id:backupId,action_id:'qa-hf-action',confirmed:true});
      await journal.getByText('核对执行结果',{exact:true}).click();
      await expect(journal).toContainText('qa-hotfix-run');
      await expect(journal.getByRole('button',{name:/查看任务详情/})).toHaveCount(0);
      await journal.getByLabel('复测请求、时段与结果').fill('订单延迟升高');
      await journal.getByText('记录异常',{exact:true}).click();
      await expect(journal).toContainText('申请回滚');
      expect(attempts).toHaveLength(1);
      expect(backups).toHaveLength(1);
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
    await check('sampling-compare', async()=>{
      const history = p.locator('.sh-container:visible').first();
      const row = history.locator('.sh-row').filter({has: p.locator('[data-dl="qa-cpu"]')}).first();
      await row.locator('.sh-row-main').click();
      await row.locator('[data-cpu-summary]').click();
      await expect(row).toContainText('样本不足 · 19 / 100');
      await history.locator('#shBatchToggle').click();
      const select = id => history.locator('.sh-row-checkbox[data-id="' + id + '"]').click();
      await select('qa-pair-1');
      await expect(history.locator('#shCompareCpu')).toBeDisabled();
      await select('qa-pair-0');
      await history.locator('#shCompareCpu').click();
      const result = history.locator('#shCpuResult');
      await expect(result).toContainText('70% → 35%（-35 个百分点） app.Run.hot');
      await expect(result).toContainText('无法确认 JVM 相同');
      await select('qa-pair-0');
      await expect(result).toBeHidden();
      await select('qa-cpu');
      await history.locator('#shCompareCpu').click();
      await expect(result).toContainText('样本不足，暂不计算变化');
      await expect(result.locator('code')).toHaveCount(0);
      await expect(history.locator('#shBatchDelete')).toHaveCount(0);
    });
    await check('recovery-reopen', async()=>{
      const session_id='qa-recovery', scope={scope_type:'pod',cluster_name:'qa',namespace:'orders',container_name:'app',pod_name:'qa-orders',pod_uid:'instance-a'};
      const session={session_id,scope,status:'active',problem:'订单延迟'};
      const recovery={state:'history',sequence:21,plan_id:'qa-plan'};
      const evidence_items=[{status:'success',evidence_id:'gc',evidence_type:'gc_summary',
        attributes:{headline_gc_total_ms:99423,headline_gc_count:2871,headline_deadlock_count:0}}];
      const pod_windows={metrics:{gc_cpu_ratio:{before:.01,during:.4,after:[.2,null,.01]}},
        checks:[{state:'recovered',traffic_ratio:1},{state:'unknown',traffic_ratio:.6,reasons:['low_traffic']},
          {state:'not_recovered',traffic_ratio:.96,reasons:['high_p95_ms']}],
        signals:['signal','unknown','not_observed'],reasons:['missing_signal']};
      let writes=0, changed=false, retryBody=null;
      const report={session_id,plan_id:'qa-plan',report_id:'qa-report',root_causes:[
        {text:'请求排队',evidence_ids:['e-remediation'],contradicting_evidence_ids:['e-verification']}],
        evidence_refs:[{evidence_id:'e-remediation',status:'success',evidence_type:'gc_summary'}],unresolved_items:[],missing_evidence:[{evidence_type:'cpu_profile'}],recommendations:['核对线程池等待时间']};
      await p.route('**/api/agent/sessions/qa-recovery/**',r=>{
        if(r.request().method()!=='GET') writes++;
        if (r.request().url().endsWith('/run')) {
          retryBody=r.request().postDataJSON();
          return r.fulfill({status:409,json:{success:false,error:'retry_superseded'}});
        }
        if (r.request().url().includes('/events?')) {
          const step={plan_step_id:'cpu.profiler',action_id:'sample-action',risk_level:'medium',
            display:{name:'profiler_cpu'},evidence_expectation:['cpu_profile'],params:{duration:30},requires_confirmation:true};
          const plan={session_id,plan_id:'qa-plan',version:1,steps:[step,
            {action_id:'gc',plan_step_id:'cpu.jvm_info',risk_level:'low',display:{name:'jvm_info'}},
            {action_id:'stacks',plan_step_id:'cpu.thread_stack',risk_level:'low',display:{name:'thread_stack'}}]};
          const events=[{type:'plan',status:'completed',sequence_no:1,payload:{plan}},
            ...['gc','stacks'].map((action_id,i)=>({action_id,type:'failed',status:'failed',sequence_no:i+2,
              payload:{plan_id:'qa-plan',attempt:1}})),
            ...Array.from({length:18},(_,i)=>({type:'analysis',sequence_no:i+4,payload:{summary:'处理中'}})),
            {type:'action_retry',sequence_no:22,payload:{attempt:2,retry_of_sequence_no:2,collection_decision:{
              evidence_type:'gc_summary',reason:'gc_worker_busy',source_evidence_id:'top-7'}}},
            {type:'evidence',sequence_no:23,status:'failed',payload:{reason:'采集超时'}},
            {type:'report',sequence_no:24,status:'generated',payload:{report_id:'old',version:1,evidence_ids:['top-7']}},
            {type:'incident_comparison',sequence_no:25,payload:{during:{start:1780000000},
              candidates:[{id:'gc_cpu_pressure',state:'signal'}]}},
            {type:'incident_feedback',sequence_no:26,payload:{decision:'applied',recommendation:'gc_cpu_pressure',change_ref:'OPS-22'}},
            {type:'service_verification',sequence_no:27,payload:{assessment:{outcome:'relapsed',reasons:['high_error_ratio']},change_ref:'OPS-22'}}];
          return r.fulfill({contentType:'text/event-stream',body:events.map(e=>'data: '+JSON.stringify(e)+'\n\n').join('')});
        }
        if (r.request().url().endsWith('/evidence')) return r.fulfill({json:{success:true,evidence_items:[]}});
        if (r.request().url().endsWith('/incident-review?view=summary')) return r.fulfill({json:{
          success:true,session_id,source_session_id:'qa-source',review:{change_ref:'OPS-22',pod:'unknown',pod_windows,
            service:changed?'relapsed':'unknown'}}});
        return r.fulfill({json:r.request().url().endsWith('/reports') ?
          {success:true,session_id,reports:[
            {session_id,status:'generated',version:1,report_id:'old',report_json:{plan_id:'qa-plan',evidence_refs:[],
              missing_evidence:['cpu_profile','gc_summary','thread_stacks']}},
            {session_id,status:'failed',version:2,report_id:'failed'},
            {session_id,status:'generated',version:3,report_id:report.report_id,report_json:report}]} :
          {success:true,bundle:{...session,personal_review:true,recovery,evidence_items,evidence_count:3,pending_confirmations:[]}}});
      });
      await route('agent/sessions?*',{sessions:[session]});
      for(const role of ['remediation','verification']){
        const run_id='qa-'+role;
        const link={run_id,action_id:'action-'+role,plan_step_id:'step-'+role};
        recovery[role]=link;
        evidence_items.push({run_id,status:'success',evidence_id:'e-'+role,evidence_type:'task_run'});
        await route('tasks/runs/'+run_id+'/artifacts',{run_id,artifacts:[]});
        await p.route('**/api/tasks/runs/'+run_id+'/logs',r=>r.fulfill({json:{run:{
          ...link,session_id,id:run_id,task_name:'核查 '+role,status:'success',result:{status:'success'},
          finished_at:'2026-12-30T11:00:00',target:{...scope,pod_uid:changed&&role==='verification'?'instance-b':'instance-a'}
        }}}));
      }
      let release;
      const ready=new Promise(resolve=>{release=resolve;});
      await p.route('**/api/arthas/connections',async r=>{
        await Promise.race([ready,wait(10000)]);
        return r.fulfill({json:{ok:true,connections:[]}});
      });
      await p.goto(base+'/index.html', {waitUntil:'domcontentloaded'});
      const panel=p.locator('#diagnosisOverviewMount');
      const opened=panel.getByText('查看会话状态',{exact:true});
      let initialized;
      try {
        await p.evaluate(()=>window.navigateToDiagnosis('overview'));
        await expect(opened).toBeVisible();
        initialized=p.waitForRequest('**/api/files');
      } finally {
        release();
      }
      await initialized;
      await expect(opened).toBeVisible();
      await opened.click();
      await expect(panel).toContainText('两次任务均已成功');
      await expect(panel).toContainText('请求排队');
      await expect(panel).toContainText('累计收集耗时 99423 ms');
      await panel.getByText('Pod · 处置前后对比',{exact:true}).click();
      await expect(panel.locator('.dio-metrics tbody td')).toHaveText([
        '1%','40%','增加 39 个百分点','20%','缺数据','1%','减少 39 个百分点']);
      await expect(panel).toContainText('仍在 → 缺数据 → 未观察到');
      await expect(panel).toContainText('复测 2 · 证据不足 · 流量为基线的 60% · 流量低于基线的 80%');
      await expect(panel).toContainText('复测 3 · 业务越线 · 流量为基线的 96% · P95 未达标');
      await expect(panel).toContainText('核对线程池等待时间');
      await panel.getByText(/核对依据 1 条、反证 1 条/).click();
      await expect(panel).toContainText('有反证，需复核');
      await expect(panel).toContainText('反证 e-verification');
      await expect(panel).toContainText('服务指标 · 证据不足');
      await expect(panel.getByText('打开故障调查')).toHaveAttribute('href','/incidents#qa-source');
      await panel.locator('[data-recovery-role="verification"]').getByText('查看任务详情').click();
      const overlay=p.locator('.sc-run-detail-overlay');
      await expect(overlay).toContainText('核查 verification');
      await overlay.getByText('关闭',{exact:true}).click();
      changed=true;
      await panel.getByText('刷新验证状态',{exact:true}).click();
      await expect(panel).toContainText('复测目标发生变化');
      await expect(panel).toContainText('服务指标 · 故障复发');
      session.status='executing';
      await panel.getByText('查看补采步骤（1）',{exact:true}).click();
      const agent=p.locator('#dcAgentWorkbenchMount');
      await expect(agent.locator('.diagnosis-agent-gap')).toContainText('中风险 · 采样 30 秒 · 需人工确认');
      await expect(agent).toContainText('证据变化 · 版本 1 → 3');
      await expect(agent).toContainText('已补齐 · GC 摘要 · 查看证据');
      await expect(agent).toContainText('仍缺少 · CPU 采样');
      await expect(agent).toContainText('待核对 · 线程栈');
      const history=agent.getByLabel('报告版本历史');
      const timeline=agent.locator('.diagnosis-agent-timeline');
      await expect(timeline).toContainText('显示 20 / 27 条');
      await timeline.getByRole('button',{name:'查看更早记录'}).click();
      await expect(timeline).toContainText('计划包含 3 个步骤');
      await expect(timeline).toContainText('告警触发');
      await timeline.getByRole('button',{name:'只看决策与异常'}).click();
      await expect(timeline).not.toContainText('处理中');
      await expect(timeline).toContainText('GC 摘要 · 第 2 次尝试 · 重试 #2');
      await expect(timeline).toContainText('依据 top-7');
      await expect(timeline).toContainText('采集异常');
      await expect(timeline).not.toContainText('诊断证据已生成');
      await expect(timeline).toContainText('已处置 · GC 压力 · OPS-22');
      await expect(timeline).toContainText('故障复发 · OPS-22 · 错误率未达标');
      await timeline.getByRole('button',{name:'查看报告版本 1'}).click();
      await expect(history).toHaveValue('old');
      expect(writes).toBe(0);
      await history.selectOption('failed');
      await expect(agent).toContainText('请重试生成报告');
      await history.selectOption('old');
      await expect(agent.getByRole('button',{name:'定位采集步骤'})).toHaveCount(0);
      await history.selectOption('qa-report');
      await expect(agent.locator('.diagnosis-agent-gap')).toContainText('先核对低风险结果');
      await agent.getByRole('button',{name:'定位采集步骤'}).click();
      await expect(agent.locator('[data-agent-step-index="0"]')).toBeFocused();
      await expect(agent.locator('[data-agent-step-index="0"]')).toContainText('qa-orders');
      await expect(agent.locator('[data-agent-step-index="0"]')).toContainText('instance-a');
      await expect(agent.locator('[data-agent-step-index="0"]')).toContainText('CPU 折叠栈（.collapsed）');
      await expect(agent.locator('[data-agent-step-index="0"]')).toContainText('arthas-profiler-qa-orders-{timestamp}.collapsed');
      await expect(agent.locator('[data-agent-step-index="0"]')).toContainText('查看风险并准备执行');
      expect(writes).toBe(0);
      await agent.locator('[data-agent-step-index="2"]').getByRole('button',{name:'重试执行'}).click();
      await expect(agent).toContainText('失败记录已变化，请刷新后核对');
      expect(retryBody).toEqual({trigger:'retry_failed',retry_sequence:3});
      expect(writes).toBe(1);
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
